"""Stateless read-only Streamable HTTP MCP endpoint. No redirects, no writes."""

import json
from decimal import InvalidOperation

from alpholio.backtest.engine import compare_strategies, parse_weights, run
from alpholio.backtest.prices import PriceError
from alpholio.connections import configured_accounts
from alpholio.database import connect
from alpholio.inputs import parse_limit
from alpholio.ledger import cash_flows, current_positions, overview, provider_health
from alpholio.macro import default_cache_path, load_macro
from alpholio.planning import (
    contribution_pace,
    london_today,
    planning_snapshot,
    portfolio_value,
    sample_as_of,
)
from alpholio.projection import projection_summary
from alpholio.sample import build_sample_db
from alpholio.sync import prepare_storage

PROTOCOL_VERSIONS = (
    "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05",
)
SERVER_INFO = dict(name="alpholio", version="0.1.0")
MAX_MCP_BODY = 256 * 1024

TOOLS = (
    dict(
        name="portfolio_overview",
        description="Accounts, providers, totals, net contributions and savings stats. Read-only.",
        inputSchema=dict(
            type="object",
            properties=dict(sample=dict(type="boolean", description="Use the in-memory sample ledger")),
            additionalProperties=False,
        ),
    ),
    dict(
        name="list_cashflows",
        description="List canonical GBP cash flows with optional filters. Read-only.",
        inputSchema=dict(
            type="object",
            properties=dict(
                provider=dict(type="string"),
                flow_type=dict(type="string"),
                start=dict(type="string", description="ISO date inclusive"),
                end=dict(type="string", description="ISO date inclusive"),
                limit=dict(type="integer", minimum=1, maximum=500),
                sample=dict(type="boolean"),
            ),
            additionalProperties=False,
        ),
    ),
    dict(
        name="run_backtest",
        description="Replay cash flows against an allocation. Returns XIRR, TWR, drawdown and summaries.",
        inputSchema=dict(
            type="object",
            properties=dict(
                weights=dict(description="Allocation string or object, e.g. VWRL:0.6,VUSA:0.4"),
                benchmark=dict(type="string"),
                rebalance=dict(type="string"),
                cost_bps=dict(type="integer"),
                sample=dict(type="boolean"),
                provider=dict(type="string"),
                account=dict(type="string"),
            ),
            additionalProperties=False,
        ),
    ),
    dict(
        name="provider_status",
        description="Connection status, last sync and last error. Never returns secrets or tokens.",
        inputSchema=dict(
            type="object",
            properties=dict(sample=dict(type="boolean")),
            additionalProperties=False,
        ),
    ),
    dict(
        name="planning_summary",
        description="UK ISA allowance, 3/6/12-month contribution pace and monthly savings. Read-only.",
        inputSchema=dict(
            type="object",
            properties=dict(
                sample=dict(type="boolean", description="Use the in-memory sample ledger"),
                as_of=dict(type="string", description="ISO date for the planning snapshot"),
            ),
            additionalProperties=False,
        ),
    ),
    dict(
        name="project_wealth",
        description="Project future portfolio value in today's real GBP with Conservative, Base and Optimistic bands, years to a target, and an ISA versus GIA tax-drag illustration. Read-only.",
        inputSchema=dict(
            type="object",
            properties=dict(
                sample=dict(type="boolean", description="Use the in-memory sample ledger"),
                start=dict(type="number", description="Starting portfolio in today's GBP"),
                monthly=dict(type="number", description="Monthly contribution in today's GBP"),
                horizon=dict(type="integer", minimum=5, maximum=30),
                target=dict(type="number", description="Target goal in today's GBP"),
                conservative=dict(type="number"),
                base=dict(type="number"),
                optimistic=dict(type="number"),
                tax_band=dict(type="string", description="UK tax band: basic, higher or additional",
                              enum=["basic", "higher", "additional"]),
            ),
            additionalProperties=False,
        ),
    ),
    dict(
        name="get_positions",
        description="Current holdings, cash, concentration, economic currency exposure and settlement currency exposure. Read-only.",
        inputSchema=dict(
            type="object",
            properties=dict(sample=dict(type="boolean", description="Use the in-memory sample ledger")),
            additionalProperties=False,
        ),
    ),
    dict(
        name="compare_strategies",
        description="Replay the same cash-flow ledger against 2–4 named allocations. Read-only.",
        inputSchema=dict(
            type="object",
            properties=dict(
                strategies=dict(description="Two to four named allocations, or omit for the default 4-way set"),
                rebalance=dict(type="string"),
                cost_bps=dict(type="integer"),
                sample=dict(type="boolean"),
                as_of=dict(type="string", description="ISO date for the comparison"),
                provider=dict(type="string"),
                account=dict(type="string"),
                real=dict(type="boolean", description="Include CPIH-adjusted real returns"),
            ),
            additionalProperties=False,
        ),
    ),
)
TOOL_NAMES = {tool["name"] for tool in TOOLS}


def _rpc_result(identity, result):
    return dict(jsonrpc="2.0", id=identity, result=result)


def _rpc_error(identity, code, message):
    payload = dict(jsonrpc="2.0", error=dict(code=code, message=message))
    if identity is not None:
        payload["id"] = identity
    return payload


def _tool_text(data, *, is_error=False):
    return dict(content=[dict(type="text", text=json.dumps(data, default=str))],
                isError=is_error, structuredContent=data)


def _truthy(value):
    if isinstance(value, bool):
        return value
    return str(value).lower() in {"1", "true", "yes"}


def _open_db(settings, sample):
    if sample:
        return build_sample_db(), True
    prepare_storage(settings)
    return connect(settings.db), False


def _safe_health(rows):
    cleaned = []
    for row in rows:
        cleaned.append(dict(
            provider=row.get("provider"), label=row.get("label"),
            status=row.get("status"), last_success_at=row.get("last_success_at"),
            last_started_at=row.get("last_started_at"),
            last_finished_at=row.get("last_finished_at"),
            last_error=row.get("last_error"), events=row.get("events"),
        ))
    return cleaned


def _weights(value):
    if value is None or value == "":
        return parse_weights("VWRL:1")
    if isinstance(value, dict):
        return parse_weights(",".join(f"{key}:{weight}" for key, weight in value.items()))
    return parse_weights(str(value))


def call_tool(settings, name, arguments, prices_loader):
    arguments = arguments or {}
    if name not in TOOL_NAMES:
        raise ValueError("Unknown tool")
    sample = _truthy(arguments.get("sample"))
    if sample:
        from alpholio.backtest.prices import load_fixture

        def prices_loader(symbols):
            return load_fixture(symbols, macro=load_macro(cache_path=default_cache_path(settings.db))), "fixture"

    db, owned = _open_db(settings, sample)
    try:
        configured = () if sample else configured_accounts(settings)
        if name == "portfolio_overview":
            data = overview(db, configured)
            data["sample"] = sample
            data["providers"] = _safe_health(data.get("providers") or [])
            return data
        if name == "provider_status":
            return dict(sample=sample, providers=_safe_health(provider_health(db, configured)))
        if name == "list_cashflows":
            limit = parse_limit(arguments.get("limit"), default=100, maximum=500)
            rows = cash_flows(
                db,
                provider=arguments.get("provider") or None,
                flow_type=arguments.get("flow_type") or None,
                start=arguments.get("start") or None,
                end=arguments.get("end") or None,
                limit=limit,
            )
            return dict(sample=sample, base_currency="GBP", cash_flows=rows, count=len(rows))
        if name == "run_backtest":
            weights = _weights(arguments.get("weights"))
            benchmark = str(arguments.get("benchmark") or "VWRL").upper()
            rebalance = arguments.get("rebalance") or "on_flow"
            cost_bps = int(arguments.get("cost_bps") or 0)
            symbols = tuple(dict.fromkeys([*weights, benchmark, "CASH"]))
            loaded = prices_loader(symbols)
            prices, source = loaded if isinstance(loaded, tuple) else (loaded, None)
            result = run(db, prices, weights=weights, benchmark=benchmark,
                         rebalance=rebalance, cost_bps=cost_bps,
                         provider=arguments.get("provider"),
                         account=arguments.get("account"),
                         price_source=source,
                         macro=load_macro(cache_path=default_cache_path(settings.db)))
            payload = result.as_dict()
            payload["sample"] = sample
            if source:
                payload["price_source"] = source
            payload["summary"] = dict(
                xirr=payload["strategy"]["metrics"]["xirr"],
                twr=payload["strategy"]["metrics"]["twr"],
                max_drawdown=payload["strategy"]["metrics"]["max_drawdown"],
                monthly=payload["cash_flows"]["monthly"],
                annual=payload["cash_flows"]["annual"],
            )
            return payload
        if name == "planning_summary":
            as_of = arguments.get("as_of")
            day = None
            if as_of:
                from datetime import date
                day = date.fromisoformat(str(as_of))
            elif sample:
                day = sample_as_of(db)
            snapshot = planning_snapshot(db, configured, as_of=day, sample=sample)
            overview_data = overview(db, configured)
            return dict(
                sample=sample,
                as_of=snapshot["as_of"],
                isa=snapshot["isa"],
                pace=snapshot["pace"],
                monthly_savings=overview_data.get("monthly_savings"),
                portfolio=snapshot["portfolio"],
            )
        if name == "project_wealth":
            start = arguments.get("start")
            monthly = arguments.get("monthly")
            if start in (None, "") or monthly in (None, ""):
                as_of = sample_as_of(db) if sample else None
                wealth = portfolio_value(db, configured)
                pace = contribution_pace(db, as_of=as_of)
                if start in (None, ""):
                    start = wealth.get("value") or 0
                if monthly in (None, ""):
                    monthly = pace["avg_12m"] if pace.get("avg_12m") not in (None, "", "0") else (
                        pace.get("avg_3m") or 0)
            horizon = arguments.get("horizon")
            if horizon in (None, ""):
                horizon = 20
            payload = projection_summary(
                start=start,
                monthly=monthly,
                horizon=horizon,
                target=arguments.get("target") if arguments.get("target") not in (None, "") else 1000000,
                conservative=arguments.get("conservative"),
                base=arguments.get("base"),
                optimistic=arguments.get("optimistic"),
                tax_band=arguments.get("tax_band"),
            )
            payload["sample"] = sample
            payload["summary"] = dict(
                start=payload["start"],
                monthly=payload["monthly"],
                horizon=payload["horizon"],
                target=payload["target"],
                conservative_terminal=payload["bands"]["conservative"]["terminal"],
                base_terminal=payload["bands"]["base"]["terminal"],
                optimistic_terminal=payload["bands"]["optimistic"]["terminal"],
                conservative_years=payload["bands"]["conservative"]["years_to_target"],
                base_years=payload["bands"]["base"]["years_to_target"],
                optimistic_years=payload["bands"]["optimistic"]["years_to_target"],
                isa_advantage=payload["tax_drag"]["isa_advantage"],
                tax_band=payload.get("tax_band"),
                cgt_rate=payload["tax_drag"].get("cgt_rate"),
            )
            return payload
        if name == "get_positions":
            payload = current_positions(db)
            payload["sample"] = sample
            return payload
        if name == "compare_strategies":
            rebalance = arguments.get("rebalance") or "on_flow"
            cost_bps = int(arguments.get("cost_bps") or 0)
            specs = arguments.get("strategies")
            from alpholio.backtest.engine import parse_strategy_list
            parsed = parse_strategy_list(specs)
            symbols = []
            for spec in parsed:
                symbols.extend(spec["weights"])
            symbols.append("CASH")
            loaded = prices_loader(tuple(dict.fromkeys(symbols)))
            prices, source = loaded if isinstance(loaded, tuple) else (loaded, None)
            as_of = arguments.get("as_of")
            if as_of:
                from datetime import date
                day = date.fromisoformat(str(as_of))
            elif sample:
                day = sample_as_of(db)
            else:
                day = london_today()
            payload = compare_strategies(
                db, prices, parsed, rebalance=rebalance, cost_bps=cost_bps,
                as_of=day, price_source=source,
                real=_truthy(arguments.get("real")),
                provider=arguments.get("provider"), account=arguments.get("account"),
                macro=load_macro(cache_path=default_cache_path(settings.db)),
            )
            payload["sample"] = sample
            if source:
                payload["price_source"] = source
            payload["summary"] = [
                dict(name=book["name"], terminal_value=book["metrics"]["terminal_value"],
                     net_profit=book["metrics"]["net_profit"], xirr=book["metrics"]["xirr"],
                     twr=book["metrics"]["twr"], max_drawdown=book["metrics"]["max_drawdown"],
                     real_terminal_value=book["metrics"].get("real_terminal_value"),
                     real_net_contributions=book["metrics"].get("real_net_contributions"),
                     real_profit=book["metrics"].get("real_profit"),
                     real_xirr=book["metrics"].get("real_xirr"))
                for book in payload["strategies"]
            ]
            actual = payload.get("actual_portfolio") or {}
            if actual:
                metrics = actual.get("metrics") or {}
                payload["summary"].append(dict(
                    name=actual.get("name") or "Actual portfolio",
                    terminal_value=metrics.get("terminal_value"),
                    net_profit=metrics.get("net_profit"),
                    xirr=metrics.get("xirr"),
                    twr=metrics.get("twr"),
                    max_drawdown=metrics.get("max_drawdown"),
                    real_terminal_value=metrics.get("real_terminal_value"),
                    real_net_contributions=metrics.get("real_net_contributions"),
                    real_profit=metrics.get("real_profit"),
                    real_xirr=metrics.get("real_xirr"),
                ))
            return payload
        raise ValueError("Unknown tool")
    finally:
        if owned or sample:
            db.close()
        else:
            db.close()


def handle_rpc(settings, message, prices_loader):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "Invalid Request"), 400
    method = message.get("method")
    identity = message.get("id", None)
    params = message.get("params") or {}
    notification = "id" not in message
    if method == "initialize":
        requested = (params.get("protocolVersion") if isinstance(params, dict) else None)
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        result = dict(
            protocolVersion=version,
            capabilities=dict(tools=dict(listChanged=False)),
            serverInfo=SERVER_INFO,
            instructions="Read-only Alpholio ledger. Tools never write data or return secrets.",
        )
        return _rpc_result(identity, result), 200
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None, 202
    if method == "ping":
        return _rpc_result(identity, {}), 200
    if method == "tools/list":
        return _rpc_result(identity, dict(tools=list(TOOLS))), 200
    if method == "tools/call":
        if not isinstance(params, dict):
            return _rpc_error(identity, -32602, "Invalid params"), 200
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name not in TOOL_NAMES:
            return _rpc_result(identity, _tool_text(dict(error="Unknown tool"), is_error=True)), 200
        try:
            data = call_tool(settings, name, arguments, prices_loader)
        except (PriceError, ValueError) as exc:
            return _rpc_result(identity, _tool_text(dict(error=str(exc)), is_error=True)), 200
        except InvalidOperation:
            return _rpc_result(identity, _tool_text(dict(error="Invalid number"), is_error=True)), 200
        except Exception:
            return _rpc_result(identity, _tool_text(dict(error="Tool failed"), is_error=True)), 200
        return _rpc_result(identity, _tool_text(data)), 200
    if notification:
        return None, 202
    return _rpc_error(identity, -32601, "Method not found"), 200
