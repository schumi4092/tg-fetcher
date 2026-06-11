"""Claude summarization pipeline, sentiment, memory Q&A, post-summarize fanout."""

import atexit
import hashlib
import json
import os
import re
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone

from config import (
    AUTO_SUMMARIZE_HEARTBEAT_SECS,
    AUTO_SUMMARIZE_FALLBACK_CHARS,
    AUTO_SUMMARIZE_GROUP_MAX_ENTITY_SAMPLES,
    AUTO_SUMMARIZE_COMPRESS_MIN_RATIO,
    AUTO_SUMMARIZE_COMPRESS_MODEL,
    AUTO_SUMMARIZE_COMPRESS_WORKERS,
    AUTO_SUMMARIZE_GROUP_CHAT_HARD_CAP,
    AUTO_SUMMARIZE_GROUP_MAX_HIGH_SIGNAL_LINES,
    AUTO_SUMMARIZE_GROUP_MAX_TIMELINE_SAMPLES,
    AUTO_SUMMARIZE_GROUP_ROLLUP_TARGET_CHARS,
    AUTO_SUMMARIZE_GROUP_ROLLUP_TRIGGER_CHARS,
    AUTO_SUMMARIZE_IDLE_TIMEOUT_SECS,
    AUTO_SUMMARIZE_INTERVAL_HOURS,
    AUTO_SUMMARIZE_PER_SENDER_CHUNK_CHARS,
    AUTO_SUMMARIZE_PER_SENDER_MAX_OUTPUT_CHARS,
    AUTO_SUMMARIZE_PER_SENDER_TRIGGER_CHARS,
    AUTO_SUMMARIZE_POSTHOOK_MODEL,
    AUTO_SUMMARIZE_WALLET_FALLBACK_CHARS,
    AUTO_SUMMARIZE_WALLET_HARD_CAP,
    AUTO_SUMMARIZE_WALLET_HOLDINGS_CHAR_BUDGET,
    AUTO_SUMMARIZE_WALLET_AUTO_MAX_TOKENS,
    AUTO_SUMMARIZE_WALLET_IDLE_TIMEOUT_SECS,
    AUTO_SUMMARIZE_WALLET_LLM_PROMPT_CAP,
    AUTO_SUMMARIZE_WALLET_MAX_HOLDING_WALLETS,
    AUTO_SUMMARIZE_WALLET_MAX_TOKEN_ITEMS,
    AUTO_SUMMARIZE_WALLET_MAX_TOKENS_PER_HOLDING_WALLET,
    AUTO_SUMMARIZE_WALLET_MAX_TRANSFER_ALERTS,
    AUTO_SUMMARIZE_WALLET_MAX_UNPARSED_ITEMS,
    AUTO_SUMMARIZE_WALLET_MAX_WALLETS_PER_TOKEN,
    AUTO_SUMMARIZE_WALLET_TRANSFER_ALERT_USD,
    CHUNK_CHARS,
    DIRECT_LIMIT,
    MODEL_OPUS,
    MODEL_SHORT_NAMES,
    MODEL_SONNET,
    logger,
)
import group_aggregator
import wallet_aggregator
import holdings
import profile_feeder
from db import TAIPEI_TZ, build_fts_query, clean_text, encode_raw_messages, get_db_ctx, save_messages_for_summary, to_taipei_str
from embeddings import get_voyage_client, search_by_embedding, store_embedding
from ai_backend import ai_available, ai_call, ai_stream, backend_name, with_watchdog


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

# Prompt/system strings live in prompts.py; re-exported here so callers
# can keep using ai.SYS_* / ai.PROMPT_*.
from prompts import *  # noqa: F401,F403


# ---------------------------------------------------------------------------
# Profile: broadcast — 多源聚合頻道(KOL 關注動態 + 推文 + 項目方帳號更新)
# ---------------------------------------------------------------------------


# ---------- Stage-2: markdown → structured JSON ----------


# ---------------------------------------------------------------------------
# Profile: wallet_log — 鏈上錢包事件流(smart money / whale alert / Cielo)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Priority wallet feed — same skeleton as wallet_log but with relaxed signal
# thresholds. Used for curated Tier-1 wallet channels where every wallet has
# been pre-vetted by the user; multi-wallet consensus rules from the base
# prompt would otherwise produce sparse summaries on small samples.
#
# Implemented as override preambles prepended to the base prompts so future
# improvements to the wallet flow propagate to both versions automatically.
# ---------------------------------------------------------------------------

_PRIORITY_SYS_OVERRIDE = """━━━━━━━━━━━━━━━━━━━━
【優先 Feed 模式 — 寬鬆訊號門檻】
━━━━━━━━━━━━━━━━━━━━
本 feed 由使用者預先篩選的高權重錢包提供,每個 wallet 都已驗證為決策相關。
與一般 wallet_log feed 不同的是:

1. 不需要「多錢包共識」— 任一錢包進場 / 出場某顆幣即為主訊號
2. 不要寫「樣本不足」/「資料不足以判定」— Tier-1 feed 本來就是小樣本,空白不是缺陷而是該錢包這時段沒動
3. 所有活躍 wallet 與 token 都要點名,寧可詳列也不要漏報
4. 大額異動 / 異常訊號的金額門檻從 $50K 降為 $1K
5. 「多個獨立錢包同向」的條件全部放寬為「任一錢包」即可
6. 「幣級摘要只應聚焦淨流明顯、參與錢包較多的標的」— 改為:本時段只要有 BUY 或 SELL 都列出
7. 結構標籤「集中」對 Tier-1 feed 是常態而非異常,不要因為單一 wallet 主導就標記為負面訊號

以下原始規則仍適用,但凡涉及「>=2 wallets」「多個獨立錢包」「樣本不足」的條件,
皆以本節為準。

━━━━━━━━━━━━━━━━━━━━

"""

SYS_WALLET_PRIORITY = _PRIORITY_SYS_OVERRIDE + SYS_WALLET


_PRIORITY_TEMPLATE_OVERRIDE = """【優先 Feed 模式輸出指示 — 覆寫下方標準輸出規則】

本訊息來自高純度 Tier-1 wallet feed。請以下列方式調整輸出:

- 「💎 資金流向排行」:列出本時段任一 wallet 進出的所有 token,不限 5-10 顆
- 「📦 持倉觀察」/「🚀 3x 候選幣」/「🐋 大額異動」/「⚠️ 異常訊號」:全面放寬,任一 wallet 觸發即列
- 「🐋 大額異動」門檻從「異常 / >$50K」降為「>= $1K USD 的 BUY / SELL」,最多 15 筆
- 「🏆 已實現盈利排行」:列出所有有 realized pnl 的 wallets,最多 10 名
- 不要寫「資料不足以判定」、「本時段未檢出」、「樣本不足」 — 小樣本是這個 feed 的常態
- 「多個獨立錢包」/「多個 smart wallets」的條件全部放寬為「任一錢包」即可

"""

PROMPT_WALLET_TEMPLATE_PRIORITY = _PRIORITY_TEMPLATE_OVERRIDE + PROMPT_WALLET_TEMPLATE


# ---------------------------------------------------------------------------
# Profile registry — maps category.prompt_profile → (SYS, TEMPLATE, extras)
# ---------------------------------------------------------------------------

PROFILES = {
    "group_chat": {
        "label": "群聊總結",
        "system": SYS_SUMMARIZE,
        "template": PROMPT_ANALYZE_TEMPLATE,
        "needs_history": False,
        "has_json_block": False,
        "max_tokens": 8192,
        # Which post-summarize hooks to run: "events" extracts JSON events,
        # "sentiment" runs the SYS_SENTIMENT scorer, "embedding" stores to
        # the Voyage vector store. Only group_chat gets the group-specific
        # extractors — broadcast / wallet_log skip them (their prompts emit
        # more useful structured data or don't fit the group-chat schema).
        "post_hooks": ("events", "sentiment", "embedding"),
        # System prompt used for chunk compression when total_chars > DIRECT_LIMIT.
        "compress_system": SYS_COMPRESS,
    },
    "broadcast": {
        "label": "關注與推文",
        "system": SYS_BROADCAST,
        "template": PROMPT_BROADCAST_MARKDOWN,
        "needs_history": True,
        # Markdown-only Stage 1 → no inline ===JSON=== marker. JSON extraction
        # is now a dedicated Stage 2 call (see `json_extract` below) so the
        # main stream finishes faster and the JSON tail can no longer truncate
        # the markdown if the model hits the token cap.
        "has_json_block": False,
        # Output is capped because this profile optimizes for quick dispatches:
        # the prompt itself limits section sizes, and dense days should fold
        # lower-priority items instead of expanding into a long report.
        "max_tokens": 9000,
        "post_hooks": ("embedding",),
        # KOL activity signals are similar to group chat (CAs, FDV, quotes)
        # so SYS_COMPRESS works for broadcast too.
        "compress_system": SYS_COMPRESS,
        # Broadcast feeds can grow quickly; compress once they exceed a single
        # chunk instead of sending a 600k-char raw prompt to the final pass.
        "direct_limit": CHUNK_CHARS,
        # Stage 2: feed the markdown report back to extract structured JSON.
        # Input is the (small) markdown report instead of full history+messages,
        # so this call is short on both ends — typically 5–15s.
        "json_extract": {
            "system": SYS_BROADCAST_JSON,
            "template": PROMPT_BROADCAST_JSON_EXTRACT,
            "max_tokens": 2500,
        },
        # Mark the static prefix (system + template head + history + output spec)
        # for prompt caching. The volatile `{msg_text}` block sits at the end of
        # the rendered prompt, so server.py can split prompt = prefix + msg_text
        # and pass the prefix as a cache breakpoint. Same chat re-runs within
        # 5min hit the cache → TTFT drops 5–10×.
        "cache_static_prefix": True,
    },
    "wallet_log": {
        "label": "錢包紀錄",
        "system": SYS_WALLET,
        "template": PROMPT_WALLET_TEMPLATE,
        "needs_history": False,
        "has_json_block": False,
        "max_tokens": 8192,
        "post_hooks": ("embedding",),
        # Wallet-specific compressor — preserves sold_pct / realized_pnl /
        # holdings_after_sell that the group-chat compressor would drop.
        "compress_system": SYS_COMPRESS_WALLET,
        # Marks this profile as wallet-flow shaped — drives the wallet-specific
        # branches in summarize_chat_auto (deterministic aggregator, hard cap,
        # fallback). Forks like wallet_log_priority share this flag so they
        # all flow through the same wallet pipeline without duplicate name checks.
        "is_wallet": True,
    },
    "wallet_log_priority": {
        # Curated Tier-1 wallet feed: same pipeline as wallet_log but with a
        # relaxed-threshold preamble that tells the LLM single-wallet activity
        # IS the signal (not noise to be filtered). Use this for channels you
        # populate yourself with smart-money wallets, where multi-wallet
        # consensus would produce sparse / empty summaries.
        "label": "高純度錢包紀錄",
        "system": SYS_WALLET_PRIORITY,
        "template": PROMPT_WALLET_TEMPLATE_PRIORITY,
        "needs_history": False,
        "has_json_block": False,
        "max_tokens": 8192,
        "post_hooks": ("embedding",),
        "compress_system": SYS_COMPRESS_WALLET,
        "is_wallet": True,
    },
}

DEFAULT_PROFILE = "group_chat"
VALID_PROFILES = tuple(PROFILES.keys())
JSON_SPLIT_MARK = "===JSON==="


# ---------------------------------------------------------------------------
# Coin profile drafter — used by /api/coin_profiles/<id>/draft
# ---------------------------------------------------------------------------


_COIN_DRAFT_SECTION_RE = re.compile(
    r"===\s*([A-Z_]+)\s*===\s*\n(.*?)(?=\n===\s*[A-Z_]+\s*===|\Z)",
    re.S,
)


# ---------------------------------------------------------------------------
# Watchtower entity quick brief — short 30-second readable summary used by
# /api/watchtower/entity_brief. Lighter than coin profile draft (no DB write,
# no 6-section structure) — just a 3-paragraph "should I care about this?"
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Coin profile field extractor — used by /api/coin_profiles/<id>/fill.
# User pastes ANY raw notes (tweets, group chat, their own observations,
# trade screenshots) and Sonnet maps relevant content into typed profile
# fields. Output is strict JSON for reliable parsing.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Coin profile bootstrap from a single review/post-mortem paste
# (used by /api/coin_profiles/from_notes — creates a brand-new profile rather
# than filling an existing one). Same field schema as PROFILE_FILL, but
# `symbol` is REQUIRED in the output because we INSERT immediately afterwards.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Distill trading rules from a single coin profile
# (used by /api/coin_profiles/<id>/distill_rules — the user clicks 「✦ 提煉成法則」
# on a profile detail page; AI reads the profile's lesson + raw notes + narrative
# + archetype and proposes 1-3 cross-coin reusable rules. Output is a candidate
# list; user picks/edits before any DB write.)
# ---------------------------------------------------------------------------


def build_trading_rules_block(max_rules=30, max_chars=2200):
    """Render an active-trading-rules block for digest / summarize prompts.

    Returns "" when no active rules exist — caller can drop this directly
    into the prompt without a guard.
    """
    sql = (
        "SELECT id, rule_text, reason, scope FROM trading_rules "
        "WHERE status = 'active' "
        "ORDER BY pinned DESC, hit_count DESC, id ASC LIMIT ?"
    )
    with get_db_ctx() as conn:
        rows = [dict(r) for r in conn.execute(sql, (max_rules,)).fetchall()]
    if not rows:
        return ""

    out = [
        "--- ⚖ 你既訂的交易法則(編號 # 開頭)---",
        "用途:檢查本時段訊號是否符合或違反任一條既訂法則。",
        "命中時請在對應幣段落結尾加一行 `✓ 法則 #N` 或 "
        "`⚠️ 違反 #N — <一句話原因>`。沒命中就不要硬寫,寧缺勿濫。",
        "",
    ]
    for d in rows:
        rid = d.get("id")
        scope = (d.get("scope") or "general").strip()
        rule = (d.get("rule_text") or "").strip()
        reason = (d.get("reason") or "").strip()
        line = f"#{rid} [{scope}] {rule}"
        if reason:
            line += f" — {reason}"
        out.append(line)

    block = "\n".join(out) + "\n\n"
    if len(block) > max_chars:
        block = block[:max_chars] + "…(已截斷)\n\n"
    return block


_RULE_HIT_RE = re.compile(r"(?:法則|rule)\s*#(\d+)", re.IGNORECASE)


def update_rule_hits(text):
    """Scan a digest/summarize output for `法則 #N` / `rule #N` references and
    bump hit_count + last_hit_at on each cited rule. Idempotent per call —
    one bump per unique rule id per call. Silent on errors (telemetry only)."""
    if not text:
        return []
    try:
        ids = sorted({int(m) for m in _RULE_HIT_RE.findall(text)})
    except ValueError:
        return []
    if not ids:
        return []
    try:
        with get_db_ctx() as conn:
            placeholders = ",".join("?" * len(ids))
            existing = {
                row[0] for row in conn.execute(
                    f"SELECT id FROM trading_rules WHERE id IN ({placeholders})",
                    ids,
                ).fetchall()
            }
            applied = [rid for rid in ids if rid in existing]
            if applied:
                conn.executemany(
                    "UPDATE trading_rules SET hit_count = hit_count + 1, "
                    "last_hit_at = datetime('now', 'localtime') WHERE id = ?",
                    [(rid,) for rid in applied],
                )
                conn.commit()
        return applied
    except Exception as e:
        logger.warning("update_rule_hits failed: %s", e)
        return []


def parse_coin_draft(text):
    """Parse the AI's `===SECTION===` blocks back into a {section: body} dict.

    Returns dict with keys NARRATIVE / TIMELINE / KOL_CONSENSUS / SMART_MONEY /
    TOP_SIGNAL / ARCHETYPE — values stripped, missing sections absent. Caller
    decides which fields to update on the profile (preserve existing if section
    is empty / missing).
    """
    out = {}
    if not text:
        return out
    for m in _COIN_DRAFT_SECTION_RE.finditer(text):
        name = m.group(1).strip()
        body = m.group(2).strip()
        if body and body != "資料不足":
            out[name] = body
    return out


def get_profile(name):
    """Return the profile config dict; falls back to group_chat for unknown values."""
    return PROFILES.get(name) or PROFILES[DEFAULT_PROFILE]


# ---------------------------------------------------------------------------
# Coin profile cross-reference for summarize prompts
# ---------------------------------------------------------------------------

# Same shapes as server.py's _RE_*; duplicated here to avoid an import cycle.
_SUM_RE_TICKER = re.compile(r"\$([A-Za-z][A-Za-z0-9_]{1,9})\b")
_SUM_RE_CA_EVM = re.compile(r"\b0x[a-fA-F0-9]{40}\b")
_SUM_RE_CA_SOL = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")


def build_coin_profile_context(messages, max_profiles=10, max_chars=2500):
    """Render a "you already have these coin profiles" block to inject into
    the summarize prompt.

    Scans messages for $TICKER / CA mentions, looks them up in coin_profiles,
    and writes a compact dossier so the AI can cross-reference current group
    chatter against the user's past verdicts / lessons / archetypes — that's
    how a coin's mention becomes "this looks like the BONK pump-without-relay
    archetype you wrote up" instead of just another ticker in the recap.

    Always appends the active trading-rules block (so even when no coin
    profiles match the current messages, the AI still sees the rules and
    can flag ✓/⚠️ on coins it discusses). Caller drops this directly into
    {coin_profile_context} without needing a guard.
    """
    rules_block = build_trading_rules_block()

    if not messages:
        return rules_block

    text_blob = "\n".join(
        (m.get("text") or "") for m in messages if isinstance(m, dict)
    )
    if not text_blob.strip():
        return rules_block

    symbols = {m.group(1).upper() for m in _SUM_RE_TICKER.finditer(text_blob)}
    cas = set(_SUM_RE_CA_EVM.findall(text_blob))
    for s in _SUM_RE_CA_SOL.findall(text_blob):
        # Same heuristic as server.py — pure-digit / pure-case strings of
        # this length are usually noise, not actual base58 CAs.
        if s.isdigit() or s.isupper() or s.islower():
            continue
        cas.add(s)

    if not (symbols or cas):
        return rules_block

    clauses, params = [], []
    if symbols:
        clauses.append("UPPER(symbol) IN (" + ",".join("?" * len(symbols)) + ")")
        params.extend(symbols)
    if cas:
        clauses.append("ca IN (" + ",".join("?" * len(cas)) + ")")
        params.extend(cas)
    sql = (
        "SELECT symbol, chain, status, narrative, archetype, "
        "my_verdict, my_lesson, top_signal "
        "FROM coin_profiles WHERE " + " OR ".join(clauses) +
        " ORDER BY pinned DESC, last_updated DESC LIMIT ?"
    )
    params.append(max_profiles)

    with get_db_ctx() as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    if not rows:
        return rules_block

    out = [
        "--- 🗂 你既有的 coin profile 對照(此時段訊息中提到的幣)---",
        "用途:檢查訊息中的幣是否符合你過去歸納的原型 / 教訓 / verdict。"
        "命中時請在「💎 倍數幣深度拆解」相關段落加一行「⚠️ 對照你的 $X 復盤:<一句話差異>」。",
        "",
    ]
    for d in rows:
        sym = d.get("symbol") or "?"
        head_bits = [f"${sym}"]
        if d.get("chain"):
            head_bits.append(d["chain"])
        head_bits.append(d.get("status") or "tracking")
        out.append(f"• {' · '.join(head_bits)}")
        for label, key in (
            ("敘事",     "narrative"),
            ("原型",     "archetype"),
            ("verdict",  "my_verdict"),
            ("教訓",     "my_lesson"),
            ("見頂訊號", "top_signal"),
        ):
            val = (d.get(key) or "").strip()
            if not val:
                continue
            if len(val) > 200:
                val = val[:200] + "…"
            out.append(f"    {label}: {val}")

    block = "\n".join(out) + "\n\n"
    if len(block) > max_chars:
        block = block[:max_chars] + "…(已截斷)\n\n"
    # Append the active trading rules block so the same {coin_profile_context}
    # placeholder carries both signals — per-coin lessons + cross-coin rules.
    return block + rules_block


def build_history_context(chat_id, days=7, max_chars_per_row=500, max_rows=30):
    """Build the {history_context} block for profiles that need it.

    Pulls recent daily_summaries for this chat, truncated, newest first.
    Current-day rows are excluded so re-running a brief does not feed the
    previous version of the same report back into the prompt.
    Returns a human-readable string (not a DB object).
    """
    if not chat_id:
        return "(無歷史資料)"
    with get_db_ctx() as conn:
        rows = conn.execute(
            """
            SELECT date, chat_name, substr(summary, 1, ?) AS snippet
            FROM daily_summaries
            WHERE chat_id = ?
              AND date >= date('now', 'localtime', ?)
              AND date < date('now', 'localtime')
            ORDER BY date DESC
            LIMIT ?
            """,
            (max_chars_per_row, str(chat_id), f"-{days} days", max_rows),
        ).fetchall()
    if not rows:
        return "(無歷史資料,今日為首日)"
    return "\n\n".join(
        f"[{r['date']}] [{r['chat_name']}]\n{r['snippet']}" for r in rows
    )


_CHECKLIST_HEADING_RE = re.compile(r"^##\s*0\.\s*今日待查", re.MULTILINE)


def _extract_checklist_section(summary_text, max_chars=1200):
    """Pure helper: pull the `## 0. 今日待查` section out of a broadcast
    summary (up to the next `## ` heading). None if absent."""
    if not summary_text:
        return None
    m = _CHECKLIST_HEADING_RE.search(summary_text)
    if not m:
        return None
    tail = summary_text[m.start():]
    nxt = re.search(r"\n##\s", tail)
    section = tail[:nxt.start()] if nxt else tail
    return section.strip()[:max_chars]


def build_prev_checklist(chat_id, max_chars=1200):
    """Extract the previous window's 待查 Checklist for carry-over.

    history_context can't serve this: it truncates each row to 500 chars
    (often cutting the checklist) and excludes same-day rows, so the 08:00
    slot's action items were invisible to the 20:00 run and simply evaporated.
    This pulls the checklist section verbatim from the latest saved summary,
    same-day included.
    """
    if not chat_id:
        return "(無上一窗口 Checklist)"
    with get_db_ctx() as conn:
        row = conn.execute(
            """
            SELECT date, summary_slot, summary
            FROM daily_summaries
            WHERE chat_id = ? AND source = 'auto'
            ORDER BY date DESC, summary_slot DESC
            LIMIT 1
            """,
            (str(chat_id),),
        ).fetchone()
    if not row:
        return "(無上一窗口 Checklist)"
    section = _extract_checklist_section(row["summary"], max_chars=max_chars)
    if not section:
        return "(無上一窗口 Checklist)"
    slot = f" {row['summary_slot']}" if row["summary_slot"] else ""
    return f"[{row['date']}{slot}]\n{section}"


def split_profile_output(raw_text):
    """Split `===JSON===` marker out of a profile-formatted summary.

    Returns (markdown_part, json_text_or_None). If the marker is missing,
    returns (raw_text, None). Does NOT json.loads — caller decides whether
    to validate.
    """
    if not raw_text:
        return raw_text, None
    idx = raw_text.find(JSON_SPLIT_MARK)
    if idx < 0:
        return raw_text, None
    markdown = raw_text[:idx].rstrip()
    json_text = raw_text[idx + len(JSON_SPLIT_MARK):].strip()
    return markdown, (json_text or None)


_cost_lock = threading.Lock()
total_cost_session = 0.0


def get_claude_client():
    """Back-compat shim — returns a truthy value when AI is available."""
    return ai_available()


def _log_cost(label, usage, model):
    """Log token usage & estimated $cost; no-op when backend doesn't return usage (CLI)."""
    if usage is None:
        model_short = MODEL_SHORT_NAMES.get(model, "Unknown")
        logger.info("📊 %s (%s, CLI): 使用訂閱額度", label, model_short)
        return
    global total_cost_session
    rates = {
        MODEL_OPUS:   (15, 75),
        MODEL_SONNET: (3, 15),
    }
    r_in, r_out = rates.get(model, (3, 15))
    cost_in = usage.input_tokens * r_in / 1_000_000
    cost_out = usage.output_tokens * r_out / 1_000_000
    cost = cost_in + cost_out
    with _cost_lock:
        total_cost_session += cost
        session_total = total_cost_session
    model_short = MODEL_SHORT_NAMES.get(model, "Unknown")
    logger.info(
        "📊 %s (%s): in=%d out=%d 💰$%.4f (累計$%.4f)",
        label, model_short, usage.input_tokens, usage.output_tokens, cost, session_total,
    )


# ---------------------------------------------------------------------------
# Trust map (cached)
# ---------------------------------------------------------------------------

_trust_map_cache = {"ts": 0.0, "map": {}}
_trust_map_lock = threading.Lock()
TRUST_MAP_TTL = 30.0


def load_trust_map():
    now = _time.monotonic()
    with _trust_map_lock:
        if now - _trust_map_cache["ts"] < TRUST_MAP_TTL:
            return _trust_map_cache["map"]
    with get_db_ctx() as conn:
        rows = conn.execute("SELECT sender_id, trust_level FROM trusted_senders").fetchall()
    m = {row["sender_id"]: row["trust_level"] for row in rows}
    with _trust_map_lock:
        _trust_map_cache["ts"] = now
        _trust_map_cache["map"] = m
    return m


def invalidate_trust_map():
    with _trust_map_lock:
        _trust_map_cache["ts"] = 0.0
        _trust_map_cache["map"] = {}


# ---------------------------------------------------------------------------
# Message preparation
# ---------------------------------------------------------------------------

def _prepare_lines(messages, trust_map=None):
    lines = []
    for m in messages:
        dt = to_taipei_str(m["date"], fmt="%H:%M")
        media = f" [{m['media']}]" if m.get("media") else ""
        text = m.get("text", "")
        sender = m["from"]
        prefix = ""
        if trust_map and m.get("sender_id"):
            level = trust_map.get(m["sender_id"])
            if level == "trusted":
                prefix = "⭐ "
            elif level == "noise":
                prefix = "🔇 "
        if text or media:
            lines.append(f"[{dt}] {prefix}{sender}: {text}{media}")
    return lines


def _split_chunks(lines, max_chars=CHUNK_CHARS):
    chunks = []
    current = []
    current_len = 0
    for line in lines:
        if current_len + len(line) + 1 > max_chars and current:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


def _compress_chunk(chunk_text, chunk_idx, total_chunks, chat_name, compress_system):
    prompt = f"壓縮以下「{chat_name}」的訊息（第 {chunk_idx}/{total_chunks} 批），保留所有重要資訊：\n\n{chunk_text}"
    # 4096 matches the 2x larger CHUNK_CHARS; wallet_log compressor preserves
    # every event's structured fields so output tracks input size closely.
    primary_model = AUTO_SUMMARIZE_COMPRESS_MODEL
    text, usage = ai_call(prompt, compress_system, primary_model, max_tokens=4096)
    _log_cost(f"壓縮 {chunk_idx}/{total_chunks}", usage, primary_model)

    # Short-output safety net: if the primary model returned suspiciously little
    # (refusal, early-stop, length-limit cutoff), retry once on Sonnet so we do
    # not silently drop alpha. Only kicks in when compression model isn't already
    # Sonnet, and only if input was non-trivial (skip tiny chunks where ratio is
    # meaningless).
    if (
        primary_model != MODEL_SONNET
        and AUTO_SUMMARIZE_COMPRESS_MIN_RATIO > 0
        and len(chunk_text) >= 4000
        and len((text or "").strip()) < int(len(chunk_text) * AUTO_SUMMARIZE_COMPRESS_MIN_RATIO)
    ):
        logger.warning(
            "壓縮 %d/%d 輸出過短 (%d/%d 字, ratio=%.3f < %.3f) — fallback Sonnet 重試",
            chunk_idx, total_chunks, len((text or "").strip()), len(chunk_text),
            len((text or "").strip()) / max(1, len(chunk_text)),
            AUTO_SUMMARIZE_COMPRESS_MIN_RATIO,
        )
        text, usage = ai_call(prompt, compress_system, MODEL_SONNET, max_tokens=4096)
        _log_cost(f"壓縮 {chunk_idx}/{total_chunks} (Sonnet fallback)", usage, MODEL_SONNET)
    return text


def _compress_chunks_parallel(chunks, chat_name, max_workers=None, compress_system=None):
    """Generator. Yields {'done','total','results'} dicts — 'results' is None
    while work is in progress, and set on the final yield. Default worker count
    comes from AUTO_SUMMARIZE_COMPRESS_WORKERS (3) — subscription Max-5x easily
    runs 3 concurrent Haiku/Sonnet CLI calls; dial down if rate-limited."""
    compress_system = compress_system or SYS_COMPRESS
    total = len(chunks)
    if max_workers is None:
        max_workers = AUTO_SUMMARIZE_COMPRESS_WORKERS
    # Cap at total chunks (no point spinning idle workers).
    max_workers = max(1, min(max_workers, total))
    results = [None] * total
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(_compress_chunk, chunk, i + 1, total, chat_name, compress_system): i
            for i, chunk in enumerate(chunks)
        }
        for future in as_completed(futures):
            idx = futures[future]
            try:
                results[idx] = f"【第 {idx + 1} 批摘要】\n{future.result()}"
            except Exception as e:
                logger.warning("第 %d 批壓縮失敗: %s", idx + 1, e)
                results[idx] = f"【第 {idx + 1} 批】（壓縮失敗）"
            done += 1
            yield {"done": done, "total": total, "results": None}
    yield {"done": total, "total": total, "results": results}


# Cross-group / cross-retry cache for per-sender structured extracts. A whale
# (e.g. Rick) cross-posts the same 100k+ chars into several groups in one slot;
# without this each group re-runs the full 8-16 chunk Haiku extraction on
# identical text. Keyed by (model, sha256(sender_text)) so identical content
# reuses the result regardless of which group surfaced it. Bounded FIFO to cap
# memory; thread-safe because the D prewarm thread populates it concurrently.
_PER_SENDER_CACHE_MAX = int(os.getenv("AUTO_SUMMARIZE_PER_SENDER_CACHE_SIZE", "256"))
_per_sender_cache = {}
_per_sender_cache_lock = threading.Lock()


def _per_sender_cache_key(sender_text):
    digest = hashlib.sha256(sender_text.encode("utf-8", "replace")).hexdigest()
    return f"{AUTO_SUMMARIZE_COMPRESS_MODEL}\x00{digest}"


def _per_sender_extract_one(sender_label, sender_text, chat_name):
    """Run Haiku structured extraction on one whale's concatenated messages.
    Returns the structured text (possibly empty on failure).

    Results are cached by content hash so the same text (cross-posted to
    multiple groups, or re-run on retry) is extracted only once."""
    if not sender_text:
        return ""
    cache_key = _per_sender_cache_key(sender_text)
    with _per_sender_cache_lock:
        cached = _per_sender_cache.get(cache_key)
    if cached is not None:
        logger.info(
            "auto-summarize: per-sender 抽取 [%s] 命中快取(%d 字),略過 Haiku 重抽",
            sender_label, len(sender_text),
        )
        return cached

    result = _per_sender_extract_compute(sender_label, sender_text, chat_name)

    # Only cache non-empty results — an empty extract means failure, and we
    # want the next attempt to retry rather than serve the failure forever.
    if result:
        with _per_sender_cache_lock:
            if cache_key not in _per_sender_cache:
                if len(_per_sender_cache) >= _PER_SENDER_CACHE_MAX:
                    # FIFO eviction: drop the oldest inserted key.
                    _per_sender_cache.pop(next(iter(_per_sender_cache)), None)
                _per_sender_cache[cache_key] = result
    return result


def _per_sender_extract_compute(sender_label, sender_text, chat_name):
    """Uncached structured extraction — chunk + parallel Haiku."""
    chunk_chars = max(4000, AUTO_SUMMARIZE_PER_SENDER_CHUNK_CHARS)
    chunks = []
    for start in range(0, len(sender_text), chunk_chars):
        chunks.append(sender_text[start:start + chunk_chars])
    extracts = [None] * len(chunks)
    total = len(chunks)

    def _do_one(i, body):
        prompt = (
            f"以下是「{chat_name}」群組中 [{sender_label}] 一個人的訊息"
            f"(第 {i + 1}/{total} 批),依規則抽成結構化清單:\n\n{body}"
        )
        try:
            text, usage = ai_call(
                prompt, SYS_PER_SENDER_EXTRACT,
                AUTO_SUMMARIZE_COMPRESS_MODEL, max_tokens=4096,
            )
            _log_cost(
                f"per-sender 抽取 {sender_label} {i + 1}/{total}",
                usage, AUTO_SUMMARIZE_COMPRESS_MODEL,
            )
            return (text or "").strip()
        except Exception as e:
            logger.warning(
                "per-sender 抽取失敗 sender=%s chunk=%d/%d: %s",
                sender_label, i + 1, total, e,
            )
            return ""

    if total == 1:
        extracts[0] = _do_one(0, chunks[0])
    else:
        max_workers = max(1, min(AUTO_SUMMARIZE_COMPRESS_WORKERS, total))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_do_one, i, body): i for i, body in enumerate(chunks)}
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    extracts[idx] = future.result()
                except Exception as e:
                    logger.warning("per-sender future 失敗 idx=%d: %s", idx, e)
                    extracts[idx] = ""

    joined = "\n\n".join(part for part in extracts if part).strip()
    cap = max(2000, AUTO_SUMMARIZE_PER_SENDER_MAX_OUTPUT_CHARS)
    if len(joined) > cap:
        joined = joined[:cap].rstrip() + f"\n\n…(per-sender 抽取截斷至 {cap:,} 字)"
    return joined


def per_sender_pre_summarize(messages, chat_name):
    """For group_chat slots dominated by 1-2 big posters, replace each whale's
    raw messages with a single synthetic message holding a Haiku-extracted
    structured table. Other senders pass through unchanged.

    Returns (new_messages, stats). When no sender crosses the trigger, returns
    the original messages list (same object) and stats={'transformed': 0}.
    """
    trigger = max(0, AUTO_SUMMARIZE_PER_SENDER_TRIGGER_CHARS)
    if trigger == 0 or not messages:
        return messages, {"transformed": 0}

    by_sender_chars = {}
    by_sender_indices = {}
    for idx, m in enumerate(messages):
        sender = m.get("from") or m.get("sender_name") or "unknown"
        by_sender_chars[sender] = by_sender_chars.get(sender, 0) + len(m.get("text") or "")
        by_sender_indices.setdefault(sender, []).append(idx)

    whales = [s for s, n in by_sender_chars.items() if n >= trigger]
    if not whales:
        return messages, {"transformed": 0}

    whales.sort(key=lambda s: by_sender_chars[s], reverse=True)
    logger.info(
        "auto-summarize: %s per-sender pre-extract triggered for %d whale(s): %s",
        chat_name, len(whales),
        ", ".join(f"{s}({by_sender_chars[s]:,}c)" for s in whales),
    )

    replacements = {}
    saved_total = 0
    for sender in whales:
        indices = by_sender_indices[sender]
        anchor = messages[indices[0]]
        sender_lines = []
        for i in indices:
            m = messages[i]
            ts = to_taipei_str(m.get("date"), fmt="%H:%M") or "??:??"
            text = (m.get("text") or "").strip()
            media = f" [{m.get('media')}]" if m.get("media") else ""
            if text or media:
                sender_lines.append(f"[{ts}] {text}{media}")
        sender_text = "\n".join(sender_lines)
        before_len = len(sender_text)
        extract = _per_sender_extract_one(sender, sender_text, chat_name)
        if not extract:
            logger.warning(
                "auto-summarize: %s per-sender 抽取 [%s] 空結果,保留原文",
                chat_name, sender,
            )
            continue
        synthetic = {
            "id": anchor.get("id"),
            "date": anchor.get("date"),
            "from": sender,
            "username": anchor.get("username"),
            "sender_id": anchor.get("sender_id"),
            "topic_id": anchor.get("topic_id"),
            "text": (
                f"[PER_SENDER_STRUCTURED_EXTRACT msgs={len(indices)} "
                f"raw_chars={before_len}]\n{extract}"
            ),
            "media": "",
        }
        replacements[sender] = (set(indices), synthetic)
        saved_total += max(0, before_len - len(extract))
        logger.info(
            "auto-summarize: %s per-sender [%s] %d msgs %d → %d chars",
            chat_name, sender, len(indices), before_len, len(extract),
        )

    if not replacements:
        return messages, {"transformed": 0}

    consumed = set()
    new_messages = []
    for idx, m in enumerate(messages):
        sender = m.get("from") or m.get("sender_name") or "unknown"
        if sender in replacements:
            indices_set, synthetic = replacements[sender]
            if idx in indices_set:
                if sender not in consumed:
                    new_messages.append(synthetic)
                    consumed.add(sender)
                continue
        new_messages.append(m)

    return new_messages, {
        "transformed": len(replacements),
        "saved_chars": saved_total,
    }


def prepare_lines(messages):
    """Trust-annotated lines (used by the streaming endpoint which handles progress itself)."""
    return _prepare_lines(messages, load_trust_map())


def split_chunks(lines):
    return _split_chunks(lines, CHUNK_CHARS)


def compress_chunks_parallel(chunks, chat_name, max_workers=None, compress_system=None):
    """Public wrapper. Generator — yields {'done','total','results'} dicts, with
    'results' set only on the terminal yield. `compress_system` overrides the
    default SYS_COMPRESS — callers pass the profile-specific compressor
    (e.g. SYS_COMPRESS_WALLET). Pass max_workers=None to use the env default
    (AUTO_SUMMARIZE_COMPRESS_WORKERS, default 3)."""
    yield from _compress_chunks_parallel(chunks, chat_name, max_workers, compress_system)


# ---------------------------------------------------------------------------
# Sentiment / diff / extraction
# ---------------------------------------------------------------------------

# Canonical sentiment labels — the queryable dimension of the time series.
# Free-form labels produced 95+ distinct values in 30 days (90% used once,
# 繁簡混雜), which made trend queries impossible. The model's own wording is
# preserved in `phrase` instead.
SENTIMENT_LABELS = (
    "恐慌拋售", "套牢觀望", "死寂", "謹慎觀望", "抄底布局",
    "輪動試探", "新敘事冒頭", "跟單活躍", "追高FOMO", "見頂出貨",
)


def _label_from_score(score):
    """Fallback canonical label when the model strays from the fixed list."""
    if score <= 2:
        return "恐慌拋售"
    if score <= 4:
        return "謹慎觀望"
    if score <= 6:
        return "輪動試探"
    if score <= 8:
        return "跟單活躍"
    return "追高FOMO"


def _normalize_sentiment_json(text):
    """Parse a sentiment JSON object → clamped dict (or None if empty).
    Raises on malformed JSON; callers wrap in try/except."""
    text = (text or "").strip()
    if not text:
        return None
    # 有時模型會在 JSON 前後加字，抓第一個 { ... }
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    result = json.loads(text)
    score = max(1, min(10, float(result.get("score", 5))))
    label = (result.get("label") or "").strip()
    phrase = (result.get("phrase") or "").strip()
    if label not in SENTIMENT_LABELS:
        phrase = phrase or label
        label = _label_from_score(score)
    out = {"score": score, "label": label}
    if phrase:
        out["phrase"] = phrase
    for key in ("chain_flow", "meta_shift", "risk_flag"):
        val = result.get(key)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in ("unknown", "null", "none"):
            out[key] = val.strip()
    return out


def _parse_events_json(text):
    """Parse an events JSON array → list (empty if blank).
    Raises on malformed JSON; callers wrap in try/except."""
    text = (text or "").strip()
    if not text:
        return []
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


def ai_extract_sentiment(summary, chat_name):
    if not ai_available():
        return None
    try:
        text, usage = ai_call(
            f"群組「{chat_name}」的摘要：\n{summary[:3000]}",
            SYS_SENTIMENT, AUTO_SUMMARIZE_POSTHOOK_MODEL, max_tokens=200,
        )
        _log_cost("情緒分析", usage, AUTO_SUMMARIZE_POSTHOOK_MODEL)
        return _normalize_sentiment_json(text)
    except Exception as e:
        logger.warning("情緒分析失敗: %s", e)
        return None


def save_sentiment(summary_id, chat_id, chat_name, sentiment):
    if not sentiment:
        return
    today = date.today().isoformat()
    with get_db_ctx() as conn:
        conn.execute("""
            INSERT INTO sentiment_scores
            (date, chat_id, chat_name, score, label, phrase, chain_flow, meta_shift, risk_flag, summary_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, chat_id) DO UPDATE SET
                chat_name = excluded.chat_name,
                score = excluded.score,
                label = excluded.label,
                phrase = COALESCE(excluded.phrase, sentiment_scores.phrase),
                chain_flow = COALESCE(excluded.chain_flow, sentiment_scores.chain_flow),
                meta_shift = COALESCE(excluded.meta_shift, sentiment_scores.meta_shift),
                risk_flag = COALESCE(excluded.risk_flag, sentiment_scores.risk_flag),
                summary_id = COALESCE(excluded.summary_id, sentiment_scores.summary_id)
        """, (today, str(chat_id), chat_name,
              sentiment["score"], sentiment["label"],
              sentiment.get("phrase"),
              sentiment.get("chain_flow"),
              sentiment.get("meta_shift"),
              sentiment.get("risk_flag"),
              summary_id))
        conn.commit()


def ai_diff_summaries(old_summary, new_summary, chat_name):
    if not ai_available():
        return None, "AI backend 未就緒"
    try:
        prompt = f"""比較「{chat_name}」的兩份摘要，分析變化：

格式：
🆕 新出現的話題（之前沒提到，現在出現的）
❌ 消失的話題（之前有提到，現在沒了的）
🔄 觀點轉變（同一話題但方向或情緒變了）
📊 情緒變化（整體市場情緒的轉變）
⚡ 值得注意（根據變化推測的趨勢或機會）

=== 較早的摘要 ===
{old_summary[:4000]}

=== 較新的摘要 ===
{new_summary[:4000]}"""
        text, usage = ai_call(prompt, SYS_DIFF, MODEL_OPUS, max_tokens=1500)
        _log_cost("摘要差異", usage, MODEL_OPUS)
        return text, None
    except Exception as e:
        return None, str(e)


def ai_extract_events(summary, chat_name):
    if not ai_available():
        return []
    try:
        prompt = f"""群組「{chat_name}」的總結：
{summary}

JSON 格式：[{{"title":"15字內","description":"簡述","importance":"high/normal/low","tags":"標籤"}}]"""
        text, usage = ai_call(prompt, SYS_EXTRACT, AUTO_SUMMARIZE_POSTHOOK_MODEL, max_tokens=300)
        _log_cost("事件提取", usage, AUTO_SUMMARIZE_POSTHOOK_MODEL)
        return _parse_events_json(text)
    except Exception as e:
        logger.warning("事件提取失敗: %s", e)
        return []


def ai_extract_events_and_sentiment(summary, chat_name):
    if not ai_available():
        return [], None, False
    try:
        prompt = f"群組「{chat_name}」的總結：\n{summary[:3000]}"
        text, usage = ai_call(
            prompt, SYS_EVENTS_SENTIMENT,
            AUTO_SUMMARIZE_POSTHOOK_MODEL, max_tokens=500,
        )
        _log_cost("事件+情緒(合併)", usage, AUTO_SUMMARIZE_POSTHOOK_MODEL)
        text = (text or "").strip()
        if not text:
            return [], None, False
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]
        obj = json.loads(text)
        events = obj.get("events") or []
        if not isinstance(events, list):
            events = []
        sentiment = None
        sent_obj = obj.get("sentiment")
        if isinstance(sent_obj, dict):
            try:
                sentiment = _normalize_sentiment_json(json.dumps(sent_obj))
            except Exception:
                sentiment = None
        return events, sentiment, True
    except Exception as e:
        logger.warning("事件+情緒合併抽取失敗,回退分開呼叫: %s", e)
        return [], None, False


def ai_daily_digest(date_str):
    if not ai_available():
        return None, "AI backend 未就緒"

    with get_db_ctx() as conn:
        summaries = conn.execute(
            """
            SELECT chat_name, summary, message_count, summary_slot
            FROM daily_summaries
            WHERE date = ?
            ORDER BY summary_slot, chat_name
            """,
            (date_str,)
        ).fetchall()
        events = conn.execute(
            "SELECT title, description, importance, tags FROM events WHERE date = ?",
            (date_str,)
        ).fetchall()
        notes = conn.execute(
            "SELECT content, tags FROM notes WHERE date = ?",
            (date_str,)
        ).fetchall()

    if not summaries and not events and not notes:
        return None, "該日期沒有任何記錄"

    context = f"日期：{date_str}\n\n"
    rules_block = build_trading_rules_block()
    if rules_block:
        context += rules_block
    if summaries:
        context += "=== 各群組摘要 ===\n"
        for s in summaries:
            slot = f" {s['summary_slot']}" if s["summary_slot"] else ""
            context += f"\n【{s['chat_name']}{slot}】({s['message_count']} 則訊息)\n{s['summary']}\n"
    if events:
        context += "\n=== 標記的重要事件 ===\n"
        for e in events:
            context += f"- [{e['importance'].upper()}] {e['title']}: {e['description']} (標籤: {e['tags']})\n"
    if notes:
        context += "\n=== 筆記與觀察 ===\n"
        for n in notes:
            context += f"- {n['content']}" + (f" (標籤: {n['tags']})" if n['tags'] else "") + "\n"

    try:
        prompt = f"""生成每日情報簡報：

格式：
1. 今日概覽（2-3 句）
2. 關鍵事件排序
3. 市場情緒
4. 明日關注
5. 個人提醒

{context}"""
        text, usage = ai_call(prompt, SYS_DIGEST, MODEL_OPUS, max_tokens=1000)
        _log_cost("每日報告", usage, MODEL_OPUS)
        if text:
            update_rule_hits(text)
        return text, None
    except Exception as e:
        return None, str(e)


# ---------------------------------------------------------------------------
# Save/update helpers (DB write side of the summarize pipeline)
# ---------------------------------------------------------------------------

def save_daily_summary(chat_id, chat_name, hours, messages, summary, summary_date=None,
                       summary_json=None, source="manual", summary_slot=None,
                       period_start=None, period_end=None):
    """Persist a daily summary row.

    `summary_json` is the raw JSON tail (string) emitted by profiles that
    output a structured block after `===JSON===`. Stored as-is for
    debuggability; validation/parsing is the consumer's job.

    `summary_slot` is the UTC+8 slot label (for example "10:00" or "22:00")
    used by auto runs. Manual summaries use the empty slot so a manual rerun
    still replaces the prior manual row for that day/chat.

    `source` is 'manual' (UI button) or 'auto' (background loop). On
    conflict, source is only overwritten when the new write is also
    'manual' — auto cycles never clobber a manual summary, but a manual
    rerun replaces an earlier auto draft.
    """
    summary_date = summary_date or date.today().isoformat()
    chat_id = str(chat_id)
    summary_slot = (summary_slot or "").strip()
    period_start = period_start or ""
    period_end = period_end or ""
    raw_messages = encode_raw_messages(messages)

    with get_db_ctx() as conn:
        conn.execute("""
            INSERT INTO daily_summaries
            (date, chat_id, chat_name, hours, message_count, summary,
             raw_messages, summary_json, summary_slot, period_start, period_end,
             source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, chat_id, summary_slot) DO UPDATE SET
                chat_name = excluded.chat_name,
                hours = excluded.hours,
                message_count = excluded.message_count,
                summary = excluded.summary,
                raw_messages = excluded.raw_messages,
                summary_json = excluded.summary_json,
                period_start = excluded.period_start,
                period_end = excluded.period_end,
                source = CASE
                    WHEN excluded.source = 'manual' THEN excluded.source
                    ELSE daily_summaries.source
                END
        """, (summary_date, chat_id, chat_name, hours, len(messages), summary,
              raw_messages, summary_json, summary_slot, period_start, period_end,
              source))
        row = conn.execute(
            """
            SELECT id FROM daily_summaries
            WHERE date = ? AND chat_id = ? AND summary_slot = ?
            """,
            (summary_date, chat_id, summary_slot),
        ).fetchone()
        if row is not None:
            try:
                save_messages_for_summary(conn, messages, chat_id, chat_name, summary_id=row["id"])
            except Exception:
                logger.exception("save_messages_for_summary 失敗 (summary=%s)", row["id"])
        conn.commit()

    if row is None:
        raise RuntimeError("Failed to save daily summary.")
    return row["id"], summary_date


def _auto_message_cutoff_iso(hours):
    """Return a UTC ISO cutoff matching the format stored from Telethon."""
    try:
        hours_value = max(0.1, float(hours))
    except (TypeError, ValueError):
        hours_value = 24.0
    return (datetime.now(timezone.utc) - timedelta(hours=hours_value)).isoformat()


def _wallet_auto_fallback_summary(msg_text, reason):
    """Return a deterministic wallet_log body when the LLM path is too slow."""
    try:
        fallback_cap = max(1000, int(AUTO_SUMMARIZE_WALLET_FALLBACK_CHARS))
    except (TypeError, ValueError):
        fallback_cap = 24000
    fallback_cap = min(fallback_cap, max(1000, AUTO_SUMMARIZE_WALLET_HARD_CAP))
    fallback_body = (msg_text or "")[:fallback_cap]
    if len(msg_text or "") > fallback_cap:
        fallback_body += (
            f"\n\n[Truncated deterministic wallet rollup: "
            f"{len(msg_text):,} -> {fallback_cap:,} chars]"
        )
    return (
        f"[AI auto-summary skipped: {reason}; saved deterministic wallet rollup "
        "so this batch will not retry forever.]\n\n"
        f"{fallback_body}"
    )


def _auto_fallback_summary(msg_text, reason, profile_name="group_chat"):
    """Return a deterministic body when auto LLM generation is unavailable."""
    if profile_name in ("wallet_log", "wallet_log_priority"):
        return _wallet_auto_fallback_summary(msg_text, reason)
    try:
        fallback_cap = max(1000, int(AUTO_SUMMARIZE_FALLBACK_CHARS))
    except (TypeError, ValueError):
        fallback_cap = 12000
    fallback_body = (msg_text or "")[:fallback_cap]
    if len(msg_text or "") > fallback_cap:
        fallback_body += (
            f"\n\n[Truncated deterministic source: "
            f"{len(msg_text):,} -> {fallback_cap:,} chars]"
        )
    return (
        f"[AI auto-summary fallback: {reason}; saved deterministic source excerpt "
        "so this slot has coverage.]\n\n"
        f"{fallback_body}"
    )


def _run_auto_summary_post_hooks(summary_id, summary_text, profile_name, profile,
                                 chat_id, chat_name, summary_date, hours, count,
                                 model):
    """Best-effort parity with the manual summary path."""
    if not summary_id or not summary_text:
        return

    post_hooks = set(profile.get("post_hooks", ("events", "sentiment", "embedding")))

    # When both event extraction and sentiment are wanted, fold them into one
    # model call (they read the same summary). Embedding still fires separately
    # (it is a Voyage call, not Claude). Falls back to the two separate calls if
    # the combined extract fails to parse.
    combined_done = False
    if "events" in post_hooks and "sentiment" in post_hooks:
        events, sentiment, ok = ai_extract_events_and_sentiment(summary_text, chat_name)
        if ok:
            combined_done = True
            try:
                replace_summary_events(summary_id, summary_date, chat_name, events)
            except Exception:
                logger.exception("auto-summarize: event persist failed (summary=%s)",
                                 summary_id)
            if sentiment:
                _bg_executor.submit(save_sentiment, summary_id, chat_id, chat_name, sentiment)
            if "embedding" in post_hooks:
                try:
                    post_summarize(summary_text, summary_id, chat_id, chat_name,
                                   hooks=("embedding",))
                except Exception:
                    logger.exception("auto-summarize: embedding hook failed (summary=%s)",
                                     summary_id)

    if not combined_done:
        if "events" in post_hooks:
            try:
                events = ai_extract_events(summary_text, chat_name)
                replace_summary_events(summary_id, summary_date, chat_name, events)
            except Exception:
                logger.exception("auto-summarize: event extraction failed (summary=%s)",
                                 summary_id)

        downstream = tuple(h for h in ("sentiment", "embedding") if h in post_hooks)
        if downstream:
            try:
                post_summarize(summary_text, summary_id, chat_id, chat_name, hooks=downstream)
            except Exception:
                logger.exception("auto-summarize: post hooks failed (summary=%s)",
                                 summary_id)

    json_cfg = profile.get("json_extract")
    if json_cfg:
        try:
            submit_summary_json_extract(
                summary_id, profile_name, json_cfg, summary_text,
                chat_name, hours, count, summary_date, model,
            )
        except Exception:
            logger.exception("auto-summarize: JSON extract submit failed (summary=%s)",
                             summary_id)

    # Deterministic coin-profile feeding (no LLM): tracked coins mentioned in
    # this summary get a timeline line so profiles stop going stale.
    fed = profile_feeder.feed_coin_profiles(summary_text, chat_name, summary_date)
    if fed:
        logger.info("auto-summarize: fed %d coin profile(s) (summary=%s)", fed, summary_id)


def _fetch_summary_messages(conn, chat_id, since_iso, until_iso, topic_filter,
                            summary_slot, existing_row_id=None):
    """Build the [since, until) message list for a summary run.

    Factored out of summarize_chat_auto so the D prewarm path produces a
    byte-identical message set (and therefore identical per-sender text →
    warm cache hits). Applies the same already-summarized dedup as the live
    path: slot runs skip messages already linked to any 'auto' summary;
    append runs skip rows already linked to this summary row.
    """
    sql = """
        SELECT m.id AS message_row_id, m.msg_id, m.date, m.sender_name,
               m.sender_username, m.sender_id, m.topic_id, m.text, m.media
        FROM messages m
        WHERE m.chat_id = ?
          AND m.date >= ?
    """
    params = [chat_id, since_iso]
    if topic_filter:
        placeholders = ",".join("?" for _ in topic_filter)
        sql += f" AND m.topic_id IN ({placeholders})"
        params.extend(topic_filter)
    if until_iso is not None:
        sql += " AND m.date < ?"
        params.append(until_iso)
    if summary_slot:
        sql += """
            AND NOT EXISTS (
                SELECT 1
                FROM message_summary_links l
                JOIN daily_summaries ds ON ds.id = l.summary_id
                WHERE l.message_id = m.id
                  AND ds.source = 'auto'
            )
        """
    elif existing_row_id is not None:
        sql += """
            AND NOT EXISTS (
                SELECT 1 FROM message_summary_links l
                WHERE l.message_id = m.id AND l.summary_id = ?
            )
        """
        params.append(existing_row_id)
    sql += " ORDER BY m.date"
    rows = conn.execute(sql, params).fetchall()
    return [{
        "id": r["msg_id"],
        "date": r["date"],
        "from": r["sender_name"],
        "username": r["sender_username"],
        "sender_id": r["sender_id"],
        "topic_id": r["topic_id"],
        "text": r["text"] or "",
        "media": r["media"] or "",
    } for r in rows]


def prewarm_per_sender_cache(chat_id, chat_name, since_iso, until_iso, topic_ids=None):
    """D (slot pipeline): warm the per-sender extract cache for an upcoming
    group_chat so its Haiku extraction overlaps the *current* chat's Sonnet
    first-token wait instead of running serially afterwards.

    No-op for non-group_chat profiles or when AI is unavailable. Populates
    `_per_sender_cache` as a side effect (result discarded). Best-effort —
    never raises; a miss just means the live run extracts normally.
    """
    try:
        if not ai_available():
            return
        chat_id = str(chat_id)
        topic_filter = []
        for t in topic_ids or []:
            try:
                topic_filter.append(int(t))
            except (TypeError, ValueError):
                pass
        topic_filter = sorted(set(topic_filter))
        with get_db_ctx() as conn:
            prof = conn.execute(
                "SELECT cc.prompt_profile FROM chat_category_map m "
                "JOIN chat_categories cc ON cc.id = m.category_id WHERE m.chat_id = ?",
                (chat_id,),
            ).fetchone()
            profile_name = (
                prof["prompt_profile"]
                if prof and prof["prompt_profile"] in PROFILES
                else DEFAULT_PROFILE
            )
            # Per-sender extraction only feeds the group_chat rollup branch.
            if profile_name != "group_chat":
                return
            messages = _fetch_summary_messages(
                conn, chat_id, since_iso, until_iso, topic_filter,
                summary_slot="_prewarm", existing_row_id=None,
            )
        if not messages:
            return
        # Side effect: populates _per_sender_cache for any whale over trigger.
        per_sender_pre_summarize(messages, chat_name)
    except Exception as e:
        logger.warning("auto-summarize: per-sender prewarm 失敗 chat=%s: %s", chat_id, e)


def _truncate_wallet_rollup(msg_text, cap):
    """Section-aware hard cap for wallet rollups.

    The blunt `msg_text[:cap]` cut bisects whatever section straddles the
    boundary — on dense Ray days that is CURRENT_HOLDINGS, the authoritative
    "who still holds what" view, leaving the model a half-row to guess from.

    Instead, protect the high-value head (cross-window holdings context +
    CORE_CANDIDATES + CURRENT_HOLDINGS) and trim the genuinely low-value tail —
    the verbose per-token ## TOKEN detail blocks (TOP_BUY/SELL lists),
    transfer alerts, PnL and unparsed sections — one whole section at a time,
    keeping the highest-scored tokens first.

    Returns (truncated_text, note). `note` is appended by the caller.
    """
    # The trimmable tail begins at the first verbose per-token block.
    boundary = msg_text.find("\n## TOKEN ")
    if boundary == -1:
        # No per-token detail to drop — cut at a line boundary as a fallback.
        cut = msg_text.rfind("\n", 0, cap)
        cut = cut if cut > 0 else cap
        return msg_text[:cut], f"已在行邊界截斷至約 {cut:,} 字"

    head = msg_text[:boundary]
    tail = msg_text[boundary:]  # starts with "\n## TOKEN ..."

    if len(head) >= cap:
        # Even the protected head exceeds the cap (huge holdings context).
        # CURRENT_HOLDINGS is itself char-budgeted upstream, so this is rare.
        cut = head.rfind("\n", 0, cap)
        cut = cut if cut > 0 else cap
        return head[:cut], f"持倉/前導區塊本身超過 {cap:,} 字上限,已於行邊界截斷"

    # Keep whole trailing sections (split on "\n## ") until the next overflows.
    starts = [m.start() for m in re.finditer(r"\n## ", tail)]
    starts.append(len(tail))
    kept = head
    kept_sections = 0
    dropped_sections = 0
    for i in range(len(starts) - 1):
        seg = tail[starts[i]:starts[i + 1]]
        if len(kept) + len(seg) <= cap:
            kept += seg
            kept_sections += 1
        else:
            dropped_sections += 1
    note = (
        f"為避免 CLI buffer 卡住,已完整保留持倉視圖並保留前 {kept_sections} 個 "
        f"TOKEN/明細區塊,省略後段 {dropped_sections} 個低訊號區塊"
    )
    return kept, note


def summarize_chat_auto(chat_id, chat_name, hours=24, model=None,
                        since_iso=None, until_iso=None, summary_date=None,
                        summary_slot=None, topic_ids=None,
                        force_fallback_reason=None, collect_metrics=False):
    """Synchronous summarize for the auto loop — no streaming, no SSE.

    Pulls the chat's last `hours` of messages from the messages table
    (already populated by auto-fetch), resolves the prompt profile from
    the chat's category, runs ai_call once, saves with source='auto'.

    Returns (summary_id, status) where status ∈
      {'ok', 'skipped_existing', 'skipped_no_messages', 'skipped_ai_unavailable'}.
    Raises only on unexpected failures.

    wallet_log is included — it uses a deterministic pre-aggregator instead
    of LLM compression, but the final summary call still runs through the
    wallet_log profile's prompt.

    Slot-aligned catch-up: when `since_iso` / `until_iso` are given, the
    message window is `[since_iso, until_iso)` instead of the rolling
    `hours`-derived cutoff. `summary_date` selects which daily_summaries
    row to write. `summary_slot` (or the HH:MM derived from `until_iso`) keeps
    the 10:00 and 22:00 runs as separate rows on the same date/chat.
    """
    chat_id = str(chat_id)
    metrics = {
        "chat_id": chat_id,
        "chat_name": chat_name,
        "profile": "",
        "prompt_len": 0,
        "msg_text_len": 0,
        "message_count": 0,
        "fallback_used": False,
        "stream_error": "",
        "prep_mode": "",
    }

    def _ret(summary_id, status):
        if collect_metrics:
            return summary_id, status, dict(metrics)
        return summary_id, status

    if not ai_available():
        return _ret(None, "skipped_ai_unavailable")

    topic_filter = []
    for topic_id in topic_ids or []:
        try:
            topic_filter.append(int(topic_id))
        except (TypeError, ValueError):
            pass
    topic_filter = sorted(set(topic_filter))
    target_date = summary_date or date.today().isoformat()
    interval_secs = AUTO_SUMMARIZE_INTERVAL_HOURS * 3600
    if since_iso is None:
        since_iso = _auto_message_cutoff_iso(hours)
    period_start = since_iso or ""
    period_end = until_iso or ""
    if summary_slot is None:
        if until_iso is not None:
            try:
                slot_dt = datetime.fromisoformat(until_iso).astimezone(TAIPEI_TZ)
                summary_slot = slot_dt.strftime("%H:%M")
            except Exception:
                summary_slot = ""
        else:
            summary_slot = ""
    summary_slot = (summary_slot or "").strip()

    # Per-slot dedupe:
    # - manual summary in the same slot never gets clobbered
    # - rerunning a slot appends only newly archived messages to that slot row
    # - different slots on the same day become separate daily_summaries rows
    existing_row = None
    recent_existing = False
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT id, source, summary, message_count, hours, created_at, "
            "       summary_slot, period_start, period_end "
            "FROM daily_summaries "
            "WHERE date = ? AND chat_id = ? AND summary_slot = ?",
            (target_date, chat_id, summary_slot),
        ).fetchone()
        if row:
            if (row["source"] or "manual") == "manual":
                return _ret(row["id"], "skipped_existing")
            try:
                last_dt = datetime.fromisoformat(row["created_at"])
                if (datetime.now() - last_dt).total_seconds() < interval_secs - 300:
                    recent_existing = True
            except Exception:
                pass
            existing_row = dict(row)

        # Resolve prompt profile from category mapping (same logic as the
        # streaming endpoint — keeps auto / manual behavior consistent).
        profile_name = DEFAULT_PROFILE
        row = conn.execute("""
            SELECT cc.prompt_profile FROM chat_category_map m
            JOIN chat_categories cc ON cc.id = m.category_id
            WHERE m.chat_id = ?
        """, (chat_id,)).fetchone()
        if row and row["prompt_profile"] in PROFILES:
            profile_name = row["prompt_profile"]
        metrics["profile"] = profile_name

        messages = _fetch_summary_messages(
            conn, chat_id, since_iso, until_iso, topic_filter, summary_slot,
            existing_row_id=existing_row["id"] if existing_row else None,
        )

    if not messages:
        return _ret(None, "skipped_no_messages")
    if recent_existing:
        logger.info(
            "auto-summarize: %s has %d unsummarized message(s) despite recent auto row; appending catch-up",
            chat_name, len(messages),
        )

    metrics["message_count"] = len(messages)

    profile = get_profile(profile_name)
    is_wallet_profile = bool(profile.get("is_wallet"))

    # ---- prep stage: profile-specific message preparation ----
    # Both branches end with `prep_lines` (a list of text lines) so the
    # downstream "size check → compress if needed → hard cap" logic is
    # shared between wallet profiles and others.
    if is_wallet_profile:
        agg_text = wallet_aggregator.aggregate_token_flows(
            messages,
            hours=hours,
            max_tokens=AUTO_SUMMARIZE_WALLET_MAX_TOKEN_ITEMS,
            max_wallets_per_token=AUTO_SUMMARIZE_WALLET_MAX_WALLETS_PER_TOKEN,
            max_unparsed_items=AUTO_SUMMARIZE_WALLET_MAX_UNPARSED_ITEMS,
            transfer_alert_usd=AUTO_SUMMARIZE_WALLET_TRANSFER_ALERT_USD,
            max_transfer_alerts=AUTO_SUMMARIZE_WALLET_MAX_TRANSFER_ALERTS,
            max_holding_wallets=AUTO_SUMMARIZE_WALLET_MAX_HOLDING_WALLETS,
            max_tokens_per_holding_wallet=(
                AUTO_SUMMARIZE_WALLET_MAX_TOKENS_PER_HOLDING_WALLET),
            holding_char_budget=(
                AUTO_SUMMARIZE_WALLET_HOLDINGS_CHAR_BUDGET or None),
        )
        if not agg_text or not agg_text.strip():
            return _ret(None, "skipped_no_messages")
        # Cross-window + (Tier-1) on-chain holdings — the 8h rollup can't show
        # positions opened earlier. Prepend so it leads the prompt and survives
        # the tail hard-cap. Best-effort: never let a holdings lookup break the
        # summary run.
        try:
            holdings_block = holdings.build_holdings_context(messages, profile_name)
        except Exception as exc:
            logger.warning("auto-summarize: %s holdings context failed: %r", chat_name, exc)
            holdings_block = ""
        if holdings_block:
            agg_text = holdings_block + "\n" + agg_text
            metrics["holdings_context_chars"] = len(holdings_block)
        prep_lines = agg_text.splitlines()
        # Wallet auto uses a compact token-centric deterministic rollup,
        # then still runs the final AI analysis. Avoid an LLM compression pass
        # here; dense Ray days can hang there before reaching the final pass.
        direct_limit = None
    else:
        prep_lines = prepare_lines(messages)
        if not prep_lines:
            return _ret(None, "skipped_no_messages")
        direct_limit = profile.get("direct_limit", DIRECT_LIMIT)

    total_chars = sum(len(l) for l in prep_lines)
    if (
        profile_name == "group_chat"
        and total_chars > AUTO_SUMMARIZE_GROUP_ROLLUP_TRIGGER_CHARS
        and not force_fallback_reason
    ):
        # R1: Per-sender pre-summarize. One alpha-caller dumping 100k+ chars
        # makes the rollup hit its hard cap on flat text, which Sonnet can't
        # chew on (0 tokens for 600s, retry, repeat). Compress each whale's
        # messages into a structured {ticker, thesis, action, target, risk}
        # table via Haiku BEFORE the rollup; the rollup then operates on a
        # much smaller signal-dense input.
        messages_for_rollup, per_sender_stats = per_sender_pre_summarize(
            messages, chat_name,
        )
        if per_sender_stats.get("transformed"):
            metrics["per_sender_extracts"] = per_sender_stats["transformed"]
            metrics["per_sender_saved_chars"] = per_sender_stats.get("saved_chars", 0)
        msg_text = group_aggregator.build_group_chat_rollup(
            messages_for_rollup,
            trust_map=load_trust_map(),
            target_chars=AUTO_SUMMARIZE_GROUP_ROLLUP_TARGET_CHARS,
            max_entity_samples=AUTO_SUMMARIZE_GROUP_MAX_ENTITY_SAMPLES,
            max_timeline_samples=AUTO_SUMMARIZE_GROUP_MAX_TIMELINE_SAMPLES,
            max_high_signal_lines=AUTO_SUMMARIZE_GROUP_MAX_HIGH_SIGNAL_LINES,
        )
        metrics["prep_mode"] = "group_rollup"
        logger.info(
            "auto-summarize: %s [%s] group rollup %d → %d chars",
            chat_name, profile_name, total_chars, len(msg_text),
        )
    elif force_fallback_reason and not is_wallet_profile:
        msg_text = "\n".join(prep_lines)
        metrics["prep_mode"] = "fallback_raw"
    elif direct_limit is None or total_chars <= direct_limit:
        msg_text = "\n".join(prep_lines)
        metrics["prep_mode"] = "direct"
    else:
        # Fan out compression for non-wallet profiles.
        logger.info(
            "auto-summarize: %s [%s] prompt %d chars > %d limit — running %s compression",
            chat_name, profile_name, total_chars, direct_limit,
            "wallet" if is_wallet_profile else "standard",
        )
        chunks = split_chunks(prep_lines)
        compressed = None
        for prog in compress_chunks_parallel(
            chunks, chat_name,
            compress_system=profile.get("compress_system"),
        ):
            if prog["results"] is not None:
                compressed = prog["results"]
        msg_text = "\n\n".join(compressed or [])
        metrics["prep_mode"] = "llm_compress"
        logger.info(
            "auto-summarize: %s [%s] compressed %d → %d chars",
            chat_name, profile_name, total_chars, len(msg_text),
        )

    # Hard cap for wallet profiles only — final safety net even after
    # compression, because pathologically dense days can compress poorly and
    # the CLI subprocess can hang at 0 tokens forever on >120k prompts.
    # Truncated tail is the lowest-value bucket (small approves /
    # micro-transfers).
    if is_wallet_profile and len(msg_text) > AUTO_SUMMARIZE_WALLET_HARD_CAP:
        original_len = len(msg_text)
        msg_text, trunc_note = _truncate_wallet_rollup(
            msg_text, AUTO_SUMMARIZE_WALLET_HARD_CAP)
        msg_text += f"\n\n…(原始 {original_len:,} 字符;{trunc_note})"
        logger.warning(
            "auto-summarize: %s [%s] truncated %d → %d chars (wallet section-aware: %s)",
            chat_name, profile_name, original_len, len(msg_text), trunc_note,
        )

    # Same safety net for group_chat. Rollup targets 70k but doesn't guarantee
    # it, and direct/compress paths can leave msg_text well past 100k on
    # high-density days — exactly the region where CLI hangs at 0 tokens.
    if (
        profile_name == "group_chat"
        and len(msg_text) > AUTO_SUMMARIZE_GROUP_CHAT_HARD_CAP
    ):
        original_len = len(msg_text)
        msg_text = msg_text[:AUTO_SUMMARIZE_GROUP_CHAT_HARD_CAP] + (
            f"\n\n…(原始 {original_len:,} 字符,已截斷至 "
            f"{AUTO_SUMMARIZE_GROUP_CHAT_HARD_CAP:,} 字以避免 CLI buffer 卡住)"
        )
        logger.warning(
            "auto-summarize: %s [%s] truncated %d → %d chars (group_chat hard cap)",
            chat_name, profile_name, original_len, len(msg_text),
        )

    fmt_kwargs = {
        "chat_name": chat_name,
        "hours": hours,
        "count": len(messages),
        "msg_text": msg_text,
        "coin_profile_context": build_coin_profile_context(messages),
    }
    if profile["needs_history"]:
        fmt_kwargs["history_context"] = build_history_context(chat_id, days=7)
        fmt_kwargs["date_str"] = target_date
        fmt_kwargs["prev_checklist"] = build_prev_checklist(chat_id)

    prompt_template = PROMPT_WALLET_AUTO_COMPACT if is_wallet_profile else profile["template"]
    prompt = prompt_template.format(**fmt_kwargs)
    metrics["prompt_len"] = len(prompt)
    metrics["msg_text_len"] = len(msg_text)
    system_prompt = SYS_WALLET_AUTO_COMPACT if is_wallet_profile else profile["system"]
    max_output_tokens = (
        AUTO_SUMMARIZE_WALLET_AUTO_MAX_TOKENS
        if is_wallet_profile
        else profile.get("max_tokens", 8192)
    )
    idle_timeout = (
        AUTO_SUMMARIZE_WALLET_IDLE_TIMEOUT_SECS
        if is_wallet_profile
        else AUTO_SUMMARIZE_IDLE_TIMEOUT_SECS
    )
    target_model = model or MODEL_SONNET
    summary_text = ""

    # ---- generation stage: stream with idle watchdog ----
    # Manual path uses ai_stream + with_watchdog because broadcast on CLI
    # legitimately runs 3–5min generating its 9k-token report. The auto
    # path's earlier 300s idle timeout false-positived on heavy chats whose
    # first token took 4–5min on CLI (stdout buffering). Now configurable;
    # 600s default gives heavy summaries room without burning quota forever.
    if force_fallback_reason:
        metrics["fallback_used"] = True
        metrics["stream_error"] = force_fallback_reason
        summary_text = _auto_fallback_summary(
            msg_text, force_fallback_reason, profile_name,
        )
        logger.warning(
            "auto-summarize: %s [%s] forced deterministic fallback; "
            "prompt_len=%d msg_text_len=%d fallback=%d chars reason=%s",
            chat_name, profile_name, len(prompt), len(msg_text),
            len(summary_text), force_fallback_reason,
        )
        text_acc = []
        stream_error = None
    elif is_wallet_profile and len(prompt) > AUTO_SUMMARIZE_WALLET_LLM_PROMPT_CAP:
        metrics["fallback_used"] = True
        reason = (
            f"wallet prompt {len(prompt):,} chars exceeds "
            f"{AUTO_SUMMARIZE_WALLET_LLM_PROMPT_CAP:,} char auto LLM cap"
        )
        metrics["stream_error"] = reason
        summary_text = _wallet_auto_fallback_summary(msg_text, reason)
        logger.warning(
            "auto-summarize: %s [%s] skipped LLM; prompt_len=%d "
            "msg_text_len=%d cap=%d fallback=%d chars",
            chat_name, profile_name, len(prompt), len(msg_text),
            AUTO_SUMMARIZE_WALLET_LLM_PROMPT_CAP, len(summary_text),
        )
        text_acc = []
        stream_error = None
    else:
        # Retry once on zero-token outcomes (watchdog trip or empty stream).
        # Historically these are transient CLI subprocess hangs that clear up
        # on a fresh invocation — much cheaper than waiting the full idle
        # timeout twice and then falling back deterministically. Partial
        # output is kept (no retry) because the model already did real work.
        max_attempts = 2
        text_acc = []
        stream_error = None
        for attempt in range(1, max_attempts + 1):
            text_acc = []
            stream_error = None
            try:
                source = ai_stream(
                    prompt, system_prompt, target_model,
                    max_tokens=max_output_tokens,
                )
                for evt in with_watchdog(
                    source,
                    idle_timeout=idle_timeout,
                    heartbeat_every=AUTO_SUMMARIZE_HEARTBEAT_SECS,
                ):
                    if evt["type"] == "token":
                        token = evt.get("token", "")
                        if token:
                            text_acc.append(token)
                    elif evt["type"] == "heartbeat":
                        # No UI watching — log so you can see "still alive" while
                        # CLI's stdout sits buffered. Mentions whether tokens have
                        # started flowing yet (useful for diagnosing first-token lag).
                        idle = evt.get("idle_secs", 0)
                        elapsed = evt.get("elapsed_secs", 0)
                        state = f"got {len(text_acc)} tokens" if text_acc else "no tokens yet"
                        attempt_tag = f" attempt={attempt}/{max_attempts}" if max_attempts > 1 else ""
                        logger.info(
                            "auto-summarize: ⏳ %s [%s] still running — elapsed=%ds, idle=%ds, %s%s",
                            chat_name, profile_name, elapsed, idle, state, attempt_tag,
                        )
                    elif evt["type"] == "error":
                        stream_error = evt.get("error", "unknown")
                        break
                    # ignore done
            except Exception as e:
                stream_error = str(e)

            # Keep partial output as-is; only retry on truly zero progress.
            if text_acc:
                break
            if attempt < max_attempts:
                metrics["retries"] = attempt
                logger.warning(
                    "auto-summarize: %s [%s] attempt %d/%d got 0 tokens "
                    "(stream_error=%s) — retrying once",
                    chat_name, profile_name, attempt, max_attempts,
                    stream_error or "(empty output)",
                )

        summary_text = "".join(text_acc).strip()
    if stream_error or not summary_text:
        if stream_error:
            metrics["stream_error"] = str(stream_error)
        # Surface the prompt-side context so the upstream CLI diagnostic line
        # (logged from _cli_stream) can be cross-referenced with which chat /
        # profile / size triggered the hang.
        logger.warning(
            "auto-summarize 中斷診斷: chat=%s [id=%s] profile=%s model=%s "
            "prompt_len=%d msg_text_len=%d messages=%d tokens_received=%d "
            "stream_error=%s",
            chat_name, chat_id, profile_name, target_model,
            len(prompt), len(msg_text), len(messages), len(text_acc),
            stream_error or "(empty output)",
        )
        if not summary_text:
            metrics["fallback_used"] = True
            summary_text = _auto_fallback_summary(
                msg_text,
                f"stream failed before usable output ({stream_error or 'empty output'})",
                profile_name,
            )
            logger.warning(
                "auto-summarize: %s [%s] saved deterministic fallback (%d chars)",
                chat_name, profile_name, len(summary_text),
            )
        else:
            metrics["fallback_used"] = True
            summary_text += (
                f"\n\n[AI stream ended with error after partial output: "
                f"{stream_error or 'no output'}]"
            )
            logger.warning(
                "auto-summarize: %s [%s] saved partial output after stream error",
                chat_name, profile_name,
            )

    # Heading for an append uses the chunk's window endpoint when given so
    # catch-up entries on a past row are labeled by their slot's wall-clock
    # time, not by when the catch-up happens to run.
    if until_iso is not None:
        try:
            heading_dt = datetime.fromisoformat(until_iso).astimezone(TAIPEI_TZ)
        except Exception:
            heading_dt = datetime.now(TAIPEI_TZ)
    else:
        heading_dt = datetime.now(TAIPEI_TZ)
    heading_str = heading_dt.strftime('%Y-%m-%d %H:%M')

    if existing_row:
        # Append this chunk to the existing auto row instead of replacing.
        # message_count / hours accumulate so the row reflects total coverage;
        # raw_messages stays as-is (per-message data lives in the messages table).
        merged_summary = (
            f"{existing_row['summary']}\n\n"
            f"--- 補充更新 ({heading_str}) ---\n\n"
            f"{summary_text}"
        )
        merged_count = (existing_row["message_count"] or 0) + len(messages)
        merged_hours = float(existing_row["hours"] or 0) + float(hours)
        merged_period_start = existing_row.get("period_start") or period_start
        with get_db_ctx() as conn:
            conn.execute(
                "UPDATE daily_summaries "
                "SET summary = ?, message_count = ?, hours = ?, "
                "    period_start = ?, period_end = ?, "
                "    chat_name = COALESCE(?, chat_name), "
                "    created_at = datetime('now', 'localtime') "
                "WHERE id = ?",
                (merged_summary, merged_count, merged_hours,
                 merged_period_start, period_end, chat_name, existing_row["id"]),
            )
            try:
                save_messages_for_summary(conn, messages, chat_id, chat_name,
                                          summary_id=existing_row["id"])
            except Exception:
                logger.exception("save_messages_for_summary 失敗 (summary=%s)",
                                 existing_row["id"])
            conn.commit()
        update_rule_hits(summary_text)
        _run_auto_summary_post_hooks(
            existing_row["id"], merged_summary, profile_name, profile,
            chat_id, chat_name, target_date, hours, len(messages), target_model,
        )
        return _ret(existing_row["id"], "ok")

    summary_id, _ = save_daily_summary(
        chat_id, chat_name, hours, messages, summary_text,
        summary_date=target_date, source="auto", summary_slot=summary_slot,
        period_start=period_start, period_end=period_end,
    )
    update_rule_hits(summary_text)
    _run_auto_summary_post_hooks(
        summary_id, summary_text, profile_name, profile,
        chat_id, chat_name, target_date, hours, len(messages), target_model,
    )
    return _ret(summary_id, "ok")


def update_summary_json(summary_id, summary_json):
    """Attach or replace the structured JSON sidecar for an existing summary."""
    if not summary_id:
        return
    with get_db_ctx() as conn:
        conn.execute(
            "UPDATE daily_summaries SET summary_json = ? WHERE id = ?",
            (summary_json, summary_id),
        )
        conn.commit()


def _bg_extract_summary_json(summary_id, profile_name, json_cfg, summary,
                             chat_name, hours, count, date_str, model):
    json_prompt = json_cfg["template"].format(
        markdown_report=summary,
        chat_name=chat_name,
        hours=hours,
        count=count,
        date_str=date_str,
    )
    # Structured copy-to-schema extraction on an already-written report —
    # a Haiku-suitable task. Default to the post-hook model (Haiku) so this
    # stops hitting the 300s CLI-hang timeout on Sonnet; a profile that
    # genuinely needs Sonnet can override via json_cfg["model"]. The passed
    # `model` (main summary model) stays as the final fallback.
    json_model = json_cfg.get("model") or AUTO_SUMMARIZE_POSTHOOK_MODEL or model
    last_err = None
    for attempt in (1, 2):
        try:
            json_text, json_usage = ai_call(
                json_prompt, json_cfg["system"], json_model,
                max_tokens=json_cfg.get("max_tokens", 3000),
            )
            _log_cost(f"JSON 背景抽取({profile_name})", json_usage, json_model)
            json_text = (json_text or "").strip()
            if not json_text:
                last_err = "empty_response"
                continue
            try:
                json.loads(json_text)
            except Exception as e:
                logger.warning(
                    "profile=%s background JSON malformed (summary=%s, %d chars): %s",
                    profile_name, summary_id, len(json_text), e,
                )
            update_summary_json(summary_id, json_text)
            logger.info("profile=%s background JSON saved (summary=%s, attempt=%d)",
                        profile_name, summary_id, attempt)
            return
        except Exception as e:
            last_err = repr(e)
            logger.warning("profile=%s background JSON extract attempt %d failed (summary=%s): %s",
                           profile_name, attempt, summary_id, last_err)
            _time.sleep(5)
    # Both attempts failed: leave an explicit marker instead of a silent NULL —
    # 28%% of broadcast rows had no JSON with zero trace of why. Downstream
    # harvesters skip rows whose JSON carries _extract_failed.
    try:
        update_summary_json(summary_id, json.dumps(
            {"_extract_failed": True, "error": str(last_err)[:200]}, ensure_ascii=False))
    except Exception:
        logger.exception("profile=%s failed to store extract-failure marker (summary=%s)",
                         profile_name, summary_id)
    logger.error("profile=%s background JSON extract gave up after 2 attempts (summary=%s): %s",
                 profile_name, summary_id, last_err)


def submit_summary_json_extract(summary_id, profile_name, json_cfg, summary,
                                chat_name, hours, count, date_str, model):
    """Queue non-critical structured JSON extraction after markdown is saved."""
    if not summary_id or not json_cfg:
        return None
    return _bg_executor.submit(
        _bg_extract_summary_json,
        summary_id, profile_name, json_cfg, summary,
        chat_name, hours, count, date_str, model,
    )


def replace_summary_events(summary_id, summary_date, chat_name, events):
    if not summary_id or not events:
        return []

    saved_events = []
    with get_db_ctx() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM events WHERE source_summary_id = ?", (summary_id,))
            for event in events:
                title = clean_text(event.get("title"))
                if not title:
                    continue
                saved = {
                    "title": title,
                    "description": clean_text(event.get("description")),
                    "importance": clean_text(event.get("importance")) or "normal",
                    "tags": clean_text(event.get("tags")),
                }
                conn.execute("""
                    INSERT INTO events
                    (date, title, description, importance, tags, source_chat, source_summary_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (summary_date, saved["title"], saved["description"],
                      saved["importance"], saved["tags"], chat_name, summary_id))
                saved_events.append(saved)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return saved_events


# ---------------------------------------------------------------------------
# Post-summarize: sentiment (sync for return) + embedding (fire-and-forget)
# ---------------------------------------------------------------------------

_bg_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="post-summarize")
atexit.register(_bg_executor.shutdown, wait=True)


def _bg_store_embedding(source_type, source_id, text):
    try:
        store_embedding(source_type, source_id, text)
    except Exception:
        logger.exception("Embedding 儲存失敗 (source_type=%s, source_id=%s)",
                         source_type, source_id)


def post_summarize(summary, summary_id, chat_id, chat_name, hooks=("sentiment", "embedding")):
    """Run post-summarize hooks. `hooks` controls which sub-steps fire:
    - "sentiment" → synchronous score extraction (returned) + async persist
    - "embedding" → fire-and-forget Voyage embedding store
    Returns the sentiment dict (or None if not requested / unavailable).
    """
    if "embedding" in hooks and get_voyage_client():
        _bg_executor.submit(_bg_store_embedding, "summary", summary_id, summary)

    sentiment = None
    if "sentiment" in hooks:
        sentiment = ai_extract_sentiment(summary, chat_name)
        if sentiment:
            _bg_executor.submit(save_sentiment, summary_id, chat_id, chat_name, sentiment)
    return sentiment


# ---------------------------------------------------------------------------
# Memory Q&A (RAG)
# ---------------------------------------------------------------------------

_TRUST_MARK = {"trusted": "⭐", "noise": "🔇"}


def _format_coin_sample_line(sample, mode):
    """Render a single sample entry for the synthesis context."""
    raw_date = sample.get("date") or ""
    if mode == "ca":
        # Message-level: [timestamp UTC+8] trust sender: text
        ts = to_taipei_str(raw_date)
        sender = sample.get("sender_name") or "未知"
        mark = _TRUST_MARK.get(sample.get("trust"), "")
        text = (sample.get("text") or "").replace("\n", " ").strip()
        return f"  [{ts}] {mark}{sender}: {text}"
    # Ticker mode: [date] snippet — date is already YYYY-MM-DD (no tz)
    snippet = (sample.get("snippet") or "").replace("\n", " ").strip()
    return f"  [{raw_date}] {snippet}"


def ai_synthesize_coin(query, search_result, model=None):
    """Cross-chat synthesis for a coin/CA. search_result comes from db.search_coin().
    `model`: optional Claude model override; defaults to Sonnet."""
    if not ai_available():
        return None, "AI backend 未就緒"

    per_chat = search_result.get("per_chat") or []
    events = search_result.get("events") or []
    if not per_chat and not events:
        return None, "記憶庫裡找不到這顆幣的討論"

    mode = search_result.get("mode") or "ticker"
    total_hits = search_result.get("total_hits") or 0
    total_msgs = search_result.get("total_msgs")
    ca_candidates = search_result.get("ca_candidates") or []

    lines = [f"查詢:{query}", f"搜尋模式:{mode}"]
    if mode == "ca":
        lines.append(f"總訊息命中:{total_hits} 則 / {len(per_chat)} 個群")
    else:
        msg_part = f",跨群總訊息 {total_msgs} 則" if total_msgs is not None else ""
        lines.append(f"總天數命中:{total_hits} 天 / {len(per_chat)} 個群{msg_part}")

    if mode == "ticker" and len(ca_candidates) > 1:
        def _ca_label(c):
            if isinstance(c, dict):
                return f"{c.get('ca', '?')}({c.get('chat_count', 0)}群/{c.get('msg_count', 0)}則)"
            return str(c)
        lines.append(
            f"\n⚠️ 偵測到 {len(ca_candidates)} 個不同 CA 被命中訊息引用,"
            f"可能是多鏈同名/多版本幣:{', '.join(_ca_label(c) for c in ca_candidates[:6])}"
        )

    if per_chat:
        if mode == "ca":
            lines.append("\n【各群訊息命中(按首次提及時間排序,時間為 UTC+8)】")
        else:
            lines.append("\n【各群命中(按天數熱度排序)】")
        for b in per_chat:
            header_extra = ""
            if mode == "ca":
                header_extra = f" — {b.get('msg_count', 0)} 則訊息"
                first_disp = to_taipei_str(b.get("first_date") or "") or b.get("first_date") or ""
                last_disp = to_taipei_str(b.get("last_date") or "") or b.get("last_date") or ""
            else:
                days = b.get("hit_days") or b.get("hit_count") or 0
                msgs = b.get("msg_count") or 0
                header_extra = f" — {days} 天 / {msgs} 則訊息"
                if b.get("cas"):
                    header_extra += f",該群命中 CA:{', '.join(b['cas'][:3])}"
                first_disp = b.get("first_date") or ""
                last_disp = b.get("last_date") or ""
            lines.append(
                f"\n▸ {b['chat_name']}{header_extra},"
                f"{first_disp} → {last_disp}"
            )
            for s in b.get("samples") or []:
                lines.append(_format_coin_sample_line(s, mode))

    if events:
        lines.append("\n【匹配的重要事件】")
        for e in events:
            lines.append(
                f"- {e['date']} [{e.get('importance') or 'normal'}] "
                f"{e.get('title') or ''}: {e.get('description') or ''}"
            )

    context = "\n".join(lines)
    if model == "opus":
        target_model = MODEL_OPUS
    elif model == "sonnet":
        target_model = MODEL_SONNET
    else:
        target_model = model or MODEL_SONNET

    try:
        text, usage = ai_call(
            f"整合以下關於「{query}」的跨群情報,依格式輸出:\n\n{context}",
            SYS_COIN_SYNTHESIS, target_model, max_tokens=2000,
        )
        _log_cost("跨群幣種總結", usage, target_model)
        return (text or "").strip(), None
    except Exception as e:
        return None, str(e)


def _format_structured_summary_lines(rows):
    """Extract high-signal bullets from daily_summaries.summary_json rows.

    Looks for the radar schema produced by the broadcast profile, with a
    fallback to the legacy key_takeaways / actionable / watchlist fields.
    """
    lines = []
    for r in rows:
        raw = r["summary_json"] if "summary_json" in r.keys() else None
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        slot = f" {r['summary_slot']}" if "summary_slot" in r.keys() and r["summary_slot"] else ""
        date_tag = f"{r['date']} {r['chat_name']}{slot}"
        checklist = data.get("checklist") or []
        for item in checklist[:6]:
            if not isinstance(item, dict):
                continue
            priority = (item.get("priority") or "").strip()
            target = (item.get("target") or "").strip()
            action = (item.get("action") or "").strip()
            why = (item.get("why_now") or "").strip()
            if target or action:
                head = f"{priority} " if priority else ""
                lines.append(
                    f"[{date_tag}] 待查:{head}{target}{(' — ' + action) if action else ''}"
                    f"{(' | 因:' + why) if why else ''}"
                )
        radar = data.get("radar") or []
        for item in radar[:8]:
            if not isinstance(item, dict):
                continue
            target = (item.get("target") or "").strip()
            status = (item.get("status") or "").strip()
            strength = (item.get("strength") or "").strip()
            why = (item.get("why_now") or item.get("signal") or "").strip()
            next_step = (item.get("next_step") or "").strip()
            if target:
                lines.append(
                    f"[{date_tag}] 雷達:{target} [{status}/{strength}]"
                    f"{(' — ' + why) if why else ''}"
                    f"{(' | 下一步:' + next_step) if next_step else ''}"
                )
        needs_context = data.get("needs_context") or []
        for item in needs_context[:4]:
            if not isinstance(item, dict):
                continue
            clue = (item.get("clue") or "").strip()
            missing = (item.get("missing") or "").strip()
            if clue:
                lines.append(f"[{date_tag}] 缺口:{clue}{(' — 缺:' + missing) if missing else ''}")
        expired = data.get("expired") or []
        for item in expired[:4]:
            if not isinstance(item, dict):
                continue
            target = (item.get("target") or "").strip()
            reason = (item.get("reason") or "").strip()
            if target:
                lines.append(f"[{date_tag}] 過期:{target}{(' — ' + reason) if reason else ''}")
        takeaways = data.get("key_takeaways") or []
        for t in takeaways[:5]:
            title = (t.get("title") or "").strip()
            summary = (t.get("summary") or "").strip()
            if title or summary:
                lines.append(f"[{date_tag}] 重點:{title}{(' — ' + summary) if summary else ''}")
        actionable = data.get("actionable") or []
        for a in actionable[:4]:
            act = (a.get("action") or "").strip()
            cond = (a.get("condition") or "").strip()
            if act:
                lines.append(f"[{date_tag}] 行動:{act}{(' | 條件:' + cond) if cond else ''}")
        watchlist = data.get("watchlist") or []
        if watchlist:
            lines.append(f"[{date_tag}] watchlist:{', '.join(str(w) for w in watchlist[:10])}")
    return lines


def ai_memory_ask(question):
    if not ai_available():
        return None, "AI backend 未就緒"

    embedding_results = search_by_embedding(question, limit=8) or []

    summaries = []
    events = []
    notes = []
    with get_db_ctx() as conn:
        fts_query = build_fts_query(question, joiner=" OR ", min_len=2)
        if fts_query:
            try:
                summaries = conn.execute("""
                    SELECT ds.date, ds.chat_name, ds.summary, ds.summary_json,
                           ds.summary_slot
                    FROM summaries_fts fts
                    JOIN daily_summaries ds ON ds.id = fts.rowid
                    WHERE summaries_fts MATCH ?
                    ORDER BY rank LIMIT 10
                """, (fts_query,)).fetchall()
            except Exception:
                pass
            try:
                events = conn.execute("""
                    SELECT e.date, e.title, e.description, e.importance, e.tags
                    FROM events_fts fts
                    JOIN events e ON e.id = fts.rowid
                    WHERE events_fts MATCH ?
                    ORDER BY rank LIMIT 20
                """, (fts_query,)).fetchall()
            except Exception:
                pass
            try:
                notes = conn.execute("""
                    SELECT n.date, n.content, n.tags
                    FROM notes_fts fts
                    JOIN notes n ON n.id = fts.rowid
                    WHERE notes_fts MATCH ?
                    ORDER BY rank LIMIT 15
                """, (fts_query,)).fetchall()
            except Exception:
                pass

        # Fall back to recent rows when FTS is under-recall (keeps context populated
        # even for vague questions or queries where keywords don't match).
        if len(summaries) < 5:
            extra = conn.execute(
                """
                SELECT date, chat_name, summary, summary_json, summary_slot
                FROM daily_summaries
                ORDER BY date DESC, summary_slot DESC
                LIMIT ?
                """,
                (10 - len(summaries),)
            ).fetchall()
            seen = {(s['date'], s['chat_name'], s['summary_slot']) for s in summaries}
            summaries = list(summaries) + [
                r for r in extra
                if (r['date'], r['chat_name'], r['summary_slot']) not in seen
            ]
        if len(events) < 10:
            extra = conn.execute(
                "SELECT date, title, description, importance, tags FROM events ORDER BY date DESC LIMIT ?",
                (20 - len(events),)
            ).fetchall()
            seen = {(e['date'], e['title']) for e in events}
            events = list(events) + [r for r in extra if (r['date'], r['title']) not in seen]
        if len(notes) < 5:
            extra = conn.execute(
                "SELECT date, content, tags FROM notes ORDER BY date DESC LIMIT ?",
                (10 - len(notes),)
            ).fetchall()
            seen = {(n['date'], n['content']) for n in notes}
            notes = list(notes) + [r for r in extra if (r['date'], r['content']) not in seen]

    structured_lines = _format_structured_summary_lines(summaries)

    if not embedding_results and not summaries and not events and not notes:
        return None, "記憶庫是空的，請先擷取並 AI 總結一些群組訊息"

    context_parts = []
    if embedding_results:
        context_parts.append("【向量搜尋結果（按語意相關度排序）】")
        for r in embedding_results:
            context_parts.append(
                f"[{r['source_type']}] (相似度 {r['similarity']:.2f}): {r['chunk_text']}"
            )
        context_parts.append("")
    if structured_lines:
        context_parts.append("【broadcast 結構化重點（摘取自 summary_json）】")
        context_parts.extend(structured_lines)
        context_parts.append("")
    if summaries:
        context_parts.append("【群組摘要（關鍵字命中 + 近期）】")
        for s in summaries:
            slot = f" {s['summary_slot']}" if s["summary_slot"] else ""
            context_parts.append(f"{s['date']} {s['chat_name']}{slot}: {s['summary'][:400]}")
        context_parts.append("")
    if events:
        context_parts.append("【重要事件】")
        for e in events:
            context_parts.append(
                f"{e['date']} [{e['importance']}] {e['title']}: {e['description']} (標籤:{e['tags']})"
            )
        context_parts.append("")
    if notes:
        context_parts.append("【筆記與觀察】")
        for n in notes:
            context_parts.append(f"{n['date']}: {n['content']}")

    context = "\n".join(context_parts).strip()
    if not context:
        return None, "記憶庫是空的，請先擷取並 AI 總結一些群組訊息"

    try:
        text, usage = ai_call(
            f"記憶庫內容：\n{context}\n\n問題：{question}",
            SYS_MEMORY_ASK,
            MODEL_SONNET, max_tokens=800,
        )
        _log_cost("記憶問答", usage, MODEL_SONNET)
        return text, None
    except Exception as e:
        return None, str(e)
