"""Tests for the summary-content optimizations:
sentiment enum, checklist carry-over, coin-profile feeding, resonance digest."""

import importlib
import json
import sys

import pytest


CA_EVM = "0x7d74739b11f10baac328dfff14a0ca4fbc80fba3"
CA_SOL = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"


# ---------------------------------------------------------------------------
# ③ sentiment label enum
# ---------------------------------------------------------------------------

def test_sentiment_canonical_label_kept():
    import ai
    out = ai._normalize_sentiment_json(
        '{"score": 3, "label": "謹慎觀望", "phrase": "農場局橫行"}')
    assert out["label"] == "謹慎觀望"
    assert out["phrase"] == "農場局橫行"


def test_sentiment_freeform_label_demoted_to_phrase():
    import ai
    out = ai._normalize_sentiment_json('{"score": 9, "label": "FOMO衝頂邊緣"}')
    assert out["label"] in ai.SENTIMENT_LABELS
    assert out["label"] == "追高FOMO"  # score 9 bucket
    assert out["phrase"] == "FOMO衝頂邊緣"


def test_sentiment_missing_label_derived_from_score():
    import ai
    out = ai._normalize_sentiment_json('{"score": 1}')
    assert out["label"] == "恐慌拋售"
    assert "phrase" not in out


# ---------------------------------------------------------------------------
# ④ checklist carry-over extraction
# ---------------------------------------------------------------------------

BROADCAST_SUMMARY = """# 📡 TG 新項目雷達 — 2026-06-10

**數據來源**:打新群、8 條推送

## 0. 今日待查 Checklist

- [立刻查] `Meebits Futbol`: 查 mint 進度 — 第 1/22 獎品已抽出
- [排隊查] `pERC20`: 查官推 — 本群首次出現

## 1. 新項目雷達總表

| 標的 | 狀態 |
"""


def test_extract_checklist_section():
    import ai
    section = ai._extract_checklist_section(BROADCAST_SUMMARY)
    assert section.startswith("## 0. 今日待查 Checklist")
    assert "Meebits Futbol" in section and "pERC20" in section
    assert "雷達總表" not in section  # stops at next ## heading


def test_extract_checklist_section_absent():
    import ai
    assert ai._extract_checklist_section("# 報告\n\n## 1. 其他\n內容") is None
    assert ai._extract_checklist_section("") is None


# ---------------------------------------------------------------------------
# ⑥a failure marker is not harvested as entities
# ---------------------------------------------------------------------------

def test_harvest_skips_extract_failed_marker():
    from entities import harvest_from_summary_json
    marker = json.dumps({"_extract_failed": True,
                         "error": f"timeout fetching $FAKE {CA_EVM}"})
    out = harvest_from_summary_json(marker)
    assert out == {"symbol": set(), "handle": set(), "ca": set()}


# ---------------------------------------------------------------------------
# ① resonance — pure deterministic parts
# ---------------------------------------------------------------------------

def _row(chat_id, chat_name, profile, summary, summary_json=None):
    return {"id": 1, "chat_id": chat_id, "chat_name": chat_name,
            "profile": profile, "summary": summary, "summary_json": summary_json}


def test_find_resonance_wallet_x_group_first():
    import resonance
    rows = [
        _row("g1", "Green Garden", "group_chat",
             f"$YUKI 討論密度最高 {CA_EVM}\n$ATBASH 純下行\n$ETH 走強"),
        _row("w1", "Ray Orange", "wallet_log",
             "coinit 早期哥 仍持有 $YUKI 1.73B\n$BRUNO 三個 CA 共 1.65B"),
        _row("g2", "看推關注群", "group_chat", "$BRUNO 有人轉推\n$ATBASH 提到一次"),
    ]
    ents = resonance.find_resonance(rows, min_sources=2)
    by_val = {e["value"]: e for e in ents}
    # ETH is a major — blocked even if it appeared twice
    assert "ETH" not in by_val
    # YUKI: wallet × group → strongest, sorted first
    assert ents[0]["value"] == "YUKI"
    assert ents[0]["has_wallet"] and ents[0]["cross_kind"]
    # BRUNO: wallet × group too; ATBASH: group × group (weaker, last)
    assert by_val["ATBASH"]["has_wallet"] is False
    assert ents[-1]["value"] == "ATBASH"


def test_find_resonance_single_source_excluded():
    import resonance
    rows = [
        _row("g1", "A", "group_chat", "$ONLYHERE 一次"),
        _row("g2", "B", "group_chat", "$OTHER 一次"),
    ]
    assert resonance.find_resonance(rows, min_sources=2) == []


def test_collect_alerts_extracts_section():
    import resonance
    wallet_summary = (
        "# Tier-1 報告\n\n## 🚨 鏈上對帳警示\n\n"
        "- ⚠ `aper` $952 — TG 顯示持有,鏈上已無\n\n"
        "## 📦 目前持倉\n..."
    )
    rows = [
        _row("w1", "Tier 1 wallet", "wallet_log_priority", wallet_summary),
        _row("g1", "Green Garden", "group_chat", "無警示內容"),
    ]
    alerts = resonance._collect_alerts(rows)
    assert len(alerts) == 1
    assert "⚠ `aper` $952" in alerts[0]
    assert "目前持倉" not in alerts[0]


# ---------------------------------------------------------------------------
# DB-backed: profile feeding + resonance digest end-to-end
# ---------------------------------------------------------------------------

@pytest.fixture
def seeded_db(fresh_db, monkeypatch):
    import db
    db.init_db()
    with db.get_db_ctx() as conn:
        conn.execute(
            "INSERT INTO coin_profiles (symbol, chain, ca, status, timeline_json) "
            "VALUES ('YUKI', 'base', ?, 'tracking', '- 2026-06-01 建檔')", (CA_EVM,))
        conn.execute(
            "INSERT INTO coin_profiles (symbol, status) VALUES ('SLEEPER', 'tracking')")
        conn.execute(
            "INSERT INTO chat_categories (name, prompt_profile) VALUES ('錢包', 'wallet_log')")
        cat = conn.execute("SELECT id FROM chat_categories WHERE name='錢包'").fetchone()["id"]
        conn.execute(
            "INSERT INTO chat_category_map (chat_id, category_id) VALUES ('w1', ?)", (cat,))
        conn.execute(
            "INSERT INTO daily_summaries (date, chat_id, chat_name, summary, summary_slot, source) "
            "VALUES ('2026-06-10', 'w1', 'Ray Orange', ?, '08:00', 'auto')",
            (f"## 📦 持倉\ncoinit 仍持有 $YUKI 1.73B `{CA_EVM}`",))
        conn.execute(
            "INSERT INTO daily_summaries (date, chat_id, chat_name, summary, summary_slot, source) "
            "VALUES ('2026-06-10', 'g1', 'Green Garden', ?, '08:00', 'auto')",
            ("$YUKI 是本窗口追蹤密度最高的幣,dev 已兩次領費",))
        conn.commit()
    # Rebind module-level `from db import ...` references to the reloaded db.
    for mod in ("profile_feeder", "resonance"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
        else:
            importlib.import_module(mod)
    yield fresh_db


def test_feed_coin_profiles_appends_and_dedups(seeded_db):
    import db
    import profile_feeder
    text = f"$YUKI 衝到 313K,dev 領費 `{CA_EVM}`\n$UNRELATED 沒檔案"
    assert profile_feeder.feed_coin_profiles(text, "Green Garden", "2026-06-10") == 1
    # second run, same date+chat → dedup
    assert profile_feeder.feed_coin_profiles(text, "Green Garden", "2026-06-10") == 0

    with db.get_db_ctx() as conn:
        yuki = conn.execute("SELECT timeline_json FROM coin_profiles WHERE symbol='YUKI'").fetchone()
        sleeper = conn.execute("SELECT timeline_json FROM coin_profiles WHERE symbol='SLEEPER'").fetchone()
    assert yuki["timeline_json"].count("[Green Garden]") == 1
    assert "$YUKI 衝到 313K" in yuki["timeline_json"]
    assert "- 2026-06-01 建檔" in yuki["timeline_json"]  # old content preserved
    assert sleeper["timeline_json"] == ""  # untouched


def test_run_slot_digest_saves_row(seeded_db, monkeypatch):
    import db
    import resonance
    monkeypatch.setattr(resonance, "ai_available", lambda: True)
    monkeypatch.setattr(resonance, "ai_call",
                        lambda *a, **k: ("# 🔀 跨群共振\n### 1. $YUKI — 錢包與群聊同窗", None))
    monkeypatch.setattr("embeddings.get_voyage_client", lambda: None)

    sid = resonance.run_slot_digest("2026-06-10", "08:00")
    assert sid is not None
    with db.get_db_ctx() as conn:
        row = conn.execute("SELECT * FROM daily_summaries WHERE id = ?", (sid,)).fetchone()
    assert row["chat_id"] == "resonance"
    assert row["summary_slot"] == "08:00"
    assert "$YUKI" in row["summary"]
    assert row["message_count"] == 2  # two source summaries

    # re-run upserts the same row instead of duplicating
    sid2 = resonance.run_slot_digest("2026-06-10", "08:00")
    assert sid2 == sid


def test_run_slot_digest_skips_without_overlap(seeded_db, monkeypatch):
    import db
    import resonance
    called = {"n": 0}

    def _fake_call(*a, **k):
        called["n"] += 1
        return ("不該被呼叫", None)

    monkeypatch.setattr(resonance, "ai_available", lambda: True)
    monkeypatch.setattr(resonance, "ai_call", _fake_call)
    # replace the group summary so nothing overlaps (and no alerts exist)
    with db.get_db_ctx() as conn:
        conn.execute("UPDATE daily_summaries SET summary = '今日只聊天氣' WHERE chat_id = 'g1'")
        conn.execute("UPDATE daily_summaries SET summary = '錢包無動靜' WHERE chat_id = 'w1'")
        conn.commit()

    assert resonance.run_slot_digest("2026-06-10", "08:00") is None
    assert called["n"] == 0  # deterministic gate: no LLM call without overlap
