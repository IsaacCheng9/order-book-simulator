from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from order_book_simulator.database import get_stocks as get_stocks_module
from order_book_simulator.database.get_stocks import StockLoader


@pytest.mark.asyncio
async def test_stock_loader_bulk_upserts_in_batches_and_updates_on_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bulk-upsert stocks via executemany and update existing rows on conflict."""
    csv_path = tmp_path / "nasdaq.csv"
    csv_path.write_text(
        "Symbol,Name,Last Sale\n"
        "AAPL,Apple Inc.,$150.25\n"
        "PENNY,Sub Penny Corp,$0.005\n"
        "MICRO,Ultra Low Corp,$0.0005\n"
        "BAD,Broken Price Corp,N/A\n",
        encoding="utf-8",
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(
            text("""
                CREATE TABLE stock (
                    id CHAR(32) PRIMARY KEY,
                    ticker VARCHAR(20) NOT NULL UNIQUE,
                    company_name VARCHAR(255) NOT NULL,
                    min_order_size NUMERIC(20, 8) NOT NULL,
                    max_order_size NUMERIC(20, 8) NOT NULL,
                    price_precision INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        )

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    monkeypatch.setattr(get_stocks_module, "AsyncSessionLocal", session_factory)

    executed: list[tuple[str, bool]] = []

    @sa_event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_sql(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context
        if "INSERT INTO stock" in statement:
            executed.append((statement, executemany))

    loader = StockLoader(str(csv_path))
    await loader.insert_stocks_into_db(batch_size=2)

    # 3 valid rows with batch_size=2 -> 2 batched executes (batch of 2, batch of 1).
    assert len(executed) == 2
    assert executed[0][1] is True

    # Re-load with updated company name and price precision to verify upsert.
    csv_path.write_text(
        "Symbol,Name,Last Sale\n"
        "AAPL,Apple Incorporated,$155.00\n"
        "PENNY,Sub Penny Corp,$5.00\n"
        "MICRO,Ultra Low Corp,$0.0005\n",
        encoding="utf-8",
    )
    loader2 = StockLoader(str(csv_path))
    await loader2.insert_stocks_into_db(batch_size=10)

    # All 3 rows updated in a single executemany call.
    assert len(executed) == 3
    assert executed[2][1] is True

    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT ticker, company_name, min_order_size, "
                        "max_order_size, price_precision FROM stock ORDER BY ticker"
                    )
                )
            )
            .mappings()
            .all()
        )

    by_ticker = {row["ticker"]: row for row in rows}
    assert set(by_ticker) == {"AAPL", "MICRO", "PENNY"}
    assert by_ticker["AAPL"]["company_name"] == "Apple Incorporated"
    assert by_ticker["AAPL"]["price_precision"] == 4
    assert Decimal(str(by_ticker["AAPL"]["min_order_size"])) == Decimal(1)
    assert by_ticker["PENNY"]["price_precision"] == 4
    assert by_ticker["MICRO"]["price_precision"] == 8
    await engine.dispose()
