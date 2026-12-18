"""Podmienia skrót XXVIII sesji na wersję sprawdzoną z transkryptem. Tylko wiersz `pending`."""
import asyncio, json
from sqlmodel import select
from src.ai.council_summary import CouncilSummaryModel
from src.database.connection import async_session
from src.database.schema import CouncilSession

async def main():
    data = json.load(open("/tmp/sesja_xxviii.summary_poprawiony.json", encoding="utf-8"))
    CouncilSummaryModel(**data)
    async with async_session() as s:
        row = (await s.execute(select(CouncilSession).where(CouncilSession.youtube_id == "5NJqZ5yKjfk"))).scalars().first()
        if row is None or row.status != "pending":
            print("PRZERWANE, status:", row and row.status); return
        row.summary_json = json.dumps(data, ensure_ascii=False)
        row.claims_total = len(data["points"]); row.claims_flagged = 0; row.claims_flagged_text = None
        s.add(row); await s.commit()
        print("ZAPISANO id", row.id, row.session_number, row.session_date, "TOKEN", row.review_token)
asyncio.run(main())
