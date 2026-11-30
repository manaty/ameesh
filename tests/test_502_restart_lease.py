# SPDX-License-Identifier: AGPL-3.0-only
"""#502 — `poste.sh redemarrer` and `vm.sh redemarrer` check that a restarted runner
takes its lease again.

On 2026-10-12, deploy-464 restarted ameesh-dev3; its unit stayed active but the
runner never took its lease again, and the deploy still ended "OK". Fake
`systemctl`, `sleep` and `ameesh` on PATH; no real unit, no database.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from tests import support  # noqa: F401 — environnement isolé du poste

# #3129 : le vrai cat, résolu avant les faux bancs (/usr/bin/cat sous Linux, /bin/cat sous macOS).
REAL_CAT = shutil.which("cat") or "/bin/cat"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "deploy", "mise-a-jour", "poste.sh")

PASSWORD = "s3cret-pw"

FAKE_SYSTEMCTL = r'''#!/usr/bin/env python3
import os, sys, time
args = [a for a in sys.argv[1:] if a not in ("--user", "--quiet", "--plain", "--no-legend")]
state = os.environ["FAKE_STATE"]
unit = args[-1]
with open(os.path.join(state, "argv.log"), "a") as fh:
    fh.write(" ".join(sys.argv) + "\n")

def etat():
    """(ActiveState, MainPID) de l'unité : vivante par défaut — un runner au
    repos est un processus vivant ; inactive après un stop prouvé."""
    path = os.path.join(state, "unit")
    if os.path.exists(path):
        with open(path) as fh:
            return fh.read().split()
    return ["active", "1234"]

def scenario():
    path = os.path.join(state, "stop_mode")
    return open(path).read().strip() if os.path.exists(path) else ""

def operation(op):
    with open(os.path.join(state, "ops.log"), "a") as fh:
        fh.write("%s %s\n" % (op, unit))

if args[0] == "list-units":
    print("ameesh-runner-agent@dev9.service loaded active running runner")
elif args[0] == "show":
    prop = args[args.index("-p") + 1] if "-p" in args else ""
    if prop == "ActiveState":
        operation("show ActiveState")
        # #2288 : la première lecture peut échouer (systemctl indisponible) ;
        # le marqueur ne vaut que pour une lecture, la preuve après arrêt reste lisible.
        if os.path.exists(os.path.join(state, "active_state_unreadable")):
            os.remove(os.path.join(state, "active_state_unreadable"))
            sys.exit(1)
        print(etat()[0])
    elif prop == "MainPID":
        operation("show MainPID")
        print(etat()[1])
    elif prop == "ControlGroup":
        # #6528 : `failed` garde un processus (cgroup réel du banc, non vide) ;
        # `failed-vide` n'en garde aucun (cgroup supprimé par systemd).
        # #6536/N1 : `failed-illisible`, cgroup présent mais illisible (faux cat).
        operation("show ControlGroup")
        if scenario() in ("failed", "failed-illisible"):
            print([l for l in open("/proc/self/cgroup").read().splitlines()
                   if l.startswith("0::")][0][3:])
        else:
            print("")
    else:
        operation("show ExecStart")
        path = os.path.join(state, "execstart")
        argv = (open(path).read().strip() if os.path.exists(path)
                else "/x run --agents dev9 --runner-id runner-dev9@host")
        if argv != "-":   # "-": ExecStart unreadable
            print("{ path=/x ; argv[]=%s ; }" % argv)
elif args[0] == "stop":
    operation("stop")
    if scenario() == "stop-fails":
        sys.exit(1)
    if scenario() == "stop-finit-lentement":
        # #8513 : le tour se termine tout seul, lentement (1,5 s au banc) mais
        # dans la borne annoncée (1800 s) ; aucun second SIGTERM ne doit le
        # couper.
        time.sleep(1.5)
    if scenario() in ("stop-hangs", "sigterm-ignored", "stop-hangs-lent"):
        # #6537 : un tour long ; le client `systemctl stop` attendrait
        # TimeoutStopSec (35 min) ; poste.sh le borne par `timeout`.
        time.sleep(60)
        sys.exit(0)
    if scenario() == "still-active":
        sys.exit(0)       # l'unité n'a pas atteint le point sûr
    vivante = etat()
    with open(os.path.join(state, "drained"), "a") as fh:
        fh.write("stop active=%s pid=%s\n" % tuple(vivante))
    if scenario() == "pid-linger":
        final = ["inactive", "1234"]
    elif scenario() in ("failed", "failed-vide", "failed-illisible") \
            or vivante[0] == "failed":
        final = ["failed", "0"]   # stop non abouti (délai -> SIGKILL, sortie en erreur)
    else:
        final = ["inactive", "0"]
    with open(os.path.join(state, "unit"), "w") as fh:
        fh.write(" ".join(final) + "\n")
elif args[0] == "kill":
    # #6537 : arrêt forcé borné. `stop-hangs` : le second SIGTERM arrête le
    # tour ; `sigterm-ignored` : seul le SIGKILL au groupe en vient à bout
    # (unité `failed`, cgroup vide).
    qui = [a for a in args if a.startswith("--kill-who=")][0].split("=", 1)[1]
    operation("kill-" + qui)
    final = None
    if qui == "main" and scenario() == "stop-hangs-lent":
        # #6536/N2 : le tour met 2 s à s'arrêter, temps compté au budget.
        time.sleep(2)
        final = "inactive 0"
    if qui == "main" and scenario() == "stop-hangs":
        final = "inactive 0"
    elif qui == "all" and scenario() == "sigterm-ignored":
        final = "failed 0"
    if final:
        with open(os.path.join(state, "unit"), "w") as fh:
            fh.write(final + "\n")
elif args[0] == "reset-failed":
    operation("reset-failed")
    if scenario() == "reset-fails":
        sys.exit(1)
    if scenario() != "reset-no-effect":
        with open(os.path.join(state, "unit"), "w") as fh:
            fh.write("inactive 0\n")
elif args[0] == "start":
    operation("start")
    with open(os.path.join(state, "restarted"), "w") as fh:
        fh.write(str(time.time()))
    with open(os.path.join(state, "unit"), "w") as fh:
        fh.write("active 4321\n")
elif args[0] == "restart":
    # ancien chemin (interdit par #1152) : tracé pour que le témoin le refuse
    operation("restart")
    with open(os.path.join(state, "restarted"), "w") as fh:
        fh.write(str(time.time()))
    with open(os.path.join(state, "unit"), "w") as fh:
        fh.write("active 4321\n")
elif args[0] == "is-active":
    operation("is-active")
    # le marqueur global ne vise que l'unité du runner (#1633) ; l'état
    # unitaire vient de l'arrêt/démarrage prouvés (#1152).
    if "ameesh-runner" in " ".join(args) \
            and os.path.exists(os.path.join(state, "unit-inactive")):
        sys.exit(3)
    if etat()[0] == "active":
        print("active")
    else:
        print("inactive")
        sys.exit(3)
'''

# Before the restart the unit's runner (runner-dev9@host, its --runner-id)
# holds epoch 7; the database clock reads 1000 (fake ssh). Afterwards: "lease" =
# released (8) then claimed again (9); "no-lease" = released, never claimed
# (dev3 on 2026-10-12); "stale-lease" = never released nor claimed again;
# "other-owner" = epoch 9 taken by someone else; "expired" = claimed again but
# already expired at the database clock; "not-held" = no lease before nor after
# (a persona at rest, not eligible): not checked.
FAKE_AMEESH = r'''#!/bin/sh
echo "$0 $*" >> "$FAKE_STATE/argv.log"
[ "$1 $2" = "show dev9" ] || exit 0
# #4358 : sortie VIDE, code 0 ; « vide » compte les lectures vides restantes,
# « toujours » ne s'épuise jamais.
if [ -e "$FAKE_STATE/vide" ]; then
  reste=$(cat "$FAKE_STATE/vide")
  if [ "$reste" != toujours ]; then
    if [ "$reste" -le 1 ]; then rm "$FAKE_STATE/vide"
    else echo $((reste - 1)) > "$FAKE_STATE/vide"; fi
  fi
  exit 0
fi
# La première lecture de statut reste valide ; les suivantes deviennent vides.
if [ -e "$FAKE_STATE/vide-apres-statut" ]; then
  mv "$FAKE_STATE/vide-apres-statut" "$FAKE_STATE/vide"
fi
scenario=$(cat "$FAKE_STATE/scenario")
# #1152/R1 : le statut peut rester `running` à chaque lecture (incident
# impl07) ; le fichier `statut_force` le fige pour le témoin de starvation.
statut=idle
[ -e "$FAKE_STATE/statut_force" ] && statut=$(cat "$FAKE_STATE/statut_force")
# #7717 : une pause lisible au registre interdit tout tour, donc toute reprise
# de bail ; `paused-budget` et `paused-operator` gardent l'époque 7 après le
# redémarrage (aucune reprise), comme un agent qui ne peut pas commencer.
pauses='"paused_on_budget": false, "operator_paused": false'
case $scenario in
  paused-budget) statut=blocked
    pauses='"status_text": "budget : per-hour cap", "paused_on_budget": true, "operator_paused": false' ;;
  paused-operator) pauses='"operator_paused": true, "paused_on_budget": false' ;;
  # #9573 : le sommeil automatique du découpage (#3256 §2.3) n'est pas une
  # pause opérateur : l'hôte reste vérifié.
  paused-sleep) pauses='"operator_paused": true, "operator_pause_reason": "roadmap: épuisée nexlink (#3256 §2.3)", "paused_on_budget": false' ;;
  # #7717 : le champ `paused_on_budget` manque (CLI d'un retour arrière) ; le
  # préfixe du `status_text` porte la même lecture.
  paused-budget-sans-champ) statut=blocked
    pauses='"status_text": "budget : per-hour cap", "operator_paused": false' ;;
esac
owner='"runner-dev9@host"' epoch=7 expires=1300
[ "$scenario" = not-held ] && owner=null
[ "$scenario" = stopped ] && statut=stopped
if [ -e "$FAKE_STATE/restarted" ]; then
  case $scenario in
    lease) epoch=9 ;;
    no-lease) owner=null epoch=8 ;;
    other-owner) owner='"attach-dev9@elsewhere"' epoch=9 ;;
    expired) epoch=9 expires=900 ;;
  esac
fi
printf '{"name": "dev9", "status": "%s", %s, "lease_owner": %s, "lease_epoch": %s, "lease_expires_ts": %s}\n' \
  "$statut" "$pauses" "$owner" "$epoch" "$expires"
'''


# The database clock reads 1000: poste.sh asks psql with the mesh's DSN, vm.sh
# asks the server over ssh. The fake ssh also answers vm.sh's migration check
# (one migration, applied), the unit's ExecStart, its stop/proof/start
# sequence (#1152) and its state.
FAKE_SSH = r'''#!/bin/sh
echo "$0 $*" >> "$FAKE_STATE/argv.log"
for last; do :; done
unite=${last##* }
etat() {
  if [ -e "$FAKE_STATE/unit" ]; then cat "$FAKE_STATE/unit"; else echo "active 1234"; fi
}
stop_mode() {
  if [ -e "$FAKE_STATE/stop_mode" ]; then cat "$FAKE_STATE/stop_mode"; else echo ""; fi
}
case $last in
  *clock_timestamp*) echo 1000 ;;
  *"rev-parse HEAD"*) echo abc123 ;;
  *ls-tree*) echo src/ameesh/migrations/0001_init.sql ;;
  *psql*) echo 1 ;;
  *"ActiveState"*)
    echo "show ActiveState $unite" >> "$FAKE_STATE/ops.log"
    # #2288 : la première lecture peut échouer ; le marqueur ne vaut que pour
    # une lecture, la preuve après arrêt reste lisible.
    if [ -e "$FAKE_STATE/active_state_unreadable" ]; then
      rm -f "$FAKE_STATE/active_state_unreadable"; exit 1
    fi
    set -- $(etat); echo "$1" ;;
  *"MainPID"*)
    echo "show MainPID $unite" >> "$FAKE_STATE/ops.log"
    set -- $(etat); echo "$2" ;;
  *"ControlGroup"*)
    # #6528 : même convention que le faux systemctl des agents.
    echo "show ControlGroup $unite" >> "$FAKE_STATE/ops.log"
    case $(stop_mode) in
      failed|failed-illisible) sed -n 's/^0:://p' /proc/self/cgroup ;;
      *) echo ;;
    esac ;;
  *cgroup.procs*) eval "$last" ;;
  *"systemctl show"*)
    echo "show ExecStart $unite" >> "$FAKE_STATE/ops.log"
    argv="/x run --agents dev9 --runner-id runner-dev9@host"
    [ -e "$FAKE_STATE/execstart" ] && argv=$(cat "$FAKE_STATE/execstart")
    [ "$argv" = - ] || echo "{ path=/x ; argv[]=$argv ; }" ;;
  *"systemctl stop"*)
    echo "stop $unite" >> "$FAKE_STATE/ops.log"
    [ "$(stop_mode)" = "stop-fails" ] && exit 1
    [ "$(stop_mode)" = "still-active" ] && exit 0
    set -- $(etat)
    echo "stop active=$1 pid=$2" >> "$FAKE_STATE/drained"
    case $(stop_mode) in
      pid-linger) echo "inactive 1234" > "$FAKE_STATE/unit" ;;
      failed|failed-vide|failed-illisible) echo "failed 0" > "$FAKE_STATE/unit" ;;
      *) if [ "$1" = failed ]; then echo "failed 0"; else echo "inactive 0"; fi > "$FAKE_STATE/unit" ;;
    esac ;;
  *"systemctl reset-failed"*)
    echo "reset-failed $unite" >> "$FAKE_STATE/ops.log"
    [ "$(stop_mode)" = "reset-fails" ] && exit 1
    if [ "$(stop_mode)" != "reset-no-effect" ]; then echo "inactive 0" > "$FAKE_STATE/unit"; fi ;;
  *"systemctl start"*)
    echo "start $unite" >> "$FAKE_STATE/ops.log"
    : > "$FAKE_STATE/restarted"
    echo "active 4321" > "$FAKE_STATE/unit" ;;
  *"systemctl restart"*)
    echo "restart $unite" >> "$FAKE_STATE/ops.log"
    : > "$FAKE_STATE/restarted"
    echo "active 4321" > "$FAKE_STATE/unit" ;;
  *"systemctl is-active"*)
    echo "is-active $unite" >> "$FAKE_STATE/ops.log"
    # le marqueur global ne vise que l'unité du runner (#1633) ; l'état
    # unitaire vient de l'arrêt/démarrage prouvés (#1152).
    if [ -e "$FAKE_STATE/unit-inactive" ] && [ "${last#*ameesh-runner}" != "$last" ]; then
      exit 3
    fi
    set -- $(etat)
    if [ "$1" = active ]; then echo active; else echo inactive; exit 3; fi ;;
esac
'''

# The database clock read on the workstation: through ameesh's own connection
# (the venv's python), never psql with the DSN; both are logged.
FAKE_LOGGED_CLOCK = '#!/bin/sh\necho "$0 $*" >> "$FAKE_STATE/argv.log"\necho 1000\n'


FAKE_CAT = r'''#!/bin/sh
case "$1" in
  /proc/*/cgroup) echo "0::/user.slice/session.scope" ;;
  */cgroup.procs)
    if [ "$(%(cat)s "$FAKE_STATE/stop_mode" 2>/dev/null)" = failed-illisible ]; then
      echo "cat: $1: Permission denied" >&2; exit 1
    fi
    exec %(cat)s "$@" ;;
  *) exec %(cat)s "$@" ;;
esac
''' % {"cat": REAL_CAT}


class RestartLeaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-502-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        home = os.path.join(self.tmp, "home")
        bin_dir = os.path.join(self.tmp, "bin")
        venv_bin = os.path.join(home, ".local", "share", "ameesh", "venv", "bin")
        conf = os.path.join(home, ".config", "ameesh")
        self.state = os.path.join(self.tmp, "state")
        for path in (bin_dir, venv_bin, conf, self.state):
            os.makedirs(path)
        os.symlink(sys.executable, os.path.join(bin_dir, "python3"))
        with open(os.path.join(conf, "bascule.env"), "w", encoding="utf-8") as fh:
            fh.write("VM=vm.invalid\n")
        with open(os.path.join(conf, "config.json"), "w", encoding="utf-8") as fh:
            fh.write('{"dsn": "postgresql://ameesh:%s@mesh.invalid/ameesh"}\n' % PASSWORD)
        for path, text in ((os.path.join(bin_dir, "systemctl"), FAKE_SYSTEMCTL),
                           # Les faux services sont dans un terminal indépendant.
                           # #6536/N1 : `failed-illisible`, cgroup.procs illisible.
                           (os.path.join(bin_dir, "cat"), FAKE_CAT),
                           (os.path.join(bin_dir, "sleep"), "#!/bin/sh\nexit 0\n"),
                           (os.path.join(bin_dir, "ssh"), FAKE_SSH),
                           (os.path.join(bin_dir, "psql"), FAKE_LOGGED_CLOCK),
                           (os.path.join(venv_bin, "python"), FAKE_LOGGED_CLOCK),
                           (os.path.join(venv_bin, "ameesh"), FAKE_AMEESH)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(path, 0o755)
        self.env = dict(os.environ, HOME=home, FAKE_STATE=self.state,
                        PATH=bin_dir + os.pathsep + os.environ["PATH"])
        self.env.pop("UNITES_RESTE", None)

    def restart(self, scenario):
        with open(os.path.join(self.state, "scenario"), "w", encoding="utf-8") as fh:
            fh.write(scenario)
        return subprocess.run(["bash", SCRIPT, "redemarrer"], env=self.env,
                              capture_output=True, text=True, timeout=300)

    def execstart(self, argv):
        with open(os.path.join(self.state, "execstart"), "w", encoding="utf-8") as fh:
            fh.write(argv)

    def ops(self):
        """Opérations systemctl observées, dans l'ordre : `stop`,
        `show ActiveState`, `show MainPID`, `show ExecStart`, `start`,
        `is-active`, `restart` (unité locale ou distante)."""
        path = os.path.join(self.state, "ops.log")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [tuple(ligne.split()) for ligne in fh.read().splitlines()]

    def op_position(self, nom, after=-1):
        """Rang de la première opération `nom` sur l'unité de dev9, None si
        elle n'a pas eu lieu."""
        for rang, ligne in enumerate(self.ops()):
            if rang <= after:
                continue
            if not any("dev9" in champ for champ in ligne):
                continue
            etiquette = " ".join(ligne[:-1]) if ligne[0] == "show" else ligne[0]
            if etiquette == nom:
                return rang
        return None

    def clear_ops(self):
        for nom in ("restarted", "unit", "ops.log", "drained", "stop_mode"):
            chemin = os.path.join(self.state, nom)
            if os.path.exists(chemin):
                os.remove(chemin)

    def test_le_redemarrage_passe_par_un_arret_prouve(self):
        """#1152 : jamais `restart` — `stop` (SIGTERM : drainage), preuve du
        point sûr (ActiveState=inactive ET MainPID=0), puis `start`. Un tour
        parti entre la lecture du statut et le stop est drainé : l'unité était
        vivante au stop (la course que la lecture de statut ne ferme pas)."""
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dev9 : redémarré", proc.stdout)
        stop = self.op_position("stop")
        actif = self.op_position("show ActiveState", after=stop)
        pid = self.op_position("show MainPID")
        start = self.op_position("start")
        self.assertIsNotNone(stop, "l'unité est arrêtée avant tout démarrage")
        self.assertIsNotNone(actif, "l'état est relu pour la preuve")
        self.assertIsNotNone(pid, "le PID principal est relu pour la preuve")
        self.assertIsNotNone(start, "l'unité est démarrée après la preuve")
        self.assertLess(stop, actif, "la preuve vient après l'arrêt")
        self.assertLess(actif, start, "le démarrage vient après la preuve")
        self.assertLess(pid, start, "le PID nul est prouvé avant le démarrage")
        self.assertIsNone(self.op_position("restart"),
                          "restart ne prouve pas le point sûr : interdit")
        with open(os.path.join(self.state, "drained"), encoding="utf-8") as fh:
            self.assertIn("pid=1234", fh.read(),
                          "l'unité était vivante au stop : le tour est drainé, pas tué")

    def test_arret_non_prouve_aucun_demarrage(self):
        """#1152 : point sûr non prouvé (unité encore active, MainPID restant,
        état `failed` — drainage non abouti, ou stop en échec) : l'unité n'est
        PAS démarrée, le déploiement échoue en la nommant."""
        # #6536/N1 : `failed-illisible`, une lecture en échec du cgroup ne
        # prouve pas qu'il est vide.
        for mode in ("still-active", "pid-linger", "failed", "failed-illisible",
                     "stop-fails"):
            with self.subTest(mode=mode):
                self.clear_ops()
                with open(os.path.join(self.state, "stop_mode"), "w",
                          encoding="utf-8") as fh:
                    fh.write(mode + "\n")
                proc = self.restart("lease")
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertIsNone(self.op_position("start"),
                                  "aucun démarrage sans point sûr prouvé")
                self.assertIsNone(self.op_position("reset-failed"),
                                  "a new stop failure must not be cleared")
                self.assertFalse(os.path.exists(os.path.join(self.state, "restarted")))
                self.assertNotIn("dev9 : redémarré", proc.stdout)
                attendu = ("l'arrêt échoue" if mode == "stop-fails"
                           else "arrêt non prouvé")
                self.assertIn(attendu, proc.stderr)

    def test_preexisting_failed_unit_is_reset_before_proven_stop(self):
        with open(os.path.join(self.state, "unit"), "w", encoding="utf-8") as fh:
            fh.write("failed 0\n")
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        before = self.op_position("show ActiveState")
        reset = self.op_position("reset-failed")
        stop = self.op_position("stop")
        self.assertIsNotNone(reset, "the old failure is explicitly cleared")
        self.assertLess(before, reset)
        self.assertLess(reset, stop, "a new stop failure must remain visible")
        self.assertLess(stop, self.op_position("show ActiveState", after=stop))
        start = self.op_position("start")
        self.assertLess(self.op_position("show ActiveState", after=stop), start)
        self.assertLess(self.op_position("show MainPID", after=stop), start)
        self.assertIn("dev9 : redémarré", proc.stdout)

    def test_active_unit_is_not_reset_failed(self):
        """#2288 : reset-failed n'est appelé que pour une unité `failed` ; une
        unité active (cas courant d'un redémarrage) n'est jamais réinitialisée,
        sans quoi un échec survenu pendant le drainage serait effacé."""
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsNone(self.op_position("reset-failed"),
                          "une unité active ne passe pas par reset-failed")
        self.assertIsNotNone(self.op_position("start"))

    def test_preexisting_failure_does_not_bypass_stop_proof(self):
        for mode in ("failed", "pid-linger", "stop-fails", "reset-fails", "reset-no-effect"):
            with self.subTest(mode=mode):
                self.clear_ops()
                with open(os.path.join(self.state, "unit"), "w", encoding="utf-8") as fh:
                    fh.write("failed 0\n")
                with open(os.path.join(self.state, "stop_mode"), "w", encoding="utf-8") as fh:
                    fh.write(mode + "\n")
                proc = self.restart("lease")
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                reset = self.op_position("reset-failed")
                self.assertIsNotNone(reset)
                self.assertIsNone(self.op_position("start"))
                self.assertFalse(os.path.exists(os.path.join(self.state, "restarted")))
                if mode == "reset-fails":
                    self.assertIsNone(self.op_position("stop"))
                else:
                    self.assertLess(reset, self.op_position("stop"))

    def test_statut_running_a_chaque_lecture_ne_bloque_pas(self):
        """#1152/R1 (starvation de l'incident impl07) : un statut `running` à
        chaque lecture n'attend plus une fenêtre « idle » — l'unité est
        arrêtée (SIGTERM, drainage borné), le point sûr est prouvé, puis elle
        est démarrée. Aucune expiration « toujours en tour »."""
        with open(os.path.join(self.state, "statut_force"), "w",
                  encoding="utf-8") as fh:
            fh.write("running\n")
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dev9 : redémarré (était running)", proc.stdout)
        self.assertNotIn("toujours en tour", proc.stderr)
        stop = self.op_position("stop")
        actif = self.op_position("show ActiveState", after=stop)
        pid = self.op_position("show MainPID")
        start = self.op_position("start")
        for nom, rang in (("stop", stop), ("show ActiveState", actif),
                          ("show MainPID", pid), ("start", start)):
            self.assertIsNotNone(rang, nom)
        self.assertLess(stop, actif)
        self.assertLess(actif, start)
        self.assertLess(pid, start)
        self.assertIsNone(self.op_position("restart"),
                          "restart ne prouve pas le point sûr : interdit")

    def test_runner_id_is_read_as_argparse_reads_it(self):
        # the equals form, the last of repeated options, an abbreviation: the
        # lease held before is recognised, so a runner that does not take it
        # again fails the restart instead of passing with a WARNING
        for argv in ("/x run --agents dev9 --runner-id=runner-dev9@host",
                     "/x run --agents dev9 --runner-id other@x --runner-id runner-dev9@host",
                     "/x run --agents dev9 --runner runner-dev9@host"):
            with self.subTest(argv=argv):
                restarted = os.path.join(self.state, "restarted")
                if os.path.exists(restarted):
                    os.remove(restarted)
                self.execstart(argv)
                proc = self.restart("no-lease")
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertIn("did not take its lease again", proc.stderr)

    def test_unreadable_execstart_stops_before_any_restart(self):
        self.execstart("-")
        proc = self.restart("lease")
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.state, "restarted")))

    def test_unreadable_active_state_is_named_and_stops_before_any_restart(self):
        """#2288 : la lecture initiale d'ActiveState qui échoue est nommée (au
        lieu d'un `return 1` silencieux) et n'arrête ni ne démarre rien."""
        with open(os.path.join(self.state, "active_state_unreadable"), "w",
                  encoding="utf-8"):
            pass
        proc = self.restart("lease")
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("dev9", proc.stderr)
        self.assertIn("ActiveState", proc.stderr)
        self.assertIsNone(self.op_position("reset-failed"))
        self.assertIsNone(self.op_position("stop"))
        self.assertIsNone(self.op_position("start"))
        self.assertFalse(os.path.exists(os.path.join(self.state, "restarted")))

    def test_no_password_on_a_command_line(self):
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(os.path.join(self.state, "argv.log"), encoding="utf-8") as fh:
            log = fh.read()
        self.assertIn("dev9", log)
        self.assertNotIn(PASSWORD, log)

    def test_runner_that_takes_its_lease_again_passes(self):
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dev9 : redémarré", proc.stdout)

    def test_transient_empty_read_is_absorbed(self):
        """#4358 : deux lectures `show --json` vides puis une valide."""
        with open(os.path.join(self.state, "vide"), "w", encoding="utf-8") as fh:
            fh.write("2")
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("JSONDecodeError", proc.stderr)
        self.assertIn("dev9 : redémarré", proc.stdout)

    def test_unreadable_registry_leaves_the_unit_with_a_warning(self):
        """#4358 : toujours vide, l'unité est laissée en l'état (non concluant),
        jamais un arrêt du script par JSONDecodeError."""
        with open(os.path.join(self.state, "vide"), "w", encoding="utf-8") as fh:
            fh.write("toujours")
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("JSONDecodeError", proc.stderr)
        self.assertIn("WARNING dev9: registre illisible (lecture vide)", proc.stdout)
        self.assertIsNone(self.op_position("stop"))
        self.assertIsNone(self.op_position("start"))

    def test_empty_lease_read_after_valid_status_is_non_conclusive(self):
        with open(os.path.join(self.state, "vide-apres-statut"), "w", encoding="utf-8") as fh:
            fh.write("toujours")
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("JSONDecodeError", proc.stderr)
        # poste.sh : « bail illisible » ; vm.sh (sous-classe) : « registre … illisible ».
        self.assertRegex(proc.stdout, r"WARNING dev9: (bail|registre) .*illisible")
        self.assertIn("non concluant", proc.stdout)
        self.assertIsNone(self.op_position("stop"))
        self.assertIsNone(self.op_position("start"))

    def test_persona_without_a_lease_before_is_not_checked(self):
        proc = self.restart("not-held")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dev9 : redémarré", proc.stdout)
        self.assertIn("no lease before the restart", proc.stdout)

    def test_persona_en_pause_budget_sans_reprise_de_bail_ne_fait_pas_echouer(self):
        """#7717 : une pause budget lisible au registre interdit tout tour.

        Le bail de l'époque 7 n'est pas repris après le redémarrage ; sans
        l'exemption, l'étape échouait sur ce seul agent et bloquait la release
        en staging (avatar-essai, 1.59.1). L'unité est bien redémarrée.
        """
        proc = self.restart("paused-budget")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNotNone(self.op_position("start"))
        self.assertIn("dev9 : redémarré (était blocked) — non vérifiée :"
                      " pause budget", proc.stdout)
        self.assertIn("WARNING: 1 persona(s) non vérifiée(s) : pause budget",
                      proc.stdout)
        self.assertNotIn("did not take its lease", proc.stderr)
        self.assertNotIn("bail non repris", proc.stderr)

    def test_pause_budget_sans_le_champ_est_lue_au_prefixe(self):
        """#7717 : un CLI antérieur au champ `paused_on_budget` (retour
        arrière) écrit `blocked` + `budget : …` ; même exemption, sans échec."""
        proc = self.restart("paused-budget-sans-champ")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("non vérifiée : pause budget", proc.stdout)
        self.assertNotIn("did not take its lease", proc.stderr)
        self.assertNotIn("bail non repris", proc.stderr)

    def test_persona_en_pause_operateur_sans_reprise_de_bail_ne_fait_pas_echouer(self):
        """#7717 : même règle pour une pause opérateur déclarée — aucun tour,
        donc aucun bail à reprendre ; l'unité est redémarrée sur le code neuf."""
        proc = self.restart("paused-operator")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNotNone(self.op_position("start"))
        self.assertIn("dev9 : redémarré (était idle) — non vérifiée :"
                      " pause opérateur", proc.stdout)
        self.assertIn("WARNING: 1 persona(s) non vérifiée(s) : pause opérateur",
                      proc.stdout)
        self.assertNotIn("did not take its lease", proc.stderr)

    def test_persona_en_sommeil_automatique_ne_rend_pas_l_hote_non_verifie(self):
        """#9573 : le sommeil automatique du découpage (#3256 §2.3) est un
        état sain — l'unité est redémarrée et l'hôte n'est pas dit non vérifié.
        Seule une vraie pause opérateur le reste (#7717)."""
        proc = self.restart("paused-sleep")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNotNone(self.op_position("start"))
        self.assertIn("dev9 : redémarré (était idle) — sommeil automatique"
                      " (feuille de route épuisée), aucun tour à reprendre",
                      proc.stdout)
        self.assertNotIn("non vérifiée", proc.stdout)
        self.assertNotIn("pause opérateur", proc.stdout)
        self.assertNotIn("did not take its lease", proc.stderr)

    def test_persona_stopped_with_an_active_unit_is_reloaded_not_reactivated(self):
        # #1131/#1633 : la persona arrêtée par le propriétaire n'est pas
        # réactivée (aucun bail exigé, aucun tour), mais son unité encore
        # active recharge le nouveau code — sinon une reprise ultérieure
        # repartait sur l'ancienne version.
        proc = self.restart("stopped")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(os.path.join(self.state, "argv.log"), encoding="utf-8") as fh:
            log = fh.read()
        self.assertIn("restart ameesh-runner", log)
        self.assertIn("dev9 : arrêté dans le registre", proc.stdout)
        self.assertIn("nouveau code", proc.stdout)
        self.assertNotIn("no lease before the restart", proc.stdout)
        self.assertNotIn("dev9 : redémarré (était", proc.stdout)

    def test_persona_stopped_with_an_inactive_unit_is_not_started(self):
        # #1633 : une unité déjà arrêtée n'est pas relancée — elle chargera le
        # nouveau code à son démarrage.
        with open(os.path.join(self.state, "unit-inactive"), "w", encoding="utf-8"):
            pass
        proc = self.restart("stopped")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(os.path.join(self.state, "argv.log"), encoding="utf-8") as fh:
            log = fh.read()
        self.assertNotIn("restart ameesh-runner", log)
        self.assertIn("déjà arrêtée", proc.stdout)

    def test_active_unit_without_its_lease_fails_the_restart(self):
        for scenario in ("no-lease", "stale-lease", "other-owner", "expired"):
            with self.subTest(scenario=scenario):
                restarted = os.path.join(self.state, "restarted")
                if os.path.exists(restarted):   # a failed subtest leaves it behind
                    os.remove(restarted)
                proc = self.restart(scenario)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertIn("dev9", proc.stderr)
                self.assertIn("retour", proc.stderr)
                self.assertNotIn("dev9 : redémarré", proc.stdout)

    def test_failed_sans_processus_est_un_arret_prouve(self):
        """#6528/#6537 : un stop qui finit `failed` (SIGKILL, délai d'arrêt) sans
        processus restant dans le cgroup prouve le point sûr (poste.sh et vm.sh) : l'échec est
        effacé APRÈS l'arrêt, puis l'unité démarre — pas d'échec d'hôte."""
        with open(os.path.join(self.state, "stop_mode"), "w", encoding="utf-8") as fh:
            fh.write("failed-vide\n")
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        stop = self.op_position("stop")
        cgroup = self.op_position("show ControlGroup", after=stop)
        reset = self.op_position("reset-failed")
        self.assertLess(stop, cgroup)
        self.assertLess(cgroup, reset)
        self.assertLess(reset, self.op_position("start"))
        self.assertIn("aucun processus restant — arrêt prouvé", proc.stdout)
        self.assertIn("dev9 : redémarré", proc.stdout)

    def forcer(self, mode, **bornes):
        with open(os.path.join(self.state, "stop_mode"), "w", encoding="utf-8") as fh:
            fh.write(mode + "\n")
        env = dict(self.env, **dict(dict(ARRET_BORNE="1", ARRET_FORCE_BORNE="2"), **bornes))
        with open(os.path.join(self.state, "scenario"), "w", encoding="utf-8") as fh:
            fh.write("lease")
        debut = time.monotonic()
        proc = subprocess.run(["bash", SCRIPT, "redemarrer"], env=env,
                              capture_output=True, text=True, timeout=300)
        return proc, time.monotonic() - debut

    def test_tour_long_borne_puis_second_sigterm(self):
        """#6537 : un tour plus long que ARRET_BORNE ne retient pas le poste
        TimeoutStopSec (35 min) : le client stop est borné, puis le second
        SIGTERM au processus principal arrête le tour ; l'arrêt est prouvé et
        l'unité démarre, sans SIGKILL."""
        proc, duree = self.forcer("stop-hangs")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertLess(duree, 30, "le stop n'est pas borné")
        stop = self.op_position("stop")
        kill = self.op_position("kill-main", after=stop)
        self.assertIsNotNone(kill, proc.stdout + proc.stderr)
        self.assertIsNone(self.op_position("kill-all"))
        self.assertLess(kill, self.op_position("start"))
        self.assertIn("second SIGTERM", proc.stderr)
        self.assertIn("dev9 : redémarré", proc.stdout)

    def test_sigterm_ignore_sigkill_puis_failed_a_cgroup_vide(self):
        """#6537 : un runner qui ne sort pas au second SIGTERM reçoit SIGKILL
        au groupe ; `failed` à cgroup vide prouve alors l'arrêt (pas d'échec
        d'hôte), l'échec est effacé avant le démarrage."""
        proc, duree = self.forcer("sigterm-ignored")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertLess(duree, 30, "l'arrêt forcé n'est pas borné")
        main = self.op_position("kill-main")
        tout = self.op_position("kill-all", after=main)
        self.assertIsNotNone(tout, proc.stdout + proc.stderr)
        cgroup = self.op_position("show ControlGroup", after=tout)
        reset = self.op_position("reset-failed", after=tout)
        self.assertLess(cgroup, reset)
        self.assertLess(reset, self.op_position("start"))
        self.assertIn("aucun processus restant — arrêt prouvé", proc.stdout)

    def test_phases_forcees_comptees_au_budget(self):
        """#6536/N2 : le temps du second SIGTERM (2 s ici) est décompté du
        budget de l'étape, pas seulement l'attente bornée du stop (1 s) :
        budget 3 s épuisé, et non 2 s restantes."""
        proc, _ = self.forcer("stop-hangs-lent", ARRET_BUDGET="3", ARRET_FORCE_BORNE="5")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNotNone(self.op_position("kill-main"), proc.stdout + proc.stderr)
        self.assertIn("budget d'arrêt restant 0 s", proc.stdout)

    def test_tour_qui_finit_dans_la_borne_annoncee_n_est_pas_coupe(self):
        """#8513 : un stop lent (1,5 s au banc) qui finit dans la borne annoncée
        (1800 s) n'est pas coupé par un second SIGTERM ; l'arrêt est prouvé et
        l'unité redémarre."""
        with open(os.path.join(self.state, "stop_mode"), "w", encoding="utf-8") as fh:
            fh.write("stop-finit-lentement\n")
        proc = self.restart("lease")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("au plus 1800 s", proc.stdout)
        self.assertIsNone(self.op_position("kill-main"))
        self.assertIsNone(self.op_position("kill-all"))
        self.assertIsNotNone(self.op_position("start"))
        self.assertIn("dev9 : redémarré", proc.stdout)
        self.assertIn("budget d'arrêt sans plafond", proc.stdout)

    def test_bornes_invalides_refusees(self):
        """#6537 : une borne non numérique est refusée avant toute opération."""
        env = dict(self.env, ARRET_BORNE="5m")
        proc = subprocess.run(["bash", SCRIPT, "redemarrer"], env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("ARRET_BORNE invalide", proc.stderr)
        self.assertEqual(self.ops(), [])


class VmRestartLeaseTest(RestartLeaseTest):
    def setUp(self):
        super().setUp()
        conf = os.path.join(self.env["HOME"], ".config", "ameesh", "bascule.env")
        with open(conf, "a", encoding="utf-8") as fh:
            fh.write("PERSONAS_VM=dev9\n")

    def restart(self, scenario):
        with open(os.path.join(self.state, "scenario"), "w", encoding="utf-8") as fh:
            fh.write(scenario)
        return subprocess.run(["bash", os.path.join(os.path.dirname(SCRIPT), "vm.sh"),
                               "redemarrer"], env=self.env, capture_output=True, text=True,
                              timeout=300)

    @unittest.skip("#6537 : faux ssh sans stop long ni kill ; vm.sh couvert par test_503")
    def test_tour_long_borne_puis_second_sigterm(self):
        pass

    @unittest.skip("#8513 : vm.sh couvert par le banc des hôtes test_503")
    def test_tour_qui_finit_dans_la_borne_annoncee_n_est_pas_coupe(self):
        pass

    @unittest.skip("#6537 : faux ssh sans stop long ni kill ; vm.sh couvert par test_503")
    def test_sigterm_ignore_sigkill_puis_failed_a_cgroup_vide(self):
        pass

    @unittest.skip("#6536 : faux ssh sans stop long ni kill ; vm.sh couvert par test_503")
    def test_phases_forcees_comptees_au_budget(self):
        pass

if __name__ == "__main__":
    unittest.main()
