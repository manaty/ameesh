# SPDX-License-Identifier: AGPL-3.0-only
"""Relay-host access to a human-owned Codex file login.

Only trusted server configuration supplies profiles and token endpoints. The
caller must bind the profile to the authenticated registry responsible.
"""
from __future__ import annotations

import base64
import datetime
import fcntl
import json
import os
import tempfile
import time
import urllib.error
import urllib.request

from .mediated_relay_policy import eligible_plan_profiles
from .relay import check_upstream

CLIENT_ID = 'app_EMoamEEZ73f0CkXaXp7hrann'
TOKEN_URL = 'https://auth.openai.com/oauth/token'


class PlanAuthError(Exception):
    """The relay cannot safely use this login; messages never contain secrets."""


def _tokens(document):
    tokens = document.get('tokens') if isinstance(document, dict) else None
    if not isinstance(tokens, dict) or any(not isinstance(tokens.get(key), str)
            or not tokens[key] for key in ('access_token', 'refresh_token', 'account_id')):
        raise PlanAuthError('native plan login unavailable')
    # Provenance can select another issuer and client ID. Do not silently use
    # Codex's default OAuth client for a login with different provenance.
    if tokens.get('oauth_provenance'):
        raise PlanAuthError('native plan login provenance unsupported')
    return tokens


def _expires(token):
    try:
        payload = token.split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        expiry = claims['exp']
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
            raise ValueError()
        return expiry
    except (ValueError, KeyError, TypeError, IndexError):
        raise PlanAuthError('native plan access token invalid') from None


def _read(path):
    try:
        with open(path, encoding='utf-8') as stream:
            document = json.load(stream)
        _tokens(document)
        return document
    except (OSError, ValueError, UnicodeError):
        raise PlanAuthError('native plan login unavailable') from None


def _refresh(token, endpoint):
    check_upstream(endpoint)
    payload = json.dumps({'client_id': CLIENT_ID, 'grant_type': 'refresh_token',
                          'refresh_token': token}).encode()
    request = urllib.request.Request(endpoint, data=payload,
                                     headers={'Content-Type': 'application/json'})
    try:
        # A redirect must never forward a refresh credential to another host.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(request, timeout=45) as response:
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError()
        result = json.loads(raw)
        if not isinstance(result, dict) or not isinstance(result.get('access_token'), str) \
                or not result['access_token']:
            raise ValueError()
        for key in ('refresh_token', 'id_token'):
            if key in result and (not isinstance(result[key], str) or not result[key]):
                raise ValueError()
        return result
    except (OSError, ValueError, UnicodeError, urllib.error.URLError):
        raise PlanAuthError('native plan refresh failed') from None


def credentials(profiles, responsible, account_name, *, now=None, endpoint=TOKEN_URL):
    """Return access token and account id for an eligible, usable file login.

    Refreshes under Codex's auth.lock and atomically replaces auth.json. The
    file's login must not change while the token exchange is in flight.
    """
    matches = [p for p in eligible_plan_profiles(profiles, responsible)
               if p.name == account_name and not getattr(p, 'refused', False)]
    if len(matches) != 1:
        raise PlanAuthError('native plan account unavailable')
    home = matches[0].home()
    path = os.path.join(home, 'auth.json')
    clock = time.time() if now is None else now
    try:
        with open(os.path.join(home, 'auth.lock'), 'a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            document = _read(path)
            tokens = _tokens(document)
            if _expires(tokens['access_token']) <= clock + 60:
                before = json.dumps(document, sort_keys=True)
                fresh = _refresh(tokens['refresh_token'], endpoint)
                if json.dumps(_read(path), sort_keys=True) != before:
                    raise PlanAuthError('native plan login changed during refresh')
                for key in ('access_token', 'refresh_token', 'id_token'):
                    if key in fresh:
                        tokens[key] = fresh[key]
                if _expires(tokens['access_token']) <= clock:
                    raise PlanAuthError('native plan refresh returned expired token')
                document['last_refresh'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                fd, temporary = tempfile.mkstemp(prefix='.auth-', dir=home)
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                        json.dump(document, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, path)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            return tokens['access_token'], tokens['account_id']
    except OSError:
        raise PlanAuthError('native plan login unavailable') from None


def usable_accounts(cfg, responsible):
    """Probe credentials before acquiring database locks."""
    from . import accounts
    from .mediated_relay_policy import eligible_plan_profiles
    profiles = eligible_plan_profiles(accounts.profiles(cfg, 'codex'), responsible)
    usable = []
    for profile in profiles:
        try:
            credentials(profiles, responsible, profile.name)
        except (PlanAuthError, OSError, ValueError):
            continue
        usable.append(profile)
    return usable


def select_account(db, cfg, responsible, agent, *, probed=None, preferred=None):
    """Select a usable seat on this relay host under normal account limits."""
    if cfg is None:
        return None
    from . import accounts, cost
    from .mediated_relay_policy import eligible_plan_profiles
    profiles = (usable_accounts(cfg, responsible) if probed is None
                else eligible_plan_profiles(probed, responsible))
    # The caller holds the responsible's transaction advisory lock through the
    # selection insert. Count only live leases and unexpired, nonterminal turns.
    occupied = db.query("select r.account_name, count(*) as n "
        "from sandbox_relay_selections r join sandbox_turns s on s.turn_id = r.turn_id "
        "join agent_registry a on a.name = s.agent and a.lease_owner = s.owner "
        "and a.lease_epoch = s.lease_epoch "
        "where r.tier = 'plan' and a.responsible = %s "
        "and a.lease_expires_at > clock_timestamp() "
        "and s.deadline_ts > clock_timestamp() and s.state not in "
        "('succeeded','failed','cancelled','expired','lost') "
        "group by r.account_name", (responsible,))
    counts = {row['account_name']: row['n'] for row in occupied}
    grants = db.query("select g.account_name, count(*) as n from mediated_relay_grants g "
        "join agent_registry a on a.name = g.agent and a.lease_epoch = g.lease_epoch "
        "join executors e on e.id = g.executor_id "
        "where g.tier = 'plan' and g.responsible = %s and a.responsible = g.responsible "
        "and g.revoked_at is null and g.expires_at > clock_timestamp() "
        "and g.seat_expires_at > clock_timestamp() "
        "and a.lease_expires_at > clock_timestamp() and e.revoked_at is null "
        "and a.host = e.host and starts_with(a.lease_owner, 'exec:' || e.id || ':') "
        "group by g.account_name", (responsible,))
    for row in grants:
        counts[row['account_name']] = counts.get(row['account_name'], 0) + row['n']
    usable = []
    for profile in profiles:
        limit = profile.max_concurrent if profile.max_concurrent is not None else 1
        if limit and counts.get(profile.name, 0) >= limit:
            continue
        usable.append(profile)
    if not usable:
        return None
    book = cost.CostBook(state_dir=cfg.state_dir, db=db, tools={agent: 'codex'})
    preferred_profiles = [profile for profile in usable if profile.name == preferred]
    if preferred_profiles:
        preferred_choice = accounts.choose(db, cfg.host, 'codex', preferred_profiles, book,
                                           agent=agent, cfg=cfg, simulate=True)
        if preferred_choice.profile in preferred_profiles and not preferred_choice.auth_blocked:
            return preferred_choice.profile.name
    choice = accounts.choose(db, cfg.host, 'codex', usable, book,
                             agent=agent, cfg=cfg, simulate=True)
    if choice.profile not in usable or choice.auth_blocked:
        return None
    return choice.profile.name
