"""Multi-to-one matcher: N SL entries summing to one GL entry.

Match criterion (from spec):
  "Multiple SL entries sum to one GL entry (or vice versa) with matching
   account and reference prefix. Tolerance on sum: $1.00."

We group SL entries by (account_code, currency, reference_prefix) and check
whether the sum across the group matches a GL entry whose reference equals
that prefix. The reference-prefix derivation uses rsplit('-', 1)[0] which
turns 'REF-BATCH-001-PART1' → 'REF-BATCH-001' and matches the GL's
reference for batch entries (e.g. GL-2025-04-BATCH-001 has reference
REF-BATCH-001).
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal

from closegate_engine.config import MatchingSpec
from closegate_engine.domain.models import Entry, MatchProposal, MatchType
from closegate_engine.engine.matchers.base import match_amount_usd

_FOUR_DP = Decimal("0.0001")
_ONE = Decimal(1)
_THREE_TENTHS = Decimal("0.3")
_TINY = Decimal("0.000000001")


def _ref_prefix(reference: str | None) -> str | None:
    if not reference or "-" not in reference:
        return None
    return reference.rsplit("-", 1)[0]


class MultiToOneMatcher:
    name = "multi_to_one"

    def candidates(
        self,
        gl_entries: list[Entry],
        sl_entries: list[Entry],
        spec: MatchingSpec,
        fx_eur_usd: Decimal = Decimal("1.10"),
        *,
        usd_amounts: dict[str, Decimal] | None = None,
    ) -> list[MatchProposal]:
        groups: dict[tuple[str, str, str], list[Entry]] = {}
        for sl in sl_entries:
            prefix = _ref_prefix(sl.reference)
            if prefix is None:
                continue
            groups.setdefault((sl.account_code, sl.currency, prefix), []).append(sl)

        tol: Decimal = spec.multi_sum_tolerance_usd
        proposals: list[MatchProposal] = []
        consumed_sl: set[str] = set()
        for gl in gl_entries:
            if not gl.reference:
                continue
            key = (gl.account_code, gl.currency, gl.reference)
            group = groups.get(key)
            if not group:
                continue
            available = [sl for sl in group if sl.entry_id not in consumed_sl]
            if len(available) < 2:
                # Multi-to-one requires more than one SL to be meaningful;
                # singletons are handled by exact/fuzzy.
                continue
            # Sum is Decimal because all amounts are Decimal; start arg is required
            # to avoid sum() defaulting to int(0).
            sl_sum: Decimal = sum((sl.amount for sl in available), Decimal(0))
            diff = gl.amount - sl_sum
            if abs(diff) <= tol:
                proposals.append(
                    MatchProposal(
                        gl_entry_id=gl.entry_id,
                        sl_entry_ids=[sl.entry_id for sl in available],
                        match_type=MatchType.MULTI_TO_ONE,
                        amount_usd=match_amount_usd(gl, usd_amounts, fx_eur_usd),
                        amount_diff=diff.quantize(_FOUR_DP, rounding=ROUND_HALF_EVEN),
                        confidence=_ONE - (abs(diff) / max(tol, _TINY)) * _THREE_TENTHS,
                    )
                )
                consumed_sl.update(sl.entry_id for sl in available)
        return proposals
