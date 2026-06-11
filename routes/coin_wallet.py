"""Wallet-holder inference helpers for coin routes."""

import time
from collections import defaultdict

from addresses import normalize_address
from db import get_db_ctx, query_wallet_log_messages, to_taipei_str
from routes._entities import CA_SOL_BLOCKLIST, RE_CA_EVM, RE_CA_SOL
import wallet_aggregator


def normalize_holder_ca(value):
    """Return canonical CA string for holder lookups, or None if invalid."""
    raw = (value or "").strip().strip("`")
    if not raw:
        return None
    if RE_CA_EVM.fullmatch(raw):
        return normalize_address(raw)
    if RE_CA_SOL.fullmatch(raw) and raw not in CA_SOL_BLOCKLIST:
        return raw
    return None


def _holder_addr_key(ev):
    return ev.wallet_addr or ev.wallet_name or "unknown"


def _event_sort_key(ev):
    return ev.timestamp or 0


# Holder-status inference now lives in wallet_aggregator so the in-window
# rollup, the cross-window deriver and this coin-page lookup all share one rule.
_holder_amount_value = wallet_aggregator.holder_amount_value
_wallet_holding_status = wallet_aggregator.wallet_holding_status


def _wallet_cost_basis(buys):
    """Return (avg_cost_price, avg_cost_mc) for a wallet's BUY events.

    - avg_cost_price: total USD spent / total tokens acquired = true average
      cost per token, over buys that report a unit price.
    - avg_cost_mc: USD-weighted average entry market cap (meme-native "進場成本",
      readable and directly comparable to current MC).
    Either is 0.0 when the underlying field isn't present on any buy.
    """
    priced = [e for e in buys if e.price_usd and e.usd_value]
    cost_tokens = sum(e.usd_value / e.price_usd for e in priced)
    cost_usd = sum(e.usd_value for e in priced)
    avg_cost_price = (cost_usd / cost_tokens) if cost_tokens else 0.0

    mc_buys = [e for e in buys if e.mc_usd and e.usd_value]
    mc_weight = sum(e.usd_value for e in mc_buys)
    avg_cost_mc = (
        sum(e.mc_usd * e.usd_value for e in mc_buys) / mc_weight
    ) if mc_weight else 0.0
    return avg_cost_price, avg_cost_mc


def _holder_event_payload(ev):
    return {
        "id": getattr(ev, "source_message_id", None),
        "date": ev.date,
        "time": to_taipei_str(ev.date),
        "action": ev.action,
        "usd_value": ev.usd_value,
        "sold_pct": ev.sold_pct,
        "holds_amount": ev.holds_amount,
        "holds_pct": ev.holds_pct,
        "pnl_usd": ev.pnl_usd,
        "pnl_pct": ev.pnl_pct,
        "has_pnl": ev.has_pnl,
        "mc_usd": ev.mc_usd,
        "price_usd": ev.price_usd,
        "chat_name": getattr(ev, "source_chat_name", ""),
        "snippet": (getattr(ev, "source_text", "") or "")[:260],
    }


def verify_holders_onchain(ca, chain, wallet_addrs, max_wallets=10):
    """On-demand gmgn-cli reconcile for the coin-page holder view.

    The TG-derived "holding" status is only as fresh as the tracker bot's last
    snapshot — burns and silent transfers never get a message, so a wallet
    can look held forever after it actually emptied (observed in the wild:
    a wallet burned its remainder right after a partial sell and stayed
    "holding" for days). This checks each wallet's real on-chain balance
    for `ca`.

    Returns (payload, http_status). Per-wallet verdicts keyed by normalized
    address: onchain = "confirmed" (with usd/balance/uPnL) | "gone" | "error".
    Note: a token below the wallet's top-50 holdings by USD is reported
    "gone" — at that rank it is dust either way.
    """
    import gmgn_client  # local import: keep module import-safe if CLI absent
    from config import GMGN_RECONCILE_TIMEOUT_SECS, GMGN_RECONCILE_PAUSE_SECS

    ca_norm = normalize_holder_ca(ca)
    if not ca_norm:
        return {"error": "CA 格式無效"}, 400
    if not gmgn_client.available():
        return {"error": "gmgn-cli 不可用(npm i -g gmgn-cli 或設 GMGN_CLI_PATH)"}, 503
    code = gmgn_client.to_chain_code(chain)
    if not code:
        return {"error": f"不支援的鏈:{chain or '?'}"}, 400

    addrs = []
    seen = set()
    for a in wallet_addrs or []:
        key = normalize_address(a)
        if key and key not in seen:
            seen.add(key)
            addrs.append(key)
    requested = len(addrs)
    addrs = addrs[:max_wallets]

    results = {}
    for i, addr in enumerate(addrs):
        if i:
            time.sleep(GMGN_RECONCILE_PAUSE_SECS)
        try:
            onchain = gmgn_client.fetch_holdings(
                code, addr, limit=50, timeout=GMGN_RECONCILE_TIMEOUT_SECS)
        except Exception as exc:
            results[addr] = {"onchain": "error", "error": str(exc)[:200]}
            continue
        match = next((h for h in onchain if h["ca"] == ca_norm), None)
        if match and (match["balance"] > 0 or match["usd_value"] > 0):
            results[addr] = {
                "onchain": "confirmed",
                "usd_value": match["usd_value"],
                "balance": match["balance"],
                "unrealized_profit": match["unrealized_profit"],
            }
        else:
            results[addr] = {"onchain": "gone"}

    return {
        "ca": ca_norm,
        "chain_code": code,
        "results": results,
        "checked": len(addrs),
        "requested": requested,
    }, 200


def find_wallet_holders_for_ca(ca, days=180, limit=2500):
    """Infer current holders from archived wallet_log messages."""
    ca = normalize_holder_ca(ca)
    if not ca:
        return {
            "ca": "",
            "days": days,
            "holders": [],
            "exited": [],
            "unknown": [],
            "total_wallets": 0,
            "parsed_events": 0,
            "matched_messages": 0,
        }

    try:
        days = int(days) if days is not None else 180
    except (TypeError, ValueError):
        days = 180
    days = max(1, min(days, 3650))
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 2500
    limit = max(100, min(limit, 10000))

    with get_db_ctx() as conn:
        rows = query_wallet_log_messages(
            conn, days=days, limit=limit, ca=ca,
            columns=("m.id, m.date, m.chat_id, m.chat_name, m.sender_name, m.text, "
                     "COALESCE(cc.prompt_profile, '') AS prompt_profile"),
        )

    by_wallet = defaultdict(list)
    token_symbol = ""
    chain = ""
    parsed_events = 0
    for row in rows:
        text = row["text"] or ""
        msg = {"id": row["id"], "date": row["date"], "text": text}
        ev = wallet_aggregator.parse_message(msg)
        if ev is None:
            continue
        parsed_events += 1
        if normalize_address(ev.token_ca) != ca:
            continue
        ev.source_message_id = row["id"]
        ev.source_chat_name = row["chat_name"] or ""
        ev.source_text = text
        token_symbol = token_symbol or ev.token_symbol
        chain = chain or ev.chain
        by_wallet[_holder_addr_key(ev)].append(ev)

    buckets = {"holding": [], "exited": [], "unknown": []}
    for wallet_key, evs in by_wallet.items():
        evs.sort(key=_event_sort_key)
        latest = evs[-1]
        first = evs[0]
        status, status_reason = _wallet_holding_status(latest)
        buys = [e for e in evs if e.action == "BUY"]
        sells = [e for e in evs if e.action == "SELL"]
        latest_pnl = next((e for e in reversed(evs) if e.has_pnl), None)
        # Cost basis for this wallet's position in this CA (from its buys).
        avg_cost_price, avg_cost_mc = _wallet_cost_basis(buys)
        item = {
            "wallet_name": latest.wallet_name or first.wallet_name or wallet_key,
            "wallet_addr": latest.wallet_addr or first.wallet_addr or "",
            "status": status,
            "status_reason": status_reason,
            "first_seen": first.date,
            "last_seen": latest.date,
            "last_time": to_taipei_str(latest.date),
            "last_action": latest.action,
            "buy_count": len(buys),
            "sell_count": len(sells),
            "buy_usd": sum(e.usd_value for e in buys),
            "sell_usd": sum(e.usd_value for e in sells),
            "net_flow_usd": sum(e.usd_value for e in buys) - sum(e.usd_value for e in sells),
            "holds_amount": latest.holds_amount,
            "holds_pct": latest.holds_pct,
            "sold_pct": latest.sold_pct,
            "pnl_usd": latest_pnl.pnl_usd if latest_pnl else 0.0,
            "pnl_pct": latest_pnl.pnl_pct if latest_pnl else 0.0,
            "has_pnl": bool(latest_pnl),
            "avg_cost_price": avg_cost_price,
            "avg_cost_mc": avg_cost_mc,
            "events": [_holder_event_payload(e) for e in reversed(evs[-5:])],
        }
        buckets[status].append(item)

    for values in buckets.values():
        values.sort(key=lambda x: (x["last_seen"] or "", x["buy_usd"]), reverse=True)

    return {
        "ca": ca,
        "symbol": token_symbol,
        "chain": chain,
        "days": days,
        "matched_messages": len(rows),
        "parsed_events": parsed_events,
        "total_wallets": len(by_wallet),
        "holder_count": len(buckets["holding"]),
        "exited_count": len(buckets["exited"]),
        "unknown_count": len(buckets["unknown"]),
        "holders": buckets["holding"],
        "exited": buckets["exited"],
        "unknown": buckets["unknown"],
        "method": "wallet_log_latest_event",
    }
