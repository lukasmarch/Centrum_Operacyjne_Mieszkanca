"""
Sekrety poza logiem, bazą i Telegramem (2026-12-18).

Scraper Apify podawał klucz w adresie (`?token=…`), a httpx wkleja cały adres do treści
wyjątku. Po wyczerpaniu limitu (403) klucz trafił więc do `sources.last_error`, czyli
także do nocnych kopii bazy. Klucz chodzi już w nagłówku; ta funkcja jest drugim
zamkiem dla każdego dostawcy, który wymaga klucza w adresie (OpenWeather, Telegram).
"""
import re

_PATTERNS = (
    # parametr w adresie: ?token=…, &appid=…, &api_key=…
    (re.compile(r"(?i)([?&](?:[a-z_]*token|api_?key|appid|key|secret|password)=)[^&\s'\"<>]+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[a-z0-9._~+/=-]{12,}"), r"\1***"),
    # Telegram: /bot<id>:<sekret>/
    (re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}"), "bot***"),
    # klucze rozpoznawalne po przedrostku, gdziekolwiek padną
    (re.compile(r"\b(apify_api_|sk-(?:proj-)?|re_|AIza)[A-Za-z0-9_-]{16,}"), r"\1***"),
)


def redact(text) -> str:
    """Tekst bez kluczy. Reszta komunikatu zostaje — ma dalej mówić, co się zepsuło."""
    out = str(text or "")
    for pattern, replacement in _PATTERNS:
        out = pattern.sub(replacement, out)
    return out
