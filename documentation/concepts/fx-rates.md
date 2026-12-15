---
title: FX rates — closegate's extensible adapter pattern
description: How closegate handles foreign-exchange conversion via a Protocol + registry pattern. Default fixed-table, live ECB feed, paid OXR scaffold; adopters extend.
---

# FX rates

<div class="answer-box" markdown>
**closegate handles FX conversion through an extensible adapter Protocol.**
Out of the box ship: a deterministic per-pair table (`FixedRateAdapter`,
default — best for tests + air-gapped pilots), the ECB's free daily
reference rates (`EcbDailyRatesAdapter` — best for most pilots), and a
scaffold for the openexchangerates.org paid API. Switch via the
`CLOSEGATE_FX_ADAPTER` env var; subclass `FxRateAdapter` for custom
sources (Bloomberg, Reuters, treasury-desk-managed rates).
</div>

## Why an adapter pattern

closegate's M0–M6 code carried a hardcoded `fixed_fx_eur_usd =
Decimal("1.10")` for the single EUR/USD pair. That worked for the
holdco demo seed but every real multi-jurisdiction deployment needs:

- Multi-pair (USD↔EUR↔GBP↔JPY↔INR↔AUD↔SGD↔CAD…)
- Configurable per deployment (some adopters can hit the open
  internet, some can't; some pay for a feed, some don't)
- Auditable rate source (the audit log records *which* source produced
  the conversion, with effective date)

A Protocol + registry pattern delivers all three, mirroring closegate's
established conventions for ingestion, auth, and calendar adapters.

## The Protocol

```python
class FxRateAdapter(Protocol):
    name: str
    def get_rate(self, from_currency: str, to_currency: str,
                 as_of: date) -> FxRate: ...
    def health(self) -> AdapterHealth: ...
```

Implementations return an `FxRate` carrying the rate, the effective
date, and the source name. That last field flows into the audit log so
auditors can reconstruct what rate source applied on what day.

## Shipped implementations

| Adapter | Source | Cost | Use case |
|---|---|---|---|
| `FixedRateAdapter` *(default)* | Per-pair table in `policy.yaml`'s `fx_rates:` block | $0, offline | Tests, eval, air-gapped, controller-managed-daily-rates pattern |
| `EcbDailyRatesAdapter` | [ECB daily reference rates](https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml) | $0 (public) | Most pilots — accurate, no API key, ~30 currencies |
| `OpenExchangeRatesAdapter` | openexchangerates.org | Paid | Real-time / historical rates with minute granularity |

For a weekend close, the ECB adapter uses the last rate published on or
before the closing date. For example, if Friday was a holiday, a Saturday
close can use Thursday's rate. The result records Thursday as the rate date.
Both currencies must have quotes for that day. A gap of more than four
calendar days raises an error by default.

Switch via env:

```sh
CLOSEGATE_FX_ADAPTER=fixed         # default
CLOSEGATE_FX_ADAPTER=ecb_daily     # live daily
CLOSEGATE_FX_ADAPTER=open_exchange_rates  # paid (scaffold; needs API key)
```

The default `FixedRateAdapter` starts with an empty rate table; engine
bootstrap calls `configure_fixed_rates(...)` after parsing
`policy.yaml`'s `fx_rates:` section.

## policy.yaml shape

```yaml
fx_rates:
  EUR:USD: "1.10"
  GBP:USD: "1.27"
  USD:JPY: "150.50"
  USD:INR: "83.20"
  USD:AUD: "1.52"
```

Inverse pairs derive automatically — listing `EUR:USD` makes `USD:EUR`
resolvable as `1 / 1.10`. Same-currency lookups return `1.0` without an
entry.

## Adopter extension

For sources we don't ship (Bloomberg, Reuters Eikon, your treasury
desk's rate publisher), subclass + register:

```python
from closegate_policy.fx import (
    FxRate, FxRateAdapter, AdapterHealth, register_fx_adapter,
)

class TreasuryDeskAdapter:
    name = "treasury_desk"

    def get_rate(self, from_currency, to_currency, as_of):
        # call your in-house pricing service
        rate = my_pricing_api.lookup(from_currency, to_currency, as_of)
        return FxRate(from_currency, to_currency, rate, as_of, self.name)

    def health(self):
        return AdapterHealth(name=self.name, healthy=True)

register_fx_adapter("treasury_desk", TreasuryDeskAdapter())
```

Then set `CLOSEGATE_FX_ADAPTER=treasury_desk`. The Protocol contract
(get_rate + health) is what's stable; everything inside is yours.

## Error handling

`FxRateError` is the canonical failure mode — unsupported pair, no
data for the requested date, upstream unreachable. The reconciliation
matcher catches it + routes the affected match to `EXCEPTION`, with
the failure rationale recorded in the audit log. Same for the AP
three-way matcher.

## Audit trail

Every FX conversion writes the source name + effective date into the
audit log's `payload_json`. Sample row:

```json
{
  "actor_id": "engine:v1",
  "event_type": "MATCH_CONFIRMED",
  "payload_json": {
    "match_id": "MATCH-42",
    "amount": "1000.00",
    "currency": "EUR",
    "amount_usd": "1100.00",
    "fx_rate": "1.10",
    "fx_source": "ecb_daily",
    "fx_as_of": "2026-05-22"
  }
}
```

That's the auditor's reproducibility chain: any historic decision can
be replayed with the same FX inputs.

## Related

- [Reference — FX adapters](../reference/fx-adapters.md) — every
  shipped adapter, every kwarg
- [Intercompany matching](intercompany-matching.md) — the companion
  M7 adapter; FX rates flow through IC pair amount-diff calculations
- [Multi-tz close overlap](multi-tz-close-overlap.md) — what happens
  when entities' close-cutoffs straddle UTC midnight
- Source: [`closegate_policy.fx`](https://github.com/esploro-group/closegate/blob/main/packages/closegate_policy/src/closegate_policy/fx.py)
