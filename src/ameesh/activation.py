# SPDX-License-Identifier: AGPL-3.0-only
"""#5244: the activation step of a lot, read by the roadmap's progress.

Canon §5: done means active, and for ameesh active means staging (§14). Merging
code therefore only reaches the first step. The steps of a lot that was done:

* `merged`: merged, and its commit is known not to be in the attested staging,
  or its delivered change still sits in a stale root `/opt` copy (the
  attestation names the lot, #9623);
* `active`: its commit is an ancestor of the commit attested on every host
  actually active (`staging_pending.active_hosts`, a reported host holds
  nothing, as in `staging_pending.waiting`) **and** no stale root copy hides
  its delivered change.  An incomplete attribution names no lot: no lot is
  then proven active (canon §5);
* `gesture`: an operator gesture (closed `done`, reserved to an external
  executor) with no receipt: neither the closure nor a signed answer proves the
  effect, an answer may refuse, or authorize what was never run;
* `receipt`: the same gesture, with a gated action of the lot authorized by a
  verified signed receipt (`ameesh-receipt/1`) and confirmed once executed;
* `delivered`: delivered outside the target, there is nothing to activate;
* `unmeasured`: nothing can tell (a project with no attestation, no readable
  clone, no attestation yet, a commit absent from the clone). It is not proved,
  so it does not count as done, and is shown apart from a known `merged`: an
  absence of evidence is no negative (§3) and raises no lateness.

`counted` says whether the lot counts as done. Read only: no fetch, and a git
failure only makes the step `unmeasured`.
"""
from __future__ import annotations

import bisect
import subprocess
from dataclasses import dataclass, field

from . import storage
from . import work_lifecycle as lifecycle

#: The attestations (`actif-<sha>.json`, `staging.attested`) carry no project:
#: they prove the mesh's own staging, like `staging_pending.regressions`.
ATTESTED_APP = "ameesh"
GIT_TIMEOUT_S = 10

OPEN, ABANDONED = "open", "abandoned"
MERGED, ACTIVE, GESTURE, RECEIPT, DELIVERED, UNMEASURED = (
    "merged", "active", "gesture", "receipt", "delivered", "unmeasured")
#: what the page and the Gantt say for each step that is reached
LABELS = {MERGED: "merged, not active yet", ACTIVE: "active in staging",
          GESTURE: "gesture done, no signed receipt", RECEIPT: "signed receipt",
          DELIVERED: "delivered off target", UNMEASURED: "activation not measured"}


@dataclass
class Evidence:
    """What staging proves, for `ATTESTED_APP`. `ancestors` is sorted, for the
    prefix match of a short milestone SHA; None: nothing can be measured."""
    ancestors: list | None = None
    known: set = field(default_factory=set)
    repo: str | None = None
    #: #9623 : lots named by the latest attestation of an active host as
    #: having their delivered change still in the old root `/opt` copy.
    lots_inactifs: set = field(default_factory=set)
    #: #9623 : an incomplete attribution cannot exonerate any lot.
    lots_incomplets: bool = False

    def contains(self, sha: str) -> bool:
        rows = self.ancestors or []
        at = bisect.bisect_left(rows, sha)
        return at < len(rows) and rows[at].startswith(sha)


def _git(repo: str | None, *args, stdin: str | None = None) -> str | None:
    command = ["git"] + (["-C", repo] if repo else []) + list(args)
    try:
        done = subprocess.run(command, input=stdin, capture_output=True, text=True,
                              timeout=GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _clones(cfg) -> list:
    """The declared release clone, then the clone this command runs in: the
    release block only exists on the release host. An unrelated clone resolves
    no attested commit, and so measures nothing."""
    from . import release_cutoff as rc
    out = []
    try:
        project = rc.projects(cfg).get(ATTESTED_APP) if cfg is not None else None
    except (rc.ReleaseError, AttributeError, TypeError, ValueError):
        project = None
    if project is not None:
        out.append(project.repo)
    return out + [None]


def _ancestors(active: list, cfg) -> tuple[str | None, list] | None:
    """Commits contained in EVERY attested commit, from the first clone that
    knows them all."""
    for repo in _clones(cfg):
        common = None
        for sha in active:
            listed = _git(repo, "rev-list", "%s^{commit}" % sha)
            if listed is None:
                common = None
                break
            rows = set(listed.split())
            common = rows if common is None else common & rows
        if common is not None:
            return repo, sorted(common)
    return None


def root_copy_exclusions(hosts) -> tuple[set[int], bool]:
    """#9623: lots hidden by a stale root copy on an active host.

    Each host's latest attestation carries the comparison of
    `/opt/ameesh-vm-adapter` with the deployed commit and names, per stale
    file, the lots whose fix is not installed.  A list declared incomplete
    cannot name the hidden lot: every lot is then unproven, never guessed
    active (canon §5, §8 doubt).  An absent host or an older attestation
    without the comparison excludes nothing.
    """
    lots: set[int] = set()
    incomplete = False
    for host, entry in (hosts or {}).items():
        if not isinstance(entry, dict) or entry.get("absent"):
            continue
        controles = entry.get("controles_vm")
        if not isinstance(controles, dict):
            continue
        fiche = (controles.get("hotes") or {}).get(host)
        if not isinstance(fiche, dict) or fiche.get("verdict") not in (
                "retard", "manquant"):
            continue
        for ref in fiche.get("lots") or ():
            text = str(ref or "")
            if text.startswith("#") and text[1:].isdigit():
                lots.add(int(text[1:]))
        if not fiche.get("lots_complets", True):
            incomplete = True
    return lots, incomplete


def evidence(db, shas=(), *, cfg=None) -> Evidence:
    """The staging evidence; `shas`: the merged commits to tell apart from a
    commit this clone does not have."""
    from . import staging_pending
    cfg = cfg if cfg is not None else getattr(db, "cfg", None)
    hosts = staging_pending.active_hosts(db)
    active = sorted({e["sha"] for e in hosts.values()
                     if not e.get("absent") and e.get("sha")})
    found = _ancestors(active, cfg) if active else None
    if found is None:
        return Evidence()
    repo, ancestors = found
    inactifs, incomplets = root_copy_exclusions(hosts)
    out = Evidence(ancestors=ancestors, repo=repo,
                   lots_inactifs=inactifs, lots_incomplets=incomplets)
    wanted = sorted({str(s).lower() for s in shas if s})
    # A commit absent from the clone is not known to be missing from staging.
    listed = _git(repo, "cat-file", "--batch-check=%(objectname)", stdin=
                  "".join(s + "\n" for s in wanted)) if wanted else ""
    answers = (listed or "").splitlines()
    if len(answers) == len(wanted):
        out.known = {s for s, a in zip(wanted, answers) if not a.endswith("missing")}
    return out


def merged_shas(milestones) -> dict:
    """The commit of the latest `merged` milestone of each lot (rows in date
    order, `progress.lot_milestones`)."""
    out = {}
    for row in milestones:
        if row.get("kind") == "merged" and row.get("sha") and not row.get("annulled"):
            out[int(row["work_item_id"])] = str(row["sha"]).lower()
    return out


def _view(step: str, counted: bool, **extra) -> dict:
    return dict({"step": step, "counted": counted, "label": LABELS[step]}, **extra)


def signed_receipts(actions) -> dict:
    """`{lot: action id}`: gated actions executed under a verified signed receipt
    (`progress.lot_actions` rows); `actions` checked the receipt before running."""
    return {int(a["work_item"]): a["action_id"] for a in actions
            if a.get("state") == "confirmed" and a.get("auth_kind") == "receipt"}


def step_of(item: dict, sha: str | None, *, receipts: dict | None, proof: Evidence) -> dict:
    """`{step, counted, label, action?}` of one lot."""
    state = item.get("state") or ""
    reason = item.get("close_reason")
    if state == lifecycle.CLOSED:
        if reason not in ("done", "delivered"):
            return {"step": ABANDONED, "counted": False, "label": None}
        if reason == "done" and (item.get("external_executor") or "").strip():
            action = (receipts or {}).get(int(item["id"]))
            return (_view(RECEIPT, True, action=action) if action
                    else _view(GESTURE, False))
        if reason == "delivered":
            return _view(DELIVERED, True)
        # A review or an analysis closed by hand: outside the count, as before.
        return {"step": ABANDONED, "counted": False, "label": None}
    if state not in lifecycle.DELIVERED:
        return {"step": OPEN, "counted": False, "label": None}
    if (item.get("app") or item.get("workstream")) != ATTESTED_APP \
            or proof.ancestors is None or not sha:
        return _view(UNMEASURED, False)
    if proof.contains(sha):
        #: #9623 : le commit est bien celui de l'hote, mais un lot dont le
        #: correctif dort dans une copie root ancienne n'est pas actif ; une
        #: attribution incomplete ne permet d'exonerer aucun lot.
        if int(item["id"]) in proof.lots_inactifs:
            return _view(MERGED, False, reason="root-copy-stale")
        if proof.lots_incomplets:
            return _view(MERGED, False, reason="root-copy-incomplete")
        return _view(ACTIVE, True)
    return _view(MERGED, False) if sha in proof.known else _view(UNMEASURED, False)


def compute(db, items, *, cfg=None) -> dict:
    """`{lot id: step view}` for `items` (rows with id, state, close_reason, app,
    external_executor). Open lots cost nothing: only closed ones are read."""
    st = storage.of(db)
    rows = {int(i["id"]): i for i in items}
    merged = [i for i, r in rows.items() if r.get("state") in lifecycle.DELIVERED]
    gestures = [i for i, r in rows.items() if r.get("state") == lifecycle.CLOSED
                and r.get("close_reason") == "done"
                and (r.get("external_executor") or "").strip()]
    shas = merged_shas(st.progress.lot_milestones(merged)) if merged else {}
    receipts = signed_receipts(st.progress.lot_actions(gestures)) if gestures else {}
    proof = evidence(db, shas.values(), cfg=cfg) if merged else Evidence()
    return {i: step_of(r, shas.get(i), receipts=receipts, proof=proof) for i, r in rows.items()}


def measures(item: dict) -> bool:
    """#10203 B (dev3, cx2) : whether the staging attestations can date this
    lot's activation — only for `ATTESTED_APP`, as `step_of` counts it."""
    item = item or {}
    return (item.get("app") or item.get("workstream")) == ATTESTED_APP


def activated_at(db, sha: str, *, lot: int | None = None, cfg=None) -> dict:
    """#10203 : since when the merged commit `sha` is active in staging.

    `{"at": epoch, "why": ""}` when every active host attests a commit that
    contains `sha` (`evidence`, the roadmap's `active` step): `at` is the
    latest, over those hosts, of the start of the host's last unbroken run of
    attestations containing `sha` — a rollback or a reported absence restarts
    the run. `{"at": None, "why": …}` otherwise: nothing readable, not deployed
    yet, a stale root copy (#9623), or an unreadable history. A run older than
    the kept history starts at its oldest kept proof: later, never earlier.
    An attestation whose root copy hid the lot ends the run (#10203 B): if it
    is the latest and a conclusive root reread restored the copy since, the
    run starts at that reread, never at the attestation.
    Read only, fail-closed: an error proves nothing."""
    from . import staging_pending
    sha = str(sha or "").strip().lower()
    if not sha:
        return {"at": None, "why": "commit de fusion inconnu"}
    try:
        proof = evidence(db, (sha,), cfg=cfg)
        if proof.ancestors is None:
            return {"at": None, "why": "aucune attestation de staging lisible"}
        if not proof.contains(sha):
            # sans le SHA : le motif de la retenue reste stable d'un relevé
            # à l'autre (une relance par motif, plan_git._first_observation)
            return {"at": None, "why": "commit fusionné pas encore actif en staging"}
        if lot is not None and int(lot) in proof.lots_inactifs:
            return {"at": None, "why": "correctif dans une copie root ancienne (#9623)"}
        if proof.lots_incomplets:
            return {"at": None, "why": "attribution des copies root incomplète (#9623)"}
        current = staging_pending.active_hosts(db)
        history = staging_pending.host_history(db)
    except Exception as exc:  # noqa: BLE001 - une erreur ne prouve rien
        return {"at": None, "why": "activation illisible (%s: %s)"
                % (type(exc).__name__, " ".join(str(exc).split())[:120])}
    contains: dict[str, bool] = {}

    def holds(other: str | None) -> bool:
        if not other:
            return False
        if other not in contains:
            contains[other] = _git(proof.repo, "merge-base", "--is-ancestor",
                                   sha, other) is not None
        return contains[other]

    starts = []
    for host, entry in current.items():
        if entry.get("absent") or not entry.get("sha"):
            continue
        start = None
        rows = history.get(host) or []
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if row.get("absent") or not holds(row.get("sha")):
                break
            if _root_copy_hides(row, host, lot):
                # #10203 B (cx2) : une copie root périmée cachait le lot à
                # cette attestation. Seule la dernière peut avoir été rétablie
                # depuis (relecture root concluante, #9845) : l'activation
                # date alors de cette relecture, jamais de l'attestation.
                if index == len(rows) - 1 and not _root_copy_hides(entry, host, lot):
                    start = _reread_at(entry, host)
                    if start is None:
                        return {"at": None,
                                "why": "rétablissement root de %s non daté" % host}
                break
            start = float(row["at"])
        if start is None:
            return {"at": None, "why": "activation de %s non datée" % host}
        starts.append(start)
    if not starts:
        return {"at": None, "why": "aucun hôte de staging actif"}
    return {"at": max(starts), "why": ""}


def _root_sheet(entry, host: str) -> dict | None:
    controles = entry.get("controles_vm") if isinstance(entry, dict) else None
    if not isinstance(controles, dict):
        return None
    sheet = (controles.get("hotes") or {}).get(host)
    return sheet if isinstance(sheet, dict) else None


def _root_copy_hides(entry, host: str, lot: int | None) -> bool:
    """#10203 : the host's root copy, at this attestation, leaves the lot out
    (`root_copy_exclusions`, #9623), or names its lots incompletely."""
    sheet = _root_sheet(entry, host)
    if sheet is None or sheet.get("verdict") not in ("retard", "manquant"):
        return False
    if not sheet.get("lots_complets", True):
        return True
    return lot is not None and "#%d" % int(lot) in (sheet.get("lots") or ())


def _reread_at(entry, host: str) -> float | None:
    """#10203 : when the conclusive root reread that restored the host's
    copy was recorded (`relu`, set by `vm_checks_reread.overlay`)."""
    from . import staging_pending
    sheet = _root_sheet(entry, host)
    stamp = sheet.get("relu") if sheet else None
    at = staging_pending._stamp({"date": stamp}, None)
    return float(at) if at is not None else None
