---
type: Study
status: draft
title: "Versionnement pour agents : contrats composés, attestations de tests et versions déployées"
---

# Versionnement pour agents : contrats composés, attestations de tests et versions déployées

## Décision et résultat attendu

Étude du lot #6173, autorisée par la décision owner #198158, option a,
réponse signée de human:smichea du 07/11/2026 à 13:50 UTC, approbation #242.
La preuve est relisible par `ameesh decide show 198158 --json` :
`proof_check.ok = true`. Le pilote crée les lots après relecture de cette
étude ; ce document ne les crée pas et n'active aucune nouvelle porte.

Le résultat recherché est de détecter un contrat cassé sur l'arbre composé
avant de consommer un cycle de CI complète, et de savoir exactement quelle
preuve peut être conservée quand cet arbre change. Git reste le support des
branches, SHA, revues, PR et fusions. Ni changement de VCS, ni prod, argent
ou secrets dans ce chantier.

## Révision du 13/12/2026 : tranche 2, versions réellement déployées (lot #10426)

Décision owner #254833, option a, réponse signée de human:smichea du
13/12/2026 à 16:50 UTC, approbation #1601 ; preuve relisible par
`ameesh decide show 254833 --json` (`proof_check.ok = true`). Elle promeut
la suite de ce chantier en étude puis en lots, en parallèle du bilan de
7 jours de l'auto-réparation. Comme la première version, cette révision ne
crée aucun lot et n'active aucune porte : le pilote crée les lots V1 à V5
après l'avis d'une autre famille et la lecture de l'auditeur.

### État de la tranche 1

Les huit unités A à H sont livrées : #6179 (registre), #6180 (règles
initiales), #6181 (plan unique), #6182 (contrats de l'arbre composé avant
poussée), #6183 (reprise de `paquet-horaire.py`), #6184 (format
d'attestation), #6185 (réutilisation à l'arbre exact), #6186 (plan et
registre déclarés par projet). D'autres lots les ont ensuite affinés, par
exemple #6238, #8437, #8533, #9820, #10091 et #10330. #10414 applique
l'égalité d'arbre à `main` : la suite complète y est sautée quand la fusion
donne l'arbre déjà testé par la ci-full du paquet. Le reste de l'axe 1
(attribution de faute, commutation, retrait sans revert) reste hors
périmètre, comme prévu.

### Constat : l'arbre attesté n'est pas ce qui tourne

La tranche 1 prouve le contenu d'un arbre. Elle ne dit rien des versions
que les hôtes exécutent. Trois cas relevés les 12 et 13/12 :

| Composant | Constat | Source |
| --- | --- | --- |
| Adaptateur VM (`/opt/ameesh-vm-adapter`, AG1 à AG3) | Resté en 2.22.0 alors que la release 2.27.0 est active au staging sur les trois hôtes depuis le 13/12 à 16:23 UTC | Fil ameesh, #10401 |
| Helper root R3 posé sur BG | La copie posée porte encore l'échéance codée de R3 (fin du 12/12, [R3.md](../../../deploy/vm-adapter/remote/R3.md)). Elle refuse depuis le 13/12 (bureau #254609). Sur `main`, `adapter-reinstall.py` porte déjà l'échéance renouvelée (#10401, décision #254462 a), mais seule une pose root d'une version ≥ 2.24.1 la met en service | #10401, #254609 |
| Poste pc-smichea | Revenu en ligne vers 09:10 UTC le 13/12 avec ameesh 2.13.4 ; son rattrapage revient au bureau (§14), et #7165 reste ouvert | Fil ameesh, #7165 |

Ces trois cas ont la même forme. Une release installe plusieurs
composants, chacun par son propre chemin : le runtime des exécuteurs par
le staging, le venv de l'adaptateur par un helper root, les helpers root
par un geste root, le poste à son retour. Le staging n'atteste que le
runtime. Les dépendances entre composants restent implicites : le helper
attendu pour une release donnée n'est écrit nulle part, pas plus que la
version de runtime que l'adaptateur accepte. Le décalage n'est donc
remarqué qu'en lisant les rapports. #9870 en donne un précédent : chaque
release a demandé un geste root répété, du 05/12 au 13/12. Aucune mesure
de durée de ces décalages n'existe aujourd'hui ; V3 la produit. On ne
l'estime pas ici.

**Existant à reprendre.** Pour le seul adaptateur VM, une partie des axes
5 et 6 est déjà en service. Dans
[staging_watch.py](../../../src/ameesh/staging_watch.py), l'alerte
`vm_adapter_drift` compare le commit du venv de l'adaptateur (tick du
worker) à la release attestée au staging, par ascendance
(`vm_adapter_descends`). L'attestation de staging consigne aussi un verdict
`controles_vm` par hôte (#9623) pour les fichiers root restés en retard.
Ce verdict nomme les lots dont le changement n'est donc pas actif (§5). Une
relecture après un geste root déclaré met ce verdict à jour (#9845). La
tranche 2 généralise ces deux mécanismes par le registre : V3 et V5 les
reprennent sans les dupliquer, et une seconde alerte pour le même décalage
est un défaut.

Cette tranche reprend la question ouverte de l'exploration sur les
dépendances explicites, à l'échelle des composants déployés et non des
patches.

### Axe 4 — composants déclarés d'une release

**Proposition.** Un registre versionné, déclaratif et propre à chaque
projet, comme le registre des contrats (#6186). Pour chaque composant, il
donne :

- son nom ;
- les classes d'hôtes qui le portent ;
- son chemin de pose : staging, geste root, poste ;
- l'exécutant responsable de ce chemin ;
- la sonde de version, avec des argv fixes et sans shell ;
- ses dépendances : version minimale d'un autre composant, et plage de
  versions du runtime acceptées.

Le moteur ne contient ni nom d'hôte ni nom de client (§7) ; les données
ameesh (runtime, adaptateur VM, `adapter-catchup`, `adapter-reinstall`,
venv de l'exécutant de staging, runtime du poste) sont dans le dépôt. Le venv
de l'exécutant de staging y figure parce qu'il reste sur la version
précédente jusqu'à sa prochaine passe complète (#254938) : un correctif de
l'exécutant (#10374) n'agit pas tant qu'il n'a pas bougé. Un composant sans sonde ou une sonde
en échec donne l'état non concluant, jamais « à jour ».

### Axe 5 — attestation de déploiement par hôte

**Proposition.** La santé de chaque hôte (doctor, R2 #10396 qui porte
déjà la version installée de l'émetteur) relève la version de chaque
composant déclaré. Un rapport compare cette version à celle qu'attend la
release active au staging. Chaque paire hôte × composant reçoit l'un des
états suivants :

- `à-jour` ;
- `en-retard` (avec l'âge du décalage) ;
- `incompatible` (une dépendance déclarée n'est pas satisfaite) ;
- `échéance-proche` ;
- `non-concluant`.

La version et l'échéance des helpers root se lisent de façon statique, sans
les exécuter : empreinte du fichier posé sous `/usr/local/sbin` (lisible) et
constantes `EXPIRES` et version lues dans le texte. Ni le code root ni la
règle sudoers de R3 ne changent : root ne lit toujours rien du mesh, et la
frontière de R3 reste entière. Une échéance codée devient visible avant le
refus, et non plus après.

**Identité de version.** La version observée d'un composant est le commit
de release d'où il a été posé :

- runtime, venv de l'adaptateur, venv de l'exécutant : le SHA que le venv
  installé déclare (comme `installe 1ba59648c2f9` dans les rapports de
  staging) ;
- helper root : l'empreinte du fichier posé, rapportée au premier tag de
  release dont l'arbre porte ce même contenu ; une empreinte qu'aucun tag
  ne porte est `non-concluant` ;
- poste : le SHA de son runtime installé.

La version attendue est celle de la release active au staging. Pour un
changement donné (axe 6), un composant le porte si le commit de fusion du
lot est ancêtre de la version observée (`git merge-base --is-ancestor`). Une
sonde sans réponse, une empreinte inconnue ou un SHA absent de l'histoire
donnent `non-concluant`, jamais `à-jour`.

**Ce que le rapport retient.** Le rapport lui-même ne retient rien : ni
staging, ni release, ni paquet. §14 et §12 s'appliquent comme aujourd'hui.

**Hôtes requis.** Pour chaque composant, les hôtes requis sont les hôtes
déclarés qui portent ce composant, moins les hôtes que §14 rend
reportables : un poste éteint (pc-smichea), et manaty-mesh-1 (serveur sans
root). Leur décalage est rapporté, mais il ne compte jamais pour un lot
(axe 6). Un poste revenu en ligne et encore en retard au-delà de la borne
ouvre un lot par empreinte, comme un autre hôte.

**Lots par empreinte.** Un décalage au-delà de la borne de son chemin de
pose ouvre un lot repéré par empreinte (§6, §16). La borne vient de la
politique canon compilée :

- staging : un retard plus loin que la release active suivante ;
- geste root : un âge mesuré depuis l'activation au staging (24 h
  proposées) ;
- poste : aucun lot tant qu'il est éteint.

L'empreinte est hôte × composant, sans la version attendue : une nouvelle
release met à jour le lot ouvert au lieu d'en ouvrir un autre. Ce lot est
assigné à l'exécutant déclaré du chemin de pose, par exemple le bureau pour
un geste root. Il est clos quand la sonde montre une version qui satisfait
la release active.

**Passage automatique.** Une minuterie d'utilisateur, posée par
`vm.sh agents installer` sur chaque VM d'agents requise (§14), exécute la
réconciliation toutes les dix minutes ; elle reste en observation tant que le
bloc `deployed` n'est pas au canon appliqué (activation après déploiement du
lecteur). Une seule vue par paire : chaque VM ne réconcilie que les paires de
son propre hôte, où sa sonde locale fait foi, et sa part déterministe
(hachage stable du nom) des hôtes sans réconciliateur propre — serveur et
poste. Elle ne touche jamais la paire d'une autre VM, dont la vue partagée
peut diverger de la sonde locale et faire alterner ouverture et clôture à
chaque passage. Un passage instable ne fait aucun geste.

Une échéance proche va au pilote et non à l'exécutant : sa prolongation est
une décision owner, comme pour #254462.

### Axe 6 — dépendance d'un changement envers un composant

**Proposition.** Les chemins d'un diff sont reliés aux composants, avec
les mêmes règles conservatrices que le registre des contrats : renommage,
suppression, chemin inconnu. #9876 montre le besoin : livré dans le code, il
ne prenait effet qu'après une pose root.

**Aucun nouvel état.** Pour le cycle de vie, on reprend la transition
`delivered` et l'attente `hold_undeployed` qui existent déjà dans le débit
(#7847). On n'ajoute ni un état « en attente de pose », ni un second « fait ».

**Règle de cycle de vie.** On part d'un lot fusionné qui touche un
composant posé hors staging, comme `deploy/vm-adapter/remote/**`. Le lot
atteint `delivered` comme aujourd'hui, à l'attestation « staging actif » de
la release qui le contient. Pour chaque composant hors staging qu'il touche,
il porte en plus un hold de déploiement (`hold_undeployed`). Ce hold nomme
le composant et la version attendue (identité de l'axe 5).

Le hold est levé automatiquement par la première de ces quatre issues :

1. La sonde montre, sur tous les hôtes requis du composant (axe 5), une
   version dont le commit de fusion du lot est ancêtre.
2. Le composant n'a aucun hôte requis, parce que tous ses hôtes sont
   reportables (§14). Le hold n'est alors pas posé ; le décalage relève du
   seul lot par empreinte de l'axe 5.
3. La sonde reste `non-concluant` au-delà de la borne du chemin de pose. Le
   hold est levé avec la trace « pose non vérifiée ». Un résultat non
   concluant ne retient rien (§3) ; le lot par empreinte reprend le suivi.
4. Le décalage atteint la borne du chemin de pose. Le hold est levé, et la
   note du lot cite le lot par empreinte hôte × composant qui porte la pose.
   C'est le même motif que la « qualification physique reportée » de §12 :
   le lot est clos livré et la vérification passe au lot de pose.

Un lot ne reste donc jamais en attente au-delà de la borne de son chemin de
pose. Un lot qui ne touche que des composants posés par le staging ne
change pas. Le débit range ces attentes sous `hold_undeployed`, qui n'est
jamais humain, sans en ajouter une seconde pour le même lot.

**Hors périmètre de la tranche 2.** Commutation de patches, attribution de
faute par la carte, retrait sans revert, prod, nouveaux droits root ou
changement de la frontière de R3, adaptation aux autres projets (une unité
du type H viendra après l'activation sur ameesh).

**Mesure.** On compare avant et après sur le staging réel :

- nombre de décalages et âge médian entre l'activation d'une release au
  staging et la pose de chaque composant ;
- part détectée par le rapport plutôt que par une lecture humaine ;
- échéances vues avant le refus.

Point de départ : les trois cas ci-dessus, tous vus en lisant les
rapports.

Une part de la mesure de départ se calcule dès maintenant. Les
attestations de staging (`staging-AAAA-MM-JJ.jsonl`) et les alertes
`vm_adapter_drift` datent, à chaque release, le retard du venv de
l'adaptateur VM et le verdict `controles_vm` de chaque hôte. L'âge des
décalages depuis le 05/12 (#9870) en découle sans attendre V3. V1 produit
ce chiffre « avant ».

**Activation et repli.** On procède dans l'ordre suivant :

1. lecteurs compatibles ;
2. données du registre ;
3. sondes et rapport en observation ;
4. lots par empreinte ;
5. hold de déploiement des lots (`hold_undeployed`, axe 6).

Chaque étape s'active par la politique canon du projet. Le repli est
l'état actuel. Aucune tranche n'est laissée éteinte avant que la
précédente soit active.

### Découpage proposé au pilote (tranche 2)

| Unité | Livrable et fichiers principaux | Tests ciblés attendus | Dépendances | Coût / capacité | Classe |
| --- | --- | --- | --- | --- | --- |
| V1 | Schéma et lecteur du registre des composants (nouveau module sous `src/ameesh/`) ; données ameesh sous `deploy/` (dont le venv de l'exécutant de staging) ; mesure de départ des décalages de l'adaptateur depuis le 05/12, tirée des rapports de staging | Registre invalide, composant sans sonde, dépendance circulaire, plage invalide, aucun nom d'hôte dans le moteur, mesure de départ sur un journal d'exemple | Aucune | 3 h, Codex ou DeepSeek | Sensible (déploiement) |
| V2 | Sondes de version dans la santé des hôtes ; lecture statique (empreinte, `EXPIRES`, version) des helpers `adapter-catchup` et `adapter-reinstall` posés, sans les exécuter | argv fixes, sonde en échec = non concluant, empreinte sans tag = non concluant, helper jamais exécuté, aucun accès root au mesh, code root et sudoers inchangés | V1 | 3 h, Codex | Sensible (déploiement) |
| V3 | Rapport hôte × composant en observation (`ameesh staging` ou doctor), sans effet de porte ; identité de version par ancêtre du commit de release ; `vm_adapter_drift` devient le cas « adaptateur » de ce rapport | Cinq états, hôtes requis moins les reportables (poste éteint, manaty-mesh-1), release active changée en cours de lecture, SHA hors histoire = non concluant | V1, V2 | 2 h, DeepSeek | Sensible |
| V4 | Lot par empreinte hôte × composant (sans version) au-delà de la borne du chemin de pose, assigné à l'exécutant déclaré, clos par la sonde ; échéance proche au pilote | Empreinte stable d'une release à l'autre, pas de doublon, bornes par chemin issues du canon compilé, poste éteint sans lot, clôture automatique, échéance au pilote | V3 | 2 h, DeepSeek | Sensible |
| V5 | Chemins → composants ; `hold_undeployed` par composant hors staging sur un lot `delivered`, levé par l'une des quatre issues de l'axe 6 ; les lots nommés par `controles_vm` (#9623) passent par ce hold | Renommage, chemin inconnu conservateur, lot staging seul inchangé, composant sans hôte requis sans hold, levée par la sonde, levée à la borne avec renvoi au lot de pose, non concluant levé avec trace, aucune seconde attente au débit | V1, V3, V4 | 3 h, Codex | Sensible (cycle de vie) |

V1 démarre seul. V2 peut avancer après V1. V4 attend le rapport V3. V5
attend V4, puisque sa quatrième issue renvoie au lot de pose. Comme V2 ne
fait que lire les helpers posés, il ne demande aucune pose root. Les empreintes communes (`exploitation.py`,
`mechanics.py`, scripts de staging) sont bornées par le pilote à
l'attribution.

## Constat et références

Le relevé du pilote du 07/11, repris dans #6173 et dans la décision #198158,
compte quatre paquets rouges ou amputés d'un lot, soit environ quatre cycles
de CI perdus. Ce sont des cycles, pas une mesure de minutes ni quatre défauts
indépendants :

| Lot | Paquet / contrat | Effet relevé |
| --- | --- | --- |
| #6091 | h-09, `test_4259_client_literals` | Lot écarté deux fois |
| #6090 | h-12, `test_migrations_additives` | Lot écarté ; faux positif sur un `COMMENT ON`, corrigé par #6153 |
| #6090 | h-13, `test_l107_executor_contract` | Lot écarté ; `work.by_unique_ref` non classé dans le contrat médié |

Les deux retraits de #6091 et les deux de #6090 constituent le total fourni ;
le relevé ne donne pas un identifiant de run distinct pour chaque retrait.
Il faut conserver cette limite plutôt que fabriquer quatre durées.
`test_l107_executor_contract` est absent de `tests/parts/toujours.txt` à la
base étudiée ; #6147 y a ajouté `test_migrations_additives` au cas par cas.
Le premier incident de #6090 rappelle qu'un rouge peut venir du test : une
sélection plus large ne corrige pas un classificateur erroné.

Lecture du code sur `origin/main` à `e4c2576d1` :

- [paquet-auto.py](../../../scripts/paquet-auto.py) : `contract_modules`
  charge la liste de contrats ; `check_local_tests` exécute contrats,
  modules propres et voisins. La boucle de publication pousse, gèle et
  demande la CI complète avant cette vérification (#4304). Les freeze-checks
  et le contrôle des types clients précèdent déjà la poussée.
- [paquet-horaire.py](../../../scripts/paquet-horaire.py) : pilote la
  composition, la publication et la reprise sur résultat CI ; `publish`
  demande la CI complète. Plusieurs chemins peuvent donc publier : changer
  seulement l'ordre dans un appelant serait insuffisant.
- [test-plan.py](../../../scripts/test-plan.py) et
  [test-parts.py](../../../scripts/test-parts.py) : sélection commune P0/P1
  pour lots, contrats issus de `toujours.txt`, repli complet en cas de doute ;
  suite complète sur paquet, main et release. `pilote-psql.txt` complète
  l'exécution psql ; ce n'est pas le registre des contrats sémantiques.
- [Étude L161](l161-tests-par-impact.md) : la carte mesurée test → code
  couvre blocs exécutés, fichiers lus, répertoires listés et tables touchées.
  Elle aide à choisir et attribuer, sans démontrer la causalité d'un rouge.
- [prevalidation.py](../../../src/ameesh/prevalidation.py),
  [stockage](../../../src/ameesh/storage/postgres/prevalidation.py) et
  [étude de prévalidation](1770-prevalidation-au-gel.md) : rapport lié à une
  tête, un plan, un snapshot, des paramètres de canon et un environnement.
  Réutiliser ce support avant d'introduire une nouvelle table de preuves.

## Axe 1 — vérifier les contrats de la composition avant publication

**Proposition.** Après composition et freeze-checks, calculer la sélection
sur le diff base → arbre intégré, puis exécuter ses contrats sur cet arbre
exact, dans un environnement isolé et avec `ameesh heavy` pour la série.
Les tests locaux par unité gardent leur rôle de diagnostic ; la CI complète
reste obligatoire sur le paquet final. Une attestation locale ne la remplace
pas. Lancer les contrats une seule fois, puis fournir leur rapport à
`check_local_tests`, évite le doublon dans la même tentative.

Le plan et son résultat sont figés avant de pousser la branche, de geler et
de demander `ci-full`. `paquet-horaire.py` relit la même preuve dans ses
chemins de publication/reprise ; une attestation absente ne doit pas être
transformée en vert par un chemin alternatif. Le manifeste de composition
reste traçable dès sa construction ; la publication attend seulement cette
passe bornée. Les suites par unité peuvent encore tourner en parallèle de
la CI après publication. C'est le déplacement ciblé de #4304 décidé ici,
pas l'attente de toutes les suites locales avant poussée.

| Résultat de la passe | Action proposée |
| --- | --- |
| Vert complet sur le contenu attendu | Publier puis lancer la CI complète |
| Échec de test concluant | Diagnostiquer sur base et préfixes ; recomposer sans le lot démontré fautif, puis revérifier les contrats |
| Interaction entre lots ou cause inconnue | Nommer les candidats et transmettre au pilote ; ne pas accuser un lot par la seule couverture |
| Non concluant : quota, créneau, interruption, délai, environnement indisponible | Consigner les modules non joués et publier avec CI complète ; jamais une attestation verte |
| Arbre changé pendant l'exécution | Résultat hors portée ; recalculer pour la nouvelle composition dans le budget restant |

Un échec concluant non attribué suspend cette tentative de publication,
avec rapport exploitable et reprise par notification ; il ne justifie ni une
boucle d'attente ni la mise en hold des autres lots du projet. La règle canon
§3 sur les non-concluants continue de s'appliquer.

Le budget englobe attente du créneau, exécution et recompositions. Il vient
du canon compilé, comme les paramètres `packet_tests` existants ; aucun
délai spécifique à un client dans les scripts. La proposition initiale est
une cible de deux minutes pour cette passe, à confirmer par mesure, et une
borne canon qui préserve la publication sous trente minutes (§6). Une
expiration est non concluante et ne devient pas une nouvelle retenue.

**Coût et risque.** Deux lots d'intégration de 2 à 3 h après le lecteur de
sélection. Surcoût : durée des seuls contrats avant la CI ; gain attendu :
moins de recompositions après démarrage de CI. Risques : lancer des tests
sur une mauvaise tête, doubler les séries, laisser un ancien chemin publier,
retenir indéfiniment un paquet. Les témoins doivent exercer ces quatre cas.

## Axe 2 — choisir les contrats par le diff

**Proposition.** Un registre versionné, déclaratif, relie des chemins et
opérations de changement aux modules de contrat. La politique est déclarée
par projet, accessible via le canon compilé ; le registre du dépôt porte les
chemins du produit. Aucun nom de client ni chemin d'un autre projet dans le
moteur. Première application à ameesh, puis application via l'adaptateur de
plan de chaque autre projet, conformément au canon §7.

Exemples de règles à valider, pas encore une configuration active :

| Diff concerné | Contrats à inclure au minimum |
| --- | --- |
| `storage/interface.py`, stockage médié, `mediated_executor/contract.json` | `test_l107_executor_contract` |
| Ajout/modification sous `migrations/`, moteur de migrations | `test_migrations_additives`, `test_migrations`, contrat colonnes/lecteur N-1 existant |
| Parseur CLI et déclarations de commandes | Contrat CLI existant et `test_4259_client_literals` |
| Rôles SQL / contrat superviseur | Modules de droits/rôles/colonnes actuellement dans `toujours.txt` |
| Registre ou moteur de sélection lui-même | Validation du registre et sélection conservatrice de tous les contrats connus |

Le module exact de chaque règle est validé contre l'inventaire des tests au
SHA candidat. Une règle inconnue, un module absent ou une couverture de
chemin ambiguë produit une sélection conservatrice explicitement motivée,
jamais zéro contrat. Renommage = ancien et nouveau chemin ; suppression =
ancien chemin ; fichier nouveau non couvert = repli sur l'ensemble des
contrats, et sur la suite complète lorsque le plan L161f l'exige déjà.
Le registre doit savoir déclarer une règle universelle pour les invariants
réellement globaux. Le diff inclut tests, données, manifests et configuration,
pas seulement les fichiers Python.

Combinaison : contrats déclarés pour le diff ∪ contrats universels ∪ P0/P1
issus de la carte L161e. La carte enrichit la sélection mais ne retire jamais
un contrat déclaré. Le sélecteur produit pour chaque module ses raisons,
les chemins déclencheurs et le digest du registre. Les consommateurs du gel,
du paquet et de CI utilisent le même plan sérialisé. Une carte absente ou
périmée suit le comportement conservateur existant de chaque consommateur ;
ce chantier ne change pas silencieusement les règles de fraîcheur de L161f.

**Transition.** Au début, union avec `toujours.txt`, comparaison en mode
observation et aucun retrait de couverture. Après équivalence constatée,
chaque entrée de la liste reçoit une règle ou le statut universel, puis la
liste devient une projection générée pour les anciens lecteurs. Son retrait
physique attend la migration de tous les consommateurs. Une politique plus
sélective ne réduit jamais la CI complète du paquet ou de release.

**Coût et risque.** Trois lots de 2 à 3 h : lecteur, règles initiales,
intégration aux plans. Le risque principal est un faux négatif ; les fixtures
reprennent les trois régressions du relevé et les changements sans couverture.
Un registre explicite reste à maintenir : la validation de complétude et la
carte réduisent les oublis, sans promettre une découverte sémantique parfaite.

## Axe 3 — attestation par contenu, portée et invalidation

**Proposition.** Étendre le rapport de prévalidation existant avec une
attestation versionnée. Une attestation contient : schéma ; SHA source et
base ; arbre testé ; identifiant du changement ; ensemble ordonné des lots
et de leurs SHA ; plan et digest de sélection ; tests effectivement joués et
résultats ; canon/registre/runner de tests et leurs digests ; profil, pilotes,
version du schéma de base et fixtures ; exclusions ; horodatage et liens vers
les journaux. Le JSON canonique et son digest détectent un artefact altéré ;
ils ne constituent pas une signature d'autorité. Le producteur est celui du
rapport d'exécution existant, pas une déclaration libre de l'auteur.

L'arbre Git exact est la clé de réutilisation initiale. Le `patch-id` stable
est seulement un index pour retrouver une preuve candidate : il ignore du
contexte, et ne prouve ni la présence finale du contenu après revert, ni sa
compatibilité avec ses nouveaux voisins. La réutilisation entre arbres
différents reste exclue dans cette première tranche. Une éventuelle preuve
sur sous-arbre nécessiterait une étude complémentaire de ses dépendances.

| Événement | Sort de l'attestation |
| --- | --- |
| Nouveau SHA, même arbre, mêmes paramètres et tests | Réutilisation possible, provenance des deux SHA conservée |
| Regel identique | Réutilisation, sans exécution identique supplémentaire |
| Recomposition ou retrait de lot changeant l'arbre | Invalidation `tree-changed`, nouveau plan et rejeu |
| Résolution de conflit ou rebase modifiant le contenu | Invalidation même si le patch-id ou la liste des lots paraît inchangé |
| Revert conservant l'ascendance | Arbre comparé ; aucune preuve déduite de l'ascendance |
| Plan, tests, canon, registre, profil, pilotes, schéma ou fixtures changés | Invalidation nommée de la portée concernée ; rejeu avant nouveau vert |
| Test incomplet, sauté ou environnement absent | Statut non concluant ; aucune preuve verte pour ces modules |
| Expiration selon politique canon du projet | Rejeu ; l'âge maximal ne vient pas d'une constante de script |

Le manifeste étant lui-même un contenu Git, l'arbre attesté doit être
l'arbre final comprenant le manifeste déterministe. Le résultat est déposé
hors de cet arbre (artefact du rapport et référence dans l'état du lot/paquet),
ce qui évite une boucle où insérer le digest modifierait l'arbre attesté.
Une référence de preuve n'autorise jamais un arbre différent à fusionner.
Les avis de relecture et le contrôle de tête restent distincts de la preuve
de tests : cette attestation ne transporte pas un verdict humain.

**Coût et risque.** Deux lots de 2 à 3 h : format et vérificateur purs,
puis branchement au rapport existant et au manifeste. Privilégier le JSON du
rapport déjà stocké ; si son évolution exige une migration, la réserver dans
le lot concerné, additive et avec contrat N-1. Risques : cache trop permissif,
preuve non concluante présentée verte, confusion digest/signature, récursion
d'arbre ; les tests doivent les refuser explicitement.

## Mesure, activation et retour arrière

Comparer avant/après sur des paquets réellement composés : nombre de cycles
CI, retraits après lancement CI, contrats rouges captés avant publication,
durée et taux de non-concluants de la passe, réutilisations et invalidations
par motif. Les quatre cycles du relevé sont un point de départ, pas une
prévision de gain. L'objectif de validation est de capturer les régressions
connues avant CI, sans dépassement de budget ni baisse de couverture.

Déployer d'abord les lecteurs compatibles, puis les données du registre,
puis l'intégration en observation, enfin l'ordre de publication et la
réutilisation stricte. L'activation et le repli se règlent par politique
canon du projet. Repli : ancienne liste et fonctionnement #4304, sans
réutilisation d'attestation ; aucune attestation passée ne devient verte par
ce repli. Pas de nouvelle tranche dormante avant activation de la précédente.
Les choix de nouveaux paramètres canon font l'objet du lot correspondant,
avec compatibilité des lecteurs avant écriture de la politique.

## Découpage proposé au pilote

Estimations de travail auteur, tests ciblés compris, hors attente de revue.
La classe est celle des chemins proposés selon `ameesh review-class`, vérifiée
sur le canon courant ; les fichiers nouveaux seront reclassés sur leur diff
réel au gel. Les lignes sont des propositions, sans numéro de lot créé.

| Unité | Livrable et fichiers principaux | Tests ciblés attendus | Dépendances | Coût / capacité | Classe |
| --- | --- | --- | --- | --- | --- |
| A | Schéma et lecteur du registre ; nouveau `src/ameesh/contract_selection.py`, `mechanics.py` | Registre invalide, règle universelle, module absent, chemins inconnus, compatibilité canon N-1 | Aucune | 3 h, Codex ou DeepSeek | Sensible (canon) |
| B | Règles initiales et témoins ; nouveau registre sous `tests/parts/`, projection de `toujours.txt` | Fixtures #6090/#6091, renames, suppressions, union conservatrice, ordre déterministe | A | 2 h, DeepSeek | Léger pour données/tests seuls ; sensible si lecteur modifié |
| C | Plan unique ; `scripts/test-plan.py`, `prevalidation.py`, sélection de `paquet-auto.py` | Même sélection aux trois entrées, repli sans carte, contrat jamais retranché | A, B | 3 h, Codex | Sensible |
| D | Exécution composée avant publication ; `paquet-auto.py`, paramètres `packet_tests` de `mechanics.py` | Ordre contrats → push → ci-full, borne attente comprise, non-concluant, arbre modifié, absence de double exécution | C | 3 h, Codex | Sensible |
| E | Reprise et publication cohérentes ; `paquet-horaire.py`, politique canon du projet | Tous chemins de reprise, rouge non attribué, retrait/recomposition, budget épuisé, retour arrière | D | 2 h, DeepSeek | Sensible |
| F | Format d'attestation et validation pure ; nouveau `src/ameesh/test_attestation.py` | Arbre identique, patch-id insuffisant, revert, paramètres changés, artefact altéré, non-concluant | Aucune, format de rapport existant | 3 h, Codex ou DeepSeek | Sensible dès usage en porte ; reclasser le diff |
| G | Persistance/réutilisation ; `prevalidation.py`, stockage du rapport, `paquet-auto.py` | Regel même arbre sans rejeu, recomposition invalidée, manifeste final, lecteurs N-1 si format évolué | F, C, E | 3 h, Codex | Sensible |
| H | Adaptation aux autres projets via plan/registre déclarés et guide d'exploitation | Contrat du plan d'un second projet, aucune donnée client dans le moteur, activation et repli observés | C, E ; G pour attestations | 2 h par adaptateur, DeepSeek | Sensible (CI) |

A et F sont démarrables indépendamment après relecture de l'étude. B puis C
alimentent le chemin critique D → E ; F prépare G en parallèle de ce chemin.
Le pilote borne les empreintes communes (`mechanics.py`, `paquet-auto.py`,
`prevalidation.py`) lors de l'attribution. Le registre n'est pas un nouveau
moteur de fusion ; une attribution de faute fondée seulement sur la carte,
un DAG sémantique obligatoire ou une commutation automatique de patches sont
hors de cette première mise en œuvre.
