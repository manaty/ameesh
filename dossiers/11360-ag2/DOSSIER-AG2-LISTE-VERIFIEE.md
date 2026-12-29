# #11360 — AG2 (`ameesh-agents-2`) et l'adaptateur VM : liste vérifiée, brouillons et preuve de relève

**Brouillon en lecture seule — aucun geste root, aucune modification d'hôte.**
Partie agent de #9721 (geste réservé au bureau), sans root. Sources : dossier #9721 v4.2
(`origin/dossier/9721-ag2`, tête `0ba20dc8d`), dossier #8554 v3.19 (`origin/dossier/8554-ag1`,
tête `1f13c7d34`), #6002 (AG3), canon `9e46146d4` (2026-12-28), `deploy/vm-adapter` de `main`
`6ac5dae69` (release 2.53.0 du 29/12). Relevé de rôle du 2026-12-29 01:57Z.

## 1. Dérive constatée : le geste de #9721 est déjà fait

Les événements de #9721 (`work_item_events`) et la base montrent que la pose, l'activation et le
premier cycle complet ont déjà eu lieu :

- 03/12 : ménage disque (22,21 Gio libres), `uuid --apply`, `cle --apply`, `ag2 --apply`
  (G1-G10, `PROBE=mty-amh-impl-08`, `SHA_GARDE_9721=f7095a0a`).
- 04/12 15:06Z : `pre-activer --apply` rc 0 (garde hook, E15 OK vers AG1 ready+fresh, aucune CI de
  paquet, créneau, tests fin, inscription hors ligne). 15:07:23Z : `activer --apply` rc 0 ;
  `enrollment.json` `targets = AG1, AG2, AG3` ; sauvegarde
  `enrollment.json.avant-9721-20261204T150723Z`.
- 04/12 15:20:19Z : PR canon de remise du hook fusionnée (merge
  `96217b9e9b11212df21d9b06b966ed80fe10531e`), `lifecycle_hook` remis dans la carte d'AG2 après
  la PR canon de garde (merge `f7095a0a83533bd372e2e1d17be2605995841b84`). 15:28Z :
  `verifier-hook` rc 0.
- 07/12 : essai 5, cycle complet observé : drain 16:16Z → `idle-drained` stoppé 17:41:51Z →
  démarrage 18:41:24Z → santé OK et prises ouvertes 18:56:58Z (`vm_adapter_requests` :
  gén. 10/époque 14, `draining done`, `idle-drained done compute stopped`, `busy done healthy and
  reconciled`).
- Base au 29/12 : `ameesh-agents-2` en `available`, gén. 14, époque 18, `claims_open=t` ;
  `vm_adapter_observations` : `running`, `on_since 2026-12-27 07:59:57Z`, dernier relevé
  27/12 08:10:47Z.

**Conséquence : ne pas rejouer la pose de #9721.** Le critère « Fait » de #9721 est atteint depuis
le 07/12 alors que le lot est resté `intake` ; sa clôture revient à mesh-design, et les valeurs
vivantes (UUID, sonde, cartes) sont détenues par le bureau sur BG. Les brouillons ci-dessous sont
la liste vérifiée et les gabarits de référence, pas une autorisation de rejouer un geste.

## 2. Liste vérifiée pour AG2

Tous les éléments ci-dessous ont été posés par #9721 (sources : dossier v4.2 et événements
03–04/12) ; le bureau les relit en lecture avant tout nouveau geste. La référence complète des
commandes et du retour est `origin/dossier/9721-ag2` v4.2 (scripts, `SHA256SUMS`, simulateurs).

| Élément | Attendu (AG2 sauf mention BG) | Référence |
|---|---|---|
| Compte `vm-operator` | Compte système, shell `/bin/sh`, mot de passe verrouillé, groupe `systemd-journal` seul en plus ; `/var/lib/ameesh-vm-remote` 0700 `vm-operator` ; `/var/lib/ameesh-vm-health` 2750 `ameesh:vm-operator` ; ACL `--x` sur les parents du venv d'`ameesh`, sans ACL par défaut | v4.2 G1, G3, G9 ; README « Préparer l'installation » |
| Accès SSH opérateur | Clé dédiée `ag2_vm-operator` en commande forcée (`/opt/ameesh-vm-adapter/venv/bin/python -I /opt/ameesh-vm-adapter/remote/vm-remote.py dispatch`), `AuthorizedKeysFile /etc/ssh/authorized_keys/vm-operator`, drop-in `/etc/ssh/sshd_config.d/55-ameesh-vm-operator.conf`, ni terminal, ni agent, ni transfert, ni tunnel, `PermitUserEnvironment no` global ; `sshd -t`/`-T` puis `reload ssh` sous session tenue | v4.2 G5 ; `remote/sshd-match.example`, `remote/authorized_keys.example` |
| Sudoers | Une seule ligne : `vm-operator ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff --no-block`, validée `visudo -c` | v4.2 G6 ; `remote/sudoers.example` |
| Journald persistant | Drop-in `/etc/systemd/journald.conf.d/persistent.conf`, `Storage=persistent`, `SystemMaxUse=256M` pour AG2 (mesh-design #242566), `systemctl restart systemd-journald` puis `journalctl --flush`. Preuve **sous `vm-operator`** : `journalctl --list-boots` liste le boot précédent et `journalctl -b -1 -n 1 -o cat --no-pager` rend sa dernière ligne, conforme à `previous_boot_end` | v4.2 G4 ; README étape 5 ; `remote/journald.conf.example` |
| Scripts et unités remote | `/opt/ameesh-vm-adapter` root:root non inscriptible (ni groupe ni autres), `src-<sha12>` et `venv-<sha12>` avec lien `venv`, `remote/vm-remote.py`, `checks/health.py`, `checks/venv-processus.py` ; unités utilisateur `ameesh-vm-health.{service,timer}` chez `ameesh` ; version installée vérifiée avant tout geste (au 04/12 : alignée sur BG 1.87.0, puis mise à jour par staging/catchup) | v4.2 G2, G10 ; README « Préparer l'installation » 1–2 et `controles-vm` |
| Cartes `/etc/ameesh-vm-adapter` | `remote.json` (root:`vm-operator` 0640), `remote-database.json` (0640), `health-reader.json` (0640), `health-producer.json` (root:root 0644) ; voir `cartes/` pour les gabarits. Schéma et base repris d'AG3 ; DSN sans mot de passe, rôle `vm_probe` | v4.2 G7 ; README étapes 2 et 6 ; #6002 |
| `cible.json` | `/etc/ameesh-vm-adapter/cibles/ameesh-agents-2.json`, `vm-operator` 0600, sans lien ; schéma `commandes/cible.example.json` ; voir `cible-ameesh-agents-2.json` (valeurs à relever marquées) | v4.2 BG B3 ; README « Commandes par VM » |
| UUID Scaleway | `server_id`, `project_id`, zone `fr-par-1` lus dans les métadonnées d'AG2 (`curl http://169.254.42.42/conf?format=json`) ou l'API Scaleway, écrits en 0600 dans l'entrée privée, **jamais affichés ni journalisés** ; placeholders dans `enrollment-entree-ag2.candidat.json` | v4.2 partie `uuid` ; événement 03/12 21:22Z |
| Entrée d'inscription | `targets[ameesh-agents-2]` avec `replica: true`, `standby_timeout_s` 90, `release_windows` 11:00/23:00 Europe/Paris, les 5 argv `vm-commande.py`, `standby_enter_argv`/`standby_exit_argv` exacts `entrer|sortir ameesh-agents-2` via `vm-veille` sur `10.77.0.1`, UUID et sonde remplis | v4.2 §4 ; `enrollment-entree-ag2.candidat.json` ; `enrollment.example.json` |
| Hook de la carte canon d'hôte | Ligne canon seulement, aucune configuration d'AG2 : `policy.lifecycle_hook: "@ameesh-python -m ameesh.vm_adapter request"` sous `runs_interface: none` ; présente au canon `9e46146d4`, remise par la PR canon de remise après la PR canon de garde | v4.2 E16, §3 9 bis ; `hotes/ameesh-agents-2.md` |
| Accès `vm_probe` | PostgreSQL direct du hub `10.78.0.10:5432`, base et schéma d'AG3, rôle `vm_probe`, `sslmode=require`, passfile `vm_probe.pgpass` 0600 `vm-operator` dans `/var/lib/ameesh-vm-remote`, copié d'AG3 avec seul `hôte:port` réécrit. H6 (`hostssl ameesh vm_probe 10.78.0.12/32 scram-sha-256` + reload prouvé) **seulement** si la règle effective `pg_hba` n'est pas SCRAM ou est absente ; le relevé du 03/12 l'a trouvée `hostssl SCRAM` → pas de H6 | v4.2 G8, H6 ; #6002 ; événement 03/12 21:22Z |

## 3. Écart propre à AG2 : relève de `mesh-design` avant le premier drainage

AG2 porte `mesh-design` (et `orchestrateur`, `auditeur`). Le hub `manaty-mesh-1` (`capacity:
services`, sans rôle) porte la base et les baux ; depuis #8421, `elected_guard()` renvoie le hub,
donc AG2 se draine automatiquement même candidat de rang 1. **La relève doit être prouvée avant
tout drainage.**

**Critère (fermé par défaut, E15 v2)** — pour chaque rôle dont AG2 est candidat :

- le canon synchronisé contient `mesh-design` et au moins un autre candidat que `AMEESH_HOST` ;
- cet autre candidat satisfait **l'une** des deux branches :
  1. **en ligne et prêt** : `ameesh role status <rôle> --json`, lu sous `ameesh` sur AG2, rend 0
     et un seul objet JSON ; `name == rôle`, `stopped` faux, et le candidat `host !=
     ameesh-agents-2` est présent avec `ready == true` **et** `fresh == true` ;
  2. **inscrit et réveillable** : `enrollment.json` de BG est lisible, `enabled == true` et
     l'hôte figure dans `targets` ;
- toute erreur SSH, de commande ou de JSON est nommée et compte comme écart ; sans autre
  candidat, ou sans preuve positive, c'est un STOP.

**Commande de contrôle (lecture seule).** Sur AG2, sous `ameesh` :

```sh
runuser -u ameesh -- env HOME=/home/ameesh /home/ameesh/.local/bin/ameesh role status mesh-design --json
```

puis même commande pour `orchestrateur` et `auditeur`. Lecture des critères, sans root :

```sh
ameesh role status mesh-design --json | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["name"] == "mesh-design" and not d["stopped"]
ok = [c["host"] for c in d["candidates"]
      if c["host"] != "ameesh-agents-2" and c.get("ready") is True and c.get("fresh") is True]
print("relève prouvée par", ok) if ok else sys.exit("STOP: aucun autre candidat prêt et frais")
'
```

Branche inscription (sur BG, sans afficher de secret) :

```sh
python3 -c '
import json
e = json.load(open("/etc/ameesh-vm-adapter/enrollment.json"))
assert e.get("enabled") is True and "ameesh-agents-1" in e.get("targets", {})
print("relève prouvée par inscription")
'
```

**Preuve actuelle — relevé 2026-12-29 01:57Z, lecture seule depuis AG1** (canon `9e46146d4`,
`ameesh role status` pour les trois rôles) :

- canon : `mesh-design` candidats `[ameesh-agents-2, ameesh-agents-1, ameesh-agents-3]` ;
  `orchestrateur` `[ameesh-agents-2, ameesh-agents-1]` ; `auditeur`
  `[ameesh-agents-2, ameesh-agents-1, ameesh-agents-3]` ;
- détenteur actuel : AG2 pour les trois rôles (époques 613, 537, 611) ;
- `ameesh-agents-1` est candidat **`ready=true`, `fresh=true`** pour les trois rôles (âges 4–52 s) ;
  `ameesh-agents-3` est `admitted` mais silencieux (`ready=false`, `fresh=false`) pour
  `mesh-design` et `auditeur`, non candidat pour `orchestrateur` ;
- `enrollment.json` porte `targets = AG1, AG2, AG3` depuis le 04/12 15:07:23Z.

Le critère est donc satisfait par les deux branches (AG1 prête et fraîche, et AG1/AG2/AG3
inscrits). La preuve reste à refaire avant tout nouveau drainage si AG1 devient non prête ou si
l'inscription change ; AG3 seule ne suffit pas tant qu'elle est silencieuse, mais son inscription
la rend réveillable. Le premier drainage, lui, a déjà eu lieu le 07/12 et son cycle complet est
observé (§1) ; `#9721` peut être clôturé.

## 4. Brouillons joints et valeurs à relever

- `cible-ameesh-agents-2.json` — brouillon `cible.json` (schéma courant de `commandes/cible.example.json`).
- `enrollment-entree-ag2.candidat.json` — fragment `targets[ameesh-agents-2]`, hors `/etc`.
- `cartes/` — gabarits des quatre cartes `/etc/ameesh-vm-adapter` : `remote.json`,
  `remote-database.json`, `health-reader.json`, `health-producer.json`.

Valeurs marquées `__...__` à relever sur l'hôte ou sur BG avant usage :

- `probe_agent` : `__SONDE_AG2_A_CHOISIR__`. Candidate vérifiée au 03/12 : `mty-amh-impl-08`
  (placée sur AG2 seule, DeepSeek, idle au 29/12 01:57Z) ; revérifier runner actif et courrier
  livré dans les 24 h au moment du geste. La carte vivante posée par #9721 porte déjà la sonde.
- `ssh.destination` : `78.232.60.1` (valeur v4.2, à reconfirmer avant geste) ; empreintes de clé
  d'hôte dans `known_hosts_ag2`.
- `ameesh_config` : `/etc/ameesh-vm-adapter/ameesh.json` (valeur du dossier v4.2 appliqué) ;
  l'exemple courant de `main` nomme `ameesh.toml` : le bureau confirme le chemin réel sur BG.
- UUID Scaleway : `__SERVER_ID_AG2__A_LIRE_PAR_L_EXECUTANT__` et
  `__PROJECT_ID_AG2__A_LIRE_PAR_L_EXECUTANT__`, lus par la partie `uuid` de v4.2, jamais affichés
  (déjà en place dans l'inscription vivante).
- Cartes : `__SCHEMA_AG3__A_RELEVER__`, `__BASE_AG3__A_RELEVER__`, `__UID_AMEESH_AG2__A_RELEVER__`
  (lire sur AG2 ou reprendre d'AG3) ; DSN recopié de la carte AG3 sans mot de passe ; passfile
  copié d'AG3 avec seul `10.78.0.10:5432` réécrit ; mot de passe partagé `vm_probe` accepté
  (point tranché #242566).

## 5. Suite

1. Bureau : relire en lecture l'état vivant sur BG/AG2 si un doute subsiste ; ne rejouer aucun
   geste de pose (déjà fait, §1). Vérifier la version installée (`controles-vm`) et la carte
   canon avant toute modification.
2. Mesh-design : clôturer #9721 (critère « Fait » atteint le 07/12) et traiter #11360 comme
   dossier de référence.
3. Relecture d'une autre famille requise (classe sensible, hôtes) ; PR en brouillon.
