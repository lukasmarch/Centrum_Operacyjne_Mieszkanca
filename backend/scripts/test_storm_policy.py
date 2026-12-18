"""
Weryfikacja trybu sztormowego (`services/storm_policy.py`).

22.08.2026 przez gminę przeszła nawałnica: Energa zgłosiła wyłączenia w Gralewie,
Grądach i Kopaniarzach, mieszkaniec zgłosił brak wody, a strona milczała — bo
Facebooka poza profilem gminy czytamy raz na dobę, o 6:00. Tryb sztormowy sięga
po płatne źródła TYLKO w dniu, w którym rytm dwóch przebiegów nie wystarcza.

Test pilnuje obu stron naraz, bo ciągną w przeciwne strony: tryb ma się włączyć,
gdy dzieje się coś realnego, i NIE MOŻE włączać się w zwyczajny wtorek — każde
uruchomienie kosztuje przebieg Apify.

  1. PRÓG    — ile wyłączeń przestaje być zbiegiem okoliczności;
  2. HAMULCE — odstęp od ostatniego pobrania i godziny doby.

Sygnały i zgoda z Telegrama (od 18.12.2026): `test_storm_alerts`.

Użycie:
    cd backend && python -m scripts.test_storm_policy
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

backend_path = Path(__file__).parent.parent
sys.path.insert(0, str(backend_path))

from src.services import storm_policy

NOW = datetime(2026, 8, 22, 9, 15)          # 11:15 czasu lokalnego
NOW_LOCAL = datetime(2026, 8, 22, 11, 15)


def run_cases() -> int:
    print("=" * 74)
    print("1. PRÓG — kiedy wyłączenia są serią (sygnały i zgoda: test_storm_alerts)")
    print("=" * 74)

    checks = [
        (
            "seria zaczyna się od dwóch wyłączeń",
            storm_policy.LOCAL_OUTAGE_THRESHOLD == 2,
            storm_policy.LOCAL_OUTAGE_THRESHOLD,
        ),
    ]

    print()
    print("=" * 74)
    print("2. HAMULCE — żeby tryb sztormowy nie stał się trzecim przebiegiem")
    print("=" * 74)

    checks += [
        (
            "godzina 11:15 mieści się w oknie",
            storm_policy.within_active_hours(NOW_LOCAL),
            f"okno {storm_policy.ACTIVE_HOURS}",
        ),
        (
            "o 4 nad ranem nie płacimy za Apify",
            not storm_policy.within_active_hours(NOW_LOCAL.replace(hour=4)),
            "04:00 poza oknem",
        ),
        (
            "o 21:00 też nie — awarię zgłasza się wtedy telefonem",
            not storm_policy.within_active_hours(NOW_LOCAL.replace(hour=21)),
            "21:00 poza oknem",
        ),
        (
            "pobranie sprzed dwóch godzin blokuje kolejne",
            not storm_policy.enough_gap(NOW - timedelta(hours=2), NOW),
            f"odstęp min. {storm_policy.MIN_GAP_H} h",
        ),
        (
            "po czterech godzinach wolno znowu",
            storm_policy.enough_gap(NOW - timedelta(hours=4), NOW),
            "4 h > próg",
        ),
        (
            "źródło nigdy nie pobierane nie ma czego oszczędzać",
            storm_policy.enough_gap(None, NOW),
            "None → True",
        ),
        # Bezpiecznik kosztowy: przy sześciogodzinnej wichurze w oknie 6–22
        # tryb może dołożyć najwyżej tyle przebiegów, ile mieści się w odstępie.
        # Bezpiecznik kosztowy wprost z rachunku: plan Apify FREE to 5 US$/mies.,
        # poprzedni cykl zamknął się na 3,93 US$, jeden profil FB kosztuje ~0,027 US$.
        # Zapas ≈ 1 US$, więc doba sztormowa nie może kosztować więcej niż ~0,33 US$.
        (
            "doba sztormowa mieści się w zapasie budżetu Apify",
            (int((storm_policy.ACTIVE_HOURS[1] - storm_policy.ACTIVE_HOURS[0])
                 / storm_policy.MIN_GAP_H) * 3 * 0.027) <= 0.35,
            f"{int((storm_policy.ACTIVE_HOURS[1] - storm_policy.ACTIVE_HOURS[0]) / storm_policy.MIN_GAP_H)}"
            f" przebiegów × 3 profile × 0,027 US$ = "
            f"{int((storm_policy.ACTIVE_HOURS[1] - storm_policy.ACTIVE_HOURS[0]) / storm_policy.MIN_GAP_H) * 3 * 0.027:.2f} US$",
        ),

        # --- trwa czy dopiero będzie ------------------------------------------
        # Energa re-scrapuje wpisy planowane co 3 h, więc wyłączenie ogłoszone
        # na 28 sierpnia ma dziś świeży `scraped_at`. Pomiar 22.08 przed tą
        # poprawką: sześć „wyłączeń w gminie", z czego trzy na przyszły tydzień.
        (
            "zapowiedź na przyszły tydzień nie jest sztormem",
            not storm_policy.is_ongoing(NOW + timedelta(days=6),
                                        NOW + timedelta(days=6, hours=5), NOW),
            "28 sierpnia → nie liczy się",
        ),
        (
            "wyłączenie trwające teraz liczy się",
            storm_policy.is_ongoing(NOW - timedelta(hours=1),
                                    NOW + timedelta(hours=3), NOW),
            "trwa → liczy się",
        ),
        (
            "wyłączenie zaczynające się za godzinę też",
            storm_policy.is_ongoing(NOW + timedelta(hours=1),
                                    NOW + timedelta(hours=5), NOW),
            f"margines {storm_policy.ONGOING_MARGIN_H} h",
        ),
        (
            "wyłączenie zakończone przed godziną już nie",
            not storm_policy.is_ongoing(NOW - timedelta(hours=5),
                                        NOW - timedelta(hours=1), NOW),
            "po wszystkim",
        ),
        (
            "awaria bez terminu liczy się jak trwająca (kanał bieżących Energi)",
            storm_policy.is_ongoing(None, None, NOW),
            "brak terminu → trwa",
        ),
    ]

    failed = 0
    for label, ok, detail in checks:
        failed += not ok
        print(f"{'✓' if ok else '✗'} {label:.<62} {detail}")

    print("-" * 74)
    print(f"{len(checks) - failed}/{len(checks)} zgodnych z oczekiwaniem")
    return failed


def main() -> int:
    return run_cases()


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
