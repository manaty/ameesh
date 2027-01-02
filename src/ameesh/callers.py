# SPDX-License-Identifier: AGPL-3.0-only
"""#11831 : les tests existants qui appellent les fonctions qu'un lot modifie.

h-20270102-02 a perdu deux heures de CI complète sur deux rouges
déterministes : #11716 changeait `Runner.dispatch` (test_4515_runner_repos,
test_4602_admission_priority), #11724 changeait `decisions.answer`
(test_4323_backend_administrateur). La série de chaque unité ne jouait que ses
tests propres (#11540), et les témoins du gel (#10084) passaient après
eux : ni l'une ni l'autre ne les a vus.

Un **appelant** est un module `tests/test*.py` qui importe **directement** un
fichier source changé et y **appelle** (`nom(`) une fonction ou une méthode
que le diff touche. Le symbole retenu est le plus intérieur qui contient la
ligne changée : une méthode changée nomme la méthode, jamais sa classe (la
classe `Runner` désignait 266 tests pour #11716, `dispatch` en désigne 12).

`select` les classe du moins cher par appel au plus cher (secondes mesurées
de `tests/parts/durees.json`) et les coupe au budget donné : la tête de liste
passe en tête de la série de l'unité au composeur, avant ses tests propres ;
le reste est joué au gel (`at_freeze`, sous `ameesh heavy`), jamais au
paquet. Un appelant rouge au gel renvoie le lot en build
(`packet_unit_red.return_to_build`) : il ne touche pas au paquet.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field

#: secondes mesurées d'appelants jouées en tête de la série d'une unité au
#: composeur. La série d'une unité dispose d'environ 100 s sur la borne
#: totale du canon (540 s, deux à la fois, contrats compris, h-20270102-02 :
#: 109 s pour #11716) : les appelants n'en prennent que la moitié.
PACKET_BUDGET_S = 60.0
#: borne d'exécution des appelants au gel (par voie `ameesh heavy`)
FREEZE_TIMEOUT_S = 900
#: modules par appel `ameesh heavy` dans une voie (une coupure ne perd qu'eux)
CHUNK_MODULES = 8
#: voies parallèles au gel, chacune dans son créneau `ameesh heavy`
FREEZE_LANES = 3
#: durée d'un module absent de la table (même forfait que la prévalidation)
UNKNOWN_S = 60.0
#: symboles changés par motif `git grep` (lus par lots, aucun n'est écarté)
MAX_SYMBOLS = 60
DURATIONS_PATH = "tests/parts/durees.json"
#: journal du lot : une ligne par tête gelée et par issue
JOURNAL_PREFIX = "callers"
#: la note de retour en build d'un appelant rouge au gel
RETURN_REASON = "appelant(s) rouge(s) au gel (#11831)"

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_FAIL_RE = re.compile(r"^(FAIL|ERROR): (\S+) \(([^)]+)\)", re.MULTILINE)


@dataclass
class Selection:
    """Les appelants d'un diff, dans l'ordre de jeu."""
    #: appelants dans le budget, du moins cher par appel au plus cher
    callers: list[str] = field(default_factory=list)
    #: appelants au-delà du budget : `[{"module", "seconds"}]`, même ordre
    over: list[dict] = field(default_factory=list)
    #: `{module source: [symboles]}` retenus
    symbols: dict[str, list[str]] = field(default_factory=dict)
    #: secondes mesurées des appelants dans le budget
    seconds: float = 0.0

    @property
    def all(self) -> list[str]:
        return list(self.callers) + [row["module"] for row in self.over]

    def summary(self) -> str:
        if not self.callers and not self.over:
            return "aucun appelant d'un symbole changé"
        text = "%d appelant(s) en tête (%.0f s mesurées)" % (
            len(self.callers), self.seconds)
        if self.over:
            text += ", %d au-delà du budget (joués au gel)" % len(self.over)
        return text


def _git(repo: str, *args: str, timeout: int = 120):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True,
                          text=True, timeout=timeout)


def _dotted(path: str) -> str:
    """La clé d'un fichier Python changé que des tests peuvent appeler.

    `src/ameesh/x.py` → `ameesh.x` ; `tests/support.py` → `tests.support`
    (un module de test `tests/test*.py` n'est pas un appelé) ;
    `scripts/paquet-auto.py` → le chemin lui-même : un script se charge par
    son fichier (`importlib`), jamais par un import (B mty-amh-qa-01 sur
    e8848c2ee). Ailleurs, ``""``."""
    if not path.endswith(".py"):
        return ""
    if path.startswith("scripts/") and "/" not in path[len("scripts/"):]:
        return path
    if path.startswith("tests/") and "/" not in path[len("tests/"):] \
            and not os.path.basename(path).startswith("test"):
        stem = path[:-3]
    elif path.startswith("src/"):
        stem = path[len("src/"):-3]
    else:
        return ""
    parts = [p for p in stem.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(re.fullmatch(r"[A-Za-z_]\w*", p) for p in parts):
        return ""
    return ".".join(parts)


def _innermost(source: str, spans) -> set[str]:
    """Les fonctions et classes qu'une plage change : pour chaque plage, les
    définitions qu'elle recoupe et qui sont entièrement dedans, ou dont aucune
    définition intérieure n'est recoupée (une méthode changée nomme la
    méthode, jamais sa classe ; un fichier neuf nomme toutes ses fonctions).
    Chaque fonction englobante est nommée aussi : un changement dans `emit`
    imbriquée dans `run` nomme `run` (B mty-amh-impl-11 et mty-amh-qa-01 sur
    e8848c2ee) ; la classe englobante d'une méthode, elle, ne l'est pas
    (`Runner` désignait 266 tests pour #11716).
    Une méthode « dunder » (`__init__`, `__call__`…) ne s'appelle pas par son
    nom : elle nomme sa classe (`Classe(`), B mty-amh-impl-11 sur bb1d021a9."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

    def bounds(node):
        top = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        return top, getattr(node, "end_lineno", None) or node.lineno

    def inner(node):
        for child in ast.walk(node):
            if child is not node and isinstance(child, kinds):
                yield child

    owner: dict[int, str] = {}
    parent: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[id(child)] = node
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, kinds):
                    owner[id(child)] = node.name

    def enclosing(node):
        """Les fonctions qui contiennent `node`, jusqu'au module."""
        up = parent.get(id(node))
        while up is not None:
            if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield up
            up = parent.get(id(up))

    out: set[str] = set()
    nodes = [node for node in ast.walk(tree) if isinstance(node, kinds)]
    for first, last in spans:
        for node in nodes:
            top, bottom = bounds(node)
            if not (top <= last and first <= bottom):
                continue
            inside = first <= top and bottom <= last
            if inside or not any(
                    bounds(child)[0] <= last and first <= bounds(child)[1]
                    for child in inner(node)):
                for hit in (node, *enclosing(node)):
                    name = hit.name
                    if name.startswith("__") and name.endswith("__"):
                        name = owner.get(id(hit), "")
                    if name:
                        out.add(name)
    return out


def changed_symbols(repo: str, base: str, head: str) -> dict[str, set[str]]:
    """`{module: {noms}}` des fonctions et méthodes que `base..head` touche.

    Lignes ajoutées lues au SHA, retraits purs au SHA de base (#10094).
    Aucun nom n'est écarté, même court ou commun (`run`, `load`, `send`) :
    l'import direct du module par le test borne déjà la sélection (B
    mty-amh-impl-11 sur bb1d021a9). Lecture impossible : `{}`.
    """
    proc = _git(repo, "diff", "-U0", "--no-color", "--no-renames",
                "--no-ext-diff", base, head, "--", "src/", "scripts/",
                "tests/")
    if proc.returncode:
        return {}
    added: dict[str, list] = {}
    removed: dict[str, list] = {}
    old_path = path = ""
    for line in proc.stdout.splitlines():
        if line.startswith("--- "):
            old_path = line[6:] if line.startswith("--- a/") else ""
            continue
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else ""
            continue
        hunk = _HUNK_RE.match(line)
        if not hunk:
            continue
        first, count = int(hunk.group(3)), int(hunk.group(4) or 1)
        old, gone = int(hunk.group(1)), int(hunk.group(2) or 1)
        # B mty-amh-impl-11 (0d8704fae) : les deux côtés de chaque hunk ; un
        # renommage `ancien` → `nouveau` dans un seul hunk nomme les deux.
        if count and _dotted(path):
            added.setdefault(path, []).append((first, first + count - 1))
        if gone and _dotted(old_path or path):
            removed.setdefault(old_path or path, []).append(
                (old, old + gone - 1))
    out: dict[str, set[str]] = {}
    for where, spans_of in ((head, added), (base, removed)):
        for name in sorted(spans_of):
            shown = _git(repo, "show", "%s:%s" % (where, name))
            if shown.returncode:
                continue
            found = _innermost(shown.stdout, spans_of[name])
            if found:
                out.setdefault(_dotted(name), set()).update(found)
    return out


def _import_lines(repo: str, head: str) -> dict[str, list[str]]:
    """`{module de test: [lignes d'import]}` des `tests/test*.py` au SHA."""
    proc = _git(repo, "grep", "-n", "-E",
                r"^[[:space:]]*(import|from)[[:space:]]", head, "--",
                "tests/test*.py")
    if proc.returncode not in (0, 1):
        return {}
    out: dict[str, list[str]] = {}
    for line in proc.stdout.splitlines():
        fields = line.split(":", 3)
        if len(fields) != 4 or not fields[1].endswith(".py"):
            continue
        out.setdefault(os.path.basename(fields[1])[:-3], []).append(fields[3])
    return out


def _imports_directly(lines, module: str) -> bool:
    """Une ligne `import a.b`, `from a.b import …` ou `from a import b`.

    Un module `tests/test*.py` est dans le paquet `tests` : `from .support
    import …` lit `tests.support`, `from . import support` lit `tests` +
    `support` (B mty-amh-qa-01 sur 0d8704fae : 858 modules de test importent
    ainsi leurs helpers)."""
    package, _, leaf = module.rpartition(".")
    for text in lines:
        text = text.split("#", 1)[0].strip()
        match = re.match(r"from\s+(\S+)\s+import\s+(.+)$", text)
        if match:
            source = match.group(1)
            if source.startswith("."):
                dots = len(source) - len(source.lstrip("."))
                if dots != 1:
                    continue
                rest = source[1:]
                source = "tests." + rest if rest else "tests"
            if source == module:
                return True
            names = {n.strip().split(" as ")[0].strip() for n in
                     match.group(2).replace("(", "").replace(")", "").split(",")}
            if package and source == package and leaf in names:
                return True
            continue
        match = re.match(r"import\s+(.+)$", text)
        if match and module in {n.strip().split(" as ")[0].strip()
                                for n in match.group(1).split(",")}:
            return True
    return False


def _script_loaders(repo: str, head: str, scripts) -> dict[str, set[str]]:
    """`{scripts/x.py: {modules de test}}` : les tests qui nomment le fichier
    du script (`scripts/x.py` se charge par son chemin, `importlib`)."""
    out: dict[str, set[str]] = {}
    for script in sorted(set(scripts)):
        proc = _git(repo, "grep", "-l", "-F", "-e", os.path.basename(script),
                    head, "--", "tests/test*.py")
        if proc.returncode not in (0, 1):
            raise OSError("git grep %s : rc %s" % (script, proc.returncode))
        out[script] = {os.path.basename(line.split(":", 1)[-1])[:-3]
                       for line in proc.stdout.splitlines()
                       if line.endswith(".py")}
    return out


def _call_hits(repo: str, head: str, names) -> dict[str, dict[str, int]]:
    """`{module de test: {nom: appels}}` : les `nom(` au SHA (ERE POSIX).

    Les noms sont lus par lots de `MAX_SYMBOLS` (un motif par lecture) :
    aucun symbole changé n'est laissé de côté. Une lecture impossible rend
    `{}` (jamais une sélection partielle prise pour complète)."""
    names = sorted(set(names))
    out: dict[str, dict[str, int]] = {}
    for start in range(0, len(names), MAX_SYMBOLS):
        chunk = names[start:start + MAX_SYMBOLS]
        proc = _git(repo, "grep", "-o", "-E",
                    r"(^|[^A-Za-z0-9_])(%s)\(" % "|".join(chunk), head, "--",
                    "tests/test*.py")
        if proc.returncode not in (0, 1):
            return {}
        for line in proc.stdout.splitlines():
            fields = line.split(":", 2)
            if len(fields) != 3 or not fields[1].endswith(".py"):
                continue
            name = re.sub(r"^[^A-Za-z_]", "", fields[2])[:-1]
            counts = out.setdefault(os.path.basename(fields[1])[:-3], {})
            counts[name] = counts.get(name, 0) + 1
    return out


def durations(repo: str, head: str) -> dict[str, float]:
    import json
    proc = _git(repo, "show", "%s:%s" % (head, DURATIONS_PATH))
    if proc.returncode:
        return {}
    try:
        table = json.loads(proc.stdout or "{}").get("psycopg")
    except (ValueError, AttributeError):
        return {}
    out = {}
    for name, seconds in (table or {}).items() if isinstance(table, dict) else ():
        try:
            out[str(name)] = float(seconds)
        except (TypeError, ValueError):
            continue
    return out


def select(repo: str, base: str, head: str, *, budget: float,
           exclude=(), timings: dict[str, float] | None = None) -> Selection:
    """Les appelants de `base..head`, classés et coupés à `budget` secondes.

    Ordre : secondes mesurées par appel d'un symbole changé (le test qui
    exerce le plus la fonction pour son coût d'abord), puis nom. Un appelant
    qui ne tient plus dans le budget passe dans `over` ; le suivant, plus
    court, peut encore tenir. `exclude` (modules sans `tests.`) retire les
    tests déjà joués par ailleurs (tests propres de l'unité). Une lecture
    impossible rend une sélection vide : jamais un rouge ni un vert.
    """
    selection = Selection()
    try:
        symbols = changed_symbols(repo, base, head)
        if not symbols:
            return selection
        hits = _call_hits(repo, head, set().union(*symbols.values()))
        imports = _import_lines(repo, head) if hits else {}
        loaders = (_script_loaders(repo, head, [m for m in symbols
                                                if m.startswith("scripts/")])
                   if hits else {})
    except (OSError, subprocess.SubprocessError):
        return selection
    selection.symbols = {module: sorted(names)
                         for module, names in sorted(symbols.items())}
    skip = {str(name).split(".")[-1] for name in exclude}
    calls: dict[str, int] = {}
    for name, counts in hits.items():
        if name in skip:
            continue
        for module, wanted in symbols.items():
            here = sum(counts.get(symbol, 0) for symbol in wanted)
            if not here:
                continue
            if name in loaders.get(module, ()) if module.startswith("scripts/") \
                    else _imports_directly(imports.get(name, ()), module):
                calls[name] = max(here, calls.get(name, 0))
    if timings is None:
        timings = durations(repo, head)
    spent = 0.0
    for name in sorted(calls, key=lambda n: (
            timings.get(n, UNKNOWN_S) / calls[n], n)):
        seconds = timings.get(name, UNKNOWN_S)
        if spent + seconds > budget + 1e-9:
            selection.over.append({"module": name, "seconds": round(seconds, 1)})
            continue
        selection.callers.append(name)
        spent += seconds
    selection.seconds = round(spent, 1)
    return selection


# --------------------------------------------------------------------------
# au gel : les appelants joués sous `ameesh heavy`
# --------------------------------------------------------------------------

def failures(output: str) -> list[str]:
    """Les tests rouges d'une sortie unittest, au nom pointé de la CI."""
    out: list[str] = []
    for match in _FAIL_RE.finditer(output or ""):
        dotted = match.group(3).strip()
        name = dotted if dotted.endswith("." + match.group(2)) \
            else "%s.%s" % (dotted, match.group(2))
        if name not in out:
            out.append(name)
    return out


def _lanes(modules: list[str], timings: dict[str, float], lanes: int):
    """Répartit les modules en `lanes` voies de durées voisines (glouton)."""
    shards: list[list[str]] = [[] for _ in range(max(1, lanes))]
    load = [0.0] * len(shards)
    for name in sorted(modules, key=lambda n: -timings.get(n, UNKNOWN_S)):
        index = load.index(min(load))
        shards[index].append(name)
        load[index] += timings.get(name, UNKNOWN_S)
    return [shard for shard in shards if shard]


def play(repo: str, sha: str, modules: list[str], *, python: str,
         timeout: int = FREEZE_TIMEOUT_S, lanes: int = FREEZE_LANES,
         timings: dict[str, float] | None = None, runner=None) -> dict:
    """Joue `modules` sur un arbre détaché de `sha`, par voies `ameesh heavy`.

    Rend `{"state": "green"|"red"|"unavailable", "played", "failed", "why"}`.
    Seul un test rouge est un rouge ; une voie coupée, un arbre ou un
    créneau indisponible sont non concluants (canon §3)."""
    if not modules:
        return {"state": "green", "played": [], "failed": [], "why": ""}
    timings = timings or {}
    parent = os.environ.get("TMPDIR") or None
    scratch = tempfile.mkdtemp(prefix="appelants-", dir=parent)
    tree = os.path.join(scratch, "arbre")
    added = _git(repo, "worktree", "add", "--detach", tree, sha)
    if added.returncode:
        shutil.rmtree(scratch, ignore_errors=True)
        return {"state": "unavailable", "played": [], "failed": [],
                "why": "arbre détaché de %s indisponible : %s"
                       % (sha[:12], added.stderr.strip()[:200])}
    env = dict(os.environ, PYTHONPATH=os.path.join(tree, "src"),
               PYTHONDONTWRITEBYTECODE="1")
    heavy = shutil.which("ameesh")
    results: list[tuple[list[str], int | None, str]] = []
    lock = threading.Lock()

    def lane(shard: list[str]) -> None:
        # Par lots de `CHUNK_MODULES` sous la borne de la voie : une coupure
        # ne perd que le lot en cours, les lots finis restent joués (un seul
        # appel coupé à 900 s rendait 0/201 sur 0d8704fae).
        end = time.monotonic() + timeout
        for start in range(0, len(shard), CHUNK_MODULES):
            chunk = shard[start:start + CHUNK_MODULES]
            left = int(end - time.monotonic())
            if left <= 0:
                with lock:
                    results.append((chunk, None, "non joué : borne de la voie "
                                    "atteinte (%d s)" % timeout))
                continue
            cmd = [python, "-m", "unittest", *("tests." + name for name in chunk)]
            if heavy:
                cmd = [heavy, "heavy", "--max-duration", "%ds" % left, "--", *cmd]
            try:
                proc = (runner or subprocess.run)(
                    cmd, cwd=tree, env=env, capture_output=True, text=True,
                    timeout=left * 2 + 60)
                code = proc.returncode
                text = (proc.stdout or "") + (proc.stderr or "")
            except subprocess.TimeoutExpired as exc:
                code, text = None, "délai dépassé : %s" % exc
            except OSError as exc:
                code, text = None, "lancement impossible : %s" % exc
            with lock:
                results.append((chunk, code, text))

    try:
        threads = [threading.Thread(target=lane, args=(shard,))
                   for shard in _lanes(modules, timings, lanes)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        _git(repo, "worktree", "remove", "--force", tree)
        shutil.rmtree(scratch, ignore_errors=True)
    played: list[str] = []
    failed: list[str] = []
    cut: list[str] = []
    for shard, code, text in results:
        found = failures(text)
        failed.extend(name for name in found if name not in failed)
        if code == 0:
            played.extend(shard)
        elif not found:
            cut.append("%s (rc %s)" % (", ".join(shard[:3]), code))
    if failed:
        return {"state": "red", "played": played, "failed": failed,
                "why": "%d test(s) rouge(s)" % len(failed)}
    if cut:
        return {"state": "unavailable", "played": played, "failed": [],
                "why": "voie(s) sans issue : %s" % "; ".join(cut)[:300]}
    return {"state": "green", "played": played, "failed": [], "why": ""}


def at_freeze(cfg, db, lot: int, sha: str, *, repo: str = "", say=print,
              python: str = "", player=None) -> dict:
    """Au gel : les appelants au-delà du budget du paquet, joués ici.

    Sans appelant au-delà du budget, rien n'est joué (le composeur joue les
    autres en tête de la série de l'unité). Sinon **tous** les appelants sont
    joués sous `ameesh heavy` (ceux du budget sont les moins chers) : un
    rouge renvoie le lot en build (`return_to_build`, sans boucle d'auteur)
    et le garde hors composition ; un non-concluant est consigné, il ne
    retient rien (canon §3). Le gel est déjà écrit : ce geste ne lève pas.
    """
    from . import packet_red, packet_unit_red, prevalidation_calls, work
    head = str(sha or "").strip().lower()
    item = work.get(db, int(lot)) if db is not None else None
    if not head or item is None:
        return {"state": "skipped", "why": "gel sans tête ou lot inconnu"}
    if packet_red.is_carrier(item):
        # un porteur est testé par son composeur, sous sa propre borne
        return {"state": "skipped", "why": "porteur de paquet"}
    where = prevalidation_calls.repository(cfg, db, item, head, explicit=repo)
    if not where:
        return {"state": "skipped", "why": "aucun arbre ne porte la tête"}
    base = prevalidation_calls.target_base(where, item)
    merge = _git(where, "merge-base", base, head) if base else None
    if merge is None or merge.returncode:
        return {"state": "skipped", "why": "base du lot illisible"}
    timings = durations(where, head)
    chosen = select(where, merge.stdout.strip(), head, budget=PACKET_BUDGET_S,
                    timings=timings)
    if not chosen.over:
        return {"state": "skipped", "selection": chosen,
                "why": chosen.summary()}
    if not python:
        from .project_python import project_python
        from pathlib import Path
        python = project_python(Path(where))
    started = time.monotonic()
    outcome = (player or play)(where, head, chosen.all, python=python,
                               timings=timings)
    outcome["selection"] = chosen
    seconds = int(time.monotonic() - started)
    text = "%s %s %s: %d/%d appelant(s) joué(s) au gel en %d s (%s)%s" % (
        JOURNAL_PREFIX, outcome["state"], head[:12], len(outcome["played"]),
        len(chosen.all), seconds, chosen.summary(),
        (" — rouges : " + ", ".join(outcome["failed"][:5])) if outcome["failed"]
        else (" — " + outcome["why"]) if outcome.get("why") else "")
    work.note(db, int(lot), text, actor=work.SYSTEM_SENDER, once=True)
    if outcome["state"] == "red":
        moved, why = packet_unit_red.return_to_build(
            db, int(lot), tests=outcome["failed"], source=head,
            reason=RETURN_REASON)
        outcome["returned"] = moved
        outcome["return_why"] = why
    return outcome


def freeze_line(outcome: dict | None) -> str:
    """Ce que le gel affiche de ses appelants."""
    if not isinstance(outcome, dict):
        return ""
    state = outcome.get("state")
    if state == "skipped":
        return ""
    selection = outcome.get("selection")
    total = len(selection.all) if isinstance(selection, Selection) else 0
    played = len(outcome.get("played") or ())
    if state == "green":
        return "appelants : verts (%d/%d joués au gel)" % (played, total)
    if state == "red":
        line = "appelants : ROUGES — %s" % ", ".join(outcome["failed"][:6])
        if outcome.get("returned"):
            line += " ; lot renvoyé en build, hors composition (#11831)"
        elif outcome.get("return_why"):
            line += " ; lot non renvoyé : %s" % outcome["return_why"]
        return line
    return "appelants : NON CONCLUANTS (%d/%d joués) — %s" % (
        played, total, outcome.get("why") or "")
