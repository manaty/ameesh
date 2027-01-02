# SPDX-License-Identifier: AGPL-3.0-only
"""Contrôles statiques avant le gel (#2542).

`ameesh work milestone <lot> frozen --sha S` passe, avant d'écrire le jalon,
les contrôles statiques que le projet déclare dans son propre arbre : le script
[`SCRIPT`] **du commit S**, lancé à la racine de l'arbre construit de S
(`ci_parts.extract`, jamais l'arbre de travail : ni fichier non suivi ni
modification locale n'y entre). Un script rouge refuse le gel, cause nommée et
sortie du script rendue à l'auteur.

Pourquoi : tout passe par paquet (canon §11 bis), il n'y a plus de CI de lot.
Le 18/10, deux lots (h-0900 test_1272, h-2000 test_1349) liaient au niveau
module une classe de test concrète d'un autre module ; l'attribution #1632 ne
l'a refusé qu'en CI de paquet — regel du paquet et une heure de CI perdue à
chaque fois. Un contrôle statique bon marché se passe avant le gel.

Le dépôt lu est `--repo` s'il est nommé (il doit porter S), sinon le
répertoire courant s'il porte S, sinon le dépôt du projet du lot
(`lot_class.repository`). Un SHA complet qu'aucun dépôt ne porte ou un arbre
sans script n'ont pas de contrôle à passer. La CLI exige auparavant un identifiant immuable (#2786, #2863) :
pas de référence symbolique ni de tête vide ; une abréviation de 12+ caractères
hexadécimaux doit se résoudre et est transmise en SHA complet.
`--no-static-checks "raison"` passe outre, la raison inscrite dans la note du
jalon.

Contrat du script, pour tout projet : lancé par l'interpréteur d'ameesh, cwd =
racine de l'arbre de S, environnement de l'appelant ; sortie 0 = vert, 1 =
rouge par le contenu, 2 = hors d'un arbre ameesh. #10687 : le protocole 2
(marque [`PROTOCOL_MARKER`] imprimée par le script) ajoute 3 = au moins un
contrôle coupé par son délai sans rouge (non concluant, canon §3). Sans cette
marque explicite et versionnée, un code non nul — 3 compris — reste rouge par
le contenu : un script antérieur qui sortait 3 pour un échec refuse toujours
le gel. Un rouge refuse le gel ; un délai dépassé est journalisé non concluant
dans la note du jalon et ne retient ni le gel ni le paquet (#10687). Il ne dure pas plus de [`TIMEOUT`]
secondes (au-delà, son groupe de processus est tué et le résultat est non
concluant), ni plus que le temps qui reste de l'échéance du gel entier quand
`before_freeze` en reçoit une (#4073). Le script choisit ses contrôles :
seulement ce que la suite exige déjà, statique et rapide — le gel n'est pas
une CI.

#3687 : le script reçoit aussi, dans [`GATE_ENV`], les chemins du lot que la
politique range avec la porte de fusion (JSON, liste de chemins dépôt) : la
règle de `review_policies.risk_classes` qui classe [`GATE_ANCHOR`] nomme les
chemins « porte de fusion » du §8, lus au canon configuré, sans liste en dur.
`[]` dit que la porte n'est pas touchée ; une variable absente dit que le
garde n'a pas pu le lire (cible, diff ou politique illisibles) — un doute,
que le script traite comme une porte touchée. Le script choisit ce qu'il en
fait (ameesh : les classes sans base de ses modules de contrat de la porte).

#5427 : les mêmes chemins de diff, tous, sont transmis dans [`PATHS_ENV`] :
l'avertissement d'herméticité du gel ne montre que les tests que le lot
change (`tests/test_*.py`), pas les constats déjà présents de la suite. Une
variable absente (lancement manuel du script) fait avertir sur toute la suite.

#7777 : les renommages du même diff, `(ancien, nouveau)` détectés par
`git diff -M`, sont transmis dans [`RENAMES_ENV`] : la garde
`scripts/garde-renommages-classe.py` refuse un déplacement dont le nouveau
chemin est classé plus bas que l'ancien sans que le canon le nomme (le cas
#7663 : le moteur de release Nexlink passé du cœur au module). Le gel transmet
toujours la liste, vide comprise ; quand le diff ne se lit pas, il refuse au
lieu de supposer qu'aucun fichier n'a bougé.

#10334 : la contiguïté des numéros de migration n'était vérifiée qu'à la
composition du paquet (`migration-gap`, #7007). Nexlink #10291 a été éjecté
deux fois pour un trou, et #10313 (P1, move prod) a attendu ~1 h 30 sans être
composé. Le gel applique la même qualification, seul porteur contre la tête de
sa cible ([`migration_gap`]), avant la relecture : une migration ajoutée à ou
sous la tête, ou qui laisse un trou au-dessus, refuse avec le remède
(renuméroter, réserver, regeler). Un numéro réservé activement par un autre
lot comble son trou : sans cela, deux lots à migration se sérialiseraient au
gel et le remède (renuméroter) créerait une collision.

#10891 : un trou au-dessus de la tête (cas « gap ») ne refuse plus le gel
quand un train d'intégration dessert la cible du lot (`<projet>:<branche>`
dans `integration_trains`) : le train renumérote lui-même chaque migration
ajoutée au premier numéro libre de son préfixe composé (#10724, #10865,
`train_migrations.rewrite`). Nexlink #10535 (866 sur develop à 849, 850–859
réservés) était refusé à 860 et son auteur renommait à la main, au prix de
ses avis. Le trou est alors noté dans le jalon et averti ; le refus reste dû
au train quand la renumérotation est impossible (migration historique
modifiée, nom ou numéro invalide, transport qualifié). Un numéro à ou sous la
tête (« behind »), un projet sans train et un dépôt sans disposition de
migrations lisible (le train ne renumérote alors rien) refusent comme avant.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

from . import work
from .canon import (GitError, _git, git_range_paths, git_range_renames,
                    git_toplevel)
from .deadline import Deadline

#: le script de contrôles du projet, chemin dépôt lu au commit gelé
SCRIPT = "scripts/freeze-checks.py"
#: borne de l'exécution entière du script (secondes)
TIMEOUT = 300
#: #10687 : code de sortie du script quand seuls des contrôles ont été coupés
#: par leur délai (non concluants, canon §3), sans aucun rouge par le contenu.
#: Miroir de `INCONCLUSIVE_RC` de scripts/freeze-checks.py.
INCONCLUSIVE_RC = 3
#: #10687 : marque explicite et versionnée du protocole de sortie, imprimée
#: en tête par le script. Le rc 3 n'est reclassé non concluant que si cette
#: ligne exacte est présente : un script antérieur (ou d'un autre projet) qui
#: sort 3 pour un échec reste rouge par le contenu, contrat préexistant.
#: Miroir de `PROTOCOL_MARKER` de scripts/freeze-checks.py.
PROTOCOL_MARKER = "freeze-checks-protocol: 2"
#: délai de moisson après la mort du groupe, au-delà du délai du script
REAP_TIMEOUT = 10
#: lignes de la sortie du script rendues dans un refus
TAIL_LINES = 60
#: causes d'un refus de gel ; aucune n'écrit de jalon
CAUSES = (
    "sha-unknown",       # --repo nommé ne porte pas le SHA gelé
    "tree-unreadable",   # l'arbre du SHA ne s'extrait pas
    "checks-red",        # le script a rendu une sortie non nulle
    "checks-incomplete",  # le script n'a pas fini dans le délai, ou ne démarre pas
    "migration-gap",     # #10334 : un numéro ajouté n'est pas contigu au-dessus de la cible
)
#: #10334 : un fichier de migration numéroté, même forme que le train (#4429)
_MIGRATION_FILE = re.compile(r"^(\d+)_.+\.sql$")
#: #3687 : le chemin qui désigne la porte de fusion dans la politique ; la
#: règle de classe qui le nomme porte les autres chemins de la porte (§8)
GATE_ANCHOR = "src/ameesh/fire.py"
#: #3687 : la variable où le script lit les chemins de la porte touchés
GATE_ENV = "AMEESH_FREEZE_GATE"
#: #5427 : les chemins du diff gelé, transmis au script pour que
#: l'avertissement d'herméticité ne montre que les tests du lot. Absente,
#: le script avertit sur la suite entière (lancement manuel).
PATHS_ENV = "AMEESH_FREEZE_PATHS"
#: #7777 : les renommages du diff gelé (`git diff -M`), paires
#: `[ancien, nouveau]` en JSON, pour la garde de classe des fichiers déplacés.
#: Le gel transmet toujours la liste, vide comprise ; d'autres lancements du
#: script (composition d'un paquet) laissent la garde inactive.
RENAMES_ENV = "AMEESH_FREEZE_RENAMES"
#: rappel de l'échappatoire, à la fin de chaque refus
BYPASS = ('fix the lot and freeze again; to freeze anyway: '
          '--no-static-checks "<reason>" (written in the milestone note)')


class Refused(work.WorkError):
    """Un gel refusé par les contrôles statiques : `cause` dans [`CAUSES`]."""

    def __init__(self, cause: str, why: str):
        super().__init__("freeze refused (%s): %s\n%s" % (cause, why, BYPASS))
        self.cause = cause
        self.why = why


def _safe_tmpdir(value: str | None) -> str:
    """Le dossier désigné s'il est hors du /tmp partagé, sinon "" (#11072)."""
    configured = (value or "").strip()
    if not configured:
        return ""
    parent = os.path.realpath(configured)
    shared = os.path.realpath("/tmp")
    if parent == shared or parent.startswith(shared + os.sep):
        return ""
    return parent


def _state_tmpdir() -> str:
    state = (os.environ.get("AMEESH_STATE")
             or os.environ.get("AGENT_MESH_STATE")
             or os.path.join(os.path.expanduser("~"), ".local", "state",
                             "ameesh"))
    return os.path.join(os.path.expanduser(state), "tmp")


def _tmp_parent() -> str:
    """#11072 : parent des arbres temporaires du gel, jamais /tmp.

    Suit `TMPDIR` quand il désigne un dossier sur disque hors de `/tmp` (le
    TMPDIR d'un tour ou d'une unité) ; sans lui, écrit sous l'état ameesh
    (`<état>/tmp`) plutôt que de retomber sur le /tmp par défaut de
    `tempfile`. Le chemin de repli est lui aussi résolu et refusé s'il tombe
    sous `/tmp` (état pointant sur /tmp ou lien vers /tmp) : repli sur
    `~/.local/state/ameesh/tmp`, et erreur si le home lui-même y tombe."""
    for candidate in (
            os.environ.get("TMPDIR"),
            _state_tmpdir(),
            os.path.join(os.path.expanduser("~"), ".local", "state", "ameesh",
                         "tmp")):
        parent = _safe_tmpdir(candidate)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            return parent
    raise RuntimeError(
        "#11072 : aucun dossier temporaire sûr hors de /tmp (TMPDIR, état "
        "ameesh et home résolvent tous sous /tmp)")


def commit_in(repo: str | None, sha: str) -> str | None:
    """Le SHA complet si `sha` désigne un commit de `repo`, sinon None."""
    if not repo or not sha or not os.path.isdir(repo):
        return None
    try:
        proc = _git(repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}")
    except GitError:
        return None
    out = proc.stdout.decode("ascii", "replace").strip()
    return out if proc.returncode == 0 and out else None


def declared(repo: str, commit: str) -> bool:
    """L'arbre de `commit` porte-t-il le script, en fichier ordinaire ?"""
    # `--full-tree` : les chemins se lisent depuis la racine du dépôt, même
    # quand `repo` est un sous-répertoire (le gel depuis `src/`, #2567).
    proc = _git(repo, "ls-tree", "--full-tree", commit, "--", SCRIPT)
    fields = proc.stdout.decode("utf-8", "replace").split(None, 2)
    return proc.returncode == 0 and fields[:2] in (["100644", "blob"], ["100755", "blob"])


def _worktree_root(repo: str) -> str:
    """La racine de l'arbre de travail qui contient `repo`, ou `repo` : un
    dépôt nu (sans arbre de travail) et un chemin hors dépôt restent tels
    quels ; un sous-répertoire est ramené à sa racine (#2567)."""
    top = git_toplevel(repo)
    if top and os.path.realpath(repo) != top:
        return top
    return repo


def resolve(sha: str, *, repo: str | None = None,
            project_repo: str | None = None) -> tuple[str | None, str | None]:
    """`(dépôt, commit complet)` où lire les contrôles du SHA gelé, ou
    `(None, None)`. Un `repo` explicite qui ne porte pas le SHA refuse ; un
    sous-répertoire est normalisé vers la racine de son arbre de travail."""
    if repo:
        where = _worktree_root(repo)
        commit = commit_in(where, sha)
        if commit is None:
            raise Refused("sha-unknown", "%s is not a commit of %s" % (sha, repo))
        return where, commit
    for candidate in (os.getcwd(), project_repo):
        if not candidate:
            continue
        where = _worktree_root(candidate)
        commit = commit_in(where, sha)
        if commit is not None:
            return where, commit
    return None, None


def _kill_group(proc) -> None:
    """Le script et ses enfants (un contrôle par processus) partent ensemble."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _tail(output: str) -> str:
    lines = output.rstrip().splitlines()
    if len(lines) > TAIL_LINES:
        lines = ["[… %d lines above]" % (len(lines) - TAIL_LINES)] + lines[-TAIL_LINES:]
    return "\n".join(lines)


def gate_rules(canons, project: str | None) -> list:
    """Les règles de classe qui nomment [`GATE_ANCHOR`], tous canons ; [] si
    aucune politique lisible ne le nomme."""
    from . import review
    rules = []
    for canon in canons or ():
        policy, problems = review.policy_from_federation(
            getattr(canon, "federation", None), project)
        if any(problem[1] == "error" for problem in problems):
            continue
        rules.extend(rule for rule in policy.rules
                     if any(rx.match(GATE_ANCHOR) for rx in rule.regexes))
    return rules


def changed_paths(cfg, item: dict, repo: str, commit: str) -> list[str] | None:
    """Les chemins du diff gelé (merge-base avec la cible..`commit`), triés ;
    None quand la cible ou le diff ne se lisent pas."""
    from . import lot_class
    target = lot_class.default_base(cfg, item, repo)
    if not target:
        return None
    try:
        return sorted(git_range_paths(repo, lot_class._landing_ref(repo, target),
                                      commit))
    except GitError:
        return None


def renamed_paths(cfg, item: dict, repo: str, commit: str) -> list[list[str]] | None:
    """Les renommages du diff gelé, paires `[ancien, nouveau]`, triés.

    Même diff que [`changed_paths`] (`git diff -M` depuis le merge-base de la
    cible) : ce sont les déplacements que la classe de revue doit couvrir.
    None quand la cible ou le diff ne se lisent pas — un doute que le gel
    refuse, jamais une liste vide rassurante (#7777).
    """
    from . import lot_class
    target = lot_class.default_base(cfg, item, repo)
    if not target:
        return None
    try:
        pairs = git_range_renames(repo, lot_class._landing_ref(repo, target),
                                  commit)
    except GitError:
        return None
    return [[old, new] for old, new in pairs]


def _added_numbered_migrations(repo: str, base: str,
                               commit: str) -> dict[str, dict[int, list[str]]]:
    """#10334 : les migrations numérotées ajoutées par `commit` depuis `base`,
    groupées par répertoire, quand la disposition du dépôt ne se lit pas.

    Seuls les chemins sous un dossier `migrations` comptent : un `.sql`
    numéroté ailleurs n'est pas une migration du registre."""
    try:
        proc = _git(repo, "diff", "--name-only", "--no-renames", "-z",
                    "--diff-filter=A", "%s...%s" % (base, commit))
    except GitError as exc:
        raise Refused("checks-incomplete",
                      "added files of %s..%s cannot be read: %s"
                      % (base, commit, exc)) from exc
    if proc.returncode != 0:
        raise Refused("checks-incomplete",
                      "added files of %s..%s cannot be read: %s"
                      % (base, commit,
                         proc.stderr.decode("utf-8", "replace").strip()[:300]))
    found: dict[str, dict[int, list[str]]] = {}
    for name in proc.stdout.decode("utf-8", "replace").split("\0"):
        if not name:
            continue
        parts = name.split("/")
        match = _MIGRATION_FILE.match(parts[-1])
        if match and "migrations" in parts[:-1]:
            found.setdefault(os.path.dirname(name), {}).setdefault(
                int(match.group(1)), []).append(name)
    return found


def _reserved_by_others(db, lot, slug: str, target: str) -> set[int]:
    """#10334 : les numéros de migration réservés activement par d'autres lots.

    Une réservation active comble un trou au-dessus de la tête : le paquet
    réunit les porteurs prêts, et refuser au gel un numéro réservé par un
    autre lot sérialiserait les lots à migration et pousserait à une
    renumérotation qui entrerait en collision (B auditeur, #10334). Le lot
    lui-même est exclu : sa réservation d'un numéro qu'il n'ajoute pas dans ce
    gel ne comble pas son propre trou.
    """
    from . import merge_queue, migrations, storage
    try:
        registry = storage.of(db).migration_reservations
        rows = registry.for_target("github.com/" + migrations.repo_key(slug),
                                   merge_queue._remote_branch(target))
    except Exception as exc:  # noqa: BLE001 - registre illisible = doute, pas un refus gap
        raise Refused("checks-incomplete",
                      "migration reservations of %s (%s) cannot be read: %s"
                      % (slug, target, exc)) from exc
    return {int(row["number"]) for row in rows
            if int(row["work_item_id"]) != int(lot)}


def train_renumbers(db, item: dict, target: str) -> bool:
    """#10891 : un train d'intégration dessert-il la cible du lot ?

    La clé du train est `<projet>:<branche>` (`land.lock_key`) ; le projet
    est l'`app` du lot. Sans base, sans projet ou registre illisible : False,
    le gel garde alors la qualification stricte (#10334), jamais un vert
    supposé."""
    from . import merge_queue, storage
    project = str(item.get("app") or "").strip()
    if db is None or not project or not target:
        return False
    key = "%s:%s" % (project, merge_queue._remote_branch(target))
    try:
        return key in set(storage.of(db).work.train_projects())
    except Exception:  # noqa: BLE001 - registre illisible : qualification stricte
        return False


def _train_layout(cfg, repo: str, base: str, slug: str) -> str:
    """#10891 : le répertoire de migrations que le train résoudra sur la
    cible, ou "" : la configuration (`layout_for`), sinon l'inférence sur
    l'arbre de la base de la cible, jamais sur le checkout du lot. Toute
    lecture impossible rend "" (le refus est gardé)."""
    from . import migrations
    try:
        declared = migrations.layout_for(slug, cfg) if slug else None
        found = declared or migrations.inferred_layout_at(repo, base, slug)
    except Exception:  # noqa: BLE001 - disposition illisible : refus gardé
        return ""
    return found.directory if found is not None else ""


def _signed_behind(repo: str, commit: str, layout, causes: list[dict]) -> set[str]:
    """#11864 : les migrations « behind » de `causes` dont une somme signée
    de l'owner lie les octets au commit gelé, par la règle même du train
    ([`train_migrations._signed_migrations`], #11840) ; toute lecture
    impossible rend l'ensemble vide (le refus est gardé)."""
    from . import staging_migrations, train_migrations
    paths = [path for cause in causes if cause.get("case") == "behind"
             for path in cause.get("paths") or ()]
    if not paths or layout is None:
        return set()
    target = train_migrations.Layout(directory=layout.directory, width=1)
    try:
        return set(train_migrations._signed_migrations(
            repo, commit, {path: path for path in paths}, target,
            staging_migrations.POLICY_PATH))
    except Exception:  # noqa: BLE001 - déclaration illisible : refus gardé
        return set()


def migration_gap(cfg, item: dict, repo: str, commit: str, *, db=None,
                  lot: int | None = None,
                  paths: list[str] | None = None,
                  tolerated: list[str] | None = None) -> str | None:
    """#10334 : la qualification `migration-gap` du train, au gel.

    Une migration ajoutée par le diff gelé depuis la cible doit prendre le
    premier numéro libre au-dessus de la tête : à ou sous la tête, elle ne
    serait jamais appliquée ; au-delà, elle laisse un trou que `migrate`
    signale sans l'appliquer (Nexlink #10313 : 832 sur develop à 829, refusé
    seulement à la composition du paquet, 1 h 30 plus tard). Rend le détail du
    refus, remède compris, ou None ; une lecture impossible lève [`Refused`],
    jamais un vert sans rien vérifier.

    `paths` sont les chemins du diff gelé ([`changed_paths`]) : sans migration
    numérotée dedans, aucun contrôle n'est nécessaire. None (diff inconnu)
    laisse le contrôle se faire. `db`/`lot` lisent les réservations actives
    des autres lots ([`_reserved_by_others`]) : un numéro réservé comble le
    trou qu'il occupe, sans quoi deux lots à migration se sérialiseraient au
    gel et le remède proposé (renuméroter) créerait une collision.

    #10891 : quand un train dessert la cible ([`train_renumbers`]), que le
    dépôt est celui du projet (pas un compagnon) et que la disposition des
    migrations que le train résout sur la cible ([`_train_layout`]) nomme le
    même répertoire, un trou est
    comblé par la renumérotation du train à la composition : son détail va
    dans `tolerated` (quand fourni) au lieu du refus."""
    from . import lot_class, migrations, packet_candidates
    if paths is not None and not any(
            _MIGRATION_FILE.match(os.path.basename(path)) for path in paths):
        return None
    target = lot_class.default_base(cfg, item, repo)
    if not target:
        return None
    base = lot_class._landing_ref(repo, target)
    slug = ""
    layout = None
    try:
        slug = migrations.origin_repo(repo) or ""
        if slug:
            layout = migrations.layout_for(slug, cfg)
    except Exception:  # noqa: BLE001 - une disposition illisible reste un doute
        layout = None
    if layout is None:
        try:
            layout = migrations.inferred_layout(repo, slug)
        except Exception:  # noqa: BLE001 - idem, le repli par le diff décide
            layout = None
    try:
        if layout is not None:
            added = {layout.directory: packet_candidates.added_migrations(
                repo, base, commit, layout.directory)}
            heads = {layout.directory: packet_candidates.target_migrations(
                repo, base, layout.directory)["numbers"]}
        else:
            added, heads = {}, {}
            for directory, mine in _added_numbered_migrations(
                    repo, base, commit).items():
                # B auditeur/cx2 (#10334) : `target` est la branche de la
                # cible (« develop ») ; la rebinder au dictionnaire des
                # migrations faisait lire un dict aux réservations
                # (`checks-incomplete` à tort) et au détail du refus.
                on_target = packet_candidates.target_migrations(repo, base, directory)
                heads[directory] = on_target["numbers"]
                # B cx2 (#10334) : un chemin déjà atterri sur la cible depuis
                # la base commune n'est pas une migration ajoutée ; le train
                # l'exclut de même dans `added_migrations`.
                landed = set(on_target.get("paths") or ())
                fresh = {number: [path for path in paths if path not in landed]
                         for number, paths in mine.items()}
                fresh = {number: paths for number, paths in fresh.items() if paths}
                if fresh:
                    added[directory] = fresh
    except packet_candidates.CandidateError as exc:
        raise Refused("checks-incomplete",
                      "migrations of %s cannot be read: %s" % (target, exc)) from exc
    try:
        stamped = migrations.numbering_at(repo, base) == migrations.TIMESTAMP
    except migrations.NumberingError as exc:
        raise Refused("checks-incomplete", str(exc)) from exc
    if stamped:
        # #11412 : the composition stamps every added migration; no number
        # to reserve nor gap to fill, only the stamp-shaped file name
        wrong = sorted(path for mine in added.values()
                       for number, paths in mine.items() for path in paths
                       if not migrations.is_stamp(number))
        if not wrong:
            return None
        return "\n".join(
            "migration %s: timestamp numbering on %s: name it "
            "<YYYYMMDDHHMMSS>_<name>.sql (the composition sets the final stamp), "
            "freeze again" % (path, target) for path in wrong)
    reserved: set[int] | None = None
    causes = []
    for directory in sorted(added):
        mine = added[directory]
        if not mine:
            continue
        head = max(heads[directory], default=0)
        missing = head + 1
        while missing in mine:
            missing += 1
        if any(number >= missing for number in mine) \
                and db is not None and lot is not None and slug:
            # Un trou peut être comblé par la réservation active d'un autre
            # lot ; le registre ne se lit que s'il y a un trou à combler.
            if reserved is None:
                reserved = _reserved_by_others(db, lot, slug, target)
            occupied = set(mine) | reserved
            missing = head + 1
            while missing in occupied:
                missing += 1
        causes.extend(packet_candidates.migration_gap_causes(
            head, missing, mine, target))
    # B mty-amh-impl-11 : le train ne renumérote que le répertoire de sa
    # disposition ; sans elle il saute `rewrite`. B mty-amh-impl-11 et
    # mty-amh-docs-01 (302567bce, ab2622af5) : la disposition lue plus haut
    # vient du checkout du lot, qui porte déjà ses migrations ; le train
    # (`train_assembly`, puis `train_migrations.layout`) la résout sur la
    # cible : configuration, sinon inférence sur son clone. Le gel rejoue
    # cette résolution sur la base de la cible ([`migrations.inferred_layout_at`],
    # même règle, ambiguïté comprise) ; seul le même répertoire, déjà peuplé
    # sur la cible, est toléré (une première migration se numérote à la main).
    # #11864 : un numéro à ou sous la tête (« behind ») est toléré aux mêmes
    # conditions, mais seulement quand chacune de ses migrations est liée par
    # une somme signée de l'owner : le train la renomme alors sans en récrire
    # un octet (#11840), et la renommer à la main ferait redemander la
    # signature (#276134, #275691). Sans somme signée, le refus reste dû :
    # l'auteur renumérote lui-même.
    signed = _signed_behind(repo, commit, layout, causes)

    def renumbered(cause: dict) -> bool:
        if cause.get("case") == "gap":
            return True
        paths = cause.get("paths") or ()
        return cause.get("case") == "behind" and bool(paths) \
            and all(path in signed for path in paths)

    if layout is not None and heads.get(layout.directory) \
            and any(renumbered(cause) for cause in causes) \
            and _train_layout(cfg, repo, base, slug) == layout.directory \
            and not lot_class.companion_repository(cfg, item, repo) \
            and train_renumbers(db, item, target):
        for cause in causes:
            if renumbered(cause) and tolerated is not None:
                tolerated.append(cause["detail"])
        causes = [cause for cause in causes if not renumbered(cause)]
    if not causes:
        return None
    return "\n".join(cause["detail"] for cause in causes)


def gate_paths(cfg, item: dict, repo: str, commit: str, *,
               canons=None, paths: list[str] | None = None) -> list[str] | None:
    """Les chemins du diff gelé (merge-base avec la cible..`commit`) que la
    politique range avec la porte de fusion (#3687), triés ; None quand la
    cible, le diff ou la politique ne se lisent pas : l'appelant n'affirme
    alors pas que la porte est hors du diff. `paths` évite de relire le diff
    quand l'appelant l'a déjà ([`changed_paths`])."""
    if paths is None:
        paths = changed_paths(cfg, item, repo, commit)
        if paths is None:
            return None
    if canons is None:
        canons = work.configured_canons(cfg)
    rules = gate_rules(canons, str(item.get("app") or "") or None)
    if not rules:
        return None
    return sorted(path for path in paths
                  if any(rx.match(path) for rule in rules for rx in rule.regexes))


def protocol_recognized(output: str) -> bool:
    """#10687 : la sortie porte-t-elle la marque du protocole qui donne au
    rc [`INCONCLUSIVE_RC`] le sens non concluant ? Sans elle, un code non nul
    reste rouge par le contenu (contrat préexistant, script antérieur)."""
    return PROTOCOL_MARKER in str(output or "").splitlines()


def run(repo: str, commit: str, *, timeout: float = TIMEOUT,
        gate: list[str] | None = None,
        paths: list[str] | None = None,
        renames: list[list[str]] | None = None) -> dict:
    """Passe le script de `commit` sur son arbre construit.

    `gate` : les chemins de la porte de fusion touchés ([`gate_paths`]),
    transmis au script dans [`GATE_ENV`] ; None ne transmet rien (doute).
    `paths` : tous les chemins du diff gelé, transmis dans [`PATHS_ENV`] pour
    l'avertissement d'herméticité (#5427) ; None ne transmet rien.
    `renames` : les renommages du diff gelé ([`renamed_paths`]), transmis dans
    [`RENAMES_ENV`] pour la garde de classe des fichiers déplacés (#7777) ;
    None ne transmet rien (garde inactive : lancement hors du gel).
    Rend `{"result": "none"}` sans script, `{"result": "green", "seconds",
    "output"}` s'il sort à 0, `{"result": "inconclusive", ...}` s'il est coupé
    par son délai ou sort en [`INCONCLUSIVE_RC`] avec [`PROTOCOL_MARKER`]
    (non concluant, canon §3) ; lève [`Refused`] sur un rouge (y compris rc 3
    sans la marque) ou une lecture impossible."""
    if not declared(repo, commit):
        return {"result": "none"}
    env = dict(os.environ)
    env.pop(GATE_ENV, None)
    env.pop(PATHS_ENV, None)
    env.pop(RENAMES_ENV, None)
    if gate is not None:
        env[GATE_ENV] = json.dumps(list(gate))
    if paths is not None:
        env[PATHS_ENV] = json.dumps(list(paths))
    if renames is not None:
        env[RENAMES_ENV] = json.dumps([list(pair) for pair in renames])
    from . import ci_parts
    #: #11072 : arbre temporaire sous le TMPDIR courant ou l'état ameesh,
    #: jamais dans le /tmp partagé ; le script et ses enfants reçoivent un
    #: TMPDIR sûr quand l'appelant n'en a pas.
    try:
        parent = _tmp_parent()
    except RuntimeError as exc:
        raise Refused("tmpdir-unavailable", str(exc)) from exc
    with tempfile.TemporaryDirectory(prefix="ameesh-freeze-checks-",
                                     dir=parent) as work:
        tree = os.path.join(work, "tree")
        if not _safe_tmpdir(env.get("TMPDIR")):
            child_tmp = os.path.join(work, "tmp")
            os.makedirs(child_tmp, mode=0o700)
            env["TMPDIR"] = child_tmp
        try:
            ci_parts.extract(repo, commit, tree)
        except ci_parts.PartsError as exc:
            raise Refused("tree-unreadable", str(exc)) from exc
        start = time.monotonic()
        try:
            proc = subprocess.Popen([sys.executable, SCRIPT], cwd=tree, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            raise Refused("checks-incomplete", "%s does not start: %s" % (SCRIPT, exc)) from exc
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            try:
                out, _ = proc.communicate(timeout=REAP_TIMEOUT)
            except subprocess.TimeoutExpired:
                # un petit-fils échappé du groupe tient encore le tube
                out = b""
            seconds = time.monotonic() - start
            output = out.decode("utf-8", "replace")
            return {
                "result": "inconclusive",
                "seconds": seconds,
                "output": output,
                "why": "%s of %s did not finish in %g s" % (
                    SCRIPT, commit[:12], timeout),
            }
        seconds = time.monotonic() - start
    output = out.decode("utf-8", "replace")
    if proc.returncode == INCONCLUSIVE_RC and protocol_recognized(output):
        return {"result": "inconclusive", "seconds": seconds, "output": output}
    if proc.returncode != 0:
        raise Refused("checks-red", "%s of %s exited %d:\n%s" % (
            SCRIPT, commit[:12], proc.returncode, _tail(output)))
    return {"result": "green", "seconds": seconds, "output": output}


def _non_conclusive_note(note: str, reason: str) -> str:
    """La note du jalon, complétée du motif d'un contrôle non concluant (#10687)."""
    mark = "static checks non-conclusive: %s" % " ".join(reason.split())
    return "%s — %s" % (note.strip(), mark) if note.strip() else mark


def _inconclusive_reason(result: dict) -> str:
    """Le motif lisible d'un résultat non concluant (délai dépassé, §3)."""
    why = str(result.get("why") or "").strip()
    if why:
        return why
    for line in str(result.get("output") or "").splitlines():
        if line.startswith("non concluant :"):
            return line.strip()
    return "délai dépassé"


def before_freeze(cfg, db, lot: int, sha: str, *, repo: str | None = None,
                  skip: str | None = None, note: str = "",
                  deadline: Deadline | None = None, say=print,
                  warn=None) -> str:
    """Le garde du gel en CLI : passe les contrôles ou lève [`Refused`].

    Rend la note du jalon, complétée de la raison quand `skip` passe outre ou
    quand un contrôle est non concluant (délai dépassé, canon §3 : ne retient
    ni gel ni paquet, #10687).
    `say` reçoit le compte rendu, `warn` (stderr par défaut) ce qui n'a pas
    été contrôlé.

    Avec `deadline` (#4073), l'échéance du geste de gel entier, les contrôles
    ne prennent que le temps qui reste : une échéance épuisée est journalisée
    non concluante (canon §3), sans refuser le gel ; la qualification
    déterministe `migration-gap` (#10334) passe quand même avant ce retour."""
    if warn is None:
        def warn(text):
            print(text, file=sys.stderr)
    item = work.get(db, lot)
    if item is None:
        raise work.WorkError("lot %s not found" % lot)
    if skip is not None:
        reason = skip.strip()
        if not reason:
            raise work.WorkError('--no-static-checks needs a reason: --no-static-checks "<why>"')
        warn("static checks skipped: %s" % reason)
        mark = "static checks skipped: %s" % reason
        return "%s — %s" % (note.strip(), mark) if note.strip() else mark
    sha = (sha or "").strip()
    if not sha:
        warn("static checks not run: no --sha to check")
        return note
    from . import lot_class
    where, commit = resolve(sha, repo=repo, project_repo=lot_class.repository(cfg, item))
    if commit is None:
        warn("static checks not run: %s is a commit neither of the current directory nor "
             "of the lot's project repository (freeze from the lot's worktree, or --repo)"
             % sha[:12])
        return note
    paths = changed_paths(cfg, item, where, commit)
    # #10334 : la qualification migration-gap du train, avant la relecture et
    # la CI du paquet ; le remède est dans le détail. Déterministe et sans
    # script : un budget de gel épuisé ne la saute pas (B claude #10687).
    tolerated: list[str] = []
    gap = migration_gap(cfg, item, where, commit, db=db, lot=lot, paths=paths,
                        tolerated=tolerated)
    if gap:
        raise Refused("migration-gap", gap)
    if tolerated:
        # #10891 : le train renumérote à la composition ; trou noté, pas refusé.
        mark = ("migration gap left to the train renumbering (#10891): %s"
                % "; ".join(tolerated))
        warn(mark)
        note = "%s — %s" % (note.strip(), mark) if note.strip() else mark
    # #10687 : un budget épuisé ne saute que le script (et ses entrées) ; les
    # gardes déterministes ci-dessus ont déjà qualifié le diff.
    if deadline is not None and deadline.expired():
        reason = "freeze budget exhausted before the static checks"
        say("static checks: non-conclusive — %s (canon §3)" % reason)
        return _non_conclusive_note(note, reason)
    gate = gate_paths(cfg, item, where, commit, paths=paths)
    timeout = TIMEOUT if deadline is None else deadline.timeout(TIMEOUT)
    if timeout <= 0.0:
        reason = ("freeze budget exhausted before the static checks of %s"
                  % commit[:12])
        say("static checks: non-conclusive — %s (canon §3)" % reason)
        return _non_conclusive_note(note, reason)
    renames = renamed_paths(cfg, item, where, commit)
    if renames is None:
        # #7777 : sans la liste des déplacements, le gel ne peut pas prouver
        # que la classe d'un chemin sensible a suivi son nouveau chemin.
        raise Refused("checks-incomplete",
                      "renames of the frozen diff %s..%s could not be read"
                      % (str(item.get("branch_target") or "target"), commit[:12]))
    result = run(where, commit, gate=gate, timeout=timeout, paths=paths,
                 renames=renames)
    if result["result"] == "none":
        say("static checks: none declared at %s (%s)" % (commit[:12], SCRIPT))
    elif result["result"] == "inconclusive":
        # #10687 : un délai dépassé est non concluant (§3), il ne retient ni
        # le gel ni le paquet ; la trace reste dans la note du jalon.
        reason = _inconclusive_reason(result)
        say("static checks: non-conclusive at %s in %.0f s — %s (canon §3)"
            % (commit[:12], result["seconds"], reason))
        for line in str(result.get("output") or "").rstrip().splitlines():
            say("  " + line)
        return _non_conclusive_note(note, reason)
    else:
        say("static checks: green at %s in %.0f s" % (commit[:12], result["seconds"]))
        for line in result["output"].rstrip().splitlines():
            say("  " + line)
    return note
