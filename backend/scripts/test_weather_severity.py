"""
Pogoda na pierwszym miejscu tylko mocna i sprawdzona (`weather_alert.is_severe`, 2026-12-18).

15.12.2026 gołoledź przegrała nagłówek ze ścieżką o pszczołach, a push nie poszedł wcale.
Odwrotny błąd byłby gorszy: każda mgła w nagłówku, jak Energa w sierpniu. Test pilnuje obu stron:
  1. WAGA     — tabela zjawisko × stopień, pewność ≥ 80%, wyłącznie kanał IMGW;
  2. NAGŁÓWEK — produkcyjny `_select_top_article` na rekordach z 15 i 16.12;
  3. PUSH     — 12 h przed, 7–21 (3. stopień zawsze);
  4. (--db)   — job: jedno powiadomienie na ostrzeżenie, drugie tylko przy wyższym stopniu.

Push jest podmieniony — test niczego nie wysyła. `--db` WYŁĄCZNIE na bazie tymczasowej/CI.

    cd backend && python -m scripts.test_weather_severity [--db]
"""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.ai.summary_generator import RecentHeadline, SummaryGenerator
from src.scrapers.imgw_warnings import warning_to_article
from src.services import weather_alert as wa
from src.services.feed_policy import is_pinned_alert, topic_signature

results: list = []


def check(label, ok, detail=""):
    print(f"   {'✅' if ok else '❌'} {label}{(' — ' + str(detail)) if detail else ''}")
    results.append(bool(ok))


def warning(name, level, prob=80, start="2026-12-15 15:00:00", end="2026-12-15 22:00:00", id="Sk1"):
    """Przez prawdziwy scraper — zmiana formatu tytułu ma tu zaczerwienić test."""
    return warning_to_article({
        "id": id, "nazwa_zdarzenia": name, "stopien": str(level), "prawdopodobienstwo": str(prob),
        "obowiazuje_od": start, "obowiazuje_do": end, "opublikowano": "2026-12-14 12:05:00",
        "tresc": "Prognozowane są opady śniegu i śniegu z deszczem szybko przechodzące w marznącą mżawkę.",
        "komentarz": "Brak", "biuro": "Centralne Biuro Prognoz Meteorologicznych", "teryt": ["2803"],
    })


def severe(name, level, prob=80):
    item = warning(name, level, prob)
    return wa.is_severe(item["title"], item["content"])


def row(id, category, data, locality):
    return SimpleNamespace(
        id=id, source_id=id, category=category, title=data["title"], display_title=None,
        content=data["content"], summary=None, locality=locality,
        published_at=data.get("published_at"), scraped_at=data.get("published_at"),
        event_at=data.get("event_at"), event_until=data.get("event_until"),
    )


def section_severity():
    print("\n1️⃣  Waga")
    table = [  # zjawisko, od którego stopnia mocne
        ("Opady marznące", 1), ("Intensywne opady deszczu", 2), ("Intensywne opady śniegu", 2),
        ("Zawieje / zamiecie śnieżne", 2), ("Burze z gradem", 2), ("Silny wiatr", 2), ("Oblodzenie", 2),
        ("Gęsta mgła", 3), ("Mgła intensywnie osadzająca szadź", 3), ("Przymrozki", 3),
        ("Silny mróz", 3), ("Upał", 3), ("Roztopy", 3),
    ]
    for name, needed in table:
        got = [lvl for lvl in (1, 2, 3) if severe(name, lvl)]
        check(f"{name}: od {needed}. stopnia", got == list(range(needed, 4)), got)
    check("pewność 75% nie wystarcza", not severe("Opady marznące", 2, 75))
    check("przedruk z Facebooka nie jest źródłem", not wa.is_severe(
        "⚠️ Uwaga! IMGW ostrzega: opady marznące 2. stopnia", "prawdopodobieństwo 90%"))


def section_headline():
    print("\n2️⃣  Nagłówek i góra feedu (rekordy z produkcji)")
    ice = row(8033, "Awaria", warning("Opady marznące", 1), 2)
    fog = row(8097, "Bezpieczeństwo", warning(
        "Gęsta mgła", 1, start="2026-12-16 15:00:00", end="2026-12-17 10:00:00"), 2)
    body = "Treść wpisu testowego, wystarczająca do ułożenia nagłówka dnia."
    bees = row(1, "Edukacja", {"title": "Ścieżka edukacyjna o dzikich pszczołach w Koszelewkach",
                               "content": body, "published_at": datetime(2026, 12, 15, 4)}, 3)
    outage = row(2, "Awaria", {"title": "Awaria wodociągu w Rybnie", "content": "Brak wody w Rybnie. " + body,
                               "published_at": datetime(2026, 12, 15, 4)}, 3)

    def top(items, now, recent=()):
        gen = SummaryGenerator.__new__(SummaryGenerator)
        gen._source_names = {}
        gen._mark_local_articles(items)
        groups = {}
        for item in items:
            groups.setdefault(item.category, []).append(item)
        return gen._select_top_article(groups, now, list(recent)).id

    d15, d14, d16 = (datetime(2026, 12, d, 6) for d in (15, 14, 16))
    check("15.12: gołoledź wygrywa z pszczołami", top([bees, ice], d15) == 8033)
    check("14.12: na dzień przed — jeszcze nie", top([bees, ice], datetime(2026, 12, 14, 12, 30)) == 1)
    check("trwająca awaria wody w gminie wygrywa z gołoledzią", top([ice, outage], d15) == 2)
    check("16.12: mgła 1. stopnia nie wchodzi do nagłówka", top([bees, fog], d16) == 1)
    same = RecentHeadline(topic_signature(ice.title), 8033, None, ice.title)
    other = RecentHeadline(topic_signature(ice.title), 7000, None, ice.title)
    check("to samo ostrzeżenie nie otwiera drugiego briefingu", top([bees, ice], d15, [same]) == 1)
    check("inna gołoledź kilka dni później — tak", top([bees, ice], d15, [other]) == 8033)
    worse = row(8033, "Awaria", warning("Opady marznące", 2), 2)
    check("ten sam wpis z wyższym stopniem — tak", top([bees, worse], d15, [same]) == 8033)

    def pinned(a, now):
        return is_pinned_alert(a.category, a.published_at, a.scraped_at, now, a.event_at, a.event_until,
                               a.title, a.content, a.locality)
    check("gołoledź na górze feedu", pinned(ice, d15))
    check("mgła 1. stopnia już nie", not pinned(fog, d16))
    check("po końcu ostrzeżenia gołoledź schodzi", not pinned(ice, d14 + timedelta(days=3)))


def section_push():
    print("\n3️⃣  Push: kiedy")
    ice = warning("Opady marznące", 1)

    def due(item, now):
        return wa.push_due(item["title"], item["content"], item["event_at"], item["event_until"], now)
    check("dzień wcześniej — nie", not due(ice, datetime(2026, 12, 14, 12)))
    check("15.12 o 6:59 — jeszcze cisza", not due(ice, datetime(2026, 12, 15, 5, 59)))
    check("15.12 o 7:00 — tak", due(ice, datetime(2026, 12, 15, 6, 0)))
    check("po zakończeniu — nie", not due(ice, ice["event_until"]))
    night = dict(start="2026-12-15 23:30:00", end="2026-12-16 06:00:00")
    at = datetime(2026, 12, 15, 21, 30)  # 22:30 lokalnie
    check("w nocy 2. stopień czeka", not due(warning("Intensywne opady śniegu", 2, **night), at))
    check("w nocy 3. stopień budzi", due(warning("Intensywne opady śniegu", 3, **night), at))
    check("mgła 1. stopnia nigdy", not due(warning("Gęsta mgła", 1), datetime(2026, 12, 15, 12)))


async def section_db():
    print("\n4️⃣  Job pusha i zapis IMGW na bazie")
    from sqlalchemy import text

    from src.database.connection import async_session
    from src.scheduler import alert_push_job as job
    from src.scrapers.imgw_warnings import ImgwWarningsScraper

    sent = []

    async def fake_send(**kw):
        sent.append(kw)
        return 1

    real_send, real_hours = job.push_service.send_to_category, wa.PUSH_HOURS
    job.push_service.send_to_category = fake_send
    wa.PUSH_HOURS = (0, 24)
    now = datetime.utcnow()
    fmt = "%Y-%m-%d %H:%M:%S"
    from src.services.time_span import to_local
    span = dict(start=to_local(now + timedelta(hours=2)).strftime(fmt),
                end=to_local(now + timedelta(hours=9)).strftime(fmt))

    async def save(level, id, name="Opady marznące"):
        async with async_session() as s:
            item = warning(name, level, id=id, **span)
            item["published_at"] = now
            await ImgwWarningsScraper(source_id=sid, config={}).save_to_db([item], s)
            await s.execute(text("UPDATE articles SET processed = true, category = 'Awaria', locality = 2, "
                                 "content_score = 5 WHERE source_id = :s"), {"s": sid})
            await s.commit()

    async with async_session() as s:
        sid = (await s.execute(text(
            "INSERT INTO sources (name, type, url, status, created_at) VALUES "
            "('QA-IMGW-WAGA', 'api', 'https://example.invalid', 'active', now()) RETURNING id"))).scalar()
        await s.commit()
    try:
        await save(1, "QA1")
        await job.run_alert_push_async()
        await job.run_alert_push_async()
        mine = [k for k in sent if "IMGW" in k["title"]]
        check("jedno powiadomienie mimo dwóch przebiegów", len(mine) == 1,
              mine and f"{mine[0]['title']} | {mine[0]['body']}")
        check("do wszystkich, z nazwą powiatu", mine and mine[0]["places"] is None
              and "powiat działdowski" in mine[0]["body"])
        await save(1, "QA2")   # IMGW przedłuża pod nowym numerem
        await job.run_alert_push_async()
        check("przedłużenie nie budzi drugi raz", len([k for k in sent if "IMGW" in k["title"]]) == 1)
        await save(2, "QA3")
        await job.run_alert_push_async()
        mine = [k for k in sent if "IMGW" in k["title"]]
        check("wyższy stopień — drugie powiadomienie", len(mine) == 2 and "2. stopień" in mine[-1]["body"])
        async with async_session() as s:
            n = (await s.execute(text("SELECT count(*) FROM articles WHERE source_id=:s"), {"s": sid})).scalar()
        check("wszystko w jednym wpisie", n == 1, n)
        await save(1, "QA4", "Gęsta mgła")
        await job.run_alert_push_async()
        check("mgła 1. stopnia bez powiadomienia", len([k for k in sent if "IMGW" in k["title"]]) == 2)
    finally:
        job.push_service.send_to_category, wa.PUSH_HOURS = real_send, real_hours
        async with async_session() as s:
            await s.execute(text("DELETE FROM articles WHERE source_id = :s"), {"s": sid})
            await s.execute(text("DELETE FROM sources WHERE id = :s"), {"s": sid})
            await s.commit()


def main() -> int:
    section_severity()
    section_headline()
    section_push()
    if "--db" in sys.argv:
        asyncio.run(section_db())
    print(f"\n{sum(results)}/{len(results)} zgodnych")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
