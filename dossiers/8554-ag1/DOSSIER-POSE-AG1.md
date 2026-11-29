# #8554 — préparation d'AG1 (ameesh-agents-1, 78.232.56.22) pour l'adaptateur VM — v2, AUCUN GESTE

## Résumé de relecture (pour ameesh-cx2 et mty-amh-impl-03)

- **Objet.** Pose INACTIVE d'AG1, reprise d'AG3 #6002 au code 92b8c240 (venv adaptateur de BG). AG1 n'est **pas** ajouté aux `targets` : l'inscription ne connaît qu'un `enabled` global, et toute cible listée est active.
- **v2 (mesh-design #238008).**
  - AG1 est `replica: true`. `standby_enter/exit_argv` font un SSH forcé de BG vers un compte non root `vm-veille` sur le **hub manaty-mesh-1** (primaire permanent d'après `noeuds.conf`). Le compte passe par sudoers (2 argv) vers l'enveloppeur `/usr/local/sbin/ameesh-mode-veille`, qui appelle `mode-veille.sh`.
  - `standby_timeout_s` = 90, à poser à l'activation.
  - DSN = 10.78.0.10:5432, `sslmode=require` ; le passfile est réécrit pour cet hôte et ce port.
  - #7314 n'est jamais utilisé.
- **À juger en priorité.**
  - **R1 (bloquant de conception).** `mode-veille.sh entrer` attend 0 tour `running` dans **tout le mesh** (`tours_en_cours`, tous hôtes). Tant qu'AG2 ou AG3 travaillent, il refuse (`tours-restants`, borne de 40 s). Chaque essai vide puis rétablit la liste synchrone et recharge deux fois le primaire, et le worker rejoue l'essai à chaque tick. Il vide aussi `ANY 1` alors qu'AG2 seul suffirait pour un arrêt d'AG1. Il faut trancher : variante par hôte, ou `entrer` seulement quand les deux répliques s'arrêtent.
  - **R2.** Dans le code, 10.78.0.10:5432 est le PostgreSQL du hub (`RESEAU-PRIVE.md`, `noeuds.conf`), pas un PgBouncer. Le PgBouncer d'AG1 est par hôte : compte ameesh, socket Unix 0700, `pool_mode=session`, pas de TCP. vm-operator ne peut pas l'atteindre. « `pg_hba` : vm_probe seulement depuis PgBouncer » refuserait donc la connexion directe d'AG1. `releve-hub` tranche. Le geste DB qui suit est conditionnel et **non scripté**.
  - **R3.** Avec un pooling transactionnel, `vm_probe_send` refuse une session « non propre » (`pg_my_temp_schema`) et les paramètres de démarrage de libpq. Le test `pooling` le vérifie à blanc (SET LOCAL, verrou xact, send refusé à la porte, reçu lu ; tout est annulé).
  - **R4.** Les noms de la liste synchrone divergent : mesh-design cite `ANY 1 (agents-1, agents-2)`, `lib.sh` génère `"ameesh-agents-1", "ameesh-agents-2"`. On lit la valeur vive et `application_name`.
  - **R5.** Le hub est le primaire : son `reload ssh` se fait sous une session tenue. La route root vers le hub doit être nommée par la décision qui cite #8554.
- **À relire.** `pose-AG1-vm-operator.sh` (parties `releve-hub`, `hub`, `passfile-de-ag3`), `tests` (`pooling`, `veille`), `enrollment-entree-ag1.candidat.json`.

Bureau (BG), 29/11, v1 ~15:30Z, v2 ~15:45Z. Rédigé sans aucune commande distante, root, sudo, docker ni courrier.
Code de référence **M = 92b8c24033da676d851cdf3ba09c146479bf3456**. README `deploy/vm-adapter` et `deploy/serveur/replication` lus à ce SHA.

## 1. Écarts à lever EN LECTURE avant la pose

Les parties `releve` (AG1, AG3, BG) et `releve-hub` (hub) font ces lectures. Elles sont sans effet, même avec `--apply`.

| # | Écart | Lecture | Conséquence |
|---|---|---|---|
| E1 | État vierge (« cycle simulé 110 sur AG1 » du 12/11). | Compte, `/opt`, `/etc/ameesh-vm-adapter`, `/var/lib/ameesh-vm-*`, unités. | Un élément présent = STOP. |
| E2 | sshd d'AG1 (leçon du 11/11 : lire la configuration effective). | `sshd -T -C user=vm-operator` (`authorizedkeysfile`, `forcecommand`), `Match`, `PermitUserEnvironment`. | `Match all` ou `Match User *` avant `55-`, ou ForceCommand déjà là = STOP. Revérifié après la pose. |
| E3 | **Réplique synchrone** (EP8.3 #6947). | `releve-hub` lit : `pg_is_in_recovery`, `synchronous_standby_names`, `pg_stat_replication` (nom, adresse, état, sync_state, write/flush/replay_lag, retard en octets), slots, `mode-veille.sh etat`, âge de la dernière sauvegarde (< 26 h exigées par `entrer`), Patroni absent. | Hub non primaire, liste différente de celle attendue, AG1 absent du flux, sauvegarde de plus de 26 h, ou veille non `actif` = STOP avant tout essai réel. R1 et R4 à trancher. |
| E4 | journald d'AG1. | `Storage`, `/var/log/journal`, `--list-boots`, `df /`. | Drop-in de 500M seulement si l'état n'est pas persistent. |
| E5 | Interpréteur. | `readlink -f /usr/bin/python3` (régulier, root). | Cartes avec `/usr/bin/python3` (README à M). |
| E6 | ACL des parents du venv d'ameesh, paquet `acl`. | `stat` et `getfacl`. | ACL `vm-operator` déjà présente = STOP. |
| E7 | Charge (19 agents admis). | Runners actifs, puis reçu de santé. | Reçu rouge = à traiter avant l'inscription. |
| E8 | `capacity: baseline`, candidat des rôles élus. | Carte canon (lue). | Cible inactive dans `cibles/` seule. Entrée `targets` ajoutée seulement à l'activation (mesh-design OK). |
| E9 | **DSN 10.78.0.10:5432** (#238008). | AG1 joint 10.78.0.10:5432. Sur le hub : écoute sur :5432/:6432, unités PgBouncer, lignes `pg_hba` (vm_probe, 10.78, all), rôle vm_probe en SCRAM. | Voir R2. (a) PgBouncer au hub : ajouter vm_probe à son auth, sans autre droit. (b) PostgreSQL direct : `hostssl <base> vm_probe 10.78.0.11/32 scram-sha-256` et `reload`. L'un ou l'autre est un geste root sur le hub, **à nommer dans la décision**. Il n'est pas scripté : il se fait après le relevé et l'avis mesh-design. |
| E10 | AG1 prêteur (`lend`). | Carte. | `runs_interface: guest` à l'activation (PR canon). |
| E11 | Sonde `mty-amh-impl-02` (placement AG1 + AG3). | `ameesh show`, runner actif sur AG1. | Ailleurs que sur AG1 = changer de sonde (nouvelles empreintes). |
| E12 | BG : `ssh/` et `cibles/` en root:agent 0750. | `stat`, `targets`, `known_hosts` d'agent pour AG1. | Root BG requis. |
| E13 | Passfile d'AG3 : exactement une ligne `vm_probe`. | `passfile-de-ag3` à blanc (hôte:port affiché, jamais la valeur). | Sinon STOP. |
| E14 | Accès SSH BG → hub. | Écoute sshd du hub, adresse wg (10.77.0.1), source vue de BG (`FROM_BG`, 10.77.0.6 ?), empreinte ed25519, compte `vm-veille` absent, chemin `MV=/opt/ameesh/src/deploy/serveur/replication/mode-veille.sh`. | Valeurs reportées dans `HUB_DEST`, `FROM_BG`, `FP_HUB` et `MV`. |

## 2. Gestes root

### AG1 (route : clé générale `agent@bureau-goal` → `root@AG1`)

- **G1** Créer le compte `vm-operator` : système, `/bin/sh`, verrouillé, groupe `systemd-journal` seul en plus.
- **G2** Poser `/opt/ameesh-vm-adapter` en root:root, sans g+w ni o+w : `src` et `venv-92b8c24033da`, `remote/vm-remote.py`, `checks/health.py`, `checks/venv-processus.py`. Contrôles `find`.
- **G3** Créer `/var/lib/ameesh-vm-remote` (0700, vm-operator) et `/var/lib/ameesh-vm-health` (2750, ameesh:vm-operator).
- **G4** *(si E4)* Poser `journald.conf.d/persistent.conf` (500M), puis restart et `--flush`.
- **G5** Poser la clé **dédiée** `ag1_vm-operator` à commande forcée et le drop-in `55-ameesh-vm-operator.conf`. Valider avec `sshd -t` et `sshd -T` (avant/après pour root et ameesh, puis la configuration effective de vm-operator). `reload ssh` sous session tenue.
- **G6** Poser le sudoers `vm-operator` : `/usr/bin/systemctl poweroff --no-block` seul.
- **G7** Poser les cartes de `/etc/ameesh-vm-adapter` :
  - `remote-database.json` = `host=10.78.0.10 port=5432 dbname=<celui d'AG3> user=vm_probe sslmode=require passfile=…`, schéma d'AG3 ;
  - producteur sans `units`.
- **G8** *(exécutant)* Poser `vm_probe.pgpass` 0600 : la ligne `vm_probe` d'AG3, avec `hôte:port` réécrits en `10.78.0.10:5432`.
  - Flux root@AG3 → root@AG1, sans disque BG ni affichage.
  - Empreinte des champs base:rôle:secret identique, vérifiée sur AG1.
  - Rôle et mot de passe inchangés.
- **G9** Poser l'ACL `u:vm-operator:--x` sur 4 parents ; paquet `acl` installé s'il manque.
- **G10** Installer les unités utilisateur `ameesh-vm-health.{service,timer}` et activer le minuteur.

Sur AG3 : lecture root du DSN (sans secret) et du passfile (en flux).

### HUB manaty-mesh-1 (route root `HUB_SSH` nommée par la décision ; script envoyé par `bash -s` sur l'entrée standard)

Préalables :
- nœud primaire (`pg_is_in_recovery = f`), jamais #7314 ;
- `MV` présent, root, non inscriptible ;
- veille `mode=actif` ;
- pas de compte ni de fichiers existants ;
- `sshd -t` ; `PermitUserEnvironment` global à `no`.

Gestes :
- **H1** Créer le compte `vm-veille` : système, `/bin/sh`, verrouillé, sans groupe supplémentaire.
- **H2** Poser `/usr/local/sbin/ameesh-mode-veille` (root 0755), le modèle du README vm-adapter :
  - n'accepte que `entrer` ou `sortir` ;
  - `ATTENTE_TOURS=40` et `ATTENTE_REVEIL=40` ;
  - `exec $MV <verbe> --raison "vm-adapter #8029 #8554"` ;
  - aucune dérogation `--sans-sauvegarde`.
- **H3** Poser `/usr/local/sbin/ameesh-mode-veille-ssh` (root 0755) : `SSH_ORIGINAL_COMMAND` doit valoir exactement `entrer` ou `sortir`, sinon refus. Il fait ensuite `exec sudo -n /usr/local/sbin/ameesh-mode-veille <verbe>`.
- **H4** Poser `/etc/sudoers.d/ameesh-vm-veille` (0440) : `NOPASSWD:NOSETENV:` sur les deux argv exacts. Valider avec `visudo -cf` puis `visudo -c`.
- **H5** Poser `/etc/ssh/authorized_keys/vm-veille` :
  - `restrict,from="<FROM_BG>",command="/usr/local/sbin/ameesh-mode-veille-ssh"` avec la clé dédiée `hub_vm-veille` ;
  - drop-in `55-ameesh-vm-veille.conf` (même Match que vm-operator) ;
  - `sshd -T` identique avant et après pour root et postgres ;
  - `reload ssh` sous session tenue.
- **H6** *(conditionnel E9, non scripté)* Ouvrir l'accès de `vm_probe` depuis AG1 : `pg_hba` et `reload`, ou l'auth d'un PgBouncer du hub. Seulement après le relevé et l'avis mesh-design.

### BG

Sous **agent** :
- **B0** `cle` : générer les paires ed25519 `ag1_vm-operator` et `hub_vm-veille`, et consigner les empreintes publiques.

En **root BG** (décision, trace `bg-docker-trace`) :
- **B1** Poser `ssh/ag1_vm-operator.key` et `ssh/hub_vm-veille.key` (agent 0600), avec `cmp` puis `shred` des sources.
- **B2** Poser `ssh/known_hosts_ag1` (entrée de confiance d'agent) et `ssh/known_hosts_hub`. Ce dernier vient d'un keyscan de `HUB_DEST`, accepté seulement s'il porte l'empreinte `FP_HUB` lue par la route root.
- **B3** Poser `cibles/ameesh-agents-1.json` (agent 0600), vérifiée contre `SHA256SUMS`.
- **Contrôle** : `enrollment.json` doit garder la même empreinte, avec `targets` = [ameesh-agents-3].

## 3. Ordre (un acte sensible par créneau, hors coupures 10:00Z/22:00Z et hors CI de paquet ; courrier pilote relu juste avant)

1. `releve` puis `releve-hub`, consignés au lot. Lever E1 à E14. Trancher R1, R2 et R4 avec mesh-design.
2. Décision owner (§7). Elle nomme la route root du hub et la variante H6.
3. `cle --apply`, puis `ag1` à blanc (pip `--dry-run`), `hub` à blanc et `passfile-de-ag3` à blanc.
4. `ag1 --apply` (G1-G7, G9, G10 ; G4 si besoin).
5. H6 si décidé. Puis `passfile-de-ag3 --apply <TS>` (G8).
6. `tests --apply pooling` : vert exigé avant la suite.
7. `hub --apply` (H1-H5), avec `FROM_BG` relevé.
8. `sudo … bg --apply` (B1-B3), avec `FP_HUB` et `HUB_DEST` relevés.
9. `tests --apply fin`, puis `tests --apply veille` (sortir hors veille = no-op).
10. Au prochain redémarrage d'AG1, jamais provoqué : `tests --apply boot`.

## 4. Inscription sans activation (E8 validé par mesh-design)

- La cible est posée dans `cibles/`, où elle reste inerte. Le fragment candidat `enrollment-entree-ag1.candidat.json` est gardé hors de `/etc`. L'exécutant le recopie, rempli, dans `~/.local/state/ameesh/operators/8554-ag1/` (0600).
- Contenu du fragment :
  - `standby_timeout_s: 90` **au niveau de l'inscription** : c'est le maximum admis, 120 − 30 (`STANDBY_TIMEOUT_MAX_S`) ; il doit rester ≥ `io_timeout_s` (10). L'enveloppeur attend 40 s ;
  - `targets.ameesh-agents-1` : `replica: true`, les 5 argv de `vm-commande`, et `standby_enter_argv`/`standby_exit_argv` = `/usr/bin/ssh -F none … -l vm-veille -i …/hub_vm-veille.key … -- 10.77.0.1 entrer|sortir` ;
  - UUID à lire par l'exécutant sur le serveur Scaleway, jamais affichés.
- Validation hors ligne : `tests --apply inscription <fichier>`. La fusion se fait en mémoire et `enrollment()` du venv réel l'accepte. C'est déjà vérifié avec des UUID factices et `replica: true`.
- La fusion réelle reste l'acte d'activation de #8421 : après la PR carte (burst, guest, hook), le feu mesh-design et la levée de R1.

## 5. Retour arrière (`retour-AG1-vm-operator.sh`, à blanc par défaut ; refuse si AG1 est inscrit)

1. **BG (root)** : retirer la cible et les deux `known_hosts`, `shred` les deux clés. L'empreinte d'`enrollment.json` est comparée au reçu.
2. **AG1 (root)** :
   - non-dérive des ACL d'abord ;
   - minuteur retiré, `setfacl --restore` ;
   - `acl` retiré s'il a été posé ;
   - passfile détruit par `shred` (rôle conservé) ;
   - cartes, sudoers, drop-in et clé retirés ;
   - journald retiré seulement s'il a été posé par #8554 ;
   - compte et `/opt` retirés ;
   - `reload ssh` sous session tenue.
3. **Hub (root)** : seulement si la veille est `mode=actif`. Sinon STOP et `sortir` d'abord. Retirer H5 (`sshd -t`), H4 (`visudo -c`), H3, H2 et H1, puis `reload ssh` sous session tenue. H6 a son propre inverse : retirer la ligne `pg_hba` ou l'entrée d'auth, puis `reload`.

## 6. Tests

- **`fin`** :
  - BG : 0600 agent, cible = pièce, AG1 non inscrit ;
  - sous vm-operator avec la clé dédiée : `true`, `version-mode` et `doctor` à 0 ; `quiesce` et `runners` à 1 ; `probe-receipt` d'un nonce inconnu à 75 (**sans accès base**, corrigé en v2) ; refus de `id`, `sh`, `sudo status`, argument en trop, PTY ; `journalctl -b -1` OK ou NC ;
  - clé générale refusée ; root@AG1 OK ;
  - `vm-commande` : `target()` + `preflight()`, puis `alive` à 0 ;
  - lectures root : sudoers, clé unique, `akf`, ACL, passfile, journald, `list-boots`, reçu de santé vert et frais ;
  - psql sous vm_probe : `current_user`, 0 porte fermée, `agent_mailbox` refusé.
- **`pooling`** : avec le pilote réel du venv (`writer=False`), sous vm-operator, par 10.78.0.10:5432, trois transactions :
  - SET LOCAL appliqué dans chaque transaction, sans fuite hors transaction ;
  - verrou `host-gate` xact relâché ;
  - `vm_probe_send` attendu refusé par la porte (« not enrolled in closed return »), jamais « clean session » ni droit ;
  - `vm_probe_receipt` à 0 ligne ;
  - tout est annulé.
- **`veille`** :
  - état `mode=actif` lu d'abord ;
  - `standby_exit_argv` réel (`sortir` hors veille = no-op) doit rendre 0 ;
  - refus de `id`, `etat`, `entrer extra`, `sortir --sans-sauvegarde`, `sh`, PTY ;
  - état toujours `actif` ;
  - **`entrer` n'est jamais testé.**
- **`boot`** : `journalctl -b -1` sous vm-operator, conforme à `previous_boot_end` ; `list-boots` ≥ 2.

## 7. Question de décision owner (lot #8554)

Voir `QUESTION-OWNER.txt` (≤ 900 car.).

## 8. Points incertains

- R1 : l'attente des tours mesh-wide rend l'arrêt d'AG1 seul pratiquement impossible tant que le reste du mesh travaille, et coûteux pour le primaire. C'est la décision de conception à prendre avant l'activation.
- R2 / E9 : PgBouncer « 10.78.0.10:5432 » n'existe pas dans le code. Le relevé décide entre H6 (a) et (b).
- R4 : nom des candidats de la liste synchrone.
- `HUB_DEST`, `FROM_BG` et le chemin `MV` sur le hub ne sont pas relevés. Ils sont supposés valoir 10.77.0.1, 10.77.0.6 et `/opt/ameesh/src/...`.
- E11 : hôte effectif de la sonde.
- Le mot de passe `vm_probe` est partagé par AG1 et AG3. Une future rotation touchera les deux passfiles.
