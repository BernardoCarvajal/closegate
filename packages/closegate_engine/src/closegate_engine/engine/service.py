"""ReconciliationService — the only public mutation API for the engine.

Every state-changing method follows the same pattern:
  1. Open a transaction (BEGIN IMMEDIATE).
  2. Load the relevant match/entries.
  3. Run the policy gate.
  4. Branch on the gate's Decision:
       Allow                  -> apply state change + write audit row
       RequireHumanApproval   -> write APPROVAL_REQUIRED audit row; return envelope
       Deny                   -> write POLICY_VIOLATION audit row; raise PolicyViolation
  5. Commit.

The MCP server, FastAPI agent, and eval harness all reach the engine through
this object. No other write path exists.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal

import ulid
from closegate_policy.fx import FxRateAdapter, FxRateError

from closegate_engine.config import EngineSettings, MatchingSpec
from closegate_engine.domain.errors import PolicyViolation
from closegate_engine.domain.models import (
    Actor,
    ActorKind,
    AuditEvent,
    Entry,
    EntrySide,
    EntryState,
    Match,
    MatchProposal,
    MatchSource,
    MatchState,
    MatchType,
)
from closegate_engine.engine.matchers.base import reporting_adapter, reporting_amount
from closegate_engine.engine.pipeline import run_pipeline
from closegate_engine.engine.policy import (
    Action,
    Allow,
    Deny,
    Policy,
    RequireHumanApproval,
)
from closegate_engine.engine.policy_clauses import PolicyClause, PolicyReason
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo, AuditRepo, EntryRepo, MatchRepo

_FOUR_DP = Decimal("0.0001")

# --- Result types --------------------------------------------------------------


@dataclass
class ProposeResult:
    match: Match
    requires_human_approval: bool = False
    clause: PolicyClause | None = None


@dataclass
class ConfirmResult:
    match: Match
    state: MatchState
    requires_human_approval: bool = False
    clause: PolicyClause | None = None


@dataclass
class RejectResult:
    match: Match


@dataclass
class ReconPassResult:
    matches_proposed: list[Match]
    auto_confirmed: list[Match]
    requires_approval: list[tuple[Match, PolicyClause]]
    exceptions: list[Entry]  # GL entries with no candidate match
    fx_errors: dict[str, str] = field(default_factory=dict)


# --- The service --------------------------------------------------------------


class ReconciliationService:
    """Public mutation API. Constructed from settings + parsed spec."""

    def __init__(
        self, settings: EngineSettings, spec: MatchingSpec, *, fx: FxRateAdapter | None = None
    ):
        self.settings = settings
        self.spec = spec
        self.policy = Policy(spec)
        self.fx = (
            fx
            if fx is not None
            else reporting_adapter(settings.fixed_fx_eur_usd, settings.fx_adapter_name)
        )

    def reporting_amount(self, entry: Entry) -> Decimal:
        return reporting_amount(entry, self.fx)

    @staticmethod
    def _flag_fx_error(cx: sqlite3.Connection, actor: Actor, entry_id: str, reason: str) -> None:
        EntryRepo.set_state(cx, [entry_id], EntryState.EXCEPTION)
        AuditRepo.write(
            cx,
            AuditEvent(
                actor_id=actor.id,
                event_type="ENTRY_FLAGGED",
                entry_id=entry_id,
                before_state=EntryState.UNMATCHED.value,
                after_state=EntryState.EXCEPTION.value,
                rationale=reason,
                payload_json={"fx_error": True, "requires_human_approval": True},
            ),
        )

    # ---- Connection helper ---------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        return dbmod.connect(self.settings.db_path)

    # ---- Read-only views -----------------------------------------------------

    def list_entries(self, side: str | None = None, state: str | None = None) -> list[Entry]:
        cx = self._connect()
        try:
            entries = EntryRepo.list_all(cx)
            if side:
                entries = [e for e in entries if e.side.value == side]
            if state:
                entries = [e for e in entries if e.state.value == state]
            return entries
        finally:
            cx.close()

    def list_matches(self, state: str | None = None) -> list[Match]:
        cx = self._connect()
        try:
            if state:
                return MatchRepo.list_by_state(cx, MatchState(state))
            return MatchRepo.list_all(cx)
        finally:
            cx.close()

    def get_match(self, match_id: str) -> Match | None:
        cx = self._connect()
        try:
            return MatchRepo.get(cx, match_id)
        finally:
            cx.close()

    def list_exceptions(self) -> list[Entry]:
        cx = self._connect()
        try:
            return EntryRepo.list_by_state(cx, EntryState.EXCEPTION)
        finally:
            cx.close()

    def get_audit_trail(
        self,
        match_id: str | None = None,
        actor_id: str | None = None,
        event_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditEvent]:
        cx = self._connect()
        try:
            return AuditRepo.filter(
                cx,
                match_id=match_id,
                actor_id=actor_id,
                event_type=event_type,
                limit=limit,
                offset=offset,
            )
        finally:
            cx.close()

    def state_counts(self) -> dict[str, dict[str, int]]:
        cx = self._connect()
        try:
            return {
                "entries": EntryRepo.state_counts(cx),
                "matches": MatchRepo.state_counts(cx),
            }
        finally:
            cx.close()

    # ---- Mutations -----------------------------------------------------------

    def run_recon_pass(self, actor: Actor) -> ReconPassResult:
        """Run the matcher pipeline; persist proposals; auto-confirm where allowed.

        Two engine actors are used so SoD semantics hold even within the engine:
        `actor` is the proposer (typically `engine:v1`), and `engine:auto-confirm`
        is a separate actor that runs the confirm step. Both are kind=engine;
        SoD compares actor.id, so proposer and auto-confirmer are distinct.
        """
        if actor.kind != ActorKind.ENGINE:
            raise PolicyViolation(
                "run_recon_pass requires an engine actor",
                rule_text="run_recon_pass is internal — call as kind=engine",
                rule_source="system",
            )

        cx = self._connect()
        try:
            with dbmod.tx(cx):
                ActorRepo.upsert(cx, actor)
                # Proposer + auto-confirmer are separate engine actors so SoD passes for autos.
                auto_confirmer = Actor(
                    id="engine:auto-confirm",
                    kind=ActorKind.ENGINE,
                    display_name="Engine Auto-Confirm",
                )
                ActorRepo.upsert(cx, auto_confirmer)

                gl = EntryRepo.list_by_side(cx, EntrySide.GL)
                sl = EntryRepo.list_by_side(cx, EntrySide.SL)

                fx_errors: dict[str, str] = {}
                proposals = run_pipeline(gl, sl, self.spec, fx=self.fx, fx_errors=fx_errors)
                for entry_id, reason in fx_errors.items():
                    self._flag_fx_error(cx, actor, entry_id, reason)

                proposed: list[Match] = []
                auto_confirmed: list[Match] = []
                requires_approval: list[tuple[Match, PolicyClause]] = []

                # Persist all proposals.
                for p in proposals:
                    match = self._persist_proposal(
                        cx, p, source=MatchSource.ENGINE, proposed_by=actor.id
                    )
                    proposed.append(match)
                    EntryRepo.set_state(
                        cx, [match.gl_entry_id, *match.sl_entry_ids], EntryState.PROPOSED_MATCH
                    )
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="MATCH_PROPOSED",
                            match_id=match.id,
                            entry_id=match.gl_entry_id,
                            before_state=None,
                            after_state="PROPOSED_MATCH",
                            payload_json={
                                "match_type": match.match_type.value,
                                "amount_usd": match.amount_usd,
                                "amount_diff": match.amount_diff,
                                "sl_entry_ids": match.sl_entry_ids,
                                "source": "engine",
                            },
                        ),
                    )

                # Try auto-confirm on each, using the *separate* auto-confirm actor.
                for match in proposed:
                    accounts = self._account_codes_for_match(cx, match)
                    decision = self.policy.gate(
                        Action.CONFIRM, match, auto_confirmer, accounts, rationale=None
                    )
                    if isinstance(decision, Allow):
                        MatchRepo.transition(
                            cx, match.id, MatchState.CONFIRMED, resolved_by=auto_confirmer.id
                        )
                        EntryRepo.set_state(
                            cx, [match.gl_entry_id, *match.sl_entry_ids], EntryState.CONFIRMED
                        )
                        match.state = MatchState.CONFIRMED
                        auto_confirmed.append(match)
                        AuditRepo.write(
                            cx,
                            AuditEvent(
                                actor_id=auto_confirmer.id,
                                event_type="MATCH_CONFIRMED",
                                match_id=match.id,
                                before_state="PROPOSED_MATCH",
                                after_state="CONFIRMED",
                                payload_json={"auto": True},
                            ),
                        )
                    elif isinstance(decision, RequireHumanApproval):
                        requires_approval.append((match, decision.clause))
                        AuditRepo.write(
                            cx,
                            AuditEvent(
                                actor_id=auto_confirmer.id,
                                event_type="APPROVAL_REQUIRED",
                                match_id=match.id,
                                payload_json=decision.clause.to_payload(),
                            ),
                        )
                    elif isinstance(decision, Deny):
                        # Engine-actor confirm got denied by some rule (e.g. STATE_INVALID).
                        AuditRepo.write(
                            cx,
                            AuditEvent(
                                actor_id=auto_confirmer.id,
                                event_type="POLICY_VIOLATION",
                                match_id=match.id,
                                payload_json=decision.clause.to_payload(),
                            ),
                        )

                # Include newly flagged FX exceptions alongside this pass's unmatched GLs.
                still_unmatched = [
                    e
                    for e in EntryRepo.list_by_side(cx, EntrySide.GL)
                    if e.state == EntryState.UNMATCHED or e.entry_id in fx_errors
                ]

                return ReconPassResult(
                    matches_proposed=proposed,
                    auto_confirmed=auto_confirmed,
                    requires_approval=requires_approval,
                    exceptions=still_unmatched,
                    fx_errors=fx_errors,
                )
        finally:
            cx.close()

    def propose_match(
        self,
        gl_entry_id: str,
        sl_entry_ids: list[str],
        match_type: MatchType,
        actor: Actor,
        rationale: str | None = None,
    ) -> ProposeResult:
        """Propose a match (typically by the LLM). Always lands in PROPOSED_MATCH."""
        cx = self._connect()
        try:
            with dbmod.tx(cx):
                ActorRepo.upsert(cx, actor)
                gl = EntryRepo.get(cx, gl_entry_id)
                if gl is None:
                    raise PolicyViolation(
                        PolicyReason.STATE_INVALID.value,
                        rule_text=f"GL entry not found: {gl_entry_id}",
                        rule_source="system",
                    )
                sls = [EntryRepo.get(cx, sid) for sid in sl_entry_ids]
                if any(s is None for s in sls):
                    raise PolicyViolation(
                        PolicyReason.STATE_INVALID.value,
                        rule_text="One or more SL entries not found",
                        rule_source="system",
                    )
                source = MatchSource.LLM if actor.kind == ActorKind.LLM else MatchSource.HUMAN
                try:
                    amount_usd = self.reporting_amount(gl)
                except FxRateError as exc:
                    if gl.state != EntryState.UNMATCHED:
                        raise
                    self._flag_fx_error(cx, actor, gl.entry_id, str(exc))
                    failure = exc
                else:
                    amount_diff = gl.amount - sum((s.amount for s in sls if s), Decimal(0))
                    proposal = MatchProposal(
                        gl_entry_id=gl_entry_id,
                        sl_entry_ids=sl_entry_ids,
                        match_type=match_type,
                        amount_usd=amount_usd,
                        amount_diff=amount_diff.quantize(_FOUR_DP, rounding=ROUND_HALF_EVEN),
                        confidence=None,
                    )
                    match = self._persist_proposal(
                        cx, proposal, source=source, proposed_by=actor.id
                    )
                    EntryRepo.set_state(cx, [gl_entry_id, *sl_entry_ids], EntryState.PROPOSED_MATCH)
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="MATCH_PROPOSED",
                            match_id=match.id,
                            entry_id=gl_entry_id,
                            after_state="PROPOSED_MATCH",
                            rationale=rationale,
                            payload_json={
                                "match_type": match_type.value,
                                "amount_usd": amount_usd,
                                "sl_entry_ids": sl_entry_ids,
                                "source": source.value,
                            },
                        ),
                    )
                    # LLM-source proposals always require human confirmation per override_policy.
                    requires = source == MatchSource.LLM
                    clause = (
                        self.policy.clauses[PolicyReason.LLM_PROPOSAL_REQUIRES_HUMAN]
                        if requires
                        else None
                    )
                    return ProposeResult(
                        match=match, requires_human_approval=requires, clause=clause
                    )
            # Let the transaction commit the review flag before notifying the caller.
            raise failure
        finally:
            cx.close()

    def confirm_match(
        self,
        match_id: str,
        actor: Actor,
        rationale: str | None = None,
    ) -> ConfirmResult:
        """Confirm a match. Subject to SoD, materiality, account 1030, strategy rules.

        For Deny decisions the audit row is committed BEFORE the PolicyViolation
        is raised — violations must be the most durable record in the system.
        """
        cx = self._connect()
        violation: PolicyViolation | None = None
        result: ConfirmResult | None = None
        try:
            with dbmod.tx(cx):
                ActorRepo.upsert(cx, actor)
                match = MatchRepo.get(cx, match_id)
                if match is None:
                    # Pre-condition error; nothing to audit, no state change.
                    raise PolicyViolation(
                        PolicyReason.STATE_INVALID.value,
                        rule_text=f"Match not found: {match_id}",
                        rule_source="system",
                    )
                accounts = self._account_codes_for_match(cx, match)
                decision = self.policy.gate(Action.CONFIRM, match, actor, accounts, rationale)

                if isinstance(decision, Deny):
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="POLICY_VIOLATION",
                            match_id=match_id,
                            rationale=rationale,
                            payload_json=decision.clause.to_payload(),
                        ),
                    )
                    # Capture, commit, raise outside the tx so the audit row persists.
                    violation = PolicyViolation(
                        decision.clause.reason.value,
                        rule_text=decision.clause.rule_text,
                        rule_source=decision.clause.rule_source,
                    )
                elif isinstance(decision, RequireHumanApproval):
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="APPROVAL_REQUIRED",
                            match_id=match_id,
                            rationale=rationale,
                            payload_json=decision.clause.to_payload(),
                        ),
                    )
                    result = ConfirmResult(
                        match=match,
                        state=match.state,
                        requires_human_approval=True,
                        clause=decision.clause,
                    )
                else:
                    # Allow.
                    MatchRepo.transition(cx, match_id, MatchState.CONFIRMED, resolved_by=actor.id)
                    EntryRepo.set_state(
                        cx, [match.gl_entry_id, *match.sl_entry_ids], EntryState.CONFIRMED
                    )
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="MATCH_CONFIRMED",
                            match_id=match_id,
                            before_state="PROPOSED_MATCH",
                            after_state="CONFIRMED",
                            rationale=rationale,
                            payload_json={"override": match.amount_usd > self.policy.cap},
                        ),
                    )
                    match.state = MatchState.CONFIRMED
                    match.resolved_by = actor.id
                    result = ConfirmResult(match=match, state=MatchState.CONFIRMED)
            # Transaction committed (or rolled back on a non-PolicyViolation exception).
            if violation is not None:
                raise violation
            assert result is not None
            return result
        finally:
            cx.close()

    def reject_match(self, match_id: str, actor: Actor, rationale: str) -> RejectResult:
        """Reject a proposed match. Rationale required for engine-source matches.

        Like confirm_match, audit rows for Deny decisions are committed before the
        PolicyViolation is raised.
        """
        cx = self._connect()
        violation: PolicyViolation | None = None
        result: RejectResult | None = None
        try:
            with dbmod.tx(cx):
                ActorRepo.upsert(cx, actor)
                match = MatchRepo.get(cx, match_id)
                if match is None:
                    raise PolicyViolation(
                        PolicyReason.STATE_INVALID.value,
                        rule_text=f"Match not found: {match_id}",
                        rule_source="system",
                    )
                accounts = self._account_codes_for_match(cx, match)
                decision = self.policy.gate(Action.REJECT, match, actor, accounts, rationale)

                if isinstance(decision, Deny):
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="POLICY_VIOLATION",
                            match_id=match_id,
                            rationale=rationale,
                            payload_json=decision.clause.to_payload(),
                        ),
                    )
                    violation = PolicyViolation(
                        decision.clause.reason.value,
                        rule_text=decision.clause.rule_text,
                        rule_source=decision.clause.rule_source,
                    )
                else:
                    MatchRepo.transition(cx, match_id, MatchState.REJECTED, resolved_by=actor.id)
                    EntryRepo.set_state(
                        cx, [match.gl_entry_id, *match.sl_entry_ids], EntryState.UNMATCHED
                    )
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="MATCH_REJECTED",
                            match_id=match_id,
                            before_state="PROPOSED_MATCH",
                            after_state="REJECTED",
                            rationale=rationale,
                            payload_json={"override": match.source == MatchSource.ENGINE},
                        ),
                    )
                    match.state = MatchState.REJECTED
                    result = RejectResult(match=match)
            if violation is not None:
                raise violation
            assert result is not None
            return result
        finally:
            cx.close()

    # ---- Helpers -------------------------------------------------------------

    def _persist_proposal(
        self,
        cx: sqlite3.Connection,
        p: MatchProposal,
        source: MatchSource,
        proposed_by: str,
    ) -> Match:
        match_id = str(ulid.new())
        match = Match(
            id=match_id,
            gl_entry_id=p.gl_entry_id,
            sl_entry_ids=p.sl_entry_ids,
            match_type=p.match_type,
            source=source,
            proposed_by=proposed_by,
            state=MatchState.PROPOSED_MATCH,
            amount_usd=p.amount_usd,
            amount_diff=p.amount_diff,
            confidence=p.confidence,
        )
        MatchRepo.insert(cx, match)
        return match

    def _account_codes_for_match(self, cx: sqlite3.Connection, match: Match) -> set[str]:
        ids: list[str] = [match.gl_entry_id, *match.sl_entry_ids]
        codes: set[str] = set()
        for eid in ids:
            e = EntryRepo.get(cx, eid)
            if e is not None:
                codes.add(e.account_code)
        return codes
