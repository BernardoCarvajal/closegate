"""Tests for the M2.5 anomaly detector."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from closegate_policy.anomalies import (
    AnomalySeverity,
    DetectorContext,
    EntrySnapshot,
    detect_all,
    detect_duplicate_references,
    detect_round_fat_finger,
    detect_sensitive_account_postings,
    register_detector,
    registered_detectors,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _entry(
    *,
    entry_id: str = "E-001",
    side: str = "GL",
    account_code: str = "1110",
    amount: str = "100.00",
    currency: str = "USD",
    reference: str | None = None,
    counterparty: str | None = None,
    ts: datetime | None = None,
    state: str = "UNMATCHED",
) -> EntrySnapshot:
    return EntrySnapshot(
        entry_id=entry_id,
        side=side,
        account_code=account_code,
        amount=Decimal(amount),
        currency=currency,
        reference=reference,
        counterparty=counterparty,
        ts=ts or datetime(2026, 5, 15, tzinfo=UTC),
        state=state,
    )


def _ctx(
    *,
    threshold: str = "10000",
    sensitive_accounts: list[str] | None = None,
    lookback_days: int = 30,
) -> DetectorContext:
    return DetectorContext(
        materiality_threshold=Decimal(threshold),
        sensitive_accounts=frozenset(sensitive_accounts or []),
        duplicate_lookback=timedelta(days=lookback_days),
    )


# ---------------------------------------------------------------------------
# Built-in detector chain
# ---------------------------------------------------------------------------


def test_built_in_detectors_are_registered():
    chain = registered_detectors()
    assert detect_duplicate_references in chain
    assert detect_sensitive_account_postings in chain
    assert detect_round_fat_finger in chain


# ---------------------------------------------------------------------------
# Duplicate references
# ---------------------------------------------------------------------------


def test_duplicate_reference_emits_one_signal_per_group():
    entries = [
        _entry(entry_id="E-1", reference="INV-100"),
        _entry(entry_id="E-2", reference="INV-100"),
        _entry(entry_id="E-3", reference="INV-200"),
    ]
    out = detect_duplicate_references(entries, _ctx())
    assert len(out) == 1
    s = out[0]
    assert s.signal == "DUPLICATE_REFERENCE"
    assert set(s.linked_entry_ids) == {"E-1", "E-2"}


def test_duplicate_reference_high_severity_when_all_unmatched():
    entries = [
        _entry(entry_id="E-1", reference="INV-100", state="UNMATCHED"),
        _entry(entry_id="E-2", reference="INV-100", state="UNMATCHED"),
    ]
    out = detect_duplicate_references(entries, _ctx())
    assert out[0].severity == AnomalySeverity.HIGH


def test_duplicate_reference_medium_when_at_least_one_resolved():
    entries = [
        _entry(entry_id="E-1", reference="INV-100", state="CONFIRMED"),
        _entry(entry_id="E-2", reference="INV-100", state="UNMATCHED"),
    ]
    out = detect_duplicate_references(entries, _ctx())
    assert out[0].severity == AnomalySeverity.MEDIUM


def test_duplicate_reference_explanation_is_verbatim_and_specific():
    entries = [
        _entry(entry_id="E-1", reference="INV-100"),
        _entry(entry_id="E-2", reference="INV-100"),
    ]
    out = detect_duplicate_references(entries, _ctx(lookback_days=7))
    assert "INV-100" in out[0].explanation
    assert "1110" in out[0].explanation
    assert "7 days" in out[0].explanation
    assert "double-billing" in out[0].explanation.lower()


def test_duplicate_reference_ignores_missing_reference():
    entries = [
        _entry(entry_id="E-1", reference=None),
        _entry(entry_id="E-2", reference=None),
    ]
    assert detect_duplicate_references(entries, _ctx()) == []


def test_duplicate_reference_distinct_accounts_no_signal():
    """Same reference on different accounts is not a duplicate."""
    entries = [
        _entry(entry_id="E-1", account_code="1110", reference="INV-100"),
        _entry(entry_id="E-2", account_code="2010", reference="INV-100"),
    ]
    assert detect_duplicate_references(entries, _ctx()) == []


def test_duplicate_reference_outside_lookback_ignored():
    entries = [
        _entry(entry_id="E-1", reference="INV-100", ts=datetime(2026, 4, 1, tzinfo=UTC)),
        _entry(entry_id="E-2", reference="INV-100", ts=datetime(2026, 5, 15, tzinfo=UTC)),
    ]
    # Lookback 7 days — E-1 is 44 days before E-2; filtered out.
    out = detect_duplicate_references(entries, _ctx(lookback_days=7))
    assert out == []


# ---------------------------------------------------------------------------
# Sensitive-account postings
# ---------------------------------------------------------------------------


def test_sensitive_account_only_emits_for_listed_accounts():
    entries = [
        _entry(entry_id="E-1", account_code="1030"),
        _entry(entry_id="E-2", account_code="1110"),
    ]
    out = detect_sensitive_account_postings(
        entries,
        _ctx(sensitive_accounts=["1030"]),
    )
    assert len(out) == 1
    assert out[0].linked_entry_ids == ["E-1"]


def test_sensitive_account_signal_is_high_severity():
    entries = [_entry(entry_id="E-1", account_code="1030")]
    out = detect_sensitive_account_postings(
        entries,
        _ctx(sensitive_accounts=["1030"]),
    )
    assert out[0].severity == AnomalySeverity.HIGH


def test_sensitive_account_no_op_without_config():
    """No sensitive accounts configured → no signals (cleanly)."""
    entries = [_entry(entry_id="E-1", account_code="1030")]
    out = detect_sensitive_account_postings(entries, _ctx())
    assert out == []


def test_sensitive_account_resolved_entries_not_flagged():
    """An entry that's already CONFIRMED isn't a signal."""
    entries = [
        _entry(entry_id="E-1", account_code="1030", state="CONFIRMED"),
        _entry(entry_id="E-2", account_code="1030", state="UNMATCHED"),
    ]
    out = detect_sensitive_account_postings(
        entries,
        _ctx(sensitive_accounts=["1030"]),
    )
    assert [s.linked_entry_ids[0] for s in out] == ["E-2"]


# ---------------------------------------------------------------------------
# Fat-finger near materiality
# ---------------------------------------------------------------------------


def test_fat_finger_catches_amount_just_below_threshold():
    entries = [_entry(entry_id="E-1", amount="9950.00")]
    out = detect_round_fat_finger(entries, _ctx(threshold="10000"))
    assert len(out) == 1
    assert out[0].signal == "ROUND_FAT_FINGER"
    assert out[0].severity == AnomalySeverity.MEDIUM


@pytest.mark.parametrize("currency", ["EUR", "USD"])
def test_fat_finger_explanation_uses_entry_currency(currency):
    entry = _entry(amount="9950.00", currency=currency)
    (signal,) = detect_round_fat_finger([entry], _ctx(threshold="10000"))

    assert f"9950.00 {currency}" in signal.explanation
    assert "materiality threshold of 10000." in signal.explanation
    assert "$" not in signal.explanation


def test_fat_finger_ignores_above_threshold():
    entries = [_entry(entry_id="E-1", amount="10500.00")]
    assert detect_round_fat_finger(entries, _ctx(threshold="10000")) == []


def test_fat_finger_ignores_far_below_threshold():
    entries = [_entry(entry_id="E-1", amount="8500.00")]
    assert detect_round_fat_finger(entries, _ctx(threshold="10000")) == []


def test_fat_finger_handles_negative_amounts():
    """Sign-neutral (credits + debits) — magnitude matters, not direction."""
    entries = [_entry(entry_id="E-1", amount="-9950.00")]
    out = detect_round_fat_finger(entries, _ctx(threshold="10000"))
    assert len(out) == 1


def test_fat_finger_no_op_when_threshold_is_zero():
    entries = [_entry(entry_id="E-1", amount="9.99")]
    assert detect_round_fat_finger(entries, _ctx(threshold="0")) == []


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def test_detect_all_runs_every_registered_detector():
    entries = [
        _entry(entry_id="E-1", reference="INV-100"),
        _entry(entry_id="E-2", reference="INV-100"),
        _entry(entry_id="E-3", account_code="1030", state="UNMATCHED"),
        _entry(entry_id="E-4", amount="9950.00"),
    ]
    out = detect_all(entries, _ctx(sensitive_accounts=["1030"]))
    signals = {s.signal for s in out}
    assert {"DUPLICATE_REFERENCE", "SENSITIVE_ACCOUNT_POSTING", "ROUND_FAT_FINGER"} <= signals


def test_detect_all_sorts_high_severity_first():
    entries = [
        _entry(entry_id="E-1", amount="9950.00"),  # MEDIUM
        _entry(entry_id="E-2", account_code="1030", state="UNMATCHED"),  # HIGH
    ]
    out = detect_all(entries, _ctx(sensitive_accounts=["1030"]))
    assert out[0].severity == AnomalySeverity.HIGH
    assert out[-1].severity == AnomalySeverity.MEDIUM


# ---------------------------------------------------------------------------
# Wire-format
# ---------------------------------------------------------------------------


def test_signal_to_dict_is_json_safe():
    entries = [
        _entry(entry_id="E-1", amount="9950.00"),
    ]
    out = detect_round_fat_finger(entries, _ctx(threshold="10000"))
    payload = out[0].to_dict()
    import json

    rendered = json.dumps(payload)  # must not raise
    assert "9950" in rendered
    assert payload["severity"] == "MEDIUM"


# ---------------------------------------------------------------------------
# Registry extension
# ---------------------------------------------------------------------------


def test_register_custom_detector_runs_in_detect_all():
    initial_count = len(registered_detectors())

    def _always_finds(entries, ctx):
        return [
            __import__("closegate_policy.anomalies", fromlist=["AnomalySignal"]).AnomalySignal(
                signal="TEST_FOUND",
                severity=AnomalySeverity.LOW,
                explanation="test",
            )
        ]

    register_detector(_always_finds)
    try:
        out = detect_all([_entry()], _ctx())
        assert any(s.signal == "TEST_FOUND" for s in out)
    finally:
        # Pop the test detector so it doesn't leak.
        from closegate_policy import anomalies as _m

        _m._DETECTORS.pop()
        assert len(registered_detectors()) == initial_count
