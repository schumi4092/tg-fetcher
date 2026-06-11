"""Cross-chat resonance digest — the layer that reads the summaries for you.

Each auto-summarize slot produces one report per chat; the highest-value
signal (a coin being *discussed* in a group while smart-money wallets are
*actually buying it* in the same window) ends up split across reports and
relied on the human noticing it. This module runs after a slot completes:

1. Deterministic pass: harvest tickers/CAs from every summary of the slot,
   intersect across chats (majors blocklisted), classify each source as
   錢包 / 群聊 / 推送, and collect any 🚨 on-chain reconcile alerts.
2. Only if something resonates (or an alert fired): one LLM call synthesizes
   a "本窗口要看的事" page, saved into daily_summaries as chat_id='resonance'
   so it shows up in the normal timeline UI and the embedding store.

Verb fidelity is enforced in the prompt: posting a CA / following is never
treated as buying — only wallet-sourced flow counts as real money.
"""

from collections import defaultdict

from addresses import normalize_address
from ai_backend import ai_available, ai_call
from config import (
    RESONANCE_MAX_TOKENS,
    RESONANCE_MIN_SOURCES,
    RESONANCE_MODEL,
    logger,
)
from db import get_db_ctx
from entities import context_line, harvest_entities_from_text, harvest_from_summary_json
from prompts import PROMPT_RESONANCE, SYS_RESONANCE

RESONANCE_CHAT_ID = "resonance"
RESONANCE_CHAT_NAME = "🔀 跨群共振"

# Natives / stables / infra that appear in nearly every report — intersecting
# on these would make every slot "resonate". Tradeable memes stay out of here.
MAJOR_TICKERS = {
    "BTC", "WBTC", "ETH", "WETH", "SOL", "WSOL", "BNB", "WBNB", "SUI",
    "USDC", "USDT", "DAI", "BUSD", "USD", "TON", "TRX", "XRP", "AVAX",
    "MATIC", "POL", "ARB", "OP", "BASE", "GAS", "FDV", "MC", "ATH", "PNL",
}

ALERT_HEADING = "🚨 鏈上對帳警示"


def _source_kind(profile):
    if profile in ("wallet_log", "wallet_log_priority"):
        return "錢包"
    if profile == "broadcast":
        return "推送"
    return "群聊"


def _collect_slot_rows(date_str, slot):
    with get_db_ctx() as conn:
        return conn.execute(
            """
            SELECT ds.id, ds.chat_id, ds.chat_name, ds.summary, ds.summary_json,
                   COALESCE(cc.prompt_profile, '') AS profile
            FROM daily_summaries ds
            LEFT JOIN chat_category_map map ON map.chat_id = ds.chat_id
            LEFT JOIN chat_categories cc ON cc.id = map.category_id
            WHERE ds.date = ? AND ds.summary_slot = ? AND ds.source = 'auto'
              AND ds.chat_id != ?
            """,
            (date_str, slot or "", RESONANCE_CHAT_ID),
        ).fetchall()


def _harvest_row(row):
    """Symbols + normalized CAs for one summary row (majors filtered)."""
    ents = harvest_entities_from_text(row["summary"] or "")
    j = harvest_from_summary_json(row["summary_json"])
    symbols = {s for s in (ents["symbol"] | j["symbol"]) if s not in MAJOR_TICKERS}
    cas = {normalize_address(c) for c in (ents["ca"] | j["ca"])}
    return symbols, cas


def find_resonance(rows, min_sources=None):
    """Deterministic intersection: entity → the chats (with kinds) it spans.

    Returns a list of dicts sorted strongest-first: wallet×non-wallet combos,
    then by source count. Pure function — unit-testable without a DB.
    """
    min_sources = min_sources or RESONANCE_MIN_SOURCES
    hits = defaultdict(dict)  # (etype, value) -> chat_id -> source info
    for row in rows:
        symbols, cas = _harvest_row(row)
        kind = _source_kind(row["profile"])
        for etype, values in (("symbol", symbols), ("ca", cas)):
            for v in values:
                needle = f"${v}" if etype == "symbol" else v
                hits[(etype, v)][row["chat_id"]] = {
                    "chat_name": row["chat_name"],
                    "kind": kind,
                    "quote": context_line(row["summary"], [needle], max_len=80),
                }

    out = []
    for (etype, value), sources in hits.items():
        if len(sources) < min_sources:
            continue
        kinds = {s["kind"] for s in sources.values()}
        out.append({
            "type": etype,
            "value": value,
            "sources": list(sources.values()),
            "has_wallet": "錢包" in kinds,
            "cross_kind": len(kinds) > 1,
        })
    out.sort(key=lambda e: (
        not (e["has_wallet"] and e["cross_kind"]),  # 錢包×討論 first
        not e["cross_kind"],
        -len(e["sources"]),
    ))
    return out


def _collect_alerts(rows):
    """Pull 🚨 on-chain reconcile alert sections out of wallet summaries."""
    alerts = []
    for row in rows:
        text = row["summary"] or ""
        idx = text.find(ALERT_HEADING)
        if idx < 0:
            continue
        tail = text[idx:]
        nxt = tail.find("\n#", 1)
        section = tail[:nxt] if nxt > 0 else tail[:1500]
        alerts.append(f"[{row['chat_name']}]\n{section.strip()}")
    return alerts


def _profile_flags(entities):
    """Mark each resonant entity 已有檔案/無檔案 against coin_profiles."""
    with get_db_ctx() as conn:
        rows = conn.execute("SELECT symbol, ca FROM coin_profiles").fetchall()
    known_symbols = {(r["symbol"] or "").upper() for r in rows}
    known_cas = {normalize_address(r["ca"]) for r in rows if r["ca"]}
    for e in entities:
        if e["type"] == "symbol":
            e["profiled"] = e["value"] in known_symbols
        else:
            e["profiled"] = e["value"] in known_cas
    return entities


def _render_resonance_block(entities, top_n=12):
    lines = []
    for e in entities[:top_n]:
        label = f"${e['value']}" if e["type"] == "symbol" else f"`{e['value']}`"
        flag = "已有檔案" if e.get("profiled") else "無檔案"
        srcs = " × ".join(f"{s['chat_name']}({s['kind']})" for s in e["sources"])
        lines.append(f"- {label} [{flag}] — {srcs}")
        for s in e["sources"]:
            lines.append(f"    · {s['chat_name']}: {s['quote']}")
    if len(entities) > top_n:
        lines.append(f"(另有 {len(entities) - top_n} 個弱共振實體未列)")
    return "\n".join(lines) if lines else "(無)"


def _render_summaries_block(rows, head_chars=600):
    parts = []
    for row in rows:
        kind = _source_kind(row["profile"])
        head = (row["summary"] or "")[:head_chars]
        parts.append(f"【{row['chat_name']}】({kind})\n{head}")
    return "\n\n---\n\n".join(parts)


def _save_digest(date_str, slot, text, source_count):
    with get_db_ctx() as conn:
        conn.execute(
            """
            INSERT INTO daily_summaries
            (date, chat_id, chat_name, hours, message_count, summary, summary_slot, source)
            VALUES (?, ?, ?, NULL, ?, ?, ?, 'auto')
            ON CONFLICT(date, chat_id, summary_slot) DO UPDATE SET
                summary = excluded.summary,
                message_count = excluded.message_count,
                created_at = datetime('now', 'localtime')
            """,
            (date_str, RESONANCE_CHAT_ID, RESONANCE_CHAT_NAME,
             source_count, text, slot or ""),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id FROM daily_summaries WHERE date = ? AND chat_id = ? AND summary_slot = ?",
            (date_str, RESONANCE_CHAT_ID, slot or ""),
        ).fetchone()
    return row["id"] if row else None


def run_slot_digest(date_str, slot=""):
    """Build + save the resonance digest for one (date, slot). Returns the
    saved summary id, or None when there was nothing worth synthesizing."""
    rows = _collect_slot_rows(date_str, slot)
    if len(rows) < 2:
        logger.info("resonance: %s slot=%s has %d summaries — skip", date_str, slot, len(rows))
        return None

    entities = _profile_flags(find_resonance(rows))
    alerts = _collect_alerts(rows)
    if not entities and not alerts:
        logger.info("resonance: %s slot=%s no cross-chat overlap — skip", date_str, slot)
        return None
    if not ai_available():
        logger.info("resonance: AI backend unavailable — skip")
        return None

    prompt = PROMPT_RESONANCE.format(
        date_str=date_str,
        slot=slot or "(interval)",
        resonance_block=_render_resonance_block(entities),
        alerts_block="\n\n".join(alerts) if alerts else "(無)",
        summaries_block=_render_summaries_block(rows),
    )
    # One retry: the CLI backend occasionally hangs to its 300s timeout
    # (observed on the 24:00 slot) and a digest is too cheap to lose to one
    # bad subprocess.
    text = ""
    for attempt in (1, 2):
        try:
            text, _usage = ai_call(prompt, SYS_RESONANCE, RESONANCE_MODEL,
                                   max_tokens=RESONANCE_MAX_TOKENS)
            text = (text or "").strip()
            if text:
                break
            logger.warning("resonance: empty digest response (attempt %d, %s slot=%s)",
                           attempt, date_str, slot)
        except Exception as e:
            logger.warning("resonance: digest call attempt %d failed (%s slot=%s): %r",
                           attempt, date_str, slot, e)
    if not text:
        logger.error("resonance: gave up after 2 attempts (%s slot=%s)", date_str, slot)
        return None

    summary_id = _save_digest(date_str, slot, text, len(rows))
    logger.info("resonance: digest saved (%s slot=%s, id=%s, %d entities, %d alerts)",
                date_str, slot, summary_id, len(entities), len(alerts))

    # Best-effort: make the digest findable by memory-ask vector search.
    try:
        from embeddings import get_voyage_client, store_embedding
        if summary_id and get_voyage_client():
            store_embedding("summary", summary_id, text)
    except Exception:
        logger.exception("resonance: embedding store failed (id=%s)", summary_id)
    return summary_id
