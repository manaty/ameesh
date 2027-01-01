"""#11660 (part agent de #11530) : le relevé de l'exécuteur nomme les porteurs
de la clé DeepSeek de son hôte — processus et unités systemd utilisateur —
sans jamais la valeur, un hachage, un argv ou une configuration bruts ;
`budget_drift` nomme ceux hors de l'unité d'un exécuteur."""

import hashlib
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation, resources

from tests.test_10370_budget_drift_hours import NOW, diffuse_scenario

KEY = "sk-0123456789abcdef0123456789abcdef"
RUNNER_CG = ("0::/user.slice/user-1001.slice/user@1001.service/ameesh.slice/"
             "ameesh-agents.slice/ameesh-runner-agent@impl.service\n")
BOOT = 1_700_000_000.0


def write(path, data, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as fh:
        fh.write(data)


def proc(root, pid, *, env, argv, cgroup, comm="python3", ppid=1, ticks=12_300):
    base = os.path.join(root, str(pid))
    write(os.path.join(base, "environ"),
          b"\0".join(e.encode() for e in env) + b"\0", "wb")
    write(os.path.join(base, "cmdline"),
          b"\0".join(a.encode() for a in argv) + b"\0", "wb")
    write(os.path.join(base, "cgroup"), cgroup)
    write(os.path.join(base, "comm"), comm + "\n")
    fields = ["S", str(ppid)] + ["0"] * 17 + [str(ticks)] + ["0"] * 10
    write(os.path.join(base, "stat"), "%d (%s) %s\n" % (pid, comm, " ".join(fields)))


class Fixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = os.path.join(self.tmp.name, "proc")
        self.units = os.path.join(self.tmp.name, "units")
        os.makedirs(self.units)
        write(os.path.join(self.proc, "stat"), "cpu 0\nbtime %d\n" % BOOT)
        # l'exécuteur : porte la clé, dans son unité
        proc(self.proc, 100, env=["PATH=/bin", "DEEPSEEK_API_KEY=" + KEY],
             argv=["python3", "-m", "ameesh", "run"], cgroup=RUNNER_CG)
        # un consommateur hors grand livre : argv porteur de secrets
        proc(self.proc, 200, env=["DEEPSEEK_API_KEY_A=" + KEY],
             argv=["/usr/bin/python3", "replay.py", "--api-key", KEY,
                   "TOKEN=hunter2secret", "https://bob:pw123@example.org/x", KEY + "-suffix"],
             cgroup="0::/user.slice/user-1001.slice/session-4.scope\n",
             comm="replay.py", ppid=42)
        # clé vide, variable voisine : pas un porteur
        proc(self.proc, 300, env=["DEEPSEEK_API_KEY=", "DEEPSEEK_BASE_URL=https://x"],
             argv=["sleep", "10"], cgroup="0::/x.scope\n")
        # un autre utilisateur : environnement illisible
        write(os.path.join(self.proc, "400", "cmdline"), "x\0")
        os.makedirs(os.path.join(self.proc, "400", "environ"))
        # unités : une minuterie et son service par EnvironmentFile, un
        # Environment= dans un fragment, un service sans clé
        write(os.path.join(self.tmp.name, "env", "dsk.env"),
              "# clé\nexport DEEPSEEK_API_KEY='%s'\n" % KEY)
        write(os.path.join(self.units, "bilan.service"),
              "[Service]\nEnvironmentFile=-%s\nExecStart=/bin/true\n"
              % os.path.join(self.tmp.name, "env", "dsk.env"))
        write(os.path.join(self.units, "bilan.timer"), "[Timer]\nOnCalendar=hourly\n")
        write(os.path.join(self.units, "autre.service.d", "cle.conf"),
              '[Service]\nEnvironment="A=1" DEEPSEEK_API_KEY=%s\n' % KEY)
        write(os.path.join(self.units, "autre.service"), "[Service]\nExecStart=/bin/true\n")
        write(os.path.join(self.units, "propre.service"),
              "[Service]\nEnvironment=DEEPSEEK_BASE_URL=https://x\n")

    def scan(self):
        return resources.key_consumers(now=NOW, proc_root=self.proc,
                                       unit_dirs=[self.units])


class KeyConsumersTest(Fixture):

    def test_processus_porteurs(self):
        found = self.scan()["providers"]["deepseek"]
        by_pid = {p["pid"]: p for p in found["processes"]}
        self.assertEqual(sorted(by_pid), [100, 200])
        self.assertTrue(by_pid[100]["runner"])
        self.assertEqual(by_pid[100]["unit"], "ameesh-runner-agent@impl.service")
        other = by_pid[200]
        self.assertFalse(other["runner"])
        self.assertEqual(other["unit"], "session-4.scope")
        self.assertEqual(other["ppid"], 42)
        self.assertEqual(other["comm"], "replay.py")
        self.assertEqual(other["vars"], ["DEEPSEEK_API_KEY_A"])
        self.assertAlmostEqual(other["started_ts"],
                               BOOT + 12_300 / os.sysconf("SC_CLK_TCK"), places=2)
        self.assertEqual(self.scan()["unreadable"], 1)

    def test_commande_reduite_au_script(self):
        found = self.scan()["providers"]["deepseek"]
        [other] = [p for p in found["processes"] if p["pid"] == 200]
        self.assertEqual(other["command"], "python3 replay.py")

    def test_aucun_argument_publie(self):
        # revue B de cx2 (31ad932f) : une URL à requête, un secret positionnel
        # court ne se reconnaissent pas — aucun argument n'est publié
        cases = {
            ("curl", "https://api.example.org/v1?token=hunter2"): "curl",
            ("/opt/bin/client", "hunter2"): "client",
            ("python3", "-c", "import os; k='hunter2'"): "python3",
            ("python3", "-m", "ameesh", "run", "hunter2"): "python3 -m ameesh",
            ("python3", "-m", "x;hunter2"): "python3",
            ("node", "--key", "hunter2", "/srv/app/main.mjs", "hunter2"): "node main.mjs",
            ("bash", "-c", "curl -H 'Authorization: hunter2' x"): "bash",
            ("sk-hunter2",): "?",
            ("a b/hunter2 c",): "?",
            (): "?",
        }
        for argv, expected in cases.items():
            with self.subTest(argv=argv):
                got = resources.mask_command(list(argv), ["sk-hunter2"])
                self.assertEqual(got, expected)
                self.assertNotIn("hunter2", got.replace("hunter2.py", ""))

    def test_unites_et_minuteries(self):
        units = self.scan()["providers"]["deepseek"]["units"]
        self.assertEqual([(u["unit"], u["via"].split(":")[0], u["timers"]) for u in units],
                         [("autre.service", "Environment", []),
                          ("bilan.service", "EnvironmentFile", ["bilan.timer"])])
        self.assertTrue(units[0]["path"].endswith("autre.service.d/cle.conf"))

    def test_jamais_la_valeur_ni_un_hachage(self):
        text = json.dumps(self.scan())
        for secret in (KEY, KEY[3:], "hunter2secret", "pw123"):
            self.assertNotIn(secret, text)
        for digest in (hashlib.sha256(KEY.encode()).hexdigest(),
                       hashlib.md5(KEY.encode()).hexdigest()):
            self.assertNotIn(digest[:12], text)

    def test_proc_absent(self):
        out = resources.key_consumers(now=NOW, proc_root=os.path.join(self.tmp.name, "x"),
                                      unit_dirs=[])
        self.assertEqual(out["providers"]["deepseek"]["processes"], [])

    def test_lecture_espacee(self):
        scanner = resources.KeyScanner(interval=600)
        kw = {"proc_root": self.proc, "unit_dirs": [self.units]}
        self.assertIsNotNone(scanner.read(NOW, **kw))
        self.assertIsNone(scanner.read(NOW + 300, **kw))
        self.assertIsNotNone(scanner.read(NOW + 600, **kw))

    def test_executable_seul_sans_options(self):
        self.assertEqual(resources.mask_command(
            ["claude", "--dangerously-skip-permissions", "/home/a/work/dev4-11660"]),
            "claude")


class DriftNamesHoldersTest(Fixture):

    def drift(self, scans):
        rows, costs = diffuse_scenario()

        def spent_between(lo, hi, *, harnesses):
            return sum(usd for ts, usd in costs if lo < ts <= hi)
        store = SimpleNamespace(
            operations=SimpleNamespace(balances=mock.Mock(return_value=rows)),
            turn_costs=SimpleNamespace(spent_between=spent_between),
            hosts=SimpleNamespace(key_consumers=mock.Mock(return_value=scans)))
        with mock.patch("ameesh.storage.of", return_value=store):
            return exploitation._budget_drift(object(), NOW, paid=("deepseek",))

    def test_nomme_les_porteurs_hors_executeur(self):
        scan = dict(self.scan(), host="ameesh-agents-3", sampled_ts=NOW)
        [alert] = self.drift([scan])
        kinds = [(h["kind"], h.get("pid") or h.get("unit")) for h in alert["key_holders"]]
        self.assertEqual(kinds, [("process", 200), ("unit", "autre.service"),
                                 ("unit", "bilan.service")])
        self.assertIn("key holders outside the runner units: ameesh-agents-3 pid 200 "
                      "python3 replay.py (session-4.scope", alert["detail"])
        self.assertIn("timer bilan.timer", alert["detail"])
        self.assertNotIn(KEY, json.dumps(alert))

    def test_sans_lecture_inchange(self):
        [alert] = self.drift([])
        self.assertNotIn("key_holders", alert)
        self.assertNotIn("key holders", alert["detail"])


if __name__ == "__main__":
    unittest.main()
