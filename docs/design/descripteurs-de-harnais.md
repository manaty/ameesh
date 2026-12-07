# Descripteurs de harnais (L16, R22)

Un **harnais** n'est plus une entrée d'une liste codée en dur : c'est un
**descripteur** JSON, au format du manifeste `agent.json` du registre ACP,
étendu par un espace de clés `ameesh` pour ce que l'ACP ne décrit pas.

* Décision : [0021 — catalogue des harnais](decisions/0021-catalogue-des-harnais.md),
  [0007 — standards](decisions/0007-standards-des-harnais.md).
* Étude : [standards des harnais](etudes/standards-des-harnais.md).
* Commandes : `ameesh harness list|show|check` ; validation par
  `ameesh canon check` pour les harnais cités par le canon.

## Où vivent les descripteurs

| Source | Emplacement | Remarque |
|---|---|---|
| **paquet** | `ameesh/harness_descriptors/*.json` (`claude`, `codex`, `deepseek`) | livrés avec le code, jamais absents |
| **hôte** | `$AMEESH_HARNESSES_DIR` (alias `AGENT_MESH_HARNESSES_DIR`), sinon `~/.config/ameesh/harnesses/` | épinglage local ; `*.json` ou la disposition du registre `<id>/agent.json` |

Pour un même `id`, **l'hôte prime** sur le paquet : `harness list` et
`canon check` le signalent (`harness-host-overrides`).

Le dossier de l'hôte est un **point de chaîne d'approvisionnement** (décision
0021) : il doit appartenir à l'utilisateur de l'exécuteur, être privé (0700) et
ne pas être atteint par un lien (le dossier lui-même, un sous-dossier ou un
fichier). La racine est ouverte **composant par composant depuis la racine du
système**, sans suivre aucun lien (`O_NOFOLLOW`) : **ses ancêtres** aussi sont
donc protégés, et un lien nulle part dans son chemin fait échouer la lecture.
Chaque descripteur est ensuite ouvert en `O_NOFOLLOW` composant par composant
(`dir_fd`), et ses attributs (type, propriétaire, modes) sont vérifiés par
`fstat` **sur le descripteur effectivement acquis**, jamais par un `stat`
préalable qui pourrait porter sur un autre objet. Le dernier composant est
ouvert en `O_NONBLOCK` : un type non régulier (FIFO, périphérique) est refusé
**sans attendre un écrivain**, et seul un fichier régulier est repassé en
bloquant pour la lecture. Les octets lus **une seule fois** sont à la fois
empreintés (SHA-256) et analysés, et toute modification entre la construction
de la commande et le lancement du pont ACP est refusée (l'empreinte est
épinglée par `--descriptor-sha256`). Un dossier ou un fichier non conforme est
**ignoré**, avec un diagnostic (`harness-host-insecure`) remonté par
`harness list` et `canon check`. Chaque descripteur chargé est journalisé avec
sa provenance et son empreinte SHA-256 (`AgentWorker`, et le pont ACP). La
signature et l'installation à version épinglée restent le lot L17.

## Plafond des sorties Codex

Le descripteur Codex du paquet passe `-c tool_output_token_limit=1700` aux
commandes `exec`, `app-server` et interactives, y compris à la reprise d'un
fil. Ce réglage natif remplace la valeur correspondante de `config.toml`
pour le processus lancé, sans réécrire le `CODEX_HOME` du compte. Les
descripteurs d'hôte restent prioritaires : leur commande doit porter le même
réglage pour bénéficier du plafond.

Source : décision owner #221839 b, signée le 16/11/2026 (approbation #372,
lot #7569). Le seuil rapproche la sortie textuelle des 8 192 caractères de
DeepSeek : Codex 0.159.3 estime quatre octets par jeton et ajoute 20 % pour
la sérialisation, soit environ 8 160 octets pour 1 700 jetons, hors marqueurs.
La troncature native conserve le début et la fin et signale la partie
retirée. Une demande de budget supérieur par l'outil reste bornée par le
plafond de l'historique. Les sorties courtes restent intégrales.

La borne concerne les résultats textuels conservés dans l'historique envoyé
au modèle. Les événements et les rollouts Codex peuvent garder la sortie
brute ; les compteurs de sorties du corpus de contexte mesurent ce brut.
Leur part estimée dans le pic de contexte ne mesure donc pas directement
la part effectivement transmise après troncature. Les images et l'audio
suivent les règles natives de Codex.

Référence : [configuration officielle OpenAI](https://developers.openai.com/codex/config-reference),
`tool_output_token_limit`. Aucun autre réglage de harnais n'est modifié.

## Manifeste (premier niveau)

Champs du registre ACP repris tels quels :

| Clé | Requis | Contenu |
|---|---|---|
| `id` | oui | identifiant unique : `^[a-z][a-z0-9-]*$` (c'est le `harness` du canon) |
| `name`, `version`, `schema_version`, `description` | oui | textes non vides |
| `capabilities` | non | méthodes ACP parlées : objet `méthode → booléen`, ou liste |
| `authentication` | non | options d'authentification (`{"methods": [{"id", "type"}]}`) |
| `distribution` | non | `binary` (`<os>-<arch>` → `archive`, `cmd`, `args`, `env`), `npx`, `uvx` |
| `repository`, `license`, `authors`, `icon` | non | métadonnées |
| `ameesh` | oui | espace de clés ci-dessous |

Un document invalide n'est **pas** un harnais connu : il ne peut pas être
réclamé, et `harness check` explique pourquoi. Les clés inconnues et un
`schema_version` majeur différent sont des avertissements, pas des refus.

## Espace `ameesh`

### Pilotage sans interface

| Clé | Contenu |
|---|---|
| `protocol` | `cli` (piloté par descripteur) ou `acp` (pont ACP générique) |
| `binary` | nom (résolu par `AMEESH_<HARNAIS>_BIN`, alias `AGENT_MESH_*`, `AMEESH_BIN_DIR`, puis le PATH) ou chemin |
| `binary_env` | variables de surcharge du binaire, dans l'ordre |
| `launcher` | arguments du **lanceur**, avant les options (ex. `--profile agent`) |
| `command` | arguments de l'application (ex. `--json`), après les options |
| `interactive` | arguments d'`ameesh attach` ; `null` = attachement refusé (défaut en ACP) |
| `interactive_permission` | L223: permission mode of the interactive session, `{"flag": ["--permission-mode", "{mode}"], "default": "auto", "env": ["AMEESH_CLAUDE_PERMISSION_MODE"], "fallback": "acceptEdits", "choices": [...], "explicit_only": ["bypassPermissions"]}`; L685: or `{"modes": {"bypassPermissions": ["--dangerously-bypass-approvals-and-sandbox"]}, "choices": [...], "explicit_only": [...]}` when the flag carries no `{mode}` (fixed arguments, no `--help` probe); inserted after `interactive`; `choices` = allowlist (a mode outside it is ignored), `explicit_only` = modes only the agent setting may set (never `default` nor `fallback`: validation error); fallback when the option's `choices:` block in the binary's help does not list the mode, or the help is unreadable; without a `{mode}` template every `choices` entry and default must be delivered by `modes` — an empty (or absent) table delivers nothing and is refused, not silently normalized to `{}`; absent = no mode passed |
| `session` | reprise hors ACP : `{"flag": ["--resume"]}` (inséré juste avant le texte) |
| `stream` | lecteur de flux : `claude-stream-json`, `codex-json`, `dsh-json`, `acp-json`, `text` |
| `env` | variables posées au lancement du harnais (`cli`) ou de l'agent (`acp`) |

Ordre de la ligne de commande (`cli`) :

```
<binaire> <launcher> <options model/effort/tier> <command> <session.flag session> <texte>
```

Cet ordre n'est pas cosmétique : `--patch` de DeepSeek est une option du
**lanceur** et doit précéder `--json`. Un réglage livré par fichier
(`model.file.template`) écrit le fichier au chemin `{path}` fourni par
l'exécuteur, puis insère son drapeau (`--patch {path}`) à la place des options.

| Clé | Contenu |
|---|---|
| `model`, `effort`, `tier` | `{"flag": ["--model", "{model}"], "default": "…"}` ou `{"file": {"template": "…{model}…{effort}…"}, "flag": ["--patch", "{path}"]}` ; placeholders `{model}`, `{effort}`, `{tier}`, `{path}`, `{id}` |

Un seul des trois réglages peut être livré par fichier.

### Hooks, jauges et coût, comptes, ACP

| Clé | Contenu |
|---|---|
| `hooks` | déclaratif (généré en L17) : ex. `{"mail": {"command": ["agent-mail", "hook", "claude"], "events": [...]}}` |
| `cost` | `{"source": "stream"\|"api"\|"none", "gauges": "transcript"\|"sessions"\|"balance"\|"none", "paid_per_token": bool}` — `paid_per_token` alimente le plafond horaire de 0019 §2 |
| `permissions` | politique de permission ACP : `{"default": "deny"\|"allow", "allow_kinds": [...], "deny_kinds": [...]}` (kinds ACP : `read`, `edit`, `delete`, `move`, `search`, `execute`, `think`, `fetch`, `switch_mode`, `other`) |
| `acp` | `{"auth_method": "…", "config": {"model": "…", "effort": "…", "tier": "…"}}` : méthode d'authentification et identifiants d'options de configuration |
| `accounts` | comptes multiples (L30, L65) : `{"config_env", "default_home", "session_store", "credentials", "keychain_service", "key_env"}` — `keychain_service` nomme le service du trousseau macOS (Claude Code) |
| `install` | note déclarative d'installation (la distribution signée est L17) |
| `resident` | L75, resident mode (decision 0035): see [Resident mode](#resident-mode-l75) |
| `refusal` | #5529 : contrat de **preuve positive de refus avant tout appel fournisseur**, `{"schema": "ameesh-refusal/1", "exit_code": 86}` ; voir [Preuve de refus](#preuve-de-refus-refusal-5529) |

### Preuve de refus (`refusal`, #5529)

Un tour dont le harnais sort non-zéro sans ligne de flux ni usage ne prouve
pas l'absence d'appel fournisseur : un wrapper configurable a pu envoyer une
requête facturée puis échouer en silence. La réservation du compte reste donc
`kept` (issue #4065, mécanisme 2 ; B cx1 sur #5503).

Le contrat `ameesh-refusal/1` est **opt-in** : le descripteur de la famille
déclare `ameesh.refusal`. Avant le lancement du tour, l'exécuteur crée un
squelette privé (0600) dans l'état de l'agent — `schema`, `harness`, `token`
du tour et `turn_id` — et pose son chemin dans `AMEESH_REFUSAL_FILE` (le jeton
n'est jamais dans l'environnement : une variable en `*_TOKEN` est filtrée).

Un harnais, ou le wrapper qui le mène, qui refuse le tour **avant** toute
requête fournisseur écrit la preuve dans ce fichier puis sort avec le code
réservé :

```sh
ameesh refusal emit --reason "policy: only mail turns are accepted"
exit 86
```

La CLI valide le squelette du tour et remplace le fichier atomiquement (aucune
base, aucun appel fournisseur). L'exécuteur ne libère la réservation que si
**toutes** les conditions tiennent : descripteur qualifié (l'une des trois
familles, son propre flux — `claude-stream-json`, `codex-json`, `dsh-json` —,
bloc `refusal` valide), sortie propre au code réservé, aucune ligne de flux ni
usage, tour non interrompu (ni signal, ni bail perdu, ni préemption, ni
clôture, ni redémarrage), document intact pour ce tour (fichier régulier lu
sans blocage, jeton ASCII, schéma, harnais, `turn_id`, motif d'une ligne). Il
la clôt alors en `released` (0 $ pour la journée, ligne de grand livre à 0) ;
tout écart la laisse `kept`.

Un descripteur d'hôte qui configure une commande `stream = "text"` n'est
**pas** qualifié, même s'il déclare `refusal` et imprime un marqueur : la
preuve d'une commande non qualifiée est ignorée. Les trois descripteurs livrés
(`claude`, `codex`, `deepseek`) déclarent le contrat ; un wrapper de la
famille l'implémente quand il sait refuser avant tout appel (c'est le cas du
document-agent de Contoso, qui refuse un tour sans courrier documentaire).

### Protocole `acp`

L'adaptateur ACP est **générique** : il n'y a rien à coder pour un agent qui
parle ACP, seulement un descripteur.

`ameesh.adapter_for(<id>).command()` lance le pont
`python -m ameesh.acp run --descriptor <fichier> --agent <binaire> …` dans le
groupe de processus de l'agent, avec la consigne en dernier argument. Le pont :

1. lance l'agent (`<binaire> <launcher> <command>`) et parle JSON-RPC 2.0 sur
   stdio, un objet par ligne (transport ACP stdio) ;
2. `initialize` (version 1, `clientCapabilities.fs` en lecture/écriture,
   `clientInfo`) ; `authenticate` si `ameesh.acp.auth_method` est déclaré ;
3. reprend la session par `session/resume` si l'agent annonce
   `sessionCapabilities.resume`, sinon par `session/load` s'il annonce
   `loadSession` (le rejeu n'est pas affiché) ; sinon `session/new` — l'exécuteur
   a alors mis le résumé de reprise (L11, 0018) dans la consigne ;
4. applique `model`, `effort`, `tier` par `session/set_config_option` quand
   l'agent expose une option (`ameesh.acp.config`, sinon la catégorie `model`,
   `thought_level` ou `model_config`) ; au mieux, sans faire échouer le tour ;
5. `session/prompt` puis lit les `session/update` jusqu'à la réponse
   (`stopReason`) ;
6. à SIGTERM/SIGINT : répond `cancelled` aux permissions en attente, envoie
   `session/cancel`, attend `--cancel-grace` (2 s, sous le SIGKILL de
   l'exécuteur), puis tue l'agent (SIGTERM, puis SIGKILL).

**Permissions** : toute `session/request_permission` non couverte par
`ameesh.permissions` est **refusée par défaut** (`reject_once` si l'agent le
propose, sinon l'issue `cancelled`) et journalisée. Aucun accès n'est accordé
par omission.

**Méthodes client** : `fs/read_text_file` et `fs/write_text_file` sont rendues
dans le **dossier de travail du tour** uniquement. Ce dossier est ouvert **une
fois au début du tour**, composant par composant depuis la racine du système,
sans suivre aucun lien : son descripteur est **épinglé pour tout le tour** et
n'est jamais rouvert par son nom, donc remplacer le chemin après l'acquisition
ne déplace pas la frontière. Chaque opération part de ce descripteur et ouvre
chaque composant par `dir_fd` + `O_NOFOLLOW` — aucun `realpath` suivi d'une
ouverture par nom, la course entre contrôle et ouverture est impossible. Un
chemin contenant un composant `..` est refusé **avant** toute normalisation, et
**tout** lien est refusé, même un lien vers l'intérieur ; chaque refus est
journalisé. `terminal/*` et `elicitation/*` ne sont pas rendues : la réponse est
une erreur JSON-RPC, et une méthode client inattendue met fin au tour en erreur.

**Robustesse** : l'enveloppe JSON-RPC est validée (types d'`id`, `method`,
`params`, `result`/`error`), et **toute** exception du fil de lecture est
enregistrée comme panne fatale, qui débloque la requête en vol et conclut le
tour en erreur : un message illisible, trop grand (4 Mio), un `id` non
conforme, une réponse à une requête inconnue ou une notification inattendue ne
laissent jamais le tour attendre le délai. Délais : `--init-timeout` (120 s)
pour l'initialisation et la session, `--idle-timeout` (1800 s) sans aucun
message de l'agent pendant un tour, `--timeout` (aucun) pour le tour entier.

### Correspondance `session/update` → événements JSONL

Le pont écrit un objet JSON par ligne, que `adapters.AcpStream` relit pour
l'exécuteur (`events.jsonl`) :

| Événement du pont | Source ACP | Effet pour l'exécuteur |
|---|---|---|
| `{"type":"session","sessionId":…,"resumed":"resume"\|"load"}` | `session/*` | session du tour (reprise ou neuve) |
| `{"type":"text","text":…}` | `agent_message_chunk` | affiché, accumulé dans le texte final |
| `{"type":"thought","text":…}` | `agent_thought_chunk` | affiché (réflexion) |
| `{"type":"tool","title","kind","status"}` | `tool_call`, `tool_call_update` | affiché |
| `{"type":"permission","decision","reason"}` | `session/request_permission` | affiché et journalisé |
| `{"type":"usage","usage":…,"costUsd":…}` | `usage_update` | jauges de session |
| `{"type":"final","stopReason","text","usage","costUsd"}` | réponse `session/prompt` | fin du tour, coût du tour |
| `{"type":"error","message":…}` | panne ou `stopReason` inattendu | tour en échec |

Le coût ACP est **cumulé** sur la session : le pont rend la différence entre le
premier et le dernier relevé du tour (le dernier seul s'il n'y en a qu'un). Les
jetons de contexte (`used`) sont rendus au plus haut du tour dans un événement
`status`/`step_end` — celui que lit le grand livre des harnais hors
Claude/Codex (0019 §3) : un harnais ACP déclaré `cost.paid_per_token` alimente
donc le plafond horaire. Les jauges se lisent par la source déclarée
(`transcript` et `sessions` sont les lecteurs connus ; `balance` renvoie au
relevé de solde de L26).

### Resident mode (L75)

A resident agent (decision 0035) keeps **one** harness process open between
turns. The `ameesh.resident` block says how; without it, the agent stays at
one turn per event. The drivers are in `src/ameesh/resident.py`; the runner
that uses them (lease, heartbeat, sleep, restart) is L76.

| Key | Content |
|---|---|
| `protocol` | `claude-stream-json`, `codex-app-server` or `acp` (an ACP harness is resident in ACP only) |
| `launcher` | launcher arguments of the resident process; absent: the descriptor's `launcher` |
| `command` | application arguments; required for `claude-stream-json` and `codex-app-server`; absent in `acp`: the descriptor's `command` for an ACP harness, none for a command-line harness |
| `new_session` | `claude-stream-json`: flag that names a new session (`["--session-id"]`), so that the session id is known before the first turn |
| `thread` | `codex-app-server`: fixed parameters of `thread/start` and `thread/resume` (`approvalPolicy`, `sandbox`) |
| `min_version` | pinned minimum version of the binary (`2.1.286`, `0.2.0-rc.2`); below it, or if the version cannot be read, the agent stays at one turn per event (`resident.availability`); absent: warning `harness-resident-unpinned` |

A command-line harness resident in ACP (dsh) declares its ACP `launcher` or
`command` (`["--profile", "acp"]`). Pinned in the package (tests of
2026-10-12): Claude Code 2.1.286, Codex CLI 0.159.3, dsh 0.2.0-rc.2.

Driver interface (`resident.driver_for(adapter, cwd=…, session=…, model=…,
effort=…, tier=…, on_event=…)`):

| Call | Claude stream-json | Codex app-server | ACP |
|---|---|---|---|
| `start()` | `--session-id` (new) or `--resume`; handshake `control_request` `initialize` | `initialize`, `initialized`, `thread/start` or `thread/resume` (`excludeTurns`) | `initialize`, `session/new`, `session/resume` or `session/load`, settings |
| `send(text)` | `user` line with a `uuid` | `turn/start` (`effort`) | `session/prompt` |
| `steer(text)` | `user` line written at once: read at the next safe point | `turn/steer` (`expectedTurnId`); refused: a new `turn/start` after the end of the turn | `session/cancel`, then `session/prompt` with the input |
| `interrupt()` | `control_request` `interrupt` | `turn/interrupt` | `session/cancel` |
| end of turn | `result` once every input written has been echoed (`--replay-user-messages`) | `turn/completed` | answer to `session/prompt` |
| `probe(timeout)` | `control_request` `initialize` sent again, bounded; the Claude CLI answers `success` (observed, no model call): any answer proves it alive, silence is the failure | `thread/read` | `session/list` (any answer) |
| usage | `result.usage`; context of the last call; cost = difference of the cumulative `total_cost_usd` | `thread/tokenUsage/updated.last`, `modelContextWindow` | `usage_update` (`used`, `size`, cumulative cost) |

A turn steered one or more times is **one** logical turn: its `TurnResult`
lists every input it served (`inputs`), with `status` `completed`,
`interrupted` or `failed`, the final text, the usage and the cost of the turn.
Only one turn runs at a time (`ResidentBusy`): holding an input until the end
of the turn is the caller's choice (decision 0035 §3).

Nothing is granted from the resident client: a Claude `control_request` from
the harness gets an error, a Codex approval is declined (`decline`, `denied`),
an ACP permission follows `ameesh.permissions` (deny by default) and `fs/*`
stays inside the working directory, as in the ACP bridge. The harness runs in
its own process group (`pgid`); `close()` closes its input, then sends SIGTERM
and SIGKILL to the group.

## Canon

`harness` d'une fiche `Agent` et `policy.harnesses` d'une fiche `Host`
acceptent **tout identifiant de descripteur connu** (paquet + hôte). Un
identifiant non vide inconnu est une **erreur bloquante** de `canon check`
(`agent-harness-unknown`, `host-harness-unknown`) ; un `harness` absent reste un
avertissement (`agent-harness-missing`). Aucun harnais n'est cité en dur dans le
code : la liste des connus vient de `harnesses.known_ids()`.
