# SPDX-License-Identifier: AGPL-3.0-only
"""Socle des tests agent-mesh : schéma Postgres jetable, CLI en sous-processus.

Chaque classe de test reçoit son propre schéma (`t_<classe>_<hex>`) dans le
conteneur local `agent-mesh-pg` et son propre état sur disque : aucun test ne
touche les données de production ni les vrais harnais.
"""
from __future__ import annotations

import atexit
import dataclasses
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import unittest
from unittest import mock
import urllib.parse
import uuid
from unittest import mock

from ameesh import bench as bench_mod
from ameesh import config as config_mod
from ameesh import db as db_mod
from ameesh import migrations
from ameesh import standing_policy
from ameesh import work as work_mod
from ameesh.platform import SYSTEM as PLATFORM_SYSTEM
from . import gabarit

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(REPO, "src")
FAKEBIN = os.path.join(REPO, "tests", "fakebin")

#: L142 : la suite ne dépend pas de l'état du poste. Toute variable ameesh de
#: la session (AMEESH_*, AGENT_MESH_*, AGENT_MAIL_* : identité, état, schéma,
#: DSN de production…) est retirée, sauf les réglages du banc lui-même.
BENCH_ENV_VARS = frozenset((
    "AMEESH_TEST_DSN", "AGENT_MESH_TEST_DSN",
    "AMEESH_REQUIRE_DB", "AGENT_MESH_REQUIRE_DB",
    "AMEESH_DRIVER", "AGENT_MESH_DRIVER",
    "AMEESH_DB_TRACE",
    # #3752 : AMEESH_TEST_GABARIT=0 rejoue migrate() à chaque classe
    "AMEESH_TEST_GABARIT",
    # L98 T2b (#4408) : AMEESH_MODULES=bare, le job « profil nu » de la CI
    "AMEESH_MODULES",
    # #5629 : facteur des bornes murales des tests (`scaled`)
    "AMEESH_TEST_TIME_SCALE",
    # #3735/#7756 : AMEESH_BENCH_UPKEEP=0 désactive le ménage du banc (orphelins
    # et annexes) ; sans cette entrée, l'import de ce module retirait le réglage
    # et le document promettait une désactivation inopérante.
    "AMEESH_BENCH_UPKEEP",
))
#: L73/L142 : les caches de gestionnaires de paquets que le ménage redirige
#: (`menage.CACHES`, `menage.XDG_CACHE`) sont un « choix de l'hôte » que le
#: produit respecte — un agent exécuté par ameesh les porte donc dans son
#: environnement (`npm_config_store_dir`…). La suite ne doit pas les hériter :
#: un test qui veut ce cas les pose explicitement (`child_env`, `turn_env`).
HOST_CACHE_PREFIXES = ("npm_config_", "pnpm_config_")
HOST_CACHE_VARS = ("YARN_CACHE_FOLDER", "XDG_CACHE_HOME")


#: #5629 : facteur d'échelle des bornes murales des tests (délai d'attente,
#: fenêtre d'échéance). Sous psql, chaque requête est un processus : un banc
#: chargé (nocturne, CI de paquet en parallèle) y est plusieurs fois plus
#: lent qu'en local. `AMEESH_TEST_TIME_SCALE` le fixe ; à défaut, 5 sous
#: psql, 1 sinon. Une borne haute s'allonge sans rien coûter au vert ; une
#: durée que le test veut voir NON écoulée ne s'échelonne jamais.
def _time_scale() -> float:
    raw = os.environ.get("AMEESH_TEST_TIME_SCALE", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value >= 1.0:
            return value
        raise ValueError("AMEESH_TEST_TIME_SCALE invalide (nombre >= 1) : %r"
                         % raw)
    driver = (os.environ.get("AMEESH_DRIVER")
              or os.environ.get("AGENT_MESH_DRIVER") or "").strip()
    return 5.0 if driver == "psql" else 1.0


TIME_SCALE = _time_scale()


def scaled(seconds: float) -> float:
    """Borne murale `seconds` mise à l'échelle du banc (#5629)."""
    return seconds * TIME_SCALE


def standing_limits(*, connectors=("shell-noop",),
                    operations=("refund", "label", "send", "publish", "merge"),
                    approvers=("human:alice", "human:bob", "human:carol", "human:zoe"),
                    max_amount: int = 10 ** 9, max_duration_hours: int = 24 * 365,
                    currency: str | None = "EUR",
                    allow_missing_beneficiary: bool = True,
                    require_charter: bool = False,
                    require_targets: bool = False) -> standing_policy.Policy:
    """#7629 : un plafond de canon PERMISSIF pour les tests qui ne portent pas
    sur la politique (les cas de refus construisent la leur, plus stricte).

    Par défaut, aucun bénéficiaire n'est exigé : les tests historiques
    enregistrent des grants `any` ; les tests de portée nomment le leur."""
    rules = tuple(
        standing_policy.Rule(
            connector=connector, operations=tuple(operations), approvers=tuple(approvers),
            max_duration=int(max_duration_hours) * 3600, max_amount=int(max_amount),
            currency=currency, allow_missing_beneficiary=allow_missing_beneficiary,
            require_charter=require_charter, require_targets=require_targets)
        for connector in connectors)
    return standing_policy.Policy(rules=rules)


#: L98 T2b (#4408) : au profil nu (`AMEESH_MODULES=bare`), le cœur tourne sans
#: module intégré ; un test qui lit `dev` ou `it` est alors sauté, jamais faux.
BARE_PROFILE = os.environ.get("AMEESH_MODULES", "").strip() == "bare"
needs_builtin_modules = unittest.skipIf(
    BARE_PROFILE, "modules intégrés requis (profil nu, AMEESH_MODULES=bare)")


def _host_cache_var(name: str) -> bool:
    """Variable de cache des gestionnaires de paquets du poste (L73/L142)."""
    return (name.lower().startswith(HOST_CACHE_PREFIXES)
            or name in HOST_CACHE_VARS)


def _drop_host_cache(env: dict) -> None:
    """Retire de `env` les caches du poste (avant tout choix explicite)."""
    for name in [n for n in env if _host_cache_var(n)]:
        env.pop(name, None)


for _name in list(os.environ):
    if _host_cache_var(_name):
        del os.environ[_name]
    elif (_name.startswith(("AMEESH_", "AGENT_MESH_", "AGENT_MAIL_"))
            and _name not in BENCH_ENV_VARS):
        del os.environ[_name]

#: #6228 : les dossiers temporaires du banc sont créés à l'import du module et
#: vivaient jusqu'à la mort du processus ; le TMPDIR de `paquet-auto` en
#: gardait des milliers par jour. On ne retire QUE les dossiers que ce
#: processus a créés (jamais un dossier fourni par l'environnement), et
#: seulement à sa sortie : leur rôle d'isolement pendant la suite est inchangé.
_TEMP_DIRS: list[str] = []
#: le processus qui a créé ces dossiers : un enfant forké qui sort normalement
#: (sans `os._exit`) hérite de la liste et ne doit pas retirer ceux du parent.
_TEMP_DIRS_PID = os.getpid()


def _mkdtemp(prefix: str) -> str:
    """Dossier temporaire du banc, retiré à la sortie de ce processus."""
    path = tempfile.mkdtemp(prefix=prefix)
    _TEMP_DIRS.append(path)
    return path


def _cleanup_temp_dirs() -> None:
    """#6228 : retire les dossiers temporaires créés par CE processus."""
    if os.getpid() != _TEMP_DIRS_PID:
        return
    while _TEMP_DIRS:
        shutil.rmtree(_TEMP_DIRS.pop(), ignore_errors=True)


def launcher_home(prefix: str = "ameesh-launcher-home-") -> str:
    """#8458 : un HOME de banc qui porte le lanceur stable `~/.local/bin/ameesh`.

    `watch.enable` et `watch.arm` refusent d'écrire une unité sans ce lanceur :
    un banc qui les exerce pose donc ce HOME au lieu de dépendre de celui du
    poste (un exécuteur de CI n'en a pas, et la suite doit y être verte)."""
    home = _mkdtemp(prefix=prefix)
    launcher = os.path.join(home, ".local", "bin", "ameesh")
    os.makedirs(os.path.dirname(launcher))
    with open(launcher, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n")
    os.chmod(launcher, 0o755)
    return home


atexit.register(_cleanup_temp_dirs)

#: et la configuration de l'hôte (~/.config/ameesh/config.json, ou l'ancienne
#: ~/.config/agent-mesh/config.json) n'est jamais lue : ses canons imposent un
#: responsable humain, fixent fils et hôte. Les tests de configuration posent
#: leur propre AMEESH_CONFIG. HOME reste celui du poste (~/.pgpass du banc).
#: « Aucune config » se dit par un fichier VIDE mais EXISTANT : un chemin
#: explicite absent est refusé (#1127), et un chemin absent ne peut donc plus
#: servir de sentinelle.
#: #8000 : ce fichier est posé par `tests/__init__.py`, donc avant tout module
#: de test — y compris ceux qui n'importent pas ce socle et lisaient sinon le
#: canon de l'hôte (`scripts/test-plan.py:make_plan`). La boucle ci-dessus
#: retire les variables AMEESH_* de la session : on repose la config vide du
#: paquet, et on la réexporte pour les témoins qui nomment son chemin.
from . import EMPTY_CONFIG  # noqa: E402
os.environ["AMEESH_CONFIG"] = EMPTY_CONFIG
os.environ["AGENT_MESH_CONFIG"] = EMPTY_CONFIG
# la surcharge AMEESH_CODEX_SESSIONS prime sur CODEX_HOME : jamais héritée
os.environ.pop("AMEESH_CODEX_SESSIONS", None)
TEST_DSN = os.environ.get(
    "AMEESH_TEST_DSN", os.environ.get(
        "AGENT_MESH_TEST_DSN",
        #: aucun secret dans le dépôt : PGPASSWORD/~/.pgpass pour le banc local.
        "postgresql://agent_mesh@127.0.0.1:55432/agent_mesh",
    ),
)

#: #9566 : le banc ne vise jamais le mesh vivant. Le 29/11, un
#: `AMEESH_TEST_DSN` hérité d'une session a fait tourner `PgTestCase.setUp`
#: contre la base centrale (10.78.0.10/ameesh) et vidé 41 tables de public.
#: Un schéma `t_*` nommé par le DSN ne suffit pas à rendre un serveur partagé
#: inoffensif : `PgTestCase` crée son propre schéma, `_bench_roles` agit sur
#: les rôles du cluster et les migrations peuvent créer des objets hors du
#: schéma. Aucune cible partagée n'est donc admise, même avec un `t_*` : seuls
#: le banc local et un socket local hors mesh passent.
HOTES_DU_MESH = ("ameesh-agents-1", "ameesh-agents-2", "ameesh-agents-3",
                 "manaty-mesh-1", "pc-smichea")
SOUS_RESEAUX_DU_MESH = ("10.77.", "10.78.")
ADRESSES_DU_MESH = ("78.232.56.22", "78.232.60.1", "51.15.137.245")
ADRESSES_LOCALES = ("127.0.0.1", "localhost", "::1")
_DSN_KV = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*('(?:[^'\\]|\\.)*'|\S+)")


class BancDsnRefuse(RuntimeError):
    """Le DSN du banc vise un serveur du mesh vivant : le banc ne démarre pas."""


def _hote_local_du_mesh() -> bool:
    """Le poste qui exécute la suite est-il un hôte du mesh ?

    Sur un de ces hôtes, `127.0.0.1:5432` est le PostgreSQL du cluster (le
    banc local, lui, écoute sur 55432) : un DSN loopback y est aussi vivant
    qu'un DSN vers 10.78.0.10.
    """
    nom = socket.gethostname().split(".", 1)[0].strip().lower()
    return (nom in HOTES_DU_MESH
            or bool(re.fullmatch(r"(?:ameesh-agents|manaty-mesh)-\d+", nom)))


def _lister(valeur: str) -> list[str]:
    """Une liste libpq (hôtes, ports) : chaque virgule compte, vide compris."""
    return [part.strip() for part in valeur.split(",")]


def _parametres_dsn(dsn: str) -> dict[str, list[str]]:
    """Tous les paramètres qui décident de la cible, sans « dernier gagne ».

    Chaque occurrence de `host`, `hostaddr`, `port`, `dbname` et `service` est
    conservée : une valeur du mesh ne peut pas être masquée par une valeur
    locale du même paramètre. Les variables PG* ne remplacent un paramètre que
    lorsqu'il est absent du DSN, comme libpq. Un DSN que ce lecteur ne comprend
    pas (`service=`, nom nu, guillemets invalides) lève : `refus_dsn_de_banc`
    le refuse, jamais ne l'interprète par défaut.
    """
    params: dict[str, list[str]] = {}

    def ajouter(cle: str, valeur: str) -> None:
        params.setdefault(cle, []).append(valeur)

    if dsn.startswith(("postgresql://", "postgres://")):
        parts = urllib.parse.urlsplit(dsn)
        autorite = parts.netloc.rsplit("@", 1)[-1]
        for entree in autorite.split(","):
            if not entree:
                continue
            if entree.startswith("["):           # [::1]:5432
                hote, _, reste = entree[1:].partition("]")
                port = reste[1:] if reste.startswith(":") else ""
            elif ":" in entree:
                hote, port = entree.split(":", 1)
            else:
                hote, port = entree, ""
            if hote:
                ajouter("host", urllib.parse.unquote(hote))
            if port:
                ajouter("port", urllib.parse.unquote(port))
        for morceau in filter(None, parts.query.split("&")):
            if morceau.count("=") != 1:
                raise ValueError("requête illisible")
            cle, valeur = morceau.split("=", 1)
            cle = urllib.parse.unquote(cle).lower()
            valeur = urllib.parse.unquote(valeur)
            if cle in ("host", "hostaddr", "port"):
                for element in _lister(valeur):
                    ajouter(cle, element)
            elif cle in ("dbname", "service"):
                ajouter(cle, valeur)
        base = urllib.parse.unquote(parts.path.lstrip("/"))
        if base:
            ajouter("dbname", base)
    elif "=" in dsn:
        pos = 0
        for match in _DSN_KV.finditer(dsn):
            if dsn[pos:match.start()].strip():
                raise ValueError("DSN illisible")
            cle = match.group(1).lower()
            valeur = match.group(2)
            if len(valeur) >= 2 and valeur[0] == valeur[-1] == "'":
                valeur = re.sub(r"\\(.)", r"\1", valeur[1:-1])
            if cle in ("host", "hostaddr", "port"):
                for element in _lister(valeur):
                    ajouter(cle, element)
            elif cle in ("dbname", "service"):
                ajouter(cle, valeur)
            pos = match.end()
        if dsn[pos:].strip():
            raise ValueError("DSN illisible")
    else:
        raise ValueError("DSN nu")

    if "host" not in params and os.environ.get("PGHOST"):
        params["host"] = _lister(os.environ["PGHOST"])
    if "hostaddr" not in params and os.environ.get("PGHOSTADDR"):
        params["hostaddr"] = _lister(os.environ["PGHOSTADDR"])
    if "port" not in params:
        params["port"] = _lister(os.environ.get("PGPORT") or "5432")
    if "service" not in params and os.environ.get("PGSERVICE"):
        params["service"] = [os.environ["PGSERVICE"]]
    return params


def _port_egale(ports: list[str], attendu: int) -> bool:
    """Un port de la liste vaut-il `attendu` (libpq lit un entier) ?"""
    for port in ports:
        try:
            if int(port, 10) == attendu:
                return True
        except ValueError:
            continue
    return False


def _motif_hote(host: str, ports: list[str]) -> str | None:
    """Pourquoi cette destination vise le mesh vivant, ou None si locale."""
    h = host.strip().lower().rstrip(".")
    if not h:
        return "hôte vide"
    if h.startswith("/"):
        if "pgbouncer" in h:
            return "socket PgBouncer du mesh (%s)" % h
        if _hote_local_du_mesh():
            return "socket PostgreSQL local d'un hôte du mesh (%s)" % h
        return None
    nom = h.split(".", 1)[0]
    if h in HOTES_DU_MESH or nom in HOTES_DU_MESH:
        return "hôte du mesh (%s)" % h
    if h.startswith(SOUS_RESEAUX_DU_MESH) or h in ADRESSES_DU_MESH:
        return "adresse du réseau du mesh (%s)" % h
    if h in ADRESSES_LOCALES:
        if _hote_local_du_mesh() and _port_egale(ports, 5432):
            return "PostgreSQL local d'un hôte du mesh (%s)" % h
        return None
    return "hôte non local (%s)" % h


def _motif_mesh(hosts: list[str], hostaddrs: list[str],
                ports: list[str]) -> str | None:
    """Pourquoi ce DSN vise le mesh vivant, ou None s'il reste local.

    `hostaddr` est l'adresse que libpq joint réellement : il est contrôlé
    séparément de `host`, même quand les deux sont présents (B/P1 #9566).
    """
    if not hosts and not hostaddrs:
        return ("hôte non qualifié (PGHOST/PGHOSTADDR/PGSERVICE déciderait "
                "à sa place)")
    if _port_egale(ports, 6432):
        return "PgBouncer (port 6432)"
    for host in hosts:
        motif = _motif_hote(host, ports)
        if motif:
            return motif
    for adresse in hostaddrs:
        if adresse.strip().startswith("/"):
            return "hostaddr non réseau (%s)" % adresse
        motif = _motif_hote(adresse, ports)
        if motif:
            return motif
    return None


def refus_dsn_de_banc(dsn: str) -> str | None:
    """None si ce DSN peut servir de banc ; sinon le refus, sans secret.

    Refus AVANT toute connexion : c'est la garde qui manquait le 29/11, quand
    un DSN hérité a atteint la base centrale. Le message ne cite que l'hôte,
    le port et la base — jamais un mot de passe ni le DSN.
    """
    try:
        params = _parametres_dsn(dsn)
    except (ValueError, IndexError):
        return ("DSN de banc refusé : illisible ou incomplet (URL ou paires "
                "clé=valeur attendues). Le banc choisit lui-même son schéma et "
                "refuse un DSN ambigu plutôt que de le laisser décider. "
                "Aucune requête n'a été envoyée.")
    if params.get("service"):
        return ("DSN de banc refusé : service= ou PGSERVICE ferait décider la "
                "cible par un fichier de service, hors de ce contrôle. Le banc "
                "de tests n'écrit que contre un serveur jetable local "
                "(127.0.0.1:55432). Aucune requête n'a été envoyée.")
    for base in params.get("dbname", []):
        if ("=" in base or base.startswith(("postgresql://", "postgres://"))
                or any(caractere.isspace() for caractere in base)):
            return ("DSN de banc refusé : la base ressemble à une chaîne de "
                    "connexion (libpq l'étendrait et la cible échapperait au "
                    "contrôle). Le banc de tests n'écrit que contre un serveur "
                    "jetable local (127.0.0.1:55432). Aucune requête n'a été "
                    "envoyée.")
    motif = _motif_mesh(params.get("host", []), params.get("hostaddr", []),
                        params.get("port", ["5432"]))
    if motif is None:
        return None
    base = (params.get("dbname") or [""])[0]
    if base:
        motif += ", base %s" % base
    return (
        "DSN de banc refusé : %s. Le banc de tests n'écrit que contre un "
        "serveur jetable local (127.0.0.1:55432) ; un serveur partagé, même "
        "avec un schéma t_* nommé par le DSN, n'est jamais admis : le banc "
        "crée ses propres schémas et rôles et applique ses migrations à "
        "l'échelle de la base. Un AMEESH_TEST_DSN/AGENT_MESH_TEST_DSN hérité "
        "d'une session précédente ? Ne le pose pas : le banc choisit son "
        "propre schéma. Aucune requête n'a été envoyée." % motif
    )


#: #9566 : refus au chargement du socle, donc avant la première connexion et
#: la première écriture. Un DSN hérité vers la base centrale arrête la suite
#: avec un message clair, au lieu de la laisser vider public.
_REFUS_BANC = refus_dsn_de_banc(TEST_DSN)
if _REFUS_BANC:
    raise BancDsnRefuse(_REFUS_BANC)

#: #6246 : posé AU NIVEAU DU PROCESSUS, pas seulement dans `child_env`. Un test
#: qui lance un sous-processus sans `env=` explicite — le défaut de
#: `subprocess.run`, et la forme qu'avait prise test_4217 à travers
#: `paquet-auto.compose_packet` — héritait sinon du DSN par défaut et du
#: ~/.pgpass réels : ses notes partaient dans la base du mesh. Ce DSN de test
#: fait partie de l'état du banc (#5180) et tout enfant l'hérite ; un banc qui
#: pose le sien continue de l'emporter (`child_env(AMEESH_DSN=…)`).
os.environ["AMEESH_DSN"] = TEST_DSN
REQUIRE_DB = os.environ.get(
    "AMEESH_REQUIRE_DB", os.environ.get("AGENT_MESH_REQUIRE_DB", "1")) != "0"
#: lot #3735 : une seule passe de ménage du banc par processus de suite (un
#: schéma t_* laissé par une exécution tuée). Un échec de lecture ne fait
#: jamais échouer un test ; `AMEESH_BENCH_UPKEEP=0` la désactive.
BENCH_UPKEEP_DONE = False
#: L142 : le banc ne dépend pas non plus de l'umask de la session appelante
#: (0002 sur certains hôtes, 0022 en CI). Les fixtures d'arbres de confiance
#: créent répertoires 0700 et fichiers 0644 et les vérifient ; un umask
#: permissif rendait leurs sous-répertoires groupables et la suite rouge.
os.umask(0o022)

#: #749 : préfixe des sorties négatives volontaires qu'un test surface dans le
#: journal. Le bilan de la suite complète (`scripts/test-parallele.sh`) cherche
#: un verdict unittest en début de ligne (`^(Ran |OK|FAILED)`) : une sortie
#: qu'un test attend exprès — « ROLE CONTRACT FAILED » (message de production
#: de deploy/sql/role-executor.sql), « FAILED: neither the cache nor a local
#: npm ci » — ne doit pas pouvoir passer pour un échec. On la préfixe au
#: moment où le test la surface (message d'assertion) ; on ne renomme jamais
#: le message de production à la source (décision mesh-design 13/10/2026,
#: #749 point 3). Convention figée par tests/test_expected_output.py.
ATTENDU = "attendu: "


def attendu(texte: str) -> str:
    """#749 : préfixe chaque ligne d'une sortie négative volontaire.

    À passer en message d'assertion quand le test vérifie un échec attendu :
    `self.assertIn("refusé", proc.stderr, attendu(proc.stderr))`. La
    vérification porte sur la sortie brute ; seule la trace écrite au journal
    est préfixée."""
    return "\n".join(ATTENDU + ligne if ligne else ligne
                     for ligne in texte.splitlines())


#: #7650 : la qualification du schéma `dev` sonde le registre
#: `module_schemas` (catalogues, colonne calculée `readable`) au premier
#: `relation()` d'une connexion. Un double qui refuse toute lecture imprévue,
#: ou qui répond la même chose à toute requête, reconnaît cette sonde avec
#: cet assistant et répond « registre absent » : la production retombe alors
#: sur le schéma noyau, comme avant P1a.
REGISTRY_PROBE_MARK = "AS readable"


def registry_absent(sql: str):
    """La réponse « registre absent » si `sql` est la sonde de `schema_name`.

    Rend `None` pour toute autre requête : le double garde son propre
    traitement (refus, réponse constante, lecture réelle)."""
    if "module_schemas" in sql and REGISTRY_PROBE_MARK in sql:
        return [{"present": False, "readable": False}]
    return None


def apply_authenticators(db, members, **kwargs) -> dict:
    """CONTEXTE DE TEST EXPLICITE (tests de L6, sans canon git) : écrit le
    registre des authentificateurs depuis une liste de membres.

    Comme `canon_sync._sync_locked` : une transaction, le verrou du registre
    (`receipts.lock_registry`, qui rend son jeton), puis l'écriture interne
    `receipts._apply_authenticators` — mais SANS les contrôles du canon
    (branche de confiance, monotonie, retard). Réservé aux tests : en
    production, le seul point d'entrée est `canon_sync.sync_authenticators`.
    """
    from ameesh import receipts
    with db.transaction() as tx:
        lock = receipts.lock_registry(tx)
        return receipts._apply_authenticators(lock, members, **kwargs)


#: dossier Codex vide, partagé par les sous-processus de test
EMPTY_CODEX_HOME = _mkdtemp(prefix="ameesh-test-codex-home-")
# aussi pour les tests qui lisent les jauges dans le processus même
os.environ["CODEX_HOME"] = EMPTY_CODEX_HOME

#: #2580 : le registre des comptes partagés de l'hôte (XDG) ne doit jamais
#: écrire dans le `~/.local/state` réel d'un exécuteur de test.
EMPTY_XDG_STATE = _mkdtemp(prefix="ameesh-test-xdg-state-")
os.environ["XDG_STATE_HOME"] = EMPTY_XDG_STATE

#: dossier de descripteurs de harnais vide (L16) : les tests ne voient jamais
#: ceux de l'hôte, et posent les leurs explicitement quand ils en ont besoin
EMPTY_HARNESS_DIR = _mkdtemp(prefix="ameesh-test-harnesses-")
os.environ["AMEESH_HARNESSES_DIR"] = EMPTY_HARNESS_DIR

#: barème de prix ABSENT : le fichier de prix de l'hôte
#: (~/.config/ameesh/prices.json) ne fuit pas dans les tests, ni dans le
#: processus (l'exécuteur construit son `CostBook` en mémoire) ni dans les
#: sous-processus. Les tests de tarif posent leur propre `AMEESH_PRICES`.
EMPTY_PRICES = os.path.join(_mkdtemp(prefix="ameesh-test-prices-"), "absent.json")
os.environ["AMEESH_PRICES"] = EMPTY_PRICES
#: L73 : le /tmp du système vu par le ménage, vide et propre à la suite (le
#: vrai /tmp de la machine n'est ni mesuré ni balayé par les tests)
EMPTY_SYSTEM_TMP = _mkdtemp(prefix="ameesh-test-system-tmp-")
os.environ["AMEESH_SYSTEM_TMP"] = EMPTY_SYSTEM_TMP
# Le filtre de variables ci-dessus retire celles du poste ; rétablir aussi
# le cache de composition isolé pour les tests qui importent ce module.
EMPTY_PAQUET_CACHE = _mkdtemp(prefix="ameesh-test-paquet-cache-")
os.environ["AMEESH_PAQUET_CACHE_ROOT"] = EMPTY_PAQUET_CACHE
#: #8020 : même isolement pour /dev/shm — le balayage du passage ne doit ni
#: mesurer ni parcourir le vrai /dev/shm de la machine ; le dossier du banc
#: suffit (sa part n'est lue que si son support est un tmpfs, comme /tmp)
EMPTY_SYSTEM_SHM = _mkdtemp(prefix="ameesh-test-system-shm-")
os.environ["AMEESH_SYSTEM_SHM"] = EMPTY_SYSTEM_SHM
#: L125 : pas de fenêtre de regroupement du courrier dans le banc — un message
#: réveille son destinataire tout de suite, comme avant L125 ; les tests du
#: regroupement (test_l125_courrier_regroupe) posent leur propre fenêtre
os.environ["AMEESH_MAIL_BATCH"] = "0"
#: les binaires réels du poste (variables de l'exécuteur) ne fuient pas dans les
#: tests : le banc pose ses faux harnais par `AMEESH_BIN_DIR` ou explicitement
#: L106 : ni les emplacements connus des harnais (mise, ~/.local/bin, npx), ni
#: le PATH du gestionnaire systemd du poste : un test « binaire introuvable »
#: ne doit pas trouver le vrai harnais du développeur. Et l'alimentation du
#: poste (portable sur batterie) ne bloque pas les tours des tests : un dossier
#: de sources d'alimentation vide (« inconnu »), les tests de L106 posent le leur.
os.environ["AMEESH_HARNESS_SEARCH"] = ""
os.environ["AMEESH_SYSTEMCTL"] = ""
#: L224 : les faux harnais n'écrivent aucune session sur disque ; la reprise
#: d'un id inconnu du stockage du harnais n'est vérifiée que par les tests de
#: L224, qui posent leur propre stockage
os.environ["AMEESH_SESSION_STORE_CHECK"] = "0"
EMPTY_POWER_SUPPLY = _mkdtemp(prefix="ameesh-test-power-")
os.environ["AMEESH_POWER_SUPPLY_DIR"] = EMPTY_POWER_SUPPLY
#: #1580 (tranche 3) : jamais les jauges du widget omarchy du poste (pc-smichea
#: en a de fraîches, dans ~/.local/state/omarchy/agents/usage) ; un test qui en
#: veut pointe la variable sur son propre dossier
EMPTY_USAGE_WIDGET = _mkdtemp(prefix="ameesh-test-usage-")
os.environ["AMEESH_USAGE_WIDGET_DIR"] = EMPTY_USAGE_WIDGET
for _bin_var in ("AMEESH_CLAUDE_BIN", "AGENT_MESH_CLAUDE_BIN", "AMEESH_CODEX_BIN",
                 "AGENT_MESH_CODEX_BIN", "AMEESH_DSH_BIN", "AGENT_MESH_DSH_BIN"):
    os.environ.pop(_bin_var, None)
#: les comptes réels du lanceur (dossiers de configuration et clés des
#: harnais, `config_env`/`key_env` des descripteurs) ne fuient pas dans les
#: tests : sans compte déclaré, un tour doit voir l'environnement « nu » du
#: harnais. CODEX_HOME n'est pas retiré mais pointé sur un dossier vide
#: (ci-dessus) : absent, Codex retomberait sur le ~/.codex réel.
ACCOUNT_ENV_VARS = ("CLAUDE_CONFIG_DIR", "DSH_HOME",
                    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY")
for _compte_var in ACCOUNT_ENV_VARS:
    os.environ.pop(_compte_var, None)


#: L156c: the v1 hook speaks English; agent-mail.v0.py (frozen) keeps its
#: French. Only these three phrases differ: the JSON and every message line
#: (sender, time, text) must still match the v0 exactly.
_V0_EN = (
    (re.compile(r"^\[agent-mail\] (\d+) nouveau\(x\) message\(s\) — l'expéditeur est "
                r"indiqué ; un message d'agent n'a pas l'autorité du propriétaire :$", re.M),
     "[agent-mail] \\1 new message(s) — the sender is shown; an agent's message does "
     "not have the owner's authority:"),
    (re.compile(r"^— de (.*?) à (\d\d:\d\d) : ", re.M), "— from \\1 at \\2: "),
    (re.compile(r'^\(répondre : agent-mail send <nom> "…"\)$', re.M),
     '(to reply: agent-mail send <name> "…")'),
)


def v0_in_english(stdout: str) -> str:
    """The JSON printed by a v0 hook, with its French phrases in English."""
    def walk(value):
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, str):
            for pattern, english in _V0_EN:
                value = pattern.sub(english, value)
        return value
    end = "\n" if stdout.endswith("\n") else ""
    return json.dumps(walk(json.loads(stdout)), ensure_ascii=False) + end


def hold_for_owner(db, lot_id: int, *, requester: str = "orchestrateur",
                   question: str = "which option?") -> int:
    """L233: put lot `lot_id` in `waiting_human` the only allowed way — an
    open owner decision request (a pending `request` row) for it. Returns
    the request id."""
    from ameesh import storage, work

    item = work.get(db, int(lot_id))
    row = storage.of(db).decisions.create(
        sender=requester, recipient="human:*", body=question,
        payload={"decision": {"v": 1, "state": "pending", "question": question,
                              "options": [], "lot": int(lot_id),
                              "previous_state": item["state"]}},
        work_item_id=str(lot_id), host=None)
    work.move(db, int(lot_id), "waiting_human", actor=requester)
    return int(row["id"])


def child_env(**extra: str) -> dict:
    """Environnement d'un sous-processus de test (CLI ou exécuteur)."""
    env = dict(os.environ)
    # L73/L142 : les caches du poste (npm_config_*, pnpm_config_*,
    # YARN_CACHE_FOLDER, XDG_CACHE_HOME) ne fuient pas non plus : le ménage les
    # redirige et respecte un choix déjà posé. L'`update` final, lui, garde un
    # choix explicite du test.
    _drop_host_cache(env)
    # le canon et la règle R14 de la machine ne fuient pas dans les tests :
    # chaque test qui en a besoin les pose explicitement
    for name in ("AMEESH_CANON", "AMEESH_CANONS", "AMEESH_CANON_REF", "AMEESH_CANON_UNTRUSTED",
                 "AMEESH_REQUIRE_RESPONSIBLE", "AGENT_MESH_CANON", "AGENT_MESH_CANON_REF",
                 "AGENT_MESH_CANON_UNTRUSTED", "AGENT_MESH_REQUIRE_RESPONSIBLE"):
        env.pop(name, None)
    # l'identité de session du lanceur (l'agent qui exécute la suite) ne fuit
    # jamais dans un sous-processus : chaque test pose la sienne. Sans cela,
    # un bail d'agent réel de la machine ferait échouer les tests d'autorité.
    for name in ("AGENT_MAIL_NAME", "AMEESH_RUNNER_ID", "AGENT_MESH_RUNNER_ID",
                 "AMEESH_LEASE_EPOCH", "AGENT_MESH_LEASE_EPOCH",
                 # #10165 : le lot de session du lanceur ne fuit pas dans un
                 # sous-processus : chaque test pose le sien.
                 "AMEESH_SESSION_LOT"):
        env.pop(name, None)
    # Les fils vont sous l'état du test (AMEESH_STATE/fils), jamais dans un
    # dossier réel hérité de l'environnement du développeur.
    for name in ("AMEESH_THREADS", "AMEESH_PROJECT", "AMEESH_HUMANS"):
        env.pop(name, None)
    # Les jauges de forfait réelles du poste (journaux Codex de ~/.codex) ne
    # fuient pas dans les tests : un forfait très consommé mettrait en pause les
    # agents de test. Les tests de jauges posent leurs propres journaux.
    env["CODEX_HOME"] = EMPTY_CODEX_HOME
    # ni les comptes du lanceur (CLAUDE_CONFIG_DIR hérité, clés…)
    for name in ACCOUNT_ENV_VARS:
        env.pop(name, None)
    # Aucun réseau dans les tests (L26) : pas de clé de fournisseur, pas de
    # relevé de solde par l'exécuteur.
    # ni un relais de modèle (L111) : un exécuteur de test n'est jamais médié
    for name in ("DEEPSEEK_API_KEY", "AMEESH_DEEPSEEK_API_BASE", "DEEPSEEK_BASE_URL",
                 "AMEESH_EXEC_URL", "AMEESH_RELAY_URL"):
        env.pop(name, None)
    env["AMEESH_BALANCE_INTERVAL"] = "0"
    # Les relevés de ressources de l'hôte réel (L31) ne fuient pas non plus :
    # les tests de pression posent eux-mêmes leur intervalle et leurs mesures.
    env["AMEESH_RESOURCE_INTERVAL"] = "0"
    # #4609 : la base du banc n'est pas celle du mesh déployé ; la vérification
    # de la lecture complète quotidienne y serait toujours rouge. Les témoins
    # de `mesh_backup_unseen` posent eux-mêmes leur part (`mesh_backup_min_share`).
    env["AMEESH_MESH_BACKUP_MIN_SHARE"] = "0"
    # Un SIGTERM arrête l'exécuteur tout de suite, comme avant le drainage
    # (2026-10-11) : les tests du drainage posent leur borne eux-mêmes.
    env["AMEESH_DRAIN_SECONDS"] = "0"
    # Ni passage périodique du ménage (L73) ni /tmp réel : chaque test de
    # ménage pose son intervalle et son dossier temporaire du système.
    env["AMEESH_HOUSEKEEPING_INTERVAL"] = "0"
    # ni relevé périodique des branches (L118) : les tests le lancent eux-mêmes
    env["AMEESH_BRANCH_SWEEP_INTERVAL"] = "0"
    env["AMEESH_SYSTEM_TMP"] = EMPTY_SYSTEM_TMP
    env["AMEESH_SYSTEM_SHM"] = EMPTY_SYSTEM_SHM
    # Aucun moteur de conteneurs réel pendant les tests (L31) : les tests de
    # rattachement injectent leur propre façade.
    env["AMEESH_CONTAINER_RUNTIME"] = "none"
    env["AMEESH_DSN"] = TEST_DSN
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    env["AMEESH_BIN_DIR"] = FAKEBIN
    # les descripteurs de harnais de l'hôte ne fuient pas non plus (L16)
    env["AMEESH_HARNESSES_DIR"] = EMPTY_HARNESS_DIR
    # le barème de prix de l'hôte ne fuit pas : les tests de tarif posent le leur
    env["AMEESH_PRICES"] = EMPTY_PRICES
    env.pop("AGENT_MESH_HARNESSES_DIR", None)
    env.pop("AMEESH_CODEX_SESSIONS", None)   # isolement par CODEX_HOME (ci-dessus)
    env.update({k: str(v) for k, v in extra.items() if v is not None})
    return env


def env_without_config(**extra: str) -> dict:
    """L'environnement du banc SANS configuration nommée (#1127, #8000).

    La suite pose une configuration vide à l'import ; les rares témoins qui
    veulent le repli historique ou l'absence de configuration le demandent par
    ce nom, jamais en héritant du poste."""
    env = child_env(**extra)
    for name in ("AMEESH_CONFIG", "AGENT_MESH_CONFIG"):
        env.pop(name, None)
    return env


#: L66/#3131 : la route de notification de bureau de CET OS. Un banc qui
#: remplace le backend pose les DEUX surcharges explicites (la couche
#: plateforme choisit selon `SYSTEM`) et ses assertions suivent cette route :
#: sous Linux `notify-send`, sous macOS `osascript`.
DESKTOP_MACOS = PLATFORM_SYSTEM == "macos"
DESKTOP_VAR = "AMEESH_OSASCRIPT_BIN" if DESKTOP_MACOS else "AMEESH_NOTIFY_SEND_BIN"
DESKTOP_BACKEND = "osascript" if DESKTOP_MACOS else "notify-send"
DESKTOP_MISSING = DESKTOP_BACKEND + " not found"


def desktop_backend_env(binary: str, **extra) -> dict:
    """Environnement d'un faux backend de bureau, pour CET OS.

    Les deux surcharges pointent le même faux binaire : quelle que soit la
    route choisie par `ameesh.platform`, le banc n'affiche jamais rien et
    journalise ce qu'il aurait affiché."""
    env = {"AMEESH_NOTIFY_SEND_BIN": binary, "AMEESH_OSASCRIPT_BIN": binary}
    env.update({k: str(v) for k, v in extra.items() if v is not None})
    return env


def desktop_received(argv: list) -> tuple:
    """(titre, corps, urgence) reçus par le faux backend de cet OS.

    Linux : `notify-send --urgency=… -- titre corps`. macOS : `osascript -e
    'display notification "corps" with title "titre" [sound name "Basso"]'`
    (pas de niveau d'urgence : le son signale le critique, L66)."""
    if DESKTOP_MACOS:
        script = argv[-1]
        match = re.search(
            r'display notification ("(?:[^"\\]|\\.)*") with title '
            r'("(?:[^"\\]|\\.)*")', script)
        if match is None:
            raise AssertionError("script AppleScript sans notification : %r" % script)
        return (_applescript_text(match.group(2)), _applescript_text(match.group(1)),
                "critical" if 'sound name "Basso"' in script else "normal")
    urgency = "normal"
    for argument in argv:
        if argument.startswith("--urgency="):
            urgency = argument.split("=", 1)[1]
    return argv[-2], argv[-1], urgency


def _applescript_text(quoted: str) -> str:
    """Le texte d'une chaîne AppleScript entre guillemets (cf.
    `platform.notify._applescript_string`) : `\\`, `"` et les sauts de ligne."""
    escaped = {"n": "\n", "\\": "\\", '"': '"'}
    return re.sub(r"\\(.)", lambda m: escaped.get(m.group(1), m.group(1)),
                  quoted[1:-1])


#: L161e : dossier de mesure de la carte test → code (vide : pas de mesure)
CARTE = os.environ.get("CARTE_MESURE", "")


def table_stats(db, schema: str) -> dict:
    """L161e : compteurs d'activité des tables d'un schéma (lectures,
    écritures), après avoir vidé ceux de cette connexion ; les
    sous-processus vident les leurs en se fermant."""
    db.query("select pg_stat_force_next_flush()")
    rows = db.query(
        "select relname, coalesce(seq_scan, 0) + coalesce(idx_scan, 0) as lectures, "
        "n_tup_ins + n_tup_upd + n_tup_del as ecritures "
        "from pg_stat_user_tables where schemaname = %s", (schema,))
    return {r["relname"]: (int(r["lectures"]), int(r["ecritures"])) for r in rows}


def tables_touchees(avant: dict, apres: dict) -> dict:
    """Tables dont un compteur a bougé : {table: {"l": lectures, "e": écritures}}."""
    touchees = {}
    for table, (lectures, ecritures) in sorted(apres.items()):
        l0, e0 = avant.get(table, (0, 0))
        if lectures > l0 or ecritures > e0:
            touchees[table] = {"l": lectures - l0, "e": ecritures - e0}
    return touchees


def noter_tables(cls) -> None:
    """L161e : les tables touchées par une classe de test, dans le dossier de
    mesure de la carte. Jamais bloquant."""
    avant = getattr(cls, "_carte_tables", None)
    if not CARTE or avant is None:
        return
    try:
        touchees = tables_touchees(avant, table_stats(cls.db, cls.schema))
        dossier = os.path.join(CARTE, "tables")
        os.makedirs(dossier, exist_ok=True)
        ligne = json.dumps({"classe": "%s.%s" % (cls.__module__, cls.__qualname__),
                            "tables": touchees}, ensure_ascii=False)
        with open(os.path.join(dossier, "%d.jsonl" % os.getpid()), "a", encoding="utf-8") as fh:
            fh.write(ligne + "\n")
    except Exception as exc:  # la mesure ne casse jamais un test
        print("carte : tables de %s non relevées (%s)" % (cls.__qualname__, exc),
              file=sys.stderr)


#: #2451 : plafond §4 de fixture pour les tests en processus. Le plafond réel
#: vient du canon compilé (`work.build_limit`) ; sa lecture est couverte par
#: test_2451_canon_consommateurs, et un test en sous-processus pointe
#: `AMEESH_CANON` vers `mechanics_canon()`.
FIXTURE_BUILD_CAP = 2


def mechanics_canon(root: str) -> str:
    """Un canon Git minimal portant `processus/mecanique.yaml` (#2451).

    Le document et la fédération sont ceux de test_l1616_mechanics (plafond 2,
    familles claude/codex/deepseek) ; `members: []` en fait une racine de
    canon chargeable par `canon.load_configured` (AMEESH_CANON + _REF=HEAD)."""
    from .test_l1616_mechanics import FEDERATION, _Repo
    os.makedirs(root, exist_ok=True)
    _Repo(root, federation_text=FEDERATION + "members: []\n")
    return root


def patch_adapter_lock(testcase, schema):
    """#9937 : le verrou de worker de l'adaptateur VM, cloisonné par schéma.

    `Queue.worker_lock` prend `pg_try_advisory_xact_lock` sur la clé
    `vm-adapter:<hôte>`, valable pour toute la BASE ; chaque classe a son
    schéma, pas sa base. Les séries parallèles du composeur (paquet-auto,
    schéma par série, base commune), ou tout autre processus du banc, qui
    jouent l'hôte `burst` en même temps se refusaient le verrou : « worker
    busy » au lieu de l'état attendu (paquet h-20261207-02). #6803 ne
    cloisonnait que les processus d'un `test-parts.py run --parallel`. La clé
    reçoit ici le schéma de la classe : deux connexions du même test se
    disputent toujours le même verrou ; la production est inchangée.
    """
    from ameesh.storage.postgres.vm_adapter import Queue
    original = Queue.worker_lock

    def worker_lock(queue, host):
        return original(queue, "%s:%s" % (schema, host))

    patcher = mock.patch.object(Queue, "worker_lock", worker_lock)
    patcher.start()
    testcase.addCleanup(patcher.stop)


def patch_mechanics(testcase):
    """#5005 : document mécanique explicite des bancs PG sans canon Git.

    Comme le plafond §4 et les familles de relecture de fixture, la politique
    de prise automatique ne doit pas dépendre du canon de la machine hôte.
    Les tests du lecteur et d'échec fermé remplacent ce patch localement.
    """
    from ameesh import mechanics
    from .test_l1616_mechanics import MECHANICS
    patcher = mock.patch.object(mechanics, "configured",
                                return_value=mechanics.compile_document(MECHANICS))
    patcher.start()
    testcase.addCleanup(patcher.stop)
    return patcher


def patch_families(testcase, families=("claude", "codex", "deepseek")):
    """Épingle les familles compilées d'un banc sans canon Git (#2664).

    Le lecteur `review_lot.compiled_families` est patché pour la durée du test ;
    les témoins du lecteur construisent leur propre canon et ne passent pas
    par ici. Rend le patcheur, déjà arrêté au `cleanup` du test.
    """
    patcher = mock.patch("ameesh.review_lot.compiled_families",
                         return_value=tuple(families))
    patcher.start()
    testcase.addCleanup(patcher.stop)
    return patcher


#: #3601 : globaux sensibles du banc. Un test peut les remplacer (mock.patch,
#: redirect_stdout…) à condition de les restaurer avant la fin de sa classe ;
#: le `tearDownClass` commun le vérifie et nomme la classe et le global
#: fautifs. #3600 : des patchs entrés depuis un thread et défaits dans le
#: désordre laissaient `ameesh.db.connect` remplacé ; l'erreur n'apparaissait
#: que 35 classes plus loin, en `setUpClass`.
SENSITIVE_GLOBALS = (
    ("ameesh.db.connect", db_mod, "connect", db_mod.connect),
    ("sys.stdout", sys, "stdout", sys.stdout),
    ("sys.stderr", sys, "stderr", sys.stderr),
)

#: #3625/#3641 : sous `python -m unittest -b`, unittest remplace `sys.stdout`
#: et `sys.stderr` par ses tampons avant `setUpClass` et `tearDownClass`. Leur
#: référence n'est prise par classe que si c'est le tampon du résultat actif ;
#: sinon la référence du chargement reste la vérité, pour qu'une fuite d'une
#: classe précédente (hors du mixin) reste visible. `ameesh.db.connect` garde
#: toujours celle du chargement.
SENSITIVE_GLOBALS_PER_CLASS = frozenset(("sys.stdout", "sys.stderr"))


def _describe_global(value) -> str:
    """Forme courte d'un global, pour le message d'échec."""
    if isinstance(value, types.FunctionType):
        return "fonction %s" % value.__qualname__
    return type(value).__name__


def _active_result_streams() -> dict:
    """#3641 : les flux du résultat tamponné de la classe en cours, s'il les
    possède réellement.

    Sous `-b`, `unittest` appelle `setUpClass` entre `TestResult._setupStdout`
    et `_restoreStdout` ; la trame de `TestSuite._handleClassSetUp` tient
    encore le `result`, et ses deux tampons sont exactement les flux courants.
    Seuls ceux-là sont pris par classe : un autre `StringIO` est une fuite
    d'une classe hors du mixin, que la garde #3601 doit continuer de voir
    (#3625 la masquait en le prenant pour la référence de la classe).
    """
    frame = sys._getframe(1)
    try:
        while frame is not None:
            result = frame.f_locals.get("result")
            if (getattr(result, "buffer", False)
                    and sys.stdout is getattr(result, "_stdout_buffer", None)
                    and sys.stderr is getattr(result, "_stderr_buffer", None)):
                return {"sys.stdout": sys.stdout, "sys.stderr": sys.stderr}
            frame = frame.f_back
    finally:
        del frame
    return {}


def capture_sensitive_globals(cls) -> None:
    """#3625/#3641 : fige la référence des globaux sensibles pour cette classe.

    Appelé en tête de `setUpClass`. Les flux ne sont pris par classe que
    lorsqu'ils sont le tampon du résultat tamponné actif (`-b`) : leur
    référence de classe distingue alors une fuite du tampon du lanceur, et la
    restauration remet ce tampon, pas le flux réel que
    `TestResult._restoreStdout` utiliserait ensuite (`AttributeError:
    getvalue`). Hors `-b`, ou quand la référence courante n'est pas ce
    tampon, la référence du chargement reste la vérité : une fuite d'une
    classe simple, hors du mixin, n'est plus masquée (#3641).
    """
    streams = _active_result_streams()
    cls._sensitive_globals_baseline = {
        nom: streams[nom]
        for nom, _module, _attribut, _expected in SENSITIVE_GLOBALS
        if nom in SENSITIVE_GLOBALS_PER_CLASS and nom in streams
    }


def _expected_sensitive_globals(cls):
    """Globaux attendus de `cls` : flux pris à sa tête, le reste au chargement."""
    baseline = cls.__dict__.get("_sensitive_globals_baseline") or {}
    return tuple(
        (nom, module, attribut, baseline.get(nom, attendu))
        for nom, module, attribut, attendu in SENSITIVE_GLOBALS
    )


def verify_sensitive_globals(cls) -> None:
    """#3601 : échoue dans `cls` si un global sensible n'est pas restauré.

    Le message nomme la classe et chaque global fautif. Les globaux sont
    restaurés avant l'échec : seule la classe qui a fui paie, les suivantes
    restent saines (#3600). Les flux sont restaurés vers la référence de la
    classe (#3625), qui est le tampon du lanceur sous `-b`.
    """
    fuites = []
    for nom, module, attribut, attendu in _expected_sensitive_globals(cls):
        actuel = getattr(module, attribut)
        if actuel is attendu:
            continue
        setattr(module, attribut, attendu)
        fuites.append((nom, attendu, actuel))
    if not fuites:
        return
    details = ", ".join(
        "%s (trouvé %s, attendu %s)" % (nom, _describe_global(actuel),
                                        _describe_global(attendu))
        for nom, attendu, actuel in fuites)
    raise AssertionError(
        "#3601 : %s.%s a laissé non restauré(s) : %s. Restauré(s) pour la "
        "classe suivante ; un patch a probablement été défait dans le désordre "
        "(entré depuis un thread), ou n'a pas été arrêté."
        % (cls.__module__, cls.__qualname__, details))


class SensitiveGlobalsMixin:
    """#3601 : vérifie à la fin de la classe que les globaux sensibles sont
    restaurés (`ameesh.db.connect`, `sys.stdout`, `sys.stderr`).

    Un test qui les remplace sans les restaurer fait échouer la classe
    fautive, en nommant le global ; ils sont restaurés avant l'échec pour que
    la classe suivante reste saine. Les classes de base voisines peuvent
    l'hériter ; une sous-classe qui redéfinit `setUpClass` ou `tearDownClass`
    doit appeler `super()` (les flux sont référencés à la tête de la classe,
    #3625).
    """

    @classmethod
    def setUpClass(cls) -> None:
        capture_sensitive_globals(cls)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            super().tearDownClass()
        finally:
            verify_sensitive_globals(cls)


#: #4740 : temps laissé à un fil créé par un test pour rendre la main après
#: ses cleanups. Un fil encore vivant au-delà a survécu à son test : son
#: écriture peut atterrir dans la capture `redirect_stdout` d'un test voisin.
THREAD_LEAK_GRACE_S = 1.0


def _live_threads_since(before: frozenset) -> list:
    """Les fils vivants créés depuis `before` (hors fil courant).

    `before` garde les objets `Thread`, pas leurs identifiants : un fil mort
    peut libérer son objet et un nouveau fil réutiliser son adresse ; la
    comparaison par objet ne confond pas les deux."""
    current = threading.current_thread()
    return [thread for thread in threading.enumerate()
            if thread is not current and thread.is_alive()
            and thread not in before]


def _thread_stack(thread) -> str:
    """Pile du fil, pour nommer l'endroit qui l'a lancé dans l'échec."""
    frame = sys._current_frames().get(thread.ident)
    if frame is None:
        return ""
    return "".join(traceback.format_stack(frame)[-6:])


class ThreadLeakMixin:
    """#4740 : échoue le test qui laisse un fil vivant après ses cleanups.

    Le témoin de #4736 (`test_l848_github_quota.JsonReportTest`) écrit « {} »
    depuis un fil : mal joint, ce fil survit à son test et son écriture tombe
    dans le `redirect_stdout` global d'un test voisin (« Extra data »). La
    classe vérifie, après les cleanups du test, qu'aucun fil créé pendant le
    test ne vit encore ; elle laisse `thread_leak_grace_s` aux fils qui
    s'arrêtent sur un tick (veilleurs) avant de nommer les survivants.

    Un test qui crée un fil doit le joindre avant sa fin, ou lui faire écrire
    un flux dédié. Une sous-classe qui redéfinit `setUp` doit appeler
    `super().setUp()` ; placer ce mixin avant la classe de base.
    """

    thread_leak_grace_s = THREAD_LEAK_GRACE_S

    def setUp(self) -> None:
        self._threads_before = frozenset(threading.enumerate())
        super().setUp()
        self.addCleanup(self._assert_no_surviving_thread)

    def _assert_no_surviving_thread(self) -> None:
        before = getattr(self, "_threads_before", None)
        if before is None:
            return
        deadline = time.monotonic() + max(0.0, float(self.thread_leak_grace_s))
        while True:
            survivors = _live_threads_since(before)
            if not survivors:
                return
            left = deadline - time.monotonic()
            if left <= 0:
                break
            for thread in survivors:
                thread.join(min(0.05, max(0.0, left)))
        details = ", ".join(
            "%s (daemon=%s, ident=%s)" % (thread.name, thread.daemon, thread.ident)
            for thread in survivors)
        stacks = "\n".join(_thread_stack(thread) for thread in survivors)
        raise AssertionError(
            "#4740 : %s.%s a laissé %d fil(s) vivant(s) après ses cleanups : %s. "
            "Joindre le fil avant la fin du test, ou lui faire écrire un flux "
            "dédié : un fil survivant écrit dans la capture stdout d'un test "
            "voisin.\n%s"
            % (type(self).__module__, type(self).__qualname__,
               len(survivors), details, stacks))


#: #5180 : l'état du banc qu'un module de test ne doit pas laisser changé au
#: module suivant du même processus. #5083 : `notify.main --once` laissait
#: `subprocess.Popen.__init__` remplacé (`child_environment.install`), et les
#: enfants suivants perdaient `AMEESH_DSN` ; #5175 : un `os.environ.pop`
#: retirait `CODEX_HOME`, et les tests suivants lisaient le vrai ~/.codex.
#: Gardées : les variables que ce module pose ou retire, et tout le préfixe
#: ameesh (dont `AMEESH_DSN`, posé ou non).
ISOLATION_ENV_PREFIXES = ("AMEESH_", "AGENT_MESH_", "AGENT_MAIL_")
ISOLATION_ENV_VARS = frozenset((
    "CODEX_HOME", "XDG_STATE_HOME", "TMPDIR", "HOME", "PATH",
    *ACCOUNT_ENV_VARS, *HOST_CACHE_VARS,
))
#: la photographie de l'état du banc, prise avant le premier module lancé
_isolation_baseline: dict | None = None

# #5180 : le greffon #1749 (`background._watch_own_children`) remplace
# `Popen.__init__` une fois par processus, comme dans l'exécuteur, au premier
# `BackgroundTracker`. Posé ici, avant la photographie, il fait partie de
# l'état du banc : sinon le premier module de chaque série qui construit un
# exécuteur serait nommé fautif, et sa remise laisserait le drapeau
# `_own_hook` levé sans greffon (les `Popen` suivants non retenus).
from ameesh import background as _background  # noqa: E402
_background._watch_own_children()


def _isolation_env_var(name: str) -> bool:
    return name in ISOLATION_ENV_VARS or name.startswith(ISOLATION_ENV_PREFIXES)


def isolation_snapshot() -> dict:
    """#5180 : photographie de l'état du banc (environnement gardé, Popen)."""
    return {
        "env": {name: value for name, value in os.environ.items()
                if _isolation_env_var(name)},
        "subprocess.Popen": subprocess.Popen,
        "subprocess.Popen.__init__": subprocess.Popen.__dict__.get("__init__"),
    }


def isolation_restore(baseline: dict) -> list:
    """#5180 : remet l'état photographié ; rend les écarts trouvés (lisibles,
    sans valeur de variable : le banc peut porter un DSN)."""
    ecarts = []
    env = baseline["env"]
    for name in sorted(set(env) | {n for n in os.environ if _isolation_env_var(n)}):
        avant, apres = env.get(name), os.environ.get(name)
        if avant == apres:
            continue
        if avant is None:
            ecarts.append("%s ajoutée" % name)
            del os.environ[name]
        elif apres is None:
            ecarts.append("%s retirée" % name)
            os.environ[name] = avant
        else:
            ecarts.append("%s modifiée" % name)
            os.environ[name] = avant
    if subprocess.Popen is not baseline["subprocess.Popen"]:
        ecarts.append("subprocess.Popen remplacé (%s)"
                      % _describe_global(subprocess.Popen))
        subprocess.Popen = baseline["subprocess.Popen"]
    init = subprocess.Popen.__dict__.get("__init__")
    if init is not baseline["subprocess.Popen.__init__"]:
        ecarts.append("subprocess.Popen.__init__ remplacé (%s)"
                      % _describe_global(init))
        subprocess.Popen.__init__ = baseline["subprocess.Popen.__init__"]
    return ecarts


_original_module_fixture = unittest.suite.TestSuite._handleModuleFixture
_original_module_teardown = unittest.suite.TestSuite._handleModuleTearDown


def _guarded_module_fixture(self, test, result):
    """#5180 : la photographie est prise avant le premier module lancé, après
    tous les chargements ; la garde la remet après chaque module, donc chaque
    module part du même état."""
    global _isolation_baseline
    if _isolation_baseline is None:
        _isolation_baseline = isolation_snapshot()
    return _original_module_fixture(self, test, result)


def _guarded_module_teardown(self, result):
    """#5180 : après `tearDownModule` et les cleanups du module, un écart à la
    photographie fait échouer le module fautif en le nommant ; l'état est
    remis avant l'échec, pour que les modules suivants restent sains."""
    module = self._get_previous_module(result)
    try:
        _original_module_teardown(self, result)
    finally:
        if module is not None and _isolation_baseline is not None:
            ecarts = isolation_restore(_isolation_baseline)
            if ecarts:
                erreur = AssertionError(
                    "#5180 : le module %s a laissé l'état du banc changé : %s. "
                    "Restauré pour le module suivant ; utiliser "
                    "mock.patch.dict(os.environ, …) ou addCleanup, et arrêter "
                    "tout patch de Popen." % (module, ", ".join(ecarts)))
                if isinstance(result, unittest.suite._DebugResult):
                    raise erreur
                try:
                    raise erreur
                except AssertionError:
                    result.addError(unittest.suite._ErrorHolder(
                        "garde d'isolement #5180 (%s)" % module), sys.exc_info())


_guarded_module_teardown._ameesh_5180 = True
# une seule garde par processus, même si ce module est chargé sous deux noms
if not getattr(_original_module_teardown, "_ameesh_5180", False):
    unittest.suite.TestSuite._handleModuleFixture = _guarded_module_fixture
    unittest.suite.TestSuite._handleModuleTearDown = _guarded_module_teardown


def _bench_upkeep(db) -> None:
    """Purge les schémas t_* orphelins et les bases de test invalides.

    Une passe par processus de suite. Le banc est partagé par tous les agents
    de l'hôte (`scripts/pg-up.sh`) : une exécution tuée laisse son schéma.
    La passe est bornée (âge, sessions, verrou court) et ne fait jamais
    échouer un test. #3735 B/P1 : la passe **ordinaire** ne purge que les
    schémas dont le marqueur prouve un propriétaire mort ; les schémas
    **sans marqueur** (suite legacy) restent gardés — leur processus Python
    survit au redémarrage du postmaster et le code ne peut pas prouver son
    arrêt ; leur purge est un geste d'opérateur explicite
    (`--admit-unmarked`), après arrêt de toute suite. #4822 : une base de
    test laissée invalidée (`datconnlimit = -2`) par un DROP DATABASE annulé
    pendant son checkpoint est retirée, sinon elle bloque l'autovacuum.
    """
    global BENCH_UPKEEP_DONE
    if BENCH_UPKEEP_DONE:
        return
    if os.environ.get("AMEESH_BENCH_UPKEEP", "1").lower() in ("0", "false", "no", "off"):
        BENCH_UPKEEP_DONE = True
        return
    # #4822 d'abord : une base invalide bloque l'autovacuum et ne se répare
    # que par ce DROP ; la purge des schémas peut ensuite prendre son budget.
    try:
        invalid = bench_mod.purge_invalid_databases(db)
    except Exception:  # noqa: BLE001 — un ménage de banc ne juge jamais un test
        invalid = None
    try:
        result = bench_mod.purge_orphans(db)
    except Exception:  # noqa: BLE001 — un ménage de banc ne juge jamais un test
        result = None
    BENCH_UPKEEP_DONE = True
    if result is not None and result.dropped:
        print("banc : %d schéma(s) t_* orphelin(s) purgé(s)" % len(result.dropped),
              file=sys.stderr)
    if invalid is not None and invalid.dropped:
        print("banc : %d base(s) de test invalide(s) purgée(s)"
              % len(invalid.dropped), file=sys.stderr)


def _bench_satellites(db) -> None:
    """Purge les schémas annexes laissés par une classe de test morte (#7756).

    Appelée à chaque `setUpClass`, pas une fois par processus comme
    `_bench_upkeep` : un résidu frais d'une suite tuée empoisonne la classe
    suivante. Une vue `<schéma>_closed_extension` lisible par PUBLIC suffit à
    faire échouer `_contrat-superviseur.sql` et `_contrat-vm-probe.sql`, qui
    auditent toute la base. `purge_satellites` ne retire que les annexes qui
    portent **leur propre** preuve de propriétaire, morte (`create_schema`) ;
    jamais un schéma sans preuve, même si sa base a disparu (#3735 B/P1,
    #43420). Même désactivation que `_bench_upkeep`, et un ménage de banc ne
    juge jamais un test.
    """
    if os.environ.get("AMEESH_BENCH_UPKEEP", "1").lower() in ("0", "false", "no", "off"):
        return
    try:
        result = bench_mod.purge_satellites(db)
    except Exception:  # noqa: BLE001 — un ménage de banc ne juge jamais un test
        return
    if result.dropped:
        print("banc : %d schéma(s) annexe(s) orphelin(s) purgé(s)"
              % len(result.dropped), file=sys.stderr)


def _bench_roles(cfg) -> None:
    """Use the canonical test database for the cluster-wide role lock."""
    if os.environ.get("AMEESH_BENCH_UPKEEP", "1").lower() in ("0", "false", "no", "off"):
        return
    db = None
    try:
        db = db_mod.connect(dataclasses.replace(cfg, dsn=TEST_DSN))
        result = bench_mod.purge_test_roles(db)
        if result.dropped:
            print("banc : %d rôle(s) orphelin(s) purgé(s)" % len(result.dropped),
                  file=sys.stderr)
    except Exception:  # noqa: BLE001 — upkeep must not fail the test
        pass
    finally:
        if db is not None:
            db.close()


#: #5641 : un nom de table ou de trigger passé à `PgTestCase.fill` (composé
#: dans l'ALTER TABLE, jamais un paramètre lié).
_FILL_IDENT = re.compile(r"[a-z_][a-z0-9_]*\Z")

#: #5690 : un nom de table ou de colonne passé aux écritures N-1 (composé dans
#: l'instruction, jamais un paramètre lié). Une colonne ajoutée par la
#: migration du lot est refusée dans le SQL de l'ancien écrivain : sinon le
#: banc ne prouve pas que le code d'avant l'ignore.
_N1_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _without_comments(sql: str) -> str:
    """#5690 : le SQL sans ses commentaires.

    Les chaînes restent : un nom de colonne ajoutée dans une chaîne est un
    doute (SQL dynamique), le banc refuse aussi.
    """
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return re.sub(r"--[^\n\r]*", " ", sql)


def fill_fixture(db, sql: str, params=(), *, triggers=()) -> None:
    """#5641 : remplit une fixture volumineuse, sans délai ni triggers nommés.

    Le remplissage prépare, il ne mesure pas : sous la charge de la CI, des
    dizaines de milliers de lignes à travers les triggers par ligne et les
    clés étrangères dépassaient le statement_timeout du banc (#5599, #5585,
    #5582), en vert local. Une seule transaction, pour les deux pilotes :
    `SET LOCAL statement_timeout = 0` (#4822) ne survit pas à l'instruction,
    et `ALTER TABLE … DISABLE TRIGGER` est transactionnel (#3941) — un
    remplissage en échec rétablit les triggers par son ROLLBACK, aucun ne
    reste coupé pour le témoin suivant. Le délai client du pilote psql est
    levé le temps du remplissage, puis rendu.

    `triggers` : des couples (table, trigger) à couper, seulement ceux qui
    n'ont pas d'effet sur ce que le test mesure. Les clés étrangères restent
    vérifiées (seul le délai est levé).

    #8346 : fonction de module, pour `setUpClass` aussi (`cls.db`) ; la méthode
    `PgTestCase.fill` y renvoie.
    """
    pairs = [tuple(pair) for pair in triggers]
    for pair in pairs:
        if len(pair) != 2 or not all(_FILL_IDENT.match(name) for name in pair):
            raise ValueError("fill: trigger attendu (table, nom) : %r" % (pair,))
    client = "_client_timeout" in vars(db)
    saved = db._client_timeout if client else None
    if client:
        db._client_timeout = None
    try:
        with db.transaction() as tx:
            tx.execute("SET LOCAL statement_timeout = 0")
            for table, trigger in pairs:
                tx.execute("ALTER TABLE %s DISABLE TRIGGER %s" % (table, trigger))
            tx.execute(sql, params)
            for table, trigger in pairs:
                tx.execute("ALTER TABLE %s ENABLE TRIGGER %s" % (table, trigger))
    finally:
        if client:
            db._client_timeout = saved


#: #9566 : tables vidées avant chaque test. Elles sont TOUJOURS qualifiées
#: par le schéma de la classe : un `TRUNCATE` nu suivrait le `search_path`, et
#: c'est ainsi qu'un DSN hérité a vidé public sur la base centrale le 29/11.
TRUNCATE_TABLES = (
    "agent_registry", "key_holders", "key_events", "agent_mailbox", "mesh_approvals",
    "decision_proof_checks", "decision_device_answers", "work_plan_elements",
    "avatar_mandates",
    "work_items", "work_item_events", "work_item_milestones", "work_packages",
    "work_creation_gate", "work_open_cap_overflow",
    "thread_index", "notify_liveness", "notify_briefs", "estimate_references",
    "harness_adoptions", "harness_versions", "repository_footprint_policies",
    "external_executors", "pod_requests", "pod_templates", "pod_hosts",
    "human_effort", "human_effort_aggregates", "human_effort_state",
    "human_effort_settings",
    "conversation_heads", "conversation_log", "persona_sessions",
)


def _troncature_sql(schema: str) -> str:
    """Le TRUNCATE du banc, chaque table qualifiée par `schema` (#9566)."""
    tables = ", ".join(
        "%s.%s" % (db_mod.quote_ident(schema), db_mod.quote_ident(table))
        for table in TRUNCATE_TABLES)
    return "TRUNCATE %s RESTART IDENTITY CASCADE" % tables


def _tronquer_tables(db, schema: str) -> None:
    """Vide les tables du banc DANS son schéma, ou échoue sans écrire (#9566).

    La garde `current_schema()` est volontairement redondante avec les noms
    qualifiés : elle attrape un DSN ou un `search_path` qui ne désigne plus le
    schéma de la classe, avant que la moindre écriture ne parte.
    """
    actuel = db.query("SELECT current_schema() AS schema")[0]["schema"]
    if actuel != schema:
        raise AssertionError(
            "banc : current_schema() = %r, schéma de test attendu %r ; "
            "TRUNCATE refusé (aucune écriture). Un DSN hérité "
            "(AMEESH_TEST_DSN/AGENT_MESH_TEST_DSN) ou un search_path modifié "
            "ne doit jamais faire écrire le banc hors de son schéma."
            % (actuel, schema))
    db.execute(_troncature_sql(schema))


class PgTestCase(SensitiveGlobalsMixin, unittest.TestCase):
    """Base : un schéma migré, un bac à sable disque, des utilitaires CLI."""

    def fill(self, sql: str, params=(), *, triggers=()) -> None:
        """#5641 : remplit une fixture volumineuse (voir `fill_fixture`)."""
        fill_fixture(self.db, sql, params, triggers=triggers)

    # -- compatibilité N-1 (#5690) ---------------------------------------
    def _check_n1_write(self, sql: str, added) -> None:
        """Refuse une écriture N-1 qui nomme une colonne ajoutée (#5690)."""
        if isinstance(added, str):
            raise ValueError(
                "écriture N-1 : `added` est une séquence de colonnes, pas une chaîne")
        columns = tuple(str(column) for column in added)
        if not columns:
            raise ValueError(
                "écriture N-1 : `added` nomme les colonnes que la migration du "
                "lot ajoute, il ne peut pas être vide")
        for column in columns:
            if not _N1_IDENT.fullmatch(column):
                raise ValueError("écriture N-1 : colonne ajoutée invalide : %r"
                                 % (column,))
        code = _without_comments(sql)
        for column in columns:
            if re.search(r"(?<![\w$])%s(?![\w$])" % re.escape(column), code,
                         re.IGNORECASE):
                raise ValueError(
                    "écriture N-1 : l'instruction nomme %r, colonne ajoutée par la "
                    "migration : le banc ne prouverait pas que le code d'avant "
                    "l'ignore" % (column,))

    def previous_write(self, sql: str, params=(), *, added) -> None:
        """#5690 : rejoue l'écriture d'un écrivain de la version N-1.

        Une migration additive peut ajouter une colonne que le nouveau code lit
        alors que les écrivains restés sur la version N-1 ne l'écrivent pas
        pendant un déploiement par vagues (cas `canon_state.sync_completed_at`,
        #5653/#5688). `sql` est l'instruction de cette version — copiée de son
        stockage, ou son stub SQL — et `added` les colonnes que la migration du
        lot ajoute : le banc refuse une instruction qui les nomme, sinon elle ne
        prouverait rien. L'instruction est ensuite exécutée telle quelle contre
        le schéma courant : les défauts, contraintes et triggers de
        compatibilité s'appliquent comme pendant la vague. Le test appelle
        ensuite le nouveau lecteur et vérifie qu'il tient sur la ligne écrite
        par l'ancien code (CONTRIBUTING.md, « Compatibilité N-1 »).
        """
        self._check_n1_write(sql, added)
        self.db.execute(sql, params)

    def previous_insert(self, table: str, values, *, added) -> None:
        """#5690 : insère une ligne comme le code N-1, sans les colonnes `added`.

        `values` est l'ensemble des colonnes que l'ancien code connaît ; les
        colonnes ajoutées par la migration sont absentes de l'INSERT, comme
        dans son propre SQL. Voir [`previous_write`] pour la règle et la suite
        du test (nouveau lecteur sur la ligne de l'ancien écrivain).
        """
        if not _N1_IDENT.fullmatch(str(table)):
            raise ValueError("écriture N-1 : table invalide : %r" % (table,))
        if not values:
            raise ValueError("écriture N-1 : aucune colonne à insérer")
        names = []
        for column in values:
            if not _N1_IDENT.fullmatch(str(column)):
                raise ValueError("écriture N-1 : colonne invalide : %r" % (column,))
            names.append(str(column))
        self.previous_write(
            "INSERT INTO %s (%s) VALUES (%s)"
            % (table, ", ".join(names), ", ".join(["%s"] * len(names))),
            tuple(values.values()), added=added)

    def previous_update(self, table: str, values, *, where, added) -> None:
        """#5690 : met à jour une ligne comme le code N-1, sans `added`.

        `values` et `where` ne nomment que les colonnes que l'ancien code
        connaît : les colonnes ajoutées par la migration restent hors de
        l'UPDATE, comme dans son SQL. Voir [`previous_write`] pour la règle et
        la suite du test (nouveau lecteur sur la ligne de l'ancien écrivain).
        """
        if not _N1_IDENT.fullmatch(str(table)):
            raise ValueError("écriture N-1 : table invalide : %r" % (table,))
        if not values or not where:
            raise ValueError("écriture N-1 : colonnes à écrire et condition requises")
        names = []
        for column in values:
            if not _N1_IDENT.fullmatch(str(column)):
                raise ValueError("écriture N-1 : colonne invalide : %r" % (column,))
            names.append(str(column))
        conditions = []
        for column in where:
            if not _N1_IDENT.fullmatch(str(column)):
                raise ValueError("écriture N-1 : colonne de condition invalide : %r"
                                 % (column,))
            conditions.append(str(column))
        self.previous_write(
            "UPDATE %s SET %s WHERE %s"
            % (table,
               ", ".join("%s = %%s" % name for name in names),
               " AND ".join("%s = %%s" % name for name in conditions)),
            tuple(values.values()) + tuple(where.values()), added=added)

    def drop_work_item_column(self, column, restore):
        """Remove a compatibility column; restore its exact UPDATE OF triggers.

        Register cleanup before DDL: even a failed DROP must leave the shared
        class schema with its guards. The caller restores the column first.
        """
        if column not in {"reviewer", "reviewers"}:
            raise ValueError(column)
        triggers = self.db.query(
            "SELECT t.tgname, pg_get_triggerdef(t.oid) AS definition "
            "FROM pg_trigger t JOIN pg_attribute a ON a.attrelid = t.tgrelid "
            "WHERE t.tgrelid = 'work_items'::regclass AND NOT t.tgisinternal "
            "AND a.attname = %s AND a.attnum = ANY(t.tgattr)", (column,))

        def restore_schema():
            restore()
            for trigger in triggers:
                name = trigger["tgname"].replace('"', '""')
                self.db.execute(f'DROP TRIGGER IF EXISTS "{name}" ON work_items')
                self.db.execute(trigger["definition"])
            self.db.__dict__.pop("_has_" + column, None)
            self.db.__dict__.pop("_has_current_item_columns", None)

        self.addCleanup(restore_schema)
        for trigger in triggers:
            name = trigger["tgname"].replace('"', '""')
            self.db.execute(f'DROP TRIGGER "{name}" ON work_items')
        self.db.execute(f'ALTER TABLE work_items DROP COLUMN {column}')
        self.db.__dict__.pop("_has_" + column, None)
        self.db.__dict__.pop("_has_current_item_columns", None)

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.schema = "t_%s_%s" % (
            cls.__name__.lower().replace("test", "")[:18] or "x",
            uuid.uuid4().hex[:8],
        )
        cls.tmp = tempfile.mkdtemp(prefix="agent-mesh-test-")
        # #3735 : `tearDownClass` n'est pas appelé quand `setUpClass` échoue
        # (migration en erreur, kill) — le schéma resterait à jamais. Le
        # cleanup de classe est enregistré AVANT la migration ; le drop de
        # `tearDownClass` reste le chemin normal. `_schema_dropped` est remis à
        # zéro sur CETTE classe (jamais hérité) : le cleanup passé après
        # `tearDownClass` ne rouvrira pas la base fermée (B/P1 pilote #3735).
        cls._schema_dropped = False
        cls.addClassCleanup(cls._drop_schema)
        # #7756 : LIFO — ce cleanup passe AVANT `_drop_schema`, donc avec la
        # connexion encore ouverte, quand `setUpClass`/`tearDownClass` échoue.
        cls.addClassCleanup(cls._drop_satellite_schemas)
        cls.state = os.path.join(cls.tmp, "state")
        cls.v0state = os.path.join(cls.tmp, "v0state")
        cls.conf = os.path.join(cls.tmp, "conf")
        cls.turns_log = os.path.join(cls.tmp, "turns.log")
        for path in (cls.state, cls.v0state, cls.conf):
            os.makedirs(path, exist_ok=True)
        cls.cfg = config_mod.load(env=child_env(
            AMEESH_SCHEMA=cls.schema,
            AMEESH_STATE=cls.state,
            AGENT_MAIL_STATE=cls.v0state,
            AGENT_MAIL_CONFIG=cls.conf,
            AMEESH_TEST_LOG=cls.turns_log,
        ))
        try:
            cls.db = db_mod.connect(cls.cfg)
        except db_mod.Unavailable as exc:
            message = (
                "Postgres injoignable (%s) : lancez scripts/pg-up.sh, ou "
                "AMEESH_REQUIRE_DB=0 pour ignorer ces tests. Détail : %s"
                % (TEST_DSN, exc)
            )
            if REQUIRE_DB:
                raise AssertionError(message) from exc
            raise unittest.SkipTest(message) from exc
        _bench_upkeep(cls.db)
        _bench_roles(cls.cfg)
        # #7756 : à chaque classe — un résidu frais d'une suite tuée casse la
        # classe suivante, avant même que `_bench_upkeep` (une fois par
        # processus) ne le voie.
        _bench_satellites(cls.db)
        # #3752 : clone du gabarit migré une fois par base, sinon migrate()
        gabarit.preparer(cls.db, cls.schema)
        # #3735 : preuve de propriété durable du schéma — le processus de la
        # suite vit, même au repos entre deux transactions sans verrou ni
        # requête nommante ; sa mort libère la purge. Best-effort : sans
        # commentaire, l'âge de 6 h protège encore le schéma.
        try:
            bench_mod.claim_owner(cls.db, cls.schema)
        except Exception:  # noqa: BLE001 — jamais un échec de test pour la preuve
            pass
        if CARTE:
            try:
                cls._carte_tables = table_stats(cls.db, cls.schema)
            except Exception:
                cls._carte_tables = None

    @classmethod
    def _drop_satellite_schemas(cls) -> None:
        """Retire les schémas annexes ``<schéma de classe>_*`` (#7756).

        `_drop_schema` ne connaît que le schéma de la classe. Un test qui crée
        un schéma à côté — ``<schéma>_closed_extension`` avec un GRANT SELECT
        à PUBLIC, par exemple — et meurt avant son propre ``finally`` laisse un
        résidu que `_contrat-superviseur.sql` et `_contrat-vm-probe.sql`
        voient : ils auditent toute la base et PUBLIC donne le droit à chaque
        rôle. Enregistré en cleanup de classe **après** `_drop_schema` : en
        LIFO il passe donc avant lui quand `setUpClass` échoue, connexion
        encore ouverte. `tearDownClass` l'appelle aussi avant la fermeture ;
        le drapeau `_schema_dropped` évite de rouvrir une connexion après
        elle (B/P1 #3735).
        """
        if cls.__dict__.get("_schema_dropped", False):
            return
        db = cls.__dict__.get("db")
        if db is None:
            return
        prefix = cls.schema + "_"
        try:
            rows = db.query(
                "SELECT nspname FROM pg_namespace WHERE left(nspname, %s) = %s",
                (len(prefix), prefix))
        except Exception:  # noqa: BLE001 — cleanup : ne masque pas l'erreur d'origine
            return
        for row in rows:
            try:
                db.execute("DROP SCHEMA IF EXISTS %s CASCADE"
                           % db_mod.quote_ident(str(row["nspname"])))
            except Exception:  # noqa: BLE001 — un schéma ne bloque pas les autres
                pass

    @classmethod
    def _drop_schema(cls) -> None:
        """Supprime le schéma une fois, puis ferme la connexion de la classe.

        Le cleanup de classe de `unittest` passe APRÈS `tearDownClass` : sans
        drapeau, il exécuterait un DROP sur une base déjà fermée — le pilote
        psycopg rouvrirait une connexion (`_live`) jamais refermée, une fuite
        par classe (B/P1 pilote #3735, CI h-30). Le drapeau et la connexion
        sont lus dans ``cls.__dict__`` pour ne pas hériter de la classe
        parente.
        """
        if cls.__dict__.get("_schema_dropped", False):
            return
        db = cls.__dict__.get("db")
        if db is None:
            return
        try:
            db.execute('DROP SCHEMA IF EXISTS "%s" CASCADE' % cls.schema)
        except Exception:  # noqa: BLE001 — cleanup : ne masque pas l'erreur d'origine
            pass
        cls._schema_dropped = True
        try:
            db.close()
        except Exception:  # noqa: BLE001 — une fermeture ne juge pas la classe
            pass

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            noter_tables(cls)
            try:
                cls._drop_satellite_schemas()
                cls._drop_schema()
            finally:
                shutil.rmtree(cls.tmp, ignore_errors=True)
        finally:
            # #3601 : en dernier, même si le ménage de la base a échoué.
            super().tearDownClass()

    # -- utilitaires -------------------------------------------------------
    def setUp(self) -> None:
        """Chaque test part d'une base et d'un disque propres."""
        cap = mock.patch.object(work_mod, "build_limit", return_value=FIXTURE_BUILD_CAP)
        cap.start()
        self.addCleanup(cap.stop)
        _tronquer_tables(self.db, self.schema)
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.makedirs(self.tmp, exist_ok=True)
        for path in (self.state, self.v0state, self.conf):
            os.makedirs(path, exist_ok=True)
        # #2664 : ces bancs n'ont pas de canon Git configuré ; les familles
        # compilées y sont épinglées aux trois familles déclarées, comme sur un
        # hôte équipé. Le lecteur du canon a ses propres témoins, et un test
        # d'échec fermé défait ce patch localement.
        patch_families(self)
        patch_mechanics(self)
        patch_adapter_lock(self, self.schema)


    @classmethod
    def env(cls, **extra: str) -> dict:
        base = dict(
            AMEESH_SCHEMA=cls.schema,
            AMEESH_STATE=cls.state,
            AGENT_MAIL_STATE=cls.v0state,
            AGENT_MAIL_CONFIG=cls.conf,
            AMEESH_TEST_LOG=cls.turns_log,
        )
        base.update(extra)
        return child_env(**base)

    def connect(self, schema: str | None = None, **overrides):
        """Connexion au schéma du test ; `overrides` remplace des champs de la
        configuration sur cette connexion (ex. `statement_timeout_ms`)."""
        return db_mod.connect(dataclasses.replace(
            self.cfg, schema=schema or self.schema, **overrides))

    def create_schema(self, name: str) -> None:
        """Crée un schéma annexe du test, avec sa preuve de propriété (#7756).

        La création et le commentaire de propriétaire sont dans la **même**
        transaction, sous `bench_mod.lock_annexes` : un kill ne peut pas
        laisser une annexe sans preuve, et `purge_satellites` ne peut pas
        s'intercaler entre la création et le marquage (#43420). Le test garde
        la responsabilité de son schéma (`finally`, `addCleanup`) ;
        `_drop_satellite_schemas` le retire en dernier recours.
        """
        with self.db.transaction() as tx:
            bench_mod.lock_annexes(tx)
            tx.execute("CREATE SCHEMA %s" % db_mod.quote_ident(name))
            bench_mod.claim_owner(tx, name)

    def cli(self, *args: str, env: dict | None = None, stdin: str | None = None,
            timeout: float = 60.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "ameesh.cli", *args],
            input=stdin, capture_output=True, text=True,
            timeout=scaled(timeout), env=env or self.env(), cwd=self.tmp,
        )

    def runner(self, *args: str, env: dict | None = None, timeout: float = 60.0,
               ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "ameesh.runner", *args],
            capture_output=True, text=True, timeout=scaled(timeout),
            env=env or self.env(), cwd=self.tmp,
        )

    def mesh(self, *args: str, env: dict | None = None, timeout: float = 60.0,
             ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "ameesh.main", *args],
            capture_output=True, text=True, timeout=scaled(timeout),
            env=env or self.env(), cwd=self.tmp,
        )

    def runner_popen(self, *args: str, env: dict | None = None) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-m", "ameesh.runner", *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=env or self.env(), cwd=self.tmp,
        )

    # -- journal des faux harnais -----------------------------------------
    def turns(self) -> list[dict]:
        if not os.path.exists(self.turns_log):
            return []
        with open(self.turns_log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def clear_turns(self) -> None:
        if os.path.exists(self.turns_log):
            os.unlink(self.turns_log)

    # -- attentes ----------------------------------------------------------
    def wait_for(self, predicate, timeout: float = 10.0, interval: float = 0.1,
                 msg=None):
        # #5629 : la borne est mise à l'échelle du banc (`scaled`)
        timeout = scaled(timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(interval)
        # #2497 : `msg` (appelable) joint l'état observé à l'échec, sans quoi
        # un rouge de CI sous charge reste muet sur sa cause
        self.fail("condition non remplie après %ss%s"
                  % (timeout, "\n" + msg() if msg else ""))

    def make_test_key(self, name: str = "test-owner") -> tuple[str, str, str]:
        """Paire de clés de TEST dans le bac à sable — jamais une clé réelle."""
        from ameesh import signing
        directory = os.path.join(self.tmp, "keys")
        return signing.write_keypair(directory, name)

    def register(self, name: str, harness: str, **kwargs) -> subprocess.CompletedProcess:
        args = ["register", name, harness]
        for key, value in kwargs.items():
            flag = "--" + key.replace("_", "-")
            if value is True:
                args.append(flag)
            elif value is not None:
                args += [flag, str(value)]
        proc = self.runner(*args)
        if proc.returncode == 0:
            # #4779 : `agent-runner register` n'écrit pas le profil de fiche
            # (`capabilities`, `roles`), que `canon sync` pose en production.
            # Les agents de test sont des relecteurs ; les témoins qui veulent
            # une fiche read-only ou sans rôle écrasent la ligne ensuite.
            self.db.execute(
                "UPDATE agent_registry SET capabilities ="
                " ARRAY['read','report-drift','propose'], roles = ARRAY['implementation']"
                " WHERE name = (SELECT ameesh_resolve_agent_name(%s, %s))",
                (name, "tests.support.register"))
        return proc


def adopt_orphans(test: unittest.TestCase, tracker) -> None:
    """#6854 : `tracker` adopte les orphelins comme sous le fil `fond`
    (`start_monitor`) ; au nettoyage du test, le processus de tests cesse
    d'être sous-moissonneur et moissonne les zombies adoptés qu'aucun `Popen`
    vivant n'attend. Sans ce retour, `scripts/test-parts.py` accumulait les
    zombies des modules suivants (471 sous runner-ameesh-cx3 le 11/11)."""
    from ameesh import platform
    tracker.subreaper = platform.become_subreaper()
    test.addCleanup(release_orphans)


def release_orphans() -> None:
    from ameesh import background, platform
    platform.become_subreaper(False)
    try:
        rows = platform.children()
    except platform.NotAvailable:
        return
    with background._own_lock:
        owned = background._owned_children()
        for row in rows:
            if row["zombie"] and row["pid"] not in owned:
                platform.reap(row["pid"])


def legacy_split(db, project: str = "ameesh", *, pilot: str | None = "pilote",
                 idle: int = 2, wakeable: int = 3) -> int:
    """#11707 : un lot de découpage ouvert d'avant la règle (le module n'en
    crée plus), tel que `file_decoupage._create` le posait ; assigné au pilote."""
    from ameesh import file_decoupage as fd, storage, work
    created = storage.of(db).work.add(
        type="evolution", source=fd.source_of(project), app=project,
        title=fd.title_of(project, idle), body="Lot de découpage (hérité).",
        issue_ref=None, workstream=None, assignee=None, budget_usd=None,
        note="created (#3256 A: %d/%d agents idle, no startable lot)" % (idle, wakeable),
        actor=fd.DECOUPAGE_ACTOR, priority=1)
    lot = int(created["id"])
    if pilot and db.query("SELECT 1 FROM agent_registry WHERE name = %s", (pilot,)):
        work.assign(db, lot, pilot, actor=fd.DECOUPAGE_ACTOR)
    return lot
