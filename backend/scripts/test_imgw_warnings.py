"""
Weryfikacja kanału ostrzeżeń IMGW (`scrapers/imgw_warnings.py`) — bez bazy i sieci.

Rekordy mają kształt odpowiedzi `danepubliczne.imgw.pl/api/data/warningsmeteo`
z 14.12.2026 (pierwszy z nich jest dosłownym wpisem z tego dnia, tylko z dopisanym
powiatem 2803).

  1. MIEJSCE   — bierzemy wyłącznie ostrzeżenia z kodem powiatu 2803;
  2. CZAS      — godziny API są lokalne, baza trzyma naiwny UTC (zimą −1 h,
                 latem −2 h); wygasłe ostrzeżenie nie wchodzi do bazy;
  3. ROZPOZNANIE — każdy zapisany wpis musi przejść `weather_alert.is_weather_alert`,
                 inaczej feed nie przypnie go ani nie wygasi (cała dalsza ścieżka
                 stoi na tej funkcji);
  4. ODPORNOŚĆ — odpowiedź, która nie jest listą JSON, RZUCA: tylko wtedy
                 `save_to_db` nie zamknie ostrzeżeń jako odwołanych.

Użycie:
    cd backend && python -m scripts.test_imgw_warnings
    cd backend && python -m scripts.test_imgw_warnings --live   # jedno żądanie do API IMGW
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

backend_path = Path(__file__).parent.parent
sys.path.insert(0, str(backend_path))

from src.scrapers import imgw_warnings as imgw
from src.services.weather_alert import is_weather_alert

NOW = datetime(2026, 12, 14, 7, 0)  # 08:00 lokalnie

SNOW = {
    "id": "Sk20261213162755496", "nazwa_zdarzenia": "Intensywne opady śniegu", "stopien": "1",
    "prawdopodobienstwo": "80", "obowiazuje_do": "2026-12-14 10:00:00",
    "obowiazuje_od": "2026-12-13 17:27:00", "opublikowano": "2026-12-13 17:27:00",
    "tresc": "Nadal prognozuje się występowanie opadów śniegu powodujących miejscami przyrost pokrywy śnieżnej o 10 cm, lokalnie 15 cm.",
    "komentarz": "Brak.", "biuro": "Centralne Biuro Prognoz Meteorologicznych w Warszawie",
    "teryt": ["2403", "2803", "2461"],
}
OTHER_COUNTY = {**SNOW, "id": "X1", "teryt": ["2403", "2417"]}
EXPIRED = {**SNOW, "id": "X2", "obowiazuje_od": "2026-12-12 06:00:00", "obowiazuje_do": "2026-12-13 12:00:00"}
SUMMER = {**SNOW, "id": "X3", "nazwa_zdarzenia": "Upał", "obowiazuje_od": "2027-07-01 11:00:00",
          "obowiazuje_do": "2027-07-01 20:00:00", "opublikowano": "2027-06-30 10:00:00"}

# Nazwy zjawisk z katalogu ostrzeżeń IMGW — każda musi zostać rozpoznana.
PHENOMENA = [
    "Intensywne opady śniegu", "Intensywne opady deszczu", "Silny deszcz z burzami", "Burze",
    "Burze z gradem", "Silny wiatr", "Silny mróz", "Opady marznące", "Oblodzenie",
    "Gęsta mgła", "Mgła intensywnie osadzająca szadź", "Zawieje / zamiecie śnieżne",
    "Upał", "Roztopy", "Przymrozki", "Silny wiatr z deszczem",
]


def check(label: str, ok: bool, detail: str = "") -> int:
    print(f"  {'✓' if ok else '✗'} {label}" + (f"  [{detail}]" if detail else ""))
    return 0 if ok else 1


def run_cases() -> int:
    failed = 0
    payload = json.dumps([SNOW, OTHER_COUNTY, EXPIRED])
    got = imgw.parse_warnings(payload, now=NOW)

    print("1. MIEJSCE")
    failed += check("z trzech ostrzeżeń zostaje jedno (2803, aktualne)", len(got) == 1, str(len(got)))
    failed += check("powiat sąsiedni odpada", all(a["external_id"].endswith(SNOW["id"]) for a in got))

    print("2. CZAS")
    snow = got[0]
    failed += check("zima: 17:27 lokalnie → 16:27 UTC", snow["event_at"] == datetime(2026, 12, 13, 16, 27),
                    str(snow["event_at"]))
    failed += check("zima: 10:00 lokalnie → 09:00 UTC", snow["event_until"] == datetime(2026, 12, 14, 9, 0),
                    str(snow["event_until"]))
    summer = imgw.warning_to_article(SUMMER)
    failed += check("lato: 11:00 lokalnie → 09:00 UTC", summer["event_at"] == datetime(2027, 7, 1, 9, 0),
                    str(summer["event_at"]))
    failed += check("treść podaje termin LOKALNY", "do 14.12 10:00" in snow["content"], snow["content"][:90])
    failed += check("wygasłe (koniec 13.12 13:00) nie wchodzi", not any(a["external_id"].endswith("X2") for a in got))
    failed += check("„Komentarz: Brak.” nie trafia do treści", "Komentarz" not in snow["content"])

    print("3. ROZPOZNANIE")
    failed += check("wpis jest ostrzeżeniem dla `weather_alert`", is_weather_alert(snow["title"], snow["content"]))
    for name in PHENOMENA:
        art = imgw.warning_to_article({**SNOW, "nazwa_zdarzenia": name})
        failed += check(f"rozpoznane: {name}", is_weather_alert(art["title"], art["content"]))
    failed += check("url unikalny per ostrzeżenie", snow["url"].endswith("#" + SNOW["id"]))
    failed += check(
        "prefiks zjawiska do scalania przedłużeń",
        imgw._phenomenon_prefix(snow["external_id"]) == "imgw:2803:intensywne-opady-sniegu:",
        imgw._phenomenon_prefix(snow["external_id"]),
    )
    failed += check("treść ≥ 120 zn. (przechodzi kategoryzację)", len(snow["content"]) >= 120, str(len(snow["content"])))

    print("4. ODPORNOŚĆ")
    for bad, label in (('{"error": "x"}', "obiekt zamiast listy"), ("<html>", "nie-JSON")):
        try:
            imgw.parse_warnings(bad, now=NOW)
            failed += check(f"{label} rzuca", False)
        except (ValueError, json.JSONDecodeError):
            failed += check(f"{label} rzuca", True)
    failed += check("pusta lista = brak ostrzeżeń (nie błąd)", imgw.parse_warnings("[]", now=NOW) == [])
    failed += check("rekord bez terminu pominięty",
                    imgw.warning_to_article({**SNOW, "obowiazuje_do": ""}) is None)
    return failed


def run_live() -> int:
    import httpx
    print("LIVE — jedno żądanie do API IMGW")
    response = httpx.get(imgw.API_URL, timeout=20)
    response.raise_for_status()
    data = response.json()
    mine = imgw.parse_warnings(response.text)
    print(f"  ostrzeżeń w kraju: {len(data)}, dla powiatu 2803 (aktualnych): {len(mine)}")
    for article in mine:
        print(f"   · {imgw.describe(article)}")
    return 0


def main() -> int:
    failed = run_cases()
    if "--live" in sys.argv:
        failed += run_live()
    print()
    print("WYNIK:", "OK" if not failed else f"{failed} błędów")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
