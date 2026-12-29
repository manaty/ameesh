# SPDX-License-Identifier: AGPL-3.0-only
"""#2333 — canon §11 bis : tout passe par paquet, garde mécanique.

Décision de l'owner du 18/10/2026 vers 03:15 (canon home#107, §2/§11 bis) :
« tout passe par paquet ». Aucune fusion de lot directe sur la cible
d'intégration (`main` ameesh, `develop` Nexlink), et aucune CI `ci-lot` entre
deux paquets. Chaque lot entre par le paquet (`integration/**`).

Ce module porte la décision, une seule fois, pour les gestes qui pourraient
la contourner :

* `merge_pr.direct_merge` (`ameesh work merge-pr`) ;
* `fire.give` / `fire._act` (`ameesh work fire`, auto-fusion) ;
* `ci.cmd_ci_run` (`ameesh ci run --lot`, étiquette `ci-lot-<sha>`).

Une PR dont la tête est `integration/**` est un paquet : elle passe ; une
tête qui est elle-même une ref d'intégration (`release/*`) aussi. Toute
autre tête vers la cible d'intégration (`lot/**`, `agent/**`, `review/**`,
`fix/**`, `auditeur/**`…, tête illisible comprise) est refusée, sauf exception **déclarée dans la note du lot**
(`incident` : cible rouge ; `unblock` : déblocage de la CI). La déclaration
est un événement du journal, au format stable ::

    packet-exception incident sha=<40hex> reason=<motif>

`--exception incident|unblock --reason …` l'écrit (`declare`) ; la garde la
relit (`declared`) pour les passages d'auto-fusion, qui n'ont pas de ligne de
commande. Une déclaration ne vaut que pour la tête qu'elle nomme : une
nouvelle tête gelée demande une nouvelle exception.

Le refus est une `PacketGuardError` dont le message cite §11 bis et dit le
geste à faire. Il n'écrit rien : aucun commit, aucune étiquette.

#5497 : la règle vise la cible d'intégration d'un dépôt porté par les paquets
(`main` ameesh, `develop` Nexlink), pas tout `main`. Le dépôt du canon
(manaty/home), que le bureau fusionne (#2511), en est exclu : il se lit dans
la configuration (les canons approuvés, `canon_repositories`), jamais en dur
(§7). Un dépôt inconnu ou illisible reste refusé (le doute refuse).

#8323 : le §11 bis ne nomme que les cibles portées par les paquets. Une cible
**déclarée** sans paquet (`radar.projects.<p>.packets = false`, avec `github`
et `target`) passe ici : manaty-its/main pour un lot nexlink (#8095), dont le
dépôt réel est celui de la marque du gel (`ameesh-freeze-repo`). Un dépôt
porteur de paquets (`github.projects`, autre déclaration radar) n'est jamais
exempté, même déclaré `packets = false`. Le feu lui
applique les gardes du §2 (gel, avis, CI verte sur la tête gelée, tête
gardée). Sans cette déclaration positive, le doute refuse toujours.
"""
from __future__ import annotations

import os
import re

from . import plan_git

#: tête d'un paquet : elle seule se fusionne hors paquet
PACKET_PREFIX = "integration/"
#: exceptions admises par le canon §11 bis (et §3)
EXCEPTIONS = ("incident", "unblock")
#: préfixe de la note-journal d'une exception
MARKER = "packet-exception"
#: #6893 : motif de lecture ciblée des déclarations au journal
#: (`Progress.lot_hold_events`), sans relire les notes ordinaires
PATTERN = r"^" + re.escape(MARKER) + r"\s"
_SHA = re.compile(r"^[0-9a-f]{40}$")
#: `owner/repo` nu : un dépôt GitHub
_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_DECLARATION = re.compile(
    r"^packet-exception (?P<exception>incident|unblock) "
    r"sha=(?P<sha>[0-9a-f]{40})(?: reason=(?P<reason>.*))?$")


class PacketGuardError(RuntimeError):
    """Le geste sort du paquet sans exception déclarée : refus actionnable."""


def branch_of(value) -> str:
    """La branche courte d'une ref (`origin/main`, `refs/heads/lot/x`)."""
    return plan_git.short_branch(value)


def is_work_branch(branch) -> bool:
    """La tête est-elle une branche de travail ? Le doute refuse : toute tête
    qui n'est ni un paquet (`integration/**`) ni elle-même une ref
    d'intégration (`main`, `develop`, `release/*` : remontée d'une release)
    en est une — `lot/**`, `agent/**`, `review/**`, mais aussi `fix/**`,
    `auditeur/**`, `remise/**`… et une tête illisible (vide)."""
    name = branch_of(branch)
    return not name or not (is_packet_branch(name) or plan_git.integration_branch(name))


def is_packet_branch(branch) -> bool:
    """La tête est-elle la branche d'un paquet (`integration/**`) ?"""
    return branch_of(branch).startswith(PACKET_PREFIX)


def is_integration_target(target) -> bool:
    """La cible est-elle une cible d'intégration (`main`, `develop`,
    `master`, `release/*`) ? Une cible vide est traitée comme telle par les
    gardes qui ne peuvent pas la résoudre : le doute refuse."""
    name = branch_of(target)
    return not name or plan_git.integration_branch(name)


def repository(value) -> str:
    """#5497 : l'identité comparable d'un dépôt (`github.com/owner/repo`, ou
    l'URL normalisée d'un transport local), ou "" quand elle est illisible.

    `value` est un `owner/repo`, une URL, ou le chemin d'un clone (son
    `origin` fait foi)."""
    from . import canon as canon_mod
    text = str(value or "").strip()
    if not text:
        return ""
    path = os.path.expanduser(text)
    if os.path.isabs(path) or os.path.isdir(path):
        if not os.path.isdir(path):
            return ""
        try:
            url = plan_git._out(path, "remote", "get-url", "origin") or ""
        except Exception:  # noqa: BLE001 - origin illisible : aucune identité
            return ""
        return canon_mod._norm_url(url) if url.strip() else ""
    if _SLUG.fullmatch(text):
        return canon_mod._norm_url("github.com/" + text)
    if "://" in text or "@" in text:
        return canon_mod._norm_url(text)
    return ""


def canon_repositories(cfg) -> frozenset:
    """#5497 : les dépôts des canons **approuvés** de la configuration (L42),
    lus par l'`origin` de leur clone. Un canon non approuvé, un dossier
    illisible ou une configuration absente n'exemptent rien."""
    if cfg is None:
        return frozenset()
    from . import canon as canon_mod
    try:
        entries = canon_mod.configured(cfg)
    except Exception:  # noqa: BLE001 - configuration illisible : aucun canon
        return frozenset()
    found = set()
    for entry in entries:
        path = str(getattr(entry, "path", "") or "")
        if not path or getattr(entry, "untrusted", False):
            continue
        ident = repository(os.path.abspath(os.path.expanduser(path)))
        if ident:
            found.add(ident)
    return frozenset(found)


def outside_packets(repo, cfg) -> str:
    """#5497 : l'identité du dépôt quand il n'est pas porté par les paquets
    (le dépôt du canon, fusionné par le bureau, #2511), sinon "". Un dépôt
    vide, illisible ou non déclaré est porté par les paquets : le doute
    refuse, comme avant."""
    ident = repository(repo)
    return ident if ident and ident in canon_repositories(cfg) else ""


def packet_carriers(cfg) -> frozenset | None:
    """#8323 : les dépôts qui restent portés par les paquets, et ne peuvent
    donc jamais être déclarés sans paquet : ceux des projets `github.projects`
    et ceux des `radar.projects` sans `packets = false` (par `github`, sinon par
    l'`origin` de leur clone). None quand l'un d'eux ne s'identifie pas ou
    qu'une section est illisible : le doute refuse (relecture ameesh-dev3)."""
    from . import radar
    from . import plan_github
    found = set()
    try:
        slugs = list(plan_github.settings_of(cfg).projects.values())
        projects = list(radar.settings_of(cfg).projects.values())
    except Exception:  # noqa: BLE001 - section illisible : aucune preuve
        return None
    for slug in slugs:
        ident = repository(slug)
        if not ident:
            return None
        found.add(ident)
    for project in projects:
        if not getattr(project, "packets", True):
            continue
        github = getattr(project, "github", "") or ""
        path = getattr(project, "repo", "") or ""
        ident = repository(github) if github else (
            repository(os.path.abspath(os.path.expanduser(path))) if path else "")
        if not ident:
            return None
        found.add(ident)
    return frozenset(found)


def without_packet(repo, target, cfg) -> str:
    """#8323 : l'identité du dépôt quand sa cible `target` est **déclarée**
    sans paquet (`radar.projects.<p>.packets = false`, même `github`, même
    `target`), sinon "". Il faut une preuve positive, et aucun veto : un dépôt
    porteur de paquets (`packet_carriers` : `github.projects`, ou une autre
    déclaration radar du même dépôt) n'est jamais exempté. Un dépôt, une
    configuration ou un porteur illisibles rendent "" (le doute refuse)."""
    ident = repository(repo)
    wanted = branch_of(target)
    if not ident or not wanted or cfg is None:
        return ""
    from . import radar
    try:
        projects = list(radar.settings_of(cfg).projects.values())
    except Exception:  # noqa: BLE001 - configuration illisible : aucune preuve
        return ""
    declared = any(not getattr(project, "packets", True)
                   and repository(project.github) == ident
                   and branch_of(project.target) == wanted for project in projects)
    if not declared:
        return ""
    carriers = packet_carriers(cfg)
    if carriers is None or ident in carriers:
        return ""
    return ident


def exception_of(exception: str, reason: str) -> tuple[str, str]:
    """Valide la nature et le motif d'une exception, sans tête.

    Sert à la CI : avant le plan, on ne connaît pas encore la tête que la
    demande va tester (le gel peut manquer, `--sha` peut être absent) ; la
    nature et le motif se vérifient là, la tête exacte est vérifiée et
    journalisée après le plan (`declare`, qui exige le 40 hex)."""
    kind = (exception or "").strip().lower()
    if kind not in EXCEPTIONS:
        raise PacketGuardError("exception: %r (one of %s)"
                               % (exception, ", ".join(EXCEPTIONS)))
    text = " ".join(str(reason or "").split())
    if not text:
        raise PacketGuardError("exception %s requires a reason: the exception is marked "
                               "(canon §11 bis)" % kind)
    return kind, text


def marker(exception: str, sha: str, reason: str) -> str:
    """La note-journal d'une exception (`packet-exception …`)."""
    kind, reason = exception_of(exception, reason)
    digest = (sha or "").strip().lower()
    if not _SHA.fullmatch(digest):
        raise PacketGuardError("exception %s: the full 40-hex head is required, not %r"
                               % (kind, sha))
    return "%s %s sha=%s reason=%s" % (MARKER, kind, digest, reason)


def _parse(note: str) -> dict | None:
    found = _DECLARATION.match((note or "").strip())
    if not found:
        return None
    return {"exception": found.group("exception"), "sha": found.group("sha"),
            "reason": found.group("reason") or "", "note": (note or "").strip()}


def declarations(db, lot) -> list[dict]:
    """Les exceptions déclarées au journal du lot, de la plus récente à la
    plus ancienne. Un journal illisible ne prouve aucune exception : la
    garde refuse."""
    if db is None or lot is None:
        return []
    from . import work
    try:
        events = work.events(db, int(lot), limit=500)
    except Exception:  # noqa: BLE001 - un journal illisible ne prouve rien
        return []
    out = []
    for event in events or ():
        parsed = _parse(event.get("note") or "")
        if parsed is None:
            continue
        parsed["id"] = int(event.get("id") or 0)
        parsed["created_ts"] = event.get("created_ts")
        out.append(parsed)
    return sorted(out, key=lambda row: row["id"], reverse=True)


def declared(db, lot, sha) -> dict | None:
    """L'exception déclarée pour cette tête exacte, ou None. Une exception
    d'une autre tête ne couvre jamais un nouveau gel."""
    wanted = (sha or "").strip().lower()
    if not _SHA.fullmatch(wanted):
        return None
    for row in declarations(db, lot):
        if row["sha"] == wanted:
            return row
    return None


def declared_in(events, sha) -> dict | None:
    """#2919 : l'exception déclarée pour cette tête exacte, lue dans un journal
    déjà chargé (la passe SLO lit celui de tous les lots ouverts en une fois).

    Même règle que `declared` : une exception d'une autre tête ne couvre
    jamais un nouveau gel ; la dernière déclaration de cette tête l'emporte."""
    wanted = (sha or "").strip().lower()
    if not _SHA.fullmatch(wanted):
        return None
    found = None
    for event in events or ():
        parsed = _parse(event.get("note") or "")
        if parsed is not None and parsed["sha"] == wanted:
            parsed["id"] = int(event.get("id") or 0)
            parsed["created_ts"] = event.get("created_ts")
            found = parsed
    return found


def repo_slug(repo: str) -> str:
    """#11345 : la clé `owner/repo` d'un dépôt donné par son slug ou par le
    chemin de son clone (les voies `merge-pr`, `queue add` et le feu passent un
    chemin), en minuscules ; "" si elle ne se lit pas."""
    value = (repo or "").strip()
    if not value:
        return ""
    if not os.path.isdir(value) and _SLUG.fullmatch(value):
        return value.lower()
    from . import migrations
    try:
        return (migrations.origin_repo(value) or "").strip().lower()
    except Exception:  # noqa: BLE001 - clone illisible : aucun dépôt
        return ""


def expected_suite(cfg, repo: str) -> tuple[str, ...] | None:
    """#11345 : la suite attendue sur la cible, celle que suit le veilleur :
    `github.projects.<projet>.workflows` déclarés pour ce dépôt, sinon (réglages
    lisibles sans déclaration) le défaut L161 (`ci.WORKFLOWS`). Sans
    configuration ou réglages illisibles, None : la suite attendue n'est pas
    connue et l'exception tient (une déclaration invisible ne vaut pas le
    défaut)."""
    from . import ci, plan_github
    if cfg is None:
        return None
    try:
        settings = plan_github.settings_of(cfg)
        declared = settings.workflows_for(repo)
    except Exception:  # noqa: BLE001 - réglages illisibles : rien n'est levé
        return None
    return tuple(declared) if declared else tuple(ci.WORKFLOWS)


def lifted(db, declaration, repo: str, target: str, *, cfg=None) -> dict | None:
    """#11345 : la fin de validité d'une exception `incident`, ou None.

    L'exception `incident` (canon §11 bis : cible rouge) tombe dès qu'une
    tête de la cible est **entièrement** verte après sa déclaration
    (`ci.green_since` : chacun de ses workflows conclu `success`, aucun en
    cours, et tout workflow relevé avant elle sur la branche présent et vert
    sur elle, comme la suite attendue `expected_suite` ; une absence n'est
    jamais une preuve). Le vert acquis reste acquis : une tête
    rouge ultérieure ne réactive pas l'exception levée. Le lot redevient
    candidat au paquet suivant ; il ne reste plus hors de tout paquet jusqu'à
    un nouveau gel (#11305, #11270).

    `unblock` (déblocage de la CI) ne dépend pas de la couleur de la cible :
    il n'expire jamais ici. Une déclaration sans date, un dépôt inconnu, une
    configuration absente ou illisible, un relevé absent ou illisible gardent
    l'exception (aucun vert deviné)."""
    if not declaration or declaration.get("exception") != "incident":
        return None
    try:
        since = float(declaration.get("created_ts"))
    except (TypeError, ValueError):
        return None
    key, name = repo_slug(repo), branch_of(target)
    if db is None or not key or not name:
        return None
    expected = expected_suite(cfg, key)
    if not expected:
        return None
    from . import storage
    try:
        green = storage.of(db).ci.green_since(key, name, since, expected)
    except Exception:  # noqa: BLE001 - un relevé illisible ne prouve aucun vert
        return None
    if not isinstance(green, dict) or green.get("concluded_ts") is None:
        return None
    return {"head_sha": str(green.get("head_sha") or ""),
            "run_id": int(green.get("run_id") or 0),
            "workflow": str(green.get("workflow") or ""),
            "concluded_ts": float(green["concluded_ts"]), "declared_ts": since}


def lifted_why(declaration, lift) -> str:
    """Le motif lisible d'une exception `incident` levée par le vert (#11345)."""
    return ("exception incident declared on %s lifted: target green again at "
            "head %s (run %s %s) after the declaration — the lot goes through "
            "the next packet (§11 bis)"
            % (str((declaration or {}).get("sha") or "?")[:12],
               (lift.get("head_sha") or "?")[:12], lift.get("workflow") or "?",
               lift.get("run_id") or "?"))


def declare(db, lot, exception: str, reason: str, sha: str, *, actor: str = "") -> dict:
    """Écrit la déclaration d'exception au journal du lot et la rend.

    Le geste est journalisé avant la fusion ou la CI : la preuve reste même
    si le geste échoue ensuite. Sans base (`db` None, chemin de test ou
    d'appel direct), la déclaration est validée mais pas écrite ; la CLI,
    elle, a toujours la base."""
    text = marker(exception, sha, reason)
    journaled = False
    if db is not None and lot is not None:
        from . import work
        work.note(db, int(lot), text, actor=actor or "")
        journaled = True
    return {"exception": (exception or "").strip().lower(),
            "sha": (sha or "").strip().lower(),
            "reason": " ".join(str(reason or "").split()), "note": text,
            "journaled": journaled}


def _outside_why(ident: str) -> str:
    return ("repository %s is a configured canon, merged by its avatar (#2511), "
            "outside the packets of canon §11 bis" % ident)


def _without_packet_why(ident: str, target: str) -> str:
    return ("target %s of repository %s is declared without packet (packets=false): it is "
            "outside canon §11 bis, the §2 gates apply (freeze, reviews, green CI "
            "on the frozen head, --match-head-commit)" % (target or "?", ident))


def _merge_refusal(source: str, target: str) -> str:
    return (
        "direct merge of %s into %s refused: canon §11 bis (owner decision of "
        "18/10/2026 « tout passe par paquet ») — no lot branch (anything but "
        "integration/**: lot/**, agent/**, review/**, fix/**…) is merged directly on the integration target; it enters by the "
        "packet (integration/**). If this lot fixes an incident (target red) or "
        "unblocks the CI, declare the exception in the lot's note: --exception "
        "incident|unblock --reason …"
        % (branch_of(source) or "?", branch_of(target) or "the integration target"))


def _ci_refusal(source: str, target: str) -> str:
    return (
        "ci-lot request for %s refused: canon §11 bis (owner decision of "
        "18/10/2026 « tout passe par paquet ») — no lot CI (label ci-lot-<sha>) is "
        "started between packets; the packet runs one full suite (--full --reason …). "
        "If this lot unblocks the CI or fixes an incident (target red), declare the "
        "exception in the lot's note: --exception incident|unblock --reason …"
        % (branch_of(source) or "this lot"))


def check_merge(db, lot, source, target, sha, *, exception: str = "", reason: str = "",
                actor: str = "", repo: str = "", cfg=None) -> dict:
    """Refuse une fusion de lot directe hors paquet, sauf exception déclarée.

    Une tête `integration/**` passe (c'est le paquet). Une cible qui n'est pas
    une cible d'intégration passe aussi : un lot empilé sur une autre branche
    de travail ne déplace pas `main`/`develop`. La cible vide est traitée
    comme une cible d'intégration (le doute refuse). #5497 : la cible d'un
    dépôt hors paquets (`repo` est celui du canon, `outside_packets`) passe ;
    sans `repo` ni `cfg`, le refus reste celui d'avant. #8323 : une cible
    déclarée sans paquet (`without_packet`) passe aussi. Une exception explicite
    est journalisée ici, sur la tête `sha` ; une exception déjà déclarée est
    relue. Rend la déclaration retenue, ou lève `PacketGuardError`."""
    source_name, target_name = branch_of(source), branch_of(target)
    if source_name.startswith("release/"):
        from . import prod_go
        try:
            prod_go.check_release_merge(cfg, db, lot, source_name, target_name, sha, repo=repo)
        except (prod_go.ProdGoError, prod_go.mechanics.MechanicsError, ValueError) as exc:
            raise PacketGuardError("production authorization: %s" % exc) from exc
    if not is_work_branch(source_name):
        return {"allowed": True, "why": "source %s is a packet or an integration ref"
                % source_name,
                "exception": "", "journaled": False}
    if not is_integration_target(target_name):
        return {"allowed": True, "why": "target %s is not an integration target"
                % target_name, "exception": "", "journaled": False}
    outside = outside_packets(repo, cfg)
    if outside:
        return {"allowed": True, "why": _outside_why(outside), "exception": "",
                "journaled": False}
    alone = without_packet(repo, target_name, cfg)
    if alone:
        return {"allowed": True, "why": _without_packet_why(alone, target_name),
                "exception": "", "journaled": False}
    if exception:
        return {"allowed": True, **declare(db, lot, exception, reason, sha, actor=actor)}
    found = declared(db, lot, sha)
    if found is not None:
        # #11345 : une exception `incident` relue ne vaut plus quand la cible
        # est redevenue verte après elle ; le lot passe par le paquet suivant.
        # Une exception explicite (ci-dessus) est un geste nouveau, daté de
        # maintenant : elle n'est pas concernée.
        lift = lifted(db, found, repo, target_name, cfg=cfg)
        if lift is not None:
            raise PacketGuardError("%s; %s" % (
                lifted_why(found, lift), _merge_refusal(source_name, target_name)))
        return {"allowed": True, "exception": found["exception"],
                "reason": found["reason"], "declared": True, "journaled": True}
    raise PacketGuardError(_merge_refusal(source_name, target_name))


def check_ci(db, lot, source, *, mode: str = "lot", sha: str = "",
             exception: str = "", reason: str = "", repo: str = "", cfg=None) -> dict:
    """Refuse une demande de CI de lot (`ci-lot`) hors paquet.

    Seul `mode == "lot"` est concerné : `--full` est la suite du paquet ou
    d'une release. Une exception explicite est acceptée : sa nature et son
    motif sont validés ici, sa tête exacte est vérifiée et journalisée après
    le plan, avec la tête que `cmd_ci_run` a retenue (elle peut manquer avant
    le plan : ni gel ni `--sha`, la tête distante est lue par `gel_plan`).
    Une exception déjà déclarée pour `sha` est relue. #5497 : une demande
    sur un dépôt hors paquets (le canon, `outside_packets`) passe. Rend la
    déclaration retenue, ou lève `PacketGuardError`."""
    if (mode or "").strip() != "lot":
        return {"allowed": True, "why": "full suite, not a ci-lot request",
                "exception": "", "journaled": False}
    outside = outside_packets(repo, cfg)
    if outside:
        return {"allowed": True, "why": _outside_why(outside), "exception": "",
                "journaled": False}
    if exception:
        # validation seule : la note est écrite par l'appelant avec la tête
        # que le plan vient de retenir (elle peut différer du gel, ou n'être
        # connue qu'après la lecture de la branche distante).
        kind, text = exception_of(exception, reason)
        return {"allowed": True, "exception": kind, "reason": text,
                "journaled": False, "pending": True}
    found = declared(db, lot, sha)
    if found is not None:
        return {"allowed": True, "exception": found["exception"],
                "reason": found["reason"], "declared": True, "journaled": True}
    raise PacketGuardError(_ci_refusal(source, "the integration target"))
