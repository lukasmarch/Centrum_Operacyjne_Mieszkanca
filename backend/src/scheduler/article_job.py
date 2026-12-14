"""
Scheduled job for article updates
Runs every 6 hours - scrapes all active sources
"""
import asyncio
from datetime import datetime, timedelta
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy import select, update, or_

from src.config import settings
from src.database.schema import Source
from src.scrapers.registry import get_scraper, list_scrapers
from src.scrapers.rss_scraper import RSSFeedScraper
from src.scrapers.bip_rybno import BipRybnoScraper
from src.scrapers.imgw_warnings import ImgwWarningsScraper
from src.utils.logger import setup_logger
from src.services import source_health
from src.services.admin_telegram import send_admin_telegram

logger = setup_logger("ArticleScheduler")


def filter_recent_articles(articles: list, days: int = 2) -> list:
    """
    Filter articles to only include recent ones (published within last N days)

    Args:
        articles: List of article dicts
        days: Number of days to look back (default: 2)

    Returns:
        Filtered list of articles
    """
    if not articles:
        return []

    cutoff_date = datetime.utcnow() - timedelta(days=days)
    filtered = []

    for article in articles:
        published_at = article.get('published_at')

        # Jeśli brak daty publikacji, przyjmij datę scrapowania (teraz)
        if published_at is None:
            # Artykuły bez daty publikacji są traktowane jako świeże
            filtered.append(article)
            continue

        # Jeśli data publikacji jest w przedziale, dodaj
        if published_at >= cutoff_date:
            filtered.append(article)
        else:
            # tz-ok: log diagnostyczny dla dewelopera, nie treść dla mieszkańca
            logger.debug(f"Skipping old article: {article.get('title', 'Unknown')} (published: {published_at.date()})")

    if len(filtered) < len(articles):
        logger.info(f"Filtered out {len(articles) - len(filtered)} old articles (older than {days} days)")

    return filtered


# Profile FB jednostek gminy i sołectw — pobierane tylko w dni robocze.
# Powód jest jeden i policzalny: darmowy limit Apify (patrz warunek w
# `update_articles_job` i migracja `add_gmina_fb_sources`).
WEEKDAY_ONLY_SOURCES = [
    "Facebook - GOPS Rybno",
    "Facebook - Żłobek w Rybnie",
    "Facebook - Sołectwo Hartowiec",
    "Facebook - Sołtys Żabiny",
]


async def update_articles_job(
    source_filter: str = None,
    source_prefix: str = None,
    exclude_types: list = None,
    include_names: list = None,
):
    """Job to scrape and update articles from all active sources.

    Args:
        source_filter: If provided, only scrape the source with this name.
        source_prefix: If provided, only scrape sources whose name starts with it.
        exclude_types: Pomiń źródła tych typów. Południowy przebieg pomija
            `social_media`, bo Facebook chodzi przez płatne Apify.
        include_names: Źródła wpuszczone MIMO `exclude_types`, po nazwie. Służy
            do wyjęcia pojedynczych profili FB spod blokady typu — patrz
            `run_midday_article_job`, gdzie decyduje o tym rachunek, a nie rodzaj.
    """
    logger.info("=" * 60)
    logger.info("Starting article update job...")
    logger.info(f"Registered scrapers: {list_scrapers()}")
    logger.info("=" * 60)

    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    total_saved = 0
    total_updated = 0
    total_sources = 0
    failed_sources = []
    health_changes: list = []  # (źródło, zmiana stanu, błąd) — alarm na końcu przebiegu

    async with async_session() as session:
        # Fetch active sources (optionally filtered by name)
        query = select(Source).where(Source.status == "active")
        if exclude_types:
            blocked = Source.type.notin_(exclude_types)
            if include_names:
                blocked = or_(blocked, Source.name.in_(include_names))
            query = query.where(blocked)
        if source_filter:
            query = query.where(Source.name == source_filter)
        elif source_prefix:
            query = query.where(Source.name.like(f"{source_prefix}%"))
        result = await session.execute(query)
        sources_orm = result.scalars().all()

        # Convert to list of dicts to avoid lazy loading issues
        sources = [
            {
                "id": s.id,
                "name": s.name,
                "type": s.type,
                "url": s.url,
                "scraping_config": s.scraping_config,
                # Poprzedni stan — alarm idzie tylko przy jego zmianie
                "last_success_at": s.last_success_at,
                "last_error_at": s.last_error_at,
            }
            for s in sources_orm
        ]

        # Profile pobierane wyłącznie w dni robocze — decyzja KOSZTOWA z 16.09.2026,
        # nie redakcyjna. Apify liczy 0,008 USD za przebieg nawet wtedy, gdy nowych
        # postów nie ma (aktor zwraca pozycję „no_items"), a plan FREE ma 5 USD/mies.
        # przy zużyciu ~4,5. Cztery profile jednostek i sołectw w dni robocze to
        # ~0,7 USD/mies.; codziennie byłoby ~0,95 i limit by pękł.
        # GOPS, żłobek i sołectwa publikują w tygodniu — w sobotę ich przebieg
        # w 90% przypadków kosztowałby wyłącznie za pustkę.
        if datetime.now().weekday() >= 5:  # tz-ok: kontener ma TZ=Europe/Warsaw
            weekend_skipped = [s for s in sources if s["name"] in WEEKDAY_ONLY_SOURCES]
            if weekend_skipped:
                sources = [s for s in sources if s["name"] not in WEEKDAY_ONLY_SOURCES]
                logger.info(
                    f"Weekend — pomijam {len(weekend_skipped)} profili pobieranych "
                    f"tylko w dni robocze: {[s['name'] for s in weekend_skipped]}"
                )

        logger.info(f"Found {len(sources)} active sources to scrape")

        # Nazwa źródła to napis wpisany ręcznie — literówka albo zmiana nazwy w bazie
        # cicho wypisałaby profil z przebiegu i nikt by tego nie zauważył, bo job
        # kończy się sukcesem. Zamiast tego mówi wprost, czego nie znalazł.
        if include_names:
            missing = set(include_names) - {s["name"] for s in sources}
            if missing:
                logger.warning(f"include_names bez pokrycia w bazie: {sorted(missing)}")

        for source in sources:
            total_sources += 1

            # Extract source info from dict
            source_name = source["name"]
            source_id = source["id"]
            source_type = source["type"]
            source_url = source["url"]

            logger.info(f"\n{'─' * 60}")
            logger.info(f"Processing source: {source_name} (ID: {source_id})")
            logger.info(f"Type: {source_type} | URL: {source_url}")

            # Get scraper class from registry
            scraper_class = get_scraper(source_name)
            if not scraper_class:
                logger.warning(f"No scraper registered for '{source_name}' - skipping")
                failed_sources.append(f"{source_name} (no scraper)")
                continue

            # Initialize scraper with source config
            config = source["scraping_config"] or {}
            scraper = scraper_class(source_id=source_id, config=config)

            try:
                # Get URL to scrape (from source.url or config)
                scrape_url = source_url or config.get("base_url")
                if not scrape_url:
                    logger.error(f"No URL configured for source {source_name}")
                    failed_sources.append(f"{source_name} (no URL)")
                    continue

                logger.info(f"Scraping {scrape_url} with {scraper_class.__name__}...")

                async with scraper:
                    # BIP scrapers use scrape_bip() for multi-page + PDF extraction
                    if isinstance(scraper, BipRybnoScraper):
                        saved_ids = await scraper.scrape_bip(session)
                    # IMGW: o świeżości decyduje TERMIN ostrzeżenia, nie data
                    # publikacji — upał ogłoszony trzy dni temu wciąż obowiązuje.
                    # Filtr wieku po publikacji wyciąłby go, a `save_to_db`
                    # uznałby nieobecny wpis za odwołany. Wygasłe odrzuca parser.
                    elif isinstance(scraper, ImgwWarningsScraper):
                        payload = await scraper.fetch(scrape_url)
                        articles = await scraper.parse(payload, scrape_url)
                        saved_ids = await scraper.save_to_db(articles, session)
                    # RSS scrapers use feedparser, not HTML parsing
                    elif isinstance(scraper, RSSFeedScraper):
                        articles = await scraper.scrape_feed(scrape_url)
                        # Filter articles by date (only last 2 days).
                        # `max_age_days` w scraping_config przedłuża okno dla źródeł,
                        # w których liczy się data zdarzenia, a nie publikacji —
                        # wyłączenie prądu ogłoszone tydzień wcześniej wciąż dotyczy jutra
                        max_age_days = (source.get("scraping_config") or {}).get("max_age_days", 2)
                        articles = filter_recent_articles(articles, days=max_age_days)
                        saved_ids = await scraper.save_to_db(articles, session)
                    else:
                        # Standard HTML scrapers
                        html = await scraper.fetch(scrape_url)
                        articles = await scraper.parse(html, scrape_url)
                        # Filter articles by date (only last 2 days)
                        articles = filter_recent_articles(articles, days=2)
                        saved_ids = await scraper.save_to_db(articles, session)

                # NOWE i ODŚWIEŻONE liczymy osobno: `saved_ids` niesie oba
                # przypadki, więc re-scrape tego samego posta (drugi przebieg
                # dnia, aktualizacja wpisu Energi) zawyżał licznik świeżych.
                new_count = len(scraper.new_ids)
                updated_count = len(scraper.updated_ids)
                logger.info(
                    f"✓ {source_name}: {new_count} new articles saved"
                    f" ({updated_count} refreshed)"
                )
                total_saved += new_count
                total_updated += updated_count

                # Próba ORAZ sukces — źródło odpowiedziało (pusty wynik też)
                change = await source_health.record(session, source, ok=True)
                if change:
                    health_changes.append((source_name, change, None))

            except Exception as e:
                logger.error(f"✗ Failed to scrape {source_name}: {e}")
                failed_sources.append(f"{source_name} ({str(e)[:50]})")
                await session.rollback()
                # Do 11.10.2026 porażka nie zostawiała śladu w `sources` (audyt, F-019)
                try:
                    change = await source_health.record(session, source, ok=False, error=str(e))
                    if change:
                        health_changes.append((source_name, change, str(e)))
                except Exception as record_error:  # noqa: BLE001 — zapis stanu nie wywraca przebiegu
                    logger.error(f"Nie zapisano stanu źródła {source_name}: {record_error}")
                    await session.rollback()

    await engine.dispose()

    message = source_health.alert_text(health_changes)
    if message:
        send_admin_telegram(message)

    # Summary
    logger.info("\n" + "=" * 60)
    logger.info("ARTICLE UPDATE JOB SUMMARY")
    logger.info("=" * 60)
    logger.info(f"Total sources processed: {total_sources}")
    logger.info(f"Total new articles saved: {total_saved}")
    logger.info(f"Total existing articles refreshed: {total_updated}")
    logger.info(f"Failed sources: {len(failed_sources)}")
    if failed_sources:
        for failed in failed_sources:
            logger.warning(f"  - {failed}")
    logger.info("=" * 60)


def run_article_job():
    """Sync wrapper for async job"""
    asyncio.run(update_articles_job())


# Profile FB wpuszczone do przebiegu południowego mimo płatnego Apify. Wybrane
# rachunkiem, nie rodzajem: actor rozlicza się WYŁĄCZNIE za pobrany post
# (`PAID_ACTORS_PER_EVENT`, ~$0,007/szt.), więc koszt drugiego przebiegu jest
# wprost proporcjonalny do wolumenu profilu. Te dwa dają ~0,8 posta dziennie
# (≈ $0,3/mies.), podczas gdy „Facebook - Syla" to 8,6 posta dziennie — jej
# drugi przebieg wypchnąłby rachunek poza darmowy limit $5/mies.
MIDDAY_SOCIAL_SOURCES = [
    "Facebook - Rybno",                      # profil gminy — ogłoszenia urzędowe
    "Facebook - ZakladGospodarkiKomunalnej",  # odpady, woda
]


def run_midday_article_job():
    """Południowy przebieg — źródła darmowe + dwa profile FB gminy.

    Poranny scraping o 6:00 zastaje urząd, BIP, ZGK i Powiat jeszcze przed
    publikacją, więc briefing z 7:00 powstawał wyłącznie z materiału wczorajszego.

    Facebook był tu pomijany w całości z uzasadnieniem „profile publikują rano".
    Pomiar z 05.08.2026 to obalił: **83% postów FB powstaje po 8:00**, a średnie
    opóźnienie profilu gminy między publikacją a pojawieniem się na stronie
    wynosiło **35 godzin** (ZGK: 27 h). Ogłoszenie urzędu z południa czekało
    do następnego poranka — w serwisie, który nazywa się „na żywo".
    """
    asyncio.run(update_articles_job(
        exclude_types=["social_media"],
        include_names=MIDDAY_SOCIAL_SOURCES,
    ))


# Profile, po które sięgamy w trybie sztormowym. Syla jest tu, a nie w przebiegu
# południowym, świadomie: to najszybsze lokalne źródło w całym zestawie, ale
# płatne przez Apify, więc płacimy za nie tylko w dniu, w którym jest potrzebne.
STORM_SOCIAL_SOURCES = MIDDAY_SOCIAL_SOURCES + [
    "Facebook - Syla",   # najszybsze źródło o awariach w gminie
]


async def _storm_watch():
    """Sprawdź, czy dziś jest dzień sztormowy — i jeśli tak, dociągnij materiał."""
    from src.services import storm_policy, weather_alert
    from src.services.feed_policy import LOCAL_TZ, is_local_article
    from src.database.schema import Article

    now = datetime.utcnow()
    now_local = datetime.now(LOCAL_TZ)

    if not storm_policy.within_active_hours(now_local):
        return

    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with async_session() as session:
            # Hamulec odstępu liczony ze STANU BAZY, nie z licznika w pamięci —
            # przeżywa restart kontenera, a deploy nie zeruje budżetu.
            last_scraped = (await session.execute(
                select(Source.last_scraped).where(Source.name.in_(STORM_SOCIAL_SOURCES))
                .order_by(Source.last_scraped.desc()).limit(1)
            )).scalar_one_or_none()
            if not storm_policy.enough_gap(last_scraped, now):
                return

            since = now - timedelta(hours=storm_policy.LOOKBACK_H)
            rows = (await session.execute(
                select(Article, Source.name)
                .join(Source, Article.source_id == Source.id)
                .where(Article.scraped_at >= since)
            )).all()

            # „W gminie" rozstrzyga ta sama funkcja co feed i alerty — razem
            # z bramką obcego rejonu, żeby wyłączenie w cudzym Rybnie nie
            # uruchamiało płatnego przebiegu.
            outages = sum(
                1 for article, source_name in rows
                if (source_name or "").startswith("Energa")
                and storm_policy.is_ongoing(article.event_at, article.event_until, now)
                and is_local_article(source_name, article.title, article.content)
            )
            alert = any(
                weather_alert.is_weather_alert(article.title, article.content)
                and not weather_alert.expired(
                    article.title, article.content, article.published_at,
                    article.event_until, now,
                )
                for article, _ in rows
            )

        reason = storm_policy.storm_reason(outages, alert)
    finally:
        await engine.dispose()

    if not reason:
        return

    logger.warning(f"TRYB SZTORMOWY — {reason}. Dociągam materiał poza rozkładem.")
    await update_articles_job(
        exclude_types=["social_media"],
        include_names=STORM_SOCIAL_SOURCES,
    )
    logger.warning("Tryb sztormowy: przebieg zakończony — push zobaczy nowe wpisy w ciągu 15 min")


def run_storm_watch_job():
    """
    Wartownik pogodowy: co pół godziny pyta, czy dzień jest zwyczajny.

    Sam w sobie kosztuje jedno zapytanie SQL — płacimy dopiero wtedy, gdy
    odpowiedź brzmi „nie". Uzasadnienie i hamulce: `services/storm_policy.py`.
    """
    asyncio.run(_storm_watch())


def run_energa_job():
    """Scrapuje tylko źródła Energa (wyłączenia prądu) — częściej niż główny pipeline,
    bo komunikaty o awariach pojawiają się w ciągu dnia i tracą wartość po fakcie."""
    asyncio.run(update_articles_job(source_prefix="Energa"))


IMGW_SOURCE = "IMGW - ostrzeżenia meteo"


def run_imgw_job():
    """Ostrzeżenia meteo IMGW dla powiatu — co pół godziny. Jedno żądanie do
    publicznego API (JSON), bez modelu; ostrzeżenie żyje kilka–kilkanaście
    godzin, więc rozkład 6:00/13:00 gubiłby większość z nich."""
    asyncio.run(update_articles_job(source_filter=IMGW_SOURCE))


if __name__ == "__main__":
    # Test run
    run_article_job()
