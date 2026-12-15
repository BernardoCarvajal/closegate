"""Regression tests for USD materiality and entry-specific FX failures."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from closegate_engine.domain.models import Actor, ActorKind, EntryState, MatchType
from closegate_engine.engine.policy import Action, RequireHumanApproval
from closegate_engine.engine.policy_clauses import PolicyReason
from closegate_engine.store import db
from closegate_policy.fx import FixedRateAdapter, FxRate, FxRateError

ENGINE = Actor(id="engine:test", kind=ActorKind.ENGINE, display_name="Test engine")
HUMAN = Actor(id="human:preparer", kind=ActorKind.HUMAN, display_name="Preparer")


def _pair(settings, currency, gl, sl):
    cx = db.connect(settings.db_path)
    try:
        with db.tx(cx):
            for side, amount in [("GL", gl), ("SL", sl)]:
                cx.execute(
                    """INSERT INTO entries
                       (entry_id, side, account_code, account_name, amount, currency, reference, ts)
                       VALUES (?, ?, '1010', 'Cash', ?, ?, ?, '2025-04-15T12:00:00+00:00')""",
                    (f"{side}-{currency}", side, amount, currency, f"test-{currency}"),
                )
    finally:
        cx.close()


def test_kwd_proposal_exceeds_materiality(service):
    _pair(service.settings, "KWD", "9000", "9000")
    service.fx = FixedRateAdapter.from_pair_strings({"KWD:USD": "3.25"})
    result = service.propose_match("GL-KWD", ["SL-KWD"], MatchType.EXACT, HUMAN)
    assert result.match.amount_usd == Decimal("29250")
    decision = service.policy.gate(Action.CONFIRM, result.match, ENGINE, {"1010"}, None)
    assert isinstance(decision, RequireHumanApproval)
    assert decision.clause.reason == PolicyReason.MATERIALITY_OVER_THRESHOLD


def test_currency_precision_and_conversion(service):
    service.fx = FixedRateAdapter.from_pair_strings(
        {"EUR:USD": "1.10", "KWD:USD": "3.25", "GBP:USD": "1.25", "JPY:USD": "0.007"}
    )
    _pair(service.settings, "KWD", "100.001", "100.004")
    _pair(service.settings, "GBP", "100", "100")
    _pair(service.settings, "JPY", "100", "100.4")
    result = service.run_recon_pass(ENGINE)
    matches = {m.gl_entry_id: m for m in result.matches_proposed}
    assert matches["GL-GBP"].amount_usd == Decimal("125")
    assert matches["GL-JPY"].match_type == MatchType.EXACT
    assert matches["GL-JPY"].amount_usd == Decimal("0.7")
    assert all(
        m.match_type != MatchType.EXACT
        for m in result.matches_proposed
        if m.gl_entry_id == "GL-KWD"
    )


def _assert_flagged(settings, currency):
    cx = db.connect(settings.db_path)
    try:
        row = cx.execute(
            "SELECT after_state, rationale FROM audit_events WHERE entry_id=? AND event_type='ENTRY_FLAGGED'",
            (f"GL-{currency}",),
        ).fetchone()
        assert row["after_state"] == "EXCEPTION"
        assert f"{currency}:USD" in row["rationale"]
        assert "human" in row["rationale"].lower()
    finally:
        cx.close()


def test_missing_rates_isolate_entries_and_record_reason(service):
    service.fx = FixedRateAdapter.from_pair_strings({"EUR:USD": "1.10"})
    for currency in ("GBP", "JPY", "USD", "EUR"):
        _pair(service.settings, currency, "100", "100")
    result = service.run_recon_pass(ENGINE)
    matched = {m.gl_entry_id for m in result.matches_proposed}
    assert {"GL-USD", "GL-EUR"} <= matched
    for currency in ("GBP", "JPY"):
        entry_id = f"GL-{currency}"
        assert entry_id not in matched
        assert f"{currency}:USD" in result.fx_errors[entry_id]
        assert any(
            e.entry_id == entry_id and e.state == EntryState.EXCEPTION for e in result.exceptions
        )
        _assert_flagged(service.settings, currency)


def test_missing_rate_manual_proposal_commits_exception(service):
    _pair(service.settings, "KWD", "9000", "9000")
    service.fx = FixedRateAdapter()
    with pytest.raises(FxRateError, match="KWD:USD"):
        service.propose_match("GL-KWD", ["SL-KWD"], MatchType.EXACT, HUMAN)
    _assert_flagged(service.settings, "KWD")


def test_stale_quote_cannot_auto_confirm(service):
    class StaleAdapter(FixedRateAdapter):
        def get_rate(self, from_currency, to_currency, as_of):
            if from_currency == "GBP":
                assert as_of == date(2025, 4, 15)
                return FxRate("GBP", "USD", Decimal("1.25"), as_of - timedelta(days=5), self.name)
            return super().get_rate(from_currency, to_currency, as_of)

    service.fx = StaleAdapter.from_pair_strings({"EUR:USD": "1.10"})
    _pair(service.settings, "GBP", "100", "100")
    result = service.run_recon_pass(ENGINE)
    assert "stale" in result.fx_errors["GL-GBP"]
    assert all(m.gl_entry_id != "GL-GBP" for m in result.matches_proposed)
    _assert_flagged(service.settings, "GBP")


@pytest.mark.parametrize("rate", ["0", "-1", "NaN", "Infinity"])
def test_invalid_rate_requires_review(service, rate):
    service.fx = FixedRateAdapter.from_pair_strings({"GBP:USD": rate, "EUR:USD": "1.10"})
    _pair(service.settings, "GBP", "100", "100")
    result = service.run_recon_pass(ENGINE)
    assert "invalid rate" in result.fx_errors["GL-GBP"]
    _assert_flagged(service.settings, "GBP")


def test_configured_adapter_is_used_by_service(seeded_db, spec, monkeypatch):
    from closegate_engine.engine.service import ReconciliationService
    from closegate_policy import fx

    rates = FixedRateAdapter.from_pair_strings({"GBP:USD": "1.25"})
    monkeypatch.setitem(fx._REGISTRY, "fixed", rates)
    seeded_db.fixed_fx_eur_usd = Decimal("1.17")
    service = ReconciliationService(seeded_db, spec)
    _pair(seeded_db, "GBP", "100", "100")
    _pair(seeded_db, "EUR", "100", "100")
    result = service.run_recon_pass(ENGINE)
    amounts = {m.gl_entry_id: m.amount_usd for m in result.matches_proposed}
    assert amounts["GL-GBP"] == Decimal("125")
    assert amounts["GL-EUR"] == Decimal("117")
    assert ("EUR", "USD") not in rates.rates
