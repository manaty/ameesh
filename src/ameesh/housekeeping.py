# SPDX-License-Identifier: AGPL-3.0-only
"""Ménage de ce que les agents créent (lot L73 ; décision 0028 point 4 ; lot
de base #1, cycle de vie des worktrees).

ameesh fait le ménage de ce que SES agents créent, au lieu de le laisser à
l'humain. Chaque famille a sa règle :

* **Dossier temporaire d'un agent** (jetable) : `TMPDIR`/`TMP`/`TEMP` d'un
  tour pointent vers `<tmp_root>/<agent>` (par défaut
  `<état>/.menage/tmp/<agent>`, sur disque : pas un tmpfs en mémoire). Il vit
  le temps d'une SESSION, pas d'un tour : une session reprise retrouve ses
  fichiers (bloc-notes du harnais, sorties de tests) d'un tour à l'autre. Il
  est vidé au premier tour d'une session neuve (rotation, changement de lot,
  `restart`), borné par un quota (éviction des fichiers les plus anciens à la
  fin de chaque tour) et supprimé quand l'agent n'existe plus au registre —
  L219 : seulement s'il appartient à CE mesh (fichier `.<agent>.owner`),
  sans tour en cours (verrou `.<agent>.lock`, bail vivant) ni activité depuis
  `orphan_idle` ; un homonyme d'un autre mesh a son propre dossier. Un
  dossier sans fichier de propriétaire de ce mesh n'est jamais supprimé
  (#2326) : il reste suivi par un constat `tmp_unowned` dédupliqué, avec la
  commande d'inspection (#2493). Un dossier à nous qui porte une copie Git
  n'est retiré qu'après la preuve qu'aucun travail n'y est à garder : les
  worktrees passent par `git worktree remove`, jamais `--force` (#2493).
* **Caches partagés de l'hôte** (réutilisables) : `npm_config_cache`, store
  pnpm (`npm_config_store_dir`/`pnpm_config_store_dir`), `YARN_CACHE_FOLDER`
  — et, sur demande de la politique, `XDG_CACHE_HOME` — pointent vers
  `<cache_root>/<nom>`. Partagés entre agents (un store pnpm par agent
  multiplierait le disque), bornés par un quota global, évincés du plus
  ancien au plus récent, et jamais pendant un tour de l'hôte (un store pnpm
  modifié sous une installation casse l'installation) — sauf le cache npm,
  fait de copies, qui peut partir pendant un tour quand aucun npm ne tourne
  et que rien ne le tient (#3293) ; sous pression disque (#10975), les
  fichiers des autres caches qu'aucun processus ne tient et vieux de plus
  d'une heure sont évincés aussi pendant un tour. Sous pression disque (espace libre sous
  le `min_disk_free` de l'hôte), l'éviction libère en plus le déficit, même
  sous le quota. Une variable déjà posée dans l'environnement de l'exécuteur
  est respectée : c'est un choix de l'hôte.
* **Worktrees** : ceux qui APPARAISSENT pendant un tour (diff de `git
  worktree list` avant/après, sous-agents compris) sont enregistrés avec
  l'agent, le tour et le lot — s'ils sont sous le dossier de travail de
  l'agent, sous son dossier temporaire quel que soit le dépôt d'où ils
  viennent (#5426), ou si leur branche (`lot/<id>`, `agent/<nom>-<id>`,
  `review/<nom>-<id>`) ou leur dossier (`<nom>-<id>`) nomme un lot assigné à
  cet agent (#1665). #3266 : un worktree suivi sans lot est relu à chaque
  passage (pas seulement ceux marqués « non attribué ») et le dossier le
  rattache par les mêmes conventions que les clones (#2743) — préfixe de
  projet (`nexlink-<agent>-<lot>`), `.wt<lot>`, `<agent>.wt<lot>` — puis
  l'attribution est persistée ; aucune règle de suppression nouvelle. Ceux
  d'ailleurs que rien ne rattache à lui (un autre agent qui travaille sur le
  même dépôt) sont suivis « non attribués » (L73b) : ils ne partent que par la
  règle des orphelins ci-dessous. À la fin
  du lot (fusion ou fermeture), ils sont retirés par `git worktree remove`
  (jamais forcé) s'ils sont propres, non verrouillés, âgés d'au moins une
  heure, sans tour en cours de leur agent ni processus dedans, et que leur
  HEAD est INTÉGRÉ à la branche principale distante (ancêtre, rebase, fusion
  écrasée : `git cherry`, `git merge-tree`) ; sinon GARDÉS et signalés
  (`worktree_kept`) au responsable. L230: one kept although its lot is merged
  is removed after 24 h if clean and pushed; its branch stays. #4442 : la
  raison gardée est NORMALISÉE (sans SHA de HEAD ni nombre de fichiers), donc
  un détail volatil ne fait plus repartir la grâce de 24 h ; et un worktree
  gardé pour des fichiers modifiés ou des commits absents de la forge est
  archivé (`patchs` + `HEAD.bundle`) puis retiré une fois TOUS ses lots
  finis depuis `policy.housekeeping.dirty_worktree_after` et inactif autant
  (copies étrangères comprises). #1665 : un
  worktree orphelin (aucun lot nommé, ou lot fini sans intégration) est
  retiré après `ORPHAN_WORKTREE_IDLE_S` (24 h) d'inactivité s'il est propre
  et poussé et qu'aucun agent ne l'utilise (aucun tour, aucun processus
  dedans) ; ses sorties de build partent d'abord, puis son dossier, par la
  poubelle journalisée (L230).
* **Build output of idle worktrees** (L230, [`build_artifacts`]):
  `node_modules`, Rust `target/`, deleted once the worktree is idle for 24 h
  (6 h when every lot it names is finished, #3956) with no process of the
  user inside; never in a main checkout (#10365: except the working
  directory of a retired agent, where no active agent works), nor while its agent is in turn or a
  lot it names is open (#3195). An agent's working directory is no longer
  exempt by its status (#3956): the same guards decide, and the finished-lot
  worktrees are scanned first so a pass cut by its budget frees them first.

* **Clones ad hoc d'un lot** (#2743, [`housekeeping_clones`]) : enfant direct
  d'une racine de travail dont le `.git` est un dossier ; rattaché à un lot
  par son nom ou une branche `lot/`/`work/`, il part après 24 h si tous les
  lots nommés sont finis depuis plus de 24 h, qu'il est inactif, propre,
  poussé (toutes ses branches, sans stash), sans copie Git imbriquée, sans
  autre worktree lié ni alternate dépendant (#2738), et que rien n'y
  travaille. Un clone sans lot nommé est seulement signalé ; l'essai
  (`ameesh menage`) montre le plan, `--apply` exécute.

* **Volumes Docker sans conteneur** (L73/#2003/#4560, [`reap_volumes`]) :
  seuls ceux dont le mesh a DÉCLARÉ le cycle de vie jetable sont récoltés —
  l'étiquette de durée de vie `ameesh.lifetime=test`, posée par
  `scripts/pg-up.sh` sur le volume d'un banc de lot déclaré jetable
  (`AMEESH_PG_DISPOSABLE=1`), ou l'ancienne `ameesh.bench=disposable` — et
  seulement après `docker_volume_idle` (24 h) d'ABSENCE CONTINUE, mesurée par
  les relevés successifs du ménage (jamais l'âge de création). Un volume de
  BASE nommé (`ameesh-pg-data`, `*-pg-data`) n'est JAMAIS récolté, même
  étiqueté ; tout volume nommé sans étiquette et tout volume anonyme
  (`com.docker.volume.anonymous`, sans provenance du mesh : le shim d'un tour
  force `rm -v`, donc il part avec le conteneur que la suite supprime) sont
  listés dans `others` (borné) avec la commande `docker volume rm`, JAMAIS
  supprimés (précédent #411 : les volumes nommés existants sont conservés) ;
  `docker volume rm` refuse de lui-même un volume encore monté.

* **Images Docker sans tag** (#4560, [`reap_images`]) : une image construite
  dans un tour porte `ameesh.lifetime=test` (shim L73) ; une fois SANS TAG et
  après le même délai d'absence continue, elle est récoltée (`docker image
  rm`). Une image taguée n'est JAMAIS supprimée, même étiquetée : un tag est
  une référence. Les images dangling sans étiquette sont seulement comptées,
  sauf dans un docker SANS RACINE (#7081) : il n'appartient qu'à l'utilisateur
  du mesh, ses images dangling (anciennes versions d'images tirées ou
  construites hors du shim) suivent le même délai ; une image dont descend
  un conteneur, même arrêté, est gardée.

* **Scopes systemd `dsh-subprocess-*`** (#3226, [`reap_dsh_scopes`]) : sans
  la garde #490, dsh lance ses outils dans des scopes du gestionnaire
  utilisateur, hors du groupe et du cgroup du tour, qui survivent au tour.
  Un scope dont le processus dsh n'existe plus et dont tous les processus
  portent l'`AMEESH_TURN_ID` d'un tour clos de cet hôte est tué (SIGTERM puis
  SIGKILL) une heure après la fin du tour ; dsh vivant ou tour en cours :
  gardé ; attribution impossible : gardé et signalé (alerte `dsh_scope`).

* **Entrées de `/tmp` apparues pendant un tour** (L162 : clone de relecture,
  `--cacheDirectory` explicite, image `docker save`) : elles sont signalées
  (`tmp_orphan`) avec la commande à lancer. #222 : `/tmp` est commun à l'hôte,
  rien ne prouve quel tour les a créées ; elles restent NON ATTRIBUÉES et
  jamais supprimées tant qu'elles viennent d'apparaître. #9761 : après 24 h
  depuis le premier signalement, l'agent témoin du tour (`data.witness`) est
  nommé propriétaire PROVISOIRE pour le suivi ; il ne prouve pas l'auteur,
  donc il n'autorise aucune suppression. Seul un signalement attribué
  d'avant #222 est encore SUPPRIMÉ par
  le passage périodique si l'entrée est un enfant direct du `/tmp` du
  système, à l'utilisateur, la même que celle signalée (inode), attribuée à
  un agent du registre sans tour en cours, rien dedans n'a changé depuis
  `orphan_idle` (2 h, mtime ET ctime), aucun processus ne la tient, et aucune
  copie git dedans n'a de travail non commité ou non poussé
  (`orphan_cleanup: false` : jamais, par hôte).

Les worktrees liés découverts dans les dépôts des agents locaux rejoignent
le même suivi, avec un âge neuf (#2180). Les clones et dossiers sans Git
sont seulement signalés. Toute suppression dans un dossier géré passe par
[`_safe_rmtree`], qui refuse un chemin hors des dossiers gérés, un lien
symbolique, ou une racine sans marqueur `.ameesh-menage` ; dans `/tmp`, par
[`_remove_tmp_entry`], qui revérifie l'entrée juste avant.

Les dossiers gérés ne sont jamais en mémoire (L162) : une racine déclarée sur
un tmpfs est écartée au profit de `<état>/.menage/…`.

Tout est journalisé (`housekeeping_log`, migration 0045) et visible dans
`ameesh hosts` ; `ameesh menage [--apply]` montre ou déclenche un passage.
"""
from __future__ import annotations

import errno
import getpass
import hashlib
import json
import math
import os
import shlex
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from . import work_lifecycle as lifecycle
from . import build_artifacts
from . import platform
from . import resources as resources_mod
from . import storage

GIB = 1024 ** 3
MIB = 1024 ** 2

#: valeurs par défaut de `policy.housekeeping` (fiche Host)
DEFAULT_TMP_QUOTA = 4 * GIB          # par agent
DEFAULT_CACHE_QUOTA = 10 * GIB       # tous caches partagés de l'hôte
DEFAULT_TMPFS_ALERT = 0.6            # alerte (la contre-pression est à 0,8)
DEFAULT_ORPHAN_MIN_SIZE = 50 * MIB   # entrée de /tmp signalée au-delà
DEFAULT_EVENTS_QUOTA = 64 * MIB      # #2820 : flux events.jsonl d'un agent, avant rotation
#: #2820 : plus petit `events_quota` admis (la reprise du dernier tour en est
#: le quart)
MIN_EVENTS_QUOTA = 1 * MIB
#: âge minimal d'un fichier évincé (secondes) : jamais un fichier en écriture
EVICT_MIN_AGE_S = 3600.0
#: #11371 : âge minimal (secondes) d'un fichier du cache pip utilisateur
#: purgé (`pip_cache_root`) ; mesh-design, #11362 : 30 jours
DEFAULT_PIP_CACHE_AGE_S = 30 * 24 * 3600.0
#: #1665 : inactivité (secondes) d'un worktree orphelin (aucun lot nommé par
#: sa branche ou son dossier) avant que le ménage ne le retire s'il est
#: propre et poussé ; owner, 15/10/2026 14:50 (« fais en sorte que les agents
#: d'ameesh nettoient leurs worktrees »)
ORPHAN_WORKTREE_IDLE_S = 24 * 3600.0
#: âge minimal d'un worktree retiré (secondes, depuis son enregistrement ET
#: depuis la dernière modification de son dossier) : jamais un worktree neuf
WORKTREE_MIN_AGE_S = 3600.0
#: préfixe du détail d'un worktree apparu pendant un tour mais pas créé par
#: l'agent du tour (L73b) : suivi pour être vu, jamais retiré automatiquement
UNATTRIBUTED = "unattributed"
#: the same prefix as written before L232 (rows already stored)
UNATTRIBUTED_LEGACY = "non attribué"
#: #3266 : détail d'un worktree rattaché à son lot par le nom de son dossier
ATTRIBUTED_DETAIL = "attributed from the worktree name: lot #%s (assigned to %s)"
#: #3266 : le dossier nomme l'agent, mais aucun lot ne lui est assigné
OWNER_DETAIL = "owner from the worktree name: %s (lot not proved)"
#: borne d'un parcours de taille (fichiers) : au-delà, la taille est un minimum
WALK_LIMIT = 300_000
#: délai maximal d'une commande git (secondes)
GIT_TIMEOUT = 20.0
#: #3802 : budget d'un passage de ménage sur l'hôte (secondes). Passé ce
#: plafond, le passage abandonne sa phase au prochain point de contrôle, rend
#: le verrou `host-pass` et le dit. Sans lui, une phase qui accumule des
#: appels bornés (822 worktrees × plusieurs `git` à 20 s) tenait le verrou
#: des heures : agents-2, 26/10, 3 h 17, plus aucun ménage.
HOST_PASS_BUDGET_S = 15 * 60.0
#: #3802 : au-delà de ce temps de détention du verrou `host-pass`, un passage
#: SAUTÉ nomme le détenteur et lève l'alerte `housekeeping_blocked` (un
#: passage sain rend le verrou à son plafond ; un détenteur plus vieux est
#: bloqué, ou d'une version qui ne se borne pas).
HOST_PASS_ALERT_AFTER_S = HOST_PASS_BUDGET_S
#: #3802 : un blocage constaté n'est re-journalisé qu'à ce rythme, pour que le
#: journal dise l'épisode sans une ligne par passage sauté.
HOST_PASS_REFRESH_S = 3600.0
#: #3802 (B1) : part du budget du passage réservée aux phases qui suivent les
#: worktrees (clones, artefacts, conteneurs, volumes, scopes, /tmp, mesure).
#: La boucle des worktrees s'arrête quand le temps restant passe sous cette
#: réserve ; sans elle, un hôte à 298 worktrees refaisait les mêmes premiers
#: à chaque passage et les phases suivantes ne tournaient plus jamais.
HOST_PASS_RESERVE_S = 300.0
#: #4234 : plafond de la SEULE phase worktrees. Mesuré sur ameesh-agents-1
#: (484 worktrees suivis, 28/10/2026) : 394 s, soit 81 % d'une passe de 488 s ;
#: avec un passage toutes les 10 min, le verrou host-pass restait tenu presque
#: en permanence et une passe manuelle était presque toujours sautée. La phase
#: s'arrête à ce plafond et le curseur (#3802 B1) reprend les arbres suivants
#: au passage d'après ; le verrou est rendu au plus tard après ~3 min de
#: worktrees.
HOST_PASS_WORKTREES_BUDGET_S = 180.0
#: #10371 : plafond de la phase des clones d'état (trains, radar), dont le
#: parcours d'activité est profond ; elle suit la cadence du relevé d'artefacts
#: (toutes les 6 h), pas chaque passage court.
STATE_CLONES_BUDGET_S = 120.0
#: #3802 (B1) : clé réservée de l'état du verrou qui garde le curseur de
#: reprise des worktrees (dernier `(created_ts, id)` examiné), par mesh.
WORKTREES_CURSOR_KEY = "_worktrees_cursor"


class _PassExpired(Exception):
    """#3802 : the host pass reached its time budget at a checkpoint."""

    def __init__(self, phase: str):
        super().__init__(phase)
        self.phase = phase


class PassBudget:
    """The bounded time of one host pass and the trace of its phases (#3802).

    `check(name)` closes the previous phase, raises `_PassExpired` when the
    budget is gone and otherwise opens the next one; loops call `expired()`
    themselves and stop. Every external call takes `timeout(cap)`, so no
    single `git`, `docker` or `systemctl` can outlive the pass. `on_phase`
    lets the host lock say which phase its holder is in.
    """

    def __init__(self, seconds: float, clock=time.monotonic, on_phase=None):
        self.budget = max(0.0, float(seconds))
        self.clock = clock
        self.started = clock()
        self.deadline = self.started + self.budget
        self.phase = ""
        self.phase_started: float | None = None
        self.phases: list[dict] = []
        self.on_phase = on_phase
        self.timed_out = False
        #: lists of the pass (`entries`, `plan`, ...) kept reachable when a
        #: checkpoint raises out of `_run_pass`
        self.context: dict = {}

    def remaining(self) -> float:
        return max(0.0, self.deadline - self.clock())

    def timeout(self, cap: float) -> float:
        """The delay of one external call: `cap`, never past the budget."""
        return max(0.0, min(float(cap), self.remaining()))

    def expired(self) -> bool:
        return self.clock() >= self.deadline

    def reserved(self, seconds: float) -> bool:
        """True when no more than `seconds` remain: a phase that must leave
        room for the following ones stops there (#3802 B1)."""
        return self.remaining() <= max(0.0, float(seconds))

    def window(self, reserve: float = 0.0):
        """A view of this budget that ends `reserve` seconds earlier: the
        external calls of a removal or an archive cannot eat the reserve
        kept for the following phases (#3802 B1, cx2)."""
        return _BudgetWindow(self, reserve)

    def slice(self, seconds: float) -> "_BudgetSlice":
        """#4234 : une phase s'arrête à `seconds` au plus, sans consommer le
        budget des phases suivantes ; le passage garde son échéance."""
        return _BudgetSlice(self, seconds)

    def check(self, name: str) -> None:
        """Start phase `name`; raise when the budget is already spent, naming
        the phase it was spent in (the one that just ended)."""
        current = self.phase
        self.close_phase()
        if self.expired():
            self.timed_out = True
            raise _PassExpired(current or name)
        self.phase = name
        self.phase_started = self.clock()
        if self.on_phase is not None:
            self.on_phase(name)

    def close_phase(self) -> None:
        if self.phase_started is None:
            return
        end = self.clock()
        self.phases.append({"phase": self.phase,
                            "seconds": round(max(0.0, end - self.phase_started), 3)})
        self.phase = ""
        self.phase_started = None

    def summary(self) -> dict:
        self.close_phase()
        return {"budget_s": self.budget,
                "spent_s": round(max(0.0, self.clock() - self.started), 3),
                "timed_out": self.timed_out, "phases": list(self.phases)}


class _BudgetWindow:
    """`PassBudget` minus a reserve: same duck-typed interface (`remaining`,
    `expired`, `timeout`), used to bound the external calls of a removal or an
    archive (#3802 B1, cx2)."""

    def __init__(self, budget, reserve: float = 0.0):
        self.budget = budget
        self.reserve = max(0.0, float(reserve))

    def remaining(self) -> float:
        return max(0.0, self.budget.remaining() - self.reserve)

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def timeout(self, cap: float) -> float:
        return max(0.0, min(float(cap), self.remaining()))


class _BudgetSlice:
    """#4234 : la part du passage qu'une phase s'autorise (les worktrees).

    Le verrou `host-pass` était tenu ~8 min sur un hôte à ~480 worktrees : une
    passe toutes les 10 min, donc un traitement manuel presque toujours
    « skipped ». La boucle des worktrees s'arrête à sa propre échéance et le
    curseur reprend au passage suivant ; les appels externes de la phase sont
    bornés par le temps qui lui reste, jamais au-delà du passage (#3802)."""

    def __init__(self, budget: "PassBudget", seconds: float):
        self.budget = budget
        self.deadline = budget.clock() + max(0.0, float(seconds))

    def remaining(self) -> float:
        return max(0.0, min(self.budget.remaining(),
                            self.deadline - self.budget.clock()))

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def reserved(self, seconds: float) -> bool:
        return self.remaining() <= max(0.0, float(seconds))

    def timeout(self, cap: float) -> float:
        return max(0.0, min(float(cap), self.remaining()))

    def window(self, reserve: float = 0.0) -> _BudgetWindow:
        return _BudgetWindow(self, reserve)


def _phase_budget(budget: PassBudget | None, reserve_s: float = 0.0):
    """The `build_artifacts.Budget` of one phase: its own cap, never past
    the pass's remaining time (#3802), and never into `reserve_s`."""
    seconds = build_artifacts.PASS_BUDGET_S
    if budget is not None:
        seconds = min(seconds, max(0.0, budget.remaining() - reserve_s))
    return build_artifacts.Budget(seconds)


#: L162: idle time (seconds) after which a /tmp entry signaled with an agent
#: (before #222) is deleted (`policy.housekeeping.orphan_idle`)
DEFAULT_ORPHAN_IDLE_S = 2 * 3600.0
#: #8020 : âge minimal (secondes) d'un dossier `ameesh-*` / `nexlink-*` de
#: /tmp ou /dev/shm, sans processus qui le tient, avant que le balayage ne le
#: supprime (`policy.housekeeping.sweep_age`)
DEFAULT_SWEEP_AGE_S = 6 * 3600.0
#: #8020 : préfixes des dossiers balayés dans /tmp et /dev/shm (créés par les
#: agents eux-mêmes, pas par le code d'ameesh) ; ceux des projets sont lus aux
#: fiches du canon (`mesh_sweep_prefixes`), jamais écrits ici (#7660)
DEFAULT_SWEEP_PREFIXES = ("ameesh-",)
#: #8020 : sous-dossier temporaire d'un lot, sous le dossier de l'agent
LOT_TMP_PREFIX = "ameesh-lot-"
#: #8128 : longueur maximale PORTATIVE d'un chemin de socket AF_UNIX et marge
#: qu'un `TMPDIR` doit laisser sous cette borne aux noms que les outils
#: ajoutent (`multiprocessing` : `pymp-…/listener-…`). `sun_path` vaut 104
#: octets NUL compris sous Darwin et 108 sous Linux : on retient la plus
#: stricte (103 caractères), pour que l'alias tienne sur les deux plateformes.
#: `len(TMPDIR) + 40 <= 103`.
AF_UNIX_PATH_MAX = 103
LOT_TMP_SOCKET_MARGIN = 40
#: #8128 : racine courte des alias de `TMPDIR` par lot, sur disque et hors
#: /tmp et /dev/shm (sous le home, sinon sous l'état d'ameesh)
LOT_TMP_SHORT_DIR = ".t"
#: #8128 : alias court `<l><lot>-<empreinte de l'agent>` sous la racine courte
LOT_TMP_LINK_PREFIX = "l"
LOT_TMP_LINK_HASH = 6
LOT_TMP_LINK_RE = re.compile(r"^l\d+-[0-9a-f]{%d}$" % LOT_TMP_LINK_HASH)
#: #8020 : alerte de remplissage d'un tmpfs autre que le /tmp de l'hôte
#: (/dev/shm), en part du système de fichiers
DEFAULT_SHM_ALERT = 0.5
#: L162 : horizon des signalements relus par le passage (le journal en garde 30 j)
ORPHAN_LOOKBACK_S = 7 * 24 * 3600.0
#: #222: an unattributed /tmp entry, never deleted, is signaled again by the
#: periodic pass once its last line is this old, so that it stays in the 24 h
#: window of the alerts for as long as it exists
UNATTRIBUTED_REFRESH_S = 12 * 3600.0
#: #9761 : passé ce temps depuis le premier signalement, une entrée de /tmp
#: non attribuée reçoit un propriétaire PROVISOIRE pour le suivi, l'agent
#: témoin du tour qui l'a vue apparaître (`data.witness`, écrit depuis #222).
#: Le témoin ne prouve pas l'auteur : la garde d'inattribution #222 reste, et
#: aucune suppression ne s'appuie dessus. Sans cela, l'alerte n'avait ni
#: propriétaire ni fin.
TMP_WITNESS_OWNER_AFTER_S = 24 * 3600.0
#: #5858: a git work tree left out of the quota eviction is signaled when it
#: appears, then at most this often per path. Before, the same worktree was
#: written again at every turn end and every host pass (25 025 lines of
#: `tmp signaled` in 24 h on ameesh-agents-1), drowning the journal and the
#: orphan reading; the 24 h report keeps seeing it with this refresh.
WORKTREE_SIGNAL_REFRESH_S = 12 * 3600.0
#: #2493 : a temporary directory WITHOUT owner file of this mesh is never
#: deleted; it is re-signaled at most this often (one `tmp_unowned` alert per
#: path follows it), so the pass no longer repeats it in `skipped` every time
UNOWNED_REFRESH_S = 12 * 3600.0
#: #8516: a subtree this pass cannot remove (another owner, read-only
#: directory) is a stable fact, not a new event: its journal line is rewritten
#: at most this often instead of every pass (#5858's rule for worktrees).
UNREMOVABLE_REFRESH_S = 12 * 3600.0
#: L162 : nombre de plus grosses entrées de /tmp dites quand le tmpfs se remplit
TMP_TOP = 5
#: #1547 (N3) : conteneurs hors tour détaillés dans le relevé de ménage — le
#: journal garde le compte total (`others_total`), jamais une liste non bornée
OTHERS_TOP = 20
#: L73/#2003 : délai (secondes) d'ABSENCE CONTINUE, mesuré par les relevés
#: successifs du ménage, avant qu'un volume Docker DÉCLARÉ JETABLE
#: (`ameesh.bench=disposable`) ne soit récolté. L'âge de création n'en tient
#: pas lieu ; les volumes non déclarés ne sont jamais supprimés.
DEFAULT_DOCKER_VOLUME_IDLE_S = 24 * 3600.0
#: #2003 : volumes Docker non déclarés jetables détaillés dans le relevé — le
#: journal garde le compte total, jamais une liste non bornée (comme
#: `OTHERS_TOP`)
VOLUMES_TOP = 20
#: L162/L230 : début de la raison rendue quand l'OS ne dit pas qui tient une
#: entrée ; l'hôte qui a déclaré des processus illisibles sans doute
#: (`unreadable_ok`) repose alors la question avec son allow
HOLDERS_UNREADABLE = "holders unreadable"
#: #3396 : la clé du canon qui excuse un démon par son nom ; dite dans le plan
#: pour que l'opérateur sache quoi déclarer quand gpg-agent retient tout
UNREADABLE_OK_HINT = "policy.housekeeping.unreadable_ok if it is a daemon"
#: L162 : systèmes de fichiers en mémoire — jamais une racine gérée
MEMORY_FS = ("tmpfs", "ramfs")
#: L162 : l'action attendue quand le tmpfs se remplit (alertes, journal)
#: #8020 : le balayage supprime désormais les dossiers temporaires du mesh
#: abandonnés (âge + aucun processus), pas les autres entrées.
TMPFS_ACTION = ("expected action: delete what is no longer needed (one command per entry "
                "in `ameesh menage`); housekeeping sweeps %s "
                "directories unchanged for %s and held by no process, and otherwise "
                "deletes on its own only a signaled entry attributed before #222 "
                "(`tmp_orphan`); an entry older than 24 h is named with a provisional "
                "owner but never deleted; agents write in $TMPDIR, never directly in "
                "/tmp or /dev/shm")

#: dossier géré sous l'état d'ameesh (un nom d'agent ne commence jamais par
#: un point : pas de collision avec `<état>/<agent>`)
MANAGED_DIR = ".menage"
#: marqueur posé par ameesh à la racine d'un dossier qu'il gère
MARKER = ".ameesh-menage"
#: L219: owner file of an agent's temporary directory, next to it in the tmp
#: root (`.<agent>.owner`, never inside: the start of a session empties the
#: directory and the quota evicts its oldest files). It names the mesh that
#: created the directory (`mesh_key`).
OWNER_SUFFIX = ".owner"
#: L219: lock file of an agent's temporary directory, next to it (`flock`)
LOCK_SUFFIX = ".lock"
#: L219: directory of an agent whose homonym of another mesh owns
#: `<agent>`: `<agent>~<first ALT_LEN characters of the mesh key>`
ALT_SEP, ALT_LEN = "~", 8
#: L219: a directory without owner file (another mesh, or before L219) is
#: only touched after this long without any activity
UNOWNED_IDLE_S = 24 * 3600.0
#: L219: origin written in the owner file (after the key)
ORIGIN_CREATED, ORIGIN_ADOPTED = "created", "adopted"
#: L219: fallback directory of a turn that could not lock its own:
#: `<name>+<random>`, used once, deleted by the pass once idle
FALLBACK_SEP = "+"
#: L219: longest wait for the lock of a temporary directory at a turn start
#: (a pass holds it while deleting); past it the turn gets a fallback
#: directory. Emptying (exclusive) waits less: a live session of the agent
#: (`attach`) holds it shared, and then the directory is not emptied
LOCK_WAIT_S, CLEAR_WAIT_S = 30.0, 5.0
#: L219: fallback names tried before giving up
FALLBACK_TRIES = 5

#: caches partagés : nom du sous-dossier → variables d'environnement
CACHES = (
    ("npm", ("npm_config_cache",)),
    ("pnpm", ("npm_config_store_dir", "pnpm_config_store_dir")),
    ("yarn", ("YARN_CACHE_FOLDER",)),
)
XDG_CACHE = ("xdg", ("XDG_CACHE_HOME",))

#: états de lot qui terminent le cycle de vie des worktrees du lot
LOT_ENDED = lifecycle.COMPLETED
#: L230: of those, the lot states where the work reached main
LOT_MERGED = lifecycle.DELIVERED
#: L230: a worktree kept although its lot is merged is removed after this
KEPT_MERGED_GRACE_S = 24 * 3600.0

POLICY_KEYS = ("tmp_root", "cache_root", "tmp_quota", "cache_quota", "tmpfs_alert",
               "shm_alert", "redirect", "xdg_cache", "worktrees", "orphan_min_size",
               "orphan_cleanup", "orphan_idle", "sweep", "sweep_age",
               "deps", "deps_idle", "artifacts",
               "artifact_idle", "artifact_ended_idle", "unreadable_ok",
               "docker_orphan_volumes_alert",
               "docker_build_cache_alert", "docker_volumes", "docker_images",
               "docker_volume_idle",
               "events_quota", "former_mesh_keys", "dirty_worktree_after",
               "dirty_archive_retention", "pip_cache_root", "pip_cache_age")
#: racines refusées : le ménage n'y supprimerait que ses sous-dossiers, mais
#: un dossier partagé par tout le système n'est pas un dossier GÉRÉ
FORBIDDEN_ROOTS = ("/", "~", "/tmp", "/var/tmp", "/dev/shm", "/home", "/root")


# --------------------------------------------------------------------------
# politique (fiche Host, `policy.housekeeping`)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Policy:
    tmp_root: str | None = None
    cache_root: str | None = None
    tmp_quota: int = DEFAULT_TMP_QUOTA
    cache_quota: int = DEFAULT_CACHE_QUOTA
    tmpfs_alert: float = DEFAULT_TMPFS_ALERT
    #: #8020 : alerte de remplissage de /dev/shm (part du tmpfs)
    shm_alert: float = DEFAULT_SHM_ALERT
    docker_orphan_volumes_alert: int = 100
    docker_build_cache_alert: int = 20 * 1024 ** 3
    #: #2003 : récolter les volumes Docker DÉCLARÉS JETABLES par le mesh
    #: (`ameesh.bench=disposable`, `ameesh.lifetime=test`) ; `false` : aucun
    #: volume n'est supprimé
    docker_volumes: bool = True
    #: #4560 : récolter les images SANS TAG déclarées jetables par le mesh
    #: (`ameesh.lifetime=test`, posée par le shim sur les constructions d'un
    #: tour) et, #7081, toute image dangling sans étiquette du docker rootless
    #: de l'utilisateur ; `false` : aucune image n'est supprimée
    docker_images: bool = True
    #: #2003/#4560 : absence continue (secondes, mesurée par les relevés) avant
    #: cette récolte (volumes et images)
    docker_volume_idle: float = DEFAULT_DOCKER_VOLUME_IDLE_S
    redirect: bool = True
    xdg_cache: bool = False
    worktrees: bool = True
    orphan_min_size: int = DEFAULT_ORPHAN_MIN_SIZE
    #: L162 : supprimer les entrées de /tmp abandonnées par un tour
    orphan_cleanup: bool = True
    #: L162 : inactivité (secondes) avant cette suppression
    orphan_idle: float = DEFAULT_ORPHAN_IDLE_S
    #: #8020 : balayer /tmp et /dev/shm (les dossiers temporaires du mesh plus
    #: vieux que `sweep_age`, tenus par aucun processus) ; `false` : rien n'est
    #: supprimé par le balayage
    sweep: bool = True
    #: #8020 : âge (secondes) avant ce balayage
    sweep_age: float = DEFAULT_SWEEP_AGE_S
    #: #8020 : préfixes des dossiers balayés ; les projets viennent des fiches
    #: du canon (`mesh_sweep_prefixes`), jamais d'un nom de client écrit ici
    sweep_prefixes: tuple = DEFAULT_SWEEP_PREFIXES
    #: #248: node_modules shared per lockfile (npm wrapper, links, GC)
    deps: bool = True
    #: #248: idle time (seconds) before an unreferenced entry is deleted
    #: (#3746: 24 h, `deps.DEFAULT_DEPS_IDLE_S`)
    deps_idle: float = 24 * 3600.0
    #: L230: regenerable build dirs of idle worktrees (None: the defaults of
    #: `build_artifacts.DEFAULT_RULES`; empty: none deleted)
    artifacts: tuple | None = None
    #: L230: inactivity (seconds) of a worktree before its artifacts go
    artifact_idle: float = build_artifacts.DEFAULT_IDLE_S
    #: #3956: inactivity (seconds) of a worktree whose cited lots are ALL
    #: finished — shorter, since nothing rebuilds there; same guards (no open
    #: lot, no turn, no process inside) and the never-touch rule of a worktree
    #: that contains an agent's working directory still apply
    artifact_ended_idle: float = build_artifacts.DEFAULT_ENDED_IDLE_S
    #: L230/L162: names of the user's processes whose unreadability (not
    #: dumpable: capabilities, setuid) does not block a deletion — the build
    #: artifacts of an idle worktree, abandoned /tmp entries and the shared
    #: node_modules cache; empty by default, set per host in its Host card
    unreadable_ok: tuple = ()
    #: #2820 : taille du flux `events.jsonl` d'un agent au-delà de laquelle il
    #: tourne au début du tour suivant (`events_rotation`)
    events_quota: int = DEFAULT_EVENTS_QUOTA
    #: #3277 : anciennes clés de CE mesh sur cet hôte (une route vers la même
    #: base, avant un changement de DSN : #532, 10.77.0.1:5432 → pgbouncer) ;
    #: leurs dossiers temporaires sont à nous, `housekeeping_stale` les range
    former_mesh_keys: tuple = ()
    #: #3728 : un worktree d'un lot fini depuis plus longtemps que cela (et
    #: inactif autant), gardé pour des fichiers modifiés ou non suivis, est
    #: archivé puis retiré ; None (non déclaré) : jamais, il reste gardé
    dirty_worktree_after: float | None = None
    #: #3728 : durée de conservation de ces archives ; None : aucun archivage
    dirty_archive_retention: float | None = None
    #: #2180: discovery roots derived from Host work_root/work_roots, never
    #: deletion roots. Not a separate housekeeping setting.
    worktree_roots: tuple = ()
    #: #11371 : cache pip de l'utilisateur (`~/.cache/pip`), purgé des
    #: fichiers plus vieux que `pip_cache_age` ; racine explicite, jamais
    #: déduite du HOME : None (non déclaré) = aucune purge
    pip_cache_root: str | None = None
    pip_cache_age: float = DEFAULT_PIP_CACHE_AGE_S
    #: provenance de chaque clé déclarée (identifiant du canon)
    origin: dict = field(default_factory=dict, compare=False)

    def as_dict(self) -> dict:
        return {key: getattr(self, key) for key in POLICY_KEYS}


def _path_problem(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return "empty path"
    text = value.strip()
    if "{" in text or "}" in text:
        return "templates not allowed"
    if not (text.startswith("/") or text.startswith("~")):
        return "absolute path (or ~) expected"
    if os.path.normpath(text) in FORBIDDEN_ROOTS or text.rstrip("/") in FORBIDDEN_ROOTS:
        return "directory shared by the system (%s): choose a dedicated subdirectory" % text
    return None


def parse_policy(raw) -> tuple[dict, list[str], list[str]]:
    """(clés valides, problèmes, clés inconnues) de `policy.housekeeping`."""
    if not isinstance(raw, dict):
        return {}, ["mapping expected"], []
    parsed: dict = {}
    problems: list[str] = []
    for key in ("tmp_root", "cache_root", "pip_cache_root"):
        if raw.get(key) is None:
            continue
        problem = _path_problem(raw[key])
        if problem:
            problems.append("`%s`: %s" % (key, problem))
        else:
            parsed[key] = raw[key].strip()
    for key in ("tmp_quota", "cache_quota", "orphan_min_size", "docker_build_cache_alert"):
        if raw.get(key) is None:
            continue
        octets = resources_mod.parse_bytes(raw[key])
        if octets is None:
            problems.append("`%s`: size in bytes expected (e.g. 4GiB)" % key)
        else:
            parsed[key] = octets
    if raw.get("events_quota") is not None:
        octets = resources_mod.parse_bytes(raw["events_quota"])
        if octets is None or octets < MIN_EVENTS_QUOTA:
            problems.append("`events_quota`: size of at least 1MiB expected (e.g. 64MiB)")
        else:
            parsed["events_quota"] = octets
    if raw.get("docker_orphan_volumes_alert") is not None:
        count = raw["docker_orphan_volumes_alert"]
        if type(count) is not int or count <= 0:
            problems.append("`docker_orphan_volumes_alert`: positive integer expected")
        else:
            parsed["docker_orphan_volumes_alert"] = count
    if raw.get("tmpfs_alert") is not None:
        part = resources_mod.parse_fraction(raw["tmpfs_alert"])
        if part is None:
            problems.append("`tmpfs_alert`: fraction expected (0 < x <= 1, or \"60%\")")
        else:
            parsed["tmpfs_alert"] = part
    if raw.get("shm_alert") is not None:
        part = resources_mod.parse_fraction(raw["shm_alert"])
        if part is None:
            problems.append("`shm_alert`: fraction expected (0 < x <= 1, or \"50%\")")
        else:
            parsed["shm_alert"] = part
    for key in ("orphan_idle", "deps_idle", "artifact_idle", "artifact_ended_idle",
                "docker_volume_idle", "dirty_worktree_after", "dirty_archive_retention",
                "sweep_age", "pip_cache_age"):
        if raw.get(key) is None:
            continue
        seconds = parse_idle(raw[key])
        if seconds is None:
            problems.append("`%s`: duration expected (e.g. 2h, 90m, 7200)" % key)
        else:
            parsed[key] = seconds
    if raw.get("artifacts") is not None:
        rules, problem = build_artifacts.parse_rules(raw["artifacts"])
        if rules is None:
            problems.append("`artifacts` : %s" % problem)
        else:
            parsed["artifacts"] = tuple(str(r) for r in rules)
    if raw.get("unreadable_ok") is not None:
        names, problem = build_artifacts.parse_names(raw["unreadable_ok"])
        if names is None:
            problems.append("`unreadable_ok` : %s" % problem)
        else:
            parsed["unreadable_ok"] = names
    if raw.get("former_mesh_keys") is not None:
        keys = raw["former_mesh_keys"]
        if not isinstance(keys, list) or not all(
                isinstance(k, str) and re.fullmatch(r"[0-9a-f]{16}", k) for k in keys):
            problems.append("`former_mesh_keys`: list of 16-hex mesh keys expected "
                            "(the owner files of `.menage/tmp`)")
        else:
            parsed["former_mesh_keys"] = tuple(sorted(set(keys)))
    for key in ("redirect", "xdg_cache", "worktrees", "orphan_cleanup", "sweep", "deps",
                "docker_volumes", "docker_images"):
        if raw.get(key) is None:
            continue
        if not isinstance(raw[key], bool):
            problems.append("`%s`: boolean expected" % key)
        else:
            parsed[key] = raw[key]
    unknown = sorted(str(k) for k in set(raw) - set(POLICY_KEYS))
    return parsed, problems, unknown


def parse_idle(value) -> float | None:
    """Durée d'inactivité (L162) : secondes (nombre), ou texte « 2h », « 90m »,
    « 1d » ; None si illisible ou non positive."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    from . import stagnation  # import tardif : pas de cycle
    try:
        return stagnation.parse_duration(str(value))
    except ValueError:
        return None


def _declared_names(value) -> tuple:
    """#8020 : les noms d'une déclaration de canon, ou rien.

    `naming.projects` est un mapping, `projects:` et `agents` des listes ; un
    canon mal formé (valeur scalaire, objet de test, Mock) ne doit jamais
    faire lever `effective` : seule une forme dict/liste/tuple (ou ensemble)
    rend des noms, tout le reste ne rend rien — on balaie moins, jamais autre
    chose."""
    if isinstance(value, dict):
        return tuple(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(value)
    return ()


def mesh_sweep_prefixes(canons) -> tuple:
    """#8020 : les préfixes des dossiers temporaires du mesh, lus au canon.

    Le préfixe d'ameesh lui-même, puis un `<projet>-` par projet DÉCLARÉ dans
    les fiches Agent (`projects:`/`team:`) ou `naming.projects` du canon : les
    répertoires sont créés hors du code (`mktemp -d`), le cœur n'a donc aucun
    nom de client à écrire (#7660). Un canon illisible — ou une déclaration
    d'une autre forme qu'un mapping ou une liste — ne rend que le préfixe
    d'ameesh : on balaie moins, jamais autre chose."""
    prefixes = set(DEFAULT_SWEEP_PREFIXES)
    for canon in canons or ():
        naming = getattr(canon, "naming", None)
        for project in _declared_names(getattr(naming, "projects", None)):
            name = str(project).strip()
            if name and "/" not in name:
                prefixes.add(name + "-")
        for agent in _declared_names(getattr(canon, "agents", ())):
            for project in _declared_names(
                    getattr(agent, "effective_projects", ())):
                name = str(project).strip()
                if name and "/" not in name:
                    prefixes.add(name + "-")
    return tuple(sorted(prefixes))


def sweep_prefixes_label(policy: Policy) -> str:
    """#8020 : les préfixes balayés, pour une alerte ou un journal."""
    return " / ".join("`%s*`" % prefix for prefix in policy.sweep_prefixes)


def effective(canons, host: str) -> Policy:
    """Politique de ménage de `host` d'après toutes les fiches Host des canons.

    Chemins et booléens : la première fiche qui les déclare (canon par défaut
    d'abord). Quotas, taille de signalement et seuil d'alerte : le plus strict
    (le plus bas), comme les limites physiques de L43. L162 : la suppression
    des entrées de /tmp abandonnées est coupée dès qu'UNE fiche la coupe, et
    l'inactivité exigée est la plus longue. L230: `artifact_idle` too, the
    longest, et `artifact_ended_idle` (#3956) de même. #3728 :
    `dirty_worktree_after` et `dirty_archive_retention`
    aussi, les plus longs (garder plus longtemps est le choix prudent). #8020 :
    le balayage est coupé dès qu'une fiche le coupe, son âge est le plus long
    et son seuil d'alerte /dev/shm le plus bas ; ses préfixes sont ceux des
    projets déclarés au canon, jamais un nom écrit dans le cœur."""
    values: dict = {}
    origin: dict = {}
    roots: set[str] = set()
    canons = tuple(canons or ())
    for canon in canons:
        fiche = canon.host(host) if hasattr(canon, "host") else None
        host_policy = getattr(fiche, "policy", None)
        declared = getattr(host_policy, "housekeeping", None) or {}
        for template in [getattr(host_policy, "work_root", None),
                         *(getattr(host_policy, "work_roots", None) or {}).values()]:
            if not template:
                continue
            path = os.path.expanduser(template)
            if "{agent}" in path:
                path = os.path.dirname(path.split("{agent}", 1)[0] + "x")
            path = os.path.abspath(path)
            if path not in (*FORBIDDEN_ROOTS, os.path.expanduser("~")):
                roots.add(path)
        label = getattr(canon, "id", "") or "?"
        for key, value in declared.items():
            if key not in POLICY_KEYS:
                continue
            if key == "former_mesh_keys":
                # #3277 : une clé déclarée par une fiche est une ancienne route
                # de ce mesh : l'union des fiches
                values[key] = tuple(sorted(set(values.get(key, ())) | set(value)))
                origin.setdefault(key, label)
                continue
            if key not in values:
                values[key], origin[key] = value, label
            elif key in ("tmp_quota", "cache_quota", "orphan_min_size", "tmpfs_alert",
                         "shm_alert",
                         "docker_orphan_volumes_alert", "docker_build_cache_alert",
                         "events_quota") \
                    and value < values[key]:
                values[key], origin[key] = value, label
            elif (key in ("orphan_idle", "deps_idle", "artifact_idle",
                          "artifact_ended_idle", "docker_volume_idle",
                          "dirty_worktree_after", "sweep_age",
                          "dirty_archive_retention", "pip_cache_age")
                     and value > values[key]) or \
                    (key in ("orphan_cleanup", "sweep", "deps", "docker_volumes",
                             "docker_images") and value is False
                     and values[key] is not False):
                values[key], origin[key] = value, label
    values["sweep_prefixes"] = mesh_sweep_prefixes(canons)
    return Policy(origin=origin, worktree_roots=tuple(sorted(roots)), **values)


def disabled(env=None) -> bool:
    """`AMEESH_HOUSEKEEPING=off` : ni redirection, ni ménage (échappatoire)."""
    value = (env if env is not None else os.environ).get("AMEESH_HOUSEKEEPING", "")
    return value.strip().lower() in ("off", "0", "none", "non")


# --------------------------------------------------------------------------
# dossiers gérés
# --------------------------------------------------------------------------

def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def in_memory(path: str) -> bool:
    """`path` (existant ou non) est-il sur un système de fichiers en mémoire
    (tmpfs) ? Faux si on ne sait pas le dire (L162)."""
    try:
        mount = platform.mount_of(path)
    except Exception:  # lecture des montages impossible : on ne devine pas
        return False
    return bool(mount) and mount[1] in MEMORY_FS


def _disk_root(declared: str | None, default: str) -> str:
    """La racine déclarée, sauf si elle est en mémoire alors que le défaut
    (sous l'état d'ameesh) ne l'est pas : un dossier géré vit sur disque (L162,
    le /tmp en tmpfs de 12 Go plein le 2026-10-11 a bloqué tous les tours)."""
    if not declared:
        return default
    chosen = _expand(declared)
    if in_memory(chosen) and not in_memory(default):
        return default
    return chosen


def declared_root_refused(cfg, policy: Policy) -> list[str]:
    """Les racines déclarées écartées parce qu'en mémoire (pour le rapport)."""
    out = []
    for key, effective_root in (("tmp_root", tmp_root(cfg, policy)),
                                ("cache_root", cache_root(cfg, policy))):
        declared = getattr(policy, key)
        if declared and _expand(declared) != effective_root:
            out.append("%s %s in memory (tmpfs): set aside, %s used"
                       % (key, declared, effective_root))
    return out


def tmp_root(cfg, policy: Policy) -> str:
    return _disk_root(policy.tmp_root, os.path.join(cfg.state_dir, MANAGED_DIR, "tmp"))


def cache_root(cfg, policy: Policy) -> str:
    return _disk_root(policy.cache_root, os.path.join(cfg.state_dir, MANAGED_DIR, "cache"))


def agent_tmp(cfg, policy: Policy, agent: str) -> str:
    """The agent's temporary directory for THIS mesh (L219: `tmp_name`)."""
    troot = tmp_root(cfg, policy)
    return os.path.join(troot, tmp_name(troot, agent, mesh_key(cfg)))


def cache_names(policy: Policy) -> list[tuple[str, tuple[str, ...]]]:
    return list(CACHES) + ([XDG_CACHE] if policy.xdg_cache else [])


#: gestionnaires de paquets dont le cache est partagé (le titre de leur
#: processus les nomme : « npm install … », « pnpm add … »)
PACKAGE_MANAGERS = ("npm", "pnpm", "yarn")


def package_managers_running() -> set[str]:
    """#3293: les gestionnaires de paquets qui tournent sur l'hôte, d'après le
    titre de leur processus (`process.title` : `npm install …`, tronqué à 15
    caractères par le noyau). Un relevé illisible est un doute : tous sont
    dits en cours, et rien n'est évincé sous un tour."""
    try:
        rows = platform.process_table()
    except Exception:  # noqa: BLE001 - un passage de ménage ne lève jamais
        return set(PACKAGE_MANAGERS)
    found: set[str] = set()
    for row in rows:
        head = (row.get("name") or "").strip().split(" ", 1)[0].lower()
        if head in PACKAGE_MANAGERS:
            found.add(head)
    return found


def _conninfo_fields(dsn: str) -> dict[str, str]:
    """The fields of a DSN, URI or key=value, following libpq's rules (quotes
    and backslashes, percent-encoding, query parameters, several hosts). Pure
    Python: the psql driver runs without psycopg, and the key must not depend
    on the driver."""
    from urllib.parse import parse_qsl, unquote

    fields: dict[str, str] = {}
    if re.match(r"postgres(?:ql)?://", dsn):
        rest = dsn.split("://", 1)[1]
        rest, _, query = rest.partition("?")
        netloc, _, path = rest.partition("/")
        netloc = netloc.rpartition("@")[2]
        hosts, ports = [], []
        for item in netloc.split(","):
            m = re.fullmatch(r"(\[[^\]]*\]|[^:]*)(?::(.*))?", item)
            hosts.append(unquote(m.group(1).strip("[]")))
            ports.append(unquote(m.group(2) or ""))
        if any(hosts):
            fields["host"] = ",".join(hosts)
        if any(ports):
            fields["port"] = ",".join(ports)
        if path:
            fields["dbname"] = unquote(path)
        fields.update(parse_qsl(query, keep_blank_values=True))
        return fields
    pos, n = 0, len(dsn)
    while True:
        while pos < n and dsn[pos].isspace():
            pos += 1
        if pos >= n:
            return fields
        m = re.compile(r"([^=\s]+)\s*=\s*").match(dsn, pos)
        if not m:
            return fields
        pos, value, quoted = m.end(), [], False
        if pos < n and dsn[pos] == "'":
            pos, quoted = pos + 1, True
        while pos < n:
            ch = dsn[pos]
            if ch == "\\" and pos + 1 < n:
                value.append(dsn[pos + 1])
                pos += 2
                continue
            if (quoted and ch == "'") or (not quoted and ch.isspace()):
                pos += 1
                break
            value.append(ch)
            pos += 1
        fields[m.group(1)] = "".join(value)


def _dsn_where(dsn: str) -> str:
    """Where a DSN points (host, hostaddr, port, dbname), whatever its form
    (URI, key=value, query parameters)."""
    fields = _conninfo_fields(dsn)
    # host names are case-insensitive, socket paths are not
    host = ",".join(h if h.startswith(("/", "@")) else h.lower()
                    for h in (fields.get("host") or "").split(","))
    return "%s|%s|%s|%s" % (host, fields.get("hostaddr") or "",
                            fields.get("port") or "5432", fields.get("dbname") or "")


def mesh_key(cfg) -> str:
    """L219: identity of the mesh (database and schema) shared by its runners:
    a hash of host, hostaddr, port and database of the DSN (never user,
    password or options) and of the schema. Two meshes of one host that share the state
    directory have two keys."""
    import hashlib

    where = _dsn_where(str(getattr(cfg, "dsn", "") or ""))
    text = "%s|%s" % (where, getattr(cfg, "schema", "") or "public")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def owner_file(troot: str, agent: str) -> str:
    return os.path.join(troot, ".%s%s" % (agent, OWNER_SUFFIX))


def lock_file(troot: str, name: str) -> str:
    return os.path.join(troot, ".%s%s" % (name, LOCK_SUFFIX))


def _owner_lines(troot: str, name: str) -> list[str]:
    try:
        with open(owner_file(troot, name), encoding="utf-8") as fh:
            return fh.read().split()
    except OSError:
        return []


def read_owner(troot: str, name: str) -> str | None:
    """The mesh key written for the temporary directory `name`, or None."""
    lines = _owner_lines(troot, name)
    return lines[0] if lines else None


def created_by(troot: str, name: str, key: str) -> bool:
    """L219: true if the mesh `key` CREATED the directory `name` (owner file
    `<key> created`). One it adopted (found without owner file) is never
    emptied by a new session: it may hold another mesh's files."""
    return _owner_lines(troot, name)[:2] == [key, ORIGIN_CREATED]


def _write_owner(troot: str, name: str, key: str, origin: str) -> None:
    path = owner_file(troot, name)
    tmp = "%s.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("%s %s\n" % (key, origin))
    os.replace(tmp, path)


def tmp_name(troot: str, agent: str, key: str) -> str:
    """L219: name of `agent`'s temporary directory in `troot` for the mesh
    `key`: the agent's name, unless a homonymous agent of another mesh owns
    it — then `<agent>~<key prefix>` (never shared, never taken over)."""
    owner = read_owner(troot, agent)
    if owner is None or owner == key:
        return agent
    return "%s%s%s" % (agent, ALT_SEP, key[:ALT_LEN])


def tmp_agent(name: str, key: str) -> str:
    """The agent of a directory name of this mesh (`tmp_name` reversed,
    fallback suffix included)."""
    name = name.split(FALLBACK_SEP, 1)[0]
    suffix = "%s%s" % (ALT_SEP, key[:ALT_LEN])
    return name[:-len(suffix)] if name.endswith(suffix) else name


def tmp_lock(troot: str, name: str, *, exclusive: bool, timeout: float = 0.0):
    """L219: lock of the temporary directory `name` (flock on a file NEXT to
    it), shared during a turn, exclusive to empty, evict or delete it.
    Returns the open file (closing it releases the lock), None if not obtained within
    `timeout` seconds. The lock file is checked to be still the one at its
    path once locked (a deletion may have unlinked it meanwhile)."""
    import fcntl

    path = lock_file(troot, name)
    deadline = time.monotonic() + max(0.0, timeout)
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    while True:
        try:
            fh = open(path, "a+")
        except OSError:
            return None
        try:
            fcntl.flock(fh.fileno(), mode | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
            continue
        try:
            same = os.fstat(fh.fileno()).st_ino == os.stat(path).st_ino
        except OSError:
            same = False
        if same:
            return fh
        fh.close()


def last_activity(path: str, budget: PassBudget | None = None) -> float | None:
    """Latest mtime or ctime (an extraction keeps old mtimes) of `path` and
    of everything under it, at any depth; None if the walk is incomplete
    (unreadable entry, mount point, too many entries, pass budget reached):
    what was not seen is never judged idle."""
    scan = scan_activity(path, budget=budget)
    return float(scan["latest"]) if scan["complete"] and scan["latest"] is not None else None


def _ensure_root(root: str) -> None:
    os.makedirs(root, mode=0o700, exist_ok=True)
    marker = os.path.join(root, MARKER)
    if not os.path.exists(marker):
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("directory managed by ameesh (L73): its content may be deleted "
                     "by housekeeping\n")


def _managed(root: str) -> bool:
    return os.path.isfile(os.path.join(root, MARKER)) and not os.path.islink(root)


def _shims_wanted(cfg) -> bool:
    from . import containers as containers_mod
    return containers_mod.runtime_binary(getattr(cfg, "container_runtime", "none") or "none") \
        is not None


@dataclass
class TmpHold:
    """L219: an agent's temporary directory held for a turn or a session:
    its path, and the shared lock (`tmp_lock`) to close at the end."""

    path: str
    lock: object
    entries: list = field(default_factory=list)

    def release(self) -> None:
        if self.lock is not None:
            self.lock.close()
            self.lock = None

    def exclusive_now(self) -> bool:
        """Turn the shared lock into the exclusive one without waiting: false
        if another holder of the shared lock remains (a runner taking over
        the lease). On failure the lock may be lost (flock converts by
        releasing first): only for the end of the hold."""
        import fcntl

        if self.lock is None:
            return False
        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True


def hold_tmp(cfg, policy: Policy, agent: str, *, new_session: bool) -> TmpHold:
    """L219: the agent's temporary directory, locked (shared) for a turn.

    A new session empties it under the exclusive lock, and only if THIS mesh
    created it (never a homonym's of another mesh, never one adopted without
    owner file). The shared lock only waits for a pass deleting or evicting
    (exclusive, the time of an rm); if it cannot be had within
    `LOCK_WAIT_S`, the turn gets a fresh fallback directory, never an
    unlocked one (fallback names are tried `FALLBACK_TRIES` times, then
    OSError). The owner file is only written under the exclusive lock, and
    the name and owner are checked again once the lock is held; the lock is
    then turned into the shared one."""
    import fcntl

    troot, key = tmp_root(cfg, policy), mesh_key(cfg)
    _ensure_root(troot)
    entries: list = []
    lock, name, exclusive = None, "", False
    for _attempt in range(3):          # a homonym of another mesh may claim it meanwhile
        name = tmp_name(troot, agent, key)
        # the owner is only written under the exclusive lock: two meshes
        # starting a homonym at once never both see it free
        claim = new_session or read_owner(troot, name) is None
        lock = tmp_lock(troot, name, exclusive=True, timeout=CLEAR_WAIT_S) if claim else None
        exclusive = lock is not None
        if lock is None:
            lock = tmp_lock(troot, name, exclusive=False, timeout=LOCK_WAIT_S)
        if lock is None:
            break
        # checked again under the lock: the name is still ours, and an
        # unowned one is only taken under the exclusive lock
        if tmp_name(troot, agent, key) == name \
                and (exclusive or read_owner(troot, name) is not None):
            break
        lock.close()
        lock = None
    if lock is None:
        import secrets
        base = name
        for _attempt in range(FALLBACK_TRIES):
            name = "%s%s%s" % (base, FALLBACK_SEP, secrets.token_hex(3))
            lock = tmp_lock(troot, name, exclusive=True)
            if lock is not None and read_owner(troot, name) is None:
                break
            if lock is not None:
                lock.close()
                lock = None
        if lock is None:
            raise OSError("L219: no lockable temporary directory for %s in %s"
                          % (agent, troot))
        exclusive = True
    mine = os.path.join(troot, name)
    created = not os.path.isdir(mine)
    os.makedirs(mine, mode=0o700, exist_ok=True)
    if read_owner(troot, name) is None:            # under the exclusive lock (above)
        _write_owner(troot, name, key, ORIGIN_CREATED if created else ORIGIN_ADOPTED)
    elif new_session and not created and exclusive and created_by(troot, name, key):
        # #2704 : une application lancée depuis ce dossier (AppImage extraite)
        # peut le tenir hors tour ; la vider la ferait crasher. On la garde et
        # on le dit, plutôt que de supprimer sous un processus vivant.
        held = tmp_user_holder(mine)
        if held:
            entries.append({"kind": "tmp", "action": "held", "path": mine,
                            "agent": agent,
                            "detail": "new session: %s (not emptied)" % held})
        else:
            freed = _clear_dir(mine, troot)
            if freed:
                entries.append({"kind": "tmp", "action": "deleted", "path": mine,
                                "bytes": freed, "agent": agent,
                                "detail": "new session: temporary directory emptied"})
    fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
    # a resumed session writes nothing at first: the pass must not see it idle
    try:
        os.utime(mine)
    except OSError:
        pass
    return TmpHold(path=mine, lock=lock, entries=entries)


def lot_tmp_name(lot) -> str:
    """#8020 : nom du sous-dossier temporaire d'un lot (`ameesh-lot-<id>`),
    vide si `lot` n'est pas un identifiant numérique."""
    ident = str(lot or "").strip().lstrip("#")
    return LOT_TMP_PREFIX + ident if ident.isdigit() else ""


def _short_path_ok(path: str) -> bool:
    """#8128 : `path` laisse la marge AF_UNIX sous la borne du noyau."""
    return len(os.fsencode(path)) + LOT_TMP_SOCKET_MARGIN <= AF_UNIX_PATH_MAX


def lot_tmp_link_roots(cfg) -> list[str]:
    """#8128 : racines courtes candidates pour l'alias de `TMPDIR` d'un lot.

    D'abord `<home>/.t/<mesh>`, puis `<état>/.t/<mesh>` : hors `/tmp` et
    `/dev/shm`, sur disque (vérifié à la création), et assez courtes pour
    laisser la marge AF_UNIX. Le sous-dossier par mesh empêche deux meshes
    d'un même utilisateur de partager leurs alias."""
    key = mesh_key(cfg)[:8]
    home = os.path.expanduser("~")
    roots = []
    if home and home != "~":              # pas de home résolu : l'état suffit
        roots.append(os.path.join(home, LOT_TMP_SHORT_DIR, key))
    roots.append(os.path.join(str(cfg.state_dir), LOT_TMP_SHORT_DIR, key))
    out: list[str] = []
    for root in roots:
        root = os.path.abspath(root)
        if root not in out:
            out.append(root)
    return out


def lot_tmp_link_name(agent: str, ident: str) -> str:
    """#8128 : nom stable et court de l'alias d'un lot pour un agent."""
    digest = hashlib.sha256(("%s|%s" % (agent, ident)).encode("utf-8")).hexdigest()
    return "%s%s-%s" % (LOT_TMP_LINK_PREFIX, ident, digest[:LOT_TMP_LINK_HASH])


def existing_lot_tmp_link(cfg, agent: str, ident: str) -> str:
    """#8128 : alias court existant de ce lot pour cet agent, sinon ""."""
    name = lot_tmp_link_name(agent, ident)
    for root in lot_tmp_link_roots(cfg):
        link = os.path.join(root, name)
        if os.path.islink(link):
            return link
    return ""


def _ensure_short_root(root: str) -> bool:
    """#8128 : crée et vérifie la racine courte privée (0700, à nous, sur
    disque). Un lien symbolique, un propriétaire étranger ou un tmpfs la font
    écarter (l'appelant essaie la candidate suivante)."""
    base = os.path.dirname(root)
    if not base or in_memory(base):
        return False
    for directory in (base, root):
        try:
            st = os.lstat(directory)
        except FileNotFoundError:
            try:
                os.mkdir(directory, 0o700)
            except FileExistsError:
                pass
            except OSError:
                return False
            try:
                st = os.lstat(directory)
            except OSError:
                return False
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            return False
        if st.st_uid != os.getuid():
            return False
        if st.st_mode & 0o077:
            try:
                os.chmod(directory, 0o700)
                st = os.lstat(directory)
            except OSError:
                return False
            if st.st_mode & 0o077:
                return False
    if in_memory(root):
        return False
    marker = os.path.join(root, MARKER)
    if not os.path.exists(marker):
        try:
            with open(marker, "x", encoding="utf-8") as fh:
                fh.write("ameesh short lot temporary aliases (#8128); "
                         "dangling links may be removed by housekeeping\n")
        except FileExistsError:
            pass
        except OSError:
            return False
    return True


def _publish_lot_link(link: str, target: str) -> bool:
    """#8128 : publie `link -> target` sans écraser une entrée qui n'est pas
    un lien (remplacement atomique d'un ancien lien)."""
    try:
        st = os.lstat(link)
    except FileNotFoundError:
        st = None
    except OSError:
        return False
    if st is not None:
        if not stat.S_ISLNK(st.st_mode):
            return False
        try:
            if os.readlink(link) == target:
                return True
        except OSError:
            return False
    temporary = "%s.%d.%d" % (link, os.getpid(), time.time_ns())
    try:
        os.symlink(target, temporary)
        os.replace(temporary, link)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return False
    try:
        return stat.S_ISLNK(os.lstat(link).st_mode) and os.readlink(link) == target
    except OSError:
        return False


def short_lot_tmp(cfg, agent: str, ident: str, target: str) -> str:
    """#8128 : alias court du dossier temporaire réel `target` d'un lot.

    Rend le chemin court, ou "" quand aucune racine candidate ne tient la
    marge AF_UNIX (l'appelant garde alors le chemin long de #8020 ; la
    ceinture de `freeze-checks` reste le filet de #8124)."""
    name = lot_tmp_link_name(agent, ident)
    for root in lot_tmp_link_roots(cfg):
        link = os.path.join(root, name)
        if not _short_path_ok(link):
            continue
        if not _ensure_short_root(root):
            continue
        if _publish_lot_link(link, target):
            return link
    return ""


def remove_lot_tmp_link(cfg, agent: str, ident: str, target: str = "") -> str:
    """#8128 : retire l'alias court d'un lot (seulement s'il pointe encore
    `target`, quand elle est donnée). Rend le lien retiré, sinon ""."""
    name = lot_tmp_link_name(agent, ident)
    for root in lot_tmp_link_roots(cfg):
        link = os.path.join(root, name)
        try:
            st = os.lstat(link)
        except OSError:
            continue
        if not stat.S_ISLNK(st.st_mode):
            continue
        try:
            dest = os.readlink(link)
        except OSError:
            continue
        if not os.path.isabs(dest):
            continue
        if target:
            try:
                if os.path.realpath(dest) != os.path.realpath(target):
                    continue
            except OSError:
                continue
        try:
            os.unlink(link)
            return link
        except OSError:
            continue
    return ""


def sweep_lot_links(cfg, *, dry_run: bool = False) -> dict:
    """#8128 : retire les alias courts dont la cible n'existe plus.

    Ne touche qu'aux racines marquées par ameesh et aux noms d'alias de lot
    (`l<id>-<empreinte>`) : un lien ordinaire ou une cible encore présente
    reste. `dry_run` remplit `plan` sans rien retirer. Rend `entries`
    (journal), `plan` (essai) et `skipped`."""
    entries: list[dict] = []
    plan: list[dict] = []
    skipped: list[str] = []
    for root in lot_tmp_link_roots(cfg):
        if not _managed(root) or os.path.islink(root):
            continue
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            if not LOT_TMP_LINK_RE.match(name):
                continue
            link = os.path.join(root, name)
            try:
                st = os.lstat(link)
            except OSError:
                continue
            if not stat.S_ISLNK(st.st_mode):
                continue
            try:
                dest = os.readlink(link)
            except OSError:
                continue
            if not os.path.isabs(dest) or os.path.lexists(dest):
                continue
            if dry_run:
                plan.append({"kind": "tmp", "action": "suppression",
                             "path": link, "bytes": 0,
                             "detail": "dangling short lot temporary alias"})
                continue
            try:
                os.unlink(link)
            except OSError as exc:
                skipped.append("short lot temporary link %s kept: %s"
                               % (link, exc.strerror or type(exc).__name__))
                continue
            entries.append({"kind": "tmp", "action": "deleted", "path": link,
                            "bytes": 0,
                            "detail": "dangling short lot temporary alias removed"})
    return {"entries": entries, "plan": plan, "skipped": skipped}


def turn_env(cfg, policy: Policy, agent: str, base_env: dict, *,
             hold: TmpHold | None = None, lot=None) -> dict:
    """Variables à poser dans l'environnement d'un tour (crée les dossiers).

    `TMPDIR`/`TMP`/`TEMP` sont toujours redirigés (c'est l'objet du lot) vers
    le dossier de l'agent, SUR DISQUE (L162 : une racine déclarée en tmpfs est
    écartée) : le harnais et tous ses enfants en héritent — Node
    (`os.tmpdir()`, donc le cache de Jest), Python, Go, Rust, et le client
    docker/podman (podman y copie ses images). Une variable de cache déjà
    posée dans `base_env` est respectée. L219 : le dossier est celui de
    `hold` (verrouillé pour le tour) ; sans `hold`, il est pris puis relâché
    aussitôt (préparation, tests).

    #8020 : quand le tour porte UN lot, les trois variables pointent vers
    `<dossier de l'agent>/ameesh-lot-<id>`, créé ici et gardé d'un tour à
    l'autre du même lot. Ce sous-dossier reste sous la racine gérée (donc sur
    disque, L162) ; il est supprimé à la fin du lot (`cleanup_lot_dirs`) ou à
    l'arrêt de l'agent pour un lot déjà terminé ; un lot ouvert le garde,
    borné par `tmp_quota`. Un tour sans lot garde le dossier de l'agent, comme
    avant.

    #8128 : le sous-dossier du lot est atteint par un **alias court** sous
    `<home>/.t/<mesh>/l<lot>-<empreinte>` (ou, à défaut, sous
    `<état>/.t/<mesh>`), pour que `len(TMPDIR) + 40 <= 103` et qu'une socket
    AF_UNIX du forkserver tienne. L'alias est un lien vers le dossier géré :
    le quota, le verrou, la lecture des processus et les copies Git de #8020
    restent donc inchangés. Sans racine candidate qui tienne la marge,
    `TMPDIR` garde le chemin long de #8020 (la ceinture de `freeze-checks`,
    #8124, est alors le filet)."""
    if not policy.redirect or disabled(base_env):
        return {}
    if hold is None:
        hold = hold_tmp(cfg, policy, agent, new_session=False)
        hold.release()
    croot = cache_root(cfg, policy)
    _ensure_root(croot)
    mine = hold.path
    lot_name = lot_tmp_name(lot)
    if lot_name:
        real = os.path.join(mine, lot_name)
        os.makedirs(real, mode=0o700, exist_ok=True)
        mine = short_lot_tmp(cfg, agent, lot_name[len(LOT_TMP_PREFIX):], real) or real
    out = {"TMPDIR": mine, "TMP": mine, "TEMP": mine,
           "AMEESH_TMPDIR": mine, "AMEESH_CACHE_DIR": croot}
    for name, variables in cache_names(policy):
        if any(base_env.get(v) for v in variables):
            continue
        directory = os.path.join(croot, name)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        for variable in variables:
            out[variable] = directory
    if _shims_wanted(cfg):
        # L73 : `docker|podman run|create` d'un tour portent ses étiquettes
        from . import containers as containers_mod
        out.update(containers_mod.install_shims(
            os.path.join(cfg.state_dir, MANAGED_DIR, "bin"),
            base_env.get("PATH") or os.defpath))
    if policy.deps:
        # #248: `npm ci` links the node_modules shared per lockfile; no
        # install in a review worktree
        from . import deps as deps_mod
        out.update(deps_mod.install_shim(
            os.path.join(cfg.state_dir, MANAGED_DIR, deps_mod.SHIM_DIR),
            out.get("PATH") or base_env.get("PATH") or os.defpath))
    return out


def cleanup_lot_dirs(cfg, policy: Policy, *, agents=None, db=None, host: str = "",
                     running=(), ended_only: bool = True, lot_state=None,
                     now: float | None = None, dry_run: bool = False,
                     reason: str = "closed") -> dict:
    """#8020 : retire les dossiers temporaires `ameesh-lot-<id>` des agents.

    `agents` (noms) restreint le balayage ; None les prend tous. Un dossier
    n'est retiré que si son agent n'est pas en tour (verrou exclusif du
    dossier temporaire, ou `running`), qu'aucun processus ne le tient (cwd,
    fichier ouvert, ligne de commande ; illisible = doute, rien n'est retiré),
    qu'aucune copie Git n'y porte de travail non sauvé (`tmp_git_work` :
    gardé et signalé, les worktrees liés prouvés saufs étant détachés), et —
    `ended_only` — que l'état de son lot est terminal (`LOT_ENDED`) :
    `lot_state(lot)` le dit, sinon la base (`db`). Un lot en cours garde son
    dossier d'un tour à l'autre ; `ended_only=False` ne vaut que pour un
    retrait d'agent décidé, jamais pour un simple redémarrage. `dry_run` rend
    le plan sans rien supprimer.

    Retire aussi, quand `dry_run` est faux, les alias courts de #8128 dont la
    cible a disparu (et l'alias d'un lot dont le dossier vient d'être retiré).

    Rend `entries` (journal), `plan` (essai), `skipped`, `bytes` libérés et
    `dirs` retirés."""
    entries: list[dict] = []
    plan: list[dict] = []
    skipped: list[str] = []
    deleted: list[dict] = []
    total = 0
    troot = tmp_root(cfg, policy)
    links = sweep_lot_links(cfg, dry_run=dry_run)
    entries.extend(links["entries"])
    plan.extend(links["plan"])
    skipped.extend(links["skipped"])
    if not os.path.isdir(troot) or not _managed(troot):
        return {"entries": entries, "plan": plan, "skipped": skipped,
                "bytes": 0, "dirs": deleted}
    key = mesh_key(cfg)
    wanted = set(agents) if agents is not None else None
    now = time.time() if now is None else float(now)
    for name in sorted(os.listdir(troot)):
        if name == MARKER:
            continue
        adir = os.path.join(troot, name)
        if not os.path.isdir(adir) or os.path.islink(adir):
            continue
        if read_owner(troot, name) != key:
            continue                  # L219 : le dossier d'un autre mesh n'est pas à nous
        agent = tmp_agent(name, key)
        if wanted is not None and agent not in wanted:
            continue
        try:
            children = sorted(os.listdir(adir))
        except OSError:
            continue
        lots = []
        for child in children:
            ident = child[len(LOT_TMP_PREFIX):] if child.startswith(LOT_TMP_PREFIX) else ""
            if ident.isdigit():
                lots.append((ident, os.path.join(adir, child)))
        if not lots:
            continue
        if agent in set(running or ()):
            skipped.append("lot temp of %s kept: in turn" % agent)
            continue
        lock = None if dry_run else tmp_lock(troot, name, exclusive=True)
        if not dry_run and lock is None:
            skipped.append("lot temp of %s kept: in turn (lock held)" % agent)
            continue
        try:
            for ident, path in lots:
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    continue
                if ended_only:
                    try:
                        state = (lot_state(ident) if lot_state is not None
                                 else _lot_state(db, ident) if db is not None else None)
                    except Exception:       # état illisible : doute, on garde
                        state = None
                    if state not in LOT_ENDED:
                        continue
                held = tmp_holder(path, allow=policy.unreadable_ok)
                if not held:
                    # #8128 : un processus peut ne nommer que l'alias court
                    # (ligne de commande) ; le dossier réel est le même.
                    link = existing_lot_tmp_link(cfg, agent, ident)
                    if link:
                        held = tmp_holder(link, allow=policy.unreadable_ok)
                if held:
                    skipped.append("lot temp %s kept: %s" % (path, held))
                    continue
                # #8020 (B1) : ce dossier est le `TMPDIR` du lot ; un agent y
                # clone et commite. Une copie Git qui porte du travail non
                # poussé garde le dossier (mêmes gardes que le balayage), sinon
                # seules les copies prouvées sauves sont détachées avant le rm.
                copies, git_doubt = _git_copies_report(path)
                if git_doubt:
                    plan.append({"kind": "tmp", "path": path, "agent": agent,
                                 "action": "garde", "bytes": size_of(path),
                                 "detail": "git copies not fully inspected (%s)"
                                           % git_doubt})
                    skipped.append("lot temp %s kept: git copies not fully inspected (%s)"
                                   % (path, git_doubt))
                    continue
                work = tmp_git_work(path, build_artifacts.rules_of(policy.artifacts),
                                    report=(copies, git_doubt),
                                    allow=policy.unreadable_ok)
                if work:
                    command = tmp_recovery_command(path, report=(copies, git_doubt))
                    plan.append({"kind": "tmp", "path": path, "agent": agent,
                                 "action": "garde", "bytes": size_of(path),
                                 "detail": "git work to keep — %s ; inspect with: %s"
                                           % (work, command)})
                    skipped.append("lot temp %s kept: git work — %s ; inspect with: %s"
                                   % (path, work, command))
                    continue
                size = size_of(path)
                plan.append({"kind": "tmp", "path": path, "agent": agent,
                             "action": "suppression", "bytes": size,
                             "detail": "lot #%s %s" % (ident, reason)})
                if dry_run:
                    continue
                if copies:
                    ok, error, _repos = recover_tmp_git_copies(
                        path, report=(copies, git_doubt))
                    if not ok:
                        skipped.append("lot temp %s kept: git copy removal refused — %s"
                                       % (path, error))
                        continue
                try:
                    freed = _safe_rmtree(path, troot)
                except (OSError, RefusedDeletion) as exc:
                    freed = int(getattr(exc, "freed", 0) or 0)
                    total += freed
                    cause = getattr(exc, "cause", exc)
                    cause_text = _cause_text(cause)
                    if os.path.lexists(path):
                        left = size_of(path)
                        detail = ("lot #%s %s: deletion failed: %s"
                                  % (ident, reason, cause_text))
                        if left:
                            detail += "; %s left" % resources_mod.fmt_value("q", left)
                        skipped.append("lot temp %s kept: deletion failed — %s"
                                       % (path, cause_text))
                        entries.append({"kind": "tmp", "action": "failed", "path": path,
                                        "bytes": freed, "agent": agent,
                                        "detail": detail})
                        continue
                    freed = max(freed, size)
                if os.path.lexists(path):
                    # #11071 : jamais « deleted » tant que le chemin est présent.
                    skipped.append("lot temp %s kept: still present after deletion" % path)
                    entries.append({"kind": "tmp", "action": "failed", "path": path,
                                    "bytes": freed, "agent": agent,
                                    "detail": "lot #%s %s: deletion failed: path "
                                              "still present" % (ident, reason)})
                    continue
                total += freed
                alias = remove_lot_tmp_link(cfg, agent, ident, target=path)
                deleted.append({"path": path, "lot": ident, "bytes": freed})
                entries.append({"kind": "tmp", "action": "deleted", "path": path,
                                "bytes": freed, "agent": agent,
                                "detail": "lot #%s %s: per-lot temporary directory "
                                          "removed%s" % (ident, reason,
                                                         "; short alias removed"
                                                         if alias else "")})
        finally:
            if lock is not None:
                lock.close()
    return {"entries": entries, "plan": plan, "skipped": skipped,
            "bytes": total, "dirs": deleted}


# --------------------------------------------------------------------------
# tailles, éviction et suppression sûre
# --------------------------------------------------------------------------

def _used_bytes(st) -> int:
    """#500 r3 (codex P2) : octets qu'un fichier occupe réellement.

    Toujours `st_blocks * 512` : un 0 rapporté veut dire 0 (fichier vide ou
    entièrement creux), jamais « inconnu » — l'ancien repli sur `st_size`
    comptait un fichier creux d'1 To à sa taille logique, le faisait évincer
    lui et tout ce qui le suivait. Sur une plateforme qui ne rapporte pas
    `st_blocks` (Windows), la taille logique est la seule mesure."""
    blocks = getattr(st, "st_blocks", None)
    if blocks is None or platform.is_windows():
        return st.st_size
    return blocks * 512


def _mount_points(root: str) -> set | None:
    """#500 r5 (codex P1 r4) : les points de montage SOUS la racine gérée,
    lus dans `/proc/self/mountinfo` (champ 5, `platform.mountinfo`). Un bind
    mount d'un dossier extérieur, sur le MÊME système de fichiers, garde le
    même `st_dev` : la table des montages est le seul moyen de le voir.

    Rend `None` quand la table est illisible sur Linux : fail-closed, la
    descente et l'élagage sont refusés (on ne peut pas distinguer un dossier
    monté d'un dossier géré). Hors Linux, ensemble vide : pas de mountinfo, la
    frontière reste `st_dev`."""
    if not platform.is_linux():
        return set()
    entries = platform.mountinfo()
    if not entries:
        return None          # Linux a toujours au moins « / » : table illisible
    real = os.path.realpath(root).rstrip(os.sep) or os.sep
    prefix = real if real.endswith(os.sep) else real + os.sep
    out: set = set()
    for entry in entries:
        point = str(entry.get("point") or "").rstrip(os.sep) or os.sep
        if point != real and point.startswith(prefix):
            out.add(point)
    return out


def _is_mount_point(directory: str, mounts: set | None) -> bool:
    """#500 r5 : `directory` est un point de montage de `mounts` (comparaison
    de chemins : on ne `stat` pas un dossier qu'un montage peut cacher).

    #500 r6 (codex P1 r5) : `mounts` ne contient que des chemins canoniques
    (mountinfo) ; `normpath` ne résout pas un ancêtre symbolique (`/state` →
    `/disk/state`), donc la marche par `/state/...` ne verrait pas le montage.
    Comparaison sur `realpath` : un dossier dont l'ancêtre est un lien est vu
    comme le montage qu'il cache."""
    if not mounts:
        return False
    return os.path.realpath(directory) in mounts


def _files(top: str, limit: int | None = None, *, state: dict | None = None,
           protect_git: bool = False, device: int | None = None,
           mounts: set | None = None, budget: PassBudget | None = None,
           collect_links: bool = True):
    """(chemin, taille, mtime, stat) des fichiers sous `top`, sans suivre les
    liens ni changer de système de fichiers ; s'arrête à `limit` entrées
    comptées — fichiers rendus ET dossiers à ouvrir (#530) — (défaut
    `WALK_LIMIT`) et le dit alors dans `state["truncated"]` si `state` est
    fourni.

    #500 : les octets d'un même inode (liens durs) ne comptent qu'une fois ;
    la taille est celle des blocs occupés (`_used_bytes`). Avec `state`, tous
    les noms de l'inode vus par la marche sont gardés dans `state["links"]`
    (l'éviction les retire tous avant de compter les octets, #500 r6).
    #530 : la racine et chaque dossier empilé consomment le budget comme un
    fichier, sinon un arbre de 10 001 dossiers se parcourait entièrement avec
    `WALK_LIMIT = 3`.
    Avec `protect_git`, un dossier qui porte un marqueur git est reconnu AVANT
    d'en lister les fichiers et n'est pas parcouru : sa racine est ajoutée à
    `state["protected"]`, donc le sous-arbre n'est jamais évincé, même quand
    la marche s'arrête à `limit` avant de l'avoir atteint.

    #500 r3 (codex P1) : `device` (le `st_dev` de la racine gérée) est exigé
    pour chaque entrée — un point de montage apparu dans le dossier n'est ni
    parcouru ni compté. Le `stat` de l'entrée est rendu avec la taille, pour
    que l'éviction le revérifie juste avant l'unlink.

    #500 r5 (codex P1 r4) : `mounts` (`_mount_points`) nomme les points de
    montage SOUS la racine gérée — un bind mount d'un dossier extérieur garde
    le même `st_dev` ; un tel dossier n'est ni parcouru ni compté, et il est
    ajouté à `state["protected"]` (marqueur `mount`)."""
    limit = WALK_LIMIT if limit is None else limit
    if device is None:
        try:
            device = os.lstat(top).st_dev
        except OSError:
            return
    count = 1                          # #530 : la racine se consomme aussi
    seen: set = set()
    stack = [top]
    while stack:
        current = stack.pop()
        if _is_mount_point(current, mounts):
            if state is not None:
                state.setdefault("protected", []).append(
                    {"path": current, "marker": "mount"})
            continue
        if protect_git:
            marker = _git_marker(current)
            if marker is not None:
                if state is not None:
                    state.setdefault("protected", []).append(
                        {"path": marker[1], "marker": marker[0]})
                continue
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if count >= limit or (budget is not None and budget.expired()):
                        # #530 : budget épuisé alors que des entrées restent à
                        # lire : la liste est partielle. #3802 : le budget du
                        # passage arrête de même un parcours trop long.
                        if state is not None:
                            state["truncated"] = True
                            if budget is not None and budget.expired():
                                state["budget_reached"] = True
                            state.setdefault("truncated_paths", []).append(top)
                        return
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_dev != device:  # #500 r3: mount point, never crossed
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
                        count += 1       # #530 : un dossier à ouvrir se consomme
                        continue
                    inode = (st.st_dev, st.st_ino)
                    # #500 r6 (codex P2 r5): every name of the inode seen by
                    # the walk is kept, so the eviction can remove them all
                    # before counting the bytes (a link left behind means the
                    # bytes were not freed).
                    names = state.setdefault("links", {}).setdefault(inode, []) \
                        if state is not None and collect_links else None
                    if names is not None:
                        names.append(entry.path)
                    if inode in seen:            # #500: hard link, counted once
                        continue
                    seen.add(inode)
                    count += 1
                    yield entry.path, _used_bytes(st), st.st_mtime, st
        except OSError:
            continue


def size_of(path: str, limit: int | float = WALK_LIMIT,
            budget: PassBudget | None = None, *, state: dict | None = None) -> int:
    """Octets occupés sous `path` (fichier ou dossier), bornés à `limit`
    entrées comptées (#530 : fichiers et dossiers) et au budget du passage
    (#3802) ; 0 si illisible, un minimum si le parcours s'arrête.
    `state` rend la troncature explicite sans stocker tous les noms de liens ;
    une limite infinie retire le plafond d'entrées, pas le budget de temps."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return _used_bytes(st)
    return sum(size for _p, size, _m, _st in _files(
        path, limit, budget=budget, state=state, collect_links=False))


def _in_subtree(path: str, directory: str) -> bool:
    """#500 r5 : `path` est `directory` lui-même ou l'un de ses descendants
    (frontière de chemin, sans `stat`)."""
    directory = directory.rstrip(os.sep)
    return path == directory or path.startswith(directory + os.sep)


def _located_in(path: str, root: str) -> bool:
    """Vrai si `path` lui-même (pas sa cible, s'il est un lien) est sous
    `root`, sans être `root` ni son marqueur."""
    real_root = os.path.realpath(root).rstrip("/") or "/"
    parent = os.path.realpath(os.path.dirname(os.path.abspath(path)))
    name = os.path.basename(os.path.abspath(path))
    if not name or name in (".", "..") or (parent == real_root and name == MARKER):
        return False
    return parent == real_root or parent.startswith(real_root + "/")


class RefusedDeletion(RuntimeError):
    """Suppression refusée : hors des dossiers gérés."""


class StaleCandidate(Exception):
    """#500 r3 : le candidat n'est plus ce que l'énumération a vu — contenu
    remplacé ou disparu, marqueur `.git` apparu dans un dossier ouvert, ou
    dossier sorti du système de fichiers de la racine. Il est sauté, sans être
    compté (ni évincé, ni irrécupérable). `path` est le dossier à protéger
    (marqueur git, montage) ou le candidat lui-même ; `reason` dit lequel."""

    def __init__(self, path: str, reason: str):
        super().__init__("%s: %s" % (reason, path))
        self.path = path
        self.reason = reason


class DeletionFailed(OSError):
    """#11071 : le chemin reste présent (au moins en partie) après une
    tentative de suppression. `freed` est ce qui a réellement été retiré,
    `remaining` ce qui reste ; `cause` porte l'erreur d'origine."""

    def __init__(self, path: str, cause, *, freed: int = 0, remaining: int = 0):
        super().__init__("deletion failed (%s): %s" % (_cause_text(cause), path))
        self.path = path
        self.cause = cause
        self.freed = freed
        self.remaining = remaining


def _cause_text(cause) -> str:
    if isinstance(cause, BaseException):
        return (getattr(cause, "strerror", None) or str(cause)
                or type(cause).__name__)
    return str(cause)


def _remove_entry_at(parent_fd: int, name: str, errors: list, *, uid: int) -> None:
    """Retire l'entrée `name` du dossier ouvert `parent_fd`, sans jamais
    suivre de lien : toute la descente reste ancrée sur des descripteurs de
    dossier ouverts (`O_NOFOLLOW | O_DIRECTORY`), ce qui résiste au
    remplacement d'un dossier par un lien pendant le retrait (#11071, revue).
    Les entrées de ce compte sont rendues inscriptibles avant le retrait ;
    les échecs vont dans `errors` et la marche continue pour retirer ce qui
    peut l'être."""
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as exc:
        errors.append((name, exc))
        return
    if stat.S_ISDIR(st.st_mode):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                         | os.O_CLOEXEC, dir_fd=parent_fd)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                # entrée remplacée par un lien ou un fichier : retirer
                # l'entrée elle-même, jamais sa cible.
                try:
                    os.unlink(name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
                except OSError as exc2:
                    errors.append((name, exc2))
            else:
                errors.append((name, exc))
            return
        try:
            try:
                fst = os.fstat(fd)
                mode = stat.S_IMODE(fst.st_mode)
                if fst.st_uid == uid and (mode & 0o700) != 0o700:
                    os.fchmod(fd, mode | 0o700)
            except OSError as exc:
                errors.append((name, exc))
            try:
                names = os.listdir(fd)
            except OSError as exc:
                errors.append((name, exc))
                names = []
            for child in names:
                _remove_entry_at(fd, child, errors, uid=uid)
        finally:
            os.close(fd)
        try:
            os.rmdir(name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            errors.append((name, exc))
        return
    if stat.S_ISREG(st.st_mode) and st.st_uid == uid:
        mode = stat.S_IMODE(st.st_mode)
        if (mode & stat.S_IWUSR) == 0:
            try:
                os.chmod(name, mode | stat.S_IWUSR, dir_fd=parent_fd,
                         follow_symlinks=False)
            except OSError:
                pass
    try:
        os.unlink(name, dir_fd=parent_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        errors.append((name, exc))


def _remove_owned(path: str, *, errors: list | None = None) -> int:
    """Retire `path` après avoir rendu inscriptibles (chmod u+w) nos entrées
    (dossiers et fichiers), sans suivre de lien et ancré sur le descripteur
    de son dossier parent. Rend les octets réellement libérés ; les échecs
    vont dans `errors` (`(chemin, OSError)`). Un chemin encore présent après
    la tentative n'est jamais compté comme supprimé."""
    if not os.path.lexists(path):
        return 0
    before = size_of(path)
    caught = [] if errors is None else errors
    parent, name = os.path.split(os.path.normpath(path))
    if not name:
        caught.append((path, OSError("refusing to remove a filesystem root")))
    else:
        try:
            parent_fd = os.open(parent or ".", os.O_RDONLY | os.O_DIRECTORY
                                | os.O_CLOEXEC)
        except OSError as exc:
            caught.append((path, exc))
        else:
            try:
                _remove_entry_at(parent_fd, name, caught, uid=os.getuid())
            finally:
                os.close(parent_fd)
    left = size_of(path) if os.path.lexists(path) else 0
    return max(0, before - left)


def _safe_rmtree(path: str, root: str) -> int:
    """Supprime `path` s'il est DANS une racine gérée (marqueur présent) ;
    rend les octets réellement libérés. Un lien symbolique est retiré, jamais
    suivi ; jamais la racine elle-même ni son marqueur, jamais un chemin hors
    d'elle. Les entrées de ce compte sont rendues inscriptibles avant le
    retrait (#11071). Lève `DeletionFailed` si le chemin reste présent, avec
    la cause et les octets réellement libérés."""
    if not _managed(root):
        raise RefusedDeletion("%s is not a directory managed by ameesh" % root)
    if not _located_in(path, root):
        raise RefusedDeletion("%s is outside %s" % (path, root))
    errors: list = []
    freed = _remove_owned(path, errors=errors)
    if os.path.lexists(path):
        cause = errors[0][1] if errors else OSError("path still present after deletion")
        raise DeletionFailed(path, cause, freed=freed,
                             remaining=size_of(path))
    return freed


def _clear_dir(directory: str, root: str) -> int:
    """Vide `directory` (géré) sans le supprimer ; rend les octets libérés."""
    freed = 0
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    for name in names:
        try:
            freed += _safe_rmtree(os.path.join(directory, name), root)
        except DeletionFailed as exc:
            freed += exc.freed
        except (OSError, RefusedDeletion):
            continue
    return freed


def _prune_empty_dirs(top: str, device: int | None = None, *,
                      mounts: set | None = None,
                      limit: int | None = None) -> None:
    """#500 r3 : retire les dossiers vidés par une éviction, du plus profond au
    plus haut, sans traverser un point de montage. Un dossier dont le `st_dev`
    n'est pas celui de la racine gérée (`device`) est laissé en place, lui et
    son sous-arbre : `os.rmdir` échoue de toute façon sur un point de montage,
    mais on ne l'ouvre même pas.

    #500 r4 (codex P2 r3) : un dossier porteur d'un marqueur git — et tout son
    sous-arbre — n'est ni parcouru ni retiré : une éviction ne doit pas vider
    l'intérieur d'un arbre de travail protégé.

    #500 r5 (codex P1 r4) : `mounts` (`_mount_points`) nomme les points de
    montage sous la racine gérée ; aucun n'est parcouru ni retiré, même quand
    le bind mount garde le `st_dev` de la racine.

    #530 : au plus `limit` dossiers ouverts (défaut `WALK_LIMIT`), la racine
    comprise. Passé ce budget, l'élagage ne liste ni n'ouvre plus de dossier :
    les dossiers déjà empilés restent candidats au `rmdir` (ils sont vides ou
    non), les autres sont laissés en place. L'élagage est un nettoyage de
    confort, jamais une condition de l'éviction."""
    limit = WALK_LIMIT if limit is None else limit
    if device is None:
        try:
            device = os.lstat(top).st_dev
        except OSError:
            return
    visited = 1                          # #530 : la racine compte
    stack = [(top, False)]
    while stack:
        current, post = stack.pop()
        if post:
            if current != top and not _git_protected(current) \
                    and not _is_mount_point(current, mounts):
                try:
                    os.rmdir(current)    # échoue si le dossier n'est pas vide
                except OSError:
                    pass
            continue
        if _git_protected(current) or _is_mount_point(current, mounts):
            continue         # arbre de travail ou montage : ni entré ni élagué
        stack.append((current, True))
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if visited >= limit:
                        break            # #530 : budget épuisé, on n'ouvre plus
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode) and st.st_dev == device:
                        stack.append((entry.path, False))
                        visited += 1
        except OSError:
            continue


def _git_marker(directory: str) -> tuple[str, str] | None:
    """#500 : le marqueur git d'un dossier, lu AVANT d'en lister les fichiers :
    `("root", dossier)` pour un clone (`.git` est un dossier) ou un worktree
    lié (`.git` est un fichier dont le `gitdir:` existe) ; `("symlink",
    dossier)` pour un `.git` qui est un lien symbolique — jamais suivi, le
    sous-arbre est protégé par prudence et signalé ; None sinon, dont un
    worktree dont le gitdir a disparu (il est évincable, comme avant).
    La règle est celle de `_git_marker_at`, lue ici relativement au chemin."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(directory, flags)
    except OSError:
        return None
    try:
        marker = _git_marker_at(fd, directory)
    finally:
        os.close(fd)
    return (marker, directory) if marker else None


def _git_marker_at(fd: int, directory: str) -> str | None:
    """#500 r3 : le marqueur git du dossier ouvert `fd` (« root », « symlink »,
    ou None), avec la MÊME règle que le scan : un `.git` régulier dont le
    `gitdir:` a disparu n'est pas un marqueur (le worktree mort reste
    évincable), un `.git` illisible est protecteur (fail-closed). Lu
    relativement au descripteur, sans repasser par le chemin : un dossier
    remplacé entre le scan et l'unlink ne peut pas tromper ce contrôle."""
    try:
        st = os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        return "symlink"               # illisible : protecteur, jamais suivi
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if stat.S_ISDIR(st.st_mode):
        return "root"
    if not stat.S_ISREG(st.st_mode):
        return None
    marker_fd = None
    try:
        marker_fd = os.open(".git", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                            dir_fd=fd)
        with os.fdopen(marker_fd, encoding="utf-8", errors="replace") as fh:
            marker_fd = None           # fdopen owns it from here
            line = fh.readline(4096).strip()
    except OSError:
        return "symlink"               # illisible : protecteur
    finally:
        if marker_fd is not None:
            os.close(marker_fd)
    if not line.startswith("gitdir:"):
        return None
    gitdir = os.path.join(directory, line[len("gitdir:"):].strip())
    return "root" if os.path.isdir(gitdir) else None


def _git_protected(directory: str) -> bool:
    """#500 r4 (codex P2 r3) : `_prune_empty_dirs` doit laisser intact un
    sous-arbre protégé par un marqueur git. Même règle que le scan
    (`_git_marker_at` : un worktree mort reste évincable) ; fail-closed, un
    dossier qu'on ne peut pas ouvrir n'est pas élagué."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(directory, flags)
    except OSError:
        return True
    try:
        return _git_marker_at(fd, directory) is not None
    finally:
        os.close(fd)


def _check_open_dir(fd: int, directory: str, device: int | None) -> None:
    """#500 r3 : le dossier ouvert `fd` est-il encore dans la racine gérée —
    même système de fichiers (`device`), aucun marqueur `.git` apparu ? Sinon
    `StaleCandidate` : on n'évince rien dans ce sous-arbre."""
    if device is not None:
        try:
            current = os.fstat(fd).st_dev
        except OSError:
            current = None
        if current != device:
            raise StaleCandidate(directory, "mount point")
    if _git_marker_at(fd, directory):
        raise StaleCandidate(directory, "git marker")


def _unlink_in_root(path: str, root: str, *, expected=None,
                    device: int | None = None) -> bool:
    """#500 : retire `path` relativement à `root` : chaque composant est ouvert
    avec `O_DIRECTORY|O_NOFOLLOW`, puis `os.unlink(nom, dir_fd=fd)`. Un dossier
    parent remplacé par un lien symbolique entre la vérification `_located_in`
    et la suppression ne peut donc plus faire sortir la suppression de la
    racine gérée (ELOOP/ENOTDIR, l'appelant reclasse le fichier). Lève OSError
    aussi si `path` n'est pas sous `root`.

    #500 r3 (codex P1) : juste avant l'unlink, `os.stat(nom, dir_fd=fd,
    follow_symlinks=False)` est comparé à `expected` (`(st_dev, st_ino,
    st_mtime_ns, st_size)` du scan) ; toute différence, un `.git` apparu dans
    un dossier ouvert, ou un dossier dont le `st_dev` n'est plus celui de la
    racine (`device`) lève `StaleCandidate` au lieu de supprimer.

    #530 (codex r2 P2) : rend True quand l'allocation de l'inode est
    réellement libérée — `st_nlink == 1` au contrôle frais, donc le nom retiré
    était le dernier. False quand un autre lien dur garde l'inode (ou sans
    `expected`, faute de preuve) : l'appelant ne crédite alors aucun octet.

    Résiduels, hors modèle de menace : un montage substitué APRÈS ce contrôle
    demanderait des droits de montage ; un dossier parent déplacé hors de la
    racine après son ouverture demanderait un processus malveillant de même
    UID dans le TMPDIR de l'agent (comme #414) ; de même, un lien dur créé
    entre ce `stat` et l'unlink peut faire créditer des octets encore
    occupés — la suppression, elle, reste dans la racine."""
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    parts = [part for part in rel.split(os.sep) if part]
    if not parts or any(part == os.pardir for part in parts):
        raise OSError("path outside the managed root: %s" % path)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(root, flags)
    freed = False
    try:
        opened = root
        _check_open_dir(fd, opened, device)
        for part in parts[:-1]:
            following = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = following
            opened = os.path.join(opened, part)
            _check_open_dir(fd, opened, device)
        if expected is not None:
            target = os.path.join(root, *parts)
            try:
                st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            except OSError:
                raise StaleCandidate(target, "gone") from None
            if (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size) != (
                    expected.st_dev, expected.st_ino, expected.st_mtime_ns,
                    expected.st_size):
                raise StaleCandidate(target, "changed")
            freed = st.st_nlink == 1      # #530: dernier nom de l'inode ?
        os.unlink(parts[-1], dir_fd=fd)
    finally:
        os.close(fd)
    return freed


def _dir_writable(path: str, writable: dict) -> bool:
    """#762: `path`'s directory lets us unlink it (cached by directory).

    Unlike the ownership test of `_removable`, this is what the kernel
    enforces: an unlink in a directory we may not write is refused whatever
    the file's owner."""
    parent = os.path.dirname(path)
    if parent not in writable:
        writable[parent] = os.access(parent, os.W_OK | os.X_OK)
    return writable[parent]


def _removable(path: str, uid: int | None, writable: dict) -> bool:
    """#500: this pass can unlink `path`: owned by us (any owner when the
    platform has no uid) and its directory writable (cached in `writable`)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if uid is not None and st.st_uid != uid:
        return False
    return _dir_writable(path, writable)


def _user_cache_problem(root: str) -> str:
    """#11371 : contrat de propriété d'un cache utilisateur purgé sans
    marqueur `.ameesh-menage` : vrai dossier (pas un lien), à notre UID, sans
    écriture pour le groupe ni les autres. Rend le motif du refus, ou ""."""
    if not os.path.isabs(root) or os.path.normpath(root) in FORBIDDEN_ROOTS:
        return "root not absolute or shared by the system"
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return "absent"
    except OSError as exc:
        return "unreadable (%s)" % (exc.strerror or exc)
    if not stat.S_ISDIR(st.st_mode):
        return "not a directory (symbolic link or file)"
    if st.st_uid != os.getuid():
        return "owned by uid %d, not by this user" % st.st_uid
    if st.st_mode & 0o022:
        return "writable by group or others"
    return ""


def purge_user_cache(root: str, *, min_age: float, now: float | None = None,
                     dry_run: bool = False, budget: PassBudget | None = None) -> dict:
    """#11371 : purge les fichiers d'un cache utilisateur jetable (cache pip,
    adressé par contenu) plus vieux que `min_age`, sous une racine EXPLICITE
    (`Policy.pip_cache_root`, jamais déduite du HOME : un test qui n'en
    déclare pas ne touche pas le cache réel de l'hôte).

    La racine suit `_user_cache_problem` (refus : rien n'est lu) ; seuls les
    fichiers réguliers à notre UID sont candidats, retirés par
    `_unlink_in_root` (revérification du `stat` du scan, sans sortir de la
    racine ni de son système de fichiers). Un listage tronqué, une table des
    montages illisible : rien n'est supprimé. Rend `{root, files, bytes,
    refused, truncated, failed}` ; `bytes` ne compte que les inodes libérés
    (prévus en dry-run)."""
    now = time.time() if now is None else float(now)
    result = {"root": root, "files": 0, "bytes": 0, "refused": "",
              "truncated": False, "failed": []}
    problem = _user_cache_problem(root)
    if problem:
        result["refused"] = problem
        return result
    mounts = _mount_points(root)
    if mounts is None:
        result["refused"] = "mount table unreadable"
        return result
    device = os.lstat(root).st_dev
    state: dict = {}
    found = list(_files(root, state=state, protect_git=True, device=device,
                        mounts=mounts, budget=budget, collect_links=False))
    if state.get("truncated"):
        result["truncated"] = True
        return result
    uid = os.getuid()
    for path, size, mtime, st in found:
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != uid
                or now - mtime < min_age):
            continue
        if dry_run:
            freed = st.st_nlink == 1
        else:
            try:
                freed = _unlink_in_root(path, root, expected=st, device=device)
            except StaleCandidate:
                continue
            except OSError:
                result["failed"].append(path)
                continue
        result["files"] += 1
        result["bytes"] += size if freed else 0
    return result


def evict_lru(directories: list[str], root: str, quota: int, *, now: float | None = None,
              min_age: float = EVICT_MIN_AGE_S, dry_run: bool = False,
              evict_at_least: int = 0, budget: PassBudget | None = None,
              is_held=None) -> dict:
    """Éviction du plus ancien (mtime) au plus récent, jusqu'au quota.

    Un fichier modifié depuis moins de `min_age` n'est jamais évincé (il est
    peut-être en écriture) : le quota peut donc rester dépassé, et c'est dit
    (`over_quota`).

    #10975 : `is_held(path)` dit, par un texte non vide, le processus qui
    tient un fichier (ouvert ou projeté, ou ancêtre dossier/montage) ; un
    fichier tenu est sauté comme le serait un fichier trop récent, et ses
    octets et son nombre sont rendus (`held`, `held_files`).

    #3293 : `evict_at_least` évince aussi jusqu'à libérer au moins ces
    octets, même quand le total tient déjà dans le quota — une pression
    disque se traite en libérant ce qu'il faut, pas seulement au-delà d'un
    plafond. L'éviction s'arrête quand les deux conditions tiennent (quota
    respecté et octets libérés) ; un fichier trop récent ou irrécupérable
    l'arrête comme avant, et `over_quota` ne dit que le quota.

    #500: only what this pass can remove counts toward the quota (owned by
    us, directory writable, outside a git work tree); the rest is reported
    (`unremovable`, `worktrees`). When the unremovable part alone exceeds the
    quota, nothing is evicted (`blocked`): before, root-owned leftovers kept
    the total over the quota and every turn end emptied the agent's directory.
    A git subtree is recognised before its files are listed (so WALK_LIMIT can
    no longer hide it) and is never evicted. When the listing is truncated by
    `WALK_LIMIT`, nothing is evicted at all (`truncated`, alerted): the pass
    cannot prove what is removable. Rend `{before, after, evicted, files,
    over_quota, unremovable, worktrees, worktree_symlinks, truncated,
    truncated_paths, failed, blocked, mounts_unreadable}`.

    #500 r3 (codex P1): the scan never leaves the managed root's filesystem
    (`device`), and every candidate is re-verified just before its unlink
    (`_unlink_in_root`) — replaced, gone, under a `.git` marker that appeared,
    or on another filesystem: skipped, counted neither as evicted nor as
    unremovable, and a git marker or a mount leaves its whole subtree alone.
    #500 r4 (codex P2 r3): the bytes of a candidate that is gone or whose
    subtree became protected leave `counted` with it, so the pass stops as
    soon as what is still evictable fits the quota (and the empty-directory
    pruning never enters such a subtree). #500 r5 (codex P1/P2 r4): a mount
    point under the managed root (`_mount_points`, same `st_dev` for a bind
    mount) is neither crossed nor pruned, and the whole remaining subtree of a
    candidate that became protected leaves `counted` at once. When the mount
    table is unreadable on Linux (`mounts_unreadable`), nothing is scanned,
    evicted or pruned: fail-closed. #500 r6 (codex P1/P2 r5): a mount point is
    recognised through a symlinked ancestor (`realpath`, mountinfo is
    canonical), and every name of a hard-linked inode inside the root is
    removed before its bytes leave `counted` — a link left behind frees
    nothing.

    #530 (codex r2): the unremovable bytes are classified and reported even
    when the total is under the quota (they exist, so they are said, without
    alerting when the quota holds); and the bytes of a hard-linked inode are
    credited only when its LAST name goes (`st_nlink == 1` at the fresh check
    before the unlink; dry-run reads it from the scan) — a name the walk did
    not see (protected subtree, another root, another filesystem) keeps the
    inode counted and reported as unremovable."""
    now = time.time() if now is None else float(now)
    try:
        root_dev = os.stat(root).st_dev
    except OSError:
        root_dev = None
    mounts = _mount_points(root)
    if mounts is None:
        return {"before": 0, "after": 0, "evicted": 0, "files": 0,
                "over_quota": False, "unremovable": 0, "worktrees": [],
                "worktree_symlinks": [], "truncated": False,
                "truncated_paths": [], "failed": [], "blocked": False,
                "mounts_unreadable": True, "budget_reached": False,
                "unremovable_uid": None, "unremovable_path": "",
                "held": 0, "held_files": 0}
    scan: dict = {}
    found = []
    for directory in directories:
        if scan.get("truncated"):
            break                      # the listing is partial: no eviction (below)
        if os.path.isdir(directory) and not os.path.islink(directory):
            found.extend(_files(directory, state=scan, protect_git=True,
                                device=root_dev, mounts=mounts, budget=budget))
    before = sum(size for _p, size, _m, _st in found)
    total, evicted, files = before, 0, 0
    held = 0
    held_files = 0
    unremovable = 0
    blocked = False
    truncated = bool(scan.get("truncated"))
    failed: list[str] = []
    # a protected subtree is left out of the scan itself: one git root per
    # subtree, the nested ones would never be reached (kept for safety)
    roots = sorted({m["path"] for m in scan.get("protected", ()) if m["marker"] == "root"})
    worktrees = [r for r in roots
                 if not any(r.startswith(o + "/") for o in roots if o != r)]
    symlinks = sorted({m["path"] for m in scan.get("protected", ())
                       if m["marker"] == "symlink"})
    counted = before
    uid = os.geteuid() if hasattr(os, "geteuid") else None
    writable: dict = {}
    candidates: list = []
    #: #8516 : d'où viennent les octets irrécupérables (premier exemple), pour
    #: que le journal dise l'UID au lieu de le supposer à chaque passage.
    unremovable_uid = None
    unremovable_path = ""
    if not truncated:
        # #530: classify even under the quota — the foreign bytes are reported
        # as soon as they exist instead of reading as zero until the quota is
        # exceeded (the journal line says them without raising the alert).
        # A truncated listing is not classified: a partial walk proves nothing,
        # and the `truncated` entry is the one that alerts.
        for item in found:
            if not _removable(item[0], uid, writable):
                unremovable += item[1]
                if not unremovable_path:
                    unremovable_path = item[0]
                    unremovable_uid = item[3].st_uid if hasattr(item[3], "st_uid") else uid
            else:
                candidates.append(item)
        counted = before - unremovable
    if not truncated and (before > quota or evict_at_least > 0):
        if not dry_run and not _managed(root):
            raise RefusedDeletion("%s is not a directory managed by ameesh" % root)
        # #3293 : sous pression disque, des octets irrécupérables au-delà du
        # quota n'interdisent pas de libérer ce qui peut l'être (le déficit).
        blocked = unremovable > quota and evict_at_least <= 0
        protected: list[str] = []      # #500 r3: subtrees a stale candidate protects
        uncounted: set = set()         # #500 r5: candidates already out of `counted`
        handled: set = set()          # #1190: dry-run inodes already processed
        order = sorted(candidates, key=lambda item: item[2])
        for index, (path, size, mtime, st) in enumerate(order):
            if blocked or (counted <= quota and evicted >= evict_at_least):
                break
            if any(_in_subtree(path, d) for d in protected):
                # #500 r4 (codex P2 r3): the subtree became protected during
                # the pass (`.git` appeared, mount point): its bytes are not
                # evictable any more, so they leave `counted` too — otherwise
                # newer files would be evicted although what is still
                # evictable already fits the quota. r5 excludes the remaining
                # candidates of the subtree at once (below), so this branch
                # normally sees bytes that are still counted.
                if path not in uncounted:
                    counted -= size
                    uncounted.add(path)
                continue               # a `.git` appeared, or a mount point
            if now - mtime < min_age:
                continue
            if is_held is not None:
                who = is_held(path)
                if who:
                    held += size
                    held_files += 1
                    continue
            inode = (st.st_dev, st.st_ino)
            if dry_run and inode in handled:
                # #1190: separate cache walks yield the inode again, but its
                # names would already be gone. Mirror apply's `gone` case.
                counted -= size
                continue
            # #500: a candidate whose deletion is refused (path no longer in
            # the root, or unlink failed) is reclassified as unremovable and
            # STOPS the eviction: never a more recent file deleted to make up
            # for a failure.
            if not _located_in(path, root):
                unremovable += size
                counted -= size
                blocked = unremovable > quota
                failed.append(path)
                break
            others = [p for p in (scan.get("links") or {}).get(
                (st.st_dev, st.st_ino), ()) if p != path and _located_in(p, root)]
            if dry_run:
                # #762 (codex P2): the dry-run announces what the pass would
                # do, and the pass removes every name the walk saw before
                # crediting. The inode is therefore freed exactly when no name
                # escapes the walk: `st_nlink` counts them all, the walked
                # ones included. Reading `st_nlink == 1` alone counted a fully
                # walked inode as unremovable and blocked the dry-run.
                # A walked name whose directory forbids the unlink would be
                # refused by the pass, which stops there: predict that stop
                # rather than crediting the block.
                if not all(_dir_writable(other, writable) for other in others):
                    unremovable += size
                    counted -= size
                    blocked = unremovable > quota
                    failed.append(path)
                    break
                freed = st.st_nlink == len(set(others)) + 1
            else:
                # #500 r6 (codex P2 r5): an inode with hard links is counted
                # once, but it can still have several names inside the managed
                # root. Removing only one leaves the bytes in place while
                # `counted` drops, so the pass stops believing it freed them.
                # Every name the scan saw goes first; the bytes only leave
                # `counted` once none is left. A name that cannot be removed
                # keeps the whole inode counted, and stops the pass like any
                # other refused deletion.
                kept = False
                for other in others:
                    try:
                        _unlink_in_root(other, root, expected=st, device=root_dev)
                    except StaleCandidate as exc:
                        kept = kept or exc.reason != "gone"
                    except OSError:
                        kept = True
                if kept:
                    unremovable += size
                    counted -= size
                    blocked = unremovable > quota
                    failed.append(path)
                    break
                try:
                    freed = _unlink_in_root(path, root, expected=st,
                                            device=root_dev)
                except StaleCandidate as exc:
                    # #500 r3: the candidate changed between the scan and the
                    # unlink: skipped, without being counted. A git marker or a
                    # mount protects every candidate of that subtree.
                    # #500 r4 (codex P2 r3): a candidate gone, or under a
                    # marker/mount that appeared, leaves `counted` as well; a
                    # candidate merely replaced is still there and stays
                    # counted (a later pass sees the replacement).
                    # #500 r5 (codex P2 r4): the WHOLE remaining subtree leaves
                    # `counted` at once — otherwise a later candidate of it
                    # still counts and a file outside is evicted to make up for
                    # bytes that are already out of reach.
                    if exc.reason in ("git marker", "mount point"):
                        protected.append(exc.path)
                        for other, other_size, _m, _st in order[index:]:
                            if _in_subtree(other, exc.path) and other not in uncounted:
                                counted -= other_size
                                uncounted.add(other)
                    elif exc.reason == "gone" and path not in uncounted:
                        counted -= size
                        uncounted.add(path)
                    continue
                except OSError:
                    unremovable += size
                    counted -= size
                    blocked = unremovable > quota
                    failed.append(path)
                    break
            files += 1
            if dry_run:
                handled.add(inode)
            if freed:
                # #530: a name removed from an inode another hard link still
                # holds frees no byte; only the last link credits the quota.
                total -= size
                counted -= size
                evicted += size
            else:
                # #530: every name the walk saw is gone, but the inode still
                # has one it did not see (a protected subtree, another managed
                # root, or outside the root): the bytes are not freed, so they
                # leave `counted` and are reported as unremovable. Not in
                # `failed`: the deletion itself was not refused.
                unremovable += size
                counted -= size
                blocked = unremovable > quota
        if not dry_run and files:
            for directory in directories:
                _prune_empty_dirs(directory, root_dev, mounts=mounts)
    return {"before": before, "after": total, "evicted": evicted, "files": files,
            "over_quota": counted > quota, "unremovable": unremovable,
            "unremovable_uid": unremovable_uid, "unremovable_path": unremovable_path,
            "worktrees": worktrees, "worktree_symlinks": symlinks,
            "truncated": truncated, "truncated_paths": scan.get("truncated_paths") or [],
            "failed": failed, "blocked": blocked, "mounts_unreadable": False,
            "budget_reached": bool(scan.get("budget_reached")),
            "held": held, "held_files": held_files}


def tmp_episode(db, host: str, path: str, result: dict, *, now: float) -> dict:
    """#500, #530: what the previous journal line for `path` says about the
    episode this pass belongs to, so that `--follow` announces one alert per
    episode and not one per pass:

    * `since` — first observation of the episode (carried from line to line
      while the previous line is the same episode: an `unremovable` one that
      blocked, a `truncated` one, or a `mounts_unreadable` one), `now` when the
      episode starts or the journal is unreadable;
    * `resolved` — the kind (`unremovable`, `truncated` or `mounts_unreadable`)
      of the episode this pass ends, when it has nothing else to report for the
      path (no eviction, no unremovable bytes, no truncation): the alert must
      be lifted, so an entry says it even though nothing was evicted; None when
      there is nothing to lift, and always None when this pass could not read
      the mount table (#718: it did not scan, so it proves nothing).

    A journal that cannot be read never raises: the alert then just gets a new
    `since`, as before."""
    out = {"since": float(now), "resolved": None}
    if db is None:
        return out
    try:
        rows = storage.of(db).housekeeping.latest_by_path(
            host or None, "tmp", path=path)
    except Exception:
        return out
    for row in rows:
        if row.get("path") != path:
            continue
        data = row.get("data") or {}
        action = row.get("action")
        if action == "truncated":
            previous = "truncated"
        elif action == "mounts_unreadable":
            previous = "mounts_unreadable"
        elif action == "unremovable" and data.get("blocked", True) is not False:
            previous = "unremovable"
        else:
            break
        if result.get("mounts_unreadable"):
            # #718: a pass that could not read the mount table never closes the
            # previous episode — it says the alert again with the same `since`,
            # and `eviction_entries` writes no `resolved` entry for it.
            out["since"] = float(data.get("episode_since") or row.get("at_ts") or now)
            break
        current = ("truncated" if result.get("truncated") else
                   "unremovable" if result.get("unremovable") else None)
        # #762 (codex P3): `truncated` and `mounts_unreadable` feed the same
        # `tmp_unscanned` alert; a pass whose mount table was unreadable and
        # the truncated listing that follows are one episode, so the second
        # keeps the first's `since` instead of re-announcing the alert.
        same_episode = current == previous or (
            previous == "mounts_unreadable" and current == "truncated")
        if same_episode:
            # #530: same episode (a second truncated listing, or the bytes
            # still there): keep its first observation
            out["since"] = float(data.get("episode_since") or row.get("at_ts") or now)
        elif current is None and not result.get("files"):
            # nothing else will be written for this path: say the episode is
            # over (`resolved`), otherwise its last line would alert until the
            # 24 h expiry
            out["since"] = float(data.get("episode_since") or row.get("at_ts") or now)
            out["resolved"] = previous
        break
    return out


def _last_tmp_line(db, host: str, path: str) -> dict | None:
    """#5858: last journal line of `path` on `host` (`kind = tmp`), read to
    know whether a worktree left out of the eviction was already signaled.
    None without database or host, and on an unreadable journal: the caller
    then signals, as before."""
    if db is None or not host:
        return None
    try:
        rows = storage.of(db).housekeeping.latest_by_path(host, "tmp", path=path)
    except Exception:  # noqa: BLE001 - a journal read never loses the pass
        return None
    return rows[0] if rows else None


def _recent_signal(previous: dict | None, now: float) -> bool:
    """#5858: `previous` is a recent `signaled` line of this path: the worktree
    is still left out of the eviction, saying it again would only rewrite the
    journal at every pass. An unreadable time never silences the signal."""
    if not previous or previous.get("action") != "signaled":
        return False
    try:
        at = float(previous.get("at_ts"))
    except (TypeError, ValueError):
        return False
    return now - at < WORKTREE_SIGNAL_REFRESH_S


def _signal_since(previous: dict | None, now: float) -> float:
    """#5858: first observation to carry on a re-signal (as #2933 does for
    /tmp entries), or `now` when the worktree appears."""
    if previous and previous.get("action") == "signaled":
        data = previous.get("data") or {}
        try:
            return float(data.get("first_seen") or previous.get("at_ts") or now)
        except (TypeError, ValueError):
            return now
    return now


def eviction_entries(result: dict, *, kind: str, path: str, quota: int,
                     agent: str | None = None, lot: str | None = None,
                     since: float | None = None,
                     resolved: str | None = None,
                     db=None, host: str = "",
                     now: float | None = None) -> list[dict]:
    """#500: the log lines of one `evict_lru` result: the eviction, the files
    this pass cannot remove (`unremovable`, reported as soon as they exist —
    read by the `tmp_unremovable` alert when they block the quota), a
    truncated listing (`truncated`, read by `tmp_unscanned`), a listing that
    could not even start because the mount table is unreadable
    (`mounts_unreadable`, #718, read by `tmp_unscanned`), the lifting of a
    previous alert (`resolved`), and each git work tree left out (`signaled`).

    `since` is the first observation of the episode (`tmp_episode`): it is
    stored in the data so the next line carries it, and `--follow` does not
    announce the same alert again at every pass. `resolved` names the episode
    this pass ends (`unremovable`, `truncated` or `mounts_unreadable`), #530:
    the truncated listing had no lifting entry before, so `tmp_unscanned`
    stayed raised until its 24 h expiry even after a clean scan. A pass that
    could not read the mount table never writes a `resolved` entry (#718):
    it proves nothing about the files it did not scan.

    #5858: with `db` and `host`, a worktree left out is signaled when it
    appears, then at most every `WORKTREE_SIGNAL_REFRESH_S` per path, by
    reading the last journal line of that path (`_last_tmp_line`). Without
    them (dry run, tests, unreadable journal) it is signaled as before.

    #8516: the same reading silences an `unremovable` line of the same
    signature (`unremovable_bytes`, `blocked`) for `UNREMOVABLE_REFRESH_S`;
    the line carries `unremovable_at` (the refresh instant, also on the
    `evicted` line of that pass), the owner UID and an example path, instead
    of being rewritten identically at every pass. A changed size speaks."""
    q = resources_mod.fmt_value("q", quota)
    now = time.time() if now is None else float(now)
    out = []
    data = {"unremovable_bytes": result["unremovable"], "quota": quota,
            "blocked": bool(result["blocked"]), "over_quota": bool(result["over_quota"])}
    if since is not None:
        data["episode_since"] = float(since)
    if result.get("mounts_unreadable"):
        # #718: fail-closed (r5) is said in the journal and alerts; it never
        # resolves the episode of a previous line, since no file was listed.
        resolved = None
        out.append({"kind": kind, "action": "mounts_unreadable", "path": path,
                    "bytes": 0, "agent": agent, "lot": lot,
                    "data": dict(data, mounts_unreadable=True),
                    "detail": "quota %s: mount table unreadable (platform layer), "
                              "nothing was scanned or evicted; what is removable is "
                              "unknown" % q})
    if result["files"]:
        out.append({"kind": kind, "action": "evicted", "path": path,
                    "bytes": result["evicted"], "agent": agent, "lot": lot,
                    "data": data,
                    "detail": "quota %s: %d oldest file(s) evicted%s" % (
                        q, result["files"],
                        "; %s not removable by this pass" % resources_mod.fmt_value(
                            "q", result["unremovable"]) if result["unremovable"] else "")})
    # #8516: the bytes of another owner / a read-only directory are a stable
    # fact, not an event. The same signature is not rewritten at every pass:
    # the line carries `unremovable_at`, refreshed every UNREMOVABLE_REFRESH_S
    # (the alert's 24 h window always sees a line younger than the refresh).
    previous = _last_tmp_line(db, host, path) if result["unremovable"] else None
    previous_data = (previous or {}).get("data") or {}
    same_unremovable = (
        previous is not None
        and previous.get("action") in ("unremovable", "evicted")
        and previous_data.get("unremovable_bytes") == result["unremovable"]
        and bool(previous_data.get("blocked", True)) == bool(result["blocked"]))
    refreshed_at = previous_data.get("unremovable_at")
    if same_unremovable and refreshed_at is not None:
        try:
            recent = now - float(refreshed_at) < UNREMOVABLE_REFRESH_S
        except (TypeError, ValueError):
            recent = False
    else:
        recent = False
    skip_unremovable = bool(result["unremovable"]) and same_unremovable and recent
    unremovable_data = dict(
        data,
        unremovable_at=(refreshed_at if skip_unremovable and refreshed_at is not None
                        else now),
        unremovable_uid=result.get("unremovable_uid"),
        unremovable_path=result.get("unremovable_path") or "")
    if result["unremovable"] and result["files"]:
        # an eviction happened in the same pass: carry the refresh instant so
        # the next pass does not read this `evicted` line as a new event
        out[-1]["data"] = dict(out[-1]["data"], unremovable_at=unremovable_data[
            "unremovable_at"], unremovable_uid=result.get("unremovable_uid"),
            unremovable_path=result.get("unremovable_path") or "")
    where = ""
    if result["unremovable"]:
        owner_uid = result.get("unremovable_uid")
        example = result.get("unremovable_path") or ""
        if owner_uid is not None and hasattr(os, "geteuid") \
                and owner_uid != os.geteuid():
            where = " (owner %s, e.g. %s)" % (_owner(owner_uid), example)
        elif example:
            where = " (read-only directory, e.g. %s)" % example
    if result["blocked"] and not skip_unremovable:
        detail = ("quota %s exceeded by %s of files this pass cannot remove "
                  "(other owner or read-only directory%s): nothing evicted"
                  % (q, resources_mod.fmt_value("q", result["unremovable"]), where))
        if result.get("failed"):
            detail += "; deletion refused for %s" % result["failed"][0]
        out.append({"kind": kind, "action": "unremovable", "path": path,
                    "bytes": result["unremovable"], "agent": agent, "lot": lot,
                    "data": unremovable_data, "detail": detail})
    elif result["unremovable"] and not skip_unremovable:
        # the quota still holds (the unremovable part alone is under it), but
        # the bytes exist: reported, without raising the alert (`blocked`
        # false in the data)
        detail = ("%s of files this pass cannot remove (other owner or "
                  "read-only directory%s); the quota %s still holds"
                  % (resources_mod.fmt_value("q", result["unremovable"]), where, q))
        if result.get("failed"):
            detail += "; deletion refused for %s" % result["failed"][0]
        out.append({"kind": kind, "action": "unremovable", "path": path,
                    "bytes": result["unremovable"], "agent": agent, "lot": lot,
                    "data": unremovable_data, "detail": detail})
    if result["truncated"]:
        out.append({"kind": kind, "action": "truncated", "path": path,
                    "bytes": result["before"], "agent": agent, "lot": lot, "data": data,
                    "detail": "listing of %s truncated at %d file(s) (WALK_LIMIT): nothing "
                              "evicted, what is removable is unknown"
                              % (", ".join(result["truncated_paths"]) or path,
                                 WALK_LIMIT)})
    if resolved:
        # #530: a truncated episode ends as soon as the listing is complete
        # again; an unremovable one when no file is left unremovable
        if resolved == "truncated":
            detail = ("quota %s: the listing is complete again; the previous "
                      "`truncated` episode is over" % q)
        elif resolved == "mounts_unreadable":
            # #718: the mount table is readable again and the pass scanned
            detail = ("quota %s: the mount table is readable again; the previous "
                      "`mounts_unreadable` episode is over" % q)
        else:
            detail = ("quota %s: no file this pass cannot remove any more; the "
                      "previous `unremovable` episode is over" % q)
        out.append({"kind": kind, "action": "resolved", "path": path, "bytes": 0,
                    "agent": agent, "lot": lot, "data": data,
                    "detail": detail})
    for tree in result["worktrees"]:
        previous = _last_tmp_line(db, host, tree)
        if _recent_signal(previous, now):
            continue                      # #5858: already said, still the same
        out.append({"kind": kind, "action": "signaled", "path": tree, "agent": agent,
                    "lot": lot, "data": {"worktree": tree, "quota": quota,
                                         "first_seen": _signal_since(previous, now)},
                    "detail": "git work tree inside %s left out of the quota eviction" % path})
    for link in result.get("worktree_symlinks", ()):
        previous = _last_tmp_line(db, host, link)
        if _recent_signal(previous, now):
            continue                      # #5858: already said, still the same
        out.append({"kind": kind, "action": "signaled", "path": link, "agent": agent,
                    "lot": lot, "data": {"worktree": link, "symlink": True, "quota": quota,
                                         "first_seen": _signal_since(previous, now)},
                    "detail": "git marker `.git` of %s is a symbolic link: not followed, "
                              "the subtree is left out of the eviction" % link})
    return out


# --------------------------------------------------------------------------
# /tmp du système : signalé, jamais supprimé
# --------------------------------------------------------------------------

def tmp_names(path: str | None = None) -> set[str] | None:
    """Noms de premier niveau du /tmp du système (None si illisible)."""
    try:
        return set(os.listdir(path or resources_mod.system_tmp()))
    except OSError:
        return None


def new_tmp_entries(before: set[str] | None, *, path: str | None = None,
                    min_size: int = DEFAULT_ORPHAN_MIN_SIZE,
                    exclude: tuple[str, ...] = ()) -> list[dict]:
    """Entrées de /tmp apparues depuis `before`, à nous, d'au moins
    `min_size` octets : chemin, taille, commande proposée, et l'identité de
    l'entrée (`ino`, `dev`) — le ménage ne supprime que CETTE entrée-là, pas
    une homonyme recréée depuis (L162)."""
    if before is None:
        return []
    base = path or resources_mod.system_tmp()
    after = tmp_names(base)
    if after is None:
        return []
    uid = os.getuid()
    real_excluded = {os.path.realpath(e) for e in exclude if e}
    out = []
    for name in sorted(after - before):
        full = os.path.join(base, name)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if st.st_uid != uid or os.path.realpath(full) in real_excluded:
            continue
        size = size_of(full)
        if size < min_size:
            continue
        out.append({"path": full, "bytes": size, "command": "rm -rf -- %s" % shlex.quote(full),
                    "ino": st.st_ino, "dev": st.st_dev})
    return out


# --------------------------------------------------------------------------
# system /tmp: entries that appeared during a turn, signaled and never deleted
# since #222; a signal attributed before #222 is deleted once abandoned (L162;
# incident of 2026-10-11 at 03:38: 12 GB tmpfs 83 % full, pressure gate
# closed, thirteen agents idle)
# --------------------------------------------------------------------------

def _blocks(st) -> int:
    return st.st_blocks * 512 if getattr(st, "st_blocks", None) else st.st_size


def fmt_idle(seconds: float) -> str:
    """« 2 h », « 90 min », « 45 s »."""
    seconds = max(0, int(round(float(seconds))))
    if seconds >= 3600 and seconds % 3600 == 0:
        return "%d h" % (seconds // 3600)
    if seconds >= 60:
        return "%d min" % (seconds // 60)
    return "%d s" % seconds


def scan_activity(path: str, limit: int = WALK_LIMIT,
                  budget: PassBudget | None = None,
                  now: float | None = None, *, use_ctime: bool = True,
                  mtime_scope: str = "all", mtime_skip: tuple = ()) -> dict:
    """Parcours d'une entrée pour juger de son abandon : `bytes`, `latest` (la
    plus récente des dates de modification ET de changement d'état de
    l'entrée et de tout ce qu'elle contient — le ctime parce qu'une archive
    extraite garde les mtimes de l'archive), `complete`, `why`.

    Une date de modification DANS LE FUTUR n'est pas une preuve d'activité
    (fichier de test ou archive dont l'horodatage est faux) : seul le ctime
    compte alors, sinon un tel fichier garderait le dossier vivant pour
    toujours (#6258). Sans suivre les liens ni changer de système de fichiers.
    Un point de montage dedans, une entrée illisible, plus de `limit` entrées
    ou le budget du passage (#3802) rendent le parcours incomplet : on ne juge
    pas ce qu'on n'a pas vu.

    #10371 : `use_ctime=False` pour un clone de travail, qui n'est pas une
    archive : une simple lecture (`git status` rafraîchit l'index) change le
    ctime sans écrire de travail, et retiendrait le clone 24 h de plus. Avec
    `mtime_scope="files"` seuls les fichiers comptent, et `mtime_skip` (des
    chemins relatifs) les exclut : le ctime d'un dossier change quand un
    verrou Git transitoire y naît et meurt, et les objets de `.git/objects`
    sont dérivés (une lecture `git merge-tree` en écrit sans travail)."""
    now = time.time() if now is None else float(now)
    out: dict = {"bytes": 0, "latest": None, "complete": True, "why": ""}
    try:
        top = os.lstat(path)
    except OSError as exc:
        out.update(complete=False, why="unreadable (%s)" % (exc.strerror or exc))
        return out
    latest = max(top.st_ctime if use_ctime else 0.0,
                 top.st_mtime if top.st_mtime <= now and mtime_scope != "files" else 0.0)
    if not stat.S_ISDIR(top.st_mode):
        out.update(bytes=_blocks(top), latest=latest)
        return out
    skipped_mtime = tuple(os.path.join(path, rel) for rel in mtime_skip)

    def ignores_mtime(entry: str) -> bool:
        return any(entry == root or entry.startswith(root + os.sep)
                   for root in skipped_mtime)

    count = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        out.update(complete=False, why="unreadable entry: %s" % entry.path)
                        continue
                    count += 1
                    directory = stat.S_ISDIR(st.st_mode)
                    if not ignores_mtime(entry.path) and not (
                            directory and mtime_scope == "files"):
                        latest = max(latest, st.st_ctime if use_ctime else 0.0,
                                     st.st_mtime if st.st_mtime <= now else 0.0)
                    if stat.S_ISDIR(st.st_mode):
                        if st.st_dev != top.st_dev:
                            out.update(complete=False, latest=latest,
                                       why="mount point inside: %s" % entry.path)
                            return out
                        stack.append(entry.path)
                    else:
                        out["bytes"] += _blocks(st)
                    if count >= limit:
                        out.update(complete=False, latest=latest,
                                   why="more than %d entries: activity not verifiable" % limit)
                        return out
                    if budget is not None and budget.expired():
                        out.update(complete=False, latest=latest,
                                   why="time budget of the pass reached")
                        return out
        except OSError:
            out.update(complete=False, why="unreadable directory: %s" % current)
    out["latest"] = latest
    return out


def _bare_git_copy(path: str) -> bool:
    """Un dépôt nu : `HEAD`, `objects` et `refs`, sans `.git` (#2525).
    Signature seule, sans lancer git : un faux positif garde l'entrée, jamais
    l'inverse."""
    return not os.path.lexists(os.path.join(path, ".git")) \
        and os.path.isfile(os.path.join(path, "HEAD")) \
        and os.path.isdir(os.path.join(path, "objects")) \
        and os.path.isdir(os.path.join(path, "refs"))


def _git_copies_report(path: str, limit: int | None = None,
                       skip=()) -> tuple[list[str], str]:
    """(copies git de l'entrée, doute). Une copie est reconnue par son `.git`
    (dossier, ou fichier d'un worktree) ou sa signature de dépôt nu, à toute
    profondeur ; un lien symbolique n'est ni suivi ni ouvert, et le dedans
    d'un dépôt nu (aucun arbre de travail) n'est pas parcouru.

    Parcours borné à `limit` dossiers ouverts (défaut `WALK_LIMIT`, comme les
    autres parcours du ménage) et arrêté au premier doute — dossier ou entrée
    illisible, budget épuisé — pour que l'appelant garde l'entrée au lieu de
    conclure à tort qu'il n'y a rien. Les copies à arbre de travail passent
    avant les dépôts nus : leurs gardes sont plus précises, un dépôt nu n'est
    qu'un doute conservateur (#2525).

    #3277 : `skip`, les dossiers d'un AUTRE utilisateur que celui-ci ne peut
    pas lire (relevés par `housekeeping_stale.walk`) : ni ouverts ni comptés
    comme doute — l'appelant ne peut pas plus les supprimer que les lire."""
    if os.path.islink(path) or not os.path.isdir(path):
        return [], ""
    skip = frozenset(skip or ())
    limit = WALK_LIMIT if limit is None else limit
    trees: list[str] = []
    bare: list[str] = []
    stack = [path]
    walked = 0
    while stack:
        current = stack.pop()
        walked += 1
        if walked > limit:
            return trees + bare, "more than %d directories: contents not verifiable" % limit
        if _bare_git_copy(current):
            bare.append(current)
            continue          # le dedans d'un dépôt nu ne cache pas d'arbre de travail
        if current in skip:
            continue
        if os.path.lexists(os.path.join(current, ".git")):
            trees.append(current)
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return trees + bare, "unreadable directory: %s" % current
        for entry in reversed(entries):
            if entry.name == ".git":
                continue      # métadonnées d'une copie, pas une copie
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                return trees + bare, "unreadable entry: %s" % entry.path
            if stat.S_ISDIR(st.st_mode):
                stack.append(entry.path)
    return trees + bare, ""


def _git_copies(path: str) -> list[str]:
    """Les copies git de l'entrée à toute profondeur, sans le doute
    (`_git_copies_report`) : clone, worktree de relecture, dépôt nu."""
    return _git_copies_report(path)[0]


def unsaved_git_work(path: str, rules=()) -> str:
    """Pourquoi une copie git de l'entrée porte du travail à garder, vide
    sinon : verrouillée, modifications non commitées (ou état illisible),
    fichiers ignorés hors artefacts de build, HEAD sur aucune branche
    distante (commits jamais poussés), et pour un clone ses branches locales,
    son stash, ses autres worktrees liés, un remote qui vit dans l'entrée ou
    le dépôt commun d'un worktree lié qui y vit ; un dépôt nu et un parcours
    incomplet gardent l'entrée (#2493/#2512/#2525)."""
    copies, doubt = _git_copies_report(path)
    for copy in copies:
        work = _git_copy_work(copy, path, rules)
        if work:
            return work
    if doubt:
        return "copies not fully inspected (%s)" % doubt
    return ""


def tmp_recovery_command(path: str, *,
                         report: tuple[list[str], str] | None = None) -> str:
    """#2493 : the commands that inspect a temporary directory before a human
    moves or removes it (never a blind `rm -rf`). Git copies get the
    saved-work checks; a plain directory just its listing. `report` (#2556)
    is the `_git_copies_report` already read for this entry, so a pass does
    not walk a deep tree once per helper."""
    copies = _git_copies_report(path)[0] if report is None else report[0]
    if not copies:
        return "ls -la -- %s" % shlex.quote(path)
    commands = []
    for copy in copies:
        if _bare_git_copy(copy):
            commands.append("git -C %s show-ref" % shlex.quote(copy))
            commands.append("git -C %s log --all --not --remotes" % shlex.quote(copy))
            continue
        commands.append("git -C %s status --short" % shlex.quote(copy))
        commands.append("git -C %s log --all --not --remotes" % shlex.quote(copy))
    return " ; ".join(commands)


def _clone_remote_inside(path: str, entry: str) -> str:
    """#2493 : why the remotes of this CLONE do not prove it saved: one lives
    inside the temporary directory `entry` that is about to be removed, so
    the commits its remote-tracking refs vouch for go with it. Empty when
    every remote is outside (or is not a local path)."""
    remotes = _git(["remote"], path)
    if remotes is None or remotes.returncode != 0:
        return "remote URLs unreadable"
    urls = []
    for remote in remotes.stdout.splitlines():
        # get-url applies Git's insteadOf rewrites, unlike raw config URLs.
        resolved = _git(["remote", "get-url", "--all", remote], path)
        if resolved is None or resolved.returncode != 0:
            return "remote URLs unreadable"
        urls.extend(resolved.stdout.splitlines())
    root = _real(entry)
    for value in urls:
        if value.startswith("file:"):
            try:
                parsed = urlsplit(value)
            except ValueError:
                return "local remote URL unreadable"
            if parsed.netloc not in ("", "localhost"):
                return "local remote URL authority unknown"
            value = unquote(parsed.path)
        elif ":" in value and not os.path.isabs(value):
            # Network URL or scp-style host:path; all other Git URLs are
            # local paths, including relative names without a leading dot.
            continue
        local = _real(os.path.join(path, os.path.expanduser(value)))
        if _under(local, root):
            return "remote %s lives inside the temporary directory" % value
    return ""


def _git_copy_work(copy: str, entry: str, rules=()) -> str:
    """#2493/#2512 : why the Git copy `copy` of the temporary directory
    `entry` holds work to keep, empty when it is safe to let go. One source
    for both passes — the attributed /tmp entry of `unsaved_git_work` and the
    agent directory of `tmp_git_work` — so a guard added for one never misses
    the other: locked, unreadable metadata, submodules, modified or untracked
    files, ignored files outside the build output `rules`, HEAD on no remote
    branch, for a CLONE all local refs, stash, other linked worktrees and
    a remote that lives inside `entry`, and no linked worktree whose common
    repository lives inside `entry`. A bare repository has no working tree to
    prove its refs saved: it is a doubt and keeps the entry (#2525)."""
    if _bare_git_copy(copy):
        return "%s: bare repository (no working tree to prove its commits saved)" % copy
    st = worktree_state(copy)
    if not st["exists"]:
        return "%s: %s" % (copy, st["reason"] or "directory gone")
    if st["locked"]:
        return "%s locked (git worktree lock)" % copy
    if not st["gitdir"]:
        return "%s: git metadata unreadable" % copy
    if os.path.isfile(os.path.join(copy, ".git")) and _under(
            _real(common_dir(copy)), _real(entry)):
        return "%s: common repository lives inside the temporary directory" % copy
    if st["submodules"]:
        return "%s has submodules" % copy
    if not st["clean"]:
        return "%s: %s" % (copy, st["reason"] or "uncommitted changes")
    # Integration by squash or rebase does not preserve the original commit.
    if not st["pushed"]:
        return "%s: HEAD %s on no remote branch" % (copy, st["head"][:12] or "?")
    # an ignored `.env` or dataset would go with the directory (relecture
    # cx1 sur ab2a2c8c, #2512) ; only regenerable build output is exempt
    leftovers = ignored_leftovers(copy, rules)
    if leftovers is None:
        return "%s: ignored files unreadable (git status --ignored)" % copy
    if leftovers:
        return "%s: %d ignored file(s) outside build artifacts (%s)" % (
            copy, len(leftovers), leftovers[0])
    if os.path.isdir(os.path.join(copy, ".git")):
        linked = _git(["worktree", "list", "--porcelain"], copy)
        if linked is None or linked.returncode != 0:
            return "%s: linked worktrees unreadable" % copy
        if sum(line.startswith("worktree ") for line in linked.stdout.splitlines()) > 1:
            return "%s: the clone has other linked worktrees" % copy
        # A clone takes all its refs with it (a linked worktree leaves them
        # in its common repository): branches alone miss tags and custom
        # refs (#2827). Every reachable commit must be on a remote branch.
        # Unreadable: a doubt, the copy stays.
        local = _git(["log", "--all", "--not", "--remotes", "--format=%H",
                      "-1"], copy)
        if local is None or local.returncode != 0:
            return "%s: local refs unreadable" % copy
        if local.stdout.strip():
            return "%s: local ref commit %s on no remote branch" % (
                copy, local.stdout.strip()[:12])
        stash = _git(["rev-parse", "-q", "--verify", "refs/stash"], copy)
        if stash is None or stash.returncode not in (0, 1):
            return "%s: stash unreadable" % copy
        if stash.returncode == 0:
            return "%s: has a stash" % copy
        remote = _clone_remote_inside(copy, entry)
        if remote:
            return "%s: %s" % (copy, remote)
    return ""


def tmp_git_work(path: str, rules=(), *,
                 report: tuple[list[str], str] | None = None,
                 allow=()) -> str:
    """#2493 (N2) : why a Git copy inside a temporary directory must be kept,
    empty when every copy is safe to recover: the saved-work guards of
    `_git_copy_work` (clean, pushed, no ignored file outside
    the build output, for a clone no local ref commit outside remote branches,
    stash, other linked worktree nor remote inside the directory, and no linked worktree
    whose common repository is inside it) and no process inside.
    A directory is never deleted merely because its agent left the registry;
    this check is the second condition. A bare repository, or a directory
    tree whose copies could not all be inspected (#2525), keeps it.
    `report` (#2556) reuses the `_git_copies_report` of the pass; `allow`
    (#6258) is the host's explicit unreadable-process policy, passed to
    `worktree_holders` — an observed holder still blocks."""
    copies, doubt = _git_copies_report(path) if report is None else report
    for copy in copies:
        work = _git_copy_work(copy, path, rules)
        if work:
            return work
        in_use, detail = worktree_holders(copy, allow=allow)
        if in_use:
            return "%s: %s" % (copy, detail)
    if doubt:
        return "copies not fully inspected (%s)" % doubt
    return ""


def recover_tmp_git_copies(path: str, *,
                           report: tuple[list[str], str] | None = None
                           ) -> tuple[bool, str, list[str]]:
    """#2493 (N2) : remove the linked worktrees of `path` with `git worktree
    remove` (never `--force`, its own checks still apply), after `tmp_git_work`
    proved them saved. Clones stay for `_safe_rmtree`; a bare repository is a
    doubt and never gets here. An inspection cut short by a doubt removes
    nothing (#2525). `report` (#2556) reuses the `_git_copies_report` of the
    pass. (ok, error, common repositories to prune)."""
    repos: list[str] = []
    copies, doubt = _git_copies_report(path) if report is None else report
    if doubt:
        return False, "git copies not fully inspected (%s)" % doubt, []
    for copy in copies:
        if _bare_git_copy(copy):
            continue                     # no worktree to unlink: gone with the dir
        if not os.path.isfile(os.path.join(copy, ".git")):
            continue                     # a clone: clean and pushed, deleted with the dir
        repo = common_dir(copy)
        ok, error = remove_worktree(copy, repo)
        if not ok:
            return False, "%s: %s" % (copy, error), repos
        if repo:
            repos.append(repo)
    return True, "", repos


def tmp_holder(path: str, allow=()) -> str:
    """Le processus qui tient `path` (fichier ouvert dedans, dossier courant,
    chemin sur sa ligne de commande), en clair ; vide si aucun. Si l'OS ne
    permet pas de le savoir, une raison : l'entrée est gardée (fail-closed).
    `allow` (L230) : noms des processus dont l'illisibilité n'est pas un doute
    — le choix de l'hôte, vide par défaut ; un détenteur constaté reste dit.
    L'appel sans `allow` pose la question d'origine (un seul argument) : c'est
    lui qui découvre l'illisibilité, `_orphan_verdict` repose la question avec
    l'allow de l'hôte quand il y en a un."""
    try:
        found = platform.holders(_real(path), needle=os.path.abspath(path),
                                 allow=allow)
    except platform.NotAvailable as exc:
        return "%s (%s)" % (HOLDERS_UNREADABLE, exc)
    if not found:
        return ""
    first = found[0]
    why = first.get("why") or ""
    if "command line" in why or "ligne de commande" in why:
        why = "path on the command line"
    return "held by process %s (%s: %s)" % (first.get("pid"), why,
                                           holder_name(first))


def holder_name(holder: dict) -> str:
    """Le nom d'un détenteur de `platform.holders`, bon pour le journal
    partagé : la base de son argv[0], jamais l'argv (#3403 : identifiant de
    session, DSN avec mot de passe, en-tête curl passés en argument)."""
    name = holder.get("name")
    if not name:
        words = (holder.get("cmd") or "").split(None, 1)
        name = os.path.basename(words[0]) if words else ""
    return name or holder.get("why") or "?"


def tmp_user_holder(path: str, procs=None) -> str:
    """#2704 : le processus qui utilise `path`, d'après les chemins observés de
    l'utilisateur (dossier courant, exécutable, fichiers ouverts et projetés en
    mémoire — `/proc/<pid>/maps`), en clair ; vide si aucun.

    `procs` : un relevé `platform.user_paths()` déjà lu (un seul par passage,
    False quand la lecture a échoué), sinon il est lu ici. Contrairement à
    `tmp_holder`, un processus illisible n'est pas un doute qui retient tout le
    ménage : un démon non dumpable (`gpg-agent`) n'a rien à faire dans le
    dossier temporaire d'un agent, et l'ignorer évite d'arrêter toute éviction
    de l'hôte. Seuls les chemins observés retiennent l'entrée. Hors Linux
    (`user_paths` indisponible), on ne peut rien observer : vide, comme avant
    #2704 — le défaut est propre à `/proc`."""
    if procs is None:
        try:
            procs = platform.user_paths()
        except Exception:  # noqa: BLE001 - un passage de ménage ne lève jamais
            return ""
    if procs is False or not getattr(procs, "available", False):
        return ""
    found = procs.holders(_real(path))
    return "held by process %s" % found[0] if found else ""


def snapshot_holder(snapshot, path: str, root: str) -> str:
    """#10975 : le processus qui tient le fichier `path` de `root` d'après un
    relevé `platform.UserPaths`, en clair ; vide si aucun.

    Un fichier est tenu quand il est lui-même dans les chemins observés
    (ouvert, projeté en mémoire), quand un de ses dossiers ancêtres DANS
    `root` l'est (dossier courant, descripteur de dossier), ou quand un
    montage Docker ancêtre l'expose (`mounts`). Un ancêtre hors de `root`
    (le dossier d'accueil de tout processus) ne le tient pas : sinon rien ne
    s'évincerait jamais. `path` et `root` sont canoniques (`_real`)."""
    if not snapshot or not getattr(snapshot, "available", False):
        return ""
    who = snapshot.paths.get(path)
    if who:
        return who
    boundary = _real(root).rstrip(os.sep) if root else ""
    current = os.path.dirname(path)
    while current and current != os.path.dirname(current):
        if boundary and not (current == boundary or current.startswith(boundary + os.sep)):
            break
        who = snapshot.paths.get(current)
        if who:
            return who
        current = os.path.dirname(current)
    for source, holder in snapshot.mounts.items():
        source = source.rstrip(os.sep)
        if source and (path == source or path.startswith(source + os.sep)):
            return holder
    return ""


def _tmp_entry_problem(path: str, base: str, ino=None, dev=None) -> str:
    """Pourquoi `path` n'est pas une entrée de /tmp que le ménage peut
    supprimer, vide si elle l'est : enfant direct de `base` (le /tmp du
    système, jamais ailleurs), dossier ou fichier ordinaire (pas un lien), à
    l'utilisateur, et — si connue — la MÊME entrée que celle signalée (inode)."""
    name = os.path.basename(path)
    if not name or name in (".", "..") or \
            os.path.realpath(os.path.dirname(os.path.abspath(path))) != os.path.realpath(base):
        return "outside the system /tmp (%s)" % base
    try:
        st = os.lstat(path)
    except OSError:
        return "unreadable"
    if stat.S_ISLNK(st.st_mode) or not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
        return "neither a directory nor a regular file"
    if st.st_uid != os.getuid():
        return "belongs to another user"
    if ino is not None and (st.st_ino, st.st_dev) != (ino, dev):
        return "recreated since it was flagged (different inode)"
    return ""


def _remove_tmp_entry(path: str, base: str, ino=None, dev=None, *,
                      errors: list | None = None) -> int:
    """Supprime une entrée de /tmp, revérifiée juste avant
    (`_tmp_entry_problem`), après avoir rendu inscriptibles nos entrées
    (chmod u+w) ; rend les octets réellement libérés. Les échecs sont ajoutés
    à `errors` si fourni ; le chemin peut rester présent (suppression
    partielle) : l'appelant vérifie `os.path.lexists` avant de journaliser
    une suppression réussie (#11071)."""
    problem = _tmp_entry_problem(path, base, ino, dev)
    if problem:
        raise RefusedDeletion("%s: %s" % (path, problem))
    return _remove_owned(path, errors=errors)


def _make_owned_dirs_writable(top: str) -> None:
    """Rend inscriptibles NOS entrées sous `top` : dossiers en u+rwx et
    fichiers en u+w (un venv ou un cache de modules en lecture seule
    bloquerait le retrait ; #11071). La descente est ancrée sur des
    descripteurs de dossier (`O_NOFOLLOW | O_DIRECTORY`) : aucun lien suivi,
    aucune entrée d'un autre utilisateur touchée."""
    uid = os.getuid()
    try:
        st = os.lstat(top)
    except OSError:
        return
    if st.st_uid != uid or stat.S_ISLNK(st.st_mode):
        return
    mode = stat.S_IMODE(st.st_mode)
    if stat.S_ISDIR(st.st_mode):
        want = mode | 0o700
    elif stat.S_ISREG(st.st_mode):
        want = mode | stat.S_IWUSR
    else:
        return
    if want != mode:
        try:
            os.chmod(top, want, follow_symlinks=False)
        except OSError:
            pass
    if not stat.S_ISDIR(st.st_mode):
        return
    try:
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                     | os.O_CLOEXEC)
    except OSError:
        return
    try:
        _make_entries_writable(fd, uid)
    finally:
        os.close(fd)


def _make_entries_writable(fd: int, uid: int) -> None:
    """Rend inscriptibles nos entrées sous le dossier ouvert `fd`, sans
    suivre de lien ni toucher celles d'un autre compte."""
    try:
        st = os.fstat(fd)
        mode = stat.S_IMODE(st.st_mode)
        if (st.st_uid == uid and stat.S_ISDIR(st.st_mode)
                and (mode & 0o700) != 0o700):
            os.fchmod(fd, mode | 0o700)
        names = os.listdir(fd)
    except OSError:
        return
    for name in names:
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError:
            continue
        if st.st_uid != uid or stat.S_ISLNK(st.st_mode):
            continue
        mode = stat.S_IMODE(st.st_mode)
        if stat.S_ISDIR(st.st_mode):
            if (mode & 0o700) != 0o700:
                try:
                    os.chmod(name, mode | 0o700, dir_fd=fd,
                             follow_symlinks=False)
                except OSError:
                    continue
            try:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY
                                | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError:
                continue
            try:
                _make_entries_writable(child, uid)
            finally:
                os.close(child)
        elif stat.S_ISREG(st.st_mode) and (mode & stat.S_IWUSR) == 0:
            try:
                os.chmod(name, mode | stat.S_IWUSR, dir_fd=fd,
                         follow_symlinks=False)
            except OSError:
                pass


def _orphan_verdict(row: dict, policy: Policy, *, base: str, registered, protected: set,
                    running: set, now: float) -> tuple[str, str]:
    """(`suppression` | `attend` | `garde`, raison) pour une entrée signalée
    encore présente. Toutes les conditions de la suppression, la moins chère
    d'abord ; le moindre doute garde l'entrée."""
    path = row["path"]
    data = row.get("data") or {}
    if not policy.orphan_cleanup:
        return "garde", "deletion disabled on this host (orphan_cleanup: false)"
    problem = _tmp_entry_problem(path, base, data.get("ino"), data.get("dev"))
    if problem:
        return "garde", problem
    agent = row.get("agent")
    if not agent:   # #222: unattributed, hence never deleted
        return "garde", "never deleted by ameesh: %s" % UNATTRIBUTED
    if registered is None:
        return "garde", "registry unreadable"
    if agent not in registered:
        return "garde", "agent %s not in the registry" % agent
    if agent in running:
        return "attend", "turn in progress for %s" % agent
    target = _real(path)
    if any(_under(p, target) for p in protected):
        return "garde", "contains an agent's working directory or a managed directory"
    scan = scan_activity(path)
    if not scan["complete"]:
        return "garde", scan["why"]
    idle = now - float(scan["latest"])
    if idle < policy.orphan_idle:
        return "attend", "modified %s ago (deleted after %s without change)" % (
            fmt_idle(max(0.0, idle)), fmt_idle(policy.orphan_idle))
    holder = tmp_holder(path)
    if holder.startswith(HOLDERS_UNREADABLE) and policy.unreadable_ok:
        # L230 : la première lecture est muette (processus non dumpable) ;
        # l'hôte qui a nommé ces processus repose la question avec son allow,
        # et un détenteur CONSTATÉ reste rapporté.
        holder = tmp_holder(path, allow=policy.unreadable_ok)
    if holder:
        return "attend", holder
    # #2512 : an attributed entry (before #222) gets the same saved-work
    # guards as the agent directories, build artifacts exempted by the host's
    # policy — an ignored `.env` or an unpushed local branch keeps it too.
    work = unsaved_git_work(path, build_artifacts.rules_of(policy.artifacts))
    if work:
        return "garde", "git work to keep — %s" % work
    return "suppression", "left by turn %s of %s, unchanged for %s, held by no " \
        "process" % (str(data.get("turn") or "?")[:8], agent, fmt_idle(idle))


def orphan_pass(db, host: str, policy: Policy, *, registered, protected: set,
                running: set, dry_run: bool, now: float,
                budget: PassBudget | None = None) -> tuple[list, list, list]:
    """Entrées de /tmp signalées pendant un tour (L162) : (lignes du journal,
    plan lisible, entrées encore présentes avec leur sort).

    La dernière ligne de chaque chemin compte : `signaled` est candidate,
    `deleted` est close (une homonyme recréée hors d'un tour n'est pas à
    nous). #8516 : `partial` (suppression partielle, fichiers d'un autre
    utilisateur restés) est candidate une fois par `UNOWNED_REFRESH_S` et
    seulement pour le même inode, au lieu d'être retentée à chaque passage.
    Suppression seulement si `_orphan_verdict` le permet ; sinon l'entrée
    reste signalée, avec la raison. Rien n'est écrit en base ici."""
    base = resources_mod.system_tmp()
    protected_real = {_real(p) for p in protected if p}
    entries: list[dict] = []
    plan: list[dict] = []
    present: list[dict] = []
    if not host:   # sans nom d'hôte, les signalements des autres hôtes s'y mêleraient
        return entries, plan, present
    try:
        # #222: the last line of every path, with no window nor limit: an
        # unattributed entry is followed for as long as it exists
        rows = storage.of(db).housekeeping.latest_by_path(host, "orphan")
    except Exception:
        return entries, plan, present
    for row in rows:
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        path = row.get("path") or ""
        if not path or row.get("action") not in ("signaled", "partial"):
            continue
        if row.get("action") == "signaled" and row.get("agent") \
                and now - float(row.get("at_ts") or 0) > ORPHAN_LOOKBACK_S:
            continue   # an attributed signal (before #222) is read for 7 days, as before
        data = row.get("data") or {}
        # #9761 : après 24 h, une entrée non attribuée est suivie sous le nom
        # de son propriétaire PROVISOIRE, l'agent témoin du tour qui l'a vue
        # apparaître (`data.witness`). #222 reste la règle : le témoin ne
        # prouve pas qui l'a créée, donc il n'autorise AUCUNE suppression ;
        # il donne seulement un responsable au suivi et à l'alerte.
        witness = str(data.get("witness") or "")
        first_seen = data.get("first_seen") or row.get("at_ts") or 0
        provisional = str(data.get("provisional_owner") or "")
        newly_named = False
        if not row.get("agent") and witness and registered and witness in registered \
                and not provisional:
            try:
                old = now - float(first_seen) >= TMP_WITNESS_OWNER_AFTER_S
            except (TypeError, ValueError):
                old = False
            if old:
                provisional = witness
                newly_named = True
        base_item = {"kind": "orphan", "path": path, "agent": row.get("agent"),
                     "lot": row.get("lot")}
        if not os.path.lexists(path):
            if not row.get("agent") and not dry_run:
                # #222: the tracking of an unattributed entry ends when it is
                # gone; #9761: its provisional owner is said in the close line.
                detail = ("entry gone from /tmp (provisional owner %s)" % provisional
                          if provisional else "unattributed entry gone from /tmp")
                entries.append(dict(base_item, action="gone", bytes=0, data=data,
                                    detail=detail))
            continue
        # #8516: a partial deletion left files of another user. The entry is
        # not retried at every pass: same inode, same state, one attempt per
        # UNOWNED_REFRESH_S; a recreation or a refresh makes it a candidate
        # again.
        if row.get("action") == "partial":
            try:
                recent = now - float(row.get("at_ts") or 0) < UNOWNED_REFRESH_S
            except (TypeError, ValueError):
                recent = False
            same_entry = False
            try:
                st = os.lstat(path)
                same_entry = (data.get("ino") is None
                              or (st.st_ino, st.st_dev) == (data.get("ino"),
                                                            data.get("dev")))
            except OSError:
                same_entry = False
            if recent and same_entry:
                size = size_of(path)
                detail = ("partial deletion (files of another user?); not "
                          "retried before %s" % fmt_idle(UNOWNED_REFRESH_S))
                plan.append(dict(base_item, action="garde", bytes=size, detail=detail))
                present.append({"path": path, "bytes": size, "agent": row.get("agent"),
                                "at_ts": row.get("at_ts"), "status": "garde",
                                "detail": detail,
                                "command": data.get("command")
                                or "rm -rf -- %s" % shlex.quote(path)})
                continue
        action, why = _orphan_verdict(row, policy, base=base, registered=registered,
                                      protected=protected_real, running=running, now=now)
        detail = ("%s; provisional owner %s (turn witness, deletion stays forbidden)"
                  % (why, provisional) if provisional else why)
        size = size_of(path)
        plan.append(dict(base_item, action=action, bytes=size, detail=detail))
        refresh = newly_named or (
            not row.get("agent")
            and now - float(row.get("at_ts") or 0) >= UNATTRIBUTED_REFRESH_S)
        if not dry_run and refresh:
            # #222: never deleted, an unattributed entry stays signaled, with
            # its current size, for as long as it is on disk (alerts read 24 h)
            # #2933: retain the first observation, including legacy signals
            # whose data predates first_seen; at_ts is only the latest reading.
            # #9761: the signal names the provisional owner as soon as it is
            # known, then keeps naming it; deletion stays forbidden.
            entry_data = dict(data, first_seen=data.get("first_seen")
                              or row.get("at_ts"))
            if provisional:
                entry_data["provisional_owner"] = provisional
                signal_detail = ("provisional owner %s (turn witness; deletion stays "
                                 "forbidden): %s" % (provisional, why))
            else:
                signal_detail = row.get("detail") or UNATTRIBUTED
            entries.append(dict(base_item, action="signaled", bytes=size,
                                data=entry_data, detail=signal_detail))
        item = {"path": path, "bytes": size, "agent": row.get("agent"),
                "at_ts": row.get("at_ts"), "status": action, "detail": detail,
                "command": data.get("command") or "rm -rf -- %s" % shlex.quote(path)}
        if action != "suppression" or dry_run:
            present.append(item)
            continue
        copies, doubt = _git_copies_report(path)
        if doubt:
            item.update(status="garde",
                        detail="git copies not fully inspected (%s)" % doubt)
            present.append(item)
            continue
        worktrees = [common_dir(c) for c in copies
                     if os.path.isfile(os.path.join(c, ".git"))]
        errors: list = []
        try:
            freed = _remove_tmp_entry(path, base, data.get("ino"), data.get("dev"),
                                      errors=errors)
        except (OSError, RefusedDeletion) as exc:
            item.update(status="garde", detail="deletion refused: %s" % exc)
            present.append(item)
            continue
        if os.path.lexists(path):  # suppression partielle : ce qui reste est dit
            remaining = size_of(path)
            cause = _cause_text(errors[0][1]) if errors else "entry still present"
            detail = ("partial deletion (%s); %s left, not retried before %s" % (
                cause, resources_mod.fmt_value("q", remaining),
                fmt_idle(UNOWNED_REFRESH_S)))
            entries.append(dict(base_item, action="partial", bytes=remaining,
                                detail=detail,
                                data=dict(data, ino=data.get("ino"),
                                          dev=data.get("dev"),
                                          command=item["command"])))
            present.append(dict(item, bytes=remaining, status="garde",
                                detail=detail))
            continue
        for repo in worktrees:
            prune_worktrees(repo)
        entries.append(dict(base_item, action="deleted", bytes=freed,
                            detail="abandoned /tmp entry: %s" % why,
                            data={"turn": data.get("turn"),
                                  "command": item["command"]}))
    return entries, plan, present


def _owner(uid: int) -> str:
    try:
        import pwd  # Unix seulement
        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return str(uid)


def tmp_top(base: str | None = None, n: int = TMP_TOP,
            budget: PassBudget | None = None) -> list[dict]:
    """Les `n` plus grosses entrées de premier niveau du /tmp du système
    (lecture seule ; taille bornée à `WALK_LIMIT` fichiers par entrée) :
    `path`, `bytes`, `owner`, `mtime`."""
    base = base or resources_mod.system_tmp()
    try:
        names = os.listdir(base)
    except OSError:
        return []
    out = []
    for name in names:
        full = os.path.join(base, name)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            continue
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        out.append({"path": full, "bytes": size_of(full, budget=budget),
                    "owner": _owner(st.st_uid), "mtime": st.st_mtime})
    out.sort(key=lambda e: (-e["bytes"], e["path"]))
    return out[:n]


def describe_top(top) -> str:
    """« /tmp/a 2.2 GiB (smichea, laissé par b1 : attend — …) ; … »."""
    parts = []
    for e in top or ():
        who = e.get("owner") or "?"
        if e.get("agent"):
            who += ", left by %s" % e["agent"]
            if e.get("status"):
                who += ": %s" % action_label(e["status"])
        parts.append("%s %s (%s)" % (e.get("path"), _fmt(e.get("bytes")), who))
    return "; ".join(parts)


def tmpfs_hint(top, policy: Policy) -> str:
    """Le complément d'une alerte de tmpfs plein : les plus grosses entrées
    (si un bilan les a relevées) et l'action attendue."""
    plus_gros = ("largest in /tmp: %s" % describe_top(top)) if top else \
        "largest in /tmp: `ameesh menage` on the host"
    return "%s — %s" % (plus_gros, TMPFS_ACTION % (
        sweep_prefixes_label(policy), fmt_idle(policy.sweep_age)))


# --------------------------------------------------------------------------
# worktrees
# --------------------------------------------------------------------------

def _git(args: list[str], cwd: str, timeout: float = GIT_TIMEOUT, env=None,
         budget: PassBudget | None = None):
    if budget is not None:
        timeout = budget.timeout(timeout)
        if timeout <= 0.0:
            return None
    try:
        proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                              timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc


def list_worktrees(cwd: str | None, budget: PassBudget | None = None) -> list[dict]:
    """Worktrees du dépôt de `cwd` (`git worktree list --porcelain`) ; le
    premier est le worktree principal. Vide si `cwd` n'est pas un dépôt ou si
    le budget du passage (#3802) est épuisé."""
    if not cwd or not os.path.isdir(cwd):
        return []
    proc = _git(["worktree", "list", "--porcelain"], cwd, budget=budget)
    if proc is None or proc.returncode != 0:
        return []
    out: list[dict] = []
    current: dict = {}
    for line in proc.stdout.splitlines() + [""]:
        if not line.strip():
            if current.get("path"):
                out.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current = {"path": os.path.abspath(value), "head": "", "branch": "",
                       "detached": False, "bare": False, "locked": False}
        elif key == "HEAD":
            current["head"] = value
        elif key == "branch":
            current["branch"] = value.removeprefix("refs/heads/")
        elif key == "detached":
            current["detached"] = True
        elif key == "bare":
            current["bare"] = True
        elif key == "locked":
            current["locked"] = True
    return out


def gitdir_pointer(path: str) -> str:
    """#8516: the administrative directory named by a linked worktree's
    `.git` file, even when that directory is gone (a broken pointer), or ''
    when the marker is not that file / names nothing. Proves which repository
    a worktree belonged to when Git can no longer answer."""
    marker = os.path.join(path, ".git")
    try:
        if os.path.islink(marker) or not os.path.isfile(marker):
            return ""
        with open(marker, encoding="utf-8", errors="replace") as fh:
            line = fh.readline().strip()
    except OSError:
        return ""
    if not line.startswith("gitdir:"):
        return ""
    target = line[len("gitdir:"):].strip()
    if not target:
        return ""
    return os.path.abspath(os.path.join(path, target))


def gitdir_broken(path: str) -> bool:
    """#8516: the linked worktree's `.git` file names an administrative
    directory that no longer exists — the only state where Git can prove
    nothing and the opaque archive applies. Any other unreadable status (a
    timeout under load, a foreign owner refused by `safe.directory`, a lock)
    is a doubt that keeps the worktree (#3266). An unreadable parent is NOT a
    disappearance (B impl-11): `os.stat` must answer `ENOENT`."""
    pointer = gitdir_pointer(path)
    if not pointer:
        return False
    try:
        os.stat(pointer)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def common_dir(cwd: str, budget: PassBudget | None = None) -> str:
    proc = _git(["rev-parse", "--git-common-dir"], cwd, budget=budget)
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        return ""
    return os.path.abspath(os.path.join(cwd, proc.stdout.strip()))


def same_repository(path: str, repo: str,
                    budget: PassBudget | None = None) -> bool:
    """#2180: `path` is a worktree of `repo`, whichever form the record kept
    (common dir from `common_dir`, or top level) and through symlinks."""
    here = common_dir(path, budget=budget)
    there = common_dir(repo, budget=budget) if repo and os.path.isdir(repo) else ""
    return bool(here and there) and _real(here) == _real(there)


def worktree_of(path: str, budget: PassBudget | None = None) -> dict | None:
    """#5426: the `list_worktrees` entry of the linked worktree `path`, read
    from ITS repository (the common dir, whichever it is): a worktree created
    under an agent's temporary directory from another clone must be attached
    to that clone, not to the turn's cwd. None when its repository is
    unreadable or the path is no longer listed."""
    repo = common_dir(path, budget=budget)
    if not repo:
        return None
    target = _real(path)
    for wt in list_worktrees(repo, budget=budget):
        if _real(wt["path"]) == target:
            return wt
    return None


def _linked_worktree(path: str) -> bool:
    """#5426: `path` is a live linked worktree — `.git` is a regular file
    (a clone's is a directory) whose gitdir still exists. A symbolic or dead
    marker is not one (same rule as `_git_marker`)."""
    if os.path.islink(path) or not os.path.isdir(path):
        return False
    marker = os.path.join(path, ".git")
    try:
        if os.path.islink(marker) or not os.path.isfile(marker):
            return False
    except OSError:
        return False
    return _git_marker(path) is not None


def worktrees_under(root: str, limit: int | None = None) -> list[str]:
    """#5426: the linked worktrees under `root`, at any depth — a turn may
    create one from another repository, under the agent's own temporary
    directory.

    A git-marked subtree is recognised before it is opened and is never
    walked (clone, worktree, bare repository, dead worktree); symbolic links
    are not followed. Bounded by `limit` directories (WALK_LIMIT by default):
    the inventory is a convenience, never a condition of a deletion."""
    if not root or not os.path.isdir(root) or os.path.islink(root):
        return []
    limit = WALK_LIMIT if limit is None else limit
    out: list[str] = []
    stack = [root]
    walked = 0
    while stack:
        current = stack.pop()
        walked += 1
        if walked > limit:
            break
        if os.path.lexists(os.path.join(current, ".git")):
            if _linked_worktree(current):
                out.append(current)
            continue                   # never open a git-marked subtree
        if _bare_git_copy(current):
            continue                   # a bare repository has no work tree to list
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name, reverse=True)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
            except OSError:
                continue
    return out


def _scratch_merge_tree(path: str, ref: str, budget: PassBudget | None = None):
    """`git merge-tree --write-tree ref HEAD` whose new objects go to a
    scratch directory (the repository's objects as alternates), deleted
    afterwards: nothing is written in `.git` (L230, like the radar)."""
    import tempfile
    objects = _git(["rev-parse", "--path-format=absolute", "--git-path", "objects"], path,
                   budget=budget)
    if objects is None or objects.returncode != 0 or not objects.stdout.strip():
        return None
    scratch = tempfile.mkdtemp(prefix="ameesh-menage-merge-")
    try:
        env = dict(os.environ, GIT_OBJECT_DIRECTORY=scratch,
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=objects.stdout.strip())
        return _git(["merge-tree", "--write-tree", ref, "HEAD"], path, env=env,
                    budget=budget)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def ignored_leftovers(path: str, rules=(), budget: PassBudget | None = None, *,
                      links=None) -> list[str] | None:
    """L230: what `git status --ignored` lists in the worktree (modified,
    untracked or ignored; a directory with nothing tracked inside as one
    line), except the directories of the build output `rules` (none:
    nothing is exempt) and, #7189, the ignored symbolic links named by
    `links` (`rules` by default: a `node_modules` linked into the #248 cache
    is unlinked with the worktree, its target stays). An ignored `.env` or
    dataset that removing the worktree would delete. None if git cannot say.
    #7189 : `--ignored=matching` names each ignored path: a directory left
    with only a `__pycache__` (module gone from the branch) is no longer one
    opaque `!! pkg/` line; a directory ignored as a whole stays one line."""
    proc = _git(["--no-optional-locks", "status", "--porcelain", "--ignored=matching",
                 "--untracked-files=normal"], path, budget=budget)
    if proc is None or proc.returncode != 0:
        return None
    links = rules if links is None else links
    out = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        rel = line[3:].strip().strip('"').rstrip("/")
        parent, name = os.path.split(os.path.join(path, rel))
        if line.startswith("!! ") and (_under_artifact(path, rel, rules) or
                                       build_artifacts.regenerable_link(parent, name, links)):
            continue
        out.append(rel)
    return out


def _under_artifact(path: str, rel: str, rules) -> bool:
    """`rel` is, or lies inside, a directory of the build output `rules` (a
    real directory, not a link). #7189 : `--ignored=matching` lists the
    files of a `__pycache__` one by one when only `*.pyc` is ignored."""
    current = path
    for part in rel.split("/"):
        parent, current = current, os.path.join(current, part)
        if not os.path.isdir(current) or os.path.islink(current):
            return False
        if any(rule.matches(parent, part) for rule in rules):
            return True
    return False


def _default_remote_ref(path: str, budget: PassBudget | None = None) -> str:
    """Branche principale du dépôt distant (`origin/HEAD`, sinon `origin/main`,
    sinon `origin/master`) ; vide si aucune n'existe."""
    upstream = _git(["rev-parse", "--abbrev-ref", "origin/HEAD"], path, budget=budget)
    candidates = []
    if upstream is not None and upstream.returncode == 0 and upstream.stdout.strip() \
            and upstream.stdout.strip() != "origin/HEAD":
        candidates.append(upstream.stdout.strip())
    candidates += ["origin/main", "origin/master"]
    for ref in candidates:
        found = _git(["rev-parse", "--verify", "--quiet", ref + "^{commit}"], path,
                     budget=budget)
        if found is not None and found.returncode == 0:
            return ref
    return ""


def worktree_state(path: str, budget: PassBudget | None = None, *,
                   target: str | None = "", integrated_head: str = "") -> dict:
    """État d'un worktree pour son retrait : `exists`, `clean`, `pushed` (HEAD
    sur une branche distante), `integrated` (HEAD contenu dans la branche
    cible distante, ou intégré par rebase/paquet), `locked` (`git worktree
    lock`), `head`, `reason` (pourquoi il ne peut pas être retiré, vide
    sinon).

    Un retrait DIRECT exige `integrated` : une branche poussée mais pas
    fusionnée est du travail en cours (L73b) ; un worktree non intégré peut
    partir par la grâce L230 (`pushed`) ou, pour un lot fini, après archivage
    de son travail (`policy.housekeeping.dirty_worktree_after`, #3728/#4442,
    `HEAD.bundle` pour les commits absents de la forge)."""
    out = {"exists": os.path.isdir(path), "clean": False, "pushed": False,
           "integrated": False, "locked": False, "head": "", "branch": "", "reason": "",
           "gitdir": "", "submodules": "", "status_readable": True,
           "gitmodules": os.path.lexists(os.path.join(path, ".gitmodules"))}
    if not out["exists"]:
        out["reason"] = "directory gone"
        return out
    gitdir = _git(["rev-parse", "--absolute-git-dir"], path, budget=budget)
    if gitdir is not None and gitdir.returncode == 0 and gitdir.stdout.strip():
        out["gitdir"] = gitdir.stdout.strip()
        out["locked"] = os.path.exists(os.path.join(out["gitdir"], "locked"))
    else:
        # #8516: a broken `.git` pointer still names the administrative
        # directory it belonged to; the opaque archive keeps that proof.
        out["gitdir"] = gitdir_pointer(path)
        if out["gitdir"]:
            out["locked"] = os.path.exists(os.path.join(out["gitdir"], "locked"))
    out["submodules"] = submodules(path, out["gitdir"])
    # L230: never a write in .git (no index refresh), dry run or not
    status = _git(["--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
                  path, budget=budget)
    out["status_readable"] = status is not None and status.returncode == 0
    if not out["status_readable"]:
        out["reason"] = "git status unreadable"
        dirty: list[str] = []
    else:
        dirty = [line for line in status.stdout.splitlines() if line.strip()]
        out["clean"] = not dirty
    head = _git(["rev-parse", "HEAD"], path, budget=budget)
    out["head"] = head.stdout.strip() if head is not None and head.returncode == 0 else ""
    branch = _git(["symbolic-ref", "-q", "--short", "HEAD"], path, budget=budget)
    out["branch"] = branch.stdout.strip() if branch is not None and branch.returncode == 0 else ""
    remote = _git(["for-each-ref", "--contains", "HEAD", "--count=1", "refs/remotes"],
                  path, budget=budget)
    out["pushed"] = bool(remote is not None and remote.returncode == 0 and remote.stdout.strip())
    # #6605: an explicit lot target must never fall back to main if absent.
    if target is None or not out["head"]:
        ref = ""  # unreadable or conflicting lot targets grant no Git proof
    else:
        target = target.removeprefix("refs/heads/").removeprefix("refs/remotes/")
        ref = ((target if target.startswith("origin/") else "origin/" + target)
               if target else _default_remote_ref(path, budget=budget))
    out["integrated"] = bool(integrated_head and out["head"] == integrated_head)
    if ref and not out["integrated"]:
        ancestor = _git(["merge-base", "--is-ancestor", "HEAD", ref], path,
                        budget=budget)
        if ancestor is not None and ancestor.returncode == 0:
            out["integrated"] = True
        else:
            # Intégré par rebase : chaque commit propre a un équivalent sur la
            # branche principale du dépôt distant (`git cherry` : lignes « - »).
            cherry = _git(["cherry", ref, "HEAD"], path, budget=budget)
            if cherry is not None and cherry.returncode == 0:
                lines = [line for line in cherry.stdout.splitlines() if line.strip()]
                out["integrated"] = all(line.startswith("-") for line in lines)
        if not out["integrated"]:
            # Fusion par écrasement (squash) : fusionner HEAD dans la branche
            # principale ne changerait rien (`git merge-tree`, git ≥ 2.38).
            merged = _scratch_merge_tree(path, ref, budget=budget)
            tree = _git(["rev-parse", ref + "^{tree}"], path, budget=budget)
            if merged is not None and merged.returncode == 0 and tree is not None \
                    and tree.returncode == 0 and merged.stdout.strip():
                out["integrated"] = (merged.stdout.split()[0] == tree.stdout.strip())
    if out["locked"]:
        out["reason"] = "locked (git worktree lock)"
    elif out["submodules"]:
        out["reason"] = "submodules (%s)" % out["submodules"]
    elif not out["status_readable"]:
        pass                    # #8516: the opaque archive handles this state
    elif dirty:
        out["reason"] = "%d file(s) modified or untracked" % len(dirty)
    elif not out["integrated"]:
        out["reason"] = "HEAD %s not integrated into %s (%s)" % (
            out["head"][:12] or "?", ref or "the remote main branch",
            "pushed but not merged" if out["pushed"] else "commits not pushed")
    return out


#: #4442 : ce qui, dans `worktree_state()["reason"]`, bouge d'un passage à
#: l'autre sans que la RAISON change (SHA de HEAD, nombre de fichiers) : la
#: grâce de 24 h et le statut `kept` se fondent sur la raison normalisée, donc
#: un détail volatil ne fait plus repartir le compteur.
_KEPT_REASON_RULES = (
    (re.compile(r"\bHEAD [0-9a-f]{7,40} not integrated\b"), "HEAD not integrated"),
    (re.compile(r"\b\d+ file\(s\) modified or untracked\b"),
     "modified or untracked files"),
    (re.compile(r"\b\d+ ignored file\(s\) outside build artifacts \([^)]*\)"),
     "ignored files outside build artifacts"),
)


def kept_reason(reason: str) -> str:
    """#4442 : la raison d'un worktree gardé, sans son détail volatil (SHA de
    HEAD, nombre de fichiers) : deux passages qui gardent le même travail
    gardent la même raison, et la grâce de 24 h ne repart pas."""
    out = reason or ""
    for pattern, stable in _KEPT_REASON_RULES:
        out = pattern.sub(stable, out)
    return out


def kept_detail(why: str, st: dict) -> str:
    """#4442 : `<why>: kept — <raison normalisée>` ; des commits non poussés
    restent nommés même quand des fichiers modifiés expliquent la garde."""
    reason = kept_reason(st.get("reason") or "")
    if not st.get("pushed") and "commits not pushed" not in reason:
        reason = "commits not pushed" + ("; %s" % reason if reason else "")
    return "%s: kept — %s" % (why, reason)


def _unsaved_work(st: dict) -> str:
    """#4442 : ce qu'un retrait perdrait — fichiers modifiés ou non suivis,
    commits absents de la forge, ou les deux (texte stable pour l'archive)."""
    dirty = not st.get("clean")
    unpushed = bool(st.get("head")) and not st.get("pushed")
    if dirty and unpushed:
        return "modified or untracked files and commits not pushed"
    if dirty:
        return "modified or untracked files"
    return "commits not pushed"


def submodules(path: str, gitdir: str) -> str:
    """L230: why the worktree `path` may hold submodules ('' if it cannot):
    a `.gitmodules`, or a non-empty `<gitdir>/modules` (their repositories,
    with possibly unpushed commits, live in the worktree's administrative
    directory). Unknown gitdir or unreadable `modules`: a doubt, said so."""
    if os.path.lexists(os.path.join(path, ".gitmodules")):
        return ".gitmodules"
    if not gitdir:
        return "git directory of the worktree unknown"
    try:
        return "%s/modules" % gitdir if os.listdir(os.path.join(gitdir, "modules")) else ""
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return "%s/modules illisible (%s)" % (gitdir, exc.strerror or exc)


def _under(path: str, root: str) -> bool:
    """`path` est `root` ou se trouve dessous (chemins absolus normalisés)."""
    path, root = os.path.normpath(path), os.path.normpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _real(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def owns_worktree(path: str, cwd: str | None, other_cwds) -> bool:
    """Le worktree `path`, apparu pendant un tour lancé dans `cwd`, a-t-il été
    créé par CET agent ? (L73b)

    `git worktree list` couvre tout le dépôt : un worktree apparu pendant le
    tour peut être celui d'un autre agent qui travaille en parallèle sur le
    même dépôt. Critère retenu, le plus sûr dont on dispose sans trace du
    processus créateur : le worktree est SOUS le dossier de travail de
    l'agent (sous-agents, `.claude/worktrees/…`), et aucun autre agent n'a ce
    même dossier ni un dossier plus proche du worktree. Dans le doute : non."""
    if not cwd:
        return False
    mine, target = _real(cwd), _real(path)
    if target == mine or not _under(target, mine):
        return False
    for other in other_cwds or ():
        if not other:
            continue
        theirs = _real(other)
        if theirs == mine or (_under(target, theirs) and _under(theirs, mine)):
            return False
    return True


#: #1665 : branches qui nomment le lot qu'un worktree sert — `lot/<id>[-…]`
#: (L118b), `work/<id>[-…]`, `agent/<nom>-<id>[-…]`, `review/<nom>-<id>[-…]`.
#: Le nom de l'agent peut porter un chiffre (`mty-nxl-rel-01`, `deepseek3`) :
#: sous `lot/` et `work/` l'id est le premier groupe numérique, sous `agent/`
#: et `review/` le dernier. #1694 : une branche peut citer plusieurs groupes
#: (`review/claude2-t3-unit-459-460-r2`) ; ils sont essayés dans cet ordre.
#: #2182 : le chiffre que porte le nom de l'agent (`review/mty-amh-impl-02-…`)
#: n'est pas un lot — il est écarté quand l'agent de la branche est connu, et
#: un groupe complété d'un zéro (`-02`) ne l'est jamais (un id de lot s'écrit
#: en décimal, `#2`, jamais `#02`).
CITED_LOT = re.compile(r"^(lot|work|agent|review)/(.+)$")

#: #3266 : marqueurs d'un nom de dossier de worktree (`wt`, `work`, `review`…)
#: suivis d'un numéro ; sans agent nommé ni marqueur, un nombre du dossier
#: n'est pas un lot (une date `release-2026-10-23`, un SHA).
WORKTREE_NAME = re.compile(
    r"(?:^|[._-])(?:wt|work|lot|review|prep|tmp|scratch|agent|paquet)[._-]?\d",
    re.IGNORECASE)


def branch_agent(branch: str, agents=()) -> str:
    """#2182 : l'agent que nomme une branche `agent/<agent>-…` ou
    `review/<agent>-…` en tête, quand l'un de `agents` (le registre, ou
    l'agent enregistré pour ce worktree) le nomme ; le plus long gagne
    (`mty-amh-impl-02` plutôt que `mty-amh`). '' sinon — un nom qu'aucun
    agent connu ne porte n'est pas deviné."""
    found = CITED_LOT.match(branch or "")
    if not found or found.group(1) not in ("agent", "review"):
        return ""
    rest = found.group(2)
    for name in sorted((name for name in agents or () if name), key=len, reverse=True):
        if rest.startswith(name + "-"):
            return name
    return ""


def _numeric_runs(rest: str, *, skip_padded: bool) -> list[list[int]]:
    """#4234 : les suites CONTIGUËS de segments purement numériques.

    Un nom de branche mêle l'identité du lot et son contexte (`am10-16`,
    `suite-1176`, `offload-agents-3`) : ces nombres de contexte ne sont pas
    des lots. Un segment mixte (`am10`, `w5`, `r2`, `pass2`, `t3`) coupe la
    suite et n'apporte aucun numéro ; `skip_padded` écarte en plus les
    groupes complétés d'un zéro (#2182)."""
    runs: list[list[int]] = []
    current: list[int] = []
    for part in rest.split("-"):
        if part.isdigit() and not (
                skip_padded and len(part) > 1 and part.startswith("0")):
            current.append(int(part))
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


#: #4234 : en dessous de ce numéro, une suite numérique qui n'est pas la
#: première du nom de branche est un repère interne (`am10-16`, `w5`,
#: `offload-agents-3`), pas un lot lié. Les lots d'un numéro inférieur
#: existent (les premiers du registre), mais jamais comme second groupe d'un
#: nom de branche : ils sont toujours écrits en tête (`lot/67-…`).
RELATED_LOT_MIN = 100


def _date_run(run: list[int]) -> bool:
    """#4234 : une suite `2026-10-24` est une date, pas trois lots (une
    branche `review/ep7-3024-preuves-2026-10-24` existe)."""
    return (len(run) == 3 and 1900 <= run[0] <= 2100
            and 1 <= run[1] <= 12 and 1 <= run[2] <= 31)


def cited_lots(branch: str, agent: str = "") -> list[int]:
    """#1694 : les lots qu'un nom de branche cite, dans l'ordre d'essai.

    La PREMIÈRE suite numérique est le lot de la branche (`lot/`, `work/`,
    `agent/`) ; les suites suivantes dont le plus grand numéro atteint
    `RELATED_LOT_MIN` sont des lots liés à vérifier aussi (une branche
    `lot/431-432` sert deux lots). Les petits nombres de contexte
    (`am10-16`, `offload-agents-3`) ne sont plus lus comme des lots : ils
    bloquaient à jamais le retrait de worktrees de lots pourtant livrés
    (#4234, 11 arbres et 5,7 Gio sur ameesh-agents-1).

    Sous `review/`, ce sont les lots relus qui comptent : toutes les suites
    dont un numéro atteint `RELATED_LOT_MIN`, du dernier au premier numéro
    (#1694) ; sans une telle suite, toutes les suites (lots anciens < 100).

    Une suite de trois nombres qui forme une date (`2026-10-24`) est un
    repère, pas des lots ; dans une suite liée, seuls les numéros de lot
    (>= `RELATED_LOT_MIN`) sont vérifiés, jamais le petit numéro d'étiquette
    qui les suit.

    #2182: the number an agent name carries is not a lot. `agent` — the
    branch's agent, see `branch_agent` — is dropped from the groups first;
    without it, a zero-padded group (`review/mty-amh-impl-02-1234`, the
    `-02` of the agent's name) is still not a lot: a lot id is written as
    its decimal (`#2`), never padded. So that review branch cites #1234."""
    found = CITED_LOT.match(branch or "")
    if not found:
        return []
    kind, rest = found.group(1), found.group(2)
    if agent and kind in ("agent", "review") and rest.startswith(agent + "-"):
        rest = rest[len(agent) + 1:]
    # #2182 : un lot s'écrit en décimal, jamais complété d'un zéro — vrai
    # sous tous les préfixes, pas seulement quand le nom d'agent en porte un.
    runs = [run for run in _numeric_runs(rest, skip_padded=True)
            if not _date_run(run)]
    if not runs:
        return []
    related = [run for run in runs if max(run) >= RELATED_LOT_MIN]
    if kind == "review":
        # aucune suite « grande » : un nom de revue d'un lot ancien (numéro
        # < 100) garde toutes ses suites, comme avant #4234
        chosen = related or runs
        return list(reversed([ident for run in chosen for ident in run]))
    # aucune suite grande : mêmes lots anciens, on les garde tous (le nom ne
    # contient que des numéros de lot, pas de repère interne). Sinon la
    # première suite est le lot, et les suivantes ne gardent que leurs numéros
    # de lot (un `4` de contexte ne devient pas un lot).
    if related:
        chosen = [runs[0]] + [[ident for ident in run if ident >= RELATED_LOT_MIN]
                              for run in related if run is not runs[0]]
    else:
        chosen = runs
    return [ident for run in chosen for ident in run]


def cited_lot(branch: str, agent: str = "") -> int | None:
    """#1665 : l'id de lot cité par un nom de branche, ou None — le premier
    candidat de `cited_lots`, pour les appelants qui n'en veulent qu'un."""
    lots = cited_lots(branch, agent=agent)
    return lots[0] if lots else None


def named_lot(name: str, agent: str) -> int | None:
    """#1665 : l'id de lot du dossier `<agent>-<id>[-…]` (convention des
    worktrees de lot), ou None."""
    if not name or not agent or not name.startswith(agent + "-"):
        return None
    found = re.match(r"^(\d+)(?:-|$)", name[len(agent) + 1:])
    return int(found.group(1)) if found else None


def worktree_named_lots(path: str, agents=()) -> tuple[str, list[int]]:
    """#3266 : (agent que nomme le dossier, lots qu'il nomme), pour un
    worktree découvert ou déjà suivi.

    La convention stricte `<agent>-<id>` (#1665) vient d'abord ; les suivantes
    sont celles que le ménage des clones connaît déjà (#2743) : préfixe de
    projet (`nexlink-<agent>-<id>`), nom de grattage de l'agent (`.wt<id>`,
    `<agent>.wt<id>`, `.work-<id>`), groupes numériques d'un dossier de lot.
    L'agent nommé est le plus long des noms du registre présents comme jeton
    (`<agent>-`, `-<agent>-`, `-<agent>` ou `<agent>.`) : un dossier qui nomme
    un AUTRE agent ne prouve rien pour celui qui le suit. Le lot est le
    dernier groupe numérique (`.wt1349-r1` = #1349, pas #1), comme sous
    `agent/`/`review/` (#1694).

    Rien n'est attribué ici : `lot_of_worktree` vérifie que le lot est bien
    assigné à l'agent. Aucun agent nommé rend `("", …)` ; un nom inconnu rend
    `("", [])` — il reste non attribué. Un nom sans agent et sans convention
    de worktree (`wt`, `work`, `lot`, `review`, `prep`, `tmp`, `scratch`,
    `agent`, `paquet`) n'est pas lu : une date (`release-2026-10-23`) n'est
    pas une suite de lots.

    La convention stricte `<agent>-<id>` garde sa priorité : `a1-431-22`
    nomme #431, le `-22` est un suffixe, jamais un second lot (#3266,
    relecture). Les autres conventions rendent tous leurs groupes, du
    dernier au premier, pour que l'appelant les vérifie tous."""
    name = os.path.basename(os.path.normpath(path))
    owner = ""
    for candidate in sorted((n for n in agents or () if n), key=len, reverse=True):
        # Un nom qui se termine par `-<agent>` n'est pas une preuve : un
        # dossier de relecture `relecture-a2` nommerait a2 sans le prouver
        # (#3266, suite L73b). Le préfixe de projet est couvert par le
        # marqueur `-<agent>-` ; le dossier de travail d'un agent est protégé.
        if (name == candidate or name.startswith(candidate + "-")
                or name.startswith(candidate + ".")
                or ("-" + candidate + "-") in name
                or ("-" + candidate + ".") in name):
            owner = candidate
            break
    if not owner and not WORKTREE_NAME.search(name):
        return "", []
    if owner:
        strict = named_lot(name, owner)
        if strict is not None:
            return owner, [strict]
    from . import housekeeping_clones
    return owner, list(reversed(housekeeping_clones.named_lots(name, agents)))


def lot_of_worktree(db, agent: str, path: str, branch: str = "",
                    branch_owner: str = "", agents=()) -> str | None:
    """#1665 : le lot qu'un worktree SERT, quand c'est prouvable : sa branche
    ou, à défaut, son dossier nomment l'id, et ce lot est assigné à CET agent.
    Sinon None : le worktree reste non attribué (jamais retiré à ce titre, il
    suivra la règle des orphelins). Un lot d'un autre agent, inconnu, ou un
    registre illisible ne prouve rien : None.

    #1694: the branch candidates are tried in `cited_lots` order and the first
    lot owned by the agent wins; the folder name is only read when the branch
    cites no number (the #1665 rule). #2182: `branch_owner` — the agent named
    at the head of an `agent/`/`review/` branch — is not a lot candidate
    (else `review/reviewer-02-459` could wrongly attach to lot #2).

    #3266: the folder is read with the shared conventions of
    `worktree_named_lots` (`nexlink-<agent>-<lot>`, `.wt<lot>`), not only
    `<agent>-<lot>`; a folder naming ANOTHER agent of `agents` proves nothing
    for this one (the caller keeps it as a foreign copy). When the folder
    names a lot the branch does not cite, the two must agree on exactly one
    lot: a disagreement (`nexlink-a2-431` with the current branch `lot/432`)
    or several named lots is a doubt, None here — the caller verifies every
    candidate of the branch AND the folder before a removal (`wt-432-433`
    must not follow #433 alone, #432 being open)."""
    if not agent:
        return None
    idents = cited_lots(branch, agent=branch_owner or agent)
    owner, folder_idents = worktree_named_lots(path, agents or (agent,))
    if owner and owner != agent:
        return None
    # Le dossier n'ajoute un candidat que s'il nomme un lot que la branche ne
    # cite pas : là seulement, branche et dossier doivent s'accorder sur un
    # seul lot. Un dossier qui ne fait que répéter une branche multi-lots
    # garde l'ordre #1694 (premier lot assigné à l'agent).
    if any(ident not in idents for ident in folder_idents):
        idents = list(dict.fromkeys(idents + folder_idents))
        if len(idents) != 1:
            return None
    if not idents:
        return None
    for ident in idents:
        try:
            row = storage.of(db).work.get(ident)
        except Exception:
            return None
        if row and row.get("assignee") == agent:
            return str(ident)
    return None


def worktree_holders(path: str, allow=(), agent: str = "",
                     resolve=None) -> tuple[bool, str]:
    """(tenu, détail) d'un worktree : un détenteur CONSTATÉ, ou le doute qui
    nomme les processus illisibles (#3396).

    Lu par la couche plateforme (L63). Si l'OS ne permet pas de le savoir, la
    réponse est OUI (fail-closed) : le worktree attend plutôt que d'être retiré
    sous les pieds d'un agent ; le détail le dit, au lieu du « a process is
    working in it » qui faisait passer un doute pour une observation. `allow`
    (L230) : noms des processus dont l'illisibilité n'est pas un doute — le
    choix de l'hôte, vide par défaut ; un détenteur CONSTATÉ reste rapporté.

    `agent` (#10019) : le worktree appartient à cet agent. Un processus
    PROUVÉ d'un AUTRE agent (son service de runner vérifié, `_runner_agent`)
    n'est pas un doute ici ; un processus hors service de runner, un agent
    inconnu, une résolution impossible ou le même agent gardent le doute
    global. `resolve` est le résolveur d'alias du registre qui établit cette
    preuve. Un détenteur CONSTATÉ reste rapporté quel que soit son agent."""
    try:
        found = platform.holders(_real(path), allow=allow, agent=agent,
                                 resolve=resolve)
    except platform.NotAvailable as exc:
        names = getattr(exc, "holders", None)
        if names:
            return True, "%s: %s; %s" % (HOLDERS_UNREADABLE, ", ".join(names),
                                         UNREADABLE_OK_HINT)
        return True, "%s (%s)" % (HOLDERS_UNREADABLE,
                                  getattr(exc, "reason", str(exc)))
    if not found:
        return False, ""
    return True, "processes inside (%s)" % ", ".join(
        "%s %s" % (holder.get("pid"), holder_name(holder)) for holder in found[:3])


def worktree_in_use(path: str, allow=(), agent: str = "",
                    resolve=None) -> bool:
    """Un processus de l'hôte travaille-t-il dans ce worktree ? Fail-closed :
    un doute répond OUI. `worktree_holders` dit lequel des deux (#3396), et
    `agent` restreint le doute à cet agent (#10019) une fois les alias
    résolus par `resolve`."""
    return worktree_holders(path, allow=allow, agent=agent, resolve=resolve)[0]


def _blocked_by_holders(blocked: dict, detail: str) -> None:
    """#3396 : un doute sur les processus retient un worktree d'un lot FINI.

    `blocked` compte ces worktrees et garde le premier détail — celui qui
    nomme les processus illisibles et la clé du canon — pour le relevé de
    l'hôte (`housekeeping_blocked`). Un détenteur constaté n'est pas un doute
    et ne compte pas."""
    if not detail.startswith(HOLDERS_UNREADABLE):
        return
    blocked["count"] = int(blocked.get("count") or 0) + 1
    blocked.setdefault("detail", detail)


def current_branch(path: str, budget: PassBudget | None = None) -> tuple[bool, str]:
    """(lisible, branche) de HEAD du worktree, "" s'il est détaché.

    Un Git indisponible, ou un chemin qui n'est pas un worktree, est un
    doute : False, l'appelant garde le worktree au lieu de l'attribuer sur la
    branche enregistrée, qui peut être périmée (#3266, relecture cx3)."""
    proc = _git(["symbolic-ref", "-q", "--short", "HEAD"], path, budget=budget)
    if proc is None or proc.returncode not in (0, 1):
        return False, ""
    return True, proc.stdout.strip() if proc.returncode == 0 else ""


def remove_worktree(path: str, repo: str,
                    budget: PassBudget | None = None) -> tuple[bool, str]:
    """`git worktree remove` (jamais `--force`), lancé depuis le dépôt commun.

    #3802 N3 : un budget plus court que `GIT_TIMEOUT` ne lance pas cette
    commande destructive — la tuer en plein milieu laisserait un retrait
    partiel. Elle attend le passage suivant, qui aura le temps."""
    if budget is not None and budget.remaining() < GIT_TIMEOUT:
        return False, "pass budget too short for git worktree remove; kept for the next pass"
    base = repo if repo and os.path.isdir(repo) else path
    proc = _git(["worktree", "remove", path], base, budget=budget)
    if proc is None:
        return False, "git unavailable"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip()[:300] or "refused by git"
    return True, ""


def delete_merged_branch(branch: str, repo: str) -> str:
    """L230: `git branch -d` (never `-D`: git itself refuses a branch not
    merged) once its worktree is removed; what happened, for the journal."""
    if not branch or not repo or not os.path.isdir(repo):
        return ""
    proc = _git(["branch", "-d", "--", branch], repo)
    if proc is None:
        return "branch %s kept: git unavailable" % branch
    if proc.returncode != 0:
        return "branch %s kept: %s" % (
            branch, ((proc.stderr or proc.stdout).strip().splitlines() or ["refused by git"])[0])
    return "branch %s deleted (merged)" % branch


def prune_worktrees(repo: str, budget: PassBudget | None = None) -> None:
    if repo and os.path.isdir(repo):
        _git(["worktree", "prune"], repo, budget=budget)


def _other_agent_cwds(db, agent: str):
    """Dossiers de travail des AUTRES agents du registre ; False si le
    registre est illisible (aucun worktree n'est alors attribué)."""
    try:
        return [row["cwd"] for row in storage.of(db).operations.listing()
                if row.get("name") != agent and row.get("cwd")]
    except Exception:
        return False


# --------------------------------------------------------------------------
# un tour
# --------------------------------------------------------------------------

@dataclass
class Turn:
    """Ménage autour d'un tour : préparé avant le lancement, conclu après.

    `begin` (avant le lancement) : vide le dossier temporaire de l'agent si
    la session est neuve, rend l'environnement à poser, relève les worktrees
    du dépôt et les noms de /tmp. `end` (après le tour, même en échec) :
    quota du dossier temporaire, enregistrement des worktrees apparus,
    signalement des entrées de /tmp apparues ; rend les lignes du journal."""

    cfg: object
    policy: Policy
    agent: str
    cwd: str | None
    env: dict = field(default_factory=dict)
    entries: list = field(default_factory=list)
    worktrees_before: set = field(default_factory=set)
    tmp_before: set | None = None
    started: float = 0.0
    #: `AMEESH_HOUSEKEEPING=off` : rien n'est fait autour du tour
    off: bool = False
    #: L219: the temporary directory, locked (`TmpHold`) until `end`
    lock: object = None
    tmp: str = ""

    @classmethod
    def begin(cls, cfg, policy: Policy, agent: str, cwd: str | None, *,
              new_session: bool, base_env: dict, lot=None) -> "Turn":
        turn = cls(cfg=cfg, policy=policy, agent=agent, cwd=cwd, started=time.time())
        if disabled(base_env):
            turn.off = True
            return turn
        if policy.redirect:
            # L219: locked (shared) until `end`, so that no pass deletes or
            # evicts it meanwhile
            hold = hold_tmp(cfg, policy, agent, new_session=new_session)
            turn.lock, turn.tmp = hold, hold.path
            turn.entries.extend(hold.entries)
            try:
                turn.env = turn_env(cfg, policy, agent, base_env, hold=hold, lot=lot)
            except Exception:
                hold.release()
                raise
        if policy.worktrees:
            turn.worktrees_before = {w["path"] for w in list_worktrees(cwd)}
        if policy.deps and cwd and os.path.isdir(cwd):
            # #248: packages of the agent's worktree without node_modules get
            # the shared tree when it is already in the cache (never installs)
            from . import deps as deps_mod
            try:
                for done in deps_mod.link_ready(cwd, cache_root(cfg, policy)):
                    turn.entries.append({
                        "kind": "deps", "action": done["status"], "path": done["package"],
                        "agent": agent, "detail": ("node_modules -> %s" % done["target"]
                            if done["status"] == "linked" else
                            done.get("reason") or done.get("error"))})
            except Exception:
                pass                       # never blocks a turn
        turn.tmp_before = tmp_names()
        return turn

    def end(self, *, lot: str | None, turn_id: str, db=None, host: str = "") -> list[dict]:
        if self.off:
            return self.entries
        policy = self.policy
        scanned: list[str] = []        # worktrees already seen by the eviction scan
        scan_done = False
        scan_truncated = False
        try:
            if self.env and self.tmp and self.lock is not None and self.lock.exclusive_now():
                # L219: under the exclusive lock, or no eviction (another
                # runner holding it shared may be using the directory)
                root = tmp_root(self.cfg, policy)
                result = evict_lru([self.tmp], root, policy.tmp_quota,
                                   min_age=EVICT_MIN_AGE_S)
                scanned = list(result.get("worktrees") or ())
                scan_done = True
                scan_truncated = bool(result.get("truncated"))
                now = time.time()
                episode = tmp_episode(db, host, self.tmp, result, now=now)
                self.entries.extend(eviction_entries(
                    result, kind="tmp", path=self.tmp, quota=policy.tmp_quota,
                    agent=self.agent, lot=lot, since=episode["since"],
                    resolved=episode["resolved"], db=db, host=host, now=now))
        finally:
            if self.lock is not None:      # L219: the turn is over
                self.lock.release()
                self.lock = None
        if policy.worktrees and db is not None and (self.cwd or self.tmp):
            known_cwd = os.path.abspath(self.cwd) if self.cwd else ""
            others = None  # dossiers des autres agents, lus au premier besoin
            candidates = list_worktrees(self.cwd) if self.cwd else []
            seen = {os.path.abspath(wt["path"]) for wt in candidates}
            if self.tmp:
                # #5426 : un tour peut créer un worktree d'un AUTRE dépôt sous
                # son propre dossier temporaire ; `list_worktrees(cwd)` ne le
                # voit pas. Le relevé d'éviction vient de parcourir ce dossier
                # (racines git protégées) : on le réutilise, sinon on refait un
                # parcours borné. Seuls les worktrees liés (`.git` fichier)
                # sont suivis ici ; un clone a son propre ménage (#2743).
                if scan_done and not scan_truncated:
                    found_tmp = [p for p in scanned if _linked_worktree(p)]
                else:
                    found_tmp = worktrees_under(self.tmp)
                for path in found_tmp:
                    path = os.path.abspath(path)
                    if path in seen:
                        continue
                    wt = worktree_of(path)
                    if wt is None or wt.get("bare"):
                        continue
                    seen.add(path)
                    candidates.append(wt)
            for wt in candidates:
                if wt["path"] in self.worktrees_before \
                        or (self.cwd and wt["path"] == known_cwd) or wt.get("bare"):
                    continue
                under_tmp = bool(self.tmp) and _under(_real(wt["path"]), _real(self.tmp))
                if others is None:
                    others = _other_agent_cwds(db, self.agent)
                # L73b : `git worktree list` couvre tout le dépôt ; un worktree
                # d'un autre agent apparu pendant ce tour n'est pas à nous.
                mine = under_tmp or (others is not False
                                     and owns_worktree(wt["path"], self.cwd, others))
                branch = wt.get("branch") or ""
                served = None
                if under_tmp:
                    # #5426 : le dossier temporaire est propre à CET agent (il
                    # le tient sous verrou) ; la branche peut néanmoins nommer
                    # le lot que le worktree sert.
                    served = lot_of_worktree(db, self.agent, wt["path"], branch)
                elif not mine and others is not False:
                    # #1665 : hors du dossier de l'agent, la branche (ou le
                    # dossier) nomme le lot, et ce lot lui est assigné : c'est
                    # le sien, il suivra la fin de ce lot. Un worktree sous le
                    # dossier d'un AUTRE agent reste au sien (L73b).
                    ailleurs = any(other and _under(_real(wt["path"]), _real(other))
                                   for other in others)
                    if not ailleurs:
                        served = lot_of_worktree(db, self.agent, wt["path"], branch)
                        mine = served is not None
                repo = common_dir(wt["path"])
                if not repo and not under_tmp and self.cwd:
                    repo = common_dir(self.cwd)
                if not repo:
                    continue
                hk = storage.of(db).housekeeping
                row = hk.register_worktree(
                    host=host, path=wt["path"], repo=repo, agent=self.agent,
                    lot=(served or lot) if mine else None, turn_id=turn_id,
                    branch=branch, head=wt.get("head") or "")
                if row is None:
                    continue
                if mine:
                    if under_tmp:
                        detail = ("under the agent's temporary directory, whatever its "
                                  "repository, turn %s (%s); removed at the end of the lot "
                                  "if clean and integrated into the main branch"
                                  % (turn_id[:8], branch or "detached"))
                    else:
                        detail = ("appeared during turn %s (%s); removed at the end of the "
                                  "lot if clean and integrated into the main branch"
                                  % (turn_id[:8], branch or "detached"))
                else:
                    detail = ("%s: appeared during turn %s (%s) outside the agent's "
                              "directory; removed once orphaned (clean, pushed, idle for "
                              "24 h, no agent using it)"
                              % (UNATTRIBUTED, turn_id[:8], branch or "detached"))
                    hk.set_worktree_status(row["id"], "active", detail)
                self.entries.append({
                    "kind": "worktree", "action": "registered", "path": wt["path"],
                    "agent": self.agent, "lot": (served or lot) if mine else None,
                    "detail": detail})
        exclude = tuple(v for v in (self.env.get("TMPDIR"), self.env.get("AMEESH_CACHE_DIR"))
                        if v)
        found_all = new_tmp_entries(self.tmp_before, min_size=policy.orphan_min_size,
                                    exclude=exclude)
        signaled = self._signaled(db, host) if found_all else set()
        for found in found_all:
            if (found["path"], str(found["ino"]), str(found["dev"])) in signaled:
                continue  # #222: already signaled by another turn, its fate stays
            # #222: /tmp is shared by the whole host (other agents, other meshes
            # whose state directory is elsewhere, processes outside any turn):
            # nothing proves that this turn created the entry, so it is never
            # charged to it. Unattributed, it is never deleted
            # (`_orphan_verdict` keeps an entry without agent); #9761 names
            # this turn's agent as provisional owner after 24 h, for tracking
            # only. The `tmp_orphan` alert follows it, with its size and the
            # command, for as long as it exists.
            self.entries.append({
                "kind": "orphan", "action": "signaled", "path": found["path"],
                "bytes": found["bytes"], "agent": None, "lot": None,
                "detail": "%s: appeared in /tmp during turn %s of %s; /tmp is shared by "
                          "the host (other turns, other meshes, processes outside turns): "
                          "never deleted automatically; after 24 h this turn's witness "
                          "is named provisional owner for tracking only (#9761)"
                          % (UNATTRIBUTED, turn_id[:8], self.agent),
                "data": {"first_seen": time.time(),
                         "command": found["command"], "turn": turn_id, "witness": self.agent,
                         "lot": lot, "ino": found["ino"], "dev": found["dev"]}})
        return self.entries

    def _signaled(self, db, host: str) -> set:
        """#222: (path, inode, device) of the /tmp entries whose last line is
        a signal (sticky rule: a later turn does not take it again). Without
        database, or if the log cannot be read: none."""
        if db is None or not host:
            return set()
        try:
            rows = storage.of(db).housekeeping.latest_by_path(host, "orphan")
        except Exception:
            return set()
        return {(r.get("path"), str((r.get("data") or {}).get("ino")),
                 str((r.get("data") or {}).get("dev")))
                for r in rows if r.get("action") == "signaled"}


# --------------------------------------------------------------------------
# #8020 : balayage des dossiers temporaires du mesh dans /tmp et /dev/shm
# --------------------------------------------------------------------------

def sweep_roots() -> list[str]:
    """#8020 : les deux tmpfs partagés que le balayage visite (`/tmp` et
    `/dev/shm`, surchargés par les mêmes variables que la mesure)."""
    return [resources_mod.system_tmp(), resources_mod.system_shm()]


class PassProcs:
    """#8050 : le relevé `platform.user_paths` d'un passage, lu au plus une
    fois et seulement à la première demande (sur un runner CI chargé, la
    lecture de /proc/*/maps coûtait 5 à 6 s à un passage qui n'avait rien à
    juger). `get()` rend le relevé, ou False quand la lecture a échoué ;
    `reads` et `seconds` vont au journal du passage. Un relevé partagé peut
    dater du début du passage : chaque suppression le revérifie en direct
    (`tmp_holder`), un processus né depuis garde donc toujours l'entrée."""

    def __init__(self, allow=()):
        self.allow = tuple(allow or ())
        self.reads = 0
        self.seconds = 0.0
        self._value = None

    def get(self):
        if self._value is None:
            start = time.monotonic()
            try:
                self._value = platform.user_paths(allow=self.allow)
            except Exception:  # noqa: BLE001 - un passage de ménage ne lève jamais
                self._value = False
            self.reads += 1
            self.seconds += time.monotonic() - start
        return self._value

    def refresh(self):
        """#10975 : relit la table avant une décision qui ne revérifie pas
        chaque candidat en direct (l'éviction des fichiers de cache sous
        pression) ; un relevé pris en début de passe peut déjà être ancien."""
        self._value = None
        return self.get()


def tmp_sweep(policy: Policy, *, dry_run: bool = False, now: float | None = None,
              budget: PassBudget | None = None, roots=None, age: float | None = None,
              procs=None) -> dict:
    """#8020 : supprime les dossiers temporaires abandonnés du mesh de /tmp
    et /dev/shm.

    Un candidat est un enfant DIRECT d'une racine, de l'utilisateur, qui est
    un dossier ordinaire (jamais un lien), dont le nom porte un des préfixes
    du mesh (`policy.sweep_prefixes`, lus aux projets déclarés au canon), et
    dont la dernière activité (mtime ET ctime, contenu compris)
    remonte à plus de `age` (défaut `policy.sweep_age`, 6 h). Il est GARDÉ si
    un processus de l'utilisateur le tient (cwd, exécutable, fichier ouvert
    ou projeté, `platform.user_paths`), si la table des processus est
    illisible ou douteuse (`unreadable_ok` de l'hôte), si son contenu n'a pas
    pu être parcouru en entier (entrée illisible, point de montage, budget),
    ou si une copie Git y porte du travail non poussé (`tmp_git_work`) —
    dans ce dernier cas, seules les copies prouvées sauves sont retirées
    (`recover_tmp_git_copies`), puis le dossier. Une entrée est revérifiée
    (inode, propriétaire, enfant direct) juste avant sa suppression.

    `procs` : un relevé déjà lu, ou le `PassProcs` du passage ; la table
    n'est lue qu'au premier candidat à juger (#8050), jamais pour des
    racines sans dossier abandonné.

    `dry_run` rend le plan (chemins, tailles) sans rien supprimer. Rend
    `entries` (journal), `plan`, `skipped`, `bytes` libérés, `deleted` et
    `doubt`."""
    now = time.time() if now is None else float(now)
    age = policy.sweep_age if age is None else float(age)
    roots = sweep_roots() if roots is None else list(roots)
    entries: list[dict] = []
    plan: list[dict] = []
    skipped: list[str] = []
    deleted: list[dict] = []
    total = 0
    out = {"entries": entries, "plan": plan, "skipped": skipped,
           "bytes": 0, "deleted": deleted, "doubt": ""}
    if not policy.sweep:
        skipped.append("tmp sweep disabled by policy (`sweep: false`)")
        return out
    lazy = procs if isinstance(procs, PassProcs) else PassProcs(policy.unreadable_ok)
    if procs is not None and lazy is not procs:
        lazy._value = procs                 # relevé déjà lu par l'appelant
    table = None
    doubt = ""
    uid = os.getuid()
    for root in roots:
        if not root:
            continue
        if budget is not None and budget.expired():
            budget.timed_out = True
            skipped.append("tmp sweep: pass budget reached, %s left for the next pass"
                           % root)
            break
        try:
            names = sorted(os.listdir(root))
        except OSError as exc:
            skipped.append("tmp sweep: %s unreadable (%s)" % (root, exc.strerror or exc))
            continue
        for name in names:
            if not name.startswith(policy.sweep_prefixes):
                continue
            path = os.path.join(root, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            if st.st_uid != uid:
                skipped.append("tmp sweep %s kept: belongs to another user" % path)
                continue
            if budget is not None and budget.expired():
                budget.timed_out = True
                skipped.append("tmp sweep: pass budget reached, %s left for the next pass"
                               % root)
                break
            scan = scan_activity(path, budget=budget, now=now)
            idle = now - float(scan.get("latest") or 0)
            if idle < age:
                continue                    # récent : ni candidat ni bruit
            item = {"kind": "tmp_sweep", "path": path, "bytes": scan["bytes"],
                    "agent": None, "lot": None}
            if not scan.get("complete"):
                plan.append(dict(item, action="garde",
                                 detail="%s kept: %s" % (path, scan.get("why") or "unreadable")))
                skipped.append("tmp sweep %s kept: %s" % (path, scan.get("why") or "unreadable"))
                continue
            if table is None:
                # #8050 : premier candidat à juger, la table est lue ici
                table = lazy.get()
                if not table or not getattr(table, "available", False):
                    out["doubt"] = "process table unreadable on this host"
                    skipped.append("tmp sweep: %s; nothing deleted" % out["doubt"])
                    return out
                doubt = table.doubt()
                if doubt:
                    out["doubt"] = doubt
                    skipped.append("tmp sweep: %s; nothing deleted" % doubt)
            held = table.holders(_real(path))
            if held:
                plan.append(dict(item, action="garde",
                                 detail="held by process %s" % held[0]))
                skipped.append("tmp sweep %s kept: held by process %s"
                               % (path, held[0]))
                continue
            if doubt:
                plan.append(dict(item, action="garde",
                                 detail="process table doubtful: %s" % doubt))
                continue
            copies, git_doubt = _git_copies_report(path)
            if git_doubt:
                plan.append(dict(item, action="garde",
                                 detail="git copies not fully inspected (%s)" % git_doubt))
                skipped.append("tmp sweep %s kept: git copies not fully inspected (%s)"
                               % (path, git_doubt))
                continue
            work = tmp_git_work(path, build_artifacts.rules_of(policy.artifacts),
                                report=(copies, git_doubt),
                                allow=policy.unreadable_ok)
            if work:
                command = tmp_recovery_command(path, report=(copies, git_doubt))
                plan.append(dict(item, action="garde",
                                 detail="git work to keep — %s ; inspect with: %s"
                                        % (work, command)))
                skipped.append("tmp sweep %s kept: git work — %s ; inspect with: %s"
                               % (path, work, command))
                continue
            # dernière vérification en direct : un processus a pu naître depuis
            # le relevé ; une lecture impossible est un doute, on garde.
            holder = tmp_holder(path, allow=policy.unreadable_ok)
            if holder:
                plan.append(dict(item, action="garde", detail=holder))
                skipped.append("tmp sweep %s kept: %s" % (path, holder))
                continue
            detail = ("unreferenced %s directory, unchanged for %s (sweep after %s)"
                      % (os.path.basename(root), fmt_idle(idle), fmt_idle(age)))
            plan.append(dict(item, action="suppression", detail=detail,
                             command="rm -rf -- %s" % shlex.quote(path)))
            if dry_run:
                continue
            if copies:
                ok, error, _repos = recover_tmp_git_copies(path, report=(copies, git_doubt))
                if not ok:
                    skipped.append("tmp sweep %s kept: git copy removal refused — %s"
                                   % (path, error))
                    continue
            errors: list = []
            try:
                freed = _remove_tmp_entry(path, root, st.st_ino, st.st_dev,
                                          errors=errors)
            except (OSError, RefusedDeletion) as exc:
                skipped.append("tmp sweep %s kept: deletion refused — %s" % (path, exc))
                continue
            if os.path.lexists(path):
                cause = _cause_text(errors[0][1]) if errors else "entry still present"
                skipped.append("tmp sweep %s kept: deletion failed — %s" % (path, cause))
                entries.append(dict(item, action="failed", bytes=freed,
                                    detail="%s; deletion failed: %s" % (detail, cause)))
                continue
            total += freed
            deleted.append({"path": path, "bytes": freed})
            entries.append(dict(item, action="deleted", bytes=freed, detail=detail))
    out.update(bytes=total)
    return out


def _paquet_registered_worktrees(repos, root: str, budget=None, roots=()):
    """(#11124) (chemins réels des worktrees inscrits, doute) du cache.

    Seuls les worktrees d'un dépôt dont le worktree principal vit HORS du
    cache sont vivants : un dépôt dont le principal est dans le cache est un
    vestige de fixture, ses worktrees ne font pas exception. `repos=None`
    (liste des dépôts indisponible) rend un doute conservateur ; un chemin
    qui n'est pas un dépôt Git ou dont le pointeur `.git` de worktree est
    cassé (gitdir disparu) est ignoré. `roots` (racines de worktrees de
    l'hôte) ajoute leurs dépôts enfants, pour retrouver aussi un worktree
    d'un clone hors du registre des agents (ex. `ameesh-packets`)."""
    if repos is None:
        return None, "liste des dépôts indisponible"
    root_real = _real(root)
    paths: set = set()
    doubt = ""
    candidates = set(repos)
    for base in roots or ():
        if not base or not os.path.isdir(base) or os.path.islink(base):
            continue
        try:
            with os.scandir(base) as it:
                for entry in it:
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        # #11124 (relecture) : un clone omis ici pourrait
                        # inscrire un worktree sous le cache ; la liste
                        # incomplète est un doute conservateur.
                        doubt = doubt or ("entrée illisible sous la racine "
                                          "worktree %s : %s" % (base, entry.path))
                        continue
                    if not is_dir:
                        continue
                    if (os.path.lexists(os.path.join(entry.path, ".git"))
                            or _bare_git_copy(entry.path)):
                        candidates.add(entry.path)
        except OSError:
            doubt = doubt or "racine worktree illisible : %s" % base
            continue
    seen: set = set()
    for repo in sorted(candidates):
        if budget is not None and budget.expired():
            return paths, "budget du passage épuisé"
        if not repo or not os.path.isdir(repo) or os.path.islink(repo):
            continue
        if not (os.path.lexists(os.path.join(repo, ".git"))
                or _bare_git_copy(repo)):
            continue
        if gitdir_broken(repo):
            # #11141 : un pointeur `.git` vers un gitdir disparu est un
            # worktree mort, pas un dépôt illisible (même règle que
            # `_paquet_live_worktree`) ; il ne peut plus rien inscrire.
            continue
        common = common_dir(repo, budget=budget)
        if not common:
            doubt = doubt or "dépôt illisible : %s" % repo
            continue
        key = _real(common)
        if key in seen:
            continue
        seen.add(key)
        listed = list_worktrees(repo, budget=budget)
        if not listed:
            doubt = doubt or "worktrees illisibles : %s" % repo
            continue
        main = listed[0].get("path") or ""
        if main and _under(_real(main), root_real):
            continue                    # dépôt du cache : worktrees = vestiges
        for wt in listed:
            path = wt.get("path")
            if path and not wt.get("bare"):
                paths.add(_real(path))
    return paths, doubt


def _paquet_live_worktree(path: str, root: str, budget=None):
    """(#11124) (vivant, dépôt principal, doute) d'un worktree lié du cache.

    `path` n'est vivant que si son marqueur `.git` est un fichier régulier
    vers un répertoire administratif existant et si `git worktree list` du
    dépôt le désigne encore, avec un worktree principal hors du cache. Un
    pointeur cassé est un worktree mort, pas un doute."""
    if os.path.islink(path) or not os.path.isdir(path):
        return False, "", ""
    marker = os.path.join(path, ".git")
    if os.path.islink(marker) or not os.path.isfile(marker):
        return False, "", ""
    pointer = gitdir_pointer(path)
    if not pointer:
        return False, "", ""
    try:
        os.stat(pointer)
    except FileNotFoundError:
        return False, "", ""
    except OSError:
        return False, "", "pointeur Git illisible : %s" % pointer
    repo = common_dir(path, budget=budget)
    if not repo:
        return False, "", "dépôt du worktree illisible : %s" % path
    listed = list_worktrees(repo, budget=budget)
    if not listed:
        return False, "", "worktrees du dépôt illisibles : %s" % path
    target = _real(path)
    if not any(_real(w.get("path") or "") == target and not w.get("bare")
               for w in listed):
        return False, "", ""
    main = listed[0].get("path") or ""
    if main and _under(_real(main), _real(root)):
        return False, "", ""            # worktree d'un dépôt du cache (fixture)
    return True, main, ""


def paquet_cache_sweep(policy: Policy, *, dry_run: bool, now: float,
                       budget=None, procs=None, root: str | None = None,
                       repos=None) -> dict:
    """Retire les entrées abandonnées du cache des compositions (#10979, #11124).

    Un worktree vivant — inscrit dans `git worktree list` d'un dépôt dont le
    worktree principal est hors du cache, même imbriqué dans une entrée et
    même sans marqueur `.git` — et toute inspection incomplète (entrée
    illisible, copies Git non inspectées, liste des worktrees inscrits
    indisponible ou partielle) sont conservés. Les copies Git de fixtures
    (`.git` de dépôt principal ou imbriqué) ne sont plus une garde à elles
    seules : sans worktree inscrit, l'entrée est un vestige de série vieux
    de plus de 24 h. Les entrées
    illisibles sont signalées ; en passe réelle, celles qui appartiennent à
    ce compte sont rendues lisibles avant nouvelle lecture. `repos` est la
    liste des dépôts connus de l'hôte pour retrouver un worktree dont le
    marqueur `.git` a disparu (`None` = liste indisponible, doute
    conservateur). Les contrôles de détenteur sont refaits juste avant chaque
    suppression ; aucun lien ni montage n'est suivi."""
    root = root or os.environ.get("AMEESH_PAQUET_CACHE_ROOT") or os.path.expanduser("~/.cache/ameesh/paquet-auto")
    out = {"entries": [], "plan": [], "skipped": [], "bytes": 0}
    if not os.path.isdir(root) or os.path.islink(root):
        return out
    lazy = procs or PassProcs(policy.unreadable_ok)
    table = None
    registered = False
    registered_paths = None
    doubt_registered = ""
    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        out["skipped"].append("paquet cache unreadable: %s" % exc)
        return out
    for name in names:
        if budget is not None and budget.expired():
            out["skipped"].append("paquet cache: pass budget reached")
            break
        path = os.path.join(root, name)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if (stat.S_ISLNK(st.st_mode) or
                not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode))):
            continue
        # Filtre bon marché pour les nombreuses entrées récentes.
        if now - max(st.st_mtime, st.st_ctime) < 86400:
            continue
        if st.st_uid != os.getuid():
            item = {"kind": "paquet_cache", "path": path, "bytes": 0,
                    "agent": None, "lot": None}
            out["plan"].append(dict(
                item, action="garde",
                detail="propriétaire uid %d, hors du compte" % st.st_uid))
            out["skipped"].append(
                "paquet cache %s kept: propriétaire uid %d, hors du compte"
                % (path, st.st_uid))
            continue
        scan = scan_activity(path, budget=budget, now=now)
        repaired = False
        if (not scan["complete"] and not dry_run
                and str(scan.get("why") or "").startswith("unreadable")):
            # Cache jetable de ce compte : rendre nos propres entrées lisibles
            # permet de juger et de retirer un vestige laissé en mode 0311.
            _make_owned_dirs_writable(path)
            scan = scan_activity(path, budget=budget, now=now)
            repaired = True
        item = {"kind": "paquet_cache", "path": path, "bytes": scan["bytes"],
                "agent": None, "lot": None}
        if not scan["complete"]:
            why = scan.get("why") or "lecture incomplète"
            out["plan"].append(dict(item, action="garde",
                                    detail="entrée illisible, conservée : %s" % why))
            out["skipped"].append("paquet cache %s kept: entrée illisible (%s)"
                                  % (path, why))
            continue
        if now - float(scan["latest"] or 0) < 86400:
            continue
        target = _real(path)
        live = False
        live_detail = "worktree inscrit dans git worktree list"
        marker = os.path.join(path, ".git")
        if os.path.isfile(marker) and not os.path.islink(marker):
            live, main, doubt = _paquet_live_worktree(path, root, budget=budget)
            if live:
                live_detail = ("worktree inscrit dans git worktree list (%s)"
                               % main)
            elif doubt:
                out["plan"].append(dict(item, action="garde",
                                        detail="worktree non vérifiable : %s" % doubt))
                continue
        if not registered:
            registered_paths, doubt_registered = _paquet_registered_worktrees(
                repos, root, budget=budget,
                roots=getattr(policy, "worktree_roots", ()))
            registered = True
        # #11124 (relecture) : toute inspection incomplète de la liste des
        # worktrees inscrits est conservatrice, et une entrée qui CONTIENT un
        # chemin inscrit (à toute profondeur, même sans marqueur `.git`) est
        # gardée, quelle que soit la racine de l'entrée.
        why_registered = doubt_registered
        if registered_paths is None:
            why_registered = why_registered or "liste des dépôts indisponible"
        if why_registered:
            out["plan"].append(dict(
                item, action="garde",
                detail="worktrees inscrits non vérifiables : %s" % why_registered))
            out["skipped"].append(
                "paquet cache %s kept: worktrees inscrits non vérifiables (%s)"
                % (path, why_registered))
            continue
        inside = sorted(rp for rp in registered_paths if _under(rp, target))
        if inside:
            live = True
            live_detail = ("worktree inscrit dans git worktree list : %s"
                           % inside[0])
        if live:
            out["plan"].append(dict(item, action="garde", detail=live_detail))
            continue
        copies, doubt = _git_copies_report(path)
        if doubt:
            out["plan"].append(dict(item, action="garde",
                                    detail="inspection Git incomplète : %s" % doubt))
            continue
        nested_live = None
        nested_doubt = ""
        for copy in copies:
            if _real(copy) == target:
                continue                # racine déjà jugée (dépôt ou pointeur mort)
            cmarker = os.path.join(copy, ".git")
            if os.path.isfile(cmarker) and not os.path.islink(cmarker):
                ok, _main, cdoubt = _paquet_live_worktree(copy, root,
                                                          budget=budget)
                if ok:
                    nested_live = copy
                    break
                if cdoubt:
                    nested_doubt = cdoubt
                    break
        if nested_live:
            out["plan"].append(dict(item, action="garde",
                                    detail="worktree vivant dans l'entrée : %s"
                                           % nested_live))
            continue
        if nested_doubt:
            out["plan"].append(dict(item, action="garde",
                                    detail="worktree imbriqué non vérifiable : %s"
                                           % nested_doubt))
            continue
        if table is None:
            table = lazy.get()
            if not table or not getattr(table, "available", False) or table.doubt():
                out["skipped"].append("paquet cache: process table unreadable or incomplete")
                break
        held = table.holders(_real(path))
        if held or tmp_holder(path, allow=policy.unreadable_ok):
            out["plan"].append(dict(item, action="garde", detail="tenu par un processus ou inspection incomplète"))
            continue
        detail = "paquet cache unused for at least 24 h"
        if repaired and scan["complete"]:
            detail += " (droits réparés pour lecture)"
        out["plan"].append(dict(item, action="suppression", detail=detail))
        if dry_run:
            continue
        errors: list = []
        try:
            freed = _remove_tmp_entry(path, root, st.st_ino, st.st_dev,
                                      errors=errors)
        except (OSError, RefusedDeletion) as exc:
            out["skipped"].append("paquet cache %s kept: %s" % (path, exc))
            continue
        if os.path.lexists(path):
            cause = _cause_text(errors[0][1]) if errors else "entry still present"
            out["skipped"].append("paquet cache %s: deletion failed — %s"
                                  % (path, cause))
            out["entries"].append(dict(item, action="failed", bytes=freed,
                                       detail="%s; deletion failed: %s"
                                              % (detail, cause)))
            continue
        out["bytes"] += freed
        out["entries"].append(dict(item, action="deleted", bytes=freed, detail=detail))
    return out


# --------------------------------------------------------------------------
# un passage (exécuteur périodique, ou `ameesh menage`)
# --------------------------------------------------------------------------

def user_residue_inventory(home: str, *, budget=None) -> list[dict]:
    """Bounded read-only inventory; no path here is a deletion candidate."""
    found = []

    def directory(kind, path):
        if not os.path.isdir(path) or os.path.islink(path):
            return
        state = {}
        rows = _files(path, limit=10000, state=state, budget=budget, collect_links=False)
        total, oldest = 0, None
        for _name, size, mtime, info in rows:
            if stat.S_ISREG(info.st_mode):
                total += size
                oldest = mtime if oldest is None else min(oldest, mtime)
        found.append({"kind": kind, "path": path, "bytes": total,
                      "oldest_mtime": oldest, "partial": bool(state.get("truncated"))})

    directory("pip_cache", os.path.join(home, ".cache", "pip"))
    for parent, kind, pattern in (
            (os.path.join(home, "backups"), "backup_dump", r"mesh-avant-.*\.dump"),
            (os.path.join(home, ".local", "state", "ameesh"), "incident", r"incident-.*")):
        try:
            with os.scandir(parent) as entries:
                for count, item in enumerate(entries):
                    if count >= 10000 or (budget is not None and budget.expired()):
                        break
                    if not re.fullmatch(pattern, item.name):
                        continue
                    try:
                        info = item.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if kind == "incident" and stat.S_ISDIR(info.st_mode):
                        directory(kind, item.path)
                    elif kind == "backup_dump" and stat.S_ISREG(info.st_mode):
                        found.append({"kind": kind, "path": item.path,
                                      "bytes": _used_bytes(info), "oldest_mtime": info.st_mtime,
                                      "partial": False})
        except OSError:
            continue
    return found


def docker_residue_inventory(runtime, *, budget=None):
    """Report the rootless daemon's storage root; never modify it."""
    from . import docker_storage
    if (runtime is None or os.path.basename(getattr(runtime, 'binary', '')) != 'docker'
            or not hasattr(runtime, 'rootless')):
        return None
    if budget is not None and budget.expired():
        return {'partial': True, 'reason': 'pass budget exhausted'}
    rootless = runtime.rootless()
    if rootless is None:
        return {'partial': True, 'reason': 'Docker rootless status unavailable'}
    if rootless is not True:
        return None
    result = docker_storage._run(runtime, ['info', '--format', '{{json .DockerRootDir}}'])
    if result is None or result.returncode:
        return {'partial': True, 'reason': 'Docker root unavailable'}
    try:
        root = json.loads(result.stdout)
    except (ValueError, TypeError):
        return {'partial': True, 'reason': 'Docker root unreadable'}
    if not isinstance(root, str) or not os.path.isabs(root) or os.path.islink(root) or not os.path.isdir(root):
        return {'partial': True, 'reason': 'Docker root inaccessible'}
    state = {}
    rows = _files(root, limit=10000, state=state, budget=budget, collect_links=False)
    total, oldest = 0, None
    for _path, size, mtime, info in rows:
        if stat.S_ISREG(info.st_mode):
            total += size
            oldest = mtime if oldest is None else min(oldest, mtime)
    # Files can be unreadable or change during a live daemon's scan.
    return {'path': root, 'bytes': total, 'oldest_mtime': oldest, 'partial': True}


def measure(cfg, policy: Policy, budget: PassBudget | None = None,
            session_bindings=()) -> dict:
    """Occupation des dossiers gérés et du /tmp du système (lecture seule).

    L162 : dès que le /tmp en tmpfs atteint l'alerte (ou le seuil de pression
    par défaut, s'il est plus bas), ses `TMP_TOP` plus grosses entrées
    (`system_tmp_top`), que les alertes reprennent."""
    troot, croot = tmp_root(cfg, policy), cache_root(cfg, policy)
    agents: dict = {}
    if os.path.isdir(troot):
        for name in sorted(os.listdir(troot)):
            if budget is not None and budget.expired():
                budget.timed_out = True
                break                  # #3802: a bounded host pass
            full = os.path.join(troot, name)
            if name != MARKER and os.path.isdir(full) and not os.path.islink(full):
                agents[name] = size_of(full, budget=budget)
    caches: dict = {}
    cache_partial: list[str] = []
    from . import deps as deps_mod
    # Shared installs occupy the cache even when linking is disabled.
    for name in [n for n, _vars in cache_names(policy)] + [deps_mod.NM_DIR]:
        full = os.path.join(croot, name)
        if not os.path.isdir(full):
            continue
        if budget is not None and budget.expired():
            budget.timed_out = True
            cache_partial.append(name)
            continue
        state: dict = {}
        # #5022: shared installs routinely exceed WALK_LIMIT. Count the
        # entire tree, still bounded by the host pass's time budget.
        caches[name] = size_of(full, limit=(float("inf") if name == deps_mod.NM_DIR
                                          else WALK_LIMIT), budget=budget, state=state)
        if state.get("truncated"):
            cache_partial.append(name)
    # Harness-owned database: inventory only, never a deletion candidate.
    history = os.path.expanduser("~/.codex/thread_history_1.sqlite")
    histories = []
    histories_partial = False
    try:
        with os.scandir(os.path.dirname(history)) as scan:
            for count, item in enumerate(scan):
                if count >= 10000 or (budget is not None and budget.expired()):
                    histories_partial = True
                    break
                if not re.fullmatch(r"thread_history_.*\.sqlite", item.name):
                    continue
                try:
                    info = item.stat(follow_symlinks=False)
                except OSError:
                    histories_partial = True
                    continue
                if stat.S_ISREG(info.st_mode):
                    histories.append({"path": item.path, "bytes": info.st_size,
                                      "mtime": info.st_mtime})
    except FileNotFoundError:
        pass
    except OSError:
        histories_partial = True
    try:
        history_stat = os.lstat(history)
        history_bytes = history_stat.st_size if stat.S_ISREG(history_stat.st_mode) else None
    except OSError:
        history_bytes = None
    # A session id can have several bindings; only report an unambiguous lot.
    session_lots = {}
    for binding in session_bindings:
        ident, lot = binding.get("session_id"), binding.get("work_item_id")
        if ident and lot is not None:
            session_lots.setdefault(str(ident), set()).add(lot)
    sessions = {}
    for name in ("codex", "dsh"):
        root = os.path.expanduser("~/.%s/sessions" % name)
        if not os.path.isdir(root) or os.path.islink(root):
            continue
        state = {}
        rows = _files(root, limit=10000, state=state, budget=budget, collect_links=False)
        count, total, oldest = 0, 0, None
        files = []
        lot_totals = {}
        for path, size, mtime, info in rows:
            if not stat.S_ISREG(info.st_mode):
                continue
            count += 1
            total += size
            oldest = mtime if oldest is None else min(oldest, mtime)
            relative = os.path.relpath(path, root).split(os.sep)
            ident = None
            if name == "dsh":
                ident = next((part for part in relative[:-1]
                              if part.startswith("session-")), None)
            else:
                match = re.search(r"-([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\.jsonl$",
                                  relative[-1])
                ident = match.group(1) if match else None
            lots = session_lots.get(ident, set())
            lot = next(iter(lots)) if len(lots) == 1 else None
            if lot is not None:
                aggregate = lot_totals.setdefault(lot, {"lot": lot, "bytes": 0, "files": 0})
                aggregate["bytes"] += size
                aggregate["files"] += 1
            files.append({"path": path, "bytes": size, "mtime": mtime,
                          "session_id": ident, "lot": lot})
            files.sort(key=lambda entry: (-entry["bytes"], entry["path"]))
            del files[10:]
        ranked_lots = sorted(lot_totals.values(), key=lambda row: (-row["bytes"], str(row["lot"])))
        sessions[name] = {"path": root, "bytes": total, "files": count,
                          "oldest_mtime": oldest, "partial": bool(state.get("truncated")),
                          "entries": files, "entries_omitted": max(0, count - len(files)),
                          "lots": ranked_lots[:20],
                          "lots_omitted": max(0, len(ranked_lots) - 20)}
    system = resources_mod.fs_usage(resources_mod.system_tmp())
    fraction = resources_mod.tmpfs_fraction(system)
    shm = resources_mod.tmpfs_usage(resources_mod.system_shm())
    seuil = min(policy.tmpfs_alert, resources_mod.DEFAULT_MAX_TMPFS_USED)
    return {
        "tmp_root": troot, "tmp_bytes": sum(agents.values()), "tmp_by_agent": agents,
        "tmp_quota": policy.tmp_quota,
        "tmp_root_fstype": (resources_mod.fs_usage(troot).get("tmp_fstype")
                            if os.path.isdir(troot) else None),
        "cache_root": croot, "cache_bytes": sum(caches.values()), "cache_by_name": caches,
        "cache_quota": policy.cache_quota,
        "codex_thread_history_bytes": history_bytes,
        "codex_thread_histories": histories,
        "codex_thread_histories_partial": histories_partial,
        "session_residue": sessions,
        "user_residue": user_residue_inventory(os.path.expanduser("~"), budget=budget),
        "cache_partial": cache_partial,
        "cache_quota_exceeded": (True if sum(caches.values()) > policy.cache_quota
                                 else None if cache_partial else False),
        "system_tmp": system,
        "system_tmp_fraction": fraction,
        # #8020 : la mémoire partagée de l'hôte, mesurée à part de /tmp
        "system_shm": shm,
        "system_shm_fraction": shm.get("fraction"),
        "system_tmp_top": (tmp_top(budget=budget)
                           if fraction is not None and fraction >= seuil else []),
        "tmpfs_alert": policy.tmpfs_alert,
        "shm_alert": policy.shm_alert,
    }


def _lot_state(db, lot) -> str | None:
    try:
        ident = int(str(lot).lstrip("#"))
    except (TypeError, ValueError):
        return None
    row = storage.of(db).work.get(ident)
    return row.get("state") if row else None


def _cleanup_branch_lots(db, branch: str, agent: str = "") -> list[int]:
    """Recognise the dated basket convention without hiding a real lot.

    An unavailable registry retains the candidate, as does any existing lot.
    Only a valid compact date in the exact basket suffix may be disregarded.
    """
    from datetime import datetime

    lots = cited_lots(branch, agent=agent)
    match = re.fullmatch(r"lot/\d+(?:-\d+)*-panier-[a-z][a-z0-9]*-(\d{8})", branch)
    if not match:
        return lots
    date = match.group(1)
    try:
        datetime.strptime(date, "%Y%m%d")
        if storage.of(db).work.get(int(date)) is not None:
            return lots
    except Exception:  # noqa: BLE001 - registry uncertainty must retain the candidate
        return lots
    if lots and lots[-1] == int(date):
        return lots[:-1]
    return lots


def _worktree_lot_evidence(db, idents, branch: str, path: str,
                           budget: PassBudget | None = None) -> tuple[str | None, str]:
    """#6605: target and frozen source HEAD of an actually landed lot.

    A milestone on a rewritten packet commit proves the frozen source, not
    arbitrary later commits on its branch. Existing all-lots-ended,
    inactivity and process guards still apply.
    """
    targets, heads = set(), set()
    for ident in idents:
        try:
            work = storage.of(db).work
            item = work.get(int(str(ident).lstrip("#"))) or {}
        except Exception:
            return None, ""
        try:
            if item.get("branch_target"):
                targets.add(item["branch_target"])
            frozen = item.get("frozen_sha")
            if not frozen or item.get("branch") != branch or item.get("state") not in LOT_MERGED \
                    or (item.get("build_at") or 0) > (item.get("frozen_at") or 0):
                continue
            marks = work.milestones(int(str(ident).lstrip("#")), None)
            if any(m.get("kind") in ("merged", "delivered") and not m.get("annulled")
                   and (m.get("at_ts") or 0) >= (item.get("frozen_at") or 0)
                   for m in marks):
                heads.add(frozen)
        except Exception:  # unreadable registry cannot authorise removal
            continue
    if len(targets) == 1:
        target = next(iter(targets))
    elif targets:
        target = None  # conflicting targets: do not guess main
    else:
        configured = _git(["config", "--get", "ameesh.target"], path, budget=budget)
        target = (configured.stdout.strip() if configured is not None
                  and configured.returncode == 0 else "")
    return target, next(iter(heads)) if len(heads) == 1 else ""


def _mtime(path: str) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _lots_ended_ts(db, idents) -> float | None:
    """#3728 : l'instant où le dernier des lots `idents` a fini (`closed_ts`,
    sinon `updated_ts`, plus tard donc prudent) ; None si l'un est illisible."""
    moments = []
    for ident in idents:
        try:
            row = storage.of(db).work.get(int(str(ident).lstrip("#")))
        except Exception:  # registre illisible : rien n'est prouvé
            return None
        moment = (row or {}).get("closed_ts") or (row or {}).get("updated_ts")
        if moment is None:
            return None
        moments.append(float(moment))
    return max(moments) if moments else None


def _archive_due(db, idents, archive: dict | None, *, now: float, youngest: float,
                 orphan: bool = False) -> bool:
    """#3728 : la politique d'archivage est déclarée, TOUS les lots `idents`
    ont fini depuis plus de `after` et le worktree est inactif depuis autant.
    #8516 : un orphelin n'a aucun lot ; il attend au moins l'inactivité de la
    règle des orphelins (24 h) et la durée déclarée par l'hôte."""
    if not archive:
        return False
    after = float(archive["after"])
    if orphan:
        return now - youngest >= max(after, ORPHAN_WORKTREE_IDLE_S)
    ended_ts = _lots_ended_ts(db, idents)
    return ended_ts is not None and now - ended_ts >= after and now - youngest >= after


def _archive_dirty_worktree(path: str, repo: str, base: dict, *, why: str, st: dict, state,
                            archive: dict, now: float, dry_run: bool, artifacts, allow,
                            lock_path, journal_path, skip_roots,
                            held: str = "modified or untracked files",
                            orphan: bool = False, opaque: bool = False,
                            host: str = "", agent: str = "", resolve=None,
                            budget: PassBudget | None = None,
                            reserve_s: float = 0.0) -> dict:
    """#3728 : archive puis retrait d'un worktree gardé pour des fichiers
    modifiés ou non suivis (#3734 : ou seulement ignorés ; #4442 : ou des
    commits absents de la forge, alors aussi dans `HEAD.bundle`, `held`).
    #8516 : `orphan` applique la même voie à un worktree sans lot, `opaque`
    archive l'arbre entier quand Git ne sait plus lire son état.
    `plan` (action `archivage` en essai, `retrait`, `garde` ou `attend`),
    `entries` du journal, `removed`."""
    from . import housekeeping_archive
    after = float(archive["after"])
    due_after = max(after, ORPHAN_WORKTREE_IDLE_S) if orphan else after
    why = "%s; kept for %s, %s and idle for more than %s" % (
        why, held, "orphan" if orphan else "ended", fmt_idle(due_after))
    # #3802 B1 (cx2) : l'archivage et le retrait ne commencent pas dans la
    # réserve gardée aux phases suivantes.
    if budget is not None and budget.reserved(reserve_s):
        return {"plan": dict(base, action="attend",
                             detail="%s; pass budget reached: archive and removal "
                                    "left for the next pass" % why),
                "entries": [], "removed": False}
    if dry_run:
        size, _whole = build_artifacts.size_of(
            path, budget=_phase_budget(budget, reserve_s))
        return {"plan": dict(base, action="archivage", bytes=size, detail=why),
                "entries": [], "removed": False}
    made: dict = {}

    def verify_head() -> str:
        if not made:
            return ""
        head = _git(["rev-parse", "--verify", "HEAD"], path,
                    budget=budget.window(reserve_s) if budget is not None else None)
        if head is None or head.returncode or head.stdout.strip() != st.get("head"):
            return "HEAD changed since archive; kept"
        return ""

    def keep_archive() -> str:
        try:
            deadline = None if budget is None else budget.deadline - max(0.0, reserve_s)
            if opaque:
                made.update(housekeeping_archive.archive_opaque(
                    path, archive["root"], rules=build_artifacts.rules_of(artifacts),
                    lot=base.get("lot"), state=state or "", branch=st.get("branch") or "",
                    head=st.get("head") or "", repo=repo or "", now=now,
                    retention_s=float(archive["retention"]),
                    reason=st.get("reason") or "git status unreadable",
                    deadline=deadline))
            else:
                made.update(housekeeping_archive.archive(
                    path, archive["root"], rules=build_artifacts.rules_of(artifacts),
                    lot=base.get("lot"), state=state or "", branch=st.get("branch") or "",
                    head=st.get("head") or "", repo=repo or "", now=now,
                    retention_s=float(archive["retention"]), deadline=deadline))
            proof_time = 10.0 if budget is None else min(10.0, budget.window(reserve_s).remaining())
            if not st.get("pushed") or not housekeeping_archive.head_on_origin(
                    path, st["head"], timeout=proof_time):
                try:
                    made["offsite"] = housekeeping_archive.archive_private_origin(
                        path, st.get("head") or "", host, base.get("agent") or "")
                except housekeeping_archive.ArchiveRefused as private_exc:
                    try:
                        made["preserve"] = housekeeping_archive.preserve_on_origin(
                            path, st.get("head") or "", host,
                            os.path.basename(path.rstrip(os.sep)))
                    except housekeeping_archive.ArchiveRefused as preserve_exc:
                        return "not archived: %s; preserve branch refused: %s" % (
                            private_exc, preserve_exc)
        except (housekeeping_archive.ArchiveRefused, OSError) as exc:
            return "not archived: %s" % exc
        return ""

    outcome, freed, note, built = _remove_kept_worktree(
        path, repo or common_dir(path), st["gitdir"], artifacts=artifacts,
        allow=allow, lock_path=lock_path, journal_path=journal_path, skip_roots=skip_roots,
        idle_before=now - due_after,
        idle_note="worktree active within %s" % fmt_idle(due_after),
        archive=keep_archive, opaque=opaque, verify=verify_head,
        agent=agent, resolve=resolve, budget=budget, reserve_s=reserve_s)
    entries = [dict(base, kind="artifact", detail="%s; %s" % (why, b.pop("detail")), **b)
               for b in built]
    if made.get("offsite"):
        entries.append(dict(base, action="archive_verified", detail="private origin archive verified",
                            data={"offsite": made["offsite"]}))
    if made.get("preserve"):
        entries.append(dict(base, action="preserve_verified",
                            detail="preserve branch verified on origin: %s" %
                                   made["preserve"].get("ref"),
                            data={"preserve": made["preserve"]}))
    if outcome in ("garde", "attend"):
        if made:
            # removal refused after the archive: the archive goes, the
            # worktree stays as it was (nothing half done)
            shutil.rmtree(made["archive"], ignore_errors=True)
        return {"plan": dict(base, action=outcome, detail="%s; %s" % (why, note)),
                "entries": entries, "removed": False}
    if opaque:
        detail = "%s: opaque tree archived to %s (%d file(s), %d excluded dir(s), " \
                 "git state unreadable, kept until %s), deleted (logged trash), " \
                 "git worktree prune%s" % (
                     why, made.get("archive"), made.get("files", 0),
                     len(made.get("excluded") or ()),
                     time.strftime("%Y-%m-%d",
                                   time.gmtime(made.get("retain_until_ts") or now)),
                     "; %s" % note if note else "")
    else:
        conflicts_note = (", %d conflicted path(s)" % made["conflicts"]
                          if made.get("conflicts") else "")
        preserve_note = (", preserve branch %s" % made["preserve"].get("ref")
                         if made.get("preserve") else "")
        detail = "%s: archived to %s (%d tracked change(s)%s, %d untracked file(s), " \
                 "%d unpushed commit(s)%s, kept until %s), deleted (logged trash), " \
                 "git worktree prune%s" % (
                     why, made.get("archive"), made.get("tracked", 0), conflicts_note,
                     made.get("files", 0), made.get("commits", 0), preserve_note,
                     time.strftime("%Y-%m-%d",
                                   time.gmtime(made.get("retain_until_ts") or now)),
                     "; %s" % note if note else "")
    entries.append(dict(base, action="archived", bytes=freed, detail=detail, data={
        "archive": made.get("archive"), "archive_bytes": made.get("bytes"),
        "tracked": made.get("tracked"), "files": made.get("files"),
        "conflicts": made.get("conflicts"),
        "conflict_bytes": made.get("conflict_bytes"),
        "commits": made.get("commits"), "bundle_bytes": made.get("bundle_bytes"),
        "mode": made.get("mode") or "patches",
        "offsite": made.get("offsite"), "preserve": made.get("preserve"),
        "retain_until_ts": made.get("retain_until_ts"), "outcome": outcome}))
    return {"plan": dict(base, action="retrait", bytes=freed, detail=detail),
            "entries": entries, "removed": True}


def _worktree_agent_resolver(db):
    """#10019: resolve a runner unit spelling (possibly an old alias) to the
    registry primary for the worktree pass.

    `agent_names.resolve` leaves an unknown spelling unchanged, so a real
    primary is checked once with `get_exact`; anything else raises. The
    platform keeps the global doubt when this resolver cannot prove an
    identity (fail-closed). Results are cached for the pass."""
    from .agent_names import resolve as resolve_agent_name
    cache: dict[str, str] = {}

    def resolve(name: str) -> str:
        key = str(name or "")
        if key in cache:
            return cache[key]
        primary = resolve_agent_name(key, db=db,
                                     operation="housekeeping.worktree_agent")
        if primary == key and storage.of(db).agents.get_exact(key) is None:
            raise LookupError("unknown agent spelling: %s" % key)
        cache[key] = primary
        return primary

    return resolve


def _project_for_repo(cfg, repo: str) -> str:
    """Projet GitHub déclaré pour le dépôt d'un worktree (vide si inconnu)."""
    if cfg is None or not repo:
        return ""
    github = getattr(cfg, "github", None) or {}
    projects = github.get("projects") if isinstance(github, dict) else None
    if not isinstance(projects, dict) or not projects:
        return ""
    proc = _git(["remote", "get-url", "origin"], repo)
    origin = (proc.stdout.strip() if proc is not None and proc.returncode == 0 else "")
    match = re.search(r"github\.com[/:]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$",
                      origin)
    if not match:
        return ""
    slug = match.group(1).casefold()
    for name, value in projects.items():
        target = value.get("repo") if isinstance(value, dict) else value
        if isinstance(target, str) and target.strip().rstrip("/").removesuffix(".git").casefold() == slug:
            return str(name)
    return ""


def _listing_pilots(listing: list) -> list[str]:
    """Repli sans canon : les agents dont la projection `roles` nomme un rôle
    de pilotage (jamais un agent retiré)."""
    from .roles import ORCHESTRATOR_ROLES
    wanted = {str(role).casefold() for role in ORCHESTRATOR_ROLES}
    out = []
    for row in listing or ():
        if row.get("retired") or row.get("retired_ts") is not None:
            continue
        roles = row.get("roles")
        if isinstance(roles, str):
            try:
                roles = json.loads(roles)
            except ValueError:
                roles = [roles]
        if not isinstance(roles, list):
            roles = [roles] if roles else []
        if any(str(role or "").casefold() in wanted for role in roles):
            out.append(str(row.get("name") or ""))
    return sorted(name for name in out if name)


def _worktree_responsible(db, row: dict, lot, cfg=None) -> dict:
    """Responsable d'un worktree gardé : l'agent du lot, sinon le pilote du
    projet (jamais un nom codé en dur). Rend agent, source et projet."""
    work_row = None
    if lot is not None:
        try:
            work_row = storage.of(db).work.get(int(str(lot).lstrip("#")))
        except Exception:
            work_row = None
    work_row = work_row or {}
    assignee = str(work_row.get("assignee") or "").strip()
    project = str(work_row.get("app") or work_row.get("workstream") or "").strip()
    if not project:
        project = _project_for_repo(cfg, row.get("repo") or "")
    listing: list = []
    try:
        listing = storage.of(db).operations.listing()
    except Exception:
        listing = []
    retired_from = ""
    if assignee:
        # #11279 : un assigné retiré ne lit plus rien (`RecipientRetired`) ;
        # l'avis bascule vers son successeur vivant, sinon le pilote.
        by_name = {str(r.get("name") or ""): r for r in listing or ()}
        if not _is_retired_row(by_name.get(assignee)):
            return {"agent": assignee, "source": "lot", "project": project}
        retired_from = assignee
        try:
            from . import undeliverable
            heirs = undeliverable.successor(db, by_name.get(assignee))
        except Exception:
            heirs = []
        for heir in heirs:
            if heir in by_name and not _is_retired_row(by_name[heir]):
                return {"agent": heir, "source": "successor", "project": project,
                        "retired_from": retired_from}
    pilots: list = []
    try:
        from . import alert_briefs
        pilots = alert_briefs.project_pilots(project, listing, cfg=cfg, db=db)
    except Exception:
        pilots = []
    if not pilots:
        pilots = _listing_pilots(listing)
    pilots = [p for p in pilots if str(p) != retired_from]
    if pilots:
        out = {"agent": str(pilots[0]), "source": "pilot", "project": project}
    else:
        out = {"agent": "", "source": "unresolved", "project": project}
    if retired_from:
        out["retired_from"] = retired_from
    return out


def _is_retired_row(row) -> bool:
    """#11279 : ligne du registre d'un agent retiré (`ameesh agent retire`)."""
    row = row or {}
    return bool(row.get("retired") or row.get("retired_ts") is not None)


def _worktree_deadline_ts(db, idents, row: dict, lot, archive: dict | None, *,
                          now: float, youngest: float, orphan: bool,
                          foreign: bool) -> float:
    """Instant où la sortie mécanique du worktree gardé devient due."""
    if archive and archive.get("after"):
        due_after = float(archive["after"])
        if orphan or foreign:
            due_after = max(due_after, ORPHAN_WORKTREE_IDLE_S)
            base = youngest
        else:
            ended_ts = _lots_ended_ts(db, idents)
            base = ended_ts if ended_ts is not None else youngest
        return base + due_after
    return youngest + ORPHAN_WORKTREE_IDLE_S


def _notify_worktree_owner(db, host: str, row: dict, lot, *, owner: dict,
                           detail: str, why: str, deadline_ts: float, now: float,
                           store, dry_run: bool) -> dict | None:
    """Relance unique par lot (ou par orphelin) du responsable déterminé, avec
    l'échéance et la sortie mécanique annoncée. Un échec d'envoi ne retient
    pas le ménage ; il sera retenté au passage suivant."""
    if dry_run or db is None or not owner.get("agent"):
        return None
    lot_key = "" if lot is None else str(lot)
    path = row.get("path") or ""
    try:
        previous = store.latest_by_path(host, "worktree_owner", path=path)
    except Exception:
        previous = []
    for line in previous or ():
        data = line.get("data") or {}
        if line.get("action") == "owner_notified" and \
                str(data.get("lot") or "") == lot_key:
            return None
    recipient = owner["agent"]
    for line in previous or ():
        # #11279 : un refus `RecipientRetired` déjà consigné pour ce lot et ce
        # destinataire ne se renvoie pas ; l'échéance s'applique.
        data = line.get("data") or {}
        if line.get("action") == "owner_retired" and \
                str(data.get("lot") or "") == lot_key and \
                str(data.get("responsible") or "") == recipient:
            return None
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(deadline_ts))
    try:
        from . import housekeeping_archive
        branch = "preserve/%s/%s" % (
            housekeeping_archive._branch_part(host, "host"),
            housekeeping_archive._branch_part(os.path.basename(path.rstrip(os.sep)),
                                              "worktree"))
    except Exception:
        branch = "preserve/%s/%s" % (host, os.path.basename(path.rstrip(os.sep)))
    if owner.get("source") == "lot":
        who = "agent du lot"
    elif owner.get("source") == "successor":
        who = "successeur de %s, retiré" % owner.get("retired_from")
    else:
        who = "pilote du projet %s" % (owner.get("project") or "?")
        if owner.get("retired_from"):
            who += " (%s, agent du lot, est retiré)" % owner["retired_from"]
    body = (
        "Le ménage garde le worktree %s (lot %s ; %s).\n"
        "Responsable : %s (%s). Échéance : %s.\n"
        "D'ici l'échéance, poussez ou intégrez son travail, ou retirez-le.\n"
        "Passé l'échéance, le ménage poussera la branche de sauvegarde %s "
        "vers origin quand l'origine l'accepte, archivera les fichiers locaux "
        "puis retirera le worktree ; aucun commit non préservé n'est supprimé."
        % (path, ("#%s" % lot) if lot is not None else "(aucun)",
           detail, recipient, who, when, branch))
    key = "worktree-owner-" + hashlib.sha256(
        ("%s\0%s\0%s\0%s\0%d" % (host, path, lot_key, recipient,
                                  int(deadline_ts))).encode()).hexdigest()
    try:
        from . import mail
        message_id = mail.send(db, "ameesh", recipient, body, host=host,
                               kind="notify", idempotency_key=key)
    except storage.RecipientRetired:
        # #11279 : retiré entre la lecture du registre et le dépôt : consigné
        # une fois (clé de cause : lot, destinataire), jamais renvoyé en boucle.
        return {"kind": "worktree_owner", "action": "owner_retired", "path": path,
                "agent": recipient, "lot": lot,
                "detail": "owner notice refused: %s is retired" % recipient,
                "data": {"lot": lot_key, "responsible": recipient,
                         "deadline_ts": deadline_ts}}
    except Exception as exc:
        return {"kind": "worktree_owner", "action": "notify_failed", "path": path,
                "agent": recipient, "lot": lot,
                "detail": "owner notice failed (%s)" % type(exc).__name__}
    if not message_id:
        return None
    return {
        "kind": "worktree_owner", "action": "owner_notified", "path": path,
        "agent": recipient, "lot": lot,
        "detail": "owner notified (%s): deadline %s" % (who, when),
        "data": {"lot": lot_key, "responsible": recipient,
                 "source": owner.get("source"), "project": owner.get("project"),
                 "retired_from": owner.get("retired_from"),
                 "deadline_ts": deadline_ts, "message_id": message_id,
                 "preserve_branch": branch}}


def _worktree_pass(db, host: str, *, dry_run: bool,
                   protected: set[str], now: float,
                   running: set | None = None, artifacts=None,
                   allow=(), lock_path: str | None = None, journal_path: str | None = None,
                   skip_roots=(), known_agents=(),
                   blocked: dict | None = None,
                   archive: dict | None = None,
                   budget: PassBudget | None = None,
                   reserve_s: float = 0.0,
                   cursor=None, on_cursor=None, cfg=None) -> tuple[list[dict], list[dict]]:
    """Fin de lot des worktrees suivis : (lignes du journal, plan lisible).

    Garde-fous (L73b) avant tout retrait : worktree attribué à l'agent du
    tour (ou à un lot que sa branche ou son dossier nomme et qui lui est
    assigné, #1665), pas le dossier de travail d'un agent ni un dossier qui
    en contient un, agent propriétaire sans tour en cours (`running`), au
    moins `WORKTREE_MIN_AGE_S` depuis son enregistrement et depuis la
    dernière modification de son dossier, non verrouillé, aucun processus
    dedans, propre, et HEAD INTÉGRÉ à la branche principale distante (poussé
    ne suffit pas).

    L230: a worktree kept although its lot is merged (`LOT_MERGED`, state
    of the lot in ameesh) is removed once kept for more than a day for the
    same reason, if clean, pushed, without ignored files other than build
    output (`artifacts` rules), and with no process of the user inside by
    the strict check of the artifacts (`platform.user_paths`, `allow`);
    how: `_remove_kept_worktree` (host lock `lock_path`, journal
    `journal_path`, managed roots `skip_roots`).

    #3266 : l'attribution persistée est une trace, pas la branche courante :
    avant tout retrait, la branche ACTUELLE est relue et tous les lots
    qu'elle nomme, plus le lot persisté et ceux du dossier, doivent avoir
    fini (un lot ouvert, inconnu, ou une branche illisible garde le
    worktree).

    #1665 : un worktree orphelin — aucun lot nommé par sa branche ou son
    dossier — suit la même fin, mais après `ORPHAN_WORKTREE_IDLE_S` (24 h)
    d'inactivité, propre et poussé (la branche reste) ; c'est le ménage que
    l'owner a demandé le 15/10 14:50.

    `blocked` (#3396) : le dict que le passage remplit quand un doute sur les
    processus retient le retrait de worktrees de lots FINIS — `count` et le
    premier `detail` (qui nomme les processus et la clé du canon) ; le relevé
    d'hôte en fait l'alerte `housekeeping_blocked` après six heures.

    `archive` (#3728, #4442) : `after`, `retention` (secondes, de la fiche
    Host), `root`. Un worktree gardé pour des fichiers modifiés ou non suivis
    OU pour des commits absents de la forge, dont TOUS les lots nommés ont
    fini depuis plus de `after` et sans activité depuis autant, ni verrou git,
    ni sous-module, ni processus, est archivé (`housekeeping_archive` : patchs
    et `HEAD.bundle` des commits non poussés) puis retiré — copies étrangères
    comprises. Absent : il reste gardé. #8516 : un orphelin (aucun lot) suit
    la même archive après max(`after`, `ORPHAN_WORKTREE_IDLE_S`) d'inactivité ;
    un état Git illisible (`.git` cassé) passe par `archive_opaque` de l'arbre
    entier, qui ne prétend ni patch ni bundle, et un état Git lisible avec une
    branche illisible reste gardé (doute de #3266).

    #3802 (B1) : `reserve_s` garde aux phases suivantes cette part du budget ;
    la boucle s'arrête quand il ne reste que cela. `cursor` est le dernier
    `(created_ts, id)` examiné au passage précédent : la boucle reprend
    APRÈS lui (et repart au début après la fin), puis `on_cursor` reçoit le
    nouveau curseur — `None` quand tous les worktrees ont été examinés. Un
    hôte dont la phase worktrees dépasse le budget finit donc par tous les
    voir, au lieu de refaire les mêmes premiers à chaque passage."""
    entries: list[dict] = []
    plan: list[dict] = []
    blocked = blocked if blocked is not None else {}
    running = set(running or ())
    store = storage.of(db).housekeeping
    # #10019: a runner unit can carry an old agent spelling; comparisons with
    # the worktree's primary agent resolve both names first (global doubt when
    # the resolver cannot prove another identity).
    resolve_agent = _worktree_agent_resolver(db)
    # #2174: every tracked worktree — with the 500 oldest stuck, a capped
    # read never reached the newer ones (17/10: 822 on agents-1, 789 on
    # agents-2, 1 309 on the workstation)
    rows = store.worktrees(host, ("active", "kept"), limit=None)
    # #3802 (B1) : reprendre après le curseur du passage précédent, puis
    # boucler au début : un worktree ajouté avant le curseur n'est pas oublié.
    start = 0
    if cursor is not None and rows:
        try:
            after = (float(cursor[0]), int(cursor[1]))
        except (TypeError, ValueError, IndexError):
            after = None
        if after is not None:
            for index, row in enumerate(rows):
                try:
                    here = (float(row.get("created_ts") or 0), int(row.get("id")))
                except (TypeError, ValueError):
                    continue
                if here > after:
                    start = index
                    break
    ordered = rows[start:] + rows[:start]
    processed = 0
    last = None
    previous = None
    stopped = False
    # view of the budget that ends at the reserve: the git calls of one row
    # cannot eat the time kept for the following phases (#3802 B1, cx2)
    window = budget.window(reserve_s) if budget is not None else None
    for row in ordered:
        if budget is not None and (budget.expired()
                                   or budget.reserved(reserve_s)):
            # #3802 (B1) : le budget du passage s'arrête ici ; le curseur dit
            # où reprendre au prochain passage, et la réserve garde de quoi
            # faire tourner les phases suivantes.
            plan.append({"kind": "worktree", "path": "", "agent": None, "lot": None,
                         "action": "attend",
                         "detail": "pass budget reached: remaining worktrees left "
                                   "for the next pass"})
            break
        processed += 1
        previous = last
        last = row
        path, lot = row["path"], row.get("lot")
        branch = row.get("branch") or ""
        branch_checked = False
        branch_unreadable = False
        # #2182: the agent at the head of an `agent/`/`review/` branch is
        # known from the registry (else from the recorded agent), so its own
        # number is not read as a cited lot (`review/reviewer-02-1234`).
        branch_owner = branch_agent(branch, known_agents) or (row.get("agent") or "")
        base = {"kind": "worktree", "path": path, "agent": row["agent"], "lot": lot}
        if not os.path.isdir(path):
            plan.append(dict(base, action="disparu", detail=UNATTRIBUTED))
            if not dry_run:
                prune_worktrees(row.get("repo") or "", budget=window)
                store.set_worktree_status(row["id"], "gone",
                                          "directory gone (%s)" % UNATTRIBUTED)
                entries.append(dict(base, action="gone", detail="directory gone; "
                                    "git worktree prune (%s)" % UNATTRIBUTED))
            continue
        # #1665/#3266 : tout worktree suivi sans lot est relu — pas seulement
        # ceux marqués « non attribué » : la branche a pu citer le lot après
        # l'enregistrement, ou le dossier le nommer par une convention que le
        # registre d'alors ne lisait pas (`nexlink-<agent>-<lot>`, `.wt<lot>`,
        # #2743). L'attribution est PERSISTÉE pour que le registre dise ce que
        # le passage a prouvé ; la politique de fin de lot, elle, ne change
        # pas (aucune règle de suppression nouvelle, #3266).
        if lot is None:
            # Un processus dans le worktree : inutile de lire Git, on attend
            # (le test #2167 exige qu'aucune lecture Git ne soit faite).
            in_use, holder_detail = worktree_holders(path, allow=allow,
                                                      agent=row["agent"],
                                                      resolve=resolve_agent)
            if in_use:
                plan.append(dict(base, action="attend", detail=holder_detail))
                continue
            # La branche enregistrée est une trace, pas la vérité : un
            # worktree change de branche après la découverte (`topic` puis
            # `lot/432`). Relire la branche ACTUELLE avant toute attribution.
            # #8516 : un `.git` dont le répertoire administratif a disparu ne
            # répond plus, même sur HEAD ; la branche vide ne prouve rien (le
            # dossier peut encore nommer un lot, sinon la règle des orphelins
            # s'applique), l'appartenance se prouve plus bas par le pointeur
            # `.git`, et un état Git lisible avec une branche illisible garde
            # le worktree (doute inchangé, #3266).
            readable, branch = current_branch(path, budget=window)
            branch_checked = True
            if not readable:
                branch, branch_unreadable = "", True
            branch_owner = branch_agent(branch, known_agents) or (row.get("agent") or "")
            # Le dossier peut nommer un AUTRE agent que celui qui a vu
            # apparaître le worktree (`work/<agent>-<lot>` d'un voisin, le
            # dépôt commun étant partagé) : l'agent nommé fait foi et reste,
            # lot prouvé ou non (relecture #3266) ; un lot assigné ailleurs
            # laisse lot=None et suit la garde des copies étrangères.
            owner, _candidates = worktree_named_lots(
                path, known_agents or (row.get("agent") or "",))
            owner_detail = ""
            if owner and owner != (row.get("agent") or ""):
                row = dict(row, agent=owner)
                owner_detail = OWNER_DETAIL % owner
            lot = lot_of_worktree(db, row.get("agent") or "", path, branch,
                                  branch_owner=branch_owner, agents=known_agents)
            if lot is not None:
                detail = ATTRIBUTED_DETAIL % (lot, row.get("agent") or "?")
                if not dry_run:
                    store.set_worktree_attribution(row["id"], row.get("agent") or "",
                                                   lot, detail)
                    entries.append({"kind": "worktree", "action": "attributed",
                                    "path": path, "agent": row.get("agent"), "lot": lot,
                                    "detail": detail})
            elif owner_detail and not dry_run:
                store.set_worktree_attribution(row["id"], row.get("agent") or "",
                                               None, owner_detail)
                entries.append({"kind": "worktree", "action": "attributed",
                                "path": path, "agent": row.get("agent"), "lot": None,
                                "detail": owner_detail})
            base = {"kind": "worktree", "path": path, "agent": row["agent"], "lot": lot}
        # #3266 : TOUS les lots que la branche et le dossier nomment, y
        # compris inconnus, sont vérifiés avant le moindre retrait : un lot
        # fini ne prouve rien des autres encore servis (`wt-432-433` avec #432
        # ouvert, `wt-999999-433` avec #999999 absent). Le ménage des clones
        # applique déjà cette règle (#2743).
        idents = _cleanup_branch_lots(db, branch, agent=branch_owner)
        _owner, folder_idents = worktree_named_lots(
            path, known_agents or (row.get("agent") or "",))
        idents = list(dict.fromkeys(idents + folder_idents))
        named = cited_lot(branch, agent=branch_owner)
        if named is None:
            named = folder_idents[0] if folder_idents else None
        # #2174: a named lot that cannot be attributed (another agent's: a
        # review copy, a reassigned lot) follows the orphan rule once every
        # named lot has ended — 24 h idle, clean and pushed; an open, unknown
        # or unreadable lot proves nothing and the worktree stays.
        foreign = lot is None and named is not None
        if foreign:
            try:
                states = [_lot_state(db, ident) for ident in idents]
            except Exception:  # registre illisible : rien n'est prouvé
                states = [None]
            if any(state not in LOT_ENDED for state in states):
                plan.append(dict(base, action="garde",
                                 detail="named lot #%s not attributable" % named))
                continue
            state = states[0]
            lot = str(named)
            base["lot"] = lot
        else:
            state = _lot_state(db, lot) if lot else None
        ended = state in LOT_ENDED
        orphan = lot is None
        if not ended and not orphan:
            plan.append(dict(base, action="attend",
                             detail="lot %s" % (state or "unknown")))
            continue
        why = ("lot #%s %s%s" % (lot, state, " (assigned to another agent)" if foreign
                                 else "")) if ended else \
            "no lot named by the branch or the directory (orphan)"
        target = _real(path)
        if any(_under(_real(cwd), target) for cwd in protected):
            plan.append(dict(base, action="garde", detail="an agent's working directory"))
            continue
        if row["agent"] in running:
            plan.append(dict(base, action="attend",
                             detail="%s; turn in progress for %s" % (why, row["agent"])))
            continue
        moments = [float(row.get("created_ts") or now), _mtime(path)]
        youngest = max(m for m in moments if m is not None)
        floor = ORPHAN_WORKTREE_IDLE_S if orphan or foreign else WORKTREE_MIN_AGE_S
        if now - youngest < floor:
            plan.append(dict(base, action="attend",
                             detail="%s; created or modified less than %s ago" % (
                                 why, "24 h" if orphan or foreign else "an hour")))
            continue
        # #2167: holders (including unreadable processes) can retain the
        # whole host's worktrees; do not pay for Git before that decision.
        in_use, holder_detail = worktree_holders(path, allow=allow,
                                                  agent=row["agent"],
                                                  resolve=resolve_agent)
        if in_use:
            if ended:
                _blocked_by_holders(blocked, holder_detail)
            plan.append(dict(base, action="attend",
                             detail="%s; %s" % (why, holder_detail)))
            continue
        # #3266 (relecture cx3) : une attribution persistée n'est qu'une trace,
        # comme `row.branch` : la branche a pu changer depuis (`topic` →
        # `lot/432`). Avant CHAQUE décision de retrait, la branche ACTUELLE est
        # relue si elle ne l'a pas déjà été, et TOUS les lots qu'elle nomme,
        # PLUS le lot persisté et le dossier, sont vérifiés : un lot ouvert,
        # inconnu ou illisible prouve que le worktree sert encore. Lire la
        # branche pour attribuer ne dispense pas de cette vérification
        # (#3266, relecture cx3 : `nexlink-a2-431` sur `lot/431-432` attribue
        # #431, #432 restant en construction). La base (f71414d8), qui
        # n'attribuait jamais, n'avait rien à relire : ce garde protège
        # l'attribution persistée, il ne change pas la règle de fin de lot.
        if not branch_checked:
            readable, branch = current_branch(path, budget=window)
            branch_checked = True
            if not readable:   # #8516 : même doute, même voie opaque qu'au-dessus
                branch, branch_unreadable = "", True
            branch_owner = branch_agent(branch, known_agents) or (row.get("agent") or "")
        branch_idents = _cleanup_branch_lots(db, branch, agent=branch_owner)
        _named_owner, folder_idents = worktree_named_lots(
            path, known_agents or (row.get("agent") or "",))
        idents = list(dict.fromkeys(branch_idents + folder_idents + (
            [str(lot)] if lot is not None else [])))
        try:
            states = [_lot_state(db, ident) for ident in idents]
        except Exception:  # registre illisible : rien n'est prouvé
            states = [None]
        still = [(ident, state) for ident, state in zip(idents, states)
                 if state not in LOT_ENDED]
        if still:
            ident, state = still[0]
            detail = ("current branch names lot #%s %s; kept" % (
                ident, state or "unknown") if ident != str(lot) else
                "persisted lot #%s %s; kept" % (ident, state or "unknown"))
            plan.append(dict(base, action="garde", detail=detail))
            continue
        # #2180: a reused tracked path may now be a clone, a symlink or a
        # worktree of another repository. Old metadata never authorises it.
        # #8516: when the `.git` administrative directory is gone, Git cannot
        # answer `same_repository`; the `.git` pointer still proves the
        # repository it belonged to (opaque case, checked before any archive).
        from .housekeeping_discovery import _marker
        linked = _marker(path) == "linked"
        matched = linked and same_repository(
            path, row.get("repo") or "", budget=window)
        if linked and not matched:
            pointer = gitdir_pointer(path)
            repo_real = _real(row.get("repo") or "")
            matched = bool(pointer and repo_real and _under(_real(pointer), repo_real))
        if not matched:
            plan.append(dict(base, action="garde",
                             detail="linked worktree no longer matches its tracked repository"))
            continue
        target_ref, landed_head = _worktree_lot_evidence(db, idents, branch, path, window)
        st = worktree_state(path, budget=window, target=target_ref,
                            integrated_head=landed_head)
        def verify_original_head():
            current = _git(["rev-parse", "--verify", "HEAD"], path, budget=window)
            return ("HEAD changed or unreadable; kept" if current is None or current.returncode
                    or current.stdout.strip() != st.get("head") else "")
        if not st["exists"]:
            plan.append(dict(base, action="disparu", detail=why))
            if not dry_run:
                prune_worktrees(row.get("repo") or "", budget=window)
                store.set_worktree_status(row["id"], "gone", "directory gone (%s)" % why)
                entries.append(dict(base, action="gone", detail="directory gone; "
                                    "git worktree prune (%s)" % why))
            continue
        if st["locked"]:
            plan.append(dict(base, action="garde", detail="%s; %s" % (why, st["reason"])))
            continue
        broken = gitdir_broken(path)
        if (branch_unreadable or not st.get("status_readable", True)) and not broken:
            # #8516: Git reads the tree but not HEAD, or `git status` failed
            # while the administrative directory still exists (timeout under
            # load, `safe.directory`, lock) — the doubt of #3266 still keeps
            # it. The opaque route is reserved for a proven broken `.git`
            # pointer, whose archive holds the whole tree and claims no
            # patch, bundle nor branch.
            plan.append(dict(base, action="garde", detail=(
                "%s; current branch unreadable; kept" % why if branch_unreadable
                else "%s; git status unreadable with its administrative "
                     "directory present; kept" % why)))
            continue
        in_use, holder_detail = worktree_holders(path, allow=allow,
                                                  agent=row["agent"],
                                                  resolve=resolve_agent)
        if in_use:
            if ended:
                _blocked_by_holders(blocked, holder_detail)
            plan.append(dict(base, action="attend",
                             detail="%s; %s" % (why, holder_detail)))
            continue
        # #9642: a local bundle is not off-host preservation. An unreadable
        # HEAD cannot establish whether commits would be lost either. Never
        # start artifact or worktree removal without the external proof.
        if broken or not st.get("head"):
            detail = "%s; kept: unreadable HEAD cannot prove off-host preservation" % why
            plan.append(dict(base, action="garde", detail=detail))
            if not dry_run and (row["status"] != "kept" or row.get("detail") != detail):
                store.set_worktree_status(row["id"], "kept", detail)
                entries.append(dict(base, action="kept", detail=detail))
            continue
        # #4442 : le statut `kept` (et son alerte) porte la raison NORMALISÉE,
        # sans le SHA ni le nombre de fichiers : un détail qui bouge d'un
        # passage à l'autre ne remet plus la grâce de 24 h à zéro, et
        # #2182/#4442 : une copie étrangère non poussée n'est plus écartée du
        # flux — elle est gardée, signalée, puis archivée/retirée comme les
        # autres quand la politique d'archivage le permet.
        detail = kept_detail(why, st)
        # Responsable déterminé (agent du lot, sinon pilote du projet), relancé
        # une seule fois par lot avec l'échéance de la sortie mécanique.
        responsible = _worktree_responsible(db, row, lot, cfg=cfg)
        deadline_ts = _worktree_deadline_ts(
            db, idents, row, lot, archive, now=now, youngest=youngest,
            orphan=orphan, foreign=foreign)
        notice = _notify_worktree_owner(
            db, host, row, lot, owner=responsible, detail=detail, why=why,
            deadline_ts=deadline_ts, now=now, store=store, dry_run=dry_run)
        if notice:
            entries.append(notice)
        # L230: a worktree kept although its lot is merged goes once kept
        # (same reason) for more than a day, if clean and its HEAD is on the
        # remote: nothing is lost; its branch stays (not merged into main).
        # #1665: an orphan (or a lot that ended without integration) follows
        # the same end after ORPHAN_WORKTREE_IDLE_S of inactivity, clean and
        # pushed; the branch stays too.
        # Foreign copies always need 24 h of source/git inactivity, even
        # when the same integration failure has kept them for a day.
        grace = (not foreign and state in LOT_MERGED and row["status"] == "kept"
                 and row.get("detail") == detail
                 and now - float(row.get("checked_ts") or now) >= KEPT_MERGED_GRACE_S)
        abandoned = (ended or orphan) and now - youngest >= ORPHAN_WORKTREE_IDLE_S
        if (grace or abandoned) and st["clean"] and st["pushed"] and not st["submodules"]:
            idle_before = None if grace else now - ORPHAN_WORKTREE_IDLE_S
            if idle_before is not None:
                activity = build_artifacts.survey(path, build_artifacts.rules_of(artifacts),
                    skip_roots=skip_roots,
                    budget=_phase_budget(budget, reserve_s))
                if not activity["complete"] or activity["latest"] > idle_before:
                    plan.append(dict(base, action="garde", detail="%s; %s" % (
                        detail, activity["why"] or "worktree active within 24 h")))
                    continue
            leftovers = ignored_leftovers(path, build_artifacts.rules_of(artifacts),
                                          budget=window)
            if leftovers is None:
                hold = "ignored files unreadable (git status --ignored)"
            elif leftovers:
                hold = "%d ignored file(s) outside build artifacts (%s)" % (
                    len(leftovers), leftovers[0])
            else:
                procs = platform.user_paths(allow=allow, resolve=resolve_agent)
                held = procs.holders(path)
                doubt = procs.doubt(agent=row["agent"])
                if doubt:
                    hold = "%s (%s)" % (HOLDERS_UNREADABLE, doubt)
                else:
                    hold = ("processes inside (%s)" % ", ".join(held[:3])
                            if held else "")
            if leftovers and (ended or orphan) and st["head"] \
                    and _archive_due(db, idents, archive, now=now, youngest=youngest,
                                     orphan=orphan):
                # #3734 (dev3 N2) : gardé pour des fichiers ignorés seulement
                # (un `.env`, un `__pycache__`), lot fini depuis plus de
                # `after` : archivé puis retiré comme un worktree modifié,
                # mêmes gardes (en cas de doute, gardé)
                done = _archive_dirty_worktree(
                    path, row.get("repo") or "", base, why=why, st=st, state=state,
                    archive=archive, now=now, dry_run=dry_run, artifacts=artifacts,
                    allow=allow, lock_path=lock_path, journal_path=journal_path,
                    skip_roots=skip_roots, held="ignored files only",
                    orphan=orphan, host=host, agent=row["agent"],
                    resolve=resolve_agent, budget=budget, reserve_s=reserve_s)
                entries += done["entries"]
                plan.append(done["plan"])
                if done["removed"]:
                    store.set_worktree_status(row["id"], "removed", done["plan"]["detail"])
                continue
            if hold:
                if ended:
                    _blocked_by_holders(blocked, hold)
                plan.append(dict(base, action="garde", detail="%s; %s" % (detail, hold)))
                continue
            why = "%s; %s, clean and pushed" % (
                why, "kept for more than 24 h" if grace else "idle for more than 24 h")
            if dry_run:
                size, _whole = build_artifacts.size_of(
                    path, budget=_phase_budget(budget, reserve_s))
                plan.append(dict(base, action="retrait", bytes=size,
                                 detail=why + "; live origin proof required at removal"))
                continue
            from . import housekeeping_archive
            if not housekeeping_archive.head_on_origin(
                    path, st["head"], timeout=min(10.0, window.remaining()) if window else 10.0):
                plan.append(dict(base, action="garde", detail="origin no longer proves HEAD; kept"))
                continue
            outcome, freed, note, built = _remove_kept_worktree(
                path, row.get("repo") or common_dir(path, budget=window), st["gitdir"],
                artifacts=artifacts,
                allow=allow,
                lock_path=lock_path, journal_path=journal_path, skip_roots=skip_roots,
                idle_before=idle_before, verify=verify_original_head,
                agent=row["agent"], resolve=resolve_agent,
                budget=budget, reserve_s=reserve_s)
            entries += [dict(base, kind="artifact", detail="%s; %s" % (why, b.pop("detail")),
                             **b) for b in built]
            if outcome in ("garde", "attend"):
                plan.append(dict(base, action=outcome, detail="%s; %s" % (detail, note)))
                continue
            plan.append(dict(base, action="retrait", bytes=freed, detail=why))
            store.set_worktree_status(row["id"], "removed", why)
            entries.append(dict(base, action=outcome, bytes=freed,
                                detail="%s: clean and pushed, deleted (logged trash), "
                                       "git worktree prune%s" % (why, "; %s" % note if note
                                                                 else "")))
            continue
        # #3728/#4442 : gardé pour des fichiers modifiés ou non suivis, ou
        # pour des commits absents de la forge, lot fini depuis plus de
        # `after` : archivé (patchs + `HEAD.bundle` quand des commits ne sont
        # sur aucun remote) puis retiré (en cas de doute, gardé). #4442 : la
        # condition ne demande plus `pushed or integrated` — le bundle couvre
        # précisément le travail non poussé — et les copies étrangères
        # suivent la même fin au lieu d'être écartées avant ce bloc.
        # #8516 : un orphelin suit la même voie après l'inactivité des
        # orphelins ; un état Git illisible passe par l'archive opaque de
        # l'arbre entier (aucun patch ni bundle ne peut être prouvé).
        held_by_archive = None
        unreadable = not st.get("status_readable", True)
        opaque = unreadable and broken
        submodules_hold = bool(st["submodules"]) and not (
            opaque and st["submodules"] == "git directory of the worktree unknown")
        # Git's clean status excludes ignored files. Integration (including
        # packet evidence) never authorises discarding these local files.
        leftovers = []
        if st["clean"] and st["integrated"] and not submodules_hold:
            leftovers = ignored_leftovers(path, build_artifacts.rules_of(artifacts),
                                          budget=window)
            if leftovers is None:
                plan.append(dict(base, action="garde", detail=
                                 "ignored files unreadable (git status --ignored)"))
                continue
        unpushed = bool(st.get("head")) and not st["pushed"]
        unsaved = not st["clean"] or unpushed or bool(leftovers) or unreadable
        if archive and (ended or orphan) and unsaved and (st["head"] or opaque) \
                and not st["locked"] and not submodules_hold \
                and _archive_due(db, idents, archive, now=now, youngest=youngest,
                                 orphan=orphan):
            held = ("git state unreadable (opaque tree)" if opaque else
                    "ignored files only" if leftovers else _unsaved_work(st))
            done = _archive_dirty_worktree(
                path, row.get("repo") or "", base, why=why, st=st, state=state,
                archive=archive, now=now, dry_run=dry_run, artifacts=artifacts,
                allow=allow, lock_path=lock_path, journal_path=journal_path,
                skip_roots=skip_roots, held=held, orphan=orphan, opaque=opaque,
                host=host, agent=row["agent"], resolve=resolve_agent,
                budget=budget, reserve_s=reserve_s)
            entries += done["entries"]
            if done["plan"]["action"] != "garde":
                plan.append(done["plan"])
                if done["removed"]:
                    store.set_worktree_status(row["id"], "removed", done["plan"]["detail"])
                continue
            held_by_archive = done["plan"]
            # dev3 N3: the refusal is the kept reason, in the status and
            # the `kept` line (written when it changes), not only in a plan
            detail = held_by_archive["detail"]
        if not st["clean"] or not st["integrated"] or not st["pushed"] or submodules_hold or leftovers \
                or unreadable:
            if leftovers and held_by_archive is None:
                detail = "%s; %d ignored file(s) outside build artifacts (%s)" % (
                    detail, len(leftovers), leftovers[0])
            plan.append(held_by_archive or dict(base, action="garde", detail=detail))
            if not dry_run and (row["status"] != "kept" or row.get("detail") != detail):
                store.set_worktree_status(row["id"], "kept", detail)
                # #5426 : le signal de garde porte la taille du worktree (le
                # journal, donc `ameesh hosts`), sans l'inscrire dans le détail
                # de statut qui est normalisé (#4442) : la grâce de 24 h ne
                # repart pas à chaque passage. Relevé borné par le budget.
                size = size_of(path, budget=_phase_budget(budget, reserve_s))
                entries.append(dict(base, action="kept", detail=detail, bytes=size, data={
                    "reason": st["reason"],
                    "command": "git -C %s status ; git -C %s log --all --not --remotes"
                               % (shlex.quote(path), shlex.quote(path))}))
            continue
        # #3802 B1 (cx2) : le relevé d'octets du retrait est borné par le
        # temps qui reste, réserve déduite — il ne parcourt pas l'arbre entier
        # sous host-pass.
        # #9761 : `git worktree remove` peut durer jusqu'à `GIT_TIMEOUT` ; sans
        # cette marge, le retrait était refusé (« pass budget too short »), la
        # ligne marquée `kept` et le curseur l'abandonnait jusqu'au tour
        # complet suivant. On s'arrête AVANT elle : le curseur reste sur la
        # ligne précédente et la tranche suivante la reprend en tête.
        if window is not None and window.remaining() < GIT_TIMEOUT:
            plan.append(dict(base, action="attend",
                             detail="pass budget too short for a removal: "
                                    "worktree left for the next pass"))
            last = previous
            stopped = True
            break
        size = size_of(path, budget=_phase_budget(budget, reserve_s))
        plan.append(dict(base, action="retrait", bytes=size,
                         detail=why + ("; live origin proof required at removal" if dry_run else "")))
        if dry_run:
            continue
        from . import housekeeping_archive
        if not housekeeping_archive.head_on_origin(
                path, st["head"], timeout=min(10.0, window.remaining()) if window else 10.0) \
                or verify_original_head():
            if window is not None and window.remaining() < GIT_TIMEOUT:
                # #9761 B2 : un échec de preuve causé par le budget n'avance
                # pas le curseur ; la tranche suivante repose la question.
                plan[-1] = dict(base, action="attend",
                                detail="pass budget too short for the origin proof: "
                                       "worktree left for the next pass")
                last = previous
                stopped = True
                break
            plan[-1] = dict(base, action="garde", detail="origin no longer proves HEAD; kept")
            continue
        # #9761 B2 : le relevé de taille et la preuve d'origine consomment du
        # budget ; on re-vérifie JUSTE avant le retrait, qui peut durer
        # `GIT_TIMEOUT`. Même issue qu'au premier contrôle : attendre, sans
        # marquer `kept` ni avancer le curseur.
        if window is not None and window.remaining() < GIT_TIMEOUT:
            plan[-1] = dict(base, action="attend",
                            detail="pass budget too short for a removal after the "
                                   "origin proof: worktree left for the next pass")
            last = previous
            stopped = True
            break
        ok, error = remove_worktree(path, row.get("repo") or "", budget=window)
        if ok:
            store.set_worktree_status(row["id"], "removed", why)
            branch_note = delete_merged_branch(st["branch"], row.get("repo") or "") \
                if st["integrated"] else ""
            entries.append(dict(base, action="removed", bytes=size,
                                detail="%s: clean and integrated, git worktree remove%s" % (
                                    why, "; %s" % branch_note if branch_note else "")))
        elif error.startswith("pass budget"):
            # #9761 B2 : le refus de budget du retrait lui-même ne marque pas
            # `kept` et n'avance pas le curseur : la ligne est reprise.
            plan[-1] = dict(base, action="attend",
                            detail="pass budget too short for a removal: "
                                   "worktree left for the next pass")
            last = previous
            stopped = True
            break
        else:
            detail = "%s: removal refused by git — %s" % (why, error)
            store.set_worktree_status(row["id"], "kept", detail)
            entries.append(dict(base, action="kept", detail=detail))
    if on_cursor is not None:
        if not stopped and processed and processed >= len(rows):
            on_cursor(None)            # a full cycle was examined
        elif last is not None:
            try:
                on_cursor([float(last.get("created_ts") or 0), int(last["id"])])
            except (TypeError, ValueError):
                pass
    return entries, plan


def _remove_kept_worktree(path: str, repo: str, gitdir: str, *, artifacts, allow, lock_path,
                          journal_path, skip_roots=(), idle_before: float | None = None,
                          idle_note: str = "worktree active within 24 h", archive=None,
                          opaque: bool = False, verify=None, agent: str = "",
                          resolve=None,
                          budget: PassBudget | None = None, reserve_s: float = 0.0
                          ) -> tuple[str, int, str, list]:
    """L230/#1665: removal of a kept worktree (lot merged, or orphan), under the
    host lock of the deleting passes (`build_artifacts`). Its build output
    goes first like an idle worktree's (descriptors, journal, `.git`,
    filesystem and managed-root protections); then the tree must be fully
    clean, ignored files included (nothing exempt but an ignored link named by a
    rule, #7189); then the processes are
    read again, and the git lock (`<gitdir>/locked`) and submodules checked
    again (`submodules`), right before its directory, still the planned one,
    is renamed to a trash recorded in the journal and deleted; git forgets
    it (`git worktree prune`; `git worktree remove` cannot follow a renamed
    directory, its checks are the ones above, stricter).

    #3728 : `archive` (appelable, rend un refus ou "") remplace l'exigence
    d'un arbre propre : appelé sous le verrou, après la sortie de build, il
    archive les fichiers modifiés et non suivis ; un refus garde le worktree.
    #7189 : un lien ignoré nommé par une règle (`node_modules` partagé)
    n'empêche pas le retrait : il est délié, sa cible reste.

    (outcome, bytes freed, note, build output deleted): outcome `removed`,
    `partial` (gone from its path, something left in its trash), or `garde`
    / `attend` (note: why); the build output as journal entries (`path`,
    `action` `deleted` or `partial`, `bytes`, `detail`)."""
    built: list[dict] = []
    if not lock_path or not journal_path:
        return "garde", 0, "neither lock nor housekeeping journal", built
    # #3802 B1 (cx2) : le retrait ne commence pas dans la réserve gardée aux
    # phases suivantes ; son budget interne est celui qui reste, pas 600 s.
    if budget is not None and budget.reserved(reserve_s):
        return "garde", 0, "pass budget reached: removal left for the next pass", built
    window = budget.window(reserve_s) if budget is not None else None
    lock = build_artifacts._lock(lock_path)
    if lock is None:
        return "attend", 0, "another pass is deleting on the host", built
    try:
        journal = build_artifacts.Journal(journal_path)
        try:
            skip_ids = [tuple(r["id"]) for r in journal.records() if r.get("id")]
        except OSError as exc:
            return "garde", 0, "housekeeping journal unreadable (%s)" % (exc.strerror or exc), built
        work_budget = _phase_budget(budget, reserve_s)
        rules = build_artifacts.rules_of(artifacts)
        roots = [_real(p) for p in skip_roots if p]
        avoid = build_artifacts._identities(roots)
        real = _real(path)
        ident = build_artifacts.identity(real)
        parent_id = build_artifacts.identity(os.path.dirname(real))

        def check() -> str:
            # read again right before each rename: a process may have come in,
            # `git worktree lock` or a submodule may have been done meanwhile
            again = platform.user_paths(allow=allow, resolve=resolve)
            held = again.holders(path)
            refusal = again.doubt(agent=agent) or ("processus dedans (%s)" % ", ".join(held[:3])
                                                   if held else "")
            if not refusal and verify is not None:
                refusal = verify()
            # #8516: an opaque archive is precisely the case where the git
            # administrative directory may be gone; the `.gitmodules` check
            # below still refuses a real submodule tree.
            if refusal or (not gitdir and not opaque):
                return refusal or "git directory of the worktree unknown"
            if gitdir and os.path.lexists(os.path.join(gitdir, "locked")):
                return "locked (git worktree lock)"
            subs = submodules(path, gitdir)
            if opaque and subs == "git directory of the worktree unknown":
                subs = ""
            return "sous-modules (%s)" % subs if subs else ""

        def notes(done: dict) -> str:
            more = done["left"][:3] + done["errors"][:3]
            if done["stopped"]:
                more.append("budget de temps atteint")
            return " ; ".join(more)

        freed = 0
        found = build_artifacts.survey(path, rules, skip_roots=skip_roots, skip_ids=skip_ids,
                                       budget=work_budget)
        if not found["complete"]:
            return "garde", 0, "artifacts: %s" % found["why"], built
        if idle_before is not None and found["latest"] > idle_before:
            return "garde", 0, idle_note, built
        if ident is None or found["identity"] != ident:
            return "garde", 0, "directory changed during the pass", built
        if not opaque:
            for artifact in found["artifacts"]:
                inside = [r for r in roots if _under(r, _real(artifact))]
                refusal = ("contains a managed root (%s)" % inside[0]) if inside else \
                    build_artifacts.tracked(path, artifact, budget=window, report_tracked=True)
                if refusal is None:
                    # Preserve tracked files until the whole worktree passes
                    # its normal clean-state or archive checks below.
                    continue
                if not refusal:
                    try:
                        done = build_artifacts.remove_artifact(
                            artifact, path, root=(real, ident), journal=journal, rules=rules,
                            avoid=avoid, budget=work_budget, check=check)
                    except (OSError, ValueError) as exc:
                        refusal = str(exc)
                    else:
                        freed += done["bytes"]
                        refusal = notes(done) and "partly deleted: %s" % notes(done)
                        built.append({"path": artifact, "bytes": done["bytes"],
                                      "action": "partial" if refusal else "deleted",
                                      "detail": refusal or "regenerable build output",
                                      "data": {"worktree": path, "trash": done["trash"]}})
                if refusal:
                    return "garde", freed, "artifact %s: %s" % (artifact, refusal), built
        if archive is not None:
            refusal = archive()
            if refusal:
                return "garde", freed, refusal, built
            # Archiving and the off-host push can take time. A writer may have
            # changed a file after its contents were copied without changing
            # HEAD. Recheck the idle guard before moving the tree to trash.
            if idle_before is not None:
                again = build_artifacts.survey(path, rules, skip_roots=skip_roots,
                                               skip_ids=skip_ids, budget=work_budget)
                if not again["complete"] or again["identity"] != ident:
                    return "garde", freed, "worktree rescan incomplete or changed", built
                if again["latest"] > idle_before:
                    return "garde", freed, "worktree changed during archive", built
        else:
            # the build output is gone; its links (#7189) were never artifacts
            leftovers = ignored_leftovers(path, budget=window, links=rules)
            if leftovers is None:
                return "garde", freed, "git state unreadable (git status --ignored)", built
            if leftovers:
                return "garde", freed, "%d untracked or ignored file(s) (%s)" % (
                    len(leftovers), leftovers[0]), built
        try:
            done = build_artifacts.remove_worktree_dir(
                path, (real, ident), parent_id, journal=journal, avoid=avoid,
                budget=work_budget, check=check)
        except (OSError, ValueError) as exc:
            return "garde", freed, "removal refused: %s" % exc, built
        prune_worktrees(repo, budget=window)
        freed += done["bytes"]
        if notes(done):
            return "partial", freed, "left in %s: %s" % (done["trash"], notes(done)), built
        return "removed", freed, "", built
    finally:
        lock.close()


def _shared_roots() -> tuple:
    """#248: the shared Rust target dirs (systemd drop-in), never entered."""
    return (os.path.expanduser("~/.cache/cargo-target"),)


def _artifact_pass(db, host: str, policy: Policy, *, cwd_of: dict, dry_run: bool,
                   now: float, skip_roots=(), lock_path: str | None = None,
                   journal_path: str | None = None, running=(), known_agents=(),
                   budget: PassBudget | None = None,
                   reserve_s: float = 0.0, retired_cwds=()) -> dict:
    """L230: the worktrees of the repositories of the registered agents (and
    the tracked ones), their build artifacts deleted once idle; in a thread
    at the lowest priority, one worktree at a time.

    #10365 : `retired_cwds`, working directories of retired agents only (no
    active agent works there): their main checkout is a candidate as well.

    #3195: an idle worktree keeps them while the agent it is charged to is in
    turn (`running`), or while a lot recorded for it (tracked worktree, R2
    cx1) or named by its branch or its directory is open (an unknown id names
    no lot; an unreadable state or record keeps it). A worktree of the clone
    an agent works in is that agent's. #3956 : quand TOUS les lots cités sont
    finis, l'inactivité exigée est `artifact_ended_idle` (plus courte) — plus
    rien ne s'y reconstruit ; le dossier de travail d'un agent n'est plus
    exempté par son seul statut, seules les mêmes gardes (lot ouvert, tour,
    processus dedans, doute) le retiennent."""
    from . import housekeeping_clones

    rules = build_artifacts.rules_of(policy.artifacts)
    tracked = storage.of(db).housekeeping.worktrees(host, ("active", "kept"), limit=None)
    owner = {_real(row["path"]): row["agent"] for row in tracked}
    recorded = {_real(row["path"]): row.get("lot") for row in tracked
                if row.get("lot") not in (None, "")}
    agents = sorted(cwd_of.items(), key=lambda item: -len(item[1]))
    clone_of = {_real(cwd): name for name, cwd in cwd_of.items()}
    names = tuple(known_agents or ()) or tuple(cwd_of)
    main_of: dict[str, str] = {}
    states: dict[int, str | None] = {}

    def owner_of(path: str):
        real = _real(path)
        if real in owner:
            return owner[real]
        return next((name for name, cwd in agents if _under(real, _real(cwd))), None) \
            or clone_of.get(main_of.get(real, ""))

    def cited(wt: dict):
        """Les lots nommés par un worktree (None si un lot enregistré est illisible)."""
        branch = wt.get("branch") or ""
        lots = []
        if _real(wt["path"]) in recorded:
            # R2 cx1: the lot the tracked worktree was registered for counts
            # first, whatever its branch or directory names
            try:
                lots.append(int(str(recorded[_real(wt["path"])]).lstrip("#")))
            except ValueError:
                return None
        lots += cited_lots(branch, agent=branch_agent(branch, names)) \
            + housekeeping_clones.named_lots(os.path.basename(os.path.normpath(wt["path"])),
                                             names)
        return list(dict.fromkeys(lots))

    def lot_state(ident: int) -> str | None:
        if ident not in states:
            states[ident] = _lot_state(db, ident)
        return states[ident]

    def ended_of(wt: dict) -> bool:
        """#3956 : au moins un lot cité, et TOUS finis — plus rien ne s'y
        reconstruit, ses sorties régénérables peuvent partir plus tôt."""
        lots = cited(wt)
        if not lots:
            return False
        for ident in lots:
            state = lot_state(ident)
            if state is None or state not in LOT_ENDED:
                return False
        return True

    def keep(wt: dict) -> str:
        agent = owner_of(wt["path"])
        if agent and agent in running:
            return "turn in progress for %s" % agent
        lots = cited(wt)
        if lots is None:
            return "recorded lot %r unreadable" % (recorded[_real(wt["path"])],)
        for ident in lots:
            state = lot_state(ident)
            if state is not None and state not in LOT_ENDED:
                return "lot #%d %s" % (ident, state)
        return ""

    def listed(seed: str) -> list[dict]:
        return list_worktrees(seed, budget=budget)

    def candidates() -> list[dict]:
        found = build_artifacts.worktrees(seeds, listed, mains=retired_cwds)
        main_of.update((_real(wt["path"]), _real(wt["main"])) for wt in found)
        return found

    seeds = list(cwd_of.values()) + [row["path"] for row in tracked]
    skip = tuple(skip_roots) + _shared_roots()
    seconds = build_artifacts.PASS_BUDGET_S
    if budget is not None:
        # #3802 (B1) : l'artefact ne mange pas la réserve des phases suivantes
        seconds = min(seconds, max(0.0, budget.remaining() - reserve_s))
    return build_artifacts.gently(
        lambda: build_artifacts.run(
            candidates(), rules,
            idle_s=policy.artifact_idle,
            ended_idle_s=policy.artifact_ended_idle, ended_of=ended_of,
            protected=list(cwd_of.values()), skip_roots=skip,
            owner_of=owner_of, keep=keep, dry_run=dry_run, now=now,
            allow=policy.unreadable_ok, lock_path=lock_path, journal_path=journal_path,
            budget_s=seconds))


def reap_containers(runtime, db, host: str, *, dry_run: bool = False,
                    only_turn: str | None = None,
                    budget: PassBudget | None = None) -> dict:
    """Conteneurs de l'hôte (L73) : ceux qu'un tour d'ameesh a lancés
    (étiquette `ameesh.turn`) sont supprimés une fois leur tour fini — ou,
    s'ils portent `ameesh.lot`, une fois le lot fini ; les autres sont
    seulement signalés, avec la commande proposée.

    #1411 : le relevé couvre aussi les conteneurs ARRÊTÉS (`ps -a`) — un
    conteneur étiqueté sorti ou jamais démarré ne consomme plus de
    processus, mais retient sa couche et ses volumes anonymes, et restait
    invisible du ménage comme de la mesure. Une base de test d'un lot ENCORE
    OUVERT reste gardée jusqu'à la fin du lot (L73) : une photographie de
    l'état des tours ne prouve pas l'absence d'usage d'un hôte entier, et
    rien ne l'exclut d'un démarrage de tour qui suivrait le constat (R1
    #1411). On ne détruit donc pas sur cette photographie.

    #1547 (N4) : ce repli ne réduit pas la pression (couches, swap) des bases
    de lots encore ouverts — c'est le prix de la sûreté tant qu'un verrou
    commun avec le démarrage d'un tour n'existe pas ; le relevé `ps -a` les
    rend au moins visibles et comptées.

    Un conteneur étiqueté par un tour INCONNU de cette base, ou d'un autre
    hôte, n'est pas supprimé (signalé). Rend `{entries, plan, ameesh,
    others, others_total, bases}` ; `ameesh`/`others` à None si le moteur ne
    répond pas ; `others` est borné à `OTHERS_TOP` entrées (#1547 N3), le
    compte total restant dans `others_total`. #6630 : les bases du mesh (banc
    partagé, `containers.is_base_container`) vont dans `bases`, hors des
    `others`, et un « autre » porte une commande d'inspection, jamais `rm`."""
    from . import containers as containers_mod
    out: dict = {"entries": [], "plan": [], "ameesh": None, "others": None,
                 "others_total": None, "bases": None}
    if runtime is None:
        return out
    rows = runtime.list_all(stopped=True)
    if rows is None:
        return out
    binary = os.path.basename(getattr(runtime, "binary", "docker") or "docker")
    ours, others, others_total, bases = [], [], 0, []
    turns = storage.of(db).turn_resources
    for c in rows:
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        labels = c.get("labels") or {}
        turn = labels.get("ameesh.turn")
        ref = c.get("name") or c.get("id", "")[:12]
        if not turn:
            if only_turn is None and containers_mod.is_base_container(c):
                # #6630 : la base du mesh (banc partagé) n'est pas un « autre »
                bases.append({"id": c.get("id", "")[:12], "name": c.get("name"),
                              "image": c.get("image"), "status": c.get("status")})
            elif only_turn is None:
                others_total += 1
                if len(others) < OTHERS_TOP:
                    # #6630 : une commande d'inspection, jamais de suppression
                    # imprimée telle quelle
                    others.append({"id": c.get("id", "")[:12], "name": c.get("name"),
                                   "image": c.get("image"), "status": c.get("status"),
                                   "command": "%s inspect %s" % (binary, shlex.quote(ref))})
            continue
        if only_turn is not None and turn != only_turn:
            continue
        lot, agent = labels.get("ameesh.lot"), labels.get("ameesh.agent")
        base = {"kind": "container", "path": ref, "agent": agent, "lot": lot}
        row = turns.get(turn)
        if row is None or (row.get("host") or "") != (host or ""):
            why = "turn %s unknown on this host: flagged only" % turn[:8]
            ours.append(dict(base, action="signalé", detail=why))
            out["plan"].append(dict(base, action="signalé", detail=why))
            continue
        if row.get("status") == "running":
            ours.append(dict(base, action="attend", detail="turn %s in progress" % turn[:8]))
            continue
        if lot:
            state = _lot_state(db, lot)
            if state not in LOT_ENDED:
                detail = "lot #%s %s" % (lot, state or "unknown")
                ours.append(dict(base, action="attend", detail=detail))
                out["plan"].append(dict(base, action="attend", detail=detail))
                continue
            why = "lot #%s %s" % (lot, state)
        else:
            why = "turn %s finished" % turn[:8]
        out["plan"].append(dict(base, action="suppression", detail=why))
        if dry_run:
            ours.append(dict(base, action="suppression", detail=why))
            continue
        ok, error = runtime.remove(c.get("id") or ref)
        entry = dict(base, action="removed" if ok else "kept",
                     detail=("%s: %s rm -f -v" % (why, binary)) if ok
                     else "%s: deletion refused — %s" % (why, error),
                     data={"id": c.get("id"), "image": c.get("image"), "turn": turn})
        out["entries"].append(entry)
        if not ok:
            ours.append(dict(base, action="kept", detail=entry["detail"]))
    out["ameesh"] = ours
    out["others"] = others if only_turn is None else None
    out["others_total"] = others_total if only_turn is None else None
    out["bases"] = bases if only_turn is None else None
    return out


#: #2003 : actions du journal qui portent un épisode d'absence continue d'un
#: volume (le volume était sans conteneur à ce relevé-là)
_VOLUME_EPISODE_ACTIONS = ("waiting", "kept")

#: #4560 : les mêmes actions pour une image sans tag (dangling)
_IMAGE_EPISODE_ACTIONS = _VOLUME_EPISODE_ACTIONS


def _lifetime_declared(labels: dict) -> bool:
    """#4560 : cette étiquette de durée de vie déclare-t-elle la ressource
    jetable ? Le label générique `ameesh.lifetime=test` d'abord ; l'ancien
    `ameesh.bench=disposable` des volumes de banc reste honoré (#2003)."""
    from . import containers as containers_mod
    return (labels.get(containers_mod.LIFETIME_LABEL) == containers_mod.LIFETIME_TEST
            or labels.get(containers_mod.BENCH_LABEL) == containers_mod.BENCH_DISPOSABLE)


def _volume_episode(previous: dict | None, created: float | None) -> float | None:
    """#2003 : début de l'épisode d'absence continue d'un volume, tel que le
    dernier relevé du journal l'a laissé ; None quand l'épisode commence à ce
    passage — aucune ligne, ligne d'une autre action (une reprise a refermé
    l'épisode), identité de volume illisible ou différente (le nom a été
    recréé : c'est un autre volume)."""
    if not previous or created is None:
        return None
    if (previous.get("action") or "") not in _VOLUME_EPISODE_ACTIONS:
        return None
    data = previous.get("data") or {}
    try:
        if float(data.get("created")) != float(created):
            return None
        return float(data.get("episode_since"))
    except (TypeError, ValueError):
        return None


def _image_episode(previous: dict | None, created: float | None) -> float | None:
    """#4560 : début de l'épisode d'absence continue d'une image, exactement
    comme pour un volume (#2003) : l'identité est le couple `id`/`Created`, une
    image retaguée referme l'épisode, une image reconstruite en ouvre un
    autre."""
    return _volume_episode(previous, created)


def reap_volumes(runtime, db, host: str, policy: Policy, *, dry_run: bool = False,
                 now: float | None = None, budget: PassBudget | None = None) -> dict:
    """Volumes Docker de l'hôte (L73/#2003/#4560) : récolte les volumes SANS
    conteneur (arrêtés compris, `volume ls --filter dangling=true`) dont le
    mesh a DÉCLARÉ le cycle de vie jetable — l'étiquette de durée de vie
    `ameesh.lifetime` [`containers.LIFETIME_TEST`], posée par
    `scripts/pg-up.sh` sur le volume d'un banc de lot, ou l'ancienne étiquette
    `ameesh.bench` [`containers.BENCH_DISPOSABLE`] — et seulement après
    `policy.docker_volume_idle` d'ABSENCE CONTINUE.

    La provenance n'est jamais déduite d'une proximité d'heure : un volume
    anonyme (`com.docker.volume.anonymous`) ne porte aucune identité du mesh
    et n'est jamais supprimé ici (le shim d'un tour force `rm -v`, donc les
    volumes anonymes d'un conteneur supprimé par une suite partent avec lui) ;
    un volume de BASE nommé (`ameesh-pg-data`, `*-pg-data`) n'est jamais
    récolté, même si une étiquette jetable y a été posée : ses données
    survivent aux conteneurs et aux suites.

    Le délai sans conteneur se mesure sur les relevés successifs : chaque
    passage journalise l'épisode (`episode_since`, avec l'identité `created`
    du volume) ; un premier relevé ne supprime donc jamais, une reprise du
    volume (`referenced`) referme l'épisode, un volume recréé sous le même nom
    en ouvre un nouveau. Le journal est celui du ménage (30 jours de
    rétention) : au-delà, l'épisode repart, ce qui ne fait que retarder.

    Les autres volumes — anonyme, nommé sans étiquette, étiquette non
    jetable — ne sont JAMAIS supprimés : listés dans `others` (borné à
    `VOLUMES_TOP`, compte total dans `others_total`) avec la commande
    `docker volume rm` qu'un humain peut décider (précédent #411 : les volumes
    nommés existants sont conservés). Un volume jetable dont l'identité est
    illisible est signalé dans `ours` sans suppression. `docker volume rm`
    refuse de lui-même un volume encore monté : la course avec un `docker run`
    qui le reprend est fermée par Docker. Seul `docker` est couvert (comme la
    mesure #411). `dry_run` : le plan seulement, aucun épisode n'est écrit.

    Rend `{entries, plan, ours, others, others_total}` ; `ours`/`others` à
    None si le moteur ne répond pas, comme [`reap_containers`]."""
    from . import containers as containers_mod
    out: dict = {"entries": [], "plan": [], "ours": None, "others": None,
                 "others_total": None}
    if runtime is None or not getattr(policy, "docker_volumes", True):
        return out
    binary = os.path.basename(getattr(runtime, "binary", "docker") or "docker")
    if binary != "docker" or not hasattr(runtime, "volumes"):
        return out
    all_rows = runtime.volumes(dangling=False)
    dangling_rows = runtime.volumes(dangling=True)
    if all_rows is None or dangling_rows is None:
        return out
    now = time.time() if now is None else float(now)
    idle = max(0.0, float(policy.docker_volume_idle))
    free = {row["name"] for row in dangling_rows}
    ours, others, others_total = [], [], 0

    def _other(row: dict, name: str, reason: str) -> None:
        nonlocal others_total
        others_total += 1
        if len(others) < VOLUMES_TOP:
            others.append({"kind": "volume", "path": name, "driver": row.get("driver"),
                           "detail": reason,
                           "command": "%s volume rm %s" % (binary, shlex.quote(name))})

    declared = []
    for row in all_rows:
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        labels = row.get("labels") or {}
        bench = labels.get(containers_mod.BENCH_LABEL)
        lifetime = labels.get(containers_mod.LIFETIME_LABEL)
        if bench is None and lifetime is None:
            continue
        if _lifetime_declared(labels):
            if containers_mod.is_base_volume(row["name"]):
                # #4560 : une base nommée n'est jamais récoltée, même
                # étiquetée jetable par erreur. Dite, sans commande.
                why = ("named base volume (*%s): never reaped, even labelled disposable"
                       % containers_mod.BASE_VOLUME_SUFFIX)
                base = {"kind": "volume", "path": row["name"]}
                out["plan"].append(dict(base, action="garde", detail=why))
                ours.append(dict(base, action="garde", detail=why))
                continue
            declared.append(row)
        elif row["name"] in free:
            marks = []
            if bench is not None:
                marks.append("%s=%s" % (containers_mod.BENCH_LABEL, bench))
            if lifetime is not None:
                marks.append("%s=%s" % (containers_mod.LIFETIME_LABEL, lifetime))
            _other(row, row["name"],
                   "labelled %s: not declared disposable by the mesh"
                   % ", ".join(marks))
    for row in dangling_rows:
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        labels = row.get("labels") or {}
        if (containers_mod.BENCH_LABEL in labels
                or containers_mod.LIFETIME_LABEL in labels):
            continue                    # déclaré (plus bas) ou déjà signalé
        if containers_mod.ANONYMOUS_LABEL in labels:
            _other(row, row["name"],
                   "anonymous volume: no mesh provenance (never deleted)")
        else:
            _other(row, row["name"],
                   "no container references it; not declared disposable by the mesh")

    previous: dict = {}
    if db is not None:
        try:
            for line in storage.of(db).housekeeping.latest_by_path(host or None, "volume"):
                if line.get("path"):
                    previous[str(line["path"])] = line
        except Exception:               # journal illisible : chaque épisode repart
            previous = {}
    stamps = runtime.volume_created([row["name"] for row in declared]) \
        if declared and hasattr(runtime, "volume_created") else {}
    if stamps is None:                  # inspection illisible : aucune identité
        stamps = {}
    for row in declared:
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        name = row["name"]
        base = {"kind": "volume", "path": name}
        stamp = stamps.get(name)
        if name not in free:
            # Une référence suffit à fermer l'absence, même si l'inspection
            # de CreatedAt échoue : elle ne doit pas préserver l'ancien délai.
            if (previous.get(name) or {}).get("action") in _VOLUME_EPISODE_ACTIONS:
                out["entries"].append(dict(
                    base, action="referenced",
                    detail="volume %s is referenced again: the absence episode is closed" % name,
                    data={"created": stamp}))
            continue
        if stamp is None:
            why = "declared disposable: creation identity unreadable: flagged only"
            ours.append(dict(base, action="signalé", detail=why))
            out["plan"].append(dict(base, action="signalé", detail=why))
            continue
        since = _volume_episode(previous.get(name), stamp)
        if since is None:
            since = now
        absence = max(0.0, now - since)
        if absence < idle:
            detail = "declared disposable; no container for %s (under %s)" % (
                fmt_idle(absence), fmt_idle(idle))
            out["entries"].append(dict(base, action="waiting", detail=detail,
                                       data={"created": stamp, "episode_since": since}))
            ours.append(dict(base, action="attend", detail=detail))
            continue
        why = "declared disposable; no container for %s" % fmt_idle(absence)
        out["plan"].append(dict(base, action="suppression", detail=why))
        if dry_run:
            ours.append(dict(base, action="suppression", detail=why))
            continue
        ok, error = runtime.remove_volume(name)
        entry = dict(base, action="removed" if ok else "kept",
                     detail=("%s: %s volume rm" % (why, binary)) if ok
                     else "%s: deletion refused — %s" % (why, error),
                     data={"created": stamp, "episode_since": since})
        out["entries"].append(entry)
        ours.append(entry)
    out["ours"] = ours
    out["others"] = others
    out["others_total"] = others_total
    return out


def reap_images(runtime, db, host: str, policy: Policy, *, dry_run: bool = False,
                now: float | None = None, budget: PassBudget | None = None) -> dict:
    """Images Docker de l'hôte (L73/#4560) : récolte les images SANS TAG
    (`dangling`) dont le mesh a DÉCLARÉ le cycle de vie jetable — l'étiquette
    de durée de vie `ameesh.lifetime` [`containers.LIFETIME_TEST`], posée par
    le shim sur une image construite dans un tour, ou l'ancienne
    `ameesh.bench` [`containers.BENCH_DISPOSABLE`] — et seulement après
    `policy.docker_volume_idle` d'ABSENCE CONTINUE.

    Une image TAGUÉE n'est JAMAIS supprimée, même étiquetée jetable : un tag
    est une référence (socle de l'hôte, image de release ou de suite). Une
    image retaguée referme l'épisode, une image reconstruite (autre `Id` ou
    `Created`) en ouvre un autre, une image disparue le referme. Le délai est
    celui des volumes (`docker_volume_idle`) et se mesure sur les relevés
    successifs, jamais sur l'âge de création. Le retrait passe par un tag
    TEMPORAIRE à nous (`docker tag`, atomique) puis `docker image rm
    --no-prune <tag>` : un tag concurrent ajouté entre-temps survit (seul le
    nôtre est retiré) et les images parentes non taguées ne sont jamais
    visées. Le moteur refuse encore une image utilisée par un conteneur, même
    arrêté : la course avec un `docker run` qui la reprend est fermée. Seul
    `docker` est couvert (comme la mesure #411). `dry_run` : le plan seulement.

    #7081 : dans un docker SANS RACINE (celui de l'utilisateur du mesh, rien
    d'autre n'y construit ni n'y tire), une image dangling SANS étiquette de
    durée de vie — l'ancienne version d'une image tirée ou construite hors du
    shim (playwright, actionlint, caddy) — suit le même délai et la même voie
    de retrait. Une image qui porte une AUTRE valeur de `ameesh.lifetime` n'est
    pas visée (sa durée de vie est déclarée ailleurs). Avant tout retrait,
    une image dont descend un conteneur, même arrêté, est gardée (`in use`),
    et gardée aussi si cette lecture échoue. Hors rootless, ces images
    restent seulement comptées (`others_total`).

    Rend `{entries, plan, ours, others_total}` ; `ours` à None si le moteur ne
    répond pas."""
    from . import containers as containers_mod
    out: dict = {"entries": [], "plan": [], "ours": None, "others_total": None}
    if runtime is None or not getattr(policy, "docker_images", True):
        return out
    binary = os.path.basename(getattr(runtime, "binary", "docker") or "docker")
    if binary != "docker" or not hasattr(runtime, "images"):
        return out
    rows = runtime.images()
    if rows is None:
        return out
    now = time.time() if now is None else float(now)
    idle = max(0.0, float(policy.docker_volume_idle))
    ours: list = []
    declared, others_total = [], 0
    # #7081 : un docker rootless n'appartient qu'à l'utilisateur du mesh ;
    # ailleurs (démon système partagé), la provenance reste inconnue.
    rootless = None
    stray: set = set()
    for row in rows:
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        labels = row.get("labels") or {}
        if _lifetime_declared(labels):
            declared.append(row)
        elif not (row.get("tags") or ()):
            if rootless is None:
                probe = getattr(runtime, "rootless", None)
                rootless = bool(probe()) if probe is not None else False
            if rootless and containers_mod.LIFETIME_LABEL not in labels:
                declared.append(row)
                stray.add(str(row.get("id") or ""))
                continue
            # image dangling sans provenance du mesh : signalée par le compte,
            # jamais supprimée (précédent #411).
            others_total += 1
    previous: dict = {}
    if db is not None:
        try:
            for line in storage.of(db).housekeeping.latest_by_path(host or None, "image"):
                if line.get("path"):
                    previous[str(line["path"])] = line
        except Exception:               # journal illisible : chaque épisode repart
            previous = {}
    present = {str(row.get("id") or "") for row in rows}
    for ident, line in previous.items():
        if (line.get("action") in _IMAGE_EPISODE_ACTIONS and ident not in present):
            out["entries"].append({"kind": "image", "path": ident, "action": "gone",
                                   "detail": "image gone: the absence episode is closed"})
    for row in declared:
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        ident = str(row.get("id") or "")
        if not ident:
            continue
        base = {"kind": "image", "path": ident}
        kind = ("untagged image in the rootless docker" if ident in stray
                else "declared disposable image")
        stamp = row.get("created")
        tags = row.get("tags") or ()
        if tags:
            # Un tag suffit à fermer l'absence, même si l'inspection de
            # Created échoue : elle ne doit pas préserver l'ancien délai.
            if (previous.get(ident) or {}).get("action") in _IMAGE_EPISODE_ACTIONS:
                out["entries"].append(dict(
                    base, action="referenced",
                    detail="image %s is tagged again: the absence episode is closed"
                           % ident[:19], data={"created": stamp}))
            continue
        if stamp is None:
            why = "%s: creation identity unreadable: flagged only" % kind
            ours.append(dict(base, action="signalé", detail=why))
            out["plan"].append(dict(base, action="signalé", detail=why))
            continue
        since = _image_episode(previous.get(ident), stamp)
        if since is None:
            since = now
        absence = max(0.0, now - since)
        if absence < idle:
            detail = "%s; no tag for %s (under %s)" % (
                kind, fmt_idle(absence), fmt_idle(idle))
            out["entries"].append(dict(base, action="waiting", detail=detail,
                                       data={"created": stamp, "episode_since": since}))
            ours.append(dict(base, action="attend", detail=detail))
            continue
        why = "%s; no tag for %s" % (kind, fmt_idle(absence))
        users_of = getattr(runtime, "image_users", None)
        users = users_of(ident) if users_of is not None else []
        if users is None or users:
            # #7081 : un conteneur, même arrêté, la retient — ou la lecture a
            # échoué : gardée, sans tag temporaire laissé par un refus.
            held = ("in use by %d container(s)" % len(users) if users
                    else "container usage unreadable")
            entry = dict(base, action="kept", detail="%s: %s: kept" % (why, held),
                         data={"created": stamp, "episode_since": since})
            out["entries"].append(entry)
            ours.append(entry)
            continue
        out["plan"].append(dict(base, action="suppression", detail=why))
        if dry_run:
            ours.append(dict(base, action="suppression", detail=why))
            continue
        ok, error = runtime.remove_image(ident)
        entry = dict(base, action="removed" if ok else "kept",
                     detail=("%s: %s image rm" % (why, binary)) if ok
                     else "%s: deletion refused — %s" % (why, error),
                     data={"created": stamp, "episode_since": since})
        out["entries"].append(entry)
        ours.append(entry)
    out["ours"] = ours
    out["others_total"] = others_total
    out["rootless"] = rootless
    return out


#: #3226 : délai après la fin du tour avant de récolter un scope dsh laissé
DSH_SCOPE_GRACE_S = 3600.0
#: #3226 : un scope gardé (non attribuable) est re-signalé au plus si souvent
DSH_SCOPE_REFRESH_S = 12 * 3600.0
_MENAGE_TMP = "/%s/tmp/" % MANAGED_DIR


def _tmpdir_agent(tmpdir: str | None) -> str | None:
    """L'agent d'un TMPDIR `…/.menage/tmp/<agent>[/…]`, pour le seul constat."""
    if not tmpdir or _MENAGE_TMP not in tmpdir:
        return None
    return tmpdir.split(_MENAGE_TMP, 1)[1].split("/", 1)[0] or None


def dsh_scope_verdict(scope: dict, row: dict | None, host: str,
                      now: float) -> tuple[str, str, str | None]:
    """#3226 : (action, raison, tour) d'un scope `dsh-subprocess-*` relevé par
    `platform.dsh_scopes.scan` ; action `kill`, `wait` ou `signal`.

    Récolté seulement si le processus dsh qui l'a lancé n'existe plus, que
    TOUS ses processus portent le même `AMEESH_TURN_ID`, que ce tour est connu
    de CET hôte, clos (`done`, `orphan`) et fini depuis `DSH_SCOPE_GRACE_S`.
    dsh vivant, tour `running` : attente. Liste, heure de démarrage du dsh ou
    environnement illisible, aucun tour ou plusieurs, tour inconnu ici, fin de
    tour illisible : gardé et signalé (comme `_orphan_verdict`) — un doute ne
    se tait jamais et une grâce non mesurable ne se remplace pas par le
    démarrage du processus."""
    members = scope["members"]
    if scope["unreadable"] or scope.get("owner_unread"):
        return "signal", "process list or dsh start time unreadable: not attributable", None
    if any(m.get("unread") for m in members):
        return "signal", "process start or environment unreadable: not attributable", None
    if scope["owner_alive"]:
        return "wait", "dsh pid %d alive" % scope["dsh_pid"], None
    turns = {m["turn"] for m in members}
    if turns == {None}:
        return "signal", "no AMEESH_TURN_ID: not attributable", None
    if len(turns) != 1:
        return "signal", "several turns (%s): not attributable" % ", ".join(
            sorted(t[:8] if t else "none" for t in turns)), None
    turn = turns.pop()
    if row is None or (row.get("host") or "") != (host or ""):
        return "signal", "turn %s unknown on this host: not attributable" % turn[:8], turn
    status = row.get("status")
    if status == "running":
        return "wait", "turn %s not closed" % turn[:8], turn
    if status not in ("done", "orphan"):
        return "signal", "turn %s status %r: not attributable" % (
            turn[:8], status), turn
    try:
        since = float(row.get("ended_ts"))
        if not math.isfinite(since):
            raise ValueError("not finite")
    except (TypeError, ValueError):
        return "signal", "turn %s closed but end time unreadable: not attributable" % (
            turn[:8]), turn
    if now - since < DSH_SCOPE_GRACE_S:
        return "wait", "turn %s closed %ds ago (grace %ds)" % (
            turn[:8], int(now - since), int(DSH_SCOPE_GRACE_S)), turn
    return "kill", "turn %s %s, dsh pid %d gone" % (
        turn[:8], status, scope["dsh_pid"]), turn


def reap_dsh_scopes(db, host: str, *, dry_run: bool = False, now: float | None = None,
                    scan=None, terminate=None,
                    budget: PassBudget | None = None) -> dict:
    """#3226 : les scopes systemd `dsh-subprocess-*` laissés par un tour clos
    (dsh sans la garde #490) sont tués — SIGTERM, puis SIGKILL — après
    `DSH_SCOPE_GRACE_S`, par pidfd, journalisés (`dsh_scope`, `killed`) ; ceux qu'on ne
    sait pas attribuer sont gardés et signalés (`signaled`, re-signalé au
    plus toutes les `DSH_SCOPE_REFRESH_S`, `gone` quand ils disparaissent).
    `scan`/`terminate` : ceux de `platform.dsh_scopes` (surchargés par les
    tests). Un scope dont le traitement échoue est signalé sans interrompre
    les suivants ; un scope dont tous les processus ont disparu avant le
    signal est `gone`, jamais `killed`. Rend `{entries, plan}`."""
    from .platform import dsh_scopes
    scan = dsh_scopes.scan if scan is None else scan
    terminate = dsh_scopes.terminate if terminate is None else terminate
    now = time.time() if now is None else float(now)
    out: dict = {"entries": [], "plan": []}
    try:
        scopes = scan()
    except (OSError, platform.NotAvailable):
        scopes = None
    if scopes is None:
        return out
    hk = storage.of(db).housekeeping
    turns = storage.of(db).turn_resources
    last = {row["path"]: row for row in hk.latest_by_path(host, "dsh_scope")}
    seen = set()
    for scope in scopes:
        if budget is not None and budget.expired():
            budget.timed_out = True
            break                      # #3802: a bounded host pass
        unit = (scope or {}).get("unit") or ""
        seen.add(unit)
        try:
            members = scope["members"]
            turn_ids = {m["turn"] for m in members if m.get("turn")}
            row = turns.get(next(iter(turn_ids))) if len(turn_ids) == 1 else None
            action, why, turn = dsh_scope_verdict(scope, row, host, now)
            agent = (row or {}).get("agent") or next(
                (a for a in (_tmpdir_agent(m.get("tmpdir")) for m in members) if a), None)
            previous = last.get(unit) or {}
            data = {"dsh_pid": scope["dsh_pid"], "turn": turn,
                    "pids": [m["pid"] for m in members],
                    "commands": [m["command"] for m in members[:3]],
                    "first_seen": ((previous.get("data") or {}).get("first_seen")
                                   if previous.get("action") == "signaled" else None) or now}
            base = {"kind": "dsh_scope", "path": unit, "agent": agent}
            if action == "wait":
                out["plan"].append(dict(base, action="attend", detail=why))
                continue
            if action == "kill":
                out["plan"].append(dict(base, action="suppression", detail=why))
                if dry_run:
                    continue
                if not members:
                    out["entries"].append(dict(base, action="gone", detail=(
                        "%s: empty scope gone, nothing to signal" % why)))
                    continue
                left = terminate(members)
                if not left:
                    out["entries"].append(dict(base, action="killed", data=data,
                                               detail="%s: SIGTERM then SIGKILL" % why))
                    continue
                if (len(left) == len(members)
                        and all((m.get("why") or "") == "gone before signal" for m in left)):
                    out["entries"].append(dict(base, action="gone", detail=(
                        "%s: every process gone before signal" % why)))
                    continue
                why = "%s: %d process(es) not killed (%s)" % (
                    why, len(left), ", ".join("%d %s" % (m["pid"], m.get("why") or "alive")
                                              for m in left))
            else:
                out["plan"].append(dict(base, action="signalé", detail=why))
                if dry_run:
                    continue
            fresh = (previous.get("action") == "signaled" and previous.get("detail") == why
                     and now - float(previous.get("at_ts") or 0) < DSH_SCOPE_REFRESH_S)
            if not fresh:
                out["entries"].append(dict(base, action="signaled", detail=why, data=data))
        except Exception as exc:  # un scope ne doit pas perdre les suivants
            out["entries"].append({"kind": "dsh_scope", "path": unit,
                                   "action": "signaled",
                                   "detail": "scope pass failed (%s): not attributable"
                                             % type(exc).__name__})
    if not dry_run:
        for unit, previous in last.items():
            if unit not in seen and previous.get("action") == "signaled":
                out["entries"].append({"kind": "dsh_scope", "action": "gone", "path": unit,
                                       "agent": previous.get("agent"),
                                       "detail": "dsh scope gone"})
    return out


def tmp_problem(path: str, owner: str | None, key: str, *, registered: bool,
                idle_after: float, now: float,
                budget: PassBudget | None = None) -> str:
    """L219: why the pass keeps the temporary directory `path` of an agent
    not in turn, empty if it may evict (`registered`) or delete it. Another
    mesh's is never touched; one without owner file (another mesh sharing
    the state directory, or before L219) only after `UNOWNED_IDLE_S`
    without any activity; this mesh's of an agent ABSENT from the registry
    after `idle_after` (a turn writes in it).

    #3802 : `budget` borne le parcours d'activité ; une échéance atteinte
    rend le dossier « non jugeable » (gardé), jamais idle."""
    if owner is not None and owner != key:
        return "belongs to another mesh"
    if owner is not None and registered:
        return ""
    latest = last_activity(path, budget=budget)
    if latest is None:
        return "activity unreadable (incomplete walk or pass budget)"
    idle = now - latest
    if owner is None and idle < UNOWNED_IDLE_S:
        return "no owner (another mesh on this machine, or older than L219), " \
               "active %d h ago (less than %d h)" % (idle // 3600, UNOWNED_IDLE_S // 3600)
    if not registered and idle < idle_after:
        return "active %d min ago (less than %d min)" % (idle // 60, idle_after // 60)
    return ""


#: #3802 : action of the journal line that names a blocked host pass
HOST_PASS_KIND = "host_pass"

#: #11215 : the runner applies a housekeeping pass by itself when the disk
#: trend reaches the pause floor within this delay (no agent may run
#: `ameesh menage --apply`, and the alert must not prescribe it)
DISK_FLOOR_PASS_ETA_S = 12 * 3600.0
#: at most one such pass per runner in this delay; the floor is re-read
#: every `DISK_FLOOR_CHECK_S`, not at each resource reading
DISK_FLOOR_PASS_EVERY_S = 3600.0
DISK_FLOOR_CHECK_S = 300.0
#: kind of the journal line of that pass (freed space, free space after)
DISK_FLOOR_KIND = "disk_floor"


def host_pass_lock(cfg) -> str:
    """The stable path of the host-wide housekeeping lock (#3802)."""
    return os.path.join(cfg.state_dir, MANAGED_DIR, "host-pass.lock")


def _host_pass_block_line(cfg, host: str, holder: dict, now: float,
                          reason: str) -> dict:
    """The journal line of a pass skipped behind a too-old holder (#3802):
    pid, runner and since, never the holder's argv (#3403)."""
    since = holder.get("since")
    return {"kind": HOST_PASS_KIND, "action": "blocked", "path": host_pass_lock(cfg),
            "bytes": 0, "detail": reason,
            "data": {"pid": holder.get("pid"), "runner": holder.get("runner") or "",
                     "since": since, "host": host,
                     "phase": holder.get("phase") or "",
                     "source": holder.get("source") or "",
                     "first_seen": since, "at": now}}


def _report_host_pass_blocked(db, cfg, host: str, actor: str, holder: dict,
                              now: float, reason: str) -> None:
    """Journal a blocked host pass, at most once per holder and per
    `HOST_PASS_REFRESH_S`; never raises (a blocked pass has no other voice)."""
    try:
        store = storage.of(db).housekeeping
        path = host_pass_lock(cfg)
        previous = next((row for row in store.latest_by_path(host, HOST_PASS_KIND)
                         if row.get("path") == path), None)
        if previous is not None and previous.get("action") == "blocked":
            data = previous.get("data") or {}
            same = (data.get("pid") == holder.get("pid")
                    and data.get("since") == holder.get("since"))
            age = now - float(previous.get("at_ts") or 0)
            if same and age < HOST_PASS_REFRESH_S:
                return
        line = _host_pass_block_line(cfg, host, holder, now, reason)
        if previous is not None and previous.get("action") == "blocked":
            old = (previous.get("data") or {}).get("first_seen")
            line["data"]["first_seen"] = old or line["data"]["first_seen"]
        store.log(host, [line], actor=actor)
    except Exception:  # noqa: BLE001 - a diagnostic line never breaks a pass
        pass


def _timed_out_report(host: str, dry_run: bool, budget: PassBudget,
                      phase: str) -> dict:
    """#3802 : the report of a pass stopped by its own budget. The lists of
    `_run_pass` are read through `budget.context` (they were mutated in
    place), so what the pass did before stopping is still journaled."""
    context = budget.context or {}
    entries = list(context.get("entries") or ())
    plan = list(context.get("plan") or ())
    skipped = list(context.get("skipped") or ())
    unowned = list(context.get("unowned") or ())
    orphans = list(context.get("orphans") or ())
    note = ("pass budget of %ds reached in phase %r: phase abandoned, host lock "
            "released" % (round(budget.budget), phase))
    skipped.append(note)
    summary = budget.summary()
    return {"host": host, "dry_run": dry_run, "status": "timed_out",
            "timed_out": True, "phase": phase, "budget": summary,
            "entries": entries, "plan": plan, "skipped": skipped,
            "orphans": orphans, "unowned": unowned, "measure": None}


def host_units_dir() -> str | None:
    """#4754 : le dossier des unités utilisateur de l'hôte (veilles, réveils),
    ou None hors systemd."""
    if not platform.is_linux():
        return None
    from . import watch
    return watch.unit_dir()


def run_pass(cfg, db, policy: Policy, *, host: str, actor: str, dry_run: bool = False,
             busy: bool = False, agents_in_turn: set | None = None,
             now: float | None = None,
             runtime=None, artifact_scan: bool = True, min_interval_s: float = 0.0,
             free_target: int = 0, disk_limits: dict | None = None,
             budget_s: float | None = None,
             progress=None, units_dir: str | None = None) -> dict:
    """One host pass across all runners and the CLI, without waiting.

    Periodic callers share the last completed pass's timestamp, under the
    same stable OS lock. An explicit or pressure-triggered pass bypasses the
    interval; dry runs never postpone real cleanup. Nothing is cached about
    whether a path may be deleted.

    #3293: `free_target` is the free space (bytes) the cache's filesystem
    should keep. Under it, the caches are evicted enough to free the deficit,
    the npm cache even during a turn when no npm runs.
    #10975: under that same pressure, the other shared caches (pnpm store,
    yarn, XDG) also evict files older than an hour that no process holds,
    even during a turn; held files stay protected.
    #10371: `disk_limits` (the host's resource thresholds) raises that target
    to the early-warning level (`resources.housekeeping_free_target`): the
    cache is the first buffer, not a reserve kept until the pause floor. The
    caller's explicit `free_target` still applies, the stricter wins.

    #3802: `budget_s` bounds the pass (default `HOST_PASS_BUDGET_S`). Past
    it, the pass stops at its next checkpoint, releases `host-pass.lock` and
    reports `status: "timed_out"`; a caller woken by a lock it finds held
    past `HOST_PASS_ALERT_AFTER_S` journals a `host_pass` blocked line that
    names the holder (pid, runner, since) — the alert `housekeeping_blocked`
    reads it. The lock file carries the holder record while held, and never
    after the pass (a dead holder releases the flock in the OS anyway).
    """
    from .platform import session_lock

    lock_dir = os.path.join(cfg.state_dir, MANAGED_DIR)
    lock_path = host_pass_lock(cfg)
    tick = time.time() if now is None else float(now)
    budget_s = HOST_PASS_BUDGET_S if budget_s is None else float(budget_s)

    def skipped(reason, holder=None):
        # #2173: a pass that did not run must not read as executed. The
        # dedicated `status` lets the report (and `--json`) tell a skipped
        # pass from an empty one, without touching the lock itself.
        report = {"host": host, "dry_run": dry_run, "status": "skipped",
                  "entries": [], "plan": [], "skipped": [reason], "orphans": [],
                  "unowned": [], "measure": None}
        if holder is not None:
            report["holder"] = holder
            age = None
            try:
                age = max(0.0, tick - float(holder.get("since")))
            except (TypeError, ValueError):
                age = None
            if age is not None:
                report["held_s"] = round(age, 3)
                if age >= HOST_PASS_ALERT_AFTER_S:
                    report["blocked"] = dict(holder, age_s=round(age, 3))
        return report

    lock = session_lock.try_lock(lock_dir, "host-pass")
    if lock is None:
        holder = session_lock.holder(lock_dir, "host-pass")
        if holder is not None:
            age = None
            try:
                age = max(0.0, tick - float(holder.get("since")))
            except (TypeError, ValueError):
                age = None
            if age is not None and age >= HOST_PASS_ALERT_AFTER_S:
                reason = ("another housekeeping pass is running on this host: "
                          "host-pass lock held by %s (pid %s) for %s"
                          % (holder.get("runner") or "?",
                             holder.get("pid") if holder.get("pid") is not None else "?",
                             fmt_idle(age)))
                _report_host_pass_blocked(db, cfg, host, actor, holder, tick, reason)
                return skipped("another housekeeping pass is running on this host",
                               holder)
        return skipped("another housekeeping pass is running on this host", holder)

    state = session_lock.read_content(lock)
    holder = {"pid": os.getpid(), "runner": actor or "", "since": tick,
              "host": host, "phase": "", "phase_since": tick, "source": "lock"}
    key = mesh_key(cfg)
    cursors = state.get(WORKTREES_CURSOR_KEY)
    if not isinstance(cursors, dict):
        cursors = {}
    state[WORKTREES_CURSOR_KEY] = cursors

    def notify(message: str) -> None:
        # #4234 : une passe qui dure (jusqu'à 15 min) ne doit plus être muette.
        # Le rapport final reste sur stdout ; cette progression est un
        # diagnostic, elle ne fait jamais échouer la passe.
        if progress is None:
            return
        try:
            progress(message)
        except Exception:  # noqa: BLE001 - un affichage cassé n'arrête pas la passe
            pass

    def on_phase(name: str) -> None:
        # the lock names the phase its holder is in: what a skipped pass —
        # and its alert — can say beyond the pid (#3802)
        holder["phase"] = name
        holder["phase_since"] = time.time()
        state[session_lock.HOLDER_KEY] = holder
        session_lock.write_content(lock, state)
        notify("phase:%s" % name)

    def on_cursor(value) -> None:
        # #3802 (B1) : le curseur de reprise des worktrees vit dans l'état du
        # verrou, comme les heures de passage : il survit à une passe
        # timed_out, sinon chaque passage referait les mêmes premiers.
        if value is None:
            cursors.pop(key, None)
        else:
            cursors[key] = value
        session_lock.write_content(lock, state)

    # write the holder before the interval test: the window during which a
    # skipped pass sees no record is as short as possible (#3802 N1)
    state[session_lock.HOLDER_KEY] = holder
    session_lock.write_content(lock, state)
    try:
        completed_passes = state
        if min_interval_s > 0:
            try:
                elapsed = tick - float(completed_passes[key])
            except (KeyError, TypeError, ValueError):  # new or interrupted timestamp
                elapsed = -1.0
            if 0 <= elapsed < min_interval_s:
                return skipped("housekeeping already ran on this host less than %gs ago"
                               % min_interval_s)
        budget = PassBudget(budget_s, on_phase=on_phase)
        notify("started")
        try:
            report = _run_pass(cfg, db, policy, host=host, actor=actor, dry_run=dry_run,
                               busy=busy, agents_in_turn=agents_in_turn, now=now,
                               runtime=runtime, artifact_scan=artifact_scan,
                               free_target=free_target, disk_limits=disk_limits,
                               budget=budget,
                               cursor=cursors.get(key), on_cursor=on_cursor,
                               units_dir=units_dir)
        except _PassExpired as expired:
            notify("timed_out:%s" % expired.phase)
            report = _timed_out_report(host, dry_run, budget, expired.phase)
            report["entries"] = list(report["entries"])
            if not dry_run:
                report["entries"].append({
                    "kind": HOST_PASS_KIND, "action": "timed_out", "path": lock_path,
                    "bytes": 0,
                    "detail": report["skipped"][-1], "data": report["budget"]})
                try:
                    # the work done before the timeout is journaled too: the
                    # pass will not reach `_run_pass`'s own write
                    storage.of(db).housekeeping.log(
                        host, report["entries"], actor=actor)
                except Exception:  # noqa: BLE001 - the report is already built
                    pass
        else:
            report.setdefault("budget", budget.summary())
            if not dry_run and not report.get("disabled") and not report.get("timed_out"):
                state[key] = time.time() if now is None else float(now)
        return report
    finally:
        state.pop(session_lock.HOLDER_KEY, None)
        try:
            session_lock.write_content(lock, state)
        finally:
            lock.close()


def _run_pass(cfg, db, policy: Policy, *, host: str, actor: str, dry_run: bool = False,
              busy: bool = False, agents_in_turn: set | None = None,
              now: float | None = None,
              runtime=None, artifact_scan: bool = True,
              free_target: int = 0, disk_limits: dict | None = None,
              budget: PassBudget | None = None,
              cursor=None, on_cursor=None, units_dir: str | None = None) -> dict:
    """Un passage de ménage sur CET hôte ; rend le rapport.

    * dossiers temporaires : quota par agent (sauf agent en tour) ; dossier
      d'un agent absent du registre supprimé ;
    * caches partagés : éviction jusqu'au quota, seulement si aucun tour ne
      tourne (`busy` faux) — sauf le cache npm pendant un tour, quand aucun
      npm ne tourne et que rien ne le tient (#3293) ; sous pression disque
      (`free_target`, ou `disk_limits` pour le seuil d'alerte, espace libre à
      préserver), l'éviction libère en plus le déficit, et les fichiers des
      autres caches non ouverts et vieux de plus d'une heure partent même
      pendant un tour (#10975) ;
    * worktrees suivis dont le lot est fini : retirés s'ils sont propres et
      intégrés (garde-fous de `_worktree_pass`), sinon gardés et signalés ;
      #1665 : un worktree orphelin (aucun lot nommé, ou lot fini sans
      intégration) est retiré après 24 h d'inactivité s'il est propre et
      poussé et qu'aucun agent ne l'utilise ;
    * #2743 : clones ad hoc rattachés à un lot fini depuis plus de 24 h
      (`housekeeping_clones`), retirés sous les garde-fous de ce module ;
    * #10371 : clones d'état régénérables des trains et du radar
      (`housekeeping_state_clones`), inactifs 24 h, sous leur verrou et
      seulement si leurs refs locales sont prouvées préservées ;
    * L230: regenerable build dirs of idle worktrees (`build_artifacts`),
      when `artifact_scan` (the runner: at most every `SCAN_EVERY_S`);
    * conteneurs des tours d'ameesh finis (L73, `reap_containers`) ;
    * volumes Docker sans conteneur (L73/#2003, `reap_volumes`) : ceux que le
      mesh a déclarés jetables (`ameesh.bench=disposable`) sont récoltés après
      `docker_volume_idle` d'absence continue, les autres signalés avec leur
      commande, jamais supprimés ;
    * scopes systemd `dsh-subprocess-*` d'un tour clos (#3226,
      `reap_dsh_scopes`), tués après `DSH_SCOPE_GRACE_S` ; non attribuables :
      gardés et signalés ;
    * entrées de /tmp signalées pendant un tour : jamais supprimées si non
      attribuées (#222) ; un signalement attribué d'avant #222, supprimé si
      abandonné (garde-fous de `_orphan_verdict`, L162) ; sinon dites avec la
      raison ;
    * bilan (`mesure`), avec les plus grosses entrées de /tmp si le tmpfs
      atteint l'alerte.

    #3802 : `budget` borne chaque phase ; le prochain point de contrôle lève
    `_PassExpired`, que `run_pass` rend en rapport `timed_out` (avec ce que
    le passage avait déjà fait, par `budget.context`).

    `dry_run` : rien n'est supprimé ni écrit en base ; le plan est rendu."""
    now = time.time() if now is None else float(now)
    agents_in_turn = set(agents_in_turn or ())
    entries: list[dict] = []
    plan: list[dict] = []
    skipped: list[str] = []
    unowned: list[dict] = []
    if disabled():
        return {"host": host, "dry_run": dry_run, "disabled": True, "entries": [],
                "plan": [], "skipped": ["AMEESH_HOUSEKEEPING=off"], "unowned": [],
                "measure": None}
    if budget is None:
        budget = PassBudget(HOST_PASS_BUDGET_S)
    # #3802 (B1) : réserve des phases qui suivent les worktrees ; jamais plus
    # du tiers d'un budget court (un appelant peut borner la passe à moins).
    reserve = min(HOST_PASS_RESERVE_S, max(0.0, budget.budget / 3.0))
    budget.context = {"entries": entries, "plan": plan, "skipped": skipped,
                      "unowned": unowned, "orphans": []}
    budget.check("registry")
    # #5588 : la rétention est globale, indépendante des lots de log().
    # Une passe effective la purge une fois, même si son budget expire ensuite.
    # #5589 (N de revue #5588) : la purge précède les lectures de la base ;
    # une base injoignable ne doit pas emporter le ménage local qui suit.
    # L'échec est un constat de la passe — la purge reste due au passage
    # suivant — et surtout pas une sortie en erreur.
    if not dry_run:
        try:
            storage.of(db).housekeeping.purge_retention()
        except Exception as exc:  # noqa: BLE001 - cleanup must survive a DB outage
            from . import db as db_mod
            skipped.append("retention: %s; local cleanup continues, purge deferred"
                           % db_mod.explain(exc))
    troot, croot = tmp_root(cfg, policy), cache_root(cfg, policy)
    registered: set[str] = set()
    protected: set[str] = set()
    cwd_of: dict[str, str] = {}
    retired_cwds: set[str] = set()
    active_cwds: set[str] = set()
    agent_rows: list[dict] = []
    running: set[str] = set(agents_in_turn)
    try:
        agent_rows = list(storage.of(db).operations.listing())
        for row in agent_rows:
            registered.add(row["name"])
            if row.get("cwd"):
                protected.add(os.path.abspath(os.path.expanduser(row["cwd"])))
                cwd_of[row["name"]] = os.path.abspath(os.path.expanduser(row["cwd"]))
                # #10365 : le dépôt principal d'un agent retiré, seul à y travailler
                (retired_cwds if row.get("retired_ts") is not None
                 else active_cwds).add(os.path.realpath(cwd_of[row["name"]]))
            if row.get("status") == "running" and row.get("lease_live"):
                running.add(row["name"])
    except Exception:  # registre illisible : on ne supprime aucun dossier d'agent
        registered = None  # type: ignore[assignment]
    budget.check("tmp")
    # 1. dossiers temporaires des agents
    key = mesh_key(cfg)
    # #2704 : un seul relevé des processus de l'utilisateur par passage (il
    # lit /proc/*/maps : ~200 ms, 5–6 s sur un runner CI chargé) ; False quand
    # la lecture est impossible. #8050 : le même relevé sert au balayage de
    # /tmp et /dev/shm (6b), lu seulement si l'un des deux en a besoin.
    procs = PassProcs(policy.unreadable_ok)

    def held_by_user(path: str) -> str:
        return tmp_user_holder(path, procs.get())

    # #2493 : dernier signalement d'un dossier sans propriétaire, pour ne pas
    # le répéter dans `skipped` à chaque passe (un constat persistant suffit).
    last_unowned: dict[str, dict] = {}
    # #3277 : dernier constat `over_quota` d'un dossier qu'un autre mesh (ou
    # une ancienne clé de celui-ci) possède, levé par `resolved` ou `gone`
    last_over: dict[str, dict] = {}
    try:
        for row in storage.of(db).housekeeping.latest_by_path(
                host, "tmp", only_paths_with=("unowned", "over_quota")):
            if row.get("action") == "unowned":
                last_unowned[row["path"]] = row
            elif row.get("action") == "over_quota":
                last_over[row["path"]] = row
    except Exception:  # journal illisible : on signale, sans doublon garanti
        last_unowned, last_over = {}, {}
    seen_unowned: set[str] = set()
    seen_over: set[str] = set()
    if os.path.isdir(troot) and _managed(troot):
        for name in sorted(os.listdir(troot)):
            if budget.expired():
                budget.timed_out = True
                skipped.append("tmp: pass budget reached, remaining temporary "
                               "directories left for the next pass")
                break
            full = os.path.join(troot, name)
            if name == MARKER or not os.path.isdir(full) or os.path.islink(full):
                continue
            owner = read_owner(troot, name)
            if owner is not None and owner != key:
                # L219: another mesh of this host (same state directory)
                # manages it: never deleted nor evicted here. #3277 : mais
                # mesuré, et signalé au-delà du quota ; une ancienne clé de CE
                # mesh (`former_mesh_keys`) range ses entrées de lots clos.
                if FALLBACK_SEP in name:
                    continue
                from . import housekeeping_stale
                seen_over.add(full)
                found = housekeeping_stale.check(
                    db, troot=troot, name=name, agent=tmp_agent(name, owner),
                    owner=owner, key=key, policy=policy, now=now, dry_run=dry_run,
                    previous=last_over.get(full), agents=sorted(registered or ()),
                    holder=held_by_user)
                entries += found["entries"]
                plan += found["plan"]
                skipped += found["skipped"]
                continue
            agent = tmp_agent(name, key)
            if registered is None and owner is None:
                continue
            # L219: an agent in turn here (`agents_in_turn`) or with a live
            # lease (another runner, a CLI) keeps its directory, registered
            # or not
            if agent in running:
                if registered is not None and agent not in registered:
                    skipped.append("tmp %s kept: in turn" % full)
                continue
            # a fallback directory (`hold_tmp`) served one turn: deleted once
            # idle, like the directory of an agent absent from the registry
            orphan = FALLBACK_SEP in name or (registered is not None
                                              and agent not in registered)
            # #2326 : la suppression ne vise que ce qui est À NOUS. Un dossier
            # sans fichier de propriétaire de ce mesh (worktree créé par un
            # agent à la racine partagée, dossier d'un autre mesh d'avant L219,
            # nom inconnu) n'est jamais supprimé, même ancien : un registre
            # vide, partiel ou ancien ne doit rien détruire.
            if orphan and owner != key:
                # #2493 (N1) : ce dossier n'est jamais supprimé (#2326) ; on
                # ne le répète plus dans `skipped` à chaque passe. Un constat
                # unique le suit, re-signalé seulement s'il change ou après
                # UNOWNED_REFRESH_S, et l'alerte `tmp_unowned` le reprend.
                seen_unowned.add(full)
                previous = last_unowned.get(full)
                data = (previous or {}).get("data") or {}
                try:
                    st = os.stat(full)
                    ino, dev, mtime = st.st_ino, st.st_dev, st.st_mtime
                except OSError:
                    ino = dev = mtime = None
                changed = (previous is None or data.get("ino") != ino
                           or data.get("dev") != dev or data.get("mtime") != mtime)
                # #2493 : ne pas parcourir un dossier inchangé à chaque passe ;
                # sa taille journalisée suffit tant que rien ne le modifie.
                size = (size_of(full) if changed or previous.get("bytes") is None
                        else int(previous["bytes"]))
                first_seen = data.get("first_seen") or now
                # #2556 : la commande d'inspection est la même pour l'entrée
                # journalisée et pour la liste ; un seul parcours des copies.
                command = tmp_recovery_command(full)
                if changed or now - float((previous or {}).get("at_ts") or 0) \
                        >= UNOWNED_REFRESH_S:
                    entries.append({
                        "kind": "tmp", "action": "unowned", "path": full,
                        "bytes": size, "agent": agent,
                        "detail": "no owner file of this mesh: never deleted; "
                                  "inspect with the command, then move it or "
                                  "remove it manually once its work is saved",
                        "data": {"ino": ino, "dev": dev, "mtime": mtime,
                                 "first_seen": first_seen, "command": command}})
                unowned.append({"path": full, "bytes": size, "agent": agent,
                                "first_seen": first_seen,
                                "command": command})
                continue
            why = tmp_problem(full, owner, key, registered=not orphan,
                              idle_after=policy.orphan_idle, now=now, budget=budget)
            if why:
                skipped.append("tmp %s kept: %s" % (full, why))
                continue
            # L219: a turn holds the lock (shared) from its start to its end;
            # everything is checked again under the exclusive lock, right
            # before deleting or evicting
            lock = None if dry_run else tmp_lock(troot, name, exclusive=True)
            if not dry_run and lock is None:
                skipped.append("tmp %s kept: in turn (lock held)" % full)
                continue
            try:
                if not dry_run and (read_owner(troot, name) != owner or tmp_problem(
                        full, owner, key, registered=not orphan,
                        idle_after=policy.orphan_idle, now=now, budget=budget)):
                    skipped.append("tmp %s kept: changed during the pass" % full)
                    continue
                if orphan:
                    # #2704 : un dossier utilisé par un processus vivant
                    # (AppImage extraite et lancée hors tour) n'est jamais
                    # supprimé, même ancien et sans copie git : ses fichiers
                    # projetés en mémoire (/proc/<pid>/maps) le trahissent.
                    held = held_by_user(full)
                    if held:
                        skipped.append("tmp %s kept: %s" % (full, held))
                        continue
                    size = size_of(full)          # avant tout retrait : total libéré
                    # #2493 (N2) : un dossier qui porte une copie git n'est
                    # supprimé qu'après la preuve qu'aucun travail n'y est à
                    # garder (propre, poussé ou intégré, sans verrou, sans
                    # sous-module, sans processus dedans) ; les worktrees sont
                    # retirés par `git worktree remove`, jamais `--force`.
                    # Sinon il reste, avec la raison et la commande à lancer.
                    git_repos: list[str] = []
                    copies, doubt = _git_copies_report(full)
                    if doubt:
                        skipped.append("tmp %s kept: git copies not fully inspected "
                                       "— %s" % (full, doubt))
                        continue
                    if copies:
                        work = tmp_git_work(
                            full, build_artifacts.rules_of(policy.artifacts),
                            report=(copies, doubt))
                        if work:
                            command = tmp_recovery_command(full, report=(copies, doubt))
                            skipped.append("tmp %s kept: git work — %s ; inspect "
                                           "with: %s" % (full, work, command))
                            continue
                        if not dry_run:
                            ok, error, git_repos = recover_tmp_git_copies(
                                full, report=(copies, doubt))
                            if not ok:
                                skipped.append("tmp %s kept: git worktree removal "
                                               "refused — %s" % (full, error))
                                continue
                    plan.append({"kind": "tmp", "path": full, "agent": agent,
                                 "action": "suppression", "bytes": size,
                                 "detail": "agent not in the registry"})
                    if not dry_run:
                        try:
                            freed = _safe_rmtree(full, troot)
                        except (OSError, RefusedDeletion) as exc:
                            freed = int(getattr(exc, "freed", 0) or 0)
                            cause = getattr(exc, "cause", exc)
                            cause_text = _cause_text(cause)
                            if os.path.lexists(full):
                                left = size_of(full)
                                detail = ("agent not in the registry: deletion "
                                          "failed: %s" % cause_text)
                                if left:
                                    detail += ("; %s left"
                                               % resources_mod.fmt_value("q", left))
                                skipped.append("tmp %s kept: deletion failed — %s"
                                               % (full, cause_text))
                                entries.append({"kind": "tmp", "action": "failed",
                                                "path": full, "agent": agent,
                                                "bytes": freed, "detail": detail})
                                continue
                            freed = max(freed, size)
                        if os.path.lexists(full):
                            skipped.append("tmp %s kept: still present after deletion"
                                           % full)
                            entries.append({"kind": "tmp", "action": "failed",
                                            "path": full, "agent": agent,
                                            "bytes": freed,
                                            "detail": "agent not in the registry: "
                                                      "deletion failed: path still "
                                                      "present"})
                            continue
                        for repo in git_repos:
                            prune_worktrees(repo)
                        for leftover in (owner_file(troot, name), lock_file(troot, name)):
                            try:
                                os.unlink(leftover)
                            except OSError:
                                pass
                        entries.append({"kind": "tmp", "action": "deleted", "path": full,
                                        "bytes": freed, "agent": agent,
                                        "detail": "agent not in the registry"
                                        + ("; git worktrees recovered"
                                           if git_repos else "")})
                    continue
                # #2704 : l'éviction ne touche pas un dossier qu'un processus
                # vivant utilise (cwd, fichiers ouverts ou projetés en
                # mémoire) : une AppImage extraite y tourne hors tour, et
                # libérer son quota la fait crasher. Le quota reste dit par le
                # relevé tmpfs ; on ne supprime pas sous le processus.
                held = held_by_user(full)
                if held:
                    skipped.append("tmp %s kept: %s (no eviction)" % (full, held))
                    entries.append({"kind": "tmp", "action": "held", "path": full,
                                    "bytes": size_of(full), "agent": agent,
                                    "detail": held})
                    continue
                result = evict_lru([full], troot, policy.tmp_quota, now=now,
                                   dry_run=dry_run, budget=budget)
                episode = tmp_episode(db, host, full, result, now=now)
                if result["files"]:
                    plan.append({"kind": "tmp", "path": full, "agent": agent,
                                 "action": "éviction", "bytes": result["evicted"],
                                 "detail": "%d file(s), quota %s" % (
                                     result["files"],
                                     resources_mod.fmt_value("q", policy.tmp_quota))})
                if result.get("mounts_unreadable"):
                    skipped.append("tmp %s: mount table unreadable "
                                   "(platform layer), nothing evicted" % full)
                elif result["truncated"]:
                    skipped.append("tmp %s: listing truncated (%s), nothing evicted"
                                   % (full, "pass budget reached" if result.get("budget_reached")
                                      else "%s file limit" % WALK_LIMIT))
                elif result["blocked"]:
                    skipped.append("tmp %s: quota held by %s this pass cannot remove, "
                                   "nothing evicted" % (full, resources_mod.fmt_value(
                                       "q", result["unremovable"])))
                for tree in result["worktrees"]:
                    skipped.append("tmp %s: git work tree %s left out of the eviction"
                                   % (full, tree))
                for link in result["worktree_symlinks"]:
                    skipped.append("tmp %s: git marker `.git` of %s is a symbolic link, "
                                   "left out of the eviction" % (full, link))
                if not dry_run:
                    entries.extend(eviction_entries(
                        result, kind="tmp", path=full, quota=policy.tmp_quota, agent=agent,
                        since=episode["since"], resolved=episode["resolved"],
                        db=db, host=host, now=now))
            finally:
                if lock is not None:
                    lock.close()
        # #2493 : un constat sans propriétaire dont le dossier a disparu est
        # clos (l'alerte `tmp_unowned` s'arrête), comme une entrée de /tmp.
        if not dry_run:
            for path in last_unowned:
                if path in seen_unowned or os.path.lexists(path):
                    continue
                entries.append({"kind": "tmp", "action": "gone", "path": path,
                                "detail": "unowned temporary directory gone"})
            for path in last_over:
                if path in seen_over or os.path.lexists(path):
                    continue
                entries.append({"kind": "tmp", "action": "gone", "path": path,
                                "detail": "temporary directory over quota gone"})
    # 1b. #8020 : dossiers temporaires des lots finis. Un lot en cours garde
    #     le sien d'un tour à l'autre ; l'agent en tour et tout processus qui
    #     le tient le gardent aussi (verrou et doute : rien n'est retiré).
    budget.check("lot_tmp")
    try:
        lot_cleanup = cleanup_lot_dirs(
            cfg, policy, db=db, host=host, running=running, ended_only=True,
            now=now, dry_run=dry_run, reason="closed")
    except Exception as exc:  # jamais fatal pour le passage
        lot_cleanup = {"entries": [], "plan": [], "skipped": [
            "lot temp dirs: pass failed (%s)" % type(exc).__name__]}
    entries += lot_cleanup["entries"]
    plan += lot_cleanup["plan"]
    skipped += lot_cleanup["skipped"]
    budget.check("caches")
    # 2. caches partagés
    # #3293 : sous pression disque (moins que `free_target` libre sur le
    # système du cache), libérer au moins le déficit — et, pour le cache npm
    # (copies, pas un store à liens durs), sans attendre qu'aucun tour ne
    # tourne : il suffit qu'aucun npm ne tourne et que rien ne le tienne.
    # #10975 : sous cette même pression, les autres caches (store pnpm, yarn,
    # XDG) sont aussi évincés pendant un tour, mais seulement les fichiers
    # vieux de plus d'une heure qu'aucun processus ne tient (cf. held_by_user,
    # même relevé des chemins tenus par les processus, fichier par fichier).
    deficit = 0
    free = None
    target = int(free_target or 0)
    if (target > 0 or disk_limits) and os.path.isdir(croot):
        try:
            usage = shutil.disk_usage(croot)
        except OSError:
            usage = None
        if usage is not None:
            free = usage.free
            if disk_limits:
                target = max(target, resources_mod.housekeeping_free_target(
                    disk_limits, usage.total))
            if target > 0 and free < target:
                deficit = target - int(free)
    directories: list[str] = []
    if os.path.isdir(croot) and _managed(croot):
        managers = None
        busy_said = False
        held_snapshot = None
        snapshot_ok = False
        if busy and deficit > 0:
            value = procs.refresh()
            if value and getattr(value, "available", False):
                held_snapshot = value
                snapshot_ok = True
        real_dirs: dict[str, str] = {}
        for name, _variables in cache_names(policy):
            full = os.path.join(croot, name)
            if not os.path.isdir(full) or os.path.islink(full):
                continue
            if name == "npm":
                if managers is None:
                    managers = package_managers_running()
                if "npm" in managers:
                    skipped.append("cache npm kept: npm is running on the host")
                    continue
                held = held_by_user(full)
                if held:
                    skipped.append("cache npm kept: %s (no eviction)" % held)
                    continue
                real_dirs[full] = _real(full)
                directories.append(full)
            elif busy and deficit <= 0:
                if not busy_said:
                    skipped.append("caches: a turn is in progress on the host, "
                                   "eviction postponed")
                    busy_said = True
            elif busy:
                # #10975 : sous pression disque, un tour en cours n'empêche
                # plus l'éviction des fichiers non ouverts et vieux d'une
                # heure ; sans relevé lisible des processus, on garde le
                # cache (fail-closed).
                if not snapshot_ok:
                    skipped.append("cache %s kept: process paths unreadable "
                                   "during a turn (no eviction)" % name)
                    continue
                real_dirs[full] = _real(full)
                directories.append(full)
            else:
                real_dirs[full] = _real(full)
                directories.append(full)
        if directories:
            def is_held(path: str) -> str:
                real = path
                for source, target in real_dirs.items():
                    if path == source or path.startswith(source + os.sep):
                        real = target + path[len(source):]
                        break
                return snapshot_holder(held_snapshot, real, croot)

            result = evict_lru(
                directories, croot, policy.cache_quota, now=now,
                dry_run=dry_run, evict_at_least=deficit, budget=budget,
                is_held=is_held if (busy and deficit > 0 and snapshot_ok) else None)
            detail = "%d file(s), quota %s" % (
                result["files"], resources_mod.fmt_value("q", policy.cache_quota))
            if deficit:
                detail += ", %s freed under disk pressure (%s needed)" % (
                    resources_mod.fmt_value("q", result["evicted"]),
                    resources_mod.fmt_value("q", deficit))
            if result["files"]:
                plan.append({"kind": "cache", "path": croot, "action": "éviction",
                             "bytes": result["evicted"], "detail": detail})
                if not dry_run:
                    entries.append({"kind": "cache", "action": "evicted", "path": croot,
                                    "bytes": result["evicted"],
                                    "detail": "quota %s: %d oldest file(s) evicted%s"
                                              % (resources_mod.fmt_value("q", policy.cache_quota),
                                                 result["files"],
                                                 " (disk pressure)" if deficit else "")})
            if result.get("held_files"):
                skipped.append("caches: %d file(s), %s held by a process kept "
                               "from eviction" % (
                                   result["held_files"],
                                   resources_mod.fmt_value("q", result["held"])))
            if result.get("mounts_unreadable"):
                skipped.append("caches: mount table unreadable (platform layer), "
                               "nothing evicted")
            elif result["truncated"]:
                skipped.append("caches: listing truncated (%s), nothing evicted"
                               % ("pass budget reached" if result.get("budget_reached")
                                  else "%s file limit" % WALK_LIMIT))
            elif result["blocked"]:
                skipped.append("caches: quota held by %s this pass cannot remove, nothing evicted"
                               % resources_mod.fmt_value("q", result["unremovable"]))
            elif result["over_quota"]:
                skipped.append("caches: quota still exceeded (%s)"
                               % ("files less than an hour old or held by a process"
                                  if result.get("held_files")
                                  else "files less than an hour old"))
            if deficit and not (result.get("mounts_unreadable") or result["truncated"]
                                or result["evicted"] >= deficit):
                # ce qui reste libre après l'éviction, pour dire l'écart
                left = (free + result["evicted"]) if free is not None else 0
                skipped.append("caches: disk pressure persists (%s free under %s target), "
                               "%s freed" % (resources_mod.fmt_value("q", left),
                                             resources_mod.fmt_value("q", target),
                                             resources_mod.fmt_value("q", result["evicted"])))
    # 2a. #11371 : cache pip de l'utilisateur, racine déclarée seulement
    if policy.pip_cache_root and not budget.expired():
        pip_root = _expand(policy.pip_cache_root)
        purged = purge_user_cache(pip_root, min_age=policy.pip_cache_age, now=now,
                                  dry_run=dry_run, budget=budget)
        if purged["refused"]:
            if purged["refused"] != "absent":
                skipped.append("pip cache %s kept: %s" % (pip_root, purged["refused"]))
        elif purged["truncated"]:
            skipped.append("pip cache: listing truncated, nothing deleted")
        elif purged["files"]:
            detail = "%d file(s) older than %s" % (purged["files"],
                                                   fmt_idle(policy.pip_cache_age))
            plan.append({"kind": "pip_cache", "path": pip_root, "action": "purge",
                         "bytes": purged["bytes"], "detail": detail})
            if not dry_run:
                entries.append({"kind": "pip_cache", "action": "purged", "path": pip_root,
                                "bytes": purged["bytes"], "detail": detail})
        if purged["failed"]:
            skipped.append("pip cache: %d file(s) could not be deleted"
                           % len(purged["failed"]))
    budget.check("deps")
    # 2b. #248: node_modules shared per lockfile, entries no worktree links to
    if policy.deps and registered is None:
        skipped.append("deps: registry unreadable, worktrees unknown, nothing deleted")
    elif policy.deps and os.path.isdir(croot) and _managed(croot):
        from . import deps as deps_mod
        def known_worktrees() -> list[str]:
            # every worktree of the agents' repositories: links nobody
            # recorded are found there before an entry is deleted
            tops: set = set()
            for cwd in sorted(protected):
                if budget.expired() or budget.reserved(reserve):
                    break              # #3802: a bounded host pass
                tops.update(w["path"] for w in list_worktrees(cwd, budget=budget)
                            if not w.get("bare"))
            return sorted(tops | protected)

        for line in deps_mod.gc_node_modules(croot, now=now, idle=policy.deps_idle,
                                             dry_run=dry_run, worktrees=known_worktrees,
                                             budget=budget,
                                             reserve=reserve,
                                             allow=policy.unreadable_ok,
                                             quota=policy.cache_quota,
                                             pressure=deficit > 0):
            if line["action"] == "would-delete":
                plan.append({"kind": "deps", "path": line["path"], "action": "suppression",
                             "bytes": line["bytes"], "detail": line["detail"]})
            elif line["action"] == "kept":
                skipped.append("deps %s kept: %s" % (line["path"], line["detail"]))
                entries.append(line)  # #5022: retain the refusal in the durable log
            else:
                entries.append(line)
    budget.check("archive")
    # L230: one deleting pass at a time on the host, and the journal of its trash dirs
    lock_path = os.path.join(cfg.state_dir, MANAGED_DIR, "artifacts.lock")
    journal_path = os.path.join(cfg.state_dir, MANAGED_DIR, "artifacts.journal")
    #: #3396 : worktrees de lots finis qu'un doute sur les processus retient
    wt_blocked: dict = {}
    # #3728 : archives des worktrees gardés pour fichiers modifiés (les deux
    # durées de la fiche Host déclarées, sinon aucun archivage) ; celles dont
    # la conservation est échue partent à chaque passage, politique ou non
    from . import housekeeping_archive
    archive_root = housekeeping_archive.root_of(cfg.state_dir, MANAGED_DIR)
    archive = {"after": policy.dirty_worktree_after,
               "retention": policy.dirty_archive_retention, "root": archive_root} \
        if policy.dirty_worktree_after and policy.dirty_archive_retention else None
    for line in housekeeping_archive.prune(archive_root, now=now, dry_run=dry_run):
        if dry_run:
            plan.append(dict(line, action="suppression"))
        else:
            entries.append(line)
    budget.check("worktrees")
    # #4234 : la phase worktrees a son propre plafond, pour que le verrou
    # host-pass ne reste pas tenu ~8 min sur un hôte à ~480 arbres (mesuré
    # sur ameesh-agents-1) ; le curseur reprend au passage suivant.
    worktrees_budget = budget.slice(min(
        HOST_PASS_WORKTREES_BUDGET_S, max(0.0, budget.remaining() - reserve)))
    # 3. worktrees
    if policy.worktrees and registered is None:
        # sans registre, ni dossiers d'agents ni tours en cours connus
        skipped.append("worktrees: registry unreadable, no removal")
    elif policy.worktrees:
        from . import housekeeping_discovery
        local = {row["name"]: row["cwd"] for row in agent_rows
                 if row.get("host") == host and row.get("cwd")}
        found = housekeeping_discovery.discover(
            db, host, local, policy.worktree_roots, dry_run=dry_run,
            budget=worktrees_budget, inventory_only=not artifact_scan)
        housekeeping_discovery.notify_workcopies(db, host, found, now=now,
                                                  dry_run=dry_run, budget=worktrees_budget)
        from . import housekeeping_workcopies
        housekeeping_workcopies.recover(
            db, found, host=host, roots=policy.worktree_roots,
            protected=protected | {troot, croot, cfg.state_dir, *_shared_roots()},
            running=(running & set(local)) | agents_in_turn | ({"host-busy"} if busy else set()),
            policy=policy, now=now, dry_run=dry_run,
            budget=worktrees_budget)
        entries += found["entries"]
        plan += found["plan"]
        skipped += found["skipped"]
        wt_entries, wt_plan = _worktree_pass(db, host, dry_run=dry_run,
                                             protected=protected, now=now, running=running,
                                             artifacts=policy.artifacts,
                                             allow=policy.unreadable_ok, lock_path=lock_path,
                                             journal_path=journal_path,
                                             skip_roots=(troot, croot, cfg.state_dir)
                                             + _shared_roots(),
                                             known_agents=registered or (),
                                             blocked=wt_blocked, archive=archive,
                                             budget=worktrees_budget,
                                             # la tranche porte déjà la réserve
                                             reserve_s=0.0,
                                             cursor=cursor, on_cursor=on_cursor,
                                             cfg=cfg)
        entries += wt_entries
        plan += wt_plan
        budget.check("clones")
        # 3c. #2743: ad-hoc clones of ended lots (dry run by default);
        #     like the discovery, the runner rescans at most every 6 h.
        if artifact_scan:
            from . import housekeeping_clones
            try:
                cl_entries, cl_plan, cl_skipped = housekeeping_clones.reap(
                    db, host, cfg, roots=policy.worktree_roots, agents=cwd_of,
                    protected=protected, dry_run=dry_run, now=now,
                    artifacts=policy.artifacts, allow=policy.unreadable_ok,
                    lock_path=lock_path, journal_path=journal_path,
                    skip_roots=(troot, croot, cfg.state_dir) + _shared_roots(),
                    budget_s=max(0.0, budget.remaining() - reserve))
            except Exception as exc:  # never fatal for the pass
                cl_entries, cl_plan, cl_skipped = [], [], [
                    "clones: pass failed (%s)" % type(exc).__name__]
            entries += cl_entries
            plan += cl_plan
            skipped += cl_skipped
    # 3d. #10371: regenerable state clones of the trains and the radar, at
    #     the artifact-scan cadence (their activity walk is deep).
    #     #10978: an orphan train clone (no live owner designates it) is
    #     removed after 7 days, or 24 h under disk pressure; the registry
    #     unreadable disables that rule (doubt).
    if artifact_scan:
        from . import housekeeping_state_clones
        try:
            owners = (None if registered is None else
                      housekeeping_state_clones.live_runner_owners(
                          cfg, agent_rows, host=host, now=now))
            sc_entries, sc_plan, sc_skipped = housekeeping_state_clones.reap(
                cfg, dry_run=dry_run, now=now, lock_path=lock_path,
                journal_path=journal_path,
                rules=build_artifacts.rules_of(policy.artifacts),
                allow=policy.unreadable_ok,
                protected=protected | {troot, croot, cfg.state_dir},
                owners=owners, pressure=deficit > 0,
                budget=budget.slice(STATE_CLONES_BUDGET_S))
        except Exception as exc:  # never fatal for the pass
            sc_entries, sc_plan, sc_skipped = [], [], [
                "state clones: pass failed (%s)" % type(exc).__name__]
        entries += sc_entries
        plan += sc_plan
        skipped += sc_skipped
    budget.check("artifacts")
    # 3b. L230: regenerable build dirs of idle worktrees
    if artifact_scan and registered is not None:
        try:
            art = _artifact_pass(db, host, policy, cwd_of=cwd_of, dry_run=dry_run, now=now,
                                 skip_roots=(troot, croot, cfg.state_dir),
                                 lock_path=lock_path, journal_path=journal_path,
                                 running=running, known_agents=registered,
                                 budget=budget, reserve_s=reserve,
                                 retired_cwds=tuple(sorted(retired_cwds - active_cwds)))
        except Exception as exc:  # jamais fatal pour le passage
            art = {"entries": [], "plan": [], "skipped": [
                "artifacts: pass impossible (%s)" % type(exc).__name__]}
        entries += art["entries"]
        plan += art["plan"]
        skipped += art["skipped"]
    budget.check("containers")
    # 4. conteneurs : ceux des tours d'ameesh finis supprimés, autres signalés
    conteneurs = reap_containers(runtime, db, host, dry_run=dry_run, budget=budget)
    entries += conteneurs["entries"]
    plan += conteneurs["plan"]
    # 4b. #2003 : volumes Docker sans conteneur — ceux que le mesh a déclarés
    #     jetables (`ameesh.bench=disposable`, banc de lot) récoltés après
    #     `docker_volume_idle` d'absence continue ; les autres signalés,
    #     jamais supprimés
    budget.check("volumes")
    volumes = reap_volumes(runtime, db, host, policy, dry_run=dry_run, now=now,
                           budget=budget)
    entries += volumes["entries"]
    plan += volumes["plan"]
    # 4b-bis. #4560/#7081 : images Docker sans tag — celles que le mesh a
    #     déclarées jetables (`ameesh.lifetime=test`, construction d'un tour)
    #     récoltées après le même délai d'absence continue ; dans un docker
    #     rootless, les dangling sans étiquette aussi. Une image taguée n'est
    #     jamais supprimée ; un conteneur, même arrêté, garde son image.
    budget.check("images")
    images = reap_images(runtime, db, host, policy, dry_run=dry_run, now=now,
                         budget=budget)
    entries += images["entries"]
    plan += images["plan"]
    # 4c. #3226 : scopes systemd `dsh-subprocess-*` laissés par un tour clos
    #     (dsh sans la garde #490) : tués après le délai de grâce ; ceux qu'on
    #     ne sait pas attribuer gardés et signalés
    budget.check("scopes")
    try:
        scopes = reap_dsh_scopes(db, host, dry_run=dry_run, now=now, budget=budget)
    except Exception as exc:  # jamais fatal pour le passage
        scopes = {"entries": [], "plan": []}
        skipped.append("dsh scopes: pass failed (%s)" % type(exc).__name__)
    entries += scopes["entries"]
    plan += scopes["plan"]
    # 5. /tmp entries signaled during a turn (L162): an unattributed one is
    #    never deleted (#222), an attributed one (before #222) is deleted once
    #    abandoned (`_orphan_verdict` guards); #9761 names the turn witness as
    #    provisional owner after 24 h, for tracking only, and the others are
    #    told
    budget.check("orphans")
    gardes = protected | {troot, croot, cfg.state_dir}
    try:
        orphan_entries, orphan_plan, orphans = orphan_pass(
            db, host, policy, registered=registered, protected=gardes, running=running,
            dry_run=dry_run, now=now, budget=budget)
    except Exception as exc:  # jamais fatal pour le passage
        orphan_entries, orphan_plan, orphans = [], [], []
        skipped.append("/tmp: pass failed (%s)" % type(exc).__name__)
    entries += orphan_entries
    plan += orphan_plan
    skipped += declared_root_refused(cfg, policy)
    budget.context["orphans"] = orphans
    # 6. #4754 : unités de veille et de réveil qui nomment un venv versionné
    #    (retiré par le ménage des venv : 203/EXEC à chaque tir). Seulement
    #    quand l'appelant nomme le dossier des unités (exécuteur, CLI).
    if units_dir:
        budget.check("units")
        from . import watch
        try:
            repinned = watch.repin_units(units_dir, dry_run=dry_run)
        except Exception as exc:  # jamais fatal pour le passage
            repinned = []
            skipped.append("watch units: pass failed (%s)" % type(exc).__name__)
        for fix in repinned:
            entries.append({
                "kind": "unit", "action": "planned" if dry_run else "repinned",
                "path": fix["path"], "bytes": 0,
                "detail": "ExecStart %s -> %s" % (", ".join(fix["before"]),
                                                  ", ".join(fix["after"])),
                "data": {"before": fix["before"], "after": fix["after"]}})
    # 6b. #8020 : balayage des dossiers `ameesh-*` / `nexlink-*` de /tmp et
    #     /dev/shm, plus vieux que `sweep_age` et tenus par aucun processus.
    #     Le relevé porte ce qui a été fait (ou ce qui serait fait, en essai)
    #     et l'alerte `tmp_swept` reprend le total libéré.
    budget.check("sweep")
    try:
        # #8020 : le balayage s'arrête avant la réserve du passage, pour que
        # le bilan (`measure`) et les phases qui le suivent gardent leur temps.
        swept = tmp_sweep(policy, dry_run=dry_run, now=now,
                          budget=budget.window(reserve), procs=procs)
    except Exception as exc:  # jamais fatal pour le passage
        swept = {"entries": [], "plan": [], "skipped": [
            "tmp sweep: pass failed (%s)" % type(exc).__name__],
            "bytes": 0, "deleted": [], "doubt": ""}
    entries += swept["entries"]
    plan += swept["plan"]
    skipped += swept["skipped"]
    try:
        paquet_swept = paquet_cache_sweep(
            policy, dry_run=dry_run, now=now, budget=budget.window(reserve),
            procs=procs,
            repos=(None if registered is None else tuple(sorted(protected))))
        entries += paquet_swept["entries"]
        plan += paquet_swept["plan"]
        skipped += paquet_swept["skipped"]
    except Exception as exc:
        skipped.append("paquet cache: pass failed (%s)" % type(exc).__name__)
    budget.check("measure")
    try:
        bindings = storage.of(db).lot_sessions.listing() if not budget.expired() else ()
    except Exception:
        bindings = ()  # a missing registry must not prevent housekeeping
    report_measure = measure(cfg, policy, budget=budget, session_bindings=bindings)
    report_measure["tmp_sweep"] = {
        "age_s": policy.sweep_age, "bytes": swept["bytes"],
        "deleted": list(swept["deleted"]), "dry_run": dry_run,
        "doubt": swept["doubt"],
        # #8050 : lectures de la table des processus du passage et leur coût
        "procs_reads": procs.reads, "procs_s": round(procs.seconds, 3)}
    # #3802 : la trace des phases reste au journal (relevé `mesure`), pas
    # seulement dans la sortie de cette passe.
    report_measure["host_pass"] = budget.summary()
    from . import housekeeping_workcopies
    report_measure["workcopy_recovery"] = housekeeping_workcopies.summary(entries)
    report_measure["deps_kept"] = [dict(line) for line in entries
                                   if line.get("kind") == "deps"
                                   and line.get("action") == "kept"]
    report_measure["worktree_archives"] = dict(
        housekeeping_archive.survey(archive_root),
        after=policy.dirty_worktree_after, retention=policy.dirty_archive_retention)
    # les plus grosses entrées de /tmp, avec ce que le ménage en fera
    sorts = {o["path"]: o for o in orphans}
    for top in report_measure.get("system_tmp_top") or ():
        known = sorts.get(top["path"])
        if known is not None:
            top.update(agent=known.get("agent"), status=known.get("status"),
                       detail=known.get("detail"))
        top["command"] = "rm -rf -- %s" % shlex.quote(top["path"])
    report_measure["containers"] = {
        "ameesh": conteneurs["ameesh"], "others": conteneurs["others"],
        "others_total": conteneurs["others_total"], "bases": conteneurs.get("bases")}
    report_measure["volumes"] = {
        "ameesh": volumes["ours"], "others": volumes["others"],
        "others_total": volumes["others_total"]}
    report_measure["images"] = {
        "ameesh": images["ours"], "others_total": images["others_total"]}
    from . import docker_storage
    report_measure["docker_storage"] = docker_storage.collect(runtime, now=now)
    report_measure["docker_rootless_residue"] = docker_residue_inventory(runtime, budget=budget)
    if report_measure["docker_storage"] is not None:
        # #5861 : la cadence de CET hôte, pour juger plus tard de la fraîcheur
        report_measure["docker_storage"]["pass_period_s"] = docker_storage.pass_period(
            getattr(cfg, "housekeeping_interval", 0), budget.budget)
    # #3103 : un pont sur le réseau local de l'hôte (incident #3092), relevé
    # pour l'alerte critique `host_network_overlap` ; jamais fatal au passage
    from . import netcheck
    try:
        report_measure["docker_network"] = (
            None if runtime is None else netcheck.collect(cfg, now=now, runtime=runtime))
    except Exception as exc:
        report_measure["docker_network"] = None
        skipped.append("docker networks: not read (%s)" % type(exc).__name__)
    if wt_blocked:
        # #3396 : le doute tient des worktrees de lots finis. Le relevé le dit,
        # et l'épisode garde son début d'un passage à l'autre (alerte
        # `housekeeping_blocked` après HOUSEKEEPING_BLOCKED_S).
        previous = storage.of(db).housekeeping.last_measure(host)
        old = ((previous[0].get("data") or {}).get("worktrees_blocked")
               if previous else None)
        since = float(old.get("since")) if old and old.get("since") else now
        report_measure["worktrees_blocked"] = dict(wt_blocked, since=since)
    if not dry_run:
        entries.append({"kind": "mesure", "action": "measured", "path": troot,
                        "bytes": report_measure["tmp_bytes"] + report_measure["cache_bytes"],
                        "detail": "housekeeping summary",
                        "data": dict(report_measure, orphans=len(orphans),
                                     orphan_bytes=sum(o["bytes"] for o in orphans))})
        # #11618 : un `tmp_unowned` de plus de 7 jours ouvre son lot
        # déterministe (agent vivant de l'hôte), et la ligne `gone` le clôt.
        # La clôture est tentée AVANT d'écrire `gone` : sur `retry`, la ligne
        # `gone` est retenue, le constat `unowned` reste le dernier du chemin
        # et la passe suivante reproduit `gone` pour retenter. Jamais fatal
        # au passage ; le notificateur rattrape aussi avec son intention
        # durable (#11618 relecture).
        gone_entries = [entry for entry in entries
                        if entry.get("kind") == "tmp"
                        and entry.get("action") == "gone"
                        and entry.get("path")]
        if unowned or gone_entries:
            try:
                from . import tmp_unowned_lots
            except Exception:  # noqa: BLE001 — import en échec : retenir gone
                tmp_unowned_lots = None
            if tmp_unowned_lots is None:
                for entry in gone_entries:
                    try:
                        entries.remove(entry)
                    except ValueError:
                        pass
                    skipped.append(
                        "tmp_unowned lot not closed for %s (module unavailable); "
                        "gone line held for the next pass" % entry.get("path"))
            else:
                try:
                    due = [row for row in unowned
                           if row.get("first_seen") is not None
                           and now - float(row["first_seen"])
                           >= tmp_unowned_lots.THRESHOLD_S]
                    closed = tmp_unowned_lots._closed_hosts(db) if due else set()
                    for row in due:
                        alert = {"type": "tmp_unowned",
                                 "agent": row.get("agent"),
                                 "host": host, "path": row["path"],
                                 "since": row.get("first_seen"),
                                 "command": row.get("command")}
                        try:
                            tmp_unowned_lots.ensure_lot(
                                db, alert, listing=agent_rows,
                                closed_hosts=closed, cfg=cfg, now=now)
                        except Exception as exc:  # noqa: BLE001 — ménage d'abord
                            skipped.append("tmp_unowned lot not created for %s: %s"
                                           % (row["path"], type(exc).__name__))
                except Exception:  # noqa: BLE001 — lecture en échec
                    pass
                for entry in gone_entries:
                    path = entry.get("path")
                    try:
                        status = tmp_unowned_lots.resolve_for_source(
                            db, host, path, log=None)
                    except Exception as exc:  # noqa: BLE001
                        status = "retry"
                        reason = type(exc).__name__
                    else:
                        reason = "retry"
                    if status == "retry":
                        # La clôture reste due : ne pas écrire `gone` (qui
                        # deviendrait la dernière ligne du chemin et ne serait
                        # plus reproduit), la passe suivante le refera.
                        try:
                            entries.remove(entry)
                        except ValueError:
                            pass
                        skipped.append(
                            "tmp_unowned lot not closed for %s (%s); gone line "
                            "held for the next pass" % (path, reason))
        storage.of(db).housekeeping.log(host, entries, actor=actor)
    return {"host": host, "dry_run": dry_run, "entries": entries, "plan": plan,
            "skipped": skipped, "orphans": orphans, "unowned": unowned,
            "measure": report_measure,
            "containers": report_measure["containers"],
            "volumes": report_measure["volumes"],
            "images": report_measure["images"],
            "policy": policy.as_dict()}


# --------------------------------------------------------------------------
# CLI : ameesh menage [--dry-run | --apply] [--json]
# --------------------------------------------------------------------------

def caller_refusal(env=None) -> str | None:
    """Pourquoi l'appelant ne peut pas déclencher un ménage, ou None.

    Réservé à un humain habilité (session sans identité d'agent, utilisateur
    système qui possède les dossiers gérés) ou à l'exécuteur (qui appelle
    `run_pass` directement, sans passer par la CLI). Une session d'agent —
    lancée par l'exécuteur ou liée — ne déclenche jamais de suppression."""
    env = env if env is not None else os.environ
    for name in ("AMEESH_TURN_ID", "AGENT_MAIL_NAME"):
        if env.get(name):
            return ("agent session (%s set): housekeeping is reserved to a human or "
                    "the runner" % name)
    return None


#: L232: English labels of the plan actions and verdicts, for display only
#: (the values themselves stay as stored and as in `--json`)
ACTION_LABELS = {"attend": "waiting", "garde": "kept", "suppression": "delete",
                 "retrait": "remove", "disparu": "gone", "signalé": "flagged",
                 "éviction": "evict", "archivage": "archive then remove"}


def action_label(action) -> str:
    return ACTION_LABELS.get(action, action)


def _fmt(value) -> str:
    return resources_mod.fmt_value("bytes", value)


def print_report(report: dict) -> None:
    # #2173: a pass skipped by the host lock ran nothing; it must not print
    # "executed" (nor "nothing to do": the concurrent pass is doing the work).
    skipped_pass = report.get("status") == "skipped"
    timed_out = report.get("status") == "timed_out"
    if skipped_pass:
        reason = next(iter(report.get("skipped") or ()), "")
        mode = "skipped" + (" — %s" % reason if reason else "")
    elif timed_out:
        reason = next((note for note in report.get("skipped") or ()
                       if "budget" in note), "")
        mode = "TIMED OUT" + (" — %s" % reason if reason else "")
    else:
        mode = "DRY RUN (nothing is deleted; --apply to execute)" if report["dry_run"] \
            else "executed"
    print("housekeeping of %s — %s" % (report["host"] or "?", mode))
    blocked = report.get("blocked")
    if blocked:
        # #3802 : a skipped pass past the holder's budget names it here and
        # raises `housekeeping_blocked` (the journal line is already written).
        print("  held       by %s (pid %s) for %s%s — alert housekeeping_blocked"
              % (blocked.get("runner") or "?",
                 blocked.get("pid") if blocked.get("pid") is not None else "?",
                 fmt_idle(blocked.get("age_s") or 0),
                 " in phase %r" % blocked.get("phase") if blocked.get("phase") else ""))
    m = report.get("measure") or {}
    if m:
        for history in m.get("codex_thread_histories") or ():
            age = fmt_idle(max(0, time.time() - history["mtime"]))
            print("  Codex thread history  %s (%s; age %s; reported only)"
                  % (_fmt(history["bytes"]), history["path"], age))
        if m.get("codex_thread_histories_partial"):
            print("  Codex thread history  inventory incomplete")
        for name, row in (m.get("session_residue") or {}).items():
            age = fmt_idle(max(0, time.time() - row["oldest_mtime"])) if row["oldest_mtime"] else "unknown"
            print("  %s sessions  at least %s (%d files; oldest %s; %s; reported only)" %
                  (name, _fmt(row["bytes"]), row["files"], age, row["path"]))
            if row.get("partial"):
                print("    inventory incomplete")
            if row.get("entries_omitted"):
                print("    %d additional files omitted" % row["entries_omitted"])
            for lot in row.get("lots", ()):
                print("    lot %s: at least %s (%d files)" %
                      (lot["lot"], _fmt(lot["bytes"]), lot["files"]))
            if row.get("lots_omitted"):
                print("    %d additional lots omitted" % row["lots_omitted"])
            for entry in row.get("entries", ()):
                age = fmt_idle(max(0, time.time() - entry["mtime"]))
                print("    %s (%s; age %s; session %s; lot %s)" %
                      (entry["path"], _fmt(entry["bytes"]), age,
                       entry.get("session_id") or "?", entry.get("lot") or "?"))
        for row in m.get("user_residue") or ():
            age = fmt_idle(max(0, time.time() - row["oldest_mtime"])) if row["oldest_mtime"] else "unknown"
            print("  %s  at least %s (%s; oldest %s; reported only)" %
                  (row["kind"], _fmt(row["bytes"]), row["path"], age))
        docker_residue = m.get("docker_rootless_residue")
        if docker_residue:
            if docker_residue.get("path"):
                oldest = docker_residue.get("oldest_mtime")
                age = fmt_idle(max(0, time.time() - oldest)) if oldest is not None else "unknown"
                print("  Docker rootless  at least %s (%s; oldest %s; partial; reported only)" %
                      (_fmt(docker_residue["bytes"]), docker_residue["path"], age))
            else:
                print("  Docker rootless inventory incomplete: %s" % docker_residue["reason"])
        print("  temporary dirs        %s (%s); quota %s per agent"
              % (_fmt(m["tmp_bytes"]), m["tmp_root"], _fmt(m["tmp_quota"])))
        print("  shared caches         %s%s / %s (%s)%s"
              % ("at least " if m.get("cache_partial") else "",
                 _fmt(m["cache_bytes"]), _fmt(m["cache_quota"]), m["cache_root"],
                 " — partial: " + ", ".join(m["cache_partial"])
                 if m.get("cache_partial") else ""))
        if m.get("cache_quota_exceeded") is True:
            print("  shared caches: quota exceeded")
        elif m.get("cache_quota_exceeded") is None and m.get("cache_partial"):
            print("  shared caches: quota compliance unknown (partial measurement)")
        sys_tmp = m.get("system_tmp") or {}
        if sys_tmp.get("tmp_size_bytes"):
            print("  %-21s %s / %s (%s)%s" % (
                sys_tmp.get("tmp_path"), _fmt(sys_tmp.get("tmp_used_bytes")),
                _fmt(sys_tmp.get("tmp_size_bytes")), sys_tmp.get("tmp_fstype") or "?",
                " — ALERT: above %d %%" % round(m["tmpfs_alert"] * 100)
                if (m.get("system_tmp_fraction") or 0) >= m["tmpfs_alert"] else ""))
        # #8020 : /dev/shm a sa propre jauge, et le balayage son total
        sys_shm = m.get("system_shm") or {}
        if sys_shm.get("size_bytes"):
            print("  %-21s %s / %s (%s)%s" % (
                sys_shm.get("path") or "/dev/shm", _fmt(sys_shm.get("used_bytes")),
                _fmt(sys_shm.get("size_bytes")), sys_shm.get("fstype") or "?",
                " — ALERT: above %d %%" % round(m["shm_alert"] * 100)
                if (sys_shm.get("fraction") or 0) >= m["shm_alert"] else ""))
        swept = m.get("tmp_sweep") or {}
        if swept.get("deleted") or swept.get("bytes"):
            print("  sweep                 %d dir(s) of /tmp and /dev/shm, %s freed%s"
                  % (len(swept.get("deleted") or ()), _fmt(swept.get("bytes")),
                     " (dry run, nothing deleted)" if swept.get("dry_run") else ""))
    # en essai, les entrées de /tmp ont leur propre section (avec la commande)
    rows = [p for p in report["plan"] if p.get("kind") != "orphan"
            and p.get("action") != "unowned"] if report["dry_run"] \
        else [e for e in report["entries"] if e["kind"] != "mesure"
              and e.get("action") != "unowned"]
    if not rows and not skipped_pass:
        print("  nothing to do")
    for row in rows:
        print("  %-9s %-12s %-10s %s%s" % (
            row.get("kind", ""), action_label(row.get("action", "")),
            _fmt(row["bytes"]) if row.get("bytes") is not None else "",
            row.get("path", ""), " — %s" % row["detail"] if row.get("detail") else ""))
    # #2493 : les dossiers sans propriétaire ne sont ni supprimés ni répétés
    # dans `skipped` ; une section stable dit quoi inspecter.
    unowned = report.get("unowned") or ()
    if unowned:
        print("  unowned   temporary dirs without owner file (never deleted; "
              "inspect before any manual move):")
        for row in unowned:
            print("            %-10s %s — %s" % (
                _fmt(row.get("bytes")), row.get("path"), row.get("command")))
    if not skipped_pass:  # #2173: the reason is already in the banner, once
        for note in report.get("skipped") or ():
            print("  skipped   %s" % note)
    conteneurs = report.get("containers") or {}
    volumes = report.get("volumes") or {}
    images = report.get("images") or {}
    docker = (report.get("measure") or {}).get("docker_storage")
    if docker:
        print("  Docker storage (orphan count reported; only volumes and images this mesh "
              "DECLARED DISPOSABLE are reaped, after a measured idle delay): "
              "%s orphan volumes; %s private reclaimable build cache" % (
                  docker.get("orphan_volumes"), _fmt(docker.get("build_cache_reclaimable_bytes"))))
        if docker.get("build_cache_unsupported"):
            print("    build cache not measured: the docker buildx plugin is absent "
                  "(finding, not an alert)")
        for error in docker.get("errors") or ():
            print("    %s" % error)
    for c in conteneurs.get("ameesh") or ():
        if c["action"] != "suppression":
            print("  container %-12s %s — %s" % (action_label(c["action"]), c["path"],
                                                 c.get("detail") or ""))
    vus = {row.get("path") for row in rows}
    for v in volumes.get("ameesh") or ():
        # les états déjà listés dans `plan` (essai) ou `entries` (réalisation)
        # ne sont pas répétés ici : la section dit ce qui reste (attente,
        # signalement sans suppression)
        if v["path"] in vus:
            continue
        print("  volume %-12s %s — %s" % (action_label(v["action"]), v["path"],
                                          v.get("detail") or ""))
    for v in images.get("ameesh") or ():
        if v["path"] in vus:
            continue
        print("  image %-13s %s — %s" % (action_label(v["action"]), v["path"][:19],
                                         v.get("detail") or ""))
    if images.get("others_total"):
        print("    … %d untagged image(s) without the lifetime label "
              "(never deleted by ameesh)" % images["others_total"])
    for c in conteneurs.get("bases") or ():
        print("  container mesh database  %s  %s  (%s) — kept, do not remove" % (
            c.get("name") or c.get("id"), c.get("image"), c.get("status") or "?"))
    autres = conteneurs.get("others") or []
    if autres:
        print("  containers not started by an ameesh turn (never deleted by ameesh):")
        for c in autres:
            print("    %s  %s  (%s)  →  %s" % (c.get("name") or c.get("id"), c.get("image"),
                                              c.get("status") or "?", c["command"]))
    reste = (conteneurs.get("others_total") or len(autres)) - len(autres)
    if reste > 0:
        print("    … %d more not listed (report bounded to %d)" % (reste, OTHERS_TOP))
    volumes_autres = volumes.get("others") or []
    if volumes_autres:
        print("  Docker volumes without a container, not declared disposable by this mesh "
              "(never deleted by ameesh):")
        for v in volumes_autres:
            print("    %s  (%s)  →  %s" % (v.get("path"), v.get("detail") or "?",
                                           v.get("command") or ""))
        reste = (volumes.get("others_total") or len(volumes_autres)) - len(volumes_autres)
        if reste > 0:
            print("    … %d more not listed (report bounded to %d)" % (reste, VOLUMES_TOP))
    orphans = report.get("orphans") or []
    if orphans:
        print("  /tmp entries that appeared during a turn (never deleted by ameesh while "
              "unattributed; an attributed signal from before #222 follows once abandoned; "
              "an entry older than 24 h names its provisional owner):")
        for o in orphans:
            print("    %s  %s  (agent %s)  %s%s  →  %s" % (
                _fmt(o["bytes"]), o["path"], o.get("agent") or "?", action_label(o.get("status") or ""),
                " — %s" % o["detail"] if o.get("detail") else "", o["command"]))
    top = (report.get("measure") or {}).get("system_tmp_top") or []
    if top:
        print("  largest entries of %s:" % ((m.get("system_tmp") or {}).get("tmp_path")
                                             or "/tmp"))
        for e in top:
            if e.get("agent"):
                sort = ", left by %s: %s" % (e["agent"], action_label(e.get("status") or "?"))
            elif e.get("status"):   # #222: signaled during a turn, never charged to it
                sort = ", appeared during a turn, unattributed: to decide"
            else:
                sort = ", outside any agent turn: to decide"
            print("    %s  %s  (%s%s)  →  %s" % (
                _fmt(e.get("bytes")), e["path"], e.get("owner") or "?", sort,
                e.get("command") or ""))
    # #5052 : volume de tous les arbres gardés ou en attente, y compris
    # les HEAD non intégrés. Relevé borné, sans suppression ; les gardes
    # de fin, d'inactivité et de sécurité restent celles de la passe.
    sizes = report.get("worktree_sizes") or {}
    if sizes.get("kept", sizes.get("dirty")):
        label = "kept worktrees" if "kept" in sizes else "kept dirty worktrees"
        print("  %s by volume (biggest first; %d of %d measured "
              "in %ss):" % (label, sizes.get("measured") or 0,
                            sizes.get("kept", sizes.get("dirty")),
                            sizes.get("seconds") or 0))
        for row in sizes.get("top") or ():
            print("    %s%s  %s — %s" % (
                "≥ " if row.get("complete") is False else "",
                _fmt(row.get("bytes")), row.get("path"), row.get("detail") or ""))
        if sizes.get("unmeasured"):
            print("    … %d not measured this pass" % sizes["unmeasured"])
        print("    total measured %s; %s" % (
            _fmt(sizes.get("total_bytes")),
            "archive policy declared: end, inactivity and safety guards still apply"
            if sizes.get("archive_declared") else
            "archive policy NOT declared (Host card dirty_worktree_after / "
            "dirty_archive_retention): these trees stay"))


#: #4234 : temps maximal du relevé de volume de tous les arbres gardés ou en
#: attente (81 arbres, 7,2 Gio mesurés en 3,4 s sur agents-1) ; le relevé
#: est un affichage borné, jamais une condition de suppression.
WORKTREE_SIZE_BUDGET_S = 20.0
WORKTREE_SIZE_TOP = 10


def kept_worktree_sizes(plan, *, seconds: float = WORKTREE_SIZE_BUDGET_S) -> dict:
    """#5052 : tailles de TOUS les worktrees gardés ou en attente.

    `dirty` reste le sous-ensemble modifié/ignoré ; `kept` est le périmètre
    mesuré, y compris HEAD non intégré, processus et lots encore actifs.

    `plan` est le plan d'une passe en essai (les lignes `garde`/`attend` du
    kind `worktree`) ; chaque parcours est borné par le temps restant du
    relevé (20 s au total) et par 5 s pour un seul arbre. Rien n'est supprimé
    ni écrit : un arbre non mesuré est dit, jamais compté à zéro."""
    wanted = []
    dirty = 0
    seen = set()
    for row in plan or ():
        if (row.get("kind") != "worktree" or row.get("action") not in ("garde", "attend")
                or not row.get("path") or row["path"] in seen):
            continue
        seen.add(row["path"])
        wanted.append(row)
        detail = row.get("detail") or ""
        dirty += int("modified or untracked" in detail
                     or "ignored file(s) outside build artifacts" in detail)
    started = time.monotonic()
    deadline = started + max(0.0, float(seconds))
    measured = []
    for row in wanted:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        size, complete = build_artifacts.size_of(
            row["path"], budget=build_artifacts.Budget(min(left, 5.0)))
        measured.append({"path": row.get("path"), "bytes": size,
                         "complete": complete, "detail": row.get("detail") or "",
                         "lot": row.get("lot")})
    top = sorted(measured, key=lambda item: item["bytes"], reverse=True)[:WORKTREE_SIZE_TOP]
    return {"dirty": dirty, "kept": len(wanted), "measured": len(measured),
            "unmeasured": len(wanted) - len(measured),
            "total_bytes": sum(item["bytes"] for item in measured),
            "seconds": round(time.monotonic() - started, 1),
            "top": top}


def cmd_housekeeping(cfg, args) -> int:
    """`ameesh menage [--dry-run | --apply] [--json] [--by NOM]`.

    Essai par défaut : supprimer est un acte, pas un effet de bord d'une
    commande de lecture — l'exécuteur fait déjà le ménage automatique ; la
    commande sert d'abord à voir, et `--apply` à déclencher."""
    from . import canon as canon_mod
    from . import db as db_mod
    import sys

    apply = bool(getattr(args, "apply", False)) and not getattr(args, "dry_run", False)
    json_mode = bool(getattr(args, "json", False))
    if apply:
        refusal = caller_refusal()
        if refusal:
            print("ameesh menage: refused — %s" % refusal, file=sys.stderr)
            return 1

    def progress(message: str) -> None:
        # #4234 : le rapport n'est imprimé qu'à la fin d'une passe qui dure
        # jusqu'à 15 min. En texte, une ligne de vie va sur stdout tout de
        # suite (une sortie capturée n'est plus vide) ; la progression des
        # phases va sur stderr pour ne jamais polluer le JSON.
        mode = "apply" if apply else "dry run"
        if message == "started":
            print("housekeeping of %s — started (%s)" % (cfg.host or "?", mode),
                  file=sys.stderr, flush=True)
            if not json_mode:
                print("housekeeping of %s — running (%s; budget up to %s)…"
                      % (cfg.host or "?", mode, fmt_idle(HOST_PASS_BUDGET_S)),
                      flush=True)
        elif message.startswith("phase:"):
            print("  housekeeping: phase %s" % message.split(":", 1)[1],
                  file=sys.stderr, flush=True)
        elif message.startswith("timed_out:"):
            print("  housekeeping: pass budget reached in phase %s"
                  % message.split(":", 1)[1], file=sys.stderr, flush=True)

    db = db_mod.connect(cfg)
    try:
        db_mod.require_schema(db)
        host = cfg.host or ""
        try:
            canons = canon_mod.load_configured(cfg)
        except Exception:
            canons = []
        policy = effective(canons, host)
        try:
            limits = resources_mod.host_limits(canons, host)["limits"]
        except Exception:  # un canon illisible ne bloque pas la commande
            limits = {}
        busy = False
        if apply:
            try:
                busy = storage.of(db).hosts.turns_in_progress(host) > 0
            except Exception:
                busy = True
        actor = getattr(args, "by", "") or "human:%s" % getpass.getuser()
        from . import containers as containers_mod
        report = run_pass(cfg, db, policy, host=host, actor=actor, dry_run=not apply,
                          busy=busy,
                          # #3293/#10371 : l'éviction des caches suit le
                          # seuil d'alerte disque de l'hôte, pas seulement
                          # le seuil de pause.
                          disk_limits=limits,
                          runtime=containers_mod.Runtime.from_config(cfg),
                          progress=progress,
                          # #4754 : les unités de veille de CET hôte
                          units_dir=host_units_dir())
        if report.get("dry_run") and not report.get("status") == "skipped":
            # #4234 : le volume des arbres gardés est enfin visible, les plus
            # gros en tête ; le relevé ne supprime rien et reste borné.
            report["worktree_sizes"] = kept_worktree_sizes(report.get("plan") or ())
            report["worktree_sizes"]["archive_declared"] = bool(
                policy.dirty_worktree_after and policy.dirty_archive_retention)
        if json_mode:
            print(json.dumps(dict(report, schema="ameesh-menage/1"), ensure_ascii=False,
                             sort_keys=True, default=str))
        else:
            print_report(report)
        return 0
    finally:
        db.close()


#: L148 : ancienne graphie de :func:`cmd_housekeeping`, gardée pour les
#: importeurs et les tests pendant la transition ; retirée au stage 7.
cmd_menage = cmd_housekeeping


__all__ = ["Policy", "parse_policy", "effective", "turn_env", "hold_tmp", "Turn", "run_pass",
           "measure", "evict_lru", "worktree_state", "list_worktrees", "cmd_housekeeping",
           #: L148 : `from ameesh.menage import *` doit encore exposer
           #: l'ancienne graphie, retirée au stage 7 (comme menage.py).
           "cmd_menage",
           "caller_refusal", "orphan_pass", "tmp_top", "tmpfs_hint", "in_memory"]
