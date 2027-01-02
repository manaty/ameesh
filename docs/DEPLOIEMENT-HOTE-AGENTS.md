# Installer, redémarrer et contrôler une VM d’agents

Un hôte d’agents utilise les unités **utilisateur**
`ameesh-runner-agent@<agent>.service`, sous le compte `ameesh`.
Depuis le poste, `deploy/mise-a-jour/vm.sh agents redemarrer` les redémarre
une par une, arrêt prouvé avant chaque démarrage. `agents controler` (ou
`agents verifier`) contrôle les unités et les baux, sans redémarrer personne.
`agents installer [REF]` installe une révision gelée dans le layout du compte
et `agents retour` réinstalle la précédente (#1252).

Depuis #10116, un `ko` de `agents verifier` au préflight de staging porte dans
sa trace la cause nommée par `vm.sh` (`echec_agent` : persona et raison, sinon
dernière étape), bornée et expurgée. Un hôte d’agents dont le retour date de
moins de `STAGING_RETOUR_RECENT_S` (900 s) et dont les prises sont rouvertes
est réessayé, par pas de `STAGING_PREFLIGHT_PAUSE_S` (15 s), dans une échéance
de `STAGING_PREFLIGHT_REESSAI_S` (300 s) : ses exécuteurs peuvent n’être pas
encore relancés, et chaque `verifier` consomme le délai, si bien qu’un
`verifier` lent ne multiplie pas la durée. Aucune reprise en fenêtre non
additive, où `verifier` prouve au contraire l’arrêt des exécuteurs. Le `ko`
persistant le dit (« hôte revenu à HH:MM, exécuteurs pas encore rouverts »),
avec la raison de `vm.sh`. La lecture du retour est `vm.sh agents retour-recent`, qui lit `host_lifecycle` sans rien modifier.
`agents controler` prouve aussi que **chaque exécuteur vivant tourne sur le
venv installé** : le lanceur `ExecStart` est stable (#1969) et résout
`venv-courant` au démarrage, si bien qu'un processus déjà lancé garde l'ancien
venv après une bascule. Le contrôle lit l'`argv[0]` concret du MainPID dans
`/proc/<pid>/cmdline` et le compare au venv vivant ; un écart nomme l'unité et
rend le contrôle rouge. Sans cela, un hôte dont seul le CLI avait changé de
venv passait pour sain (staging du 24/10/2026, #3311).

Le périmètre de `agents redemarrer` et de `agents controler` est unique (#4437).
Les agents du registre que l’hôte mène (mode `execute`, non retirés, non
arrêtés, unité ni désactivée ni masquée) sont redémarrés avec preuve d’arrêt,
puis contrôlés (unité active, bail repris, venv). Toute autre unité
`ameesh-runner-agent@` **active** sur l’hôte — persona arrêtée (#1633), unité
désactivée encore active (résident expérimental), agent retiré ou déplacé,
candidat d’un rôle élu (#4248) — est rechargée sur le nouveau code par arrêt
prouvé puis démarrage, sans drain ni bail exigé, et son venv est prouvé. Une
unité désactivée encore active ne peut donc plus être ignorée au redémarrage
puis rejetée au contrôle (cas `pilot-dryrun-3389` du 29/10/2026). Une unité
désactivée ou masquée **inactive** n’est jamais démarrée ; une unité masquée
encore active est seulement arrêtée, systemd refusant de la démarrer. Le poste
(`poste.sh`) suit déjà le même principe : ce sont ses unités actives qui font
le périmètre, le registre ne décidant que du bail et de l’arrêt.

La liste du registre ne suffit pas : un rôle élu (§11) a un exécuteur sur
chaque hôte candidat, mais le registre ne porte que l’hôte du bail. `agents
redemarrer` et `agents controler` mènent donc aussi toute unité
`ameesh-runner-agent@` **active** sur l’hôte hors de cette liste : arrêt prouvé
puis démarrage, venv prouvé, sans drain ni bail exigé. Sans cela, le candidat
`mesh-design` d'agents-2 est resté 13 h sur l'ancien code, puis a repris le
bail sur ce code (staging du 28/10/2026, #4248).

`agents unites-desactivees` rend, une par ligne, les personas du registre (ni
arrêtées ni retirées) dont l’unité est `disabled` ou `masked` sur l’hôte.
`staging.sh` passe ces noms à la santé du courrier (`--unite-desactivee`) : le
courrier en attente d’un exécuteur volontairement retiré y est un
**avertissement** nommant `ameesh agent retire`, jamais un KO qui fait revenir
l’hôte en arrière (#7785). Une déactivation temporaire (pause budget, essai)
n’est donc pas un échec de staging ; le retrait définitif reste un geste du
registre, et `poste.sh unites-desactivees` suit la même règle sur le poste. Une
unité dont l’état est illisible n’est pas devinée : elle n’est pas listée et la
santé reste stricte pour cette persona.

Dans le fichier privé `$BASCULE_ENV` (par défaut
`~/.config/ameesh/bascule.env`), renseigner la cible SSH **root** et le nom
exact de l’hôte dans le registre :

```sh
AGENTS_SSH=root@adresse-de-la-vm
HOTE_AGENTS=nom-hote-du-registre
```

Le mode agents ne demande ni `VM` ni `PERSONAS_VM`. Il lit `ameesh list
--json` **sur la VM**, avec la configuration de l’utilisateur `ameesh` et le même
`~/.config/ameesh/env` que le runner (DSN et schéma compris), et
sélectionne les agents placés sur `HOTE_AGENTS`, en mode `execute`, non
retirés. Les personas arrêtées sont lues aussi, sans bail : leur unité encore
active est rechargée sur le nouveau code. Il contrôle aussi les unités
manquantes ou inactives des agents menés. Un registre illisible ou une
sélection vide fait échouer la commande. Aucun nom d’agent n’est à maintenir
dans le fichier de paramètres.

```sh
deploy/mise-a-jour/vm.sh agents verifier
deploy/mise-a-jour/vm.sh agents redemarrer
deploy/mise-a-jour/vm.sh agents controler
```

Le redémarrage ferme l’admission de chaque unité par `stop` (SIGTERM) avant
de la démarrer : le tour en cours draine, et le démarrage n’a lieu qu’après
preuve du point sûr (aucun processus, `MainPID=0`). Aucune fenêtre « idle »
n’est attendue : une persona en tour ne bloque plus la mise à jour.

L’attente d’un tour est bornée (#6528) : `ARRET_BORNE` (1800 s) par unité —
la borne que l’exécuteur annonce pour son propre drainage
(`AMEESH_DRAIN_SECONDS`, 1800 s par défaut ; #8513) — et `ARRET_BUDGET`
(0 par défaut : aucun plafond supplémentaire ; une valeur positive plafonne
toute l’étape), et non plus `TimeoutStopSec` (35 min). Le second SIGTERM au
processus principal n’arrive qu’après cette borne ; à 300 s, il tuait un tour
encore en drainage (28/11, deux tours perdus). Passé la borne, l’arrêt est
forcé : le runner arrête son tour et remet sa consigne en attente, puis,
`ARRET_FORCE_BORNE` (60 s) plus tard, SIGKILL au groupe de l’unité. L’état est
relu toutes les `ARRET_SONDE` (2 s). Quand un plafond est posé, le temps des
phases forcées y est décompté (#6536) ; sans plafond, l’étape reste bornée par
le nombre d’unités × (`ARRET_BORNE` + 2 × `ARRET_FORCE_BORNE`). Un hôte qui
pose un `AMEESH_DRAIN_SECONDS` différent doit poser `ARRET_BORNE` au moins à
cette valeur (et garder `TimeoutStopSec` au-dessus).

Si l’unité est déjà en échec avant l’arrêt, `reset-failed` efface cet échec
antérieur avant `stop`. Après l’arrêt, `inactive` prouve le point sûr ; `failed`
(SIGKILL, délai d’arrêt) aussi quand le cgroup de l’unité est vide : l’échec
est alors effacé, et le démarrage n’a lieu que si l’unité redevient `inactive`.
Un échec de la remise à zéro, un processus restant dans le cgroup, un
`cgroup.procs` présent mais illisible (#6536), une unité
encore active après SIGKILL ou un `MainPID` non nul interdit le démarrage.

Quand `DRAIN_ATTENTE` est supérieur à 0 (0 par défaut : désactivé), c’est un
interrupteur, pas un délai : seul l’agent courant, en tour ou au repos
(`idle`, `queued`), reçoit une pause opérateur courte et nommée (drain, #2152)
juste avant son arrêt prouvé. La pause est levée après son démarrage contrôlé.
Aucun agent suivant n’est mis en pause par anticipation (K = 0, #4000) : au
plus un drain du script existe à la fois, y compris pour les rôles élus.
Le SIGTERM laisse finir le tour courant, dans la borne d’arrêt ci-dessus ;
chaque arrêt journalise sa durée. Si une pause reste suivie, le balayage s’arrête
avant de toucher l’agent suivant. La sortie réessaie la levée conditionnelle,
même après un échec d’arrêt, de démarrage ou de SSH, et rapporte les
`DRAINS_NON_LEVES` si le lien reste indisponible.
`--not-after` est recalculé à chaque pose : il borne l’admission de la pause,
sans faire expirer une pause déjà posée. La valeur ne mesure plus une attente d’un
créneau « idle » ; aucune fenêtre « idle » n’est attendue. Le mesh journalise
la pose et la levée (`operator_pause_events`) ; une pause déjà posée par un
autre acteur n’est ni doublée ni levée, et aucune pause posée par le script ne
survit à sa sortie. La levée est **conditionnelle** : le motif exact de la
pause posée (unique, avec son jeton) est son identité, et `ameesh resume
--operator --expect-reason` ne lève que cette pause-là — la comparaison et la
levée se font dans la même instruction SQL (migration 0458), donc une pause
étrangère posée entre la lecture et la reprise n’est jamais levée. La levée
conditionnelle reste possible si l’agent est passé `externe` pendant le
drain (migration 0459, #2184/N1) : un changement de mode ne rend pas la
pause du drain orpheline ; la pose, elle, reste refusée sur un agent
non-execute. Si la
réponse de la pause se perd (SSH coupé, JSON illisible), le script réconcilie
par l’état réel : motif identique, le drain continue ; sinon il ne redémarre
ni ne lève rien et le dit, en nommant l’agent, le motif exact et la commande
conditionnelle de levée manuelle. Une intention de pose incertaine garde son
motif : une pose de rattrapage le réutilise et un `changed=false` est relu par
l’état réel (motif identique = la nôtre) au lieu d’être classé étranger
(#3120/B2). Sa barrière reste tenue jusqu’à l’échéance même si une pose de
rattrapage est confirmée, pour exclure tout écrivain tardif (#3120/B3). Pose
et levée sont des gestes d’opérateur :
le CLI local refuse une session liée à un agent (`bad_actor`), donc `vm.sh`
doit être lancé hors session d’agent ; l’acteur d’audit consigné est
l’opérateur du poste (`--human`), jamais le compte `ameesh` de la VM
(#2184/N6). Si la pose est refusée, une persona en tour est laissée en
l’état sans redémarrage et les autres agents du balayage continuent ; une
persona au repos, qui n’a pas besoin du drain, redémarre sans lui (arrêt
prouvé) et le script le dit (#3120/B1) ; un échec de levée est consigné,
retenté à la sortie, et le code de retour le signale
(#2184/N2) ; le verdict « NON levé » n’est écrit qu’après la dernière
tentative (#2198/N3). Un CLI de
cible antérieur à #2152 (sans `--expect-reason`) ou à #2184/R3 (sans
`--not-after`) n’est jamais utilisé pour
drainer : le script arrête l’agent sans drain plutôt que de laisser une pause
orpheline. La pose porte une échéance absolue (`--not-after`) comparée par
la base sous le verrou de ligne : une commande distante retardée est refusée
(`refusal=not_after`). Pour une pose incertaine, le script attend l’échéance,
la borne d’instruction (`DRAIN_BORNE_INSTRUCTION`, 30 s) et la dérive
d’horloge (`DRAIN_DERIVE`, 5 s) avant de relire l’état et de reprendre. Les
appels de drain sont bornés (`DRAIN_APPEL_DELAI`, 60 s), transport SSH
compris, et couverts par un keepalive (#2184/N3) ; leur borne locale vaut
`DRAIN_APPEL_DELAI + DRAIN_MARGE_LOCALE` (20 s), pour que le `timeout`
distant rende son code avant que le client ne tue le groupe (#2198/N2). Les
lectures (`list`, `show`, `--help`) ont leur propre borne, plus courte
(`DRAIN_LECTURE_DELAI`, 30 s — #2198/N4). Un signal reçu par le client
(SIGINT/SIGTERM) est transmis au groupe de l’enfant, lancé dans sa propre
session, qui n’est donc pas orphelin (#2198/N1). Il relit le placement et
le mode avant chaque redémarrage, y compris en mode serveur (#2198/N5) :
un agent déplacé ou passé en observation est ignoré ; un agent arrêté n’est
pas réactivé (aucun bail, aucun tour — #1131), mais son unité encore active
est rechargée sur le nouveau code (#1633), sans quoi elle servirait la
reprise de l’owner avec la version d’avant le déploiement. Le compte
`ameesh` doit avoir un gestionnaire systemd utilisateur ; le script pose
`HOME`, `XDG_RUNTIME_DIR` et `DBUS_SESSION_BUS_ADDRESS` pour joindre son bus.
Le CLI distant est celui de l’unité :
`/home/ameesh/.local/share/ameesh/venv/bin/ameesh`.
La CLI et la lecture de l’horloge passent par `systemd-run --user --pipe
--wait --quiet`, avec `EnvironmentFile` sur un chemin absolu : `systemd-run
-p` n’étend pas le spécificateur `%h` dans une unité transitoire (#1133), le
shell expanse donc `$HOME` (`/home/ameesh/.config/ameesh/env`). Les fichiers
d’unité `deploy/systemd/*.service` gardent `%h`, résolu dans une unité
installée. Systemd lit ce fichier avec le même parseur que le runner : les
valeurs contenant `$USER`, des guillemets ou `#` restent intactes. Un
fichier absent ou illisible produit une erreur avant toute exécution, sans
configuration de repli.

Une unité active ne suffit pas à prouver la reprise d’un bail. Le contrôle
partagé avec le poste et le serveur (`deploy/mise-a-jour/bail.sh`, #502/#503)
lit le propriétaire attendu dans l’ExecStart de l’unité (`--runner-id`,
formes séparée, `=`, abréviation et dernière occurrence comprises). Sans
cet argument, il utilise le propriétaire par défaut `hôte:MainPID`. Un
ExecStart illisible fait échouer le contrôle avant tout redémarrage.

Si le runner tenait son bail avant le redémarrage, il doit le reprendre à
une époque supérieure, avec le propriétaire attendu et une expiration
future : jusqu’à 24 lectures espacées de 5 secondes. Sans bail préalable,
le redémarrage affiche un WARNING par persona et un décompte final « non
vérifié » ; l’absence de preuve de vie ne bloque pas cette opération.
Le contrôle sans redémarrage exige toujours le bail, le propriétaire
attendu et une époque positive. L’horloge est celle de PostgreSQL, lue via
`db.connect(config.load())` dans le venv distant et l’environnement du
runner ; aucun DSN n’est passé en argument de processus. Un changement
d’hôte pendant le contrôle fait échouer la preuve, sauf pour un rôle élu
repris par un autre hôte candidat à une époque supérieure : c’est la relève
normale du §11, consignée en WARNING (reprise locale non concluante) sans
retour arrière. Une réservation `@restart` écrite par l’exécuteur arrêté
n’y change rien : un hôte encore sur l’ancien code l’ignore et elle expire
en 90 s. L’échec tient si aucun autre hôte candidat ne détient un bail
vivant au moment du contrôle. Une persona dont l’unité est désactivée
(`UnitFileState=disabled` ou `masked`, résident expérimental) n’a pas
d’exécuteur actif attendu : ni unité active ni bail ne sont exigés, et une
unité inactive n’est jamais démarrée. Si elle tourne encore, elle est rechargée
sur le nouveau code (arrêt prouvé puis démarrage) et son venv est prouvé, comme
toute unité active hors du périmètre mené (#4437) ; une unité masquée encore
active est seulement arrêtée, systemd refusant de la démarrer. Un agent retiré
du registre (`retired_ts` dans `ameesh list`) est également hors périmètre ;
s’il tourne encore, la même règle le recharge. Une unité absente ou illisible
reste une erreur. En cas d’échec, la commande indique l’unité et la commande
`journalctl --user` à lancer sous `ameesh` sur la VM.

## Installer une révision gelée, revenir en arrière

Le mode agents travaille dans le layout du compte `ameesh`
(`~/.local/share/ameesh` : clone `src`, instantanés `src-<sha7>`, venv,
`previous-sha`, journal `installation-en-cours`). Un `BASCULE_ENV` par VM porte
`AGENTS_SSH` et `HOTE_AGENTS`.

```sh
deploy/mise-a-jour/vm.sh agents verifier
deploy/mise-a-jour/vm.sh agents installer <sha40>
deploy/mise-a-jour/vm.sh agents redemarrer
deploy/mise-a-jour/vm.sh agents controler
deploy/mise-a-jour/vm.sh agents retour
```

Sur un hôte d’agents, le banc Pg local (`scripts/test.sh`, conteneur
`ameesh-pg` sur `127.0.0.1:55432`) lit `~/.pgpass` (0600) : sans l’entrée
`127.0.0.1:55432:agent_mesh:agent_mesh:<mot de passe du conteneur>`, les
tests Pg ciblés échouent en `fe_sendauth` (#4065). Le mot de passe n’est
jamais affiché ni versionné.

Le journal `json-file` de ce banc n’a pas de plafond quand le conteneur a été
créé sans `log-opts` : sa taille, son plafonnement sans arrêt par la minuterie
`ameesh-pg-journal`, et les opts de la prochaine recréation sont décrits dans
[AMEESH-PG.md](AMEESH-PG.md) (#7962).

`installer` et `retour` refusent d’abord si l’identité effective du compte
runner — `AMEESH_HOST` de son `EnvironmentFile`, lue dans l’environnement de
l’unité — n’est pas `HOTE_AGENTS` : un `BASCULE_ENV` qui vise une autre VM
n’écrit rien. La lecture passe par le paquet installé ; si celui-ci ne
s’importe plus (une installation inachevée peut l’avoir cassé), un repli
reproduit `config.load().host` sans l’importer : `AMEESH_HOST` puis
`AGENT_MESH_HOST`, sinon le champ `host` du JSON désigné par `AMEESH_CONFIG`
ou `AGENT_MESH_CONFIG` (repli sur `~/.config/agent-mesh/config.json` comme
`config.load`), sinon le nom court de la machine. Un fichier de configuration
présent mais illisible, ou un host non textuel ou vide, ferme la commande
plutôt que de retomber sur le nom machine.

`installer` refuse ensuite tant que les migrations du commit visé manquent de
la base commune du mesh (`poste.sh migrer` d’abord), et refuse un code d’avant
non traçable (`direct_url.json` du venv ou HEAD du clone). Il ne redémarre
personne. Avant toute mutation et par le même chemin root, `installer` pose et
applique le plafond du journal systemd de l’hôte d’agents (#11363) : il envoie
`journald-hote.py` depuis le poste, pose le drop-in root
`/etc/systemd/journald.conf.d/ameesh-journald.conf` (`Storage=persistent`,
`SystemMaxUse=1G`) sans toucher les autres drop-ins, vérifie la configuration
**effective** rendue par `systemd-analyze cat-config` (`Storage=persistent` et
`SystemMaxUse` ≤ 1G ; un autre drop-in plus strict comme 128M reste accepté,
un drop-in plus tardif qui dépasserait le plafond ou imposerait
`Storage=volatile` fait échouer l’installation avant redémarrage), redémarre
`systemd-journald` quand le drop-in change, vide le journal runtime
(`journalctl --flush`) et ramène les archives au plafond
(`journalctl --vacuum-size=1G`). Un échec ferme l’installation avant mutation et
une relance rejoue l’étape, idempotente ; un drop-in déjà identique ne
redémarre pas journald. Il sauvegarde l’état (env et unités, 0600, sous
`~/.local/state/ameesh/mise-a-jour`), vérifie ou crée les instantanés exacts
`src-<sha7>` du code quitté et du commit visé, puis écrit un **journal de
récupération** (`installation-en-cours`) avant de mettre le clone en détaché
sur le SHA visé et de réinstaller depuis l’instantané
(`pip --force-reinstall --no-deps` puis les dépendances). Un instantané est un
worktree détaché du commit : son arbre est celui du commit, jamais une copie
d’un clone sale. Avant réutilisation, les artefacts de construction ignorés
(`build/`, `*.egg-info`, `__pycache__`) en sont retirés, puis chaque fichier du
disque est haché et comparé aux objets du commit, sans passer par l’index :
`assume-unchanged` et `skip-worktree` ne masquent rien, et un fichier modifié,
absent, en trop ou au mauvais mode fait refuser l’instantané, qui n’est jamais
écrasé — le retirer à la main pour le reconstruire.

`installer` prépare ensuite le venv versionné du code visé et bascule le lien
`venv-courant` ; à la fin d’une bascule réussie, `bascule.py menage` retire les
anciens `venv-<sha7>` en gardant la cible de `venv-courant`, le nom de
`venv.precedent` et tout venv qu’un processus vivant nomme par un chemin
absolu. Le lien `venv-courant` lui-même n’est jamais candidat (#3792).

Le même ménage retient aussi les instantanés `src-<sha7>` du layout (#6606) :
le courant est la source écrite dans le `direct_url.json` du venv vivant (et
la cible de `src-current` sur le poste), le précédent vient de
`venv.precedent` (repli `previous-sha` sur une VM d’agents), l’instantané
nommé par le journal `installation-en-cours` reste la cible de `retour`, et
tout instantané qu’un processus vivant nomme est gardé. Les autres sont
retirés en fin de bascule réussie, puis `git worktree prune` efface leurs
métadonnées dans le clone `src`. Le clone, le lien `src-current` et les noms
qui ne sont pas exactement `src-` suivi de sept caractères hexadécimaux ne
sont jamais candidats ; rien n’est retiré quand l’état ne permet pas de
conclure (courant introuvable, journal ou processus illisibles).

Après une installation réussie, et seulement en mode agents, `installer` retire
l’agent GnuPG inutile de la VM : si `~/.gnupg/private-keys-v1.d` est absent ou
vide, il masque les sockets utilisateur `gpg-agent.socket`,
`gpg-agent-ssh.socket`, `gpg-agent-extra.socket`, `gpg-agent-browser.socket` et
`keyboxd.socket` (`systemctl --user mask --now`) puis tue l’agent (`gpgconf
--kill gpg-agent`). Une clé privée présente, ou un état illisible, laisse tout
en place et le journalise : le doute reste. L’étape est idempotente (une
relance d’`installer` la rejoue) et vient après l’installation du code : #3195,
dont ce lot dépend, garde les worktrees de lots ouverts avant que ce retrait ne
débloque le ménage des sorties de build. `poste.sh` n’y touche jamais : sur le
poste de l’owner, `gpg-agent` tient ses clés.

`previous-sha` n’est publié qu’après une installation réussie, et seulement
quand le code installé change : relancer `installer` sur le SHA déjà en place le
laisse intact (sans `previous-sha`, on n’en invente pas un — pas de faux
retour), et le journal est alors effacé. Si l’installation échoue (même après un premier `pip` qui a
déjà remplacé le paquet et publié `direct_url.json`), la commande ferme en
conservant le journal : `retour` ramène au code quitté qu’il désigne, et non à
un `previous-sha` plus ancien — y compris à la première utilisation, sans
`previous-sha`. Tant que ce journal existe, `installer` refuse avant toute
mutation et oriente vers `retour` : une relance ne peut ni écraser la cible de
récupération ni prendre pour elle le SHA dont le venv porte déjà le
`direct_url.json`. `retour` réinstalle le commit du journal depuis son
instantané puis enchaîne `redemarrer` et `controler` ; après réussite il laisse
`previous-sha` sur le code installé, donc un second `retour` est idempotent. Il
refuse si la cible (journal ou `previous-sha`) est absente, invalide ou
introuvable dans le clone de la VM comme dans le dépôt du poste.

Si la VM n’a pas le commit visé, il est envoyé en paquet git par SSH depuis le
poste. Le fichier distant est créé par `mktemp` (racine, mode privé : ni nom
fixe pré-créable, ni symlink exploitable), puis rendu lisible par le compte
`ameesh` (`chmod 644` sur la cible — le umask du root distant ne décide pas de
la lecture), et retiré après le `fetch`. Le paquet exclut le HEAD du clone de la
VM, dont la présence est prouvée avant l’envoi ; sans base lisible, ou si
l’exclusion vide le paquet, il est autonome — une cible déjà fusionnée dans
`origin/main` passe donc, comme le retour vers un ancêtre absent de la VM.

La séquence de staging écrit chaque événement en JSONL (`date`, `hôte`, `étape`, `verdict`,
`sha`, `precedent`, `detail`) dans
`~/.local/state/ameesh/mise-a-jour/staging-<date>.jsonl`. Le `detail` de
l’étape `sante` est le **rapport JSON** de `sante-courrier.py` (hôte, commit,
verdict, et pour une remise réelle le message de sonde, son destinataire,
l’hôte de ce destinataire et son délai) : c’est la preuve structurée que le
signal ci-dessous exige. Le rapport sépare les causes de courrier non remis :
`souffrance` (courrier actif chez une persona **menée** et libre, donc retard
de remise), `sans_executeur` (courrier actif chez une persona opérationnelle
sans bail vivant : aucun exécuteur ne peut ouvrir son tour), `boites_mortes`
(personas opérationnelles arrêtées, non bloquant) et `canal_humain` (sessions
humaines sans exécuteur, porte-clé compris, non bloquant). L’événement porte
aussi ce rapport comme objet
`rapport`, et une notification d’échec le reprend en clair : un KO de sonde
garde son message, son destinataire et son motif, jamais un simple « santé en
échec » (#2190). Un verdict `sans-sonde` — `SONDE_<HOTE>=jamais`, ou toutes
les personas menées occupées ou en pause opérateur — ne prouve aucune remise ;
`auto` sans aucune persona menée rend désormais `sans-objet` (#9946,
ci-dessous).

Depuis #9946, une sonde **sans objet** ne se confond plus avec un
non-concluant à répéter : quand aucune remise réelle n’est possible pour un
motif attendu — hôte prouvé `draining`/`returning` aux prises fermées, fermé
par une release (`gate_state`), ou aucune persona menée (aucun bail vivant)
sur un hôte ouvert — le rapport rend `verdict: sans-objet` (code 4) et nomme
le motif dans `sans_objet` (`hote-en-drainage` ou `sans-persona-menee`) avec
sa `raison` en clair. La séquence trace `sante`/`sans-objet`, ne notifie pas
d’échec et poursuit : l’hôte reste prouvé par
`installer`/`redemarrer`/`controler`, et l’attestation le range dans
`sans_objet` (jamais dans `non_concluants`, sans report « staging suivant »).
Le motif s’applique à `--sonde auto` ; une sonde nommée, forcée ou désactivée
sans envoi garde la classification de l’opérateur. Depuis #10630, sur un hôte
prouvé fermé, une sonde réellement envoyée mais jamais remise (aucune remise,
aucun tour en échec) est aussi `sans-objet`, nommée ou non : les prises
fermées interdisent toute remise avant le retour (cas d’un hôte burst en
`returning` qui rattrape son retard). Une remise réellement partie, même sans
réponse, reste `non-concluant` ; un négatif (tour en échec, ou hôte ouvert dont
le tour n’est pas remis) reste `ko`. La
sonde croisée d’un serveur sans exécutant n’est jamais sans objet : l’absence
de persona locale y est la règle, pas un motif. Un état sans objet ne prouve
pas la chaîne pour autant : sans au moins une sonde réellement remise sur
l’ensemble des hôtes, aucun signal de réussite n’est émis (#4126).

La sonde ne vise qu’une persona **menée et libre** (bail vivant, pas en tour,
pas en pause opérateur) : une persona occupée ne reçoit le courrier qu’à la fin
de son tour, et une persona en pause garde `status` `idle` mais son exécuteur
refuse le tour ; la sonde mesurerait leur file d’attente, pas la chaîne de
l’hôte. Si aucune persona menée n’est libre, le verdict est `sans-sonde` et
nomme les personas occupées ou en pause ; le délai de 300 s ne s’applique qu’à
une remise partie vers une persona libre, et exige toujours la réponse outil et
la fin propre du tour (#2190). Le courrier actif en attente chez une persona
en pause n’est pas compté comme bloqué : son tour est refusé par construction.
Un message en cours de remise (réservé pour un tour ouvert, `deja_consigne`)
n’est jamais compté non plus. Côté exécuteur, un courrier actif non remis
depuis plus de `MAIL_OVERDUE_S` (300 s, sous la borne de 900 s de la sonde)
ouvre son tour dès la fin du tour en cours : sans fenêtre de regroupement, et
avant la suite après plafond, la consigne en attente et le réveil programmé
(#7976). Un agent à cadence `reveil` déclarée (#7632) garde sa règle (fenêtre
depuis l’arrivée et depuis la fin du tour), et un message en cours de remise
(`deja_consigne`) n’ouvre pas ce tour. Ce tour écoule tout l’arriéré en retard dans le budget de la
consigne : un message en retard qui ne tient pas en entier est remis en
aperçu (400 octets, texte intégral par `agent-mail show <id>`), plutôt que de
coûter un tour par message lourd. Un agent en tours enchaînés ne laisse donc
plus son courrier en souffrance ; la borne de la sonde n’est pas élargie.
Le courrier actif d’une persona **opérationnelle sans bail vivant** n’est pas
une souffrance de la chaîne : aucun exécuteur ne peut ouvrir son tour. Il est
néanmoins un KO, dans `sans_executeur`, parce qu’un courrier opérationnel doit
avoir un destinataire actif ; le rapport nomme le statut, l’âge du plus ancien
message et le temps depuis le dernier tour, et la sortie est de démarrer
l’exécuteur ou de relancer l’agent (`ameesh resume <agent>`), jamais d’élargir
le délai ni de retirer la garde. Un agent `blocked` sans bail vivant et hors
pause budget est nommé avec son erreur, jamais silencieusement omis. Une
session humaine sans exécuteur (`mode=externe`, dont le propriétaire porte-clé
`key_role=owner` ou la ligne de secours `harness=none`) ne compte ni comme
boîte morte ni comme souffrance : son courrier est listé dans `canal_humain`,
avec l’humain responsable, l’alerte poussée (`stopped_with_mail` ou
`idle_with_mail`) et la lecture sans marquage (`agent-mail inbox <nom>`) ; ce
courrier ne bloque pas la séquence. Un profil sans responsable déclaré prend le
canal humain du propriétaire, lu dans le registre (`key_role=owner`) : le
rapport ne laisse plus `canal: "human:?"` quand le propriétaire est connu. Une
session de chat (`chat-<humain>`) reste un canal humain, mais elle lit son
courrier à l’ouverture de la conversation : son entrée porte `canal: "chat"` et
`alerte: null`, jamais `idle_with_mail`/`stopped_with_mail` qu’aucune alerte
poussée ne couvre (#2957). Les profils humains sont aussi exclus de
`sans_executeur`, même si une ligne `mode=execute` portait `key_role=owner` ou
`harness=none` : ils ne sont jamais comptés deux fois (#2957).

## Manifeste verrouillé du venv de staging (#5666)

Le §5 du plan L2 (#5495) exige, avant la pose du venv de staging, un paquet
opérateur protégé (`requirements-staging.lock` et `wheelhouse`) et un manifeste
qualifié : distributions et versions exactes, SHA-256 de chaque roue, SHA-256 de
l'arbre installé. Le script
[`deploy/mise-a-jour/venv-staging.py`](../deploy/mise-a-jour/venv-staging.py)
produit ce manifeste depuis un commit de release et vérifie un venv installé
contre lui ; il ne pose rien sur un hôte et n'utilise ni réseau ni secret.
Le script exécuté doit être celui du dépôt au commit qualifié ; le manifeste
ne porte pas de hash de l'outil.

### Paquet opérateur et production

Le lock est exact : une ligne `nom==version` par distribution, chacune avec au
moins un `--hash=sha256:` ; ni URL, ni marqueur, ni sdist, ni option. Le
wheelhouse contient exactement une roue par distribution du lock, avec le
SHA-256 du lock, et le lock doit nommer `ameesh` et `setuptools`. Le
wheelhouse et son dossier sont protégés (réguliers, non liés, non modifiables
par le groupe ou les autres) ; les roues sont construites avec `umask 022`,
car le manifeste compare aussi leurs modes.

La roue `ameesh` du wheelhouse est reconstruite depuis le commit qualifié avec
le `setuptools` du wheelhouse, sans isolation de construction ni réseau. Le
script refuse toute différence de nom, de contenu ou de mode avec la roue du
wheelhouse : le SHA-256 du manifeste est celui de la roue réellement installée,
et cette comparaison prouve sa correspondance au commit.

```sh
install -d -m 0700 ~/staging/manifeste
python3 deploy/mise-a-jour/venv-staging.py produire \
  --clone ~/work/ameesh-release --tag vX.Y.Z \
  --lock ~/staging/paquet/requirements-staging.lock \
  --wheelhouse ~/staging/paquet/wheelhouse \
  --python /usr/bin/python3 \
  --output ~/staging/manifeste/venv-vX.Y.Z.json
```

`--sha <40 hexadécimaux>` remplace `--tag` ; les deux formes donnent le même
manifeste pour le même commit. La production se fait hors root, avec le
Python système de l'hôte cible (même version et même `pip` de bootstrap que la
pose) ; le manifeste enregistre cette version. Le manifeste est canonique,
sans date ni chemin temporaire : deux exécutions sur le même SHA, le même lock
et le même wheelhouse donnent les mêmes octets. Le vérifier :

```sh
python3 deploy/mise-a-jour/venv-staging.py produire ... --output m1.json
python3 deploy/mise-a-jour/venv-staging.py produire ... --output m2.json
cmp m1.json m2.json
```

Une sortie identique à un manifeste existant est acceptée ; une sortie
différente est refusée. Le fichier est écrit en `0444`, dans un dossier non
modifiable par le groupe ou les autres.

### Pose et vérification

Le manifeste ne remplace ni la qualification du commit à la forge, ni la
relecture du paquet opérateur, ni le feu de pose. Après le feu seulement :

1. créer le venv avec le Python système (liens par défaut, pas `--copies`)
   et `umask 022` ;
2. installer depuis le **même** paquet, avec la commande du plan :
   `pip install --no-index --find-links <wheelhouse> --require-hashes
   --only-binary=:all: --no-compile -r <requirements-staging.lock>`, puis
   `pip check` ;
3. vérifier le venv avant toute activation :

```sh
python3 deploy/mise-a-jour/venv-staging.py verifier \
  --manifeste ~/staging/manifeste/venv-vX.Y.Z.json --venv <venv>
```

Le code 0 est obligatoire. Un écart est un refus : aucune activation, aucun
repli libre, aucun élargissement des droits. Le manifeste épingle aussi
l'interpréteur : `python` porte sa `version`, son `home` et son `executable`
résolus, et le SHA-256 du binaire résolu. La vérification compare ces valeurs
**avant d'exécuter l'interpréteur** ; un `pyvenv.cfg` ou un `bin/python`
réécrit vers un autre binaire, même de même version, est un écart. Elle est en
lecture seule et fail closed ; elle contrôle :

| Objet | Contrôle |
| --- | --- |
| Interpréteur | `python.version`, `home` et `executable` résolus et root, SHA-256 du binaire résolu, `bin/python*` liés à ce binaire, `include-system-site-packages=false`, version relue après la comparaison |
| Distributions | liste exacte et versions de `distributions`, égale au bootstrap (`pip`) plus le lock |
| Arbre installé | SHA-256, nombre de fichiers, dossiers et octets de tout le venv hors `bin/`, `pyvenv.cfg`, `lib64` et bytecode |
| Scripts d'entrée | contenu, lanceur et mode de chaque script de `bin/` déclaré par un `RECORD` |
| Activation | scripts `activate*` normalisés par le chemin du venv |
| Dépendances | `pip check` après la vérification de l'arbre, avec `-B` et un cache de bytecode hors du venv |

Les fichiers `bin/` sont couverts par le hash de chaque script d'entrée (le
chemin du venv est normalisé en `<VENV>`), les scripts d'activation par leur
propre hash, et `__pycache__`/`.pyc` ne font pas partie du manifeste : la pose
utilise `--no-compile` et la vérification n'écrit pas de bytecode ; seul le
bytecode du `pip` de bootstrap est toléré, tout autre est un écart. Le
`pip check` de la vérification relit la source de `pip`, jamais son bytecode :
il s'exécute avec `-B` et un `pycache_prefix` hors du venv. Un
dossier `lib64` n'est accepté que comme lien vers `lib`.

Codes de sortie du vérifier : `0` conforme, `1` écart constaté, `2` manifeste
ou entrée invalide. Le script ne crée aucun compte, clé, DSN, unité ou
privilège ; il ne fait aucun geste d'hôte.

### Préparation et activation par la bascule (#5711)

Le venv de staging se pose par la bascule, dans le contrat ci-dessus :
`venv-staging.py produire ... --scelle` produit le manifeste de l'artefact
réellement posé, puis `bascule.py preparer` reçoit le paquet verrouillé et le
vérificateur :

```sh
python3 deploy/mise-a-jour/venv-staging.py produire \
  --clone ~/work/ameesh-release --tag vX.Y.Z \
  --lock ~/staging/paquet/requirements-staging.lock \
  --wheelhouse ~/staging/paquet/wheelhouse \
  --python /usr/bin/python3 --scelle \
  --output ~/staging/manifeste/venv-vX.Y.Z.json

python3 deploy/mise-a-jour/bascule.py preparer \
  --venv ~/.local/share/ameesh/venv --src ~/work/ameesh-release \
  --version <sha7> --python /usr/bin/python3 \
  --lock ~/staging/paquet/requirements-staging.lock \
  --wheelhouse ~/staging/paquet/wheelhouse \
  --manifeste ~/staging/manifeste/venv-vX.Y.Z.json \
  --verificateur deploy/mise-a-jour/venv-staging.py
python3 deploy/mise-a-jour/bascule.py activer \
  --venv ~/.local/share/ameesh/venv --version <sha7> [--precedent <sha7>]
```

Sous le compte de l'exécutant de staging, `activer` et `retour` réécrivent
aussi les empreintes `expected_sha256` de
`~/.config/ameesh/staging-executor.json` dans le même geste (#7212, voir
« Venv de l'exécutant ») ; `--staging-config` nomme un autre fichier. Sur les
autres comptes (runners, poste, VM) aucun fichier de ce nom n'est touché.

`preparer` crée le venv avec l'invite fixe `ameesh` (N2), installe depuis le
wheelhouse local sans index (`--no-index`, `--require-hashes`,
`--only-binary=:all:`, `--no-compile`, `PYTHONDONTWRITEBYTECODE=1`), écrit le
marqueur `.pret` déterministe, scelle (#2763 : `pip` refusé, `lib/` et `bin/`
en lecture seule), puis vérifie le manifeste **après** scellement. Le
manifeste de format 3 décrit cet état scellé (scripts `pip*` de lanceur
`scelle`, modes en lecture seule, marqueur inclus) ; un venv non scellé, ou
dont un octet ou un mode diffère, est refusé et aucun marqueur n'est laissé.
Le contrôle d'imports verrouillé porte sur `psycopg`, `psutil` et `ameesh` :
le paquet opérateur standard n'inclut pas l'extra `cryptography` (#3619),
réservé au venv historique d'hôte. Une version déjà marquée complète est
revérifiée avant d'être réputée prête : un arbre modifié après préparation ne
passe pas. Les quatre options vont ensemble ; sans elles, `preparer` garde le
chemin historique (source + index) : le staging en cours et les VM d'agents ne
changent qu'au moment de la pose L2, pas à la fusion de #5711.

## Signal « staging actif » (#1323)

Le signal est porté par
[`deploy/mise-a-jour/staging.sh`](../deploy/mise-a-jour/staging.sh) : une
séquence **complète et saine** — les quatre VM, plus le poste s’il est en ligne,
`installer`, `redemarrer`, `controler` et sonde de courrier réellement remise —
écrit une attestation durable sous
`~/.local/state/ameesh/mise-a-jour/actif-<commit>.json` et réveille les
rapporteurs déclarés avec `--lots "917 988"` et
`--rapporteurs "mty-amh-docs-01"` (ou `LOTS_VERIF` / `RAPPORTEURS_VERIF` dans
`BASCULE_ENV`).

La séquence est lançable **depuis une VM** (bureau-goal ou une VM d’agents),
pas seulement depuis le poste. Le poste ne se met à jour qu’en local
(`poste.sh`, unités systemd du poste) : exécutée ailleurs, `staging.sh` le
déclare absent (`absent`/`reporte` dans le journal), saute ses étapes
`verifier`, sauvegarde, `role`, `installer`, `redemarrer`, `controler` et
`sante`, et n’attend pas son retour. Les hôtes joignables de la séquence sont
déployés normalement ; l’attestation porte leurs preuves et le champ
`reportes` nomme le poste, la raison et sa mise à jour « à son retour, jamais
en dessous ». Un poste absent ne retient ni staging ni lots ; un poste présent
mais omis de `--hotes` reste une séquence partielle : elle publie une
**attestation partielle** des seuls hôtes actifs (#10564), marquée
`partiel: true`, qui nomme les reportés (`reportes`) et les non attestés
(`non_attestes`, avec leur raison et l’état `ko` ou `non-atteste`), dans un
fichier distinct `actif-<commit>-partiel.json`. Elle n’est jamais une preuve
complète : `release_cutoff` la rejette comme telle, et son courrier porte
l’en-tête « Staging partiel » avec chaque reporté, non attesté et KO nommé. Un
**serveur sans accès root** (`manaty-mesh-1`, aucun exécutant, sauvegarde
seulement) peut être reporté de la même façon avec
`--absent manaty-mesh-1=raison` : les trois VM d’agents restent requises et
attestées, le serveur est nommé dans `reportes` ; sans cette option, la
séquence exige les quatre VM.
Une **VM d’agents de classe `burst`** dont l’adaptateur VM a soldé l’arrêt
(#9984) se lit comme un poste éteint : `ameesh host staging-off <hôte>` rend
la preuve préfixée `burst idle-drained` (contrôle `draining`, libération
`idle-drained`, prises fermées, requête d’arrêt `done` de la vague courante),
la séquence la déclare `absent`/`reporte`, saute ses étapes et la nomme dans
`reportes` — sans attendre son réveil, sans bloquer ni la prise de la demande,
ni la quiescence, ni l’attestation. Le staging suivant, après réveil, la
déploie ; elle n’est jamais laissée en dessous du commit attesté. Si la preuve
d’arrêt soldé est perdue au départ après le verrou ou avant l’attestation
(réveil constaté pendant la séquence, #10564), la VM reste reportée avec une
raison préfixée `burst idle-drained` (« reveil constate avant ou pendant la
sequence, hote non verifie ; mise a jour a son retour »), tracée
`absent`/`reporte` au départ comme à la fin : elle n’est **jamais** tracée
`verifier ko` et n’arrête plus la séquence, mais elle n’a été ni vérifiée ni
mise à jour : la séquence publie donc une **preuve partielle** (`--partiel`)
qui nomme le réveil non vérifié dans `reveilles` (et le reporté dans
`reportes`). Après l’attestation, `actif.py` demande le réveil de rattrapage
(`staging.wake`, cible le commit attesté) même pendant la fermeture de la
séquence (`allow_busy`) ; l’adaptateur VM ne rouvre pas les prises d’une VM
`burst` qui atteint `ready` tant que la séquence tient le verrou
(`staging_hold` ; #10573 : un retour baseline n’est pas retenu), puis lit la
preuve partielle comme cible et attend le réveil avant de rendre l’hôte.
Pendant une séquence, l’adaptateur retient aussi l’allumage d’une VM arrêtée,
sauf celui d’une VM de CI (`kind: ci`) que ni la topologie staging ni la
séquence ne nomment (#11822) ; topologie vide ou état illisible : retenu. Un
allumage retenu écrit son motif et son début sur la demande `busy`
(`poweron held: …`), lus par `ameesh hosts` (« wake held for … »). La
preuve du réveil complète la partielle et la promeut en preuve complète quand
plus aucun hôte n’est non attesté ni en réveil ; sinon elle reste partielle.
Seule la revalidation de **fin** décide du caractère partiel : une panne
passagère à la revalidation de départ suivie d’une preuve retrouvée à la fin
donne une attestation complète. Avant de déclarer une VM réveillée,
`arrete_burst` est relu `STAGING_BURST_ESSAIS` fois (3 par défaut) à
`STAGING_BURST_ECART_S` secondes d’écart (2 par défaut) : une panne passagère
de lecture (base, canon, timeout) ne produit ni preuve partielle ni demande de
réveil sur une VM éteinte (#10573). La demande de réveil est dédupliquée
par hôte, commit **et preuve** (événement d’attestation courant) : une nouvelle
preuve partielle du même commit réarme une demande, même si la précédente
était `done` ou `failed` ; un wake `pending`/`running` du même commit couvre
la nouvelle preuve. Toute autre
VM d’agents (classe `baseline`, hôte `lost`, prises ouvertes, requête
pendante, canon ou base illisible) reste requise, et une absence déclarée à
la main pour une VM d’agents est refusée : seule la preuve de l’adaptateur
ouvre ce report. Les migrations sont alors appliquées
depuis une VM d’agents (`HOTE_MIGRATIONS`, par défaut `ameesh-agents-2`) :
instantané `git archive` de `src`, `ameesh migrate --dry-run --additive-only`
puis `--additive-only`, comme le chemin bureau-goal ; un échec arrête avant
toute installation. Le clone de travail des migrations (`DEPOT_VM`, par défaut
`~/work/ameesh-release`) doit exister sur `HOTE_MIGRATIONS`, sous le compte
`ameesh` : le préflight le vérifie avant la sauvegarde, les migrations et tout
arrêt d’exécuteur ; absent ou illisible, la séquence s’arrête sur un refus
nommé qui donne le geste exact, sans retour automatique et sans rien modifier.
Provisionner un hôte neuf comprend donc ce clone complet (jamais `--depth` ni
`--shallow`, canon §7) :

```sh
ssh root@<vm> 'runuser -u ameesh -- git clone https://github.com/manaty/ameesh.git /home/ameesh/work/ameesh-release'
```

#5692 : avant la sauvegarde, le préflight joue aussi `migrate --dry-run
--additive-only` sur toute base qu’il touchera — sur la VM qui migre, et sur le
poste avec `poste.sh prevol REF` (base du mesh puis
`config-ancienne-base.json`). Une migration non additive en attente sur la base
du mesh arrête la séquence **avant** la sauvegarde ; une base secondaire du
poste en échec (migration non additive, base ou configuration illisible) ne
retient que lui : le poste est déclaré `absent`/`reporte` d’emblée et les
quatre VM passent, migrations depuis une VM. `ameesh doctor`
affiche un WARN par base (la secondaire comprise), `doctor --probe --all-bases` est KO (la sonde mono-base reste celle du déploiement), et
`ameesh alerts` porte `migration_pending_non_additive` pour la base du mesh
comme `host_migration_pending_non_additive` pour une base secondaire, avec les
migrations et la base en clair (DSN masqué).

Un `DEPOT_VM` différent se déclare dans l’environnement du lanceur. Lancée hors
du poste et des VM d’agents (bureau-goal,
sans venv ameesh ni route vers la base), la séquence fait tourner la sonde de
courrier, la notification **et `actif.py`** sur `HOTE_OUTILS` (par défaut
`HOTE_MIGRATIONS`), par ssh, sous l’utilisateur `ameesh`, avec l’instantané du
commit ; le journal de la séquence lui est recopié (#3976, #3981). Une
sonde qui **n’a pas pu tourner** (python absent, code 126/127, ssh en échec,
base injoignable : verdict `non-concluant`) est non concluante (canon §3) :
aucun retour de l’hôte, trace `sante`/`non-concluant`, séquence arrêtée en 3
et notifiée ; seule une sonde qui a tourné et constaté un défaut vaut
« malsain ». La sauvegarde locale du poste est remplacée par un dump
du serveur seul : `ameesh-sauvegarde.service` lancé sur `manaty-mesh-1`, un
nouveau dump exigé (chemin, taille, SHA-256 dans la trace), gardé sur la VM
sans rapatriement ; un échec arrête avant les migrations ; serveur reporté
(`--absent manaty-mesh-1=…`), le dump est sauté, sans autre événement à son
nom que `absent`/`reporte` (une autre étape contredirait l’absence). Nommé dans
`--hotes` alors qu’il est absent, le poste est ignoré : la sélection est celle
des VM nommées. Le tick de release ne relance une séquence déjà attestée avec
le poste reporté que s’il tourne sur le poste (même détection d’hôte), pour le
rattraper ; ailleurs, il ne la rejoue pas. L’hôte local est `HOTE_LOCAL`, sinon
`AMEESH_HOST`, sinon le champ `host` de la configuration ameesh, sinon
`hostname -s` ; `HOTE_LOCAL=pc-smichea` dans `BASCULE_ENV` lève toute
ambiguïté sur une VM dont la configuration recopierait celle du poste.

Sans `HOTES_STAGING` (bureau-goal n’a qu’un fichier par VM d’agents), la
topologie est composée des `bascule-a1.env`, `bascule-a2.env` et `bascule-agents-3.env` du dossier de
`BASCULE_ENV` (`AGENTS_SSH`, `HOTE_AGENTS`) et de `SERVEUR_SSH` (ou `VM`)
pour `manaty-mesh-1` ; `pc-smichea` reste absent et reporté. Un
`SERVEUR_SSH` absent est refusé explicitement, sans adresse supposée.

Sur le poste, `redemarrer` et `retour` passent par des unités transitoires
`poste-maj-staging-<pid>-<action>` (`systemd-run --user --collect --wait --pipe`,
#3039). Le staging attend leur résultat et conserve leur sortie dans son
journal ; un échec suit le retour automatique puis la notification habituels.
Cette enveloppe dans `staging.sh` couvre aussi le retour depuis le tick
`ameesh-release.service`, sans modifier la garde #2950 de `poste.sh` qui
refuse les appels directs depuis une unité `ameesh-*`.

**Sans retour automatique (`--sans-retour[=ROLLBACK]`, #4616).** Après une
migration non additive (fenêtre de migration, go owner), réinstaller le
`previous-sha` sur la base déjà migrée serait dangereux : l’ancien code lit mal
le nouvel état. Avec `--sans-retour`, un échec d’hôte n’appelle jamais
`retour` : il est tracé (`retour`, verdict `desactive`), la séquence s’arrête
sur cet hôte et le courrier urgent au pilote donne la marche manuelle. L’hôte
en échec n’est pas ramené : son commit actif est à vérifier (le commit visé si
la bascule a eu lieu, l’ancien si `installer` a échoué avant). Marche
manuelle, dans cet ordre : arrêter les exécuteurs des hôtes déjà passés ;
**rollback SQL d’abord**, en une transaction (`ROLLBACK` nommé en argument, par
exemple
`--sans-retour=src/ameesh/migrations/rollback/0518_generic_delivery_state.sql` ;
sans argument, le courrier renvoie au rollback de la migration posée dans
`src/ameesh/migrations/rollback/`) ; **puis** retour de code de chaque hôte déjà
passé (`vm.sh agents retour`, `vm.sh retour` ou `poste.sh retour`, avec le
`BASCULE_ENV` de l’hôte) et `controler` ; enfin relancer les exécuteurs et
vérifier (doctor, courrier). Une séquence saine menée ainsi passe
`--sans-retour` à `actif.py` : l’attestation, sa copie partagée et le courrier
portent « retour automatique désactivé ». Sans l’option, rien ne change.

**Fenêtre non additive : ordre des gestes (#9909).** Après la migration, le
code déjà installé refuse toute connexion d’écrivain à la base migrée
(« writes refused: … non-additive migration(s) unknown to this code »). Ordre,
exécuteurs arrêtés de bout en bout :

1. arrêter les exécuteurs de chaque VM d’agents (unités
   `ameesh-runner-agent@`), sauvegarde, puis migrer depuis l’instantané du SHA
   visé, et rejouer les contrats (paragraphe suivant, #9903) ;
2. mettre le venv de l’exécutant staging (`ameesh-staging`) sur le SHA visé
   (`staging_executor.refresh_venv`) : `staging.sh` lit la base avec ce venv
   (doctor, santé, attestation) ;
3. `staging.sh --sans-retour[=ROLLBACK] <SHA>`. L’option déclare la fenêtre :
   `vm.sh agents verifier` prouve l’**arrêt** des exécuteurs par systemd
   (`inactive`, ou `failed` sans processus restant, `MainPID=0`), sans base ni
   CLI ; une unité encore active ou en transition, ou une lecture systemd
   en échec, fait échouer le préflight (rien n’est modifié). `vm.sh agents installer` lit `schema_migrations` sans
   admission d’écrivain (`writer=False`), donc l’ancien code installé ne fait
   plus conclure à des migrations « absentes » ; une lecture en échec arrête
   l’installation. `redemarrer` puis `controler` tournent ensuite sur le code
   visé, preuve de vie complète ;
4. `manaty-mesh-1` (serveur sans root) est reportable (`--absent`) et rattrapé
   à son retour, jamais en dessous du SHA attesté ; `pc-smichea` éteint, de
   même.

Plus besoin d’installer le code visé sur les VM à la main avant `staging.sh`.

**Migration ou rollback appliqué à la main : rejeu des contrats obligatoire
(#9903).** Une migration non additive posée par le bureau dans sa fenêtre, ou
un rollback SQL de la marche manuelle, passe hors de `staging.sh` et de
`poste.sh`, donc sans leurs rejeux. Juste après, et avant de relancer le
moindre exécuteur, l’opérateur rejoue sous la même connexion (propriétaire des
tables) `python -m ameesh.droits_limites`, `ameesh.droits_superviseur` puis
`ameesh.droits_roles`, chacun avec `--sql-dir <source>/deploy/sql`
(`AMEESH_EXECUTOR_ROLE` si l’exécutant est renommé) : sans défaut EXECUTE
(#9897), une fonction révoquée de PUBLIC resterait sinon inaccessible à
l’exécutant jusqu’au rejeu. Un refus arrête là, comme en staging.
`installer-serveur.sh` et `basculer-mesh.sh copier` enchaînent déjà
`droits_roles` après leur `ameesh migrate` ; le pod Kubernetes migre sous le
rôle de l’exécuteur lui-même, propriétaire, sans contrat à rejouer.

**Hôte déjà au commit visé (#6778).** Quand `installer` est sauté parce que
l’hôte porte déjà le commit visé avant la séquence, un échec des étapes
suivantes (`redemarrer`, `timers`, `controler`, `sante`) n’appelle pas
`retour` : `previous-sha` désigne alors la version d’avant cette installation,
donc un commit **antérieur** au SHA visé — le rejouer ferait redescendre
l’hôte sous le SHA attesté (incident AG2 `7e1c5fe` → `8bdc815`, run
`fcc24db8`). L’échec est tracé (`retour`, verdict `sans-objet`), l’hôte reste
sur le commit visé, la séquence s’arrête et le pilote est notifié ; un arrêt
par la surveillance ne laisse aucun état de retour au superviseur. Un hôte
réellement installé par la séquence garde le retour `previous-sha` habituel.

Le courrier nomme les hôtes prouvés, le commit **relu actif** sur chacun après
la séquence, les preuves `installer`/`redemarrer`/`controler`/`sante`, les lots
concernés et, s’il y a lieu, le poste reporté avec sa raison. Une séquence
partielle (#10564 : sous-ensemble `--hotes`, hôte en échec) appelle
`actif.py --partiel` : la preuve des hôtes actifs reste aussi stricte qu’une
séquence complète (mêmes étapes, même sonde réelle, au moins une sonde
concluante), et l’attestation partielle nomme les reportés et les non
attestés (`non_attestes`, raison et état `ko`/`non-atteste`) ; le courrier
porte l’en-tête « Staging partiel », les lignes `KO` / `NON ATTESTE` et sa clé
d’émission propre (`:partiel`). Une preuve partielle n’est jamais lue comme
une preuve complète (`release_cutoff` la rejette), sauf par le rattrapage de
réveil (`staging_wake.current_target`, `partial_attestation_valid`) qui en
tire la cible d’un reporté burst en réveil non vérifié. Un échec, un
retour automatique, un journal d’une
autre exécution ou une santé sans sonde de remise réelle (`--sans-sonde`,
`SONDE_<HOTE>=jamais`, ou toutes les personas menées occupées ou en pause)
n’émettent **aucun signal de réussite** ; un hôte `sans-objet` (#9946 :
drainage, aucune persona menée) est nommé avec son motif et ne compte pas
comme preuve, donc le signal n’est émis que si un autre hôte prouve une remise
réelle. Chaque événement de la fenêtre doit porter le commit visé, et le
message de sonde est relu en base
(expéditeur système, destinataire, hôte, commit, remise effective). Aucune
clôture de lot n’est automatique : le rapporteur reprend lui-même sa
vérification après déploiement.

Depuis #10017, ce courrier n’est **urgent** (réveil immédiat, sans fenêtre de
regroupement) que pour un rapporteur qui porte encore un **lot actif** de
l’attestation, c’est-à-dire un lot ni promu ni fermé (§5) : les autres le
lisent en `info`, à leur tour suivant, sans réveil. Les porteurs sont relus en
base au moment de l’émission ; une lecture impossible garde l’urgence d’avant,
pour ne pas perdre le geste. Pour le serveur sans accès root reporté, ce même
courrier porte le geste de rattrapage : `staging_deferred` ne renvoie pas un
second courrier urgent 12 à 50 s après à un destinataire déjà servi par le
courrier « Staging actif » du même commit ; il reste le repli quand ce
courrier n’a pas été émis (émission en échec, autre projet).

Un hôte **sans exécutant** (mode serveur, comme `manaty-mesh-1`) ne peut pas
prouver sa chaîne par une remise locale : sa preuve est le `controler` vert
plus une **sonde croisée**, remise à une persona menée et libre d’un autre hôte
canonique **après son redémarrage** — la remise traverse alors sa base, le
message étant déposé dans la base du serveur et relevé par l’exécuteur de
l’autre hôte. `sante-courrier.py --serveur` produit cette sonde et nomme
l’hôte destinataire (`hote_destinataire`) ; `actif.py` relit la remise en base
et exige qu’elle soit postérieure au `redemarrer` de l’hôte mesuré. Un serveur
qui porte des exécutants garde la règle locale : une santé `sans-sonde`
(aucune persona menée libre) n’atteste rien, et une sonde croisée n’est
acceptée que pour un hôte à zéro persona.

L’émission est bornée et **idempotente** : un seul courrier par rapporteur et
par commit, même si la séquence est relancée. La clé d’émission est écrite
dans l’attestation (champ `emissions`) **avant** l’envoi ; une relance relit
le courrier déjà déposé portant cette clé et le réconcilie au lieu de le
renvoyer. Cette recherche est **ciblée** : le destinataire, l’expéditeur
système et la clé sont filtrés dans la requête, puis la première ligne est
lue (`LIMIT 1`), sans fenêtre sur l’historique de la boîte et sans plafond —
une boîte de plus de 20 000 courriers ne cache donc plus un dépôt ancien.
Une absence n’est retenue que si cette lecture aboutit à vide. Si la lecture
échoue (base injoignable, erreur de requête), l’absence n’est pas prouvée :
la marque d’émission est **préservée** et rien n’est renvoyé
automatiquement ; `actif.py` sort en code 5 et `staging.sh` le signale, le
relais opérateur vérifie le dépôt avant toute relance. Si l’envoi échoue et
que l’absence est prouvée, la clé reste en attente et la relance renvoie une
seule fois. L’attestation est réécrite en place, par un temporaire unique
créé en `0600`.

Si le courrier ne part pas (base indisponible), l’attestation reste écrite et
`staging.sh` le signale : le relais opérateur transmet alors le journal et
l’attestation à la main.

Les migrations de la base commune doivent être appliquées avant l’installation
du code, selon la procédure de [BASCULE.md](BASCULE.md). Les commandes de cette
page sont à exécuter par le responsable du déploiement après revue et
validation CI, une VM à la fois ; `controler` affiche le code installé, le
clone et `previous-sha` avant les unités.

**Serveur sans accès root : geste bureau après chaque coupure (#7365).** Un
`--absent manaty-mesh-1=…` n’est pas un état permanent : le canon §14 exige
qu’un hôte reporté soit rattrapé, et « la coupure suivante ne redescend jamais
sous ce commit ». La séquence ne peut pas le faire elle-même : en mode serveur,
`vm.sh` passe par `ssh root@$VM`, installe `/opt/ameesh` et écrit
`/root/.cache/ameesh` ; le compte de staging n’a pas de chemin root vers le
serveur. Le geste est donc celui du **bureau**, après chaque coupure, sous le
droit root permanent de la décision owner #219407 (#7372, jusqu’au 12/12/2026),
renouvelé jusqu’au 31/01/2027 par #254462 a et #254474 (#10401) ;
#215688 ne couvrait que #7152 :
depuis le compte de staging, avec son `BASCULE_ENV` (`VM` = adresse du serveur,
`PERSONAS_VM` vide), `deploy/mise-a-jour/vm.sh verifier`, `vm.sh installer
<commit attesté>`, `vm.sh redemarrer`, `vm.sh controler` ; `vm.sh retour` en cas
d’échec ; Postgres n’est jamais arrêté. Le commit visé est celui de l’attestation de staging de la release
(les VM d’agents le prouvent), jamais la tête de `main` ni une branche.

Deux gardes le déclarent. Le rapport de coupure nomme chaque hôte reporté, sa
raison et le tag non déployé (`REPORTÉ (…) — non déployé au tag …`). Et la
minuterie de release (`ameesh release tick`) envoie au bureau et au pilote,
**une fois par release**, l’alerte de retard de version
(`ameesh.staging_deferred`) : tag non déployé, hôte reporté, raison, dernière
preuve de staging de cet hôte et geste exact ; elle ne retient ni ne défait
aucune release. Un report du poste n’est jamais alerté (il se met à jour à son
retour). Si un chemin root permanent est un jour donné au compte de staging,
l’autre voie redevient possible : retirer `--absent` et laisser la séquence
attester le serveur à chaque coupure.

**Droit root permanent du bureau et déclaration du geste (#7372).** L’owner a
signé le 16/11/2026 la décision #219407 (option a) : droit root permanent du
bureau sur `manaty-mesh-1` pour ce seul geste, **jusqu’au 12/12/2026**,
révocable à tout moment ; à chaque coupure, les quatre étapes `vm.sh` puis le
retour au commit attesté en cas d’échec, chaque geste déclaré dans le rapport
de coupure et tracé ; Postgres n’est jamais arrêté. Aucun hôte, aucune décision
ni échéance n’est codé en dur : le droit se déclare dans la configuration de
release, sous `release.projects.<projet>.staging_rights` :

```json
{"gesture": "root", "beneficiary": "bureau", "host": "manaty-mesh-1",
 "lot": 7372, "decision": 219407, "option": "a", "expires": "2026-12-12"}
```

**Renouvellement (#10401).** Le 13/12/2026, l’owner a renouvelé ce droit jusqu’au
31/01/2027, même périmètre (décision #254462 a). Le libellé de #254462 ne nomme
pas le bénéficiaire, donc la garde le refuse. La décision #254474 (lot #10401)
reprend ce droit dans la clause ci-dessous. Une fois #254474 a signée, l’entrée
de configuration devient :

```json
{"gesture": "root", "beneficiary": "bureau", "host": "manaty-mesh-1",
 "lot": 10401, "decision": 254474, "option": "a", "expires": "2027-01-31"}
```

La décision n’est qu’une référence : à chaque passage, la garde la relit
(répondue, preuve d’owner vérifiée, non retirée ni remplacée) et refuse le
geste si elle ne l’est plus ou si l’échéance est passée. Le droit lui-même est
le **grant** porté par l’option signée, jamais `answer.option_label` ni la date
de réponse, qui ne sont pas couverts par l’empreinte : la garde lit l’option
dans `options` (signées) et la date de création signée, puis compare un à un le
geste, le bénéficiaire, l’hôte, le lot signé et l’échéance au texte signé. Le libellé d’un
droit root suit la clause « Droit <geste> [permanent] du <bénéficiaire> sur
<hôte> pour ce seul geste, jusqu’au <date> » ; un refus (« Refuser… », « Aucun
droit… ») ne l’accorde pas. Une option refusée, une décision étrangère, un hôte
différent ou une échéance prolongée au-delà du texte signé rendent le droit
inactif. Une révocation prend donc effet au passage suivant, sans nouvelle
release ; retirer l’entrée rend le geste à une décision par geste (§10). Une
entrée incomplète, une clé inconnue ou une date invalide refuse la
configuration.

Après les quatre étapes, le bureau déclare le geste depuis le compte qui les a
exécutées :

```sh
ameesh release catchup --project ameesh --host manaty-mesh-1 \
  --sha <commit actif relevé par vm.sh controler> [--result failed --note "…"]
```

`--actor` ne sert qu’à un humain à un terminal (`--actor human:<id>`) ; une
session liée n’agit que comme elle-même, et seul le bureau (rôle canonique)
déclare un `ok` — un autre agent est refusé.

La commande écrit l’événement partagé `staging.catchup` (hôte, commit actif,
tag attesté, résultat, auteur, décision) : c’est la trace. Le rapport de
coupure suivant nomme le dernier geste déclaré. La garde vérifie elle-même
l’ascendance du commit (le commit déclaré doit être le tag attesté ou un
descendant). Une déclaration n’est **pas** une preuve d’hôte : elle est saisie,
pas lue sur la machine, et l’alerte de retard reste « non prouvée » jusqu’à une
attestation de staging qui lit réellement l’hôte ; une déclaration `failed` ne
lève jamais l’alerte. En cas d’échec : `vm.sh retour`, puis un nouveau geste et
sa déclaration.

## Minuteries de rôle de l’observation GitHub (#3327)

L’observation GitHub (veille des tickets, relevé CI, projection des issues) est
portée par la minuterie d’un rôle élu, `mesh-design` par défaut, et non plus par
le seul service `ameesh-notify` de l’hôte désigné. Après `installer`, poser les
minuteries sur chaque VM candidate :

```sh
deploy/mise-a-jour/vm.sh agents timers
deploy/mise-a-jour/poste.sh timers        # sur le poste, autre candidat
```

`ameesh role timers --install` n’écrit rien sur un hôte qui n’est pas candidat.
Sur un candidat, il complète les seuls couples projet→dépôt manquants depuis
les cartes `github_watch` du canon (`nexlink` → `manaty/nexlink` sur une VM qui
n’avait que `ameesh`), après sauvegarde `config.json.role-timers.bak` et sans
écraser un mapping existant ; `--no-sync` le désactive. Le reste de la clé
`github` (`workflows`, `base`, `exclude_terms`) reste à copier à l’identique
depuis la configuration de l’observateur historique : le relevé CI de Nexlink a
besoin de `base: [develop]`. Ce n’est pas un secret ; le jeton `GH_TOKEN` reste
dans `notify.env`. Le drop-in posé fait exclure à `ameesh-notify` les passes
portées par les minuteries (`--skip issues,github-watch,ci,alerts`) : la prise
reste dans le service, GitHub, la CI et la livraison des alertes passent par
la minuterie du rôle. #3383 : la minuterie `alerts` exige sur chaque candidat
la clé `notify` de l’owner (route `ntfy`, jeton dans `notify.env` en 0600),
identique d’un candidat à l’autre : le responsable du rôle et
`notify.default_human` doivent y avoir un canal `ntfy` ou `slack` utilisable
(`desktop` et `app` ne comptent pas) ; sinon `timers` et `controler`
nomment l’humain et la raison en avertissement, sans échouer (#3402, canon
§3 : un secret absent ne fait pas retomber le staging en arrière). Un
candidat sans route ne porte pas la passe `alerts` : si le bail lui échoit,
l’un des candidats routés l’exécute (#3568, `role run --pass alerts`), et
`ameesh role status` le nomme.

`controler` (`vm.sh agents controler`, `poste.sh controler`) repose d’abord
les unités avec le CLI installé (`ameesh role timers --install`), arrête les
boucles résidentes encore vivantes de N et prouve leur mort
(`boucles-residentes.py`), puis exécute `ameesh role timers --check` et échoue
sur une minuterie absente, désactivée, hors d’état (contenu différent) ou un
drop-in manquant ; un retour vers N-1 reste ainsi vert après les boucles
résidentes de N (#11710). Voir
[EXPLOITATION.md, « Pose automatique »](EXPLOITATION.md#pose-automatique--ameesh-role-timers-3327).

## Release automatique aux coupures (#2448)

Pour les correctifs fusionnés qui retiennent plusieurs lots entre deux
coupures, voir [le relevé et le geste staging hors créneau](STAGING-ATTENTES.md).
La coupure conserve le contenu actif si sa candidate verte est plus ancienne.

À 11:00 et 23:00 (Europe/Paris), la tête de `main` est taguée et déployée en
staging sans agent. Le calendrier n'est pas écrit dans une unité systemd : il
vient du bloc mécanique du canon compilé (`processus/mecanique.yaml`,
`mechanics.cutoffs`), lu au commit exact du canon appliqué. Sans ce document,
la commande refuse — aucun repli sur une heure locale.

**Configuration de l'hôte opérateur** (pc-smichea seulement) :

```json
"release": {
  "host": "pc-smichea",
  "projects": {
    "ameesh": {
      "repo": "/home/ameesh/work/ameesh",
      "target": "main",
      "github": "manaty/ameesh",
      "report": "smichea",
      "staging_timeout_s": 39600
    }
  }
}
```

`repo` est un clone dédié du projet, propre et à jour (le service y crée un
worktree de version, pousse la cible et lance `deploy/mise-a-jour/staging.sh`
depuis un worktree du commit publié). `staging` est facultatif (défaut
`deploy/mise-a-jour/staging.sh`, relatif à `repo`). `window_s` (défaut 1800)
borne le retard toléré après une coupure ; `lock_wait_s` (défaut 3600) borne
l'attente du verrou d'écriture de la cible. `version_bump` vaut `level` (le
plancher de `scripts/version-level.py`, appliqué par le pilote pour #2448) ou
`patch` (dérogation explicite) ; un niveau `major` n'est jamais publié sans
go owner. Le **coupeur** reste sur le poste ; quand il est éteint, le staging
des VM peut être lancé à la main depuis une VM (bureau-goal) avec le même
`BASCULE_ENV` — `HOTE_LOCAL` y nomme la VM, jamais `pc-smichea` —, ce qui
atteste les quatre VM et reporte le poste à son retour (`#3848`).

**Activation** (une fois, par l'opérateur) :

```sh
install -m 0644 deploy/systemd/ameesh-release.service \
                   deploy/systemd/ameesh-release.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ameesh-release.timer
ameesh release calendar                # prochaine coupure et canon lu
ameesh release cutoff --dry-run        # plan, notes, aucun effet
```

**Alerte « créneau manqué » (#2601)** : le même tick relit la cadence des
paquets (`packets.cutoffs`) et réveille le composeur et le pilote quand un
créneau passe sans paquet alors que des lots sont prêts (voir
[ORCHESTRATEUR.md](ORCHESTRATEUR.md)). Sans bloc `packet_watch`, rien ne
tourne : un #2601 fusionné reste éteint (canon §5). Le bloc s'ajoute à côté de
`release`, sur l'hôte opérateur seulement ; aucune unité de plus :

```json
"packet_watch": {
  "host": "pc-smichea",
  "projects": {
    "ameesh": {
      "notify": ["<composeur>", "<pilote>"],
      "grace_s": 900,
      "target": "main",
      "repo": "/home/ameesh/work/ameesh"
    }
  }
}
```

`repo` est requis quand l'hôte n'a pas de bloc `radar` (cas de pc-smichea) :
sans lui, chaque tick échoue sur la liste calculée (`project 'ameesh' is in
neither radar.projects nor packet_watch.projects.ameesh.repo`). Le clone de
`release.projects.<projet>.repo` convient : il n'est lu qu'à travers un clone
jetable `--shared`. `target` évite de dépendre de `origin/HEAD`. Vérification
après l'ajout :

```sh
ameesh release packet-watch --dry-run      # grace, busy, served, nothing-ready, would-alert… ; jamais error
journalctl --user -u ameesh-release -n 5   # une ligne « packet-watch ameesh: … » par tick
```

**Retirer le coupeur d'un hôte** : retirer son bloc `release`, jamais couper
`ameesh-release.timer`. Le packet-watch tourne dans le tick même sans bloc
`release` (le tick affiche `release: off` puis exécute le packet-watch seul) ;
désactiver la minuterie arrête aussi la fusion automatique des paquets — le
geste du 24/10 14:31Z sur agents-2. `ameesh doctor` signale un hôte
`packet_watch` dont `ameesh-release.timer` n'est pas actif, ainsi qu'un dépôt
`radar.projects.<projet>.repo` auquel il manque une tête gelée (checkout non
fetché, désignation au gel impossible). Le tic du composeur a sa propre
minuterie, `ameesh-paquet-horaire.timer`, posée sur chaque candidat du bail :
`ameesh doctor` avertit aussi quand elle est active sans projet résolu
(`radar.projects.<p>` ou `packet_watch.projects.<p>.repo`), car la relève
composerait alors sans projet déclaré (la liste calculée du composeur ne s'y
résout pas, #5537).

**Ce que fait un tick** : il prend `B`, la tête de la cible si la CI du
commit exact est verte, sinon le plus récent commit vert de la chaîne
first-parent (un commit de release `[skip ci]` hérite de l'état de son premier
parent). Il calcule le niveau de version (`level <dernier tag> B`), génère
`docs/versions/<version>.md` depuis les manifestes des paquets fusionnés (lots
inclus et écartés), puis crée `V` sur `B` : version + notes, `[skip ci]`, avec
le trailer `ameesh-release:`. Si la cible vaut encore `B`, `V` part en
fast-forward ; sinon un commit de fusion `M = merge(main, V)` porte la version
et les notes sur la tête courante, sans réécrire `main`. `V` et l'étiquette
`v<version>` partent dans **une seule poussée atomique**, sans force : un rejet
donne un seul recalcul, puis un rapport. Le staging déploie **le tag** (le
contenu vert `V`), jamais la tête de `main`, puis crée la release GitHub. Un
retour automatique de l'hôte en échec est celui de `staging.sh`. Le rapport
part à l'owner (`report`) avec la version, les lots, les écarts et la santé par
hôte ; il est aussi écrit sous `~/.local/state/ameesh/release/reports/`.

**Idempotence** : l'état local
(`~/.local/state/ameesh/release/state.json`) évite de reprendre une coupure
déjà faite ; les faits durables sont l'étiquette et l'attestation
`actif-<sha>.json`. Une étiquette créée à la coupure ou après, une release
GitHub manquante ou un staging interrompu sont **réconciliés** au tick suivant
sans publier une seconde version. La release prend le **même** bail d'écriture
que le train (#2446), `land.lock_key(project, 'main')`, avec un owner propre et
sans partage d'epoch ; elle attend qu'il soit libre dans sa borne avant la
poussée atomique, puis le rend. `staging.sh` refuse deux séquences simultanées
(code 75, `staging.lock`).

**Preuve** : le journal `~/.local/state/ameesh/mise-a-jour/staging-<date>.jsonl`,
l'attestation `actif-<sha>.json` (quatre VM et sonde de courrier remise, plus le
poste quand il est en ligne ou le champ `reportes` sinon) et le rapport JSON du
tick. Depuis une VM, cette attestation est écrite sur `HOTE_OUTILS` et
`actif.py` dépose aussi une forme compacte dans le journal partagé
`ameesh_events` (type `staging.attested`) ; le poste qui fait la coupure la
relit sans ssh et la matérialise dans son état local (#3981). Aucune prod : le
staging n'est pas une release de prod (canon §14), un go owner reste requis
pour la prod.

La recette PgBouncer autorise aussi `ameesh-agents-3` sous l’utilisateur
`ameesh`. Depuis #6054, elle dimensionne chaque hôte sur le pic mesuré par
#5983 (4,6 clients par persona) et sur la capacité d'admission `max_agents` de
la fiche d'hôte du canon : `ameesh-agents-1` 72+16 (plafond 88, pour 19),
`ameesh-agents-2` 80+16 (96, pour 20), `ameesh-agents-3` 40+8 (48, pour 10)
et `pc-smichea` 24+8 (32). Si ces quatre hôtes passent exclusivement par ces
pools, leur budget cumulé reste de 264 sous les 297 sessions ordinaires du
serveur (300 moins 3 réservées au superutilisateur), soit une marge de 33.
Avant une bascule, le contrôle porte sur `max_agents`
(`check --max-agents N` : N × 4,6 ≤ `max_db_connections`), pas sur le nombre
de personas installées. Le `max_agents` 27 du poste est périmé (aucun siège
exécuteur depuis le 28/10, #133454 a) : un lot compagnon dans `manaty/home`
l'abaisse à ≤ 32/4,6 = 6.

Au relevé en lecture seule du bureau du 27/10/2026 vers 11:00Z (courrier
#150697), seul `pc-smichea` disposait de PgBouncer, plafonné à 80 à l’époque ;
les trois VM d’agents se connectaient directement à Postgres. Les connexions
observées pour ameesh étaient respectivement de 60 sur agents-1, 50 sur
agents-2, 14 sur le poste et 0 sur agents-3 ; ce relevé ponctuel ne borne pas
leur croissance. Le budget théorique de la recette ne plafonnait donc pas la
flotte déployée à ce relevé. Cette modification n’installe aucun pool et ne
redimensionne aucune installation ; une installation ultérieure exige de
vérifier aussi les connexions directes et les autres clients du serveur.

### Suivi indépendant et exécutant élu du staging (#4880)

Avant toute modification d'hôte, `staging.sh` écrit un événement partagé
`staging.sequence`, avec un identifiant d'exécution. Chaque étape publie dès
son début l'étape, son heure et le verdict par hôte ; les sorties, commandes et
secrets restent hors de ce suivi. Le lanceur publie aussi un battement
(`STAGING_BATTEMENT_S`, 120 s) et son dernier progrès, étape ou runner.

Chaque hôte porte `installed` : faux tant que sa trace `installer ok` n'a pas
prouvé l'installation de la cible, vrai ensuite, puis de nouveau faux dès qu'un
retour est tenté : `retour ok` réinstalle la version précédente, `retour ko`
laisse l'hôte dans un état incertain qui ne prouve pas la cible, et
`controle-retour` ne la remet pas. Un `verifier/ok` de preflight n'est donc pas
une installation ; le détail d'alerte compte « N installé(s) sur M hôte(s) »,
distingue le retour arrière effectué et vérifié, le retour appliqué mais non
vérifié (contrôle en échec ou encore attendu) et le retour en échec, et dit
« préflight seul » quand aucune installation n'a commencé (#5691, #5706).

Le battement lit l'état du lanceur dans `/proc` : un lanceur zombie ou
disparu l'arrête, au lieu de continuer à publier. `STAGING_BATTEMENT_S` doit
être un nombre fini et positif ; une valeur nulle, non numérique ou infinie
refuse la séquence avant le premier publish et toute mutation. Une étape close
garde son heure de début (`started`) dans sa ligne de journal, donc le snapshot
suivant affiche ce début et non la fin.

Le retard (#5425) se juge sur ces preuves : sans battement ni progrès depuis
`STAGING_SILENCE_S` (900 s), ou lanceur vivant sans progrès depuis un plafond
de tour (`STAGING_PLAFOND_TOUR_S`, 1800 s) plus cette marge, réduite à
`STAGING_SILENCE_S` une fois passée l'échéance de l'hôte :
`STAGING_BASE_HOTE_S` (900 s) + runners × plafond de tour. Le redémarrage du
poste ne signale pas ses runners : seule cette échéance le juge
(`STAGING_RUNNERS_DEFAUT`, 20). Ce budget par hôte (10 h 15 avec 20 runners)
reste un **seuil d'alerte**, jamais une borne d'arrêt.

Une seule fonction de surveillance (#5450), `staging_watch.Monitor`, lit ce
même verdict dans les deux lanceurs : l'exécutant élu
(`staging_executor`) et la release synchrone (`run_staging`). Elle n'arrête
la séquence que si `overdue()` rend encore une raison **15 min après la
première alerte** : l'opérateur voit ainsi l'alerte avant le geste. L'arrêt
est un TERM au groupe, puis un KILL après 5 min. Le piège TERM de
`staging.sh` **ne tente pas** le retour dans cette fenêtre : un retour refait
son redémarrage glissant (jusqu'à 30 min par hôte) et ne tiendrait pas dans la
grâce. Il écrit dans le worktree conservé l'étape ouverte
(`.retour-apres-arret` : hôte, étape, `previous-sha`, outil, journal) et
s'arrête. Son `EXIT` ne publie **aucun état terminal** : le snapshot partagé
`staging.sequence` reste `running`, ce qui tient la garde
(`staging_watch.in_flight`) même quand son flock local tombe avec le
processus ; un second démarrage est refusé tant que le superviseur n'a pas
publié `failed`. Le même chemin s'applique à un TERM hors superviseur (arrêt
systemd de l'unité, `kill` d'un lancement manuel) : le snapshot reste
`running` et la trace dit « arrêt demandé par la surveillance » même si aucune
surveillance ne l'a jugé ; l'opérateur prouve alors l'arrêt des unités et du
retour, puis reprend avec `STAGING_PREVIOUS_RUN`. Le superviseur qui a tué le
groupe (`staging_executor.tick` ou
`run_staging`) attend/arrête d'abord les unités
`poste-maj-staging-<pid>-*` survivantes, puis rejoue le retour comme une
**étape à part, hors du groupe tué** (`staging.sh --retour-sur-arret`) :
`retour` puis `controler` pour une étape `installer` ou `retour` ; pour une
étape `redemarrer` interrompue, `redemarrer` puis `controler`, sans retour
`previous-sha` (le redémarrage est idempotent et reconnaît puis lève le drain
#2152 laissé par le `vm.sh` tué : jeton du même hôte et PID mort seulement —
une pause tenue par un `vm.sh` vivant ou posée depuis un autre hôte reste une
pause étrangère, jamais levée). Garde du staging et worktree tenus jusqu'à
« retour ok » / « reprise ok » ou l'échec. Sa borne est sa propre durée
(`return_timeout_s`, 30 min) et le temps restant avant le
`TimeoutStartSec=11h30` des unités (`service_timeout_s`, 41400 s) ; il ne
tente pas le retour s'il reste moins d'une minute. Un retour en échec, hors
délai, ou un superviseur tué par systemd fait remettre au pilote la marche
manuelle (`vm.sh agents retour`, `poste.sh retour`), l'hôte restant sur son
`previous-sha` ; pour une étape `redemarrer` laissée par un superviseur tué,
le tick suivant rejoue la reprise (`redemarrer` puis `controler`) après preuve
de quiescence avant de reprendre la séquence, et ne remet la marche manuelle
(`vm.sh agents redemarrer`) qu'en cas d'échec. La garde n'est libérée et
l'échec publié qu'après. La release
synchrone (`run_staging`) ne publie `failed` qu'après la même preuve ; sinon
elle laisse le snapshot `running` et son `TransientReleaseError` nomme la
garde conservée. Un arrêt
demandé sous `--sans-retour` (migration non additive) ne lance aucun retour :
le courrier existant donne le rollback SQL d'abord, puis la remise de code.
La raison d'`overdue()` est enregistrée dans la demande et le snapshot
`staging.sequence` ; aucun « remis » n'est écrit sans trace `retour ok`.

`STAGING_TIMEOUT_S` (39600 s, 11 h) devient le **secours global** d'un
lanceur qui ne publie aucun battement ; il ne juge plus une séquence qui bat.
Les unités `ameesh-release`, `ameesh-release-nexlink` et `ameesh-staging`
sont bornées à `TimeoutStartSec=11h30min`, sous les 12 h entre deux coupures :
une séquence figée ne chevauche jamais la coupure suivante. Le plancher de
`STAGING_BATTEMENT_S` est de 1 s (une valeur plus petite refuse la séquence
avant toute mutation).

La passe ordinaire d'alertes lit ces événements depuis la base : un lanceur
tué, figé ou privé de réseau n'a pas besoin de survivre pour que le retard soit
signalé au pilote. Une sortie sans
attestation reste `unattested`, jamais `completed`. Un sous-ensemble demandé
explicitement se termine `partial` et publie l'attestation partielle des seuls
hôtes actifs (#10564), sans prétendre attester le mesh ; une attestation
partielle ne solde ni une demande en échec ni un run `completed` dans les
alertes ou l'exécuteur (au mieux `partial`).

Le chemin avec relève utilise `ameesh.staging_executor` : la demande vit dans
`staging.request`, et un service utilisateur dédié l'exécute depuis un arbre
git du commit exact. L'agent qui soumet la demande ne lance aucun SSH de
déploiement dans son tour. Installer `deploy/systemd/ameesh-staging.service`
et `.timer` sur **chaque candidat**, dans le gestionnaire utilisateur du
compte qui détient les accès de déploiement, avec une configuration privée
`~/.config/ameesh/staging-executor.json`, par exemple :

```json
{
  "key": "mesh-staging",
  "project": "ameesh",
  "role": "mesh-design",
  "candidates": ["candidat-a", "candidat-b"],
  "repo": "/chemin/du/clone-dedie",
  "github": "manaty/ameesh",
  "target": "origin/main",
  "bascule_env": "/chemin/prive/bascule.env",
  "arguments": ["--sans-poste"],
  "timeout_s": 39600,
  "start_timeout_s": 300,
  "return_timeout_s": 1800,
  "service_timeout_s": 41400,
  "quiescence_probe": ["/chemin/du/clone-dedie/deploy/mise-a-jour/quiescence-staging.sh"],
  "venv_update": {
    "venv": "/chemin/du/compte/.local/share/ameesh/venv",
    "package": "/chemin/du/paquet-operateur-scelle",
    "work": "/chemin/du/compte/staging/venv-auto",
    "python": "/usr/bin/python3"
  }
}
```

**Une demande par commit (#9567).** Une demande `failed`, `cancelled`, ou
expirée après un refus, reste l'alarme de son commit : `submit` (donc chaque
passe de release) la nomme et n'en émet jamais une nouvelle pour le même
commit, si bien qu'un préflight repassé au vert ne déploie rien en
coulisse. Une demande expirée qu'aucun candidat n'a prise est rouverte sous
le même identifiant. La cause corrigée, la reprise est explicite, sous le
bail d'exécution, avec la même demande (et la quiescence de la tentative
précédente) :
`python -m ameesh.staging_executor --config ~/.config/ameesh/staging-executor.json resume <demande> --reason "…"`.
Un commit suivant reçoit sa propre demande.

Rien dans l'unité ni dans cette procédure ne nomme un compte (#5494) : `~`
et `%h` sont le dossier personnel du compte qui exécute l'unité, le compte
des runners ou un compte dédié, selon la décision owner sur les détenteurs
de la clé de déploiement (#5484 ; la décision #184823 retient un compte
dédié, `ameesh-staging`, sur ameesh-agents-1 et ameesh-agents-2, avec sa
propre clé et sa copie du DSN). Ce compte porte, chez lui :
`~/.config/ameesh/env` (accès à la base), la configuration privée ci-dessus,
`bascule_env` (0600, dossier 0700), le clone dédié et le venv de
l'exécutant. Le linger du compte est actif (`loginctl enable-linger`), et
les commandes `systemctl --user` se lancent dans **sa** session.

**Venv de l'exécutant.** `ExecStart` vise `%h/.local/share/ameesh/venv`, le
venv stable de `bascule.py` (#1969) : ses lanceurs lisent le lien
`venv-courant` au démarrage puis exécutent le binaire du venv versionné
`venv-<sha7>`. Sous le compte des runners, c'est le venv que
`vm.sh agents installer` bascule à chaque staging de l'hôte, y compris
quand l'exécutant déploie son propre hôte. Il survit à cette bascule :
`activer` ne fait que renommer le lien, et le processus en cours garde son
chemin concret ; le ménage garde tout `venv-<version>` qu'un processus vivant
nomme (`/proc/*/cmdline`), donc celui de l'exécutant et de ses enfants ;
`redemarrer` ne relance que `ameesh-runner-agent@*`, jamais
`ameesh-staging` ; `staging.sh` tourne depuis l'arbre du commit demandé, pas
depuis le venv. Le passage suivant de la minuterie démarre sur le nouveau
venv. Sous un compte dédié, `%h` n'est plus `/home/ameesh` : `vm.sh` ne
touche pas ce venv, et le compte dédié ne doit jamais exécuter celui des
runners (les tours d'agents peuvent l'écrire, ce qui contournerait
l'isolement de la clé). Il garde son propre venv, même disposition, préparé
depuis son clone dédié (`bascule.py preparer` puis `activer`). Sa première
pose est un geste opérateur, posé avec les accès ; ensuite, c'est l'exécutant
qui le tient à jour (#7164, ci-dessous). La qualification lit la version
réellement lancée (`venv-courant` et `MainPID`), jamais celle qu'on croit
installée.

**Chaque bascule réépingle l'exécutant (#7212).** `activer` et `retour`
réécrivent, dans la configuration privée du compte
(`~/.config/ameesh/staging-executor.json`, ou le fichier nommé par
`--staging-config`), les seules entrées `expected_sha256` qui nomment le venv
changé : un chemin `venv-<version>` passe au venv vivant, un chemin stable
`venv-courant/…` garde sa racine. La clé suit le chemin réellement lancé,
version Python comprise (`lib/python3.12` → `lib/python3.13`), et l'empreinte
est recalculée avec la même règle que l'exécutant (arbre du paquet,
`__pycache__` exclu). Les autres entrées (sonde de quiescence, scripts) ne
bougent pas. Le calcul et le contrôle se font **avant toute mutation**
(adoption, rename, lanceurs) ; un refus (entrée sans correspondance dans le
nouveau venv, JSON illisible, fichier d'un autre compte) laisse la bascule et
la configuration intactes. Un échec d'écriture ramène le lien au venv
précédent sans avoir retiré les lanceurs de la version quittée : la bascule et
son épingle sont un seul geste. La mise à jour automatique #7164
en hérite ; une bascule manuelle du venv de l'exécutant doit donc se faire
avec le `bascule.py` du commit posé, sous le compte (c'est ce qui manquait au
geste du 13/11 01:1xZ, qui a laissé l'épingle sur `venv-97285a0`).

**Mise à jour du venv par l'exécutant (#7164).** Sans elle, un correctif de
l'exécutant (#7053) restait sans effet : rien ne déclenchait ni ne signalait
le geste. Le bloc `venv_update` de `~/.config/ameesh/staging-executor.json` est
nécessaire pour activer cette mise à jour automatique, notamment sous un
compte dédié. Lors de l’installation sur chaque candidat, renseigner les
chemins absolus du venv de ce compte, de son paquet opérateur scellé et du
dossier de travail ; vérifier que le paquet est présent et lisible par ce
compte avant d’activer la minuterie :

```json
"venv_update": {
  "venv": "/home/ameesh-staging/.local/share/ameesh/venv",
  "package": "/home/ameesh-staging/staging/packages/L2-review-<sha>-<date>",
  "work": "/home/ameesh-staging/staging/venv-auto",
  "python": "/usr/bin/python3"
}
```

Sans ce bloc, la configuration est acceptée, mais chaque passe rend
`venv_refresh.state = unconfigured` : elle ne met pas le venv à jour. Sous
un compte dédié, `vm.sh` ne le met pas à jour non plus. Dès que la version
vivante reste en retard, l’alerte `staging_executor_stale` reste levée tant
que le venv n’a pas rejoint la version attendue ; un tick de candidat porte
aussi `unconfigured` (#7750), pour qu’un candidat qui ne complète jamais de
passe ne reste pas muet. Ajouter le bloc ne lance pas une mise à jour
immédiate : celle-ci suit la prochaine passe `completed` ou, sur un candidat
au repos, le tick suivant (#7750). `bascule.py` réépingle les entrées
`expected_sha256` existantes, mais ne crée jamais `venv_update` et ne devine
pas le paquet opérateur.

`package` est le paquet opérateur scellé de la dernière pose manuelle
(`requirements-staging.lock` et `wheelhouse/`) ; `work` est un dossier du
compte (`0755` au plus). Après chaque passe `completed`, une fois
l'enregistrement terminal écrit et dans le même bail, l'exécutant, sur la voie
scellée (#5711) et jamais l'index :

1. ne fait rien si `venv-courant` nomme déjà le commit déployé (`current`),
   laisse tel quel un venv déjà au-delà (`ahead`), et refuse une divergence
   (avance seulement) ;
2. dérive le paquet du commit (`venv-staging.py deriver`) : roues et
   épinglages du dernier paquet posé (`work/paquet-courant`) repris tels
   quels, seule la roue `ameesh` reconstruite hors réseau depuis le commit
   avec le setuptools verrouillé, puis produit son manifeste scellé
   (`produire --scelle`). Une dépendance nouvelle ou changée fait échouer
   l'installation `--require-hashes` de cette production : la dérivation est
   alors reprise depuis le paquet opérateur `package`. Après un tel
   changement, l'opérateur refait donc ce paquet à la main au même chemin, et
   la passe suivante le prend sans autre geste ;
3. `bascule.py preparer` avec les quatre options verrouillées et `activer
   --precedent <version vivante>`, pris comme les outils de l'étape 2 dans
   l'arbre du commit déployé ; `activer` réépingle `expected_sha256` sur le
   nouveau venv dans le même geste (#7212) ;
4. lance `venv-courant/bin/python -I -m ameesh.staging_executor --help` :
   un échec est un `retour` (`rolled back`, qui réépingle sur le venv
   précédent) ; un succès fait de ce paquet
   `work/paquet-courant` et retire les plus anciens.

Le processus en cours garde son venv ; la minuterie suivante démarre le
nouveau. L'enregistrement terminal de la passe porte `venv_refresh` =
`running` (avec son heure) : l'alerte ne lit pas l'ancienne version comme
une mise à jour manquée pendant ce travail, sauf s'il dure plus de deux
heures sans résultat. Le résultat va dans un second enregistrement :
`venv_refresh` (`installed`, `current`, `ahead`, `unconfigured`,
`rolled back`, ou `refused` avec l'étape et sa raison) et `executor_venv`
(`running`, la version de ce processus, et `live`, celle du lien). Chaque
passe porte aussi `executor_venv` dès sa prise.

**Interpréteur hôte mis à jour (#9685).** Une mise à jour de sécurité de
`python3.x` change les octets derrière le lien `bin/python` du venv vivant sans
toucher un seul fichier du venv : le manifeste scellé et les `expected_sha256`
décrivent l'ancien binaire, et toute demande était refusée en empreinte. Avant
les empreintes, chaque tick compare le `bin/python` du venv vivant (et du venv
stable) au `python` configuré ; quand c'est le **seul** écart, l'exécutant
reconstruit le venv du **même commit** sous
`venv-<commit7>-<sha256(interpréteur)[:7]>`, depuis un worktree du commit
vivant et par la voie scellée ci-dessus, puis `activer` réépingle la
configuration et la passe reprend sur les empreintes relues. Le processus en
cours garde son chemin concret ; `bascule.py` n'accepte ce suffixe que s'il
égale l'empreinte de l'interpréteur mesurée dans le manifeste, jamais un nom
libre. Tout autre écart reste le refus d'empreinte ordinaire ; une
reconstruction impossible bloque la demande avec `interpreter: …` (alerte
urgente). La politique hôte (exclure `python3*` d'`unattended-upgrades` ou
fenêtrer ces mises à jour) reste une proposition, non appliquée.

**Un candidat au repos se prépare aussi (#7750).** La mise à jour ci-dessus
ne suivait qu'une passe `completed` : un candidat qui ne détenait jamais le
rôle n'en faisait aucune et restait sur la version posée par l'opérateur ;
élu, il aurait servi un ancien lecteur du canon et un canon en retard. Chaque
tick d'un candidat qui ne détient pas le rôle (le détenteur garde le chemin
d'avant : il va directement à une demande et met à jour après sa passe, pour
qu'aucune construction de roue ne retarde un déploiement) lit la dernière
passe `completed` de sa clé et prépare son propre venv par la même
voie scellée (#5711), après contrôle de la CI du commit à la forge (#5500) et
seulement en avance (`ahead` : un venv déplacé à la main au-delà du dernier
déploiement est laissé tel quel). Le worktree temporaire des outils est
retiré ensuite. Le résultat est publié dans `staging.executor` avec
`venv_refresh` ; un refus est réessayé après quinze minutes, pas à chaque
minute. Une fois le nouveau venv lancé (le tick suivant), le canon de ce
candidat suit son remote (`canon_refresh` dans le même événement), au plus
toutes les cinq minutes ; un `canon_ref` épinglé n'est jamais déplacé par un
tick — le déploiement staging le fait suivre (#8109), et à défaut l'opérateur
le monte après avoir rattrapé le venv (geste manuel, `bascule.py` du commit
posé, puis `canon check`).

`staging_executor_stale` part quand la dernière passe `completed` d'un
exécutant laisse `live` sur un autre commit que celui déployé, quand un
staging attesté depuis par une autre voie en descend, ou quand le champ
manque (exécutant antérieur à #7164 : la première pose qui porte #7164 reste
le geste opérateur ci-dessus). Chaque tick publie aussi la version qu'il
exécute dans `staging.executor` (#7259, aussitôt qu'elle change) : publiée
après la dernière passe sur le même hôte, c'est elle que l'alerte lit, si
bien qu'une pose faite après cette passe ne déclenche plus de fausse alerte ;
le texte de l'alerte nomme la source lue (tick ou passe), et « not recorded »
ne reste que sans aucune lecture. #7750 : l'alerte lit également le tick d'un
candidat qui n'a **jamais** complété de passe, par hôte, contre le commit de
la dernière passe complétée de sa clé ; `staging_canon_stale` fait de même
pour son `canon_ref`. #8138 : pour une même (clé, hôte), c'est le relevé le
plus récent qui fait foi — une passe lit son `canon_ref` à son début, avant
l'étape canon-executant qui peut avancer l'épingle (#8109) ; la pulsation
fraîche suivante le remplace, et une pulsation antérieure ne masque jamais
une passe plus récente. Un exécutant en retard sur un candidat n'est donc plus
invisible : il est nommé avec son hôte, sa version lancée et la cause
(`unconfigured`, `refused`, etc.). Un tick écrit **avant** la passe
complétée qui a nommé le déploiement n'est pas encore lu (#7818) : il ne
pouvait pas voir ce commit, seul le tick suivant le peut ; l'alerte attend
donc ce tick au lieu de paraître à chaque coupure.

**Garde de démarrage du staging (#6806).** Le service de l'exécutant élu
n'est admis que si son contexte et son environnement public sont ceux de
l'élection : uid 980, nodename `ameesh-agents-1` ou `ameesh-agents-2`, acteur
`ameesh:staging`, home `0700`, parents de configuration non inscriptibles par
le groupe ni les autres, et `~/.config/ameesh/bascule.env` régulier `0600` à
lien unique dont le contenu complet est épinglé par `ENV_SHA`. La garde et son
drop-in sont désormais du code du dépôt, plus du code d'hôte hors dépôt :

* `deploy/mise-a-jour/staging-startup-guard.py` (sha256 `4bde802e…`) ;
* `deploy/mise-a-jour/systemd/ameesh-staging-10-native-actor.conf` (sha256
  `ce3ed09c…`), qui pose `AMEESH_OPERATEUR=ameesh:staging` et l'`ExecStartPre`
  de la garde dans `~ameesh-staging/.config/systemd/user/ameesh-staging.service.d/` ;
* `deploy/mise-a-jour/garde-staging.py`, l'installateur.

`vm.sh agents installer` envoie ces pièces **depuis le poste** (la version
de la garde est celle du checkout de `vm.sh`, comme `bascule.py`) vers
`/root/.cache/ameesh/garde-<pid>` (0700), puis exécute l'installateur en root
à sa dernière étape : le code posé ne vient jamais de
l'arbre du compte `ameesh`, qu'un tour d'agent peut écrire. L'installateur
fait ensuite tourner la garde sous le compte dédié : la pose n'est déclarée
réussie que si elle rend 0. Un hôte sans compte `ameesh-staging` (AG3) rend 3
et l'étape est un saut attendu ; le dossier d'envoi est retiré dans tous les
cas. Aucun service n'est démarré ni arrêté par la pose ; le drop-in ne
s'applique qu'au prochain démarrage de l'unité.

Une édition manuelle de `bascule.env` fait refuser l'installation, par un
refus nommé qui affiche l'empreinte attendue et lue. Le **chemin de mise à
jour du hash** est la revue puis l'autorisation explicite :

```sh
GARDE_ACCEPTER_BASCULE=1 deploy/mise-a-jour/vm.sh agents installer <ref>
```

L'installateur réécrit alors `PUBLIC_ENV` (donc `ENV_SHA`) dans la copie
installée ; le drop-in, inchangé, n'est pas reposé. La même autorisation se
donne directement à l'installateur par `--accepter-bascule`, et son
sous-commande `pin --accepter-bascule` ne réécrit que `PUBLIC_ENV`. Sans
autorisation, un fichier qui diffère du versionnement est refusé et rien
n'est posé. L'installateur expose aussi `verifier` (faire tourner la garde
installée) et `--a-blanc` (montrer sans modifier) pour un opérateur qui
l'exécute sur l'hôte. Le refus du service reste « Elected staging startup
refused: actor or protected configuration ».

La copie versée est celle du dossier #5495 (celle d'AG2) ; son identité avec
la garde **en service** sur AG1 n'est pas prouvée par ce lot. À la première
pose, le bureau compare le sha256 de la garde installée à l'attendu
`4bde802e…` et le consigne, avant de considérer l'identité acquise. Un retour
de code ne retire pas la garde : elle est l'infrastructure d'hôte, et son
retrait éventuel est un geste manuel distinct, hors de ce lot.

Les candidats sont des noms d'hôtes de configuration, jamais des constantes
du code. Ils doivent avoir le même `key`, le même rôle élu, accès à la base,
un clone dédié contenant le commit demandé et les accès de déploiement
validés (`bascule*.env`, clés et droits nécessaires). Cette documentation
ne place aucun secret et ne prouve pas que ces accès existent.

La minuterie passe chaque minute ; seul l'hôte qui détient le bail vivant
du rôle commence une tentative. Un second bail partagé, renouvelé avec une
échéance monotone locale, protège l'exécution pendant un changement de rôle.
Une demande en attente qui n'est pas prise dans `start_timeout_s`, un refus
de reprise ou un échec lève une alerte urgente au pilote.

Conditions d'activation (#5500), fermées en cas de doute, car la base est
partagée avec les agents du même rôle et toute demande qui y est lue est une
entrée non fiable :

- **rien de lu ni d'exécuté n'est inscriptible par un autre compte** : le
  venv et le paquet `ameesh`, le dossier de la configuration (ameesh et
  `staging-executor.json`), le clone dédié (tout son arbre, `.git` compris),
  `bascule_env`, la sonde de quiescence et ses scripts, `git`, `bash` et
  chaque dossier du `PATH` appartiennent au compte exécutant (ou à root) et
  ne sont inscriptibles ni par le groupe ni par les autres, dossiers parents
  compris ; le service fixe son `umask` à `022`, et le worktree de la
  tentative est revérifié avant de lancer son script. Un refus ne fait aucun
  geste, pas même la reprise d'une tentative précédente, et lève l'alerte
  `staging_interrupted` au pilote (avant la lecture de la configuration, le
  refus est dans le journal de l'unité et la demande expire) ;
- **la CI du commit demandé est lue à la forge** avant tout geste root, sans
  jeton (dépôt public `github`, API REST anonyme) : le dernier run de
  `tests.yml` a réussi et aucun run push/PR n'a échoué, ou l'arbre est celui
  d'une tête de paquet verte (suite `ci-full-<tête>` de sa PR, §11 bis) ; un
  commit de release `[skip ci]` hérite de son premier parent. Rouge, absente,
  en cours ou illisible (quota anonyme compris) : refus, la demande reste en
  attente et la forge est relue au plus toutes les 5 min. Un dépôt privé
  exigerait un jeton de lecture, nouveau détenteur de secret soumis à une
  décision owner ;
- **les empreintes de la sonde et du notifier sont consignées** (#5665) :
  avant chaque passage qui traite une demande, et avant tout geste d'hôte
  (reprise comprise), l'exécutant lit en entier et hache en SHA256 le
  programme `quiescence_probe`, chaque script absolu qu'il reçoit en
  argument, et le notifier de ses alertes : `QUIESCENCE_NOTIFIER` (celui de
  `bascule_env`, que la sonde source, l'emporte sur celui de l'unité ; les
  formes littérales `NAME=…`, `export`, `readonly`, `declare -x` sont
  admises et `unset NAME` l'efface, toute autre ligne active qui le nomme
  étant un refus, #5669), sinon le python de la sonde
  (`QUIESCENCE_PYTHON`, défaut `~/.local/share/ameesh/venv/bin/python`) et
  le paquet `ameesh` de son venv (une empreinte de l'arbre, caches
  `__pycache__` exclus ; tout l'arbre du paquet est vérifié, pas seulement
  sa racine, #5669). Elles vont dans la demande (`fingerprints`), donc
  dans la tentative et son résultat. Fichier illisible ou introuvable :
  refus `fingerprint: …`, sans aucun geste. La clé facultative
  `expected_sha256` de `staging-executor.json` (chemin absolu → SHA256)
  fait refuser toute empreinte différente, ou un chemin déclaré que la
  séquence ne lance pas ; absente, on consigne sans refuser. Cette épingle
  suit le venv vivant (#7212) : une bascule de l'exécutant la réécrit dans
  le même geste (voir « Venv de l'exécutant »), un chemin stable
  `venv-courant/…` est admis et garde son chemin, l'empreinte étant
  recalculée. Le réépinglage ne couvre que le changement de venv : un octet
  modifié dans le venv courant reste refusé.

**La sonde de quiescence suit la release (#11284).** L'épingle
`expected_sha256` de la sonde pouvait rester cohérente avec un clone dédié
figé : le clone n'avançait plus et l'ancienne sonde `quiescence-staging.sh`
(antérieure à #9984, sans `arrete_burst`) refusait un hôte burst arrêté, sans
qu'aucun refus d'empreinte n'alerte. Désormais, à chaque tick d'un candidat au
repos, avant les empreintes d'une demande, et après chaque passe `completed`,
l'exécutant fait suivre le clone dédié du dernier commit déployé : arbre propre
exigé, avance rapide ou commit égal seulement (un clone déjà au-delà est laissé
tel quel, une divergence ou des modifications locales sont refusées sans
mutation), `git checkout --detach <sha>`, puis recalcul des empreintes des
entrées `expected_sha256` situées sous le clone (sonde et scripts) depuis les
objets git de ce commit, et réécriture atomique de la configuration privée
(mode conservé) ; si l'écriture échoue, le clone est ramené à son commit
précédent. Les autres entrées (venv, chemins hors clone) ne bougent pas ; une
sonde hors du clone rend `outside-repo` et n'est pas touchée. Le résultat est
publié dans `probe_refresh` (passe `completed` ou tick de candidat au repos) et
chaque tick porte aussi `probe` (`in_repo`, `clone_head`, `expected`,
`actual`) : l'alerte `staging_executor_stale` part si le clone n'est pas au
commit déployé ou si l'épingle diffère du fichier (tick postérieur à la passe
`completed`), et `ameesh doctor`, lancé sous le compte d'exécution, affiche un
avertissement `staging` si la configuration locale, le clone et l'épingle de
cet éventuel compte divergent (lecture seule, sans changer le verdict). La
garde reste active : un octet modifié à la main dans la sonde est toujours
refusé par `fingerprints`.

Pour débloquer immédiatement un staging arrêté avant que ce code ne soit
déployé (cas 2.51.16, clone resté à 1.61.0), l'opérateur ou le pilote, dans
la session du compte d'exécution sur le candidat élu, hors de toute séquence en
cours, avance le clone et ré-épingle la sonde en un geste avec le code du
commit déployé (venv vivant ou arbre) :

```sh
python3 -m ameesh.staging_executor \
  --config "$HOME/.config/ameesh/staging-executor.json" \
  repin-probe SHA_COMPLET_A_DEPLOYER
```

Le JSON rendu vaut `installed` (clone avancé et/ou épingle réécrite),
`current`, `ahead`, `outside-repo`, `unconfigured`, ou `refused` avec sa raison
(aucune mutation en cas de refus) ; la commande sort 1 sur un refus. Le
`SHA_COMPLET_A_DEPLOYER` est celui de la release en attente (par exemple le
SHA de la demande `pending`/`running` ou `git -C <clone> rev-parse
origin/main`) ; s'il manque au clone, la commande tente un fetch unique. Après
`installed`, le tick suivant relit la configuration, `fingerprints` accepte la
nouvelle sonde et la demande bloquée repart ; vérifier `probe` dans
l'événement `staging.executor` suivant.

Le programme `quiescence_probe` doit prouver l'arrêt de l'ancien exécutant
et de ses opérations distantes, y compris les unités transitoires du poste.
Il reçoit `STAGING_PREVIOUS_HOST` et `STAGING_PREVIOUS_RUN`, et ne rend zéro
qu'après preuve de leur arrêt. Un PID local absent ou un bail expiré ne
suffit pas : les SSH et unités distantes peuvent survivre. Sans programme,
avec un résultat négatif, ou avec des accès manquants, la reprise refuse
toute modification et publie son blocage. L'arbre source d'une exécution
qui perd son bail est conservé.

La sonde versionnée `deploy/mise-a-jour/quiescence-staging.sh` (#5494) lit
la topologie de `staging.sh` dans `bascule_env` (`HOTES_STAGING`, sinon les
`bascule-*.env` et `SERVEUR_SSH`) et interroge chaque hôte en root, par ssh,
avec un collecteur en lecture seule. Elle rend 0 seulement si : sur l'hôte
précédent, aucun processus ne reste dans un groupe `ameesh-staging.service`
(tous comptes ; sur l'hôte courant, l'exécutant appelant et la sonde sont
permis), aucun processus ne nomme l'arbre `ameesh-release-staging-<run>-`,
aucun `staging.lock` n'est tenu, aucun `.retour-apres-arret` n'attend dans
un arbre conservé du run (ce retour n'est écrit que sur cet hôte : marche
manuelle) ; sur chaque VM de la topologie, aucune session ssh root venue de
l'hôte précédent et aucune opération de `vm.sh` (bascule, paquet) n'est en
cours ; aucune unité `poste-maj-staging-*` ne vit sur l'hôte précédent, ni
sur le poste s'il est déclaré (`QUIESCENCE_SSH_PC_SMICHEA`) et joignable.
Elle ne termine rien : arrêter une séquence au milieu d'une étape laisserait
un hôte à mi-parcours. L'arrêt est le geste de l'opérateur
(`systemctl --user stop ameesh-staging.service` sur l'hôte précédent) ou de
la surveillance. Hôte précédent ou cible injoignable, rapport incomplet :
1, sans mutation, et une alerte au pilote et au bureau (`NOTIF_QUIESCENCE`),
une par run et par raison ; la reprise attend que l'opérateur prouve
l'arrêt (la sûreté passe avant la relève en 5 min, écart consigné sous
#5484). Options dans `bascule_env` : `QUIESCENCE_SSH_<HOTE>` (cible ssh, par
exemple une clé à commande forcée), `QUIESCENCE_ADRESSES_<HOTE>` (adresses
sous lesquelles les VM voient l'hôte), `QUIESCENCE_ABSENTS` (hôtes que la
séquence ne touche jamais, comme ses `--absent`). Le clone dédié se place à
trois niveaux au plus sous le dossier personnel (par exemple
`~/staging/ameesh`) : la sonde y cherche les arbres conservés.

**Copie du canon de l'exécutant (#7053).** L'exécutant lit les fiches d'hôtes
et les règles dans **sa** copie du canon : la racine `canon` (ou la première
entrée de `canons`) de la configuration ameesh du compte d'exécution
(`~/.config/ameesh/config.json` ou `AMEESH_CANON` dans `~/.config/ameesh/env`,
par exemple `~ameesh-staging/canon`, un clone de `manaty/home`), à la
révision `canon_ref` (défaut `origin/main`), jamais celle du compte des
runners. Chaque enregistrement de la passe porte le commit lu (`canon_ref`) ;
`staging_canon_stale` part quand la tête du canon des agents a plus d'un jour
d'avance (#5727).

Aucun runner ne tourne sous ce compte : c'est l'exécutant qui tient sa copie à
jour. À la fin de chaque passe `completed` (séquence quiescente, bail encore
tenu), il récupère la tête distante dans `refs/ameesh/staging-canon-candidate`
(`fetch --refmap=`, sans toucher la référence lue), la charge et la valide à
ce commit (les erreurs de `ameesh canon check`), puis avance la référence lue
(`refs/remotes/origin/main`) d'un seul `update-ref` à comparaison, en avance
rapide seulement. Le résultat va dans l'enregistrement (`canon_refresh` :
`installed`, `current`, `pinned` pour un `canon_ref` fixe, `absent`, ou
`refused` avec sa raison) et `canon_ref` y est relu après coup. Un refus
(check rouge, fetch en échec, historique réécrit, référence déplacée pendant
le check) laisse la copie intacte et fait partir `staging_canon_stale` aussitôt,
raison comprise, sans attendre le seuil d'un jour. L'arbre de travail et `HEAD`
du clone ne sont pas lus (seul l'objet de la révision l'est) et ne bougent pas.
Une passe `partial`, `failed` ou bloquée ne touche pas la copie.

Geste manuel de l'opérateur (aucune passe `completed` à venir, ou refus à
lever après correction), dans la session du compte d'exécution, sur le
candidat élu, hors de toute séquence en cours :

```sh
(
  set -eu
  CANON=~/canon          # la racine canon lue par ce compte
  git -C "$CANON" fetch --no-tags --refmap= origin \
    +refs/heads/main:refs/ameesh/staging-canon-candidate
  ANCIEN=$(git -C "$CANON" rev-parse refs/remotes/origin/main)
  NOUVEAU=$(git -C "$CANON" rev-parse refs/ameesh/staging-canon-candidate)
  git -C "$CANON" merge-base --is-ancestor "$ANCIEN" "$NOUVEAU"
  ~/.local/share/ameesh/venv/bin/ameesh canon check \
    --canon "$CANON" --ref "$NOUVEAU"
  git -C "$CANON" update-ref refs/remotes/origin/main "$NOUVEAU" "$ANCIEN"
)
```

Le sous-shell s'arrête à la première commande en échec (`set -e`) : le
`update-ref` ne se lance qu'après un fetch réussi, une avance rapide et un
`canon check` qui rend 0 (il est plus strict que le chemin automatique : les
erreurs du registre de l'hôte le font aussi échouer), et seulement si
`origin/main` n'a pas bougé entre-temps. L'alerte se tait à la prochaine
passe qui traite une demande (son enregistrement porte le nouveau commit).

**`canon_ref` épinglé (#7164).** L'installation des candidats AG1 et AG2
épingle `canon_ref` sur un SHA dans `~/.config/ameesh/config.json`, et le
compte n'a aucun accès à `manaty/home` (décision du pilote du 13/11 :
l'épinglage reste, sans nouvelle clé). Aucune passe ne déplace alors la copie :
`canon_refresh` vaut `pinned`, et `staging_canon_stale`, passé le seuil d'un
jour, nomme l'épinglage et renvoie à ce geste, jamais à « la prochaine passe ».
Le geste de montée, sur le candidat élu puis l'autre, hors de toute séquence
(minuterie arrêtée pendant le geste, relancée après) :

1. `S` = SHA de `main` de `manaty/home`, lu à la forge avec l'accès de
   l'opérateur (`gh api repos/manaty/home/commits/main --jq .sha`) ;
2. un bundle contenant `S`, tiré d'un clone frais de la forge (jamais de la
   copie des agents), `git bundle verify` ; posé `0600` chez le compte ;
3. dans la copie du compte : `fetch` du bundle vers
   `refs/ameesh/staging-canon-candidate`, `rev-parse` = `S`,
   `merge-base --is-ancestor <ancien pin> S`, `ameesh canon check --canon
   <copie> --ref S` (venv de l'exécutant) code 0, puis
   `update-ref refs/remotes/origin/main S <ancien>` ;
4. `config.json` : `canon_ref` passe de l'ancien pin à `S` (copie de
   l'ancien fichier gardée), puis relu.

Le SHA fait foi, pas le transport : seule la comparaison avec la forge compte.
La passe `completed` suivante porte `canon_ref` = `S` (`canon_refresh` =
`pinned`) et l'alerte se tait. Le rafraîchissement automatique de #7053
demande au contraire une clé de déploiement en lecture seule sur
`manaty/home` pour ce compte (nouveau secret : deux familles de relecture,
créée par le bureau) et `canon_ref` remis à `origin/main` ; tant qu'elle
n'est pas décidée, l'épinglage et ce geste restent la règle.

**Montée au déploiement (#8109).** La séquence staging, sur chaque VM
d'agents, après les minuteries et avant les contrôles, fait suivre l'épingle
de l'exécutant sans geste opérateur : le root de la séquence lit
`refs/remotes/origin/main` du canon des agents de **cet** hôte
(`/home/ameesh/canon`, ou la racine `canon` de leur configuration), en fait
un bundle, l'ouvre dans la copie du compte d'exécution sous
`refs/ameesh/staging-canon-candidate`, refuse une tête dont l'ancienne
épingle n'est pas un ancêtre (pas d'avance rapide), la valide avec le
`ameesh canon check` du venv de l'exécutant, avance
`refs/remotes/origin/main` en avance rapide, puis déplace `canon_ref` d'une
écriture atomique (ancien fichier gardé en `config.json.avant-8109`). Rien
n'arrête l'exécutant : une passe concurrente lit un fichier complet, avant ou
après le geste, et la suivante voit la nouvelle épingle. Un refus est tracé
`canon-executant non-concluant` avec sa raison et **ne retient ni l'hôte ni
la séquence** : l'alerte `staging_canon_stale` reste le témoin. La
séquence tourne depuis l'arbre du commit demandé : l'étape est active dès
la première séquence qui vise un commit la contenant. Le geste manuel
ci-dessus reste pour un refus à lever et pour un candidat qu'aucune
séquence ne déploie.

**Écrivains concurrents de `config.json` (#8109).** Le remplacement atomique
garantit un fichier complet, pas une mise à jour conditionnelle : tout
écrivain de la configuration de l'hôte prend un `flock` exclusif sur
`<config>.lock` pour **tout** son cycle relire-modifier-remplacer. Le helper
de montée, `role_timers.sync_github_projects` et le `switch`/`rollback` de
`pgbouncer-host.py` suivent cette convention ; le helper attend le verrou
jusqu'à 10 s puis refuse (état nommé), et son retour arrière ne réécrit
l'ancienne version que si le fichier porte encore exactement les octets qu'il
vient d'écrire. Le rollback PgBouncer ne remet que la clé qu'il a changée
(`dsn`, valeur d'origine conservée à côté de la sauvegarde complète) : une
épingle `canon_ref` posée entre-temps n'est jamais annulée. Un écrivain qui
ignorerait le verrou reste détecté par la relecture intégrale avant écriture,
sans jamais recevoir un fichier tronqué.

Une fois la configuration et les accès approuvés, l'opérateur active les
services sur les candidats et soumet un SHA complet :

```sh
systemctl --user enable --now ameesh-staging.timer
python3 -m ameesh.staging_executor \
  --config "$HOME/.config/ameesh/staging-executor.json" submit SHA_COMPLET
```

`ameesh-staging.service` est une unité `app.slice`, hors du cgroup du tour.
Vérifier son `ControlGroup`, son journal et les événements partagés lors de
la qualification réelle. Pour la release automatique, renseigner
`release.projects.<projet>.staging_executor` avec le chemin de ce JSON : la
coupure soumet la même demande et attend l'attestation partagée au prochain
passage. Sans cette option, le chemin historique reste synchrone dans
`ameesh-release.service` et bénéficie du suivi indépendant de `staging.sh`.

Les deux voies ne se chevauchent pas (#4885). Le verrou `flock` de
`staging.sh` ne vaut que pour un hôte, et le bail d'exécution ne couvre que
l'exécutant élu ; le début de **chaque** séquence (exécutant élu, lancement à
la main depuis n'importe quel hôte, release synchrone) passe donc par une
écriture exclusive du premier événement `staging.sequence`, sous verrou
consultatif de la base : tant qu'une autre séquence est `running`,
`staging.sh` sort en 75 sans rien modifier, et l'exécutant élu publie
l'attente (`another staging sequence running`, alerte au pilote) sans geste
d'hôte, puis reprend la demande au passage suivant. L'échéance d'une
séquence alerte le pilote mais ne libère pas l'exclusion : rien ne termine un
`staging.sh` lancé à la main à cette échéance, et il peut encore modifier
des hôtes. Seuls un état terminal ou `STAGING_PREVIOUS_RUN=<run>` la lèvent,
pour une séquence dont l'arrêt est prouvé : l'exécutant la pose après sa
sonde de quiescence ; l'opérateur qui relance à la main, ou qui débloque la
release synchrone (elle attend en `ReleaseBusy` d'ici là), ne la pose
qu'après la même vérification. La séquence remplacée est alors close en
`failed`, dans la même transaction. Un début est toujours une nouvelle
séquence : un identifiant déjà présent dans le journal (`STAGING_RUN_ID`
hérité ou réutilisé, même terminé) est refusé en 75, sinon deux lanceurs qui
le partagent passeraient tous deux.

Le retour du premier hôte puis la reprise par un second candidat sont
testés avec des hôtes simulés. La qualification physique et la mise en place
des accès sur plusieurs hôtes restent des opérations distinctes : ne pas
confondre ces tests avec une relève effectivement installée.
