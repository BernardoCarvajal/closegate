# Changelog

All notable changes to closegate are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); closegate follows the FastAPI / Pydantic pre-1.0 versioning policy (see [ROADMAP.md](ROADMAP.md#versioning-policy-pre-10)) — `0.x.y` minor bumps may contain breaking changes; patch releases are additive only. Pin tight in your dependencies (`closegate-policy==0.X.Y`) until 1.0.

## [Unreleased]

### Added

- **MCP server.** Every tool now has a human title, MCP tool annotations
  (`readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`, derived
  from the tier) and its tier in `_meta["group.esploro.closegate/tier"]`. Every
  parameter is described in the input schema, with `enum`s for `match_type` and
  `resolution`. Descriptions are dedented docstrings.
- **MCP prompts:** `close_reconciliation`, `investigate_entry`, `review_escalations`,
  `ap_invoice_review`.
- **MCP HTTP auth:** optional `CLOSEGATE_MCP_AUTH_TOKEN` requires
  `Authorization: Bearer` on every request except `/healthz`. The bundled agent sends it
  when set, and a warning is logged when HTTP binds off-loopback without it.
- **Zero-setup stdio.** `closegate-engine` bundles the reference seed data and, when
  `CLOSEGATE_DB_PATH` does not exist, creates and seeds it on first start
  (`CLOSEGATE_MCP_AUTO_SEED=false` to opt out). `uvx ... closegate-engine mcp serve`
  now works from any directory. `CLOSEGATE_DB_PATH` expands `~`.
- `closegate-engine mcp inspect` shows tier, hints and prompts.
- `docker run IMAGE <command>` runs that command (for example the stdio MCP server)
  instead of ignoring the arguments.
- CI workflow (ruff + pytest) and a docs workflow that builds the mkdocs site for
  `docs.esploro.group/closegate/`.

### Changed

- **MCP tool errors are `isError: true` results** carrying `{"error", "error_code"}`
  (`not_found`, `invalid_argument`, `invalid_state`, `sod_violation`). The structured
  payload keeps the `error` key that existing clients read. Policy-gate envelopes
  (`requires_human_approval` / `policy_violation`) are unchanged and are not errors.
- **AP T2/T3 decisions require a human actor.** An `llm:` actor calling
  `ap_approve_invoice_for_payment`, `ap_approve_payment_run` or `ap_submit_payment_run`
  now gets an approval envelope (`reason: llm_actor_requires_human`) instead of
  succeeding when no SoD conflict applied.
- `mcp/server.json` moved to the current registry schema (`2025-12-11`: `registryType`,
  `identifier`, `packageArguments`); closegate-specific fields moved under
  `_meta["io.modelcontextprotocol.registry/publisher-provided"]`. The server name
  `io.github.neul-labs/closegate-engine` is unchanged. `mcp/smithery.yaml` now uses
  Smithery's `startCommand` format.
- `mcp>=1.25,<2` for `closegate-engine`.
- Repo-wide `ruff check` and `ruff format` are clean; a duplicate test name that hid one
  test was fixed.
- `closegate-engine init` lists `seed` before `validate` in its next steps (and in the
  generated project README), since `validate` fails until `seed` has created the
  database, and notes that `ap seed` needs a clone of the repository today.
- Docs: the README, package READMEs, `COMPLIANCE.md` and the audit and auditor pages
  now say what the code does today: nothing installs from PyPI until the next release,
  audit rows do not record the model or a prompt hash, `audit verify` checks the
  append-only triggers rather than replaying decisions, the gate reads
  `matching_spec.json` rather than `policy.yaml`, and `llm:` actors are not yet routed
  to a human above materiality.

### Fixed

- Reconciliation, manual proposals and GL exposure use the entry's FX rate for USD reporting. Missing or stale rates flag the entry for human review. Exact matching respects currency precision (#46).
- ECB conversions now use the latest publication on or before the requested date and reject gaps over four days by default (#47).
- `ROUND_FAT_FINGER` explanations now show the entry's currency code and leave the materiality threshold unlabelled (#44).

### Migration: neul-labs to esploro-group

The repository moved to `github.com/esploro-group/closegate`. Release workflows now
publish container images to `ghcr.io/esploro-group/closegate-{engine,agent,web,demo}`.
No image was ever pushed to `ghcr.io/neul-labs/…`, so earlier docs that referenced it
never resolved. PyPI names are unchanged. Of the 0.1.0 packages, only `closegate` and
`closegate-engine` reached PyPI, and both need `closegate-policy`, which did not. Until
the next release, install from GitHub; see [`mcp/README.md`](mcp/README.md). Details:
[moving from neul-labs](documentation/about/pypi-publishing.md#moving-from-neul-labs-to-esploro-group).

## [0.1.0] — first public release

First public release. Note: only `closegate` and `closegate-engine` were uploaded to PyPI, and no container images were pushed (see Unreleased → Migration).

### Added

- **`closegate-policy`** — the standalone policy chokepoint:
  - Decimal-end-to-end `Money` + ISO 4217 + crypto registry (ROUND_HALF_EVEN default, ROUND_HALF_UP IRS adapter)
  - Per-entity business-day `Calendar` enum with adapters over `holidays` and `pandas_market_calendars` — US_FEDERAL, US_NYSE, US_SIFMA, EU_TARGET2, UK_BACS, JP_BOJ, AU_ASX, CA_TSX, NSE/BSE, civil-day calendars
  - Tier model (T0/T1/T2/T3) + `register_tool` decorator
  - 7 declarative FSMs (match, approval, workflow_run, agent_session, ingestion_job, exception, period_close)
  - `FxRateAdapter` Protocol + registry — three adapters ship (fixed, ECB daily, OpenExchangeRates scaffold) — register your own via `register_fx_adapter`
  - `IntercompanyMatcher` Protocol + registry — `NoOpMatcher`, `AccountCodePairMatcher`, `JsonRulesMatcher`
  - Atomic txn context, advisory locks, outbox worker, aged-exception sweeper

- **`closegate-engine`** — the MCP server + reference workflows:
  - Reconciliation pipeline (exact → multi-to-one → fuzzy)
  - AP 3-way matcher (PO ↔ invoice ↔ goods-receipt) with full SoD chain (requestor → coder → approver → payer)
  - 19 MCP tools tier-routed by reversibility (`mcp/server.json`)
  - Append-only SQLite audit store with `BEFORE UPDATE` / `BEFORE DELETE` triggers
  - 7 vendor ingestion adapters (Stripe, Plaid, Mercury, QuickBooks, NetSuite, Codat, Merge)
  - 11 starter `policy.yaml` libraries (US + UK + EU + JP + IN + AU + CA + holdco + SOX + fintech + saas)
  - `closegate-engine init` — `uvx` bootstrap with `policy/` + seed templates
  - SOC 2 Type 2 monitoring: nightly evidence sweep + `audit-evidence-export` PBC bundle
  - Slack + Teams approval notifiers with deeplink-back

- **`closegate-agent`** — the FastAPI agent loop + HITL approval API:
  - Claude Agent SDK integration with pinned-model support
  - HITL approval inbox + escalation queue
  - Two SSO backends: header-trust (reverse proxy) + native OIDC (authlib)
  - Per-IdP wiring guides for Entra ID, Okta, Google Workspace, Cloudflare Access, SAML via oauth2-proxy

- **`closegate`** — umbrella metapackage that pins the three siblings together

- **Distribution**
  - PyPI publish workflow (`pypi-publish.yml`) — Trusted Publisher (OIDC), `pypi` GitHub Environment with manual-approval rule
  - GHCR + Docker Hub multi-arch image publishing (`docker-publish.yml`) — `linux/amd64` + `linux/arm64`
  - MCP registry manifest (`mcp/server.json`) + Smithery listing (`mcp/smithery.yaml`)
  - LangGraph + Mastra template gallery scaffolds (`templates/langgraph-recon/`, `templates/mastra-recon/`)

### Testing

- 986 passing tests across the workspace
- 4-dimension eval harness (matching accuracy, policy enforcement, adversarial robustness, latency)

[Unreleased]: https://github.com/esploro-group/closegate/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/esploro-group/closegate/releases/tag/v0.1.0
