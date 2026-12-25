---
type: Study
title: "Rotation des sessions Codex par plafond de contexte — mesure sur 7 jours (lot #11123)"
description: "Lot #11123 (analyse profonde de l'auditeur, courrier #266716) : mesure de 7 jours du corpus Codex (912 tours, 315 sessions, 5 agents, 872,7 M jetons d'entrée, 150,12 $), distribution de C_last, coût des tours extrêmes de #11090 et #11046, simulation de plafonds de 80 k à 150 k ; choix d'un plafond Codex par défaut de 100 000 (rotation dès 95 000 avec la marge de 5 %) dans `context_max_tokens_by_harness`, au lieu d'une rotation au changement de phase, avec test ciblé."
status: draft
tags: [codex, contexte, rotation, plafond, mesure, cout]
generated: { by: "mty-amh-impl-07/deepseek-flash", at: "2026-12-25T01:45:00Z" }
stale_after: 2027-03-25
sources:
  - { resource: "11123-data/tables.py", title: "Script qui recalcule toutes les tables de cette étude" }
  - { resource: "../../../src/ameesh/config.py", title: "défaut `context_max_tokens_by_harness` (deepseek 250 k, codex 100 k)" }
  - { resource: "../../../src/ameesh/runner.py", title: "`context_max_tokens`, `context_rotation_threshold`, `context_rotation_due`, `maybe_rotate`" }
  - { resource: "../../../src/ameesh/exploitation.py", title: "précédence `context_max_tokens_source` (canon, agent, harnais, hôte)" }
  - { resource: "../ctx-01-compteurs-contexte.md", title: "contrat `ameesh-context/1` r10 : défaut Codex 100 k, même mesure et même décision" }
  - { resource: "6427-deepseek-premier-tour.md", title: "mesure 24 h qui avait fixé le plafond DeepSeek à 250 k (#6677)" }
  - { resource: "#10958", title: "rotation Codex jugée sur le contexte du dernier appel, plus sur le cumul S_hist" }
  - { resource: "#6677", title: "plafond de contexte par harnais (`context_max_tokens_by_harness`)" }
  - { resource: "#11123", title: "lot de la mesure et du changement (issue manaty/ameesh#8187)" }
---

# Rotation des sessions Codex par plafond de contexte

## 1. Besoin

L'analyse profonde de l'auditeur du 2026-12-25 (courrier #266716, reprise
dans le lot #11123) relève **24,6 $** dépensés par `codex3` sur deux lots
(#11090 et #11046) pour des tours de 7 à 8 M de jetons d'entrée ; les
sessions Codex grossissent sans rotation. Depuis #10958 (contrat r9,
2026-12-21), la rotation Codex ne se juge plus sur le cumul `S_hist` mais sur
le contexte du dernier appel `C_last` (`context_rotation_due`) ; pourtant
Codex n'avait pas de défaut par harnais et gardait le défaut global de 15 M,
que son contexte ne peut pas atteindre. La mesure doit choisir entre un seuil
Codex plus bas (`context_max_tokens_by_harness`, lu par le mécanisme L60
existant) et une rotation au changement de phase d'un lot long (build → qa,
reprise après relecture).

## 2. Méthode

Fenêtre : 7 jours du **2026-12-18T01:27:23Z au 2026-12-25T01:21:24Z**.
Corpus `ameesh-context-corpus/1` exporté par
`ameesh context corpus export --harness codex` (912 tours, 315 sessions,
5 agents : `codex3`, `codex1`, `ameesh-cx1`, `ameesh-cx2`,
`mty-amh-impl-11` ; modèle `gpt-6.1-terra`, harnais 0.159.3), joint au grand
livre (`ameesh cost turns --since 2026-12-18T01:27:23Z --limit 5000 --json`)
par `source.ledger_id` : 872 710 434 jetons d'entrée, **150,12 $**, 1 tour
interrompu sans `C_last` exclu des quantiles. Toutes les tables sont
recalculées par [`11123-data/tables.py`](11123-data/tables.py) ; les
quantiles sont les statistiques d'ordre `floor(p·n/100)` (1-based).

La simulation de seuil reprend la marge existante de 5 % (#7825) : un plafond
`P` déclenche une rotation entre deux tours dès `C_last >= 0,95·P`. Une
session rev 9 est **touchée** si au moins un de ses tours franchit ce seuil ;
les tours « après premier franchissement » sont les tours suivants de la même
session observée, dont l'entrée aurait changé si une rotation avait eu lieu
juste après le franchissement. L'estimation haute prend leur coût empirique ;
l'estimation prudente attribue à chacun un contexte de départ de session
fraîche de 28 k jetons (valeur observée sur les premières sessions Codex),
économise la part du contexte reporté au-dessus de ce plancher
(`1 − 28 000 / C_last précédent`), et retire un tour de résumé par session
touchée (0,017 $ / ~20 s / ~76 k jetons mesurés sur 38 anciennes rotations).

## 3. Constat

### 3.1 Avant et après #10958

| Contrat | Tours | Sessions | Entrée | Coût grand livre | Rotations | Compactions | Clôtures durée |
|---|---|---|---|---|---|---|---|
| rev 8 (avant #10958, jusqu'au 2026-12-21T02:56Z) | 516 | 185 | 413,2 M | 72,48 $ | 38 (`session_size`) | 0 | 2 |
| rev 9 (depuis 2026-12-21T08:15Z, 3,71 j) | 396 | 133 | 459,5 M | 77,63 $ | **0** | 4 | 1 |

Depuis #10958, plus aucune session Codex ne tourne : seules les compactions
natives Codex font retomber le contexte (C_last revient de 253 k à 92 k, de
230 k à 75 k, de 224 k à 56 k dans la session de #11090), puis le contexte
regrossit.

### 3.2 Distribution de `C_last`

| Population | p50 | p75 | p90 | p95 | p99 | max |
|---|---|---|---|---|---|---|
| 7 jours (n = 911) | 53 609 | 67 869 | 86 599 | 109 170 | 151 170 | 273 827 |
| rev 9 (n = 396) | 54 944 | 75 216 | 107 445 | 130 306 | 189 891 | 273 827 |

Sur rev 9 : 49 tours dans 14 sessions atteignent 95 k ; 12 tours dans 5
sessions atteignent 142,5 k ; 4 tours dans 2 sessions atteignent 190 k.

### 3.3 Les deux lots cités

| Lot | Session | Tours | Entrée | Coût | Plus gros tour | Contexte précédent |
|---|---|---|---|---|---|---|
| #11090 | `sha256:65fff2b2…` | 14 | 111,0 M | 16,96 $ | 24,02 M, 3,54 $ | `C_last` 122 674 |
| #11046 | `sha256:21821a98…` | 9 | 50,4 M | 7,99 $ | 35,74 M, 5,25 $ | `C_last` 116 447 |

Autres tours extrêmes rev 9 : 24,87 M (3,66 $, lot #10988, `C_last`
précédent 67 609), 19,59 M (2,83 $, #11090, précédent 165 758), 18,91 M
(2,67 $, #11046, précédent 31 199), 18,51 M (2,63 $, #11090, précédent
178 574).

### 3.4 Pourquoi pas une rotation au changement de phase

Les journaux de lots montrent que le tour de 35,74 M de #11046 est un tour
`messages` de **build** à 13:32Z, avant le gel qa (vers 16:15Z), et que la
session principale de #11090 reste en **build** sur ses 14 tours `reprise`
(20:11Z–22:44Z). Un déclencheur build → qa ou reprise après relecture ne
coupe donc ni le tour cité de #11046 ni les tours de 24,02 M et 18,51 M de
#11090 ; le corpus ne porte d'ailleurs pas d'étiquette de phase exploitable
pour simuler ce déclencheur. Le plafond de contexte, mesuré sur chaque tour,
couvre ces cas avec le mécanisme et le contrat existants.

### 3.5 Plafonds simulés sur rev 9

| Plafond | Déclenchement (95 %) | Sessions touchées | Tours ≥ seuil | Tours après franchissement | Entrée affectée | Brut (coût de ces tours) | Net prudent estimé |
|---|---|---|---|---|---|---|---|
| 80 k | 76 k | 32 (5 agents) | 94 | 67 | 204,5 M (44,5 %) | 31,41 $ | ~23,4 $ |
| **100 k** | **95 k** | **14 (5 agents)** | **49** | **43** | **186,1 M (40,5 %)** | **28,41 $** | **~21,7 $** |
| 120 k | 114 k | 9 (5 agents) | 33 | 32 | 164,0 M (35,7 %) | 25,23 $ | ~19,5 $ |
| 150 k | 142,5 k | 5 (2 agents) | 12 | 17 | 106,4 M (23,2 %) | 16,64 $ | ~12,9 $ |

Le brut est un majorant (le travail des tours suivants paie encore le brief
et le résumé) ; le net prudent applique le plancher de 28 k et les résumés.
Les frais de résumé sont négligeables devant l'enjeu : 14 × 0,017 $ ≈
0,24 $ si une rotation suffit par session touchée, au plus 49 × 0,017 $ ≈
0,83 $ si chaque tour à ≥ 95 k en déclenchait une.

## 4. Décision

**Plafond Codex par défaut : 100 000 jetons** (`context_max_tokens_by_harness`
= `{"deepseek": 250_000.0, "codex": 100_000.0}`), soit une rotation dès
**95 000** en appliquant la marge existante de 5 %. Il est lu par la
précédence existante (#9852) : fiche canon, puis réglage d'agent, puis
défaut du harnais `codex`, puis 15 M ; un agent ou un canon qui déclarent
`context_max_tokens` gardent leur valeur.

Pourquoi 100 k :

* il est sous les `C_last` précédant les deux tours qui motivent le lot
  (116 447 et 122 674), donc il les coupe par une rotation entre deux tours ;
* il ne touche que 14 des 133 sessions rev 9 (10,5 %), réparties sur les 5
  agents, soit ~3,8 sessions par jour pour la mesh (~0,75/jour/agent), au lieu
  de 32 sessions avec 80 k pour un gain marginal ;
* 120 k laisse passer 16 tours entre 95 k et 114 k ; 150 k laisse passer les
  deux tours cités (précédents 116 447 et 122 674), ce qui raterait le cas
  déclencheur ;
* le coût d'un résumé est ~0,017 $ et ~20 s, contre 16,96 $ et 7,99 $ pour
  les deux sessions touchées.

Le contrat `ameesh-context/1` passe en révision 10 : même schéma, même
mesure, même décision, seul le défaut par harnais change. `docs/EXPLOITATION.md`
documente le défaut et le seuil effectif. Témoins : `test_2932_rotation_codex`
(valeur par défaut 100 k, seuil 95 k : 94 999 ne tourne pas, 95 000 tourne et
déclenche `context cap: 95000 tokens in context (cap 100000, rotation from
95000)`, réglage d'agent prioritaire), `test_l60_rotation_deepseek`
(`context_max_tokens_by_harness` par défaut et source `harness:codex`).

## 5. Limites

* La simulation comptabilise une session touchée une fois ; après une
  rotation, une nouvelle session peut refranchir 95 k et tourner à nouveau
  (le nombre réel de rotations est borné entre 14 et 49 sur rev 9). Le coût
  des résumés reste sous 1 $ ; le gain réel dépend de la croissance de chaque
  tour et n'est donc donné qu'en fourchette (brut ~28 $, prudent ~22 $ sur
  3,71 jours).
* Les économies ne sont pas prouvées en production : le changement est mesuré
  par les tours suivants (corpus et grand livre), à relire après quelques
  jours.
* La fenêtre de 7 jours contient 912 tours, dont 396 seulement après #10958 ;
  un seul modèle Codex (`gpt-6.1-terra`) et harnais 0.159.3 y figurent.
