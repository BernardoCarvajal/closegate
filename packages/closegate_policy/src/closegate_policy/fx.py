"""FX rate adapters — extensible Protocol + registry (M7 D).

closegate's M0–M6 code carried a hardcoded ``fixed_fx_eur_usd =
Decimal("1.10")`` for the single EUR/USD pair. That worked for the
holdco demo seed but every real multi-jurisdiction deployment needs
multi-pair, configurable, and ideally live-quoted FX.

This module ships the **adapter Protocol** + three implementations
that mirror the established ``IngestionAdapter`` / ``AuthBackend`` /
``CalendarAdapter`` patterns:

- :class:`FixedRateAdapter` (default) — per-pair table loaded from
  ``policy.yaml``'s ``fx_rates:`` block (or programmatically). Fully
  deterministic; ideal for tests, air-gapped pilots, and reference
  workflows where reproducibility matters more than freshness.
- :class:`EcbDailyRatesAdapter` — fetches the ECB's free public
  reference rates XML once per day. No API key. Best-fit for most
  pilot deployments that need accurate cross-rates without committing
  to a paid feed.
- :class:`OpenExchangeRatesAdapter` — scaffold for the openexchangerates.org
  paid API. Raises :class:`NotImplementedError` until adopters wire
  their API key; the Protocol contract is what's stable.

Adopters extend by subclassing :class:`FxRateAdapter` for sources we
don't ship out of the box (Bloomberg, Reuters Eikon, your treasury
desk's own rate provider, on-prem rate servers).

Configurable via the ``CLOSEGATE_FX_ADAPTER`` env var (or programmatically
via :func:`register_fx_adapter`).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from .clock import gate_now_utc

logger = logging.getLogger("closegate_policy.fx")


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FxRate:
    """One rate lookup result.

    ``rate`` is the multiplier to convert one unit of ``from_currency``
    to ``to_currency``. ``as_of`` is the rate's effective date — for
    fixed-table adapters this matches the requested date; for live
    feeds it's the most recent date the source published.

    ``source`` is the adapter's ``name`` field — kept on the result so
    audit logs record which rate source produced the conversion.
    """

    from_currency: str
    to_currency: str
    rate: Decimal
    as_of: date
    source: str


@dataclass(frozen=True)
class AdapterHealth:
    """Health probe result. Mirrors :class:`closegate_engine.ingest.base.AdapterHealth`."""

    name: str
    healthy: bool
    reason: str | None = None
    last_success_utc: datetime | None = None


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class FxRateError(LookupError):
    """Raised when an FX adapter cannot satisfy a rate request.

    Use cases: unsupported currency pair, no data for the requested
    date, upstream API unreachable. The gate / matcher converts these
    into ``EXCEPTION`` outcomes rather than crashing the close.
    """


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class FxRateAdapter(Protocol):
    """The FX adapter Protocol every implementation conforms to.

    Stateless and side-effect-free from closegate's perspective —
    implementations may cache rates internally (live feeds will), but
    must not write to closegate's stores. The adapter's only job is to
    answer "what's the rate from X to Y on date Z?"

    Implementations MUST return the **same currency code in both
    directions** as a multiplicative inverse-pair: if `get_rate("EUR",
    "USD", d) = 1.10`, then `get_rate("USD", "EUR", d) = 1/1.10`.
    `FixedRateAdapter` handles this; live-feed adapters get it for
    free from the source.
    """

    name: str

    def get_rate(
        self,
        from_currency: str,
        to_currency: str,
        as_of: date,
    ) -> FxRate: ...

    def health(self) -> AdapterHealth: ...


# ---------------------------------------------------------------------------
# Implementations
# ---------------------------------------------------------------------------


@dataclass
class FixedRateAdapter:
    """Per-pair static FX table. Default adapter.

    Rates load from a dict (typically read from ``policy.yaml``'s
    ``fx_rates:`` section at startup). Lookups are exact + reversed:
    looking up ``("EUR", "USD")`` returns the stored rate; looking up
    ``("USD", "EUR")`` returns ``1 / stored_rate``. Same-currency
    lookups return ``1.0`` without a table entry.

    Best-fit when:
    - Reproducibility matters more than freshness (tests, eval harness,
      reference workflows that get re-run for an auditor)
    - Air-gapped / regulated environment where outbound HTTP is banned
    - The deployment uses a daily-snapshot pattern: the controller
      manually pins the day's rates into ``policy.yaml`` and commits
      the change as part of close
    """

    name: str = "fixed"
    rates: dict[tuple[str, str], Decimal] = field(default_factory=dict)

    @classmethod
    def from_pair_strings(
        cls,
        pairs: dict[str, str | Decimal] | None = None,
    ) -> FixedRateAdapter:
        """Build from ``{"EUR:USD": "1.10", ...}`` strings (the policy.yaml shape)."""
        rates: dict[tuple[str, str], Decimal] = {}
        for key, value in (pairs or {}).items():
            try:
                src, dst = key.split(":", 1)
            except ValueError as exc:
                raise FxRateError(
                    f"FixedRateAdapter pair {key!r} must use 'FROM:TO' format"
                ) from exc
            rates[(src.upper(), dst.upper())] = Decimal(str(value))
        return cls(rates=rates)

    def get_rate(
        self,
        from_currency: str,
        to_currency: str,
        as_of: date,
    ) -> FxRate:
        src = from_currency.upper()
        dst = to_currency.upper()
        if src == dst:
            return FxRate(src, dst, Decimal("1"), as_of, self.name)
        if (src, dst) in self.rates:
            return FxRate(src, dst, self.rates[(src, dst)], as_of, self.name)
        if (dst, src) in self.rates:
            return FxRate(src, dst, Decimal("1") / self.rates[(dst, src)], as_of, self.name)
        raise FxRateError(
            f"no fixed FX rate for {src} → {dst}. Add the pair to "
            "policy.yaml's `fx_rates:` block, or switch to a live "
            "adapter via CLOSEGATE_FX_ADAPTER."
        )

    def health(self) -> AdapterHealth:
        return AdapterHealth(
            name=self.name,
            healthy=True,
            reason=f"{len(self.rates)} pairs loaded",
        )


@dataclass
class EcbDailyRatesAdapter:
    """ECB euro foreign exchange reference rates — free public XML feed.

    Source: https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml
    Updated once per business day at ~16:00 CET. All rates quoted with
    EUR as base; cross-rates derived locally.

    Best-fit when:
    - You want accurate daily rates without committing to a paid feed
    - Eurozone-rooted operations (the ECB list covers ~30 currencies
      including USD, GBP, JPY, AUD, CAD, INR, SGD, CHF, NOK, SEK, ...)
    - One-process-per-engine deployments (the in-memory cache is
      not shared across replicas; production-multi-replica deployments
      should cache to disk or use the paid adapter)

    Cache recent publications for 24 hours. Load the full history on
    demand for earlier dates. A warm cache can survive a refresh failure,
    but the publication must still be within max_gap_days of the request.
    """

    name: str = "ecb_daily"
    ttl_seconds: int = 24 * 60 * 60
    timeout_seconds: float = 10.0
    max_gap_days: int = 4

    _cache_loaded_at: datetime | None = field(default=None, init=False, repr=False)
    _history: dict[date, dict[str, Decimal]] = field(default_factory=dict, init=False, repr=False)
    _full_history: bool = field(default=False, init=False, repr=False)

    ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"
    ECB_HISTORY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.xml"

    def get_rate(
        self,
        from_currency: str,
        to_currency: str,
        as_of: date,
    ) -> FxRate:
        if as_of > gate_now_utc().date():
            raise FxRateError(f"Cannot request a future ECB rate for {as_of}")
        src = from_currency.upper()
        dst = to_currency.upper()
        if src == dst:
            return FxRate(src, dst, Decimal("1"), as_of, self.name)

        self._ensure_cache(as_of)
        published = max((day for day in self._history if day <= as_of), default=None)
        if published is None:
            raise FxRateError(f"No ECB publication on or before {as_of}")
        if (as_of - published).days > self.max_gap_days:
            raise FxRateError(
                f"ECB publication {published} is more than {self.max_gap_days} days before {as_of}"
            )

        rates = self._history[published]
        for currency in (src, dst):
            if currency not in rates:
                raise FxRateError(f"ECB feed does not publish a rate for {currency} on {published}")
        return FxRate(src, dst, rates[dst] / rates[src], published, self.name)

    def _fetch(self, url: str) -> dict[date, dict[str, Decimal]]:
        try:
            import httpx

            resp = httpx.get(url, timeout=self.timeout_seconds)
            resp.raise_for_status()
            return _parse_ecb_xml(resp.text)
        except Exception as exc:
            raise FxRateError(f"ECB feed unreachable: {exc}") from exc

    def _ensure_cache(self, as_of: date) -> None:
        now = gate_now_utc()
        if (
            self._cache_loaded_at is None
            or (now - self._cache_loaded_at).total_seconds() >= self.ttl_seconds
        ):
            try:
                self._history = self._fetch(self.ECB_URL)
            except FxRateError as exc:
                if not self._history:
                    raise
                logger.warning("Using cached ECB publications: %s", exc)
            else:
                self._cache_loaded_at = now
                self._full_history = False

        if not self._full_history and as_of < min(self._history):
            self._history = self._fetch(self.ECB_HISTORY_URL) | self._history
            self._full_history = True

    def health(self) -> AdapterHealth:

        if self._cache_loaded_at is None:
            return AdapterHealth(
                name=self.name,
                healthy=False,
                reason="cache cold; first lookup will fetch",
            )
        return AdapterHealth(
            name=self.name,
            healthy=True,
            reason=f"cache loaded at {self._cache_loaded_at.isoformat()}",
            last_success_utc=self._cache_loaded_at,
        )


def _parse_ecb_xml(xml_text: str) -> dict[date, dict[str, Decimal]]:
    """Index the ECB's EUR-based quotes by publication date, independent of feed order."""
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml_text)
    ns = {"ecb": "http://www.ecb.int/vocabulary/2002-08-01/eurofxref"}
    history = {}
    for day in root.findall("ecb:Cube/ecb:Cube[@time]", ns):
        rates = {"EUR": Decimal("1")}
        for cube in day.findall("ecb:Cube", ns):
            currency = cube.get("currency")
            rate = cube.get("rate")
            if currency and rate:
                rates[currency.upper()] = Decimal(rate)
        history[date.fromisoformat(day.attrib["time"])] = rates
    if not history:
        raise FxRateError("ECB XML missing the dated Cube element")
    return history


@dataclass
class OpenExchangeRatesAdapter:
    """openexchangerates.org paid API — scaffold (adopter wires the key).

    Best-fit when:
    - You need rates with minute-level freshness
    - You need historical rates (the free ECB feed is daily-only)
    - You're already paying for OXR for other purposes

    Wiring (adopter task):

    1. Sign up at https://openexchangerates.org for an API key
    2. Set ``OPENEXCHANGERATES_APP_ID`` env var
    3. Subclass + override ``get_rate`` with the HTTPS GET to
       ``/api/historical/{date}.json?app_id={key}&base={from_ccy}``
    """

    name: str = "open_exchange_rates"
    api_key_env: str = "OPENEXCHANGERATES_APP_ID"
    base_url: str = "https://openexchangerates.org/api"

    def get_rate(
        self,
        from_currency: str,
        to_currency: str,
        as_of: date,
    ) -> FxRate:
        if not os.environ.get(self.api_key_env):
            raise FxRateError(
                f"{self.api_key_env} not set. Configure or switch to a "
                f"different adapter via CLOSEGATE_FX_ADAPTER."
            )
        raise NotImplementedError(
            "OpenExchangeRatesAdapter.get_rate is a scaffold. Subclass and "
            "wire to the OXR /historical endpoint — see the module docstring "
            "or documentation/reference/fx-adapters.md for the pattern."
        )

    def health(self) -> AdapterHealth:
        if not os.environ.get(self.api_key_env):
            return AdapterHealth(
                name=self.name,
                healthy=False,
                reason=f"{self.api_key_env} not set",
            )
        return AdapterHealth(
            name=self.name,
            healthy=False,
            reason="scaffold — get_rate raises NotImplementedError",
        )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


_REGISTRY: dict[str, FxRateAdapter] = {
    "fixed": FixedRateAdapter(),
    "ecb_daily": EcbDailyRatesAdapter(),
    "open_exchange_rates": OpenExchangeRatesAdapter(),
}


def register_fx_adapter(name: str, adapter: FxRateAdapter) -> None:
    """Register a custom FX adapter (Bloomberg, Reuters, in-house feed)."""
    _REGISTRY[name] = adapter


def get_fx_adapter(name: str | None = None) -> FxRateAdapter:
    """Resolve an FX adapter by name.

    If ``name`` is None, reads ``CLOSEGATE_FX_ADAPTER`` from the
    environment, defaulting to ``fixed`` (the M0–M6 behaviour).

    The default ``fixed`` adapter has an empty rate table; callers
    populate it from ``policy.yaml`` at startup. Don't expect cross-
    currency conversion to work out of the box on the default; the
    engine's bootstrap code calls
    :meth:`FixedRateAdapter.from_pair_strings` with the policy data.
    """
    resolved = name or os.environ.get("CLOSEGATE_FX_ADAPTER", "fixed")
    if resolved not in _REGISTRY:
        raise KeyError(
            f"Unknown FX adapter {resolved!r}. "
            f"Registered: {sorted(_REGISTRY)}. "
            f"Adopters subclass + register via register_fx_adapter()."
        )
    return _REGISTRY[resolved]


def configure_fixed_rates(pairs: dict[str, str | Decimal]) -> FixedRateAdapter:
    """Convenience: build + register a FixedRateAdapter from policy.yaml.

    The engine's startup code calls this after parsing policy.yaml's
    ``fx_rates:`` block. Subsequent ``get_fx_adapter("fixed")`` calls
    return the now-populated adapter.
    """
    adapter = FixedRateAdapter.from_pair_strings(pairs)
    register_fx_adapter("fixed", adapter)
    return adapter
