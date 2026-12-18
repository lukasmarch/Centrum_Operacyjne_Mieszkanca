"""
Zgoda redakcji na tryb sztormowy (`services/storm_alerts.py`, 2026-12-18).

14–16.12.2026 ostrzeżenia IMGW uruchomiły osiem płatnych przebiegów bez pytania
i wyczerpały limit Apify. Test pilnuje, że:
  1. SYGNAŁY — IMGW, bieżąca Energa i wypadek w gminie pytają, reszta milczy;
  2. OKNO    — zgoda na zapowiedź nie płaci przed zdarzeniem i ma koniec;
  3. (--db)  — bez „Akceptuj” nie rusza NIC, pytanie idzie raz, GET nie decyduje.

Telegram, Apify i scraping są podmienione — test niczego nie wysyła i nie płaci.
Wiersze testowe (klucz `qa-sztorm:…`) są kasowane na końcu.

    cd backend && python -m scripts.test_storm_alerts [--db]
"""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.database.schema import StormAlert
from src.services import storm_alerts as sa

results: list = []


def check(label, ok, detail=""):
    print(f"   {'✅' if ok else '❌'} {label}{(' — ' + str(detail)) if detail else ''}")
    results.append(bool(ok))


def art(title, content="", at=None, until=None, published=None, ext=None):
    return SimpleNamespace(title=title, content=content, event_at=at, event_until=until,
                           published_at=published, scraped_at=published, external_id=ext)


# Prawdziwe rekordy z produkcji (8033 i 8097), czasy UTC
ICE = art(
    "Ostrzeżenie meteorologiczne IMGW 1. stopnia: opady marznące — powiat działdowski",
    "Ostrzeżenie meteorologiczne IMGW 1. stopnia dla powiatu działdowskiego: Opady marznące.\n"
    "Obowiązuje od 15.12 15:00 do 15.12 22:00 (prawdopodobieństwo 80%).\nPrognozowane są opady śniegu.",
    datetime(2026, 12, 15, 14), datetime(2026, 12, 15, 21), datetime(2026, 12, 14, 11, 5),
    "imgw:2803:opady-marznace:Sk20261214110541999",
)
NOW = datetime(2026, 12, 14, 11, 47)      # chwila pierwszego płatnego przebiegu
BIEZACE = "Energa - wyłączenia bieżące (RSS)"
PLANOWE = "Energa - wyłączenia planowane (RSS)"


def outage(place, now=NOW):
    return art("Wyłączenie awaryjne - Region Mława - Rybno gmina wiejska", place,
               now - timedelta(hours=1), now + timedelta(hours=2), now)


def section_signals():
    print("\n1️⃣  Sygnały")
    sig = sa.signals_from([(ICE, sa.IMGW_SOURCE)], NOW)
    check("ostrzeżenie IMGW pyta", len(sig) == 1 and sig[0].kind == "imgw", sig and sig[0].key)
    check("po końcu ostrzeżenia cisza", not sa.signals_from([(ICE, sa.IMGW_SOURCE)], ICE.event_until))
    worse = SimpleNamespace(**{**vars(ICE), "title": ICE.title.replace("1. stopnia", "2. stopnia")})
    check("wyższy stopień to nowe pytanie",
          sa.signals_from([(worse, sa.IMGW_SOURCE)], NOW)[0].key != sig[0].key)

    one = sa.signals_from([(outage("Koszelewy"), BIEZACE)], NOW)
    two = sa.signals_from([(outage("Koszelewy"), BIEZACE), (outage("Hartowiec"), BIEZACE)], NOW)
    check("jedno bieżące wyłączenie pyta", len(one) == 1 and one[0].kind == "energa", one and one[0].detail)
    check("seria to nowe pytanie, ale jedno", len(two) == 1 and two[0].key != one[0].key, two and two[0].label)
    check("prace planowe nie pytają", not sa.signals_from([(outage("Koszelewy"), PLANOWE)], NOW))
    foreign = art("Wyłączenie awaryjne - Region Gostynin - Rybno gmina wiejska", "Antosin", NOW, None, NOW)
    check("cudze Rybno nie pyta", not sa.signals_from([(foreign, BIEZACE)], NOW))

    crash = art("Wypadek w Hartowcu. Zderzenie dwóch samochodów", "Droga zablokowana.", published=NOW)
    other = art("Wypadek w Nidzicy. Zderzenie dwóch samochodów", "Droga zablokowana.", published=NOW)
    sig = sa.signals_from([(crash, "KPP Działdowo (RSS)"), (crash, "Facebook - Syla")], NOW)
    check("wypadek w gminie pyta raz mimo przedruku", len(sig) == 1 and sig[0].kind == "wypadek",
          sig and sig[0].label)
    check("wypadek poza gminą nie pyta", not sa.signals_from([(other, "KPP Działdowo (RSS)")], NOW))
    check("wypadek sprzed dwóch dni nie pyta",
          not sa.signals_from([(crash, "KPP Działdowo (RSS)")], NOW + timedelta(days=2)))


def row_of(signal, **kw):
    return StormAlert(signal_key=signal.key, kind=signal.kind, label=signal.label, status="pending",
                      starts_at=signal.starts_at, ends_at=signal.ends_at, review_token="t",
                      created_at=NOW, **kw)


def section_window():
    print("\n2️⃣  Okno zgody")
    row = row_of(sa.signals_from([(ICE, sa.IMGW_SOURCE)], NOW)[0])
    check("bez decyzji okno zamknięte", not sa.window_open(row, NOW))
    sa.apply_decision(row, "approve", NOW)
    check("zgoda dzień wcześniej nie płaci od razu", not sa.window_open(row, NOW), row.run_from)
    check("rusza 2 h przed zjawiskiem", sa.window_open(row, datetime(2026, 12, 15, 12)))
    check("kończy się z ostrzeżeniem", row.run_until == ICE.event_until, row.run_until)
    check("link jednorazowy", row.review_token is None)
    heat = row_of(sa.Signal("k", "imgw", "Upał", "", NOW, NOW + timedelta(days=3)))
    sa.apply_decision(heat, "approve", NOW)
    check("trzydniowe ostrzeżenie: zgoda najwyżej na 12 h",
          heat.run_until == NOW + timedelta(hours=sa.APPROVAL_MAX_H), heat.run_until)
    for kind in ("energa", "wypadek"):
        r = row_of(sa.Signal("k", kind, "x", "", None, NOW + timedelta(minutes=20)))
        sa.apply_decision(r, "approve", NOW)
        check(f"{kind}: okno mieści co najmniej jeden przebieg",
              r.run_until - r.run_from >= timedelta(hours=3), r.run_until - r.run_from)
    r = row_of(sa.Signal("k", "energa", "x"))
    sa.apply_decision(r, "reject", NOW)
    check("„Pomiń” nie otwiera okna", r.status == "rejected" and not sa.window_open(r, NOW))


async def section_db():
    print("\n3️⃣  Przebieg wartownika na bazie (Telegram i Apify podmienione)")
    import httpx
    from fastapi import FastAPI
    from sqlalchemy import text

    from src.api.endpoints.storm import router
    from src.database.connection import async_session
    from src.scheduler import article_job
    from src.services import storm_policy

    sent, scraped = [], []
    telegram_ok = [False]
    real = (sa.notify, sa.signals_from, article_job.update_articles_job,
            storm_policy.within_active_hours, storm_policy.enough_gap)
    end = datetime.utcnow() + timedelta(hours=5)
    live = [[sa.Signal("qa-sztorm:1", "energa", "QA wyłączenie <b>", "Koszelewy", None, end)]]

    def fake_notify(row, now):
        if telegram_ok[0]:
            sent.append(row.review_token)
        return telegram_ok[0]

    async def fake_scrape(**kw):
        scraped.append(kw)

    sa.notify = fake_notify
    sa.signals_from = lambda rows, now: live[0]
    article_job.update_articles_job = fake_scrape
    storm_policy.within_active_hours = lambda now: True
    storm_policy.enough_gap = lambda last, now=None: True

    async def state(key="qa-sztorm:1"):
        async with async_session() as s:
            return (await s.execute(text(
                "SELECT status, notified_at, review_token FROM storm_alerts WHERE signal_key=:k"), {"k": key})).first()

    async def clean():
        async with async_session() as s:
            await s.execute(text("DELETE FROM storm_alerts WHERE signal_key LIKE 'qa-sztorm:%'"))
            await s.commit()

    app = FastAPI()
    app.include_router(router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://qa")
    try:
        await clean()
        await article_job._storm_watch()
        check("awaria Telegrama nie gubi pytania", (await state()).notified_at is None and not sent)
        telegram_ok[0] = True
        await article_job._storm_watch()
        await article_job._storm_watch()
        check("pytanie idzie raz", len(sent) == 1, len(sent))
        check("bez decyzji nic nie pobieramy", not scraped)

        url = f"/api/storm/review/{sent[0]}"
        page = await client.get(url)
        check("strona decyzji, treść escapowana", page.status_code == 200 and "&lt;b&gt;" in page.text)
        check("GET niczego nie zmienia", (await state()).status == "pending")
        check("POST bez decyzji → 422", (await client.post(url, data={})).status_code == 422)
        ok = await client.post(url, data={"action": "approve"})
        check("„Akceptuj” zapisane", ok.status_code == 200 and (await state()).status == "approved")
        check("link jednorazowy", (await client.post(url, data={"action": "reject"})).status_code == 404)
        await article_job._storm_watch()
        check("po zgodzie pobieramy Sylę, gminę i ZGK", len(scraped) == 1
              and scraped[0]["include_names"] == article_job.STORM_SOCIAL_SOURCES)
        storm_policy.enough_gap = lambda last, now=None: False
        await article_job._storm_watch()
        check("odstęp 3 h trzyma także po zgodzie", len(scraped) == 1)
        storm_policy.enough_gap = lambda last, now=None: True

        async with async_session() as s:
            await s.execute(text("UPDATE storm_alerts SET run_until = run_from WHERE signal_key='qa-sztorm:1'"))
            await s.commit()
        await article_job._storm_watch()
        check("zgoda wygasła, zdarzenie trwa → nowe pytanie, bez pobrania",
              len(sent) == 2 and sent[1] != sent[0] and len(scraped) == 1)
        await client.post(f"/api/storm/review/{sent[1]}", data={"action": "reject"})
        await article_job._storm_watch()
        check("„Pomiń” — cisza i zero pobrań", len(sent) == 2 and len(scraped) == 1)

        live[0] = [sa.Signal("qa-sztorm:2", "imgw", "QA mgła", "", datetime.utcnow(), end)]
        await article_job._storm_watch()
        await client.post(f"/api/storm/review/{sent[2]}", data={"action": "approve"})
        live[0] = []
        await article_job._storm_watch()
        check("ostrzeżenie odwołane zamyka zgodę", len(scraped) == 1
              and (await state("qa-sztorm:2")).status == "expired")
    finally:
        (sa.notify, sa.signals_from, article_job.update_articles_job,
         storm_policy.within_active_hours, storm_policy.enough_gap) = real
        await client.aclose()
        await clean()


def main() -> int:
    section_signals()
    section_window()
    if "--db" in sys.argv:
        asyncio.run(section_db())
    print(f"\n{sum(results)}/{len(results)} zgodnych")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
