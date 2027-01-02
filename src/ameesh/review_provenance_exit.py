# SPDX-License-Identifier: AGPL-3.0-only
"""#10676 — la sortie tracée quand la provenance #2924 rend deux familles impossibles.

Depuis #10671, une famille reportée d'un gel antérieur (#2924) reste ajoutée à
tous les deltas de commit. Quand elle y laisse moins de `required` familles
éligibles, le gel, la désignation et la porte échouent **fermé**
(`review_deltas.IMPOSSIBLE_PROVENANCE`) au lieu de réduire le besoin à un avis.
La décision pilote du 16/12 12:19 (#10671) nomme deux sorties :

(a) une **réécriture réelle** par une seule famille : le contenu reporté ne
    survit plus, la lecture des auteurs ne rend plus la famille reportée ;
(b) une **décision tracée**, codée ici.

La décision (b) vise une tête **exacte** (SHA de 40 caractères) et **un seul
gel**, nommé explicitement (B d'ameesh-cx2 sur f49f8418f puis e5675ce7c) :

* `current` — le gel courant de la tête, par son identifiant (un gel déjà
  écrit, dont la porte reste fermée) ;
* `next` — le **prochain** gel écrit après l'autorisation, s'il porte cette
  tête. C'est la voie normale : le gel #10671 refuse une tête impossible, la
  décision se pose donc avant son gel, regel d'une tête déjà gelée compris.

`covered_freeze` lit ce lien sur les jalons ; le gel la lit pour le gel qu'il
va écrire, la porte pour le gel courant. Une autre tête, ou un gel suivant de
la même tête, n'en hérite jamais. Elle ne lève que l'impossibilité :
le delta retrouve la borne #10062 (familles de la politique moins celles de
ses auteurs), donc **toutes** les familles éligibles doivent avoir rendu leur
avis ; aucune famille éligible ne laisse la porte fermée. Ce n'est jamais un
plancher silencieux à un avis : sans décision, la porte reste fermée.

Deux formes, selon la classe du diff :

* lot hors SQL et droits : le **geste du pilote**, ligne réservée du journal
  `provenance-exit: <sha> — <motif>` écrite par `ameesh work reviewer <lot>
  --provenance-exit <sha> --exit-freeze next|current --reason …` avec sa
  preuve structurée (même autorité
  que le plancher d'avis, #3183) ; une note libre du même préfixe ne compte
  jamais ;
* lot SQL ou droits (canon §2, deux familles : droits SQL, secrets, paiement,
  prod réelle), et tout doute de classe : une décision **signée** de l'owner
  (`ameesh decide`) dont la question porte la ligne exacte

      provenance-exit/1 lot=<id> sha=<tête, 40 hex> freeze=<id|next> grant=<options>

  répondue, signée (preuve revérifiée), non remplacée, option accordée. Le
  geste d'un agent n'y suffit pas.

Un geste posé par un auteur ou un correcteur de la tête ne vaut rien : on ne
tranche pas sa propre provenance.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from typing import Iterable, Mapping, Optional

from ameesh import work_lifecycle as lifecycle

from . import storage, work

#: le préfixe réservé de la ligne de journal du geste pilote
PREFIX = "provenance-exit:"
#: la preuve structurée d'une ligne écrite par `record` (`work_item_events.evidence`)
EVIDENCE_SCHEMA = "ameesh-provenance-exit/1"
#: la déclaration d'une décision signée (question de `ameesh decide`)
DECLARATION = "provenance-exit/1"
SCHEMA = "ameesh-provenance-exit-reading/1"
#: #11818 : le report d'une sortie signée d'une tête à une autre, ligne machine
#: de la note du gel qui le porte (filtrée des `--note` par FREEZE_MACHINE_LINE).
REPORT_PREFIX = "ameesh-freeze-provenance:"
REPORT_SCHEMA = "ameesh-provenance-report/1"
KIND_PROVENANCE = "provenance-exit"
KIND_EXCEPTION = "review-exception"

_SHA = re.compile(r"[0-9a-f]{40}")
LINE = re.compile(
    r"(?m)^\s*provenance-exit/1 lot=(\d+) sha=([0-9a-f]{40}) "
    r"freeze=(\d+|next) grant=([A-Za-z0-9_,-]+)\s*$")
#: les deux cibles d'une autorisation
CURRENT, NEXT = "current", "next"


class ExitError(ValueError):
    """Déclaration refusée : le module ne devine pas, il refuse avec sa cause."""


def _sha(value) -> str:
    return str(value or "").strip().lower()


def is_note(text) -> bool:
    """Vrai pour une ligne qui se présente comme une sortie de provenance."""
    return str(text or "").lstrip().lower().startswith(PREFIX)


def line(sha: str, reason: str, target: str = "") -> str:
    """La ligne de journal du geste, dans la forme lue par `parse`."""
    head = _sha(sha) + (" " + target if target else "")
    return "%s %s — %s" % (PREFIX, head, " ".join(str(reason or "").split()))


def parse(text) -> Optional[str]:
    """La tête nommée par une ligne réservée, ou None si elle est illisible."""
    value = str(text or "").strip()
    if not value.lower().startswith(PREFIX):
        return None
    rest = value[len(PREFIX):].strip()
    words = rest.split(" — ", 1)[0].split()
    sha = words[0].lower() if words else ""
    return sha if _SHA.fullmatch(sha) else None


def exits(lot=None, sha=None, *, target: str = NEXT) -> str:
    """Les deux sorties nommées dans un refus (porte, gel, désignation).

    Sans lot ni tête (désignation, qui ne les connaît pas), la forme reste
    complète et renvoie au refus de la porte ou du gel pour la commande."""
    text = ("exit: (a) a real rewrite by a single family (the carried content no "
            "longer survives in the head), or (b) a traced decision on this exact "
            "head and one freeze, honoured only once every eligible family has "
            "reviewed")
    if lot is None or not _sha(sha):
        return text + (" (pilot gesture, or a signed owner decision for a SQL or "
                       "rights lot; the gate or freeze refusal gives the command)")
    head = _sha(sha)
    freeze = "next" if target == NEXT else str(target)
    return text + (": the pilot's `ameesh work reviewer %s --provenance-exit %s "
                   "--exit-freeze %s --reason …`, or for a SQL or rights lot "
                   "(canon §2) a signed owner decision carrying `%s lot=%s sha=%s "
                   "freeze=%s grant=<options>`"
                   % (lot, head, CURRENT if target != NEXT else NEXT,
                      DECLARATION, lot, head, freeze))


# --- classe : geste pilote ou décision signée -------------------------------

def signature_required(klass) -> bool:
    """La classe exige-t-elle une décision signée (canon §2, deux familles) ?

    Vrai pour un chemin SQL ou de sécurité (droits, identité, clés, secrets,
    décisions), pour un plancher de production réelle, et pour tout doute :
    classe illisible, plancher illisible, aucun chemin, ou un chemin déclaré
    critique par le canon dont le domaine n'est pas prouvé hors SQL et droits
    (seuls les motifs prod/infra/porte d'ameesh le prouvent). Faux seulement
    quand le besoin de deux avis vient de chemins prouvés hors de ces domaines
    (porte de fusion, déploiement, plancher pilote).
    """
    from . import merge_queue
    if not isinstance(klass, Mapping):
        return True
    if (klass.get("doubt") or klass.get("reviews_floor_unreadable")
            or klass.get("production_reviews_floor")):
        return True
    files = klass.get("files") or ()
    if not files:
        return True
    sql, security, prod = merge_queue.CRITICAL_SCOPE[:3]
    for entry in files:
        path = str((entry or {}).get("path") or "")
        if path and (sql.search(path) or security.search(path)):
            return True
        if (entry or {}).get("critical") is True and not (path and prod.search(path)):
            return True
    return False


def _klass_of(cfg, db, lot: int, sha: str, repo=None) -> Optional[dict]:
    from . import lot_class
    try:
        item = work.get(db, int(lot))
        reading = lot_class.of_lot(db, int(lot), cfg=cfg, item=item, repo=repo,
                                   head=sha)
    except Exception:  # noqa: BLE001 - classe illisible : doute, signature due
        return None
    return dict(reading) if isinstance(reading, Mapping) else None


# --- lien au gel ---------------------------------------------------------------

def _freeze_rows(freezes) -> list:
    """Les gels non annulés `(id, at_ts, sha)`, par identifiant croissant."""
    rows = []
    for mark in freezes or ():
        mark = mark or {}
        if mark.get("annulled") or (mark.get("kind") not in (None, "frozen")):
            continue
        try:
            rows.append((int(mark.get("id") or 0), float(mark.get("at_ts") or 0.0),
                         _sha(mark.get("sha"))))
        except (TypeError, ValueError):
            continue
    return sorted(rows)


def latest_freeze_id(freezes) -> int:
    """Le dernier gel écrit (0 sans gel) : la borne d'une autorisation `next`."""
    rows = _freeze_rows(freezes)
    return rows[-1][0] if rows else 0


def covered_freeze(binding: Mapping, freezes, sha) -> Optional[int]:
    """Le seul gel qu'une autorisation couvre, ou None (B cx2).

    `binding` vaut `{target: current, freeze: id}` (ce gel exact, s'il porte
    la tête) ou `{target: next, after_freeze: id}` (le premier gel écrit
    après `id`, s'il porte la tête) ; pour une décision, `{target: next,
    after_ts: t}` borne par l'instant de la demande. Un gel suivant de la même
    tête n'est jamais couvert : il demande une nouvelle autorisation."""
    sha = _sha(sha)
    rows = _freeze_rows(freezes)
    target = str((binding or {}).get("target") or "")
    try:
        if target == CURRENT:
            wanted = int(binding.get("freeze"))
            return wanted if any(row[0] == wanted and row[2] == sha
                                 for row in rows) else None
        if target == NEXT:
            if binding.get("after_ts") is not None:
                when = float(binding["after_ts"])
                later = sorted((row for row in rows if row[1] > when),
                               key=lambda row: (row[1], row[0]))
            else:
                bound = int(binding.get("after_freeze") or 0)
                later = [row for row in rows if row[0] > bound]
    except (TypeError, ValueError):
        return None
    else:
        if target == NEXT and later and later[0][2] == sha:
            return later[0][0]
    return None


# --- #11818 : preuve range-diff d'une tête à l'autre -------------------------

_RANGE_ENTRY = re.compile(
    r"^(?:(\d+|-):\s+([0-9a-f]+|-+)\s+([=!<>])\s+"
    r"(\d+|-):\s+([0-9a-f]+|-+))(?:\s|$)")
_MIGRATION_FILE = re.compile(r"^(\d+)_[A-Za-z0-9._-]+\.sql$")


def _git(repo, *args, timeout: int = 60):
    """Une commande git locale, sans pager ni locale : (code, stdout, err)."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["GIT_PAGER"] = "cat"
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, timeout=timeout, env=env)
    except Exception as exc:  # noqa: BLE001 - lecture impossible : échec fermé
        return None, b"", "%s: %s" % (type(exc).__name__, exc)
    if proc.returncode != 0:
        return (proc.returncode, proc.stdout,
                proc.stderr.decode("utf-8", "replace").strip())
    return 0, proc.stdout, ""


def _resolve_commit(repo, rev) -> str:
    code, out, _err = _git(repo, "rev-parse", "--verify",
                           "%s^{commit}" % str(rev or "").strip())
    if code != 0:
        return ""
    text = out.decode("utf-8", "replace").strip().lower()
    return text if _SHA.fullmatch(text) else ""


def _merge_base(repo, left: str, right: str) -> str:
    code, out, _err = _git(repo, "merge-base", left, right)
    if code != 0:
        return ""
    text = out.decode("utf-8", "replace").strip().lower()
    return text if _SHA.fullmatch(text) else ""


def _blob(repo, rev: str, path: str):
    code, out, _err = _git(repo, "show", "%s:%s" % (rev, path))
    return out if code == 0 else None


def _changed_paths(repo, parent: str, commit: str):
    code, out, _err = _git(repo, "diff", "--name-status", "--no-renames", "-z",
                           parent, commit)
    if code != 0:
        return None
    fields = out.decode("utf-8", "replace").split("\0")
    paths = []
    at = 0
    while at < len(fields):
        status = fields[at]
        if not status:
            at += 1
            continue
        if at + 1 >= len(fields):
            return None
        paths.append(fields[at + 1])
        at += 2
    return sorted(set(paths))


def _parent_of(repo, commit: str) -> str:
    code, out, _err = _git(repo, "rev-list", "--parents", "-n", "1", commit)
    if code != 0:
        return ""
    words = out.decode("utf-8", "replace").split()
    if len(words) != 2:
        return ""
    return words[1].lower()


def _line_detail(path: str, expected, actual) -> str:
    """La première ligne qui diffère, avec son numéro et son texte exact."""
    def lines(value):
        if value is None:
            return []
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace").splitlines(keepends=True)
        return str(value).splitlines(keepends=True)
    want, got = lines(expected), lines(actual)
    at = 0
    for at in range(max(len(want), len(got))):
        before = want[at] if at < len(want) else ""
        after = got[at] if at < len(got) else ""
        if before != after:
            shown = after.rstrip("\r\n")
            other = before.rstrip("\r\n")
            return ("%s:%d: %r (expected %r)" % (path, at + 1, shown, other))
    return "%s: contenu différent (fin de fichier)" % path


def _is_subsequence(needle, haystack) -> bool:
    if not needle:
        return True
    at = 0
    for token in haystack:
        if token == needle[at]:
            at += 1
            if at == len(needle):
                return True
    return False


def _tokens(text: str):
    return re.findall(r"\S+", text)


def _decode_lines(lines) -> Optional[str]:
    try:
        return b"".join(lines).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _line_list(lines) -> Optional[list]:
    """Les lignes UTF-8 telles quelles, fins de ligne comprises."""
    text = _decode_lines(lines)
    return None if text is None else text.splitlines(keepends=True)


def _line_parts(line: str):
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def _line_changes(base_lines, side_lines) -> list:
    """Les lignes ajoutées ou modifiées de `side` par rapport à `base`."""
    import difflib
    matcher = difflib.SequenceMatcher(a=base_lines, b=side_lines, autojunk=False)
    changed = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            changed.extend(side_lines[j1:j2])
    return changed


def _neighbour_split(base_lines, ours_line: str, theirs_line: str):
    """#11818 (B auditeur) : la ligne du lot reportée en ligne voisine, avec
    son indentation et son texte ajouté d'origine (#11711). Seule exception
    admise à la préservation ligne par ligne ; `None` sinon."""
    ours_body, _ours_end = _line_parts(ours_line)
    theirs_body, theirs_end = _line_parts(theirs_line)
    leading = re.match(r"[ \t]*", theirs_body).group(0)
    candidates = set()
    for base_line in base_lines:
        base_body, _base_end = _line_parts(base_line)
        if not base_body.strip():
            continue
        if not (theirs_body.startswith(base_body)
                and len(theirs_body) > len(base_body)
                and ours_body.startswith(base_body)
                and len(ours_body) > len(base_body)):
            continue
        added = theirs_body[len(base_body):]
        if not added.strip() or not ours_body[len(base_body):].strip():
            continue
        candidates.add(leading + added.lstrip(" \t") + theirs_end)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _lines_preserved(ours_lines, base_lines, theirs_lines, result_lines) -> bool:
    """#11818 : la résolution garde les lignes du lot et de la cible telles
    quelles (structure et espaces compris), sauf la ligne voisine fusionnée
    du cas #11711 (#neighbour_split). Un jeton recollé, réindenté ou joint à
    une autre ligne est refusé."""
    ours = _line_list(ours_lines)
    base = _line_list(base_lines)
    theirs = _line_list(theirs_lines)
    result = _line_list(result_lines)
    if None in (ours, base, theirs, result):
        return False
    ours_changed = _line_changes(base, ours)
    theirs_changed = _line_changes(base, theirs)
    available = Counter(result)
    for line in ours_changed:
        if available[line] <= 0:
            return False
        available[line] -= 1
    missing_theirs = []
    for line in theirs_changed:
        if available[line] > 0:
            available[line] -= 1
        else:
            missing_theirs.append(line)
    possible = []
    for line in missing_theirs:
        options = []
        for ours_line in ours_changed:
            split = _neighbour_split(base, ours_line, line)
            if split is not None and split not in options:
                options.append(split)
        possible.append(options)

    def assign(index) -> bool:
        if index == len(possible):
            exact = set(ours) | set(theirs)
            return all(line in exact for line in available.elements())
        for candidate in possible[index]:
            if available[candidate] <= 0:
                continue
            available[candidate] -= 1
            if assign(index + 1):
                available[candidate] += 1
                return True
            available[candidate] += 1
        return False

    return assign(0)


def _conflict_admissible(ours_lines, base_lines, theirs_lines, result_lines) -> bool:
    """Le conflit est résolu en gardant les deux côtés, la cible additive.

    `ours` est la cible (nouvelle base), `theirs` le lot (ancien commit). La
    cible ne doit qu'ajouter des jetons (portée #11811 : une ligne ajoutée par
    la cible, voisine d'une ligne du lot, est conservée) ; le résultat doit
    être un entrelacement exact des jetons du lot et des jetons ajoutés par
    la cible, sans perte ni invention. #11818 : les lignes changées du lot
    (et de la cible) gardent leur structure et leurs espaces, sauf la ligne
    voisine fusionnée du cas #11711."""
    ours_text = _decode_lines(ours_lines)
    base_text = _decode_lines(base_lines)
    theirs_text = _decode_lines(theirs_lines)
    result_text = _decode_lines(result_lines)
    if None in (ours_text, base_text, theirs_text, result_text):
        return False
    ours, base = _tokens(ours_text), _tokens(base_text)
    theirs, result = _tokens(theirs_text), _tokens(result_text)
    if not _is_subsequence(base, ours):
        return False
    added = []
    at = 0
    for token in ours:
        if at < len(base) and token == base[at]:
            at += 1
        else:
            added.append(token)
    if at != len(base) or not added:
        return False
    if not _is_subsequence(theirs, result):
        return False
    if not _is_subsequence(added, result):
        return False
    if Counter(result) != Counter(theirs) + Counter(added):
        return False
    return _lines_preserved(ours_lines, base_lines, theirs_lines, result_lines)


def _split_conflicts(output: bytes):
    """Découpe la sortie de `git merge-file --diff3` en textes et conflits."""
    lines = output.splitlines(keepends=True)
    segments = []
    text = []
    at = 0

    def marker(line, char):
        return line.startswith(char * 7 + b" ")

    while at < len(lines):
        line = lines[at]
        if marker(line, b"<"):
            if text:
                segments.append(("text", text))
                text = []
            at += 1
            ours = []
            while at < len(lines) and not marker(lines[at], b"|"):
                ours.append(lines[at])
                at += 1
            if at >= len(lines):
                return None
            at += 1
            base = []
            while at < len(lines) and not lines[at].startswith(b"======="):
                base.append(lines[at])
                at += 1
            if at >= len(lines):
                return None
            at += 1
            theirs = []
            while at < len(lines) and not marker(lines[at], b">"):
                theirs.append(lines[at])
                at += 1
            if at >= len(lines):
                return None
            at += 1
            segments.append(("conflict", ours, base, theirs))
        else:
            text.append(line)
            at += 1
    if text:
        segments.append(("text", text))
    return segments


def _verify_conflict_resolution(path: str, merged: bytes, target: bytes):
    segments = _split_conflicts(merged)
    if segments is None:
        return False, "%s: marqueurs de conflit illisibles" % path
    target_lines = target.splitlines(keepends=True)
    memo: dict = {}

    def match(index: int, pos: int) -> bool:
        key = (index, pos)
        if key in memo:
            return memo[key]
        if index == len(segments):
            answer = pos == len(target_lines)
        else:
            segment = segments[index]
            if segment[0] == "text":
                chunk = segment[1]
                answer = (target_lines[pos:pos + len(chunk)] == chunk
                          and match(index + 1, pos + len(chunk)))
            else:
                answer = False
                for end in range(pos, len(target_lines) + 1):
                    if match(index + 1, end) and _conflict_admissible(
                            segment[1], segment[2], segment[3],
                            target_lines[pos:end]):
                        answer = True
                        break
        memo[key] = answer
        return answer

    if match(0, 0):
        return True, ""
    expected_line = _line_detail(path, merged, target)
    return False, ("%s: conflit non résolu en gardant les deux côtés "
                   "(ligne: %s)" % (path, expected_line))


def _merge_proof(path: str, old_base, old_commit, new_base, new_commit):
    """`new_commit` est-il la fusion de `old_commit` sur `new_base` ?"""
    base = old_base or b""
    other = old_commit or b""
    current = new_base or b""
    target = new_commit or b""
    with tempfile.TemporaryDirectory(prefix="ameesh-range-") as tmp:
        def put(name, data):
            where = os.path.join(tmp, name)
            with open(where, "wb") as handle:
                handle.write(data)
            return where
        current_file = put("current", current)
        base_file = put("base", base)
        other_file = put("other", other)
        proc = subprocess.run(
            ["git", "merge-file", "-p", "--diff3",
             current_file, base_file, other_file],
            capture_output=True)
    if proc.returncode < 0:
        return False, "%s: git merge-file illisible: %s" % (
            path, proc.stderr.decode("utf-8", "replace").strip()[:200])
    merged = proc.stdout
    if proc.returncode == 0:
        if merged == target:
            return True, ""
        return False, "%s: ligne changée hors conflit: %s" % (
            path, _line_detail(path, merged, target))
    return _verify_conflict_resolution(path, merged, target)


def _renumber_bytes(data, old_number: str, new_number: str):
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    out = "".join(line.replace(old_number, new_number)
                  for line in text.splitlines(keepends=True))
    return out.encode("utf-8")


def _numbering_pair(old: str, new: str):
    """Le couple `(ancien numero, nouveau numero)` d'un renommage numéroté."""
    old_name, new_name = os.path.basename(old), os.path.basename(new)
    before = re.match(r"^(\d+)(_.*)$", old_name)
    after = re.match(r"^(\d+)(_.*)$", new_name)
    if not before or not after or before.group(2) != after.group(2):
        return None
    if before.group(1) == after.group(1):
        return None
    return before.group(1), after.group(1)


def _is_rollback_path(path: str) -> bool:
    parts = path.split("/")
    name = os.path.basename(path).lower()
    return path.endswith(".sql") and (
        "rollback" in [part.lower() for part in parts]
        or "rollback" in name or name.endswith("_restore.sql"))


def _is_migration_path(path: str) -> bool:
    if not path.endswith(".sql") or _is_rollback_path(path):
        return False
    return bool(_MIGRATION_FILE.match(os.path.basename(path)))


def _max_migration(repo, base: str, directory: str) -> Optional[int]:
    code, out, _err = _git(repo, "ls-tree", "-r", "--name-only", "-z", base)
    if code != 0:
        return None
    highest = 0
    for path in out.decode("utf-8", "replace").split("\0"):
        if not path or os.path.dirname(path) != directory:
            continue
        match = _MIGRATION_FILE.match(os.path.basename(path))
        if match:
            highest = max(highest, int(match.group(1)))
    return highest


def _renumbering_pair_check(repo, old_paths, new_paths):
    """Associe les chemins renumérotés entre deux versions de commit."""
    old_only = sorted(set(old_paths) - set(new_paths))
    new_only = sorted(set(new_paths) - set(old_paths))
    if not old_only and not new_only:
        return {}, None, ""
    if not old_only or not new_only:
        return None, None, ("fichier %s: %s" % (
            "ajouté" if new_only else "retiré",
            (new_only or old_only)[0]))
    mapping = {}
    pairs = set()
    for old in old_only:
        if not (_is_migration_path(old) or _is_rollback_path(old)):
            return None, None, "fichier renommé hors migration: %s" % old
        matches = [new for new in new_only
                   if os.path.dirname(new) == os.path.dirname(old)
                   and _numbering_pair(old, new)]
        if len(matches) != 1:
            return None, None, "fichier ajouté ou retiré: %s" % old
        new = matches[0]
        if not (_is_migration_path(new) or _is_rollback_path(new)):
            return None, None, "fichier renommé hors migration: %s" % new
        pair = _numbering_pair(old, new)
        if pair is None:
            return None, None, "renumérotation de %s vers %s illisible" % (old, new)
        pairs.add(pair)
        mapping[old] = new
    if len(set(mapping.values())) != len(new_only):
        extra = sorted(set(new_only) - set(mapping.values()))
        return None, None, "fichier en plus: %s" % extra[0]
    if len(pairs) != 1:
        return None, None, "plusieurs numérotations dans le même commit"
    old_number, new_number = next(iter(pairs))
    migrations = [p for p in mapping if _is_migration_path(p)
                  and not _is_rollback_path(p)]
    rollbacks = [p for p in mapping if _is_rollback_path(p)]
    if not migrations or not rollbacks:
        missing = "rollback" if migrations else "migration"
        path = sorted(mapping or old_paths)[0] if (mapping or old_paths) else "?"
        return None, None, ("renumérotation sans son fichier %s renommé: %s"
                            % (missing, path))
    directory = os.path.dirname(migrations[0])
    return mapping, (old_number, new_number, directory), ""


def _renumbering_commit(repo, commit: str, base: str):
    """Commit supplémentaire admis : renumérotation migration+rollback pure."""
    parent = _parent_of(repo, commit)
    if not parent:
        return False, "commit %s: parent unique illisible" % commit[:12]
    code, out, _err = _git(repo, "diff", "--name-status", "-z", "-M",
                           parent, commit)
    if code != 0:
        return False, "commit %s: diff illisible" % commit[:12]
    fields = out.decode("utf-8", "replace").split("\0")
    renames = {}
    at = 0
    while at < len(fields):
        status = fields[at]
        if not status:
            at += 1
            continue
        if status == "M" and at + 1 < len(fields):
            at += 2
            continue
        if status.startswith("R") and at + 2 < len(fields):
            renames[fields[at + 1]] = fields[at + 2]
            at += 3
            continue
        path = fields[at + 1] if at + 1 < len(fields) else "?"
        return False, ("%s: fichier %s dans un commit de renumérotation"
                       % (path, status))
    if not renames:
        code, diff, _err = _git(repo, "diff", "-M", "--no-color", "--unified=0",
                                parent, commit)
        if code == 0:
            path, removed, added, hunk = "", [], [], False

            def first_change():
                if not hunk:
                    return None
                if removed or added:
                    if removed and added:
                        return _line_detail(path, removed[0], added[0])
                    line = (removed or added)[0]
                    return "%s: ligne %s (%r)" % (
                        path, "retirée" if removed else "ajoutée", line)
                return None

            for line in diff.decode("utf-8", "replace").splitlines():
                if line.startswith("diff --git ") or line.startswith("@@"):
                    if hunk:
                        detail = first_change()
                        if detail:
                            return False, ("%s: changement hors renumérotation"
                                           % detail)
                    removed, added = [], []
                    hunk = line.startswith("@@")
                    if not hunk:
                        path = ""
                    continue
                if not hunk:
                    if line.startswith("+++ b/"):
                        path = line[len("+++ b/"):].strip('"')
                    continue
                if line.startswith("-"):
                    removed.append(line[1:])
                elif line.startswith("+"):
                    added.append(line[1:])
            if hunk:
                detail = first_change()
                if detail:
                    return False, ("%s: changement hors renumérotation"
                                   % detail)
        return False, "commit %s: aucun renommage de renumérotation" % commit[:12]
    pairs = set()
    for old, new in renames.items():
        if not (_is_migration_path(old) or _is_rollback_path(old)):
            return False, "fichier renommé hors migration: %s" % old
        if not (_is_migration_path(new) or _is_rollback_path(new)):
            return False, "fichier renommé hors migration: %s" % new
        pair = _numbering_pair(old, new)
        if pair is None:
            return False, "renumérotation illisible: %s -> %s" % (old, new)
        pairs.add(pair)
    if len(pairs) != 1:
        return False, "plusieurs numérotations dans le commit %s" % commit[:12]
    old_number, new_number = next(iter(pairs))
    migrations = [p for p in renames if _is_migration_path(p)
                  and not _is_rollback_path(p)]
    rollbacks = [p for p in renames.values() if _is_rollback_path(p)]
    if not migrations or not rollbacks:
        return False, ("renumérotation sans son fichier %s renommé"
                       % ("rollback" if migrations else "migration"))
    directory = os.path.dirname(migrations[0])
    highest = _max_migration(repo, base, directory)
    if highest is None:
        return False, "migrations de la base %s illisibles" % base[:12]
    if int(new_number) <= highest:
        path = sorted(renames)[0]
        return False, ("%s: migration renumérotée %s -> %s sous la cible "
                       "(maximum %d sur %s)"
                       % (path, old_number, new_number, highest, base[:12]))
    # Chaque hunk remplace ligne pour ligne, et chaque ligne ne change que le
    # numéro (ou un checksum de déclaration staging prouvé, #10736).
    from . import review_authors
    if review_authors._rename_only_sources(repo, commit, {}):
        return True, ""
    # Diagnostic : la première ligne qui n'est pas un simple remplacement.
    code, diff, _err = _git(repo, "diff", "-M", "--no-color", "--unified=0",
                            parent, commit)
    if code != 0:
        return False, "diff de %s illisible" % commit[:12]
    path, removed, added, hunk = "", [], [], False

    def report_hunk():
        if not hunk:
            return None
        if len(removed) == len(added) and all(
                before.replace(old_number, new_number) == after
                for before, after in zip(removed, added)):
            return None
        if removed and added:
            return _line_detail(path, removed[0], added[0])
        line = (removed or added or [""])[0]
        return "%s: ligne %s (%r)" % (
            path, "retirée" if removed else "ajoutée", line)

    for line in diff.decode("utf-8", "replace").splitlines():
        if line.startswith("diff --git ") or line.startswith("@@"):
            if hunk:
                detail = report_hunk()
                if detail:
                    return False, detail
            removed, added = [], []
            hunk = line.startswith("@@")
            if not hunk:
                path = ""
            continue
        if not hunk:
            if line.startswith("+++ b/"):
                path = line[len("+++ b/"):].strip('"')
            continue
        if line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])
    if hunk:
        detail = report_hunk()
        if detail:
            return False, detail
    return False, "%s: renumérotation non pure" % commit[:12]


def _prove_pair(repo, old_commit: str, new_commit: str, new_base: str):
    old_parent = _parent_of(repo, old_commit)
    new_parent = _parent_of(repo, new_commit)
    if not old_parent or not new_parent:
        return False, "parent de commit illisible (%s -> %s)" % (
            old_commit[:12], new_commit[:12])
    old_paths = _changed_paths(repo, old_parent, old_commit)
    new_paths = _changed_paths(repo, new_parent, new_commit)
    if old_paths is None or new_paths is None:
        return False, "diff illisible pour %s -> %s" % (
            old_commit[:12], new_commit[:12])
    mapping, renum, problem = _renumbering_pair_check(
        repo, old_paths, new_paths)
    if mapping is None:
        return False, problem
    old_number = new_number = None
    if renum:
        old_number, new_number, directory = renum
        highest = _max_migration(repo, new_base, directory)
        if highest is None:
            return False, "migrations de la base %s illisibles" % new_base[:12]
        if int(new_number) <= highest:
            old_path = sorted(mapping)[0]
            return False, ("%s: migration renumérotée %s -> %s sous la cible "
                           "(maximum %d sur %s)"
                           % (old_path, old_number, new_number, highest,
                              new_base[:12]))
    covered = set()
    for old_path in old_paths:
        new_path = mapping.get(old_path, old_path)
        covered.add(new_path)
        old_base = _blob(repo, old_parent, old_path)
        old_commit_blob = _blob(repo, old_commit, old_path)
        new_base_blob = _blob(repo, new_parent, new_path)
        new_commit_blob = _blob(repo, new_commit, new_path)
        if renum:
            if old_base is not None:
                old_base = _renumber_bytes(old_base, old_number, new_number)
                if old_base is None:
                    return False, "%s: contenu non UTF-8" % old_path
            if old_commit_blob is not None:
                old_commit_blob = _renumber_bytes(
                    old_commit_blob, old_number, new_number)
                if old_commit_blob is None:
                    return False, "%s: contenu non UTF-8" % old_path
        if old_path != new_path:
            if old_commit_blob is None or new_commit_blob is None:
                if old_commit_blob != new_commit_blob:
                    return False, "%s: fichier renommé absent d'un côté" % new_path
            elif old_commit_blob != new_commit_blob:
                return False, ("%s: contenu changé hors numéro: %s"
                               % (new_path, _line_detail(
                                   new_path, old_commit_blob, new_commit_blob)))
            continue
        ok, detail = _merge_proof(
            old_path, old_base, old_commit_blob,
            new_base_blob, new_commit_blob)
        if not ok:
            return False, detail
    extra = sorted(set(new_paths) - covered)
    if extra:
        return False, "fichier en plus: %s" % extra[0]
    return True, ""


def prove_range_diff(repo: str, old, new, *, base=None, target=None,
                     from_base=None, to_base=None) -> dict:
    """#11818 : prouve que le contenu de `new` est celui de `old` à une
    renumérotation pure ou à un conflit résolu des deux côtés près.

    Rend `{ok, from, to, from_base, to_base, fingerprint, reason}`.
    `fingerprint` est le sha256 de la sortie canonique de `git range-diff`.
    Tout doute (dépôt, commit, base, sortie illisible) refuse (`ok=False`)."""
    def failure(reason, **extra):
        out = {"ok": False, "from": _sha(old), "to": _sha(new),
               "from_base": "", "to_base": "", "fingerprint": "",
               "reason": reason}
        out.update(extra)
        return out

    if not repo:
        return failure("no repository readable to prove the range-diff")
    old_sha = _resolve_commit(repo, old)
    new_sha = _resolve_commit(repo, new)
    if not old_sha or not new_sha:
        return failure("commit illisible: %s -> %s" % (old, new))
    if from_base and to_base:
        old_base = _resolve_commit(repo, from_base)
        new_base = _resolve_commit(repo, to_base)
    else:
        if to_base:
            new_base = _resolve_commit(repo, to_base)
        elif base:
            new_base = _resolve_commit(repo, base)
        elif target:
            from . import plan_git
            tip = plan_git._target_tip(repo, target)
            new_base = _resolve_commit(repo, tip) if tip else ""
        else:
            return failure("base de la nouvelle tête inconnue")
        old_base = (_resolve_commit(repo, from_base) if from_base
                    else _merge_base(repo, old_sha, new_base))
    if not old_base or not new_base:
        return failure("base illisible (%s -> %s)" % (old, new))
    # Les bases doivent être des ancêtres de leur tête.
    for label, anc, head in (("ancienne", old_base, old_sha),
                             ("nouvelle", new_base, new_sha)):
        code, _out, _err = _git(repo, "merge-base", "--is-ancestor", anc, head)
        if code != 0:
            return failure("base %s %s n'est pas ancêtre de %s"
                           % (label, anc[:12], head[:12]))
    code, rd_out, err = _git(
        repo, "-c", "core.abbrev=40", "range-diff", "--no-color",
        "%s..%s" % (old_base, old_sha), "%s..%s" % (new_base, new_sha))
    if code != 0:
        return failure("range-diff illisible: %s" % (err[:300] or code))
    fingerprint = hashlib.sha256(rd_out).hexdigest()
    base_out = {"from": old_sha, "to": new_sha, "from_base": old_base,
                "to_base": new_base, "fingerprint": fingerprint}
    text = rd_out.decode("utf-8", "replace")
    entries = []
    for line in text.splitlines():
        match = _RANGE_ENTRY.match(line)
        if not match:
            continue
        oldn, olds, mark, newn, news = match.groups()
        entries.append((oldn, olds, mark, newn, news))
    old_count_code, old_count_out, _ = _git(repo, "rev-list", "--count",
                                            "%s..%s" % (old_base, old_sha))
    new_count_code, new_count_out, _ = _git(repo, "rev-list", "--count",
                                            "%s..%s" % (new_base, new_sha))
    try:
        old_count = int(old_count_out.decode().strip()) if old_count_code == 0 else -1
        new_count = int(new_count_out.decode().strip()) if new_count_code == 0 else -1
    except ValueError:
        old_count = new_count = -1
    old_seen = sorted(int(e[0]) for e in entries if e[0] != "-")
    new_seen = sorted(int(e[3]) for e in entries if e[3] != "-")
    if (old_seen != list(range(1, old_count + 1))
            or new_seen != list(range(1, new_count + 1))):
        return failure("range-diff incomplet ou illisible "
                       "(%d/%d anciens, %d/%d nouveaux)"
                       % (len(old_seen), old_count, len(new_seen), new_count),
                       **base_out)
    # Les paires se lisent en ordre : un commit ne remonte jamais la série.
    last_old = last_new = 0
    index = 0
    while index < len(entries):
        oldn, olds, mark, newn, news = entries[index]
        if oldn != "-":
            if int(oldn) <= last_old:
                return failure("commits réordonnés dans le range-diff",
                               **base_out)
            last_old = int(oldn)
        if newn != "-":
            if int(newn) <= last_new:
                return failure("commits réordonnés dans le range-diff",
                               **base_out)
            last_new = int(newn)
        if mark == "=":
            index += 1
            continue
        if mark == "!":
            old_commit = _resolve_commit(repo, olds)
            new_commit = _resolve_commit(repo, news)
            if not old_commit or not new_commit:
                return failure("commit du range-diff illisible (%s -> %s)"
                               % (olds, news), **base_out)
            ok, detail = _prove_pair(repo, old_commit, new_commit, new_base)
            if not ok:
                return failure(detail, **base_out)
            index += 1
            continue
        if mark == ">":
            if oldn != "-" or newn == "-":
                return failure("entrée range-diff inattendue", **base_out)
            new_commit = _resolve_commit(repo, news)
            if not new_commit:
                return failure("commit ajouté illisible: %s" % news, **base_out)
            ok, detail = _renumbering_commit(repo, new_commit, new_base)
            if not ok:
                return failure("commit ajouté hors renumérotation pure: %s"
                               % detail, **base_out)
            index += 1
            continue
        if mark == "<":
            # Une renumérotation portée par le commit lui-même change son
            # patch-id : range-diff montre le commit retiré puis ajouté. On
            # examine la paire adjacente (renumérotation + conflit admis).
            old_commit = _resolve_commit(repo, olds) if olds != "-" else ""
            if (index + 1 < len(entries)
                    and entries[index + 1][2] == ">"
                    and entries[index + 1][0] == "-"):
                _oldn, _olds, _mark, next_new, next_sha = entries[index + 1]
                new_commit = _resolve_commit(repo, next_sha)
                if old_commit and new_commit:
                    ok, detail = _prove_pair(
                        repo, old_commit, new_commit, new_base)
                    if not ok:
                        return failure(detail, **base_out)
                    last_new = int(next_new)
                    index += 2
                    continue
            return failure("commit retiré: %s (fichier ou contenu en moins)"
                           % (old_commit[:12] or olds), **base_out)
        return failure("marque range-diff inconnue: %r" % mark, **base_out)
    out = {"ok": True, "reason": "", **base_out}
    return out


def report_line(payload: Mapping) -> str:
    """La ligne machine du report, écrite dans la note du gel."""
    return REPORT_PREFIX + " " + json.dumps(dict(payload), ensure_ascii=False,
                                            sort_keys=True)


def report_lines(payloads) -> list:
    return [report_line(payload) for payload in payloads or ()]


def reports_in_note(note) -> list:
    """Les reports lisibles portés par une note de gel (jamais devinés)."""
    out = []
    for line in str(note or "").splitlines():
        text = line.strip()
        if not text.startswith(REPORT_PREFIX):
            continue
        try:
            payload = json.loads(text[len(REPORT_PREFIX):].strip())
        except ValueError:
            continue
        if not isinstance(payload, dict) or payload.get("schema") != REPORT_SCHEMA:
            continue
        kind = str(payload.get("kind") or "")
        if kind not in (KIND_PROVENANCE, KIND_EXCEPTION):
            continue
        try:
            decision = int(payload.get("decision"))
        except (TypeError, ValueError):
            continue
        if decision <= 0:
            continue
        old = _sha(payload.get("from"))
        new = _sha(payload.get("to"))
        old_base = _sha(payload.get("from_base"))
        new_base = _sha(payload.get("to_base"))
        if not all(_SHA.fullmatch(value) for value in
                   (old, new, old_base, new_base)):
            continue
        fingerprint = str(payload.get("fingerprint") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            continue
        out.append({"schema": REPORT_SCHEMA, "kind": kind,
                    "decision": decision, "from": old, "to": new,
                    "from_base": old_base, "to_base": new_base,
                    "fingerprint": fingerprint})
    return out


def reports_for_freeze(freezes, freeze_id, kind: str, to_sha: str) -> list:
    """Les reports de `kind` sur le gel `freeze_id` pour la tête `to_sha`."""
    row = None
    for mark in freezes or ():
        mark = mark or {}
        try:
            if int(mark.get("id") or 0) != int(freeze_id):
                continue
        except (TypeError, ValueError):
            continue
        row = mark
        break
    if row is None:
        return []
    return [payload for payload in reports_in_note(row.get("note"))
            if payload["kind"] == kind and payload["to"] == _sha(to_sha)]


def _reports_for_freeze(freezes, freeze_id, kind: str, to_sha: str,
                        freeze=None) -> list:
    out = reports_for_freeze(freezes, freeze_id, kind, to_sha)
    if out:
        return out
    if isinstance(freeze, Mapping):
        return [payload for payload in reports_in_note(freeze.get("note"))
                if payload["kind"] == kind and payload["to"] == _sha(to_sha)]
    return []

# --- lectures ----------------------------------------------------------------

def _authentic(db, evidence, sha: str, actor: str) -> bool:
    """La preuve écrite par `record` pour cette ligne (même tête, même acteur)."""
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return False
    if not isinstance(evidence, dict) or evidence.get("schema") != EVIDENCE_SCHEMA:
        return False
    if _sha(evidence.get("sha")) != sha or not actor:
        return False
    if not str(evidence.get("reason") or "").strip():
        return False
    stored = str(evidence.get("actor") or "")
    if stored == actor:
        return True
    try:
        return storage.of(db).agents.same_identity(stored, actor)
    except Exception:  # noqa: BLE001 - une identité illisible ne prouve rien
        return False


def gestures(db, lot: int, sha: str) -> list:
    """Les gestes pilotes authentiques sur la tête `sha`, du plus ancien au
    plus récent : `{actor, reason, at_ts, id}`. Lève si le journal est
    illisible (l'appelant échoue fermé)."""
    sha = _sha(sha)
    rows = storage.of(db).work.events_noted(PREFIX, 0.0, ids=[int(lot)]) or []
    out = []
    for row in sorted(rows, key=lambda item: int((item or {}).get("id") or 0)):
        row = row or {}
        actor = str(row.get("actor") or "").strip()
        if parse(row.get("note")) != sha:
            continue
        evidence = row.get("evidence")
        if not _authentic(db, evidence, sha, actor):
            continue
        if isinstance(evidence, str):
            evidence = json.loads(evidence)
        out.append({"actor": actor, "reason": str(evidence.get("reason") or ""),
                    "at_ts": row.get("created_ts"), "id": row.get("id"),
                    "binding": {key: evidence.get(key) for key in
                                ("target", "freeze", "after_freeze")}})
    return out


def parse_declaration(question, options=()) -> Optional[dict]:
    """La déclaration d'une question de décision, None sans déclaration ;
    lève si elle est présente mais inexacte."""
    text = str(question or "")
    if DECLARATION not in text:
        return None
    matches = list(LINE.finditer(text))
    if len(matches) != 1 or text.count(DECLARATION) != 1:
        raise ExitError("one exact %s declaration required" % DECLARATION)
    lot, sha, freeze, grant = matches[0].groups()
    keys = {str(option.get("key")) for option in options or ()}
    granted = grant.split(",")
    if len(set(granted)) != len(granted) or any(k not in keys for k in granted):
        raise ExitError("%s grant names an unknown or repeated option" % DECLARATION)
    return {"lot": int(lot), "sha": sha, "grant": tuple(granted),
            "freeze": NEXT if freeze == NEXT else int(freeze)}


def validate_request(question, options, lot) -> Optional[dict]:
    """À la demande (`decide ask`) : déclaration exacte et même lot ; rendue,
    elle exige la signature de la réponse.

    #10784 : `decision` ne lit la déclaration que dans la question ; posée
    dans une option, elle serait signée sans jamais compter. Refusée ici, à la
    création, avec sa cause ; les décisions déjà signées ne sont pas relues."""
    for option in options or ():
        texts = [v for v in (option or {}).values() if isinstance(v, str)]
        if any(DECLARATION in text for text in texts):
            raise ExitError(
                "%s declaration found in option %r: it is read from the question "
                "only; put the exact line `%s lot=<id> sha=<40 hex> freeze=<id|next> "
                "grant=<options>` on its own line in the question, options "
                "carrying only their answer" % (DECLARATION, option.get("key"),
                                                DECLARATION))
    rule = parse_declaration(question, options)
    if rule is None:
        return None
    if rule["lot"] != int(lot):
        raise ExitError("%s lot differs from the decision's lot" % DECLARATION)
    return rule


def _valid_provenance(db, lot: int, now: float) -> list:
    from . import decisions
    out = []
    for row in storage.of(db).decisions.for_work_item(str(int(lot))):
        view = decisions.view_of(row, now)
        try:
            rule = parse_declaration(view.get("question"),
                                     view.get("options") or ())
        except ExitError:
            continue
        if rule is None or rule["lot"] != int(lot):
            continue
        if str(view.get("lot") or "") != str(int(lot)):
            continue
        if view.get("state") != "answered" or not view.get("needs_signature"):
            continue
        option = (view.get("answer") or {}).get("option")
        if option not in rule["grant"]:
            continue
        try:
            decisions.require_current(db, view)
        except decisions.DecisionError:
            continue
        valid, _why = decisions.verify_proof(db, view)
        if not valid:
            continue
        out.append({"decision": int(view["id"]), "option": option,
                    "actor": str((view.get("answer") or {}).get("by")
                                 or view.get("owner") or ""),
                    "sha": _sha(rule["sha"]), "freeze": rule["freeze"],
                    "created_ts": view.get("created_ts")})
    return out


def _valid_exception(db, lot: int, now: float) -> list:
    from . import decisions, review_exception
    out = []
    for row in storage.of(db).decisions.for_work_item(str(int(lot))):
        view = decisions.view_of(row, now)
        try:
            rule = review_exception.parse(view.get("question"),
                                          view.get("options") or ())
        except review_exception.ExceptionError:
            continue
        if rule is None or rule["lot"] != int(lot):
            continue
        if str(view.get("lot") or "") != str(int(lot)):
            continue
        if view.get("state") != "answered" or not view.get("needs_signature"):
            continue
        if rule["until"] <= now:
            continue
        option = (view.get("answer") or {}).get("option")
        if option not in rule["grant"]:
            continue
        try:
            decisions.require_current(db, view)
        except decisions.DecisionError:
            continue
        valid, _why = decisions.verify_proof(db, view)
        if not valid:
            continue
        out.append({"decision": int(view["id"]), "option": option,
                    "actor": str((view.get("answer") or {}).get("by")
                                 or view.get("owner") or ""),
                    "sha": _sha(rule["sha"]), "family": rule["after"],
                    "until": rule["until"]})
    return out


def live_reports(db, lot: int, sha: str, kind: str, *, repo: str, base: str,
                 now: float) -> list:
    """#11818 : preuve recalculée en direct pour un gel provisoire (sans note).

    Rend les reports `ameesh-provenance-report/1` qui lieraient une décision
    signée d'une autre tête à `sha`, sans rien écrire. Un doute ne donne
    aucun report (l'appelant garde fermé)."""
    sha = _sha(sha)
    if db is None or not repo or not base:
        return []
    if kind == KIND_PROVENANCE:
        rows = _valid_provenance(db, lot, now)
    elif kind == KIND_EXCEPTION:
        rows = _valid_exception(db, lot, now)
    else:
        return []
    out = []
    for row in rows:
        if row["sha"] == sha:
            continue
        proof = prove_range_diff(repo, row["sha"], sha, base=base)
        if not proof.get("ok"):
            continue
        out.append({"schema": REPORT_SCHEMA, "kind": kind,
                    "decision": int(row["decision"]),
                    "from": row["sha"], "to": sha,
                    "from_base": proof["from_base"],
                    "to_base": proof["to_base"],
                    "fingerprint": proof["fingerprint"]})
    return out


def _proof_for_freeze(repo: str, old: str, new: str, *, item, cfg) -> dict:
    if not repo:
        return {"ok": False,
                "reason": "aucun dépôt lisible pour prouver le range-diff"}
    from . import lot_class, plan_git
    target = ""
    try:
        target = lot_class.default_base(cfg, item, repo) or ""
    except Exception:  # noqa: BLE001 - cible illisible : on essaie le défaut
        target = ""
    if not target:
        try:
            target = plan_git.default_target(repo) or ""
        except Exception:  # noqa: BLE001 - dépôt illisible : refus fermé
            target = ""
    if not target:
        return {"ok": False, "reason": "cible de la nouvelle tête illisible"}
    try:
        ref = lot_class._landing_ref(repo, target)
        tip = plan_git._commit(repo, ref)
        if not tip:
            tip = plan_git._target_tip(repo, target)
    except Exception:  # noqa: BLE001 - cible illisible : refus fermé
        tip = None
    if not tip:
        return {"ok": False, "reason": "tête de cible illisible (%s)" % target}
    new_commit = _resolve_commit(repo, new)
    new_base = _merge_base(repo, new_commit, tip) if new_commit else ""
    if not new_base:
        return {"ok": False,
                "reason": "base de la nouvelle tête introuvable contre %s" % target}
    return prove_range_diff(repo, old, new, base=new_base)


def reports_at_freeze(db, item, sha: str, *, repo: str = "", cfg=None,
                      now: Optional[float] = None) -> list:
    """#11818 : les reports à écrire dans la note du gel de `sha`.

    Décline les décisions signées valides (`provenance-exit/1`,
    `review-exception/1`) prises sur une autre tête, si ameesh prouve par
    range-diff que le contenu est inchangé. Refuse le gel (`WorkError`) dès
    qu'une telle décision ne peut pas être reportée : la ligne exacte qui
    diffère est nommée et une nouvelle signature sur `sha` est demandée. Ne
    reporte rien si une décision directe valide existe déjà pour `sha`."""
    sha = _sha(sha)
    if db is None:
        return []
    lot = int((item or {}).get("id") or 0)
    now = time.time() if now is None else float(now)
    try:
        provenance = _valid_provenance(db, lot, now)
        exceptions = _valid_exception(db, lot, now)
    except Exception as exc:  # noqa: BLE001 - décisions illisibles : refus fermé
        raise work.WorkError(
            "freeze refused (provenance-report): signed decisions of lot #%s "
            "unreadable: %s: %s" % (lot, type(exc).__name__, exc)) from exc
    old_provenance = [row for row in provenance if row["sha"] != sha]
    old_exceptions = [row for row in exceptions if row["sha"] != sha]
    if not old_provenance and not old_exceptions:
        return []
    direct_provenance = any(row["sha"] == sha for row in provenance)
    direct_exceptions = any(row["sha"] == sha for row in exceptions)
    # B cx2 : un report déjà écrit sur un gel de cette même tête ne se réécrit
    # pas sur un regel (le gel suivant de la même tête n'en hérite jamais).
    existing_reports = []
    try:
        for mark in work.milestones(db, lot) or []:
            mark = mark or {}
            if mark.get("kind") != "frozen" or mark.get("annulled"):
                continue
            existing_reports.extend(reports_in_note(mark.get("note")))
    except Exception:  # noqa: BLE001 - frise illisible : aucun report connu
        existing_reports = []
    payloads = []
    failures = []
    for kind, rows, direct in (
            (KIND_PROVENANCE, old_provenance, direct_provenance),
            (KIND_EXCEPTION, old_exceptions, direct_exceptions)):
        if direct:
            continue
        for row in rows:
            if any(existing.get("kind") == kind
                   and int(existing.get("decision") or 0) == int(row["decision"])
                   and existing.get("from") == row["sha"]
                   and existing.get("to") == sha
                   for existing in existing_reports):
                continue
            proof = _proof_for_freeze(repo, row["sha"], sha, item=item, cfg=cfg)
            if not proof.get("ok"):
                failures.append((kind, row, proof))
                continue
            payloads.append({
                "schema": REPORT_SCHEMA, "kind": kind,
                "decision": int(row["decision"]),
                "from": row["sha"], "to": sha,
                "from_base": proof["from_base"],
                "to_base": proof["to_base"],
                "fingerprint": proof["fingerprint"]})
    if failures:
        kind, row, proof = failures[0]
        raise work.WorkError(
            "freeze refused (provenance-report): %s decision #%d on head %s "
            "cannot be carried to %s: %s; a new signature on %s is required "
            "(`ameesh decide ask --lot %s` with `%s lot=%s sha=%s ...`)"
            % (kind, row["decision"], row["sha"][:12], sha[:12],
               proof.get("reason") or "content changed", sha[:12], lot,
               DECLARATION if kind == KIND_PROVENANCE else "review-exception/1",
               lot, sha))
    payloads.sort(key=lambda payload: (payload["kind"], payload["decision"]))
    return payloads


def decision(db, lot: int, sha: str, *, now: float, freeze_id=None,
             freezes=(), reports=None, kind: str = KIND_PROVENANCE) -> Optional[dict]:
    """La décision signée qui accorde la sortie sur la tête `sha`, ou None.

    Toute décision du lot portant une déclaration est relue ; une déclaration
    illisible ou une preuve invalide est écartée, sans masquer une autre
    décision valide. Avec `freeze_id`, seule une décision liée à ce gel
    compte (`freeze=<id>` exact, ou `freeze=next` : le premier gel écrit
    après la demande). #11818 : une décision d'une tête antérieure lie aussi
    ce gel quand un report valide (`reports` ou note du gel) la porte."""
    sha = _sha(sha)
    if reports is None:
        reports = ([payload for payload in
                    _reports_for_freeze(freezes, freeze_id, kind, sha)
                    if kind == KIND_PROVENANCE]
                   if freeze_id is not None else [])
    else:
        reports = [payload for payload in reports or ()
                   if isinstance(payload, Mapping)
                   and payload.get("kind") == kind]
    for row in _valid_provenance(db, lot, now):
        rule_sha = row["sha"]
        carried = None
        if rule_sha == sha:
            rule = row
            if freeze_id is not None:
                if rule["freeze"] == NEXT:
                    binding = {"target": NEXT, "after_ts": row["created_ts"]}
                else:
                    binding = {"target": CURRENT, "freeze": rule["freeze"]}
                if covered_freeze(binding, freezes, sha) != int(freeze_id):
                    continue
        else:
            if freeze_id is None:
                continue
            matches = [payload for payload in reports
                       if payload.get("kind") == KIND_PROVENANCE
                       and int(payload.get("decision") or 0) == row["decision"]
                       and _sha(payload.get("from")) == rule_sha
                       and _sha(payload.get("to")) == sha]
            if not matches:
                continue
            carried = matches[0]
        result = {"decision": row["decision"], "option": row["option"],
                  "actor": row["actor"]}
        if carried is not None:
            result["reported_from"] = rule_sha
            result["report"] = dict(carried)
        return result
    return None


def of_head(db, lot: int, sha: str, *, freeze, freezes, klass=None, cfg=None,
            repo=None, authors: Iterable[str] = (), now: float,
            base: str = "", reports=None) -> Optional[dict]:
    """La sortie (b) sur le gel `freeze` (`{id}`) de la tête `sha`, ou None.

    `freezes` sont les jalons de gel du lot (`{id, at_ts, sha}`, le gel lu
    compris) : seule une autorisation liée à ce gel (`covered_freeze`) compte.
    #11818 : un gel provisoire sans note (préparation avant l'écriture) relit
    la preuve range-diff en direct avec `repo` et `base` ; un gel écrit lit le
    report machine de sa note.

    Rend `{schema, sha, applies, kind, actor, reason, decision, why}` :
    `applies` dit si l'impossibilité est levée pour cette tête. Un geste
    pilote sur un lot SQL ou droits, ou posé par un auteur/correcteur de la
    tête, est rendu avec `applies=False` et sa cause : la porte la nomme.
    `klass` est la classe déjà lue (porte) ; sans elle, elle est lue ici et
    une lecture impossible exige la signature. Lève si le journal ou les
    décisions sont illisibles : l'appelant échoue fermé.
    """
    sha = _sha(sha)
    try:
        freeze_id = int((freeze or {}).get("id"))
    except (TypeError, ValueError):
        return None
    if not _SHA.fullmatch(sha) or db is None:
        return None
    current = None
    for mark in freezes or ():
        mark = mark or {}
        try:
            if int(mark.get("id") or 0) == freeze_id:
                current = mark
                break
        except (TypeError, ValueError):
            continue
    if reports is None:
        reports = [payload for payload in
                   _reports_for_freeze(freezes, freeze_id, KIND_PROVENANCE, sha,
                                       freeze=current or freeze)
                   if payload.get("kind") == KIND_PROVENANCE]
        provisional = bool((freeze or {}).get("provisional")
                           or (current or {}).get("provisional"))
        if not reports and provisional and repo and base:
            try:
                reports = live_reports(
                    db, lot, sha, KIND_PROVENANCE, repo=str(repo),
                    base=str(base), now=now)
            except Exception:  # noqa: BLE001 - preuve illisible : fermé
                reports = []
    else:
        reports = [payload for payload in reports or ()
                   if isinstance(payload, Mapping)
                   and payload.get("kind") == KIND_PROVENANCE]
    signed = decision(db, lot, sha, now=now, freeze_id=freeze_id,
                      freezes=freezes, reports=reports)
    if signed is not None:
        out = {"schema": SCHEMA, "sha": sha, "applies": True, "kind": "decision",
               "actor": signed["actor"], "reason": "", "decision": signed["decision"],
               "freeze": freeze_id,
               "why": "signed owner decision #%d" % signed["decision"]}
        if signed.get("reported_from"):
            out["reported_from"] = signed["reported_from"]
            out["report"] = signed.get("report")
        return out
    found = [row for row in gestures(db, lot, sha)
             if covered_freeze(row["binding"], freezes, sha) == freeze_id]
    if not found:
        return None
    excluded = {str(name or "").strip().lower() for name in authors or ()
                if str(name or "").strip()}
    kept = [row for row in found if row["actor"].lower() not in excluded]
    if not kept:
        last = found[-1]
        return {"schema": SCHEMA, "sha": sha, "applies": False, "kind": "pilot",
                "actor": last["actor"], "reason": last["reason"], "decision": None,
                "why": ("provenance exit by %s not applied: an author or corrector "
                        "of the head does not decide its own provenance"
                        % last["actor"])}
    last = kept[-1]
    if klass is None:
        klass = _klass_of(cfg, db, lot, sha, repo=repo)
    if signature_required(klass):
        return {"schema": SCHEMA, "sha": sha, "applies": False, "kind": "pilot",
                "actor": last["actor"], "reason": last["reason"], "decision": None,
                "why": ("provenance exit by %s not applied: this lot touches SQL, "
                        "rights or real production, or its class is in doubt "
                        "(canon §2, two families): a signed owner decision "
                        "(`%s lot=%s sha=%s`) is required, not an agent's gesture"
                        % (last["actor"], DECLARATION, lot, sha))}
    return {"schema": SCHEMA, "sha": sha, "applies": True, "kind": "pilot",
            "actor": last["actor"], "reason": last["reason"], "decision": None,
            "freeze": freeze_id,
            "why": "pilot decision by %s: %s" % (last["actor"], last["reason"])}


# --- écriture ----------------------------------------------------------------

def record(cfg, db, lot: int, sha: str, *, reason: str, target: str,
           actor: Optional[str] = None) -> dict:
    """Le geste pilote (b) : journalise acteur, tête et motif, avec sa preuve.

    Même autorité que le plancher d'avis (humain, orchestrateur ou agent de
    conception déclaré). La tête doit être exacte (40 hex) et le motif
    présent ; `target` nomme le seul gel couvert : `current` (le dernier gel
    écrit, qui doit porter cette tête) ou `next` (le prochain gel écrit, voie
    normale puisque le gel refuse la tête impossible). L'assigné du lot ne
    tranche pas sa propre provenance. Le geste
    n'ouvre rien seul : la porte ne l'applique que sur cette tête, quand
    toutes les familles éligibles ont relu, et jamais à un lot SQL ou droits
    (décision signée due). Rend `{lot, sha, actor, reason, changed}`.
    """
    head = _sha(sha)
    if not _SHA.fullmatch(head):
        raise work.WorkError("provenance exit refused: the exact head (40 hex "
                             "characters) is required, not %r" % (sha,))
    why = " ".join(str(reason or "").split())
    if not why:
        raise work.WorkError("provenance exit refused: --reason is required (the "
                             "decision is traced with its motive)")
    if target not in (CURRENT, NEXT):
        raise work.WorkError("provenance exit refused: name the freeze it "
                             "covers, --exit-freeze next (the next freeze of "
                             "this head) or current (its current freeze)")
    who = work.corrector(cfg, db, actor, what="provenance exit", history=False)
    item = work.get(db, lot)
    if item is None:
        raise work.WorkError("lot %s not found" % lot)
    if item["state"] in lifecycle.COMPLETED:
        raise work.WorkError("lot %s is %s: no provenance exit to record"
                             % (lot, item["state"]))
    if storage.is_remote(db):
        raise work.WorkError(
            "provenance exit refused: a mediated session cannot write it; the "
            "pilot records it from its own host")
    if str(item.get("assignee") or "").strip().lower() == who.strip().lower():
        raise work.WorkError("provenance exit refused: the lot's assignee does "
                             "not decide its own provenance")
    evidence = {"schema": EVIDENCE_SCHEMA, "sha": head, "actor": who,
                "reason": why, "target": target}
    with db.transaction() as tx:
        # Le verrou de la ligne du lot sérialise avec l'écriture d'un gel : la
        # borne lue ici est celle que le prochain gel dépassera.
        tx.execute("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                   (int(lot),))
        freezes = [row for row in (work.milestones(tx, int(lot)) or [])
                   if row.get("kind") == "frozen"]
        latest = latest_freeze_id(freezes)
        if target == CURRENT:
            rows = _freeze_rows(freezes)
            if not rows or rows[-1][2] != head:
                raise work.WorkError(
                    "provenance exit refused: the lot's current freeze is not "
                    "head %s; use --exit-freeze next to cover its next freeze"
                    % head[:12])
            evidence["freeze"] = latest
            label = "freeze#%d" % latest
        else:
            evidence["after_freeze"] = latest
            label = "next-freeze"
        tx.execute("INSERT INTO work_item_events (work_item_id, state, note,"
                   " actor, evidence) VALUES (%s, %s, %s, %s, %s::jsonb)",
                   (int(lot), lifecycle.phase(item), line(head, why, label),
                    who, json.dumps(evidence)))
        tx.execute("UPDATE work_items SET updated_at = now() WHERE id = %s",
                   (int(lot),))
    return {"lot": int(lot), "sha": head, "actor": who, "reason": why,
            "target": target, "freeze": evidence.get("freeze"),
            "after_freeze": evidence.get("after_freeze"), "changed": True}
