# SPDX-License-Identifier: AGPL-3.0-only
"""Server-side tier selection for a mediated turn.

This module does not admit callers or issue credentials. The caller must first
authenticate a registered role and bind the result to a live run; selection
alone is never an authorization to use a provider.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Callable

TIERS = ("plan", "deepseek", "api_key")

#: Wire protocol each tier speaks. A turn keeps one protocol for its whole
#: life: no Responses <-> Messages translation happens in the relay.
TIER_PROTOCOLS = {"plan": "responses", "deepseek": "messages",
                  "api_key": "responses"}
#: Harness that speaks that protocol inside the Job. The image is external;
#: the Job only receives this name and the protocol it implies.
TIER_HARNESSES = {"plan": "codex", "deepseek": "deepseek", "api_key": "codex"}
#: Relay route under the executor mount, relative to `material.base_url`.
ROUTE_BY_PROTOCOL = {"responses": "sandbox/v1", "messages": "deepseek"}
#: Harness for a disclosed protocol; the Job never chooses either.
HARNESS_BY_PROTOCOL = {"responses": "codex", "messages": "deepseek"}


def tier_protocol(tier: str) -> str:
    """Protocol of an admitted tier, or `ValueError` (closed set)."""
    try:
        return TIER_PROTOCOLS[tier]
    except (KeyError, TypeError):
        raise ValueError("unknown relay tier") from None


def tier_harness(tier: str) -> str:
    """Harness the Job must run for that tier, or `ValueError`."""
    try:
        return TIER_HARNESSES[tier]
    except (KeyError, TypeError):
        raise ValueError("unknown relay tier") from None


def tier_route(tier: str) -> str:
    """Relay route the Job's harness uses for that tier, or `ValueError`."""
    try:
        return ROUTE_BY_PROTOCOL[tier_protocol(tier)]
    except KeyError:
        raise ValueError("unknown relay tier") from None


def sandbox_tiers(profile, placement):
    """Resolve ordered canon permissions; a host may only narrow the agent list.

    None on the agent preserves the existing relay path; an empty list is an
    explicit denial. Inputs must come from the admission's pinned canon.
    """
    from .canon import sandbox_relay_tiers_problem
    requested = profile.relay_tiers
    allowed = placement.relay_tiers
    if (sandbox_relay_tiers_problem(requested, 'sandbox.relay_tiers')
            or sandbox_relay_tiers_problem(allowed, 'policy.sandbox.relay_tiers')):
        raise ValueError('invalid sandbox relay tiers')
    if requested is None:
        return None
    return tuple(tier for tier in requested if allowed is None or tier in allowed)


def sandbox_policy(profile, placement, *, ref):
    """Compile an admitted canon policy into the relay's internal tier names.

    Absence keeps the legacy route and an empty intersection denies all tiers;
    neither should be turned into a default Policy.
    """
    tiers = sandbox_tiers(profile, placement)
    if not tiers:
        return tiers
    order = tuple('api_key' if tier == 'api' else tier for tier in tiers)
    return Policy(ref, order, allow_paid_fallback='api_key' in order)


@dataclass(frozen=True)
class Policy:
    ref: str
    order: tuple[str, ...] = ("plan", "deepseek")
    allow_paid_fallback: bool = False
    seat_ttl_seconds: int = 600

    def __post_init__(self):
        if not isinstance(self.ref, str) or not self.ref.strip():
            raise ValueError("policy reference required")
        if not isinstance(self.order, tuple) or not self.order or any(
                tier not in TIERS for tier in self.order) or len(set(self.order)) != len(self.order):
            raise ValueError("invalid tier order")
        if type(self.seat_ttl_seconds) is not int or not 3 <= self.seat_ttl_seconds <= 3600:
            raise ValueError("seat TTL must be an integer between 3 and 3600 seconds")
        if not isinstance(self.allow_paid_fallback, bool):
            raise ValueError("paid fallback must be explicitly configured")
        if "api_key" in self.order and not self.allow_paid_fallback:
            raise ValueError("paid fallback is not authorized")

    def fingerprint(self) -> str:
        """Stable reference to the actual policy, not a caller-supplied label."""
        encoded = json.dumps({"ref": self.ref, "order": self.order,
                              "allow_paid_fallback": self.allow_paid_fallback,
                              "seat_ttl_seconds": self.seat_ttl_seconds},
                             sort_keys=True, separators=(',', ':'),
                             ensure_ascii=True).encode('ascii')
        return 'sha256:' + hashlib.sha256(encoded).hexdigest()


def select(policy: Policy, *, has_deepseek_harness: bool,
           available: Callable[[str], bool]) -> str | None:
    """Select once for a run; unavailable tiers cannot silently become paid.

    The availability callback must fail closed on provider or registry errors.
    Until an owner decision enables a plan issuer, its callback returns false.
    """
    if not isinstance(has_deepseek_harness, bool):
        raise ValueError("harness capability must be explicit")
    for tier in policy.order:
        if tier == "deepseek" and not has_deepseek_harness:
            continue
        if available(tier) is True:
            return tier
    return None


def eligible_plan_profiles(profiles, responsible: str):
    """Filter before account selection; never infer a human from a profile name.

    ``responsible`` must come from the authenticated agent's registry row.
    Returning an empty list forces the caller to consider the next tier.
    """
    import re
    if not isinstance(responsible, str) or not re.fullmatch(
            r"human:[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}", responsible):
        return []
    return [profile for profile in profiles
            if profile.harness == "codex" and profile.kind == "config_dir"
            and profile.scope == "personal" and profile.holder == responsible]


def choose_local(policy: Policy, *, responsible: str, profiles,
                 choose_plan: Callable, has_deepseek_harness: bool,
                 available: Callable[[str], bool]):
    """Apply server order and existing account selection to eligible profiles.

    ``choose_plan`` applies normal account limits and pacing to its input and
    returns an eligible Profile or None. A bad selector fails closed.
    """
    if not isinstance(policy, Policy) or not isinstance(has_deepseek_harness, bool):
        raise ValueError("invalid selection inputs")
    eligible = eligible_plan_profiles(profiles, responsible)
    for tier in policy.order:
        if tier == "plan":
            if not eligible:
                continue
            chosen = choose_plan(list(eligible))
            if chosen is None:
                continue
            if chosen not in eligible:
                raise ValueError("plan selector returned a profile outside the responsible's accounts")
            return tier, chosen
        if tier == "deepseek" and not has_deepseek_harness:
            continue
        if available(tier) is True:
            return tier, None
    return None, None
