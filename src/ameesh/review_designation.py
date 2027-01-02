# SPDX-License-Identifier: AGPL-3.0-only
"""#1617 — automatic designation of reviewers at freeze (canon §7, #1606 point 4).

Canon §2 requires, for a frozen sensitive lot, "a review by another model
family (two for SQL, security or prod)". Until now an agent chose the reviewer
by hand, and on 15/10 eighteen lots waited without a reviewer, for up to 42 h.
This module does the **selection**: it takes the versioned policy
(`review_policies.train_reviews`, read by #1616/#1467), the exact frozen head,
the registry and, since #2668, the plan advance of each family
(`review_pace`), and returns either designated reviewers with their mail, or
an **explicit waiting state** with a capacity notification — never an implicit
admission. The family furthest behind its plan comes first, the load only
breaking a tie; an unreadable plan reading is neutral (#1561), and the pace
never makes an eligible family ineligible: two opinions still take two
distinct families.

What the module deliberately does not do:

- it reads neither the canon, nor the registry, nor the database: the policy is
  given to it as already parsed rules, the candidates as already read rows, and
  the real hookup (lot lock, idempotent mark, mails) is an injected `Port`.
  Selection is thus testable on its own, and the readers remain those of #1616
  (compiled canon) and #1467 (`train_policy.Versioned`);
- it **never** infers a family from an agent's name or assignment: the only
  source is the session's real family (`registry.live_harness`, #1037 / L242b);
- it neither counts nor requalifies verdicts: the required number comes from
  the maximum of the rules per path, the independence of the rendered opinions
  remains that of the merge gate (`merge_queue.review_gate`) and its authors
  reading (`review_authors`, #2681), and a new freeze invalidates the stale
  designation instead of reusing it.

Idempotence: the designation is tied to the **`frozen` milestone** (its
identifier and its exact SHA), not to the lot. The same freeze replayed returns
the already recorded designation without sending a second mail; a new freeze
(new milestone, new SHA) is another object, hence a new designation — the old
one no longer counts. Its available, eligible reviewers have priority over new
candidates (#7442), independently from whether verdict carry is admissible.
A designation is **final** for its freeze; a waiting
state is a **retryable** marker (one notification per freeze, the designation
replaces it if capacity or evidence comes back). The `Port` refuses to write
for a freeze that is no longer the latest: no return to an old head.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional, Protocol, Sequence

from . import review

#: states returned by the selection
DESIGNATED = "designated"
WAITING = "waiting"
NONE = "none"
#: the kind of a designation mail: a request linked to the lot wakes the
#: reviewer's runner (#2478). The capacity notification stays a `notify`.
REQUEST_KIND = "request"
#: a harness that is not a model family (registry without a session)
PLACEHOLDER_FAMILIES = frozenset(("", "none", "other", "unknown", "inconnu"))
#: #4779: what a card must prove before its agent can be a reviewer. The
#: `propose` capacity is the ability to produce a change and a verdict; an
#: empty `roles` list means the card gives the agent no mandate at all. A
#: canary (`capabilities: [read]`, `roles: []`) was designated at a freeze and
#: held the merge gate of #4770 without any possible opinion. The registry
#: copies both fields from the card (`canon_sync`); a row without them is not
#: a proof — the candidacy is refused and the doubt is journaled.
REVIEWER_CAPABILITY = "propose"
#: why a row cannot be an automatic or manual reviewer (#4779)
CAPABILITIES_UNREADABLE = "capabilities-unreadable"
NO_PROPOSE = "no-propose"
ROLES_UNREADABLE = "roles-unreadable"
NO_ROLES = "no-roles"
#: the reasons that are a **read failure**, not a clean refusal: they are
#: journaled (an absent/unreadable field is not evidence of anything)
UNREADABLE_PROFILE_REASONS = frozenset((CAPABILITIES_UNREADABLE, ROLES_UNREADABLE))
#: #7174: the role names that make an agent a reviewer by its card. The
#: registry copies the card's `roles` (`canon_sync`); the aliases are the ones
#: the canon reader recognises (`sous_utilisation.ROLE_SYNONYMS`), kept here
#: so this module stays independent from the canon loader.
REVIEWER_ROLES = frozenset(("relecture", "review", "reviewer"))
#: the human-readable explanation of each refusal reason
PROFILE_REASONS = {
    CAPABILITIES_UNREADABLE: "its `capabilities` are absent or unreadable in the registry",
    NO_PROPOSE: "it does not carry the `propose` capacity",
    ROLES_UNREADABLE: "its `roles` are unreadable in the registry",
    NO_ROLES: "it declares no role",
}
#: the registry states of an agent that no longer lives: the lease reaper
#: writes `dead`, and a `stopped` agent waits for a human. Read by the
#: automatic designation (#3415) and by the reassignment scan of
#: `review_designation_activation` (#3328), so the two never disagree.
NON_LIVE_STATUS = frozenset(("stopped", "dead"))
#: #4491: the runner's marked pause (`status` `blocked`) — a failing
#: credential (`auth_blocked`, L226b), exhausted provider credits, a host that
#: is not ready, a missing account. No turn is taken until the cause is fixed,
#: so a request deposited there would hold the seat. The runner writes the
#: **same** status at the end of every failed turn (`last turn: … (failed)`,
#: or a `429` episode retried in a minute): those stay candidates, like the
#: account's short-window pause (#3876). `is_blocked_pause` is the single
#: reading that tells the named long causes from the short ones.
BLOCKED_STATUS = frozenset(("blocked",))
#: the registry states that forbid designation: the non-live ones and the
#: legacy `paused` state. An operator pause is a **column**, read by
#: `is_available` (#3415), not a status: the row keeps `idle`. A `blocked`
#: status is read by `is_blocked_pause` (#4491), because it covers both a lost
#: seat and the short-window pause that must stay a candidate.
UNAVAILABLE_STATUS = NON_LIVE_STATUS | frozenset(("paused",))
#: #4491: the `status_text` prefix the runner writes when the credential is
#: failing (`auth_failure.STATUS_PREFIX`, L226b). The status is `blocked`; the
#: text is checked too, so a row whose status was not refreshed still does not
#: take a request.
AUTH_BLOCKED_PREFIX = "auth_blocked"
#: the `status_text` prefixes of an operations or budget pause, and (#3973)
#: of an account configuration block (`accounts.CONFIG_BLOCK_PREFIX`, #3969):
#: an agent with no valid account on its host takes no turn until the host is
#: fixed, so a request deposited there would hold the seat. #4491 adds the
#: authentication block (`auth_failure.STATUS_PREFIX`, L226b).
PAUSE_PREFIXES = ("paused", "budget : ", "accounts : ", AUTH_BLOCKED_PREFIX)
#: #4491 B1: the **named long causes** written under `blocked`. Only these
#: make a lost seat: the end-of-turn failure marker (#1268, "failures x1
#: since …: last turn: … (failed)") and the transient rate episode (#1270,
#: "[rate_limited x1 …, retry in 60s, retry at …]", or "quota") are not here —
#: their pause lasts a minute and the reviewer resumes on its own (#3876).
#: `provider_credits.STATUS_PREFIX` and `runner.AgentWorker.HOST_STATUS` are
#: named here rather than imported (the runner is a heavy, higher layer);
#: `PAUSE_PREFIXES` already carries the account, auth and budget blocks.
BLOCKED_LONG_PREFIXES = (
    "provider_credits_exhausted",
    "hôte non prêt",
) + PAUSE_PREFIXES
#: a commit SHA (full or abbreviated): a branch name is not a freeze
_SHA = re.compile(r"[0-9a-f]{7,64}")


def _same_freeze(left: str, right: str) -> bool:
    """The same freeze: equality, or a prefix of at least 7 characters on both sides.

    A `frozen` milestone may carry an abbreviated SHA (finding #1617: milestone
    6281 carries "cbe0d00db") while the collector has the full SHA: strict
    equality wrongly declared `FreezeMoved` (#1775, N1).
    """
    left, right = str(left or "").strip().lower(), str(right or "").strip().lower()
    if left == right:
        return True
    short, long_ = (left, right) if len(left) <= len(right) else (right, left)
    return len(short) >= 7 and long_.startswith(short)


class DesignationError(ValueError):
    """Refused input: the module does not guess, it refuses with a reason."""


class StaleFreeze(DesignationError):
    """The examined freeze is no longer the latest: the `Port` wrote **nothing**.

    A stale designation is not reused: the engine re-reads the latest freeze and
    starts over (never a return to an old head)."""


class FreezeMoved(StaleFreeze):
    """The freeze moved during the write: nothing was written, and the inputs of
    the examined freeze (paths, authors, class) no longer hold.

    The engine does not designate with the inputs of another head: the caller
    recollects the paths, authors and class of the **new** freeze, then replays.
    A changed mail SHA is not enough (Codex review cx2, B1)."""


# --------------------------------------------------------------------------
# the policy: number of required opinions per path
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    """A rule of the versioned policy: patterns and a number of opinions.

    `paths` are patterns of the same family as `review.compile_glob`
    (`**`, `*`, `?`, `[...]`), compiled once at construction. `reviews` is 1
    or 2: the policy knows no other number (PR85), and a declared zero would be
    a rule that says nothing.
    """

    paths: tuple[str, ...]
    reviews: int
    #: the compiled patterns, in declared order
    regexes: tuple = field(default=(), compare=False, repr=False)

    def __post_init__(self):
        paths = tuple(self.paths or ())
        if not paths or any(not isinstance(p, str) or not p.strip() for p in paths):
            raise DesignationError("a review rule needs non-empty path patterns")
        if type(self.reviews) is not int or self.reviews not in (1, 2):
            raise DesignationError(
                "a review rule declares 1 or 2 reviews, not %r" % (self.reviews,))
        try:
            regexes = tuple(review.compile_glob(p) for p in paths)
        except re.error as exc:
            raise DesignationError("invalid review path pattern: %s" % exc) from exc
        object.__setattr__(self, "paths", paths)
        object.__setattr__(self, "regexes", regexes)

    def matches(self, path: str) -> bool:
        return any(regex.match(path) for regex in self.regexes)


def rules_of(declaration) -> tuple[Rule, ...]:
    """The rules of a `train_reviews.projects.<project>.rules` declaration.

    Strict shape, the one `ameesh.mechanics` (#1616) requires at the same
    commit: the project entry is exactly `{rules: [...]}`, each rule exactly
    `{paths: [...], reviews: 1|2}`, with no unknown key. Any other shape is
    refused — no permissive fallback: an unreadable policy designates nobody.
    (The `ameesh-train-reviews-policy/1` schema dresses the whole `train_reviews`
    object, not the project entry: it has nothing to do here.)
    """
    if not isinstance(declaration, dict) or set(declaration) != {"rules"} \
            or not isinstance(declaration["rules"], list) or not declaration["rules"]:
        raise DesignationError("explicit train review rules required; no implicit default")
    out = []
    for entry in declaration["rules"]:
        if (not isinstance(entry, dict)
                or not {"paths", "reviews"} <= set(entry)
                or set(entry) - {"paths", "reviews", "paused_family_reviews"}
                or not isinstance(entry["paths"], list)):
            raise DesignationError("a review rule is {paths: [...], reviews: 1|2}")
        # #6990 : clé de repli de la porte ; ce lecteur de désignation la
        # valide sans l'appliquer (le gel garde ses deux familles).
        paused = entry.get("paused_family_reviews", 0)
        if type(paused) is not int or paused not in (0, 1) \
                or (type(entry.get("reviews")) is int and paused > entry["reviews"]):
            raise DesignationError("paused_family_reviews: 0 or 1 expected, "
                                   "at most reviews")
        out.append(Rule(paths=tuple(entry["paths"]), reviews=entry["reviews"]))
    return tuple(out)


def required_count(rules: Sequence[Rule], paths: Iterable[str],
                   light: int = 0) -> int:
    """The number of opinions required for these paths: the **maximum** of the
    rules and of the declared light floor.

    The light floor comes from the caller that read it (`mechanics.reviews_for`,
    §2: one opinion, #2642); it is never guessed here. `light` defaults to 0 for
    the pure rule reader, whose only inputs are the rules. A path that no rule
    covers counts as the floor. Coverage of non-light paths is checked by the
    policy reader (#1467), not here.
    """
    if type(light) is not int or light < 0:
        raise DesignationError("light opinions: a non-negative integer is expected")
    rules = tuple(rules or ())
    highest = light
    for path in paths or ():
        for rule in rules:
            if rule.matches(path):
                highest = max(highest, rule.reviews)
    return highest


# --------------------------------------------------------------------------
# the candidates: real family, availability, load
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Candidate:
    """A possible reviewer, as the registry describes it.

    `family` is the **real** family of the session
    (`registry.live_harness`); `available`, `load` and `model` come from the
    registry and from the charge computed by the caller (assigned open lots and
    pending reviews, #3004). `model` is only used to choose the model-scoped
    gauges that apply to this reviewer (#2668); it never changes the family or
    the eligibility. The module completes nothing: an empty family or a harness
    outside the known families makes the candidate ineligible.
    """

    name: str
    family: str
    available: bool = True
    load: int = 0
    model: str = ""
    #: #11710 : charge de l'hôte (load1/cœurs + PSI, plus bas = plus léger),
    #: départage après la charge de l'agent, avant le nom
    host_load: float = 0.0

    def eligible(self, *, forbidden_names, forbidden_families, families) -> bool:
        name = (self.name or "").strip()
        family = (self.family or "").strip().lower()
        return bool(name) and self.available and family in families \
            and name not in forbidden_names and family not in forbidden_families


def _forfait_loan(row: Mapping) -> bool:
    """#11544 : la session vivante de cette ligne est-elle un emprunt de
    forfait #11298, et non la famille qu'exécutera une relecture ?

    #11298 (décision owner #269949 a) prête un harnais au forfait à un agent
    **non critique** dont le harnais propre est payé au jeton, pour sa seule
    session de lot : une relecture n'emprunte jamais et repart sous le
    harnais propre de l'agent. Un agent critique en repli (L242b, #10240)
    reste, lui, de la famille de la session réellement exécutée. On ne
    conclut à l'emprunt que sur des preuves lisibles : harnais propre payé
    au jeton, harnais vivant distinct et non payé, rôles déclarés lisibles
    et aucun rôle critique. Un doute (rôles absents ou illisibles,
    descripteurs illisibles) garde la famille vivante.
    """
    raw = dict(row or {})
    declared = str(raw.get("harness") or "").strip().lower()
    live = str(raw.get("session_harness") or "").strip().lower()
    if not declared or not live or live == declared:
        return False
    roles = raw.get("roles")
    if isinstance(roles, str):
        names = [roles]
    elif isinstance(roles, (list, tuple)) and all(isinstance(r, str) for r in roles):
        names = list(roles)
    else:
        names = []
    if not names:
        single = raw.get("role")
        names = [single] if isinstance(single, str) and single.strip() else []
    if not names:
        return False
    from . import roles as roles_mod, sous_utilisation as su
    if su.row_has_role({"roles": names}, roles_mod.CRITICAL_ROLES):
        return False
    try:
        from . import cost as cost_mod
        paid = set(cost_mod.paid_harnesses_of())
    except Exception:  # noqa: BLE001 - descripteurs illisibles : pas d'emprunt prouvé
        return False
    return declared in paid and live not in paid


def review_harness(row: Mapping) -> str:
    """#11544 : le harnais que le tour de relecture de cette ligne exécutera.

    La session vivante (`registry.live_harness`) pour un agent en repli
    critique (#10240), le harnais déclaré pour un emprunt de forfait #11298
    (`_forfait_loan`), puisque la relecture n'emprunte jamais. Le harnais est
    rendu brut (nom précis éventuel), la famille se lit par le canon appelant.
    """
    from . import registry
    row = dict(row or {})
    if _forfait_loan(row):
        return str(row.get("harness") or "")
    return str(registry.live_harness(row) or "")


def live_family(row: Mapping, *, families) -> str:
    """The review family of a registry row, never the declared label blindly.

    `registry.live_harness` (imported locally here so the module remains
    importable without a database) prefers `session_harness` over the declared
    harness: an agent that runs under a borrowed harness (L242b) is of the
    family under which it runs (#10240). Except a #11298 forfait loan, which
    covers the agent's lot session only: a review turn never borrows and runs
    on the agent's own harness, so its review family is the declared one
    (#11544, the same executed harness the gate counts in the verdict
    receipt). A harness outside the known families is not a family; the
    family list comes from the compiled canon (#1616) as soon as it declares
    it.
    """
    family = str(review_harness(row) or "").strip().lower()
    return family if family in families else ""


@dataclass(frozen=True)
class RunnerLiveness:
    """#10506 : l'horloge et la fenêtre de la preuve de vie d'un exécuteur.

    `now` et `window_s` sont lus une fois par passe : un candidat n'est retenu
    que si sa propre ligne de registre porte un `runner_seen_at` plus frais
    que `window_s`, écrit par un exécuteur sur l'hôte courant de l'agent
    (`runner_seen_host == host`) sous une identité d'exécuteur
    (`runner_seen_owner` non vide). Même fenêtre que
    `relocation.runner_liveness_s` : deux passages de relevé, au moins deux
    minutes. Fournir cette preuve active le contrôle ; sans elle, les règles
    de disponibilité antérieures s'appliquent. Doute : une ligne sans preuve
    n'est pas candidate.

    `now` vient de l'horloge de la base (`clock_timestamp()`, la même que
    `write_runner_seen`), jamais de l'horloge locale d'un hôte : un décalage
    d'horloge ferait passer une preuve fraîche pour périmée ou future et
    viderait le vivier (#10506, relecture auditeur, précédent #2625).
    """

    now: float
    window_s: float

    def __post_init__(self):
        object.__setattr__(self, "now", float(self.now))
        object.__setattr__(self, "window_s", float(self.window_s))

    @classmethod
    def from_cfg(cls, cfg, *, now: float) -> "RunnerLiveness":
        from . import relocation
        return cls(now=float(now), window_s=relocation.runner_liveness_s(cfg))


def has_live_runner(row: Mapping, *, liveness: RunnerLiveness) -> bool:
    """Whether `row` proves a live runner for this agent on its host (#10506).

    The proof is the runner's own liveness write (`Runner.report_liveness`,
    #508/#4111): `runner_seen_at` fresh within `liveness.window_s`, on the
    agent's declared host and under an executor owner. A missing, stale,
    future, unreadable or other-host proof is not a proof. A host merely
    having *some* live runner is not enough: on #10492 the host served nine
    other agents while codex1's own unit was gone, and its `runner_seen_at`
    had been stale for two days.
    """
    row = dict(row or {})
    host = str(row.get("host") or "").strip()
    seen_host = str(row.get("runner_seen_host") or "").strip()
    owner = str(row.get("runner_seen_owner") or "").strip()
    seen = row.get("runner_seen_ts")
    if not host or not owner or seen_host != host or seen is None:
        return False
    try:
        seen_ts = float(seen)
        now = float(liveness.now)
        window_s = float(liveness.window_s)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(seen_ts) and math.isfinite(now)
            and math.isfinite(window_s)) or window_s <= 0.0:
        return False
    age = now - seen_ts
    return 0.0 <= age <= window_s


def is_available(row: Mapping, *, closed_hosts: Iterable[str] = (),
                 runner_liveness: Optional[RunnerLiveness] = None) -> bool:
    """Availability in the registry: neither stopped, nor dead, nor in a lost
    `blocked` pause, nor paused, nor under an operator pause, nor a human
    session, nor on a host whose claims are closed (#3328, #3415, #4491),
    nor without a fresh runner-liveness proof when `runner_liveness` is given
    (#10506 : `has_live_runner`).

    An agent in a turn remains available: the mail waits for it and opens its
    next turn. Unavailable are a `stopped`/`dead`/`paused` agent (#3415: a
    reaped lease writes `dead`), a `blocked` agent with a **named long cause**
    (#4491: the runner marks a failing credential, exhausted provider credits,
    a host that is not ready, a missing account; `is_blocked_pause`), an
    `external` session (never run by the executor, L46), an operations or
    budget pause (`status_text` "paused…" or "budget : …", except the
    short-window pause of the account, #3876), an account configuration block
    (#3973: "accounts : …", no valid account on the host, #3969), an
    authentication block (#4491: "auth_blocked…", the credential is failing,
    L226b), an operator pause (`operator_paused`, a column: the row keeps
    `status` `idle` and its text "last turn: …", so the status and the prefixes
    never see it), and — #3328 — an agent whose host is `draining`/`lost`
    (claims closed): the request deposited there is not read until the host
    comes back, so the seat would stay blocked while the freeze waits. The host
    evidence is the one agent-mail uses (`alert_briefs.claims_closed_hosts`,
    #3036); an unreadable host state closes nothing, and a missing lease is not
    read: an idle reviewer is woken by the request mail, so it is still a
    candidate. The end-of-turn failure marker (#1268) and the transient
    `429`/`quota` episode (#1270) are minute-scale pauses, not lost seats:
    they stay candidates like the short window (#3876), as the auditeur's B1
    on #4491 required. A row with no readable mode or status is refused: doubt
    designates nobody.
    """
    row = dict(row or {})
    if (row.get("mode") or "execute") != "execute":
        return False
    # #3415: an operator pause is a human "no new turn" (#2200): the seat would
    # wait for a resume, so the designation never deposits a request there.
    if row.get("operator_paused") or row.get("review_hold"):
        return False
    status = str(row.get("status") or "").strip().lower()
    if not status or status in UNAVAILABLE_STATUS:
        return False
    # #4491: a `blocked` row is the runner's marked pause. Only the account's
    # short window (#3876) may keep it a candidate; an authentication, host,
    # database or account block takes no turn and would hold the seat.
    if is_blocked_pause(row):
        return False
    text = str(row.get("status_text") or "").strip().lower()
    if any(text.startswith(prefix) for prefix in PAUSE_PREFIXES) \
            and not is_short_window_pause(text):
        return False
    host = str(row.get("host") or "").strip()
    closed = {str(value).strip() for value in closed_hosts or () if str(value).strip()}
    if host and host in closed:
        return False
    if runner_liveness is not None and not has_live_runner(row, liveness=runner_liveness):
        return False
    return True


def is_short_window_pause(text: str) -> bool:
    """#3876: a budget pause that is only the account's short window (#3779).

    The runner writes the short-window refusal (cooldown, start gap, `2/2
    concurrent turns`) under the budget prefix, like a gauge pause. It lasts
    minutes, at most `account_window.COOLDOWN_MAX_S`: on 27/10 such a pause on
    cx1 and cx2 removed the whole codex family from the freeze of #3843, and a
    two-opinion lot waited for a hand designation while cx2 reviewed again
    within minutes. The request mail waits for the next admitted turn, as for
    an agent in a turn; a gauge pause (threshold, overage) stays unavailable.
    """
    from . import account_window, budget
    text = str(text or "").strip()
    prefix = budget.PAUSE_PREFIX.strip().lower()
    if not text.lower().startswith(prefix):
        return False
    rest = text[len(prefix):].lstrip()
    mark = budget.CRITICAL_MARK.lower()
    if rest.lower().startswith(mark):
        rest = rest[len(mark):]
    return account_window.is_short_window(rest)


def is_budget_pause(row: Mapping) -> bool:
    """#6664: a budget pause that really holds the agent, short window apart.

    The runner writes a gauge/account pause under `budget : ` and the agent
    takes no turn until the gauge goes down or the account is switched
    (event #207575: claude1, "account secondaire, five_hour 77 %" until
    08:30Z). The account's short window (#3876) is written the same way but
    lasts minutes and leaves the agent a candidate, so it is not read as a
    hold here. The text is read alone, like `is_available`: a status not yet
    refreshed must not send a reminder or a review request to an agent that
    will not read it.
    """
    from . import budget
    text = str((row or {}).get("status_text") or "").strip()
    prefix = budget.PAUSE_PREFIX.strip().lower()
    return text.lower().startswith(prefix) and not is_short_window_pause(text)


def is_blocked_pause(row: Mapping) -> bool:
    """#4491: a `blocked` pause with a **named long cause**, not a short pause.

    The runner writes **one** status, `blocked`, for very different causes:
    a failing credential (`auth_blocked`, L226b), exhausted provider credits,
    a host that is not ready, a missing account, a gauge pause — and, at the
    end of **every failed turn**, a minute-scale retry (#1268 failure marker,
    #1270 `429`/`quota` episode with its `retry at`), and the account's
    short-window refusal (#3779). Only the named long causes take no turn
    until a human or the next poll fixes them; the failed-turn and short-window
    pauses stay reviewer candidates (#3876 and the auditeur's B1 on #4491).
    Treating the failure marker as a lost seat made a reviewer who failed one
    turn lose its seat and be replaced 60 s before resuming.

    A row that is not `blocked` is never a blocked pause: the long pauses
    written as `status_text` prefixes are read by `PAUSE_PREFIXES`. A long
    series of real failures is not read here either: the runner itself stops
    the agent after its fast-failure threshold (`stopped`, already a non-live
    status), and a slow series is an incident for the alerts, not a proof
    that the reviewer will not read its request.
    """
    if str((row or {}).get("status") or "").strip().lower() not in BLOCKED_STATUS:
        return False
    text = str((row or {}).get("status_text") or "").strip().lower()
    if not any(text.startswith(prefix) for prefix in BLOCKED_LONG_PREFIXES):
        return False
    if is_short_window_pause(text):
        return False
    from . import account_window
    return not account_window.is_short_window(text)


def reviewed_projects(row: Mapping) -> list[str]:
    """#3185: the projects a registry row reviews beside its team (`relit`).

    The column is a text array; a reader that returns it as `{a,b}` text is
    read the same way as `projects.agent_projects` does. NULL or absent: none.
    """
    declared = (row or {}).get("relit")
    if not declared:
        return []
    if isinstance(declared, str):
        declared = declared.strip("{}").split(",")
    return [p for p in (str(value or "").strip() for value in declared) if p]


def is_ephemeral(row: Mapping) -> bool:
    """#3411: an ephemeral agent (`ameesh agent spawn --ttl`) is never an
    automatic reviewer, alive or expired, idle or not.

    The two ephemerals of #3389 were designated reviewers of ordinary lots
    (one living, one expired): a measurement agent created for a one-off
    experiment has no reviewing role, and an expired one is dead. No exception
    is opened for a "review ephemeral": `agent spawn` can only grant
    `read`/`propose` (`canon.EPHEMERAL_CAPABILITIES`), so no ephemeral is
    created for that role today. An explicit mark would have to be added to the
    spawn contract and read here. The guard belongs to the automatic
    **selection** of candidates, never to the reassignment of a seat already
    written (a manual designation of an ephemeral stays possible).
    """
    return bool((row or {}).get("ephemeral"))


def is_retired(row: Optional[Mapping]) -> bool:
    """#3460: the agent was retired (`ameesh agent retire`): never designated."""
    return bool((row or {}).get("retired_ts"))


def _array_values(value) -> Optional[list[str]]:
    """The values of a registry text array, or None when it cannot be read.

    psycopg returns a list; a stored dump may carry the `{a,b}` text form.
    A scalar is a one-value array, as canon `_list` accepts a string too.
    Any other type is unreadable: the caller must not guess from it.
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        return [part.strip().strip('"') for part in text.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set, frozenset)):
        # un élément NULL d'un tableau Postgres n'est pas un rôle
        return [str(part).strip() for part in value if part is not None]
    return None


def reviewer_role(row: Mapping) -> bool:
    """#7174: does the registry card declare the reviewer role?

    An agent whose card declares `relecture` (or its aliases, `REVIEWER_ROLES`)
    is a reviewer by role: the roadmap sleep never pauses it and the capacity
    does not count it (#3256 §2.3, `AUDITEUR.md`, « Capacité au repos »). The
    role is read on the registry column `canon_sync` copies from the card, like
    `reviewer_eligibility` reads `capabilities` and `roles`.

    `roles` NULL means the card declares none (a clean non-reviewer, as
    `reviewer_eligibility` reads it). A value that cannot be read is a doubt:
    True, so the sleep spares the agent rather than pausing a possible
    reviewer on unreadable input.
    """
    roles = (row or {}).get("roles")
    if roles is None:
        return False
    values = _array_values(roles)
    if values is None:
        return True
    return any(str(value).strip().lower() in REVIEWER_ROLES for value in values)


def reviewer_eligibility(row: Mapping) -> tuple[bool, str]:
    """#4779: does this registry row's card allow the agent to review?

    `(True, "")` when the card proves both the `propose` capacity and at least
    one role, otherwise `(False, reason)` with a reason from `PROFILE_REASONS`.

    A missing/unreadable `capabilities` field is a **read failure**, not a
    refusal: the caller journals it (`UNREADABLE_PROFILE_REASONS`). A readable
    list without `propose` is a clean refusal. `roles` NULL means the card
    declares none (canon `_roles` returns None when the key is absent) and is
    a clean refusal too; only a non-array value is a read failure.
    """
    caps = (row or {}).get("capabilities")
    if caps is None:
        return False, CAPABILITIES_UNREADABLE
    values = _array_values(caps)
    if values is None:
        return False, CAPABILITIES_UNREADABLE
    if REVIEWER_CAPABILITY not in {value.strip().lower() for value in values}:
        return False, NO_PROPOSE
    roles = (row or {}).get("roles")
    if roles is None:
        return False, NO_ROLES
    values = _array_values(roles)
    if values is None:
        return False, ROLES_UNREADABLE
    if not [value for value in values if value]:
        return False, NO_ROLES
    return True, ""


def candidates_from_registry(rows: Iterable[Mapping], *, loads: Optional[Mapping] = None,
                             host_loads: Optional[Mapping] = None,
                             project: str = "", families,
                             closed_hosts: Iterable[str] = (),
                             unreadable_profiles: Optional[list] = None,
                             relief: Iterable[str] = (),
                             unproductive: Iterable[str] = (),
                             runner_liveness: Optional[RunnerLiveness] = None) -> list[Candidate]:
    """The candidates of a project: real family, availability, caller's charge.

    `loads` maps a name to the agent's charge (`review_designation_activation.
    _loads`: open lots assigned to them plus the reviews they still owe,
    #3004); when absent, the load is zero. `project` (the lot's `app`)
    restricts to agents of the same team: an ameesh lot is reviewed by an
    ameesh agent. An empty project does not filter — the caller knows what it
    is doing. `closed_hosts` (#3328) is the host liveness evidence from
    `alert_briefs.claims_closed_hosts`: a candidate whose host is closed is not
    available, exactly as agent-mail does not deliver there.

    #3185: an agent whose card declares the project under `relit:` is a
    candidate too, with its real family like any other: a project whose own
    agents cover a single family (nexlink: codex, plus DeepSeek harnesses)
    gets its second family from declared reviewers of another team. The
    exclusions (authors, correctors, the project's pilot) stay the caller's.
    #3411: an ephemeral agent is never a candidate (`is_ephemeral`).
    #3460: nor is a retired agent (`is_retired`).
    #4779: nor is an agent whose card does not prove the `propose` capacity
    and a role (`reviewer_eligibility`). An unreadable capability/roles field
    is not a proof: the candidacy is refused and the caller can journal it
    through `unreadable_profiles` (a list of `(name, reason)`).
    #10172 (owner decision #249994 a): `relief` names the families short of
    reviewers (`review_pace_relief.starved`); an agent of such a family held
    by its pace cap alone (`review_pace_relief.pace_only_row`) is available:
    its runner serves the review request past the pace cap, never past a hard
    cap nor into overage.
    #10283: `unproductive` names the agents whose recent turns used no token
    (input, cached and output all read as zero) **and** whose recorded end
    proves the turn produced nothing (`failed`/`interrupted`): a short bounded
    guard keeps them out of the candidacy, then they are re-probed (their
    credit may be exhausted). The caller reads the ledger and the turn ends
    and bounds the guard; a 0/0 turn whose end is `completed` answered
    (#10256), and an absent, unknown or unreadable measure names nobody
    (doubt).
    #10506: `runner_liveness` is the machine-read proof that an executor
    serves each agent on its own host (`has_live_runner`); when the caller
    passes it, a stale, missing, mismatched or future proof makes the
    candidate unavailable, including the pace-relief path (a family in
    shortage never revives a row whose runner is gone).
    """
    from . import review_pace_relief
    relief = {str(value or "").strip().lower() for value in relief or ()} - {""}
    unproductive = {str(value or "").strip() for value in unproductive or ()} - {""}
    loads = loads or {}
    # #11710 : la charge de l'hôte (lue par l'appelant, `host_priority`) est
    # un départage de plus dans une même famille, jamais une disponibilité.
    host_score = {}
    for host, value in (host_loads or {}).items():
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number == number and number >= 0:  # not NaN, nonnegative
            host_score[str(host)] = number
    wanted = (project or "").strip()
    closed = {str(value).strip() for value in closed_hosts or () if str(value).strip()}
    out = []
    for row in rows or ():
        if is_ephemeral(row) or is_retired(row) or row.get("review_hold"):
            continue
        team = str((row or {}).get("team") or "").strip()
        if wanted and team != wanted and wanted not in reviewed_projects(row):
            continue
        name = str((row or {}).get("name") or "").strip()
        if not name:
            continue
        eligible, reason = reviewer_eligibility(row)
        if not eligible:
            if reason in UNREADABLE_PROFILE_REASONS and unreadable_profiles is not None:
                unreadable_profiles.append((name, reason))
            continue
        try:
            load = int(loads.get(name, 0))
        except (TypeError, ValueError):
            load = 0
        row = dict(row or {})
        model = str(row.get("model") or row.get("session_model") or "").strip()
        family = live_family(row, families=families)
        runner_ok = (runner_liveness is None
                     or has_live_runner(row, liveness=runner_liveness))
        available = runner_ok and (
            is_available(row, closed_hosts=closed) or (
                family in relief and review_pace_relief.pace_only_row(row)
                and str(row.get("host") or "").strip() not in closed))
        if name in unproductive:
            # #10283 : un tour mesuré à zéro jeton n'a rien produit ; la
            # famille garde ses autres agents, ce nom seul attend un tour
            # productif.
            available = False
        out.append(Candidate(name=name, family=family,
                             available=available,
                             load=max(load, 0),
                             model=model,
                             host_load=host_score.get(
                                 str(row.get("host") or ""),
                                 float("inf") if host_score else 0.0)))
    return out


# --------------------------------------------------------------------------
# the selection: two distinct families, excluding every author (correctors
# included)
# --------------------------------------------------------------------------

def proven_families(author) -> set:
    """Every model family **proven** for one author row (#3584).

    A row carries its unique family in `family`; when an actor wrote under
    several families (a codex agent that froze in a deepseek fallback session,
    #2924 B6), `family` is empty by ambiguity and `families` keeps the whole
    proven set. That set is a proof, not an unknown: the caller excludes each
    of its families instead of waiting. Placeholders are not proofs, and a
    `test_only` corrector (#3518) forbids only their name.
    """
    row = dict(author or {}) if isinstance(author, Mapping) \
        else {"name": str(author or "").strip()}
    if row.get("test_only"):
        return set()
    proven = set()
    family = str(row.get("family") or "").strip().lower()
    if family and family not in PLACEHOLDER_FAMILIES:
        proven.add(family)
    values = row.get("families")
    if isinstance(values, (list, tuple, set, frozenset)):
        for value in values:
            value = str(value or "").strip().lower()
            if value and value not in PLACEHOLDER_FAMILIES:
                proven.add(value)
    return proven


def families_of(authors: Iterable) -> tuple[set, set]:
    """`(names, families)` forbidden, drawn from the authors of the frozen content.

    An author is `{"name", "family", "families"}`: the lot's assignee, each
    co-author and each reviewer who pushed a correction onto the head (exact
    evidence #1465, canon §2 and #2888). `families` carries every proven
    family when the actor wrote under several (#2924 B6): each one is
    forbidden (#3584). A `test_only` corrector (#3518/#3577) forbids only
    their name: their tests do not author the product delta, even on a
    sensitive path. An author with no proof is not guessed: `select` then
    waits instead of designating (see `unknown_families`).
    """
    names, families = set(), set()
    for author in authors or ():
        row = dict(author or {}) if isinstance(author, Mapping) \
            else {"name": str(author or "").strip()}
        name = str(row.get("name") or "").strip()
        if name:
            names.add(name)
        families.update(proven_families(row))
    return names, families


def unknown_families(authors: Iterable) -> list[str]:
    """The authors without any proven real family (empty or a label).

    Without a proof, a reviewer's independence cannot be proven: a reviewer
    of the same real family would be designated without anyone knowing. A
    row whose `families` set is non-empty is **not** unknown (#3584): the
    caller excludes each of those families. A `test_only` corrector (#3518)
    forbids only their name, as in `families_of`: their family is not needed,
    so they are never unknown (#3658)."""
    out = set()
    for author in authors or ():
        row = dict(author or {}) if isinstance(author, Mapping) \
            else {"name": str(author or "").strip()}
        name = str(row.get("name") or "").strip()
        if name and not row.get("test_only") and not proven_families(row):
            out.add(name)
    return sorted(out)


def names_of(rows: Iterable) -> set:
    """The names carried by `{name, ...}` rows or bare strings, stripped.

    The selection applies it to its `fixers` input: the same rows may be read
    from a journal mark (strings) or from the frozen range (mappings). A
    corrector's family comes from `families_of`, never from the name.
    """
    names = set()
    for row in rows or ():
        name = str((row or {}).get("name") or "").strip() if isinstance(row, Mapping) \
            else str(row or "").strip()
        if name:
            names.add(name)
    return names


def manual_seats(already: Iterable, *, authors: Iterable = (), fixers: Iterable = (),
                 families, excluded_families: Iterable = ()) -> list:
    """The manual reviewers that can count toward the required opinions.

    A manual reviewer is kept in the column whatever happens (`#2627`); this
    helper only says which ones cover a seat: a known family from the policy,
    distinct from every author's family, distinct from the other manual
    reviewers, and not an author itself. An unknown family, or the author's
    family, does not prove independence: the seat remains to designate.

    `fixers` are the designated reviewers who pushed a small first-round
    correction (#2739). They are authors of the head (#2888): their family is
    forbidden exactly like any author's, and the agent itself cannot count a
    seat — it would be reviewing its own fix. The name list is kept as a
    safety net when the caller's `authors` list is partial. A row with no
    proven family (`test_only`, #3518, or a corrector whose commit the author
    rewrote, #4457) excludes only the name; its family stays eligible.

    `excluded_families` (#9939) are the families the lot itself excludes from
    its review (confidentiality): a manual seat of one covers nothing, like an
    unknown family, and the selection must provide the opinion elsewhere.
    """
    names, forbidden = families_of(authors)
    fixer_names = names_of(fixers)
    forbidden = forbidden | families_of(fixers)[1]
    excluded = {str(value or "").strip().lower()
                for value in excluded_families or () if str(value or "").strip()}
    forbidden = forbidden | excluded
    if unknown_families(authors):
        # An author of unknown family makes every reviewer's independence
        # unprovable: no manual reviewer can cover a seat either (#2627).
        return []
    covered = set(forbidden)
    seats = []
    seen_names = set()
    for row in already or ():
        row = dict(row or {})
        name = str(row.get("name") or "").strip()
        family = str(row.get("family") or "").strip().lower()
        if (not name or name in seen_names or name in names or name in fixer_names
                or not family or family in PLACEHOLDER_FAMILIES
                or family not in families or family in covered):
            continue
        seen_names.add(name)
        covered.add(family)
        seats.append({"name": name, "family": family})
    return seats


def automatic_seats(automatic: Iterable, *, authors: Iterable = (), fixers: Iterable = (),
                    families, excluded_families: Iterable = ()) -> list:
    """The automatic reviewers already designated for **the same freeze** (#3596).

    A retry of the same freeze keeps the seats it already handed out: they
    count as covered seats; only the missing ones are selected, and none is
    mailed again. They remain **automatic** (a new freeze retires them as
    today) and are therefore kept apart from `manual_seats`, which carries the
    manual exception. A manual seat that names the same agent or family is
    discarded by the caller, never the automatic one: the seat was already
    provided, and counting it twice would admit an opinion nobody holds.

    The independence rules are those of the first selection: a known family
    from the policy, outside every author's family and every corrector's
    family, and the agent itself is never a seat. An author of unknown family
    makes independence unprovable: no seat counts (canon §2). A family the lot
    excludes (#9939) never covers a seat either: the seat stays to provide.
    """
    if unknown_families(authors):
        return []
    names, forbidden = families_of(authors)
    fixer_names = names_of(fixers)
    forbidden = forbidden | families_of(fixers)[1]
    forbidden = forbidden | {str(value or "").strip().lower()
                             for value in excluded_families or ()
                             if str(value or "").strip()}
    covered = set(forbidden)
    seats = []
    seen_names = set()
    for row in automatic or ():
        row = dict(row or {})
        name = str(row.get("name") or "").strip()
        family = str(row.get("family") or "").strip().lower()
        if (not name or name in seen_names or name in names or name in fixer_names
                or not family or family in PLACEHOLDER_FAMILIES
                or family not in families or family in covered):
            continue
        seen_names.add(name)
        covered.add(family)
        seats.append({"name": name, "family": family})
    return seats


def _finite(value) -> Optional[float]:
    """A finite float, or None; a malformed advance is ignored, never guessed."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _normalise_advances(advances) -> dict:
    """`{family: advance}` or `{family: {scope: advance}}`, numbers only.

    A flat value is the family's general advance; a nested mapping carries the
    general `""` key and one key per model scope (`fable`), so a candidate's
    model can pick the gauges that apply to it (#2668, cx3 B/P1). A nested
    `None` means the family carries that scope but no account has a current
    applicable reading: the model is neutral, never rescued by the general
    reading of an account whose scoped window is stale.
    """
    out: dict = {}
    for family, value in (advances or {}).items():
        family = str(family or "").strip().lower()
        if not family:
            continue
        if isinstance(value, Mapping):
            nested = {}
            for scope, number in value.items():
                scope = str(scope or "").strip().lower()
                if number is None:
                    nested[scope] = None
                    continue
                number = _finite(number)
                if number is not None:
                    nested[scope] = number
            if nested:
                out[family] = nested
        else:
            number = _finite(value)
            if number is not None:
                out[family] = number
    return out


def _advance_of(candidate, pace: Mapping) -> float:
    """The advance applicable to one candidate, model-scoped gauges included.

    A scope counts when its name is part of the candidate's model, the rule of
    `accounts.model_scoped`; the general `""` reading is used only when no
    scope matches. A matching scope with no current reading (`None`) makes the
    candidate neutral (0) — it does not fall back to the general reading of a
    stale account (cx3 B/P1). A family absent from `pace` is neutral too.
    """
    entry = pace.get((candidate.family or "").strip().lower())
    if entry is None:
        return 0.0
    if not isinstance(entry, Mapping):
        return entry
    model = str(getattr(candidate, "model", "") or "").strip().lower()
    matching = [value for scope, value in entry.items()
                if scope and scope in model]
    if matching:
        values = [value for value in matching if value is not None]
        return max(values) if values else 0.0
    general = entry.get("")
    return general if general is not None else 0.0


def _fixer_provenance_text(rows: Iterable) -> str:
    """#4679/#7252 : ce que le gel dit d'un correcteur écarté sur preuve.

    Un reçu de correction introuvable (rebase/amend avant push) est un doute :
    le nom et le SHA local sont dits. Un correctif retiré retrouvé par la
    citation de l'auteur dit le SHA et la citation. Chaîne vide sans preuve.
    """
    doubts: dict = {}
    rewrites: dict = {}
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        if row.get("unresolved"):
            doubts[name] = str(row.get("unresolved") or "").strip()
        if row.get("rewritten"):
            rewrites[name] = (str(row.get("rewritten") or "").strip(),
                              str(row.get("cited") or "").strip())
    text = ""
    if doubts:
        text += (" (unresolved correction: %s — commit not recoverable,"
                 " excluded by doubt)" % ", ".join(
                     "%s %s" % (name, sha[:12])
                     for name, sha in sorted(doubts.items())))
    if rewrites:
        text += (" (rewritten correction: %s)" % ", ".join(
            "%s %s%s" % (name, sha[:12],
                         " cited by %s" % cited[:12] if cited else "")
            for name, (sha, cited) in sorted(rewrites.items())))
    return text


def _by_delta_select(*, required: int, authors, candidates, families, already,
                     fixers, hypothetical=(), deltas, global_families=(),
                     advances=None, automatic=(), verdict_seats=(), preferred=(),
                     excluded_families=(), unproductive=(),
                     provenance_exit=False):
    """#7745 : la sélection quand la provenance se lit par delta d'auteur.

    Même sortie que `select`, mais l'indépendance se juge par delta : la
    famille d'un auteur d'un commit n'interdit un relecteur que pour ce
    commit, jamais pour les autres. La couverture peut donc demander
    `required + 1` familles — une tête à deux familles d'auteurs en demande
    trois — et `review_deltas.minimal_seats` en choisit le plus petit ensemble
    dans l'ordre de préférence des candidats (plan, charge, nom).

    Un siège manuel ou automatique de la famille d'un auteur d'un **autre**
    delta reste valable : il couvre les deltas que sa famille n'a pas écrits.
    Seule une famille qui a écrit **tous** les deltas ne couvre rien. #10671 :
    une famille globale (#2924) reste ajoutée à tous les deltas de commit et
    forme en plus son propre delta (voir `review_deltas.delta_families`) ; si
    cette provenance laisse moins de `required` familles éligibles sur un delta
    de commit, la désignation attend (jamais `missing 0`) avec la raison
    explicite `IMPOSSIBLE_PROVENANCE`. #10676 : `provenance_exit` (décision
    tracée sur cette tête, `review_provenance_exit`) lève cette impossibilité :
    le delta retrouve la borne #10062 et toutes ses familles éligibles sont
    désignées. Les noms restent exclus partout : un
    auteur ou un correcteur de la tête ne relit aucun de ses commits (#2888).

    `verdict_seats` (#10206) sont les sièges déjà couverts par un verdict `ok`
    sur la tête gelée, report compris. Ils se valident et se comptent comme
    les sièges automatiques du même gel : une famille déjà assise par un avis
    n'est ni redésignée ni annoncée manquante.
    """
    from . import review_deltas
    deltas = [frozenset(str(value).strip().lower() for value in delta or ()
                        if str(value).strip()) for delta in deltas or ()]
    if not deltas:
        return None                      # pas de lecture : chemin historique
    glob = {str(value).strip().lower() for value in global_families or ()
            if str(value).strip()}
    # #10671/#10676 (N2) : un appelant qui passe encore les familles globales
    # à part (sans `delta_families`) les voit traitées de la même façon : unies
    # à chaque delta de commit (contrat #2924) et formant leur propre delta.
    deltas = review_deltas.with_carried(deltas, glob)
    excluded = {str(value).strip().lower() for value in excluded_families or ()
                if str(value).strip()}
    common = set(deltas[0])
    for delta in deltas[1:]:
        common &= set(delta)
    names, author_families = families_of(authors)
    registered_fixers = list(fixers or ())
    simulated_fixers = list(hypothetical or ())
    fixer_names = names_of(registered_fixers)
    hypothetical_names = names_of(simulated_fixers) - fixer_names
    # #4679/#7252 : le doute ou la réécriture d'un correcteur est dit au gel,
    # quel que soit le chemin de sélection (par delta ou historique).
    fixer_provenance = _fixer_provenance_text(
        registered_fixers + simulated_fixers)
    forbidden_names = names | fixer_names | hypothetical_names
    out = {"state": NONE, "required": required, "reviewers": [], "missing": 0,
           "manual": [], "why": "no review required",
           "forbidden": sorted(common),
           "author_families": sorted(author_families),
           "excluded_families": sorted(excluded),
           "seat_families": [], "seats": [], "families": [],
           "fixers": sorted(fixer_names)}
    if required == 0:
        return out
    unknown = unknown_families(authors)
    if unknown:
        out.update({"state": WAITING, "missing": required,
                    "why": "author family unknown: %s" % ", ".join(unknown)})
        return out
    declared = {str(value).strip().lower() for value in families or ()
                if str(value).strip()}

    def valid_seat(row):
        row = dict(row or {})
        name = str(row.get("name") or "").strip()
        family = str(row.get("family") or "").strip().lower()
        if (not name or name in forbidden_names or not family
                or family in PLACEHOLDER_FAMILIES or family in common
                or family in excluded
                or (declared and family not in declared)):
            return None
        return {"name": name, "family": family}

    seats: list = []
    kept: list = []
    voted: list = []
    seat_families: set = set()
    seat_names: set = set()
    for row in already or ():
        seat = valid_seat(row)
        if seat is None or seat["family"] in seat_families:
            continue
        seats.append(seat)
        seat_families.add(seat["family"])
        seat_names.add(seat["name"])
    for row in automatic or ():
        seat = valid_seat(row)
        if (seat is None or seat["name"] in seat_names
                or seat["family"] in seat_families):
            continue
        kept.append(seat)
        seat_families.add(seat["family"])
        seat_names.add(seat["name"])
    # #10206 : les sièges déjà couverts par un verdict `ok` sur la tête gelée
    # (report compris) comptent comme les sièges automatiques de ce gel : une
    # famille assise par son avis n'est ni redésignée ni dite manquante. Le
    # manual et le siège déjà désigné gardent la priorité sur le même nom ou la
    # même famille.
    for row in verdict_seats or ():
        seat = valid_seat(row)
        if (seat is None or seat["name"] in seat_names
                or seat["family"] in seat_families):
            continue
        voted.append(seat)
        seat_families.add(seat["family"])
        seat_names.add(seat["name"])
    out.update({"manual": seats, "seat_families": sorted(seat_families),
                "seats": [dict(row) for row in seats + kept + voted]})
    pace = _normalise_advances(advances)
    preferred_order = {str(name): index for index, name in enumerate(preferred or ())}

    def order(candidate):
        return (preferred_order.get(candidate.name, len(preferred_order)),
                _advance_of(candidate, pace), candidate.load, candidate.host_load, candidate.name)

    eligible = [c for c in candidates or ()
                if c.eligible(forbidden_names=forbidden_names | seat_names,
                              forbidden_families=common | seat_families | excluded,
                              families=families)]
    best: dict = {}
    for candidate in eligible:
        family = str(candidate.family or "").strip().lower()
        if not family:
            continue
        current = best.get(family)
        if current is None or order(candidate) < order(current):
            best[family] = candidate
    ordered = sorted(best.values(), key=order)
    available = [str(candidate.family or "").strip().lower() for candidate in ordered]
    carried = () if provenance_exit else tuple(sorted(glob))
    target = review_deltas.minimal_seats(
        deltas, available, required, already=seat_families,
        policy_families=families, carried_families=carried,
        lifted=bool(provenance_exit))
    if target is None:
        # #3596/#2447 : la couverture complète est hors de portée, mais les
        # familles présentes sont pourvues tout de suite (au plus les sièges
        # requis) ; le gel attend le reste au lieu de ne rien désigner. Un
        # harnais emprunté ne doit pas écarter la seule famille indépendante.
        target = available[:max(required - len(seat_families), 0)]
    chosen = [best[family] for family in (target or ()) if family in best]
    reviewers = [dict(row) for row in kept]
    reviewers.extend(dict(row) for row in voted)
    reviewers.extend({"name": c.name, "family": c.family} for c in chosen)
    out["reviewers"] = reviewers
    out["families"] = sorted(set(available) - seat_families)
    families_now = list(seat_families) + [
        str(candidate.family or "").strip().lower() for candidate in chosen]
    if target is not None and review_deltas.covered(
            deltas, families_now, required, policy_families=families,
            carried_families=carried, lifted=bool(provenance_exit)):
        why = ("designated %d reviewer(s) covering %d author delta(s)"
               % (len(chosen), len(deltas)))
        if seats:
            why += " (manual seats retained: %s)" % ", ".join(
                "%s/%s" % (seat["name"], seat["family"]) for seat in seats)
        if kept:
            why += " (kept %d already designated for this freeze)" % len(kept)
        if voted:
            why += (" (%d seat(s) already covered by a verdict on this head)"
                    % len(voted))
        if fixer_names or hypothetical_names:
            why += (" (corrector(s) excluded: %s)"
                    % (", ".join(sorted(fixer_names | hypothetical_names))))
        why += fixer_provenance
        if pace and chosen:
            reading = ["%s %+.0f pt" % (c.family.strip().lower(),
                                        _advance_of(c, pace) * 100)
                       for c in chosen if c.family.strip().lower() in pace]
            if reading:
                why += " (plan pace: %s)" % ", ".join(reading)
        if chosen:
            why += " (load: %s)" % ", ".join(
                "%s %d" % (c.name, max(int(c.load or 0), 0)) for c in chosen)
        out.update({"state": DESIGNATED, "missing": 0, "why": why})
        return out
    # Le manque se lit avec **toutes** les familles candidates disponibles :
    # un delta peut n'avoir qu'un avis alors que d'autres familles restent
    # libres pour les autres deltas.
    gaps = review_deltas.uncovered(deltas, families_now + available, required,
                                   policy_families=families,
                                   carried_families=carried,
                                   lifted=bool(provenance_exit))
    # #8209 : une famille déjà assise (siège, avis gardé ou désignée à
    # l'instant) n'est plus « éligible » : un second avis de la même famille
    # ne compte pas. La sortie nommait sinon la famille qu'elle venait de
    # pourvoir (« eligible families: claude » avec auditeur/claude désigné),
    # et le pilote cherchait un second relecteur claude que la porte refuse.
    seated = set(families_now)
    remaining = sorted(set(available) - seated)
    unavailable = sorted(declared - common - seated - set(available) - excluded)
    why = ("%d independent review(s) missing by author delta "
           "(eligible families: %s; forbidden author families: %s; "
           "uncovered deltas: %s)"
           % (sum(row["missing"] for row in gaps) or required,
              ", ".join(remaining) or "none",
              ", ".join(sorted(common)) or "none",
              "; ".join("%d (author families: %s; %d missing)"
                        % (row["index"] + 1,
                           ", ".join(row["families"]) or "none",
                           row["missing"])
                        for row in gaps) or "none"))
    if unavailable:
        # #8209 : la famille qui manque, sans relecteur disponible (pause,
        # sommeil humain, arrêt) : c'est elle qu'il faut attendre ou libérer.
        why += (" (families without an available reviewer: %s)"
                % ", ".join(unavailable))
    provenance = []
    for row in gaps:
        reason = str(row.get("impossible_provenance") or "").strip()
        if reason and reason not in provenance:
            provenance.append(reason)
    if provenance:
        from . import review_provenance_exit
        why += "; " + "; ".join(provenance)
        why += "; " + review_provenance_exit.exits()
    if fixer_names or hypothetical_names:
        why += (" (corrector(s) excluded: %s)"
                % (", ".join(sorted(fixer_names | hypothetical_names))))
    idle = sorted(set(unproductive) - set(forbidden_names))
    if idle:
        why += (" (recent turns measured 0 tokens without an effective end,"
                " re-probed after 2 h: %s)" % ", ".join(idle))
    why += fixer_provenance
    out.update({
        "state": WAITING,
        "missing": max((row["missing"] for row in gaps), default=required),
        "why": why,
    })
    return out


def select(*, required: int, authors: Iterable = (), candidates: Iterable = (),
           families, already: Iterable = (), fixers: Iterable = (),
           hypothetical: Iterable = (),
           advances: Optional[Mapping] = None, automatic: Iterable = (),
           verdict_seats: Iterable = (),
           preferred: Iterable = (), deltas=None, global_families=(),
           excluded_families: Iterable = (),
           unproductive: Iterable = (), provenance_exit: bool = False) -> dict:
    """Chooses `required` (1 or 2) independent reviewers, by plan pace then load.

    - each reviewer's family differs from that of **every** author, and for two
      opinions the two families differ from each other (canon §2);
    - the family comes from the real session (`Candidate.family`), never from
      the name;
    - an unavailable candidate, without a known family, an author itself, or an
      agent that pushed a reviewer's correction is discarded: a reviewer's
      correction makes its author an author of the head (#2888), so neither the
      exact agent nor its family can review that head;
    - an author whose real family is unknown (empty or a label) makes the
      designation **wait**: without it, a reviewer's independence is not proven
      (canon §2);
    - `advances` maps a family to its advance over the plan pace, in points
      (`review_pace`; positive = ahead, negative = behind). A family value may
      be a `{scope: advance}` mapping: the general `""` plus the model-scoped
      buckets, selected by the candidate's `model` (a `fable` bucket counts
      only for a Fable reviewer, never for another model or an unknown one).
      When several families are eligible, the family **furthest behind** comes
      first; an absent reading is neutral (0, at its pace), so the other
      criteria decide (#2668, #1561). Never a reason to discard an eligible
      family: two opinions still take two distinct families;
    - the load of the agent only breaks a pace tie (least loaded first), then
      the name: the same order chooses the family's representative and orders
      the families; the selection is deterministic. The load is the caller's
      charge (`Candidate.load`), which counts the agent's open lots **and** the
      reviews they still owe (#3004);
    - `already` names the manual reviewers already designated (#2627). The ones
      that prove an independent family cover a seat; only the **missing** seats
      are designated, never a manual reviewer removed or overridden;
    - `automatic` names the automatic reviewers already designated for **this
      freeze** (#3596): a retry keeps their seats and only provides the missing
      ones. They count like the manual seats, never twice (a name or family
      already covered by a manual seat is skipped), and they stay automatic:
      a new freeze retires them as today;
    - `verdict_seats` names the reviewers whose `ok` verdict is already on the
      frozen head, a carried verdict included (#10206). The gate counts that
      verdict; the designation must count its seat too, otherwise a family
      whose reviewer is paused at the freeze is announced missing while its
      opinion exists. They count like the automatic seats of this freeze (one
      family covers one seat, an author or corrector covers none) and are never
      mailed again. Only an `ok` verdict is a seat: a `blocked` one stays due;
    - `preferred` names the previous freeze's automatic seats (#7442). Only
      current eligible candidates can retain a seat: manual seats and current
      automatic seats win, and author/corrector exclusions, live family and
      availability still apply. Within the remaining seats this preference
      precedes pace and load. It carries no verdict;
    - `fixers` names the designated reviewers whose small first-round
      correction is an authored commit of the head (#2739/#2888). Their family
      is forbidden like any author's family; their exact name is excluded too,
      as a safety net: they would review their own fix. A fixer row with an
      empty family is a **personal** exclusion only (`test_only`, #3518, or a
      rewritten correction, #4457): its family remains eligible.
    - `hypothetical` names the reviewers a preview simulates as pushing the
      correction (#3416 `review_correction.outlook`): they are excluded
      exactly like `fixers` (name and family), but reported apart from the
      registered correctors so a projection never reads as a fact. The
      returned `fixers` keeps the registered ones alone.
    - `excluded_families` (#9939) names the families the lot itself excludes
      from its review (confidentiality). They are forbidden like an author's
      family for the purpose of covering a seat, but they do **not** reduce
      `required`: a policy that can no longer provide the required number of
      independent families returns `waiting`, never an implicit admission.
      The excluded families are reported apart (`excluded_families`) from the
      author families (`forbidden`), so a refusal does not read as an
      attribution defect. A manual or automatic seat of an excluded family
      covers nothing and is left out of `reviewers`.
    - `deltas` (#7745) bascule sur la règle **par delta d'auteur** : chaque
      élément porte les familles d'auteur d'un commit contigu (`review_deltas.
      delta_families`). Une famille n'est alors exclue que du delta qu'elle a
      écrit ; `required + 1` familles peuvent couvrir une tête à deux familles
      d'auteurs. #10671 : `global_families` (auteur reporté dont le contenu
      subsiste #2924) reste exclue de tous les deltas de commit et forme en
      plus son propre delta d'auteur, à la suite des commits ; si elle rend un
      delta de commit impossible à couvrir, la désignation attend avec la
      raison explicite `IMPOSSIBLE_PROVENANCE` ; #10006 : le doute #7324 sur la
      famille du gel est porté par les commits de repli, donc par leur delta.
      #9758 : la famille historique de la référence ne s'attache pas
      au commit courant qui porte sa propre famille (avis cx2). Sans `deltas`
      (provenance illisible), la règle historique s'applique : la famille de
      tout auteur de la tête est exclue.
    - `unproductive` (#10283) names the agents whose recent turns used no
      token **and** whose recorded end proves they produced nothing (a bounded
      guard): the caller already refused their candidacy (`available`), and
      the waiting reason names them so a missing family is not read as an
      absent one. A 0/0 turn whose end is `completed` answered (#10256) and is
      never named. It never changes a designated outcome.

    Returns `{state, required, reviewers, missing, manual, why, forbidden,
    families, fixers}`: `waiting` when independent families are missing or an author
    family is unknown, with the missing count — never an implicit admission.
    A partial designation is still `waiting`, but `reviewers` names the seats
    it could already provide (families available now); the missing ones wait
    for capacity. `manual` the manual seats that count; `families` the eligible
    automatic families, previously designated ones included (outside the
    authors and the manual seats). With the manual seats, that count is the
    independent families available on this head: a reviewer's correction that
    makes the reviewer an author of the head removes one, so it is receivable
    only if the rest still covers the required opinions (canon §2, #2670).
    """
    if type(required) is not int or required not in (0, 1, 2):
        raise DesignationError("required reviews must be 0, 1 or 2, not %r" % (required,))
    unproductive = sorted({str(value or "").strip()
                           for value in unproductive or () if str(value or "").strip()})
    if deltas is not None:
        selected = _by_delta_select(
            required=required, authors=authors, candidates=candidates,
            families=families, already=already, fixers=fixers,
            hypothetical=hypothetical, deltas=deltas,
            global_families=global_families, advances=advances,
            automatic=automatic, verdict_seats=verdict_seats,
            preferred=preferred, excluded_families=excluded_families,
            unproductive=unproductive, provenance_exit=provenance_exit)
        if selected is not None:
            return selected
    registered_fixers = list(fixers or ())
    simulated_fixers = list(hypothetical or ())
    all_fixers = registered_fixers + simulated_fixers
    names, forbidden = families_of(authors)
    excluded = {str(value or "").strip().lower()
                for value in excluded_families or () if str(value or "").strip()}
    fixer_names = names_of(registered_fixers)
    hypothetical_names = names_of(simulated_fixers) - fixer_names
    fixer_provenance = _fixer_provenance_text(all_fixers)

    def excluded_fixers_text() -> str:
        text = "%s registered" % (", ".join(sorted(fixer_names)) or "none")
        text += fixer_provenance
        if hypothetical_names:
            text += ("; hypothetical corrector: %s"
                     % ", ".join(sorted(hypothetical_names)))
        return text

    forbidden = forbidden | families_of(all_fixers)[1]
    seats = manual_seats(already, authors=authors, fixers=all_fixers,
                         families=families, excluded_families=excluded)
    kept = automatic_seats(automatic, authors=authors, fixers=all_fixers,
                           families=families, excluded_families=excluded)
    if kept:
        # #3596: an automatic seat already provided on this freeze is never
        # counted twice, and it is the one kept (the manual column may name the
        # same agent or family): only a genuinely additional manual seat counts.
        kept_names = {row["name"] for row in kept}
        kept_families = {row["family"] for row in kept}
        seats = [row for row in seats
                 if row["name"] not in kept_names
                 and row["family"] not in kept_families]
    # #10206 : un verdict `ok` déjà rendu sur la tête (report compris) couvre
    # son siège comme la porte le compte. Les sièges déjà manuels ou désignés
    # pour ce gel gardent la priorité sur le même nom ou la même famille.
    voted = automatic_seats(verdict_seats, authors=authors, fixers=all_fixers,
                            families=families, excluded_families=excluded)
    if voted:
        covered_names = {row["name"] for row in seats + kept}
        covered_families = {row["family"] for row in seats + kept}
        voted = [row for row in voted
                 if row["name"] not in covered_names
                 and row["family"] not in covered_families]
    # #3968 : `forbidden` ne porte que les familles **d'auteurs** (et de
    # correcteurs). Les familles déjà couvertes par un siège (manuel ou
    # automatique du même gel) sont une autre preuve : les confondre dans le
    # même mot faisait lire « codex interdit comme auteur » alors que codex
    # était le siège manuel de codex1, sur une tête sans commit codex.
    seat_rows = [dict(row) for row in seats + kept + voted]
    seat_families = {row["family"] for row in seat_rows}
    out = {"state": NONE, "required": required, "reviewers": [], "missing": 0,
           "manual": seats, "why": "no review required",
           "forbidden": sorted(forbidden),
           "author_families": sorted(forbidden),
           "excluded_families": sorted(excluded),
           "seat_families": sorted(seat_families),
           "seats": seat_rows, "families": [],
           "fixers": sorted(fixer_names)}
    if required == 0:
        return out
    out["families"] = sorted({row["family"] for row in kept + voted})
    remaining = max(required - len(seats) - len(kept) - len(voted), 0)
    if remaining == 0:
        if kept and voted:
            covered = ("%d seat(s) already designated for this freeze and %d seat(s)"
                       " already covered by a verdict on this head cover the"
                       " required reviews" % (len(kept), len(voted)))
        elif kept:
            covered = ("reviewer(s) already designated for this freeze cover"
                       " the required reviews")
        elif voted:
            covered = ("verdict(s) already on this head cover the required"
                       " reviews")
        else:
            covered = "manual reviewer(s) already cover the required reviews"
        out.update({"state": DESIGNATED, "missing": 0,
                    "reviewers": [dict(row) for row in kept + voted],
                    "why": covered})
        return out
    unknown = unknown_families(authors)
    if unknown:
        # An author with no known real family: independence is not proven, so
        # we wait instead of discarding the only name (canon §2).
        out.update({"state": WAITING, "missing": remaining,
                    "reviewers": [dict(row) for row in kept + voted],
                    "why": "author family unknown: %s" % ", ".join(unknown)})
        return out
    seat_names = {row["name"] for row in seats + kept + voted}
    eligible = [c for c in candidates or ()
                if c.eligible(forbidden_names=(names | seat_names | fixer_names
                                               | hypothetical_names),
                              forbidden_families=forbidden | seat_families | excluded,
                              families=families)]
    # #2668: a family's advance over its plan pace (points), lower is further
    # behind. An unreadable or stale reading (#1561) is neutral: 0, as if at
    # pace, so the load and the name decide. A model-scoped value is selected
    # by the candidate's own model.
    pace = _normalise_advances(advances)
    # #7442 : a previous seat wins over pace/load only while it is still a
    # current, eligible candidate. This preserves no verdict and bypasses no
    # availability, author, corrector, project or family guard.
    preferred_order = {str(name): index for index, name in enumerate(preferred or ())}

    def order(candidate):
        return (preferred_order.get(candidate.name, len(preferred_order)),
                _advance_of(candidate, pace), candidate.load, candidate.host_load, candidate.name)
    # a single candidate per family: the applicable pace first (cx3 B/P1: a
    # Fable bucket must not make a less-loaded Fable agent hide a further
    # behind Opus agent of the same family), then the least loaded, then the
    # name.
    best: dict[str, Candidate] = {}
    for candidate in eligible:
        family = candidate.family.strip().lower()
        current = best.get(family)
        if current is None or order(candidate) < order(current):
            best[family] = candidate
    ordered = [best[family] for family in sorted(best)]
    # pace first, then load, then name; a family absent from `pace` is neutral
    ordered.sort(key=order)
    chosen = ordered[:remaining]
    reviewers = [dict(row) for row in kept]
    reviewers.extend(dict(row) for row in voted)
    reviewers.extend({"name": c.name, "family": c.family} for c in chosen)
    out["reviewers"] = reviewers
    out["families"] = sorted(set(best) | {row["family"] for row in kept + voted})
    if len(chosen) < remaining:
        # #3968 : le refus nomme sa cause en deux ensembles distincts. Les
        # familles d'auteurs interdisent un avis ; les familles des sièges déjà
        # pourvus ne sont pas des familles d'auteurs (elles couvrent un avis
        # requis). Les fondre dans un seul « forbidden » faisait conclure à un
        # défaut d'attribution sur une tête sans commit de la famille en cause.
        missing_why = ("%d independent %s missing: %d eligible famil%s (%s); "
                       "forbidden author families: %s"
                       % (remaining - len(chosen),
                          "review" if remaining - len(chosen) == 1 else "reviews",
                          len(ordered), "y" if len(ordered) == 1 else "ies",
                          ", ".join(sorted(best)) or "none",
                          ", ".join(sorted(forbidden)) or "none"))
        if seat_rows:
            missing_why += ("; already covered by seat(s): %s"
                            % ", ".join("%s (%s)" % (row["name"], row["family"])
                                        for row in sorted(
                                            seat_rows,
                                            key=lambda item: (item["name"],
                                                              item["family"]))))
        if kept:
            missing_why += (" (already designated: %s)"
                            % ", ".join(row["name"] for row in kept))
        if fixer_names or hypothetical_names:
            missing_why += " (corrector(s) excluded: %s)" % excluded_fixers_text()
        if excluded:
            missing_why += (" (families excluded by the lot: %s)"
                            % ", ".join(sorted(excluded)))
        idle = sorted(set(unproductive)
                      - set(names) - set(fixer_names) - set(hypothetical_names))
        if idle:
            missing_why += (" (recent turns measured 0 tokens without an"
                            " effective end, re-probed after 2 h: %s)"
                            % ", ".join(idle))
        out.update({
            "state": WAITING,
            "missing": remaining - len(chosen),
            "reviewers": reviewers,
            "why": missing_why,
        })
        return out
    why = "designated %d reviewer(s)" % len(chosen)
    if kept:
        why += " (kept %d already designated for this freeze)" % len(kept)
    if voted:
        why += (" (%d seat(s) already covered by a verdict on this head)"
                % len(voted))
    if fixer_names or hypothetical_names:
        why += " (corrector(s) excluded: %s)" % excluded_fixers_text()
    if pace:
        reading = ["%s %+.0f pt" % (c.family.strip().lower(), _advance_of(c, pace) * 100)
                   for c in chosen if c.family.strip().lower() in pace]
        if reading:
            why += " (plan pace: %s)" % ", ".join(reading)
    # #3004: the journal (why) keeps the load each chosen reviewer was retained
    # with, so a designation can be audited against the reviewer's real queue.
    if chosen:
        why += " (load: %s)" % ", ".join(
            "%s %d" % (c.name, max(int(c.load or 0), 0)) for c in chosen)
    out.update({"state": DESIGNATED, "why": why})
    return out


# --------------------------------------------------------------------------
# the mails: the exact head, or the missing capacity
# --------------------------------------------------------------------------

def _correction_room(required: int, eligible_families: Optional[int],
                     correction: Optional[Mapping]) -> Optional[int]:
    """The independent families a correction by the recipient would leave.

    The exact preview (`review_correction.outlook`, #3416) wins when it is
    conclusive (`ok` or `short`); otherwise the family count of the head minus
    the recipient's own family. None: nothing is known, the mail states the
    rule alone (doubt never says "push").
    """
    room = dict(correction or {})
    if room.get("state") in ("ok", "short") and int(room.get("required") or 0) > 0:
        return max(int(room.get("remaining") or 0), 0)
    if eligible_families is not None:
        return max(int(eligible_families) - 1, 0)
    return None


def _do_not_push_line(remaining: int, required: int, lot, sha: str = "") -> str:
    """The first instruction when a reviewer correction would be too tight (#4325)."""
    return (
        "- **do not push this correction: return the fix to the author, verdict "
        "blocked** (`ameesh work milestone %s verdict blocked --sha %s`, with the "
        "defect). A correction of yours would make you an author of the new head "
        "and leave %d independent famil%s for %d required opinion(s): the merge "
        "gate could not be satisfied. The author fixes it and freezes a new head "
        "(canon §2, #2670/#2888);"
        % (lot, sha or "<frozen sha>", remaining,
           "y" if remaining == 1 else "ies", required))


def sql_migration(paths: Iterable) -> bool:
    """#5690: the frozen diff carries SQL, so probably a migration.

    A head that adds a column the new code reads meets the N-1 case: writers
    still on the previous version do not write it during a wave deployment
    (`canon_state.sync_completed_at`, #5653/#5688). The reviewer of such a head
    is asked the question; the lot proves the answer with a `PgTestCase`
    replay (`CONTRIBUTING.md`, « Compatibilité N-1 »).
    """
    return any(str(path or "").strip().lower().endswith(".sql") for path in paths or ())


#: #5690: the N-1 question added to the reviewer mail when the frozen diff
#: carries SQL.
N1_QUESTION = (
    "- N-1 compatibility: if the frozen diff adds a column the new code reads, "
    "does the code hold while writers still on the previous version ignore it? "
    "Replay their write (or its SQL stub) against the new schema and reader "
    "(`PgTestCase.previous_write`, CONTRIBUTING.md);")

#: #8043: the permanent reading rule, in every reviewer mail whatever the
#: class or the SQL: the frozen head is read from an immutable snapshot —
#: never from a shared working tree or a branch name that can move.
SNAPSHOT_INSTRUCTION = (
    "- read the diff and the files of the frozen head from an immutable "
    "snapshot (`git diff <base>...<sha>`, `git show <sha>:<path>`, or a "
    "detached worktree at `<sha>`), never from a shared working tree or a "
    "branch name that can move; the verdict cites the SHA read;")


def reviewer_message(lot: dict, *, freeze: Mapping, required: int, rank: int,
                     reviewer: Mapping, authors: Iterable = (), base: str = "",
                     risk: str = "", policy_ref: str = "",
                     eligible_families: Optional[int] = None,
                     correction: Optional[Mapping] = None,
                     sql_migration: bool = False,
                     previous_review: Optional[Mapping] = None,
                     continued: bool = False) -> str:
    """The mail that hands the reviewer the exact head and its place.

    The SHA is written in full, with its `frozen` milestone: the verdict will
    have to cite it as-is (`ameesh work milestone <lot> verdict ok --sha <sha>`).
    Any correction makes the reviewer an author of the new head, whatever its
    size (canon §2, #2888): their own opinion no longer counts and their family
    is no longer eligible for the opinions on that head. `eligible_families` is
    the number of independent families available on this head (automatic and
    manual seats): if the correction would leave fewer than `required`
    families, the mail tells the reviewer not to push it and to return it to
    the author instead (canon §2, #2670). Without the count, the mail states
    the rule alone. The `~50 lines` threshold only says whether a correction is
    a first-round fix or goes back to the author; it never keeps a family
    eligible.

    `correction` is the room computed for this very reviewer as a corrector
    (`review_correction.outlook`, the `--if-corrector` preview, #3416): when it
    reads `ok` or `short` it overrides the family count. A correction that
    would leave too few families opens the instructions with "do not push"
    (#4325): the mail no longer starts with "fix it yourself".

    `sql_migration` (#5690) adds the N-1 question: the frozen diff carries a
    migration, so a column added for the new code may be left unwritten by
    writers still on the previous version during a wave deployment.

    Every mail, in the correction room or the normal path, also carries the
    permanent reading rule (`SNAPSHOT_INSTRUCTION`, #8043): the frozen head is
    read from an immutable snapshot, never from a shared working tree or a
    branch name that can move; the verdict cites the SHA read.
    """
    sha = str((freeze or {}).get("sha") or "")
    fid = (freeze or {}).get("id")
    row = dict(lot or {})
    who = ", ".join(str((a or {}).get("name") or "") for a in authors or () if a) or "unknown"
    lines = [
        ("Review continued at re-freeze (canon §2, #8118): reviewers unchanged;"
         " review %d/%d of lot #%s." % (rank, required, row.get("id"))
         if continued else
         "Automatic designation at freeze (canon §2, #1617): review %d/%d of lot #%s."
         % (rank, required, row.get("id"))),
        "",
        "Lot: #%s \"%s\"" % (row.get("id"), " ".join(str(row.get("title") or "").split())),
        "- Freeze: frozen milestone #%s, exact head %s." % (fid, sha),
        "- Author(s) of the frozen content: %s." % who,
    ]
    if base:
        lines.append("- Diff to review: `git diff %s..%s` (%s)."
                     % (base[:12], sha[:12], risk or "unknown class"))
    else:
        lines.append("- To review: head %s (%s)." % (sha[:12], risk or "unknown class"))
    context = previous_review or {}
    prior = context.get("freeze") or {}
    prior_sha = str(prior.get("sha") or "")
    reviewer_name = str((reviewer or {}).get("name") or "")
    returning = reviewer_name in names_of(context.get("reviewers") or ())
    reviewed = reviewer_name in set(context.get("reviewed") or ())
    if prior_sha and not _same_freeze(prior_sha, sha):
        lines += [
            "- Previous freeze: #%s, head %s." % (prior.get("id"), prior_sha),
            "- Changes since that freeze: `git diff %s..%s`." % (prior_sha[:12], sha[:12]),
            ("- Your seat is kept; review this delta and its effects on the previously "
             "reviewed content. A new verdict on the exact head is still due."
             if returning and reviewed else
             "- Your seat is kept, but no prior verdict of yours is recorded: review "
             "the full diff above; the delta is context."
             if returning else
             "- You are new to this seat: review the full diff above; the delta is context."),
        ]
        for finding in context.get("blocked") or ():
            lines.append("- Previous B #%s by %s, to verify against the delta: %s" % (
                finding.get("id"), finding.get("actor"),
                " ".join(str(finding.get("note") or "(no detail recorded)").split())[:1200]))
    if context.get("note"):
        lines += ["", "Author freeze note (included here; no separate review request is needed):",
                  str(context["note"]).strip()]
    if policy_ref:
        lines.append("- Review policy: %s (two opinions for SQL, security or prod)."
                     % policy_ref)
    lines += [
        "- Your family: %s — rendered opinions come from distinct families, "
        "outside those of the authors." % ((reviewer or {}).get("family") or "?"),
        "",
        "To do:",
    ]
    remaining = _correction_room(required, eligible_families, correction)
    read = ["- read the diff **of this exact head** and check the edge cases;",
            SNAPSHOT_INSTRUCTION,
            "- Read the lot's current freeze before reviewing: a re-freeze keeps your "
            "pending seat without another mail; use its current head and delta.",
            "- do not announce an ok verdict by mail: record it through the milestone; "
            "send mail only for a blocked verdict, with its reason;"]
    if sql_migration:
        read.append(N1_QUESTION)
    if remaining is not None and remaining < required:
        lines += [
            _do_not_push_line(remaining, required, row.get("id"), sha),
            *read,
            "- render the verdict: `ameesh work milestone %s verdict ok|blocked "
            "--sha %s`;" % (row.get("id"), sha),
            "- a non-blocking defect goes to the backlog, it does not block the merge;",
            "- do not rerun the suites: targeted tests are the author's job, CI "
            "runs on the frozen head once the required opinions are acquired.",
            "",
            "This mail comes from the freeze: if the branch moves, a new freeze "
            "cancels this designation and a new head will be handed to you.",
        ]
        return "\n".join(lines)
    lines += [
        *read,
        "- render the verdict: `ameesh work milestone %s verdict ok|blocked --sha %s`;"
        % (row.get("id"), sha),
        "- fix a blocking defect yourself and push to the lot branch "
        "(canon §2): **any correction makes you an author of the new head**, "
        "whatever its size — your own opinion no longer counts and your family "
        "is no longer eligible for the opinions on that head; the second family "
        "reviews the lot **with** your fix, in the same round;",
        "- a fix longer than ~50 lines, or a design change, is not a first-round "
        "correction: it goes back to the author;",
        "- your commits carry their exact origin (`ameesh provenance show --commit "
        "<sha>`): the next designation reads it to establish who authored the "
        "head;",
    ]
    if remaining is not None:
        lines.append(
            "- this correction is receivable: it leaves %d independent "
            "famil%s for %d required opinion(s) (canon §2, #2670/#2888);"
            % (remaining, "y" if remaining == 1 else "ies", required))
    else:
        lines.append(
            "- any correction makes you an author of the new head: do not push "
            "one that would leave fewer independent families than required "
            "opinions (canon §2, #2670/#2888) — return it to the author, who "
            "fixes it and freezes a new head;")
    lines += [
        "- a non-blocking defect goes to the backlog, it does not block the merge;",
        "- do not rerun the suites: targeted tests are the author's job, CI "
        "runs on the frozen head once the required opinions are acquired.",
        "",
        "This mail comes from the freeze: if the branch moves, a new freeze cancels "
        "this designation and a new head will be handed to you.",
    ]
    return "\n".join(lines)


def manual_reviewer_message(lot: Mapping, *, freeze: Optional[Mapping] = None,
                            actor: str = "",
                            correction: Optional[Mapping] = None) -> str:
    """The request mail of a manual designation (#705, #2478).

    Unlike the automatic mail, this designation can happen as soon as the lot
    enters `qa`: the head may not be frozen yet. The mail names the latest
    frozen head when one exists and says what to watch otherwise. It is sent as
    a `request` linked to the lot, so the reviewer's runner opens a turn (#2478).

    `correction` is the `--if-corrector` preview of the recipient on the frozen
    head (`review_correction.check`, #3416): when it reads `short`, the
    instructions open with "do not push" instead of "fix it yourself" (#4325).
    Any other reading keeps the text that states the rule.
    """
    row = dict(lot or {})
    freeze = dict(freeze or {})
    sha = str(freeze.get("sha") or "")
    fid = freeze.get("id")
    lines = [
        "Review request (#2076): you are the designated reviewer of lot #%s."
        % row.get("id"),
        "",
        "Lot: #%s \"%s\"" % (row.get("id"), " ".join(str(row.get("title") or "").split())),
    ]
    if row.get("app"):
        lines.append("- Project: %s." % row["app"])
    if sha:
        lines += [
            "- Latest frozen head: %s (frozen milestone #%s)."
            % (sha, fid if fid is not None else "?"),
            "- Review exactly this head and render your verdict:",
            "  ameesh work milestone %s verdict ok|blocked --sha %s" % (row.get("id"), sha),
        ]
    else:
        lines += [
            "- No frozen head is recorded yet: the author declares it with",
            "  ameesh work milestone %s frozen --sha <commit>." % row.get("id"),
            "- Review exactly the frozen head and render your verdict:",
            "  ameesh work milestone %s verdict ok|blocked --sha <frozen sha>"
            % row.get("id"),
        ]
    lines.append("- This request is linked to lot #%s: your runner opens a turn on it."
                 % row.get("id"))
    if actor:
        lines.append("- Designated by: %s." % actor)
    room = dict(correction or {})
    if room.get("state") == "short" and int(room.get("required") or 0) > 0:
        lines += [
            "",
            "To do:",
            _do_not_push_line(max(int(room.get("remaining") or 0), 0),
                              int(room["required"]), row.get("id"), sha),
            "- read the diff of the frozen head and check the edge cases;",
        ]
    else:
        lines += [
            "",
            "To do:",
            "- read the diff of the frozen head and check the edge cases;",
            "- a blocking defect: fix it yourself and push to the lot branch "
            "(canon §2). Any correction makes you an author of the new head: your "
            "own opinion no longer counts and your family is no longer eligible; "
            "a fix longer than ~50 lines, a design change, or a correction that "
            "would leave fewer independent families than required opinions goes "
            "back to the author (canon §2, #2670/#2888);",
        ]
    lines += [
        "- a non-blocking defect goes to the backlog, it does not block the merge;",
        "- do not rerun the suites: targeted tests are the author's job, CI runs "
        "on the frozen head once the required opinions are acquired.",
    ]
    # #2495 : nothing cancels a manual request; a new freeze does not hand a
    # new head to this reviewer either. Say what to review if the branch moves.
    lines += ["", "A new freeze does not cancel this request: if the branch moves, "
              "review the latest frozen head (`ameesh work show %s`) and render your "
              "verdict on it." % row.get("id")]
    return "\n".join(lines)


def _request_sha(row: Mapping) -> Optional[str]:
    """Review request head, empty before freeze, None for another mail."""
    payload = row.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if not isinstance(payload, Mapping):
        return None
    auto = payload.get("review_designation")
    if isinstance(auto, Mapping):
        return str(auto.get("sha") or "").strip().lower()
    manual = payload.get("review_request")
    if isinstance(manual, Mapping):
        freeze = manual.get("freeze")
        if isinstance(freeze, Mapping):
            return str(freeze.get("sha") or "").strip().lower()
        return ""
    return None


def covering_request(rows: Iterable[Mapping], *, lot, reviewer: str,
                     sha: str = "") -> Optional[dict]:
    """The earlier request that already covers (lot, reviewer, head), if any (#2495).

    One request per reviewer and head: a re-designation, or a manual
    designation followed by the automatic one at the freeze, sends no second
    mail. `rows` are the requests already addressed to the reviewer for this
    lot (`mail.review_requests`, #2504): the lot is filtered in storage, so no
    `history` window can hide an old request. A request covers
    the new one when it names the same frozen head, or when it names no head
    (manual designation before the freeze) and is either still unread — the
    reviewer will read it and review the frozen head — or the new one names no
    head either. A delivered request without a head does not cover a freeze:
    the reviewer already took that turn, the freeze must wake them again.
    """
    name = str(reviewer or "").strip()
    target = str(sha or "").strip().lower()
    for row in rows or ():
        if str(row.get("kind") or "") != REQUEST_KIND:
            continue
        if str(row.get("work_item_id") or "").strip() != str(lot).strip():
            continue
        if str(row.get("recipient") or "").strip() != name:
            continue
        prior = _request_sha(row)
        if prior is None:
            continue
        if prior and target and _same_freeze(prior, target):
            return dict(row)
        if not prior and (not target or not row.get("delivered_ts")):
            return dict(row)
    return None


def capacity_message(lot: dict, *, freeze: Mapping, required: int, missing: int,
                     why: str, families: str = "", designated: Iterable = ()) -> str:
    """The waiting notification: independent review capacity is missing.

    It states what is missing — review capacity or author evidence — and asks
    for no admission: the lot remains waiting for the required number of
    opinions. `designated` names the seats already provided on this freeze
    (#3596): the notice then says the designation is incomplete, not
    impossible, and the missing seats alone wait for capacity.
    """
    row = dict(lot or {})
    kept = [dict(entry or {}) for entry in designated or ()]
    first = ("Designation at freeze incomplete (canon §2, #1617) — review pending."
             if kept else
             "Designation at freeze impossible (canon §2, #1617) — review pending.")
    lines = [
        first,
        "",
        "Lot: #%s \"%s\"" % (row.get("id"), " ".join(str(row.get("title") or "").split())),
        "- Freeze: frozen milestone #%s, head %s." % ((freeze or {}).get("id"),
                                                str((freeze or {}).get("sha") or "")[:12]),
        "- Required opinions: %d; missing: %d." % (required, missing),
        "- Reason: %s" % why,
    ]
    if kept:
        lines.append("- Already designated: %s." % ", ".join(
            "%s (%s)" % (entry.get("name"), entry.get("family") or "?")
            for entry in kept))
    if families:
        lines.append("- Available families: %s." % families)
    lines += [
        "",
        "No implicit admission: the lot remains pending its opinions. Restore the "
        "missing capacity or evidence (another model family in the registry, an "
        "available reviewer, the exact provenance of the commits) then rerun the "
        "designation.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# the hookup: a single transactional write on the Port side
# --------------------------------------------------------------------------


class Port(Protocol):
    """The real hookup: database, registry and mail. The engine does no I/O.

    `commit` is **the** transaction: it locks the lot, rechecks that `freeze` is
    still the latest freeze — otherwise it raises `StaleFreeze` without writing
    anything (no return to an old head) —, rechecks the idempotent mark of the
    freeze (a concurrent call returns the winner's designation, without a
    second mail) and deposits the mails in the same transaction.

    A **designation is final** for its freeze: replayed, it returns the same
    thing without a second mail. A **waiting state** is a retryable marker: one
    notification per freeze, and if capacity comes back (or author evidence),
    the designation replaces the marker for the same freeze — the mails to the
    reviewers only leave then, once.
    """

    def latest_freeze(self, lot: int) -> Optional[dict]:
        """The lot's latest `frozen` milestone: `{id, sha}`, or None."""

    def recorded(self, lot: int, freeze_id: int) -> Optional[dict]:
        """The designation already recorded for **this** freeze, or None."""

    def commit(self, lot: int, *, freeze: Mapping, required: int, state: str,
               reviewers: Sequence[Mapping], missing: int, why: str,
               authors: Sequence[Mapping], policy_ref: str = "",
               notify: str = "", messages: Sequence[Mapping] = (),
               unknown_authors: Sequence[str] = (),
               manual: Sequence[Mapping] = ()) -> dict:
        """Writes the freeze's designation in one transaction and returns its shape.

        `manual` (#10283) are the manual seats that cover a required opinion on
        this freeze: recorded apart from `reviewers`, so the next freeze reads
        them as kept and never mistakes them for automatic seats."""


def bi_family_notice(authors: Iterable = (), own_families: Optional[Mapping] = None,
                     *, required: int, families, excluded_families: Iterable = ()) -> str:
    """#11731 point 3 : l'avertissement, dès le gel, d'un auteur bi-famille.

    Un agent dont la famille propre (harnais déclaré, `own_families` indexé
    par nom en minuscules) n'est pas celle sous laquelle il a écrit (emprunt
    de forfait #11298) peut reprendre le lot sous sa famille propre : la porte
    (#2924, #11677) porte alors les deux familles sur chacun de ses deltas. Si
    les familles du canon, moins ces deux-là et les exclusions du lot, ne
    laissent plus `required` familles, le regel sera refusé (#11711, #11666).
    La désignation le dit au premier gel au lieu de le découvrir au regel.
    Un auteur déjà prouvé sous plusieurs familles est lu de même. Rend "" si
    rien n'est à craindre ; ne change ni les sièges ni le compte requis."""
    if required < 2:
        return ""
    declared = {str(value).strip().lower() for value in families or ()
                if str(value).strip()}
    excluded = {str(value).strip().lower() for value in excluded_families or ()
                if str(value).strip()}
    own = {str(name).strip().lower(): str(family or "").strip().lower()
           for name, family in (own_families or {}).items()}
    lines = []
    for author in authors or ():
        if not isinstance(author, Mapping):
            continue
        name = str(author.get("name") or "").strip()
        proven = proven_families(author)
        if not name or not proven:
            continue
        both = set(proven)
        family = own.get(name.lower(), "")
        if family in declared:
            both.add(family)
        if len(both) < 2:
            continue
        eligible = sorted(declared - both - excluded)
        if len(eligible) >= required:
            continue
        lines.append("%s (wrote under %s, own family %s)"
                     % (name, ", ".join(sorted(proven)), family or "?"))
    if not lines:
        return ""
    return ("author bi-family on a lot requiring %d families: %s; once a delta"
            " carries both families, %s eligible — a later freeze would be"
            " refused: keep the lot under one harness (#11731)"
            % (required, "; ".join(lines),
               "only %s remains" % ", ".join(eligible) if eligible
               else "no family remains"))


def doubts_note(doubts: Iterable = (), fixers: Iterable = ()) -> str:
    """#4679/#6934/#7252 : les doutes du gel, dits sans exclure personne.

    Un reçu de correctif introuvable **sans rattachement de lot** ne prouve
    rien sur cette tête ; un commit local jamais poussé est une sonde ; une
    citation (#7252) que la forge ne résout pas reste non concluante. Tous
    sont dits dans la raison du gel, jamais dans `fixers` ni dans la porte.
    Un acteur déjà correcteur de la tête n'est pas répété.
    """
    excluded = {str((row or {}).get("name") or "").strip().casefold()
                for row in fixers or () if isinstance(row, Mapping)}
    reported: dict[str, list] = {"": [], "never-pushed": []}
    cited: dict[str, list[tuple[str, str]]] = {}
    for row in doubts or ():
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or "").strip()
        sha = str(row.get("sha") or "").strip()
        reason = str(row.get("reason") or "").strip()
        if reason in ("forge-unreadable", "not-prefetched") and sha:
            # #7252 B/P2 auditeur : la citation d'un commit absent du clone
            # n'est ni exécutée ni tue si la forge ne le sert pas. Sans
            # acteur, elle ne peut pas exclure : elle est dite au gel. Une
            # citation non préparée (#3836, lecture sans réseau) est dite à
            # part : le remède est le prefetch hors transaction, pas un
            # accès réseau sous les verrous.
            cited.setdefault(reason, []).append(
                (sha, str(row.get("cited") or "").strip()))
            continue
        if name and sha and name.casefold() not in excluded:
            reported.setdefault(reason, []).append((name, sha))
    notes: list[str] = []
    #: #6934 : un commit local jamais poussé (refusé par la forge, aucune
    #: poussée de l'acteur sur la branche du lot) est une sonde, dite à part.
    for reason, label in (("", "without a lot attachment"),
                          ("never-pushed", "never pushed (local probe)")):
        unique = sorted(set(reported.get(reason) or ()))
        if not unique:
            continue
        notes.append(
            "%d unresolved correction receipt(s) %s ignored, no exclusion:"
            " %s%s"
            % (len(unique), label,
               ", ".join("%s %s" % (name, sha[:12]) for name, sha in unique[:4]),
               ", …" if len(unique) > 4 else ""))
    for reason, label in (("forge-unreadable", "unreadable at the forge"),
                          ("not-prefetched", "not prepared before the freeze")):
        unique = sorted(set(cited.get(reason) or ()))
        if not unique:
            continue
        notes.append(
            "%d cited commit(s) %s, no exclusion: %s%s"
            % (len(unique), label,
               ", ".join("%s cited by %s" % (sha[:12], who[:12] or "?")
                         for sha, who in unique[:4]),
               ", …" if len(unique) > 4 else ""))
    return "; ".join(notes)


def apply(lot_item: Mapping, *, policy, paths: Iterable[str], port: Port,
          freeze_sha: str, authors: Iterable = (), candidates: Iterable = (), risk: str = "light",
          base: str = "", policy_ref: str = "", notify: str = "",
          unknown_authors: Iterable = (), families,
          already: Iterable = (), fixers: Iterable = (), required: Optional[int] = None,
          advances: Optional[Mapping] = None, held: Iterable = (),
          answered: Iterable = (), verdict_seats: Iterable = (), doubts: Iterable = (),
          deltas=None, global_families=(), production_floor=False,
          excluded_families: Iterable = (),
          unproductive: Iterable = (), provenance_exit: bool = False,
          own_families: Optional[Mapping] = None) -> dict:
    """Designates the reviewers of the lot's latest freeze, or says why it waits.

    `policy` carries the already parsed rules (`Rule` or `{rules: [...]}`
    declaration); `risk` is the class read by the policy reader (`light` or
    `sensitive`) and serves as a guard: a non-light class with no required
    opinion is a refusal, never a silent zero. `port` does the write (see
    `Port`). Returns the designation: `{state, required, reviewers, missing,
    why, freeze}` with `replayed` when it already existed.

    `required` is the count already read by the policy reader
    (`mechanics.reviews_for`) and includes the light floor (#2642) and the
    critical floor of the merge gate (#2627): it is authoritative and overrides
    the count read from the rules. Without it, the count comes from the rules
    alone (pure callers). It must be 0, 1 or 2; without a changed path nothing
    is due, whatever the caller's floor.

    `unknown_authors` names the commits of the freeze whose exact provenance
    (#1465) is unknown: without it, a reviewer's independence cannot be
    established, so the designation waits instead of guessing — an explicit
    state, never a fallback.

    `already` carries the manual reviewers already designated (#2627): the ones
    that prove an independent family cover a seat, and only the missing seats
    are selected. None is ever removed, and two manual reviewers of the same
    family count one seat.

    `fixers` names the designated reviewers whose small first-round correction
    is an authored commit of the head (#2739/#2888): their family is forbidden
    like any author's family, and the exact agent is never designated again.
    A fixer row with an empty family is a **personal** exclusion only
    (`test_only`, #3518, or a rewritten correction, #4457): its family remains
    eligible and another agent of it may be designated.
    `doubts` (#4679 B/P2) names unresolved correction receipts **without any
    lot attachment**: they prove nothing about this head, so they exclude
    nobody; the designation's `why` says them, so the freeze still reports
    what could not be resolved. #6934: a row with `reason: never-pushed` is a
    receipt of this lot whose commit the forge refuses and whose actor pushed
    nothing onto the lot's branch after the freeze (a local probe): said
    apart, excluding nobody either.

    `advances` maps a family to its advance over the plan pace, in points
    (`review_pace`, #2668), or to a `{scope: advance}` mapping whose scoped
    buckets are selected by the candidate's model: the selection prefers the
    family furthest behind, the load only breaking a tie. A family without a
    current reading is neutral, and the pace never makes an eligible family
    ineligible: two required opinions still take two distinct families.

    `held` carries the manual seats that already cover a required opinion but
    must be **asked again** for this exact head (#4582): a seat kept from an
    earlier freeze whose verdict was not carried sleeps until the 2 h SLO when
    nothing wakes it. Only the rows that the selection counts as manual seats
    are mailed; the caller has already excluded the seats whose verdict is on
    the frozen head or reported onto it, and the port still skips a request
    that already names this head (#2495). The designation names them in its
    mark's `sent`, so the exact-head request is auditable.

    `answered` names the reviewers who already rendered a verdict on the
    frozen head (#5481, B/P1 cx2). Their seat is covered by that verdict: the
    designation may name them, but no new request is sent. A missing seat is
    still provided and asked (the second family of a two-opinion freeze), so
    an isolated verdict never passes for a complete designation.

    `verdict_seats` (#10206) names the reviewers whose last verdict on the
    frozen head is `ok`, a verdict carried onto it included (`verdict_carry`
    copies the milestone). Their family covers one seat exactly like an
    automatic seat of this freeze: the gate counts the verdict, so the
    designation counts its seat, even when the reviewer's family has no live
    candidate at the freeze. A family that authored every delta, an author, a
    corrector or an excluded family still covers nothing. A `blocked` last
    verdict is not a seat. They are never mailed again, whether or not
    `answered` also names them.

    `excluded_families` (#9939) are the families the lot excludes from its
    review. They are never designated and a manual seat of one covers no
    opinion; `required` is unchanged, so an exclusion that leaves too few
    families produces an explicit waiting designation.

    `unproductive` (#10283) names the agents whose recent turns used no token
    **and** whose recorded end proves they produced nothing: the caller
    already refused their candidacy, and the waiting reason names them. A 0/0
    turn whose end is `completed` answered (#10256) and is never named.

    `own_families` (#11731 point 3) maps an author's name (lower case) to the
    family of its declared harness: a designated freeze whose author wrote
    under another family says in its `why` that a later freeze may lose its
    independent families (`bi_family_notice`). The seats are unchanged. The
    manual seats counted for this freeze are recorded
    apart (`commit(manual=...)`), so they are never read as automatic seats;
    the next freeze keeps them in the column and the pilot's gesture stands.

    The freeze is re-read **once**, and the provided inputs (paths, authors,
    class) are those of this freeze: if the `Port` refuses a freeze that has
    become stale (`StaleFreeze`, nothing was written), `apply` raises
    `FreezeMoved` — designating the new head with the old paths or authors
    would be an implicit admission. The caller recollects the inputs of the new
    freeze, then replays.

    `freeze_sha` names the freeze from which the caller drew these inputs: if it
    is no longer the latest freeze at read time, `apply` also raises
    `FreezeMoved` without writing anything — a freeze that arrived between
    collection and the call never receives the old inputs.
    """
    item = dict(lot_item or {})
    lot = int(item.get("id") or 0)
    if not lot:
        raise DesignationError("lot without id")
    verdict_seats = tuple(verdict_seats or ())
    rules = policy if isinstance(policy, (tuple, list)) else rules_of(policy)
    rules = tuple(rules)
    authors = tuple(authors or ())
    for author in authors:
        if not isinstance(author, Mapping) or not str(author.get("name") or "").strip():
            raise DesignationError("an author is {name, family}, not %r" % (author,))
    unknown = [str(value) for value in (unknown_authors or ()) if str(value).strip()]
    freeze = port.latest_freeze(lot)
    if not freeze or not str(freeze.get("sha") or "").strip():
        raise DesignationError("lot #%d is not frozen: no frozen milestone" % lot)
    sha = str(freeze["sha"]).strip().lower()
    if not _SHA.fullmatch(sha):
        raise DesignationError(
            "the freeze of lot #%d names %r, not a commit id" % (lot, freeze["sha"]))
    freeze = {"id": int(freeze["id"]), "sha": sha}
    expected = str(freeze_sha or "").strip().lower()
    if not _SHA.fullmatch(expected):
        raise DesignationError(
            "the inputs of lot #%d name freeze %r, not a commit id" % (lot, freeze_sha))
    if not _same_freeze(expected, sha):
        raise FreezeMoved(
            "the inputs of lot #%d were collected for freeze %s, the last freeze is %s:"
            " nothing written; recollect the paths, authors and class of the new"
            " freeze, then retry" % (lot, expected[:12], sha[:12]))
    paths = tuple(paths or ())
    # #5690 : un diff gelé qui porte du SQL peut ajouter une colonne lue par le
    # nouveau code ; le courrier de relecture pose alors la question N-1.
    migration = sql_migration(paths)
    # A production authorization can require review even with no changed path.
    if not paths and not production_floor:
        required = 0
    elif required is None:
        required = required_count(rules, paths)
    if type(required) is not int or required not in (0, 1, 2):
        raise DesignationError("required reviews must be 0, 1 or 2, not %r" % (required,))
    if risk != "light" and required == 0:
        raise DesignationError(
            "review count unknown for a non-light lot (#%d, class %s)" % (lot, risk))
    if required == 0:
        return {"state": NONE, "required": 0, "reviewers": [], "missing": 0,
                "why": ("light lot: no pre-merge reviewer is due (the other-family"
                        " review happens after merge)"), "freeze": freeze}
    existing = port.recorded(lot, freeze["id"])
    if existing and existing.get("state") == DESIGNATED:
        out = dict(existing)
        out["replayed"] = True
        return out
    # #7442 : seat continuity is independent of verdict carry (#2487).
    # Older injected ports have no history reader and keep their old behavior.
    history_reader = getattr(port, "previous_review", None)
    context = history_reader(lot, freeze["id"]) if callable(history_reader) else {}
    context = context or {}
    preferred = [str(row.get("name") or "")
                 for row in context.get("reviewers") or ()]
    # #3596: a retry of the same freeze keeps the automatic seats it already
    # named. They count as seats (never re-mailed), so only the missing ones
    # are selected — and a waiting state that gains no seat stays replayable.
    previous = []
    if existing and existing.get("state") == WAITING:
        previous = [{"name": str(row.get("name") or "").strip(),
                     "family": str(row.get("family") or "").strip()}
                    for row in existing.get("reviewers") or ()
                    if isinstance(row, Mapping) and str(row.get("name") or "").strip()]
    previous_names = {row["name"] for row in previous}
    if unknown:
        # A missing author proof forbids proving independence: explicit
        # waiting, notification, no **new** reviewer designated.
        why = ("author provenance unknown for %d commit(s) of the frozen range: %s"
               % (len(unknown), ", ".join(unknown[:5])))
        selection = {"state": WAITING, "required": required,
                     "reviewers": [dict(row) for row in previous],
                     "missing": max(required - len(previous), 0),
                     "manual": [], "why": why}
    else:
        selection = select(required=required, authors=authors, candidates=candidates,
                           families=families, already=already, fixers=fixers,
                           advances=advances, automatic=previous,
                           verdict_seats=verdict_seats, preferred=preferred,
                           deltas=deltas, global_families=global_families,
                           excluded_families=excluded_families,
                           unproductive=unproductive,
                           provenance_exit=provenance_exit)
    # #4679 B/P2 : un reçu de correctif introuvable **sans rattachement de lot**
    # ne prouve rien sur cette tête. Il n'entre ni dans `fixers` ni dans la
    # porte ; le gel le dit, pour que l'objet absent ne disparaisse pas en
    # silence. Un acteur déjà correcteur de la tête n'est pas répété.
    note = doubts_note(doubts, fixers)
    if note:
        selection = dict(selection)
        selection["why"] = ("%s; %s" % (selection["why"], note)
                            if selection.get("why") else note)
    # #11731 point 3 : l'auteur bi-famille se dit dès le premier gel, pas au
    # regel qui ne trouverait plus deux familles éligibles.
    notice = ("" if selection["state"] != DESIGNATED else bi_family_notice(
        authors, own_families, required=required, families=families,
        excluded_families=excluded_families))
    if notice:
        selection = dict(selection)
        selection["why"] = ("%s; %s" % (selection["why"], notice)
                            if selection.get("why") else notice)
    if (existing is not None and existing.get("state") == WAITING
            and selection["state"] == WAITING
            and {str(row.get("name") or "") for row in selection["reviewers"]}
            <= previous_names):
        # The same waiting state of this freeze is already recorded and
        # notified: no second notice, no rewrite. If capacity came back, the
        # selection is a superset and is written below.
        out = dict(existing)
        out["replayed"] = True
        return out
    state = selection["state"]
    answered_names = {str(name or "").strip().lower()
                      for name in answered or () if str(name or "").strip()}
    # #10206 : un siège couvert par un verdict `ok` de la tête ne reçoit jamais
    # une nouvelle demande, même si l'appelant n'a pas doublé la liste dans
    # `answered` (les deux entrées viennent de la même lecture à l'activation).
    answered_names |= {str(row.get("name") or "").strip().lower()
                       for row in verdict_seats
                       if isinstance(row, Mapping)
                       and str(row.get("name") or "").strip()}
    manual = [dict(row) for row in selection.get("manual") or ()]
    by_name = {str(row.get("name") or "").strip(): row for row in manual}
    held_seats: list = []
    for row in held or ():
        name = str((row or {}).get("name") if isinstance(row, Mapping)
                   else row or "").strip()
        seat = by_name.get(name)
        if seat is not None and seat not in held_seats:
            held_seats.append(dict(seat))
    if state == DESIGNATED and not selection["reviewers"] and not held_seats:
        # The manual reviewers already cover every required seat (#2627): no
        # automatic reviewer, no mail, no designation mark to write. A held
        # seat whose verdict was not carried still needs its exact-head
        # request, even when no automatic reviewer is missing (#4582).
        return {"state": "manual", "required": required, "reviewers": [],
                "missing": 0, "manual": manual,
                "why": selection["why"], "freeze": freeze}
    messages = []
    if state == WAITING and not existing:
        # One capacity notice per freeze; a retry adds only the seats it can
        # now provide (their request mails), without a second notice.
        messages.append({
            "to": notify,
            "family": "",
            "kind": "notify",
            "body": capacity_message(item, freeze=freeze, required=required,
                                     missing=selection["missing"], why=selection["why"],
                                     designated=list(selection["reviewers"]) + manual),
            "capacity": True,
        })
    first_rank = len(manual) + 1
    # The independent families available on this head: the manual seats and
    # the automatic families, the already designated ones included. Any
    # reviewer correction authors the head and removes its own family from the
    # opinions (canon §2, #2670/#2888).
    eligible_families = len(manual) + len(selection.get("families") or ())
    from . import review_correction

    # #4582: a held manual seat covers its opinion, but its earlier request
    # named another head. The exact-head request is what wakes it; without it
    # the review sleeps until the SLO. Rank follows the seat in the column.
    positions = {str(row.get("name") or "").strip(): index + 1
                 for index, row in enumerate(manual)}
    for seat in held_seats:
        correction = (None if unknown else review_correction.outlook(
            required=required, reviewer=seat, authors=authors,
            candidates=candidates, families=families, seats=already,
            earlier=fixers, excluded_families=excluded_families))
        messages.append({
            "to": seat["name"],
            "family": seat.get("family") or "",
            "kind": REQUEST_KIND,
            "manual": True,
            "body": reviewer_message(item, freeze=freeze, required=required,
                                     rank=positions.get(seat["name"], 1),
                                     reviewer=seat,
                                     authors=authors, base=base, risk=risk,
                                     policy_ref=policy_ref,
                                     eligible_families=eligible_families,
                                     correction=correction,
                                     sql_migration=migration, previous_review=context),
        })
    for index, reviewer in enumerate(selection.get("reviewers") or ()):
        if str(reviewer.get("name") or "") in previous_names:
            # #3596: an automatic seat of this freeze already holds its request.
            continue
        if str(reviewer.get("name") or "").strip().lower() in answered_names:
            # #5481 (B/P1 cx2) : un avis déjà rendu sur cette tête couvre le
            # siège ; une nouvelle demande réveillerait le relecteur pour rien.
            continue
        # #4325: the room this very reviewer would leave as a corrector, read
        # before the mail so it opens with "do not push" when it is too tight.
        correction = (None if unknown else review_correction.outlook(
            required=required, reviewer=reviewer, authors=authors,
            candidates=candidates, families=families, seats=already,
            earlier=fixers, excluded_families=excluded_families))
        messages.append({
            "to": reviewer["name"],
            "family": reviewer["family"],
            "kind": REQUEST_KIND,
            "body": reviewer_message(item, freeze=freeze, required=required,
                                     rank=first_rank + index, reviewer=reviewer,
                                     authors=authors, base=base, risk=risk,
                                     policy_ref=policy_ref,
                                     eligible_families=eligible_families,
                                     correction=correction,
                                     sql_migration=migration, previous_review=context),
        })
    # #6365 : la marque garde le début exact du delta lu (`merge-base` de la
    # cible rafraîchie et de la tête) ; la porte relit la même plage sans
    # dépendre de la fraîcheur de son clone. Seul un commit complet l'est.
    delta_base = str(base or "").strip().lower()
    written = (dict(freeze, base=delta_base)
               if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", delta_base) else freeze)
    try:
        out = port.commit(lot, freeze=written, required=required, state=state,
                          reviewers=selection["reviewers"], missing=selection["missing"],
                          why=selection["why"], authors=authors, policy_ref=policy_ref,
                          notify=notify, messages=tuple(messages),
                          unknown_authors=tuple(unknown),
                          manual=manual)
        if written is not freeze and isinstance(out, dict) \
                and isinstance(out.get("freeze"), Mapping):
            # La base n'appartient qu'à la marque : la forme rendue garde
            # `{id, sha}` (contrat de `apply`).
            out = dict(out, freeze={key: value for key, value in out["freeze"].items()
                                    if key != "base"})
        return out
    except StaleFreeze as exc:
        # Nothing was written. The provided inputs held for the old freeze:
        # recollect them for the new one before replaying (B1, codex review cx2).
        raise FreezeMoved(
            "the freeze of lot #%d moved during the write (was %s): nothing written; "
            "recollect the paths, authors and class of the new freeze, then retry"
            % (lot, sha[:12])) from exc
