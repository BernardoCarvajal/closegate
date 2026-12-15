"""closegate_policy.fx — FX adapter Protocol + implementations tests (M7 D)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from closegate_policy.clock import fake_now
from closegate_policy.fx import (
    AdapterHealth,
    EcbDailyRatesAdapter,
    FixedRateAdapter,
    FxRate,
    FxRateAdapter,
    FxRateError,
    OpenExchangeRatesAdapter,
    configure_fixed_rates,
    get_fx_adapter,
    register_fx_adapter,
)

# --- Protocol conformance ---------------------------------------------------


def test_fixed_adapter_satisfies_protocol():
    assert isinstance(FixedRateAdapter(), FxRateAdapter)


def test_ecb_adapter_satisfies_protocol():
    assert isinstance(EcbDailyRatesAdapter(), FxRateAdapter)


def test_oxr_adapter_satisfies_protocol():
    assert isinstance(OpenExchangeRatesAdapter(), FxRateAdapter)


# --- FixedRateAdapter -------------------------------------------------------


def test_fixed_same_currency_returns_one():
    a = FixedRateAdapter()
    rate = a.get_rate("USD", "USD", date(2026, 5, 22))
    assert rate.rate == Decimal("1")
    assert rate.source == "fixed"


def test_fixed_direct_pair_lookup():
    a = FixedRateAdapter(rates={("EUR", "USD"): Decimal("1.10")})
    rate = a.get_rate("EUR", "USD", date(2026, 5, 22))
    assert rate.rate == Decimal("1.10")


def test_fixed_inverse_pair_lookup():
    """USD→EUR derives from stored EUR→USD."""
    a = FixedRateAdapter(rates={("EUR", "USD"): Decimal("1.10")})
    rate = a.get_rate("USD", "EUR", date(2026, 5, 22))
    # 1 / 1.10
    assert rate.rate == Decimal("1") / Decimal("1.10")


def test_fixed_missing_pair_raises():
    a = FixedRateAdapter()
    with pytest.raises(FxRateError, match="no fixed FX rate"):
        a.get_rate("EUR", "JPY", date(2026, 5, 22))


def test_fixed_from_pair_strings_parses_policy_yaml_format():
    a = FixedRateAdapter.from_pair_strings(
        {
            "EUR:USD": "1.10",
            "GBP:USD": "1.27",
            "USD:JPY": "150.5",
        }
    )
    assert a.get_rate("EUR", "USD", date(2026, 5, 22)).rate == Decimal("1.10")
    assert a.get_rate("GBP", "USD", date(2026, 5, 22)).rate == Decimal("1.27")
    assert a.get_rate("USD", "JPY", date(2026, 5, 22)).rate == Decimal("150.5")


def test_fixed_from_pair_strings_rejects_bad_format():
    with pytest.raises(FxRateError, match="FROM:TO"):
        FixedRateAdapter.from_pair_strings({"badformat": "1.10"})


def test_fixed_case_insensitive():
    a = FixedRateAdapter(rates={("EUR", "USD"): Decimal("1.10")})
    rate = a.get_rate("eur", "usd", date(2026, 5, 22))
    assert rate.rate == Decimal("1.10")


def test_fixed_health_reports_pair_count():
    a = FixedRateAdapter(rates={("EUR", "USD"): Decimal("1.10")})
    h = a.health()
    assert h.healthy is True
    assert "1 pairs" in h.reason


# --- EcbDailyRatesAdapter ---------------------------------------------------


_FAKE_ECB_XML = """<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
                 xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
  <gesmes:subject>Reference rates</gesmes:subject>
  <gesmes:Sender>
    <gesmes:name>European Central Bank</gesmes:name>
  </gesmes:Sender>
  <Cube>
    <Cube time="2026-04-07">
      <Cube currency="USD" rate="1.0843"/>
      <Cube currency="JPY" rate="170.45"/>
    </Cube>
    <Cube time="2026-04-01">
      <Cube currency="USD" rate="1.10"/>
    </Cube>
    <Cube time="2026-04-02">
      <Cube currency="USD" rate="1.20"/>
      <Cube currency="GBP" rate="0.80"/>
    </Cube>
  </Cube>
</gesmes:Envelope>
"""


@pytest.fixture
def ecb_feed():
    # Synthetic quotes on either side of the 2026 Easter break, deliberately unsorted.
    with fake_now(datetime(2026, 4, 15, tzinfo=UTC)), patch("httpx.get") as get:
        get.return_value.text = _FAKE_ECB_XML
        yield get


def test_ecb_refresh_failure_still_enforces_gap(ecb_feed):
    adapter = EcbDailyRatesAdapter(ttl_seconds=0)
    adapter.get_rate("EUR", "USD", date(2026, 4, 7))
    ecb_feed.side_effect = OSError("network down")
    assert adapter.get_rate("EUR", "USD", date(2026, 4, 8)).as_of == date(2026, 4, 7)
    with pytest.raises(FxRateError, match="more than 4 days"):
        adapter.get_rate("EUR", "USD", date(2026, 4, 12))


@pytest.mark.parametrize("day", [2, 3, 4, 6])
def test_ecb_uses_last_publication_on_or_before_request(ecb_feed, day):
    rate = EcbDailyRatesAdapter().get_rate("EUR", "USD", date(2026, 4, day))
    assert rate.rate == Decimal("1.20")
    assert rate.as_of == date(2026, 4, 2)


def test_ecb_cross_rate_uses_one_publication(ecb_feed):
    adapter = EcbDailyRatesAdapter()
    rate = adapter.get_rate("GBP", "USD", date(2026, 4, 4))
    assert rate.rate == Decimal("1.5")
    assert rate.as_of == date(2026, 4, 2)
    assert adapter.get_rate("USD", "JPY", date(2026, 4, 7)).rate == Decimal("170.45") / Decimal(
        "1.0843"
    )
    with pytest.raises(FxRateError, match="does not publish"):
        adapter.get_rate("GBP", "USD", date(2026, 4, 1))
    assert ecb_feed.call_count == 1


def test_ecb_future_date_rejected_before_fetch(ecb_feed):
    with pytest.raises(FxRateError, match="future"):
        EcbDailyRatesAdapter().get_rate("EUR", "USD", date(2026, 4, 16))
    ecb_feed.assert_not_called()


def test_ecb_rejects_stale_publication(ecb_feed):
    with pytest.raises(FxRateError):
        EcbDailyRatesAdapter().get_rate("EUR", "USD", date(2026, 4, 12))
    with pytest.raises(FxRateError):
        EcbDailyRatesAdapter(max_gap_days=3).get_rate("EUR", "USD", date(2026, 4, 6))


def test_ecb_loads_full_history_only_for_older_dates(ecb_feed):
    adapter = EcbDailyRatesAdapter()
    older = _FAKE_ECB_XML.replace("2026-04-01", "2025-01-03")
    adapter.get_rate("EUR", "USD", date(2026, 4, 2))
    ecb_feed.return_value.text = older
    rate = adapter.get_rate("EUR", "USD", date(2025, 1, 4))
    assert rate.as_of == date(2025, 1, 3)
    assert adapter.get_rate("EUR", "USD", date(2026, 4, 2)).rate == Decimal("1.20")
    with pytest.raises(FxRateError):
        adapter.get_rate("EUR", "USD", date(1990, 1, 1))
    assert [call.args[0].split("/")[-1] for call in ecb_feed.call_args_list] == [
        "eurofxref-hist-90d.xml",
        "eurofxref-hist.xml",
    ]


def test_ecb_cold_cache_fetch_fails_propagates(ecb_feed):
    """First call with no cache + HTTP failure raises FxRateError."""
    a = EcbDailyRatesAdapter()
    ecb_feed.side_effect = OSError("network down")
    with pytest.raises(FxRateError, match="ECB feed unreachable"):
        a.get_rate("EUR", "USD", date(2026, 4, 7))


# --- OpenExchangeRatesAdapter (scaffold) -----------------------------------


def test_oxr_no_api_key_refuses(monkeypatch):
    monkeypatch.delenv("OPENEXCHANGERATES_APP_ID", raising=False)
    a = OpenExchangeRatesAdapter()
    with pytest.raises(FxRateError, match="not set"):
        a.get_rate("EUR", "USD", date(2026, 5, 22))


def test_oxr_with_api_key_raises_not_implemented(monkeypatch):
    monkeypatch.setenv("OPENEXCHANGERATES_APP_ID", "fake-key")
    a = OpenExchangeRatesAdapter()
    with pytest.raises(NotImplementedError, match="scaffold"):
        a.get_rate("EUR", "USD", date(2026, 5, 22))


# --- Registry --------------------------------------------------------------


def test_get_fx_adapter_default_is_fixed(monkeypatch):
    monkeypatch.delenv("CLOSEGATE_FX_ADAPTER", raising=False)
    a = get_fx_adapter()
    assert a.name == "fixed"


def test_get_fx_adapter_from_env(monkeypatch):
    monkeypatch.setenv("CLOSEGATE_FX_ADAPTER", "ecb_daily")
    a = get_fx_adapter()
    assert a.name == "ecb_daily"


def test_get_fx_adapter_unknown_raises():
    with pytest.raises(KeyError, match="Unknown FX adapter"):
        get_fx_adapter("not_real")


def test_configure_fixed_rates_registers_populated_adapter():
    adapter = configure_fixed_rates({"EUR:USD": "1.10", "GBP:USD": "1.27"})
    resolved = get_fx_adapter("fixed")
    assert resolved is adapter
    assert resolved.get_rate("EUR", "USD", date(2026, 5, 22)).rate == Decimal("1.10")


def test_register_custom_adapter_takes_effect():
    """Adopter pattern: subclass + register."""

    class CustomAdapter:
        name = "treasury_desk"

        def get_rate(self, from_currency, to_currency, as_of):
            return FxRate(from_currency, to_currency, Decimal("42"), as_of, self.name)

        def health(self):
            return AdapterHealth(name=self.name, healthy=True)

    register_fx_adapter("treasury_desk", CustomAdapter())
    a = get_fx_adapter("treasury_desk")
    assert a.name == "treasury_desk"
    assert a.get_rate("EUR", "USD", date(2026, 5, 22)).rate == Decimal("42")
