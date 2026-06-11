"""Tests for the auto-summary optimizations:
  C — per-sender extract cross-group cache (dedup identical whale text)
  B — combined event+sentiment single call (parse + fallback)
  D — prewarm graceful no-op
"""

import ai


# --- C: per-sender extract cache ------------------------------------------

def test_per_sender_extract_cache_dedups_identical_text(monkeypatch):
    calls = {"n": 0}

    def fake_compute(label, text, chat):
        calls["n"] += 1
        return f"EXTRACT::{len(text)}"

    monkeypatch.setattr(ai, "_per_sender_extract_compute", fake_compute)
    ai._per_sender_cache.clear()

    text = "whale calls $AAA, target 10x, buy now. " * 80

    r1 = ai._per_sender_extract_one("Rick", text, "GroupA")
    r2 = ai._per_sender_extract_one("Rick", text, "GroupB")  # same content, other group

    assert r1 == r2
    assert calls["n"] == 1                    # 2nd served from cache

    r3 = ai._per_sender_extract_one("Rick", text + " plus one more call", "GroupC")
    assert r3 != r1
    assert calls["n"] == 2                    # different content → recomputed


def test_per_sender_extract_empty_not_cached(monkeypatch):
    calls = {"n": 0}

    def fake_compute(label, text, chat):
        calls["n"] += 1
        return ""                              # simulate extraction failure

    monkeypatch.setattr(ai, "_per_sender_extract_compute", fake_compute)
    ai._per_sender_cache.clear()

    text = "x" * 5000
    ai._per_sender_extract_one("Rick", text, "G")
    ai._per_sender_extract_one("Rick", text, "G")
    assert calls["n"] == 2                     # failures retry, not cached


# --- B: combined event + sentiment ----------------------------------------

def _patch_ai_call(monkeypatch, payload):
    monkeypatch.setattr(ai, "ai_available", lambda: True)
    monkeypatch.setattr(ai, "_log_cost", lambda *a, **k: None)
    monkeypatch.setattr(ai, "ai_call", lambda *a, **k: (payload, None))


def test_combined_events_sentiment_parse(monkeypatch):
    payload = (
        '{"events":[{"title":"X 上線","description":"d","importance":"high","tags":"t"}],'
        '"sentiment":{"score":7,"label":"看多","chain_flow":"SOL","risk_flag":"none"}}'
    )
    _patch_ai_call(monkeypatch, payload)

    events, sentiment, ok = ai.ai_extract_events_and_sentiment("摘要內容", "GroupA")

    assert ok is True
    assert len(events) == 1 and events[0]["title"] == "X 上線"
    # "看多" is not in the fixed label enum → demoted to phrase, canonical
    # label derived from the score bucket (7 → 跟單活躍).
    assert sentiment["score"] == 7 and sentiment["label"] == "跟單活躍"
    assert sentiment["phrase"] == "看多"
    assert sentiment["chain_flow"] == "SOL"
    assert "risk_flag" not in sentiment          # "none" is dropped by normalizer


def test_combined_events_sentiment_fallback_on_bad_json(monkeypatch):
    _patch_ai_call(monkeypatch, "sorry, not JSON")

    events, sentiment, ok = ai.ai_extract_events_and_sentiment("s", "G")

    assert ok is False and events == [] and sentiment is None


def test_combined_handles_empty_events(monkeypatch):
    _patch_ai_call(monkeypatch, '{"events":[],"sentiment":{"score":5,"label":"中性"}}')
    events, sentiment, ok = ai.ai_extract_events_and_sentiment("s", "G")
    assert ok is True and events == [] and sentiment["score"] == 5


# --- D: prewarm safety -----------------------------------------------------

def test_prewarm_noop_when_ai_unavailable(monkeypatch):
    monkeypatch.setattr(ai, "ai_available", lambda: False)
    # Must not raise and must not touch the DB when AI is unavailable.
    ai.prewarm_per_sender_cache("123", "GroupA", "2026-06-01T00:00:00", "2026-06-01T08:00:00")


# --- background JSON extract model routing ---------------------------------

def _capture_json_extract_model(monkeypatch, cfg, passed_model):
    captured = {}

    def fake_ai_call(prompt, system, model, max_tokens=3000):
        captured["model"] = model
        return '{"ok":1}', None

    monkeypatch.setattr(ai, "ai_available", lambda: True)
    monkeypatch.setattr(ai, "_log_cost", lambda *a, **k: None)
    monkeypatch.setattr(ai, "ai_call", fake_ai_call)
    monkeypatch.setattr(ai, "update_summary_json", lambda *a, **k: None)
    ai._bg_extract_summary_json(
        1, "broadcast", cfg, "報告內容", "Chat", 8, 5, "2026-06-02", passed_model)
    return captured.get("model")


def test_json_extract_defaults_to_posthook_model(monkeypatch):
    cfg = {"template": "{markdown_report}", "system": "sys", "max_tokens": 100}
    # Passed the main summary (Sonnet) model, but should route to Haiku post-hook.
    used = _capture_json_extract_model(monkeypatch, cfg, ai.MODEL_SONNET)
    assert used == ai.AUTO_SUMMARIZE_POSTHOOK_MODEL


def test_json_extract_respects_cfg_model_override(monkeypatch):
    cfg = {"template": "{markdown_report}", "system": "sys", "model": "sentinel-model"}
    used = _capture_json_extract_model(monkeypatch, cfg, ai.MODEL_SONNET)
    assert used == "sentinel-model"
