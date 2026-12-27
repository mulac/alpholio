"""CLI entry for cash-flow backtests."""

import json
from datetime import date
from pathlib import Path

from alpholio.backtest.engine import parse_weights, run
from alpholio.backtest.reporting import report_prices, requested_as_of
from alpholio.macro import default_cache_path, load_macro
from alpholio.database import report_connection


def add_parser(commands):
    parser = commands.add_parser("backtest", help="Replay ledger cash flows against a strategy")
    parser.add_argument("--weights", default="VWRL:1",
                        help="Allocation, e.g. VWRL:0.6,VUSA:0.4")
    parser.add_argument("--benchmark", default="VWRL")
    parser.add_argument("--rebalance", default="on_flow", choices=("on_flow", "monthly", "never"))
    parser.add_argument("--cost-bps", type=int, default=0)
    parser.add_argument("--prices", type=Path, help="CSV with date,symbol,currency,close,kind")
    parser.add_argument("--cache", type=Path, help="JSON price cache")
    parser.add_argument("--live", action="store_true", help="Fetch missing prices when online")
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--include-bank-spending", action="store_true")
    parser.add_argument("--include-bank-transfers", action="store_true")
    return parser


def run_cli(settings, args):
    weights = parse_weights(args.weights)
    symbols = tuple(dict.fromkeys([*weights, args.benchmark.upper(), "CASH"]))
    db = report_connection(settings.db)
    try:
        prices, source = report_prices(
            settings, symbols, csv_path=args.prices, cache_path=args.cache, live=args.live, db=db,
        )
        result = run(db, prices, price_source=source, weights=weights, benchmark=args.benchmark.upper(),
                     rebalance=args.rebalance, cost_bps=args.cost_bps, as_of=requested_as_of(args.as_of),
                     macro=load_macro(cache_path=default_cache_path(settings.db)),
                     include_bank_spending=args.include_bank_spending,
                     include_bank_transfers=args.include_bank_transfers)
    finally:
        db.close()
    print(json.dumps(result.as_dict(), indent=2))
    return result
