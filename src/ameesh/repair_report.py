# SPDX-License-Identifier: AGPL-3.0-only
"""Rapport A1–A12 de la boucle d'auto-réparation (`ameesh repair-report`).

Étude #6308 (`docs/design/etudes/boucle-auto-reparation.md`), unité U1, lot
#6313 : un **lecteur** en lecture seule qui publie les compteurs de la section
« Écart mesuré sur une semaine » et déclare ses inconnues. Ce module ne répare
rien, n'ouvre aucun lot et n'active aucune politique : il lit la base et rend
un rapport reproductible.

Fenêtre **UTC fixe** `[start, end[` : les lots sont cohortés par
`work_items.created_at`, les occurrences par la date de leur événement. Une
borne explicite (`--start`/`--end`) rejoue une fenêtre passée ; sans borne, le
rapport couvre les `--days` derniers jours (7 par défaut).

Trois règles de lecture, testées :

* **alertes ≠ défauts** : `alert.raised` est compté dans A2/A9/A12, jamais
  ajouté à la cohorte des défauts (A1). Une alerte `decision_pending` n'est
  pas une panne, un `dead_runner` n'est pas nécessairement un défaut de code ;
* **événements ≠ runs** : les snapshots `staging.sequence` sont des
  événements ; seuls les `data->>'run'` distincts sont des runs, et un
  événement sans `run` n'en crée pas un ;
* **une valeur inconnue n'est jamais zéro** : elle sort `null` avec sa raison
  dans `unknown`, et le texte affiche « inconnu ». Un zéro n'est rendu que
  lorsqu'une mesure vide a réellement été lue.

Les compteurs suivent les capacités A1 à A12 de l'étude ; les requêtes sont
celles de « Requêtes reproductibles » (constantes `_*_SQL` ci-dessous), toutes
paramétrées et exécutées dans une transaction `READ ONLY`.

#6323 : le rapport **raccorde** U2 (#6315) et U4 (#6317) au lieu de les
laisser dormir (§5). Chaque `alert.raised` de la fenêtre devient une
enveloppe `repair-signal/1` par `repair_signals.from_alert` (clé
`data->>'key'`), résumée par `repair_signals.summary` (A1), puis corrélée à
la version attestée à son instant d'observation par
`repair_correlation.correlate_at_observation` avec les vues
`history_view`/`journal_view` (A4, #11148). L'environnement du mesh est
**déclaré une fois** (`SIGNAL_ENVIRONMENT` = `staging`, canon §14) : l'enveloppe U2 exige
un environnement et le rapport ne l'attribue pas signal par signal. Une
alerte qui ne porte pas de révision observée reste `inconnu` : le rapport le
dit (`correlations_par_verdict`, `correlations_raisons`) et le compte, jamais
un zéro inventé. Un `alert.raised` sans clé d'alerte est refusé et compté,
jamais identifié par son texte.

#10396 (R2) : le producteur d'alerte joint une **clé de cause bornée** et la
version installée de l'hôte émetteur (`cause_key`, `observed_version`,
`emitter_host`) à ses événements `alert.raised`. Le rapport lit la clé dans
l'enveloppe A1 (`signaux_sans_cle_cause`) et corrèle A4 à l'hôte **émetteur**,
celui dont la version est portée ; un événement N-1 sans ces champs reste
lisible et retombe sur le comportement antérieur (`host` comme portée, champs
inconnus). Ces champs n'ouvrent aucun lot et ne changent aucune admission.

U6 : A2 appelle `repair_triage.qualify` sur ces enveloppes, sans inférer
un diagnostic depuis une alerte : faits absents = route unknown. Les champs
`journal_signaux`, `journal_occurrences` et `journal_groupes` lisent le résumé
agrégé U5 en lecture seule, par date de première réception dans la fenêtre.
Ils ne s'ajoutent pas aux alertes lues (les deux mesures peuvent se recouvrir).
Les occurrences du journal sont les levées déjà commitées de chaque clé
d'alerte (point haut de la source), jamais un compteur de livraisons.
L'observation reprend par pages circulaires de `repair_observation.BATCH`
métadonnées déjà persistées (alertes et livraisons GitHub), depuis les entrées
gardées existantes ; elle n'ouvre aucun travail et ne transforme pas une route
proposée en autorité.

#10395 : A5 lit la politique inscrite au canon
(`projects.<projet>.repair_policy`) par le lecteur U8 (`repair_policy.load`,
#6636) au commit exact du canon appliqué. Une politique **vide** ou **en
pause** est connue : aucune admission n'est possible, `admissions_evaluees`
vaut alors 0 (une mesure) et `politique_motif` dit pourquoi. Une politique
absente, illisible, invalide ou d'un schéma inconnu reste `inconnu`, avec le
code du lecteur dans la raison. Tranche 1 : observation seule, le rapport
n'appelle jamais `repair_policy.admit`.

#10399 (R5) : A7 lit les jalons déjà écrits — le SHA gelé comme digest, les
derniers verdicts par relecteur liés à la tête gelée, et l'empreinte `diff`
(#4173) comparée au `scope` du plan R3. Aucun nouveau champ d'avis, aucun
reçu de réparation : `repair_authority.classify` dit si le contenu a changé
après avis (`diffs_changes_apres_avis`), si le diff sort du périmètre du plan
(`diffs_hors_perimetre`) et combien de lots restent inconnus faute de plan
complet, de gel, d'avis ou d'empreinte à la tête gelée. A7 ne retient ni gel,
ni avis, ni paquet, ni fusion : c'est une observation de la tranche 1.

#10400 (R7/U18) : A12 lit la dernière synthèse déposée par la passe
quotidienne de l'auditeur (`ameesh repair-sweep`, événement `repair.sweep`).
La synthèse est une observation seule : compteurs de U1, alertes sans lot
groupées par clé de cause R2 (`auth_blocked` comprise), pagination bornée et
sources en échec nommées. Une fenêtre déjà synthétisée n'est jamais réécrite ;
le rapport ne produit aucune synthèse lui-même et n'ouvre aucun lot.

Sortie : `ameesh-repair-report/1` en `--json`, un tableau lisible sinon.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from . import (reproduction_plan, repair_authority, repair_correlation,
               repair_policy, repair_proof, repair_signals, repair_triage,
               storage)

SCHEMA = "ameesh-repair-report/1"
#: la section « Écart mesuré sur une semaine » et ses requêtes reproductibles
SOURCE = "docs/design/etudes/boucle-auto-reparation.md#U1"
DEFAULT_PROJECT = "ameesh"
#: fenêtre par défaut : la semaine de l'étude
DEFAULT_DAYS = 7
#: borne de sécurité d'une fenêtre glissante (année bissextile comprise)
MAX_DAYS = 3660

DEFAULT_UNKNOWN = "mesure non lue ou non calculable dans cette fenêtre"

#: Environnement déclaré des signaux : celui du mesh ameesh (canon §14, le
#: staging est l'environnement actif) et celui que U4 sait corréler. U2 exige
#: un environnement ; le rapport le déclare une fois pour la fenêtre, il ne
#: l'invente pas alerte par alerte.
SIGNAL_ENVIRONMENT = repair_correlation.ENVIRONNEMENT

#: Les compteurs A1 du raccord U2 (`repair-signals-summary/1`).
SIGNAL_COUNTERS = (
    "signaux_recus", "signaux_occurrences", "signaux_par_source",
    "signaux_par_environnement", "signaux_par_issue", "signaux_sans_cle_cause",
    "signaux_sans_version_observee", "signaux_sans_date_observation",
    "signaux_refuses", "signaux_refuses_raisons",
)
#: Les compteurs A4 du raccord U4 (`ameesh-repair-correlation/1`).
CORRELATION_COUNTERS = (
    "signaux_correles", "correlations_inconnues", "correlations_par_verdict",
    "correlations_raisons",
)

CAPABILITIES = (
    ("A1", "Réception durable des signaux"),
    ("A2", "Qualification, sévérité et routage"),
    ("A3", "Identité, déduplication et récidive"),
    ("A4", "Corrélation à la version active"),
    ("A5", "Politique d'auto-réparation"),
    ("A6", "Réparation par un agent et garde sur le diff"),
    ("A7", "Autorité liée au contenu exact"),
    ("A8", "Preuves de vérification"),
    ("A9", "Décisions, échéances et escalades"),
    ("A10", "Livraison, surveillance et récidive"),
    ("A11", "Reprise des exécutions"),
    ("A12", "Balayage et surveillance de la boucle"),
)

#: Raisons des inconnues structurelles (l'étude les nomme ; aucune n'est un 0).
UNKNOWN = {
    "defauts_sans_lot": (
        "le journal observe les entrées internes, pas tous les défauts : le "
        "dénominateur des défauts réels reste inconnu, et une alerte sans lot "
        "n'est pas un défaut"),
    "qualifications": (
        "aucune trace de qualification structurée (nature, sévérité, confiance) "
        "dans la fenêtre : A2 n'est pas mesuré"),
    "signaux_correles": (
        "les enveloppes A1 ou la vue des attestations n'ont pas été lues : la "
        "corrélation à la version active n'est pas mesurée"),
    "signaux_recus": (
        "le résumé A1 (`repair-signals-summary/1`) n'a pas été lu dans la "
        "fenêtre"),
    "signaux_occurrences": (
        "le résumé A1 des occurrences n'a pas été lu dans la fenêtre"),
    "signaux_par_source": (
        "le résumé A1 par source n'a pas été lu dans la fenêtre"),
    "signaux_par_environnement": (
        "le résumé A1 par environnement n'a pas été lu dans la fenêtre"),
    "signaux_par_issue": (
        "le résumé A1 par issue de triage n'a pas été lu dans la fenêtre"),
    "signaux_sans_cle_cause": (
        "le résumé A1 des clés de cause absentes n'a pas été lu dans la "
        "fenêtre"),
    "signaux_sans_version_observee": (
        "le résumé A1 des révisions observées absentes n'a pas été lu dans la "
        "fenêtre"),
    "signaux_sans_date_observation": (
        "le résumé A1 des dates d'observation absentes n'a pas été lu dans la "
        "fenêtre"),
    "signaux_refuses": (
        "les `alert.raised` refusés comme enveloppes n'ont pas été lus dans la "
        "fenêtre"),
    "signaux_refuses_raisons": (
        "les motifs de refus des enveloppes n'ont pas été lus dans la fenêtre"),
    "correlations_inconnues": (
        "les corrélations inconnues n'ont pas été lues : la vue des "
        "attestations manque"),
    "correlations_par_verdict": (
        "la ventilation des corrélations par verdict n'a pas été lue : la vue "
        "des attestations manque"),
    "correlations_raisons": (
        "les raisons des corrélations inconnues n'ont pas été lues : la vue "
        "des attestations manque"),
    "politique_presente": (
        "la politique A5 du canon n'a pas été lue : l'absence de lecture "
        "n'est pas une politique observée"),
    "politique_motif": (
        "la politique A5 du canon n'a pas été lue : aucun motif n'est connu"),
    "politique_commit": (
        "la politique A5 du canon n'a pas été lue : aucun commit du canon"),
    "admissions_evaluees": (
        "politique A5 inconnue : aucune admission de réparation n'a pu être "
        "évaluée ; un vide n'est pas un zéro"),
    "refus_motives": (
        "politique A5 inconnue : aucun motif de refus d'admission n'est mesuré"),
    "plans_reproduction": (
        "les plans de reproduction de la cohorte n'ont pas été lus : un plan "
        "absent n'est pas mesuré par ce rapport"),
    "lots_defaut_fenetre": (
        "la cohorte des lots de défaut n'a pas été lue avec ses plans"),
    "plans_incomplets": (
        "les plans de reproduction de la cohorte n'ont pas été lus : les "
        "plans incomplets ne sont pas comptés"),
    "couverture_pct": (
        "la couverture A6 n'est pas calculable : les plans ou la cohorte "
        "n'ont pas été lus"),
    "gestes_avec_digest": (
        "les jalons A7 de la cohorte n'ont pas été lus : le SHA gelé lié au "
        "dernier verdict n'est pas mesuré"),
    "gestes_hors_scope": (
        "les jalons A7 de la cohorte n'ont pas été lus : les gestes hors "
        "portée ne sont pas mesurés"),
    "lots_a7_lus": (
        "les jalons A7 de la cohorte n'ont pas été lus : le nombre de lots "
        "où A7 n'est plus inconnu n'est pas mesuré"),
    "diffs_changes_apres_avis": (
        "les jalons A7 de la cohorte n'ont pas été lus : un diff changé "
        "après le dernier avis n'est pas mesuré"),
    "diffs_hors_perimetre": (
        "les jalons A7 de la cohorte n'ont pas été lus : un diff hors du "
        "périmètre du plan R3 n'est pas mesuré"),
    "hors_portee_pct": (
        "les jalons A7 de la cohorte n'ont pas été lus, ou aucun lot n'y est "
        "lu : la part hors portée n'est pas calculable"),
    "lots_a7_lus_au_gel": (
        "les jalons A7 de la cohorte n'ont pas été lus avec le plan déposé au "
        "gel : la mesure avant mise à jour n'est pas faite"),
    "diffs_hors_perimetre_au_gel": (
        "les jalons A7 de la cohorte n'ont pas été lus avec le plan déposé au "
        "gel : un diff hors du plan avant mise à jour n'est pas mesuré"),
    "gestes_hors_scope_au_gel": (
        "les jalons A7 de la cohorte n'ont pas été lus avec le plan déposé au "
        "gel : les gestes hors portée avant mise à jour ne sont pas mesurés"),
    "hors_portee_pct_au_gel": (
        "les jalons A7 n'ont pas été lus avec le plan déposé au gel, ou aucun "
        "lot n'y est lu : la part hors portée avant mise à jour n'est pas "
        "calculable"),
    "plans_elargis_apres_gel": (
        "les jalons A7 de la cohorte n'ont pas été lus : un plan trop étroit "
        "mis à jour après le gel n'est pas compté"),
    "lots_sans_plan": (
        "les plans de reproduction de la cohorte n'ont pas été lus : un lot "
        "sans plan n'est pas compté"),
    "lots_sans_gel": (
        "les jalons A7 de la cohorte n'ont pas été lus : un lot sans gel "
        "n'est pas compté"),
    "lots_sans_avis": (
        "les jalons A7 de la cohorte n'ont pas été lus : un lot sans verdict "
        "n'est pas compté"),
    "portees_inconnues": (
        "les empreintes de diff de la cohorte n'ont pas été lues : une "
        "empreinte absente ou d'une autre tête n'est pas comptée"),
    "preuves_verification": (
        "les preuves avant/après de la cohorte n'ont pas été lues : une "
        "preuve absente n'est pas mesurée par ce rapport"),
    "non_concluants": (
        "les preuves avant/après de la cohorte n'ont pas été lues : les "
        "non-concluants ne sont pas mesurés"),
    "preuves_non_probantes": (
        "les preuves avant/après de la cohorte n'ont pas été lues"),
    "preuves_rouges_apres": (
        "les preuves avant/après de la cohorte n'ont pas été lues"),
    "preuves_perimees": (
        "les preuves avant/après de la cohorte n'ont pas été lues : un arbre "
        "changé après la preuve n'est pas mesuré"),
    "lots_sans_preuve": (
        "les preuves avant/après de la cohorte n'ont pas été lues : l'absence "
        "de preuve n'est pas comptée"),
    "lots_avec_plan": (
        "les preuves avant/après de la cohorte n'ont pas été lues : les lots "
        "qui portent un plan R3 complet ne sont pas comptés"),
    "probantes_sur_plans": (
        "les preuves avant/après de la cohorte n'ont pas été lues : les "
        "preuves probantes des lots avec plan ne sont pas comptées"),
    "part_preuves_probantes_pct": (
        "les preuves avant/après de la cohorte n'ont pas été lues : la part "
        "des lots avec plan qui ont une preuve probante n'est pas calculable"),
    "preuves_probantes_pct": (
        "les preuves avant/après de la cohorte n'ont pas été lues : la part "
        "des lots avec plan qui ont une preuve probante n'est pas calculable"),
    "decisions_sans_echeance": (
        "aucune mesure des demandes de décision sans échéance dans la fenêtre"),
    "escalades": (
        "aucune mesure des escalades de décision dans la fenêtre"),
    "signaux_apres_livraison": (
        "aucun suivi structuré des signaux après livraison : la résolution "
        "observée n'est pas mesurée"),
    "reprises_par_origine": (
        "le journal A11 des reprises n'a pas été lu dans la fenêtre : "
        "l'origine (opérateur, agent, automate) n'est pas mesurée"),
    "reprises_demandees": (
        "le journal A11 des reprises n'a pas été lu dans la fenêtre : les "
        "intentions demandées ne sont pas mesurées"),
    "reprises_engagees": (
        "le journal A11 des reprises n'a pas été lu dans la fenêtre : les "
        "effets engagés ne sont pas mesurés"),
    "reprises_achevees": (
        "le journal A11 des reprises n'a pas été lu dans la fenêtre : les "
        "issues achevées ne sont pas mesurées"),
    "reprises_evitees": (
        "le journal A11 des reprises n'a pas été lu dans la fenêtre : les "
        "reprises évitées par idempotence ne sont pas mesurées"),
    "reprises_rejouees": (
        "le journal A11 des reprises n'a pas été lu dans la fenêtre : les "
        "tentatives au-delà de la première ne sont pas mesurées"),
    "syntheses": (
        "aucune passe de balayage A12 mesurée ; le rapport ne clôt, ne "
        "supprime et ne répare rien"),
    "derniere_synthese_fenetre": (
        "aucune synthèse A12 déposée dans la fenêtre : la passe quotidienne "
        "n'a pas tourné, ou a échoué avant son écriture"),
    "derniere_synthese_changee": (
        "aucune synthèse A12 déposée dans la fenêtre : la passe quotidienne "
        "n'a pas tourné, ou a échoué avant son écriture"),
    "derniere_synthese_digest": (
        "aucune synthèse A12 déposée dans la fenêtre : la passe quotidienne "
        "n'a pas tourné, ou a échoué avant son écriture"),
    "derniere_synthese_alertes_sans_lot": (
        "aucune synthèse A12 déposée dans la fenêtre : le regroupement des "
        "alertes sans lot n'a pas de source"),
    "alertes_sans_lot_par_cle": (
        "aucune synthèse A12 déposée dans la fenêtre : le regroupement par "
        "clé de cause R2 n'a pas de source"),
    "synthese_sources_defaillantes": (
        "aucune synthèse A12 déposée dans la fenêtre : aucune source n'a été "
        "observée"),
}

#: Limites de lecture, reprises de « Ce que cela permet de conclure ».
LIMITS = {
    "A1": (
        "la cohorte compte les défauts déclarés (app et type), pas tous les "
        "incidents réels",
        "un taux de couverture ne peut pas être calculé sans le dénominateur "
        "des signaux éligibles effectivement reçus",
        "les enveloppes ne couvrent que les alert.raised de la fenêtre ; "
        "fil et boîte ne sont pas balayés par U6 ; les alertes et livraisons "
        "GitHub ont un journal distinct ; un refus ne garde aucun texte",
        "les compteurs A1 du raccord sont ceux de repair_signals.summary/1 ; "
        "l'environnement déclaré (staging) est celui du mesh, pas une preuve "
        "que chaque alerte vient de lui",
        "les occurrences du journal U5 sont le nombre de levées déjà commitées "
        "de chaque clé (point haut de la source), pas un compteur de "
        "livraisons : un rejeu de page ne les augmente pas",
    ),
    "A2": (
        "les qualifications U3 portent sur les enveloppes de la fenêtre ; "
        "faits absents = route unknown ; aucune ouverture de travail",
        "une alerte n'est pas un défaut : les alertes de décision et de runner "
        "n'entrent pas dans la cohorte des défauts",
        "le type d'alerte vient de data->>'alert', la référence de lot de "
        "data->>'lot' ; l'absence de référence ne prouve pas l'absence de défaut",
    ),
    "A3": (
        "superseded_by compte des remplacements, pas nécessairement des "
        "doublons : ne pas l'ajouter aux liens duplicates",
        "zéro doublon technique ouvert ne prouve pas l'absence de doublons "
        "sémantiques ; les liens reconnus sont une borne basse",
        "les récidives de la clé générique du tic paquet peuvent réunir des "
        "causes différentes : une récidive n'est pas une régression démontrée",
        "doublons_techniques_ouverts reflète l'état courant, pas la fenêtre : "
        "un rejeu d'une fenêtre passée ne le reproduit pas",
    ),
    "A4": (
        "une proximité temporelle n'est pas une preuve que le correctif "
        "tournait sur l'hôte du signal",
        "une attestation de staging n'est pas une preuve de résolution",
        "le journal staging est global au mesh (staging.attested ne porte pas "
        "de projet) : il n'est pas filtré par projet",
        "une alerte qui ne porte pas de révision observée reste inconnue : "
        "elle est comptée (correlations_par_verdict, correlations_raisons), "
        "jamais corrélée par défaut",
        "l'hôte vient de data->>'host' quand l'alerte le porte ; sans lui, "
        "aucune portée n'est supposée et la corrélation est inconnue",
        "chaque signal est corrélé à la version attestée sur son hôte à son "
        "instant d'observation (observed_at) ; aucune attestation à cet "
        "instant ou avant, ou un passage de staging en cours, le rend inconnu",
        "l'historique se limite aux attestations encore lisibles : un fichier "
        "actif-<sha>.json ne garde que le dernier passage de son commit, et "
        "les attestations partagées sont bornées (60 jours, 1000 événements)",
        "le journal staging est lu depuis le début de la fenêtre moins la "
        "fraîcheur d'une attestation (7 jours) ; une attestation plus ancienne "
        "que le journal lu est inconnue, et un fichier quotidien absent se lit "
        "comme un jour sans passage",
    ),
    "A5": (
        "politique absente ou inconnue : aucune nouvelle réparation "
        "automatique n'est admise, et ce rapport ne l'active pas",
        "politique vide ou en pause : zéro admission est une mesure, la "
        "politique interdisant toute admission nouvelle ; une politique "
        "présente n'est pas évaluée en tranche 1 (observation seule)",
        "la politique est lue au commit du canon appliqué au moment du "
        "relevé, pas à celui de la fenêtre rejouée",
        "l'interrupteur arrête les admissions, jamais brutalement une action "
        "engagée ; ce lecteur n'actionne aucun interrupteur",
    ),
    "A6": (
        "les retours QA → build constatent des reprises de travail, pas la "
        "reproduction d'un symptôme ni un correctif",
        "la couverture compte le dernier plan complet de chaque lot de "
        "défaut créé dans la fenêtre ; un plan incomplet n'est pas couvert et "
        "reste compté à part",
        "le plan est lu à son dernier dépôt jusqu'à l'instant du relevé, pas "
        "à la date de création du lot : un plan posé après la fenêtre compte "
        "pour un lot créé dans la fenêtre (propriété courante du lot)",
        "aucune admission de réparation n'est lue ici : un plan est une "
        "observation, jamais une autorisation",
    ),
    "A7": (
        "une preuve (hash, attestation) n'est pas une permission ; ce lecteur "
        "ne lit aucun reçu de réparation et n'en crée aucun",
        "un contenu changé après l'accord est hors portée, jamais converti "
        "en accord sur le nouveau diff",
        "le digest est le SHA gelé et l'avis le jalon `verdict` déjà écrit "
        "(§6) : aucun champ d'avis nouveau n'est ajouté",
        "les verdicts sont lus par relecteur, le dernier de chacun ; un "
        "réalignement #2442 recopié sur la nouvelle tête reste lié, un regel "
        "sans report laisse le verdict sur une autre tête",
        "un relecteur dont le siège a été remplacé après un gel garde son "
        "dernier verdict sur l'ancienne tête : le lecteur le compte comme un "
        "diff changé après avis ; la désignation du gel dit si son siège "
        "était encore requis",
        "le périmètre comparé est le `scope` du dernier plan R3 complet ; un "
        "lot sans plan ou au plan incomplet reste inconnu, jamais zéro",
        "l'empreinte comparée est la source `diff` (#4173), jamais "
        "l'estimation d'intake ni le périmètre manuel ; une empreinte absente "
        "ou d'une autre tête rend la portée inconnue",
        "la lecture ne relit pas le journal #2442 : elle s'appuie sur les "
        "jalons de gel et de verdict déjà écrits",
        "un geste hors portée est compté, jamais refusé par ce lecteur : "
        "aucune condition de porte, tranche 1 en observation seule",
        "`gestes_avec_digest` (avis liés au gel, tous `ok` : un refus "
        "n'autorise rien) et `gestes_hors_scope` (diff changé après avis, "
        "plan ou non, ou hors du plan) sont deux mesures indépendantes : un "
        "même lot peut être compté dans les deux",
        "#11146 : le plan couvre son `scope` et le fichier de son témoin "
        "négatif ; la part hors portée est mesurée avec le plan déposé au "
        "plus tard au gel (`_au_gel`, avant mise à jour) et avec le dernier "
        "plan (après) ; `plans_elargis_apres_gel` compte les plans trop "
        "étroits redéposés, `diffs_hors_perimetre` les débordements restants",
        "`lots_sans_plan` compte les lots dont le périmètre reste inconnu "
        "même quand leur avis est lié au gel ; `lots_a7_lus` ne compte que "
        "les lots où les deux mesures sont connues",
    ),
    "A8": (
        "absence de preuve n'est jamais verte ; le non-concluant ne retient "
        "pas à lui seul paquet ou release (canon §3)",
        "le rapport ne rejoue aucun test et ne signe aucune preuve",
        "une preuve n'est probante que rouge sur l'arbre de base puis verte "
        "sur l'arbre gelé, pour le dernier gel et le dernier plan du lot ; "
        "un regel ou un plan changé la rend périmée",
        "la preuve est une observation : absente ou non concluante, elle ne "
        "retient ni gel, ni avis, ni paquet, ni fusion",
        "la part des preuves probantes se calcule sur les lots qui portent un "
        "plan R3 complet (schéma) : un lot sans plan n'entre ni au numérateur "
        "ni au dénominateur, et un plan n'est complet au sens R4 qu'avec une "
        "preuve rouge sur l'arbre de base puis verte sur l'arbre gelé",
    ),
    "A9": (
        "une alerte de décision prouve l'usage de la file, pas l'absence de "
        "mécanisme d'échéance",
        "aucun silence, délai ou escalade ne vaut approbation (décision 0022)",
    ),
    "A10": (
        "l'absence de nouveaux signaux n'est une preuve utile que si la source "
        "est fraîche et son exposition connue",
        "une récidive après version active rouvre le diagnostic, elle "
        "n'efface pas l'historique",
        "le journal staging est global au mesh : il n'est pas filtré par projet",
    ),
    "A11": (
        "un snapshot staging.sequence n'est pas une tentative : les événements "
        "ne sont pas des reprises",
        "un événement sans run ne compte pas comme un run ; les runs distincts "
        "sont un plancher, pas un total de tentatives",
        "QA → build ne mesure pas les redémarrages manuels de processus",
        "le journal A11 reçoit les reprises manuelles appliquées (resume, "
        "adopt) et les relances automatiques d'une consigne en attente "
        "consommée par le runner (origine automatique) ; les autres relances "
        "du runner (reprise d'attache morte, relance cadencée après échec, "
        "réveil programmé) ne sont pas encore raccordées",
        "une tentative au-delà de la première est une reprise (`retries`) ; le "
        "journal garde aussi la première tentative comme dénominateur",
    ),
    "A12": (
        "la passe quotidienne observe et synthétise seulement : elle n'ouvre "
        "aucun lot, ne ferme rien et ne répare rien (tranche 1, #222968 a)",
        "une seule synthèse par fenêtre journalière ; une relève du bail "
        "reprend le curseur, une fenêtre déjà synthétisée n'est pas réécrite",
        "les alertes sans lot sont groupées par clé de cause R2 ; sans clé "
        "(N-1), le type d'alerte est le groupe, compté à part "
        "(`sans_cle_cause`)",
        "une page et un nombre de pages bornés : un regroupement tronqué est "
        "partiel (`tronque`), jamais présenté comme un total exact",
        "une source illisible est nommée dans la synthèse "
        "(`sources_defaillantes`) et laisse ses compteurs inconnus, jamais à "
        "zéro",
        "le rapport lit la dernière synthèse de sa fenêtre ; il n'en produit "
        "pas et ne relit pas les fenêtres antérieures",
        "une alerte sans référence de lot signale un runner, pas "
        "nécessairement un défaut de code",
    ),
}

# -- fenêtre -----------------------------------------------------------------

class RepairReportError(Exception):
    """Argument ou fenêtre invalide (rendu en code 2 par la CLI)."""


def parse_instant(text: str) -> float:
    """Un instant ISO 8601 **avec fuseau**, ramené en UTC (epoch)."""
    if not isinstance(text, str) or not text.strip():
        raise RepairReportError("instant ISO 8601 attendu")
    value = text.strip()
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise RepairReportError("instant ISO 8601 illisible : %r" % text) from exc
    if moment.tzinfo is None:
        raise RepairReportError(
            "instant sans fuseau : %r (fenêtre UTC fixe, ajouter Z ou +00:00)"
            % text)
    return moment.astimezone(timezone.utc).timestamp()


def iso_z(ts: float) -> str:
    """Un epoch en ISO 8601 UTC, `Z` compris (microsecondes si présentes)."""
    moment = datetime.fromtimestamp(float(ts), timezone.utc)
    if moment.microsecond:
        return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _instant(value: Any) -> float:
    if isinstance(value, str):
        return parse_instant(value)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise RepairReportError("instant illisible : %r" % (value,)) from exc


def window(*, now: Any = None, days: int = DEFAULT_DAYS,
           start: str | None = None, end: str | None = None) -> tuple[float, float]:
    """Bornes `[start, end[` d'une fenêtre UTC fixe.

    * `start` et `end` : bornes explicites (rejeu d'une fenêtre passée) ;
    * `start` seul : `end = start + days` ;
    * `end` seul : `start = end - days` ;
    * aucun : `end = now` (ou l'instant courant), `start = end - days`.
    """
    if isinstance(days, bool) or not isinstance(days, int) or not 0 < days <= MAX_DAYS:
        raise RepairReportError("--days attend un entier entre 1 et %d" % MAX_DAYS)
    at = _instant(now) if now is not None else time.time()
    start_ts = parse_instant(start) if start else None
    end_ts = parse_instant(end) if end else None
    if start_ts is not None and end_ts is not None:
        pass
    elif start_ts is not None:
        end_ts = start_ts + days * 86400.0
    elif end_ts is not None:
        start_ts = end_ts - days * 86400.0
    else:
        end_ts = at
        start_ts = end_ts - days * 86400.0
    if end_ts <= start_ts:
        raise RepairReportError("fenêtre vide ou inversée : [%s, %s["
                                % (iso_z(start_ts), iso_z(end_ts)))
    return start_ts, end_ts


# -- lectures (requêtes reproductibles de l'étude) ---------------------------
#
# psycopg traite `%` dans une requête paramétrée : un `%` littéral (joker
# LIKE) s'y écrit `%%`. Le pilote psql (`db.bind`) ne réécrit que `%s` et
# laisse `%%` au serveur, où deux jokers consécutifs valent le même joker.

_COHORT_SQL = """
    SELECT count(*) AS lots,
           count(*) FILTER (WHERE source LIKE 'empreinte:%%') AS empreinte_lots,
           count(DISTINCT lower(source)) FILTER (WHERE source LIKE 'empreinte:%%')
               AS empreinte_cles,
           count(*) FILTER (WHERE superseded_by IS NOT NULL) AS remplaces,
           count(*) FILTER (WHERE title LIKE '%%récidive de #%%') AS recidives,
           count(*) FILTER (WHERE source LIKE 'empreinte:%%:paquet-horaire:tick:%%'
                              AND title LIKE '%%récidive de #%%') AS recidives_cle_paquet
      FROM work_items
     WHERE app = %s AND type = 'bug'
       AND created_at >= to_timestamp(%s)
       AND created_at <  to_timestamp(%s)
"""

#: R3 (#10397) : la couverture A6 — un lot de défaut de la cohorte par ligne,
#: avec le dernier plan structuré déposé jusqu'à l'instant du relevé. Le LEFT
#: JOIN garde les lots sans plan : le dénominateur est la cohorte entière.
_PLAN_COVERAGE_SQL = """
    WITH cohort AS (
      SELECT id
        FROM work_items
       WHERE app = %s AND type = 'bug'
         AND created_at >= to_timestamp(%s)
         AND created_at <  to_timestamp(%s)
    )
    SELECT c.id AS work_item_id, e.evidence
      FROM cohort c
      LEFT JOIN LATERAL (
        SELECT evidence
          FROM work_item_events
         WHERE work_item_id = c.id
           AND evidence IS NOT NULL
           AND evidence->>'schema' = %s
           AND created_at <= to_timestamp(%s)
         ORDER BY id DESC
         LIMIT 1
      ) e ON true
     ORDER BY c.id
"""

#: R4 (#10398) : la lecture A8 — un lot de défaut de la cohorte par ligne,
#: avec sa dernière preuve avant/après, son dernier gel et son dernier plan,
#: tous jusqu'à l'instant du relevé. Le LEFT JOIN garde les lots sans preuve.
_PROOF_SQL = """
    WITH cohort AS (
      SELECT id
        FROM work_items
       WHERE app = %s AND type = 'bug'
         AND created_at >= to_timestamp(%s)
         AND created_at <  to_timestamp(%s)
    )
    SELECT c.id AS work_item_id, p.evidence AS proof, f.sha AS freeze_sha,
           r.evidence AS plan
      FROM cohort c
      LEFT JOIN LATERAL (
        SELECT evidence FROM work_item_events
         WHERE work_item_id = c.id AND evidence IS NOT NULL
           AND evidence->>'schema' = %s AND created_at <= to_timestamp(%s)
         ORDER BY id DESC LIMIT 1
      ) p ON true
      LEFT JOIN LATERAL (
        SELECT sha FROM work_item_milestones
         WHERE work_item_id = c.id AND kind = 'frozen'
           AND at <= to_timestamp(%s)
         ORDER BY at DESC, id DESC LIMIT 1
      ) f ON true
      LEFT JOIN LATERAL (
        SELECT evidence FROM work_item_events
         WHERE work_item_id = c.id AND evidence IS NOT NULL
           AND evidence->>'schema' = %s AND created_at <= to_timestamp(%s)
         ORDER BY id DESC LIMIT 1
      ) r ON true
     ORDER BY c.id
"""

#: R5 (#10399) : la lecture A7 — un lot de défaut de la cohorte par ligne,
#: avec son dernier gel, son dernier plan, le plan déposé au plus tard au gel
#: (#11146), sa dernière preuve A8 (#11145) et les derniers verdicts (un par
#: relecteur) jusqu'à l'instant du relevé. Les verdicts sont lus par
#: `DISTINCT ON` avant le gel de l'instant : un verdict postérieur au relevé
#: n'entre pas. L'empreinte `diff` (#4173) est du domaine dev : le noyau la
#: lit par le contrat de stockage (`work_footprints.for_items`) et l'attache
#: après coup, jamais par un SQL propre (test_7650). Le LEFT JOIN garde les
#: lots sans plan, sans preuve, sans gel ou sans avis.
_AUTHORITY_SQL = """
    WITH cohort AS (
      SELECT id
        FROM work_items
       WHERE app = %s AND type = 'bug'
         AND created_at >= to_timestamp(%s)
         AND created_at <  to_timestamp(%s)
    ),
    latest_verdicts AS (
      SELECT DISTINCT ON (m.work_item_id, m.actor)
             m.work_item_id, m.sha, m.verdict, m.actor
        FROM work_item_milestones m
        JOIN cohort c ON c.id = m.work_item_id
       WHERE m.kind = 'verdict'
         AND m.at <= to_timestamp(%s)
       ORDER BY m.work_item_id, m.actor, m.at DESC, m.id DESC
    )
    SELECT c.id AS work_item_id,
           f.sha AS freeze_sha,
           r.evidence AS plan,
           g.evidence AS plan_at_freeze,
           p.evidence AS proof,
           v.verdicts AS verdicts
      FROM cohort c
      LEFT JOIN LATERAL (
        SELECT sha, at FROM work_item_milestones
         WHERE work_item_id = c.id AND kind = 'frozen'
           AND at <= to_timestamp(%s)
         ORDER BY at DESC, id DESC LIMIT 1
      ) f ON true
      LEFT JOIN LATERAL (
        SELECT evidence FROM work_item_events
         WHERE work_item_id = c.id AND evidence IS NOT NULL
           AND evidence->>'schema' = %s AND created_at <= to_timestamp(%s)
         ORDER BY id DESC LIMIT 1
      ) r ON true
      -- #11146 : le plan déposé au plus tard au dernier gel (avant mise à
      -- jour), même schéma que `r`.
      LEFT JOIN LATERAL (
        SELECT evidence FROM work_item_events
         WHERE work_item_id = c.id AND evidence IS NOT NULL
           AND evidence->>'schema' = %s AND created_at <= f.at
         ORDER BY id DESC LIMIT 1
      ) g ON true
      LEFT JOIN LATERAL (
        SELECT evidence FROM work_item_events
         WHERE work_item_id = c.id AND evidence IS NOT NULL
           AND evidence->>'schema' = %s AND created_at <= to_timestamp(%s)
         ORDER BY id DESC LIMIT 1
      ) p ON true
      LEFT JOIN LATERAL (
        SELECT jsonb_agg(jsonb_build_object(
                   'sha', l.sha, 'verdict', l.verdict, 'actor', l.actor)
                 ORDER BY l.actor) AS verdicts
          FROM latest_verdicts l
         WHERE l.work_item_id = c.id
      ) v ON true
     ORDER BY c.id
"""

_ALERTS_SQL = """
    SELECT data->>'alert' AS alerte, count(*) AS levees,
           count(*) FILTER (WHERE data->>'lot' IS NULL) AS sans_reference_lot
      FROM ameesh_events
     WHERE type = 'alert.raised' AND project = %s
       AND created_at >= to_timestamp(%s)
       AND created_at <  to_timestamp(%s)
     GROUP BY 1
     ORDER BY 1
"""

_OCCURRENCES_SQL = """
    SELECT count(*) AS notes, count(DISTINCT e.work_item_id) AS lots
      FROM work_item_events e
      JOIN work_items w ON w.id = e.work_item_id
     WHERE w.app = %s
       AND e.note LIKE 'Empreinte revue%%'
       AND e.created_at >= to_timestamp(%s)
       AND e.created_at <  to_timestamp(%s)
"""

_OPEN_DUPLICATES_SQL = """
    SELECT lower(source) AS cle, count(*) AS lots
      FROM work_items
     WHERE app = %s AND source LIKE 'empreinte:%%'
       AND state NOT IN ('merged', 'promoted', 'delivered', 'closed')
     GROUP BY 1
    HAVING count(*) > 1
"""

_DUPLICATE_LINKS_SQL = """
    SELECT count(DISTINCT w.id) AS lots
      FROM work_items w
      JOIN work_item_links l ON l.work_item_id = w.id AND l.kind = 'duplicates'
     WHERE w.app = %s AND w.type = 'bug'
       AND w.created_at >= to_timestamp(%s)
       AND w.created_at <  to_timestamp(%s)
"""

#: le lag se calcule sur l'histoire entière avant de filtrer la fenêtre
#: (commentaire de la requête de l'étude) ; `e.created_at < end` borne la
#: partition sans perdre l'événement précédant la borne.
_QA_RETURNS_SQL = """
    WITH transitions AS (
      SELECT e.work_item_id, e.state, e.created_at,
             lag(e.state) OVER (PARTITION BY e.work_item_id ORDER BY e.id) AS precedent
        FROM work_item_events e
        JOIN work_items w ON w.id = e.work_item_id
       WHERE w.app = %s
         AND e.created_at < to_timestamp(%s)
    )
    SELECT count(*) AS reprises, count(DISTINCT work_item_id) AS lots
      FROM transitions
     WHERE precedent = 'qa' AND state = 'build'
       AND created_at >= to_timestamp(%s)
"""

#: journal global du mesh : les attestations ne portent pas de projet
_STAGING_SQL = """
    SELECT type, count(*) AS evenements, count(DISTINCT data->>'run') AS runs
      FROM ameesh_events
     WHERE type IN ('staging.sequence', 'staging.attested', 'staging.request')
       AND created_at >= to_timestamp(%s)
       AND created_at <  to_timestamp(%s)
     GROUP BY type
     ORDER BY type
"""

#: #6323 : une ligne par alerte levée, pour l'enveloppe A1 (U2) et la
#: corrélation A4 (U4). L'identité durable est la clé d'alerte
#: (`data->>'key'`, sha256 de alert_ack), jamais le texte ; l'hôte et une
#: éventuelle révision observée sont lus quand l'émetteur les porte.
#: `_envelopes` regroupe les levées de même clé (occurrence = nombre de
#: lignes) ; l'ordre chronologique garde la dernière levée comme représentante.
#: R2 (#10396) : `cause_key` et `emitter_host` sont des champs additifs de
#: l'événement ; un événement N-1 qui ne les porte pas reste lisible et laisse
#: ces valeurs inconnues. La version reste `revision` (compatibilité) puis
#: `observed_version` (nouveaux producteurs).
_SIGNAL_ALERTS_SQL = """
    SELECT data->>'key' AS cle,
           data->>'alert' AS alerte,
           data->>'lot' AS lot,
           data->>'host' AS hote,
           data->>'emitter_host' AS hote_emetteur,
           data->>'revision' AS revision,
           data->>'observed_version' AS version_observee,
           data->>'cause_key' AS cle_cause,
           data->>'since' AS depuis,
           extract(epoch FROM created_at) AS cree
      FROM ameesh_events
     WHERE type = 'alert.raised' AND project = %s
       AND created_at >= to_timestamp(%s)
       AND created_at <  to_timestamp(%s)
     ORDER BY created_at, id
"""

#: #10400 (R7/U18) : les synthèses A12 déjà déposées dans la fenêtre, la plus
#: récente d'abord. Le type vient de la passe (`repair_sweep.EVENT`) : le
#: rapport ne connaît pas le schéma de la synthèse au-delà de ce qu'il publie.
_SWEEP_SQL = """
    SELECT id, extract(epoch FROM created_at) AS cree, data
      FROM ameesh_events
     WHERE type = %s AND project = %s
       AND created_at >= to_timestamp(%s)
       AND created_at <  to_timestamp(%s)
     ORDER BY id DESC
     LIMIT 100
"""


def read(db, *, project: str = DEFAULT_PROJECT, now: Any = None,
         days: int = DEFAULT_DAYS, start: str | None = None,
         end: str | None = None,
         policy: repair_policy.Policy | None = None) -> dict[str, Any]:
    """Lit les mesures de la fenêtre et rend le rapport (`build`).

    `policy` : la politique A5 déjà lue au canon (`load_policy`) ; sans elle,
    A5 reste inconnu.

    Toutes les requêtes sont des SELECT, exécutées dans une transaction
    `READ ONLY` : une écriture accidentelle échouerait avant de modifier quoi
    que ce soit.
    """
    at = _instant(now) if now is not None else float(int(time.time()))
    start_ts, end_ts = window(now=at, days=days, start=start, end=end)
    with db.transaction() as tx:
        tx.execute("SET TRANSACTION READ ONLY")
        results = tx.query_batch([
            (_COHORT_SQL, (project, start_ts, end_ts)),
            (_ALERTS_SQL, (project, start_ts, end_ts)),
            (_OCCURRENCES_SQL, (project, start_ts, end_ts)),
            (_OPEN_DUPLICATES_SQL, (project,)),
            (_DUPLICATE_LINKS_SQL, (project, start_ts, end_ts)),
            (_QA_RETURNS_SQL, (project, end_ts, start_ts)),
            (_STAGING_SQL, (start_ts, end_ts)),
            (_SIGNAL_ALERTS_SQL, (project, start_ts, end_ts)),
            (_PLAN_COVERAGE_SQL, (project, start_ts, end_ts,
                                  reproduction_plan.SCHEMA, at)),
            (_PROOF_SQL, (project, start_ts, end_ts, repair_proof.SCHEMA, at,
                          at, reproduction_plan.SCHEMA, at)),
            (_AUTHORITY_SQL, (project, start_ts, end_ts, at, at,
                              reproduction_plan.SCHEMA, at,
                              reproduction_plan.SCHEMA,
                              repair_proof.SCHEMA, at)),
        ])
        journal_summary = storage.of(tx).repair_signals.summary(
            project=project, since=start_ts, until=end_ts)
        retry_summary = storage.of(tx).repair_signals.retry_summary(
            project=project, since=start_ts, until=end_ts)
        # #10400 (R7/U18) : les synthèses A12 de la fenêtre, lues dans la même
        # transaction en lecture seule. Le type est porté par la passe
        # elle-même ; son absence (journal purgé, passe jamais lancée) est une
        # liste vide, donc un zéro mesuré, jamais une inconnue.
        from . import repair_sweep
        sweeps = tx.query(_SWEEP_SQL, (repair_sweep.EVENT, project,
                                       start_ts, end_ts))
        # #10399 : l'empreinte `diff` (table dev) est lue par le contrat de
        # stockage, dans la même transaction en lecture seule.
        authority_rows = _with_diff_footprints(tx, results[-1], at)
        results = results[:-1]
    cohort_rows, alert_rows, occurrence_rows, open_rows, link_rows, qa_rows, \
        staging_rows, signal_rows, plan_rows, proof_rows = results
    # #6323 : la vue des attestations et le journal se lisent hors de la
    # transaction en lecture seule. Sans aucun signal, ces lectures ne
    # servent à rien : les compteurs A4 sont alors des zéros mesurés.
    active = journal = journal_since = None
    if signal_rows:
        # #11148 : l'historique des attestations et le journal de toute la
        # fenêtre, pour corréler chaque signal à son instant d'observation.
        # Une attestation retenue peut précéder la fenêtre d'au plus la
        # fraîcheur d'A4 : le journal est lu depuis là, et une attestation
        # plus ancienne que sa couverture réelle reste inconnue.
        since = iso_z(start_ts - repair_correlation.DUREE_MAX_ATTESTATION_S)
        active = repair_correlation.history_view(db)
        journal = repair_correlation.journal_view(since, iso_z(end_ts))
        journal_since = repair_correlation.journal_start(since, iso_z(end_ts))
    return build(
        project=project, at=at, start=start_ts, end=end_ts,
        cohort=cohort_rows[0] if cohort_rows else None,
        alerts=alert_rows,
        occurrences=occurrence_rows[0] if occurrence_rows else None,
        open_duplicates=open_rows,
        duplicate_links=link_rows[0] if link_rows else None,
        qa_returns=qa_rows[0] if qa_rows else None,
        staging=staging_rows,
        signal_alerts=signal_rows,
        journal_summary=journal_summary,
        retry_summary=retry_summary,
        active=active,
        journal=journal,
        journal_since=journal_since,
        policy=policy,
        plans=plan_rows,
        proofs=proof_rows,
        authority=authority_rows,
        sweeps=sweeps,
    )


# -- calcul (pur, témoin-testable sans base) ---------------------------------

def _with_diff_footprints(tx, rows: Sequence[Mapping[str, Any]] | None,
                          at: float) -> list[dict[str, Any]]:
    """#10399 : attache l'empreinte `diff` (#4173) aux lots de la cohorte.

    `work_item_footprints` est une table du domaine dev : le noyau la lit par
    le contrat de stockage (`work_footprints.for_items`), jamais par un SQL
    propre (test_7650). Seules les lignes de source `diff` et créées au plus
    tard à l'instant du relevé sont retenues ; une empreinte absente, d'une
    autre tête ou d'une autre source laisse la portée inconnue.
    """
    rows = list(rows or ())
    if not rows:
        return rows
    ids = [int(row["work_item_id"]) for row in rows]
    found = storage.of(tx).work_footprints.for_items(ids)
    by_lot: dict[int, dict[str, set[str]]] = {}
    for line in found or ():
        if str(line.get("source") or "") != "diff":
            continue
        created = line.get("created_ts")
        try:
            if created is not None and float(created) > float(at):
                continue
        except (TypeError, ValueError):
            continue
        entry = by_lot.setdefault(int(line["work_item_id"]),
                                  {"paths": set(), "heads": set()})
        path = str(line.get("path") or "").strip()
        if path:
            entry["paths"].add(path)
        head = str(line.get("head") or "").strip().lower()
        if head:
            entry["heads"].add(head)
    attached = []
    for row in rows:
        row = dict(row)
        entry = by_lot.get(int(row["work_item_id"]))
        row["diff_paths"] = sorted(entry["paths"]) if entry else None
        row["diff_heads"] = sorted(entry["heads"]) if entry else None
        attached.append(row)
    return attached


def _int(row: Mapping[str, Any] | None, key: str) -> int | None:
    if not row or key not in row or row[key] is None:
        return None
    try:
        return int(row[key])
    except (TypeError, ValueError):
        return None


def _sum(rows: Iterable[Mapping[str, Any]] | None, key: str) -> int | None:
    if rows is None:
        return None
    total = 0
    for row in rows:
        value = _int(row, key)
        if value is not None:
            total += value
    return total


def _alerts(rows: Sequence[Mapping[str, Any]] | None
            ) -> tuple[int | None, dict[str, int] | None, int | None]:
    """Total, ventilation par type et alertes sans référence de lot.

    Une alerte décision ou runner ne devient jamais un défaut : ce calcul ne
    touche pas la cohorte (A1).
    """
    if rows is None:
        return None, None, None
    by_type: dict[str, int] = {}
    for row in rows:
        name = str(row.get("alerte") or "inconnu")
        by_type[name] = by_type.get(name, 0) + (_int(row, "levees") or 0)
    return (sum(by_type.values()), dict(sorted(by_type.items())),
            _sum(rows, "sans_reference_lot"))


def _staging(rows: Sequence[Mapping[str, Any]] | None
             ) -> dict[str, int | None]:
    """Compteurs staging : événements et runs distincts restent séparés."""
    if rows is None:
        return {"sequence_events": None, "sequence_runs": None,
                "attested": None, "requests": None}
    by_type = {row.get("type"): row for row in rows if row.get("type")}

    def value(kind: str, key: str) -> int:
        row = by_type.get(kind)
        if row is None:
            return 0
        return _int(row, key) or 0

    return {"sequence_events": value("staging.sequence", "evenements"),
            "sequence_runs": value("staging.sequence", "runs"),
            "attested": value("staging.attested", "evenements"),
            "requests": value("staging.request", "evenements")}


def _number(value: Any) -> float | None:
    """Un epoch numérique, ou None : une chaîne illisible ne devient pas 0."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _envelopes(rows: Sequence[Mapping[str, Any]],
               *, project: str, environment: str, received_at: str
               ) -> tuple[list, list[list[str]], Counter]:
    """Construit les enveloppes A1 d'un lot de `alert.raised`.

    Rend `(signaux, portées, refus)` : la portée d'hôte de chaque signal (vide
    quand l'alerte n'en porte pas) et les refus motivés. Un refus n'arrête pas
    le rapport et ne recopie aucun texte de l'alerte.

    Une même clé levée N fois reste **une** enveloppe (identité stable de U2)
    dont l'`occurrence` vaut N : `signaux_recus` compte les signaux distincts
    et `signaux_occurrences` les levées. La dernière levée représente
    l'enveloppe (version observée et hôte les plus récents) ; un champ qu'elle
    ne porte pas reste inconnu, jamais emprunté à une levée antérieure.

    R2 (#10396) : la clé de cause de l'alerte entre dans l'enveloppe A1. La
    portée A4 est l'hôte émetteur (`emitter_host`, celui dont la version
    installée est portée) ; un événement N-1 sans ce champ garde l'hôte
    historique (`host`), et sans aucun des deux aucune portée n'est supposée.
    """
    last: dict[str, Any] = {}
    scopes: dict[str, list[str]] = {}
    refused: Counter = Counter()
    for row in rows:
        observed = _number(row.get("depuis"))
        if observed is None:
            observed = _number(row.get("cree"))
        alert = {"schema": "ameesh-alert/1", "key": row.get("cle"),
                 "project": project}
        if observed is not None:
            alert["since"] = observed
        try:
            signal = repair_signals.from_alert(
                alert, project=project, environment=environment,
                received_at=received_at,
                cause_key=(row.get("cle_cause") or ""),
                observed_version=(row.get("revision")
                                  or row.get("version_observee") or ""))
        except repair_signals.SignalError as exc:
            refused[str(exc)] += 1
            continue
        previous = last.get(signal.id)
        if previous is not None:
            signal = replace(signal, occurrence=previous.occurrence + 1)
        last[signal.id] = signal
        host = row.get("hote_emetteur") or row.get("hote")
        scopes[signal.id] = ([host] if isinstance(host, str) and host.strip()
                             else [])
    signals = list(last.values())
    return signals, [scopes[signal.id] for signal in signals], refused


def _signal_counters(summary: Mapping[str, Any] | None, refused: Counter | None
                     ) -> dict[str, Any]:
    """Les compteurs A1 du raccord U2, ou des inconnues nommées."""
    if summary is None:
        return {name: None for name in SIGNAL_COUNTERS}
    unknown = summary.get("unknown") or {}
    return {
        "signaux_recus": summary["signals"],
        "signaux_occurrences": summary["occurrences"],
        "signaux_par_source": dict(summary["by_source"]),
        "signaux_par_environnement": dict(summary["by_environment"]),
        "signaux_par_issue": dict(summary["by_outcome"]),
        "signaux_sans_cle_cause": int(unknown.get("cause_key", 0)),
        "signaux_sans_version_observee": int(unknown.get("observed_version", 0)),
        "signaux_sans_date_observation": int(unknown.get("observed_at", 0)),
        "signaux_refuses": sum((refused or Counter()).values()),
        "signaux_refuses_raisons": dict(sorted((refused or Counter()).items())),
    }


def _correlations(signals: Sequence, scopes: Sequence[Sequence[str]], *,
                  active: Mapping[str, Any], journal: Sequence[Mapping[str, Any]],
                  at: float, is_ancestor=None,
                  journal_since: float | None = None) -> list[dict]:
    """La corrélation A4 de chaque enveloppe, à son instant d'observation.

    #11148 : `active` est l'historique des attestations par hôte
    (`history_view`, ou une vue `active_view` d'une entrée par hôte) ; chaque
    signal est corrélé à la version attestée à son `observed_at`, jamais à
    celle du relevé (`at`, gardé pour la signature).
    """
    return [repair_correlation.correlate_at_observation(
                signal.record(), active, journal=journal or (),
                hosts=list(scope) or None, is_ancestor=is_ancestor,
                journal_since=journal_since)
            for signal, scope in zip(signals, scopes)]


def _correlation_counters(reports: Sequence[Mapping[str, Any]] | None
                          ) -> dict[str, Any]:
    """Les compteurs A4 du raccord U4, ou des inconnues nommées."""
    if reports is None:
        return {name: None for name in CORRELATION_COUNTERS}
    verdicts = Counter(report.get("verdict") for report in reports)
    raisons = Counter(report.get("raison") for report in reports
                      if report.get("verdict") == repair_correlation.INCONNU
                      and report.get("raison"))
    return {
        "signaux_correles": sum(count for verdict, count in verdicts.items()
                                if verdict != repair_correlation.INCONNU),
        "correlations_inconnues": verdicts.get(repair_correlation.INCONNU, 0),
        "correlations_par_verdict": dict(sorted(verdicts.items())),
        "correlations_raisons": dict(sorted(raisons.items())),
    }


#: #10395 — états A5 connus : une politique vide ou en pause interdit toute
#: admission nouvelle, d'où un zéro mesuré et un motif explicite.
POLICY_EMPTY = "vide"
POLICY_PAUSED = "en pause"
POLICY_PRESENT = "présente"
POLICY_MOTIVES = {
    POLICY_EMPTY: "politique vide",
    POLICY_PAUSED: "admissions en pause",
    POLICY_PRESENT: "règles inscrites",
}


def _policy_counters(policy: repair_policy.Policy | None
                     ) -> tuple[dict[str, Any], dict[str, str]]:
    """Les compteurs A5 depuis la politique U8, et leurs raisons d'inconnu.

    Vide ou en pause : l'état, le motif et deux zéros mesurés (aucune
    admission ne peut être évaluée ni refusée par ce rapport). Présente :
    l'état est connu, les admissions ne sont pas évaluées en tranche 1.
    Absente, illisible ou invalide : tout reste inconnu, avec le code du
    lecteur dans la raison.
    """
    if policy is None:
        return {"politique_presente": None, "politique_motif": None,
                "politique_commit": None, "admissions_evaluees": None,
                "refus_motives": None}, {}
    commit = policy.commit or None
    if policy.reason == "policy-empty":
        state = POLICY_EMPTY
    elif not policy.reason and policy.paused:
        state = POLICY_PAUSED
    elif not policy.reason:
        state = POLICY_PRESENT
    else:
        why = ("politique A5 %s au canon (%s) : observation seule, ni zéro "
               "ni politique supposés" % (
                   "absente" if policy.reason == "policy-absent"
                   else "illisible", policy.reason))
        return {"politique_presente": None, "politique_motif": None,
                "politique_commit": commit, "admissions_evaluees": None,
                "refus_motives": None}, {
            "politique_presente": why, "politique_motif": why,
            "politique_commit": why, "admissions_evaluees": why,
            "refus_motives": why}
    measured = 0 if state != POLICY_PRESENT else None
    why = ("politique présente : aucune admission n'est évaluée en tranche 1 "
           "(observation seule, U9–U12 retenus)")
    return {"politique_presente": state,
            "politique_motif": POLICY_MOTIVES[state],
            "politique_commit": commit,
            "admissions_evaluees": measured,
            "refus_motives": measured}, (
        {} if measured is not None else
        {"admissions_evaluees": why, "refus_motives": why})


def load_policy(cfg, project: str) -> repair_policy.Policy:
    """La politique A5 du canon appliqué, par le lecteur U8 (#10395).

    Le premier canon configuré et sa première source git font foi (comme le
    calendrier de release). Sans canon lisible, la politique est illisible,
    jamais vide.
    """
    from . import canon as canon_mod
    try:
        canons = canon_mod.load_configured(cfg)
        source = next((src for src in canons[0].sources
                       if src.mode == "git" and src.repo and src.commit),
                      None) if canons else None
    except Exception:  # noqa: BLE001 - canon illisible : politique inconnue
        source = None
    if source is None:
        return repair_policy.Policy(
            project, reason="policy-unreadable",
            detail="No readable git canon: observation only")
    return repair_policy.load(source.repo, source.commit, project)


def _capability(ident: str, title: str, counters: Mapping[str, Any],
                limits: Sequence[str],
                reasons: Mapping[str, str] | None = None) -> dict[str, Any]:
    unknown = {key: (reasons or {}).get(key) or UNKNOWN.get(key, DEFAULT_UNKNOWN)
               for key, value in counters.items() if value is None}
    return {"id": ident, "title": title, "counters": dict(counters),
            "unknown": unknown, "limits": list(limits)}


def _synthesis_counters(rows: Sequence[Mapping[str, Any]] | None
                        ) -> tuple[dict[str, Any], dict[str, str]]:
    """#10400 : A12 lit les synthèses déposées, la plus récente d'abord.

    `rows is None` : la lecture n'a pas eu lieu, tout est inconnu. Une liste
    vide est un zéro mesuré pour `syntheses`, mais les grandeurs de la
    dernière synthèse restent inconnues (il n'y en a aucune) et leur raison
    le dit. Une synthèse dont la source des alertes a échoué laisse le
    regroupement inconnu, jamais un dictionnaire vide.
    """
    latest_keys = ("derniere_synthese_fenetre", "derniere_synthese_changee",
                   "derniere_synthese_digest",
                   "derniere_synthese_alertes_sans_lot",
                   "alertes_sans_lot_par_cle", "synthese_sources_defaillantes")
    if rows is None:
        return ({"syntheses": None, **{key: None for key in latest_keys}}, {})
    parsed = []
    for row in rows:
        data = row.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                data = None
        parsed.append(data if isinstance(data, dict) else None)
    counters: dict[str, Any] = {"syntheses": len(rows)}
    reasons: dict[str, str] = {}
    # la première ligne est la plus récente : une synthèse illisible ne fait
    # pas remonter une synthèse antérieure à sa place.
    latest = parsed[0] if parsed else None
    if latest is None:
        why = UNKNOWN["derniere_synthese_fenetre"]
        counters.update({key: None for key in latest_keys})
        return counters, {key: why for key in latest_keys}
    window = latest.get("window") or {}
    alerts = latest.get("alertes_sans_lot")
    groups = None if alerts is None else alerts.get("par_cle")
    by_key = None
    if groups is not None:
        by_key = {}
        for group in groups:
            if not isinstance(group, Mapping) or group.get("cle") is None:
                continue
            count = _int(group, "alertes")
            if count is not None:
                by_key[str(group["cle"])] = count
    counters.update({
        "derniere_synthese_fenetre": window.get("end"),
        "derniere_synthese_changee": latest.get("changed"),
        "derniere_synthese_digest": latest.get("digest"),
        "derniere_synthese_alertes_sans_lot":
            None if alerts is None else alerts.get("total"),
        "alertes_sans_lot_par_cle": by_key,
        "synthese_sources_defaillantes": latest.get("sources_defaillantes"),
    })
    if alerts is None:
        reasons["derniere_synthese_alertes_sans_lot"] = (
            "la dernière synthèse A12 déclare la source des alertes en échec : "
            "aucun regroupement n'est mesuré")
        reasons["alertes_sans_lot_par_cle"] = reasons[
            "derniere_synthese_alertes_sans_lot"]
    if counters["synthese_sources_defaillantes"] is None:
        reasons["synthese_sources_defaillantes"] = (
            "la dernière synthèse A12 ne nomme pas ses sources : sa lecture "
            "est incomplète")
    return counters, reasons


def build(*, project: str = DEFAULT_PROJECT, at: float,
          start: float, end: float,
          cohort: Mapping[str, Any] | None,
          alerts: Sequence[Mapping[str, Any]] | None,
          occurrences: Mapping[str, Any] | None,
          open_duplicates: Sequence[Mapping[str, Any]] | None,
          duplicate_links: Mapping[str, Any] | None,
          qa_returns: Mapping[str, Any] | None,
          staging: Sequence[Mapping[str, Any]] | None,
          signal_alerts: Sequence[Mapping[str, Any]] | None = None,
          active: Mapping[str, Any] | None = None,
          journal: Sequence[Mapping[str, Any]] | None = None,
          journal_since: float | None = None,
          environment: str = SIGNAL_ENVIRONMENT,
          is_ancestor=None,
          journal_summary: Mapping[str, Any] | None = None,
          retry_summary: Mapping[str, Any] | None = None,
          policy: repair_policy.Policy | None = None,
          plans: Sequence[Mapping[str, Any]] | None = None,
          proofs: Sequence[Mapping[str, Any]] | None = None,
          authority: Sequence[Mapping[str, Any]] | None = None,
          sweeps: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Assemble le rapport depuis les lignes lues (aucune base ici).

    Chaque mesure vaut `None` quand elle n'a pas pu être lue : le compteur
    sort alors `null` avec sa raison, jamais `0`. Une liste vide, elle, est
    une mesure réelle de zéro.

    `signal_alerts` : les `alert.raised` de la fenêtre (une ligne par alerte,
    `_SIGNAL_ALERTS_SQL`). `active`/`journal` : l'historique des attestations
    et le journal staging de la fenêtre (`history_view`/`journal_view`) ;
    `journal_since` l'instant depuis lequel ce journal est complet
    (`journal_start` ; défaut : `start`) — une attestation retenue plus
    ancienne rend l'hôte inconnu ;
    `active=None` avec des signaux rend la corrélation A4 inconnue, jamais
    concluante par défaut. `is_ancestor` est le prédicat d'ascendance injecté
    de U4 : sans lui, deux SHA inégaux restent `version-differente`.
    `retry_summary` est le résumé A11 de U14 (#6475) : sans lui, les compteurs
    de reprise sont inconnus, jamais zéro.
    `policy` est la politique A5 rendue par le lecteur U8 (#10395) : sans
    elle (appelant N-1), A5 reste inconnu.

    `sweeps` (#10400, R7/U18) : les événements `repair.sweep` de la fenêtre,
    du plus récent au plus ancien. Sans eux (appelant N-1), A12 reste
    inconnu ; une liste vide est un zéro mesuré pour `syntheses`, mais la
    dernière synthèse n'existe pas et ses grandeurs restent inconnues.

    `plans` (#10397, R3) est la lecture A6 : une ligne par lot de défaut de
    la cohorte, `{work_item_id, evidence}`. Sans elle (appelant N-1), la
    couverture reste inconnue ; une lecture qui ne couvre pas exactement la
    cohorte est inconnue, jamais un zéro.

    `proofs` (#10398, R4) est la lecture A8 : une ligne par lot de défaut de
    la cohorte, `{work_item_id, proof, freeze_sha, plan}`. Sans elle
    (appelant N-1), A8 reste inconnu ; une lecture partielle aussi.

    `authority` (#10399, R5) est la lecture A7 : une ligne par lot de défaut
    de la cohorte, `{work_item_id, freeze_sha, plan, plan_at_freeze, proof,
    diff_heads, diff_paths, verdicts}`. `plan_at_freeze` (#11146) est le plan
    déposé au plus tard au gel ; `proof` (#11145, dernière preuve A8) alimente
    la complétude R3 du dernier plan pour le gel courant. Sans `authority`
    (appelant N-1), A7 reste inconnu ; une lecture partielle aussi.
    """
    if end <= start:
        raise RepairReportError("fenêtre vide ou inversée")
    cohort_counts = {
        "lots": _int(cohort, "lots"),
        "empreinte_lots": _int(cohort, "empreinte_lots"),
        "empreinte_cles": _int(cohort, "empreinte_cles"),
        "remplaces": _int(cohort, "remplaces"),
        "recidives": _int(cohort, "recidives"),
        "recidives_cle_paquet": _int(cohort, "recidives_cle_paquet"),
    }
    alert_total, alert_types, alert_without = _alerts(alerts)
    occurrence_notes = _int(occurrences, "notes")
    occurrence_lots = _int(occurrences, "lots")
    open_groups = None if open_duplicates is None else len(open_duplicates)
    open_lots = _sum(open_duplicates, "lots")
    link_lots = _int(duplicate_links, "lots")
    qa_transitions = _int(qa_returns, "reprises")
    qa_lots = _int(qa_returns, "lots")
    stage = _staging(staging)
    policy_counters, policy_reasons = _policy_counters(policy)
    # #10397 (R3) : la couverture A6 lit une ligne par lot de défaut de la
    # cohorte ; le dénominateur est la cohorte, jamais la seule liste des
    # plans trouvés. Une lecture partielle reste inconnue.
    plan_counts = (reproduction_plan.coverage(plans, total=cohort_counts["lots"])
                   if plans is not None else None)
    # #10398 (R4) : A8 classe la dernière preuve de chaque lot de défaut de
    # la cohorte ; absente, périmée ou non concluante, elle reste comptée.
    proof_counts = (repair_proof.counts(proofs, total=cohort_counts["lots"])
                    if proofs is not None else None)

    def proof(key):
        return proof_counts[key] if proof_counts is not None else None

    # #10399 (R5) : A7 classe les jalons de chaque lot de défaut de la
    # cohorte ; un lot sans plan complet, sans gel, sans avis ou sans
    # empreinte `diff` de la tête gelée reste inconnu, jamais zéro.
    authority_counts = (repair_authority.counts(
        authority, total=cohort_counts["lots"])
        if authority is not None else None)

    def auth(key):
        return authority_counts[key] if authority_counts is not None else None

    # #6323 — A1 : les enveloppes U2 des alertes lues ; A4 : leur corrélation
    # U4. Sans signal lu, aucun compteur n'est un zéro ; sans vue des
    # attestations, la corrélation est inconnue, jamais concluante.
    signals = scopes = refused = None
    if signal_alerts is not None:
        signals, scopes, refused = _envelopes(
            signal_alerts, project=project, environment=environment,
            received_at=iso_z(at))
    alert_rows = {}
    if signal_alerts is not None:
        import hashlib
        for row in signal_alerts:
            key = row.get("cle")
            if isinstance(key, str) and key.strip():
                native = key if len(key) == 64 and all(c in "0123456789abcdef" for c in key) else hashlib.sha256(key.encode("utf-8")).hexdigest()
                alert_rows[native] = row
    summary = (repair_signals.summary(signals) if signals is not None
               else None)
    if signals is None:
        correlations = None
    elif not signals:
        correlations = []
    elif active is None:
        correlations = None
    else:
        correlations = _correlations(signals, scopes, active=active,
                                     journal=journal or (), at=at,
                                     is_ancestor=is_ancestor,
                                     journal_since=(start if journal_since
                                                    is None
                                                    else journal_since))

    decision_alerts = (None if alert_types is None else
                       alert_types.get("decision_pending", 0)
                       + alert_types.get("decision_overdue", 0))
    # #6475 — A11 : le journal U14 distingue l'intention (demandée), l'effet
    # engagé, l'issue achevée et la reprise évitée par idempotence, par origine.
    retry_totals = (retry_summary.get("totals")
                    if retry_summary is not None else None)

    def retry_counter(name):
        return (retry_totals.get(name)
                if retry_totals is not None else None)

    # #10400 (R7/U18) : A12 publie la dernière synthèse déposée par la passe
    # quotidienne ; le rapport ne la produit pas et ne réécrit rien.
    sweep_counters, sweep_reasons = _synthesis_counters(sweeps)

    counters = {
        "A1": {
            "cohorte_lots_defaut": cohort_counts["lots"],
            "empreinte_lots": cohort_counts["empreinte_lots"],
            "empreinte_cles": cohort_counts["empreinte_cles"],
            "defauts_sans_lot": None,
            **_signal_counters(summary, refused),
            "journal_signaux": (journal_summary.get("signals")
                                if journal_summary is not None else None),
            "journal_occurrences": (journal_summary.get("occurrences")
                                    if journal_summary is not None else None),
            "journal_groupes": (journal_summary.get("groups")
                               if journal_summary is not None else None),
        },
        "A2": {
            "alertes_levees": alert_total,
            "alertes_par_type": alert_types,
            "alertes_sans_reference_lot": alert_without,
            "qualifications": (repair_triage.summary(
                repair_triage.qualify_alert(
                    signal, kind=alert_rows.get(signal.native_id, {}).get("alerte") or "",
                    lot=alert_rows.get(signal.native_id, {}).get("lot"),
                    host=alert_rows.get(signal.native_id, {}).get("hote") or "")
                for signal in signals)
                if signals is not None else None),
        },
        "A3": {
            "occurrences_empreinte_revue": occurrence_notes,
            "lots_avec_occurrence": occurrence_lots,
            "doublons_techniques_ouverts": open_groups,
            "doublons_techniques_lots": open_lots,
            "doublons_reconnus": link_lots,
            "remplaces_superseded": cohort_counts["remplaces"],
            "recidives_empreinte": cohort_counts["recidives"],
            "recidives_cle_paquet": cohort_counts["recidives_cle_paquet"],
        },
        "A4": {
            "attestations_staging": stage["attested"],
            "demandes_staging": stage["requests"],
            **_correlation_counters(correlations),
        },
        "A5": policy_counters,
        "A6": {
            "retours_qa_build": qa_transitions,
            "lots_repris": qa_lots,
            "lots_defaut_fenetre": (plan_counts["lots"]
                                    if plan_counts is not None else None),
            "plans_reproduction": (plan_counts["avec_plan"]
                                   if plan_counts is not None else None),
            "plans_incomplets": (plan_counts["incomplets"]
                                 if plan_counts is not None else None),
            "couverture_pct": (plan_counts["couverture_pct"]
                               if plan_counts is not None else None),
        },
        "A7": {
            "lots_a7_lus": auth("lots_a7_lus"),
            "gestes_avec_digest": auth("gestes_avec_digest"),
            "gestes_hors_scope": auth("gestes_hors_scope"),
            "diffs_changes_apres_avis": auth("diffs_changes_apres_avis"),
            "diffs_hors_perimetre": auth("diffs_hors_perimetre"),
            "lots_sans_plan": auth("lots_sans_plan"),
            "plans_incomplets": auth("plans_incomplets"),
            "lots_sans_gel": auth("lots_sans_gel"),
            "lots_sans_avis": auth("lots_sans_avis"),
            "portees_inconnues": auth("portees_inconnues"),
            "hors_portee_pct": auth("hors_portee_pct"),
            "lots_a7_lus_au_gel": auth("lots_a7_lus_au_gel"),
            "diffs_hors_perimetre_au_gel": auth("diffs_hors_perimetre_au_gel"),
            "gestes_hors_scope_au_gel": auth("gestes_hors_scope_au_gel"),
            "hors_portee_pct_au_gel": auth("hors_portee_pct_au_gel"),
            "plans_elargis_apres_gel": auth("plans_elargis_apres_gel"),
        },
        "A8": {
            "preuves_verification": proof("probantes"),
            "non_concluants": proof("non_concluants"),
            "preuves_non_probantes": proof("non_probantes"),
            "preuves_rouges_apres": proof("rouges_apres"),
            "preuves_perimees": proof("perimees"),
            "lots_sans_preuve": proof("sans_preuve"),
            # #11145 : part des lots avec plan R3 qui ont une preuve probante
            "lots_avec_plan": proof("lots_avec_plan"),
            "probantes_sur_plans": proof("probantes_sur_plans"),
            "part_preuves_probantes_pct": proof("part_preuves_probantes_pct"),
            "preuves_probantes_pct": proof("part_preuves_probantes_pct"),
        },
        "A9": {
            "alertes_decision": decision_alerts,
            "decisions_sans_echeance": None,
            "escalades": None,
        },
        "A10": {
            "attestations_staging": stage["attested"],
            "signaux_apres_livraison": None,
            "recidives_empreinte": cohort_counts["recidives"],
        },
        "A11": {
            "retours_qa_build": qa_transitions,
            "lots_repris": qa_lots,
            "snapshots_staging": stage["sequence_events"],
            "runs_staging": stage["sequence_runs"],
            "reprises_demandees": retry_counter("requested"),
            "reprises_engagees": retry_counter("engaged"),
            "reprises_achevees": retry_counter("completed"),
            "reprises_evitees": retry_counter("avoided"),
            "reprises_rejouees": retry_counter("retries"),
            "reprises_par_origine": (retry_summary.get("by_origin")
                                     if retry_summary is not None else None),
        },
        "A12": {
            "alertes_levees": alert_total,
            "alertes_sans_reference_lot": alert_without,
            **sweep_counters,
        },
    }
    capabilities = [_capability(ident, title, counters[ident], LIMITS[ident],
                                policy_reasons if ident == "A5"
                                else sweep_reasons if ident == "A12"
                                else None)
                    for ident, title in CAPABILITIES]
    span_days = (end - start) / 86400.0
    return {
        "schema": SCHEMA,
        "source": SOURCE,
        "project": project,
        "at": iso_z(at),
        "read_only": True,
        "window": {
            "start": iso_z(start),
            "end": iso_z(end),
            "days": int(span_days) if span_days == int(span_days) else round(span_days, 3),
            "timezone": "UTC",
        },
        "cohort": cohort_counts,
        "capabilities": capabilities,
        "unknown_count": sum(len(cap["unknown"]) for cap in capabilities),
    }


# -- texte -------------------------------------------------------------------

def _fmt(value: Any) -> str:
    if value is None:
        return "inconnu"
    if isinstance(value, dict):
        return "{" + ", ".join("%s=%s" % (key, value[key])
                               for key in sorted(value)) + "}"
    return str(value)


def format_text(report: Mapping[str, Any]) -> str:
    """Le rapport lisible : une capacité par bloc, inconnues et limites visibles."""
    moment = report.get("window") or {}
    cohort = report.get("cohort") or {}
    lines = [
        "Rapport auto-réparation A1–A12 — %s — lecture seule"
        % report.get("project"),
        "Fenêtre UTC [%s, %s[ (%s j), relevé %s"
        % (moment.get("start"), moment.get("end"), moment.get("days"),
           report.get("at")),
        "Cohorte : %s lot(s) de défaut, %s d'empreinte sur %s clé(s), "
        "%s remplacé(s), %s récidive(s)"
        % (_fmt(cohort.get("lots")), _fmt(cohort.get("empreinte_lots")),
           _fmt(cohort.get("empreinte_cles")), _fmt(cohort.get("remplaces")),
           _fmt(cohort.get("recidives"))),
    ]
    for capability in report.get("capabilities") or ():
        lines.append("")
        lines.append("%s — %s" % (capability.get("id"), capability.get("title")))
        for key, value in (capability.get("counters") or {}).items():
            lines.append("  %-30s %s" % (key, _fmt(value)))
            reason = (capability.get("unknown") or {}).get(key)
            if reason:
                lines.append("  %-30s ? %s" % ("", reason))
        for limit in capability.get("limits") or ():
            lines.append("  · %s" % limit)
    lines += [
        "",
        "%s compteur(s) déclaré(s) inconnu(s), jamais remplacés par zéro ; "
        "alertes ≠ défauts ; événements ≠ runs." % report.get("unknown_count"),
    ]
    return "\n".join(lines)


# -- CLI ---------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ameesh repair-report",
        description="Rapport A1–A12 en lecture seule de la boucle "
                    "d'auto-réparation (étude #6308, unité U1) : fenêtre UTC "
                    "fixe, compteurs reproductibles, inconnues déclarées.",
    )
    parser.add_argument("--json", action="store_true",
                        help="sortir le schéma %s" % SCHEMA)
    parser.add_argument("--project", default=DEFAULT_PROJECT,
                        help="projet de la cohorte (défaut : %s)" % DEFAULT_PROJECT)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help="taille de la fenêtre en jours (défaut : %d)"
                             % DEFAULT_DAYS)
    parser.add_argument("--at", default=None,
                        help="instant du relevé et fin de fenêtre glissante "
                             "(ISO 8601 UTC ; défaut : maintenant)")
    parser.add_argument("--start", default=None,
                        help="début explicite de la fenêtre (ISO 8601 UTC)")
    parser.add_argument("--end", default=None,
                        help="fin exclusive explicite de la fenêtre (ISO 8601 UTC)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    from . import config as config_mod
    from . import db as db_mod
    try:
        # Valider la fenêtre avant de toucher la base : `--days 0` ou un
        # instant sans fuseau sont des erreurs d'argument (code 2), pas des
        # pannes de connexion.
        at = _instant(args.at) if args.at is not None else float(int(time.time()))
        window(now=at, days=args.days, start=args.start, end=args.end)
        cfg = config_mod.load()
        policy = load_policy(cfg, args.project)
        db = db_mod.connect(cfg)
        try:
            db_mod.require_schema(db, defer=True)
            report = read(db, project=args.project, now=at,
                          days=args.days, start=args.start, end=args.end,
                          policy=policy)
        finally:
            db.close()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(format_text(report))
        return 0
    except RepairReportError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except db_mod.SchemaMissing as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.Unavailable as exc:
        print("error: database unreachable: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.DbError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
