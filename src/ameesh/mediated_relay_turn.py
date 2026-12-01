# SPDX-License-Identifier: AGPL-3.0-only
"""Prepare a mediated turn without sending native account credentials."""
from __future__ import annotations

from dataclasses import dataclass, field

from .mediated_relay_policy import choose_local


@dataclass(frozen=True)
class PreparedTurn:
    tier: str
    profile: object = field(repr=False)
    grant: object = field(repr=False)


def prepare(transport, *, run_ref, profiles, choose_plan, has_deepseek_harness, available):
    """Admit, select in server order, then register the result before launch.

    ``profiles`` are local nonsecret account descriptors. The transport sends
    only the selected account's identifier, never its path or native tokens.
    No result means no available tier; errors fail the turn closed.
    """
    admission = transport.relay_admission()
    tier, profile = choose_local(admission['policy'], responsible=admission['responsible'],
                                 profiles=profiles, choose_plan=choose_plan,
                                 has_deepseek_harness=has_deepseek_harness, available=available)
    if tier is None:
        return None
    grant = transport.relay_selection(run_ref=run_ref, tier=tier,
        account_name=profile.name if profile is not None else None,
        responsible=admission['responsible'], policy_ref=admission['policy_ref'])
    if grant.tier != tier or grant.policy_ref != admission['policy_ref']:
        raise ValueError('relay grant does not match admission')
    return PreparedTurn(tier, profile, grant)
