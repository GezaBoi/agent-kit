"""Price normalized call counters for list-price reporting."""

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from sys import float_info

from tools.usage_records import agent_profiles, text


_RATE_KEYS = {
    "input": "inputPerToken",
    "cache_read": "cacheReadPerToken",
    "cache_write": "cacheWritePerToken",
    "cache_write_long": "cacheWriteLongPerToken",
    "output": "outputPerToken",
}

# Historical comparison estimates used by the usage report, in USD per token.
_CODEX_COMPARISONS = {
    "gpt-6.2-sol": (2e-6, .1e-6, 2.5e-6, 10e-6),
    "gpt-6.2-astra": (8e-6, .8e-6, 10e-6, 40e-6),
}
# Current standard, short-context list prices in USD per million tokens.
# Keep these separate from historical usage comparisons.
_STANDARD_PRICES = {
    ("codex", "gpt-6.3-astra"): (8, .40, 10, 20, 40),
    ("codex", "gpt-6.2-astra"): (8, .40, 10, 20, 40),
    ("codex", "gpt-6.2-sol"): (2, .10, 2.5, 5, 10),
    ("codex", "gpt-6.1-terra"): (1, .05, 1.25, 2.5, 5),
    ("codex", "gpt-6-luna"): (.10, .01, .125, .25, .50),
    ("claude", "claude-fable-5-2"): (8, .20, 10, 16, 40),
    ("claude", "claude-fable-5-1"): (10, .25, 12.5, 20, 50),
    ("claude", "claude-fable-5"): (10, 1, 12.5, 20, 50),
    ("claude", "claude-opus-5-5"): (4, .20, 5, 8, 20),
    ("claude", "claude-opus-5"): (5, .50, 6.25, 10, 25),
    ("claude", "claude-sonnet-5-5"): (2, .10, 2.5, 4, 10),
    ("claude", "claude-sonnet-5"): (2, .20, 2.5, 4, 10),
    ("claude", "claude-haiku-5-5"): (.10, .01, .125, .20, .50),
    ("claude", "claude-haiku-4-5"): (1, .10, 1.25, 2, 5),
}
# The higher Haiku 5.5 input tier applies above 100k input tokens.
_LONG_STANDARD_PRICES = {
    ("claude", "claude-haiku-5-5"): (.50, .05, .625, 1, 2.50),
    ("codex", "gpt-6.3-astra"): (16, .80, 20, 40, 80),
    ("codex", "gpt-6.2-astra"): (16, .80, 20, 40, 60),
    ("codex", "gpt-6.2-sol"): (4, .20, 5, 10, 20),
    ("codex", "gpt-6.1-terra"): (2, .10, 2.5, 5, 10),
    ("codex", "gpt-6-luna"): (.20, .02, .25, .50, 1),
}


def standard_prices(provider, model):
    key = (provider, model)
    if key not in _STANDARD_PRICES:
        return None
    return {
        "standard": dict(zip(_RATE_KEYS, _STANDARD_PRICES[key])),
        "long": dict(zip(_RATE_KEYS, _LONG_STANDARD_PRICES.get(key, _STANDARD_PRICES[key]))),
    }
# Standard API comparison rates from the MiniMax API Pricing Overview.
_MINIMAX_COMPARISONS = {
    "minimax-m3": (.30e-6, .06e-6, 1.20e-6),
    "minimax-m3.1-flash": (.15e-6, .015e-6, .60e-6),
}
_CLAUDE_PROVIDERS = ("claude", "claude-code", "anthropic")


@dataclass(frozen=True)
class ComponentRate:
    per_token: float
    source: str
    reference: str
    estimated: bool = False


@dataclass(frozen=True)
class PricingResult:
    known_subtotal: float
    total: float | None
    missing_components: tuple[str, ...]
    component_rates: dict[str, ComponentRate]
    estimated: bool
    priced_components: tuple[str, ...]

    @property
    def complete(self):
        return self.total is not None

    @property
    def cache_read_rate(self):
        rate = self.component_rates.get("cache_read")
        return rate.per_token if rate is not None else None


def _configured_rates(provider, model, rates):
    backend = provider.rsplit("/", 1)[-1]
    bare_model = model.rsplit("/", 1)[-1]
    qualifiers = [provider, backend]
    if backend.casefold() in _CLAUDE_PROVIDERS:
        qualifiers.extend(alias for alias in _CLAUDE_PROVIDERS if alias != backend.casefold())
    qualifiers.append(None)
    if provider.startswith("opencode"):
        qualifiers.append("opencode")
    keys = [(f"{qualifier}/{model}", model) if qualifier is not None else (model, None)
            for qualifier in qualifiers]
    if bare_model != model:
        keys.append((bare_model, None))

    resolved = {}
    for key, qualified_model in dict.fromkeys(keys):
        entry = rates.get(key)
        if entry is None and qualified_model is not None:
            folded_key = key.casefold()
            suffix = f"/{qualified_model}"
            matches = [candidate for candidate in rates if isinstance(candidate, str)
                       and candidate.endswith(suffix) and candidate.casefold() == folded_key]
            if len(matches) == 1:
                key, = matches
                entry = rates[key]
        if not isinstance(entry, Mapping):
            continue
        for component, field in _RATE_KEYS.items():
            value = entry.get(field)
            if (
                component not in resolved
                and type(value) in (float, int)
                and 0 <= value <= float_info.max
            ):
                resolved[component] = ComponentRate(float(value), "configured", key)
    return resolved


def _model_rates(provider, model, rates, input_length):
    resolved = _configured_rates(provider, model, rates)
    bare_model = model.rsplit("/", 1)[-1].casefold()
    if bare_model in _CODEX_COMPARISONS:
        for component, value in zip(("input", "cache_read", "cache_write", "output"),
                                    _CODEX_COMPARISONS[bare_model]):
            resolved.setdefault(component, ComponentRate(value, "list-price-estimate", bare_model, True))
    elif (provider, bare_model) in _STANDARD_PRICES:
        tier = _LONG_STANDARD_PRICES if input_length > (100_000 if provider == "claude" else 272_000) else {}
        key = (provider, bare_model)
        for component, value in zip(_RATE_KEYS, tier.get(key, _STANDARD_PRICES[key])):
            resolved.setdefault(component, ComponentRate(value / 1e6, "list-price-estimate", bare_model, True))
    elif bare_model in _MINIMAX_COMPARISONS:
        # The long-context comparison tier applies to the whole call. Apply
        # its multiplier only to built-in rates because configured rates may
        # already reflect the applicable tier.
        long_context = bare_model == "minimax-m3" and input_length > 512_000
        multiplier = 2 if long_context else 1
        reference = f"{bare_model} long-context" if long_context else bare_model
        for component, value in zip(("input", "cache_read", "output"), _MINIMAX_COMPARISONS[bare_model]):
            resolved.setdefault(component, ComponentRate(value * multiplier, "list-price-estimate", reference, True))
        # The comparison counts writes as ordinary input because the pricing
        # table lists regular and cached input, with no separate write rate.
        input_rate = resolved["input"]
        resolved.setdefault("cache_write", ComponentRate(
            input_rate.per_token, "minimax-write-estimate", input_rate.reference, True,
        ))
    elif "input" in resolved and _is_claude(provider, model):
        # With no configured write rates, assume standard Claude Platform
        # multipliers on uncached input.
        input_rate = resolved["input"]
        for component, multiplier in (("cache_write", 1.25), ("cache_write_long", 2)):
            if component in resolved:
                continue
            write_rate = input_rate.per_token * multiplier
            if isfinite(write_rate):
                resolved[component] = ComponentRate(
                    write_rate, "claude-write-multiplier", input_rate.reference, True,
                )
    return resolved


def _is_claude(provider, model):
    provider_parts = provider.casefold().split("/")
    return any(part.startswith(("claude", "anthropic")) for part in provider_parts) or (
        model.rsplit("/", 1)[-1].casefold().startswith("claude-")
    )


def _review_rates(rates, reviewer_model, reviewer_provider, input_length):
    if reviewer_model:
        return _model_rates(reviewer_provider, reviewer_model, rates, input_length)

    # Legacy reviewer proxies, followed by the historical routine-review
    # comparison estimate. A selected profile uses its own model instead.
    defaults = _configured_rates("azure_ai", "gpt-6.1-sol", rates)
    defaults.update(_configured_rates("codex", "gpt-6.1-sol", rates))
    fallback = _model_rates("codex", "gpt-6.2-sol", rates, input_length)
    return {**fallback, **defaults}


def rate_table(document):
    rates = document.get("rates") if isinstance(document, Mapping) else None
    return rates if isinstance(rates, Mapping) else {}


def reviewer_options(config):
    for profile in agent_profiles(config):
        model = text(profile.get("model"))
        if model and text(profile.get("name"), "").casefold() == "code reviewer":
            return {"reviewer_model": model, "reviewer_provider": text(profile.get("provider"))}
    return {}


def token_cost(count, rate):
    """Return a finite component cost, or None when its dollars are unknown."""
    if not count or rate == 0:
        return 0.0
    if rate is None:
        return None
    try:
        cost = count * rate
    except OverflowError:
        return None
    return cost if isfinite(cost) else None


class ReportCostBudget:
    """Bound disjoint report subtotals even with absurd configured rates."""

    def __init__(self):
        self.subtotal = 0.0

    def include(self, cost):
        # Leave headroom for summing the same costs in a different order
        # and for arithmetic across report buckets.
        subtotal = self.subtotal + cost
        if subtotal > float_info.max / 2:
            return False
        self.subtotal = subtotal
        return True


def coverage_status(known, incomplete):
    return ("partial" if known else "unavailable") if incomplete else "complete"


def covered_dollars(cost, status, decimals=2):
    if status == "unavailable":
        return "unavailable"
    amount = f"${cost:,.{decimals}f}"
    return f"{amount} known subtotal (partial coverage)" if status == "partial" else amount


def price_call(provider, model, counts, rates, *, long_write=None,
               reviewer_model=None, reviewer_provider=None):
    """Return USD pricing for (uncached input, cache read, total write, output).

    Pass the inner Paseo rates mapping, keyed by model or provider/model. A
    provider-specific component overrides the same bare-model component.
    Set long_write to the one-hour subset of total writes. Writes with no
    reported TTL use the standard write rate. A Code Reviewer profile can
    supply reviewer_model and reviewer_provider for an auto-review estimate.

    known_subtotal includes every priced component, including estimates.
    total is None if any positive count has no rate or its cost cannot be
    included in a finite subtotal. component_rates includes rates resolved
    for zero counts, so the cache-read rate is available for carry
    independently of the call's coverage. estimated describes the rates
    used in the subtotal.
    """
    uncached, cached, writes, output = counts
    long_write = 0 if long_write is None else long_write
    if any(type(n) is not int or n < 0 for n in (uncached, cached, writes, output, long_write)):
        raise ValueError("token counts must be nonnegative integers")
    if long_write > writes:
        raise ValueError("long-TTL writes cannot exceed total writes")

    input_length = uncached + cached + writes
    resolved = _model_rates(provider, model, rates, input_length)
    if model.rsplit("/", 1)[-1] == "codex-auto-review":
        review_rates = _review_rates(rates, reviewer_model, reviewer_provider or "codex", input_length)
        for component, rate in review_rates.items():
            resolved.setdefault(component, ComponentRate(rate.per_token, "review-estimate", rate.reference, True))

    component_counts = {
        "input": uncached,
        "cache_read": cached,
        "cache_write": writes - long_write,
        "cache_write_long": long_write,
        "output": output,
    }
    subtotal = 0.0
    missing = []
    priced = []
    estimated = False
    for component, count in component_counts.items():
        if not count:
            continue
        rate = resolved.get(component)
        cost = token_cost(count, rate.per_token if rate else None)
        if cost is None or not isfinite(subtotal + cost):
            missing.append(component)
            continue
        subtotal += cost
        priced.append(component)
        estimated |= rate.estimated
    return PricingResult(subtotal, None if missing else subtotal, tuple(missing),
                         resolved, estimated, tuple(priced))
