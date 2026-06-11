"""Deterministic coin-profile feeder — keeps coin_profiles fed by the pipeline.

The profiles are meant to be the durable per-asset memory, but they relied on
manual upkeep and starved (11/12 tracking profiles had gone >14 days without
an update while the coins kept appearing in daily summaries). After every
auto summary is saved, this appends one timeline line to each tracking/held
profile whose symbol or CA appears in the summary — no LLM call, pure regex +
one small write.

timeline_json is free text by convention (see PROMPT_COIN_DRAFT), so lines
are appended as plain `- date [chat] snippet` bullets.
"""

from addresses import normalize_address
from config import logger
from db import get_db_ctx
from entities import context_line, harvest_entities_from_text

# Stop appending once the timeline gets this big — at that point the profile
# needs a human / AI-draft consolidation pass, not more bullets.
TIMELINE_MAX_CHARS = 12000


def feed_coin_profiles(summary_text, chat_name, summary_date, slot=""):
    """Append a timeline line to every tracking/held profile mentioned in the
    summary. Returns the number of profiles updated. Never raises."""
    if not summary_text:
        return 0
    try:
        ents = harvest_entities_from_text(summary_text)
        symbols = ents["symbol"]
        cas = {normalize_address(c) for c in ents["ca"]}
        if not symbols and not cas:
            return 0

        slot_part = f" {slot}" if slot else ""
        fed = 0
        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT id, symbol, ca, timeline_json FROM coin_profiles "
                "WHERE status IN ('tracking', 'held')"
            ).fetchall()
            for row in rows:
                sym = (row["symbol"] or "").upper()
                ca = normalize_address(row["ca"])
                if sym not in symbols and (not ca or ca not in cas):
                    continue
                timeline = row["timeline_json"] or ""
                dedup_key = f"- {summary_date}{slot_part} [{chat_name}]"
                if dedup_key in timeline:
                    continue  # this window already fed this profile
                if len(timeline) > TIMELINE_MAX_CHARS:
                    logger.info("profile_feeder: timeline for %s full (%d chars), skipping",
                                sym, len(timeline))
                    continue
                needles = [f"${sym}"] + ([ca] if ca else [])
                line = f"{dedup_key} {context_line(summary_text, needles)}"
                new_timeline = (timeline.rstrip() + "\n" + line).strip()
                conn.execute(
                    "UPDATE coin_profiles SET timeline_json = ?, "
                    "last_updated = datetime('now', 'localtime') WHERE id = ?",
                    (new_timeline, row["id"]),
                )
                fed += 1
            conn.commit()
        return fed
    except Exception:
        logger.exception("profile_feeder: feed failed (%s %s)", summary_date, chat_name)
        return 0
