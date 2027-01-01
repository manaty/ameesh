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
        self.aliases = resources.KeyAliases(None, now=NOW)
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
        write(os.path.join(self.units, "ameesh-veille.service"),
              "[Service]\nEnvironmentFile=-%s\nExecStart=/bin/true\n"
              % os.path.join(self.tmp.name, "env", "dsk.env"))
        write(os.path.join(self.units, "ameesh-veille.timer"), "[Timer]\nOnCalendar=hourly\n")
        write(os.path.join(self.units, "ameesh-notify.service.d", "cle.conf"),
              '[Service]\nEnvironment="A=1" DEEPSEEK_API_KEY=%s\n' % KEY)
        write(os.path.join(self.units, "ameesh-notify.service"), "[Service]\nExecStart=/bin/true\n")
        write(os.path.join(self.units, "propre.service"),
              "[Service]\nEnvironment=DEEPSEEK_BASE_URL=https://x\n")

    def scan(self, **kw):
        kw.setdefault("aliases", self.aliases)
        kw.setdefault("runner_agents", {"impl"})
        return resources.key_consumers(now=NOW, proc_root=self.proc,
                                       unit_dirs=[self.units], **kw)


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
        self.assertEqual(other["comm"], "other")  # nom choisi par l'appelant
        self.assertEqual(other["vars"], ["DEEPSEEK_API_KEY_A"])
        self.assertAlmostEqual(other["started_ts"],
                               BOOT + 12_300 / os.sysconf("SC_CLK_TCK"), places=2)
        self.assertEqual(self.scan()["unreadable"], 1)

    def test_commande_reduite_a_l_executable(self):
        found = self.scan()["providers"]["deepseek"]
        by_pid = {p["pid"]: p for p in found["processes"]}
        self.assertEqual(by_pid[200]["command"], "python3")
        self.assertEqual(by_pid[100]["comm"], "python3")

    def test_executable_reel_prefere_a_argv0(self):
        os.symlink("/usr/bin/node", os.path.join(self.proc, "200", "exe"))
        found = self.scan()["providers"]["deepseek"]
        [other] = [p for p in found["processes"] if p["pid"] == 200]
        self.assertEqual(other["command"], "node")

    def test_aucun_argument_publie(self):
        # revue B de cx2 (31ad932f) : une URL à requête, un secret positionnel
        # court ne se reconnaissent pas — aucun argument n'est publié
        # puis (a5023ec1) : ni script ni module, un nom hors liste → other
        cases = {
            ("curl", "https://api.example.org/v1?token=hunter2"): "curl",
            ("/opt/bin/client", "hunter2"): "other",
            ("python3", "-c", "import os; k='hunter2'"): "python3",
            ("python3", "-c", "pass", "hunter2.py"): "python3",
            ("python3", "-m", "hunter2"): "python3",
            ("/usr/bin/python3.12", "-m", "ameesh", "run", "hunter2"): "python3.12",
            ("node", "--key", "hunter2", "/srv/app/hunter2.mjs"): "node",
            ("bash", "-c", "curl -H 'Authorization: hunter2' x"): "bash",
            ("hunter2",): "other",
            ("python3sk-hunter2",): "other",
            ("sk-hunter2",): "other",
            (): "?",
        }
        for argv, expected in cases.items():
            with self.subTest(argv=argv):
                got = resources.mask_command(list(argv), ["sk-hunter2"])
                self.assertEqual(got, expected)
                self.assertNotIn("hunter2", got)
        self.assertEqual(resources.allowed_command("sk-hunter2", ["sk-hunter2"]), "other")
        self.assertEqual(resources.allowed_command("replay.py"), "other")
        self.assertIsNone(resources.allowed_command(""))

    def test_unites_et_minuteries(self):
        units = self.scan()["providers"]["deepseek"]["units"]
        self.assertEqual([(u["unit"], u["via"].split(":")[0], u["timers"]) for u in units],
                         [("ameesh-notify.service", "Environment", []),
                          ("ameesh-veille.service", "EnvironmentFile", ["ameesh-veille.timer"])])
        self.assertEqual([u["in"] for u in units], ["drop-in", "unit"])
        self.assertEqual(units[1]["via"], "EnvironmentFile:file-1")
        self.assertNotIn("path", units[0])

    def test_environmentfile_aux_specificateurs(self):
        # revue B de mty-amh-impl-06 (31ad932f) : les unités déployées lisent
        # EnvironmentFile=-%h/.config/ameesh/env ; un spécificateur inconnu
        # ne se devine pas ; deux lignes qui portent la clé : une entrée
        home = os.path.join(self.tmp.name, "home")
        write(os.path.join(home, ".config", "ameesh", "env"), "DEEPSEEK_API_KEY=%s\n" % KEY)
        write(os.path.join(self.units, "ameesh-carte.service"),
              "[Service]\nEnvironmentFile=-%h/.config/ameesh/env\n"
              "EnvironmentFile=-%h/.config/ameesh/env\n")
        write(os.path.join(self.units, "ameesh-carte.service.d", "x.conf"),
              "[Service]\nEnvironmentFile=-%E/ameesh/env\n")
        write(os.path.join(self.units, "inconnu.service"),
              "[Service]\nEnvironmentFile=-%Z/env\n")
        with mock.patch.dict(os.environ, {"HOME": home}):
            os.environ.pop("XDG_CONFIG_HOME", None)
            units = self.scan()["providers"]["deepseek"]["units"]
        carte = [u["via"] for u in units if u["unit"] == "ameesh-carte.service"]
        self.assertEqual(carte, ["EnvironmentFile:ameesh-env"])
        self.assertNotIn("inconnu.service", [u["unit"] for u in units])

    def test_specificateurs_d_instance(self):
        spec = resources._unit_specifiers("ameesh-runner-agent@impl.service")
        self.assertEqual(resources._expand_specifiers("/e/%i/%p/%n/%%", spec),
                         "/e/impl/ameesh-runner-agent/ameesh-runner-agent@impl.service/%")
        self.assertIsNone(resources._expand_specifiers(
            "/e/%i", resources._unit_specifiers("x@.service")))

    def test_executeur_delegue(self):
        # revue B de mty-amh-impl-06 : sous délégation (L498) l'exécuteur vit
        # dans <unité>/runner et ses tours dans <unité>/turn-<id>
        base = RUNNER_CG.strip()
        for pid, leaf in ((500, "runner"), (501, "turn-7")):
            proc(self.proc, pid, env=["DEEPSEEK_API_KEY=" + KEY],
                 argv=["python3", "-m", "ameesh", "run"], cgroup=base + "/" + leaf + "\n")
        found = {p["pid"]: p for p in self.scan()["providers"]["deepseek"]["processes"]}
        for pid in (500, 501):
            self.assertTrue(found[pid]["runner"])
            self.assertEqual(found[pid]["unit"], "ameesh-runner-agent@impl.service")

    def test_metadonnees_masquees(self):
        # revues B de cx2 et mty-amh-impl-06 (1a9ede0c) : un chemin, une
        # unité, une minuterie, un scope nommés avec la valeur de la clé
        secret = "hunter2short"
        write(os.path.join(self.tmp.name, secret, "env"), "DEEPSEEK_API_KEY=%s\n" % secret)
        write(os.path.join(self.units, "ameesh-x@%s.service" % secret),
              "[Service]\nEnvironmentFile=%s\n" % os.path.join(self.tmp.name, secret, "env"))
        write(os.path.join(self.units, "ameesh-x@%s.timer" % secret), "[Timer]\nOnCalendar=daily\n")
        proc(self.proc, 600, env=["DEEPSEEK_API_KEY=" + KEY],
             argv=["python3"], cgroup="0::/user.slice/run-%s.scope\n" % KEY)
        dumped = json.dumps(self.scan())
        self.assertNotIn(secret, dumped)
        self.assertNotIn(KEY, dumped)

    def test_secret_distinct_de_la_cle(self):
        # revues B de cx2 et mty-amh-impl-06 (004770b7, f0adba26) : un autre
        # secret dans un chemin, un nom d'unité, de minuterie, de scope, un
        # mot alphabétique (ameesh-hunter), une instance d'exécuteur inconnue
        # ou un suffixe de variable : pseudonymes stables, aucun chemin
        other = "hunter"
        write(os.path.join(self.tmp.name, other, "env"), "DEEPSEEK_API_KEY=sk-autre\n")
        write(os.path.join(self.units, "job-%s.service" % other),
              "[Service]\nEnvironmentFile=%s\n" % os.path.join(self.tmp.name, other, "env"))
        write(os.path.join(self.units, "job-%s.timer" % other), "[Timer]\nOnCalendar=daily\n")
        write(os.path.join(self.units, "ameesh-%s.service" % other),
              "[Service]\nEnvironment=DEEPSEEK_API_KEY=sk-autre\n")
        proc(self.proc, 601, env=["DEEPSEEK_API_KEY=" + KEY], argv=["python3"],
             cgroup="0::/user.slice/dsh-subprocess-77-ab12.scope\n")
        proc(self.proc, 602, env=["DEEPSEEK_API_KEY=" + KEY], argv=["python3"],
             cgroup="0::/user.slice/run-%s.scope\n" % other)
        proc(self.proc, 603, env=["DEEPSEEK_API_KEY_%s=%s" % (other.upper(), KEY)],
             argv=["python3"], cgroup="0::/a/ameesh-runner-agent@%s.service\n" % other)
        found = self.scan()
        self.assertNotIn(other, json.dumps(found).lower())
        deepseek = found["providers"]["deepseek"]
        units = {u["unit"]: u for u in deepseek["units"]}
        self.assertTrue({"ameesh-notify.service", "ameesh-veille.service"} <= set(units))
        [job] = [u for u in deepseek["units"] if u["timers"] and u["unit"].startswith("unit-")]
        self.assertRegex(job["unit"], r"^unit-[0-9]+\.service$")
        self.assertEqual(job["timers"], [job["unit"].replace(".service", ".timer")])
        self.assertRegex(job["via"], r"^EnvironmentFile:file-[0-9]+$")
        by_pid = {p["pid"]: p for p in deepseek["processes"]}
        self.assertEqual(by_pid[601]["unit"], "dsh-subprocess-77.scope")
        self.assertRegex(by_pid[602]["unit"], r"^unit-[0-9]+\.scope$")
        self.assertRegex(by_pid[603]["unit"], r"^unit-[0-9]+\.service$")
        self.assertTrue(by_pid[603]["runner"])  # calculé avant le pseudonyme
        self.assertRegex(by_pid[603]["vars"][0], r"^DEEPSEEK_API_KEY_<var-[0-9]+>$")
        self.assertEqual(by_pid[100]["unit"], "ameesh-runner-agent@impl.service")
        for entry in deepseek["units"]:
            self.assertEqual(set(entry), {"unit", "in", "via", "timers", "runner"})
        # la résolution, sur l'hôte seulement
        self.assertEqual(self.aliases.resolve(job["unit"][:-len(".service")]),
                         "job-%s" % other)

    def test_pseudonymes_stables_et_locaux(self):
        # un pseudonyme survit d'un relevé à l'autre (fichier local 0600)
        path = os.path.join(self.tmp.name, "state", "ameesh", "aliases.json")
        write(os.path.join(self.units, "tiers.service"),
              "[Service]\nEnvironment=DEEPSEEK_API_KEY=sk-autre\n")
        first = self.scan(aliases=resources.KeyAliases(path, now=NOW))
        write(os.path.join(self.units, "avant.service"),
              "[Service]\nEnvironment=DEEPSEEK_API_KEY=sk-autre\n")
        second = self.scan(aliases=resources.KeyAliases(path, now=NOW + 600))
        name = lambda scan: sorted(u["unit"] for u in scan["providers"]["deepseek"]["units"]
                                   if u["unit"].startswith("unit-"))
        self.assertEqual(name(first), ["unit-1.service"])
        self.assertEqual(name(second), ["unit-1.service", "unit-2.service"])
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        self.assertEqual(resources.KeyAliases(path).resolve("unit-2"), "avant")

    def test_table_locale_sans_la_cle(self):
        # revues B de cx2 et mty-amh-impl-06 (99a3afd0) : une unité, un
        # fichier d'environnement nommés avec la clé ; la table locale
        # (chemin réel) ne reçoit que la forme masquée
        path = os.path.join(self.tmp.name, "state", "ameesh", "aliases.json")
        write(os.path.join(self.tmp.name, KEY, "env"), "DEEPSEEK_API_KEY=%s\n" % KEY)
        write(os.path.join(self.units, "job-%s.service" % KEY),
              "[Service]\nEnvironmentFile=%s\n" % os.path.join(self.tmp.name, KEY, "env"))
        found = self.scan(aliases=resources.KeyAliases(path, now=NOW))
        self.assertNotIn(KEY, json.dumps(found))
        with open(path, encoding="utf-8") as fh:
            stored = fh.read()
        self.assertNotIn(KEY, stored)
        self.assertIn("job-<masqué>", stored)

    def test_lien_symbolique_vers_la_cle(self):
        # revue B de mty-amh-impl-06 (5d665dec) : EnvironmentFile est un lien
        # dont la cible porte la clé ; ni le relevé ni la table ne la reçoivent
        path = os.path.join(self.tmp.name, "state", "ameesh", "aliases.json")
        write(os.path.join(self.tmp.name, KEY, "env"), "DEEPSEEK_API_KEY=%s\n" % KEY)
        link = os.path.join(self.tmp.name, "envlink")
        os.symlink(os.path.join(self.tmp.name, KEY, "env"), link)
        write(os.path.join(self.units, "lien.service"), "[Service]\nEnvironmentFile=%s\n" % link)
        found = self.scan(aliases=resources.KeyAliases(path, now=NOW))
        self.assertNotIn(KEY, json.dumps(found))
        with open(path, encoding="utf-8") as fh:
            stored = fh.read()
        self.assertNotIn(KEY, stored)
        self.assertIn("<masqué>", stored)

    def test_table_partagee_sous_verrou(self):
        # deux exécuteurs chargent la table avant l'écriture de l'autre :
        # relecture sous verrou, pas de numéro réattribué ni d'écrasement
        path = os.path.join(self.tmp.name, "state", "ameesh", "aliases.json")
        first, second = (resources.KeyAliases(path, now=NOW),
                         resources.KeyAliases(path, now=NOW))
        with first:
            self.assertEqual(first("unit", "foo"), "unit-1")
        with second:
            self.assertEqual(second("unit", "bar"), "unit-2")
            self.assertEqual(second("unit", "foo"), "unit-1")
        table = resources.KeyAliases(path)
        self.assertEqual((table.resolve("unit-1"), table.resolve("unit-2")), ("foo", "bar"))

    def test_table_sous_verrou_entre_processus(self):
        path = os.path.join(self.tmp.name, "state", "ameesh", "aliases.json")
        pids = []
        for n in range(4):
            pid = os.fork()
            if pid == 0:  # pragma: no cover - enfant
                code = 0
                try:
                    with resources.KeyAliases(path, now=NOW) as table:
                        table("unit", "job-%d" % n)
                except BaseException:
                    code = 1
                os._exit(code)
            pids.append(pid)
        for pid in pids:
            self.assertEqual(os.waitpid(pid, 0)[1], 0)
        table = resources.KeyAliases(path)
        self.assertEqual(sorted(table.resolve("unit-%d" % n) for n in range(1, 5)),
                         ["job-%d" % n for n in range(4)])

    def test_liste_fermee_dans_deploy(self):
        deployed = {os.path.splitext(n)[0] if not n.endswith(".slice") else n
                    for n in os.listdir(os.path.join(os.path.dirname(__file__), "..",
                                                     "deploy", "systemd"))}
        self.assertLessEqual(set(resources.KEY_KNOWN_UNITS), deployed)

    def test_jamais_la_valeur_ni_un_hachage(self):
        text = json.dumps(self.scan())
        for secret in (KEY, KEY[3:], "hunter2secret", "pw123"):
            self.assertNotIn(secret, text)
        for digest in (hashlib.sha256(KEY.encode()).hexdigest(),
                       hashlib.md5(KEY.encode()).hexdigest()):
            self.assertNotIn(digest[:12], text)

    def test_proc_absent(self):
        out = resources.key_consumers(now=NOW, proc_root=os.path.join(self.tmp.name, "x"),
                                      unit_dirs=[], aliases=self.aliases, runner_agents=set())
        self.assertEqual(out["providers"]["deepseek"]["processes"], [])

    def test_lecture_espacee(self):
        scanner = resources.KeyScanner(interval=600)
        kw = {"proc_root": self.proc, "unit_dirs": [self.units],
              "aliases": self.aliases, "runner_agents": {"impl"}}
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
        self.assertEqual(kinds, [("process", 200), ("unit", "ameesh-notify.service"),
                                 ("unit", "ameesh-veille.service")])
        self.assertIn("key holders outside the runner units: ameesh-agents-3 pid 200 "
                      "python3 (session-4.scope", alert["detail"])
        self.assertIn("timer ameesh-veille.timer", alert["detail"])
        self.assertNotIn(KEY, json.dumps(alert))

    def test_pseudonyme_renvoie_a_l_hote(self):
        write(os.path.join(self.units, "tiers.service"),
              "[Service]\nEnvironment=DEEPSEEK_API_KEY=sk-autre\n")
        scan = dict(self.scan(), host="ameesh-agents-3", sampled_ts=NOW)
        [alert] = self.drift([scan])
        self.assertIn("unit unit-1.service (Environment)", alert["detail"])
        self.assertIn("resolved on that host", alert["detail"])
        self.assertNotIn("tiers", json.dumps(alert))

    def test_sans_lecture_inchange(self):
        [alert] = self.drift([])
        self.assertNotIn("key_holders", alert)
        self.assertNotIn("key holders", alert["detail"])


if __name__ == "__main__":
    unittest.main()


from .support import PgTestCase  # noqa: E402


class KeyConsumersStorageTest(PgTestCase):
    """N de mty-amh-impl-06 (31ad932f) : l'écrivain N-1 (relevé sans
    `key_consumers`) et le nouvel SQL (dernière lecture par hôte)."""

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_resources CASCADE")
        from ameesh import storage
        self.hosts = storage.of(self.db).hosts

    def test_ecrivain_n_moins_1_et_derniere_lecture(self):
        self.hosts.record({"host": "ancien"})  # N-1 : pas de champ
        scan = {"scanned_ts": NOW, "unreadable": 0,
                "providers": {"deepseek": {"var": "DEEPSEEK_API_KEY", "processes": [],
                                           "units": [], "truncated": 0}}}
        self.hosts.record({"host": "neuf", "key_consumers": {**scan, "unreadable": 3}})
        self.hosts.record({"host": "neuf", "key_consumers": scan})
        self.hosts.record({"host": "neuf", "key_consumers": None})  # entre deux lectures
        self.assertIsNone(self.db.query(
            "SELECT key_consumers FROM host_resources WHERE host='ancien'")[0]["key_consumers"])
        [row] = self.hosts.key_consumers(3600)
        self.assertEqual(row["host"], "neuf")
        self.assertEqual(row["unreadable"], 0)
        self.assertEqual(row["providers"], scan["providers"])
