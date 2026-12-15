"""Fuzzy matcher: same (account_code, currency, reference); amount within tolerance.

Tolerance comes from MatchingSpec.fuzzy_amount_tolerance_usd and
fuzzy_amount_tolerance_pct (parsed from the strategy description). The actual
threshold is max($-tolerance, |amount| * %-tolerance). All Decimal.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal

from closegate_engine.config import MatchingSpec
from closegate_engine.domain.models import Entry, MatchProposal, MatchType
from closegate_engine.engine.matchers.base import match_amount_usd

_FOUR_DP = Decimal("0.0001")
_HALF = Decimal("0.5")
_ONE = Decimal(1)
# A safety floor for divide-by-zero on confidence math when dollar_tol == 0.
_TINY = Decimal("0.000000001")


class FuzzyMatcher:
    name = "fuzzy_match"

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
            key = (sl.account_code, sl.currency, sl.reference)
            sl_index.setdefault(key, []).append(sl)

        dollar_tol: Decimal = spec.fuzzy_amount_tolerance_usd
        pct_tol: Decimal = spec.fuzzy_amount_tolerance_pct
        proposals: list[MatchProposal] = []
        consumed_sl: set[str] = set()
        for gl in gl_entries:
            key = (gl.account_code, gl.currency, gl.reference)
            best: tuple[Entry, Decimal] | None = None
            for sl in sl_index.get(key, []):
                if sl.entry_id in consumed_sl:
                    continue
                diff = abs(gl.amount - sl.amount)
                # Spec: "Tolerance: $5.00 or 0.1%, whichever is greater"
                threshold = max(dollar_tol, abs(gl.amount) * pct_tol)
                if diff <= threshold:
                    if best is None or diff < best[1]:
                        best = (sl, diff)
            if best is not None:
                sl, diff = best
                # Confidence inversely proportional to diff over threshold.
                confidence = max(
                    _HALF,
                    _ONE - (diff / max(dollar_tol, _TINY)) * _HALF,
                )
                proposals.append(
                    MatchProposal(
                        gl_entry_id=gl.entry_id,
                        sl_entry_ids=[sl.entry_id],
                        match_type=MatchType.FUZZY,
                        amount_usd=match_amount_usd(gl, usd_amounts, fx_eur_usd),
                        amount_diff=(gl.amount - sl.amount).quantize(
                            _FOUR_DP, rounding=ROUND_HALF_EVEN
                        ),
                        confidence=confidence,
                    )
                )
                consumed_sl.add(sl.entry_id)
        return proposals
