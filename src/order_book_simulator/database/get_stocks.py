"""
Gets stock data from a CSV downloaded from the NASDAQ website, which contains a
list of US stocks from the NASDAQ, NYSE, and AMEX exchanges.

Sources:
https://www.nasdaq.com/market-activity/stocks/screener
"""

import asyncio
import csv
import logging
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import DECIMAL, Uuid, bindparam, text

from order_book_simulator.database.connection import AsyncSessionLocal

logger = logging.getLogger(__name__)

STOCK_UPSERT_BATCH_SIZE = 500

_UPSERT_STOCK_SQL = text("""
    INSERT INTO stock (
        id, ticker, company_name, min_order_size,
        max_order_size, price_precision
    ) VALUES (
        :id, :ticker, :company_name, :min_order_size,
        :max_order_size, :price_precision
    ) ON CONFLICT (ticker) DO UPDATE SET
        company_name = EXCLUDED.company_name,
        min_order_size = EXCLUDED.min_order_size,
        max_order_size = EXCLUDED.max_order_size,
        price_precision = EXCLUDED.price_precision,
        updated_at = CURRENT_TIMESTAMP
""").bindparams(
    bindparam("id", type_=Uuid),
    bindparam("min_order_size", type_=DECIMAL(20, 8)),
    bindparam("max_order_size", type_=DECIMAL(20, 8)),
)


class StockLoader:
    def __init__(
        self, nasdaq_listings_path: str = "/app/resources/nasdaq_stocks_2025_02_11.csv"
    ):
        self.nasdaq_listings_path = Path(nasdaq_listings_path)
        self.stocks: dict[str, dict[str, Any]] = {}  # ticker -> stock data

        if not self.nasdaq_listings_path.exists():
            raise FileNotFoundError(
                f"NASDAQ listings not found: {nasdaq_listings_path}. Current directory: {Path.cwd()}"
            )

    def get_stocks(self) -> None:
        """Loads stock data from the CSV file into self.stocks."""
        with open(self.nasdaq_listings_path, "r", encoding="utf-8") as file:
            reader = csv.DictReader(file)
            for row in reader:
                try:
                    # Get last sale price and remove $ symbol
                    last_sale = float(row["Last Sale"].replace("$", ""))
                    ticker = row["Symbol"]

                    # Determine price precision based on price level
                    if last_sale < 0.001:  # Ultra-low priced stocks (e.g. $0.0003)
                        price_precision = 8
                    elif last_sale < 0.01:  # Sub-penny stocks (e.g. $0.004)
                        price_precision = 6
                    else:  # Regular stocks (e.g. $1.23)
                        price_precision = 4

                    self.stocks[ticker] = {
                        "id": uuid.uuid4(),
                        "ticker": ticker,
                        "company_name": row["Name"],
                        "min_order_size": Decimal(1),
                        "max_order_size": Decimal(1_000_000),
                        "price_precision": price_precision,
                    }
                    logger.debug(
                        f"Loaded NASDAQ data for {ticker} at ${last_sale:.6f} with precision {price_precision}"
                    )
                except (ValueError, KeyError) as e:
                    logger.error(f"Error processing NASDAQ row {row['Symbol']}: {e}")

        logger.info(f"Loaded {len(self.stocks)} stocks from NASDAQ")

    async def insert_stocks_into_db(
        self, batch_size: int = STOCK_UPSERT_BATCH_SIZE
    ) -> None:
        """Load all stocks and bulk-upsert them into the database in batches."""
        self.get_stocks()
        stock_rows = list(self.stocks.values())
        logger.info(f"Total of {len(stock_rows)} stocks to process")
        if not stock_rows:
            return

        async with AsyncSessionLocal() as session, session.begin():
            try:
                for start in range(0, len(stock_rows), batch_size):
                    batch = stock_rows[start : start + batch_size]
                    await session.execute(_UPSERT_STOCK_SQL, batch)
            except Exception as e:
                logger.error(f"Database transaction failed: {e}")
                raise  # Session.begin() will handle rollback

        logger.info(f"Initialised/updated {len(stock_rows)} stocks")


async def load_all_us_stocks():
    """Gets all US stocks and loads them into the database."""
    initialiser = StockLoader()
    await initialiser.insert_stocks_into_db()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(load_all_us_stocks())
