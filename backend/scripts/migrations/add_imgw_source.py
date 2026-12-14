"""
Migration: ostrzeżenia meteorologiczne IMGW jako źródło (2026-12-14)

Do 14.12.2026 ostrzeżenie trafiało do serwisu tylko przepisane przez gminę albo
profil FB. Źródło czyta publiczne API IMGW (`warningsmeteo`, JSON, bez klucza)
i bierze ostrzeżenia dla powiatu działdowskiego (TERYT 2803). Szczegóły:
`src/scrapers/imgw_warnings.py`.

⚠️ KOD PRZED DANYMI (jak `add_gmina_fb_sources`): wiersz w `sources` bez kodu,
który zna nazwę źródła, kończy się w przebiegu 6:00 komunikatem „no scraper”.
Kolejność: deploy kodu → ta migracja → pierwsze pobranie o :07 lub :37.

Idempotentna (dopasowanie po nazwie).

Użycie:
    cd backend && python -m scripts.migrations.add_imgw_source
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

backend_path = Path(__file__).parent.parent.parent
sys.path.insert(0, str(backend_path))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.config import settings

SOURCE = {
    "name": "IMGW - ostrzeżenia meteo",
    "type": "api",
    "url": "https://danepubliczne.imgw.pl/api/data/warningsmeteo",
    "config": {"scraper_class": "ImgwWarningsScraper", "teryt": "2803"},
}


async def migrate():
    print("=" * 70)
    print("Migration: źródło „IMGW - ostrzeżenia meteo”")
    print("=" * 70)
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    params = {
        "name": SOURCE["name"],
        "type": SOURCE["type"],
        "url": SOURCE["url"],
        "config": json.dumps(SOURCE["config"], ensure_ascii=False),
    }
    async with engine.begin() as conn:
        row = (await conn.execute(
            text("SELECT id FROM sources WHERE name = :name"), {"name": SOURCE["name"]},
        )).fetchone()
        if row:
            await conn.execute(text("""
                UPDATE sources SET url = :url, scraping_config = CAST(:config AS jsonb)
                WHERE id = :id
            """), {**params, "id": row.id})
            print(f"✓ już jest (id={row.id}) — konfiguracja odświeżona")
        else:
            await conn.execute(text("""
                INSERT INTO sources (name, type, url, scraping_config, status, created_at)
                VALUES (:name, :type, :url, CAST(:config AS jsonb), 'active', NOW())
            """), params)
            print("✓ dodane")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(migrate())
