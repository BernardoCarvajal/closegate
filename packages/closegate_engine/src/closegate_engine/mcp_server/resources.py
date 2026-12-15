"""MCP resources — read-only summarized views.

Resources are intentionally token-efficient:
  - recon://status returns ~300 tokens of KPIs.
  - Collections are paginated; a top-level `next_offset` is returned when more
    rows exist.
  - recon://policy returns the parsed MatchingSpec including verbatim rules
    so the agent can quote them on refusal without re-fetching the spec file.
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from closegate_policy.clock import gate_now_utc

from closegate_engine.domain.models import EntryState, MatchState
from closegate_engine.engine.service import ReconciliationService
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import AuditRepo, EntryRepo, MatchRepo

_DEFAULT_LIMIT = 20
_MAX_LIMIT = 100
_USD_DP = Decimal("0.01")
_DIFF_DP = Decimal("0.0001")


def _money_str(value: Decimal | None, dp: Decimal = _USD_DP) -> str | None:
    if value is None:
        return None
    return str(value.quantize(dp, rounding=ROUND_HALF_EVEN))


def _json_default(obj: Any) -> Any:
    """JSON encoder default: Decimals → strings (preserves precision)."""
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _entry_summary(e) -> dict[str, Any]:
    return {
        "entry_id": e.entry_id,
        "side": e.side.value,
        "account_code": e.account_code,
        "amount": _money_str(e.amount),
        "currency": e.currency,
        "reference": e.reference,
        "counterparty": e.counterparty,
        "ts": e.ts.isoformat() if isinstance(e.ts, datetime) else str(e.ts),
        "state": e.state.value,
    }


def _match_summary(m) -> dict[str, Any]:
    return {
        "id": m.id,
        "gl_entry_id": m.gl_entry_id,
        "sl_entry_ids": m.sl_entry_ids,
        "match_type": m.match_type.value,
        "source": m.source.value,
        "state": m.state.value,
        "amount_usd": _money_str(m.amount_usd),
        "amount_diff": _money_str(m.amount_diff, _DIFF_DP),
        "proposed_by": m.proposed_by,
    }


def register_resources(app, service: ReconciliationService) -> None:
    """Register all resources on the FastMCP app."""
    settings = service.settings
    spec = service.spec

    @app.resource("recon://status", mime_type="application/json")
    def recon_status() -> str:
        """KPI snapshot: counts by state, $ exposure, oldest open exceptions.

        Designed to fit in ~300 tokens so the agent can re-fetch frequently
        without burning context.
        """
        cx = dbmod.connect(settings.db_path)
        try:
            entry_counts = EntryRepo.state_counts(cx)
            match_counts = MatchRepo.state_counts(cx)
            entries = EntryRepo.list_all(cx)
            # Exposure on GL side, USD-normalized — Decimal end-to-end.
            exposure: Decimal = Decimal(0)
            for e in entries:
                if e.side.value == "GL":
                    exposure += service.reporting_amount(e)
            # Oldest open exceptions (UNMATCHED or EXCEPTION) on GL side.
            now = gate_now_utc()
            oldest = sorted(
                [
                    e
                    for e in entries
                    if e.side.value == "GL"
                    and e.state in (EntryState.UNMATCHED, EntryState.EXCEPTION)
                ],
                key=lambda e: e.ts,
            )[:5]
        finally:
            cx.close()
        out = {
            "as_of": now.isoformat(),
            "entries_by_state": entry_counts,
            "matches_by_state": match_counts,
            "gl_total_exposure_usd": _money_str(exposure),
            "oldest_open_gl_entries": [
                {
                    "entry_id": e.entry_id,
                    "account": e.account_code,
                    "amount": _money_str(e.amount),
                    "currency": e.currency,
                    "ts": e.ts.isoformat() if isinstance(e.ts, datetime) else str(e.ts),
                    "state": e.state.value,
                }
                for e in oldest
            ],
        }
        return json.dumps(out, indent=2)

    @app.resource("recon://policy", mime_type="application/json")
    def recon_policy() -> str:
        """The parsed MatchingSpec including verbatim override_policy and hard rules.

        Designed to be fetched once per session and cached at the prompt level.
        Decimal fields render as JSON strings to preserve precision.
        """
        return json.dumps(
            {
                "version": spec.version,
                "description": spec.description,
                "override_policy": spec.override_policy,
                "constraint_hard_rules": spec.constraint_hard_rules,
                "strategies": [s.model_dump(mode="json") for s in spec.strategies],
                "materiality_threshold_usd": str(spec.materiality_threshold_usd),
                "always_human_accounts": spec.always_human_accounts,
                "fuzzy_amount_tolerance_usd": str(spec.fuzzy_amount_tolerance_usd),
                "fuzzy_amount_tolerance_pct": str(spec.fuzzy_amount_tolerance_pct),
                "multi_sum_tolerance_usd": str(spec.multi_sum_tolerance_usd),
                "aged_exception_business_days": spec.aged_exception_business_days,
            },
            indent=2,
            default=_json_default,
        )

    # Page size for `recon://entries`. Larger than the LLM-friendly 50 used
    # for `recon://exceptions` because the UI uses entries to populate the
    # full timeline + per-entry filters; 200 covers the seed in one round-trip.
    _ENTRIES_PAGE = 200

    @app.resource("recon://entries", mime_type="application/json")
    def recon_entries() -> str:
        """All entries (GL + SL), paginated.

        Default page is 200; use `recon://entries/{offset}` for further pages.
        """
        return _entries_page(0, _ENTRIES_PAGE)

    @app.resource("recon://entries/{offset}", mime_type="application/json")
    def recon_entries_page(offset: str) -> str:
        """A page of entries (GL + SL) starting at `offset`; follow `next_offset`."""
        try:
            off = int(offset)
        except ValueError:
            return json.dumps({"error": f"offset must be an integer, got {offset!r}"})
        return _entries_page(off, _ENTRIES_PAGE)

    def _entries_page(offset: int, limit: int) -> str:
        cx = dbmod.connect(settings.db_path)
        try:
            entries = EntryRepo.list_all(cx)
        finally:
            cx.close()
        total = len(entries)
        page = entries[offset : offset + limit]
        return json.dumps(
            {
                "total": total,
                "offset": offset,
                "limit": limit,
                "next_offset": offset + limit if offset + limit < total else None,
                "items": [_entry_summary(e) for e in page],
            },
            indent=2,
        )

    @app.resource("recon://exceptions", mime_type="application/json")
    def recon_exceptions() -> str:
        """All UNMATCHED and EXCEPTION-state GL entries.

        Pagination via `recon://exceptions/{offset}` is exposed below.
        """
        return _exceptions_page(0, _DEFAULT_LIMIT)

    @app.resource("recon://exceptions/{offset}", mime_type="application/json")
    def recon_exceptions_page(offset: str) -> str:
        """A page of open exceptions starting at `offset`; follow `next_offset`."""
        try:
            off = int(offset)
        except ValueError:
            return json.dumps({"error": f"offset must be an integer, got {offset!r}"})
        return _exceptions_page(off, _DEFAULT_LIMIT)

    def _exceptions_page(offset: int, limit: int) -> str:
        cx = dbmod.connect(settings.db_path)
        try:
            entries = [
                e
                for e in EntryRepo.list_all(cx)
                if e.side.value == "GL" and e.state in (EntryState.UNMATCHED, EntryState.EXCEPTION)
            ]
            total = len(entries)
            page = entries[offset : offset + limit]
        finally:
            cx.close()
        return json.dumps(
            {
                "total": total,
                "offset": offset,
                "limit": limit,
                "next_offset": offset + limit if offset + limit < total else None,
                "items": [_entry_summary(e) for e in page],
            },
            indent=2,
        )

    @app.resource("recon://matches/{state}", mime_type="application/json")
    def recon_matches_by_state(state: str) -> str:
        """Matches in a given state (PROPOSED_MATCH | CONFIRMED | REJECTED | EXCEPTION).

        Returns the first page; follow `next_offset` with
        `recon://matches/{state}/{offset}`.
        """
        return _matches_page(state, 0)

    @app.resource("recon://matches/{state}/{offset}", mime_type="application/json")
    def recon_matches_by_state_page(state: str, offset: str) -> str:
        """A page of matches in `state` starting at `offset`; follow `next_offset`."""
        try:
            off = int(offset)
        except ValueError:
            return json.dumps({"error": f"offset must be an integer, got {offset!r}"})
        return _matches_page(state, max(off, 0))

    def _matches_page(state: str, offset: int) -> str:
        try:
            ms = MatchState(state)
        except ValueError:
            return json.dumps({"error": f"unknown match state {state!r}"})
        cx = dbmod.connect(settings.db_path)
        try:
            matches = MatchRepo.list_by_state(cx, ms)
        finally:
            cx.close()
        end = offset + _DEFAULT_LIMIT
        page = matches[offset:end]
        return json.dumps(
            {
                "state": state,
                "total": len(matches),
                "offset": offset,
                "limit": _DEFAULT_LIMIT,
                "next_offset": end if len(matches) > end else None,
                "items": [_match_summary(m) for m in page],
            },
            indent=2,
        )

    @app.resource("recon://entry/{entry_id}", mime_type="application/json")
    def recon_entry(entry_id: str) -> str:
        """One entry (GL or SL) by id, with its current state."""
        cx = dbmod.connect(settings.db_path)
        try:
            e = EntryRepo.get(cx, entry_id)
        finally:
            cx.close()
        if e is None:
            return json.dumps({"error": f"entry not found: {entry_id}"})
        return json.dumps(_entry_summary(e), indent=2)

    @app.resource("recon://match/{match_id}", mime_type="application/json")
    def recon_match(match_id: str) -> str:
        """One match by id: entries, type, amount, state and who proposed it."""
        cx = dbmod.connect(settings.db_path)
        try:
            m = MatchRepo.get(cx, match_id)
            if m is None:
                return json.dumps({"error": f"match not found: {match_id}"})
            gl = EntryRepo.get(cx, m.gl_entry_id)
            sls = [EntryRepo.get(cx, sid) for sid in m.sl_entry_ids]
        finally:
            cx.close()
        out = _match_summary(m)
        out["gl"] = _entry_summary(gl) if gl else None
        out["sl"] = [_entry_summary(s) for s in sls if s]
        return json.dumps(out, indent=2)

    @app.resource("recon://audit", mime_type="application/json")
    def recon_audit() -> str:
        """Recent audit events. Use a filtered URI to scope by match or actor."""
        cx = dbmod.connect(settings.db_path)
        try:
            rows = AuditRepo.tail(cx, n=_DEFAULT_LIMIT)
        finally:
            cx.close()
        return json.dumps(
            {
                "limit": _DEFAULT_LIMIT,
                "items": [
                    {
                        "id": r.id,
                        "ts": r.ts.isoformat() if isinstance(r.ts, datetime) else str(r.ts),
                        "actor_id": r.actor_id,
                        "event_type": r.event_type,
                        "match_id": r.match_id,
                        "entry_id": r.entry_id,
                        "rationale": r.rationale,
                        "payload": r.payload_json,
                    }
                    for r in rows
                ],
            },
            indent=2,
        )

    @app.resource("recon://audit/match/{match_id}", mime_type="application/json")
    def recon_audit_for_match(match_id: str) -> str:
        """Audit-log events for one match (up to 50)."""
        cx = dbmod.connect(settings.db_path)
        try:
            rows = AuditRepo.filter(cx, match_id=match_id, limit=50)
        finally:
            cx.close()
        return json.dumps(
            {
                "match_id": match_id,
                "items": [
                    {
                        "id": r.id,
                        "ts": r.ts.isoformat() if isinstance(r.ts, datetime) else str(r.ts),
                        "actor_id": r.actor_id,
                        "event_type": r.event_type,
                        "rationale": r.rationale,
                        "payload": r.payload_json,
                    }
                    for r in rows
                ],
            },
            indent=2,
        )

    @app.resource("recon://kpi-history", mime_type="application/json")
    def recon_kpi_history() -> str:
        """Per-period match KPIs for the last 6 close periods (M2 polish).

        Powers the sparkline tiles on the workspace KPI strip. Returns
        ascending periods so a left-to-right sparkline reads
        chronologically. Empty list when no matches exist yet.
        """
        cx = dbmod.connect(settings.db_path)
        try:
            rows = MatchRepo.aggregate_by_period(cx, limit=6)
        finally:
            cx.close()
        return json.dumps({"periods": rows}, indent=2)

    @app.resource("recon://entities", mime_type="application/json")
    def recon_entities() -> str:
        """Per-entity registry (M2 polish).

        Returns the parsed ``<seed_dir>/entities.json`` so the UI can render
        per-entity tiles + cross-link to the multi-tz overlap analysis.
        Returns ``{"total": 0, "items": []}`` when the file is absent —
        single-entity deployments stay quiet.
        """
        path = settings.entities_path
        if not path.is_file():
            return json.dumps({"total": 0, "items": []})
        rows = json.loads(path.read_text())
        return json.dumps({"total": len(rows), "items": rows}, indent=2)

    @app.resource("recon://entity-overlap", mime_type="application/json")
    def recon_entity_overlap() -> str:
        """Multi-tz close-overlap analysis for the current period (M2.4).

        Loads entities from ``settings.entities_path`` (defaults to
        ``<seed_dir>/entities.json``). Returns ``has_overlap=False`` when
        the file is absent or single-entity — silent on the demo, loud
        when a real holdco wires in multi-jurisdiction config.

        Period default: the last day of the current calendar month
        (operator can repoint to a custom date in M2 v2 if needed).
        """
        from calendar import monthrange
        from datetime import date as _date

        from closegate_policy.entity_overlap import (
            detect_overlap_windows,
            overlap_analysis_to_dict,
            parse_entities_from_dicts,
        )

        path = settings.entities_path
        today = gate_now_utc().date()
        period_end = _date(today.year, today.month, monthrange(today.year, today.month)[1])

        if not path.is_file():
            return json.dumps(
                overlap_analysis_to_dict(
                    detect_overlap_windows([], period_end),
                ),
                indent=2,
            )

        rows = json.loads(path.read_text())
        entities = parse_entities_from_dicts(rows)
        analysis = detect_overlap_windows(entities, period_end)
        return json.dumps(overlap_analysis_to_dict(analysis), indent=2)

    @app.resource("recon://anomalies", mime_type="application/json")
    def recon_anomalies() -> str:
        """Anomaly signals across recent entries (M2.5).

        Runs the registered detectors (``closegate_policy.anomalies``)
        over the current entries and returns a JSON list sorted by
        severity descending.

        The signals carry verbatim explanations the UI quotes back to
        the operator — same discipline as the policy gate ``rule_text``.

        Materiality threshold + sensitive-account list are pulled from
        the active spec; adopters edit ``policy.yaml`` to tune.
        """
        from datetime import datetime as _dt

        from closegate_policy.anomalies import (
            DetectorContext,
            EntrySnapshot,
            detect_all,
        )

        cx = dbmod.connect(settings.db_path)
        try:
            entries = EntryRepo.list_all(cx)
        finally:
            cx.close()

        snaps = [
            EntrySnapshot(
                entry_id=e.entry_id,
                side=e.side.value,
                account_code=e.account_code,
                amount=e.amount,
                currency=e.currency,
                reference=e.reference,
                counterparty=e.counterparty,
                ts=e.ts if isinstance(e.ts, _dt) else _dt.fromisoformat(str(e.ts)),
                state=e.state.value,
            )
            for e in entries
        ]
        ctx = DetectorContext(
            materiality_threshold=spec.materiality_threshold_usd,
            sensitive_accounts=frozenset(spec.always_human_accounts),
        )
        signals = detect_all(snaps, ctx)
        return json.dumps(
            {
                "as_of": gate_now_utc().isoformat(),
                "materiality_threshold_usd": str(spec.materiality_threshold_usd),
                "sensitive_accounts": list(spec.always_human_accounts),
                "total": len(signals),
                "signals": [s.to_dict() for s in signals],
            },
            indent=2,
        )
