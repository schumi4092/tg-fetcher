"""Unit test for wallet cost-basis computation (coin-page holder view)."""

from routes.coin_wallet import _wallet_cost_basis


class _Ev:
    def __init__(self, usd, price, mc):
        self.usd_value = usd
        self.price_usd = price
        self.mc_usd = mc


def test_cost_basis_avg_price_and_mc():
    # $100 @ $0.001 → 100k tokens ; $300 @ $0.003 → 100k tokens
    buys = [_Ev(100, 0.001, 1_000_000), _Ev(300, 0.003, 3_000_000)]
    price, mc = _wallet_cost_basis(buys)
    # total $400 / 200k tokens = $0.002 / token
    assert abs(price - 0.002) < 1e-9
    # USD-weighted MC: (1M*100 + 3M*300) / 400 = 2.5M
    assert abs(mc - 2_500_000) < 1


def test_cost_basis_missing_fields_are_zero():
    price, mc = _wallet_cost_basis([_Ev(50, 0, 0)])
    assert price == 0.0 and mc == 0.0


def test_cost_basis_partial_price_only():
    # one buy has price but no mc, the other has mc but no price
    buys = [_Ev(100, 0.002, 0), _Ev(100, 0, 5_000_000)]
    price, mc = _wallet_cost_basis(buys)
    assert abs(price - 0.002) < 1e-9        # only the priced buy counts
    assert abs(mc - 5_000_000) < 1          # only the mc buy counts


def test_cost_basis_no_buys():
    assert _wallet_cost_basis([]) == (0.0, 0.0)
