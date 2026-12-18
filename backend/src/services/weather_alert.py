"""
Ostrzeżenia meteorologiczne — od kiedy do kiedy obowiązują (2026-08-02)

Ostrzeżenie IMGW ma ważność wpisaną w treść i nigdzie indziej. Bez niej wpis żyje
w serwisie jak każda inna wiadomość i briefing czyta go nazajutrz jako aktualny:
2.08.2026 o 11:30 briefing ostrzegał przed burzami na podstawie posta z 1.08,
w którym stało „dziś, w godzinach 15:00–01:00" — alert wygasł w nocy, a widget
pogody obok pokazywał zerową szansę opadów.

Energa ma ten sam problem rozwiązany w `services/energa.py`, ale tam termin
parsuje się przy scrapowaniu jednego znanego źródła. Ostrzeżenie meteo potrafi
przyjść z dowolnego kanału (profil FB, RSS radia), więc ważność liczymy z tekstu
po kategoryzacji — i tak samo zapisujemy w `event_at` / `event_until`, żeby
`feed_policy` wygaszał je tym samym mechanizmem, co wyłączenia prądu.

Funkcje są czyste (bez bazy i sieci) — `scripts/test_weather_alert.py`.
"""
import re
from datetime import datetime, timedelta
from typing import Optional

from src.services.time_span import flat as _flat, parse_span, to_local

# Ostrzeżenie bez czytelnego terminu ważności. IMGW wydaje je na kilkanaście
# godzin; doba to już relacja, nie ostrzeżenie.
DEFAULT_VALIDITY_H = 12

# Ile godzin po wygaśnięciu wpis jeszcze coś mieszkańcowi mówi („czy to była ta
# burza, o której pisali"). Później nie ma czego ostrzegać.
KEEP_AFTER_END_H = 3


# --- rozpoznanie: czy to w ogóle ostrzeżenie pogodowe ------------------------

# Wzorce działają na tekście BEZ ogonków (patrz `_flat`), stąd „burz", „oblodzeni".
_PHENOMENA = (
    r"burz\w*", r"grad\w*", r"upal\w*", r"upaln\w*", r"wichur\w*", r"huragan\w*",
    r"silny\s+wiatr", r"silnego\s+wiatru", r"poryw\w*\s+wiatru",
    r"oblodzeni\w*", r"gololedzi\w*", r"przymrozk\w*", r"mroz\w*", r"marznac\w*",
    r"intensywn\w*\s+opad\w*", r"ulew\w*", r"nawalnic\w*",
    r"zawiej\w*", r"zamiec\w*", r"sniezyc\w*", r"opad\w*\s+sniegu",
    r"gest\w*\s+mgl\w*", r"mgl\w*\s+intensywn\w*",
    # Nazwy zjawisk z API IMGW (`nazwa_zdarzenia`), których lista wyżej nie
    # obejmowała — od 14.12.2026 ostrzeżenia przychodzą też wprost z IMGW.
    r"roztop\w*", r"szadz\w*",
)
_PHENOMENA_RE = re.compile("|".join(_PHENOMENA))

# Samo „ostrzeżenie" nie wystarcza — policja ostrzega przed oszustami, sanepid
# przed kąpielą w jeziorze. Musi paść zjawisko meteorologiczne.
_WARNING_RE = re.compile(r"ostrzezeni\w*|alert\w*|uwaga|komunikat\s+meteo\w*")

# Instytucja wydająca — sama w sobie mocny sygnał, ale nadal wymaga zjawiska:
# IMGW podaje też prognozy bez ostrzeżenia.
_ISSUER_RE = re.compile(r"\bimgw\b|instytut\w*\s+meteorologii|\brcb\b|centrum\s+bezpieczenstwa")


def is_weather_alert(title: Optional[str], content: Optional[str] = None) -> bool:
    """Czy wpis jest ostrzeżeniem przed zjawiskiem atmosferycznym."""
    haystack = _flat(f"{title or ''}\n{content or ''}")
    if not _PHENOMENA_RE.search(haystack):
        return False
    return bool(_WARNING_RE.search(haystack) or _ISSUER_RE.search(haystack))


# --- ważność: od kiedy do kiedy ---------------------------------------------


def parse_validity(
    text: Optional[str],
    published_at: Optional[datetime],
) -> tuple[Optional[datetime], Optional[datetime]]:
    """
    Okres obowiązywania ostrzeżenia → (początek, koniec) w UTC.

    Sam odczyt godzin mieszka w `services/time_span.py` — 24.08.2026 okazało się,
    że tego samego zapisu potrzebuje push o wyłączeniu prądu, a nie jest to
    sprawa pogody.
    """
    return parse_span(text, published_at)


def validity_or_default(
    title: Optional[str],
    content: Optional[str],
    published_at: Optional[datetime],
) -> tuple[Optional[datetime], Optional[datetime]]:
    """
    Ważność ostrzeżenia, a gdy nie da się jej wyczytać — DEFAULT_VALIDITY_H od
    publikacji. Alert bez końca ważności byłby gorszy niż alert z domyślnym:
    właśnie taki wisiał w briefingu dobę po wygaśnięciu.
    """
    start, end = parse_validity(f"{title or ''}\n{content or ''}", published_at)
    if end is None and published_at is not None:
        end = published_at + timedelta(hours=DEFAULT_VALIDITY_H)
    return start, end


def expired(
    title: Optional[str],
    content: Optional[str],
    published_at: Optional[datetime],
    event_until: Optional[datetime] = None,
    now: Optional[datetime] = None,
) -> bool:
    """
    Czy ostrzeżenie przestało obowiązywać (z zapasem KEEP_AFTER_END_H).

    `event_until` z bazy ma pierwszeństwo, ale liczymy też w locie — wpisy sprzed
    wdrożenia tego modułu mają to pole puste i inaczej zostałyby w briefingu.
    """
    now = now or datetime.utcnow()
    if not is_weather_alert(title, content):
        return False

    end = event_until
    if end is None:
        _, end = validity_or_default(title, content, published_at)
    if end is None:
        return False

    return now - end > timedelta(hours=KEEP_AFTER_END_H)


# --- waga: co wolno postawić na pierwszym miejscu (18.12.2026) ----------------
#
# Decyzja Łukasza: pogoda w nagłówku, na górze feedu i w pushu tylko wtedy, gdy
# jest MOCNA i SPRAWDZONA — inaczej IMGW zajmie pierwsze miejsce tak, jak w sierpniu
# zajmowała je Energa. „Sprawdzona” = wpis z kanału IMGW (nie przedruk z Facebooka)
# z prawdopodobieństwem co najmniej `MIN_PROBABILITY`. Reszta zostaje zwykłym wpisem.

MIN_PROBABILITY = 80
PUSH_LEAD_H = 12            # push najwcześniej tyle godzin przed zjawiskiem
PUSH_HOURS = (7, 21)        # lokalnie; 3. stopień budzi o każdej porze

# Tytuł składa `scrapers/imgw_warnings.warning_to_article` — to nasz własny format
_OFFICIAL_RE = re.compile(
    r"^Ostrzeżenie meteorologiczne IMGW (\d)\. stopnia: (.+?) — powiat działdowski$"
)
_PROBABILITY_RE = re.compile(r"prawdopodobieństwo (\d{1,3})\s*%")
_LEVEL_RE = re.compile(r"(\d)\. stopnia")

# Od którego stopnia zjawisko jest mocne. Pierwszy trafiony wzorzec wygrywa;
# reszta katalogu (deszcz, śnieg, zawieje, burze, wiatr, oblodzenie) — od 2.
_MIN_LEVEL = (
    (re.compile(r"marznac\w*|gololedz\w*"), 1),
    (re.compile(r"mgl\w*|szadz\w*|przymrozk\w*|mroz\w*|upal\w*|roztop\w*"), 3),
)
_DEFAULT_MIN_LEVEL = 2


def level_of(title: Optional[str]) -> int:
    """Stopień ostrzeżenia z tytułu; 0, gdy go nie ma."""
    match = _LEVEL_RE.search(title or "")
    return int(match.group(1)) if match else 0


def phenomenon_of(title: Optional[str]) -> Optional[str]:
    """Nazwa zjawiska, gdy to wpis z kanału IMGW; inaczej None."""
    match = _OFFICIAL_RE.match((title or "").strip())
    return match.group(2) if match else None


def is_severe(title: Optional[str], content: Optional[str]) -> bool:
    """Czy ostrzeżenie jest mocne i sprawdzone — bez pytania o czas."""
    name = phenomenon_of(title)
    if name is None:
        return False
    probability = _PROBABILITY_RE.search(content or "")
    if probability is None or int(probability.group(1)) < MIN_PROBABILITY:
        return False
    flat = _flat(name)
    needed = next((level for pattern, level in _MIN_LEVEL if pattern.search(flat)), _DEFAULT_MIN_LEVEL)
    return level_of(title) >= needed


def severe_today(
    title: Optional[str],
    content: Optional[str],
    event_at: Optional[datetime],
    event_until: Optional[datetime],
    now: datetime,
) -> bool:
    """Mocne ostrzeżenie, które trwa albo zaczyna się DZIŚ (doba lokalna) — kandydat na nagłówek."""
    if event_at is None or event_until is None or event_until <= now:
        return False
    return to_local(event_at).date() <= to_local(now).date() and is_severe(title, content)


def push_due(
    title: Optional[str],
    content: Optional[str],
    event_at: Optional[datetime],
    event_until: Optional[datetime],
    now: datetime,
) -> bool:
    """Czy o tym ostrzeżeniu wolno teraz powiadomić telefon."""
    if event_at is None or event_until is None or event_until <= now:
        return False
    if event_at - now > timedelta(hours=PUSH_LEAD_H) or not is_severe(title, content):
        return False
    return level_of(title) >= 3 or PUSH_HOURS[0] <= to_local(now).hour < PUSH_HOURS[1]
