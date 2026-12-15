"""Matcher protocol and shared helpers.

All amounts are Decimal end-to-end. FX conversion happens via Decimal math
to preserve precision; rounding to currency precision is a presentation
concern handled by the MCP layer at the boundary.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from closegate_policy.fx import FixedRateAdapter, FxRateAdapter, FxRateError, get_fx_adapter

from closegate_engine.config import MatchingSpec
from closegate_engine.domain.models import Entry, MatchProposal


class Matcher(Protocol):
    """A matcher proposes candidate matches for unmatched GL entries.

    Matchers are stateless and consume only their inputs. The pipeline (in
    pipeline.py) coordinates them in priority order and ensures each SL entry
    is consumed by at most one match.
    """

    name: str

    def candidates(
        self,
        gl_entries: list[Entry],
        sl_entries: list[Entry],
        spec: MatchingSpec,
        *,
        usd_amounts: dict[str, Decimal] | None = None,
    ) -> list[MatchProposal]: ...


def reporting_adapter(fx_eur_usd: Decimal, name: str = "fixed") -> FxRateAdapter:
    """Keep the demo EUR pair unless the configured table overrides it."""
    adapter = get_fx_adapter(None if name == "fixed" else name)
    if type(adapter) is not FixedRateAdapter:
        return adapter
    if ("EUR", "USD") in adapter.rates or ("USD", "EUR") in adapter.rates:
        return adapter
    default = FixedRateAdapter.from_pair_strings({"EUR:USD": fx_eur_usd})
    default.rates.update(adapter.rates)
    return default


def reporting_amount(entry: Entry, fx: FxRateAdapter) -> Decimal:
    """Convert at the entry date; never substitute par for an unavailable quote."""
    if entry.currency == "USD":
        return entry.amount
    as_of = entry.ts.date()
    pair = f"{entry.currency}:USD"
    try:
        quote = fx.get_rate(entry.currency, "USD", as_of)
        if (quote.from_currency, quote.to_currency) != (entry.currency, "USD"):
            raise FxRateError("wrong currency pair")
        if not quote.rate.is_finite() or quote.rate <= 0:
            raise FxRateError("invalid rate")
        if not 0 <= (as_of - quote.as_of).days <= getattr(fx, "max_gap_days", 4):
            raise FxRateError(f"stale or future quote dated {quote.as_of}")
    except (FxRateError, ArithmeticError, NotImplementedError) as exc:
        raise FxRateError(f"{pair} on {as_of} requires human review: {exc}") from exc
    return entry.amount * quote.rate


def match_amount_usd(
    entry: Entry, usd_amounts: dict[str, Decimal] | None, fx_eur_usd: Decimal
) -> Decimal:
    """Reuse the pipeline valuation or price a standalone matcher call."""
    if usd_amounts is not None:
        return usd_amounts[entry.entry_id]
    return reporting_amount(entry, reporting_adapter(fx_eur_usd))
