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

## Acceptation

- Test unitaire : avec un forfait Codex sous-utilisé et un agent DeepSeek non critique,
  le compte Codex est choisi avant DeepSeek, et aucun overage n'est retenu.
- Test : un tour de relecture n'emprunte pas.
- Test : une dépense hors grand livre au-delà du seuil donne une alerte critique (Q3 a).
