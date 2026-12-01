# SPDX-License-Identifier: AGPL-3.0-only
"""Prepare a mediated turn without sending native account credentials."""
from __future__ import annotations

from dataclasses import dataclass, field
import json

from .mediated_relay_policy import choose_local
from .relay import check_upstream


@dataclass(frozen=True)
class PreparedTurn:
    tier: str
    profile: object = field(repr=False)
    grant: object = field(repr=False)


def codex_provider(grant):
    """Return Codex CLI options and environment for a plan relay grant.

    Only the opaque turn bearer goes into the child environment. Native login
    material is never part of these options, and the bearer is never in argv.
    """
    if grant.tier != 'plan' or not isinstance(grant.turn_token, str) or not grant.turn_token:
        raise ValueError('plan relay grant required')
    check_upstream(grant.base_url)
    settings = {
        'model_provider': 'ameesh_relay',
        'model_providers.ameesh_relay.name': 'ameesh relay',
        'model_providers.ameesh_relay.base_url': grant.base_url,
        'model_providers.ameesh_relay.env_key': 'AMEESH_PLAN_RELAY_TOKEN',
        'model_providers.ameesh_relay.wire_api': 'responses',
        'model_providers.ameesh_relay.requires_openai_auth': False,
        'model_providers.ameesh_relay.supports_websockets': False,
    }
    args = []
    for key, value in settings.items():
        args.extend(('-c', key + '=' + json.dumps(value, ensure_ascii=True)))
    return args, {'AMEESH_PLAN_RELAY_TOKEN': grant.turn_token}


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
