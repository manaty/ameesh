# #11296 volet 3 (lot #11298) — forfait sous-utilisé avant fournisseur payé au jeton

Demande owner du 28/12 (manaty/ameesh#8351, volet 3 ; lot #11298, manaty/ameesh#8352).
Les 4 points de #11296 ont été validés tels quels par l'owner le 28/12 à 11:49Z, via
un courrier relayé (#269932). Ce document fixe les paramètres que ces points
laissent ouverts. Ces paramètres sont soumis à l'owner par `ameesh decide ask --lot 11298`.

## Constat (28/12)

- `rebalance.proposal()` calcule déjà combien d'agents DeepSeek un forfait pourrait
  porter, mais il ne fait que l'**afficher** (`ameesh accounts list`).
- `account_turn.fallback()` emprunte un autre harnais (`critical_fallback_harnesses`,
  Codex puis DeepSeek) seulement pour un agent **critique en pause** sur le sien.
- `plan_underused` détecte la perte projetée d'un forfait. `budget_drift` voit l'écart
  entre le grand livre et le solde DeepSeek (#11119 : environ 9,7 $ hors grand livre
  sur 24 h). Tous deux restent des constats.

## Règle 1 — emprunt d'un forfait par un agent payé au jeton

Avant le premier tour d'une **session de lot**, un agent non critique dont le harnais
est payé au jeton (DeepSeek) emprunte un forfait lorsque toutes ces conditions sont réunies :

1. un harnais au forfait de `forfait_first_harnesses` (défaut `codex, claude`, dans
   cet ordre) a un compte **sous-utilisé** au sens de `plan_underused` : la perte projetée
   à la remise à zéro est au-dessus du seuil réglé, et le compte est sous son seuil
   non critique (la `RESERVE` des critiques reste intacte, L242b) ;
2. l'emprunt garde la « jamais d'overage » : `accounts.choose(..., critical=False)`
   retient un compte, sans repli sur un compte en overage ;
3. **à qualité de rôle égale ou supérieure** : le forfait emprunté est au moins
   aussi qualifié pour le rôle que le harnais propre (voir Q1) ;
4. **familles de relecture** : un tour de relecture n'emprunte jamais. Sa famille
   est le harnais exécuté (§11), et un emprunt pourrait la faire coïncider avec celle
   de l'auteur (§2). Un emprunt laisse aussi au moins un agent actif dans chaque famille,
   comme `rebalance`.

L'emprunt vaut pour **toute la session du lot**. On ne change pas de harnais d'un tour
à l'autre, ce qui éviterait une rotation avec résumé à chaque tour. L'agent revient à
son harnais par la rotation existante (`rotate_harness`) dans deux cas : le compte
emprunté passe son seuil non critique, ou la session se clôt. Chaque emprunt et chaque
retour sont journalisés (`account_choice`), avec leur raison.

## Règle 2 — dépense hors grand livre

Une dépense hors grand livre est la baisse du solde fournisseur moins la dépense
comptée, sur 24 h glissantes, pendant les heures sans tour (`_budget_drift`, #11075).
Au-delà d'un seuil (Q2), l'effet est celui choisi en Q3.

## Questions à l'owner (paramètres)

- **Q1 qualité par rôle.** (a, recommandé) Un forfait Claude ou Codex est réputé
  de qualité égale ou supérieure à DeepSeek pour tout rôle non critique. On peut donc
  toujours emprunter, sauf pour une relecture. (b) Une liste explicite de rôles empruntables
  au canon.
- **Q2 seuil.** (a, recommandé) 3 $ hors grand livre sur 24 h glissantes, ce qui couvre
  le pas des relevés et le décalage de facturation. (b) 1 $. (c) 5 $.
- **Q3 effet.** (a, recommandé) Une alerte **bloquante** : `budget_drift` passe en
  critique et réveille le bureau et le pilote. Tant que l'alerte
  est levée, la règle 1 s'applique sans la condition de sous-utilisation : les tours payés
  au jeton ne partent plus que si aucun forfait ne peut les porter. Le mesh ne peut pas révoquer une clé fournisseur, car la console
  passe par un login web de l'owner (§10). (b) Coupe : le harnais DeepSeek est mis
  en pause dans le mesh jusqu'à une levée signée.

## Réponse de l'owner (décision #269949, signée le 28/12 à 16:21)

- Q1 : a. Un forfait Claude ou Codex passe d'abord pour tout rôle non critique ;
  les relectures n'empruntent jamais.
- Q3 : a. Alerte bloquante : réveil du bureau et du pilote, forfaits forcés d'abord.
- Q2 : seuil de 3 $ sur 24 h glissantes, mais calculé **hors consommation du mesh tiers**.
  Un mesh tiers (hors de ce mesh, géré par l'owner) partage la clé DeepSeek et dépense
  environ 13 $ par jour. Sa part doit être identifiée et déduite avant la
  comparaison au seuil, sans jamais toucher aux agents de ce mesh tiers.

## Mise en œuvre de la règle 1 (lot #11298)

- `forfait_first_harnesses` (configuration de l'hôte, défaut `codex, claude`,
  variable `AMEESH_FORFAIT_FIRST_HARNESSES`) ; vide : aucun emprunt.
- Le harnais d'un tour est choisi avant le tour lui-même, par la garde de budget.
  Le lot du tour n'est connu qu'au passage dans sa session (`rotate_for_lot`). C'est
  donc là que l'emprunt se décide (`AgentWorker._forfait_route`). Le travail de lot
  de l'agent est un lot qui lui est assigné et qui n'est pas fini. Ce travail emprunte
  un forfait sous-utilisé quand il ouvre une session neuve. Il reprend aussi le forfait
  sous lequel sa session a été mise de côté, si ce forfait est sous son seuil non critique.
  Les autres tours repartent sous le harnais propre : relecture du lot d'un autre,
  tour sans lot, lot fini.
- Pendant la session, la garde de budget garde le forfait
  (`AgentWorker._forfait_keep`) tant que son compte est sous le seuil non critique.
  Sinon, `continuity` fait la rotation avec résumé vers le harnais propre.
- La sous-utilisation est lue par `plan_underused`, sans la liste des agents :
  seul le compte compte. La lecture est gardée 120 s. Le compte est celui
  d'un non-critique : `accounts.choose` avec `critical=False` et `margin=True`.
  Un compte en échec d'authentification n'est jamais retenu, ni un compte au-delà de
  la fenêtre courte ou de l'enveloppe de facturation.
- Familles : la porte §2 lit la famille dans les tours. Le registre lit la famille
  vivante dans `session_harness`. Un agent dont la session est empruntée n'est donc
  plus désignable dans sa famille propre. Toute entrée sous un forfait (session
  neuve, reprise d'une session mise de côté, session gardée d'un tour à l'autre)
  exige qu'il reste un autre agent sous bail de la même famille qui tourne sous ce
  harnais. Le contrôle et la réservation se font d'un seul geste, sous un verrou
  par famille : l'agent pose sa place sous le forfait (`account_turn_slots`) avant
  de relâcher le verrou, et le suivant la voit. Deux agents qui empruntent en même
  temps ne peuvent donc pas vider leur famille.
- Harnais propre en pause budget (seuil, part non critique du plafond horaire,
  enveloppe de facturation) : avant le choix du tour, l'exécuteur vérifie
  seulement qu'un forfait sous-utilisé passerait (`_forfait_when_paused`), sans
  rien réserver ni toucher à la session. L'emprunt se décide une fois le tour
  choisi, et seulement pour le travail de lot de l'agent. Tout autre tour reste en
  pause, puis l'agent attend 5 min avant un nouvel essai. Une comptabilité en
  échec ou une garde désactivée n'empruntent jamais.
- Un tour qui ne change pas de session de lot (processus vivant, déplacement de
  conversation, politique de session autre que `par-lot`) ne part sous un forfait
  que pour le travail de lot de l'agent. Avec une politique autre que `par-lot` et
  sans processus vivant, le lot de l'agent emprunte aussi pendant la pause, et la
  session tourne sur le brief déterministe une fois le tour choisi (la consigne
  du tour est déjà prise : pas de tour de résumé). Une relecture sous un
  forfait revient au harnais propre s'il n'est pas en pause. Dans les autres cas,
  le tour ne part pas et sa consigne reste à livrer. La session gardée sous le
  forfait n'est alors pas réempruntée avant 5 min : pas de refus à chaque passe.
  Une session encore notée sous un forfait quitté n'est jamais servie par le
  harnais propre sans rotation : pendant un déplacement, le tour attend.
- Au retour au harnais propre, la place réservée sous le forfait est retirée :
  l'agent ne bloque plus l'emprunt des autres agents de sa famille.
- Chaque emprunt et chaque retour sont écrits au journal de l'exécuteur et au fil
  de l'équipe, avec leur raison.

La règle 2 (dépense hors grand livre, alerte bloquante, part du mesh tiers déduite) est un lot
séparé. La part du mesh tiers doit d'abord être mesurée sans toucher à ses agents.

## Acceptation

- Test unitaire : avec un forfait Codex sous-utilisé et un agent DeepSeek non critique,
  le compte Codex est choisi avant DeepSeek, et aucun overage n'est retenu.
- Test : un tour de relecture n'emprunte pas.
- Test : une dépense hors grand livre au-delà du seuil donne une alerte critique (Q3 a).
