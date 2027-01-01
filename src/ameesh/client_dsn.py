# SPDX-License-Identifier: AGPL-3.0-only
"""#11659 (EP8.5, #8556) : le DSN client d'un hôte, contrôlé et remis en conformité.

    ameesh db client-dsn --hosts HUB,R1,R2 [--home DIR] [--pgpass FILE] [--json]
    ameesh db client-dsn --hosts HUB,R1,R2 --apply --lot N

Le 31/12, le bureau a passé AG2 et AG3 en DSN trois hôtes, hub en tête, avec
`target_session_attrs=read-write` : copie `.avant-8556-<ts>` de
`critiques.json`, puis `.pgpass` complété pour les répliques. AG1 et le poste
le refont à leur retour. Ce module dit, en lecture seule, si un hôte est
conforme, et `--apply` refait ce geste à l'identique.

Fichiers lus sous le HOME (`--home`, le HOME du processus par défaut) :

* `~/.config/ameesh/config.json` et `~/.config/ameesh/runner-profiles/*.json`,
  clé `dsn` : un DSN qui vise au moins un hôte de la grappe doit lister
  exactement `--hosts`, dans cet ordre (le hub d'abord), et porter
  `target_session_attrs=read-write` en clair (psql, pg_dump lisent le même
  DSN, sans la correction que `config.load` applique). Un DSN qui ne vise
  aucun hôte de la grappe (socket du PgBouncer local, relais) n'est pas
  concerné ;
* `~/.config/pgbouncer/amont.dsn` : même liste d'hôtes, sans exigence sur
  `target_session_attrs` (`deploy/pgbouncer-host.py amont` résout le
  primaire) ; contrôlé seulement : `--apply` n'y touche pas, et refuse tant
  qu'il n'est pas conforme ;
* un DSN à service (`service=`) est non conforme et non réparable : ses
  hôtes viennent du fichier de services, que ce contrôle ne lit pas ;
* `~/.pgpass` (ou `--pgpass`, ou `PGPASSFILE` sans `--home`) : pour chaque
  hôte de la grappe, une entrée qui couvre le port, la base et l'utilisateur
  de chaque DSN concerné et de chaque ligne du hub ; fichier ordinaire en
  0600, sinon libpq l'ignore. Seuls les quatre premiers champs sont lus : le
  contrôle compte les entrées par hôte, il ne garde ni n'affiche aucun mot de
  passe (lecture octet par octet jusqu'au quatrième « : », le reste de la
  ligne passé sans être décodé ; seul `--apply` lit les lignes entières pour
  en recopier une). Un `.pgpass` absent, ou
  sans ligne du hub quand aucun DSN ne vise la grappe, est non conforme : les
  entrées par hôte sont requises.

`--apply` (usage du bureau, sous son lot) n'écrit rien si un écart n'est pas
réparable : sinon, pour chaque fichier à changer, une copie
`<fichier>.avant-<lot>-<ts>` (0600, jamais écrasée), puis une écriture
atomique en 0600 : le DSN remplacé dans le texte du JSON (le reste octet pour
octet), les lignes `.pgpass` manquantes recopiées d'une ligne existante du
même port, base et utilisateur (le hub d'abord) avec l'hôte changé. Il ne
relance aucun service ni exécuteur. Retour arrière : remettre les copies.
"""
from __future__ import annotations

import argparse
import getpass
import glob
import json
import os
import stat
import sys
import tempfile
from datetime import datetime, timezone

from . import dsn as dsn_mod

SCHEMA = "ameesh-client-dsn/1"
DEFAULT_PORT = "5432"


class Refused(Exception):
    """`--apply` refusé ; le message dit ce qui était déjà écrit (« nothing
    written » avant toute écriture) et ne cite aucun secret."""


# -- .pgpass ------------------------------------------------------------------

def pgpass_fields(line: str) -> list[str] | None:
    """Les quatre premiers champs d'une ligne (hôte, port, base, utilisateur),
    déséchappés comme libpq les lit ; None pour un commentaire, une ligne vide
    ou incomplète. Le cinquième champ, le mot de passe, n'est jamais lu."""
    if not line.strip() or line.startswith("#"):
        return None
    fields, current, i = [], [], 0
    while i < len(line) and len(fields) < 4:
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            current.append(line[i + 1])
            i += 2
            continue
        if c == ":":
            fields.append("".join(current))
            current = []
        elif c in "\r\n":
            break
        else:
            current.append(c)
        i += 1
    return fields if len(fields) == 4 else None


def _covers(entry: list[str], host: str, need: tuple[str, str, str]) -> bool:
    """L'entrée sert-elle (hôte, port, base, utilisateur) ? `*` couvre tout ;
    un `*` demandé n'est couvert que par un `*`."""
    if entry[0] not in (host, "*"):
        return False
    return all(have == "*" or have == want for have, want in zip(entry[1:], need))


def _escape(host: str) -> str:
    return host.replace("\\", "\\\\").replace(":", "\\:")


def _with_host(raw: str, host: str) -> str:
    """La ligne brute avec un autre premier champ ; le reste, secret compris,
    recopié tel quel sans être interprété."""
    i = 0
    while i < len(raw):
        if raw[i] == "\\":
            i += 2
            continue
        if raw[i] == ":":
            break
        i += 1
    return _escape(host) + raw[i:]


def _open_pgpass(path: str):
    """Le fichier sans tampon : un octet lu est un octet demandé."""
    return open(path, "rb", buffering=0)


def _skip_line(fh, buf: bytearray) -> bool:
    """Passe le reste de la ligne (le mot de passe) : les octets vont dans
    `buf`, réécrit à chaque lecture, où l'on ne cherche que le saut de ligne ;
    ni décodés ni copiés dans un objet. False en fin de fichier."""
    while True:
        n = fh.readinto(buf)
        if not n:
            return False
        i = buf.find(b"\n", 0, n)
        if i >= 0:
            fh.seek(i + 1 - n, os.SEEK_CUR)
            return True


def _pgpass_entries(fh):
    """[(quatre champs, numéro de ligne)] lus du flux octet par octet :
    l'extraction s'arrête au quatrième « : » non échappé, et le reste de la
    ligne est passé par `_skip_line`. Numéros comptés en « \\n », comme
    `apply` découpe le fichier. Commentaire, ligne vide ou incomplète : rien."""
    entries, number, buf = [], 0, bytearray(256)
    try:
        while True:
            fields, current, at_end, first = [], bytearray(), None, True
            while len(fields) < 4:
                c = fh.read(1)
                if not c:
                    at_end = "eof"
                    break
                if c == b"\n":
                    at_end = "nl"
                    break
                if (first and c == b"#") or c == b"\r":
                    break                      # commentaire ou ligne coupée
                first = False
                if c == b"\\":
                    c = fh.read(1)
                    if not c or c == b"\n":
                        at_end = "nl" if c else "eof"
                        break
                elif c == b":":
                    fields.append(current.decode("utf-8", "surrogateescape"))
                    current = bytearray()
                    continue
                current += c
            if len(fields) == 4:
                entries.append((fields, number))
            if at_end is None:
                at_end = "nl" if _skip_line(fh, buf) else "eof"
            if at_end == "eof":
                return entries
            number += 1
    finally:
        buf[:] = bytes(len(buf))


def _read_pgpass(path: str) -> tuple[dict, list[tuple[list[str], int]]]:
    """(état du fichier, [(quatre champs, numéro de ligne)]). Le contrôle ne
    lit que les quatre premiers champs (`_pgpass_entries`) : le mot de passe
    n'est ni décodé ni gardé ; seul `apply` relit le fichier pour recopier une
    ligne."""
    info = {"file": path, "state": "absent", "mode": None, "entries": {},
            "missing": [], "problems": [], "fixable": True}
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return info, []
    if not stat.S_ISREG(st.st_mode):
        info.update(state="unreadable", fixable=False)
        info["problems"].append("not a regular file")
        return info, []
    info["mode"] = "%04o" % stat.S_IMODE(st.st_mode)
    try:
        with _open_pgpass(path) as fh:
            parsed = _pgpass_entries(fh)
    except OSError as exc:
        info.update(state="unreadable", fixable=False)
        info["problems"].append("unreadable (%s)" % exc.strerror)
        return info, []
    info["state"] = "present"
    if stat.S_IMODE(st.st_mode) & 0o077:
        info["problems"].append("mode %s: libpq ignores a file readable by group or others"
                                % info["mode"])
    return info, parsed


# -- DSN files ------------------------------------------------------------------

def _dsn_files(home: str) -> list[tuple[str, str]]:
    """[(chemin, nature)] : `ameesh` (clé `dsn` d'un JSON) ou `amont`."""
    base = os.path.join(home, ".config", "ameesh")
    files = [(os.path.join(base, "config.json"), "ameesh")]
    files += [(p, "ameesh") for p in sorted(glob.glob(os.path.join(base, "runner-profiles", "*.json")))]
    files.append((os.path.join(home, ".config", "pgbouncer", "amont.dsn"), "amont"))
    return files


def _read_dsn(path: str, kind: str) -> tuple[str | None, str | None]:
    """(DSN ou None, erreur ou None)."""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, "unreadable (%s)" % exc.strerror
    if kind == "amont":
        return text.strip() or None, None
    try:
        raw = json.loads(text)
    except ValueError:
        return None, "invalid JSON"
    if not isinstance(raw, dict):
        return None, "JSON object expected"
    value = raw.get("dsn")
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, "`dsn` is not a string"
    return value, None


def _dsn_item(path: str, kind: str, cluster: list[str]) -> tuple[dict, str | None]:
    item = {"file": path, "kind": kind, "state": "absent", "hosts": [],
            "target_session_attrs": None, "problems": [], "fixable": False}
    value, error = _read_dsn(path, kind)
    if error:
        item.update(state="unreadable")
        item["problems"].append(error)
        return item, None
    if value is None:
        if os.path.exists(path):
            item["state"] = "no-dsn"
        return item, None
    try:
        names = dsn_mod.hosts(value)
        dsn_mod.endpoints(value)
    except dsn_mod.DsnError as exc:
        item.update(state="unreadable")
        item["problems"].append(str(exc))
        return item, None
    item["hosts"] = names
    if dsn_mod.parameter(value, "service") is not None:
        # ses hôtes sont dans le fichier de services, que ce contrôle ne lit pas
        item["state"] = "nonconforming"
        item["problems"].append("service DSN: its hosts come from the service file; "
                                "write the cluster hosts in the DSN")
        return item, None
    if not set(names) & set(cluster):
        item["state"] = "not-concerned"
        return item, None
    problems = item["problems"]
    if names != cluster:
        if not names or names[0] != cluster[0]:
            problems.append("hub %s not first" % cluster[0])
        missing = [h for h in cluster if h not in names]
        extra = [h for h in names if h not in cluster]
        if missing:
            problems.append("missing hosts: %s" % ",".join(missing))
        if extra:
            problems.append("hosts outside the cluster: %s" % ",".join(extra))
        if not missing and not extra and names[0] == cluster[0]:
            problems.append("host order differs from %s" % ",".join(cluster))
    tsa = dsn_mod.connection_value(value, dsn_mod.TARGET_SESSION_ATTRS)
    item["target_session_attrs"] = tsa
    if kind == "ameesh" and tsa != dsn_mod.READ_WRITE:
        problems.append("target_session_attrs=%s, expected %s"
                        % (tsa if tsa is not None else "(unset)", dsn_mod.READ_WRITE))
    item["state"] = "nonconforming" if problems else "ok"
    if problems and kind == "ameesh":
        try:
            fixed_dsn(value, cluster)
            item["fixable"] = True
        except dsn_mod.DsnError as exc:
            problems.append("not rewritable: %s" % exc)
    return item, value


def fixed_dsn(value: str, cluster: list[str]) -> str:
    """Le DSN réécrit : les hôtes de la grappe, dans l'ordre, puis
    `target_session_attrs=read-write` à la place de toute autre valeur."""
    rewritten = dsn_mod.with_hosts(value, cluster)
    rewritten = dsn_mod.without_parameter(rewritten, dsn_mod.TARGET_SESSION_ATTRS)
    rewritten = dsn_mod.primary(rewritten, {})
    if dsn_mod.connection_value(rewritten, dsn_mod.TARGET_SESSION_ATTRS) != dsn_mod.READ_WRITE:
        raise dsn_mod.DsnError("target_session_attrs not settable")
    return rewritten


def _needs(value: str, cluster: list[str]) -> set[tuple[str, str, str]]:
    """(port, base, utilisateur) que libpq cherchera dans `.pgpass` pour ce DSN."""
    user = dsn_mod.connection_value(value, "user") or getpass.getuser()
    database = dsn_mod.connection_value(value, "dbname") or user
    return {(port or DEFAULT_PORT, database, user)
            for host, port in dsn_mod.endpoints(value) if host in cluster}


# -- check and apply ----------------------------------------------------------

def check(home: str, cluster: list[str], pgpass: str) -> tuple[dict, dict]:
    """(rapport, état interne pour `apply`) ; n'écrit rien."""
    items, values = [], {}
    for path, kind in _dsn_files(home):
        item, value = _dsn_item(path, kind, cluster)
        items.append(item)
        if value is not None and item["state"] in ("ok", "nonconforming"):
            values[path] = value
    info, parsed = _read_pgpass(pgpass)
    needs: set[tuple[str, str, str]] = set()
    for value in values.values():
        needs |= _needs(value, cluster)
    for fields, _raw in parsed:   # les lignes du hub servent de modèle (geste du 31/12)
        if fields[0] == cluster[0]:
            needs.add(tuple(fields[1:]))
    info["entries"] = {host: sum(1 for f, _r in parsed if f[0] == host) for host in cluster}
    additions = []
    for need in sorted(needs):
        for host in cluster:
            if any(_covers(f, host, need) for f, _r in parsed):
                continue
            entry = {"host": host, "port": need[0], "dbname": need[1], "user": need[2]}
            info["missing"].append(entry)
            template = next(((f, number) for model in cluster for f, number in parsed
                             if f[0] == model and tuple(f[1:]) == need), None)
            if template is None:
                info["fixable"] = False
                info["problems"].append("no line to copy for %s:%s:%s:%s" % (host, *need))
            else:
                additions.append((template[1], template[0], host))
    if info["state"] == "absent":
        info["fixable"] = False
        info["problems"].append("absent: an entry per cluster host is required")
    elif info["state"] == "present" and not needs:
        info["fixable"] = False
        info["problems"].append("no entry for hub %s and no DSN to the cluster: "
                                "nothing to copy, nothing conforming" % cluster[0])
    if info["missing"]:
        info["problems"].insert(0, "missing entries: %s" % ", ".join(
            "%(host)s:%(port)s:%(dbname)s:%(user)s" % m for m in info["missing"]))
    if info["state"] == "present":
        info["state"] = "nonconforming" if info["problems"] else "ok"
    # absent : reste « absent », non conforme et pas réparable (rien à recopier)
    if info["state"] != "nonconforming":
        info["fixable"] = False
    conforming = (all(i["state"] not in ("nonconforming", "unreadable") for i in items)
                  and info["state"] == "ok")
    report = {"schema": SCHEMA, "home": home, "hosts": cluster, "hub": cluster[0],
              "dsn": items, "pgpass": info, "conforming": conforming}
    return report, {"values": values, "additions": additions, "pgpass": pgpass}


def _write_atomic(path: str, data: bytes) -> None:
    """Écrit `data` en 0600 à la place de `path`, par renommage."""
    folder = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=folder, prefix="." + os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    dir_fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _backup(path: str, data: bytes, suffix: str) -> str:
    target = path + suffix
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    return target


def _rewrite_json(text: str, old: str, new: str) -> str:
    """Le texte du JSON avec la seule valeur de `dsn` changée ; refusé si la
    chaîne n'y figure pas une seule fois telle que `json` l'écrit."""
    encoded = json.dumps(old)
    if text.count(encoded) != 1:
        raise Refused("nothing written; the DSN string is not written once in a form this tool can replace")
    result = text.replace(encoded, json.dumps(new))
    expected = json.loads(text)
    expected["dsn"] = new
    if json.loads(result) != expected:
        raise Refused("nothing written; rewriting the DSN would change another key")
    return result


def apply(report: dict, state: dict, cluster: list[str], lot: str,
          now: datetime | None = None) -> list[str]:
    """Refait le geste du bureau ; [ce qui a été fait]. `Refused` : rien écrit."""
    # amont.dsn n'est jamais réécrit ici : non conforme, il bloque comme tout
    # écart que l'outil ne sait pas réparer
    blocking = [i for i in report["dsn"]
                if i["state"] == "unreadable"
                or (i["state"] == "nonconforming" and not i["fixable"])]
    info = report["pgpass"]
    if blocking:
        raise Refused("nothing written; not rewritable: %s"
                      % ", ".join(i["file"] for i in blocking))
    if info["state"] in ("unreadable", "absent") or (info["state"] == "nonconforming"
                                                     and not info["fixable"]):
        raise Refused("nothing written; %s: %s"
                      % (info["file"], "; ".join(info["problems"]) or info["state"]))
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    suffix = ".avant-%s-%s" % (lot, stamp)
    # tout est préparé avant la première écriture
    plans = []
    for item in report["dsn"]:
        if item["state"] != "nonconforming" or item["kind"] != "ameesh":
            continue
        with open(item["file"], "rb") as fh:
            data = fh.read()
        old = state["values"][item["file"]]
        new = fixed_dsn(old, cluster)
        text = _rewrite_json(data.decode("utf-8"), old, new)
        plans.append((item["file"], data, text.encode("utf-8"),
                      "dsn: %s -> %s, target_session_attrs=%s"
                      % (",".join(item["hosts"]), ",".join(cluster), dsn_mod.READ_WRITE)))
    if info["state"] == "nonconforming":
        path = state["pgpass"]
        with open(path, "rb") as fh:
            data = fh.read()
        # découpage en « \n », comme `_pgpass_entries` : mêmes numéros de ligne
        lines = [raw.decode("utf-8", "surrogateescape").rstrip("\r")
                 for raw in data.split(b"\n")]
        copies = []
        for number, fields, host in state["additions"]:
            if number >= len(lines) or pgpass_fields(lines[number]) != fields:
                raise Refused("nothing written; %s changed since the check" % path)
            copies.append(_with_host(lines[number], host))
        del lines
        added = "".join(line + "\n" for line in copies)
        new_data = data
        if added:
            if new_data and not new_data.endswith(b"\n"):
                new_data += b"\n"
            new_data += added.encode("utf-8", "surrogateescape")
        hosts = sorted({m["host"] for m in info["missing"]})
        what = ("%d line(s) added for %s" % (len(copies), ",".join(hosts))
                if added else "rewritten")
        plans.append((path, data, new_data, what + ", mode 0600"))
    done = []
    for path, data, new_data, what in plans:
        try:
            backup = _backup(path, data, suffix)
            _write_atomic(path, new_data)
        except OSError as exc:
            raise Refused("%s: %s; already done: %s"
                          % (path, exc.strerror or exc, "; ".join(done) or "nothing")) from exc
        done.append("%s: %s (copy %s)" % (path, what, backup))
    return done


# -- command line -------------------------------------------------------------

def format_lines(report: dict) -> list[str]:
    home = report["home"].rstrip("/")

    def short(path: str) -> str:
        return "~" + path[len(home):] if path.startswith(home + "/") else path

    lines = ["client DSN (hub %s; hosts %s): %s"
             % (report["hub"], ",".join(report["hosts"]),
                "conforming" if report["conforming"] else "NON-CONFORMING")]
    for item in report["dsn"]:
        text = "  %s: %s" % (short(item["file"]), item["state"])
        if item["state"] == "ok":
            text += " (%s%s)" % (",".join(item["hosts"]),
                                 ", target_session_attrs=%s" % item["target_session_attrs"]
                                 if item["target_session_attrs"] else "")
        elif item["state"] == "not-concerned":
            text += " (hosts: %s)" % (",".join(item["hosts"]) or "libpq default")
        if item["problems"]:
            text += ": " + "; ".join(item["problems"])
            if item["fixable"]:
                text += " [--apply]"
        lines.append(text)
    info = report["pgpass"]
    text = "  %s%s: %s" % (short(info["file"]), " (%s)" % info["mode"] if info["mode"] else "",
                           info["state"])
    if info["entries"]:
        text += "; entries " + ", ".join("%s x%d" % kv for kv in info["entries"].items())
    if info["problems"]:
        text += ": " + "; ".join(info["problems"])
        if info["fixable"]:
            text += " [--apply]"
    lines.append(text)
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ameesh db client-dsn",
        description="this host's client DSN to the cluster: hub first, every host, "
                    "target_session_attrs, .pgpass entries (read-only; --apply repairs)")
    parser.add_argument("--hosts", required=True,
                        help="the cluster's hosts, hub first, comma-separated")
    parser.add_argument("--home", help="the HOME whose files are read (default: $HOME)")
    parser.add_argument("--pgpass", help="the password file (default: $PGPASSFILE "
                                         "without --home, else <home>/.pgpass)")
    parser.add_argument("--json", action="store_true", help="one JSON object (%s)" % SCHEMA)
    parser.add_argument("--apply", action="store_true",
                        help="redo the #8556 gesture: dated copy, atomic write, 0600; "
                             "restarts nothing")
    parser.add_argument("--lot", help="with --apply: the lot named in the copies "
                                      "(.avant-<lot>-<ts>)")
    args = parser.parse_args(argv)
    cluster = [h.strip() for h in args.hosts.split(",")]
    if not all(cluster) or len(set(cluster)) != len(cluster):
        parser.error("--hosts: distinct, non-empty host names")
    if args.apply and not (args.lot or "").strip().isalnum():
        parser.error("--apply needs --lot N (the lot the gesture is done under)")
    home = os.path.abspath(os.path.expanduser(args.home or "~"))
    pgpass = args.pgpass or (os.path.join(home, ".pgpass") if args.home
                             else os.environ.get("PGPASSFILE") or os.path.join(home, ".pgpass"))
    report, state = check(home, cluster, pgpass)
    if args.apply and not report["conforming"]:
        try:
            done = apply(report, state, cluster, args.lot.strip())
        except (Refused, OSError, dsn_mod.DsnError) as exc:
            print("client-dsn --apply: refused (%s)" % exc, file=sys.stderr)
            return 2
        for text in done:
            print("applied: " + text)
        report, _state = check(home, cluster, pgpass)
        report["applied"] = done
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        for text in format_lines(report):
            print(text)
    return 0 if report["conforming"] else 1
