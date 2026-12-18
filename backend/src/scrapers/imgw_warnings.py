"""
Ostrzeżenia meteorologiczne IMGW — kanał bezpośredni (2026-12-14)

Do 14.12.2026 ostrzeżenie trafiało do serwisu wyłącznie wtedy, gdy ktoś je
PRZEPISAŁ: gmina (art. 7790, „opady marznące”, 3.12), Syla, radio. Termin
ważności `weather_alert` wyczytywał z tekstu posta — czyli z tego, co redakcja
profilu zostawiła z komunikatu — a ostrzeżenie, którego nikt nie przepisał,
dla serwisu nie istniało.

Źródło: publiczne API IMGW `danepubliczne.imgw.pl/api/data/warningsmeteo`
(JSON, bez klucza). Każde ostrzeżenie niesie listę powiatów (`teryt`), więc
filtr miejsca to porównanie kodu, nie odczyt nazw z tekstu: powiat działdowski
= **2803**. Termin przychodzi wprost (`obowiazuje_od`/`obowiazuje_do`, czas
lokalny) i trafia do `event_at`/`event_until` — dalej pracuje istniejąca
ścieżka: `weather_alert.is_weather_alert` (przypięcie w feedzie, wygaszanie),
briefing, tryb sztormowy, agenci. Push NIE obejmuje pogody (`alert_policy`
zna tylko prąd, wodę, gaz, pożar, wypadek) — to osobna decyzja.

Dwie rzeczy, których API nie mówi wprost:
- PRZEDŁUŻENIE: IMGW wydaje ostrzeżenie „nadal prognozuje się…” pod NOWYM
  identyfikatorem. Bez scalania feed miałby dwa przypięte ostrzeżenia przed
  tym samym śniegiem. Nowe ostrzeżenie o tym samym zjawisku, zaczynające się
  przed końcem (+1 h) poprzedniego, nadpisuje jego wiersz.
- ODWOŁANIE: ostrzeżenie znika z API przed terminem. Wiersz, którego nie ma
  w udanej odpowiedzi, a który jeszcze „obowiązuje”, dostaje `event_until = now`.
  ⚠️ Tylko po UDANYM pobraniu — błąd API rzuca wyjątek przed zapisem, więc
  awaria IMGW nie gasi ostrzeżeń.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.schema import Article
from src.scrapers.base import BaseScraper
from src.services.time_span import to_local, to_utc
from src.services.weather_alert import level_of

API_URL = "https://danepubliczne.imgw.pl/api/data/warningsmeteo"

# Powiat działdowski (woj. warmińsko-mazurskie 28, powiat 03).
DEFAULT_TERYT = "2803"

# Link dla mieszkańca: mapa ostrzeżeń IMGW. Fragment `#id` czyni adres
# unikalnym (kolumna `articles.url` jest UNIQUE), strona go ignoruje.
PUBLIC_URL = "https://meteo.imgw.pl/dyn/?osmet=true"

# Ostrzeżenie po terminie nie jest już ostrzeżeniem — nie zapisujemy go wcale
# (zgodnie z `weather_alert.KEEP_AFTER_END_H`).
KEEP_AFTER_END_H = 3

# Ile wcześniej może zacząć się kolejne ostrzeżenie o tym samym zjawisku, żeby
# było przedłużeniem poprzedniego, a nie nowym zdarzeniem.
CONTINUATION_GAP_H = 1

_TIME_FMT = "%Y-%m-%d %H:%M:%S"


def _slug(text: str) -> str:
    flat = unicodedata.normalize("NFKD", (text or "").lower().replace("ł", "l"))
    flat = "".join(c for c in flat if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", flat).strip("-")[:60] or "zjawisko"


def _local(value: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.strptime((value or "").strip(), _TIME_FMT)
    except ValueError:
        return None


def _hm(local: datetime) -> str:
    return local.strftime("%d.%m %H:%M")  # tz-ok: argument jest już czasem lokalnym


def warning_to_article(item: dict, teryt: str = DEFAULT_TERYT) -> Optional[Dict]:
    """Jedno ostrzeżenie z API → słownik artykułu. None, gdy nie dotyczy powiatu
    albo nie ma czytelnego terminu."""
    if teryt not in (item.get("teryt") or []):
        return None
    start_l = _local(item.get("obowiazuje_od"))
    end_l = _local(item.get("obowiazuje_do"))
    if start_l is None or end_l is None:
        return None
    published_l = _local(item.get("opublikowano")) or start_l

    name = (item.get("nazwa_zdarzenia") or "Zjawisko meteorologiczne").strip()
    level = str(item.get("stopien") or "").strip()
    prob = str(item.get("prawdopodobienstwo") or "").strip()
    body = (item.get("tresc") or "").strip()
    comment = (item.get("komentarz") or "").strip()
    office = (item.get("biuro") or "").strip()

    level_txt = f" {level}. stopnia" if level else ""
    title = f"Ostrzeżenie meteorologiczne IMGW{level_txt}: {name.lower()} — powiat działdowski"
    lines = [
        f"Ostrzeżenie meteorologiczne IMGW{level_txt} dla powiatu działdowskiego: {name}.",
        f"Obowiązuje od {_hm(start_l)} do {_hm(end_l)}"
        + (f" (prawdopodobieństwo {prob}%)." if prob else "."),
    ]
    if body:
        lines.append(body)
    if comment and comment.lower().rstrip(".") != "brak":
        lines.append(f"Komentarz synoptyka: {comment}")
    if office:
        lines.append(f"Wydał: {office}.")

    warning_id = str(item.get("id") or "").strip()
    return {
        "title": title,
        "display_title": f"{name} — ostrzeżenie IMGW{level_txt}"[:200],
        "content": "\n".join(lines),
        "url": f"{PUBLIC_URL}#{warning_id or _slug(name)}",
        "external_id": f"imgw:{teryt}:{_slug(name)}:{warning_id}",
        "published_at": to_utc(published_l),
        "event_at": to_utc(start_l),
        "event_until": to_utc(end_l),
    }


def parse_warnings(
    payload: str,
    teryt: str = DEFAULT_TERYT,
    now: Optional[datetime] = None,
) -> List[Dict]:
    """Odpowiedź API → artykuły dla powiatu, bez ostrzeżeń dawno wygasłych.
    Rzuca przy odpowiedzi, która nie jest listą JSON — wtedy NIE zamykamy
    ostrzeżeń zapisanych wcześniej."""
    now = now or datetime.utcnow()
    data = json.loads(payload)
    if not isinstance(data, list):
        raise ValueError(f"IMGW: oczekiwano listy, przyszło {type(data).__name__}")
    articles = []
    for item in data:
        if not isinstance(item, dict):
            continue
        article = warning_to_article(item, teryt)
        if article is None:
            continue
        if now - article["event_until"] > timedelta(hours=KEEP_AFTER_END_H):
            continue
        articles.append(article)
    return articles


def _phenomenon_prefix(external_id: str) -> str:
    """`imgw:2803:intensywne-opady-sniegu:Sk123` → `imgw:2803:intensywne-opady-sniegu:`"""
    return external_id.rsplit(":", 1)[0] + ":"


class ImgwWarningsScraper(BaseScraper):
    """Źródło „IMGW - ostrzeżenia meteo”. `scraping_config.teryt` zmienia powiat."""

    @property
    def teryt(self) -> str:
        return str(self.config.get("teryt") or DEFAULT_TERYT)

    async def parse(self, html: str, url: str) -> List[Dict]:
        return parse_warnings(html, self.teryt)

    async def save_to_db(self, articles: List[Dict], session: AsyncSession) -> List[int]:
        now = datetime.utcnow()
        for article in articles:
            # Przedłużenie: ten sam rodzaj zjawiska, początek przed końcem
            # poprzedniego (z zapasem) → nadpisujemy jego wiersz.
            prefix = _phenomenon_prefix(article["external_id"])
            previous = (await session.execute(
                select(Article.external_id, Article.url)
                .where(
                    Article.source_id == self.source_id,
                    Article.external_id.like(f"{prefix}%"),
                    Article.external_id != article["external_id"],
                    Article.event_until >= article["event_at"] - timedelta(hours=CONTINUATION_GAP_H),
                    Article.event_at <= article["event_until"],
                )
                .order_by(Article.event_until.desc())
                .limit(1)
            )).first()
            if previous and not await self._exists(session, article["external_id"]):
                self.logger.info(
                    f"IMGW: przedłużenie {previous.external_id} → {article['external_id']}"
                )
                article["external_id"] = previous.external_id
                article["url"] = previous.url

        # Wyższy stopień tego samego ostrzeżenia ma prawo do drugiego powiadomienia
        for article in articles:
            current = (await session.execute(
                select(Article.title).where(Article.external_id == article["external_id"])
            )).scalar_one_or_none()
            if current and level_of(article["title"]) > level_of(current):
                await session.execute(
                    update(Article).where(Article.external_id == article["external_id"])
                    .values(alert_pushed_at=None)
                )

        saved = await super().save_to_db(articles, session)

        # Odwołanie: obowiązujące wczoraj, nieobecne w dzisiejszej odpowiedzi.
        seen = [a["external_id"] for a in articles]
        stmt = (
            update(Article)
            .where(
                Article.source_id == self.source_id,
                Article.event_until > now,
            )
            .values(event_until=now)
        )
        if seen:
            stmt = stmt.where(Article.external_id.notin_(seen))
        result = await session.execute(stmt)
        if result.rowcount:
            self.logger.info(f"IMGW: {result.rowcount} ostrzeżeń zniknęło z API — zamknięte")
        await session.commit()
        return saved

    @staticmethod
    async def _exists(session: AsyncSession, external_id: str) -> bool:
        row = (await session.execute(
            select(Article.id).where(Article.external_id == external_id)
        )).first()
        return row is not None


def describe(article: Dict) -> str:
    """Linia do logu/testów: termin w czasie lokalnym."""
    return (
        f"{article['display_title']} | "
        f"{_hm(to_local(article['event_at']))}–{_hm(to_local(article['event_until']))}"
    )
