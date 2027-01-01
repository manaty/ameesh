# SPDX-License-Identifier: AGPL-3.0-only
"""`agent_mailbox` : messages durables entre agents.

Le dépôt d'un message est la seule écriture nécessaire : un trigger Postgres
émet `pg_notify('agent_mail', …)`, ce qui réveille l'exécuteur du destinataire.
La remise est faite par le hook du harnais, ou par l'exécuteur au lancement
d'un tour dont la consigne porte le message — toujours par le même protocole :
réserver (`reserve`), montrer, solder (`deliver`) la réservation qui porte son
jeton. Un message non remis est représenté par `delivered_at IS NULL`.

La boîte n'est que la file de distribution : chaque message déposé est aussi
écrit dans son **fil lisible** (`fil.record`, R12). Un corps illisible (vide,
JSON seul, binaire, bloc encodé) est refusé avant tout dépôt ; un fil
inaccessible ne fait jamais perdre le message.

Le SQL est dans le stockage (`storage.of(db).mailbox`, spec §10).
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from . import fastmail, fil, resident_queue, storage
from .config import NAME_RE
from .db import Db, DbError
from .storage.postgres import mailbox as _pg

#: projet du fil d'un agent (`fil.agent_project`), en SQL : son équipe s'il est
#: gouverné par le canon, sinon son chantier — pilote Postgres, alias de
#: compatibilité (voir `storage.postgres.mailbox`)
PROJECT_SQL = _pg.PROJECT_SQL

#: colonnes rendues pour un message (pilote Postgres ; alias de compatibilité)
MAIL_COLUMNS = _pg.MAIL_COLUMNS

#: #3892 : forme d'une clé d'idempotence d'envoi (stable, du client)
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")

#: #7625 : fenêtre d'un compte rendu identique au même destinataire. Un
#: compte rendu (rapport d'état, « rien à faire », note de veille) ne repart
#: pas avant cette fenêtre ; au-delà, c'est un rappel.
REPORT_REMIND_S = 6 * 3600.0
#: #7625 : messages relus pour retrouver le compte rendu précédent. Une boîte
#: plus chargée que cela en 6 h garde le comportement d'avant (un envoi).
REPORT_SCAN = 200
#: #7625 : forme d'une étiquette de compte rendu (`report`)
_REPORT_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,120}$")


def report_digest(body: str) -> str:
    """#7625 : l'empreinte du contenu d'un compte rendu (le texte exact)."""
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def report_last(db: Db, sender: str, recipient: str, report: str,
                fingerprint: str, *, now: float | None = None,
                limit: int = REPORT_SCAN) -> float | None:
    """#7625 : l'heure du dernier compte rendu identique encore dans la fenêtre.

    Un compte rendu est identifié par son étiquette (`report`, rangée dans
    `payload.report`) et par l'empreinte de son contenu
    (`payload.report_fingerprint`) : deux textes différents sont deux comptes
    rendus différents, même sous la même étiquette. Rend l'heure du dernier
    envoi s'il date de moins de `REPORT_REMIND_S`, sinon None (le compte
    rendu est dû).

    Lecture seule et tolérante : une source illisible ou un exécuteur médié
    (contrat fermé) ne supprime jamais un envoi — None, comme un compte rendu
    dû. La fenêtre est glissante : l'heure du message fait foi, pas une
    tranche d'horloge, si bien qu'un rappel ne part jamais moins de six heures
    après le précédent.
    """
    now = time.time() if now is None else float(now)
    if not report or not fingerprint:
        return None
    from .agent_names import resolve as resolve_agent_name
    try:
        if storage.is_remote(db):
            return None
        sender = resolve_agent_name(sender, db=db, operation="mail.report")
        recipient = resolve_agent_name(recipient, db=db, operation="mail.report")
        rows = storage.of(db).mailbox.history(recipient, int(limit))
    except Exception:  # noqa: BLE001 — une lecture qui échoue ne supprime rien
        return None
    last = None
    for row in rows:
        try:
            ts = float(row.get("created_ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts <= 0 or ts < now - REPORT_REMIND_S:
            continue
        charge = row.get("payload")
        if isinstance(charge, str):
            try:
                charge = json.loads(charge)
            except (TypeError, ValueError):
                continue
        if not isinstance(charge, dict):
            continue
        if (str(row.get("sender") or "") == sender
                and charge.get("report") == report
                and charge.get("report_fingerprint") == fingerprint):
            last = ts if last is None else max(last, ts)
    return last


def report_due(db: Db, sender: str, recipient: str, report: str,
               fingerprint: str, *, now: float | None = None,
               limit: int = REPORT_SCAN) -> bool:
    """#7625 : ce compte rendu est-il dû (aucun identique dans la fenêtre) ?"""
    return report_last(db, sender, recipient, report, fingerprint, now=now,
                       limit=limit) is None


def _report_label(report: str) -> str:
    """Normalise et vérifie une étiquette de compte rendu (#7625)."""
    label = str(report or "").strip()
    if not _REPORT_LABEL_RE.match(label):
        raise ValueError("invalid report label: %r" % (report,))
    return label


def _replay_id(mailbox, message_id: int, body: str, work_item_id: str | None,
               key: str) -> int:
    """#3892 : l'id d'un message déjà déposé sous `key`, s'il est bien le même.

    Une clé réutilisée pour un autre corps ou un autre lot est un refus
    déterministe : la rendre comme « envoyé » ferait croire livrée une demande
    qui n'est jamais partie (#3889, relecture cx1 : lier la clé au corps
    original et refuser tout écart).
    """
    existing = mailbox.get(int(message_id))
    if existing is None:
        raise ValueError("idempotency key %r: message %d not found" % (key, message_id))
    same_body = (existing.get("body") or "") == (body or "")
    same_lot = (existing.get("work_item_id") or "") == (work_item_id or "")
    if not (same_body and same_lot):
        raise ValueError("idempotency key %r already used for another message" % (key,))
    return int(message_id)


#: #7668 : le canon n'a pas répondu sur un correspondant (non configuré,
#: illisible, ou nom absent). L'inconnu est privé, jamais « pas un avatar ».
_UNKNOWN_QUALIFICATION = object()


def _canon_private(cfg, name: str):
    """#7668 : confidentialité de la fiche de `name`, ou `_UNKNOWN_QUALIFICATION`.

    Repli d'une session médiée, à qui le contrat 1.1 ne sert pas `agents.get` :
    le canon du poste reste la seule déclaration lisible. Seule une carte
    effectivement lue est une réponse ; un canon absent ou illisible, ou un nom
    qu'il ne déclare pas, reste une qualification inconnue. Aucune erreur ne
    remonte (le courrier ne dépend pas de cette lecture)."""
    try:
        from . import canon as canon_mod
        if cfg is None or not canon_mod.configured(cfg):
            return _UNKNOWN_QUALIFICATION
        found = False
        for canon in canon_mod.from_config_all(cfg):
            if (not getattr(canon, "readable", True)
                    or getattr(canon, "federation_partial", False)
                    or getattr(canon, "scope_unread", ())
                    or any(f.code == "member-absent" for f in getattr(canon, "load_findings", ()))):
                return _UNKNOWN_QUALIFICATION
            agent = canon.agent(name)
            if agent is not None:
                found = True
                if (fil.card_private_correspondent(agent)
                        or getattr(getattr(agent, "fiche", None), "untrusted", False)):
                    return True
        if found:
            return False
    except Exception:  # noqa: BLE001 — qualification indisponible, pas un refus
        return _UNKNOWN_QUALIFICATION
    return _UNKNOWN_QUALIFICATION


def _avatar_correspondence(db, *agents) -> bool:
    """#7668 : l'un des correspondants est-il un avatar (`releve: preference`) ?

    Lecture faite au même point que la copie R12 (dans `record`, donc après le
    COMMIT quand elle est différée). Le courrier n'est jamais retenu ; seule
    sa copie lisible dépend de la réponse. Une panne de registre répond
    « privé » : la copie est omise plutôt que de publier le corps d'un avatar
    par défaut (B P2 ameesh-cx2). Un contrat médié qui ne sert pas `agents.get`
    n'est pas une panne : le canon local qualifie encore les correspondants.
    Seule une carte lue et ordinaire applique la règle historique du fil
    (#515) ; une qualification inconnue reste privée (B P2 auditeur/cx2)."""
    try:
        from . import registry
        rows = [registry.get(db, name) for name in agents]
    except Exception as exc:  # noqa: BLE001 — décision ci-dessous
        from .mediated_executor.contract import NotSupportedRemotely
        if not isinstance(exc, NotSupportedRemotely):
            return True
        return any(_canon_private(getattr(db, "cfg", None), name) is not False
                   for name in agents)
    from . import canon as canon_mod
    with canon_mod.configured_cache():
        return any(fil.private_correspondent(row, getattr(db, "cfg", None)) for row in rows)


#: #9887 : une annonce de tête **ouvre** sur l'annonce elle-même (après un
#: rappel de lot éventuel) : « nouvelle tête <sha> », « gel <sha> »,
#: « re-frozen at <sha> », « corrigé sur <sha> »… Un texte qui commence
#: autrement (« Sur <sha>, … », « Précision … », « BLOCKED @<sha> ») n'est pas
#: une annonce et réveille (B cx2 #51341).
_HEAD_ANNOUNCEMENT = re.compile(
    r"""(?ix)
    ^\s*
    (?:relecture\s+\#\d+\s*[,:]\s*)?          # « Relecture #9833, … »
    (?:\#\d+\s*[:\-—]?\s*)?                   # rappel de lot
    (?:
        nouvelle\s+t[êe]te(?:\s+gel[ée]e)?
      | nouveau\s+gel
      | gel\b | freeze\b | frozen\b
      | re-?frozen\b
      | regel[ée]\b
      | corrig[ée]\b
      | correction\s+pouss[ée]e\s+et\s+gel[ée]e
      | correctif\s+gel[ée]
      | B\s+(?:trait[ée]|corrig[ée])
      | your\s+B\b.*?\bfixed\s+in
      | fixed\s+in
    )""")

#: #9887 (B cx2 #51341) : une annonce ne retient pas un arrêt ou un danger —
#: « arrête la revue », « une faille »… réveillent.
_HEAD_STOP = re.compile(
    r"(?i)\b(?:arr[êe]te[rz]?|stop|annule[rz]?|suspend[rz]?|failles?|"
    r"probl[èe]mes?|r[ée]gressions?|incidents?|dangers?|urgence|urgent|"
    r"attention)\b")

#: #9887 : une négation ou un point resté ouvert réveille (« ne sont pas
#: vérifiés », « B non traité », « le B reste ouvert »). « je ne fusionne
#: pas » est une information sur l'auteur, pas une consigne au relecteur.
_HEAD_NEGATIVE = re.compile(
    r"""(?ix)
    (?<![Jj]e\s)
    (?:
        \bne\s+(?:\w+\s+){0,3}pas\b
      | \bn['’](?:\w+\s+){0,3}pas\b
      | \bnon\s+(?:corrig[ée]e?s?|trait[ée]e?s?|lev[ée]e?s?|v[ée]rifi[ée]e?s?|fait[e]?s?)\b
      | \bpas\s+(?:encore\s+)?(?:corrig[ée]e?s?|trait[ée]e?s?|lev[ée]e?s?|v[ée]rifi[ée]e?s?|fait[e]?s?)\b
      | \breste(?:nt)?\s+(?:ouvert[e]?s?|dû|due|dus|dues)\b
    )""")

#: #9887 (B cx2 #51341) : une instruction ou une demande réveille, **où
#: qu'elle soit** — y compris sur la ligne de l'annonce : « Nouvelle tête
#: <sha> ; vérifie les droits… » n'est pas une simple annonce. Les formes sont
#: cherchées au début d'une proposition (début, ou après `.` `;` `,` `:` `—`
#: et un saut de ligne) pour ne pas confondre le participe « corrigé » avec
#: l'impératif « corrige ».
_HEAD_INSTRUCTION = re.compile(
    r"""(?ix)
    (?:^|[\n.;:,!?—])\s*
    (?:merci\s+de\s+|please\s+|pri[èe]re\s+de\s+)?
    (?:
        v[ée]rifie[rz]? | v[ée]rifions | relis | relisez | relisons
      | regarde[rz]? | lis | lisez | confirme[rz]? | r[ée]ponds | r[ée]pondez
      | dis | dites | pr[ée]cise[rz]? | corrige[rz]? | pousse[rz]?
      | fusionne[rz]? | d[ée]ploie[rz]? | lance[rz]? | bloque[rz]?
      | arr[êe]te[rz]? | reprends | reprenez | applique[rz]? | fais | faites
      | pense[rz]? | oublie[rz]? | tiens | tenez | pr[ée]viens | pr[ée]venez
      | donne[rz]? | envoie[rz]? | [ée]cris | [ée]crivez | ouvre[rz]?
      | ferme[rz]? | mets | mettez | prends | prenez | laisse[rz]?
      | continue[rz]? | commence[rz]? | termine[rz]? | teste[rz]?
      | rejoue[rz]? | compare[rz]? | choisis | choisissez | propose[rz]?
      | d[ée]cide[rz]? | tranche[rz]? | explique[rz]? | inspecte[rz]?
      | contr[ôo]le[rz]? | valide[rz]?
      | v[ée]rifier | relire | lire | regarder | confirmer | r[ée]pondre
      | dire | pr[ée]ciser | corriger | pousser | fusionner | d[ée]ployer
      | lancer | bloquer | arr[êe]ter | attendre | reprendre | appliquer
      | faire | penser | oublier | tenir | pr[ée]venir | donner | envoyer
      | [ée]crire | ouvrir | fermer | mettre | prendre | laisser | continuer
      | commencer | terminer | tester | rejouer | comparer | choisir
      | proposer | d[ée]cider | trancher | expliquer | inspecter | contr[ôo]ler
      | valider | noter | compter
    )\b
    """)

#: #9887 : une demande ou une adresse directe au relecteur réveille, au fil
#: de la phrase comme sur la ligne de l'annonce.
_HEAD_REQUEST = re.compile(
    r"""(?ix)
    \b(?:
        merci | please | svp | s['’]il\s+vous\s+pla[îi]t
      | il\s+faut | il\s+reste\s+à | reste\s+à
      | (?:nous\s+)?(?:te|vous)\s+(?:demandons?|demande|demandez|prions?|prie|priez)
      | (?:peux|peut|pouvez|pourrais|pourriez|veux|voulez|souhaites|souhaitez)
        (?:[- ](?:tu|vous|on))?
      | j['’]attends | en\s+attente | dans\s+l['’]attente
      | attendu(?:e|s|es)? | attends? | attendez
      | \bdemande(?:nt|r|z)?\b | \bsouhaite(?:nt)?\b
      | \bn[ée]cessaire\b | \brequis(?:e|es)?\b | \bbesoin\b
      | \b(?:dû|due|dus|dues)\b
      | \btu\s+ | \bvous\s+ | \btoi\b
      | (?:à|de|sans|avant\s+de|pour)\s+(?:v[ée]rifier|relire|lire|regarder|
            confirmer|r[ée]pondre|dire|pr[ée]ciser|corriger|pousser|fusionner|
            d[ée]ployer|lancer|bloquer|arr[êe]ter|attendre|reprendre|appliquer|
            faire|penser|oublier|tenir|pr[ée]venir|donner|envoyer|[ée]crire|
            ouvrir|fermer|mettre|prendre|laisser|continuer|commencer|terminer|
            tester|rejouer|comparer|choisir|proposer|d[ée]cider|trancher|
            expliquer|inspecter|contr[ôo]ler|valider|noter|compter)\b
      | \bneed(?:s|ed)?\b | \bmust\b | \bshould\b
    )""")

#: #9887 (B cx2 #51352) : le texte qui suit l'annonce doit tenir **entier**
#: dans un vocabulaire fermé d'information (constats et états). Tout mot
#: inconnu réveille : « et consulte le rapport » échoue sur « consulte »,
#: comme toute instruction absente de la liste. Le défaut est actif, jamais
#: une liste ouverte de verbes à interdire.
_HEAD_REPORT_WORDS = frozenset("""
nouvelle tête tete gelée gelee nouveau gel freeze frozen regelé reglee
b corrigé corrigée corrigés corrigées correction poussée poussee poussees
correctif fixé fixée fixed base branche origin prévalidation prevalidation
concluante module modules ci sql api ok vert verte verts vertes contrôles
statiques relu relue relus relues levé levée levés levées traité traitée
traités traitées ouvert ouverte ouverts ouvertes couvert couverte
couverts couvertes dû due dus dues avis configuration
le la les l un une des du de d et est sont sur a à au aux en dans avec pour par
après avant depuis ce cet cette ces qui que quoi dont si quand lorsque pendant
comme afin tandis alors
ton ta tes votre vos mon ma mes son sa ses notre nos leur leurs
je j ne pas non plus encore tout tous toute toutes rien aucune aucun seul seule
seuls seules chaque plusieurs deux trois quatre cinq six sept huit neuf dix
premier première dernier dernière
ai as avons avez ont avait avaient sommes êtes était étaient y qu c n s
pilote
after your at in on by from with the this these it we i no nothing only green
red to you is are and of for be been has have was were will would
staging github git
""".split())

#: #9887 : phrases d'information fixes, retirées avant le contrôle du
#: vocabulaire pour ne pas y faire entrer leurs verbes conjugués.
_HEAD_FIXED = re.compile(
    r"""(?ix)
    (?:ce\s+qui\s+change(?:\s+depuis\s+ton\s+avis)?)
  | (?:je\s+ne\s+fusionne\s+pas)
  | (?:le\s+pilote\s+s['’]en\s+charge)
  | (?:re-?frozen)
  | (?:gate-preempted)
  | (?:after\s+your\s+B\d?(?:\s*/\s*B\d?)?)
  | (?:tests?\s*:)
  | (?:tests?\s+ciblés?\s+\d+\s+verts?)
  | (?:test_\w+(?:\s+et\s+test_\w+)*\s+verts?)
  | (?:tests?\s+verts?)
    """)

#: #9887 : la tête est citée par ses 12 premiers caractères au moins.
_HEAD_SHA = re.compile(r"(?i)\b[0-9a-f]{12,40}\b")


def _head_tail_is_report(tail: str) -> bool:
    """Le texte qui suit l'annonce tient-il dans le vocabulaire du constat ?

    Les SHA, nombres, ponctuation et mises en forme sont ignorés ; les
    phrases d'information fixes (`_HEAD_FIXED`) sont retirées. Tout autre mot
    doit appartenir au vocabulaire fermé : un impératif inconnu, un connecteur
    suivi d'une action (« et consulte… ») ou un texte additionnel ambigu
    réveille. Le défaut est actif (B cx2 #51352).
    """
    text = _HEAD_SHA.sub(" ", str(tail or ""))
    text = _HEAD_FIXED.sub(" ", text)
    for word in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]+", text):
        if word.lower() not in _HEAD_REPORT_WORDS:
            return False
    return True


def _announces_head(body: str, head: str) -> bool:
    """#9887 : le message n'annonce-t-il que cette tête gelée ?

    L'avis doit **ouvrir** sur l'annonce de la tête (« nouvelle tête <sha> »,
    « gel <sha> », « re-frozen at <sha> », « corrigé sur <sha> »…) et citer
    ses 12 premiers caractères ; une réponse, une précision ou une instruction
    qui commence autrement réveille. Une question ou une exclamation
    n'annonce jamais (#231383, B1 #45616). Un arrêt, un danger, une négation,
    une instruction ou une demande — **y compris sur la ligne de l'annonce** —
    réveillent (B cx2 #51341). Le texte qui suit l'annonce doit en outre tenir
    entier dans le vocabulaire fermé du constat (`_head_tail_is_report`) : un
    impératif inconnu, même après un connecteur, réveille (B cx2 #51352).
    Le silence ne se devine pas.
    """
    text = str(body or "")
    sha = str(head or "").strip().lower()
    if len(sha) < 12 or "?" in text or "!" in text or sha[:12] not in text.lower():
        return False
    match = _HEAD_ANNOUNCEMENT.match(text)
    if not match:
        return False
    if _HEAD_STOP.search(text) or _HEAD_NEGATIVE.search(text):
        return False
    if _HEAD_INSTRUCTION.search(text) or _HEAD_REQUEST.search(text):
        return False
    return _head_tail_is_report(text[match.end():])


def _review_notice_head(db: Db, sender: str, recipient: str, kind: str,
                        payload: dict | None, work_item_id: str | None,
                        body: str) -> str:
    """#8118/#9887 : tête gelée qu'une annonce de `sender` double sans réveiller.

    Rend le SHA de la dernière tête gelée quand `body` annonce cette tête, que
    `sender` est l'auteur du contenu gelé, que `recipient` est un relecteur
    désigné au verdict encore dû sur cette tête et que le lot est en `qa`.
    La demande de relecture peut être livrée ou réservée : le siège reste dû
    tant qu'aucun verdict n'a été rendu sur cette tête (#9887). Rend "" sinon :
    l'avis reste actif.

    Le dépôt (`send_passive_notice`) relit sous le verrou du destinataire : un
    verdict ou un nouveau gel qui gagne entre cette lecture et le dépôt garde
    le réveil (B #231419, #9887). Un humain, le système, un urgent, une
    réponse, une consigne d'un autre agent et tout avis après un verdict rendu
    réveillent toujours ; une erreur de lecture laisse le message actif,
    jamais perdu.
    """
    if kind != "notify":
        return ""
    if payload is not None and not isinstance(payload, dict):
        return ""
    if (payload or {}).get("urgent") or (payload or {}).get("human"):
        return ""
    if not str(work_item_id or "").strip().isdigit():
        return ""
    if not sender or sender.startswith("human:") or sender == "ameesh":
        return ""
    try:
        # #8118 : la lecture du siège est dans le stockage ; un pilote qui ne
        # la sert pas rend "", et l'avis reste actif.
        head = storage.of(db).mailbox.review_notice_head(
            sender, recipient, int(work_item_id))
        return head if _announces_head(body, head) else ""
    except Exception:  # noqa: BLE001 - un avis reste actif plutôt que perdu
        return ""


#: #10609 : fenêtre dans laquelle un porteur « composition automatique » créé
#: pour le destinataire prouve que `paquet-auto` compose ce projet (le tic est
#: horaire ; trois créneaux couvrent un créneau sauté sans paquet).
PACKET_AUTO_WINDOW_S = 3 * 3600
_PACKET_AUTO_TITLE = "composition automatique"


def _packet_ready_notice(db: Db, sender: str, recipient: str, kind: str,
                         payload: dict | None, work_item_id: str | None,
                         body: str) -> bool:
    """#10609 : l'avis « lot prêt pour le paquet » d'un auteur à son pilote,
    pendant que `paquet-auto` compose, part-il sans réveil ?

    Vrai quand `sender` porte le lot, que le lot est `validated` (verdicts
    acquis, il attend son paquet) et que `recipient` tient un porteur
    « composition automatique » du même projet créé depuis moins de
    `PACKET_AUTO_WINDOW_S` : le composeur sans agent prend les candidats
    prêts, le pilote n'a aucun geste à faire (environ 5 tours de mesh-design
    par jour sans geste, mesure de l'auditeur du 15/12). Le message reste lu
    au tour suivant du pilote. Un urgent, un humain, une question, une
    réponse, un lot dans un autre état ou une lecture impossible gardent le
    réveil.
    """
    if kind != "notify" or "?" in str(body or ""):
        return False
    if payload is not None and not isinstance(payload, dict):
        return False
    if (payload or {}).get("urgent") or (payload or {}).get("human"):
        return False
    if not str(work_item_id or "").strip().isdigit():
        return False
    if not sender or sender.startswith("human:") or sender == "ameesh":
        return False
    if storage.is_remote(db):
        return False
    try:
        from . import packet_composition
        work = storage.of(db).work
        lot = work.get_brief(int(work_item_id))
        if not lot or lot.get("state") != "validated" \
                or str(lot.get("assignee") or "") != sender \
                or packet_composition.is_carrier(branch=str(lot.get("branch") or ""),
                                                 title=str(lot.get("title") or "")):
            return False
        app = str(lot.get("app") or "")
        since = time.time() - PACKET_AUTO_WINDOW_S
        for row in work.items(state=None, assignee=recipient, limit=30):
            title = str(row.get("title") or "")
            if (str(row.get("app") or "") == app
                    and packet_composition.HOURLY_TITLE_RE.match(title)
                    and _PACKET_AUTO_TITLE in title
                    and float(row.get("created_ts") or 0.0) >= since):
                return True
        return False
    except Exception:  # noqa: BLE001 - un avis reste actif plutôt que perdu
        return False


def _recipient_primary(db: Db, recipient: str) -> str:
    """Nom primaire du destinataire, celui sous lequel sa boîte est lue.

    #9570 (B cx2 #239436) : une identité du canon momentanément absente du
    registre (vidage, poste de son hôte éteint) n'y a pas d'alias ; la fiche
    admise du canon configuré résout alors l'alias, sinon le courrier, rangé
    sous l'alias, resterait invisible après la réinscription (`unread` lit le
    primaire). Un canon illisible ou ambigu, ou une session médiée, laisse le
    nom tel quel."""
    from .agent_names import resolve as resolve_agent_name
    primary = resolve_agent_name(recipient, db=db, operation="mail.send")
    cfg = getattr(db, "cfg", None)
    if primary != recipient or not NAME_RE.match(recipient or "") or cfg is None \
            or storage.is_remote(db):
        # Exécuteur médié : `agents.get` n'est pas admis depuis une session ;
        # le registre seul résout, comme avant #9570.
        return primary
    try:
        from . import canon as canon_mod
        from . import canon_sync
        if not canon_mod.configured(cfg) or storage.of(db).agents.get(recipient) is not None:
            return primary
        return canon_sync.declared_identity(canon_mod.from_config_all(cfg), recipient, db) \
            or primary
    except DbError:
        raise
    except Exception:  # noqa: BLE001 - canon unreadable or ambiguous: registry only
        return primary


def send(
    db: Db,
    sender: str,
    recipient: str,
    body: str,
    *,
    host: str | None = None,
    kind: str = "notify",
    payload: dict | None = None,
    work_item_id: str | None = None,
    signature: str | None = None,
    signature_key: str | None = None,
    signed_payload: str | None = None,
    nonce: str | None = None,
    created_us: int | None = None,
    expires_us: int | None = None,
    allow_structured: bool = False,
    thread: bool = True,
    thread_meta: dict | None = None,
    after_commit: list | None = None,
    idempotency_key: str | None = None,
    report: str | None = None,
    report_fingerprint: str | None = None,
    in_reply_to: int | None = None,
) -> int | None:
    """Dépose un message pour UN destinataire, l'écrit dans son fil. Renvoie son id.

    Les champs `signed_*` viennent de `authority.sign_message` : un message
    signé fixe son propre horodatage (c'est lui qui est couvert par la
    signature) et son échéance.

    `allow_structured` lève le refus des corps illisibles (tests et outils
    seulement). `thread=False` laisse l'écriture du fil à l'appelant (envoi à
    « all » regroupé en une entrée, import déjà écrit). `after_commit` (une
    liste) : l'écriture du fil y est ajoutée, à appeler par l'appelant après
    le commit de sa transaction — un envoi annulé n'en laisse aucune trace
    dans le fil externe. Projet du fil : celui du lot (`work_items.app`, L118c)
    quand le message est lié à un lot, sinon celui de l'expéditeur, sinon du
    destinataire — son équipe (`team`) s'il est gouverné par le canon, sinon
    son chantier —, sinon AMEESH_PROJECT, sinon `default` ; lot :
    `work_item_id`. Un courrier dont l'expéditeur ou le destinataire est un avatar
    (`releve: preference`) n'a hors lot aucune copie R12 : il reste dans la
    boîte et dans le journal (#7668).

    #3892 : `idempotency_key` (une chaîne stable du client, rangée dans
    `payload.idempotency_key`) rejoue un envoi dont la réponse s'est perdue.
    Un message déjà déposé par le même expéditeur vers le même destinataire
    sous cette clé est rendu tel quel, jamais déposé une seconde fois ; le
    dépôt reste exclusif par clé (index 0497 de #3889), y compris pour un
    exécuteur médié qui n'a pas cette lecture préalable. Une clé réutilisée
    pour un autre corps ou un autre lot est refusée (`ValueError`), jamais
    rendue comme envoyée.

    #7625 : un compte rendu (`report`, ou le marqueur `payload.report` posé
    par son producteur) identique au précédent pour ce destinataire ne repart
    pas avant `REPORT_REMIND_S` ; le message n'est alors pas déposé et le
    rendu est None. L'empreinte est celle du contenu (`report_fingerprint`,
    par défaut le corps) : un texte changé part tout de suite. Le marqueur
    (`payload.report` et `payload.report_fingerprint`) est posé par ce module.
    `idempotency_key` l'emporte : un envoi déjà dédoublonné par sa clé n'est
    pas réévalué.

    #7672 : `in_reply_to`, réservé à la surface publique de réponse, nomme la
    demande (`agent_mailbox.id`, `kind = 'request'`) à laquelle ce message
    répond. L'index unique partiel 0594 en fait l'autorité de l'unicité ; le
    dépôt ordinaire ne le pose jamais.
    """
    from .agent_names import resolve as resolve_agent_name
    sender = resolve_agent_name(sender, db=db, operation="mail.send")
    recipient = _recipient_primary(db, recipient)
    if report is None and isinstance(payload, dict):
        # Seul un producteur qui nomme son compte rendu est dédoublonné :
        # `info` marque un courrier passif, pas forcément un état inchangé.
        report = payload.get("report")
    if report is not None:
        report = _report_label(report)
        fingerprint = str(
            report_fingerprint
            or (payload or {}).get("report_fingerprint")
            or report_digest(body))
        if idempotency_key is None and not report_due(
                db, sender, recipient, report, fingerprint):
            return None
        payload = dict(payload or {})
        payload["report"] = report
        payload["report_fingerprint"] = fingerprint
    if idempotency_key is not None:
        idempotency_key = str(idempotency_key).strip()
        if not _IDEMPOTENCY_KEY_RE.match(idempotency_key):
            raise ValueError("invalid idempotency key: %r" % idempotency_key)
        if not storage.is_remote(db):
            mailbox = storage.of(db).mailbox
            existing = mailbox.by_idempotency_key(sender, recipient, idempotency_key)
            if existing is not None:
                return _replay_id(mailbox, existing, body, work_item_id, idempotency_key)
        payload = dict(payload or {})
        if payload.get("idempotency_key") not in (None, idempotency_key):
            raise ValueError("payload.idempotency_key does not match the key")
        payload["idempotency_key"] = idempotency_key
    fil.ensure_readable(body, allow_structured)
    # #8118/#9887 : un avis de l'auteur qui n'annonce que la tête déjà
    # désignée ne double pas le réveil du siège (livré ou réservé). Une réponse
    # (`in_reply_to`) reste toujours active : c'est le dialogue, jamais
    # l'annonce que la désignation porte déjà.
    passive_head = ""
    if in_reply_to is None:
        passive_head = _review_notice_head(db, sender, recipient, kind,
                                           payload, work_item_id, body)
        if not passive_head and _packet_ready_notice(
                db, sender, recipient, kind, payload, work_item_id, body):
            payload = dict(payload or {}, info=True, packet_auto=True)
    # #9886 (B relecteur impl-11) : la classification d'un verdict de blocage
    # et son dépôt forment une seule opération sous le verrou du lot. Le gel
    # tient la ligne `work_items` `FOR NO KEY UPDATE` jusqu'à son commit ; la
    # lecture du dernier gel et l'insertion se font donc après lui (ou avant
    # son balayage). Sans ce couplage, un gel B pouvait balayer la boîte entre
    # la lecture du gel A encore courant et l'insertion, laissant le courrier
    # de A actif ; au retour B→A, un envoi lisant B insérait `info` après la
    # restauration et le blocage actif ne réveillait plus.
    probe = {"sender": sender, "recipient": recipient, "body": body,
             "kind": kind, "payload": payload or {},
             "work_item_id": work_item_id}
    # Une demande de relecture prend déjà la ligne du lot `FOR NO KEY UPDATE`
    # dans son propre dépôt : la classer ici inverserait l'ordre des verrous
    # (elle attendrait le gel qui attend son `FOR SHARE`). Son corps décrit une
    # demande, pas un verdict : elle reste active, jamais requalifiée.
    review_request = (kind == "request" and isinstance(payload, dict)
                      and ("review_designation" in payload
                           or "review_request" in payload))
    # Une réponse reste active (c'est le dialogue, jamais l'annonce d'une
    # désignation) mais peut porter un verdict de blocage : #9886 (B impl-11)
    # la classe et la sérialise comme un envoi ordinaire, en gardant son fil
    # dans le dépôt (`send_reply` plus bas).
    verdict_mail = bool(not passive_head
                        and not storage.is_remote(db)
                        and not review_request
                        and _block_verdict_heads(probe))

    def deposit(target, payload):
        """Dépose le message dans `target` (connexion ou transaction)."""
        args = dict(host=host, kind=kind, payload=payload,
                    work_item_id=work_item_id, signature=signature,
                    signature_key=signature_key, signed_payload=signed_payload,
                    nonce=nonce, created_us=created_us, expires_us=expires_us)
        box = storage.of(target).mailbox
        if in_reply_to is None and passive_head:
            # Le dépôt relit le siège sous le verrou du destinataire : un
            # verdict ou un nouveau gel gagné entre la lecture et le dépôt
            # garde le réveil (B #231419, #9887). Un stockage qui ne sert pas
            # ce couplage dépose actif.
            return box.send_passive_notice(sender, recipient, body,
                                           passive_head=passive_head, **args)
        if in_reply_to is None:
            return box.send(sender, recipient, body, **args)
        # #7672 : la corrélation a son propre dépôt, refusé à l'exécuteur
        # médié ; le chemin ordinaire ne change pas de signature.
        return box.send_reply(sender, recipient, body,
                              in_reply_to=in_reply_to, **args)

    if verdict_mail:
        with db.transaction() as tx:
            found = superseded_block_verdict(tx, probe, lock=True)
            if found:
                payload = dict(payload or {})
                payload["info"] = True
                payload[SUPERSEDED_BY_FREEZE] = int(found["freeze"])
            row = deposit(tx, payload)
    else:
        row = deposit(db, payload)
    message_id = int(row["id"])
    # #1689 (N1) : tout dépôt local réveille le chemin rapide du destinataire
    # (#1604), pas seulement `mail send` : approbations, exécuteur, veille,
    # notifications système passent aussi par ici. Le marqueur ne se crée
    # jamais : un destinataire d'un autre hôte, ou jamais vu sur celui-ci, n'a
    # pas de chemin rapide à invalider et reste lu par les événements complets.
    cfg = getattr(db, "cfg", None)
    if cfg is not None:
        fastmail.bump(cfg, recipient)
    if thread:
        # Le message est déposé : à partir d'ici, rien ne doit le faire perdre
        # (fil.record ne lève jamais).
        meta = {"host": host, "signature_key": signature_key}
        if kind != "notify":
            meta["kind"] = kind
        meta.update(thread_meta or {})
        # #7668 : le courrier d'un avatar (relève `preference`) reste dans son
        # journal ; hors du lot qu'il traite, il n'est pas publié dans le fil
        # d'un projet — jamais dans le projet par défaut de l'expéditeur ou de
        # l'exécuteur. Un simple agent sans projet garde le fil de son
        # correspondant : son journal est privé, pas le routage du courrier.

        def record(cfg=db.cfg, target=db) -> None:
            lot_project = fil.lot_project(target, work_item_id)
            if not lot_project and _avatar_correspondence(target, sender, recipient):
                return
            fil.record(
                cfg, target, sender=sender, recipients=[recipient], text=body,
                ts=row.get("created_ts"),
                project=fil.project_for(cfg, lot_project,
                                        row.get("sender_project"),
                                        row.get("recipient_project")),
                lot=work_item_id, mailbox_ids=[message_id], meta=meta)
        if after_commit is not None:
            after_commit.append(record)
        else:
            record()
    return message_id


#: nombre de non-lus lus par l'exécuteur à chaque sondage
UNREAD_LIMIT = 200


def unread(db: Db, recipient: str, limit: int = UNREAD_LIMIT) -> list[dict]:
    """Messages non remis, du plus ancien au plus récent (comme la v0)."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.unread")
    return storage.of(db).mailbox.unread(recipient, limit)


def unread_active(db: Db, recipient: str, limit: int = UNREAD_LIMIT, *,
                  after_id: int | None = None,
                  since: float | None = None) -> list[dict]:
    """L125 : les non-lus qui ouvriront un tour (hors courrier passif).

    #7861 : `after_id` (curseur) et `since` (création, epoch) sont appliqués
    AVANT la limite, donc un préfixe de plus de `limit` non-lus ne masque ni
    les suivants ni les nouveaux messages.

    Path B: `mailbox.unread_active` is not in contract 1.1, so a mediated
    executor reads `mailbox.unread` (admitted) and drops passive mail here,
    with the same rule as the SQL (`passive_reason`). Only the first
    `UNREAD_LIMIT` unread messages are looked at there : le curseur ne
    franchit pas cette borne sur le chemin médié, mais il la respecte."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.unread_active")
    st = storage.of(db)
    if getattr(st, "driver", None) == "mediated":
        rows = st.mailbox.unread(recipient, max(int(limit), UNREAD_LIMIT))
        rows = [row for row in rows if not passive_reason(row)]
        if after_id is not None:
            rows = [row for row in rows
                    if _message_id(row) > int(after_id)]
        if since is not None:
            rows = [row for row in rows
                    if _created_ts(row) >= float(since)]
        return rows[:int(limit)]
    return st.mailbox.unread_active(recipient, limit, after_id=after_id,
                                    since=since)


def _message_id(row) -> int:
    try:
        return int(row.get("id"))
    except (TypeError, ValueError):
        return 0


def _created_ts(row) -> float:
    try:
        return float(row.get("created_ts") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def day_start(now: float | None = None) -> float:
    """#8112 : minuit UTC (epoch) de la journée de `now` (défaut : maintenant).

    Sert de borne au « courrier du jour » : le jour est UTC, comme les
    échéances du mesh, et non le fuseau de l'hôte."""
    instant = datetime.fromtimestamp(
        time.time() if now is None else float(now), timezone.utc)
    return instant.replace(hour=0, minute=0, second=0,
                           microsecond=0).timestamp()


def _priority_row(row, since: float) -> bool:
    """#8112 : ce non-lu passe-t-il avant le stock FIFO ?

    Actif (non passif) quel que soit son âge, ou courrier du jour lié à un
    lot (`work_item_id` non vide)."""
    if not passive_reason(row):
        return True
    if _created_ts(row) < float(since):
        return False
    return bool(str(row.get("work_item_id") or "").strip())


def unread_priority(db: Db, recipient: str, limit: int = UNREAD_LIMIT, *,
                    since: float | None = None) -> list[dict]:
    """#8112 : les non-lus à servir avant le stock, du plus ancien au plus récent.

    Deux familles : le courrier du jour (`created_at >= since`, minuit UTC par
    défaut) lié à un lot (`work_item_id` non vide), et le courrier actif
    (non passif) quel que soit son âge. La page FIFO de `unread` (les 200 plus
    anciens) peut être saturée par un stock de passifs : sans cette lecture,
    le courrier du jour et un actif au-delà de la page attendent la vidange
    du stock (#8040, critère 2).

    Chemin médié : `mailbox.unread_priority` (contrat 1.14) applique la même
    requête sur le serveur, donc un stock de plus de 200 passifs ne cache plus
    le courrier du jour ni l'actif au-delà de la page. Un ancien serveur
    refuse l'opération : repli sur la page admise (`unread`) et la même règle,
    bornée à cette page — le correctif s'active au déploiement du serveur."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.unread_priority")
    since = day_start() if since is None else float(since)
    st = storage.of(db)
    if getattr(st, "driver", None) == "mediated":
        from .mediated_executor.contract import NotSupportedRemotely
        try:
            return st.mailbox.unread_priority(recipient, limit, since=since)
        except NotSupportedRemotely:
            # Serveur d'avant le contrat 1.14 : lire comme avant, sans tuer le
            # tour ; le préfixe passif reste la limite de l'ancien backend.
            rows = st.mailbox.unread(recipient, max(int(limit), UNREAD_LIMIT))
            return [row for row in rows if _priority_row(row, since)][:int(limit)]
    return st.mailbox.unread_priority(recipient, limit, since=since)


def unread_probe(db: Db, recipient: str, limit: int = UNREAD_LIMIT) -> list[dict]:
    """#8552 : les non-lus du courrier de sonde d'un retour prises fermées.

    L'adaptateur VM dépose le courrier de santé du retour sous
    `payload.vm_probe` (`vm_probe_send`, #6298). Pendant un retour `returning`
    prises fermées, la sonde nommée ne doit ouvrir un tour que pour lui : les
    autres messages restent non lus jusqu'à la réouverture des prises.

    Lecture EXACTE (`mailbox.unread_probe`, `payload ? 'vm_probe'`, sans borne
    de page ; contrat médié 1.19) : un stock de courriers actifs ne peut pas
    masquer le nonce. Un serveur d'avant cette version retombe sur la page
    active admise, filtrée ici. Cette lecture ne réserve rien et ne marque
    rien."""
    from .agent_names import resolve as resolve_agent_name
    from .mediated_executor.contract import NotSupportedRemotely
    recipient = resolve_agent_name(recipient, db=db, operation="mail.unread_probe")
    st = storage.of(db)
    since = day_start()
    lecteur = getattr(st.mailbox, "unread_probe", None)
    if lecteur is not None:
        try:
            return list(lecteur(recipient, int(limit), since=since))[:int(limit)]
        except (NotSupportedRemotely, NotImplementedError):
            pass
    try:
        rows = st.mailbox.unread_priority(recipient, max(int(limit), UNREAD_LIMIT),
                                          since=since)
    except NotSupportedRemotely:
        # Serveur d'avant le contrat 1.14 : la page admise, filtrée ici.
        rows = st.mailbox.unread(recipient, max(int(limit), UNREAD_LIMIT))
    return [row for row in rows if is_probe(row)][:int(limit)]


def priority_first(priority: Sequence[dict], rows: Sequence[dict]) -> list[dict]:
    """#8112 : `priority` devant `rows`, sans doublon d'id (ordre stable)."""
    out: list[dict] = []
    seen = set()
    for row in list(priority) + list(rows):
        key = row.get("id")
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        out.append(row)
    return out


def priority_order(rows: Sequence[dict], since: float) -> list[dict]:
    """#8112 : les non-lus prioritaires devant le stock, ordre stable.

    Le courrier du jour lié à un lot et les actifs passent devant les autres,
    sans changer l'ordre interne de chaque famille. Utile même quand la page
    n'est pas pleine : le budget de la consigne (20 Ko) peut s'épuiser avant
    un message du jour situé en fin de page."""
    return sorted(rows, key=lambda row: not _priority_row(row, float(since)))


def unread_urgent(db: Db, recipient: str, limit: int = 50) -> list[dict]:
    """Messages non remis marqués `payload.urgent` (interruption de tour, 0018)."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.unread_urgent")
    return storage.of(db).mailbox.unread_urgent(recipient, limit)


def unread_human(db: Db, recipient: str, limit: int = UNREAD_LIMIT, *,
                 names: Sequence[str] | None = None) -> list[dict]:
    """L77/B13 : les non-lus d'un humain ACTIF, filtrés DANS la requête — rang 2.

    Un humain (`payload.human`, ancien expéditeur `human:*`, ou nom déclaré de
    l'hôte dans `names`, None = aucun) derrière plus de `UNREAD_LIMIT` non-lus
    ordinaires n'est plus masqué par le préfixe : `_pick` le sert avant la
    suite et la consigne en attente.

    L77/B14 : les messages passifs (copie `cc`, accusé…) sont écartés par la
    requête, comme par `passive_reason` : une copie humaine ne remplit pas la
    fenêtre devant un humain actif.

    Médié : `mailbox.unread_human` est au contrat (1.5) — le serveur filtre
    dans sa requête, il n'y a plus de lecture bornée aux 200 premiers non-lus
    pour trouver un humain."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.unread_human")
    return storage.of(db).mailbox.unread_human(recipient, limit, names=names)


def unread_human_page(db: Db, recipient: str, limit: int = UNREAD_LIMIT, *,
                      after_id: int | None = None,
                      names: Sequence[str] | None = None) -> list[dict]:
    """L77/B14 : les humains actifs après `after_id` — franchit un préfixe
    de plus de `UNREAD_LIMIT` humains retenus sur un serveur médié borné.

    La première page reste `unread_human` (contrat 1.5) ; les suivantes
    passent par `mailbox.unread_human_page` (contrat 1.6). Un ancien serveur
    refuse l'opération : l'appelant garde les humains déjà trouvés et
    s'arrête (lecture comme avant 1.5)."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db,
                                   operation="mail.unread_human_page")
    return storage.of(db).mailbox.unread_human_page(
        recipient, limit, after_id=after_id, names=names)


def unread_mid_turn(db: Db, recipient: str, limit: int = UNREAD_LIMIT, *,
                    include_human: bool = True) -> list[dict]:
    """L514/#885 : les non-lus qu'une remise mi-tour peut livrer — verdict,
    arbitrage, message d'un humain, urgent (`mid_turn`) —, filtrés DANS la
    requête : un verdict derrière plus de `UNREAD_LIMIT` non-lus est vu.

    ``include_human=False`` (L77/B11) : un tour résident ne remet pas les
    messages humains par le hook ; ils restent à la file du tour, qui les
    réserve et les solde à sa fin effective (rang 1/2, au moins une fois).

    Chemin médié : `mailbox.unread_mid_turn` n'est pas dans le contrat 1.1, il
    lit `mailbox.unread` (admis) et filtre ici, comme `unread_active` — au plus
    les `UNREAD_LIMIT` premiers non-lus, la limite du contrat."""
    st = storage.of(db)
    if getattr(st, "driver", None) == "mediated":
        rows = st.mailbox.unread(recipient, max(int(limit), UNREAD_LIMIT))
        return [row for row in rows
                if mid_turn(row) and (include_human or not is_human(row))][:int(limit)]
    return st.mailbox.unread_mid_turn(recipient, limit, include_human=include_human)


def get(db: Db, message_id: int) -> dict | None:
    """Un message par son id (l'écouteur NOTIFY ne porte que l'id)."""
    return storage.of(db).mailbox.get(message_id)


def get_received(db: Db, message_id: int, recipient: str) -> dict | None:
    """#5215 : le message `message_id`, si `recipient` l'a reçu.

    Un message est déposé une fois par destinataire : une copie (`--cc`) est
    une ligne de la boîte de son destinataire, avec son propre numéro. Seul
    ce destinataire lit la ligne — ni un tiers, ni l'expéditeur. Lecture en
    base, sans toucher `delivered_at` : le message n'est pas marqué lu."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.show")
    row = get(db, message_id)
    if row is None or (row.get("recipient") or "") != recipient:
        return None
    return row


def mark_delivered(db: Db, ids: Sequence[int]) -> int:
    """Marque remis (le hook les a injectés, ou l'exécuteur a fini son tour)."""
    return storage.of(db).mailbox.mark_delivered(ids)


#: durée de vie d'une réservation (s) : l'exécuteur lance le harnais et solde
#: en quelques secondes ; le hook émet aussitôt. Passé ce délai (panne), la
#: réservation peut être reprise et le message est signalé « re-livré ».
RESERVATION_TTL = 600.0
HOOK_RESERVATION_TTL = 60.0

#: L77/B6 : plafond de la réservation d'un message humain quand le tour n'a
#: pas de durée maximale (`turn_max_seconds` = 0). La réservation doit couvrir
#: un tour réaliste sans être infinie ; au-delà, la reprise par le hook vaut
#: mieux qu'une réservation qui ne s'éteint jamais.
HUMAN_RESERVATION_MAX = 24 * 3600.0


def human_reservation_ttl(turn_max_seconds: float | int | None) -> float:
    """L77/B6 : durée de la réservation d'un message humain.

    Un message humain n'est soldé qu'à la **fin** du tour (`_solde_humains`) :
    une réservation au TTL ordinaire expirerait pendant un tour plus long que
    10 min, et le hook pourrait reprendre le message (doublon, solde final
    refusé, pas de trace L78). La réservation couvre donc tout le tour, plus
    la marge de livraison ; sans durée maximale (0), un plafond fixe la borne.
    Elle reste liée au bail (runner, epoch) : un bail perdu la rend
    inutilisable même avant son échéance.
    """
    try:
        seconds = float(turn_max_seconds or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds > 0:
        return seconds + RESERVATION_TTL
    return HUMAN_RESERVATION_MAX


def new_token() -> str:
    """Jeton unique d'une réservation : seule la remise qui le porte la solde."""
    return uuid.uuid4().hex


def reserve(db: Db, recipient: str, owner: str | None, epoch: int | None, token: str,
            *, ids: Sequence[int] | None = None, porteur: str,
            ttl_seconds: float = RESERVATION_TTL, limit: int = 200,
            turn_id: str | None = None) -> list[dict]:
    """Réserve atomiquement des non-lus pour UNE remise (consigne ou hook).

    Protocole unique de l'exécuteur et du hook : réserver sous un jeton,
    montrer, puis solder (`deliver`) ou annuler (`release`) cette réservation
    et elle seule. La ligne du destinataire est verrouillée dans le registre
    et le bail (owner, epoch) contrôlé dans la même instruction ; un message
    déjà réservé (réservation active) n'est jamais réservé deux fois. Chaque
    message rendu porte `deja_consigne` : une réservation antérieure n'a
    jamais été soldée (panne), il est peut-être déjà vu.

    `turn_id` (#2894) : le tour de l'exécuteur qui réserve sa consigne ;
    écrit dans `meta.consigne.turn` (additif, sans migration), il relie la
    remise au document `ameesh-turn-context/1`. Un hook ne le passe pas.
    """
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.reserve")
    options = dict(ids=ids, porteur=porteur, ttl_seconds=ttl_seconds, limit=limit)
    if turn_id is not None:
        # a hook leaves the parameter out: its golden request is unchanged
        options["turn_id"] = turn_id
    return storage.of(db).mailbox.reserve(
        recipient, owner or None, epoch if owner else None, token, **options)


def deliver(db: Db, recipient: str, owner: str | None, epoch: int | None, token: str,
            ids: Sequence[int]) -> list[int]:
    """Solde la réservation `token` : remis, si le bail est toujours le sien.

    Rend les ids passés remis. Un id absent (bail perdu, réservation reprise)
    reste non remis : il sera re-livré, signalé.
    """
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.deliver")
    return storage.of(db).mailbox.deliver(recipient, owner or None,
                                          epoch if owner else None, token, ids)


def release(db: Db, recipient: str, token: str, ids: Sequence[int]) -> int:
    """Annule la réservation `token` : rien n'a été montré."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.release")
    return storage.of(db).mailbox.release(recipient, token, ids)


def requeue_interrupted(db: Db, recipient: str, owner: str, epoch: int, token: str,
                        turn_id: str | None, ids: Sequence[int],
                        any_kind: bool = False) -> dict:
    """#7673 (E2c) : remet en attente les demandes d'un tour coupé par le cœur.

    Le tour était lancé (remise soldée) puis interrompu — arrêt, drainage,
    retrait d'hôte, redémarrage, préemption, bail perdu : seules ses demandes
    exactes (`ids`, sous la consigne `owner`/`epoch`/`token`/`turn_id`), sans
    réponse corrélée, redeviennent non lues, signalées « re-livrées ». Garde
    de bail : rien n'est écrit si un autre détenteur a pris le bail depuis.
    #10256 : `any_kind` (tour achevé sans aucun jeton) remet en attente toute
    nature de `ids`, que l'appelant borne aux messages non passifs.
    """
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.requeue_interrupted")
    return storage.of(db).mailbox.requeue_interrupted(
        recipient, owner, int(epoch), token, turn_id, ids, any_kind=any_kind)


def maybe_redelivered(row: Any) -> bool:
    """Déjà réservé sans être soldé (panne) : peut-être déjà vu."""
    return bool(row.get("deja_consigne"))


#: plafond par défaut de la consigne d'un tour de courrier, en octets UTF-8
PROMPT_MAX_BYTES = 20000
#: borne sûre d'un argument de processus (MAX_ARG_STRLEN = 128 Kio sous Linux)
ARG_SAFE_BYTES = 120000
#: budget minimal : de quoi porter au moins un message tronqué
PROMPT_MIN_BYTES = 2000


def octets(text: str) -> int:
    return len(text.encode("utf-8"))


def _tronque(text: str, limite: int) -> tuple[str, int]:
    """Coupe `text` à `limite` octets UTF-8 (sans couper un caractère) ;
    rend (texte, octets retirés)."""
    brut = text.encode("utf-8")
    if len(brut) <= limite:
        return text, 0
    coupe = brut[:max(0, limite)].decode("utf-8", errors="ignore")
    return coupe, len(brut) - octets(coupe)


def _truncation_note(row: Any, retire: int) -> str:
    """#5215 : où lire la suite. Le fil est un fichier local par hôte ; la
    base porte le message entier, et `agent-mail show <id>` le rend à son
    destinataire. Le repli fichier n'a pas de numéro : il garde son fil."""
    message_id = row.get("id")
    if message_id is None:
        return ("\n[... truncated: %d more byte(s), full text in the thread]"
                % retire)
    return ("\n[... truncated: %d more byte(s); full text: agent-mail show %s]"
            % (retire, message_id))


def _readable_body(row: dict, limite: int | None = None) -> str:
    """Le corps lisible, comme dans le fil : jamais le payload structuré."""
    body = row.get("body") or ""
    if fil.unreadable_reason(body):
        return "[unreadable body, not reproduced: see the thread, message #%s]" % row.get("id")
    # L77 : un corps ne se fait jamais passer pour l'enveloppe écrite par ameesh.
    text = resident_queue.neutralise(fil.clean_text(body).strip("\n"))
    if limite is not None:
        text, retire = _tronque(text, limite)
        if retire:
            text += _truncation_note(row, retire)
    return text


def _verdict_note(db: Db | None, row: dict) -> str:
    """La mention d'autorité d'un message signé (R4) ; vide s'il ne l'est pas."""
    if db is None or not row.get("signature"):
        return ""
    from . import authority  # import tardif : authority n'est utile qu'aux messages signés
    try:
        verdict = authority.verify_message(db, normalize(row))
    except Exception as exc:  # une vérification impossible n'accorde rien
        return "  [⚠ signature cannot be verified: %s]" % exc
    if verdict.authority:
        return "  [owner's authority PROVEN (Ed25519 signature)]"
    if verdict.ok:
        return "  [signed by an agent: authentic, without the owner's authority]"
    return "  [⚠ signature NOT valid: %s]" % verdict.reason


def _block(db: Db | None, row: dict, limite: int | None = None, note: str | None = None,
           envelope: str | None = None) -> str:
    """Le rendu d'un message : en-tête (n°, expéditeur, heure, nature,
    autorité, re-livré) puis corps lisible cité ligne à ligne.

    `envelope` (L77) : la ligne d'enveloppe écrite par ameesh pour un message
    humain, placée AVANT l'en-tête du message — elle ne vient jamais du corps.
    """
    nature = _nature(row)
    relivre = ("  [re-delivered: already reserved for delivery before an outage, "
               "you may have handled it already]" if maybe_redelivered(row) else "")
    moment = fil.iso_local(row.get("created_ts") or 0.0)
    corps = _readable_body(row, limite)
    tete = (envelope + "\n") if envelope else ""
    return "%s— message #%s from %s, %s%s%s%s%s:\n%s" % (
        tete, row.get("id"), row.get("sender") or "?", moment, nature,
        _verdict_note(db, row) if note is None else note, relivre, forwarded_note(row),
        "\n".join("> " + line for line in corps.split("\n")))


def render_received(db: Db, row: dict) -> str:
    """#5215 : le rendu complet d'un message reçu, pour `agent-mail show` :
    le même bloc que la livraison, sans troncature (texte intégral)."""
    return _block(db, row)


def forwarded_note(row: Any) -> str:
    """La mention d'un message renvoyé d'une boîte morte (`ameesh mail
    forward`) : vide pour un message ordinaire."""
    origin = row.get("forwarded_from")
    if not origin:
        return ""
    return "  [forwarded: first addressed to %s, whose mailbox was no longer read]" % origin


def _assemble(kind: str, blocks: Sequence[str], remaining: int) -> str:
    from . import adapters  # import tardif : adapters ne dépend pas de la base
    header = {"mail": adapters.MAIL_HEADER, "event": adapters.EVENT_HEADER,
              "urgent": adapters.PRIORITY_HEADER}[kind]
    footer = {"mail": adapters.MAIL_FOOTER, "event": adapters.EVENT_FOOTER,
              "urgent": adapters.PRIORITY_FOOTER}[kind]
    parts = [header % len(blocks), adapters.AUTHORITY_NOTE, *blocks]
    if remaining > 0:
        parts.append(adapters.MAIL_REMAINING % remaining)
    parts.append(footer)
    parts.append(adapters.TMP_NOTE)  # L162 : $TMPDIR, jamais /tmp en dur
    parts.append(adapters.VENV_NOTE)  # #2763 : jamais pip dans le venv partagé
    # L159b: with a lending VM, heavy suites go there; otherwise L131, heavy
    # suites capped per host by `ameesh heavy`
    parts.append(adapters.offload_note() or adapters.HEAVY_NOTE)
    return "\n\n".join(parts)


def _envelope_for(envelopes: dict[int, str] | None, row: dict) -> str | None:
    """L'enveloppe L77 d'un message, ou None (message ordinaire)."""
    if not envelopes:
        return None
    try:
        key = int(row.get("id"))
    except (TypeError, ValueError):
        return None
    return envelopes.get(key)


#: #7976 : octets du corps cités pour un message en retard qui ne tient pas
#: en entier ; le texte intégral reste à `agent-mail show` (note de troncature)
APERCU_RETARD_BYTES = 400
#: #8040 : octets du corps cités pour un message passif (accusé, copie,
#: diffusion, `--info`) qui ne tient pas en entier, en retard ou non
APERCU_PASSIF_BYTES = 160


def _en_retard(row: dict, avant: float | None) -> bool:
    """#7976 : message créé avant `avant` (epoch, horloge de la base)."""
    if avant is None or row.get("created_ts") is None:
        return False
    return float(row["created_ts"]) <= float(avant)


def _apercu(row: dict, avant: float | None) -> int | None:
    """Octets du corps cités en aperçu quand `row` ne tient pas en entier, ou
    None : le message attend le tour suivant. #8040 : un passif entre
    toujours en aperçu court ; un actif en retard en aperçu (#7976)."""
    if passive_reason(row):
        return APERCU_PASSIF_BYTES
    if _en_retard(row, avant):
        return APERCU_RETARD_BYTES
    return None


def prompt_for(db: Db | None, rows: Sequence[dict], *, kind: str,
               budget: int = PROMPT_MAX_BYTES, extra_remaining: int = 0,
               envelopes: dict[int, str] | None = None,
               en_retard_avant: float | None = None
               ) -> tuple[str, list[dict], int]:
    """La consigne d'un tour de courrier, bornée sur son rendu RÉEL complet.

    `kind` : `mail`, `event` ou `urgent`. Les plus anciens d'abord : un message
    n'entre que si la consigne entière (en-tête, rappel d'autorité, messages
    cités, mention du reste, pied) tient dans `budget` octets UTF-8. Le
    premier message entre toujours, tronqué au besoin : un message trop long
    ne bloque jamais la boîte. Rend (texte, retenus, reste) ; `reste` (plus
    `extra_remaining`) est le nombre de messages laissés au tour suivant.

    #7976 : un message créé avant `en_retard_avant` qui ne tient pas en entier
    entre en aperçu (`APERCU_RETARD_BYTES`, texte intégral à `agent-mail
    show`) au lieu d'attendre : un arriéré en retard s'écoule en un tour, pas
    un tour par message lourd. Le budget reste la borne.

    #8040 : un passif qui ne tient pas en entier entre en aperçu court
    (`APERCU_PASSIF_BYTES`), et seuls les actifs en retard réservent la place
    de leur aperçu : un arriéré de passifs en retard réservait plus que le
    budget, et chaque tour ne servait plus que son premier actif, tronqué
    (mesh-design, 893 passifs en attente).
    """
    budget = max(PROMPT_MIN_BYTES, int(budget))
    total = len(rows) + extra_remaining
    blocks: list[str] = []
    # #7976 : la place des aperçus des messages en retard qui suivent est
    # réservée : un message entier ne la prend pas, sinon trois longs
    # messages remplissent encore le tour et l'arriéré attend.
    # Marge de 100 octets par aperçu : note de signature, séparateurs.
    # #8040 : un passif ne réserve rien ; il prend la place qui reste.
    reserve = [0] * (len(rows) + 1)
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        reserve[index] = reserve[index + 1] + (
            octets(_block(db, row, APERCU_RETARD_BYTES, note="",
                          envelope=_envelope_for(envelopes, row))) + 100
            if _en_retard(row, en_retard_avant) and not passive_reason(row) else 0)
    for index, row in enumerate(rows):
        note = _verdict_note(db, row)  # une vérification par message, pas par essai
        env = _envelope_for(envelopes, row)
        bloc = _block(db, row, note=note, envelope=env)
        if (octets(_assemble(kind, blocks + [bloc], total - index - 1))
                + reserve[index + 1] <= budget):
            blocks.append(bloc)
            continue
        apercu = _apercu(row, en_retard_avant)
        if apercu is not None:
            bloc = _block(db, row, apercu, note=note, envelope=env)
            # un passif n'a rien réservé : il laisse la réserve des suivants
            suivants = reserve[index + 1] if passive_reason(row) else 0
            if (octets(_assemble(kind, blocks + [bloc], total - index - 1))
                    + suivants <= budget):
                blocks.append(bloc)
                continue
        if blocks:
            break
        # Premier message trop long à lui seul : corps tronqué jusqu'à tenir.
        limite = budget
        while True:
            bloc = _block(db, row, limite, note=note, envelope=env)
            exces = octets(_assemble(kind, [bloc], total - 1)) - budget
            if exces <= 0 or limite == 0:
                break
            limite = max(0, limite - exces - 16)
        blocks.append(bloc)
        break
    retenus = list(rows[:len(blocks)])
    reste = total - len(blocks)
    return _assemble(kind, blocks, reste), retenus, reste


def unread_counts(db: Db) -> dict[str, int]:
    return storage.of(db).mailbox.unread_counts()


def history(db: Db, recipient: str, limit: int = 50) -> list[dict]:
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.history")
    return storage.of(db).mailbox.history(recipient, limit)


def staging_emission(db: Db, recipient: str, sender: str, key: str) -> int | None:
    """#4180 : retrouve le signal staging, même hors des derniers courriers."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.staging_emission")
    return storage.of(db).mailbox.staging_emission(recipient, sender, key)


def review_requests(db: Db, recipient: str, lot: int | str) -> list[dict]:
    """#2504 : les demandes de relecture du destinataire pour ce lot.

    Lues par une requête filtrée sur (destinataire, `kind = 'request'`, lot),
    jamais par `history` : cette dernière borne aux N derniers messages avant
    tout filtrage, si bien qu'une demande ancienne du même lot disparaissait
    sous un fort volume de courrier et une re-désignation en renvoyait une
    seconde. Aucune borne ici : le lot est la portée."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.review_requests")
    return storage.of(db).mailbox.review_requests(recipient, str(int(lot)))


def settle_review_requests(db: Db, recipient: str, lot: int | str) -> list[int]:
    """#4779 : solde les demandes de relecture encore non remises d'un siège.

    Le retrait d'un siège (`work reviewer <lot> <agent> --remove`) rend caduque
    la demande déposée chez le relecteur : sans ce règlement, le message reste
    en tête de sa boîte et le premier tour du canari de #4770 aurait ouvert une
    relecture que plus personne n'attend. Le message est marqué remis, comme
    une demande à échéance (`request_expires_ts`, `drop_expired`) : il reste
    dans l'historique et dans le fil, aucun tour ne démarre. Rend les ids
    effectivement vus non remis (vide si le siège n'avait aucune demande).
    """
    rows = review_requests(db, recipient, lot)
    ids = []
    for row in rows or ():
        # Une demande de décision (`payload.decision`) est un `request` lié au
        # lot, pas une demande de relecture : la solder retirerait une question
        # posée à l'owner. Seules les charges de relecture comptent.
        payload = message_payload(row)
        if not isinstance(payload, dict) or not (
                "review_request" in payload or "review_designation" in payload):
            continue
        if row.get("id") is not None and row.get("delivered_ts") is None:
            ids.append(int(row["id"]))
    if not ids:
        return []
    if not mark_delivered(db, ids):
        # Toutes les demandes ont été remises entre la lecture et l'écriture :
        # un tour les a prises, il n'y a rien à solder ni à tracer.
        return []
    return ids


def delivered_for_lot(db: Db, recipient: str, lot, limit: int) -> list[dict]:
    """#2539 : les derniers messages déjà remis de ce lot, filtrés dans la
    requête (destinataire + lot), sans fenêtre de temps. Non admis en mode
    médié (contrat fermé) : l'appelant retombe sur les non-lus."""
    from .agent_names import resolve as resolve_agent_name
    recipient = resolve_agent_name(recipient, db=db, operation="mail.delivered_for_lot")
    return storage.of(db).mailbox.delivered_for_lot(recipient, str(lot or "").strip(), limit)


def pending_recipients(db: Db) -> list[str]:
    return storage.of(db).mailbox.pending_recipients()


def normalize(row: dict) -> dict:
    """Forme commune aux deux backends : from, to, ts, text (+ id, kind, payload)."""
    return {
        "id": row.get("id"),
        "from": row.get("sender"),
        "to": row.get("recipient"),
        "ts": row.get("created_ts") or 0.0,
        "text": row.get("body") or "",
        "kind": row.get("kind") or "notify",
        "payload": row.get("payload") or {},
        "host": row.get("host"),
        # champs d'autorité (R4) : absents en repli fichier, présents en base
        "signature": row.get("signature"),
        "signature_key": row.get("signature_key"),
        "signed_payload": row.get("signed_payload"),
        "nonce": row.get("nonce"),
        "signature_expires_ts": row.get("signature_expires_ts"),
        # déjà réservé pour une remise jamais soldée (panne) : « re-livré »
        "deja_consigne": bool(row.get("deja_consigne")),
        "reserved_for_delivery": bool(row.get("consigne_jeton"))
        and row.get("delivered_ts") is None,
        # renvoyé d'une boîte morte (`ameesh mail forward`) : le premier destinataire
        "forwarded_from": row.get("forwarded_from"),
    }


def message_payload(row: Any) -> dict:
    payload = row.get("payload")
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except ValueError:
            return {}
    return payload or {}


def is_event(row: Any) -> bool:
    return (row.get("kind") or "") == "event"


def is_probe(row: Any) -> bool:
    """#8552 : le courrier de sonde d'un retour prises fermées.

    Il est déposé par l'adaptateur VM sous `payload.vm_probe` (#6298) : c'est
    la seule nature que la sonde d'une fenêtre d'hôte ouverte remet, les
    autres messages restant en attente jusqu'à la réouverture des prises."""
    return bool(_payload(row).get("vm_probe"))


#: #10086 : jeton d'une sonde staging (`sante-courrier.py --sonde`, #1155).
_SONDE_STAGING = re.compile(r"^sonde-staging-[0-9a-f]{6,64}$")
#: #10086 : ligne exacte de la consigne d'une sonde staging d'avant le
#: marqueur `payload.sonde_staging` : le corps reste reconnu.
_SONDE_STAGING_LIGNE = re.compile(
    r"(?m)^agent-mail send (\S+) --ack (sonde-staging-[0-9a-f]{6,64})[ \t]*$")
#: #10086 : l'en-tête du corps de la sonde staging (#1155).
_SONDE_STAGING_ENTETE = "Sonde de sante staging (#1155)"


def executor_probe(row: Any, recipient: str) -> dict | None:
    """#10086 : la sonde de santé que l'exécuteur peut solder sans tour de modèle.

    Rend ``{"genre": "vm", "nonce": n, "corps": "VM-PROBE-ACK <n>"}`` pour le
    courrier de retour VM (``payload.vm_probe``, #6298, expéditeur
    ``vm-adapter``), ou ``{"genre": "staging", "jeton": j, "corps": …}`` pour
    la sonde staging (#1155, expéditeur système ``ameesh``).

    Le dépôt staging porte ``payload.sonde_staging.jeton`` (#10086). Un corps
    de l'ancienne version n'est reconnu que s'il est exactement la consigne
    système : même expéditeur, en-tête ``Sonde de sante staging (#1155)`` et
    ligne ``agent-mail send <recipient> --ack <jeton>``. Toute autre forme
    reste un message ordinaire, jamais un accusé automatique : une consigne
    citée par un agent ou un humain ne se solde pas sans être lue.
    """
    if not row:
        return None
    exp = str(row.get("sender") or "")
    dest = str(row.get("recipient") or "")
    if dest and dest != recipient:
        return None
    payload = _payload(row)
    vm = payload.get("vm_probe")
    if isinstance(vm, dict) and exp == "vm-adapter":
        nonce = vm.get("nonce")
        if isinstance(nonce, str) and re.fullmatch(r"[0-9a-f]{32}", nonce):
            return {"genre": "vm", "nonce": nonce,
                    "corps": "VM-PROBE-ACK " + nonce}
        return None
    if exp != "ameesh":
        return None
    staging = payload.get("sonde_staging")
    jeton = staging.get("jeton") if isinstance(staging, dict) else None
    if isinstance(jeton, str) and _SONDE_STAGING.match(jeton):
        return {"genre": "staging", "jeton": jeton,
                "corps": "Sonde de sante staging (#1155) : accuse executeur, "
                         "jeton " + jeton}
    corps = str(row.get("body") or "")
    if not corps.startswith(_SONDE_STAGING_ENTETE):
        return None
    for nom, ligne_jeton in _SONDE_STAGING_LIGNE.findall(corps):
        if nom == recipient and _SONDE_STAGING.match(ligne_jeton):
            return {"genre": "staging", "jeton": ligne_jeton,
                    "corps": "Sonde de sante staging (#1155) : accuse "
                             "executeur, jeton " + ligne_jeton}
    return None


def is_urgent(row: Any) -> bool:
    """Un événement `urgent` perce le regroupement (C9)."""
    return bool(message_payload(row).get("urgent"))


def is_decision_request(row: Any) -> bool:
    """#6534 : la ligne d'une demande de décision au propriétaire.

    Elle porte `kind = 'request'` et `payload.decision` ; pour elle,
    `delivered_at` est la clôture (réponse, retrait, remise). Un export v0 ne
    la marque donc jamais remise : sinon la question se ferme « sans réponse
    ni retrait » (constat du 09/11 12:03Z).
    """
    return ((row.get("kind") or "") == "request"
            and message_payload(row).get("decision") is not None)


def is_decision_answer(row: Any) -> bool:
    """#8117 : la réponse d'un humain à une demande de décision
    (`decisions._answer_mail`, `payload.decision_answer`).

    Elle porte `human` et `urgent` à l'envoi ; le runner ne la laisse pourtant
    ni interrompre un tour en cours ni ouvrir un tour sans regroupement : une
    rafale de réponses (12 à 09:52Z le 22/11) donne un seul tour, à la fin de
    celui qui tourne."""
    return bool(_payload(row).get("decision_answer"))


#: #2814: the EXPLICIT request deadline, in the message payload. It is NOT
#: the signature's `signature_expires_at` (a TTL for the signature, 24 h by
#: default): a signed owner order must never disappear because its signature
#: aged. A client that wants a deadline sets this key (absolute epoch
#: seconds), e.g. `agent-mail send … --request-expires 2h`.
REQUEST_DEADLINE_KEY = "request_expires_ts"


def request_deadline(row: Any) -> float | None:
    """The explicit request deadline of a message (epoch seconds), or None.

    Only `payload.request_expires_ts` counts; `signature_expires_ts` is the
    signature's own TTL and never a request deadline. A missing, non-numeric,
    non-finite or non-positive value means "no deadline" (never guessed)."""
    value = _payload(row).get(REQUEST_DEADLINE_KEY)
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    moment = float(value)
    if moment != moment or moment <= 0:
        return None
    return moment


def request_expired(row: Any, now: float | None = None) -> bool:
    """#2814: has the message's explicit request deadline passed?

    No deadline (the ordinary case, including every signed message that does
    not carry one) means it never expires while queued."""
    deadline = request_deadline(row)
    return deadline is not None and deadline <= (time.time() if now is None else float(now))


def drop_expired(db: Db, rows: Sequence[dict]) -> int:
    """#2814 : solde des requêtes à échéance explicite dépassée, sans tour.

    Rend le nombre de messages marqués remis. L'échéance est celle que
    l'expéditeur a posée (`request_expires_ts`) ; le message reste dans
    l'historique et le fil, et l'appelant prévient l'expéditeur avant de le
    solder. Une erreur de base est laissée à l'appelant (le tour est différé,
    rien n'est consommé)."""
    ids = [int(row["id"]) for row in rows or ()
           if row.get("id") is not None and request_expired(row)]
    return mark_delivered(db, ids) if ids else 0


# --------------------------------------------------------------------------
# L125 : courrier regroupé — ce qui réveille, ce qui attend le tour suivant
# --------------------------------------------------------------------------

#: clés du payload qui rendent un message PASSIF : déposé sans réveil, il est
#: lu au tour suivant de son destinataire (dans la consigne du tour, ou par le
#: hook pendant un tour) — accusé de réception, copie, diffusion à tous,
#: conflit signalé par le radar (L160c), échec de CI peut-être hérité faute
#: d'exécution relevée de la base (L161c), information sans geste attendu
#: (#3451 : avis de prise automatique aux pilotes, compte rendu sans demande,
#: `agent-mail send --info`). Un message `urgent` n'est jamais passif.
PASSIVE_KEYS = ("ack", "cc", "broadcast", "radar", "ci_passif", "info")

#: un accusé de réception reconnu à l'envoi tient en au plus ce nombre de
#: caractères…
ACK_MAX_CHARS = 80
#: … contient au moins une de ces formules (minuscules, sans accents)…
ACK_WORDS = frozenset((
    "recu", "merci", "remercie", "note", "accuse", "reception",
    "thanks", "thank", "thx", "received", "noted", "ack", "acknowledged"))
#: … et rien d'autre que ces mots de liaison, de la ponctuation et des émojis.
#: Jamais « ok », « oui », « non », « pas », « d'accord », « go », « parfait »,
#: « bon », « fait » : une réponse ou un feu vert que l'expéditeur attend
#: peut-être pour continuer doit le réveiller.
ACK_FILLERS = frozenset((
    "bien", "tres", "beaucoup", "mille", "pour", "le", "la", "les", "l", "ton", "ta",
    "tes", "votre", "vos", "ce", "cet", "cette", "c", "est", "de", "du", "des", "et",
    "je", "te", "toi", "vous", "a", "tout", "message", "messages", "retour", "info",
    "infos", "information", "informations", "precision", "precisions", "copie",
    "you", "for", "the", "your", "much", "very", "and"))


def _payload(row: Any) -> dict:
    payload = message_payload(row)
    return payload if isinstance(payload, dict) else {}


def passive_reason(row: Any) -> str:
    """L125 : `ack`, `cc`, `broadcast`, `radar`, `ci_passif` ou `info` si ce message
    n'ouvre pas de tour à lui seul ; '' s'il réveille son destinataire."""
    payload = _payload(row)
    if payload.get("urgent"):
        return ""
    for key in PASSIVE_KEYS:
        if payload.get(key):
            return key
    return ""


def is_human(row: Any) -> bool:
    """L125 : message d'un humain, marqué à l'envoi — il réveille tout de suite.

    L77/B1 : un expéditeur déjà qualifié ``human:<id>`` est humain même si une
    ancienne ligne n'a pas le marqueur (les décisions l'écrivent ainsi).

    #11277 : le marqueur est le booléen ``true``, comme le lit le SQL
    (`payload @> '{"human": true}'`) ; l'alerte déposée chez un avatar porte
    ``human: "human:<id>"`` (l'humain visé, pas l'expéditeur) et n'est pas
    un message humain."""
    sender = str(row.get("sender") or row.get("from") or "")
    return _human_mark(_payload(row)) or sender.startswith("human:")


def _human_mark(payload: dict) -> bool:
    """#11277 : le marqueur humain posé à l'envoi (booléen ``true`` seul)."""
    return payload.get("human") is True


def human_account(row: Any) -> str:
    """L77 : la preuve d'entrée d'un message humain (``user@host``), ou ''.

    Écrite par le CLI au dépôt, à partir du compte Unix réel et de l'hôte du
    processus : le lecteur ne la recalcule jamais avec son propre compte."""
    value = _payload(row).get("human_account")
    return value.strip() if isinstance(value, str) else ""


#: L514: payload keys of a message the sender marked as a review verdict
#: (`agent-mail send --verdict`) or an arbitration (`--arbitration`); #5006:
#: the notice of a reassignment to the previous assignee (`work.assign`).
#: #5025 : `reassigned` est une clé de charge utile, jamais une option du CLI
#: (sinon un corps commençant par `--reassigned` serait avalé) : les options
#: que `cmd_send` reconnaît sont `MID_TURN_OPTIONS`, ci-dessous.
MID_TURN_KEYS = ("verdict", "arbitration", "reassigned")

#: #5025 : les marques de la L514 que `agent-mail send` accepte en option.
MID_TURN_OPTIONS = ("verdict", "arbitration")


def mid_turn(row: Any) -> bool:
    """L514: delivered DURING a dsh or codex turn, at its next safe point
    (PostToolUse hook): a verdict, an arbitration, a human's message (a
    decision answer included) or an urgent one. Anything else waits for the
    end of the turn (L125).

    #9886 : un verdict de blocage requalifié en information (tête remplacée
    par un gel, `superseded_block_verdict`) n'interrompt plus un tour. La
    marque `info` seule est concernée : l'avis de réassignation (#5006) porte
    `info` ET `reassigned` par construction, il reste remis en cours de tour,
    comme le dit le SQL de `mailbox.unread_mid_turn`.
    """
    payload = _payload(row)
    if payload.get("urgent") or _human_mark(payload):
        return True
    if payload.get("info") and not payload.get("reassigned"):
        return False
    return any(payload.get(key) for key in MID_TURN_KEYS)


def passive_label(row: Any) -> str:
    """Le genre d'un message passif, pour son en-tête ; '' sinon."""
    reason = passive_reason(row)
    if reason == "cc":
        cible = str(_payload(row).get("cc") or "")
        return "copy of a message to %s" % (cible if NAME_RE.match(cible) else "?")
    label = {"ack": "acknowledgement", "broadcast": "broadcast to all",
             "radar": "conflict radar", "ci_passif": "CI without base reference",
             "info": "information, no action expected"}.get(reason, "")
    if reason == "info":
        # #9886 : le courrier d'un verdict bloquant dont la tête a été
        # remplacée par un gel reste lisible, mais il ne demande plus rien.
        freeze = _payload(row).get("verdict_superseded_by_freeze")
        if freeze is not None:
            label += "; superseded by freeze #%s" % freeze
    return label


#: #9886 : la tête qu'un courrier de verdict cite. Douze hexadécimaux au
#: moins, comme partout où un SHA est cité (même borne que #9887).
_VERDICT_HEAD = re.compile(r"(?i)\b[0-9a-f]{12,40}\b")

#: #9886 : les mots d'un verdict de blocage dans un corps non marqué
#: `--verdict`. Le jalon reste l'autorité ; le corps ne sert qu'à rattacher
#: le message à la tête qu'il cite.
_BLOCKED_VERDICT = re.compile(
    r"(?i)\b(?:blocked|bloqu[ée]e?s?|blocage|bloquant[e]?s?)\b")

#: #9886 : préfixe de la note d'un verdict recopié sur un regel (#2442). Un
#: blocage reporté bloque encore la nouvelle tête : son courrier n'est pas
#: périmé.
CARRIED_VERDICT = "verdict carried: alignment"

#: #9886 : marque de charge utile d'un verdict rendu périmé par un gel. La
#: valeur est l'id du jalon `frozen` qui a remplacé la tête relue.
SUPERSEDED_BY_FREEZE = "verdict_superseded_by_freeze"


def _block_verdict_heads(row: Any) -> list[str]:
    """#9886 : les têtes qu'un courrier de verdict de blocage cite, ou [].

    Le corps doit citer au moins douze hexadécimaux et, faute de la marque
    `--verdict`, un mot de blocage : un message ordinaire ne déclenche aucune
    lecture de jalons. Urgent, humain (à l'envoi), demande de décision et
    sonde de retour ne sont jamais des verdicts de blocage."""
    payload = _payload(row)
    if payload.get("urgent") or payload.get("human"):
        return []
    if is_decision_request(row) or is_probe(row):
        return []
    body = str(row.get("body") or row.get("text") or "")
    if not body:
        return []
    if not payload.get("verdict") and not _BLOCKED_VERDICT.search(body):
        return []
    heads: list[str] = []
    seen = set()
    for match in _VERDICT_HEAD.finditer(body):
        head = match.group(0).lower()
        if head not in seen:
            seen.add(head)
            heads.append(head)
    return heads


def superseded_block_verdict(db: Db, row: Any, *,
                             carried: Sequence[tuple[str, str]] = (),
                             lock: bool = False) -> dict | None:
    """#9886 : le gel courant a-t-il remplacé la tête d'un verdict bloquant ?

    Un courrier qui rapporte un verdict `blocked` sur une tête A ne demande
    plus rien à l'auteur quand le **dernier** gel du lot porte une autre tête :
    A n'est plus la tête gelée et le verdict de A ne compte plus. Rend
    `{freeze, lot, sha, verdict}` de ce gel, ou None quand A est encore la
    tête courante — un retour A→B→A réactive donc le verdict.

    Le jalon est l'autorité, jamais le corps : le message doit seulement
    citer A (douze hexadécimaux) et venir du relecteur qui a écrit ce verdict.
    Un blocage **reporté** sur la nouvelle tête (#2442, note
    `verdict carried: alignment`) n'est pas périmé : il bloque encore.
    `carried` nomme les couples `(acteur, tête)` des blocages que le report
    s'apprête à copier sur la tête gelée (plan lu avant le gel) : leur
    courrier garde son réveil même si la copie n'est pas encore écrite. Le
    destinataire doit être l'auteur (assigné du lot ou acteur du gel) : le
    courrier d'un pilote ou d'un relecteur garde son réveil, comme celui d'un
    humain. Une lecture en échec lève : l'appelant décide (le gel échoue, le
    courrier reste actif).

    `lock` (B relecteur impl-11) : lire le dernier gel et réserver la ligne
    `work_items` du lot (`FOR SHARE`) dans la **même transaction**, avant la
    lecture. Le gel tient cette ligne `FOR NO KEY UPDATE` jusqu'à son commit :
    la classification et le dépôt de l'appelant ne peuvent donc plus
    s'intercaler entre le balayage d'un gel B et l'insertion d'un courrier
    classé sur A (ni entre la restauration d'un retour B→A et une insertion
    `info`). L'appelant doit garder sa transaction ouverte jusqu'à
    l'insertion ; sans verdict cité, aucun verrou n'est pris.
    """
    if db is None or storage.is_remote(db):
        return None
    heads = _block_verdict_heads(row)
    if not heads:
        return None
    if is_human(row):
        return None
    sender = str(row.get("sender") or row.get("from") or "").strip()
    if not sender or sender.startswith("human:") or sender == "ameesh":
        return None
    recipient = str(row.get("recipient") or row.get("to") or "").strip()
    if not recipient or recipient.startswith("human:"):
        return None
    cfg = getattr(db, "cfg", None)
    if recipient in getattr(cfg, "human_names", ()):
        return None
    patterns = [head + "%" for head in heads]
    verdicts = db.query(
        "SELECT id, work_item_id, sha, actor"
        "  FROM work_item_milestones"
        " WHERE kind = 'verdict' AND verdict = 'blocked' AND actor = %s"
        "   AND lower(sha) LIKE ANY(%s::text[])"
        " ORDER BY id DESC LIMIT 1",
        (sender, patterns))
    if not verdicts:
        return None
    verdict = verdicts[0]
    try:
        lot = int(verdict["work_item_id"])
    except (KeyError, TypeError, ValueError):
        return None
    verdict_sha = str(verdict.get("sha") or "").strip().lower()
    pairs = {(str(actor or "").strip().lower(),
              str(head or "").strip().lower()) for actor, head in carried or ()}
    if (sender.lower(), verdict_sha) in pairs:
        return None
    item = None
    if lock:
        # #9886 : le verrou du lot que le gel tient jusqu'à son commit. Pris
        # avant la lecture du dernier gel, il ordonne les deux opérations :
        # un gel concurrent attend le commit de l'envoi (qui sera balayé
        # ensuite), ou l'envoi attend le commit du gel et lit la nouvelle tête.
        item = db.query(
            "SELECT assignee FROM work_items WHERE id = %s FOR SHARE", (lot,))
        if not item:
            return None
    freeze = db.query(
        "SELECT id, sha, actor"
        "  FROM work_item_milestones"
        " WHERE work_item_id = %s AND kind = 'frozen'"
        " ORDER BY id DESC LIMIT 1",
        (lot,))
    if not freeze:
        return None
    freeze = freeze[0]
    if str(freeze.get("sha") or "").strip().lower() == verdict_sha:
        # La tête du verdict est redevenue la tête gelée : le blocage est
        # actif, son courrier ne doit pas être déclassé (A→B→A, impl-11).
        return None
    # #2442 : un blocage reporté sur la nouvelle tête reste la tête gelée ;
    # son courrier n'est pas une information périmée.
    carried_verdict = db.query(
        "SELECT verdict, note FROM work_item_milestones"
        " WHERE work_item_id = %s AND kind = 'verdict' AND actor = %s"
        "   AND lower(sha) = lower(%s)"
        " ORDER BY id DESC LIMIT 1",
        (lot, sender, freeze.get("sha") or ""))
    if carried_verdict and (carried_verdict[0].get("verdict") or "") == "blocked" \
            and str(carried_verdict[0].get("note") or "").startswith(CARRIED_VERDICT):
        return None
    if item is None:
        item = db.query("SELECT assignee FROM work_items WHERE id = %s", (lot,))
    if not item:
        return None
    author = str(item[0].get("assignee") or "").strip()
    freezer = str(freeze.get("actor") or "").strip()
    if recipient not in (author, freezer):
        return None
    return {"freeze": int(freeze["id"]), "lot": lot,
            "sha": str(verdict.get("sha") or ""), "verdict": int(verdict["id"])}


def reconcile_pending_verdict_mail(
        db: Db, item_id: int, extra_recipients: Sequence[str] = (),
        *, carried: Sequence[tuple[str, str]] = ()) -> dict:
    """#9886 : aligne les courriers de verdict en boîte sur le gel courant.

    Appelé dans la transaction d'un gel et après un verdict : chaque message
    encore non remis à l'auteur qui rapporte un verdict `blocked` sur une tête
    remplacée reçoit `info` et la marque `verdict_superseded_by_freeze` ; il
    reste lisible et part au tour suivant, sans réveil, avec l'en-tête
    « superseded by freeze #n ». Inversement, un courrier déjà requalifié dont
    la tête redevient la tête courante (A→B→A) est réactivé : `info` et la
    marque sont retirées. `carried` nomme les couples `(acteur, tête)` que le
    report #2442 s'apprête à copier : leur blocage reste actif.

    La lecture est bornée aux destinataires auteurs : l'assigné du lot et les
    destinataires nommés par l'appelant (l'acteur du gel). Un courrier au
    pilote ou à un relecteur garde son réveil. Rend `{marked, restored}` : les
    ids effectivement marqués et réactivés (une remise concurrente n'est
    jamais réécrite).

    B relecteur impl-11 : toute la passe tient le verrou du lot (`FOR SHARE`
    sur `work_items`, la même ligne que le gel tient `FOR NO KEY UPDATE`
    jusqu'à son commit) et ouvre sa transaction. Le balayage d'un gel ne peut
    donc plus s'intercaler entre la lecture du dernier gel et la
    requalification, ni la restauration d'un retour B→A précéder une
    insertion classée sur l'ancien gel."""
    none = {"marked": [], "restored": []}
    if storage.is_remote(db):
        return none
    with db.transaction() as tx:
        # Le gel appellant tient déjà cette ligne : la reprise est sans effet.
        # Une requalification après verdict, hors gel, la prend et attend un
        # gel concurrent (ou le fait attendre) au lieu de courir avec lui.
        item = tx.query(
            "SELECT assignee FROM work_items WHERE id = %s FOR SHARE",
            (int(item_id),))
        if not item:
            return none
        recipients = []
        for name in [item[0].get("assignee"), *extra_recipients]:
            name = str(name or "").strip()
            if name and name not in recipients:
                recipients.append(name)
        if not recipients:
            return none
        rows = tx.query(
            "SELECT id, sender, recipient, body, payload, kind, work_item_id"
            "  FROM agent_mailbox"
            " WHERE recipient = ANY(%s::text[]) AND delivered_at IS NULL"
            "   AND NOT (payload @> '{\"urgent\": true}'::jsonb)"
            "   AND NOT (payload @> '{\"human\": true}'::jsonb)"
            " ORDER BY id", (recipients,))
        marked: list[int] = []
        restored: list[int] = []
        for row in rows:
            found = superseded_block_verdict(tx, row, carried=carried)
            tag = _payload(row).get(SUPERSEDED_BY_FREEZE)
            if found:
                if tag is not None and int(tag) == int(found["freeze"]):
                    continue
                changed = tx.query(
                    "UPDATE agent_mailbox"
                    "   SET payload = coalesce(payload, '{}'::jsonb) || %s::jsonb"
                    " WHERE id = %s AND delivered_at IS NULL"
                    " RETURNING id",
                    (json.dumps({"info": True,
                                 SUPERSEDED_BY_FREEZE: int(found["freeze"])}),
                     int(row["id"])))
                if changed:
                    marked.append(int(row["id"]))
            elif tag is not None:
                changed = tx.query(
                    "UPDATE agent_mailbox"
                    "   SET payload = payload - %s::text - %s::text"
                    " WHERE id = %s AND delivered_at IS NULL"
                    "   AND payload @> '{\"info\": true}'::jsonb"
                    " RETURNING id",
                    (SUPERSEDED_BY_FREEZE, "info", int(row["id"])))
                if changed:
                    restored.append(int(row["id"]))
        return {"marked": marked, "restored": restored}


def _nature(row: Any) -> str:
    """La nature d'un message dans son en-tête : passif (L125), événement,
    urgent ; '' pour un message ordinaire."""
    passif = passive_label(row)
    if passif:
        return " (%s)" % passif
    if is_event(row):
        return " (event%s)" % (", urgent" if is_urgent(row) else "")
    return " (urgent)" if is_urgent(row) else ""


#: #6642 : un « #NNNN » en tête du corps, seul rattachement deviné
_HEAD_LOT_RE = re.compile(r"\s*#(\d+)(?![\w-])")


def head_lot(db: Db, text: str) -> str | None:
    """#6642 : le lot qu'un « #NNNN » en tête du corps nomme, s'il existe.

    62 % des courriers partaient sans lot rattaché (auditeur #206650) alors
    que leur corps commençait par le numéro. Un numéro ailleurs dans le texte
    ne rattache rien (une citation n'est pas le sujet), ni un lot inconnu ;
    une lecture en échec non plus : le courrier part comme avant."""
    match = _HEAD_LOT_RE.match(text or "")
    if not match:
        return None
    try:
        item = storage.of(db).work.get(int(match.group(1)))
    except Exception:  # noqa: BLE001 - lecture en échec : pas de rattachement
        return None
    return str(int(item["id"])) if item else None


#: #9918 : un « #NNNN » n'importe où dans le corps, au plus `_CITED_MAX` lus
_CITED_RE = re.compile(r"(?<![\w#])#(\d{1,18})(?![\w-])")
_CITED_MAX = 20


def answered_questions(db: Db, sender: str, recipient: str, text: str) -> list[int]:
    """#9918 : les messages actifs de `recipient` à `sender` que ce corps cite.

    Une réponse à une question n'est jamais passive : bureau avait répondu
    `--info` à deux questions de codex1 (#245720, #245730), qui attendait en
    hold ; rien ne l'a réveillé pendant 4 h. Une lecture en échec ne retire
    rien : le marquage de l'expéditeur est gardé."""
    ids = []
    for match in _CITED_RE.finditer(text or ""):
        number = int(match.group(1))
        if number not in ids:
            ids.append(number)
        if len(ids) >= _CITED_MAX:
            break
    if not ids:
        return []
    try:
        return storage.of(db).mailbox.questions_answered(sender, recipient, ids)
    except Exception:  # noqa: BLE001 - lecture en échec : marquage gardé
        return []


def looks_like_ack(text: str) -> bool:
    """L125 : ce texte n'est-il QU'un accusé de réception ?

    Règle prudente — dans le doute, c'est un message ordinaire, qui réveille :
    au plus `ACK_MAX_CHARS` caractères ; ni chiffre ni point d'interrogation ;
    au moins une formule d'accusé (`ACK_WORDS` : « reçu », « merci »,
    « noté », « thanks »…) ; rien d'autre que ces formules, des mots de
    liaison (`ACK_FILLERS` : « bien », « pour ton retour »…), de la
    ponctuation et des émojis. « ok », « oui », « d'accord », « parfait »
    n'en sont jamais : ce sont des réponses, parfois un feu vert.
    """
    brut = (text or "").strip()
    if not brut or len(brut) > ACK_MAX_CHARS or any(ch.isdigit() for ch in brut):
        return False
    plat = "".join(ch for ch in unicodedata.normalize("NFKD", brut.casefold())
                   if not unicodedata.combining(ch))
    if "?" in plat:
        return False
    if any(ch.isalnum() for ch in re.sub(r"[a-z]+", "", plat)):
        return False  # lettres d'une autre écriture : prudence
    mots = re.findall(r"[a-z]+", plat)
    return (any(mot in ACK_WORDS for mot in mots)
            and all(mot in ACK_WORDS or mot in ACK_FILLERS for mot in mots))
