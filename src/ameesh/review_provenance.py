# SPDX-License-Identifier: AGPL-3.0-only
"""#1465 — le fournisseur exact d'origine d'un commit et d'un jalon.

Contrat importable pour le lecteur du train (#1467/#2681,
`review_authors` et `merge_queue.review_gate`). Pour chaque sujet, il rend un reçu aux champs de
`train_review.Receipt` — `subject`, `commit`, `actor`, `session`, `turn`,
`harness`, `record`, `milestone` — ou `None` quand la source manque.

    from ameesh import review_provenance as prov
    recu = prov.receipt_for_commit(db, sha)          # ou None (inconnu)
    recu = prov.receipt_for_milestone(db, jalon_id)  # ou None (inconnu)

Ce que le fournisseur ne fait JAMAIS :

* deviner un tour par proximité temporelle (`turn_costs.recorded_at` voisin),
  par le harnais déclaré au registre, ou par le nom d'auteur Git : ce ne sont
  pas des liens, mesh-design 15/10 03:53 ;
* compléter une preuve partielle : une ligne `provenance_receipts` sans son
  fait (`work_item_milestones`) est une origine inconnue ;
* réécrire une preuve : la première écriture fait foi, une divergence d'identité
  est une erreur (`ProvenanceError`), pas un remplacement silencieux.

La preuve est écrite à l'instant du fait (migration 0445) : le commit par
`ameesh provenance record --commit` (hook post-commit), le jalon dans la même
transaction que `work_item_milestones`. Le `turn` est l'identifiant du tour
managé (`AMEESH_TURN_ID`), la `session` celle du registre vivant de l'acteur,
et le `harness` celui du tour (`AMEESH_HARNESS`), recontrôlé contre le registre.

Une session de gouvernance **hors tour** (le bureau, canon §10) n'a ni bail ni
`AMEESH_TURN_ID` ; elle est liée à son agent par `ameesh mail bind` (L41,
décision 0030). Sa liaison est une preuve aussi forte qu'un tour tant qu'elle
porte un PID — le processus est alors vérifié comme descendant du harnais lié
(L46/L63) — et que l'agent est `externe` au registre, sans bail vivant, sous le
même harnais que la liaison (ou, #7004, avec le harnais de la liaison dans
l'ensemble `harnesses` que le canon lui déclare ; le reçu porte alors le harnais
de la liaison, jamais celui du registre). Le reçu porte `turn = "session:<id>"` : un
tour synthétique qui dit l'origine sans la confondre avec un tour managé. La
paire de hooks Git installée, les commandes `ameesh provenance
intent|created|record` et le commit mécanique de `resolutions.finish_resolution`
suivent ce chemin : un commit de résolution créé dans une session liée a un
reçu exact, et le gel en lit la famille. Sans liaison vérifiable, rien n'est
écrit : le commit reste « origine inconnue », jamais deviné.

Une session de gouvernance peut aussi tourner sur un hôte **sans ameesh** (le
bureau sur `bureau-goal`), d'où elle appelle ameesh par ssh : aucun PID local
n'y est vérifiable, et la liaison de session ne peut pas la couvrir (#4485).
Hors tour, une clé `owner` (le propriétaire, ou son délégataire du §10) peut
alors **signer une attestation du commit** : SHA complet, acteur, session,
harnais, hôte et lot. `record --signed` vérifie la signature, la consomme et
écrit le reçu (`turn = "signed:<approbation>"`). Ce n'est pas une preuve
d'ascendance : c'est une attestation d'autorité, et le garde reste le même —
pas de signature valide, pas de reçu. L'acteur doit être `externe` au registre,
sans bail vivant ; le harnais est celui de la SESSION (#5756) : une liaison de
session le fixe avec l'agent, sinon il doit être un harnais déjà connu de
l'acteur (registre courant ou liaison passée). Le harnais courant du registre,
s'il diverge, est gardé dans le meta de l'approbation (`registry_harness`) :
à la signature, ou à sa consommation quand elle a été pré-signée (#5759).

Un commit n'est enregistrable que s'il a été **créé dans ce tour** : le hook
`pre-commit` écrit avant le commit une attestation (identité du tour, HEAD et
arbre de départ, aléa), puis le hook `post-commit` écrit le **fait de création**
de l'objet né (`sha`, arbre, parents), repris de la dernière entrée de reflog de
HEAD — qui n'est un `git commit` que si l'objet vient de naître. `record_commit`
exige les deux, liés par le même aléa, et les consomme. Un objet seulement
restauré par `reset` ou `checkout`, même committé par le même agent, ne produit
pas de fait de création : son origine reste inconnue (écarts cx3, 15/10 04:37,
puis B1 cx2/Codex, 15/10 12:12).

#6873 — deux bornes de plus sur la voie signée, après l'incident du 11/11 :

* **pas d'auto-attestation** : le détenteur de la clé qui signe
  (`approver`, l'option `--as`) doit être un humain, jamais un agent ; il ne
  peut pas être l'acteur attesté ni détenir une copie enregistrée de sa clé.
  Un agent qui détient une copie de la clé owner — même sous un autre nom —
  rend la signature ambiguë : elle est refusée tant que la copie n'est pas
  retirée ou remplacée par une clé distincte (décision owner #164261 a : seule
  une signature faite par l'owner lui-même vaut provenance). Le texte signé ne
  change pas (version 1) ; la limite est réelle et dite : une copie privée
  utilisée sous le nom de l'owner ne se distingue pas d'une signature de
  l'owner, c'est une déclaration de bonne foi. La séparation cryptographique
  demande une clé distincte pour le bureau, geste de l'owner ;
* **une révocation définitive**, réservée à un correcteur ou à l'owner :
  `ameesh provenance revoke --commit <sha> --reason ...` vérifie l'autorité
  (`work.corrector` : orchestrateur, agent de conception ou auditeur déclaré ;
  un humain dit `--actor human:<id>` à son terminal) avant d'écrire un fait
  daté, motivé et attribué (migration 0566), sans réécrire la preuve. Un agent
  lié sans ce rôle est refusé. `receipt_for_commit` rend alors `None`, la porte
  lit « auteur inconnu » et refuse ; `record_commit` / `record_signed_commit`
  refusent de ressusciter le reçu. La lecture brute de `provenance show` garde
  la ligne et affiche sa révocation pour l'audit.

#7741 — une session peut avoir été liée à plusieurs agents dans sa vie (la
session Codex du poste : bureau #32–50 révoquées, puis veille #54 active). La
voie signée ne refuse plus toute la session dès qu'une ligne historique nomme
un autre agent : elle retient la liaison qui **couvrait la date de committer**
du commit, et exige que l'acteur signé soit celui de cet intervalle. Un commit
fait sous veille ne s'atteste pas sous bureau, et réciproquement ; un commit
hors de tout intervalle, une session liée après le commit ou sur un autre hôte
sont refusés. Le garde #7725 reste entier pour les reçus de session (une
liaison à `veille` n'y donne aucune identité) ; ici, c'est la signature owner
qui fait autorité, et elle peut nommer l'agent historique réel sans réactiver
la liaison ni réétiqueter le commit. Le committer d'un autre agent enregistré
reste refusé, et la liaison retenue est écrite dans le meta de l'approbation
(`binding`), hors du texte signé version 1.

La dérogation « hôte sans ameesh » de #4485 est retirée (B/P1 de la revue
#43307) : une session sans aucune liaison est refusée, car l'absence de lignes
pour un nom d'hôte déclaré ne prouve pas qu'un hôte est sans ameesh et une
session et un hôte inventés contourneraient les liaisons réelles du commit.
L'owner qui doit attester un commit d'un hôte sans ameesh y installe la CLI et
lie la session, ou recrée le commit après une liaison régulière.

#8170 — un commit **antérieur à toute liaison de session de son hôte** (les
huit commits de juillet de manaty-its, #8095) n'a aucune liaison à citer : la
voie `record --signed --historic` est une attestation d'autorité distincte,
signée par la clé owner en personne, qui porte le SHA complet, l'auteur
déclaré (`human:<id>`, ou un agent du registre et son harnais), l'hôte et le
lot, et écrit `turn = "signed-historic:<approbation>"`. La date de committer
doit précéder la première liaison connue de l'hôte ; la session déclarée n'a
aucune liaison ; la première écriture fait foi et la signature se consomme une
fois. La famille lue par la porte est celle attestée ; un auteur humain
n'exclut aucune famille.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess

from . import storage
from .storage.postgres.provenance import Provenance as _DevProvenance

#: un identifiant de commit complet : SHA-1 (40) ou SHA-256 (64)
FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
#: une abréviation Git citée par un jalon (au moins 7 caractères)
ABBREV = re.compile(r"[0-9a-f]{7,64}")

#: préfixe du `turn` d'un reçu écrit par une session liée hors tour : le reçu
#: dit ainsi qu'il ne vient pas d'un tour managé (`AMEESH_TURN_ID`).
SESSION_TURN_PREFIX = "session:"

#: #4485 : préfixe du `turn` d'un reçu écrit hors tour sur une attestation
#: signée par une clé `owner` — l'approbation consommée le suit.
SIGNED_TURN_PREFIX = "signed:"
#: action et type d'artefact de l'approbation qui porte l'attestation signée.
SIGNED_ACTION = "provenance"
SIGNED_KIND = "commit"
#: version du texte canonique signé ; la changer invalide les anciennes preuves.
SIGNED_VERSION = 1
#: #8170 : reçu d'un commit antérieur aux liaisons de session de son hôte,
#: attesté par la clé owner en personne — l'approbation consommée le suit.
HISTORIC_TURN_PREFIX = "signed-historic:"
HISTORIC_KIND = "commit-historic"
HISTORIC_VERSION = 1
#: le harnais d'un auteur humain : aucune famille d'agent (`family_of` → "").
HUMAN_HARNESS = "human"
HUMAN_ACTOR_PREFIX = "human:"
#: le libellé de session d'une attestation historique qui n'en déclare pas.
UNBOUND_SESSION = "unbound"
#: un nom d'hôte dans l'attestation : simple et borné (jamais une option).
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")

#: #7719 : variables par lesquelles une session native liée dit son identité
#: à ses outils. Les harnais passent l'identifiant de session à leurs hooks
#: (JSON `session_id`) ; quand ils le posent aussi dans l'environnement des
#: commandes, les hooks Git le lisent sans dépendre de l'ascendance du
#: processus — c'est le cas d'une session Codex native, dont les outils ne
#: descendent pas du processus lié. `AMEESH_SESSION_ID` est la forme
#: explicite ; le harnais vient alors d'`AMEESH_HARNESS`.
SESSION_ENV = (
    ("AMEESH_SESSION_ID", ""),
    ("CODEX_SESSION_ID", "codex"),
    ("CLAUDE_SESSION_ID", "claude"),
    ("DSH_SESSION_ID", "deepseek"),
)


class ProvenanceError(Exception):
    """Preuve incohérente ou identité d'écriture incomplète : on refuse."""


def full_sha(value) -> str:
    """Le commit complet, en minuscules ; refuse tout le reste."""
    text = str(value or "").strip().lower()
    if not FULL_SHA.fullmatch(text):
        raise ProvenanceError("full commit id expected, got %r" % (value,))
    return text


def subject_of_commit(value) -> str:
    return "commit:" + full_sha(value)


def subject_of_milestone(milestone_id) -> str:
    try:
        number = int(milestone_id)
    except (TypeError, ValueError) as exc:
        raise ProvenanceError("milestone id expected, got %r" % (milestone_id,)) from exc
    if number <= 0:
        raise ProvenanceError("milestone id expected, got %r" % (milestone_id,))
    return "milestone:%d" % number


def _at_text(stamp) -> str:
    """Un instant epoch en UTC lisible, pour une trace de révocation."""
    import datetime
    try:
        value = float(stamp)
    except (TypeError, ValueError):
        return "?"
    return datetime.datetime.fromtimestamp(
        value, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _revoked_error(subject: str, revoked) -> ProvenanceError:
    """Le refus nommé d'une preuve révoquée (#6873)."""
    return ProvenanceError(
        "%s: receipt revoked by %s on %s: %s"
        % (subject, revoked.get("actor") or "?",
           _at_text(revoked.get("at_ts")), revoked.get("reason") or "?"))


def _session_receipt_binding(db, row) -> dict | None:
    """#7719 : la liaison qui porte un reçu de session, ou None.

    Un reçu `turn = "session:<id>"` ne vaut que s'il nomme une session
    réellement liée à cet acteur et à ce harnais (toute liaison, révoquée
    comprise : la révocation d'une liaison ne réécrit pas une preuve passée).
    Un reçu de session forgé, ou rattaché à la liaison d'un autre agent, est
    une preuve incohérente : la porte le refuse au lieu de le lire.

    #7725 : l'identité d'ÉMISSION de la veille (`veille`) n'a pas de boîte
    lue ; une liaison à elle ne donne plus d'identité, et l'écriture d'un reçu
    le refuse désormais. Un reçu `session:` qui la nomme n'est donc pas une
    preuve : le lire laisserait la porte créditer une identité que le mesh
    n'accepte plus."""
    from . import session_bindings
    session = str(row.get("session") or "").strip()
    actor = str(row.get("actor") or "").strip()
    harness = str(row.get("harness") or "").strip().lower()
    if not session or not actor or not harness:
        return None
    try:
        rows = session_bindings.listing(db, include_revoked=True)
    except Exception as exc:  # noqa: BLE001 - une lecture impossible refuse
        raise ProvenanceError(
            "%s: cannot read the session binding of a session receipt (%s)"
            % (row.get("subject") or "?", " ".join(str(exc).split())[:120])) from exc
    for bound in rows or ():
        if (str(bound.get("session_id") or "").strip() == session
                and str(bound.get("harness") or "").strip().lower() == harness
                and _same_agent_identity(db, bound.get("agent"), actor)):
            refusal = session_bindings.no_read_mailbox_refusal(
                str(bound.get("agent") or ""))
            if refusal:
                raise ProvenanceError(
                    "%s: session receipt names %s, an identity without a read "
                    "mailbox (#7725): not a proof (%s)"
                    % (row.get("subject") or "?", actor, refusal))
            return bound
    return None


def _receipt(row, *, commit: str, milestone) -> dict:
    """Le reçu aux champs de `train_review.Receipt`."""
    return {
        "subject": row["subject"],
        "commit": commit,
        "actor": row["actor"],
        "session": row["session"],
        "turn": row["turn"],
        "harness": row["harness"],
        # la ligne elle-même est le reçu exact, jamais une note libre ;
        # #7650 : l'étiquette de la table `dev` est rendue par son module.
        "record": _DevProvenance.record_label(row["subject"]),
        "milestone": milestone,
    }


def receipt_for_commit(db, sha) -> dict | None:
    """Le reçu exact du commit `sha`, ou None si son origine est inconnue.

    `sha` doit être complet : le train qualifie des commits complets, et une
    abréviation ne désigne un commit qu'en présence du dépôt — le fournisseur
    ne l'a pas.

    #6873 : une preuve révoquée n'est plus une preuve. La ligne reste en base
    (audit, `provenance show`), mais le fournisseur rend `None` : la porte lit
    un auteur inconnu et refuse. `revocation_for_commit` donne le fait de
    révocation quand l'appelant doit le nommer."""
    subject = subject_of_commit(sha)
    ops = storage.of(db).provenance
    if ops.revocation(subject) is not None:
        return None
    row = ops.get(subject)
    if row is None:
        return None
    if row["sha"] != subject[len("commit:"):]:
        # Une ligne existe pour ce sujet mais enregistre un AUTRE commit :
        # ce n'est pas une absence (unknown), c'est une preuve corrompue.
        raise ProvenanceError(
            "%s: proof records commit %s, not the subject" % (subject, row["sha"]))
    if str(row["turn"] or "").startswith(SESSION_TURN_PREFIX) \
            and _session_receipt_binding(db, row) is None:
        raise ProvenanceError(
            "%s: session receipt names %s/%s, which no binding links"
            % (subject, row["actor"], row["session"]))
    return _receipt(row, commit=row["sha"], milestone=None)


def revocation_for_commit(db, sha) -> dict | None:
    """La révocation du reçu de `sha` (#6873), ou None.

    Lecture séparée de `receipt_for_commit` : la porte n'en a pas besoin (un
    reçu révoqué est déjà une origine inconnue) ; l'audit et `provenance show`
    y lisent l'acteur, la date et la raison du retrait."""
    return storage.of(db).provenance.revocation(subject_of_commit(sha))


def receipt_for_milestone(db, milestone_id) -> dict | None:
    """Le reçu exact du jalon, ou None si son origine est inconnue.

    Le reçu recopie les faits du jalon (`id`, `actor`, `at_ts`, `sha`,
    `verdict`) et porte le commit COMPLET que le `sha` déclaré résout. Une
    incohérence entre la preuve et le fait — acteur différent, abréviation qui
    ne résout pas le commit enregistré — est refusée, pas rabotée."""
    subject = subject_of_milestone(milestone_id)
    row = storage.of(db).provenance.milestone(subject)
    if row is None:
        return None
    # #4299: after a rename the milestone names the new primary and the
    # immutable receipt the old spelling, now an alias of the same identity.
    if (str(row["mark_actor"]).strip().casefold() != str(row["actor"]).strip().casefold()
            and not row.get("same_identity")):
        raise ProvenanceError(
            "%s: proof actor %r differs from the milestone actor %r"
            % (subject, row["actor"], row["mark_actor"]))
    mark_sha = str(row["mark_sha"] or "").strip().lower()
    if mark_sha:
        if not ABBREV.fullmatch(mark_sha) or not row["sha"].startswith(mark_sha):
            raise ProvenanceError(
                "%s: declared sha %r does not resolve the recorded commit %s"
                % (subject, row["mark_sha"], row["sha"]))
    if str(row["turn"] or "").startswith(SESSION_TURN_PREFIX) \
            and _session_receipt_binding(db, row) is None:
        raise ProvenanceError(
            "%s: session receipt names %s/%s, which no binding links"
            % (subject, row["actor"], row["session"]))
    return _receipt(row, commit=row["sha"], milestone={
        "id": row["milestone_id"],
        "actor": row["mark_actor"],
        "at_ts": row["mark_at_ts"],
        "sha": row["mark_sha"],
        "verdict": row["verdict"],
    })


def _binding_hint(db, cfg, actor: str) -> str:
    """La voie à suivre quand une liaison existe mais ne prouve pas le processus.

    `by_ancestry` ignore une liaison sans PID : sans elle, le refus générique
    ne dirait pas qu'un `--pid` manque. On nomme les liaisons actives de cet
    hôte (celles de l'acteur quand il est connu), jamais leur session."""
    try:
        rows = storage.of(db).session_bindings.listing(
            host=cfg.host, agent=actor or None)
    except Exception:  # noqa: BLE001 - indice seulement, jamais une erreur
        return ""
    without = [row for row in rows or () if not row.get("pid")]
    if not without:
        return ""
    names = ", ".join(sorted({str(row.get("agent") or "?") for row in without})[:3])
    return ("; %d active binding(s) on this host carry no pid (%s): "
            "rebind with --pid" % (len(without), names))


def _declared_harnesses(reg: dict, name: str):
    """#7004 : l'ensemble fermé des harnais admis d'un agent, ou None.

    None : le registre n'en déclare aucun (`harnesses` NULL, ou colonne 0573
    pas encore posée) — seul `harness` vaut, comme avant. Sinon un tuple non
    vide de harnais connus (`session_bindings.HARNESSES`) ; un ensemble vide,
    illisible ou portant un harnais inconnu est refusé, jamais élargi."""
    from . import session_bindings
    raw = reg.get("harnesses")
    if raw is None:
        return None
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ProvenanceError(
            "agent %s declares an unreadable harness set (%r): refused"
            % (name, raw))
    allowed = tuple(dict.fromkeys(
        str(item or "").strip().lower() for item in raw))
    if not allowed:
        raise ProvenanceError(
            "agent %s declares an empty harness set: refused" % name)
    unknown = [item for item in allowed if item not in session_bindings.HARNESSES]
    if unknown:
        raise ProvenanceError(
            "agent %s declares unknown harness(es) %s (%s): refused"
            % (name, ", ".join(repr(item) for item in unknown),
               "|".join(session_bindings.HARNESSES)))
    return allowed


def session_from_env(environ=None) -> tuple[str, str]:
    """#7719 : `(harnais, session)` déclarés par l'environnement, ou ("", "").

    Une session native (Codex du poste, par exemple) ne descend pas forcément
    du processus lié : son outil Git n'est pas un descendant du harnais, et
    `by_ancestry` ne la retrouve pas. Le harnais, lui, connaît son identifiant
    de session et le passe à ses hooks ; quand il le pose aussi dans
    l'environnement des commandes, les hooks Git peuvent le lire. Les variables
    connues sont réunies, jamais devinées : deux valeurs différentes (ou un
    harnais inconnu) sont ambiguës et refusées. `AMEESH_SESSION_ID` est la
    forme explicite, avec `AMEESH_HARNESS`."""
    from . import session_bindings
    env = os.environ if environ is None else environ
    explicit_harness = str(env.get("AMEESH_HARNESS") or "").strip().lower()
    found = set()
    for name, harness in SESSION_ENV:
        value = str(env.get(name) or "").strip()
        if value:
            found.add((harness or explicit_harness, value))
    if not found:
        return "", ""
    if len(found) > 1:
        raise ProvenanceError(
            "ambiguous session identity in the environment: %s"
            % ", ".join("%s:%s" % pair for pair in sorted(found)))
    harness, session = next(iter(found))
    if not harness:
        raise ProvenanceError(
            "AMEESH_SESSION_ID is set without AMEESH_HARNESS: the harness of the "
            "session is unknown")
    if harness not in session_bindings.HARNESSES:
        raise ProvenanceError(
            "invalid harness %r in the session identity (%s)"
            % (harness, "|".join(session_bindings.HARNESSES)))
    if not session_bindings.SESSION_RE.match(session):
        raise ProvenanceError("invalid session id: %r" % (session,))
    return harness, session


def active_binding(db, cfg, *, session: str, harness: str = "",
                   required: bool = True) -> dict | None:
    """#7719 : la liaison ACTIVE de cette session sur cet hôte, ou un refus.

    `harness` est facultatif : sans lui, une session liée sous un seul harnais
    se résout ; deux harnais pour le même identifiant sont une ambiguïté, pas
    un choix. La liaison est lue par (hôte, harnais, session) — la clé que
    `ameesh mail bind` a écrite — jamais par un nom d'agent ou un dossier.

    `required=False` rend None au lieu de refuser une absence : la voie
    ambiante (variable d'environnement du harnais) retombe alors sur
    l'ascendance ; un identifiant explicite (`--session`) reste exigeant."""
    from . import session_bindings
    session = str(session or "").strip()
    harness = str(harness or "").strip().lower()
    if not session or not session_bindings.SESSION_RE.match(session):
        raise ProvenanceError("invalid session id: %r" % (session,))
    if harness and harness not in session_bindings.HARNESSES:
        raise ProvenanceError(
            "invalid harness: %r (%s)"
            % (harness, "|".join(session_bindings.HARNESSES)))
    rows = [
        row for row in session_bindings.listing(db, host=cfg.host)
        if str(row.get("session_id") or "").strip() == session
        and (not harness or str(row.get("harness") or "").strip().lower() == harness)
    ]
    if not rows:
        if not required:
            return None
        raise ProvenanceError(
            "no active session binding for session %s%s on %s (ameesh mail bind)"
            % (session, (" (%s)" % harness) if harness else "", cfg.host))
    if len(rows) > 1:
        raise ProvenanceError(
            "session %s is bound under %d harnesses on %s (%s): name the harness"
            % (session, len(rows), cfg.host,
               ", ".join(sorted(str(row.get("harness") or "?") for row in rows))))
    return rows[0]


def _binding_intervals(db, row) -> list[tuple[float, float | None]]:
    """#7719 : les intervalles où CETTE session était liée à CET agent.

    Un reçu de session ne vaut que pour un commit fait **pendant** un de ces
    intervalles : `created_ts <= t < revoked_ts`, ou `t >= created_ts` pour la
    liaison active. Les liaisons révoquées comptent — le commit était couvert
    quand il a été fait —, mais l'intervalle d'un AUTRE agent ne compte pas :
    une session reliée à X, puis à Y, puis de nouveau à X ne réclame pas sous
    X un commit de l'époque Y (B1 des deux relecteurs du gel 43280). Un commit
    fait sous `veille` (liaison défectueuse, #7725) n'est couvert par aucune
    liaison à l'agent : il relève de l'attestation owner, pas d'une réparation.

    Une base illisible rend une liste vide : la garde refuse, jamais muette."""
    from . import session_bindings
    host = str(row.get("host") or "")
    session = str(row.get("session_id") or "").strip()
    harness = str(row.get("harness") or "").strip().lower()
    agent = str(row.get("agent") or "").strip()
    if not (host and session and harness and agent):
        return []
    try:
        rows = session_bindings.listing(db, host=host, include_revoked=True)
    except Exception:  # noqa: BLE001 - une lecture impossible ne prouve rien
        return []
    intervals = []
    for bound in rows or ():
        if not (str(bound.get("session_id") or "").strip() == session
                and str(bound.get("harness") or "").strip().lower() == harness
                and str(bound.get("agent") or "").strip() == agent):
            continue
        start = float(bound.get("created_ts") or 0.0)
        if not start:
            continue
        end = bound.get("revoked_ts")
        intervals.append((start, float(end) if end is not None else None))
    return sorted(intervals, key=lambda pair: pair[0])


def _binding_covers(intervals, ts: float) -> bool:
    """#7719 : `ts` tombe-t-il dans un intervalle de liaison à l'agent ?

    Tolérance d'une seconde aux deux bornes (horloges de la base et du dépôt),
    la même que la borne historique."""
    for start, end in intervals or ():
        if ts + 1.0 < start:
            continue
        if end is not None and ts >= end + 1.0:
            continue
        return True
    return False


def _binding_identity(db, row, *, cfg, actor: str = "", require_pid: bool = False,
                      families=None) -> dict:
    """#7719 : l'identité prouvée par une ligne `session_bindings`, ou un refus.

    Une liaison dit (agent, harnais, hôte, session). Elle ne prouve une
    famille que si l'agent est `externe` au registre, sans bail vivant, et si
    le harnais de la liaison est celui que le registre (ou l'ensemble
    `harnesses:` du canon, #7004) lui connaît. Le `turn` rendu est synthétique
    (`session:<id>`), jamais un tour managé.

    `require_pid` : la voie par ascendance exige le PID (L46/L63). La voie
    explicite (#7719, session native) ne l'exige pas : la liaison d'une
    session native est une déclaration humaine, sans processus vérifiable.

    #7725 : une liaison à l'identité d'ÉMISSION de la veille ne donne plus
    d'identité. Ce chemin d'écriture le refusa déjà à la création ; il le
    refuse aussi pour une liaison active antérieure, sinon `provenance record
    --session` contournerait le refus d'`identity._session_binding`."""
    from . import registry
    from . import session_bindings
    name = str(row.get("agent") or "").strip()
    session = str(row.get("session_id") or "").strip()
    harness = str(row.get("harness") or "").strip().lower()
    host = str(row.get("host") or "").strip()
    if not name or not session or not harness:
        raise ProvenanceError(
            "session binding is incomplete (agent, session and harness are required)")
    if host != str(cfg.host):
        raise ProvenanceError(
            "session %s %s is bound on %r, not on %r: a receipt names the host "
            "of its binding" % (harness, session, host, cfg.host))
    if actor and str(actor).strip() != name:
        raise ProvenanceError(
            "actor %r is not the agent of this bound session (%r)"
            % (actor, name))
    if harness not in session_bindings.HARNESSES:
        raise ProvenanceError(
            "invalid harness: %r (%s)"
            % (harness, "|".join(session_bindings.HARNESSES)))
    if not session_bindings.SESSION_RE.match(session):
        raise ProvenanceError("invalid session id: %r" % (session,))
    # #7725 : le refus d'`identity._session_binding` vaut ici aussi ; sans lui,
    # `provenance record --session` donnerait une identité à la liaison #54
    # restée sur `veille`, et le reçu contournerait le refus du mesh.
    refusal = session_bindings.no_read_mailbox_refusal(name)
    if refusal:
        raise ProvenanceError(
            "session %s %s is bound to %s: %s"
            % (harness, session, name, refusal))
    if require_pid and not row.get("pid"):
        raise ProvenanceError(
            "session %s %s of %s carries no pid: the bound process is not "
            "proven (re-bind with --pid)" % (harness, session, name))
    reg = registry.get(db, name) or {}
    if not reg:
        raise ProvenanceError(
            "session binding names %s, absent from the registry" % name)
    if str(reg.get("mode") or "execute").strip() != "externe":
        # Liste d'admission, comme le registre (`mode` absent = `execute`).
        raise ProvenanceError(
            "%s is an execute agent (runner-driven): a session binding cannot "
            "prove a family outside a managed turn" % name)
    if session_bindings.lease_holder(db, name):
        raise ProvenanceError(
            "%s holds a live lease (runner-driven): its turns are the proof, "
            "not a session binding" % name)
    declared = str(reg.get("harness") or "").strip().lower()
    allowed = _declared_harnesses(reg, name)
    if allowed is None:
        refused = bool(declared) and declared != harness
        registered = declared
    else:
        refused = harness not in allowed
        registered = ", ".join(allowed)
    if refused:
        raise ProvenanceError(
            "agent %s is registered under %r but its session binding declares "
            "%r: rebind the session or correct the registry"
            % (name, registered, harness))
    if families is not None:
        if not families:
            raise ProvenanceError("no model families: the canon cannot be read")
        if harness not in families:
            raise ProvenanceError(
                "unknown harness %r (expected %s)"
                % (harness, ", ".join(sorted(families))))
    return {"actor": name, "turn": SESSION_TURN_PREFIX + session,
            "harness": harness, "session": session, "host": host,
            "binding_intervals": _binding_intervals(db, row),
            "source": "session"}


def _bound_session(db, *, actor: str = "", cfg=None, environ=None) -> dict:
    """L'identité d'une session liée (`ameesh mail bind`), ou un refus nommé.

    Deux voies, selon ce que la session peut prouver :

    * **ascendance** (historique, #3985) : la liaison du processus porte un PID
      ancêtre (L46/L63), et le harnais est retrouvé par `by_ancestry` ;
    * **identité de session** (#7719) : le harnais pose l'identifiant de
      session dans l'environnement de ses outils (`CODEX_SESSION_ID`,
      `AMEESH_SESSION_ID`, …). C'est le cas d'une session native liée, dont
      l'outil Git ne descend pas du processus lié. La liaison est alors lue
      par (hôte, harnais, session) — la clé écrite par `ameesh mail bind` —
      sans exiger un PID qu'une session native ne peut pas fournir. Si la
      liaison porte un PID, l'identifiant de session ne suffit jamais : le
      processus doit en descendre (et le PID ne doit pas avoir été réutilisé),
      sinon on retombe sur l'ascendance (B1 #7719).

    Dans les deux cas, l'agent doit être `externe` au registre, sans bail
    vivant, et le harnais de la liaison doit être celui que le registre lui
    connaît : deux sources qui divergent ne prouvent rien. #7004 : une identité
    liée session par session déclare au canon l'ensemble fermé de ses harnais
    (`harnesses:`, colonne 0573) ; le harnais de la liaison doit alors y
    appartenir, et c'est LUI que porte le reçu (§11 : la famille est le harnais
    exécuté). Un ensemble vide, illisible ou portant un harnais inconnu refuse.
    Le `turn` rendu est synthétique (`session:<id>`) — un reçu de session ne se
    fait jamais passer pour un tour managé.

    #4485 : la liaison est lue **même si `AGENT_MAIL_NAME` est posé**. Ce nom
    annoncé ne prouve rien à lui seul ; quand il est fourni (`actor`), il doit
    être celui de la liaison, sinon on refuse. C'était l'écart du bureau : un
    shell portant encore le nom annoncé masquait une liaison valide."""
    from . import config as config_mod
    from . import identity as identity_mod
    from . import session_bindings
    cfg = cfg or getattr(db, "cfg", None) or config_mod.load()
    try:
        harness, session = session_from_env(environ)
    except ProvenanceError:
        # Variable ambiante, pas une déclaration explicite : on retombe sur
        # l'ascendance, qui est une preuve plus forte quand elle existe.
        harness, session = "", ""
    if session:
        row = active_binding(db, cfg, session=session, harness=harness,
                             required=False)
        if row is not None and row.get("pid"):
            # B1 #7719 : une liaison à PID ne se revendique pas par le seul
            # identifiant de session. Sans ce contrôle, un processus étranger
            # poserait `CODEX_SESSION_ID` et écrirait au nom de la session
            # liée, alors que la voie historique exigeait l'ascendance
            # (L46/L63). `for_hook` vérifie aussi que le PID n'a pas été
            # réutilisé (heure de démarrage). Sinon, on retombe sur
            # l'ascendance : elle prouvera ou refusera.
            _, why = session_bindings.for_hook(
                cfg, db, str(row.get("harness") or ""),
                str(row.get("session_id") or ""))
            if why:
                row = None
        if row is not None:
            return _binding_identity(
                db, row, cfg=cfg, actor=actor,
                require_pid=bool(row.get("pid")))
    try:
        binding = identity_mod.resolve_session_binding(cfg, db)
    except Exception as exc:  # noqa: BLE001 - liaison illisible : origine inconnue
        raise ProvenanceError(
            "no managed turn (AMEESH_TURN_ID): outside a turn, and the session "
            "binding cannot be read (%s)" % " ".join(str(exc).split())[:160]) from exc
    if binding.source != "session":
        raise ProvenanceError(
            "no managed turn (AMEESH_TURN_ID): outside a turn, and %s%s"
            % (binding.reason or "no session binding (ameesh mail bind)",
               _binding_hint(db, cfg, actor)))
    if not binding.ok:
        raise ProvenanceError(
            "no managed turn (AMEESH_TURN_ID): outside a turn, and the session "
            "binding of %s does not hold (%s)"
            % (binding.name or "?", binding.reason or "not bound"))
    return _binding_identity(db, binding.session or {}, cfg=cfg, actor=actor,
                             require_pid=True)


def _identity(environ=None, *, actor: str = "", db=None, cfg=None) -> dict:
    """L'identité brute d'écriture d'un fait, sans contrôle de famille.

    Sous tour managé (`AMEESH_TURN_ID` posé), l'identité est celle du runner :
    `AGENT_MAIL_NAME` et `AMEESH_HARNESS`, jamais un nom choisi par le dépôt.
    Hors tour, et seulement si une base est fournie, une session liée peut
    attester la sienne (`_bound_session`) ; sans liaison, on refuse.

    Les hooks `pre-commit`/`post-commit` lisent la base seulement hors tour
    (ils restent muets et non bloquants si elle manque) ; c'est l'écriture de
    la preuve (`capture`, avec les familles du canon) qui refuse un harnais
    inconnu (#2664).

    `actor` n'est qu'une **attente** : quand il est fourni, il doit être celui
    du tour (`AGENT_MAIL_NAME`, posé par le runner) ou de la session liée — un
    tour ne signe pas la preuve d'un autre agent (écart relevé par la relecture
    cx3, 15/10 04:27).

    #4485 : hors tour, un nom annoncé (`AGENT_MAIL_NAME`) ne dispense pas de
    lire la liaison de session ; il doit au contraire **être couvert** par
    elle. Un shell qui a gardé le nom du bureau masquait une liaison valide et
    faisait échouer toute provenance."""
    env = os.environ if environ is None else environ
    turn_actor = str(env.get("AGENT_MAIL_NAME") or "").strip()
    who = str(actor or turn_actor).strip()
    turn = str(env.get("AMEESH_TURN_ID") or "").strip()
    harness = str(env.get("AMEESH_HARNESS") or "").strip().lower()
    if not turn:
        announced = bool(turn_actor or env.get("AMEESH_RUNNER_ID")
                         or env.get("AGENT_MESH_RUNNER_ID"))
        if db is not None:
            try:
                # Le nom annoncé (s'il existe) doit être celui de la liaison :
                # une liaison valide le couvre, une autre identité le refuse.
                return _bound_session(db, actor=who, cfg=cfg, environ=env)
            except ProvenanceError as exc:
                if announced:
                    raise ProvenanceError(
                        "no managed turn (AMEESH_TURN_ID): outside a turn, an "
                        "agent identity is announced but nothing proves it (%s)"
                        % exc) from exc
                raise
        if announced:
            # Un nom d'agent sans tour n'est pas une preuve, et sans base la
            # voie « session liée » ne peut pas le couvrir.
            raise ProvenanceError(
                "no managed turn (AMEESH_TURN_ID): outside a turn, an agent "
                "identity is announced but nothing proves it")
        raise ProvenanceError("no managed turn (AMEESH_TURN_ID): outside a turn")
    if not who:
        raise ProvenanceError("no agent identity (AGENT_MAIL_NAME)")
    if turn_actor and who != turn_actor:
        raise ProvenanceError(
            "actor %r is not the agent of this turn (%r)" % (who, turn_actor))
    return {"actor": who, "turn": turn, "harness": harness}


def compiled_families(db) -> tuple:
    """Les familles du canon compilé, ou une `ProvenanceError` nommée (#2664).

    Le harnais d'un reçu se contrôle contre le canon, au dernier commit audité
    de l'hôte (`review_lot.compiled_families`) ; aucun repli local, et un
    canon illisible refuse l'écriture de la preuve avec son diagnostic."""
    from . import review_lot
    try:
        return review_lot.compiled_families(db)
    except review_lot.FamiliesError as exc:
        raise ProvenanceError("model families unreadable: %s" % exc) from exc


def capture(environ=None, *, actor: str = "", families, db=None, cfg=None) -> dict:
    """L'identité d'écriture d'un fait, contrôlée contre les familles du canon.

    Refuse hors tour (`AMEESH_TURN_ID` absent) sans session liée vérifiable, ou
    sur un harnais que le canon ne déclare pas : une preuve sans identité ou
    sans famille n'est pas une preuve. `families` vient de `compiled_families`
    (#2664) ; une liste vide refuse (aucune famille n'est supposée). `db` est
    requis pour la voie « session liée » ; sans lui, le comportement d'avant
    (tour only) est conservé."""
    ident = _identity(environ, actor=actor, db=db, cfg=cfg)
    if not families:
        raise ProvenanceError("no model families: the canon cannot be read")
    if ident["harness"] not in families:
        raise ProvenanceError("unknown harness %r (expected %s)"
                              % (ident["harness"], ", ".join(sorted(families))))
    return ident


# --------------------------------------------------------------------------
# #4485 : provenance signée d'un auteur hors runner, sans ameesh local
# --------------------------------------------------------------------------
#
# Un commit créé sur un hôte où ameesh n'est pas installé (le bureau sur
# bureau-goal) n'a ni tour managé ni PID local à faire vérifier : la liaison de
# session de #3985 ne peut pas le couvrir. La preuve est alors une **attestation
# signée par une clé `owner`** (le propriétaire ou son délégataire, canon §10).
# Elle couvre le SHA complet, l'acteur, la session, le harnais, l'hôte et le lot.
# `record_signed_commit` vérifie la signature, la consomme et écrit le reçu ; le
# `turn` synthétique `signed:<approbation>` dit qu'il ne vient pas d'un tour
# managé. Sans signature valide, rien n'est écrit.

def signed_statement(*, commit, actor: str, session: str, harness: str,
                     host: str, lot=None) -> str:
    """Le texte canonique que la clé `owner` signe pour un commit (#4485).

    Le SHA complet lie le contenu ; acteur, session, harnais et hôte disent
    l'origine ; le lot (facultatif) rattache la preuve sans la conditionner.
    JSON trié sans espace : la même entrée rend toujours les mêmes octets, donc
    la même empreinte signée. `version` permet d'invalider un ancien format.
    """
    fields = {
        "version": SIGNED_VERSION,
        "commit": full_sha(commit),
        "actor": str(actor or "").strip(),
        "session": str(session or "").strip(),
        "harness": str(harness or "").strip().lower(),
        "host": str(host or "").strip(),
        "lot": int(lot) if lot is not None else 0,
    }
    return json.dumps(fields, sort_keys=True, separators=(",", ":"))


def signed_digest(**fields) -> str:
    """L'empreinte sha256 de `signed_statement` : la valeur que l'approbation signe."""
    return hashlib.sha256(
        signed_statement(**fields).encode("utf-8")).hexdigest()


def _binding_covers_row(row, ts: float) -> bool:
    """#7741 : cette liaison de session couvrait-elle `ts` ?

    Même borne que le reçu de session (#7719) : `created_ts <= t < revoked_ts`,
    ou `t >= created_ts` pour la liaison active, tolérance d'une seconde aux
    deux bornes pour les horloges de la base et du dépôt. Une liaison révoquée
    décrit un intervalle réel : elle prouve le commit fait pendant qu'elle
    était active, jamais un commit postérieur."""
    start = float(row.get("created_ts") or 0.0)
    if not start or ts + 1.0 < start:
        return False
    end = row.get("revoked_ts")
    if end is not None and ts >= float(end) + 1.0:
        return False
    return True


def _same_bound_agent(db, one: str, other: str) -> bool:
    """Deux noms de liaison désignent-ils la même fiche (alias compris) ?"""
    return _same_agent_identity(db, one, other)


def _signed_binding_at(db, bindings, *, actor, session, harness, host,
                       commit_ts) -> dict:
    """#7741 : la liaison qui prouve `actor` à l'instant du commit, ou un refus.

    Une session peut avoir été liée à plusieurs agents dans sa vie (bureau
    #32–50 révoquées, puis veille #54 active pour la session Codex du poste).
    Le nom signé doit être l'agent de la liaison qui **couvrait la date de
    committer**, pas un agent d'un autre intervalle : c'est ce qui interdit la
    réattribution rétroactive sans rendre la session inattestable.

    Une session sans aucune liaison est refusée : l'absence de lignes pour un
    nom d'hôte déclaré ne prouve pas un « hôte sans ameesh », et une session
    inventée avec un hôte inventé contournerait autrement les liaisons réelles
    du commit (B/P1 de la revue #43307). Une session liée sur un autre hôte
    n'est pas une preuve non plus, et une session liée après le commit ne peut
    pas le revendiquer (l'anti « nouvelle session artificielle »)."""
    session_rows = [row for row in bindings or ()
                    if str(row.get("session_id") or "").strip() == session]
    if not session_rows:
        raise ProvenanceError(
            "session %s has no binding on any host: a signed statement requires "
            "the binding that covered the commit; an unbound session is not "
            "evidence of the author" % session)
    same_host = [row for row in session_rows
                 if str(row.get("host") or "") == host]
    if not same_host:
        hosts = sorted({str(row.get("host") or "?") for row in session_rows})
        raise ProvenanceError(
            "session %s is bound on %s, not on %s: a signed statement names the "
            "host of its binding" % (session, ", ".join(hosts), host))
    same_harness = [row for row in same_host
                    if str(row.get("harness") or "").strip().lower() == harness]
    if not same_harness:
        harnesses = sorted({str(row.get("harness") or "?") for row in same_host})
        raise ProvenanceError(
            "session %s is bound under %s, but the signed statement declares %s: "
            "a session keeps the harness of its binding"
            % (session, ", ".join(harnesses), harness))
    covering = [row for row in same_harness
                if _binding_covers_row(row, commit_ts)]
    if not covering:
        raise ProvenanceError(
            "commit was created at %s, outside every interval where session %s "
            "was bound to %s on %s"
            % (_at_text(commit_ts), session, actor, host))
    agents = []
    for row in covering:
        bound = str(row.get("agent") or "")
        if bound and not any(_same_bound_agent(db, bound, seen)
                             for seen in agents):
            agents.append(bound)
    if not any(_same_bound_agent(db, bound, actor) for bound in agents):
        raise ProvenanceError(
            "session %s was bound to %s at commit time (%s), not to the signed "
            "actor %s" % (session, ", ".join(agents), _at_text(commit_ts), actor))
    if len(agents) > 1:
        raise ProvenanceError(
            "session %s was bound to several agents at commit time (%s): the "
            "evidence is ambiguous" % (session, ", ".join(agents)))
    chosen = max(covering, key=lambda row: (float(row.get("created_ts") or 0.0),
                                            int(row.get("id") or 0)))
    end = chosen.get("revoked_ts")
    return {
        "id": int(chosen.get("id") or 0),
        "agent": str(chosen.get("agent") or ""),
        "harness": str(chosen.get("harness") or "").strip().lower(),
        "host": str(chosen.get("host") or ""),
        "created_ts": float(chosen.get("created_ts") or 0.0),
        "revoked_ts": float(end) if end is not None else None,
    }


def _signed_identity(db, *, actor, session, harness, host, families,
                     commit_ts) -> dict:
    """L'identité d'un auteur signé, contrôlée comme une session externe.

    L'acteur doit être au registre en mode `externe` (liste d'admission : mode
    absent = `execute`), sans bail vivant — sinon le tour managé est la preuve,
    pas une signature. Le harnais est une propriété de la SESSION (#5756) :

    * la session doit figurer dans `session_bindings` (toute ligne, révoquée
      comprise) ; la liaison qui **couvrait la date de committer** fixe l'agent
      ET le harnais (#7741) : une session liée à bureau puis à veille nomme
      l'agent de l'intervalle du commit, jamais l'autre. Un commit hors de tout
      intervalle, une session liée après le commit, une session liée sur un
      autre hôte ou une session sans aucune liaison sont refusés ;
    * une session sans liaison n'est pas une preuve : la dérogation « hôte sans
      ameesh » de #4485 est retirée (B/P1 de la revue #43307). L'absence de
      lignes pour un nom d'hôte déclaré ne prouve pas qu'un hôte est sans
      ameesh ; une session et un hôte inventés contourneraient les liaisons
      réelles du commit. L'owner qui doit attester un commit d'un hôte sans
      ameesh y installe la CLI et lie la session, ou recrée le commit après une
      liaison régulière.

    #7725 reste effectif pour les reçus de session (`_binding_identity`,
    `record_session_commit`, lecture) : une liaison à `veille` n'y donne aucune
    identité. Ici, la signature owner est l'autorité, pas l'ascendance ; elle
    peut attester l'agent historique réel d'une session, y compris `veille`,
    sans réactiver cette liaison ni réétiqueter le commit.

    Le harnais doit être une famille du canon. L'hôte est un nom borné ; quand
    la session est liée, la liaison doit être celle de cet hôte. Le harnais
    courant du registre, quand il diverge du harnais signé, est rendu dans
    `registry_harness`, et la liaison retenue dans `binding` : les deux sont
    écrits dans le meta de l'approbation, sans changer le texte signé."""
    from . import agent_names
    from . import registry
    from . import session_bindings
    name = agent_names.resolve(str(actor or "").strip(), db=db,
                               operation="review_provenance.signed")
    session = str(session or "").strip()
    harness = str(harness or "").strip().lower()
    host = str(host or "").strip()
    if not (name and session and harness and host):
        raise ProvenanceError(
            "a signed receipt requires an actor, a session, a harness and a host")
    if not session_bindings.SESSION_RE.match(session):
        raise ProvenanceError("invalid session id: %r" % session)
    if harness not in session_bindings.HARNESSES:
        raise ProvenanceError("invalid harness: %r (%s)"
                              % (harness, "|".join(session_bindings.HARNESSES)))
    if not HOST_RE.fullmatch(host):
        raise ProvenanceError("invalid host: %r" % host)
    if not families:
        raise ProvenanceError("no model families: the canon cannot be read")
    if harness not in families:
        raise ProvenanceError("unknown harness %r (expected %s)"
                              % (harness, ", ".join(sorted(families))))
    reg = registry.get(db, name) or {}
    if not reg:
        raise ProvenanceError("signed author %s is absent from the registry" % name)
    if str(reg.get("mode") or "execute").strip() != "externe":
        raise ProvenanceError(
            "%s is an execute agent (runner-driven): a signed statement cannot "
            "prove a family outside a managed turn" % name)
    if session_bindings.lease_holder(db, name):
        raise ProvenanceError(
            "%s holds a live lease (runner-driven): its turns are the proof, "
            "not a signed statement" % name)
    if not commit_ts:
        raise ProvenanceError(
            "a signed receipt requires the commit creation time")
    declared = str(reg.get("harness") or "").strip().lower()
    # #5756 : le registre porte le harnais COURANT de l'acteur, pas celui de la
    # session qui a créé le commit. Les liaisons de session (révoquées
    # comprises) disent les harnais réellement vus pour l'acteur.
    try:
        bindings = session_bindings.listing(db, include_revoked=True)
    except Exception as exc:  # noqa: BLE001 - une lecture impossible ne prouve rien
        raise ProvenanceError(
            "cannot read the session bindings of %s: %s"
            % (name, " ".join(str(exc).split())[:160])) from exc
    # #7741 : la liaison est choisie par l'instant du commit, pas par
    # l'ensemble de l'histoire de la session. Une session liée à X puis à Y
    # s'atteste sous X pour l'intervalle X, sous Y pour l'intervalle Y.
    binding = _signed_binding_at(
        db, bindings, actor=name, session=session, harness=harness, host=host,
        commit_ts=float(commit_ts))
    return {"actor": name, "session": session, "harness": harness, "host": host,
            "registry_harness": declared if declared != harness else "",
            "binding": binding}


def _approval_row(db, approval_id, digest: str) -> dict:
    """L'approbation `approval_id`, si elle couvre exactement `digest`."""
    try:
        wanted = int(approval_id)
    except (TypeError, ValueError) as exc:
        raise ProvenanceError("approval id expected, got %r" % (approval_id,)) from exc
    rows = storage.of(db).approvals.recent(
        action=SIGNED_ACTION, artifact_hash=digest, limit=20)
    for row in rows or ():
        if int(row["id"]) == wanted:
            return row
    raise ProvenanceError(
        "approval #%s does not cover this signed statement (%s)"
        % (wanted, digest[:12]))


def _signed_meta(db, turn: str) -> dict:
    """Le meta de l'approbation qui porte un reçu signé (`signed:<id>`, ou
    `signed-historic:<id>` depuis #8170)."""
    turn = str(turn or "")
    prefix = next((value for value in (SIGNED_TURN_PREFIX, HISTORIC_TURN_PREFIX)
                   if turn.startswith(value)), "")
    if not prefix:
        return {}
    try:
        approval_id = int(turn[len(prefix):])
    except ValueError:
        return {}
    row = storage.of(db).approvals.get(approval_id)
    meta = (row or {}).get("meta") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return {}
    return meta if isinstance(meta, dict) else {}


def _same_agent_identity(db, one: str, other: str) -> bool:
    """`one` et `other` désignent-ils la même fiche du registre (alias compris) ?"""
    from . import agent_names
    try:
        left = agent_names.resolve(str(one or "").strip(), db=db,
                                   operation="review_provenance.attestation")
        right = agent_names.resolve(str(other or "").strip(), db=db,
                                    operation="review_provenance.attestation")
        return bool(left) and left.casefold() == right.casefold()
    except Exception:  # noqa: BLE001 - repli lexical seulement, jamais une preuve
        return (bool(str(one or "").strip())
                and str(one).strip().casefold() == str(other or "").strip().casefold())


def _refuse_delegated_attestation(db, row, ident: dict) -> None:
    """#6873 : une preuve signée ne s'auto-atteste pas, ni par une copie.

    La clé owner ne distingue pas son propriétaire de son délégataire : le même
    secret signe les deux. Le contrôle porte donc sur ce que l'approbation
    **déclare** — c'est une déclaration de bonne foi, pas une preuve
    cryptographique :

    * le détenteur (`approver`, l'option `--as`) doit être une clé humaine,
      jamais un agent : une clé owner posée sur une fiche d'agent est une
      délégation (#326 r2), et son porteur ne peut pas attester ;
    * le détenteur ne peut pas être l'acteur attesté : un auteur ne signe pas
      sa propre provenance ;
    * la clé de signature ne peut pas être la clé enregistrée de l'acteur
      attesté, ni une clé que détient un agent — même sous un autre nom — tant
      que cette copie existe : la signature serait ambiguë.

    Une copie privée utilisée sous le nom de l'owner reste indiscernable d'une
    signature de l'owner : la séparation réelle demande une clé distincte pour
    le délégataire, geste de l'owner (décision #164261 a, §10)."""
    from . import authority
    approval = row.get("id") or "?"
    approver = str(row.get("approver") or "").strip()
    if not approver:
        raise ProvenanceError("approval #%s names no key holder" % approval)
    info = authority.key_info(db, approver) or {}
    holder = str(info.get("holder") or "").strip()
    if holder != "human":
        raise ProvenanceError(
            "approval #%s is signed by %s, %s: signed provenance requires the "
            "owner's key in person, not a delegated copy"
            % (approval, approver,
               "an agent key holder" if holder == "agent"
               else "a key holder of unknown nature"))
    actor = str(ident.get("actor") or "").strip()
    if actor and _same_agent_identity(db, approver, actor):
        raise ProvenanceError(
            "approval #%s is signed by the attested actor %s: a commit's author "
            "cannot attest their own provenance" % (approval, actor))
    fingerprint = str(row.get("signature_key") or "").strip()
    if not fingerprint:
        return
    actor_key = (authority.key_info(db, actor) or {}) if actor else {}
    if str(actor_key.get("public_key_fingerprint") or "").strip() == fingerprint:
        raise ProvenanceError(
            "approval #%s is signed with the key of the attested actor %s: a "
            "delegated copy cannot attest its holder's own commit"
            % (approval, actor))
    for key in storage.of(db).keys.registered() or ():
        if str(key.get("holder") or "") != "agent":
            continue
        if key.get("key_revoked_ts"):
            continue
        if str(key.get("public_key_fingerprint") or "").strip() != fingerprint:
            continue
        raise ProvenanceError(
            "approval #%s is signed with a key also held by agent %s: signed "
            "provenance requires the owner's key in person; withdraw the "
            "delegated copy or use a distinct key"
            % (approval, key.get("name") or "?"))


def _consume_signed_approval(db, *, full: str, statement: str, digest: str,
                             kind: str, ident: dict, work_item_id,
                             approval_id, approver: str, key_path: str,
                             expires, source: str) -> int:
    """Signe (`key_path`) ou relit (`approval_id`) l'approbation owner qui
    couvre `digest`, la vérifie et la consomme une fois ; rend son id.

    Partagé par la voie signée (#4485, `kind = SIGNED_KIND`) et la voie
    historique (#8170, `kind = HISTORIC_KIND`) : le type d'artefact sépare les
    deux textes, une approbation de l'une ne se consomme jamais par l'autre."""
    from . import authority, signing
    if approval_id is not None and key_path:
        raise ProvenanceError("--key and --approval are mutually exclusive")
    if approval_id is None and not key_path:
        raise ProvenanceError(
            "a signed receipt requires --key (sign now) or --approval ID")
    pre_signed = approval_id is not None
    if key_path:
        if not approver:
            raise ProvenanceError("--key requires --as <owner>")
        try:
            seed = signing.read_private(os.path.expanduser(key_path))
        except (OSError, ValueError) as exc:
            raise ProvenanceError("cannot read the signing key: %s" % exc) from exc
        meta = {"statement": statement, "host": ident["host"],
                "lot": work_item_id or 0, "source": source}
        # #6873 : la déclaration du détenteur et de l'hôte de signature reste
        # lisible pour l'audit ; elle ne remplace pas la clé distincte que la
        # décision #164261 demande pour séparer l'owner de son délégataire.
        meta["holder"] = approver
        signing_host = str(getattr(getattr(db, "cfg", None), "host", "") or "").strip()
        if signing_host:
            meta["signing_host"] = signing_host
        # #5756 : le texte signé ne bouge pas (version 1) ; le harnais courant
        # du registre, quand il diverge, reste lisible dans l'approbation.
        if ident.get("registry_harness"):
            meta["registry_harness"] = ident["registry_harness"]
        # #7741 : la liaison datée qui a fondé l'acteur est un diagnostic
        # d'audit, hors du texte signé (version 1) comme `registry_harness`.
        if ident.get("binding"):
            meta["binding"] = ident["binding"]
        # #8170 : la première liaison connue de l'hôte, qui borne un commit
        # historique, est un diagnostic d'audit hors du texte signé.
        if ident.get("first_binding"):
            meta["first_binding"] = ident["first_binding"]
        try:
            built = authority.create_approval(
                db, seed, approver=approver, action=SIGNED_ACTION,
                artifact_kind=kind, artifact_hash=digest,
                ttl=authority.parse_ttl(expires), meta=meta)
        except authority.AuthorityError as exc:
            raise ProvenanceError(str(exc)) from exc
        approval_id = int(built["id"])
    row = _approval_row(db, approval_id, digest)
    if (str(row.get("action") or "") != SIGNED_ACTION
            or str(row.get("artifact_kind") or "") != kind):
        raise ProvenanceError(
            "approval #%s is not a signed provenance statement" % approval_id)
    if str(row.get("decision") or "") != "approved":
        # Un refus signé est une signature valide (authority.build_approval
        # accepte `rejected`) : la décision portée par la ligne et signée dans
        # son payload doit être « approved ». Sinon le refus deviendrait une
        # preuve de provenance (B P1 de la relecture cx3, #4485).
        raise ProvenanceError(
            "approval #%s is %r, not an approved statement"
            % (approval_id, row.get("decision") or "?"))
    if str(row.get("artifact_hash") or "").lower() != digest:
        raise ProvenanceError(
            "approval #%s does not cover this signed statement" % approval_id)
    verdict = authority.verify_approval(db, row)
    if not verdict.ok:
        raise ProvenanceError(
            "approval #%s is not valid: %s" % (approval_id, verdict.reason))
    # #6873 : avant toute consommation. Le contrôle est une déclaration de
    # bonne foi (la même clé privée ne distingue pas l'owner de son
    # délégataire) ; il ferme l'auto-attestation et les copies enregistrées.
    _refuse_delegated_attestation(db, row, ident)
    if not authority.consume_approval(db, int(approval_id),
                                      "provenance:%s" % full):
        raise ProvenanceError(
            "approval #%s was already consumed" % approval_id)
    # #5759 : une approbation pré-signée ne porte que le texte signé. Le
    # harnais courant divergent est un diagnostic hors signature : il est
    # écrit après une consommation réussie par CET appel, pour que
    # `provenance show` lise le contexte de la consommation sans le
    # recalculer à la lecture. Une seconde tentative échoue avant cette
    # écriture : elle ne peut pas réécrire le diagnostic d'une approbation
    # déjà consommée. Le texte version 1 et l'empreinte signée ne changent pas.
    # #6873 : l'hôte qui a enregistré l'approbation pré-signée est consigné de
    # même, sans toucher au texte signé.
    meta_update = {}
    if pre_signed and ident.get("registry_harness"):
        meta_update["registry_harness"] = ident["registry_harness"]
    if pre_signed and ident.get("binding"):
        meta_update["binding"] = ident["binding"]
    if pre_signed and ident.get("first_binding"):
        meta_update["first_binding"] = ident["first_binding"]
    if pre_signed:
        signing_host = str(getattr(getattr(db, "cfg", None), "host", "") or "").strip()
        if signing_host:
            meta_update["signing_host"] = signing_host
    if meta_update:
        storage.of(db).approvals.merge_meta(int(approval_id), meta_update)
    return int(approval_id)


def approval_writer_refusal(db) -> str | None:
    """#10485 : nomme la route quand cette connexion ne lit pas les approbations.

    La voie signée (`record --signed`, `--historic`) écrit et consomme une
    approbation owner (`mesh_approvals`), fermée à la connexion limitée du
    bureau (#6881, docs/ops/bureau-goal-cli.md). Sans cette sonde, le refus
    sortait en « permission denied for table mesh_approvals » (#10481). Une
    sonde illisible ne refuse pas à tort.
    """
    try:
        ok = db.query(
            "SELECT has_table_privilege(current_user, 'mesh_approvals',"
            " 'SELECT') AS ok")[0]["ok"]
    except Exception:  # noqa: BLE001 - une sonde ne refuse jamais à tort
        return None
    if ok:
        return None
    return ("signed provenance writes and consumes an owner approval "
            "(mesh_approvals): this connection cannot (limited role); a commit "
            "made by this bound session is recorded with `ameesh provenance "
            "record --session <id> --commit <sha> [--lot N]` (#7719); an owner "
            "attestation is signed from a writer connection of the mesh")


def record_signed_commit(db, sha, *, actor: str, session: str, harness: str,
                         host: str, families, lot=None,
                         approval_id: int | None = None,
                         approver: str = "", key_path: str = "",
                         cwd: str | None = None,
                         expires: str | None = None) -> dict:
    """Écrit la provenance signée d'un commit, hors tour et sans PID local.

    #4485 : la preuve n'est pas l'ascendance du processus, mais une attestation
    d'autorité. `key_path` signe une approbation neuve (clé `owner`) et la
    consomme dans le même geste ; `approval_id` consomme une approbation déjà
    signée (elle doit couvrir le même texte canonique). Dans les deux cas, une
    seule écriture : la première preuve du commit fait foi, une identité
    divergente est refusée. Le commit peut être n'importe quel objet du dépôt
    (`cwd`), pas seulement HEAD : il a été créé sur un autre hôte.

    Ne jamais appeler sans `families` issues de `compiled_families` (ou du canon
    épinglé du banc) : une famille supposée n'est pas une preuve.

    #6873 : une approbation dont le détenteur est l'acteur attesté, un agent,
    ou qui signe avec une clé détenue par un agent est refusée
    (`_refuse_delegated_attestation`). Un reçu révoqué est définitif : ni
    celui-ci ni `record_commit` ne le ressuscitent.

    #7741 : quand la session a plusieurs liaisons historiques, l'acteur signé
    est celui de la liaison qui couvrait la date de committer. La signature
    owner reste l'autorité ; le committer d'un autre agent enregistré est
    refusé comme sur la voie de session. Une session sans liaison est refusée :
    la dérogation « hôte sans ameesh » de #4485 est retirée (B/P1 de la revue
    #43307), l'absence de lignes pour un nom d'hôte déclaré ne prouvant rien."""
    from . import work as work_mod
    full = resolve_commit(sha, cwd=cwd)
    if full is None:
        raise ProvenanceError(
            "commit %r does not resolve to a commit in %s (fetch it first)"
            % (sha, cwd or os.getcwd()))
    # L'instant de création de l'objet (date de committer) choisit la liaison
    # historique qui a porté la session ; il est lu avant toute signature.
    info = _commit_git_identity(cwd, full)
    ident = _signed_identity(
        db, actor=actor, session=session, harness=harness, host=host,
        families=families, commit_ts=info["committer_ts"])
    # Le committer d'un AUTRE agent enregistré contredit l'acteur attesté.
    # L'auteur Git peut différer (un relecteur réécrit un commit) ; un
    # committer natif hors registre (codex-pc) reste admis.
    _refuse_foreign_committer(db, sha=full, cwd=cwd, actor=ident["actor"],
                              info=info)
    statement = signed_statement(
        commit=full, actor=ident["actor"], session=ident["session"],
        harness=ident["harness"], host=ident["host"], lot=lot)
    digest = hashlib.sha256(statement.encode("utf-8")).hexdigest()
    subject = subject_of_commit(full)
    ops = storage.of(db).provenance
    revoked = ops.revocation(subject)
    if revoked is not None:
        raise _revoked_error(subject, revoked)
    existing = ops.get(subject)
    if existing is not None:
        if (existing["actor"] == ident["actor"]
                and existing["session"] == ident["session"]
                and existing["harness"] == ident["harness"]):
            return dict(existing, recorded=False)
        raise ProvenanceError(
            "%s: already recorded for %s/%s, not %s/%s"
            % (subject, existing["actor"], existing["session"],
               ident["actor"], ident["session"]))
    work_item_id = None
    if lot is not None:
        item = work_mod.get(db, int(lot))
        if item is None:
            raise ProvenanceError("work item #%s not found" % lot)
        work_item_id = int(item["id"])
    approval_id = _consume_signed_approval(
        db, full=full, statement=statement, digest=digest, kind=SIGNED_KIND,
        ident=ident, work_item_id=work_item_id, approval_id=approval_id,
        approver=approver, key_path=key_path, expires=expires,
        source="provenance --signed")
    receipt = storage.of(db).provenance.add(
        subject, full, ident["actor"], ident["session"],
        SIGNED_TURN_PREFIX + str(approval_id), ident["harness"],
        work_item_id=work_item_id)
    revoked = ops.revocation(subject)
    if revoked is not None:
        # Une révocation concurrente entre la lecture et l'écriture : le reçu
        # a été retiré avant d'être relu, il ne redevient pas une preuve.
        raise _revoked_error(subject, revoked)
    if not receipt.get("recorded"):
        if (receipt["actor"] == ident["actor"]
                and receipt["session"] == ident["session"]
                and receipt["harness"] == ident["harness"]):
            return receipt
        raise ProvenanceError(
            "%s: already recorded for %s/%s, not %s/%s"
            % (subject, receipt["actor"], receipt["session"],
               ident["actor"], ident["session"]))
    return receipt


# --------------------------------------------------------------------------
# #8170 : attestation owner d'un commit antérieur à toute liaison de session
# --------------------------------------------------------------------------
#
# Huit commits de juillet (manaty-its, pc-smichea) précèdent les liaisons de
# session : `record --signed` les refuse à juste titre (une session sans liaison
# n'est pas une preuve, #43307), et le rejeu sous un autre agent est un lavage
# de provenance que la garde author-families (#2924) refuse aussi. La voie
# historique est une **attestation d'autorité** de l'owner, distincte : texte
# propre (`kind = "historic"`, type d'artefact `HISTORIC_KIND`), reçu
# `turn = "signed-historic:<approbation>"`. Ses bornes :
#
# * la date de committer précède la **première liaison connue de l'hôte**
#   (révoquées comprises) : un commit qu'une liaison aurait pu couvrir passe
#   par la voie signée ordinaire, jamais par celle-ci. Un hôte sans aucune
#   liaison est refusé : un nom d'hôte inventé ne borne rien ;
# * la session déclarée, quand elle est donnée, n'a aucune liaison : c'est un
#   libellé, pas une preuve ;
# * l'auteur déclaré est un humain (`human:<id>`, harnais `human`, qui n'exclut
#   aucune famille d'agent à la porte) ou un agent du registre sous un harnais
#   du canon (la famille lue par `review_authors` est celle attestée) ;
# * clé owner en personne (`_refuse_delegated_attestation`), approbation
#   consommée une fois, première écriture qui fait foi, révocation définitive,
#   committer d'un autre agent enregistré refusé — comme la voie signée.

def historic_statement(*, commit, actor: str, harness: str, host: str,
                       session: str = "", lot=None) -> str:
    """Le texte canonique que la clé `owner` signe pour un commit historique.

    Distinct de `signed_statement` (champ `kind`) : une approbation de la voie
    signée ne couvre jamais un commit historique, ni l'inverse."""
    fields = {
        "version": HISTORIC_VERSION,
        "kind": "historic",
        "commit": full_sha(commit),
        "actor": str(actor or "").strip(),
        "session": str(session or "").strip() or UNBOUND_SESSION,
        "harness": str(harness or "").strip().lower(),
        "host": str(host or "").strip(),
        "lot": int(lot) if lot is not None else 0,
    }
    return json.dumps(fields, sort_keys=True, separators=(",", ":"))


def historic_digest(**fields) -> str:
    """L'empreinte sha256 de `historic_statement`."""
    return hashlib.sha256(
        historic_statement(**fields).encode("utf-8")).hexdigest()


def _first_host_binding(bindings, host: str) -> dict | None:
    """La plus ancienne liaison de session connue sur `host` (révoquées comprises)."""
    rows = [row for row in bindings or ()
            if str(row.get("host") or "") == host and row.get("created_ts")]
    if not rows:
        return None
    first = min(rows, key=lambda row: (float(row.get("created_ts") or 0.0),
                                       int(row.get("id") or 0)))
    return {"id": int(first.get("id") or 0),
            "agent": str(first.get("agent") or ""),
            "session": str(first.get("session_id") or ""),
            "created_ts": float(first.get("created_ts") or 0.0)}


def _historic_identity(db, *, actor, harness, host, session, families,
                       commit_ts) -> dict:
    """L'auteur déclaré d'un commit historique, contrôlé avant toute signature."""
    from . import agent_names
    from . import registry
    from . import session_bindings
    actor = str(actor or "").strip()
    harness = str(harness or "").strip().lower()
    host = str(host or "").strip()
    session = str(session or "").strip() or UNBOUND_SESSION
    if not actor or not host:
        raise ProvenanceError(
            "a historic receipt requires an actor (human:<id> or an agent) "
            "and a host")
    if not HOST_RE.fullmatch(host):
        raise ProvenanceError("invalid host: %r" % host)
    if not session_bindings.SESSION_RE.match(session):
        raise ProvenanceError("invalid session label: %r" % session)
    if actor.lower().startswith(HUMAN_ACTOR_PREFIX):
        who = actor[len(HUMAN_ACTOR_PREFIX):].strip()
        if not who or not HOST_RE.fullmatch(who):
            raise ProvenanceError("invalid human author: %r" % actor)
        if harness not in ("", HUMAN_HARNESS):
            raise ProvenanceError(
                "a human author has no model harness (got %r): declare "
                "human:<id> alone, or the agent and its harness" % harness)
        name, harness = HUMAN_ACTOR_PREFIX + who, HUMAN_HARNESS
    else:
        if not families:
            raise ProvenanceError("no model families: the canon cannot be read")
        if harness not in families or harness not in session_bindings.HARNESSES:
            raise ProvenanceError("unknown harness %r (expected %s)"
                                  % (harness, ", ".join(sorted(families))))
        name = agent_names.resolve(actor, db=db,
                                   operation="review_provenance.historic")
        if not name or not (registry.get(db, name) or {}):
            raise ProvenanceError(
                "historic author %s is absent from the registry: declare a "
                "registered agent, or human:<id>" % actor)
    if not commit_ts:
        raise ProvenanceError("a historic receipt requires the commit creation time")
    try:
        bindings = session_bindings.listing(db, include_revoked=True)
    except Exception as exc:  # noqa: BLE001 - une lecture impossible ne prouve rien
        raise ProvenanceError(
            "cannot read the session bindings of %s: %s"
            % (host, " ".join(str(exc).split())[:160])) from exc
    if any(str(row.get("session_id") or "").strip() == session
           for row in bindings or ()):
        raise ProvenanceError(
            "session %s has a binding: a bound session is attested by "
            "record --signed, on the binding that covered the commit" % session)
    first = _first_host_binding(bindings, host)
    if first is None:
        raise ProvenanceError(
            "host %s has no known session binding: a historic statement is "
            "bounded by the host's first binding, and an unknown host bounds "
            "nothing" % host)
    # Même tolérance d'une seconde que `_binding_covers_row` : un commit à la
    # seconde de la première liaison aurait pu être couvert par elle.
    if float(commit_ts) + 1.0 >= first["created_ts"]:
        raise ProvenanceError(
            "commit was created at %s, not before the first session binding "
            "known on %s (#%s, %s): a binding could have covered it, use "
            "record --signed"
            % (_at_text(commit_ts), host, first["id"],
               _at_text(first["created_ts"])))
    return {"actor": name, "session": session, "harness": harness,
            "host": host, "first_binding": first}


def option_of_signed_answer(view: dict) -> str | None:
    """Interpret only an unambiguous leading key in a signed decision answer."""
    answer = view.get("answer") or {}
    text = str(answer.get("text") or "").strip()
    choices = [str(o.get("key") or "") for o in view.get("options") or ()
               if o.get("key") and re.fullmatch(
                   re.escape(str(o["key"])) + r"(?:\s*[—):\-].*)?", text, re.I | re.S)]
    selected = answer.get("option")
    if len(choices) != 1 or (selected is not None and selected != choices[0]):
        return None
    return choices[0]


def record_decision_commit(db, sha, *, harness, host, families, lot,
                           approval_id, actor="", cwd=None):
    """Record an owner-session commit from an exact, signed decision."""
    from . import decisions, review_lot
    approval = storage.of(db).approvals.get(int(approval_id)) or {}
    consumed = str(approval.get("consumed_by") or "")
    if not re.fullmatch(r"decision:[1-9][0-9]*", consumed):
        raise ProvenanceError("approval is not consumed by a decision")
    view = decisions.get(db, int(consumed.split(":")[1]))
    if not view or view.get("state") != "answered":
        raise ProvenanceError("decision is not answered")
    answer = view.get("answer") or {}
    if ((answer.get("proof") or {}).get("approval_id") != int(approval_id)
            or (answer.get("signer") or {}).get("by") != "owner"
            or answer.get("by") != view.get("owner")):
        raise ProvenanceError("decision is not signed by its owner")
    valid, why = decisions.verify_proof(db, view)
    if not valid:
        raise ProvenanceError("invalid decision proof: %s" % why)
    try:
        decisions.require_current(db, view)
    except decisions.DecisionError as exc:
        raise ProvenanceError(str(exc)) from exc
    selected = option_of_signed_answer(view)
    options = [o for o in view.get("options") or () if o.get("key") == selected]
    if len(options) != 1:
        raise ProvenanceError("decision does not select an option")
    # A narrowly recognised affirmative, never arbitrary decision prose.
    label = str(options[0].get("label") or "")
    match = re.fullmatch(
        r"Oui\s*:\s*le commit ([0-9a-f]{12,64}) vient de ma session "
        r"([A-Za-z0-9_-]+) sur ([A-Za-z0-9_.-]+), je le publie pour #([0-9]+)"
        r"(?: \([^()]*\))?", label, re.I)
    full = resolve_commit(sha, cwd=cwd)
    if not match or not full:
        raise ProvenanceError("decision does not contain a supported affirmative attestation")
    prefix, signed_harness, signed_host, signed_lot = match.groups()
    question = str(view.get("question") or "")
    shas = re.findall(r"(?<![0-9a-f])[0-9a-f]{40}(?:[0-9a-f]{24})?(?![0-9a-f])", question, re.I)
    if (shas != [full] or not full.startswith(prefix.lower())
            or int(signed_lot) != int(lot) or view.get("lot") != int(lot)
            or signed_harness.lower() != str(harness).lower()
            or signed_host != host or not review_lot.family_of(signed_harness.lower(), families)):
        raise ProvenanceError("decision does not match commit, lot, harness or host")
    author = str(answer.get("by") or "")
    if not author.startswith("human:") or (actor and actor != author):
        raise ProvenanceError("decision owner does not match actor")
    subject = subject_of_commit(full)
    ops = storage.of(db).provenance
    revoked = ops.revocation(subject)
    if revoked is not None:
        raise _revoked_error(subject, revoked)
    turn = "decision:%s:%s" % (view["id"], approval_id)
    row = ops.add(subject, full, author, UNBOUND_SESSION, turn,
                  signed_harness.lower(), work_item_id=int(signed_lot))
    if any(row.get(k) != v for k, v in (("actor", author), ("session", UNBOUND_SESSION),
                                         ("turn", turn), ("harness", signed_harness.lower()))):
        raise ProvenanceError("commit already has a different provenance receipt")
    revoked = ops.revocation(subject)
    if revoked is not None:
        raise _revoked_error(subject, revoked)
    return row


def record_historic_commit(db, sha, *, actor: str, harness: str, host: str,
                           families, lot, session: str = "",
                           approval_id: int | None = None,
                           approver: str = "", key_path: str = "",
                           cwd: str | None = None,
                           expires: str | None = None) -> dict:
    """Écrit le reçu `signed-historic:<approbation>` d'un commit antérieur
    aux liaisons de session de son hôte (#8170).

    Le lot est obligatoire : l'attestation dit pourquoi elle est faite. Sans
    signature owner valide, rien n'est écrit ; la première preuve du commit
    fait foi et un reçu révoqué n'est pas ressuscité."""
    from . import work as work_mod
    if lot is None:
        raise ProvenanceError("a historic receipt requires --lot")
    full = resolve_commit(sha, cwd=cwd)
    if full is None:
        raise ProvenanceError(
            "commit %r does not resolve to a commit in %s (fetch it first)"
            % (sha, cwd or os.getcwd()))
    info = _commit_git_identity(cwd, full)
    ident = _historic_identity(
        db, actor=actor, harness=harness, host=host, session=session,
        families=families, commit_ts=info["committer_ts"])
    _refuse_foreign_committer(db, sha=full, cwd=cwd, actor=ident["actor"],
                              info=info)
    item = work_mod.get(db, int(lot))
    if item is None:
        raise ProvenanceError("work item #%s not found" % lot)
    work_item_id = int(item["id"])
    statement = historic_statement(
        commit=full, actor=ident["actor"], session=ident["session"],
        harness=ident["harness"], host=ident["host"], lot=work_item_id)
    digest = hashlib.sha256(statement.encode("utf-8")).hexdigest()
    subject = subject_of_commit(full)
    ops = storage.of(db).provenance
    revoked = ops.revocation(subject)
    if revoked is not None:
        raise _revoked_error(subject, revoked)
    existing = ops.get(subject)
    if existing is not None:
        if (existing["actor"] == ident["actor"]
                and existing["session"] == ident["session"]
                and existing["harness"] == ident["harness"]
                and str(existing["turn"] or "").startswith(HISTORIC_TURN_PREFIX)):
            return dict(existing, recorded=False)
        raise ProvenanceError(
            "%s: already recorded for %s/%s (turn %s): the first proof stands"
            % (subject, existing["actor"], existing["session"],
               str(existing["turn"] or "")[:40]))
    approval_id = _consume_signed_approval(
        db, full=full, statement=statement, digest=digest, kind=HISTORIC_KIND,
        ident=ident, work_item_id=work_item_id, approval_id=approval_id,
        approver=approver, key_path=key_path, expires=expires,
        source="provenance --signed --historic")
    receipt = ops.add(
        subject, full, ident["actor"], ident["session"],
        HISTORIC_TURN_PREFIX + str(approval_id), ident["harness"],
        work_item_id=work_item_id)
    revoked = ops.revocation(subject)
    if revoked is not None:
        raise _revoked_error(subject, revoked)
    if not receipt.get("recorded") and not (
            receipt["actor"] == ident["actor"]
            and receipt["session"] == ident["session"]
            and receipt["harness"] == ident["harness"]
            and str(receipt["turn"] or "") == HISTORIC_TURN_PREFIX + str(approval_id)):
        raise ProvenanceError(
            "%s: already recorded for %s/%s (turn %s): the first proof stands"
            % (subject, receipt["actor"], receipt["session"],
               str(receipt["turn"] or "")[:40]))
    return receipt


def _revocation_identity(db, actor) -> str:
    """Qui révoque, avec la liaison et l'autorité exigées (#6873).

    Un agent agit sous une identité LIÉE (bail ou session, L244) et en son
    nom ; un humain à son terminal dit qui il est (`human:<id>`, L46), puis
    `work.corrector` vérifie le rôle (orchestrateur, conception, auditeur) ou
    l'autorité humaine. Un simple `AGENT_MAIL_NAME`, ou un nom d'agent fourni
    à la main, ne suffit pas : la révocation est définitive et ferme la porte.

    Appelé avant `work.corrector` : celui-ci accepte une identité explicite
    (source `explicit`) pour les corrections ordinaires, pas pour ce retrait
    irréversible."""
    from . import identity as identity_mod
    requested = str(actor or "").strip()
    binding = identity_mod.resolve_binding(getattr(db, "cfg", None), db)
    if binding.name:
        if not binding.ok or binding.source not in identity_mod.BOUND_SOURCES:
            reason = binding.reason or "identity %s is %s, not bound" % (
                binding.name, binding.source)
            raise ProvenanceError(
                "provenance revoke requires a bound session identity (%s)" % reason)
        if requested and requested != binding.name:
            raise ProvenanceError(
                "provenance revoke refused: this session belongs to %s, it does "
                "not act on behalf of %s" % (binding.name, requested))
        return binding.name
    if requested.startswith("human:"):
        return requested
    if os.environ.get("AGENT_MAIL_NAME"):
        raise ProvenanceError(
            "provenance revoke requires a bound session identity "
            "(AGENT_MAIL_NAME is not bound to a live lease or session)")
    if not requested:
        raise ProvenanceError(
            "provenance revoke: say who does it (--actor human:<id>)")
    raise ProvenanceError(
        "provenance revoke refused: %s is not bound on this host (a bound "
        "session acts as itself; a human says --actor human:<id>)" % requested)


def revoke_receipt(db, sha, *, actor: str | None = None, reason: str) -> dict:
    """Révoque définitivement le reçu de commit `sha` (#6873), ou refuse.

    Le geste est séparé de la preuve : la ligne `provenance_receipts` n'est ni
    réécrite ni supprimée, et la révocation garde son acteur, sa date et sa
    raison. `receipt_for_commit` rend ensuite `None` (la porte refuse comme
    pour un auteur inconnu), et les deux chemins d'écriture refusent de
    ressusciter le reçu.

    L'autorité est vérifiée avant toute écriture (B des relectures #6873) :
    la révocation est définitive et ferme la porte, elle n'est donc pas
    ouverte à « n'importe quel agent lié ». `work.corrector` — rôle déclaré,
    `history=False` — autorise un orchestrateur, un agent de conception ou
    l'auditeur ; sans session d'agent, un humain à son terminal dit qui il est
    (`--actor human:<id>`, L46), et l'owner en fait partie. `actor` seul ne
    suffit pas : la liaison (L244) et le rôle sont exigés. `reason` est
    obligatoire et borné : une révocation sans motif n'est pas une trace."""
    from . import work as work_mod
    full = full_sha(sha)
    subject = subject_of_commit(full)
    why = " ".join(str(reason or "").split())
    if not why:
        raise ProvenanceError("a revocation requires a reason")
    if len(why) > 2000:
        raise ProvenanceError(
            "revocation reason is too long (%d characters, 2000 max)" % len(why))
    who = _revocation_identity(db, actor)
    try:
        who = work_mod.corrector(
            getattr(db, "cfg", None), db, who,
            what="provenance revoke", auditor=True, history=False)
    except work_mod.WorkError as exc:
        raise ProvenanceError(str(exc)) from exc
    if not who:
        raise ProvenanceError("a revocation requires a bound actor")
    ops = storage.of(db).provenance
    receipt = ops.get(subject)
    if receipt is None:
        raise ProvenanceError("%s: no provenance receipt" % subject)
    if str(receipt.get("sha") or "").strip().lower() != full:
        raise ProvenanceError(
            "%s: proof records commit %s, not the subject"
            % (subject, receipt.get("sha")))
    row = ops.revoke(subject, full, who, why)
    if row is None:
        raise ProvenanceError(
            "%s: revocation failed (the receipt disappeared meanwhile)" % subject)
    return row


def live_session(db, actor: str, *, harness: str = "") -> str:
    """La session VIVANTE de l'acteur, au registre ; refuse si aucune.

    La preuve nomme la session qui a produit le fait : une session absente ne
    se remplace pas par un identifiant vide. Le harnais attendu est recontrôlé
    contre celui de la session vivante (`registry.live_harness`, #1037) : un
    harnais emprunté ne peut pas signer une preuve sous son étiquette."""
    from . import registry
    row = registry.get(db, actor) or {}
    session = str(row.get("session_id") or "").strip()
    if not session:
        raise ProvenanceError("no live session for %s" % actor)
    if harness:
        live = str(registry.live_harness(row) or "").strip().lower()
        if live and live != str(harness).strip().lower():
            raise ProvenanceError(
                "harness %r does not match the live session of %s (%r)"
                % (harness, actor, live))
    return session


def resolve_commit(value, *, cwd: str | None = None) -> str | None:
    """Le commit complet qu'une abréviation désigne, dans le dépôt sous la main.

    Rend None quand `git` ne résout pas — jamais une supposition : la preuve
    exige le commit complet, et une abréviation ambiguë ou inconnue laisse
    l'origine inconnue. `--end-of-options` borne la valeur : même si elle
    commence par `-`, elle reste une révision, jamais une option de `git`
    (N2 de la relecture Claude de #1465)."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        run = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "--end-of-options",
             text + "^{commit}"],
            capture_output=True, text=True, cwd=cwd or os.getcwd(), timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    sha = (run.stdout or "").strip().lower()
    if run.returncode != 0 or not FULL_SHA.fullmatch(sha):
        return None
    return sha


def _git(cwd: str | None, *args: str) -> str | None:
    """La sortie de `git` sous la main, ou None (échec, git absent)."""
    try:
        run = subprocess.run(["git", *args], capture_output=True, text=True,
                             cwd=cwd or os.getcwd(), timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if run.returncode != 0:
        return None
    return (run.stdout or "").strip()


#: L'attestation de création du hook `pre-commit` vit dans le répertoire git DU
#: worktree (`--absolute-git-dir`) : les hooks sont partagés entre worktrees,
#: l'attestation ne l'est pas.
INTENT_NAME = "ameesh-provenance-intent.json"

#: Le fait de création du hook `post-commit`, à côté de l'attestation : il nomme
#: l'objet né (`sha`, arbre, parents) et reprend l'aléa de l'attestation. Un
#: `reset` ou un `checkout` vers un objet ancien n'en produit pas — la dernière
#: entrée de reflog de HEAD n'est alors pas un `git commit`.
CREATED_NAME = "ameesh-provenance-created.json"

#: Les messages de reflog que SEUL `git commit` écrit pour l'objet qu'il vient
#: de créer : initial, ordinaire, amend, résolution de fusion. `reset`,
#: `checkout`, `merge --no-ff` automatique, `rebase` et `cherry-pick` écrivent
#: d'autres messages (origine inconnue, jamais devinée).
CREATION_RELOG = ("commit:", "commit (initial):", "commit (amend):",
                  "commit (merge):")


def intent_path(cwd: str | None = None) -> str | None:
    """Le chemin de l'attestation de ce worktree, ou None hors dépôt."""
    root = _git(cwd, "rev-parse", "--absolute-git-dir")
    return os.path.join(root, INTENT_NAME) if root else None


def clear_commit_intent(cwd: str | None = None) -> None:
    """Retire l'attestation du worktree (au mieux : absente n'est pas une erreur)."""
    path = intent_path(cwd)
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def prepare_commit_intent(cwd: str | None = None, *, environ=None,
                          actor: str = "", db=None, cfg=None) -> dict | None:
    """Écrit l'attestation du commit qui vient (hook `pre-commit`).

    Elle lie l'identité courante au HEAD et à l'arbre d'où le commit va partir.
    Elle ne bloque jamais un commit : hors tour managé sans session liée
    vérifiable, sans identité ou sans arbre calculable, elle n'est pas écrite
    (et toute attestation précédente est retirée) — le commit naîtra sans
    preuve, son origine restera inconnue. Une base n'est lue que hors tour
    managé, pour retrouver la liaison de session ; c'est le hook `post-commit`
    qui écrit la preuve.
    """
    env = os.environ if environ is None else environ
    path = intent_path(cwd)
    try:
        ident = _identity(env, actor=actor, db=db, cfg=cfg)
    except ProvenanceError:
        ident = None
    tree = _git(cwd, "write-tree") if ident is not None else None
    if path is None or ident is None or not tree:
        if path:
            clear_commit_intent(cwd)
        return None
    intent = {
        "version": 1,
        "actor": ident["actor"],
        "turn": ident["turn"],
        "harness": ident["harness"],
        "session": ident.get("session") or "",
        "head": _git(cwd, "rev-parse", "--verify", "--quiet", "HEAD^{commit}") or "",
        "tree": tree,
        # L'état de reflog AVANT le commit : le fait de création devra constater
        # une entrée NOUVELLE (un commit qui n'apporte rien au reflog n'a pas
        # créé d'objet dans ce tour).
        "reflog": list(_head_reflog(cwd) or []),
        "nonce": secrets.token_hex(16),
    }
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(intent, fh, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError:
        return None
    return intent


def read_commit_intent(cwd: str | None = None) -> dict | None:
    """L'attestation en cours de ce worktree, ou None si absente ou illisible."""
    path = intent_path(cwd)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("actor", "turn", "harness", "head", "tree", "nonce"):
        if not isinstance(data.get(key), str):
            return None
    return data


def _parents(cwd: str | None, sha: str) -> list[str] | None:
    """Les parents du commit, ou None s'il ne se lit pas."""
    out = _git(cwd, "rev-list", "--parents", "-n", "1", sha)
    if out is None:
        return None
    fields = out.split()
    if not fields or fields[0] != sha:
        return None
    return fields[1:]


def _attests_creation(cwd: str | None, commit: str, intent: dict) -> bool:
    """Le commit est-il exactement la création annoncée par l'attestation ?

    Structurel, jamais temporel : le commit part du HEAD attesté (commit posé
    dessus, y compris une fusion en cours résolue par `git commit`), ou en est
    la réécriture (amend : mêmes parents que le HEAD attesté), et porte l'arbre
    attesté. Le commit attesté lui-même n'est jamais sa propre création."""
    parents = _parents(cwd, commit)
    if parents is None:
        return False
    tree = _git(cwd, "rev-parse", "%s^{tree}" % commit)
    if not tree or tree != intent["tree"]:
        return False
    head = intent["head"]
    if not head:
        return not parents
    if commit == head:
        return False
    head_parents = _parents(cwd, head)
    if head_parents is None:
        return False
    if parents and parents[0] == head:
        return True
    # amend/rewrite : le commit remplace le HEAD attesté, il en reprend les parents
    return parents == head_parents


def _same_identity(row, identity: dict) -> bool:
    return (row["actor"] == identity["actor"] and row["session"] == identity["session"]
            and row["turn"] == identity["turn"] and row["harness"] == identity["harness"])


def created_path(cwd: str | None = None) -> str | None:
    """Le chemin du fait de création de ce worktree, ou None hors dépôt."""
    root = _git(cwd, "rev-parse", "--absolute-git-dir")
    return os.path.join(root, CREATED_NAME) if root else None


def clear_commit_creation(cwd: str | None = None) -> None:
    """Retire le fait de création du worktree (au mieux : absent n'est pas une erreur)."""
    path = created_path(cwd)
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def read_commit_creation(cwd: str | None = None) -> dict | None:
    """Le fait de création en cours de ce worktree, ou None si absent ou illisible."""
    path = created_path(cwd)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("actor", "turn", "harness", "sha", "tree", "nonce"):
        if not isinstance(data.get(key), str):
            return None
    parents = data.get("parents")
    if not isinstance(parents, list) or any(not isinstance(p, str) for p in parents):
        return None
    return data


def _head_reflog(cwd: str | None = None) -> tuple[str, str] | None:
    """(sha, message) de la dernière entrée de reflog de HEAD, ou None."""
    out = _git(cwd, "reflog", "-1", "--format=%H%x00%gs", "HEAD")
    if not out or "\x00" not in out:
        return None
    sha, _, message = out.partition("\x00")
    return sha.strip().lower(), message.strip()


def prepare_commit_creation(cwd: str | None = None, *, environ=None,
                            actor: str = "", db=None, cfg=None) -> dict | None:
    """Écrit le fait de création de l'objet qui vient de naître (hook `post-commit`).

    Il lie le tour courant à l'objet créé : `sha`, arbre et parents de HEAD,
    repris de la dernière entrée de reflog — qui doit être un `git commit` de
    CE HEAD. Un `reset`/`checkout` vers un objet ancien, un `merge --no-ff`
    automatique, un `rebase` ou un `cherry-pick` écrivent un autre message :
    aucun fait de création n'est écrit, et `record_commit` refusera l'objet.

    Il exige l'attestation `pre-commit` du MÊME tour (même aléa repris) et une
    entrée de reflog **nouvelle** par rapport à celle que l'attestation
    portait : un HEAD inchangé, qui portait déjà son `commit:` d'un tour
    antérieur, n'est pas une création. Sans ces deux conditions, rien n'est
    écrit. Ne bloque jamais un commit ; aucune base n'est requise (c'est
    `record_commit` qui écrit la preuve). Hors tour, une base peut être
    fournie pour retrouver la liaison de session ; sans elle, rien n'est
    constaté."""
    env = os.environ if environ is None else environ
    path = created_path(cwd)
    if path is None:
        return None
    try:
        ident = _identity(env, actor=actor, db=db, cfg=cfg)
    except ProvenanceError:
        return None
    intent = read_commit_intent(cwd)
    if intent is None or (intent["actor"], intent["turn"], intent["harness"]) != (
            ident["actor"], ident["turn"], ident["harness"]):
        return None
    head = _git(cwd, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    reflog = _head_reflog(cwd)
    before = intent.get("reflog")
    before = tuple(before) if isinstance(before, list) and len(before) == 2 else None
    if not head or reflog is None or reflog[0] != head \
            or not reflog[1].startswith(CREATION_RELOG) or reflog == before:
        return None
    parents = _parents(cwd, head)
    tree = _git(cwd, "rev-parse", "%s^{tree}" % head)
    if parents is None or not tree:
        return None
    creation = {
        "version": 1,
        "actor": ident["actor"],
        "turn": ident["turn"],
        "harness": ident["harness"],
        "session": ident.get("session") or "",
        "sha": head,
        "tree": tree,
        "parents": parents,
        "nonce": intent["nonce"],
    }
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(creation, fh, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError:
        return None
    return creation


def proof_for_current_turn(db, *, actor: str = "", sha: str = "",
                           cwd: str | None = None, required: bool = False) -> dict | None:
    """L'identité exacte du tour courant, ou None si le fait n'y est pas déclaré.

    None couvre ces cas, tous « origine inconnue » : ni tour managé
    (`AMEESH_TURN_ID` absent) ni session liée vérifiable, pas de session vivante
    au registre pour l'acteur d'un tour, un `sha` déclaré qui n'est pas une
    abréviation hexadécimale (`HEAD`, nom de branche), ou un `sha` hexadécimal
    que le dépôt ne résout pas. Un jalon hors tour — ou dont le `sha` n'est pas
    un commit lisible — s'écrit donc sans preuve, jamais avec une preuve que
    `receipt_for_milestone` devrait ensuite refuser à jamais (N1 de la
    relecture Claude de #1465). Une session liée écrit un reçu à `turn`
    synthétique (`session:<id>`), jamais un faux tour managé.

    `required` (#3104) refuse ces cas par une `ProvenanceError` qui en nomme
    la cause : un verdict de tour managé ne doit jamais réussir sans reçu.
    Les gels et les déclarations hors tour gardent le comportement facultatif.
    """
    try:
        ident = capture(actor=actor, families=compiled_families(db), db=db)
        if "session" not in ident:
            # Tour managé : la session est celle du registre vivant. Une session
            # liée porte déjà la sienne, vérifiée par sa liaison.
            ident["session"] = live_session(db, ident["actor"],
                                            harness=ident["harness"])
    except ProvenanceError:
        if required:
            raise
        return None
    declared = str(sha or "").strip().lower()
    if declared:
        # La preuve porte le commit COMPLET, mais le fait (`work_item_milestones`)
        # garde le sha DÉCLARÉ : `receipt_for_milestone` les compare et refuse
        # une valeur non hexadécimale. On n'écrit donc aucune preuve pour un nom
        # symbolique — le jalon reste lisible, son origine inconnue.
        if not ABBREV.fullmatch(declared):
            if required:
                raise ProvenanceError("commit id expected, got %r" % sha)
            return None
        full = resolve_commit(declared, cwd=cwd)
        if full is None:
            if required:
                raise ProvenanceError(
                    "sha %s does not resolve to a commit in %s; "
                    "pass --repo <clone> pointing to the repository holding this commit"
                    % (declared, cwd or os.getcwd()))
            return None
        ident["sha"] = full
    else:
        ident["sha"] = ""
    return ident


def _commit_git_identity(cwd, sha: str) -> dict:
    """L'auteur et le committer Git d'un commit, avec leurs instants."""
    out = _git(cwd, "log", "-1", "--format=%ae%x1f%at%x1f%ce%x1f%ct", sha)
    if not out:
        raise ProvenanceError(
            "commit %s cannot be read in %s" % (sha[:12], cwd or os.getcwd()))
    fields = str(out).split("\x1f")
    if len(fields) != 4:
        raise ProvenanceError("commit %s has an unreadable identity" % sha[:12])
    try:
        author_ts = float(fields[1].strip())
        committer_ts = float(fields[3].strip())
    except ValueError as exc:
        raise ProvenanceError(
            "commit %s has an unreadable date" % sha[:12]) from exc
    return {"author": fields[0].strip().lower(), "author_ts": author_ts,
            "committer": fields[2].strip().lower(), "committer_ts": committer_ts}


def _refuse_foreign_committer(db, *, sha: str, cwd, actor: str,
                             info: dict | None = None) -> dict:
    """Refuse un commit créé par un AUTRE agent enregistré (#7719, #7741).

    Seul le committer est contrôlé : l'auteur Git peut être celui d'un autre
    agent — un relecteur qui réécrit un commit conserve l'auteur —, et un
    committer hors registre (une session native, `codex-pc`) ne contredit pas
    la liaison. Un committer d'agent enregistré différent de l'acteur, lui,
    dit que l'objet a été créé par quelqu'un d'autre : la session ne peut pas
    se l'approprier. La voie signée applique le même refus (#7741), avec
    l'acteur historique retenu par la liaison.

    `info`, quand l'appelant l'a déjà lu (`_commit_git_identity`), évite une
    seconde lecture de git sans changer le contrôle."""
    from . import identity as identity_mod
    from . import registry
    info = info or _commit_git_identity(cwd, sha)
    other = identity_mod.agent_of_git_email(info["committer"], info["committer_ts"])
    if other and registry.get(db, other) and not _same_agent_identity(db, other, actor):
        raise ProvenanceError(
            "commit %s was committed by %s, not by %s: a session cannot record "
            "another agent's commit" % (sha[:12], other, actor))
    return info


def _carried_by_a_ref(cwd, sha: str) -> bool:
    """Le commit est-il porté par une ref locale (ou ancêtre de HEAD) ?"""
    if _git(cwd, "for-each-ref", "--contains", sha, "--count=1",
            "--format=%(refname)"):
        return True
    head = resolve_commit("HEAD", cwd=cwd)
    if not head:
        return False
    try:
        run = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, head],
            cwd=cwd or os.getcwd(), capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return run.returncode == 0


def record_commit(db, sha, *, identity: dict, work_item_id: int | None = None,
                  cwd: str | None = None) -> dict:
    """Écrit la preuve exacte d'un commit créé dans ce tour, ou refuse.

    C'est le point d'écriture du hook `post-commit` : l'identité vient du tour
    courant (jamais de l'appelant). Trois bornes : le commit est **HEAD du
    dépôt sous la main**, son committer est l'acteur du tour
    (`<acteur>@ameesh.invalid`, posé par le runner), et il est **attesté comme
    création de ce tour** par la paire de hooks — l'attestation `pre-commit`
    (identité du tour, HEAD et arbre de départ, aléa) et le fait de création
    `post-commit` (l'objet né), liés par le même aléa ; les deux sont consommés
    par l'écriture. Un objet seulement restauré par `reset`/`checkout`, même
    committé par le même agent, n'a pas de fait de création : son origine reste
    inconnue (écart cx3, 15/10 04:37 ; B1 cx2/Codex, 15/10 12:12), jamais
    réattribuée au nouveau tour.

    #7719 : une identité de **session liée** (source `session`) ne porte pas
    le committer `<agent>@ameesh.invalid` — une session native commite sous
    l'identité Git de son harnais (`codex-pc` par exemple). La liaison est
    alors l'identité : on remplace le contrôle du committer par le refus d'un
    committer qui serait un AUTRE agent enregistré. L'attestation de création
    reste exigée, elle, dans les deux cas.

    Une preuve déjà écrite pour ce commit n'est pas réécrite : une identité
    différente est une erreur."""
    full = full_sha(sha) if FULL_SHA.fullmatch(str(sha or "").strip().lower()) \
        else resolve_commit(sha, cwd=cwd)
    if full is None:
        raise ProvenanceError("commit %r does not resolve to a full commit" % (sha,))
    head = resolve_commit("HEAD", cwd=cwd)
    if head is None or head != full:
        raise ProvenanceError(
            "only the current worktree HEAD can be recorded (HEAD is %s, not %s)"
            % ((head or "?")[:12], full[:12]))
    if identity.get("source") == "session":
        info = _refuse_foreign_committer(db, sha=full, cwd=cwd,
                                         actor=identity["actor"])
        # B1 #7719 : la voie des hooks applique la même garde d'intervalle que
        # la voie explicite. Le commit doit être HEAD (donc porté par une réf)
        # ET fait pendant une liaison de la session à cet agent.
        intervals = identity.get("binding_intervals") or ()
        if not _binding_covers(intervals, info["committer_ts"]):
            raise ProvenanceError(
                "commit %s was committed on %s, outside every interval where "
                "session %s was bound to %s: refused"
                % (full[:12], _at_text(info["committer_ts"]),
                   identity["session"], identity["actor"]))
    else:
        from .identity import GIT_EMAIL_DOMAIN
        committer = subprocess.run(
            ["git", "log", "-1", "--format=%ce", full], capture_output=True,
            text=True, cwd=cwd or os.getcwd(), timeout=20)
        email = (committer.stdout or "").strip().lower()
        expected = ("%s@%s" % (identity["actor"], GIT_EMAIL_DOMAIN)).lower()
        if committer.returncode != 0 or email != expected:
            raise ProvenanceError(
                "commit %s was not committed by %s (committer %r)"
                % (full[:12], identity["actor"], email or "?"))
    subject = subject_of_commit(full)
    ops = storage.of(db).provenance
    revoked = ops.revocation(subject)
    if revoked is not None:
        # #6873 : une révocation est définitive ; un nouveau tour sur le même
        # objet ne rouvre pas la preuve.
        raise _revoked_error(subject, revoked)
    existing = ops.get(subject)
    if existing is not None:
        # La preuve est déjà écrite : rejouer la même identité ne réécrit rien
        # (l'attestation a été consommée par la première écriture).
        if not _same_identity(existing, identity):
            raise ProvenanceError(
                "%s: already recorded for %s/%s, not %s/%s"
                % (subject, existing["actor"], existing["turn"],
                   identity["actor"], identity["turn"]))
        return dict(existing, recorded=False)
    intent = read_commit_intent(cwd)
    if intent is None:
        raise ProvenanceError(
            "no creation attestation for %s: only a commit created in this turn"
            " can be recorded — install the hooks before committing (`ameesh"
            " provenance install --repo <clone>`), or record a commit of a"
            " bound session with `ameesh provenance record --session <id>"
            " --commit <sha>` (#7719, #10485)" % full[:12])
    if (intent["actor"] != identity["actor"] or intent["turn"] != identity["turn"]
            or intent["harness"] != identity["harness"]):
        raise ProvenanceError(
            "creation attestation of %s/%s/%s is not from this turn (%s/%s/%s)"
            % (intent["actor"], intent["turn"][:8], intent["harness"],
               identity["actor"], identity["turn"][:8], identity["harness"]))
    creation = read_commit_creation(cwd)
    if creation is None:
        raise ProvenanceError(
            "no creation record for %s: a restored object is not a creation"
            " of this turn" % full[:12])
    if (creation["actor"] != identity["actor"] or creation["turn"] != identity["turn"]
            or creation["harness"] != identity["harness"]):
        raise ProvenanceError(
            "creation record of %s/%s/%s is not from this turn (%s/%s/%s)"
            % (creation["actor"], creation["turn"][:8], creation["harness"],
               identity["actor"], identity["turn"][:8], identity["harness"]))
    if creation["sha"] != full:
        raise ProvenanceError(
            "creation record names %s, not %s: a restored object is not a creation"
            % (creation["sha"][:12], full[:12]))
    if creation["nonce"] != intent["nonce"]:
        raise ProvenanceError(
            "creation record and attestation of %s do not come from the same gesture"
            % full[:12])
    parents = _parents(cwd, full)
    tree = _git(cwd, "rev-parse", "%s^{tree}" % full)
    if parents is None or tree != creation["tree"] or parents != creation["parents"]:
        raise ProvenanceError(
            "creation record does not describe commit %s" % full[:12])
    if not _attests_creation(cwd, full, intent):
        raise ProvenanceError(
            "commit %s is not the creation attested for this turn" % full[:12])
    row = ops.add(subject, full, identity["actor"], identity["session"],
                  identity["turn"], identity["harness"], work_item_id=work_item_id)
    if not row["recorded"] and not _same_identity(row, identity):
        raise ProvenanceError(
            "%s: already recorded for %s/%s, not %s/%s"
            % (subject, row["actor"], row["turn"], identity["actor"], identity["turn"]))
    clear_commit_intent(cwd)
    clear_commit_creation(cwd)
    return row


def record_session_commit(db, sha, *, session: str, harness: str = "",
                          families, lot=None, cwd: str | None = None,
                          cfg=None) -> dict:
    """#7719 : écrit la provenance d'un commit poussé depuis une session liée.

    Une session native (Codex du poste) ne descend pas forcément du processus
    lié et ne commite pas sous `<agent>@ameesh.invalid` : la paire de hooks
    peut ne rien attester, et `record_commit` refuse un committer hors
    `<agent>@ameesh.invalid`. La liaison `ameesh mail bind`, elle, dit déjà
    (agent, harnais, hôte, session). Cette fonction écrit le reçu à partir de
    cette liaison, sans signature owner commit par commit.

    Ce n'est pas une preuve d'ascendance : c'est une **déclaration de la
    session liée**, au même titre que la voie par hooks (#3985). Elle est
    bornée par ce que le dépôt et la base permettent de contredire :

    * la session doit avoir une liaison ACTIVE sur cet hôte, sous un agent
      `externe` au registre, sans bail vivant, et un harnais admis par le
      canon (#7004) ; si la liaison porte un PID, le processus appelant doit
      en descendre (L46/L63) ; une liaison à `veille` est refusée (#7725 :
      identité d'émission sans boîte lue, elle ne donne pas d'identité) ;
    * le commit doit avoir été **fait pendant une liaison de cette session à
      cet agent** (date de committer, tolérance d'une seconde aux bornes) :
      liaison active (`t >= created_ts`) ou liaison révoquée dont l'intervalle
      contient `t`. L'intervalle d'un AUTRE agent ne compte pas : une session
      reliée à X, puis à Y, puis de nouveau à X ne réclame pas sous X un
      commit de l'époque Y (B1 des deux relecteurs du gel 43280). Un commit
      fait sous `veille` (liaison refusée, #7725) n'est couvert par aucune
      liaison à l'agent : il relève de l'attestation owner, pas d'une
      réparation ;
    * il doit être **porté par une ref locale** (ou être ancêtre de HEAD) :
      un objet pendant n'est pas un commit poussé ;
    * son **committer ne peut pas être un autre agent enregistré** : la
      session ne s'approprie pas le commit d'un tiers ; un committer hors
      registre (l'identité Git native du harnais) est admis ;
    * une preuve déjà écrite fait foi : une autre identité est refusée, et
      une preuve révoquée n'est jamais ressuscitée.

    Limite dite : sans PID, le processus n'est pas prouvé descendant de la
    session — la liaison est une déclaration humaine, et la CLI atteste pour
    elle. C'est le prix d'une session native ; l'owner qui veut la borne plus
    forte re-lie avec `--pid` quand le harnais le permet."""
    from . import config as config_mod
    from . import session_bindings
    from . import work as work_mod
    cfg = cfg or getattr(db, "cfg", None) or config_mod.load()
    full = resolve_commit(sha, cwd=cwd)
    if full is None:
        raise ProvenanceError(
            "commit %r does not resolve to a commit in %s (fetch it first)"
            % (sha, cwd or os.getcwd()))
    row = active_binding(db, cfg, session=session, harness=harness)
    ident = _binding_identity(db, row, cfg=cfg, families=families)
    subject = subject_of_commit(full)
    ops = storage.of(db).provenance
    revoked = ops.revocation(subject)
    if revoked is not None:
        raise _revoked_error(subject, revoked)
    existing = ops.get(subject)
    if existing is not None:
        if _same_identity(existing, ident):
            return dict(existing, recorded=False)
        raise ProvenanceError(
            "%s: already recorded for %s/%s, not %s/%s"
            % (subject, existing["actor"], existing["turn"],
               ident["actor"], ident["turn"]))
    if row.get("pid"):
        # La liaison porte un PID : la voie explicite ne le contourne pas.
        # `for_hook` vérifie l'ascendance ET que le PID est le même processus
        # (heure de démarrage, L46/L63) ; un OS qui ne sait pas le dire refuse.
        _, why = session_bindings.for_hook(
            cfg, db, ident["harness"], ident["session"])
        if why:
            raise ProvenanceError(
                "session %s carries pid %s, but this process is not its "
                "descendant (%s): record from the linked session"
                % (ident["session"], row.get("pid"), why))
    info = _refuse_foreign_committer(db, sha=full, cwd=cwd, actor=ident["actor"])
    if not _binding_covers(ident.get("binding_intervals") or (),
                           info["committer_ts"]):
        raise ProvenanceError(
            "commit %s was committed on %s, outside every interval where "
            "session %s was bound to %s: refused"
            % (full[:12], _at_text(info["committer_ts"]), ident["session"],
               ident["actor"]))
    if not _carried_by_a_ref(cwd, full):
        raise ProvenanceError(
            "commit %s is not carried by a local ref (or HEAD): only a pushed "
            "commit can be recorded by a session" % full[:12])
    work_item_id = None
    if lot is not None:
        item = work_mod.get(db, int(lot))
        if item is None:
            raise ProvenanceError("work item #%s not found" % lot)
        work_item_id = int(item["id"])
    receipt = ops.add(subject, full, ident["actor"], ident["session"],
                      ident["turn"], ident["harness"],
                      work_item_id=work_item_id)
    if not receipt.get("recorded") and not _same_identity(receipt, ident):
        raise ProvenanceError(
            "%s: already recorded for %s/%s, not %s/%s"
            % (subject, receipt["actor"], receipt["turn"],
               ident["actor"], ident["turn"]))
    return receipt


#: les hooks posés par `ameesh provenance install` — ils ne bloquent JAMAIS un
#: commit : sans identité prouvable (tour managé ou session liée), sans base ou
#: sans ameesh, ils sortent 0. `pre-commit` atteste le commit qui vient
#: (identité, HEAD et arbre de départ) ; `post-commit` constate le fait de
#: création de l'objet né, puis écrit la preuve en consommant les deux. Ils
#: n'exigent pas `AMEESH_TURN_ID` : la commande cherche la liaison de session
#: quand le tour manque (#3985).
#:
#: Chaque hook porte une ligne de signature EXACTE : `_install_one` ne reconnaît
#: un hook comme le nôtre que sur cette ligne entière (ou sur un contenu
#: identique), jamais sur la seule mention « ameesh #1465 » — un hook étranger
#: qui la cite ne doit pas être écrasé (N4 de la relecture Claude de #1465).
PRE_COMMIT_MARK = "# ameesh #1465 — attestation de creation du commit, avant qu'il naisse."
POST_COMMIT_MARK = "# ameesh #1465 — fait de creation de l'objet ne, puis preuve d'origine."
PRE_COMMIT_HOOK = """#!/bin/sh
# ameesh #1465 — attestation de creation du commit, avant qu'il naisse.
# Ne bloque jamais un commit : sans preuve possible ou sans ameesh, sort 0.
command -v ameesh >/dev/null 2>&1 || exit 0
ameesh provenance intent >/dev/null 2>&1 || exit 0
exit 0
"""

HOOK = """#!/bin/sh
# ameesh #1465 — fait de creation de l'objet ne, puis preuve d'origine.
# Ne bloque jamais un commit : sans preuve possible ou sans base, sort 0.
command -v ameesh >/dev/null 2>&1 || exit 0
ameesh provenance created >/dev/null 2>&1
ameesh provenance record --commit HEAD --quiet >/dev/null 2>&1 || exit 0
exit 0
"""


def _install_one(path: str, content: str, marker: str) -> dict:
    """Pose un hook ; un hook ÉTRANGER n'est jamais écrasé.

    Un hook est le nôtre s'il est identique au contenu courant, ou s'il porte
    la ligne de signature `marker` à l'identique (les hooks d'une version
    antérieure la portent déjà : la mise à jour reste possible). Une simple
    sous-chaîne « ameesh #1465 » ne suffit pas."""
    name = os.path.basename(path)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                current = fh.read()
        except OSError as exc:
            return {"path": path, "installed": False,
                    "reason": "cannot read the existing %s hook: %s" % (name, exc)}
        if current != content and marker not in {
                line.strip() for line in current.splitlines()}:
            return {"path": path, "installed": False,
                    "reason": "a foreign %s hook is already installed" % name}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(path, 0o755)
    except OSError as exc:
        return {"path": path, "installed": False,
                "reason": "cannot install the %s hook: %s" % (name, exc)}
    return {"path": path, "installed": True, "reason": "installed"}


def install_hook(repo: str) -> dict:
    """Pose la paire `pre-commit`/`post-commit` dans le dépôt `repo`.

    Idempotent : un hook absent ou déjà le nôtre est (ré)écrit ; un hook
    ÉTRANGER n'est jamais écrasé — on le signale, l'agent décide. `installed`
    n'est vrai que si les DEUX hooks sont les nôtres : une preuve exacte a
    besoin de l'attestation de création et de son écriture. Rend
    `{"path", "installed", "reason", "hooks"}`.

    Le répertoire est celui que Git utilise réellement (`git rev-parse
    --git-path hooks`), donc `core.hooksPath` est suivi : poser les hooks dans
    `<git-common-dir>/hooks` quand `core.hooksPath` pointe ailleurs les rendrait
    muets tout en annonçant `installed=True` (N3 de la relecture Claude de
    #1465)."""
    repo = os.path.abspath(repo)
    hooks = _git(repo, "rev-parse", "--path-format=absolute",
                 "--git-path", "hooks")
    if not hooks:
        # git < 2.31 ne connaît pas --path-format : le chemin peut être relatif
        # au dépôt.
        hooks = _git(repo, "rev-parse", "--git-path", "hooks")
        if hooks and not os.path.isabs(hooks):
            hooks = os.path.join(repo, hooks)
    if not hooks:
        return {"path": "", "installed": False, "hooks": {},
                "reason": "not a git repository: %s" % (repo,)}
    out = {}
    for name, content, marker in (
            ("pre-commit", PRE_COMMIT_HOOK, PRE_COMMIT_MARK),
            ("post-commit", HOOK, POST_COMMIT_MARK)):
        out[name] = _install_one(os.path.join(hooks, name), content, marker)
    blocked = [name for name, row in out.items() if not row["installed"]]
    return {
        "path": out["post-commit"]["path"],
        "installed": not blocked,
        "hooks": out,
        "reason": "" if not blocked else "; ".join(
            "%s: %s" % (name, out[name]["reason"]) for name in blocked),
    }


def _connect():
    from . import config as config_mod, db as db_mod
    cfg = config_mod.load()
    db = db_mod.connect(cfg)
    db_mod.require_schema(db)
    return db


def _hook_db():
    """La base des hooks hors tour, ou None (hook muet, jamais bloquant).

    Un tour managé n'en a pas besoin : l'identité vient de l'environnement.
    Hors tour (session liée), la liaison ne se lit qu'en base ; une base
    absente ou illisible rend None et le hook n'atteste rien, comme avant."""
    if os.environ.get("AMEESH_TURN_ID"):
        return None
    try:
        return _connect()
    except Exception:  # noqa: BLE001 - hook non bloquant
        return None


def build_parser():
    import argparse
    parser = argparse.ArgumentParser(
        prog="ameesh provenance",
        description="#1465 : preuves exactes d'origine d'un commit et d'un jalon.")
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="record the exact origin of a commit")
    rec.add_argument("--commit", default="", help="commit id (HEAD accepted)")
    rec.add_argument("--range", default="",
                     help="commit range A..B pushed from a linked session (#7719)")
    rec.add_argument("--lot", type=int, default=None, help="attach to a work item")
    rec.add_argument("--quiet", action="store_true")
    rec.add_argument("--json", action="store_true")
    # #4485/#7741 : provenance hors runner, attestée par une clé owner, sur la
    # liaison qui a porté la session (le commit peut être hors de HEAD). Les
    # champs sont signés ensemble.
    rec.add_argument("--signed", action="store_true",
                     help="owner-signed provenance, outside a managed turn")
    # #8170 : un commit antérieur à toute liaison de session de son hôte.
    rec.add_argument("--historic", action="store_true",
                     help="with --signed: commit older than the host's first "
                          "session binding (author human:<id> or agent+harness)")
    rec.add_argument("--actor", default="", help="signed actor (external agent)")
    rec.add_argument("--session", default="",
                     help="signed session id, or the linked session (#7719)")
    rec.add_argument("--harness", default="",
                     help="harness of the session (claude|codex|deepseek)")
    rec.add_argument("--host", default="", help="host where the signed session ran")
    rec.add_argument("--repo", default=".", help="repository holding the commit")
    rec.add_argument("--key", default="",
                     help="owner private key file to sign now (0600, /dev/stdin allowed)")
    rec.add_argument("--as", dest="as_agent", default="",
                     help="owner key holder name (with --key)")
    rec.add_argument("--approval", type=int, default=None,
                     help="already-signed approval id (instead of --key)")
    rec.add_argument("--expires", default=None,
                     help="lifetime of the approval created with --key (24h default)")
    stmt = sub.add_parser(
        "statement",
        help="print the canonical signed statement and its digest (#4485)")
    stmt.add_argument("--commit", required=True)
    stmt.add_argument("--actor", required=True)
    stmt.add_argument("--historic", action="store_true",
                      help="the historic statement (#8170)")
    stmt.add_argument("--session", default="")
    stmt.add_argument("--harness", default="")
    stmt.add_argument("--host", required=True)
    stmt.add_argument("--lot", type=int, default=None)
    stmt.add_argument("--json", action="store_true")
    inst = sub.add_parser("install", help="install the provenance hooks")
    inst.add_argument("--repo", default=".", help="repository (default: cwd)")
    inst.add_argument("--json", action="store_true")
    att = sub.add_parser("intent",
                         help="write the creation attestation (pre-commit hook)")
    att.add_argument("--json", action="store_true")
    cre = sub.add_parser("created",
                         help="write the creation record of the new object"
                              " (post-commit hook)")
    cre.add_argument("--json", action="store_true")
    show = sub.add_parser("show", help="read the receipt, or nothing if unknown")
    show.add_argument("--commit", default="")
    show.add_argument("--milestone", type=int, default=None)
    show.add_argument("--json", action="store_true")
    # #6873 : retirer une preuve reconnue fausse, sans la réécrire.
    rev = sub.add_parser(
        "revoke", help="revoke a commit provenance receipt (#6873)")
    rev.add_argument("--commit", required=True, help="full commit id")
    rev.add_argument("--reason", required=True, help="why the receipt is withdrawn")
    rev.add_argument("--actor", default="",
                     help="human:<id> at a terminal; a bound session acts as itself")
    rev.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    import json
    import sys
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "statement":
        fields = dict(commit=args.commit, actor=args.actor, session=args.session,
                      harness=args.harness, host=args.host, lot=args.lot)
        if args.historic:
            # le texte signé nomme le harnais tel que la voie l'écrira
            if args.actor.strip().lower().startswith(HUMAN_ACTOR_PREFIX):
                fields["harness"] = fields["harness"] or HUMAN_HARNESS
            if args.lot is None:
                print("provenance refused: a historic statement requires --lot",
                      file=sys.stderr)
                return 1
        elif not (args.session and args.harness):
            print("error: the signed statement requires --session and --harness",
                  file=sys.stderr)
            return 2
        try:
            text = (historic_statement if args.historic else signed_statement)(**fields)
            digest = (historic_digest if args.historic else signed_digest)(**fields)
        except ProvenanceError as exc:
            print("provenance refused: %s" % exc, file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"statement": text, "digest": digest}))
        else:
            print("statement: %s" % text)
            print("digest   : %s" % digest)
        return 0
    if args.command == "install":
        out = install_hook(args.repo)
        if args.json:
            print(json.dumps(out))
        elif out["installed"]:
            print("provenance hooks installed: pre-commit %s, post-commit %s"
                  % (out["hooks"]["pre-commit"]["path"],
                     out["hooks"]["post-commit"]["path"]))
        else:
            print("provenance hooks NOT installed: %s" % out["reason"],
                  file=sys.stderr)
        return 0 if out["installed"] else 1
    if args.command == "intent":
        # Aucune base sous tour managé ; hors tour, la liaison de session se
        # lit en base. Le hook ne bloque jamais un commit.
        db = _hook_db()
        try:
            attestation = prepare_commit_intent(db=db)
        finally:
            if db is not None:
                db.close()
        if args.json:
            print(json.dumps(attestation, sort_keys=True))
        return 0
    if args.command == "created":
        db = _hook_db()
        try:
            creation = prepare_commit_creation(db=db)
        finally:
            if db is not None:
                db.close()
        if args.json:
            print(json.dumps(creation, sort_keys=True))
        return 0
    db = _connect()
    try:
        if args.command == "record" and args.signed:
            refusal = approval_writer_refusal(db)
            if refusal:
                print("error: %s" % refusal, file=sys.stderr)
                return 2
        if args.command == "record" and args.historic:
            if not args.signed:
                print("error: --historic requires --signed", file=sys.stderr)
                return 2
            if not (args.commit and args.host and args.lot is not None
                    and (args.actor or (args.approval is not None and not args.session))):
                print("error: --signed --historic requires --commit, --host, "
                      "--lot, and either --actor or a decision approval", file=sys.stderr)
                return 2
            if bool(args.key) == (args.approval is not None):
                print("error: --signed requires exactly one of --key or --approval",
                      file=sys.stderr)
                return 2
            approval = (storage.of(db).approvals.get(args.approval)
                        if args.approval is not None and not args.session else None)
            if approval and str(approval.get("consumed_by") or "").startswith("decision:"):
                row = record_decision_commit(
                    db, args.commit, actor=args.actor, harness=args.harness,
                    host=args.host, families=compiled_families(db), lot=args.lot,
                    approval_id=args.approval, cwd=os.path.abspath(args.repo))
            else:
                row = record_historic_commit(
                    db, args.commit, actor=args.actor, harness=args.harness,
                    host=args.host, session=args.session,
                    families=compiled_families(db), lot=args.lot,
                    approval_id=args.approval, approver=args.as_agent,
                    key_path=args.key, cwd=os.path.abspath(args.repo),
                    expires=args.expires)
            if args.json:
                print(json.dumps(row, default=str))
            elif not args.quiet:
                print("provenance recorded (signed, historic): %s by %s/%s on %s, turn %s"
                      % (row["subject"], row["actor"], row["harness"],
                         args.host, row["turn"]))
            return 0
        if args.command == "record" and args.signed:
            if not args.commit:
                print("error: --signed requires --commit", file=sys.stderr)
                return 2
            if not (args.actor and args.session and args.harness and args.host):
                print("error: --signed requires --actor, --session, --harness "
                      "and --host", file=sys.stderr)
                return 2
            if bool(args.key) == (args.approval is not None):
                print("error: --signed requires exactly one of --key or --approval",
                      file=sys.stderr)
                return 2
            row = record_signed_commit(
                db, args.commit, actor=args.actor, session=args.session,
                harness=args.harness, host=args.host,
                families=compiled_families(db), lot=args.lot,
                approval_id=args.approval, approver=args.as_agent,
                key_path=args.key, cwd=os.path.abspath(args.repo),
                expires=args.expires)
            if args.json:
                print(json.dumps(row, default=str))
            elif not args.quiet:
                print("provenance recorded (signed): %s by %s in %s, turn %s"
                      % (row["subject"], row["actor"], row["session"],
                         row["turn"]))
            return 0
        if args.command == "record" and args.session:
            # #7719 : le reçu d'une session liée, sans signature owner commit
            # par commit. L'acteur vient de la liaison, jamais de --actor.
            if args.actor:
                print("error: a session record takes its actor from the binding; "
                      "--actor belongs to --signed", file=sys.stderr)
                return 2
            if bool(args.commit) == bool(args.range):
                print("error: exactly one of --commit or --range is required "
                      "with --session", file=sys.stderr)
                return 2
            repo = os.path.abspath(args.repo)
            if args.range:
                listed = _git(repo, "rev-list", "--reverse", args.range)
                if listed is None:
                    print("error: --range %r does not resolve in %s"
                          % (args.range, repo), file=sys.stderr)
                    return 2
                commits = [line.strip() for line in listed.splitlines()
                           if line.strip()]
                if not commits:
                    print("error: --range %r selects no commit" % args.range,
                          file=sys.stderr)
                    return 2
            else:
                commits = [args.commit]
            families = compiled_families(db)
            rows = [
                record_session_commit(
                    db, sha, session=args.session, harness=args.harness,
                    families=families, lot=args.lot, cwd=repo,
                    cfg=getattr(db, "cfg", None))
                for sha in commits
            ]
            if args.json:
                print(json.dumps(rows if len(rows) > 1 else rows[0], default=str))
            elif not args.quiet:
                for row in rows:
                    print("provenance recorded (session %s): %s by %s"
                          % (row["session"], row["subject"], row["actor"]))
            return 0
        if args.command == "record":
            if not args.commit:
                print("error: --commit is required", file=sys.stderr)
                return 2
            if args.range:
                print("error: --range requires --session", file=sys.stderr)
                return 2
            identity = capture(families=compiled_families(db), db=db)
            if "session" not in identity:
                identity["session"] = live_session(db, identity["actor"],
                                                   harness=identity["harness"])
            row = record_commit(db, args.commit, identity=identity,
                                work_item_id=args.lot)
            if args.json:
                print(json.dumps(row, default=str))
            elif not args.quiet:
                print("provenance recorded: %s by %s (turn %s)"
                      % (row["subject"], row["actor"], row["turn"][:8]))
            return 0
        if args.command == "revoke":
            # #6873 : geste de droits — l'autorité (correcteur ou owner) et la
            # liaison (L244) sont vérifiées dans `revoke_receipt`, avant toute
            # écriture ; `--actor human:<id>` est le terminal de l'owner.
            row = revoke_receipt(db, args.commit, actor=args.actor or None,
                                 reason=args.reason)
            if args.json:
                print(json.dumps(row, default=str))
            else:
                print("provenance revoked: %s by %s: %s"
                      % (row["subject"], row["actor"], row["reason"]))
            return 0
        revoked = None
        if args.commit:
            revoked = revocation_for_commit(db, args.commit)
            if revoked is not None:
                # #6873 : la ligne de preuve reste lisible pour l'audit ; elle
                # n'est simplement plus une preuve.
                raw = storage.of(db).provenance.get(subject_of_commit(args.commit))
                recu = (_receipt(raw, commit=raw["sha"], milestone=None)
                        if raw is not None else None)
            else:
                recu = receipt_for_commit(db, args.commit)
        elif args.milestone is not None:
            recu = receipt_for_milestone(db, args.milestone)
        else:
            print("error: --commit or --milestone is required", file=sys.stderr)
            return 2
        if revoked is not None:
            if args.json:
                print(json.dumps({"revoked": True, "revocation": revoked,
                                  "receipt": recu}, default=str))
            else:
                print("%s: REVOKED by %s on %s: %s"
                      % (revoked["subject"], revoked["actor"],
                         _at_text(revoked["at_ts"]), revoked["reason"]))
            return 0
        registry_harness = ""
        binding_meta = {}
        first_binding = {}
        if recu is not None:
            meta = _signed_meta(db, recu.get("turn") or "")
            registry_harness = str(meta.get("registry_harness") or "")
            if isinstance(meta.get("binding"), dict):
                binding_meta = meta["binding"]
            if isinstance(meta.get("first_binding"), dict):
                first_binding = meta["first_binding"]
        if args.json:
            extra = {}
            if registry_harness:
                extra["registry_harness"] = registry_harness
            if binding_meta:
                extra["binding"] = binding_meta
            if first_binding:
                extra["first_binding"] = first_binding
            if extra:
                recu = dict(recu, **extra)
            print(json.dumps(recu, default=str))
        elif recu is None:
            print("unknown origin (no exact receipt)")
        else:
            print("%s: %s in %s, turn %s, %s"
                  % (recu["subject"], recu["actor"], recu["session"],
                     recu["turn"][:8], recu["record"]))
            if registry_harness:
                print("registry harness: %s (the signed statement declares %s)"
                      % (registry_harness, recu["harness"]))
            if binding_meta:
                # #7741 : la liaison datée qui a fondé l'acteur signé, hors du
                # texte signé (diagnostic d'audit, comme registry_harness).
                print("historical binding: #%s %s/%s@%s from %s (%s)"
                      % (binding_meta.get("id") or "?",
                         binding_meta.get("agent") or "?",
                         binding_meta.get("harness") or "?",
                         binding_meta.get("host") or "?",
                         _at_text(binding_meta.get("created_ts") or 0),
                         ("revoked %s" % _at_text(binding_meta["revoked_ts"]))
                         if binding_meta.get("revoked_ts") is not None
                         else "active"))
            if first_binding:
                # #8170 : la borne d'un reçu historique, hors du texte signé.
                print("before the first binding of the host: #%s %s, %s"
                      % (first_binding.get("id") or "?",
                         first_binding.get("agent") or "?",
                         _at_text(first_binding.get("created_ts") or 0)))
        return 0 if recu is not None else 3
    except ProvenanceError as exc:
        print("provenance refused: %s" % exc, file=sys.stderr)
        return 1
    finally:
        db.close()
