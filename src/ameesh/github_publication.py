# SPDX-License-Identifier: AGPL-3.0-only
"""#9865 : aucun titre ni référence d'un dépôt privé dans un ticket public.

Incident #9778 (05/12/2026) : un commentaire posé sur le ticket public
manaty/ameesh#7034 listait des titres de tickets de dépôts privés d'un client,
dont un sujet de clé. Ce module est la garde commune de toute écriture vers un
ticket GitHub :

- `plan_github.Gh.run` (miroir, commentaires d'étape, sujets, toute écriture
  d'ameesh par `gh api`) et `land._gh` (PR ouvertes par le feu) l'appellent
  avant d'exécuter `gh` ;
- le `gh` généré des tours d'agents (`github_identity`) l'appelle aussi : un
  `gh issue comment` direct passe par la même garde ;
- `plan_github.Guard` la consulte (`private=`) pour que le miroir retienne le
  champ fautif au lieu d'échouer.

Visibilité d'un dépôt : la liste du canon (`private_repos` de la carte
« Demandes externes (GitHub) », `owner/repo` ou `owner/*`) fait foi ; sinon le
drapeau de l'API, gardé en cache. Dans un canon fédéré borné par
`extensions.ameesh.scope` (ou l'ancienne forme `ameesh.scope` de
`federation.yaml`), la carte est lue sous chaque dossier du périmètre
(`<dossier>/processus/demandes-github.md`) et jamais hors de celui-ci ; sans
périmètre déclaré, elle reste à la racine (`processus/demandes-github.md`).
Une cible de visibilité inconnue est traitée comme publique ; la cible est lue
d'abord, hors borne et sans se fier à un « inconnu » en cache (#10971). Le refus est
bruyant : il nomme la référence fautive, ne publie rien et ne tronque jamais le
texte en silence.

#11484 : un index que GitHub n'a pas rendu en entier (quota, panne, budget) n'est
pas un contenu privé : la garde relit une fois (`INCONCLUSIVE_RETRIES`), puis rend
un refus « non concluant » (`Inconclusive`, code 75 du `gh` des tours) qui nomme
chaque élément non lu et sa cause ; rien n'est publié.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
import os
import re
import subprocess
import sys
import time

#: la carte du canon qui porte la liste des dépôts privés du maillage ;
#: dans un canon fédéré à périmètre, elle vit sous chaque dossier du périmètre
#: (`<dossier>/processus/demandes-github.md`), jamais à la racine
CANON_CARD = os.path.join("processus", "demandes-github.md")
#: le manifeste d'un canon fédéré qui déclare le périmètre ameesh
CANON_MANIFEST = "federation.yaml"
CANON_KEY = "private_repos"
#: liste supplémentaire (`owner/repo` ou `owner/*`, séparés par des virgules)
ENV_PRIVATE = "AMEESH_PRIVATE_REPOS"

VISIBILITY_TTL = 6 * 3600.0
VISIBILITY_RETRY = 600.0
TITLES_TTL = 3600.0
#: bornes des visibilités lues par garde et de la durée d'un rafraîchissement ;
#: les titres sont lus en entier (`--paginate`) : un index tronqué ou illisible
#: refuse la publication publique au lieu de la laisser passer
MAX_LOOKUPS = 8
REFRESH_BUDGET_S = 120.0
#: #11484 : relectures d'un index incomplet avant le refus non concluant, et
#: l'attente entre deux (la suite la met à zéro)
INCONCLUSIVE_RETRIES = 1
INCONCLUSIVE_DELAY_S = 5.0
#: le code de sortie du `gh` des tours pour un refus non concluant (EX_TEMPFAIL,
#: comme la réserve de quota) : à relancer, pas à reformuler
INCONCLUSIVE_EXIT = 75

_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
#: `owner/repo`, `owner/repo#12`, les URL github.com, les URL d'API
#: (`api.github.com/repos/owner/repo/issues/12`) et les URL Git scp
#: (`git@github.com:owner/repo.git`, `github.com:owner/repo`)
_REF_RE = re.compile(r"(?<![\w.@/:-])([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})"
                     r"(#[0-9]+)?")
_URL_RE = re.compile(r"(?i)(?:api\.github\.com/repos/|github\.com[/:])"
                     r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})"
                     r"(?:/(?:issues|pull|pulls|discussions)/([0-9]+))?")
_API_REPO_RE = re.compile(r"^repos/([^/]+)/([^/?#]+)(?:/([^/?#]+))?")
#: segments d'API sous `repos/O/R/` qui publient du texte lisible du public
_API_TICKET_PARTS = frozenset(("issues", "pulls", "comments", "commits", "releases",
                               "discussions"))


#: un drapeau de module, pas une variable : la suite le coupe (tests/__init__)
DISK_CACHE = True


class Inconclusive(str):
    """#11484 : un refus faute de lecture GitHub, pas faute de contenu privé."""
    inconclusive = True


def _norm_repo(owner: str, name: str) -> str:
    name = name[:-4] if name.lower().endswith(".git") else name
    return ("%s/%s" % (owner, name.rstrip("."))).casefold()


def _norm_text(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", (text or "").casefold()).split())


def _common_word(title: str) -> bool:
    """#10971 : un titre fait d'un seul mot courant (« Login », « refactoring »,
    « TODO: », « Login? »), ponctuation retirée ; jamais un identifiant
    (`env_x`, `v2`, « OpenAI »)."""
    words = re.sub(r"[^\w]+", " ", title or "").split()
    if len(words) != 1:
        return False
    word = words[0]
    return word.isalpha() and (word[1:].islower() or word.isupper() or len(word) == 1)


# -- ce que publie une commande gh ------------------------------------------

#: options de `gh issue|pr …` qui prennent une valeur (le reste est booléen)
_VALUE_OPTS = frozenset((
    "--repo", "-R", "--body", "-b", "--body-file", "-F", "--title", "-t",
    "--comment", "-c", "--subject", "--label", "-l", "--add-label",
    "--remove-label", "--assignee", "-a", "--add-assignee", "--remove-assignee",
    "--milestone", "-m", "--project", "-p", "--add-project", "--remove-project",
    "--base", "-B", "--head", "-H", "--reviewer", "-r", "--add-reviewer",
    "--remove-reviewer", "--template", "-T", "--match-head-commit",
    "--author-email", "--recover", "--reason", "--type"))
_TEXT_OPTS = {"--body": "text", "-b": "text", "--body-file": "file", "-F": "file",
              "--title": "text", "-t": "text", "--comment": "text", "-c": "text",
              "--subject": "text"}
_WRITE_VERBS = {"issue": frozenset(("create", "comment", "edit", "close", "reopen")),
                "pr": frozenset(("create", "comment", "edit", "review", "close", "reopen",
                                 "merge"))}
#: options dont le texte publié n'est pas sur la ligne de commande (commits,
#: éditeur) : sur une cible publique, la garde ne peut pas le relire
_UNCHECKED_OPTS = {"--editor": ("create", "comment"), "-e": ("create", "comment"),
                   "--fill": ("create",), "-f": ("create",), "--fill-first": ("create",),
                   "--fill-verbose": ("create",)}
_API_VALUE_OPTS = frozenset(("-X", "--method", "-H", "--header", "-f", "--raw-field",
                             "-F", "--field", "--input", "-q", "--jq", "-t", "--template",
                             "--hostname", "--cache", "-p", "--preview"))


class Publication:
    """Le dépôt visé (`owner/repo` ou None) et les textes publiés."""

    def __init__(self, repo, texts, stdin_used=False, unchecked=()):
        self.repo = repo.casefold() if repo else None
        self.texts = [t for t in texts if t]
        self.stdin_used = stdin_used
        #: options qui publient un texte que la garde ne voit pas
        self.unchecked = list(unchecked)


def _read_file(path, stdin):
    if path == "-":
        return stdin() if stdin else ""
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _repo_of_url(text):
    match = _URL_RE.search(text or "")
    return _norm_repo(match.group(1), match.group(2)) if match else None


def _split_opts(args, value_opts):
    """[(option, valeur)] et positionnels ; `--opt=v` et `-xv` compris."""
    opts, positional, i = [], [], 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positional.extend(args[i + 1:])
            break
        if arg.startswith("--") and "=" in arg:
            name, _, value = arg.partition("=")
            opts.append((name, value))
        elif arg in value_opts:
            opts.append((arg, args[i + 1] if i + 1 < len(args) else ""))
            i += 1
        elif (arg.startswith("-") and not arg.startswith("--") and len(arg) > 2
              and arg[:2] in value_opts):
            value = arg[2:]
            opts.append((arg[:2], value[1:] if value.startswith("=") else value))
        elif arg.startswith("-") and arg != "-":
            opts.append((arg, None))
        else:
            positional.append(arg)
        i += 1
    return opts, positional


def publication(argv, stdin=None):
    """La publication d'une commande `gh`, ou None (lecture, autre geste).

    `stdin` : appelable qui rend l'entrée standard (lue au plus une fois)."""
    argv = [str(a) for a in argv or ()]
    if len(argv) >= 2 and argv[0] in _WRITE_VERBS and argv[1] in _WRITE_VERBS[argv[0]]:
        return _cli_publication(argv, stdin)
    if argv and argv[0] == "api":
        return _api_publication(argv, stdin)
    return None


def _cli_publication(argv, stdin):
    verb = argv[1]
    opts, positional = _split_opts(argv[2:], _VALUE_OPTS)
    repo = os.environ.get("GH_REPO") or None
    texts, used, unchecked = [], False, []
    for name, value in opts:
        if name in ("--repo", "-R") and value:
            repo = value
        if value is None and verb in _UNCHECKED_OPTS.get(name, ()) \
                and (argv[0], name) != ("issue", "-f") and name not in unchecked:
            unchecked.append(name)
        if value is None or name not in _TEXT_OPTS:
            continue
        if verb == "review" and name in ("--comment", "-c"):
            continue                      # booléen de `pr review`
        if _TEXT_OPTS[name] == "file":
            used = used or value == "-"
            try:
                texts.append(_read_file(value, stdin))
            except OSError:
                continue
        else:
            texts.append(value)
    for arg in positional:
        repo = _repo_of_url(arg) or repo
    if repo and "github.com" in repo.lower():
        repo = _repo_of_url(repo)
    elif repo:
        # `--repo [HOST/]OWNER/REPO`
        parts = repo.split("/")
        repo = _norm_repo(parts[-2], parts[-1]) if len(parts) >= 2 else None
    names = {name for name, _value in opts}
    if names & {"--title", "-t"} and names & {"--body", "-b", "--body-file", "-F"}:
        # titre et corps explicites : `--fill` n'ajoute rien
        unchecked = [u for u in unchecked if not u.startswith(("--fill", "-f"))]
    return Publication(repo, texts, used, unchecked)


def _api_publication(argv, stdin):
    opts, positional = _split_opts(argv[1:], _API_VALUE_OPTS)
    method = None
    fields = [(n, v) for n, v in opts if n in ("-f", "--raw-field", "-F", "--field")]
    inputs = [v for n, v in opts if n == "--input"]
    for name, value in opts:
        if name in ("-X", "--method") and value:
            method = value.upper()
    if method is None:
        method = "POST" if fields or inputs else "GET"
    if method in ("GET", "HEAD") or not positional:
        return None
    endpoint = positional[0]
    for prefix in ("https://api.github.com/", "/"):
        if endpoint.startswith(prefix):
            endpoint = endpoint[len(prefix):]
    graphql = endpoint.split("?")[0] == "graphql"
    match = _API_REPO_RE.match(endpoint)
    if not graphql and (not match or (match.group(3) or "") not in _API_TICKET_PARTS):
        return None                       # pas un ticket : l'entrée reste intacte
    texts, used = [], False
    for name, value in fields:
        _key, _, val = (value or "").partition("=")
        if name in ("-F", "--field") and val.startswith("@"):
            used = used or val == "@-"
            try:
                val = _read_file(val[1:], stdin)
            except OSError:
                continue
        texts.append(val)
    for path in inputs:
        used = used or path == "-"
        try:
            raw = _read_file(path, stdin)
        except OSError:
            continue
        try:
            texts.extend(_strings(json.loads(raw)))
        except ValueError:
            texts.append(raw)
    if graphql:
        if not any("mutation" in t for t in texts):
            return Publication(None, [], used)
        return Publication(None, texts, used)   # dépôt inconnu : public
    owner, name = match.group(1), match.group(2)
    repo = None if "{" in owner + name else _norm_repo(owner, name)
    return Publication(repo, texts, used)


# -- visibilité ---------------------------------------------------------------

def _state_dir(env):
    base = env.get("AMEESH_GITHUB_STATE") or os.path.join(
        env.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "ameesh")
    return os.path.join(base, "github")


def _canon_dirs(env):
    raw = env.get("AMEESH_CANONS") or env.get("AMEESH_CANON") or env.get("AGENT_MESH_CANON")
    if raw:
        return [p for p in raw.split(":") if p][:1]
    path = env.get("AMEESH_CONFIG") or env.get("AGENT_MESH_CONFIG") \
        or os.path.expanduser("~/.config/ameesh/config.json")
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    canons = data.get("canons") if isinstance(data, dict) else None
    if isinstance(canons, list) and canons and isinstance(canons[0], dict):
        return [os.path.expanduser(str(canons[0].get("path") or ""))]
    canon = data.get("canon") if isinstance(data, dict) else None
    return [os.path.expanduser(canon)] if isinstance(canon, str) and canon else []


def declared_private(env=None):
    """Les entrées `owner/repo` et `owner/*` du canon et de l'environnement."""
    return _declared(env)[0]


def _canon_card_paths(root):
    """(chemins, doutes) : où lire la carte du canon `root`.

    Sans `federation.yaml`, ou avec un manifeste sans périmètre ameesh
    (`extensions.ameesh.scope`, ou l'ancienne forme `ameesh.scope`), la carte
    est à la racine, comme avant. Un canon fédéré dont le manifeste borne les
    fiches ameesh porte la carte sous chaque dossier du périmètre : la racine
    et les dossiers hors périmètre ne sont jamais lus. Un manifeste ou un
    périmètre illisible est un doute : aucune carte n'est lue."""
    manifest_path = os.path.join(root, CANON_MANIFEST)
    if not os.path.lexists(manifest_path):
        return [os.path.join(root, CANON_CARD)], []
    try:
        with open(manifest_path, encoding="utf-8") as handle:
            raw = handle.read()
    except OSError as exc:
        return [], ["canon card scope %s unreadable (%s)"
                    % (manifest_path, exc.strerror or exc)]
    from .canon import SCOPE_KEY, in_scope, load_yaml, parse_scope, process_path_ok
    try:
        manifest = load_yaml(raw)
    except Exception as exc:  # noqa: BLE001 - un manifeste illisible est un doute
        return [], ["canon card scope %s unreadable (%s)"
                    % (manifest_path, type(exc).__name__)]
    if not isinstance(manifest, dict):
        return [], ["canon card scope %s unreadable (mapping expected)" % manifest_path]
    ext = manifest.get("extensions")
    ext = ext.get(SCOPE_KEY) if isinstance(ext, dict) else None
    if ext is None:
        ext = manifest.get(SCOPE_KEY)
    if ext is None:
        return [os.path.join(root, CANON_CARD)], []
    if not isinstance(ext, dict):
        return [], ["canon card scope %s: `extensions.%s` mapping expected"
                    % (manifest_path, SCOPE_KEY)]
    scope, problem = parse_scope(ext.get("scope"))
    if problem:
        return [], ["canon card scope %s: %s" % (manifest_path, problem)]
    if scope is None:
        return [os.path.join(root, CANON_CARD)], []
    card = CANON_CARD.replace(os.sep, "/")
    paths = []
    for folder in scope:
        rel = "%s/%s" % (folder, card) if folder else card
        if in_scope(rel, scope) and process_path_ok(rel, scope):
            paths.append(os.path.join(root, *rel.split("/")))
    if not paths:
        return [], ["canon card scope %s: no scoped card path" % manifest_path]
    return paths, []


def _declared(env=None):
    """(entrées, doutes) : un canon configuré dont la carte est absente ou
    illisible est un doute, pas une liste vide."""
    env = os.environ if env is None else env
    entries = [e.strip() for e in (env.get(ENV_PRIVATE) or "").split(",")]
    doubts = []
    for root in _canon_dirs(env):
        paths, scope_doubts = _canon_card_paths(root)
        if scope_doubts:
            doubts.extend(scope_doubts)
            continue
        missing, parsed = [], 0
        for path in paths:
            try:
                with open(path, encoding="utf-8") as handle:
                    text = handle.read()
            except FileNotFoundError as exc:
                missing.append("canon card %s unreadable (%s)"
                               % (path, exc.strerror or exc))
                continue
            except OSError as exc:
                doubts.append("canon card %s unreadable (%s)"
                              % (path, exc.strerror or exc))
                continue
            from .canon import load_yaml, split_frontmatter
            try:
                front = load_yaml(split_frontmatter(text) or "")
            except Exception as exc:  # noqa: BLE001 - une carte illisible est un doute
                doubts.append("canon card %s unreadable (%s)"
                              % (path, type(exc).__name__))
                continue
            parsed += 1
            front = front or {}
            value = front.get(CANON_KEY) if isinstance(front, dict) else None
            if value is not None and not isinstance(value, list):
                doubts.append("canon card %s: %s is not a list" % (path, CANON_KEY))
            elif isinstance(value, list):
                entries.extend(str(v).strip() for v in value)
        if not parsed:
            doubts.extend(missing)
    out = []
    for entry in entries:
        if entry and (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/\*", entry)
                      or _REPO_RE.fullmatch(entry)):
            out.append(entry.casefold())
    return tuple(dict.fromkeys(out)), doubts


def _default_read(env):
    real = env.get("AMEESH_GH_REAL") or "gh"

    def read(argv):
        try:
            proc = subprocess.run([real, *argv], capture_output=True, text=True,
                                  timeout=REFRESH_BUDGET_S, env=dict(env, GH_PROMPT_DISABLED="1"))
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, "", str(exc)
        return proc.returncode, proc.stdout, proc.stderr
    return read


class Index:
    """Visibilité des dépôts et contenu privé connu, avec cache sur disque."""

    def __init__(self, *, env=None, read=None, declared=None, now=None, issue_gh=None):
        self.env = dict(os.environ if env is None else env)
        self.read = read or _default_read(self.env)
        self._custom_read = read is not None and issue_gh is None
        self._issue_gh = issue_gh
        self._issue_reader = None
        doubts = []
        if declared is None:
            declared, doubts = _declared(self.env)
        self.declared = tuple(d.casefold() for d in declared)
        self.now = time.time() if now is None else float(now)
        self.dir = _state_dir(self.env)
        self.warnings: list[str] = []
        #: ce qui n'a pas pu être vérifié en entier (titres, visibilité, canon) :
        #: un doute refuse la cible publique (`refusal`)
        self.incomplete: list[str] = []
        #: #11484 : la cause de chaque doute (`incomplete`), quand elle est connue
        self.causes: dict[str, str] = {}
        #: la dernière lecture ratée de `_api` (première ligne de l'erreur)
        self.last_error = ""
        self._titles = None
        #: #10259 : les titres privés normalisés, une fois par liste lue
        self._title_keys = None
        self._cache = None
        self._lookups = 0
        self._out_of_budget = False
        self._started = time.monotonic()
        for doubt in doubts:
            self._doubt(doubt)

    def _doubt(self, label, cause=None):
        if label not in self.incomplete:
            self.incomplete.append(label)
            if cause:
                self.causes[label] = cause
            self.warnings.append("%s: not checked%s" % (label, " (%s)" % cause
                                                         if cause else ""))

    # cache disque (0600 : il contient des titres privés)
    def _path(self):
        return os.path.join(self.dir, "publication-guard.json")

    def _load(self):
        if self._cache is None:
            if not DISK_CACHE:
                self._cache = {"visibility": {}, "titles": {}, "owners": {}}
                return self._cache
            try:
                with open(self._path(), encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                data = {}
            self._cache = data if isinstance(data, dict) else {}
            for key in ("visibility", "titles", "owners"):
                if not isinstance(self._cache.get(key), dict):
                    self._cache[key] = {}
        return self._cache

    def _save(self):
        if not DISK_CACHE:
            return
        try:
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            tmp = "%s.%d.tmp" % (self._path(), os.getpid())
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._cache, handle)
            os.replace(tmp, self._path())
        except OSError:
            pass

    def _api(self, argv, *, budget=True):
        if budget and time.monotonic() - self._started > REFRESH_BUDGET_S:
            self._out_of_budget = True
            self.last_error = "refresh budget spent"
            return None
        try:
            code, out, err = self.read(argv)
        except Exception as exc:  # noqa: BLE001 - une lecture impossible est un doute
            self.last_error = "read error: %s" % exc.__class__.__name__
            return None
        if code != 0:
            first = ((err or "").strip().splitlines() or [""])[0][:120]
            self.last_error = "gh exit %s%s" % (code, ": " + first if first else "")
            return None
        return out

    def _declared(self, repo):
        owner = repo.split("/", 1)[0]
        return repo in self.declared or ("%s/*" % owner) in self.declared

    def visibility(self, repo, *, lookup=True, bounded=True):
        """`private`, `public` ou `unknown` (le canon d'abord, puis l'API).

        Une référence citée que la borne (`MAX_LOOKUPS`, `REFRESH_BUDGET_S`)
        empêche de lire est un doute ; la cible (`bounded=False`) est lue
        hors borne, budget de temps compris, et un « inconnu » en cache y est
        relu (#10971 : un dépôt privé d'organisation lu « inconnu » après un
        index de titres long ou une lecture ratée était refusé)."""
        repo = (repo or "").casefold()
        if not _REPO_RE.fullmatch(repo):
            return "unknown"
        if self._declared(repo):
            return "private"
        cache = self._load()["visibility"]
        hit = cache.get(repo)
        if isinstance(hit, list) and len(hit) == 2 and self.now < float(hit[1]) \
                and (bounded or hit[0] != "unknown"):
            return hit[0]
        if not lookup:
            return "unknown"
        if bounded and self._lookups >= MAX_LOOKUPS:
            self._doubt("visibility of %s (more than %d repositories to look up)"
                        % (repo, MAX_LOOKUPS))
            return "unknown"
        if bounded:
            self._lookups += 1
        out = self._api(["api", "repos/%s" % repo, "--jq", ".visibility // .private"],
                        budget=bounded)
        if out is None and not bounded:
            # la cible : une seconde lecture avant de la juger publique
            out = self._api(["api", "repos/%s" % repo, "--jq", ".visibility // .private"],
                            budget=False)
        if out is None and self._out_of_budget:
            if bounded:
                self._doubt("visibility of %s (refresh budget spent)" % repo)
            return "unknown"              # non lue : rien en cache
        value = (out or "").strip().lower()
        value = {"true": "private", "internal": "private", "false": "public"}.get(value, value)
        if value not in ("private", "public"):
            value = "unknown"
        cache[repo] = [value, self.now + (VISIBILITY_RETRY if value == "unknown"
                                          else VISIBILITY_TTL)]
        self._save()
        return value

    def _cached_titles(self, key, fetch, label):
        cache = self._load()["titles"]
        hit = cache.get(key)
        if isinstance(hit, dict) and self.now < float(hit.get("until", 0)):
            return [tuple(t) for t in hit.get("titles") or []]
        self.last_error = ""
        rows = fetch()
        if rows is None:
            # un doute ne publie pas : la cible publique est refusée (`refusal`)
            self._doubt("titles of %s" % label, self.last_error or "unexpected answer")
            return [tuple(t) for t in (hit or {}).get("titles") or []] \
                if isinstance(hit, dict) else []
        cache[key] = {"until": self.now + TITLES_TTL, "titles": rows}
        self._save()
        return rows

    def _all(self, path, jq, parse):
        """Toutes les lignes d'une liste paginée, ou None si une page manque."""
        out = self._api(["api", "--paginate", path, "--jq", jq])
        if out is None:
            return None
        rows = []
        for line in out.splitlines():
            if not line.strip():
                continue
            try:
                rows.append(parse(json.loads(line)))
            except (ValueError, TypeError, IndexError):
                return None               # sortie inattendue : index incomplet
        return rows

    def titles(self, repo):
        """[(dépôt, numéro, titre)] de tous les tickets et PR d'un dépôt privé."""
        if not self._custom_read:
            return self._incremental_titles(repo)
        return self._cached_titles(repo, lambda: self._all(
            "repos/%s/issues?state=all&per_page=100" % repo,
            ".[] | [.number, .title] | @json",
            lambda row: (repo, int(row[0]), str(row[1]))), repo)

    def _incremental_titles(self, repo):
        cache = self._load()["titles"]
        hit = cache.get(repo)
        hit = hit if isinstance(hit, dict) else {}
        rows = [tuple(row) for row in hit.get("titles", [])]
        if self.now < float(hit.get("until", 0)):
            return rows
        since = hit.get("since")
        path = "repos/%s/issues?state=all" % repo
        if since:
            stamp = datetime.fromtimestamp(max(0, float(since) - 60), timezone.utc)
            path += "&since=" + stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
        complete, cause = False, "unexpected answer"
        try:
            if self._issue_reader is None:
                from . import plan_github
                self._issue_reader = plan_github.client(
                    env=self.env, gh=self._issue_gh or self.env.get("AMEESH_GH_REAL"),
                    cache_dir=self.dir, caller="publication-guard")
            known = set(rows)
            for page in range(1, 1001):
                if time.monotonic() - self._started > REFRESH_BUDGET_S:
                    cause = "refresh budget spent at page %d" % page
                    break
                chunk = self._issue_reader.get(
                    "%s&per_page=100&page=%d" % (path, page), ttl=0)
                meta = self._issue_reader.last_read
                if meta is not None and meta.stale:
                    cause = "GitHub quota: stale answer at page %d" % page
                    break
                if not isinstance(chunk, list):
                    cause = "unexpected answer at page %d" % page
                    break
                for item in chunk:
                    row = (repo, int(item["number"]), str(item["title"]))
                    if row not in known:
                        rows.append(row)
                        known.add(row)
                if len(chunk) < 100:
                    complete = True
                    break
        except Exception as exc:  # noqa: BLE001 - une lecture impossible est un doute
            cause = "read error: %s" % exc.__class__.__name__
        # Une lecture partielle est conservée mais ne permet pas de publier.
        cache[repo] = {"until": self.now + TITLES_TTL if complete else 0,
                       "titles": rows, "since": self.now if complete else since}
        self._save()
        if not complete:
            self._doubt("titles of %s" % repo, cause)
        return rows

    def owner_repos(self, owner):
        """Tous les dépôts d'un propriétaire `owner/*` (organisation, sinon
        compte authentifié lui-même), ou None.

        Le repli `user/repos` n'est complet que si `owner` est le compte
        authentifié : pour un autre compte, il ne rend que les dépôts partagés
        avec nous, et la liste partielle est un doute (None)."""
        def parse(name):
            return str(name).casefold()
        rows = self._all("orgs/%s/repos?type=all&per_page=100" % owner,
                         ".[] | .full_name | @json", parse)
        if rows is None:
            login = (self._api(["api", "user", "--jq", ".login"]) or "").strip()
            if login.casefold() != owner.casefold():
                return None
            rows = self._all("user/repos?affiliation=owner&per_page=100",
                             ".[] | .full_name | @json", parse)
        if rows is None:
            return None
        rows = [r for r in rows if r.split("/", 1)[0] == owner.casefold()]
        return rows or None               # aucun dépôt lisible : doute

    def owner_titles(self, owner):
        """Les tickets de TOUS les dépôts d'un propriétaire `owner/*`."""
        def fetch():
            repos = self.owner_repos(owner)
            if repos is None:
                return None
            rows = []
            for repo in repos:
                before = len(self.incomplete)
                titles = self.titles(repo)
                if len(self.incomplete) != before:
                    self.last_error = "titles of %s not read" % repo
                    return None
                rows.extend(titles)
            return rows
        return self._cached_titles("owner:" + owner, fetch, owner + "/*")

    def private_titles(self):
        """Les titres privés connus, lus une fois par garde."""
        if self._titles is not None:
            return self._titles
        rows = []
        for entry in self.declared:
            owner, name = entry.split("/", 1)
            rows.extend(self.owner_titles(owner) if name == "*" else self.titles(entry))
        for repo, hit in list(self._load()["visibility"].items()):
            if isinstance(hit, list) and hit and hit[0] == "private" \
                    and not self._declared(repo):
                rows.extend(self.titles(repo))
        self._titles = rows
        return rows

    def _private_keys(self):
        """#10259 : `(repo, numéro, titre normalisé)` des titres privés.

        La projection d'un dépôt public passe ~19 000 textes à `findings` ;
        renormaliser chaque titre privé à chaque texte coûtait 6,9 M appels et
        ~90 s de CPU par passe (mesure du 11/12). La liste suit celle de
        `private_titles` : si elle est relue, les clés le sont aussi.

        #10971 : un titre d'un seul mot courant (lettres seules, sans majuscule
        intérieure : « Login », « Refactoring. ») est ignoré ; seule sa
        référence `repo#N`, vue par la boucle des références, le fait refuser."""
        titles = self.private_titles()
        cached = self._title_keys
        if cached is None or cached[0] is not titles:
            cached = self._title_keys = (titles, [
                (repo, number, _norm_text(title))
                for repo, number, title in titles if not _common_word(title)])
        return cached[1]

    # -- ce qu'un texte cite ----------------------------------------------------
    def findings(self, text, *, target=None):
        """Les références privées d'un texte (`owner/repo`, `owner/repo#N`,
        ou `owner/repo#N (title)`), jamais le texte cité lui-même."""
        target = (target or "").casefold()
        found = []
        refs = [(m.group(1), m.group(2), m.group(3) or "", False)
                for m in _REF_RE.finditer(text or "")]
        refs += [(m.group(1), m.group(2), "#" + m.group(3) if m.group(3) else "", True)
                 for m in _URL_RE.finditer(text or "")]
        for owner, name, number, is_url in refs:
            repo = _norm_repo(owner, name)
            if repo == target or not _REPO_RE.fullmatch(repo):
                continue
            # un chemin (`src/ameesh`) n'est cherché par l'API que s'il a la
            # forme d'une référence de ticket ou d'une URL
            lookup = bool(number or is_url)
            if self.visibility(repo, lookup=lookup) == "private":
                ref = repo + number
                if ref not in found:
                    found.append(ref)
        norm = " %s " % _norm_text(text)
        for repo, number, key in self._private_keys():
            # tout titre privé de plusieurs mots ou d'un identifiant
            # (« env_mycontoso ») : le texte qui le cite est refusé, la référence
            # dit quoi reformuler ; un mot courant seul est ignoré (#10971)
            if repo == target or not key:
                continue
            if " %s " % key in norm:
                ref = "%s#%d (title)" % (repo, number)
                if ref not in found:
                    found.append(ref)
        return found


def refusal(argv, stdin=None, *, env=None, read=None, index=None, cwd=None, issue_gh=None):
    """Le message de refus d'une commande `gh`, ou None si elle peut partir.

    Une cible de visibilité inconnue est publique (#9865). Un index incomplet
    est relu `INCONCLUSIVE_RETRIES` fois (garde construite ici seulement), puis
    rend un `Inconclusive` qui nomme chaque élément non lu et sa cause (#11484)."""
    pub = publication(argv, stdin)
    if pub is None or not (pub.texts or pub.unchecked):
        return None
    own = index is None
    index = index or Index(env=env, read=read, issue_gh=issue_gh)
    target = pub.repo or _cwd_repo(cwd)
    # #10971 : la cible d'abord, hors borne : une cible privée publie sans
    # attendre l'index des titres (qui pouvait épuiser le budget de la lecture)
    if target and index.visibility(target, bounded=False) == "private":
        return None
    found = _scan(index, pub, target)
    attempts = 0
    while own and not found and index.incomplete and not pub.unchecked \
            and attempts < INCONCLUSIVE_RETRIES:
        # #11484 : une lecture GitHub ratée n'est pas un contenu privé : une
        # relecture bornée, sur un index neuf (la lecture partielle est gardée)
        attempts += 1
        for warning in index.warnings:
            _warn("%s (retry %d/%d)" % (warning, attempts, INCONCLUSIVE_RETRIES))
        if INCONCLUSIVE_DELAY_S > 0:
            time.sleep(INCONCLUSIVE_DELAY_S)
        index = Index(env=env, read=read, issue_gh=issue_gh)
        found = _scan(index, pub, target)
    for warning in index.warnings:
        _warn(warning)
    # inconnue = publique
    if not found and not index.incomplete and not pub.unchecked:
        return None
    where = target or "an unresolved repository"
    if found:
        return ("ameesh #9865: publication refused on %s (public or unknown visibility): "
                "the text cites private repository content: %s. Nothing was published. "
                "Put these details in the internal lot note (`ameesh work note <lot> -`) "
                "and publish a text without any private title or reference."
                % (where, ", ".join(found[:8])
                   + (" and %d more" % (len(found) - 8) if len(found) > 8 else "")))
    if pub.unchecked:
        return ("ameesh #9865: publication refused on %s (public or unknown visibility): "
                "%s publishes a text the guard cannot read (commits, editor), so it "
                "could not be checked for private content. Nothing was published. Pass "
                "the text with --title and --body or --body-file instead."
                % (where, ", ".join(pub.unchecked)))
    unread = ["%s (%s)" % (label, index.causes[label]) if label in index.causes
              else label for label in index.incomplete]
    return Inconclusive(
        "ameesh #9865: publication inconclusive on %s (public or unknown visibility): "
        "%s could not be checked in full%s, so the text could not be checked for "
        "private content; no private content was found in what was read. Nothing was "
        "published. Retry once GitHub answers (exit %d), or put the details in the "
        "internal lot note (`ameesh work note <lot> -`)."
        % (where, ", ".join(unread),
           " after %d retry" % attempts if attempts else "", INCONCLUSIVE_EXIT))


def _scan(index, pub, target):
    found = []
    for text in pub.texts:
        for ref in index.findings(text, target=target):
            if ref not in found:
                found.append(ref)
    return found


def _warn(warning):
    try:  # stderr peut être fermé
        sys.stderr.write("ameesh #9865: publication guard: %s\n" % warning)
    except Exception:  # noqa: BLE001
        pass

def _cwd_repo(cwd):
    try:
        proc = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True,
                              text=True, timeout=5, cwd=cwd or None)
    except (OSError, subprocess.SubprocessError):
        return None
    url = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    match = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
    return _norm_repo(match.group(1), match.group(2)) if match else None
