#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Composition scriptée du paquet horaire, sans jugement (#3807).

    scripts/paquet-auto.py --target main --name h-20261027-01 --carrier 3808
    scripts/paquet-auto.py --replay b57c0380 --base f444955b \\
        --name h-20261026-31

Le paquet horaire du canon §11 bis/§12 était composé à la main, en enchaînant
des outils qui existaient déjà (constat h-30/h-31 du 26/10 : h-30 a coûté
5 h 12 et quatre compositions). Ce script enchaîne les mêmes gestes, dans
l'ordre, sans agent :

1. un *worktree* jetable à la tête exacte d'`origin/<cible>` (SHA noté) ;
2. `scripts/paquet-candidats.py`, exécuté **depuis ce worktree** (le code de
   la cible, leçon #3767/#3782), avec `--base` égal à cette tête : la liste
   calculée, P1 d'abord, est la seule source des admissions ;
3. pour chaque candidat, `scripts/paquet-compose.py --lot N --source S
   --record-package <porteur>` ; un conflit est annulé (`git merge --abort`),
   le lot est écarté avec le motif « conflit, coupure suivante » et le script
   passe au suivant. Aucune résolution : résoudre est un jugement, il reste à
   un agent ;
4. `scripts/freeze-checks.py` sur la tête composée ;
5. l’instantané ameesh (rendu transitoire sous TMPDIR) : base et SHA de la
   cible, table `## Composition` produite par `paquet-compose.py --units`
   (gabarit #3629), admissions, écartés et leur motif, freeze-checks ; ses
   séries directes y sont dites jouées sur le préfixe composé de chaque
   unité, avant la poussée (#7740) ;
6. `ameesh work packet record` (liaison des unités au porteur), puis
   `scripts/paquet-inclusion.py` sur la tête ;
7. la passe de contrats de l'arbre final (plan commun, #6182), puis les
   **séries directes** de chaque unité, jouées sur son **préfixe composé**
   (`base + u1 + … + uN`, dans un worktree détaché) et **avant toute
   poussée** (#7740) : les modules de test apportés par l'unité, ses voisins
   de la carte et les témoins globaux que son empreinte touche (migration :
   rôles et schéma ; stockage : contrats des écrivains). Une série joue
   jusqu'au bout de `--tests-timeout` ; seule la borne totale
   (`--tests-budget`) la coupe en temps mural. Une série sans module direct
   est un **non-concluant nommé**, jamais un vert. Un test ciblé **rouge**
   d'un module **voisin** est situé en rejouant ce test sur les préfixes de
   l'empilement ; la première unité où il apparaît est retirée, son auteur
   est prévenu, et le paquet est recomposé **une seule fois** sans elle
   (#4217), sans consommer de CI de paquet. L'attribution par chevauchement
   de fichiers (`packet_red`, #3801) ne désigne plus un voisin ; elle reste
   la lecture des rouges propres et des contrats (#3931). Un rouge voisin
   impossible à situer sur les préfixes n'entraîne **aucun retrait** : le
   pilote est prévenu et le paquet s'arrête. Un test rouge sur la tête mais
   **vert sur tous les préfixes** est instable (#4221) : consigné non
   concluant, sans retrait, le paquet continue et le pilote est prévenu. Un
   rouge non attribuable garde le geste antérieur : une unité dont le module
   propre a rougi est retirée, un contrat rouge arrête (l'attribution demande
   un agent). Un run **non concluant** (délai, base absente, psql/psycopg
   indisponible, erreur de fixture DB en QueryCanceled/timeout, rc inattendu)
   est consigné à la PR, au porteur et au courrier, sans retirer d'unité ni
   arrêter le paquet : le canon §3 le veut, la ci-full tranche ;
8. une fois contrats et séries directes verts (ou seulement non concluants
   nommés) : poussée de `integration/paquet-<nom>`, PR ouverte ou mise à
   jour, gel `ameesh work milestone <porteur> frozen --sha <tête>` et demande
   `ameesh ci run <porteur> --full` (canon §6) ; un rouge de série a recomposé
   avant ce point, donc aucune CI de paquet n'est consommée par lui ;
9. le résultat des tests au corps de la PR et au journal du porteur,
   courrier au pilote.

Un rouge **du contenu** — contrat, test d'une unité, contrôle de gel, types
clients périmés — sort en `COMPOSITION_RED_RC` (#6272) : le composeur a fait
son travail, le pilote est prévenu, `paquet-horaire.py` le rapporte sans ouvrir
de lot d'empreinte §16. La panne du composeur (git, base, poussée, outil
manquant) reste rc 1 et ouvre seule cette empreinte.

Ce qui reste au pilote, hors de ce script : « verdict non requis », le feu et
toute fusion sur la cible. Le script ne fusionne jamais la cible et ne déclare
aucun verdict. La ci-full est demandée **après** les séries directes ; elle
arme la fusion automatique (#2813), et un porteur sans delta propre n'attend
aucun verdict. Le seul intervalle où une fusion peut précéder le relevé de la
PR est celui entre la poussée et la fin du lancement (canon §11 bis, panier
#4322) : le script ne recompose alors plus rien, un rouge d'unité va au porteur
et au pilote (corriger en avant ou revert), et la ligne `MERGED_LINE` dit à
`paquet-horaire.py` de ne rien publier.

Un lot prêt peut être retiré de la composition par `--exclude LOT` (répétable,
#3845) ; `--exclude-reason TEXTE` (répétable, apparié par ordre) écrit son vrai
motif aux écartés du manifeste — B de relecture, regel, rouge local —, sans quoi
le motif neutre « exclu par le pilote » est écrit (#4201).

#3256 C : `--only LOT` (répétable) borne la composition à un groupe de lots
prêts — celui d'un paquet parallèle. Tout autre lot prêt est écrit aux écartés
avec le motif « paquet parallèle : autre groupe disjoint », jamais composé
dans deux paquets.

#4581 : `--keep-composition REF` reprend **les membres** de la composition du
manifeste gelé à REF, moins les `--exclude`, chacun à sa source composée. Un
lot prêt depuis cette composition, un membre regelé (nouvelle tête) ou disparu
de la liste prête n'est pas admis : il est écrit aux écartés avec le motif
« coupure suivante : … ». Après un rouge, le paquet ne grossit donc plus à
chaque recomposition, et aucune tête neuve n'entre sans ci de paquet.

#9889 : un lot **P1** devenu prêt depuis le début de la composition, et
**avant le départ de sa ci-full**, est la seule exception. À la recomposition,
il est admis avec les membres si sa source fusionne proprement sur la base ; il
entre alors dans la même passe de contrats et de tests ciblés, et un rouge le
retire par le chemin ordinaire. La date des jalons du lot (`ready_ts`) est
comparée à la **borne prouvée du départ** de la ci-full du paquet conservé :
la date de **création** du run de sa tête (un run ne démarre jamais avant
d'exister ; le premier relevé qui le voit en cours est postérieur au départ et
ne date donc rien — revue cx2). Un P1 validé après cette création n'appartient
pas au paquet rouge et reste à la coupure suivante, comme un P1 sans relevé
lisible ; aucun run de la tête (cible déplacée avant le premier départ) laisse
la fenêtre ouverte. `prior_discarded` (la table `## Écartés` du manifeste
conservé) est l'instantané du début : un P1 qui y figure était déjà considéré
et reste à la coupure suivante, comme les P2/P3. Le manifeste nomme les P1
admis et garde `KEEP_READY_REASON` pour les autres.

#9889 (revues cx2) : ce départ se lit **à la forge**, au moment de la
composition (`gh api .../actions/runs?head_sha=…`, frais et complet, repli du
gh 2.45 sans `--slurp`), jamais dans la collecte asynchrone d'`ameesh ci
status` : un run démarré mais pas encore collecté y est invisible, et la
fenêtre resterait ouverte à tort. La borne est la plus tôt des
`run_started_at` des exécutions **de la ci-full** : le run de `tests.yml` dont
le run-name porte `ci-full-<tête>` (#1343), ou une exécution dispatchée
corrélée à sa demande par `id > seen` (`ci.py::_dispatch_request_runs`). Un run
de PR étranger, un autre workflow ou un `push` du même commit ne datent pas ce
départ. Un run encore en file n'a pas de départ : la fenêtre reste ouverte
jusqu'à l'instant du relevé, ce qui admet un P1 validé pendant l'attente en
file (le contrat le prévoit) mais pas après ce relevé, le run pouvant démarrer
ensuite. Un run relancé est borné par sa date de création, plus sûre que le
départ de l'essai courant.

#6566 : une tête composée n'est poussée que si le gel de chacune de ses unités
est encore celui de la liste calculée. Juste avant la poussée, la liste est
relue depuis un worktree à la base exacte (le code de la cible, jamais l'arbre
composé) ; une unité dont le lot n'est plus prêt ou dont la source a changé
(regel pendant la composition) est écartée « coupure suivante : … » et le
paquet est recomposé sans elle. Une tête dont une unité a été regelée depuis
la lecture ne part donc plus : sa CI et sa garde de fusion (« does not carry
its frozen head ») ne sont plus perdues.

#4113 : hors banc sans base, la même garde d’époque que `packet record`
est relue avant la composition, entre unités, avant chaque série de tests et
avant publication. Une perte de bail arrête avant l’opération suivante ;
une opération déjà lancée peut finir. Les contrats seuls peuvent réutiliser une attestation du même arbre et de
la même portée (#6185).

#4271 : `--tests-parallel N` joue les séries des unités et celle des contrats
en même temps (au plus N), chacune dans un créneau `ameesh heavy` de l'hôte et
bornée par `--tests-timeout` (au-delà : non concluant, canon §3) ;
paquet-horaire les lit dans `packet_tests` du canon compilé. Les voisins de la
carte sont pesés par `tests/parts/durees.json` pour le pilote des tests
(`test_driver`), que le manifeste nomme : sous psql, la suite est ~6 fois plus
lente que la mesure psycopg de la carte.

#4463 : quand une tête a déjà été poussée (reprise), la garde relue avant
chaque série relit aussi l'état de la PR : fusionnée (ou close) pendant les
séries, leurs résultats ne peuvent plus retirer une unité ; les séries non
parties sont abandonnées et le porteur reçoit « tests par unité interrompus :
porteur fusionné à <sha> ». `--tests-budget S` (paquet-horaire :
`packet_tests.total_timeout_seconds` du canon compilé) borne la durée totale
des séries d'unités en temps mural, cumulée sur les recompositions : chaque
série est arrêtée au temps restant,
celles qui ne partent plus avant l'échéance sont non concluantes (canon §3) et
le tic suivant peut partir. #9820 : l'échéance part **après** la passe des
contrats, qui a son propre budget (`--contracts-budget`) ; avant, les contrats
en consommaient l'essentiel (1010 s sur h-20261204-14) et les dernières unités
ne partaient plus. Chaque série directe réserve en plus un plancher
(`UNIT_SERIES_FLOOR_S`) à chaque unité encore à partir : elles démarrent
toutes, même si les premières consomment tout leur temps mural. #10657 : des
contrats **déportés** ne prennent rien à cet hôte ; ils jouent pendant les
séries (leurs modules exclus du guest sur une seule voie) au lieu de les
précéder, et leur part s'arrête à son échéance pour rendre son flux, modules
terminés crédités. Chaque série directe relève un témoin de contention
(créneaux `heavy`, charge) dit avec le motif d'une coupure.

#10223 : une recomposition (unité retirée, gel changé) ou un redémarrage sur
une cible avancée ne rejoue plus les séries dont la **portée de test** n'a pas
changé. La portée est le contenu des modules directs, de leurs imports de
dépôt suivis récursivement (lignes continuées jointes, `__init__.py` parents
compris), du support de tests importé (`tests/__init__.py` compris), de tous
les fichiers suivis non-Python (workflows, scripts, données, migrations) et
des `.py` de `scripts/` et `tests/` qu'un test peut lire ou exécuter sans les
importer ; son condensé, l'hôte et les entrées d'exécution forment la clé
d'un cache privé sous l'état local (`paquet-series`). Une portée illisible
(import dynamique non résolu dans `tests/`, parse error, arbre modifié ou
hors dépôt) n'est **jamais** réutilisée : la série est rejouée ; dans `src/`,
un import dynamique non résolu fait entrer tout `src/` dans la portée.

#4887/#7740 : sous cette borne, une série directe ne prend plus une part égale
du budget total (c'est cette part qui la coupait après 29 à 43 s sur
h-06/h-09) : elle part avec `--tests-timeout`, sur le préfixe composé de son
unité, et seule la borne murale restante peut la couper. Les contrats gardent
leur part (`series_share`). Le corps de la PR dit, lot par lot, si ses modules
directs ont été joués jusqu'au bout (`_direct_lines`) ; une série coupée n'en
revendique aucun et 0 module joué est un non-concluant nommé (#4814, #7740).
#7950 : un module de contrat jamais lancé (arrêt après un contrat négatif,
borne globale déjà atteinte) ou coupé par la borne murale ne sort plus « code
de retour None » : il est dit « non lancé : … » ou « coupé par le délai
global … », avec la durée, et ne compte jamais comme joué. Dans la fin de
passe, le temps restant est réparti entre les modules pas encore partis pour
qu'un module long ne consomme plus la borne des suivants (h-07). #8533 :
avant la fin de passe aussi, un module ne reçoit qu'un tiers de la borne tant
que d'autres attendent (`contract_module_share`), et la preuve dit où la
série a tourné (`executor`, `offload_refused`).
Le contrôle rapide du job plan « types clients à jour » passe avant la
poussée : le vrai `gen-api --check` si Node et les dépendances sont là, sinon
la garde déterministe « OpenAPI changé sans schéma » (#4831).

#4237 : un refus de geste (bail relevé, `GestureRefused`) **après des tests
verts** ne perd plus le paquet : depuis #4304, la tête est déjà poussée,
enregistrée et gelée avant ses tests ; sa fin (corps de PR, note, ci-full,
courrier) est perdue. La tête testée est poussée sous
`refs/ameesh/paquet-auto/teste/<nom>` et dite au journal du porteur
(`paquet-auto: tête testée …`). Le détenteur courant finit sans retester par
`--publish <réf> --publish-sha <tête>` : la réf, la branche du paquet sur
origin et la marque désignent la même tête ; la chaîne est vérifiée (base =
tête fraîche de la cible ; une fusion par unité du manifeste, son second
parent = la source de la liste calculée, donc la tête gelée enregistrée, et
l'arbre égal à la fusion propre des deux parents ; le manifeste seul
au-dessus) ; les tests d'origine restent ceux du manifeste. Une chaîne
refusée sort en 3 : le porteur se recompose.

#4329 : une composition tient un verrou `flock` **par nom de paquet**, sous le
`.git` commun du clone, de `clear_local_branch` à la fin de la composition. Une
seconde composition du même paquet refuse « composition en cours (hôte:pid) »
(code 3) au lieu de prendre le worktree vivant pour celui d'une tentative
précédente et de le supprimer ; le tick la compte comme en cours. Le noyau rend
le verrou à la mort du processus, donc le worktree d'une tentative morte reste
nettoyable comme avant, sans expiration à deviner.

#6563 : ce `flock` ne voit ni un autre clone ni un autre hôte. Une composition
réelle (et la publication d'une tête testée, #4237) prend donc aussi le **bail
de composition du porteur** (`merge_locks`, clé
`packet-compose:carrier:<projet>:<n° de porteur>`), distinct du bail projet de
#5941 pour que la paire parallèle #3256 C reste permise. Le parent n'accède pas
à la base : un enfant `ameesh work packet hold` prend le bail, le renouvelle
(TTL/3) et le rend quand son entrée standard se ferme, c'est-à-dire à la fin,
à la mort ou au kill de la composition. Avant chaque geste, `require()` ne se
contente pas de vérifier que cet enfant vit : il demande à la base une preuve
fraîche et bornée (`ameesh work packet check`, propriétaire et époque), car un
enfant suspendu ou bloqué dans son renouvellement reste vivant pendant que le
TTL expire. Un second composeur — le tic horaire ou l'agent désigné par
l'alerte de créneau, sur le même porteur — est refusé (code 3) au lieu de
réécrire la tête de l'autre ; un bail expiré ou repris est refusé de même.

#6891 : la référence #3782 est relue **avant** les tests locaux
(`ensure_reference`), juste avant les contrats. Quand la cible avance pendant
la composition — le commit d'atterrissage d'une coupure, par exemple — la
composition ne part pas sur une base périmée et ne perd pas les ~12 min de
contrats : elle sort en 6, le clone est déjà à jour (`fetch`), et
`paquet-horaire.py` relance aussitôt la composition sur la nouvelle tête. La
relecture du gel juste avant la poussée reste en place (#6566) : la cible peut
encore bouger pendant les tests.
#6867 : cette référence est relue une seconde fois **après** les contrats,
juste avant le gel et la poussée, quand rien n'est encore poussé : une cible
qui atterrit pendant les ~12 min de contrats sort en 6 au lieu du refus
`paquet-candidats` (rc 2) traduit en rc 1 et lot d'empreinte §16 par
`paquet-horaire.py`.
#6981 : une cible avancée par les **seuls commits d'atterrissage** d'une
coupure (§12 : version et notes, `[skip ci]`) garde la composition, aux deux
relectures comme à celle du gel ; tout autre commit lève encore `TargetMoved`.
Seul un déplacement (`behind`, `diverged`) relance aussitôt : une référence
illisible (`absent`, `dirty`, `unknown`) sort en 1 avec sa cause. Des contrats
rouges restent le verdict même si la cible a bougé pendant eux (rc 5).
#9974 : ce déplacement est aussi reconnu à la **lecture initiale** des
candidats. Une cible qui atterrit entre `fresh_base` et `paquet-candidats`
rend une référence que le clone n'a pas encore fetchée (`absent`) : la cible
est relue, le commit devient local, et la composition repart aussitôt (rc 6)
sur la nouvelle tête, sans contrat ni poussée, au lieu d'un rc 1 et d'un lot
d'empreinte §16.

#7754 : après la poussée, la PR existe. La lecture `gh pr view` du corps final
(GraphQL) peut tomber sous la limite de débit du compte partagé : elle est
relue par l'API REST (`gh api`, bucket `core`, distinct du bucket GraphQL),
dans `ensure_pull_request` comme dans `pull_request_state`. Une mise à jour
finale du corps qui échoue encore (écriture refusée, repli REST indisponible)
n'arrête plus le paquet : sa cause part à la note du porteur et au courrier,
rc 0 — la poussée, le gel et la ci-full sont déjà faits.

Modes :

* normal : composition réelle, poussée, PR, gel, ci-full, tests et courrier ;
* `--local` : rendu transitoire, `packet record` sous bail et tests par unité, sans poussée,
  PR, gel, ci-full ni courrier (composition de contrôle) ;
* `--replay <réf> [--candidates-json <sortie paquet-candidats --json>]` :
  rejoue la table `## Composition` d'un manifeste déjà gelé depuis `--base`,
  reprend le manifeste historique de `--réf` seulement s’il existe (aucun effet sur le
  contenu composé) et compare l'arbre obtenu à `git rev-parse <réf>^{tree}`.
  Avec `--candidates-json`, chaque unité doit être prête et aucune en erreur
  (#3813) : h-31 v3 (`b57c0380`, #3506 en erreur) est refusé, h-31 v4
  (`fc59a14e`, 6 unités) passe et rend l'arbre `2d15e224…` de `fc59a14e`.
  Sans le JSON, c'est le témoin de fidélité d'arbre seul. Aucune poussée,
  aucune écriture en base.

Codes de retour : 0 composition réussie (ou aucun lot prêt), 1 échec
opérationnel (git, test, contrôle, poussée, PR, gel, courrier), 2 entrée
invalide, 3 une composition du même paquet est en cours (verrou vivant), ou
une tête testée n'est pas publiable (`--publish`, #4237), 4 tentative arrêtée
par une pause (#5084), 5 composition rouge par son contenu (#6272), 6 la
cible a avancé avant les tests locaux (#6891 : rien n'est poussé, le clone est
à jour, `paquet-horaire.py` recompose aussitôt sur la nouvelle tête).
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import fcntl
import importlib.util
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

#: branche de paquet et manifeste, pour un `--name` (ex. `h-20261027-01`)
PACKAGE_PREFIX = "integration/paquet-"
MANIFEST_DIR = "reviews"
MANIFEST_PREFIX = "integration-paquet-"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SHA_RE = re.compile(r"[0-9a-f]{7,64}", re.IGNORECASE)
CONTRACT_ALWAYS = "tests/parts/toujours.txt"
CONTRACT_MODULES = ("tests.test_l161f_contract", "tests.test_cluster")
#: #7950 : sous cette fin de passe (secondes, ou un cinquième de la borne
#: globale des contrats), le temps restant est réparti entre les modules pas
#: encore partis au lieu d'être donné en entier au premier : un module long
#: ne consomme plus la borne des suivants (h-07, test_7665 puis six modules
#: jamais lancés).
CONTRACT_TAIL_MIN_S = 60
#: #8207 : part maximale d'un module dans la queue de la passe. La répartition
#: par module ignorait les `parallel` lanes : à 240 s restantes, quinze modules
#: recevaient 16 s alors que deux lanes laissaient environ 150 s de travail ;
#: des contrats de 17 à 59 s étaient coupés et la passe sortait non concluante
#: avec 100 à 150 s de borne encore libres (h-01, h-02, h-03 du 24/11). Un
#: module peut donc prendre jusqu'à 90 s dans la queue, jamais plus de la
#: moitié de ce qui reste : l'autre lane garde de quoi lancer les suivants.
CONTRACT_TAIL_MODULE_S = 90
#: #8533 : part maximale d'un module dans la borne des contrats, hors de la fin
#: de passe, tant que d'autres modules attendent de partir. Hors de la fin de
#: passe, le premier module (le plus long mesuré) recevait toute la borne :
#: test_l161c a tenu sa lane 879 s sans rendre de code sur h-06 (29/11), 32
#: modules ne sont jamais partis ; test_6298 a fait de même 317 s sur h-05.
#: Un module ne prend plus qu'un tiers de la borne (jamais moins de
#: `CONTRACT_MODULE_MIN_S`) : coupé, il est non concluant seul, les suivants
#: partent. Le dernier à partir garde le temps restant.
CONTRACT_MODULE_SHARE_DIVISOR = 3
CONTRACT_MODULE_MIN_S = 120
#: #7740 : témoins globaux qu'une empreinte touche, en plus de la sélection
#: des voisins : une migration change les rôles et le schéma, un stockage
#: change le contrat des écrivains, `alert_briefs.py` porte les alertes de
#: pause (veille 17:58, test_5424 rouge sur une tête qui le touchait).
MIGRATION_WITNESSES = ("tests.test_cluster", "tests.test_migrations",
                       "tests.test_migrations_additives")
STORAGE_WITNESSES = ("tests.test_l107_executor_contract",
                     "tests.test_contract_registry_ameesh",
                     "tests.test_contract_selection")
ALERT_BRIEF_WITNESSES = ("tests.test_5424_review_family_paused",)
#: (préfixes de chemin, modules témoins) : chaque groupe dont un préfixe est
#: touché ajoute ses témoins à la série de l'unité.
FOOTPRINT_WITNESSES = (
    (("src/ameesh/migrations/", "deploy/sql/", "deploy/migrations/"),
     MIGRATION_WITNESSES),
    (("src/ameesh/storage/",), STORAGE_WITNESSES),
    (("src/ameesh/alert_briefs.py",), ALERT_BRIEF_WITNESSES),
)
#: #6274 : les outils de la convention d'ameesh ; un projet les remplace par
#: son bloc `prevalidation` (`plan_script`, `parts_script`, `contracts`)
DEFAULT_PLAN_SCRIPT = "scripts/test-plan.py"
DEFAULT_PARTS_SCRIPT = "scripts/test-parts.py"
#: le plan des contrats écrit hors de l'arbre composé pour le lanceur déclaré
DECLARED_PART_LABEL = "contrats"
COMPOSE_SCRIPT = "scripts/paquet-compose.py"
CANDIDATES_SCRIPT = "scripts/paquet-candidats.py"
INCLUSION_SCRIPT = "scripts/paquet-inclusion.py"
#: #4329 : verrou de composition par nom de paquet, sous le `.git` commun
LOCK_DIR = "ameesh-paquet-auto"
#: #11494 : arbres détachés jetables d'une passe (séries d'unité, delta de la
#: garde) ; jamais gardés pour diagnostic
UNIT_WORKTREE_PREFIXES = ("paquet-auto-unite-", "paquet-auto-garde-unite-")
#: #4329 : code de retour d'un refus « composition en cours »
IN_PROGRESS_RC = 3
#: #5084 : code de retour d'une tentative arrêtée par une pause posée après son
#: départ (relue avant de pousser) : rien n'est poussé, tentative non décomptée
PAUSED_RC = 4
#: #6272 : code de retour d'un paquet rouge par son **contenu** (contrat, test
#: d'une unité, contrôle de gel ou types clients) : le composeur a fait son
#: travail et le pilote est déjà prévenu. Ce n'est pas une panne du composeur,
#: qui reste rc 1 et ouvre seule un lot d'empreinte §16.
COMPOSITION_RED_RC = 5
#: #10465 : refus de gel par `freeze-checks` rouge par le contenu
#: (src/ameesh/freeze_checks.py). `freeze-checks.py` réserve le rc 1 au
#: contenu rouge ; rc 2 (arbre invalide), mort par signal (rc négatif) ou
#: autre code sont des pannes et restent rc 1 côté composeur (§16).
FREEZE_CHECKS_RED_RE = re.compile(
    r"freeze refused \(checks-red\): \S+ of [0-9a-f]+ exited 1:")
#: #11813 : refus de gel `migration-gap` (freeze_checks.migration_gap) : une
#: unité porte un numéro de migration sous la tête de la cible ou qui y
#: laisse un trou. Contenu composé, pas panne du composeur (h-20270102-02 :
#: 0676 de #11708 sur `main` à 0678) ; rouge de composition, pas de §16.
FREEZE_MIGRATION_GAP_RE = re.compile(
    r"freeze refused \(migration-gap\): migration \S+: number \d+ ")
#: #10687 : code de sortie de `scripts/freeze-checks.py` quand seuls des
#: contrôles ont dépassé leur délai (non concluants, canon §3), sans aucun
#: rouge par le contenu ; miroir de `ameesh.freeze_checks.INCONCLUSIVE_RC`.
#: Un tel résultat ne retient ni gel ni paquet : la composition poursuit.
FREEZE_CHECKS_INCONCLUSIVE_RC = 3
#: #10687 : marque explicite et versionnée du protocole de sortie que le
#: script imprime en tête ; le rc 3 n'est non concluant qu'avec cette ligne
#: exacte. Sans elle, un code non nul — 3 compris — reste rouge par le
#: contenu (script antérieur). Miroir de `ameesh.freeze_checks.PROTOCOL_MARKER`.
FREEZE_CHECKS_PROTOCOL_MARKER = "freeze-checks-protocol: 2"
#: #6891 : la cible a avancé entre la composition et ses tests locaux. Rien
#: n'est poussé ; le clone est déjà à jour (le `fetch` de `fresh_base`) et
#: `paquet-horaire.py` relance aussitôt la composition sur la nouvelle tête,
#: sans attendre le tic suivant.
TARGET_MOVED_RC = 6
#: #8290 : le porteur est clos (abandonné, remplacé, livré) : relu avant
#: chaque geste, il arrête la composition sans rien pousser, geler ni armer ;
#: `paquet-horaire.py` s'arrête proprement, sans marque d'échec ni courrier.
CARRIER_CLOSED_RC = 7
#: #11271 : la poussée sous bail (`--force-with-lease=<branche>:<sha>`) est
#: refusée « stale info » : un autre écrivain (geste du pilote, autre
#: composeur) a poussé la branche du paquet depuis la lecture du bail. Rien
#: n'est écrasé ; ce n'est pas une panne du composeur (rc 1, lot d'empreinte
#: §16) : `paquet-horaire.py` consigne l'échec et le tic suivant relit la
#: branche (h-20261227-13 : fusion de la cible poussée à la main à 22:08
#: pendant la recomposition automatique de 22:10).
BRANCH_MOVED_RC = 8
#: #11292 (récidive de #11271) : une recomposition refuse de perdre des
#: commits posés en avant sur la branche du paquet (#10517, contenu propre du
#: pilote). Ce n'est pas une panne du composeur (rc 1, lot d'empreinte §16) :
#: `paquet-horaire.py` laisse cette tête au pilote.
FORWARD_COMMITS_RC = 9
#: #11271 : la marque git d'un bail périmé dans la sortie de `git push`
LEASE_STALE_MARK = "(stale info)"
#: #6563 : bail de composition d'un porteur, tenu par un enfant `ameesh work
#: packet hold` pendant toute la composition réelle. Renouvelé par l'enfant
#: (TTL/3) ; un processus mort le laisse expirer en cinq minutes.
CLAIM_TTL_S = 300.0
#: #6563 : attente de la première réponse du détenteur (acquisition en base)
CLAIM_START_TIMEOUT = 60.0
#: #6563 : borne de la preuve fraîche du bail (lecture base) avant chaque
#: geste. Au-delà, le geste est refusé même si l'enfant détenteur vit encore :
#: un enfant suspendu ou bloqué dans son renouvellement ne prouve pas le bail.
CLAIM_CHECK_TIMEOUT = 30.0
#: #5084 : sortie du lecteur de pause (Python du projet) quand la pause est active
PAUSE_ACTIVE_EXIT = 10
#: #3916 : les remises (`ameesh.resolutions.REF_PREFIX`) et leur copie locale
REMISE_PREFIX = "refs/ameesh/resolutions/"
REMISE_LOCAL = "refs/ameesh/paquet-auto/remise/"
FREEZE_CHECKS_SCRIPT = "scripts/freeze-checks.py"
DEFAULT_TIMEOUT = 1800
#: #4271 : séries jouées en même temps, quand l'appelant ne dit rien (série)
DEFAULT_PARALLEL = 1
#: #9820 : plancher de temps mural que chaque série directe laisse à chaque
#: unité encore à partir sur la borne totale (`--tests-budget`). Sans lui, la
#: première série pouvait consommer le temps restant et les dernières unités ne
#: partaient jamais (h-20261204-14 : #9777 et #9802 coupées, #9798 et #9804 non
#: lancées). 60 s : de quoi lancer un module et rendre son premier échec ; le
#: dernier à partir garde tout le temps restant.
UNIT_SERIES_FLOOR_S = 60
#: #4271 : code de sortie d'`ameesh heavy` arrêté par sa borne (`heavy.CAPPED_EXIT`)
HEAVY_CAPPED_EXIT = 124
#: #11540 : borne de lecture des sorties de `run_walled` (par flux)
WALLED_OUTPUT_MAX_BYTES = 1 << 20
#: #4463 : après SIGTERM au temps mural échu, le délai laissé à `ameesh heavy`
#: pour arrêter sa série : SIGKILL au groupe après `heavy.GROUP_GRACE_S`
#: (10 s), puis arrêt de ses autres descendants (SIGTERM, SIGKILL 10 s après)
WALL_GRACE_S = 30
FREEZE_TIMEOUT = 600
GIT_TIMEOUT = 300
#: #4245 : `RESTART_RESERVE_S` de l'élection, plus la lecture ; #11693 : la
#: réservation est passée à 240 s (#4253) et la borne de 150 s coupait l'attente
#: de la reprise (rc 1 du tic) ; 60 s de marge pour l'import et la base sous
#: charge. Littéral (le script n'importe pas `ameesh` au chargement), tenu au-dessus
#: de la réservation par `tests/test_11693_epoch_check_timeout.py`.
EPOCH_CHECK_TIMEOUT = 300
#: #4237 : la tête testée gardée sur un refus de geste, et sa marque au journal
TESTED_REF_PREFIX = "refs/ameesh/paquet-auto/teste/"
TESTED_MARK = "paquet-auto: tête testée "
TESTED_RE = re.compile(
    r"^paquet-auto: tête testée base=([0-9a-f]{40}) tête=([0-9a-f]{40}) réf=(\S+)")
#: #4237 (B cx1) : la note de fin des tests par unité verts sur la tête poussée
#: (#4304) ; paquet-horaire y lit qu'une tentative gelée avant ses tests a abouti
TESTS_DONE_RE = re.compile(
    r"^paquet \S+ : tests par unité .* sur la tête poussée ([0-9a-f]{12}) ")
#: le refus de `pilot_gesture` (« gesture packet refused for … »)
REFUSAL_RE = re.compile(r"\bgesture \w+ refused\b|GestureRefused")
#: sortie de `--publish` sur une chaîne refusée : recomposer
PUBLISH_REFUSED = 3
#: #5084 : une source qui contient celle d'un lot écarté le porterait au paquet
CONTAINS_DISCARDED_REASON = "contient un lot écarté, coupure suivante"
#: un rouge local n'est retiré du paquet qu'une fois ; au-delà, un agent lit.
MAX_RECOMPOSITIONS = 1
#: #10210 : la garde #9934 a sa recomposition, distincte de celle des tests
#: d'unité : un retrait par la garde ne consomme pas le retrait d'un rouge de
#: tests d'une autre unité (avis auditeur à la revue du 10/12).
MAX_CLIENT_GUARD_RECOMPOSITIONS = 1
#: #10210 : la garde confidentialité clients (#9934), celle que le job `plan`
#: de la CI joue sur la tête du paquet. Le composeur la joue avant la poussée
#: sur l'arbre composé ; un rouge est attribué à l'unité dont le diff touche le
#: fichier cité (ou dont le message de commit est cité), puis retiré.
CLIENT_GUARD_SCRIPT = "scripts/garde-confidentialite-clients.py"
#: le fichier d'empreintes que la garde lit (relatif à la racine scannée)
CLIENT_GUARD_PRINTS = "tests/client_fingerprints.txt"
#: borne d'une lecture de la garde (arbre entier ou delta d'une unité)
CLIENT_GUARD_TIMEOUT = 300
#: l'en-tête de la sortie d'un rouge de la garde (les findings suivent)
CLIENT_GUARD_RED = "nom de client cité dans le dépôt public"
#: #4304/#7740 : la ligne du manifeste poussé avant les séries directes
#: (relue par `prevalidation_calls.composer_tested`, #4136 : ne pas la
#: reformuler seule). #7740 : les tests ne tournent plus après la poussée en
#: parallèle de la CI, mais avant elle, sur le préfixe composé de chaque
#: unité ; l'ancienne formulation reste reconnue pour les manifestes déjà
#: poussés.
TESTS_PARALLEL_LINE = ("- Tests locaux : joués par le composeur sur le préfixe "
                       "composé de chaque unité, avant la poussée (#7740) ; "
                       "résultat à la PR, au porteur et au courrier du pilote.")
#: #4322 : début de ligne quand la PR a fusionné pendant les tests par unité ;
#: `paquet-horaire.py` (after_compose) n'appelle alors pas publish.
MERGED_LINE = "porteur fusionné pendant les tests par unité"
#: #4201 : motif neutre d'un `--exclude` sans `--exclude-reason`. Le vrai motif
#: (B de relecture, regel, rouge local) est celui que le pilote écrit.
EXCLUDE_DEFAULT_REASON = "exclu par le pilote"
#: #3256 C : motif écrit pour un lot prêt que `--only` laisse à l'autre paquet
#: parallèle ; il n'est ni perdu ni composé deux fois.
PARALLEL_EXCLUDE_REASON = "paquet parallèle : autre groupe disjoint"
#: #3256 C : un lot du groupe qui n'est plus prêt (gel, avis, conflit) est
#: écarté avec ce motif, jamais une erreur qui garde la cible réservée.
PARALLEL_GROUP_NOT_READY = "paquet parallèle : lot du groupe non prêt"
PARALLEL_GROUP_GONE = "paquet parallèle : lot du groupe introuvable"
#: #8290 : un lot déjà membre d'un autre paquet ouvert n'entre pas dans
#: celui-ci (§11 bis : une unité, un paquet ; une CI de paquet à la fois).
CARRIED_ELSEWHERE_REASON = "déjà porté par un autre paquet ouvert"
#: #4581 : motifs écrits par une recomposition qui garde la composition
#: précédente. Les lots prêts depuis vont au paquet suivant, jamais dans
#: celui-ci ; un membre regelé n'est pas réadmis sur une tête sans ci de paquet.
KEEP_READY_REASON = "coupure suivante : recomposition"
KEEP_REFROZEN_REASON = "coupure suivante : tête regelée"
KEEP_NOT_READY_REASON = "coupure suivante : membre non prêt"
#: #9889 : à une recomposition, un lot P1 devenu prêt **depuis le début de la
#: composition et avant le départ de sa ci-full** est admis avec les membres
#: (même passe de contrats et de tests ciblés) s'il fusionne proprement sur la
#: base. Les P2/P3, les P1 déjà considérés et les P1 validés plus tard gardent
#: `KEEP_READY_REASON` : coupure suivante.
KEEP_ADMIT_PRIORITY = 1
#: #9889 : taille de page du relevé forgeron des exécutions de la tête
#: conservée ; `--paginate` lit les pages suivantes et `total_count` prouve que
#: la liste est complète. Un relevé incomplet ne prouve aucun départ.
KEEP_CI_RUNS_PER_PAGE = 100
#: #9889 : run-name de `tests.yml` (#1343, même motif que `ci.py::pr_run`) :
#: `[PR #N ci-full-<sha> base <sha>]`. Il lie l'exécution à la demande
#: `ci-full-<sha>` ; une étiquette étrangère, un run de PR ordinaire ou un
#: autre workflow ne portent pas ce libellé et ne datent pas le départ.
KEEP_CI_RUN_NAME_RE = re.compile(
    r"\[PR #(?P<number>\d+) (?P<label>ci-(?:lot|full)-(?P<sha>[0-9a-f]{40})) "
    r"base (?P<base>[0-9a-f]{40})\]")
#: #9889 : une ci-full dispatchée (`workflow_dispatch`) n'a pas ce libellé :
#: elle se corrèle à sa demande par `seen` (le plus grand identifiant
#: d'exécution connu avant la pose, écrit par `ameesh ci run`).
KEEP_CI_LABEL_EVENT = "pull_request"
KEEP_CI_DISPATCH_EVENT = "workflow_dispatch"
#: #9889 : statuts GitHub d'une exécution qui n'a pas encore démarré (pas de
#: `run_started_at`) : elle ne ferme pas la fenêtre d'admission.
KEEP_CI_NOT_STARTED = ("queued", "requested", "waiting", "pending")
#: #6567 : un moteur de conteneurs inutilisable dans l'environnement du test.
#: Ces signes le prouvent seuls : le message du shim du ménage
#: (`menage/bin/docker` sans `AMEESH_REAL_DOCKER`), l'exécutable introuvable,
#: ou le démon injoignable dit par le client lui-même.
CONTAINER_ENGINE_UNUSABLE = (
    r"ameesh: container engine not found|"
    r"No such file or directory: '(?:[^']*/)?(?:docker|podman)'|"
    r"Cannot connect to the (?:Docker|Podman) daemon|"
    r"Is the docker daemon running|error during connect|"
    r"unable to connect to Podman socket")
DAEMON_UNREACHABLE_RE = re.compile(
    r"Cannot connect to the (?:Docker|Podman) daemon|"
    r"Is the docker daemon running|error during connect|"
    r"unable to connect to Podman socket", re.IGNORECASE)
#: #6567 : une commande docker/podman en échec. **Seul, son code ne prouve
#: rien** : un moteur sain rend aussi 127 quand la commande lancée dans le
#: conteneur est introuvable (`docker run busybox foo`, B/P2 cx1). L'échec ne
#: compte comme environnement que si la sonde `<exécutable> info`, dans
#: l'environnement de la série (`container_engine_state`), prouve le moteur
#: absent (127, exécutable introuvable : n'excuse qu'un 127) ou son démon
#: injoignable (excuse tout code). C'est le cas h-16, où le shim écrivait son
#: message sur un stderr capturé par le test. La sonde vise l'exécutable
#: **tel qu'écrit** (`exe`) : un nom nu par le `PATH` de la série, un chemin
#: absolu tel quel ; un chemin relatif dépend du cwd du test, inconnu ici, et
#: ne se prouve jamais (B/P2 cx1, second tour).
CONTAINER_FAILED_RE = re.compile(
    r"Command '(?:\[')?(?P<exe>(?:[^'\s]*/)?(?:docker|podman))'?[,\s][^\n]*"
    r"returned non-zero exit status (?P<code>\d+)")
ENGINE_ABSENT = "absent"
ENGINE_UNREACHABLE = "unreachable"


def engine_failure_excused(found: re.Match, unusable: frozenset) -> bool:
    """#6567 : cet échec docker/podman est-il expliqué par la sonde ?"""
    exe, code = found.group("exe"), int(found.group("code"))
    return ((exe, ENGINE_UNREACHABLE) in unusable
            or (code == 127 and (exe, ENGINE_ABSENT) in unusable))


#: sorties qui ne prouvent pas un rouge du lot (environnement, base absente)
#: #4217 : un `tearDownClass`/`setUpClass` en `QueryCanceled` (statement
#: timeout, base de test chargée) est une panne d'infrastructure, jamais un
#: rouge du lot, qu'il sorte dans un module propre ou voisin.
INCONCLUSIVE_RE = re.compile(
    r"(OperationalError|could not connect|connection refused|"
    r"server closed the connection|database system is starting up|"
    r"psql: error|No such file or directory: 'psql'|"
    r"could not translate host name|Temporary failure in name resolution|"
    r"QueryCanceled|canceling statement|statement timeout|timeout expired|"
    r"ModuleNotFoundError: No module named 'psycopg|"
    + CONTAINER_ENGINE_UNUSABLE + r")",
    re.IGNORECASE,
)
#: #4221 : un QueryCanceled ou un lock timeout **reproduit** en rejouant seul,
#: hors charge, est un rouge réel ; hors rejeu, il reste non concluant.
CANCEL_MESSAGE_RE = re.compile(
    r"canceling statement due to (?:statement|lock) timeout|timeout expired",
    re.IGNORECASE,
)
#: #4221 : une erreur levée dans `setUp`/`tearDown` (comme dans
#: `setUpClass`/`tearDownClass`) est une panne de fixture : non concluante
#: même rejouée seule. Seul le corps de la méthode de test peut se confirmer.
FIXTURE_FRAME_RE = re.compile(
    r"^\s+File .*, line \d+, in (?:setUp|tearDown)\s*$", re.MULTILINE)
#: le **message** d'une exception d'environnement (sans les noms de types :
#: un `AssertionError: expected OperationalError` reste un rouge réel, et un
#: `ValueError: expected QueryCanceled` aussi : le nom psycopg est reconnu par
#: la ligne d'exception, pas par le message)
ENV_MESSAGE_RE = re.compile(
    r"could not connect|connection refused|server closed the connection|"
    r"database system is starting up|psql: error|"
    r"No such file or directory: 'psql'|"
    r"could not translate host name|Temporary failure in name resolution|"
    r"canceling statement|statement timeout|timeout expired|"
    r"No module named 'psycopg'|"
    + CONTAINER_ENGINE_UNUSABLE,
    re.IGNORECASE,
)
#: une ligne de résumé unittest
RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
OK_RE = re.compile(r"^OK(?: \(skipped=(\d+)\))?", re.MULTILINE)
FAILED_SUMMARY_RE = re.compile(r"^FAILED \((.*?)\)", re.MULTILINE)
FAIL_HEADER_RE = re.compile(r"^FAIL: ", re.MULTILINE)
ERROR_HEADER_RE = re.compile(r"^ERROR: .*$", re.MULTILINE)
#: la ligne qui ouvre une trace Python ; la dernière du bloc porte l'exception
#: effective.
TRACEBACK_RE = re.compile(r"^Traceback \(most recent call last\):\s*$",
                          re.MULTILINE)
#: lignes de suite d'un message psycopg3 : ce ne sont pas des exceptions
_EXCEPTION_CONTINUATIONS = ("CONTEXT", "DETAIL", "HINT", "QUERY", "STATEMENT")


def last_exception(block: str) -> tuple[str, str] | None:
    """Le nom et le message de la dernière exception effective d'un bloc.

    On part du **dernier** `Traceback (most recent call last):` et on lit la
    première ligne non vide en colonne 0 après ses frames indentées : c'est la
    ligne d'exception, avec ou sans message (`ValueError` nu). Les lignes de
    suite psycopg3 (`CONTEXT:`, `DETAIL:`, `HINT:`…) ne sont jamais
    l'exception ; une ligne source est indentée. None quand le bloc n'a pas de
    traceback ou pas de ligne d'exception lisible (sortie psql, trace
    tronquée).
    """
    matches = list(TRACEBACK_RE.finditer(block or ""))
    if not matches:
        return None
    for raw in (block or "")[matches[-1].end():].splitlines():
        if not raw.strip():
            continue
        if raw[:1].isspace():
            continue
        name, sep, message = raw.partition(":")
        name = name.strip()
        if name in _EXCEPTION_CONTINUATIONS:
            return None
        if not name:
            continue
        return name, (message.strip() if sep else "")
    return None


BLOCK_END_RE = re.compile(r"^=+$", re.MULTILINE)
#: le seuil de preuve forte de #3801, le même que `paquet_horaire.classify`
STRONG_EVIDENCE = 4
#: l'outil qui rend l'attribution `packet_red` d'un rouge de composition
ATTRIBUTION_SCRIPT = "scripts/paquet-attribution.py"
#: #4025 : budget, en secondes (durées du pilote, `tests/parts/durees.json`),
#: des modules voisins ajoutés à une unité ; #4814 : les modules `support`
#: y entrent aussi, avant ceux de la carte
IMPACT_BUDGET_S = 180
#: #4887 : le contrôle « types clients à jour » du job plan, avant la CI
CLIENT_SPEC = "docs/api/openapi-v1.json"
CLIENT_SCHEMA = "ui/src/api/schema.d.ts"
CLIENT_GEN = "ui/scripts/gen-api.mjs"
#: #6676 : le cache partagé par lockfile (`ameesh deps link`, #248) prête au
#: worktree jetable les `ui/node_modules` de l'arbre composé ; `--no-fill` :
#: jamais de `npm ci` réseau dans le tic, une entrée absente reste absente
DEPS_LINK_TIMEOUT = 60
#: #6676 : un « non concluant » faute de modules est compté (`ameesh events`)
CLIENT_TYPES_EVENT = "packet.client_types"
#: les causes de non-concluant qui sont une panne de l'hôte, pas du contenu
CLIENT_MISSING_CAUSES = ("node-absent", "modules-absent")
#: un en-tête d'échec unittest (`FAIL: test (tests.test_x.T.t)`) ; une ligne
#: `FAIL:` produite par le test lui-même n'a pas ce nom pointé et est ignorée
FAIL_LINE_RE = re.compile(
    r"^(FAIL|ERROR):\s+.+?\(((?:tests\.|unittest\.loader\.)[^()]*)\)",
    re.MULTILINE)
TEST_MODULE_RE = re.compile(r"(?:^|\.)tests\.(test_[A-Za-z0-9_]+)")


class PaquetAutoError(RuntimeError):
    """Un geste du script a échoué ; le message porte l'état atteint."""


class CompositionRed(PaquetAutoError):
    """#6272 : la composition est rouge par son contenu, pas par le composeur.

    Un contrat, un test d'unité, un contrôle de gel ou des types clients
    rouges : le composeur a fait son travail et le pilote est déjà prévenu.
    ``main`` sort en ``COMPOSITION_RED_RC`` pour que `paquet-horaire.py` ne
    l'ouvre pas comme une panne du composeur (§16), qui reste rc 1.
    """


class InputError(PaquetAutoError):
    """Un argument ou un état du dépôt ne permet pas de composer."""


class GitError(PaquetAutoError):
    """Une commande git a échoué."""


class EpochLost(PaquetAutoError):
    """#4237 : un geste refusé par la garde d'époque (bail relevé)."""


class PacketPaused(PaquetAutoError):
    """#5084 : une pause de la cible posée pendant la tentative, relue avant de pousser."""


class CarrierClosed(PaquetAutoError):
    """#8290 : le porteur a été clos pendant la composition (h-20261126-01)."""


class CarrierSettled(PaquetAutoError):
    """#4463 : la PR du paquet a fusionné (ou a été close) pendant ses tests."""

    def __init__(self, state: str) -> None:
        self.state = state
        super().__init__("PR %s pendant les tests par unité" % state.lower())


class BudgetSpent(PaquetAutoError):
    """#4463 : l'échéance totale des tests par unité passée en plein rejeu des
    préfixes : non concluant, aucune unité retirée (§3)."""


class ChainRefused(PaquetAutoError):
    """#4237 : une tête testée que `--publish` ne publie pas (chaîne, base)."""


class CompositionBusy(PaquetAutoError):
    """#4329 : une autre composition du même paquet tient son verrou."""

    def __init__(self, name: str, host: str = "", pid: int = 0) -> None:
        self.name = name
        self.host = host
        self.pid = pid
        super().__init__("composition en cours (%s)" % holder_label(host, pid))


class BranchMoved(PaquetAutoError):
    """#11271 : la branche du paquet a bougé sous le bail de la poussée."""


class ForwardCommits(PaquetAutoError):
    """#11292 : la branche du paquet porte un contenu propre hors composition.

    `--force` refuse de le perdre (#10517) ; `main` sort en
    `FORWARD_COMMITS_RC` pour que `paquet-horaire.py` laisse cette tête au
    pilote au lieu d'ouvrir un lot d'empreinte (§16)."""


class TargetMoved(PaquetAutoError):
    """#6891 : la cible a avancé entre la composition et ses tests locaux.

    Le code de la composition (base `base`) n'est plus la référence de #3782
    (tête `head`) : les contrats et les tests par unité ne partent pas sur une
    base périmée. `main` sort en `TARGET_MOVED_RC` ; `paquet-horaire.py`
    journalise le refus avant tests et relance aussitôt la composition sur la
    nouvelle tête, sans attendre le tic suivant.
    """

    def __init__(self, message: str, *, base: str = "", head: str = "") -> None:
        self.base = base
        self.head = head
        super().__init__(message)


#: #9689 : propriétaire du bail de porteur, transmis aux enfants
COMPOSER_ENV = "AMEESH_COMPOSITION_OWNER"
COMPOSER_EPOCH_ENV = "AMEESH_COMPOSITION_EPOCH"


class CompositionClaim:
    """#6563 : le bail de composition du porteur, tenu pendant la composition.

    Le parent `paquet-auto` reste sans dépendance base : un enfant
    `ameesh work packet hold` prend le bail (`packet_composition.Lease`, clé
    par porteur), le renouvelle et le rend quand son entrée standard se ferme
    — c'est-à-dire quand cette composition se termine, meurt ou est tuée avec
    son tube. La première ligne JSON dit si le bail est pris ou tenu par un
    autre.

    `require` avant chaque geste ne se contente pas de vérifier que l'enfant
    vit : un enfant suspendu (SIGSTOP) ou bloqué dans un renouvellement reste
    vivant pendant que le TTL expire et qu'un autre composeur reprend la clé
    du porteur. Il demande donc une preuve fraîche et bornée à la base
    (`ameesh work packet check`, propriétaire et époque attendus) ; bail
    expiré, repris, preuve en dépassement de borne ou illisible = refus.
    """

    def __init__(self, repo: Path, carrier: int, name: str = "",
                 cli: list[str] | None = None, env: dict | None = None):
        self.repo = Path(repo)
        self.carrier = int(carrier)
        self.name = str(name or "")
        self.owner = "paquet-auto:%s:%d:%s" % (
            socket.gethostname(), os.getpid(), uuid.uuid4().hex[:12])
        #: #6563 : binaire `ameesh` ; les bancs peuvent passer
        #: `[sys.executable, "-m", "ameesh.main"]`.
        self.cli = list(cli) if cli else ["ameesh"]
        #: #6563 : environnement des enfants (`None` : celui du parent).
        self.env = dict(env) if env else None
        self.proc: subprocess.Popen | None = None
        self.epoch = 0

    def _command(self) -> list[str]:
        return self.cli + ["work", "packet", "hold", str(self.carrier),
                           "--owner", self.owner, "--ttl", str(CLAIM_TTL_S),
                           "--json"]

    def _check_command(self) -> list[str]:
        return self.cli + ["work", "packet", "check", str(self.carrier),
                           "--owner", self.owner, "--epoch", str(self.epoch),
                           "--json"]

    def start(self) -> "CompositionClaim":
        try:
            self.proc = subprocess.Popen(
                self._command(), cwd=str(self.repo), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=self.env)
        except FileNotFoundError as exc:
            raise PaquetAutoError(
                "bail de composition du porteur #%d : `ameesh` introuvable (%s) ; "
                "aucune composition" % (self.carrier, exc)) from exc
        try:
            ready, _, _ = select.select([self.proc.stdout], [], [],
                                        CLAIM_START_TIMEOUT)
        except (OSError, ValueError) as exc:
            self.stop(force=True)
            raise PaquetAutoError(
                "bail de composition du porteur #%d illisible : %s"
                % (self.carrier, exc)) from exc
        if not ready:
            self.stop(force=True)
            raise PaquetAutoError(
                "bail de composition du porteur #%d : aucune réponse en %d s ; "
                "aucune composition" % (self.carrier, int(CLAIM_START_TIMEOUT)))
        line = (self.proc.stdout.readline() or "").strip()
        data = {}
        if line:
            try:
                data = json.loads(line)
            except ValueError:
                data = {}
        if not data:
            proc, self.proc = self.proc, None
            # `communicate` ferme lui-même le tube (fin de l'entrée standard) ;
            # le fermer avant rendrait son `flush` sur un fichier déjà clos.
            try:
                _out, error = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                _out, error = proc.communicate()
            error = (error or "").strip()
            if proc.returncode == IN_PROGRESS_RC and "composition en cours" in error:
                raise CompositionBusy(
                    self.name, error.split("(", 1)[-1].rstrip(")"), 0)
            raise PaquetAutoError(
                "bail de composition du porteur #%d non pris (rc %s) : %s"
                % (self.carrier, proc.returncode,
                   _tail(error, 5) or "réponse illisible"))
        if data.get("busy") or not data.get("epoch"):
            owner = str(data.get("owner") or "verrou tenu")
            self.stop(force=True)
            raise CompositionBusy(self.name, owner, 0)
        self.epoch = int(data.get("epoch") or 0)
        # #9689 : les enfants (`paquet-compose --record-package`) se disent
        # du détenteur (propriétaire et époque) ; `packet record` refuse tout
        # enregistrement hors d'un bail vivant prouvé dans sa transaction.
        os.environ[COMPOSER_ENV] = self.owner
        os.environ[COMPOSER_EPOCH_ENV] = str(self.epoch)
        return self

    def alive(self) -> bool:
        """L'enfant détenteur vit-il encore (tube ouvert, processus vivant) ?"""
        return self.proc is not None and self.proc.poll() is None

    def verify(self) -> bool:
        """#6563 : preuve fraîche, bornée, que le bail est encore à nous.

        Lecture seule dans un processus court : la base rend le propriétaire
        et l'époque vivants. Un dépassement de `CLAIM_CHECK_TIMEOUT`, une
        sortie non nulle ou illisible, ou une valeur différente vaut refus.
        """
        if not self.owner or not self.epoch:
            return False
        try:
            proc = subprocess.run(
                self._check_command(), cwd=str(self.repo),
                capture_output=True, text=True, timeout=CLAIM_CHECK_TIMEOUT,
                env=self.env)
        except (OSError, subprocess.SubprocessError):
            return False
        if proc.returncode != 0:
            return False
        lines = (proc.stdout or "").strip().splitlines()
        if not lines:
            return False
        try:
            data = json.loads(lines[-1])
        except ValueError:
            return False
        return (data.get("match") is True
                and str(data.get("owner") or "") == self.owner
                and int(data.get("epoch") or 0) == int(self.epoch))

    def require(self) -> None:
        """Refuse un geste quand le bail n'est plus tenu par cette composition.

        Un enfant vivant ne suffit pas : il a pu être suspendu, ou son
        renouvellement bloqué au-delà du TTL, pendant qu'un autre composeur
        reprenait la clé du porteur. La preuve base fraîche tranche.
        """
        if self.proc is None:
            raise EpochLost(
                "bail de composition du porteur #%d non pris : aucun geste"
                % self.carrier)
        if not self.alive():
            error = ""
            try:
                if self.proc.stderr is not None:
                    error = (self.proc.stderr.read() or "").strip()
            except (OSError, ValueError):
                error = ""
            raise EpochLost(
                "bail de composition du porteur #%d perdu%s : aucun geste"
                % (self.carrier, (" (%s)" % _tail(error, 3)) if error else ""))
        if not self.verify():
            raise EpochLost(
                "bail de composition du porteur #%d non prouvé (propriétaire "
                "%s, époque %s) : aucun geste"
                % (self.carrier, self.owner, self.epoch))
        if not self.alive():
            raise EpochLost(
                "bail de composition du porteur #%d perdu pendant la preuve : "
                "aucun geste" % self.carrier)

    def stop(self, *, force: bool = False) -> None:
        """Ferme le tube du détenteur ; le bail est rendu par l'enfant."""
        if os.environ.get(COMPOSER_ENV) == self.owner:
            os.environ.pop(COMPOSER_ENV, None)
            os.environ.pop(COMPOSER_EPOCH_ENV, None)
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=2 if force else 10)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass


class AttributionUnreadable(CompositionRed):
    """Un rouge de voisin ne peut pas être situé sur les préfixes (#4217).

    Aucun retrait automatique : le composeur prévient le pilote et s'arrête,
    pour qu'un agent lise le journal du porteur. C'est un rouge de composition
    (#6272), pas une panne du composeur.
    """

    def __init__(self, why: str, tests=()):
        self.why = " ".join(str(why or "").split())
        self.tests = [str(test) for test in tests if test]
        super().__init__("attribution des préfixes illisible : %s" % self.why)


@dataclass
class Candidate:
    """Un lot prêt de la liste calculée, avec la source exacte à composer."""

    lot: int
    source: str
    branch: str = ""
    title: str = ""
    #: #3916 : la ref de la remise (`refs/ameesh/resolutions/<lot>/…`) quand
    #: la source en est une ; elle n'est sur aucune branche, on la fetch.
    remise_ref: str = ""
    #: #9889 : priorité du lot (1 = P1) et état de cycle de vie, lus dans la
    #: liste calculée. Un lot P1 devenu prêt pendant la composition se reprend
    #: à la recomposition ; les P2/P3 restent à la coupure suivante.
    priority: int | None = None
    state: str = ""
    #: #9889 : instant où le lot est devenu prêt selon ses jalons (gel effectif
    #: et dernier avis applicable, le plus récent des deux). Comparé au départ
    #: réel de la ci-full du paquet conservé (lu à la forge), il distingue un
    #: P1 validé pendant la composition d'un P1 validé après ce départ. 0 :
    #: aucun jalon daté, donc aucune preuve — le lot n'est pas admis.
    ready_ts: float = 0.0


@dataclass
class Unit:
    """Une unité de fusion composée."""

    lot: int
    source: str
    commit: str


@dataclass
class Discarded:
    """Un lot prêt non composé, avec le motif écrit au manifeste."""

    lot: int
    reason: str
    detail: str = ""


@dataclass
class ContractFold:
    """#8395 : le commit de pliage des fragments de révision du contrat.

    ``revisions`` porte ``(numéro, lot, manière)`` dans l'ordre du manifeste ;
    ``files`` les chemins écrits ou retirés (contrat, surface,
    ``CONTRACT_VERSION`` et fragments). Le manifeste cite ``head`` et ces
    révisions : le contrôle d'inclusion sait alors que les lignes de contrat
    ont été repliées par le composeur, pas perdues par un lot.
    """

    head: str
    revisions: list[tuple[str, int, str]]
    files: list[str]


@dataclass
class Composition:
    units: list[Unit]
    discarded: list[Discarded]
    head: str
    #: #4025 : la provenance de la sélection des modules voisins (carte)
    selection: str = ""
    #: #8395 : le pliage du contrat, quand ce paquet porte des fragments
    contract: ContractFold | None = None
    #: #9889 : les P1 admis à une recomposition, effectivement composés. Le
    #: manifeste les nomme avec la raison de leur admission.
    admitted: list[int] = field(default_factory=list)


@dataclass
class Removal:
    """Une unité retirée sur un test ciblé rouge, avec sa preuve."""

    lot: int
    tests: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    attributed: bool = False
    #: #4217 : "" (repli), "3801" (preuve de fichiers) ou "prefixes" (test
    #: rouge situé sur les préfixes de l'empilement).
    proof: str = ""


@dataclass
class TestRun:
    """Une exécution locale de unittest."""

    label: str
    modules: list[str]
    returncode: int | None
    output: str
    seconds: float
    timed_out: bool = False
    #: #4025 : les modules voisins ajoutés (`module`, `reason`, `files`)
    added: list = field(default_factory=list)
    #: Rouge écarté après rejeu des seuls voisins sur la base (#4048).
    ignored_red: bool = False
    log_path: str = ""
    #: #11462 : détail écrit au journal local seulement (extraits des tests
    #: rouges d'un flux), jamais relu par les classements de `output`
    log_detail: str = ""
    #: #4221 : tests rouges sur la tête mais verts sur tous les préfixes de
    #: l'empilement (instables) : non concluants, ils ne retirent aucune unité.
    flaky_tests: list[str] = field(default_factory=list)
    #: #8262 : tests rouges sur la tête **et** sur la base exacte du paquet,
    #: même classe d'échec : rouges de la base, défauts du test (canon §3) ;
    #: non concluants, ils ne retirent aucune unité et ne retiennent pas le
    #: paquet. Un lot de déblocage les porte.
    base_red: list[str] = field(default_factory=list)
    #: #8262 : la classe d'échec (`FAIL`/`ERROR`) de chaque rouge de la base,
    #: reportée dans la preuve notée sur le lot de déblocage.
    base_kinds: dict = field(default_factory=dict)
    #: #4887 : les modules directs de l'unité (ses propres tests et ses voisins
    #: sélectionnés), tels que la série devait les jouer ; vide pour les contrats.
    direct: list[str] = field(default_factory=list)
    #: #10223 : la série n'a pas été rejouée sur cette composition : le cache a
    #: rendu un vert d'une portée identique (valeurs : portée courte, hôte).
    reused: str = ""
    #: #11831 : appelants laissés au gel (au-delà du budget du paquet)
    callers_over: int = 0
    #: #4887 : rouges de voisins conservés faute de rejeu de base concluant ;
    #: consignés non attribués, la ci-full tranche.
    unattributed: list[str] = field(default_factory=list)
    #: #6567 : `(exécutable tel qu'écrit, état)` des moteurs prouvés
    #: inutilisables par la sonde (`container_engine_state`) dans
    #: l'environnement de la série : `absent` ou `unreachable`.
    unusable_engines: frozenset = frozenset()
    #: #7950 : la série n'a jamais été lancée ; la raison est dite en clair
    #: (« délai global de la série atteint (N s) », « arrêt après le contrat
    #: négatif X »). Une série non lancée n'est ni un module joué ni un
    #: « code de retour None ».
    not_started: str = ""
    #: #7950 : la série a été lancée puis coupée par la borne murale globale
    #: (secondes) : le processus n'a pas rendu de code, mais la série a tourné.
    deadline_cut: int | None = None
    #: #7950 : la série a été lancée puis coupée par sa part du délai global
    #: (secondes), réservée aux modules pas encore partis.
    share_cut: int | None = None
    #: #10657 : témoin de contention relevé au départ de la série directe
    #: (créneaux `heavy` occupés, charge par cœur, contrats en vol) ; dit
    #: avec le motif d'une série coupée.
    contention: str = ""
    #: #10786 : contrat non lancé, sa durée mesurée dépasse à elle seule la
    #: capacité de la passe (borne × voies) ; la CI complète du paquet le joue.
    over_capacity: bool = False
    #: #11555 : temps de préparation du guest (checkout, cache de dépendances
    #: du profil, hook before), exclu de la borne de la série et consigné à
    #: part ; 0 quand la série n'a pas été déportée ou pas de préparation.
    prepare_seconds: float = 0.0

    @property
    def green(self) -> bool:
        return self.returncode == 0

    @property
    def finished(self) -> bool:
        """#4814/#4887 : la série est allée au bout de ses modules."""
        return not self.timed_out and self.returncode in (0, 1)

    @property
    def finished_modules(self) -> list[str]:
        """#11599 : les modules réellement allés jusqu'au bout dans ce run.

        Une série arrêtée n'en credite aucun (#4814) ; un run fusionné de
        contrats surclasse ceci pour compter ses enfants module par module."""
        return list(self.modules) if self.finished else []

    def _summary(self) -> dict[str, int]:
        found = FAILED_SUMMARY_RE.search(self.output)
        if not found:
            return {}
        return {name: int(value) for name, value in
                re.findall(r"(\w+)=(\d+)", found.group(1))}

    @staticmethod
    def _error_is_environment(block: str,
                              unusable_engines: frozenset = frozenset()) -> bool:
        """La dernière exception effective du bloc est-elle une panne ?

        Le **nom du type** ne suffit pas : `AssertionError: expected
        OperationalError` est un rouge réel. On lit la ligne d'exception
        effective du **dernier** traceback : les frames indentées, les lignes
        source et les suites psycopg3 (`CONTEXT:`, `DETAIL:`…) ne sont pas des
        exceptions ; un nom nu (`ValueError`) est lu. Une exception réelle
        chaînée après une annulation de requête reste réelle, et un nom psycopg
        sans suffixe `Error` (`QueryCanceled`) est lu comme les autres. Sans
        traceback (sortie psql), on cherche un motif d'infrastructure.
        """
        exception = last_exception(block)
        if exception is None:
            return bool(INCONCLUSIVE_RE.search(block))
        kind, message = exception
        name = kind.rsplit(".", 1)[-1]
        if name == "AssertionError":
            return False
        if name == "QueryCanceled":
            return True
        if ENV_MESSAGE_RE.search(message):
            return True
        # #6567 : un échec de docker/podman n'est une panne que si la sonde de
        # cet exécutable, dans l'environnement de la série, l'a prouvé absent
        # (127 seulement) ou son démon injoignable.
        failed = CONTAINER_FAILED_RE.search(message)
        if failed and engine_failure_excused(failed, unusable_engines):
            return True
        if name in ("ModuleNotFoundError", "ImportError") and "psycopg" in message:
            return True
        return False

    def body_cancel_tests(self) -> set[str]:
        """#4221 : les tests dont un QueryCanceled/lock timeout est l'exception.

        Seuls les `ERROR:` du **corps** d'un test comptent : une erreur de
        `setUpClass`/`tearDownClass` reste une panne de fixture, non
        concluante même rejouée seule. Sert au rejeu hors charge : un même
        test qui redonne ce QueryCanceled reproduit une erreur déterministe,
        alors qu'un QueryCanceled de charge ne revient pas.
        """
        found: set[str] = set()
        for match in FAIL_LINE_RE.finditer(self.output or ""):
            kind, test = match.group(1), match.group(2).strip()
            if kind != "ERROR" or not test:
                continue
            header = match.group(0)
            if header.startswith("ERROR: setUpClass") \
                    or header.startswith("ERROR: tearDownClass"):
                continue
            rest = (self.output or "")[match.end():]
            end = BLOCK_END_RE.search(rest)
            block = rest[:end.start()] if end else rest
            if FIXTURE_FRAME_RE.search(block):
                continue
            exception = last_exception(block)
            if exception is None:
                continue
            name, message = exception
            short = name.rsplit(".", 1)[-1]
            if short == "AssertionError":
                continue
            if short == "QueryCanceled" or CANCEL_MESSAGE_RE.search(message):
                found.add(test)
        return found

    @property
    def real_failure(self) -> bool:
        """Un test négatif réel, même mêlé à une erreur d'environnement.

        Un `FAIL:` (assertion) est toujours réel. Un `ERROR:` n'est une panne
        d'environnement que si **sa** dernière exception matche les motifs
        d'infrastructure ; sinon il est réel. Un run mixte
        `FAIL + OperationalError` est donc rouge, jamais « non concluant ».
        """
        if self.returncode == 0:
            return False
        if self.flaky_tests or self.base_red:
            return False
        if self.timed_out or self.returncode != 1:
            return False
        if FAIL_HEADER_RE.search(self.output):
            return True
        headers = list(ERROR_HEADER_RE.finditer(self.output))
        env_error = False
        for header in headers:
            rest = self.output[header.end():]
            end = BLOCK_END_RE.search(rest)
            block = rest[:end.start()] if end else rest
            if self._error_is_environment(block, self.unusable_engines):
                env_error = True
            else:
                return True
        summary = self._summary()
        failures = int(summary.get("failures", 0))
        errors = int(summary.get("errors", 0))
        if failures:
            return True
        if errors and not env_error:
            return True
        if not headers and not summary and not INCONCLUSIVE_RE.search(self.output) \
                and not any(engine_failure_excused(found, self.unusable_engines)
                            for found in CONTAINER_FAILED_RE.finditer(self.output)):
            # rc 1 sans en-tête ni résumé ni motif connu : un rouge, jamais
            # un non-concluant présumé.
            return True
        return False

    @property
    def inconclusive(self) -> bool:
        if self.flaky_tests or self.base_red:
            return True
        if self.timed_out or self.returncode not in (0, 1):
            return True
        if self.returncode == 1:
            return not self.real_failure
        return False

    @property
    def tests(self) -> int:
        found = RAN_RE.search(self.output)
        return int(found.group(1)) if found else 0

    @property
    def skipped(self) -> int:
        found = OK_RE.search(self.output)
        return int(found.group(1) or 0) if found else 0

    def motive(self) -> str:
        """Pourquoi un run est non concluant, en une ligne."""
        if self.flaky_tests:
            return ("test(s) rouge(s) sur la tête mais vert(s) sur tous les "
                    "préfixes (instable) : %s"
                    % ", ".join(self.flaky_tests[:3]))
        if self.base_red:
            return ("test(s) rouge(s) aussi sur la base du paquet, même classe "
                    "d'échec (rouge de la base, défaut du test) : %s"
                    % ", ".join(self.base_red[:3]))
        # #7950 : un None ne dit pas la même chose selon que la série n'est
        # jamais partie ou qu'elle a été coupée ; le journal doit le dire.
        if self.not_started:
            return "non lancé : %s" % self.not_started
        if self.deadline_cut is not None:
            return ("coupé par le délai global de la série après %d s "
                    "(série lancée, code non rendu)%s" % (
                        self.deadline_cut,
                        " ; au départ : " + self.contention if self.contention else ""))
        if self.share_cut is not None:
            return ("coupé par sa part (%d s) du délai global, réservée aux "
                    "modules suivants" % self.share_cut)
        if self.timed_out:
            return "délai dépassé"
        if self.returncode not in (0, 1):
            return "code de retour %s" % self.returncode
        found = INCONCLUSIVE_RE.search(self.output)
        if not found and self.unusable_engines:
            return ("moteur de conteneurs inutilisable dans l'environnement des "
                    "tests (%s)" % ", ".join("%s info : %s" % pair for pair in
                                              sorted(self.unusable_engines)))
        return _one_line(found.group(0)) if found else "résultat non concluant"

    def cause(self) -> str:
        """#10786 : la famille du motif, comptée par la projection des contrats."""
        if self.flaky_tests:
            return "instable"
        if self.base_red:
            return "rouge-base"
        if self.over_capacity:
            return "hors-capacite"
        if self.not_started:
            return "non-lance"
        if self.deadline_cut is not None:
            return "coupe-serie"
        if self.share_cut is not None:
            return "coupe-part"
        if self.timed_out:
            return "delai"
        if self.returncode not in (0, 1):
            return "code-retour"
        return "autre"

    def excerpt(self, lines: int = 3) -> str:
        """L'extrait : la ligne qui porte le motif, puis la fin de la sortie."""
        raw = [line.strip() for line in self.output.splitlines() if line.strip()]
        found = INCONCLUSIVE_RE.search(self.output)
        chosen: list[str] = []
        if found:
            chosen = [line for line in raw if found.group(0) in line][:1]
        chosen += raw[-lines:]
        return " | ".join(dict.fromkeys(chosen))


# ---------------------------------------------------------------------------
# #10223 : réutiliser un vert de série dont la portée de test est inchangée
# ---------------------------------------------------------------------------

#: Un cache de séries ne se relit pas au-delà : la clé couvre l'arbre et
#: l'environnement, l'âge n'est qu'une borne de disque.
SERIES_CACHE_SCHEMA = "ameesh-paquet-series/1"
SERIES_CACHE_MAX_AGE_S = 7 * 24 * 3600
SERIES_CACHE_MAX_FILES = 2000
SERIES_CACHE_MAX_OUTPUT = 65536
#: Répertoires de service d'un arbre de banc : leur contenu n'est pas le
#: dépôt et ne fait pas partie d'une portée.
SERIES_SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache",
                              ".mypy_cache", ".ruff_cache", ".venv", "venv",
                              "node_modules"})
#: Appels qui chargent un module par nom : suivis s'ils sont résolubles,
#: illisibles sinon (le nom peut venir de la configuration ou d'un appelant).
SERIES_DYNAMIC_IMPORTS = frozenset({"__import__", "import_module"})
#: Appels qui chargent un fichier par chemin : le fichier entre dans la
#: portée par les fichiers suivis non-Python et les scripts ; un chemin hors
#: dépôt relève de l'environnement (hôte, installation), déjà dans la clé.
SERIES_DYNAMIC_PATHS = frozenset({
    "spec_from_file_location", "module_from_spec"})
#: Sentinelle : un chargement dynamique non résolu dans le code applicatif
#: peut atteindre n'importe quel module de `src/`, qui entre alors en bloc.
SERIES_ALL_SRC = "\0all-src"


def _module_source(prefix: Path, module: str) -> Path | None:
    """Le fichier d'un module importable de l'arbre, ou None."""
    parts = [part for part in str(module or "").split(".") if part]
    if not parts:
        return None
    for root in ("", "src", "scripts"):
        base = prefix
        if root:
            base = base / root
        for part in parts:
            base = base / part
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                return candidate
    return None


def _file_module(prefix: Path, path: Path) -> str:
    """Le nom de module d'un fichier de l'arbre (`src/` retiré)."""
    try:
        parts = list(path.relative_to(prefix).with_suffix("").parts)
    except ValueError:
        parts = [path.stem]
    if parts and parts[0] == "src":
        parts = parts[1:]
    return ".".join(parts)


def _relative_module(name: str, here: str, level: int) -> str:
    package = here.rsplit(".", 1)[0] if "." in here else ""
    parts = package.split(".") if package else []
    if level > 1:
        parts = parts[:max(0, len(parts) - (level - 1))]
    if name:
        parts += name.split(".")
    return ".".join(part for part in parts if part)


SERIES_IMPORT_RE = re.compile(
    r"^[ \t]*(?:from[ \t]+(?P<from>[.\w]+)[ \t]+import[ \t]+"
    r"(?P<names>\([^)]*\)|[^\n#]+)"
    r"|import[ \t]+(?P<plain>[^\n#]+))",
    re.MULTILINE)


def _literal_strings(node) -> list[str] | None:
    """Les chaînes portées par un littéral (str, liste/tuple/ensemble/dict)."""
    import ast
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values: list[str] = []
        for item in node.elts:
            part = _literal_strings(item)
            if part is None:
                return None
            values.extend(part)
        return values
    if isinstance(node, ast.Dict):
        values = []
        for item in node.values:
            part = _literal_strings(item)
            if part is None:
                return None
            values.extend(part)
        return values
    return None


def _dynamic_module_argument(node,
                             literals: dict[str, list[str]]
                             ) -> list[str] | None:
    """Les noms de modules d'un argument d'import dynamique, ou None."""
    import ast
    values = _literal_strings(node)
    if values is not None:
        return values
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        return literals.get(node.value.id)
    return None


def _dynamic_references(text: str) -> list[str] | None:
    """Les modules chargés dynamiquement par `text`, None si non résolubles.

    `import_module("a.b")` et `import_module(TABLE[...])`, où TABLE est un
    dictionnaire littéral du module (`mesh_cli.DISCOVERY_SOURCES`), sont
    suivis : leurs cibles entrent dans la portée. Un nom calculé (variable,
    format, environnement : capacité, relais, sandbox, veille) rend la portée
    illisible. Les chargements par chemin sont ignorés ici : les fichiers
    suivis non-Python et les scripts entrent déjà dans la portée.
    """
    import ast
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    literals: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            values = _literal_strings(node.value)
            if values is not None:
                literals[node.targets[0].id] = values
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else "")
        if name in SERIES_DYNAMIC_PATHS:
            continue
        if name not in SERIES_DYNAMIC_IMPORTS:
            continue
        if not node.args:
            return None
        targets = _dynamic_module_argument(node.args[0], literals)
        if targets is None:
            return None
        found.extend(targets)
    return found


def _source_references(source: Path, prefix: Path) -> list[str] | None:
    """Les modules cités par `source` ; None si la lecture n'est pas sûre.

    Un import dynamique peut lire un module que le graphe ne montre pas.
    Quand sa cible est un littéral ou une table littérale, elle est suivie ;
    quand le nom est calculé (configuration, appelant), tout `src/` entre
    dans la portée pour le code applicatif (une avancée de `src/` rejoue la
    série), et la portée est illisible pour un fichier de `tests/`.

    Les imports sont lus par expression régulière (lignes `import`/`from`)
    car `ast.parse` sur les centaines de fichiers d'une portée coûtait 20 s
    par unité ; l'AST n'est pris que pour les fichiers qui contiennent un
    chargement dynamique. Une ligne d'import dans une chaîne est prise pour
    un import : la portée est alors plus large, jamais plus étroite.
    """
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    here = _file_module(prefix, source)
    joined = re.sub(r"\\\r?\n[ \t]*", " ", text)
    dynamic: list[str] = []
    if re.search(
            r"\b(?:__import__|import_module|spec_from_file_location|"
            r"module_from_spec)\s*\(", text):
        extra = _dynamic_references(text)
        if extra is None:
            if here == "tests" or here.startswith("tests."):
                return None
            dynamic = [SERIES_ALL_SRC]
        else:
            dynamic = extra
    found: list[str] = []
    for match in SERIES_IMPORT_RE.finditer(joined):
        base = match.group("from")
        names = match.group("names")
        if base is not None:
            level = len(base) - len(base.lstrip("."))
            if level:
                base = _relative_module(base[level:], here, level)
            if base:
                found.append(base)
            for alias in (names or "").strip().strip("()").split(","):
                name = alias.strip().split(" as ", 1)[0].strip()
                if name and name != "*":
                    found.append("%s.%s" % (base, name) if base else name)
        else:
            for alias in (match.group("plain") or "").split(","):
                name = alias.strip().split(" as ", 1)[0].strip()
                if name:
                    found.append(name)
    found.extend(dynamic)
    return found


def _non_python_entries(prefix: Path) -> list[tuple[str, str]] | None:
    """#10223 : (chemin, condensé) des fichiers non-Python de l'arbre.

    Un test lit ou exécute des fichiers qu'il n'importe pas : workflows,
    scripts de déploiement, empreintes, consignes, données, migrations hors
    glob, les `.py` de `scripts/` chargés par chemin et les `.py` de `tests/`
    lus ou énumérés (garde de contrats, `rglob`). Tous les fichiers suivis
    non-Python, les `.py` de `scripts/` et de `tests/` entrent dans la
    portée ; les autres `.py` sont suivis par le graphe d'imports. Un retrait
    d'unité ne change pas les préfixes des unités antérieures, qui restent
    réutilisés. `git ls-files -s` donne le condensé de blob sans lire le
    contenu ; un arbre modifié (blobs périmés) est illisible. Hors dépôt git
    (banc), l'arbre est parcouru.
    """
    import hashlib
    proc = git(prefix, "ls-files", "-s", "-z", check=False)
    if proc.returncode == 0:
        status = git(prefix, "status", "--porcelain", "-z",
                     "--untracked-files=no", check=False)
        if status.returncode != 0 or status.stdout:
            return None
        entries: list[tuple[str, str]] = []
        for record in proc.stdout.split(b"\0"):
            if not record:
                continue
            meta, tab, raw = record.partition(b"\t")
            fields = meta.split(b" ")
            if not tab or len(fields) != 3:
                return None
            mode, blob, _stage = fields
            if mode == b"160000":  # sous-module : son contenu n'est pas suivi
                return None
            relative = raw.decode("utf-8", "surrogateescape")
            if relative.endswith(".py") and not relative.startswith(
                    ("scripts/", "tests/")):
                continue
            entries.append((relative, blob.decode("ascii")))
        return entries
    entries = []
    for path in sorted(prefix.rglob("*")):
        relative = path.relative_to(prefix)
        if any(part in SERIES_SKIP_DIRS for part in relative.parts):
            continue
        as_posix = relative.as_posix()
        if not path.is_file() or (as_posix.endswith(".py")
                                  and not as_posix.startswith(
                                      ("scripts/", "tests/"))):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            return None
        entries.append((relative.as_posix(), hashlib.sha256(data).hexdigest()))
    return entries


def series_scope_digest(prefix: Path, modules: list[str]) -> str | None:
    """#10223 : le condensé du contenu qu'une série peut lire.

    Modules directs, imports de dépôt suivis récursivement (`__init__.py`
    parents compris), support de tests importé (`tests/__init__.py` compris),
    fichiers suivis non-Python, et `.py` de `scripts/` et `tests/` (lus ou
    énumérés sans import). Deux arbres qui donnent le même condensé ont la
    même portée : un vert de l'un vaut pour l'autre. None dès qu'un fichier,
    un import dynamique non résolu dans `tests/` ou un chemin sort du connu ;
    dans `src/`, un import dynamique non résolu fait entrer tout `src/`.
    """
    import hashlib
    if not prefix.is_dir() or not modules:
        return None
    try:
        root = prefix.resolve()
    except OSError:
        return None
    tree_entries = _non_python_entries(root)
    if tree_entries is None:
        return None
    pending: list[Path] = []
    sources: dict[str, Path | None] = {}

    def source_of(module: str) -> Path | None:
        # 15 000 imports cités pour 600 fichiers : la résolution se mémoïse.
        if module not in sources:
            sources[module] = _module_source(root, module)
        return sources[module]

    def parents_of(module: str) -> list[Path]:
        # `import a.b.c` exécute les `__init__.py` de a, a.b, a.b.c.
        parts = [part for part in str(module or "").split(".") if part]
        found: list[Path] = []
        for index in range(1, len(parts)):
            parent = source_of(".".join(parts[:index]))
            if parent is not None and parent.name == "__init__.py":
                found.append(parent)
        return found

    for module in modules:
        source = source_of(module)
        if source is None:
            return None
        pending.append(source)
        pending.extend(parents_of(module))
    # Le paquet de tests n'est pas ajouté en bloc : un faux agent ou un
    # utilitaire peut charger du code dynamiquement sans être lu par la série.
    # `tests/__init__.py` est le seul support implicite ; les autres entrent
    # par le graphe d'imports.
    tests_init = prefix / "tests" / "__init__.py"
    if tests_init.is_file():
        pending.append(tests_init)
    digest = hashlib.sha256()
    for relative, content in sorted(tree_entries):
        digest.update(b"data\0")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(content.encode("ascii"))
    seen: set[Path] = set()
    while pending:
        path = pending.pop()
        try:
            resolved = path.resolve()
            if root not in resolved.parents and resolved != root:
                return None
            if resolved in seen:
                continue
            seen.add(resolved)
            data = resolved.read_bytes()
            relative = resolved.relative_to(root).as_posix()
        except (OSError, ValueError):
            return None
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).digest())
        if resolved.suffix == ".py":
            references = _source_references(resolved, root)
            if references is None:
                return None
            for module in references:
                if module == SERIES_ALL_SRC:
                    pending.extend(path for path
                                   in (root / "src").rglob("*.py")
                                   if path.is_file())
                    continue
                source = source_of(module)
                if source is not None:
                    pending.append(source)
                    pending.extend(parents_of(module))
    return digest.hexdigest()


def series_execution_inputs(worktree: Path | None) -> str:
    """#10223 : hôte, environnement et outillage qui décident d'un résultat.

    Même liste d'entrées que l'attestation des contrats (`ATTESTATION_ENV` :
    secrets exclus, Postgres et Python compris), plus le pilote de tests, le
    lanceur `ameesh` et le script lui-même : un cache n'est pas relu après un
    changement de ces entrées.
    """
    import hashlib
    environment = {key: value for key, value in os.environ.items()
                   if key in ATTESTATION_ENV or key.startswith(("PYTHON", "LC_"))
                   or (key.startswith("PG") and key != "PGAPPNAME")}
    launcher = shutil.which("ameesh") or ""
    launcher_digest = launcher
    if launcher:
        try:
            launcher_digest = hashlib.sha256(
                Path(launcher).read_bytes()).hexdigest()
        except OSError:
            pass
    try:
        driver = test_driver(worktree) if worktree is not None else ""
    except Exception:  # noqa: BLE001 — une entrée illisible désactive la clé
        driver = (os.environ.get("AMEESH_DRIVER")
                  or os.environ.get("AGENT_MESH_DRIVER") or "")
    payload = {
        "host": socket.gethostname(), "environment": environment,
        "driver": driver, "launcher": launcher_digest,
    }
    try:
        payload["runner"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    except OSError:
        payload["runner"] = ""
    return hashlib.sha256(json.dumps(payload, sort_keys=True,
                                     default=str).encode("utf-8")).hexdigest()


class SeriesCache:
    """#10223 : cache privé des séries vertes, par portée de test.

    En mémoire pour la composition courante (une recomposition réutilise le
    vert d'une unité dont la portée n'a pas bougé) et sous
    `<état>/paquet-series` pour les relances du même hôte (une cible avancée
    hors portée ne rejoue pas les séries). Un vert n'est écrit que complet,
    sans test sauté, et n'est relu que sous `SERIES_CACHE_MAX_AGE_S`. Une
    écriture impossible laisse le cache en mémoire : elle ne retient rien.
    """

    def __init__(self, worktree: Path | None = None, *,
                 root: Path | None = None, log=print) -> None:
        self.worktree = worktree
        self.root = root
        self.log = log
        self.memory: dict[str, dict] = {}
        self._inputs: str | None = None
        self._pruned = False

    def _inputs_digest(self) -> str:
        if self._inputs is None:
            try:
                self._inputs = series_execution_inputs(self.worktree)
            except Exception as exc:  # noqa: BLE001 — cache mémoire seulement
                self.log("cache des séries : entrées d'exécution illisibles "
                         "(%s) : réutilisation en mémoire seulement" % exc)
                self._inputs = ""
        return self._inputs

    def _directory(self) -> Path | None:
        if self.root is not None:
            return self.root
        return Path(_state_dir()) / "paquet-series"

    def key(self, scope: str, modules: list[str]) -> str:
        import hashlib
        payload = {"schema": SERIES_CACHE_SCHEMA, "scope": scope,
                   "modules": list(modules), "inputs": self._inputs_digest()}
        return hashlib.sha256(json.dumps(payload, sort_keys=True)
                              .encode("utf-8")).hexdigest()

    def get(self, scope: str | None, modules: list[str]) -> dict | None:
        if not scope or not modules:
            return None
        key = self.key(scope, modules)
        entry = self.memory.get(key)
        if entry is None:
            directory = self._directory()
            if directory is None:
                return None
            try:
                entry = json.loads((directory / (key + ".json"))
                                   .read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
        if not isinstance(entry, dict) or entry.get("key") != key \
                or entry.get("modules") != list(modules):
            return None
        try:
            age = time.time() - float(entry.get("at") or 0)
        except (TypeError, ValueError):
            return None
        if age > SERIES_CACHE_MAX_AGE_S:
            return None
        self.memory[key] = entry
        return entry

    def put(self, scope: str | None, modules: list[str], run: TestRun) -> None:
        if not scope or not modules or not run.green or run.timed_out \
                or not run.finished or run.returncode != 0 or run.skipped:
            return
        output = run.output or ""
        if len(output.encode("utf-8", "replace")) > SERIES_CACHE_MAX_OUTPUT:
            return
        key = self.key(scope, modules)
        entry = {
            "schema": SERIES_CACHE_SCHEMA, "key": key, "scope": scope,
            "modules": list(modules), "at": time.time(),
            "host": socket.gethostname(), "inputs": self._inputs_digest(),
            "output": output, "seconds": run.seconds,
            "executor": ("déport" if output.startswith("déport sur ")
                         else "local"),
        }
        self.memory[key] = entry
        directory = self._directory()
        if directory is None:
            return
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self._pruned:
                self._pruned = True
                self._prune(directory)
            fd, name = tempfile.mkstemp(prefix=".series-", dir=str(directory))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(entry, stream, sort_keys=True)
                os.replace(name, directory / (key + ".json"))
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name)
        except OSError as exc:
            self.log("cache des séries : écriture impossible (%s) : "
                     "réutilisation en mémoire seulement" % exc)

    @staticmethod
    def _prune(directory: Path) -> None:
        files = sorted(directory.glob("*.json"), key=_mtime, reverse=True)
        cutoff = time.time() - SERIES_CACHE_MAX_AGE_S
        for index, path in enumerate(files):
            if index >= SERIES_CACHE_MAX_FILES or _mtime(path) < cutoff:
                with contextlib.suppress(OSError):
                    path.unlink()


# ---------------------------------------------------------------------------
# Commandes
# ---------------------------------------------------------------------------


def _decode(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def git(repo: Path, *args: str, check: bool = True,
        input_text: str | None = None, timeout: int = GIT_TIMEOUT
        ) -> subprocess.CompletedProcess:
    """Lance `git -C repo …`, sans terminal interactif."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            input=input_text.encode("utf-8") if input_text is not None else None,
            stdin=subprocess.DEVNULL if input_text is None else None,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise GitError("git introuvable : %s" % exc) from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError("git %s : délai de %d s dépassé" % (" ".join(args), timeout)) from exc
    if check and proc.returncode != 0:
        raise GitError(
            "git %s : %s" % (" ".join(args), _decode(proc.stderr).strip() or
                             "code %d" % proc.returncode))
    return proc


def out(repo: Path, *args: str, check: bool = True) -> str:
    return _decode(git(repo, *args, check=check).stdout).strip()


def rev(repo: Path, ref: str) -> str | None:
    """Le commit désigné par `ref`, ou None s'il n'existe pas."""
    proc = git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}",
               check=False)
    return _decode(proc.stdout).strip() if proc.returncode == 0 else None


def tree_of(repo: Path, ref: str) -> str | None:
    proc = git(repo, "rev-parse", "--verify", "--quiet", ref + "^{tree}",
               check=False)
    return _decode(proc.stdout).strip() if proc.returncode == 0 else None


def run_command(cmd: list[str], *, cwd: Path | None = None,
                input_text: str | None = None, timeout: int | None = None,
                env: dict | None = None) -> subprocess.CompletedProcess:
    """Lance une commande non-git, sortie texte, sans shell."""
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            input=input_text.encode("utf-8") if input_text is not None else None,
            stdin=subprocess.DEVNULL if input_text is None else None,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError as exc:
        raise PaquetAutoError("commande introuvable : %s" % cmd[0]) from exc
    except subprocess.TimeoutExpired as exc:
        raise PaquetAutoError(
            "commande %s : délai de %s s dépassé" % (cmd[0], timeout)) from exc


def _output(proc: subprocess.CompletedProcess) -> str:
    return (_decode(proc.stdout) + _decode(proc.stderr)).strip()


def _tail(text: str, lines: int = 40) -> str:
    kept = text.rstrip().splitlines()
    if len(kept) > lines:
        kept = ["[… %d lignes au-dessus]" % (len(kept) - lines)] + kept[-lines:]
    return "\n".join(kept)


#: la marque du script d'étiquetage d'un tour (L73, `containers.SHIM`),
#: stable d'une version du shim à l'autre
CONTAINER_SHIM_MARK = "# Posé par ameesh (L73)"


def _is_container_shim(path: str) -> bool:
    """Le script d'étiquetage d'un tour (L73), pas un moteur."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return CONTAINER_SHIM_MARK in handle.read(256)
    except OSError:
        return False


def real_container_engines(env: dict) -> dict:
    """#6567 (attendu 2) : les moteurs réels à déclarer au shim du `PATH`.

    Quand le premier `docker`/`podman` du `PATH` est le shim du ménage et que
    `AMEESH_REAL_<MOTEUR>` manque (ou ne désigne pas un exécutable réel), le
    shim sort en 127 : un test de l'arbre jetable n'aurait aucun moteur alors
    que l'hôte en a un (h-16). On déclare le premier vrai moteur du même
    `PATH`, comme le tour le fait pour ses tests ciblés (`install_shims`).
    Sans vrai moteur, rien n'est déclaré : l'absence reste vraie et la sonde
    la prouve.
    """
    path = env.get("PATH") or os.defpath
    declared = {}
    for name in ("docker", "podman"):
        variable = "AMEESH_REAL_%s" % name.upper()
        current = env.get(variable) or ""
        if current and os.access(current, os.X_OK) and not _is_container_shim(current):
            continue
        first = shutil.which(name, path=path)
        if not first or not _is_container_shim(first):
            continue
        for directory in path.split(os.pathsep):
            found = shutil.which(name, path=directory or os.curdir)
            if found and not _is_container_shim(found):
                declared[variable] = found
                break
    return declared


def python_env(worktree: Path) -> dict:
    """L'environnement des outils exécutés depuis l'arbre jetable."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(worktree / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # #6567 : le shim du ménage du PATH reçoit son vrai moteur, comme les
    # tests ciblés d'un tour ; sinon `docker` y sort en 127.
    env.update(real_container_engines(env))
    return env


_PYTHON_INTERPRETER: str | None = None
_PYTHON_OVERRIDE: str | None = None


def _supports_psycopg(python: str) -> bool:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh.project_python import _supports_psycopg as supports
    return supports(python)


def project_python(worktree: Path) -> str:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh.project_python import project_python as select
    global _PYTHON_INTERPRETER
    if _PYTHON_OVERRIDE:
        return _PYTHON_OVERRIDE
    if not _PYTHON_INTERPRETER:
        _PYTHON_INTERPRETER = select(worktree)
    return _PYTHON_INTERPRETER


def package_branch(name: str) -> str:
    return PACKAGE_PREFIX + name


def manifest_rel(name: str) -> str:
    return "%s/%s%s.md" % (MANIFEST_DIR, MANIFEST_PREFIX, name)


def validate_name(name: str) -> None:
    if not name or not NAME_RE.fullmatch(name) or ".." in name:
        raise InputError(
            "--name : un nom de paquet sûr attendu (lettres, chiffres, `.`, `_`, "
            "`-` ; pas de `..`), reçu %r" % name)


def validate_branch(repo: Path, branch: str, label: str = "branche") -> None:
    if not branch or branch.startswith("-"):
        raise InputError("%s : une branche attendue, reçu %r" % (label, branch))
    proc = git(repo, "check-ref-format", "--branch", branch, check=False)
    if proc.returncode != 0:
        raise InputError("%s : branche invalide %r" % (label, branch))


def validate_target(repo: Path, target: str) -> None:
    validate_branch(repo, target, "--target")


def fresh_base(repo: Path, target: str) -> str:
    """La tête fraîche d'`origin/<cible>` ; le SHA exact est noté."""
    proc = git(repo, "fetch", "--tags", "--force", "origin", target, check=False,
               timeout=GIT_TIMEOUT)
    if proc.returncode != 0:
        raise PaquetAutoError(
            "fetch origin %s : %s" % (target, _decode(proc.stderr).strip()))
    sha = rev(repo, "origin/" + target) or rev(repo, "FETCH_HEAD")
    if not sha:
        raise PaquetAutoError("origin/%s introuvable après fetch" % target)
    return sha


def remote_branch(repo: Path, branch: str) -> str | None:
    """La tête distante de `branch`, ou None (réseau indisponible = doute)."""
    proc = git(repo, "ls-remote", "--heads", "origin",
               "refs/heads/" + branch, check=False, timeout=GIT_TIMEOUT)
    if proc.returncode != 0:
        raise PaquetAutoError(
            "ls-remote origin %s : %s" % (branch, _decode(proc.stderr).strip()))
    text = _decode(proc.stdout).strip()
    return text.split()[0] if text else None


#: #10517 : sujet du commit de pliage du contrat (#8395), le seul commit simple
#: que paquet-auto pose sur la branche d'un porteur, avec le manifeste
#: historique (seul fichier `MANIFEST_DIR/MANIFEST_PREFIX*`).
CONTRACT_FOLD_SUBJECT = "contrat module v1 : révisions "
#: #10517 : le trailer des fusions d'unités (`paquet-compose.TRAILER_RE`).
FORWARD_TRAILER_RE = re.compile(r"(?im)^[ \t>*-]*ameesh-work[ \t]*:[ \t]*#?\d+[ \t]*$")


def _merge_has_own_content(repo: Path, merge: str, parents: list[str]) -> bool:
    """#10517 : la fusion porte-t-elle un contenu hors de la fusion automatique ?

    Même calcul que la vérification de chaîne (`git merge-tree --write-tree`,
    la stratégie de `paquet-compose`) : un conflit, une fusion à plus de deux
    parents ou un arbre différent de celui de la fusion propre de ses parents
    est un apport propre (résolution, amendement)."""
    if len(parents) != 2:
        return True
    merged = git(repo, "merge-tree", "--write-tree", parents[0], parents[1],
                 check=False)
    tree = _decode(merged.stdout).split("\n", 1)[0].strip()
    return merged.returncode != 0 or tree != tree_of(repo, merge)


def forward_commits(repo: Path, base_sha: str, pushed: str) -> list[tuple[str, str]]:
    """#10517 : les commits de la branche poussée hors composition.

    Une recomposition repart de la base et reprend chaque unité à sa source
    composée : un commit posé en avant sur la branche du porteur (correction
    du pilote, h-20261214-16 : f6da0c18 perdu en 7525f09f) disparaîtrait sous
    `--force-with-lease`. Rend `(sha, sujet)` des commits de la première
    parente de `pushed`, absents de `base_sha` (ni par SHA ni par contenu,
    `--cherry-pick`), qui ne sont ni une fusion ni un commit du composeur
    (pliage du contrat, manifeste seul), puis les fusions sans trailer
    `ameesh-work:` dont le second parent n'est pas dans la base (correction
    fusionnée, relecture B #54805/#54806) et toute fusion dont l'arbre n'est
    pas la fusion automatique de ses parents (B #54810/#54811).
    """
    proc = git(repo, "rev-list", "--first-parent", "--no-merges", "--cherry-pick",
               "--right-only", "--reverse", "%s...%s" % (base_sha, pushed),
               check=False)
    if proc.returncode != 0:
        raise PaquetAutoError("rev-list %s...%s : %s"
                              % (base_sha[:12], pushed[:12], _tail(_decode(proc.stderr))))
    found: list[tuple[str, str]] = []
    for sha in _decode(proc.stdout).split():
        subject = out(repo, "log", "-1", "--format=%s", sha)
        if subject.startswith(CONTRACT_FOLD_SUBJECT):
            continue
        files = out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r",
                    sha).splitlines()
        if files and all(path.startswith("%s/%s" % (MANIFEST_DIR, MANIFEST_PREFIX))
                         for path in files):
            continue
        found.append((sha, subject))
    # Une correction fusionnée sur la branche (merge --no-ff) échappe à la
    # passe ci-dessus : toute fusion de la première parente sans trailer
    # `ameesh-work:` (donc pas une unité composée) dont le second parent n'est
    # pas déjà dans la base (mise à jour depuis la cible) est nommée aussi.
    # B #54810/#54811 : avant ces deux exemptions, une fusion dont l'arbre
    # n'est pas la fusion automatique de ses parents (résolution de conflit,
    # amendement) porte un contenu propre que la recomposition ne reproduit
    # pas : elle est nommée, trailer ou non.
    merges = out(repo, "log", "--first-parent", "--merges", "--reverse",
                 "--format=%H%x1f%P%x1f%s%x1f%B%x1e",
                 "%s..%s" % (base_sha, pushed))
    for record in merges.split("\x1e"):
        fields = record.strip().split("\x1f", 3)
        if len(fields) < 4:
            continue
        sha, parents, subject, body = fields
        if _merge_has_own_content(repo, sha, parents.split()):
            found.append((sha, subject))
            continue
        if FORWARD_TRAILER_RE.search(body):
            continue
        second = parents.split()[1] if len(parents.split()) > 1 else ""
        if not second or git(repo, "merge-base", "--is-ancestor", second, base_sha,
                             check=False).returncode == 0:
            continue
        found.append((sha, subject))
    return found


# ---------------------------------------------------------------------------
# Verrou de composition (#4329)
# ---------------------------------------------------------------------------


def package_name(branch: str) -> str:
    """Le nom de paquet d'une branche `integration/paquet-<nom>`, sinon ""."""
    if not branch.startswith(PACKAGE_PREFIX):
        return ""
    name = branch[len(PACKAGE_PREFIX):]
    return name if NAME_RE.fullmatch(name) else ""


def _git_common_dir(repo: Path) -> Path:
    """Le `.git` **commun** du dépôt (les worktrees le partagent)."""
    text = out(repo, "rev-parse", "--path-format=absolute",
               "--git-common-dir", check=False).strip()
    if not text:
        text = out(repo, "rev-parse", "--git-common-dir").strip()
    path = Path(text)
    if not path.is_absolute():
        path = repo / path
    return path.resolve()


def package_lock_path(repo: Path, name: str) -> Path:
    """Le verrou de composition d'un nom de paquet, sous le `.git` commun."""
    return _git_common_dir(repo) / LOCK_DIR / (name + ".lock")


def holder_label(host: str, pid: int) -> str:
    """« hôte:pid », ou ce qu'on sait du détenteur du verrou."""
    if host and pid > 0:
        return "%s:%d" % (host, pid)
    if host:
        return host
    return "hôte inconnu"


def _read_holder(path: Path) -> tuple[str, int] | None:
    """`hôte:pid` écrit dans le verrou, sans croire qu'il est vivant."""
    try:
        text = path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None
    host, sep, pid = text.rpartition(":")
    if not sep:
        return (host, 0) if host else None
    try:
        return host, int(pid)
    except ValueError:
        return host, 0


#: #4329 : les verrous tenus par ce processus (le sien ne se refuse pas)
_HELD_LOCKS: set[str] = set()


class PackageLock:
    """Le verrou `flock` d'une composition, par nom de paquet (#4329).

    Il vit sous le `.git` commun : le tick et une composition lancée à la main,
    dans le même clone, se voient. Le noyau le rend à la mort du processus,
    donc le worktree d'une tentative morte reste nettoyable sans expiration à
    deviner. Le fichier ne porte `hôte:pid` que pour le message de refus ; la
    vérité de la vie est le `flock`, jamais le pid relu.
    """

    def __init__(self, repo: Path, name: str) -> None:
        self.repo = repo
        self.name = name
        self.path = package_lock_path(repo, name)
        self.fd: int | None = None

    def acquire(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as exc:
            raise PaquetAutoError(
                "verrou de composition %s : %s" % (self.path, exc)) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = _read_holder(self.path) or ("", 0)
            os.close(fd)
            raise CompositionBusy(self.name, *holder) from None
        except OSError as exc:
            os.close(fd)
            raise PaquetAutoError(
                "verrou de composition %s : %s" % (self.path, exc)) from exc
        self.fd = fd
        _HELD_LOCKS.add(str(self.path.resolve()))
        try:
            data = ("%s:%d\n" % (socket.gethostname(), os.getpid())).encode(
                "ascii", "replace")
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, data)
            os.ftruncate(fd, len(data))
        except OSError as exc:
            # le verrou tient : un message sans identité vaut mieux qu'un refus
            print("identité du verrou non écrite : %s" % exc, file=sys.stderr)

    def release(self) -> None:
        if self.fd is None:
            return
        fd, self.fd = self.fd, None
        _HELD_LOCKS.discard(str(self.path.resolve()))
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> "PackageLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def composition_holder(repo: Path, name: str) -> tuple[str, int] | None:
    """Qui tient le verrou de `name`, ou None (#4329).

    Le `flock` partagé non bloquant dit la vie, pas le contenu du fichier : un
    `hôte:pid` laissé par un processus mort ne fait pas refuser. Le processus
    appelant peut être le détenteur : à l'appelant de reconnaître son pid.
    """
    path = package_lock_path(repo, name)
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return _read_holder(path) or ("", 0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def composition_holder_elsewhere(repo: Path, name: str) -> tuple[str, int] | None:
    """Le détenteur du verrou de `name` s'il n'est pas ce processus (#4329)."""
    if str(package_lock_path(repo, name).resolve()) in _HELD_LOCKS:
        return None
    return composition_holder(repo, name)


def compositions_alive_elsewhere(repo: Path) -> bool:
    """#11494 : un verrou de composition du dépôt tenu par un autre processus.

    Un verrou illisible compte comme vivant : le doute garde les arbres.
    """
    folder = _git_common_dir(repo) / LOCK_DIR
    try:
        locks = sorted(folder.glob("*.lock"))
    except OSError:
        return True
    return any(composition_holder_elsewhere(repo, lock.stem) is not None
               for lock in locks)


# ---------------------------------------------------------------------------
# Worktree jetable
# ---------------------------------------------------------------------------


def temporary_parent() -> Path:
    """#5204 : les checkouts volumineux ne vont pas dans le /tmp partagé.

    Garder le TMPDIR choisi par l'appelant hors de /tmp ; sans choix utilisable,
    employer le cache utilisateur, également déclaré par l'unité systemd.
    """
    configured = os.environ.get("TMPDIR")
    parent = Path(configured).resolve() if configured else None
    if parent is None or parent.is_relative_to(Path("/tmp").resolve()):
        parent = Path.home() / ".cache" / "ameesh" / "paquet-auto"
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return parent


def make_worktree(repo: Path, base_sha: str, branch: str) -> Path:
    if rev(repo, "refs/heads/" + branch):
        raise InputError(
            "branche locale %s déjà présente : la supprimer ou choisir un autre "
            "--name" % branch)
    parent = temporary_parent()
    path = Path(tempfile.mkdtemp(prefix="paquet-auto-", dir=str(parent)))
    path.rmdir()
    proc = git(repo, "worktree", "add", "-b", branch, str(path), base_sha,
               check=False)
    if proc.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        raise PaquetAutoError(
            "worktree %s : %s" % (path, _decode(proc.stderr).strip()))
    return path


def reader_worktree(repo: Path, base_sha: str) -> Path:
    """Un worktree détaché à `base_sha` : le code de la cible, pas du paquet.

    #6566 : la liste prête est relue juste avant la poussée. `paquet-candidats`
    refuse un code qui n'est pas la tête de la cible (#3782) : l'arbre composé
    (base + unités) ne convient pas, il faut un checkout exact de la base.
    """
    parent = temporary_parent()
    path = Path(tempfile.mkdtemp(prefix="paquet-auto-base-", dir=str(parent)))
    path.rmdir()
    proc = git(repo, "worktree", "add", "--detach", str(path), base_sha,
               check=False)
    if proc.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        raise PaquetAutoError("worktree de lecture %s : %s"
                              % (path, _decode(proc.stderr).strip()))
    return path


def local_commits(repo: Path) -> set[str]:
    """Les commits présents dans les refs locales, sans fetch promissoire.

    #7740 : un SHA de composition factice (banc) ne doit pas déclencher le
    fetch d'un clone partiel ; `rev-list --all` ne lit que le graphe local.
    """
    proc = git(repo, "rev-list", "--all", check=False)
    if proc.returncode != 0:
        return set()
    return {line.strip() for line in _decode(proc.stdout).splitlines()
            if re.fullmatch(r"[0-9a-f]{40,64}", line.strip())}


def unit_prefix_worktree(repo: Path, commit: str, lot: int) -> Path:
    """#7740 : un worktree détaché sur le **préfixe composé** d'une unité.

    `unit.commit` est la fusion cumulative de la composition à cette unité :
    sa série directe y voit les unités antérieures, jamais les suivantes.
    L'arbre est jetable ; l'interpréteur et les dépendances viennent de
    `project_python` / du clone, comme pour les autres arbres de contrôle.
    """
    parent = temporary_parent()
    path = Path(tempfile.mkdtemp(prefix="paquet-auto-unite-", dir=str(parent)))
    path.rmdir()
    proc = git(repo, "worktree", "add", "--detach", str(path), commit,
               check=False)
    if proc.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        raise PaquetAutoError(
            "préfixe composé #%d (%s) illisible : %s"
            % (lot, commit[:12], _tail(_decode(proc.stderr), 3)))
    return path


def _worktrees_on(repo: Path, branch: str) -> list[Path]:
    """Les worktrees du dépôt ouverts sur la branche locale `branch`."""
    listing = out(repo, "worktree", "list", "--porcelain")
    paths: list[Path] = []
    path = None
    for line in listing.splitlines():
        line = line.strip()
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
        elif line == "branch refs/heads/" + branch and path is not None:
            paths.append(path)
    return paths


def clear_local_branch(repo: Path, branch: str, log=print) -> None:
    """Retire une branche locale de recomposition.

    #3916 : un worktree `paquet-auto-*` gardé par la tentative précédente sur
    cette branche (diagnostic d'échec, déjà dans son courrier) est fermé ;
    tout autre worktree ouvert dessus refuse la recomposition.

    #4329 : un verrou de composition vivant sur ce nom de paquet refuse avant
    toute suppression. Un worktree dont la composition est morte n'a plus de
    verrou (`flock` rendu par le noyau) : il reste nettoyable comme avant.
    """
    if rev(repo, "refs/heads/" + branch) is None:
        return
    name = package_name(branch)
    if name:
        holder = composition_holder_elsewhere(repo, name)
        if holder is not None:
            raise CompositionBusy(name, *holder)
    for path in _worktrees_on(repo, branch):
        if path == repo or not path.name.startswith("paquet-auto-"):
            raise InputError(
                "branche locale %s encore ouverte dans un worktree (%s) : le "
                "fermer avant de recomposer" % (branch, path))
        log("worktree gardé par la tentative précédente fermé : %s" % path)
        remove_worktree(repo, path)
    if _worktrees_on(repo, branch):
        raise InputError(
            "branche locale %s encore ouverte dans un worktree : le fermer "
            "avant de recomposer" % branch)
    git(repo, "branch", "-D", branch)


def remove_worktree(repo: Path, path: Path) -> None:
    git(repo, "worktree", "remove", "--force", str(path), check=False)
    shutil.rmtree(path, ignore_errors=True)
    git(repo, "worktree", "prune", check=False)


def _worktree_branches(listing: str) -> dict[Path, str]:
    """Le chemin -> branche locale de chaque bloc de `worktree list --porcelain`."""
    branches: dict[Path, str] = {}
    path: Path | None = None
    prefix = "branch refs/heads/"
    for line in listing.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
            branches[path] = ""
        elif line.startswith(prefix) and path is not None:
            branches[path] = line[len(prefix):]
    return branches


def prune_stale_worktrees(repo: Path, max_age_hours: float,
                          *, now: float | None = None) -> list[str]:
    """N1 (revue #3807) : borne les worktrees d'échec gardés pour diagnostic.

    Un échec garde son worktree (`--keep-worktree` ou diagnostic) ; une
    minuterie horaire ne doit pas accumuler des checkouts complets. Seuls les
    chemins `paquet-auto-*` **du dépôt** sont retirés, au-delà de
    `max_age_hours` (0 = jamais), puis `worktree prune` ; la branche locale
    reste (petite), le prochain run peut la supprimer avec `--force`.

    #4329 : un worktree dont le paquet a une composition vivante (verrou tenu
    par un autre processus) n'est jamais purgé, quel que soit son âge.

    #11494 : un arbre d'unité (`UNIT_WORKTREE_PREFIXES`) n'est jamais un
    diagnostic : il ne survit à sa passe que si elle a été tuée avant son
    `finally`. Il part sans attendre `max_age_hours` quand aucune autre
    composition du dépôt n'est vivante, et n'est jamais purgé par l'âge
    pendant qu'une autre vit (sans branche, aucun verrou ne le nomme). La
    vie est lue AVANT la liste — une composition lancée ensuite ouvre des
    arbres absents de cette liste — puis relue juste avant chaque retrait.
    """
    units_free = not compositions_alive_elsewhere(repo)
    listing = out(repo, "worktree", "list", "--porcelain", check=False)
    branches = _worktree_branches(listing)
    removed: list[str] = []
    for line in listing.splitlines():
        if not line.startswith("worktree "):
            continue
        path = Path(line[len("worktree "):])
        if path == repo or not path.name.startswith("paquet-auto-"):
            continue
        if path.name.startswith(UNIT_WORKTREE_PREFIXES) and not branches.get(path):
            units_free = units_free and not compositions_alive_elsewhere(repo)
            if units_free:
                git(repo, "worktree", "remove", "--force", str(path), check=False)
                shutil.rmtree(path, ignore_errors=True)
                removed.append(str(path))
            continue
        if max_age_hours <= 0:
            continue
        cutoff = (time.time() if now is None else float(now)) - max_age_hours * 3600
        name = package_name(branches.get(path, ""))
        if name:
            holder = composition_holder_elsewhere(repo, name)
            if holder is not None:
                continue
        try:
            stamp = max(path.stat().st_ctime, path.stat().st_mtime)
        except OSError:
            continue
        if stamp >= cutoff:
            continue
        git(repo, "worktree", "remove", "--force", str(path), check=False)
        shutil.rmtree(path, ignore_errors=True)
        removed.append(str(path))
    if removed:
        git(repo, "worktree", "prune", check=False)
    return removed


# ---------------------------------------------------------------------------
# Liste calculée
# ---------------------------------------------------------------------------


def _errors_by_lot(payload: dict) -> list[Discarded]:
    """Les lots en erreur de lecture du nouveau format (#3813)."""
    entries = payload.get("errors_by_lot")
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise PaquetAutoError(
            "paquet-candidats : errors_by_lot n'est pas une liste")
    out: list[Discarded] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise PaquetAutoError(
                "paquet-candidats : entrée errors_by_lot illisible : %r" % (entry,))
        try:
            lot = int(entry["work_item"])
        except (KeyError, TypeError, ValueError) as exc:
            raise PaquetAutoError(
                "paquet-candidats : errors_by_lot sans work_item : %r" % (entry,)) from exc
        if lot <= 0:
            raise PaquetAutoError(
                "paquet-candidats : errors_by_lot, lot invalide %r" % lot)
        error = " ".join(str(entry.get("error") or "").split())
        out.append(Discarded(
            lot, "erreur paquet-candidats, jamais composé",
            error or "motif non fourni"))
    return out


def error_discards(payload: dict) -> list[Discarded]:
    """Les lots que `paquet-candidats` rend en erreur, jamais composés."""
    return _errors_by_lot(payload)


def check_exclude_reasons(requested: list[int], reasons: list[str]) -> None:
    """#4201 : `--exclude-reason` s'apparie par ordre aux `--exclude`."""
    if len(reasons) > len(requested):
        raise InputError(
            "--exclude-reason : %d raison(s) pour %d --exclude ; apparier "
            "chaque raison à son lot, dans l'ordre"
            % (len(reasons), len(requested)))


def exclude_discards(requested: list[int], reasons: list[str],
                     error_lots: set[int]) -> list[Discarded]:
    """#4201 : les lots retirés par `--exclude`, avec le motif du pilote.

    `--exclude-reason` est répétable et s'apparie **par ordre** aux `--exclude` :
    la i-ème raison décrit le i-ème lot exclu. Sans raison, le motif neutre
    « exclu par le pilote » ; une raison de plus que de lots est une entrée
    invalide (faute de frappe plutôt que motif perdu). Un lot déjà écarté par la
    liste calculée n'est pas répété au manifeste mais consomme sa raison :
    l'appariement des suivants ne glisse pas.
    """
    check_exclude_reasons(requested, reasons)
    discards: list[Discarded] = []
    seen: set[int] = set()
    for index, lot in enumerate(requested):
        if lot in seen:
            continue
        seen.add(lot)
        if lot in error_lots:
            continue
        reason = reasons[index].strip() if index < len(reasons) else ""
        discards.append(Discarded(
            lot, reason or EXCLUDE_DEFAULT_REASON,
            "--exclude, recomposition sans lui"))
    return discards


#: #10237 : fusions de la cible remontées au plus pour relire une composition.
TARGET_MERGE_DEPTH = 8


def target_merge_parent(repo: Path, head: str, target: str | None) -> str | None:
    """#10237 : le premier parent de `head` si `head` n'est qu'une fusion
    propre de la cible dans le paquet, sinon None.

    Propre : deux parents, le second contenu dans `origin/<cible>`, et l'arbre
    de `head` égal à la fusion mécanique des deux parents (aucune retouche à
    la main). La composition du paquet est alors celle du premier parent.
    """
    if not target:
        return None
    parents = out(repo, "rev-list", "--parents", "-n", "1", head,
                  check=False).split()[1:]
    tip = rev(repo, "origin/" + target)
    if len(parents) != 2 or not tip:
        return None
    if git(repo, "merge-base", "--is-ancestor", parents[1], tip,
           check=False).returncode != 0:
        return None
    merged = git(repo, "merge-tree", "--write-tree", parents[0], parents[1],
                 check=False)
    tree = _decode(merged.stdout).split("\n", 1)[0].strip()
    if merged.returncode != 0 or not tree or tree != tree_of(repo, head):
        return None
    return parents[0]


def composition_text(repo: Path, head: str, name: str, *,
                     target: str | None = None, carrier: int = 0,
                     through_target_merge: bool = False) -> str:
    """#7477: exact receipt first, historical Git rendering on absence.

    `through_target_merge` (#10237, récidive de #9922) : une tête sans reçu
    ni manifeste qui n'est qu'une fusion propre de la cible (`main` fusionnée
    à la main dans le paquet, puis gelée) se relit sur son premier parent.
    Réservé aux lecteurs qui recomposent ou situent (tic, --keep-composition),
    jamais à la publication d'une tête.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh import packet_snapshot
    read = head
    for _ in range(TARGET_MERGE_DEPTH + 1):
        text = packet_snapshot.text(checkout=str(repo), head=read,
            branch=package_branch(name), target=target, package_id=carrier or None,
            fallback=lambda: _decode(git(repo, "show",
                "%s:%s" % (read, manifest_rel(name)), check=False).stdout))
        if text or not through_target_merge:
            break
        read = target_merge_parent(repo, read, target)
        if not read:
            break
    if not text:
        raise InputError("composition illisible à la tête %s" % head)
    return text


def composition_manifest(repo: Path, reference: str, name: str, *,
                         target: str | None = None, carrier: int = 0) -> str:
    """#4581/#9889 : le manifeste gelé à `reference`, relu pour la recomposition."""
    sha = rev(repo, reference)
    if sha is None:
        raise InputError("--keep-composition : référence %r introuvable" % reference)
    rel = manifest_rel(name)
    try:
        return composition_text(repo, sha, name, target=target, carrier=carrier,
                                through_target_merge=True)
    except InputError as error:
        raise InputError(
            "--keep-composition : %s illisible sur %s : %s"
            % (rel, sha[:12], error)) from error


#: #9889 : une ligne de la table `## Écartés` (le lot sujet est en tête).
DISCARDED_ROW_RE = re.compile(r"^\|\s*#(\d+)\s*\|")
#: #9889 : mêmes titres que `paquet-inclusion.py` pour la table des écartés.
DISCARDED_HEADING_RE = re.compile(
    r"écart|ecart|retrait|retir|revert|report|exclu|différ", re.IGNORECASE)


def _ci_ts(value: object) -> float | None:
    """#9889 : un horodatage ISO 8601 de la forge en epoch, None si illisible."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass(frozen=True)
class KeptCI:
    """#9889 : ce que le relevé **forgeron** prouve du départ de la ci-full.

    `readable` : l'API a rendu une liste complète et la demande a été
    identifiée ; sinon aucune preuve, aucun P1 n'est admis. `departed_ts` : la
    plus tôt des dates `run_started_at` des exécutions **de la ci-full** de la
    tête conservée — le run de `tests.yml` dont le run-name porte
    `ci-full-<sha>` (#1343), ou une exécution dispatchée corrélée à sa demande
    par `id > seen` — 0 si aucune n'a démarré. Un run de PR étranger, un autre
    workflow ou un push du même commit ne datent pas ce départ. C'est le départ
    réel du contrat, pas la création du run : un P1 validé pendant l'attente en
    file est admis. `checked_ts` : l'instant local d'avant la requête ; un run
    encore en file au relevé n'a pas pu démarrer avant lui, donc un P1 prêt au
    plus tard à cet instant est antérieur au départ, tandis qu'un P1 plus
    tardif n'a aucune preuve. Un run relancé (`run_attempt > 1`) est borné par
    sa création, plus sûre que le départ de l'essai courant.
    """

    readable: bool = False
    departed_ts: float = 0.0
    checked_ts: float = 0.0
    why: str = ""


def _json_pages(text: str) -> list | None:
    """#9889 : pages concaténées d'un `gh api --paginate` sans `--slurp`."""
    decoder = json.JSONDecoder()
    pages: list = []
    at = 0
    while True:
        while at < len(text) and text[at].isspace():
            at += 1
        if at >= len(text):
            return pages
        try:
            page, at = decoder.raw_decode(text, at)
        except ValueError:
            return None
        pages.append(page)


def _gh_api_pages(worktree: Path, endpoint: str) -> tuple[list | None, str]:
    """#9889 : les pages d'un `gh api --paginate`, avec le repli du gh 2.45.

    `--slurp` rend une liste de pages (gh récent). Le gh des hôtes du mesh
    (2.45) répond « unknown flag: --slurp » (#2285/#2295, même repli que
    `fire._api_pages` et `train_ci`) : la lecture est rejouée sans lui et les
    pages concaténées sont décodées une à une. Rend `(pages, why)` ; `pages`
    est None si la lecture ne prouve rien.
    """
    try:
        proc = _gh(worktree, "api", "--paginate", "--slurp", endpoint,
                   timeout=GIT_TIMEOUT)
    except PaquetAutoError:
        return None, "relevé forgeron illisible"
    if proc.returncode == 0:
        try:
            pages = json.loads(_decode(proc.stdout) or "[]")
        except ValueError:
            return None, "relevé forgeron illisible"
        if not isinstance(pages, list):
            return None, "relevé forgeron illisible"
        return pages, ""
    detail = _output(proc)
    if "unknown flag: --slurp" not in detail.casefold():
        return None, "relevé forgeron en échec : %s" % _tail(detail)
    try:
        proc = _gh(worktree, "api", "--paginate", endpoint, timeout=GIT_TIMEOUT)
    except PaquetAutoError:
        return None, "relevé forgeron illisible"
    if proc.returncode != 0:
        return None, "relevé forgeron en échec : %s" % _tail(_output(proc))
    pages = _json_pages(_decode(proc.stdout))
    if pages is None:
        return None, "relevé forgeron illisible"
    return pages, ""


def _ci_full_request_mark(worktree: Path, carrier: int, head: str) -> dict | None:
    """#9889 : la première demande `ci-full-<head>` appliquée, lue au journal.

    Rend la marque `applied` (mode full, tête `head`) la plus ancienne avec son
    `seen` : le plus grand identifiant d'exécution connu avant la pose. Pour un
    dépôt dispatché, dont le run-name ne porte pas l'étiquette, c'est la seule
    corrélation avec l'exécution produite (`id > seen`, comme
    `ci.py::_dispatch_request_runs`) ; None si elle est absente, illisible ou
    sans `seen`. Lecture dans le Python du projet : la base n'est pas
    accessible au processus parent.
    """
    code = """
import json, sys
from ameesh import ci, config, db
conn = None
try:
    conn = db.connect(config.load())
    if conn is None:
        raise RuntimeError("base absente")
    marks = [m for m in ci.request_events(conn, int(sys.argv[1]))
             if m["state"] == "applied" and m["mode"] == "full"
             and m["sha"] == sys.argv[2] and m["seen"] is not None]
    print(json.dumps(marks[0] if marks else None))
finally:
    if conn is not None:
        conn.close()
"""
    try:
        proc = run_command([project_python(worktree), "-c", code,
                            str(carrier), head],
                           cwd=worktree, env=python_env(worktree),
                           timeout=EPOCH_CHECK_TIMEOUT)
    except PaquetAutoError:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(_decode(proc.stdout) or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def kept_ci_started(worktree: Path, carrier: int, head: str) -> KeptCI:
    """#9889 : le départ réel de la ci-full de la tête conservée, lu à la forge.

    `ameesh ci status` lit `st.ci.for_lot`, alimenté par une collecte
    asynchrone : un run démarré mais pas encore collecté y est invisible, et
    une absence locale ne prouve rien (revue cx2). On interroge donc l'API
    GitHub à la composition (`--paginate`, repli du gh 2.45, `total_count`
    vérifié) : la liste est fraîche et complète. Une exécution ne date le
    départ que si elle porte **la demande ci-full** : run de `pull_request`
    dont le run-name nomme `ci-full-<tête>` (#1343) — une étiquette étrangère,
    un run de PR ordinaire ou un autre workflow ne comptent pas —, ou
    `workflow_dispatch` corrélé à la marque `applied` de la demande par
    `id > seen`. Le départ est `run_started_at` ; une exécution encore en file
    n'en a pas et ne ferme pas la fenêtre, que `checked_ts` borne alors à
    l'instant du relevé. Un run sans départ alors qu'il n'est plus en file, un
    run relancé sans création, un run dispatché sans marque corrélable, un
    relevé illisible ou incomplet : aucune preuve, `readable` est faux et
    aucun P1 n'est admis.
    """
    if carrier <= 0 or not head:
        return KeptCI(False, 0.0, 0.0, "porteur ou tête absents")
    head = head.strip().lower()
    endpoint = ("repos/{owner}/{repo}/actions/runs?head_sha=%s&per_page=%d"
                % (head, KEEP_CI_RUNS_PER_PAGE))
    # L'instant d'avant la requête : tout run encore en file au relevé n'a pas
    # pu démarrer avant lui, et un P1 prêt avant cet instant le précède.
    checked_ts = time.time()
    pages, why = _gh_api_pages(worktree, endpoint)
    if pages is None:
        return KeptCI(False, 0.0, 0.0, why)
    if not pages:
        return KeptCI(False, 0.0, 0.0, "relevé forgeron illisible")
    runs: list[dict] = []
    totals: list[int] = []
    for page in pages:
        if not isinstance(page, dict) or not isinstance(
                page.get("workflow_runs"), list):
            return KeptCI(False, 0.0, 0.0, "relevé forgeron illisible")
        try:
            totals.append(int(page.get("total_count")))
        except (TypeError, ValueError):
            return KeptCI(False, 0.0, 0.0, "relevé forgeron sans total")
        runs.extend(page["workflow_runs"])
    if max(totals) != len(runs):
        # Une page perdue ou une liste tronquée ne prouve aucun départ.
        return KeptCI(False, 0.0, 0.0, "relevé forgeron incomplet")
    events: list[tuple[dict, str]] = []
    for run in runs:
        if not isinstance(run, dict):
            return KeptCI(False, 0.0, 0.0, "relevé forgeron illisible")
        if str(run.get("head_sha") or "").strip().lower() != head:
            return KeptCI(False, 0.0, 0.0, "relevé forgeron d'une autre tête")
        event = str(run.get("event") or "").strip().lower()
        if not event:
            return KeptCI(False, 0.0, 0.0, "run sans événement")
        events.append((run, event))
    # Une exécution dispatchée n'a pas de run-name d'étiquette : sa demande se
    # lit au journal (`seen`). Sans marque, aucune corrélation : pas de preuve.
    mark = None
    if any(event == KEEP_CI_DISPATCH_EVENT for _run, event in events):
        mark = _ci_full_request_mark(worktree, carrier, head)
        if mark is None:
            return KeptCI(
                False, 0.0, 0.0,
                "exécution dispatchée sans marque de demande ci-full corrélable")
    starts: list[float] = []
    for run, event in events:
        if event == KEEP_CI_LABEL_EVENT:
            match = KEEP_CI_RUN_NAME_RE.search(
                str(run.get("display_title") or ""))
            if (not match or match.group("sha") != head
                    or not match.group("label").startswith("ci-full-")):
                # Étiquette étrangère, run de PR ordinaire ou autre workflow :
                # ce n'est pas la ci-full, il ne date pas son départ.
                continue
        elif event == KEEP_CI_DISPATCH_EVENT:
            try:
                run_id = int(run.get("id"))
            except (TypeError, ValueError):
                return KeptCI(False, 0.0, 0.0, "run dispatché sans identifiant")
            if run_id <= int(mark.get("seen") or 0):
                # Né avant la demande : dispatch étranger, pas cette ci-full.
                continue
        else:
            # Un push du même commit est le workflow de paquet, pas la ci-full.
            continue
        try:
            attempt = int(run.get("run_attempt") or 1)
        except (TypeError, ValueError):
            return KeptCI(False, 0.0, 0.0, "run sans numéro d'essai")
        created = _ci_ts(run.get("created_at"))
        if attempt > 1:
            # `run_started_at` date l'essai courant : un premier essai a pu
            # partir dès la création, seule borne sûre pour un rerun.
            if created is None:
                return KeptCI(False, 0.0, 0.0, "run relancé sans création")
            starts.append(created)
            continue
        started = _ci_ts(run.get("run_started_at"))
        if started is not None:
            starts.append(started)
            continue
        if str(run.get("status") or "").strip().lower() in KEEP_CI_NOT_STARTED:
            continue
        return KeptCI(False, 0.0, 0.0, "run sans date de démarrage")
    return KeptCI(True, min(starts) if starts else 0.0, checked_ts)


def parse_discarded_motives(text: str) -> dict[int, str]:
    """#11508 : `{lot: motif}` des écartés au manifeste de la composition conservée.

    Même lecture que `parse_discarded_lots` ; le motif est la seconde cellule
    de la ligne. h-20261229-05 : sans lui, la recomposition écrivait « déjà
    écarté au départ de la composition » et la cause d'origine de #11407 était
    perdue au manifeste.
    """
    motives: dict[int, str] = {}
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            section = stripped
            continue
        if not section or not DISCARDED_HEADING_RE.search(section):
            continue
        match = DISCARDED_ROW_RE.match(stripped)
        if match:
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            motives.setdefault(int(match.group(1)),
                               cells[1] if len(cells) > 1 else "")
    return motives


def parse_discarded_lots(text: str) -> set[int]:
    """#9889 : les lots déjà écartés au manifeste de la composition conservée.

    Un lot qui y figure était déjà prêt (ou en erreur, ou exclu) quand la
    composition a été décidée : il a été considéré et n'est pas un P1 « devenu
    prêt depuis ». Un P1 qui n'y figure pas et n'est pas membre est un candidat
    à l'exception, sous réserve de la date de ses jalons. Seul le premier lot
    de la ligne est sujet ; un id cité dans le motif est une référence, jamais
    une exclusion.
    """
    return set(parse_discarded_motives(text))


#: #11508 : le motif d'origine cité par une recomposition (une seule fois,
#: même après plusieurs recompositions). Les bornes du détail sont connues :
#: retirer la borne finale ne retire jamais les parenthèses du motif.
PRIOR_MOTIVE_MARK = "motif d'origine : "
PRIOR_MOTIVE_OPEN = "déjà écarté au départ de la composition (" + PRIOR_MOTIVE_MARK
PRIOR_MOTIVE_CLOSE = ") ; non admis, coupure suivante"


def _prior_motive(motive: str) -> str:
    """#11508 : la cause d'origine d'un écarté, sans empiler les recompositions.

    Le motif cité est lu entre les bornes de la recomposition : les
    parenthèses qui appartiennent au motif, même finales, sont gardées.
    """
    text = str(motive or "").strip()
    start = text.find(PRIOR_MOTIVE_OPEN)
    if start >= 0:
        text = text[start + len(PRIOR_MOTIVE_OPEN):]
        if text.endswith(PRIOR_MOTIVE_CLOSE):
            text = text[:-len(PRIOR_MOTIVE_CLOSE)]
    return text


def composition_snapshot(repo: Path, reference: str, name: str, *,
                         target: str | None = None, carrier: int = 0
                         ) -> tuple[list[tuple[list[int], str]], dict[int, str]]:
    """#9889 : membres composés et lots déjà écartés au manifeste conservé.

    #11508 : les écartés sont rendus avec leur motif (`{lot: motif}`)."""
    text = composition_manifest(repo, reference, name,
                                target=target, carrier=carrier)
    return parse_composition_table(text), parse_discarded_motives(text)


def composition_specs(repo: Path, reference: str, name: str, *,
                      target: str | None = None, carrier: int = 0) -> list[tuple[list[int], str]]:
    """#4581 : la table `## Composition` du manifeste gelé à `reference`."""
    return composition_snapshot(repo, reference, name,
                                target=target, carrier=carrier)[0]


def same_source(worktree: Path, composed: str, candidate: str) -> bool:
    """Le candidat pointe-t-il le commit de la source **composée** ?

    La table `## Composition` écrit la source abrégée (#3629, `--short=12`) ;
    on la résout donc dans le worktree avant de comparer au SHA complet du
    candidat. Une source composée absente du clone n'est jamais reprise en
    silence : elle va à la coupure suivante (l'invariant « second parent de la
    tête gelée » est ainsi vérifié, pas supposé). Le SHA du candidat est résolu
    de même quand il est présent.
    """
    if not composed or not candidate:
        return False
    resolved = rev(worktree, composed)
    if resolved is None:
        return False
    return resolved == (rev(worktree, candidate) or candidate)


def _is_p1(candidate: Candidate) -> bool:
    """#9889 : le lot est-il P1 dans la liste calculée ?"""
    try:
        return int(candidate.priority) == KEEP_ADMIT_PRIORITY
    except (TypeError, ValueError):
        return False


def merges_clean(worktree: Path, base: str, candidate: Candidate) -> bool:
    """#9889 : la source du candidat fusionne-t-elle proprement sur la base ?

    La liste calculée a déjà fait cet essai à sa lecture ; il est refait ici,
    sur la base exacte de la recomposition, parce que l'admission d'un P1 ne
    doit jamais composer une source qui ne s'applique pas proprement. Une
    source absente du clone (remise non fetchée, branche disparue) n'est pas
    admise : sa lecture n'est pas une preuve de propreté.
    """
    if not base:
        return False
    try:
        ensure_source(worktree, candidate)
    except PaquetAutoError:
        return False
    if not candidate.source:
        return False
    return git(worktree, "merge-tree", "--write-tree", base, candidate.source,
               check=False).returncode == 0


def keep_composition(candidates: list[Candidate],
                     specs: list[tuple[list[int], str]], *,
                     worktree: Path,
                     already_discarded: set[int],
                     prior_discarded: set[int] | dict[int, str] | None = None,
                     base: str = "",
                     kept_ci: KeptCI | None = None,
                     refresh: list[int] | tuple[int, ...] = ()
                     ) -> tuple[list[Candidate], list[Discarded]]:
    """#4581 : restreint la liste prête aux membres de la composition précédente.

    `specs` vient du manifeste gelé de la composition à conserver ;
    `already_discarded` porte les lots déjà écartés (erreurs de la liste
    calculée, `--exclude`, groupe parallèle). Un membre n'est repris que sur sa
    source composée : une nouvelle tête, un lot sorti de la liste prête ou les
    lots d'une unité de résolution sont écrits aux écartés pour la coupure
    suivante, jamais composés ici. Tout lot prêt qui n'était pas dans la
    composition précédente est nommé de même.

    #10013 : un membre **revalidé** (`refresh`) est la seule exception à la
    source composée : sa nouvelle tête gelée remplace l'ancienne source, et il
    entre dans la même composition (donc dans la même ci-full). Le tic ne le
    demande que lorsque la liste calculée le dit prêt (verdicts acquis sur
    cette tête) ; un lot absent de la liste reste écarté, jamais deviné.

    #9889 : un lot **P1** qui n'était pas au manifeste
    conservé (`prior_discarded` est la table `## Écartés` de ce manifeste, donc
    l'instantané du début de composition), qui n'a pas été écarté depuis et
    dont les jalons (`ready_ts`) datent d'au plus le départ réel de la ci-full
    du paquet conservé (`kept_ci.departed_ts`, lu à la forge) est admis avec
    les membres, s'il fusionne proprement sur `base`. Il entre dans la même
    passe de contrats et de tests ciblés ; un rouge le retire par le chemin
    ordinaire. Les P2/P3, les P1 déjà considérés au départ, les P1 validés
    après ce départ et les conflits gardent `KEEP_READY_REASON` ; un run encore
    en file (fenêtre ouverte jusqu'à `kept_ci.checked_ts`) et un relevé
    illisible (pas de preuve) sont distingués.
    """
    kept_ci = kept_ci or KeptCI()
    # #11508 : un ensemble (appelant antérieur) ne porte aucun motif.
    prior_motives = (dict(prior_discarded) if isinstance(prior_discarded, dict)
                     else dict.fromkeys(prior_discarded or (), ""))
    prior_discarded = set(prior_motives)
    refreshed = {int(lot) for lot in refresh or ()}
    base = base or rev(worktree, "HEAD") or ""
    by_lot = {candidate.lot: candidate for candidate in candidates}
    members: list[Candidate] = []
    discarded: list[Discarded] = []
    seen: set[int] = set(already_discarded)
    for lots, source in specs:
        if any(lot in seen for lot in lots):
            seen.update(lots)
            continue
        seen.update(lots)
        if len(lots) != 1:
            # paquet-auto ne compose pas de résolution (jugement humain) ; une
            # telle unité ne se reprend pas sans la relire. Chaque lot de
            # l'unité est nommé aux écartés : sinon les suivants ne seraient
            # ni composés ni expliqués au contrôle d'inclusion (#4593).
            detail = ("unité de résolution (%s), non reprise par une recomposition"
                      % ", ".join("#%d" % lot for lot in lots))
            discarded.extend(Discarded(lot, KEEP_NOT_READY_REASON, detail)
                             for lot in lots)
            continue
        lot = lots[0]
        candidate = by_lot.get(lot)
        if candidate is None:
            discarded.append(Discarded(
                lot, KEEP_NOT_READY_REASON,
                "composé %s, plus dans la liste prête" % source[:12]))
            continue
        if lot in refreshed and not same_source(worktree, source, candidate.source):
            # #10013 : membre revalidé, admis à sa nouvelle tête. L'ancienne
            # source n'a plus à être lue : c'est la nouvelle qui est composée.
            print("membre revalidé #%d : source composée %s remplacée par la "
                  "tête gelée %s (#10013)"
                  % (lot, source[:12], candidate.source[:12]), flush=True)
            members.append(candidate)
            continue
        if rev(worktree, source) is None:
            # la source composée est le second parent d'une fusion de la tête
            # gelée : absente du clone, elle ne se reprend pas en silence.
            discarded.append(Discarded(
                lot, KEEP_NOT_READY_REASON,
                "source composée %s introuvable dans le clone" % source[:12]))
            continue
        if not same_source(worktree, source, candidate.source):
            discarded.append(Discarded(
                lot, KEEP_REFROZEN_REASON,
                "composé %s, tête actuelle %s : pas de ci de paquet sur la "
                "nouvelle tête" % (source[:12], candidate.source[:12])))
            continue
        candidate.source = source
        members.append(candidate)
    for candidate in candidates:
        if candidate.lot in seen:
            continue
        seen.add(candidate.lot)
        if _is_p1(candidate) and candidate.lot not in prior_discarded:
            # #9889 : la fenêtre est [début de la composition, départ réel de
            # sa ci-full], lu à la forge. Un run encore en file n'a pas de
            # départ : la fenêtre reste ouverte jusqu'à l'instant du relevé,
            # et un P1 prêt plus tard n'a plus de preuve (le run peut démarrer
            # entre les deux). Un relevé illisible ne prouve rien.
            if candidate.ready_ts <= 0:
                discarded.append(Discarded(
                    candidate.lot, KEEP_READY_REASON,
                    "P1 sans date de jalon : pas de preuve qu'il a manqué le "
                    "paquet avant le départ de sa ci-full ; non admis, coupure "
                    "suivante"))
                continue
            if not kept_ci.readable:
                discarded.append(Discarded(
                    candidate.lot, KEEP_READY_REASON,
                    "P1 sans relevé de ci-full lisible (%s) : pas de preuve du "
                    "départ ; non admis, coupure suivante"
                    % (kept_ci.why or "relevé illisible")))
                continue
            if kept_ci.departed_ts > 0:
                if candidate.ready_ts > kept_ci.departed_ts:
                    discarded.append(Discarded(
                        candidate.lot, KEEP_READY_REASON,
                        "P1 prêt après le départ réel de la ci-full de la "
                        "composition conservée (%s > %s) ; non admis, coupure "
                        "suivante"
                        % ("%.0f" % candidate.ready_ts,
                           "%.0f" % kept_ci.departed_ts)))
                    continue
            elif (kept_ci.checked_ts <= 0
                  or candidate.ready_ts > kept_ci.checked_ts):
                # Aucun départ au relevé, mais le P1 est devenu prêt après :
                # le run peut démarrer avant ce jalon, rien ne prouve l'ordre.
                discarded.append(Discarded(
                    candidate.lot, KEEP_READY_REASON,
                    "P1 prêt après le relevé forgeron, aucun départ constaté : "
                    "le run peut démarrer avant ce jalon ; non admis, coupure "
                    "suivante"))
                continue
            if merges_clean(worktree, base, candidate):
                members.append(candidate)
                continue
            discarded.append(Discarded(
                candidate.lot, KEEP_READY_REASON,
                "P1 prêt depuis le début de la composition, mais sa source "
                "(%s) ne fusionne pas proprement sur la base %s ; coupure "
                "suivante" % (candidate.source[:12], base[:12])))
            continue
        if candidate.lot in prior_discarded:
            # #11508 : la cause d'origine reste au manifeste ; sans elle, la
            # ligne ne dit plus pourquoi le lot prêt n'a pas été composé.
            prior = _prior_motive(prior_motives.get(candidate.lot, ""))
            detail = (PRIOR_MOTIVE_OPEN + (prior or "motif non relu au manifeste")
                      + PRIOR_MOTIVE_CLOSE)
        else:
            detail = ("hors de la composition conservée ; non admis, coupure "
                      "suivante")
        discarded.append(Discarded(candidate.lot, KEEP_READY_REASON, detail))
    return members, discarded


def unique_discarded(items: list[Discarded],
                     units: list[Unit] = ()) -> list[Discarded]:
    """#6579 : conserver chaque motif une fois, dans son ordre d'apparition.

    #6727 : un écart d'un passage précédent (conflit avec une unité retirée
    depuis) tombe si la recomposition a composé son lot (`units`) : un lot
    composé n'est jamais aux écartés du même manifeste.
    """
    composed = {unit.lot for unit in units}
    seen: set[tuple[int, str]] = set()
    result: list[Discarded] = []
    for item in items:
        key = (item.lot, item.reason)
        if item.lot in composed:
            continue
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def changed_units(units: list[Unit], current: dict[int, str]) -> list[Discarded]:
    """#6566 : les unités dont le gel a changé depuis la composition.

    `current` est la source courante de chaque lot prêt, relue sur la base
    exacte juste avant la poussée. Un lot sorti de la liste prête (build,
    erreur, conflit) ou regelé (nouvelle source) ne se pousse pas sur la tête
    composée : il va à la coupure suivante avec le motif de #4581, et le paquet
    est recomposé sans lui. Une unité de résolution n'a qu'une source composée
    et suit la même règle.
    """
    changes: list[Discarded] = []
    for unit in units:
        source = current.get(unit.lot)
        if source is None:
            changes.append(Discarded(
                unit.lot, KEEP_NOT_READY_REASON,
                "composé %s, plus dans la liste prête" % unit.source[:12]))
        elif source != unit.source:
            changes.append(Discarded(
                unit.lot, KEEP_REFROZEN_REASON,
                "composé %s, tête actuelle %s : pas de ci de paquet sur la "
                "nouvelle tête" % (unit.source[:12], source[:12])))
    return changes


def _mark_time(mark: object) -> float:
    """#9889 : l'instant d'un jalon (`at_ts`), 0 s'il est absent ou illisible."""
    if not isinstance(mark, dict):
        return 0.0
    try:
        return float(mark.get("at_ts") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def candidate_ready_ts(entry: dict) -> float:
    """#9889 : l'instant où la liste calculée a vu le lot prêt.

    Le gel effectif et le dernier avis applicable sont les deux jalons de la
    liste ; le lot n'est prêt qu'une fois les deux acquis, donc le plus récent
    des deux. Un gel effectif sans avis (classe légère, dispense) suffit : le
    gel est alors le jalon. Aucun jalon daté rend 0, jamais une date inventée.
    """
    freeze = entry.get("freeze")
    if not isinstance(freeze, dict):
        return 0.0
    return max(_mark_time(freeze.get("declared")),
               _mark_time(freeze.get("verdict")))


def compute_candidates(worktree: Path, target: str, base_sha: str,
                       ready_out: Path, *, tolerate_landing: bool = False,
                       note_waiting: bool = False
                       ) -> tuple[list[Candidate], dict]:
    """`paquet-candidats.py` **du worktree**, à la base exacte du paquet.

    #3813 : rc 3 est une liste utilisable avec des lots en erreur ; ces lots
    sont écartés (`errors_by_lot`), jamais composés. rc 1/2, ou un rc 3 sans
    `errors_by_lot`, interrompent : on ne compose pas sur une liste dont la
    lecture globale a échoué.

    #6981 : avec `tolerate_landing`, le décalage #3782 est assumé
    (`--allow-code-mismatch`) puis relu ici : il ne passe que si le code est
    `base_sha`, propre, et que la référence n'en diffère que par des commits
    d'atterrissage de coupure (§12). Tout autre décalage reste un refus.

    #7989 : `note_waiting` écrit sur chaque lot validé en attente une note
    idempotente par cause (premier calcul de composition). Jamais sur une
    relecture de gel (`tolerate_landing`) ni un calcul de contrôle.
    """
    script = worktree / CANDIDATES_SCRIPT
    if not script.is_file():
        raise PaquetAutoError(
            "%s absent de l'arbre %s : la liste calculée ne peut pas être lue"
            % (CANDIDATES_SCRIPT, worktree))
    python = project_python(worktree)
    cmd = [python, str(script), "--repo", str(worktree),
           "--target", target, "--base", base_sha, "--json",
           "--ready-out", str(ready_out)]
    if tolerate_landing:
        cmd.append("--allow-code-mismatch")
    if note_waiting:
        cmd.append("--note-waiting")
    proc = run_command(cmd, cwd=worktree, timeout=DEFAULT_TIMEOUT,
                       env=python_env(worktree))
    stdout = _decode(proc.stdout)
    payload = None
    if stdout.lstrip().startswith("{"):
        try:
            payload = json.loads(stdout)
        except ValueError:
            payload = None
    if proc.returncode not in (0, 3):
        # #9974 : la cible peut avancer entre `fresh_base` et cette lecture
        # (l'atterrissage d'une coupure, par exemple). `paquet-candidats` lit
        # alors une référence que ce clone n'a pas encore fetchée et refuse
        # « référence absente du dépôt » : c'est un déplacement de la cible,
        # pas une panne du composeur. On la relit (le fetch rend le commit
        # local) et, si la base n'est plus sa tête, `TargetMoved` fait
        # relancer la composition tout de suite (rc 6) au lieu d'un rc 1 et
        # d'un lot d'empreinte §16.
        text = _output(proc)
        if "le code exécuté n'est pas" in text:
            fresh = fresh_base(worktree, target)
            if fresh != base_sha:
                raise TargetMoved(
                    "la cible %s a avancé entre la base %s et la lecture des "
                    "candidats (%s) : %s ; rien n'est poussé, recomposition "
                    "immédiate sur la nouvelle tête"
                    % (target, base_sha[:12], fresh[:12], _tail(text)),
                    base=base_sha, head=fresh)
        if payload and payload.get("errors"):
            raise PaquetAutoError(
                "paquet-candidats : liste inutilisable (rc %d), on ne compose "
                "pas dessus : %s"
                % (proc.returncode,
                   "; ".join(str(error) for error in payload["errors"])))
        raise PaquetAutoError(
            "paquet-candidats a refusé (rc %d) : %s"
            % (proc.returncode, _tail(_output(proc))))
    if payload is None:
        raise PaquetAutoError(
            "paquet-candidats : sortie JSON illisible : %s"
            % _tail(stdout or _decode(proc.stderr)))
    if payload.get("schema") != "ameesh-packet-candidates/1":
        raise PaquetAutoError(
            "paquet-candidats : schéma inattendu %r" % payload.get("schema"))
    errored = _errors_by_lot(payload)
    if proc.returncode == 3 and not errored:
        raise PaquetAutoError(
            "paquet-candidats : rc 3 sans errors_by_lot (format antérieur à "
            "#3813), on ne compose pas sur une liste dont l'export est partiel")
    if proc.returncode == 0 and payload.get("errors"):
        raise PaquetAutoError(
            "paquet-candidats : liste incohérente (rc 0 avec des erreurs), on "
            "ne compose pas dessus : %s"
            % "; ".join(str(error) for error in payload["errors"]))
    if payload.get("base_source") != "option":
        raise PaquetAutoError(
            "paquet-candidats n'a pas lu la base imposée (%r) : la liste ne "
            "correspond pas au worktree" % payload.get("base_source"))
    if tolerate_landing:
        refusal = landing_mismatch(worktree, base_sha, payload)
        if refusal:
            raise PaquetAutoError("paquet-candidats a refusé (rc 2) : %s" % refusal)
    error_lots = {item.lot for item in errored}
    by_id = {int(entry["work_item"]): entry for entry in payload.get("candidates") or []}
    candidates: list[Candidate] = []
    for lot in payload.get("ready") or []:
        lot = int(lot)
        if lot in error_lots:
            continue
        entry = by_id.get(lot)
        if entry is None:
            raise PaquetAutoError("paquet-candidats : #%d prêt sans entrée" % lot)
        source = str(entry.get("source") or entry.get("published_head") or "").strip()
        if not source:
            raise PaquetAutoError("paquet-candidats : #%d prêt sans source" % lot)
        remise = entry.get("remise")
        remise_ref = str(remise.get("ref") or "") if isinstance(remise, dict) else ""
        try:
            priority = int(entry["priority"]) if entry.get("priority") is not None else None
        except (TypeError, ValueError):
            priority = None
        candidates.append(Candidate(
            lot=lot, source=source, branch=str(entry.get("branch") or ""),
            title=str(entry.get("title") or ""), remise_ref=remise_ref,
            # #9889 : l'admission à une recomposition lit la priorité, l'état
            # et les jalons datés de la liste calculée, jamais un courrier.
            priority=priority, state=str(entry.get("state") or ""),
            ready_ts=candidate_ready_ts(entry)))
    return candidates, payload


#: #6891 : `scripts/paquet-candidats.py` chargé en module, pour appliquer ses
#: gardes #3782 (`code_reference`, `code_provenance`, `code_refusal`) sans en
#: recopier la lecture. Le module vient du même arbre que ce script : c'est le
#: code exécuté par le composeur.
_CANDIDATES_GUARD = None


def candidates_guard():
    """Les gardes #3782 de `paquet-candidats.py`, chargées une fois."""
    global _CANDIDATES_GUARD
    if _CANDIDATES_GUARD is None:
        path = Path(__file__).resolve().parent / Path(CANDIDATES_SCRIPT).name
        spec = importlib.util.spec_from_file_location(
            "paquet_candidats_guard", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["paquet_candidats_guard"] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            # #6981 : un chargement en échec ne laisse pas de module à moitié
            # exécuté dans `sys.modules` ; l'appel suivant recharge.
            sys.modules.pop("paquet_candidats_guard", None)
            raise
        _CANDIDATES_GUARD = module
    return _CANDIDATES_GUARD


#: #6981 : les relations #3782 qui disent une cible déplacée (le code de la
#: base lui est antérieur, ou elle a été réécrite). Les autres refus
#: (`absent`, `dirty`, `unknown`) sont une lecture en panne, pas un
#: déplacement : ils ne consomment pas les relances immédiates de
#: `paquet-horaire.py`.
MOVED_RELATIONS = frozenset(("behind", "diverged"))


def cutoff_landing_only(repo: Path, base: str, head: str) -> bool:
    """#6981 : `head` ne diffère de `base` que par des commits d'atterrissage.

    §12 : « sauf pour les seuls commits d'atterrissage d'une coupure (version,
    notes) ». La preuve est celle de la fusion automatique
    (`packet_automerge._cutoff_landing_only`, #3534) : chaque commit de
    l'intervalle porte `ameesh-release:` et ne change que la ligne de version
    de `pyproject.toml` et `docs/versions/*.md`. Illisible = False.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh.packet_automerge import _cutoff_landing_only
    return _cutoff_landing_only(str(repo), base, head)


def landing_mismatch(worktree: Path, base_sha: str, payload: dict) -> str:
    """#6981 : le refus #3782 d'une liste lue avec `--allow-code-mismatch`.

    "" si le code est la référence, ou s'il est `base_sha`, propre, et que la
    référence n'en diffère que par des atterrissages de coupure ; sinon le
    motif du refus que `paquet-candidats` aurait rendu.
    """
    relation = str(payload.get("code_relation") or "unknown")
    code = str(payload.get("code_sha") or "")
    ref = str(payload.get("code_ref") or "")
    if relation == "same" and not payload.get("code_dirty"):
        return ""
    if (relation == "behind" and code == base_sha and ref
            and not payload.get("code_dirty")
            and cutoff_landing_only(worktree, base_sha, ref)):
        print("paquet-candidats : référence %s en avance sur la base %s par "
              "des atterrissages de coupure seuls, décalage toléré (§12)"
              % (ref[:12], base_sha[:12]), flush=True)
        return ""
    return candidates_guard().code_refusal(
        payload, ref, str(payload.get("code_ref_source") or "project-target")) \
        or "code %s décalé de la référence %s (%s)" % (
            code[:12] or "?", ref[:12] or "?", relation)


def ensure_reference(repo: Path, target: str, base_sha: str) -> None:
    """#6891 : la base de composition est-elle encore la référence du code ?

    `freeze_changes` applique déjà la garde #3782 juste avant la poussée, mais
    après les contrats — 12 min au constat h-11, quand le commit d'atterrissage
    de la coupure arrive pendant la composition. Ici la tête de la cible est
    relue (`fetch` du clone du composeur, donc le clone est à jour) et le code
    de `base_sha` est confronté à cette référence avec les fonctions de
    `paquet-candidats.py` (#3782) : un décalage lève `TargetMoved`, rien n'est
    poussé, et l'appelant recompose aussitôt sur la nouvelle tête
    (`TARGET_MOVED_RC`) sans attendre le tic suivant. La relecture du gel juste
    avant la poussée reste en place : la cible peut encore bouger pendant les
    tests.

    `code_refusal` fait foi : un code qui *contient* la référence (`ahead`)
    passe, comme pour `paquet-candidats` ; seuls les cas qu'il refuse
    (`behind`, `absent`, `diverged`, `dirty`, `unknown`) arrêtent les tests.

    #6981 : une cible avancée par les seuls commits d'atterrissage d'une
    coupure (§12 : version et notes, `[skip ci]`) garde la composition ; la
    relecture du gel tolère ce même décalage (`tolerate_landing`).
    Seuls `behind` et `diverged` lèvent `TargetMoved` (relance immédiate) ; un
    autre refus (`absent`, `dirty`, `unknown`) n'est pas un déplacement de la
    cible et lève `PaquetAutoError` avec sa cause, sans relance immédiate.
    """
    fresh = fresh_base(repo, target)
    if fresh == base_sha:
        return
    if cutoff_landing_only(repo, base_sha, fresh):
        print("cible %s avancée par des atterrissages de coupure seuls (%s → "
              "%s) : composition gardée (§12)"
              % (target, base_sha[:12], fresh[:12]), flush=True)
        return
    # Un worktree de lecture à la base exacte : c'est ce code-là que les tests
    # locaux exécuteraient, et `code_provenance` y lit l'arbre, pas le clone.
    reader = reader_worktree(repo, base_sha)
    try:
        guard = candidates_guard()
        ref, ref_source = guard.code_reference(reader, reader, fresh)
        provenance = guard.code_provenance(reader, ref)
        refusal = guard.code_refusal(provenance, ref, ref_source)
    finally:
        remove_worktree(repo, reader)
    if not refusal:
        return
    relation = str(provenance.get("code_relation") or "unknown")
    if relation not in MOVED_RELATIONS:
        raise PaquetAutoError(
            "référence #3782 illisible pour la cible %s (%s → %s, relation "
            "%s) : %s ; tests locaux non lancés, pas de relance immédiate"
            % (target, base_sha[:12], fresh[:12], relation, refusal))
    raise TargetMoved(
        "la cible %s a avancé pendant la composition (%s → %s) : %s ; "
        "tests locaux non lancés, clone mis à jour, recomposition immédiate"
        % (target, base_sha[:12], fresh[:12], refusal),
        base=base_sha, head=fresh)


def validate_remise_ref(repo: Path, ref: str, lot: int) -> None:
    """#3916 : une remise du lot, sous `refs/ameesh/resolutions/<lot>/`."""
    prefix = "%s%d/" % (REMISE_PREFIX, lot)
    if not ref.startswith(prefix) or len(ref) == len(prefix):
        raise InputError("remise du candidat #%d : ref inattendue %r" % (lot, ref))
    if git(repo, "check-ref-format", ref, check=False).returncode != 0:
        raise InputError("remise du candidat #%d : ref invalide %r" % (lot, ref))


def ensure_source(worktree: Path, candidate: Candidate) -> None:
    """Résout la source dans le clone ; la fetch au besoin (remise, sinon
    branche)."""
    sha = rev(worktree, candidate.source)
    if sha is None and candidate.remise_ref:
        # #3916 : une remise n'est sur aucune branche : fetcher la branche ne
        # l'apporte jamais ; on fetch sa ref, validée, sous un nom local.
        validate_remise_ref(worktree, candidate.remise_ref, candidate.lot)
        local = REMISE_LOCAL + candidate.remise_ref[len(REMISE_PREFIX):]
        git(worktree, "fetch", "--no-tags", "origin",
            "+%s:%s" % (candidate.remise_ref, local), check=False,
            timeout=GIT_TIMEOUT)
        sha = rev(worktree, candidate.source)
    if sha is None and candidate.branch:
        # N2 (revue #3807) : la branche vient de la base, jamais d'un argument
        # de commande ; `git fetch` la reçoit après validation, pas avant.
        validate_branch(worktree, candidate.branch,
                        "branche du candidat #%d" % candidate.lot)
        git(worktree, "fetch", "--no-tags", "origin", candidate.branch, check=False)
        sha = rev(worktree, candidate.source)
    if sha is None:
        raise PaquetAutoError(
            "source %s de #%d introuvable dans le clone : la branche%s n'a "
            "pas été fetchée (ou la source a été réécrite)"
            % (candidate.source[:12], candidate.lot,
               " ou la remise %s" % candidate.remise_ref
               if candidate.remise_ref else ""))
    candidate.source = sha


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------


def _compose(worktree: Path, candidate: Candidate, carrier: int,
             compose_script: Path, record_package: bool,
             expect_pushed: str = "") -> subprocess.CompletedProcess:
    cmd = [project_python(worktree), str(compose_script), "--repo", str(worktree),
           "--lot", str(candidate.lot), "--source", candidate.source]
    if record_package:
        cmd += ["--record-package", str(carrier)]
        if expect_pushed:
            # #4501 : la tête poussée dont ce composeur détient le bail ; le
            # `packet record` refuse une autre tête gelée.
            cmd += ["--expect-pushed", expect_pushed]
    return run_command(cmd, cwd=worktree, timeout=DEFAULT_TIMEOUT,
                       env=python_env(worktree))


def _abort_merge(worktree: Path, before: str) -> None:
    proc = git(worktree, "merge", "--abort", check=False)
    if proc.returncode != 0:
        raise PaquetAutoError(
            "conflit : `git merge --abort` a échoué : %s"
            % _decode(proc.stderr).strip())
    head = rev(worktree, "HEAD")
    if head != before:
        raise PaquetAutoError(
            "conflit : la tête a bougé pendant l'annulation (%s → %s)"
            % (before[:12], (head or "?")[:12]))
    if rev(worktree, "MERGE_HEAD") is not None:
        raise PaquetAutoError("conflit : MERGE_HEAD subsiste après l'annulation")
    status = out(worktree, "status", "--porcelain")
    if status:
        raise PaquetAutoError(
            "conflit : l'arbre n'est pas propre après l'annulation :\n%s" % status)


def check_epoch(carrier: int, worktree: Path) -> None:
    """#4113 : garde en lecture seule, dans le Python du projet.

    Le processus parent reste stdlib-only pour le lancement manuel système.
    La garde transactionnelle finale reste requise après ces lectures.
    """
    if not (os.environ.get("AGENT_MAIL_NAME") or os.environ.get("AMEESH_ROLE")):
        return
    code = """
import sys
from ameesh import config, db, pilot_gesture
conn = None
try:
    cfg = config.load()
    conn = db.connect(cfg)
    if conn is None:
        raise RuntimeError("base absente pour vérifier l'époque")
    pilot_gesture.gate(cfg, conn, "packet", "packet compose #%d" % int(sys.argv[1]))
finally:
    if conn is not None:
        conn.close()
"""
    # #4245 : la garde attend la reprise d'un rôle réservé à cet hôte
    # (redémarrage d'exécuteur, 90 s au plus) avant de conclure
    proc = run_command([project_python(worktree), "-c", code, str(carrier)],
                       cwd=worktree, env=python_env(worktree), timeout=EPOCH_CHECK_TIMEOUT)
    if proc.returncode:
        error = EpochLost if REFUSAL_RE.search(_output(proc)) else PaquetAutoError
        raise error("composition interrompue avant la prochaine opération : %s"
                    % _output(proc))


def check_pause(worktree: Path, project: str, target: str) -> None:
    """#5084 : relit la pause de la cible (`packet_pause`) avant de pousser.

    Le tic lit la pause une fois, à son départ ; une tentative qui dure (tests
    par unité) ignorait une pause posée ensuite. `project` vide (lancement à la
    main, sans `--pause-project`) : aucune lecture. Une lecture illisible
    arrête aussi la poussée : on ne pousse pas sur un état inconnu.
    """
    if not project:
        return
    code = """
import sys
from ameesh import config, db, packet_pause
conn = None
try:
    conn = db.connect(config.load())
    if conn is None:
        raise RuntimeError("base absente pour relire la pause")
    data = packet_pause.active(conn, project=sys.argv[1], target=sys.argv[2])
    if data:
        print(packet_pause.describe(data))
        sys.exit(%d)
finally:
    if conn is not None:
        conn.close()
""" % PAUSE_ACTIVE_EXIT
    proc = run_command([project_python(worktree), "-c", code, project, target],
                       cwd=worktree, env=python_env(worktree), timeout=EPOCH_CHECK_TIMEOUT)
    if proc.returncode == PAUSE_ACTIVE_EXIT:
        raise PacketPaused("pause posée pendant la tentative, relue avant de "
                           "pousser (%s %s) : rien n'est poussé"
                           % (target, _decode(proc.stdout).strip()))
    if proc.returncode:
        raise PacketPaused("pause illisible avant de pousser : rien n'est poussé : %s"
                           % _tail(_output(proc), 5))


def read_carrier(worktree: Path, carrier: int, lots=()) -> dict:
    """#8290 : l'état du porteur relu en base, et les lots de `lots` déjà
    membres d'un **autre** paquet ouvert (`{lot: porteur}`).

    Une lecture impossible n'autorise aucun geste : on n'écrit pas sur un
    état inconnu.
    """
    code = """
import json, sys
from ameesh import config, db, packet_link, work_lifecycle
conn = None
try:
    conn = db.connect(config.load())
    if conn is None:
        raise RuntimeError("base absente pour relire le porteur")
    carrier = int(sys.argv[1])
    lots = [int(value) for value in sys.argv[2:]]
    rows = conn.query("SELECT state, close_reason FROM work_items WHERE id = %s",
                      (carrier,))
    if not rows:
        raise RuntimeError("porteur #%d introuvable" % carrier)
    carried = {}
    for member in packet_link.memberships(conn, item_ids=lots) if lots else ():
        package = int(member.get("package_id") or 0)
        if package and package != carrier and str(
                member.get("package_state") or "") not in work_lifecycle.COMPLETED:
            carried.setdefault(str(int(member["work_item_id"])), package)
    state = str(rows[0].get("state") or "")
    print(json.dumps({"state": state,
                      "close_reason": str(rows[0].get("close_reason") or ""),
                      "terminal": state in work_lifecycle.COMPLETED,
                      "carried": carried}))
finally:
    if conn is not None:
        conn.close()
"""
    proc = run_command([project_python(worktree), "-c", code, str(int(carrier)),
                        *[str(int(lot)) for lot in lots]],
                       cwd=worktree, env=python_env(worktree), timeout=EPOCH_CHECK_TIMEOUT)
    text = _decode(proc.stdout).strip().splitlines()
    try:
        data = json.loads(text[-1]) if proc.returncode == 0 and text else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise PaquetAutoError("porteur #%d illisible : rien n'est écrit : %s"
                              % (carrier, _tail(_output(proc), 5)))
    data["carried"] = {int(lot): int(package) for lot, package
                       in (data.get("carried") or {}).items()}
    return data


def check_carrier_open(worktree: Path, carrier: int) -> None:
    """#8290 : un porteur clos (abandonné, remplacé) ou livré (`delivered`,
    `merged`, `promoted` : `work_lifecycle.COMPLETED`) n'est jamais recomposé,
    poussé ni armé.

    h-20261126-01 : la recomposition du pilote partie sur #8286 ouvert a
    continué ses tests après sa clôture, puis a poussé, ouvert la PR #6524,
    gelé et demandé la ci-full, en parallèle du paquet suivant. Relu dans la
    garde de chaque geste (enregistrement, poussée, PR, gel, ci-full).
    """
    data = read_carrier(worktree, carrier)
    if data.get("terminal") or data.get("state") == "closed":
        raise CarrierClosed("porteur #%d clos (%s) : rien n'est enregistré, "
                            "poussé ni armé"
                            % (carrier, data.get("close_reason")
                               or data.get("state") or "clos"))


def carried_elsewhere(worktree: Path, carrier: int,
                      candidates: list[Candidate]) -> tuple[list[Candidate],
                                                            list[Discarded]]:
    """#8290 : écarte les lots déjà membres d'un autre paquet ouvert."""
    if not candidates:
        return candidates, []
    carried = read_carrier(worktree, carrier,
                           [candidate.lot for candidate in candidates])["carried"]
    kept = [candidate for candidate in candidates if candidate.lot not in carried]
    gone = [Discarded(candidate.lot, CARRIED_ELSEWHERE_REASON,
                      "membre du paquet ouvert #%d (§11 bis)" % carried[candidate.lot])
            for candidate in candidates if candidate.lot in carried]
    return kept, gone


def discarded_sources(payload: dict, candidates: list[Candidate],
                      lots) -> dict[int, str]:
    """#5084 : la source de chaque lot écarté, quand la liste calculée la donne."""
    by_lot = {candidate.lot: candidate.source for candidate in candidates}
    for entry in payload.get("candidates") or []:
        lot = int(entry.get("work_item") or 0)
        source = str(entry.get("source") or entry.get("published_head") or "").strip()
        if lot and source:
            by_lot.setdefault(lot, source)
    return {lot: by_lot[lot] for lot in lots if by_lot.get(lot)}


def contained_discard(worktree: Path, source: str, head: str,
                      removed: dict[int, str]) -> tuple[int, str] | None:
    """#5084 : le lot écarté dont `source` contient la source, ou None.

    Composer une telle source porterait au paquet les commits d'un lot que le
    manifeste dit écarté (h-09 : #5038 écarté, #5077 gardé alors que sa tête
    contient celle de #5038). Une source écartée déjà dans la tête composée
    (cible ou unité précédente) n'ajoute rien ; une source absente du clone
    n'est l'ancêtre d'aucune source présente.
    """
    for lot, gone in removed.items():
        if rev(worktree, gone) is None:
            continue
        if git(worktree, "merge-base", "--is-ancestor", gone, head,
               check=False).returncode == 0:
            continue
        if git(worktree, "merge-base", "--is-ancestor", gone, source,
               check=False).returncode == 0:
            return lot, gone
    return None


def _contract_fragments():
    """Le module de pliage, importé du ``src`` de ce composeur (#8395).

    Le processus parent reste stdlib-only pour un lancement manuel système :
    l'import n'a lieu qu'au pliage, et seulement si le projet porte le
    contrat module v1.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh import contract_fragments
    return contract_fragments


def legacy_contract_paragraphs(worktree: Path,
                               units: list[Unit]) -> dict[int, tuple[str, ...]]:
    """#8395 : les révisions écrites à l'ancienne manière, par unité.

    Le diff de l'unité de fusion contre sa première parente porte exactement
    ce que le lot a ajouté au contrat ; on n'y lit que les paragraphes
    « Revision 1.N adds … ». Un lot qui a écrit son numéro reste ainsi
    renuméroté mécaniquement, sans regel.
    """
    module = _contract_fragments()
    found: dict[int, tuple[str, ...]] = {}
    for unit in units:
        proc = git(worktree, "diff", "--no-color", "-U0", "%s^" % unit.commit,
                   unit.commit, "--", module.CONTRACT_REL, check=False)
        if proc.returncode != 0:
            raise PaquetAutoError(
                "diff du contrat illisible pour l'unité #%d : %s"
                % (unit.lot, _tail(_decode(proc.stderr))))
        paragraphs = module.added_revision_paragraphs(_decode(proc.stdout))
        if paragraphs:
            found[unit.lot] = paragraphs
    return found


def fold_contract(worktree: Path, base_sha: str, composition: Composition, *,
                  lots: list[int] | None = None, date: str = "",
                  log=print) -> Composition:
    """#8395 : plie les fragments de révision et commite le résultat.

    Après les unités de fusion et avant les contrôles locaux : les numéros
    sont attribués dans l'ordre du manifeste, l'en-tête, la surface et
    ``CONTRACT_VERSION`` sont alignés, les fragments retirés. Le contenu du
    commit est déterministe (même arbre, même date ⇒ même contenu ; son SHA
    dépend aussi des dates auteur/committer que git pose au commit) et il
    devient la tête du paquet ; le manifeste le cite. Un fragment mal formé
    refuse la composition en nommant le lot. Un arbre sans contrat, ou sans
    fragment ni révision écrite, n'est pas touché.
    """
    module = _contract_fragments()
    contract_path = worktree / module.CONTRACT_REL
    if not contract_path.is_file():
        return composition
    try:
        fragments = module.read_fragments(worktree)
    except module.FragmentError as error:
        raise PaquetAutoError("composition refusée : %s" % error) from error
    legacy = legacy_contract_paragraphs(worktree, composition.units)
    if not fragments and not legacy:
        return composition
    base_show = git(worktree, "show",
                    "%s:%s" % (base_sha, module.CONTRACT_REL), check=False)
    if base_show.returncode != 0:
        raise PaquetAutoError(
            "composition refusée : contrat de la base %s illisible : %s"
            % (base_sha[:12], _tail(_decode(base_show.stderr))))
    try:
        fold = module.plan_fold(
            _decode(base_show.stdout), contract_path.read_text(encoding="utf-8"),
            (worktree / module.SURFACE_REL).read_text(encoding="utf-8"),
            (worktree / module.VERSION_REL).read_text(encoding="utf-8"),
            fragments, legacy,
            [unit.lot for unit in composition.units] if lots is None else lots,
            date or datetime.now().date().isoformat())
    except (module.FragmentError, OSError) as error:
        raise PaquetAutoError("composition refusée : %s" % error) from error
    if not fold.changed:
        return composition
    changed = module.apply_fold(worktree, fold)
    git(worktree, "add", "-A", "--", *changed)
    subjects = ", ".join("%s (#%d)" % (revision.number, revision.lot)
                         for revision in fold.revisions)
    lines = ["contrat module v1 : révisions %s attribuées" % subjects, ""]
    for revision in fold.revisions:
        lines.append("- %s : lot #%d (%s)"
                     % (revision.number, revision.lot,
                        "fragment" if revision.kind == "fragment"
                        else "révision écrite"))
    lines += ["",
              "Pliage mécanique par scripts/paquet-auto.py (#8395) : en-tête, "
              "surface et CONTRACT_VERSION alignés, fragments retirés. Aucun "
              "contenu nouveau : les révisions viennent des fragments relus "
              "avec leurs lots."]
    commit = git(worktree, "commit", "-m", "\n".join(lines), check=False)
    if commit.returncode != 0:
        raise PaquetAutoError(
            "pliage du contrat : git commit a échoué : %s"
            % _tail(_decode(commit.stderr)))
    head = rev(worktree, "HEAD")
    if head is None or head == composition.head:
        raise PaquetAutoError(
            "pliage du contrat : aucun nouveau commit (tête inchangée)")
    composition.head = head
    composition.contract = ContractFold(
        head=head,
        revisions=[(revision.number, revision.lot, revision.kind)
                   for revision in fold.revisions],
        files=changed)
    log("contrat module v1 : révisions %s, commit de composition %s"
        % (subjects, head[:12]))
    return composition


def compose_candidates(worktree: Path, candidates: list[Candidate], carrier: int,
                       *, compose_script: Path, record_package: bool,
                       expect_pushed: str = "",
                       removed: dict[int, str] | None = None,
                       log=print, guard=None,
                       contract_date: str = "") -> Composition:
    """Compose les candidats dans l'ordre ; un conflit est écarté, jamais résolu.

    `removed` (#5084) : lot → source des lots déjà écartés ; un candidat dont
    la source en contient une est écarté à son tour, et un lot écarté ici
    (conflit, contenance) s'y ajoute pour les candidats suivants.

    #8395 : après les unités, les fragments de révision du contrat sont pliés
    dans un commit de composition (`fold_contract`).
    """
    units: list[Unit] = []
    discarded: list[Discarded] = []
    removed = dict(removed or {})
    # #8395 : la base du pliage est la tête du premier candidat avant sa
    # fusion, lue sur le chemin existant : aucun appel `rev` supplémentaire
    # (le test d'époque #4113 compte ces appels, et la base est la même).
    base = ""
    for candidate in candidates:
        if guard is not None:
            guard()
        ensure_source(worktree, candidate)
        before = rev(worktree, "HEAD")
        if before is None:
            raise PaquetAutoError("worktree sans commit")
        if not base:
            base = before
        contained = contained_discard(worktree, candidate.source, before, removed)
        if contained is not None:
            lot, gone = contained
            detail = ("sa source %s contient celle de #%d (%s), écarté"
                      % (candidate.source[:12], lot, gone[:12]))
            discarded.append(Discarded(candidate.lot, CONTAINS_DISCARDED_REASON, detail))
            removed[candidate.lot] = candidate.source
            log("écarté #%d : %s (%s)" % (candidate.lot, CONTAINS_DISCARDED_REASON, detail))
            continue
        if git(worktree, "merge-base", "--is-ancestor", candidate.source, before,
               check=False).returncode == 0:
            discarded.append(Discarded(
                candidate.lot,
                "source déjà portée par une unité précédente",
                "aucune unité propre : le contenu est déjà dans le paquet"))
            log("écarté #%d : source déjà portée par une unité précédente"
                % candidate.lot)
            continue
        proc = _compose(worktree, candidate, carrier, compose_script, record_package,
                        expect_pushed=expect_pushed)
        if proc.returncode == 0:
            commit = rev(worktree, "HEAD")
            if commit is None or commit == before:
                raise PaquetAutoError(
                    "#%d : paquet-compose a rendu 0 sans nouveau commit" % candidate.lot)
            units.append(Unit(candidate.lot, candidate.source, commit))
            log("unité %d/%d : #%d %s → %s"
                % (len(units), len(candidates), candidate.lot,
                   candidate.source[:12], commit[:12]))
            continue
        stderr = _decode(proc.stderr).strip()
        if proc.returncode == 1:
            files = [line.split(":", 1)[1].strip()
                     for line in stderr.splitlines() if line.strip().startswith("conflit :")]
            _abort_merge(worktree, before)
            detail = "fichiers : %s" % ", ".join(files) if files else ""
            discarded.append(Discarded(candidate.lot, "conflit, coupure suivante", detail))
            removed[candidate.lot] = candidate.source
            log("écarté #%d : conflit, coupure suivante%s"
                % (candidate.lot, (" (%s)" % detail) if detail else ""))
            continue
        after = rev(worktree, "HEAD")
        # Un échec de la seule liaison en base ne défait pas la composition
        # (#2443) : le commit existe, `packet record` le reprendra à la fin.
        if after != before and "liaison au paquet" in stderr:
            units.append(Unit(candidate.lot, candidate.source, after))
            log("unité %d/%d : #%d %s → %s (liaison en base différée)"
                % (len(units), len(candidates), candidate.lot,
                   candidate.source[:12], after[:12]))
            continue
        raise PaquetAutoError(
            "#%d : paquet-compose a refusé (rc %d) : %s"
            % (candidate.lot, proc.returncode, _tail(stderr)))
    head = rev(worktree, "HEAD")
    if head is None:
        raise PaquetAutoError("worktree sans commit après composition")
    base = base or head
    composition = Composition(units=units, discarded=discarded, head=head)
    # #8395 : un lot écarté dont la source est déjà portée par une unité (le
    # contenu est dans l'arbre) garde son fragment ; il est plié à sa place
    # dans l'ordre des candidats. Un fragment qui n'appartient à aucun
    # candidat reste refusé par le pliage.
    unit_lots = {unit.lot for unit in units}
    contract_lots = [
        candidate.lot for candidate in candidates
        if candidate.lot in unit_lots
        or git(worktree, "merge-base", "--is-ancestor", candidate.source,
               head, check=False).returncode == 0]
    return fold_contract(worktree, base, composition, lots=contract_lots,
                         date=contract_date, log=log)


def recompose(worktree: Path, base_sha: str, candidates: list[Candidate],
              carrier: int, *, compose_script: Path, record_package: bool,
              expect_pushed: str = "",
              removed: dict[int, str] | None = None,
              log=print, guard=None,
              contract_date: str = "") -> Composition:
    """Repart de la base exacte et recompose, sans les unités fautives."""
    if guard is not None:
        guard()
    git(worktree, "reset", "--hard", base_sha)
    git(worktree, "clean", "-fd")
    return compose_candidates(worktree, candidates, carrier,
                              compose_script=compose_script,
                              record_package=record_package,
                              expect_pushed=expect_pushed,
                              removed=removed,
                              log=log, guard=guard,
                              contract_date=contract_date)


# ---------------------------------------------------------------------------
# Contrôles locaux
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tooling:
    """#6274 : les outils de contrats du projet composé.

    `declared` : le bloc `prevalidation` du projet nomme un lanceur de part
    autre que la convention d'ameesh. Le composeur lit alors le plan par le
    `plan_script` déclaré (contrat d'appel de #6186), garde les identités de
    module telles que l'adaptateur les rend (opaques : `x.spec.ts`) et joue
    les contrats par le lanceur déclaré (`run --plan --part --driver
    --flow`), jamais par `unittest`. Sinon, la convention d'ameesh s'applique
    à l'identique (liste « toujours », modules `tests.*`, unittest natif).
    """
    plan_script: str = DEFAULT_PLAN_SCRIPT
    parts_script: str = ""
    contracts: tuple[str, ...] = (CONTRACT_ALWAYS,)
    project: str = ""
    #: #8437 : les hôtes admis du bloc (`hosts`), candidats au déport des séries
    hosts: tuple[str, ...] = ()
    #: #11710 : hôtes du canon qui portent une interface invité (`guest`/
    #: `lending`), candidats au déport par charge en plus du bloc `hosts`.
    guest_hosts: tuple[str, ...] = ()

    @property
    def declared(self) -> bool:
        return bool(self.parts_script) and self.parts_script != DEFAULT_PARTS_SCRIPT

    def offload_candidates(self) -> tuple[str, ...]:
        """Les hôtes candidats au déport, sans doublon, dans l'ordre déclaré."""
        out: list[str] = []
        for host in (*self.hosts, *self.guest_hosts):
            name = str(host or "").strip()
            if name and name not in out:
                out.append(name)
        return tuple(out)


LEGACY_TOOLING = Tooling()
_TOOLING: Tooling = LEGACY_TOOLING


def resolve_tooling(project: str, *, log=print) -> Tooling:
    """Le bloc `prevalidation` du projet, relu au canon configuré (#6274).

    Sans projet, ou sans bloc lisible, la convention d'ameesh (N-1) : le
    composeur d'un dépôt ameesh se comporte comme avant. Le nom du projet
    vient de l'appelant (`--pause-project`), jamais d'un littéral du moteur.
    """
    project = (project or "").strip()
    if not project:
        return LEGACY_TOOLING
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
        from ameesh import config, prevalidation_calls
        resolved = prevalidation_calls.parameters(config.load(), project)
        params = resolved.params
        guest_hosts = tuple(
            str(host) for host in (getattr(resolved, "guest_hosts", ()) or ())
            if str(host).strip())
    except (Exception, SystemExit) as exc:  # noqa: BLE001 — absence = convention
        log("outils de contrats : convention d'ameesh (bloc de %s illisible : %s)"
            % (project, _one_line(str(exc))[:200]))
        return LEGACY_TOOLING
    contracts = tuple(str(path) for path in (getattr(params, "contracts", ()) or ())
                      if str(path).strip()) or (CONTRACT_ALWAYS,)
    return Tooling(plan_script=str(getattr(params, "plan_script", None)
                                   or DEFAULT_PLAN_SCRIPT),
                   parts_script=str(getattr(params, "parts_script", None) or ""),
                   contracts=contracts, project=project,
                   hosts=tuple(str(host) for host in (getattr(params, "hosts", ()) or ())
                               if str(host).strip()),
                   guest_hosts=guest_hosts)


def _contract_names(worktree: Path, rel: str) -> list[str]:
    path = worktree / rel
    if not path.is_file():
        raise PaquetAutoError("%s absent de l'arbre composé" % rel)
    names = []
    for line in path.read_text(encoding="utf-8").splitlines():
        name = line.split("#", 1)[0].strip()
        if name:
            names.append(name)
    return names


def declared_plan(worktree: Path, tooling: Tooling, *, base: str,
                  timeout: float) -> dict:
    """Le plan du projet par son adaptateur déclaré (#6186, #6274).

    Même appel que la prévalidation (`plan --out --event --ref --base --mode
    lot`, `AMEESH_PROJECT`), script lu dans l'arbre composé ; le bloc
    `contract_plan` est relu par le lecteur de ce script (schéma stable) et
    doit porter la tête composée. Aucune condition sur la présence de
    `src/ameesh` dans le dépôt candidat.
    """
    script = worktree / tooling.plan_script
    if not script.is_file():
        raise PaquetAutoError("%s absent de l'arbre composé" % tooling.plan_script)
    with tempfile.TemporaryDirectory(prefix="contract-plan-") as temporary:
        output = Path(temporary) / "plan.json"
        env = python_env(worktree)
        if tooling.project:
            env["AMEESH_PROJECT"] = tooling.project
        proc = run_command(
            [project_python(worktree), str(script), "plan", "--out", str(output),
             "--event", "workflow_dispatch", "--ref", "", "--base", base,
             "--mode", "lot"], cwd=worktree, timeout=max(0.1, timeout), env=env)
        if proc.returncode:
            raise PaquetAutoError("plan déclaré illisible : " + _tail(_output(proc), 3))
        try:
            plan = json.loads(output.read_text(encoding="utf-8"))
            shared = plan["contract_plan"]
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
            from ameesh import contract_plan
            contract_plan.consume(shared)
            if shared["commit"] != _decode(git(worktree, "rev-parse", "HEAD").stdout).strip():
                raise ValueError("contract plan candidate differs")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PaquetAutoError("plan déclaré illisible : " + str(exc)) from exc
    return plan


def _contract_choice(plan: dict, shared: dict) -> list[str]:
    """Contrats + impactés d'une sélection sûre, sinon les seuls contrats.

    #7091 : une carte périmée vaut une carte absente (celle du 27/10, 386 h,
    mettait 1324 modules dans la passe). #7092 : une carte fraîche ne suffit
    pas ; sur une fondation (`tests/support.py`), un retrait ou une
    sélection incertaine, les impactés sont toute la suite (1011 modules),
    déjà due à la CI complète du paquet (canon §12). Un plan sans `lot_safe`
    (adaptateur déclaré d'un autre projet) est jugé sur `full_suite_required`.
    """
    card = plan.get("map") or {}
    safe = (card.get("used") and not card.get("stale")
            and plan.get("lot_safe", True) and not shared.get("full_suite_required"))
    return shared["modules"] if safe else shared["contracts"]


def declared_contract_modules(worktree: Path, tooling: Tooling, *, base: str = "",
                              timeout: float = GIT_TIMEOUT) -> list[str]:
    """#6274 : contrats déclarés + plan actif, identités préservées.

    Ni préfixe `tests.`, ni modules propres à ameesh : une identité vaut si
    l'inventaire du plan la porte, sinon si c'est un fichier de l'arbre.
    """
    modules: list[str] = []
    for rel in tooling.contracts:
        modules.extend(_contract_names(worktree, rel))
    inventory: set[str] = set()
    if base:
        plan = declared_plan(worktree, tooling, base=base, timeout=timeout)
        shared = plan["contract_plan"]
        inventory = set(shared.get("inventory") or ())
        if shared["active"]:
            modules.extend(_contract_choice(plan, shared))
    out: list[str] = []
    for module in modules:
        if module in out:
            continue
        if module not in inventory and not (worktree / module).is_file():
            raise PaquetAutoError(
                "module de test %s absent de l'arbre composé et de l'inventaire du plan"
                % module)
        out.append(module)
    return out


def contract_modules(worktree: Path, *, base: str = "",
                     timeout: float = GIT_TIMEOUT,
                     tooling: Tooling | None = None) -> list[str]:
    """La liste « toujours », `test_l161f_contract` et `test_cluster`.

    #6274 : un projet au lanceur déclaré passe par
    `declared_contract_modules`."""
    tooling = tooling or _TOOLING
    if tooling.declared:
        return declared_contract_modules(worktree, tooling, base=base, timeout=timeout)
    path = worktree / CONTRACT_ALWAYS
    if not path.is_file():
        raise PaquetAutoError("%s absent de l'arbre composé" % CONTRACT_ALWAYS)
    modules: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        name = line.split("#", 1)[0].strip()
        if not name:
            continue
        modules.append(name if name.startswith("tests.") else "tests." + name)
    modules.extend(CONTRACT_MODULES)
    if base and (worktree / "src/ameesh/contract_plan.py").is_file():
        # The candidate's L161f serializes the very same registry/impact union
        # as CI and prevalidation. Map absence keeps the packet contract-only
        # fallback; neither the neighbor budget nor the map may drop a contract.
        with tempfile.TemporaryDirectory(prefix="contract-plan-") as temporary:
            output = Path(temporary) / "plan.json"
            proc = run_command(
                [project_python(worktree), str(worktree / tooling.plan_script),
                 "plan", "--out", str(output), "--base", base, "--mode", "lot",
                 "--local-map"], cwd=worktree, timeout=max(0.1, timeout),
                env=python_env(worktree))
            if proc.returncode:
                raise PaquetAutoError("plan commun de contrats illisible : " + _tail(_output(proc), 3))
            try:
                plan = json.loads(output.read_text())
                shared = plan["contract_plan"]
                # Use the reader from this script's environment only for the
                # stable serialized schema; candidate generation owns selection.
                sys.path.insert(0, str(worktree / "src"))
                from ameesh import contract_plan
                contract_plan.consume(shared)
                if shared["commit"] != _decode(git(worktree, "rev-parse", "HEAD").stdout).strip():
                    raise ValueError("contract plan candidate differs")
            except (OSError, ValueError, KeyError) as exc:
                raise PaquetAutoError("plan commun de contrats illisible : " + str(exc)) from exc
            if shared["active"]:
                modules.extend("tests." + name for name in _contract_choice(plan, shared))
    return _dedupe_modules(worktree, modules)


def unit_delta_paths(worktree: Path, unit: Unit) -> list[str]:
    """Les chemins du delta propre de l'unité (`commit^1..commit`).

    La fusion est comparée à sa première parente : c'est le delta de l'unité
    dans le paquet, sans résolution locale, par construction.
    """
    proc = git(worktree, "diff", "--name-only", unit.commit + "^1", unit.commit,
               check=False)
    if proc.returncode != 0:
        raise PaquetAutoError(
            "unité #%d : diff illisible : %s"
            % (unit.lot, _decode(proc.stderr).strip()))
    return [line.strip() for line in _decode(proc.stdout).splitlines()
            if line.strip()]


def unit_test_candidates(worktree: Path, unit: Unit,
                         paths: list[str] | None = None) -> list[str]:
    """#7740 : les modules de test du delta, **sans** filtre d'existence.

    Une unité suivante peut supprimer le test ; la tête finale ne le porte
    alors plus, mais le préfixe de l'unité, si. Le filtre se fait sur ce
    préfixe (`_dedupe_modules`), pas ici.
    """
    return [path[:-3].replace("/", ".")
            for path in (paths if paths is not None
                         else unit_delta_paths(worktree, unit))
            if re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", path)]


def unit_test_modules(worktree: Path, unit: Unit, *, tree: Path | None = None
                      ) -> list[str]:
    """Les modules `tests/test_*.py` apportés par la fusion de l'unité.

    Un module supprimé par l'unité, ou absent de `tree` (son préfixe composé,
    #7740), n'est pas exécuté.
    """
    base = tree or worktree
    modules = [module for module in unit_test_candidates(worktree, unit)
               if (base / (module.replace(".", "/") + ".py")).is_file()]
    return _dedupe_modules(base, modules)


def footprint_witnesses(worktree: Path, unit: Unit, *,
                        tree: Path | None = None,
                        paths: list[str] | None = None) -> list[dict]:
    """#7740 : les témoins globaux que l'empreinte de l'unité touche.

    Une migration change les rôles (test_cluster, SuperviseurRoleTest) et le
    schéma (test_migrations*) ; une modification de stockage touche le
    contrat des écrivains ; `alert_briefs.py` porte les alertes de pause
    (test_5424, veille 17:58). `FOOTPRINT_WITNESSES` associe ces préfixes à
    leurs témoins. Ces modules sont joués dans la série de l'unité, sur son
    préfixe composé, même quand la carte d'impact ne les sélectionne pas.
    `tree` est ce préfixe : un témoin absent de l'arbre n'est pas joué.
    """
    paths = unit_delta_paths(worktree, unit) if paths is None else paths
    base = tree or worktree
    rows: list[dict] = []
    seen: set[str] = set()
    for prefixes, witnesses in FOOTPRINT_WITNESSES:
        files = [path for path in paths if path.startswith(prefixes)]
        if not files:
            continue
        for module in witnesses:
            if module in seen:
                continue
            if (base / (module.replace(".", "/") + ".py")).is_file():
                seen.add(module)
                rows.append({"module": module, "reason": "empreinte",
                             "files": files[:3]})
    return rows


#: #11831 : raisons de module ajouté dont le rouge appartient au lot lui-même
#: (jamais un voisin de la carte, aucun rejeu de préfixes pour le situer)
OWNED_REASONS = ("empreinte", "appelant")


def unit_callers(worktree: Path, unit: Unit, exclude=()) -> tuple[list[dict], int]:
    """#11831 : les tests existants qui appellent une fonction que l'unité change.

    `ameesh.callers.select` sur le delta de l'unité (`commit^1..commit`) :
    les appelants directs dans `callers.PACKET_BUDGET_S`, du moins cher par
    appel au plus cher, passent **en tête** de la série de l'unité, avant ses
    tests propres (`exclude`). Rend `(lignes, nombre laissé au gel)` : ceux
    au-delà du budget ne sont pas joués au paquet, le gel les joue
    (`callers.at_freeze`). Une lecture impossible n'ajoute rien."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        from ameesh import callers
        chosen = callers.select(str(worktree), unit.commit + "^1", unit.commit,
                                budget=callers.PACKET_BUDGET_S,
                                exclude=exclude)
    except Exception:  # noqa: BLE001 - sans lecture, la série reste la même
        return [], 0
    files = ["%s.%s" % (module, name) for module, names in chosen.symbols.items()
             for name in names]
    return ([{"module": "tests." + name, "reason": "appelant", "files": files}
             for name in chosen.callers], len(chosen.over))


def neighbor_modules(worktree: Path, composition: Composition, base_sha: str,
                     *, budget: int = IMPACT_BUDGET_S) -> tuple[dict, str]:
    """#4025 : les modules voisins de chaque unité, et la note de la carte.

    `paquet-attribution.py --select` de l'arbre composé rend, par unité, les
    modules qui importent un module de test qu'elle modifie (`support`) et
    ceux que la carte d'impact relie aux blocs `src/` qu'elle change
    (`carte`, dans `budget` secondes). Un outil absent ou illisible n'ajoute
    rien et le dit : les tests propres et les contrats restent joués, la
    ci-full tranche. #7195 : une carte qui ne couvre pas un fichier ou un bloc
    changé est dite « incomplète » dans la note, sans bloquer.
    """
    script = worktree / ATTRIBUTION_SCRIPT
    if not composition.units:
        return {}, ""
    if not script.is_file():
        return {}, "modules voisins non sélectionnés : %s absent" % ATTRIBUTION_SCRIPT
    driver = test_driver(worktree)
    payload = {
        "schema": "ameesh-paquet-selection-request/1",
        "base": base_sha, "budget": budget, "driver": driver,
        "units": [{"lot": unit.lot, "unit_sha": unit.commit}
                  for unit in composition.units],
    }
    try:
        proc = run_command(
            [project_python(worktree), str(script), "--select",
             "--repo", str(worktree)],
            cwd=worktree, input_text=json.dumps(payload),
            timeout=GIT_TIMEOUT, env=python_env(worktree))
        report = json.loads(_decode(proc.stdout).strip() or "{}")
    except (PaquetAutoError, ValueError) as exc:
        return {}, "modules voisins non sélectionnés : %s" % _one_line(str(exc))[:200]
    if proc.returncode != 0 or not isinstance(report, dict) \
            or report.get("status") != "ok":
        why = (report.get("why") if isinstance(report, dict) else "") \
            or _tail(_output(proc), 3) or "sortie illisible"
        return {}, "modules voisins non sélectionnés : %s" % _one_line(why)[:200]
    out: dict[int, list[dict]] = {}
    dropped = 0
    spent = 0.0
    unknown_paths: set[str] = set()
    unmapped_blocks: set[str] = set()
    for entry in report.get("units") or []:
        lot = int(entry.get("lot") or 0)
        rows = []
        for row in entry.get("added") or []:
            module = str(row.get("module") or "")
            if not re.fullmatch(r"tests\.test_[A-Za-z0-9_]+", module) \
                    or not (worktree / (module.replace(".", "/") + ".py")).is_file():
                continue
            rows.append({"module": module, "reason": str(row.get("reason") or ""),
                         "files": [str(path) for path in row.get("files") or []]})
        out.setdefault(lot, []).extend(rows)
        dropped += int(entry.get("dropped") or 0)
        spent += float(entry.get("seconds") or 0)
        # #7195 : une carte antérieure ne couvre pas les fichiers/blocs neufs ;
        # le dire, sinon la série paraît complète alors qu'elle ne l'est pas.
        coverage = entry.get("coverage") or {}
        unknown_paths.update(str(path) for path in
                             coverage.get("unknown_paths") or [] if path)
        unmapped_blocks.update(str(block) for block in
                               coverage.get("unmapped_blocks") or [] if block)
    card = report.get("card") or {}
    if card.get("commit"):
        note = "carte d'impact `%s` (%s, %s)" % (
            str(card["commit"])[:12], card.get("status") or "lue",
            {"à jour": "à la base", "antérieure": "antérieure à la base",
             }.get(card.get("base"), "%s par rapport à la base"
                   % (card.get("base") or "inconnue")))
    else:
        note = "carte d'impact absente (%s) : seuls les modules `support` " \
            "sont ajoutés" % (card.get("why") or card.get("status") or "?")
    priced = report.get("durations") or {}
    if priced.get("table"):
        note += " ; durées `%s` (pilote %s)" % (priced["table"], driver)
    elif priced:
        note += " ; durées %s (pilote %s)" % (
            "de la carte" if priced.get("card") else "forfaitaires", driver)
    note += " ; budget de carte %d s par unité, %.0f s pris" % (budget, spent)
    if dropped:
        note += ", %d module(s) au-delà du budget non joué(s)" % dropped
    if unknown_paths or unmapped_blocks:
        note += (" ; carte incomplète : %d fichier(s) hors carte, %d bloc(s) "
                 "non mesuré(s) (#7195)"
                 % (len(unknown_paths), len(unmapped_blocks)))
    return out, note


def base_failures(worktree: Path, base_sha: str, modules: list[str], *,
                  timeout: int, wall: int | None = None) -> set[str] | None:
    """#4025 : les tests de `modules` rouges sur la base, ou None (non concluant).

    Un module voisin rouge ne désigne l'unité que s'il est vert sur la base :
    un rouge aussi présent sur la base vient de l'environnement de l'hôte ou
    lui préexiste. Les modules sont rejoués dans un worktree détaché de la base.
    #4463 : `wall` borne le rejeu en temps mural (`run_tests(wall=…)`).
    """
    walled = {"wall": wall} if wall is not None else {}
    found = base_failure_kinds(worktree, base_sha, modules, timeout=timeout,
                               **walled)
    return None if found is None else set(found)


def base_failure_kinds(worktree: Path, base_sha: str, modules: list[str], *,
                       timeout: int,
                       wall: int | None = None) -> dict[str, str] | None:
    """#8262 : `{test: classe d'échec}` des `modules` rouges sur la base.

    Même rejeu que `base_failures` (worktree détaché de la base exacte, même
    pilote `test_driver` et même environnement que les séries du paquet) ;
    None si le rejeu n'est pas concluant (base absente, coupé, rc inattendu).
    """
    if not base_sha or not modules:
        return None
    parent = temporary_parent()
    path = Path(tempfile.mkdtemp(prefix="paquet-auto-base-", dir=str(parent)))
    path.rmdir()
    proc = git(worktree, "worktree", "add", "--detach", str(path), base_sha,
               check=False)
    if proc.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        return None
    try:
        present = [module for module in modules
                   if (path / (module.replace(".", "/") + ".py")).is_file()]
        if not present:
            return {}
        walled = {"wall": wall} if wall is not None else {}
        run = run_tests(path, "base", present, timeout=timeout, **walled)
        if run.inconclusive:
            return None
        return failure_kinds(run.output, _unusable(run))
    finally:
        remove_worktree(worktree, path)


def _dedupe_modules(worktree: Path, modules) -> list[str]:
    out: list[str] = []
    for module in modules:
        if module in out:
            continue
        path = worktree / (module.replace(".", "/") + ".py")
        if not path.is_file():
            raise PaquetAutoError(
                "module de test %s absent de l'arbre composé (%s)" % (module, path))
        out.append(module)
    return out


def _state_dir() -> str:
    """Le script n'a que la bibliothèque standard (voir `project_python`) :
    sans le paquet `ameesh` importable, le défaut de `ameesh.config`."""
    try:
        from ameesh.config import load
        return load().state_dir
    except (ImportError, SystemExit):
        return os.path.expanduser("~/.local/state/ameesh")


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def save_test_log(run: TestRun) -> TestRun:
    """Preuve locale privée, hors arbre jetable ; 48 h et 500 séries au plus.

    #4887 : 100 séries ne gardaient pas les journaux d'une composition d'une
    heure (h-10 : 5 sur 10 avaient disparu au moment de la mesure) ; 500
    laissent le temps de lire un rouge sans grossir (quelques dizaines de Ko
    par série). Au mieux : un journal impossible à écrire ne change rien à la
    série.
    """
    try:
        return _save_test_log(run)
    except Exception as exc:  # noqa: BLE001 — la preuve ne retient pas la série
        print("journal de série non conservé : %s" % exc, file=sys.stderr)
        return run


def _save_test_log(run: TestRun) -> TestRun:
    root = Path(_state_dir()) / "roles" / "mesh-design" / "test-logs"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    files = sorted(root.glob("series-*.log"), key=_mtime, reverse=True)
    cutoff = time.time() - 48 * 3600
    for index, path in enumerate(files):
        if index >= 499 or _mtime(path) < cutoff:
            path.unlink(missing_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="series-",
                                     suffix=".log", dir=root, delete=False) as log:
        header = ("%s\nmodules: %s\nreturncode: %s\nseconds: %.3f\n"
                  % (run.label, ", ".join(run.modules), run.returncode,
                     run.seconds))
        if run.prepare_seconds:
            header += "preparation_seconds: %.3f\n" % run.prepare_seconds
        log.write("%s\n%s" % (header, run.output))
        if run.log_detail:
            # #11462 : le détail reste au journal, hors de `run.output` que
            # les classements (`failure_kinds`, `unittest_failures`) relisent
            log.write("\n\n%s\n" % run.log_detail)
        run.log_path = log.name
    return run


def test_driver(worktree: Path) -> str:
    """#4271 : le pilote Postgres des tests joués par ce script.

    Celui que l'environnement impose (`AMEESH_DRIVER`, comme
    `ameesh.config`), sinon psycopg si l'interpréteur des tests le porte,
    sinon psql : la durée d'un module en dépend d'un facteur ~6."""
    for name in ("AMEESH_DRIVER", "AGENT_MESH_DRIVER"):
        wanted = (os.environ.get(name) or "").strip()
        if wanted in ("psycopg", "psql"):
            return wanted
        if wanted:
            break
    return "psycopg" if _supports_psycopg(project_python(worktree)) else "psql"


_SERIES = iter(range(1, 1 << 30))


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_walled_output(handle, limit: int) -> bytes:
    """#11540 : lit au plus `limit` octets d'une sortie temporaire."""
    handle.seek(0)
    data = handle.read(limit)
    if handle.read(1):
        data += b"\n[... sortie tronquee a la borne de lecture ...]"
    return data


class PassDeadline:
    """#11555 : échéance absolue partagée d'une passe, reportée hors préparation.

    Les préparations des séries déportées peuvent se chevaucher (#4271) : la
    borne est mise en pause tant qu'au moins une préparation est en cours
    (union des intervalles), jamais rallongée de la somme des préparations
    concurrentes. `current()` rend l'échéance absolue courante (horloge
    monotone), `excluded()` le temps de préparation reporté.
    """

    def __init__(self, deadline: float | None):
        self._base = deadline
        self._lock = threading.Lock()
        self._preparing = 0
        self._paused_at: float | None = None
        self._excluded = 0.0

    def current(self) -> float | None:
        if self._base is None:
            return None
        with self._lock:
            extra = self._excluded
            if self._paused_at is not None:
                extra += max(0.0, time.monotonic() - self._paused_at)
            return self._base + extra

    def excluded(self) -> float:
        if self._base is None:
            return 0.0
        with self._lock:
            extra = self._excluded
            if self._paused_at is not None:
                extra += max(0.0, time.monotonic() - self._paused_at)
            return extra

    def prepare_started(self) -> None:
        if self._base is None:
            return
        with self._lock:
            self._preparing += 1
            if self._preparing == 1:
                self._paused_at = time.monotonic()

    def prepare_ended(self) -> None:
        if self._base is None:
            return
        with self._lock:
            if self._preparing <= 0:
                return
            self._preparing -= 1
            if self._preparing == 0 and self._paused_at is not None:
                self._excluded += max(0.0, time.monotonic() - self._paused_at)
                self._paused_at = None


#: #11555 : horloge partagée de la passe en cours dans le fil appelant
#: (`check_local_tests`), lue par `_offload_call` pour relier la préparation
#: du guest à la borne de la passe sans changer la signature de `run_tests`.
_PREPARE_CLOCK: contextvars.ContextVar[PassDeadline | None] = (
    contextvars.ContextVar("ameesh-paquet-prepare-clock", default=None))


@contextlib.contextmanager
def _prepare_clock(clock: PassDeadline | None):
    if clock is None:
        yield
        return
    token = _PREPARE_CLOCK.set(clock)
    try:
        yield
    finally:
        _PREPARE_CLOCK.reset(token)


def run_walled(cmd: list[str], *, cwd: Path, env: dict,
               wall: int,
               ready_file: Path | str | None = None,
               deadline: float | None = None,
               prepare_file: Path | str | None = None,
               prepare_timeout: float | None = None,
               prepare_clock: PassDeadline | None = None
               ) -> subprocess.CompletedProcess | None:
    """#4463 : `cmd` borné en temps mural (attente d'un créneau comprise).

    La commande a sa propre session, dont elle mène le groupe. À l'échéance,
    SIGTERM à ce groupe : une série directe et ce qu'elle a lancé le
    reçoivent ; `ameesh heavy` le relaie au groupe de sa série, l'escalade en
    SIGKILL et arrête ses autres descendants avant de rendre le créneau. Ce
    qui reste du groupe reçoit SIGKILL au plus `WALL_GRACE_S` après, même si
    le meneur est déjà sorti ; None si la borne a été atteinte. La lecture des
    sorties reste bornée (`WALLED_OUTPUT_MAX_BYTES` par flux dans la branche
    `ready_file`).

    #11540 : avec `ready_file`, le temps mural `wall` ne court qu'à partir du
    moment où ce fichier apparaît (`ameesh heavy --ready-file` l'écrit dès
    qu'il tient un créneau) : l'attente du créneau lourd ne consomme pas la
    borne de la série. Cette attente reste bornée par l'échéance absolue
    `deadline` (horloge monotone) ; sans elle, par `wall` à partir du
    lancement. Si le fichier n'est pas là avant l'échéance, le groupe est
    arrêté et None est rendu (série non lancée). La sortie passe par des
    fichiers temporaires pour que l'attente ne bloque jamais un tube. Si la
    commande sort avant le fichier, elle rend simplement son résultat.

    #11555 : avec `prepare_file` (écrit quand le guest annonce `prepare`),
    l'attente de la préparation (checkout, cache de dépendances, hook before)
    reçoit sa propre borne `prepare_timeout` à partir de l'apparition du
    fichier, hors échéance de la série ; `ready_file` arme ensuite `wall`.
    Avec `prepare_clock`, la préparation est signalée à l'horloge partagée de
    la passe (début/fin) pour reporter l'échéance des séries suivantes ; les
    préparations concurrentes y pèsent une seule fois (union)."""
    if ready_file is not None:
        ready = Path(ready_file)
        prepare = Path(prepare_file) if prepare_file is not None else None
        wait_deadline = (time.monotonic() + wall if deadline is None
                         else deadline)
        prepare_seen = False
        prepare_active = False

        def finish_prepare() -> None:
            nonlocal prepare_active
            if prepare_active:
                prepare_active = False
                if prepare_clock is not None:
                    prepare_clock.prepare_ended()

        def stop_group(proc: subprocess.Popen) -> None:
            stop_by = time.monotonic() + WALL_GRACE_S
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=WALL_GRACE_S)
                while time.monotonic() < stop_by and _group_alive(proc.pid):
                    time.sleep(0.1)
            except subprocess.TimeoutExpired:
                pass
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=max(1.0, stop_by - time.monotonic()))

        with tempfile.TemporaryFile() as out_fh, tempfile.TemporaryFile() as err_fh:
            proc = subprocess.Popen(cmd, cwd=str(cwd), env=env,
                                    stdin=subprocess.DEVNULL,
                                    stdout=out_fh, stderr=err_fh,
                                    start_new_session=True)
            try:
                started = False
                while True:
                    if ready.exists():
                        started = True
                        finish_prepare()
                        break
                    if proc.poll() is not None:
                        finish_prepare()
                        break
                    if (prepare is not None and not prepare_seen
                            and prepare.exists()):
                        prepare_seen = True
                        if prepare_clock is not None:
                            prepare_clock.prepare_started()
                            prepare_active = True
                        if prepare_timeout is not None:
                            wait_deadline = (time.monotonic()
                                             + max(1.0, float(prepare_timeout)))
                    if (deadline is not None and prepare_clock is not None
                            and not prepare_active):
                        # une autre préparation peut avoir reporté la borne
                        # partagée depuis le calcul initial de `deadline`
                        shared = prepare_clock.current()
                        if shared is not None:
                            wait_deadline = shared
                    remaining = wait_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.05, remaining))
                if not started and proc.poll() is None:
                    stop_group(proc)
                    finish_prepare()
                    return None
                finish_prepare()
                try:
                    proc.wait(timeout=wall)
                    return subprocess.CompletedProcess(
                        cmd, proc.returncode,
                        _read_walled_output(out_fh, WALLED_OUTPUT_MAX_BYTES),
                        _read_walled_output(err_fh, WALLED_OUTPUT_MAX_BYTES))
                except subprocess.TimeoutExpired:
                    pass
                stop_group(proc)
                return None
            finally:
                finish_prepare()
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(proc.pid, signal.SIGKILL)
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        out, err = proc.communicate(timeout=wall)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        pass
    stop_by = time.monotonic() + WALL_GRACE_S      # une seule grâce en tout
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.communicate(timeout=WALL_GRACE_S)
        # meneur sorti : le reste de son groupe a le reste de la grâce
        while time.monotonic() < stop_by and _group_alive(proc.pid):
            time.sleep(0.1)
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    # un descendant hors de la session peut tenir les tubes : on les lâche
    for pipe in (proc.stdout, proc.stderr):
        with contextlib.suppress(OSError):
            pipe.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=max(1.0, stop_by - time.monotonic()))
    return None


_ENGINE_PROBES: dict[tuple, bool] = {}


def container_engine_state(executable: str, env: dict) -> str:
    """#6567 : l'état du moteur `executable` dans l'environnement `env`.

    Sonde `<executable> info`, qui ne lance aucune commande dans un
    conteneur. `absent` : 127 (shim du ménage sans moteur réel) ou exécutable
    introuvable ; `unreachable` : démon injoignable, dit par le client ;
    `ok` : réponse ; `unknown` sinon (délai, autre erreur) — rien n'est prouvé
    et le rouge reste un rouge. C'est **l'exécutable de la commande en échec**
    qui est sondé : un nom nu par le `PATH` de la série, un chemin absolu tel
    quel ; un chemin relatif (cwd du test inconnu) reste `unknown`. Une
    réponse par exécutable, `PATH` et moteurs réels déclarés, pour tout le
    lancement.
    """
    if "/" in executable and not executable.startswith("/"):
        return "unknown"
    key = (executable, env.get("PATH", ""), env.get("AMEESH_REAL_DOCKER", ""),
           env.get("AMEESH_REAL_PODMAN", ""))
    if key not in _ENGINE_PROBES:
        try:
            proc = subprocess.run([executable, "info"], env=env, capture_output=True,
                                  stdin=subprocess.DEVNULL, timeout=20)
        except FileNotFoundError:
            state = ENGINE_ABSENT
        except (OSError, subprocess.SubprocessError):
            state = "unknown"
        else:
            said = _decode(proc.stdout) + "\n" + _decode(proc.stderr)
            if proc.returncode == 0:
                state = "ok"
            elif proc.returncode == 127:
                state = ENGINE_ABSENT
            elif DAEMON_UNREACHABLE_RE.search(said):
                state = ENGINE_UNREACHABLE
            else:
                state = "unknown"
        _ENGINE_PROBES[key] = state
    return _ENGINE_PROBES[key]


def probe_engines(result: TestRun, env: dict) -> TestRun:
    """#6567 : sonde les exécutables cités par un échec de la série, eux seuls."""
    if result.returncode == 1 and result.output:
        executables = {found.group("exe")
                       for found in CONTAINER_FAILED_RE.finditer(result.output)}
        states = {executable: container_engine_state(executable, env)
                  for executable in sorted(executables)}
        result.unusable_engines = frozenset(
            (executable, state) for executable, state in states.items()
            if state in (ENGINE_ABSENT, ENGINE_UNREACHABLE))
    return result


def run_tests(worktree: Path, label: str, modules: list[str], *,
              timeout: int, heavy: bool = False,
              wall: int | None = None, failfast: bool = False,
              offload: bool = True,
              deadline: float | None = None) -> TestRun:
    """Une série unittest bornée par `timeout` (au-delà : non concluant).

    #4271 : avec `heavy`, la série prend un créneau de l'hôte
    (`ameesh heavy --max-duration`) et son propre schéma par défaut : la borne
    est tenue par `heavy`, qui arrête tout le groupe de la série ; l'attente
    d'un créneau a la même borne en plus.

    #4463 : avec `wall` (le temps restant de l'échéance totale), l'exécution
    de la série est bornée par `wall` secondes (`run_walled`) ; au-delà, la
    série est non concluante. #7195 : `timeout` reste le plafond d'exécution
    (`ameesh heavy --max-duration`), l'attente du créneau ne le consomme donc
    pas. #11540 : l'attente du créneau ne consomme pas non plus `wall` :
    `--ready-file` tient `ameesh heavy` d'écrire dès qu'il a son créneau ;
    `deadline` (échéance absolue monotone) borne cette attente, et sans
    créneau avant l'échéance la série est arrêtée et dite non lancée
    (`not_started`).

    #8437 : une série `heavy` (sauf `offload=False`) est jouée par le guest de
    # l'hôte admis le moins chargé (`offload_host`) ; ici sinon."""
    if not modules:
        return TestRun(label=label, modules=[], returncode=0, output="",
                       seconds=0.0)
    start = time.monotonic()
    tried_hosts: set[str] = set()

    def time_left() -> int | None:
        """Temps restant avant l'échéance globale, ou avant la borne murale."""
        now = time.monotonic()
        clock = _PREPARE_CLOCK.get()
        live_deadline = (clock.current() if clock is not None else deadline)
        if live_deadline is not None:
            return max(0, int(live_deadline - now))
        if wall is not None:
            return max(0, int(wall - (now - start)))
        return None

    def try_offload(attempt_wall: int | None = None) -> TestRun | None:
        """#8437/#11710 : les hôtes candidats, l'un après l'autre.

        Un hôte qui refuse le job avant de le jouer est écarté et la série
        part aussitôt sur le suivant, sous la même échéance ; le repli local
        n'arrive qu'une fois les candidats épuisés.
        """
        current_wall = wall if attempt_wall is None else attempt_wall
        last_unstarted: TestRun | None = None
        while heavy and offload and not guest_excluded(modules):
            host = offload_host()
            if not host or host in tried_hosts:
                return last_unstarted
            tried_hosts.add(host)
            result = run_tests_offloaded(worktree, label, modules, host=host,
                                         timeout=timeout, wall=current_wall,
                                         failfast=failfast, deadline=deadline)
            if result is not None:
                if not result.not_started:
                    return result
                # #11710 : série non lancée faute de créneau sur cet hôte
                # (pas un rouge) : il est écarté et la série repart aussitôt
                # sur le candidat suivant tant que l'échéance le permet.
                last_unstarted = result
                offload_down(host, result.not_started)
                left = time_left()
                if left is not None:
                    if left <= 0:
                        return last_unstarted
                    current_wall = left
                continue
            left = time_left()
            if left is not None:
                if left <= 0:
                    return last_unstarted or save_test_log(TestRun(
                        label=label, modules=list(modules), returncode=None,
                        output="déport refusé, borne totale atteinte avant le "
                               "repli local : série non jouée (#8437)",
                        seconds=time.monotonic() - start, timed_out=True,
                        not_started="déport refusé, délai global atteint"))
                current_wall = left
        return last_unstarted

    if heavy and offload:
        # #8437 : l'hôte admis le moins chargé joue la série ; repli local si
        # aucun n'est prêt ou s'ils refusent le job avant de le jouer
        offloaded = try_offload()
        if offloaded is not None:
            return offloaded
    cmd = [project_python(worktree), "-m", "unittest", "-q",
           *(["-f"] if failfast else []), *modules]
    env = python_env(worktree)
    wait = 0
    wrapper = shutil.which("ameesh") if heavy else None
    if wrapper:
        cmd = [wrapper, "heavy", "--max-duration", "%ds" % timeout, "--", *cmd]
        env["AMEESH_SCHEMA"] = "t_paq_%d_%d" % (os.getpid(), next(_SERIES))
        wait = timeout + 60
    # La série a sa propre racine, nettoyée même si elle dépasse sa borne.
    # run_walled arrête le groupe avant de rendre la main au nettoyage.
    with tempfile.TemporaryDirectory(prefix="serie-", dir=str(temporary_parent())) as scratch:
        for variable in ("TMPDIR", "TMP", "TEMP", "AMEESH_TMPDIR"):
            env[variable] = scratch
        ready = None
        if wrapper and wall is not None:
            ready = Path(scratch) / "creneau-pret"
            if "--" in cmd:
                cut = cmd.index("--")
                cmd = cmd[:cut] + ["--ready-file", str(ready)] + cmd[cut:]
            else:
                cmd = [*cmd[:1], "--ready-file", str(ready), *cmd[1:]]
        limit = wall if wall is not None else timeout + wait
        try:
            wait_opts = {"deadline": deadline} if deadline is not None else {}
            if ready is None:
                proc = run_walled(cmd, cwd=worktree, env=env, wall=limit,
                                  **wait_opts)
            else:
                proc = run_walled(cmd, cwd=worktree, env=env, wall=limit,
                                  ready_file=ready, **wait_opts)
        except FileNotFoundError:
            return save_test_log(TestRun(
                label=label, modules=list(modules), returncode=None,
                output="commande introuvable : %s" % cmd[0],
                seconds=time.monotonic() - start, timed_out=True))
        if proc is None:
            if wall is not None and ready is not None and not ready.exists():
                run = save_test_log(TestRun(
                    label=label, modules=list(modules), returncode=None,
                    output="borne totale des tests par unité atteinte après "
                           "%d s : créneau non obtenu avant l'échéance, série "
                           "non lancée (#4463, #11540)" % wall,
                    seconds=time.monotonic() - start, timed_out=True,
                    not_started="créneau non obtenu avant l'échéance globale"))
                # #11710 : une série non lancée faute de créneau sur cet hôte
                # repart aussitôt sur un autre hôte si l'échéance le permet,
                # au lieu de rester non concluante en attendant.
                left = time_left()
                if run.not_started and heavy and offload \
                        and not guest_excluded(modules) \
                        and left is not None and left >= 1:
                    retried = try_offload(left)
                    if retried is not None:
                        return retried
                return run
            if wall is not None:
                output = ("borne totale des tests par unité atteinte après %d s "
                          "(%s) : série arrêtée (#4463)"
                          % (wall, "attente du créneau exclue" if ready
                             else "attente du créneau comprise"))
            else:
                output = "commande %s : délai de %s s dépassé" % (cmd[0], limit)
            return save_test_log(TestRun(
                label=label, modules=list(modules), returncode=None,
                output=output, seconds=time.monotonic() - start, timed_out=True,
                deadline_cut=wall))
        return save_test_log(probe_engines(TestRun(
            label=label, modules=list(modules), returncode=proc.returncode,
            output=_output(proc), seconds=time.monotonic() - start,
            timed_out=bool(wrapper) and proc.returncode == HEAVY_CAPPED_EXIT), env))


# ---------------------------------------------------------------------------
# #8437 : séries heavy déportées sur l'hôte admis le moins chargé
# ---------------------------------------------------------------------------

#: `0`, `off`, `none` : aucun déport, tout se joue en local comme avant #8437
OFFLOAD_ENV = "AMEESH_PAQUET_OFFLOAD"
#: un relevé `host_resources` plus vieux : l'hôte est réputé arrêté (veille
#: #8418/#8422) ; on se replie sans le réveiller
OFFLOAD_FRESH_S = 300.0
#: charge par cœur (load1 / cpu) à partir de laquelle un hôte n'est plus candidat
OFFLOAD_MAX_LOAD = 1.0
#: durée de validité d'un choix d'hôte (une composition le relit au plus ainsi)
OFFLOAD_CHOICE_TTL_S = 120.0
#: marge laissée au client offload sous la borne murale : il annule son job et
#: rend son résultat avant que `run_walled` n'arrête son groupe
OFFLOAD_WALL_GRACE_S = 15
#: #11555 : borne d'attente propre à la préparation du guest (checkout, cache
#: de dépendances du profil, hook before), hors borne murale de la série. Le
#: guest garde son plafond (`max_prepare_seconds`, 1800 s par défaut) et le
#: temps de préparation est consigné à part (`TestRun.prepare_seconds`) ;
#: `run_walled` l'arme avec `OFFLOAD_WALL_GRACE_S` en plus pour laisser le
#: client annuler proprement et rendre son résultat.
OFFLOAD_PREPARE_WAIT_S = 1800
#: pilote du lanceur de parts sur le guest (son venv porte psycopg)
OFFLOAD_DRIVER = "psycopg"
#: plan des contrats ajouté à l'instantané envoyé (jamais à l'arbre composé)
OFFLOAD_PLAN_REL = ".ameesh-paquet-contrats.json"
#: #10786 : processus de la part déportée (`PARALLEL_MAX` de
#: `scripts/test-parts.py`, plancher `--parallel` du composeur) ; la capacité
#: d'une passe déportée est sa borne fois ces voies
OFFLOAD_GUEST_LANES = 4
#: #10657 : la part déportée s'arrête d'elle-même (`run --echeance`) cette
#: marge avant la fin du job : sa fin `interrompu` et ses `restants` (#8291)
#: laissent le temps de la grâce d'arrêt (20 s), du `cat` du flux et du
#: retour avant l'annulation du client (`OFFLOAD_WALL_GRACE_S` avant sa
#: borne), au lieu d'un job coupé dont le flux ne revenait jamais (40
#: contrats sur 43 « délai dépassé », 0 test rendu, à chaque paquet du
#: 15-16/12). La fin est la plus proche de deux instants : l'instant absolu
#: du client (file et transfert déjà déduits, B/P1 mty-amh-impl-11) et le
#: départ du script sur le guest plus la borne du job (horloge du guest)
OFFLOAD_FLOW_MARGIN_S = 60
#: #11527 : une série d'unité déportée s'arrête sur le guest (`--timeout`)
#: cette marge avant l'annulation du client (`OFFLOAD_WALL_GRACE_S` avant la
#: borne murale) : le guest tue la série, rend son résultat authentifié et le
#: bail est rendu, au lieu d'un client qui annule sans résultat (« lease kept
#: until it expires », h-20261230-08 : `--timeout` 1200 s pour 321 s d'attente)
OFFLOAD_SERIES_MARGIN_S = 20
#: sorts du client offload (`prevalidation.classify`) qui disent que le job n'a
#: pas été joué jusqu'au bout par le guest : la série est rejouée en local
OFFLOAD_FALLBACK = ("no-vm", "gate-preempted")

_OFFLOAD_LOCK = threading.Lock()
_OFFLOAD: dict = {"at": None, "host": "", "down": set(), "why": ""}


def choose_offload_host(readings: dict, *, fresh_s: float = OFFLOAD_FRESH_S,
                        max_load: float = OFFLOAD_MAX_LOAD) -> tuple[str, str]:
    """#8437 : l'hôte admis le moins chargé, ou `""` et la raison du repli.

    `readings` : hôte → dernier relevé (`role_standings_pg.latest_reading`) ou
    None. Un hôte sans relevé frais est réputé arrêté (jamais réveillé pour
    rien), une porte autre qu'`available` refuse, une charge par cœur à
    `max_load` ou plus le dit saturé. #8553 : la ligne `host_lifecycle` du
    relevé refuse aussi un hôte `returning`/`draining` dont la porte se dit
    encore ouverte, ou dont les prises sont fermées."""
    best, why = None, []
    for host, row in readings.items():
        if not row:
            why.append("%s : aucun relevé" % host)
            continue
        try:
            age = float(row["now_ts"]) - float(row["sampled_ts"])
            ratio = float(row["load1"]) / float(row["cpu_count"])
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            why.append("%s : charge illisible" % host)
            continue
        if age > fresh_s:
            why.append("%s : relevé de %d s, hôte réputé arrêté" % (host, age))
            continue
        gate = row.get("gate_state")
        if gate not in (None, "", "available"):
            why.append("%s : porte %s" % (host, gate))
            continue
        control = row.get("lifecycle")
        if control is not None:
            from ameesh import host_lifecycle
            refusal = host_lifecycle.guest_refusal(control)
            if refusal:
                why.append("%s : cycle de vie %s" % (host, refusal))
                continue
        if ratio >= max_load:
            why.append("%s : saturé (%.2f par cœur)" % (host, ratio))
            continue
        if best is None or ratio < best[1]:
            best = (host, ratio)
    if best is not None:
        return best[0], "%.2f par cœur" % best[1]
    return "", " ; ".join(why) or "aucun hôte admis"


def _offload_readings(hosts) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh import config, db, role_standings_pg, storage
    conn = db.connect(config.load())
    if conn is None:
        raise RuntimeError("base absente")
    try:
        # #8553 : le cycle de vie voyage avec le relevé. Une lecture
        # impossible fait échouer le choix entier, donc repli local.
        controls = {str(row["host"]): row
                    for row in storage.of(conn).host_lifecycle.listing()}
        readings = {}
        for host in hosts:
            row = role_standings_pg.latest_reading(conn, host)
            if row is not None and host in controls:
                row["lifecycle"] = controls[host]
            readings[host] = row
        return readings
    finally:
        conn.close()


def offload_host(tooling: Tooling | None = None) -> str:
    """#8437 : l'hôte où déporter une série heavy, `""` pour la jouer ici.

    Candidats : les hôtes admis du bloc `prevalidation` du projet, moins ceux
    qui ont refusé un job pendant ce lancement. Le choix est relu au plus
    toutes les `OFFLOAD_CHOICE_TTL_S` ; une base illisible vaut un repli
    local, jamais un arrêt de la composition."""
    tooling = tooling or _TOOLING
    # #8533 : un retour anticipé dit aussi sa raison. Sur AG2 (29/11), aucun
    # journal ne disait pourquoi les contrats n'avaient pas été déportés.
    early = offload_skipped(tooling)
    if early:
        with _OFFLOAD_LOCK:
            if _OFFLOAD.get("why") != "local (%s)" % early:
                print("déport des séries heavy : local (%s)" % early, flush=True)
            _OFFLOAD["why"] = "local (%s)" % early
        return ""
    with _OFFLOAD_LOCK:
        now = time.monotonic()
        if _OFFLOAD["at"] is not None and now - _OFFLOAD["at"] < OFFLOAD_CHOICE_TTL_S:
            return _OFFLOAD["host"]
        hosts = [host for host in tooling.offload_candidates()
                 if host not in _OFFLOAD["down"]]
        try:
            host, why = choose_offload_host(_offload_readings(hosts)) if hosts \
                else ("", "hôtes admis indisponibles pour ce lancement")
        except (Exception, SystemExit) as exc:  # noqa: BLE001 — illisible = local
            host, why = "", "relevés illisibles (%s)" % _one_line(str(exc))[:160]
        choice = "%s (%s)" % (host, why) if host else "local (%s)" % why
        if host != _OFFLOAD["host"] or _OFFLOAD["at"] is None:
            print("déport des séries heavy : %s" % choice, flush=True)
        _OFFLOAD.update(at=now, host=host, why=choice)
        return host


def offload_skipped(tooling: Tooling) -> str:
    """#8533 : pourquoi aucun hôte n'est même candidat au déport, `""` sinon."""
    switch = (os.environ.get(OFFLOAD_ENV) or "").strip().lower()
    if switch in ("0", "off", "none"):
        return "%s=%s" % (OFFLOAD_ENV, switch)
    if tooling.declared:
        return "lanceur de contrats déclaré par %s" % (tooling.project or "le projet")
    if not tooling.project:
        return "aucun projet (--pause-project absent)"
    if not tooling.offload_candidates():
        return "aucun hôte admis dans le bloc prevalidation de %s" % tooling.project
    if shutil.which("ameesh") is None:
        return "ameesh absent du PATH (%s)" % (os.environ.get("PATH") or "vide")
    return ""


def offload_down(host: str, why: str) -> None:
    """#8437 : `host` a refusé un job : plus candidat pendant ce lancement."""
    with _OFFLOAD_LOCK:
        _OFFLOAD["down"].add(host)
        if _OFFLOAD["host"] == host:
            _OFFLOAD.update(at=None, host="")
    print("déport : %s écarté (%s), repli local" % (host, _one_line(why)[:200]),
          flush=True)


def guest_excluded(modules, tooling: Tooling | None = None) -> list[str]:
    """#8437 : les modules que le guest ne peut pas jouer (#4071), joués ici."""
    from ameesh import prevalidation
    excluded = prevalidation.GUEST_EXCLUSIONS.get((tooling or _TOOLING).project, {})
    return [module for module in modules if module.removeprefix("tests.") in excluded]


def _offload_snapshot(worktree: Path, files: dict | None = None) -> str:
    """L'arbre de HEAD (plus `files`) figé pour le guest : rien de local n'y entre."""
    from ameesh import offload
    head = _decode(git(worktree, "rev-parse", "HEAD").stdout).strip()
    try:
        return offload.snapshot_with(str(worktree), head, dict(files or {}),
                                     deadline=time.monotonic() + GIT_TIMEOUT)
    except offload.OffloadError as exc:
        raise PaquetAutoError("instantané du déport : %s" % exc) from exc


def _offload_call(worktree: Path, host: str, script: str, *, timeout: int,
                  wall: int, snapshot: str, ready_file: str = "",
                  deadline: float | None = None,
                  prepare_file: str = ""):
    """Le job sur `host` borné en temps mural : (proc ou None, sort).

    #11540 : avec `ready_file`, l'offload l'écrit au `start` du guest et son
    attente de créneau sort de la borne murale ; `deadline` (échéance absolue)
    borne cette attente jusqu'au `start`. #11555 : avec `prepare_file`,
    l'offload l'écrit au `prepare` du guest et la préparation a sa propre
    borne (`OFFLOAD_PREPARE_WAIT_S`), hors borne de la série. Côté
    `run_walled`, la même borne reçoit `OFFLOAD_WALL_GRACE_S` en plus : le
    client annule proprement à `OFFLOAD_PREPARE_WAIT_S` et rend son résultat
    avant que le groupe ne soit arrêté (relecture #11555). Dans une passe de
    tests locaux, `prepare_clock` est l'horloge partagée du fil appelant
    (`_PREPARE_CLOCK`) : `run_walled` lui signale le début et la fin de la
    préparation pour reporter l'échéance des séries suivantes."""
    from ameesh import prevalidation
    cmd = prevalidation.offload_argv(
        host, script, timeout=max(1, timeout),
        wait_timeout=max(1, wall - OFFLOAD_WALL_GRACE_S), snapshot=snapshot,
        profile=_TOOLING.project, executable=shutil.which("ameesh") or "ameesh",
        ready_file=ready_file, prepare_file=prepare_file,
        prepare_timeout=OFFLOAD_PREPARE_WAIT_S if prepare_file else 0)
    wait_opts = {"deadline": deadline} if deadline is not None else {}
    if ready_file:
        prep_opts = ({"prepare_file": prepare_file,
                      "prepare_timeout": (OFFLOAD_PREPARE_WAIT_S
                                          + OFFLOAD_WALL_GRACE_S)}
                     if prepare_file else {})
        clock = _PREPARE_CLOCK.get()
        if clock is not None and prepare_file:
            prep_opts["prepare_clock"] = clock
        proc = run_walled(cmd, cwd=worktree, env=dict(os.environ), wall=wall,
                          ready_file=ready_file, **prep_opts, **wait_opts)
    else:
        proc = run_walled(cmd, cwd=worktree, env=dict(os.environ), wall=wall,
                          **wait_opts)
    if proc is None:
        return None, "run-incomplete"
    return proc, prevalidation.classify(proc.returncode, _output(proc))


#: #8466 : la sonde des moteurs du guest. Le guest n'a pas l'environnement
#: du composeur : l'absence de docker/podman chez lui ne doit pas se lire
#: comme un rouge réel de la série déportée (canon §3). Le programme de sonde
#: écrit une ligne par exécutable prouvé inutilisable, que le composeur relit.
OFFLOAD_ENGINE_MARK = "paquet-auto: moteur invité "

_OFFLOAD_ENGINE_PROBE = r'''
import json
import re
import subprocess
import sys

FAILED = re.compile(__FAILED__)
DAEMON = re.compile(__DAEMON__, re.IGNORECASE)
MARK = __MARK__

try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as handle:
        text = handle.read()
except OSError:
    sys.exit(0)

for executable in sorted({match.group("exe")
                          for match in FAILED.finditer(text)}):
    if "/" in executable and not executable.startswith("/"):
        continue
    try:
        proc = subprocess.run([executable, "info"], capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=20)
    except FileNotFoundError:
        state = "absent"
    except (OSError, subprocess.SubprocessError):
        continue
    else:
        if proc.returncode == 0:
            continue
        if proc.returncode == 127:
            state = "absent"
        else:
            said = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", "replace")
            if not DAEMON.search(said):
                continue
            state = "unreachable"
    print(MARK + json.dumps({"exe": executable, "state": state}), flush=True)
'''


def offload_engine_probe() -> str:
    """#8466 : le programme de sonde joué dans l'environnement du guest.

    Même règle que `container_engine_state` : seule une réponse `info` prouve
    quelque chose (`absent` sur 127 ou exécutable introuvable, `unreachable`
    sur le dire du client) ; un chemin relatif n'est jamais sondé. Le
    programme n'importe rien de l'arbre : le guest n'a que son interpréteur et
    la sortie de la série."""
    return (_OFFLOAD_ENGINE_PROBE
            .replace("__FAILED__", repr(CONTAINER_FAILED_RE.pattern))
            .replace("__DAEMON__", repr(DAEMON_UNREACHABLE_RE.pattern))
            .replace("__MARK__", repr(OFFLOAD_ENGINE_MARK)))


def offload_tests_script(modules: list[str], *, failfast: bool = False) -> str:
    """#8437/#8466 : le job du guest : la série, puis la sonde si elle rougit.

    La sortie passe par `tee` pour que la sonde lise exactement ce que le
    composeur reçoit ; le code de `unittest` reste celui du job
    (`PIPESTATUS`), et une sonde en panne ne le change pas. Le programme de
    sonde est passé en `-c` : le job reste une ligne, comme avant #8466."""
    flags = "-f " if failfast else ""
    names = " ".join(shlex.quote(module) for module in modules)
    probe = "exec(%r)" % offload_engine_probe()
    return (
        'parent="${TMPDIR:-$HOME/.cache/ameesh/paquet-auto}"; '
        'mkdir -p "$parent" || exit 1; '
        'scratch=$(mktemp -d "$parent/serie-XXXXXXXX") || exit 1; '
        "trap 'rm -rf -- \"$scratch\"' EXIT; "
        "trap 'exit 143' TERM HUP INT; "
        'export TMPDIR="$scratch" TMP="$scratch" TEMP="$scratch" AMEESH_TMPDIR="$scratch"; '
        'py="${AMEESH_TEST_VENV:+$AMEESH_TEST_VENV/bin/python3}"; '
        '[ -n "$py" ] || py=python3; '
        'out=$(mktemp); '
        f'PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 "$py" -m unittest -q '
        f'{flags}{names} 2>&1 | tee "$out"; '
        'rc=${PIPESTATUS[0]}; '
        'if [ "$rc" -eq 1 ]; then '
        f'PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 "$py" -c '
        f'{shlex.quote(probe)} "$out"; '
        'fi; '
        'rm -f "$out"; exit "$rc"'
    )


def offload_unusable_engines(output: str) -> frozenset:
    """#8466 : les moteurs que la sonde du guest a prouvés inutilisables.

    Seuls les exécutables **cités** par un échec docker/podman de la série
    comptent : une ligne de sonde ne blanchit jamais un rouge qu'elle ne
    nomme pas, et un test qui l'écrirait ne suffit pas. Le chemin local garde
    `probe_engines` ; celui-ci lit la sonde jouée dans le même environnement
    que les tests."""
    cited = {found.group("exe")
             for found in CONTAINER_FAILED_RE.finditer(output or "")}
    if not cited:
        return frozenset()
    unusable = set()
    for line in (output or "").splitlines():
        if not line.startswith(OFFLOAD_ENGINE_MARK):
            continue
        try:
            found = json.loads(line[len(OFFLOAD_ENGINE_MARK):])
        except ValueError:
            continue
        if not isinstance(found, dict):
            continue
        executable = found.get("exe")
        state = found.get("state")
        if executable in cited and state in (ENGINE_ABSENT, ENGINE_UNREACHABLE):
            unusable.add((executable, state))
    return frozenset(unusable)


def offload_series_limit(timeout: int, wall: int) -> int:
    """#11527 : la borne du job d'une série sur le guest, sous la borne murale.

    Le client annule à `wall - OFFLOAD_WALL_GRACE_S` ; le guest doit finir
    avant (`OFFLOAD_SERIES_MARGIN_S`) pour que son résultat revienne et que le
    bail soit rendu. `timeout` reste le plafond ; une borne murale trop courte
    pour la marge garde au moins une seconde."""
    return max(1, min(int(timeout),
                      int(wall) - OFFLOAD_WALL_GRACE_S - OFFLOAD_SERIES_MARGIN_S))


def run_tests_offloaded(worktree: Path, label: str, modules: list[str], *,
                        host: str, timeout: int, wall: int | None,
                        failfast: bool = False,
                        deadline: float | None = None) -> TestRun | None:
    """#8437 : la série unittest jouée par le guest de `host`.

    None : le job n'a pas été joué (hôte injoignable, porte fermée ou drain),
    l'appelant rejoue la série en local. Une connexion perdue en cours de job
    n'est jamais rejouée (la série tourne peut-être encore) : non concluant.
    #8466 : une série rouge est sondée dans le guest ; un docker/podman cité
    et prouvé absent ou injoignable là-bas est non concluant, pas un rouge.
    #11540 : avec `deadline`, l'attente du créneau et du `start` du guest est
    bornée par cette échéance absolue ; sans `start` avant l'échéance, la série
    est arrêtée et dite non lancée (`not_started`). Le temps mural `wall` ne
    court qu'à partir du `start`. #11555 : la préparation du guest (checkout,
    cache de dépendances du profil, hook before) a sa propre borne d'attente
    (`prepare_file` / `OFFLOAD_PREPARE_WAIT_S`) et son temps est consigné à
    part (`prepare_seconds`), hors borne de la série."""
    start = time.monotonic()
    if deadline is not None and time.monotonic() >= deadline:
        return save_test_log(TestRun(
            label=label, modules=list(modules), returncode=None,
            output="échéance globale atteinte avant le déport de la série : "
                   "non lancée (#4463, #11540)",
            seconds=time.monotonic() - start, timed_out=True,
            not_started="échéance globale atteinte avant le déport"))
    try:
        snapshot = _offload_snapshot(worktree)
    except PaquetAutoError as exc:
        offload_down(host, str(exc))
        return None
    script = offload_tests_script(modules, failfast=failfast)
    bound = wall if wall is not None else timeout + 60
    ready_dir = None
    ready_file = ""
    prepare_file = ""
    if wall is not None:
        ready_dir = tempfile.TemporaryDirectory(
            prefix="serie-", dir=str(temporary_parent()))
        ready_file = str(Path(ready_dir.name) / "creneau-pret")
        prepare_file = str(Path(ready_dir.name) / "preparation-commencee")
    prepare_seconds = 0.0
    try:
        if ready_file:
            proc, outcome = _offload_call(
                worktree, host, script,
                timeout=offload_series_limit(timeout, bound),
                wall=bound, snapshot=snapshot, ready_file=ready_file,
                prepare_file=prepare_file, deadline=deadline)
        else:
            proc, outcome = _offload_call(
                worktree, host, script,
                timeout=offload_series_limit(timeout, bound),
                wall=bound, snapshot=snapshot, deadline=deadline)
    finally:
        started = bool(ready_file and Path(ready_file).exists())
        if prepare_file and Path(prepare_file).exists():
            try:
                prepared_at = Path(prepare_file).stat().st_mtime
                ended_at = (Path(ready_file).stat().st_mtime
                            if started else time.time())
                prepare_seconds = max(0.0, ended_at - prepared_at)
            except OSError:
                prepare_seconds = 0.0
        if ready_dir is not None:
            ready_dir.cleanup()
    seconds = time.monotonic() - start
    prep_line = (" — préparation %.1f s hors borne" % prepare_seconds
                 if prepare_seconds else "")
    if proc is None:
        if ready_file and not started:
            return save_test_log(TestRun(
                label=label, modules=list(modules), returncode=None,
                output="borne totale des tests par unité atteinte après %d s "
                       "sur %s : créneau/start du guest non obtenu avant "
                       "l'échéance, série non lancée (#4463, #11540)%s"
                       % (bound, host, prep_line),
                seconds=seconds, timed_out=True,
                not_started="créneau/start du guest non obtenu avant "
                            "l'échéance globale",
                prepare_seconds=prepare_seconds))
        return save_test_log(TestRun(
            label=label, modules=list(modules), returncode=None,
            output="borne totale des tests par unité atteinte après %d s sur %s "
                   "(déport, attente du créneau %s) : série arrêtée%s"
                   % (bound, host, "exclue" if ready_file else "comprise",
                      prep_line),
            seconds=seconds, timed_out=True,
            deadline_cut=bound if wall is not None else None,
            prepare_seconds=prepare_seconds))
    if ready_file and not started and proc.returncode == 124:
        return save_test_log(TestRun(
            label=label, modules=list(modules), returncode=None,
            output="déport sur %s : start du guest non tenu avant l'échéance "
                   "(attente exclue de la borne murale), série non lancée "
                   "(#4463, #11540)%s\n%s"
                   % (host, prep_line, _output(proc)),
            seconds=seconds, timed_out=True,
            not_started="créneau/start du guest non obtenu avant "
                        "l'échéance globale",
            prepare_seconds=prepare_seconds))
    output = "déport sur %s (#8437)%s\n%s" % (host, prep_line, _output(proc))
    if outcome in OFFLOAD_FALLBACK:
        offload_down(host, _tail(_output(proc), 2))
        return None
    if outcome == "transport-lost" or proc.returncode in (70, 75, 130):
        return save_test_log(TestRun(
            label=label, modules=list(modules), returncode=None, output=output,
            seconds=seconds, timed_out=True,
            prepare_seconds=prepare_seconds))
    return save_test_log(TestRun(
        label=label, modules=list(modules), returncode=proc.returncode,
        output=output, seconds=seconds,
        timed_out=proc.returncode == HEAVY_CAPPED_EXIT,
        prepare_seconds=prepare_seconds,
        unusable_engines=(offload_unusable_engines(output)
                          if proc.returncode == 1 else frozenset())))


@dataclass
class ContractTestRun(TestRun):
    """Merged module reports, retaining partial/inconclusive evidence."""
    children: list[TestRun] = field(default_factory=list)
    #: #8437 : l'hôte dont le guest a joué des contrats, vide si tout est local
    executor: str = ""
    #: #8533 : l'hôte admis dont le job a été refusé avant d'être joué (repli
    #: local) ; la preuve dit ainsi où la série a tourné, et pourquoi
    offload_refused: str = ""
    #: #8533 : l'hôte du composeur, qui joue les modules non déportés
    local_host: str = field(default_factory=socket.gethostname)
    #: #8533 : le choix de déport et sa raison (« local (…) » compris)
    offload_choice: str = ""

    def _summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for child in self.children:
            for key, value in child._summary().items():
                out[key] = out.get(key, 0) + value
        return out

    @property
    def tests(self) -> int:
        return sum(child.tests for child in self.children)

    @property
    def skipped(self) -> int:
        return sum(child.skipped for child in self.children)

    @property
    def finished(self) -> bool:
        return bool(self.children) and all(child.finished for child in self.children)

    @property
    def finished_modules(self) -> list[str]:
        return [module for child in self.children
                for module in child.finished_modules]

    def motive(self) -> str:
        """#11599 : dire l'arrêt de la part et ses modules non terminés,
        comme l'événement `fin`, au lieu d'un « code de retour None »."""
        stopped = [child for child in self.children
                   if isinstance(child, FlowTestRun) and child._interrupted()]
        if stopped:
            reason = stopped[0].flow.get("interrupted") or "interrompue"
            part_s = stopped[0].flow.get("part_s") or 0.0
            non_joues = sum(1 for child in stopped if not child.tests)
            inacheves = len(stopped) - non_joues
            parts = []
            if non_joues:
                parts.append("%d module(s) non joué(s)" % non_joues)
            if inacheves:
                parts.append("%d module(s) inachevé(s)" % inacheves)
            return "part arrêtée (%s)%s : %s" % (
                reason,
                " après %g s" % part_s if part_s else "",
                ", ".join(parts) or "aucun module non terminé")
        return super().motive()


def contract_durations(worktree: Path) -> dict:
    """Measured module durations of the tree's test driver (`durees.json`)."""
    try:
        data = json.loads((worktree / "tests/parts/durees.json").read_text())
        table = data.get(test_driver(worktree), {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
    return table if isinstance(table, dict) else {}


def contract_over_capacity(worktree: Path, modules: list[str], *, budget: float,
                           lanes: int) -> dict[str, float]:
    """#10786 : les contrats dont la durée mesurée dépasse, à elle seule, la
    capacité de la passe (`budget` × `lanes`) : jamais finis dans la borne.

    Témoin du 18/12 (43 modules de #10785, part déportée de 360 s, 4 voies) :
    `test_503_agent_host` (3331 s mesurées) occupait 480 s des voies et
    restait coupé ; sans lui, 11 modules non terminés au lieu de 22. Le
    module n'est pas joué deux fois : la CI complète du paquet le porte."""
    capacity = max(0.0, budget) * max(1, lanes)
    table = contract_durations(worktree)
    over = {}
    for module in modules:
        duration = table.get(module.removeprefix("tests."), 0)
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) \
                and duration > capacity:
            over[module] = float(duration)
    return over


def over_capacity_run(module: str, duration: float, *, budget: float,
                      lanes: int) -> TestRun:
    reason = ("durée mesurée %d s au-delà de la capacité de la passe (%d s × %d "
              "voie(s)) : jamais terminé dans la borne, joué par la CI complète "
              "du paquet (#10786)" % (duration, budget, max(1, lanes)))
    return TestRun("contrats " + module, [module], None, reason, 0.0,
                   timed_out=True, not_started=reason, over_capacity=True)


def contract_order(worktree: Path, modules: list[str]) -> list[str]:
    """Longest measured modules first, historical invariants before fallback."""
    table = contract_durations(worktree)
    try:
        names = [line.split("#", 1)[0].strip()
                 for line in (worktree / CONTRACT_ALWAYS).read_text().splitlines()]
        legacy = {name if name.startswith("tests.") else "tests." + name
                  for name in names if name}
    except OSError:
        legacy = set()
    legacy.update(CONTRACT_MODULES)
    def order(module):
        duration = table.get(module.removeprefix("tests."), 0)
        if not isinstance(duration, (int, float)):
            duration = 0
        return module not in legacy, -duration, module
    return sorted(modules, key=order)


@dataclass
class FlowTestRun(TestRun):
    """#6274 : une part jouée par le lanceur déclaré, lue sur son flux.

    Le flux `ameesh-test-event/1` (lu par `prevalidation.parse_flow`) fait
    foi, pas une sortie unittest : vert = code 0, une fin `succes`, aucun
    échec et **chaque module demandé couvert** par au moins un événement
    `test` joué ; rouge = un test en échec hors environnement ; le reste
    (délai, fin absente, module sans test, test sauté, échecs
    d'environnement seuls) est non concluant (B/P2 cx2 : une fin `succes`
    seule ne prouve rien ; B/P2 dev3/cx3 : un `saute` n'est pas joué, §3).
    """
    flow: dict = field(default_factory=dict)

    @property
    def executed(self) -> set[str]:
        """Les modules demandés qu'un test joué (non sauté) du flux couvre."""
        played = self.flow.get("played")
        if played is None:
            played = self.flow.get("modules") or ()
        return set(self.modules) & set(played)

    @property
    def unexecuted(self) -> list[str]:
        return [module for module in self.modules if module not in self.executed]

    @property
    def failed_tests(self) -> list[str]:
        environment = set(self.flow.get("environment") or ())
        return [name for name in self.flow.get("failed") or ()
                if name not in environment]

    @property
    def finished(self) -> bool:
        fins = self.flow.get("fins") or ()
        return (not self.timed_out and self.returncode is not None
                and bool(fins)
                and not self.flow.get("interrupted")
                and all(fin in ("succes", "echec") for fin in fins))

    @property
    def green(self) -> bool:
        return (self.returncode == 0 and self.finished
                and all(fin == "succes" for fin in self.flow["fins"])
                and not self.flow.get("failed") and not self.skipped
                and bool(self.modules) and not self.unexecuted)

    @property
    def real_failure(self) -> bool:
        return not self.timed_out and self.returncode is not None \
            and bool(self.failed_tests)

    @property
    def inconclusive(self) -> bool:
        return not self.green and not self.real_failure

    @property
    def tests(self) -> int:
        return int(self.flow.get("tests") or 0)

    @property
    def skipped(self) -> int:
        return int(self.flow.get("skipped") or 0)

    def motive(self) -> str:
        # #7950 : les mêmes distinctions que TestRun avant le délai générique.
        if self.not_started:
            return "non lancé : %s" % self.not_started
        if self.deadline_cut is not None:
            return ("coupé par le délai global de la série après %d s "
                    "(série lancée, code non rendu)" % self.deadline_cut)
        if self.share_cut is not None:
            return ("coupé par sa part (%d s) du délai global, réservée aux "
                    "modules suivants" % self.share_cut)
        if self.timed_out:
            return "délai dépassé"
        if not self.flow.get("fins"):
            return "flux sans fin de part (code %s)" % self.returncode
        if self._interrupted():
            # #10786 : du travail vraiment non joué, pas un événement perdu :
            # la part s'est arrêtée (échéance, signal) avant ce module.
            stop = "part arrêtée (%s)%s" % (
                self.flow["interrupted"],
                " après %g s" % self.flow["part_s"] if self.flow.get("part_s") else "")
            if not self.tests:
                return "non joué : %s avant le départ du module" % stop
            return "inachevé : %s, %d test(s) rendu(s) avant la fin du module" % (
                stop, self.tests)
        if self.skipped:
            return "%d test(s) sauté(s) au flux : non joué(s)" % self.skipped
        if self.unexecuted:
            # #10786 : la part a fini sans couper ce module ; aucun de ses
            # tests n'est au flux : événements perdus ou mal attribués.
            return ("module(s) demandé(s) sans test attribué au flux d'une part "
                    "finie (événements perdus ou mal attribués) : %s"
                    % ", ".join(self.unexecuted[:3]))
        if self.flow.get("environment"):
            return "échecs d'environnement seuls : %s" % ", ".join(
                self.flow["environment"][:3])
        return "résultat non concluant (code %s, fin %s)" % (
            self.returncode, ", ".join(self.flow["fins"]))

    def _interrupted(self) -> bool:
        return bool(self.flow.get("interrupted")) and "interrompu" in self.flow["fins"]

    def cause(self) -> str:
        if self.not_started or self.deadline_cut is not None \
                or self.share_cut is not None or self.timed_out:
            return super().cause()
        if not self.flow.get("fins"):
            return "sans-fin"
        if self._interrupted():
            return "part-arretee-avant" if not self.tests else "part-arretee-pendant"
        if self.skipped:
            return "saute"
        if self.unexecuted:
            return "non-attribue"
        if self.flow.get("environment"):
            return "environnement"
        return "autre"


def _flow_play(text: str, schema: str) -> dict:
    """Les tests sautés et les modules réellement joués d'un flux (#6274).

    `parse_flow` compte tout événement `test` ; un `saute` (addSkip de
    `scripts/test-parts.py`, fin `succes` conservée) n'a rien exécuté.
    """
    skipped, played = 0, set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("schema") != schema \
                or event.get("type") != "test":
            continue
        if str(event.get("statut") or "") == "saute":
            skipped += 1
        elif event.get("module"):
            played.add(str(event["module"]))
    return {"skipped": skipped, "played": tuple(sorted(played))}


def flow_failure_detail(text: str, limit: int = 5) -> str:
    """#11462 : les extraits des tests en échec ou en erreur d'un flux.

    Le flux d'un job déporté reste sur l'hôte du déport et la sortie rendue
    est tronquée (`_tail`) : sans eux, le journal local de la série nommait
    le test rouge sans dire pourquoi. Au plus `limit` tests, dans l'ordre."""
    blocks: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "test" \
                or event.get("statut") not in ("echec", "erreur"):
            continue
        blocks.append("--- %s (%s, %s s, %s)\n%s" % (
            event.get("test") or event.get("module") or "?", event["statut"],
            event.get("duree_s"), event.get("ts") or "",
            str(event.get("extrait") or "(sans extrait)").rstrip()))
        if len(blocks) >= limit:
            break
    return "\n".join(blocks)


def _flow_interruption(text: str) -> tuple[str, set[str] | None, float]:
    """#10786 : la raison d'arrêt d'une part (`fin` `interrompu`), ses
    `restants` et sa durée.

    Raison vide : aucune part interrompue. `restants` None : une fin
    interrompue sans liste (#10657 : rien n'est alors crédité)."""
    reason, left, seconds = "", None, 0.0
    listed = True
    for line in (text or "").splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "fin":
            continue
        if isinstance(event.get("duree_s"), (int, float)):
            seconds = max(seconds, float(event["duree_s"]))
        if event.get("statut") != "interrompu":
            continue
        reason = reason or str(event.get("raison") or "interrompue")
        restants = event.get("restants")
        if not isinstance(restants, list):
            listed = False
            continue
        left = (left or set()) | {str(item) for item in restants}
        # #11599 : les modules entamés dont des tests manquent sont nommés à
        # part (`inacheves`) ; absents des fins antérieures, ils restaient
        # alors dans `restants`, que l'on garde lu tel quel.
        if "inacheves" in event:
            partiels = event.get("inacheves")
            if not isinstance(partiels, list):
                listed = False
                continue
            left = (left or set()) | {str(item) for item in partiels}
    return reason, (left if listed else None), seconds


def run_declared_contracts(worktree: Path, modules: list[str], *, end: float,
                           tooling: Tooling) -> FlowTestRun:
    """#6274 : les contrats en une part du lanceur déclaré, sous `heavy`.

    Même appel que la prévalidation (`prevalidation.remote_script`) : `run
    --plan --part 1 --driver contrats --flow`. Le plan de la part est écrit
    hors de l'arbre composé : l'arbre testé reste celui du manifeste.
    """
    from ameesh import prevalidation
    start = time.monotonic()
    remaining = int(end - time.monotonic())
    if remaining <= 0:
        run = budget_spent("contrats", modules,
                           budget=max(0.0, end - start))
        return FlowTestRun(run.label, run.modules, None, run.output, 0.0,
                           timed_out=True, not_started=run.not_started)
    launcher = worktree / tooling.parts_script
    if not launcher.is_file():
        return save_test_log(FlowTestRun(
            "contrats", list(modules), None,
            "%s absent de l'arbre composé" % tooling.parts_script, 0.0,
            timed_out=True,
            not_started="lanceur de contrats %s absent de l'arbre composé"
                        % tooling.parts_script))
    with tempfile.TemporaryDirectory(prefix="contrats-declares-") as temporary:
        plan = Path(temporary) / "plan.json"
        flow = Path(temporary) / "flux.jsonl"
        plan.write_text(json.dumps({
            "schema": "ameesh-test-plan/1", "mode": "lot",
            "head": _decode(git(worktree, "rev-parse", "HEAD").stdout).strip(),
            "parts": {DECLARED_PART_LABEL: [{
                "part": 1, "of": 1, "label": DECLARED_PART_LABEL,
                "modules": list(modules), "estimate_s": 0.0}]},
            "contract": list(modules)}), encoding="utf-8")
        cmd = [project_python(worktree), str(launcher), "run", "--plan", str(plan),
               "--part", "1", "--driver", DECLARED_PART_LABEL, "--flow", str(flow)]
        env = python_env(worktree)
        if tooling.project:
            env["AMEESH_PROJECT"] = tooling.project
        wrapper = shutil.which("ameesh")
        if wrapper:
            cmd = [wrapper, "heavy", "--max-duration", "%ds" % remaining, "--", *cmd]
        proc = run_walled(cmd, cwd=worktree, env=env, wall=remaining)
        try:
            events = flow.read_text(encoding="utf-8")
        except OSError:
            events = ""
    parsed = prevalidation.parse_flow(events)
    parsed.update(_flow_play(events, prevalidation.FLOW_SCHEMA))
    parsed["interrupted"], _left, parsed["part_s"] = _flow_interruption(events)
    if proc is None:
        return save_test_log(FlowTestRun(
            "contrats", list(modules), None,
            "borne des contrats atteinte après %d s (lanceur déclaré)" % remaining,
            time.monotonic() - start, timed_out=True, flow=parsed,
            deadline_cut=remaining))
    capped = bool(wrapper) and proc.returncode == HEAVY_CAPPED_EXIT
    output = _output(proc)
    if parsed["failed"]:
        output = "\n".join(["échecs (flux) : " + ", ".join(parsed["failed"]), output])
    return save_test_log(FlowTestRun(
        "contrats", list(modules), proc.returncode, output,
        time.monotonic() - start, timed_out=capped, flow=parsed,
        log_detail=flow_failure_detail(events)))


def contract_tail_share(remaining: int, pending_after: int,
                        budget: float, parallel: int = 1) -> int:
    """#7950/#8207 : la part d'un contrat quand la borne globale va couper la passe.

    Hors de la fin de passe, le module garde le temps restant : les contrats
    mesurés (les plus longs d'abord) ont besoin de leur durée entière. Quand
    il reste moins d'un cinquième de la borne globale (et moins de
    `CONTRACT_TAIL_MIN_S` secondes), le temps restant est réparti entre les
    modules pas encore partis : un module long ne consomme plus la borne des
    suivants (h-07 : test_7665, puis six modules jamais lancés).

    #8207 : à plusieurs lanes, répartir par module ignorait le parallélisme.
    La part se calcule par vague (`ceil(pending / parallel)`) et un module
    peut réclamer jusqu'à `CONTRACT_TAIL_MODULE_S` secondes — sans jamais
    dépasser la moitié du reste — pour qu'un contrat de 20 à 60 s ne soit
    pas coupé alors que la borne a encore 100 à 150 s de marge. À une seule
    lane, la répartition égale d'origine est conservée.
    """
    if pending_after <= 0 or remaining > max(CONTRACT_TAIL_MIN_S,
                                             int(budget) // 5):
        return remaining
    if parallel <= 1:
        return max(1, remaining // (pending_after + 1))
    waves = max(1, (pending_after + 1 + parallel - 1) // parallel)
    part = max(1, remaining // waves)
    minimum = min(CONTRACT_TAIL_MODULE_S,
                  max(remaining // 2, remaining - CONTRACT_TAIL_MIN_S))
    return min(remaining, max(part, minimum))


def contract_module_share(remaining: int, pending_after: int, budget: float,
                          parallel: int = 1) -> int:
    """#8533 : la borne d'un contrat, sa part de fin de passe et sa part de la borne.

    Tant que des modules attendent de partir, aucun ne reçoit plus d'un
    `CONTRACT_MODULE_SHARE_DIVISOR`-ième de la borne globale (au moins
    `CONTRACT_MODULE_MIN_S`) : un module qui ne rend pas la main est coupé
    seul, au lieu de tenir sa lane jusqu'à la borne pendant que les suivants
    ne partent jamais (h-06 du 29/11 : test_l161c, 879 s, 32 modules non
    lancés). En fin de passe, la part de `contract_tail_share` s'applique si
    elle est plus courte.
    """
    share = contract_tail_share(remaining, pending_after, budget, parallel)
    if pending_after <= 0:
        return share
    return max(1, min(share, contract_module_cap(budget)))


def contract_module_cap(budget: float) -> int:
    """#8533 : la part d'un contrat dans la borne, en local comme en déport."""
    return max(CONTRACT_MODULE_MIN_S, int(budget) // CONTRACT_MODULE_SHARE_DIVISOR)


def run_contract_modules(worktree: Path, modules: list[str], *,
                         end: float, parallel: int,
                         tooling: Tooling | None = None,
                         host: str | None = None,
                         local_parallel: int | None = None) -> TestRun:
    """One isolated heavy process per module under a shared wall deadline.

    #10657 : `local_parallel` borne les voies des modules joués ici à côté
    d'un déport (exclus du guest), quand les séries directes tournent en même
    temps et réclament les mêmes créneaux `heavy`."""
    if not modules:
        return ContractTestRun("contrats", [], None, "aucun contrat sélectionné", 0.0)
    tooling = tooling or _TOOLING
    if tooling.declared:
        return run_declared_contracts(worktree, modules, end=end, tooling=tooling)
    # #8437 : `host` décidé par l'appelant (scellé dans l'attestation), sinon ici
    host = offload_host(tooling) if host is None else host
    # #10786 : un contrat plus long que la passe entière n'y tient jamais ;
    # lancé, il prenait les voies des modules légers.
    budget = max(0.0, end - time.monotonic())
    lanes = max(parallel, OFFLOAD_GUEST_LANES) if host else max(1, parallel)
    over = contract_over_capacity(worktree, modules, budget=budget, lanes=lanes)
    played = [module for module in modules if module not in over]
    if not played:
        run = ContractTestRun("contrats", [], None, "aucun contrat joué", 0.0)
    elif host:
        run = run_offloaded_contracts(worktree, played, end=end, parallel=parallel,
                                      host=host, tooling=tooling,
                                      local_parallel=local_parallel)
    else:
        run = _local_contract_modules(worktree, played, end=end, parallel=parallel)
    if not over:
        return run
    out = merge_contract_runs(modules, run.children + [
        over_capacity_run(module, over[module], budget=budget, lanes=lanes)
        for module in modules if module in over], run.executor)
    out.offload_refused = run.offload_refused
    return out


def _local_contract_modules(worktree: Path, modules: list[str], *,
                            end: float, parallel: int,
                            cap_budget: float | None = None) -> ContractTestRun:
    """One isolated local heavy process per module (the pre-#8437 path).

    `cap_budget` : la borne qui donne sa part à chaque module (#10330). Par
    défaut le temps restant ; un rejeu après refus de déport passe la borne
    du job déporté, pour que l'attente du refus ne rétrécisse pas les parts
    alors que l'échéance `end`, elle, ne bouge pas."""
    start = time.monotonic()
    budget = max(0.0, end - start)
    cap = budget if cap_budget is None else max(0.0, cap_budget)
    stop = threading.Event()
    state_lock = threading.Lock()
    state = {"started": 0, "negative": ""}

    def module_job(module):
        def run():
            with state_lock:
                state["started"] += 1
                pending_after = max(0, len(modules) - state["started"])
            if stop.is_set():
                with state_lock:
                    culprit = state["negative"]
                reason = ("arrêt après le contrat négatif %s" % culprit
                          if culprit else "arrêt après un contrat négatif")
                # #7950 : jamais lancé ; ce n'est pas un « code de retour
                # None » et ce module ne compte pas comme joué.
                return TestRun("contrats", [module], None,
                               reason + " : module non joué", 0.0,
                               not_started=reason)
            remaining = int(end - time.monotonic())
            if remaining <= 0:
                return budget_spent("contrats", [module], budget=budget)
            share = contract_module_share(remaining, pending_after, cap,
                                          parallel)
            result = run_tests(worktree, "contrats " + module, [module],
                               timeout=share, heavy=True, wall=remaining,
                               failfast=True, offload=False, deadline=end)
            if share < remaining and result.timed_out \
                    and result.deadline_cut is None:
                # #7950 : coupé par la part de fin de passe, pas par une
                # borne de série ordinaire.
                result.share_cut = share
            if result.real_failure:
                with state_lock:
                    if not stop.is_set():
                        state["negative"] = module
                        stop.set()
            return result
        return run
    children = _run_series([module_job(m) for m in contract_order(worktree, modules)],
                           parallel=max(1, parallel))
    return merge_contract_runs(modules, children)


def _is_fin_line(line: str) -> bool:
    if not line.lstrip().startswith("{"):
        return False
    try:
        event = json.loads(line)
    except ValueError:
        return False
    return isinstance(event, dict) and event.get("type") == "fin"


def merge_contract_runs(modules: list[str], children: list[TestRun],
                        executor: str = "") -> ContractTestRun:
    negative = any(run.real_failure for run in children)
    incomplete = any(run.inconclusive for run in children)
    rc = 1 if negative else (None if incomplete else 0)
    blocks = []
    fin_seen = False
    for run in children:
        kept = []
        for line in run.output.splitlines():
            if _is_fin_line(line):
                if fin_seen:
                    continue
                fin_seen = True
            kept.append(line)
        blocks.append("=== %s (%.3f s, rc=%s) ===\n%s" % (
            ", ".join(run.modules), run.seconds, run.returncode, "\n".join(kept)))
    output = "\n".join(blocks)
    return ContractTestRun("contrats", list(modules), rc, output, 0.0,
                           timed_out=not negative and any(r.timed_out for r in children),
                           children=children, executor=executor)


def offload_flow_deadline(wait: int, *, now: float | None = None) -> str:
    """#10657 : l'échéance de la part déportée, une expression du script du guest.

    Le flux n'est rendu (`cat`) qu'à la fin de la part : elle doit finir
    avant que le client n'annule le job. #11599 : l'attente du créneau et la
    préparation du guest sont exclues de la borne de la série (`ready_file`,
    `prepare_file`, #11540/#11555) ; la part s'arrête donc
    `OFFLOAD_FLOW_MARGIN_S` avant la fin de son propre temps, compté depuis
    le départ du script (`debut`), jamais sur un instant absolu client qui
    l'amaigrirait de l'attente. `now` reste accepté sans effet."""
    del now
    here = max(1, int(wait) - OFFLOAD_FLOW_MARGIN_S)
    return "$(( debut+%d ))" % here


def offload_contract_flow(worktree: Path, modules: list[str], *, end: float,
                          host: str, parallel: int = 1) -> list[TestRun] | None:
    """#8437 : les contrats en un seul job du guest de `host`.

    Une seule base jetable et un seul créneau pour toute la série : le plan
    (une part, pilote `OFFLOAD_DRIVER`) entre dans l'instantané envoyé, le
    lanceur de parts (`scripts/test-parts.py`, comme la prévalidation) joue
    ses modules en parallèle et rend son flux, qui fait foi (`FlowTestRun`,
    une par module, `split_flow`). None : le job n'a pas été joué, l'appelant
    rejoue en local."""
    from ameesh import prevalidation
    start = time.monotonic()
    remaining = int(end - start)
    if remaining <= 0:
        return [budget_spent("contrats", [module]) for module in modules]
    names = {module.removeprefix("tests."): module for module in modules}
    head = _decode(git(worktree, "rev-parse", "HEAD").stdout).strip()
    plan = {"schema": "ameesh-test-plan/1", "mode": "lot", "head": head,
            "parts": {OFFLOAD_DRIVER: [{
                "part": 1, "of": 1, "label": DECLARED_PART_LABEL,
                "modules": list(names), "estimate_s": 0.0}]},
            "contract": list(names)}
    try:
        snapshot = _offload_snapshot(worktree, {OFFLOAD_PLAN_REL: json.dumps(plan)})
    except PaquetAutoError as exc:
        offload_down(host, str(exc))
        return None
    script = prevalidation.remote_script(
        OFFLOAD_PLAN_REL, [{"driver": OFFLOAD_DRIVER, "part": 1}],
        parts_script=DEFAULT_PARTS_SCRIPT)
    # les lanes du composeur deviennent le plancher `--parallel` de la part
    # (#3754 : la charge mesurée du guest peut en ouvrir plus) ; #8533 : chaque
    # module y reçoit sa part de la borne, comme en local, au lieu de pouvoir
    # tenir son processus jusqu'à la borne du job
    # #10330 : le plan et l'instantané partagent la borne ; le job déporté ne
    # reçoit que le temps qui reste, il ne peut pas la dépasser.
    wait = int(end - time.monotonic())
    if wait <= 0:
        return [budget_spent("contrats", [module]) for module in modules]
    bound = ""
    if len(modules) > 1:
        bound = " --module-timeout %d" % contract_module_cap(wait)
    script = script.replace(" --flow ", " --parallel %d%s --echeance %s --flow "
                            % (max(1, parallel), bound, offload_flow_deadline(wait)), 1)
    print("contrats : %d module(s) déportés sur %s, borne %d s (#8437)"
          % (len(modules), host, wait), flush=True)
    # #11599 : comme les séries d'unité (#11540/#11555), l'attente du créneau
    # et la préparation du guest sortent de la borne de la série ; l'échéance
    # absolue de la passe ne borne que l'attente jusqu'au `start`.
    ready_dir = tempfile.TemporaryDirectory(
        prefix="contrats-", dir=str(temporary_parent()))
    ready_file = str(Path(ready_dir.name) / "creneau-pret")
    prepare_file = str(Path(ready_dir.name) / "preparation-commencee")
    prepare_seconds = 0.0
    try:
        proc, outcome = _offload_call(
            worktree, host, script, timeout=wait, wall=wait, snapshot=snapshot,
            ready_file=ready_file, prepare_file=prepare_file, deadline=end)
    finally:
        started = Path(ready_file).exists()
        if Path(prepare_file).exists():
            try:
                prepared_at = Path(prepare_file).stat().st_mtime
                ended_at = (Path(ready_file).stat().st_mtime
                            if started else time.time())
                prepare_seconds = max(0.0, ended_at - prepared_at)
            except OSError:
                prepare_seconds = 0.0
        ready_dir.cleanup()
    seconds = time.monotonic() - start
    prep_line = (" — préparation %.1f s hors borne" % prepare_seconds
                 if prepare_seconds else "")
    if proc is None:
        if not started:
            reason = ("créneau/start du guest non obtenu avant l'échéance, "
                      "contrats non lancés (#11540, #11599)%s" % prep_line)
            return [save_test_log(FlowTestRun(
                "contrats " + module, [module], None, reason, seconds,
                timed_out=True,
                not_started="créneau/start du guest non obtenu avant "
                            "l'échéance globale",
                prepare_seconds=prepare_seconds)) for module in modules]
        return [save_test_log(FlowTestRun(
            "contrats " + module, [module], None,
            "borne des contrats atteinte après %d s (déport sur %s)%s"
            % (wait, host, prep_line),
            seconds, timed_out=True, deadline_cut=wait,
            prepare_seconds=prepare_seconds)) for module in modules]
    if outcome in OFFLOAD_FALLBACK:
        offload_down(host, _tail(_output(proc), 2))
        return None
    if not started and proc.returncode == 124:
        reason = ("déport sur %s : start du guest non tenu avant l'échéance "
                  "(attente exclue de la borne murale), contrats non lancés "
                  "(#11540, #11599)%s\n%s"
                  % (host, prep_line, _tail(_output(proc), 40)))
        return [save_test_log(FlowTestRun(
            "contrats " + module, [module], None, reason, seconds,
            timed_out=True,
            not_started="créneau/start du guest non obtenu avant "
                        "l'échéance globale",
            prepare_seconds=prepare_seconds)) for module in modules]
    lost = outcome == "transport-lost" or proc.returncode in (70, 75, 130)
    runs = split_flow(_decode(proc.stdout), names, host=host, seconds=seconds,
                      returncode=None if lost else proc.returncode,
                      timed_out=lost or proc.returncode == HEAVY_CAPPED_EXIT,
                      output=_tail(_output(proc), 40))
    for run in runs:
        run.prepare_seconds = prepare_seconds
    return runs


def split_flow(events: str, names: dict, *, host: str, seconds: float,
               returncode: int | None, timed_out: bool,
               output: str) -> list[FlowTestRun]:
    """#8437 : le flux d'un job déporté, une `FlowTestRun` par module.

    `names` : identité du flux (`test_x`) → module du composeur. Chaque module
    garde ses propres événements `test` ; la fin de part est commune : un
    rouge d'un autre module ne rend pas le sien rouge, et une fin autre que
    `succes`/`echec` (part interrompue) reste la sienne. Un job coupé ou perdu
    (`returncode` None) laisse chaque module non concluant (§3)."""
    from ameesh import prevalidation
    lines = events.splitlines()

    def module_of(line: str) -> str | None:
        if not line.lstrip().startswith("{"):
            return None
        try:
            event = json.loads(line)
        except ValueError:
            return None
        if isinstance(event, dict) and event.get("type") == "test":
            return str(event.get("module") or "")
        return None

    def event_type(line: str) -> str:
        if not line.lstrip().startswith("{"):
            return ""
        try:
            event = json.loads(line)
        except ValueError:
            return ""
        return str(event.get("type") or "") if isinstance(event, dict) else ""

    tagged = [(module_of(line), line) for line in lines]
    # #10657 : une part arrêtée à son échéance (#8291) nomme ses `restants` ;
    # un module absent de cette liste a rendu chacun de ses tests, sa fin
    # n'est pas l'interruption commune. Sans liste, rien n'est crédité.
    # #10786 : un module des restants porte la raison d'arrêt de la part :
    # non joué, pas « sans test attribué ». #11599 : les modules entamés dont
    # des tests manquent (`inacheves`) portent la même raison ; ils ne sont
    # pas comptés comme joués jusqu'au bout.
    stopped, left, part_s = _flow_interruption(events)
    notes = [line for line in (output or "").splitlines()
             if line.strip() and not line.lstrip().startswith("{")]
    runs = []
    for name, module in names.items():
        mine = "\n".join(line for owner, line in tagged if owner in (None, name))
        parsed = prevalidation.parse_flow(mine)
        played = _flow_play(mine, prevalidation.FLOW_SCHEMA)
        played["played"] = tuple(names.get(item, item) for item in played["played"])
        parsed.update(played)
        red = [test for test in parsed["failed"] if test not in parsed["environment"]]
        done = left is not None and name not in left
        interrupted = bool(stopped) and not done

        def own_fin(fin: str) -> str:
            if fin == "echec" or (fin == "interrompu" and done):
                return "echec" if parsed["failed"] else "succes"
            return fin
        parsed["fins"] = [own_fin(fin) for fin in parsed.get("fins") or ()]
        parsed["interrupted"] = stopped if interrupted else ""
        parsed["part_s"] = part_s
        rc = returncode
        if rc is not None:
            if red:
                rc = 1
            elif interrupted:
                # #11599 : un module coupé sans rouge n'a pas rendu de code
                # de module ; le code de la part (1) n'est pas le sien.
                rc = None
            elif parsed["fins"]:
                rc = 0
        # #11599 : chaque journal de module ne garde que ses événements et
        # les lignes communes de la part, une seule fois ; le `fin` n'est
        # plus recopié en queue tronquée dans chaque module puis 45 fois
        # dans le journal fusionné.
        one_fin = False
        ordered = []
        for owner, line in tagged:
            if owner not in (None, name):
                continue
            kind = event_type(line)
            if kind == "fin":
                if one_fin:
                    continue
                one_fin = True
            if line.lstrip().startswith("{"):
                try:
                    event = json.loads(line)
                except ValueError:
                    event = None
                if isinstance(event, dict) and "extrait" in event:
                    # #11462 : l'extrait reste au journal (`log_detail`), pas
                    # dans `output` que les classements relisent.
                    event.pop("extrait", None)
                    line = json.dumps(event, ensure_ascii=False)
            ordered.append(line)
        lines_out = ["déport sur %s (#8437)" % host]
        lines_out.extend(dict.fromkeys(notes + ordered))
        text = "\n".join(lines_out)
        if parsed["failed"]:
            text = "échecs (flux) : %s\n%s" % (", ".join(parsed["failed"]), text)
        runs.append(save_test_log(FlowTestRun(
            "contrats " + module, [module], rc, text, seconds,
            timed_out=timed_out, flow=parsed,
            log_detail=flow_failure_detail(mine))))
    return runs


def run_offloaded_contracts(worktree: Path, modules: list[str], *, end: float,
                            parallel: int, host: str,
                            tooling: Tooling | None = None,
                            local_parallel: int | None = None) -> ContractTestRun:
    """#8437 : contrats déportés, modules exclus du guest (#4071) joués ici.

    Les deux moitiés partent ensemble sous la même borne ; un job refusé
    avant d'être joué rejoue ses modules en local **dans la borne globale**
    (`end`), jamais au-delà : l'attente du refus ne prolonge pas la passe
    (#10330, #6182). La part de chaque module du rejeu se calcule sur la
    borne pleine du job déporté (`budget`), pour que l'attente du refus ne la
    rétrécisse pas (h-05 : 210 s perdues, 255 s au lieu de 325 s)."""
    start = time.monotonic()
    budget = max(0.0, end - start)
    local = guest_excluded(modules, tooling)
    remote = [module for module in modules if module not in local]
    with ThreadPoolExecutor(max_workers=1) as pool:
        here = pool.submit(_local_contract_modules, worktree, local, end=end,
                           parallel=local_parallel or parallel) if local else None
        flow = offload_contract_flow(worktree, remote, end=end, host=host,
                                     parallel=parallel) if remote else None
        children: list[TestRun] = []
        executor = ""
        if flow is not None:
            children.extend(flow)
            executor = host
        elif remote:
            # #10330 : l'attente du refus (h-05 : 210 s) ne se déduit pas de
            # la part de chaque module (`contract_module_share`) : le rejeu
            # garde la borne pleine (`budget`) pour ses parts, mais son
            # échéance reste `end`. Un refus tardif (970 s sur 976) rend donc
            # une passe non concluante dans la borne, jamais une passe qui la
            # prolonge (#6182).
            children.extend(_local_contract_modules(
                worktree, remote, end=end, parallel=local_parallel or parallel,
                cap_budget=budget).children)
        if here is not None:
            children.extend(here.result().children)
    run = merge_contract_runs(modules, children, executor)
    if flow is None and remote:
        run.offload_refused = host
    return run


@dataclass
class ContractPass:
    """Result bound to the final, clean Git tree, including its manifest."""
    head: str
    tree: str
    run: TestRun
    evidence: dict | None = None


def contract_scope(worktree: Path) -> tuple[str, str]:
    head = _decode(git(worktree, "rev-parse", "HEAD").stdout).strip()
    tree = _decode(git(worktree, "rev-parse", "HEAD^{tree}").stdout).strip()
    dirty = _decode(git(worktree, "status", "--porcelain", "--untracked-files=all").stdout)
    if dirty.strip():
        raise PaquetAutoError("arbre des contrats hors portée : contenu local modifié ; recomposer")
    return head, tree


def verify_contract_scope(worktree: Path, report: ContractPass) -> None:
    if contract_scope(worktree) != (report.head, report.tree):
        raise PaquetAutoError("arbre des contrats hors portée : tête ou arbre changé ; recomposer")


# Stable execution inputs only. Lease/turn/container/runner IDs, temporary
# directories and role bookkeeping do not describe the tests. PGAPPNAME is
# telemetry; other PG settings and Python/locale settings can change outcomes.
# Effective database configuration is fingerprinted separately, never secrets
# in clear text. The physical host is an explicit boundary: reuse on another
# host is deliberately unsupported, even when a stored report can be read.
ATTESTATION_ENV = frozenset({
    "PATH", "HOME", "USER", "LANG", "LANGUAGE", "TZ", "VIRTUAL_ENV",
    "AMEESH_PYTHON", "AMEESH_DRIVER", "AGENT_MESH_DRIVER",
    "AMEESH_TEST_DSN", "AGENT_MESH_TEST_DSN", "AMEESH_REQUIRE_DB",
    "AGENT_MESH_REQUIRE_DB", "AMEESH_TEST_VENV", "AMEESH_CONNECT_TIMEOUT",
})
ATTESTATION_CONFIG = (
    "backend", "dsn", "schema", "driver", "connect_timeout",
    "statement_timeout_ms", "read_only", "exec_url", "exec_token_file",
)


def attestation_execution_inputs(cfg):
    """Host-local semantic inputs; no per-turn or per-lease metadata."""
    from ameesh import test_attestation as evidence
    import hashlib
    environment = {key: value for key, value in os.environ.items()
                   if key in ATTESTATION_ENV or key.startswith(("PYTHON", "LC_"))
                   or (key.startswith("PG") and key != "PGAPPNAME")}
    settings = {key: getattr(cfg, key, None) for key in ATTESTATION_CONFIG}
    return {"host": socket.gethostname(),
            "environment_digest": evidence.digest(environment),
            "config_digest": hashlib.sha256(json.dumps(
                settings, sort_keys=True, default=str).encode("utf-8")).hexdigest()}


def contract_attestation_context(worktree: Path, *, base: str, modules: list,
                                 timeout: float, project: str = "", target: str | None = None,
                                 carrier: int = 0) -> tuple[dict, Path, list, int | None]:
    """Exact local execution inputs; unavailable context disables caching.

    The Git tree covers runner code, migrations and repository fixtures. The
    external interpreter/dependencies, heavy launcher, declared execution
    inputs and pinned canon are also fingerprinted. No environment value is
    stored. Reuse is host-local, and disabled without an explicit age policy.
    """
    from ameesh import canon, config, mechanics, test_attestation as evidence
    from ameesh.deadline import Deadline
    import hashlib
    deadline = Deadline(timeout, clock=time.monotonic)
    def remaining():
        if deadline.expired():
            raise ValueError("attestation context budget exhausted")
        return deadline.remaining()
    cfg = config.load()
    configured = canon.load_configured(cfg, deadline=deadline)
    if not configured or not configured[0].sources:
        raise ValueError("no readable canon")
    sources = configured[0].sources
    if sources[0].prefix:
        raise ValueError("canon mechanics outside root")
    # Validate the exact pinned policy within the same total budget.
    document = mechanics.load_global(sources[0].repo, sources[0].commit, deadline=deadline)
    override = document.override(project) if project else None
    policy = override.contract_selection if override else None
    max_age = policy.attestation_max_age_seconds if policy else None
    canon_ids = [{"commit": source.commit, "repo": source.repo,
                  "prefix": source.prefix, "mode": source.mode} for source in sources]
    if any(source.mode != "git" or not source.commit for source in sources):
        raise ValueError("unpinned canon")
    heavy = shutil.which("ameesh")
    if not heavy:
        raise ValueError("heavy unavailable")
    probe = run_command([project_python(worktree), "-c",
        "import importlib.metadata as m,json,platform,sys; "
        "print(json.dumps([sys.version,sys.executable,platform.platform(),"
        "sorted((d.metadata['Name'],d.version) for d in m.distributions())]))"],
        cwd=worktree, timeout=remaining(), env=python_env(worktree))
    if probe.returncode:
        raise ValueError("runner unavailable")
    runtime = json.loads(_decode(probe.stdout))
    binary = hashlib.sha256(Path(runtime[1]).read_bytes()).hexdigest()
    launcher = hashlib.sha256(Path(heavy).read_bytes()).hexdigest()
    common = _decode(git(worktree, "rev-parse", "--git-common-dir", timeout=remaining()).stdout).strip()
    common = str((worktree / common).resolve())
    branch_key = evidence.digest({"repository": common, "base": base})
    path = Path(_state_dir()) / "contract-attestations" / (branch_key + ".json")
    # Source SHA is provenance. Including it in the plan would prevent safe
    # reuse when only commit metadata changes and the exact tree is identical.
    plan = {"selection": "packet-contracts", "modules": modules, "base": base}
    tree = _decode(git(worktree, "rev-parse", "HEAD^{tree}", timeout=remaining()).stdout).strip()
    scope = {"plan": plan, "selection_digest": evidence.digest(plan),
             "tests": modules, "canon_digest": evidence.digest(canon_ids),
             "registry_digest": evidence.digest({"tree": tree}),
             "runner_digest": evidence.digest({"runtime": runtime, "binary": binary,
                                                "launcher": launcher}),
             "profile": "local-heavy", "drivers": dict(
                 attestation_execution_inputs(cfg), driver=test_driver(worktree)),
             "database_schema": tree, "fixtures": {"tree": tree}, "exclusions": {}}
    lots = []
    from ameesh import packet_snapshot
    branch = _decode(git(worktree, "symbolic-ref", "--short", "-q", "HEAD",
                         check=False, timeout=remaining()).stdout).strip()
    head = rev(worktree, "HEAD")
    receipt = (packet_snapshot.lookup(checkout=str(worktree), head=head, branch=branch,
                                      target=target, package_id=carrier or None)
               if head and branch.startswith("integration/") else None)
    if receipt:
        for unit in receipt["payload"]["units"]:
            lots.append({"id": str(unit["work_item_id"]),
                         "sha": unit.get("source_sha") or unit["unit_sha"]})
        remaining()
        return scope, path, lots, max_age
    changed = git(worktree, "diff", "--name-only", base, "HEAD", "--", "reviews/",
                  timeout=remaining())
    for rel in sorted(_decode(changed.stdout).splitlines()):
        manifest = worktree / rel
        if manifest.name.startswith("integration-paquet-") and manifest.suffix == ".md" and manifest.is_file():
            for ids, sha in parse_composition_table(manifest.read_text(encoding="utf-8")):
                for lot in ids:
                    resolved = _decode(git(worktree, "rev-parse", sha + "^{commit}",
                                           timeout=remaining()).stdout).strip()
                    lots.append({"id": str(lot), "sha": resolved})
    remaining()
    return scope, path, lots, max_age


def read_contract_attestation(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def previous_contract_attestation(path: Path, carrier: int, *, worktree: Path,
                                  timeout: float):
    """Local artifact first, bounded stored-report read after local state loss.

    Reading a report from storage does not authorize cross-host reuse: the
    attested physical host must still match the current execution inputs.
    """
    previous = read_contract_attestation(path)
    if previous is not None or carrier <= 0:
        return previous
    # The subprocess bounds both connection and query, including mediated
    # backends, within the pass's remaining budget. No DB lock spans a test.
    script = """import json, sys
from ameesh import config, db, storage
connection = db.connect(config.load())
try:
    row = storage.of(connection).prevalidation.latest(int(sys.argv[1]))
    value = row.get('report') if row else None
    print(json.dumps(json.loads(value) if isinstance(value, str) else value))
finally:
    connection.close()
"""
    try:
        if timeout <= 0:
            return None
        proc = run_command([project_python(worktree), "-c", script, str(carrier)],
                           cwd=worktree, env=python_env(worktree), timeout=timeout)
        return json.loads(_decode(proc.stdout)) if proc.returncode == 0 else None
    except (OSError, ValueError, PaquetAutoError):
        return None


def save_contract_attestation(path: Path, report: dict):
    """Private atomic artifact outside the tested tree, also on recomposition."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".attestation-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, sort_keys=True, allow_nan=False)
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def prepublication_contracts(worktree: Path, *, base: str,
                             budget: int | None, guard=None, expected_head: str = "",
                             parallel: int = DEFAULT_PARALLEL, carrier: int = 0,
                             project: str = "", target: str | None = None,
                             local_parallel: int | None = None) -> ContractPass:
    """Plan + slot wait + isolated execution share one canon budget (#6182).

    A timeout/absent prerequisite records an inconclusive pass, never a green
    proof. A changed tree refuses this attempt before any publication.
    """
    if guard is not None:
        guard()
    head, tree = contract_scope(worktree)
    if expected_head and head != expected_head:
        raise PaquetAutoError("arbre des contrats hors portée : tête composée changée avant la passe")
    start = time.monotonic()
    end = start + budget if budget else start
    modules = []
    context = None
    cached = None
    executor = ""
    try:
        if not budget:
            raise PaquetAutoError("budget de contrats absent du canon")
        if shutil.which("ameesh") is None:
            raise PaquetAutoError("créneau heavy indisponible")
        modules = contract_modules(worktree, base=base,
                                   timeout=max(0.1, end - time.monotonic()))
        # #8437 : l'hôte est décidé avant l'attestation : un run déporté n'en a pas
        executor = offload_host() if modules else ""
        from datetime import datetime, timezone
        from ameesh import db as ameesh_db, packet_snapshot, prevalidation
        try:
            if executor:
                # #8437 : le runtime et les dépendances du guest ne se scellent
                # pas d'ici (runner_digest décrit le composeur) : un run déporté
                # n'est ni attesté ni réutilisé
                raise ValueError("contrats déportés sur %s : ni attestation ni "
                                 "réutilisation" % executor)
            from ameesh.canon import GitDeadline
            try:
                context = contract_attestation_context(
                    worktree, base=base, modules=modules, timeout=end - time.monotonic(), project=project,
                    target=target, carrier=carrier)
            except GitDeadline as exc:
                raise ValueError("attestation context budget exhausted") from exc
            scope, path, lots, max_age = context
            cached, causes = None, ("reuse-policy-absent",)
            if max_age is not None:
                cached, causes = prevalidation.reuse_report(
                    previous_contract_attestation(path, carrier, worktree=worktree,
                                                  timeout=end - time.monotonic()),
                    head=head, tree=tree, scope=scope,
                    now=datetime.now(timezone.utc), max_age_seconds=max_age)
            print("attestation contrats : " + ("réutilisée" if cached else ", ".join(causes)),
                  flush=True)
        except (OSError, ValueError, PaquetAutoError, SystemExit,
                packet_snapshot.SnapshotError, ameesh_db.DbError) as exc:
            # The attestation is an optimization: an unreadable snapshot only
            # disables reuse, it never blocks the composition.
            context = None
            print("attestation contrats indisponible : " + str(exc), flush=True)
        remaining = int(end - time.monotonic())
        if cached is not None:
            run = TestRun("contrats", modules, 0,
                          "Attestation réutilisée, exécution originale : "
                          + cached["attestation"]["payload"]["source_sha"]
                          + "\nRan %d tests in 0.0s\nOK\n" % cached.get("tests", 0), 0.0)
        elif remaining <= 0:
            run = budget_spent("contrats", modules,
                               budget=max(0.0, end - start))
        else:
            run = run_contract_modules(worktree, modules, end=end, parallel=parallel,
                                       host=executor, local_parallel=local_parallel)
            if isinstance(run, ContractTestRun):
                with _OFFLOAD_LOCK:
                    run.offload_choice = _OFFLOAD.get("why") or ""
    except PaquetAutoError as exc:
        # #7950 : la passe n'a pas démarré (budget, créneau, arbre) : ses
        # modules sont « non lancés », jamais un « code de retour None ».
        run = save_test_log(TestRun("contrats", modules, None, str(exc),
                                   time.monotonic() - start, timed_out=True,
                                   not_started=str(exc)))
    run.seconds = time.monotonic() - start
    report = ContractPass(head, tree, run)
    verify_contract_scope(worktree, report)
    if guard is not None:
        guard()
    verify_contract_scope(worktree, report)
    if isinstance(run, ContractTestRun):
        save_test_log(run)
    if context is not None and modules:
        from ameesh import prevalidation, packet_contract_proof
        scope, path, lots, max_age = context
        if cached is None:
            state = packet_contract_proof.projection(report, base=base, target="")["result"]["state"]
            children = getattr(run, "children", ()) or (run,)
            results = {module: "inconclusive" for module in modules}
            for child in children:
                child_state = "inconclusive"
                if child.real_failure and not child.inconclusive:
                    child_state = "failed"
                elif (child.green and child.finished and not child.inconclusive
                      and not child.skipped and child.tests > 0 and not child.flaky_tests
                      and not child.base_red):
                    child_state = "passed"
                # #6274 : un lanceur déclaré n'atteste que les modules que
                # son flux a réellement joués ; les autres restent non concluants.
                played = child.executed if isinstance(child, FlowTestRun) \
                    else set(child.modules)
                for module in child.modules:
                    if module in results:
                        results[module] = child_state if module in played \
                            else "inconclusive"
            if state == "green" and any(value != "passed" for value in results.values()):
                state = "inconclusive"
            cached = prevalidation.attest_report({
                "schema": prevalidation.REPORT_SCHEMA, "lot": carrier, "sha": head,
                "base": base, "card": "", "modules": [
                    module for module, result in results.items() if result != "inconclusive"],
                "missing": [module for module, result in results.items() if result == "inconclusive"],
                "selection": "contract", "profile": "local-heavy", "host": socket.gethostname(),
                "planned": modules, "ok": state == "green",
                "outcome": {"green": "green", "red": "run-red",
                            "inconclusive": "run-incomplete"}[state],
                "causes": [] if state == "green" else [state],
                "seconds": run.seconds, "tests": run.tests,
                # N-1 values remain strings; the inline execution plan is
                # carried by attestation.payload.scope.plan, not a Git file.
                "tree": {"head": head, "snapshot": head, "plan": "", "git_tree": tree},
            }, tree=tree, scope=scope, lots=lots, results=results,
                timestamp=datetime.now(timezone.utc).isoformat(),
                links=[run.log_path] if run.log_path else [])
        report.evidence = cached
        try:
            save_contract_attestation(path, cached)
        except OSError as exc:
            print("attestation non persistée : " + str(exc), flush=True)
    return report


def publication_policy(args):
    supplied = getattr(args, "contract_publication", None)
    if supplied:
        return supplied
    project = getattr(args, "pause_project", "") or ""
    if not project:
        return "contracts-first"  # D compatibility for direct, non-project calls
    from ameesh.packet_contract_proof import policy
    return policy(project)


#: #6238 : la dernière projection écrite par ce processus, par porteur.
_RECORDED_CONTRACTS: dict[int, str] = {}


def record_contract_result(worktree, carrier, report, *, base, target):
    from ameesh.packet_contract_proof import encode
    verify_contract_scope(worktree, report)
    if report.evidence is not None:
        from ameesh import config, db, prevalidation
        connection = None
        try:
            connection = db.connect(config.load())
            stored = dict(report.evidence, lot=int(carrier))
            prevalidation.record(connection, stored)
        except (Exception, SystemExit) as exc:  # optional storage never changes an executed result
            print("attestation : rapport non persisté — " + str(exc), flush=True)
        finally:
            if connection is not None:
                connection.close()
    note = encode(report, base=base, target=target)
    print(note, flush=True)  # scheduler can recover a failed journal write
    if _RECORDED_CONTRACTS.get(carrier) == note:
        # #6238 : une seule note par tête/arbre/cible ; le bail exclut un autre
        # composeur du porteur, la note écrite reste donc la dernière.
        print("note du porteur #%d déjà à jour" % carrier, flush=True)
        return
    outcome = note_carrier(worktree, carrier, note)
    if outcome == "note du porteur #%d écrite" % carrier:
        _RECORDED_CONTRACTS[carrier] = note
    print(outcome, flush=True)


def contract_budget(args) -> int | None:
    """CLI value supplied by the scheduler, otherwise existing compiled policy.

    N-1 keeps its declared unit budget until the new optional key is adopted.
    No local numeric default silently becomes the prepublication policy.
    """
    supplied = getattr(args, "contracts_budget", None)
    if supplied is not None:
        return supplied
    from ameesh import config, mechanics
    try:
        policy = mechanics.configured(config.load()).packet_tests
    except (OSError, ValueError, mechanics.MechanicsError):
        return None
    if policy is None:
        return None
    return getattr(policy, "contracts_timeout_seconds", None) or policy.unit_timeout_seconds


def run_freeze_checks(worktree: Path, *, timeout: int) -> tuple[int, str, float]:
    script = worktree / FREEZE_CHECKS_SCRIPT
    if not script.is_file():
        raise PaquetAutoError("%s absent de l'arbre composé" % FREEZE_CHECKS_SCRIPT)
    start = time.monotonic()
    proc = run_command([project_python(worktree), str(script)], cwd=worktree,
                       timeout=timeout, env=python_env(worktree))
    return proc.returncode, _output(proc), time.monotonic() - start


def freeze_checks_inconclusive(rc: int, output: str) -> bool:
    """#10687 : rc 3 n'est non concluant qu'avec la marque de protocole.

    Sans la ligne exacte [`FREEZE_CHECKS_PROTOCOL_MARKER`], un code non nul —
    3 compris — reste rouge par le contenu (contrat préexistant, script
    antérieur qui sortait 3 pour un échec).
    """
    return (rc == FREEZE_CHECKS_INCONCLUSIVE_RC
            and FREEZE_CHECKS_PROTOCOL_MARKER in str(output or "").splitlines())


def _client_guard_run(tree: Path, base: str, *, timeout: int) -> tuple[int, str]:
    """#10210 : joue la garde #9934 sur `tree`, bornée à `base`.

    Même lecture que la CI sur une PR : les fichiers changés depuis `base` et
    les messages `base..HEAD`. Un script ou un fichier d'empreintes absent rend
    le code 2 de la garde (jamais un vert muet), comme une lecture impossible.
    """
    script = tree / CLIENT_GUARD_SCRIPT
    if not script.is_file():
        return 2, "garde absente de l'arbre : %s" % CLIENT_GUARD_SCRIPT
    if not (tree / CLIENT_GUARD_PRINTS).is_file():
        return 2, "empreintes absentes de l'arbre : %s" % CLIENT_GUARD_PRINTS
    proc = run_command([project_python(tree), str(script), "--root", ".",
                        "--changed-since", base, "--commits", "%s..HEAD" % base],
                       cwd=tree, timeout=timeout, env=python_env(tree))
    return proc.returncode, _output(proc)


def client_guard_findings(output: str) -> list[str]:
    """Les findings (`chemin:ligne`, `commit sha:ligne`) d'une sortie rouge."""
    lines = str(output or "").splitlines()
    for index, line in enumerate(lines):
        if CLIENT_GUARD_RED in line:
            return [text.strip() for text in lines[index + 1:] if text.strip()]
    return []


def _client_guard_target(finding: str) -> tuple[str, str, int]:
    """`("path", chemin, ligne)` / `("commit", sha, ligne)` ; `("", "", 0)`.

    La ligne vaut 0 pour un finding de chemin (`chemin (chemin)`) et pour un
    message sans numéro lisible.
    """
    text = str(finding or "").strip()
    if text.startswith("commit "):
        sha, _, line = text[len("commit "):].partition(":")
        sha = sha.strip()
        if SHA_RE.fullmatch(sha) and (not line or line.isdigit()):
            return "commit", sha, int(line) if line.isdigit() else 0
        return "", "", 0
    if text.endswith("(chemin)"):
        return "path", text[:-len("(chemin)")].strip(), 0
    path, _, line = text.rpartition(":")
    if path and line.isdigit():
        return "path", path, int(line)
    return "", "", 0


def _client_guard_line(tree: Path, path: str, line: int) -> str:
    """Le texte de la ligne `line` de `path`, dans `tree` (`""` si illisible)."""
    if not path or line <= 0:
        return ""
    try:
        with open(tree / path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return ""
    return lines[line - 1].strip() if line <= len(lines) else ""


def _client_guard_replayed(finding: str, output: str, tree: Path,
                           line_text: str) -> bool:
    """Le rejeu d'une unité porte-t-il bien **ce** finding ?

    Le numéro de ligne ne prouve pas le finding : une unité suivante peut
    remplacer une citation par une autre au même endroit. On compare donc le
    texte de la ligne citée, dans le delta de l'unité (`commit^1..commit`)
    comme dans la tête composée, ce qui couvre aussi une ligne décalée par une
    unité suivante ; le numéro ne sert de repli que si ce texte est illisible.
    Un finding de chemin (`chemin (chemin)`) ne se compare que par son chemin ;
    un finding de message (`commit sha:ligne`) par son sha, qui ne bouge pas.
    Un delta rouge pour un **autre** finding n'attribue donc rien.
    """
    kind, value, line = _client_guard_target(finding)
    if not kind:
        return False
    for item in client_guard_findings(output):
        other_kind, other_value, other_line = _client_guard_target(item)
        if (other_kind, other_value) != (kind, value):
            continue
        if kind == "commit":
            return True
        if line == 0:
            # `chemin (chemin)` : seul un finding de chemin du rejeu répond.
            if other_line == 0:
                return True
            continue
        if other_line == 0:
            continue
        if line_text:
            if _client_guard_line(tree, value, other_line) == line_text:
                return True
        elif other_line == line:
            return True
    return False


def _unit_commit_files(worktree: Path, commit: str) -> list[str] | None:
    """Les fichiers d'une unité (`diff commit^1 commit`), None si illisible."""
    if not commit:
        return None
    proc = git(worktree, "diff", "--name-only", "-z", "--no-renames",
               commit + "^1", commit, check=False)
    if proc.returncode != 0:
        return None
    return [name for name in _decode(proc.stdout).split("\0") if name]


def _unit_commit_range(worktree: Path, commit: str) -> list[str] | None:
    """#10355 : les commits d'une unité (`rev-list commit^1..commit`), None si
    illisible. Une unité fusionnée `--no-ff` y porte la tête de composition et
    chaque commit de sa source absent de l'empilement précédent."""
    if not commit:
        return None
    proc = git(worktree, "rev-list", commit + "^1.." + commit, check=False)
    if proc.returncode != 0:
        return None
    return [line.strip() for line in _decode(proc.stdout).splitlines()
            if line.strip()]


def _unit_groups(composition: Composition) -> list[tuple[str, list[int]]]:
    """Les unités de l'empilement : un commit cumulé et ses lots.

    Une unité de résolution porte plusieurs lots sur le même commit.
    """
    groups: list[tuple[str, list[int]]] = []
    for unit in composition.units:
        if groups and groups[-1][0] == unit.commit:
            groups[-1][1].append(unit.lot)
        else:
            groups.append((unit.commit, [unit.lot]))
    return groups


def _locate_client_guard(worktree: Path, composition: Composition,
                         ambiguous: list[tuple[str, list[list[int]]]], *,
                         timeout: int, log=print, guard=None
                         ) -> tuple[dict[int, list[str]], str]:
    """Tranche les findings touchés par plusieurs unités, dans l'ordre du stack.

    La garde est rejouée sur le **delta** de chaque unité candidate
    (`commit^1..commit`), dans l'ordre de l'empilement : la première dont le
    delta rougit **sur ce finding** est celle qui a introduit la citation
    (`_client_guard_replayed`, qui compare le texte de la ligne citée et tolère
    un décalage). Un delta rouge pour un autre finding, même au même numéro de
    ligne, n'attribue rien ; un rejeu illisible ou une garde qui ne reproduit
    aucun finding ne conclut pas.
    """
    groups = _unit_groups(composition)
    parent = temporary_parent()
    path = Path(tempfile.mkdtemp(prefix="paquet-auto-garde-unite-", dir=str(parent)))
    path.rmdir()
    added = git(worktree, "worktree", "add", "--detach", str(path),
                composition.head, check=False)
    if added.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        return {}, ("worktree du delta des unités impossible : %s"
                    % _tail(_decode(added.stderr), 3))
    try:
        # le texte des lignes citées est lu sur la tête composée, avant tout
        # `reset` vers le delta d'une unité (la ligne peut y être décalée).
        composed_lines: dict[str, str] = {}
        for finding, _owners in ambiguous:
            kind, value, line = _client_guard_target(finding)
            if kind == "path" and line:
                composed_lines[finding] = _client_guard_line(path, value, line)
        located: dict[int, list[str]] = {}
        for finding, owners in ambiguous:
            candidates = {lot for lots in owners for lot in lots}
            found: list[int] | None = None
            for commit, lots in groups:
                if not candidates.intersection(lots):
                    continue
                if guard is not None:
                    guard()
                moved = git(path, "reset", "--hard", commit, check=False)
                if moved.returncode != 0:
                    return {}, ("delta de %s illisible : %s"
                                % (", ".join("#%d" % lot for lot in lots),
                                   _tail(_decode(moved.stderr), 3)))
                git(path, "clean", "-fdq", check=False)
                rc, output = _client_guard_run(path, commit + "^1",
                                               timeout=timeout)
                if rc == 2:
                    return {}, ("garde illisible sur le delta de %s : %s"
                                % (", ".join("#%d" % lot for lot in lots),
                                   _tail(output, 5)))
                if rc == 1 and _client_guard_replayed(
                        finding, output, path, composed_lines.get(finding, "")):
                    found = lots
                    break
            if found is None:
                return {}, ("garde rouge non reproduite sur le delta des unités "
                            "candidates : %s" % finding)
            for lot in found:
                located.setdefault(lot, []).append(finding)
            log("garde #9934 : %s situé sur %s"
                % (finding, ", ".join("#%d" % lot for lot in found)))
        return located, ""
    finally:
        remove_worktree(worktree, path)


def client_guard_faults(worktree: Path, composition: Composition, base_sha: str,
                        *, timeout: int = CLIENT_GUARD_TIMEOUT,
                        log=print, guard=None) -> tuple[dict[int, list[str]], str]:
    """#10210 : la garde #9934 rouge sur l'arbre composé, située par unité.

    La tête est lue d'abord, exactement comme la CI lira la PR (« fichiers
    changés depuis la base » et messages `base..HEAD`) : verte, rien à faire.
    Un rouge est attribué au **diff** de chaque unité (`commit^1..commit`) :
    le fichier cité est dans le diff d'une seule unité, ou le message de commit
    cité est dans la plage d'une seule (tête de fusion ou commit intermédiaire
    de sa source, #10355). Un fichier touché par plusieurs unités est
    tranché par la garde rejouée sur le delta de chacune, dans l'ordre de
    l'empilement (`_locate_client_guard`).

    Rend `({lot: [findings]}, "")` pour les unités fautives, `({}, "")` si la
    garde est verte, `({}, pourquoi)` si elle est illisible ou si un finding
    n'est attribuable à aucune unité seule : l'appelant ne retire alors rien.
    """
    units = composition.units
    if not units:
        return {}, "composition sans unité"
    if not base_sha:
        return {}, "base du paquet inconnue"
    if rev(worktree, composition.head) is None:
        # Une tête absente du dépôt n'est pas une composition réelle (banc à
        # gestes simulés, ou tentative interrompue) : la poussée la refusera de
        # toute façon. Rien à garder ici, et aucun vert n'est publié.
        log("garde #9934 : tête %s absente du dépôt, contrôle non joué"
            % str(composition.head)[:12])
        return {}, ""
    tree = worktree
    scratch: Path | None = None
    try:
        if rev(worktree, "HEAD") != composition.head:
            parent = temporary_parent()
            scratch = Path(tempfile.mkdtemp(prefix="paquet-auto-garde-",
                                            dir=str(parent)))
            scratch.rmdir()
            added = git(worktree, "worktree", "add", "--detach", str(scratch),
                        composition.head, check=False)
            if added.returncode != 0:
                shutil.rmtree(scratch, ignore_errors=True)
                scratch = None
                return {}, ("worktree de la tête composée impossible : %s"
                            % _tail(_decode(added.stderr), 3))
            tree = scratch
        if guard is not None:
            guard()
        rc, output = _client_guard_run(tree, base_sha, timeout=timeout)
        if rc == 0:
            return {}, ""
        if rc == 2:
            return {}, "garde illisible (code 2) : %s" % _tail(output, 8)
        findings = client_guard_findings(output)
        if not findings:
            return {}, ("garde rouge sans finding lisible : %s"
                        % _tail(output, 8))
        groups = _unit_groups(composition)
        sources: dict[str, list[int]] = {}
        for unit in units:
            if unit.source:
                sources.setdefault(unit.source, []).append(unit.lot)
        files: dict[str, list[str] | None] = {}
        ranges: dict[str, list[str] | None] = {}
        blamed: dict[int, list[str]] = {}
        unattributed: list[str] = []
        ambiguous: list[tuple[str, list[list[int]]]] = []
        for finding in findings:
            kind, value, _line = _client_guard_target(finding)
            if not kind:
                unattributed.append(finding)
                continue
            if kind == "commit":
                # #10355 : un commit intermédiaire de la source d'une unité
                # est dans sa plage `commit^1..commit` (fusion --no-ff), pas
                # seulement sa tête : la garde lit `base..HEAD` en entier.
                owners = []
                for commit, lots in groups:
                    if commit not in ranges:
                        ranges[commit] = _unit_commit_range(worktree, commit)
                    shas = ranges[commit]
                    if shas is None:
                        return {}, ("plage de %s illisible"
                                    % ", ".join("#%d" % lot for lot in lots))
                    if any(sha.startswith(value) for sha in shas):
                        owners.append(lots)
                for source, lots in sources.items():
                    if source.startswith(value) and lots not in owners:
                        owners.append(lots)
            else:
                owners = []
                for commit, lots in groups:
                    if commit not in files:
                        files[commit] = _unit_commit_files(worktree, commit)
                    paths = files[commit]
                    if paths is None:
                        return {}, ("diff de %s illisible"
                                    % ", ".join("#%d" % lot for lot in lots))
                    if value in paths:
                        owners.append(lots)
            if not owners:
                unattributed.append(finding)
            elif len(owners) == 1:
                for lot in owners[0]:
                    blamed.setdefault(lot, []).append(finding)
            else:
                ambiguous.append((finding, owners))
        if ambiguous:
            located, why = _locate_client_guard(
                worktree, composition, ambiguous, timeout=timeout, log=log,
                guard=guard)
            if why:
                return {}, why
            for lot, items in located.items():
                blamed.setdefault(lot, []).extend(items)
        if unattributed:
            return {}, ("garde rouge non attribuable à des unités : %s"
                        % ", ".join(unattributed[:5]))
        if not blamed:
            return {}, "garde rouge sans unité fautive identifiée"
        return blamed, ""
    finally:
        if scratch is not None:
            remove_worktree(worktree, scratch)


def _changed_paths(worktree: Path, base_sha: str) -> list[str] | None:
    """#4887 : les chemins changés par la composition, ou None (diff illisible)."""
    if not base_sha:
        return None
    proc = git(worktree, "diff", "--name-only", base_sha, check=False)
    if proc.returncode != 0:
        return None
    return [line.strip() for line in _decode(proc.stdout).splitlines()
            if line.strip()]


def _cached_client_modules(worktree: Path) -> tuple[Path | None, str]:
    """#6676 : lie `ui/node_modules` du worktree jetable au cache partagé.

    La clé de l'entrée est celle du `ui/package-lock.json` **composé**
    (`ameesh deps link --no-fill`) : aucun `npm ci`, aucune écriture hors du
    clone et du cache. Rend `(lien, "")` si posé, sinon `(None, motif)`.
    """
    ui = worktree / "ui"
    link = ui / "node_modules"
    if not (ui / "package-lock.json").is_file():
        return None, "pas de ui/package-lock.json"
    try:
        proc = run_command(["ameesh", "deps", "link", "--no-fill", "--json",
                            str(ui)], cwd=worktree, timeout=DEPS_LINK_TIMEOUT)
    except PaquetAutoError as exc:
        return None, "ameesh deps link : %s" % _one_line(str(exc))[:160]
    if proc.returncode != 0:
        return None, ("ameesh deps link rc %d : %s"
                      % (proc.returncode, _one_line(_output(proc))[:160]))
    try:
        items = json.loads(_decode(proc.stdout)).get("items") or []
    except (ValueError, AttributeError):
        return None, "ameesh deps link : sortie illisible"
    status = ""
    for item in items:
        if (isinstance(item, dict) and item.get("package")
                and Path(str(item["package"])).resolve() == ui.resolve()):
            status = str(item.get("status") or "")
    if status == "linked":
        if (link / "openapi-typescript").is_dir():
            return link, ""
        if link.is_symlink():
            with contextlib.suppress(OSError):
                link.unlink()
        return None, "cache partagé lié sans openapi-typescript"
    return None, "cache partagé : %s" % (status or "ui/ absent de la réponse")


def _client_node_modules(worktree: Path, repo: Path | None
                         ) -> tuple[Path | None, bool, str]:
    """#4887 : les `node_modules` de `ui/`, dans l'arbre ou prêtés.

    Rend `(chemin, posé, motif)`, `posé` disant qu'un lien a été créé dans le
    worktree jetable et doit être retiré après le contrôle ; `motif` dit
    pourquoi aucun n'a été trouvé. #6676 : le cache partagé par lockfile
    passe avant le clone dédié, qui n'a souvent aucun `ui/node_modules`.
    """
    direct = worktree / "ui" / "node_modules"
    if (direct / "openapi-typescript").is_dir():
        return direct, False, ""
    why = "ui/node_modules absent"
    if not os.path.lexists(direct):
        cached, why = _cached_client_modules(worktree)
        if cached is not None:
            return cached, True, ""
    if repo is not None:
        source = repo / "ui" / "node_modules"
        if (source / "openapi-typescript").is_dir():
            link = worktree / "ui" / "node_modules"
            if not os.path.lexists(link):
                link.symlink_to(source.resolve(), target_is_directory=True)
                return link, True, ""
        why += " ; clone sans ui/node_modules"
    return None, False, why


def _client_culprits(worktree: Path, units) -> list[int]:
    """#4887 : les unités qui changent l'OpenAPI sans le schéma généré."""
    out: list[int] = []
    for unit in units or ():
        proc = git(worktree, "diff", "--name-only", unit.commit + "^1",
                   unit.commit, check=False)
        if proc.returncode != 0:
            continue
        files = {line.strip() for line in _decode(proc.stdout).splitlines()
                 if line.strip()}
        if CLIENT_SPEC in files and CLIENT_SCHEMA not in files:
            out.append(unit.lot)
    return out


def check_client_types(worktree: Path, base_sha: str, *,
                       repo: Path | None = None, units=(),
                       timeout: int = GIT_TIMEOUT,
                       outcome: dict | None = None) -> tuple[bool, str]:
    """#4887 : le contrôle rapide du job plan (`types clients à jour`) avant la CI.

    h-10 a perdu sa CI sur `ui/src/api/schema.d.ts` périmé (#4831) : le job
    `plan` le refuse, mais le composeur ne le voyait qu'en CI. Ici :

    * le vrai `node ui/scripts/gen-api.mjs --check` tourne quand `node` et
      `openapi-typescript` sont disponibles (le clone dédié peut prêter ses
      `ui/node_modules` au worktree jetable) ; lui seul **bloque** une
      composition, sur une preuve de types périmés ;
    * sans eux, le contrôle est **non concluant** : il est dit, avec l'indice
      « OpenAPI changé sans schéma » et l'unité qui le porte, mais il ne bloque
      pas (§3) — un reformatage JSON ou un `info.version` peut laisser les
      types identiques (cx1, #4887) ; la CI tranche.

    #6676 : `outcome` reçoit la cause d'un non-concluant (`cause`, `detail`) ;
    `node-absent` et `modules-absent` sont une panne de l'hôte, consignée au
    manifeste et comptée par l'appelant.
    """
    outcome = {} if outcome is None else outcome
    script = worktree / CLIENT_GEN
    if not script.is_file():
        return True, "types clients : pas de générateur dans l'arbre, contrôle sauté"
    changed = _changed_paths(worktree, base_sha)
    if changed is None:
        return True, ("types clients : diff de la composition illisible, "
                      "contrôle non concluant (la CI tranche)")
    if CLIENT_SPEC not in changed and CLIENT_SCHEMA not in changed:
        return True, "types clients : inchangés"
    if "ui/package.json" in changed or "ui/package-lock.json" in changed:
        # les dépendances du générateur ont bougé : le node_modules prêté par
        # le clone n'est plus celui de l'arbre composé.
        outcome.update(cause="deps-changed")
        return True, ("types clients : non concluant (dépendances ui modifiées, "
                      "node_modules du clone peut être périmé) ; la CI tranche")
    node = shutil.which("node")
    modules, linked, why = (_client_node_modules(worktree, repo) if node
                            else (None, False, "node absent"))
    try:
        if node and modules is not None:
            try:
                proc = run_command([node, CLIENT_GEN, "--check"], cwd=worktree,
                                   timeout=timeout)
            except PaquetAutoError as exc:
                outcome.update(cause="check-failed", detail=_one_line(str(exc))[:160])
                return True, ("types clients : contrôle non concluant (%s) ; "
                              "la CI tranche" % _one_line(str(exc))[:160])
            text = _output(proc)
            if proc.returncode == 0:
                return True, "types clients : à jour (`gen-api --check`)"
            if re.search(r"ERR_MODULE_NOT_FOUND|Cannot find module", text):
                # dépendances incomplètes : garde déterministe
                why = "modules incomplets : %s" % _one_line(text)[:120]
            else:
                return False, ("types clients périmés (`gen-api --check`, rc %d) : %s"
                               % (proc.returncode, _one_line(text)[:240]))
        outcome.update(cause="node-absent" if not node else "modules-absent",
                       detail=why)
        if CLIENT_SPEC in changed and CLIENT_SCHEMA not in changed:
            culprits = _client_culprits(worktree, units)
            hint = ((" ; indice : unité(s) #"
                     + ", #".join(str(lot) for lot in culprits))
                    if culprits else "")
            return True, (
                "types clients : non concluant (node/node_modules absent : %s) ; "
                "`%s` change sans `%s`%s ; la CI tranche (#4831)"
                % (why, CLIENT_SPEC, CLIENT_SCHEMA, hint))
        return True, ("types clients : non concluant (node/node_modules absent : "
                      "%s) ; la CI tranche" % why)
    finally:
        if linked and modules is not None:
            with contextlib.suppress(OSError):
                modules.unlink()


def record_client_types_event(worktree: Path, *, name: str, project: str,
                              outcome: dict) -> str:
    """#6676 : compte un non-concluant faute de modules (`packet.client_types`).

    Sans lui, la panne de l'hôte se répétait en silence et coûtait une CI de
    paquet rouge. Au mieux : un échec d'écriture est dit, jamais bloquant.
    Rend la ligne à afficher.
    """
    code = """
import json, sys
from ameesh import config, db, events
conn = None
try:
    conn = db.connect(config.load())
    if conn is None:
        raise RuntimeError("base absente")
    data = json.loads(sys.argv[3])
    print(events.record(conn, sys.argv[1], sys.argv[2],
                        project=sys.argv[4] or None, **data))
finally:
    if conn is not None:
        conn.close()
"""
    data = {"cause": str(outcome.get("cause") or ""),
            "detail": str(outcome.get("detail") or "")[:300],
            "host": socket.gethostname()}
    try:
        proc = run_command(
            [project_python(worktree), "-c", code, CLIENT_TYPES_EVENT,
             package_branch(name), json.dumps(data, ensure_ascii=False), project],
            cwd=worktree, env=python_env(worktree), timeout=EPOCH_CHECK_TIMEOUT)
    except PaquetAutoError as exc:
        return "événement %s non écrit : %s" % (CLIENT_TYPES_EVENT, exc)
    if proc.returncode:
        return "événement %s non écrit : %s" % (CLIENT_TYPES_EVENT,
                                                 _tail(_output(proc), 3))
    return "événement %s #%s" % (CLIENT_TYPES_EVENT, _decode(proc.stdout).strip())


def _unusable(run) -> frozenset:
    """#6567 : les moteurs prouvés inutilisables d'une série (vide hors `TestRun`)."""
    return getattr(run, "unusable_engines", frozenset()) or frozenset()


def unittest_failures(output: str,
                      unusable_engines: frozenset = frozenset()) -> list[dict]:
    """Les échecs d'une sortie unittest, au format des échecs de CI (#3801).

    `FAIL: test_x (tests.test_module.Class.test_x)` et
    `ERROR: setUpClass (tests.test_module.Class)` donnent le même nom pointé
    que la CI ; un sous-test (`... (i=1)`) ne change pas le nom. Une
    `ERROR:` d'environnement (psql/psycopg absent) n'est pas un rouge du lot :
    elle est ignorée, comme `TestRun.real_failure` la classe. #6567 :
    `unusable_engines` est celui de la série (`TestRun.unusable_engines`).
    """
    seen: set[str] = set()
    out: list[dict] = []
    for match in FAIL_LINE_RE.finditer(output or ""):
        kind, test = match.group(1), match.group(2).strip()
        if not test or test in seen:
            continue
        if kind == "ERROR":
            rest = (output or "")[match.end():]
            end = BLOCK_END_RE.search(rest)
            block = rest[:end.start()] if end else rest
            if TestRun._error_is_environment(block, unusable_engines):
                continue
        seen.add(test)
        module = ""
        found = TEST_MODULE_RE.search(test)
        if found:
            module = found.group(1)
        out.append({"test": test, "module": module})
    return out


def failure_kinds(output: str,
                  unusable_engines: frozenset = frozenset()) -> dict[str, str]:
    """#8262 : la classe d'échec (`FAIL`, `ERROR`) de chaque test rouge.

    Mêmes noms et mêmes exclusions d'environnement que `unittest_failures` :
    un rouge de la base ne vaut pour un rouge du paquet que si c'est le même
    test **et** la même classe d'échec.
    """
    out: dict[str, str] = {}
    for match in FAIL_LINE_RE.finditer(output or ""):
        kind, test = match.group(1), match.group(2).strip()
        if not test or test in out:
            continue
        if kind == "ERROR":
            rest = (output or "")[match.end():]
            end = BLOCK_END_RE.search(rest)
            block = rest[:end.start()] if end else rest
            if TestRun._error_is_environment(block, unusable_engines):
                continue
        out[test] = kind
    return out


def attribute_composition(worktree: Path, composition: Composition,
                          failures: list[dict]) -> dict:
    """La lecture #3801 du rouge, par l'outil de l'arbre composé (#3931).

    Le helper lit la carte d'impact localement et applique
    `packet_red.attribute_tests` : même lecture que le rouge de ci-full. Un
    helper absent ou illisible ne conclut pas (`status` le dit) ; l'appelant
    garde alors l'échec actuel, sans retrait inventé.
    """
    script = worktree / ATTRIBUTION_SCRIPT
    if not script.is_file():
        return {"status": "no-helper", "tests": [],
                "why": "%s absent de l'arbre composé" % ATTRIBUTION_SCRIPT}
    payload = {
        "schema": "ameesh-paquet-attribution-request/1",
        "units": [{"lot": unit.lot, "unit_sha": unit.commit}
                  for unit in composition.units],
        "failures": failures,
    }
    try:
        proc = run_command(
            [project_python(worktree), str(script), "--repo", str(worktree)],
            cwd=worktree, input_text=json.dumps(payload),
            timeout=GIT_TIMEOUT, env=python_env(worktree))
    except PaquetAutoError as exc:
        return {"status": "error", "tests": [], "why": str(exc)}
    text = _decode(proc.stdout).strip()
    try:
        report = json.loads(text) if text else {}
    except ValueError:
        report = {}
    if proc.returncode != 0 or not isinstance(report, dict):
        return {"status": "error", "tests": [],
                "why": _tail(_output(proc), 5) or "sortie illisible"}
    return report


def _failure_name(failure) -> str:
    return str((failure or {}).get("test") or "").strip()


def _failure_matches(observed: str, failed: set[str]) -> bool:
    """Le test observé fait-il partie des échecs d'un préfixe ?

    Un nom exact, une classe dont un test a rougi, ou un test dont la classe
    a rougi (`setUpClass`) : les trois formes désignent le même échec.
    """
    if not observed:
        return False
    if observed in failed:
        return True
    for name in failed:
        if name and (name.startswith(observed + ".")
                     or observed.startswith(name + ".")):
            return True
    return False


def _test_module_path(test: str) -> str:
    """#9578 : le fichier du module de test nommé (`tests/test_x.py`), ou ""."""
    found = TEST_MODULE_RE.search(str(test or ""))
    if not found:
        return ""
    return "tests/%s.py" % found.group(1)


def _present_tests(worktree: Path, tests: list[dict], head: Path) -> list[dict]:
    """#9578 : les tests dont le module existe à ce préfixe.

    Un test ajouté par une unité n'existe pas sur les préfixes antérieurs :
    l'y rejouer rendrait une erreur d'import, pas un rouge du préfixe. Ces
    tests restent à situer (ni verts ni rouges là). Un nom dont le module
    n'est pas lisible, ou qui n'existe pas non plus sur la tête (banc,
    identité opaque), reste rejoué : jamais écarté sur un doute.
    """
    present: list[dict] = []
    for failure in tests:
        module = _test_module_path(_failure_name(failure))
        if not module or not (head / module).is_file() \
                or (worktree / module).is_file():
            present.append(failure)
    return present


def prefix_failures(worktree: Path, composition: Composition,
                    failures: list[dict], *, timeout: int, start: int = 1,
                    base: str = "", replay=None, log=print, guard=None,
                    deadline: float | None = None,
                    ) -> tuple[dict[int, list[dict]], str, list[dict]]:
    """#4217 : la première unité où chaque test rouge apparaît.

    Rejoue les tests rouges des modules **voisins** sur les préfixes de
    l'empilement, dans l'ordre (`base + u1`, `base + u1 + u2`, …), dans un
    worktree détaché jetable : le commit de chaque unité est la tête cumulée
    de la composition à ce point. Une unité est retenue pour un test dès que
    le préfixe correspondant le rend rouge ; les préfixes suivants ne le
    rejouent plus.

    #7239 : `start` (1 par défaut) commence au préfixe de l'unité d'indice
    `start` et ne rejoue pas celles qui précèdent ; les tests sont alors
    situés au premier rouge entre cette unité et la tête. Sert à confirmer un
    retrait #3801 sur le préfixe de l'unité désignée, sans rejouer avant elle.

    #9578 : `start=0` part de la **base** du paquet (`base`, sinon le premier
    parent du premier commit composé) et rejoue donc le préfixe qui précède
    l'unité 1 ; un rouge à la base est rendu sous la clé 0. Un module de test
    absent d'un préfixe n'y est pas rejoué (`_present_tests`) : ajouté par une
    unité, il ne peut pas y être rouge avant elle.

    Rend `({lot: [échecs]}, "", [])`, ou `({}, "", [échecs])` quand des tests
    restent rouges sur la tête mais verts sur **tous** les préfixes : ce sont
    des instables (#4221), consignés non concluants, sans retrait. Rend
    `({}, pourquoi, [])` quand le rejeu ne conclut pas (worktree impossible,
    run non concluant, rouge sans nom de test) : l'appelant ne retire alors
    aucune unité. Aucune décision de retrait ici.

    #4463 : `guard` est relu avant chaque préfixe après le premier (fusion du
    porteur comprise) ; sous `deadline`, chaque rejeu est borné au temps
    restant, en temps mural, et `BudgetSpent` est levée quand il n'en reste
    plus, avant un préfixe ou pendant (rejeu coupé par l'échéance).
    """
    tests: list[dict] = []
    seen: set[str] = set()
    for failure in failures or ():
        name = _failure_name(failure)
        if name and name not in seen:
            seen.add(name)
            tests.append(dict(failure))
    if not tests:
        return {}, "aucun nom de test à rejouer sur les préfixes", []
    if not composition.units:
        return {}, "composition sans unité à rejouer", []
    start = max(0, min(int(start if start is not None else 1),
                       len(composition.units)))
    replay = replay or run_tests
    parent = temporary_parent()
    path = Path(tempfile.mkdtemp(prefix="paquet-auto-prefixe-", dir=str(parent)))
    path.rmdir()
    if start == 0:
        first = str(base or "").strip() or (
            rev(worktree, composition.units[0].commit + "^") or "")
        if not first:
            shutil.rmtree(path, ignore_errors=True)
            return {}, "base du paquet introuvable pour le préfixe précédent", []
    else:
        first = composition.units[start - 1].commit
    added = git(worktree, "worktree", "add", "--detach", str(path), first,
                check=False)
    if added.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        return {}, ("worktree de préfixe impossible : %s"
                    % _tail(_decode(added.stderr), 3)), []
    try:
        unresolved = tests
        found: dict[int, list[dict]] = {}

        def read(label: str, key: int, present: list[dict], run):
            """Consigne les rouges d'un préfixe ; `(à suivre, erreur)`."""
            if run.inconclusive:
                if deadline is not None and series_timeout(timeout, deadline) is None:
                    # #4463 : coupé par l'échéance totale, pas par le préfixe
                    raise BudgetSpent("borne totale atteinte pendant le %s : %s"
                                      % (label, run.motive()))
                return None, "%s non concluant : %s" % (label, run.motive())
            failed = {entry["test"]
                      for entry in unittest_failures(run.output, _unusable(run))}
            if not run.green and not failed:
                return None, "%s rouge sans nom de test" % label
            present_names = {_failure_name(failure) for failure in present}
            still: list[dict] = []
            situated = 0
            for failure in unresolved:
                if _failure_name(failure) in present_names \
                        and _failure_matches(_failure_name(failure), failed):
                    found.setdefault(key, []).append(failure)
                    situated += 1
                else:
                    still.append(failure)
            log("%s : %d test(s) situé(s), %d à suivre"
                % (label, situated, len(still)))
            return still, ""

        if start == 0:
            # #9578 : le préfixe qui précède l'unité désignée. Un test rouge
            # ici n'est pas imputable à l'unité ; il est rendu sous la clé 0.
            label = "préfixe précédent (base)"
            limit = series_timeout(timeout, deadline)
            if limit is None:
                raise BudgetSpent("borne totale atteinte avant %s" % label)
            present = _present_tests(path, unresolved, worktree)
            if present:
                run = replay(path, label,
                             [_failure_name(failure) for failure in present],
                             timeout=limit,
                             **({"wall": limit} if deadline is not None else {}))
                still, error = read(label, 0, present, run)
                if error:
                    return {}, error, []
                unresolved = still
                if not unresolved:
                    return found, "", []
            else:
                log("%s : aucun module de test présent, %d à suivre"
                    % (label, len(unresolved)))
        first_unit = max(start, 1)
        for index, unit in enumerate(composition.units[first_unit - 1:],
                                     start=first_unit):
            first_run = start >= 1 and index == start
            if not first_run and guard is not None:
                guard()
            limit = series_timeout(timeout, deadline)
            if limit is None:
                raise BudgetSpent("borne totale atteinte avant le préfixe %d "
                                  "(#%d)" % (index, unit.lot))
            if not first_run:
                moved = git(path, "reset", "--hard", unit.commit, check=False)
                if moved.returncode != 0:
                    return {}, ("préfixe %d (#%d) illisible : %s"
                                % (index, unit.lot,
                                   _tail(_decode(moved.stderr), 3))), []
                git(path, "clean", "-fdq", check=False)
            label = "préfixe %d (#%d)" % (index, unit.lot)
            present = _present_tests(path, unresolved, worktree)
            if not present:
                log("%s : aucun module de test présent, %d à suivre"
                    % (label, len(unresolved)))
                continue
            run = replay(path, label,
                         [_failure_name(failure) for failure in present],
                         timeout=limit,
                         **({"wall": limit} if deadline is not None else {}))
            still, error = read(label, unit.lot, present, run)
            if error:
                return {}, error, []
            unresolved = still
            if not unresolved:
                break
        if unresolved:
            # #4221 : verts au rejeu sur tous les préfixes : instables,
            # l'appelant les consigne non concluants sans arrêter le paquet ;
            # les tests déjà situés (`found`, B1 cx2) restent retirables.
            return found, "", unresolved
        return found, "", []
    finally:
        remove_worktree(worktree, path)


def earlier_red(worktree: Path, composition: Composition,
                removals: list[Removal], *, timeout: int,
                replay=None, log=print, guard=None,
                deadline: float | None = None) -> dict[int, int]:
    """#6232 : les retraits dont le rouge vient d'une unité antérieure retirée.

    Pour chaque retrait, quelle que soit sa preuve, dans l'ordre de
    l'empilement, les tests rouges de l'unité sont rejoués sur le préfixe qui
    s'arrête à la dernière unité antérieure retirée. S'ils y sont **tous**
    rouges, le rouge précède l'unité : elle est innocente, ni retirée ni
    marquée `packet-unit-red`. Un rejeu non concluant, un retrait sans nom de
    test ou un test seulement en partie rouge garde le retrait (geste
    antérieur). Rend `{lot innocent: lot antérieur retiré}`.
    """
    positions = {unit.lot: index for index, unit in enumerate(composition.units)}
    ordered = sorted((removal for removal in removals
                      if removal.lot in positions),
                     key=lambda removal: positions[removal.lot])
    if len(ordered) < 2:
        return {}
    replay = replay or run_tests
    innocent: dict[int, int] = {}
    kept: list[Removal] = []
    path: Path | None = None
    try:
        for removal in ordered:
            earlier = kept[-1] if kept else None
            names = [name for name in removal.tests if name]
            if earlier is None or not names \
                    or len(names) != len(removal.tests):
                kept.append(removal)
                continue
            limit = series_timeout(timeout, deadline)
            if limit is None:
                kept.append(removal)
                continue
            if guard is not None:
                guard()
            commit = composition.units[positions[earlier.lot]].commit
            if path is None:
                parent = temporary_parent()
                path = Path(tempfile.mkdtemp(prefix="paquet-auto-anterieur-",
                                             dir=str(parent)))
                path.rmdir()
                added = git(worktree, "worktree", "add", "--detach", str(path),
                            commit, check=False)
                if added.returncode != 0:
                    shutil.rmtree(path, ignore_errors=True)
                    path = None
                    log("tests ciblés : préfixe antérieur impossible, retraits "
                        "gardés : %s" % _tail(_decode(added.stderr), 3))
                    return {}
            else:
                moved = git(path, "reset", "--hard", commit, check=False)
                git(path, "clean", "-fdq", check=False)
                if moved.returncode != 0:
                    kept.append(removal)
                    continue
            label = "préfixe de #%d (rouge de #%d)" % (earlier.lot, removal.lot)
            run = replay(path, label, names, timeout=limit,
                         **({"wall": limit} if deadline is not None else {}))
            failed = ({entry["test"] for entry in unittest_failures(run.output, _unusable(run))}
                      if not run.inconclusive and not run.green else set())
            if failed and all(_failure_matches(name, failed) for name in names):
                innocent[removal.lot] = earlier.lot
                log("tests unité #%d : rouge déjà présent sur le préfixe de #%d "
                    "(retirée) — unité innocente, gardée : %s"
                    % (removal.lot, earlier.lot, ", ".join(names[:5])))
            else:
                kept.append(removal)
    finally:
        if path is not None:
            remove_worktree(worktree, path)
    return innocent


def designated_removals(attribution: dict, failures: list[dict], *,
                        known_lots=None) -> tuple[list[Removal], str]:
    """Les unités désignées sans ambiguïté pour **tous** les échecs.

    Même règle que `paquet_horaire.classify` (#3801) : chaque échec est
    `probable`, sa meilleure preuve atteint `STRONG_EVIDENCE`, et une seule
    unité est à égalité à ce poids. Un seul échec non attribuable annule le
    retrait : on ne retire pas une unité sur une lecture partielle.
    `known_lots` refuse une unité qui ne fait pas partie de la composition.
    """
    if attribution.get("status") != "ok":
        return [], (str(attribution.get("why") or "")
                    or "attribution %s" % (attribution.get("status") or "absente"))
    entries = attribution.get("tests") or []
    if len(entries) != len(failures):
        return [], ("attribution incomplète (%d échec(s), %d entrée(s))"
                    % (len(failures), len(entries)))
    expected = {str(failure.get("test") or "") for failure in failures}
    seen: set[str] = set()
    by_lot: dict[int, Removal] = {}
    for entry in entries:
        name = str(entry.get("test") or "?")
        if name not in expected:
            return [], "entrée %s hors des échecs" % name
        if name in seen:
            return [], "entrée %s en double" % name
        seen.add(name)
        if entry.get("status") != "probable":
            return [], "test %s non attribuable" % name
        units = entry.get("units") or []
        top = max((int(unit.get("best") or 0) for unit in units), default=0)
        best = [unit for unit in units if int(unit.get("best") or 0) == top]
        if top < STRONG_EVIDENCE:
            return [], "test %s : preuve faible (poids %d)" % (name, top)
        if len(best) != 1:
            return [], "test %s : %d unités à égalité" % (name, len(best))
        unit = best[0]
        lot = int(unit["lot"])
        if known_lots is not None and lot not in known_lots:
            return [], "unité #%d hors de la composition" % lot
        removal = by_lot.setdefault(
            lot, Removal(lot=lot, attributed=True, proof="3801"))
        if name not in removal.tests:
            removal.tests.append(name)
        for item in unit.get("evidence") or []:
            label = " ".join((str(item.get("kind") or ""),
                              str(item.get("file") or ""))).strip()
            if label and label not in removal.evidence:
                removal.evidence.append(label)
    return list(by_lot.values()), ""


def designated_prefix(worktree: Path, composition: Composition,
                      removals: list[Removal], *, timeout: int,
                      prefix=None, log=print, guard=None,
                      deadline: float | None = None, base: str = "",
                      ) -> tuple[list[Removal], list[dict], str]:
    """#7239 : la couverture #3801 seule ne retire plus une unité innocente.

    Paquet h-20261113-11 : #7066 (unité 1) était désignée par la couverture
    pour un contrat que seul #7108 (unité 2) cassait, et #7229 (unité 3) pour
    un test rouge sous charge qui passait au rejeu. Avant un retrait #3801,
    les tests rouges sont rejoués sur le préfixe **précédent** l'unité
    désignée (la base pour la première), puis sur le préfixe de l'unité et les
    suivants (`prefix_failures(start=position - 1, base=…)`, injectable par
    `prefix`) :

    * vert au préfixe précédent et rouge dès le préfixe de l'unité : le
      retrait est confirmé, gardé tel quel (preuve #3801) ;
    * rouge dès le préfixe précédent : le test n'est pas imputable à l'unité
      (#9578, h-20261130-02) ; son retrait est abandonné, aucun
      `packet-unit-red` n'est posé et la ci-full tranche ;
    * vert au préfixe de l'unité et rouge plus loin : l'unité est innocente ;
      son retrait est abandonné et la première unité dont le préfixe le rend
      rouge est retirée à sa place (preuve `prefixes`, comme #4217) ;
    * vert sur tous les préfixes jusqu'à la tête : le test est instable
      (#4221), consigné non concluant, sans retrait.

    #7692 : un rejeu non concluant (worktree impossible, délai, run illisible)
    ne confirme pas le retrait #3801 : il n'est **pas appliqué** (canon §3, un
    non-concluant ne retient rien). L'unité reste dans la composition et la
    ci-full tranche ; le test est consigné non concluant. Les retraits d'une
    autre preuve passent inchangés. Rend `(retraits, tests instables,
    pourquoi)` ; `pourquoi` non vide signale une désignation non confirmée
    (rejeu non concluant ou rouge déjà présent avant l'unité), dont le
    retrait a été abandonné (l'appelant consigne les tests qu'il n'a pas
    confirmés).
    """
    subjects: list[Removal] = []
    untouched: list[Removal] = []
    for removal in removals:
        if removal.proof == "3801" and removal.tests and all(removal.tests):
            subjects.append(removal)
        else:
            untouched.append(removal)
    if not subjects:
        return removals, [], ""
    positions = {unit.lot: index for index, unit in enumerate(
        composition.units, start=1)}
    groups: dict[int, list[Removal]] = {}
    for removal in subjects:
        position = positions.get(removal.lot)
        if position is None:
            untouched.append(removal)
            continue
        groups.setdefault(position, []).append(removal)
    replay = prefix or prefix_failures
    confirmed: list[Removal] = []
    later: list[Removal] = []
    flaky: list[dict] = []
    why = ""
    for position in sorted(groups):
        group = groups[position]
        limit = series_timeout(timeout, deadline)
        if limit is None:
            why = ("borne totale atteinte avant le préfixe de #%d"
                   % group[0].lot)
            log("tests ciblés : rejeu du préfixe de #%d NON CONCLUANT (%s) — "
                "retrait #3801 NON appliqué (canon §3), l'unité reste"
                % (group[0].lot, why))
            continue
        if guard is not None:
            guard()
        names: list[str] = []
        for removal in group:
            for test in removal.tests:
                if test not in names:
                    names.append(test)
        bounds = ({"guard": guard} if guard is not None else {}) | (
            {"deadline": deadline} if deadline is not None else {})
        try:
            found, group_why, group_flaky = replay(
                worktree, composition,
                [{"test": name} for name in names], timeout=timeout,
                start=position - 1, base=base, log=log, **bounds)
        except BudgetSpent as spent:
            why = str(spent)
            log("tests ciblés : désignation #3801 de #%d non confirmée (%s) — "
                "retrait NON appliqué (canon §3), l'unité reste"
                % (group[0].lot, spent))
            continue
        if group_why:
            why = group_why
            log("tests ciblés : désignation #3801 de #%d non confirmée (%s) — "
                "retrait NON appliqué (canon §3), l'unité reste"
                % (group[0].lot, group_why))
            continue
        # `found` est indexé par numéro de lot, pas par position (#7239 B) :
        # comparer les positions, garder les lots dans les retraits et les
        # mentions. #9578 : la clé 0 est la base, avant toute unité.
        by_test = {_failure_name(failure): lot
                   for lot, failures in found.items() for failure in failures}
        flaky_names = {_failure_name(failure) for failure in group_flaky}
        later_by_lot: dict[int, list[str]] = {}
        for removal in group:
            keep: list[str] = []
            for test in removal.tests:
                lot = by_test.get(test)
                at = 0 if lot == 0 else (
                    positions.get(lot) if lot is not None else None)
                if at is not None and at < position:
                    # #9578 : déjà rouge au préfixe précédent (base ou unité
                    # antérieure) : aucune preuve que l'unité l'a cassé.
                    why = why or ("test %s déjà rouge au préfixe précédent"
                                  % test)
                    log("tests ciblés : #%d désignée (#3801) mais %s déjà "
                        "rouge au préfixe précédent — désignation non "
                        "confirmée (canon §3), l'unité reste"
                        % (removal.lot, test))
                elif at == position:
                    keep.append(test)
                elif at is not None and at > position:
                    later_by_lot.setdefault(lot, []).append(test)
                elif test in flaky_names:
                    flaky.append({"test": test})
                else:
                    # ni confirmé ni situé : aucune preuve, aucun retrait
                    # (canon §3) ; l'appelant le consigne non concluant.
                    why = why or ("test %s ni confirmé ni situé sur les "
                                  "préfixes" % test)
                    log("tests ciblés : #%d désignée (#3801) mais %s ni "
                        "confirmé ni situé sur les préfixes — retrait non "
                        "appliqué (canon §3), l'unité reste"
                        % (removal.lot, test))
            if keep:
                confirmed.append(Removal(
                    lot=removal.lot, tests=keep,
                    evidence=list(removal.evidence), attributed=True,
                    proof="3801"))
            for test in removal.tests:
                lot = by_test.get(test)
                at = 0 if lot == 0 else (
                    positions.get(lot) if lot is not None else None)
                if at is not None and at < position:
                    log("tests ciblés : #%d désignée (#3801) mais %s déjà "
                        "rouge au préfixe précédent — désignation non "
                        "confirmée (canon §3), l'unité reste"
                        % (removal.lot, test))
                elif at is not None and at > position:
                    log("tests ciblés : #%d désignée (#3801) mais %s rouge au "
                        "préfixe de #%d, vert au sien — unité innocente, "
                        "retrait de #%d à sa place"
                        % (removal.lot, test, lot, lot))
                elif test in flaky_names:
                    log("tests ciblés : #%d désignée (#3801) mais %s vert sur "
                        "tous les préfixes depuis le précédent (instable) — "
                        "consigné non concluant, sans retrait"
                        % (removal.lot, test))
        designated_lot = composition.units[position - 1].lot
        for lot, tests in later_by_lot.items():
            later.append(Removal(
                lot=lot, tests=tests, attributed=True, proof="prefixes",
                evidence=["préfixe base+u%d (rouge à #%d, vert au préfixe "
                          "de #%d)" % (positions[lot], lot, designated_lot)]))
    if flaky:
        names = sorted({_failure_name(failure) for failure in flaky
                        if _failure_name(failure)})
        log("tests ciblés : %d test(s) rouge(s) sur la tête mais vert(s) au "
            "rejeu des préfixes depuis le précédent (instable) : %s — "
            "consigné(s) non concluant(s), le paquet continue"
            % (len(names), ", ".join(names[:5])))
    return _merge_removals(untouched, confirmed, later), flaky, why


def _run_series(jobs: list, *, parallel: int, guard=None) -> list[TestRun]:
    """#4271 : les séries `jobs` (sans argument), leurs résultats dans l'ordre.

    En série (`parallel` <= 1), `guard` passe avant chaque série et une garde
    refusée arrête la suite. En parallèle, `guard` passe au départ de chaque
    série ; un refus (ou toute erreur d'une série) annule celles qui ne sont
    pas parties et remonte une fois les séries en cours terminées."""
    if parallel <= 1 or len(jobs) <= 1:
        out = []
        for job in jobs:
            if guard is not None:
                guard()
            out.append(job())
        return out
    stop = threading.Event()
    lock = threading.Lock()

    def start(job):
        if stop.is_set():
            return None
        try:
            if guard is not None:
                with lock:
                    guard()
            return job()
        except BaseException:
            stop.set()
            raise

    pool = ThreadPoolExecutor(max_workers=min(parallel, len(jobs)),
                              thread_name_prefix="paquet-series")
    try:
        futures = [pool.submit(start, job) for job in jobs]
        results, error = [], None
        for future in futures:
            try:
                results.append(future.result())
            except BaseException as exc:  # noqa: BLE001 - remonté après les autres
                error = error or exc
        if error is not None:
            raise error
        return results
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def _merge_removals(*groups: list[Removal]) -> list[Removal]:
    """Fusionne des retraits par lot, sans perdre tests ni preuves."""
    by_lot: dict[int, Removal] = {}
    order: list[int] = []
    for group in groups:
        for removal in group:
            current = by_lot.get(removal.lot)
            if current is None:
                current = Removal(lot=removal.lot,
                                  attributed=removal.attributed,
                                  proof=removal.proof)
                by_lot[removal.lot] = current
                order.append(removal.lot)
            for test in removal.tests:
                if test not in current.tests:
                    current.tests.append(test)
            for item in removal.evidence:
                if item not in current.evidence:
                    current.evidence.append(item)
            current.attributed = current.attributed or removal.attributed
            if removal.proof == "prefixes":
                current.proof = "prefixes"
            elif removal.proof and not current.proof:
                current.proof = removal.proof
    return [by_lot[lot] for lot in order]


def series_timeout(timeout: int, deadline: float | None) -> int | None:
    """#4463 : la borne d'une série sous l'échéance totale ; None si échue."""
    if deadline is None:
        return timeout
    left = int(deadline - time.monotonic())
    return min(timeout, left) if left > 0 else None


def series_share(timeout: int, deadline: float | None, pending: int,
                 parallel: int = 1, reserve: int = 0) -> int | None:
    """#4887 : la part d'une série dans la borne totale ; None si échue.

    h-10 : dix séries, deux créneaux, 1800 s. La première série pouvait prendre
    jusqu'à 1200 s (`packet_tests.unit_timeout_seconds`) et la deuxième le
    reste : les huit autres ne partaient jamais, et leurs rouges déterministes
    n'étaient vus qu'en CI. Ici chaque série ne reçoit que sa part des vagues
    restantes (`pending` séries pas encore parties, celle-ci comprise, divisé
    par `parallel` séries à la fois) : toutes les unités commencent avant
    l'échéance, la borne totale restant la même. `reserve` garde de quoi
    rejouer un rouge de voisin sur la base et sur les préfixes : sans elle, la
    part des séries consomme tout et le rejeu est coupé, le vrai rouge reste
    sans attribution (h-10, `test_2442`). Une part arrondie vaut au moins une
    seconde ; `timeout` reste le plafond de la série.
    """
    if deadline is None:
        return timeout
    left = int(deadline - time.monotonic())
    if left <= 0:
        return None
    width = max(1, int(parallel))
    waves = max(1, (max(1, pending) + width - 1) // width)
    usable = left - max(0, int(reserve))
    if usable <= 0:
        return None
    return max(1, min(timeout, left, usable // waves))


def direct_series_wall(timeout: int, deadline: float | None, pending: int,
                       reserve: int = 0) -> int | None:
    """#9820 : le temps mural d'une série directe, un plancher par unité.

    `pending` compte les unités encore à partir, celle-ci comprise. La série
    peut prendre tout ce qui reste après la réserve, moins `UNIT_SERIES_FLOOR_S`
    pour chacune des suivantes : les dernières unités gardent de quoi démarrer
    et produire une preuve locale (même coupée, elle est nommée) au lieu de
    sortir « non lancée » sur la borne totale. Le dernier à partir garde tout le
    temps restant. Le plancher ne dépasse jamais la part disponible : sur une
    borne déjà presque épuisée, chaque unité reçoit au moins une seconde (la
    borne peut alors être dépassée de quelques secondes, jamais d'un plancher
    entier). `timeout` reste le plafond de la série.
    """
    if deadline is None:
        return None
    left = int(deadline - time.monotonic())
    usable = left - max(0, int(reserve))
    if usable <= 0:
        return None
    pending = max(1, int(pending))
    floor = min(UNIT_SERIES_FLOOR_S, max(1, int(timeout)),
                max(1, usable // pending))
    return max(1, min(timeout, usable - floor * (pending - 1)))


def contention_witness(*, contracts_in_flight: bool = False,
                       runner=subprocess.run) -> str:
    """#10657 : l'état de l'hôte au départ d'une série directe, en une ligne.

    Les créneaux `ameesh heavy` occupés et la charge par cœur disent si la
    série a attendu son créneau ou partagé ses cœurs ; un relevé illisible
    est dit tel, jamais tu. `contracts_in_flight` : la passe de contrats
    déportée tourne en même temps."""
    parts = []
    wrapper = shutil.which("ameesh")
    slots = "créneaux heavy illisibles"
    if wrapper:
        try:
            proc = runner([wrapper, "heavy", "--status", "--json"],
                          capture_output=True, text=True, timeout=10)
            status = json.loads(proc.stdout or "{}")
            rows = status.get("slots") or []
            slots = "créneaux heavy %d/%d occupés" % (
                sum(1 for row in rows if row.get("busy")),
                int(status.get("limit") or len(rows)))
        except (OSError, ValueError, AttributeError, TypeError,
                subprocess.SubprocessError):
            pass
    parts.append(slots)
    try:
        parts.append("charge %.2f par cœur"
                     % (os.getloadavg()[0] / max(1, os.cpu_count() or 1)))
    except OSError:
        parts.append("charge illisible")
    if contracts_in_flight:
        parts.append("contrats déportés en vol")
    return ", ".join(parts)


def budget_spent(label: str, modules: list[str], *,
                 budget: float | None = None) -> TestRun:
    """#4463/#7950 : une série qui ne part plus, l'échéance totale passée (§3).

    Elle est dite **non lancée**, avec la durée de la borne quand elle est
    connue : un None ne se lit plus comme un module joué (« code de retour
    None ») mais comme une série qui n'a jamais démarré (#7950).
    """
    spent = " (%d s de budget)" % int(budget) if budget else ""
    reason = "délai global de la série atteint" + spent
    return TestRun(label=label, modules=list(modules), returncode=None,
                   output="borne totale des tests par unité atteinte : série "
                          "non jouée (#4463)" + spent, seconds=0.0,
                   timed_out=True, direct=list(modules), not_started=reason)


def _consign_flaky(red: list[tuple[TestRun, list[dict]]],
                   runs: list[TestRun], names: list[str], *,
                   base: bool = False,
                   kinds: dict | None = None) -> list[tuple[TestRun, list[dict]]]:
    """#4221/#7239 : consigne des tests verts au rejeu comme non concluants.

    Retire de `red` les échecs dont le nom est dans `names` : une série qui ne
    garde aucun rouge devient non concluante (`flaky_tests`), une série mixte
    est scindée en un rouge réel et une série instable consignée à part. Rend
    `red` sans ces échecs ; `runs` porte les séries non concluantes.

    #8262 : `base=True` consigne de même des rouges de la base (`base_red`),
    avec leur classe d'échec (`kinds` → `base_kinds`).
    """
    flaky_names = set(names)
    field_name = "base_red" if base else "flaky_tests"
    kept: list[tuple[TestRun, list[dict]]] = []
    for run, found in red:
        names_here = sorted({_failure_name(failure) for failure in found
                             if _failure_name(failure) in flaky_names})
        left = [failure for failure in found
                if _failure_name(failure) not in flaky_names]
        if len(left) == len(found):
            kept.append((run, found))
            continue
        if left:
            # des rouges réels restent dans la même série : la série reste
            # rouge, l'instable est consigné à part.
            kept.append((run, left))
            runs.append(TestRun(
                label="%s (%s)" % (run.label,
                                   "rouge de la base" if base else "instable"),
                modules=sorted({"tests." + str(failure.get("module"))
                                for failure in found
                                if failure.get("module")
                                and _failure_name(failure) in names_here}),
                returncode=1,
                output=("tests rouges sur la tête et sur la base du paquet, "
                        "même classe d'échec : %s" if base else
                        "tests rouges sur la tête mais verts sur tous les "
                        "préfixes : %s") % ", ".join(names_here),
                seconds=0.0, log_path=run.log_path,
                base_kinds={name: (kinds or {}).get(name, "")
                            for name in names_here} if base else {},
                **{field_name: names_here}))
        else:
            setattr(run, field_name, names_here)
            if base:
                run.base_kinds = {name: (kinds or {}).get(name, "")
                                  for name in names_here}
    return kept


def _owned_base_red(worktree: Path, red: list[tuple[TestRun, list[dict]]],
                    pending: list, contract: TestRun, *, base_sha: str,
                    skip: set[str], timeout: int, deadline: float | None,
                    guard, log, on_base) -> dict[str, str]:
    """#8262 : les rouges propres/de contrat aussi rouges sur la base.

    Les rouges de voisins ont déjà leur rejeu de base (#4025) et sont exclus,
    comme les rouges consignés non attribués (`skip`) et les identités
    opaques d'un lanceur déclaré (`FlowTestRun`, sans rejeu `unittest`).
    Rend `{test: classe}` des rouges sur la tête **et** sur la base avec la
    même classe d'échec ; {} si le rejeu n'est pas concluant (canon §3 : rien
    n'est classé, le geste antérieur s'applique).
    """
    neighbors = {id(run): neighbor
                 for _unit, run, _found, _proper, _mine, neighbor in pending}
    head_kinds: dict[str, str] = {}
    for run, found in red:
        if isinstance(run, FlowTestRun):
            continue
        kinds = failure_kinds(run.output, _unusable(run))
        neighbor = neighbors.get(id(run), set()) if run is not contract else set()
        for failure in found:
            name, module = _failure_name(failure), failure.get("module")
            if not name or not module or name in skip or module in neighbor:
                continue
            if name in kinds:
                head_kinds.setdefault(name, kinds[name])
    if not head_kinds or not base_sha:
        return {}
    if guard is not None:
        guard()
    limit = series_timeout(timeout, deadline)
    if limit is not None and deadline is not None:
        # même partage que le rejeu des voisins (#4887) : la moitié du temps
        # restant, le reste aux préfixes qui attribuent ce qui reste rouge.
        left = max(1, int(deadline - time.monotonic()))
        limit = min(limit, max(30, left // 2))
    walled = {"wall": limit} if deadline is not None and limit else {}
    modules = sorted({"tests." + str(TEST_MODULE_RE.search(name).group(1))
                      for name in head_kinds if TEST_MODULE_RE.search(name)})
    at_base = (None if limit is None else
               on_base(worktree, base_sha, modules, timeout=limit, **walled))
    if at_base is None or not isinstance(at_base, dict):
        # un ensemble de noms sans classe d'échec ne prouve pas le même rouge
        log("tests ciblés : rejeu sur la base %s des rouges propres/de "
            "contrat non concluant — attribution inchangée"
            % (base_sha[:12] or "?"))
        return {}
    same = {name: kind for name, kind in sorted(head_kinds.items())
            if at_base.get(name) == kind}
    other = sorted(name for name, kind in head_kinds.items()
                   if name in at_base and at_base[name] != kind)
    if other:
        log("tests ciblés : %d test(s) rouge(s) sur la base avec une autre "
            "classe d'échec (non concluant pour la base, attribution "
            "inchangée) : %s" % (len(other), ", ".join(other[:5])))
    log("tests ciblés : rouges propres/de contrat rejoués sur la base %s : "
        "%d sur %d aussi rouge(s), même classe d'échec"
        % (base_sha[:12], len(same), len(head_kinds)))
    return same


def check_local_tests(worktree: Path, composition: Composition, *,
                      timeout: int, log=print,
                      attribute=None, base_sha: str = "",
                      select=None, on_base=None, guard=None,
                      prefix=None, earlier=None, confirm=None,
                      parallel: int = DEFAULT_PARALLEL,
                      deadline: float | None = None,
                      contract_report: ContractPass | None = None,
                      contract_pending=None,
                      legacy_contracts: bool = False,
                      unit_tree=None, owned_on_base=None,
                      series_cache: SeriesCache | None = None,
                      deadline_clock: PassDeadline | None = None,
                      ) -> tuple[list[TestRun], list[int], list[Removal]]:
    """Exécute les modules des unités puis les contrats.

    Rend `(exécutions, unités fautives, retraits)`. Une unité est fautive
    quand un test ciblé la désigne :
    * pour un rouge de module **voisin**, par le rejeu du test sur les
      préfixes de l'empilement (`prefix_failures`, injectable par `prefix`) :
      la première unité où il apparaît est retirée (#4217) ;
    * pour les rouges propres et les contrats, par attribution #3801
      (`packet_red`) quand **chaque** échec est attribué sans ambiguïté à une
      seule unité avec une preuve forte (#3931) ;
    * sinon par le geste antérieur : le module propre de l'unité a rougi, et un
      contrat rouge non attribuable arrête.

    Un rouge de voisin que les préfixes ne permettent pas de situer lève
    `AttributionUnreadable` : aucun retrait automatique, le pilote est
    prévenu et un agent lit. Un test rouge sur la tête mais **vert sur tous
    les préfixes** est instable (#4221) : consigné non concluant dans `runs`
    (`flaky_tests`), sans retrait, et le paquet continue. Un résultat non
    concluant (délai, base absente, psql/psycopg indisponible, rc inattendu)
    est **consigné** dans `runs` et ne retire aucune unité : le canon §3 veut
    qu'il ne retienne ni paquet ni release ; la ci-full tranche.
    `attribute` est injectable pour les témoins (`attribute_composition`).

    #6232 : un retrait dont les tests rouges le sont déjà sur le préfixe d'une
    unité antérieure retirée est abandonné (`earlier_red`, injectable par
    `earlier`) : l'unité innocente n'est pas retirée avec la fautive.

    #7239 : avant un retrait #3801, ses tests rouges sont rejoués sur le
    préfixe **précédent** l'unité désignée, puis sur le sien et au-delà
    (`designated_prefix`, injectable par `confirm`). Vert avant et rouge dès
    son préfixe = retrait confirmé ; rouge dès le préfixe précédent = test
    non imputable à l'unité (#9578), aucun `packet-unit-red` ; préfixe de
    l'unité vert = unité innocente (le premier préfixe rouge suivant est
    retiré à sa place) ; vert partout = instable consigné (#4221). #7692 :
    un rejeu non concluant ne confirme pas le retrait — il n'est pas appliqué
    (canon §3), l'unité reste et le test est consigné non concluant ; la
    ci-full tranche.

    #4025 : la série d'une unité peut jouer ses modules voisins
    (`neighbor_modules`, injectable par `select`). #11540 : ce n'est plus le
    défaut — sans `select`, la série locale ne joue que les modules directs
    de l'unité (`unit_test_candidates`), ce qui conclut dans la borne. Dans
    le geste antérieur, un rouge d'un module `carte` ne désigne l'unité que
    si aucune autre ne l'a sélectionné ; un rouge partagé reste à
    l'attribution et à la ci-full. Un rouge de module voisin aussi rouge sur
    la base (`base_failures`, injectable par `on_base`) ne compte pas :
    environnement ou préexistant.

    #8262 : un rouge **propre** ou de **contrat** est rejoué de même sur la
    base exacte du paquet avant tout retrait (`base_failure_kinds`,
    injectable par `owned_on_base`). Rouge aussi sur la base, même test et
    même classe d'échec (`FAIL`/`ERROR`) : rouge de la base, défaut du test
    (canon §3), consigné non concluant (`base_red`), sans retrait ni arrêt.
    Classe différente, rejeu coupé ou non concluant : rien n'est classé, le
    geste antérieur s'applique (h-09/h-10 du 24/11 : test_7652, rouge sur
    main, imputé aux unités).

    #7740 : chaque série d'unité est jouée sur son **préfixe composé**
    (`unit.commit`, l'empilement jusqu'à elle), dans un worktree détaché
    (`unit_tree`, injectable), et non sur la tête finale : un conflit de sens
    avec une unité antérieure est vu à l'unité qui le crée. La série reçoit
    `timeout` et non une part de `deadline` ; `deadline` ne la coupe qu'en
    temps mural, à la borne totale. Avec `select` explicite, les témoins
    globaux de l'empreinte (`footprint_witnesses` : migration, stockage,
    alertes de pause) rejoignent ses modules ; #11540 ne les ajoute plus par
    défaut. Une série sans module, ou dont le préfixe est indisponible, est
    un non-concluant nommé, jamais un vert.

    #4271 : avec `parallel` > 1, les séries des unités et celle des contrats
    sont indépendantes et jouées en même temps (au plus `parallel`), chacune
    dans un créneau `ameesh heavy` de l'hôte ; leurs résultats sont lus dans
    l'ordre des unités, comme en série. `guard` est relu avant chaque série.

    #4463 : `deadline` (horloge monotone) borne la durée totale : chaque série
    est bornée au temps restant ; une série qui n'est pas partie à l'échéance
    est non concluante sans être jouée. L'attente d'un créneau `ameesh heavy`
    ne consomme pas le temps mural de la série (#11540 : `run_tests` arme
    `run_walled` sur `--ready-file`, écrit dès que le créneau est tenu), mais
    l'échéance absolue borne cette attente : sans créneau (ou sans `start` du
    guest) à l'échéance, la série est arrêtée et dite non lancée
    (`not_started`), au plus `WALL_GRACE_S` après. #7195 :
    pour une série `heavy`, cette attente ne consomme pas non plus sa borne
    d'exécution (`timeout`, passée à `ameesh heavy --max-duration`). #7740 :
    la série directe n'a pas de part
    de `deadline` ; `timeout` borne son exécution et le temps restant son
    temps mural. #9820 : ce temps mural laisse `UNIT_SERIES_FLOOR_S` à chaque
    unité encore à partir (`direct_series_wall`), pour qu'aucune ne sorte
    « non lancée » parce que les premières ont tout consommé.

    #10223 : `series_cache` rend un vert d'une série dont la portée de test
    (`series_scope_digest`) et les entrées d'exécution n'ont pas changé ; la
    série n'est alors ni relancée ni comptée dans le plancher de borne. Un
    cache absent, une portée illisible ou un vert incomplet font rejouer la
    série, jamais l'inverse.

    #10657 : `contract_pending` (un `Future` de `ContractPass`) est la passe
    de contrats déportée lancée avec les séries ; elle est attendue après
    elles et lue comme `contract_report`.

    #11555 : la préparation d'une série déportée (checkout, cache de
    dépendances, hook before) sort de la borne de la passe. `deadline_clock`
    (`PassDeadline`, partagée avec `compose_packet`) est mise en pause pendant
    la préparation (union des préparations concurrentes) et toutes les
    lectures de l'échéance — séries suivantes, contrats, rejeux — consultent
    sa valeur courante (`current()`), pas la deadline initiale expirée.
    """
    contract_run = None
    if contract_report is not None:
        verify_contract_scope(worktree, contract_report)
        contract_run = contract_report.run
    if deadline_clock is None and deadline is not None:
        deadline_clock = PassDeadline(deadline)
    if deadline_clock is not None:
        deadline = deadline_clock.current()

    def current_deadline() -> float | None:
        return (deadline_clock.current() if deadline_clock is not None
                else deadline)

    runs: list[TestRun] = []
    red: list[tuple[TestRun, list[dict]]] = []
    own: dict[int, list[dict]] = {}
    # #11540 : la passe locale ne joue par défaut que les modules directs des
    # unités ; voisins et témoins d'empreinte (`neighbor_modules`,
    # `footprint_witnesses`) ne s'ajoutent que sur demande explicite
    # (`select`), pour les témoins et l'ancien geste. h-10 : 162 modules dont
    # 1 seul conclu.
    if select is not None:
        neighbors, composition.selection = select(worktree, composition, base_sha)
    else:
        neighbors, composition.selection = {}, ""
    shared: dict[str, int] = {}
    for rows in neighbors.values():
        for module in {row["module"] for row in rows}:
            shared[module] = shared.get(module, 0) + 1
    if composition.selection:
        log("tests voisins : %s" % composition.selection)
    # #4298 : sans `ameesh` dans le PATH, ni créneau ni schéma isolé : des
    # séries simultanées partageraient la base ; repli en série, dit au journal
    if parallel > 1 and shutil.which("ameesh") is None:
        log("tests ciblés : `ameesh` absent du PATH, pas de créneau `ameesh "
            "heavy` : séries jouées l'une après l'autre (au lieu de %d à la "
            "fois)" % parallel)
        parallel = 1
    # le créneau de l'hôte n'est demandé qu'en parallèle : la série reste le
    # geste antérieur, à l'identique
    slots = {"heavy": True} if parallel > 1 else {}
    factory = unit_tree or unit_prefix_worktree
    planned: list[tuple[Unit, list[str], list[dict], list[str], Path,
                        Path | None, TestRun | None, TestRun | None,
                        str | None]] = []
    # #11831 : appelants laissés au gel, par lot (manifeste)
    callers_over: dict[int, int] = {}
    prefixes: list[Path] = []
    local = local_commits(worktree)
    try:
        for unit in composition.units:
            prefix_path: Path | None = None
            error_run: TestRun | None = None
            base_tree = worktree
            proper: list[str] = []
            added: list[dict] = []
            if unit.commit in local:
                paths = unit_delta_paths(worktree, unit)
                proper_candidates = unit_test_candidates(worktree, unit, paths)
                witness_rows = (footprint_witnesses(worktree, unit, paths=paths)
                                if select is not None else [])
                # #11831 : les appelants des fonctions changées, toujours
                caller_rows, callers_over[unit.lot] = unit_callers(
                    worktree, unit, exclude=proper_candidates)
                rows = neighbors.get(unit.lot, [])
                if proper_candidates or rows or witness_rows or caller_rows:
                    try:
                        prefix_path = factory(worktree, unit.commit, unit.lot)
                        prefixes.append(prefix_path)
                        base_tree = prefix_path
                    except PaquetAutoError as exc:
                        log("tests unité #%d : préfixe composé %s indisponible "
                            "(%s) : série non concluante"
                            % (unit.lot, unit.commit[:12], exc))
                        error_run = TestRun(
                            "unité #%d" % unit.lot, [], None,
                            "préfixe composé %s indisponible : %s"
                            % (unit.commit[:12], exc), 0.0, timed_out=True)
                if prefix_path is not None:
                    # Un chemin supprimé par l'unité reste dans le delta : il
                    # n'existe pas sur son préfixe et n'est donc pas joué.
                    proper = [module for module in proper_candidates
                              if (prefix_path
                                  / (module.replace(".", "/") + ".py")).is_file()]
                    proper = _dedupe_modules(prefix_path, proper)
                    for row in caller_rows + rows + witness_rows:
                        if row["module"] in proper:
                            continue
                        path = prefix_path / (row["module"].replace(".", "/")
                                              + ".py")
                        if not path.is_file():
                            continue
                        if all(row["module"] != done["module"] for done in added):
                            added.append(row)
                elif error_run is None:
                    # Aucun module direct à jouer : le préfixe n'est pas créé.
                    proper, added = [], []
            else:
                # Un SHA de composition factice (banc, témoin) n'a pas de
                # préfixe : la série reste sur l'arbre composé, comme avant.
                log("tests unité #%d : préfixe %s introuvable, série sur "
                    "l'arbre composé (banc)" % (unit.lot, unit.commit[:12]))
                proper = unit_test_modules(worktree, unit)
                for row in neighbors.get(unit.lot, []):
                    if row["module"] in proper:
                        continue
                    if all(row["module"] != done["module"] for done in added):
                        added.append(row)
            # #11831 : les appelants d'abord, puis les tests propres et le reste
            modules = ([row["module"] for row in added
                        if row["reason"] == "appelant"] + proper
                       + [row["module"] for row in added
                          if row["reason"] != "appelant"])
            if not modules:
                # #7740 : 0 module joué n'est jamais une inclusion verte.
                log("tests unité #%d : aucun module direct sélectionné (non "
                    "concluant, canon §3)" % unit.lot)
                error_run = error_run or TestRun(
                    "unité #%d" % unit.lot, [], None,
                    "aucun module direct sélectionné : non concluant (#7740)",
                    0.0, timed_out=True)
            if added:
                log("tests unité #%d : %d module(s) voisin(s)/témoin(s) : %s"
                    % (unit.lot, len(added),
                       ", ".join("%s (%s)" % (row["module"], row["reason"])
                                 for row in added)))
            # #10223 : un vert de la même portée (même contenu des modules,
            # imports, support, migrations et configuration) n'est pas rejoué.
            # La portée se lit sur le préfixe composé ; un préfixe factice de
            # banc ou une portée illisible laissent la série se jouer.
            cached: TestRun | None = None
            scope: str | None = None
            if series_cache is not None and prefix_path is not None \
                    and modules and error_run is None:
                scope = series_scope_digest(prefix_path, modules)
                entry = (series_cache.get(scope, modules)
                         if scope is not None else None)
                if entry is not None:
                    cached = TestRun(
                        "unité #%d" % unit.lot, list(modules), 0,
                        str(entry.get("output") or ""), 0.0)
                    cached.reused = "%s/%s" % (
                        (scope or "")[:12], entry.get("host") or "?")
                    age = max(0.0, time.time() - float(entry.get("at") or 0))
                    log("tests unité #%d : série RÉUTILISÉE (portée %s "
                        "inchangée, %d test(s) verts, jouée il y a %s sur %s, "
                        "%s) : %.0f s économisées"
                        % (unit.lot, (scope or "")[:12], cached.tests,
                           ("%d s" % age) if age < 120 else ("%d min" % (age // 60)),
                           entry.get("host") or "?",
                           entry.get("executor") or "local",
                           float(entry.get("seconds") or 0.0)))
                    # Le préfixe n'a servi qu'à lire la portée.
                    remove_worktree(worktree, prefix_path)
                    prefixes.remove(prefix_path)
                    prefix_path = None
                    base_tree = worktree
            planned.append((unit, proper, added, modules, base_tree,
                            prefix_path, error_run, cached, scope))
    except BaseException:
        for path in prefixes:
            remove_worktree(worktree, path)
        raise

    def bounded(label: str, modules: list[str], *, tree: Path | None = None,
                direct: bool = False, pending: int = 1) -> TestRun:
        if direct:
            # #7740 : la série directe ne prend pas une part de la borne
            # totale (c'est cette part qui la coupait avant d'avoir joué) ;
            # elle est bornée par `--tests-timeout`, et par le temps restant
            # de la borne totale en temps mural. Une série non partie ou
            # coupée reste non concluante, nommée.
            # #7888 : ce temps mural s'arrête avant la réserve #4887. Sans
            # elle, les séries couraient jusqu'à la borne, le rejeu #3801 d'un
            # contrat rouge (h-20261119-12 : test_cluster, #7865) n'avait plus
            # une seconde, restait non concluant (#7692) et le rouge connu
            # partait en CI.
            # #9820 : il laisse aussi un plancher par unité encore à partir,
            # sinon les premières séries consommaient tout et les dernières ne
            # démarraient jamais (h-20261204-14).
            limit = timeout
            walled = {}
            now_deadline = current_deadline()
            if now_deadline is not None:
                wall = direct_series_wall(timeout, now_deadline, pending, reserve)
                if wall is None:
                    log("tests %s : borne totale atteinte, série non jouée "
                        "(non concluant)" % label)
                    return budget_spent(label, modules)
                walled = {"wall": wall}
                if slots:
                    walled["deadline"] = now_deadline
            log("tests %s : série directe sur son préfixe composé, borne %d s%s"
                % (label, limit,
                   (" (temps mural %d s, %d unité(s) encore à partir, "
                    "plancher %d s)" % (walled["wall"], pending,
                                        UNIT_SERIES_FLOOR_S))
                   if walled else ""))
            # #10657 : témoin de contention, dit avec le motif d'une coupure
            witness = contention_witness(
                contracts_in_flight=contract_pending is not None
                and not contract_pending.done())
            log("tests %s : au départ, %s (#10657)" % (label, witness))
            with _prepare_clock(deadline_clock):
                run = run_tests(tree or worktree, label, modules, timeout=limit,
                                **slots, **walled)
            run.direct = list(modules)
            run.contention = witness
            return run
        limit, here = next_share()
        if limit is None:
            log("tests %s : borne totale atteinte, série non jouée (non "
                "concluant)" % label)
            return budget_spent(label, modules)
        now_deadline = current_deadline()
        if now_deadline is not None:
            log("tests %s : part de %d s sur la borne totale (%d série(s) à "
                "partir, %d à la fois)" % (label, limit, here,
                                           max(1, parallel)))
        # #4463 : l'attente du créneau compte dans l'échéance totale mais,
        # #7195, pas dans la part d'exécution d'une série `heavy` : une série
        # qui attend longtemps son créneau garde sa part pour jouer ses
        # tests, la borne restant le temps restant jusqu'à l'échéance.
        walled = {}
        if now_deadline is not None:
            wall = (max(1, int(now_deadline - time.monotonic()))
                    if slots else limit)
            walled = {"wall": wall}
            if slots:
                walled["deadline"] = now_deadline
        with _prepare_clock(deadline_clock):
            run = run_tests(worktree, label, modules, timeout=limit,
                            **slots, **walled)
        run.direct = list(modules)
        return run

    def unit_job(label: str, modules: list[str], tree: Path,
                 error: TestRun | None, pending: int,
                 cached: TestRun | None = None):
        if cached is not None:
            return lambda: cached
        if error is not None:
            return lambda: error
        return lambda: bounded(label, modules, tree=tree, direct=True,
                               pending=pending)

    def contract_job():
        now_deadline = current_deadline()
        remaining = (max(0.1, now_deadline - time.monotonic())
                     if now_deadline is not None else GIT_TIMEOUT)
        try:
            modules = contract_modules(worktree, base="" if legacy_contracts else base_sha, timeout=remaining)
        except PaquetAutoError as exc:
            # Unavailable planning is not a negative test. CI still runs the
            # full suite; this pass records no qualification of the contracts.
            log("tests contrats : plan indisponible (non concluant) : %s" % exc)
            return TestRun("contrats", [], None, "plan indisponible : %s" % exc,
                           0.0, timed_out=True)
        if _TOOLING.declared:
            # #6274 : identités opaques, jamais `unittest` ; même borne.
            now_deadline = current_deadline()
            limit = series_timeout(timeout, now_deadline)
            if limit is None:
                return budget_spent("contrats", modules)
            return run_declared_contracts(worktree, modules,
                                          end=time.monotonic() + limit,
                                          tooling=_TOOLING)
        return bounded("contrats", modules)

    # #9820 : chaque série directe sait combien d'unités restent à partir
    # (elle comprise) pour leur laisser un plancher ; les unités sans module
    # (error_run) ne consomment pas de borne et ne comptent pas. #10223 : une
    # série rendue par le cache ne consomme pas de borne non plus.
    runnable = [index for index, item in enumerate(planned)
                if item[6] is None and item[7] is None]
    pending_by_index = {index: len(runnable) - position
                        for position, index in enumerate(runnable)}
    jobs = [unit_job("unité #%d" % unit.lot, modules, tree, error,
                     pending_by_index.get(index, 1), cached)
            for index, (unit, _proper, _added, modules, tree, _prefix, error,
                        cached, _scope)
            in enumerate(planned)]
    if contract_run is None and contract_pending is None:
        jobs.append(contract_job)
    # #4887 : la part de chaque série est calculée au départ, pas à la
    # composition : une série qui finit tôt rend sa part aux suivantes. Une
    # réserve reste pour le rejeu d'un rouge de voisin (base, préfixes), sans
    # quoi la part des séries le coupe et le vrai rouge n'est pas attribué.
    remaining = {"left": 1 if contract_run is None and contract_pending is None
                 else 0}
    remaining_lock = threading.Lock()
    reserve = 0
    initial_deadline = current_deadline()
    if initial_deadline is not None:
        total = max(0, int(initial_deadline - time.monotonic()))
        reserve = min(300, max(30, total // 5))
        log("tests ciblés : réserve de %d s sur la borne totale pour les "
            "rejeux base/préfixes (#4887)" % reserve)

    def next_share() -> tuple[int | None, int]:
        with remaining_lock:
            here = max(1, remaining["left"])
            remaining["left"] = max(0, remaining["left"] - 1)
        return (series_share(timeout, current_deadline(), here, parallel,
                             reserve), here)

    if slots:
        log("tests ciblés : %d série(s) directe(s) sur leur préfixe, %d à la "
            "fois, créneaux `ameesh heavy`, borne %d s par série (#7740)"
            % (len(planned), min(parallel, max(1, len(jobs))), timeout))
    try:
        results = _run_series(jobs, parallel=parallel, guard=guard)
    finally:
        for path in prefixes:
            remove_worktree(worktree, path)
    if contract_pending is not None:
        contract_report = contract_pending.result()
        verify_contract_scope(worktree, contract_report)
        contract_run = contract_report.run
    contract = results.pop() if contract_run is None else contract_run
    pending: list[tuple[Unit, TestRun, list[dict], set[str], set[str],
                        set[str]]] = []
    for (unit, proper, added, modules, _tree, _prefix, _error, cached,
         scope), run in zip(planned, results):
        run.added = added
        run.direct = list(modules)
        run.callers_over = callers_over.get(unit.lot, 0)
        runs.append(run)
        # #10223 : le vert tout juste joué entre au cache, à sa portée ; une
        # série rendue par le cache n'y est pas réécrite.
        if cached is None and series_cache is not None and scope:
            series_cache.put(scope, modules, run)
        if run.inconclusive:
            log("tests unité #%d : NON CONCLUANT (%s) — consigné, le paquet "
                "continue" % (unit.lot, run.motive()))
            continue
        if not run.green:
            found = unittest_failures(run.output, _unusable(run))
            proper_names = {module.split(".", 1)[1] for module in proper}
            mine = set(proper_names)
            # #7740 : un témoin d'empreinte (migration, stockage, alertes de
            # pause) est une preuve du lot lui-même, pas un voisin de la
            # carte : son rouge s'attribue au lot, sans rejeu de base.
            # #11831 : un appelant d'une fonction que l'unité change aussi ;
            # il passe par le rejeu de base #8262 avant tout retrait.
            neighbor = {row["module"].split(".", 1)[1] for row in added
                        if row["reason"] not in OWNED_REASONS}
            mine |= {row["module"].split(".", 1)[1] for row in added
                     if row["reason"] != "carte" or shared.get(row["module"]) == 1}
            pending.append((unit, run, found, proper_names, mine, neighbor))
            log("tests unité #%d : ROUGE (%d modules) — modules : %s%s\n%s"
                % (unit.lot, len(modules), ", ".join(modules),
                   (" — journal local : " + run.log_path) if run.log_path else "",
                   _tail(run.output)))
        else:
            log("tests unité #%d : vert (%d modules, %d tests)"
                % (unit.lot, len(modules), run.tests))
    neighbor_red = sorted({"tests." + failure["module"]
                           for _unit, _run, found, _proper, _mine, neighbor
                           in pending
                           for failure in found
                           if failure.get("module") in neighbor})
    at_base: set[str] | None = set()
    if neighbor_red:
        if guard is not None:
            guard()
        now_deadline = current_deadline()
        limit = series_timeout(timeout, now_deadline)
        if limit is not None and now_deadline is not None:
            # #4887 : garder la moitié du temps restant au rejeu des préfixes,
            # qui attribue le rouge ; un rejeu de base coupé reste non concluant
            # et le rouge est conservé (voir plus bas).
            left = max(1, int(now_deadline - time.monotonic()))
            limit = min(limit, max(30, left // 2))
        walled = {"wall": limit} if now_deadline is not None and limit else {}
        if limit is None:
            at_base = None
        else:
            with _prepare_clock(deadline_clock):
                at_base = (on_base or base_failures)(
                    worktree, base_sha, neighbor_red, timeout=limit, **walled)
        log("tests voisins rouges rejoués sur la base %s : %s"
            % (base_sha[:12] or "?", "non concluant" if at_base is None
               else "%d rouge(s) aussi sur la base" % len(at_base)))
    neighbor_tests: dict[str, dict] = {}
    owned_by_lot: dict[int, list[dict]] = {}
    unparsed_lots: set[int] = set()
    unattributed: set[str] = set()
    for unit, run, found, _proper, mine, neighbor in pending:
        kept = []
        unread: list[dict] = []
        for failure in found:
            if failure.get("module") in neighbor:
                if at_base is None:
                    # #4887 (auditeur B) : sans rejeu de base concluant, le
                    # préfixe 1 ne peut pas distinguer un rouge préexistant
                    # d'un rouge de u1 ; on conserve le rouge mais on ne
                    # l'attribue pas (la ci-full tranche).
                    kept.append(failure)
                    unread.append(failure)
                    continue
                if failure["test"] in at_base:
                    continue
            kept.append(failure)
        owned = [failure for failure in kept
                 if failure.get("module") not in neighbor
                 and (not failure.get("module") or failure["module"] in mine)]
        owned_by_lot[unit.lot] = owned
        if not found:
            unparsed_lots.add(unit.lot)
        for failure in kept:
            if failure.get("module") in neighbor and not unread:
                neighbor_tests.setdefault(_failure_name(failure), failure)
        if unread:
            names = sorted({_failure_name(failure) for failure in unread
                            if _failure_name(failure)})
            run.unattributed = names
            unattributed.update(names)
            log("tests unité #%d : %d rouge(s) de voisin conservé(s), rejeu de "
                "base non concluant — non attribué(s), la ci-full tranche : %s"
                % (unit.lot, len(names), ", ".join(names[:5])))
        if kept or not found:
            red.append((run, kept))
        else:
            run.ignored_red = True
            log("tests unité #%d : rouge des seuls voisins, aussi rouge(s) sur "
                "la base — sans effet" % unit.lot)
    own_names = {_failure_name(failure) for failures in owned_by_lot.values()
                 for failure in failures}
    prefix_names = {name for name in neighbor_tests
                    if name and name not in own_names}
    prefix_red = [neighbor_tests[name] for name in neighbor_tests
                  if name in prefix_names]
    for lot, owned in owned_by_lot.items():
        # #4221 (P3) : `prefix_names` exclut déjà `own_names`, donc aucun
        # échec propre ne peut y figurer ; le filtre `remaining_own` était mort.
        if owned or lot in unparsed_lots:
            own[lot] = owned
    modules = contract.modules
    runs.append(contract)
    contract_red = False
    if contract.inconclusive:
        log("tests contrats : NON CONCLUANT (%s) — consigné, le paquet "
            "continue" % contract.motive())
    elif not contract.green:
        contract_red = True
        red.append((contract, [{"test": name, "module": ""}
                               for name in contract.failed_tests]
                    if isinstance(contract, FlowTestRun)
                    else unittest_failures(contract.output, _unusable(contract))))
        log("tests contrats : ROUGE (%d modules)\n%s"
            % (len(modules), _tail(contract.output)))
    else:
        log("tests contrats : vert (%d modules, %d tests)"
            % (len(modules), contract.tests))
    with _prepare_clock(deadline_clock):
        base_red = _owned_base_red(
            worktree, red, pending, contract, base_sha=base_sha,
            skip=unattributed, timeout=timeout, deadline=current_deadline(),
            guard=guard, log=log, on_base=owned_on_base or base_failure_kinds)
    if base_red:
        log("tests ciblés : %d rouge(s) propre(s)/de contrat aussi rouge(s) "
            "sur la base %s, même classe d'échec : rouge(s) de la base, "
            "consigné(s) non concluant(s) (canon §3), aucun retrait : %s"
            % (len(base_red), base_sha[:12], ", ".join(sorted(base_red)[:5])))
        red = _consign_flaky(red, runs, sorted(base_red), base=True,
                             kinds=base_red)
        gone = set(base_red)
        own = {lot: [failure for failure in found
                     if _failure_name(failure) not in gone]
               for lot, found in own.items()}
        own = {lot: found for lot, found in own.items()
               if found or lot in unparsed_lots}
        contract_left = [found for run, found in red if run is contract]
        contract_red = bool(contract_left and contract_left[0])
    if not red:
        return runs, [], []
    failures: list[dict] = []
    seen_failures: set[str] = set()
    for _run, found in red:
        for failure in found:
            name = str(failure.get("test") or "")
            if name and name in seen_failures:
                continue
            if name:
                seen_failures.add(name)
            failures.append(failure)
    why = ""
    removals: list[Removal] = []
    if prefix_red:
        if not all(found for _run, found in red):
            raise AttributionUnreadable(
                "un rouge sans nom de test ne peut pas être situé sur les "
                "préfixes",
                tests=[_failure_name(failure) for failure in prefix_red])
        if guard is not None:
            guard()
        log("tests voisins : rejeu du rouge sur les préfixes de l'empilement "
            "(%d test(s), %d unité(s))"
            % (len(prefix_red), len(composition.units)))
        now_deadline = current_deadline()
        bounds = ({"guard": guard} if guard is not None else {}) | (
            {"deadline": now_deadline} if now_deadline is not None else {})
        try:
            with _prepare_clock(deadline_clock):
                found_by_lot, prefix_why, flaky = (prefix or prefix_failures)(
                    worktree, composition, prefix_red, timeout=timeout, log=log,
                    **bounds)
        except BudgetSpent as spent:
            # #4463 : non concluant (§3) ; la ci-full tranche, rien n'est retiré
            log("tests voisins : préfixes NON CONCLUANTS (%s) — consigné, le "
                "paquet continue" % spent)
            runs.append(budget_spent("préfixes", [_failure_name(failure)
                                                  for failure in prefix_red]))
            found_by_lot, prefix_why, flaky = {}, "", []
        except (AttributionUnreadable, CarrierSettled, EpochLost):
            raise
        except PaquetAutoError as exc:
            raise AttributionUnreadable(
                str(exc), tests=[_failure_name(failure)
                                 for failure in prefix_red]) from exc
        if prefix_why:
            raise AttributionUnreadable(
                prefix_why,
                tests=[_failure_name(failure) for failure in prefix_red])
        if flaky:
            # #4221 : rouge sur la tête mais vert sur tous les préfixes =
            # instable. Consigné non concluant, le paquet continue (canon §3).
            flaky_names = sorted({_failure_name(failure) for failure in flaky
                                  if _failure_name(failure)})
            log("tests voisins : %d test(s) rouge(s) sur la tête mais vert(s) "
                "sur tous les préfixes (instable) : %s — consigné(s) non "
                "concluant(s), le paquet continue"
                % (len(flaky_names), ", ".join(flaky_names[:5])))
            red = _consign_flaky(red, runs, flaky_names)
            if not red:
                return runs, [], []
            failures = [failure for failure in failures
                        if _failure_name(failure) not in flaky_names]
        positions = {unit.lot: index for index, unit in enumerate(
            composition.units, start=1)}
        unknown = [lot for lot in found_by_lot if lot not in positions]
        if unknown:
            raise AttributionUnreadable(
                "unité(s) hors de la composition : %s"
                % ", ".join("#%d" % lot for lot in unknown),
                tests=[_failure_name(failure) for failure in prefix_red])
        for lot, found in found_by_lot.items():
            removals.append(Removal(
                lot=lot,
                tests=[_failure_name(failure) for failure in found],
                evidence=["préfixe base+u1…u%d (premier rouge à #%d)"
                          % (positions.get(lot, 0), lot)],
                attributed=True, proof="prefixes"))
    remaining = [failure for failure in failures
                 if _failure_name(failure) not in prefix_names
                 and _failure_name(failure) not in unattributed]
    designated: list[Removal] = []
    if remaining:
        if all(found for _run, found in red):
            reader = attribute or attribute_composition
            report = reader(worktree, composition, remaining)
            designated, why = designated_removals(
                report, remaining,
                known_lots={unit.lot for unit in composition.units})
        else:
            why = "un rouge sans nom de test attribuable"
    if designated:
        removals = _merge_removals(removals, designated)
    elif own:
        fallback = [Removal(lot=lot,
                            tests=[_failure_name(failure) for failure in found])
                    for lot, found in own.items()]
        removals = _merge_removals(removals, fallback)
        if contract_red:
            log("tests contrats : rouge non attribuable (%s) — retrait des "
                "unités aux tests propres rouges, puis recomposition"
                % (why or "attribution incertaine"))
    designated_before = [(removal.lot, test)
                         for removal in removals
                         if removal.proof == "3801"
                         for test in removal.tests]
    if any(removal.proof == "3801" for removal in removals):
        # #7239/#9578 : le préfixe précédent puis celui de l'unité désignée
        # par la couverture tranchent.
        if guard is not None:
            guard()
        now_deadline = current_deadline()
        bounds = ({"guard": guard} if guard is not None else {}) | (
            {"deadline": now_deadline} if now_deadline is not None else {})
        try:
            with _prepare_clock(deadline_clock):
                removals, flaky_designated, designation_why = (
                    confirm or designated_prefix)(
                        worktree, composition, removals, timeout=timeout,
                        base=base_sha, log=log, **bounds)
        except BudgetSpent as spent:
            flaky_designated = []
            designation_why = str(spent)
            # #7692 : sans rejeu concluant, aucun retrait #3801 n'est appliqué.
            removals = [removal for removal in removals
                        if removal.proof != "3801"]
        flaky_names = sorted({_failure_name(failure)
                              for failure in flaky_designated
                              if _failure_name(failure)})
        if designation_why:
            log("tests ciblés : désignation #3801 non confirmée (%s) — "
                "retrait NON appliqué (canon §3), l'unité reste"
                % designation_why)
        # #7692 : quand le retrait #3801 tombe et qu'aucune autre preuve ne
        # reste, le repli du rouge propre (geste antérieur) s'applique encore :
        # le module de l'unité a réellement rougi sur la tête. Un test vert au
        # rejeu (instable) est exclu : il ne retire rien (#4221).
        if not removals and own:
            fallback: list[Removal] = []
            for lot, found in own.items():
                tests = [_failure_name(failure) for failure in found
                         if _failure_name(failure) not in flaky_names]
                if tests:
                    fallback.append(Removal(lot=lot, tests=tests))
            removals = _merge_removals(removals, fallback)
            if removals:
                log("tests ciblés : repli sur les rouges propres : retrait de "
                    "%s" % ", ".join("#%d" % removal.lot
                                     for removal in removals))
        # #7692 : les tests dont le retrait #3801 n'a pas été confirmé (rejeu
        # non concluant, ni confirmé ni situé) ne retirent rien (canon §3) ;
        # ils sont consignés non concluants et la ci-full tranche.
        returned_tests = {test for removal in removals
                          for test in removal.tests}
        unconfirmed = sorted({test for _lot, test in designated_before
                              if test not in returned_tests
                              and test not in flaky_names})
        if unconfirmed:
            log("tests ciblés : %d test(s) non confirmé(s) sur les préfixes "
                "(#3801) : %s — consigné(s) non concluant(s), la ci-full "
                "tranche" % (len(unconfirmed), ", ".join(unconfirmed[:5])))
            runs.append(TestRun(
                label="préfixes (#3801 non confirmé)",
                modules=list(unconfirmed), returncode=None,
                output="désignation #3801 non confirmée : %s ; retrait non "
                       "appliqué (canon §3), l'unité reste ; la ci-full "
                       "tranche"
                       % (designation_why or "test ni confirmé ni situé"),
                seconds=0.0, timed_out=True))
            # #7692 (relecture B) : un échec non confirmé ne retient pas le
            # paquet (canon §3) ; il sort de `red`. Un contrat rouge
            # indépendant, lui, reste bloquant : seuls les noms non confirmés
            # sont retirés.
            unconfirmed_set = set(unconfirmed)
            kept_red: list[tuple[TestRun, list[dict]]] = []
            for run, found in red:
                left = [failure for failure in found
                        if _failure_name(failure) not in unconfirmed_set]
                if left:
                    kept_red.append((run, left))
            red = kept_red
            contract_left = [found for run, found in red if run is contract]
            contract_red = bool(contract_left and contract_left[0])
        if flaky_names:
            log("tests ciblés : %d test(s) rouge(s) sur la tête mais "
                "vert(s) au rejeu des préfixes (instable) : %s — "
                "consigné(s) non concluant(s), le paquet continue"
                % (len(flaky_names), ", ".join(flaky_names[:5])))
            red = _consign_flaky(red, runs, flaky_names)
            if not red and not removals:
                return runs, [], []
    if len(removals) > 1:
        if guard is not None:
            guard()
        now_deadline = current_deadline()
        bounds = ({"guard": guard} if guard is not None else {}) | (
            {"deadline": now_deadline} if now_deadline is not None else {})
        with _prepare_clock(deadline_clock):
            innocent = (earlier or earlier_red)(
                worktree, composition, removals, timeout=timeout, log=log,
                **bounds)
        removals = [removal for removal in removals
                    if removal.lot not in innocent]
    if removals:
        how = why
        if not how and any(removal.proof == "prefixes" for removal in removals):
            how = "préfixes de l'empilement"
        log("tests ciblés : retrait de %s (%s)"
            % (", ".join("#%d" % removal.lot for removal in removals),
               how or "attribution"))
        return runs, [removal.lot for removal in removals], removals
    if contract_red and not own:
        raise CompositionRed(
            "tests de contrat rouges sur la tête composée (aucune unité retirée "
            "automatiquement : %s) :\n%s"
            % (why or "attribution incertaine", _tail(contract.output)))
    return runs, [], []


# ---------------------------------------------------------------------------
# Manifeste
# ---------------------------------------------------------------------------


def composition_table(worktree: Path, base_sha: str,
                      compose_script: Path | None = None) -> str:
    """La table `## Composition` produite par `paquet-compose.py --units`."""
    script = Path(compose_script) if compose_script else (worktree / COMPOSE_SCRIPT)
    if not script.is_file():
        raise PaquetAutoError("%s absent de l'arbre composé" % COMPOSE_SCRIPT)
    proc = run_command([project_python(worktree), str(script), "--repo",
                        str(worktree), "--units", "--base", base_sha],
                       cwd=worktree, timeout=DEFAULT_TIMEOUT,
                       env=python_env(worktree))
    if proc.returncode != 0:
        raise PaquetAutoError(
            "paquet-compose --units a échoué : %s" % _tail(_output(proc)))
    text = _decode(proc.stdout)
    start = text.find("## Composition")
    if start < 0:
        raise PaquetAutoError(
            "paquet-compose --units n'a pas rendu la table ## Composition :\n%s"
            % _tail(text))
    return text[start:].rstrip() + "\n"


def _one_line(value: str) -> str:
    return " ".join(str(value or "").split())


def _cell(value: str) -> str:
    """Une cellule de tableau markdown : ni saut de ligne ni `|`."""
    return _one_line(value).replace("|", "/")


def _packet_candidates_module():
    """#7989 : le module de la liste calculée, depuis le `src` de ce dépôt."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh import packet_candidates
    return packet_candidates


def _validated_waiting(payload: dict) -> list[dict]:
    """#7989 : les lots **validés** laissés en attente par le calcul.

    Un arbre de base antérieur à #7989 n'a pas `waiting_entries` : le
    manifeste garde alors son ancienne forme, jamais une composition cassée."""
    try:
        candidates = _packet_candidates_module()
        waiting = getattr(candidates, "waiting_entries", None)
        return waiting(payload) if waiting else []
    except Exception:  # noqa: BLE001 - un manifeste ne casse pas la composition
        return []


def _waiting_manifest_lines(entries: list[dict] | None) -> list[str]:
    """#7989 : les lots **validés** laissés en attente, motif et geste nommés.

    Jusqu'ici le manifeste ne donnait que leur nombre : un validé écarté pour
    `migration-collision` (#7697) ne se voyait qu'au JSON des candidats. La
    section est distincte des « Écartés » (le contrôle d'inclusion ne lit que
    ces derniers) : un lot en attente n'est pas prêt, il n'a pas à y figurer.
    Le geste vient de `packet_candidates.waiting_gesture`, même vocabulaire
    que la note écrite sur le lot."""
    if not entries:
        return []
    try:
        packet_candidates = _packet_candidates_module()
        gesture_of = getattr(packet_candidates, "waiting_gesture", None)
    except Exception:  # noqa: BLE001 - base antérieure à #7989 : motif seul
        gesture_of = None
    rows: list[str] = []
    for entry in entries:
        try:
            lot = int(entry.get("work_item") or 0)
        except (TypeError, ValueError):
            continue
        causes = [cause for cause in entry.get("causes") or ()
                  if isinstance(cause, dict)]
        if not lot:
            continue
        if not causes:
            # #11508 : un validé non composé a toujours sa ligne, même sans
            # cause calculée : l'absence de motif se voit, elle n'efface pas
            # le lot du manifeste.
            rows.append("| #%d | %s | %s |" % (
                lot, "motif non calculé : aucune cause rendue par "
                "paquet-candidats", "signaler au pilote (lot non prêt sans cause)"))
            continue
        motives: list[str] = []
        gestures: list[str] = []
        for cause in causes:
            code = str(cause.get("code") or "cause")
            detail = str(cause.get("detail") or "").strip()
            motives.append(code + (": " + detail if detail else ""))
            gesture = gesture_of(cause, lot) if gesture_of else ""
            if gesture and gesture not in gestures:
                gestures.append(gesture)
        rows.append("| #%d | %s | %s |"
                    % (lot, _cell("; ".join(motives)),
                       _cell("; ".join(gestures) or "voir le motif")))
    return rows


def build_manifest(*, name: str, target: str, base_sha: str, carrier: int,
                   composition: Composition, table: str,
                   tests: list[TestRun] | None, freeze_seconds: float,
                   ready_count: int = 0, waiting: int = 0,
                   errors: int = 0, client_types: str = "",
                   waiting_entries: list[dict] | None = None,
                   freeze_status: str = "green") -> str:
    """Le manifeste §12, lisible par `paquet-inclusion.py` (#1644/#2409).

    #4304/#7740 : `tests=None` — le manifeste est écrit avant les séries
    directes, qui jouent sur le préfixe composé de chaque unité **avant la
    poussée** ; il le dit (`TESTS_PARALLEL_LINE`) et leur résultat va à la PR,
    au porteur et au courrier.

    La table d'admissions ne porte que le lot et sa source : un id cité dans
    un objet (`#N`) serait relu par le contrôle d'inclusion comme un lot
    attendu. Les objets et les classes restent à la PR et au courrier.

    #7989 : `waiting_entries` nomme les lots validés laissés en attente avec
    leur cause calculée et le geste attendu ; le manifeste ne se limite plus
    au compteur. La section « En attente » est ignorée du contrôle
    d'inclusion, qui ne lit que « Écartés » : un lot en attente n'est pas un
    lot prêt à expliquer.

    #8395 : la section « Contrat module v1 » cite le commit de pliage des
    fragments et les révisions attribuées ; `paquet-inclusion.py` la lit pour
    ne pas tenir un lot pour amputé quand le composeur a replié ses lignes."""
    try:
        admissions = parse_composition_table(table)
    except InputError:
        admissions = [([unit.lot], unit.source) for unit in composition.units]
    lots = len({lot for members, _source in admissions for lot in members})
    # #6727 : Composition ∩ Écartés = ∅ ; `packet_close` tiendrait le lot
    # composé pour retiré et ne le clôturerait pas à la fusion.
    composed = {unit.lot for unit in composition.units} | {
        lot for members, _source in admissions for lot in members}
    both = sorted(composed & {item.lot for item in composition.discarded})
    if both:
        raise PaquetAutoError(
            "manifeste refusé : %s à la fois composé(s) et écarté(s)"
            % ", ".join("#%d" % lot for lot in both))
    lines = [
        "# Paquet %s — composition (§12), sur %s `%s`"
        % (package_branch(name), target, base_sha[:12]),
        "",
        "Base : `%s` **`%s`** (tête exacte d'`origin/%s`). Branche `%s`, cible `%s`."
        % (target, base_sha, target, package_branch(name), target),
        "Porteur : **#%d**. Composeur : `scripts/paquet-auto.py` (sans agent)."
        % carrier,
        "",
        "## Admissions (%d unités, %d lots)" % (len(composition.units), lots),
        "",
        "| lot | source composée |",
        "|---|---|",
    ]
    for members, source in admissions:
        for lot in members:
            lines.append("| #%d | `%s` |" % (lot, source))
    lines += ["", table.rstrip(), ""]
    if composition.admitted:
        # #9889 : la raison de l'admission d'un P1 à une recomposition, au
        # manifeste. Les lots déjà considérés au départ et les P2/P3 gardent
        # leur ligne « Écartés » avec KEEP_READY_REASON.
        lines += [
            "## Recomposition (#9889)",
            "",
            "- P1 admis : %s." % ", ".join(
                "#%d" % lot for lot in composition.admitted),
            "- Motif : P1 prêt depuis le début de la composition conservée et "
            "avant le départ de sa ci-full, merge-tree propre sur la base "
            "`%s` ; contrats et tests ciblés joués dans la même passe. La "
            "règle « %s » ne s'applique pas à eux ; les P2/P3, les P1 déjà "
            "considérés au départ et ceux validés après le départ de la "
            "ci-full restent à la coupure suivante."
            % (base_sha[:12], KEEP_READY_REASON),
            "",
        ]
    # #8395 : le pliage des fragments de révision du contrat, cité au
    # manifeste. Un paquet sans fragment le dit : aucune révision attribuée.
    lines += ["## Contrat module v1", ""]
    if composition.contract is not None:
        revisions = ", ".join(
            "%s (#%d, %s)" % (number, lot,
                              "fragment" if kind == "fragment"
                              else "révision écrite")
            for number, lot, kind in composition.contract.revisions)
        lines += [
            "- Révisions attribuées : %s." % revisions,
            "- Commit de composition : `%s` (en-tête, surface et "
            "`CONTRACT_VERSION` alignés ; fragments retirés)."
            % composition.contract.head,
            "- Chemins du pliage : %s."
            % ", ".join("`%s`" % path for path in composition.contract.files),
        ]
    else:
        lines.append("- Aucun fragment de révision de contrat dans ce paquet : "
                     "aucune révision attribuée.")
    lines += [""]
    lines += [
        "## Écartés",
        "",
        "| lot | motif |",
        "|---|---|",
    ]
    if composition.discarded:
        for item in composition.discarded:
            motive = _cell(item.reason)
            if item.detail:
                motive += " — " + _cell(item.detail)
            lines.append("| #%d | %s |" % (item.lot, motive))
    else:
        lines.append("| — | aucun |")
    lines += [
        "",
        "Liste calculée : %d lot(s) prêt(s), %d en attente, %d en erreur "
        "(les erreurs sont écartées ci-dessus, jamais composées)."
        % (ready_count, waiting, errors),
        "",
    ]
    # #7989 : les validés en attente, nommés avec leur cause et leur geste.
    waiting_lines = _waiting_manifest_lines(waiting_entries)
    if waiting_lines:
        lines += [
            "## En attente (lots validés, motif calculé)",
            "",
            "| lot | motif | geste |",
            "|---|---|---|",
        ] + waiting_lines + [""]
    lines += [
        "## Contrôles locaux",
        "",
        "- `scripts/freeze-checks.py` : %s." % (
            ("non concluant en %.1f s (délai dépassé, canon §3 : ne retient ni "
             "gel ni paquet)" % freeze_seconds)
            if freeze_status == "inconclusive"
            else "vert en %.1f s" % freeze_seconds),
    ]
    if client_types:
        # #6676 : un non-concluant faute de modules se voit au manifeste ; les
        # ids d'indice (« unité(s) #N ») ne sont pas relus par l'inclusion
        lines.append("- Types clients : %s."
                     % re.sub(r"#(\d+)", r"lot \1", _cell(client_types)))
    if tests is None:
        lines.append(TESTS_PARALLEL_LINE)
        lines.append("- Contrats du plan commun : passe bornée sur cet arbre après "
                     "inclusion et avant poussée ; rapport réutilisé par les tests "
                     "locaux, résultat à la PR et au porteur (#6182).")
        lines.append("- Modules directs par lot : lus au corps de la PR après "
                     "les tests (#4887).")
        tests = []
    else:
        lines.append("- Tests locaux : %s." % _tests_summary(tests))
    lines += _neighbor_lines(composition, tests)
    inconclusive = _inconclusive_lines(tests)
    if inconclusive:
        lines += [
            "",
            "Non concluants (canon §3 : ne retiennent ni paquet ni release) :",
            "",
        ] + inconclusive
    unattributed = _unattributed_lines(tests)
    if unattributed:
        lines += [
            "",
            "Rouges de voisins non attribués (rejeu de base non concluant, "
            "#4887) :",
            "",
        ] + unattributed
    lines += [
        "",
        "- `scripts/paquet-inclusion.py` : exécuté sur cette tête après le "
        "manifeste (résultat au courrier du pilote).",
        "",
    ]
    return "\n".join(lines)


def _tests_summary(tests: list[TestRun]) -> str:
    modules = sorted({module for run in tests for module in run.modules})
    total = sum(run.tests for run in tests)
    skipped = sum(run.skipped for run in tests)
    red = sum(1 for run in tests if not run.green and not run.inconclusive
              and not run.ignored_red)
    ignored = sum(1 for run in tests if run.ignored_red)
    inconclusive = sum(1 for run in tests if run.inconclusive)
    reused = sum(1 for run in tests if getattr(run, "reused", ""))
    # #4814 : une série arrêtée par sa borne n'a joué aucun de ses modules
    # jusqu'au bout ; le rapport ne les compte plus comme joués.
    # #11599 : un run fusionné de contrats compte ses modules un par un.
    finished = {module for run in tests for module in run.finished_modules}
    # #6042 : le compte des sautés est un compte de tests ; la liste qui le
    # suivait est celle des modules des séries, pas celle des modules sautés
    # (unittest -q ne nomme pas les tests sautés). Elle est donc nommée.
    return ("%d séries, %d modules dont %d joués jusqu'au bout, %d tests "
            "exécutés, %d échec(s), %d run(s) rouge(s) sans effet, "
            "%d non concluant(s), %d test(s) sauté(s)%s ; "
            "modules des séries : %s"
            % (len(tests), len(modules), len(finished), total, red, ignored,
               inconclusive, skipped,
               (", %d réutilisée(s) d'une portée inchangée (#10223)" % reused)
               if reused else "",
               ", ".join("`%s`" % module for module in modules) or "aucun"))


def _neighbor_lines(composition: Composition, tests: list[TestRun]) -> list[str]:
    """#4025 : les modules voisins joués par unité, avec leur raison."""
    rows = []
    for run in tests:
        for row in run.added:
            rows.append("| %s | `%s` | %s | %s |" % (
                run.label.replace("#", ""), row["module"], row["reason"],
                _cell(", ".join("`%s`" % path for path in row["files"][:3])
                      + (" …" if len(row["files"]) > 3 else ""))))
    if not rows and not composition.selection:
        return []
    lines = ["", "Modules voisins joués (support importé, carte d'impact) : %s."
             % (composition.selection or "sélection sans note"), ""]
    if rows:
        lines += ["| unité | module | raison | fichiers de l'unité |",
                  "|---|---|---|---|"] + rows
    else:
        lines.append("Aucun module voisin ajouté.")
    return lines


def _direct_lines(composition: Composition, tests: list[TestRun]) -> list[str]:
    """#4887/#7740 : par lot, ses modules directs et s'ils ont été joués.

    Les modules directs d'une unité sont ceux de sa série, jouée sur le
    préfixe composé de l'unité : ses propres tests, les voisins que la
    sélection lui a donnés et les témoins de son empreinte. Une série coupée
    par la borne murale n'en a joué aucun jusqu'au bout (#4814) ; une série
    sans module direct est un non-concluant nommé (#7740). Le manifeste le dit
    lot par lot, au lieu de ne compter que les modules de la tête.
    """
    by_label = {run.label: run for run in tests}
    rows: list[str] = []
    for unit in composition.units:
        run = by_label.get("unité #%d" % unit.lot)
        direct = list(run.direct or run.modules) if run is not None else []
        if run is None or not direct:
            # #7740 : 0 module joué est un non-concluant nommé, jamais un
            # « oui (0/0) » qui laisserait croire à une inclusion verte.
            state = "aucun module direct (non concluant)"
        elif run.finished and getattr(run, "reused", ""):
            # #10223 : le vert vient d'une portée identique, pas d'un rejeu de
            # cette composition ; le manifeste le dit.
            state = "oui (%d/%d, portée inchangée, réutilisée #10223)" % (
                len(direct), len(direct))
        elif run.finished:
            state = "oui (%d/%d)" % (len(direct), len(direct))
        else:
            # Le décompte des modules **joués jusqu'au bout** est explicite :
            # une série coupée n'en a joué aucun (#7740, note d'audit #225168).
            state = "non (0/%d, série coupée après %.0f s%s)" % (
                len(direct), run.seconds,
                ", %d test(s)" % run.tests if run.tests else "")
        rows.append("| #%d | %d | %s |" % (unit.lot, len(direct), state))
    lines = ["", "Modules directs par lot (#4887, #7740) :", "",
             "| lot | modules directs | joués jusqu'au bout |", "|---|---|---|"] + rows
    return lines + _caller_lines(composition, tests)


def _caller_lines(composition: Composition, tests: list[TestRun]) -> list[str]:
    """#11831 : par lot, combien d'appelants de ses fonctions changées ont été
    joués en tête de sa série, et combien sont laissés au gel."""
    by_label = {run.label: run for run in tests}
    bits = []
    for unit in composition.units:
        run = by_label.get("unité #%d" % unit.lot)
        if run is None:
            continue
        head = sum(1 for row in run.added if row.get("reason") == "appelant")
        over = int(getattr(run, "callers_over", 0) or 0)
        if head or over:
            bits.append("#%d : %d joué(s)%s" % (
                unit.lot, head if run.finished else 0,
                (", %d au gel" % over) if over else ""))
    if not bits:
        return ["", "Appelants des fonctions changées (#11831) : aucun."]
    return ["", "Appelants des fonctions changées (#11831), en tête de série : "
            + " ; ".join(bits) + "."]


def _direct_note(composition: Composition, tests: list[TestRun]) -> str:
    """#4887/#7740 : les lots dont la série directe n'est pas allée au bout."""
    by_label = {run.label: run for run in tests}
    missing = []
    for unit in composition.units:
        run = by_label.get("unité #%d" % unit.lot)
        direct = list(run.direct or run.modules) if run is not None else []
        if run is None or not direct or not run.finished:
            missing.append(unit.lot)
    if not missing:
        return "modules directs : tous joués jusqu'au bout"
    return "modules directs non joués (non concluant) : " + ", ".join(
        "#%d" % lot for lot in missing)


def _inconclusive_lines(tests: list[TestRun]) -> list[str]:
    """Une ligne par run non concluant : module, motif, extrait (canon §3)."""
    lines: list[str] = []
    for run in tests:
        if not run.inconclusive:
            continue
        modules = ", ".join(run.modules) or "aucun module"
        spent = ("%.0f s de série" % run.seconds) if run.seconds else ""
        preparation = ("préparation %.0f s hors borne"
                       % run.prepare_seconds) if run.prepare_seconds else ""
        tests_run = ("%d test(s) exécuté(s)" % run.tests) if run.tests else ""
        detail = " ; ".join(part for part in (spent, preparation, tests_run)
                            if part)
        lines.append("- NON CONCLUANT : %s — modules %s — %s%s — extrait : %s%s"
                     % (run.label.replace("#", ""), modules, run.motive(),
                        (" (%s)" % detail) if detail else "",
                        _one_line(run.excerpt())[:240],
                        (" — journal local : " + run.log_path) if run.log_path else ""))
    return lines


def _unattributed_lines(tests: list[TestRun]) -> list[str]:
    """#4887 : les rouges de voisins conservés faute de rejeu de base concluant."""
    lines: list[str] = []
    for run in tests:
        if not run.unattributed:
            continue
        lines.append("- NON ATTRIBUÉ (#4887) : %s — rouges de voisin : %s — "
                     "rejeu de base non concluant, la ci-full tranche%s"
                     % (run.label.replace("#", ""), ", ".join(run.unattributed),
                        (" — journal local : " + run.log_path)
                        if run.log_path else ""))
    return lines


def write_composition(worktree: Path, rel: str, text: str, *,
                      name: str, units: int, discarded: int) -> str:
    """Write the transient rendering outside the product tree, without a commit."""
    path = Path(rel).resolve()
    if path.is_relative_to(worktree.resolve()):
        raise PaquetAutoError("la composition transitoire doit rester hors du dépôt")
    path.write_text(text, encoding="utf-8")
    head = rev(worktree, "HEAD")
    if not head:
        raise PaquetAutoError("composition sans tête")
    return head


# ---------------------------------------------------------------------------
# Inclusion, paquet, poussée, PR, gel, courrier
# ---------------------------------------------------------------------------


def run_inclusion(worktree: Path, manifest: Path, head: str,
                  ready_file: Path, expected_file: Path, *,
                  target: str | None = None, carrier: int = 0) -> tuple[int, str]:
    script = worktree / INCLUSION_SCRIPT
    if not script.is_file():
        raise PaquetAutoError("%s absent de l'arbre composé" % INCLUSION_SCRIPT)
    cmd = [project_python(worktree), str(script), "--repo", str(worktree),
           "--manifest", str(manifest), "--head", head,
           "--ready-file", str(ready_file), "--expected-file", str(expected_file)]
    if target:
        cmd += ["--target", target]
    if carrier:
        cmd += ["--carrier", str(carrier)]
    proc = run_command(cmd, cwd=worktree, timeout=DEFAULT_TIMEOUT,
                       env=python_env(worktree))
    return proc.returncode, _output(proc)


def record_packet(worktree: Path, carrier: int, base_sha: str, head: str,
                  branch: str, target: str, expect_pushed: str = "", claim=None,
                  composition_file: Path | None = None) -> str:
    cmd = ["ameesh", "work", "packet", "record", str(carrier),
           "--repo", str(worktree), "--base", base_sha, "--head", head,
           "--branch", branch, "--target", target]
    if composition_file is not None:
        cmd += ["--composition-file", str(composition_file)]
    if claim is not None:
        claim.require()
        cmd += ["--composition-owner", claim.owner,
                "--composition-epoch", str(claim.epoch)]
    if expect_pushed:
        # #4501 : la tête poussée que cette composition remplace (bail du
        # composeur) ; le refus d'une tête gelée étrangère vient de packet_link.
        cmd += ["--expect-pushed", expect_pushed]
    proc = run_command(cmd, cwd=worktree, timeout=DEFAULT_TIMEOUT)
    if proc.returncode != 0:
        error = EpochLost if REFUSAL_RE.search(_output(proc)) else PaquetAutoError
        raise error(
            "ameesh work packet record a échoué (rc %d) : %s"
            % (proc.returncode, _tail(_output(proc))))
    return _output(proc)


def ensure_carrier_branch(repo: Path, carrier: int, branch: str,
                          target: str) -> None:
    """Vérifie que le porteur est sur la branche du paquet ; la pose si vide."""
    proc = run_command(["ameesh", "work", "show", str(carrier), "--json"],
                       cwd=repo, timeout=GIT_TIMEOUT)
    if proc.returncode != 0:
        raise PaquetAutoError(
            "porteur #%d illisible : %s" % (carrier, _tail(_output(proc))))
    try:
        item = json.loads(_decode(proc.stdout))
    except ValueError as exc:
        raise PaquetAutoError("porteur #%d : JSON illisible (%s)" % (carrier, exc)) from exc
    current = str(item.get("branch") or "").strip()
    if current == branch:
        return
    if current:
        raise InputError(
            "porteur #%d est déjà sur %s, pas sur %s : détacher sa branche ou "
            "créer un autre porteur" % (carrier, current, branch))
    cmd = ["ameesh", "work", "branch", str(carrier), branch, "--target", target]
    proc = run_command(cmd, cwd=repo, timeout=GIT_TIMEOUT)
    if proc.returncode != 0:
        raise PaquetAutoError(
            "ameesh work branch #%d %s a échoué : %s"
            % (carrier, branch, _tail(_output(proc))))


def push_branch(worktree: Path, branch: str,
                force_lease: str | None = None) -> str:
    cmd = ["push"]
    if force_lease:
        cmd.append("--force-with-lease=refs/heads/%s:%s" % (branch, force_lease))
    cmd += ["--set-upstream", "origin", branch]
    # #9849 : un refus transitoire du dépôt distant (`! [remote rejected] …
    # (fatal error in commit_refs_rules)`, h-20261205-08) faisait échouer le
    # tic après les contrats (rc 1, lot d'empreinte) ; une seconde tentative
    # après 10 s (#1173). Le bail `--force-with-lease` garde la reprise sûre.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh.gitpush import push_with_retry

    def run(argv):
        proc = git(worktree, *argv, check=False)
        return subprocess.CompletedProcess(
            proc.args, proc.returncode, _decode(proc.stdout or b""),
            _decode(proc.stderr or b""))

    proc = push_with_retry(run, cmd, trace=lambda line: print(
        "poussée %s : %s" % (branch, line), flush=True))
    if proc.returncode != 0:
        if force_lease and LEASE_STALE_MARK in (proc.stderr or ""):
            # #11271 : un autre écrivain a poussé la branche ; rien n'est écrasé
            raise BranchMoved(
                "git push origin %s : la branche a bougé sous le bail %s (autre "
                "écrivain), rien n'est écrasé : %s"
                % (branch, force_lease[:12], _tail(proc.stderr)))
        raise PaquetAutoError(
            "git push origin %s : %s" % (branch, _tail(proc.stderr)))
    return proc.stderr.strip()


def _gh(cwd: Path, *args: str, timeout: int = GIT_TIMEOUT
        ) -> subprocess.CompletedProcess:
    return run_command(["gh", *args], cwd=cwd, timeout=timeout)


#: #7754 : marques d'un refus de quota GitHub dans la sortie de `gh` (le
#: message GraphQL dit « API rate limit exceeded », le REST peut dire
#: « secondary rate limit »).
GH_QUOTA_MARKS = ("rate limit", "rate-limit", "quota")


def _gh_quota_refused(text: str) -> bool:
    """#7754 : la sortie de `gh` dit-elle un refus de débit ?"""
    lowered = text.casefold()
    return any(mark in lowered for mark in GH_QUOTA_MARKS)


def _pull_request_rest(worktree: Path, branch: str) -> dict | None:
    """#7754 : la PR de la branche par l'API REST (`gh api`).

    Le bucket REST `core` est distinct du bucket GraphQL : un `gh pr view`
    refusé pour quota reste lisible ici. Rend None quand la branche n'a pas
    de PR. Le corps de l'endpoint est celui du diagnostic : le filtre `head`
    porte `owner:branche`, `state=all` pour voir aussi une PR fusionnée ou
    fermée.
    """
    endpoint = "repos/{owner}/{repo}/pulls?head={owner}:%s&state=all" % branch
    proc = _gh(worktree, "api", endpoint)
    if proc.returncode != 0:
        raise PaquetAutoError(
            "gh api %s a échoué : %s" % (endpoint, _tail(_output(proc))))
    try:
        items = json.loads(_decode(proc.stdout))
    except (ValueError, TypeError) as exc:
        raise PaquetAutoError(
            "gh api %s : réponse illisible (%s)" % (endpoint, exc)) from exc
    if not isinstance(items, list):
        raise PaquetAutoError(
            "gh api %s : réponse inattendue (liste attendue)" % endpoint)
    if not items:
        return None
    item = items[0]
    if not isinstance(item, dict):
        raise PaquetAutoError("gh api %s : PR illisible" % endpoint)
    state = str(item.get("state") or "").upper()
    if item.get("merged_at") or state == "MERGED":
        state = "MERGED"
    elif state not in ("OPEN", "CLOSED"):
        state = ""
    return {"number": item.get("number"),
            "url": str(item.get("html_url") or ""),
            "state": state}


def _pull_request(worktree: Path, branch: str) -> dict | None:
    """#7754 : la PR de la branche, sans confondre un refus avec « absente ».

    `gh pr view` (GraphQL) est lu d'abord ; s'il échoue, l'API REST prend le
    relais : un refus de quota GraphQL n'est ni « not found », ni silencieux,
    ni fatal à la lecture. Rend None quand la branche n'a pas de PR.
    """
    view = _gh(worktree, "pr", "view", branch,
               "--json", "number,url,state")
    if view.returncode == 0:
        try:
            data = json.loads(_decode(view.stdout))
        except (ValueError, TypeError) as exc:
            raise PaquetAutoError(
                "gh pr view : réponse illisible (%s)" % exc) from exc
        if not isinstance(data, dict):
            raise PaquetAutoError("gh pr view : réponse inattendue")
        return data
    text = _output(view)
    lowered = text.casefold()
    if "no pull requests found" in lowered or "not found" in lowered:
        return None
    cause = _tail(text)
    quota = _gh_quota_refused(text)
    if quota:
        print("gh pr view %s : limite de débit GraphQL ; lecture REST (#7754)"
              % branch, flush=True)
    try:
        return _pull_request_rest(worktree, branch)
    except PaquetAutoError as fallback:
        raise PaquetAutoError(
            "gh pr view %s a échoué%s : %s ; repli REST : %s"
            % (branch, " (limite de débit)" if quota else "", cause, fallback)
        ) from fallback


def ensure_pull_request(worktree: Path, branch: str, target: str,
                        title: str, body: str) -> tuple[int | None, str]:
    """Ouvre ou met à jour la PR ; rend `(numéro, url)`.

    La lecture passe par `_pull_request` : un refus de quota GraphQL est relu
    par l'API REST au lieu d'être pris pour « pas de PR » (#7754).
    """
    data = _pull_request(worktree, branch)
    number: int | None = None
    url = ""
    if data is not None:
        try:
            number, url = int(data["number"]), str(data.get("url") or "")
            state = str(data.get("state") or "").upper()
        except (ValueError, KeyError, TypeError) as exc:
            raise PaquetAutoError("gh pr view : réponse illisible (%s)" % exc) from exc
        if state and state != "OPEN":
            raise PaquetAutoError(
                "PR #%d pour %s est %s, pas ouverte : choisir un autre --name "
                "(un paquet fusionné ou fermé ne se réécrit pas)"
                % (number, branch, state))
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md",
                                     delete=False, dir=str(temporary_parent())) as handle:
        handle.write(body)
        body_path = Path(handle.name)
    try:
        if number is not None:
            proc = _gh(worktree, "pr", "edit", str(number), "--title", title,
                       "--body-file", str(body_path))
            if proc.returncode != 0:
                raise PaquetAutoError(
                    "gh pr edit #%d : %s" % (number, _tail(_output(proc))))
            return number, url
        proc = _gh(worktree, "pr", "create", "--base", target, "--head", branch,
                   "--title", title, "--body-file", str(body_path))
        if proc.returncode != 0:
            raise PaquetAutoError(
                "gh pr create : %s" % _tail(_output(proc)))
        url = _output(proc)
        if url.startswith("http"):
            try:
                created = _pull_request(worktree, branch)
            except PaquetAutoError:
                created = None
            if created:
                try:
                    number = int(created["number"])
                except (ValueError, KeyError, TypeError):
                    number = None
        return number, url
    finally:
        body_path.unlink(missing_ok=True)


def update_pull_request_body(worktree: Path, branch: str, target: str,
                             title: str, body: str,
                             pr_number: int | None = None,
                             pr_url: str = "") -> tuple[int | None, str, str]:
    """#7754 : met le corps de la PR finale à jour sans perdre le paquet.

    À ce stade la PR existe depuis la poussée. Une lecture encore refusée
    (même après le repli REST) ou une écriture refusée est dite, pas fatale :
    la poussée, le gel et la ci-full sont déjà faits. Rend
    `(numéro, url, échec)` ; `échec` est vide quand le corps est à jour,
    sinon « corps de PR non mis à jour : <cause> ».
    """
    try:
        number, url = ensure_pull_request(worktree, branch, target, title, body)
    except (OSError, PaquetAutoError) as error:
        return (pr_number, pr_url,
                "corps de PR non mis à jour : %s" % _one_line(error))
    return number, url, ""


def freeze_carrier(worktree: Path, carrier: int, head: str, note: str) -> str:
    cmd = ["ameesh", "work", "milestone", str(carrier), "frozen",
           "--sha", head, "--repo", str(worktree), "--note", note]
    proc = run_command(cmd, cwd=worktree, timeout=FREEZE_TIMEOUT)
    if proc.returncode != 0:
        output = _output(proc)
        message = "gel du porteur #%d refusé : %s" % (carrier, _tail(output))
        if (FREEZE_CHECKS_RED_RE.search(output)
                or FREEZE_MIGRATION_GAP_RE.search(output)):
            # #10465 : un contrôle de gel rouge (freeze-checks) juge le
            # contenu composé, pas le composeur : rouge de composition
            # (#6272), le pilote est prévenu, aucun lot d'empreinte §16.
            # #11813 : de même un trou ou un retard de numéro de migration.
            raise CompositionRed(message)
        raise PaquetAutoError(message)
    return _output(proc)


def request_full_ci(worktree: Path, carrier: int, head: str) -> str:
    """#4304/#7740 : la ci-full de la tête poussée, après contrats et séries.

    Jamais fatal : `ameesh ci run` est idempotent sur un run en vol de la même
    composition, et `paquet-horaire.py` (publish) la redemande après le retour.
    """
    cmd = ["ameesh", "ci", "run", str(carrier), "--full", "--sha", head,
           "--avis", "0", "--reason",
           "paquet-auto : tête poussée après contrats et séries directes "
           "(canon §6, #4304, #7740)"]
    proc = run_command(cmd, cwd=worktree, timeout=FREEZE_TIMEOUT)
    if proc.returncode != 0:
        return ("ci-full non demandée sur %s (rc %d, le publish de paquet-horaire "
                "la redemande) : %s" % (head[:12], proc.returncode, _tail(_output(proc))))
    return "ci-full demandée sur %s" % head[:12]


def note_carrier(worktree: Path, carrier: int, note: str) -> str:
    """Une note au journal du porteur ; une erreur est dite, jamais fatale.

    #7091 : le texte passe par l'entrée standard (`work note <lot> -`) ; une
    projection de contrats de plus de 128 Kio (MAX_ARG_STRLEN) faisait mourir
    l'appel en E2BIG, une OSError qui arrêtait toute la composition."""
    try:
        proc = run_command(["ameesh", "work", "note", str(carrier), "-"],
                           cwd=worktree, input_text=note, timeout=GIT_TIMEOUT)
    except (OSError, PaquetAutoError) as exc:
        return "note du porteur #%d non écrite : %s" % (carrier, exc)
    if proc.returncode != 0:
        return "note du porteur #%d non écrite : %s" % (carrier, _tail(_output(proc)))
    return "note du porteur #%d écrite" % carrier


def pull_request_state(worktree: Path, branch: str) -> str:
    """L'état de la PR de la branche (OPEN, MERGED, CLOSED), "" si illisible.

    #7754 : un refus de quota GraphQL est relu par l'API REST ; l'état n'est
    vide que si les deux lectures échouent (les tests continuent, #4463).
    """
    try:
        data = _pull_request(worktree, branch)
    except PaquetAutoError:
        return ""
    if not data:
        return ""
    return str(data.get("state") or "").upper()


def withdraw_packet(worktree: Path, carrier: int, pr_number: int | None,
                    reason: str) -> list[str]:
    """#4304 : un paquet déjà poussé qui n'a plus d'unité : CI annulée, PR close.

    Rend les échecs (dits, jamais fatals) : le porteur est clos par l'appelant.
    """
    failed: list[str] = []
    proc = run_command(["ameesh", "ci", "cancel", str(carrier), "--all"],
                       cwd=worktree, timeout=GIT_TIMEOUT)
    if proc.returncode != 0:
        failed.append("ci cancel #%d : %s" % (carrier, _tail(_output(proc))))
    if pr_number:
        proc = _gh(worktree, "pr", "close", str(pr_number), "--comment", reason)
        if proc.returncode != 0:
            failed.append("gh pr close #%d : %s" % (pr_number, _tail(_output(proc))))
    return failed


def pull_request_merge_sha(worktree: Path, branch: str) -> str:
    """Le commit de fusion de la PR de la branche, "" si illisible."""
    view = _gh(worktree, "pr", "view", branch, "--json", "mergeCommit")
    if view.returncode != 0:
        return ""
    try:
        commit = json.loads(_decode(view.stdout)).get("mergeCommit") or {}
        return str(commit.get("oid") or "")
    except (ValueError, AttributeError):
        return ""


def watch_carrier(worktree: Path, branch: str) -> None:
    """#4463 : la PR poussée a-t-elle fusionné (ou été close) ? Lu avant chaque
    série ; un état illisible laisse les tests continuer."""
    state = pull_request_state(worktree, branch)
    if state and state != "OPEN":
        raise CarrierSettled(state)


def interrupted_by_carrier(args: argparse.Namespace, worktree: Path,
                           branch: str, head: str, state: str) -> int:
    """#4463 : la PR a fusionné (ou été close) pendant les tests par unité.

    Leurs résultats ne peuvent plus retirer une unité : les séries non parties
    sont abandonnées, le porteur le dit en une ligne. Fusionnée, la sortie finit
    sur `MERGED_LINE` (paquet-horaire ne publie pas) ; close, un agent lit.
    """
    if state == "MERGED":
        sha = pull_request_merge_sha(worktree, branch) or "?"
        print(note_carrier(
            worktree, args.carrier,
            "paquet %s : tests par unité interrompus : porteur fusionné à %s "
            "(tête %s) ; les résultats ne pouvaient plus retirer d'unité (#4463)"
            % (args.name, sha[:12], head[:12])), flush=True)
        print("%s : %s, tête %s, tests par unité interrompus (fusionné à %s)"
              % (MERGED_LINE, branch, head[:12], sha[:12]), flush=True)
        return 0
    print(note_carrier(
        worktree, args.carrier,
        "paquet %s : tests par unité interrompus : PR %s (tête %s) (#4463)"
        % (args.name, state.lower(), head[:12])), flush=True)
    raise PaquetAutoError(
        "PR de %s %s pendant les tests par unité : tests interrompus, rien "
        "n'est recomposé, un agent lit" % (branch, state.lower()))


def merged_during_tests(args: argparse.Namespace, worktree: Path, head: str,
                        runs: list[TestRun], faulty: list[int], branch: str,
                        rel: str) -> int:
    """#4322 : la PR a fusionné au vert pendant les tests par unité (§11 bis).

    Rien n'est recomposé ni retiré : les unités sont sur la cible. Le résultat
    va au journal du porteur ; un rouge part au pilote (corriger en avant ou
    revert). La dernière ligne (`MERGED_LINE`) dit à `paquet-horaire.py` de ne
    pas publier sur un porteur déjà fusionné.
    """
    red = ", ".join("#%d" % lot for lot in faulty)
    summary = ("rouges pour %s (%s)" % (red, _tests_summary(runs)) if faulty
               else "verts (%s)" % _tests_summary(runs))
    print(note_carrier(
        worktree, args.carrier,
        "paquet %s : PR fusionnée au vert pendant les tests par unité ; tests "
        "par unité %s sur la tête %s ; instantané du porteur (#4322)"
        % (args.name, summary, head[:12])), flush=True)
    if faulty:
        body = ("Paquet %s (%s, tête %s) : la ci-full verte a fusionné la PR "
                "pendant les tests par unité, puis ceux-ci ont rougi pour %s "
                "(%s). Rien n'est retiré ni recomposé : les unités sont sur la "
                "cible. Rouge après fusion : corriger en avant ou revert "
                "(canon §11 bis) ; un rouge local seul reste non bloquant.\n"
                % (args.name, branch, head[:12], red, _tests_summary(runs)))
        try:
            send_mail(args.pilot, args.carrier, body, getattr(args, "sender", None))
        except PaquetAutoError as error:
            print("courrier non envoyé : %s\n\n%s" % (error, body),
                  file=sys.stderr, flush=True)
    print("%s : %s, tête %s, tests par unité %s" % (
        MERGED_LINE, branch, head[:12], summary), flush=True)
    return 0


def send_mail(recipient: str, lot: int, body: str,
              sender: str | None = None, *, info: bool = False) -> str:
    cmd = ["agent-mail", "send", recipient, "-", "--lot", str(lot)]
    if info:
        cmd.append("--info")
    if sender:
        # #3845 : sous `ameesh role run`, AGENT_MAIL_NAME est retiré ; sans
        # --from, agent-mail refuse (« unbound sender »).
        cmd += ["--from", sender]
    proc = run_command(cmd, input_text=body, timeout=120)
    if proc.returncode != 0:
        raise PaquetAutoError(
            "courrier à %s : %s" % (recipient, _tail(_output(proc))))
    return _output(proc)


def lot_author(lot: int, repo: Path) -> str:
    """L'assigné du lot, ou "" si la base ne le dit pas (jamais bloquant)."""
    try:
        proc = run_command(["ameesh", "work", "show", str(lot), "--json"],
                           cwd=repo, timeout=GIT_TIMEOUT)
    except PaquetAutoError:
        return ""
    if proc.returncode != 0:
        return ""
    try:
        item = json.loads(_decode(proc.stdout))
    except ValueError:
        return ""
    return str(item.get("assignee") or "").strip()


def unit_red_bound_label() -> str:
    """#5989 : la borne de `packet_unit_red`, lue à sa source, jamais recopiée."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    from ameesh import packet_unit_red
    hours = packet_unit_red.EXCLUSION_S / 3600
    return ('%d h' % hours) if hours == int(hours) else ('%g h' % hours)


def unit_red_stale_why() -> str:
    """#10751 : le motif d'un rouge tardif sur un gel remplacé, lu à sa source."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    from ameesh import packet_unit_red
    return packet_unit_red.STALE_WHY


def remember_unit_red(repo: Path, lot: int, source: str, target: str,
                      tests: list[str], sender: str | None, *, base=None) -> bool:
    """#5971 : note durable par base avant recomposition ; False si déjà signalé.

    Ne jamais réarmer la borne d'une tête expirée : la première note reste
    l'origine de l'exclusion sur cette base, même si un nouvel essai rougit encore.
    Une nouvelle base a sa propre borne, sans deuxième courrier par source/cible.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    from ameesh import config, db, packet_unit_red
    connection = None
    try:
        connection = db.connect(config.load())
        return packet_unit_red.remember(connection, lot, source, target, tests,
                                        actor=sender or '', base=base)
    except Exception as exc:
        raise PaquetAutoError('mémoire du rouge #%d non enregistrée : %s' % (lot, exc)) from exc
    finally:
        if connection is not None:
            connection.close()


def remember_withdrawals(repo: Path, lots, *, payload: dict,
                         sources: dict[int, str], target: str, package: str,
                         sender: str | None,
                         kept_sources: dict[int, str] | None = None) -> None:
    """#10822 : mémoire déterministe d'une unité retirée du paquet (`--exclude`).

    La note porte la tête gelée et la source composée retirées ; la liste
    calculée refuse le lot tant que sa tête n'a pas changé (sans borne de
    temps ni réadmission sur une nouvelle base). Une mémoire impossible à
    écrire arrête la tentative : aucun retrait réputé durable sans sa note,
    même règle que la mémoire des rouges d'unité (#5971).

    #7271 : une unité regelée depuis la composition rouge garde l'ancienne
    source retirée (`kept_sources`, celle du manifeste conservé) ; la nouvelle
    tête n'est pas bloquée, seule l'ancienne l'est.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    from ameesh import config, db, packet_withdrawn
    entries = {int(entry.get("work_item") or 0): entry
               for entry in payload.get("candidates") or []}
    kept_sources = dict(kept_sources or {})

    def resolved(value) -> str:
        # Le manifeste écrit les sources abrégées (`--short=12`) ; la note
        # packet-withdrawn exige des SHA complets et la comparaison porte sur
        # la même forme des deux côtés (B cx2 #56564).
        text = str(value or "").strip()
        if not text:
            return ""
        if re.fullmatch(r"[0-9a-f]{40}", text):
            return text
        resolved_sha = rev(repo, text)
        if resolved_sha is None:
            raise ValueError("source %r introuvable dans le clone" % text)
        return resolved_sha

    connection = None
    try:
        connection = db.connect(config.load())
        for lot in lots:
            lot = int(lot)
            entry = entries.get(lot) or {}
            try:
                current_source = resolved(sources.get(lot)
                                          or entry.get("source")
                                          or entry.get("published_head"))
                current_head = resolved(entry.get("frozen_sha")
                                        or entry.get("published_head")
                                        or current_source)
                prior = resolved(kept_sources.get(lot))
                if prior and prior != current_source and prior != current_head:
                    source = head = prior
                else:
                    source = prior or current_source
                    head = current_head or source
                if not source or not head:
                    continue
                packet_withdrawn.remember(
                    connection, lot, source, head, target,
                    package=package, actor=sender or '')
            except Exception as exc:
                raise PaquetAutoError(
                    'mémoire de retrait #%d non enregistrée : %s'
                    % (lot, exc)) from exc
    except PaquetAutoError:
        raise
    except Exception as exc:
        raise PaquetAutoError(
            'mémoire de retrait non enregistrée : %s' % exc) from exc
    finally:
        if connection is not None:
            connection.close()


def return_unit_red_to_build(repo: Path, lot: int, *, tests, source: str,
                             target: str, base, name: str, reason: str) -> tuple[bool, str]:
    """#9944 : le lot dont le rouge d'unité est attribué à lui seul repasse en build.

    Le composeur n'arrive ici qu'après avoir écarté l'instable, le rouge de la
    base et les unités innocentes : le retrait est déterministe. Le retour est
    donc un geste du composeur, sans boucle d'auteur, qui écrit sa cause sur
    le lot ; un échec n'arrête ni la mémoire du rouge ni la recomposition, il
    est consigné et laisse au pilote le geste manuel.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    from ameesh import config, db, packet_unit_red
    connection = None
    try:
        connection = db.connect(config.load())
        return packet_unit_red.return_to_build(
            connection, lot, tests=tests, source=source, target=target,
            base=base, package=name, reason=reason)
    except Exception as exc:
        return False, str(exc)
    finally:
        if connection is not None:
            connection.close()


def notify_removals(repo: Path, name: str, removals: list[Removal], *,
                    sender: str | None, log=print, sources=None, target='', base=None) -> list[str]:
    """Prévient l'auteur de chaque unité retirée (§11 bis, #3931).

    Un courrier qui ne part pas n'annule pas la recomposition : il est
    consigné, et le courrier du pilote porte les lots retirés. Rend les
    échecs, pour la trace du tic. Une mémoire impossible à écrire arrête en
    revanche la tentative : aucun retrait réputé durable sans sa note.

    #9944 : le lot retiré pour un rouge attribué à lui seul repasse en build
    automatiquement (`--package-exclusion`, #4043), avec sa cause sur le lot ;
    le courrier à l'assigné le dit. Un retrait de repli, sans attribution sûre
    (#3801), ne déplace pas le lot : le rouge peut venir d'une autre unité du
    préfixe, le pilote garde le geste. Le retour est tenté même quand la
    mémoire existait déjà (nouvelle base, lot revalidé depuis) ; un échec est
    consigné, jamais bloquant.
    """
    failed: list[str] = []
    for removal in removals:
        notified = None
        if sources is not None:
            try:
                notified = remember_unit_red(repo, removal.lot,
                                             sources[removal.lot], target,
                                             removal.tests, sender, base=base)
            except (PaquetAutoError, ValueError, KeyError) as exc:
                raise PaquetAutoError('retrait #%d non mémorisé : %s'
                                      % (removal.lot, exc)) from exc
        tests = ", ".join(removal.tests[:3]) or "tests ciblés"
        if removal.proof == "prefixes":
            why = ("les tests ciblés de ton unité ont rougi sur son préfixe "
                   "composé ; le test rouge apparaît pour la première fois "
                   "au préfixe (%s)"
                   % (" ; ".join(removal.evidence[:3])
                      or "préfixes de l'empilement"))
        elif removal.proof == "client-guard":
            why = ("la garde confidentialité clients (#9934) est rouge sur un "
                   "fichier changé par ton unité (%s) ; l'unité est retirée du "
                   "paquet avant sa poussée."
                   % (" ; ".join(removal.evidence[:3])
                      or "fichier cité illisible"))
        elif removal.attributed:
            why = ("les tests ciblés de la composition ont rougi sur la tête "
                   "composée, et la lecture #3801 désigne ton unité (%s)"
                   % (" ; ".join(removal.evidence[:3]) or "attribution #3801"))
        else:
            why = ("les tests ciblés de ton unité ont rougi sur son préfixe "
                   "composé ; le module propre de ton unité est rouge "
                   "(retrait de repli, sans attribution #3801 sûre)")
        moved = stale = False
        move_why = ''
        if sources is not None and removal.attributed:
            moved, move_why = return_unit_red_to_build(
                repo, removal.lot, tests=removal.tests,
                source=sources[removal.lot], target=target, base=base,
                name=name, reason=why)
            if moved:
                log("lot #%d en build (#9944 : retour automatique)" % removal.lot)
            elif move_why.startswith(unit_red_stale_why()):
                # #10751 : rouge tardif sur un gel remplacé ; la nouvelle tête
                # reste en revue, la note est sur le lot.
                stale = True
                log("lot #%d laissé en revue (#10751) : %s" % (removal.lot, move_why))
            else:
                log("lot #%d non repassé en build (#9944) : %s"
                    % (removal.lot, move_why))
        elif sources is not None:
            # #9944 : le repli du rouge propre (attribution incertaine) retire
            # l'unité pour recomposer, mais ne déplace pas le lot : le rouge
            # peut venir d'une autre unité du préfixe. Le pilote garde le geste.
            move_why = ("retrait de repli sans attribution #3801 sûre : le rouge "
                        "peut venir d'une autre unité du préfixe")
            log("lot #%d laissé à son état (#9944 : attribution non établie, "
                "pas de retour en build)" % removal.lot)
        if notified is False:
            continue
        author = lot_author(removal.lot, repo)
        if not author:
            log("auteur de #%d inconnu : courrier non envoyé" % removal.lot)
            continue
        label = "Garde #9934" if removal.proof == "client-guard" else "Tests"
        if stale:
            # #10752 : le gel a déjà été remplacé ; ne pas demander de
            # correction ni de regel, le lot reste en revue sur sa nouvelle tête.
            next_step = "Le paquet est recomposé sans ton lot."
        else:
            next_step = ("Le paquet est recomposé sans ton lot ; corrige puis "
                         "regèle, il reviendra à une coupure suivante.")
        body = ("#%d retiré du paquet %s : %s. %s : %s. %s"
                % (removal.lot, name, why, label, tests, next_step))
        if sources is not None:
            body += (' Source : %s. Mémoire sur le lot : cette source est exclue '
                     'pendant au plus %s depuis le premier retrait ; '
                     'une nouvelle source est réadmise immédiatement.'
                     % (sources[removal.lot], unit_red_bound_label()))
            if moved:
                body += (" Ton lot est en build (retour automatique, sans "
                         "boucle d'auteur).")
            elif stale:
                body += (" Ton lot a été regelé depuis (%s) : il reste en revue "
                         "sur son nouveau gel, sans boucle d'auteur, et revient "
                         "au paquet après ses propres contrôles." % move_why)
            else:
                body += (" Le retour automatique en build n'a pas eu lieu (%s) : "
                         "le pilote doit déplacer ton lot." % move_why)
        try:
            send_mail(author, removal.lot, body, sender)
        except PaquetAutoError as exc:
            failed.append("#%d : %s" % (removal.lot, exc))
            log("courrier à %s (#%d) non envoyé : %s"
                % (author, removal.lot, exc))
        else:
            log("courrier à %s (#%d) envoyé" % (author, removal.lot))
    return failed


def notify_unattributable(name: str, carrier: int, error,
                          *, pilot: str = "mesh-design",
                          sender: str | None = None, log=print) -> str:
    """#4217 : aucun retrait automatique ; le pilote reçoit le rouge situé.

    Un courrier qui ne part pas n'efface pas l'arrêt : il est consigné et le
    gestionnaire de l'horaire prévient aussi le pilote. Rend le motif d'échec.
    """
    tests = ", ".join(error.tests[:5]) or "test(s) non nommé(s)"
    body = (
        "#%d paquet %s : un rouge de voisin n'a pas pu être situé sur les "
        "préfixes de l'empilement (%s). Tests : %s. Aucun retrait automatique ; "
        "un agent lit le journal du porteur."
        % (carrier, name, error.why, tests))
    try:
        send_mail(pilot, carrier, body, sender)
    except PaquetAutoError as exc:
        log("courrier au pilote non envoyé : %s" % exc)
        return str(exc)
    log("courrier au pilote envoyé (%s)" % pilot)
    return ""


def notify_flaky(name: str, carrier: int, tests: list[str],
                 *, pilot: str = "mesh-design",
                 sender: str | None = None, log=print) -> str:
    """#4221 : un test instable est consigné non concluant, le paquet continue.

    Le canon §3 veut qu'un instable ne retienne ni paquet ni release ; le
    pilote le sait pour le corriger à part. Un courrier qui ne part pas est
    consigné, sans arrêter la composition. Rend le motif d'échec.
    """
    listed = ", ".join(tests[:5]) or "test(s) non nommé(s)"
    body = (
        "#%d paquet %s : test(s) rouge(s) sur la tête mais vert(s) sur tous "
        "les préfixes de l'empilement (%s) : instable(s), consigné(s) non "
        "concluant(s) (canon §3) ; aucun retrait pour eux, le paquet "
        "continue. À corriger à part." % (carrier, name, listed))
    try:
        send_mail(pilot, carrier, body, sender)
    except PaquetAutoError as exc:
        log("courrier d'instabilité au pilote non envoyé : %s" % exc)
        return str(exc)
    log("courrier d'instabilité au pilote envoyé (%s)" % pilot)
    return ""


#: #8262 : préfixe de la clé durable (#6090) du lot de déblocage d'un rouge
#: de la base ; `packet_red` la relit pour classer le même rouge en CI.
BASE_RED_REF = "paquet-rouge-base:"
BASE_RED_LOT_RE = re.compile(r"#(\d+) (created|already exists)")
#: L157 : un agent (le composeur passe `--from mesh-design`) ne crée pas de
#: lot sans estimation ; forfait d'un test dépendant de l'environnement.
BASE_RED_ESTIMATE = "2h"
#: #8262 (B mty-amh-impl-11) : la preuve structurée notée sur le lot ; seule
#: elle neutralise un rouge en CI (`packet_red.mark_base_red`), pour le même
#: test, la même classe, la base exacte et le même dépôt. Le lot n'est que
#: le suivi. Même préfixe que `packet_red.BASE_RED_PROOF`.
BASE_RED_PROOF = "ameesh-base-red/1 "
_REMOTE_SLUG_RE = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$")


def repo_slug(worktree: Path) -> str:
    """`owner/repo` (minuscules) du dépôt `origin` de l'arbre, "" si illisible."""
    proc = git(worktree, "remote", "get-url", "origin", check=False)
    if proc.returncode != 0:
        return ""
    found = _REMOTE_SLUG_RE.search(_decode(proc.stdout).strip())
    return found.group(1).lower() if found else ""


def base_red_proof(test: str, *, kind: str, base_sha: str, repo: str,
                   driver: str, name: str, carrier: int) -> str:
    """#8262 : la note de preuve d'un rouge de la base (une ligne, JSON)."""
    return BASE_RED_PROOF + json.dumps(
        {"test": test, "kind": kind, "base": base_sha.lower(), "repo": repo,
         "driver": driver, "packet": name, "carrier": carrier},
        ensure_ascii=False, sort_keys=True)
BASE_RED_ESTIMATE_SOURCE = "forfait #8262 : correction d'un test rouge sur la base"


def base_red_lot(test: str, *, name: str, carrier: int, base_sha: str,
                 target: str, kind: str = "", repo: str = "", driver: str = "",
                 sender: str | None = None, log=print) -> int:
    """#8262 : ouvre, ou relance par une note, le lot de déblocage d'un test.

    Une clé durable par test (`paquet-rouge-base:<test>`) : un second rouge
    du même test retrouve le même lot, quel que soit son état. Chaque constat
    y est noté comme preuve structurée (`base_red_proof` : test, classe, base
    exacte, dépôt) ; sans cette note, la CI ne neutralise rien. Rend le numéro du lot, 0 si le
    geste n'a pas abouti (consigné, sans arrêter la composition). Le projet
    est celui du composeur (`work add` sans `--app`), jamais écrit en dur.
    """
    body = (
        "Rouge de la base relevé par le composeur du paquet %s (porteur #%d) : "
        "`%s` est rouge sur la tête composée et sur la base exacte `%s` `%s`, "
        "même classe d'échec, même pilote (`%s`). Canon §3 : un test dépendant "
        "de l'environnement est un défaut du test ; le paquet n'est pas retenu, "
        "aucune unité n'est retirée pour ce rouge. Attendu : corriger le test "
        "(ou la cible) à la source, puis livrer."
        % (name, carrier, test, target, base_sha, driver or "?"))
    actor = ["--actor", sender] if sender else []
    try:
        proc = run_command(
            ["ameesh", "work", "add", "--title",
             "Rouge de la base : %s" % ".".join(test.split(".")[-2:]),
             "--type", "bug", "--priority", "1",
             "--source", "paquet-auto (#8262), rouge de la base",
             "--unique-ref", BASE_RED_REF + test,
             "--estimate", BASE_RED_ESTIMATE,
             "--estimate-source", BASE_RED_ESTIMATE_SOURCE,
             "--see-also", str(carrier), "--body", "-"] + actor,
            input_text=body, timeout=GIT_TIMEOUT)
    except PaquetAutoError as exc:
        log("lot de déblocage de %s non ouvert : %s" % (test, exc))
        return 0
    found = BASE_RED_LOT_RE.search(_output(proc))
    if proc.returncode != 0 or not found:
        log("lot de déblocage de %s non ouvert : %s" % (test, _tail(_output(proc))))
        return 0
    lot = int(found.group(1))
    # création ou relance : la preuve du constat est notée ; le lot garde son
    # état. Une note manquée laisse le suivi sans preuve (rien n'est
    # neutralisé en CI), jamais l'inverse.
    note = base_red_proof(test, kind=kind, base_sha=base_sha, repo=repo,
                          driver=driver, name=name, carrier=carrier)
    try:
        noted = run_command(["ameesh", "work", "note", str(lot), "-"] + actor,
                            input_text=note, timeout=GIT_TIMEOUT)
        if noted.returncode != 0:
            log("preuve du lot #%d non notée : %s" % (lot, _tail(_output(noted))))
    except PaquetAutoError as exc:
        log("preuve du lot #%d non notée : %s" % (lot, exc))
    log("lot de déblocage de %s : #%d (%s)"
        % (test, lot, "relancé" if found.group(2) == "already exists" else "ouvert"))
    return lot


def notify_base_red(name: str, carrier: int, tests: list[str], *,
                    base_sha: str, target: str, kinds: dict | None = None,
                    repo: str = "", driver: str = "",
                    pilot: str = "mesh-design",
                    sender: str | None = None, log=print,
                    open_lot=None) -> str:
    """#8262 : un rouge de la base ne retient pas le paquet ; lot et pilote.

    Chaque test (cinq au plus) reçoit son lot de déblocage (`base_red_lot`,
    injectable par `open_lot`) ; le pilote est prévenu. Rien n'arrête la
    composition : un courrier ou un lot manqué est consigné. Rend le motif
    d'échec du courrier.
    """
    opener = open_lot or base_red_lot
    lots = []
    for test in tests[:5]:
        lot = opener(test, name=name, carrier=carrier, base_sha=base_sha,
                     target=target, kind=(kinds or {}).get(test, ""),
                     repo=repo, driver=driver, sender=sender, log=log)
        lots.append("%s → %s" % (test, ("#%d" % lot) if lot else "lot non ouvert"))
    body = (
        "#%d paquet %s : test(s) rouge(s) sur la tête et sur la base `%s` "
        "(même classe d'échec) : rouge(s) de la base, défaut(s) du test (canon "
        "§3). Aucun retrait pour eux, le paquet continue. Déblocage : %s."
        % (carrier, name, base_sha[:12], " ; ".join(lots) or "aucun"))
    try:
        send_mail(pilot, carrier, body, sender)
    except PaquetAutoError as exc:
        log("courrier de rouge de la base au pilote non envoyé : %s" % exc)
        return str(exc)
    log("courrier de rouge de la base au pilote envoyé (%s)" % pilot)
    return ""


def pr_body(*, name: str, target: str, base_sha: str, carrier: int,
            composition: Composition, candidates: list[Candidate],
            tests: list[TestRun] | None, inclusion_rc: int,
            freeze_seconds: float, composition_text: str = "", head: str = "",
            root: Path | str | None = None,
            freeze_status: str = "green") -> str:
    """Le corps de la PR ; `tests=None` seulement quand aucune série n'a été
    consignée (#7740 : la poussée vient après elles).

    #9953 : titres et lignes recopiés du registre passent par la garde
    confidentialité de l'arbre composé `root` (par défaut celui de ce
    script) : un titre qui cite un client devient « lot #N »."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ameesh import client_privacy
    public = client_privacy.PublicText(str(root or Path(__file__).resolve().parents[1]))
    by_lot = {candidate.lot: candidate for candidate in candidates}
    units = ", ".join("#%d" % unit.lot for unit in composition.units) or "aucun"
    discarded = ", ".join("#%d" % item.lot for item in composition.discarded) or "aucun"
    lines = [
        "ameesh-work: %d" % carrier,
        "",
        "Paquet horaire %s (§12), base `%s` `%s`, **%d unité(s)**."
        % (name, target, base_sha[:12], len(composition.units)),
        "",
        "- Unités : %s." % units,
        "- Écartés : %s." % discarded,
    ]
    # garde illisible : seul le gabarit, déclaré ligne par ligne (porteur,
    # cible, têtes, numéros, « lot #N »), reste lisible ; motifs, titres,
    # lignes de tests et copie de composition sont masqués (revue dev3)
    safe = list(lines)
    for item in composition.discarded:
        detail = (" — " + _one_line(item.detail)) if item.detail else ""
        lines.append("  - #%d : %s%s." % (item.lot, item.reason, detail))
    for unit in composition.units:
        candidate = by_lot.get(unit.lot)
        title = public.title(unit.lot, _one_line(candidate.title if candidate else "")[:160])
        lines.append("- #%d `%s`%s" % (
            unit.lot, unit.source[:12], (": " + title) if title else ""))
        if not title or title == "lot #%d" % unit.lot:
            safe.append(lines[-1])        # « lot #N » : du gabarit, lisible
    if tests is None:
        lines.append("- Tests par unité : aucun résultat consigné dans ce "
                     "corps ; les séries directes jouent avant la poussée "
                     "(#7740).")
        safe.append(lines[-1])
    else:
        lines.append("- Tests locaux : %s." % _tests_summary(tests))
        lines += ["  " + line for line in _inconclusive_lines(tests)]
        lines += ["  " + line for line in _unattributed_lines(tests)]
        lines += _direct_lines(composition, tests)
    freeze_line = (
        "- Freeze-checks : non concluant (%.1f s, délai dépassé, canon §3 : "
        "ne retient ni gel ni paquet)." % freeze_seconds
        if freeze_status == "inconclusive"
        else "- Freeze-checks : vert (%.1f s)." % freeze_seconds)
    footer = [
        "- Contrôle d'inclusion : %s." % ("vert" if inclusion_rc == 0 else "à lire"),
        freeze_line,
        "- Enregistrement ameesh : porteur #%d, cible `%s`, tête `%s`."
        % (carrier, target, head),
        "",
        "Porteur : #%d. CI complète demandée dès la poussée (#4304) ; "
        "« verdict non requis » reste au pilote." % carrier,
        "",
    ]
    lines += footer
    safe += footer
    if composition_text:
        header = ["## Copie de la composition", "",
                  "Copie lisible ; l’instantané ameesh de cette tête fait autorité.", ""]
        lines += header + [composition_text]
        safe += header
    return public.lines("\n".join(lines), safe=safe)


def mail_body(*, name: str, target: str, base_sha: str, carrier: int,
              head: str, branch: str, composition: Composition,
              tests: list[TestRun], inclusion_rc: int, pr_number: int | None,
              pr_url: str, pr_note: str = "",
              report_info: bool = False) -> str:
    units = ", ".join("#%d" % unit.lot for unit in composition.units) or "aucun"
    discarded = "; ".join(
        "#%d (%s)" % (item.lot, item.reason) for item in composition.discarded
    ) or "aucun"
    pr = ("PR #%d %s" % (pr_number, pr_url)) if pr_number else (pr_url or "PR non lue")
    if pr_note:
        # #7754 : la cause d'une mise à jour finale refusée est dite au pilote.
        pr += " ; " + pr_note
    inconclusive = _inconclusive_lines(tests)
    non_section = ("Non concluants (canon §3, consignés) :\n"
                   + "\n".join("  " + line for line in inconclusive)) \
        if inconclusive else "Non concluants : aucun."
    unattributed = _unattributed_lines(tests)
    if unattributed:
        non_section += ("\nRouges de voisins non attribués (#4887) :\n"
                        + "\n".join("  " + line for line in unattributed))
    return """\
Paquet {name} composé sans agent : tête `{head}` sur {target} `{base}` (branche `{branch}`, {pr}).

- Unités ({n}) : {units}.
- Écartés ({d}) : {discarded}.
- Tests locaux : {tests}.
- {direct_note}
- {non_section}
- Inclusion : {inclusion}.
- Gel : `ameesh work milestone` posé sur la tête dès la poussée, ci-full demandée (#4304) ; instantané ameesh du porteur #{carrier}, tête `{head}`.

{next_step}
""".format(
        name=name, head=head, target=target, base=base_sha[:12],
        branch=branch, pr=pr, n=len(composition.units), units=units,
        d=len(composition.discarded), discarded=discarded,
        tests=_tests_summary(tests), direct_note=_direct_note(composition, tests),
        non_section=non_section,
        inclusion="vert" if inclusion_rc == 0 else "à lire",
        carrier=carrier,
        next_step=("Le composeur horaire poursuit la publication et traite les demandes "
                   "de geste séparément." if report_info else
                   "« Verdict non requis » reste ton geste ; aucune fusion sur %s." % target),
    )


# ---------------------------------------------------------------------------
# Rejeu (témoin)
# ---------------------------------------------------------------------------


def parse_composition_table(text: str) -> list[tuple[list[int], str]]:
    """[(lots, source)] de la table `## Composition` d'un manifeste.

    Seule la forme du gabarit #3629 est lue (colonnes `lot(s)`, `source`,
    `commit`) ; toute autre table est ignorée.
    """
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip().startswith("## Composition"):
            start = index
            break
    if start is None:
        raise InputError("manifeste de rejeu : aucune section `## Composition`")
    header = None
    for index in range(start, len(lines)):
        if lines[index].strip().startswith("|"):
            header = [cell.strip().lower() for cell in lines[index].strip().strip("|").split("|")]
            if any("lot" in cell for cell in header) \
                    and any("source" in cell for cell in header):
                start = index + 2
                break
            header = None
    if header is None:
        raise InputError("manifeste de rejeu : table `## Composition` introuvable")
    rows: list[tuple[list[int], str]] = []
    for line in lines[start:]:
        if not line.strip().startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        lots = [int(found) for found in re.findall(r"#(\d+)", cells[1])]
        source_match = SHA_RE.search(cells[2])
        if not lots or not source_match:
            raise InputError("manifeste de rejeu : ligne de composition illisible : %s"
                             % line)
        rows.append((lots, source_match.group(0)))
    if not rows:
        raise InputError("manifeste de rejeu : table de composition vide")
    return rows


def _legacy_error_discards(payload: dict) -> list[Discarded]:
    """Les `errors` du format antérieur à #3813, quand ils nomment un lot."""
    out: list[Discarded] = []
    for text in payload.get("errors") or []:
        match = re.match(r"^\s*[#!](\d+)\s*:?\s*(.*)$", str(text))
        if not match:
            raise PaquetAutoError(
                "--candidates-json : erreur globale, la liste n'est pas "
                "utilisable : %s" % text)
        out.append(Discarded(
            int(match.group(1)), "erreur paquet-candidats, jamais composé",
            " ".join(match.group(2).split()) or str(text)))
    return out


def check_replay_admission(specs: list[tuple[list[int], str]], payload: dict,
                           base_sha: str, repo: Path) -> None:
    """#3813 : aucune unité du manifeste n'est en erreur ou hors des prêts."""
    stated = str(payload.get("base") or "").strip()
    if stated:
        resolved = rev(repo, stated)
        if resolved and resolved != base_sha:
            raise InputError(
                "--candidates-json : base %s, rejeu sur %s"
                % (resolved[:12], base_sha[:12]))
        if not resolved and not (stated.startswith(base_sha)
                                 or base_sha.startswith(stated)):
            raise InputError(
                "--candidates-json : base %r, rejeu sur %s"
                % (stated, base_sha[:12]))
    errors = _errors_by_lot(payload)
    if not errors:
        errors = _legacy_error_discards(payload)
    by_lot = {item.lot: item for item in errors}
    ready = {int(lot) for lot in payload.get("ready") or []}
    for lots, _source in specs:
        for lot in lots:
            if lot in by_lot:
                raise PaquetAutoError(
                    "rejeu refusé : #%d est en erreur dans paquet-candidats "
                    "(jamais composé) : %s"
                    % (lot, by_lot[lot].detail or by_lot[lot].reason))
            if lot not in ready:
                raise PaquetAutoError(
                    "rejeu refusé : #%d n'est pas dans la liste des lots prêts "
                    "de --candidates-json" % lot)


def replay(repo: Path, reference: str, name: str, base: str, *,
           compose_script: Path | None = None, keep: bool = False,
           candidates_json: Path | None = None, log=print,
           target: str | None = None, carrier: int = 0) -> int:
    """Rejoue un manifeste gelé et compare l'arbre obtenu à celui de `reference`."""
    ref = rev(repo, reference)
    if ref is None:
        raise InputError("référence %r introuvable" % reference)
    manifest_path = manifest_rel(name)
    manifest_text = composition_text(repo, ref, name, target=target, carrier=carrier)
    specs = parse_composition_table(manifest_text)
    base_sha = rev(repo, base)
    if base_sha is None:
        raise InputError("base %r introuvable" % base)
    if candidates_json is not None:
        try:
            payload = json.loads(Path(candidates_json).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InputError(
                "--candidates-json %s illisible : %s" % (candidates_json, exc)) from exc
        if not isinstance(payload, dict):
            raise InputError("--candidates-json : un objet JSON attendu")
        check_replay_admission(specs, payload, base_sha, repo)
    branch = "tmp/paquet-auto-rejeu-%d" % os.getpid()
    worktree = make_worktree(repo, base_sha, branch)
    try:
        script = compose_script or (worktree / COMPOSE_SCRIPT)
        if not Path(script).is_file():
            raise PaquetAutoError("%s introuvable pour le rejeu" % script)
        for lots, source in specs:
            candidate = Candidate(lot=lots[0], source=source)
            ensure_source(worktree, candidate)
            cmd = [project_python(worktree), str(script), "--repo", str(worktree),
                   "--source", candidate.source]
            for lot in lots:
                cmd += ["--lot", str(lot)]
            proc = run_command(cmd, cwd=worktree, timeout=DEFAULT_TIMEOUT,
                               env=python_env(worktree))
            if proc.returncode != 0:
                raise PaquetAutoError(
                    "rejeu : composition de %s refusée : %s"
                    % ("/".join("#%d" % lot for lot in lots), _tail(_output(proc))))
            log("rejeu : %s ← %s" % ("/".join("#%d" % lot for lot in lots),
                                     candidate.source[:12]))
        parents = out(repo, "rev-list", "--parents", "-n", "1", ref).split()[1:]
        historical = (len(parents) == 1 and
            out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", ref)
                .splitlines() == [manifest_path])
        if historical:
            path = worktree / manifest_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(manifest_text, encoding="utf-8")
            git(worktree, "add", "--", manifest_path)
            proc = git(worktree, "commit", "-m",
                       "paquet %s : manifeste de rejeu (%s)" % (name, ref[:12]),
                       check=False)
            if proc.returncode != 0:
                raise PaquetAutoError(
                    "rejeu : commit du manifeste : %s" % _decode(proc.stderr).strip())
        head = rev(worktree, "HEAD")
        got = tree_of(worktree, "HEAD")
        expected = tree_of(repo, ref)
        if got is None or expected is None:
            raise PaquetAutoError("rejeu : arbre illisible")
        if got != expected:
            diff = git(worktree, "diff", "--stat", ref, "HEAD", check=False)
            raise PaquetAutoError(
                "rejeu : arbre différent de %s\nattendu %s\nobtenu  %s\n%s"
                % (ref[:12], expected, got, _decode(diff.stdout).strip()))
        log("rejeu conforme : tête %s, arbre %s = %s" % (head[:12], got, ref[:12]))
        return 0
    finally:
        if keep:
            log("worktree de rejeu conservé : %s" % worktree)
        else:
            remove_worktree(repo, worktree)
            git(repo, "branch", "-D", branch, check=False)


# ---------------------------------------------------------------------------
# Flux normal
# ---------------------------------------------------------------------------


def _write_id_file(path: Path, lots) -> None:
    path.write_text("\n".join("#%d" % lot for lot in lots) + ("\n" if lots else ""),
                    encoding="utf-8")


def keep_tested(repo: Path, carrier: int, name: str, base_sha: str, head: str,
                *, tests: str = "", sender: str | None = None) -> str:
    """#4237 : la tête testée survit au refus de geste.

    Poussée sous une réf réservée (lisible depuis l'hôte du détenteur courant)
    et dite au journal du porteur, avec le résumé des tests par unité (le
    manifeste poussé avant eux ne les porte pas, #4304) ; le tic du détenteur
    finit la publication par `--publish` sans retester. Rien ici ne lève : le
    refus d'origine reste l'erreur rendue.
    """
    ref = TESTED_REF_PREFIX + name
    proc = git(repo, "push", "origin", "+%s:%s" % (head, ref),
               check=False)
    if proc.returncode != 0:
        print("tête testée %s non poussée (%s) : le détenteur recompose"
              % (head[:12], _tail(_decode(proc.stderr), 5)), file=sys.stderr)
        ref = "-"
    else:
        print("tête testée %s gardée sous %s" % (head[:12], ref), flush=True)
    mark = "%sbase=%s tête=%s réf=%s" % (TESTED_MARK, base_sha, head, ref)
    if tests:
        mark += " tests=%s" % tests
    # Le tic peut réécrire la marque si cette première note échoue.
    print(mark, flush=True)
    cmd = ["ameesh", "work", "note", str(carrier), mark]
    if sender:
        cmd += ["--actor", sender]
    try:
        noted = run_command(cmd, cwd=repo, timeout=GIT_TIMEOUT)
    except PaquetAutoError as error:
        print("marque de tête testée non écrite : %s" % error, file=sys.stderr)
        return ref
    if noted.returncode != 0:
        print("marque de tête testée non écrite : %s" % _tail(_output(noted), 5),
              file=sys.stderr)
    return ref


def check_chain(repo: Path, head: str, base_sha: str, rel: str,
                candidates: list[Candidate], *, target: str | None = None,
                carrier: int = 0) -> list[tuple[list[int], str]]:
    """#4237 : la tête testée est-elle publiable telle quelle sur `base_sha` ?

    Une chaîne de fusions (premier parent), éventuellement surmontée du seul
    manifeste historique, qui
    part de la tête fraîche de la cible ; une fusion par ligne de la table
    `## Composition`, dans l'ordre, son second parent égal à la source de la
    ligne et à la source de chacun de ses lots dans la liste calculée (la tête
    gelée enregistrée, ou sa remise), et son **arbre** égal à la fusion
    déterministe de ses deux parents (`git merge-tree --write-tree`, la même
    stratégie que `paquet-compose`) : un contenu glissé dans une fusion aux
    parents conformes est refusé. Rend la table ; sinon `ChainRefused`.
    """
    # Historical packets carry one metadata commit; current packets end at
    # the final unit merge. Validate every merge in either representation.
    end = head
    parents = out(repo, "rev-list", "--parents", "-n", "1", head).split()[1:]
    if len(parents) == 1:
        files = out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r",
                    head).splitlines()
        if files != [rel]:
            raise ChainRefused("la tête %s n'est pas le seul commit du manifeste %s"
                               % (head[:12], rel))
        end = parents[0]
    try:
        name = Path(rel).stem.removeprefix("integration-paquet-")
        specs = parse_composition_table(composition_text(
            repo, head, name, target=target, carrier=carrier))
    except InputError as error:
        raise ChainRefused(str(error)) from error
    lines = out(repo, "rev-list", "--first-parent", "--parents", "--reverse",
                "%s..%s" % (base_sha, end), check=False).splitlines()
    merges = [line.split() for line in lines]
    if not merges or len(merges[0]) < 2 or merges[0][1] != base_sha:
        raise ChainRefused("tête %s composée sur une autre base que la tête "
                           "de la cible %s" % (head[:12], base_sha[:12]))
    if len(merges) != len(specs) or any(len(merge) != 3 for merge in merges):
        raise ChainRefused("%d commit(s) sous le manifeste pour %d unité(s) : "
                           "une fusion à deux parents par unité attendue"
                           % (len(merges), len(specs)))
    by_lot = {candidate.lot: candidate for candidate in candidates}
    for (lots, source), merge in zip(specs, merges):
        second = merge[2]
        merged = git(repo, "merge-tree", "--write-tree", merge[1], second, check=False)
        tree = _decode(merged.stdout).split("\n", 1)[0].strip()
        if merged.returncode != 0 or tree != tree_of(repo, merge[0]):
            raise ChainRefused("fusion %s : arbre différent de la fusion propre de "
                               "ses parents (%s)" % (merge[0][:12],
                                                    "conflit" if merged.returncode
                                                    else (tree[:12] or "?")))
        if not second.startswith(source.lower()):
            raise ChainRefused("fusion %s : second parent %s, manifeste %s"
                               % (merge[0][:12], second[:12], source[:12]))
        for lot in lots:
            candidate = by_lot.get(lot)
            if candidate is None:
                raise ChainRefused("#%d n'est plus prêt sur %s" % (lot, base_sha[:12]))
            if (rev(repo, candidate.source) or candidate.source) != second:
                raise ChainRefused("#%d : source enregistrée %s, composée %s"
                                   % (lot, candidate.source[:12], second[:12]))
    return specs


def publish_tested(args: argparse.Namespace) -> int:
    """#4237 : publier une tête testée gardée, sans retester."""
    repo = Path(args.repo).resolve()
    validate_name(args.name)
    validate_target(repo, args.target)
    if args.carrier <= 0:
        raise InputError("--carrier : un identifiant de lot positif attendu")
    branch = package_branch(args.name)
    validate_branch(repo, branch, "--name")
    rel = manifest_rel(args.name)
    # #6563 : la publication d'une tête testée écrit la branche du porteur et
    # demande sa ci-full ; elle prend le même bail de composition du porteur
    # qu'une composition, pour qu'un second composeur ne travaille pas dessus.
    claim = CompositionClaim(repo, args.carrier, args.name).start()
    # un refus avant la publication (garde, tête, chaîne) ne doit pas
    # laisser le bail du porteur tenu jusqu'à la fin du processus.
    try:
        def guard() -> None:
            claim.require()
            check_epoch(args.carrier, repo)
            check_carrier_open(repo, args.carrier)

        guard()
        fetched = git(repo, "fetch", "--no-tags", "origin", args.publish, check=False,
                      timeout=GIT_TIMEOUT)
        head = rev(repo, "FETCH_HEAD") if fetched.returncode == 0 else rev(repo, args.publish)
        if not head:
            raise ChainRefused("tête testée %s introuvable (ni sur origin ni ici)"
                               % args.publish)
        # la réf est mobile : seule la tête attestée par la marque est publiée
        if head != args.publish_sha:
            raise ChainRefused("%s désigne %s, la marque de tests atteste %s"
                               % (args.publish, head[:12], args.publish_sha[:12]))
        base_sha = fresh_base(repo, args.target)
        print("paquet %s : publication de la tête testée %s sur %s %s"
              % (args.name, head, args.target, base_sha), flush=True)
        # #4304 : la tête est poussée, enregistrée et gelée avant ses tests ; seule
        # la fin reste due, sur la branche du paquet qui la désigne toujours
        remote_sha = remote_branch(repo, branch)
        if remote_sha:
            git(repo, "fetch", "--no-tags", "origin", branch, check=False)
            remote_sha = rev(repo, "origin/" + branch) or remote_sha
        if remote_sha != head:
            raise ChainRefused("%s sur origin désigne %s, pas la tête testée %s"
                               % (branch, (remote_sha or "rien")[:12], head[:12]))
        worktree = Path(tempfile.mkdtemp(prefix="paquet-auto-publie-",
                                         dir=str(temporary_parent())))
        worktree.rmdir()
        reader = Path(tempfile.mkdtemp(prefix="paquet-auto-base-",
                                       dir=str(temporary_parent())))
        reader.rmdir()
        tmp = tempfile.TemporaryDirectory(prefix="paquet-auto-", dir=str(temporary_parent()))
        success = False
    except BaseException:
        claim.stop()
        raise
    try:
        git(repo, "worktree", "add", "--detach", str(worktree), head)
        git(repo, "worktree", "add", "--detach", str(reader), base_sha)
        ready_out = Path(tmp.name) / "prets.txt"
        # la liste calculée par le code de la cible, à sa tête (comme à la composition)
        candidates, _payload = compute_candidates(reader, args.target, base_sha, ready_out)
        specs = check_chain(worktree, head, base_sha, rel, candidates,
                            target=args.target, carrier=args.carrier)
        print("chaîne vérifiée : %d unité(s) sur %s" % (len(specs), base_sha[:12]),
              flush=True)
        units = "\n".join("- %s `%s`" % (", ".join("#%d" % lot for lot in row_lots),
                                         source[:12]) for row_lots, source in specs)
        contract_note = "Repli legacy : aucun résultat de contrats réutilisé."
        if publication_policy(args) != "legacy":
            report = prepublication_contracts(
                worktree, base=base_sha, budget=contract_budget(args), guard=guard,
                expected_head=head, parallel=getattr(args, "tests_parallel", DEFAULT_PARALLEL),
                carrier=args.carrier, project=getattr(args, "pause_project", "") or "", target=args.target)
            record_contract_result(worktree, args.carrier, report, base=base_sha, target=args.target)
            from ameesh.packet_contract_proof import projection
            contract_state = projection(report, base=base_sha, target=args.target)["result"]["state"]
            contract_note = "Contrats de reprise : " + contract_state
            if contract_state == "red":
                # Returning PUBLISH_REFUSED enters the scheduler's existing
                # recomposition path, where contract_red attributes/removes.
                raise ChainRefused("contrats rouges sur la tête reprise : recomposer pour attribution")
        origin = ("Tête `%s` poussée et gelée par un détenteur précédent du bail, "
                  "fin publiée par reprise (#4237), tests par unité non rejoués : "
                  "leur qualification reste celle du journal d'origine du porteur #%d "
                  "et n'est pas déduite de cette reprise." % (head[:12], args.carrier)) + " " + contract_note
        guard()
        # #6579 : les contrats de reprise peuvent durer ; relire les gels
        # sur la base exacte avant tout geste de publication de la tête testée.
        fresh, _ = compute_candidates(
            reader, args.target, base_sha, Path(tmp.name) / "prets-relus.txt")
        changes = changed_units(
            [Unit(lot, rev(worktree, source) or source, "")
             for lots, source in specs for lot in lots],
            {candidate.lot: candidate.source for candidate in fresh})
        if changes:
            raise ChainRefused(
                "gel changé avant publication : %s ; recomposer"
                % "; ".join("#%d : %s" % (item.lot, item.reason)
                            for item in changes))
        state = pull_request_state(worktree, branch)
        pr_number: int | None = None
        pr_url = ""
        body_failure = ""
        if state and state != "OPEN":
            body_failure = "corps de PR non mis à jour (PR %s)" % state.lower()
            print("PR %s : corps non mis à jour" % state.lower(), flush=True)
        else:
            body = "\n".join([
                "ameesh-work: %d" % args.carrier, "",
                "Paquet horaire %s (§12), base `%s` `%s`, **%d unité(s)**."
                % (args.name, args.target, base_sha[:12], len(specs)), "",
                units, "", origin, "",
                "- Contrôle d'inclusion : vert.",
                "- Enregistrement ameesh : porteur #%d, cible `%s`, tête `%s`."
                % (args.carrier, args.target, head), "",
                "## Copie de la composition", "",
                "Copie lisible ; l’instantané ameesh de cette tête fait autorité.",
                "", composition_text(repo, head, args.name,
                                     target=args.target, carrier=args.carrier), "",
                "Porteur : #%d. « Verdict non requis » et CI complète restent au pilote."
                % args.carrier, ""])
            pr_number, pr_url, body_failure = update_pull_request_body(
                worktree, branch, args.target,
                "Paquet %s — %d unités sur %s %s" % (
                    args.name, len(specs), args.target, base_sha[:12]), body)
            if body_failure:
                print(body_failure, flush=True)
        note = ("paquet %s : fin publiée par scripts/paquet-auto.py --publish (#4237) "
                "sur la tête poussée %s, tests par unité non rejoués (qualification "
                "au journal d'origine) ; instantané du porteur"
                % (args.name, head[:12]))
        if body_failure:
            note += " ; " + body_failure
        print(note_carrier(worktree, args.carrier, note), flush=True)
        check_pause(worktree, getattr(args, "pause_project", "") or "", args.target)
        # #8290 : clos pendant la publication : pas de ci-full
        check_carrier_open(repo, args.carrier)
        print(request_full_ci(worktree, args.carrier, head), flush=True)
        pr = ("PR #%d %s" % (pr_number, pr_url)) if pr_number else (pr_url or "PR non lue")
        if body_failure:
            pr += " ; " + body_failure
        mail = "\n".join([
            "Paquet %s publié sans retester : tête `%s` sur %s `%s` (branche `%s`, %s)."
            % (args.name, head, args.target, base_sha[:12], branch, pr), "",
            units, "", origin, "",
            ("Le composeur horaire poursuit la publication et signale séparément "
             "les gestes nécessaires." if getattr(args, "report_info", False) else
             "« Verdict non requis » et la ci-full restent tes gestes ; aucune "
             "fusion sur %s." % args.target), ""])
        try:
            send_mail(args.pilot, args.carrier, mail, getattr(args, "sender", None),
                      info=getattr(args, "report_info", False))
        except PaquetAutoError as error:
            print("courrier non envoyé : %s\n\n%s" % (error, mail), file=sys.stderr)
            raise
        print("courrier envoyé à %s" % args.pilot, flush=True)
        if args.publish.startswith(TESTED_REF_PREFIX):
            git(repo, "push", "origin", ":" + args.publish, check=False)
        success = True
        return 0
    finally:
        remove_worktree(repo, reader)
        shutil.rmtree(reader, ignore_errors=True)
        tmp.cleanup()
        if success and not args.keep_worktree:
            remove_worktree(repo, worktree)
        elif not success:
            print("worktree conservé pour diagnostic : %s" % worktree, file=sys.stderr)
        claim.stop()


def compose_packet(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    validate_name(args.name)
    validate_target(repo, args.target)
    if args.carrier <= 0:
        raise InputError("--carrier : un identifiant de lot positif attendu")
    check_exclude_reasons(list(getattr(args, "exclude", None) or []),
                          list(getattr(args, "exclude_reason", None) or []))
    branch = package_branch(args.name)
    validate_branch(repo, branch, "--name")
    rel = manifest_rel(args.name)
    # #6563 : le bail partagé du porteur vérifie, avant chaque geste, que
    # cette composition est toujours la seule sur #carrier ; l'époque du bail
    # du rôle (#4113) reste vérifiée par `check_epoch` pour les gestes base.
    claim: CompositionClaim | None = None
    base_guard = (lambda: check_epoch(args.carrier, repo)) \
        if not args.no_packet_record else None

    def guard() -> None:
        if claim is not None:
            claim.require()
        if base_guard is not None:
            base_guard()
        if not args.no_packet_record:
            # #8290 : un porteur clos pendant la composition arrête tout geste
            check_carrier_open(repo, args.carrier)

    if base_guard is not None:
        base_guard()
    # #4329 : le verrou par nom de paquet est pris avant toute lecture d'état
    # et toute suppression de worktree. Une composition vivante du même paquet
    # le tient : on refuse au lieu de prendre son worktree pour celui d'une
    # tentative précédente ; aucun geste (porteur, branche) n'est fait avant.
    lock = PackageLock(repo, args.name)
    lock.acquire()
    try:
        # #6563 : le bail partagé du porteur est pris avant toute lecture ou
        # écriture de la branche. Il couvre la composition réelle (pas les
        # modes de contrôle) et il est renouvelé par l'enfant détenteur ; un
        # second composeur — le tic, un agent désigné — est refusé ici (rc 3).
        if not args.no_packet_record:
            claim = CompositionClaim(repo, args.carrier, args.name).start()
        base_sha = fresh_base(repo, args.target)
        print("paquet %s : base %s %s"
              % (args.name, args.target, base_sha), flush=True)
        remote_sha: str | None = None
        if not args.no_packet_record:
            remote_sha = remote_branch(repo, branch)
            if remote_sha and not args.force:
                raise InputError(
                    "%s existe déjà sur origin (%s) : un paquet n'est pas réécrit "
                    "sans --force (recomposition) ; choisir un autre --name ou "
                    "inspecter la PR en cours" % (branch, remote_sha[:12]))
            if remote_sha:
                git(repo, "fetch", "--no-tags", "origin", branch, check=False)
                remote_sha = rev(repo, "origin/" + branch) or remote_sha
                # #10517 : une recomposition ne perd jamais en silence un
                # commit posé en avant sur la branche (correction du pilote) :
                # elle refuse et le nomme, sauf abandon explicite.
                ahead = forward_commits(repo, base_sha, remote_sha)
                if ahead and not getattr(args, "drop_forward", False):
                    raise ForwardCommits(
                        "%s porte %d commit(s) hors des unités composées : %s ; "
                        "une recomposition les perdrait (#10517). Les rejouer "
                        "dans un lot (ou sur la tête recomposée), ou relancer "
                        "avec --drop-forward pour les abandonner"
                        % (branch, len(ahead),
                           ", ".join("%s « %s »" % (sha[:12], subject)
                                     for sha, subject in ahead)))
                for sha, subject in ahead:
                    print("--drop-forward : commit en avant %s « %s » abandonné"
                          % (sha[:12], subject), flush=True)
            ensure_carrier_branch(repo, args.carrier, branch, args.target)
        if args.force:
            clear_local_branch(repo, branch, log=lambda line: print(line, flush=True))
        stale = prune_stale_worktrees(repo, args.keep_failed_hours)
        for path in stale:
            print("worktree d'échec purgé : %s" % path, flush=True)
        worktree = make_worktree(repo, base_sha, branch)
        # #10223 : le cache des séries survit aux recompositions de ce
        # lancement (et, sous `<état>/paquet-series`, aux lancements suivants
        # du même hôte). Ses entrées sont lues à la première série.
        series_cache = SeriesCache(
            worktree, log=lambda line: print(line, flush=True))
        # #6566 : worktree de lecture à la base, créé à la première relecture
        # du gel avant poussée (le worktree composé porte le code des unités).
        reader: Path | None = None
        keep_worktree = bool(args.keep_worktree)
        success = False
        empty = False
        tmp = tempfile.TemporaryDirectory(prefix="paquet-auto-",
                                          dir=str(temporary_parent()))
        # #10657 : la passe de contrats déportée, jouée pendant les séries
        contracts_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="paquet-contrats")
    except BaseException:
        if claim is not None:
            claim.stop()
        lock.release()
        raise
    try:
        ready_out = Path(tmp.name) / "prets.txt"
        if guard is not None:
            guard()
        candidates, payload = compute_candidates(
            worktree, args.target, base_sha, ready_out,
            # #7989 : le calcul de la composition réelle note les validés en
            # attente ; un calcul de contrôle (`--no-packet-record`) n'écrit rien.
            note_waiting=not getattr(args, "no_packet_record", False))
        listed = list(candidates)
        errors = error_discards(payload)
        error_lots = {item.lot for item in errors}
        # #3845/#4201 : un lot retiré sur un rouge de ci-full (paquet-horaire.py,
        # unité nommée par #3801) ou par le pilote n'est pas recomposé ; il reste
        # au manifeste, avec le vrai motif quand `--exclude-reason` le donne.
        requested = list(getattr(args, "exclude", None) or [])
        excluded_discards = exclude_discards(
            requested, list(getattr(args, "exclude_reason", None) or []),
            error_lots)
        excluded = [item.lot for item in excluded_discards]
        if excluded:
            candidates = [candidate for candidate in candidates
                          if candidate.lot not in set(excluded)]
            errors = errors + excluded_discards
            error_lots |= set(excluded)
        # #3256 C : deux paquets parallèles partent de la même liste prête ;
        # `--only` borne celui-ci à son groupe. Tout lot prêt hors du groupe
        # est écrit « écarté » dans ce manifeste (motif vrai), jamais composé
        # dans les deux paquets.
        only = {int(lot) for lot in (getattr(args, "only", None) or [])}
        if only:
            present = {candidate.lot for candidate in candidates}
            # #3256 C : un lot du groupe qui n'est plus prêt (gel, avis,
            # conflit) est **écarté avec son motif**, pas une erreur d'entrée :
            # `resume` et `recompose` repassent le même groupe, et un refus
            # garderait la cible réservée avec MARK_STUCK (avis auditeur B2).
            by_lot = {int(entry.get("work_item") or 0): entry
                      for entry in payload.get("candidates") or []}
            missing = sorted(only - present - set(excluded) - error_lots)
            for lot in missing:
                entry = by_lot.get(lot) or {}
                causes = ", ".join(str(cause.get("code") or "")
                                   for cause in entry.get("causes") or ()
                                   if cause.get("code"))
                detail = (str(entry.get("error") or "").strip()
                          or causes or "lot absent de la liste calculée")
                errors.append(Discarded(
                    lot,
                    (PARALLEL_GROUP_NOT_READY if entry else PARALLEL_GROUP_GONE),
                    detail))
            outside = [candidate for candidate in candidates
                       if candidate.lot not in only]
            if outside:
                candidates = [candidate for candidate in candidates
                              if candidate.lot in only]
                errors = errors + [
                    Discarded(candidate.lot, PARALLEL_EXCLUDE_REASON,
                              "--only, second paquet parallèle (#3256 C)")
                    for candidate in outside]
        # #4581 : une recomposition après un rouge garde les membres de la
        # composition précédente, moins les exclus, à leur source composée.
        # #9889 : un P1 devenu prêt depuis le début de la composition, avant le
        # départ de sa ci-full, est admis avec eux s'il fusionne proprement sur
        # la base ; les P2/P3, les P1 déjà considérés au départ, ceux validés
        # après le départ de la ci-full et les conflits vont à la coupure
        # suivante, nommés aux écartés (le contrôle d'inclusion lit ce motif).
        keep = str(getattr(args, "keep_composition", None) or "")
        admitted_lots: list[int] = []
        kept_sources: dict[int, str] = {}
        refreshed_lots = [int(lot) for lot in getattr(args, "refresh", None) or ()]
        if keep:
            specs, prior_discarded = composition_snapshot(
                repo, keep, args.name, target=args.target,
                carrier=args.carrier)
            kept_sha = rev(repo, keep) or ""
            kept_ci = kept_ci_started(worktree, args.carrier, kept_sha)
            candidates, kept_discards = keep_composition(
                candidates, specs, worktree=worktree,
                already_discarded={item.lot for item in errors},
                prior_discarded=prior_discarded, base=base_sha,
                kept_ci=kept_ci, refresh=refreshed_lots)
            kept_sources = {lot: source for lots, source in specs for lot in lots}
            member_lots = {lot for lots, _source in specs for lot in lots}
            admitted_lots = [candidate.lot for candidate in candidates
                             if candidate.lot not in member_lots]
            for candidate in candidates:
                if candidate.lot not in admitted_lots:
                    continue
                print("admis #%d : P1 (%s) prêt depuis le début de la "
                      "composition, avant le départ de sa ci-full, fusion "
                      "propre sur %s ; la règle « %s » ne s'applique pas "
                      "(même passe de contrats et de tests ciblés)"
                      % (candidate.lot, candidate.state or "état inconnu",
                         base_sha[:12], KEEP_READY_REASON), flush=True)
            errors = errors + kept_discards
        if excluded and not getattr(args, "local", False) \
                and not getattr(args, "no_packet_record", False):
            # #10822 : la liste calculée refuse la tête retirée jusqu'à ce que
            # le lot en change ; écrite avant la composition, même si elle
            # n'aboutit qu'à une composition vide (paquet rouge abandonné).
            remember_withdrawals(
                worktree, excluded, payload=payload,
                sources=discarded_sources(payload, listed, excluded),
                target=args.target, package=args.name,
                sender=getattr(args, "sender", None),
                kept_sources=kept_sources)
        if not args.no_packet_record:
            # #8290 : une unité déjà portée par un autre paquet ouvert n'entre
            # pas dans celui-ci (h-20261126-01/02 : #8285 dans deux paquets).
            candidates, elsewhere = carried_elsewhere(repo, args.carrier, candidates)
            errors = errors + elsewhere
        for item in errors:
            print("écarté #%d : %s — %s"
                  % (item.lot, item.reason, item.detail), flush=True)
        print("liste calculée : %d lot(s) prêt(s), %d en attente, %d en erreur"
              % (len(candidates), len(payload.get("waiting") or []),
                 len(errors)), flush=True)
        if not candidates:
            print("aucun lot prêt : rien à composer", flush=True)
            success = True
            empty = True
            return 0
        compose_script = worktree / COMPOSE_SCRIPT
        if not compose_script.is_file():
            raise PaquetAutoError("%s absent de l'arbre %s"
                                  % (COMPOSE_SCRIPT, worktree))
        # #5084 : une unité qui contient un lot écarté le porterait au paquet
        removed_sources = discarded_sources(
            payload, listed, [item.lot for item in errors])
        composition = compose_candidates(
            worktree, candidates, args.carrier,
            compose_script=compose_script,
            record_package=not args.no_packet_record,
            expect_pushed=remote_sha or "", removed=removed_sources,
            guard=guard,
            contract_date=getattr(args, "contract_date", "") or "")
        # #9889 : ne nommer au manifeste que les P1 admis effectivement
        # composés (un conflit avec une autre unité les écarte).
        composed_lots = {unit.lot for unit in composition.units}
        composition.admitted = [lot for lot in admitted_lots
                                if lot in composed_lots]
        if not composition.units:
            print("aucune unité composée : %s"
                  % ", ".join("#%d (%s)" % (item.lot, item.reason)
                              for item in composition.discarded), flush=True)
            success = True
            empty = True
            return 0
        runs: list[TestRun] = []
        freeze_seconds = 0.0
        freeze_status = "green"
        recomp = 0
        guard_recomp = 0
        # #4304/#7740 : la tête est poussée, gelée et sa ci-full demandée après
        # les contrats et les séries directes sur le préfixe de chaque unité,
        # avant la CI. Un rouge retire l'unité et la tête recomposée est la
        # seule poussée (aucun bail à remplacer).
        lease = remote_sha
        pushed = ""
        pr_number: int | None = None
        pr_url = ""
        inclusion_rc = 0
        head = ""
        composition.discarded = errors + composition.discarded
        ready_count = len([lot for lot in (payload.get("ready") or [])
                           if int(lot) not in error_lots])
        expected_file = Path(tmp.name) / "attendus.txt"
        # #4463 : l'échéance totale des séries d'unités, recompositions comprises.
        # #9820 : elle part après la passe des contrats, qui a son propre budget
        # (`--contracts-budget`) ; armée avant, elle laissait les contrats en
        # consommer l'essentiel et les dernières unités ne partaient plus
        # (h-20261204-14 : 1010 s de contrats sur 1800 s, deux unités coupées et
        # deux jamais lancées). Le temps des séries est cumulé (`series_spent`) :
        # une recomposition ne redonne pas un budget neuf, et la passe de
        # contrats de chaque tentative reste hors de ce cumul.
        budget = int(getattr(args, "tests_budget", 0) or 0)
        series_spent = 0.0

        # #10657 : la passe de contrats déportée relit la garde depuis son fil,
        # pendant que les séries la relisent depuis les leurs
        guard_lock = threading.Lock()

        def contracts_guard() -> None:
            if guard is not None:
                with guard_lock:
                    guard()

        def tests_guard() -> None:
            contracts_guard()
            if pushed:
                watch_carrier(worktree, branch)

        def title() -> str:
            return "Paquet %s — %d unités sur %s %s" % (
                args.name, len(composition.units), args.target, base_sha[:12])

        def body(tests: list[TestRun] | None) -> str:
            return pr_body(name=args.name, target=args.target, base_sha=base_sha,
                           carrier=args.carrier, composition=composition,
                           candidates=candidates, tests=tests,
                           inclusion_rc=inclusion_rc,
                           freeze_seconds=freeze_seconds,
                           freeze_status=freeze_status,
                           composition_text=manifest_text, head=head,
                           root=worktree)

        def freeze_changes() -> list[Discarded]:
            """#6566 : relit le gel des unités sur la base, juste avant la poussée.

            `paquet-candidats` refuse un code qui n'est pas la tête de la cible
            (#3782) : l'arbre composé ne convient pas, d'où le worktree de
            lecture à `base_sha`, créé une fois pour tout le lancement. #6981 :
            une cible avancée par les seuls atterrissages de coupure ne refuse
            pas la relecture (§12), avant comme après la poussée.
            """
            nonlocal reader
            if reader is None:
                reader = reader_worktree(repo, base_sha)
            refreshed = Path(tmp.name) / "prets-relus.txt"
            fresh, _ = compute_candidates(reader, args.target, base_sha,
                                          refreshed, tolerate_landing=True)
            return changed_units(composition.units,
                                 {candidate.lot: candidate.source
                                  for candidate in fresh})

        def empty_after_recomposition(why: str) -> int:
            """Aucune unité après recomposition : le paquet poussé est retiré."""
            nonlocal success, empty
            if pushed:
                for line in withdraw_packet(
                        worktree, args.carrier, pr_number,
                        "Paquet %s : aucune unité après recomposition (%s), PR "
                        "close par scripts/paquet-auto.py (#4304)."
                        % (args.name, why)):
                    print("retrait du paquet poussé : %s" % line,
                          file=sys.stderr, flush=True)
            print("aucune unité après recomposition : %s"
                  % ", ".join("#%d" % item.lot
                              for item in composition.discarded), flush=True)
            success = True
            empty = True
            return 0

        def remove_and_recompose(faulty: list[int], removals: list[Removal],
                                 why: str, runs: list[TestRun] = (),
                                 by_client_guard: bool = False) -> int | None:
            """Retire les unités fautives, prévient leurs auteurs et recompose.

            `why` nomme le contrôle rouge (tests par unité, garde #9934) ; rend
            un code de sortie quand la recomposition ne laisse aucune unité,
            sinon None. Chaque contrôle a sa recomposition : un retrait par la
            garde n'épuise pas le retrait d'un rouge de tests, et réciproquement.
            Un retrait au-delà de sa borne s'arrête en `CompositionRed`.
            """
            nonlocal recomp, guard_recomp, composition, candidates, removed_sources
            if by_client_guard:
                if guard_recomp >= MAX_CLIENT_GUARD_RECOMPOSITIONS:
                    # #6272 : un rouge du contenu encore là après le retrait
                    # automatique n'est pas une panne du composeur ; le pilote
                    # est prévenu par le tic.
                    raise CompositionRed(
                        "%s ; retrait automatique épuisé, un agent lit"
                        % why)
                guard_recomp += 1
            else:
                if recomp >= MAX_RECOMPOSITIONS:
                    raise CompositionRed(
                        "%s ; retrait automatique épuisé, un agent lit"
                        % why)
                recomp += 1
            removed = set(faulty)
            if not removals:
                removals = [Removal(lot) for lot in faulty]
            reasons = []
            for removal in removals:
                modules = next(
                    (run.modules for run in runs
                     if run.label == "unité #%d" % removal.lot), [])
                if not removal.tests:
                    removal.tests = list(modules)
                if removal.proof == "prefixes":
                    reason = ("tests ciblés rouges (%s), situés au premier "
                              "préfixe de l'empilement, retirés de la "
                              "recomposition"
                              % (", ".join(removal.tests[:3])
                                 or "tests illisibles"))
                    detail = " ; ".join(removal.evidence[:3])
                elif removal.proof == "client-guard":
                    reason = ("garde confidentialité clients (#9934) rouge sur "
                              "un fichier changé par son unité (%s), retirée de "
                              "la recomposition"
                              % (", ".join(removal.tests[:3])
                                 or "findings illisibles"))
                    detail = " ; ".join(removal.evidence[:3])
                elif removal.attributed:
                    reason = ("tests ciblés rouges (%s), attribués à son "
                              "unité (#3801), retirés de la recomposition"
                              % (", ".join(removal.tests[:3])
                                 or "tests illisibles"))
                    detail = " ; ".join(removal.evidence[:3])
                else:
                    reason = ("tests locaux rouges (%s), retiré de la "
                              "recomposition"
                              % (", ".join(modules) or "modules illisibles"))
                    detail = ""
                reasons.append(Discarded(removal.lot, reason, detail))
            # #5971 : mémoire et signalement avant de perdre les sources de
            # la composition retirée, même si la recomposition échoue ensuite.
            if not getattr(args, 'local', False):
                failed = notify_removals(
                    worktree, args.name, removals,
                    sender=getattr(args, 'sender', None),
                    sources={candidate.lot: candidate.source
                             for candidate in candidates},
                    target=args.target, base=base_sha)
                if failed:
                    print('mémoire/courriers de retrait non enregistrés : %s'
                          % ' ; '.join(failed), file=sys.stderr, flush=True)
            print("recomposition : retrait de %s"
                  % ", ".join("#%d" % lot for lot in faulty), flush=True)
            removed_sources.update(
                (candidate.lot, candidate.source) for candidate in candidates
                if candidate.lot in removed)
            candidates = [candidate for candidate in candidates
                          if candidate.lot not in removed]
            # les écartés déjà écrits (liste calculée, recomposition
            # précédente) restent au manifeste : le contrôle d'inclusion les lit
            previous = list(composition.discarded)
            composition = recompose(
                worktree, base_sha, candidates, args.carrier,
                compose_script=compose_script,
                record_package=not args.no_packet_record,
                expect_pushed=lease or "", removed=removed_sources,
                guard=guard,
                contract_date=getattr(args, "contract_date", "") or "")
            composed = {unit.lot for unit in composition.units}
            composition.admitted = [lot for lot in admitted_lots
                                    if lot in composed]
            composition.discarded = unique_discarded(
                previous + composition.discarded + reasons,
                composition.units)
            if not composition.units:
                return empty_after_recomposition(why)
            return None

        while True:
            if guard is not None:
                guard()
            if not args.no_packet_record:
                # #10210 : la garde #9934 est jouée sur l'arbre composé avant
                # la poussée, comme la CI la jouera sur la PR. Un rouge est
                # attribué à l'unité dont le diff touche le fichier cité ; elle
                # est retirée et le paquet recomposé sans elle, sans attendre
                # une ci-full perdue.
                guard_faults, guard_why = client_guard_faults(
                    worktree, composition, base_sha,
                    timeout=CLIENT_GUARD_TIMEOUT, log=print)
                if guard_why:
                    # #6272 : la garde rouge est un rouge du contenu (rc 1) ou
                    # une lecture impossible (rc 2), jamais un vert muet.
                    raise CompositionRed(
                        "garde confidentialité clients (#9934) non concluante "
                        "sur la tête composée : %s" % guard_why)
                if guard_faults:
                    guard_removals = [
                        Removal(lot, list(findings), evidence=list(findings),
                                attributed=True, proof="client-guard")
                        for lot, findings in guard_faults.items()]
                    print("garde confidentialité clients (#9934) : rouge sur %s"
                          % ", ".join("#%d" % lot
                                      for lot in sorted(guard_faults)),
                          flush=True)
                    result = remove_and_recompose(
                        sorted(guard_faults), guard_removals,
                        "garde confidentialité clients (#9934) encore rouge "
                        "après recomposition", by_client_guard=True)
                    if result is not None:
                        return result
                    continue
            freeze_rc, freeze_output, freeze_seconds = run_freeze_checks(
                worktree, timeout=FREEZE_TIMEOUT)
            freeze_status = "green"
            if freeze_checks_inconclusive(freeze_rc, freeze_output):
                # #10687 : seuls des contrôles coupés par leur délai (240 s) :
                # non concluant (canon §3), ni rouge par le contenu ni panne.
                # La composition poursuit, le résultat est consigné au
                # manifeste, à la PR et au journal ; aucun retrait d'unité.
                freeze_status = "inconclusive"
                print("freeze-checks : non concluant (%.1f s, délai dépassé, "
                      "canon §3 : ne retient ni gel ni paquet) :\n%s"
                      % (freeze_seconds, _tail(freeze_output)), flush=True)
            elif freeze_rc != 0:
                # #6272 : rc 1 = au moins un contrôle rouge (le contenu de la
                # composition) ; rc 2 = hors d'un arbre ameesh, rc 3 sans la
                # marque de protocole #10687 = script antérieur : panne du
                # composeur, qui ouvre seule l'empreinte §16.
                error = CompositionRed if freeze_rc == 1 else PaquetAutoError
                raise error(
                    "freeze-checks rouge sur la tête composée :\n%s"
                    % _tail(freeze_output))
            else:
                print("freeze-checks : vert (%.1f s)" % freeze_seconds, flush=True)
            client_outcome: dict = {}
            client_ok, client_note = check_client_types(
                worktree, base_sha, repo=repo, units=composition.units,
                outcome=client_outcome)
            print("types clients : %s" % client_note, flush=True)
            if client_outcome.get("cause") in CLIENT_MISSING_CAUSES:
                print("types clients : %s" % record_client_types_event(
                    worktree, name=args.name,
                    project=getattr(args, "pause_project", "") or "",
                    outcome=client_outcome), flush=True)
            if not client_ok:
                # #6272 : types clients périmés = rouge du contenu, pas du
                # composeur (le contrôle ne bloque que sur une preuve).
                raise CompositionRed(
                    "types clients rouges sur la tête composée, avant la CI : %s"
                    % client_note)
            table = composition_table(worktree, base_sha)
            manifest_text = build_manifest(
                name=args.name, target=args.target, base_sha=base_sha,
                carrier=args.carrier, composition=composition, table=table,
                tests=None, freeze_seconds=freeze_seconds,
                freeze_status=freeze_status,
                ready_count=ready_count,
                waiting=len(payload.get("waiting") or []),
                errors=len(errors), client_types=client_note,
                # #7989 : chaque validé en attente nommé, motif et geste.
                waiting_entries=_validated_waiting(payload))
            # Keep metadata outside the product tree; no metadata commit.
            composition_file = Path(tmp.name) / Path(rel).name
            head = write_composition(worktree, str(composition_file), manifest_text,
                                     name=args.name, units=len(composition.units),
                                     discarded=len(composition.discarded))
            print("composition : tête %s" % head, flush=True)
            if not args.no_packet_record:
                # #8290 : relu juste avant l'enregistrement (après les contrôles)
                check_carrier_open(repo, args.carrier)
                print(record_packet(worktree, args.carrier, base_sha, head,
                                    branch, args.target,
                                    expect_pushed=lease or "", claim=claim,
                                    composition_file=composition_file), flush=True)
            _write_id_file(expected_file, [unit.lot for unit in composition.units])
            inclusion_rc, inclusion_output = run_inclusion(
                worktree, composition_file, head, ready_out, expected_file,
                target=args.target, carrier=args.carrier)
            print(inclusion_output, flush=True)
            if inclusion_rc != 0:
                raise PaquetAutoError(
                    "contrôle d'inclusion rouge sur la tête %s : voir le rapport "
                    "ci-dessus" % head[:12])
            print("inclusion : vert", flush=True)
            if not pushed:
                # #6891 : la cible peut avoir atterri pendant la composition
                # (composition, freeze-checks, inclusion). La référence #3782
                # est relue AVANT les contrats, les tests locaux les plus longs
                # (≈12 min au constat h-11) : un décalage lève `TargetMoved`
                # avant de les lancer. Après une poussée, le refus de
                # `freeze_changes` juste avant la poussée reste en place.
                ensure_reference(repo, args.target, base_sha)
            contract_report = None
            contract_pending = None
            if publication_policy(args) != "legacy":
                def contract_pass(local_parallel: int | None = None) -> ContractPass:
                    report = prepublication_contracts(
                        worktree, base=base_sha, budget=contract_budget(args),
                        guard=contracts_guard if guard is not None else None,
                        expected_head=head,
                        parallel=getattr(args, "tests_parallel", DEFAULT_PARALLEL),
                        carrier=args.carrier,
                        project=getattr(args, "pause_project", "") or "",
                        target=args.target, local_parallel=local_parallel)
                    run = report.run
                    print("contrats avant publication : %s (%.1f s)%s" % (
                        "NON CONCLUANT" if run.inconclusive else
                        ("vert" if run.green else "ROUGE"), run.seconds,
                        (" — " + run.log_path) if run.log_path else ""), flush=True)
                    if not args.local:
                        record_contract_result(worktree, args.carrier, report,
                                               base=base_sha, target=args.target)
                    return report
                # #10657 : des contrats déportés ne prennent ni créneau ni cœur
                # de cet hôte ; ils jouent pendant les séries directes au lieu
                # de les précéder (#10383 : 360 + 540 s bout à bout) ; leurs
                # modules exclus du guest, joués ici, n'y prennent qu'une
                # voie. Joués ici en entier, ils restent avant les séries
                # (#9820).
                if offload_host():
                    contract_pending = contracts_executor.submit(contract_pass, 1)
                    print("contrats déportés joués en même temps que les séries "
                          "directes (#10657)", flush=True)
                else:
                    contract_report = contract_pass()
            # #9820 : l'échéance des séries part maintenant, contrats passés
            # (ou lancés en déport, #10657). En politique `legacy`, les
            # contrats sont joués par `check_local_tests` : ils partagent
            # alors la borne, comme avant. Le budget restant est cumulatif :
            # une recomposition ne redonne pas le budget déjà consommé par les
            # séries précédentes.
            series_started = time.monotonic()
            remaining_budget = (max(0.0, budget - series_spent)
                                if budget > 0 else None)
            deadline = (series_started + remaining_budget
                        if remaining_budget is not None else None)
            deadline_clock = PassDeadline(deadline)
            runs = []
            try:
                runs, faulty, removals = check_local_tests(
                    worktree, composition, timeout=args.tests_timeout,
                    base_sha=base_sha, guard=tests_guard,
                    parallel=getattr(args, "tests_parallel", DEFAULT_PARALLEL),
                    deadline=deadline, deadline_clock=deadline_clock,
                    contract_report=contract_report,
                    contract_pending=contract_pending,
                    legacy_contracts=publication_policy(args) == "legacy",
                    series_cache=series_cache)
                if contract_pending is not None:
                    contract_report = contract_pending.result()
            except CarrierSettled as settled:
                rc = interrupted_by_carrier(args, worktree, branch, head,
                                            settled.state)
                success = True
                return rc
            except AttributionUnreadable as error:
                # #4217 : aucun retrait automatique ; le pilote reçoit le
                # rouge que les préfixes n'ont pas permis de situer.
                if not getattr(args, "local", False):
                    notify_unattributable(
                        args.name, args.carrier, error,
                        pilot=getattr(args, "pilot", "mesh-design"),
                        sender=getattr(args, "sender", None))
                raise
            finally:
                if budget > 0:
                    # #11555 : la préparation du guest (cache de dépendances
                    # d'un profil) sort de la borne cumulée. L'horloge de la
                    # passe compte l'union des préparations concurrentes (pas
                    # la somme des `prepare_seconds`, qui compterait deux
                    # fois deux séries préparant en même temps) ; repli sur la
                    # somme si la passe a été remplacée (témoins).
                    prepared = deadline_clock.excluded()
                    if prepared <= 0.0:
                        prepared = sum(
                            max(0.0, float(getattr(run, "prepare_seconds", 0.0)
                                           or 0.0))
                            for run in runs)
                    series_spent += max(0.0, time.monotonic() - series_started
                                        - prepared)
            flaky = sorted({name for run in runs
                            for name in getattr(run, "flaky_tests", [])})
            if flaky and not getattr(args, "local", False):
                # #4221 : instable consigné non concluant, le paquet continue ;
                # le pilote le sait même si une recomposition suit.
                notify_flaky(args.name, args.carrier, flaky,
                             pilot=getattr(args, "pilot", "mesh-design"),
                             sender=getattr(args, "sender", None))
            base_red = sorted({name for run in runs
                               for name in getattr(run, "base_red", [])})
            if base_red and not getattr(args, "local", False):
                # #8262 : rouge de la base consigné, le paquet continue ; le
                # lot de déblocage est ouvert ou relancé, le pilote prévenu.
                kinds = {name: kind for run in runs
                         for name, kind in getattr(run, "base_kinds", {}).items()}
                notify_base_red(args.name, args.carrier, base_red,
                                base_sha=base_sha, target=args.target,
                                kinds=kinds, repo=repo_slug(worktree),
                                driver=test_driver(worktree),
                                pilot=getattr(args, "pilot", "mesh-design"),
                                sender=getattr(args, "sender", None))
            if contract_report is not None and not args.local:
                # Classification may turn a flaky negative into an explicit
                # inconclusive result; the projection must reflect that too.
                record_contract_result(worktree, args.carrier, contract_report,
                                       base=base_sha, target=args.target)
            if not faulty:
                # #7740 : les séries directes (sur leur préfixe composé) et
                # les contrats ont été joués avant la poussée ; la tête
                # composée peut être publiée. Un rouge a déjà recomposé.
                if not args.local:
                    if not pushed:
                        # #6867 : la cible peut atterrir pendant les contrats (≈12
                        # min au constat h-11) ; la relecture #3782 tombait alors
                        # dans `freeze_changes` (`paquet-candidats` rc 2), traduite
                        # en rc 1 et lot d'empreinte §16 au lieu de la
                        # recomposition immédiate de #6891. Relue ici, avant le gel
                        # et la poussée, elle garde le même geste : rien n'est
                        # poussé, `TARGET_MOVED_RC` et relance aussitôt.
                        try:
                            ensure_reference(repo, args.target, base_sha)
                        except TargetMoved as moved:
                            # #6981 : des contrats rouges restent le verdict :
                            # le pilote reçoit le rouge, pas « cible avancée ».
                            run = contract_report.run if contract_report else None
                            if run is None or run.green or run.inconclusive:
                                raise
                            raise CompositionRed(
                                "contrats rouges sur la tête composée %s (la cible "
                                "a aussi avancé : %s)" % (head[:12], moved)) from moved
                    # #6566 : le gel de chaque unité est relu sur la base exacte
                    # juste avant la poussée ; une unité regelée (ou sortie de la
                    # liste prête) pendant la composition ne part pas sur cette
                    # tête : le paquet est recomposé sans elle.
                    changes = freeze_changes()
                    if changes:
                        removed = {item.lot for item in changes}
                        print("recomposition : gel changé pour %s ; la tête composée "
                              "n'est pas poussée"
                              % ", ".join("#%d" % lot for lot in sorted(removed)),
                              flush=True)
                        for item in changes:
                            print("écarté #%d : %s — %s"
                                  % (item.lot, item.reason, item.detail), flush=True)
                        previous = list(composition.discarded)
                        removed_sources.update(
                            (candidate.lot, candidate.source)
                            for candidate in candidates if candidate.lot in removed)
                        candidates = [candidate for candidate in candidates
                                      if candidate.lot not in removed]
                        composition = recompose(
                            worktree, base_sha, candidates, args.carrier,
                            compose_script=compose_script,
                            record_package=not args.no_packet_record,
                            expect_pushed=lease or "", removed=removed_sources,
                            guard=guard,
                            contract_date=getattr(args, "contract_date", "") or "")
                        composed = {unit.lot for unit in composition.units}
                        composition.admitted = [lot for lot in admitted_lots
                                                if lot in composed]
                        composition.discarded = unique_discarded(
                            previous + composition.discarded + changes,
                            composition.units)
                        if not composition.units:
                            return empty_after_recomposition("gel changé")
                        continue
                    if guard is not None:
                        guard()
                    if pushed:
                        state = pull_request_state(worktree, branch)
                        if state and state != "OPEN":
                            raise PaquetAutoError(
                                "PR de %s %s pendant les tests par unité : la "
                                "recomposition n'est pas poussée, un agent lit"
                                % (branch, state.lower()))
                    check_pause(worktree, getattr(args, "pause_project", "") or "",
                                args.target)
                    if contract_report is not None:
                        verify_contract_scope(worktree, contract_report)
                    # #8290 : relu après les contrôles, juste avant la poussée
                    if not args.no_packet_record:
                        check_carrier_open(repo, args.carrier)
                    push_branch(worktree, branch, force_lease=lease)
                    print("poussée : %s%s" % (branch, " (recomposition)"
                                              if lease else ""), flush=True)
                    lease = pushed = head
                    # #8290 : clos pendant la poussée : ni PR, ni gel, ni ci-full
                    if not args.no_packet_record:
                        check_carrier_open(repo, args.carrier)
                    pr_number, pr_url = ensure_pull_request(
                        worktree, branch, args.target, title(), body(runs))
                    print("PR : %s" % (pr_url or pr_number or "?"), flush=True)
                    note = ("paquet %s poussé par scripts/paquet-auto.py après "
                            "les contrats et les séries directes sur leur préfixe "
                            "(canon §6, #4304, #7740) : %d unités, %d écartés, "
                            "inclusion verte, tests par unité joués ou non "
                            "concluants nommés ; instantané %s"
                            % (args.name, len(composition.units),
                               len(composition.discarded), head))
                    # #8290 : relu avant le gel et avant la ci-full (clos
                    # pendant la PR ou le gel : rien n'est armé)
                    if not args.no_packet_record:
                        check_carrier_open(repo, args.carrier)
                    print(freeze_carrier(worktree, args.carrier, head, note), flush=True)
                    if not args.no_packet_record:
                        check_carrier_open(repo, args.carrier)
                    print(request_full_ci(worktree, args.carrier, head), flush=True)
                break
            if pushed:
                # #4322 : la ci-full verte a pu fusionner la tête pendant les
                # tests ; ses unités sont sur la cible, rien à retirer
                state = pull_request_state(worktree, branch)
                if state == "MERGED":
                    success = True
                    return merged_during_tests(
                        args, worktree, head, runs, faulty, branch, rel)
                if state and state != "OPEN":
                    raise PaquetAutoError(
                        "PR de %s %s pendant les tests par unité : rien n'est "
                        "recomposé, un agent lit" % (branch, state.lower()))
            result = remove_and_recompose(
                faulty, removals,
                "tests locaux encore rouges après recomposition : %s"
                % ", ".join("#%d" % lot for lot in faulty),
                runs=runs)
            if result is not None:
                return result
        inconclusive = sum(1 for run in runs if run.inconclusive)
        tests_note = ("verts" if not inconclusive
                      else "verts + %d non concluant(s) consigné(s)" % inconclusive)
        try:
            if guard is not None:
                guard()
        except EpochLost:
            # #4237 : tête déjà poussée et gelée (#4304), tests verts : le
            # détenteur courant en finit la publication sans retester
            if not args.local:
                keep_tested(repo, args.carrier, args.name, base_sha, head,
                            tests="%s (%s)" % (tests_note, _tests_summary(runs)),
                            sender=getattr(args, "sender", None))
            raise
        if args.local:
            print("paquet %s prêt localement : branche %s, tête %s"
                  % (args.name, branch, head), flush=True)
            success = True
            return 0
        state = pull_request_state(worktree, branch)
        body_failure = ""
        if state == "MERGED":
            success = True
            return merged_during_tests(args, worktree, head, runs, [], branch, rel)
        if state and state != "OPEN":
            body_failure = "corps de PR non mis à jour (PR %s)" % state.lower()
            print("PR %s pendant les tests par unité : corps non mis à jour"
                  % state.lower(), flush=True)
        else:
            pr_number, pr_url, body_failure = update_pull_request_body(
                worktree, branch, args.target, title(), body(runs),
                pr_number, pr_url)
            if body_failure:
                print(body_failure, flush=True)
        note = ("paquet %s : tests directs (préfixe composé) et contrats %s avant "
                "la poussée de %s (%s) ; %s ; inclusion verte ; instantané %s"
                % (args.name, tests_note, head[:12], _tests_summary(runs),
                   _direct_note(composition, runs), head))
        if body_failure:
            note += " ; " + body_failure
        print(note_carrier(worktree, args.carrier, note), flush=True)
        mail = mail_body(name=args.name, target=args.target, base_sha=base_sha,
                         carrier=args.carrier, head=head, branch=branch,
                         composition=composition, tests=runs,
                         inclusion_rc=inclusion_rc, pr_number=pr_number,
                         pr_url=pr_url, pr_note=body_failure,
                         report_info=getattr(args, "report_info", False))
        try:
            send_mail(args.pilot, args.carrier, mail, getattr(args, "sender", None),
                      info=getattr(args, "report_info", False))
        except PaquetAutoError as error:
            print("courrier non envoyé : %s\n\n%s" % (error, mail),
                  file=sys.stderr)
            raise
        print("courrier envoyé à %s" % args.pilot, flush=True)
        success = True
        return 0
    finally:
        try:
            # #10657 : une passe de contrats encore en vol lit le worktree
            # composé ; elle finit (dans sa borne) avant qu'il ne soit retiré
            contracts_executor.shutdown(wait=True, cancel_futures=True)
            if reader is not None:
                remove_worktree(repo, reader)
            if success and not keep_worktree:
                remove_worktree(repo, worktree)
                if empty:
                    git(repo, "branch", "-D", branch, check=False)
            elif not success:
                print("worktree conservé pour diagnostic : %s" % worktree,
                      file=sys.stderr)
        finally:
            if claim is not None:
                claim.stop()
            lock.release()


# ---------------------------------------------------------------------------
# #6814 : la composition d'un agent ne vit pas dans le cgroup de son exécuteur
# ---------------------------------------------------------------------------

#: Un redémarrage de l'exécuteur (mise à jour staging) arrête l'unité et tue
#: son cgroup : une composition lancée dans un tour mourait avec lui, sous son
#: bail (h-03, #6810). Le scope transitoire vit sous le gestionnaire de
#: l'utilisateur, hors de l'unité : l'arrêt du tour ne l'atteint plus. Il lui
#: faut aussi une session neuve : l'exécuteur arrête son harnais par
#: `killpg(groupe du tour)` (runner.py, `_signal_group`), et un changement de
#: cgroup ne change pas de groupe de processus (B/P1 impl-11).
RUNNER_CGROUP_RE = re.compile(
    r"/ameesh-runner(?:-agent)?@[^/]*\.service(?:/|$)")
#: Posé dans le scope : une seconde exécution ne se ré-enveloppe pas.
SCOPED_ENV = "AMEESH_PAQUET_AUTO_SCOPED"
#: Seul le lot change de sujet dans le scope. #7318 : conserver le runner,
#: l'époque et l'enveloppe de rôle ; sortir du cgroup ne donne pas un nouveau
#: bail. Les gardes continuent de vérifier ces preuves contre le bail vivant
#: et refusent une session périmée ou non liée, même après un redémarrage.
TURN_VARIABLES = ("AMEESH_LOT",)
#: Dossier stable des worktrees, celui du tic (`CacheDirectory`) : le TMPDIR
#: d'un tour peut être vidé à une rotation de session pendant la composition.
SCOPE_TMPDIR = ".cache/ameesh/paquet-auto"
#: Le scope écrit dans un journal, jamais dans le tube du tour : quand
#: l'exécuteur est arrêté, le tube se ferme et le premier `print` lèverait
#: `BrokenPipeError` au milieu de la composition. Le parent recopie le journal
#: tant que le tour vit ; une fois tué, le scope continue d'y écrire.
SCOPE_LOG_ENV = "AMEESH_PAQUET_AUTO_LOG"
SCOPE_LOG_DIR = "logs"


def in_runner_cgroup(path: str = "/proc/self/cgroup") -> bool:
    """#6814 : ce processus vit-il dans le cgroup d'un exécuteur d'agent ?

    `path` est un fichier au format `/proc/self/cgroup` (les témoins).
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return bool(RUNNER_CGROUP_RE.search(text))


def scope_unit(name: str) -> str:
    """Un nom d'unité systemd sûr, préfixé `ameesh-paquet-auto-`."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", str(name or "composition"))
    cleaned = cleaned.strip(".-")[:80] or "composition"
    return "ameesh-paquet-auto-%s-%d-%s" % (
        cleaned, os.getpid(), uuid.uuid4().hex[:8])


def scope_log(unit: str) -> Path:
    """#6814 : le journal du scope, sous le dossier stable du composeur."""
    directory = Path.home() / SCOPE_TMPDIR / SCOPE_LOG_DIR
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory / (unit + ".log")


def scope_environment(carrier: int = 0, *, log: Path | None = None) -> dict:
    """#6814 : l'environnement de la composition dans son scope.

    Le scope hérite du tour (DSN, `AGENT_MAIL_NAME`, `AMEESH_CONFIG`, caches),
    avec les preuves de son bail : la garde du pilote les vérifie encore
    dans le scope, sans transformer une session liée en identité explicite.
    `AMEESH_LOT` suit le porteur (#6810), jamais le lot que l'agent avait au moment du lancement.
    """
    env = dict(os.environ)
    env[SCOPED_ENV] = "1"
    for variable in TURN_VARIABLES:
        env.pop(variable, None)
    if carrier:
        env["AMEESH_LOT"] = str(carrier)
        labels = [
            part for part in str(env.get("AMEESH_CONTAINER_LABELS") or "").split(",")
            if part and not part.startswith("ameesh.lot=")]
        labels.append("ameesh.lot=%d" % carrier)
        env["AMEESH_CONTAINER_LABELS"] = ",".join(labels)
    if log is not None:
        env[SCOPE_LOG_ENV] = str(log)
    parent = Path.home() / SCOPE_TMPDIR
    try:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        pass
    else:
        for variable in ("TMPDIR", "TMP", "TEMP", "AMEESH_TMPDIR"):
            env[variable] = str(parent)
    return env


def scope_command(argv: list[str], *, unit: str, binary: str) -> list[str]:
    """#6814 : la ligne `systemd-run --scope` qui relance ce script.

    Le shell du scope redirige les deux sorties vers le journal : les tubes du
    tour peuvent disparaître sans toucher la composition. Le parent, lui,
    recopie le journal tant qu'il vit (#6814, `_follow_scope`).
    """
    return [binary, "--user", "--scope", "--quiet", "--collect",
            "--unit", unit, "/bin/sh", "-c",
            'exec "$0" "$@" >>"$%s" 2>&1' % SCOPE_LOG_ENV,
            sys.executable, str(Path(__file__).resolve())] + list(argv)


def _copy_log(path: Path, offset: int) -> int:
    """Recopie ce qui a été écrit dans le journal depuis `offset` ; rend le
    nouvel offset. Une sortie de tour fermée n'arrête pas la copie."""
    try:
        with open(path, "rb") as stream:
            stream.seek(offset)
            data = stream.read()
            offset = stream.tell()
    except OSError:
        return offset
    if not data:
        return offset
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except AttributeError:
        try:
            sys.stdout.write(data.decode("utf-8", "replace"))
            sys.stdout.flush()
        except (OSError, ValueError):
            pass
    except (OSError, ValueError):
        pass
    return offset


def _follow_scope(proc, log: Path) -> int:
    """Suit le scope jusqu'à sa fin et rend son code de sortie.

    La boucle ne dépend pas du tube du tour : si le parent est tué, le scope
    continue, ses écritures restent dans le journal.
    """
    offset = 0
    while True:
        offset = _copy_log(log, offset)
        code = proc.poll()
        if code is not None:
            _copy_log(log, offset)
            return int(code)
        time.sleep(0.2)


def maybe_scope(argv: list[str], *, name: str, carrier: int = 0) -> int | None:
    """#6814 : relance la composition hors du cgroup de l'exécuteur.

    Le scope a son propre cgroup (gestionnaire utilisateur) et sa propre
    session (PGID distinct), donc l'arrêt du tour ne l'atteint ni par le
    cgroup ni par `killpg`. Rend None quand le processus n'est pas dans un
    tour, quand le scope est déjà posé, ou quand `systemd-run` manque (repli
    direct, dit à l'appelant) ; sinon rend le code de sortie du scope après
    avoir recopié son journal.
    """
    if os.environ.get(SCOPED_ENV) or not in_runner_cgroup():
        return None
    binary = shutil.which("systemd-run")
    if not binary:
        print("paquet-auto : systemd-run absent ; composition dans le cgroup de "
              "l'exécuteur (un redémarrage staging la tuerait)", file=sys.stderr,
              flush=True)
        return None
    unit = scope_unit(name)
    try:
        log = scope_log(unit)
        descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(descriptor)
    except OSError as error:
        print("paquet-auto : journal du scope indisponible (%s) ; composition dans "
              "le cgroup de l'exécuteur (un redémarrage staging la tuerait)"
              % error, file=sys.stderr, flush=True)
        return None
    env = scope_environment(carrier, log=log)
    command = scope_command(argv, unit=unit, binary=binary)
    print("paquet-auto : composition hors du cgroup de l'exécuteur (%s), "
          "journal %s" % (unit, log), file=sys.stderr, flush=True)
    try:
        # #6814 (B/P1 impl-11) : changer de cgroup ne détache pas le groupe de
        # processus. L'exécuteur lance son harnais avec `start_new_session` et
        # son arrêt fait `killpg(groupe du tour)` (`runner.py`, `_signal_group`) :
        # sans session neuve, le scope héritait de ce groupe et mourait quand
        # même. Le scope a donc sa propre session (PGID = pid de systemd-run).
        proc = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                start_new_session=True)
    except OSError as error:
        print("paquet-auto : scope indisponible (%s) ; composition dans le cgroup "
              "de l'exécuteur (un redémarrage staging la tuerait)" % error,
              file=sys.stderr, flush=True)
        return None
    return _follow_scope(proc, log)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compose le paquet horaire sans agent (#3807).")
    parser.add_argument("--repo", default=".", help="clone du projet (défaut : .)")
    parser.add_argument("--target", default="main", help="branche cible (défaut : main)")
    parser.add_argument("--name", required=True, help="nom du paquet (h-AAAAMMJJ-NN)")
    parser.add_argument("--carrier", type=int, default=0,
                        help="lot porteur du paquet")
    parser.add_argument("--report-info", action="store_true",
                        help="compte rendu de succès sans réveil ; le composeur poursuit la publication")
    parser.add_argument("--pilot", default="mesh-design",
                        help="destinataire du courrier (défaut : mesh-design)")
    parser.add_argument("--from", dest="sender",
                        default=os.environ.get("AMEESH_ROLE") or None,
                        help="expéditeur du courrier (défaut : AMEESH_ROLE, sinon "
                             "l'identité liée)")
    parser.add_argument("--local", action="store_true",
                        help="composition de contrôle : rendu transitoire, packet "
                             "record et tests par unité, sans poussée, PR, gel, "
                             "ci-full ni courrier ; prend le même bail que le composeur "
                             "réel (rc 3 si occupé) ; --no-packet-record évite ce bail")
    parser.add_argument("--force", action="store_true",
                        help="recomposer un paquet existant : réécrit la "
                             "branche distante sous --force-with-lease (retirer "
                             "la CI et le feu avant)")
    parser.add_argument("--drop-forward", action="store_true",
                        help="#10517 : avec --force, abandonner les commits "
                             "posés en avant sur la branche hors des unités "
                             "(sans lui, la recomposition les nomme et refuse)")
    parser.add_argument("--exclude", type=int, action="append", default=[],
                        metavar="LOT",
                        help="#3845 : ne pas composer ce lot prêt (répétable) ; "
                             "il est écrit aux écartés du manifeste")
    parser.add_argument("--exclude-reason", action="append", default=[],
                        metavar="TEXTE",
                        help="#4201 : motif du lot exclu, apparié par ordre aux "
                             "--exclude (répétable) ; sans motif, le manifeste "
                             "écrit « %s »" % EXCLUDE_DEFAULT_REASON)
    parser.add_argument("--only", type=int, action="append", default=[],
                        metavar="LOT",
                        help="#3256 C : ne composer que ces lots prêts (répétable) ; "
                             "les autres, prêts, sont écrits aux écartés avec le "
                             "motif du paquet parallèle, jamais composés deux fois")
    parser.add_argument("--keep-composition", default=None, metavar="REF",
                        help="#4581 : recomposition après un rouge : ne garder "
                             "que les membres de la composition du manifeste gelé "
                             "à REF, moins les --exclude, chacun à sa source "
                             "composée ; un lot prêt depuis, regelé ou disparu va "
                             "à la coupure suivante (écarté, non composé), sauf "
                             "un P1 (#9889 : admis s'il est devenu prêt depuis le "
                             "début de la composition, avant le départ de sa "
                             "ci-full, et fusionne proprement)")
    parser.add_argument("--refresh", type=int, action="append", default=[],
                        metavar="LOT",
                        help="#10013 : avec --keep-composition, admettre ce membre "
                             "revalidé à sa nouvelle tête gelée (répétable) au "
                             "lieu de l'écarter vers la coupure suivante ; il "
                             "doit être prêt dans la liste calculée")
    parser.add_argument("--replay", default=None, metavar="REF",
                        help="rejouer le manifeste d'une référence et comparer "
                             "les arbres (avec --candidates-json : refuser une "
                             "unité en erreur ou non prête, #3813)")
    parser.add_argument("--base", default=None,
                        help="avec --replay : la base du rejeu (seul usage ; "
                             "la composition part toujours de la tête fraîche "
                             "d'origin/<cible>)")
    parser.add_argument("--candidates-json", default=None,
                        help="avec --replay : la sortie `paquet-candidats "
                             "--json` pour refuser une unité en erreur ou "
                             "non prête (#3813)")
    parser.add_argument("--python", default=None,
                        help="interpréteur des outils enfants (défaut : un "
                             "Python du projet qui porte psycopg)")
    parser.add_argument("--contracts-budget", type=int, default=None,
                        help="borne canon de la passe avant publication, attente comprise")
    parser.add_argument("--tests-timeout", type=int, default=DEFAULT_TIMEOUT,
                        help="borne d'une exécution unittest (défaut : %d s)"
                        % DEFAULT_TIMEOUT)
    parser.add_argument("--tests-parallel", type=int, default=DEFAULT_PARALLEL,
                        help="#4271 : séries d'unités jouées en même temps, "
                             "dans les créneaux `ameesh heavy` (défaut : %d, "
                             "en série)" % DEFAULT_PARALLEL)
    parser.add_argument("--tests-budget", type=int, default=0, metavar="S",
                        help="#4463 : borne totale des séries d'unités, en "
                             "secondes, armée après la passe des contrats "
                             "(#9820), cumulée sur les recompositions ; "
                             "paquet-horaire : packet_tests."
                             "total_timeout_seconds ; défaut : 0, sans borne totale")
    parser.add_argument("--keep-worktree", action="store_true",
                        help="conserver le worktree jetable (diagnostic)")
    parser.add_argument("--keep-failed-hours", type=float, default=24.0,
                        help="N1 : purger un worktree d'échec au-delà de N "
                             "heures (défaut : 24 ; 0 = jamais)")
    parser.add_argument("--contract-publication", choices=("contracts-first", "legacy"),
                        default=None, help="#6183 : politique du projet compilée par le composeur")
    parser.add_argument("--contract-date", default="", metavar="AAAA-MM-JJ",
                        help="#8395 : date de l'en-tête du contrat pour le pliage "
                             "des fragments (défaut : le jour de composition ; "
                             "les tests fixent la date)")
    parser.add_argument("--publish", default=None, metavar="REF",
                        help="#4237 : publier sans retester la tête testée gardée "
                             "sous REF (%s<nom>) : chaîne et branche vérifiées, "
                             "corps de PR, note, ci-full et courrier ; "
                             "sortie %d si la chaîne est refusée"
                             % (TESTED_REF_PREFIX, PUBLISH_REFUSED))
    parser.add_argument("--publish-sha", default=None, metavar="SHA",
                        help="#4237 : avec --publish, le SHA complet de la tête "
                             "testée (marque `%s`) ; une réf qui en diffère est "
                             "refusée" % TESTED_MARK.strip())
    parser.add_argument("--pause-project", default="", metavar="PROJET",
                        help="#5084 : relire la pause de la cible de ce projet "
                             "(`packet_pause`) avant de pousser ; une pause "
                             "active arrête la tentative sans poussée (sortie %d)"
                             % PAUSED_RC)
    parser.add_argument("--no-packet-record", action="store_true",
                        help="banc : ne pas lire/écrire la base (porteur, packet record)")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw_argv)
    if __name__ == "__main__":
        # #6814 : seul le point d'entrée du script se ré-enveloppe ; un module
        # importé (tests, `paquet-horaire`) ne remplace pas le processus de
        # son appelant.
        scoped = maybe_scope(raw_argv, name=args.name, carrier=args.carrier)
        if scoped is not None:
            return scoped
        # #11312 : les `gh` du script (hors shim des tours) sont consignés ;
        # une bibliothèque d'arbre plus ancienne n'a pas le hook.
        try:
            from ameesh.github_usage import install_spawn_journal
        except ImportError:
            pass
        else:
            install_spawn_journal()
    global _PYTHON_OVERRIDE
    if args.python:
        if not Path(args.python).is_file():
            print("paquet-auto : --python : %s introuvable" % args.python,
                  file=sys.stderr)
            return 2
        _PYTHON_OVERRIDE = str(Path(args.python).resolve())

    global _TOOLING
    _TOOLING = resolve_tooling(args.pause_project)
    if _TOOLING.declared:
        print("outils de contrats déclarés par %s : plan %s, lanceur %s, contrats %s"
              % (_TOOLING.project, _TOOLING.plan_script, _TOOLING.parts_script,
                 ", ".join(_TOOLING.contracts)), flush=True)
    try:
        if args.contracts_budget is not None and args.contracts_budget <= 0:
            raise InputError("--contracts-budget doit être strictement positif")
        if args.replay:
            if args.carrier or args.local:
                raise InputError("--replay : ni --carrier ni --local")
            if args.keep_composition or args.refresh:
                raise InputError("--keep-composition et --refresh ne s'appliquent "
                                 "pas à --replay")
            if not args.base:
                raise InputError("--replay exige --base")
            if args.candidates_json:
                candidates_json = Path(args.candidates_json)
            else:
                candidates_json = None
            return replay(Path(args.repo).resolve(), args.replay, args.name,
                          args.base, keep=args.keep_worktree,
                          candidates_json=candidates_json, target=args.target, carrier=args.carrier)
        if args.base:
            raise InputError("--base ne s'applique qu'à --replay : la "
                             "composition part de la tête fraîche de la cible")
        if args.candidates_json:
            raise InputError("--candidates-json ne s'applique qu'à --replay")
        if args.refresh and not args.keep_composition:
            raise InputError("--refresh exige --keep-composition : il ne "
                             "rafraîchit qu'un membre d'une composition conservée")
        if not args.carrier:
            raise InputError("--carrier : le lot porteur est requis")
        if args.publish:
            if not re.fullmatch(r"[0-9a-f]{40}", args.publish_sha or ""):
                raise InputError("--publish exige --publish-sha : le SHA complet "
                                 "attesté par la marque de tests")
            if args.local or args.no_packet_record or args.exclude \
                    or args.keep_composition or args.refresh:
                raise InputError("--publish : ni --local, ni --no-packet-record, "
                                 "ni --exclude, ni --keep-composition, ni --refresh "
                                 "(la tête testée est publiée telle quelle)")
            return publish_tested(args)
        if args.no_packet_record and not args.local:
            raise InputError("--no-packet-record est réservé au banc avec --local")
        return compose_packet(args)
    except InputError as error:
        print("paquet-auto : %s" % error, file=sys.stderr)
        return 2
    except ForwardCommits as error:
        # #11292 : contenu propre hors composition sur la branche du paquet ;
        # le tic laisse cette tête au pilote au lieu d'un rc 1 / empreinte §16.
        print("paquet-auto : %s" % error, file=sys.stderr)
        return FORWARD_COMMITS_RC
    except ChainRefused as error:
        print("paquet-auto : tête testée non publiable : %s" % error, file=sys.stderr)
        return PUBLISH_REFUSED
    except CompositionBusy as error:
        print("paquet-auto : %s" % error, file=sys.stderr)
        return IN_PROGRESS_RC
    except PacketPaused as error:
        print("paquet-auto : %s" % error, file=sys.stderr)
        return PAUSED_RC
    except CompositionRed as error:
        # #6272 : paquet rouge par son contenu, pas par le composeur ; le tic
        # le rapporte au pilote sans ouvrir de lot d'empreinte §16.
        print("paquet-auto : %s" % error, file=sys.stderr)
        return COMPOSITION_RED_RC
    except CarrierClosed as error:
        # #8290 : porteur clos pendant la tentative ; rien n'est écrit.
        print("paquet-auto : %s" % error, file=sys.stderr)
        return CARRIER_CLOSED_RC
    except BranchMoved as error:
        # #11271 : branche poussée par un autre écrivain pendant la tentative
        print("paquet-auto : %s" % error, file=sys.stderr)
        return BRANCH_MOVED_RC
    except TargetMoved as error:
        # #6891 : la cible a avancé avant les tests locaux ; rien n'est poussé.
        # `paquet-horaire.py` relance aussitôt sur la nouvelle tête.
        print("paquet-auto : %s" % error, file=sys.stderr)
        return TARGET_MOVED_RC
    except PaquetAutoError as error:
        print("paquet-auto : %s" % error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("paquet-auto : interrompu", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
