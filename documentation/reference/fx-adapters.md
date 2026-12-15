---
title: Reference — FX rate adapters
description: Protocol contract for `FxRateAdapter` plus the three shipped implementations (FixedRateAdapter, EcbDailyRatesAdapter, OpenExchangeRatesAdapter).
---

# Reference — FX rate adapters

This page documents the wire-level Protocol and the three shipped adapters.
For the architecture rationale see [Concepts — FX rates](../concepts/fx-rates.md).

## The Protocol

```python
class FxRateAdapter(Protocol):
    name: str

    def get_rate(
        self,
        from_currency: str,
        to_currency: str,
        as_of: date,
    ) -> Decimal: ...

    def health(self) -> AdapterHealth: ...
```

- `get_rate` returns the multiplier such that `amount_in_from * rate =
  amount_in_to`. The same-currency pair is always `Decimal("1")`.
- `health` is called by the workspace health endpoint to surface the
  adapter's state (last fetch time, cache status, error string if any).

Selection at runtime: `CLOSEGATE_FX_ADAPTER` env var. Default: `fixed`.

## `FixedRateAdapter` (default)

Reads from a `fx_rates:` block in `policy.yaml`. Deterministic + offline.

```yaml
fx_rates:
  - from: EUR
    to: USD
    rate: "1.0850"
  - from: GBP
    to: USD
    rate: "1.2700"
```

- **Use case:** Tests, demo, air-gapped pilots. Auditor-friendly.
- **Pros:** Reproducible. No network. No API key.
- **Cons:** Drift. The rate is "true" as of the policy.yaml commit;
  refresh by editing + committing.

## `EcbDailyRatesAdapter`

The first conversion loads the [ECB's 90-day history](https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml).
An earlier request loads the [full history](https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.xml).
The cache lasts 24 hours by default.

For a conversion, the adapter selects the latest publication on or before
`as_of`. Both legs of a cross rate come from that publication. The returned
`FxRate.as_of` records the publication date. A future request (UTC), a date
before the first publication, a missing currency, or a gap greater than
`max_gap_days` (default 4 calendar days) raises `FxRateError`. The same gap
limit applies if a refresh fails and the adapter uses its cached history.

- **Use case:** Live multi-currency without a paid API key. Public
  feed, no auth.
- **Pros:** Free. Bank-published. Reasonably stable schema.
- **Cons:** EUR-pivoted (every pair routes through EUR). One refresh
  per day. Best-effort only.

## `OpenExchangeRatesAdapter`

Scaffold for the paid openexchangerates.org API. Currently raises
`NotImplementedError` with a wiring guide; adopters subclass + add
their API key.

- **Use case:** Real-time rates for production multi-currency
  reconciliation at scale.
- **Pros:** All major + minor pairs. Sub-minute freshness.
- **Cons:** Paid. Requires `OPENEXCHANGERATES_APP_ID`.

## Source

[`closegate_policy.fx`](https://github.com/esploro-group/closegate/blob/main/packages/closegate_policy/src/closegate_policy/fx.py).
Tests: [`tests/test_fx_adapter.py`](https://github.com/esploro-group/closegate/blob/main/tests/test_fx_adapter.py).

## Writing your own

```python
from closegate_policy.fx import register_fx_adapter, FxRate

class MyAdapter:
    name = "my_adapter"
    def get_rate(self, from_currency, to_currency, as_of):
        # ... your logic
        return Decimal("1.0")
    def health(self):
        return AdapterHealth(ok=True, detail="fresh")

register_fx_adapter("my_adapter", MyAdapter())
# Then CLOSEGATE_FX_ADAPTER=my_adapter selects it.
```
