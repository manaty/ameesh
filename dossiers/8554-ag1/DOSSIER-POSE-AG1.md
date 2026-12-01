# #8554 — préparation d'AG1 (ameesh-agents-1, 78.232.56.22) pour l'adaptateur VM — v3.12, AUCUN GESTE

## Résumé de relecture (pour ameesh-cx2 et mty-amh-impl-03)

- **Objet.** Pose INACTIVE d'AG1, reprise d'AG3 #6002 au code 92b8c240. AG1 reste hors des `targets` jusqu'à l'activation (#8421), parce que l'inscription n'a qu'un `enabled` global.
- **v3 (mesh-design #238024) : deux temps.**
  - **Temps 1 (maintenant)** : relevés, AG1 (G1-G10), BG (B0-B3), puis H6 seulement si nécessaire.
  - **Temps 2** : la partie hub H1-H5, posée une seule fois, en forme finale, après #8557 actif en staging et `/opt/ameesh/src` du hub à jour. Le script vérifie que `mode-veille.sh` connaît `--pour`.
  - R1 bloque l'activation, pas la préparation.
- **Réplique.** `replica: true`. Les argv distants sont **exacts** : `entrer ameesh-agents-1` et `sortir ameesh-agents-1`. Ils passent par une clé forcée vers le compte `vm-veille`, avec un sudoers sur ces deux argv. L'enveloppeur appelle `mode-veille.sh entrer --pour ameesh-agents-1` (#8557 : pas de modification de la liste si AG2 est en flux et rattrapée ; aucune attente des tours du mesh) ou `sortir`. `standby_timeout_s` = 90, à poser à l'activation.
- **Base (R2).** vm_probe va **directement** au PostgreSQL du hub, 10.78.0.10:5432, en hostssl SCRAM. Il n'y a pas de PgBouncer. H6(b) (`hostssl ameesh vm_probe 10.78.0.11/32 scram-sha-256` puis `reload`) n'est posé que si la **règle effective** pour vm_probe@ameesh depuis 10.78.0.11 en SSL n'est pas SCRAM. `releve-hub` la lit dans `pg_hba_file_rules` : c'est la première règle candidate dans l'ordre réel, includes compris (v3.2, avis cx2). Une expression `/regex` rend la correspondance non décidable : STOP (v3.3). Une liste `@fichier`, elle, est déjà développée par `pg_hba_file_rules` (`{ameesh}`) : la règle est donc évaluée normalement (v3.6, impl-03). Les règles IPv6 (dont `host all all ::1/128` de Debian) sont écartées : le client est IPv4 (v3.5, impl-03 B1). Une règle effective `host … scram-sha-256` (sans « ssl ») ne demande pas H6. Le test sans SSL en fait alors une NOTE, pas un échec : le SSL est garanti par le DSN `sslmode=require` (v3.5, impl-03 B2). Le passfile est réécrit pour 10.78.0.10:5432 ; le test `pooling` devient optionnel.
- **Liste synchrone (R4).** Valeur attendue : `ANY 1 ("ameesh-agents-1", "ameesh-agents-2")`. La valeur vive et `application_name` font foi. Un écart = STOP et note au lot.
- **R5.** La route root vers le hub est nommée par la décision qui cite #8554. #7314 n'est jamais utilisé.
- **À juger.**
  - L'enveloppeur H2 suppose que `sortir` ne prend pas `--pour` ; c'est à aligner sur la syntaxe finale de #8557.
  - Les contrôles de `hub-pg-hba` (v3.2) : insertion avant la première règle concurrente, règle effective vérifiée après `reload` (sinon restauration), retour qui ne retire que les deux lignes de #8554.
  - La réécriture du passfile.
  - Le test `veille` : seul `sortir ameesh-agents-1` hors veille est lancé, puis neuf refus attendus.

Bureau (BG), 29/11, v1 ~15:30Z, … v3.13 30/11 ~23:00Z (H0 pare-feu hub, #9601), v3.14 ~00:00Z (avis cx2 : accès BG et restauration prouvés, TS affiché avant tout geste), v3.15 ~00:10Z (avis cx2 : gestes de restauration et installs capturés), v3.16 01/12 ~00:30Z (temps 2 posé : enveloppeur avec AMEESH_REPLICATION_NOM=manaty-mesh-1 car hostname ameesh-mesh-manaty, partie hub-enveloppeur ciblée ; SHA_8557 transmis à la partie hub), v3.17 ~01:25Z (réserve B impl-03/mesh-design #240402 : enveloppeur « sortir --pour ameesh-agents-1 », partie hub-enveloppeur-sortir), v3.17b ~01:45Z (avis cx2 B : preuve de version de mode-veille.sh — fichier exécuté = dépôt, dépôt ⊇ #8557 — dans les deux chemins), v3.18 ~01:55Z (auditeur #240410 : partie ag1-health, health.py de v1.81.0 sur AG1, #9577), v3.18b ~02:00Z (avis cx2 B : service en succès et reçu renouvelé sain exigés, sinon retour automatique prouvé), v3.18c ~02:05Z (avis cx2 B : retour défini avant le mv, trap ERR, lecture Result capturée), v3.19 01/12 ~02:30Z (tests fin : journald jugé comme la pose v3.8, Storage=auto + /var/log/journal = persistant),, v2 ~15:45Z, v3.2 ~17:30Z (H6 selon l'avis cx2 v3), v3.3 ~17:45Z (avis cx2 v3.2 : reload et règle chargée prouvés par connexion réelle, test sans SSL strict, @fichier et /regex), v3.4 ~17:30Z réel (avis cx2 v3.3 : codes de retour de la preuve capturés hors errexit ; avant H6, seul un refus pg_hba ou une connexion par une autre méthode est admis, toute autre erreur = STOP ; après pose, tout échec passe par la restauration, et une restauration en échec = ALERTE). `sim-chemins-h6.sh` rejoue 13 chemins (faux ssh/hub, sans réseau, à jouer sur BG) : tous conformes. v3.5 ~17:40Z (avis impl-03 v3.2 : B1 IPv6, B2 host SCRAM ; SQL rejoué sur 11 cas, dont la ligne Debian ::1 avant la /24). Rédigé sans aucune commande distante, root, sudo, docker ni courrier. v3.6 30/11 ~03:40Z (avis impl-03 v3.5, B3 : `system_user||'|'||ssl` rend `true`/`false`, jamais `t`/`f` ; les deux preuves (pose l.69, tests l.100) écrivent `case when ssl then 't' else 'f' end`, vérifié sur le PostgreSQL 17 du hub : `|false` contre `|f` ; simulation rejouée, tous chemins conformes). v3.7 30/11 ~05:00Z (premier --dry-run ag1 réel, après la décision owner « a) oui, tout ») : deux préalables corrigés, aucun autre changement. (1) `sshd -T` écrit `forcecommand none` sans ForceCommand : le test exige maintenant `$2 != "none"` (l.170 et partie hub l.440) ; prouvé sur AG1 (vm-operator → none, ameesh-guest → détecté). (2) Le `Match all` terminal de `50-ameesh-guest.conf` ne fixe aucun mot-clé : seul un Match générique suivi d’au moins une directive est un écart (awk portable, insensible à la casse, 5 cas vérifiés sur AG1 avec gawk et mawk). Après correction, `--dry-run ag1` passe (préalables OK, pip à blanc OK). v3.8 30/11 ~05:15Z (premier --apply ag1, 05:00Z, après les avis OK v3.7 et la décision owner a) : la pose s’est arrêtée SANS message après l’étape 3 (compte, /opt, /var/lib posés) : à l’étape 4, AG1 n’a aucune ligne Storage= active (défaut auto), grep sortait en 1 sous errexit. Retour ag1 appliqué aussitôt (compte, /opt et /var/lib retirés, vérifié), AG1 revenu à l’état d’avant. Corrections : (1) lecture de Storage par sed (jamais en échec) ; Storage=auto avec /var/log/journal présent = déjà persistant, inchangé (vérifié sur AG1) ; (2) trap ERR : tout échec non capté affiche rc, ligne, partie et le rappel du retour (testé). Revue des étapes 5-10 : leurs échecs passent par ||, pas d’autre sortie muette identifiée). v3.9 30/11 ~05:15Z (avis impl-03 v3.8, B : le trap ERR n’était pas hérité par les fonctions R1/R3/RH) : `set -Eeuo pipefail` (l.32). Testé avec un faux ssh en échec : « ÉCHEC (rc=1) … partie ag1 » affiché ; simulation et essais à blanc sans aucun message parasite sur les échecs gérés par ||. v3.10 30/11 ~05:40Z (jour J) : pose ag1 FAITE (05:20Z, TS 20261130T052044Z-998949) et passfile posé (05:21Z) ; releve-hub : règle effective = hostssl SCRAM (ligne 139) → PAS de H6 ; empreinte hub SHA256:72sDsB…ZZ3Y ; #8557 absent du hub. Constat : la partie `bg` (B1-B3) était annoncée (usage, suite) mais ABSENTE du case : écrite ici. Temps 1 = clé ag1 (cmp puis shred), known_hosts_ag1 depuis l’entrée de confiance d’agent (empreinte kC/SuTy…8d4 = clé d’hôte d’AG1, vérifiée en root), cible conforme à SHA256SUMS, reçus /root/ameesh-operator-8554-BG-<TS> (enrollment.sha256) attendus par le retour bg ; enrollment.json inchangé (contrôlé). Clé hub_vm-veille et known_hosts_hub reportées au temps 2 (AVEC_HUB=1) : le pare-feu du hub (BG-IN) n’ouvre que 5432 à BG. Essai à blanc en root BG (docker nsenter) : conforme. v3.11 30/11 ~05:35Z (avis cx2 v3.10, B : le temps 2 avec AVEC_HUB=1 ne pouvait pas suivre le temps 1) : « bg » = temps 1 seul (clé ag1, known_hosts_ag1, cible) ; nouvelle partie « bg-hub » = REPRISE du temps 2 : exige les 3 artefacts du temps 1 présents (agent 0600) et la cible identique à la cible relue, pose seulement la clé vm-veille (cmp puis shred) et known_hosts_hub (keyscan accepté seulement si empreinte = FP_HUB), reçus distincts /root/ameesh-operator-8554-BG-HUB-<TS> ; le retour bg <TS du temps 1> retire les deux temps. Bac à sable (copie du script, E et reçus dans un dossier jetable, sous agent) : bg-hub avant bg → STOP ; bg → posé ; bg rejoué → STOP ; bg-hub → posé ; mauvaise empreinte → STOP ; retour bg → tout retiré. v3.12 30/11 ~05:50Z : bg posé 05:39Z (TS 20261130T053915Z-1006992) ; tests fin : ECHEC connexions vm_probe (psql en user/base vm-operator) et santé rouge. Cause : R1/R3 passaient leurs arguments par « ssh … bash -s -- "$@" », que le shell distant redécoupe aux espaces ; à l’étape 7, le DSN est arrivé réduit à « host=10.78.0.10 » (remote-database.json sur AG1). Correctif : R1/R3 transmettent les arguments comme RH (« set -- » en %q) ; test faux ssh (espaces, apostrophe : 3 arguments intacts), releve réel OK. Suite : retour ag1, puis pose ag1 + passfile à nouveau (BG inchangé), puis tests fin.
Code de référence **M = 92b8c24033da676d851cdf3ba09c146479bf3456**. README `deploy/vm-adapter` et `deploy/serveur/replication` lus à ce SHA.

## 1. Écarts à lever EN LECTURE avant la pose

Les parties `releve` (AG1, AG3, BG) et `releve-hub` (hub) font ces lectures. Elles sont sans effet, même avec `--apply`.

| # | Écart | Lecture | Conséquence |
|---|---|---|---|
| E1 | État vierge (« cycle simulé 110 sur AG1 » du 12/11). | Compte, `/opt`, `/etc/ameesh-vm-adapter`, `/var/lib/ameesh-vm-*`, unités. | Un élément présent = STOP. |
| E2 | sshd d'AG1 (leçon du 11/11 : lire la configuration effective). | `sshd -T -C user=vm-operator` (`authorizedkeysfile`, `forcecommand`), `Match`, `PermitUserEnvironment`. | `Match all` ou `Match User *` avant `55-`, ou ForceCommand déjà là = STOP. Revérifié après la pose. |
| E3 | **Réplique synchrone** (EP8.3 #6947). | `releve-hub` lit : `pg_is_in_recovery`, `synchronous_standby_names`, `pg_stat_replication` (nom, adresse, état, sync_state, write/flush/replay_lag, retard en octets), slots, `mode-veille.sh etat`, âge de la dernière sauvegarde (< 26 h exigées par `entrer`), Patroni absent. | Hub non primaire, liste ≠ `ANY 1 ("ameesh-agents-1", "ameesh-agents-2")`, AG1 absent du flux (`application_name`), ou veille non `actif` = STOP et note au lot avant tout essai réel. Le relevé indique aussi si `mode-veille.sh` connaît `--pour` (#8557) et le commit de `/opt/ameesh/src`. |
| E4 | journald d'AG1. | `Storage`, `/var/log/journal`, `--list-boots`, `df /`. | Drop-in de 500M seulement si l'état n'est pas persistent. |
| E5 | Interpréteur. | `readlink -f /usr/bin/python3` (régulier, root). | Cartes avec `/usr/bin/python3` (README à M). |
| E6 | ACL des parents du venv d'ameesh, paquet `acl`. | `stat` et `getfacl`. | ACL `vm-operator` déjà présente = STOP. |
| E7 | Charge (19 agents admis). | Runners actifs, puis reçu de santé. | Reçu rouge = à traiter avant l'inscription. |
| E8 | `capacity: baseline`, candidat des rôles élus. | Carte canon (lue). | Cible inactive dans `cibles/` seule. Entrée `targets` ajoutée seulement à l'activation (mesh-design OK). |
| E9 | **DSN 10.78.0.10:5432** (#238008). | AG1 joint 10.78.0.10:5432. Sur le hub : écoute sur :5432/:6432, unités PgBouncer, lignes `pg_hba` (vm_probe, 10.78, all), rôle vm_probe en SCRAM. | #238024 : connexion directe au PostgreSQL du hub, sans PgBouncer. `releve-hub` lit la **règle effective** pour vm_probe depuis 10.78.0.11 (`pg_hba_file_rules`, v3.2) : `hostssl` ou `host` en `scram-sha-256` → **pas de H6** (v3.5) ; sinon H6(b) (partie `hub-pg-hba`). La ligne `hostssl ameesh all 10.78.0.0/24 scram-sha-256` de `reseau-prive.sh postgres` (l.161) est le cas attendu. |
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
- **H2** Poser `/usr/local/sbin/ameesh-mode-veille` (root 0755) :
  - n'accepte **que** `entrer ameesh-agents-1` (→ `mode-veille.sh entrer --pour ameesh-agents-1 --raison "vm-adapter #8029 #8554"`) et `sortir ameesh-agents-1` (→ `mode-veille.sh sortir --raison …`) ;
  - `ATTENTE_*=40` ;
  - aucune dérogation `--sans-sauvegarde`.
- **H3** Poser `/usr/local/sbin/ameesh-mode-veille-ssh` (root 0755) : `SSH_ORIGINAL_COMMAND` doit valoir exactement l'un des deux argv, sinon refus. Il fait ensuite `exec sudo -n` de l'enveloppeur avec ce même argv.
- **H4** Poser `/etc/sudoers.d/ameesh-vm-veille` (0440) : `vm-veille ALL=(root) NOPASSWD:NOSETENV: /usr/local/sbin/ameesh-mode-veille entrer ameesh-agents-1, /usr/local/sbin/ameesh-mode-veille sortir ameesh-agents-1`. Valider avec `visudo -cf` puis `visudo -c`.
- **H5** Poser `/etc/ssh/authorized_keys/vm-veille` :
  - `restrict,from="<FROM_BG>",command="/usr/local/sbin/ameesh-mode-veille-ssh"` avec la clé dédiée `hub_vm-veille` ;
  - drop-in `55-ameesh-vm-veille.conf` ;
  - `sshd -T` identique avant et après pour root et postgres ;
  - `reload ssh` sous session tenue.
- **H6(b)** *(temps 1, seulement si la règle effective n'est pas SCRAM)* Partie `hub-pg-hba` :
  - préalables : primaire, `hba_file` = `/etc/postgresql/17/main/pg_hba.conf`, ligne vm_probe absente. Règle effective lue dans `pg_hba_file_rules` (première règle `host`/`hostssl` candidate). STOP si la correspondance n'est pas décidable (nom d'hôte, samenet, mot-clé de base) ou si la règle concurrente vient d'un fichier inclus ;
  - copier `pg_hba.conf`, puis insérer le commentaire et `hostssl ameesh vm_probe 10.78.0.11/32 scram-sha-256` **avant** la ligne de la règle concurrente (en fin de fichier s'il n'y en a aucune) ;
  - si `pg_hba_file_rules` est en erreur : restaurer, sans recharger ;
  - sinon `pg_ctlcluster 17 main reload`, avec preuve que le signal a été **traité** : `pg_conf_load_time()` doit avancer en 20 s au plus. La règle du fichier doit alors être H6, sinon restaurer et recharger ;
  - `pg_hba_file_rules` décrit le fichier, pas ce qui est chargé (avis cx2 v3.2). La preuve est donc une **connexion réelle** de vm_probe depuis AG1 (préalable : passfile G8 posé), qui doit rendre `system_user` = `scram-sha-256:vm_probe` et `ssl` = t. Sinon restaurer, recharger, STOP ;
  - `tests ag1` : connexion SSL prouvée d'abord, puis sans SSL. Le refus n'est OK que si le code de sortie est ≠ 0 et que l'erreur est un refus pg_hba « no encryption ». Toute autre erreur est un ECHEC ; exception (v3.5, B2) : si la règle effective est `host … scram-sha-256`, la connexion sans SSL acceptée est une NOTE (le SSL est imposé par le DSN `sslmode=require`) ;
  - inverse : `retour … hub-pg-hba` retire **seulement** les deux lignes de #8554 (présentes une fois, consécutives). Les autres changements du fichier sont conservés. Puis `reload` prouvé (`pg_conf_load_time`) et connexion réelle depuis AG1 : refus pg_hba attendu. D'où l'ordre du retour : H6 **avant** la partie `ag1`, qui détruit le passfile.

Préalables supplémentaires du temps 2 : `mode-veille.sh` connaît `--pour`, et `/opt/ameesh/src` contient #8557 (`SHA_8557` facultatif, vérifié par `merge-base`).

### BG

Sous **agent** :
- **B0** `cle` : générer les paires ed25519 `ag1_vm-operator` et `hub_vm-veille`, et consigner les empreintes publiques.

En **root BG** (décision, trace `bg-docker-trace`) :
- **B1** Poser `ssh/ag1_vm-operator.key` et `ssh/hub_vm-veille.key` (agent 0600), avec `cmp` puis `shred` des sources.
- **B2** Poser `ssh/known_hosts_ag1` (entrée de confiance d'agent) et `ssh/known_hosts_hub`. Ce dernier vient d'un keyscan de `HUB_DEST`, accepté seulement s'il porte l'empreinte `FP_HUB` lue par la route root.
- **B3** Poser `cibles/ameesh-agents-1.json` (agent 0600), vérifiée contre `SHA256SUMS`.
- **Contrôle** : `enrollment.json` doit garder la même empreinte, avec `targets` = [ameesh-agents-3].

## 3. Ordre (un acte sensible par créneau, hors coupures 10:00Z/22:00Z et hors CI de paquet ; courrier pilote relu juste avant)

**Temps 1 (maintenant)**

1. `releve` puis `releve-hub` (lecture seule), consignés au lot. Lever E1 à E14. Un écart R4 = STOP et note.
2. Décision owner (§7). Elle nomme la route root du hub.
3. `cle --apply`, puis `ag1` à blanc et `passfile-de-ag3` à blanc.
4. `ag1 --apply` (G1-G7, G9, G10 ; G4 si besoin).
5. `passfile-de-ag3 --apply <TS>` (G8). `tests --apply pooling` est optionnel.
6. `hub-pg-hba --apply`, **seulement si** le relevé dit « H6(b) requis » (règle effective non SCRAM ou absente). Il exige le passfile G8 pour la preuve par connexion réelle.
7. `sudo … bg --apply` (B1-B3, avec `FP_HUB` et `HUB_DEST` relevés ; la clé `hub_vm-veille` est déjà posée sur BG).
8. `tests --apply fin`.

**Temps 2 (après #8557 et #9601 actifs en staging, `/opt/ameesh/src` du hub à jour — fait le 30/11 avec v1.81.0 e541d927)**

9. `hub-pare-feu` à blanc, puis `--apply` (H0, v3.13, #9601) avec `SHA_9601=1db034993fc9…` : installe l'`ameesh-bg-peer.sh` de #9601 depuis `/opt/ameesh/src`, pose le drapeau root 0644 `/etc/ameesh-bg-peer/ssh-veille`, relance `ameesh-bg-peer.service`. BG-IN attendue = 5432 + 22 vers 10.77.0.1 + DROP. Le pair BG est retiré puis remis : la liaison BG↔hub est coupée quelques secondes, l'adaptateur et le CLI de BG retentent. En cas d'échec, l'ancien script est remis, le drapeau retiré et le service relancé. Retour : `retour … hub-pare-feu <TS>`, à faire en dernier (après `retour hub`).
10. `sudo … bg-hub` (reprise de B1-B2 côté hub) avec `FP_HUB` relevé par keyscan, désormais possible.
11. `hub` à blanc : il refuse sans `--pour`. Puis `hub --apply` (H1-H5) avec `FROM_BG`.
12. `tests --apply veille`.

**Plus tard** : `tests --apply boot` au prochain redémarrage d'AG1 ; activation #8421 après la levée de R1, avec la PR carte et le feu mesh-design.

## 4. Inscription sans activation (E8 validé par mesh-design)

- La cible est posée dans `cibles/`, où elle reste inerte. Le fragment candidat `enrollment-entree-ag1.candidat.json` est gardé hors de `/etc`. L'exécutant le recopie, rempli, dans `~/.local/state/ameesh/operators/8554-ag1/` (0600).
- Contenu du fragment :
  - `standby_timeout_s: 90` **au niveau de l'inscription** : c'est le maximum admis, 120 − 30 (`STANDBY_TIMEOUT_MAX_S`) ; il doit rester ≥ `io_timeout_s` (10). L'enveloppeur attend 40 s ;
  - `targets.ameesh-agents-1` : `replica: true`, les 5 argv de `vm-commande`, et `standby_enter_argv`/`standby_exit_argv` = `/usr/bin/ssh -F none … -l vm-veille -i …/hub_vm-veille.key … -- 10.77.0.1 entrer|sortir ameesh-agents-1` ;
  - UUID à lire par l'exécutant sur le serveur Scaleway, jamais affichés.
- Validation hors ligne : `tests --apply inscription <fichier>`. La fusion se fait en mémoire et `enrollment()` du venv réel l'accepte. C'est déjà vérifié avec des UUID factices et `replica: true`.
- La fusion réelle reste l'acte d'activation de #8421 : après la PR carte (burst, guest, hook), le feu mesh-design la levée de R1 (#8557) et la partie hub.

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
3. **Hub (root)** : seulement si la veille est `mode=actif`. Sinon STOP et `sortir` d'abord. Retirer H5 (`sshd -t`), H4 (`visudo -c`), H3, H2 et H1, puis `reload ssh` sous session tenue.
1 bis. **H6(b)**, s'il a été posé, **avant AG1** : `retour … hub-pg-hba <TS>` retire seulement les deux lignes de #8554, sans écraser les changements ultérieurs. Puis `reload` prouvé, et refus réel de vm_probe depuis AG1, tant que le passfile y est.

## 6. Tests

- **`fin`** :
  - BG : 0600 agent, cible = pièce, AG1 non inscrit ;
  - sous vm-operator avec la clé dédiée : `true`, `version-mode` et `doctor` à 0 ; `quiesce` et `runners` à 1 ; `probe-receipt` d'un nonce inconnu à 75 (**sans accès base**, corrigé en v2) ; refus de `id`, `sh`, `sudo status`, argument en trop, PTY ; `journalctl -b -1` OK ou NC ;
  - clé générale refusée ; root@AG1 OK ;
  - `vm-commande` : `target()` + `preflight()`, puis `alive` à 0 ;
  - lectures root : sudoers, clé unique, `akf`, ACL, passfile, journald, `list-boots`, reçu de santé vert et frais ;
  - psql sous vm_probe : `current_user`, 0 porte fermée, `agent_mailbox` refusé.
- **`pooling`** *(optionnel, #238024)* : avec le pilote réel du venv (`writer=False`), sous vm-operator, par 10.78.0.10:5432, trois transactions :
  - SET LOCAL appliqué dans chaque transaction, sans fuite hors transaction ;
  - verrou `host-gate` relâché ;
  - `vm_probe_send` refusé par la porte ;
  - `vm_probe_receipt` à 0 ligne ;
  - tout est annulé.
- **`veille`** (temps 2) :
  - état `mode=actif` lu d'abord ;
  - `standby_exit_argv` réel (`sortir ameesh-agents-1` hors veille = no-op) doit rendre 0 ;
  - refus attendus : `id`, `etat`, `entrer`, `sortir` (sans hôte), `entrer|sortir ameesh-agents-2`, `entrer ameesh-agents-1 x`, `sortir --sans-sauvegarde x`, `sh`, PTY ;
  - état toujours `actif` ;
  - **`entrer` n'est jamais lancé.**
- **`boot`** : `journalctl -b -1` sous vm-operator, conforme à `previous_boot_end` ; `list-boots` ≥ 2.

## 7. Question de décision owner (lot #8554)

Voir `QUESTION-OWNER.txt` (≤ 900 car.).

## 8. Points incertains

- R1 est résolu par #8557, pas encore livré. La syntaxe finale (`--pour` sur `sortir` ?) est à vérifier au temps 2, et l'enveloppeur H2 à ajuster si besoin.
- R2 : présence de la ligne /24 sur le hub (`releve-hub`).
- R4 : valeur vive de la liste synchrone.
- `HUB_DEST`, `FROM_BG` et `MV` ne sont pas relevés. Ils sont supposés valoir 10.77.0.1, 10.77.0.6 et `/opt/ameesh/src/...`.
- E11 : hôte effectif de la sonde.
- Le mot de passe `vm_probe` est partagé par AG1 et AG3. Une future rotation touchera les deux passfiles.
