# SPDX-License-Identifier: AGPL-3.0-only
"""Travail de fond d'un tour : délai de grâce à la fin du tour, puis nettoyage.

Constat du 2026-10-10 (onze agents sur un poste de 12 CPU) : la fin d'un tour
tuait le travail lancé en fond pendant le tour. L'exécuteur tuait le groupe de
processus du tour et le ménage supprimait les conteneurs étiquetés du tour :
une suite de tests SQL (conteneurs) coupée deux fois, 217 faux rouges et une
relecture rendue sans la suite complète ; un autre job tué, 14 min de
relance. Or les tours sont souvent clos avant la fin d'un tel travail : borne
du courrier, plafonds du tour, rotations.

Désormais, à la fin d'un tour NORMAL (le harnais a fini, ou il a été clos à
un point sûr), ce qui tourne encore — processus du groupe du tour, conteneurs
étiquetés du tour sans lot — reçoit un délai de grâce (`turn_grace_seconds` :
20 min par défaut, réglable par hôte et par agent). L'exécuteur le suit (sous
Linux il est le sous-moissonneur de ses tours, et lit donc le code de sortie
des processus orphelins), et l'agent en est informé en tête de son tour
suivant (`Tracker.note_for`). À l'échéance, le nettoyage habituel
s'applique : groupe arrêté (SIGTERM, grâce, SIGKILL), ressource du tour
fermée, conteneurs du tour sans lot supprimés par le ménage. Un arrêt
d'urgence (bail perdu, préemption, redémarrage demandé, batterie critique,
arrêt forcé de l'exécuteur) nettoie tout de suite, comme avant.

Pendant le tour, le hook de courrier ne demande pas de conclure sur la borne
du courrier tant qu'un travail du tour tourne (`hook_jobs`).
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
import weakref
from dataclasses import dataclass, field

from . import containers as containers_mod
from . import platform, storage
from .platform.signals import ProcessHandle, CLEANUP_SIGNAL_LOCK, PidfdWaitUnavailable
from .mediated_executor.contract import NotSupportedRemotely

#: noms de processus tenus pour des shells (tâche de fond d'un harnais)
SHELLS = ("bash", "sh", "dash", "zsh", "ksh", "mksh", "fish")
#: longueur maximale d'une ligne de commande citée à l'agent
COMMAND_MAX = 80
#: taille maximale de la note donnée à l'agent (octets UTF-8)
NOTE_MAX_BYTES = 1500
#: au plus ce nombre de processus et de conteneurs cités par tour
CITED_MAX = 3

#: #1749 : les `Popen` de ce processus, gardés faiblement. Le moissonneur
#: d'orphelins (`_reap_strays`) doit distinguer un enfant zombie qu'un
#: `Popen` attend encore (son statut lui appartient : le voler rendrait un
#: code 0 mensonger, #476) d'un descendant **adopté** — un orphelin dont le
#: vrai parent est mort, que personne n'attend et que le sous-moissonneur
#: laisserait sinon en zombie pour toujours (des milliers de `git <defunct>`,
#: constat du bureau du 15/10).
_own_popen: "weakref.WeakSet" = weakref.WeakSet()
#: le greffon n'est posé qu'une fois par processus ; récursif car le
#: moissonneur le tient pendant sa passe, `Popen.__init__` pendant la sienne
_own_lock = threading.RLock()
_own_hook = False


def _watch_own_children() -> None:
    """Retient chaque `Popen` créé par ce processus (une fois).

    Un `Popen` vivant dont l'enfant n'est pas encore attendu est la seule
    preuve qu'un zombie enfant du processus n'est pas un orphelin adopté. Le
    verrou est tenu pendant tout `__init__` : un enfant forké puis mort avant
    son enregistrement ne peut pas être pris pour un adopté."""
    global _own_hook
    with _own_lock:
        if _own_hook:
            return
        _own_hook = True
        init = subprocess.Popen.__init__

        def recorded(self, *args, **kwargs):
            with _own_lock:
                init(self, *args, **kwargs)
                try:
                    _own_popen.add(self)
                except TypeError:       # pragma: no cover - Popen est faible
                    pass

        subprocess.Popen.__init__ = recorded


def _owned_children() -> set:
    """PID des enfants qu'un `Popen` vivant de ce processus attend encore."""
    with _own_lock:
        return {p.pid for p in list(_own_popen)
                if p.pid and p.returncode is None}


def _short(text: str, limit: int = COMMAND_MAX) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _shell(name: str) -> bool:
    return (name or "").lstrip("-") in SHELLS


def _minutes(seconds: float) -> str:
    minutes = max(0, int(round(seconds / 60.0)))
    return "less than a minute" if minutes == 0 else "%d min" % minutes


# --------------------------------------------------------------------------
# pendant le tour : vu du hook de courrier
# --------------------------------------------------------------------------

def jobs_in_turn(table: list[dict], pgid: int, *, exclude=()) -> list[dict]:
    """Les processus du groupe `pgid` (un tour EN COURS) qui sont un travail
    de fond : détachés du harnais (lancés avec `&` ou `nohup` par un shell
    déjà sorti), ou shell du harnais qui fait tourner une commande (tâche de
    fond d'un harnais, comme `run_in_background` de Claude Code). Jamais le
    harnais (chef du groupe), ni le hook et ses ascendants (`exclude`), ni un
    enfant direct du harnais qui n'est pas un shell (serveur MCP). Un seul
    processus par arbre : le plus haut. Vide si le harnais a disparu."""
    members = {p["pid"]: p for p in table if p["pgid"] == pgid and not p["zombie"]}
    if pgid not in members:
        return []
    exclude = set(exclude)
    enfants: dict[int, list[int]] = {}
    for p in members.values():
        enfants.setdefault(p["ppid"], []).append(p["pid"])

    def lignee(pid: int) -> list[int]:
        """Les ascendants de `pid` dans le groupe, du parent au harnais."""
        out, vus = [], {pid}
        pid = members[pid]["ppid"]
        while pid in members and pid not in vus:
            out.append(pid)
            vus.add(pid)
            pid = members[pid]["ppid"]
        return out

    candidats = []
    for pid, p in members.items():
        if pid == pgid or pid in exclude:
            continue
        haut = lignee(pid)
        if pgid not in haut:
            if p["ppid"] not in members:  # racine d'un arbre détaché
                candidats.append(pid)
        elif _shell(p["name"]) and any(c not in exclude for c in enfants.get(pid, ())):
            candidats.append(pid)
    retenus = set(candidats)
    return [members[pid] for pid in sorted(candidats)
            if not any(a in retenus for a in lignee(pid))]


def describe_process(p: dict) -> str:
    return "pid %d \"%s\"" % (p["pid"], _short(platform.command_line(p["pid"])
                                               or p.get("name") or "?"))


def hook_jobs(cfg, db, turn_id: str, *, table: list[dict] | None = None,
              runtime=None) -> list[str]:
    """Le travail du tour `turn_id` qui tourne encore, vu du hook de courrier
    (lancé par le harnais pendant ce tour) : descriptions courtes, vide si
    rien ou si le tour n'est pas un tour en cours de cet hôte. Le groupe du
    tour vient de sa ressource (`turn_resources.pgid`). Ne lève jamais."""
    if not turn_id or db is None:
        return []
    try:
        row = storage.of(db).turn_resources.get(turn_id)
    except Exception:
        return []
    if not row or row.get("status") != "running" or row.get("ended_ts") \
            or (row.get("host") or "") != (getattr(cfg, "host", "") or ""):
        return []
    out: list[str] = []
    if row.get("pgid"):
        try:
            table = platform.process_table() if table is None else table
            exclure = set(platform.ancestry())
        except platform.NotAvailable:
            table, exclure = [], set()
        out += [describe_process(p) for p in jobs_in_turn(table, int(row["pgid"]),
                                                          exclude=exclure)]
    try:
        runtime = containers_mod.Runtime.from_config(cfg) if runtime is None else runtime
        found = runtime.turn_containers(turn_id) if runtime is not None else None
    except Exception:
        found = None
    out += ["container %s" % (c["name"] or c["id"][:12]) for c in found or ()
            if not c.get("lot")]
    return out


# --------------------------------------------------------------------------
# après le tour : le délai de grâce, suivi par l'exécuteur
# --------------------------------------------------------------------------

@dataclass
class Job:
    """Un processus racine du travail de fond (son parent a fini)."""
    pid: int
    cmd: str
    #: code de sortie lu par l'exécuteur (sous-moissonneur), sinon None
    code: int | None = None
    #: fin constatée (secondes epoch), None tant qu'il tourne
    ended: float | None = None
    #: identity observed when this job was attributed to its turn
    start: float | None = None


@dataclass
class Entry:
    """Le travail de fond d'un tour fini, en délai de grâce."""
    agent: str
    turn_id: str
    pgid: int | None
    #: fin du tour et échéance de la grâce (secondes epoch)
    ended: float
    deadline: float
    grace_s: int
    jobs: dict = field(default_factory=dict)
    #: observed PIDs, for diagnostics only; never authority to send a signal
    lineage: set = field(default_factory=set)
    #: stable handles captured while the turn's group was known
    handles: dict = field(default_factory=dict)
    #: a known member could not be held: cleanup cannot claim success
    unverified: bool = False
    #: observed groups of retained processes; diagnostic evidence only
    groups_seen: set = field(default_factory=set)
    #: direct children present before cleanup; newly adopted children are uncertain
    children_before: set = field(default_factory=set)
    watching_adoption: bool = False
    #: #8488 : le sous-moissonneur peut prouver l'adoption d'un enfant né
    #: après le relevé ; False quand cette preuve n'existe pas (pas de
    #: sous-moissonneur, ou entrée construite hors `start`)
    adoption_watched: bool = False
    #: tick and runner shutdown must not close a handle during signalling
    process_lock: object = field(default_factory=threading.RLock, repr=False)
    #: autres processus vivants du groupe (descendants des racines)
    others: int = 0
    #: L498 : cgroup délégué du tour (chemin relatif à la monture cgroup v2),
    #: None hors délégation — il porte la propriété et le nettoyage
    cgroup: str | None = None
    #: conteneurs du tour sans lot : en cours, et tous ceux vus
    containers: list = field(default_factory=list)
    containers_seen: dict = field(default_factory=dict)
    containers_at: float = 0.0
    #: L159f: why the grace was cut short (the host withdraws), else ''
    capped: str = ""
    #: running | done | expired | stopped
    state: str = "running"
    closed: float | None = None
    reported: bool = False


class Tracker:
    """Le travail de fond des tours d'un exécuteur (un par processus).

    `survivors` (fin d'un tour normal) dit ce qui tourne encore ; `start`
    l'inscrit en délai de grâce ; `tick` (fil `fond`, toutes les
    `TICK_S`) suit les processus et les conteneurs, lit les codes de sortie
    et applique le nettoyage à l'échéance ; `note_for` rédige ce que l'agent
    apprend en tête de son tour suivant ; `stop_all` nettoie tout (arrêt de
    l'exécuteur). Ne lève jamais vers l'exécuteur."""

    TICK_S = 5.0
    #: un relevé des conteneurs coûte un appel au moteur : espacé
    CONTAINERS_EVERY_S = 30.0
    #: zombies adoptés hors des tours suivis (démons détachés) : moissonnés
    STRAYS_EVERY_S = 60.0
    UNKNOWN_ZOMBIES_WARN = 32
    CLEANUP_SECTION_S = 2.0
    #: confirmation de l'arrêt (SIGSTOP) avant le signal ; None : tout le
    #: reste de la section (#3991 : sous charge, 0,5 s sautait TERM et KILL)
    FREEZE_CONFIRM_S: float | None = None
    #: arrêt confirmé au-delà de ce délai : journalisé avec la durée de
    #: verrouillage (CLEANUP_SIGNAL_LOCK tenu pendant l'attente)
    FREEZE_SLOW_S = .5
    #: fin de tour : délai laissé aux processus qui se ferment avec le
    #: harnais (serveurs MCP) avant de parler de travail de fond
    SETTLE_S = 2.0
    #: SIGTERM puis ce délai, puis SIGKILL (comme `AgentWorker.terminate`)
    TERM_GRACE_S = 3.0
    #: une entrée close et dite à l'agent part ; close et jamais dite (agent
    #: sans tour suivant), elle part après ce délai
    KEEP_S = 24 * 3600.0
    #: #3949 : codes de sortie déjà moissonnés par la passe des orphelins avant
    #: l'inscription de l'entrée qui les attend ; bornés, le plus ancien part
    OBSERVED_CODES_MAX = 256

    def __init__(self, runner, log=print) -> None:
        self.runner = runner
        self.log = log
        self.lock = threading.Lock()
        self.entries: list[Entry] = []
        #: l'exécuteur adopte-t-il les orphelins de ses tours (codes de sortie) ?
        #: #6854 : seulement avec le fil `fond` (`start_monitor`), qui les
        #: moissonne ; construit sans lui (mode `once`, tests), le processus
        #: deviendrait sous-moissonneur sans jamais moissonner : zombies.
        self.subreaper = False
        #: #1749 : de quoi reconnaître nos `Popen` d'un orphelin adopté
        _watch_own_children()
        self._strays_at = 0.0
        self.thread: threading.Thread | None = None
        self.observed_children: dict[int, float] = {}
        self.observed_handles: dict[int, ProcessHandle] = {}
        #: #3949 : statut déjà lu pour une observation, en attente du `Job` qui
        #: la réclamera (la passe des orphelins peut passer entre `survivors`
        #: et `start`) ; clé = (pid, start), valeur = code de sortie
        self.observed_codes: dict[tuple[int, float], int] = {}
        self.observed_lock = threading.Lock()
        self.unknown_zombies = 0
        self._zombies_warned = False

    # -- fil de suivi -------------------------------------------------------
    def start_monitor(self, stop: threading.Event) -> None:
        """Mode service : sous-moissonneur (Linux), puis le fil `fond`."""
        self.subreaper = platform.become_subreaper()
        if self.thread is not None:
            return

        def boucle() -> None:
            while not stop.wait(self.TICK_S):
                self.tick()

        self.thread = threading.Thread(target=boucle, daemon=True, name="fond")
        self.thread.start()

    # -- fin de tour --------------------------------------------------------
    def capture_before_wait(self, proc, *, wait: bool = True) -> dict:
        """Capture survivors while an unreaped leader still reserves its PGID.

        Popen's wait lock excludes concurrent poll/wait reaping. If another
        caller already reaped it, observations cannot establish ownership.
        """
        if not all(hasattr(os, name) for name in ("waitid", "WNOWAIT", "P_PID")):
            return {}
        held = Entry(agent="capture", turn_id="", pgid=proc.pid,
                     ended=0, deadline=0, grace_s=0)
        try:
            with proc._waitpid_lock:
                if proc.returncode is not None:
                    return {}
                flags = os.WEXITED | os.WNOWAIT | (0 if wait else os.WNOHANG)
                os.waitid(os.P_PID, proc.pid, flags)
                table = platform.process_table()
                self._capture(held, [p for p in table if p["pgid"] == proc.pid])
            return held.handles
        except Exception:
            self._drop_handles(held)
            return {}

    def survivors(self, turn_id: str, pgid: int | None, *,
                  handles: dict | None = None,
                  cgroup: str | None = None) -> tuple[list, list] | None:
        """À la fin d'un tour normal (harnais fini et moissonné) : ce qui
        tourne encore, `(processus vivants du groupe, conteneurs du tour sans
        lot)`, ou None si rien. Attend `SETTLE_S` au plus que le groupe se
        vide de lui-même. Si l'OS ne permet pas de lister le groupe : None —
        le nettoyage immédiat d'avant s'applique.

        L498 : un cgroup encore peuplé est un survivant même si le relevé des
        pid ne l'a pas vu (double `fork` + `setsid`) — il prend le délai de
        grâce et sera vidé par `cgroup.kill` à l'échéance."""
        vivants: list[dict] = []
        if pgid:
            fin = time.monotonic() + self.SETTLE_S
            while True:
                try:
                    table = platform.process_table()
                    vivants = self._members(pgid, table)
                    observed = {p["pid"] for p in vivants}
                    vivants += [p for p in table if p["pid"] not in observed
                                and not p["zombie"] and p["pid"] in (handles or {})
                                and handles[p["pid"]].live()]
                except platform.NotAvailable:
                    if handles:
                        raise
                    return None
                if not vivants or time.monotonic() >= fin:
                    break
                time.sleep(0.1)
        conteneurs: list[dict] = []
        runtime = self.runner.container_runtime()
        if runtime is not None:
            try:
                conteneurs = [c for c in runtime.turn_containers(turn_id) or ()
                              if not c.get("lot")]
            except Exception:  # un moteur indisponible n'est pas un travail
                conteneurs = []
        if not vivants and not conteneurs and not any(
                h.live() for h in (handles or {}).values()):
            if cgroup:
                from .platform import turn_cgroup
                try:
                    populated = turn_cgroup.populated(cgroup)
                except Exception:
                    populated = None
                if populated:  # un descendant invisible au relevé des pid
                    return [], []
            return None
        return vivants, conteneurs

    def _members(self, pgid: int, table: list[dict], entry: Entry | None = None) -> list:
        """Membres VIVANTS du groupe ; les zombies du groupe qui sont nos
        enfants (adoptés) sont moissonnés au passage, leur code noté."""
        vivants = []
        for p in table:
            if p["pgid"] != pgid:
                continue
            if not p["zombie"]:
                vivants.append(p)
                continue
            job = entry.jobs.get(p["pid"]) if entry is not None else None
            if job is not None:
                if job.ended is None and job.start == p.get("start"):
                    job.code, job.ended = self._reap_job(job), time.time()
            else:
                self._reap_observed(p["pid"], p.get("start"))
        return vivants

    def start(self, *, agent: str, turn_id: str, pgid: int | None, members: list,
              containers: list, grace_s: int, now: float | None = None,
              handles: dict | None = None,
              cgroup: str | None = None) -> Entry:
        """Inscrit le travail de fond d'un tour fini en délai de grâce."""
        now = time.time() if now is None else float(now)
        pids = {p["pid"] for p in members}
        entry = Entry(agent=agent, turn_id=turn_id, pgid=pgid, ended=now,
                      deadline=now + max(0, int(grace_s)), grace_s=max(0, int(grace_s)),
                      lineage=set(pids) | ({pgid} if pgid else set()),
                      cgroup=cgroup,
                      containers=list(containers),
                      containers_seen={c["id"]: c for c in containers},
                      containers_at=now, handles=dict(handles or {}),
                      adoption_watched=bool(self.subreaper))
        # A snapshot after reaping proves identity, never turn ownership.
        owned = self._owned_members(entry, members)
        self._capture(entry, owned)
        if not entry.cgroup:
            entry.unverified = entry.unverified or any(
                p["pid"] not in entry.handles and not p["zombie"] for p in members)
        for p in members:
            if p["ppid"] not in pids:  # racine : son parent (le harnais) a fini
                entry.jobs[p["pid"]] = Job(p["pid"], describe_process(p), start=p.get("start"))
        entry.others = len(members) - len(entry.jobs)
        with self.lock:
            self.entries.append(entry)
        # Path B: `turn_resources.begin_grace` is not in contract 1.1; on a
        # mediated executor the grace is tracked here only, not in the base.
        if not getattr(self.runner, "mediated", False):
            try:
                storage.of(self.runner.db).turn_resources.begin_grace(
                    turn_id, [c["id"] for c in containers] or None)
            except Exception as exc:  # la grâce ne casse jamais la fin d'un tour
                self.log("[%s] resource of turn %s not marked as in grace (%s)"
                         % (agent, turn_id[:8], exc))
        self.log("[%s] background work of turn %s: %s — grace period of %s, then "
                 "cleanup if still running"
                 % (agent, turn_id[:8], self._what(entry, running_only=True),
                    _minutes(entry.grace_s)))
        return entry

    # -- suivi ---------------------------------------------------------------
    def tick(self, now: float | None = None) -> None:
        """Un passage du suivi ; ne lève jamais."""
        now = time.time() if now is None else float(now)
        with self.lock:
            suivis = [e for e in self.entries if e.state == "running"]
            self.entries = [e for e in self.entries
                            if not (e.state != "running" and (e.reported or (
                                e.closed is not None and now - e.closed > self.KEEP_S)))]
        strays = (self.subreaper and self.thread is not None
                  and now - self._strays_at >= self.STRAYS_EVERY_S)
        if not suivis and not strays:
            return
        try:
            table = platform.process_table()
        except platform.NotAvailable:
            table = None
        except Exception:
            return
        for entry in suivis:
            try:
                self._refresh(entry, table, now)
            except Exception as exc:  # jamais fatal au fil de suivi
                self.log("[%s] tracking background work of turn %s failed (%s)"
                         % (entry.agent, entry.turn_id[:8], exc))
        if strays and table is not None:
            self._strays_at = now
            self._reap_strays(table, suivis)

    def _refresh(self, entry: Entry, table: list[dict] | None, now: float) -> None:
        with entry.process_lock:
            self._refresh_owned(entry, table, now)
            if table is not None:
                reaped = {(job.pid, job.start) for job in entry.jobs.values()
                          if job.code is not None}
                # The stray pass shares this snapshot: consumed wait statuses
                # must not appear there as unknown/unreaped zombies.
                table[:] = [p for p in table
                            if (p["pid"], p.get("start")) not in reaped]

    def _refresh_owned(self, entry: Entry, table: list[dict] | None, now: float) -> None:
        vivants: list[dict] = []
        if table is not None:
            self._remember_groups(entry, table)
        if entry.pgid and table is not None:
            membres = self._owned_members(entry, table)
            if not membres:
                # Empty, zombie-only or no retained ownership proof. A
                # remaining container never authorizes a later group signal.
                # A live member without ownership proof is uncertain, not
                # evidence of successful cleanup. Preserve it as orphaned.
                # L498 : avec un cgroup, la propriété ne dépend pas du pid.
                if not entry.cgroup:
                    entry.unverified = any(p["pgid"] == entry.pgid and not p["zombie"]
                                           and not self._exited(entry, p)
                                           for p in table)
                    if not entry.unverified:
                        # #8488 : le relevé est une photo. Un enfant forké
                        # après lui par un membre encore vivant, puis orphelin
                        # quand ce membre sort, n'y figure pas : le groupe
                        # n'est pas prouvé vide. Le sous-moissonneur l'a
                        # adopté ; c'est une preuve de vie qui ne relit pas le
                        # numéro de groupe (donc pas un numéro recyclé, #458
                        # r2). Aucun signal ne lui est adressé.
                        adopted = self._adopted_member(entry)
                        if adopted is not None:
                            entry.unverified = True
                            self.log("[%s] background pid %s adopted after the "
                                     "scan; the turn's group is not proven empty"
                                     % (entry.agent, adopted))
                entry.pgid = None
                # Detached members remain ours through their retained handle.
                for pid, handle in list(entry.handles.items()):
                    if not handle.live():
                        handle.close()
                        del entry.handles[pid]
            else:
                self._capture(entry, membres)
            entry.lineage.update(p["pid"] for p in membres)
            vivants = self._members(entry.pgid, membres, entry) if entry.pgid else []
            pids = {p["pid"] for p in vivants} | {
                pid for pid, handle in entry.handles.items() if handle.live()}
            for job in entry.jobs.values():
                if job.ended is None and job.pid not in pids:
                    job.code, job.ended = self._reap_job(job), now
            for p in vivants:  # un descendant dont le parent a fini : racine
                if p["pid"] not in entry.jobs and p["ppid"] not in pids:
                    entry.jobs[p["pid"]] = Job(p["pid"], describe_process(p), start=p.get("start"))
            entry.others = sum(1 for p in vivants if p["pid"] not in entry.jobs)
        elif entry.pgid and table is None and _group_alive(entry.pgid):
            vivants = [{"pid": entry.pgid}]  # détail indisponible : le groupe vit
        if not vivants or now - entry.containers_at >= self.CONTAINERS_EVERY_S:
            self._containers(entry, now)
        retained_live = any(h.live() for h in entry.handles.values())
        # L498 : `cgroup.events` est la preuve de vie du cgroup — un descendant
        # détaché (double fork + setsid) n'apparaît dans aucun relevé de pid.
        cgroup_live = None
        if entry.cgroup:
            from .platform import turn_cgroup
            try:
                cgroup_live = turn_cgroup.populated(entry.cgroup)
            except Exception:
                cgroup_live = None
        if (not vivants and not retained_live and not entry.containers
                and not cgroup_live):
            # le verdict de CE passage fait foi jusqu'à la fermeture : une
            # nouvelle sonde verrait un groupe au numéro recyclé (#458 r2)
            self._close(entry, "done", now, survives=False)
        elif now >= entry.deadline:
            self._expire(entry, now)

    def _containers(self, entry: Entry, now: float) -> None:
        runtime = self.runner.container_runtime()
        if runtime is None:
            entry.containers = []
            return
        try:
            found = runtime.turn_containers(entry.turn_id)
        except Exception:
            found = None
        entry.containers_at = now
        if found is None:
            return  # moteur muet : on garde le dernier relevé
        entry.containers = [c for c in found if not c.get("lot")]
        for c in entry.containers:
            entry.containers_seen[c["id"]] = c

    def _expire(self, entry: Entry, now: float) -> None:
        """Échéance de la grâce : le nettoyage habituel."""
        self._close(entry, "expired", now, survives=self._kill(entry))

    def _kill(self, entry: Entry) -> bool:
        with entry.process_lock:
            return self._kill_owned(entry)

    def _kill_owned(self, entry: Entry) -> bool:
        """Terminate through retained handles, including reparented survivors.

        Never signal a cached group number. New members may be captured only
        while a live retained handle still anchors that group in this pass.
        Unreadable tables or unavailable handles mean no numeric fallback.

        L498 : un cgroup délégué remplace cette mécanique — il porte la
        propriété (les membres suivent fork/exec, `setsid` compris) et se vide
        d'un bloc ; les pidfds restent de la télémétrie."""
        if entry.cgroup:
            return self._kill_cgroup(entry)
        if not entry.pgid and not entry.handles:
            return entry.unverified
        try:
            try:
                table = platform.process_table()
            except Exception as exc:
                self.log("[%s] background stop: process table unavailable; retained handles only (%s)"
                         % (entry.agent, exc))
                # Retained pidfds remain safe targets even without a scan.
                # Missing membership information still makes cleanup uncertain.
                entry.unverified = True
                table = []
            entry.children_before = {(p["pid"], p.get("start")) for p in table
                                     if p["ppid"] == os.getpid()}
            entry.watching_adoption = self.subreaper
            self._remember_groups(entry, table)
            members = self._owned_members(entry, table)
            if not members:
                entry.unverified |= any(p["pgid"] == entry.pgid and not p["zombie"]
                                        for p in table)
            self._capture(entry, members)
            if not self.subreaper and any(h.live() for h in entry.handles.values()):
                entry.unverified = True
            self._signal_handles(entry, signal.SIGTERM)
            end = time.monotonic() + self.TERM_GRACE_S
            while time.monotonic() < end:
                if not any(h.live() for h in entry.handles.values()):
                    return self._survival_verdict(entry)
                time.sleep(0.1)
            # Capture late children only through a still-owned live group.
            # Previously captured children remain targets after reparenting
            # or a process-group change, through their original handles.
            try:
                self._capture(entry, self._owned_members(entry, platform.process_table()))
            except Exception:
                pass
            self._signal_handles(entry, signal.SIGKILL)
            end = time.monotonic() + 2.0
            while time.monotonic() < end:
                if not any(h.live() for h in entry.handles.values()):
                    return self._survival_verdict(entry)
                time.sleep(0.1)
            return self._survival_verdict(entry)
        finally:
            self._drop_handles(entry)

    def _kill_cgroup(self, entry: Entry) -> bool:
        """L498 : `cgroup.kill`, attente bornée de `populated 0`, `rmdir`.

        Rend True s'il survit quelque chose (cgroup non vidé, ou `unverified`) ;
        False si le cgroup est vidé et enlevé. Les zombies adoptés sont
        moissonnés au passage pour les codes de sortie (télémétrie)."""
        from .platform import turn_cgroup
        self._record_usage(entry)
        try:
            emptied = turn_cgroup.kill(entry.cgroup)
        except Exception as exc:
            self.log("[%s] background cgroup %s not killed (%s)"
                     % (entry.agent, entry.cgroup, exc))
            entry.unverified = True
            return True
        if not emptied:
            entry.unverified = True
        try:
            table = platform.process_table()
        except Exception:
            table = None
        if table is not None and entry.pgid:
            try:
                self._members(entry.pgid, table, entry)
            except Exception:
                pass
        return not emptied

    def _foreign_groups(self, entry: Entry) -> set[int] | None:
        """Live ownership registry plus launches in this executor; None if unknown."""
        groups = set(getattr(self.runner, "harness_pids", set())) - {entry.pgid}
        if getattr(self.runner, "db", None) is None:
            return groups
        try:
            resources = storage.of(self.runner.db).turn_resources
            after = 0
            while True:
                rows = resources.running_started_before(
                    self.runner.host, time.time() + 1, after_id=after, limit=200)
                groups.update(int(r["pgid"]) for r in rows
                              if r.get("pgid") and r["turn_id"] != entry.turn_id)
                if len(rows) < 200:
                    return groups
                after = int(rows[-1]["id"])
        except NotSupportedRemotely as exc:
            if not getattr(self.runner, "mediated", False):
                self.log("[%s] background ownership registry unavailable (%s)"
                         % (entry.agent, exc))
                return None
            # Old mediated contracts cannot expose ownership. Keep the local
            # harness protection and explicitly retain the uncertain verdict.
            entry.unverified = True
            self.log("[%s] background ownership registry unsupported; "
                     "harness groups only, cleanup uncertain (%s)" % (entry.agent, exc))
            return groups
        except Exception as exc:
            self.log("[%s] background ownership registry unavailable (%s)"
                     % (entry.agent, exc))
            return None

    def _cleanup_remaining(self, entry: Entry, deadline: float) -> float:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            entry.unverified = True
            return 0.0
        return remaining

    def _signal_handles(self, entry: Entry, signum: int) -> None:
        foreign = self._foreign_groups(entry)
        for handle in entry.handles.values():
            was_stopped, stop_attempted, note = True, False, None
            try:
                with CLEANUP_SIGNAL_LOCK:
                    deadline = time.perf_counter() + self.CLEANUP_SECTION_S
                    if not handle.live():
                        continue
                    location = handle.location()
                    if not self._cleanup_remaining(entry, deadline):
                        continue
                    if foreign is None or location is None or any(g in foreign for g in location):
                        entry.unverified = True
                        note = "ownership changed or unknown; no signal"
                        continue
                    state = handle.state()
                    if not self._cleanup_remaining(entry, deadline):
                        continue
                    if state is None:
                        entry.unverified |= bool(handle.live())
                        continue
                    # A self-stop after this read remains a job-control race.
                    was_stopped = state in ("T", "t")
                    remaining = self._cleanup_remaining(entry, deadline)
                    if not remaining:
                        continue
                    stop_attempted = True
                    window = remaining if self.FREEZE_CONFIRM_S is None \
                        else min(self.FREEZE_CONFIRM_S, remaining)
                    if not handle.freeze(timeout=window):
                        entry.unverified |= bool(handle.live())
                        note = ("stop not confirmed within %.2f s under lock; "
                                "no termination signal" % window)
                        continue
                    # The wait is measured on the section's own clock reads.
                    after = self._cleanup_remaining(entry, deadline)
                    if remaining - after > self.FREEZE_SLOW_S:
                        note = ("stop confirmed late, %.2f s under lock"
                                % (remaining - after))
                    if not after:
                        continue
                    location = handle.location()
                    if not self._cleanup_remaining(entry, deadline):
                        continue
                    if location is None or any(g in foreign for g in location):
                        entry.unverified = True
                        note = "ownership changed while stopping; no termination signal"
                        continue
                    state = handle.state()
                    if not self._cleanup_remaining(entry, deadline):
                        continue
                    if state not in ("T", "t"):
                        entry.unverified |= bool(handle.live())
                        continue
                    handle.send(signum)
                    self._cleanup_remaining(entry, deadline)
            finally:
                # Always release our stop, even after a scheduler pause or
                # budget exhaustion. No lock, registry I/O or liveness probe
                # may stand between this finally and the pidfd CONT.
                if stop_attempted and not was_stopped:
                    if not handle.send(signal.SIGCONT):
                        self.log("[%s] background ERROR pid %s: SIGCONT failed"
                                 % (entry.agent, handle.pid))
                # Logging can block on I/O too: keep it outside the shared lock.
                if note is not None:
                    self.log("[%s] background pid %s: %s" % (entry.agent, handle.pid, note))

    def _remember_groups(self, entry: Entry, table: list[dict]) -> None:
        for p in table:
            handle = entry.handles.get(p["pid"])
            if handle is not None and handle.live():
                entry.groups_seen.add(p["pgid"])
                entry.lineage.add(p["pid"])

    def _survival_verdict(self, entry: Entry) -> bool:
        """Include children forked in retained processes' detached groups.

        Group and lineage observations only prevent a clean verdict; they
        never authorize signalling a newly observed process.
        """
        live = any(h.live() for h in entry.handles.values())
        groups = entry.groups_seen | ({entry.pgid} if entry.pgid else set())
        roots = set(entry.handles) | entry.lineage
        if groups or roots:
            try:
                table = platform.process_table()
            except Exception:
                return True
            if entry.watching_adoption:
                adopted = [p for p in table if p["ppid"] == os.getpid()
                           and (p["pid"], p.get("start")) not in entry.children_before]
                if any(not p["zombie"] for p in adopted):
                    # Adoption preserves visibility after double-fork+setsid,
                    # but multiple turns share this parent: no signalling proof.
                    entry.unverified = True
                    return True
                for p in adopted:
                    self._reap_observed(p["pid"], p.get("start"))
            descendants = set(roots)
            while True:
                found = {p["pid"] for p in table
                         if p["pgid"] in groups or p["ppid"] in descendants}
                if found <= descendants:
                    break
                descendants.update(found)
            if any(not p["zombie"] and (p["pgid"] in groups
                                        or p["pid"] in descendants) for p in table):
                return True
        return entry.unverified or live

    @staticmethod
    def _exited(entry: Entry, p: dict) -> bool:
        """#8484 : ce membre d'un relevé est-il sorti depuis ? Un relevé pris
        juste avant la sortie du travail le montre encore vivant ; il ne fait
        pas pour autant de lui un membre vivant non prouvé. Preuves, de cette
        identité (pid + heure de début) : son handle retenu n'est plus vivant,
        ou elle a quitté l'OS (disparue, numéro recyclé, zombie). Dans le
        doute (heure inconnue, relevé impossible) : pas sorti."""
        start = p.get("start")
        if start is None:
            return False
        handle = entry.handles.get(p["pid"])
        if handle is not None and getattr(handle, "start", None) == start:
            return not handle.live()
        return Tracker._gone(p["pid"], start)

    @staticmethod
    def _gone(pid: int, start: float) -> bool:
        """Cette identité a-t-elle quitté l'OS (disparue, recyclée, zombie) ?"""
        try:
            if not platform.same_start(start, platform.start_time(pid)):
                return True
            return not platform.alive(pid)
        except Exception:
            return False

    def _owned_members(self, entry: Entry, table: list[dict]) -> list[dict]:
        members = [p for p in table if p["pgid"] == entry.pgid and not p["zombie"]
                   and not self._exited(entry, p)]
        if any(p["pid"] in entry.handles and entry.handles[p["pid"]].live()
               for p in members):
            return members
        if members:
            self.log("[%s] background group ownership unknown; no signal" % entry.agent)
        return []

    def _adopted_member(self, entry: Entry) -> int | None:
        """#8488 : pid d'un enfant adopté, vivant dans le groupe du tour.

        Un enfant peut naître d'un membre encore vivant au relevé, après lui :
        il hérite du groupe, échappe à la photo, puis son parent sort et le
        sous-moissonneur l'adopte. Cette preuve de vie ne dépend pas d'une
        relecture du numéro de groupe (donc pas d'un numéro recyclé, #458 r2) :
        l'enfant est un descendant direct du sous-moissonneur, et son groupe
        est celui du tour. Aucun signal ne lui est adressé ici : le verdict
        propre est seulement refusé, la ressource reste orpheline."""
        if not entry.adoption_watched:
            return None
        try:
            children = platform.children()
        except Exception:
            return None
        for p in children:
            if p.get("zombie"):
                continue
            handle = entry.handles.get(p["pid"])
            if handle is not None and handle.live():
                continue        # membre déjà tenu : `retained_live` fait foi
            try:
                if os.getpgid(p["pid"]) == entry.pgid:
                    return int(p["pid"])
            except OSError:  # sorti entre la liste et la lecture du groupe
                continue
        return None

    def _capture(self, entry: Entry, members: list[dict]) -> None:
        for pid, handle in list(entry.handles.items()):
            if not handle.live():
                handle.close()
                del entry.handles[pid]
        own_group = os.getpgrp() if hasattr(os, "getpgrp") else None
        eligible = [p for p in members if not p["zombie"] and p["pid"] != os.getpid()
                    and p["pgid"] != own_group]
        for p in eligible:
            if p["pid"] in entry.handles:
                continue
            handle = ProcessHandle.open(p["pid"], p.get("start"))
            if handle is not None:
                entry.handles[p["pid"]] = handle
            else:
                self.log("[%s] background pid %s: no stable handle; no signal"
                         % (entry.agent, p["pid"]))
        if eligible:
            if not entry.cgroup:
                entry.unverified = any(p["pid"] not in entry.handles for p in eligible)
            with self.observed_lock:
                for p in eligible:
                    pid = p["pid"]
                    if pid not in entry.handles or p.get("start") is None:
                        continue
                    if self.observed_children.get(pid) == p["start"]:
                        continue
                    old = self.observed_handles.pop(pid, None)
                    if old is not None:
                        old.close()
                    # Keep the observation's kernel identity beyond entry cleanup.
                    self.observed_children.pop(pid, None)
                    try:
                        observation = entry.handles[pid].duplicate()
                    except OSError as exc:
                        self.log("[%s] background pid %s: cannot retain wait handle (%s)"
                                 % (entry.agent, pid, exc))
                        continue
                    self.observed_handles[pid] = observation
                    self.observed_children[pid] = p["start"]

    @staticmethod
    def _drop_handles(entry: Entry) -> None:
        with entry.process_lock:
            for handle in entry.handles.values():
                handle.close()
            entry.handles.clear()

    def _close(self, entry: Entry, state: str, now: float, *, survives: bool) -> None:
        """Fin du suivi : ressource du tour fermée (orpheline si quelque chose
        survit), conteneurs du tour sans lot supprimés par le ménage, issue
        journalisée — et SEULEMENT ENSUITE l'entrée close : le drainage de
        l'exécuteur, qui attend `running_count() == 0`, ne sort pas au milieu.

        `survives` : le verdict sur le groupe du passage qui ferme (groupe
        vide, ou survivant au SIGKILL) — jamais une nouvelle sonde de l'OS, qui
        peut tomber sur un numéro de groupe déjà réattribué (#458 r2)."""
        entry.closed = now
        if entry.unverified:
            self.log("[%s] background cleanup ownership unknown; resource remains orphan"
                     % entry.agent)
        self._drop_handles(entry)
        for job in entry.jobs.values():
            if job.ended is None:
                job.code, job.ended = self._reap_job(job), now
        self._release_resource(entry, survives)
        self.log("[%s] background work of turn %s: %s" % (
            entry.agent, entry.turn_id[:8], self._outcome(entry, now, state)))
        with self.lock:
            entry.state = state

    def _record_usage(self, entry: Entry) -> None:
        if not entry.cgroup or getattr(self.runner, "mediated", False):
            return
        from .platform import turn_cgroup
        try:
            storage.of(self.runner.db).turn_resources.record_usage(
                entry.turn_id, **turn_cgroup.usage(entry.cgroup))
        except Exception as exc:
            self.log("[%s] turn %s usage not recorded (%s)"
                     % (entry.agent, entry.turn_id[:8], exc))

    def _release_resource(self, entry: Entry, survives: bool) -> None:
        from . import menage as menage_mod
        db, runtime = self.runner.db, self.runner.container_runtime()
        restants: list[str] = []
        if runtime is not None:
            try:
                # #10934 / L73: lot-scoped containers live until the lot ends
                # (housekeeping owns them), never a survivor of this turn.
                restants = [c["id"] for c in runtime.turn_containers(entry.turn_id) or ()
                            if not c.get("lot")]
            except Exception:
                restants = []
        orphelin = bool(restants) or survives or entry.unverified
        self._record_usage(entry)
        if entry.cgroup and not orphelin:
            # L498 : le cgroup doit avoir été vidé (par `_kill` à l'échéance,
            # ou de lui-même) ; on enlève le répertoire vide. S'il est encore
            # peuplé, la ressource reste orpheline, avec son chemin.
            from .platform import turn_cgroup
            try:
                if not turn_cgroup.remove(entry.cgroup):
                    orphelin = True
                    self.log("[%s] cgroup %s of turn %s still populated after "
                             "cleanup; resource remains orphan"
                             % (entry.agent, entry.cgroup, entry.turn_id[:8]))
            except Exception as exc:
                orphelin = True
                self.log("[%s] cgroup %s of turn %s not removed (%s)"
                         % (entry.agent, entry.cgroup, entry.turn_id[:8], exc))
        try:
            storage.of(db).turn_resources.close_turn(entry.turn_id, orphan=orphelin,
                                                     containers=restants or None)
            if runtime is not None and not menage_mod.disabled():
                lignes = menage_mod.reap_containers(runtime, db, self.runner.host,
                                                    only_turn=entry.turn_id)["entries"]
                if lignes and not getattr(self.runner, "mediated", False):
                    # path B: `housekeeping.log` is not in contract 1.1
                    storage.of(db).housekeeping.log(
                        self.runner.host, lignes, actor="runner:%s" % self.runner.runner_id)
        except Exception as exc:  # jamais fatal au fil de suivi
            self.log("[%s] cannot close the resource of turn %s (%s)"
                     % (entry.agent, entry.turn_id[:8], exc))

    def _reap_job(self, job: Job) -> int | None:
        if job.start is None:
            return None
        with self.observed_lock:
            # #3949 : un statut retenu survit au retrait de l'observation par
            # une passe des orphelins ultérieure (pid absent du relevé)
            retained = (job.pid in self.observed_handles
                        or (job.pid, job.start) in self.observed_codes)
        if retained:
            return self._reap_observed(job.pid, job.start)
        return self._reap_identity(job.pid, job.start)

    @staticmethod
    def _reap_identity(pid: int, start) -> int | None:
        # Only attributed jobs/observations may use this degraded fallback.
        # The identity read cannot reserve PID/wait ownership.
        if start is None:
            return None
        try:
            current_start = platform.start_time(pid)
        except (platform.NotAvailable, OSError):
            return None
        if current_start != start:
            return None
        return platform.reap(pid)

    def _reap_observed(self, pid: int, start) -> int | None:
        with self.observed_lock:
            # #3949 : la passe des orphelins peut avoir consommé ce statut
            # (`_remember_observed_code`) avant que l'entrée ne soit inscrite
            # (`survivors` → `start`). Le code est alors rendu au `Job` qui
            # réclame cette identité.
            cached = self.observed_codes.pop((pid, start), None)
            if cached is not None:
                if self.observed_children.get(pid) == start:
                    handle = self.observed_handles.pop(pid, None)
                    self.observed_children.pop(pid, None)
                    if handle is not None:
                        handle.close()
                return cached
            if start is None or self.observed_children.get(pid) != start:
                return None
            handle = self.observed_handles.get(pid)
            if handle is None:
                return None
            try:
                code = handle.reap()
            except PidfdWaitUnavailable:
                code = self._reap_identity(pid, start)
            if code is not None:
                handle.close()
            return code

    def _remember_observed_code(self, pid: int, start, code: int) -> None:
        """#3949 : retient un statut moissonné avant l'inscription de l'entrée."""
        with self.observed_lock:
            self.observed_codes[(pid, start)] = code
            while len(self.observed_codes) > self.OBSERVED_CODES_MAX:
                self.observed_codes.pop(next(iter(self.observed_codes)))

    def _reap_strays(self, table: list[dict], suivis: list[Entry]) -> None:
        """Moissonne les descendants observés, et les orphelins **adoptés**.

        Un zombie enfant de ce processus est soit l'enfant d'un `Popen` de ce
        processus — son statut appartient à qui l'attend (#476 : le voler
        rendrait un code 0 mensonger) —, soit un descendant adopté par le
        sous-moissonneur : son vrai parent est mort, personne ne l'attend, et
        le laisser ferait une fuite de zombies (#1749). Un descendant observé
        garde son pidfd (`_reap_observed`) ; les autres ne sont moissonnés
        qu'après vérification d'identité (`_reap_identity`, anti-recyclage de
        PID) et seulement si aucun `Popen` vivant ne les attend.

        #3949 : un statut consommé ici pour une observation encore en attente
        d'inscription (`capture_before_wait` → `survivors` → `start`) est
        retenu par `_reap_observed` jusqu'à ce que le `Job` le réclame."""
        moi = os.getpid()
        with self.observed_lock:
            known = dict(self.observed_children)
        unknown = []
        with self.runner.launch_lock:
            proteges = set(self.runner.harness_pids)
            # #3944 : `suivis` est figé au début du passage ; une entrée
            # inscrite depuis (`start`) doit protéger son groupe et ses jobs,
            # sinon le statut du travail de fond est consommé ici et le tour
            # suivant lit « exit code unknown ». Relu sous `launch_lock` : le
            # runner n'ôte le harnais de `harness_pids` qu'après l'inscription.
            with self.lock:
                courants = [e for e in self.entries if e.state == "running"]
            suivis_pgid = set()
            for e in list(suivis) + courants:
                if e.pgid:
                    suivis_pgid.add(e.pgid)
                proteges.update(job.pid for job in e.jobs.values() if job.ended is None)
                proteges.update(e.handles)
            # le verrou des `Popen` tient toute la passe : aucun enfant ne
            # peut naître, mourir et être pris pour un adopté entre deux
            with _own_lock:
                owned = _owned_children()
                for p in table:
                    if p["ppid"] != moi or not p["zombie"]:
                        continue
                    if p["pid"] in proteges or p["pgid"] in proteges \
                            or p["pgid"] in suivis_pgid:
                        continue
                    start = p.get("start")
                    if start is None:
                        unknown.append(p["pid"])
                        continue
                    if known.get(p["pid"]) == start:
                        # #3949 : ce statut n'est peut-être pas encore à un
                        # `Job` (entrée pas inscrite) ; on le retient pour lui.
                        code = self._reap_observed(p["pid"], start)
                        if code is None:
                            unknown.append(p["pid"])
                        else:
                            self._remember_observed_code(p["pid"], start, code)
                        continue
                    if p["pid"] not in owned:
                        # orphelin adopté : personne ne détient son statut
                        if self._reap_identity(p["pid"], start) is not None:
                            continue
                    unknown.append(p["pid"])
        self.unknown_zombies = len(unknown)
        if len(unknown) >= self.UNKNOWN_ZOMBIES_WARN and not self._zombies_warned:
            listed = ",".join(map(str, sorted(unknown)[:20]))
            if len(unknown) > 20:
                listed += " … et %s autres" % (len(unknown) - 20)
            self.log("background alert: %s unknown or unreaped zombie children (PIDs %s); wait statuses preserved"
                     % (len(unknown), listed))
        self._zombies_warned = len(unknown) >= self.UNKNOWN_ZOMBIES_WARN
        current = {p["pid"]: p.get("start") for p in table}
        with self.observed_lock:
            for pid, start in known.items():
                if current.get(pid) != start and self.observed_children.get(pid) == start:
                    del self.observed_children[pid]
                    handle = self.observed_handles.pop(pid, None)
                    if handle is not None:
                        handle.close()

    # -- l'agent, au tour suivant --------------------------------------------
    def cap_deadline(self, deadline: float, reason: str) -> int:
        """L159f: the host withdraws (host gate `draining` or `stopped`): the
        grace of every running entry ends at `deadline` at the latest; the
        tracker's next pass cleans up what still runs then. Gives the number
        of entries whose grace was just cut short."""
        cut = []
        with self.lock:
            for entry in self.entries:
                if entry.state == "running" and entry.deadline > deadline:
                    entry.deadline = deadline
                    entry.capped = reason
                    cut.append(entry)
        for entry in cut:
            self.log("[%s] background work of turn %s: %s — stopped within %s at the latest"
                     % (entry.agent, entry.turn_id[:8], reason,
                        _minutes(max(0.0, deadline - time.time()))))
        return len(cut)

    def has_jobs(self, agent: str) -> bool:
        with self.lock:
            return any(e.agent == agent and e.state == "running" for e in self.entries)

    def running_count(self) -> int:
        with self.lock:
            return sum(1 for e in self.entries if e.state == "running")

    def agents(self) -> set:
        """Les agents dont un travail de fond est en délai de grâce."""
        with self.lock:
            return {e.agent for e in self.entries if e.state == "running"}

    def note_for(self, agent: str, now: float | None = None) -> tuple[str, list[str]]:
        """Ce que l'agent apprend en tête de son tour suivant : le travail de
        fond de ses tours précédents encore en cours, ou fini depuis (code de
        sortie), ou arrêté. Rend `(texte, tours clos à marquer dits)` ; texte
        vide si rien. Borné à `NOTE_MAX_BYTES`."""
        now = time.time() if now is None else float(now)
        with self.lock:
            entries = sorted((e for e in self.entries if e.agent == agent
                              and (e.state == "running" or not e.reported)),
                             key=lambda e: e.ended)
        if not entries:
            return "", []
        tete = ("[ameesh] Background work from your previous turns (left to finish after "
                "the turn ended, then stopped at the deadline):")
        lignes, dites = [], []
        for entry in entries:
            ligne = "- turn %s: %s." % (entry.turn_id[:8], self._outcome(entry, now))
            if len((tete + "\n".join(lignes + [ligne])).encode("utf-8")) > NOTE_MAX_BYTES:
                lignes.append("- …")  # la suite au tour d'après
                break
            lignes.append(ligne)
            if entry.state != "running":
                dites.append(entry.turn_id)
        return tete + "\n" + "\n".join(lignes) + "\n\n", dites

    def mark_reported(self, turn_ids) -> None:
        cles = set(turn_ids or ())
        with self.lock:
            for entry in self.entries:
                if entry.turn_id in cles and entry.state != "running":
                    entry.reported = True

    # -- arrêt de l'exécuteur ------------------------------------------------
    def stop_all(self, reason: str) -> int:
        """Nettoyage immédiat de tout le travail de fond suivi (arrêt de
        l'exécuteur au-delà du drainage, passage unique fini). Le fil `fond`
        (arrêté avec l'exécuteur) finit d'abord son passage : une entrée n'est
        jamais close deux fois à la fois."""
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=30.0)
        with self.lock:
            suivis = [e for e in self.entries if e.state == "running"]
        for entry in suivis:
            try:
                self._close(entry, "stopped", time.time(), survives=self._kill(entry))
            except Exception as exc:
                self.log("[%s] cannot stop the background work of turn %s (%s)"
                         % (entry.agent, entry.turn_id[:8], exc))
        if suivis:
            self.log("%s: background work of %d turn(s) stopped" % (reason, len(suivis)))
        return len(suivis)

    # -- textes ---------------------------------------------------------------
    def _what(self, entry: Entry, running_only: bool = False,
              state: str | None = None) -> str:
        parts = []
        jobs = [j for j in entry.jobs.values() if not running_only or j.ended is None]
        for job in jobs[:CITED_MAX]:
            if job.ended is None:
                etat = "running"
            elif job.code is None:
                etat = "finished (exit code unknown)"
            elif job.code < 0:
                etat = "killed by signal %d" % -job.code
            else:
                etat = "exit code %d" % job.code
            parts.append("%s: %s" % (job.cmd, etat))
        if len(jobs) > CITED_MAX:
            parts.append("%d other process(es)" % (len(jobs) - CITED_MAX))
        if entry.others and (running_only or (state or entry.state) == "running"):
            parts.append("%d descendant process(es)" % entry.others)
        en_cours = {c["id"] for c in entry.containers}
        vus = list(entry.containers_seen.values())
        for c in vus[:CITED_MAX]:
            if running_only and c["id"] not in en_cours:
                continue
            parts.append("container %s (%s) %s" % (
                c.get("name") or c["id"][:12], c.get("image") or "?",
                "running" if c["id"] in en_cours else "stopped"))
        return "; ".join(parts) or "processes of the turn's group"

    def _outcome(self, entry: Entry, now: float, state: str | None = None) -> str:
        state = state or entry.state
        fini = "turn ended %s ago" % _minutes(now - entry.ended)
        if state == "running":
            return "%s, running — %s; stopped in %s if still running" % (
                fini, self._what(entry, state=state), _minutes(entry.deadline - now))
        if state == "done":
            return "finished %s after the turn ended — %s" % (
                _minutes((entry.closed or now) - entry.ended), self._what(entry, state=state))
        if state == "expired" and entry.capped:
            return "stopped before the end of the grace period (%s) — %s" % (
                entry.capped, self._what(entry, state=state))
        if state == "expired":
            return "stopped when the grace period (%s) ran out — %s" % (
                _minutes(entry.grace_s), self._what(entry, state=state))
        return "stopped with the runner — %s" % self._what(entry, state=state)


def _group_alive(pgid: int | None) -> bool:
    """Le groupe existe-t-il encore ? (signal 0, comme `AgentWorker`)"""
    if not pgid:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
