# SPDX-License-Identifier: AGPL-3.0-only
"""Sondes de version des composants déployés (#10436, étude #10426 V2).

Le registre de V1 (``deployed_components``) dit **quoi** sonder ; ce module
exécute la sonde et rend une identité de version. Il alimente la santé de
l'hôte (``ameesh doctor``) sans comparer encore à la release active : ce
rapport hôte × composant est V3.

Deux formes de preuve, selon ``Component.proof`` :

* ``venv-path`` et ``version`` : la sonde déclarée est un argv **fixe**,
  exécuté sans shell, avec un environnement réduit, une entrée fermée et une
  borne de temps et de sortie. Un code de retour non nul, un délai dépassé,
  une sortie absente, illisible ou trop longue sont ``non-concluant``,
  jamais « à jour » ;
* ``fingerprint`` : un helper root posé sous ``/usr/local/sbin`` est lu
  **statiquement**, jamais exécuté : le fichier est ouvert en lecture seule
  (``O_NOFOLLOW``), son empreinte SHA-256 est calculée, et la constante
  ``EXPIRES`` (si elle existe) est lue dans le texte sans l'évaluer. La
  version est le **premier tag de release** dont l'arbre porte exactement ce
  contenu, sous le chemin ``source`` déclaré au registre ; une empreinte
  qu'aucun tag ne porte est ``non-concluant``. Le helper n'est donc jamais
  lancé, et rien n'est lu du mesh avec des droits root : la frontière de R3
  reste entière, le code root et la règle sudoers ne changent pas.

La sonde d'un composant ``fingerprint`` n'est jamais exécutée non plus : le
dernier argument de l'argv déclaré donne le chemin du fichier posé, que ce
module lit directement. Les autres sondes suivent leur argv déclaré.

Preuve ``process`` (#11347) : l'argv déclaré rend le MainPID d'une unité
utilisateur (``systemctl --user show --property=MainPID --value <unité>``) ;
ce module lit ensuite ``/proc/<pid>/cmdline``, en lecture seule et bornée.
L'identité est le venv **lancé**, pas le lien installé : un rattrapage qui
bascule le lien sans relancer l'unité reste visible en retard. Une unité
arrêtée (MainPID 0), un processus disparu ou lancé par le lien ``venv`` sont
``non-concluant``.

Les lignes du doctor sont bornées et ne portent aucune donnée brute d'erreur :
un diagnostic ne casse jamais le doctor et ne change pas son verdict.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from . import deployed_components as dc

#: Une sonde locale est bornée : quelques secondes, une sortie courte.
PROBE_TIMEOUT_S = 10
MAX_PROBE_OUTPUT = 64 * 1024
#: Le helper est un petit script ; un fichier plus gros n'est pas lu.
MAX_HELPER_BYTES = 1024 * 1024
#: `git cat-file --batch` sur les tags d'un dépôt local.
GIT_TIMEOUT_S = 30

#: Environnement minimal d'une sonde : ni jeton ni configuration hérités.
PROBE_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C"}
#: Même contrat pour les lectures git locales : aucun GIT_DIR hérité, aucune
#: configuration globale ou système, aucune invite.
GIT_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

#: Classes du registre (données) ← ``staging.kind`` des fiches Host (canon).
HOST_CLASS_BY_KIND = {"agents": "agents", "server": "serveur",
                      "workstation": "poste"}
#: Classes connues du registre, aussi utilisées comme étiquettes de repli.
#: #11347 : l'hôte du contrôleur est hors de la séquence staging, sans
#: ``staging.kind`` ; sa fiche le nomme par étiquette.
HOST_CLASSES = tuple(sorted(set(HOST_CLASS_BY_KIND.values()) | {"controleur"}))
#: #11347 : la ligne de commande d'un processus est courte ; au-delà, illisible.
MAX_CMDLINE_BYTES = 64 * 1024

#: Un tag de release : vX.Y.Z, sans zéro de tête (même grammaire que R3).
RELEASE_TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
                         r"\.(?:0|[1-9][0-9]*)")


class ProbeError(ValueError):
    """Lecture statique impossible ; le message est borné et sans secret."""


@dataclass(frozen=True)
class HelperReading:
    """Ce qu'une lecture statique prouve d'un helper root posé."""
    path: str
    fingerprint: str | None
    expires_at: datetime | None = None
    reason: str = ""

    @property
    def readable(self) -> bool:
        return self.fingerprint is not None and not self.reason

    def to_dict(self) -> dict:
        return {"path": self.path, "fingerprint": self.fingerprint,
                "expires_at": (self.expires_at.isoformat()
                               if self.expires_at is not None else None),
                "reason": self.reason}


@dataclass(frozen=True)
class ProbeReading:
    """L'identité observée d'un composant, ou la raison de son doute."""
    component: str
    proof: str
    identity: str | None = None
    fingerprint: str | None = None
    expires_at: datetime | None = None
    installed: str | None = None
    output: str = ""
    reason: str = ""

    @property
    def conclusive(self) -> bool:
        return self.identity is not None

    def to_dict(self) -> dict:
        return {"component": self.component, "proof": self.proof,
                "identity": self.identity, "fingerprint": self.fingerprint,
                "expires_at": (self.expires_at.isoformat()
                               if self.expires_at is not None else None),
                "installed": self.installed, "reason": self.reason}


def _bounded(text, limit: int = 160) -> str:
    """Un message de diagnostic : une ligne, bornée, sans donnée brute."""
    return " ".join(str(text).split())[:limit]


def _inconclusive(component: dc.Component, reason: str, **fields) -> ProbeReading:
    return ProbeReading(component.name, component.proof,
                        reason=_bounded(reason), **fields)


def _probe_output(component: dc.Component, *, run=subprocess.run,
                  env=None) -> tuple[str | None, str]:
    """(sortie, raison) de l'argv fixe déclaré : sans shell, borné."""
    if not component.probe:
        return None, "sonde absente"
    if component.proof not in dc.PROOFS:
        return None, "preuve inconnue"
    try:
        result = run(list(component.probe), shell=False,
                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, timeout=PROBE_TIMEOUT_S,
                     check=False, cwd="/", env=dict(env or PROBE_ENV))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, "sonde en échec (%s)" % type(exc).__name__
    if result.returncode != 0:
        return None, "sonde en échec (code %s)" % result.returncode
    output = result.stdout
    if output is None:
        return None, "sonde sans sortie"
    if isinstance(output, bytes):
        try:
            output = output.decode("utf-8")
        except UnicodeDecodeError:
            return None, "sortie illisible (encodage)"
    if not isinstance(output, str):
        return None, "sortie illisible"
    if len(output) > MAX_PROBE_OUTPUT:
        return None, "sortie trop longue (%d octets)" % len(output)
    return output, ""


def run_probe(component: dc.Component, *, run=subprocess.run) -> ProbeReading:
    """Exécute l'argv fixe déclaré et normalise sa sortie selon ``proof``.

    La sonde ne passe jamais par un shell ; l'environnement, le dossier
    courant et l'entrée standard sont fixés. Tout échec rend
    ``non-concluant`` : la valeur d'une sonde qui n'a pas répondu n'existe
    pas.
    """
    output, reason = _probe_output(component, run=run)
    if output is None:
        return _inconclusive(component, reason)
    identity = dc.normalize_identity(component.proof, output)
    if identity is None:
        return _inconclusive(component, "sortie illisible", output=output)
    return ProbeReading(component.name, component.proof, identity=identity,
                        output=output)


def _user_probe_env() -> dict:
    """L'environnement d'une sonde ``systemctl --user`` : son dossier
    d'exécution en plus, jamais l'environnement hérité."""
    env = dict(PROBE_ENV)
    env["XDG_RUNTIME_DIR"] = "/run/user/%d" % os.getuid()
    return env


def read_cmdline(pid: int, *, proc_root="/proc",
                 limit: int = MAX_CMDLINE_BYTES) -> tuple[list[str] | None, str]:
    """(arguments, raison) d'un processus, lus en lecture seule et bornés."""
    path = os.path.join(str(proc_root), str(int(pid)), "cmdline")
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        return None, "processus illisible (%s)" % type(exc).__name__
    if not data:
        return None, "processus sans ligne de commande"
    if len(data) > limit:
        return None, "ligne de commande trop longue"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "ligne de commande illisible (encodage)"
    return [arg for arg in text.split("\0") if arg], ""


def probe_process(component: dc.Component, *, run=subprocess.run,
                  proc_root="/proc") -> ProbeReading:
    """#11347 : le venv lancé par le MainPID que rend la sonde déclarée."""
    output, reason = _probe_output(component, run=run, env=_user_probe_env())
    if output is None:
        return _inconclusive(component, reason)
    value = output.strip()
    if not value.isdigit():
        return _inconclusive(component, "MainPID illisible")
    pid = int(value)
    if pid <= 0:
        return _inconclusive(component, "unité arrêtée (MainPID 0)")
    args, reason = read_cmdline(pid, proc_root=proc_root)
    if args is None:
        return _inconclusive(component, reason)
    text = "\n".join(args)
    identity = dc.normalize_identity(component.proof, text)
    if identity is None:
        return _inconclusive(component, "processus sans venv-<sha> lancé",
                             output=text)
    return ProbeReading(component.name, component.proof, identity=identity,
                        output=text)


def _call_name(node) -> str | None:
    """Nom pointé d'un appel statique (``dt.datetime``), sans l'évaluer."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return base + "." + node.attr if base else None
    return None


def _constant_int(node) -> int:
    if (not isinstance(node, ast.Constant) or isinstance(node.value, bool)
            or not isinstance(node.value, int)):
        raise ProbeError("EXPIRES n'est pas une constante entière")
    return node.value


def _tzinfo(node) -> timezone:
    """``tzinfo=dt.timezone.utc`` (ou absent : l'échéance est en UTC)."""
    if node is None:
        return timezone.utc
    if isinstance(node, ast.Constant) and node.value is None:
        return timezone.utc
    if isinstance(node, ast.Attribute) and node.attr == "utc" \
            and _call_name(node.value) in ("timezone", "dt.timezone",
                                           "datetime.timezone"):
        return timezone.utc
    raise ProbeError("fuseau d'EXPIRES illisible")


def _expiry_value(node) -> datetime:
    """Une valeur ``datetime(...)`` ou ``date(...)`` lue sans l'exécuter."""
    if not isinstance(node, ast.Call):
        raise ProbeError("EXPIRES n'est pas une date")
    name = _call_name(node.func)
    if name not in ("datetime", "datetime.datetime", "dt.datetime",
                    "date", "datetime.date", "dt.date"):
        raise ProbeError("EXPIRES n'est pas une date")
    if any(keyword.arg not in ("tzinfo",) for keyword in node.keywords):
        raise ProbeError("EXPIRES a un argument inconnu")
    args = [_constant_int(arg) for arg in node.args]
    if not 3 <= len(args) <= 7:
        raise ProbeError("EXPIRES a un nombre d'arguments invalide")
    if (name == "date" or name.endswith(".date")) and len(args) != 3:
        raise ProbeError("EXPIRES a un nombre d'arguments invalide")
    tz = next((keyword.value for keyword in node.keywords
               if keyword.arg == "tzinfo"), None)
    try:
        value = datetime(*args, tzinfo=_tzinfo(tz))
    except (TypeError, ValueError) as exc:
        raise ProbeError("EXPIRES hors calendrier") from exc
    return value.astimezone(timezone.utc)


def parse_expires(text: str) -> datetime | None:
    """Lit ``EXPIRES`` dans le texte d'un helper, sans l'importer.

    Absente, la constante rend ``None`` : ``adapter-catchup`` n'a pas
    d'échéance. Présente mais ambiguë (deux affectations) ou illisible, la
    lecture échoue et l'appelant rend ``non-concluant``.
    """
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as exc:
        raise ProbeError("texte du helper illisible (syntaxe)") from exc
    found = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [target.id for target in node.targets
                     if isinstance(target, ast.Name)]
            if "EXPIRES" in names:
                found.append(node.value)
        elif (isinstance(node, ast.AnnAssign)
              and isinstance(node.target, ast.Name)
              and node.target.id == "EXPIRES"):
            found.append(node.value)
    if not found:
        return None
    if len(found) > 1:
        raise ProbeError("plusieurs EXPIRES dans le helper")
    return _expiry_value(found[0])


def read_helper(path, *, limit: int = MAX_HELPER_BYTES) -> HelperReading:
    """Lit le fichier posé en lecture seule ; ne l'exécute jamais.

    Le chemin doit être absolu ; un lien symbolique est refusé
    (``O_NOFOLLOW``), comme un fichier non régulier ou trop gros. Le texte
    n'est jamais évalué : ``ast.parse`` ne fait que lire les constantes.
    """
    if not isinstance(path, str) or not path.startswith("/"):
        return HelperReading(str(path), None,
                             reason="chemin absolu du helper requis")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        return HelperReading(path, None, reason="helper illisible (%s)"
                             % type(exc).__name__)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return HelperReading(path, None, reason="helper non régulier")
        if info.st_size > limit:
            return HelperReading(path, None, reason="helper trop grand")
        chunks = []
        total = 0
        while total <= limit:
            chunk = os.read(descriptor, min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
    except OSError as exc:
        return HelperReading(path, None, reason="helper illisible (%s)"
                             % type(exc).__name__)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        return HelperReading(path, None, reason="helper trop grand")
    fingerprint = hashlib.sha256(data).hexdigest()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return HelperReading(path, fingerprint,
                             reason="texte du helper illisible (encodage)")
    try:
        expires = parse_expires(text)
    except (ProbeError, ValueError, TypeError, OverflowError) as exc:
        return HelperReading(path, fingerprint, reason=_bounded(exc))
    return HelperReading(path, fingerprint, expires)


def _git(repo, args, *, run=subprocess.run, stdin=None):
    """Un appel git borné, sans shell ; ``None`` si git échoue."""
    repo = os.path.abspath(os.path.expanduser(str(repo)))
    kwargs = {"shell": False, "stdout": subprocess.PIPE,
              "stderr": subprocess.PIPE, "timeout": GIT_TIMEOUT_S,
              "check": False, "cwd": "/", "env": dict(GIT_ENV)}
    if stdin is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = stdin
    try:
        result = run(["git", "-C", str(repo)] + list(args), **kwargs)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or result.stdout is None:
        return None
    return result.stdout


def _batch_blobs(data: bytes):
    """Décode ``git cat-file --batch`` : un objet par entrée, ``None`` absent."""
    blobs = []
    position = 0
    while position < len(data):
        end = data.find(b"\n", position)
        if end < 0:
            return None
        header = data[position:end]
        position = end + 1
        if header.endswith(b" missing"):
            blobs.append(None)
            continue
        parts = header.split(b" ")
        if len(parts) != 3 or not parts[2].isdigit():
            return None
        size = int(parts[2])
        blob = data[position:position + size]
        if len(blob) != size:
            return None
        position += size
        if data[position:position + 1] == b"\n":
            position += 1
        blobs.append(blob if parts[1] == b"blob" else None)
    return blobs


def release_fingerprints(repo, source: str, *, run=subprocess.run) -> dict:
    """Empreinte du fichier ``source`` → premier tag de release qui la porte.

    Les tags sont lus par ``git for-each-ref`` et leur contenu par un seul
    ``git cat-file --batch`` ; l'ordre est celui des versions croissantes,
    et la première rencontre gagne. Un dépôt absent, sans tag de release ou
    une sortie illisible rendent un dictionnaire vide (donc
    ``non-concluant``), jamais une version inventée.
    """
    if not isinstance(source, str) or not source:
        return {}
    tags = _git(repo, ["for-each-ref", "--format=%(refname:strip=2)",
                       "refs/tags"], run=run)
    if tags is None:
        return {}
    names = []
    for line in tags.decode("utf-8", "replace").splitlines():
        name = line.strip()
        if RELEASE_TAG.fullmatch(name):
            names.append(name)
    if not names:
        return {}
    try:
        names.sort(key=lambda name: dc.version_key(name[1:]))
    except dc.RegistryError:
        return {}
    specs = "".join("%s:%s\n" % (name, source) for name in names)
    batch = _git(repo, ["cat-file", "--batch"], run=run,
                 stdin=specs.encode("utf-8"))
    if batch is None:
        return {}
    blobs = _batch_blobs(batch)
    if blobs is None or len(blobs) != len(names):
        return {}
    found = {}
    for name, blob in zip(names, blobs):
        if blob is None:
            continue
        found.setdefault(hashlib.sha256(blob).hexdigest(), name)
    return found


def _tag_for(component: dc.Component, fingerprint: str, repo, *,
             run=subprocess.run, cache=None) -> tuple[str | None, str]:
    """(tag, raison) pour une empreinte observée, via le registre V2."""
    if not component.source:
        return None, "source absente du registre"
    if not repo:
        return None, "dépôt absent"
    if cache is None:
        cache = {}
    if component.source not in cache:
        cache[component.source] = release_fingerprints(
            repo, component.source, run=run)
    tag = cache[component.source].get(fingerprint)
    if tag is None:
        return None, "empreinte sans tag de release"
    return tag, ""


def _installed_path(component: dc.Component) -> str | None:
    """Le chemin posé que la sonde déclarée nomme, sans l'exécuter.

    Convention du registre : pour une preuve ``fingerprint``, le dernier
    argument de l'argv est le fichier posé (``sha256sum <chemin>``).
    """
    if not component.probe:
        return None
    path = component.probe[-1]
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    return path


def probe_component(component: dc.Component, *, repo=None,
                    run=subprocess.run, cache=None,
                    helper_reader=read_helper,
                    proc_root="/proc") -> ProbeReading:
    """L'identité observée d'un composant sur cet hôte, ou son doute.

    Un composant ``fingerprint`` posé par un geste root est lu statiquement :
    sa sonde (``sha256sum``) n'est pas lancée, le fichier est ouvert en
    lecture seule. Sa version est le tag de release qui porte l'empreinte.
    Un composant ``process`` est lu sur le processus lancé (#11347).
    """
    if component.proof == "process":
        return probe_process(component, run=run, proc_root=proc_root)
    if component.proof == "fingerprint" and component.placement == "root":
        path = _installed_path(component)
        if path is None:
            return _inconclusive(component, "chemin du helper absent")
        reading = helper_reader(path)
        if not reading.readable:
            return _inconclusive(component, reading.reason or "helper illisible",
                                 fingerprint=reading.fingerprint,
                                 installed=path)
        tag, reason = _tag_for(component, reading.fingerprint, repo,
                               run=run, cache=cache)
        if tag is None:
            return _inconclusive(component, reason,
                                 fingerprint=reading.fingerprint,
                                 installed=path)
        return ProbeReading(component.name, component.proof, identity=tag,
                            fingerprint=reading.fingerprint,
                            expires_at=reading.expires_at, installed=path)
    reading = run_probe(component, run=run)
    if reading.identity is None or component.proof != "fingerprint":
        return reading
    tag, reason = _tag_for(component, reading.identity, repo, run=run,
                           cache=cache)
    if tag is None:
        return _inconclusive(component, reason,
                             fingerprint=reading.identity, output=reading.output)
    return ProbeReading(component.name, component.proof, identity=tag,
                        fingerprint=reading.identity, output=reading.output)


def probe_host(registry: dc.Registry, host_class: str, *, repo=None,
               run=subprocess.run,
               helper_reader=read_helper) -> tuple[ProbeReading, ...]:
    """Sonde chaque composant déclaré pour cette classe d'hôte."""
    cache: dict = {}
    readings = []
    for component in registry.for_host_class(host_class):
        readings.append(probe_component(component, repo=repo, run=run,
                                        cache=cache,
                                        helper_reader=helper_reader))
    return tuple(readings)


def _utc(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc)
    return datetime.fromtimestamp(float(now), timezone.utc)


def format_reading(reading: ProbeReading, *, now=None) -> str:
    """Une ligne de doctor bornée : identité, empreinte et échéance."""
    if not reading.conclusive:
        return "%s = non-concluant (%s)" % (
            reading.component, reading.reason or "sans preuve")
    line = "%s = %s" % (reading.component, reading.identity)
    if reading.proof == "fingerprint":
        if reading.fingerprint:
            line += " (empreinte %s…)" % reading.fingerprint[:12]
        if reading.expires_at is not None:
            expiry = reading.expires_at
            line += ", échéance %s" % expiry.strftime("%Y-%m-%d")
            remaining = (expiry - _utc(now)).total_seconds()
            if remaining <= 0:
                line += " — dépassée"
            elif remaining <= dc.DUE_SOON_S:
                line += " — proche"
    return line


def component_lines(registry: dc.Registry, host_class: str, *, repo=None,
                    run=subprocess.run, now=None,
                    helper_reader=read_helper) -> list[str]:
    """Les lignes de doctor d'un hôte, une par composant de sa classe."""
    return [format_reading(reading, now=now)
            for reading in probe_host(registry, host_class, repo=repo, run=run,
                                      helper_reader=helper_reader)]


def host_class_of(canons, host_name: str) -> str | None:
    """La classe du registre pour une fiche Host : ``staging.kind`` d'abord.

    Les fiches emploient ``agents``/``server``/``workstation`` ; le registre
    de V1 nomme ses classes ``agents``/``serveur``/``poste``. Une fiche sans
    bloc staging peut se rabattre sur une étiquette de sa fiche.
    """
    for canon in canons or ():
        try:
            host = canon.host(host_name)
        except Exception:  # noqa: BLE001 - une fiche illisible ne casse rien
            continue
        if host is None:
            continue
        staging = getattr(host, "staging", None)
        kind = getattr(staging, "kind", None) if staging is not None else None
        if kind in HOST_CLASS_BY_KIND:
            return HOST_CLASS_BY_KIND[kind]
        for tag in getattr(host, "tags", None) or ():
            if tag in HOST_CLASSES:
                return tag
    return None


def registry_path() -> Path | None:
    """Le registre de l'arbre qui tourne : source, instantané ou clone posé.

    Le code installé vit dans le venv ; son instantané ``src-<sha7>`` (ou le
    clone ``src`` de déploiement à côté) porte ``deploy/components.json``.
    """
    here = Path(__file__).resolve().parents[2]
    prefix = Path(sys.prefix).resolve()
    parent = prefix.parent
    candidates = [here / "deploy" / "components.json"]
    if prefix.name.startswith("venv-"):
        candidates.append(parent / ("src-" + prefix.name[len("venv-"):])
                          / "deploy" / "components.json")
    candidates.append(parent / "src" / "deploy" / "components.json")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def repository(*, run=subprocess.run) -> str | None:
    """Un clone git local pour nommer les empreintes par tag de release.

    Le premier qui répond : l'instantané du venv, le clone de déploiement
    voisin, puis l'arbre d'où ce code est lu. Aucun nom d'hôte ni de client
    n'est compilé ; aucun accès réseau.
    """
    prefix = Path(sys.prefix).resolve()
    parent = prefix.parent
    candidates = []
    if prefix.name.startswith("venv-"):
        candidates.append(parent / ("src-" + prefix.name[len("venv-"):]))
    candidates.append(parent / "src")
    candidates.append(Path(__file__).resolve().parents[2])
    seen = set()
    for candidate in candidates:
        value = str(candidate)
        if value in seen or not candidate.is_dir():
            continue
        seen.add(value)
        out = _git(candidate, ["rev-parse", "--is-inside-work-tree"], run=run)
        if out is not None and out.strip() == b"true":
            return value
    return None


def _load_canons(cfg):
    if cfg is None:
        return []
    try:
        from . import canon as canon_mod
        return canon_mod.load_configured(cfg)
    except Exception:  # noqa: BLE001 - un canon illisible ne casse pas le doctor
        return []


def action_warnings(canons):
    """Report only public version and action identifiers, never module options."""
    from . import modules
    from .module_actions import UNSUPPORTED
    out = []
    for canon in canons:
        if not getattr(canon, "federation", None):
            continue
        try:
            resolution = modules.resolve(canon.federation, canon)
        except ValueError:
            continue  # invalid declarations remain errors in canon check
        for warning in resolution.warnings:
            if warning["code"] == UNSUPPORTED:
                out.append({key: warning[key] for key in (
                    "code", "project", "module", "distribution", "version",
                    "connector", "operation")})
    return out


def doctor_lines(cfg, canons=None, *, registry=None, repo=None,
                 run=subprocess.run, now=None) -> list[str]:
    """Les lignes de composants de cet hôte pour ``ameesh doctor``.

    Aucune base, aucun droit root : la classe vient du canon déjà chargé par
    le doctor, le registre de l'arbre qui tourne, le dépôt local pour les
    tags. Une lecture impossible est dite, sans casser le doctor.
    """
    if canons is None:
        canons = _load_canons(cfg)
    host_class = host_class_of(canons, getattr(cfg, "host", ""))
    if host_class is None:
        return ["non-concluant (classe d'hôte inconnue)"]
    if registry is None:
        path = registry_path()
        if path is None:
            return ["non-concluant (registre deploy/components.json absent)"]
        try:
            registry = dc.load_registry(path)
        except (dc.RegistryError, OSError) as exc:
            return ["non-concluant (registre invalide: %s)" % _bounded(exc)]
    if repo is None:
        repo = repository(run=run)
    return component_lines(registry, host_class, repo=repo, run=run, now=now)
