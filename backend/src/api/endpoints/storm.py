"""
Tryb sztormowy — decyzja redakcji (2026-12-18).

- GET  /api/storm/review/{token}?d=approve|reject — strona decyzji (NIC nie zmienia)
- POST /api/storm/review/{token}                  — Akceptuj albo Pomiń

Ten sam wzorzec co `/api/roads/review`: przyciski w Telegramie to linki, a podglądy
linków odwiedzają adresy same, więc płatne pobranie uruchamia dopiero POST.
Samo pobranie robi wartownik (`article_job._storm_watch`, co 10 minut).
"""
import html
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlmodel import select

from src.database.connection import async_session
from src.database.schema import StormAlert
from src.services.council_store import _page, render_message
from src.services.storm_alerts import apply_decision, is_stale
from src.services.time_span import to_local, when_label
from src.utils.logger import setup_logger

logger = setup_logger("StormAPI")

router = APIRouter(prefix="/api/storm", tags=["storm"])

_GONE = (
    "To pytanie jest już nieaktualne",
    "Decyzja już zapadła albo zdarzenie się skończyło. Nic nie zostało uruchomione tym kliknięciem.",
)


async def _pending(session, token: str, now: datetime):
    # Blokada wiersza: dwa szybkie kliknięcia to wciąż jedna decyzja
    row = (await session.execute(
        select(StormAlert)
        .where(StormAlert.review_token == token, StormAlert.status == "pending")
        .with_for_update()
    )).scalars().first()
    return None if row is None or is_stale(row, now) else row


@router.get("/review/{token}", response_class=HTMLResponse)
async def review_page(token: str, request: Request, d: str = "approve"):
    now = datetime.utcnow()
    async with async_session() as session:
        row = await _pending(session, token, now)
        if row is None:
            return HTMLResponse(render_message(*_GONE), status_code=404)
        label, detail = row.label, row.detail or ""
        term = when_label(row.starts_at, row.ends_at, now) if row.starts_at else ""

    if d != "reject":
        buttons = (
            '<button class="go" type="submit" name="action" value="approve">Akceptuj — włącz pobieranie</button>'
            '<button class="no" type="submit" name="action" value="reject">Pomiń</button>'
        )
    else:
        buttons = (
            '<button class="no" type="submit" name="action" value="reject" '
            'style="background:#7f2b2b;color:#fff">Pomiń</button>'
            '<button class="go" type="submit" name="action" value="approve" '
            'style="background:transparent;border:1px solid #3a81f6;color:#91c5ff">Jednak włącz</button>'
        )
    term_html = f'<p class="lead">Termin: {html.escape(term)}</p>' if term else ""
    body = (
        '<div class="card">'
        '<div class="meta">Tryb sztormowy do decyzji</div>'
        f'<h1>{html.escape(label)}</h1>{term_html}'
        f'<p class="lead">{html.escape(detail).replace(chr(10), "<br>")}</p>'
        f'<form method="post" action="{html.escape(request.url.path)}" class="actions">{buttons}</form>'
        '<p class="foot">Akceptacja uruchamia płatne pobieranie Facebooka przez Apify. '
        'Pomiń: o to samo zdarzenie nie zapytamy drugi raz.</p>'
        '</div>'
    )
    return HTMLResponse(_page("Tryb sztormowy — decyzja", body))


@router.post("/review/{token}", response_class=HTMLResponse)
async def review_decide(token: str, request: Request):
    form = await request.form()
    action = (form.get("action") or "").strip()
    if action not in ("approve", "reject"):
        return HTMLResponse(render_message(
            "Nie wiem, co zrobić", "Formularz przyszedł bez decyzji. Otwórz link z Telegramu jeszcze raz.",
        ), status_code=422)

    now = datetime.utcnow()
    async with async_session() as session:
        row = await _pending(session, token, now)
        if row is None:
            return HTMLResponse(render_message(*_GONE), status_code=404)
        apply_decision(row, action, now)
        key, start, end = row.signal_key, row.run_from, row.run_until
        await session.commit()

    logger.info("Tryb sztormowy %s: %s", key, action)
    if action == "approve":
        return HTMLResponse(render_message(
            "Tryb sztormowy włączony",
            f"Pobieranie od {to_local(start):%d.%m %H:%M} do {to_local(end):%d.%m %H:%M}, "
            "w godzinach 7–20. Pierwsze w ciągu ok. 10 minut od początku tego okna, "
            "chyba że Facebook był pobierany w ostatnich 3 godzinach.",
        ))
    return HTMLResponse(render_message("Pominięte", "Nic nie pobieramy. O to samo zdarzenie nie zapytamy drugi raz."))
