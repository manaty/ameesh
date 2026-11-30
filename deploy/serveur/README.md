# Profil serveur VM d'un mesh ameesh (lot L55)

Un mesh par organisation (décision 0033) : sa base, ses exécuteurs et ses
personas tournent sur **une VM de l'organisation**, pour que le travail ne
dépende plus du matériel des humains. Les appareils des humains (postes,
autres serveurs) rejoignent le mesh par un **réseau privé WireGuard**.
Postgres n'est jamais exposé sur Internet.

```
   poste d'un humain ──WireGuard (UDP 51820)──►  VM du mesh (Debian 12)
   10.77.0.N                                      10.77.0.1
   exécuteurs locaux (abonnements)                Postgres TLS (localhost, wg0)
   ameesh attach                                  ameesh-runner@<persona> (clés API)
                                                  sauvegarde quotidienne
```

## Fichiers

| Fichier | Rôle |
|---|---|
| `terraform/` | crée la VM, son IP et son groupe de sécurité (SSH restreint, WireGuard) chez Scaleway |
| `cloud-init.yaml` | premier démarrage : paquets, clone d'ameesh, lance l'installation |
| `installer-serveur.sh` | installation idempotente : WireGuard, Postgres TLS, utilisateur `ameesh`, ameesh, gabarits systemd, sauvegardes |
| `docker-rootless.sh` | Docker rootless pour `ameesh` (#5784) : paquets, plages subordonnées, `dockerd-rootless.sh` épinglé (moby, empreinte vérifiée), unité `docker.service` utilisateur, `DOCKER_HOST` des unités utilisateur et des exécuteurs. Jamais le groupe `docker` : un compte encore membre arrête l'installation, la bascule se fait d'abord (`docs/design/etudes/l5502-docker-rootless.md` §4) |
| `ameesh-runner@.service` | un exécuteur par persona, service système sous `ameesh` |
| `ameesh-sauvegarde.{service,timer}`, `sauvegarder-base.sh` | `pg_dump` quotidien (répertoire 0700, dumps 0600), rétention locale par catalogue privé et protection rollback, copie hors de la VM si configurée ; les sauvegardes non inscrites sont conservées. `ameesh alerts` vérifie que la base a bien été lue dans la fenêtre (`mesh_backup_unseen`, PostgreSQL 16 et suivants) : accorder `mesh_backup_window` à `OnCalendar` si le minuteur change |
| `ajouter-appareil.sh` | déclare un appareil dans WireGuard et affiche sa configuration |
| `terraform/reseau-prive/`, `reseau-prive.sh`, `RESEAU-PRIVE.md` | EP8.2 : réseau privé Scaleway des nœuds de base (cartes, adresses fixes, Postgres et `pg_hba` sur le sous-réseau, essai hub arrêté, chemin du poste) |

## Mise en place (actes de l'opérateur)

1. **Profil de l'organisation.** Un poste qui sert plusieurs organisations a
   **un profil Scaleway nommé par organisation, et aucun profil par défaut** :
   `scw` sans `-p` échoue au lieu d'agir chez la mauvaise organisation. Les
   agents passent toujours `-p <organisation>` et vérifient avant toute
   écriture : `scw -p <organisation> account project list`. Terraform exige
   le profil et l'identifiant de l'organisation, et refuse un projet qui n'en
   fait pas partie (0033 §1).
2. **Créer la VM** :

   ```bash
   cd deploy/serveur/terraform
   cat > mesh.auto.tfvars <<EOF
   scw_profile     = "<profil nommé de l'organisation>"
   organization_id = "<identifiant de l'organisation Scaleway>"
   project_id      = "<projet de l'organisation>"
   organisation    = "<id court>"
   instance_type = "PRO2-S"
   ssh_cidrs     = ["<IP d'administration>/32"]
   ameesh_ref    = "<étiquette ou commit>"
   EOF
   terraform init && terraform plan && terraform apply
   ```

   `*.tfvars` et l'état Terraform ne sont pas versionnés. Garder l'état hors
   du dépôt, dans un stockage d'objets de l'organisation par exemple.
3. **Attendre l'installation** : `ssh root@<ip> 'cloud-init status --wait && cat /root/ameesh-serveur.txt'`.
   Le journal est dans `/var/log/ameesh-installation.log`.
4. **Ajouter les appareils** : `ajouter-appareil.sh <nom>` sur la VM. Copier la
   configuration affichée dans `/etc/wireguard/ameesh.conf` sur l'appareil,
   puis `wg-quick up ameesh`. La base est joignable en
   `postgresql://ameesh@10.77.0.1:5432/ameesh?sslmode=require` ; le mot de
   passe est dans `/etc/ameesh/db.env` sur la VM et n'est jamais affiché.
5. **Canon** : déclarer l'hôte (`hotes/<organisation>-mesh-1.md`) dans le canon
   de l'organisation, renseigner `canons` dans
   `/home/ameesh/.config/ameesh/config.json`, puis
   `runuser -l ameesh -c "ameesh canon sync --fetch"`.
6. **Clés des harnais** : dans `/etc/ameesh/harnais.env` (`0640 root:ameesh`),
   uniquement des **clés API de l'organisation** (0033 §3). Les abonnements
   des humains restent sur leurs appareils.
7. **Lancer une persona** : `systemctl enable --now ameesh-runner@<persona>`.

## Restauration : contrôles après COMMIT (#9604)

Une restauration logique (dump) se contrôle **après son COMMIT, en deux
temps : avant puis après la relance des exécuteurs** : le dump ne restitue
que les lignes écrites, alors que les runners, baux, jalons, verdicts et veilles vivent aussi en base. R3
(#9565) a rendu la base au dump de 03:38Z puis l'a remise en service sans ces
contrôles : trois agents d'AG3 sans runner, des identités vivantes arrêtées
par la restauration, des lots livrés sans jalon terminal ni verdict, et une
veille muette. `ameesh doctor --after-restore` (#9604) fait ces contrôles en
lecture seule (SELECT) sur la base restaurée ou sur une copie :

```bash
# sur la base vive, AVANT la restauration : registre + maxima de séquences
ameesh doctor --after-restore --dsn "$DSN" --export-before etat-avant.json

# après le COMMIT, avant de relancer les exécuteurs : (b) à (e), (a) différé
ameesh doctor --after-restore --dsn "$DSN" --before etat-avant.json

# après relance des exécuteurs, avant d'ouvrir le trafic : (a) vivant
ameesh doctor --after-restore --dsn "$DSN" --before etat-avant.json --after-restart
```

| id | Contrôle | Défaut |
|---|---|---|
| (a) | Avant relance : chaque agent placé (`placement_ref`, `mode=execute`, non retiré) a un hôte. Après relance (`--after-restart`) : bail valide sur son hôte et `runner_seen_at` frais (≥ 2 × l'intervalle de bail, 120 s au moins) | agent sans hôte ; runner mort ou bail absent/expiré |
| (b) | Aucune identité vivante avant la restauration n'est arrêtée ou absente après | ligne arrêtée par la restauration, ou disparue |
| (c) | Dans la fenêtre `--since` (7 jours par défaut), chaque lot livré/fusionné a un jalon terminal **après** son dernier gel ; les verdicts manquants ou le quorum incomplet sont signalés (WARN) pour tout lot de la fenêtre, et un lot terminal sans gel conservé aussi | jalon terminal antérieur au gel |
| (d) | Chaque veille a émis dans 3 × sa période (15 min au moins) et son sender existe et n'est pas arrêté | veille muette ou sender arrêté |
| (e) | Chaque séquence est au-dessus des maxima restaurés **et** des maxima d'avant prouvés, et aucun id post-incident n'est réutilisé | `last_value` sous un maximum, ou ids d'après l'incident sans borne déclarée (#9568) |

**État d'avant, obligatoire.** (b) compare le registre restauré au registre
d'avant ; (e) compare les séquences aux maxima d'avant. Le seul export qui
prouve les deux est `--export-before`, joué sur la base vive avant la
restauration (JSON `ameesh-after-restore-before/1`, fichier 0600). L'export
doit couvrir **toutes** les séquences restaurées : un binding absent (export
partiel, table apparue depuis) n'est pas un plancher nul, il rend (e) non
concluant. Un schéma de copie (`--before-schema <schéma>`) ne prouve (e) que
s'il porte toutes les tables des séquences ; un fichier réduit au registre
(ancien format, liste de lignes) ne prouve pas les planchers. Sans aucune
référence, toute ligne arrêtée par la restauration est un défaut.

**Deux temps.** Avant la relance, (a) ne peut pas exiger un heartbeat : une
restauration suivie d'un arrêt a forcément des baux échus. Le premier passage
vérifie donc (b) à (e) et l'hôte des agents ; après relance, le second
(`--after-restart`) exige les runners vivants **avant** d'ouvrir le trafic.

**Codes de sortie** : `0` vert (les WARN ne bloquent pas), `1` au moins un
défaut — ne pas relancer les exécuteurs, corriger la cause ou restaurer une
autre cible ; `2` non concluant (base injoignable, état d'avant illisible,
maxima d'avant non prouvés, borne post-incident illisible). `--json` rend le
rapport `ameesh-after-restore/1`.

## Retour arrière

- **Une persona** : `agent-runner stop <persona>`, puis `systemctl disable --now ameesh-runner@<persona>`.
  Elle peut ensuite reprendre sur un poste avec la même procédure, à condition
  que sa session y soit présente. La sauvegarde des sessions (lot L53,
  `ameesh session restore`) n'est pas encore dans main : à défaut,
  `ameesh resume <persona> --fresh`.
- **La VM** : `pg_dump` final (`systemctl start ameesh-sauvegarde`), copie
  hors de la VM, puis `terraform destroy`.

## Limites connues de ce lot

- Un seul rôle Postgres `ameesh` pour tout le mesh : les rôles par hôte et par
  agent sont le lot L56.
- Les personas partagent l'utilisateur Unix `ameesh` : l'isolation par
  utilisateur ou par pod est le volet E de l'étude v2.
- Les harnais (Node, `dsh`, `codex`, `claude`) ne sont pas installés par ce
  lot : chaque organisation installe ceux de ses personas.
- Éprouvé dans un conteneur Debian 12 avec systemd (installation rejouable,
  TLS imposé sur wg0, sauvegarde, ajout d'appareil, `ameesh doctor`), puis
  sur la VM du mesh de Manaty, où ce code tourne depuis la bascule du
  2026-10-10.

## Mise à jour

Une fois installé, le serveur se met à jour depuis le poste avec
[`deploy/mise-a-jour/vm.sh`](../mise-a-jour/vm.sh) (procédure :
`docs/BASCULE.md`). `vm.sh installer` ne fait que remplacer le code et le
paquet : le gabarit `ameesh-runner@.service` et le script de sauvegarde
installés ne changent que si l'on rejoue `installer-serveur.sh`, sans risque
(idempotent) : `ORGANISATION=<id> /opt/ameesh/src/deploy/serveur/installer-serveur.sh`.
Le rejeu réinstalle aussi `sauvegarder-prive.py` et `retention-scaleway.py` en
0755 root:root ; le passage suivant du service resserre le répertoire en 0700
et normalise les dumps existants en 0600 sans les réécrire (#1305/#1309).
Après le rejeu, `systemctl start ameesh-sauvegarde.service` doit rendre
`Result=success` et un nouveau dump 0600 ; l'objet distant se vérifie ensuite
avec l'identité de récupération.
