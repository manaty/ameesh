# SPDX-License-Identifier: AGPL-3.0-only
"""Identité GitHub d'un agent, et journal de ses gestes `gh` (#1645).

Constat du 15/10/2026 : la CI du paquet de 11 h a été annulée à 13:46 sans
auteur identifiable. Tous les tours héritaient de l'environnement de
l'exécuteur, donc du jeton de l'owner (`GH_TOKEN` de `~/.config/ameesh/env`,
sinon `~/.config/gh/hosts.yml`), et aucun geste `gh` lancé par un agent
n'était consigné. Ce module ferme les deux trous, de façon réversible, et son
`gh` généré marque les commentaires directs d'un tour (#2848) :

1. **Journal** (actif par défaut) : le tour reçoit en tête de `PATH` un `gh`
   généré qui écrit une ligne JSON (agent, tour, lot, rôle, commande) dans
   `<state>/github/gestes-AAAA-MM.jsonl` **avant** d'exécuter le vrai `gh`
   (`execv` : code de sortie, signaux et entrées-sorties inchangés). Une
   écriture impossible n'empêche jamais la commande. `ameesh github gestes`
   répond à « qui a annulé ce run ? ». C'est une attribution, pas une
   contrainte : un appel du vrai `gh` par son chemin absolu, ou de l'API par
   `curl`, échappe au journal.
   Depuis #2853, le `gh` généré **refuse** en plus `pr merge --auto` quand
   GitHub ne peut pas attendre le vert : `allow_auto_merge` désactivé sur le
   dépôt, ou branche sans protection portant des checks requis. Sans cela,
   `gh pr merge --auto --match-head-commit` fusionne aussitôt (paquet 111,
   PR manaty/nexlink#1849, 2026-10-20 : fusion 25 s après le dispatch de la
   CI). Le refus nomme la file de fusion, qui attend la CI verte sur la tête
   gelée. Depuis #10262, il refuse aussi un `gh pr merge` d'une PR
   `release/*` vers la branche de production compilée du projet
   (`projects.<p>.production.branch`) : le geste canon est
   `release-pr-proof.mjs merge --apply` ou `ameesh work merge-pr`, jamais
   `gh pr merge` brut (canon §2). Les autres gestes `gh` ne sont pas filtrés.
2. **Identité par rôle** (inerte sans configuration) : le fichier
   `<config>/github-identities.json` associe des agents à un rôle et un rôle
   à un fichier de jeton. Si le jeton du rôle est lisible, le tour porte ce
   jeton (`GH_TOKEN`), un `GH_CONFIG_DIR` vide (le `hosts.yml` de l'owner
   n'est plus lu) et un assistant d'identification git pour
   `https://github.com` ; `GITHUB_TOKEN` hérité est retiré. Sans fichier, ou
   sans jeton lisible, rien ne change : le tour garde l'identité héritée, et
   le journal le dit (`role` vide, `identity: inherited`).

Le `gh` généré ajoute aussi le marqueur `<!-- ameesh:work-stage:v1 … -->` aux
commentaires `gh issue comment` et `gh pr comment` d'un tour d'agent, quand le
corps n'en porte pas déjà un ; hors d'un tour (shell humain, session attachée
sans identifiant de tour), le corps est laissé intact.

Format de `github-identities.json` (aucun secret dedans, seulement des
chemins vers des fichiers 0600) ::

    {"journal": true,
     "default_role": "agent",
     "roles": {
       "agent":  {"token_file": "~/.config/ameesh/github/agent.token"},
       "pilote": {"token_file": "~/.config/ameesh/github/pilote.token",
                  "agents": ["mesh-design", "orchestrateur"]}}}

Les droits minimaux par rôle et ce que l'owner doit créer avant
d'activer sont dans `docs/design/etudes/github-identites.md`.
"""
from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import re
import shutil
import stat
import sys

CONFIG_NAME = "github-identities.json"
#: variables lues par le `gh` généré
ENV_REAL = "AMEESH_GH_REAL"
ENV_JOURNAL = "AMEESH_GH_JOURNAL"
ENV_ROLE = "AMEESH_GH_ROLE"
#: le filtre du journal, partagé par le `gh` généré (qui l'embarque) et par
#: ce module (`sanitize_argv`). Liste blanche sémantique : ne sont consignés
#: que la commande et la sous-commande connues, les noms d'options connues,
#: la valeur d'une option d'identifiant (`--repo`, `--match-head-commit`…) et,
#: pour les seules commandes dont les positions sont des identifiants (`pr`,
#: `run`, `api`…), leurs arguments de forme identifiant. Tout le reste devient
#: `[valeur]`, un jeton reconnaissable `[jeton]`. Dès que l'alignement des
#: options et de leurs valeurs n'est plus certain — option inconnue, option
#: courte à valeur collée, ou option à valeur suivie d'un argument qui
#: commence par un tiret — plus rien n'est consigné. Rien n'est tronqué.
SANITIZE = r"""
_JETON = re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}")
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/#:@+-]{0,99}")
#: commandes et sous-commandes consignées en clair
_COMMANDES = {
    "pr": {"list", "view", "create", "merge", "close", "reopen", "edit", "checks",
           "comment", "review", "ready", "diff", "checkout", "status", "update-branch",
           "lock", "unlock"},
    "issue": {"list", "view", "create", "close", "reopen", "edit", "comment",
              "status", "lock", "unlock", "delete", "transfer", "pin", "unpin"},
    "run": {"list", "view", "cancel", "rerun", "watch", "delete", "download"},
    "workflow": {"list", "view", "run", "enable", "disable"},
    "release": {"list", "view", "create", "edit", "delete", "upload", "download"},
    "label": {"list", "create", "edit", "delete", "clone"},
    "repo": {"view", "list", "clone", "create", "edit", "fork", "sync",
             "set-default"},
    "cache": {"list", "delete"},
    "secret": {"list", "set", "delete"},
    "variable": {"list", "set", "get", "delete"},
    "search": {"code", "commits", "issues", "prs", "repos"},
    "auth": {"status", "token", "login", "logout", "setup-git", "refresh",
             "switch"},
    "api": None, "status": None, "browse": None,
}
#: commandes dont les arguments positionnels sont des identifiants
_POS_IDENT = frozenset(("pr", "issue", "run", "workflow", "release", "label",
                        "repo", "cache", "api"))
#: options d'identifiant : leur valeur est consignée si elle en a la forme,
#: pour les commandes de `_POS_IDENT` seulement
_SURES = frozenset((
    "--repo", "-R", "--branch", "--head", "--base", "-B", "--match-head-commit",
    "--label", "--add-label", "--remove-label", "--workflow",
    "--method", "-X", "--state", "--limit", "-L", "--status", "--event",
    "--user", "--commit", "--ref", "--job", "--attempt", "--author",
    "--assignee", "--milestone", "--hostname", "--org", "--env", "--name"))
#: options à valeur libre : leur valeur n'est jamais consignée
_LIBRES = frozenset((
    "--body", "-b", "--json", "--body-file", "-F", "--title", "-t", "--field", "-f",
    "--raw-field", "--header", "-H", "--input", "--jq", "-q", "--template",
    "--message", "-m", "--notes", "--notes-file", "-n", "--search", "-S",
    "--subject", "--env-file", "--app", "-a", "--reviewer", "-r",
    "--add-reviewer", "--remove-reviewer", "--add-assignee",
    "--remove-assignee", "--visibility", "--description", "-d", "--key",
    "--cache", "--target", "--tag", "--discussion-category", "--comment", "-c"))
#: options sans valeur **dans toutes les sous-commandes** de gh : l'argument
#: suivant n'est pas leur valeur. Une option booléenne ici, à valeur ailleurs
#: (`--comment`/`-c` : booléen de `pr review`, texte de `pr close`), n'y est
#: pas : traitée comme option à valeur, elle masque au pire un argument de
#: trop, jamais l'inverse. Vérifié contre l'aide de gh 2.100 (224 commandes) :
#: `-h`, `-i`, `-w` ont une valeur dans certaines sous-commandes, ils n'y sont pas.
_BOOLS = frozenset((
    "--auto", "--squash", "--merge", "--rebase", "--delete-branch",
    "--admin", "--disable-auto", "--draft", "--web", "--yes", "-y",
    "--force", "--paginate", "--silent", "--include", "--verbose",
    "--exit-status", "--failed", "--log", "--log-failed", "--watch", "--fill",
    "--fill-first", "--fill-verbose", "--help", "--no-maintainer-edit",
    "--approve", "--request-changes", "--slurp", "--prerelease",
    "--generate-notes", "--verify-tag", "--clobber", "--undo"))


def _valeur(v):
    if _JETON.search(v):
        return "[jeton]"
    return v if _IDENT.fullmatch(v) else "[valeur]"


def _positionnel(a):
    chemin, q, _ = a.partition("?")
    tete = "/" if chemin.startswith("/") else ""
    v = tete + _valeur(chemin[len(tete):])
    if v != chemin:
        return "[jeton]" if _JETON.search(chemin) else "[valeur]"
    return v + "?[valeur]" if q else v


def _option(a):
    # (nom, valeur collée ou None) ; nom None si l'option est inconnue
    if a.startswith("--"):
        nom, egal, v = a.partition("=")
        v = v if egal else None
    else:
        nom, v = a[:2], (a[2:] or None)
    if nom in _SURES or nom in _LIBRES or (nom in _BOOLS and v is None):
        return nom, v
    return None, v


def sanitize_argv(argv):
    # Les positionnels ne sont consignés qu'avant la première option : après,
    # une erreur d'arité (booléen pris pour option à valeur ou l'inverse) ne
    # peut que masquer davantage, jamais faire passer une valeur pour un
    # identifiant.
    out, mots, attente, option_vue = [], [], None, False

    def sure(nom):
        # une option d'identifiant ne l'est que pour les commandes connues
        # (`--user` est booléen de `secret set`, `--status` de `codespace`)
        return nom in _SURES and bool(mots) and mots[0] in _POS_IDENT \
            and mots[-1] != "[commande]"

    for i, a in enumerate(argv):
        if attente is not None:
            if a.startswith("-") and a != "-":
                # la « valeur » ressemble à une option : si gh tient l'option
                # pour un booléen (`pr review -a`), c'est elle qu'il lit comme
                # option (`--body`), et l'argument d'après est un corps libre
                # qu'on prendrait pour une option sûre. L'alignement est
                # perdu : plus rien n'est consigné.
                out.extend("[valeur]" for _ in argv[i:])
                break
            out.append(_valeur(a) if sure(attente) else "[valeur]")
            attente = None
            continue
        if a == "--":
            out.append("--")
            out.extend("[valeur]" for _ in argv[i + 1:])
            break
        if a.startswith("-") and a != "-":
            option_vue = True
            nom, v = _option(a)
            if nom is None or (v is not None and not a.startswith("--")):
                # inconnue, ou courte à valeur collée (`-ab` est aussi un
                # groupe de booléens pour gh, dont le dernier peut prendre
                # l'argument suivant) : booléen ou non, on ne sait pas, plus
                # rien n'est consigné
                out.append("[option]")
                out.extend("[valeur]" for _ in argv[i + 1:])
                break
            if v is not None:
                out.append(nom + "=" + (_valeur(v) if sure(nom) else "[valeur]"))
            else:
                out.append(nom)
                attente = None if nom in _BOOLS else nom
            continue
        if option_vue:
            out.append("[jeton]" if _JETON.search(a) else "[valeur]")
        elif not mots:
            mots.append(a if a in _COMMANDES else "[commande]")
            out.append(mots[-1])
        elif len(mots) == 1 and _COMMANDES.get(mots[0]):
            mots.append(a if a in _COMMANDES[mots[0]] else "[commande]")
            out.append(mots[-1])
        elif mots[0] in _POS_IDENT and mots[-1] != "[commande]":
            out.append(_positionnel(a))
        else:
            out.append("[valeur]")
    return out
"""
_ns: dict = {"re": re}
exec(SANITIZE, _ns)  # noqa: S102 — source constante de ce module
sanitize_argv = _ns["sanitize_argv"]

#: #2848 : le `gh` d'un tour d'agent marque lui-même ses commentaires d'étape.
#: Il n'agit que dans un tour du maillage (`AGENT_MAIL_NAME` + `AMEESH_TURN_ID`),
#: jamais dans un shell humain, et préserve un marqueur déjà présent. Les corps
#: `--body`/`-b` et `--body-file`/`-F` (fichier ou `-`) sont couverts ; le mode
#: éditeur interactif (`--editor`) est laissé intact et signalé.
COMMENT_MARKER = r'''
def _annotated(argv):
    if not (os.environ.get("AGENT_MAIL_NAME") and os.environ.get("AMEESH_TURN_ID")):
        return argv
    if len(argv) < 2 or argv[0] not in ("issue", "pr"):
        return argv
    if argv[1] in ("close", "reopen"):
        closing = True
    elif argv[1] == "comment":
        closing = False
    else:
        return argv
    if "--delete-last" in argv:
        return argv
    lot = "".join(c for c in os.environ.get("AMEESH_LOT", "") if c.isdigit()) or "0"
    marker = "<!-- ameesh:work-stage:v1 lot=%s event=manual -->" % lot

    def annotated(body):
        if "<!-- ameesh:" in body or not body.strip():
            return body
        return body.rstrip("\n") + "\n\n" + marker

    def read_body(path):
        if path == "-":
            return sys.stdin.buffer.read().decode("utf-8", "replace")
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()

    if closing:
        # #6103 : `close`/`reopen --comment` pose aussi un commentaire du
        # ticket ; sans marqueur, la veille GitHub le lisait comme une entrée
        # externe (escalade #196831).
        for index, arg in enumerate(argv):
            if arg in ("--comment", "-c"):
                if index + 1 < len(argv):
                    argv[index + 1] = annotated(argv[index + 1])
                return argv
            if arg.startswith("--comment="):
                argv[index] = "--comment=" + annotated(arg[len("--comment="):])
                return argv
            if arg.startswith("-c") and len(arg) > 2 and not arg.startswith("--"):
                body = arg[2:]
                if body.startswith("="):
                    body = body[1:]
                argv[index] = "-c" + annotated(body)
                return argv
        return argv
    # #7475: pflag keeps the last occurrence. Marking the first body
    # leaves the text actually published by gh unmarked. Drop superseded
    # occurrences, without interpreting option-looking body/path values.
    bodies = []
    body_kinds = set()
    index = 2
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg in ("--body", "-b", "--body-file", "-F"):
            if index + 1 >= len(argv):
                return argv
            body_kinds.add("file" if arg in ("--body-file", "-F") else "text")
            bodies.append((index, index + 2))
            index += 2
            continue
        if (arg.startswith(("--body=", "--body-file=")) or
                (arg.startswith(("-b", "-F")) and not arg.startswith("--")
                 and len(arg) > 2)):
            body_kinds.add("file" if arg.startswith(("--body-file=", "-F")) else "text")
            bodies.append((index, index + 1))
        elif arg in ("--repo", "-R", "--attach"):
            index += 1
        index += 1
    if len(body_kinds) > 1:
        return argv  # Preserve gh's rejection of mutually exclusive flags.
    if len(bodies) > 1:
        superseded = {i for start, end in bodies[:-1] for i in range(start, end)}
        argv = [arg for i, arg in enumerate(argv) if i not in superseded]
    for index, arg in enumerate(argv):
        if arg in ("--body", "-b"):
            if index + 1 < len(argv):
                argv[index + 1] = annotated(argv[index + 1])
            return argv
        if arg.startswith("--body="):
            argv[index] = "--body=" + annotated(arg[len("--body="):])
            return argv
        if arg.startswith("-b") and len(arg) > 2:
            body = arg[2:]
            if body.startswith("="):
                body = body[1:]
            argv[index] = "-b" + annotated(body)
            return argv
        if arg in ("--body-file", "-F"):
            if index + 1 >= len(argv):
                return argv
            try:
                body = read_body(argv[index + 1])
            except (OSError, UnicodeError):
                return argv
            return argv[:index] + ["--body", annotated(body)] + argv[index + 2:]
        if arg.startswith("--body-file="):
            try:
                body = read_body(arg[len("--body-file="):])
            except (OSError, UnicodeError):
                return argv
            return argv[:index] + ["--body=" + annotated(body)] + argv[index + 1:]
        if arg.startswith("-F") and len(arg) > 2:
            path = arg[2:]
            if path.startswith("="):
                path = path[1:]
            try:
                body = read_body(path)
            except (OSError, UnicodeError):
                return argv
            return argv[:index] + ["--body=" + annotated(body)] + argv[index + 1:]
    if "--editor" in argv or "-e" in argv:
        sys.stderr.write("ameesh: work-stage marker not added in editor mode\n")
    return argv
'''

#: #2853 : garde déterministe de `gh pr merge --auto`, embarquée dans le `gh`
#: généré. Sur un dépôt sans auto-merge GitHub (`allow_auto_merge=false`,
#: manaty/nexlink et manaty/home), `--auto` ne fait pas attendre le vert : la
#: PR est fusionnée aussitôt. Même chose si la branche n'a pas de protection
#: portant des checks requis : l'auto-merge n'a alors rien à attendre. Le
#: refus est fail-closed (dépôt, PR ou protection illisibles) et renvoie vers
#: la file de fusion d'ameesh, qui atterrit sur la tête gelée dès le vert.
GUARD = r'''
#: options de `gh pr merge` qui prennent la valeur suivante
_MERGE_VALEUR = {"--repo", "-R", "--body", "-b", "--body-file", "-F",
                 "--subject", "-t", "--match-head-commit", "--author-email"}


def _merge_argv(argv):
    """(identifiant de PR ou "", dépôt de l'option --repo ou "") pour un
    `gh pr merge`, sinon None. Les positionnels sont lus hors des options et
    de leurs valeurs ; un `--` termine les options."""
    mots, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            mots.extend(argv[i + 1:])
            break
        if a.startswith("-") and a != "-":
            i += 2 if a in _MERGE_VALEUR else 1
            continue
        mots.append(a)
        i += 1
    if len(mots) < 2 or mots[0] != "pr" or mots[1] != "merge":
        return None
    repo = ""
    for i, a in enumerate(argv):
        if a in ("--repo", "-R"):
            repo = argv[i + 1] if i + 1 < len(argv) else ""
            break
        if a.startswith("--repo="):
            repo = a.partition("=")[2]
            break
        if a.startswith("-R") and len(a) > 2:
            repo = a[2:]
            break
    return (mots[2] if len(mots) > 2 else ""), repo


def _real(real, args, timeout=30):
    import subprocess
    try:
        return subprocess.run([real] + args, capture_output=True, text=True,
                              timeout=timeout)
    except Exception as exc:
        return subprocess.CompletedProcess([real] + args, 1, "", str(exc))


def _bool_opt(argv, name):
    """Valeur booléenne d'une option (`--x`, `--x=true`, `--x=false`), ou
    False. La **dernière** occurrence gagne, comme gh/pflag (`boolValue.Set`
    réaffecte) : `--auto=false --auto` vaut vrai. Les valeurs des options à
    valeur sont sautées : `--body --x` est un corps, pas l'option. Un `--`
    termine les options. Une valeur non reconnue vaut True : le doute refuse."""
    value = False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            break
        if a.startswith("-") and a != "-":
            if a in _MERGE_VALEUR:
                i += 2
                continue
            if a == name:
                value = True
            elif a.startswith(name + "="):
                v = a.partition("=")[2].strip().lower()
                value = v not in ("false", "0", "f", "no", "n")
            i += 1
            continue
        i += 1
    return value


def _identity_of_url(url):
    """(hôte, owner, repo) d'une URL de PR, ou None."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return None
    if not parts.netloc:
        return None
    pieces = [p for p in parts.path.split("/") if p]
    if len(pieces) < 4 or pieces[2] != "pull":
        return None
    return (parts.netloc.lower(), pieces[0], pieces[1])


def _identity_of_repo(repo, host):
    """(hôte, owner, repo) de l'option `--repo`, l'hôte par défaut étant celui
    de la PR ; None si la valeur n'est pas `[HOST/]OWNER/REPO`."""
    value = str(repo or "").strip().strip("/")
    if not value or "://" in value:
        return None
    pieces = value.split("/")
    if len(pieces) == 2:
        return (host, pieces[0], pieces[1])
    if len(pieces) == 3:
        return (pieces[0].lower(), pieces[1], pieces[2])
    return None


def _same_identity(a, b):
    return tuple(str(p).lower() for p in a) == tuple(str(p).lower() for p in b)


def auto_refusal(real, argv):
    """None si `gh pr merge --auto` peut attendre le vert, sinon le refus."""
    auto = _bool_opt(argv, "--auto")
    found = _merge_argv(argv)
    if found is None or not auto:
        return None
    if _bool_opt(argv, "--admin"):
        return ("--admin contourne la protection : l'auto-merge ne garantit "
                "pas d'attendre le vert")
    pr, repo = found
    args = ["pr", "view"] + ([pr] if pr else []) + (
        ["--repo", repo] if repo else []) + ["--json", "baseRefName,url"]
    view = _real(real, args)
    if view.returncode != 0:
        return ("PR illisible (%s) : impossible de prouver que l'auto-merge "
                "attendra la CI"
                % ((view.stderr or view.stdout or "").strip()[:160] or "gh pr view"))
    try:
        row = json.loads(view.stdout or "{}")
    except ValueError:
        return "PR illisible (JSON)"
    if not isinstance(row, dict):
        return "PR illisible (JSON)"
    identity = _identity_of_url(row.get("url"))
    if identity is None:
        return ("URL de la PR illisible : impossible de prouver le dépôt que "
                "l'auto-merge attendra")
    host, owner, name = identity
    given = _identity_of_repo(repo, host)
    if repo and (given is None or not _same_identity(given, identity)):
        return ("l'option --repo %r ne désigne pas la PR résolue (%s/%s/%s) : "
                "refus de contrôler un autre dépôt" % (repo, host, owner, name))
    base = str(row.get("baseRefName") or "")
    if not base:
        return "branche de base illisible : impossible de prouver la protection"
    slug = "%s/%s" % (owner, name)
    info = _real(real, ["api", "--hostname", host, "repos/%s" % slug])
    if info.returncode != 0:
        return ("réglages du dépôt illisibles (%s)"
                % ((info.stderr or info.stdout or "").strip()[:160] or "gh api"))
    try:
        data = json.loads(info.stdout or "{}")
    except ValueError:
        return "réglages du dépôt illisibles (JSON)"
    if not isinstance(data, dict) or not data.get("allow_auto_merge"):
        return ("auto-merge GitHub désactivé sur %s (allow_auto_merge=false) : "
                "GitHub fusionne immédiatement au lieu d'attendre le vert" % slug)
    from urllib.parse import quote
    prot = _real(real, ["api", "--hostname", host,
                        "repos/%s/branches/%s/protection"
                        % (slug, quote(base, safe=""))])
    if prot.returncode != 0:
        return ("branche %s sans protection lisible (%s) : l'auto-merge ne "
                "garantit pas d'attendre la CI"
                % (base, (prot.stderr or prot.stdout or "").strip()[:160]
                   or "gh api"))
    try:
        rules = json.loads(prot.stdout or "{}")
    except ValueError:
        return "protection de %s illisible (JSON)" % base
    checks = (rules.get("required_status_checks") or {}) \
        if isinstance(rules, dict) else {}
    if not (isinstance(checks, dict) and (checks.get("checks") or checks.get("contexts"))):
        return ("branche %s protégée sans check requis : l'auto-merge ne "
                "garantit pas d'attendre la CI" % base)
    return None


def refuse_auto(real, argv):
    """Refuse `pr merge --auto` sans attente possible du vert ; True si refus."""
    message = auto_refusal(real, argv)
    if message is None:
        return False
    sys.stderr.write(
        "ameesh: refus de `gh pr merge --auto` : %s.\n"
        "  Rien n'a été fusionné. Utiliser `ameesh work queue add <lot>` "
        "(atterrissage sur la tête gelée dès la CI verte) ou, pour une PR "
        "touchant .github/workflows/**, `ameesh work merge-pr --lot <lot>`.\n"
        % message)
    sys.stderr.flush()
    return True
'''

#: #10262 : refus en dur d'une fusion `release/*` → branche de production.
#: La règle est née du canon §2 (#10228) : #5059 (release/11do) a été fusionnée
#: par un `gh pr merge --match-head-commit` brut, sans la preuve prod-go, et
#: l'audit post-fusion est resté rouge. La protection de branche GitHub exige
#: un plan payant (403, dépense nouvelle refusée) : le refus est compilé ici.
#: Les branches de production viennent de `projects.<p>.production.branch` et
#: sont figées dans le `gh` généré (`__PRODUCTION_BRANCHES__`), jamais devinées
#: par le shim. Le geste canon est `scripts/release-pr-proof.mjs merge --apply`
#: (qui relit la preuve sur GitHub avec le code de `main`) ou `ameesh work
#: merge-pr` ; le marqueur d'appel est le processus appelant, pas un argument
#: de `gh pr merge` (un argument serait falsifiable par un simple ajout).
#: `ameesh work merge-pr` n'est pas exempté : il fusionne par `gh api`/git,
#: jamais par `gh pr merge` ; une exemption fondée sur son nom serait
#: falsifiable par le paquet `ameesh` chargé (PYTHONPATH, B de revue cx2
#: #53278 et #251784).
RELEASE_GUARD = r'''
#: branches de production compilées : `{projet|dépôt: [branche, projet]}`.
#: Vide : aucun projet ne déclare de production, ou canon illisible.
_PRODUCTION = __PRODUCTION_BRANCHES__


def _production_for(row):
    """(branche, projet, dépôt) de la PR, ou ("", "", "")."""
    if not isinstance(row, dict):
        return "", "", ""
    identity = _identity_of_url(row.get("url"))
    if identity is None:
        return "", "", ""
    _host, owner, name = identity
    slug = "%s/%s" % (owner.casefold(), name.casefold())
    found = _PRODUCTION.get(slug) or _PRODUCTION.get(name.casefold())
    if not found:
        return "", "", ""
    return str(found[0]), str(found[1]), "%s/%s" % (owner, name)


def _repo_production(repo):
    """La branche de prod d'une option `--repo`/`GH_REPO`, sans réseau."""
    value = str(repo or "").strip().strip("/")
    if "://" in value:
        identity = _identity_of_url(value)
        if identity is not None:
            value = "%s/%s" % (identity[1], identity[2])
    pieces = [p for p in value.split("/") if p]
    if not pieces:
        return ""
    found = _PRODUCTION.get("/".join(pieces[-2:]).casefold()) \
        or _PRODUCTION.get(pieces[-1].casefold())
    return str(found[0]) if found else ""


def _ancestor_cmdlines(limit=6):
    """Les (pid, ligne de commande) des ancêtres (parent, grand-parent…)."""
    out = []
    proc = os.path.join(os.sep, "proc")
    pid = os.getppid()
    for _ in range(limit):
        if pid <= 0:
            break
        dossier = os.path.join(proc, "%d" % pid)
        try:
            with open(os.path.join(dossier, "cmdline"), "rb") as fh:
                raw = fh.read()
            out.append((pid, [p.decode("utf-8", "replace")
                              for p in raw.split(b"\0") if p]))
            with open(os.path.join(dossier, "status"), encoding="utf-8") as fh:
                pid = next((int(line.split()[1]) for line in fh
                            if line.startswith("PPid:")), 0)
        except (OSError, ValueError, IndexError):
            break
    return out


def _ancestor_cwd(pid):
    """Le répertoire courant de l'ancêtre `pid`, ou "" si illisible."""
    try:
        return os.readlink(os.path.join(os.sep, "proc", "%d" % pid, "cwd"))
    except OSError:
        return ""


def _git(args, cwd=None):
    """Sortie de git, ou "" (absence, timeout, code non nul)."""
    try:
        import subprocess
        proc = subprocess.run(["git"] + args, cwd=cwd, capture_output=True,
                              text=True, timeout=5)
    except Exception:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _git_hashes(paths, cwd=None):
    """Hash des blobs des fichiers `paths` (même ordre), ou None.

    `--no-filters` : un filtre clean (attributs ou configuration Git) ne peut
    pas faire hacher un autre contenu que les octets du fichier (B de revue
    cx2 #53335). `None` sur échec, liste vide ou nom multiligne (le protocole
    de `--stdin-paths` est ligne à ligne).
    """
    if not paths or any("\n" in nom for nom in paths):
        return None
    try:
        import subprocess
        proc = subprocess.run(
            ["git", "hash-object", "--no-filters", "--stdin-paths"], cwd=cwd,
            input="\n".join(paths) + "\n", capture_output=True, text=True,
            timeout=30)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    trouves = proc.stdout.splitlines()
    return trouves if len(trouves) == len(paths) else None


#: Variables qui font charger du code par l'éditeur de liens ou par Node avant
#: le script : un préchargement peut lancer `gh pr merge` avec l'argv du vrai
#: script sans que ses gardes aient tourné (B de revue cx2 #53298, #53318).
_ENV_CHARGE = ("NODE_OPTIONS", "LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH",
               "GCONV_PATH", "OPENSSL_CONF")


def _guard_env(pid):
    """Les variables de `_ENV_CHARGE` dans l'environnement initial, ou None.

    Seules ces variables sont retenues ; aucune autre valeur de l'environnement
    n'est conservée ni journalisée (canon §7, aucun secret lu). L'environnement
    initial ne change pas quand le processus fait `unsetenv` : un préchargement
    qui se nettoie avant de lancer `gh` reste visible ici.
    """
    try:
        with open(os.path.join(os.sep, "proc", "%d" % pid, "environ"),
                  "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    wanted = {name.encode(): b"" for name in _ENV_CHARGE}
    for entry in raw.split(b"\0"):
        for name in wanted:
            prefix = name + b"="
            if entry.startswith(prefix):
                wanted[name] = entry[len(prefix):]
    return {name.decode(): value.decode("utf-8", "replace")
            for name, value in wanted.items()}


def _node_name(name):
    """Un nom de binaire Node : node, nodejs, node22, node22.4…"""
    name = str(name or "").casefold()
    return name in ("node", "nodejs") or bool(
        re.match(r"^node(?:js)?\d+(?:\.\d+)*$", name))


def _trusted_node(pid):
    """Vrai si l'ancêtre `pid` est le binaire `node` du PATH, pas un usurpateur.

    `argv[0]` ne prouve rien : un exécutable arbitraire peut être lancé avec
    `argv[0]=node` (B de revue cx2 #53309). On lit donc l'exécutable réel de
    l'ancêtre (le lien `exe` du procfs) et son nom (`comm`), et on exige qu'il
    soit exactement le `node` résolu dans le PATH. La garde suppose les outils
    du PATH authentiques (comme `git` et `gh`) ; remplacer `node` dans le PATH
    revient à remplacer l'outil, pas à falsifier le marqueur.
    """
    try:
        dossier = os.path.join(os.sep, "proc", "%d" % pid)
        exe = os.path.realpath(os.path.join(dossier, "exe"))
        with open(os.path.join(dossier, "comm"), encoding="utf-8",
                  errors="replace") as fh:
            comm = fh.read().strip()
    except OSError:
        return False
    if not _node_name(os.path.basename(exe)) or not _node_name(comm):
        return False
    found = shutil.which("node")
    return bool(found) and os.path.realpath(found) == exe


def _remote_slug(value):
    """`owner/repo` d'une URL de remote git, ou ""."""
    value = str(value or "").strip().rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    if not value:
        return ""
    if "://" in value:
        from urllib.parse import urlsplit
        try:
            path = urlsplit(value).path
        except ValueError:
            return ""
        pieces = [p for p in path.split("/") if p]
    else:
        after = value.split(":", 1)[1] if ":" in value else value
        pieces = [p for p in after.split("/") if p]
    if len(pieces) < 2:
        return ""
    return "%s/%s" % (pieces[-2], pieces[-1])


def _cwd_repository():
    """`owner/repo` du checkout courant, lu de git et sans réseau."""
    return _remote_slug(_git(["config", "--get", "remote.origin.url"]))


def _scripts_tree_matches(root, branch):
    """`scripts/` du checkout est-il exactement l'arbre de origin/<branch> ?

    La comparaison porte sur les contenus (hash-object sans filtre) et sur la
    liste des fichiers, sans passer par `git diff`/`git status` : ces commandes
    respectent assume-unchanged et skip-worktree, qui masquent une modification
    (B de revue cx2 #53327). Un filtre clean local ne peut pas faire hacher un
    autre contenu que les octets du fichier (B de revue cx2 #53335). Les
    fichiers non suivis, même ignorés, sont vus par le parcours du répertoire.
    """
    liste = _git(["ls-tree", "-r", "-z", "origin/%s" % branch, "--", "scripts/"],
                 cwd=root)
    if not liste:
        return False
    attendus = {}
    for entree in liste.split("\0"):
        if not entree:
            continue
        meta, sep, chemin = entree.partition("\t")
        bits = meta.split()
        if not sep or len(bits) < 3 or bits[1] != "blob":
            return False
        attendus[chemin] = bits[2]
    presents = set()
    for dossier, _sous, noms in os.walk(os.path.join(root, "scripts")):
        for nom in noms:
            chemin = os.path.join(dossier, nom)
            if not os.path.isfile(chemin):  # fifo, socket, appareil…
                return False
            presents.add(os.path.relpath(chemin, root).replace(os.sep, "/"))
    if presents != set(attendus):
        return False
    ordre = sorted(attendus)
    hashes = _git_hashes(ordre, cwd=root)
    if hashes is None:
        return False
    return all(h == attendus[chemin] for h, chemin in zip(hashes, ordre))


def _proof_script_trusted(script):
    """Le fichier exécuté est-il le vrai `scripts/release-pr-proof.mjs` ?

    Le seul nom ne prouve rien : un fichier arbitraire lancé par node avec
    `merge` obtiendrait le marqueur (B de revue cx2). On exige donc que le
    script soit `scripts/release-pr-proof.mjs` dans un checkout dont l'origine
    est un dépôt de production, et que son contenu soit exactement le blob de
    `origin/<branche de prod>` — la même règle que `assertBaseGate` du script.
    Tout `scripts/` doit aussi être l'arbre de `origin/<prod>`, sans
    modification ni fichier non suivi, comparé par contenu et indépendamment
    de l'index (assume-unchanged, skip-worktree : B de revue cx2 #53327) : le
    script importe `./prod-owner-decision.mjs`, qui serait sinon relu depuis le
    checkout (constat #53299). Un faux script, ou un script
    modifié, ne passe pas ; le vrai script, lui, a déjà relu la preuve avant
    d'appeler `gh pr merge`.
    """
    real = os.path.realpath(script)
    root = _git(["rev-parse", "--show-toplevel"], cwd=os.path.dirname(real))
    if not root:
        return False
    if not real.startswith(os.path.realpath(root) + os.sep):
        return False
    rel = os.path.relpath(real, root).replace(os.sep, "/")
    if rel != "scripts/release-pr-proof.mjs":
        return False
    origin = _remote_slug(_git(["config", "--get", "remote.origin.url"],
                               cwd=root))
    branch = _repo_production(origin)
    if not branch:
        return False
    if not _scripts_tree_matches(root, branch):
        return False
    expected = _git(["rev-parse", "--verify",
                     "origin/%s:scripts/release-pr-proof.mjs" % branch],
                    cwd=root)
    actual = _git(["hash-object", "--no-filters", "--", real], cwd=root)
    return bool(expected) and expected == actual


def _canonical_merge():
    """Vrai si le `gh pr merge` vient d'un geste canon, prouvé par son auteur.

    Le marqueur n'est pas un argument de `gh pr merge` (il serait falsifiable
    par un simple argument) : c'est la ligne de commande du processus qui a
    lancé le `gh` généré. Pour le script de release, le nom ne suffit pas : on
    vérifie aussi que l'ancêtre est le vrai binaire `node` du PATH (pas un
    exécutable lancé avec `argv[0]=node`, B de revue cx2 #53309), que le
    fichier exécuté est le blob de `origin/<prod>` et que tout `scripts/` est
    l'arbre de production (B de revue cx2), sans variable de
    préchargement (`NODE_OPTIONS`, `LD_PRELOAD`…) qui exécuterait du code avant
    le script. Un chemin relatif se résout
    contre le cwd de l'ancêtre node, pas contre celui du shim (N de revue
    #53266). `ameesh work merge-pr` n'est pas exempté : il fusionne
    par `gh api`/git, jamais par `gh pr merge`, et une exemption par son nom
    serait falsifiable par le paquet `ameesh` chargé (PYTHONPATH, B de revue
    cx2 #53278 et #251784).
    """
    for pid, cmd in _ancestor_cmdlines():
        if not cmd:
            continue
        base = os.path.basename(cmd[0]).casefold()
        if base.startswith(("sh", "bash", "dash", "zsh", "ksh", "fish")):
            continue
        if not _node_name(base) or len(cmd) < 2:
            continue
        # `argv[0]` se falsifie : il faut l'exécutable réel (B de revue cx2
        # #53309) ; l'environnement illisible ne prouve rien.
        if not _trusted_node(pid):
            continue
        # `NODE_OPTIONS=--require/--import`, `LD_PRELOAD`/`LD_AUDIT`/…
        # exécutent du code avant le script : la ligne de commande resterait
        # celle du script authentique (B de revue cx2 #53298 et #53318,
        # constat #53299). On refuse si un préchargement est visible, soit
        # dans l'environnement initial de l'ancêtre (même nettoyé par un
        # `unsetenv`), soit dans celui du shim ; un environnement illisible ne
        # prouve rien.
        if any(os.environ.get(name) for name in _ENV_CHARGE):
            continue
        env = _guard_env(pid)
        if env is None or any(env.values()):
            continue
        # Node exécute son premier argument non-option. `node -e <code>
        # scripts/release-pr-proof.mjs merge` exécute le code, pas le fichier :
        # le chemin authentique passé en argument ne prouve rien (B de revue
        # cx2 #251808). On exige donc le script en position 1, sans option
        # avant lui ; ses propres arguments viennent après.
        script = cmd[1]
        if script != "release-pr-proof.mjs" \
                and not script.endswith("/release-pr-proof.mjs"):
            continue
        if not os.path.isabs(script):
            cwd = _ancestor_cwd(pid)
            if not cwd:
                continue
            script = os.path.join(cwd, script)
        if any(a == "merge" for a in cmd[2:]) \
                and _proof_script_trusted(script):
            return True
    return False


def release_refusal(real, argv):
    """Le refus `release/*` → production (dict), ou None si rien à refuser."""
    if not _PRODUCTION:  # aucun projet ne déclare de production : rien à garder
        return None
    found = _merge_argv(argv)
    if found is None or _bool_opt(argv, "--disable-auto"):
        return None
    if _canonical_merge():
        return None
    pr, repo = found
    source = repo or os.environ.get("GH_REPO", "")
    known = _repo_production(source)
    args = ["pr", "view"]
    if pr:
        args.append(pr)
    if repo:
        args.extend(["--repo", repo])
    args.extend(["--json", "headRefName,baseRefName,url,number"])
    view = _real(real, args)
    if view.returncode != 0:
        if not source:  # usage courant depuis un checkout : lire l'origine
            source = _cwd_repository()
            known = _repo_production(source)
        if known:
            return {"why": "PR illisible (%s) : impossible de prouver qu'elle "
                           "n'est pas une release/* vers la production %s"
                           % ((view.stderr or view.stdout or "").strip()[:160]
                              or "gh pr view", known),
                    "pr": pr, "repo": source}
        return None
    try:
        row = json.loads(view.stdout or "{}")
    except ValueError:
        row = None
    if not isinstance(row, dict):
        if not source:
            source = _cwd_repository()
            known = _repo_production(source)
        if known:
            return {"why": "PR illisible (JSON) : impossible de prouver qu'elle "
                           "n'est pas une release/* vers la production %s" % known,
                    "pr": pr, "repo": source}
        return None
    head = str(row.get("headRefName") or "")
    base = str(row.get("baseRefName") or "")
    branch, project, slug = _production_for(row)
    if not branch:
        if not source:
            source = _cwd_repository()
            known = _repo_production(source)
        if known:
            branch, project, slug = known, source, source
    if not branch:
        return None
    if not head or not base:
        if known:
            return {"why": "tête ou base illisible : impossible de prouver que "
                           "la PR n'est pas une release/* vers la production %s"
                           % branch,
                    "pr": pr, "repo": slug or repo}
        return None
    if not head.startswith("release/") or base != branch:
        return None
    number = row.get("number")
    pr_text = str(number) if isinstance(number, int) else (pr or "?")
    return {"why": "PR #%s est une release/* (%s) vers la branche de production "
                   "%s de %s." % (pr_text, head, base, project),
            "pr": pr_text, "repo": slug or repo}


def refuse_release(real, argv):
    """Refuse une fusion release/* → production ; True si refus."""
    found = release_refusal(real, argv)
    if found is None:
        return False
    repo = found.get("repo") or "<dépôt>"
    pr = found.get("pr") or "<PR>"
    sys.stderr.write(
        "ameesh: refus de `gh pr merge` : %s\n"
        "  Le geste canon est `node scripts/release-pr-proof.mjs merge --pr %s "
        "--repo %s --apply` (depuis un checkout de origin/main) ou "
        "`ameesh work merge-pr` ; `gh pr merge` brut, `--auto` et la file de "
        "fusion sont exclus sur ce chemin (canon §2, #10228).\n"
        "  Rien n'a été fusionné.\n" % (found["why"], pr, repo))
    sys.stderr.flush()
    return True
'''


#: le `gh` généré. Volontairement autonome (bibliothèque standard seule) : il
#: tourne sous l'interpréteur de l'exécuteur, sans importer ameesh.
SHIM = r'''#!{python}
# ameesh #1645 : journal des gestes gh ; #2848 : marqueur des commentaires ;
# #2853 : garde `pr merge --auto` ; #10262 : refus release/* → production ;
# #6649 : réserve de quota des sondages ; #9865 : aucun contenu d'un dépôt
# privé dans un ticket public.
# Fichier généré par l'exécuteur, ne pas éditer ; il est réécrit à chaque tour.
import json, os, re, shutil, sys, time
{sanitize}
{marker}
{guard}
{release_guard}
real = os.environ.get("{real}", "")
if not real:
    # #11526 : lancé hors de `ameesh role run` (variable vide ou absente), le
    # vrai gh est cherché dans le PATH, le dossier de ce `gh` exclu.
    # Chaque entrée est essayée seule (jamais `which(path="")`, qui retombe
    # sur le dossier courant) ; tout candidat qui se résout en ce fichier,
    # lien compris, est écarté.
    _self = os.path.realpath(sys.argv[0] or __file__)
    for _d in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not _d or os.path.realpath(_d) == os.path.dirname(_self):
            continue
        _c = os.path.join(_d, "gh")
        if (os.path.isfile(_c) and os.access(_c, os.X_OK)
                and os.path.realpath(_c) != _self):
            real = _c
            break
if not real or not os.access(real, os.X_OK):
    sys.stderr.write("ameesh: vrai gh introuvable ({real}=%r)\n" % real)
    sys.exit(127)
journal = os.environ.get("{journal}", "")
if journal:
    try:
        line = json.dumps({{
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "agent": os.environ.get("AGENT_MAIL_NAME", ""),
            "turn": os.environ.get("AMEESH_TURN_ID", ""),
            "lot": os.environ.get("AMEESH_LOT", ""),
            "role": os.environ.get("{role}", ""),
            "host": os.environ.get("AMEESH_HOST", ""),
            "pid": os.getpid(), "ppid": os.getppid(),
            "cwd": os.getcwd(), "argv": sanitize_argv(sys.argv[1:])}}, ensure_ascii=False)
        path = time.strftime(journal)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception as exc:  # le journal ne bloque jamais la commande
        try:  # stderr peut être fermé : l'avertissement non plus
            sys.stderr.write("ameesh: journal gh non écrit (%s)\n" % exc)
            sys.stderr.flush()
        except Exception:
            pass
try:
    argv = _annotated(sys.argv[1:])
except Exception:  # le marqueur ne bloque jamais la commande
    argv = sys.argv[1:]
# #6649: no API request to check the reserve; the shared response headers
# are already on disk. Without ameesh importable, or an unreadable cache,
# the command runs unguarded.
try:
    from ameesh.github_budget import reserve_reason
    reason = reserve_reason(argv)
except (ImportError, OSError, ValueError):
    reason = None
if reason:
    sys.stderr.write(reason + "\n")
    sys.exit(75)
# #9865: no title nor reference of a private repository in a public ticket.
# The standard input read by the check is handed back to the real gh.
_stdin = []


def _say(text):
    try:  # stderr peut être fermé : le message non plus
        sys.stderr.write(text + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _read_stdin():
    if not _stdin:
        _stdin.append(sys.stdin.buffer.read().decode("utf-8", "replace"))
    return _stdin[0]


def _writes(args):
    """Sans la garde : `gh issue|pr` qui écrit, ou `gh api` hors lecture."""
    if args[:1] in (["issue"], ["pr"]):
        return args[1:2] in (["create"], ["comment"], ["edit"], ["close"], ["reopen"],
                             ["review"], ["merge"])
    if args[:1] != ["api"]:
        return False
    for i, arg in enumerate(args):
        if arg in ("-X", "--method"):
            return i + 1 >= len(args) or args[i + 1].upper() not in ("GET", "HEAD")
        if arg.startswith(("--method=", "-X")) and len(arg) > 2:
            return arg.split("=", 1)[-1].lstrip("-X").upper() not in ("GET", "HEAD")
        if arg.split("=", 1)[0] in ("-f", "-F", "--field", "--raw-field", "--input") \
                or arg[:2] in ("-f", "-F"):
            return True
    return False


try:
    # #9865/#9880 : la garde est TOUJOURS celle de l'ameesh qui a écrit ce gh.
    # Un ameesh plus ancien visible dans l'environnement de l'exécuteur (venv
    # partagé pendant un déploiement) peut déjà porter `github_publication` :
    # un import qui réussit ne prouve pas sa version. La racine de l'auteur
    # passe donc devant sans condition, et le paquet déjà chargé est oublié.
    sys.path.insert(0, {package_root!r})
    for _name in [m for m in sys.modules
                  if m == "ameesh" or m.startswith("ameesh.")]:
        del sys.modules[_name]
    from ameesh.github_publication import refusal
except Exception as exc:  # garde absente : aucune écriture ne part (fail closed)
    refusal = None
    if _writes(argv):
        _say("ameesh #9865: publication guard unavailable (%s): nothing was "
             "published; run gh from a turn where ameesh is importable" % exc)
        sys.exit(1)
if refusal is not None:
    try:
        refused = refusal(argv, _read_stdin)
    except Exception as exc:  # doute : rien n'est publié (fail closed)
        refused = ("ameesh #9865: publication guard failed (%s): nothing was "
                   "published" % exc.__class__.__name__)
    if refused:
        _say(refused)
        # #11484 : non concluant (lecture GitHub) = 75, à relancer ; contenu = 1
        sys.exit(75 if getattr(refused, "inconclusive", False) else 1)
    if _stdin:
        import tempfile
        _fh = tempfile.TemporaryFile()
        _fh.write(_stdin[0].encode("utf-8"))
        _fh.seek(0)
        os.dup2(_fh.fileno(), 0)
if refuse_auto(real, argv):
    sys.exit(1)
if refuse_release(real, argv):
    sys.exit(1)
os.execv(real, [real] + argv)
'''


def config_path(config_dir: str) -> str:
    return os.path.join(config_dir, CONFIG_NAME)


def load_config(config_dir: str) -> tuple[dict, str]:
    """(configuration, problème). Absente : ({}, ""). Illisible : ({}, raison),
    et l'appelant garde l'identité héritée."""
    path = config_path(config_dir)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as exc:
        return {}, "%s illisible (%s)" % (path, exc)
    if not isinstance(data, dict):
        return {}, "%s : objet JSON attendu" % path
    return data, ""


#: un nom de rôle sert de nom de dossier (`gh-config/<rôle>`)
ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def role_of(config: dict, agent: str) -> str:
    """Le rôle de l'agent : celui qui le nomme, sinon `default_role`. Un rôle
    mal formé (nom, type) est ignoré."""
    roles = config.get("roles")
    if not isinstance(roles, dict):
        return ""
    valides = {nom: role for nom, role in roles.items()
               if isinstance(nom, str) and ROLE_RE.fullmatch(nom)
               and isinstance(role, dict)}
    for nom, role in sorted(valides.items()):
        agents = role.get("agents")
        if isinstance(agents, list) and agent in agents:
            return nom
    defaut = config.get("default_role")
    return defaut if isinstance(defaut, str) and defaut in valides else ""


def _read_token(path: str) -> tuple[str, str]:
    """(jeton, problème). Le fichier doit être un fichier ordinaire et privé
    (aucun droit groupe ou autres) : un jeton lisible par d'autres comptes
    n'est pas utilisé, un FIFO ne bloque pas le tour."""
    path = os.path.expanduser(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return "", "%s : fichier ordinaire attendu" % path
            if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                return "", "%s : droits %o trop larges (0600 attendu)" % (
                    path, stat.S_IMODE(st.st_mode))
            with os.fdopen(os.dup(fd), encoding="utf-8") as fh:
                jeton = fh.read().strip()
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        return "", "%s illisible (%s)" % (path, exc)
    if not jeton or any(c.isspace() for c in jeton):
        return "", "%s : jeton vide ou mal formé" % path
    return jeton, ""


def _resolve(config_dir: str, agent: str) -> tuple[dict, str]:
    """(résolution sans secret, jeton). Le jeton n'est lu qu'ici, une fois :
    `identity: role` implique un jeton non vide."""
    config, probleme = load_config(config_dir)
    role = role_of(config, agent) if config else ""
    out = {"agent": agent, "role": role, "identity": "inherited",
           "token_file": "", "problem": probleme,
           "journal": config.get("journal", True) is not False}
    jeton = ""
    if role:
        fichier = config["roles"][role].get("token_file")
        if not isinstance(fichier, str) or not fichier:
            out["problem"] = "rôle %s sans token_file" % role
        else:
            out["token_file"] = fichier
            jeton, probleme = _read_token(fichier)
            if jeton:
                out["identity"] = "role"
            else:
                out["problem"] = probleme
    return out, jeton


def resolve(config_dir: str, agent: str) -> dict:
    """L'identité GitHub d'un agent, sans jamais rendre le jeton lui-même :
    {role, identity: role|inherited, token_file, problem, journal}."""
    return _resolve(config_dir, agent)[0]


def real_gh(path_env: str, shim_dir: str) -> str:
    """Le vrai `gh` du PATH, le dossier du `gh` généré exclu (pas de boucle)."""
    shim_dir = os.path.realpath(shim_dir)
    dossiers = [d for d in path_env.split(os.pathsep)
                if d and os.path.realpath(d) != shim_dir]
    return shutil.which("gh", path=os.pathsep.join(dossiers)) or ""


def compiled_production_branches(cfg) -> dict[str, list[str]]:
    """#10262 : les branches de production compilées du canon, par projet et
    par dépôt, dans la forme `{clé: [branche, projet]}`.

    La source est `projects.<projet>.production.branch` (lecteur strict des
    mécaniques, #3022), lue à l'endroit exact du canon appliqué (#10339) :
    `<prefix>/processus/mecanique.yaml` quand le canon vit dans un
    sous-répertoire, la racine sinon. Seule cette table lit un préfixe ; les
    autres consommateurs gardent le refus de `mechanics.configured` (leur
    échec est le refus, celui de la garde de fusion serait une autorisation
    silencieuse). Un projet `production: none` (ameesh, canon §14) n'entre
    pas dans la table ; un canon illisible, ou le document de son préfixe
    absent ou illisible, lève, et `apply` garde le shim sans table en le
    disant. Les clés sont le nom du projet et le dépôt (`owner/repo`, puis son
    nom seul) pour qu'une option `--repo` ou l'URL de la PR retrouve la même
    branche. Aucune branche n'est supposée.
    """
    from . import mechanics

    document = mechanics.configured_in_place(cfg)
    try:
        # Alias de compatibilité déclaré (`plan_github.py`,
        # COMPATIBILITY_ALIASES), comme la sous-commande `quota` plus bas : le
        # registre est vide au profil nu (`AMEESH_MODULES=bare`, CI « profil
        # nu ») et la table doit rester compilée là aussi.
        from . import plan_github
        settings = plan_github.settings_of(cfg)
    except Exception:  # noqa: BLE001 — le nom du projet suffit pour un dépôt homonyme
        settings = None
    out: dict[str, list[str]] = {}
    for override in document.overrides:
        branch = str(override.production_branch or "").strip()
        if not branch:
            continue
        project = override.name
        out[project.casefold()] = [branch, project]
        repo = ""
        if settings is not None:
            try:
                repo = (settings.repo_for(project) or "").strip().strip("/")
            except Exception:  # noqa: BLE001 — même repli que ci-dessus
                repo = ""
        if not repo:
            continue
        slug = repo.casefold()
        out[slug] = [branch, project]
        out[slug.rsplit("/", 1)[-1]] = [branch, project]
    return out


def write_shim(shim_dir: str, python: str | None = None,
               production_branches: dict | None = None) -> str:
    """Écrit le `gh` généré (idempotent, remplacement atomique).

    `production_branches` (#10262) : la table compilée
    `{projet|dépôt: [branche, projet]}` ; absente ou vide, le filtre
    release/* ne peut refuser aucune branche (il ne devine jamais).
    """
    os.makedirs(shim_dir, mode=0o700, exist_ok=True)
    table = json.dumps(production_branches or {}, sort_keys=True)
    contenu = SHIM.format(python=python or sys.executable, real=ENV_REAL,
                          journal=ENV_JOURNAL, role=ENV_ROLE,
                          sanitize=SANITIZE, marker=COMMENT_MARKER,
                          guard=GUARD, release_guard=RELEASE_GUARD.replace(
                              "__PRODUCTION_BRANCHES__", table),
                          package_root=os.path.dirname(
                              os.path.dirname(os.path.abspath(__file__))))
    cible = os.path.join(shim_dir, "gh")
    try:
        with open(cible, encoding="utf-8") as fh:
            if fh.read() == contenu:
                return cible
    except OSError:
        pass
    tmp = "%s.%d.tmp" % (cible, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(contenu)
    os.chmod(tmp, 0o755)
    os.replace(tmp, cible)
    return cible


def journal_pattern(state_dir: str) -> str:
    """Motif `strftime` du journal : un fichier par mois."""
    return os.path.join(state_dir, "github", "gestes-%Y-%m.jsonl")


def _problem(info: dict, texte: str) -> None:
    info["problem"] = (info["problem"] + " ; " if info["problem"] else "") + texte


def apply(env: dict, agent: str, config_dir: str, state_dir: str,
          lot: str | None = None, cfg=None) -> dict:
    """Pose sur `env` (celui du tour) le shim `gh` (journal, marqueur #2848,
    gardes #2853/#10262) et, s'il est configuré, le jeton du rôle. Rend la
    résolution (sans jeton), pour le journal de l'exécuteur. Jamais bloquant :
    chaque étape se prépare sur une copie et n'est publiée qu'entière ; un
    échec laisse l'environnement hérité.

    `cfg` (#10262) : la configuration de l'hôte, pour compiler les branches de
    production du canon dans le shim. Sans elle, la table est vide et le
    filtre release/* ne refuse rien ; un canon illisible, ou absent du
    sous-répertoire du canon appliqué (#10339), est signalé dans `problem`,
    jamais fatal.
    """
    info, jeton = _resolve(config_dir, agent)
    branches: dict = {}
    if cfg is not None:
        try:
            branches = compiled_production_branches(cfg)
        except Exception as exc:  # noqa: BLE001 — le tour part quand même
            _problem(info, "branches de production non compilées (%s: %s) : "
                           "refus release/* inactif"
                     % (type(exc).__name__, " ".join(str(exc).split())[:160]))
    nouveau = dict(env)
    nouveau["AMEESH_GITHUB_STATE"] = state_dir
    if lot:
        nouveau["AMEESH_LOT"] = str(lot)
    nouveau.pop(ENV_ROLE, None)
    if jeton:
        identite = dict(nouveau)
        try:
            # le hosts.yml de l'owner n'est plus lu : un dossier vide, par rôle
            vide = os.path.join(state_dir, "github", "gh-config", info["role"])
            os.makedirs(vide, mode=0o700, exist_ok=True)
        except OSError as exc:
            info["identity"] = "inherited"
            _problem(info, "identité du rôle non posée (%s)" % exc)
        else:
            identite["GH_TOKEN"] = jeton
            identite.pop("GITHUB_TOKEN", None)
            identite.pop("GH_ENTERPRISE_TOKEN", None)
            identite["GH_CONFIG_DIR"] = vide
            identite[ENV_ROLE] = info["role"]
            _git_credential(identite)
            nouveau = identite
    try:
        shim_dir = os.path.join(state_dir, "github", "bin")
        reel = real_gh(nouveau.get("PATH", os.defpath), shim_dir)
        if reel:
            # #2848 : le shim sert aussi au marqueur des commentaires, même si
            # le journal est désactivé par la configuration.
            write_shim(shim_dir, production_branches=branches)
            nouveau[ENV_REAL] = reel
            if info["journal"]:
                nouveau[ENV_JOURNAL] = journal_pattern(state_dir)
            nouveau["PATH"] = shim_dir + os.pathsep + nouveau.get("PATH", os.defpath)
        elif info["journal"]:
            _problem(info, "gh absent du PATH : journal sans objet")
    except OSError as exc:
        _problem(info, "gh non installé (%s)" % exc)
    env.clear()
    env.update(nouveau)
    return info


def _git_credential(env: dict) -> None:
    """git sur `https://github.com` répond avec le jeton du rôle. Une valeur
    vide d'abord vide la liste des assistants hérités (celui de l'owner,
    `gh auth git-credential`) pour cette URL seulement. Les remotes SSH ne
    sont pas concernés (voir l'étude)."""
    try:
        n = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        n = 0
    cle = "credential.https://github.com.helper"
    for valeur in ("", '!f() { echo username=x-access-token; '
                       'echo "password=$GH_TOKEN"; }; f'):
        env["GIT_CONFIG_KEY_%d" % n] = cle
        env["GIT_CONFIG_VALUE_%d" % n] = valeur
        n += 1
    env["GIT_CONFIG_COUNT"] = str(n)


# ----------------------------------------------------------------------------
# lecture du journal

def _since(texte: str) -> datetime.timedelta:
    m = re.fullmatch(r"(\d+)\s*([smhd])", texte.strip())
    if not m:
        raise argparse.ArgumentTypeError("durée attendue : 30m, 24h, 7d")
    n, u = int(m.group(1)), m.group(2)
    unite = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[u]
    return datetime.timedelta(**{unite: n})


def read_journal(state_dir: str, since: datetime.timedelta | None = None,
                 agent: str = "", match: str = "",
                 now: datetime.datetime | None = None) -> list[dict]:
    """Les gestes consignés, du plus ancien au plus récent. `match` : sous-chaîne
    de la commande (`run cancel`, `pr merge`, un numéro de run)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    limite = now - since if since else None
    motif = journal_pattern(state_dir).replace("%Y-%m", "*")
    out = []
    for chemin in sorted(glob.glob(motif)):
        try:
            with open(chemin, encoding="utf-8") as fh:
                lignes = fh.readlines()
        except OSError:
            continue
        for ligne in lignes:
            try:
                geste = json.loads(ligne)
            except ValueError:
                continue  # ligne coupée
            if agent and geste.get("agent") != agent:
                continue
            if match and match not in " ".join(geste.get("argv") or ()):
                continue
            if limite:
                try:
                    quand = datetime.datetime.strptime(geste.get("ts", ""),
                                                       "%Y-%m-%dT%H:%M:%S%z")
                except ValueError:
                    continue
                if quand < limite:
                    continue
            out.append(geste)
    out.sort(key=lambda g: g.get("ts", ""))
    return out


def main(argv: list[str] | None = None) -> int:
    from .config import load as load_config_mesh
    p = argparse.ArgumentParser(prog="ameesh github", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gestes", help="gestes gh consignés (qui a annulé, fusionné, étiqueté)")
    g.add_argument("--since", type=_since, default=_since("24h"))
    g.add_argument("--agent", default="")
    g.add_argument("--match", default="", help="sous-chaîne de la commande, ex. 'run cancel'")
    g.add_argument("--json", action="store_true")
    q = sub.add_parser("quota", help="quota observé et réponses HTTP par appelant, sans API")
    q.add_argument("--json", action="store_true")
    i = sub.add_parser("identity", help="identité GitHub résolue d'un agent (jamais le jeton)")
    i.add_argument("agent")
    i.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    cfg = load_config_mesh()
    if args.cmd == "quota":
        from . import plan_github
        report = plan_github.quota_stats(cfg.state_dir)
        if args.json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "identity":
        info = resolve(cfg.config_dir, args.agent)
        if args.json:
            print(json.dumps(info, ensure_ascii=False))
        else:
            print("%s : identité %s%s%s" % (
                info["agent"], info["identity"],
                " (rôle %s)" % info["role"] if info["role"] else "",
                " — %s" % info["problem"] if info["problem"] else ""))
        return 0
    gestes = read_journal(cfg.state_dir, args.since, args.agent, args.match)
    if args.json:
        for geste in gestes:
            print(json.dumps(geste, ensure_ascii=False))
        return 0
    for geste in gestes:
        print("%s %-16s lot %-6s %-8s gh %s" % (
            geste.get("ts", "?"), geste.get("agent") or "?", geste.get("lot") or "—",
            geste.get("role") or "hérité", " ".join(geste.get("argv") or ())))
    if not gestes:
        print("aucun geste gh consigné sur la période")
    return 0
