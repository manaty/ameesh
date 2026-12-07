# Exécuteur médié : le contrat de `/api/exec/v1`

Contrat figé par le lot L107 (version `1.0.0`, schéma
`ameesh-exec-contract/1`), complété à l'assemblage de la voie B (version
`1.1.0`, compatible : voir « Contrat 1.1 »), par la version `1.2.0`, compatible,
qui porte deux ajouts — l'expiration médiée des fils (#499, voir « Contrat 1.2 »)
et l'aperçu d'activité (#1349, voir « Aperçu d'activité ») — puis par la
résolution d'alias des agents (#423, version `1.3.0`, compatible : voir
« Contrat 1.3 »), puis par le réveil programmé médié (#2613, version
`1.4.0`, compatible : voir « Contrat 1.4 »), puis par la recherche des
humains du rang 2 au-delà du préfixe (#286/B13, version `1.5.0`, compatible :
voir « Contrat 1.5 »), puis par le franchissement d'un préfixe de 200 humains
actifs retenus (#286/B14, version `1.6.0`, compatible : voir « Contrat 1.6 »),
puis par l'élection d'un pilote entre hôtes candidats (L165/EP1, version
`1.8.0`, compatible : voir « Contrat 1.8 »), puis par le brief de relève à
l'élection (L165/EP3, version `1.9.0`, compatible : voir « Contrat 1.9 »),
puis par l'identité du tour fermé (version `1.10.0`, compatible : voir
« Contrat 1.10 »), puis par le diagnostic atomique des refus de tour
(#5856, version `1.11.0`, compatible : voir « Contrat 1.11 »), puis par
l'attribution d'appelant des tours hors lot (#6005, version `1.12.0`,
compatible : voir « Contrat 1.12 »), puis par les prises d'hôte lues par un
runner médié (#7799, version `1.13.0`, compatible : voir « Contrat 1.13 »),
puis par le plancher d'avis d'un lot (#8101, version `1.14.0`), puis par le
courrier du jour et les actifs servis avant le stock (#8112, version
`1.15.0`, compatible : voir « Contrat 1.15 »), puis par la date réelle de
remise du réveil programmé (#8235, version `1.16.0`, compatible : voir
« Contrat 1.16 »), puis par le palier de service du tour dans le grand livre
(#8296, version `1.17.0`, compatible : voir « Contrat 1.17 »), puis par la
fenêtre de sonde d'un retour lisible par le runner médié (#8552, version
`1.18.0`, compatible : voir « Contrat 1.18 »), puis par la lecture exacte du
courrier de sonde (#8552, version `1.19.0`, compatible : voir
« Contrat 1.19 »), puis par le relevé courant daté de l'instant jugé (#9712,
version `1.20.0`, compatible : voir « Contrat 1.20 »), puis par l'effort de
raisonnement du tour (#9770, version `1.22.0`, compatible : voir
« Contrat 1.22 »).

### Contrat 1.22 — effort de raisonnement du tour

`turn_costs.insert` et `pending_spend.put` admettent un `effort` facultatif
(chaîne ou nulle). L'exécuteur y porte l'effort de raisonnement du lancement,
celui qu'il a réellement remis au harnais ; il reste nul quand il est inconnu
et n'est jamais reconstitué depuis le réglage courant du registre. Le marqueur
le porte pour qu'une réparation par un autre worker écrive la même ligne
(`effort_at` borne la lecture à l'identité du marqueur). Le profil d'exécutant
qui en dérive est `profile_key` (`ameesh.estimates`).

### Contrat 1.21 — roster d'hôtes

`hosts.roster` est une lecture de métadonnées du mesh accessible par un jeton
de session : hôtes enrôlés, sessions de présence, dernière identité publiée
et minimum configuré. Elle ne donne ni métriques système ni clé d'appareil.
Le client complète les responsables depuis ses canons configurés. La CLI et
le serveur MCP utilisent cette opération en session médiée ; les rapports
de ressources détaillés restent hors de cette surface.
Étude et décision : `docs/design/etudes/executeur-mediee.md`,
`docs/design/decisions/00xx-executeur-mediee.md`.

Un exécuteur ameesh tourne sur un appareil prêté (VM Compute) **sans accès à
la base**. Il parle au serveur du mesh par `/api/exec/v1`. Une modification
incompatible ouvre une version 2 du contrat ; elle ne retouche jamais la v1
en silence.

## Fichiers

| Fichier | Rôle |
|---|---|
| `src/ameesh/mediated_executor/contract.json` | la table fermée des opérations admises et la liste des refusées ; ses comptes se lisent par `contract.load()` |
| `src/ameesh/mediated_executor/contract.py` | chargeur (`load()`), enveloppes, idempotence, erreurs, vérificateur de schémas |
| `src/ameesh/mediated_executor/events.py` | flux SSE, attente longue, curseurs |
| `src/ameesh/mediated_executor/gate.py` | `HostGate`, `ameesh-host-state/1`, `ameesh-host-ack/1` |
| `src/ameesh/mediated_executor/interfaces.py` | interfaces entre L108, L109 et L110 |
| `src/ameesh/mediated_executor/host_gate.py` | L112 : `FileGate`, `SocketGate`, contrôleur de l'exécuteur, bail d'hôte volatil |
| `src/ameesh/mediated_executor/availability.py` | L112 : disponibilité des hôtes côté serveur, alertes |
| `tests/golden/mediated_executor/*.json` | jeux d'essai dorés, partagés par le serveur et le client |
| `tests/test_l107_executor_contract.py` | cohérence de la table, des jeux dorés et des interfaces |
| `src/ameesh/mediated_executor/identity.py` | serveur : codes d'enrôlement, `DbIdentityProvider`, `verify_token`, révocation (L110) |
| `src/ameesh/mediated_executor/device.py` | appareil : clé P-256, enrôlement, `HttpTokenSource` (L110) |
| `src/ameesh/mediated_executor/jose.py` | formats ES256 partagés : JWK, empreinte, JWS, défi Nexlink (L110) |
| `src/ameesh/host_cli.py` | `ameesh host enroll\|revoke\|list\|show`, `ameesh device enroll\|challenge\|show` (L110) |

La table est dans le paquet, et non sous `docs/`, parce que l'exécuteur de
la VM et le serveur la lisent à l'exécution. Elle est livrée dans la roue
(`package-data`).

## La table

Chaque ligne de la table donne :

- `name` : l'opération de `storage.interface` ;
- `write` : écriture ou lecture ;
- `transport` : `op`, `session/op` ou `events` ;
- `scope` : la portée ;
- `fence` ;
- `param_agent` ;
- `forced` : les paramètres que le serveur remplace ;
- `params` : le nom, la sorte (`kind` : `positional` ou `keyword`), le schéma, `required` et le défaut (`default`) ;
- `result` : son schéma ;
- `refusal` : la valeur rendue quand le bail est perdu ;
- `idempotency` ;
- `rules` : les règles propres à l'opération.

Les portées :

- **A** : l'agent nommé est admis sur l'hôte de l'exécuteur.
- **B** : la portée A, plus une enveloppe de bail vivante.
- **H** : l'hôte est forcé à celui de l'exécuteur.
- **S** : l'agent et l'epoch sont tirés du jeton de session.
- **aggregate** : une donnée agrégée.

Les comptes ne sont pas figés dans ce document : la table fait foi, et
`contract.load()` les donne — `len(operations)` pour les opérations admises,
la somme des méthodes de `refused` pour les refusées, et `interface_total`
pour l'interface entière. Des lignes de `op` sont marquées
`session: true` (contrats 1.1, 1.2, 1.3, 1.5 et 1.6) : elles sont servies
aussi par `session/op`. Le test vérifie que chaque ligne existe dans
`storage.interface` avec la même signature et les mêmes types. Il vérifie
aussi que l'interface entière est classée, admise ou refusée. Toute
opération ajoutée à l'interface fait donc échouer le test tant qu'elle n'est
pas classée.

`turn_resources.running_started_before` est une lecture de portée H :
l'hôte est forcé et une règle dédiée limite les lignes aux agents admis de
l'exécuteur, avec la liste blanche d'invitation et les modes d'identifiants.
Ce filtre précède la pagination (200 lignes au plus). Le Tracker utilise
cette lecture pour protéger les processus migrés dans un autre tour vivant.
Sans agent admis, la lecture rend `forbidden_scope`, plutôt qu'une liste vide
qui ferait croire au Tracker qu'aucun autre tour n'a de propriétaire.

Les 23 opérations ajoutées à l'interface par la 1.6.x sont refusées à
l'appareil : les 8 opérations du ménage `housekeeping.*` (L73), les 8 de
`roadmap.*` (feuille de route, L96), `turn_costs.correct`, `ledger`,
`spent_between` (grand livre, L95), `operations.assigners`, `latest_gauges`
(sous-utilisation, L94), `hosts.usage` et `turn_resources.get`.
`housekeeping.latest_by_path`, ajouté après la 1.6.x, est refusé de même. Un
exécuteur médié ne fait ni ménage local ni passage périodique de ménage : son
dossier de travail est effacé en fin de bail.

Les deux opérations de L31b (`leases.hold_note`, `leases.release_hold` :
l'attente de pression de l'hôte affichée dans `ameesh show`) sont refusées de
même. Sur un exécuteur médié, l'attente de pression ne s'affiche pas, et une
pause critique n'est pas levée d'elle-même quand la pression retombe,
comme avant L31b.

`leases.adopt_session_origin` (#1900 B1 : noter l'origine d'une session sans
origine sous un bail vivant, en n'écrivant que l'origine, le dossier et le
harnais quand la session et le lot n'ont pas changé) est refusée aussi : le
client la refuse avant tout appel, `registry` la traite comme une écriture
impossible et garde la bascule forcée d'avant #1900. L'adoption d'une session
sans origine reste donc l'affaire d'un runner à pilote local.

Les huit opérations `work.*` de L118 (lots liés au courrier, branches des
lots : `open_by_ref`, `open_for`, `set_branch`, `open_with_branch`,
`set_branch_head`) et de L119 (file d'amélioration : `backlog`,
`backlog_add`, `auto_takes_since`) sont refusées aussi. Un exécuteur médié
ne fait pas de relevé des branches : c'est l'affaire des hôtes classiques et
du serveur ; `mail send --lot` n'est pas disponible depuis un appareil.
(L118's `work.open_with_branch` has since become `work.open_for_sweep` on
main; it stays refused.)

`work.by_unique_ref` (#6090), la relecture de la clé durable de
`work add --unique-ref`, reste refusée pour la même raison : c'est la CLI du
mesh qui crée les lots, l'exécuteur médié n'appelle pas `work.add` et n'a
aucune clé à relire. La création idempotente est un geste de l'adaptateur
externe côté mesh, pas une opération de l'appareil.

The 46 operations added to the interface by main up to 1.9.0 are refused
as well, so contract 1.1 is unchanged: `ci.*` (CI results, L161),
`decisions.*` (owner decision requests, L124), `mailbox.unread_active`,
`dead_letters`, `forward`, `withdraw`, `human_messages` (L125, undeliverable
mail, unrecorded decisions), `turn_resources.begin_grace` and `churn`
(background work of a turn, turn churn), `housekeeping.latest_by_path`
(L222), and the `work.*` operations of estimates, measures, migration
reservations, prepared resolutions and GitHub issues (L122, L126, L157,
L160). On a mediated executor this means:

* the wake-up check reads `mailbox.unread` (admitted) and drops passive mail
  on the device (`mail.unread_active`), with the same rule as the server
  query, over the first 200 unread messages;
* the first turn on a lot does not record its measured start
  (`work.mark_started`): the lot's actual duration is not measured from a
  device;
* background work left by a turn keeps its grace period on the device, but
  the grace is not marked in the base (`begin_grace`), and container
  cleanup is not logged (`housekeeping.log`);
* no housekeeping pass on tmpfs pressure, as for the periodic pass;
* `agent-mail send` from a harness session checks the recipient (unknown,
  stopped) and the copies against the reduced directory (`agents.overview`)
  instead of `agents.get`; the refusal texts then lack the stop date,
  reason and responsible.

The eight additional host-maintenance operations from main on 2026-10-12
remain refused: harness version records and reads, lending history,
unpriced-cost reports, and bulk orphan review/settlement. The device skips
the harness version poll and the boot orphan review. `turn_costs.insert`
accepts main's optional `void_reason`, `price_fallback` and
`cache_write_tokens` metadata, defaulting to null for older callers; its
forced `source=device` and lease provenance remain unchanged.
The latest main merge also refuses host-history reads, waiting-episode
reads and decision-source/prose reads. `work.move` accepts the optional
`held=false` argument added by main; it adds a database-side open-request
check for a move, without exposing the decision operations to the device.

The three key-holder operations added by #330 remain refused:
`keys.register_human`, `keys.owner_registrations` and `keys.confirm`.
Human key registration, owner registration auditing and owner confirmation
are outside the mediated executor's scope, alongside key registration and
revocation. The admitted operations and contract version remain unchanged.

`mailbox.review_requests` (#2504 : les demandes de relecture d'un lot, lues
par destinataire, nature et lot, sans la fenêtre de `mailbox.history`) est
refusée de même : la déduplication d'une désignation de relecteur est tenue
par le serveur du mesh, jamais par un appareil.

## Requête et réponse

```
POST /api/exec/v1/op            Authorization: Bearer amx1.…
POST /api/exec/v1/session/op    Authorization: Bearer ams1.…
Idempotency-Key: <uuid>         (obligatoire pour toute écriture)

{"schema": "ameesh-exec-op/1", "op": "leases.begin_turn",
 "args": ["inge-front", "exec:7f3a:anna-portable:4121", 42, "tour en cours"],
 "kwargs": {},
 "fence": {"agent": "inge-front", "owner": "exec:7f3a:anna-portable:4121", "epoch": 42}}

200 {"schema": "ameesh-exec-result/1", "ok": true, "value": true, "server_ts": 1791640000.12}
```

- **Liaison.** Le serveur lie `args` et `kwargs` comme Python
  (`Contract.bind`), puis contrôle les schémas.
- **Enveloppe de bail (`fence`).** Elle est obligatoire en portée B. Ses
  valeurs `owner` et `epoch` doivent égaler celles des arguments. Le serveur
  la recontrôle sous `FOR UPDATE`, dans la transaction de l'opération.
- **Bail perdu.** Ce n'est pas une erreur. Le serveur répond `200` avec
  `"fenced": true`, et `value` vaut la valeur `refusal` de la ligne.
- **Owner.** Sa forme est `exec:<executor_id>:<hôte>:<pid>` (`owner_for`).
- **Idempotence.** Le client tire la clé une seule fois par appel logique,
  puis la réutilise à chaque nouvel essai. L'empreinte de la requête est le
  SHA-256 du JSON canonique (RFC 8785) du corps, `fence` compris
  (`request_sha256`). Les clés sont gardées 24 h.
  - Avec la même clé et la même empreinte, le serveur rejoue la réponse et
    ajoute `Idempotency-Replayed: true`.
  - Avec la même clé et une autre empreinte, il répond `409`.

## Erreurs

Le corps d'une erreur a la forme
`{"schema": "ameesh-exec-error/1", "error", "message", "retry_after"?}`.
La table complète est `contract.ERRORS`. Côté client, `client_exception`
fait la correspondance.

| HTTP | Codes | Exception côté client |
|---|---|---|
| 400 | `bad_request`, `bad_args`, `fence_required`, `idempotency_key_required` | `DbError` |
| 401 | `token_expired`, `token_invalid` | le client renouvelle le jeton, essaie une fois, puis lève `DbError` |
| 402 | `budget_exceeded` (relais) | `DbError` |
| 403 | `forbidden_scope`, `host_unavailable` | `Forbidden` |
| 403 | `executor_revoked` | `ExecutorRevoked` : l'exécuteur s'arrête |
| 404 | `op_not_allowed` | `NotSupportedRemotely` (aussi levée localement, avant tout appel) |
| 409 | `idempotency_mismatch` | `DbError` |
| 413 | `too_large` | `DbError` |
| 429, 5xx, coupure | `rate_limited`, `internal`, `unavailable` | `Unavailable` : les reprises de L72 s'appliquent |

## Événements

`GET /api/exec/v1/events` sert le flux SSE. Le repli en attente longue est
`?wait=25&after=<curseur>`, qui rend `ameesh-exec-events/1` :
`{events: [{id, channel, data}], last_id}`.

- **Curseur.** Sa forme est `<flux>:<n>`. Le flux identifie le processus
  serveur. La reprise passe par `Last-Event-ID` ou par `after`.
- **Canaux.** Ce sont `agent_mail`, `agent_lease` et `ameesh_budget`.
  `data` contient le payload NOTIFY d'origine. `Event.as_signal()` rend la
  forme de `Subscription.wait`.
- **Battement.** Le serveur envoie `: ping` toutes les 20 s.
- **Trou de reprise.** Un curseur sorti du tampon de 1 000 événements, ou
  venu d'un autre flux, donne un événement `reset`. Le client relit alors
  tout.

Un réveil ne fait jamais foi : l'exécuteur relit toujours la base.

## Contrat 1.1

L'assemblage de la voie B (L108 à L114) a relevé des écarts entre le
client, le serveur et les jeux dorés. Ils sont tranchés ici, dans
`contract.json` (version `1.1.0`) et dans les jeux dorés, régénérés par
`tests/golden/generate_executor.py`. Le client et le serveur lisent la même
table : aucun écart n'est toléré d'un côté seulement.

- **Jeux dorés conformes au schéma.** États de lot de `work.STATES`,
  `kind` de 0012, identifiants et empreintes d'action de 0010, clés du
  pilote pour `hosts.record` (`mem_available_bytes`, `swap_used_bytes`,
  `load1`, `cpu_count`, `disk_free_bytes`, `disk_path`,
  `turns_in_progress`), identifiant d'exécuteur sur 16 caractères
  hexadécimaux, code d'enrôlement de 24 caractères Crockford.
- **`leases.state`** rend `{name, lease_owner, lease_epoch, status, live}`
  (`name` = nom primaire résolu), les clés que lit `registry.lease_matches`.
- **NOTIFY `agent_lease`.** Sur le fil, le payload est `{name, owner,
  epoch, status}`. Le déclencheur de 0001 écrit `agent` ; le serveur le
  renomme `name` à la réception (`stream.wire_payload`) et filtre sur `name`.
- **Idempotence.** `request_sha256` canonise aussi les décimaux (un TTL de
  90.5 s, un coût de 0.031 $), à la manière d'ECMAScript (RFC 8785).
  `90.0` et `90` ont la même empreinte. NaN, les infinis et les entiers
  hors de ±(2^53 − 1) donnent 400 `bad_args`.
- **`agents.overview`** (annuaire réduit de la session) : `name`, `role`,
  `team`, `chantier`, `canon_governed`, `status`. `role` vaut `team` : le
  registre n'a pas de colonne « rôle ». Un agent retiré (`ameesh agent
  retire`, #3460) n'y figure pas, et `mailbox.send` refuse de lui écrire
  (400 `bad_args`).
- **Lignes ouvertes au jeton de session** (`session: true`) :
  `mailbox.reserve`, `mailbox.deliver`, `mailbox.release` (le hook
  `agent-mail` dans la VM), `mailbox.unread` (`mail inbox`) et
  `threads.index`. L'agent contrôlé doit être celui du jeton, et
  l'enveloppe de bail doit porter son agent et son epoch. Le bail du tour
  (`AMEESH_RUNNER_ID`, `AMEESH_LEASE_EPOCH`) entre au carnet de la session.
- **`operations.assigned_open_lots`** entre dans la table (lecture, portée
  A) : l'exécuteur en a besoin pour le lot du tour (rotation de session au
  changement de lot, 0025). L'essai L115 l'a trouvé manquant.
- **`threads.index`** : l'auteur est `agent:<nom>` (membre du fil,
  `fil.member`) ; le nom nu reste admis.
- **`HostInfo.limits`** (`GET /host`) : `{"max_agents": int|null,
  "resources": {"min_mem_available", "max_swap_used", "max_load",
  "min_disk_free", "max_mem_pressure"}}`, tiré du canon
  (`resources.host_limits`). Un seuil absent prend son défaut prudent côté
  exécuteur (`max_mem_pressure` : 10 %, #2296).
- **Porte.** `GateAck.from_json` lève `ValueError` pour tout corps faux.
  Un état illisible vaut `stopped` pour un hôte médié. `max_concurrent`
  vaut 1 par défaut.
- **Coûts.** `turn_costs.insert` venu d'un appareil est rangé
  `source=device`, avec l'exécuteur et le bail de l'enveloppe, quelles que
  soient les valeurs reçues (forçages `executor`, `envelope_owner`,
  `envelope_epoch`). Pour la dépense d'un appareil, seuls les relevés du
  relais (`source=relay`) comptent dans les plafonds : `turn_costs.spent`
  ignore `source=device`.
- **Interfaces.** `IdentityProvider.issue_session_token` lève
  `ScopeError("forbidden_scope")` quand le bail n'appartient pas à
  l'exécuteur ou que l'agent est hors de son invitation. Les commandes
  sont `ameesh host` (serveur) et `ameesh device` (appareil).

## Contrat 1.2 : expiration des fils (#499)

L'expiration des fils d'un exécuteur médié (L361b, #499) ajoute une
opération, `threads.recount` : le fil est un fichier sur l'appareil,
l'index (`thread_index`) est sur le serveur. L'appareil réécrit son fichier
sous son propre verrou, puis cette seule opération verrouille la ligne
d'index, reprend le census du fichier et l'écrit dans la même transaction.
L'ajout est compatible : la version `1.2.0` est introduite ici et une
sixième ligne de `op` est marquée `session: true` ; l'aperçu d'activité
(#1349), ci-dessous, ajoute une seconde opération à la même version.

- **`threads.recount`** (écriture, portée H, sans enveloppe de bail) :
  `project`, `lot`, `transport`, `host` (forcé à celui de l'exécuteur),
  `location`, `kept` (entrées gardées), `last` (la plus récente, ou `null`)
  et `end` (fin logique du fil). Rend le `counted_until` retenu. Un
  `counted_until` au-delà de `end` (recomptage plus récent) n'est pas
  repris ; à `end` égal le census n'est repris que s'il ne rallonge pas la
  ligne (`kept <= entries`) : à fin logique constante, seule une expiration
  change le fil (elle le raccourcit), donc un census plus long a été lu
  avant elle et est périmé (L361c). `threads.lock`, `threads.expired` et
  `threads.indexed` restent refusés : un verrou ne tient pas d'une requête
  distante à l'autre.
- **Indexation.** Sur un exécuteur médié, l'entrée qui vient d'être écrite
  est indexée par le même census absolu que l'expiration (L361c, #877) :
  l'appareil calcule le census du fichier après l'écriture et le porte par
  `threads.recount` — un `+1` local ne peut donc plus compter deux fois une
  entrée déjà reprise par une expiration, ni être effacé par un census plus
  court arrivé après. La trace dans la boîte (`agent_mailbox.meta`) reste une
  écriture `threads.index` (`count` faux, portée B, auteur membre du fil) :
  elle marque la boîte et rafraîchit `location`, jamais `entries` ni
  `last_*` — une entrée expirée entre-temps ne peut pas revenir par sa trace.
  Deux requêtes pour une entrée qui porte un message, une seule sinon. Le
  contrat ne change pas (`threads.recount` et `threads.index` existent tous
  deux en 1.2.0) ; seule la répartition des écritures change.
- **Sans connexion, rien n'expire** : `fil expire` refuse et ne touche à
  aucun fichier ; `--dry-run` liste ce qui expirerait.

## Aperçu d’activité (ajout 1.2, #1349)

L'ajout compatible #1349 admet uniquement `operations.publish_peek(name,
owner, epoch, payload)` depuis la route `op`, portée B, sous un bail vivant
de l'agent admis. `name` est le `param_agent` de l'opération : il doit être
celui de l'agent de l'enveloppe (`fence.agent`), sinon `validate_request`
refuse en `bad_args` avant toute écriture. `publish_peek` ne reçoit que
owner et epoch forcés et recontrôle le bail en base ; l'égalité des noms
n'est pas dupliquée. Le serveur force owner et epoch depuis l'enveloppe,
masque et borne le contenu avant écriture. Une clé d'idempotence est requise.
Les champs acceptés sont la branche et le diff stat suivis, des extraits
publics et des noms/états d'outils ; pensées, arguments, sorties et champs
inconnus sont exclus. Le contenu écrit reste borné à 128 Kio (CHECK de la
migration 0436). Le jeu doré et son générateur couvrent cette opération.

`operations.read_peek` reste refusée à tout exécuteur et toute session. La
lecture passe par l'API humaine `/api/v1/agents/{agent}/peek`, avec contrôle du
responsable déclaré. Le refus est générique et ne sélectionne aucune donnée :
un lecteur inconnu ou vide, ou un agent dont le `responsible` est vide,
reçoit le même `403`. La réponse du lecteur est bornée à 144 Kio (128 Kio de
charge utile + 16 Kio de métadonnées), au-dessus de la borne d'écriture.
Déployer la migration additive 0436 et le serveur avant
les nouveaux exécuteurs ; un ancien serveur refuse la nouvelle opération et
l'aperçu est alors absent ou périmé, sans bloquer le harnais.

## Contrat 1.3

La résolution d'alias des agents (L243b, #423) ajoute une opération,
`agents.resolve_name` : le nom primaire d'une identité à partir d'une
orthographe alternative déclarée au registre, sans accorder d'autorité.
L'ajout est compatible : la version passe à `1.3.0` et une septième ligne de
`op` est marquée `session: true`.

- **`agents.resolve_name`** (lecture, portée `aggregate`, sans enveloppe de
  bail) : `name`, et `operation` (motif d'audit, `lookup` par défaut). Rend le
  nom primaire ; un nom inconnu est rendu inchangé, et `human:*` comme `all`
  ne sont jamais résolus. Toute résolution qui change l'orthographe est
  auditée (`agent_name_resolutions`) ; elle ne donne aucun droit : les gardes
  d'autorité restent sur les opérations qui les portent.

## Contrat 1.4 : réveil programmé d'un exécuteur médié (#2613)

Le réveil programmé d'un lot (#2466, `wake_at`, `wake_claim_at`) est porté
par le runner. Sur un exécuteur médié, les trois opérations qui le lisent et
le consomment passent désormais par le contrat, au lieu d'être refusées :

- **`lot_sessions.due_wakes`** (lecture, portée A, `param_agent: name`) :
  `name`, `now`, `claim_ttl_s` (120 s par défaut). Rend les réveils échus des
  lots ouverts de l'agent, par échéance puis priorité ; un claim plus récent
  que `claim_ttl_s` écarte le lot (livraison en cours).
- **`lot_sessions.claim_wake`** (écriture, portée B, enveloppe de bail) :
  `name`, `lot`, `now`, `claim_ttl_s`. Pose le bail de livraison
  (`wake_claim_at`), sans rien écrire au journal (#2614) ; l'échéance reste
  armée. Le détenteur renouvelle son bail avec `claim_ttl_s=0` tant que le
  lancement se prépare. Rend `{id, state, title, wake_ts}` ou `null` si le
  réveil n'est plus dû, déjà réclamé, réassigné ou fini.
- **`lot_sessions.consume_wake`** (écriture, portée B, enveloppe de bail) :
  `name`, `lot`, `wake_ts`. Efface l'échéance réclamée **seulement** si elle
  porte encore le même `wake_ts` ; une échéance reposée entre-temps est
  conservée, et écrit dans la même transaction la ligne `wake: scheduled
  wake delivered` au journal (#2614). Rend `true` si elle a été consommée.

La délivrance est un bail, pas une consommation : un drainage, un arrêt ou
une panne entre le choix du tour et le lancement du harnais laisse le claim
expirer ; le réveil est alors délivré de nouveau, sans doublon de témoin
(une ligne `wake:` par réveil consommé, #2614). Le runner local et le runner médié
suivent le même chemin ; seule la couche de stockage diffère. Les opérations
de session mises de côté (`lot_sessions.actionable`, `listing`, `note_wake`,
`purge`, `switch`) restent refusées : elles portent l'état de session du
runner du mesh, pas le réveil. L'ajout est compatible : la version passe à
`1.4.0`, et aucune opération n'est retirée. Déployer le serveur avant les
nouveaux exécuteurs : un ancien serveur refuse les trois opérations, le
runner journalise la lecture impossible et le réveil reste armé, sans perte
ni blocage du harnais.

## Contrat 1.5 : humains du rang 2, au-delà du préfixe (#286/B13)

La file résidente sert les messages humains ordinaires (rang 2) avant le
courrier urgent d'agent, la suite et la consigne en attente. Sur Postgres, une
requête filtrée (`payload.human`, ancien `sender human:*`, noms déclarés)
trouvait déjà l'humain derrière plus de 200 non-lus ordinaires. Sur un
exécuteur médié, `mailbox.unread` est borné à 200 lignes et n'a pas de
décalage : un humain en position 201 restait invisible, et la consigne
passait devant lui. L'opération `mailbox.unread_human(recipient, limit,
names=None)` applique le même filtre dans la requête du serveur ; le client
la sert sans repli sur `mailbox.unread`, les pages suivantes étant décrites
au contrat 1.6. `names` porte les noms déclarés humains de l'hôte
(`AMEESH_HUMANS` historique) et peut être nul.

## Contrat 1.6 : humains actifs et préfixe retenu (#286/B14)

B14 : `mailbox.unread_human` ne rend que les humains **actifs** — les copies
passives (`cc`, accusé…) sont écartées comme par `mail.passive_reason`, sinon
200 copies humaines passives remplissaient la fenêtre devant un humain actif.

Un préfixe de plus de 200 humains actifs **retenus** (lots retenus) ne se
franchit pas avec `limit` : le serveur borne chaque page. L'opération
`mailbox.unread_human_page(recipient, limit, after_id=None, names=None)` rend
la page suivante (`id > after_id`), avec le même filtre humain actif.
`deliverable_unread` lit la première page par `unread_human`, puis les
suivantes par cette opération, et filtre les lots retenus page par page sans
les livrer. Côté client, `deliverable_unread` signale aussi une lecture
**tronquée** quand sa page n'a pas progressé ; `_pick` déclenche alors la
recherche humaine même si peu de lignes de la fenêtre sont remisables.

L'ajout est compatible : la version passe à `1.6.0`, aucune opération n'est
retirée ni modifiée. Déployer le serveur avant les nouveaux exécuteurs : un
ancien serveur refuse `mailbox.unread_human_page` ; le runner médié garde les
humains déjà trouvés et lit comme avant, sans tuer le fil de l'agent.

## Contrat 1.7 : attribution des messages au grand livre (#288/L80b)

Un tour résident peut servir plusieurs messages (consigne groupée, steer) :
son coût est celui du **tour**, partagé par ses entrées. L'opération
`turn_costs.insert` gagne un mot-clé facultatif `inputs` : un tableau de
chaînes (ou `null`) portant les identifiants des messages réellement servis.
La ligne `turn_costs.inputs` les conserve (`jsonb`, migration 0472) et
`ameesh cost turns --message ID` rend les tours qui les ont servis — le `usd`
affiché est celui du tour entier, jamais divisé.

L'ajout est compatible : la version passe à `1.7.0`, aucune opération n'est
retirée ni modifiée ; `inputs` est facultatif (`null` par défaut) et les
lignes antérieures restent `null`. Un client 1.6 n'envoie pas le paramètre.
Un **serveur 1.6** refuse un appel qui le porte (`bad_args`) : l'exécuteur
réessaie alors sans `inputs` — le tour reste compté, l'attribution est perdue
et journalisée ; la comptabilité n'est jamais suspendue pour autant. Déployer
le serveur avant les exécuteurs n'est pas nécessaire, mais le fait donne
l'attribution dès le premier tour.

## Contrat 1.8 : élection d'un pilote entre hôtes candidats (L165/EP1)

Une fiche Agent peut déclarer `releve: election` et ses `candidats` : le
bail n'est plus lié à l'hôte de la ligne, et le premier hôte candidat qui
réclame un bail libre ou expiré le prend (`agent_candidates` porte le
verdict de placement de chaque hôte, écrit par `canon sync`). Côté médié,
`leases.claim` gagne un mot-clé facultatif `host`, **forcé à l'hôte de
l'exécuteur authentifié** : un appelant ne peut pas réclamer pour un autre
hôte. L'agent doit être admis sur cet hôte (`releve: election` et
`candidats`, ou `host` de la ligne) ; la réclamation déplace alors la ligne,
son dossier et son verdict sur cet hôte, et lève la clôture L232e — un rôle
élu n'a pas de travail local à publier, le bail et son epoch suffisent.

L'ajout est compatible : la version passe à `1.8.0` ; un client 1.7 omet
`host` (le serveur le force de toute façon), aucune opération n'est retirée
ni modifiée. Les deux écritures de `canon sync` (`canon.set_election`,
`canon.write_candidate`) restent refusées à distance, comme le reste du
canon.

## Contrat 1.9 : brief de reprise d'une relève élue (L165/EP3)

Un hôte qui gagne une relève **croisée** (la ligne de l'agent élu était chez
un autre hôte) ouvre une session neuve : aucune session ne traverse un hôte.
`leases.claim` gagne un mot-clé facultatif `election_brief` : la même
instruction écrit ce résumé de reprise sur la ligne
(`agent_registry.election_brief`), remet la session et son compte à zéro et
laisse au nouvel hôte le soin de l'ouvrir. Le premier tour du nouveau
détenteur est préfixé par ce brief (`reprise.election_brief`, construit sans
modèle depuis la base : lots, courrier, décisions, alertes, dernier relevé
GitHub, canon). Sur un même hôte (redémarrage de l'exécuteur), le brief est
ignoré et la session locale est reprise normalement.

L'ajout est compatible : la version passe à `1.9.0` ; un client 1.8 omet
`election_brief`. Côté médié, le paramètre est **forcé à `null`** : un
appareil ne choisit jamais le texte du résumé. Une relève **croisée sans
brief est refusée** (`leases.claim` ne déplace pas la ligne) : côté médié, le
paramètre forcé à null interdit donc une relève croisée et l'appareil reste en
attente ; EP3 est natif. Rien d'autre ne change dans la table.

## Contrat 1.10 : identité du tour fermé (#4881)

`leases.end_turn` gagne un mot-clé facultatif `turn_id` : le runner y nomme le
tour local qu'il ferme, et la clôture refuse alors par identité le tour d'un
sandbox (`wrong-completion`) au lieu de deviner d'après la dernière ligne
`turn_resources`. Un tour local dont la ligne de ressources n'a pas pu être
attachée se ferme donc normalement ; un tour sandbox terminal reste, lui,
identifié par son propre `turn_id`.

L'ajout est compatible : la version passe à `1.10.0` ; un client 1.9 omet
`turn_id`, et une clôture sans identité ne refuse plus que sur un tour sandbox
vivant du même bail. Rien d'autre ne change dans la table.

## Porte d'hôte

Le runner Compute écrit `ameesh-host-state/1`. Ce message porte `state`
(`available`, `draining` ou `stopped`), `seq`, `until_ts`,
`drain_deadline_ts`, `caps` et `reason`. Il passe par
`/run/ameesh-gate/state.json` (écrit puis renommé) ou par la socket
`gate.sock`, en JSON Lines.

L'exécuteur répond par `ameesh-host-ack/1`, qui porte `seq`, `state`,
`in_turn`, `held` et `drained`. Il relaie aussi l'état au serveur par
`PUT /host/availability` (`gate.availability_body`). Un état illisible
vaut `stopped` pour un hôte médié (`GateState.unreadable()`, contrat 1.1) ;
un hôte classique doté d'une porte garde un repli réglable
(`host_gate_fallback`, L112, voir `host_gate`). `caps.max_concurrent`
absent vaut 1 (`gate.DEFAULT_MAX_CONCURRENT`).

La classe abstraite est `gate.HostGate` :

```python
state() -> GateState
wait_change(timeout) -> GateState
acknowledge(ack: GateAck) -> None
close() -> None
```

`AlwaysAvailable` en est l'implémentation par défaut.

## Ce que chaque lot implémente

- **L108, serveur.**
  - `interfaces.ExecDispatcher.dispatch(principal, request, *, route, idempotency_key) -> (statut, corps, en-têtes)`.
  - `interfaces.ScopeRules` : `admitted_agents`, `apply` et `filter_result`.
  - Le serveur valide chaque requête par `Contract.validate_request`. Il
    authentifie par `ExecutorAuth.verify(token) -> Principal`, avec un
    bouchon jusqu'à L110.
  - Le flux d'événements suit `events`. La route `GET /host` rend
    `HostInfo`.
- **L109, client.**
  - `interfaces.ExecTransport` : `call`, `session_call`, `poll_events`,
    `stream_events`, `host_info`, `put_availability` et `session_token`.
  - `RemoteStorage` lève `NotSupportedRemotely` hors de la table. Les
    erreurs passent par `client_exception`.
  - Les essais tournent contre un faux serveur nourri de
    `tests/golden/mediated_executor`.
- **L110, identité.**
  - `interfaces.IdentityProvider` : `verify`, `enroll`,
    `issue_access_token`, `issue_session_token` et `revoke`.
  - `interfaces.TokenSource.access_token(*, refresh)` côté client.
  - Les jetons sont opaques : `amx1.…` pour un jeton d'accès de 10 min,
    `ams1.…` pour un jeton de session lié au bail. L'assertion est un JWS
    ES256 de 60 s au plus.
- **L112, inactivité.** `FileGate(HostGate)` et `SocketGate(HostGate)`, sur
  les schémas de `gate` (livrés dans `host_gate`, avec le contrôleur de
  l'exécuteur `GateController`, `lease_ttl_for` et `TransportSink`, que L109
  branche sur `ExecTransport.put_availability`). Côté serveur,
  `availability` : `check_body`, `admissible`, `AvailabilityRegistry`
  (mémoire, fichier ; L108 peut la mettre en base) et les alertes
  `host_unavailable`, `host_drain_overdue`. Exploitation :
  `docs/EXPLOITATION.md`, « Porte d'hôte ».

## Le serveur (L108)

`ameesh serve --exec-only --server-url URL [--listen 127.0.0.1:8471]
[--work-repos FICHIER]` sert `/api/exec/v1` seul, tant que `ameesh serve`
(L84) n'existe pas. Depuis l'assemblage de la voie B, il sert l'identité des
exécuteurs enrôlés (L110, `LockedIdentity` sur `DbIdentityProvider`), le
relais de modèle sous `/api/exec/v1/llm/` (L111, `--no-relay` pour s'en
passer) et, avec `--work-repos`, le dépôt de travail (L113). Il synchronise
aussi le canon de chaque hôte médié enrôlé (`--canon-sync`, 60 s). Il fait
aussi, chaque minute, le passage du scanner de libération d'hôte (#4148) pour
ses hôtes médiés seulement : un hôte médié n'a pas de base locale, donc le
retour programmé, le crochet `busy` et la fermeture du retour sont traités
côté serveur (#4435). Les limites de `GET /host` viennent du canon
(`resources.host_limits`).
`--auth-file` (jetons fixes, `stub.StaticAuth`) reste pour les bancs
d'essai ; il exclut le relais. Le
serveur utilise la bibliothèque standard (`http.server`) et n'ajoute aucune
dépendance. Une écoute hors de la boucle locale exige TLS (`--tls-cert`,
`--tls-key`) ou `--allow-plain` derrière un mandataire qui termine TLS.

| Fichier | Rôle |
|---|---|
| `mediated_executor/server.py` | `ExecApp` (routes, sans socket), `ExecHTTPServer`, `main` |
| `mediated_executor/dispatcher.py` | `PgDispatcher` : transaction, idempotence, fencing, audit |
| `mediated_executor/scope.py` | `HostScopeRules` : une règle par ligne de la table |
| `mediated_executor/stream.py` | `EventHub` : une écoute `LISTEN`, tampon, filtre par hôte |
| `mediated_executor/stub.py` | `StaticAuth`, jetons fixes, en attendant L110 |
| `migrations/0062_mediated_executor.sql` | `exec_idempotency`, `exec_host_availability`, `exec_audit` |

**Agents admis.** Un agent est admis s'il remplit toutes ces conditions :

- il est inscrit sur l'hôte de l'exécuteur ;
- il est gouverné par le canon ;
- son placement est admis pour son profil actuel ;
- il figure dans la liste blanche de l'invitation, si elle existe ;
- son mode d'identifiants fait partie de `--credential-modes`, si l'option
  est donnée.

Un agent inscrit à la main n'est jamais admis sur un hôte médié.

**Une transaction par opération.** Le serveur y enchaîne, dans l'ordre :

1. le verrou d'idempotence et la relecture de la clé ;
2. la portée ;
3. le fencing sous `FOR UPDATE` ;
4. l'appel du pilote ;
5. l'écriture de la réponse d'idempotence ;
6. l'audit.

Toutes les écritures de portée B sont fencées, y compris celles que
l'interface ne fence pas (`agents.set_status`, `pending_spend.*`,
`turn_resources.*`, `threads.index`…). Une écriture de portée S exige que le
bail du jeton de session tienne encore (même epoch, même exécuteur, bail
vivant). Sinon le serveur répond `401 token_expired`.

**Porte d'hôte.** `PUT /host/availability` garde le dernier état rapporté
(`seq` ne recule pas). L'hôte est indisponible dans trois cas : aucun état
rapporté, un état autre que `available`, ou une fenêtre `until_ts` échue.
Dans ces cas, `leases.claim` répond `403 host_unavailable` et
`agents.claimable` rend une liste vide.

**Bornes.**

- Corps limité à 1 Mio (`413`).
- `limit` limité à 200, listes d'identifiants à 1 000, relevés de jauge à 100.
- 600 requêtes par minute et par exécuteur, 1 200 par adresse (`429`,
  `Retry-After`).
- 256 connexions simultanées.
- Une connexion SSE dure au plus 10 minutes, la vie d'un jeton d'accès.

**Audit.** `exec_audit` reçoit chaque écriture, chaque rejeu et chaque
refus. Il ne garde jamais ni argument ni corps. Les clés d'idempotence de
plus de 24 h sont élaguées toutes les 10 minutes, l'audit après 90 jours.

**Points d'intégration.**

- **L110.** `LockedIdentity` (une connexion dédiée, un appel à la fois,
  rouverte après une panne) ouvre `/enroll`, `/token` et `/session-token`
  et vérifie chaque jeton par `verify_token(db, jeton, kind=…)`. Le serveur
  recontrôle le bail de `/session-token` dans sa transaction avant
  d'appeler `issue_session_token`.
- **L111.** Le relais est monté au niveau HTTP (`extra_routes["llm"]`,
  objet doté de `handle`) : `relay.ExecutorTokens` vérifie le jeton de
  session par L110 (`kind="session"`), puis relit le bail en base ; c'est
  cet owner qui est inscrit au grand livre (`source=relay`). Une ligne
  `turn_costs` déclarée par l'appareil est rangée `source=device`, hors
  plafond.
- **L113.** `extra_routes["bundle"]` : `work_repo.WorkDepot` (voir « Dépôt de
  travail »).
- **L112.** L'exécuteur relaie sa porte par `PUT /host/availability` au
  démarrage, à chaque changement et jusqu'à ce que le serveur l'ait reçue
  (nouvel essai toutes les 5 s) : sans ce rapport, l'hôte reste
  indisponible. Sans porte configurée, l'exécuteur médié rapporte
  `AlwaysAvailable`.

### Fin effective d'un tour médié (#9674)

Un grant plan (`amrg1.`) réserve un siège jusqu'à son échéance. Le
consommateur qui détient le grant — par exemple un rôle médié de Contoso — signale
la fin effective du run pour libérer le siège sans attendre le TTL :

```text
POST /api/exec/v1/llm/turn/end
Authorization: Bearer <jeton de tour amrg1.…>
corps vide
```

Le relais révoque le grant (`mediated_relay_grants.revoked_at`, première
date conservée) et refuse ensuite toute requête sur ce jeton. L'appel est
**idempotent** : le rejouer ne change pas la preuve au registre et ne libère
rien d'autre. `run_ref` n'est jamais lu comme preuve ; un corps non vide est
refusé (400), un jeton absent, mal formé ou inconnu aussi (401). Le siège
plan devient disponible pour la sélection suivante dès que la révocation est
commitée.

Côté client, `HttpTransport.relay_end(grant)` envoie uniquement le jeton de
tour (jamais le jeton de session) ; `mediated_relay_turn.end(transport,
prepared)` l'appelle sur le tour préparé. Le Job sandbox libère déjà son
siège à la clôture du tour et n'utilise pas cette route.

### Santé de la clé du relais (#317)

Un HTTP 401 amont, ou un 403 identifié comme erreur d'authentification,
enregistre `credential_health` sur l'hôte **serveur**, harnais `deepseek`,
compte réservé `relay`, source `relay` (migration 0402). L'empreinte est celle
de la clé réellement envoyée ; le corps d'erreur du fournisseur n'est ni
enregistré ni renvoyé à l'appareil. Un 403 de permission de modèle, un manque
de crédit, un 429 et un incident réseau ne déclarent pas la clé en échec.

Le relais rend HTTP 503 avec `error.type=relay_auth_blocked` sur les
messages et sur `GET /api/exec/v1/llm/deepseek/v1/models` tant que ce compte
est en échec. Le worker consulte cette route avec son jeton de session avant
de prendre une consigne ; il pose `auth_blocked: deepseek/relay` et conserve
la consigne. Si le tour vient d'échouer, ce verdict empêche de compter un
échec rapide. L'appareil ne lit ni n'écrit les opérations `credentials`.

`ameesh accounts check` sonde la clé serveur (`AMEESH_RELAY_DEEPSEEK_KEY_FILE`,
fichier 0600, ou `DEEPSEEK_API_KEY` dans l'environnement du service) via le
[GET /user/balance de DeepSeek](https://api-docs.deepseek.com/api/get-user-balance/).
La réponse doit être authentifiée et valide ; présence d'une clé ou erreur
réseau ne suffisent pas. La même clé peut rétablir la santé après un refus
transitoire : la sonde attend 10 minutes après le dernier refus, puis le
timer sentinelle renouvelle l'essai toutes les 10 minutes. Une clé différente
peut être sondée immédiatement. L'écriture saine est conditionnelle au compteur d'échecs lu avant la
sonde (`expect_failures`), et une rotation pendant la sonde invalide son
résultat. La garde lève ensuite le blocage automatiquement. Le service de
sonde doit avoir accès au même fichier ou environnement que le relais.
`AMEESH_DEEPSEEK_API_BASE` permet de fixer l'origine de la sonde ; HTTPS est
exigé hors boucle locale, et les redirections sont refusées.

## Client et mode médié (L109)

Le client vit dans `src/ameesh/storage/remote/` :

| Fichier | Rôle |
|---|---|
| `client.py` | `RemoteDb` (la « connexion », sans SQL), `RemoteStorage` (les opérations admises de la table), `LeaseBook` (carnet des baux) |
| `http.py` | `HttpTransport(ExecTransport)`, `StaticTokenSource`, `FileTokenSource` |
| `events.py` | `RemoteSubscription` : SSE, repli en attente longue, curseur gardé |
| `__init__.py` | `connect(cfg)`, `set_token_source_factory` (point d'attache de L110) |

- **Choix du stockage.** `storage.of(db)` rend le stockage distant pour une
  `RemoteDb`. `db.connect(cfg)` rend une `RemoteDb` quand
  `backend: mediated` ; `exec_url` (`AMEESH_EXEC_URL`) donne le serveur.
- **Hors table.** Toute opération refusée lève `NotSupportedRemotely` avant
  tout appel. Une connexion de session n'appelle que `session/op`, une
  connexion d'exécuteur que `op`.
- **Enveloppe de bail.** Elle vient des arguments `owner`/`epoch`, sinon du
  carnet des baux, tenu par `claim`, `renew`, `release` et chaque réponse
  `fenced`. Sans bail détenu, l'opération rend sa valeur de refus sans
  appel.
- **Transport.** Un 401 renouvelle le jeton une fois. Une coupure, un 429
  ou un 5xx donnent deux nouveaux essais (même `Idempotency-Key`,
  `Retry-After` borné à 5 s), puis `Unavailable` : les reprises de L72
  prennent le relais. TLS obligatoire hors de la boucle locale.
- **Jeton d'exécuteur.** Par défaut, il est lu dans un fichier 0600
  (`exec_token_file`, `AMEESH_EXEC_TOKEN_FILE`). L110 fournit la vraie
  source par `set_token_source_factory(factory)`.

Le mode médié de l'exécuteur (`runner.py`, `Runner.mediated`) :

- l'hôte, l'owner (`exec:<id>:<hôte>:<pid>`), le bail et les limites
  viennent de `GET /host` ;
- ni synchronisation du canon, ni relevé des soldes, ni échéance des
  délégations, ni déplacement entre hôtes, ni connexion à la base ; le
  relevé des ressources passe par `hosts.record` ;
- aucune réclamation quand la porte d'hôte n'est pas `available`
  (`Runner.gate`, `AlwaysAvailable` par défaut ; L112 la remplace) ;
- un événement `reset` du flux réveille tous les workers ;
- `executor_revoked` arrête l'exécuteur, sans nouvel essai ;
- le harnais reçoit `AMEESH_BACKEND=mediated`, `AMEESH_EXEC_URL` et
  `AMEESH_EXEC_TOKEN` (jeton de session demandé après `begin_turn`), jamais
  de DSN ;
- `agent-runner register|stop` et `--migrate` sont refusés.

La session du harnais (`backend.MediatedBackend`) passe par le jeton de
session : `mail whoami`, `mail send`, `work move|note`, `action propose`.

Écarts relevés avec le contrat 1.0.0 (à trancher par une version 1.1) :

1. Le hook `agent-mail` réserve, livre et relâche le courrier, et
   `mail inbox` lit `mailbox.unread`. Ces opérations sont de la route `op`
   (jeton d'exécuteur) : une session ne peut pas les appeler. En mode
   médié, le hook ne remet rien (le courrier attend le tour suivant) et
   `mail inbox` échoue.
2. `threads.index` est de la route `op` : `mail send` et `action propose`
   en session n'écrivent pas le fil (avertissement de `fil.record`).
3. `threads.index` contrôle `author` comme nom d'agent, mais `fil.record`
   envoie `agent:<nom>` : `validate_request` répond `bad_args`.
4. Jeux dorés : `leases.state` rend `owner`/`epoch` au lieu de
   `lease_owner`/`lease_epoch` (clés du pilote, lues par
   `registry.lease_matches`) ; `work.*` emploie les états `doing`/`review`,
   absents de `work.STATES`.
5. `HostInfo.limits` : « format de `resources.host_limits` » est ambigu. Le
   client lit `max_agents` et les seuils (à plat ou sous `resources`).

  les schémas de `gate`.

## Identité des appareils (L110)

### Enrôlement

1. Sur le serveur, un humain habilité émet un code :
   `ameesh host enroll <hôte> --by human:ID [--mesh M] [--agents a,b] [--ttl 15m]`.
   - **Habilité** : le responsable de la fiche `Host`, ou un membre de rôle
     `coordinator`, `coordinateur` ou `coordinatrice` du canon qui déclare
     l'hôte. La fiche `Host` doit exister.
   - **Jamais une session d'agent** : la commande refuse de tourner si
     `AGENT_MAIL_NAME`, `AMEESH_RUNNER_ID`, `AMEESH_LEASE_EPOCH` ou
     `AMEESH_EXEC_TOKEN` est posée, ou si la session est liée à un agent
     (`ameesh mail bind`).
   - **Le code** : 24 caractères de Crockford (120 bits), en 6 groupes de 4,
     à usage unique, 15 min par défaut et 1 h au plus. Il est lié au mesh, à
     l'hôte et à la liste d'agents. Chaque agent de la liste doit être admis
     sur l'hôte par le canon. Seul le SHA-256 du code est gardé.
2. Dans la VM : `ameesh device enroll --server https://mesh.exemple --code-file -`
   (code lu sur l'entrée standard, ou `--code-file FICHIER`). `--code CODE`
   reste accepté mais laisse le code dans la ligne de commande
   (`/proc/<pid>/cmdline`) : à éviter. `--code` et `--code-file` sont
   exclusifs, l'un des deux est obligatoire.
   - La clé P-256 est générée au premier appel, en PKCS#8 PEM, dans
     `AMEESH_EXEC_HOME` (`/var/lib/ameesh-exec` par défaut) : fichier `0600`
     dans un dossier `0700`. Une clé trop ouverte est refusée.
   - `proof` est la signature ES256 de JCS({code, public_key, server_url}).
   - L'état (`executor.json`, `0600`) garde l'identifiant de l'exécuteur,
     l'hôte, le mesh et l'URL du serveur, sans secret.
3. Liaison facultative à la clé d'appareil Nexlink :
   `ameesh device challenge --server … --code-file -` écrit le défi (ASCII, une
   ligne par champ). L'application de bureau le signe avec la clé d'appareil.
   `--attestation FICHIER` le joint à l'enrôlement :
   `{"schema": "ameesh-device-attestation/1", "device_public_key": <SPKI
   base64url>, "signature": <r‖s base64url>}`. Une attestation fausse fait
   refuser l'enrôlement ; une attestation absente n'empêche rien.

### Formats

- Signatures : ES256 au sens de JOSE, `r‖s` brut de 64 octets en
  base64url. Jamais de DER.
- Clé publique : JWK EC P-256 ; son empreinte RFC 7638 est le `kid` des
  assertions.
- Identifiant d'exécuteur : 16 chiffres hexadécimaux.
- Jeton d'accès `amx1.…` : 10 min, obtenu par une assertion de 60 s au plus,
  `jti` à usage unique, `aud` = l'URL du serveur sans `/` final.
- Jeton de session `ams1.…` : il vit tant que le bail (agent, epoch) de
  l'exécuteur vit, 12 h au plus. Son `expires_ts` est l'échéance du bail au
  moment de l'émission ; les renouvellements du bail le prolongent.

### `verify_token`, pour L108 et L111

```python
from ameesh.mediated_executor.identity import verify_token
principal = verify_token(db, token, kind="executor" | "session" | None)
```

La fonction rend un `interfaces.Principal`. Elle lève `interfaces.AuthError`
avec l'un de ces codes :

- `token_invalid` : jeton mal formé, inconnu ou de la mauvaise sorte ;
- `token_expired` : jeton échu ; pour un jeton de session, aussi un bail
  perdu ou un epoch changé ;
- `executor_revoked`.

L'état est relu au plus toutes les 5 s. `DbIdentityProvider(db, mesh=…)`
porte le reste de `IdentityProvider` : `enroll`, `issue_access_token`,
`issue_session_token` et `revoke`. `issue_session_token` lève `ScopeError`
(`forbidden_scope`) si le bail n'est pas vivant ou s'il est hors de la liste
de l'invitation.

### Révocation et état

- `ameesh host revoke <hôte> --by human:ID --why … [--executor ID]` :
  - les exécuteurs sont marqués révoqués ;
  - leurs jetons sont effacés ;
  - leurs baux sont relâchés (epoch + 1, le courrier réservé est re-livré) ;
  - les codes en attente sont annulés.

  Tout se fait dans une transaction. Pensez aussi à retirer la fiche ou
  l'admission au canon.
- `ameesh host list` et `ameesh host show <hôte>` donnent :
  - la fiche, ses occupants et les agents admis ;
  - les exécuteurs et leurs baux ;
  - les codes en attente ;
  - le journal (`executor_events`).

### Occupants (0029)

La fiche `Host` accepte `occupants: [human:…]` : les humains qui ont l'accès
physique à la machine sans l'administrer. Ils entrent dans `H(hôte)` avec le
responsable et les `admins`. La règle de visibilité les vérifie donc au
placement (`canon sync`). Sans `occupants` déclarés, `H(hôte)` reste le
responsable et les admins : seules les personas lisibles par eux partent sur
la machine. Un occupant qui ne résout pas vers un `Member` rend la règle
illisible pour l'hôte, donc refusée (`host-occupant-unresolved`).

### Jamais d'approbation (0012)

Les tables de L110 (migration 0063) ne référencent aucune table d'autorité.
`Principal` ne porte aucun droit d'approbation. Le contrat refuse toutes les
opérations `approvals`, `nonces`, `grants` et `authenticators`.
`tests/test_l110_enrollment.py` le vérifie.

## Dépôt de travail (L113)

L'appareil n'a ni identifiant de forge, ni clone du dépôt. Le travail
passe par le serveur (`mediated_executor/work_repo.py`, monté par
`ameesh serve --work-repos FICHIER [--work-cache DOSSIER]`).

- **Prise du bail.** `GET /work/{agent}/bundle`, avec le jeton d'accès et
  l'enveloppe de bail en en-têtes (`X-Ameesh-Lease-Owner`,
  `X-Ameesh-Lease-Epoch`). Le serveur rend l'archive tar EXACTE du commit
  de départ : la branche `agent/<nom>` si elle existe sur la forge, sinon
  la branche de base du dépôt. L'archive est construite depuis l'arbre
  (modes et liens compris), sans les attributs `export-ignore`. L'appareil
  en fait un dépôt git sous `<AMEESH_EXEC_HOME>/work/<agent>` (chemin
  stable d'un bail à l'autre : dsh lie sa session au dossier). Son
  premier commit est recréé à l'identique des deux côtés (même arbre,
  auteur, date et message fixes) ; le serveur l'annonce
  (`X-Ameesh-Device-Base`) et l'appareil le vérifie.
- **Après chaque tour, et à la fin du bail.** L'appareil envoie le paquet
  git de ses commits depuis le dernier envoi (`POST`, `X-Ameesh-Base`,
  64 Mio au plus). Le serveur rejoue chaque commit sur son historique :
  même arbre, même auteur, même message, le committer est l'exécuteur.
  Il pousse ensuite `agent/<nom>` avec ses propres identifiants, en avance
  rapide seulement (`--force-with-lease`). Il rend
  `ameesh-exec-bundle/1` : `{branch, commit, device_head, commits}`.
  Après la préparation Git, le serveur recontrôle le bail et la révocation
  sous verrous de lignes (exécuteur, puis agent), conservés pendant la
  publication et l'enregistrement du reçu. La vie du bail est évaluée avec
  l'horloge de la base dans une seconde instruction, après acquisition du
  verrou de l'agent (une attente peut dépasser son échéance). Le cache garde
  les **32 derniers reçus** du bail et leurs correspondances de base et de
  tête (**64 mappings au plus**), sans conserver les commits intermédiaires.
  Dans cette fenêtre, une réponse perdue est rejouée sans nouvelle poussée ;
  un envoi suivant reprend depuis sa base non acquittée sans dupliquer le
  préfixe publié. Une base purgée rend 409 `idempotency_mismatch`, jamais un
  rejeu silencieux de l'ancien historique.
- **Fin du bail.** Le travail non commité est commité, envoyé, puis le
  dossier est effacé. Un bail perdu efface aussi le dossier, sans envoi.

Refus : bail mort ou d'un autre exécuteur (403 `forbidden_scope`), base
inconnue (409 `idempotency_mismatch`), commit de fusion ou sous-module
(400 `bad_args`). Sans dépôt monté, la route rend 404 : l'exécuteur
travaille alors dans un dossier vide.

`--work-repos` :

```json
{"agents": {"inge-front": {"repo": "/srv/git/site.git", "base": "main"}},
 "default": {"repo": "git@forge.example:org/site.git", "base": "main"}}
```

## Essai de bout en bout (L115)

`scripts/path-b-trial/trial.py`, lancé en root sur une machine de tests
dotée de Docker (aucun secret), monte tout sur la même machine :

- un Postgres jetable (`scripts/pg-up.sh`, nom et port propres à l'essai) ;
- un canon d'essai (hôte volatil `banc`, agent `ouvrier` sur dsh) et une
  « forge » locale (dépôt nu) pour le dépôt de travail ;
- un faux fournisseur DeepSeek compatible Anthropic Messages
  (`fake_provider.py`) ;
- `ameesh serve --exec-only` en TLS sur la passerelle Docker : API,
  identité L110, relais L111, dépôt de travail L113 ;
- l'exécuteur dans un conteneur qui imite la VM Compute
  (`scripts/path-b-trial/Containerfile`) : volume `/var/lib/ameesh-exec`,
  porte `/run/ameesh-gate`, code dans `/run/ameesh-enroll/code`, point
  d'entrée `ameesh-executor` de l'image, vrai `dsh` installé par npm
  (`--dsh faux` : le faux harnais du banc).

Résultat du 2026-10-10 (dsh 0.2.0-rc.2, 8 vCPU) : les sept étapes passent.

| Étape | Résultat |
|---|---|
| 1. enrôlement | OK en 2,2 s ; le code n'est pas écrit sur le volume |
| 2. tour d'agent (vrai dsh, par le relais) | OK, 4,0 s du courrier au tour fini |
| 3. remise du courrier | OK en 2,2 s |
| 4. coût | OK : 2 lignes `source=relay` (qui comptent), 1 ligne `source=device` (hors plafond) |
| 5. `draining` | OK : bail rendu en 1,0 s, `drained: true`, dossier effacé |
| 6. `available` et reprise | OK : nouveau bail, tour en 4,4 s |
| 7. révocation | OK : sortie 6 en 9,4 s |

Appels HTTP au serveur pendant un tour (du courrier au tour fini, sondage
de secours à 2 s compris) : 43 au premier tour (39 `op`, 1 archive du
dépôt, 1 jeton de session, 2 requêtes de modèle), 39 au second. Aller-retour
`GET /health` depuis le conteneur : 2,9 ms en médiane.

L'essai a trouvé et fait corriger :

- `operations.assigned_open_lots` manquait au contrat (lot du tour) ;
- le profil dsh `agent` n'existait pas dans l'image ;
- `.dockerignore` excluait le point d'entrée de l'image ;
- un dossier de travail par epoch empêchait dsh de reprendre sa session ;
- un courrier envoyé depuis le serveur déplaçait l'agent hors de son hôte ;
- la contre-pression de disque (L31, 2 Gio) retient les tours sans le dire
  dans le journal de l'exécuteur (L31b, sur `main`, le montre).

Reste à faire pour un essai sur une vraie machine Windows ou Mac :

- la VM Compute réelle (Hyper-V, Virtualization.framework) et son lanceur :
  montage du volume, de la porte et du code, `TimeoutStopSec` de 100 s,
  relance selon le code de sortie ;
- un serveur du mesh joignable en HTTPS par un vrai certificat, et l'egress
  limité à lui (nftables ou mandataire `HTTPS_PROXY`) ; `dsh` derrière un
  mandataire demande `NODE_USE_ENV_PROXY=1`, non vérifié ;
- la porte écrite par le vrai runner Compute (inactivité réelle de
  l'utilisateur), et l'attestation de la clé d'appareil Nexlink ;
- la vraie clé DeepSeek côté serveur (le relais n'a vu qu'un faux
  fournisseur) et un dépôt de forge réel, avec les identifiants du serveur ;
- l'image signée (`deploy/executor-image`, dsh épinglé par empreinte), et
  sa taille (1,3 Go avec dsh par npm) ;
- le hook `agent-mail` de dsh : l'essai n'a fait aucun appel `session/op`.


## Agent name aliases (#423, L243b step 1)

The compatible `agents.resolve_name(name, operation="lookup")` operation is
served on `/op` and `/session/op`. It returns only the primary spelling (or the
unchanged unknown name), with a server-side alias audit. It grants no access.
The dispatcher resolves named agents and lease envelopes before checking scope
and fencing; executor allowlists can use aliases. The agent's name, owner,
epoch and host still have to satisfy the same authority checks. See
[Agent aliases](AGENT-ALIASES.md) for collisions, signed mail and the deferred
renaming/rollback migration.

### Contrat 1.11 : refus de lancement diagnostiqué (#5856)

`leases.begin_turn_diagnosed(name, owner, epoch, status_text)` conserve les
portées et le fencing de `leases.begin_turn`. Son résultat est `started`,
`lease_lost`, `lease_expired`, `missing`, `handoff_fenced`, `operator_paused`,
`stopped` ou `host_closed`. Le diagnostic est lu sous le verrou de l'agent,
conservé jusqu'à l'écriture du début de tour ; l'échéance et la porte hôte
sont contrôlées à nouveau dans cette écriture. Un refus par le fencing de
l'enveloppe renvoie `lease_lost`. L'opération booléenne existante est conservée.

Le runner restitue la consigne avant de rendre le bail pour une porte hôte
fermée ; une perte de bail arrête le worker et les autres refus attendent
avec une reprise exponentielle bornée.

### Contrat 1.12 : attribution d'appelant des tours hors lot (#6005)

Deux paramètres facultatifs portent l'attribution d'appelant d'un tour hors
lot (`manaty/ameesh#4592`), un petit objet JSON à clés allow-listées et borné :

- `pending_spend.put(..., attribution=None)` : le marqueur comptable la
  conserve, donc la ligne écrite par la réparation d'un tour interrompu — par
  le même exécuteur ou un autre — porte la même attribution ;
- `turn_costs.insert(..., attribution=None)` : la ligne du grand livre la
  reçoit, à côté de `work_item_id`.

L'attribution est une **donnée**, jamais une admission, un budget ou une
autorisation. Elle est bornée et validée côté appelant (`ameesh
cost_attribution`) ; un serveur d'avant la 1.12 qui répond `bad_args` sur le
paramètre inconnu est réessayé sans elle (le tour reste compté, l'attribution
est perdue et journalisée). Un client 1.11 omet simplement les deux
paramètres. Les lignes antérieures restent sans attribution.

L'opération n'ajoute aucune ligne à la table du contrat : le rapport
`ameesh cost attribution` lit `turn_costs.ledger` (déjà refusé à l'appareil)
et regroupe côté mesh.

### Contrat 1.13 : prises d'hôte lues par un runner médié (#7799)

La vidange d'un hôte où des agents sont placés ne converge vers `idle-drained`
que si les runners au repos rendent leur bail. Un runner classique lit le
prédicat de `begin_turn` (`ameesh_agent_claims_open`) sur sa connexion ; un
exécuteur médié n'a pas cette lecture locale. Le contrat 1.13 admet donc une
lecture, `host_lifecycle.claims_open(host, agent)` :

- lecture (`write: false`, route `op`), portées `A` et `H` : l'agent est borné
  aux agents admis sur l'hôte de l'exécuteur, et l'hôte est forcé à celui de
  l'enrôlement (`executor_host`) ; la réponse est un booléen, sans donnée
  d'autrui ;
- c'est la même fonction serveur que `begin_turn`, donc le même verdict :
  faux sur un hôte `draining`/`lost`, sur un retour `returning` prises
  fermées, ou sous un verrou de release vivant (sauf la sonde nommée du
  verrou) ;
- entre deux tours, un worker médié au repos qui lit `false` rend son bail
  comme un runner classique et le reprend à la réouverture des prises. Un
  tour en cours n'est jamais interrompu.

Déploiement : serveur d'abord (il doit servir l'opération), exécuteurs
ensuite. Un ancien serveur répond `404 op_not_allowed` ; le client lève
`NotSupportedRemotely`, ne conclut pas et conserve le bail (comportement
d'avant #7799, journalisé une fois). Un client d'avant 1.13 ignore
simplement l'opération.

### Contrat 1.15 : courrier du jour et actifs avant le stock (#8112)

`mailbox.unread` est borné à 200 lignes et n'a pas de décalage. Un stock de
passifs anciens (copies, accusés, comptes rendus) remplit donc la page et
cache le courrier du jour lié à un lot comme un message actif plus récent ;
c'était le critère 2 de #8040, tenu sur Postgres par
`mailbox.unread_priority` mais pas sur un exécuteur médié, où le client
relisait la page admise avant de filtrer.

Le contrat 1.15 admet `mailbox.unread_priority(recipient, limit, since)` :
même lecture que Postgres, filtrée dans la requête du serveur, du plus ancien
au plus récent. Deux familles : le courrier du jour (`created_at >= since`,
epoch calculé une fois par tour) lié à un lot (`work_item_id` non vide), et le
courrier actif (négation du prédicat passif). `limit` est borné à 200 ; la
ligne est servie par les routes `op` et `session/op` (`session: true`), avec
les mêmes règles de portée que `mailbox.unread_human`.

Déploiement : serveur d'abord (il doit servir l'opération), exécuteurs
ensuite. Un ancien serveur répond `404 op_not_allowed` ; le client lève
`NotSupportedRemotely` et retombe sur l'ancienne lecture de la page `unread`
filtrée sur l'appareil — le tour n'est pas tué, mais un stock de plus de 200
passifs continue de retarder le courrier du jour jusqu'au déploiement du
serveur. Un client d'avant 1.15 ignore simplement l'opération.

### Contrat 1.16 : date réelle de remise du réveil (#8235)

Le suivi d'un agent de conversation (`chat-*`) se juge sur ce que l'assigné a
écrit **après** la remise de son réveil : `follow_up_watch` compte les notes
depuis la ligne `wake: scheduled wake delivered`. Cette ligne était datée de
la consommation, jusqu'à un pas de veille après l'écriture dans le pty ; une
note écrite dans l'intervalle était donc ignorée et `delivered_without_note`
se levait à tort. La dater du bail `wake_claim_at` ne convient pas non plus :
le bail précède la remise et il est renouvelé entre-temps.

Le contrat 1.16 ajoute à `lot_sessions.consume_wake` le paramètre facultatif
`served_at` (epoch, nombre ou `null`) : c'est l'instant mural où la veille a
écrit la ligne du réveil dans le pty, capturé après l'écriture. La ligne de
journal est datée de cet instant ; sans lui (exécuteur, appel direct), elle
reste datée de la consommation. Aucun autre changement d'opération.

Déploiement : serveur d'abord. Un ancien client omet `served_at` et garde le
comportement d'avant ; un ancien serveur refuse l'argument facultatif s'il
est envoyé, mais seule la veille locale du serveur le renseigne — les
exécuteurs distants ne l'utilisent pas et n'ont rien à déployer.

### Contrat 1.17 : palier de service du tour dans le grand livre (#8296)

Le grand livre prixait un tour par modèle seulement ; le mode rapide Codex
(`service_tier=fast`) est facturé deux fois le tarif Standard, et la prime
n'atteignait ni `turn_costs.usd`, ni le plafond, ni les vues par agent.

Le contrat 1.17 ajoute à `turn_costs.insert` le paramètre facultatif
`service_tier` (chaîne ou `null`) : le palier effectif du tour (`fast`,
`default`, …), `null` quand il est inconnu. Le coût du tour reste calculé par
l'exécuteur ; le serveur se contente d'inscrire le palier à côté, pour les
lectures budget et l'audit. Aucun autre changement d'opération.

Déploiement : sans ordre imposé. Un ancien client omet `service_tier` et le
serveur écrit `null` ; un ancien serveur refuse le paramètre inconnu
(`bad_args`) et le client réessaie sans lui — le coût du tour reste compté,
seul le palier est perdu et journalisé.

### Bail des sièges plan médiés

La politique du relais médié accepte `seat_ttl_seconds` (entier de 3 à
3600, défaut 600) pour chaque mesh. Cette valeur est liée à l'empreinte de
politique et figée dans le grant. Le relais réserve un siège jusqu'à ce délai
sans activité, renouvelle le bail pendant les réponses et ferme la connexion
amont s'il ne peut plus le renouveler. Après expiration, il choisit à nouveau
sous verrou ; si aucun siège n'est disponible, le repli Responses vers l'API
exige une autorisation explicite dans la politique. Sinon, le relais renvoie
`503 seat_unavailable` avec `Retry-After`. Le palier servi est enregistré
sur le grant et dans la mesure d'usage.

### Contrat 1.18 : fenêtre de sonde d'un retour lisible par le runner médié (#8552)

Pendant un retour `returning` prises fermées, l'adaptateur VM nomme une sonde
(`return_probe`, 0552) et ne dépose que son nonce de santé. Le runner de la
sonde doit ne remettre que ce courrier et ne tenir aucun autre tour avant
`VM-PROBE-ACK` ; un runner du mesh le lit par `host_lifecycle.return_probe`.
Un runner médié ne pouvait pas lire cette colonne (hors contrat) : il
choisissait le courrier ordinaire, la garde de réservation le refusait, et il
pouvait ne jamais sélectionner le nonce avant `health_deadline`.

Le contrat 1.18 ajoute `host_lifecycle.return_probe` (lecture, portée `H`,
hôte forcé à celui de l'exécuteur) : rend le nom de la sonde seulement tant
que `mode='returning'` et `claims_open` faux, `null` sinon. Aucun autre
changement d'opération ; la garde de réservation du serveur
(`mailbox.reserve`) reste en second rideau.

Déploiement : serveur d'abord. Un ancien serveur refuse l'opération
(`op_not_allowed`, `NotSupportedRemotely`) : le runner ne conclut pas, le cas
est journalisé une fois, et la garde de réservation retient le courrier
ordinaire. Un ancien client ne lit pas l'opération et garde le comportement
d'avant.

### Contrat 1.19 : lecture exacte du courrier de sonde (#8552)

Le contrat 1.18 rendait la fenêtre lisible, mais le courrier de sonde restait
lu par la page active (`mailbox.unread_priority`, 200 premiers messages par
id) filtrée localement. Un stock de 200 courriers actifs antérieurs masquait
le nonce : le runner ne réservait rien, ne progressait pas, et le retour
expirait avant `health_deadline`.

Le contrat 1.19 ajoute `mailbox.unread_probe` (lecture, portée `A`, `limit` et
`since` comme `unread_priority`) : le serveur rend EXACTEMENT les non-lus
porteurs de `payload.vm_probe`, sans borne de page. Aucun autre changement
d'opération ; `mailbox.unread_priority` reste la lecture de repli.

Déploiement : serveur d'abord. Un ancien serveur refuse l'opération
(`op_not_allowed`, `NotSupportedRemotely`) : le client retombe sur la page
active filtrée, comme avant 1.19. Un ancien client ne l'appelle pas.

### Contrat 1.20 : relevé courant daté de l'instant jugé (#9712)

`hosts.current` rendait le dernier relevé de chaque hôte sans borne haute :
lors d'une évaluation historique, ou avec une horloge de base en avance, un
relevé postérieur à l'instant jugé devenait le relevé courant. `host_verdicts`
en tirait le verdict de pression et `host_underused` le croyait frais : un
relevé futur sous pression écartait un hôte réellement à vide, un relevé futur
relâché effaçait une pression réelle.

Le contrat 1.20 ajoute `now` facultatif (keyword, epoch ; l'heure de la base
par défaut) à `hosts.current` : le relevé courant est le dernier à ou avant
`now`, un relevé exactement à `now` reste courant, et un hôte sans relevé
avant `now` est absent. Aucun autre changement d'opération.

Déploiement : serveur d'abord par prudence. Un ancien serveur refuse `now`
(`bad_args`) ; les appelants médiés existants ne le passent pas, et le défaut
garde le comportement d'avant (borne à l'heure de la base).
