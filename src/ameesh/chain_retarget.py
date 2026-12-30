# SPDX-License-Identifier: AGPL-3.0-only
"""#11419 (#11407 c) — base fusionnée : le sous-lot suivant est reciblé seul.

Sous le réglage `chained_sublots` du projet (`feature_chain`), quand la base
d'un sous-lot atterrit sur la cible du projet, l'alerte au pilote (#7535)
cède la place, pour chaque sous-lot de la même fonctionnalité empilé sur
cette base, à l'un de deux gestes :

- **reciblage** sans geste du pilote, quand le rebase du sous-lot sur la
  cible est à arbre identique : ses propres commits (depuis la tête gelée de
  la base où il est empilé) se rejouent sans conflit sur la pointe de la
  cible et donnent l'arbre exact de la tête du sous-lot, celui qui a été
  relu (la cible n'apporte rien d'autre que la base). La tête gelée de la
  base est alors déjà dans la cible : la branche n'a pas à être réécrite, seules la base de sa PR (`gh pr edit --base`) et
  sa cible (`branch_target`) changent. Tête, gel et avis restent ceux
  d'avant — verdicts acquis (§11 bis), puisque l'arbre est le même ;
- **réveil de l'agent** sinon (conflit, arbre différent, base écrasée ou
  réécrite, réservation de migration, PR non modifiable), avec les commandes
  qui replacent le seul delta du sous-lot (`git rebase --onto`) et reciblent
  la PR. Une réservation de migration garde aussi l'alerte au pilote, qui
  arbitre les numéros (#7535).

Projet sans réglage, sous-lot d'une autre fonctionnalité, assigné humain ou
absent : rien ne change, l'alerte #7535 suit son cours. Au mieux : aucune
erreur d'ici ne défait la fusion de la base ni ne retient l'alerte.
"""
from __future__ import annotations

import re

from . import feature_chain, freeze_gate, mail, plan_git, storage, work

#: commits propres d'un sous-lot rejoués au plus pour la preuve (borne de coût)
MAX_COMMITS = 50
#: identité fixe des commits d'essai du rejeu : jamais poussés, ils ne servent
#: qu'à enchaîner les fusions d'essai ; le même rejeu donne les mêmes objets
_REPLAY_ENV = {"GIT_AUTHOR_NAME": "ameesh", "GIT_AUTHOR_EMAIL": "ameesh@invalid",
               "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z",
               "GIT_COMMITTER_NAME": "ameesh", "GIT_COMMITTER_EMAIL": "ameesh@invalid",
               "GIT_COMMITTER_DATE": "1970-01-01T00:00:00Z"}
_PR_REF = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([0-9]+)$")


def _sha(repo: str, rev: str) -> str:
    return plan_git._out(repo, "rev-parse", "--verify", "--quiet", rev + "^{commit}") or ""


def _ancestor(repo: str, old: str, new: str) -> bool:
    return plan_git._git(repo, "merge-base", "--is-ancestor", old, new).returncode == 0


def _merged_tree(repo: str, left: str, right: str, base: str | None = None) -> str:
    """L'arbre d'une fusion d'essai propre (`git merge-tree --write-tree`),
    ou '' en conflit ou en échec."""
    args = ["merge-tree", "--write-tree", "--no-messages"]
    if base:
        args.append("--merge-base=" + base)
    proc = plan_git._git(repo, *args, left, right)
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "replace").split("\n", 1)[0].strip()


def proof(repo: str, *, tip: str, head: str, bases) -> dict:
    """Le rebase de `head` sur `tip` est-il à arbre identique ?

    `bases` : les têtes gelées de la base, la plus récente d'abord ; celle
    dont `head` descend est l'empilement. Rend `{ok, why, base}` : `ok` vrai
    quand cette tête est dans `tip`, que chaque commit propre du sous-lot
    (aucune fusion, au plus `MAX_COMMITS`) se rejoue sans conflit sur `tip`
    et que l'arbre rejoué est l'arbre même de `head` (l'arbre relu et gelé :
    la cible n'apporte rien d'autre que la base). `base` : l'empilement
    trouvé, '' sinon."""
    stack = next((sha for sha in bases or () if sha and _ancestor(repo, sha, head)), "")
    if not stack:
        return {"ok": False, "base": "",
                "why": "the branch is not stacked on a frozen head of the base"}
    out = {"ok": False, "base": stack}
    if not _ancestor(repo, stack, tip):
        return dict(out, why="the base's frozen head %s is not in the target "
                             "(squashed or rewritten base)" % stack[:12])
    if plan_git._out(repo, "rev-list", "--min-parents=2", "--max-count=1",
                     head, "--not", stack):
        return dict(out, why="the sub-lot's own history has a merge commit")
    commits = (plan_git._out(repo, "rev-list", "--reverse", "--topo-order",
                             head, "--not", stack) or "").split()
    if not commits:
        return dict(out, why="the branch has no commit of its own")
    if len(commits) > MAX_COMMITS:
        return dict(out, why="too many own commits to replay (%d)" % len(commits))
    parent, tree = tip, ""
    for commit in commits:
        tree = _merged_tree(repo, parent, commit, base=commit + "^")
        if not tree:
            return dict(out, why="commit %s conflicts with the target" % commit[:12])
        made = plan_git._git(repo, "commit-tree", tree, "-p", parent, "-m",
                             "ameesh #11419 replay of " + commit, env_extra=_REPLAY_ENV)
        parent = made.stdout.decode("ascii", "replace").strip() if made.returncode == 0 else ""
        if not parent:
            return dict(out, why="the replay of %s cannot be written" % commit[:12])
    # L'arbre rejoué doit être l'arbre examiné du sous-lot, pas seulement
    # celui de la fusion d'essai : un commit indépendant de la cible rend ces
    # deux arbres calculés égaux entre eux mais différents de l'arbre relu.
    if tree != plan_git._out(repo, "rev-parse", "--verify", "--quiet", head + "^{tree}"):
        return dict(out, why="the rebased tree differs from the sub-lot's reviewed tree"
                             " (the target holds other changes)")
    return dict(out, ok=True, why="rebase at identical tree (%d own commit(s))" % len(commits))


def _fetch(repo: str, lot: int, target: str, branch: str) -> tuple[str, str, str]:
    """Récupère la cible et la branche sous des refs privées du lot :
    `(pointe, tête, erreur)`. Clone ordinaire ou miroir nu, même lecture."""
    space = "refs/ameesh/chain-retarget/%d/" % lot
    proc = plan_git._git(repo, "fetch", "--quiet", "--no-tags", "origin",
                         "+refs/heads/%s:%starget" % (target, space),
                         "+refs/heads/%s:%shead" % (branch, space))
    if proc.returncode != 0:
        return "", "", ("fetch failed: "
                        + proc.stderr.decode("utf-8", "replace").strip()[:200])
    return _sha(repo, space + "target"), _sha(repo, space + "head"), ""


def _gh(args: list[str]):
    from . import land
    return land._gh(args, timeout=60.0)


def _commands(row: dict, branch: str, target: str, stack: str) -> str:
    ident = int(row["id"])
    if not row.get("branch"):
        return "ameesh work branch %d <branch> --target %s" % (ident, target)
    pr = _PR_REF.match(str(row.get("pr_ref") or "").strip())
    onto = ("git fetch origin %s && git switch %s && git rebase --onto origin/%s %s"
            " && git push --force-with-lease origin %s"
            % (target, branch, target, stack, branch) if stack else
            "git fetch origin %s, then move only lot #%d's own commits onto origin/%s"
            " (git rebase --onto origin/%s <its old base>) and push them"
            % (target, ident, target, target))
    steps = [onto]
    if pr:
        steps.append("gh pr edit %s --repo %s --base %s" % (pr.group(2), pr.group(1), target))
    steps.append("ameesh work branch %d %s --target %s" % (ident, branch, target))
    steps.append("freeze the new head again (ameesh work milestone %d frozen --sha <head>)"
                 % ident)
    return "; ".join(steps)


def _wake(db, base: dict, row: dict, target: str, branch: str, why: str,
          stack: str, after_commit) -> bool:
    """Réveille l'assigné agent du sous-lot ; faux s'il n'y en a pas."""
    agent = _agent(row)
    if not agent:
        return False
    ident, lot = int(row["id"]), int(base["id"])
    text = ("Chained sub-lot (#11407): base lot #%d merged into %s; lot #%d (branch %s)"
            " was not retargeted automatically: %s. Place it yourself: %s."
            % (lot, target, ident, branch, why, _commands(row, branch, target, stack)))
    storage.of(db).work.note(ident, row["state"], text, work.SYSTEM_SENDER)
    mail.send(db, work.SYSTEM_SENDER, agent, text, kind="event", work_item_id=str(ident),
              after_commit=after_commit,
              payload={"chained_retarget": {"base": lot, "lot": ident, "target": target,
                                            "retargeted": False}},
              idempotency_key="chained-retarget:%d:%d" % (ident, lot))
    return True


def _agent(row: dict) -> str:
    """L'assigné agent du sous-lot, '' s'il est humain, système ou absent."""
    agent = str(row.get("assignee") or "").strip()
    if (not agent or agent.startswith(work.HUMAN_PREFIX) or agent == work.SYSTEM_SENDER
            or not feature_chain._SAFE.match(agent)):
        return ""
    return agent


def _reserved(row: dict) -> bool:
    return bool(row.get("migrations")) or row.get("migration") is not None


def _retarget(db, base: dict, row: dict, target: str, repo: str) -> tuple[bool, str, str]:
    """Le reciblage d'un sous-lot : `(fait, pourquoi, empilement)`."""
    ident = int(row["id"])
    branch = plan_git.short_branch(row.get("branch") or "")
    if not branch or not feature_chain._BRANCH.match(branch) or ".." in branch:
        return False, "no usable branch recorded", ""
    if _reserved(row):
        return False, ("it holds migration reservations on %s, which the pilot moves"
                       % row.get("branch_target")), ""
    if not repo:
        return False, "no local clone of the project on this host", ""
    tip, head, error = _fetch(repo, ident, target, branch)
    if error or not tip or not head:
        return False, error or "target or branch unreadable", ""
    # Les avis ne se gardent que sur l'arbre gelé : une branche avancée
    # après son gel porte un contenu non relu, son agent la replace.
    frozen = freeze_gate.frozen_head(db, ident)
    if frozen and not head.lower().startswith(frozen):
        return False, ("the branch head %s is not the sub-lot's frozen head %s"
                       " (moved after its freeze)" % (head[:12], frozen[:12])), ""
    result = proof(repo, tip=tip, head=head,
                   bases=feature_chain.previous_heads(db, int(base["id"]), ""))
    if not result["ok"]:
        return False, result["why"], result["base"]
    pr = _PR_REF.match(str(row.get("pr_ref") or "").strip())
    if pr:
        proc = _gh(["pr", "edit", pr.group(2), "--repo", pr.group(1), "--base", target])
        if proc.returncode != 0:
            return False, ("gh pr edit failed: %s" % (proc.stderr or proc.stdout
                                                      or "").strip()[:200]), result["base"]
    note = ("#11419: base lot #%d merged; %s, retargeted to %s without a pilot gesture"
            " (head %s unchanged, %s)%s"
            % (int(base["id"]), result["why"], target, head[:12],
               "freeze and reviews kept" if frozen else "not frozen yet",
               "; PR %s base moved" % row["pr_ref"] if pr else "; no PR recorded"))
    # La branche ne change pas : seule la cible bouge (la garde de
    # `work.set_branch` protège l'association branche-gel, intacte ici).
    if storage.of(db).work.set_branch(ident, branch, target, note=note,
                                      actor=work.SYSTEM_SENDER) is None:
        return False, "the lot closed meanwhile", result["base"]
    return True, result["why"], result["base"]


def after_merge(db, base: dict, target: str, rows: list[dict], *,
                repo: str | None = None) -> set[int]:
    """Recible ou réveille chaque sous-lot enchaîné de `rows` (les lots
    empilés sur la branche de `base`, livrée sur `target`). Rend les
    identifiants dont l'alerte au pilote n'est plus due. Ne lève jamais."""
    try:
        chain = feature_chain.from_config(getattr(db, "cfg", None))
        app = str(base.get("app") or "").strip().casefold()
        if chain is None or app not in chain.apps or not rows:
            return set()
        chained = set(storage.of(db).work_dependencies.chained_on_base(
            int(base["id"]), [int(r["id"]) for r in rows], chain_apps=list(chain.apps)))
    except Exception:  # noqa: BLE001 - doute : l'alerte #7535 suit son cours
        return set()
    handled: set[int] = set()
    for row in rows:
        # assigné humain ou absent : ni reciblage ni réveil, l'alerte #7535
        if int(row["id"]) not in chained or not _agent(row):
            continue
        branch = plan_git.short_branch(row.get("branch") or "") or "?"
        try:
            where = repo or _repository(db, row)
            done, why, stack = _retarget(db, base, row, target, where)
        except Exception as exc:  # noqa: BLE001 - un échec réveille l'agent
            done, why, stack = False, "%s: %s" % (type(exc).__name__, str(exc)[:200]), ""
        if done:
            handled.add(int(row["id"]))
            continue
        try:
            threads: list = []
            with db.transaction() as tx:
                woken = _wake(tx, base, row, target, branch, why, stack, threads)
            for record in threads:
                record(db.cfg, db)
        except Exception:  # noqa: BLE001 - réveil impossible : l'alerte au pilote
            woken = False
        if woken and not _reserved(row):
            handled.add(int(row["id"]))
    return handled


def _repository(db, row: dict) -> str:
    from . import verdict_carry
    return verdict_carry._lot_repository(getattr(db, "cfg", None), row,
                                         work.milestones(db, int(row["id"])))
