#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#3449 — l'agrégat requis `tests` n'accorde pas un vert sans les parts Linux.

Décision owner #128512 (signée le 23/10/2026, option a) : « Agrégat requis
jamais conclu = preuve absente, donc bloquant […]. Les non-concluants à
l'intérieur d'un agrégat qui a conclu restent non bloquants (§3). »

#3251 avait lu cette décision comme « au moins une part réussie suffit » : un
run annulé où seuls la part macOS (2 min) et l'agrégat concluaient a publié
`tests` SUCCESS alors que les 8 psycopg et les 16 psql étaient annulés (run
40144843565, paquet h-13, fusionné sans suite Linux). #3449 revient au texte
de #128512 : « les parts annulées ou expirées restent bloquantes ». Une
part **Linux planifiée** annulée, expirée, absente ou en échec rougit donc
l'agrégat, même si les 15 autres ont réussi ; seuls les non-concluants
**à l'intérieur d'un test individuel** sont neutres. Le commentaire de
#3251 qui élargissait #128512 est justement le maillon qui a laissé passer
h-13.

#5742 : un ENOSPC explicite dans le log complet d'une part est une panne
d'infrastructure. Tous ses tracebacks doivent être ENOSPC ; un autre
négatif garde le rouge. Une famille qui conserve une part réussie et dont
les autres parts sont toutes prouvées ENOSPC est consignée sans négatif.
Sans log lisible, sans toutes les parts, ou sans aucune part réussie dans
la famille, on ne fabrique pas de vert.

Ce script sépare donc trois cas :

* un **échec** (`failure`, ou une part sautée qui devait tourner) est un
  négatif : l'agrégat conclut rouge (code retour 1) ;
* une **famille Linux planifiée** (`psycopg`, `psql` avec au moins une part)
  qui a une part annulée, expirée, absente ou en échec est un manque :
  l'agrégat conclut rouge (code retour 1) et le détail la nomme. Si toutes
  ses parts sont non concluantes et qu'aucune n'a réussi, c'est une preuve
  absente (même rouge) : c'est le cas du run annulé de h-13, macOS vert,
  0/8 psycopg et 0/16 psql réussies. Les jobs du run sont lus par l'API
  (`actions: read`) parce que `needs.psycopg.result` vaut `cancelled` dès
  qu'une part l'est, sans dire combien ont réussi ;
* une **annulation ou un abandon d'une part non requise** (macOS, autre
  système de fichiers) reste un non concluant : l'agrégat conclut vert s'il
  garde la preuve Linux, et publie le check de détail en `neutral`, avec la
  part et son état. `fire` et `radar` le consignent (lot de correction #3209)
  sans retenir le paquet ni la release — canon §3. L'état `abandoned` est
  celui que GitHub rend dans `needs.*.result` quand le runner est perdu sans
  que le job ait conclu (run 50241077133, 18/12 : job macOS `cancelled` via
  l'API, runner vide, zéro étape). Le détail est aussi écrit en annotation
  `::warning::`, jamais muet. Si **aucune** part due n'a réussi (toutes
  annulées, abandonnées ou sautées), c'est l'absence de toute preuve :
  l'agrégat rougit (décision #128512, #940). Une part Linux requise
  abandonnée reste bloquante, comme une part absente ou annulée (#3449).
* un **run annulé** ne conclut pas : l'étape `if: cancelled()` du workflow
  échoue explicitement avant le bilan, et une famille Linux sans part
  réussie est vue par la classification (`needs.*.result` et jobs du run),
  pas seulement par cette garde — un job `always()` démarré après
  l'annulation du run ne voit pas toujours `cancelled()` (#3449, run
  40144843565).

Le check de détail est publié à **chaque** exécution (vert quand toutes les
parts ont conclu) : une tentative ultérieure sur la même tête remplace ainsi
l'ancien `neutral` au lieu de laisser une consignation périmée
(`radar.latest_rollup` garde le dernier essai par nom).

L'agrégat lui-même ne publie jamais `success` sans ce détail : si le check
ne peut pas être publié alors qu'une annulation doit être consignée (jeton
en lecture seule d'une PR de fourche, API en panne), l'étape échoue (code
retour 2), et le check requis reste rouge. Une annulation ne devient donc
jamais un vert silencieux.

Usage (étape « bilan des parts » de .github/workflows/tests.yml) :

    scripts/ci-agregat.py --event pull_request --run-id 123 --plan success \
        --version success --version-only false --docs-only false \
        --doc-readers skipped \
        --psycopg success --psycopg-parts '[1, 2]' \
        --psql success --psql-parts '[1]' \
        --plateforme-macos cancelled --autre-fs skipped --publish

Sans `--publish` (tests locaux), la classification seule est rendue.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
import urllib.error
import urllib.request
import urllib.parse

#: nom du check de détail, partagé avec `ameesh.radar.AGGREGATE_DETAIL_CHECK`
#: (un témoin de tests/test_3251_agregat_annulation.py verrouille l'égalité).
DETAIL_CHECK = "tests (bilan des parts)"

#: #5729 : la ligne de l'agrégat quand le push de main réutilise la
#: qualification complète d'une tête de paquet au même arbre.
QUALIFIED_ROW = "arbre qualifié"

#: une empreinte git complète (preuve d'arbre qualifié)
SHA = re.compile(r"^[0-9a-f]{40}$")

#: conclusions de job qui ne prouvent rien (canon §3 : non concluant).
#: `abandoned` est le résultat d'un `needs.*.result` quand le runner est
#: perdu sans que le job ait conclu (run 50241077133 : job macOS `cancelled`
#: par l'API, runner vide, zéro étape). Non concluant pour une part non
#: requise, bloquant pour une famille Linux requise (#10781).
NON_CONCLUSIVE = ("abandoned", "cancelled", "timed_out", "startup_failure",
                  "stale", "action_required")

#: état d'une part
GREEN = "green"
RED = "red"
MISSING = "missing"
INCONCLUSIVE = "inconclusive"


class AgregatError(RuntimeError):
    """Lecture impossible ou publication refusée : l'agrégat ne se suppose
    pas vert."""


def _state(value) -> str:
    """La conclusion d'un job, normalisée (casse libre, valeur absente)."""
    return str(value or "").strip().lower()


def _flag(value) -> bool:
    """Un booléen de `needs.plan.outputs` (`true`/`false`, casse libre)."""
    return str(value or "").strip().lower() == "true"


def _json_list(text) -> list | None:
    """La liste de parts d'un plan (`[1, 2]`), ou None si elle est illisible."""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, list) else None


def _family_jobs(jobs, family: str) -> list:
    """Les jobs d'une famille (`psycopg 1/8`, `psql 1/16`) parmi les jobs lus.

    Appelée par `paquet.yml`, `tests.yml` est un workflow réutilisable : l'API
    préfixe le nom de chaque job appelé par celui du job appelant
    (`suite complète du paquet / psycopg 1/8`). On lit donc la feuille après
    le dernier ` / `, sans dépendre du préfixe."""
    prefix = family + " "
    return [job for job in (jobs or []) if isinstance(job, dict)
            and str(job.get("name", "")).rsplit(" / ", 1)[-1].startswith(prefix)]



def disk_infrastructure(job: dict, text: str) -> bool:
    """#5742 : ENOSPC prouvé, sans masquer un autre échec de la part.

    Lire le log entier ; un avertissement disque récupéré ne suffit pas.
    Chaque traceback négatif doit être un ENOSPC. Sans traceback, seuls le
    refus explicite du wrapper ou la mort du Worker en ENOSPC font preuve.
    """
    if job.get("conclusion") != "failure":
        return False
    steps = job.get("steps") or []
    if not any(re.match(r"^part \d+", step.get("name", ""))
               and step.get("status") in ("in_progress", "completed") for step in steps):
        return False
    if any(step.get("conclusion") == "failure"
           and not re.match(r"^part \d+", step.get("name", ""))
           for step in steps):
        return False
    text = re.sub(r"(?m)^\d{4}-\d\d-\d\dT\S+Z\s?", "", text)
    disk = re.compile(r"\[Errno 28\]|No space left on device", re.I)
    wrapper = "CI non concluante : marge disque insuffisante ou illisible" in text
    if (not (disk.search(text) or wrapper)
            or re.search(r"(?m)^not ok \d+|unexpected success|not raised|does not match", text, re.I)):
        return False
    headers = re.findall(r"(?m)^(?:ERROR|FAIL): .+", text)
    blocks = re.findall(r"(?ms)^(?:ERROR|FAIL): [^\n]*\n-{20,}\n(.*?)"
                        r"(?=^={20,}\n|^-{20,}\nRan |\Z)", text)
    if headers:
        # Un log interrompu au milieu d'un autre échec est une preuve incomplète.
        final_disk = re.compile(
            r"^(?:(?:OSError|IOError): (?:\[Errno 28\](?:\s|:|$)|No space left on device)"
            r"|System\.IO\.IOException:.*No space left on device)", re.I)
        def disk_block(block):
            # Garder l'indentation : le source d'un cadre n'est pas
            # l'exception externe. Son stderr peut lui-même citer un traceback.
            lines = [line for line in block.splitlines() if line.strip()]
            exceptions = [i for i, line in enumerate(lines)
                          if re.match(r"[\w.]+(?:Error|Exception):", line)]
            if not exceptions:
                return False
            final_index = exceptions[0]
            # Une cause disque directe peut être suivie d'une exception
            # enveloppante. S'arrêter dès celle-ci : ses lignes de message
            # ne doivent jamais remplacer son propre verdict.
            for index in exceptions[1:]:
                if re.match(r"AssertionError:", lines[final_index]):
                    break
                between = lines[final_index + 1:index]
                chained = any(line in (
                    "During handling of the above exception, another exception occurred:",
                    "The above exception was the direct cause of the following exception:")
                              for line in between)
                if not (chained or final_disk.search(lines[final_index])):
                    break
                final_index = index
            final = lines[final_index]
            message = "\n".join(lines[final_index:])
            # Seul un code de retour non nul comparé à zéro peut remonter
            # stderr ; les comparaisons de chaînes restent négatives.
            returncode = re.match(r"AssertionError: -?[1-9][0-9]* != 0 : (.+)$", final)
            if returncode and disk.search(message):
                return True
            if re.search(r"not found in| != |does not match|not raised", final, re.I):
                return False
            if final_disk.search(final):
                return True
            if re.match(r"AssertionError: git |(?:[\w.]+\.)?_ProvenanceError:", final):
                return bool(disk.search(message))
            if re.match(r"subprocess\.CalledProcessError:", final):
                # Preuve dans stderr ou la cause du même bloc, pas le source.
                return any(re.match(r"(?:OSError: \[Errno 28\]|(?:fatal|error):.*No space left on device)",
                                    line, re.I) for line in lines[:final_index])
            return False

        if len(blocks) != len(headers) or not all(disk_block(block) for block in blocks):
            return False
        statuses = collections.Counter(re.findall(
            r"(?m)^(test\S+)[^\n]* \.\.\. (?:ERROR|FAIL)\s*$", text))
        names = collections.Counter(header.split()[1] for header in headers)
        return all(count <= names[name] for name, count in statuses.items())
    if re.search(r"(?m)^test[^\n]* \.\.\. (?:ERROR|FAIL)\s*$|^FAILED \(", text):
        return False
    return (wrapper or bool(re.search(r"System\.IO\.IOException:[^\n]*No space left on device", text)))

def _job_stats(jobs, expected):
    """Les comptes d'une famille, ou None si ses jobs sont illisibles.

    `jobs` est la liste des jobs du run (`name`, `status`, `conclusion`),
    `expected` le nombre de parts du plan (les jobs jamais démarrés ne sont
    pas toujours listés). Une liste vide est une lecture valide : zéro part
    réussie, toutes les parts planifiées absentes. Tout job dont la
    conclusion n'est ni `success` ni non concluante (`cancelled`,
    `timed_out`…) est un échec individuel : une famille `cancelled` qui cache
    un `failure` ne doit jamais verdir (B2 de cx3/dev1). Une part planifiée
    absente de la lecture n'est pas une preuve non plus (B3 de cx2), et une
    part annulée ou expirée reste bloquante (prémisse de #128512, pilote
    25/10 01:55)."""
    if jobs is None:
        return None
    rows = [job for job in jobs if isinstance(job, dict)]
    infrastructure = [job for job in rows if job.get("infrastructure") == "disk-full"
                      and _state(job.get("conclusion")) == "failure"]
    conclusions = [_state(job.get("conclusion")) for job in rows
                   if job not in infrastructure]
    successes = sum(1 for value in conclusions if value == "success")
    failures = sum(1 for value in conclusions
                   if value != "success" and value not in NON_CONCLUSIVE)
    nonconclusive = sum(1 for value in conclusions if value in NON_CONCLUSIVE)
    planned = int(expected or 0)
    total = max(planned, len(rows))
    absent = max(0, planned - len(rows))
    return {"success": successes, "total": total, "failure": failures,
            "infrastructure": len(infrastructure),
            "absent": absent, "nonconclusive": nonconclusive}


def _classify_qualified(*, event, ref, plan, version, version_only, docs_only,
                        doc_readers, psycopg, psycopg_parts, psql, psql_parts,
                        platform_macos, fs_class, packet, head, tree,
                        preflight_n1=None, run="", landing="") -> dict:
    """#5729 : le push de main réutilise la suite complète du paquet.

    Vert seulement si la preuve est complète **et** qu'aucune part n'a été
    planifiée ni lancée : un plan en échec, une part lancée, une voie
    version/doc ou un événement qui n'est pas le push de main rougissent
    l'agrégat. La qualification est nommée dans le détail : jamais un vert
    muet.
    """
    problems = []
    if event != "push":
        problems.append("événement %s" % (event or "absent"))
    if _state(ref) != "refs/heads/main":
        problems.append("réf %s" % (_state(ref) or "absente"))
    if _state(plan) != "success":
        problems.append("plan %s" % (_state(plan) or "absent"))
    if _state(version) not in ("success", "skipped"):
        problems.append("version %s" % (_state(version) or "absente"))
    if _flag(version_only) or _flag(docs_only):
        problems.append("voie sans tests")
    for name, value in (("psycopg", psycopg), ("psql", psql),
                        ("doc-readers", doc_readers),
                        ("plateforme macOS", platform_macos),
                        ("autre système de fichiers", fs_class),
                        ("préflight N-1", preflight_n1)):
        if _state(value) not in ("skipped", ""):
            problems.append("%s %s (aucune part n'était due)"
                            % (name, _state(value) or "absent"))
    for name, value in (("psycopg", psycopg_parts), ("psql", psql_parts)):
        text = str(value or "").strip()
        if text not in ("", "0") and _json_list(text) != []:
            problems.append("%s : %s part(s) planifiée(s)" % (name, value))
    if not (isinstance(packet, str) and packet.isdigit() and int(packet) > 0):
        problems.append("paquet absent")
    if not SHA.fullmatch(head or "") or not SHA.fullmatch(tree or ""):
        problems.append("preuve d'arbre incomplète")
    # #10414 : les atterrissages de coupure tolérés sont nommés, jamais vagues
    landings = [x for x in str(landing or "").split(",") if x]
    if not all(SHA.fullmatch(x) for x in landings):
        problems.append("atterrissage illisible")
    if problems:
        return {"state": RED,
                "red": ["arbre qualifié : " + "; ".join(problems)],
                "missing": [], "consigned": [],
                "parts": [{"part": QUALIFIED_ROW, "result": "incohérent",
                           "status": RED, "parts": ""}]}
    return {"state": GREEN, "red": [], "missing": [], "consigned": [],
            "parts": [{"part": QUALIFIED_ROW, "result": "reuse",
                       "status": GREEN, "parts": ""}],
            "qualified": {"packet": int(packet), "head": head, "tree": tree,
                          "run": str(run or "").strip(),
                          "landing": landings}}


def _combine_psycopg(principal, deferred, deferred_parts) -> str:
    """#10682 : résultat de la famille psycopg quand sa matrice est coupée.

    `principal` est le résultat du job `psycopg` (parts immédiates),
    `deferred` celui de `psycopg-apres`, `deferred_parts` la liste des parts
    différées décidée par le plan. Sans parts différées (liste vide ou
    absente), le résultat est celui d'avant. Avec des parts différées, les
    deux jobs doivent être verts : un job différé sauté, annulé ou en échec
    rougit la famille (jamais de vert sur une part planifiée manquante).
    """
    parts = _json_list(str(deferred_parts or "").strip() or "[]")
    if not parts:
        return principal
    first = _state(principal)
    if first != "success":
        return principal
    second = _state(deferred)
    if second == "success":
        return principal
    return deferred if deferred else "skipped"


def classify(*, event, plan, version, version_only, docs_only, doc_readers,
             psycopg, psycopg_parts, psql, psql_parts,
             platform_macos=None, fs_class=None, preflight_n1=None,
             psycopg_jobs=None, psql_jobs=None, psql_full=False,
             ref="", qualified=False, qualified_packet="",
             qualified_head="", qualified_tree="", qualified_run="",
             qualified_landing="", psycopg_apres="",
             psycopg_apres_parts="") -> dict:
    """Classe l'agrégat sans réseau : `{state, red, missing, consigned, parts}`.

    `state` vaut `green` quand la preuve Linux est acquise (chaque famille
    planifiée garde au moins une part réussie), `red` sur un négatif ou une
    preuve absente. `red` liste les négatifs prouvés, `missing` les familles
    Linux planifiées sans aucune part réussie (et l'absence de toute part
    réussie), `consigned` les annulations des parts **non requises** (macOS,
    autre système de fichiers, dans l'ordre du workflow), `parts` le détail
    de chaque part exigée (pour le check publié).

    `psycopg_jobs` / `psql_jobs` sont les jobs du run lus par l'API : une
    part Linux planifiée annulée, expirée, absente ou en échec rougit la
    famille, même si les 15 autres ont réussi (15/16 = rouge, #128512).
    Sans jobs lisibles, une famille non concluante est une preuve absente
    (jamais un vert sur une lecture manquante).

    `psql_full` (#3749) : le nocturne psql (`psql-nocturne.yml`, entrée
    `psql-full` de tests.yml) ne planifie aucune part psycopg ; c'est le seul
    cas où une famille psycopg vide (`[]`) et sautée est légitime.

    `qualified` (#5729) : le push de main réutilise la qualification complète
    d'une tête de paquet au même arbre. Toutes les parts doivent alors être
    sautées, le plan vert et la preuve (paquet, tête, arbre) complète ; sinon
    l'agrégat rougit — cette voie ne couvre jamais une part qui a tourné."""
    red: list[str] = []
    missing: list[str] = []
    consigned: list[dict] = []
    parts: list[dict] = []

    def add(name: str, result, parts_text: str, *, skipped_ok: bool,
            required: bool, jobs=None, expected=None) -> None:
        value = _state(result)
        row = {"part": name, "result": value or "absent", "parts": parts_text}
        stats = _job_stats(jobs, expected) if required else None
        if (value in ("failure", *NON_CONCLUSIVE) and stats is not None
                and stats["infrastructure"]):
            row["success"] = stats["success"]
            detail = {"part": name + " (ENOSPC)", "result": "infrastructure",
                      "parts": str(stats["infrastructure"]), "status": INCONCLUSIVE}
            consigned.append(detail)
            if not (stats["failure"] or stats["absent"] or stats["nonconclusive"]):
                if stats["success"]:
                    row["status"] = INCONCLUSIVE
                else:
                    row["status"] = MISSING
                    missing.append("%s (ENOSPC, aucune part réussie, preuve absente)" % name)
                parts.append(row)
                return
            # Le vrai négatif à côté reste bloquant. Un manque de preuve ne
            # se transforme pas en négatif prouvé à cause de l'ENOSPC.
            if not stats["failure"]:
                row["status"] = MISSING
                missing.append("%s (ENOSPC et parts absentes/non concluantes)" % name)
                parts.append(row)
                return
        if value == "success":
            row["status"] = GREEN
        elif value in NON_CONCLUSIVE:
            stats = _job_stats(jobs, expected) if required else None
            if stats is not None:
                row["success"] = stats["success"]
            if not required:
                row["status"] = INCONCLUSIVE
                consigned.append(row)
            elif stats is None:
                # Jobs illisibles : jamais un vert sur une lecture manquante.
                row["status"] = MISSING
                missing.append("%s (%s, preuve absente : jobs du run "
                               "illisibles)" % (name, value))
            elif stats["failure"] or stats["absent"] or stats["nonconclusive"]:
                # B2/B3 et #128512 : un échec individuel, une part planifiée
                # absente, ou une part planifiée annulée/expirée restent
                # bloquants. Toutes les parts non concluantes et aucune
                # réussie = preuve absente (cas h-13).
                gaps = []
                if stats["failure"]:
                    gaps.append("%d/%d part(s) en échec"
                                % (stats["failure"], stats["total"]))
                if stats["absent"]:
                    gaps.append("%d/%d part(s) planifiée(s) absente(s)"
                                % (stats["absent"], stats["total"]))
                if stats["nonconclusive"]:
                    gaps.append("%d/%d part(s) annulée(s) ou non concluante(s)"
                                % (stats["nonconclusive"], stats["total"]))
                if (stats["success"] == 0 and not stats["failure"]
                        and not stats["absent"]):
                    row["status"] = MISSING
                    missing.append("%s (%s, 0/%d part(s) réussie(s), preuve "
                                   "absente)" % (name, value, stats["total"]))
                else:
                    row["status"] = RED
                    red.append("%s (%s, famille %s)"
                               % (name, ", ".join(gaps), value))
            else:
                # Toutes les parts lues sont vertes, mais la famille ne
                # conclut pas (run annulé après les parts) : pas un vert.
                row["status"] = RED
                red.append("%s (%s, famille non concluante malgré %d/%d "
                           "part(s) verte(s))"
                           % (name, value, stats["success"], stats["total"]))
        elif value == "skipped" and skipped_ok:
            # un saut prévu par le plan n'a rien à consigner
            row["status"] = GREEN
        else:
            row["status"] = RED
            detail = value or "absent"
            if value == "skipped" and parts_text:
                detail = "skipped, parts %s" % parts_text
            red.append("%s (%s)" % (name, detail))
        parts.append(row)

    event = _state(event)
    if _flag(qualified):
        #: #5729 : la preuve d'arbre qualifié remplace les parts, elle ne les
        #: complète pas. Le classifieur vérifie que rien n'a été planifié ni
        #: lancé, et que la preuve elle-même est complète.
        return _classify_qualified(
            event=event, ref=ref, plan=plan, version=version,
            version_only=version_only, docs_only=docs_only,
            doc_readers=doc_readers, psycopg=psycopg,
            psycopg_parts=psycopg_parts, psql=psql, psql_parts=psql_parts,
            platform_macos=platform_macos, fs_class=fs_class,
            preflight_n1=preflight_n1, packet=qualified_packet, head=qualified_head,
            tree=qualified_tree, run=qualified_run, landing=qualified_landing)
    plan_state = _state(plan)
    if plan_state != "success":
        red.append("plan (%s)" % (plan_state or "absent"))
    version_state = _state(version)
    if event == "pull_request":
        if version_state != "success":
            red.append("version (%s)" % (version_state or "absent"))
    elif version_state not in ("success", "skipped"):
        red.append("version (%s)" % (version_state or "absent"))
    if event == "pull_request":
        # #1343 : une demande de gel ne prend jamais les voies version seule
        # (L157) ou documentation seule (L161a) — un `tests` vert sans tests.
        if _flag(version_only):
            red.append("version_only (voie interdite sur une demande de gel)")
        if _flag(docs_only):
            red.append("docs_only (voie interdite sur une demande de gel)")

    # L157 : une PR qui ne change que le numéro de version a déjà été validée
    # sur main ; aucune part ne tourne. L161a : ses lecteurs déclarés seulement.
    if _flag(version_only) and not red:
        return {"state": GREEN, "red": [], "missing": [], "consigned": [],
                "parts": []}
    if _flag(docs_only):
        readers = _state(doc_readers)
        if readers != "success":
            red.append("doc-readers (%s)" % (readers or "absent"))
        if not red:
            return {"state": GREEN, "red": [], "missing": [], "consigned": [],
                    "parts": []}

    # #3449 : psycopg est toujours planifiée (les voies version/doc sont
    # sorties plus haut) ; un job sauté, absent ou sans part réussie y est un
    # manque. psql n'est requise que si le plan sélectionne des parts : une
    # liste explicitement vide (`[]`) est son seul saut légitime. #3749 : le
    # nocturne psql est la seule exception côté psycopg, et seulement avec une
    # liste explicitement vide.
    psycopg_expected = len(_json_list(psycopg_parts) or [])
    psql_expected = len(_json_list(psql_parts) or [])
    psycopg_off = _flag(psql_full) and _json_list(psycopg_parts) == []
    #: #10682 : les parts psycopg différées derrière la porte de conclusion
    #: (`psycopg_apres`, psycopg-apres) font partie de la famille psycopg.
    psycopg_result = _combine_psycopg(psycopg, psycopg_apres,
                                      psycopg_apres_parts)
    add("psycopg", psycopg_result, str(psycopg_parts or "").strip(),
        skipped_ok=psycopg_off, required=not psycopg_off,
        jobs=psycopg_jobs, expected=psycopg_expected)
    add("psql", psql, str(psql_parts or "").strip(),
        skipped_ok=(_json_list(psql_parts) == []),
        required=(_json_list(psql_parts) != []),
        jobs=psql_jobs, expected=psql_expected)
    if platform_macos is not None:
        # L68b (#3026) : le job court macOS entre dans les needs de `tests` ;
        # son annulation reste une annulation interne : la preuve Linux suffit
        # (#3449).
        add("plateforme macOS", platform_macos, "", skipped_ok=False,
            required=False)
    if fs_class is not None:
        # #748 : la part « autre système de fichiers » ne tourne qu'à la
        # release (ou à la main) ; sautée ailleurs, elle n'a rien à prouver.
        add("autre système de fichiers", fs_class, "", skipped_ok=True,
            required=False)
    if preflight_n1 is not None:
        # #5947 : le préflight de vm.sh contre le CLI de la release
        # précédente. Un rouge est un négatif ; une annulation se consigne
        # (§3) ; sauté, il n'avait rien à prouver (voie sans code, arbre
        # qualifié).
        add("préflight N-1", preflight_n1, "", skipped_ok=True, required=False)

    # Décision #128512 : « agrégat requis jamais conclu = preuve absente, donc
    # bloquant ». #3449 : une famille Linux sans part réussie est déjà une
    # preuve absente ci-dessus ; ici on ferme le cas où **aucune** part due
    # n'a réussi (toutes annulées ou sautées), y compris si seules des parts
    # non requises ont conclu — #940 reste fermé (jamais de tests SUCCESS
    # sans test).
    if parts and not any(
            (row["status"] == GREEN and row["result"] == "success")
            or row.get("success", 0) > 0 for row in parts):
        missing.append("aucune part n'a conclu (preuve absente)")

    return {"state": RED if red or missing else GREEN, "red": red,
            "missing": missing, "consigned": consigned, "parts": parts}


def _summary(event: str, parts: list[dict], result: dict) -> str:
    lines = ["Agrégat requis **tests** — événement : %s." % (event or "?")]

    def display(row: dict) -> str:
        suffix = " (parts %s)" % row["parts"] if row.get("parts") else ""
        return "- %s : %s%s" % (row["part"], row["result"], suffix)

    lines += [display(row) for row in parts]
    if result.get("qualified"):
        proof = result["qualified"]
        lines.append("")
        if proof.get("landing"):
            # #10414 : §12, seuls des atterrissages de coupure séparent les arbres
            same = ("ne diffère de celui de la tête `%s` du paquet #%d que par "
                    "les atterrissages de coupure %s (version, notes, roadmap)"
                    % (proof["head"], proof["packet"],
                       ", ".join("`%s`" % x for x in proof["landing"])))
        else:
            same = ("est identique à celui de la tête `%s` du paquet #%d"
                    % (proof["head"], proof["packet"]))
        run = (" (run %s)" % proof["run"]) if proof.get("run") else ""
        lines.append("Aucune part relancée (lot #5729) : l'arbre `%s` du commit "
                     "poussé %s, dont le check `tests` et le run `tests.yml`%s "
                     "sont verts ; la qualification complète est réutilisée."
                     % (proof["tree"], same, run))
    if result["consigned"]:
        lines.append("")
        lines.append("Non concluant (non bloquant, canon §3 ; lot de correction "
                     "ouvert par fire/radar) : %s."
                     % ", ".join(row["part"] for row in result["consigned"]))
    if result["missing"]:
        lines.append("")
        lines.append("Preuve absente (bloquant, décision #128512, #3449) : %s."
                     % ", ".join(result["missing"]))
    if result["red"]:
        lines.append("")
        lines.append("Négatif prouvé (bloquant) : %s." % ", ".join(result["red"]))
    return "\n".join(lines)


class GitHub:
    """La publication du check de détail, avec le jeton du job (aucun `gh`)."""

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.jeton = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or ""
        self.depot = env.get("GITHUB_REPOSITORY", "")
        self.tete = env.get("AMEESH_CI_TETE") or env.get("GITHUB_SHA", "")
        self.api = env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
        self.execution = env.get("GITHUB_RUN_ID", "")
        self.tentative = env.get("GITHUB_RUN_ATTEMPT", "")
        self.serveur = env.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")

    def ready(self) -> bool:
        return bool(self.jeton and self.depot and self.tete)

    def jobs(self, run_id) -> list[dict]:
        """Les jobs du run (parts comprises), lus par l'API Actions.

        `actions: read` est accordé au job `tests` ; une lecture impossible ou
        tronquée lève `AgregatError` — le classifieur retombe alors sur une
        preuve absente pour une famille annulée, jamais un vert muet."""
        if not self.ready():
            raise AgregatError("no token, repository or head: the run jobs "
                              "cannot be read")
        if not str(run_id).isdigit() or int(run_id) <= 0:
            raise AgregatError("run jobs: invalid run id %r" % (run_id,))
        request = urllib.request.Request(
            "%s/repos/%s/actions/runs/%s/jobs?per_page=100&filter=latest"
            % (self.api, self.depot, int(run_id)),
            headers={"Authorization": "Bearer %s" % self.jeton,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                body = json.loads(response.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise AgregatError("run jobs: HTTP %d %s" % (exc.code, detail)) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise AgregatError("run jobs: %s" % exc) from exc
        if (not isinstance(body, dict)
                or type(body.get("total_count")) is not int
                or not isinstance(body.get("jobs"), list)
                or body["total_count"] != len(body["jobs"])
                or body["total_count"] >= 100):
            raise AgregatError("run jobs: malformed, truncated or wrong response")
        rows = []
        for job in body["jobs"]:
            if (not isinstance(job, dict) or not isinstance(job.get("name"), str)
                    or not job["name"]):
                raise AgregatError("run jobs: invalid job")
            row = {"name": job["name"], "status": job.get("status") or "",
                   "conclusion": job.get("conclusion") or ""}
            if (job.get("id") and job.get("conclusion") == "failure"
                    and (_family_jobs([job], "psycopg") or _family_jobs([job], "psql"))):
                try:
                    if disk_infrastructure(job, self.job_log(job["id"])):
                        row["infrastructure"] = "disk-full"
                except (OSError, ValueError, AgregatError) as exc:
                    print("ci-agregat : preuve disque illisible pour %s : %s"
                          % (job["name"], exc), file=sys.stderr)
            rows.append(row)
        return rows

    def job_log(self, job_id) -> str:
        """Log complet borné à 8 Mio ; jamais de jeton sur l'URL signée.

        Au plus 24 parts Linux, deux lectures de 5 s au pire par part : le
        budget reste dans les 5 min du job. Une troncature n'est pas une preuve.
        """
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        request = urllib.request.Request(
            "%s/repos/%s/actions/jobs/%d/logs" % (self.api, self.depot, int(job_id)),
            headers={"Authorization": "Bearer %s" % self.jeton,
                     "Accept": "application/vnd.github+json"})
        try:
            response = urllib.request.build_opener(NoRedirect()).open(request, timeout=5)
        except urllib.error.HTTPError as exc:
            if exc.code != 302:
                raise AgregatError("job log: HTTP %d" % exc.code) from exc
            location = exc.headers.get("Location", "")
            parsed = urllib.parse.urlsplit(location)
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
                raise AgregatError("job log: invalid redirect") from exc
            response = urllib.request.urlopen(location, timeout=5)  # aucun en-tête Authorization
        with response:
            data = response.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise AgregatError("job log: truncated, no disk evidence")
        return data.decode("utf-8", "replace")

    def create(self, name: str, conclusion: str, title: str, summary: str) -> int:
        """Publie le check de détail sur la tête poussée ; l'identifiant rendu."""
        if not self.ready():
            raise AgregatError("no token, repository or head: the detail check "
                              "cannot be published")
        payload = {"name": name, "head_sha": self.tete, "status": "completed",
                   "conclusion": conclusion,
                   "output": {"title": title[:255], "summary": summary[:60000]}}
        if self.execution:
            payload["details_url"] = "%s/%s/actions/runs/%s" % (
                self.serveur, self.depot, self.execution)
            payload["external_id"] = "ameesh-ci-agregat/%s/%s" % (
                self.execution, self.tentative or "1")
        request = urllib.request.Request(
            "%s/repos/%s/check-runs" % (self.api, self.depot),
            data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Authorization": "Bearer %s" % self.jeton,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                body = json.loads(response.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise AgregatError("check-runs: HTTP %d %s" % (exc.code, detail)) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise AgregatError("check-runs: %s" % exc) from exc
        if not isinstance(body, dict) or not isinstance(body.get("id"), int):
            raise AgregatError("check-runs: unreadable response")
        return body["id"]


def _parse(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="bilan des parts de l'agrégat requis « tests » "
                    "(#3251, #3449)")
    parser.add_argument("--event", default="")
    parser.add_argument("--plan", default="")
    parser.add_argument("--version", default="")
    parser.add_argument("--version-only", default="false")
    parser.add_argument("--docs-only", default="false")
    parser.add_argument("--doc-readers", default="")
    parser.add_argument("--psycopg", default="")
    parser.add_argument("--psycopg-parts", default="")
    parser.add_argument("--psycopg-apres", default="",
                        help="#10682 : résultat du job psycopg-apres "
                             "(parts psycopg différées derrière la porte)")
    parser.add_argument("--psycopg-apres-parts", default="",
                        help="#10682 : liste des parts psycopg différées "
                             "(sortie psycopg_apres du plan)")
    parser.add_argument("--psql", default="")
    parser.add_argument("--psql-parts", default="")
    parser.add_argument("--psql-full", default="false",
                        help="nocturne psql (#3749) : psycopg sans part admise")
    parser.add_argument("--plateforme-macos", dest="platform_macos", default=None)
    parser.add_argument("--autre-fs", dest="fs_class", default=None)
    parser.add_argument("--preflight-n1", dest="preflight_n1", default=None)
    parser.add_argument("--ref", default="", help="github.ref du run")
    parser.add_argument("--qualified", default="false",
                        help="true: le push main réutilise l'arbre qualifié du "
                             "paquet (#5729)")
    parser.add_argument("--qualified-packet", default="")
    parser.add_argument("--qualified-head", default="")
    parser.add_argument("--qualified-tree", default="")
    parser.add_argument("--qualified-run", default="")
    parser.add_argument("--qualified-landing", default="",
                        help="atterrissages de coupure tolérés (#10414)")
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""),
                        help="run dont lire les jobs (défaut : GITHUB_RUN_ID)")
    parser.add_argument("--publish", action="store_true",
                        help="publier le check de détail sur la tête poussée")
    return parser.parse_args(argv)


def main(argv=None, gh=None, jobs=None) -> int:
    args = _parse(argv)
    if jobs is None and args.run_id:
        try:
            jobs = (gh or GitHub()).jobs(args.run_id)
        except AgregatError as exc:
            print("ci-agregat : jobs du run illisibles : %s" % exc, file=sys.stderr)
    psycopg_jobs = _family_jobs(jobs, "psycopg") if jobs is not None else None
    psql_jobs = _family_jobs(jobs, "psql") if jobs is not None else None
    try:
        result = classify(
            event=args.event, plan=args.plan, version=args.version,
            version_only=args.version_only, docs_only=args.docs_only,
            doc_readers=args.doc_readers,
            psycopg=args.psycopg, psycopg_parts=args.psycopg_parts,
            psycopg_apres=args.psycopg_apres,
            psycopg_apres_parts=args.psycopg_apres_parts,
            psql=args.psql, psql_parts=args.psql_parts,
            platform_macos=args.platform_macos, fs_class=args.fs_class,
            preflight_n1=args.preflight_n1, psycopg_jobs=psycopg_jobs, psql_jobs=psql_jobs,
            psql_full=args.psql_full, ref=args.ref,
            qualified=args.qualified,
            qualified_packet=args.qualified_packet,
            qualified_head=args.qualified_head,
            qualified_tree=args.qualified_tree,
            qualified_run=args.qualified_run,
            qualified_landing=args.qualified_landing)
    except (TypeError, ValueError) as exc:  # pragma: no cover - garde-fou
        print("ci-agregat : %s" % exc, file=sys.stderr)
        return 2

    for row in result["parts"]:
        suffix = " (parts %s)" % row["parts"] if row.get("parts") else ""
        print("%-24s: %s%s" % (row["part"], row["result"], suffix))
    for gap in result["missing"]:
        print("::error title=tests : preuve absente::%s" % gap)
    for gap in result["red"]:
        print("::error title=tests : négatif prouvé::%s" % gap)
    for row in result["consigned"]:
        print("::warning title=tests : part non concluante::%s a été %s%s ; "
              "consignée, non bloquante (canon §3, décision #128512)."
              % (row["part"], row["result"],
                 " (parts %s)" % row["parts"] if row.get("parts") else ""))

    conclusion = ("failure" if result["state"] == RED
                  else "neutral" if result["consigned"] else "success")
    if result["state"] == RED:
        title = ("tests : preuve absente" if result["missing"]
                 else "tests : négatif prouvé")
    elif result.get("qualified"):
        title = "tests : arbre qualifié (paquet #%d)" % (
            result["qualified"]["packet"],)
    elif result["consigned"]:
        title = "tests : %d part(s) non concluante(s)" % len(result["consigned"])
    else:
        title = "tests : toutes les parts ont conclu"
    summary = _summary(args.event, result["parts"], result)

    if args.publish:
        try:
            (gh or GitHub()).create(DETAIL_CHECK, conclusion, title, summary)
        except AgregatError as exc:
            print("ci-agregat : %s" % exc, file=sys.stderr)
            # Une annulation qui ne peut pas être consignée ne verdit jamais :
            # ce serait rouvrir #940 (un `tests` SUCCESS muet). Un vert complet
            # reste vert (une PR de fourche n'a pas `checks: write`).
            if result["consigned"] or result["state"] == RED:
                return 2
            print("::warning title=tests : détail non publié::%s" % exc)
    return 0 if result["state"] == GREEN else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
