# SPDX-License-Identifier: AGPL-3.0-only
"""#6868 : scripts de réplication PostgreSQL 17 (EP8.3a), témoins sur des faux.

Aucun hôte réel, aucun réseau : `psql`, `pg_ctlcluster`, `pg_isready`,
`pg_basebackup`, `pg_rewind`, `runuser` et `hostname` sont des doublures sous
un répertoire jetable, pilotées par des fichiers d'état. Les témoins portent
sur les points sensibles du lot (SQL, droits) :

- l'inventaire (primaire `manaty-mesh-1`, le hub, nosync/nofailover ; `ANY 1`
  limité aux deux VM d'agents) et ses refus ;
- la configuration idempotente (`conf.d`, bloc marqué de `pg_hba`, rechargement,
  redémarrage seulement sur demande) ;
- l'amorçage sans standby : liste synchrone vide (les COMMIT n'attendent pas),
  puis activation avec un candidat en flux, et `--sans-synchrone` ;
- les rôles `replicator` (LOGIN REPLICATION) et `rewind` (quatre fonctions,
  pas superuser), les slots, et le pgpass 0600 ;
- la promotion manuelle (split brain, nofailover, borne WAL rejouée ; un
  candidat en retard est refusé, `--force` dit la perte possible) ;
- le fichier de secrets doit appartenir à l'utilisateur effectif avant source ;
- `pg_basebackup -X stream -S <slot> -R` et le re-seed qui déplace les données ;
- `pg_rewind`, la re-pose de la configuration copiée par le rewind et l'échec
  qui n'est pas masqué ;
- le retour arrière sans perte de données, grants pg_rewind révoqués avant
  `DROP ROLE` ;
- `etat.sh` : colonnes réelles de `pg_stat_wal_receiver` (pas de `*_lag`) ;
- le mode veille (#8027) : primaire sur le hub exigé, sauvegarde logique
  récente exigée (dérogation consignée), fin des tours réellement en cours
  attendue (baux des runners idle ignorés), liste synchrone vidée et
  consignée, annulation d'une entrée échouée (liste rétablie), rejeu sans
  défaire une veille active, réveil après rattrapage, refus si un autre
  gestionnaire tient la liste ;
- l'arrêt d'une seule réplique (#8557) : `entrer --pour` ne touche à rien
  quand l'autre candidate est en flux, rattrapée et non marquée (aucun
  rechargement, sauvegarde ni attente des tours), vide la liste sinon sans
  attendre les tours du mesh, refuse un nom hors inventaire, et sérialise deux
  entrées concurrentes par un verrou ; les marques de partantes ne sont
  effacées que par le `sortir --pour` de leur propre réplique, après retour
  confirmé (en flux et rattrapée) — un sortir, même hors veille, ne lève
  jamais la marque des autres hôtes, et le réveil global exige une ancre non
  marquée ; un `sortir --pour` sans rattrapage échoue (liste et dette
  conservées), même hors veille, et un échec d'effacement de la marque échoue
  aussi (marque et dette conservées, en veille comme hors veille) ;
- aucun mot de passe en argument de processus.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
REPLICATION = ROOT / "deploy" / "serveur" / "replication"
SCRIPTS = tuple(sorted(REPLICATION.glob("*.sh")))

REPLICATOR_PASSWORD = "Replicator-Secret-0123456789abcdef"
REWIND_PASSWORD = "Rewind-Secret-0123456789abcdef"

FAKE_PSQL = r'''
import os
import pathlib
import re
import sys

state = pathlib.Path(os.environ["FAKE_STATE"])
journal = pathlib.Path(os.environ["FAKE_JOURNAL"])
stdin_log = pathlib.Path(os.environ["FAKE_STDIN"])

argv = sys.argv[1:]
with journal.open("a", encoding="utf-8") as out:
    out.write("psql " + " ".join(argv) + "\n")

hote = None
sql = None
i = 0
while i < len(argv):
    arg = argv[i]
    if arg == "-h":
        hote = argv[i + 1]
        i += 2
    elif arg in ("-c", "-tAc", "-Atc"):
        sql = argv[i + 1]
        i += 2
    elif arg in ("-d", "-U", "-p", "-v"):
        i += 2
    elif arg.startswith("-tAc") or arg.startswith("-Atc"):
        sql = argv[i + 1]
        i += 2
    else:
        i += 1

base = state if hote is None else state / "hotes" / hote
if hote is not None and not base.is_dir():
    sys.stderr.write("psql: error: connection to server refused\n")
    sys.exit(2)
if (base / "illisible").exists():
    sys.stderr.write("psql: error: role lookup failed\n")
    sys.exit(2)

DEFAUT = {
    "wal_level": "replica",
    "wal_log_hints": "on",
    "max_wal_senders": "10",
    "max_replication_slots": "10",
    "full_page_writes": "on",
    "ssl": "on",
    "listen_addresses": "localhost,ameesh-agents-1",
    "password_encryption": "scram-sha-256",
    "synchronous_standby_names": 'ANY 1 ("ameesh-agents-1", "ameesh-agents-2")',
}


def lire(nom, defaut=""):
    chemin = base / nom
    if chemin.exists():
        return chemin.read_text(encoding="utf-8").strip()
    return defaut


def ecrire(nom, texte):
    (base / nom).write_text(texte, encoding="utf-8")


def slots():
    chemin = base / "slots"
    if not chemin.exists():
        return []
    return [ligne.split("|") for ligne in chemin.read_text(encoding="utf-8").splitlines() if ligne]


def ecrire_slots(lignes):
    ecrire("slots", "".join("|".join(ligne) + "\n" for ligne in lignes))


def lsn(texte):
    haut, bas = texte.strip().split("/", 1)
    return (int(haut, 16) << 32) + int(bas, 16)


if sql is None:
    texte = sys.stdin.read()
    with stdin_log.open("a", encoding="utf-8") as out:
        out.write(texte + "\n--FIN--\n")
    for nom in ("replicator", "rewind"):
        if "CREATE ROLE " + nom in texte or "ALTER ROLE " + nom in texte:
            (base / ("role_" + nom)).touch()
    grants = base / "grants"
    if "GRANT EXECUTE" in texte:
        ecrire("grants", texte)
    if "REVOKE EXECUTE" in texte and grants.exists():
        # Elles ne dépendent plus du rôle : DROP ROLE peut passer.
        grants.unlink()
    if "DROP ROLE IF EXISTS rewind" in texte:
        if (base / "role_rewind").exists() and grants.exists():
            sys.stderr.write(
                'psql: error: role "rewind" cannot be dropped because some '
                "objects depend on it\n")
            sys.exit(1)
        (base / "role_rewind").unlink(missing_ok=True)
    if "DROP ROLE IF EXISTS replicator" in texte:
        (base / "role_replicator").unlink(missing_ok=True)
    sys.exit(0)

q = " ".join(sql.split())

if q.startswith("SHOW "):
    parametre = q.split()[1]
    if parametre == "synchronous_standby_names" and (base / "sync_gele").exists():
        # Simule un autre gestionnaire (Patroni) qui tient la valeur.
        print((base / "sync_gele").read_text(encoding="utf-8").strip())
    else:
        print(lire("params/" + parametre, DEFAUT.get(parametre, "")))
elif "pg_is_in_recovery()" in q:
    print(lire("in_recovery", "f"))
elif "pg_create_physical_replication_slot" in q:
    nom = re.search(r"pg_create_physical_replication_slot\('([^']+)'", q).group(1)
    if not any(ligne[0] == nom for ligne in slots()):
        ecrire_slots(slots() + [[nom, "f", "reserved"]])
elif "pg_terminate_backend" in q and "pg_replication_slots" in q:
    nom = re.search(r"slot_name = '([^']+)'", q).group(1)
    ecrire_slots([[ligne[0], "f", ligne[2]] if ligne[0] == nom else ligne
                  for ligne in slots()])
    print("1")
elif "pg_drop_replication_slot" in q:
    nom = re.search(r"slot_name = '([^']+)'", q).group(1)
    ecrire_slots([ligne for ligne in slots()
                  if not (ligne[0] == nom and ligne[1] != "t")])
elif "coalesce(invalidation_reason" in q and "SELECT slot_name, active, wal_status" in q:
    for ligne in slots():
        raison = ligne[3] if len(ligne) > 3 else ""
        print("|".join([ligne[0], ligne[1], ligne[2], raison]))
elif "active ||" in q and "coalesce(invalidation_reason" in q:
    # PostgreSQL 17 concatène le booléen en texte « true »/« false » : le
    # témoin reproduit ce piège vu en relecture (#11289).
    nom = re.search(r"slot_name = '([^']+)'", q).group(1)
    for ligne in slots():
        if ligne[0] == nom:
            raison = ligne[3] if len(ligne) > 3 else ""
            actif = "true" if ligne[1] == "t" else "false"
            print(actif + "|" + raison)
elif "coalesce(invalidation_reason" in q and "slot_name = '" in q:
    nom = re.search(r"slot_name = '([^']+)'", q).group(1)
    for ligne in slots():
        if ligne[0] == nom:
            raison = ligne[3] if len(ligne) > 3 else ""
            print(ligne[1] + "|" + raison)
elif "SELECT active FROM pg_replication_slots" in q:
    nom = re.search(r"slot_name = '([^']+)'", q).group(1)
    for ligne in slots():
        if ligne[0] == nom:
            print(ligne[1])
elif "SELECT 1 FROM pg_replication_slots" in q:
    nom = re.search(r"slot_name = '([^']+)'", q).group(1)
    if any(ligne[0] == nom for ligne in slots()):
        print("1")
elif "SELECT slot_name, active, wal_status FROM pg_replication_slots" in q:
    for ligne in slots():
        print("|".join(ligne))
elif "replay_lsn >= pg_current_wal_flush_lsn()" in q:
    # #8027 : répliques en flux ET rattrapées (replay >= flush du primaire).
    noms = set(re.findall(r"'([^']+)'", q.split(" IN (", 1)[1]))
    flush = lsn(lire("flush_lsn", "0/0"))
    chemin = base / "replication"
    if chemin.exists():
        for ligne in chemin.read_text(encoding="utf-8").splitlines():
            champs = ligne.split("|")
            if (len(champs) >= 5 and champs[0] in noms
                    and champs[1] == "streaming" and lsn(champs[4]) >= flush):
                print(champs[0])
elif "FROM agent_registry" in q and "count(*)" in q:
    # #8027 : un bail vivant d'agent idle ne compte pas ; seul un tour
    # réellement en cours (status = 'running') bloque la veille.
    if "status = 'running'" in q:
        print(lire("tours", "0"))
    else:
        print(lire("baux", lire("tours", "0")))
elif "SELECT application_name FROM pg_stat_replication" in q:
    # B1 : seuls les candidats nommés et réellement en streaming comptent.
    noms = set(re.findall(r"'([^']+)'", q.split(" IN (", 1)[1]))
    chemin = base / "replication"
    if chemin.exists():
        for ligne in chemin.read_text(encoding="utf-8").splitlines():
            champs = ligne.split("|")
            if len(champs) >= 2 and champs[0] in noms and champs[1] == "streaming":
                print(champs[0])
elif "FROM pg_stat_replication" in q:
    chemin = base / "replication"
    if chemin.exists():
        print(chemin.read_text(encoding="utf-8").rstrip("\n"))
elif "pg_last_wal_replay_lsn() >=" in q:
    borne = re.search(r"'([0-9A-Fa-f]+/[0-9A-Fa-f]+)'::pg_lsn", q).group(1)
    print("t" if lsn(lire("replay_lsn", "0/0")) >= lsn(borne) else "f")
elif "pg_last_wal_replay_lsn()" in q:
    print(lire("replay_lsn", "0/0"))
elif "pg_last_wal_receive_lsn()" in q:
    print(lire("receive_lsn", lire("replay_lsn", "0/0")))
elif "pg_current_wal_flush_lsn()" in q:
    print(lire("flush_lsn", "0/0"))
elif "pg_stat_wal_receiver" in q and re.search(
        r"\b(write_lag|flush_lag|replay_lag)\b", q):
    # B2 : ces colonnes n'existent pas dans pg_stat_wal_receiver en PG17 ;
    # la doublure refuse comme PostgreSQL, pour que le témoin ne les couvre
    # plus par accident.
    sys.stderr.write(
        'psql: error: column "write_lag" does not exist\n')
    sys.exit(1)
elif "coalesce(sender_host" in q:
    chemin = base / "receiver"
    if chemin.exists():
        print(chemin.read_text(encoding="utf-8").rstrip("\n"))
elif "SELECT status FROM pg_stat_wal_receiver" in q:
    chemin = base / "receiver"
    if chemin.exists():
        print(chemin.read_text(encoding="utf-8").split("|")[0])
else:
    sys.stderr.write("fake psql: requête non reconnue: " + q + "\n")
    sys.exit(1)
'''

FAKE_PG_ISREADY = r'''
import os
import pathlib
import sys

state = pathlib.Path(os.environ["FAKE_STATE"])
hote = None
args = sys.argv[1:]
for i, arg in enumerate(args):
    if arg == "-h":
        hote = args[i + 1]
base = state / "hotes" / hote if hote else state
sys.exit(0 if (base / "running").exists() else 1)
'''

FAKE_PG_CTLCLUSTER = r'''
import os
import pathlib
import sys
import time

state = pathlib.Path(os.environ["FAKE_STATE"])
journal = pathlib.Path(os.environ["FAKE_JOURNAL"])
args = sys.argv[1:]
action = args[-1] if args else ""
with journal.open("a", encoding="utf-8") as out:
    out.write("pg_ctlcluster " + " ".join(args) + "\n")
if action == "promote":
    (state / "in_recovery").write_text("f", encoding="utf-8")
elif action == "start":
    (state / "running").touch()
    if not (state / "in_recovery").exists():
        (state / "in_recovery").write_text("t", encoding="utf-8")
elif action == "stop":
    (state / "running").unlink(missing_ok=True)
elif action == "restart":
    (state / "running").touch()
    apres = state / "apres_redemarrage"
    if apres.exists():
        params = state / "params"
        params.mkdir(exist_ok=True)
        for ligne in apres.read_text(encoding="utf-8").splitlines():
            if "=" in ligne:
                cle, valeur = ligne.split("=", 1)
                (params / cle).write_text(valeur, encoding="utf-8")
elif action == "reload":
    # Rechargement réel : SHOW lit le fragment conf.d, comme PostgreSQL.
    # #8557 : deux rechargements ne doivent jamais se chevaucher quand le
    # verrou de la veille sérialise les entrées (témoin déterministe, sans
    # mesure de durée).
    actif = state / "reload_active"
    if actif.exists():
        (state / "reload_overlap").write_text("deux reload simultanés\n",
                                             encoding="utf-8")
    actif.touch()
    try:
        delai = float(os.environ.get("FAKE_RELOAD_SLEEP", "0") or 0)
        if delai > 0:
            time.sleep(delai)
        pgconf = os.environ.get("AMEESH_REPLICATION_PGCONF")
        if pgconf:
            fragment = pathlib.Path(pgconf) / "conf.d" / "60-ameesh-replication.conf"
            if fragment.exists():
                for ligne in fragment.read_text(encoding="utf-8").splitlines():
                    if ligne.strip().startswith("synchronous_standby_names"):
                        valeur = ligne.split("=", 1)[1].strip().strip("'")
                        params = state / "params"
                        params.mkdir(exist_ok=True)
                        (params / "synchronous_standby_names").write_text(
                            valeur, encoding="utf-8")
    finally:
        actif.unlink(missing_ok=True)
elif action != "reload":
    sys.stderr.write("fake pg_ctlcluster: action inconnue: " + action + "\n")
    sys.exit(2)
'''

FAKE_PG_BASEBACKUP = r'''
import os
import pathlib
import sys

journal = pathlib.Path(os.environ["FAKE_JOURNAL"])
args = sys.argv[1:]
with journal.open("a", encoding="utf-8") as out:
    out.write("pg_basebackup " + " ".join(args) + "\n")
if os.environ.get("FAKE_ECHEC_BASEBACKUP"):
    sys.exit(1)
cible = None
slot = None
i = 0
while i < len(args):
    if args[i] in ("-D", "--pgdata"):
        cible = args[i + 1]
        i += 2
    elif args[i] in ("-S", "--slot"):
        slot = args[i + 1]
        i += 2
    else:
        i += 1
if not cible:
    sys.stderr.write("fake pg_basebackup: -D manquant\n")
    sys.exit(2)
data = pathlib.Path(cible)
data.mkdir(parents=True, exist_ok=True)
(data / "PG_VERSION").write_text("17\n", encoding="utf-8")
(data / "postgresql.auto.conf").write_text(
    "primary_conninfo = 'host=ancienne-source user=replicator'\n", encoding="utf-8")
(data / "standby.signal").touch()
(data / "BASEBACKUP").write_text("slot=" + (slot or ""), encoding="utf-8")
'''

FAKE_PG_REWIND = r'''
import os
import pathlib
import sys

journal = pathlib.Path(os.environ["FAKE_JOURNAL"])
args = sys.argv[1:]
with journal.open("a", encoding="utf-8") as out:
    out.write("pg_rewind " + " ".join(args) + "\n")
if os.environ.get("FAKE_ECHEC_REWIND"):
    sys.exit(1)
cible = None
for arg in args:
    if arg.startswith("--target-pgdata="):
        cible = arg.split("=", 1)[1]
if not cible:
    sys.stderr.write("fake pg_rewind: --target-pgdata manquant\n")
    sys.exit(2)
data = pathlib.Path(cible)
data.mkdir(parents=True, exist_ok=True)
(data / "PG_VERSION").write_text("17\n", encoding="utf-8")
(data / "conf.d").mkdir(exist_ok=True)
(data / "conf.d" / "60-ameesh-replication.conf").write_text(
    "# configuration copiée de la source\n", encoding="utf-8")
with (data / "postgresql.auto.conf").open("a", encoding="utf-8") as out:
    out.write("primary_conninfo = 'host=ancienne-source user=replicator'\n")
'''

FAKE_RUNUSER = r'''
import os
import sys

args = sys.argv[1:]
if "--" in args:
    args = args[args.index("--") + 1:]
os.execvp(args[0], args)
'''

FAKE_HOSTNAME = r'''
import os
print(os.environ.get("AMEESH_REPLICATION_NOM", "ameesh-agents-2"))
'''

# B de revue cx2 (#49205) : force l'échec de l'écriture de la marque de
# partante, sans toucher aux autres temporaires (marqueur, état, fragment).
FAKE_MKTEMP_FAIL_PARTANTS = r'''
import os
import sys

if any(".mode-veille-partants." in arg for arg in sys.argv[1:]):
    sys.exit(1)
os.execv("/usr/bin/mktemp", ["/usr/bin/mktemp", *sys.argv[1:]])
'''


@unittest.skipUnless(
    sys.platform.startswith("linux"),
    "scripts Debian 12 (pg_ctlcluster, GNU stat/chmod) : témoins sous Linux")
class ReplicationTest(unittest.TestCase):
    """Banc : arborescence jetable, doublures dans PATH, état en fichiers."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="test-6868-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.pgbin = self.tmp / "pgbin"
        self.etc = self.tmp / "etc"
        self.pgconf = self.tmp / "pgconf"
        self.data = self.tmp / "data"
        self.state = self.tmp / "state"
        self.journal = self.tmp / "journal"
        self.stdin_log = self.tmp / "stdin.log"
        self.pgpass = self.tmp / "pgpass"
        # #8027 : sauvegardes logiques et marqueur de veille, hors /etc réel.
        self.sauvegardes = self.tmp / "sauvegardes"
        self.veille = self.etc / "mode-veille"
        for dossier in (self.bin, self.pgbin, self.etc, self.pgconf / "conf.d",
                        self.state / "params", self.sauvegardes):
            dossier.mkdir(parents=True)
        self.stub("psql", FAKE_PSQL)
        self.stub("pg_isready", FAKE_PG_ISREADY)
        self.stub("pg_ctlcluster", FAKE_PG_CTLCLUSTER)
        self.stub("runuser", FAKE_RUNUSER)
        self.stub("hostname", FAKE_HOSTNAME)
        # Les doublures adressent les nœuds par leur nom : copie de
        # l'inventaire réel où l'hôte est le nom (les adresses privées #6859
        # sont témoignées par test_inventaire_reseau_prive).
        self.noeuds = self.tmp / "noeuds.conf"
        lignes = []
        for ligne in (REPLICATION / "noeuds.conf").read_text(encoding="utf-8").splitlines():
            champs = ligne.split("#", 1)[0].split()
            if champs:
                champs[1] = champs[0]
                ligne = "  ".join(champs)
            lignes.append(ligne)
        self.noeuds.write_text("\n".join(lignes) + "\n", encoding="utf-8")
        self.stub("pg_basebackup", FAKE_PG_BASEBACKUP)
        self.stub("pg_rewind", FAKE_PG_REWIND)
        (self.pgconf / "pg_hba.conf").write_text(
            "local   all   postgres   peer\n"
            "hostssl ameesh all 10.77.0.0/24 scram-sha-256\n", encoding="utf-8")
        (self.pgconf / "postgresql.conf").write_text("# config de test\n", encoding="utf-8")
        self.env_file = self.etc / "replication.env"
        self.ecrire_env()
        self.ecrire_pgpass()
        self.env = self.base_env()

    # --- outils du banc ------------------------------------------------------

    def stub(self, nom, corps):
        dossier = self.pgbin if nom in ("pg_basebackup", "pg_rewind") else self.bin
        chemin = dossier / nom
        chemin.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(corps).lstrip(),
                          encoding="utf-8")
        chemin.chmod(0o755)

    def ecrire_env(self, contenu=None):
        self.env_file.write_text(contenu if contenu is not None else textwrap.dedent(f'''\
            REPLICATION_SUBNET='10.77.0.0/24'
            REPLICATOR_PASSWORD='{REPLICATOR_PASSWORD}'
            REWIND_PASSWORD='{REWIND_PASSWORD}'
            '''), encoding="utf-8")
        self.env_file.chmod(0o600)

    def ecrire_pgpass(self, contenu=None):
        self.pgpass.write_text(contenu if contenu is not None else textwrap.dedent(f'''\
            *:5432:replication:replicator:{REPLICATOR_PASSWORD}
            *:5432:postgres:rewind:{REWIND_PASSWORD}
            '''), encoding="utf-8")
        self.pgpass.chmod(0o600)

    def base_env(self):
        env = {cle: valeur for cle, valeur in os.environ.items()
               if not cle.startswith(("AMEESH_REPLICATION_", "AGENT_MESH_", "AGENT_MAIL_"))}
        env.update({
            "PATH": f"{self.bin}:{self.pgbin}:{os.environ.get('PATH', '')}",
            "TMPDIR": str(self.tmp),
            "LC_ALL": "C",
            "TZ": "UTC",
            "AMEESH_REPLICATION_ETC": str(self.etc),
            "AMEESH_REPLICATION_ENV": str(self.env_file),
            "AMEESH_REPLICATION_NOEUDS": str(self.noeuds),
            "AMEESH_REPLICATION_PGCONF": str(self.pgconf),
            "AMEESH_REPLICATION_DATA": str(self.data),
            "AMEESH_REPLICATION_PGBIN": str(self.pgbin),
            "AMEESH_REPLICATION_PGPASS": str(self.pgpass),
            "AMEESH_REPLICATION_ATTENTE": "2",
            "AMEESH_REPLICATION_ATTENTE_TOURS": "2",
            "AMEESH_REPLICATION_ATTENTE_REVEIL": "2",
            "AMEESH_REPLICATION_VEILLE": str(self.veille),
            "AMEESH_SAUVEGARDES_DIR": str(self.sauvegardes),
            "AMEESH_SAUVEGARDE_MAX_AGE_S": "93600",
            "AMEESH_REPLICATION_RUNUSER": "oui",
            "AMEESH_REPLICATION_NOM": "ameesh-agents-2",
            "FAKE_STATE": str(self.state),
            "FAKE_JOURNAL": str(self.journal),
            "FAKE_STDIN": str(self.stdin_log),
        })
        return env

    def run_script(self, script, *args, env=None, attendu=0):
        environnement = dict(self.env)
        if env:
            environnement.update(env)
        resultat = subprocess.run(
            [str(REPLICATION / script), *map(str, args)],
            cwd=str(ROOT), env=environnement, text=True,
            capture_output=True, timeout=120)
        if attendu is not None:
            self.assertEqual(resultat.returncode, attendu,
                             f"{script} {args} : rc={resultat.returncode}\n"
                             f"stdout:\n{resultat.stdout}\nstderr:\n{resultat.stderr}")
        return resultat

    def lancer_script(self, script, *args, env=None):
        """Lance un script sans attendre : témoin de concurrence (#8557)."""
        environnement = dict(self.env)
        if env:
            environnement.update(env)
        return subprocess.Popen(
            [str(REPLICATION / script), *map(str, args)],
            cwd=str(ROOT), env=environnement, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def journal_texte(self):
        return self.journal.read_text(encoding="utf-8") if self.journal.exists() else ""

    def stdin_texte(self):
        return self.stdin_log.read_text(encoding="utf-8") if self.stdin_log.exists() else ""

    # --- état simulé ---------------------------------------------------------

    def serveur(self, demarre=True, en_recuperation=None, base=None):
        base = pathlib.Path(base) if base is not None else self.state
        base.mkdir(parents=True, exist_ok=True)
        if demarre:
            (base / "running").touch()
        else:
            (base / "running").unlink(missing_ok=True)
        if en_recuperation is not None:
            (base / "in_recovery").write_text("t" if en_recuperation else "f",
                                              encoding="utf-8")

    def parametre(self, nom, valeur, base=None):
        base = pathlib.Path(base) if base is not None else self.state
        (base / "params").mkdir(parents=True, exist_ok=True)
        (base / "params" / nom).write_text(valeur, encoding="utf-8")

    def slots(self, lignes, base=None):
        base = pathlib.Path(base) if base is not None else self.state
        (base / "slots").write_text(
            "".join("|".join(ligne) + "\n" for ligne in lignes), encoding="utf-8")

    def hote_distant(self, hote, demarre=True, en_recuperation=None):
        base = self.state / "hotes" / hote
        base.mkdir(parents=True, exist_ok=True)
        self.serveur(demarre=demarre, en_recuperation=en_recuperation, base=base)
        (base / "params").mkdir(exist_ok=True)
        return base

    def donnees(self, avec_config=True):
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "PG_VERSION").write_text("17\n", encoding="utf-8")
        (self.data / "postgresql.auto.conf").write_text(
            "# auto.conf d'origine\n", encoding="utf-8")
        if avec_config:
            (self.data / "conf.d").mkdir(exist_ok=True)
            (self.data / "conf.d" / "60-ameesh-replication.conf").write_text(
                "# configuration locale d'origine\n", encoding="utf-8")

    def fragment(self):
        return self.pgconf / "conf.d" / "60-ameesh-replication.conf"

    def hba(self):
        return (self.pgconf / "pg_hba.conf").read_text(encoding="utf-8")

    def auto_conf(self):
        return (self.data / "postgresql.auto.conf").read_text(encoding="utf-8")

    # --- mode veille (#8027) -------------------------------------------------

    def etat_veille(self):
        return self.veille.read_text(encoding="utf-8") if self.veille.exists() else ""

    def etat_veille_champs(self):
        champs = {}
        for ligne in self.etat_veille().splitlines():
            cle, _, valeur = ligne.partition("=")
            champs[cle] = valeur
        return champs

    def partants(self):
        # #8557 : marques des répliques dont l'arrêt est décidé.
        return self.veille.with_name(self.veille.name + ".partants")

    def partants_texte(self):
        return self.partants().read_text(encoding="utf-8") \
            if self.partants().exists() else ""

    def hub_primaire(self, sauvegarde=True, tours=0):
        """Primaire effectif sur le hub, comme au repos du mesh (#8027)."""
        self.serveur(demarre=True, en_recuperation=False)
        self.parametre("synchronous_standby_names",
                       'ANY 1 ("ameesh-agents-1", "ameesh-agents-2")')
        if sauvegarde:
            self.sauvegarde_logique()
        self.tours(tours)
        return {"AMEESH_REPLICATION_NOM": "manaty-mesh-1"}

    def sauvegarde_logique(self, nom="ameesh-manaty-mesh-1-2026-11-22-033500.dump"):
        chemin = self.sauvegardes / nom
        chemin.write_text("dump logique de test\n", encoding="utf-8")
        return chemin

    def tours(self, nombre):
        (self.state / "tours").write_text(str(nombre), encoding="utf-8")

    def baux(self, nombre):
        """Baux vivants d'agents, y compris idle : ne comptent pas en veille."""
        (self.state / "baux").write_text(str(nombre), encoding="utf-8")

    def flux(self, lignes, flush="0/5000000"):
        (self.state / "replication").write_text(
            "".join("|".join(ligne) + "\n" for ligne in lignes), encoding="utf-8")
        (self.state / "flush_lsn").write_text(flush, encoding="utf-8")

    # --- inventaire ----------------------------------------------------------
    def test_inventaire_cible(self):
        lignes = []
        for ligne in (REPLICATION / "noeuds.conf").read_text(encoding="utf-8").splitlines():
            ligne = ligne.split("#", 1)[0].strip()
            if ligne:
                lignes.append(ligne.split())
        self.assertEqual([ligne[0] for ligne in lignes],
                         ["manaty-mesh-1", "ameesh-agents-1", "ameesh-agents-2"])
        # #8027 : le primaire est le hub, jamais candidat synchrone ; les deux
        # agents restent les seuls candidats (ANY 1).
        self.assertEqual(lignes[0][2:], ["primaire", "non", "oui", "0"])
        self.assertEqual(lignes[1][2:], ["standby", "oui", "non", "100"])
        self.assertEqual(lignes[2][2:], ["standby", "oui", "non", "90"])

    def test_inventaire_reseau_prive(self):
        # EP8.3 (#6860) : les nœuds se joignent sur les adresses privées
        # d'EP8.2 (#6859, RESEAU-PRIVE.md), jamais par un nom public.
        hotes = {}
        for ligne in (REPLICATION / "noeuds.conf").read_text(encoding="utf-8").splitlines():
            ligne = ligne.split("#", 1)[0].strip()
            if ligne:
                champs = ligne.split()
                hotes[champs[0]] = champs[1]
        self.assertEqual(hotes, {"ameesh-agents-1": "10.78.0.11",
                                 "ameesh-agents-2": "10.78.0.12",
                                 "manaty-mesh-1": "10.78.0.10"})

    def test_inventaire_refuse_deux_primaires_et_hub_synchrone(self):
        inventaire = self.tmp / "inventaire.cas"
        inventaire.write_text(textwrap.dedent("""\
            a1 a1 primaire oui non 100
            a2 a2 primaire oui non 90
            """), encoding="utf-8")
        resultat = self.run_script("configurer-noeud.sh", "a1", attendu=1,
                                   env={"AMEESH_REPLICATION_NOEUDS": str(inventaire)})
        self.assertIn("un seul primaire", resultat.stderr)

        inventaire.write_text(textwrap.dedent("""\
            a1 a1 primaire oui non 100
            hub hub standby oui oui 0
            """), encoding="utf-8")
        resultat = self.run_script("configurer-noeud.sh", "a1", attendu=1,
                                   env={"AMEESH_REPLICATION_NOEUDS": str(inventaire)})
        self.assertIn("nofailover et synchrone", resultat.stderr)

        # #8027 : un primaire nofailover (le hub permanent) ne peut pas être
        # son propre standby : il n'entre jamais dans la liste synchrone.
        inventaire.write_text(textwrap.dedent("""\
            hub hub primaire oui oui 0
            a1 a1 standby oui non 90
            a2 a2 standby oui non 80
            """), encoding="utf-8")
        resultat = self.run_script("configurer-noeud.sh", "hub", attendu=1,
                                   env={"AMEESH_REPLICATION_NOEUDS": str(inventaire)})
        self.assertIn("nofailover et synchrone", resultat.stderr)

    # --- configuration -------------------------------------------------------
    def test_configurer_primaire_hub_roles_slots_et_idempotence(self):
        self.serveur(demarre=True, en_recuperation=False)
        self.parametre("wal_log_hints", "off")  # ancien réglage, avant redémarrage
        premier = self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        self.assertIn("REDÉMARRAGE", premier.stdout)
        self.assertIn("pg_ctlcluster 17 main restart", premier.stdout)
        self.assertNotIn("pg_ctlcluster 17 main restart\n", self.journal_texte())

        fragment = self.fragment().read_text(encoding="utf-8")
        self.assertIn("wal_level = replica", fragment)
        self.assertIn("wal_log_hints = on", fragment)
        self.assertIn("full_page_writes = on", fragment)
        self.assertIn("hot_standby = on", fragment)
        self.assertIn("max_wal_senders = 10", fragment)
        self.assertIn("max_replication_slots = 10", fragment)
        self.assertIn("max_slot_wal_keep_size = '4GB'", fragment)
        self.assertIn("password_encryption = 'scram-sha-256'", fragment)
        # B1 de revue #6868 : aucun standby en flux à l'amorçage, donc liste
        # vide — les COMMIT (CREATE/ALTER ROLE, slots) n'attendent personne.
        self.assertIn("synchronous_standby_names = ''", fragment)
        self.assertIn("aucun candidat synchrone en flux", premier.stdout)

        hba = self.hba()
        self.assertEqual(hba.count("# BEGIN ameesh-replication (lot #6868)"), 1)
        self.assertEqual(hba.count("# END ameesh-replication (lot #6868)"), 1)
        self.assertIn("hostssl replication replicator 10.77.0.0/24 scram-sha-256", hba)
        self.assertIn("hostssl postgres    rewind     10.77.0.0/24 scram-sha-256", hba)
        self.assertIn("local   all   postgres   peer", hba)

        slots = (self.state / "slots").read_text(encoding="utf-8").split()
        self.assertEqual(sorted(ligne.split("|")[0] for ligne in slots),
                         ["ameesh_agents_1", "ameesh_agents_2"])
        self.assertTrue((self.state / "role_replicator").exists())
        self.assertTrue((self.state / "role_rewind").exists())

        stdin = self.stdin_texte()
        self.assertIn("CREATE ROLE replicator LOGIN REPLICATION NOSUPERUSER", stdin)
        self.assertIn("CREATE ROLE rewind LOGIN NOSUPERUSER", stdin)
        self.assertIn("GRANT EXECUTE ON FUNCTION pg_catalog.pg_ls_dir", stdin)
        self.assertIn("pg_read_binary_file(text, bigint, bigint, boolean)", stdin)
        self.assertIn(f"ALTER ROLE replicator PASSWORD '{REPLICATOR_PASSWORD}'", stdin)
        self.assertIn(f"ALTER ROLE rewind PASSWORD '{REWIND_PASSWORD}'", stdin)

        # Aucun mot de passe en argument d'un processus.
        for ligne in self.journal_texte().splitlines():
            self.assertNotIn(REPLICATOR_PASSWORD, ligne)
            self.assertNotIn(REWIND_PASSWORD, ligne)

        # Rejouable : un seul bloc pg_hba, les mêmes deux slots.
        self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        self.assertEqual(self.hba().count("# BEGIN ameesh-replication (lot #6868)"), 1)
        self.assertEqual(len((self.state / "slots").read_text(encoding="utf-8").split()), 2)

        # Après la base backup, un candidat est en flux : un nouveau passage
        # pose ANY 1 (quorum en PG17), toujours sans le hub ni le nœud local.
        (self.state / "replication").write_text(
            "ameesh-agents-2|streaming|quorum|0/5000000|0/5000000\n",
            encoding="utf-8")
        active = self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        fragment = self.fragment().read_text(encoding="utf-8")
        self.assertIn(
            "synchronous_standby_names = 'ANY 1 (\"ameesh-agents-1\", \"ameesh-agents-2\")'",
            fragment)
        ligne_sync = [ligne for ligne in fragment.splitlines()
                      if ligne.startswith("synchronous_standby_names")][0]
        self.assertNotIn("manaty-mesh-1", ligne_sync)
        self.assertIn("candidat(s) synchrone(s) en flux", active.stdout)

        # Geste d'urgence : --sans-synchrone dégrade tout de suite, même avec
        # un candidat en flux ; un passage normal le rétablit ensuite.
        degrade = self.run_script("configurer-noeud.sh", "--sans-synchrone",
                                  "manaty-mesh-1")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertIn("synchrone désactivé", degrade.stdout)
        self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        self.assertIn("ANY 1 (",
                      self.fragment().read_text(encoding="utf-8"))

    def test_configurer_recree_un_slot_invalide_inactif(self):
        """#11289 : un slot invalidé inactif est supprimé puis recréé réservé."""
        self.serveur(demarre=True, en_recuperation=False)
        self.slots([
            ["ameesh_agents_1", "f", "unreserved", "wal_removed"],
            ["ameesh_agents_2", "f", "reserved", ""],
        ])
        resultat = self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        self.assertIn(
            "slot ameesh_agents_1 pour ameesh-agents-1 invalidé (wal_removed) et inactif",
            resultat.stdout)
        self.assertIn("suppression puis recréation réservée", resultat.stdout)
        lignes = {
            ligne.split("|")[0]: ligne.split("|")
            for ligne in (self.state / "slots").read_text(
                encoding="utf-8").splitlines() if ligne
        }
        self.assertEqual(lignes["ameesh_agents_1"][:3],
                         ["ameesh_agents_1", "f", "reserved"])
        self.assertNotIn("wal_removed", "|".join(lignes["ameesh_agents_1"]))
        # Le slot valide n'est ni supprimé ni recréé.
        self.assertEqual(lignes["ameesh_agents_2"][:3],
                         ["ameesh_agents_2", "f", "reserved"])
        journal = self.journal_texte()
        suppr = journal.index("pg_drop_replication_slot('ameesh_agents_1')")
        recree = journal.index(
            "pg_create_physical_replication_slot('ameesh_agents_1'", suppr)
        self.assertGreater(recree, suppr)
        self.assertNotIn("pg_drop_replication_slot('ameesh_agents_2')", journal)

    def test_configurer_signale_un_slot_invalide_actif_sans_le_supprimer(self):
        """Un slot invalidé encore tenu par un walsender n'est pas supprimé."""
        self.serveur(demarre=True, en_recuperation=False)
        self.slots([["ameesh_agents_1", "t", "unreserved", "wal_removed"]])
        resultat = self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        self.assertIn(
            "slot ameesh_agents_1 invalidé (wal_removed) mais actif : non supprimé",
            resultat.stdout)
        lignes = {
            ligne.split("|")[0]: ligne.split("|")
            for ligne in (self.state / "slots").read_text(
                encoding="utf-8").splitlines() if ligne
        }
        self.assertEqual(lignes["ameesh_agents_1"],
                         ["ameesh_agents_1", "t", "unreserved", "wal_removed"])
        self.assertNotIn("pg_drop_replication_slot('ameesh_agents_1')",
                         self.journal_texte())

    def test_configurer_primaire_sans_standby_amorce_sans_synchrone(self):
        """B1 : sans standby en flux, la préparation termine et n'attend pas.

        Le premier passage du hub (primaire actuel) doit poser rôles et slots
        alors qu'aucun standby n'existe encore : synchronous_standby_names
        reste vide. La liste vide est la condition qui empêche un COMMIT de
        partir en attente synchrone (PostgreSQL seul, sans Patroni).
        """
        self.serveur(demarre=True, en_recuperation=False)
        self.assertFalse((self.state / "replication").exists())
        resultat = self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertIn("rôles et slots assurés", resultat.stdout)
        self.assertTrue((self.state / "role_replicator").exists())
        self.assertTrue((self.state / "role_rewind").exists())
        slots = sorted(ligne.split("|")[0] for ligne in
                       (self.state / "slots").read_text(encoding="utf-8").split())
        self.assertEqual(slots, ["ameesh_agents_1", "ameesh_agents_2"])
        # L'ordre du script : la configuration vide est rechargée avant le SQL
        # des rôles/slots, qui ne peut donc pas attendre un synchrone absent.
        journal = self.journal_texte()
        self.assertLess(journal.index("pg_ctlcluster 17 main reload"),
                        journal.index("pg_create_physical_replication_slot"))

    def test_configurer_redemarrage_sur_demande(self):
        self.serveur(demarre=True, en_recuperation=False)
        self.parametre("wal_log_hints", "off")
        (self.state / "apres_redemarrage").write_text("wal_log_hints=on\n", encoding="utf-8")
        resultat = self.run_script("configurer-noeud.sh", "--redemarrer", "manaty-mesh-1")
        self.assertIn("redémarrage terminé", resultat.stdout)
        self.assertIn("pg_ctlcluster 17 main restart", self.journal_texte())

    def test_configurer_standby_et_noeud_neuf(self):
        # Standby en service : configuration posée, aucun rôle ni slot créé ici.
        self.serveur(demarre=True, en_recuperation=True)
        resultat = self.run_script("configurer-noeud.sh", "ameesh-agents-2")
        self.assertIn("nœud standby effectif", resultat.stdout)
        self.assertFalse((self.state / "role_replicator").exists())
        self.assertFalse((self.state / "slots").exists())
        self.assertTrue(self.fragment().exists())

        # Nœud neuf, serveur arrêté : configuration seule, aucun psql.
        self.journal.unlink(missing_ok=True)
        self.serveur(demarre=False)
        resultat = self.run_script("configurer-noeud.sh", "ameesh-agents-2")
        self.assertIn("serveur arrêté", resultat.stdout)
        self.assertNotIn("psql ", self.journal_texte())

    # --- mode veille (#8027) -------------------------------------------------
    def test_mode_veille_entrer_puis_sortir(self):
        env = self.hub_primaire()
        self.assertEqual(
            self.run_script("mode-veille.sh", "etat", env=env).stdout.strip(),
            "mode=actif")
        inactif = self.run_script("mode-veille.sh", "sortir", env=env)
        self.assertIn("mode veille inactif", inactif.stdout)

        entre = self.run_script("mode-veille.sh", "entrer",
                                "--raison", "veille de test", env=env)
        self.assertIn("veille : synchronous_standby_names vidé", entre.stdout)
        self.assertIn("veille : tours en cours : 0", entre.stdout)
        self.assertIn("pg_ctlcluster 17 main reload", self.journal_texte())
        fragment = self.fragment().read_text(encoding="utf-8")
        self.assertIn("# mode veille (#8027)", fragment)
        self.assertIn("synchronous_standby_names = ''", fragment)
        self.assertNotIn("ANY 1", fragment)
        # Le rechargement réel a bien pris la liste vide.
        self.assertEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"), "")
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["noeud"], "manaty-mesh-1")
        self.assertEqual(champs["primaire"], "manaty-mesh-1")
        self.assertEqual(champs["tours"], "0")
        self.assertEqual(champs["resultat"], "ok")
        self.assertEqual(champs["raison"], "veille de test")
        self.assertIn("ANY 1", champs["sync_avant"])
        self.assertTrue(champs["sauvegarde"].endswith(".dump"))
        etat = self.run_script("mode-veille.sh", "etat", env=env)
        self.assertIn("mode=veille\n", etat.stdout)
        self.assertIn("resultat=ok", etat.stdout)

        # Réveil : une réplique en flux et rattrapée autorise la liste ANY 1.
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        reveil = self.run_script("mode-veille.sh", "sortir", env=env)
        self.assertIn("réplique(s) rattrapée(s) : ameesh-agents-1", reveil.stdout)
        self.assertIn("synchronous_standby_names rétabli", reveil.stdout)
        fragment = self.fragment().read_text(encoding="utf-8")
        self.assertNotIn("# mode veille (#8027)", fragment)
        self.assertIn(
            "synchronous_standby_names = 'ANY 1 (\"ameesh-agents-1\", \"ameesh-agents-2\")'",
            fragment)
        self.assertEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"),
            'ANY 1 ("ameesh-agents-1", "ameesh-agents-2")')
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "actif")
        self.assertEqual(champs["resultat"], "ok")
        self.assertEqual(
            self.run_script("mode-veille.sh", "etat", env=env).stdout.strip(),
            "mode=actif")

    def test_mode_veille_refuse_hors_du_hub(self):
        self.serveur(demarre=True, en_recuperation=False)
        self.sauvegarde_logique()
        self.tours(0)
        resultat = self.run_script(
            "mode-veille.sh", "entrer", attendu=1,
            env={"AMEESH_REPLICATION_NOM": "ameesh-agents-2"})
        self.assertIn("la veille exige le primaire sur le hub", resultat.stderr)
        self.assertFalse(self.veille.exists())
        self.assertFalse(self.fragment().exists())
        self.assertNotIn("pg_ctlcluster", self.journal_texte())

        # Le hub en standby effectif (bascule de secours) n'est pas un état
        # de veille : refus avant tout geste.
        self.serveur(demarre=True, en_recuperation=True)
        resultat = self.run_script(
            "mode-veille.sh", "entrer", attendu=1,
            env={"AMEESH_REPLICATION_NOM": "manaty-mesh-1"})
        self.assertIn("est standby, pas primaire", resultat.stderr)
        self.assertFalse(self.veille.exists())
        self.assertFalse(self.fragment().exists())

        self.serveur(demarre=False)
        resultat = self.run_script(
            "mode-veille.sh", "entrer", attendu=1,
            env={"AMEESH_REPLICATION_NOM": "manaty-mesh-1"})
        self.assertIn("PostgreSQL ne répond pas", resultat.stderr)
        self.assertFalse(self.veille.exists())

    def test_mode_veille_exige_une_sauvegarde_logique(self):
        env = self.hub_primaire(sauvegarde=False)
        resultat = self.run_script("mode-veille.sh", "entrer", env=env, attendu=1)
        self.assertIn("aucune sauvegarde logique", resultat.stderr)
        self.assertFalse(self.veille.exists())
        self.assertFalse(self.fragment().exists())

        # Un dump de plus de 26 h ne compte pas (RPO de la veille).
        vieux = self.sauvegarde_logique("ameesh-manaty-mesh-1-vieux.dump")
        os.utime(vieux, (time.time() - 27 * 3600, time.time() - 27 * 3600))
        resultat = self.run_script("mode-veille.sh", "entrer", env=env, attendu=1)
        self.assertIn("aucune sauvegarde logique", resultat.stderr)
        self.assertFalse(self.veille.exists())

        # Dérogation d'exploitant : la raison est consignée, pas le secret.
        self.run_script("mode-veille.sh", "entrer",
                        "--sans-sauvegarde", "minuteur de sauvegarde en panne",
                        env=env)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["sauvegarde"],
                         "sans: minuteur de sauvegarde en panne")
        self.assertEqual(champs["resultat"], "ok")

    def test_mode_veille_ignore_les_baux_des_agents_inactifs(self):
        # B1 de revue : un runner idle garde son bail ; seul un tour
        # réellement en cours (status running) doit retenir la veille.
        env = self.hub_primaire(tours=0)
        self.baux(41)
        entre = self.run_script("mode-veille.sh", "entrer", env=env)
        self.assertIn("veille : tours en cours : 0", entre.stdout)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["tours"], "0")
        self.assertEqual(champs["resultat"], "ok")

    def test_mode_veille_attend_la_fin_des_tours(self):
        env = self.hub_primaire(tours=3)
        self.baux(41)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        resultat = self.run_script("mode-veille.sh", "entrer", env=env, attendu=1)
        self.assertIn("tours encore en cours (3)", resultat.stderr)
        # B2 de revue : l'entrée échouée est annulée, la liste synchrone est
        # rétablie et le marqueur ne force plus la liste vide.
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "actif")
        self.assertEqual(champs["tours"], "3")
        self.assertEqual(champs["resultat"], "tours-restants")
        fragment = self.fragment().read_text(encoding="utf-8")
        self.assertNotIn("# mode veille", fragment)
        self.assertIn("synchronous_standby_names = 'ANY 1 (", fragment)
        self.assertEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"),
            'ANY 1 ("ameesh-agents-1", "ameesh-agents-2")')

        self.tours(0)
        self.run_script("mode-veille.sh", "entrer", env=env)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["tours"], "0")
        self.assertEqual(champs["resultat"], "ok")

    def test_mode_veille_reentree_echouee_ne_defait_pas_la_veille(self):
        env = self.hub_primaire()
        self.run_script("mode-veille.sh", "entrer", env=env)
        # Un rejeu qui échoue (tour apparu, base illisible) ne doit jamais
        # rétablir la liste ni retirer le marqueur : la veille est déjà en
        # place et les agents peuvent être arrêtés.
        self.tours(1)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        resultat = self.run_script("mode-veille.sh", "entrer", env=env, attendu=1)
        self.assertIn("tours encore en cours (1)", resultat.stderr)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["resultat"], "tours-restants")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))

    def test_mode_veille_reveil_attend_le_rattrapage(self):
        env = self.hub_primaire()
        self.run_script("mode-veille.sh", "entrer", env=env)
        # En flux mais en retard sur le flush du primaire : pas de rétablissement.
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/4000000", "0/4000000"]], flush="0/5000000")
        resultat = self.run_script("mode-veille.sh", "sortir", env=env, attendu=1)
        self.assertIn("aucune réplique non marquée rattrapée", resultat.stderr)
        self.assertIn("ameesh-agents-1", resultat.stderr)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["resultat"], "reveil-incomplet")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"), "")

        self.flux([["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "sortir", env=env)
        self.assertIn("synchronous_standby_names = 'ANY 1",
                      self.fragment().read_text(encoding="utf-8"))
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "actif")
        self.assertEqual(champs["resultat"], "ok")

    def test_mode_veille_pour_autre_candidate_rattrapee_ne_touche_rien(self):
        # #8557 : AG1 s'arrête, AG2 est en flux et rattrapée : ANY 1 reste
        # satisfait. Aucun rechargement, aucune sauvegarde ni attente des
        # tours ne sont requis pour ce non-geste.
        env = self.hub_primaire(sauvegarde=False, tours=3)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        entre = self.run_script("mode-veille.sh", "entrer",
                                "--pour", "ameesh-agents-1", env=env)
        self.assertIn("non requis (autre candidate : ameesh-agents-2)",
                      entre.stdout)
        self.assertNotIn("pg_ctlcluster", self.journal_texte())
        self.assertFalse(self.fragment().exists())
        self.assertEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"),
            'ANY 1 ("ameesh-agents-1", "ameesh-agents-2")')
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "actif")
        self.assertEqual(champs["resultat"], "non-requis")
        self.assertEqual(champs["autre"], "ameesh-agents-2")
        self.assertEqual(champs["pour"], "ameesh-agents-1")

    def test_mode_veille_sans_pour_garde_le_repos_complet(self):
        # #8557 : le raccourci est réservé à --pour ; sans lui, même avec une
        # autre candidate rattrapée, le repos complet vide la liste et
        # attend les tours.
        env = self.hub_primaire(tours=0)
        self.flux([["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        entre = self.run_script("mode-veille.sh", "entrer", env=env)
        self.assertNotIn("non requis", entre.stdout)
        self.assertIn("veille : tours en cours : 0", entre.stdout)
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["tours"], "0")
        self.assertEqual(champs["pour"], "")

    def test_mode_veille_pour_autre_candidate_absente_ou_en_retard_vide_la_liste(self):
        # #8557 : sans autre candidate rattrapée, la liste est vidée comme
        # pour un repos complet, sans attendre les tours du mesh (ici 3).
        env = self.hub_primaire(tours=3)
        self.flux([["ameesh-agents-2", "streaming", "quorum",
                    "0/4000000", "0/4000000"]], flush="0/5000000")
        entre = self.run_script("mode-veille.sh", "entrer",
                                "--pour", "ameesh-agents-1", env=env)
        self.assertIn("tours du mesh non attendus", entre.stdout)
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"), "")
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["tours"], "non-attendu")
        self.assertEqual(champs["pour"], "ameesh-agents-1")
        self.assertEqual(champs["resultat"], "ok")

        # Le réveil accepte --pour et rétablit la liste dès qu'une réplique
        # est en flux et rattrapée.
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        reveil = self.run_script("mode-veille.sh", "sortir",
                                 "--pour", "ameesh-agents-1", env=env)
        self.assertIn("réplique(s) rattrapée(s) : ameesh-agents-1",
                      reveil.stdout)
        self.assertIn("synchronous_standby_names = 'ANY 1",
                      self.fragment().read_text(encoding="utf-8"))
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "actif")
        self.assertEqual(champs["resultat"], "ok")

        # Hors veille, sortir --pour ne touche pas la liste ; la réplique est
        # rattrapée ici, donc le geste confirme son retour (déjà levé) et
        # rend 0. Sans rattrapage, il échouerait (témoin ci-dessous).
        inactif = self.run_script("mode-veille.sh", "sortir",
                                  "--pour", "ameesh-agents-1", env=env)
        self.assertIn("mode veille inactif", inactif.stdout)

    def test_mode_veille_pour_refuse_nom_inconnu_ou_non_synchrone(self):
        env = self.hub_primaire()
        resultat = self.run_script(
            "mode-veille.sh", "entrer", "--pour", "inconnu",
            env=env, attendu=1)
        self.assertIn("candidate synchrone", resultat.stderr)
        self.assertIn("inconnu", resultat.stderr)
        self.assertFalse(self.veille.exists())
        self.assertFalse(self.fragment().exists())
        self.assertNotIn("pg_ctlcluster", self.journal_texte())
        # Le hub lui-même n'est jamais la réplique à arrêter.
        resultat = self.run_script(
            "mode-veille.sh", "entrer", "--pour", "manaty-mesh-1",
            env=env, attendu=1)
        self.assertIn("nœud local", resultat.stderr)
        self.assertFalse(self.veille.exists())
        self.assertFalse(self.fragment().exists())
        resultat = self.run_script(
            "mode-veille.sh", "sortir", "--pour", "inconnu",
            env=env, attendu=1)
        self.assertIn("candidate synchrone", resultat.stderr)
        # Le nom est contrôlé avant tout accès à l'inventaire.
        resultat = self.run_script(
            "mode-veille.sh", "entrer", "--pour", "a/b",
            env=env, attendu=1)
        self.assertIn("nom de réplique invalide", resultat.stderr)

    def test_mode_veille_deux_entrees_concurrentes_se_serialisent(self):
        # #8557 : deux répliques s'arrêtent ensemble. Le verrou sérialise les
        # deux entrées ; la doublure de rechargement refuse tout chevauchement.
        env = self.hub_primaire(tours=0)
        env.update({"FAKE_RELOAD_SLEEP": "0.4",
                    "AMEESH_REPLICATION_VERROU_ATTENTE": "10"})
        processus = [
            self.lancer_script("mode-veille.sh", "entrer",
                               "--pour", nom, env=env)
            for nom in ("ameesh-agents-1", "ameesh-agents-2")
        ]
        for proc, nom in zip(processus, ("ameesh-agents-1", "ameesh-agents-2")):
            sortie, erreur = proc.communicate(timeout=60)
            for flux in (proc.stdout, proc.stderr):
                if flux is not None:
                    flux.close()
            self.assertEqual(proc.returncode, 0, f"{nom} : {erreur}")
            self.assertIn("synchronous_standby_names vidé", sortie)
        self.assertFalse((self.state / "reload_overlap").exists(),
                         "deux rechargements se sont chevauchés")
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["resultat"], "ok")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.partants_texte().split()),
                         ["ameesh-agents-1", "ameesh-agents-2"])

    def test_mode_veille_deux_arrets_sans_extinction_vident_la_liste(self):
        # B1 de revue #8557 : AG1 et AG2 sont toutes deux en flux et
        # rattrapées. L'arrêt d'AG1 no-op (AG2 porte ANY 1) et le marque
        # partante ; l'arrêt d'AG2 suit SANS qu'AG1 ait disparu du flux et
        # doit vider la liste. Sans la marque, les deux entrées ne faisaient
        # rien, puis les deux arrêts laissaient ANY 1 sans standby (COMMIT
        # bloqués).
        env = self.hub_primaire(tours=3)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        premier = self.run_script("mode-veille.sh", "entrer",
                                  "--pour", "ameesh-agents-1", env=env)
        self.assertIn("non requis (autre candidate : ameesh-agents-2)",
                      premier.stdout)
        self.assertEqual(self.partants_texte(), "ameesh-agents-1\n")
        self.assertEqual(self.etat_veille_champs()["mode"], "actif")
        self.assertNotIn("pg_ctlcluster", self.journal_texte())

        # Aucune extinction entre les deux entrées : AG1 est toujours en flux.
        second = self.run_script("mode-veille.sh", "entrer",
                                 "--pour", "ameesh-agents-2", env=env)
        self.assertNotIn("non requis", second.stdout)
        self.assertIn("synchronous_standby_names vidé", second.stdout)
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"), "")
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["pour"], "ameesh-agents-2")
        self.assertEqual(champs["tours"], "non-attendu")
        self.assertEqual(self.partants_texte(),
                         "ameesh-agents-1\nameesh-agents-2\n")

        # Le réveil se confirme hôte par hôte (B de revue #8557) : le sortir
        # --pour AG1 rétablit la liste et n'efface que sa marque ; celle d'AG2
        # reste tant qu'AG2 n'a pas confirmé son retour. Un sortir global
        # n'efface jamais une marque qu'il n'a pas confirmée.
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-1", env=env)
        self.assertEqual(self.partants_texte(), "ameesh-agents-2\n")
        self.assertEqual(self.etat_veille_champs()["mode"], "actif")
        # AG2 revient : son propre sortir --pour, hors veille, confirme son
        # retour et efface sa marque.
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-2", env=env)
        self.assertFalse(self.partants().exists())
        encore = self.run_script("mode-veille.sh", "entrer",
                                 "--pour", "ameesh-agents-1", env=env)
        self.assertIn("non requis (autre candidate : ameesh-agents-2)",
                      encore.stdout)

    def test_mode_veille_sortir_pour_ne_leve_pas_la_marque_des_autres(self):
        # B de revue #8557 : A revient (ou abandonne son arrêt) alors que B
        # s'arrête encore. Le sortir --pour A ne doit pas effacer la marque de
        # B : sinon une nouvelle entrée de A verrait B en flux et rattrapée,
        # la croirait disponible et laisserait ANY 1 en place, puis B
        # s'arrêterait aussi (COMMIT bloqués).
        env = self.hub_primaire(tours=3)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "entrer",
                        "--pour", "ameesh-agents-1", env=env)
        self.run_script("mode-veille.sh", "entrer",
                        "--pour", "ameesh-agents-2", env=env)
        self.assertEqual(self.partants_texte(),
                         "ameesh-agents-1\nameesh-agents-2\n")

        # AG1 revient (toujours en flux et rattrapée) : son sortir --pour
        # rétablit la liste et n'efface que sa marque.
        retour = self.run_script("mode-veille.sh", "sortir",
                                 "--pour", "ameesh-agents-1", env=env)
        self.assertIn("retour de ameesh-agents-1 confirmé", retour.stdout)
        self.assertEqual(self.partants_texte(), "ameesh-agents-2\n")
        self.assertEqual(self.etat_veille_champs()["mode"], "actif")
        self.assertIn("synchronous_standby_names = 'ANY 1",
                      self.fragment().read_text(encoding="utf-8"))

        # B est encore en cours d'arrêt : la nouvelle entrée de A ne doit pas
        # la compter comme disponible. La liste est vidée avant l'arrêt de A.
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        encore = self.run_script("mode-veille.sh", "entrer",
                                 "--pour", "ameesh-agents-1", env=env)
        self.assertNotIn("non requis", encore.stdout)
        self.assertIn("synchronous_standby_names vidé", encore.stdout)
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.partants_texte().split()),
                         ["ameesh-agents-1", "ameesh-agents-2"])

    def test_mode_veille_sortir_pour_hors_veille_ne_touche_que_sa_marque(self):
        # B de revue #8557 : sortir --pour ne doit pas effacer toutes les
        # marques, même hors veille. Les marques des autres hôtes disent que
        # leur arrêt peut encore être en cours.
        env = self.hub_primaire()
        self.partants().write_text(
            "ameesh-agents-1\nameesh-agents-2\n", encoding="utf-8")
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-1", env=env)
        self.assertEqual(self.partants_texte(), "ameesh-agents-2\n")
        # Un sortir global hors veille ne confirme le retour de personne.
        self.run_script("mode-veille.sh", "sortir", env=env)
        self.assertEqual(self.partants_texte(), "ameesh-agents-2\n")
        # L'état expose la marque restante (lecture seule, pour l'opérateur).
        etat = self.run_script("mode-veille.sh", "etat", env=env)
        self.assertIn("partants=ameesh-agents-2\n", etat.stdout)

    def test_mode_veille_sortir_pour_hors_veille_exige_le_rattrapage(self):
        # B de revue #8557 : hors veille, un sortir --pour ne rend 0 que si sa
        # réplique est en flux et rattrapée (retour confirmé). Sinon sa marque
        # reste — et côté vm_adapter sa dette aussi, pour rejeu : un succès
        # sans rattrapage lèverait la dette avant confirmation.
        env = self.hub_primaire()
        self.partants().write_text("ameesh-agents-1\n", encoding="utf-8")
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/4000000", "0/4000000"]], flush="0/5000000")
        resultat = self.run_script("mode-veille.sh", "sortir",
                                   "--pour", "ameesh-agents-1", env=env,
                                   attendu=1)
        self.assertIn("retour de ameesh-agents-1 non confirmé",
                      resultat.stderr)
        self.assertEqual(self.partants_texte(), "ameesh-agents-1\n")
        self.assertFalse(self.veille.exists())
        # Dès le rattrapage, le même geste confirme le retour et lève la marque.
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-1", env=env)
        self.assertFalse(self.partants().exists())

    def test_mode_veille_sortir_pour_hors_veille_marque_non_retiree_echoue(self):
        # B de revue cx2 (#49205) : un échec d'effacement de la marque n'est
        # pas un succès. Sinon le worker lèverait sa dette alors que la marque
        # subsiste, sans plus de rejeu après le retour de l'écriture.
        env = self.hub_primaire()
        self.partants().write_text(
            "ameesh-agents-1\nameesh-agents-2\n", encoding="utf-8")
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.stub("mktemp", FAKE_MKTEMP_FAIL_PARTANTS)
        resultat = self.run_script("mode-veille.sh", "sortir",
                                   "--pour", "ameesh-agents-1", env=env,
                                   attendu=1)
        self.assertIn("retour de ameesh-agents-1 confirmé",
                      resultat.stderr)
        self.assertIn("marque et sa dette de sortie sont conservées pour rejeu",
                      resultat.stderr)
        self.assertEqual(self.partants_texte(),
                         "ameesh-agents-1\nameesh-agents-2\n")
        self.assertFalse(self.veille.exists())
        # Capacité d'écriture revenue : le rejeu confirme et lève la marque.
        (self.bin / "mktemp").unlink()
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-1", env=env)
        self.assertEqual(self.partants_texte(), "ameesh-agents-2\n")

    def test_mode_veille_sortir_pour_marque_non_retiree_echoue_et_rejoue(self):
        # B de revue cx2 (#49205), chemin en veille : l'échec d'effacement
        # échoue avant de rétablir la liste ; la veille reste active (liste
        # vide), la marque et la dette restent, puis le rejeu aboutit.
        env = self.hub_primaire(tours=0)
        self.run_script("mode-veille.sh", "entrer", env=env)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.partants().write_text(
            "ameesh-agents-1\nameesh-agents-2\n", encoding="utf-8")
        self.stub("mktemp", FAKE_MKTEMP_FAIL_PARTANTS)
        resultat = self.run_script("mode-veille.sh", "sortir",
                                   "--pour", "ameesh-agents-2", env=env,
                                   attendu=1)
        self.assertIn("retour de ameesh-agents-2 confirmé",
                      resultat.stderr)
        self.assertIn("marque et sa dette de sortie sont conservées pour rejeu",
                      resultat.stderr)
        self.assertEqual(self.partants_texte(),
                         "ameesh-agents-1\nameesh-agents-2\n")
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["resultat"], "reveil-marque-non-retiree")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        # Capacité d'écriture revenue : le rejeu rétablit la liste et lève la
        # marque.
        (self.bin / "mktemp").unlink()
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-2", env=env)
        self.assertEqual(self.partants_texte(), "ameesh-agents-1\n")
        self.assertEqual(self.etat_veille_champs()["mode"], "actif")

    def test_mode_veille_reveil_global_exige_une_ancre_non_marquee(self):
        # B de revue #8557 : une réplique marquée partante ne peut pas servir
        # d'ancre au réveil global, même en flux et rattrapée : son arrêt peut
        # encore aboutir. Le sortir global échoue et ne retire aucune marque.
        env = self.hub_primaire(tours=0)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "entrer",
                        "--pour", "ameesh-agents-1", env=env)
        self.run_script("mode-veille.sh", "entrer",
                        "--pour", "ameesh-agents-2", env=env)
        self.flux([["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        resultat = self.run_script("mode-veille.sh", "sortir", env=env,
                                   attendu=1)
        self.assertIn("aucune réplique non marquée rattrapée", resultat.stderr)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["resultat"], "reveil-incomplet")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.partants_texte().split()),
                         ["ameesh-agents-1", "ameesh-agents-2"])
        # Le sortir --pour d'AG2 confirme son retour et n'efface que sa
        # marque ; la liste est rétablie.
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-2", env=env)
        self.assertEqual(self.partants_texte(), "ameesh-agents-1\n")
        self.assertIn("synchronous_standby_names = 'ANY 1",
                      self.fragment().read_text(encoding="utf-8"))

    def test_mode_veille_sortir_pour_attend_sa_propre_replique(self):
        # B de revue #8557 : le sortir --pour NOM confirme le retour de NOM
        # lui-même. Une autre réplique rattrapée ne suffit pas à confirmer ce
        # retour : le geste échoue et la dette est rejouée. #11260 : la liste
        # est en revanche rétablie avec cette autre réplique (non marquée),
        # au lieu de rester vide sans échéance (code 3).
        env = self.hub_primaire(tours=0)
        self.run_script("mode-veille.sh", "entrer", env=env)
        self.flux([["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        resultat = self.run_script("mode-veille.sh", "sortir",
                                   "--pour", "ameesh-agents-1", env=env,
                                   attendu=3)
        self.assertIn("retour de ameesh-agents-1 non confirmé",
                      resultat.stderr)
        self.assertIn("liste synchrone rétablie avec ameesh-agents-2",
                      resultat.stderr)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "actif")
        self.assertEqual(champs["resultat"], "reveil-partiel")
        self.assertIn("synchronous_standby_names = 'ANY 1",
                      self.fragment().read_text(encoding="utf-8"))
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-2", env=env)
        self.assertIn("synchronous_standby_names = 'ANY 1",
                      self.fragment().read_text(encoding="utf-8"))

    def test_11260_sortir_pour_absente_retablit_avec_l_autre(self):
        # #11260 : AG1 s'arrête (entrer --pour, AG2 en retard : liste vidée),
        # puis AG1 ne revient pas (slot perdu) alors qu'AG2 est rattrapée et
        # non marquée. Le sortir --pour AG1 rétablit la liste avec AG2, garde
        # la marque d'AG1 (dette conservée) et rend 3.
        env = self.hub_primaire(tours=0)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/4000000", "0/4000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "entrer",
                        "--pour", "ameesh-agents-1", env=env)
        self.assertEqual(self.etat_veille_champs()["mode"], "veille")
        self.assertEqual(self.partants_texte(), "ameesh-agents-1\n")
        self.flux([["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        resultat = self.run_script("mode-veille.sh", "sortir",
                                   "--pour", "ameesh-agents-1", env=env,
                                   attendu=3)
        self.assertIn("liste synchrone rétablie avec ameesh-agents-2",
                      resultat.stderr)
        self.assertIn("sa marque et sa dette de sortie sont conservées",
                      resultat.stderr)
        self.assertEqual(self.partants_texte(), "ameesh-agents-1\n")
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "actif")
        self.assertEqual(champs["resultat"], "reveil-partiel")
        self.assertIn("synchronous_standby_names = 'ANY 1",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertNotEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"), "")
        # Rejeu du worker, hors veille désormais : échoue (AG1 toujours
        # absente), marque conservée, liste intacte.
        rejeu = self.run_script("mode-veille.sh", "sortir",
                                "--pour", "ameesh-agents-1", env=env,
                                attendu=1)
        self.assertIn("mode veille inactif", rejeu.stderr)
        self.assertEqual(self.partants_texte(), "ameesh-agents-1\n")
        self.assertIn("synchronous_standby_names = 'ANY 1",
                      self.fragment().read_text(encoding="utf-8"))
        # AG1 revient enfin : sa marque est levée.
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "sortir",
                        "--pour", "ameesh-agents-1", env=env)
        self.assertFalse(self.partants().exists())

    def test_11260_sortir_pour_sans_autre_rattrapee_laisse_vide(self):
        # #11260 : aucune autre réplique non marquée rattrapée (AG2 marquée,
        # donc peut-être en cours d'arrêt) : comportement inchangé, liste vide.
        env = self.hub_primaire(tours=0)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        self.run_script("mode-veille.sh", "entrer",
                        "--pour", "ameesh-agents-2", env=env)
        self.run_script("mode-veille.sh", "entrer",
                        "--pour", "ameesh-agents-1", env=env)
        self.assertEqual(self.etat_veille_champs()["mode"], "veille")
        self.flux([["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        resultat = self.run_script("mode-veille.sh", "sortir",
                                   "--pour", "ameesh-agents-1", env=env,
                                   attendu=1)
        self.assertIn("aucune autre réplique non marquée rattrapée",
                      resultat.stderr)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["resultat"], "reveil-incomplet")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.partants_texte().split()),
                         ["ameesh-agents-1", "ameesh-agents-2"])

    def test_mode_veille_verrou_tenu_refuse_sans_attente(self):
        # B1 de revue #8557 : le verrou tenu est refusé vite par défaut, pour
        # ne pas consommer le standby_timeout_s du worker ; il rejoue au tick.
        env = self.hub_primaire()
        verrou = self.veille.with_name(self.veille.name + ".lock")
        marqueur = self.tmp / "verrou-pris"
        detenteur = subprocess.Popen(
            [sys.executable, "-c", (
                "import fcntl,sys,time\n"
                "f = open(sys.argv[1], 'w')\n"
                "fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "open(sys.argv[2], 'w').close()\n"
                "time.sleep(30)\n"),
             str(verrou), str(marqueur)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(detenteur.communicate)
        self.addCleanup(detenteur.kill)
        limite = time.monotonic() + 10
        while not marqueur.exists() and time.monotonic() < limite:
            time.sleep(0.02)
        self.assertTrue(marqueur.exists(), "le détenteur n'a pas pris le verrou")

        debut = time.monotonic()
        resultat = self.run_script("mode-veille.sh", "entrer",
                                   "--pour", "ameesh-agents-1",
                                   env=env, attendu=1)
        duree = time.monotonic() - debut
        self.assertIn("verrou de la veille déjà tenu", resultat.stderr)
        self.assertLess(duree, 10, "le verrou tenu a été attendu")
        self.assertFalse(self.veille.exists())
        self.assertFalse(self.partants().exists())
        self.assertFalse(self.fragment().exists())

    @unittest.skipIf(os.geteuid() == 0, "permissions ignorées par root")
    def test_mode_veille_marque_partante_non_ecrite_refuse_l_entree(self):
        # B1 de revue #8557 : si la marque de partante ne peut pas être
        # écrite, l'entrée échoue — le worker n'arrête pas la réplique.
        env = self.hub_primaire()
        self.flux([["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        verrou = self.veille.with_name(self.veille.name + ".lock")
        verrou.touch()
        self.etc.chmod(0o555)
        self.addCleanup(self.etc.chmod, 0o755)
        resultat = self.run_script("mode-veille.sh", "entrer",
                                   "--pour", "ameesh-agents-1",
                                   env=env, attendu=1)
        self.assertIn("marques de partantes", resultat.stderr)
        self.assertFalse(self.veille.exists())
        self.assertFalse(self.partants().exists())
        self.assertFalse(self.fragment().exists())

    def test_mode_veille_pour_non_requis_ne_defait_pas_une_veille_active(self):
        # #8557 : la seconde entrée est un non-geste ; elle ne doit ni
        # retirer le marqueur ni reposer la liste de la veille en cours.
        env = self.hub_primaire(tours=0)
        self.run_script("mode-veille.sh", "entrer", env=env)
        self.flux([["ameesh-agents-1", "streaming", "quorum",
                    "0/5000000", "0/5000000"],
                   ["ameesh-agents-2", "streaming", "quorum",
                    "0/5000000", "0/5000000"]], flush="0/5000000")
        entre = self.run_script("mode-veille.sh", "entrer",
                                "--pour", "ameesh-agents-2", env=env)
        self.assertIn("non requis (autre candidate : ameesh-agents-1)",
                      entre.stdout)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["resultat"], "ok")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertEqual(
            (self.state / "params" / "synchronous_standby_names")
            .read_text(encoding="utf-8"), "")
        # Le non-requis marque la réplique visée partante, pour l'arrêt de
        # l'autre (B1 de revue).
        self.assertEqual(self.partants_texte(), "ameesh-agents-2\n")

    def test_mode_veille_pour_seconde_entree_voit_la_premiere_absente(self):
        # #8557 : quand la première réplique est déjà arrêtée, la seconde
        # entrée ne trouve plus d'autre candidate et vide la liste.
        env = self.hub_primaire(tours=0)
        self.run_script("mode-veille.sh", "entrer",
                        "--pour", "ameesh-agents-1", env=env)
        entre = self.run_script("mode-veille.sh", "entrer",
                                "--pour", "ameesh-agents-2", env=env)
        self.assertNotIn("non requis", entre.stdout)
        self.assertIn("tours du mesh non attendus", entre.stdout)
        champs = self.etat_veille_champs()
        self.assertEqual(champs["mode"], "veille")
        self.assertEqual(champs["pour"], "ameesh-agents-2")
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))

    def test_mode_veille_refuse_un_gestionnaire_externe(self):
        env = self.hub_primaire()
        # Patroni (ou un autre gestionnaire) réimpose la liste après le
        # rechargement : le script refuse et les agents ne doivent pas tomber.
        (self.state / "sync_gele").write_text('ANY 1 ("ameesh-agents-1")',
                                               encoding="utf-8")
        resultat = self.run_script("mode-veille.sh", "entrer", env=env, attendu=1)
        self.assertIn("autre gestionnaire", resultat.stderr)
        champs = self.etat_veille_champs()
        # Entrée annulée : le marqueur ne force plus la liste vide ; c'est le
        # gestionnaire externe qui tient la liste, pas notre veille.
        self.assertEqual(champs["mode"], "actif")
        self.assertEqual(champs["resultat"], "echec-gestionnaire")
        self.assertEqual(champs["sync_apres"], 'ANY 1 ("ameesh-agents-1")')
        fragment = self.fragment().read_text(encoding="utf-8")
        self.assertNotIn("# mode veille", fragment)
        self.assertIn("synchronous_standby_names = ''", fragment)

    def test_secrets_0600_et_validation(self):
        self.serveur(demarre=False)
        self.env_file.chmod(0o644)
        resultat = self.run_script("configurer-noeud.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("0600", resultat.stderr)

        self.env_file.chmod(0o600)
        self.ecrire_env("REPLICATION_SUBNET='10.77.0.0/24'\n"
                        "REPLICATOR_PASSWORD='court'\n"
                        f"REWIND_PASSWORD='{REWIND_PASSWORD}'\n")
        resultat = self.run_script("configurer-noeud.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("24 caractères", resultat.stderr)

        self.ecrire_env("REPLICATION_SUBNET='10.77.0.0/24'\n"
                        "REPLICATOR_PASSWORD='mot de passe avec espaces 0123456789'\n"
                        f"REWIND_PASSWORD='{REWIND_PASSWORD}'\n")
        resultat = self.run_script("configurer-noeud.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("caractères autorisés", resultat.stderr)

        # Un CIDR invalide écrirait un pg_hba qui empêcherait le redémarrage.
        self.ecrire_env("REPLICATION_SUBNET='999.1.1.1/33'\n"
                        f"REPLICATOR_PASSWORD='{REPLICATOR_PASSWORD}'\n"
                        f"REWIND_PASSWORD='{REWIND_PASSWORD}'\n")
        resultat = self.run_script("configurer-noeud.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("CIDR valide", resultat.stderr)
        self.assertFalse(self.fragment().exists())

    def test_secret_mauvais_proprietaire_refuse_avant_source(self):
        # B2 de revue #6868 (2e passe) : un 0600 appartenant à un autre compte
        # serait modifiable par lui, puis sourcé en root. La doublure de stat
        # annonce un autre uid pour replication.env ; le script doit refuser
        # AVANT de le sourcer.
        vrai_stat = shutil.which("stat")
        self.assertIsNotNone(vrai_stat)
        self.stub("stat", f'''
import os
import sys
args = sys.argv[1:]
if "-c" in args and "%u" in args and args[-1].endswith("replication.env"):
    print("4242")
    sys.exit(0)
os.execv({vrai_stat!r}, ["stat"] + args)
''')
        self.serveur(demarre=False)
        resultat = self.run_script("configurer-noeud.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("doit appartenir à l'utilisateur effectif", resultat.stderr)
        self.assertIn("uid 4242", resultat.stderr)

    # --- promotion -----------------------------------------------------------
    def test_promotion_refuse_hub_et_split_brain(self):
        self.serveur(demarre=True, en_recuperation=True)
        resultat = self.run_script("promouvoir.sh", "manaty-mesh-1", attendu=1)
        self.assertIn("nofailover", resultat.stderr)
        self.assertNotIn("pg_ctlcluster 17 main promote", self.journal_texte())

        # Un autre nœud répond comme primaire : refus.
        self.journal.unlink(missing_ok=True)
        self.serveur(demarre=True, en_recuperation=True)
        self.hote_distant("ameesh-agents-1", demarre=True, en_recuperation=False)
        resultat = self.run_script("promouvoir.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("split brain", resultat.stderr)
        self.assertIn("un primaire répond", resultat.stderr)
        self.assertNotIn("pg_ctlcluster 17 main promote", self.journal_texte())

        # Nœud joignable au rôle illisible : refus aussi.
        self.hote_distant("ameesh-agents-1", demarre=True, en_recuperation=True)
        (self.state / "hotes" / "ameesh-agents-1" / "illisible").touch()
        resultat = self.run_script("promouvoir.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("rôle est illisible", resultat.stderr)

        # pgpass absent : refus avant toute promotion (aucun pari sur le secret).
        (self.state / "hotes" / "ameesh-agents-1" / "illisible").unlink()
        self.pgpass.unlink()
        resultat = self.run_script("promouvoir.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("absent", resultat.stderr)

    def test_promotion_ok_cree_les_slots_et_recharge(self):
        self.serveur(demarre=True, en_recuperation=True)
        (self.state / "replay_lsn").write_text("0/5000000", encoding="utf-8")
        resultat = self.run_script("promouvoir.sh", "--borne", "0/5000000",
                                   "ameesh-agents-2")
        self.assertIn("promotion confirmée", resultat.stdout)
        self.assertIn("candidat à jour", resultat.stdout)
        self.assertIn("pg_ctlcluster 17 main promote", self.journal_texte())
        self.assertIn("pg_ctlcluster 17 main reload", self.journal_texte())
        self.assertEqual((self.state / "in_recovery").read_text(encoding="utf-8"), "f")
        slots = sorted(ligne.split("|")[0] for ligne in
                       (self.state / "slots").read_text(encoding="utf-8").split())
        self.assertEqual(slots, ["ameesh_agents_1", "manaty_mesh_1"])
        # Aucun standby en flux juste après la promotion : liste vide, sinon
        # les premiers COMMIT du nouveau primaire attendraient indéfiniment.
        self.assertIn("synchronous_standby_names = ''",
                      self.fragment().read_text(encoding="utf-8"))
        self.assertIn("synchrones actifs après rechargement : aucun", resultat.stdout)

        # ameesh-agents-2 suit le nouveau primaire : un passage active ANY 1.
        (self.state / "replication").write_text(
            "ameesh-agents-2|streaming|quorum|0/5000000|0/5000000\n",
            encoding="utf-8")
        self.run_script("configurer-noeud.sh", "ameesh-agents-2")
        self.assertIn("ANY 1 (",
                      self.fragment().read_text(encoding="utf-8"))

    def test_promotion_refuse_sans_borne_ou_candidat_en_retard(self):
        self.serveur(demarre=True, en_recuperation=True)
        (self.state / "replay_lsn").write_text("0/4000000", encoding="utf-8")

        # LSN invalide : refus avant tout geste.
        resultat = self.run_script("promouvoir.sh", "--borne", "pas-un-lsn",
                                   "ameesh-agents-2", attendu=1)
        self.assertIn("LSN PostgreSQL attendu", resultat.stderr)
        self.assertNotIn("pg_ctlcluster 17 main promote", self.journal_texte())

        # Sans borne (bascule planifiée) : refus ; un candidat en retard ne
        # prouve pas qu'il a tous les COMMIT confirmés (B1, 2e passe).
        resultat = self.run_script("promouvoir.sh", "ameesh-agents-2", attendu=1)
        self.assertIn("borne WAL de l'ancien primaire absente", resultat.stderr)
        self.assertNotIn("pg_ctlcluster 17 main promote", self.journal_texte())

        resultat = self.run_script("promouvoir.sh", "--borne", "0/5000000",
                                   "ameesh-agents-2", attendu=1)
        self.assertIn("candidat en retard", resultat.stderr)
        self.assertIn("0/4000000", resultat.stderr)
        self.assertNotIn("pg_ctlcluster 17 main promote", self.journal_texte())

        # --force est la dérogation de désastre : elle dit la perte possible.
        resultat = self.run_script("promouvoir.sh", "--borne", "0/5000000",
                                   "--force", "ameesh-agents-2")
        self.assertIn("--force accordé", resultat.stdout)
        self.assertIn("COMMIT confirmés peuvent être perdus", resultat.stdout)
        self.assertIn("pg_ctlcluster 17 main promote", self.journal_texte())

    def test_retour_nofailover_garde_borne_et_split_brain(self):
        # Aller-retour d'EP8.3 (#6860, décision pilote b) : le retour vers le
        # hub lève le seul nofailover ; borne et split brain restent gardés.
        self.serveur(demarre=True, en_recuperation=True)
        (self.state / "replay_lsn").write_text("0/4000000", encoding="utf-8")
        resultat = self.run_script("promouvoir.sh", "--retour-nofailover",
                                   "manaty-mesh-1", attendu=1)
        self.assertIn("exige --borne", resultat.stderr)

        self.hote_distant("ameesh-agents-1", demarre=True, en_recuperation=False)
        resultat = self.run_script("promouvoir.sh", "--retour-nofailover", "--borne",
                                   "0/4000000", "manaty-mesh-1", attendu=1)
        self.assertIn("split brain", resultat.stderr)
        self.hote_distant("ameesh-agents-1", demarre=False)

        resultat = self.run_script("promouvoir.sh", "--retour-nofailover", "--borne",
                                   "0/5000000", "manaty-mesh-1", attendu=1)
        self.assertIn("candidat en retard", resultat.stderr)
        self.assertNotIn("pg_ctlcluster 17 main promote", self.journal_texte())

        (self.state / "replay_lsn").write_text("0/5000000", encoding="utf-8")
        resultat = self.run_script("promouvoir.sh", "--retour-nofailover", "--borne",
                                   "0/5000000", "manaty-mesh-1")
        self.assertIn("retour planifié", resultat.stdout)
        self.assertNotIn("--force accordé", resultat.stdout)
        self.assertIn("pg_ctlcluster 17 main promote", self.journal_texte())

    def test_promotion_sans_borne_force_dit_la_perte(self):
        self.serveur(demarre=True, en_recuperation=True)
        resultat = self.run_script("promouvoir.sh", "--force", "ameesh-agents-2")
        self.assertIn("aucune borne WAL", resultat.stdout)
        self.assertIn("COMMIT confirmés peuvent être perdus", resultat.stdout)
        self.assertIn("pg_ctlcluster 17 main promote", self.journal_texte())

    # --- base backup ---------------------------------------------------------
    def test_initialiser_standby_basebackup_et_reprise(self):
        self.serveur(demarre=False)
        self.hote_distant("manaty-mesh-1", demarre=True, en_recuperation=False)
        self.slots([["ameesh_agents_2", "f", "reserved"]],
                   base=self.state / "hotes" / "manaty-mesh-1")
        (self.state / "receiver").write_text(
            "streaming|manaty-mesh-1|ameesh_agents_2|00:00:00.001|00:00:00.001|00:00:00.001\n",
            encoding="utf-8")

        resultat = self.run_script("initialiser-standby.sh",
                                   "--source", "manaty-mesh-1", "ameesh-agents-2")
        self.assertIn("standby ameesh-agents-2 en flux", resultat.stdout)

        journal = self.journal_texte()
        self.assertIn("pg_basebackup -w -h manaty-mesh-1 -p 5432 -U replicator", journal)
        self.assertIn("-X stream", journal)
        self.assertIn("-S ameesh_agents_2", journal)
        self.assertIn("-R -c fast", journal)
        self.assertNotIn(REPLICATOR_PASSWORD, journal)
        self.assertIn("pg_ctlcluster 17 main start", journal)

        self.assertTrue((self.data / "PG_VERSION").exists())
        self.assertTrue((self.data / "standby.signal").exists())
        auto = self.auto_conf()
        self.assertEqual(auto.count("primary_conninfo"), 1,
                         "la ligne héritée de pg_basebackup -R doit être remplacée")
        self.assertIn("host=manaty-mesh-1", auto)
        self.assertIn("user=replicator", auto)
        self.assertIn("application_name=ameesh-agents-2", auto)
        self.assertIn("passfile=" + str(self.pgpass), auto)
        self.assertIn("primary_slot_name = 'ameesh_agents_2'", auto)
        self.assertNotIn(REPLICATOR_PASSWORD, auto)

        mode = self.pgpass.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        pgpass = self.pgpass.read_text(encoding="utf-8")
        self.assertIn(":replication:replicator:", pgpass)
        self.assertIn(":postgres:rewind:", pgpass)

        # Rejouer la reprise ne doit pas empiler les marqueurs ni les lignes.
        self.run_script("suivre-primaire.sh", "--source", "manaty-mesh-1",
                        "ameesh-agents-2")
        auto = self.auto_conf()
        self.assertEqual(auto.count("# BEGIN ameesh-replication (lot #6868)"), 1)
        self.assertEqual(auto.count("# END ameesh-replication (lot #6868)"), 1)
        self.assertEqual(auto.count("primary_conninfo ="), 1)

    def test_initialiser_refuse_source_locale_standby_et_repertoire_plein(self):
        self.serveur(demarre=False)
        resultat = self.run_script("initialiser-standby.sh",
                                   "--source", "ameesh-agents-2", "ameesh-agents-2",
                                   attendu=1)
        self.assertIn("même nœud", resultat.stderr)

        self.hote_distant("manaty-mesh-1", demarre=True, en_recuperation=True)
        self.slots([["ameesh_agents_2", "f", "reserved"]],
                   base=self.state / "hotes" / "manaty-mesh-1")
        resultat = self.run_script("initialiser-standby.sh",
                                   "--source", "manaty-mesh-1", "ameesh-agents-2",
                                   attendu=1)
        self.assertIn("en récupération", resultat.stderr)

        self.hote_distant("manaty-mesh-1", demarre=True, en_recuperation=False)
        self.data.mkdir()
        (self.data / "PG_VERSION").write_text("17\n", encoding="utf-8")
        resultat = self.run_script("initialiser-standby.sh",
                                   "--source", "manaty-mesh-1", "ameesh-agents-2",
                                   attendu=1)
        self.assertIn("n'est pas vide", resultat.stderr)
        self.assertNotIn("pg_basebackup ", self.journal_texte())

    def test_initialiser_reinitialiser_deplace_les_donnees(self):
        self.serveur(demarre=False)
        self.hote_distant("manaty-mesh-1", demarre=True, en_recuperation=False)
        self.slots([["ameesh_agents_2", "f", "reserved"]],
                   base=self.state / "hotes" / "manaty-mesh-1")
        (self.state / "receiver").write_text("streaming|manaty-mesh-1|x|||\n",
                                             encoding="utf-8")
        self.data.mkdir()
        (self.data / "PG_VERSION").write_text("17\n", encoding="utf-8")
        (self.data / "ancien").write_text("à conserver\n", encoding="utf-8")

        self.run_script("initialiser-standby.sh", "--reinitialiser",
                        "--source", "manaty-mesh-1", "ameesh-agents-2")
        anciens = list(self.tmp.glob("data.remplace-*"))
        self.assertEqual(len(anciens), 1, anciens)
        self.assertTrue((anciens[0] / "ancien").exists())
        self.assertTrue((self.data / "PG_VERSION").exists())
        self.assertFalse((self.data / "ancien").exists())

    def test_initialiser_slot_absent_refuse(self):
        self.serveur(demarre=False)
        self.hote_distant("manaty-mesh-1", demarre=True, en_recuperation=False)
        resultat = self.run_script("initialiser-standby.sh",
                                   "--source", "manaty-mesh-1", "ameesh-agents-2",
                                   attendu=1)
        self.assertIn("slot ameesh_agents_2 absent", resultat.stderr)
        self.assertNotIn("pg_basebackup ", self.journal_texte())

    def test_initialiser_refuse_un_slot_invalide(self):
        """#11289 : jamais de base backup sur un slot invalidé."""
        self.serveur(demarre=False)
        hub = self.hote_distant("manaty-mesh-1", demarre=True,
                                en_recuperation=False)
        self.slots([["ameesh_agents_2", "f", "unreserved", "wal_removed"]],
                   base=hub)
        resultat = self.run_script("initialiser-standby.sh",
                                   "--source", "manaty-mesh-1", "ameesh-agents-2",
                                   attendu=1)
        self.assertIn("slot ameesh_agents_2 invalidé sur manaty-mesh-1",
                      resultat.stderr)
        self.assertIn("invalidation_reason=wal_removed", resultat.stderr)
        self.assertIn("actif=f", resultat.stderr)
        self.assertNotIn("pg_basebackup ", self.journal_texte())

    # --- pg_rewind -----------------------------------------------------------
    def test_reintegrer_pg_rewind_et_repose_la_configuration(self):
        self.donnees()
        self.serveur(demarre=False)
        self.hote_distant("ameesh-agents-1", demarre=True, en_recuperation=False)
        (self.state / "receiver").write_text("streaming|ameesh-agents-1|x|||\n",
                                             encoding="utf-8")

        resultat = self.run_script("reintegrer.sh",
                                   "--source", "ameesh-agents-1", "manaty-mesh-1")
        self.assertIn("pg_rewind terminé", resultat.stdout)

        journal = self.journal_texte()
        self.assertIn(f"--target-pgdata={self.data}", journal)
        self.assertIn("--source-server=host=ameesh-agents-1 port=5432 user=rewind", journal)
        self.assertNotIn(REWIND_PASSWORD, journal)

        # Le rewind copie la config de la source ; le script repose la nôtre.
        fragment = self.fragment().read_text(encoding="utf-8")
        self.assertIn("wal_level = replica", fragment)
        self.assertNotIn("configuration copiée de la source", fragment)
        auto = self.auto_conf()
        self.assertEqual(auto.count("primary_conninfo"), 1)
        self.assertIn("host=ameesh-agents-1", auto)
        self.assertIn("application_name=manaty-mesh-1", auto)
        self.assertIn("primary_slot_name = 'manaty_mesh_1'", auto)
        self.assertNotIn("ancienne-source", auto)
        self.assertTrue((self.data / "standby.signal").exists())
        self.assertIn("pg_ctlcluster 17 main start", journal)
        self.assertTrue((self.state / "running").exists())

    def test_reintegrer_supprime_les_slots_de_l_ancien_primaire(self):
        # #7028 : les slots physiques de l'ancien primaire restent dans
        # pg_replslot après le rewind ; inactifs sur un standby, ils retiennent
        # du WAL. Ceux de l'inventaire partent, un slot actif ou inconnu reste.
        self.donnees()
        self.serveur(demarre=False)
        self.hote_distant("ameesh-agents-1", demarre=True, en_recuperation=False)
        (self.state / "receiver").write_text("streaming|ameesh-agents-1|x|||\n",
                                             encoding="utf-8")
        self.slots([["ameesh_agents_1", "f", "reserved"],
                    ["ameesh_agents_2", "f", "reserved"],
                    ["manaty_mesh_1", "t", "reserved"],
                    ["cascade_manuel", "f", "reserved"]])

        resultat = self.run_script("reintegrer.sh",
                                   "--source", "ameesh-agents-1", "manaty-mesh-1")
        self.assertIn("slot physique ameesh_agents_1 supprimé", resultat.stdout)
        self.assertIn("slot physique ameesh_agents_2 supprimé", resultat.stdout)
        self.assertIn("2 slot(s) physique(s) de l'ancien rôle primaire supprimé(s)",
                      resultat.stdout)
        restants = sorted(ligne.split("|")[0] for ligne in
                          (self.state / "slots").read_text(encoding="utf-8").split())
        self.assertEqual(restants, ["cascade_manuel", "manaty_mesh_1"])
        self.assertIn("réintégré en standby de ameesh-agents-1", resultat.stdout)

    def test_reintegrer_echec_non_masque(self):
        self.donnees()
        self.serveur(demarre=False)
        self.hote_distant("ameesh-agents-1", demarre=True, en_recuperation=False)
        resultat = self.run_script("reintegrer.sh",
                                   "--source", "ameesh-agents-1", "manaty-mesh-1",
                                   attendu=1, env={"FAKE_ECHEC_REWIND": "1"})
        self.assertIn("pg_rewind a échoué", resultat.stderr)
        self.assertIn("initialiser-standby.sh --reinitialiser", resultat.stderr)
        self.assertIn("NE PAS le redémarrer en primaire", resultat.stderr)
        self.assertNotIn("pg_ctlcluster 17 main start", self.journal_texte())
        self.assertTrue((self.data / "PG_VERSION").exists())

    def test_reintegrer_exige_source_et_serveur_arrete(self):
        self.donnees()
        self.serveur(demarre=True, en_recuperation=False)
        resultat = self.run_script("reintegrer.sh", "--source", "ameesh-agents-1",
                                   "manaty-mesh-1", attendu=1)
        self.assertIn("serveur local tourne", resultat.stderr)

        self.serveur(demarre=False)
        resultat = self.run_script("reintegrer.sh", "--source", "ameesh-agents-1",
                                   "manaty-mesh-1", attendu=1)
        self.assertIn("injoignable", resultat.stderr)

        self.hote_distant("ameesh-agents-1", demarre=True, en_recuperation=True)
        resultat = self.run_script("reintegrer.sh", "--source", "ameesh-agents-1",
                                   "manaty-mesh-1", attendu=1)
        self.assertIn("en récupération", resultat.stderr)

    # --- suivre un nouveau primaire -----------------------------------------
    def test_suivre_primaire_et_refus_second_primaire(self):
        self.donnees()
        self.serveur(demarre=True, en_recuperation=True)
        self.hote_distant("ameesh-agents-1", demarre=True, en_recuperation=False)
        (self.state / "receiver").write_text("streaming|ameesh-agents-1|x|||\n",
                                             encoding="utf-8")
        resultat = self.run_script("suivre-primaire.sh",
                                   "--source", "ameesh-agents-1", "ameesh-agents-2")
        self.assertIn("en flux depuis ameesh-agents-1", resultat.stdout)
        auto = self.auto_conf()
        self.assertIn("host=ameesh-agents-1", auto)
        self.assertIn("application_name=ameesh-agents-2", auto)
        self.assertIn("pg_ctlcluster 17 main reload", self.journal_texte())
        self.assertNotIn(REPLICATOR_PASSWORD, auto)

        # Un nœud qui se croit primaire ne se met pas à suivre un autre.
        self.serveur(demarre=True, en_recuperation=False)
        resultat = self.run_script("suivre-primaire.sh",
                                   "--source", "ameesh-agents-1", "ameesh-agents-2",
                                   attendu=1)
        self.assertIn("se croit primaire", resultat.stderr)

    # --- retour arrière ------------------------------------------------------
    def test_retour_arriere_configuration_slots_et_roles(self):
        self.serveur(demarre=True, en_recuperation=False)
        self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        self.assertTrue((self.state / "role_replicator").exists())
        self.slots([["ameesh_agents_1", "f", "reserved"],
                    ["ameesh_agents_2", "t", "reserved"]])
        (self.state / "role_replicator").touch()
        (self.state / "role_rewind").touch()
        # #8557 (N de revue) : le retour arrière retire aussi les marques de
        # partantes et le verrou de la veille, pas seulement l'état.
        self.veille.write_text("mode=veille\n", encoding="utf-8")
        self.partants().write_text("ameesh-agents-1\n", encoding="utf-8")
        verrou = self.veille.with_name(self.veille.name + ".lock")
        verrou.touch()

        resultat = self.run_script("retour-arriere.sh", "--tout", "--force",
                                   "manaty-mesh-1")
        self.assertIn("configuration de réplication retirée", resultat.stdout)
        self.assertFalse(self.veille.exists())
        self.assertFalse(self.partants().exists())
        self.assertFalse(verrou.exists())
        self.assertFalse(self.fragment().exists())
        hba = self.hba()
        self.assertNotIn("ameesh-replication", hba)
        self.assertIn("hostssl ameesh all 10.77.0.0/24 scram-sha-256", hba)
        slots_restants = (self.state / "slots").read_text(encoding="utf-8").strip() \
            if (self.state / "slots").exists() else ""
        self.assertEqual(slots_restants, "")
        self.assertFalse((self.state / "role_replicator").exists())
        self.assertFalse((self.state / "role_rewind").exists())

        # B3 de revue #6868 : les quatre grants pg_rewind sont révoqués avant
        # DROP ROLE rewind ; la doublure refuse le DROP tant qu'ils existent,
        # comme PostgreSQL (« objects depend on it »).
        stdin = self.stdin_texte()
        self.assertLess(
            stdin.index("REVOKE EXECUTE ON FUNCTION pg_catalog.pg_ls_dir(text, boolean, boolean) FROM rewind"),
            stdin.index("DROP ROLE IF EXISTS rewind"))
        self.assertLess(
            stdin.index("REVOKE EXECUTE ON FUNCTION pg_catalog.pg_stat_file(text, boolean) FROM rewind"),
            stdin.index("DROP ROLE IF EXISTS rewind"))
        self.assertLess(
            stdin.index("REVOKE EXECUTE ON FUNCTION pg_catalog.pg_read_binary_file(text) FROM rewind"),
            stdin.index("DROP ROLE IF EXISTS rewind"))
        self.assertLess(
            stdin.index("REVOKE EXECUTE ON FUNCTION pg_catalog.pg_read_binary_file(text, bigint, bigint, boolean) FROM rewind"),
            stdin.index("DROP ROLE IF EXISTS rewind"))
        self.assertFalse((self.state / "grants").exists())

        # Rejouable : rien à retirer, aucun échec.
        self.run_script("retour-arriere.sh", "--tout", "--force", "manaty-mesh-1")

    def test_retour_arriere_slot_actif_refuse_sans_force(self):
        self.serveur(demarre=True, en_recuperation=False)
        self.run_script("configurer-noeud.sh", "manaty-mesh-1")
        self.slots([["ameesh_agents_2", "t", "reserved"]])
        resultat = self.run_script("retour-arriere.sh", "--slots",
                                   "manaty-mesh-1", attendu=1)
        self.assertIn("slot ameesh_agents_2 (ameesh-agents-2) actif", resultat.stderr)
        self.assertFalse(self.fragment().exists())

    # --- état ----------------------------------------------------------------
    def test_etat_primaire_et_standby(self):
        # etat.sh ne lit aucun secret : le fichier 0600 peut être absent.
        self.env_file.unlink()
        self.serveur(demarre=True, en_recuperation=False)
        (self.state / "replication").write_text(
            "ameesh-agents-2|streaming|quorum|0/5000000|0/5000000\n"
            "manaty-mesh-1|streaming|async|0/5000000|0/4FFFF00\n",
            encoding="utf-8")
        self.slots([["ameesh_agents_2", "t", "reserved"],
                    ["manaty_mesh_1", "f", "reserved"]])
        resultat = self.run_script("etat.sh", "ameesh-agents-1")
        self.assertIn("primaire", resultat.stdout)
        self.assertIn("ameesh-agents-2", resultat.stdout)
        self.assertIn("manaty-mesh-1", resultat.stdout)
        # ANY 1 rend sync_state=quorum en PG17 : ce n'est pas un défaut.
        self.assertIn("quorum", resultat.stdout)
        self.assertNotIn("aucun standby sync/quorum", resultat.stdout)
        self.assertIn("slot manaty_mesh_1 inactif", resultat.stdout)

        # B1 : une liste active sans candidat en flux = COMMIT bloqués.
        (self.state / "replication").unlink()
        resultat = self.run_script("etat.sh", "ameesh-agents-1")
        self.assertIn("les COMMIT peuvent attendre", resultat.stdout)

        # Liste vide : synchrone inactif, averti (amorçage ou dégradation).
        self.parametre("synchronous_standby_names", "")
        resultat = self.run_script("etat.sh", "ameesh-agents-1")
        self.assertIn("synchronous_standby_names vide", resultat.stdout)

        # Le hub (nofailover) ne doit jamais apparaître dans les synchrones.
        self.parametre("synchronous_standby_names",
                       'ANY 1 ("manaty-mesh-1")')
        resultat = self.run_script("etat.sh", "ameesh-agents-1")
        self.assertIn("nofailover mais apparaît", resultat.stdout)

        # wal_log_hints off : pg_rewind impossible, averti.
        self.parametre("wal_log_hints", "off")
        resultat = self.run_script("etat.sh", "ameesh-agents-1")
        self.assertIn("pg_rewind de ce nœud impossible", resultat.stdout)

        # Standby : flux entrant, colonnes réelles de PG17 (written/flushed/
        # latest_end_lsn, last_msg_receipt_time), pas de write_lag fantôme.
        self.serveur(demarre=True, en_recuperation=True)
        (self.state / "receiver").write_text(
            "streaming|ameesh-agents-1|ameesh_agents_2|0/5000000|0/4FF0000|0/4FF0000|2026-11-11 10:00:00\n",
            encoding="utf-8")
        resultat = self.run_script("etat.sh", "ameesh-agents-2")
        self.assertIn("flux entrant", resultat.stdout)
        self.assertIn("statut=streaming", resultat.stdout)
        self.assertIn("written_lsn=0/5000000", resultat.stdout)
        self.assertIn("recu=2026-11-11 10:00:00", resultat.stdout)
        self.assertNotIn("write_lag", resultat.stdout)

    def test_etat_signale_un_slot_invalide(self):
        """#11289 : invalidation_reason non nul est dit et averti."""
        self.env_file.unlink()
        self.serveur(demarre=True, en_recuperation=False)
        (self.state / "replication").write_text(
            "ameesh-agents-2|streaming|quorum|0/5000000|0/5000000\n",
            encoding="utf-8")
        self.slots([["ameesh_agents_1", "t", "unreserved", "wal_removed"],
                    ["ameesh_agents_2", "t", "reserved", ""]])
        resultat = self.run_script("etat.sh", "ameesh-agents-1")
        self.assertIn("invalidation_reason=wal_removed", resultat.stdout)
        self.assertIn("slot ameesh_agents_1 invalidé", resultat.stdout)
        self.assertIn("wal_removed", resultat.stdout)
        self.assertNotIn("slot ameesh_agents_1 en état unreserved",
                         resultat.stdout)
        self.assertNotIn("slot ameesh_agents_2 invalidé", resultat.stdout)
        # Inactif et invalidé : l'avertissement « retient du WAL » est faux.
        self.slots([["ameesh_agents_1", "f", "unreserved", "wal_removed"],
                    ["ameesh_agents_2", "t", "reserved", ""]])
        resultat = self.run_script("etat.sh", "ameesh-agents-1")
        self.assertIn("slot ameesh_agents_1 invalidé", resultat.stdout)
        self.assertNotIn("slot ameesh_agents_1 inactif", resultat.stdout)

    def test_etat_injoignable(self):
        self.serveur(demarre=False)
        resultat = self.run_script("etat.sh", "ameesh-agents-1", attendu=1)
        self.assertIn("INJOIGNABLE", resultat.stdout)

    # --- contrats de fichiers -------------------------------------------------
    def test_scripts_syntaxe_licence_et_executables(self):
        for script in SCRIPTS:
            self.assertTrue(os.access(script, os.X_OK), script)
            contenu = script.read_text(encoding="utf-8")
            self.assertIn("SPDX-License-Identifier: AGPL-3.0-only", contenu, script)
            if script.name != "lib.sh":  # lib.sh est sourcé, pas exécuté
                self.assertIn("set -euo pipefail", contenu, script)
            resultat = subprocess.run(["bash", "-n", str(script)],
                                      capture_output=True, text=True)
            self.assertEqual(resultat.returncode, 0, resultat.stderr)
        roles = (REPLICATION / "sql" / "roles.sql").read_text(encoding="utf-8")
        self.assertIn("REPLICATION", roles)
        self.assertEqual(roles.count("GRANT EXECUTE ON FUNCTION"), 4)
        self.assertNotIn("PASSWORD", roles)
        self.assertNotIn("SUPERUSER;", roles)
        readme = (REPLICATION / "README.md").read_text(encoding="utf-8")
        for attendu in ("EP8.3", "pg_rewind", "retour arrière", "noeuds.conf",
                        "replication.env", "synchronous_standby_names",
                        "sans-synchrone", "quorum", "Mode veille (#8027)",
                        "mode-veille.sh"):
            self.assertIn(attendu, readme)
        self.assertTrue((REPLICATION / "noeuds.conf").exists())

    def test_aucun_secret_dans_le_depot(self):
        for chemin in list(REPLICATION.rglob("*")):
            if not chemin.is_file() or chemin.suffix not in (".sh", ".sql", ".md", ".conf"):
                continue
            texte = chemin.read_text(encoding="utf-8")
            self.assertNotIn(REPLICATOR_PASSWORD, texte, chemin)
            self.assertNotIn(REWIND_PASSWORD, texte, chemin)


if __name__ == "__main__":
    unittest.main()
