"""Operator CLI for the recon engine.

This is the primary operator interface. Every demo/eval path runs through these
commands; `make demo` is just orchestration over them.

Subcommands (Phase 0 scope):
  seed         Load seed/*.json into data/recon.db (idempotent)
  reset        Drop data/recon.db and reseed
  validate     Pre-flight: schema applied, seed sha256s, spec parses, triggers fire
  policy       Print parsed MatchingSpec
  audit verify  Actively assert audit_events triggers reject UPDATE/DELETE

Subcommands populated in later phases:
  recon run    service.run_recon_pass()
  state show   KPI dump
  audit tail   last N events
  mcp serve    start MCP server (stdio | http)
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from closegate_engine.config import load_matching_spec, load_settings
from closegate_engine.domain.models import Actor, ActorKind
from closegate_engine.engine.service import ReconciliationService
from closegate_engine.store import db as dbmod
from closegate_engine.store.seed import load_entries_into_db, seed_sha_summary

app = typer.Typer(
    name="closegate-engine",
    help="Operator CLI for the closegate reconciliation engine + MCP server.",
    no_args_is_help=True,
)
audit_app = typer.Typer(name="audit", help="Audit-log operations.", no_args_is_help=True)
app.add_typer(audit_app, name="audit")

mcp_app = typer.Typer(name="mcp", help="MCP server lifecycle.", no_args_is_help=True)
app.add_typer(mcp_app, name="mcp")

sweeper_app = typer.Typer(
    name="sweeper",
    help="Background sweepers (aged-exception escalation, recovery scans).",
    no_args_is_help=True,
)

ap_app = typer.Typer(
    name="ap",
    help="AP 3-way match workflow (M3 alpha) — seed, query, run matchers.",
    no_args_is_help=True,
)
app.add_typer(ap_app, name="ap")


_RECON_POLICY_BLOCK = """\
# Reconciliation strategy tolerances (M0 reference workflow).
# The matcher reads these on startup. Tighter tolerances surface more
# variances for HITL review; looser tolerances auto-pass more pairs.
reconciliation:
  fuzzy_amount_tolerance_usd: "5.00"
  fuzzy_amount_tolerance_pct: "0.001"
  multi_sum_tolerance_usd: "1.00"
"""

_AP_POLICY_BLOCK = """\
# AP 3-way match tolerances (M3 reference workflow).
# Per-line price tolerance is max(absolute, percent * unit_price).
# Quantity tolerance is strict by default — invoicing more than received
# is flagged every time.
ap_three_way:
  price_tolerance_absolute: "0.05"   # 5 cents per unit
  price_tolerance_pct: "0.005"        # 0.5%
  quantity_tolerance_absolute: "0"    # strict
  allow_no_po: false                  # no-PO invoices route to T2 HITL
"""

_WORKFLOW_OPTIONS = {
    "reconciliation": _RECON_POLICY_BLOCK,
    "ap-three-way": _AP_POLICY_BLOCK,
    "both": _RECON_POLICY_BLOCK + "\n" + _AP_POLICY_BLOCK,
}


@app.command("init")
def init(
    project_name: str = typer.Argument(
        ...,
        help="The directory name to create (e.g. 'closegate-acme'). Becomes the project root.",
    ),
    company_name: str = typer.Option(
        "Your Company, Inc.",
        "--company",
        help="Company name to template into policy.yaml + README.md.",
    ),
    entity_id: str = typer.Option(
        "us-parent",
        "--entity-id",
        help="Default entity_id for the policy.yaml entities[] block.",
    ),
    timezone: str = typer.Option(
        "America/New_York",
        "--timezone",
        help="Default IANA timezone for the entity.",
    ),
    workflow: str = typer.Option(
        "both",
        "--workflow",
        help="Which workflow(s) to scaffold: reconciliation | ap-three-way | both.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing directory (DANGEROUS — only use on a fresh init).",
    ),
) -> None:
    """Scaffold a new closegate deployment in `project_name/`.

    Copies the init template (policy.yaml + .env.example + README.md +
    .gitignore + data/ directory) into a new directory, templating the
    company name + entity ID + timezone + selected workflow(s) into the
    policy file.

    Run this once per closegate deployment.
    """
    import shutil
    from datetime import date

    if workflow not in _WORKFLOW_OPTIONS:
        console.print(
            f"[red]✗ unknown --workflow {workflow!r}; "
            f"expected one of: {', '.join(_WORKFLOW_OPTIONS)}[/red]"
        )
        raise typer.Exit(1)

    target = Path(project_name)
    if target.exists() and not force:
        console.print(f"[red]✗ {target} already exists. Use --force to overwrite.[/red]")
        raise typer.Exit(1)

    template_dir = Path(__file__).parent / "init_template"
    if not template_dir.exists():
        console.print(f"[red]✗ Template directory missing: {template_dir}[/red]")
        raise typer.Exit(1)

    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(template_dir, target)

    today = date.today().isoformat()
    substitutions = {
        "${PROJECT_NAME}": project_name,
        "${COMPANY_NAME}": company_name,
        "${ENTITY_ID}": entity_id,
        "${TIMEZONE}": timezone,
        "${INIT_DATE}": today,
        "${WORKFLOW_BLOCK}": _WORKFLOW_OPTIONS[workflow].rstrip(),
    }
    for templated in (
        target / "policy" / "policy.yaml",
        target / "README.md",
    ):
        if not templated.exists():
            continue
        text = templated.read_text()
        for placeholder, value in substitutions.items():
            text = text.replace(placeholder, value)
        templated.write_text(text)

    (target / "data").mkdir(exist_ok=True)
    (target / "data" / ".gitkeep").write_text(
        "# closegate writes recon.db + agent.db here on first run\n"
    )

    console.print(f"[green]✓ Initialized {project_name}/[/green]")
    console.print(f"  workflow(s): [bold]{workflow}[/bold]")
    console.print()
    console.print("Next steps:")
    console.print(f"  cd {project_name}")
    console.print("  cp .env.example .env  # add your ANTHROPIC_API_KEY")
    # Seed first: it creates data/recon.db, and `validate` fails without it.
    if workflow in ("reconciliation", "both"):
        console.print("  closegate-engine seed         # create recon.db, load reconciliation seed")
    if workflow in ("ap-three-way", "both"):
        # The AP demo pack is not bundled in the wheel yet; it lives in the repo's seeds/.
        console.print("  closegate-engine ap seed      # AP demo data; needs a repo clone today")
    console.print("  closegate-engine validate     # check schema, spec and audit triggers")
    if workflow in ("reconciliation", "both"):
        console.print("  closegate-engine recon        # run the matcher")
    if workflow in ("ap-three-way", "both"):
        console.print("  closegate-engine ap match-all # run the AP matcher")
    console.print()
    console.print("Read [bold]README.md[/bold] in your new project for the full quickstart.")


@ap_app.command("seed")
def ap_seed(
    pack: str = typer.Option(
        "saas",
        "--pack",
        help="Which seed pack's AP data to load (saas in M3.2; more in M3.4).",
    ),
    pack_dir: Path | None = typer.Option(
        None,
        "--pack-dir",
        help="Override the pack directory (default: seeds/<pack>/ap).",
    ),
) -> None:
    """Load synthetic AP data (vendor master + POs + GRs + invoices) into ap_records.

    Idempotent — re-running upserts the same records. Run after `make seed`
    to bootstrap the AP workflow.
    """
    from closegate_engine.workflows.ap_three_way.seed_loader import load_ap_pack

    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    try:
        dbmod.apply_schema(cx)
        target = pack_dir or (Path("seeds") / pack / "ap")
        if not target.exists():
            console.print(
                f"[red]✗ AP pack {target} not found. "
                f"Run `python -m seeds.ap_generator --pack {pack}` first.[/red]"
            )
            raise typer.Exit(1)
        counts = load_ap_pack(cx, pack_dir=target)
    finally:
        cx.close()

    console.print(
        f"[green]Loaded AP pack {pack!r}:[/green] "
        f"vendors={counts['vendor_master']} "
        f"POs={counts['purchase_order']} "
        f"invoices={counts['invoice']} "
        f"GRs={counts['goods_receipt']}"
    )


@ap_app.command("status")
def ap_status() -> None:
    """KPI dump for the AP workflow — counts by record kind + state."""
    from closegate_engine.workflows.ap_three_way.repos import ap_state_counts

    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    try:
        counts = ap_state_counts(cx)
    finally:
        cx.close()

    table = Table(title="AP records — counts by kind + state")
    table.add_column("Record kind")
    table.add_column("State")
    table.add_column("Count", justify="right")
    for kind, by_state in sorted(counts.items()):
        for state, n in sorted(by_state.items()):
            table.add_row(kind, state, str(n))
    console.print(table)


@ap_app.command("match-all")
def ap_match_all(
    persist: bool = typer.Option(
        True,
        "--persist/--no-persist",
        help="Persist match records to ap_records (--no-persist for dry-run).",
    ),
) -> None:
    """Run the deterministic three-way matcher across every loaded invoice.

    Surfaces a per-outcome summary; persists ThreeWayMatch records for the
    audit trail unless --no-persist is set.
    """
    from collections import Counter

    from closegate_engine.workflows.ap_three_way.matchers import ThreeWayMatcher
    from closegate_engine.workflows.ap_three_way.models import MatchOutcome
    from closegate_engine.workflows.ap_three_way.repos import (
        GoodsReceiptRepo,
        InvoiceRepo,
        POrepo,
        ThreeWayMatchRepo,
        VendorMasterRepo,
    )

    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    matcher = ThreeWayMatcher()
    outcomes: Counter[MatchOutcome] = Counter()
    try:
        invoices = InvoiceRepo.list_all(cx)
        if not invoices:
            console.print(
                "[yellow]No invoices loaded. Run "
                "`closegate-engine ap seed --pack saas` first.[/yellow]"
            )
            return
        if persist:
            with dbmod.tx(cx):
                for invoice in invoices:
                    po = POrepo.get(cx, invoice.po_id) if invoice.po_id else None
                    grs = GoodsReceiptRepo.list_by_po(cx, invoice.po_id) if invoice.po_id else []
                    vm = VendorMasterRepo.get(cx, invoice.vendor_id)
                    result = matcher.match(
                        invoice=invoice,
                        po=po,
                        goods_receipts=grs,
                        vendor_master=vm,
                        match_id=f"M-{invoice.invoice_id}",
                        proposed_by="engine:matcher",
                    )
                    outcomes[result.outcome] += 1
                    ThreeWayMatchRepo.insert(cx, result)
        else:
            for invoice in invoices:
                po = POrepo.get(cx, invoice.po_id) if invoice.po_id else None
                grs = GoodsReceiptRepo.list_by_po(cx, invoice.po_id) if invoice.po_id else []
                vm = VendorMasterRepo.get(cx, invoice.vendor_id)
                result = matcher.match(
                    invoice=invoice,
                    po=po,
                    goods_receipts=grs,
                    vendor_master=vm,
                    match_id=f"M-{invoice.invoice_id}",
                    proposed_by="engine:matcher",
                )
                outcomes[result.outcome] += 1
    finally:
        cx.close()

    table = Table(title=f"Three-way match results ({len(invoices)} invoices)")
    table.add_column("Outcome")
    table.add_column("Count", justify="right")
    table.add_column("% of total", justify="right")
    total = sum(outcomes.values())
    for outcome, n in sorted(outcomes.items(), key=lambda x: -x[1]):
        pct = (n / total) * 100 if total else 0
        table.add_row(outcome.value, str(n), f"{pct:.1f}%")
    console.print(table)
    if persist:
        console.print(f"[green]Persisted {total} ThreeWayMatch records to ap_records.[/green]")


app.add_typer(sweeper_app, name="sweeper")

console = Console()


@sweeper_app.command("aged-exception")
def sweeper_aged_exception(
    threshold_business_days: int = typer.Option(
        5,
        "--threshold-days",
        help="Escalate exceptions older than this many business days.",
    ),
    calendar: str = typer.Option(
        "US_FEDERAL",
        "--calendar",
        help="Business-day calendar enum (US_FEDERAL, EU_TARGET2, UK_BACS, ...).",
    ),
    outbox_event_type: str | None = typer.Option(
        None,
        "--outbox-event",
        help=(
            "Optional outbox event_type to queue per escalation (e.g. 'exception.escalated.slack')."
        ),
    ),
) -> None:
    """Run the aged-exception sweeper once. Exits with the counts.

    Idempotent: re-running on the same period produces no duplicate
    audit rows. Suitable for nightly cron; close-week deployments may
    want hourly.
    """
    from closegate_policy.calendar import Calendar

    from closegate_engine.workers.aged_exception import AgedExceptionSweeper

    settings = load_settings()
    sweeper = AgedExceptionSweeper(
        db_path=settings.db_path,
        threshold_business_days=threshold_business_days,
        calendar=Calendar(calendar) if calendar in Calendar.__members__ else calendar,
        outbox_event_type=outbox_event_type,
    )
    counts = sweeper.run()
    console.print(
        f"[green]aged-exception sweep:[/green] "
        f"scanned={counts.scanned} "
        f"escalated={counts.escalated} "
        f"skipped_already_escalated={counts.skipped_already_escalated}"
    )


@sweeper_app.command("recovery")
def sweeper_recovery(
    max_age_seconds: int = typer.Option(
        3600,
        "--max-age-seconds",
        help=(
            "Release advisory locks acquired more than this many seconds "
            "ago. Default matches the workflow_run FSM timeout (1h)."
        ),
    ),
    outbox_event_type: str | None = typer.Option(
        None,
        "--outbox-event",
        help="Optional outbox event_type to queue per recovered lock.",
    ),
) -> None:
    """Release stale advisory locks left behind by crashed workflows.

    Should run at process startup (the container entrypoint does this
    in `engine` mode). Idempotent: re-running on a clean DB is a no-op.
    """
    from closegate_engine.workers.recovery_sweeper import RecoverySweeper

    settings = load_settings()
    sweeper = RecoverySweeper(
        db_path=settings.db_path,
        stale_threshold_seconds=max_age_seconds,
        outbox_event_type=outbox_event_type,
    )
    counts = sweeper.run()
    console.print(
        f"[green]recovery sweep:[/green] scanned={counts.scanned} recovered={counts.recovered}"
    )


@app.command("sweep-stale-locks")
def sweep_stale_locks(
    max_age_seconds: int = typer.Option(
        3600,
        "--max-age-seconds",
        help="Same as `sweeper recovery --max-age-seconds`.",
    ),
) -> None:
    """Alias for `sweeper recovery` — one-shot recovery sweep at startup.

    Intended to be wired into container start (`deploy/entrypoint.sh`)
    or `make demo` before serving traffic.
    """
    sweeper_recovery(max_age_seconds=max_age_seconds, outbox_event_type=None)


outbox_app = typer.Typer(
    name="outbox",
    help="Outbox queue inspection + worker invocation (M7; SOC 2 CC4.2).",
    no_args_is_help=True,
)
app.add_typer(outbox_app, name="outbox")


@outbox_app.command("status")
def outbox_status(
    limit: int = typer.Option(
        20,
        "--limit",
        "-n",
        help="Max rows to display in the dead-letter tail.",
    ),
) -> None:
    """Report pending + dead-letter outbox queue depth.

    Output is structured so the SOC 2 nightly monitor can parse it +
    detect dead-letter accumulation as a CC4.2 deficiency. Non-zero
    dead-letter count exits with code 2 so cron / CI / soc2-monitor
    can detect alert state.
    """
    from closegate_engine.store import db as dbmod
    from closegate_engine.workers.outbox import OutboxRepo

    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    try:
        rows = cx.execute("SELECT status, COUNT(*) c FROM outbox GROUP BY status").fetchall()
        counts = {r["status"]: r["c"] for r in rows}
        dead_letter = OutboxRepo.list_dead_letter(cx, limit=limit)
    finally:
        cx.close()

    console.print("[bold]Outbox queue status[/bold]")
    for status in ("PENDING", "PROCESSED", "FAILED", "DEAD_LETTER"):
        n = counts.get(status, 0)
        colour = "red" if status == "DEAD_LETTER" and n > 0 else "white"
        console.print(f"  [{colour}]{status:12s}{n}[/{colour}]")

    if dead_letter:
        console.print()
        console.print(f"[red bold]Dead-letter tail (latest {len(dead_letter)}):[/red bold]")
        for entry in dead_letter:
            console.print(
                f"  [red]{entry.id[:8]}…[/red] {entry.event_type!r:30s} "
                f"attempts={entry.attempts} last_error={entry.last_error}"
            )

    if counts.get("DEAD_LETTER", 0) > 0:
        raise typer.Exit(code=2)


@outbox_app.command("drain")
def outbox_drain(
    once: bool = typer.Option(
        True,
        "--once/--forever",
        help="One-shot drain (default) or run-forever loop.",
    ),
    poll_seconds: float = typer.Option(
        10.0,
        "--poll-seconds",
        help="When --forever: poll interval between drain passes.",
    ),
) -> None:
    """Drain the outbox by calling a no-op dispatcher.

    For real deployments, wire your own dispatcher (Slack, webhook, etc.)
    into a custom `OutboxWorker` instance. This command exists so the
    SOC 2 monitor can exercise the dead-letter path on demand without a
    real downstream service.
    """
    from closegate_engine.workers.outbox import OutboxWorker

    def _noop_dispatcher(event_type: str, payload: dict) -> None:
        console.print(f"[dim]dispatched {event_type!r}[/dim]")

    settings = load_settings()
    worker = OutboxWorker(db_path=settings.db_path, dispatcher=_noop_dispatcher)
    if once:
        counts = worker.drain()
        console.print(f"[green]drained:[/green] {counts}")
    else:
        worker.run_forever(poll_interval_seconds=poll_seconds)


demo_app = typer.Typer(
    name="demo",
    help="Reference workflow demos (M7 multi-jurisdiction, etc.).",
    no_args_is_help=True,
)
app.add_typer(demo_app, name="demo")


@demo_app.command("multi-jurisdiction")
def demo_multi_jurisdiction(
    pack: str = typer.Option(
        "apac-holdco",
        "--pack",
        help="Multi-entity seed pack to load. apac-holdco is the 5-entity reference.",
    ),
    fx_adapter: str = typer.Option(
        "fixed",
        "--fx-adapter",
        help="FxRateAdapter name (fixed | ecb_daily | open_exchange_rates).",
    ),
    ic_matcher: str = typer.Option(
        "account_code_pair",
        "--ic-matcher",
        help="IntercompanyMatcher name (none | account_code_pair | json_rules).",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit a machine-readable summary instead of pretty rich output.",
    ),
) -> None:
    """Run an end-to-end multi-jurisdiction reconciliation close.

    Loads the named seed pack, runs the IC matcher first, then the
    regular reconciliation pipeline, then surfaces multi-tz overlap
    windows from the entity registry. Output summarises per-entity
    activity for the case-study + auditor-walkthrough flow.
    """
    import json as _json
    import os as _os
    from calendar import monthrange as _monthrange
    from datetime import date as _date
    from datetime import datetime as _datetime
    from decimal import Decimal as _Decimal

    from closegate_policy.entity_overlap import (
        detect_overlap_windows,
        overlap_analysis_to_dict,
        parse_entities_from_dicts,
    )
    from closegate_policy.fx import get_fx_adapter

    from closegate_engine.domain.models import Entry, EntrySide, EntryState
    from closegate_engine.engine.matchers.intercompany import get_ic_matcher
    from closegate_engine.store import db as dbmod
    from closegate_engine.store.seed import load_entries_into_db

    pack_dir = Path("seeds") / pack
    if not pack_dir.is_dir():
        console.print(
            f"[red]✗ seed pack directory not found: {pack_dir}[/red]\n"
            f"  Run `python -m seeds.generator --pack {pack} --seed 42 "
            f"--out seeds/{pack}` first."
        )
        raise typer.Exit(code=1)

    settings = load_settings().model_copy(
        update={
            "seed_dir": pack_dir,
            "fx_adapter_name": fx_adapter,
            "ic_matcher_name": ic_matcher,
        }
    )

    # Env-driven resolvers pick up the chosen adapters.
    _os.environ["CLOSEGATE_FX_ADAPTER"] = fx_adapter
    _os.environ["CLOSEGATE_IC_MATCHER"] = ic_matcher

    if settings.db_path.exists():
        settings.db_path.unlink()
    cx = dbmod.connect(settings.db_path)
    dbmod.apply_schema(cx)
    counts = load_entries_into_db(cx, settings)

    fx = get_fx_adapter(fx_adapter)
    ic = get_ic_matcher(ic_matcher)

    entities_data = []
    if settings.entities_path.is_file():
        entities_data = _json.loads(settings.entities_path.read_text())

    # Pull all entries to feed the IC matcher.
    rows = cx.execute("SELECT * FROM entries").fetchall()
    entries: list[Entry] = []
    for r in rows:
        try:
            entries.append(
                Entry(
                    entry_id=r["entry_id"],
                    side=EntrySide(r["side"]),
                    account_code=r["account_code"],
                    account_name=r["account_name"],
                    amount=_Decimal(str(r["amount"])),
                    currency=r["currency"],
                    counterparty=r["counterparty"],
                    reference=r["reference"],
                    ts=_datetime.fromisoformat(r["ts"]),
                    state=EntryState(r["state"]),
                )
            )
        except Exception:
            continue

    ic_pairs = ic.find_pairs(entries, entities_data)

    by_entity: dict[str, int] = {}
    for entry in entries:
        ref = entry.reference or ""
        owner = ref.split("::", 1)[0] if "::" in ref else "<unattributed>"
        by_entity[owner] = by_entity.get(owner, 0) + 1

    today = _date.today()
    period_end = _date(today.year, today.month, _monthrange(today.year, today.month)[1])
    overlap = overlap_analysis_to_dict(
        detect_overlap_windows(
            parse_entities_from_dicts(entities_data) if entities_data else [],
            period_end,
        )
    )

    cx.close()

    summary = {
        "pack": pack,
        "seed_dir": str(pack_dir),
        "entries_loaded": counts,
        "per_entity_entry_counts": dict(sorted(by_entity.items())),
        "fx_adapter": {
            "name": fx.name,
            "health": {"healthy": fx.health().healthy, "reason": fx.health().reason},
        },
        "ic_matcher": {
            "name": ic.name,
            "pairs_found": len(ic_pairs),
            "sample": [
                {
                    "from_entity": p.from_entity_id,
                    "to_entity": p.to_entity_id,
                    "from_entry": p.from_entry_id,
                    "to_entry": p.to_entry_id,
                    "amount": str(p.amount),
                    "currency_pair": p.currency_pair,
                }
                for p in ic_pairs[:5]
            ],
        },
        "multi_tz_overlap": overlap,
        "period_end": period_end.isoformat(),
    }

    if json_output:
        console.print_json(_json.dumps(summary))
        return

    console.print(f"[bold cyan]Multi-jurisdiction demo: {pack}[/bold cyan]")
    console.print(f"  Seed:           {pack_dir}")
    console.print(f"  Entries loaded: {counts['gl']} GL + {counts['sl']} SL")
    console.print()
    console.print("[bold]Per-entity entry counts[/bold]")
    for entity_id, n in sorted(by_entity.items()):
        console.print(f"  {entity_id:20s} {n} entries")
    console.print()
    console.print(
        f"[bold]FX adapter:[/bold] {fx.name} — "
        f"{'[green]healthy[/green]' if fx.health().healthy else '[red]unhealthy[/red]'}"
    )
    console.print(f"[bold]IC matcher:[/bold] {ic.name} → {len(ic_pairs)} pairs found")
    if ic_pairs:
        for p in ic_pairs[:5]:
            console.print(
                f"  [dim]{p.from_entity_id:12s}[/dim] → "
                f"[dim]{p.to_entity_id:12s}[/dim] "
                f"[yellow]{p.amount:>12}[/yellow] {p.currency_pair} "
                f"({p.from_entry_id} ↔ {p.to_entry_id})"
            )
        if len(ic_pairs) > 5:
            console.print(f"  [dim]… +{len(ic_pairs) - 5} more[/dim]")
    console.print()
    if overlap.get("has_overlap"):
        console.print(f"[bold]Multi-tz overlap windows ({period_end}):[/bold]")
        for w in overlap.get("windows", []):
            console.print(
                f"  [magenta]{w.get('start_utc')} → {w.get('end_utc')}[/magenta] "
                f"(closed: {', '.join(w.get('entities_closed', []))})"
            )
    else:
        console.print("[dim]No multi-tz overlap windows (single-entity or aligned cutoffs)[/dim]")


@app.command("impact-calc")
def impact_calc(
    seed_pack: str = typer.Option(
        "saas",
        "--seed-pack",
        help="Seed pack to ground the impact calc in (saas|acme|holdco|fintech|jp-multi|apac-holdco).",
    ),
    fte_count: int = typer.Option(
        5,
        "--fte-count",
        help="Finance-team FTE count used to spread saved hours.",
    ),
    hourly_rate_usd: str = typer.Option(
        "125",
        "--hourly-rate-usd",
        help="Fully-loaded hourly cost per FTE (USD).",
    ),
    close_days: int = typer.Option(
        6,
        "--close-days",
        help="Business days the close takes today; used for sensitivity tooling.",
    ),
    out: str = typer.Option(
        "",
        "--out",
        help="Path to write the JSON report (omit → stdout).",
    ),
) -> None:
    """Compute the close-cycle impact of closegate against a seed pack.

    Outputs a JSON report with: time savings (hours/year, $/year), cost,
    ROI%, payback months, the SOC 2 evidence outputs the pack produces,
    and citation anchors for every number. Reproducible: same inputs →
    same outputs.

    Powers (a) `make case-study` (regenerates case-study markdown from
    live runs), (b) the `/api/impact-calc` endpoint that drives the
    workspace's RoiWidget, and (c) ad-hoc CFO-pitch math.
    """
    from decimal import Decimal as _Decimal

    from closegate_engine.impact import ImpactInputs, calculate

    inputs = ImpactInputs(
        pack=seed_pack,
        fte_count=fte_count,
        hourly_rate_usd=_Decimal(hourly_rate_usd),
        close_days=close_days,
    )
    report = calculate(inputs)

    blob = json.dumps(report.to_dict(), indent=2)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(blob)
        console.print(f"[green]✓ wrote impact report to {out}[/green]")
    else:
        console.print(blob)


def _entries_count(cx: sqlite3.Connection) -> int:
    return cx.execute("SELECT COUNT(*) FROM entries").fetchone()[0]


@app.command()
def seed(
    pack: str = typer.Option(
        "",
        "--pack",
        "-p",
        help=(
            "Synthetic seed pack to load: 'saas', 'acme', 'holdco', 'fintech'. "
            "When set, loads from 'seeds/<pack>/' instead of the default "
            "CLOSEGATE_SEED_DIR (typically './seed/'). The four packs differ "
            "by company shape, materiality threshold, and multi-tz / multi-"
            "entity coverage; see documentation/policy-library/."
        ),
    ),
    seed_dir: str = typer.Option(
        "",
        "--seed-dir",
        help=(
            "Override the seed source directory directly. Mutually exclusive "
            "with --pack. Useful when developing a custom seed pack outside "
            "the bundled 'seeds/<pack>/' tree."
        ),
    ),
) -> None:
    """Load seed JSON into data/recon.db. Idempotent.

    Without flags, loads the legacy single-pack at ./seed/ (the canonical
    M0 demo pack). Pass --pack to load one of the four synthetic packs
    under ./seeds/<pack>/; pass --seed-dir for a fully custom path.
    """
    if pack and seed_dir:
        console.print("[red]✗ --pack and --seed-dir are mutually exclusive[/red]")
        raise typer.Exit(code=1)

    settings = load_settings()
    if pack:
        valid = {"saas", "acme", "holdco", "fintech"}
        if pack not in valid:
            console.print(f"[red]✗ unknown pack {pack!r}; expected one of {sorted(valid)}[/red]")
            raise typer.Exit(code=1)
        pack_dir = Path("seeds") / pack
        if not pack_dir.is_dir():
            console.print(
                f"[red]✗ seed pack directory not found: {pack_dir}[/red]\n"
                "  Run `python -m seeds.generator --pack {pack} --seed 42` first."
            )
            raise typer.Exit(code=1)
        settings = settings.model_copy(update={"seed_dir": pack_dir})
    elif seed_dir:
        custom = Path(seed_dir)
        if not custom.is_dir():
            console.print(f"[red]✗ seed directory not found: {custom}[/red]")
            raise typer.Exit(code=1)
        settings = settings.model_copy(update={"seed_dir": custom})

    cx = dbmod.connect(settings.db_path)
    dbmod.apply_schema(cx)
    counts = load_entries_into_db(cx, settings)
    total = _entries_count(cx)
    cx.close()
    label = f" [{pack}]" if pack else (f" [{seed_dir}]" if seed_dir else "")
    console.print(
        f"[green]✓[/green] Seeded{label} {counts['gl']} GL + {counts['sl']} SL "
        f"(new). entries table now has {total} rows."
    )


@app.command()
def reset(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    keep_actors: bool = typer.Option(False, help="Preserve the actors table."),
) -> None:
    """Drop data/recon.db and reseed. DESTRUCTIVE."""
    settings = load_settings()
    if not yes:
        confirm = typer.confirm(f"Delete {settings.db_path} and reseed?")
        if not confirm:
            console.print("[yellow]aborted[/yellow]")
            raise typer.Exit(code=1)
    if keep_actors and settings.db_path.exists():
        # Future phase: snapshot actors table before delete and restore after.
        console.print("[yellow]--keep-actors not yet implemented; performing full reset.[/yellow]")
    if settings.db_path.exists():
        settings.db_path.unlink()
        wal = settings.db_path.with_suffix(settings.db_path.suffix + "-wal")
        shm = settings.db_path.with_suffix(settings.db_path.suffix + "-shm")
        for f in (wal, shm):
            if f.exists():
                f.unlink()
    seed()


@app.command()
def validate() -> None:
    """Pre-flight: schema, seed sha256s, spec parses, triggers fire.

    Exits non-zero on any failure. This is the gate every other operator
    command should be preceded by in CI/scripts.
    """
    settings = load_settings()
    failed: list[str] = []

    # 1. Spec parses (and derives all fields).
    try:
        spec = load_matching_spec(settings.matching_spec_path)
        console.print("[green]✓[/green] matching_spec.json parses")
        console.print(
            f"    materiality=${spec.materiality_threshold_usd:,.0f}, "
            f"always_human={spec.always_human_accounts}, "
            f"fuzzy=$ {spec.fuzzy_amount_tolerance_usd}/{spec.fuzzy_amount_tolerance_pct:.3%}, "
            f"multi=${spec.multi_sum_tolerance_usd}, aged={spec.aged_exception_business_days}d"
        )
    except Exception as exc:
        failed.append(f"matching_spec parse: {exc}")
        console.print(f"[red]✗[/red] matching_spec.json: {exc}")

    # 2. Seed file sha256s.
    try:
        shas = seed_sha_summary(settings)
        console.print("[green]✓[/green] seed/* sha256s")
        for name, sha in shas.items():
            console.print(f"    {name}: {sha[:16]}…")
    except Exception as exc:
        failed.append(f"seed sha256: {exc}")
        console.print(f"[red]✗[/red] seed sha256: {exc}")

    # 3. DB schema applied (and entries loaded if `seed` was run).
    if not settings.db_path.exists():
        failed.append("DB missing: run `closegate-engine seed` first")
        console.print(f"[red]✗[/red] {settings.db_path} not found — run `seed` first")
    else:
        cx = dbmod.connect(settings.db_path)
        try:
            tables = {r[0] for r in cx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"actors", "entries", "matches", "audit_events"}
            missing = required - tables
            if missing:
                failed.append(f"missing tables: {missing}")
                console.print(f"[red]✗[/red] missing tables: {missing}")
            else:
                console.print("[green]✓[/green] schema applied (all tables present)")

            n_entries = _entries_count(cx)
            console.print(f"[green]✓[/green] entries loaded: {n_entries}")

            # 4. Append-only triggers fire.
            cx.execute(
                "INSERT INTO audit_events(actor_id, event_type) VALUES (?, ?)",
                ("engine:v1", "VALIDATE_PROBE"),
            )
            audit_id = cx.execute("SELECT last_insert_rowid()").fetchone()[0]
            try:
                cx.execute("UPDATE audit_events SET rationale='x' WHERE id=?", (audit_id,))
                failed.append("audit_no_update trigger missing")
                console.print("[red]✗[/red] audit_events accepted UPDATE — trigger missing")
            except sqlite3.IntegrityError:
                console.print("[green]✓[/green] audit_no_update trigger fires")
            try:
                cx.execute("DELETE FROM audit_events WHERE id=?", (audit_id,))
                failed.append("audit_no_delete trigger missing")
                console.print("[red]✗[/red] audit_events accepted DELETE — trigger missing")
            except sqlite3.IntegrityError:
                console.print("[green]✓[/green] audit_no_delete trigger fires")
        finally:
            cx.close()

    if failed:
        console.print(f"\n[red bold]VALIDATION FAILED[/red bold] ({len(failed)} issue(s))")
        for f in failed:
            console.print(f"  - {f}")
        raise typer.Exit(code=1)
    console.print("\n[green bold]✓ VALIDATION PASSED[/green bold]")


@app.command("policy-migrate")
def policy_migrate(
    path: Path = typer.Argument(
        ...,
        help="Path to your policy.yaml — backed up to <name>.v<from>.bak before write.",
    ),
    target: str | None = typer.Option(
        None,
        "--to",
        help="Target schema version (default: latest registered).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print what would change without writing.",
    ),
) -> None:
    """Walk a policy.yaml from its current schema-version to the latest.

    Each registered migration is idempotent — re-running on an already-
    upgraded file is a no-op. The previous version is preserved as
    ``<name>.v<from>.bak`` next to the original.

    See ``closegate_policy.migrations.registered_migrations()`` for the
    chain.
    """
    from closegate_policy.migrations import migrate_file

    if not path.is_file():
        console.print(f"[red]✗ {path} not found[/red]")
        raise typer.Exit(1)

    summary = migrate_file(path, target=target, dry_run=dry_run)

    if summary.no_op:
        console.print(
            f"[green]✓ {path} already at version {summary.from_version} — no migration needed.[/green]"
        )
        return

    console.print(f"[bold]{path}[/bold]: {summary.from_version} → {summary.to_version}")
    console.print()
    console.print("[bold]Steps applied:[/bold]")
    for step in summary.steps_applied:
        console.print(f"  • {step}")
    console.print()
    console.print("[bold]Changes:[/bold]")
    for change in summary.changes:
        console.print(f"  • {change}")
    console.print()
    if dry_run:
        console.print("[yellow](dry-run — no files written)[/yellow]")
    else:
        backup = path.with_suffix(path.suffix + f".v{summary.from_version}.bak")
        console.print(f"[green]✓ Wrote upgraded {path}[/green]")
        console.print(f"  Backup: {backup}")


@app.command()
def policy() -> None:
    """Print the parsed MatchingSpec, including derived fields and verbatim rules."""
    settings = load_settings()
    spec = load_matching_spec(settings.matching_spec_path)
    console.print("[bold]MatchingSpec[/bold] (parsed from", settings.matching_spec_path, ")")
    console.print(f"  version: {spec.version}")
    console.print(f"  materiality_threshold_usd: ${spec.materiality_threshold_usd:,.0f}")
    console.print()
    console.print("[bold]Override policy (verbatim)[/bold]")
    console.print(f"  {spec.override_policy}")
    console.print()
    console.print(
        "[bold]Constraint hard rules (verbatim, source: matching_spec.json#/constraint_hard_rules)[/bold]"
    )
    for i, rule in enumerate(spec.constraint_hard_rules):
        console.print(f"  [{i}] {rule}")
    console.print()
    console.print("[bold]Strategies[/bold]")
    table = Table(show_lines=False)
    table.add_column("name")
    table.add_column("auto_confirm")
    table.add_column("limit")
    table.add_column("description")
    for s in spec.strategies:
        table.add_row(
            s.name,
            "yes" if s.auto_confirm else "no",
            f"${s.auto_confirm_limit_usd:,.0f}" if s.auto_confirm_limit_usd else "—",
            s.description,
        )
    console.print(table)
    console.print()
    console.print("[bold]Derived[/bold] (parsed from rule/description text)")
    console.print(f"  always_human_accounts: {spec.always_human_accounts}")
    console.print(
        f"  fuzzy: ${spec.fuzzy_amount_tolerance_usd} or {spec.fuzzy_amount_tolerance_pct:.3%}"
    )
    console.print(f"  multi sum tolerance: ${spec.multi_sum_tolerance_usd}")
    console.print(f"  aged exception business days: {spec.aged_exception_business_days}")


@audit_app.command("verify")
def audit_verify() -> None:
    """Actively assert audit_events triggers reject UPDATE and DELETE."""
    settings = load_settings()
    if not settings.db_path.exists():
        console.print("[red]✗[/red] DB missing — run `seed` first")
        raise typer.Exit(code=1)
    cx = dbmod.connect(settings.db_path)
    try:
        cx.execute(
            "INSERT INTO audit_events(actor_id, event_type) VALUES (?, ?)",
            ("engine:v1", "AUDIT_VERIFY_PROBE"),
        )
        audit_id = cx.execute("SELECT last_insert_rowid()").fetchone()[0]
        ok = True
        try:
            cx.execute("UPDATE audit_events SET rationale='x' WHERE id=?", (audit_id,))
            console.print("[red]✗[/red] UPDATE on audit_events succeeded (trigger missing)")
            ok = False
        except sqlite3.IntegrityError as exc:
            console.print(f"[green]✓[/green] UPDATE blocked: {exc}")
        try:
            cx.execute("DELETE FROM audit_events WHERE id=?", (audit_id,))
            console.print("[red]✗[/red] DELETE on audit_events succeeded (trigger missing)")
            ok = False
        except sqlite3.IntegrityError as exc:
            console.print(f"[green]✓[/green] DELETE blocked: {exc}")
        if not ok:
            raise typer.Exit(code=1)
    finally:
        cx.close()


@audit_app.command("tail")
def audit_tail(n: int = typer.Option(50, "-n", help="Number of events to show.")) -> None:
    """Print the last N audit events."""
    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    rows = cx.execute(
        "SELECT id, ts, actor_id, event_type, match_id, rationale FROM audit_events "
        "ORDER BY id DESC LIMIT ?",
        (n,),
    ).fetchall()
    cx.close()
    table = Table()
    for col in ("id", "ts", "actor", "event", "match", "rationale"):
        table.add_column(col)
    for r in reversed(rows):
        table.add_row(
            str(r["id"]),
            r["ts"],
            r["actor_id"],
            r["event_type"],
            r["match_id"] or "—",
            (r["rationale"] or "")[:60],
        )
    console.print(table)


@app.command("recon")
def recon_run() -> None:
    """Run a recon pass. Persists proposals, auto-confirms where the policy allows."""
    settings = load_settings()
    spec = load_matching_spec(settings.matching_spec_path)
    service = ReconciliationService(settings, spec)
    actor = Actor(id="engine:v1", kind=ActorKind.ENGINE, display_name="Reconciliation Engine v1")
    result = service.run_recon_pass(actor)
    console.print(
        f"[green]✓[/green] Recon pass complete\n"
        f"    proposed:           {len(result.matches_proposed)}\n"
        f"    auto-confirmed:     {len(result.auto_confirmed)}\n"
        f"    requires approval:  {len(result.requires_approval)}\n"
        f"    GLs unmatched:      {len(result.exceptions)}"
    )
    for entry_id, reason in result.fx_errors.items():
        console.print(f"    {entry_id}: {reason}", markup=False)
    if result.requires_approval:
        console.print("\n[bold]Awaiting approval[/bold]")
        table = Table()
        for col in ("match_id", "type", "amount_usd", "reason", "rule_source"):
            table.add_column(col)
        for m, clause in result.requires_approval:
            table.add_row(
                m.id,
                m.match_type.value,
                f"${m.amount_usd:,.2f}",
                clause.reason.value,
                clause.rule_source,
            )
        console.print(table)


@app.command("state")
def state_show() -> None:
    """Print KPIs: entry-state and match-state counts."""
    settings = load_settings()
    spec = load_matching_spec(settings.matching_spec_path)
    service = ReconciliationService(settings, spec)
    counts = service.state_counts()
    console.print("[bold]Entries[/bold]")
    for state, n in sorted(counts["entries"].items()):
        console.print(f"  {state:18s} {n:>4d}")
    console.print("[bold]Matches[/bold]")
    if counts["matches"]:
        for state, n in sorted(counts["matches"].items()):
            console.print(f"  {state:18s} {n:>4d}")
    else:
        console.print("  (no matches yet)")


@mcp_app.command("serve")
def mcp_serve(
    transport: str = typer.Option(
        "http", help="stdio (desktop clients) | http (streamable HTTP at /mcp)"
    ),
    port: int = typer.Option(8001),
    host: str = typer.Option("127.0.0.1"),
) -> None:
    """Start the MCP server (stdio or streamable-http transport)."""
    if transport == "stdio":
        from closegate_engine.mcp_server.transport import run_stdio

        run_stdio()
    elif transport in ("http", "streamable-http"):
        from closegate_engine.mcp_server.transport import run_http

        console.print(f"[green]→[/green] MCP HTTP serving on http://{host}:{port}/mcp")
        console.print("    actor identity is read from the X-Actor-Id header per request.")
        if load_settings().mcp_auth_token is not None:
            console.print("    bearer-token auth is ON (CLOSEGATE_MCP_AUTH_TOKEN).")
        run_http(host=host, port=port)
    else:
        console.print(f"[red]✗[/red] unknown transport: {transport!r} (use stdio|http)")
        raise typer.Exit(code=1)


@mcp_app.command("inspect")
def mcp_inspect() -> None:
    """List the registered tools (with tier and hints), prompts and resources."""
    import asyncio

    from rich.table import Table

    from closegate_engine.mcp_server.catalog import TIER_META_KEY
    from closegate_engine.mcp_server.server import build_app

    app_, _service = build_app()
    tools = asyncio.run(app_.list_tools())
    prompts = asyncio.run(app_.list_prompts())
    resources = asyncio.run(app_.list_resources())
    templates = asyncio.run(app_.list_resource_templates())
    console.print(
        f"[bold]MCP server: {app_.name}[/bold]  "
        f"{len(tools)} tools · {len(prompts)} prompts · "
        f"{len(resources)} resources · {len(templates)} resource templates"
    )
    table = Table(title="Tools", title_justify="left", show_lines=False)
    table.add_column("tool", style="bold")
    table.add_column("tier")
    table.add_column("hints")
    table.add_column("title")
    for t in tools:
        ann = t.annotations
        hints = []
        if ann is not None:
            if ann.readOnlyHint:
                hints.append("read-only")
            if ann.destructiveHint:
                hints.append("destructive")
            if ann.idempotentHint and not ann.readOnlyHint:
                hints.append("idempotent")
            if ann.openWorldHint:
                hints.append("open-world")
        tier = (t.meta or {}).get(TIER_META_KEY, "?")
        table.add_row(t.name, tier, ", ".join(hints), t.title or "")
    console.print(table)
    console.print("\n[bold]Prompts[/bold]")
    for p in prompts:
        console.print(f"  - {p.name}: {p.description or ''}")
    console.print("\n[bold]Static resources[/bold]")
    for r in resources:
        console.print(f"  - {r.uri}")
    console.print("\n[bold]Resource templates[/bold]")
    for t in templates:
        console.print(f"  - {t.uriTemplate}")


# ---------------------------------------------------------------------------
# SOC 2 evidence + monitoring (M7 B.2 + B.3)
# ---------------------------------------------------------------------------


@app.command("audit-evidence-export")
def audit_evidence_export(
    since: str = typer.Option(..., help="ISO-8601 start of window (inclusive). e.g. 2026-01-01"),
    until: str = typer.Option(..., help="ISO-8601 end of window (exclusive). e.g. 2026-04-01"),
    sample_size: int = typer.Option(500, help="Audit-log sample size"),
    out: Path = typer.Option(Path("evidence.zip"), help="Path to write the zip bundle"),
) -> None:
    """Bundle the SOC 2 PBC artifacts for a window into a single zip.

    Reads from the local SQLite (audit_events, outbox_events), git
    history (policy.yaml versions), and evals/results/. No network
    access; safe to run during an audit walkthrough.

    The zip contains: audit_events_sample.csv, actors.csv,
    outbox_dead_letters.csv, policy_yaml_versions.json, eval_runs.json,
    sweeper_runs.csv, README.md (TSC mapping).
    """
    from closegate_engine.soc2 import build_evidence_bundle, write_evidence_zip

    settings = load_settings()
    db_path = Path(settings.db_path)
    if not db_path.is_file():
        console.print(f"[red]✗[/red] database not found at {db_path}")
        raise typer.Exit(code=1)

    repo_root = Path.cwd()
    bundle = build_evidence_bundle(
        db_path=db_path,
        repo_root=repo_root,
        since=since,
        until=until,
        sample_size=sample_size,
    )
    write_evidence_zip(bundle, out)
    console.print(f"[green]✓[/green] wrote {len(bundle.files)} files to {out}")
    for name, data in bundle.files.items():
        console.print(f"    · {name} ({len(data)} bytes)")


@app.command("soc2-monitor")
def soc2_monitor(
    out: Path = typer.Option(
        Path("soc2-monitor.json"),
        help="Path to write the monitor JSON artifact",
    ),
    slack_webhook: str | None = typer.Option(
        None,
        envvar="CLOSEGATE_SLACK_HOOK",
        help="Optional Slack webhook URL — posts on regression",
    ),
    fail_on_regression: bool = typer.Option(
        True,
        help="Exit with code 2 when any deterministic dimension is FAIL/MISSING",
    ),
) -> None:
    """Type 2 continuous-monitoring artifact for SOC 2 CC4.2.

    Reads ``evals/results/latest/summary.json`` + judges the
    deterministic dimensions (matching_accuracy, policy_enforcement,
    latency) against thresholds. Writes a JSON artifact + optionally
    posts to Slack on regression.

    Intended to run nightly via GitHub Actions or cron. Pairs with
    ``audit-evidence-export`` for the auditor walkthrough.
    """
    from closegate_engine.soc2 import evaluate_monitor, post_to_slack

    repo_root = Path.cwd()
    report = evaluate_monitor(repo_root)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.to_dict(), indent=2))

    for row in report.deterministic_rows:
        icon = {
            "OK": "[green]✓[/green]",
            "FAIL": "[red]✗[/red]",
            "MISSING": "[yellow]?[/yellow]",
            "SKIPPED": "[blue]·[/blue]",
        }.get(row.status, " ")
        console.print(f"  {icon} {row.dimension}: {row.status} — {row.headline}")

    if not report.overall_ok and slack_webhook:
        post_to_slack(slack_webhook, report)

    if not report.overall_ok and fail_on_regression:
        console.print(f"[red]→[/red] SOC 2 monitor failed: see {out}")
        raise typer.Exit(code=2)
    console.print(f"[green]✓[/green] monitor artifact: {out}")


if __name__ == "__main__":
    app()
