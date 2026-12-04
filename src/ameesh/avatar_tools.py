# SPDX-License-Identifier: AGPL-3.0-only
"""#7630: canonical avatar tools, shared by resident and attached sessions."""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass

from . import avatar_connectors, canon as canon_mod, events, spawn


@dataclass(frozen=True)
class Applied:
    args: tuple[str, ...]
    proof: dict


def required(canon) -> bool:
    """An omitted policy preserves the historical, journal-only mesh."""
    extensions = (canon.federation or {}).get('extensions', {})
    if not isinstance(extensions, Mapping):
        raise spawn.SpawnToolsError('avatar-tools-policy-invalid', 'extensions must be an object')
    ameesh = extensions.get('ameesh', {})
    if not isinstance(ameesh, Mapping):
        raise spawn.SpawnToolsError('avatar-tools-policy-invalid', 'extensions.ameesh must be an object')
    policy = ameesh.get('action_gate', {})
    if not isinstance(policy, Mapping):
        raise spawn.SpawnToolsError('avatar-tools-policy-invalid', 'action_gate must be an object')
    mode = policy.get('mode', 'journal')
    if mode not in ('journal', 'enforce'):
        raise spawn.SpawnToolsError('avatar-tools-policy-invalid', 'action_gate.mode must be journal or enforce')
    return mode == 'enforce'


def full_harness(card) -> bool:
    """#9737: does the card declare the owner's full harness?

    Strict boolean: `avatar.full_harness: true` only. The declaration is on the
    canon card (governance), never in the registry or the command line; its
    authorization against the account holder is checked in `prepare`.
    """
    raw = card.fiche.data if card is not None else {}
    if 'avatar' not in (raw or {}):
        return False
    section = raw.get('avatar')
    if not isinstance(section, Mapping):
        # #9749: an empty or scalar `avatar:` block is not an avatar
        # declaration (`avatars._section` reads it as none); it must not fail
        # the whole harness nor the canon check that reads every card with an
        # `avatar` key. Only a mapping can declare `full_harness`.
        return False
    value = section.get('full_harness', False)
    if value is False:
        return False
    if value is not True:
        raise spawn.SpawnToolsError(
            'avatar-full-harness-invalid',
            '`avatar.full_harness` must be true or false, not %r' % (value,))
    return True


def lists(card, canon):
    """Read raw YAML so a malformed declaration never becomes unrestricted."""
    raw = card.fiche.data
    if 'avatar' not in raw:
        return None
    strict = required(canon)
    full = full_harness(card)
    if full:
        # #9737: the card names the human it represents; a declaration that
        # does not resolve to a Member of THIS canon can never be authorized.
        responsible = getattr(card, 'responsible', None)
        resolve = getattr(canon, 'resolve_human', None)
        if not callable(resolve) or resolve(responsible) is None:
            raise spawn.SpawnToolsError(
                'avatar-full-harness-responsible',
                '`avatar.full_harness` requires the card `responsible` to resolve '
                'to a human Member of its canon (got %r)' % (responsible,))
    if 'tools' not in raw:
        # #9737: a full-harness declaration without a tools list would be
        # silently ineffective in journal mode; refuse it instead.
        if strict or full or 'deny_tools' in raw:
            raise spawn.SpawnToolsError('avatar-tools-missing', 'avatar requires an explicit tools list')
        return None
    values = []
    for key in ('tools', 'deny_tools'):
        value = raw.get(key, [])
        if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip()
                                             or v.startswith('-') for v in value):
            raise spawn.SpawnToolsError('avatar-tools-invalid', '%s must be a list of nonempty tool names' % key)
        values.append(value)
    tools, mcp = spawn.normalize(values[0], None)
    # #6085/#7859: `connector:<name>` and the exact `mcp__<server>__<tool>`
    # read tools of every declared server. #9737: in full harness mode the
    # declared servers are granted whole, without a per-tool list.
    tools, mcp_tools, connectors = avatar_connectors.split(
        tools, mcp, strict=strict, full=full)
    return tools, mcp, values[1], mcp_tools, connectors


def declared_cwd(agent, fallback: str | None = None) -> str | None:
    """#8350: the agent's declared directory, never a turn-derived cwd.

    `prepare` is given the directory of the turn: a secondary project, a
    worktree, or a cwd inherited from the session after a `cd`. The MCP source
    (`.mcp.json`) is a property of the agent's project, so it is read from the
    declared directory the registry holds (`ameesh show`: `directory`). The
    turn directory is only a fallback when the agent has none (mediated depot,
    older rows); it never overrides a declared directory.
    """
    declared = agent.get('cwd')
    if declared:
        return os.path.abspath(os.path.expanduser(str(declared)))
    return fallback


def _unauthorized(message: str):
    return spawn.SpawnToolsError('avatar-full-harness-unauthorized',
                                 'avatar full harness refused: ' + message)


def full_proof(card, canon, account, *, cfg=None, harness: str = ''):
    """#9737: authorize (or refuse) the owner's full harness.

    The declaration alone is not enough: the avatar's `responsible` must be a
    Member of its canon, and the account the session runs on must have that
    same `human:<id>` as its holder on the canon Host card of this host
    (`account_holders`), a reviewed source the agent cannot write. The host
    `accounts` holder is never a proof (the agents' own user writes that
    file); it can only refuse, when it contradicts the card. No holder, an
    untrusted canon or a different holder: refused, never inferred from a
    name. With no account (the attach path's pre-check, before it is
    resolved) the proof is marked unverified; `record` refuses to journal
    such a policy before a launch, so it can never reach a harness.
    """
    if not full_harness(card):
        return None
    responsible = getattr(card, 'responsible', None)
    resolve = getattr(canon, 'resolve_human', None)
    resolved = resolve(responsible) if callable(resolve) else None
    if not resolved:
        raise spawn.SpawnToolsError(
            'avatar-full-harness-responsible',
            '`avatar.full_harness` requires the card `responsible` to resolve to '
            'a human Member of its canon (got %r)' % (responsible,))
    if account is None:
        return {'mode': 'owner', 'responsible': resolved, 'verified': False}
    name = str(getattr(account, 'name', '') or '')
    host_name = getattr(cfg, 'host', None) if cfg is not None else None
    lookup = getattr(canon, 'host', None)
    host_card = lookup(host_name) if host_name and callable(lookup) else None
    holder = ''
    if host_card is not None and not getattr(canon, 'untrusted', False):
        holder = host_card.account_holder(harness, name) or ''
    local = str(getattr(account, 'holder', '') or '')
    if holder and local and local != holder:
        raise _unauthorized(
            'the account %r has holder %r on the host and %r on the canon Host '
            'card' % (name or '?', local, holder))
    if not holder or holder != resolved or resolve(holder) != resolved:
        raise _unauthorized(
            'the canon Host card of %s gives the %s account %r the holder %r, '
            'the avatar is responsible for %s; only `account_holders` on the '
            'canon Host card proves it' % (
                host_name or '?', harness or '?', name or '?', holder or 'none', resolved))
    return {'mode': 'owner', 'responsible': resolved, 'account': name,
            'holder': holder, 'holder_source': 'canon:' + str(
                getattr(host_card.fiche, 'ref', '') or host_card.title),
            'verified': True}


def prepare(cfg, agent, state_dir, cwd, *, harness=None,
            mcp_root: str | None = None, account=None) -> Applied | None:
    if agent.get('created_by') or (agent.get('canon_ref') is None and not agent.get('canon_governed')):
        return None
    owner = None
    card = None
    for one in canon_mod.load_configured(cfg):
        if one.owns(agent.get('canon')) and one.readable:
            owner = one
            card = one.agent(agent['name'])
            break
    if card is None:
        raise spawn.SpawnToolsError('avatar-tools-canon-unavailable', 'canonical agent card unavailable')
    policy = lists(card, owner)
    if policy is None:
        return None
    tools, mcp, deny, mcp_tools, connectors = policy
    full = full_harness(card)
    harness = harness or agent.get('harness') or ''
    authorization = full_proof(card, owner, account, cfg=cfg, harness=harness)
    block = spawn.support(harness)
    needs_settings = bool(connectors or mcp_tools or (full and (mcp or connectors)))
    # Empty allow-lists still require BOTH mechanisms: no inherited tools/MCP.
    # A read-tool/connector policy also needs the private settings transport.
    if (block is None or not block.tools or not block.mcp
            or (deny and not block.deny_flag)
            or (needs_settings and not block.connectors_flag)):
        raise spawn.SpawnToolsError('avatar-tools-unsupported',
                                   'harness cannot apply the complete avatar tool policy')
    profile = dict(child=agent['name'], harness=harness, tools=tools, mcp=mcp, deny=deny)
    # #8350: a cwd inherited from a turn (session `cd`, secondary project)
    # must not move the MCP source; the mediated depot is the explicit
    # exception, and only the caller knows it.
    source_dir = mcp_root if mcp_root is not None else declared_cwd(agent, cwd)
    path, mcp_path = spawn.write_profile(state_dir, profile, source_dir)
    args = spawn.argv(profile, path)
    files = [path, mcp_path]
    if needs_settings:
        settings_path, args = avatar_connectors.apply(
            block, connectors, mcp, mcp_tools, state_dir, args, full=full,
            servers=_written_servers(mcp_path))
        files.append(settings_path)
    else:
        avatar_connectors.remove(state_dir)
    args = tuple(args)
    proof = dict(contract='ameesh-avatar-tools/1', harness=harness, tools=tools,
                 mcp=mcp, deny_tools=deny, digest=_digest(args, files),
                 card=card.fiche.ref, host=getattr(cfg, 'host', None))
    if connectors:
        # #6085: names only (connector and read tools), never content.
        proof['connectors'] = {name: list(allowed) for name, allowed in connectors.items()}
    if mcp_tools:
        # #7859: the exact read tools of each local MCP server.
        proof['mcp_tools'] = {name: list(allowed) for name, allowed in mcp_tools.items()}
    if full:
        # #9737: audited declaration (agent.tools carries this proof at every
        # launch); the journal is by server prefix, never a per-tool list.
        proof['full_harness'] = authorization
        proof['read_servers'] = list(dict.fromkeys(
            avatar_connectors.tool_prefix(name) for name in [*mcp, *connectors]))
    return Applied(args, proof)


def _written_servers(mcp_path: str) -> dict:
    """#9751: the MCP servers just written for the child (their URLs)."""
    if not mcp_path:
        return {}
    with open(mcp_path, encoding='utf-8') as handle:
        servers = json.load(handle).get('mcpServers')
    return servers if isinstance(servers, dict) else {}


def _digest(args, files) -> str:
    """Hash the arguments and the configuration contents, not just names."""
    digest = hashlib.sha256()
    digest.update(repr(list(args)).encode('utf-8'))
    for file in files:
        with open(file, 'rb') as handle:
            digest.update(handle.read())
    return digest.hexdigest()


def settings_path(applied: Applied | None) -> str | None:
    """The private settings file of an applied policy, or None."""
    if applied is None:
        return None
    args = list(applied.args)
    try:
        index = args.index('--settings')
    except ValueError:
        return None
    return args[index + 1] if index + 1 < len(args) else None


def dropped(applied: Applied | None, state_dir: str) -> list[tuple[str, str]]:
    """#9751: declared `mcp:` servers the applied settings would not load."""
    if applied is None:
        return []
    document = None
    path = settings_path(applied)
    if path:
        with open(path, encoding='utf-8') as handle:
            document = json.load(handle)
    try:
        servers = _written_servers(os.path.join(state_dir, spawn.MCP_FILE))
    except FileNotFoundError:
        servers = {}
    return avatar_connectors.dropped(document, servers, applied.proof.get('mcp') or ())


def rehash(applied: Applied, state_dir: str) -> Applied:
    """Recompute the proof digest after a settings hook merge (#7863 attach)."""
    args = list(applied.args)
    files = [os.path.join(state_dir, spawn.PROFILE_FILE)]
    if '--mcp-config' in args:
        files.append(os.path.join(state_dir, spawn.MCP_FILE))
    settings = settings_path(applied)
    if settings:
        files.append(settings)
    proof = dict(applied.proof)
    proof['digest'] = _digest(args, files)
    return Applied(applied.args, proof)


def read_tools(applied: Applied | None) -> list[str]:
    """The exact MCP read tools an applied policy journals (#7859)."""
    if applied is None:
        return []
    proof = applied.proof
    return avatar_connectors.read_tools(proof.get('connectors') or {},
                                        proof.get('mcp_tools') or {})


def read_servers(applied: Applied | None) -> list[str]:
    """#9737: the declared servers whose every tool the full harness journals."""
    if applied is None:
        return []
    return list(applied.proof.get('read_servers') or ())


def record(db, name, applied, mode):
    if applied is not None:
        full = applied.proof.get('full_harness')
        if isinstance(full, Mapping) and full.get('verified') is not True:
            # #9737: a pre-check prepared without the session account never
            # reaches a launch (the attach path only uses it to fail early).
            raise spawn.SpawnToolsError(
                'avatar-full-harness-unverified',
                'avatar full harness was not authorized against the session account')
        try:
            events.record(db, 'agent.tools', 'agent:' + name, agent=name, mode=mode, **applied.proof)
        except NotImplementedError:
            raise spawn.SpawnToolsError('avatar-tools-proof-unavailable',
                                       'host cannot journal avatar tool application') from None
