from fastapi import BackgroundTasks, FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from src.database import get_session, Source, Article, Weather, DailySummary, Event
from src.models import ArticleOutput
from src.integrations.weather import WeatherService
from src.scheduler.scheduler import start_scheduler
from src.config import settings
from src.utils.logger import setup_logger
from datetime import datetime, timedelta
from typing import Optional
from src.api.endpoints import cinema
from src.api.weather import router as weather_router


# Auth & Users (Sprint 1)
from src.auth.routes import router as auth_router
from src.auth.dependencies import get_admin_user
from src.users.routes import router as users_router

# Newsletter (Sprint 2)
from src.newsletter.routes import router as newsletter_router

# GUS Stats with tier-based access (Sprint 3)
from src.api.endpoints.gus import router as gus_router

# Business / CEIDG directory (Sprint 3+)
from src.api.endpoints.business import router as business_router

# Zgłoszenie24 – Citizen Reports (Sprint 4)
from src.api.endpoints.reports import router as reports_router

# Push Notifications (Sprint 5C)
from src.api.endpoints.push import router as push_router

# Waste Schedule (Sprint 7 - Organizator.ai)
from src.api.endpoints.waste import router as waste_router

# Health Module (Clinic Schedules + Pharmacy Duties)
from src.api.endpoints.health import router as health_router

# Social media — propozycje postów dla n8n (backend buduje treść, n8n publikuje)
from src.api.endpoints.social import router as social_router

# AI Chat + Multi-Agent System (Sprint 6)
from src.api.endpoints.chat import router as chat_router
from src.ai.agents import (
    orchestrator, RedaktorAgent, UrzednikAgent,
    GUSAnalitykAgent, PrzewodnikAgent, StraznikAgent, OrganizatorAgent,
    KoordynatorAgent,
)

logger = setup_logger("API")

_docs = settings.API_DOCS_ENABLED
app = FastAPI(
    title="Centrum Operacyjne Mieszkańca API",
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

# CORS for frontend (use env var, fallback to localhost)
cors_origins = settings.CORS_ORIGINS.split(",") if settings.CORS_ORIGINS else [
    "http://localhost:3001",
    "http://localhost:3002",
    "http://localhost:3003",
    "http://localhost:3004",
    "http://localhost:3005",
    "http://localhost:5173"
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount static files for report uploads
from fastapi.staticfiles import StaticFiles
from pathlib import Path
uploads_dir = Path(__file__).parent.parent.parent / "uploads"
uploads_dir.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(uploads_dir)), name="uploads")

app.include_router(cinema.router, prefix="/api/cinema", tags=["cinema"])
app.include_router(weather_router)  # /api/weather/*

# Auth & Users routes (Sprint 1)
app.include_router(auth_router)  # /api/auth/*
app.include_router(users_router)  # /api/users/*

# Newsletter routes (Sprint 2)
app.include_router(newsletter_router)  # /api/newsletter/*

# GUS Stats routes (Sprint 3 - Enhanced GUS Dashboard)
app.include_router(gus_router)  # /api/stats/*

# Business / CEIDG directory routes
app.include_router(business_router)  # /api/business/*

# Zgłoszenie24 – Reports routes (Sprint 4)
app.include_router(reports_router)  # /api/reports/*

# Push Notifications routes (Sprint 5C)
app.include_router(push_router)  # /api/push/*

# Waste Schedule routes (Sprint 7) - /api/waste/towns, /api/waste/schedule
app.include_router(waste_router)

# Bus Timetable routes - /api/bus/timetable, /api/bus/status
from src.api.endpoints.bus import router as bus_router
app.include_router(bus_router)

# Health routes - /api/health/today, /api/health/clinics
app.include_router(health_router)

# AI Chat routes (Sprint 6) - /api/chat/message, /api/chat/history, /api/chat/agents
app.include_router(chat_router)

# Payments - Przelewy24 + BLIK
from src.api.endpoints.payments import router as payments_router
app.include_router(payments_router)  # /api/payments/*

# SEO — sitemap.xml (no /api/ prefix, standard location for Google)
from src.api.endpoints.seo import router as seo_router
app.include_router(seo_router)

from src.api.endpoints.voice import router as voice_router
app.include_router(voice_router)  # /api/voice/transcribe

app.include_router(social_router)  # /api/social/* — propozycje postów dla n8n

# Pomiar strony. Front jest SPA bez react-routera, więc log Caddy widzi tylko
# PIERWSZE żądanie HTML — bez tego endpointu nie wiadomo, co człowiek robi dalej.
from src.api.endpoints.analytics import router as analytics_router
app.include_router(analytics_router)  # /api/events

# Raporty naruszeń CSP (tryb raportowania, audyt E8) — publiczny zapis zagregowany
from src.api.endpoints.csp import router as csp_router
app.include_router(csp_router)  # /api/csp-report

# Webhook Resend — jedyne źródło `newsletter_logs.opened_at` / `clicked_at`.
from src.api.endpoints.newsletter_webhook import router as newsletter_webhook_router
app.include_router(newsletter_webhook_router)  # /api/newsletter/webhook/resend

# Sesje Rady Gminy — skróty obrad. Publiczne widzą wyłącznie skróty zatwierdzone
# przez człowieka; `/review/{token}` to strona akceptacji otwierana z maila.
from src.api.endpoints.council import router as council_router
app.include_router(council_router)  # /api/council/*
from src.api.endpoints.roads import router as roads_router
app.include_router(roads_router)  # /api/roads/review — decyzja redakcji o utrudnieniu
from src.api.endpoints.storm import router as storm_router
app.include_router(storm_router)  # /api/storm/review — zgoda redakcji na tryb sztormowy

# Role z zakresem (sołtys) i ogłoszenia sołectw — zdjęcie pisma → moderacja → artykuł
from src.api.endpoints.roles import router as roles_router
from src.api.endpoints.solectwa import router as solectwa_router
app.include_router(roles_router)  # /api/roles/*
app.include_router(solectwa_router)  # /api/solectwa/*

# Przegląd awarii dla belki „Prąd i woda” na pulpicie (trwające + 7 dni w przód)
from src.api.endpoints.outlook import router as outlook_router
app.include_router(outlook_router)  # /api/alerts/outlook

@app.on_event("startup")
async def startup_event():
    """Start scheduler and register AI agents on app startup"""
    if settings.SCHEDULER_ENABLED:
        start_scheduler()
    else:
        # Środowisko lokalne: API działa, zadania nie ruszają. Patrz komentarz
        # przy SCHEDULER_ENABLED w config.py — chodzi o Apify, OpenAI i push
        logger.warning(
            "SCHEDULER_ENABLED=false — harmonogram zadań NIE wystartował "
            "(scraping, AI, alerty push i newslettery są wyłączone)"
        )
    # Register all AI agents with the orchestrator
    for agent_cls in [RedaktorAgent, UrzednikAgent, GUSAnalitykAgent, PrzewodnikAgent,
                      StraznikAgent, OrganizatorAgent, KoordynatorAgent]:
        orchestrator.register_agent(agent_cls())

@app.get("/health")
async def health_check():
    """Stan dla deployu i monitoringu (audyt 11.10.2026, F-034).

    Do 11.10 odpowiadało stałym „ok” — także wtedy, gdy baza leżała, czyli każda
    trasa z danymi dawała 500. Dziś: `SELECT 1` z limitem 3 s (503, gdy baza nie
    odpowiada) i informacja, czy harmonogram jobów chodzi.
    """
    import asyncio
    from fastapi.responses import JSONResponse
    from sqlalchemy import text
    from src.database.connection import async_session
    from src.scheduler.scheduler import scheduler

    async def _ping() -> None:
        async with async_session() as session:
            await session.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_ping(), timeout=3)
        database = "ok"
    except Exception as exc:  # noqa: BLE001
        logger.error(f"/health: baza nie odpowiada ({type(exc).__name__}: {exc})")
        database = "error"

    body = {
        "status": "ok" if database == "ok" else "error",
        "database": database,
        # „disabled” lokalnie (SCHEDULER_ENABLED=false) to stan poprawny, nie awaria
        "scheduler": ("running" if scheduler.running else "stopped") if settings.SCHEDULER_ENABLED else "disabled",
    }
    return JSONResponse(body, status_code=200 if database == "ok" else 503)

@app.get("/api/sources")
async def get_sources(session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Source))
    sources = result.scalars().all()
    return {"sources": sources}

def _scope_of(article, source_name: Optional[str]) -> str:
    """
    Zasięg wpisu dla układu zakładki Wiadomości: „gmina" / „okolice" / „region".

    Ta sama kolejność zaufania co w rankingu (`feed_policy.locality_factor`)
    i w nagłówku briefingu (`_mark_local_articles`): ocena z kategoryzacji,
    gdy jest; dla wpisów bez oceny — źródło i nazwa w treści (`article_scope`).
    """
    from src.services.feed_policy import MIN_ARTICLE_LOCALITY, article_scope

    locality = getattr(article, "locality", None)
    if locality is not None:
        if locality >= MIN_ARTICLE_LOCALITY:
            return "gmina"
        return "okolice" if locality == 2 else "region"
    label = article_scope(source_name, article.title, article.content)  # brak oceny — patrz wyżej
    return {"gmina Rybno": "gmina", "okolice": "okolice"}.get(label, "region")


@app.get("/api/articles", response_model=list[ArticleOutput])
async def get_articles(
    limit: int = 50,
    per_source: int = 5,
    location: Optional[str] = None,
    session: AsyncSession = Depends(get_session)
):
    """
    Get articles with filtering and grouping.

    Kolejność feedu nie jest czysto chronologiczna — liczy się świeżość
    przemnożona przez wagę źródła, a wpisy z tego samego źródła są przeplatane
    (src/services/feed_policy.py). Bez tego pierwsza piątka zawsze pochodziła
    z jednego profilu FB publikującego kilkanaście razy dziennie.

    O tym, CO należy dziś do feedu, rozstrzyga `feed_policy.in_feed_window`.
    Parametr `days` zniknął 16.09.2026: wiek wpisu jest regułą POLITYKI
    (`NEWS_MAX_AGE_DAYS`), jedną dla feedu, kafla i strony głównej — a jako
    parametr zapytania znaczył co innego dla każdego z tych trzech miejsc
    i liczył się od `scraped_at`, czyli od momentu, który re-scrape nadpisuje.

    Args:
        limit: Maximum total articles to return (default: 50)
        per_source: Maximum articles per source (default: 5)
        location: Miejscowość czytelnika. Nie filtruje i nie zmienia kolejności —
            wypełnia `concerns_location`, czyli odpowiedź na pytanie „czy ta
            awaria dotyczy MOJEJ wsi". 25.08.2026 mieszkaniec Żabin dostawał na
            stronie głównej czerwoną ramkę o czterech adresach przy ulicy
            Wyzwolenia w Rybnie. Push tę bramkę ma od 24.08
            (`push_subscriptions.location`), strona nie miała jej wcale.
    """
    from sqlalchemy import func

    from src.services import alert_policy
    from src.services.feed_policy import (
        MAX_PINNED,
        SOURCE_POOL,
        article_score,
        cap_per_source,
        collapse_duplicates,
        diversify,
        feed_window_conditions,
        fetch_article_embeddings,
        in_feed_window,
        is_pinned_alert,
        publishable_conditions,
        source_label,
        story_key,
        source_window_order,
    )

    now = datetime.utcnow()

    # Use window function to rank articles per source
    # Które wpisy źródło w ogóle wystawia do okna `per_source` — polityka,
    # nie prywatna reguła endpointu: miejsce, potem odległość od OKNA zdarzenia
    # (trwające = zero), potem świeżość pobrania. Patrz `source_window_order`.
    row_number = func.row_number().over(
        partition_by=Article.source_id,
        order_by=source_window_order(Article, now),
    ).label('row_num')

    # Subquery with row numbers

    subquery = (
        select(Article.id, row_number)
        # Okno feedu: wiadomość żyje trzy doby lokalne od PUBLIKACJI, zapowiedź
        # czeka w kalendarzu i wchodzi w przeddzień terminu, a wcześniej wolno
        # stać wyłącznie awarii i sprawie urzędowej dotyczącej gminy. Warunek
        # SQL jest celowo szerszy — ostatecznie orzeka `in_feed_window` niżej,
        # bo rodzaj zdarzenia i miejsce czyta się z TREŚCI, nie z kolumn.
        .where(feed_window_conditions(Article, now))
        .where(*publishable_conditions(Article))  # filler i cudze reklamy poza feedem
        .subquery()
    )

    # Main query - join with subquery to filter by row_num <= per_source
    # `SOURCE_POOL`, nie `per_source`: TU zbieramy tylko pulę kandydatów, żeby
    # zapytanie nie ciągnęło archiwum. Limit feedu nakłada `cap_per_source` na
    # samym końcu — patrz komentarz przy tej funkcji.
    result = await session.execute(
        select(Article, Source.name)
        .join(Source, Article.source_id == Source.id)
        .join(subquery, Article.id == subquery.c.id)
        .where(subquery.c.row_num <= SOURCE_POOL)
    )

    rows = [row for row in result if in_feed_window(row[0], now)]

    # Ten sam materiał z dwóch źródeł (oba kanały Energi, przedruki) — raz.
    # Kolejność wejściowa musi już być rankingiem, więc najpierw sortujemy.
    rows.sort(
        key=lambda row: article_score(
            row[0].published_at, row[0].scraped_at, row[1], now,
            row[0].event_at, row[0].event_until, row[0].content_score,
            row[0].locality, row[0].title, row[0].content,
        ),
        reverse=True,
    )
    # Oś semantyczna powtórek: jedno zapytanie o osadzenia całej puli. Wpis bez
    # osadzenia (materiał świeższy niż ostatni przebieg `embedding_job`) traci
    # tę oś, ale nie wypada z deduplikacji — orzekają wtedy czas, miejsce i tekst.
    embeddings = await fetch_article_embeddings(session, [row[0].id for row in rows])
    rows = collapse_duplicates(
        rows,
        key_of=lambda row: story_key(row[0], embeddings.get(row[0].id)),
    )

    # Bramka POJEMNOŚCI — tu, a nie w SQL. Materiał jest już uporządkowany
    # rankingiem i odsiany z wpisów, które dziś do feedu nie należą, więc źródło
    # oddaje swoje miejsca najlepszym wpisom, jakie ma, zamiast pierwszym pięciu
    # z kolejki liczonej przed wszystkim.
    rows = cap_per_source(rows, per_source, key=lambda row: row[0].source_id)

    # Awarie dotyczące najbliższych godzin zostają na górze — reszta wg rankingu
    pinned, regular = [], []
    for article, source_name in rows:
        bucket = pinned if is_pinned_alert(
            article.category, article.published_at, article.scraped_at, now,
            article.event_at, article.event_until,
            article.title, article.content, article.locality,
        ) else regular
        bucket.append((article, source_name))

    # Blok przypięty ma twardy limit: przy wichurze Energa wypuszcza kilkanaście
    # wyłączeń naraz i feed zamieniał się w listę awarii. Nadmiar nie znika —
    # wraca do zwykłego rankingu, gdzie i tak stoi wysoko.
    overflow = pinned[MAX_PINNED:]
    pinned = pinned[:MAX_PINNED]
    regular = sorted(
        regular + overflow,
        key=lambda row: article_score(
            row[0].published_at, row[0].scraped_at, row[1], now,
            row[0].event_at, row[0].event_until, row[0].content_score,
            row[0].locality, row[0].title, row[0].content,
        ),
        reverse=True,
    )

    # Przeplot także wewnątrz bloku awarii — trzy wyłączenia prądu z jednego
    # kanału nie mogą zepchnąć wypadku drogowego pod linię zgięcia
    pinned = diversify(pinned, key=lambda row: row[0].source_id)
    ordered = pinned + diversify(
        regular, key=lambda row: row[0].source_id, preceding=pinned
    )

    # Map results to ArticleOutput with source_name
    pinned_ids = {article.id for article, _ in pinned}
    articles = []
    for article, source_name in ordered[:limit]:
        article_dict = article.model_dump()
        article_dict['source_name'] = source_name
        article_dict['source_label'] = source_label(source_name)
        article_dict['is_pinned'] = article.id in pinned_ids
        article_dict['alert_places'] = list(
            alert_policy.places_in(article.title, article.content)
        )
        article_dict['concerns_location'] = alert_policy.concerns(
            location, article.title, article.content
        )
        article_dict['scope'] = _scope_of(article, source_name)
        articles.append(ArticleOutput(**article_dict))

    return articles


@app.delete("/api/articles/{article_id}")
async def takedown_article(
    article_id: int,
    session: AsyncSession = Depends(get_session),
    user=Depends(get_admin_user),
):
    """
    Notice-and-takedown: trwale usuwa artykuł wraz z jego embeddingami RAG
    (żądania usunięcia treści — prawo autorskie / wizerunek / art. 17 RODO).
    Wymaga roli administratora.
    """
    from sqlalchemy import text as sql_text

    result = await session.execute(select(Article).where(Article.id == article_id))
    article = result.scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="Artykuł nie został znaleziony")

    title = article.title
    await session.execute(sql_text(
        "DELETE FROM document_embeddings WHERE source_type = 'article' AND source_id = :aid"
    ), {"aid": article_id})
    # Klucze obce bez ON DELETE: do 12.10.2026 takedown wpisu sołectwa albo
    # wpisu, z którego powstało wydarzenie, kończył się błędem 500 — ścieżka
    # awaryjna padała dokładnie wtedy, gdy była potrzebna. Ogłoszenie sołectwa
    # zostaje jako ODWOŁANE (z historią), wydarzenia znikają z kalendarza.
    await session.execute(sql_text(
        "UPDATE solectwo_posts SET article_id = NULL, "
        "status = CASE WHEN status = 'published' THEN 'withdrawn' ELSE status END, "
        "withdrawn_at = coalesce(withdrawn_at, now() AT TIME ZONE 'utc'), "
        "withdraw_reason = coalesce(withdraw_reason, 'Usunięte na żądanie (notice-and-takedown)') "
        "WHERE article_id = :aid"
    ), {"aid": article_id})
    await session.execute(sql_text(
        "DELETE FROM document_embeddings WHERE source_type = 'event' AND source_id IN "
        "(SELECT id FROM events WHERE source_article_id = :aid)"
    ), {"aid": article_id})
    await session.execute(sql_text(
        "UPDATE events SET canonical_id = NULL WHERE canonical_id IN "
        "(SELECT id FROM events WHERE source_article_id = :aid)"
    ), {"aid": article_id})
    await session.execute(sql_text("DELETE FROM events WHERE source_article_id = :aid"), {"aid": article_id})
    await session.delete(article)
    await session.commit()

    return {"status": "deleted", "article_id": article_id, "title": title}


@app.post("/api/admin/storm-run")
async def force_storm_run(
    background: BackgroundTasks,
    force: bool = False,
    session: AsyncSession = Depends(get_session),
    user=Depends(get_admin_user),
):
    """
    Ręczne wymuszenie przebiegu sztormowego — „ściągnij Facebooka TERAZ".

    Wartownik (`storm_watch`, co 10 min) pyta o zgodę na Telegramie na podstawie feedu Energi
    i ostrzeżeń IMGW. Ale 22.08.2026 pokazało, że człowiek wie o awarii wcześniej
    niż jakikolwiek automat: mieszkańcy pisali o braku wody, a żadne źródło
    maszynowe o wodzie nie mówi — Energa zna wyłącznie prąd. Ten endpoint jest
    dla takiej chwili.

    Hamulec odstępu (`storm_policy.MIN_GAP_H`) obowiązuje domyślnie i tutaj:
    plan Apify to 5 US$/mies., a cykl 22.06–21.07 zamknął się PONAD limitem.
    `force=true` go pomija — świadomie, bo czasem trzeba.

    Scrapowanie idzie w tle: aktor Apify chodzi minutami, a żądanie nie ma na
    co czekać. Efekt zobaczysz w feedzie, a push (jeśli to awaria) w ciągu
    kwadransa — `alert_push_job` czyta tekst, nie kategorię.
    """
    from src.scheduler.article_job import STORM_SOCIAL_SOURCES, update_articles_job
    from src.services import storm_policy

    now = datetime.utcnow()
    last_scraped = (await session.execute(
        select(Source.last_scraped).where(Source.name.in_(STORM_SOCIAL_SOURCES))
        .order_by(Source.last_scraped.desc()).limit(1)
    )).scalar_one_or_none()

    if not force and not storm_policy.enough_gap(last_scraped, now):
        minut = int((timedelta(hours=storm_policy.MIN_GAP_H) - (now - last_scraped)).total_seconds() // 60)
        raise HTTPException(
            status_code=429,
            detail=(
                f"Profile pobrano {last_scraped:%H:%M} UTC — odstęp "
                f"{storm_policy.MIN_GAP_H} h minie za {minut} min. "
                f"Użyj ?force=true, jeśli to nie może czekać."
            ),
        )

    # Korutynę podajemy wprost — Starlette sam ją doczeka w pętli. Owijanie
    # w `asyncio.run` byłoby proszeniem się o „loop already running".
    background.add_task(
        update_articles_job,
        exclude_types=["social_media"],
        include_names=STORM_SOCIAL_SOURCES,
    )
    return {
        "status": "started",
        "sources": STORM_SOCIAL_SOURCES,
        "forced": force,
        "last_scraped": last_scraped.isoformat() if last_scraped else None,
        "note": "Przebieg chodzi w tle. Push o awarii pójdzie w ciągu 15 min.",
    }


@app.get("/api/summary/daily")
async def get_latest_daily_summary(session: AsyncSession = Depends(get_session)):
    """Get the most recent daily summary"""
    result = await session.execute(
        select(DailySummary)
        .order_by(DailySummary.date.desc())
        .limit(1)
    )
    summary = result.scalar_one_or_none()

    if not summary:
        raise HTTPException(
            status_code=404,
            detail="No daily summary found. Summaries are generated daily at 6:00 AM."
        )

    return {
        "id": summary.id,
        "date": summary.date.strftime("%Y-%m-%d"),
        "headline": summary.headline,
        "content": summary.content,
        "generated_at": summary.generated_at
    }

@app.get("/api/summary/daily/{date}")
async def get_daily_summary_by_date(
    date: str,
    session: AsyncSession = Depends(get_session)
):
    """
    Get daily summary for a specific date

    Args:
        date: Date in format YYYY-MM-DD (e.g., "2026-01-10")
    """
    try:
        # Parse date string
        target_date = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid date format. Use YYYY-MM-DD (e.g., '2026-01-10')"
        )

    # Query for summary on that date
    result = await session.execute(
        select(DailySummary)
        .where(DailySummary.date == target_date)
    )
    summary = result.scalar_one_or_none()

    if not summary:
        raise HTTPException(
            status_code=404,
            detail=f"No daily summary found for date: {date}"
        )

    return {
        "id": summary.id,
        "date": summary.date.strftime("%Y-%m-%d"),
        "headline": summary.headline,
        "content": summary.content,
        "generated_at": summary.generated_at
    }

@app.get("/api/events")
async def get_upcoming_events(
    limit: int = 50,
    session: AsyncSession = Depends(get_session)
):
    """Get upcoming events with source name (scraped from)"""
    from src.services.feed_policy import visible_event_conditions
    from src.services.time_span import local_day_bounds

    # Początek DZISIEJSZEJ doby LOKALNEJ, nie UTC. Wpis całodniowy stoi na
    # lokalnej północy, czyli 22:00 UTC dnia poprzedniego — przy granicy
    # liczonej w UTC wypadał z kalendarza w dniu, w którym się odbywał
    # (5.09.2026: „VI Leśny Nocny Bieg" zniknął rano w sobotę biegu).
    today_start, _ = local_day_bounds()

    result = await session.execute(
        select(Event, Source.name.label("source_name"))
        .outerjoin(Article, Event.source_article_id == Article.id)
        .outerjoin(Source, Article.source_id == Source.id)
        .where(Event.event_date >= today_start)
        # powtórki scalone i wydarzenia spoza powiatu zostają w bazie, ale nie
        # w kalendarzu — `feed_policy.visible_event_conditions`
        .where(*visible_event_conditions(Event))
        .order_by(Event.event_date.asc())
        .limit(limit)
    )
    rows = result.all()
    output = []
    for event, source_name in rows:
        d = event.dict()
        d["source_name"] = source_name
        # Znacznik strefy jest tu KONIECZNY, odkąd `event_date` trzyma naiwny UTC
        # (jak reszta bazy). Bez „Z" przeglądarka czyta „2026-08-27T08:00:00" jako
        # czas lokalny i pokazuje sesję Rady o 8:00 zamiast o 10:00 — a wpis
        # całodniowy (22:00 dnia poprzedniego w UTC) wyglądałby na wieczór
        # przeddzień i `isAllDay` przestałoby go rozpoznawać.
        # Front mapuje `event_date` w jednym miejscu (`useEvents.ts`) i przepuszcza
        # przez `new Date(...)`, więc oznaczona strefa wystarcza — bez niej ta sama
        # data znaczyłaby co innego po obu stronach.
        for pole in ("event_date", "end_date"):
            wartosc = d.get(pole)
            if isinstance(wartosc, datetime):
                d[pole] = wartosc.isoformat() + "Z"
        output.append(d)
    return output


@app.get("/api/traffic")
async def get_traffic(session: AsyncSession = Depends(get_session)):
    """
    Get real-time traffic data from cache (refreshed every 4h by scheduler)

    Data is fetched from Gemini Grounding API and cached in database.
    Cache is refreshed every 4 hours (6:00, 10:00, 14:00, 18:00, 22:00, 2:00).
    """
    from src.database.schema import TrafficCache
    from src.integrations.traffic_service import TrafficService

    from datetime import datetime, timedelta

    # Query latest cache entry (current or most recent when TTL expired)
    result = await session.execute(
        select(TrafficCache)
        .order_by(TrafficCache.fetched_at.desc())
        .limit(1)
    )
    cache_entry = result.scalar_one_or_none()

    if cache_entry:
        expires_at = cache_entry.fetched_at + timedelta(seconds=cache_entry.ttl_seconds)
        data = dict(cache_entry.data)
        data["fetched_at"] = cache_entry.fetched_at.isoformat()
        data["is_expired"] = datetime.utcnow() > expires_at
        return data

    # Fallback: no cache at all - return static fallback data
    service = TrafficService()
    fallback_data = service._get_fallback_data()
    result = fallback_data.dict()
    result["is_expired"] = True
    return result


# ======================
# Legacy GUS Statistics Endpoints - REMOVED (2026-02-17)
# ======================
# All GUS endpoints moved to src/api/endpoints/gus.py (database-first architecture)
# - OLD: /api/stats/demographics, /api/stats/employment, /api/stats/business
# - OLD: /api/stats/sync-gus, /api/stats/variables, /api/stats/update
# - NEW: /api/stats/overview, /api/stats/section/{section_key}, /api/stats/variable/{var_key}/detail
# - NEW: /api/stats/categories, /api/stats/variables/list, /api/stats/freshness
# See: backend/src/api/endpoints/gus.py (tier-based access, 88 variables, database-first)
