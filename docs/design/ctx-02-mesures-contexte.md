# CTX-02 — mesurer le contexte et la consommation sur des tours réels

#9852 (plan `e19`, décision owner #244783 a du 2026-12-05). Instrumentation
seule : elle rend observables les grandeurs du contrat `ameesh-context/1` r7
([`ctx-01-compteurs-contexte.md`](ctx-01-compteurs-contexte.md)) sur les tours
réels, sans changer une décision, un seuil, le grand livre ni la comptabilité.
Elle ferme les écarts §10.4 du contrat CTX-01.

## Ce qui est ajouté

1. **Politique du tour publiée avec sa provenance.** `turn.context.policy`
   porte `contract_revision` (r7), `turn_max_seconds`, `window_input_reserve`
   et `window_output_reserve` — y compris une réserve non déclarée (`< 0`,
   jamais supposée zéro) — et `sources` pour `context_max_tokens`,
   `session_max_tokens`, `turn_max_seconds`, `session_policy`,
   `turn_reread_budget`, `compact_tokens` et les deux réserves. La précédence
   publiée est celle de la décision : `canon` / `canon:harness` (fiche #7674),
   puis `agent`, puis `harness:<nom>` (#6677), puis `host` ; une réserve
   positive ou nulle vient de l'hôte (`host`), une valeur non déclarée est
   `default`.
2. **Cumul Codex du tour.** `codex exec --json` publie un cumul de fil dont le
   point de départ manque souvent : tous les tours Codex du corpus réel
   sortaient `cumulative_baseline_unknown`. Le journal porte déjà la somme des
   `last_token_usage` du tour (`usage_total`, #7494) ; elle alimente désormais
   `R_turn`, `O` et le cache lu **quand le flux n'a pas de total exploitable**.
   Un total de flux complet reste prioritaire ; les deux ne sont jamais
   additionnés. `C_last` et `C_peak` restent au dernier appel et au pic du
   journal : un plafond de milieu de tour Codex n'est jamais présenté comme
   appliqué. Un cumul incomplet reste `partial` avec `call_usage_unknown`.
3. **Corpus de rejeu.** `ameesh-context-corpus/1` recopie sur liste blanche
   `harness_version`, `partial`, `subagents` (fil séparé : appels, `C_last`,
   `O_last`, `R_turn`, `O`, cache) et la politique (révision, réserves,
   `turn_max_seconds`, sources). Un corpus antérieur laisse `null` ou
   `not_published`, jamais `0` ; une clé inconnue reste refusée.
4. **Rejeu.** Les réserves absentes des réglages candidats sont lues au tour
   observé ; une réserve absente reste `< 0` et laisse la projection inconnue,
   au lieu d'être supposée zéro (§10.4 point 4).

Aucun prompt, résultat d'outil ni secret n'entre dans ces mesures : les noms
d'outil du bloc `counts` restent bornés et filtrés par le contrat.

## Budget de performance déclaré

* collecte **en mémoire**, bornée par `MAX_CALLS` (10 000 blocs par tour) ;
  au-delà, `counts.dropped` et mesures dégradées `call_bound_reached` : la
  borne est un minorant nommé, jamais une mesure complète ;
* **aucune écriture SQL par bloc de texte** : `TurnNormalizer.observe()`
  n'écrit qu'en mémoire ; l'écriture reste l'événement de fin de tour déjà
  publié par le runner ;
* borne **structurelle** sur l'hôte de test : **100 Mio de pic pour 15 000
  blocs**, compteurs de la borne (`calls` = `MAX_CALLS`, `dropped`) et mémoire
  retenue constante entre deux tailles d'entrée. Aucune assertion de test ne
  compare une durée murale (canon manaty/home#357) : les durées ci-dessous
  sont des mesures de référence, hors porte.

## Mesure réelle du 2026-12-05 (lecture seule)

Export `ameesh context corpus export --days 3` : **2 109 tours, 664
sessions, 0 tour écarté**, du 2026-12-02T20:40Z au 2026-12-05T20:40Z. Le
corpus est écrit hors dépôt, en `0600` ; aucune écriture au registre ni au
grand livre.

| Harnais | Tours | `R_turn` mesuré | partiel | inconnu | Version publiée |
|---|---:|---:|---:|---:|---|
| Claude | 912 | 898 | 14 (`turn_interrupted`) | 0 | 2.1.296 (606), 2.1.328 (306) |
| Codex | 707 | 0 | 0 | 707 | 0.159.3 |
| DeepSeek/dsh | 490 | 413 | 76 (`turn_interrupted`) | 1 (`no_call`) | 0.2.1-rc.4 |

* **Codex** : 706 des 707 tours portent `cumulative_baseline_unknown` — le
  trou que le cumul de journal comble. Le correctif est prouvé sur fixtures
  (`test_5148_codex_context_journal`, `test_4829_context_metrics`) ; après
  déploiement, le même export doit rendre `R_turn` `measured`, source
  `journal`, granularité `turn`.
* **Sous-agents** : 535 appels, tous Claude, désormais lisibles à part du fil
  principal (le plafond et la rotation ne les comptent pas, L217/L217b).
* **Politique** : sur ce corpus produit avant le lot, `policy.sources` est
  vide et `contract_revision`, réserves et `turn_max_seconds` sont absents ;
  c'est exactement l'écart que ce lot ferme. Les tests de publication
  (`test_4870_context_publication`) et de corpus (`test_ctx05a_corpus`)
  vérifient les clés et leur provenance sur les tours suivants.
* **Legacy** : 2 109/2 109 tours portent leur bloc `legacy` ; décisions
  observées 1 865 `none`, 70 `close`, 174 `rotation`. Aucun champ legacy n'est
  recalculé ni réécrit.

Mesures de référence sur l'hôte de test, hors porte : 15 000 blocs en
**1,37 s** (pic **8,7 Mio**) ; lecture et validation du corpus réel (2 109
tours) en **0,40 s** (0,2 ms/tour). Elles ne sont pas des seuils : sous
charge CI, les mêmes 15 000 blocs ont pris 28,2 s (paquet h-20261206-01), et
un seuil mural de 5 s y a rougi. La porte vérifie la borne structurelle.

## Invariance des décisions

* Aucun seuil, aucune condition de clôture/rotation, aucun montant n'est
  modifié : les compteurs legacy sont lus aux mêmes endroits et `turn_costs`
  est écrit par le même chemin. Les champs ajoutés sont de l'observation
  (`context_setting_sources`, `journal_turn_total`, liste blanche du corpus).
* Tests ciblés verts : `test_l217_plafond_sous_agents` (L217/L217b),
  `test_ctx04_budget_tour`, `test_ctx04b_entretien_fenetre`,
  `test_4870_context_publication` (legacy = grand livre),
  `test_5148_codex_context_journal` (legacy inchangé),
  `test_4829_context_metrics`, `test_ctx05a_corpus`, `test_ctx05b_replay`,
  `test_9852_ctx02_mesures`.
* Le rejeu historique « 105 arrêts / 25 événements tardifs » de l'étude du
  2026-10-17 est couvert par la chaîne CTX-05a/05b déjà livrée (corpus et
  rejeu testés) ; son corpus d'origine n'est pas dans le dépôt, ce lot mesure
  le corpus réel ci-dessus.

## Reproduction

```sh
PYTHONPATH=src python3 -m unittest -q \
  tests.test_9852_ctx02_mesures tests.test_4829_context_metrics \
  tests.test_4870_context_publication tests.test_5148_codex_context_journal \
  tests.test_ctx05a_corpus tests.test_ctx05b_replay \
  tests.test_6046_budgets_par_role tests.test_l217_plafond_sous_agents \
  tests.test_ctx04_budget_tour tests.test_ctx04b_entretien_fenetre \
  tests.test_7670_agent_observation tests.test_2932_rotation_codex \
  tests.test_706_rotation_latency tests.test_l81_resident_rotation \
  tests.test_l2894_turn_context
# 368 tests, OK (191,6 s)

PYTHONPATH=src python3 -m ameesh.main context corpus export --days 3 \
  --out "$TMPDIR/ctx02-corpus.jsonl"
# 2109 tours, 664 sessions, 0 écarté
```

## Inconnues qui restent nommées

* seuils natifs de compactage Claude/Codex et politique DeepSeek/ACP : le
  corpus publie la compaction **observée**, pas un seuil supposé ;
* `window_input_reserve`/`window_output_reserve` ne sont mesurables qu'à
  partir des tours produits après ce lot ; un tour antérieur les laisse
  `null` et la projection inconnue ;
* `harness_version` dépend du profil publié par l'hôte ; un profil absent
  laisse `null`, jamais une version reprise d'un autre tour.

## Retour

Désactiver la collecte additionnelle ou revenir à la version précédente : la
politique legacy et les décisions n'ont pas changé, aucune migration n'est
posée. Aucun restart forcé d'une session en cours.
