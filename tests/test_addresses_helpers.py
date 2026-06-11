"""Tests for the shared address normalization + wallet_log query helper."""

from datetime import datetime, timedelta

from addresses import normalize_address


CA_EVM_CHECKSUM = "0xAbCdEf1234567890aBcDeF1234567890AbCdEf12"
CA_EVM_LOWER = CA_EVM_CHECKSUM.lower()
CA_SOL = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"


def test_normalize_address_lowercases_evm():
    assert normalize_address(CA_EVM_CHECKSUM) == CA_EVM_LOWER
    assert normalize_address(CA_EVM_LOWER) == CA_EVM_LOWER


def test_normalize_address_preserves_solana_case():
    assert normalize_address(CA_SOL) == CA_SOL


def test_normalize_address_strips_and_handles_falsy():
    assert normalize_address(f"  {CA_EVM_CHECKSUM}  ") == CA_EVM_LOWER
    assert normalize_address(None) == ""
    assert normalize_address("") == ""


def _ts(days_ago):
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d 10:00:00")


def _seed_wallet_log(db):
    """Two chats: one mapped to wallet_log, one ordinary group chat."""
    with db.get_db_ctx() as conn:
        conn.execute(
            "INSERT INTO chat_categories (name, prompt_profile) VALUES (?, ?)",
            ("錢包", "wallet_log"),
        )
        cat_id = conn.execute(
            "SELECT id FROM chat_categories WHERE name = '錢包'"
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO chat_category_map (chat_id, category_id) VALUES (?, ?)",
            ("-100111", cat_id),
        )
        db.save_messages_for_summary(conn, [
            # checksummed CA in archived text — must still match a lowercase query
            {"id": 1, "date": _ts(1), "text": f"🟢 BUY {CA_EVM_CHECKSUM} $1,000"},
            {"id": 2, "date": _ts(2), "text": f"🔴 SELL {CA_SOL} $500"},
            {"id": 3, "date": _ts(40), "text": f"old event {CA_EVM_LOWER}"},
        ], "-100111", "Wallet Log")
        # same CA mentioned in a non-wallet_log chat — must be excluded
        db.save_messages_for_summary(conn, [
            {"id": 9, "date": _ts(1), "text": f"看看這個 {CA_EVM_LOWER}"},
        ], "-100222", "Group Chat")
        conn.commit()


def test_query_wallet_log_messages_filters_profile_and_ca(fresh_db):
    import db
    db.init_db()
    _seed_wallet_log(db)

    with db.get_db_ctx() as conn:
        # profile filter only — old row included at days=90, excluded at days=30
        assert len(db.query_wallet_log_messages(conn, days=90, limit=100)) == 3
        rows = db.query_wallet_log_messages(conn, days=30, limit=100)
        assert len(rows) == 2

        # lowercase query matches checksummed archived text (EVM)
        rows = db.query_wallet_log_messages(conn, days=30, limit=100, ca=CA_EVM_LOWER)
        assert len(rows) == 1 and CA_EVM_CHECKSUM in rows[0]["text"]
        # checksummed query normalizes to the same result
        rows2 = db.query_wallet_log_messages(conn, days=30, limit=100, ca=CA_EVM_CHECKSUM)
        assert [r["id"] for r in rows2] == [r["id"] for r in rows]

        # Solana CA is matched case-sensitively
        rows = db.query_wallet_log_messages(conn, days=30, limit=100, ca=CA_SOL)
        assert len(rows) == 1 and CA_SOL in rows[0]["text"]
