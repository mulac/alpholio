import logging
from datetime import date
from alpholio.core.models import Trade
from alpholio.core.types import StockSplit

# TODO: store in a database
TSLA_SPLITS = [
    StockSplit("TSLA", date(2020, 8, 31), 5),
    StockSplit("TSLA", date(2022, 8, 25), 3),
]

SPLITS = {"TSLA": TSLA_SPLITS}


def get_splits(symbol: str) -> list[StockSplit]:
    return SPLITS.get(symbol) or []


def apply_split(trade: Trade) -> Trade:
    for split in get_splits(trade.symbol):
        if trade.timestamp.date() < split.date:
            trade.quantity *= split.ratio
            logging.info(
                f"Applied {split.ratio}:1 split to {trade.symbol} trade {trade.timestamp.date()} - New Qty: {trade.quantity:.2f}"
            )
    return trade
