"""Tests for the on-demand on-chain holder verification (coin page)."""

import pytest

import gmgn_client
from routes import coin_wallet

CA = "0x1111111111111111111111111111111111111111"
W_HOLDING = "0xAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAa"  # checksummed on purpose
W_GONE = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
W_ERROR = "0xcccccccccccccccccccccccccccccccccccccccc"


@pytest.fixture
def gmgn_mock(monkeypatch):
    monkeypatch.setattr(gmgn_client, "available", lambda: True)
    monkeypatch.setattr(coin_wallet.time, "sleep", lambda *_: None)

    def fake_fetch(chain_code, wallet, limit=30, timeout=30.0):
        assert chain_code == "eth"
        if wallet == W_HOLDING.lower():
            return [
                {"ca": "0x9999999999999999999999999999999999999999",
                 "balance": 5.0, "usd_value": 10.0, "unrealized_profit": 0.0},
                {"ca": CA, "balance": 253.32, "usd_value": 120.5,
                 "unrealized_profit": 33.0},
            ]
        if wallet == W_GONE.lower():
            return [{"ca": "0x9999999999999999999999999999999999999999",
                     "balance": 1.0, "usd_value": 2.0, "unrealized_profit": 0.0}]
        raise gmgn_client.GmgnError("rpc timeout")

    monkeypatch.setattr(gmgn_client, "fetch_holdings", fake_fetch)


def test_verify_mixed_verdicts(gmgn_mock):
    payload, status = coin_wallet.verify_holders_onchain(
        CA, "ETHEREUM", [W_HOLDING, W_GONE, W_ERROR])
    assert status == 200
    res = payload["results"]
    assert res[W_HOLDING.lower()]["onchain"] == "confirmed"
    assert res[W_HOLDING.lower()]["usd_value"] == 120.5
    assert res[W_GONE.lower()]["onchain"] == "gone"
    assert res[W_ERROR.lower()]["onchain"] == "error"
    assert "rpc timeout" in res[W_ERROR.lower()]["error"]
    assert payload["checked"] == 3 and payload["chain_code"] == "eth"


def test_verify_dedups_addresses_across_casing(gmgn_mock):
    payload, status = coin_wallet.verify_holders_onchain(
        CA, "ETHEREUM", [W_HOLDING, W_HOLDING.lower(), "", None])
    assert status == 200
    assert payload["checked"] == 1
    assert list(payload["results"]) == [W_HOLDING.lower()]


def test_verify_caps_wallet_count(gmgn_mock):
    many = [f"0x{i:040x}" for i in range(1, 25)]
    payload, status = coin_wallet.verify_holders_onchain(
        CA, "ETHEREUM", many, max_wallets=10)
    assert status == 200
    assert payload["checked"] == 10
    assert payload["requested"] == 24


def test_verify_rejects_bad_inputs(monkeypatch):
    payload, status = coin_wallet.verify_holders_onchain("not-a-ca", "ETHEREUM", [W_GONE])
    assert status == 400

    monkeypatch.setattr(gmgn_client, "available", lambda: True)
    payload, status = coin_wallet.verify_holders_onchain(CA, "TRON", [W_GONE])
    assert status == 400 and "不支援" in payload["error"]

    monkeypatch.setattr(gmgn_client, "available", lambda: False)
    payload, status = coin_wallet.verify_holders_onchain(CA, "ETHEREUM", [W_GONE])
    assert status == 503
