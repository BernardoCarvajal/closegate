"""Exact matcher: same (account_code, currency, amount, reference). $0 tolerance.

Normalize amounts at the registered currency precision.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal

from closegate_policy.currencies import lookup

from closegate_engine.config import MatchingSpec
from closegate_engine.domain.models import Entry, MatchProposal, MatchType
from closegate_engine.engine.matchers.base import match_amount_usd


def _key_amount(entry: Entry) -> Decimal:
    unit = Decimal(1).scaleb(-lookup(entry.currency).exponent)
    return entry.amount.quantize(unit, rounding=ROUND_HALF_EVEN)


class ExactMatcher:
    name = "exact_match"

    def candidates(
        self,
        gl_entries: list[Entry],
        sl_entries: list[Entry],
        spec: MatchingSpec,
        fx_eur_usd: Decimal = Decimal("1.10"),
        *,
        usd_amounts: dict[str, Decimal] | None = None,
    ) -> list[MatchProposal]:
        sl_index: dict[tuple, list[Entry]] = {}
        for sl in sl_entries:
            key = (sl.account_code, sl.currency, _key_amount(sl), sl.reference)
            sl_index.setdefault(key, []).append(sl)

        proposals: list[MatchProposal] = []
        consumed_sl: set[str] = set()
        for gl in gl_entries:
            key = (gl.account_code, gl.currency, _key_amount(gl), gl.reference)
            for sl in sl_index.get(key, []):
                if sl.entry_id in consumed_sl:
                    continue
                proposals.append(
                    MatchProposal(
                        gl_entry_id=gl.entry_id,
                        sl_entry_ids=[sl.entry_id],
                        match_type=MatchType.EXACT,
                        amount_usd=match_amount_usd(gl, usd_amounts, fx_eur_usd),
                        amount_diff=Decimal(0),
                        confidence=Decimal(1),
                    )
                )
                consumed_sl.add(sl.entry_id)
                break  # One SL per GL is enough for exact.
        return proposals
