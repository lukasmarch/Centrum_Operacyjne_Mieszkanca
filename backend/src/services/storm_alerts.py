"""
Zgoda redakcji na tryb sztormowy (2026-12-18).

Do 18.12.2026 wartownik sam uruchamiał płatne pobranie Facebooka. Po wejściu
źródła IMGW (14.12) każde ostrzeżenie — także zapowiedź na jutro i zwykła mgła —
włączało je co trzy godziny: osiem przebiegów, ~0,82 USD, limit Apify wyczerpany
na sześć dni przed odnowieniem.

Teraz: SYGNAŁ → wiersz `storm_alerts` i JEDNO pytanie na Telegram → decyzja.
Bez „Akceptuj” nie idzie żaden płatny przebieg; brak odpowiedzi znaczy „nie”.

Sygnały (`signals_from`) — wyłącznie z darmowych źródeł, które i tak czytamy:
- imgw    — obowiązujące albo zapowiedziane ostrzeżenie dla powiatu;
- energa  — TRWAJĄCE wyłączenie bieżące w gminie (planowe prace to nie sztorm);
- wypadek — wypadek w gminie Rybno (te same bramki co push: rodzaj, miejsce, czas).

Tożsamość sygnału (`key`) pilnuje, żeby to samo zdarzenie nie pytało co 10 minut.
Wyższy stopień ostrzeżenia albo przejście z jednego wyłączenia w serię to nowy klucz,
czyli nowe pytanie — także po wcześniejszym „Pomiń”.
"""
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.schema import StormAlert
from src.services import alert_policy, storm_policy
from src.services.feed_policy import is_local_article
from src.services.time_span import to_local, when_label
from src.utils.logger import setup_logger

logger = setup_logger("StormAlerts")

IMGW_SOURCE = "IMGW - ostrzeżenia meteo"
ENERGA_PREFIX = "Energa"

# Najdłużej, na ile jedna zgoda otwiera płatne przebiegi. Ostrzeżenie o upale trwa
# kilka dni, a doba sztormowa to ~0,4 USD — po tym czasie pytamy jeszcze raz.
APPROVAL_MAX_H = 12
# Najkrótsze okno dla prądu i wypadku: o pół godziny dłuższe niż odstęp między
# płatnymi przebiegami, żeby zgoda zawsze dała co najmniej jeden.
APPROVAL_MIN_H = storm_policy.MIN_GAP_H + 0.5
# Wyłączenie bez podanego końca
OUTAGE_DEFAULT_H = 6
# Ile pytanie bez znanego końca zdarzenia czeka na odpowiedź
PENDING_TTL_H = 12

KIND_ICON = {"imgw": "⛈", "energa": "⚡", "wypadek": "🚨"}


@dataclass(frozen=True)
class Signal:
    key: str
    kind: str                       # imgw | energa | wypadek
    label: str
    detail: str = ""
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None


def _level(title: str) -> str:
    match = re.search(r"(\d)\. stopnia", title or "")
    return match.group(1) if match else "0"


def signals_from(rows: Iterable, now: datetime) -> List[Signal]:
    """`rows` = pary (artykuł, nazwa źródła) z ostatnich `LOOKBACK_H` godzin."""
    signals: dict = {}
    outages = []
    for article, source in rows:
        source = source or ""
        if source == IMGW_SOURCE:
            if article.event_until and article.event_until <= now:
                continue  # minęło albo IMGW odwołał
            key = f"imgw:{article.external_id}:{_level(article.title)}"
            body = (article.content or "").split("\n")
            signals[key] = Signal(
                key=key[:200], kind="imgw", label=article.title[:200],
                detail="\n".join(line for line in body[2:4] if line.strip()),
                starts_at=article.event_at, ends_at=article.event_until,
            )
        elif source.startswith(ENERGA_PREFIX):
            if "planowane" in source:
                continue
            if (storm_policy.is_ongoing(article.event_at, article.event_until, now)
                    and is_local_article(source, article.title, article.content)):
                outages.append(article)
        else:
            alert = alert_policy.evaluate(
                article.title, article.content, article.published_at, article.scraped_at,
                article.event_at, article.event_until, now,
            )
            if alert and alert.kind == "wypadek":
                day = to_local(article.published_at or article.scraped_at).date()
                key = f"wypadek:{day}:{','.join(sorted(alert.places))}"[:200]
                signals.setdefault(key, Signal(
                    key=key, kind="wypadek",
                    label=f"Wypadek — {', '.join(alert.places)}"[:200],
                    detail=f"{article.title}\nŹródło: {source}",
                ))

    if outages:
        places = sorted({
            place for a in outages for place in alert_policy.places_in(a.title, a.content)
        })
        many = len(outages) >= storm_policy.LOCAL_OUTAGE_THRESHOLD
        key = f"energa:{to_local(now).date()}:{'seria' if many else 'jedno'}"
        ends = [a.event_until for a in outages if a.event_until]
        where = ", ".join(places) or "gmina Rybno"
        signals[key] = Signal(
            key=key, kind="energa",
            label=(f"Wyłączenia prądu w gminie: {len(outages)}" if many
                   else "Wyłączenie prądu w gminie"),
            detail=f"Miejscowości: {where}",
            ends_at=max(ends) if ends else None,
        )
    return list(signals.values())


def approval_window(row: StormAlert, now: datetime) -> tuple:
    """Od kiedy do kiedy zgoda otwiera płatne przebiegi."""
    if row.kind == "imgw":
        # Zapowiedź na jutro można zaakceptować dziś, ale pobieramy dopiero,
        # gdy zjawisko się zaczyna — 14.12 płaciliśmy 27 h przed gołoledzią.
        start = now
        if row.starts_at:
            start = max(now, row.starts_at - timedelta(hours=storm_policy.ONGOING_MARGIN_H))
        end = start + timedelta(hours=APPROVAL_MAX_H)
        return start, min(end, row.ends_at) if row.ends_at else end
    shortest = now + timedelta(hours=APPROVAL_MIN_H)
    if row.kind == "energa":
        end = row.ends_at or now + timedelta(hours=OUTAGE_DEFAULT_H)
        return now, max(shortest, min(end, now + timedelta(hours=APPROVAL_MAX_H)))
    return now, shortest


def apply_decision(row: StormAlert, action: str, now: datetime) -> None:
    row.decided_at = now
    row.review_token = None  # link jednorazowy
    if action == "approve":
        row.status = "approved"
        row.run_from, row.run_until = approval_window(row, now)
    else:
        row.status = "rejected"


def is_stale(row: StormAlert, now: datetime) -> bool:
    """Pytanie, na które nie ma już po co odpowiadać."""
    if row.ends_at:
        return row.ends_at <= now
    return row.created_at + timedelta(hours=PENDING_TTL_H) <= now


def window_open(row: StormAlert, now: datetime) -> bool:
    return (row.status == "approved" and row.run_from is not None and row.run_until is not None
            and row.run_from <= now < row.run_until)


def _ask_again(row: StormAlert, now: datetime) -> None:
    row.status = "pending"
    row.review_token = secrets.token_urlsafe(32)
    row.notified_at = row.decided_at = row.run_from = row.run_until = None
    row.created_at = now


async def sync(session: AsyncSession, signals: List[Signal], now: datetime) -> List[StormAlert]:
    """
    Dopasuj wiersze do sygnałów i zwróć te, o które trzeba ZAPYTAĆ.

    Nie wysyła i nie commituje — token musi być zapisany, zanim link trafi do
    czatu. Wiersz bez `notified_at` wraca tu przy następnym przebiegu, więc
    awaria Telegrama nie gubi pytania.
    """
    rows = {
        row.signal_key: row for row in (await session.execute(
            select(StormAlert).where(StormAlert.signal_key.in_([s.key for s in signals]))
        )).scalars().all()
    } if signals else {}

    ask = []
    for signal in signals:
        row = rows.get(signal.key)
        if row is None:
            row = StormAlert(
                signal_key=signal.key, kind=signal.kind, label=signal.label,
                status="pending", review_token=secrets.token_urlsafe(32), created_at=now,
            )
            session.add(row)
        # Termin i opis żyją razem ze źródłem (IMGW przedłuża ostrzeżenia)
        row.label, row.detail = signal.label, signal.detail
        row.starts_at, row.ends_at = signal.starts_at, signal.ends_at
        if (row.status == "approved" and row.kind != "wypadek"
                and row.run_until and row.run_until <= now):
            _ask_again(row, now)  # zgoda wygasła, a zdarzenie trwa
        if row.status == "pending" and row.notified_at is None:
            ask.append(row)

    # Ostrzeżenie odwołane przez IMGW zamyka zgodę przed czasem
    live = {s.key for s in signals}
    for row in (await session.execute(
        select(StormAlert).where(StormAlert.status.in_(("pending", "approved")))
    )).scalars().all():
        if row.signal_key in live:
            continue
        if row.status == "pending" and is_stale(row, now):
            row.status, row.review_token = "expired", None
        elif row.status == "approved" and row.kind == "imgw":
            row.status = "expired"
    return ask


async def active_approval(session: AsyncSession, now: datetime) -> Optional[StormAlert]:
    rows = (await session.execute(
        select(StormAlert).where(StormAlert.status == "approved")
    )).scalars().all()
    return next((row for row in rows if window_open(row, now)), None)


def review_url(row: StormAlert, action: str) -> str:
    from src.config import settings
    return f"{settings.API_URL}/api/storm/review/{row.review_token}?d={action}"


def apify_budget_line() -> str:
    """Ile zostało z limitu Apify — od tego zależy sens zgody. Błąd nie blokuje pytania."""
    import httpx
    from src.config import settings

    if not settings.APIFY_API_KEY:
        return "Apify: brak klucza — pobranie się nie uda."
    try:
        response = httpx.get(
            "https://api.apify.com/v2/users/me/limits",
            headers={"Authorization": f"Bearer {settings.APIFY_API_KEY}"}, timeout=10,
        )
        response.raise_for_status()
        data = response.json()["data"]
        used = float(data["current"]["monthlyUsageUsd"])
        limit = float(data["limits"]["maxMonthlyUsageUsd"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Nie odczytano limitu Apify: %s", type(exc).__name__)
        return "Apify: nie udało się odczytać limitu."
    line = f"Apify: {used:.2f} z {limit:.2f} USD w tym cyklu"
    if used >= limit:
        return line + " — LIMIT WYCZERPANY, pobranie się nie uda."
    return line + "."


def notify(row: StormAlert, now: datetime) -> bool:
    from src.services.admin_telegram import send_admin_telegram

    lines = [f"{KIND_ICON.get(row.kind, '⛈')} Coś się dzieje — włączyć tryb sztormowy?", "", row.label]
    if row.starts_at:
        lines.append(f"Termin: {when_label(row.starts_at, row.ends_at, now)}")
    if row.detail:
        lines.append(row.detail)
    lines += [
        "",
        "Akceptacja: dodatkowe pobieranie Facebooka (Syla, gmina, ZGK) co "
        f"{storm_policy.MIN_GAP_H:.0f} h, najdłużej {APPROVAL_MAX_H} h, ok. 0,10 USD za raz.",
        apify_budget_line(),
        "Bez decyzji nic nie pobieramy.",
    ]
    return send_admin_telegram(
        "\n".join(lines),
        buttons=[("✅ Akceptuj", review_url(row, "approve")), ("✖️ Pomiń", review_url(row, "reject"))],
    )
