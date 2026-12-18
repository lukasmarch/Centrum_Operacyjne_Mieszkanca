"""
Migration: zgoda redakcji na tryb sztormowy `storm_alerts` (2026-12-18)

14–16.12.2026 ostrzeżenia IMGW (marznący deszcz zapowiedziany na następny dzień,
potem mgła) uruchomiły osiem płatnych przebiegów Apify (~0,82 USD) i 16.12
wyczerpały darmowy limit 5 USD. Od teraz sygnał zakłada tu wiersz i wysyła pytanie
na Telegram, a płatne pobranie rusza wyłącznie po akceptacji.

Addytywna — stary kod jej nie zauważy, więc idzie na produkcję PRZED kodem. Idempotentna.

Użycie:
    cd backend && python -m scripts.migrations.add_storm_alerts
"""
import asyncio
import sys
from pathlib import Path

backend_path = Path(__file__).parent.parent.parent
sys.path.insert(0, str(backend_path))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.config import settings

STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS storm_alerts (
        id SERIAL PRIMARY KEY,
        signal_key VARCHAR(200) NOT NULL UNIQUE,
        kind VARCHAR(10) NOT NULL,
        label VARCHAR(200) NOT NULL,
        detail TEXT,
        starts_at TIMESTAMP,
        ends_at TIMESTAMP,
        status VARCHAR(10) NOT NULL,
        review_token VARCHAR(64) UNIQUE,
        notified_at TIMESTAMP,
        decided_at TIMESTAMP,
        run_from TIMESTAMP,
        run_until TIMESTAMP,
        created_at TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc')
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_storm_alerts_status ON storm_alerts (status)",
)


async def migrate():
    print("=" * 60)
    print("Migration: storm_alerts")
    print("=" * 60)
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    async with engine.begin() as conn:
        for stmt in STATEMENTS:
            await conn.execute(text(stmt))
    await engine.dispose()
    print("✓ storm_alerts + indeks")
    print("\n✅ Migracja zakończona")


if __name__ == "__main__":
    asyncio.run(migrate())
