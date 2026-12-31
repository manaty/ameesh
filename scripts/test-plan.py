#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Test plan from the measured test → code map (L161f).

    scripts/test-plan.py plan --out plan.json [--map carte.json.gz] [--event EVENT]
                              [--base SHA] [--ref REF]
                              [--base-ref B] [--head-ref H] [--mode auto|lot|full]
                              [--psql-full true|false] [--github-output F] [--summary F] [--annotations]
    scripts/test-plan.py leaks plan.json FLUX.jsonl [FLUX.jsonl…] [--out leaks.json]
                               [--summary F]
    scripts/test-plan.py tally leaks.json [leaks.json…]
    scripts/test-plan.py couverture [--repo OWNER/REPO] [--ref REFS] [--sha SHA]
                                    [--api URL] [--github-output F] [--summary F]

`plan` runs once per CI run (job `plan` of .github/workflows/tests.yml) and
decides, for every test module, its class and the parts it runs in; every
part then reads the same `plan.json` (`scripts/test-parts.py run --plan`),
so the split never differs between parts.

**Classes** (docs/design/etudes/l161-tests-par-impact.md, section 2):

* P0 — the test module itself changed, or it is unknown to the map (new);
* P1 — impacted, from the map (`scripts/map.py`): a changed or removed
  code block it executed, a data file it read, a directory it listed (file
  added or removed there), a table touched by a new migration; plus the
  "always" list (`tests/parts/toujours.txt`) when a migration, `db.py` or
  `deploy/sql/` changes;
* P2 — failed under measure in the last 7 days (map history);
* P3 — the rest.

**Lot branches: impacted + contract (L1211, canon §3).** On a pull request
whose source and target are lot branches, only the impacted modules (P0, P1)
and the contract list (`tests/parts/toujours.txt`: droits, rôles, migrations,
objets globaux du cluster) run; any doubt — no map, an unusable or unsure
selection, a changed block without a test, test infrastructure, a removed file
outside documentation, an empty contract list — gives the full suite
(`lot_selection`). A **stale** map (older than 48 h) is no longer such a
doubt (#3450): it still judges the branch's own diff (base → head), so the
lot keeps impacted + contract instead of paying the full suite that starves
the measurement and keeps the map stale. The full suite stays on `main`,
`release/**`, the package integration branch and the full CI request. On
`main` every module runs, P0 and P1 first, then P2, then P3: the phase 1
order. A lot branch runs one part per driver, and one more per
`PR_TARGET_PART_S` of estimate, instead of the full matrix. Its parts are
raised under the job cap, up to `LOT_PARTS_MAX` (beyond `PARTS`: a part waits
for a runner rather than being cut); when no count up to that ceiling can bound
the heaviest part (an indivisible module above the target, or the ceiling
reached), the plan is refused instead of launching a part that would be cut at
its deadline (#10243).

**Lot CI requested at freeze (#1343).** `--mode lot` is the `ci-lot-<sha>`
request of a frozen lot (canon §3: review first, one CI on the frozen head,
posed as a `pull_request: labeled` label). It runs the same impacted +
contract selection, with the same doubt-falls-back-to-full rule, and it never
takes the version-only (L157) or documentation-only (L161a) lane, so a green
required check on the frozen head always means tests ran. `--mode full` is the
`ci-full-<sha>` request (release, package, explicit full): the whole suite,
both drivers, and no lane that skips the tests either.

**Release pull requests keep the full suite (canon §3).** A pull request
whose source or target is `release/**` or the package integration branch
(§12) is a release PR: like the `push` to those branches, it runs the full
suite (`PARTS` in full), with no version-only or documentation-only fast
lane and never the impacted selection of a lot — the branch context comes
from the workflow (`--base-ref`, `--head-ref`, L1211). The same holds for
the fallback plan, so an unreadable map never narrows a release to a lot's
selection. Only the full suite prepares the merge of a release.

**The full suite is psycopg; psql runs its pilot list (#3749).** Owner rule
of 26/10 (canon home#184): a full suite in ten minutes of wall time at most.
Outside a lot, psql no longer replays the whole suite: it runs the pilot list
(`tests/parts/pilote-psql.txt`: the database layer, migrations, storage and
what is proper to a driver) plus the whole contract list
(`tests/parts/toujours.txt`), in the full-suite part count; psycopg runs the
whole suite. The whole suite under psql runs at night
(`.github/workflows/psql-nocturne.yml`, `--psql-full true`): psql only, every
module, no psycopg part — psycopg already ran it on every push to `main`.
#8291: the night run sizes its psql parts under the job timeout (16 at
least, more while the heaviest part, weighed by `psql_full`, does not fit).
#8292: that count is bounded by the 06Z admission window, not by the job
timeout alone: four parallel admissions and five 60-minute waves from the
01:47Z dispatch to the 06:00Z gate give 20 parts at most, not 32.

**Documentation-only** (L161a): a pull request whose whole diff is
documentation, and a push to `main` whose whole pushed range (`--base`,
`github.event.before`, to the new head) is documentation, runs only its
declared readers (`tests/parts/lecteurs-doc.txt`, plus the impacted ones)
and skips the parts. A push to any other ref keeps the full suite (release
branches in particular); so do a branch created by the push, a rewritten
history and any event but `pull_request` and `push` on `main`. A pushed
version number never takes the lane: L157 is a pull-request rule.

**The full suite is the fallback.** The changed files are taken from the
map commit to HEAD, not from the merge base: whatever changed on main since
the map counts as changed, so the selection widens, never narrows. On a
**stale** map (older than 48 h) a lot judges its own range instead (merge base
to head): changes already merged on main passed their full suite, and judging
them again through an old map would make every lot unsure and run the full
suite — the loop #3450 breaks. Map missing, unreadable, not an ancestor of
HEAD, or built on unreadable measure artefacts (`measure.artefacts_incomplets`,
#1690/#1716): the order falls back to the textual heuristic of L161b (`--base`,
`HEAD^1` by default) and the plan is marked unsure. A file the map cannot
judge (Python outside `src/ameesh`, a non-documentation file no test reads, a
syntax error) uses the textual heuristic for that file and marks the plan
unsure; test infrastructure (`tests/support.py`, `tests/fakebin/`, the CI
scripts, `.github/`, `pyproject.toml` beyond its version line) marks it unsure
too, unless the target already changed it since the map and the branch does
not change it itself (the merge base with the target to the head): the target's
own full suite validated that change, and a late map must never send every
lot branch back to the full suite (#1314). The branch's own change to the
foundation still marks the plan unsure, and the version-only exemption of
`pyproject.toml` (L157) is judged on that own range.
A file removed outside documentation marks it unsure as well: the map knows
the readers it measured, never the ones it cannot see (an import by a
computed name, a config read by the code).

**A block without a measure does not force the full suite** (#1339). A new
block (a file the map does not know, a function or a class it has never
seen) and a changed block no test executes are covered as soon as a test is
*proven* to load their file: the modules the map measured on it, or — when
none has executed it — the tests the *guaranteed* import graph reaches
(`src/ameesh/**` and `tests/**` at HEAD; a test that imports a changed
module which imports the new file counts, through that module's measured
importers; only the imports the module body executes itself count). Every
test that *may* load the file joins the selection too, the complete import
graph's lazy and conditional imports included: a new block has no measured
caller, and a test can reach it by a computed name (`dir()` then `getattr`)
as soon as it has loaded the file. The selection falls back to the full
suite when no test is proven to load such a file: a dynamic import
(`importlib.import_module`) leaves no static edge, an import under `if
TYPE_CHECKING:` never runs at runtime, a lazy, conditional or `with`-guarded
import is only a candidate, and a from-import proves the module it names,
never a member as a file (`from ameesh import new_feature` loads nothing
when the package `__init__` binds `new_feature = object()`; `import
ameesh.new_feature` and `from ameesh.new_feature import x` keep the proof) —
none of them certifies that a test loads the file, so the full suite stays
(`phase2_why` names it).

Any error while reading the map gives the fallback plan, never a failure.

**Changed lines without a test**: an existing block whose fingerprint
changed since the branch's base and that no test executes is listed in the
plan, in the job summary, and as a GitHub annotation on the PR diff
(`--annotations`). A block the target changed after the map, but that the
branch leaves as it is, has the same fingerprint at the base and at HEAD and
is not listed (#1909); the selection still judges it changed since the map,
so its importers keep running. When the branch's own range cannot be read,
the listing stays conservative.

**Provisional green**: each part writes a `impacted` event to its stream
once its P0 and P1 modules are done (`scripts/test-parts.py`); when every
part says `green`, P0 and P1 passed. It is a signal for the agent, never a
merge condition (`tests` stays the required check).

**Leaks** (`leaks`): a failure of a module the map did not select (P2 or
P3). `leaks` reads the plan and the part streams of a run and writes one
record (`ameesh-test-leaks/1`), kept as the `leaks` artifact; `tally`
aggregates records for the two-week review (L161i): phase 2 requires fewer
than 1 leak per 50 PRs.

**Coverage of a package push** (`couverture`, canon §12). A package
integration branch pushed while its PR is open used to launch two full
suites — the `push integration/**` run and the `pull_request` run of
tests.yml — both carrying the required `tests` check on the same head; the
cancelled one left its aggregate red (incident #1342, PR #1050). tests.yml
no longer triggers on `push integration/**`; the gate
`.github/workflows/paquet.yml` reads the branch's open pull requests (GitHub
API, read-only) and asks this command whether one carries exactly the pushed
head (`head.sha == github.sha`, base `main`, `release/**` or
`integration/**`). If so, the suite is already carried by that PR's
`pull_request` run and the gate calls nothing; otherwise — no PR, another
head, a base outside tests.yml's scope, unreadable API, incomplete context —
it calls tests.yml (`workflow_call`) so a push without a PR keeps its full
suite. The decision never reads a run: no success is inferred from another
run's existence, and the fallback is always "the suite runs".
"""
from __future__ import annotations

import argparse
import ast
import builtins
import collections
import datetime
import importlib.util
import io
import json
import math
import os
import pathlib
import re
import statistics
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
PLAN_SCHEMA = "ameesh-test-plan/1"
LEAKS_SCHEMA = "ameesh-test-leaks/1"
ALWAYS_FILE = REPO / "tests" / "parts" / "toujours.txt"
PILOT_FILE = REPO / "tests" / "parts" / "pilote-psql.txt"

#: #3954 : les contrats transverses (module → fichiers lus) sont du code du
#: dépôt, versionné avec la sélection ; la déclaration voyage avec l'arbre du
#: candidat, comme le sélecteur lui-même.
sys.path.insert(0, str(REPO / "src"))
from ameesh import transverse_contracts, contract_plan  # noqa: E402

#: une carte plus vieille est « périmée » (#3343/#3344) : un lot la garde pour
#: juger son propre diff (#3450), la voie documentation et la prévalidation
#: exigent mieux ; l'alerte `map_stale` se lève à ce seuil.
MAX_AGE_H = 48
#: phase 2 (sélection réduite hors lot périmé) exige une carte plus fraîche
PHASE2_MAX_AGE_H = 24
#: failures under measure younger than this make a module P2
RECENT_FAILURE_DAYS = 7
#: parts per driver (pull request, other events). Le pilote psql d'une PR est
#: en trois parts depuis #947 : sur les runners auto-hébergés, huit jobs se
#: partagent un hôte, la part unique pesait 21,7-26,6 min au repos (médiane
#: 24,5) pour un plafond de 30 min et l'atteignait dès que la flotte était
#: saturée (24/24 runners) ; trois parts pèsent ~8 min chacune, ce qui tient au
#: ralentissement mesuré de 2,5-3x. psycopg : quatre parts pour une demande de
#: lot (L1211), six pour la suite complète depuis #2292. Mesure sur les cinq
#: derniers paquets (h-0500 à h-1900) : à quatre parts, 14,3-30,5 min sous
#: saturation, et les parts 4/4 de h-1800 puis 1/4 de h-1900 ont été coupées au
#: plafond de 30 min sans test en échec ; six parts visent ~15-20 min, sous le
#: plafond relevé à 45 min (aligné sur « autre système de fichiers »).
#: La suite psql complète passe à neuf parts (#1692) : sur le run
#: 38736559499 attempt 2, les six parts ont pesé 26-45,5 min sous saturation
#: (2/6 annulée au plafond de 45 min alors qu'elle passait encore des tests),
#: soit ≥ 227 min de travail au total ; neuf parts visent ~30 min au pire
#: mesuré, huit en laisseraient ~34.
#:
#: #1476 (18/10) : la cible est 15 min bout en bout. Mesure du run de paquet
#: 39085758208 (h-2300, 6 psycopg / 9 psql, pool de 24 runners, 457 modules) :
#: 51,7 min, parts psql de 15,8 à 36,5 min, psycopg de 11,4 à 20,5 min ; le
#: travail mesuré est 201 min psql + 90 min psycopg. À 16 + 8 parts, les 24
#: jobs occupent les 24 runners et la part la plus lente vise ~13-15 min, d'où
#: PARTS : psycopg de 6 à 8 (part la plus lente 21,1 min à 6), psql de 9 à 16
#: (36,5 min à 9). Le découpage suit les durées mesurées du run (flux), pas une
#: hypothèse : tests/parts/durees.json est rafraîchi par ces mesures et la
#: carte complète ses trous (weights()).
#: L1211 : ces nombres sont des plafonds. Une branche de lot ne lance que les
#: impactés et le contrat : une part par pilote suffit, et une part de plus par
#: PR_TARGET_PART_S d'estimation, sans jamais dépasser le plafond.
#:
#: #6880 (11/11) : la flotte est à 8 vCPU par hôte (24 vCPU pour les 24
#: runners) alors que le découpage 16 psql + 8 psycopg avait été calibré sur
#: 16 vCPU par hôte (48 vCPU). Mesure du paquet h-11 (run 43004377795, 29,3 min,
#: 24 parts, 2 à 4 processus par part) : travail mesuré ~36 700 s, plancher
#: ~25,5 min à 24 vCPU ; les parts psycopg pèsent 2 024-2 710 s de charge
#: contre 359-2 557 s pour psql, et une part psycopg de plus sur un hôte le
#: ralentit de 1,2 à 1,9x (h-09 : ci-2 225 min de jobs contre ci-1 121 min).
#: À 12 parts psycopg (~1 423 s) contre 16 psql (~1 227 s), les parts ont des
#: poids comparables : la répartition par hôte (8 jobs chacun) redevient
#: équilibrée même si le planificateur place les parts psycopg en premier, et
#: la simulation sur les charges de h-11 ramène le mur médian de 28,6 à
#: 26,5 min (p80 31,3 → 27,2, max 38,5 → 29,0). psql restait à 16 : sa part
#: nocturne complète garde son découpage (#6437, #1692), que
#: `PSQL_FULL_PARTS_MIN` fixe désormais à part.
#:
#: #8436 (28/11) : le canon §6 demande une CI sous 30 min ; 26 runs de paquet
#: des 24 h mesurent p50 38,0 min, p80 46,1, p90 48,3, max 49,8. Deux causes,
#: toutes deux au découpage. 28 jobs (16 psql + 12 psycopg) pour 24 runners :
#: quatre parts attendent un runner jusqu'à 24 min. Et des durées périmées
#: (table du 26/10) : les parts psql mesurées vont de 854 à 5 788 s de tests
#: (×6,8) et les psycopg de 4 023 à 6 855 s (×1,7) quand le plan les croyait
#: égales. Table rafraîchie sur la médiane de 4 ci-full ; le découpage psql
#: lit cette mesure comme celui de psycopg (#7590) ; 12 + 12 = 24 parts,
#: exactement le pool. Charges simulées : 5 098 s psycopg et 5 230 s psql au
#: plus lourd, soit ~21-22 min de tests par part à 4 processus et un mur
#: attendu ~26-27 min avec la mise en route. À confirmer sur les premiers
#: paquets.
#:
#: #10060 (08/12) : le paquet h-11 (run 48130871801) dure 32 min 46 s, la
#: part psql 5/12 31 min 34 s ; la cible §6 manque de 2,8 min. La cause n'est
#: pas le nombre de parts : les estimations psql de la table du 05/12 avaient
#: dérivé (test_1467_train_runner, alourdi par #10048 : 1 602 s dans la table
#: contre 4 057 s mesurées ; test_789 : 6 671 contre 4 380). 13 psql + 11
#: psycopg est écarté : les 24 places donnent alors 4 + 4 à ci-1, 5 psql + 3
#: psycopg à ci-3 et 4 + 4 à ci-2 ; les parts psycopg coûtant ~1,5 fois plus
#: de mur par seconde estimée que les psql, ci-3 devient le mur par psycopg.
#: `PARTS` reste 12 + 12 ; `psql` est remesuré sur le run (tests/parts/
#: durees.json).
#:
#: #10064 (08/12) : le 0,95 de #10060 était faux. Son quotient « secondes de
#: tests / mur » (24,4 / 23,8 / 23,9) ne mesure pas la vitesse : les tests
#: ralentissent avec l'hôte, le quotient s'annule ; et ce run tournait déjà à
#: 0,5, ci-2 y recevait des parts plus légères. Le paquet h-13 (run
#: 48159552730, 24 parts vertes) le montre à 0,95 : les parts de ci-2 (5 094 s
#: psql et 3 002 s psycopg estimées contre 5 362 et 3 160, soit 5 % de moins)
#: durent 31,8-38,1 min contre 16,8-25,8. ci-2 est sur un EPYC 7401P (PSI cpu
#: 75,5 %) quand ci-1/ci-3 sont sur 7402P (67,0 et 48,2 %) : vitesse relative
#: 0,5, valeur de #10055 confirmée par h-13, que `tests/parts/hotes.json`
#: reprend. La part psql 5/12 de ci-3, 31,6 min au h-11, dure 22,1 min dans
#: h-13 avec la table remesurée. Critère inchangé : deux paquets consécutifs
#: sous 30 min, part max mesurée.
PARTS = {"psycopg": (4, 12), "psql": (3, 12)}
#: #8291 : le nocturne psql dimensionne ses parts sur le plafond, comme la
#: carte depuis #8261. Les 25 et 26/11, une part coupée à 60 min par nuit
#: (7/16 puis 10/16, run 45738064364) : la table `psql_full` du 08/11
#: annonçait 16 parts égales (~12 050 s) que le run a mesurées de 2 799 à
#: 12 113 s. 16 n'est plus qu'un plancher : le plan ajoute des parts (au plus
#: `PSQL_FULL_PARTS_MAX`) tant que la plus lourde ne tient pas sous 90 % du
#: plafond du job psql (`PSQL_FULL_PLAFOND_MIN`, son timeout-minutes).
#: `PSQL_FULL_DEBIT` : secondes de tests du flux tenues par seconde de mur
#: d'une part (`--parallel 2`) ; mesuré 3,3 à 3,5 sur les parts de 15 à
#: 60 min du 26/11 (11/16 : 12 113 s en 59 min), 3 garde la mise en route
#: du job dans la marge.
#: #8292 : la fenêtre d'admission du nocturne borne le nombre de parts, pas
#: seulement la durée d'une part. La minuterie de rôle dispatche à 01:47Z
#: (`role_timers.NOCTURNE_CALENDAR`) ; `ameesh psql-nocturne gate` ferme
#: l'admission à `psql_nocturne.END_HOUR` = 06:00Z et `tests.yml` ne laisse
#: courir que quatre parts psql de front au nocturne (`max-parallel`). Une
#: vague dure au plus `PSQL_FULL_PLAFOND_MIN` : quatre vagues pleines finissent
#: à 05:47Z, une cinquième est encore admise avant 06:00Z, la sixième (06:47Z)
#: serait refusée. 20 parts au plus — 32 planifierait des parts que la porte
#: rejetterait. Le test #8292 accorde ces constantes aux trois sources.
PSQL_FULL_PLAFOND_MIN = 60
PSQL_FULL_DEBIT = 3.0
PSQL_FULL_WINDOW_START_MIN = 1 * 60 + 47
PSQL_FULL_WINDOW_END_MIN = 6 * 60
PSQL_FULL_ADMISSIONS = 4
PSQL_FULL_WAVES = ((PSQL_FULL_WINDOW_END_MIN - PSQL_FULL_WINDOW_START_MIN - 1)
                   // PSQL_FULL_PLAFOND_MIN + 1)
PSQL_FULL_PARTS_MAX = PSQL_FULL_ADMISSIONS * PSQL_FULL_WAVES
#: #8436 : le plancher du nocturne reste 16, indépendant de `PARTS["psql"]`
#: (12 depuis #8436). Sa suite est entière, pas la liste pilote, et #8291 l'a
#: mesurée sous 60 min à 16 parts ; la fenêtre d'admission 06Z en admet 20 au
#: plus (`PSQL_FULL_PARTS_MAX`).
PSQL_FULL_PARTS_MIN = 16
#: L1211 : budget nominal d'une part sur une branche de lot, en secondes. À
#: 2,5-3x sous saturation, 300 s tiennent dans le plafond de 45 min de psycopg
#: comme dans celui de 60 min de psql (#1251).
PR_TARGET_PART_S = 300
#: #10243 : les plafonds des jobs de part, leur `timeout-minutes` dans
#: `tests.yml`. Le découpage d'un lot doit borner chaque part sous ce plafond,
#: marge comprise : la sélection impactés + contrat peut être assez lourde
#: pour que les 3 parts psql (4 psycopg) d'un lot soient elles-mêmes au-delà
#: (CI 48608132501 : psql 3/3 arrêtée à 57 min, 0 échec). Le test #10243
#: accorde ces constantes aux deux déclarations du workflow.
PART_CAP_MIN = {"psycopg": 60, "psql": 60}
#: #10243 : secondes d'estimation du plan tenues par seconde de mur d'une
#: part de lot. C'est l'estimation que `nombre_de_parts` compare, jamais la
#: « charge » que `test-parts.py` recalcule de son côté. Recalibré sur les
#: parts vertes (décision mesh-design, 11/12) : 96 parts des paquets
#: 48572006251, 48602663446, 48624218173 et 48648909995 (10/12, 12 psql et
#: 12 psycopg chacun, estimation rejouée par `plan` sur la tête du paquet,
#: mur = durée du job, mise en place comprise) : psql ~5 273-5 307 s par part
#: en 26-39 min, débit 2,28 au plus lent (médiane 3,11) ; psycopg ~5 471 s,
#: 2,37 au plus lent (médiane 2,91). La CI de lot 48608132501 (autre étiquette
#: de runners, en concurrence avec un paquet) a été plus lente : psql 1/3
#: 2,08, 2/3 1,78, 3/3 coupée à 57 min (~5 556 s, donc < 1,63). Prendre le
#: débit des paquets (2,28 : cible ~7 390 s) replanifierait cette part à
#: 3 parts, et elle serait coupée de nouveau ; 1,6 reste sous la part coupée.
#: Une valeur prudente ne coûte que des parts de plus (`LOT_PARTS_MAX`), pas
#: de refus. Cible : 60 × 60 × 0,9 × 1,6 = 5 184 s par part.
LOT_PART_DEBIT = 1.6
#: #10243 (décision mesh-design, 11/12, option b) : le plafond du nombre de
#: parts d'un lot, au-delà de `PARTS` (12, la matrice d'un paquet). Une
#: sélection large (proche de la suite complète, ~65 700 s psycopg) ne tient
#: pas sous la cible à 12 parts ; à 24, les parts en trop attendent un runner
#: (`max-parallel`) au lieu d'être coupées. Le plan ne refuse qu'au-delà, ou
#: pour un module insécable plus lourd que la cible.
LOT_PARTS_MAX = {"psycopg": 24, "psql": 24}


class PlanRefused(Exception):
    """#10243 : le plan refuse une matrice dont une part resterait au-delà du
    plafond du job.

    Un module insécable plus lourd que la cible, ou `LOT_PARTS_MAX[driver]`
    parts atteintes sans passer sous la cible, ne peut pas être découpé : lancer la
    part la ferait couper à son échéance sans échec de test. `main` sort alors
    en échec sans retomber sur la suite complète, qui aurait la même part.
    """


#: L1211 : une PR dont la source ou la cible est sur ces branches est une PR
#: de release (canon §3, §12) : suite complète, les deux pilotes, sans voie
#: version/doc ni liste pilote psql.
RELEASE_PREFIXES = ("release/", "integration/")
#: entries listed in the job summary, per category
SUMMARY_LIMIT = 25

MIGRATIONS_DIR = "src/ameesh/migrations/"
CODE_ROOT = "src/ameesh/"
#: changes that trigger the "always" list (#749: the runner drives turns,
#: leases and orphan settlement through objects global to the cluster, which
#: the per-schema measure of the map cannot see)
ALWAYS_TRIGGERS = (MIGRATIONS_DIR, "src/ameesh/db.py", "deploy/sql/",
                   "src/ameesh/runner.py")
#: test infrastructure: the map cannot judge a change there
FOUNDATION = ("tests/support.py", "tests/__init__.py", "tests/fakebin/", ".github/",
              "scripts/test-parts.py", "scripts/test-plan.py", "scripts/map.py",
              "scripts/map_measure.py", "scripts/ci-flow.py", "scripts/version-only.py",
              "scripts/ci-agregat.py")
#: a migration that is not purely additive impacts every database test
#: (any `drop`, `alter table t drop c` included; `create or replace` rewrites)
_NOT_ADDITIVE = re.compile(
    r"\b(drop|create\s+or\s+replace"
    r"|rename\s+(to|column)|alter\s+column\s+[\w\"]+\s+(set\s+data\s+)?type"
    r"|truncate)\b", re.I)


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


parts = _load("test_parts", "test-parts.py")
version_only = _load("version_only", "version-only.py")
sys.path.insert(0, str(SCRIPTS))
import map as map_mod  # noqa: E402  scripts/map.py


# -- git ------------------------------------------------------------------

def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True).stdout


def changed_files(base: str, head: str = "HEAD",
                  repo: pathlib.Path = REPO) -> list[tuple[str, str]] | None:
    """[(status, path)] between two commits (A, M, D, T…), None if unreadable."""
    try:
        out = _git(repo, "diff", "--name-status", "--no-renames", base, head)
    except (OSError, subprocess.CalledProcessError):
        return None
    result = []
    for line in out.splitlines():
        status, _, path = line.partition("\t")
        if path:
            result.append((status[:1], path))
    return result


def is_ancestor(commit: str, head: str = "HEAD", repo: pathlib.Path = REPO) -> bool:
    try:
        subprocess.run(["git", "merge-base", "--is-ancestor", commit, head], cwd=repo,
                       check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def is_merge_commit(head: str = "HEAD", repo: pathlib.Path = REPO) -> bool:
    """True when `head` is a merge commit: two parents or more."""
    try:
        parents = _git(repo, "rev-list", "--parents", "-n", "1", head).split()
    except (OSError, subprocess.CalledProcessError):
        return False
    return len(parents) > 2


def own_changes(base: str, head: str = "HEAD",
                repo: pathlib.Path = REPO) -> set[str] | None:
    """Paths this branch changes itself: the base it merges (its target's tip,
    `HEAD^1` of the merge commit GitHub tested) to its head.

    `HEAD^1` is that base only on a pull request's merge commit; on a plain
    commit it is the branch's previous commit, and its diff would not cover the
    whole branch: the range is then refused, and the caller keeps its
    conservative doubt. None as well when the diff cannot be read.
    """
    if base == "HEAD^1" and not is_merge_commit(head, repo):
        return None
    changes = changed_files(base, head, repo)
    return None if changes is None else {path for _, path in changes}


def show(path: str, rev: str = "HEAD", repo: pathlib.Path = REPO) -> str | None:
    try:
        return _git(repo, "show", f"{rev}:{path}")
    except (OSError, subprocess.CalledProcessError):
        return None


def existed(path: str, rev: str, repo: pathlib.Path = REPO) -> bool:
    try:
        subprocess.run(["git", "cat-file", "-e", f"{rev}:{path}"], cwd=repo, check=True,
                       capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


# -- static imports (#1339) -----------------------------------------------

def _dotted(path: str) -> str:
    """Dotted module name of a repository Python file, `""` outside the two
    measured packages: `src/ameesh/x/y.py` → `ameesh.x.y`, `tests/test_a.py` →
    `tests.test_a`; an `__init__.py` names its package."""
    p = pathlib.PurePosixPath(path)
    if p.suffix != ".py":
        return ""
    parts = list(p.parts)
    if parts[:2] == ["src", "ameesh"]:
        parts = parts[1:]
    elif parts[:1] != ["tests"]:
        return ""
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    return ".".join(parts)


def _module_files(name: str, known: set[str]) -> set[str]:
    """The repository files a dotted name may designate: the module itself, its
    package `__init__` and every parent package (importing a submodule runs
    each of them). `known` limits the result to the files of this tree."""
    if not name:
        return set()
    parts = name.split(".")
    root = "src" if parts[0] == "ameesh" else ""
    found: set[str] = set()
    for i in range(1, len(parts) + 1):
        base = "/".join(([root] if root else []) + parts[:i])
        for candidate in (f"{base}.py", f"{base}/__init__.py"):
            if candidate in known:
                found.add(candidate)
    return found


def _type_checking_names(tree: ast.AST) -> set[str]:
    """Names bound to `typing.TYPE_CHECKING`: the plain one and any alias
    (`from typing import TYPE_CHECKING as TC`)."""
    names = {"TYPE_CHECKING"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == "typing":
            for alias in node.names:
                if alias.name == "TYPE_CHECKING":
                    names.add(alias.asname or alias.name)
    return names


def _never_runs(test: ast.expr, names: set[str]) -> bool:
    """Whether an `if` guard is false when the code runs: `TYPE_CHECKING`
    (always false at runtime, whatever `typing` calls it) or a false constant.
    `not TYPE_CHECKING` is true, so it is not caught here."""
    if isinstance(test, ast.Constant):
        return not test.value
    if isinstance(test, ast.Name):
        return test.id in names
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_never_runs(value, names) for value in test.values)
    return False


def _unwrap_namedexpr(node: ast.expr) -> ast.expr:
    """Déballe `ast.NamedExpr` en boucle : `(a := (b := sys))` porte le nom
    `sys` à deux niveaux (#2098), comme `(s := sys)` à un seul (#1906)."""
    while isinstance(node, ast.NamedExpr):
        node = node.value
    return node


def _getattr_member(node: ast.Call) -> tuple[str, str] | None:
    """`getattr(<name>, '<constant>', ...)` lu statiquement : le couple
    (porteur, membre), ou `None` (forme dynamique, argument manquant). Le
    défaut éventuel est sans effet ici : `sys.exit`/`os._exit` existent
    toujours, donc l'appel termine quel que soit le défaut. Le porteur peut
    être affecté par walrus, même imbriqué (`getattr((s := sys), 'exit')`,
    #1906 ; `getattr((a := (b := sys)), 'exit')`, #2098) : on déballe les
    `ast.NamedExpr` avant le test de nom."""
    if not (isinstance(node.func, ast.Name) and node.func.id == "getattr"):
        return None
    if len(node.args) < 2:
        return None
    owner, attr = _unwrap_namedexpr(node.args[0]), node.args[1]
    if (isinstance(owner, ast.Name) and isinstance(attr, ast.Constant)
            and isinstance(attr.value, str)):
        return owner.id, attr.value
    return None


def _is_exit_func(node: ast.expr, exit_names: set[str],
                  sys_names: set[str], os_names: set[str]) -> bool:
    """Whether an expression designates a known import-time termination: a
    bound name, `sys.exit`/`os._exit`, or their static `getattr` read (#1878)
    (aliases of `sys`, `os` and of the imported names included). Le porteur
    peut être affecté par walrus, même imbriqué (`(s := sys).exit(1)`, #1906 ;
    `(a := (b := sys)).exit(1)`, #2098)."""
    if isinstance(node, ast.NamedExpr):
        # `(e := sys.exit)(1)` calls the assigned value immediately (#1860).
        return _is_exit_func(node.value, exit_names, sys_names, os_names)
    if isinstance(node, ast.Name):
        return node.id in exit_names
    if isinstance(node, ast.Attribute):
        owner = _unwrap_namedexpr(node.value)
        if isinstance(owner, ast.Name):
            if node.attr == "exit":
                return owner.id in sys_names
            if node.attr == "_exit":
                return owner.id in os_names
        return False
    if isinstance(node, ast.Call):
        read = _getattr_member(node)
        if read is None:
            return False
        owner, attr = read
        return ((attr == "exit" and owner in sys_names)
                or (attr == "_exit" and owner in os_names))
    return False


def _is_exit_call(node: ast.Call, exit_names: set[str],
                  sys_names: set[str], os_names: set[str]) -> bool:
    """Whether a call is a known import-time termination: the builtins
    `exit()`/`quit()`, `sys.exit()`/`os._exit()` (aliases of `sys`, `os` and of
    the imported names included)."""
    return _is_exit_func(node.func, exit_names, sys_names, os_names)


def _may_terminate(node: ast.AST, names: set[str], exit_names: set[str],
                   sys_names: set[str], os_names: set[str]) -> bool:
    """Whether running this statement may end the import: a reachable `raise`,
    a false `assert`, or an exit call (#1627).

    Deliberately conservative — a `raise` caught by an enclosing `try` still
    counts (a proof lost, never a false proof) — and the body of an
    `if TYPE_CHECKING:` / `if False:` is dead, as in `_never_runs`. A function
    or lambda body runs later, not at import, so it terminates nothing here."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return False
    if isinstance(node, ast.Raise):
        return True
    if isinstance(node, ast.Assert):
        return _never_runs(node.test, names)
    if isinstance(node, ast.Call) and _is_exit_call(node, exit_names, sys_names, os_names):
        return True
    if isinstance(node, ast.If) and _never_runs(node.test, names):
        children: list[ast.AST] = list(node.orelse)  # seul le `else` s'exécute
    else:
        children = list(ast.iter_child_nodes(node))
    return any(_may_terminate(child, names, exit_names, sys_names, os_names)
               for child in children)


class _RuntimeImports(ast.NodeVisitor):
    """The import statements that may run, and those the module certainly runs
    when it is imported.

    The body of `if TYPE_CHECKING:` — and of any other guard that never runs,
    `if False:` — loads nothing and is left out; everything else stays, lazy
    imports included: they may run. `guaranteed` keeps only the imports the
    module body executes itself: at the top level (a class body runs at
    import, a function body does not), outside any condition, loop, `try` or
    `with` — a `with` body may never run (its `__enter__` may fail, or an
    earlier statement may raise and be suppressed), so it is no proof.
    An unconditional module-level `raise` or `sys.exit` also leaves every
    later import without proof, while keeping its possible selection edge.
    A lazy or conditional import alone is a possible load, never a proof
    (relecture Codex, B2 résiduel). A reachable termination — a guarded
    `raise`, an `except` that exits, `exit()`/`sys.exit()`/`os._exit()`, a
    false `assert` — stops the proofs too: the imports after it may never run
    (#1627). A name bound to such a callable by assignment or by a star import
    (`e = sys.exit`, `from os import *` then `_exit()`) terminates as well, the
    binding being followed conservatively (#1860)."""

    def __init__(self, names: set[str]) -> None:
        self.names = names
        self.imports: list[ast.stmt] = []
        self.guaranteed: list[ast.stmt] = []
        self._deferred = 0  # inside a function or lambda body: not run at import
        self._guarded = 0   # inside a condition, a loop or a try: may not run
        self._terminated = False  # module execution cannot reach later imports
        # #1627 : une terminaison atteignable arrête les preuves du corps
        # (module ou classe) : les imports suivants restent possibles seulement.
        self._exit_names = {"exit", "quit"}  # builtins, `from sys import exit`
        self._sys_names = {"sys"}            # `sys.exit`, alias compris
        self._os_names = {"os"}              # `os._exit`, alias compris

    def _visit_function(self, node: ast.AST) -> None:
        # Décorateurs, valeurs par défaut et annotations s'évaluent à la
        # définition, donc à l'import : seul le corps est différé (#1474).
        body = node.body if isinstance(node.body, list) else [node.body]
        for child in ast.iter_child_nodes(node):
            if not any(child is statement for statement in body):
                self.visit(child)
        self._deferred += 1
        for child in body:
            self.visit(child)
        self._deferred -= 1

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function
    visit_Lambda = _visit_function

    def _visit_guarded(self, node: ast.AST) -> None:
        self._guarded += 1
        self.generic_visit(node)
        self._guarded -= 1

    visit_For = _visit_guarded
    visit_AsyncFor = _visit_guarded
    visit_While = _visit_guarded
    visit_Try = _visit_guarded
    visit_TryStar = _visit_guarded
    visit_Match = _visit_guarded
    visit_With = _visit_guarded
    visit_AsyncWith = _visit_guarded

    def visit_Raise(self, node: ast.Raise) -> None:
        self.generic_visit(node)
        if not self._deferred and not self._guarded:
            self._terminated = True

    def visit_Call(self, node: ast.Call) -> None:
        self.generic_visit(node)
        if not self._deferred and _is_exit_call(
                node, self._exit_names, self._sys_names, self._os_names):
            self._terminated = True

    def _target_names(self, target: ast.expr) -> list[str]:
        """Les noms qu'une cible d'affectation lie vraiment : `e`, `e, f`,
        `(e, *f)`. Un abonnement ou un attribut (`d[k]`, `obj.handler`) ne
        rebaptise aucun nom et n'en lie aucun."""
        if isinstance(target, ast.Name):
            return [target.id]
        if isinstance(target, ast.Starred):
            return self._target_names(target.value)
        if isinstance(target, (ast.Tuple, ast.List)):
            return [name for element in target.elts
                    for name in self._target_names(element)]
        return []

    def _learn_exit_names(self, target: ast.expr, value: ast.expr | None) -> None:
        """Un nom affecté d'une sortie connue en devient une (#1860) :
        `e = sys.exit` puis `e()`. Un nom affecté d'un module `sys`/`os`
        devient un de ses alias (#1878) : `s = sys` puis `s.exit()`. Les
        ensembles ne rétrécissent jamais — une réaffectation peut être
        conditionnelle (#1474) : une preuve perdue n'est jamais une fausse
        preuve. Une cible multiple lisible est suivie élément par élément ;
        toute autre forme est gardée entière dès que la valeur mentionne une
        sortie ou un de ces modules (conservateur)."""
        if value is None:
            return
        if (isinstance(target, (ast.Tuple, ast.List))
                and isinstance(value, (ast.Tuple, ast.List))
                and len(target.elts) == len(value.elts)):
            for sub_target, sub_value in zip(target.elts, value.elts):
                self._learn_exit_names(sub_target, sub_value)
            return
        names = self._target_names(target)
        if not names:
            return
        mentioned = [node.id for node in ast.walk(value)
                     if isinstance(node, ast.Name)]
        if any(name in self._sys_names for name in mentioned):
            self._sys_names.update(names)
        if any(name in self._os_names for name in mentioned):
            self._os_names.update(names)
        if any(_is_exit_func(node, self._exit_names, self._sys_names,
                             self._os_names)
               for node in ast.walk(value)):
            self._exit_names.update(names)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        for target in node.targets:
            self._learn_exit_names(target, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        self._learn_exit_names(node.target, node.value)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.generic_visit(node)
        self._learn_exit_names(node.target, node.value)

    def visit_If(self, node: ast.If) -> None:
        if _never_runs(node.test, self.names):
            # the guard never runs: only its `else` does (at module level)
            for child in node.orelse:
                self.visit(child)
            return
        self._visit_guarded(node)

    def _visit_body(self, body: list[ast.stmt]) -> None:
        """The body of a module or a class runs at import, in order: a
        reachable termination cuts the proofs that follow it (#1627)."""
        for child in body:
            self.visit(child)
            if not self._deferred and not self._terminated and _may_terminate(
                    child, self.names, self._exit_names, self._sys_names, self._os_names):
                self._terminated = True

    def visit_Module(self, node: ast.Module) -> None:
        self._visit_body(node.body)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        # Ces expressions s'évaluent avant le corps : une sortie y interdit
        # aussi de certifier les imports du corps, pas seulement ceux d'après.
        for expression in (*node.decorator_list, *node.bases,
                           *(keyword.value for keyword in node.keywords)):
            self.visit(expression)
        self._visit_body(node.body)

    def _record(self, node: ast.stmt) -> None:
        self.imports.append(node)
        if not self._deferred and not self._guarded and not self._terminated:
            self.guaranteed.append(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "sys":
                self._sys_names.add(alias.asname or "sys")
            elif alias.name == "os":
                self._os_names.add(alias.asname or "os")
        self._record(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if module == "sys":
            self._exit_names.update(alias.asname or alias.name
                                    for alias in node.names if alias.name == "exit")
        elif module == "os":
            self._exit_names.update(alias.asname or alias.name
                                    for alias in node.names if alias.name == "_exit")
        if any(alias.name == "*" for alias in node.names):
            # #1860 : `from os import *` lie `_exit` au corps du module (les
            # builtins `exit`/`quit` et `from sys import *` sont déjà couverts).
            if module == "os":
                self._exit_names.add("_exit")
            elif module == "sys":
                self._exit_names.add("exit")
        self._record(node)


def _imported_files(source: str, path: str, known: set[str], *,
                    guaranteed: bool = False) -> set[str]:
    """The repository files `source` may load at runtime: any depth, a lazy
    import included (it may run). An import under `if TYPE_CHECKING:` runs
    never — the flag is false at runtime — so it leaves no edge and never
    certifies that a test loads a new file (relecture Codex, B2). With
    `guaranteed`, only the imports executed by the module body itself are
    kept: a lazy, conditional or `with`-guarded import may load the file, it
    does not prove that importing `source` loads it (B2 résiduel). A
    from-import (`from ameesh import db`) proves its resolved module (the
    package `ameesh`, whose `__init__` runs), never the member as a file:
    the package may already bind the name (`db = object()`), and then the
    submodule is not imported at all (B2 résiduel) — `import ameesh.db` and
    `from ameesh.db import x` name the module itself and keep the proof.
    Only `ameesh.*` and `tests.*` names are resolved; a syntax error leaves
    no edge."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    dotted = _dotted(path)
    if pathlib.PurePosixPath(path).name == "__init__.py":
        package = dotted
    else:
        package = dotted.rsplit(".", 1)[0] if "." in dotted else ""
    names: set[str] = set()
    collector = _RuntimeImports(_type_checking_names(tree))
    collector.visit(tree)
    for node in (collector.guaranteed if guaranteed else collector.imports):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                base = package
                for _ in range(node.level - 1):
                    base = base.rsplit(".", 1)[0] if "." in base else ""
                module = f"{base}.{module}" if module else base
            if module:
                names.add(module)
                # Un from-import charge son module ; un membre peut déjà être
                # un objet du module (`from ameesh import db` avec
                # `db = object()` dans `__init__`), donc un fichier enfant
                # n'est qu'une cible possible, jamais une preuve.
                if not guaranteed:
                    names.update(f"{module}.{alias.name}" for alias in node.names
                                 if alias.name != "*")
    return {f for name in names if name.split(".")[0] in ("ameesh", "tests")
            for f in _module_files(name, known)}


def _tree_python_files(head: str, repo: pathlib.Path) -> list[str]:
    """Python files of the measured packages at `head` (git, not the working
    tree: a documentation plan judges its base as well)."""
    try:
        out = _git(repo, "ls-tree", "-r", "--name-only", head)
    except (OSError, subprocess.CalledProcessError):
        return []
    return sorted(p for p in out.splitlines()
                  if p.endswith(".py")
                  and (p.startswith("src/ameesh/") or p.startswith("tests/")))


def _tree_sources(head: str, paths: list[str], repo: pathlib.Path) -> dict[str, str]:
    """Content of `paths` at `head`, in one `git cat-file --batch` call."""
    if not paths:
        return {}
    try:
        proc = subprocess.run(["git", "cat-file", "--batch"], cwd=repo, check=True,
                              input="".join(f"{head}:{p}\n" for p in paths).encode(),
                              capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        return {}
    out, pos, sources = proc.stdout, 0, {}
    for path in paths:
        end = out.find(b"\n", pos)
        if end < 0:
            break
        header = out[pos:end].split()
        pos = end + 1
        if len(header) == 2 and header[1] == b"missing":
            continue  # a missing object: `--batch` prints `<name> missing`
        if len(header) != 3:
            break
        try:
            size = int(header[2])
        except ValueError:
            break
        chunk = out[pos:pos + size]
        if header[1] == b"blob":
            sources[path] = chunk.decode("utf-8", "replace")
        pos += size + 1
    return sources


def _import_graph(head: str, repo: pathlib.Path, *,
                  guaranteed: bool = False) -> dict[str, set[str]]:
    """Reverse static import graph at `head`: for each file, the files whose
    source imports it. A dynamic import (`importlib.import_module`) leaves no
    edge: a new file no test imports keeps the full suite (#1339). With
    `guaranteed`, only the edges the importing module executes itself are
    kept: importing that module certainly loads the target, while a lazy or
    conditional import only may."""
    files = _tree_python_files(head, repo)
    known = set(files)
    reverse: dict[str, set[str]] = {}
    for path, source in _tree_sources(head, files, repo).items():
        for target in _imported_files(source, path, known, guaranteed=guaranteed):
            if target != path:
                reverse.setdefault(target, set()).add(path)
    return reverse


def _reverse_closure(reverse: dict[str, set[str]], path: str) -> set[str]:
    """`path` and every file that imports it, directly or not."""
    seen, stack = {path}, [path]
    while stack:
        for source in reverse.get(stack.pop(), ()):
            if source not in seen:
                seen.add(source)
                stack.append(source)
    return seen


# -- the map --------------------------------------------------------------

def ignored_coverages(card: dict) -> list:
    """Couvertures que la fusion de la carte a écartées (#1257). Une carte
    antérieure à la clé n'en porte pas : sa mesure est complète par
    construction (l'ancien code échouait sur un fichier illisible au lieu de
    l'ignorer)."""
    mesure = card.get("measure") or card.get("mesure") or {}
    if not isinstance(mesure, dict):
        return []
    ignorees = mesure.get("couverture_ignoree")
    if not ignorees:
        return []
    return ignorees if isinstance(ignorees, list) else [ignorees]


def map_problem(card: dict | None, now: datetime.datetime, head: str = "HEAD",
                repo: pathlib.Path = REPO) -> tuple[str, float | None]:
    """Why the map cannot be used at all ("" if it can), and its age in hours.

    Age is not a problem by itself (#3450): a stale map still judges the
    branch's own diff for a lot, and the caller decides the freshness it
    needs — the documentation lane and prevalidation still require a fresh
    map (`stale` in the plan's `map` block)."""
    if card is None:
        return "no map", None
    ignorees = ignored_coverages(card)
    if ignorees:
        # #1257 (R1 B3) : une couverture écartée à la fusion rend la mesure
        # partielle — les modules que le processus perdu mesurait manquent, et
        # les durées connues feraient passer la sélection pour sûre. La carte ne
        # juge plus la restriction : repli suite complète, jamais une décision
        # sur une carte partielle.
        return (f"map measured with {len(ignorees)} ignored coverage file(s) "
                "(partial measure)"), None
    try:
        generated = datetime.datetime.fromisoformat(card["genere"])
    except (KeyError, TypeError, ValueError):
        return "map without a generation date", None
    age = (now - generated).total_seconds() / 3600
    #: #3450 : l'âge n'est plus un motif d'inutilisation. Une carte périmée
    #: garde le jugement du diff propre d'un lot (voir `classify`) ; la voie
    #: documentation et la prévalidation, elles, exigent `stale` faux.
    if not card.get("commit") or not is_ancestor(card["commit"], head, repo):
        return f"map commit {str(card.get('commit'))[:12]} is not an ancestor of {head}", age
    # #1716 : #1690 écarte un artefact de mesure illisible et le nomme dans
    # `artefacts_incomplets`, mais la carte reste amputée des tests que cet
    # artefact portait : un bloc peut ressortir couvert par le seul artefact
    # lisible, et la sélection se réduire à l'insu du plan. La carte entière
    # est suspecte — on ne sait pas quels blocs l'artefact perdu couvrait —
    # donc ordre complet, comme pour toute carte inutilisable.
    incomplets = (card.get("measure") or card.get("mesure") or {}).get(
        "artefacts_incomplets") or []
    if incomplets:
        fichiers = ", ".join(str(i.get("fichier", "?")) for i in incomplets[:3]
                             if isinstance(i, dict))
        return (f"map with {len(incomplets)} unreadable measure artefact(s)"
                + (f" ({fichiers})" if fichiers else "")), age
    return "", age


def is_doc(path: str) -> bool:
    return version_only.is_doc(path)


def is_foundation(path: str) -> bool:
    return path.startswith(FOUNDATION) or path == "pyproject.toml"


def read_list(path: pathlib.Path, known: list[str], required: bool = False) -> list[str]:
    """`parts.read_list`, whose SystemExit (stale entry) becomes a
    ValueError: `main` catches it and falls back to the full suite."""
    if not path.exists() and not required:
        return []
    try:
        return parts.read_list(path, known)
    except SystemExit as exc:
        raise ValueError(str(exc)) from None


class Impact:
    """What a set of changes impacts, judged against the map."""

    def __init__(self) -> None:
        self.p0: dict[str, str] = {}
        self.p1: dict[str, str] = {}
        #: #11572 : impacts directs (lecteurs de données, blocs changés),
        #: sans les listers de dossier d'un fichier ajouté/retiré : ceux-ci
        #: peuvent être des centaines (tests/ ajouté) et ne bornent pas le
        #: repli contractuel du lot.
        self.direct: dict[str, str] = {}
        self.untested: list[dict] = []       # branch's changed blocks no test executes
        self.unknown_blocks: list[str] = []  # blocks the map has never seen
        self.unsure: list[str] = []          # why the map cannot judge everything
        self.textual: list[str] = []         # files left to the L161b heuristic
        self.foundation: list[str] = []
        self.removed: list[str] = []         # files removed outside documentation
        #: #1339 : blocs sans mesure couverts par les tests qui importent leur
        #: fichier (fichier → modules), et fichiers qu'aucun test n'importe
        self.importers: dict[str, list[str]] = {}
        #: #1339 : sous-ensemble des importateurs qui *prouvent* le chargement
        #: (mesure, ou import exécuté au niveau module) ; les autres ne sont que
        #: des candidats de sélection (relecture Codex, B2 résiduel)
        self.certified: dict[str, list[str]] = {}
        self.uncovered: list[str] = []

    def hit(self, modules, reason: str) -> None:
        for m in modules:
            self.p1.setdefault(m, reason)
            self.direct.setdefault(m, reason)

    def hit_listers(self, modules, reason: str) -> None:
        """Impact d'un lister de dossier (#11572), hors ``direct``."""
        for m in modules:
            self.p1.setdefault(m, reason)

    def doubt(self, reason: str, path: str | None = None) -> None:
        if reason not in self.unsure:
            self.unsure.append(reason)
        if path and path not in self.textual:
            self.textual.append(path)


def _measured_importers(card: dict, path: str, modules: list[str]) -> set[str]:
    """Test modules the map saw load `path`: any block of the file executed by
    a test means that test imported it (a subprocess run included)."""
    found: set[str] = set()
    for info in card.get("blocs", {}).get(path, {}).values():
        found |= set(info.get("modules", ()))
    return found & set(modules)


def _reaching_tests(card: dict, path: str, modules: list[str],
                    reverse: dict[str, set[str]]) -> set[str]:
    """Tests that load `path` at HEAD: those that reach it through the static
    import graph, plus, for every file of that closure, the tests the map
    measured on it — a test that imports a changed module which imports the
    new one (#1339). The graph given decides the strength: the complete one
    selects every possible importer, the guaranteed one proves the load."""
    reached = _reverse_closure(reverse, path)
    found = {m for m in modules if f"tests/{m}.py" in reached}
    for source in reached:
        found |= _measured_importers(card, source, modules)
    return found


def _resolve_unmeasured(card: dict, impact: Impact, modules: list[str],
                        head: str, repo: pathlib.Path) -> None:
    """#1339 : un bloc nouveau ou modifié sans couverture mesurée ne force plus
    la suite complète dès qu'un test charge son fichier.

    Deux ensembles se séparent (relecture Codex, B2 résiduel) :

    - la **sélection** : tous les tests qui peuvent charger le fichier — les
      modules mesurés dessus, et ceux du graphe d'import complet (imports
      paresseux et conditionnels compris) — rejoignent les impactés. Un bloc
      nouveau n'a par définition aucun appelant mesuré, et un test peut
      l'atteindre par un nom calculé (`dir()` puis `getattr`), donc chaque
      test qui a chargé le fichier peut l'exécuter (B1) ; élargir ne nuit pas.
    - la **preuve** : la mesure, ou un chargement garanti au niveau module (le
      graphe des imports que le corps du fichier exécute à l'import). Un test
      n'est certifié que par une preuve : un import paresseux, conditionnel ou
      sous `with` seul ne lève pas le doute, et un from-import ne prouve que
      son module résolu — pas le membre, que le paquet peut lier à un objet
      (`from ameesh import new_feature` avec `new_feature = object()` dans
      `__init__`). `uncovered` porte le fichier et la suite complète reste —
      au lieu de certifier une couverture qu'un test dynamique (`importlib`)
      assurerait sans être sélectionné (B2).
    """
    unknown_files = {b.split("::", 1)[0] for b in impact.unknown_blocks}
    untested_files = {u["file"] for u in impact.untested}
    targets = sorted(unknown_files | untested_files)
    if not targets:
        return
    reverse: dict[str, set[str]] | None = None
    proven_reverse: dict[str, set[str]] | None = None
    for path in targets:
        measured = _measured_importers(card, path, modules)
        if reverse is None:
            reverse = _import_graph(head, repo)
        #: sélection : les importateurs mesurés, plus tous ceux qui *peuvent*
        #: charger le fichier (le graphe complet : paresseux et conditionnels)
        potential = measured | _reaching_tests(card, path, modules, reverse)
        if measured:
            proven = measured
        else:
            if proven_reverse is None:
                proven_reverse = _import_graph(head, repo, guaranteed=True)
            proven = _reaching_tests(card, path, modules, proven_reverse)
        if potential:
            for m in sorted(potential):
                impact.p1.setdefault(m, f"{path} (imported)")
            impact.importers[path] = sorted(potential)
        if not proven:
            impact.uncovered.append(path)
            continue
        impact.certified[path] = sorted(proven)


def _db_modules(card: dict) -> set[str]:
    return {m for ms in card.get("tables", {}).values() for m in ms}


def _dir_listers(card: dict, path: str, map_commit: str, repo: pathlib.Path) -> tuple[set, str]:
    """Modules that listed a directory above `path`, which appeared or
    vanished: every ancestor, since a directory may appear or vanish with it
    (the only file of `docs/sub`). The reason names the first ancestor that
    existed at the map commit."""
    listers: set[str] = set()
    where = None
    for parent in pathlib.PurePosixPath(path).parents:
        parent = str(parent)
        listers |= set(card.get("dossiers", {}).get(parent, ()))
        if where is None and (parent in ("", ".") or existed(parent, map_commit, repo)):
            where = parent
    return listers, where or "."


def _python(card: dict, impact: Impact, status: str, path: str, head: str,
            repo: pathlib.Path) -> None:
    old = card.get("blocs", {}).get(path)
    if status == "D":
        listers, where = _dir_listers(card, path, card["commit"], repo)
        impact.hit_listers(listers, f"{path} (removed from {where})")
        if old is not None:
            impact.hit({m for b in old.values() for m in b.get("modules", ())},
                       f"{path} (removed)")
        return
    source = show(path, head, repo)
    if source is None:
        impact.doubt(f"{path}: unreadable at {head}", path)
        return
    try:
        new, _ = map_mod.blocks(source)
    except (SyntaxError, ValueError):
        impact.doubt(f"{path}: syntax error", path)
        return
    if old is None:
        if status != "A":
            impact.doubt(f"{path}: code file unknown to the map", path)
            return
        impact.unknown_blocks.extend(f"{path}::{b}" for b in sorted(new))
        listers, where = _dir_listers(card, path, card["commit"], repo)
        impact.hit_listers(listers, f"{path} (new file in {where})")
        return
    added = set(new) - set(old)
    stripped = _without_new_functions(source, added) if added else new
    for name, info in sorted(old.items()):
        after = new.get(name)
        if after is not None and after["empreinte"] == info.get("empreinte"):
            continue
        if stripped.get(name, {}).get("empreinte") == info.get("empreinte"):
            continue  # only new functions were added: their callers changed
        modules = info.get("modules", ())
        impact.hit(modules, f"{path}::{name}")
        if not modules and after is not None:
            impact.untested.append({"file": path, "block": name, "lines": after["lignes"]})
    impact.unknown_blocks.extend(f"{path}::{b}" for b in sorted(added))


def _changed_since_base(untested: list[dict], base: str, head: str,
                        repo: pathlib.Path) -> list[dict]:
    """#1909 : ne garder que les blocs dont l'empreinte diffère aussi de la
    base de la branche.

    `_python` compare les empreintes à la carte. La cible a pu changer un bloc
    après la carte : son empreinte diffère alors de la carte, mais elle est la
    même à la base de fusion et à HEAD, et le bloc n'est pas une ligne de la
    branche. Une empreinte illisible d'un côté garde le bloc (doute).
    """
    blocks: dict[str, tuple[dict | None, dict | None] | None] = {}
    kept = []
    for item in untested:
        path = item["file"]
        if path not in blocks:
            before, after = show(path, base, repo), show(path, head, repo)
            try:
                blocks[path] = (
                    None if before is None else map_mod.blocks(before)[0],
                    None if after is None else map_mod.blocks(after)[0])
            except (SyntaxError, ValueError):
                blocks[path] = None
        pair = blocks[path]
        if pair is not None and pair[0] is not None and pair[1] is not None:
            at_base = pair[0].get(item["block"], {}).get("empreinte")
            at_head = pair[1].get(item["block"], {}).get("empreinte")
            if at_base == at_head:
                continue
        kept.append(item)
    return kept


def _dynamic(tree: ast.AST) -> bool:
    """Whether the module may reach a function by a computed name: `import *`,
    `globals()`, `vars()`, `locals()`, or `getattr` with a name that is not a
    literal (`getattr(self, "_" + kind)`). A new function is then never taken out."""
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names):
            return True
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            if n.func.id in ("globals", "vars", "locals"):
                return True
            if n.func.id in ("getattr", "hasattr") and len(n.args) > 1 \
                    and not isinstance(n.args[1], ast.Constant):
                return True
    return False


def _without_new_functions(source: str, added: set[str]) -> dict:
    """The blocks of `source` once its new, plain module-level functions are
    taken out.

    A new function runs only when a caller runs it, and that caller changed:
    its tests are found there (study, section 1). Taking it out keeps its
    module unchanged for the map. A function stays in (its module counts as
    changed) when it is decorated (a decorator runs at import: registration),
    a dunder, or a name the module also binds otherwise or a builtin it may
    shadow (`def list()`). Nothing is taken out of a module that may call a
    function by a computed name (`_dynamic`). New methods and new classes
    always count: a method may override a base class method or be dispatched
    by name (`do_DELETE` of BaseHTTPRequestHandler), a class body runs at import.
    """
    tree = ast.parse(source)
    if _dynamic(tree):
        return map_mod.blocks(source)[0]
    bound = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
             and isinstance(n.ctx, ast.Store)}
    bound |= {(a.asname or a.name).split(".")[0] for n in ast.walk(tree)
              if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    bound |= set(dir(builtins))
    tree.body = [node for node in tree.body
                 if not (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and node.name in added and not node.decorator_list
                         and not node.name.startswith("__") and node.name not in bound)]
    return map_mod.blocks(ast.unparse(tree))[0]


def _migration(card: dict, impact: Impact, status: str, path: str, head: str,
               repo: pathlib.Path) -> None:
    db = _db_modules(card)
    if status != "A" or path in card.get("migrations", {}):
        impact.hit(db, f"{path} (existing migration changed)")
        impact.doubt(f"{path}: an existing migration changed")
        return
    listers, _ = _dir_listers(card, path, card["commit"], repo)
    impact.hit_listers(listers, f"{path} (new migration)")
    impact.hit({m for f, ms in card.get("donnees", {}).items() if f.startswith("deploy/sql/")
                for m in ms}, f"{path} (deploy/sql readers)")
    sql = show(path, head, repo) or ""
    tables = map_mod.migration_tables(sql)
    if not tables or _NOT_ADDITIVE.search(re.sub(r"--[^\n]*", "", sql)):
        impact.hit(db, f"{path} (not additive, or tables unknown)")
        return
    for table in tables:
        impact.hit(card.get("tables", {}).get(table, ()), f"{path} (table {table})")


def _data(card: dict, impact: Impact, status: str, path: str, repo: pathlib.Path,
          *, own: bool = True) -> None:
    readers = set(card.get("donnees", {}).get(path, ()))
    impact.hit(readers, path)
    #: #10329 : une donnée de déploiement que la carte ne mesure pas (lue par
    #: un chemin de projet, jamais par le répertoire courant d'un test) n'est
    #: exemptée que si `DATA_READERS` certifie ses lecteurs. Un contrat rendu
    #: dû par un motif de dossier (`deploy/sql/`) ne certifie pas qu'il lit
    #: chaque fichier : il garde le doute et le repli.
    declared = set(transverse_contracts.data_readers(path))
    for module in sorted(declared):
        impact.p1.setdefault(module, "donnée certifiée: %s" % path)
    listers: set[str] = set()
    if status in ("A", "D"):
        listers, where = _dir_listers(card, path, card["commit"], repo)
        impact.hit_listers(listers, f"{path} ({'added to' if status == 'A' else 'removed from'} {where})")
    # a removal outside documentation is already a doubt, raised by `judge`:
    # only a removed document stays quiet here (the docs lane)
    #
    # #1314/#1476 : une donnée non Python que la branche ne change pas
    # (`own=False`) vient de la cible, qui l'a déjà passée en suite complète :
    # elle ne force plus le repli de la branche. C'est le cas mesuré d'un
    # fichier sans lecteur mesuré (par exemple un `.cjs` ou un `.json` que la
    # carte ne connaît pas encore) changé sur main entre la carte et la tête
    # testée : le 15/10, deux lots sans rapport ont ainsi basculé en suite
    # complète. Une donnée que la branche change elle-même reste un doute.
    if not readers and not declared and not listers and not is_doc(path) \
            and status != "D" and own:
        impact.doubt(f"{path}: read by no measured test", path)


def judge(card: dict, changes: list[tuple[str, str]], modules: list[str],
          head: str = "HEAD", repo: pathlib.Path = REPO,
          own: set[str] | None = None, own_base: str | None = None, *,
          resolve_imports: bool = True) -> Impact:
    """The impact of `changes` (since the map commit) on the test modules.

    `own` is the set of paths the branch itself changes — `own_base` (the base
    it merges, `HEAD^1` of a pull request's merge commit) to `head` — and
    `None` when that range cannot be read or is not trustworthy. A file of the
    CI foundation (`is_foundation`), or a data file read by no measured test
    (`_data`), that the target already changed since the map commit, and that
    this branch does not change, raises no doubt: the target's own full suite
    validated it, and a late map must not send every lot branch back to the
    full suite (#1314, #1476). The version-only exemption of `pyproject.toml`
    (L157) is judged on that same own range, so a target change to the file no
    longer breaks it.

    The `untested` report is the branch's own: a block whose fingerprint is
    the same at `own_base` and at `head` changed on the target after the map,
    not here, and is not listed (#1909). The selection keeps the map's doubt
    for it (`_resolve_unmeasured`); only the report narrows.
    """
    impact = Impact()
    known_modules = set(card.get("modules", {}))
    for m in modules:
        if m not in known_modules:
            impact.p0[m] = "unknown to the map"
    for status, path in changes:
        # a removal has no new blocks to judge, and the map only knows the
        # readers it measured: an import by a computed name, a config read by
        # the code, a template — the removal is a doubt, never a silent
        # selection (R2 bureau, B1). `--no-renames`: a rename is D + A here.
        if status == "D" and not is_doc(path):
            impact.removed.append(path)
            impact.unsure.append(f"file removed: {path}")
        # a file read as data (a .py, a test module, a migration as well): its
        # readers, whatever the kind of file and even when its blocks did not change
        impact.hit(card.get("donnees", {}).get(path, ()), path)
        stem = pathlib.PurePosixPath(path)
        if path.startswith("tests/") and stem.parent.as_posix() == "tests" \
                and stem.name.startswith("test") and stem.suffix == ".py":
            if status != "D" and stem.stem in modules:
                impact.p0[stem.stem] = path
            if status in ("A", "D"):  # the listing of tests/ changed
                listers, where = _dir_listers(card, path, card["commit"], repo)
                impact.hit_listers(listers, f"{path} ({'added to' if status == 'A' else 'removed from'} "
                                            f"{where})")
            continue
        if is_foundation(path):
            # #1314 : un fichier du socle déjà changé par la cible depuis la
            # carte ne compte que s'il diffère entre la base de fusion et la
            # tête du lot ; sinon une carte en retard ferait retomber toute
            # branche de lot sur la suite complète.
            if own is not None and path not in own:
                impact.hit(card.get("donnees", {}).get(path, ()), path)
                continue
            version_base = own_base if own is not None else card["commit"]
            if path == "pyproject.toml" and _version_line_only(head, version_base, repo):
                impact.hit(card.get("donnees", {}).get(path, ()), path)
                continue
            impact.foundation.append(path)
            impact.hit(card.get("donnees", {}).get(path, ()), path)
            impact.doubt(f"test infrastructure changed: {path}", path)
            continue
        if path.startswith(CODE_ROOT) and path.endswith(".py"):
            _python(card, impact, status, path, head, repo)
        elif path.endswith(".py"):
            #: #3800 : un `.py` hors socle est hors de portée de la carte (pas
            #: de blocs mesurés), mais un changement venu de la **cible** après
            #: la carte a déjà passé sa suite complète : sans cette exemption,
            #: l'ajout de `deploy/mise-a-jour/canari-handoff.py` sur `main`
            #: rendait toute branche de lot « non sûre » et renvoyait chaque
            #: prévalidation au refus `selection-full`. Même règle que le socle
            #: et les données : le doute ne tient que si la branche change le
            #: fichier, ou si son range propre est illisible (`own` inconnu).
            if own is not None and path not in own:
                impact.hit(card.get("donnees", {}).get(path, ()), path)
                continue
            impact.doubt(f"{path}: Python outside {CODE_ROOT} is not measured", path)
        elif path.startswith(MIGRATIONS_DIR) and path.endswith(".sql"):
            _migration(card, impact, status, path, head, repo)
        else:
            # #1476 : `own` inconnu (range illisible) reste conservateur : la
            # donnée est jugée comme changée par la branche, donc le doute tient.
            _data(card, impact, status, path, repo,
                  own=own is None or path in own)
    #: #1339 : les blocs sans mesure sont couverts par les tests qui importent
    #: leur fichier (sélection élargie), la preuve étant la mesure ou un import
    #: exécuté au niveau module (relecture Codex, B2 résiduel). #7590 : la
    #: suite est déjà complète (paquet, main, release, nocturne) : aucun test
    #: ne peut être omis, l'import graph n'éclaire plus aucune sélection et son
    #: coût (parcours AST de tous les fichiers à chaque run) sort du chemin
    #: critique. Le rapport de couverture d'un lot (mode impactés + contrat)
    #: garde cette résolution.
    if resolve_imports:
        _resolve_unmeasured(card, impact, modules, head, repo)
    #: #1909 : le rapport « lignes sans test » nomme les blocs que la branche
    #: change, pas ceux que la cible a changés depuis la carte. La sélection
    #: ci-dessus a déjà gardé le doute de la carte : un bloc hérité reste couvert
    #: par ses importateurs, seule sa mention dans le rapport disparaît.
    #: `own` inconnu (range illisible ou non fiable) : liste conservatrice.
    if impact.untested and own is not None and own_base is not None:
        impact.untested = _changed_since_base(impact.untested, own_base, head, repo)
    return impact


def _version_line_only(head: str, base: str, repo: pathlib.Path) -> bool:
    try:
        patch = _git(repo, "diff", "-U0", base, head, "--", "pyproject.toml")
    except (OSError, subprocess.CalledProcessError):
        return False
    ok, _ = version_only.version_only(["pyproject.toml"], patch)
    return ok


def always_hits(changes: list[tuple[str, str]], always: list[str]) -> dict[str, str]:
    trigger = next((p for _, p in changes if p.startswith(ALWAYS_TRIGGERS)), None)
    return {m: f"always list ({trigger})" for m in always} if trigger else {}


def psql_pr_modules(pilot: list[str], always: list[str]) -> list[str]:
    """#749 : modules du pilote psql d'une PR, augmentes de la liste « always »
    declenchee par le diff (contrat de base, baux et orphelins). Le pilote psql
    d'une PR ne voit sinon que `tests/parts/pilote-psql.txt` : une regression
    qu'il est le seul a voir, dans un module hors liste, attendait la suite
    complete de main (rouge de release de l'incident #749)."""
    return sorted(set(pilot) | set(always))


#: #11381 (29/12, mesh-design, option a) : sur 9 paquets verts, les 216
#: modules psql (liste pilote ~75 000 s + contrat ~12 500 s) pesaient autant
#: que les 2 219 modules psycopg (~86 000 s), à 4,3x leur coût psycopg : la
#: CI d'un paquet restait à 38-75 min contre les 30 du canon §6. Un paquet ne
#: passe plus que le contrat sous psql ; la liste pilote reste sur les PR de
#: lot qui la déclenchent et dans le nocturne `psql_full` (suite entière).
#: Un paquet qui touche le pilote psql, l'interface de stockage ou la liste
#: elle-même la garde en entier ; des fichiers changés inconnus aussi.
PSQL_PILOT_PATHS = ("src/ameesh/db.py", "src/ameesh/storage/",
                    "tests/parts/pilote-psql.txt")


def psql_packet_contract_only(branches: tuple[str, ...] | list[str],
                              files: list[str] | None) -> tuple[bool, str]:
    """#11381 : psql d'un paquet réduit au contrat, et pourquoi.

    Vrai seulement pour une branche d'intégration (`integration/**`) sans
    branche de release, dont les fichiers changés sont connus et ne touchent
    aucun chemin de `PSQL_PILOT_PATHS` ; tout doute garde la liste pilote."""
    names = [_branch(b) for b in branches if b]
    if not any(b.startswith("integration/") for b in names):
        return False, "not a package: psql keeps its pilot list"
    if any(b.startswith("release/") for b in names):
        return False, "release branch: psql keeps its pilot list"
    if files is None:
        return False, "package diff unknown: psql keeps its pilot list"
    touched = sorted(f for f in files if f.startswith(PSQL_PILOT_PATHS))
    if touched:
        return False, ("package touches the psql driver, storage or pilot list "
                       f"({', '.join(touched[:3])}): psql keeps its pilot list")
    return True, ("package: psql runs the contract only, the pilot list runs "
                  "in the nightly psql_full (#11381)")


def packet_driver_counts(weighed: dict[str, dict[str, float]],
                         pool: int) -> dict[str, int]:
    """#11381 : les places du pool partagées entre pilotes au poids mesuré.

    Le contrat seul sous psql pèse ~1/8 de psycopg : 12 + 12 parts laisseraient
    psycopg à son mur d'avant. Chaque pilote reçoit au moins une part."""
    totals = {d: sum(w.values()) for d, w in weighed.items()}
    psql = totals.get("psql", 0.0)
    whole = psql + totals.get("psycopg", 0.0)
    n_psql = round(pool * psql / whole) if whole > 0 else pool // 2
    n_psql = max(1, min(pool - 1, n_psql))
    return {"psycopg": pool - n_psql, "psql": n_psql}


def recent_failures(card: dict | None, now: datetime.datetime) -> dict[str, str]:
    if not card:
        return {}
    limit = (now - datetime.timedelta(days=RECENT_FAILURE_DAYS)).isoformat()
    result = {}
    for module, info in card.get("modules", {}).items():
        recent = [e for e in info.get("echecs", []) if e.get("ts", "") >= limit]
        if recent:
            result[module] = f"failed under measure {recent[-1].get('ts', '')[:10]}"
    return result


def textual(modules: list[str], files: list[str]) -> dict[str, str]:
    """The L161b heuristic (the test text names the file), P1 only."""
    if not files:
        return {}
    classes = parts.classify(modules, files, ambigus=parts.ambiguous_names())
    hits = {m: r for m, (c, r) in classes.items() if c == "P1"}
    for f in files:  # a test helper: `from tests.fake_github import …`
        p = pathlib.PurePosixPath(f)
        if p.parts[0] == "tests" and p.suffix == ".py":
            pattern = re.compile(r"\b" + re.escape(p.stem) + r"\b")
            for m in modules:
                if m not in hits and pattern.search(
                        (parts.TESTS / f"{m}.py").read_text(encoding="utf-8")):
                    hits[m] = f
    return hits


# -- the plan -------------------------------------------------------------

def phase2_why(out: dict, impact: "Impact | None", age: float | None) -> str:
    """Why the impacted-only selection would not be safe for this change
    (L1211): the plan then runs the full suite rather than decide on a doubt."""
    if impact is not None and impact.removed:
        return f"file removed: {impact.removed[0]}"
    if not out["sure"]:
        return out["unsure"][0] if out["unsure"] else "selection unsure"
    if age is None:
        return "map without a generation date"
    if age > PHASE2_MAX_AGE_H:
        return f"map older than {PHASE2_MAX_AGE_H} h ({age:.0f} h)"
    if impact is None:
        return "selection unsure"
    if impact.uncovered:
        # #1339 : le bloc sans mesure ne force plus la suite complète dès
        # qu'un test charge son fichier ; sans importateur *prouvé*, si — un
        # import paresseux ou conditionnel ne prouve rien (Codex, B2 résiduel).
        return (f"{len(impact.uncovered)} file(s) with unmeasured blocks no test "
                f"is guaranteed to load: {impact.uncovered[0]}")
    if impact.foundation:
        return f"test infrastructure changed: {impact.foundation[0]}"
    return "selection unsafe"


def classify(modules: list[str], card: dict | None, now: datetime.datetime,
             base_fallback: str = "HEAD^1", head: str = "HEAD",
             repo: pathlib.Path = REPO, *, docs_only: bool = False,
             resolve_imports: bool = True) -> dict:
    """Classes of every module, and what the plan knows about its own safety."""
    always = read_list(ALWAYS_FILE, modules)
    problem, age = map_problem(card, now, head, repo)
    stale = age is not None and age > MAX_AGE_H
    out = {"map": None, "sure": False, "phase2_safe": False, "phase2_why": "",
           "lot_safe": False, "diff_since": "map",
           "unsure": [], "contract": list(always),
           "untested": [], "unknown_blocks": [], "foundation": [], "removed": [],
           "importers": {}, "certified": {}, "uncovered": [], "changed": 0,
           "own_impact": {}}
    if card is not None:
        out["map"] = {"commit": card.get("commit"), "generated": card.get("genere"),
                      "age_h": None if age is None else round(age, 1),
                      "used": not problem, "problem": problem, "stale": stale}
    impact = None
    if not problem:
        # A documentation-only range has already been checked by nature().
        # CI changes on its base do not belong to that range; use the map to
        # find readers of its documents, not to rejudge the base's code.
        #
        # #1314 : le range propre de la branche (base de fusion → tête)
        # distingue ses changements de ceux déjà portés par la cible. Pour la
        # voie documentation, `changes` est déjà ce range ; s'il est illisible
        # ou non fiable (HEAD^1 hors commit de fusion), le doute du socle est
        # conservé (repli sûr).
        own_paths = (None if docs_only
                     else own_changes(base_fallback, head, repo))
        # #3450 : une carte périmée (> MAX_AGE_H) juge le diff **propre** de la
        # branche. Juger depuis le commit de la carte couvrirait des jours de
        # main : ses fichiers non mesurables (scripts hors socle, blocs neufs
        # sans test) rendraient la sélection « non sûre » à chaque lot, donc la
        # suite complète — la boucle que ce lot casse. Les changements de main
        # ont passé sa suite complète ; la suite complète du paquet reste la
        # preuve d'intégration (canon §12). Si ce range propre n'est pas
        # lisible (HEAD^1 hors commit de fusion, poussée simple), on garde le
        # diff depuis la carte : élargir, jamais rétrécir en silence.
        stale_own = stale and own_paths is not None and not docs_only
        diff_base = base_fallback if (docs_only or stale_own) else card["commit"]
        out["diff_since"] = "base" if (docs_only or stale_own) else "map"
        changes = changed_files(diff_base, head, repo)
        if changes is None:
            kind = ("documentation base" if docs_only
                    else "branch base" if stale_own else "map commit")
            problem = f"diff from {kind} {diff_base[:12]} unreadable"
            out["map"]["used"], out["map"]["problem"] = False, problem
        else:
            if docs_only:
                own_paths = {path for _, path in changes}
            try:
                impact = judge(card, changes, modules, head, repo, own=own_paths,
                               own_base=base_fallback,
                               resolve_imports=resolve_imports)
                if docs_only:
                    inherited = changed_files(card["commit"], base_fallback, repo)
                    if inherited is None:
                        raise ValueError("documentation base diff unreadable")
                    baseline = judge(card, inherited, modules, base_fallback, repo)
                    # Keep readers that changed on the base: the old map may
                    # not yet record their new documentation dependencies.
                    impact.p0.update(baseline.p0)
                    for module, reason in baseline.p1.items():
                        impact.p1.setdefault(module, reason)
                    infrastructure = {f"test infrastructure changed: {path}"
                                      for path in baseline.foundation}
                    for reason in baseline.unsure:
                        if reason not in infrastructure:
                            impact.doubt(reason)
                    if baseline.unknown_blocks or baseline.untested:
                        impact.doubt("documentation base contains unmeasured code")
            except Exception as exc:  # any doubt: fallback, never a failed plan
                problem = f"map unusable ({type(exc).__name__}: {exc})"
                out["map"]["used"], out["map"]["problem"] = False, problem
    if impact is None:
        changes = changed_files(base_fallback, head, repo)
        classes = parts.classify(modules, [p for _, p in changes],
                                ambigus=parts.ambiguous_names()) if changes is not None else {}
        out["unsure"] = [problem or "no map"]
    else:
        classes = {}
        p1 = dict(impact.p1)
        for m, r in textual(modules, impact.textual).items():
            p1.setdefault(m, r)
        for m in modules:
            if m in impact.p0:
                classes[m] = ("P0", impact.p0[m])
            elif m in p1:
                classes[m] = ("P1", p1[m])
        out.update(unsure=impact.unsure, untested=impact.untested,
                   unknown_blocks=impact.unknown_blocks, foundation=impact.foundation,
                   removed=impact.removed, importers=impact.importers,
                   certified=impact.certified, uncovered=impact.uncovered,
                   sure=not impact.unsure)
        #: #11572 : les modules que la carte relie au **diff propre** du lot
        #: (lecteurs de ses données, blocs de ses fichiers), à part des
        #: impacts venus de la dérive de la cible. Le repli contractuel les
        #: remet dans la part du lot : sans ce champ, un changement de
        #: `tests/parts/*` (#11557) n'était joué qu'en CI du paquet.
        own_impact: dict[str, list[str]] = {}
        own_list = ([(status, path) for status, path in (changes or ())
                     if path in own_paths] if own_paths is not None else [])
        if own_list:
            try:
                if changes is not None and len(own_list) == len(changes):
                    own_judged = impact
                    own_textual = textual(modules, impact.textual)
                else:
                    own_judged = judge(card, own_list, modules, head, repo,
                                       own=own_paths, own_base=base_fallback,
                                       resolve_imports=False)
                    own_textual = textual(modules, own_judged.textual)
                #: listers de dossier exclus : ajouter un fichier de test
                #: rendrait dus ~200 modules de `tests/` dans la part du lot.
                own_p1 = {m: r for m, r in own_judged.direct.items()}
                for m, r in own_textual.items():
                    own_p1.setdefault(m, r)
                for m in modules:
                    if m in own_judged.p0:
                        if own_judged.p0[m] != "unknown to the map":
                            own_impact[m] = ["P0", own_judged.p0[m]]
                    elif m in own_p1:
                        own_impact[m] = ["P1", own_p1[m]]
            except Exception:  # never fail a plan; the fallback keeps its contracts
                own_impact = {}
        out["own_impact"] = own_impact
        admissible = (out["sure"] and not impact.uncovered and not impact.foundation
                      and not impact.removed)
        out["phase2_safe"] = bool(
            admissible and age is not None and age <= PHASE2_MAX_AGE_H)
        #: #3450 : un lot garde la sélection impactés + contrat sur une carte
        #: périmée (> MAX_AGE_H) : elle juge le diff propre de la branche
        #: ci-dessus. Entre PHASE2_MAX_AGE_H et MAX_AGE_H, le comportement
        #: d'avant reste : la carte est trop vieille pour la sélection réduite
        #: mais pas encore « périmée » au sens de l'alerte.
        out["lot_safe"] = bool(
            admissible and age is not None
            and (age <= PHASE2_MAX_AGE_H or stale))
    changes = changes or []
    out["changed"] = len(changes)
    out["phase2_why"] = "" if out["phase2_safe"] else phase2_why(out, impact, age)
    triggered = always_hits(changes, always)
    #: #749 : la liste declenchee est publiee pour que le pilote psql d'une PR
    #: la rejoigne (make_plan), au lieu d'attendre la suite complete de main.
    out["always"] = sorted(triggered)
    for m, r in triggered.items():
        if classes.get(m, ("P3",))[0] not in ("P0", "P1"):
            classes[m] = ("P1", r)
    #: #3954 : un contrat transverse dont un fichier lu change est dû, même
    #: quand la carte ne relie pas ce fichier au test (un import déjà chargé
    #: par le harnais, une lecture de données). Il rejoint les impactés P1 ;
    #: `make_plan` refuse une déclaration qui nomme un module disparu (la
    #: liste complète des modules n'est connue que là).
    out["transverse"] = {}
    for m, path in sorted(transverse_contracts.hits(changes).items()):
        if m not in modules:
            continue
        out["transverse"][m] = path
        if classes.get(m, ("P3",))[0] not in ("P0", "P1"):
            classes[m] = ("P1", "contrat transverse: %s" % path)
    for m, r in recent_failures(card, now).items():
        if m in modules and classes.get(m, ("P3",))[0] == "P3":
            classes[m] = ("P2", r)
    out["classes"] = {m: list(classes.get(m, ("P3", ""))) for m in modules}
    return out


def _overhead(card: dict | None, driver: str) -> float:
    """#2397 : rapport carte / table statique pour un pilote (`measure.surcout`).

    La carte mesure la suite sous couverture, la table statique la mesure sans
    couverture : leurs durées ne sont pas comparables. `scripts/map.py` relève
    le rapport des deux sur les modules que la carte connaît ; appliqué à la
    table quand elle comble un trou, il ramène les deux sources à la même
    échelle. Sans relevé (carte antérieure à `measure`), 1.0.
    """
    if not card:
        return 1.0
    mesure = card.get("measure") or card.get("mesure") or {}
    surcout = mesure.get("surcout") if isinstance(mesure, dict) else None
    try:
        facteur = float((surcout or {}).get(driver))
    except (AttributeError, TypeError, ValueError):
        return 1.0
    return facteur if facteur > 0 else 1.0


def _instant(value) -> datetime.datetime | None:
    """Un horodatage ISO de carte ou de table, ou None s'il est illisible.

    Un horodatage sans fuseau (anciennes cartes) est lu comme UTC : la
    comparaison `_table_fresh` ne doit pas lever entre naïf et conscient.
    """
    if not value:
        return None
    try:
        instant = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=datetime.timezone.utc)
    return instant


def _table_fresh(mesurees: dict, card: dict | None) -> bool:
    """#3754 : la table `durees.json` est-elle plus récente que la carte ?

    La table est régénérée par une ci-full réelle (durées sans couverture,
    sous la charge de la CI) ; la carte est mesurée sous couverture et peut
    avoir 48 h. Quand la table est plus récente, c'est elle qui décrit le
    mieux le découpage ; sinon la carte garde la priorité (#1476). Une table
    sans `_generated` (ancien format) ne prend jamais la priorité.
    """
    table = _instant(mesurees.get("_generated"))
    if table is None:
        return False
    carte = _instant(card.get("genere") if card else None)
    return carte is None or table > carte


def weights(modules: list[str], driver: str, card: dict | None) -> dict[str, float]:
    table = None
    if card:
        table = {}
        for module, info in card.get("modules", {}).items():
            # L148 stage 6 : `durations` (anglais) puis l'ancienne `durees`.
            par_pilote = info.get("durations")
            if par_pilote is None:
                par_pilote = info.get("durees", {})
            for d, s in par_pilote.items():
                table.setdefault(d, {})[module] = s
        if not table.get(driver):
            table = None
    # #1476 : pour le découpage de la CI, la table statique (mesurée sur la
    # suite complète, tous les modules) comble les trous de la carte ; quand la
    # carte connaît une durée, c'est son dernier relevé qui fait foi (L148
    # stage 6, `test_plan_weights_read_the_english_key`). L'ordre inverse
    # (statique prioritaire) écrasait la mesure de la carte par un chiffre plus
    # ancien et cassait ce contrat.
    # #2397 : la table ne comble ces trous qu'à l'échelle de la carte (sous
    # couverture) : son `surcout` la convertit, au lieu de mélanger une durée
    # pleine suite et une durée sous couverture dans le même découpage.
    # #3754 : le dernier relevé gagne. Une table régénérée depuis une ci-full
    # réelle (clé `_generated`) est plus proche des durées du job que la carte
    # sous couverture : elle passe devant, et la carte ne comble que les
    # modules qu'elle ne mesure pas. Tant que la carte est plus récente, le
    # comportement de #1476 est inchangé.
    mesurees = (json.loads(parts.TABLE.read_text(encoding="utf-8"))
                if parts.TABLE.exists() else {})
    statique = {d: dict(v) for d, v in mesurees.items()
                if isinstance(v, dict) and d != "tests"}
    if statique and _table_fresh(mesurees, card):
        complete = {d: {m: (float(v) if isinstance(v, (int, float)) else v)
                        for m, v in valeurs.items()}
                    for d, valeurs in statique.items()}
        # #11077 : la table est à l'échelle du job (durées de flux) ; une
        # durée de carte qui comble un trou est sous couverture, donc à
        # l'échelle de la carte : on la convertit par l'inverse du surcoût
        # relevé, jamais l'inverse (la table ne subit plus le surcoût).
        for d, valeurs in (table or {}).items():
            cible = complete.setdefault(d, {})
            facteur = _overhead(card, d)
            for module, duree in valeurs.items():
                if module not in cible and isinstance(duree, (int, float)) \
                        and not isinstance(duree, bool):
                    cible[module] = float(duree) / facteur if facteur > 0 else float(duree)
                else:
                    cible.setdefault(module, duree)
        table = complete
    elif table is not None and statique:
        complete = {}
        for d, valeurs in statique.items():
            facteur = _overhead(card, d)
            complete[d] = {m: (float(v) * facteur if isinstance(v, (int, float)) else v)
                           for m, v in valeurs.items()}
        for d, valeurs in table.items():
            complete.setdefault(d, {}).update(valeurs)
        table = complete
    weighed, _ = parts.weight(modules, driver, table)
    return weighed


def split_weights(modules: list[str], driver: str, card: dict | None) -> dict[str, float]:
    """#7590/#11077 : poids de découpage mesurés par module, sans couverture.

    La table `tests/parts/durees.json` est la référence : elle est régénérée
    depuis des runs de paquet réels (somme des durées de flux par module,
    #11077), donc déjà à l'échelle du job et de ses parts. Elle n'est plus
    convertie par le `surcout` de la carte (#2397) : ce rapport mélangeait le
    surcoût de couverture et la charge de la CI, et le moindre module absent
    faisait multiplier TOUTE la table par un facteur arbitraire (0,26 pour
    psycopg le 23/12, soit des parts estimées 4 à 5 fois trop légères).
    La carte ne comble que les modules que la table ne connaît pas ; sa durée
    est mesurée sous couverture, à l'échelle de la carte : on la divise par
    le `surcout` du pilote pour la ramener à l'échelle du job. Sans carte ou
    sans relevé de surcoût, la valeur de carte reste telle quelle.
    """
    mesurees = (json.loads(parts.TABLE.read_text(encoding="utf-8"))
                if parts.TABLE.exists() else {})
    statique = {d: dict(v) for d, v in mesurees.items()
                if isinstance(v, dict) and d != "tests"}
    complete: dict[str, dict[str, float]] = {}
    for d, valeurs in statique.items():
        complete[d] = {m: (float(v) if isinstance(v, (int, float)) else v)
                       for m, v in valeurs.items()}
    for module, info in (card or {}).get("modules", {}).items():
        par_pilote = info.get("durations")
        if par_pilote is None:
            par_pilote = info.get("durees", {})
        for d, duree in par_pilote.items():
            if not isinstance(duree, (int, float)) or isinstance(duree, bool):
                continue
            cible = complete.setdefault(d, {})
            if module in cible:
                continue
            facteur = _overhead(card, d)
            cible[module] = float(duree) / facteur if facteur > 0 else float(duree)
    weighed, _ = parts.weight(modules, driver, complete)
    return weighed


def psql_full_weights(modules: list[str], card: dict | None) -> dict[str, float]:
    """#6437 : poids du nocturne psql, mesurés sur la suite complète.

    Hors nocturne, le découpage psql s'appuie sur la carte (mesurée sous
    couverture) et sur la table `psql` (d'avant #5629) : ces deux sources
    annonçaient 16 parts égales quand le run 42460885729 en a mesuré de
    5 406 à 13 500 s, d'où cinq parts coupées au plafond de 60 min. Le même
    run a mesuré la suite entière sous psql et sous la charge de la CI ;
    `tests/parts/durees.json` garde ces secondes par module dans `psql_full`.
    Ce sont elles qui équilibrent les parts du nocturne. `psql` comble les
    modules que ce run n'a pas atteints (coupés, ou postérieurs) ; sans table
    `psql_full` (arbre ancien, autre projet), le découpage habituel reste.
    """
    mesurees = (json.loads(parts.TABLE.read_text(encoding="utf-8"))
                if parts.TABLE.exists() else {})
    pleine = mesurees.get("psql_full") if isinstance(mesurees, dict) else None
    if not isinstance(pleine, dict) or not pleine:
        return weights(modules, "psql", card)
    # La table `psql` d'abord : ses modules non atteints par le run gardent
    # leur mesure ; `psql_full` écrase les autres, y compris la valeur
    # prudente d'un module d'une part coupée.
    reference = {m: float(v) for m, v in (mesurees.get("psql") or {}).items()
                 if isinstance(v, (int, float))}
    reference.update({m: float(v) for m, v in pleine.items()
                      if isinstance(v, (int, float))})
    weighed, _ = parts.weight(modules, "psql", {"psql": reference})
    return weighed


def psql_full_count(weighed: dict[str, float]) -> int:
    """#8291 : le nombre de parts du nocturne psql — 16 au moins, relevé
    tant que la plus lourde dépasse la cible sous le plafond du job.
    #8292 : borné par la fenêtre d'admission 06Z (`PSQL_FULL_PARTS_MAX`),
    pas par le seul plafond d'une part."""
    return parts.nombre_de_parts(weighed, PSQL_FULL_PARTS_MIN, PSQL_FULL_PLAFOND_MIN,
                                 PSQL_FULL_PARTS_MAX, debit=PSQL_FULL_DEBIT)


def psql_full_target_s() -> float:
    """#8291 : l'estimation (secondes de tests) qu'une part du nocturne tient
    sous le plafond, avec la marge de `nombre_de_parts`."""
    return PSQL_FULL_PLAFOND_MIN * 60 * parts.MARGE_PLAFOND * PSQL_FULL_DEBIT


def part_target_s(driver: str, debit: float | None = None) -> float:
    """#10243 : l'estimation qu'une part de lot tient sous son plafond.

    `PART_CAP_MIN` est le `timeout-minutes` du job ; `debit` (défaut
    `LOT_PART_DEBIT`, ou #11270 le débit mesuré de l'hôte le plus lent) la
    vitesse d'une part parallèle en secondes d'estimation par seconde de mur,
    et `MARGE_PLAFOND` la marge sous le plafond (la part s'arrête 3 min avant,
    `--echeance`). Le découpage relève les parts jusqu'à `LOT_PARTS_MAX[driver]`
    pour l'éviter ; une part qui resterait au-delà refuse le plan
    (`PlanRefused`), elle serait coupée sans échec."""
    vitesse = LOT_PART_DEBIT if debit is None else debit
    return PART_CAP_MIN[driver] * 60 * parts.MARGE_PLAFOND * vitesse


def lot_part_refusal(driver: str, n: int, weighed: dict[str, float],
                     heavy: float, debit: float | None = None) -> str:
    """#10243 : pourquoi le plan d'un lot ne peut pas borner `driver`.

    Nomme la cause — module insécable au-dessus de la cible, ou
    `LOT_PARTS_MAX` atteint — et la part qui serait coupée à son échéance."""
    vitesse = LOT_PART_DEBIT if debit is None else debit
    target = part_target_s(driver, vitesse)
    biggest = max(weighed, key=weighed.get) if weighed else ""
    causes = []
    if weighed and weighed[biggest] > target:
        causes.append(f"module `{biggest}` alone is ~{weighed[biggest]:.0f} s, "
                      f"above the ~{target:.0f} s target")
    if n >= LOT_PARTS_MAX[driver]:
        causes.append(f"lot parts max ({LOT_PARTS_MAX[driver]}) reached")
    if not causes:
        causes.append("no count up to the lot parts max bounds the heaviest part")
    return (f"{driver}: heaviest part still ~{heavy:.0f} s of tests at "
            f"{vitesse:g} s per wall second, above the ~{target:.0f} s "
            f"target under the {PART_CAP_MIN[driver]} min job cap, after raising "
            f"to {n} part(s) ({'; '.join(causes)}); it would be cut at its "
            f"deadline, so the plan is refused (#10243)")


def calibration_charge(calibration: dict | None, driver: str,
                       hosts: list[str]) -> float | None:
    """#11270 : charge par seconde du pilote sur l'hôte le plus lent.

    La calibration d'un paquet mesure `estimate_s` (échelle statique du plan,
    `split_weights`) par seconde de mur, pour chaque hôte. Le mur d'un run est
    celui de son hôte le plus lent : on garde le minimum des charges des hôtes
    configurés. Une mesure absente ou incomplète ne donne rien (repli)."""
    if not isinstance(calibration, dict) or not calibration.get("applied"):
        return None
    drivers = calibration.get("drivers")
    per_host = drivers.get(driver) if isinstance(drivers, dict) else None
    if not isinstance(per_host, dict) or not hosts:
        return None
    charges = []
    for host in hosts:
        entry = per_host.get(host)
        charge = entry.get("charge_per_s") if isinstance(entry, dict) else None
        if (isinstance(charge, bool) or not isinstance(charge, (int, float))
                or not math.isfinite(charge) or charge <= 0):
            return None
        charges.append(float(charge))
    return min(charges)


def lot_part_debit(driver: str, calibration: dict | None,
                   selected: list[str], weighed: dict[str, float],
                   card: dict | None, hosts: list[str]) -> tuple[float, bool]:
    """#11270 : débit d'une part de lot, calibré sur les paquets frais.

    `weights()` pèse un lot à l'échelle de la carte (`_overhead`) ; la
    calibration est à l'échelle statique du job (`split_weights`). Le rapport
    des deux sommes de la sélection courante ramène la charge mesurée à
    l'échelle du découpage. Le débit ne dépasse jamais `LOT_PART_DEBIT` : la
    calibration ne peut que relever les parts d'un lot, jamais les réduire.
    Sans mesure exploitable, `(LOT_PART_DEBIT, False)`."""
    charge = calibration_charge(calibration, driver, hosts)
    if charge is None:
        return LOT_PART_DEBIT, False
    reference = split_weights(selected, driver, card)
    total_reference = sum(v for v in reference.values()
                          if isinstance(v, (int, float)) and not isinstance(v, bool))
    total_weighed = sum(v for v in weighed.values()
                        if isinstance(v, (int, float)) and not isinstance(v, bool))
    if total_reference <= 0 or total_weighed <= 0:
        return LOT_PART_DEBIT, False
    debit = charge * (total_weighed / total_reference)
    if not math.isfinite(debit) or debit <= 0:
        return LOT_PART_DEBIT, False
    if debit >= LOT_PART_DEBIT:
        return LOT_PART_DEBIT, False
    return debit, True


#: #8549 : la flotte CI n'est pas homogène. Sur les paquets h-10 et h-11
#: (runs 46263017075, 46269383939), toutes les parts partent à t0 et les
#: hôtes sont saturés (PSI cpu 50-97 %, vol nul) : à estimation égale, une
#: part dure 20-25 min sur un EPYC 7402P et 30-37 min sur un EPYC 7401P, soit
#: une vitesse relative ~0,66 ; le mur du paquet est celui des hôtes lents.
#: #10055 : le placement des VM change (le 8/12, ci-2 sur 7401P est 2,0 à
#: 2,2 fois plus lente que ci-1/ci-3 sur 7402P ; le 7/12, c'était l'inverse),
#: d'où une table de vitesses remesurée, dans le fichier ou la variable.
#: La variable de dépôt `AMEESH_CI_HOSTS` (JSON
#: `{"<étiquette>": {"runners": N, "speed": v}}`) décrit les hôtes ; pour un
#: paquet ou une release, chaque pilote reçoit alors la même proportion des
#: places de chaque hôte, ses parts sont pesées par la vitesse de leur place
#: (les lourdes vers l'hôte rapide) et chaque part porte l'étiquette de son
#: hôte (`<pilote>_hosts`, lue par `runs-on` dans le pool prioritaire).
#: Variable absente ou illisible : parts égales, sans étiquette, comme avant.
HOSTS_VAR = "AMEESH_CI_HOSTS"
#: #9847 — le fichier de vitesses livré avec le dépôt : sans variable de
#: dépôt, le routage s'active sur ces mesures (paquet, release, main
#: prioritaire) ; la variable `AMEESH_CI_HOSTS` le remplace quand elle est
#: posée (réglage sans PR, retour arrière immédiat).
HOSTS_FILE = REPO / "tests" / "parts" / "hotes.json"
_HOST_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def host_slots(raw: str | None,
               name: str = HOSTS_VAR) -> tuple[list[tuple[str, float]], str]:
    """#8549 — les places de runner `(étiquette, vitesse)`, les plus rapides
    d'abord, lues de `AMEESH_CI_HOSTS` ; `[]` et la raison si la valeur est
    illisible (vide : `[]` sans raison). `name` nomme la source dans la
    raison (la variable, ou le fichier livré #9847)."""
    raw = (raw or "").strip()
    if not raw:
        return [], ""
    #: #9847 — interrupteur explicite, sans PR ni avertissement : `off`
    #: éteint le routage par hôte et le fichier livré (`hosts_from_file`).
    if raw.lower() == "off":
        return [], ""
    try:
        hosts = json.loads(raw)
        if not isinstance(hosts, dict) or not hosts:
            raise ValueError("an object of hosts is expected")
        slots: list[tuple[str, float]] = []
        for label, spec in sorted(hosts.items()):
            if not isinstance(spec, dict):
                raise ValueError(f"host {label!r}: an object is expected")
            runners, speed = spec.get("runners"), spec.get("speed")
            if (not _HOST_LABEL.fullmatch(label) or type(runners) is not int
                    or not 1 <= runners <= 64
                    or isinstance(speed, bool) or not isinstance(speed, (int, float))
                    or not math.isfinite(speed) or not 0 < speed <= 10):
                raise ValueError(f"host {label!r}: {spec!r}")
            slots += [(label, float(speed))] * runners
    except ValueError as exc:
        return [], f"{name} unreadable ({exc}): equal parts, no host label"
    return sorted(slots, key=lambda s: (-s[1], s[0])), ""


def hosts_from_file(path: str | os.PathLike) -> tuple[str, str]:
    """#9847 — la spec d'hôtes du fichier livré (`{"hosts": {...}}`).

    Rend `(json des hôtes, raison)` : le JSON vide et la raison quand le
    fichier est illisible ou n'a pas d'objet `hosts` ; `("", "")` quand il
    est absent (pas de routage, comme avant). Le fichier ne remplace jamais
    la variable `AMEESH_CI_HOSTS`, seulement son absence."""
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except OSError:
        return "", ""
    except ValueError as exc:
        return "", f"{pathlib.Path(path).name} unreadable ({exc}): equal parts, no host label"
    spec = data.get("hosts") if isinstance(data, dict) else None
    if not isinstance(spec, dict) or not spec:
        return "", f"{pathlib.Path(path).name}: no hosts object: equal parts, no host label"
    return json.dumps(spec), ""


#: #10571 — recalibrage automatique des vitesses d'hôtes quand le placement
#: des VM change. Les mesures viennent des paquets **déjà passés** (API
#: Actions en lecture seule : jobs et leur plan), jamais d'un run dédié ni
#: d'un réveil de VM. Pour chaque part réussie d'un paquet routé, la charge
#: estimée (`estimate_s` du plan) divisée par la durée réelle de l'étape
#: `part` donne une charge par seconde ; par pilote et par hôte sa médiane
#: est normalisée sur l'hôte le plus rapide, puis les deux pilotes sont
#: combinés par la médiane. La variable `AMEESH_CI_HOSTS` reste prioritaire
#: (réglage explicite, y compris `off`) ; à défaut, une mesure fraîche
#: remplace les vitesses du fichier livré ; mesure absente, périmée ou
#: incomplète : le fichier livré reste le repli.
#: #10593 — la mesure d'un seul run alterne la surcharge entre ci-1 et ci-2
#: (bruit de mesure et rétroaction de la charge sur la vitesse) : les deux
#: mesures fraîches consécutives d'un même épisode de placement sont lissées
#: par la moyenne arithmétique de leurs vitesses relatives. Un écart de plus
#: de `CALIBRATION_EPISODE_MAX_DRIFT` sur un hôte, ou un hôte le plus rapide
#: différent, signe un changement de matériel : la dernière mesure seule est
#: gardée pour réagir immédiatement. Historique absent, périmé (plus de
#: `CALIBRATION_MAX_AGE_H`), illisible ou d'un autre jeu d'hôtes : la dernière
#: mesure seule, jamais une erreur (le bruit observé sur quatre paquets
#: atteint 22 % sur un couple : le repli est alors la mesure seule, comme
#: avant #10593, jamais pire).
CALIBRATION_SCHEMA = "ameesh-ci-host-measure/1"
CALIBRATION_WORKFLOW = "tests.yml"
CALIBRATION_BRANCH_PREFIXES = ("integration/", "release/")
CALIBRATION_MAX_AGE_H = 24
CALIBRATION_MIN_SAMPLES = 2
CALIBRATION_RUN_LIMIT = 3
CALIBRATION_SMOOTHING_RUNS = 2
CALIBRATION_EPISODE_MAX_DRIFT = 0.20


class CalibrationError(Exception):
    """#10571 : la mesure d'hôtes est absente, périmée ou illisible."""


def _iso_datetime(value) -> datetime.datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _runner_host(runner_name: str, labels: list[str]) -> str:
    """#10571 — l'hôte d'un runner (`ameesh-ci-2-7` → `ameesh-ci-2`)."""
    name = (runner_name or "").strip()
    for label in sorted(labels, key=len, reverse=True):
        suffix = name[len(label) + 1:] if name.startswith(label + "-") else None
        if suffix is not None and suffix.isdigit():
            return label
    return ""


def _part_duration_seconds(job: dict) -> tuple[float, str]:
    """#10571 — durée de l'étape `part` d'un job, sinon du job entier.

    L'étape `part` isole le temps de tests de la mise en place et du ménage
    du job (le temps incompressible) ; la durée du job reste le repli si
    l'étape manque ou n'a pas d'horodatage exploitable."""
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        name = step.get("name") or ""
        if name != "part" and not name.startswith("part "):
            continue
        if step.get("conclusion") not in (None, "success"):
            continue
        start, end = _iso_datetime(step.get("started_at")), _iso_datetime(step.get("completed_at"))
        if start is not None and end is not None and end > start:
            return (end - start).total_seconds(), "step"
    start, end = _iso_datetime(job.get("started_at")), _iso_datetime(job.get("completed_at"))
    if start is not None and end is not None and end > start:
        return (end - start).total_seconds(), "job"
    return 0.0, ""


def measure_run(plan_doc: dict, jobs: list[dict], labels: list[str],
                run_id: int, completed_at: datetime.datetime) -> dict:
    """#10571 — charge par seconde par pilote et par hôte d'un run routé.

    Ne garde que les parts du plan routé dont le job a réussi et dont le
    runner appartient à l'hôte annoncé par le plan ; la charge est
    `estimate_s` du plan (poids statiques du découpage), jamais la durée
    mesurée des tests (qui ralentit avec l'hôte et annulerait le quotient,
    #10064). Exige `CALIBRATION_MIN_SAMPLES` parts par pilote et par hôte,
    pour qu'un run incomplet ne pilote pas la répartition."""
    if not isinstance(plan_doc, dict) or not isinstance(jobs, list):
        raise CalibrationError("plan ou jobs illisibles")
    routing = plan_doc.get("routing")
    if not isinstance(routing, dict) or not routing.get("routed"):
        raise CalibrationError("run sans routage par hôte")
    labels = sorted(set(labels))
    if not labels:
        raise CalibrationError("aucun hôte configuré")
    parts: dict[str, tuple[str, str, float]] = {}
    for driver in ("psql", "psycopg"):
        entries = (plan_doc.get("parts") or {}).get(driver)
        if not isinstance(entries, list):
            raise CalibrationError(f"plan sans parts {driver}")
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            label, host, estimate = entry.get("label"), entry.get("host"), entry.get("estimate_s")
            if (isinstance(label, str) and label and host in labels
                    and not isinstance(estimate, bool)
                    and isinstance(estimate, (int, float))
                    and math.isfinite(estimate) and estimate > 0):
                parts[label] = (driver, host, float(estimate))
    if not parts:
        raise CalibrationError("plan sans part routée exploitable")
    best_jobs: dict[str, dict] = {}
    for job in jobs:
        if not isinstance(job, dict):
            continue
        name = job.get("name")
        if name not in parts or job.get("conclusion") != "success":
            continue
        previous = best_jobs.get(name)
        if previous is None or (job.get("completed_at") or "") >= (previous.get("completed_at") or ""):
            best_jobs[name] = job
    samples: dict[tuple[str, str], list[float]] = {
        (driver, label): [] for driver in ("psql", "psycopg") for label in labels}
    for label, (driver, host, estimate) in parts.items():
        job = best_jobs.get(label)
        if job is None:
            continue
        actual = _runner_host(job.get("runner_name") or "", labels)
        if actual != host:
            continue
        duration, _source = _part_duration_seconds(job)
        if duration <= 0:
            continue
        samples[(driver, host)].append(estimate / duration)
    missing = [
        f"{driver}/{host} ({len(samples[(driver, host)])} < {CALIBRATION_MIN_SAMPLES})"
        for driver in ("psql", "psycopg") for host in labels
        if len(samples[(driver, host)]) < CALIBRATION_MIN_SAMPLES]
    if missing:
        raise CalibrationError("mesures incomplètes: " + ", ".join(missing))
    drivers: dict[str, dict[str, dict]] = {}
    ratios: dict[str, list[float]] = {host: [] for host in labels}
    for driver in ("psql", "psycopg"):
        medians = {host: statistics.median(samples[(driver, host)]) for host in labels}
        fastest = max(medians.values())
        if fastest <= 0:
            raise CalibrationError(f"charge par seconde nulle pour {driver}")
        drivers[driver] = {
            host: {"charge_per_s": round(medians[host], 3),
                   "samples": len(samples[(driver, host)])}
            for host in labels}
        for host in labels:
            ratios[host].append(medians[host] / fastest)
    hosts = {}
    for host in labels:
        speed = round(statistics.median(ratios[host]), 3)
        if not (math.isfinite(speed) and 0 < speed <= 10):
            raise CalibrationError(f"vitesse mesurée invalide pour {host}: {speed!r}")
        hosts[host] = {
            "speed": speed,
            "samples": sum(len(samples[(d, host)]) for d in ("psql", "psycopg")),
        }
    return {
        "schema": CALIBRATION_SCHEMA,
        "run": int(run_id) if isinstance(run_id, int) else run_id,
        "completed_at": completed_at.astimezone(datetime.timezone.utc)
        .isoformat(timespec="seconds").replace("+00:00", "Z"),
        "hosts": hosts,
        "drivers": drivers,
        "cpu_models": routing.get("cpu_models", {}),
    }


def _measure_speeds(measure: dict) -> dict[str, float] | None:
    """#10593 — les vitesses relatives valides d'une mesure, ou None."""
    hosts = measure.get("hosts") if isinstance(measure, dict) else None
    if not isinstance(hosts, dict) or not hosts:
        return None
    speeds = {}
    for label, entry in hosts.items():
        speed = entry.get("speed") if isinstance(entry, dict) else None
        if (isinstance(speed, bool) or not isinstance(speed, (int, float))
                or not math.isfinite(speed) or not 0 < speed <= 10):
            return None
        speeds[label] = float(speed)
    return speeds


def combine_measurements(latest: dict, previous: dict | None,
                         previous_error: str | None = None) -> dict:
    """#10593 — lisse la dernière mesure avec la précédente du même épisode.

    Rend une copie de `latest` dont les vitesses sont la moyenne arithmétique
    des deux mesures fraîches consécutives du même épisode (mêmes hôtes et
    mêmes rôles de vitesse), et dont `smoothing` trace les runs retenus ou
    pourquoi le lissage est écarté. Un changement de matériel se voit à un
    écart de plus de `CALIBRATION_EPISODE_MAX_DRIFT` sur un hôte ou à un hôte
    le plus rapide différent : la dernière mesure seule est alors gardée pour
    réagir sans délai. Sans mesure précédente fraîche et exploitable, la
    dernière mesure est rendue telle quelle (`smoothing.applied` faux) ;
    `previous_error` consigne le motif quand l'historique immédiat a échoué."""
    if not isinstance(latest, dict):
        raise CalibrationError("mesure illisible")
    latest_speeds = _measure_speeds(latest)
    if latest_speeds is None:
        raise CalibrationError("mesure illisible")
    result = dict(latest)

    def alone(why: str, **extra) -> dict:
        info = {"applied": False, "why": why}
        info.update(extra)
        result["smoothing"] = info
        return result

    if previous is None:
        return alone(previous_error or "aucune mesure précédente fraîche")
    prev_speeds = _measure_speeds(previous) if isinstance(previous, dict) else None
    prev_run = previous.get("run") if isinstance(previous, dict) else None
    if prev_speeds is None:
        return alone("mesure précédente illisible", previous_run=prev_run)
    labels = sorted(latest_speeds)
    if sorted(prev_speeds) != labels:
        return alone("jeu d'hôtes différent entre les mesures",
                     previous_run=prev_run)
    if latest.get("cpu_models") != previous.get("cpu_models"):
        return alone("modèles CPU différents entre les mesures", previous_run=prev_run)
    fastest_latest = {h for h in labels
                      if latest_speeds[h] == max(latest_speeds.values())}
    fastest_prev = {h for h in labels
                    if prev_speeds[h] == max(prev_speeds.values())}
    drifts = {h: abs(latest_speeds[h] - prev_speeds[h])
              / max(latest_speeds[h], prev_speeds[h]) for h in labels}
    worst_label = max(labels, key=lambda h: (drifts[h], h))
    worst = drifts[worst_label]
    if fastest_latest != fastest_prev:
        return alone("hôte le plus rapide changé (changement de placement probable)",
                     previous_run=prev_run, max_drift=round(worst, 3))
    if worst > CALIBRATION_EPISODE_MAX_DRIFT:
        return alone(f"changement de placement probable ({worst_label}: écart "
                     f"{worst:.0%} > {CALIBRATION_EPISODE_MAX_DRIFT:.0%})",
                     previous_run=prev_run, max_drift=round(worst, 3))
    hosts = {}
    prev_hosts = previous.get("hosts") if isinstance(previous.get("hosts"), dict) else {}
    for h in labels:
        entry = dict(latest["hosts"][h]) if isinstance(latest.get("hosts"), dict) \
            and isinstance(latest["hosts"].get(h), dict) else {}
        entry["speed"] = round((latest_speeds[h] + prev_speeds[h]) / 2, 3)
        prev_entry = prev_hosts.get(h)
        samples, prev_samples = entry.get("samples"), (
            prev_entry.get("samples") if isinstance(prev_entry, dict) else None)
        if (type(samples) is int and type(prev_samples) is int
                and samples >= 0 and prev_samples >= 0):
            entry["samples"] = samples + prev_samples
        hosts[h] = entry
    result["hosts"] = hosts
    result["smoothing"] = {
        "applied": True,
        "runs": [latest.get("run"), prev_run],
        "speeds": [latest_speeds, prev_speeds],
        "max_drift": round(worst, 3),
    }
    return result


class GitHubCiReader:
    """#10571 — lecture seule des runs, jobs et plans d'un dépôt (API Actions).

    Un jeton en lecture seule (`actions: read`) suffit ; l'URL signée d'un
    artefact est téléchargée sans l'en-tête Authorization (même règle que
    `scripts/ci-agregat.py`). Toute réponse inattendue lève
    `CalibrationError` : le plan retombe alors sur le fichier livré."""

    MAX_ARTIFACT_BYTES = 8 * 1024 * 1024

    def __init__(self, repo: str, token: str, api: str = "https://api.github.com",
                 opener=None, timeout: float = 8.0):
        self.repo = repo
        self.token = token
        self.api = (api or "https://api.github.com").rstrip("/")
        self.opener = opener
        self.timeout = timeout

    def _read(self, path: str) -> bytes:
        request = urllib.request.Request(
            self.api + path,
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "ameesh-ci-host-measure"})
        lire = self.opener or urllib.request.urlopen
        try:
            with lire(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise CalibrationError(f"API HTTP {exc.code} {detail}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise CalibrationError(f"API illisible: {exc}") from exc

    def _json(self, path: str) -> dict:
        try:
            data = json.loads(self._read(path).decode("utf-8"))
        except ValueError as exc:
            raise CalibrationError(f"réponse JSON illisible: {exc}") from exc
        if not isinstance(data, dict):
            raise CalibrationError("réponse API inattendue")
        return data

    def runs(self) -> list[dict]:
        body = self._json(f"/repos/{self.repo}/actions/workflows/"
                          f"{CALIBRATION_WORKFLOW}/runs?status=completed&per_page=30")
        runs = body.get("workflow_runs")
        if not isinstance(runs, list):
            raise CalibrationError("liste des runs illisible")
        return runs

    def jobs(self, run_id: int) -> list[dict]:
        body = self._json(f"/repos/{self.repo}/actions/runs/{int(run_id)}/jobs"
                          "?per_page=100&filter=latest")
        jobs = body.get("jobs")
        total = body.get("total_count")
        if not isinstance(jobs, list) or type(total) is not int or total != len(jobs) \
                or total >= 100:
            raise CalibrationError(f"jobs du run {run_id} illisibles ou tronqués")
        return jobs

    def plan(self, run_id: int) -> dict:
        body = self._json(f"/repos/{self.repo}/actions/runs/{int(run_id)}/artifacts"
                          "?per_page=100")
        artifacts = body.get("artifacts")
        if not isinstance(artifacts, list):
            raise CalibrationError(f"artefacts du run {run_id} illisibles")
        plans = [a for a in artifacts if isinstance(a, dict) and a.get("name") == "plan"
                 and not a.get("expired") and isinstance(a.get("id"), int)]
        if not plans:
            raise CalibrationError(f"artefact plan absent ou expiré pour le run {run_id}")
        artifact = max(plans, key=lambda a: (a.get("created_at") or "", a["id"]))
        data = self._artifact_zip(artifact["id"])
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise CalibrationError(f"archive plan illisible: {exc}") from exc
        names = [n for n in archive.namelist()
                 if n == "plan.json" or n.endswith("/plan.json")]
        if not names:
            raise CalibrationError(f"plan.json absent de l'artefact du run {run_id}")
        try:
            plan_doc = json.loads(archive.read(names[0]).decode("utf-8"))
        except (ValueError, KeyError) as exc:
            raise CalibrationError(f"plan.json illisible: {exc}") from exc
        if not isinstance(plan_doc, dict):
            raise CalibrationError("plan.json inattendu")
        return plan_doc

    def _artifact_zip(self, artifact_id: int) -> bytes:
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        request = urllib.request.Request(
            f"{self.api}/repos/{self.repo}/actions/artifacts/{int(artifact_id)}/zip",
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "ameesh-ci-host-measure"})
        try:
            response = urllib.request.build_opener(_NoRedirect()).open(
                request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if exc.code != 302:
                raise CalibrationError(f"artefact: HTTP {exc.code}") from exc
            location = exc.headers.get("Location", "")
            parsed = urllib.parse.urlsplit(location)
            if (parsed.scheme != "https" or not parsed.netloc
                    or parsed.username or parsed.password):
                raise CalibrationError("artefact: redirection invalide") from exc
            response = urllib.request.urlopen(location, timeout=self.timeout)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise CalibrationError(f"artefact illisible: {exc}") from exc
        with response:
            data = response.read(self.MAX_ARTIFACT_BYTES + 1)
        if len(data) > self.MAX_ARTIFACT_BYTES:
            raise CalibrationError("artefact plan tronqué")
        return data


def measure_from_reader(reader, labels: list[str], now: datetime.datetime,
                        max_age_h: float = CALIBRATION_MAX_AGE_H,
                        limit: int = CALIBRATION_RUN_LIMIT,
                        current_run: int | None = None) -> dict:
    """#10571/#10593 — les mesures fraîches des paquets routés les plus récents.

    Ne lit que des runs terminés sur `integration/**` ou `release/**` (les
    paquets et releases normaux), les plus récents d'abord ; un run plus
    vieux que `max_age_h` arrête la recherche (mesures périmées). Les
    artefacts/jobs d'un run illisible ou incomplet sont consignés et le run
    précédent est essayé, au plus `limit` runs. La première mesure
    exploitable est la dernière ; seul le run immédiatement précédent est
    essayé comme historique du même épisode : s'il est frais et lisible, il
    la lisse (#10593), sinon la dernière mesure reste seule sans chercher de
    run plus ancien."""
    candidates = []
    for run in reader.runs():
        if not isinstance(run, dict):
            continue
        branch = run.get("head_branch") or ""
        if not isinstance(branch, str) or not branch.startswith(CALIBRATION_BRANCH_PREFIXES):
            continue
        completed = _iso_datetime(run.get("updated_at") or run.get("completed_at"))
        run_id = run.get("id")
        if (completed is None or type(run_id) is not int or run_id <= 0
                or (current_run is not None and run_id == current_run)):
            continue
        candidates.append((completed, run_id, run))
    if not candidates:
        raise CalibrationError("aucun run de paquet terminé trouvé")
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    now = now.astimezone(datetime.timezone.utc)
    if (now - candidates[0][0]).total_seconds() / 3600.0 > max_age_h:
        age = (now - candidates[0][0]).total_seconds() / 3600.0
        raise CalibrationError(f"mesures périmées (dernier paquet il y a {age:.1f} h "
                               f"> {max_age_h:g} h)")
    best: list[dict] = []
    previous_error: str | None = None
    last_error = "aucune mesure exploitable"
    for completed, run_id, _run in candidates[:max(1, int(limit))]:
        age_h = (now - completed).total_seconds() / 3600.0
        if age_h > max_age_h:
            break
        try:
            measurement = measure_run(reader.plan(run_id), reader.jobs(run_id),
                                      labels, run_id, completed)
        except Exception as exc:  # noqa: BLE001 - la calibration ne casse jamais le plan
            detail = (str(exc) if isinstance(exc, CalibrationError)
                      else f"{type(exc).__name__}: {exc}")
            if best:
                # Premier échec du seul historique considéré : pas de run plus
                # ancien (un changement de placement intermédiaire resterait
                # sinon masqué).
                previous_error = (f"historique immédiat illisible ou incomplet "
                                  f"(run {run_id}: {detail})")
                break
            last_error = f"run {run_id}: {detail}"
            continue
        best.append(measurement)
        if len(best) >= CALIBRATION_SMOOTHING_RUNS:
            break
    if not best:
        raise CalibrationError(last_error)
    return combine_measurements(best[0], best[1] if len(best) > 1 else None,
                                previous_error=previous_error)


def apply_calibration(spec_json: str, calibration: dict,
                      now: datetime.datetime) -> tuple[str, dict]:
    """#10571 — vitesses du fichier remplacées par une mesure fraîche.

    Rend `(spec json, info)` ; `info["applied"]` dit si les vitesses ont été
    remplacées (les runners et les autres champs du fichier sont conservés).
    Une mesure de plus de `CALIBRATION_MAX_AGE_H` ou sans vitesse valide
    pour chaque hôte du fichier n'est pas appliquée : le fichier reste le
    repli."""
    try:
        base = json.loads(spec_json) if isinstance(spec_json, str) else spec_json
    except ValueError as exc:
        return spec_json, {"applied": False, "why": f"spec d'hôtes illisible ({exc})"}
    if not isinstance(base, dict) or not base:
        return spec_json, {"applied": False, "why": "spec d'hôtes vide"}
    if not isinstance(calibration, dict) or calibration.get("schema") != CALIBRATION_SCHEMA:
        return spec_json, {"applied": False, "why": "mesure illisible (schéma inattendu)"}
    completed = _iso_datetime(calibration.get("completed_at"))
    if completed is None:
        return spec_json, {"applied": False, "why": "mesure sans horodatage lisible"}
    now = now.astimezone(datetime.timezone.utc)
    age_h = (now - completed).total_seconds() / 3600.0
    if age_h > CALIBRATION_MAX_AGE_H:
        return spec_json, {"applied": False,
                           "why": f"mesures périmées ({age_h:.1f} h > {CALIBRATION_MAX_AGE_H} h)"}
    if age_h < -1.0:
        return spec_json, {"applied": False,
                           "why": "mesure datée dans le futur (horloge à vérifier)"}
    hosts = calibration.get("hosts")
    if not isinstance(hosts, dict):
        return spec_json, {"applied": False, "why": "mesure sans hôtes"}
    merged = {}
    invalid = []
    speeds = {}
    for label, spec in base.items():
        entry = hosts.get(label)
        speed = entry.get("speed") if isinstance(entry, dict) else None
        if (not isinstance(spec, dict) or isinstance(speed, bool)
                or not isinstance(speed, (int, float))
                or not math.isfinite(speed) or not 0 < speed <= 10):
            invalid.append(label)
            continue
        merged[label] = {**spec, "speed": float(speed)}
        speeds[label] = round(float(speed), 3)
    if invalid:
        return spec_json, {"applied": False,
                           "why": "hôtes sans mesure valide: " + ", ".join(sorted(invalid))}
    info = {"applied": True, "run": calibration.get("run"),
            "completed_at": calibration.get("completed_at"),
            "age_h": round(max(0.0, age_h), 2), "speeds": speeds}
    if isinstance(calibration.get("drivers"), dict):
        info["drivers"] = calibration["drivers"]
    if isinstance(calibration.get("smoothing"), dict):
        info["smoothing"] = calibration["smoothing"]
    if isinstance(calibration.get("cpu_models"), dict):
        info["cpu_models"] = calibration["cpu_models"]
    return json.dumps(merged), info


def fetch_calibration(base_spec: str, hosts_file, hosts_measured: dict | None,
                      calibration_fetcher, now: datetime.datetime
                      ) -> tuple[dict, list[tuple[str, float]] | None]:
    """#10571/#11270 : lit et applique la mesure d'hôtes, sans lever.

    Rend `(info, places fusionnées)` ; les places ne sont rendues que si la
    mesure est appliquée (le fichier reste le repli sinon)."""
    measured = hosts_measured
    error = ""
    if measured is None:
        try:
            measured = calibration_fetcher(json.loads(base_spec), now)
        except CalibrationError as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - repli sur le fichier livré
            error = f"{type(exc).__name__}: {exc}"
    if error:
        return {"applied": False, "why": error}, None
    if measured is None:
        return {"applied": False, "why": "aucune mesure exploitable"}, None
    merged, info = apply_calibration(base_spec, measured, now)
    if info.get("applied"):
        merged_slots, merged_why = host_slots(
            merged, name=pathlib.Path(hosts_file).name if hosts_file else "mesures")
        if merged_slots and not merged_why:
            return info, merged_slots
        return {"applied": False, "why": merged_why or "mesure illisible"}, None
    return info, None


def cpu_model_speeds(models: dict[str, str], fallback: dict[str, float]) -> dict[str, float]:
    """Use known CPU performance for responding hosts; preserve other speeds.

    The relative throughput comes from the measured 7401P/7402P placement
    comparison. Unknown and missing models retain the caller's fallback.
    #11444 : médiane psql charge_per_s de 23 placements (21-29/12) : 7402P
    5,0-5,5 (5 placements), 7401P 2,9-4,0, médiane 3,2 : 0,62, pas 0,75.
    """
    result = dict(fallback)
    speeds = {"7401P": 0.62, "7402P": 1.0}
    for host in result:
        model = models.get(host, "")
        if not isinstance(model, str):
            continue
        match = re.search(r"\bEPYC\s+(7401P|7402P)\b", model, re.IGNORECASE)
        if match:
            result[host] = speeds[match.group(1).upper()]
    return result


def routed_hosts(plan: dict) -> list[str]:
    """Return only hosts actually assigned a part by the preliminary plan."""
    return sorted({part["host"] for parts_ in plan.get("parts", {}).values()
                   for part in parts_ if part.get("host")})


def deal_slots(slots: list[tuple[str, float]],
               counts: dict[str, int]) -> dict[str, list[tuple[str, float]]]:
    """#8549 — les places, des plus rapides aux plus lentes, données tour à
    tour au pilote le moins servi par rapport à son nombre de parts : chaque
    pilote reçoit la même proportion de places de chaque hôte. Les durées
    estimées de psql et de psycopg ne sont pas à la même échelle (h-11 du
    08/12 : ~0,27 s de mur par seconde estimée pour psql, ~0,43 pour psycopg
    sur ci-1) ; le découpage 12 + 12 les équilibre déjà entre pilotes, et ce
    partage garde cet équilibre (#10060 : 13 psql + 11 psycopg donnerait cinq
    parts psql et trois psycopg à ci-3, et rendrait psycopg le mur)."""
    dealt: dict[str, list[tuple[str, float]]] = {d: [] for d in counts}
    for slot in slots[:sum(counts.values())]:
        driver = min((d for d in counts if len(dealt[d]) < counts[d]),
                     key=lambda d: (len(dealt[d]) / counts[d], d))
        dealt[driver].append(slot)
    return dealt


def split_by_speed(weighed: dict[str, float], speeds: list[float]) -> list[list[str]]:
    """#8549 — plus lourd d'abord, dans la part qui finirait le plus tôt à la
    vitesse de sa place (à égalité : la première) ; vitesses égales : le
    découpage de `parts.split`."""
    loads = [0.0] * len(speeds)
    content: list[list[str]] = [[] for _ in speeds]
    for m in sorted(weighed, key=lambda m: (-weighed[m], m)):
        i = min(range(len(speeds)), key=lambda i: ((loads[i] + weighed[m]) / speeds[i], i))
        loads[i] += weighed[m]
        content[i].append(m)
    return [sorted(c) for c in content]


def split(modules: list[str], driver: str, n: int, card: dict | None,
          classes: dict[str, tuple[str, str]],
          weighed: dict[str, float] | None = None,
          slots: list[tuple[str, float]] | None = None) -> list[dict]:
    if not modules:
        return []
    if weighed is None:
        weighed = weights(modules, driver, card)
    routed = bool(slots) and len(slots) == n
    split_ = (split_by_speed(weighed, [speed for _, speed in slots]) if routed
              else parts.split(weighed, n))
    result = []
    for i, part in enumerate(split_, 1):
        if part:
            entry = {"part": i, "of": n, "label": f"{driver} {i}/{n}",
                     "modules": parts.order(part, weighed, classes),
                     "estimate_s": round(sum(weighed[m] for m in part), 1)}
            if routed:
                entry["host"], entry["speed"] = slots[i - 1]
            result.append(entry)
    return result


def _branch(ref: str | None) -> str:
    """A branch name, from `GITHUB_BASE_REF`/`GITHUB_HEAD_REF` or `refs/heads/…`."""
    ref = ref or ""
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def _env_ref(name: str, value: str | None) -> str:
    """The explicit branch ref, or the environment's (`GITHUB_*`)."""
    return os.environ.get(name, "") if value is None else value


def release_pr(base_ref: str | None = None, head_ref: str | None = None) -> str:
    """Why this pull request is a release one (canon §3), or "".

    A source or target branch under `release/**` or `integration/**` is a
    release PR: the full suite (psycopg whole, psql pilot list + contract,
    #3749), no version/documentation fast lane and never a lot's impacted
    selection — the target of a lot PR, `main`, keeps the selection. The reason goes to the plan and the summary.
    """
    for role, ref in (("target", _branch(base_ref)), ("source", _branch(head_ref))):
        if ref.startswith(RELEASE_PREFIXES):
            return (f"{role} branch {ref}: release/** and integration/** run the "
                    f"full suite (canon §3)")
    return ""


def lot_selection(lot: bool, state: dict, modules: list[str],
                  classes: dict[str, tuple[str, str]],
                  release: str = "") -> tuple[list[str] | None, str]:
    """Modules a lot CI runs (L1211, canon §3): impacted plus contract.

    `lot` is true for a pull request whose source and target are lot branches
    *and* for the CI dispatched at freeze (`--mode lot`, #1343): both run the
    impacted modules and the contract, one part per driver.

    `None` means the full suite: a branch that is not a lot (`main`,
    `release/**`, the package integration branch), a release pull request
    (`release`, `release_pr`), or a doubt the plan cannot decide through —
    no usable map, a selection that is not safe (unmeasured blocks no test is
    guaranteed to load, test infrastructure, a removed file), an empty
    contract list. A stale map is not a doubt any more (#3450): it keeps its
    own-diff judgement and the contract. The reason goes to the summary.
    """
    if not lot:
        return None, "main, release/** and the integration branch run the full suite"
    if release:
        return None, release
    contract = [m for m in state.get("contract", []) if m in modules]
    if not contract:
        return None, "contract list (tests/parts/toujours.txt) empty or unreadable"
    if not (state.get("map") and state["map"].get("used")):
        unsure = state.get("unsure") or ["no map"]
        return None, f"map not usable ({unsure[0]})"
    #: #3450 : `lot_safe` est la sûreté d'une sélection réduite pour un lot
    #: (âge périmé admis) ; les états antérieurs au champ retombent sur
    #: `phase2_safe`, qui en est la version stricte.
    if not state.get("lot_safe", state.get("phase2_safe")):
        return None, f"selection unsure ({state.get('phase2_why') or 'no reason'})"
    return sorted({m for m in modules if classes[m][0] in ("P0", "P1")}
                  | set(contract)), ""


def lot_part_count(driver: str, modules: list[str], card: dict | None) -> int:
    """Parts of a lot branch for `driver` (L1211): one, plus one per
    `PR_TARGET_PART_S` of estimate; `make_plan` caps it at `PARTS`."""
    if not modules:
        return 1
    estimate = sum(weights(modules, driver, card).values())
    return max(1, math.ceil(estimate / PR_TARGET_PART_S))


#: the branch whose documentation-only pushes take the fast lane (L161a)
DOC_PUSH_REF = "main"
#: git's null object id: `github.event.before` of a branch created by the push
NULL_SHA = "0" * 40


def pushed_range(base: str, head: str, repo: pathlib.Path = REPO) -> bool:
    """True if `base` is the tip before a push to `head` (fast-forward).

    `github.event.before` on a branch created by the push is the null sha,
    and a rewritten history leaves a tip that is not an ancestor: both keep
    the full suite."""
    if base in ("", NULL_SHA) or not re.fullmatch(r"[0-9a-fA-F]{40}", base):
        return False
    return is_ancestor(base, head, repo)


def nature(event: str, base: str = "HEAD^1", head: str = "HEAD",
           repo: pathlib.Path = REPO, ref: str = "") -> dict:
    """Version-only pull request (L157), documentation-only change (L161a).

    On a push, `base` is the tip before the push (`github.event.before`), so
    the diff covers every pushed commit. Only a push to `main` takes the
    documentation lane: a push to a release branch keeps the full suite, and
    version-only stays a pull-request rule (a pushed version always runs)."""
    out = {"version_only": False, "docs_only": False, "why": "not a pull request"}
    if event == "push":
        if ref.removeprefix("refs/heads/") != DOC_PUSH_REF:
            out["why"] = f"push to {ref or 'an unknown ref'}: full suite"
            return out
        if not pushed_range(base, head, repo):
            out["why"] = ("pushed range unknown (new branch or rewritten history): "
                          "full suite")
            return out
    elif event != "pull_request":
        return out
    try:
        names = _git(repo, "diff", "--name-only", "--no-renames", base, head).splitlines()
        patch = _git(repo, "diff", "-U0", base, head, "--", version_only.VERSION_FILE)
    except (OSError, subprocess.CalledProcessError) as exc:
        out["why"] = f"diff unreadable ({exc})"
        return out
    version_why = ""
    if event == "pull_request":
        out["version_only"], version_why = version_only.version_only(names, patch)
    out["docs_only"], doc_why = version_only.docs_only(names)
    out["why"] = version_why if out["version_only"] else doc_why
    out["files"] = names
    return out


# -- paquet : une seule suite par tête (canon §12) --------------------------
#
# Une poussée sur la branche d'intégration d'un paquet et la PR ouverte sur
# cette branche déclenchaient deux suites complètes, deux runs portant le même
# check requis `tests` sur la même tête : annuler l'un laissait l'agrégat rouge
# de l'autre (incident #1342, PR #1050 bloquée par le `tests` du run push
# annulé). tests.yml ne se déclenche plus sur `push integration/**` ; le
# portier .github/workflows/paquet.yml lit les PR ouvertes et n'appelle la
# suite que si aucune ne couvre la tête exacte. La décision ne regarde jamais
# un run : aucune réussite n'est déduite de l'existence d'un autre run.

#: préfixe des branches d'intégration de paquet (canon §12)
PACKAGE_PREFIX = "integration/"
#: la base d'une PR de paquet (canon §12)
PR_BASE = "main"
#: une PR dont la source ou la cible est sous ces préfixes est une PR de
#: release : elle déclenche tests.yml (canon §3)
PR_BASE_PREFIXES = ("release/", "integration/")


def pr_base_covered(base: str | None) -> bool:
    """True si une PR sur cette base déclenche tests.yml (canon §3, §12)."""
    base = (base or "").strip()
    return base == PR_BASE or base.startswith(PR_BASE_PREFIXES)


def couverture_decision(pulls, sha: str) -> dict:
    """La PR ouverte qui couvre exactement la tête `sha`, sinon rien.

    Ne lit que des PR ouvertes : aucune lecture de run, donc aucune réussite
    déduite d'un autre run. Une PR dont la tête n'est pas ce commit exact ne
    couvre pas la poussée (une nouvelle tête reprend sa décision), et une PR
    dont la base ne déclenche pas tests.yml ne couvre rien : dans tous les
    autres cas la suite tourne (repli sûr).
    """
    sha = (sha or "").strip()
    same_head = []
    for pr in pulls or []:
        if (pr.get("state") or "open") != "open":
            continue
        head = ((pr.get("head") or {}).get("sha") or "").strip()
        if head != sha:
            continue
        same_head.append(pr)
        base = (pr.get("base") or {}).get("ref") or ""
        if not pr_base_covered(base):
            continue
        number = pr.get("number")
        return {"covered": True, "pr": number,
                "why": f"PR #{number} (base {base}) couvre la tête {sha[:12]}"}
    if same_head:
        pr = same_head[0]
        base = (pr.get("base") or {}).get("ref") or "?"
        return {"covered": False, "pr": None,
                "why": (f"PR #{pr.get('number')} est sur cette tête mais sa base "
                        f"{base} ne déclenche pas tests.yml : la suite tourne")}
    if pulls:
        return {"covered": False, "pr": None,
                "why": "PR ouvertes mais aucune sur cette tête exacte : la suite tourne"}
    return {"covered": False, "pr": None,
            "why": "aucune PR ouverte sur cette branche : la suite tourne"}


def pulls_open(repo: str, branch: str, api: str, token: str, opener=None) -> list:
    """Les PR ouvertes dont la tête est `branch` (API GitHub, lecture seule).

    `head=owner:branch` filtre côté serveur ; 100 par page suffit pour une
    branche d'intégration, et une lecture incomplète fait tourner la suite
    (jamais l'inverse). Une erreur d'API ou de réseau remonte à l'appelant,
    qui la traduit en repli sûr.
    """
    owner = repo.split("/", 1)[0]
    query = urllib.parse.urlencode({"state": "open", "head": f"{owner}:{branch}",
                                    "per_page": "100"})
    url = f"{api.rstrip('/')}/repos/{repo}/pulls?{query}"
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ameesh-tests-plan",
    })
    lire = opener or urllib.request.urlopen
    with lire(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"payload inattendu ({type(data).__name__})")
    return data


def couverture_texte(out: dict, ref: str) -> str:
    """Le résumé lisible de la décision, pour le journal du portier."""
    etat = "couverte" if out["covered"] else "non couverte"
    suite = ("la suite complète est portée par le run `pull_request` de tests.yml"
             if out["covered"] else
             "la suite complète tourne dans ce run (`paquet.yml`)")
    return f"poussée {ref} : {etat} — {out['why']}\n{suite}\n"


def couverture(args) -> int:
    """Le portier `paquet.yml` : la poussée est-elle couverte par une PR ?

    Repli sûr : contexte incomplet, ref hors `integration/**`, API illisible
    ou non listée — la suite tourne, jamais l'inverse. Sortie toujours 0 :
    l'échec du portier ne doit pas supprimer la validation de la branche.
    """
    out = {"covered": False, "pr": None, "why": ""}
    branch = (args.ref or "").removeprefix("refs/heads/")
    if not (args.repo and branch and args.sha):
        out["why"] = "contexte incomplet (repo, ref ou sha) : la suite tourne"
    elif not branch.startswith(PACKAGE_PREFIX):
        out["why"] = f"poussée hors {PACKAGE_PREFIX}** : rien à dédupliquer"
    else:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        try:
            pulls = pulls_open(args.repo, branch, args.api, token)
            out = couverture_decision(pulls, args.sha)
        except Exception as exc:  # noqa: BLE001 - repli sûr : la suite tourne
            out = {"covered": False, "pr": None,
                   "why": (f"PR illisibles ({type(exc).__name__}: {exc}) : "
                           "la suite tourne")}
    text = couverture_texte(out, args.ref or branch)
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"covered={'true' if out['covered'] else 'false'}\n")
            fh.write(f"covered_pr={out['pr'] if out['pr'] is not None else ''}\n")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(f"### Couverture de la poussée\n\n{text}")
    print(text, end="")
    return 0


def doc_readers(classes: dict, card: dict,
                modules: list[str]) -> tuple[list[str], list[str]]:
    """Readers of a documentation-only change, judged with a usable map: the
    declared ones (`tests/parts/lecteurs-doc.txt`) plus every P0 or P1 module
    of the plan (data readers, listers of a directory where a document
    appeared or vanished); and those of them that need the database, which
    the doc-readers job (no Postgres) cannot run."""
    declared = {n.split(".", 1)[1] for n in version_only.doc_readers()}
    measured = {m for m, c in classes.items() if c[0] in ("P0", "P1")}
    # a P0 module is unknown to the map: whether it needs the database is unknown too
    db = sorted(m for m in measured - declared if m in modules
                and (m in _db_modules(card) or classes[m][0] == "P0"))
    return sorted(m for m in declared | measured if m in modules), db


def make_plan(event: str, card: dict | None, now: datetime.datetime | None = None,
              head: str = "HEAD", repo: pathlib.Path = REPO,
              base: str = "HEAD^1", ref: str = "",
              base_ref: str | None = None, head_ref: str | None = None,
              mode: str = "auto", psql_full: bool = False,
              reuse: bool = False, reuse_detail: str = "",
              contract_policy="configured", project: str = "ameesh",
              hosts: str = "", hosts_file: str | os.PathLike | None = None,
              priority: bool | None = None,
              hosts_measured: dict | None = None,
              calibration_fetcher=None, cpu_models: dict | None = None,
              routed_plan: dict | None = None, prio_prs: str | None = None) -> dict:
    """The plan of one run; `mode` says which CI this is (canon §3).

    `auto` (default): inferred from the event, as before — a pull request
    whose source and target are lot branches runs impacted + contract, a
    release pull request and every `push` run the full suite. `lot`: the CI
    requested at freeze (#1343, the `ci-lot-<sha>` label): impacted + contract,
    never the version-only or documentation-only lane, so a green `tests` on
    the frozen head always means the tests ran. `full`: the whole suite, for a
    release or an explicit `--full` request (#1343, `ci-full-<sha>`), never a
    lane that skips the tests either.

    #3749 : outside a lot, psql runs its pilot list and the contract, not the
    whole suite; `psql_full` (the night run) gives psql every module and
    psycopg no part.

    #5729 : `reuse` porte la preuve d'arbre qualifié du job `qualification`
    (scripts/ci/qualified-tree.py). Sur un push de `main` seulement, il vide
    les deux plans de parts : la tête a déjà passé la suite complète sur le
    même arbre dans le run `tests` de sa PR de paquet. Partout ailleurs, ou
    sans preuve, le plan ordinaire (suite complète) s'applique.

    #6186 : `project` nomme le projet dont le canon déclare le registre de
    contrats (`projects.<projet>.contract_selection.registry`) ; il vient de
    `--project` ou d'`AMEESH_PROJECT`, jamais d'un littéral du moteur.

    #10571 : quand le routage vient du fichier livré (pas de la variable
    `AMEESH_CI_HOSTS`), `calibration_fetcher(hosts, now)` (ou une mesure déjà
    lue dans `hosts_measured`) fournit les vitesses mesurées des paquets
    précédents ; une mesure fraîche remplace les vitesses du fichier, sinon
    le fichier reste le repli (mesure absente, périmée ou illisible).
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    base_ref = _env_ref("GITHUB_BASE_REF", base_ref)
    head_ref = _env_ref("GITHUB_HEAD_REF", head_ref)
    release = release_pr(base_ref, head_ref) if event == "pull_request" else ""
    pr = event == "pull_request"
    #: #7590 : la résolution des blocs sans mesure par l'import graph ne sert
    #: qu'à la sélection impactés + contrat d'un lot. Quand la suite est déjà
    #: complète (paquet, main, release, nocturne, dispatch), le plan n'a aucun
    #: test à omettre : on ne paie pas le parcours AST de tous les fichiers.
    partial_suite = ((mode == "lot" or (mode == "auto" and pr))
                     and not release and not psql_full)
    if mode == "lot":
        #: #1343 : une demande de lot sur `release/**` ou `integration/**` ne
        #: prend jamais la sélection impactés+contrat — ces branches gardent la
        #: suite complète, même si le déclencheur s'est trompé de cible (la
        #: commande refuse déjà `ci-lot` sur ces refs ; le plan reste sûr).
        release = release or release_pr(None, _branch(ref))
    modules = parts.modules()
    plan = {"schema": PLAN_SCHEMA, "event": event, "generated": now.isoformat(timespec="seconds"),
            "head": os.environ.get("AMEESH_CI_TETE") or _rev(head, repo),
            "tested": _rev(head, repo), "release": release, "mode": mode,
            "psql_full": psql_full, "docs_fallback": False,
            "refs": {"base": base_ref, "head": head_ref},
            **nature(event, base=base, head=head, repo=repo, ref=ref)}
    #: #5729 : une qualification de paquet ne se réutilise que sur le push de
    #: `main`, jamais sur une PR, une release ou un dispatch. Le job
    #: `qualification` a déjà refusé les autres cas ; ce garde-fou est local
    #: à la décision de plan, pour qu'un appel direct ne puisse pas vider les
    #: parts d'une autre cible.
    if reuse and event == "push" and _branch(ref) == "main" and mode == "auto":
        plan.update({
            "reuse": True,
            "reuse_detail": reuse_detail,
            "version_only": False, "docs_only": False, "doc_readers": [],
            "release": "", "docs_fallback": False,
            "why": "qualified tree reused (%s): no part rerun"
                   % (reuse_detail or "packet proof"),
            "map": None, "changed": 0, "sure": True,
            "phase2_safe": False, "phase2_why": "",
            "lot_safe": False, "unsure": [], "untested": [],
            "unknown_blocks": [], "foundation": [], "removed": [],
            "importers": {}, "certified": {}, "uncovered": [],
            "contract": [], "always": [], "transverse": {},
            "classes": {m: ["P3", ""] for m in modules},
            "selection": {"mode": "reused", "why": "qualified packet tree",
                          "modules": len(modules), "impacted": 0,
                          "contract": 0, "selected": 0, "skipped": 0,
                          "impacted_estimate_s": 0, "total_estimate_s": 0},
            "parts": {driver: [] for driver in PARTS},
        })
        return plan
    plan["reuse"] = False
    if mode in ("lot", "full"):
        #: canon §3 (#1343) : une demande de gel (ci-lot ou ci-full) ne prend
        #: jamais une voie qui saute les tests — le contrat tourne au minimum,
        #: donc un check `tests` vert sur la tête gelée a bien exécuté des
        #: tests. Les voies version seule (L157) et documentation seule (L161a)
        #: restent des voies de poussée ; ici elles sont éteintes, y compris
        #: dans le doute.
        plan["version_only"] = plan["docs_only"] = False
        #: `nature` répond « not a pull request » sur un ancien dispatch : la
        #: raison de la demande est le gel, pas l'événement ; une cible
        #: release/** la remplacera plus bas.
        plan["why"] = ("lot CI at freeze: impacted + contract" if mode == "lot"
                       else "full CI request: whole suite")
    plan.update(classify(modules, card, now, base_fallback=base, head=head, repo=repo,
                         docs_only=bool(plan["docs_only"] and not release),
                         resolve_imports=partial_suite))
    #: #3954 : une déclaration de contrat transverse qui nomme un module
    #: disparu sauterait le contrat en silence (B/P2 cx3). La validation
    #: porte sur les modules réellement présents dans `tests/` à l'arbre du
    #: sélecteur, pas sur la liste que l'appelant a pu réduire : la sélection
    #: se déclare alors incertaine (suite complète en CI, contrats seuls en
    #: prévalidation), et `contract_fallback` refuse son repli.
    declared_tests = {p.stem for p in (REPO / "tests").glob("test*.py")}
    contract_problem = transverse_contracts.problem(declared_tests)
    if contract_problem:
        plan["unsure"] = list(plan.get("unsure") or ()) + [contract_problem]
        plan["sure"] = plan["lot_safe"] = plan["phase2_safe"] = False
        plan["phase2_why"] = contract_problem
    policy = (contract_plan.configured_policy(project)
              if contract_policy == "configured" else contract_policy)
    shared = contract_plan.build(
        repo, plan["tested"], _rev(base, repo), modules,
        plan.get("contract", []),
        [m for m, c in plan["classes"].items() if c[0] in ("P0", "P1")], policy)
    plan["contract_plan"] = shared
    plan["contract"] = shared["contracts"]
    if shared["full_suite_required"]:
        reason = "registry: " + ", ".join(shared["fallback_reasons"])
        plan["unsure"] = list(plan.get("unsure") or ()) + [reason]
        plan["sure"] = plan["lot_safe"] = plan["phase2_safe"] = False
        plan["phase2_why"] = reason
    classes = {m: tuple(c) for m, c in plan["classes"].items()}
    #: #749 : modules « always » declenches par le diff (contrat de base, baux
    #: et orphelins), a rejoindre au pilote psql sur une PR.
    always = [m for m in plan.get("always", []) if m in modules]
    plan["doc_readers"] = []
    if plan["docs_only"] and not release:
        # The fast lane needs a usable and **fresh** map and a sure judgement
        # of the actual documentation range: a stale map may not record the
        # readers added since (#3450 — a lot keeps the impacted selection on a
        # stale map, the documentation lane skips tests and does not).
        full = None
        if not (plan["map"] and plan["map"]["used"]):
            reason = next(iter(plan["unsure"]), "map unusable")
            full = f"documentation, map not usable ({reason}): full suite"
        elif plan["map"].get("stale"):
            age = plan["map"].get("age_h")
            full = (f"documentation, map not usable (stale: {age} h > "
                    f"{MAX_AGE_H} h): full suite")
        elif not plan["sure"]:
            reason = next(iter(plan["unsure"]), "selection unsure")
            full = f"documentation, selection unsure ({reason}): full suite"
        else:
            plan["doc_readers"], db_readers = doc_readers(plan["classes"], card, modules)
            if db_readers:  # doc-readers has no Postgres: the full parts run them
                full = (f"documentation read by database tests "
                        f"({', '.join(db_readers)}): full suite")
        if full:
            plan["docs_only"], plan["why"], plan["doc_readers"] = False, full, []
            #: la voie documentation saute les parts : quand elle retombe, le
            #: repli est la suite complète, jamais la sélection d'un lot
            #: (même sur une carte périmée, #3450).
            plan["docs_fallback"] = True
    if release:
        #: canon §3 : une PR de release passe la suite complète, les deux
        #: pilotes, sans voie version seule ni documentation seule.
        plan["version_only"] = plan["docs_only"] = False
        plan["doc_readers"] = []
        plan["why"] = release
    skip = plan["version_only"] or plan["docs_only"]
    #: L1211/canon §3 : la sélection impactés+contrat est celle d'un lot — une
    #: PR de lot (mode `auto`) ou la CI dispatchée au gel (mode `lot`, #1343) ;
    #: une PR de release et une CI `full` gardent la suite complète, y compris
    #: dans le repli. Une voie documentation retombée garde la suite complète
    #: (`docs_fallback`) : elle sautait les parts, elle ne peut pas finir en
    #: sélection réduite.
    lot = ((mode == "lot" or (mode == "auto" and pr)) and not release
           and not plan["docs_fallback"] and not psql_full)
    #: L1211 : une branche de lot ne lance que les impactés et le contrat ;
    #: tout doute rend la suite complète (lot_selection). La sélection se
    #: contente d'une part par pilote tant que l'estimation le permet.
    selection, why = ((None, "") if skip
                      else lot_selection(lot, plan, modules, classes, release))
    chosen_set = None if selection is None else set(selection)
    contract = [m for m in plan.get("contract", []) if m in modules]
    plan["parts"] = {}
    # #6437 : le nocturne pèse la suite entière avec les durées mesurées du
    # run nocturne (`psql_full`), pas la carte sous couverture.
    pleine = psql_full_weights(modules, card) if psql_full else None
    #: #8549 : un paquet ou une release (les runs du pool prioritaire) pèse
    #: ses parts par la vitesse de l'hôte de chaque place ; ailleurs (lot,
    #: main, nocturne), parts égales sans étiquette.
    #: #10571 : si la source est le fichier livré (la variable explicite est
    #: absente), une mesure fraîche des paquets précédents remplace ses
    #: vitesses ; sans mesure valide et fraîche, le fichier reste le repli.
    #: #11270 : la mesure sert aussi au dimensionnement d'un lot (sans le
    #: router) : ses parts sont pesées à l'échelle de la carte, la charge
    #: mesurée à l'échelle du job, d'où la conversion dans `lot_part_debit`.
    raw_hosts = (hosts or "").strip()
    hosts_off = raw_hosts.lower() == "off"
    slots, routing_why = host_slots(hosts)
    source = "variable" if raw_hosts and not hosts_off else ""
    base_spec = ""
    if not source and not hosts_off and hosts_file is not None:
        spec, file_why = hosts_from_file(hosts_file)
        if spec:
            base_spec = spec
            slots, routing_why = host_slots(spec, name=pathlib.Path(hosts_file).name)
            source = "file"
        elif file_why:
            routing_why = file_why
    prio = (os.environ.get("AMEESH_CI_PRIO", "").strip().lower() == "on"
            if priority is None else bool(priority))
    #: #8549/#9847 — hors du pool prioritaire, `runs-on` ignore l'étiquette
    #: d'hôte : peser les parts par vitesse les enverrait au hasard et
    #: allongerait le mur. Aucun routage, aucune inégalité hors du pool.
    if slots and not prio:
        routing_why = ("priority pool off (AMEESH_CI_PRIO): "
                       "equal parts, no host label")
    branches = (_branch(ref), base_ref or "", head_ref or "")
    calibration_info = None
    lot_sizing: dict[str, dict] = {}
    lot_sizing_plan = bool(lot and chosen_set is not None and slots and prio)
    if lot_sizing_plan and source == "file" and base_spec and (
            hosts_measured is not None or calibration_fetcher is not None):
        calibration_info, _merged_slots = fetch_calibration(
            base_spec, hosts_file, hosts_measured, calibration_fetcher, now)
    elif (lot_sizing_plan and source == "variable"
          and calibration_fetcher is not None):
        calibration_info = {"applied": False,
                            "why": "réglage explicite AMEESH_CI_HOSTS prioritaire"}
    pending: dict[str, tuple[list[str], int, dict[str, float] | None]] = {}
    contract_only, contract_only_why = (
        (False, "") if lot or psql_full or chosen_set is not None
        else psql_packet_contract_only(branches, plan.get("files")))
    if not lot and not psql_full and chosen_set is None:
        plan["psql_packet"] = {"contract_only": contract_only,
                               "why": contract_only_why}
    for driver, (n_pr, n_other) in PARTS.items():
        selected = modules
        if driver == "psql" and lot:
            selected = psql_pr_modules(read_list(PILOT_FILE, modules, required=True),
                                       always)
        elif driver == "psql" and contract_only:
            # #11381 : paquet sans changement du pilote psql : le contrat seul.
            selected = sorted(set(contract))
        elif driver == "psql" and not psql_full:
            # #3749 : hors lot (paquet, main, release), psql passe sa liste
            # pilote et tout le contrat ; la suite psql entière est nocturne.
            selected = psql_pr_modules(read_list(PILOT_FILE, modules, required=True),
                                       contract)
        if driver == "psycopg" and psql_full:
            # #3749 : le nocturne ne rejoue que psql ; psycopg a déjà passé la
            # suite entière sur chaque poussée de main.
            plan["parts"][driver] = []
            continue
        if chosen_set is not None:
            selected = [m for m in selected if m in chosen_set]
        # #3343 : une sélection impactée garde les parts d'un lot ; dès que le
        # plan retombe sur la suite complète (carte périmée, doute), il prend
        # les parts de main. Trois parts psql ne tiennent pas sous le plafond
        # de 60 min (run 40089991398 : psql 1/3 encore en cours à 60m).
        n = n_pr if lot and chosen_set is not None else n_other
        weighed = None
        if chosen_set is not None:
            n = min(n, lot_part_count(driver, selected, card))
            #: #10243 : le compte d'un lot n'est qu'un plancher, pas un
            #: plafond. Une sélection impactés + contrat peut être assez
            #: lourde pour que ses 3 parts psql (4 psycopg) soient au-delà du
            #: `timeout-minutes` du job (CI 48608132501 : psql 3/3 arrêtée à
            #: 57 min, 0 échec, deux tentatives). On relève les parts, au-delà
            #: de `PARTS` s'il le faut, jusqu'à `LOT_PARTS_MAX[driver]`, tant
            #: que la plus lourde, à la vitesse mesurée d'une part de lot,
            #: dépasse la cible sous le plafond.
            #: Si elle y reste (module insécable, ou ce maximum atteint), le
            #: plan est refusé : la matrice ne doit pas lancer une part coupée.
            weighed = weights(selected, driver, card)
            debit, calibrated = lot_part_debit(
                driver, calibration_info, selected, weighed, card,
                [h for h, _ in slots])
            n = parts.nombre_de_parts(weighed, n, PART_CAP_MIN[driver],
                                      LOT_PARTS_MAX[driver], debit=debit)
            heavy = max((sum(weighed[m] for m in part)
                         for part in parts.split(weighed, n)), default=0.0)
            target = part_target_s(driver, debit)
            if heavy > target:
                raise PlanRefused(lot_part_refusal(driver, n, weighed, heavy,
                                                   debit=debit))
            lot_sizing[driver] = {
                "debit_s_per_wall_s": round(debit, 3),
                "target_s": round(target, 1),
                "parts": n,
                "source": "calibration" if calibrated else "default"}
        if driver == "psql" and psql_full and chosen_set is None:
            n = psql_full_count({m: pleine[m] for m in selected})
        #: #7590/#8436 : hors sélection d'un lot, la suite est complète. Le
        #: découpage lit alors les durées sans couverture (la stabilité prime
        #: sur la fraîcheur de la carte, qui reste l'estimation publiée) :
        #: psycopg sur la suite entière, psql sur sa liste pilote et le
        #: contrat, que la table `psql` mesure depuis #8436 (elle décrivait
        #: auparavant une autre suite, d'où la carte pour ce pilote).
        if weighed is None:
            weighed = (pleine if driver == "psql" and psql_full
                       else split_weights(selected, driver, card)
                       if not lot else None)
        plan["parts"][driver] = []
        if not skip:
            pending[driver] = (selected, n, weighed)
    if contract_only and set(pending) == set(PARTS) and all(
            w is not None for _, _, w in pending.values()):
        counts = packet_driver_counts(
            {d: w for d, (_, _, w) in pending.items()},
            sum(n_other for _, n_other in PARTS.values()))
        pending = {d: (s, counts[d], w) for d, (s, _, w) in pending.items()}
        plan["psql_packet"]["parts"] = counts
    dealt: dict[str, list[tuple[str, float]]] = {}
    #: #11077 : la poussée sur main qui refait la suite complète (arbre non
    #: qualifié) tourne hébergée (`ubuntu-24.04` épinglée, hors flotte de 24 runners) :
    #: elle ne retient plus les parts d'un paquet ni les places de conclusion,
    #: n'est ni routée par hôte ni classée prioritaire du pool ; le plan garde
    #: ses 12 + 12 parts égales.
    configured_speeds = {h: speed for h, speed in slots}
    if (slots and prio and not lot and chosen_set is None
            and not psql_full and pending):
        counts = {d: n for d, (_, n, _) in pending.items()}
        eligible = True
        if not any(b.startswith(RELEASE_PREFIXES) for b in branches):
            routing_why = ("not a package or release push: "
                           "equal parts, no host label")
            eligible = False
        elif len(slots) < sum(counts.values()):
            routing_why = (f"{HOSTS_VAR}: {len(slots)} runner(s) for "
                           f"{sum(counts.values())} parts: equal parts, no host label")
            eligible = False
        if eligible and source == "file" and base_spec and (
                hosts_measured is not None or calibration_fetcher is not None):
            calibration_info, merged_slots = fetch_calibration(
                base_spec, hosts_file, hosts_measured, calibration_fetcher, now)
            if merged_slots:
                slots = merged_slots
        elif (not lot and chosen_set is None and source == "variable"
              and calibration_fetcher is not None):
            calibration_info = {"applied": False,
                                "why": "réglage explicite AMEESH_CI_HOSTS prioritaire"}
        if eligible and routed_plan is not None:
            # Keep the exact host capacity selected before the hello jobs.
            # Re-sorting every configured slot could otherwise introduce an
            # unprobed host after the CPU speeds change.
            selected = collections.Counter(
                p["host"] for ps in routed_plan.get("parts", {}).values()
                for p in ps if p.get("host"))
            if sum(selected.values()) == sum(counts.values()):
                fallback = {h: speed for h, speed in slots}
                current_models = {h: (cpu_models or {}).get(h, "").strip()
                                  for h in selected if isinstance((cpu_models or {}).get(h), str)}
                measured_models = (calibration_info or {}).get("cpu_models", {})
                compatible = (bool(calibration_info and calibration_info.get("applied"))
                              and all(current_models.get(h) and
                                      current_models[h] == measured_models.get(h)
                                      for h in selected))
                speeds = (cpu_model_speeds(cpu_models or {}, configured_speeds)
                          if source == "file" and not compatible else fallback)
                if calibration_info and calibration_info.get("applied") and not compatible:
                    calibration_info = {**calibration_info, "applied": False,
                                        "why": "modèles CPU absents ou placement changé"}
                speed_origins = {h: ("calibration" if compatible else
                                     "cpu_model" if source == "file" and
                                     cpu_model_speeds({h: (cpu_models or {}).get(h, "")},
                                                      {h: -1})[h] != -1 else source)
                                 for h in selected}
                slots = sorted(((h, speeds[h]) for h, count in selected.items()
                                if h in speeds for _ in range(count)),
                               key=lambda s: (-s[1], s[0]))
                if len(slots) != sum(counts.values()):
                    eligible = False
            else:
                eligible = False
        if eligible:
            dealt = deal_slots(slots, counts)
    if slots or routing_why:
        routing = {"routed": bool(dealt), "why": routing_why, "source": source}
        if dealt and routed_plan is not None:
            routing["cpu_models"] = current_models
            routing["speeds"] = {h: speeds[h] for h in selected}
            routing["speed_origins"] = speed_origins
        if calibration_info is not None:
            routing["calibration"] = calibration_info
        plan["routing"] = routing
    if lot_sizing:
        plan["lot_sizing"] = lot_sizing
    for driver, (selected, n, weighed) in pending.items():
        plan["parts"][driver] = split(selected, driver, n, card, classes,
                                      weighed=weighed, slots=dealt.get(driver))
    every = [m for m in modules]
    weighed = weights(every, "psycopg", card)
    chosen = [m for m in every if classes[m][0] in ("P0", "P1")]
    ran = sorted({m for ps in plan["parts"].values() for p in ps for m in p["modules"]})
    plan["selection"] = {
        "mode": "skipped" if skip else ("impacted" if chosen_set is not None else "full"),
        "why": plan["why"] if skip else (release or why),
        "modules": len(every), "impacted": len(chosen), "contract": len(contract),
        "selected": len(ran), "skipped": len(every) - len(ran),
        "impacted_estimate_s": round(sum(weighed[m] for m in chosen), 1),
        "total_estimate_s": round(sum(weighed.values()), 1)}
    #: #10682 : réservation de places pour la conclusion du run précédent.
    #: Le pool prioritaire de 24 runners est pris par la même expression
    #: `runs-on` que les jobs : `AMEESH_CI_PRIO` vaut on et le run est une
    #: poussée/appel sur integration/** ou release/**, ou une PR dont la
    #: source/cible est sous ces branches ou marquée prioritaire. La poussée
    #: main est hébergée hors pool (#11077) et ne réserve rien.
    #: Un run complet (12 psycopg + 12 psql) laisse 2 places libres pour
    #: `tests` et `bilan` du run précédent pendant le recouvrement.
    pool_prio = bool(
        prio and (
            any(_branch(b).startswith(RELEASE_PREFIXES)
                for b in (ref, base_ref or "", head_ref or ""))
            or (event == "pull_request"
                and _pull_number(ref) in _parse_prio_prs(
                    os.environ.get("AMEESH_CI_PRIO_PRS", "")
                    if prio_prs is None else prio_prs))))
    #: #11381 : un paquet au contrat psql seul garde le pool entier, autrement
    #: réparti (ex. 21 psycopg + 3 psql) : la matrice pleine se compte en total.
    full_matrix = (sum(len(ps) for ps in plan["parts"].values())
                   >= sum(n_other for _, n_other in PARTS.values())
                   and all(plan["parts"].get(d) for d in PARTS))
    plan["conclusion"] = {
        "priority_pool": pool_prio,
        "full_matrix": full_matrix,
        "reserve": CONCLUSION_RESERVE if pool_prio and full_matrix else 0,
        "why": ("priority pool full matrix: reserve %d psycopg part(s)"
                % CONCLUSION_RESERVE if pool_prio and full_matrix else
                "not a priority-pool full matrix: no deferred psycopg part"),
    }
    return plan


def _rev(rev: str, repo: pathlib.Path) -> str:
    try:
        return _git(repo, "rev-parse", rev).strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def fallback_plan(event: str, error: str, base_ref: str | None = None,
                  head_ref: str | None = None, mode: str = "auto",
                  ref: str = "", psql_full: bool = False) -> dict:
    """The plan when planning itself failed: full suite, alphabetical order.

    The lot shape of `mode` is kept: a lot CI that cannot plan still runs the
    full suite on both drivers, with the full-suite part counts (#3343) and the
    psql pilot list — never fewer parts than the impacted selection would have
    had. #3749 : outside a lot too, psql runs the pilot list and the whole
    contract, as an explicit module list split by the static weights; if
    either list cannot be read, psql runs the whole suite. The night run
    (`psql_full`) keeps the whole suite under psql and no psycopg part.
    """
    base_ref = _env_ref("GITHUB_BASE_REF", base_ref)
    head_ref = _env_ref("GITHUB_HEAD_REF", head_ref)
    release = release_pr(base_ref, head_ref) if event == "pull_request" else ""
    if mode == "lot":
        #: #1343 : le repli d'un dispatch de lot garde la règle release/**.
        release = release or release_pr(None, _branch(ref))
    #: #3749 : le repli d'un lot comme celui d'une release passe psycopg en
    #: entier et, sous psql, la liste pilote ET tout le contrat — en liste
    #: explicite : test-parts.py ne joint pas toujours.txt à `pilot_list`
    #: (R1 cx3). Une liste illisible rend la suite psql entière.
    why = "planning failed" + (f"; {release}" if release else "")
    modules = parts.modules()
    plan = {"schema": PLAN_SCHEMA, "event": event, "head": "", "tested": "",
            "version_only": False, "docs_only": False, "why": why, "mode": mode,
            "release": release, "psql_full": psql_full, "reuse": False,
            "refs": {"base": base_ref, "head": head_ref},
            "map": None, "sure": False, "phase2_safe": False, "phase2_why": "",
            "unsure": [f"planning failed ({error}); full suite"], "untested": [],
            "unknown_blocks": [], "foundation": [], "removed": [], "changed": 0,
            "importers": {}, "certified": {}, "uncovered": [],
            "doc_readers": [],
            "contract": [], "classes": {m: ["P3", ""] for m in modules}, "parts": {}}
    psql_split = None
    if psql_full:
        # #6437 : le repli du nocturne garde le découpage mesuré de `psql_full`
        # (mêmes parts que le plan nominal), jamais la liste pilote.
        try:
            weighed = psql_full_weights(modules, None)
            psql_split = [(part, sum(weighed[m] for m in part), False)
                          for part in parts.split(weighed, psql_full_count(weighed))]
        except (Exception, SystemExit) as exc:  # the fallback must not fail
            plan["unsure"].append(f"psql_full table unreadable ({exc}); "
                                  "whole suite under psql")
    else:
        try:
            pilot = read_list(PILOT_FILE, modules, required=True)
            contract = read_list(ALWAYS_FILE, modules, required=True)
            if not pilot or not contract:
                raise ValueError("empty pilot or contract list")
            chosen = psql_pr_modules(pilot, contract)
            weighed, _ = parts.weight(chosen, "psql")
            psql_split = [(part, sum(weighed[m] for m in part), True)
                          for part in parts.split(weighed, PARTS["psql"][1])]
        except (Exception, SystemExit) as exc:  # the fallback must not fail
            plan["unsure"].append(f"psql lists unreadable ({exc}); whole suite under psql")
    for driver, (n_pr, n_other) in PARTS.items():
        # #3343 : le repli est toujours la suite complète, y compris pour une
        # branche de lot : il prend les parts de main, sinon les trois parts
        # psql d'un lot dépassent le plafond de 60 min.
        n = n_other
        if driver == "psycopg" and psql_full:
            plan["parts"][driver] = []
            continue
        if driver == "psql" and psql_split is not None:
            n = len(psql_split)  # #8291 : le nocturne relève ses parts
            plan["parts"][driver] = [
                {"part": i, "of": n, "label": f"{driver} {i}/{n}", "modules": part,
                 "pilot_list": pilot, "estimate_s": round(estimate, 1)}
                for i, (part, estimate, pilot) in enumerate(psql_split, 1)]
            continue
        # no module list: scripts/test-parts.py splits the suite itself (L116)
        plan["parts"][driver] = [
            {"part": i, "of": n, "label": f"{driver} {i}/{n}", "modules": None,
             "pilot_list": False, "estimate_s": 0}
            for i in range(1, n + 1)]
    plan["selection"] = {"mode": "full", "why": why, "modules": len(modules),
                         "impacted": 0, "contract": 0, "selected": len(modules), "skipped": 0,
                         "impacted_estimate_s": 0, "total_estimate_s": 0}
    return plan


def _parse_prio_prs(raw: str) -> frozenset[int]:
    """PR marquées prioritaires (`vars.AMEESH_CI_PRIO_PRS`, JSON)."""
    text = (raw or "").strip()
    if not text:
        return frozenset()
    try:
        value = json.loads(text)
    except ValueError:
        return frozenset()
    if not isinstance(value, list):
        return frozenset()
    out = set()
    for item in value:
        if isinstance(item, int) and not isinstance(item, bool):
            out.add(item)
        elif isinstance(item, str) and item.isdigit():
            out.add(int(item))
    return frozenset(out)


def _pull_number(ref: str) -> int:
    """Numéro de PR d'un `refs/pull/<n>/merge`, sinon 0."""
    m = re.fullmatch(r"refs/pull/(\d+)/(?:merge|head)", ref or "")
    return int(m.group(1)) if m else 0


#: #10682 : parts psycopg différées en fin de run prioritaire complet, pour
#: laisser 2 places du pool à la conclusion du run précédent. Après le plan,
#: les jobs qui peuvent occuper le pool sans être des parts sont au plus
#: trois petits jobs : `version` (PR seulement), `profil nu` et
#: `préflight N-1` (2-3 min chacun). Avec 24 parts planifiées, il faut donc
#: au plus 19 parts immédiates (12 psql + 7 psycopg) pour que 19 + 3 = 22
#: jobs du run occupent le pool au plus : les 2 places restantes accueillent
#: `tests` et `bilan` (11 à 15 s) du run précédent sans attendre qu'une part
#: libère un runner. Les 5 parts psycopg les plus légères estimées sont
#: différées derrière la porte hébergée `scripts/ci-conclusion.py`, qui
#: attend la conclusion des runs complets plus anciens ; hors recouvrement,
#: la porte passe en quelques secondes et les 24 parts tournent (aucune
#: baisse permanente du parallélisme, aucune VM). `fs-class` (release) est
#: aussi retenu par la porte.
CONCLUSION_RESERVE = 5


def outputs(plan: dict) -> dict[str, str]:
    """Job outputs (`$GITHUB_OUTPUT`) read by the parts through `fromJSON`."""
    out = {"version_only": str(plan["version_only"]).lower(),
           "docs_only": str(plan["docs_only"]).lower(),
           "reuse": str(bool(plan.get("reuse"))).lower(),
           "doc_readers": " ".join(f"tests.{m}" for m in plan["doc_readers"]),
           "code": str(not (plan["version_only"] or plan["docs_only"])).lower()}
    for driver, ps in plan["parts"].items():
        out[driver] = json.dumps([p["part"] for p in ps])
        out[f"{driver}_parts"] = str(ps[0]["of"] if ps else 0)
        #: #8549 : l'étiquette d'hôte de chaque part routée (`{}` sinon),
        #: indexée par `format('{0}', matrix.part)` dans `runs-on`.
        out[f"{driver}_hosts"] = json.dumps(
            {str(p["part"]): p["host"] for p in ps if p.get("host")}, sort_keys=True)
    #: #10682 : réservation de places pour la conclusion du run précédent.
    #: Seuls les runs complets du pool prioritaire (paquet, release, poussée
    #: main, PR marquée) diffèrent des parts : `plan["conclusion"]["reserve"]`
    #: porte la décision ; les autres runs gardent `psycopg_avant` = toutes
    #: leurs parts et `psycopg_apres` vide (aucun changement). Les parts
    #: différées sont les plus légères estimées (à égalité, les numéros les
    #: plus élevés) ; elles restent comptées dans `psycopg` et
    #: `psycopg_parts`, donc la preuve du paquet reste 12 + 12 jobs.
    psycopg = plan.get("parts", {}).get("psycopg", [])
    reserve = int((plan.get("conclusion") or {}).get("reserve", 0))
    if reserve and len(psycopg) > reserve:
        lightest = sorted(psycopg, key=lambda p: (p.get("estimate_s", 0.0),
                                                  -p["part"]))[:reserve]
        deferred = {p["part"] for p in lightest}
        out["psycopg_avant"] = json.dumps(
            [p["part"] for p in psycopg if p["part"] not in deferred])
        out["psycopg_apres"] = json.dumps(
            [p["part"] for p in psycopg if p["part"] in deferred])
    else:
        out["psycopg_avant"] = out.get("psycopg", "[]")
        out["psycopg_apres"] = "[]"
    out["routed_hosts"] = json.dumps(routed_hosts(plan))
    return out


def annotations(plan: dict) -> list[str]:
    lines = []
    m = plan.get("map") or {}
    age = m.get("age_h")
    # #3343 : une carte de plus de 48 h ne reste plus silencieuse.
    # #3450 : elle ne renvoie plus les lots à la suite complète — le lot juge
    # le diff propre de sa branche avec elle (impactés + contrat) ; l'alerte
    # et la prévalidation gardent la carte pour périmée.
    if age is not None and age > MAX_AGE_H:
        lines.append(
            f"::warning title=Carte de mesure périmée::carte vieille de {age:.0f} h "
            f"(> {MAX_AGE_H} h, générée le {str(m.get('generated') or '')[:10]}) : "
            "les lots gardent les impactés de cette carte sur leur propre diff ; "
            "relancer carte.yml")
    # #8291 : une part du nocturne au-delà de la cible (module insécable, ou
    # `PSQL_FULL_PARTS_MAX` atteint) risque la coupure à 60 min : signalée.
    # #8292 : quand le plafond vient de la fenêtre 06Z et que la cible n'est
    # toujours pas tenue, la fenêtre elle-même est signalée.
    if plan.get("psql_full"):
        nuit = plan.get("parts", {}).get("psql", [])
        cible = psql_full_target_s()
        for p in nuit:
            if p["estimate_s"] > cible:
                lines.append(
                    f"::warning title=Part nocturne au plafond::{p['label']} estimée "
                    f"{p['estimate_s']:.0f} s de tests (cible ~{cible:.0f} s, "
                    f"{PSQL_FULL_DEBIT:g} s par seconde de mur) : risque de coupure à "
                    f"{PSQL_FULL_PLAFOND_MIN} min (#8291)")
        if (len(nuit) >= PSQL_FULL_PARTS_MAX
                and max((p["estimate_s"] for p in nuit), default=0.0) > cible):
            lines.append(
                f"::warning title=Fenêtre nocturne saturée::{PSQL_FULL_PARTS_MAX} parts "
                f"(plafond de la fenêtre 06Z : {PSQL_FULL_ADMISSIONS} admissions × "
                f"{PSQL_FULL_WAVES} vagues de {PSQL_FULL_PLAFOND_MIN} min) ; une part de "
                "plus serait refusée à l'admission (#8292)")
    sha = (m.get("commit") or "")[:12]
    lines.extend(
        f"::notice file={u['file']},line={u['lines'][0]},endLine={u['lines'][1]},"
        f"title=Changed lines without a test::{u['block']} changed and no test "
        f"executes it (map {sha})" for u in plan.get("untested", []))
    return lines


def _listing(items: list[str]) -> str:
    shown = ", ".join(items[:SUMMARY_LIMIT])
    return shown + (f" … and {len(items) - SUMMARY_LIMIT} more" if len(items) > SUMMARY_LIMIT
                    else "")


def summary(plan: dict) -> str:
    if plan.get("reuse"):
        return ("### Test plan\n\n* arbre qualifié réutilisé (%s) : aucune part "
                "relancée ; la tête de `main` a déjà passé la suite complète sur "
                "le même arbre (lot #5729).\n"
                % (plan.get("reuse_detail") or "preuve du paquet"))
    lines = ["### Test plan", ""]
    m = plan.get("map")
    if m is None:
        lines.append("* map: none (full suite, L161b order)")
    else:
        state = "used" if m["used"] else f"not used: {m['problem']}"
        lines.append(f"* map `{(m['commit'] or '')[:12]}`, {m['age_h']} h old: {state}")
        age = m.get("age_h")
        if age is not None and age > MAX_AGE_H:
            lines.append(f"* **carte périmée** : {age:.0f} h (> {MAX_AGE_H} h) — "
                         "les lots gardent les impactés de cette carte sur leur "
                         "propre diff ; relancer `carte.yml` (#3343, #3450)")
    if plan["version_only"] or plan["docs_only"]:
        lines.append(f"* {plan['why']}: parts skipped"
                     + (f"; doc readers: {', '.join(plan['doc_readers'])}"
                        if plan["docs_only"] else ""))
    sel = plan["selection"]
    since = ("base commit" if plan.get("diff_since") == "base"
             else "map commit" if m and m["used"] else "parent commit")
    lines.append(f"* {plan['changed']} file(s) changed since the {since}; "
                 f"impacted (P0, P1): "
                 f"{sel['impacted']} of {sel['modules']} modules, ~{sel['impacted_estimate_s']:.0f}"
                 f" s of ~{sel['total_estimate_s']:.0f} s (psycopg)")
    if sel.get("mode") == "impacted":
        where = ("lot CI at freeze (#1343, canon §3)" if plan.get("mode") == "lot"
                 else "lot branch (L1211)")
        lines.append(f"* {where}: impacted + {sel['contract']} contract module(s), "
                     f"{sel['selected']} module(s) run, {sel['skipped']} left to main, "
                     f"release/** and the integration branch")
    elif sel.get("mode") == "skipped":
        lines.append("* parts skipped (see above)")
    else:
        lines.append(f"* full suite: {sel['selected']} module(s) run"
                     + (f" ({sel['why']})" if sel.get("why") else ""))
    if plan.get("transverse"):
        #: #3954 : le contrat transverse est dû par un fichier lu, pas par la
        #: mesure par blocs ; le résumé dit lequel et pourquoi.
        lines.append("* contrats transverses (#3954): " + _listing(
            [f"`{module}` ({path})" for module, path
             in sorted(plan["transverse"].items())]))
    if sel.get("mode") != "skipped":
        psql_n = len({m for p in plan["parts"].get("psql", []) for m in p["modules"] or ()})
        if plan.get("psql_full"):
            lines.append("* psql night run (#3749): the whole suite under psql, "
                         "no psycopg part")
            nuit = plan["parts"].get("psql", [])
            if nuit:
                # #8291 : le nombre de parts suit le plafond, plus un 16 figé
                lourde = max(p["estimate_s"] for p in nuit)
                lines.append(
                    f"* psql night parts (#8291): {nuit[0]['of']} "
                    f"(floor {PSQL_FULL_PARTS_MIN}), "
                    f"heaviest ~{lourde:.0f} s of tests for a target of "
                    f"~{psql_full_target_s():.0f} s under the {PSQL_FULL_PLAFOND_MIN} min "
                    f"job timeout; the 06Z window admits at most {PSQL_FULL_PARTS_MAX} "
                    f"parts ({PSQL_FULL_ADMISSIONS} × {PSQL_FULL_WAVES} waves, #8292)")
        elif sel.get("mode") == "full" and (plan.get("psql_packet") or {}).get("contract_only"):
            counts = plan["psql_packet"].get("parts") or {}
            lines.append(f"* psql (#11381): contract only, {psql_n} module(s); the pilot "
                         "list and the whole suite under psql run at night "
                         f"(psql-nocturne.yml); pool {counts.get('psycopg', '?')} psycopg "
                         f"+ {counts.get('psql', '?')} psql parts")
        elif sel.get("mode") == "full":
            why = (plan.get("psql_packet") or {}).get("why")
            lines.append(f"* psql (#3749): pilot list + contract, {psql_n} module(s); "
                         "the whole suite under psql runs at night (psql-nocturne.yml)"
                         + (f" — {why}" if why else ""))
        if sel.get("mode") == "impacted":
            #: #10243 : le compte d'un lot a été relevé pour tenir sous le
            #: plafond du job ; le résumé dit de combien.
            raised = []
            for driver in ("psycopg", "psql"):
                ps = plan["parts"].get(driver) or []
                if ps and ps[0]["of"] > PARTS[driver][0]:
                    raised.append(f"{driver} {ps[0]['of']}")
            if raised:
                lines.append("* parts raised under the job cap (#10243): "
                             + ", ".join(raised))
            sizing = plan.get("lot_sizing")
            if isinstance(sizing, dict) and sizing:
                details = []
                for driver in ("psycopg", "psql"):
                    entry = sizing.get(driver)
                    if isinstance(entry, dict):
                        details.append(
                            f"{driver} {entry.get('parts')} part(s) at "
                            f"{entry.get('debit_s_per_wall_s', 0):g} s/s "
                            f"({entry.get('source', 'default')}, target "
                            f"~{entry.get('target_s', 0):.0f} s)")
                if details:
                    lines.append("* lot part sizing (#11270): "
                                 + "; ".join(details))
    routing = plan.get("routing")
    if routing and routing.get("routed"):
        source = routing.get("source") or "?"
        for driver, ps in sorted(plan["parts"].items()):
            per_host = collections.Counter(p["host"] for p in ps if p.get("host"))
            if per_host:
                lines.append(f"* host routing (#8549, {source}), {driver}: " + ", ".join(
                    f"`{h}` ×{k}" for h, k in sorted(per_host.items()))
                    + f"; heaviest ~{max(p['estimate_s'] / p['speed'] for p in ps):.0f}"
                    " s of tests at host speed")
    elif routing and routing.get("why"):
        lines.append(f"* host routing (#8549): {routing['why']}")
    calibration = (routing or {}).get("calibration")
    if routing and routing.get("speeds"):
        lines.append("* host speeds used: " + ", ".join(
            f"`{h}` {v:g} ({routing['speed_origins'][h]})"
            for h, v in sorted(routing["speeds"].items())))
    if isinstance(calibration, dict):
        if calibration.get("applied"):
            speeds = ", ".join(f"`{h}` {v:g}" for h, v in
                               sorted((calibration.get("speeds") or {}).items()))
            charges = []
            drivers = calibration.get("drivers") if isinstance(
                calibration.get("drivers"), dict) else {}
            for driver in ("psql", "psycopg"):
                per_host = drivers.get(driver)
                if isinstance(per_host, dict) and per_host:
                    charges.append(f"{driver} " + " / ".join(
                        f"`{h}` {v.get('charge_per_s', 0):g}"
                        for h, v in sorted(per_host.items()) if isinstance(v, dict)))
            line = (f"* host calibration (#10571, run {calibration.get('run')}, "
                    f"{calibration.get('age_h', 0):g} h")
            smoothing = calibration.get("smoothing")
            if isinstance(smoothing, dict):
                runs = smoothing.get("runs")
                if (smoothing.get("applied") and isinstance(runs, list)
                        and len(runs) >= 2):
                    line += f", lissée avec run {runs[1]} (#10593)"
                elif not smoothing.get("applied") and smoothing.get("why"):
                    line += f", mesure seule ({smoothing['why']})"
            line += f"): speeds {speeds}"
            if charges:
                line += "; charge/s " + "; ".join(charges)
            lines.append(line)
        elif calibration.get("why"):
            lines.append("* host calibration (#10571): not applied "
                         f"({calibration['why']}); fallback speeds used")
    lines.append(f"* selection sure: {'yes' if plan['sure'] else 'no'}; impacted-only safe: "
                 f"{'yes' if plan['phase2_safe'] else 'no'}"
                 + (f" ({plan['phase2_why']})" if plan.get("phase2_why") else ""))
    if plan.get("lot_safe") and not plan.get("phase2_safe"):
        lines.append("* carte périmée : le lot garde les impactés de son propre diff "
                     "+ le contrat (#3450)")
    for reason in plan["unsure"][:SUMMARY_LIMIT]:
        lines.append(f"  * {reason}")
    by_class = collections.defaultdict(list)
    for mod, (cls, reason) in plan["classes"].items():
        by_class[cls].append(f"`{mod}` ({reason})" if reason else f"`{mod}`")
    for cls in ("P0", "P1", "P2"):
        if by_class[cls]:
            lines.append(f"* {cls}: {_listing(by_class[cls])}")
    if plan["untested"]:
        lines.append("* **changed lines without a test**: " + _listing(
            [f"`{u['file']}::{u['block']}` (lines {u['lines'][0]}-{u['lines'][1]})"
             for u in plan["untested"]]))
    if plan["unknown_blocks"]:
        lines.append("* new blocks, unknown to the map: " + _listing(
            [f"`{b}`" for b in plan["unknown_blocks"]]))
    if plan.get("certified"):
        lines.append("* unmeasured blocks covered by their importers: " + _listing(
            [f"`{f}` ({len(ms)} module(s))" for f, ms in sorted(plan["certified"].items())]))
    if plan.get("uncovered"):
        files = []
        for f in plan["uncovered"]:
            candidates = plan.get("importers", {}).get(f, [])
            files.append(f"`{f}`" + (f" (candidates: {', '.join(f'`{m}`' for m in candidates)})"
                                     if candidates else ""))
        lines.append("* **unmeasured blocks no test is guaranteed to load** (full suite): "
                     + _listing(files))
    concl = plan.get("conclusion") or {}
    if concl.get("reserve"):
        lines.append(
            "* conclusion gate (#10682): %d lightest psycopg part(s) deferred "
            "behind `attente`; the immediate matrix keeps 2 pool slots free for "
            "the previous run's `tests` and `bilan`" % concl["reserve"])
    return "\n".join(lines) + "\n"


# -- leaks ----------------------------------------------------------------

def _read_stream(path: str) -> list[dict]:
    events = []
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8")
    except OSError:
        return events
    for line in text.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            events.append(ev)
    return events


def _ts(value: str) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def leaks(plan: dict, streams: list[str]) -> dict:
    """One run: failures the map did not select, and the provisional green."""
    classes = {m: c for m, c in plan.get("classes", {}).items()}
    expected = {p["label"] for ps in plan.get("parts", {}).values() for p in ps}
    failed, seen, starts, greens = {}, set(), [], {}
    context = {}
    for path in streams:
        for ev in _read_stream(path):
            part = ev.get("part", "")
            context = context or {k: ev.get(k) for k in ("depot", "tete", "fusion", "execution")}
            if ev.get("type") == "debut":
                seen.add(part)
                if _ts(ev.get("ts", "")):
                    starts.append(_ts(ev["ts"]))
            elif ev.get("type") == "impacted":
                greens[part] = ev
            elif ev.get("type") == "test" and ev.get("statut") in ("echec", "erreur"):
                failed.setdefault(ev.get("module", "?"), {"test": ev.get("test", ""),
                                                          "part": part})
    leaked = [{"module": m, "class": classes.get(m, ["P3", ""])[0], **info}
              for m, info in sorted(failed.items())
              if classes.get(m, ["P3", ""])[0] not in ("P0", "P1")]
    missing = sorted(expected - seen)
    if missing or set(greens) != expected:
        green = {"status": "incomplete", "missing": sorted(expected - set(greens))}
    else:
        status = "green" if all(e.get("statut") == "vert" for e in greens.values()) else "red"
        at = [_ts(e.get("ts", "")) for e in greens.values()]
        after = (max(at) - min(starts)).total_seconds() if starts and all(at) else None
        green = {"status": status, "after_s": None if after is None else round(after, 1)}
    m = plan.get("map") or {}
    return {"schema": LEAKS_SCHEMA, "event": plan.get("event"), "head": plan.get("head"),
            **context, "map_commit": m.get("commit"), "map_used": bool(m.get("used")),
            "sure": plan.get("sure"), "phase2_safe": plan.get("phase2_safe"),
            "selection": plan.get("selection"), "parts_missing": missing,
            "failed": sorted(failed), "leaks": leaked, "provisional_green": green}


def leaks_summary(record: dict) -> str:
    g = record["provisional_green"]
    lines = ["### Impacted tests: leaks and provisional green", ""]
    if g["status"] == "incomplete":
        lines.append(f"* provisional green: incomplete (no `impacted` event from "
                     f"{', '.join(g['missing']) or 'some parts'})")
    else:
        after = f" after {g['after_s']:.0f} s" if g.get("after_s") is not None else ""
        lines.append(f"* provisional green: P0 and P1 {g['status']}{after}")
    if not record["map_used"]:
        lines.append("* map not used: leaks are not counted for this run")
    elif record["leaks"]:
        lines.append("* **leaks** (failed, not selected by the map): " + ", ".join(
            f"`{x['module']}` ({x['class']}, {x['part']})" for x in record["leaks"]))
    else:
        lines.append(f"* no leak ({len(record['failed'])} failed module(s), all selected)")
    return "\n".join(lines) + "\n"


def tally(records: list[dict]) -> dict:
    """Leaks over many runs (lot L161i): phase 2 needs < 1 per 50 PRs."""
    counted = [r for r in records if r.get("map_used")]
    out = {}
    for event in ("pull_request", "push"):
        rs = [r for r in counted if r.get("event") == event]
        with_leak = [r for r in rs if r.get("leaks")]
        out[event] = {"runs": len(rs), "runs_with_leaks": len(with_leak),
                      "leaks": sum(len(r["leaks"]) for r in rs),
                      "per_50": round(50 * len(with_leak) / len(rs), 2) if rs else None,
                      "sure": sum(1 for r in rs if r.get("sure")),
                      "phase2_safe": sum(1 for r in rs if r.get("phase2_safe"))}
    out["not_counted"] = len(records) - len(counted)
    return out


# -- command line ---------------------------------------------------------

def _load_map(path: str | None) -> tuple[dict | None, str]:
    if not path or not os.path.exists(path):
        return None, f"{path or 'no path'}: absent"
    try:
        return map_mod.read(path), ""
    except (OSError, ValueError, EOFError) as exc:
        return None, f"{path}: {exc}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan", help="classes and parts of this run")
    p.add_argument("--out", required=True)
    p.add_argument("--map", help="carte.json.gz (scripts/map.py)")
    p.add_argument("--local-map", action="store_true",
                   help="read the packet local/cache map without downloading")
    p.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", "workflow_dispatch"))
    p.add_argument("--base", default="HEAD^1",
                   help="tip before a push (github.event.before); HEAD^1 by default, "
                        "the first parent of a pull request's merge commit")
    p.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""),
                   help="github.ref; a documentation-only push takes the fast lane "
                        "on main only")
    p.add_argument("--base-ref", default=None,
                   help="target branch of a pull request (default: $GITHUB_BASE_REF)")
    p.add_argument("--head-ref", default=None,
                   help="source branch of a pull request (default: $GITHUB_HEAD_REF)")
    p.add_argument("--mode", choices=("auto", "lot", "full"), default="auto",
                   help="auto (event), lot (ci-lot freeze request: impacted + "
                        "contract, #1343) or full (ci-full request: whole suite)")
    p.add_argument("--psql-full", default="false",
                   help="true: the psql night run (#3749), the whole suite under "
                        "psql and no psycopg part; anything else: false")
    p.add_argument("--reuse", default="false",
                   help="true: reuse the packet qualification of an identical "
                        "tree on a push to main (#5729); no part is planned")
    p.add_argument("--reuse-detail", default="",
                   help="the proof text (packet, head, tree, run) for the summary")
    p.add_argument("--project", default=os.environ.get("AMEESH_PROJECT") or "ameesh",
                   help="project whose canon declares the contract registry "
                        "(default: $AMEESH_PROJECT, else ameesh)")
    p.add_argument("--hosts", default=os.environ.get(HOSTS_VAR, ""),
                   help="#8549: runner hosts, JSON {label: {runners, speed}} "
                        "(default: $AMEESH_CI_HOSTS); a package or release run "
                        "weighs its parts by host speed and labels them")
    p.add_argument("--hosts-file", default=str(HOSTS_FILE),
                   help="#9847: committed host speeds ({hosts: {...}}), read "
                        "when $AMEESH_CI_HOSTS is empty (default: tests/parts/hotes.json)")
    p.add_argument("--hosts-calibration", choices=("auto", "off"), default="off",
                   help="#10571: auto replaces the committed host speeds with "
                        "the fresh measurement of the last completed package runs "
                        "(GitHub API, GH_TOKEN/GITHUB_TOKEN); off: committed file "
                        "only (default)")
    p.add_argument("--routed-plan", help="preliminary plan fixing the routed hosts")
    p.add_argument("--cpu-models", help="directory of host-named CPU model files")
    p.add_argument("--github-output", help="appends the job outputs to this file")
    p.add_argument("--summary", help="appends the Markdown summary to this file")
    p.add_argument("--annotations", action="store_true",
                   help="prints GitHub annotations for changed lines without a test")
    p = sub.add_parser("leaks", help="leaks and provisional green of one run")
    p.add_argument("plan")
    p.add_argument("streams", nargs="*")
    p.add_argument("--out")
    p.add_argument("--summary")
    p = sub.add_parser("tally", help="leaks over many runs")
    p.add_argument("records", nargs="+")
    p = sub.add_parser("couverture",
                       help="cette poussée de paquet est-elle couverte par une PR ouverte ?")
    p.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""),
                   help="owner/repo (défaut : $GITHUB_REPOSITORY)")
    p.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""),
                   help="github.ref de la poussée (défaut : $GITHUB_REF)")
    p.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""),
                   help="tête poussée (défaut : $GITHUB_SHA)")
    p.add_argument("--api", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                   help="racine de l'API GitHub (défaut : $GITHUB_API_URL)")
    p.add_argument("--github-output", help="appends the job outputs to this file")
    p.add_argument("--summary", help="appends the Markdown summary to this file")
    args = ap.parse_args(argv)

    if args.command == "couverture":
        return couverture(args)
    if args.command == "plan" and args.mode == "lot" and args.base in ("", "HEAD^1"):
        #: #1343 : sans la base du gel (merge-base avec la cible), la sélection
        #: porterait sur le dernier commit de la branche et manquerait des
        #: modules du lot — un vert trop large. On refuse plutôt que de deviner.
        print("plan: --mode lot requires --base (the merge-base with the target), "
              "not %r" % args.base, file=sys.stderr)
        return 2

    if args.command == "plan":
        psql_full = args.psql_full.strip().lower() == "true"
        reuse = args.reuse.strip().lower() == "true"
        card, why = _load_map(args.map)
        if args.local_map and not args.map:
            from ameesh import config
            attribution = _load("_contract_plan_attribution", "paquet-attribution.py")
            card, _ = attribution.read_card(
                REPO, attribution.repository_slug(REPO), pathlib.Path(config.load().state_dir))
        if card is None and args.map:
            print(f"map: {why}", file=sys.stderr)
        calibration_fetcher = None
        if args.hosts_calibration == "auto":
            def calibration_fetcher(base_spec, now):
                token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
                repo = os.environ.get("GITHUB_REPOSITORY", "")
                api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
                if not token or not repo:
                    raise CalibrationError("jeton GitHub ou dépôt absent")
                current = os.environ.get("GITHUB_RUN_ID", "")
                return measure_from_reader(
                    GitHubCiReader(repo, token, api), sorted(base_spec), now,
                    current_run=int(current) if current.isdigit() else None)
        preliminary = None
        models = {}
        if args.routed_plan:
            preliminary = json.loads(pathlib.Path(args.routed_plan).read_text(encoding="utf-8"))
            if args.cpu_models:
                for host in routed_hosts(preliminary):
                    try:
                        models[host] = (pathlib.Path(args.cpu_models) / host).read_text(encoding="utf-8")
                    except OSError:
                        pass
        try:
            plan = make_plan(args.event, card, base=args.base, ref=args.ref,
                             base_ref=args.base_ref, head_ref=args.head_ref,
                             mode=args.mode, psql_full=psql_full,
                             reuse=reuse, reuse_detail=args.reuse_detail,
                             project=args.project, hosts=args.hosts,
                             hosts_file=args.hosts_file,
                             calibration_fetcher=calibration_fetcher,
                             cpu_models=models, routed_plan=preliminary)
        except PlanRefused as exc:
            #: #10243 : refus explicite, jamais le repli sur la suite complète :
            #: la part au-delà du plafond y resterait, et la matrice serait
            #: lancée. Le job `plan` échoue, les parts ne démarrent pas.
            print(f"plan refused: {exc}", file=sys.stderr)
            if args.summary:
                with open(args.summary, "a", encoding="utf-8") as fh:
                    fh.write(f"### Test plan\n\n* **plan refused (#10243)**: {exc}\n")
            if args.annotations:
                print(f"::error title=Plan refusé (#10243)::{exc}")
            return 3
        except Exception as exc:  # planning must never block the suite
            print(f"plan: {type(exc).__name__}: {exc}; fallback plan", file=sys.stderr)
            plan = fallback_plan(args.event, f"{type(exc).__name__}: {exc}",
                                 base_ref=args.base_ref, head_ref=args.head_ref,
                                 mode=args.mode, ref=args.ref, psql_full=psql_full)
        pathlib.Path(args.out).write_text(json.dumps(plan, indent=1, ensure_ascii=False)
                                          + "\n", encoding="utf-8")
        if args.github_output:
            with open(args.github_output, "a", encoding="utf-8") as fh:
                for k, v in outputs(plan).items():
                    fh.write(f"{k}={v}\n")
        text = summary(plan)
        if args.summary:
            with open(args.summary, "a", encoding="utf-8") as fh:
                fh.write(text)
        print(text, end="")
        if args.annotations:
            for line in annotations(plan):
                print(line)
        return 0
    if args.command == "leaks":
        try:
            plan = json.loads(pathlib.Path(args.plan).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"plan {args.plan} unreadable ({exc}): no leak count", file=sys.stderr)
            return 0
        record = leaks(plan, args.streams)
        if args.out:
            pathlib.Path(args.out).write_text(json.dumps(record, indent=1) + "\n",
                                              encoding="utf-8")
        text = leaks_summary(record)
        if args.summary:
            with open(args.summary, "a", encoding="utf-8") as fh:
                fh.write(text)
        print(text, end="")
        return 0
    records = []
    for path in args.records:
        try:
            records.append(json.loads(pathlib.Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            print(f"{path}: unreadable, ignored", file=sys.stderr)
    print(json.dumps(tally(records), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
