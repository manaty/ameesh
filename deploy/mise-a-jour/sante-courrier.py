#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Mail health of one host, for the staging update (#1155).

Read-only checks, then one real delivery probe:

* stuck mail: an ACTIVE message (one that would open a turn) still undelivered
  past ``--souffrance`` while a DRIVEN recipient (live lease) is idle and not
  paused by the operator on the host -> KO. The live lease is required: no
  runner can open the turn of an unleased persona, so its pile is not a
  delivery-chain failure — it is named separately in ``sans_executeur``.
  Since #11534 each finding is re-read after the probe: a recipient in a turn
  (``running``) or chaining turns (last turn ended less than
  ``--enchainement`` ago) only queues the mail behind its turns, so the
  finding moves to ``souffrance_en_tour``, named, never a KO; a message taken
  meanwhile is dropped the same way. A free recipient that is not chaining
  (its runner did not take the mail at its first free turn) stays a KO;
* operational recipient without executor: an ACTIVE message older than
  ``--souffrance`` at an executable persona (``mode=execute``) that has no
  live lease and is not deliberately paused (idle, queued, or a stale
  ``running``) -> KO too, because operational mail must reach an active
  recipient; the reason is the missing runner, never a delivery delay. The
  fix named is to start the runner or resume the agent, not to widen the
  bound. A ``blocked`` agent without a live lease and outside a budget pause
  is named with its error, never silently left out (#2899). Exception
  (#9781): when the probed host is proven closed (``draining`` or
  ``returning``, claims closed), no runner may open a turn for those
  personas before the return (only the admission probe can); that mail is
  named in ``sans_executeur_vidange`` — with the agent's own reason kept in
  ``motif_agent`` — and makes the verdict ``non-concluant``, never a KO
  that would roll a staging back;
* human profile without executor (``mode=externe`` human sessions, owner key
  holder: ``key_role=owner`` or ``harness=none``, by construction never run):
  its pending mail is reported in ``canal_humain`` with the human it belongs
  to and the read-only command that shows it (``agent-mail inbox <name>``),
  never as an agent dead letter, and never blocking: the human channel is the
  owner alert/decision channel, not the agent mailbox (#2899). A chat session
  (``chat-<human>``) is a human channel too, but it reads its mail when the
  human opens the conversation: the entry names ``canal: "chat"`` and claims no
  pushed alert (``alerte: null``), like ``exploitation.alerts`` which excludes
  it (#2957). A profile that declares no responsible falls back to the owner's
  human channel, read from the registry (never a hard-coded identity);
* probe: a system message is dropped to one DRIVEN and FREE persona of the host
  (live lease, not in a turn, not paused by the operator); within ``--attente``
  the persona must answer it (``agent-mail send <self> --ack <token>``) AND the
  turn that received it must end -> KO otherwise. Since #10086 the runner may
  acknowledge a probe-only delivery itself, without a model turn: the same
  facts are required (the persona's own ack on its host, a finished turn with
  ``last_turn_ts`` past delivery, no error), so the probe proves delivery and a
  live runner, not that a model turn ran. A probe that lands in a real turn
  still proves the working tools. A persona
  already in a turn only queues the message until its current turn ends, and a
  persona paused by the operator keeps ``status`` idle but its runner refuses
  the turn: probing either would measure its queue, not the host's chain, so
  neither is chosen (#2190). When every driven persona is busy or paused, the
  verdict is ``sans-sonde`` with those targets named — never a KO caused by the
  wait. A target NAMED by the operator (``SONDE_<HOTE>``) that is busy or
  paused is waited for, within ``--attente-cible`` (300 s), then probed; still
  busy at the bound, another driven and free persona of the same pool
  replaces it, and the report names the replacement and why (``remplacement``,
  #4126). A target asleep in the automatic roadmap sleep (#3256 §2.3) is not
  waited for: only an assignment or pilot mail lifts it, never the wait, so
  waiting would just burn the bound and prove nothing (#5312). The replacement
  is the free persona with the fewest unread active messages: the probe turn
  reads its whole backlog first, and a pile of a hundred would outlast the
  bound and leave the probe inconclusive (#5955); the report names that
  backlog (``non_lus``). When none is free and the host's driven personas
  sleep the automatic roadmap sleep (every night), one of them takes the
  host's probe seat (#6013): the named target first, otherwise the lightest
  backlog. Its exact sleep is lifted for the probe alone, after the probe is
  dropped (an unread message keeps it out of the automatic take), put back as
  soon as the probe turn starts (the pause refuses any new turn, the current
  one ends), and always put back at the end; a lot that became actionable
  meanwhile keeps it awake, named in ``siege``. Budget and human operator
  pauses are never touched. Only when no seat exists either is the verdict
  ``sans-sonde``. ``--sonde siege`` forces the seat even when a persona is
  free: the seat's real witness, once by hand (#6106). Delivery alone
  is recorded when the harness
  starts, before a refused harness exits 127 (#1460): only the answer proves a
  real turn with working tools, and a failed or blocked turn after delivery is
  KO at once. Since #10086 an executor-acked probe has no harness at all: the
  answer is the runner's, the finished turn is its own zero-cost close — that
  verdict proves the mail chain and the runner, and says so in
  ``accuse_executeur``. The answer alone is not enough either: a blocked
  harness can
  answer the tool and then stay alive until its timeout, so the turn's end
  (``last_turn_ts``) is required too — unless the target is working a lot in
  ``build``/``qa``: that long turn does real work, the report names it (``travail``)
  and the probe is conclusive (#4181);
  A pause observed before delivery (operator or budget, including idle
  budget waits) makes an undelivered probe non-conclusive. If it is still
  queued halfway through the delivery budget, a fresh free target can take
  one replacement probe within the remaining budget; the report retains the
  first message and the replacement reason (#5034).
* dead letters (recipient stopped or unknown) are reported, never blocking.
* deliberately stopped units: `--unite-desactivee NAME` (repeatable) names an
  agent whose runner unit is disabled or masked on the probed host. The host
  check supplies those names (`vm.sh agents unites-desactivees`, `poste.sh
  unites-desactivees`), so the health does not guess from observed silence.
  Such an agent's active mail is a warning in
  `sans_executeur_desactive`, never a KO and never a probe target: no executor
  is expected there, and a staging must not roll back for a removal the
  operator chose (#7785). The permanent removal still goes through the
  registry: the warning names `ameesh agent retire NAME`, and a name retired
  meanwhile is dropped by the same re-read as everywhere.

The JSON report (`--json`) is the structured proof consumed by `actif.py`
(#1323): it names the host and the commit, and carries the probe message, its
recipient, the recipient's host and its delivery delay. Every verdict, including
a probe error, is a JSON report: the staging trace and its notification keep the
structured KO instead of a bare "health failed" (#2190). A `sans-sonde` verdict
never proves a real delivery.

#9946: when no real delivery can be observed for an EXPECTED reason — the host
is proven closed (`draining`/`returning`, claims closed) or it has no driven
persona at all — the report names the motif (`hote-en-drainage` or
`sans-persona-menee`) in `sans_objet` and returns the verdict `sans-objet`
(exit 4), with the full reason in `pourquoi`. That verdict proves no delivery
either, but it is not an inconclusive probe to repeat and report at every
staging: the staged host is still installed, restarted and controlled, and the
condition is recorded once. A negative (stuck mail, failed turn, KO) stays a
KO; a probe actually delivered but not answered stays `non-concluant`; a
named/forced/disabled probe (`--sonde`) keeps the operator's classification
when no probe was actually sent. #10630: on a proven closed host, a probe
actually sent but never handed over (no delivery, no failed turn) is the same
expected `sans-objet` state, never a KO that would roll a staging back — the
runner cannot open a turn while claims are closed (a `returning` burst host
catching up, for instance). A real negative on an open host stays `ko`.

With `--serveur` (the mesh server, which has no executant: `PERSONAS_VM` empty,
like manaty-mesh-1), no local persona exists to receive the probe: it then
targets a DRIVEN and FREE persona of ANOTHER host, and the report names that
host (`hote_destinataire`). The delivery goes through the server's mesh
database, so `actif.py` accepts it only after the server's restart (#1323, avis
R2 B1). A server that does have executants keeps the local rule; a host with
agents and no free driven persona is still a `sans-sonde` refusal.

Run it with an ameesh venv and a route to the mesh database: the workstation,
or an agents VM (`staging.sh` runs it there when launched elsewhere, #3976).
When the configuration or the database cannot be reached from that machine,
nothing was observed on the probed host: the verdict is ``non-concluant``
(exit 3), never a KO that would roll the host back — except with
``--serveur``, whose database is the probed host's own. No secret is read or
printed.
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
import time

from ameesh import (account_window, agent_pause, budget, chat, config,
                    db as db_mod, file_decoupage, mail, registry, storage,
                    work)

#: seconds allowed for delivery, tool answer and a clean turn end (bounded)
DEFAULT_ATTENTE = 300.0
#: an active message older than this while its recipient is idle is stuck
DEFAULT_SOUFFRANCE = 900.0
#: #11534 : a recipient whose last turn ended this recently is chaining turns
#: (the runner opens the next one without a pause): its idle status is the gap
#: between two turns, its waiting mail is queued behind them, not stuck
ENCHAINEMENT_S = 120.0
#: seconds a busy or paused named target is waited for before a replacement
DEFAULT_ATTENTE_CIBLE = 300.0
#: seconds between two registry reads while the named target is waited for
INTERVALLE_CIBLE = 5.0
#: etats d'un lot qui prouvent un tour de travail (pas une simple prise, #4181)
ETATS_TRAVAIL = ("build", "qa")
#: #6013 : levees du sommeil pour une meme sonde (la passe de decoupage peut
#: le reposer avant le tour) ; au-dela, la sonde reste non remise
LEVEES_MAX = 3
#: #6013 : raison journalisee de la levee bornee (prefixe du decoupage, #4610)
LEVEE_SONDE = "%s sonde %s %s (siege de sonde staging, #6013)"

PROBE_TEMPLATE = """Sonde de sante staging (#1155), hote {hote}, commit {sha}.
Message automatique du systeme : il verifie qu'un tour reel s'execute sur cet
hote, outils compris. Seule action attendue : lance exactement la commande
ci-dessous (accuse sans reveil, a toi-meme), puis termine ton tour sans rien
faire d'autre :

agent-mail send {nom} --ack {jeton}
"""


def personas(db, hote: str | None = None) -> list[dict]:
    """Non-stopped, non-retired execute personas, on ``hote`` (all hosts when None).

    Sorted by host then name: the auto probe target is deterministic, whether
    the host is the one measured or the pool of the other hosts.
    """
    rows = registry.overview(db)
    out = [r for r in rows
           if (hote is None or r.get("host") == hote)
           and (r.get("mode") or "execute") == "execute"
           and r.get("status") != "stopped"
           and not r.get("retired_ts")]
    return sorted(out, key=lambda r: (r.get("host") or "", r["name"]))


def driven(row: dict, now: float) -> bool:
    """A live lease: a runner holds this persona right now."""
    return (not row.get("retired_ts") and bool(row.get("lease_owner"))
            and float(row.get("lease_expires_ts") or 0) > now)


def libre(row: dict) -> bool:
    """The persona can open a turn now: not paused, not already in one.

    A persona in a turn only receives mail when that turn ends; a persona
    paused by the operator keeps ``status`` idle but its runner refuses the
    turn. Probing either would measure a queue, not the host's chain (#2190).
    """
    return ((row.get("status") or "idle") == "idle"
            and not row.get("operator_paused") and not attente_budget(row))


def sommeil_auto(row: dict) -> bool:
    """#5312 : the automatic roadmap sleep, not a human maintenance pause.

    The sleep of an exhausted roadmap (#3256 §2.3) is carried as an operator
    pause and lasts until a startable lot is assigned or pilot/orchestrator
    mail arrives: it will not be lifted within a probe's bound. Recognising
    the exact reason (#4525 helper) keeps a real maintenance pause waited for.
    """
    return bool(row.get("operator_paused")
                and file_decoupage.is_sleep_reason(
                    row.get("operator_pause_reason")))


def motif_non_libre(row: dict) -> str:
    """Why a persona cannot take the probe now (state named in the verdict)."""
    if sommeil_auto(row):
        return "sommeil automatique (feuille de route epuisee)"
    if row.get("operator_paused"):
        return "pause operateur"
    return attente_budget(row) or row.get("status") or "?"


def pourquoi_occupees(portee: str, menes: list[dict]) -> str:
    """Why no probe target was used: every driven persona is busy or paused."""
    noms = ", ".join("%s (%s)" % (r["name"], motif_non_libre(r))
                     for r in menes)
    return ("aucune persona menee libre %s : %d non libre(s) (%s) ; "
            "la file d'un agent occupe ou en pause ne mesure pas la chaine"
            % (portee, len(menes), noms))


def cible_occupee(row: dict, nommee: bool = False) -> str:
    """A target cannot take the probe: its queue would measure nothing."""
    return ("cible %s%s occupee (%s) ; la file d'un agent occupe ou en pause "
            "ne mesure pas la chaine" % ("nommee " if nommee else "",
                                        row["name"], motif_non_libre(row)))


def siege_possible(row: dict) -> bool:
    """#6013 : la persona peut tenir le siege de sonde de l'hote.

    Seul le sommeil automatique de la feuille de route (#5312) la retient :
    au repos, sans attente budget. Une pause humaine ou budget n'est jamais
    levee par la sonde.
    """
    return (sommeil_auto(row) and (row.get("status") or "idle") == "idle"
            and not attente_budget(row))


def siege(db, pool: list[dict], nommee: str | None = None):
    """#6013 : la persona menee qui tient le siege de sonde, ou None.

    Aucune persona menee n'est libre, mais une dort du sommeil automatique :
    la cible nommee d'abord, sinon la moins chargee (#5955), relue avant
    usage. Le choix est deterministe : charge, puis ordre du registre.
    """
    now = time.time()
    dormeurs = par_charge(db, [r for r in pool
                               if driven(r, now) and siege_possible(r)])
    dormeurs.sort(key=lambda r: r["name"] != nommee)
    for row in dormeurs:
        etat = registry.get(db, row["name"])
        if etat is not None and driven(etat, time.time()) and siege_possible(etat):
            return etat
    return None


def stuck(db, rows: list[dict], souffrance: float, now: float) -> list[dict]:
    """Active undelivered messages older than the bound, driven idle recipients.

    A persona paused by the operator is idle but deliberately takes no turn:
    its waiting mail is expected, not a delivery failure (#2190). A persona
    without a live lease cannot open a turn at all: its pile belongs to
    ``sans_executeur``, not to the delivery chain (#2899).
    """
    out = []
    for row in rows:
        if not libre(row):
            continue
        if not driven(row, now):
            continue
        for message in mail.unread_active(db, row["name"]):
            if mail.maybe_redelivered(message):
                continue  # a reservation is showing it right now
            age = now - float(message.get("created_ts") or now)
            if age >= souffrance:
                out.append({"destinataire": row["name"], "message": message.get("id"),
                            "age_s": round(age, 1)})
    return out


def en_tour(row: dict, now: float, enchainement: float = ENCHAINEMENT_S) -> str:
    """#11534 : why the recipient's runner is serving turns right now, or "".

    ``running`` is a live turn; a last turn ended less than ``enchainement``
    ago is a runner chaining turns, whose ``idle`` is only the gap between
    two. Either way the mail waits for the turn in progress (canon §3: the
    queue of a busy agent is not a delivery-chain failure).
    """
    if (row.get("status") or "idle") == "running":
        return "destinataire en tour"
    dernier = float(row.get("last_turn_ts") or 0)
    if dernier and now - dernier < enchainement:
        return ("tours enchaines : dernier tour fini il y a %ds"
                % max(0, round(now - dernier)))
    return ""


def confirmer_souffrance(db, constats: list[dict], now: float,
                         enchainement: float = ENCHAINEMENT_S):
    """#11534 : (kept, set aside) — stuck findings re-read before the verdict.

    ``stuck`` reads one snapshot: a recipient chaining turns looks ``idle``
    between two of them, so its queue passed for a stuck chain (staging 2.58.2
    rolled back on AG3 on 30/12, recipient in a turn, replacement probe
    conclusive; recurrence of #7976). Re-read after the probe (which may have
    waited for the named target), a finding is set aside when its message was
    taken meanwhile, or when its recipient is in a turn or chaining turns. It
    stays a KO only when a driven recipient is free and not chaining (the
    runner did not take it at its first free turn); a recipient that lost its
    lease meanwhile stays a KO as well (dead runner).
    """
    gardes, ecartes = [], []
    if not constats:
        return gardes, ecartes
    lignes, non_lus = {}, {}
    for constat in constats:
        nom = constat["destinataire"]
        if nom not in lignes:
            lignes[nom] = registry.get(db, nom) or {}
            non_lus[nom] = {m.get("id") for m in mail.unread_active(db, nom)}
        row = lignes[nom]
        motif = ""
        if constat.get("message") not in non_lus[nom]:
            motif = "remis depuis le releve"
        elif driven(row, now):
            motif = en_tour(row, now, enchainement)
        if motif:
            ecartes.append(dict(constat, motif=motif))
        else:
            gardes.append(constat)
    return gardes, ecartes


def sans_executeur(db, rows: list[dict], souffrance: float, now: float) -> list[dict]:
    """Active mail at an operational persona that no live lease serves.

    The recipient is an executable agent (``personas`` already filtered the
    mode and the stopped ones) and is not deliberately paused. Its mail cannot
    be delivered, not because the chain is slow but because no runner opens
    its turn: the report must name that cause and the fix (start the runner or
    ``ameesh resume`` the agent), never let it pass for a delivery delay
    (#2899). ``operator_paused`` and a budget pause are deliberate waits: their
    mail is expected to wait. A ``blocked`` agent without a live lease and
    without a budget pause is an operational failure: its mail is named too,
    with its error (never silently dropped from the report). A human profile
    that would also match ``mode=execute`` (owner key, ``harness=none``) is not
    an executable agent to restart: it belongs to ``canal_humain`` only, so it
    is never counted twice (#2957).
    """
    out = []
    for row in rows:
        if row.get("retired_ts") or humain_sans_executeur(row):
            continue
        statut = row.get("status") or "idle"
        if row.get("operator_paused") or statut in ("stopped", "dead"):
            continue
        if statut == "blocked" and attente_budget(row):
            continue
        if driven(row, now):
            continue
        messages = [m for m in mail.unread_active(db, row["name"])
                    if not mail.maybe_redelivered(m)
                    and now - float(m.get("created_ts") or now) >= souffrance]
        if not messages:
            continue
        oldest = max(now - float(m.get("created_ts") or now) for m in messages)
        dernier_tour = float(row.get("last_turn_ts") or 0)
        motif = "aucun bail vivant"
        if statut == "blocked":
            motif = "bloqué : %s" % ((row.get("last_error") or row.get("status_text")
                                      or "sans bail")[:200])
        out.append({"destinataire": row["name"], "n": len(messages),
                    "plus_ancien_s": round(oldest, 1),
                    "statut": statut,
                    "dernier_tour_s": (round(now - dernier_tour, 1)
                                       if dernier_tour else None),
                    "motif": motif})
    return out


def courrier_desactive(db, rows: list[dict], souffrance: float,
                       now: float) -> list[dict]:
    """Pending mail at deliberately disabled units, as warnings (#7785).

    No executor is expected there, so this is never a KO, even while a stale
    lease still makes the row look driven: the runner is stopped on purpose
    and its lease may only expire later. The bound and the redelivery filter
    stay those of the delivery checks; the caller rewrites the motif with the
    permanent-removal gesture.
    """
    out = []
    for row in rows:
        if row.get("retired_ts") or humain_sans_executeur(row):
            continue
        messages = [m for m in mail.unread_active(db, row["name"])
                    if not mail.maybe_redelivered(m)
                    and now - float(m.get("created_ts") or now) >= souffrance]
        if not messages:
            continue
        oldest = max(now - float(m.get("created_ts") or now) for m in messages)
        out.append({"destinataire": row["name"], "n": len(messages),
                    "plus_ancien_s": round(oldest, 1),
                    "statut": row.get("status") or "idle"})
    return out


def sans_retires(db, constats: list[dict]) -> list[dict]:
    """The findings whose recipient is still not retired when re-read.

    #4902 : ``personas`` is a snapshot; an agent retired since then must not
    turn its old mail into a KO. Only what would block is re-read.
    """
    out = []
    for constat in constats:
        etat = registry.get(db, constat["destinataire"])
        if etat is not None and not etat.get("retired_ts"):
            out.append(constat)
    return out


def humain_sans_executeur(row: dict) -> bool:
    """A human identity with no executor (never claimed by a runner).

    ``mode=externe`` is a human session (the chat, the operator's agents);
    ``key_role=owner`` is the owner's key row and ``harness=none`` the stopgap
    row the key was first registered on (#330). Such a row is never claimed by
    a runner: its mailbox is not a delivery target, and its mail must be
    surfaced on the human channel, not counted as an agent dead letter
    (#2899).
    """
    return ((row.get("mode") or "execute") != "execute"
            or (row.get("key_role") or "") == "owner"
            or (row.get("harness") or "") == "none")


def hote_ferme(db, hote: str) -> dict | None:
    """La ligne de cycle de vie d'un hote dont les prises sont fermees, sinon None.

    #9781 : sur un hote `draining` ou `returning` aux prises fermees, aucun
    runner ne peut ouvrir de tour pour ces personas avant le retour (seule
    la sonde d'admission le peut). Leur courrier actif sans bail attend donc
    le retour de l'hote par construction : ce n'est pas une chaine de remise
    en panne, et un staging ne doit pas revenir en arriere pour ce courrier.
    #9946 : une fermeture de release ferme les prises de la meme facon, sans
    changer le mode de cycle de vie ; le releve courant la porte
    (`gate_state == draining`).
    Le doute (ligne illisible, forme inattendue) ne sert
    jamais d'excuse : seule une ligne fermee prouvee est rendue ; tout le
    reste garde le KO strict.
    """
    try:
        row = storage.of(db).host_lifecycle.get(hote)
    except Exception:  # noqa: BLE001 - le doute garde le verdict strict
        row = None
    if (isinstance(row, dict) and row.get("host") == hote
            and row.get("mode") in ("draining", "returning")
            and row.get("claims_open") is False):
        return row
    # #9946 : une fermeture de release (`host_release_fences`) ferme les
    # prises sans changer le mode de cycle de vie ; le releve courant la porte
    # (`gate_state == draining`). Sans releve lisible, le doute garde le
    # verdict strict : seule une fermeture prouvee sert de motif.
    try:
        releves = storage.of(db).hosts.current(hote)
    except Exception:  # noqa: BLE001 - le doute garde le verdict strict
        return None
    for releve in releves or ():
        if not isinstance(releve, dict) or releve.get("host") != hote:
            continue
        if releve.get("gate_state") == "draining":
            return {"host": hote, "mode": "draining (fermeture de release)",
                    "generation": None, "claims_open": False}
    return None


#: #9946 : motifs d'une sonde sans objet. L'etat est attendu (aucun tour ne
#: peut recevoir la sonde) : il est consigne une fois, jamais reporte au
#: staging suivant comme une sonde non concluante.
MOTIF_DRAINAGE = "hote-en-drainage"
MOTIF_SANS_PERSONA = "sans-persona-menee"


def sans_objet(ferme, menes, sans_vidange, resultat, hote: str,
               sonde: str):
    """#9946 : motif d'une sonde sans objet, ou None si elle doit conclure.

    Un hote en drainage (`draining`/`returning`, prises fermees) n'ouvre plus
    de tour avant son retour ; un hote ouvert sans aucune persona menee n'a
    personne qui puisse recevoir la sonde. Dans les deux cas, aucune remise
    reelle ne peut etre observee : le motif est explicite et la sonde est
    classee `sans-objet` au lieu d'etre non concluante a chaque staging et
    reportee sans fin. Une sonde tentee (remise partie, meme sans reponse, ou
    envoi refuse par une cible retiree) reste une vraie non-conclusion ; une
    sonde nommee, forcee ou desactivee sans envoi garde la classification
    demandee par l'operateur. #10630 : sur un hote prouve ferme, une sonde
    reellement envoyee mais jamais remise (aucun tour ouvert, pas d'echec de
    tour) est l'etat attendu `sans-objet`, meme nommee ou forcee : les prises
    fermees interdisent toute remise avant le retour.
    """
    # #10630 : sonde envoyee sur un hote ferme, jamais remise : message cree,
    # aucun delai, aucune remise, toujours concluante (aucun tour en echec).
    tentee_vide = (ferme is not None and resultat is not None
                   and resultat.get("delai_s") is None
                   and resultat.get("remise_s") is None
                   and resultat.get("message") is not None
                   and resultat.get("concluant", True))
    if sonde != "auto" and not tentee_vide:
        return None
    # Une sonde tentee (remise partie, meme sans reponse, ou envoi refuse par
    # une cible retiree) a touche la chaine : ce n'est plus un etat sans objet.
    if resultat is not None and not tentee_vide:
        return None
    if ferme is not None:
        mode = str(ferme.get("mode") or "?")
        if sans_vidange:
            detail = ("%d courrier(s) actif(s) en attente du retour"
                      % len(sans_vidange))
        elif menes:
            detail = "aucun tour de sonde possible"
        else:
            detail = "aucune persona menee (aucun bail vivant)"
        return {"motif": MOTIF_DRAINAGE,
                "raison": ("hote %s en %s, prises fermees : %s ; la sonde de "
                           "remise n'a pas d'objet avant le retour et n'est "
                           "pas reportee" % (hote, mode, detail))}
    if menes:
        return None
    return {"motif": MOTIF_SANS_PERSONA,
            "raison": ("hote %s sans persona menee (aucun bail vivant) : "
                       "aucune remise reelle a observer, la sonde n'a pas "
                       "d'objet et n'est pas reportee" % hote)}


def toutes_personas(db, hote: str) -> list[dict]:
    """Toutes les personas placees sur ``hote``, meme arretees : une boite
    morte d'une persona arretee doit apparaitre (avis R1 N1)."""
    return [r for r in registry.overview(db) if r.get("host") == hote]


def dead_letters(db, hote: str, rows: list[dict] | None = None) -> list[dict]:
    """Dead mailboxes of this host's operational personas.

    Human profiles without executor are excluded: their pending mail is an
    explicit human channel (``canal_humain``), not a dead agent mailbox
    (#2899)."""
    rows = toutes_personas(db, hote) if rows is None else rows
    noms = {r["name"] for r in rows
            if not r.get("retired_ts") and not humain_sans_executeur(r)}
    out = []
    for letter in storage.of(db).mailbox.dead_letters():
        if letter.get("recipient") in noms:
            out.append({"destinataire": letter["recipient"],
                        "n": int(letter.get("n") or 0)})
    return out


def owner_human(db) -> str | None:
    """Le canal humain du propriétaire, pour un profil sans responsable.

    Le registre porte la ligne du propriétaire (``key_role=owner``) et son
    humain responsable : aucun nom n'est codé en dur (#2957). Hors du canal
    humain, un tel profil n'a personne à qui pousser l'alerte."""
    for row in registry.overview(db):
        if (row.get("key_role") or "") == "owner":
            return row.get("responsible") or "human:%s" % row.get("name")
    return None


def canal_humain(db, hote: str, now: float,
                 rows: list[dict] | None = None) -> list[dict]:
    """Pending mail of this host's human profiles without executor.

    Non-blocking, but never hidden: the report names the human, the age, and
    the read-only command that shows the mail without marking it read. The
    owner alert (``stopped_with_mail``) is the pushed channel; this section is
    the structured, explicit one (#2899). A chat session is a human channel
    that reads its mail when the human opens it: ``canal`` says ``chat`` and
    ``alerte`` stays null, because no pushed alert covers it (#2957). A profile
    without a declared responsible falls back to the owner's channel from the
    registry."""
    rows = toutes_personas(db, hote) if rows is None else rows
    out = []
    fallback = None
    for row in rows:
        if row.get("retired_ts") or not humain_sans_executeur(row):
            continue
        messages = mail.unread_active(db, row["name"])
        if not messages:
            continue
        oldest = max(now - float(m.get("created_ts") or now) for m in messages)
        responsable = row.get("responsible") or None
        chat_session = chat.is_chat_agent(row)
        if not responsable and not chat_session:
            if fallback is None:
                fallback = owner_human(db) or ""
            responsable = fallback or None
        entry = {"destinataire": row["name"], "n": len(messages),
                 "plus_ancien_s": round(oldest, 1),
                 "responsable": responsable,
                 "canal": "chat" if chat_session else (responsable or "human:?"),
                 "alerte": (None if chat_session else
                            ("stopped_with_mail"
                             if (row.get("status") or "") == "stopped"
                             else "idle_with_mail")),
                 "lecture": "agent-mail inbox %s" % row["name"]}
        if len(messages) >= mail.UNREAD_LIMIT:
            # la lecture est bornee : le compte est un plancher, pas un total
            entry["tronque"] = True
        out.append(entry)
    return out


def choose(rows: list[dict], sonde: str, now: float):
    """(row, pourquoi) : the probe target, or (None, reason it is skipped)."""
    if sonde not in ("auto", "jamais"):
        row = next((r for r in rows if r["name"] == sonde), None)
        if row is None:
            raise SystemExit("sonde : %s n'est pas une persona de l'hote" % sonde)
        if not libre(row):
            return None, cible_occupee(row, nommee=True)
        if not driven(row, now):
            return None, "cible nommee %s sans bail vivant" % row["name"]
        return row, None
    if sonde == "jamais":
        return None, "sonde desactivee"
    menes = [r for r in rows if driven(r, now)]
    if not menes:
        return None, "aucune persona menee (bail vivant) sur cet hote"
    libres = [r for r in menes if libre(r)]
    if not libres:
        return None, pourquoi_occupees("sur cet hote", menes)
    return libres[0], None


def choisir_croise(rows: list[dict], hote: str, cible: str, now: float):
    """(row, pourquoi) : cible d'une sonde croisee pour un hote sans executant.

    Le serveur du mesh n'a aucune persona locale : sa chaine se prouve par la
    remise d'une sonde a une persona menee d'un AUTRE hote, qui traverse sa
    base (avis R2 B1 #1323). Une cible nommee doit exister sur un autre hote,
    sinon le refus est explicite — jamais de repli silencieux.
    """
    autres = [r for r in rows if r.get("host") != hote]
    if cible not in ("auto", "jamais"):
        row = next((r for r in autres if r["name"] == cible), None)
        if row is None:
            raise SystemExit(
                "sonde : %s n'est pas une persona d'un autre hote" % cible)
        if not libre(row):
            return None, cible_occupee(row, nommee=True)
        if not driven(row, now):
            return None, "cible nommee %s sans bail vivant" % row["name"]
        return row, None
    menes = [r for r in autres if driven(r, now)]
    if not menes:
        return None, "aucune persona menee (bail vivant) sur un autre hote"
    libres = [r for r in menes if libre(r)]
    if not libres:
        return None, pourquoi_occupees("sur un autre hote", menes)
    return libres[0], None


def attendre_cible(db, nom: str, borne: float):
    """(row, attendu_s, pourquoi) : the named target once free, or why not.

    #4126 : a named target in a turn (or paused) only queues the probe; it is
    re-read until it is free, within ``borne`` seconds, then probed. A target
    gone or without a live lease is not waited for: no turn will free it.
    #5312 : neither is a target asleep in the automatic roadmap sleep — only
    an assignment or pilot mail lifts that pause, not the wait, so waiting
    would just burn the bound (the normal state between roadmap waves). With
    no free persona, it can still take the probe seat (#6013, ``siege``).
    """
    debut = time.monotonic()
    while True:
        etat = registry.get(db, nom)
        attendu = round(time.monotonic() - debut, 1)
        if etat is None or not driven(etat, time.time()):
            return None, attendu, "cible nommee %s sans bail vivant" % nom
        if libre(etat):
            return etat, attendu, None
        if sommeil_auto(etat):
            return None, attendu, (
                "cible nommee %s en sommeil automatique (feuille de route "
                "epuisee) : l'attente ne leve pas ce sommeil" % nom)
        reste = borne - (time.monotonic() - debut)
        if reste <= 0:
            return None, attendu, "cible nommee %s occupee (%s) apres %ss d'attente" % (
                nom, motif_non_libre(etat), attendu)
        time.sleep(min(INTERVALLE_CIBLE, reste))


def revalider(db, candidats: list[dict]):
    """(row, pourquoi) : the first candidate still driven and free when re-read.

    The selection comes from a registry snapshot: a candidate may have entered
    a turn or been paused since. A last read avoids queueing the probe behind a
    busy agent (#2190); the next free candidate is then taken (#4126). With no
    candidate left, the reason is the first candidate's.
    """
    premier = None
    for row in candidats:
        etat = registry.get(db, row["name"])
        if etat is None or not driven(etat, time.time()):
            motif = "cible %s sans bail vivant" % row["name"]
        elif not libre(etat):
            motif = cible_occupee(etat)
        else:
            return row, None
        premier = premier or motif
    return None, premier


def charge(db, nom: str) -> int | None:
    """#5955 : unread active messages of ``nom`` (the backlog the probe turn
    reads before the probe), or None when they cannot be read."""
    try:
        return len(mail.unread_active(db, nom))
    except Exception:  # noqa: BLE001 — l'ordre seul en depend, pas le verdict
        return None


def par_charge(db, candidats: list[dict]) -> list[dict]:
    """#5955 : replacement candidates, lightest backlog first.

    A probe dropped behind a hundred unread messages waits for the whole
    backlog to be read in the same turn and outlasts the bound (inconclusive,
    staging 1.39.0). The order is stable: equal loads keep the registry order,
    and an unreadable load goes last without dropping the candidate.
    """
    if len(candidats) < 2:
        return list(candidats)
    charges = {r["name"]: charge(db, r["name"]) for r in candidats}
    return sorted(candidats, key=lambda r: (charges[r["name"]] is None,
                                            charges[r["name"]] or 0))


def selection(db, pool: list[dict], sonde: str, borne: float, now: float,
              croise: bool = False):
    """(row, pourquoi, remplacement) : the probe target among ``pool``.

    ``auto`` takes the first driven and free persona, re-read before use. A
    named target is waited for (``attendre_cible``) ; still not free, it is
    replaced by another driven and free persona of the pool, and
    ``remplacement`` names both and the reason (#4126, no family imposed, as
    #4089). With none free, the verdict stays ``sans-sonde`` (canon §3).
    ``croise`` : the pool is the other hosts' personas (server without
    executant, avis R2 B1 #1323).
    """
    portee = "sur un autre hote" if croise else "sur cet hote"
    if sonde == "jamais":
        return None, "sonde desactivee", None
    if sonde == "siege":
        # #6106 : temoin du siege de sonde, exerce meme si une persona est
        # libre ; sans dormeur, rien a exercer (sans-sonde, nomme).
        dormeur = siege(db, pool)
        if dormeur is None:
            return None, ("siege de sonde force : aucune persona menee en "
                          "sommeil automatique %s" % portee), None
        return dormeur, "siege de sonde force : %s" % dormeur["name"], None
    if sonde == "auto":
        menes = [r for r in pool if driven(r, now)]
        if not menes:
            return None, "aucune persona menee (bail vivant) %s" % portee, None
        libres = [r for r in menes if libre(r)]
        cible, pourquoi = (revalider(db, libres) if libres
                           else (None, pourquoi_occupees(portee, menes)))
        if cible is None:
            dormeur = siege(db, menes)
            if dormeur is not None:
                return dormeur, "%s ; siege de sonde : %s" % (
                    pourquoi, dormeur["name"]), None
        return cible, pourquoi, None
    if not any(r["name"] == sonde for r in pool):
        raise SystemExit("sonde : %s n'est pas une persona %s" % (
            sonde, "d'un autre hote" if croise else "de l'hote"))
    etat, attendu, motif = attendre_cible(db, sonde, borne)
    if etat is not None:
        return etat, None, None
    # Re-read alternatives after the wait; the snapshot may still say busy.
    # #5955 : the lightest backlog first, or the probe waits behind it.
    autres = par_charge(db, [r for r in pool if r["name"] != sonde])
    cible, _ = revalider(db, autres)
    if cible is None:
        motif = "%s ; aucune autre persona menee libre" % motif
        # #6013 : le siege de sonde, la cible nommee d'abord si elle dort
        dormeur = siege(db, pool, sonde)
        if dormeur is None:
            return None, motif, None
        pourquoi = "%s ; siege de sonde : %s" % (motif, dormeur["name"])
        if dormeur["name"] == sonde:
            return dormeur, pourquoi, None
        return dormeur, pourquoi, {
            "cible_nommee": sonde, "remplacante": dormeur["name"],
            "raison": motif, "attente_s": attendu,
            "non_lus": charge(db, dormeur["name"])}
    remplacement = {"cible_nommee": sonde, "remplacante": cible["name"],
                    "raison": motif, "attente_s": attendu,
                    "non_lus": charge(db, cible["name"])}
    return cible, "remplacante %s : %s" % (cible["name"], motif), remplacement


def ack_message(db, name: str, jeton: str) -> dict | None:
    """The persona's own ack row, even if its next hook already delivered it."""
    for m in mail.history(db, name, limit=mail.UNREAD_LIMIT):
        if m.get("sender") == name and jeton in (m.get("body") or ""):
            return m
    return None


def answered(db, name: str, jeton: str) -> bool:
    """The persona's own ack, even if its next hook already delivered it."""
    return ack_message(db, name, jeton) is not None


def failed_turn(db, name: str, delivered: float, row: dict | None = None) -> str:
    """Why the turn that received the probe failed, or "" (same DB clock)."""
    row = (registry.get(db, name) or {}) if row is None else row
    if float(row.get("last_turn_ts") or 0) < delivered or attente_budget(row):
        return ""
    if row.get("last_error") or row.get("status") == "blocked":
        return str(row.get("last_error") or row.get("status_text") or "blocked")
    return ""


def attente_budget(row: dict) -> str:
    """The deliberate wait under ``budget : `` (start gap, account pause), or "".

    #4089 : the runner holds the turn after the start gap of the account
    (#3779) and writes it under ``budget.PAUSE_PREFIX``; that is a wait, not a
    failed turn (as ``sans_executeur`` already reads it).
    #6292 : depuis #5783, la fenetre courte du compte s'ecrit aussi sous
    ``account window:`` ; ``account_window.is_short_window`` la reconnait.
    """
    for texte in (row.get("last_error") or "",
                  row.get("status_text") or ""):
        if (texte or "").startswith(budget.PAUSE_PREFIX) or \
                account_window.is_short_window(texte):
            return texte
    return ""


def turn_finished(db, name: str, delivered: float, row: dict | None = None) -> bool:
    """The turn that received the probe ended (same DB clock, #1460)."""
    row = (registry.get(db, name) or {}) if row is None else row
    return float(row.get("last_turn_ts") or 0) >= delivered


def travail_en_cours(db, name: str) -> dict | None:
    """Le lot que la cible travaille, ou None (#4181).

    Un agent qui a répondu à la sonde et tient un lot en ``build``/``qa`` fait
    un tour long légitime : ce tour prouve la chaîne de l'hôte, il ne prouve
    pas un harnais bloqué (#1460). Un lot seulement pris (``intake``) ne suffit
    pas : rien ne dit encore que le tour travaille, et le garde de #1460
    (accusé puis harnais vivant jusqu'au timeout) reste entier.
    """
    for item in work.open_lots(db, name):
        if item.get("state") in ETATS_TRAVAIL:
            return item
    return None


def principal_sommeil(row: dict) -> str | None:
    """L'humain qui porte le sommeil (#4525) : principal de la levee et de la pose."""
    return (row.get("operator_pause_for") or file_decoupage._owner_of([row])
            or None)


def lever_sommeil(db, siege_: dict) -> bool:
    """#6013 : leve le seul sommeil automatique du siege, pour la sonde.

    La levee est conditionnelle (``expect_reason``) : une pause humaine ou
    budget qui aurait remplace le sommeil n'est jamais levee. Bornee a
    ``LEVEES_MAX`` par sonde. Rend True si le sommeil est leve.
    """
    if siege_["levees"] >= LEVEES_MAX:
        siege_["pourquoi"] = "sommeil repose %d fois avant le tour" % LEVEES_MAX
        return False
    etat = registry.get(db, siege_["persona"]) or {}
    if not sommeil_auto(etat) or etat.get("operator_pause_reason") != siege_["sommeil"]:
        siege_["pourquoi"] = "plus le sommeil automatique (%s)" % motif_non_libre(etat)
        return False
    principal = principal_sommeil(etat)
    if not principal:
        siege_["pourquoi"] = "aucun humain ne porte le sommeil"
        return False
    try:
        fait = agent_pause.change(
            db, siege_["persona"], paused=False,
            reason=LEVEE_SONDE % (file_decoupage.SLEEP_LIFT_PREFIX, siege_["hote"],
                                  siege_["message"]),
            actor=agent_pause.FILE_DECOUPAGE_ACTOR, principal=principal,
            expect_reason=siege_["sommeil"])
    except Exception as exc:  # noqa: BLE001 — le sommeil reste, la sonde non concluante
        siege_["pourquoi"] = "%s: %s" % (type(exc).__name__, str(exc)[:160])
        return False
    if not fait.get("changed"):
        siege_["pourquoi"] = "sommeil non leve (deja leve ou remplace)"
        return False
    siege_["levees"] += 1
    siege_["leve"] = True
    siege_["principal"] = principal
    siege_["until"] = etat.get("operator_pause_until_ts")
    return True


def retablir_sommeil(db, siege_: dict) -> None:
    """#6013 : repose le sommeil leve pour la sonde, une fois.

    Le sommeil est repose des que le tour de sonde commence : la pause refuse
    tout nouveau tour, le tour en cours finit (pas de prise de lot entre la fin
    du tour et la pose). Il ne l'est pas si une pause est deja en place (la
    passe de decoupage l'a reposee : retabli si c'est le sommeil), ni si un lot
    actionnable est arrive entre-temps : ce reveil-la est legitime (#4610).
    """
    if not siege_.get("leve") or siege_.get("retabli") is not None:
        return
    nom = siege_["persona"]
    siege_["retabli"] = False
    try:
        etat = registry.get(db, nom) or {}
        if etat.get("retired_ts"):
            siege_["retablissement"] = "persona retiree"
            return
        if etat.get("operator_paused"):
            siege_["retabli"] = sommeil_auto(etat)
            siege_["retablissement"] = "deja en pause (%s)" % motif_non_libre(etat)
            return
        actuel = next((r for r in storage.of(db).operations.listing() or ()
                       if r.get("name") == nom), {})
        if int(actuel.get("actionable_lots") or 0) > 0:
            siege_["retablissement"] = (
                "lot actionnable #%s : le sommeil reste leve"
                % (actuel.get("actionable_lot_id") or "?"))
            return
        until = float(siege_.get("until") or 0)
        fait = agent_pause.change(
            db, nom, paused=True, reason=siege_["sommeil"],
            actor=agent_pause.FILE_DECOUPAGE_ACTOR, principal=siege_["principal"],
            until=until if until > time.time() else None)
    except Exception as exc:  # noqa: BLE001 — nomme dans le rapport, la passe le reposera
        siege_["retablissement"] = "%s: %s" % (type(exc).__name__, str(exc)[:160])
        return
    siege_["retabli"] = bool(fait.get("changed"))
    siege_["retablissement"] = "sommeil repose" if siege_["retabli"] else "pose refusee"


def probe(db, row: dict, sha: str, attente: float,
          hote_mesure: str | None = None, *, alternatives: list[dict] | None = None) -> dict:
    """The probe; #6013 : on a seat persona, the sleep is lifted, then put back.

    ``siege`` in the result names the persona, its sleep and whether it was
    lifted and put back. A seat probe takes no replacement: no persona is free.
    """
    if not sommeil_auto(row):
        return _probe(db, row, sha, attente, hote_mesure, alternatives=alternatives)
    siege_ = {"persona": row["name"], "hote": hote_mesure or row.get("host") or "",
              "sommeil": row.get("operator_pause_reason"), "message": None,
              "levees": 0,
              "leve": False, "retabli": None, "pourquoi": None}
    try:
        resultat = _probe(db, row, sha, attente, hote_mesure, siege_=siege_)
    finally:
        retablir_sommeil(db, siege_)
    for cle in ("principal", "until"):
        siege_.pop(cle, None)
    resultat["siege"] = siege_
    return resultat


def _probe(db, row: dict, sha: str, attente: float,
           hote_mesure: str | None = None, *, alternatives: list[dict] | None = None,
           siege_: dict | None = None) -> dict:
    """Drop one system message and wait (bounded) for the answered, ended turn.

    An answered turn still running is conclusive when the target is working a
    lot (``build``/``qa``, #4181): the long turn does real work, and the
    ``travail`` report names it. Without that work, the #1460 guard applies:
    the answer must be followed by a turn end.

    ``hote_mesure`` is the health target named in the body and the payload; it
    defaults to the recipient's host (local probe). For a server without
    executant, the recipient lives on ANOTHER host (cross probe): the report
    then also names ``hote_destinataire`` (avis R2 B1 #1323).
    """
    if hote_mesure is None:
        hote_mesure = row.get("host") or ""
    jeton = "sonde-staging-%s" % secrets.token_hex(6)
    corps = PROBE_TEMPLATE.format(hote=hote_mesure, sha=(sha or "")[:9],
                                  nom=row["name"], jeton=jeton)
    debut = time.monotonic()
    out = {"message": None, "destinataire": row["name"], "delai_s": None,
           "remise_s": None, "hote_destinataire": row.get("host") or "",
           "statut_cible": row.get("status") or "idle", "tour": "non remis",
           "concluant": True}
    try:
        message_id = mail.send(db, work.SYSTEM_SENDER, row["name"], corps, kind="event",
                               payload={"staging": {
                                   "hote": hote_mesure, "sha": sha or "",
                                   "destinataire_hote": row.get("host") or ""},
                                   # #10086 : l'exécuteur reconnaît la sonde
                                   # sans lire le corps et l'accuse sans tour
                                   # de modèle. Le corps reste la consigne
                                   # lisible pour la personne qui la reçoit.
                                   "sonde_staging": {"jeton": jeton}})
    except storage.RecipientRetired:
        # #4902 : retrait committe depuis revalider() : rien n'est depose, donc
        # rien n'est mesure sur l'hote. Non concluant, jamais un KO (canon §3).
        return dict(out, concluant=False, tour="cible retiree avant l'envoi")
    out["message"] = message_id
    if siege_ is not None:
        siege_["message"] = message_id
    if siege_ is not None and not lever_sommeil(db, siege_):
        # #6013 : le sommeil n'a pas ete leve : rien n'est mesure sur l'hote
        return dict(out, concluant=False,
                    tour="non remis (siege : %s)" % siege_["pourquoi"])
    fin = debut + attente
    repondu = False
    budget_vu = ""
    pause_vue = False
    while time.monotonic() < fin:
        message = mail.get(db, message_id)
        livre = float((message or {}).get("delivered_ts") or 0)
        # #5034: deliberate waits may precede delivery, even with idle status.
        etat = registry.get(db, row["name"]) or {}
        if etat.get("retired_ts"):
            # #4902 : un retire n'ouvre plus de tour, attendre ne mesurerait rien.
            return dict(out, concluant=False,
                        tour="%s (cible retiree pendant la sonde)" % out["tour"])
        budget_vu = attente_budget(etat) or budget_vu
        pause_vue = bool(etat.get("operator_paused")) or pause_vue
        if livre:
            if out["remise_s"] is None:
                out["remise_s"] = round(time.monotonic() - debut, 1)
            if siege_ is not None:
                # #6013 : le tour de sonde a commence ; le sommeil revient
                # avant sa fin, aucun autre tour ne s'ouvre ensuite
                retablir_sommeil(db, siege_)
            accuse = ack_message(db, row["name"], jeton)
            repondu = repondu or accuse is not None
            if accuse is not None and "accuse_executeur" not in out:
                # #10086 : dit si l'accusé vient de l'exécuteur (aucun tour de
                # modèle) ou d'un harnais réel — la preuve n'est pas la même.
                out["accuse_executeur"] = bool(
                    mail.message_payload(accuse).get("executeur"))
            # one registry read for both verdicts: a turn ending in error
            # between two reads must not be taken for a clean end
            echec = failed_turn(db, row["name"], livre, etat)
            if echec:
                return dict(out, tour="tour en echec : %s" % echec[:200])
            budget_vu = attente_budget(etat) or budget_vu
            if not repondu:
                out["tour"] = "remis, sans reponse de l'outil"
            elif turn_finished(db, row["name"], livre, etat):
                # the answer proves the persona or its runner answered; the end
                # of the turn proves the harness finished it (dev4/47164: ack
                # then alive until timeout)
                return dict(out, delai_s=round(time.monotonic() - debut, 1), tour="ok")
            else:
                travail = travail_en_cours(db, row["name"])
                if travail is not None:
                    # #4181 : le tour long travaille un lot pris ou repris
                    # pendant la sonde ; c'est un vrai tour, pas un harnais
                    # bloque (#1460). Le rapport nomme le lot.
                    return dict(out, delai_s=round(time.monotonic() - debut, 1),
                                tour="ok (travail en cours : lot #%s)"
                                % travail.get("id"),
                                travail={"lot": travail.get("id"),
                                         "state": travail.get("state")})
                out["tour"] = "reponse vue, tour non termine"
        elif siege_ is not None and sommeil_auto(etat):
            # #6013 : la passe de decoupage a repose le sommeil avant le tour
            lever_sommeil(db, siege_)
        elif alternatives and time.monotonic() - debut >= attente / 2:
            # Reserve the remaining half of the SAME time budget for one
            # fresh, driven, free target. Never replace a delivered probe.
            cible, _ = revalider(db, par_charge(
                db, [r for r in alternatives if r["name"] != row["name"]]))
            reste = fin - time.monotonic()
            if cible is not None and reste > 0:
                motif = (budget_vu or ("pause operateur" if pause_vue else
                         "sonde non remise, cible %s" % (etat.get("status") or "?")))
                attendu = round(time.monotonic() - debut, 1)
                resultat = _probe(db, cible, sha, reste, hote_mesure)
                resultat["remplacement"] = {
                    "cible_nommee": row["name"], "remplacante": cible["name"],
                    "raison": motif, "attente_s": attendu,
                    "non_lus": charge(db, cible["name"])}
                resultat["tentative_precedente"] = dict(out, attente=motif)
                return resultat
        time.sleep(min(2.0, max(0.0, fin - time.monotonic())))
    # #5034: an observed pause remains evidence even if the target is free now.
    if out["remise_s"] is None and (budget_vu or pause_vue):
        out["concluant"] = False
        out["tour"] += " (attente %s)" % (budget_vu or "pause operateur")
    # #4089 (canon §3) : seul un negatif est concluant. Remis sans tour
    # termine, ou retenu par une attente budget : non concluant, nomme.
    if out["remise_s"] is not None and (budget_vu or out["tour"] != (
            "remis, sans reponse de l'outil") or not turn_finished(
                db, row["name"], livre)):
        out["concluant"] = False
        if budget_vu:
            out["tour"] = "%s (attente %s)" % (out["tour"], budget_vu[:200])
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="sante du courrier d'un hote (#1155)")
    parser.add_argument("--hote", required=True)
    parser.add_argument("--sonde", default="auto",
                        help="auto (premiere persona menee libre), jamais, "
                        "siege (siege de sonde force, temoin #6106) ou un nom")
    parser.add_argument("--serveur", action="store_true",
                        help="hote sans executant : sonde croisee vers un autre hote")
    parser.add_argument("--attente", type=float, default=DEFAULT_ATTENTE)
    parser.add_argument("--souffrance", type=float, default=DEFAULT_SOUFFRANCE)
    parser.add_argument("--enchainement", type=float, default=ENCHAINEMENT_S)
    parser.add_argument("--attente-cible", type=float, default=DEFAULT_ATTENTE_CIBLE,
                        help="attente d'une cible nommee occupee avant une remplacante")
    parser.add_argument("--sha", default="", help="commit en cours d'installation")
    parser.add_argument("--unite-desactivee", action="append", default=[],
                        metavar="NOM",
                        help="agent dont l'unite runner est desactivee ou masquee "
                        "sur l'hote sonde : son courrier en attente est un "
                        "avertissement, jamais un KO (repeter par agent)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    # le rapport existe des le depart : toute erreur (base, sonde, courrier)
    # sort en JSON KO, jamais en trace vide (#2190).
    rapport = {"hote": args.hote, "verdict": "ko", "personas": 0,
               "sha": args.sha, "souffrance": [], "souffrance_en_tour": [],
               "sans_executeur": [],
               "sans_executeur_vidange": [], "ferme": None,
               "sans_objet": None,
               "sans_executeur_desactive": [],
               "boites_mortes": [], "canal_humain": [],
               "sonde": None, "pourquoi": None, "remplacement": None,
               "attente_s": args.attente,
               "souffrance_s": args.souffrance}
    conn = None
    erreur_base = None
    try:
        conn = db_mod.connect(config.load())
    except Exception as exc:  # noqa: BLE001 — l'outil n'a pas pu tourner
        if not args.serveur:
            # #3976 : configuration absente ou base injoignable depuis la
            # machine qui fait tourner la sonde : rien n'a ete constate sur
            # l'hote sonde. Non concluant (canon §3), jamais un KO qui
            # remettrait l'hote en arriere. Le serveur garde le KO : la base
            # est la sienne et vient d'etre redemarree.
            rapport.update(verdict="non-concluant",
                           erreur="%s: %s" % (type(exc).__name__, exc))
            print(json.dumps(rapport, ensure_ascii=False) if args.json
                  else "courrier %s : sonde non concluante (%s)"
                  % (args.hote, rapport["erreur"]))
            return 3
        erreur_base = exc
    try:
        if erreur_base is not None:
            raise erreur_base
        now = time.time()
        # #7785 : un agent dont l'unite runner a ete volontairement desactivee
        # ou masquee sur cet hote n'attend aucun executeur. Son courrier est un
        # avertissement nomme avec le geste de retrait definitif, pas un KO :
        # le staging ne doit pas revenir en arriere pour un retrait choisi.
        desactivees = {n for n in (args.unite_desactivee or []) if n}
        rows = personas(conn, args.hote)
        rapport["personas"] = len(rows)
        menables = [r for r in rows if r["name"] not in desactivees]
        tolerees = [r for r in rows if r["name"] in desactivees]
        souffrance = sans_retires(conn, stuck(conn, menables, args.souffrance, now))
        sans = sans_retires(conn, sans_executeur(conn, menables, args.souffrance, now))
        # #9781 : sur un hote a prises fermees (draining/returning), le
        # courrier actif sans bail attend le retour par construction ; il ne
        # prouve pas une chaine de remise en panne. Il est nomme a part et ne
        # fait pas un KO. #9946 : sans aucune remise possible avant le retour,
        # il classe la sonde `sans-objet` (attendue, non reportee), avec son
        # motif explicite ; une remise reelle reste une preuve et garde `ok`.
        ferme = hote_ferme(conn, args.hote)
        sans_vidange = []
        if ferme is not None and sans:
            sans_vidange, sans = sans, []
            for constat in sans_vidange:
                # Le motif propre a l'agent (bloque, sans bail) reste lisible :
                # l'hote ferme explique l'attente, il ne l'efface pas.
                constat["motif_agent"] = constat.get("motif")
                constat["motif"] = (
                    "hote %s en %s, prises fermees : aucun executeur ne peut "
                    "servir ce courrier avant le retour"
                    % (args.hote, ferme.get("mode")))
        if ferme is not None and souffrance:
            # #11138 : prises fermees, `begin_turn` refuse tout tour sauf celui
            # de la sonde de retour (#7799, #8552) : un bail vivant ne lit pas
            # le courrier ordinaire avant la reouverture. Son courrier attend
            # le retour par construction, comme celui d'un agent sans bail ;
            # ce n'est pas une panne de la chaine de remise (staging 2.48.0
            # revenu en arriere sur AG1 le 25/12 pour un courrier anterieur a
            # l'installation).
            for constat in souffrance:
                constat["motif_agent"] = "bail vivant, aucun tour hors sonde"
                constat["motif"] = (
                    "hote %s en %s, prises fermees : aucun tour ordinaire ne "
                    "peut servir ce courrier avant le retour"
                    % (args.hote, ferme.get("mode")))
            sans_vidange, souffrance = sans_vidange + souffrance, []
        rapport["ferme"] =({"mode": ferme.get("mode"),
                             "generation": ferme.get("generation")}
                            if ferme is not None else None)
        sans_desactive = sans_retires(
            conn, courrier_desactive(conn, tolerees, args.souffrance, now))
        for constat in sans_desactive:
            constat["motif"] = (
                "unite d'executeur desactivee ou masquee sur cet hote : aucun "
                "executeur attendu ; si le retrait est definitif, "
                "ameesh agent retire %s" % constat["destinataire"])
        toutes = toutes_personas(conn, args.hote)
        mortes = dead_letters(conn, args.hote, toutes)
        canal = canal_humain(conn, args.hote, now, toutes)
        pool = menables
        # #9946 : un serveur sans executant n'a aucune persona locale par
        # construction ; sa chaine se prouve par une sonde croisee vers un
        # autre hote. L'absence de persona locale n'y est donc pas un motif
        # « sans persona menee » : le doute y reste non concluant.
        croise = args.serveur and not rows
        try:
            if croise:
                # le serveur sans executant n'a aucune persona locale : sa chaine
                # se prouve par une remise a travers lui, vers une persona menee
                # d'un autre hote (avis R2 B1 #1323).
                pool = [r for r in personas(conn) if r.get("host") != args.hote]
                cible, pourquoi, remplacement = selection(
                    conn, pool, args.sonde, args.attente_cible, now, croise=True)
            elif (args.sonde not in ("auto", "jamais", "siege")
                  and args.sonde in desactivees):
                # une cible nommee dont l'unite est volontairement eteinte ne
                # peut pas ouvrir de tour : non concluant, jamais un KO.
                cible, remplacement = None, None
                pourquoi = ("cible nommee %s : unite desactivee ou masquee sur "
                            "cet hote, aucun tour possible" % args.sonde)
            else:
                cible, pourquoi, remplacement = selection(
                    conn, pool, args.sonde, args.attente_cible, now)
        except SystemExit as exc:
            # une cible nommee absente est une erreur de sonde, pas une trace
            # vide : le rapport KO la porte (#2190).
            raise RuntimeError("sonde invalide : %s" % exc) from None
        rapport["remplacement"] = remplacement
        resultat = (probe(conn, cible, args.sha, args.attente, args.hote, alternatives=pool)
                    if cible is not None else None)
        # #11534 : la souffrance est relue apres la sonde (et l'attente de la
        # cible nommee) : un destinataire en tour ou qui enchaine ses tours
        # n'est pas une chaine en panne ; ecarte, il reste nomme au rapport.
        souffrance, souffrance_en_tour = confirmer_souffrance(
            conn, souffrance, time.time(), args.enchainement)
        if resultat is not None and resultat.get("remplacement"):
            remplacement = resultat["remplacement"]
            pourquoi = "remplacante %s : %s" % (remplacement["remplacante"], remplacement["raison"])
        # #9946 : hote en drainage ou sans persona menee, sans remise possible :
        # motif explicite et classement `sans-objet` (ni KO, ni report sans
        # fin). Seul un etat attendu est ainsi classe ; le doute reste strict.
        # La sonde croisee d'un serveur sans executant n'est jamais sans objet.
        # #10630 : sur un hote ferme, une sonde envoyee mais jamais remise est
        # cet etat attendu, pas un KO.
        motif = None if croise else sans_objet(
            ferme, [r for r in menables if driven(r, now)],
            sans_vidange, resultat, args.hote, args.sonde)
        bloquant = bool(souffrance or sans)
        verdict = "ok"
        if bloquant:
            verdict = "ko"
        elif (resultat is not None and resultat["delai_s"] is None
              and resultat.get("concluant", True) and motif is None):
            verdict = "ko"
        elif resultat is not None and resultat["delai_s"] is None:
            verdict = "non-concluant"
        elif sans_vidange and not (resultat is not None
                                   and resultat.get("delai_s") is not None):
            # #9781 : le courrier en attente du retour n'est pas une preuve de
            # panne. Non concluant, jamais un KO ; une remise reelle sur une
            # persona menee reste une preuve et garde le verdict ok.
            verdict = "non-concluant"
        elif resultat is None:
            verdict = "sans-sonde"
        if motif is not None and verdict in ("non-concluant", "sans-sonde"):
            verdict = "sans-objet"
            pourquoi = motif["raison"]
        elif sans_vidange and verdict == "non-concluant":
            raison_ferme = (
                "hote %s en %s, prises fermees : %d courrier(s) actif(s) en "
                "attente du retour"
                % (args.hote, (ferme or {}).get("mode") or "?",
                   len(sans_vidange)))
            pourquoi = ("%s ; %s" % (pourquoi, raison_ferme)
                        if pourquoi else raison_ferme)
        rapport.update(verdict=verdict, souffrance=souffrance,
                       souffrance_en_tour=souffrance_en_tour,
                       sans_executeur=sans,
                       sans_executeur_vidange=sans_vidange,
                       # #9946 : le motif n'est publie que si le verdict est
                       # bien `sans-objet` ; un KO ou une non-conclusion ne
                       # porte jamais un motif d'excuse.
                       sans_objet=(motif if verdict == "sans-objet" else None),
                       sans_executeur_desactive=sans_desactive,
                       boites_mortes=mortes,
                       canal_humain=canal, sonde=resultat, pourquoi=pourquoi,
                       remplacement=remplacement)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 — le rapport KO porte l'erreur
        rapport.update(verdict="ko",
                       erreur="%s: %s" % (type(exc).__name__, exc))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — la fermeture ne masque pas le verdict
                pass

    resultat = rapport["sonde"]
    if args.json:
        print(json.dumps(rapport, ensure_ascii=False))
    else:
        print("courrier %s : %d persona(s), souffrance %s, sans executant %s, "
              "boites mortes %s, canal humain %s"
              % (args.hote, rapport["personas"], rapport["souffrance"] or "aucune",
                 rapport["sans_executeur"] or "aucun",
                 rapport["boites_mortes"] or "aucune",
                 rapport["canal_humain"] or "aucun"))
        if rapport["sans_executeur_desactive"]:
            print("courrier %s : unite desactivee ou masquee sur cet hote "
                  "(avertissement, pas un KO) : %s"
                  % (args.hote, ", ".join(
                      "%s (%d message(s) en attente, retrait definitif : "
                      "ameesh agent retire %s)" % (
                          constat["destinataire"], constat["n"],
                          constat["destinataire"])
                      for constat in rapport["sans_executeur_desactive"])))
        if rapport.get("souffrance_en_tour"):
            print("courrier %s : en attente derriere des tours (pas un KO) : %s"
                  % (args.hote, ", ".join(
                      "%s (message %s, %ss, %s)" % (
                          c["destinataire"], c["message"], c["age_s"], c["motif"])
                      for c in rapport["souffrance_en_tour"])))
        if rapport.get("sans_executeur_vidange"):
            print("courrier %s : hote %s a prises fermees, courrier en attente "
                  "du retour (%s) : %s"
                  % (args.hote, (rapport.get("ferme") or {}).get("mode") or "?",
                     "sans objet, pas un KO et non reporte"
                     if rapport.get("sans_objet") else "non concluant, pas un KO",
                     ", ".join("%s (%d message(s), %ss)"
                               % (constat["destinataire"], constat["n"],
                                  constat["plus_ancien_s"])
                               for constat in rapport["sans_executeur_vidange"])))
        if rapport.get("erreur"):
            print("courrier %s : KO sonde (%s)" % (args.hote, rapport["erreur"]))
        elif rapport.get("sans_objet"):
            # #9946 : motif explicite, jamais un simple « non concluant ».
            print("courrier %s : sonde sans objet, non reportee (%s)"
                  % (args.hote, rapport["sans_objet"]["raison"]))
        elif resultat is None:
            print("courrier %s : sonde non passee (%s)"
                  % (args.hote, rapport["pourquoi"]))
        elif resultat["delai_s"] is None:
            print("courrier %s : %s sonde a %s, %s (message %s, attente %ss)"
                  % (args.hote, "KO" if resultat.get("concluant", True)
                     else "non concluante", resultat["destinataire"], resultat["tour"],
                     resultat["message"], args.attente))
        else:
            via = ""
            if resultat["hote_destinataire"] != args.hote:
                via = " (hote %s)" % resultat["hote_destinataire"]
            travail = resultat.get("travail") or {}
            if travail:
                via += " (travail en cours : lot #%s)" % travail.get("lot")
            print("courrier %s : sonde remise et accusee par %s en %ss (message %s)%s"
                  % (args.hote, resultat["destinataire"], resultat["delai_s"],
                     resultat["message"], via))
        if rapport.get("remplacement"):
            print("courrier %s : %s" % (args.hote, rapport["pourquoi"]))
        siege_ = (resultat or {}).get("siege")
        if siege_:
            print("courrier %s : siege de sonde %s, sommeil %s, %s"
                  % (args.hote, siege_["persona"],
                     "leve" if siege_["leve"] else "non leve",
                     siege_.get("retablissement") or siege_.get("pourquoi") or "-"))
    return {"ko": 1, "non-concluant": 3, "sans-objet": 4}.get(
        rapport["verdict"], 0)


if __name__ == "__main__":
    sys.exit(main())
