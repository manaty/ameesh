# #9721 — préparation et inscription d'AG2 (ameesh-agents-2, 78.232.60.1) pour l'adaptateur VM — v4.2, AUCUN GESTE

Lot jumeau de #8554 (AG1), parent #8029. **Base : dossier AG1 v3.19**, branche manaty/ameesh `dossier/8554-ag1`, tête 1f13c7d34. Les corrections des relectures v3.x sont reprises telles quelles (voir § 0 bis). Carte canon `hotes/ameesh-agents-2.md` : manaty/home#344, fusionnée en 56d114f, à la tête relue 677fcb9. Feu écrit de mesh-design : #242532, 03/12 10:1xZ.

Rédigé par le bureau (BG) le 03/12 (v1 ; v2 après l'avis cx2 #242561 et les réponses de mesh-design #242566 ; v3 après l'avis impl-03 sur 08b097c63 ; v4 : garde hook, décision mesh-design #242606 ; v4.1 : restes impl-03 #242618), sans aucune commande distante, root, sudo ni docker, et sans courrier.

Code de référence **M = 4a3e9dac52202af1c1b79f923ee86eda1958bc6d** (tag v1.84.0). C'est la version du venv actuel du worker BG.

## Résumé de relecture (pour ameesh-cx2 et mty-amh-impl-03 : deux familles, comme pour #8554)

- **Objet.** Même pose que pour AG1 (G1-G10 sur AG2, puis BG, puis le passfile copié d'AG3), avec trois ajouts :
  1. la partie hub devient une **extension** de la pose d'AG1 (`hub-ag2`, gestes H7-H9) : aucun compte ni aucune clé n'est créé ;
  2. une partie **`uuid`** lit les UUID dans les métadonnées de la VM, en lecture root sur AG2, sans secret cloud ;
  3. l'activation est outillée : `pre-activer`, sous agent et en lecture, produit un reçu daté de 15 min ; `activer`, en root BG, fusionne l'entrée validée par `vm_adapter.enrollment()`.
- **Demande de mesh-design (#9721).** Avant le premier drainage, la relève du rôle élu mesh-design (et des autres rôles dont AG2 est candidat) doit être en place.
  - Elle est contrôlée en lecture par `releve_roles` (E15, v2) : pour chaque rôle, un autre candidat au canon qui est soit en ligne et prêt (`role status --json` : ready et fresh), soit inscrit dans `enrollment.json`, donc réveillable. Le contrôle est fermé par défaut.
  - Un écart est un **STOP dans `pre-activer`**, donc pas d'activation.
- **Enveloppeur hub.** `hub-ag2` exige l'enveloppeur v3.17 d'AG1 (`AMEESH_REPLICATION_NOM` et `sortir --pour ameesh-agents-1`), puis le réécrit pour deux noms, avec les mêmes options. Le comportement d'AG1 est inchangé.
- **Veille simultanée d'AG1 et d'AG2** : c'est le repos voulu (« hub seul au repos », décision owner du 21/11, mesh-design #242566 (2)), donc il n'y a **pas de garde**. En contrepartie, l'enveloppeur **ne passe jamais `--sans-sauvegarde`** et **refuse** cet argument (rc 2, avant `mode-veille`, donc la VM reste allumée). C'est prouvé à la pose (`hub-ag2`) et par le test `veille`.
- **Disque.** E7b : 9,98 Gio libres (mesh-design). La partie `menage`, à blanc par défaut, se joue avant `ag2` pour viser au moins 12 Gio.
- **Scripts.** Tout est à blanc par défaut, et `--apply` est explicite. La syntaxe est vérifiée par `bash -n` sur les quatre scripts, et `sim-chemins-h6.sh` passe 13/13.

## 0. Ce qui change depuis la pose AG1 (92b8c240 → v1.84.0, `deploy/vm-adapter` et `deploy/serveur/replication`)

| Fichier | Changement (lots) | Effet sur la pose |
|---|---|---|
| `commandes/vm-commande.py` | #9645 : budget par étape du retour, `PREVIOUS_BOOT_BUDGET_S = 2.5`, santé rejouée en entier avant ready | Aucun : c'est le fichier BG du worker, déjà à 1.84.0. Le schéma de `cible.json` est inchangé (mêmes clés que `cible.example.json`). |
| `remote/checks/health.py` | #9638 (drain aux prises fermées), #9577 (relève, pause) | Il est posé tel quel depuis M. C'est le correctif que l'on veut sur la nouvelle cible. |
| README §5 et §controles-vm | #9623 : le staging compare les copies root `/opt` au commit déployé | Après la pose, AG2 portera une trace `controles-vm`. Un `retard` = repose par le bureau. |
| `enrollment.example.json`, README « Mode veille » | #8557 : argv `entrer <nom>`/`sortir <nom>`, `sortir --pour <nom>`, marques et dettes **par hôte**, verrou du hub sans attente | Partie `hub-ag2` ; `standby_*_argv` d'AG2 = `… -- 10.77.0.1 entrer|sortir ameesh-agents-2`. |
| `serveur/replication/noeuds.conf` | AG2 = `10.78.0.12 standby oui non 90` | Préalable `hub-ag2`, et H6(b) éventuel sur 10.78.0.12/32. |
| README « Déclarer le hook » (#7656) | Inchangé | Le hook est **sur la carte canon** (`policy.lifecycle_hook`), déjà fusionné par #344. Il n'y a **rien à poser dans la configuration d'AG2** (voir E16). |

**Garde (v4/v4.1, mesh-design #242606, impl-03 #242618).** La garde, c'est l'**absence** de `lifecycle_hook` sur la carte d'AG2 entre la pose et `activer`. La carte exigée est celle de la **PR manaty/home de garde #349** (dev5, tête c6da0e77, non fusionnée à la rédaction ; mesh-design #242625), une fois fusionnée (et pas seulement 56d114f). Son SHA de fusion, inconnu à la rédaction, est passé par `SHA_GARDE_9721`. `carte_hook` fait d'abord un `git fetch origin main` (lecture ; échec = STOP), puis exige HEAD = origin/main **après** ce fetch (suivi distant à jour), que le SHA soit un ancêtre de cette tête, et qu'à ce SHA la carte soit sans hook (cx2 #242626 B2). Sans ce SHA, c'est un **STOP explicite**. E15 reste à `pre-activer`.

## 0 bis. Reprise de #8554 v3.19

**Repris tels quels**, cible = AG2 :
- `set -Eeuo pipefail` et trap ERR nommant la ligne et la partie (v3.8/v3.9) ;
- arguments passés à `R*`/`RH` par `set --` protégé en `%q` (v3.12) ;
- journald : `Storage=auto` avec `/var/log/journal` présent = persistant, sans grep fatal (v3.8) ;
- `Match all` terminal admis avant 55- (v3.7) ;
- `ForceCommand none` non compté (v3.x) ;
- H6 : règle pg_hba **effective** (`pg_hba_file_rules`, IPv6 écartée, cas non décidables = STOP), insertion avant la règle concurrente, reload prouvé par `pg_conf_load_time`, connexion réelle de vm_probe depuis la cible (`preuve_ag2`) et restauration capturée (v3.2 à v3.6) ;
- retour de H6 ligne par ligne ;
- partie `bg` (v3.11) ;
- `sim-chemins-h6.sh` : rejoué au banc sur la version AG2, 13/13 chemins conformes et preuve SSL en t/f.

**Sans objet pour AG2**, ces parties sont déjà posées et partagées, donc retirées :
- `hub-pare-feu` (H0 #9601, :22 BG→hub déjà ouvert) ;
- `bg-hub` (clé `hub_vm-veille` et `known_hosts_hub` déjà sur BG, dont l'absence est contrôlée par `bg` = STOP) ;
- `hub` (H1-H5 : compte, clé forcée et drop-in `vm-veille`) ;
- `hub-enveloppeur` (v3.16) et `hub-enveloppeur-sortir` (v3.17), dont `hub-ag2` **exige** la présence (`AMEESH_REPLICATION_NOM=manaty-mesh-1` et `sortir --pour ameesh-agents-1`) et qu'il garde dans l'enveloppeur étendu ;
- `ag1-health` (v3.18) : AG2 reçoit directement le `health.py` de v1.84.0 ;
- `QUESTION-OWNER-TEMPS2.txt` : il n'y a pas de temps 2 distinct. La partie hub est un seul geste, `hub-ag2`, couvert par la même décision.

**Ajouts propres à AG2** :
- M = v1.84.0 ;
- `PROBE` obligatoire, avec la cible et l'entrée rendues avec la sonde ;
- `uuid` (métadonnées) ;
- `hub-ag2` (H7-H9 : extension, avec la preuve de version v3.17b reprise : MV = fichier du dépôt ⊇ `SHA_8557`) ;
- `releve_roles` (E15) et STOP dans `pre-activer` ;
- `activer` ;
- E7b (disque), E11 (méthode de choix de la sonde), E16 (carte et hook), E17 (pose hub d'AG1) ;
- retour : `activer` et `hub-ag2` (remise des 3 fichiers d'avant), sans jamais toucher aux pièces hub partagées.

## 1. Écarts à lever EN LECTURE avant la pose

Ils sont lus par `releve` (AG2, AG3, BG, canon) et `releve-hub` (hub), sans effet même avec `--apply`.

E1 à E10, E12 et E13 sont repris d'AG1 à l'identique, cible = AG2. Les points propres à AG2 suivent.

| # | Écart | Lecture | Conséquence |
|---|---|---|---|
| E3 | AG2 réplique synchrone (`application_name` = ameesh-agents-2, priorité 90) | `releve-hub` : liste `ANY 1 ("ameesh-agents-1", "ameesh-agents-2")`, flux, retard, marques et dettes | Liste différente, AG2 hors flux, ou une marque déjà posée = STOP et note au lot |
| E4 | journald d'AG2 | Comme pour AG1 | Drop-in G4 = **256M** (mesh-design #242566 (1c)) |
| E7b | **Disque d'AG2** : 9,98 Gio libres (mesh-design #242566) | `df /` dans `releve` et `menage` | Seuil dur **10 Gio** (préalable `ag2`, STOP) ; **12 Gio est une cible affichée par `menage`, jamais bloquante**. Partie **`menage`**, séparée et à blanc par défaut : a) caches pip/uv de l'utilisateur ameesh (environ 3,1 G) ; b) worktrees classés par l'outil L73 (`ameesh housekeeping`, #9642 livré dans v1.84.0), qui garde tout worktree ayant des commits non poussés (aucune heuristique propre) ; résultat consigné au lot |
| E11 | **Sonde** : une persona réellement placée sur AG2 | `releve` liste les runners actifs d'AG2 | Méthode de choix ci-dessous. La sonde n'est **pas fixée** dans les pièces (`__SONDE_AG2_A_CHOISIR__`) ; `PROBE` est obligatoire pour `ag2`, `bg`, `pre-activer` et `activer` |
| E15 | **Relève des rôles élus** (demande de mesh-design) | `releve_roles`, voir ci-dessous | Écart = STOP de `pre-activer` |
| E16 | **Garde hook** (mesh-design #242606, avis cx2 B1) | `carte_hook` : canon synchronisé (HEAD = origin/main lue), carte `hotes/ameesh-agents-2.md` lue à origin/main | Entre la pose et `activer`, la carte doit être **SANS** `lifecycle_hook`. Ce retrait se fait par une PR home séparée, écrite par un autre agent. Une carte **avec** hook, un canon non synchronisé après `git fetch origin main`, un fetch en échec, ou `SHA_GARDE_9721` absent ou hors du canon (fusion de manaty/home#349), est un **STOP** dans `ag2`, `bg` (garde lue sous agent), `hub-ag2`, `pre-activer` et `verifier-recu`. Sans hook, aucun drainage d'AG2, ni manuel ni automatique, n'envoie de demande à l'adaptateur pendant la pose |
| E17 | Pose hub d'AG1 **présente** | `releve-hub` : empreintes et droits des 5 fichiers, noms acceptés, `sortir --pour` oui/non, sudoers, ligne `noeuds.conf` d'AG2, marques et dettes | Un fichier absent = STOP (`hub-ag2` étend, il ne crée pas). `ameesh-agents-2` déjà accepté = STOP |

**E11, méthode de choix de la sonde (en lecture).** Parmi les personas à runner actif sur AG2 (`releve`), prendre une persona qui :
- **n'est pas** un rôle élu (mesh-design, orchestrateur, auditeur) ni le composeur ;
- n'est placée **que** sur AG2 (fiche `placements/` du canon), pour qu'au réveil la sonde ne puisse pas tourner ailleurs ;
- est une DeepSeek native à tours courts (mty-amh-impl-05 à 08, deepseek1 ou deepseek6, sous réserve du relevé) ;
- a un courrier livré dans les 24 h.

On la fixe par `PROBE=…`. Cette valeur entre dans `cible.json` (partie `bg`) et dans l'entrée d'inscription (`activer`), puis on la consigne au lot.

**E15, relève des rôles élus.** Le canon à 56d114f donne `candidats: [ameesh-agents-2, ameesh-agents-1]` pour **mesh-design, orchestrateur et auditeur**. Le hub `manaty-mesh-1` (`capacity: services`, `max_agents: 0`) ne porte aucun rôle : il porte la base et les baux par lesquels l'autre candidat réclame le rôle.

`releve_roles` (v2 : avis cx2 #242561 B1 et règle de mesh-design #242566 (3)) est **fermé par défaut**. Il rend 0 seulement si tout est prouvé positivement ; toute erreur est nommée et compte comme un écart :
- **canon** : `~/canon` présent, dépôt git lisible, HEAD ⊇ 56d114f. Aucun rôle candidat sur AG2, ou mesh-design absent, est un écart (canon inattendu) et jamais « rien à relever » ;
- **pour chaque rôle** : au moins un **autre candidat dans le canon**, ET cet autre candidat est :
  - soit **en ligne et prêt** : `ameesh role status ROLE --json` lu sous ameesh sur AG2 rend 0 et un seul objet ; `name` vaut le rôle ; le rôle n'est pas `stopped` ; le candidat est présent avec `ready = true` **et** `fresh = true`. Une candidature fraîche et prête est publiée par le runner vivant du rôle ;
  - soit **inscrit** dans `enrollment.json` de BG (lisible, `enabled = true`, l'hôte dans `targets`), donc réveillable par l'adaptateur ;
- **erreurs** : une erreur ssh, de commande ou de JSON sur `role status` est nommée. Seule l'inscription peut alors prouver la relève. AG1 non inscrit **et** drainé ou non prêt est un **STOP**.

`ameesh hosts` n'est plus lu par ce contrôle : le critère de mesh-design (prêt ou réveillable) le remplace. Son format sera relevé au premier passage à blanc (`releve`), à titre d'information.

**Drainage automatique d'AG2 (corrigé en v2, mesh-design #242566 (3)).** Depuis #8421, quand le canon déclare un hôte `capacity: services`, `elected_guard()` (`src/ameesh/host_idle.py:65`) renvoie **cet hôte** (le hub) comme garde des rôles élus, et non plus le détenteur et sa réserve. AG2 **se drainera donc automatiquement**, même candidat de rang 1 de mesh-design, d'orchestrateur et d'auditeur. Les rôles élus peuvent dormir et sont réveillés par l'adaptateur (#8028). D'où E15 : avant tout drainage, un autre candidat doit être prêt ou réveillable.

**Garde hook (v4, mesh-design #242606).** Tant qu'AG2 n'est pas inscrit, la carte est **sans** `lifecycle_hook` : le drainage automatique ne peut pas partir (`no lifecycle hook`), et un drainage manuel reste sur le chemin L232e. Le hook est remis en **dernier geste**, après l'inscription et la vérification du reçu, au feu de mesh-design. E15 reste contrôlé dans `pre-activer`, puis recontrôlé au geste par `verifier-recu`, car c'est le premier moment où un drainage devient possible.

## 2. Gestes root

### AG2 (route : clé générale `agent@bureau-goal` → `root@AG2`)

G1 à G10 sont identiques à AG1 (`pose-AG2-vm-operator.sh ag2`), à M = v1.84.0 :
- compte `vm-operator` ;
- `/opt/ameesh-vm-adapter` (src, venv, `remote/vm-remote.py`, `checks/health.py`, `checks/venv-processus.py`) ;
- états ;
- journald (si nécessaire) ;
- clé dédiée `ag2_vm-operator` forcée, avec le drop-in sshd 55 et `reload` sous session tenue ;
- sudoers `poweroff --no-block` ;
- cartes (DSN `10.78.0.10:5432`, schéma et base d'AG3) ;
- ACL `--x` ;
- unités utilisateur `ameesh-vm-health`.

G8 copie le passfile d'AG3 (`passfile-de-ag3`), avec seulement `hôte:port` réécrits.

**Particularité.** mesh-design et le composeur tournent sur AG2. Le `reload ssh` et l'installation des unités ne touchent pas leurs runners, mais un **créneau hors coupure** est requis (10:00Z/22:00Z ± 30 min, et hors CI de paquet).

**Lecture root sur AG2 (partie `uuid`).** `curl http://169.254.42.42/conf?format=json` (métadonnées Scaleway). On contrôle `name`, `zone`, puis le format UUID de `id` et `project`. Le résultat est écrit dans `~/.local/state/ameesh/operators/9721-ag2/entree.json` (0600 agent), **jamais affiché**.

L'alternative est l'API Scaleway via `scaleway.json`, en root BG : c'est la route d'AG1, et elle demande une mention dans la décision.

### HUB manaty-mesh-1 (route root `HUB_SSH` nommée par la décision ; `bash -s` sur l'entrée standard)

**Préalables :**
- nœud primaire ;
- `MV` root non inscriptible, qui connaît `--pour` ;
- veille `mode=actif` ;
- `ameesh-agents-2` candidate dans `noeuds.conf` ;
- pose d'AG1 présente et AG2 encore non accepté ;
- `sshd -t`.

**Gestes :**
- **H7** Réécrire `/usr/local/sbin/ameesh-mode-veille` (root 0755) :
  - liste fermée `ameesh-agents-1 | ameesh-agents-2` ;
  - `entrer|sortir` → `mode-veille.sh <verbe> --pour <nom> --raison "vm-adapter #8029 #8554 #9721"` ;
  - `ATTENTE_*=40`.
- **H8** Réécrire `ameesh-mode-veille-ssh` : quatre `SSH_ORIGINAL_COMMAND` exacts.
- **H9** Réécrire `/etc/sudoers.d/ameesh-vm-veille` : quatre argv exacts, `NOSETENV`, `visudo -cf` avant et `visudo -c` après.

**Ordre de pose :** le sudoers d'abord (c'est un sur-ensemble), puis l'enveloppeur, puis le répartiteur. Les trois anciens fichiers sont gardés dans `OPS/avant/`, avec `avant.sha256`.

**Contrôle sans effet :** l'enveloppeur doit refuser (rc 2) `entrer ameesh-agents-3`, `sortir manaty-mesh-1`, `etat x` et `entrer` sans hôte. Sinon on revient aux fichiers d'avant. La clé forcée de `vm-veille` et le drop-in `55-ameesh-vm-veille.conf` sont **inchangés**, donc aucun `reload ssh` n'est nécessaire.

**H6(b)**, *seulement si la règle pg_hba **effective** pour vm_probe@ameesh depuis 10.78.0.12 n'est pas SCRAM, ou est absente* (relevé `releve-hub` R2, puis preuve par connexion réelle depuis AG2 ; même mécanique et même script que pour AG1 v3.19) : `hostssl ameesh vm_probe 10.78.0.12/32 scram-sha-256`, insérée avant la première règle concurrente, puis `reload` prouvé.

### BG

- **Sous agent :**
  - `cle` : la paire `ag2_vm-operator` seule. La clé `hub_vm-veille` existante est réutilisée, et l'absence de ce fichier est un STOP ;
  - `uuid` (voir plus haut) ;
  - `pre-activer`.
- **En root BG** (décision, trace `bg-docker-trace`) :
  - **B1** `ssh/ag2_vm-operator.key` en agent 0600, `cmp`, puis `shred` de la source ;
  - **B2** `ssh/known_hosts_ag2`, depuis l'entrée ed25519 de confiance du `known_hosts` d'agent pour 78.232.60.1 ;
  - **B3** `cibles/ameesh-agents-2.json`, la pièce avec `probe_agent` = `PROBE`, contrôlée contre `SHA256SUMS` ;
  - **contrôle** : `enrollment.json` doit garder son empreinte, avec `targets` = [AG1, AG3].
- **`activer`** (root BG, au feu) : reçu `pre-activer` de moins de 15 min ; sauvegarde `enrollment.json.avant-9721-<TS>` ; fusion de `targets[ameesh-agents-2]` (sonde fixée) ; `vm_adapter.enrollment(…, local_host='bureau-goal')` ; écriture atomique avec le même propriétaire, en 0600. `standby_timeout_s` vaut déjà 90 dans l'inscription vivante (posé pour AG1).

## 3. Ordre (un acte sensible par créneau, hors coupures 10:00Z/22:00Z et hors CI de paquet ; courrier pilote relu juste avant)

0. **Avant toute pose** : la PR home de garde, qui retire `lifecycle_hook` de la carte d'AG2, doit être fusionnée ; son SHA de fusion est relevé dans `SHA_GARDE_9721`, et le canon BG doit être synchronisé. C'est la garde E16 ; un autre agent écrit la PR. Sans `SHA_GARDE_9721`, toute partie qui lit la carte s'arrête (STOP).
1. `releve` et `releve-hub` (lecture), consignés au lot. Lever E1 à E17. E7b (disque) et E15 (relève) peuvent bloquer.
2. Relectures cx2 et impl-03, puis la décision owner (§ 7), qui nomme la route root du hub et la source des UUID.
3. `menage` à blanc, consigné au lot, puis `menage --apply` (12 Gio = cible affichée ; seuil dur 10 Gio). Ensuite `uuid --apply`, `cle --apply`, puis `ag2` à blanc et `passfile-de-ag3` à blanc.
4. `PROBE=… ag2 --apply` (G1-G10).
5. `passfile-de-ag3 --apply <TS>` (G8). C'est le préalable de H6 : `hub-pg-hba` s'arrête si le passfile d'AG2 manque.
6. `hub-pg-hba --apply`, **seulement si la règle effective n'est pas SCRAM ou est absente** (R2 de `releve-hub`), prouvé par connexion réelle depuis AG2.
7. `sudo PROBE=… bg --apply`, puis `tests --apply fin`.
8. `hub-ag2` à blanc, puis `hub-ag2 --apply`, puis `tests --apply veille`, qui lance `sortir ameesh-agents-2` hors veille (sans effet) et ne lance **jamais** `entrer`.
9. Au feu de mesh-design : `pre-activer --apply` (garde hook, relève des rôles, CI de paquet, créneau, tests fin, inscription hors ligne, veille), qui écrit un reçu lié. Puis `sudo activer --apply`, qui recontrôle le reçu et les conditions volatiles (`verifier-recu`, garde hook comprise) avant la fusion. L'heure est confirmée à mesh-design.
9 bis. **Dernier geste (#242606, #242625)** : une PR home remet dans `hotes/ameesh-agents-2.md`, **juste après `runs_interface: none`**, **exactement** la ligne de 56d114f, `  lifecycle_hook: "@ameesh-python -m ameesh.vm_adapter request"`. Le script ne fait pas cette PR : `activer` la décrit, puis `verifier-hook` (sous agent, en lecture) contrôle, une fois le canon synchronisé, qu'AG2 est inscrit et que la carte porte de nouveau la ligne. Sinon c'est un écart (rc 4), attendu tant que la PR n'est pas fusionnée.
10. Au premier redémarrage d'AG2 : `tests --apply boot`. Ensuite, observer le premier cycle (drainage, arrêt, réveil, réconciliation) avec ses temps mesurés (README étape 7).

## 4. Inscription

Le fragment `enrollment-entree-ag2.candidat.json` reste hors de `/etc`. `uuid` en écrit la copie remplie, et `activer` la fusionne.

Il contient :
- `replica: true` ;
- les 5 argv de `vm-commande`, avec la cible `cibles/ameesh-agents-2.json` ;
- `standby_enter_argv`/`standby_exit_argv` = `/usr/bin/ssh -F none … -l vm-veille -i …/hub_vm-veille.key … -- 10.77.0.1 entrer|sortir ameesh-agents-2` ;
- `release_windows` 11:00/23:00 Europe/Paris ;
- les UUID et la sonde en jetons à remplacer.

On le valide hors ligne avec `tests --apply inscription <entree.json>` : la fusion se fait en mémoire et est acceptée par `enrollment()` du venv réel.

## 5. Retour arrière (`retour-AG2-vm-operator.sh`, à blanc par défaut)

Ordre :
1. **`activer`** (v4.1, cx2 #242626 B1), dans l'**ordre inverse de la pose** :
   - une PR home **re-retire** `lifecycle_hook` de la carte d'AG2 et est **fusionnée** ;
   - la carte du **canon effectif** est vérifiée sans hook par `garde-hook`, avec `SHA_GARDE_9721` = SHA de fusion de cette PR de retrait (voir `carte_hook` : fetch, HEAD = origin/main, SHA ancêtre) ;
   - **seulement ensuite**, AG2 est désinscrit d'`enrollment.json`, à condition qu'il réponde en SSH root, car on ne désinscrit jamais une VM arrêtée.
   PR non fusionnée, canon pas à jour, fetch en échec ou SHA non fourni : **STOP (rc 3) sans désinscription**, et AG2 reste inscrit et outillé.
2. **`bg`** : retire la cible, `known_hosts_ag2`, et passe `shred` sur `ag2_vm-operator.key`. La clé `hub_vm-veille` et `known_hosts_hub` **servent AG1 et ne sont jamais touchés**.
2 bis. **`hub-pg-hba`**, s'il a été posé, **AVANT `ag2`** (modèle AG1 v3.19 § 5 « 1 bis ») : retire seulement les deux lignes de #9721, sans écraser les changements ultérieurs, puis `reload` prouvé et refus réel de vm_probe depuis AG2 tant que le passfile y est. C'est ce qui garde la preuve par refus.
3. **`ag2`** : miroir de G1-G10, comme pour AG1.
4. **`hub-ag2`** : remet les 3 fichiers d'avant l'extension depuis `OPS/avant/`, puis contrôle `sha256sum -c`. Seulement si la veille est `mode=actif` et qu'aucune marque ou dette ne concerne `ameesh-agents-2`.

## 6. Tests (`tests-AG2-vm-operator.sh`, `PROBE` obligatoire)

- **`fin`, `boot`, `pooling`** : identiques à AG1, avec la clé `ag2_vm-operator`. La cible posée est comparée à la pièce, sonde comprise.
- **`veille`** :
  - état `mode=actif` d'abord ;
  - `standby_exit_argv` d'AG2 (sortir hors veille) doit rendre 0 ;
  - refus attendus : `id`, `etat`, `entrer`, `sortir` (sans hôte), `entrer ameesh-agents-3`, `sortir manaty-mesh-1`, argument en trop, `sortir --sans-sauvegarde x`, `sortir ameesh-agents-2;id`, `sh`, PTY ;
  - état toujours `actif` à la fin.
- **`inscription`** : fusion en mémoire de l'entrée (sonde remplacée), acceptée par `enrollment()`.

## 7. Question de décision owner (lot #9721)

Voir `QUESTION-OWNER.txt`.

## 8. Points tranchés (mesh-design #242566) et suites

1. **Enveloppeur étendu** (H7) : il garde `AMEESH_REPLICATION_NOM=manaty-mesh-1` et `--pour` sur `entrer`/`sortir` pour les deux noms. Le comportement d'AG1 est celui de #8554 v3.17, inchangé. Il ne contient jamais `--sans-sauvegarde` et refuse tout argument en plus (rc 2).
2. **Veille simultanée** : voulue, sans garde (voir le résumé).
3. **Drainage automatique** : AG2 se drainera automatiquement (`elected_guard` renvoie le hub depuis #8421), d'où E15.
4. **Disque** : partie `menage` ; journald à 256M.
5. **Source des UUID** : les **métadonnées d'AG2** (lecture root, nommée dans la décision).
6. **Format de `ameesh hosts`** : relevé au premier passage à blanc, pour information seulement (plus utilisé par E15).
7 bis. **Garde hook** (#242606, #242618) : absence de hook jusqu'à `activer`, carte exigée = tête de la PR home de garde fusionnée (`SHA_GARDE_9721`, STOP s'il n'est pas fourni) ; E15 à `pre-activer` ; hook remis en dernier geste (§ 3, 9 bis) et retiré de nouveau si l'activation est défaite (§ 5, 1).
7. **Mot de passe `vm_probe`** partagé par AG1, AG2 et AG3 : accepté. À noter dans la carte canon `hotes/ameesh-agents-2.md` par une PR canon séparée, pas dans ce lot de dossier.
8. **Sonde** : la méthode E11 est validée.

## 9. Avis cx2 #242561 (B1-B3) : réponses de la v2

- **B1** : `releve_roles` est fermé par défaut (voir E15) : canon contrôlé, erreurs nommées, états positifs exigés.
- **B2** : le reçu `pre-activer.ok` est **invalidé au début** de chaque `pre-activer`, et n'est écrit que si tout est prouvé. Il est **lié** à la sonde, aux sha256 de `entree.json`, de la cible posée et de la cible rendue, de `enrollment.json`, et à la tête du canon, avec l'horodatage et la liste des contrôles vérifiés. `activer` (root) appelle `verifier-recu` sous agent **au moment du geste**. Cette partie recontrôle la liaison, l'âge (15 min au plus) et les **conditions volatiles** (relève, CI de paquet, créneau). Tout échec **invalide** le reçu et rien n'est inscrit.
- **Préflight gh (v3, note impl-03)** : sous agent, dans `pre-activer` et `verifier-recu`, `command -v gh` puis `gh auth status`. Un échec est un STOP clair (CI de paquet non vérifiable).
- **B3** : « hors CI de paquet » est une **preuve positive** par `gh run list -R manaty/ameesh --status S`, pour les 5 états non terminés (queued, in_progress, waiting, requested, pending). On exige zéro run du workflow `paquet` et zéro run d'une branche `integration/paquet-*`. Une erreur gh ou une sortie non JSON est un STOP. C'est la source de vérité des runs (celle que lit `ameesh notify`) ; l'heure seule ne prouve rien.
- **Simulateur** `sim-activation.sh` (faux ssh, gh et tests, canon et inscription jetables, aucun accès réseau) : **52 cas conformes**, soit 6 positifs (P0 à P5), 42 négatifs (N1 à N42, dont SHA de garde antérieur à la carte, dont git fetch en échec et suivi distant en retard, dont SHA de la PR de garde absent ou hors du canon, dont gh introuvable, gh non authentifié avant et au moment du geste, et la garde hook : carte avec hook avant `activer`, canon non synchronisé, hook remis avant le geste, carte sans hook après `activer`, `verifier-hook` sans inscription) et 4 cas de retour (R1 à R4 : hook encore présent, fetch en échec, SHA de retrait non fourni = STOP **sans désinscription** ; carte sans hook vérifiée = la garde passe), qui couvrent B1, B2, B3 et E15.

- v4.2 (cx2 #242645) : carte_hook lit explicitement la carte au SHA de garde ; si la lecture échoue (SHA antérieur à la carte ou chemin absent), STOP, au lieu de conclure « sans hook » par la négation d un pipeline en échec. Nouveau cas de simulation N42 ; sim-activation 52/52.
