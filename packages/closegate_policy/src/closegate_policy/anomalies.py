"""Anomaly detection for reconciliation entries (M2.5).

A pure, dependency-free module that scans a collection of GL/SL entries
and produces a list of :class:`AnomalySignal` records. Each signal
carries a **verbatim explanation** the UI quotes back to the operator
(same discipline as the policy gate's `rule_text`) — never a
maintainer-mode error string.

The detector ships with three signal types out of the box. Adopters
extend by registering more via :func:`register_detector`. Every
detector returns 0 or more signals for a given input bundle.

Signals shipped (alpha):

- ``DUPLICATE_REFERENCE`` — same ``reference`` posted to the same
  account_code more than once within the lookback window. The most
  common AP-fraud signal (vendor sends the same invoice twice).
- ``SENSITIVE_ACCOUNT_POSTING`` — any UNMATCHED or PROPOSED_MATCH
  entry on an account flagged as forced-HITL by policy.
- ``ROUND_FAT_FINGER`` — amounts within a small percentage of a round
  power of ten near the materiality threshold (e.g. $9,995 — just
  below a $10k threshold). Often a fat-finger or a deliberate
  threshold-evasion attempt.

This module is **pure** — it does not read the database directly. The
caller fetches the entries (or AP records) and hands them in. That
keeps the detector cheaply testable + lets the same logic run inside
an MCP resource, an evaluator, or a future sweeper.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

# ---------------------------------------------------------------------------
# Public model
# ---------------------------------------------------------------------------


class AnomalySeverity(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


@dataclass(frozen=True)
class AnomalySignal:
    """One detected anomaly.

    ``explanation`` is the **verbatim** human-readable string surfaced
    by the UI / agent. Treat it like a policy gate ``rule_text``: the
    operator quotes it; we never edit it post-hoc.
    """

    signal: str  # e.g. "DUPLICATE_REFERENCE"
    severity: AnomalySeverity
    explanation: str
    linked_entry_ids: list[str] = field(default_factory=list)
    linked_account_codes: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal": self.signal,
            "severity": self.severity.value,
            "explanation": self.explanation,
            "linked_entry_ids": list(self.linked_entry_ids),
            "linked_account_codes": list(self.linked_account_codes),
            "evidence": dict(self.evidence),
        }


# ---------------------------------------------------------------------------
# Input shape — keeps the detector decoupled from engine models.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntrySnapshot:
    """The minimal entry shape the detectors need.

    Built from `domain.models.Entry` in the engine adapter; never
    contains engine-internal fields like ``state.value`` enums or
    SQLite row ids.
    """

    entry_id: str
    side: str  # 'GL' | 'SL'
    account_code: str
    amount: Decimal
    currency: str
    reference: str | None
    counterparty: str | None
    ts: datetime
    state: str  # 'UNMATCHED' | 'PROPOSED_MATCH' | ...


@dataclass(frozen=True)
class DetectorContext:
    """Shared knobs for every detector.

    ``materiality_threshold`` is the same number the gate uses; the
    fat-finger detector compares against it. ``sensitive_accounts`` is
    the set the policy gate forces to HITL — anything on those accounts
    sitting unmatched is itself a signal.
    """

    materiality_threshold: Decimal
    sensitive_accounts: frozenset[str] = frozenset()
    duplicate_lookback: timedelta = timedelta(days=30)


# ---------------------------------------------------------------------------
# Built-in detectors
# ---------------------------------------------------------------------------


Detector = Callable[[list[EntrySnapshot], DetectorContext], list[AnomalySignal]]


_DETECTORS: list[Detector] = []


def register_detector(detector: Detector) -> None:
    """Register a detector. First registered runs first."""
    _DETECTORS.append(detector)


def registered_detectors() -> list[Detector]:
    return list(_DETECTORS)


def detect_duplicate_references(
    entries: list[EntrySnapshot],
    ctx: DetectorContext,
) -> list[AnomalySignal]:
    """Same ``(account_code, reference)`` posted >1× within the lookback.

    Skips entries without a reference (a missing reference is its own
    finding, surfaced by adopter policy). The detector groups by
    ``(account_code, reference)`` and emits one signal per group with
    ≥2 entries.

    HIGH severity if every entry in the group is UNMATCHED (the duplicate
    has not been reconciled); MEDIUM otherwise.
    """
    groups: dict[tuple[str, str], list[EntrySnapshot]] = {}
    now = max((e.ts for e in entries), default=None)
    cutoff = now - ctx.duplicate_lookback if now is not None else None

    for e in entries:
        if not e.reference:
            continue
        if cutoff is not None and e.ts < cutoff:
            continue
        key = (e.account_code, e.reference)
        groups.setdefault(key, []).append(e)

    out: list[AnomalySignal] = []
    for (account, ref), group in groups.items():
        if len(group) < 2:
            continue
        all_unmatched = all(g.state == "UNMATCHED" for g in group)
        severity = AnomalySeverity.HIGH if all_unmatched else AnomalySeverity.MEDIUM
        ids_sorted = [g.entry_id for g in sorted(group, key=lambda g: g.ts)]
        amounts = [str(g.amount) for g in sorted(group, key=lambda g: g.ts)]
        out.append(
            AnomalySignal(
                signal="DUPLICATE_REFERENCE",
                severity=severity,
                explanation=(
                    f"Reference {ref!r} appears on {len(group)} entries on account "
                    f"{account} within the last {ctx.duplicate_lookback.days} days. "
                    f"Most common cause: vendor double-billing. Verify against the "
                    f"first instance before approving any subsequent posting."
                ),
                linked_entry_ids=ids_sorted,
                linked_account_codes=[account],
                evidence={
                    "account_code": account,
                    "reference": ref,
                    "entry_count": len(group),
                    "amounts": amounts,
                },
            )
        )
    return out


def detect_sensitive_account_postings(
    entries: list[EntrySnapshot],
    ctx: DetectorContext,
) -> list[AnomalySignal]:
    """Any unresolved entry on a sensitive account is a signal in its own right.

    Sensitive accounts (e.g. customer-funds segregation, intercompany)
    are forced-HITL by the policy gate. Surfacing them on the anomaly
    panel makes them prominent in the operator's queue, not just in
    the materiality-bucket sort.
    """
    if not ctx.sensitive_accounts:
        return []
    out: list[AnomalySignal] = []
    for e in entries:
        if e.account_code not in ctx.sensitive_accounts:
            continue
        if e.state not in ("UNMATCHED", "PROPOSED_MATCH", "EXCEPTION"):
            continue
        out.append(
            AnomalySignal(
                signal="SENSITIVE_ACCOUNT_POSTING",
                severity=AnomalySeverity.HIGH,
                explanation=(
                    f"Entry on sensitive account {e.account_code} is in state "
                    f"{e.state}. Sensitive-account postings are forced-HITL per "
                    f"policy.yaml — confirm out-of-band before approving."
                ),
                linked_entry_ids=[e.entry_id],
                linked_account_codes=[e.account_code],
                evidence={
                    "account_code": e.account_code,
                    "amount": str(e.amount),
                    "currency": e.currency,
                    "state": e.state,
                },
            )
        )
    return out


def detect_round_fat_finger(
    entries: list[EntrySnapshot],
    ctx: DetectorContext,
) -> list[AnomalySignal]:
    """Amounts within 1% of the materiality threshold, just under it.

    Catches both fat-finger errors ($9,995 typed for $9,950) and
    deliberate threshold evasion (the classic "stay under the auto-
    approve ceiling" pattern). 1% window on the low side only —
    above-threshold amounts already route to HITL.
    """
    threshold = ctx.materiality_threshold
    if threshold <= 0:
        return []
    lower = threshold * Decimal("0.99")

    out: list[AnomalySignal] = []
    for e in entries:
        amt = abs(e.amount)
        if lower <= amt < threshold:
            out.append(
                AnomalySignal(
                    signal="ROUND_FAT_FINGER",
                    severity=AnomalySeverity.MEDIUM,
                    explanation=(
                        f"Amount {amt} {e.currency} is within 1% of the materiality "
                        f"threshold of {threshold}. Fat-finger errors and "
                        f"deliberate threshold-evasion both look like this — "
                        f"confirm the amount with the source document."
                    ),
                    linked_entry_ids=[e.entry_id],
                    linked_account_codes=[e.account_code],
                    evidence={
                        "amount": str(amt),
                        "threshold": str(threshold),
                        "gap_pct": float(((threshold - amt) / threshold) * 100),
                    },
                )
            )
    return out


# Register the built-ins. Adopters can register more by importing this module
# and calling :func:`register_detector` from their own bootstrap.
register_detector(detect_duplicate_references)
register_detector(detect_sensitive_account_postings)
register_detector(detect_round_fat_finger)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def detect_all(
    entries: Iterable[EntrySnapshot],
    ctx: DetectorContext,
) -> list[AnomalySignal]:
    """Run every registered detector; return signals sorted by severity desc."""
    snaps = list(entries)
    found: list[AnomalySignal] = []
    for det in _DETECTORS:
        found.extend(det(snaps, ctx))

    order = {
        AnomalySeverity.HIGH: 0,
        AnomalySeverity.MEDIUM: 1,
        AnomalySeverity.LOW: 2,
    }
    return sorted(found, key=lambda s: (order[s.severity], s.signal))
