"""MCP tools layer tests — seeded temp DB through the real read-only connection.

These tools are consumed directly by Claude agents: a regression here ships
wrong answers silently instead of failing loudly, so the read paths get real
(non-mocked) coverage. The fixture wires mcp_tools._conn at the same temp DB
as `fresh_db` and reloads the tool modules so their db-function bindings point
at the reloaded db module.
"""

import importlib
import sqlite3
import sys
from datetime import datetime, timedelta

import pytest


SENDER_WHALE = 101
SENDER_NOISE = 202
CHAT_ALPHA = "-1001234567890"
CHAT_BETA = "-1009876543210"

# Same EVM token in two casings — every layer must collapse them to one key.
CA_EVM_CHECKSUM = "0xAbCdEf1234567890aBcDeF1234567890AbCdEf12"
CA_EVM_LOWER = CA_EVM_CHECKSUM.lower()
# Solana CAs are case-sensitive and must pass through untouched.
CA_SOL = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"

SENDERS_DDL = """
CREATE TABLE IF NOT EXISTS senders (
    sender_id        INTEGER PRIMARY KEY,
    primary_name     TEXT NOT NULL DEFAULT '',
    primary_username TEXT NOT NULL DEFAULT '',
    msg_count        INTEGER NOT NULL DEFAULT 0,
    chat_count       INTEGER NOT NULL DEFAULT 0,
    first_seen       TEXT NOT NULL DEFAULT '',
    last_seen        TEXT NOT NULL DEFAULT '',
    updated_at       TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS sender_aliases (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id      INTEGER NOT NULL,
    alias_name     TEXT NOT NULL DEFAULT '',
    alias_username TEXT NOT NULL DEFAULT '',
    msg_count      INTEGER NOT NULL DEFAULT 0,
    first_seen     TEXT NOT NULL DEFAULT '',
    last_seen      TEXT NOT NULL DEFAULT '',
    UNIQUE(sender_id, alias_name, alias_username)
);
"""


def _ts(days_ago, hour=10):
    return (datetime.now() - timedelta(days=days_ago)).strftime(
        f"%Y-%m-%d {hour:02d}:00:00"
    )


@pytest.fixture
def mcp_db(fresh_db, monkeypatch):
    import db
    db.init_db()

    with db.get_db_ctx() as conn:
        conn.executescript(SENDERS_DDL)
        conn.execute(
            "INSERT INTO senders (sender_id, primary_name, primary_username, msg_count, chat_count, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (SENDER_WHALE, "CryptoWhale", "whale_x", 3, 2, _ts(9), _ts(1)),
        )
        conn.execute(
            "INSERT INTO senders (sender_id, primary_name, primary_username, msg_count, chat_count, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (SENDER_NOISE, "NoiseGuy", "noise", 1, 1, _ts(2), _ts(2)),
        )
        conn.execute(
            "INSERT INTO sender_aliases (sender_id, alias_name, alias_username, msg_count, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (SENDER_WHALE, "OldWhaleName", "whale_old", 10, _ts(9), _ts(5)),
        )

        whale = {"from": "CryptoWhale", "username": "whale_x", "sender_id": SENDER_WHALE}
        db.save_messages_for_summary(conn, [
            {"id": 11, "date": _ts(2, 10),
             "text": f"aped into $MOON {CA_EVM_CHECKSUM} moonshot incoming", **whale},
            {"id": 12, "date": _ts(1, 11),
             "text": f"adding more {CA_EVM_LOWER} target 10x", **whale},
        ], CHAT_ALPHA, "Alpha Chat")
        db.save_messages_for_summary(conn, [
            {"id": 13, "date": _ts(1, 12),
             "text": f"sol play {CA_SOL} looks early", **whale},
        ], CHAT_BETA, "Beta Chat")
        db.save_messages_for_summary(conn, [
            {"id": 14, "date": _ts(2, 13), "text": "gm gm",
             "from": "NoiseGuy", "username": "noise", "sender_id": SENDER_NOISE},
        ], CHAT_ALPHA, "Alpha Chat")

        conn.execute(
            "INSERT INTO daily_summaries (date, chat_id, chat_name, hours, message_count, summary, summary_slot, source)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_ts(1)[:10], CHAT_ALPHA, "Alpha Chat", 12, 42, "今日重點:MOON 進場", "10:00", "auto"),
        )
        conn.commit()

    # Point the MCP read-only singleton at the temp DB, and reload the tool
    # modules so their `from db import ...` bindings track the reloaded db.
    monkeypatch.setenv("TG_FETCHER_DB", fresh_db)
    from mcp_tools import _conn
    if _conn._conn is not None:
        _conn._conn.close()
        _conn._conn = None
    for mod in ("mcp_tools.tools_authors", "mcp_tools.tools_messages",
                "mcp_tools.tools_addresses", "mcp_tools.tools_chats",
                "mcp_tools.tools_coins"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
        else:
            importlib.import_module(mod)
    yield fresh_db
    if _conn._conn is not None:
        _conn._conn.close()
        _conn._conn = None


def test_author_resolve_matches_alias(mcp_db):
    from mcp_tools.tools_authors import tg_author_resolve
    res = tg_author_resolve("OldWhale")
    assert [r["sender_id"] for r in res["data"]] == [SENDER_WHALE]
    assert res["data"][0]["aliases"][0]["alias_name"] == "OldWhaleName"


def test_author_resolve_empty_query(mcp_db):
    from mcp_tools.tools_authors import tg_author_resolve
    res = tg_author_resolve("   ")
    assert res["data"] == []
    assert res["meta"]["note"] == "empty_query"


def test_author_profile_normalizes_cas(mcp_db):
    from mcp_tools.tools_authors import tg_author_profile
    res = tg_author_profile(name="whale_x")
    data = res["data"]
    assert data["sender_id"] == SENDER_WHALE
    cas = {c["ca"]: c["mention_count"] for c in data["top_cas"]}
    # checksum + lowercase forms collapse into one lowercase key
    assert cas[CA_EVM_LOWER] == 2
    assert CA_EVM_CHECKSUM not in cas
    # Solana CA keeps its exact casing
    assert cas[CA_SOL] == 1
    chat_ids = {c["chat_id"] for c in data["top_chats"]}
    assert chat_ids == {CHAT_ALPHA, CHAT_BETA}


def test_extract_addresses_dedups_across_casing(mcp_db):
    from mcp_tools.tools_addresses import tg_extract_addresses
    res = tg_extract_addresses(sender_id=SENDER_WHALE)
    by_addr = {d["address"]: d for d in res["data"]}
    assert by_addr[CA_EVM_LOWER]["occurrences"] == 2
    assert by_addr[CA_EVM_LOWER]["chain_hint"] == "evm"
    assert CA_EVM_CHECKSUM not in by_addr
    assert by_addr[CA_SOL]["chain_hint"] == "solana"


def test_messages_by_author_chat_filter(mcp_db):
    from mcp_tools.tools_messages import tg_messages_by_author
    res = tg_messages_by_author(SENDER_WHALE, chat_id=CHAT_ALPHA)
    assert {m["msg_id"] for m in res["data"]} == {11, 12}
    assert all(m["chat_id"] == CHAT_ALPHA for m in res["data"])


def test_messages_search_fts_and_link(mcp_db):
    from mcp_tools.tools_messages import tg_messages_search
    res = tg_messages_search("moonshot")
    assert len(res["data"]) == 1
    hit = res["data"][0]
    assert hit["msg_id"] == 11
    # -100… chat ids produce a t.me/c deep link
    assert hit["msg_link"] == f"https://t.me/c/{CHAT_ALPHA[4:]}/11"


def test_chat_summary_and_list_chats(mcp_db):
    from mcp_tools.tools_chats import tg_chat_summary, tg_list_chats
    res = tg_chat_summary(CHAT_ALPHA)
    assert len(res["data"]) == 1
    assert res["data"][0]["summary"] == "今日重點:MOON 進場"
    assert res["data"][0]["summary_slot"] == "10:00"

    chats = tg_list_chats()["data"]
    # Alpha Chat has 3 messages, Beta has 1 — volume ordering
    assert chats[0]["chat_id"] == CHAT_ALPHA
    assert chats[0]["n"] == 3


def test_coin_mentions_finds_evm_ca(mcp_db):
    from mcp_tools.tools_coins import tg_coin_mentions
    res = tg_coin_mentions(CA_EVM_CHECKSUM)
    assert res["data"] is not None
    # both casings of the CA resolve to the same mentions
    assert res["meta"]["query"] == CA_EVM_CHECKSUM


def test_connection_is_read_only(mcp_db):
    from mcp_tools._conn import get_conn
    with pytest.raises(sqlite3.OperationalError):
        get_conn().execute("INSERT INTO senders (sender_id) VALUES (999)")
