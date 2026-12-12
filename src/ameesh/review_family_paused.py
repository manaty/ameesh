# SPDX-License-Identifier: AGPL-3.0-only
"""#5424: identify a review quorum held by a whole budget-paused family.

Pure calculation shared by alerts and debit. Registry eligibility and the
latest freeze's designation are evidence; names and prose holds are not.
"""
from __future__ import annotations

import datetime
import json
import re
import time

from . import accounts, budget, provider_credits, review_designation as rd, \
    work_lifecycle as lifecycle

#: #6990 : la marque de journal qui prouve le repli, et que la relecture après
#: fusion relit. Le préfixe nomme la décision owner (#213032, option a).
#: #10147 : la note n'est qu'un index ; la preuve structurée (`evidence`,
#: `fallback_evidence`) est ce qui authentifie la marque (voir `authentic`).
FALLBACK_PREFIX = "paused-family-review-fallback:#213032:"
FALLBACK_SCHEMA = "ameesh-paused-family-fallback/1"

#: #10232 (décision owner #250952 a, signée le 10/12/2026 17:20Z) : le repli
#: s'ouvre aussi quand la famille manquante est entièrement retenue pour quota
#: (pause budget, allure comprise, ou crédits fournisseur épuisés) depuis plus
#: de `HELD_HOURS` heures, ou sans échéance de reprise lisible. Preuve : l'état
#: du registre et `status_since_ts`. L'extension expire avec le repli du §2.
HELD_HOURS = 2
EXTENSION_UNTIL = datetime.datetime(
    2026, 12, 12, 23, 59, 59, tzinfo=datetime.timezone.utc).timestamp()

#: #10304 : le motif porté par une retenue prouvée par des tours mesurés à
#: zéro jeton (#10283). Ce n'est pas un texte du registre : `blocked` ne le
#: fabrique que pour le repli (`credits=True`), et la preuve écrite du repli
#: ne garde que la famille, l'échéance et les comptes.
UNPRODUCTIVE_REASON = "turns measured at zero tokens with a failed end (#10283)"

#: #8264 : les décisions closes relues pour trouver une couverture de pause.
#: La table ne porte que quelques centaines de décisions ; la borne évite une
#: lecture sans fin sur une base ancienne. Une décision hors de cette fenêtre
#: ne couvre rien : le doute laisse l'attente ordinaire, jamais l'inverse.
DECISION_SCAN = 2000

#: L'échéance que la décision signée donne à sa règle : « (expire 26/11
#: 18:00Z) », « (expire: 2026-11-26 18:00Z) » ou une date seule, tenue
#: jusqu'à la fin du jour. Sans ce marqueur explicite, rien ne couvre la
#: pause : une date voisine (« jusqu'au 26/11 vers 16:00Z ») n'est pas une
#: échéance de règle et ne doit pas écourter la couverture.
_EXPIRES = re.compile(
    r"\bexpir\w*[^0-9]{0,40}?"
    r"(?:(?P<iso>\d{4}-\d{2}-\d{2})(?:[T ](?P<ih>\d{1,2}):(?P<im>\d{2}))?"
    r"|(?P<day>\d{1,2})/(?P<month>\d{1,2})(?:/(?P<year>\d{4}))?"
    r"(?:[ ]+(?:à[ ]+|vers[ ]+)?(?P<h>\d{1,2}):(?P<mi>\d{2}))?)"
    r"[ ]*(?:Z|UTC)?",
    re.IGNORECASE)

#: Une décision ne couvre une pause que si elle en parle : la question ou la
#: réponse retenue nomme la pause, le plafond ou l'indisponibilité. Une
#: décision de compte sans rapport, qui cite la famille et une échéance, ne
#: doit pas éteindre l'attente.
_PAUSE_CUE = re.compile(
    r"\bpause\b|\bpaused\b|\bindisponib\w*|\bplafond\b|\bquota\b|\bbudget\b"
    r"|\boverage\b|\bcap\b", re.IGNORECASE)


def _nature(row):
    reason = str(row.get("status_text") or "")[len(budget.PAUSE_PREFIX):].strip()
    if reason.lower().startswith(budget.CRITICAL_MARK.lower()):
        reason = reason[len(budget.CRITICAL_MARK):].strip()
    return accounts.pause_nature(reason).split("|")


def _account(row):
    nature = _nature(row)
    return nature[1] if nature[0] == "pause" else row.get("session_account")


def _window(row):
    nature = _nature(row)
    return nature[2] if nature[0] == "pause" else ""


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))


def _names(text, family):
    """La famille est nommée comme un mot : « codex » ne vaut pas pour
    « codex2 », et la casse du canon (« Codex ») est indifférente."""
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(str(family)),
                     str(text or ""), re.IGNORECASE) is not None


def _label_of(view):
    """Le libellé de l'option retenue, ou son libellé d'origine s'il manque
    (réponses antérieures à `option_label`)."""
    answer = view.get("answer") or {}
    label = str(answer.get("option_label") or "").strip()
    if label:
        return label
    option = str(answer.get("option") or "")
    for row in view.get("options") or ():
        if str((row or {}).get("key") or "") == option:
            return str((row or {}).get("label") or "")
    return ""


def decision_until(view):
    """L'échéance d'une décision owner signée qui couvre une pause, ou None.

    Preuve lue : réponse `answered`, canal `signed` avec sa preuve, décision
    non remplacée, et une échéance explicite dans le périmètre **retenu** (le
    libellé de l'option et le texte de la réponse). La question n'est pas lue
    pour l'échéance : elle décrit les options, dont celles qui n'ont pas été
    choisies. La **validité** de la preuve n'est pas jugée ici : elle se
    revérifie à part (`verified_coverages`, B #46462), sans quoi le canal
    `signed` ne serait qu'une déclaration."""
    if not isinstance(view, dict):
        return None
    answer = view.get("answer") or {}
    if str(view.get("state") or "") != "answered":
        return None
    if str(answer.get("channel") or "") != "signed" or not answer.get("proof"):
        return None
    if view.get("superseded_by"):
        return None
    scope = " ".join(part for part in (_label_of(view),
                                       str(answer.get("text") or "")) if part)
    match = _EXPIRES.search(scope)
    if match is None:
        return None
    created = float(view.get("created_ts") or time.time())
    try:
        if match.group("iso"):
            year, month, day = (int(part) for part in match.group("iso").split("-"))
            hour = int(match.group("ih") or 23)
            minute = int(match.group("im") or 59)
            inferred = False
        else:
            day, month = int(match.group("day")), int(match.group("month"))
            year = int(match.group("year") or 0) or datetime.datetime.fromtimestamp(
                created, datetime.timezone.utc).year
            hour = int(match.group("h") or 23)
            minute = int(match.group("mi") or 59)
            inferred = not match.group("year")
        until = datetime.datetime(year, month, day, hour, minute,
                                  tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None
    # Une date sans année qui tombe avant la décision est celle de l'année
    # suivante (une règle de décembre court jusqu'en janvier).
    if inferred and until.timestamp() < created - 86400:
        try:
            until = until.replace(year=until.year + 1)
        except ValueError:
            return None
    return until.timestamp()


def coverages(decisions, *, families, now, verify=None):
    """#8264 : les familles en pause qu'une décision owner signée couvre.

    Rend `{famille: {id, option, until, until_iso, by}}` pour les décisions
    `answered`, signées, non remplacées et non échues dont le périmètre retenu
    nomme la famille et une échéance. Deux décisions pour la même famille :
    la plus proche échéance tranche, pour ne jamais prolonger une couverture
    par une décision plus tardive.

    `verify` (#46462) : revérifie la preuve de la réponse
    (`decisions.verify_proof`). Sans elle, le canal `signed` et la présence
    d'une preuve ne sont qu'une déclaration : ni la clé owner, ni l'empreinte
    de la réponse, ni l'approbation ne sont prouvées, et rien ne couvre. Un
    refus ne couvre rien ; une exception remonte à l'appelant, qui la
    consigne comme lecture impossible."""
    now = float(now)
    out = {}
    for view in decisions or ():
        until = decision_until(view)
        if until is None or until <= now:
            continue
        answer = view.get("answer") or {}
        scope = " ".join(part for part in (_label_of(view),
                                           str(answer.get("text") or "")) if part)
        context = " ".join(part for part in (str(view.get("question") or ""),
                                             scope) if part)
        if not _PAUSE_CUE.search(context):
            continue
        try:
            ident = int(view.get("id"))
        except (TypeError, ValueError):
            continue
        if verify is None or not verify(view):
            continue
        for family in families or ():
            family = str(family or "").strip()
            if not family or not _names(scope, family):
                continue
            current = out.get(family)
            if current is not None and current["until"] <= until:
                continue
            out[family] = {"id": ident, "option": answer.get("option"),
                           "until": until, "until_iso": _iso(until),
                           "by": answer.get("by") or None}
    return out


def decisions_history(db, *, now):
    """Les décisions closes relues par le débit (voir `DECISION_SCAN`)."""
    from . import decisions
    return decisions.history(db, now=now, limit=DECISION_SCAN)


def verified_coverages(db, views, *, families, now):
    """Les couvertures dont la preuve signée est revérifiée (B #46462).

    `decisions.verify_proof` refuse une empreinte altérée, une approbation qui
    n'est pas celle de cette décision, une clé owner absente, révoquée ou
    remplacée, et une signature Ed25519 invalide. Une preuve refusée ne couvre
    rien ; une lecture en échec remonte, l'appelant la consigne."""
    from . import decisions
    return coverages(views, families=families, now=now,
                     verify=lambda view: bool(decisions.verify_proof(db, view)[0]))


def _held_since(row):
    """#10232 (B1 impl-01) : le début de la retenue, ou None s'il est illisible.

    `status_since_ts` date le statut (`blocked`), pas son motif : un agent
    retenu depuis 3 h pour une autre cause puis pour quota depuis 10 min
    garde un `status_since` de 3 h (migration 0446). Le début du motif
    (`status_reason_since_ts`) est exigé ; le plus récent des deux fait foi.
    """
    try:
        reason = float(row.get("status_reason_since_ts"))
    except (TypeError, ValueError):
        return None
    try:
        return max(reason, float(row.get("status_since_ts")))
    except (TypeError, ValueError):
        return reason


def blocked(designation, listing, *, project, families, now, pilot="", closed_hosts=(),
            decisions=None, credits=False, unproductive=()):
    """Return indispensable paused families, never infer an unknown author.

    The pool is the designation's (`review_designation_activation._candidates`):
    the project's pilot and agents on closed hosts are never reviewers, so they
    cannot make a paused family look reachable (N6 of #5424).

    `decisions` (#8264) : `{famille: couverture}` de `coverages`. Une pause
    couverte garde son calcul et porte en plus `decision` (id, option,
    échéance) ; sans cette lecture, aucune couverture n'est supposée.

    `credits` (#10232) : un relecteur retenu par l'épuisement des crédits de
    son compte fournisseur (`provider_credits_exhausted: h/a`) compte comme
    une pause, sans échéance (la sonde bornée le libère à tout moment). Seul
    le repli le demande ; les alertes gardent la pause budget seule.

    `unproductive` (#10304) : les agents dont les derniers tours mesurés n'ont
    rien produit (#10283, `review_designation_activation.
    _zero_token_reviewers`) sont, pour le repli seul, une preuve d'épuisement
    du compte fournisseur : leur siège manuel ne couvre plus le gel, et leur
    famille ne doit pas paraître joignable. Le doute n'exclut personne : la
    liste vient d'une mesure bornée, et un relecteur productif de la même
    famille garde la famille active.
    """
    required = designation.get("required")
    authors = set(designation.get("author_families") or ())
    if (not required or not authors or designation.get("unknown_authors")
            or designation.get("quorum") or not designation.get("shortfall")):
        return []
    unproductive = {str(name or "").strip() for name in unproductive or ()
                    if str(name or "").strip()}
    # La mesure 0/0 n'est une preuve de crédit que pour le repli : les alertes
    # (credits=False) gardent leur lecture budget, sans ce candidat en moins.
    candidates = rd.candidates_from_registry(
        listing, project=project, families=families,
        closed_hosts=closed_hosts,
        unproductive=unproductive if credits else ())
    by_name = {row["name"]: row for row in listing}
    closed = {str(host).strip() for host in closed_hosts or () if str(host).strip()}
    # Out of the pool, not merely unavailable: a closed-host reviewer is no
    # budget evidence either, and must not stop the family's pause scan.
    candidates = [candidate for candidate in candidates if candidate.name != pilot
                  and str(by_name[candidate.name].get("host") or "").strip() not in closed]
    by_family = {}
    for candidate in candidates:
        if candidate.family and candidate.family not in authors:
            by_family.setdefault(candidate.family, []).append(candidate)
    acquired = set(designation.get("acquired_families") or ()) - authors
    reachable = acquired | {family for family, rows in by_family.items()
                            if any(row.available for row in rows)}
    if len(reachable) >= required or len(set(by_family) | acquired) < required:
        return []
    out = []
    for family, candidates in sorted(by_family.items()):
        if family in reachable:
            continue
        pauses = []
        for candidate in candidates:
            row = by_name[candidate.name]
            text = str(row.get("status_text") or "")
            # #10304 : un tour mesuré à zéro jeton ne prouve pas un crédit
            # épuisé, mais il est la mesure bornée du siège qui ne répond plus
            # (#10283) ; pour le repli seul, il compte comme une retenue sans
            # échéance, comme `provider_credits_exhausted`. Le compte se lit
            # alors sur le registre, pas dans un texte qui n'est pas un statut.
            credits_hold = provider_credits.is_held(text)
            held = bool(credits) and (credits_hold
                                      or candidate.name in unproductive)
            # A dead/retired/operator-held reviewer is not evidence of a
            # budget pause. Short account windows remain eligible (#3876).
            resumed = dict(row, status="idle", status_text="")
            if (not rd.is_available(resumed)
                    or str(row.get("status") or "").lower() in ("dead", "stopped")
                    or not (held or text.lower().startswith(budget.PAUSE_PREFIX))
                    or (not held and rd.is_short_window_pause(text))):
                break
            deadline = None if held else accounts.pause_deadline(text)
            if deadline is not None and deadline <= now:
                break
            account = (text[len(provider_credits.STATUS_PREFIX):].strip()
                       .partition("/")[2] if credits_hold else _account(row))
            pauses.append({"name": candidate.name,
                           "account": account,
                           "resume_ts": deadline,
                           "reason": text or UNPRODUCTIVE_REASON,
                           "since_ts": _held_since(row)})
        else:
            if pauses:
                deadlines = [p["resume_ts"] for p in pauses if p["resume_ts"] is not None]
                entry = {"family": family, "pauses": pauses,
                         "resume_ts": min(deadlines) if deadlines else None}
                coverage = (decisions or {}).get(family)
                if coverage:
                    entry["decision"] = dict(coverage)
                out.append(entry)
    return out


def fallback(designation, listing, *, project, families, now, min_hours,
             pilot="", closed_hosts=(), unproductive=()):
    """#6990 : le repli de la porte quand une famille requise est en pause.

    Décision owner #213032 option a : la porte admet un lot sur **un** avis
    d'une famille autre que celle de l'auteur, plus la CI complète du paquet,
    quand la famille qui manque est entièrement en pause budget et que sa
    reprise est à plus de `min_hours` heures. Rend la preuve du repli, ou
    `None` — jamais un repli supposé.

    Le cas est étroit à dessein : le barème exige exactement deux avis, il en
    manque exactement un, et cette unique famille manquante est en pause. Un
    siège manquant pour une autre raison (agent indisponible, pool
    incomplet), une famille en pause multiple, un auteur inconnu ou un quorum
    déjà acquis ne l'ouvrent pas : le repli ne couvre que la pause budget
    prouvée par `blocked` (#5424), avec une échéance lisible.

    #10232 (décision owner #250952 a, jusqu'à `EXTENSION_UNTIL`) : la famille
    retenue pour quota — pause budget (allure comprise) ou crédits
    fournisseur épuisés — ouvre aussi le repli sans échéance de reprise
    lisible, ou quand elle est entièrement retenue depuis plus de
    `HELD_HOURS` heures (début du motif, `status_reason_since_ts` du
    registre). `basis` dit lequel.
    #10304 : `unproductive` (les tours 0/0 à fin `failed` de #10283) prouve la
    même retenue quand le registre paraît encore disponible ; la famille n'est
    alors pas joignable, et c'est cette preuve bornée qui ouvre le repli.
    Les classes à deux familles du §2 restent fermées par le canon
    (`paused_family_reviews`), comme avant.
    """
    if type(min_hours) is not int or min_hours <= 0:
        return None
    designation = designation or {}
    if designation.get("required") != 2:
        return None
    if int(designation.get("shortfall") or 0) != 1:
        return None
    if designation.get("quorum") or designation.get("unknown_authors"):
        return None
    pauses = blocked(designation, listing, project=project, families=families,
                     now=now, pilot=pilot, closed_hosts=closed_hosts,
                     credits=float(now) <= EXTENSION_UNTIL,
                     unproductive=unproductive)
    if len(pauses) != 1:
        return None
    pause = pauses[0]
    # La reprise de la famille est la plus tôt de ses comptes ; un seul compte
    # sans échéance lisible rend la reprise illisible (`None`).
    resume = None
    try:
        resume = min(float(row.get("resume_ts")) for row in pause.get("pauses") or ())
    except (TypeError, ValueError):
        resume = None
    if resume is not None and resume > float(now) + min_hours * 3600:
        basis = "resume"
    elif float(now) > EXTENSION_UNTIL:
        return None
    elif resume is None:
        # #10232 (#250952 a) : aucune échéance lisible ouvre le repli.
        basis = "no-resume"
    else:
        # #10232 (#250952 a) : retenue pour quota depuis plus de `HELD_HOURS`
        # heures. La famille n'est entière retenue que depuis son dernier
        # relecteur retenu ; un début de motif illisible ne prouve rien.
        try:
            since = max(float(row.get("since_ts"))
                        for row in pause.get("pauses") or ())
        except (TypeError, ValueError):
            return None
        if float(now) - since <= HELD_HOURS * 3600:
            return None
        basis = "held"
    accounts_ = sorted({str(row.get("account") or "").strip()
                        for row in pause.get("pauses") or ()
                        if str(row.get("account") or "").strip()})
    return {"schema": FALLBACK_SCHEMA, "family": str(pause.get("family") or ""),
            "pauses": list(pause.get("pauses") or ()),
            "resume_ts": resume, "accounts": accounts_,
            "min_hours": min_hours, "required": 2, "shortfall": 1,
            "basis": basis}


def fallback_evidence(evidence, frozen: str) -> dict:
    """La preuve structurée du repli, écrite dans `work_item_events.evidence`.

    #10147 : la note du journal n'est qu'un index. Cette preuve est la même
    charge utile (`FALLBACK_SCHEMA`) que le texte, dans la colonne que les
    écritures à texte libre du journal ne remplissent jamais (`work note`,
    `move --note`, `add`…) : recopier le texte ne suffit donc pas à faire
    croire à un repli de la porte.
    """
    return {"schema": FALLBACK_SCHEMA,
            "freeze": str(frozen or "").strip().lower(),
            "family": str(evidence.get("family") or ""),
            "required": 2, "admitted": 1,
            # #10232 (N1 impl-01) : sans échéance lisible, `null`, jamais 0.
            "resume_ts": (float(evidence["resume_ts"])
                          if evidence.get("resume_ts") else None),
            "accounts": sorted(str(account) for account in
                               evidence.get("accounts") or () if str(account))}


def fallback_note(evidence, frozen: str) -> str:
    """La marque de journal du repli, lisible et sans secret (#6990).

    Le texte est stable pour la même preuve : la porte l'écrit avec
    `once=True`, une seconde admission ne duplique donc pas la ligne. Le gel
    exact y figure, pour que la relecture après fusion ne rattache le repli
    qu'à la tête qu'il a réellement couverte. #10147 : ce texte n'est qu'un
    index ; il ne vaut que par `fallback_evidence` (voir `authentic`).
    """
    return (FALLBACK_PREFIX
            + json.dumps(fallback_evidence(evidence, frozen),
                         ensure_ascii=False, sort_keys=True))


def is_fallback_note(text) -> bool:
    """Vrai pour une ligne qui se présente comme une marque de repli."""
    return str(text or "").lstrip().startswith(FALLBACK_PREFIX)


#: les champs de la preuve qui font foi ; tout le reste de la charge utile est
#: décoratif et ne doit pas permettre d'altérer la famille ou le gel lus.
_PROOF_FIELDS = ("schema", "freeze", "family", "required", "admitted",
                 "resume_ts", "accounts")


def _proof(payload) -> dict | None:
    if not isinstance(payload, dict) or payload.get("schema") != FALLBACK_SCHEMA:
        return None
    return {key: payload.get(key) for key in _PROOF_FIELDS}


def _evidence_of(row) -> dict | None:
    evidence = (row or {}).get("evidence") if isinstance(row, dict) else None
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return None
    return _proof(evidence)


def authentic(rows, *, actor: str) -> list:
    """#10147 : les marques de repli **authentifiées** du journal, dans l'ordre.

    Une marque n'est qu'un index : la note libre (`work note --actor`) est
    ignorée. Seule compte une ligne dont la colonne `evidence` porte la preuve
    structurée écrite par la porte (`fallback_evidence`) et dont l'acteur est
    le système. Le texte et la preuve doivent concorder champ pour champ :
    une preuve recopiée sur une autre famille ou un autre gel ne vaut rien, et
    la charge utile rendue vient de la preuve, jamais du texte.

    Les marques héritées (texte seul, écrites avant #10147) ne sont **pas**
    promues : un gel réel et une désignation « famille sans relecteur » sont
    publics, donc une note forgée par `work note --actor ameesh` les
    satisferait sans admission de la porte (B cx2, 10/12). Elles restent des
    index inertes ; la relecture due est ouverte par les lots déjà créés.
    """
    out = []
    for row in rows or ():
        if not isinstance(row, dict) or str(row.get("actor") or "") != actor:
            continue
        note = str(row.get("note") or "")
        if not is_fallback_note(note):
            continue
        text_payload = recorded([note])
        if not text_payload:
            continue
        proven = _evidence_of(row)
        if proven is None or proven != _proof(text_payload[0]):
            continue
        out.append(proven)
    return out


def recorded(notes):
    """Les preuves de repli lisibles dans des notes de journal (#6990).

    Une note illisible est ignorée : elle ne prouve ni n'interdit le repli, et
    la relecture après fusion ne s'ouvre que sur une preuve complète. Rend les
    charges utiles décodées, dans l'ordre reçu.
    """
    out = []
    for note in notes or ():
        text = note if isinstance(note, str) else str((note or {}).get("note") or "")
        at = text.find(FALLBACK_PREFIX)
        if at < 0:
            continue
        try:
            payload = json.loads(text[at + len(FALLBACK_PREFIX):].strip())
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("schema") == FALLBACK_SCHEMA:
            out.append(payload)
    return out


def exclusions(cfg, db, projects, listing):
    """The pilots (by project) and closed hosts `blocked` leaves out.

    Same readers as the designation (`review_designation_activation._notify`,
    `alert_briefs.claims_closed_hosts`); an unreadable source excludes nobody.
    """
    from . import alert_briefs, review_designation_activation as activation
    pilots = {project: activation._notify(cfg, db, project, listing)
              for project in sorted(set(projects))}
    try:
        closed = alert_briefs.claims_closed_hosts(db)
    except Exception:  # noqa: BLE001 - no proof a host is closed
        closed = set()
    return pilots, closed


def alerts(items, milestones, events, listing, *, families, now, pilots=None,
           closed_hosts=(), verdict_family=None):
    """One alert per family/episode, across projects and frozen lots.

    `verdict_family` (#10240) lit la famille du reçu exact d'un verdict, comme
    la porte : la marque du gel peut nommer codex un agent exécuté en repli
    deepseek, et une famille ne doit pas paraître couverte par cet avis.
    """
    from . import debit, exploitation
    grouped = {}
    ms, ev = {}, {}
    for row in milestones:
        ms.setdefault(int(row["work_item_id"]), []).append(row)
    for row in events:
        event = dict(row)
        event.setdefault("at_ts", event.get("created_ts"))
        ev.setdefault(int(row["work_item_id"]), []).append(event)
    agent_families = {str(row["name"]).casefold(): rd.live_family(row, families=families)
                      for row in listing}
    for item in items:
        ident = int(item["id"])
        if item.get("state") and item["state"] not in lifecycle.TO_VALIDATE:
            continue
        designation = debit.designations(ms.get(ident, []), ev.get(ident, []),
                                          agent_families=agent_families,
                                          verdict_family=verdict_family)
        if not designation.get("freeze"):
            continue
        project = item.get("app") or ""
        for pause in blocked(designation, listing, project=project,
                             families=families, now=now,
                             pilot=(pilots or {}).get(project) or "",
                             closed_hosts=closed_hosts):
            family = pause["family"]
            alert = grouped.setdefault(family, dict(
                schema=exploitation.ALERT_SCHEMA, type="review_family_paused",
                agent=None, since=None, value=None, threshold=None, family=family,
                resume_ts=pause["resume_ts"], pauses=[], held_lots=[]))
            for row in pause["pauses"]:
                if row not in alert["pauses"]:
                    alert["pauses"].append(row)
            frozen = float(designation["freeze"].get("at_ts") or now)
            alert["held_lots"].append(dict(lot=ident, issue_ref=item.get("issue_ref"),
                                      project=item.get("app"), age_s=max(0, now-frozen)))
    for alert in grouped.values():
        # The episode belongs to the family, not to today's held projects.
        # Removing a project's last lot must not create another notification.
        # #6809 : the deadline stays out of the key — a pace pause recomputes
        # it at every pass (01:30, 01:33, 01:36), which re-briefed the same
        # pause every 30 s. The account and its window name the episode.
        alert["episode"] = sorted({
            (_account(row) or "", _window(row))
            for row in listing if rd.live_family(row, families=families) == alert["family"]
            and str(row.get("status_text") or "").lower().startswith(budget.PAUSE_PREFIX)
            and not rd.is_short_window_pause(row["status_text"])}, key=repr)
        deadlines = [p["resume_ts"] for p in alert["pauses"] if p["resume_ts"] is not None]
        alert["resume_ts"] = min(deadlines) if deadlines else None
        alert["held_lots"].sort(key=lambda row: row["lot"])
        alert["lots"] = [row["lot"] for row in alert["held_lots"]]
        alert["detail"] = description(alert)
    return list(grouped.values())


def description(alert):
    import datetime
    deadline = alert.get("resume_ts")
    resume = (datetime.datetime.fromtimestamp(deadline, datetime.timezone.utc).isoformat()
              if deadline is not None else "unknown (check account)")
    accounts_ = ", ".join(sorted({p.get("account") or "unknown" for p in alert["pauses"]}))
    lots = ", ".join("#%s (%s, %.1f h)" % (row["lot"], row.get("issue_ref") or "no issue",
                                          row["age_s"] / 3600) for row in alert["held_lots"])
    return ("Review family %s paused on budget; account(s): %s; earliest resume: %s. "
            "Held lots: %s. Expected action: inspect ameesh accounts list and ameesh budget; "
            "use an authorized fallback account, obtain a cap decision, or request an owner "
            "decision. Preserve the required independent review families."
            % (alert["family"], accounts_, resume, lots))
