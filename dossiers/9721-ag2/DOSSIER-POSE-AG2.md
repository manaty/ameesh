# #9721 — préparation et inscription d'AG2 (ameesh-agents-2, 78.232.60.1) pour l'adaptateur VM — v1, AUCUN GESTE

Lot jumeau de #8554 (AG1), parent #8029. **Base : dossier AG1 v3.19**, branche manaty/ameesh `dossier/8554-ag1`, tête 1f13c7d34. Les corrections des relectures v3.x sont reprises telles quelles (voir § 0 bis). Carte canon `hotes/ameesh-agents-2.md` : manaty/home#344, fusionnée en 56d114f, à la tête relue 677fcb9. Feu écrit de mesh-design : #242532, 03/12 10:1xZ.

Rédigé par le bureau (BG) le 03/12 (v1), sans aucune commande distante, root, sudo ni docker, et sans courrier.

Code de référence **M = 4a3e9dac52202af1c1b79f923ee86eda1958bc6d** (tag v1.84.0). C'est la version du venv actuel du worker BG.

## Résumé de relecture (pour ameesh-cx2 et mty-amh-impl-03 : deux familles, comme pour #8554)

- **Objet.** Même pose que pour AG1 (G1-G10 sur AG2, puis BG, puis le passfile copié d'AG3), avec trois ajouts :
  1. la partie hub devient une **extension** de la pose d'AG1 (`hub-ag2`, gestes H7-H9) : aucun compte ni aucune clé n'est créé ;
  2. une partie **`uuid`** lit les UUID dans les métadonnées de la VM, en lecture root sur AG2, sans secret cloud ;
  3. l'activation est outillée : `pre-activer`, sous agent et en lecture, produit un reçu daté de 15 min ; `activer`, en root BG, fusionne l'entrée validée par `vm_adapter.enrollment()`.
- **Demande de mesh-design (#9721).** Avant le premier drainage, la relève du rôle élu mesh-design (et des autres rôles dont AG2 est candidat) doit être en place.
  - Elle est contrôlée en lecture par `releve_roles` (E15) : canon `candidats:`, puis `ameesh role status <rôle>` lu sur AG2, puis l'état `ameesh hosts` de l'autre candidat.
  - Un écart est un **STOP dans `pre-activer`**, donc pas d'activation.
- **Enveloppeur hub.** `hub-ag2` exige l'enveloppeur v3.17 d'AG1 (`AMEESH_REPLICATION_NOM` et `sortir --pour ameesh-agents-1`), puis le réécrit pour deux noms, avec les mêmes options. Le comportement d'AG1 est inchangé.
- **Risque nouveau, à juger.** AG1 et AG2 sont toutes deux burst et répliques candidates de `ANY 1`. Une veille simultanée vide la liste synchrone : le hub tourne seul, avec des commits non synchrones, et le RPO tient alors à son disque et à la sauvegarde de moins de 26 h. Rien dans l'enveloppeur ne l'interdit aujourd'hui (voir § 8).
- **Écart bloquant probable.** E7b : le disque d'AG2 avait 7 Go libres le 01/12, or le préalable G exige 10 Gio. C'est un STOP probable à lever avant la pose, par le ménage des worktrees (#9642), sans suppression décidée ici.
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
| E4 | journald d'AG2 | Comme pour AG1 | Le drop-in fait **500M** dans le script : à réduire à 256M si E7b est tendu (point à juger) |
| E7b | **Disque d'AG2** : 7 Go libres le 01/12 (étude du coût des ressources) | `df /` dans `releve` | Préalable `ag2` = 10 Gio libres, sinon STOP. À lever par le ménage, sur décision séparée |
| E11 | **Sonde** : une persona réellement placée sur AG2 | `releve` liste les runners actifs d'AG2 | Méthode de choix ci-dessous. La sonde n'est **pas fixée** dans les pièces (`__SONDE_AG2_A_CHOISIR__`) ; `PROBE` est obligatoire pour `ag2`, `bg`, `pre-activer` et `activer` |
| E15 | **Relève des rôles élus** (demande de mesh-design) | `releve_roles`, voir ci-dessous | Écart = STOP de `pre-activer` |
| E16 | Hook et carte | Canon BG au moins à 56d114f : `capacity: burst`, `runs_interface: none`, `lifecycle_hook`, pas de `lend` | La carte est l'activation côté mesh : depuis la fusion de #344, **un drainage d'AG2 envoie déjà une demande** à l'adaptateur. Tant qu'AG2 n'est pas inscrit, cette demande reste en `hook_wait`, prises fermées, avec l'alerte `host_release_adapter_stalled`. Aucun drainage manuel d'AG2 n'est à faire avant `activer` |
| E17 | Pose hub d'AG1 **présente** | `releve-hub` : empreintes et droits des 5 fichiers, noms acceptés, `sortir --pour` oui/non, sudoers, ligne `noeuds.conf` d'AG2, marques et dettes | Un fichier absent = STOP (`hub-ag2` étend, il ne crée pas). `ameesh-agents-2` déjà accepté = STOP |

**E11, méthode de choix de la sonde (en lecture).** Parmi les personas à runner actif sur AG2 (`releve`), prendre une persona qui :
- **n'est pas** un rôle élu (mesh-design, orchestrateur, auditeur) ni le composeur ;
- n'est placée **que** sur AG2 (fiche `placements/` du canon), pour qu'au réveil la sonde ne puisse pas tourner ailleurs ;
- est une DeepSeek native à tours courts (mty-amh-impl-05 à 08, deepseek1 ou deepseek6, sous réserve du relevé) ;
- a un courrier livré dans les 24 h.

On la fixe par `PROBE=…`. Cette valeur entre dans `cible.json` (partie `bg`) et dans l'entrée d'inscription (`activer`), puis on la consigne au lot.

**E15, relève des rôles élus.** Le canon à 56d114f donne `candidats: [ameesh-agents-2, ameesh-agents-1]` pour **mesh-design, orchestrateur et auditeur**. Le hub `manaty-mesh-1` (`capacity: services`, `max_agents: 0`) ne porte aucun rôle : il porte la base et les baux par lesquels l'autre candidat réclame le rôle.

`releve_roles` exige, pour chaque rôle :
- au moins un autre candidat dans le canon ;
- que `ameesh role status <rôle>` (lu sur AG2, sous ameesh) le nomme ;
- que cet autre hôte ne soit ni drainé, ni en retour, ni retenu (`ameesh hosts <hôte>`).

Le format de sortie de `ameesh hosts` est à confirmer au premier passage à blanc : le filtre `draining|returning|stopped|hold` doit être revu sur la sortie réelle.

**Conséquence à noter.** Le drainage automatique exige que l'hôte ne soit « ni détenteur ni réserve d'un rôle élu » (`baseline_guard`, README #7656). Or AG2 est candidat de rang 1 des trois rôles. Une fois inscrit, il ne se drainera donc **pas automatiquement** tant qu'il porte un rôle ou en est la réserve. AG1 est dans le même cas, ce qui explique qu'il n'ait encore jamais été au repos. L'inscription prépare le mécanisme ; le gain réel dépend du placement des rôles (décision de mesh-design).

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

**H6(b)**, *seulement si `releve-hub` ne trouve pas `hostssl ameesh all 10.78.0.0/24 scram-sha-256`* : `hostssl ameesh vm_probe 10.78.0.12/32 scram-sha-256`, puis `reload`. C'est la même mécanique que pour AG1.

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

1. `releve` et `releve-hub` (lecture), consignés au lot. Lever E1 à E17. E7b (disque) et E15 (relève) peuvent bloquer.
2. Relectures cx2 et impl-03, puis la décision owner (§ 7), qui nomme la route root du hub et la source des UUID.
3. `uuid --apply`, `cle --apply`, puis `ag2` à blanc et `passfile-de-ag3` à blanc.
4. `PROBE=… ag2 --apply` (G1-G10).
5. `hub-pg-hba --apply`, **seulement si** la ligne /24 manque.
6. `passfile-de-ag3 --apply <TS>`.
7. `sudo PROBE=… bg --apply`, puis `tests --apply fin`.
8. `hub-ag2` à blanc, puis `hub-ag2 --apply`, puis `tests --apply veille`, qui lance `sortir ameesh-agents-2` hors veille (sans effet) et ne lance **jamais** `entrer`.
9. Au feu de mesh-design : `pre-activer --apply` (relève des rôles, tests fin, inscription hors ligne, veille, créneau), puis `sudo activer --apply`. L'heure est confirmée à mesh-design.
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
1. **`activer`** : retire AG2 de l'inscription. Seulement si AG2 répond en SSH root, car on ne désinscrit jamais une VM arrêtée.
2. **`bg`** : retire la cible, `known_hosts_ag2`, et passe `shred` sur `ag2_vm-operator.key`. La clé `hub_vm-veille` et `known_hosts_hub` **servent AG1 et ne sont jamais touchés**.
3. **`ag2`** : miroir de G1-G10, comme pour AG1.
4. **`hub-ag2`** : remet les 3 fichiers d'avant l'extension depuis `OPS/avant/`, puis contrôle `sha256sum -c`. Seulement si la veille est `mode=actif` et qu'aucune marque ou dette ne concerne `ameesh-agents-2`.
5. **`hub-pg-hba`** : si H6 a été posé.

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

## 8. Points à juger

1. **Enveloppeur étendu** (H7) : il garde `AMEESH_REPLICATION_NOM=manaty-mesh-1` et `--pour` sur `entrer` et sur `sortir` pour les deux noms. Pour AG1, c'est le comportement de #8554 v3.17, inchangé. Le texte de l'enveloppeur change (une seule ligne `exec` générique) ; ses effets ne changent pas pour AG1.
2. **Veille simultanée d'AG1 et d'AG2.** Faut-il, dans l'enveloppeur, refuser `entrer X` quand l'autre réplique est marquée partante ? Ce serait une garde d'hôte, pas de code ameesh. Le choix revient à mesh-design.
3. **E15 et `baseline_guard`.** Tant qu'AG2 est candidat de rang 1 des trois rôles, il ne se drainera pas automatiquement. L'inscription reste utile pour le drainage manuel et pour l'avenir, mais aucun cycle automatique ne doit être attendu.
4. **E7b** : disque d'AG2. Un ménage est à décider avant la pose. Le drop-in journald pourrait passer à 256M.
5. **Source des UUID** : métadonnées (lecture root AG2, sans secret) ou `scaleway.json` en root BG (route d'AG1).
6. **Format de `ameesh hosts <hôte>`** dans `releve_roles` : à confirmer au premier relevé.
7. **Mot de passe `vm_probe`** : il devient partagé par AG1, AG2 et AG3. Une rotation future touchera les trois passfiles.
