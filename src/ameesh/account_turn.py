# SPDX-License-Identifier: AGPL-3.0-only
"""Les comptes multiples côté exécuteur (lot L30, décision 0027).

Points d'accroche de `runner.AgentWorker`, regroupés ici pour que l'exécuteur
ne porte que des appels d'une ligne :

* `choose`     — avant chaque tour, dans la garde de budget : choisit le compte
                 (0034 : la session garde son compte sous son seuil ; sinon
                 celui qui a le plus de retard sur son rythme, amendement
                 L117 ; pause si tous sont au seuil) et journalise le choix et
                 sa raison ;
* `continuity` — avant de consommer le travail : si la session de l'agent a
                 été ouverte sous un autre compte et que le harnais ne peut pas
                 la reprendre sous le nouveau, rotation avec résumé (L11) ;
* `for_turn`, `apply`, `mark` — dans le tour : le compte du tour, son
                 environnement (CLAUDE_CONFIG_DIR / CODEX_HOME / clé), et le
                 marqueur qui attribue au compte les relevés du tour ;
* `attach_profile` — à l'attache interactive : reprend la session sur le
                 compte sous lequel elle a tourné, jamais le compte actif de
                 l'hôte quand il diffère (#7644).

Jamais au milieu d'un tour : tout se décide avant le lancement du harnais.
"""
from __future__ import annotations

import json
import os
import sys
import time

from . import accounts, adapters, auth_failure, cost as cost_mod, db as db_mod, registry
from . import account_window, storage

#: compte indisponible (configuration ou base) : le tour ne part pas
INVALID = object()

#: reprise quand le résumé n'a pas pu être produit sous l'ancien compte
FALLBACK_RESUME = (
    "Resuming after an account switch: the previous session (%s), opened under "
    "account %s, cannot be resumed under account %s and could not be "
    "summarized. Reread your project thread and the state of your lot before continuing."
)


def _log(message: str) -> None:
    from .runner import log_async
    log_async(message)


def own_harness(worker) -> str:
    """Le harnais de l'agent (son registre)."""
    return (worker.agent or {}).get("harness") or ""


def _harness(worker) -> str:
    """Le harnais du tour : celui du compte imposé (résumé d'une rotation),
    sinon le harnais emprunté par un agent critique (L242b (3)), sinon le
    sien."""
    override = getattr(worker, "_harness_override", None)
    if isinstance(override, str) and override:
        return override
    borrowed = getattr(worker, "_borrowed", None)
    if isinstance(borrowed, tuple):
        return borrowed[0]
    return own_harness(worker)


def session_model(worker, book) -> str:
    """Le modèle du prochain tour de l'agent sur son harnais, comme le runner
    le passe : celui du registre (`ameesh set <agent> model=…`), sinon l'état
    local (`<state>/<agent>/model`) ; '' si aucun (#1580 tranche 3)."""
    return (getattr(worker, "agent", None) or {}).get("model") or book.model_of(worker.name)


def choose(worker, book=None, *, pause: bool = True, margin: bool | None = None,
           probe: bool = False) -> str | None:
    """Choisit le compte du prochain tour. None : aucun compte déclaré.

    Rend '' quand un compte est retenu (posé dans `worker._account`), la raison
    de pause sinon. `pause=False` (garde de budget désactivée) : on bascule
    quand même, et le rythme ne met jamais en pause — mais L226b : un compte
    en overage ou au-dessus d'un plafond fixe n'est jamais retenu ; s'il n'en
    reste pas d'autre, la raison est rendue et le tour ne part pas.

    `margin` (L242b) : la réserve des non-critiques sous le rythme ; par
    défaut, pour un non-critique seulement (`accounts.choose`).

    `probe` (#6031) : relit la jauge Codex chez le fournisseur si la pause
    repose sur un relevé de plus d'une heure. Réservé à l'exécuteur (garde de
    budget) : une simulation, un affichage ou un test ne sonde pas le réseau.
    """
    harness = own_harness(worker)        # L242b (3) : toujours le sien d'abord
    worker._account_exception = None
    worker._account_exception_live = None
    try:
        items = accounts.profiles(worker.cfg, harness)
    except accounts.AccountError as exc:
        return "invalid account configuration: %s" % exc if pause else None
    if not items:
        if harness == "codex":
            if book is None:
                book = cost_mod.CostBook(state_dir=worker.cfg.state_dir, db=worker.db,
                                         tools={worker.name: harness})
            return book.default_account_error(harness) or None
        return None
    if book is None:
        book = cost_mod.CostBook(state_dir=worker.cfg.state_dir, db=worker.db,
                                 tools={worker.name: harness})
    try:
        choice = accounts.choose(worker.db, worker.cfg.host, harness, items, book,
                                 agent=worker.name, paced=pause,
                                 session_account=session_account(worker, items),
                                 critical=is_critical(worker), margin=bool(margin),
                                 # #1580 (tranche 3) : les seaux propres au
                                 # modèle de l'agent comptent pour lui seul
                                 model=session_model(worker, book),
                                 # #2580 : politique et registre des comptes
                                 # partagés de l'hôte
                                 cfg=worker.cfg, probe=probe)
    except db_mod.Unavailable:
        # Base injoignable (L72) : ce n'est ni une pause budget ni un problème
        # de migration — l'exécuteur suspend les tours et réessaie, avec son
        # propre statut « base injoignable », levé au retour de la base.
        raise
    except db_mod.DbError as exc:
        # sans état des comptes, on ne sait pas quel compte est sous le seuil
        return ("account state unavailable (%s)" % db_mod.explain(exc)
                if pause else None)
    if harness == 'claude' and is_critical(worker):
        from . import account_rotation
        try:
            choice = account_rotation.coordinate(worker, items, book, choice,
                                                   now=time.time(), pause=pause,
                                                   margin=bool(margin))
        except db_mod.Unavailable:
            raise
        except db_mod.DbError as exc:
            return 'account wave unavailable (%s)' % db_mod.explain(exc)
    elif choice.switched:
        if not journal(worker, harness, choice.switched):
            return "account state unavailable: switch not journalized"
    if harness == 'claude':
        # Selection also runs while idle. Every persona's effective change,
        # including adoption of an already selected shared account, belongs
        # at its next turn boundary and starts its own dwell clock there.
        origin = session_account(worker, items)
        pending = choice.switched if is_critical(worker) else None
        if choice.profile is not None and origin and choice.profile.name != origin:
            pending = dict(pending or {}, **{
                'from': origin, 'to': choice.profile.name, 'kind': 'agent',
                'reason': (pending or {}).get('reason') or choice.why or 'turn account change'})
        worker._pending_claude_switch = pending
    if choice.profile is None:
        from . import account_exception
        exception = account_exception.preview(worker, items, book, margin=bool(margin))
        if exception is not None:
            profile, decision_id = exception
            worker._account_exception = decision_id
            worker._account_exception_margin = bool(margin)
            choice = accounts.Choice(profile, profile, per_agent=True,
                                      why="signed one-turn exception, decision #%d" % decision_id)
    if choice.profile is None:
        # garde de budget désactivée (`pause=False`) : `accounts.choose` a déjà
        # levé le rythme ; il ne reste que des comptes en overage ou au-dessus
        # d'un plafond fixe (L226b) — pas de tour, quels que soient les réglages
        return choice.reason
    # #3779 : la fenêtre courte du fournisseur (bucket de rafale/concurrence
    # non exposé, partagé par toutes les sessions du compte) est une garde
    # ABSOLUE, comme l'overage : elle ne dépend ni du rythme ni de `pause`.
    # Le cooldown et le plafond de tours actifs sont lus en base, donc sur
    # tous les hôtes ; l'agent en cours est exclu du compte (il ne se bloque
    # pas lui-même au moment de choisir).
    raison_courte, levee = account_window.reason_and_lift(
        worker.db, harness, choice.profile.name, exclude_agent=worker.name,
        profile=choice.profile)
    if levee is not None:
        # #3218 : le worker se réveille à la levée, pas au sondage suivant
        note = getattr(worker, "note_due_at", None)
        if note is not None:
            note(levee)
    log_choice(worker, harness, choice)
    worker._account = choice.profile
    if raison_courte:
        return raison_courte
    return ""


def fallback(worker, reason: str, limits=None, *, probe: bool = False) -> str:
    """L242b (3) : un agent critique en pause budget sur son harnais tourne
    sous un autre, dans l'ordre de `critical_fallback_harnesses` (Codex au
    forfait, puis DeepSeek à clé d'API). Le premier qui a de la marge est
    retenu (`worker._borrowed = (harnais, compte ou None)`, `worker._account`)
    et '' est rendu ; sinon `reason`, inchangée.

    `probe` (#6031) : même relecture de jauge que `choose`, réservée à la
    décision réelle de l'exécuteur.

    Un harnais retenu doit être installé (`adapters.adapter_for`), avoir un
    compte sous son seuil (choix propre à l'agent, `critical=True` ; sans
    compte déclaré, son forfait par défaut sous son rythme) et, s'il est payé
    au token, tenir dans le plafond du mesh (plein : l'agent est critique ;
    les non-critiques s'arrêtent avant, L242b (2)). Le changement de harnais
    se fait par rotation avec résumé (`continuity`)."""
    for harness in getattr(worker.cfg, "critical_fallback_harnesses", None) or ():
        if harness == own_harness(worker):
            continue
        try:
            adapters.adapter_for(harness)
        except Exception:  # noqa: BLE001 - harnais absent de l'hôte : suivant
            continue
        try:
            items = accounts.profiles(worker.cfg, harness)
        except accounts.AccountError:
            continue
        kwargs = limits.book_kwargs() if limits is not None else {}
        book = cost_mod.CostBook(state_dir=worker.cfg.state_dir, db=worker.db,
                                 tools={worker.name: harness}, **kwargs)
        profile = None
        try:
            if items:
                choice = accounts.choose(
                    worker.db, worker.cfg.host, harness, items, book, agent=worker.name,
                    critical=True, session_account=session_account(worker, items)
                    if session_harness(worker) == harness else None,
                    # #1580 (tranche 3) : sous un harnais emprunté, le tour
                    # part sans modèle (runner) : modèle inconnu, les seaux
                    # de modèle sont écartés
                    model="", cfg=worker.cfg, probe=probe)
                if choice.profile is None or choice.auth_blocked:
                    continue
                profile = choice.profile
            elif book.pace_exceeded(harness):
                continue
            if book.over(worker.name, pace=False, account_checked=bool(items)):
                continue                    # payé au token : plafond du mesh
            # #3779 : même un agent critique qui emprunte Codex ne contourne pas
            # la fenêtre courte du compte (cooldown partagé, plafond de tours).
            raison_courte = account_window.reason(
                worker.db, harness, profile.name if profile else "",
                exclude_agent=worker.name, profile=profile)
            if raison_courte:
                _log("[%s] fallback %s refused: %s"
                     % (worker.name, harness, raison_courte))
                continue
        except db_mod.Unavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - état illisible : suivant
            _log("[%s] fallback harness %s unreadable (%s)" % (worker.name, harness, exc))
            continue
        previous = getattr(worker, "_borrowed_seen", None)
        worker._borrowed = (harness, profile)
        worker._account = profile
        label = "%s/%s" % (harness, profile.name if profile else "(default)")
        if previous != label:
            worker._borrowed_seen = label
            texte = ("Critical agent at threshold on every %s account (%s): its turns "
                     "run under %s until its own account has headroom again (L242b)."
                     % (own_harness(worker), reason, label))
            _log("[%s] %s" % (worker.name, texte))
            worker._fil_note(texte, meta={"action": "harnais", "harnais": harness,
                                          "compte": profile.name if profile else None})
        return ""
    return reason


#: #11298 (décision owner #269949 a) : durée de vie de la lecture des forfaits
#: sous-utilisés (`sous_utilisation.plan_underused`) — elle relit jauges et
#: historique, et l'ouverture d'une session de lot ne la demande qu'une fois
UNDERUSED_TTL_S = 120.0
_underused_seen: dict = {}


def forfait_first_harnesses(cfg) -> tuple:
    """#11298 : les harnais au forfait qu'un agent payé au jeton emprunte,
    dans l'ordre (`forfait_first_harnesses`, défaut Codex puis Claude)."""
    return tuple(getattr(cfg, "forfait_first_harnesses", None) or ())


def forfait_candidate(worker) -> bool:
    """#11298 règle 1 : l'agent peut-il emprunter un forfait ? Non critique
    (un critique a son repli, L242b (3)), harnais propre payé au jeton.
    Descripteurs illisibles : non, dans le doute rien ne change."""
    own = own_harness(worker)
    if not own or not forfait_first_harnesses(worker.cfg) or is_critical(worker):
        return False
    try:
        return own in cost_mod.paid_harnesses_of()
    except Exception:  # noqa: BLE001 - descripteurs illisibles : pas d'emprunt
        return False


def forfait_borrowing(worker) -> bool:
    """#11298 : le tour en préparation part-il sous un forfait emprunté
    (règle 1), et non sous le repli d'un critique ?"""
    return isinstance(getattr(worker, "_borrowed", None), tuple) \
        and bool(getattr(worker, "_forfait_borrow", False))


def underused_accounts(worker, now: float | None = None) -> set:
    """#11298 : les comptes `(harnais, compte ou None)` qu'`plan_underused`
    déclare sous-utilisés (perte projetée à la remise à zéro au-dessus du
    seuil, compte sous son plafond de pause non critique, réserve des
    critiques déduite). Lu sans la liste des agents : seul le compte compte,
    pas la tenue des agents de son harnais. Gardé `UNDERUSED_TTL_S`."""
    from . import sous_utilisation
    now = time.time() if now is None else now
    seen = _underused_seen.get(id(worker.db))
    if seen is not None and now - seen[0] < UNDERUSED_TTL_S:
        return seen[1]
    alerts = sous_utilisation.plan_underused(worker.db, [], now, cfg=worker.cfg)
    found = {(a.get("harness"), a.get("account") or None) for a in alerts}
    _underused_seen[id(worker.db)] = (now, found)
    return found


#: #11298 r1 (avis cx de mty-amh-impl-11) : les agents d'une famille sous
#: bail, avec le harnais EFFECTIF de chacun — la place de son dernier tour
#: (`account_turn_slots`, réservation d'emprunt comprise), sinon le harnais de
#: sa session vivante, sinon le déclaré
_FAMILY_SQL = (
    "SELECT r.name, coalesce(s.harness, nullif(r.session_harness, ''), r.harness)"
    " AS effective"
    "  FROM agent_registry r LEFT JOIN account_turn_slots s ON s.agent = r.name"
    " WHERE r.harness = %s AND r.name <> %s"
    "   AND coalesce(r.status, '') <> 'stopped'"
    "   AND coalesce(r.mode, '') <> 'externe'"
    "   AND r.lease_owner IS NOT NULL"
    "   AND r.lease_expires_at > clock_timestamp()")


def _reserve_borrow(worker, harness: str, label: str | None, *, dry: bool = False) -> bool:
    """#11298 règle 1 (4), comme `rebalance` : l'emprunt laisse au moins un
    autre agent sous bail de la famille propre qui tourne sous elle, pour
    qu'une relecture de cette famille reste désignable (§2).

    Vérifié et réservé d'un seul geste (avis de mty-amh-impl-11) : sous le
    verrou de la famille, l'agent relit le harnais effectif des autres puis
    pose sa place sous le forfait emprunté (`account_turn_slots`), visible du
    suivant dès le commit. Deux agents qui empruntent ensemble ne peuvent donc
    pas laisser la famille vide. Vaut pour toute entrée sous un forfait :
    session neuve, reprise d'une session mise de côté, session gardée.
    `dry` : la vérification seule, sans place posée (r2).
    Sans transaction (exécuteur médié) ou registre illisible : non."""
    own = own_harness(worker)
    db = worker.db
    if not own or db is None or storage.is_remote(db) or not hasattr(db, "transaction"):
        return False
    try:
        with db.transaction() as tx:
            tx.query("select pg_advisory_xact_lock(hashtext(%s))",
                     ("ameesh-forfait-family:%s" % own,))
            rows = tx.query(_FAMILY_SQL, (own, worker.name))
            if not any(r.get("effective") == own for r in rows):
                return False
            if dry:
                return True
            tx.query("insert into account_turn_slots (agent, harness, account, host, at)"
                     " values (%s, %s, %s, %s, now())"
                     " on conflict (agent) do update set"
                     " harness = excluded.harness, account = excluded.account,"
                     " host = excluded.host, at = excluded.at"
                     " returning agent",
                     (worker.name, harness, label or "", worker.cfg.host or ""))
            return True
    except db_mod.Unavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - registre illisible : pas d'emprunt
        _log("[%s] family reserve unreadable (%s)" % (worker.name, exc))
        return False


#: #11731 : les harnais sous lesquels l'auteur a déjà travaillé sur un lot —
#: reçus de provenance de ses commits, et session de lot mise de côté
_LOT_HARNESSES_SQL = (
    "SELECT harness FROM provenance_receipts"
    " WHERE actor = %s AND work_item_id = %s"
    " UNION SELECT harness FROM agent_lot_sessions"
    " WHERE agent = %s AND work_item_id = %s AND session_id IS NOT NULL")


def lot_harnesses(worker, lot) -> set | None:
    """#11731 : les harnais tracés de l'auteur sur `lot`, None si illisible
    ou si une trace n'a pas de harnais."""
    db = worker.db
    if db is None or storage.is_remote(db):
        return None
    try:
        rows = db.query(_LOT_HARNESSES_SQL, (worker.name, int(lot), worker.name, int(lot)))
    except db_mod.Unavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - trace illisible : doute
        _log("[%s] lot #%s harnesses unreadable (%s)" % (worker.name, lot, exc))
        return None
    seen = {str(r.get("harness") or "").strip() for r in rows}
    # avis B d'ameesh-cx2 : une session mise de côté sans harnais a une
    # origine inconnue, pas une première session
    return None if "" in seen else seen


def lot_switch_refusal(worker, lot, harness: str) -> str:
    """#11731 : pourquoi la session du lot `lot` de l'auteur ne passe pas
    sous `harness`, ou "".

    La porte (#2924, #11677) porte sur chaque delta toutes les familles de son
    auteur : un lot commencé sous deepseek puis repris sous claude ne laisse
    que codex, et le gel d'un lot sensible est refusé (#11711, #11666). Donc :

    * première session (aucune trace de l'auteur sur le lot) : le lot entier
      part sous `harness`, rien n'est refusé ;
    * la famille de `harness` est déjà tracée : rien n'est refusé ;
    * sinon un lot sensible (release, doute compris) garde son harnais
      (règle 1), et un autre lot ne bascule que si ses familles d'auteur
      laissent assez de familles éligibles pour ses avis (règle 2).

    Trace, canon ou classe illisible : refus (doute = sensible, §8)."""
    if lot is None:
        return ""
    seen = lot_harnesses(worker, lot)
    if seen is None:
        return "lot #%s: author harnesses unreadable" % lot
    if not seen or seen <= {harness}:
        return ""
    from . import lot_class, merge_queue, review_deltas, review_lot
    try:
        policy = review_lot.compiled_families(worker.db)
    except review_lot.FamiliesError:
        return "lot #%s: model families unreadable" % lot
    traced = {review_lot.family_of(h, policy) for h in seen}
    target = review_lot.family_of(harness, policy)
    if "" in traced or not target:
        return "lot #%s: author family unknown (%s)" % (lot, ", ".join(sorted(seen | {harness})))
    if target in traced:
        return ""                   # aucune famille d'auteur ajoutée
    families = traced | {target}
    klass = lot_class.of_lot(worker.db, int(lot), cfg=worker.cfg)
    if klass.get("doubt") or klass.get("class") in (lot_class.SENSITIVE,
                                                    lot_class.RELEASE):
        return ("lot #%s is %s and already written under %s: it keeps that harness"
                % (lot, klass.get("class"), ", ".join(sorted(seen))))
    if review_deltas.short_families(families, policy,
                                    merge_queue.required_verdicts(klass)):
        return ("lot #%s under %s would leave too few eligible review families"
                % (lot, ", ".join(sorted(families))))
    return ""


def borrow_forfait(worker, *, harness: str | None = None, account: str | None = None,
                   underused: bool = True, probe: bool = False, why: str = "",
                   dry: bool = False, lot=None) -> bool:
    """#11298 règle 1 (décision owner #269949 a) : un agent non critique payé
    au jeton tourne sous un forfait. Rend vrai et pose `worker._borrowed`,
    `worker._account` et `worker._forfait_borrow` si un harnais retient un
    compte ; sinon rien ne change.

    `harness`/`account` : garder la session déjà ouverte sous ce harnais et
    ce compte (la sous-utilisation n'est plus exigée, seul le seuil non
    critique compte) ; sinon les harnais de `forfait_first_harnesses`, dans
    l'ordre. `underused` : le compte doit être sous-utilisé
    (`underused_accounts`) — l'ouverture d'une session de lot. Dans tous les
    cas la famille propre reste gardée (`_reserve_borrow`), reprise et
    session gardée comprises. `dry` (r2, avis de mty-amh-docs-01) : dire
    seulement si l'emprunt passerait, sans place réservée ni état posé — le
    tour n'est pas encore choisi. `lot` (#11731) : la session de ce lot de
    l'agent ; un harnais qui rendrait ses familles d'auteur irrelisables
    (`lot_switch_refusal`) est passé.

    Le compte est celui d'un non-critique (`accounts.choose`, `critical=False`,
    `margin=True` : la réserve des critiques reste, jamais d'overage), hors
    authentification en échec, sous la fenêtre courte (#3779) et l'enveloppe
    de son compte de facturation (#1469). Un forfait n'est jamais soumis au
    plafond payé au jeton du mesh."""
    from . import account_budget
    if not forfait_candidate(worker):
        return False
    now = time.time()
    order = (harness,) if harness else forfait_first_harnesses(worker.cfg)
    paid = set(cost_mod.paid_harnesses_of())
    under = None
    for name in order:
        if not name or name == own_harness(worker) or name in paid:
            continue
        try:
            adapters.adapter_for(name)
        except Exception:  # noqa: BLE001 - harnais absent de l'hôte : suivant
            continue
        refus = lot_switch_refusal(worker, lot, name)
        if refus:
            _log("[%s] forfait %s not borrowed: %s (#11731)" % (worker.name, name, refus))
            continue
        try:
            items = accounts.profiles(worker.cfg, name)
            book = cost_mod.CostBook(state_dir=worker.cfg.state_dir, db=worker.db,
                                     tools={worker.name: name})
            profile = None
            if items:
                choice = accounts.choose(
                    worker.db, worker.cfg.host, name, items, book, agent=worker.name,
                    critical=False, margin=True, session_account=account,
                    # sous un harnais emprunté, le tour part sans modèle
                    model="", cfg=worker.cfg, probe=probe)
                if choice.profile is None or choice.auth_blocked:
                    continue
                if account and choice.profile.name != account:
                    continue                # la session ne se reprendrait pas
                profile = choice.profile
            elif book.pace_exceeded(name):
                continue
            label = profile.name if profile else None
            if underused:
                if under is None:
                    under = underused_accounts(worker, now)
                if (name, label) not in under:
                    continue
            if account_window.reason(worker.db, name, label or "",
                                     exclude_agent=worker.name, profile=profile):
                continue
            if profile is not None and account_budget.reason(worker.db, profile):
                continue
        except db_mod.Unavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - état illisible : suivant
            _log("[%s] forfait %s unreadable (%s)" % (worker.name, name, exc))
            continue
        if not _reserve_borrow(worker, name, label, dry=dry):
            _log("[%s] forfait not borrowed: last live %s agent (review family kept)"
                 % (worker.name, own_harness(worker)))
            return False
        if dry:
            return True
        worker._borrowed = (name, profile)
        worker._account = profile
        worker._forfait_borrow = True
        shown = "%s/%s" % (name, label or "(default)")
        if getattr(worker, "_forfait_seen", None) != shown:
            worker._forfait_seen = shown
            texte = ("Pay-per-token agent (%s): its lot session runs under the forfait "
                     "%s (%s), never in overage, reviews excluded (#11298, owner "
                     "decision #269949 a)." % (own_harness(worker), shown,
                                               why or "underused forfait"))
            _log("[%s] %s" % (worker.name, texte))
            worker._fil_note(texte, meta={"action": "harnais", "type": "forfait-first",
                                          "harnais": name, "compte": label})
        return True
    return False


def release_forfait(worker, why: str, harness: str | None = None) -> None:
    """#11298 : le tour repart sous le harnais propre (retour journalisé).
    La place réservée sous le forfait quitté (`harness`, sinon celui de
    l'emprunt courant) est retirée (r2, avis de mty-amh-docs-01) : l'agent
    n'est plus vu sous le forfait par `_FAMILY_SQL` et ne retient pas
    l'emprunt des autres agents de sa famille."""
    if harness is None and forfait_borrowing(worker):
        harness = worker._borrowed[0]
    worker._borrowed = None
    worker._forfait_borrow = False
    db = worker.db
    if harness and db is not None and not storage.is_remote(db):
        try:
            db.execute("DELETE FROM account_turn_slots WHERE agent = %s AND harness = %s",
                       (worker.name, harness))
        except db_mod.Unavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - place laissée : reprise au tour suivant
            _log("[%s] forfait slot not released (%s)" % (worker.name, exc))
    if getattr(worker, "_forfait_seen", None):
        texte = ("Pay-per-token agent back on its own harness %s (was %s): %s (#11298)."
                 % (own_harness(worker), worker._forfait_seen, why))
        worker._forfait_seen = None
        _log("[%s] %s" % (worker.name, texte))
        worker._fil_note(texte, meta={"action": "harnais", "type": "forfait-return",
                                      "harnais": own_harness(worker)})


def borrowing(worker) -> bool:
    """L242b (3) : le dernier tour lancé est-il parti sous un autre harnais
    que le sien (`turn_harness` de l'état local) ?"""
    read = getattr(worker, "_state_read", None)
    last = read("turn_harness") if callable(read) else ""
    return bool(isinstance(last, str) and last and last != own_harness(worker))


def session_harness(worker) -> str:
    """Le harnais sous lequel la session courante a tourné (L242b (3)) : noté
    par l'exécuteur à chaque session (`session_harness` de l'état local),
    sinon le sien."""
    read = getattr(worker, "_state_read", None)
    noted = read("session_harness") if callable(read) else ""
    return noted if isinstance(noted, str) and noted else own_harness(worker)


def is_critical(worker) -> bool:
    """L242b : l'agent est-il critique (orchestrateur, conception, auditeur,
    ou déclaré) ? Son compte est alors choisi pour lui seul (`accounts.choose`)."""
    check = getattr(getattr(worker, "runner", None), "is_critical", None)
    try:
        return bool(check and check(worker.name, worker.agent))
    except Exception:  # noqa: BLE001 - rôles illisibles : le choix ordinaire
        return False


def session_account(worker, items) -> str | None:
    """Le compte de la session en cours de l'agent (0034 §4), ou None.

    None sans session (ouverture : le choix est libre). Session d'avant L30
    (aucun compte noté) : le compte déclaré dont le dossier est celui que le
    harnais prend par défaut, s'il y en a un.

    #7712 : un nom de compte n'a de sens que dans son harnais (« primaire »
    existe aussi chez Codex). Une session ouverte sous un autre harnais ne
    fournit donc aucune origine au harnais demandé : elle vaut « pas de
    session » pour lui. Sans cette borne, l'auditeur revenu de Codex vers
    Claude proposait une bascule depuis « primaire » qui contredisait sa
    dernière bascule effective.
    """
    try:
        if not worker.current_session():
            return None
    except Exception:
        return None
    harness = items[0].harness if items else own_harness(worker)
    if session_harness(worker) != harness:
        return None
    name = _session_account(worker)
    if name:
        return name
    legacy = legacy_profile(items[0].harness, items)
    return legacy.name if legacy in items else None


def legacy_profile(harness: str, items):
    """Le compte d'une session d'avant L30 (aucun compte noté) : elle a été
    ouverte avec le dossier par défaut du harnais. L226b : le compte déclaré
    qui a ce dossier, pour que sa santé, ses jauges et ses plafonds soient lus
    sous son nom ; sinon le profil synthétique « (default) »."""
    default = accounts.Profile(harness=harness, name="(default)")
    for profile in items:
        if profile.home() == default.home():
            return profile
    return default


def log_choice(worker, harness: str, choice) -> None:
    """Chaque choix de compte est journalisé avec sa raison (0034 §5).

    Une ligne au journal de l'exécuteur quand le compte retenu ou la nature
    du choix (retard sur le rythme, continuité, forçage) change pour cet
    agent — pas à chaque sondage : la garde passe ici avant chaque tour et à
    chaque sondage d'un agent en attente, et la raison (« 35 % utilisé
    (rythme 55 %) ») vieillit.
    """
    cle = (choice.profile.name, choice.kept, choice.forced)
    if getattr(worker, "_account_choice_logged", None) == cle:
        return
    worker._account_choice_logged = cle
    _log("[%s] account %s: %s — %s" % (worker.name, harness, choice.profile.name,
                                      choice.why or "only usable account"))


def journal(worker, harness: str, switched: dict) -> bool:
    """Une bascule = une ligne de journal + une entrée dans le fil de l'équipe.

    La ligne `account_switches` est écrite ICI pour la bascule propre à un
    agent critique (`kind` `agent`) : elle ne touche pas le choix partagé
    (L242b), mais le fil seul ne suffisait pas à relire les changements de
    compte (lot #7439). Une bascule partagée, elle, a déjà sa ligne :
    `accounts.choose` l'écrit dans la même transaction que le changement.

    Rend faux si la ligne n'a pas pu être écrite : l'appelant ne laisse alors
    pas la bascule s'appliquer, pour que le prochain tour la rejoue.
    """
    if switched["kind"] == "agent":
        cle = (switched["from"], switched["to"], switched.get('epoch'))
        if getattr(worker, "_agent_switch_logged", None) == cle:
            return True
        db = getattr(worker, "db", None)
        if db is not None:
            try:
                store = storage.of(db).accounts
                if harness == 'claude':
                    applied = store.apply_agent_plan(
                        worker.cfg.host, harness, from_account=switched['from'],
                        to_account=switched['to'], reason=switched['reason'],
                        agent=worker.name, epoch=switched.get('epoch', 0))
                    if not applied:
                        return False  # a newer wave will be selected next turn
                else:
                    store.record_agent_switch(
                        worker.cfg.host, harness,
                        from_account=switched["from"], to_account=switched["to"],
                        reason=switched["reason"], agent=worker.name)
            except db_mod.DbError as exc:
                _log("[%s] account switch not journalized (%s)"
                     % (worker.name, db_mod.explain(exc)))
                return False
        worker._agent_switch_logged = cle
        label = ('persona at the turn boundary' if harness == 'claude' and not is_critical(worker)
                 else 'critical agent only')
        texte = ("Account switch %s for this %s: %s → %s (%s). The "
                 "shared choice and any force stay as they are." % (
                     harness, label, switched["from"], switched["to"], switched["reason"]))
        _log("[%s] %s" % (worker.name, texte))
        worker._fil_note(texte, meta={"action": "compte", "type": "agent",
                                      "harnais": harness, "de": switched["from"],
                                      "vers": switched["to"]})
        return True
    texte = ("Account switch %s: %s → %s (%s). New sessions go to "
             "account %s; a running session keeps its account while it is under "
             "its threshold (0034)." % (harness, switched["from"], switched["to"],
                                    switched["reason"], switched["to"]))
    _log("[%s] %s" % (worker.name, texte))
    worker._fil_note(texte, meta={"action": "compte", "type": switched["kind"],
                                  "harnais": harness, "de": switched["from"],
                                  "vers": switched["to"]})
    return True


def for_turn(worker):
    """Le compte de ce tour : imposé (résumé de bascule), choisi, ou actif.

    None : aucun compte déclaré pour le harnais (comportement d'avant L30).
    `INVALID` : configuration ou état illisible — le tour ne part pas.
    """
    if worker._account_override is not None:
        return worker._account_override
    harness = _harness(worker)
    try:
        items = accounts.profiles(worker.cfg, harness)
    except accounts.AccountError as exc:
        worker._account_error = "invalid account configuration: %s" % exc
        return INVALID
    if not items:
        return None
    if worker._account is not None:
        fresh = accounts.by_name(items, worker._account.name)
        if fresh is not None:
            return fresh
    try:
        return accounts.current(worker.db, worker.cfg.host, harness, items)
    except db_mod.Unavailable:
        raise  # panne de base (L72) : la consigne est remise, pas d'échec de tour
    except db_mod.DbError as exc:
        worker._account_error = "account state unavailable: %s" % db_mod.explain(exc)
        return INVALID


def apply(worker, env: dict, compte) -> bool:
    """Environnement du compte pour ce tour ; faux (tour remis en attente) sinon.

    Appelé à CHAQUE lancement, garde de budget active ou non : les variables
    d'identifiants des comptes non choisis sont retirées, puis le profil choisi
    est validé et appliqué (`accounts.launch_env`). Sans comptes déclarés sur
    l'hôte, rien ne change.
    """
    if compte is INVALID:
        message = getattr(worker, "_account_error", "") or "account unavailable"
        _log("[%s] %s: turn not started" % (worker.name, message))
        worker.fail_turn("account unavailable", message)
        return False
    try:
        declared = accounts.parse(getattr(worker.cfg, "accounts", None) or {})
        if declared:
            accounts.launch_env(env, declared, compte)
    except accounts.AccountError as exc:
        _log("[%s] %s: turn not started" % (worker.name, exc))
        worker.fail_turn("account unusable", str(exc))
        return False
    if not begin_switch(worker, compte):
        from . import account_rotation
        registry.restore_prompt(worker.db, worker.name, worker.runner.runner_id, worker.epoch)
        registry.set_status(worker.db, worker.name, 'queued',
                            status_text=account_rotation.WAVE_PREFIX
                            + 'changed; retry next turn')
        return False
    return True


def begin_switch(worker, compte) -> bool:
    """Commit the newest epoch with the validated turn environment, before setup."""
    pending = getattr(worker, '_pending_claude_switch', None)
    if compte is not None and compte.harness == 'claude' and pending and pending['to'] == compte.name:
        if not journal(worker, 'claude', pending):
            _log('[%s] account wave superseded or not journalized; retry next turn' % worker.name)
            return False
        worker._pending_claude_switch = None
    return True


def mark(worker, events_path: str, compte) -> None:
    """Écrit le marqueur de compte dans le flux, juste avant le tour."""
    ligne = {"type": cost_mod.ACCOUNT_MARKER, "harness": compte.harness,
             "account": compte.name, "ts": time.time(), "agent": worker.name}
    if getattr(worker, "_probe_sessionless", False):
        # #8552 : ce tour de sonde n'a pas tourné dans la session de la
        # persona. Le marqueur attribue bien sa dépense au compte du tour,
        # mais `sessionless` le retire de la lecture du compte de session
        # (`marker_account`) : après un redémarrage, `continuity` doit encore
        # voir l'ancien compte et faire sa rotation avec résumé. Le compte
        # d'origine part avec le marqueur : une rotation du flux ne reprend
        # que le dernier marqueur de compte, et l'origine doit lui survivre.
        ligne["sessionless"] = True
        origine = _session_account(worker)
        if origine:
            ligne["session_account"] = origine
    try:
        with open(events_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ligne, ensure_ascii=False) + "\n")
    except OSError as exc:
        _log("[%s] account marker not written (%s)" % (worker.name, exc))
    if not getattr(worker, "_probe_sessionless", False):
        # #8552 : le tour de sonde a tourné sous le compte du tour, mais sans
        # la session de la persona : le compte de la session reste l'ancien,
        # sinon `continuity` croirait la bascule déjà faite et n'aurait plus
        # de résumé à produire après `VM-PROBE-ACK`.
        worker._compte_session = compte.name


def marker_account(cfg, name: str, harness: str) -> str | None:
    """Le compte du dernier marqueur du flux `events.jsonl` de l'agent (L30).

    #8552 : les marqueurs d'un tour de sonde sans session (`sessionless`)
    sont ignorés comme compte du tour ; celui qu'ils portent
    (`session_account`) est le compte d'origine de la session, durable même
    si une rotation du flux a emporté le marqueur précédent.
    """
    book = cost_mod.CostBook(state_dir=cfg.state_dir, db=None, tools={name: harness})
    return book.account_at(name, sys.maxsize, harness, session_only=True)


def recorded_session_account(cfg, row: dict | None) -> str | None:
    """Le compte d'origine de la session enregistrée d'un agent (L39, 0030) :
    `agent_registry.session_account`, sinon le dernier marqueur du flux
    (sessions antérieures à L39). None : inconnu."""
    row = row or {}
    if row.get("session_account"):
        return str(row["session_account"])
    return marker_account(cfg, row.get("name") or "", row.get("harness") or "")


def _session_account(worker) -> str | None:
    """Le compte sous lequel la session courante a tourné.

    L39 (0030) : d'abord le registre (`session_account`, écrit avec l'id de
    session par l'exécuteur, ou par `ameesh adopt` pour une session qu'il n'a
    pas ouverte) ; sinon le dernier marqueur de session du flux
    (compatibilité), lu une fois puis tenu à jour par `mark` : `pick` passe
    ici à chaque sondage, sans relire le flux. #8552 : un marqueur de tour
    de sonde sans session (`sessionless`) ne donne pas le compte du tour
    comme compte de session ; il porte le compte d'origine
    (`session_account`), que `marker_account` relit.
    """
    enregistre = (worker.agent or {}).get("session_account")
    if enregistre:
        return str(enregistre)
    if not hasattr(worker, "_compte_session"):
        worker._compte_session = marker_account(worker.cfg, worker.name, _harness(worker))
    return worker._compte_session


def session_on(worker, compte) -> bool:
    """La session courante tourne-t-elle sous `compte` (règle de `continuity`) ?
    Vrai sans comptes déclarés (`compte` None) ou sans session."""
    if compte is None or not worker.current_session():
        return True
    if compte.harness != session_harness(worker):
        # #389 r1 : deux comptes de harnais différents peuvent porter le même
        # nom — jamais la même session
        return False
    previous = _session_account(worker)
    if previous is None:
        # session d'avant L30 : ouverte avec le dossier par défaut du harnais
        return accounts.Profile(harness=_harness(worker), name="(default)").home() \
            == compte.home()
    return previous == compte.name


def continuity(worker) -> bool:
    """Session ouverte sous un autre compte : reprise, ou rotation avec résumé.

    Reprise quand le harnais le permet (`accounts.session_portable` : même
    stockage de sessions) ; sinon le résumé est produit sous l'ANCIEN compte,
    la session est oubliée, et le tour suivant repart du résumé sous le
    nouveau — et le fil le dit. Seulement s'il y a du travail : on ne résume
    pas une session pour rien. Faux quand une rotation requise n'a pas eu
    lieu (bail perdu, résumé non gardé sur disque) : le tour n'est pas tenté
    (#389 r2).
    """
    harness = _harness(worker)
    session = worker.current_session()
    if session and session_harness(worker) != harness:
        # L242b (3) : la session a tourné sous un autre harnais (repli d'un
        # agent critique, ou retour au sien) — jamais reprenable : rotation
        # avec résumé sous l'ancien harnais, s'il y a du travail
        if worker.peek():
            return rotate_harness(worker, session_harness(worker), harness, session)
        return True
    try:
        items = accounts.profiles(worker.cfg, harness)
    except accounts.AccountError:
        return True
    if not items:
        return True
    new = for_turn(worker)
    if new is None or new is INVALID:
        return True
    session = worker.current_session()  # même règle que le tour (L26 : oubli par restart)
    if not session:
        return True
    previous = _session_account(worker)
    if previous == new.name:
        return True
    if previous is None:
        # session d'avant L30 : ouverte avec le dossier par défaut du harnais,
        # résolu en son compte déclaré (L226b : santé et jauges sous son nom)
        old = legacy_profile(harness, items)
        if old.home() == new.home():
            return True
    else:
        old = accounts.by_name(items, previous)
    if accounts.session_portable(harness, old, new):
        texte = ("Account switch %s: session %s, opened under account %s, is "
                 "resumed as is under account %s (shared session storage)."
                 % (harness, session, old.name, new.name))
        _log("[%s] %s" % (worker.name, texte))
        worker._fil_note(texte, meta={"action": "compte", "session": session,
                                      "continuite": "reprise"})
        worker._compte_session = new.name
        # L39 : le registre suit (sinon `_session_account` relirait l'ancien
        # compte à chaque sondage)
        try:
            registry.set_session_account(worker.db, worker.name, new.name)
            if worker.agent is not None:
                worker.agent["session_account"] = new.name
        except db_mod.DbError as exc:
            _log("[%s] session account not recorded (%s)" % (worker.name, exc))
        return True
    if not worker.peek():
        return True
    return rotate(worker, harness, old, new, session)


def summary_possible(old, book, items, now: float | None = None, *,
                     sick: dict | None = None, model=None) -> tuple[bool, str]:
    """L'ancien compte peut-il encore porter le tour de résumé d'une rotation ?
    (L39, décision 0030) `(vrai, "")` ou `(faux, raison)`.

    Non s'il est retiré de la configuration, si son profil est inutilisable
    (`accounts.check` : dossier, identifiants, clé) ou si l'une de ses jauges
    est SATURÉE (100 %, fenêtre non remise à zéro) : le fournisseur refuserait
    le tour. Un compte seulement « au seuil » de rythme (garde 0019) reste
    utilisable pour un résumé — c'est la règle de 0027.

    L226b : non plus s'il est en échec d'authentification (`sick`, les lignes
    de `auth_failure.failing`), en overage, ou au-dessus d'un plafond fixe
    (`accounts.fixed_caps` : 50 % d'un primaire, plafond d'overage) — aucun
    appel de modèle sur un compte que le choix exclut hors rythme.
    """
    if old is None:
        return False, "account removed from the configuration"
    problems = accounts.check(old)
    if problems:
        return False, "; ".join(problems)
    if sick and old.name in sick:
        return False, "authentication failing (%s)" % (
            sick[old.name].get("reason") or "?")
    now = time.time() if now is None else now
    try:
        gauges = (accounts.gauges_of(book, old, items, model=model, now=now)
                  if book is not None else [])
    except Exception as exc:
        # L226b : jauges illisibles — pas d'appel de modèle dans le doute
        return False, "%s gauges unreadable (%s)" % (old.harness, exc)
    if accounts.in_overage(gauges, now):
        return False, "%s plan in overage (billed beyond the plan)" % old.harness
    fixed = accounts.fixed_caps(old, gauges)
    for gauge in gauges:
        used = float(gauge.used_at(now) or 0.0)  # échue : 0 % (L71)
        if used >= 1.0:
            return False, "plan %s %s saturated (%.0f %%)" % (
                old.harness, gauge.key, float(gauge.used) * 100)
        for cap, label in fixed:
            if used >= cap:
                return False, "plan %s %s: %.0f %% (%s %.0f %%)" % (
                    old.harness, gauge.key, used * 100, label, cap * 100)
    return True, ""


def paid_cap(worker, harness: str) -> str:
    """La raison qui interdit un tour payé au token sous `harness` (plafonds
    du mesh et de l'agent, `CostBook.over` ; un forfait n'y est pas soumis),
    ou ''. Une part du plafond horaire pour un non-critique (L242b (2)) ;
    état illisible : interdit, dans le doute pas d'appel de modèle."""
    budget_limits = getattr(getattr(worker, "runner", None), "budget_limits", None)
    if budget_limits is None or harness not in cost_mod.paid_harnesses_of():
        return ""
    try:
        limits = budget_limits(worker.db)
        if limits.per_hour <= 0:
            return ""
        book = cost_mod.CostBook(state_dir=worker.cfg.state_dir, db=worker.db,
                                 tools={worker.name: harness}, **limits.book_kwargs())
        part = 1.0 if is_critical(worker) else getattr(
            worker.cfg, "noncritical_hourly_share", 0.75)
        return book.over(worker.name, pace=False, hourly_share=part)
    except db_mod.Unavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - dans le doute, pas de résumé
        return "paid cap unreadable (%s)" % exc


def turn_hold(cfg, db, name: str, row: dict, *, now: float | None = None) -> str:
    """#1021 : la tenue budget/rythme qui empêche le prochain tour de `name`,
    ou '' — lue là où la garde de l'exécuteur la calcule.

    Un lot confié à un agent que son exécuteur ne réveillera pas dort (#885,
    #886, #967, assignés à des agents Codex en pause budget) : l'attribution
    (`work.check_assignee`) doit donc voir la tenue, pas seulement la
    réveillabilité du registre. Deux sources, sans aucune écriture ni journal
    (appelable d'un tour de CLI) :

    * la pause DÉJÀ ANNONCÉE par l'exécuteur (`status` `blocked` et
      `status_text` « budget : … », la règle de `handoff.paused`, ou #3973
      « accounts : … », aucun compte valide sur l'hôte, #3969) : elle vient
      de l'hôte de l'agent, seul à connaître ses comptes — elle vaut donc
      aussi pour un agent d'un autre hôte ;
    * une évaluation FRAÎCHE, quand l'agent est sur CET hôte et que son
      harnais a des comptes déclarés : la pause n'est écrite qu'au sondage
      suivant de son exécuteur (quelques secondes) et une attribution ne doit
      pas passer dans cette fenêtre. Mêmes règles que `Runner.budget_reason` :
      `accounts.choose` en simulation (réserve des non-critiques, L226b ;
      rythme levé si la garde est coupée), puis les plafonds du mesh pour le
      tour payé au token ; un agent critique cède à un harnais de repli qui a
      de la marge (L242b (3)), sauf tenue d'authentification (le repli
      n'existe pas dans l'exécuteur pour celle-ci : `auth_ready` bloque).

    Les comptes d'un autre hôte ne sont pas lisibles ici (leurs journaux sont
    sur son disque) : pour un agent distant, seule la pause annoncée est
    jugée, rafraîchie à chaque sondage de son exécuteur. Sans comptes déclarés,
    de même : c'est la pause annoncée qui tranche.
    """
    from . import budget as budget_mod
    from . import handoff

    if handoff.paused(row):
        return (row.get("status_text") or "")[len(budget_mod.PAUSE_PREFIX):].strip()
    # #3973 : le blocage de configuration de comptes annoncé par l'exécuteur
    # (#3969, aucun compte valide sur l'hôte) tient l'agent comme une pause :
    # pour un agent distant, c'est la seule trace lisible ici
    texte = row.get("status_text") or ""
    if row.get("status") == "blocked" and texte.startswith(accounts.CONFIG_BLOCK_PREFIX):
        return texte[len(accounts.CONFIG_BLOCK_PREFIX):].strip()
    host = getattr(cfg, "host", None) if cfg is not None else None
    if not host or (row.get("host") or "") != host:
        return ""
    harness = row.get("harness") or ""
    try:
        items = accounts.profiles(cfg, harness)
    except accounts.AccountError as exc:
        return "invalid account configuration: %s" % exc
    if not items:
        return ""
    now = time.time() if now is None else float(now)
    limites = budget_mod.current(cfg, db)
    critical = _is_critical(cfg, db, name, row)
    paced = limites.per_hour > 0
    margin = not critical
    environ = _declared_environ(cfg)
    try:
        reason, auth = _own_hold(cfg, db, name, harness, items, limites, now=now,
                                 critical=critical, paced=paced, margin=margin,
                                 environ=environ)
        # L242b (3) : le repli ne lève qu'une tenue BUDGET. Une tenue
        # d'authentification (`choice.auth_blocked`) est conservée par
        # l'exécuteur — `account_turn.choose` retient le compte malade sans
        # raison budget, aucun repli n'est engagé, puis `auth_ready` bloque
        # l'agent : la lever par un repli fictif ferait dormir le lot.
        # Comme `Runner._critical_fallback` : jamais une configuration ni un
        # état de comptes illisibles.
        if reason and not auth and critical \
                and not reason.startswith(("invalid account configuration",
                                            "account state unavailable")) \
                and _fallback_available(cfg, db, name, harness, limites,
                                        now=now, environ=environ):
            return ""
    except db_mod.Unavailable:
        raise
    except db_mod.DbError as exc:
        # état des comptes illisible : le tour ne partirait pas (fail-closed),
        # comme `Runner.budget_ok` (« account state unavailable »)
        return "account state unavailable (%s)" % db_mod.explain(exc)
    return reason


def _declared_environ(cfg) -> dict:
    """L'environnement du processus, complété des clés DÉCLARÉES
    (`api_key_env`) : leur présence dans ce shell n'est pas ce que juge une
    attribution — une variable vide ici est tenue pour déclarée, c'est
    l'exécuteur qui la porte.

    L'exécuteur, sur le même hôte, porte la clé au lancement du tour
    (`accounts.launch_env`) ; un problème d'authentification réel se lit
    `auth_blocked` sur la ligne de l'agent, pas ici. Sans ce complément, un
    `ameesh work assign` lancé d'un shell sans la clé refuserait tout agent
    d'un hôte à comptes `api_key_env` (« missing key variable ») — un faux
    positif du même genre que la tenue qu'on veut voir.
    """
    environ = dict(os.environ)
    try:
        declared = accounts.parse(getattr(cfg, "accounts", None) or {})
    except accounts.AccountError:
        return environ
    for items in declared.values():
        for profile in items:
            if profile.key_env and not environ.get(profile.key_env):
                environ[profile.key_env] = "declared"
    return environ


def _own_hold(cfg, db, name: str, harness: str, items: list, limites, *, now: float,
              critical: bool, paced: bool, margin: bool,
              environ=None) -> tuple[str, bool]:
    """`(raison de tenue sur le harnais de l'agent, tenue d'authentification)`,
    `('', False)` si un tour peut partir.

    Réplique la décision de `Runner.budget_reason` sans exécuteur : le compte
    (ou la pause), puis le plafond payé au token restant — sauf garde de
    rythme coupée (`paced=False`), où l'exécuteur (`Runner.budget_ok`) ne juge
    que les règles absolues de L226b, déjà vues par `accounts.choose`."""
    book = cost_mod.CostBook(state_dir=cfg.state_dir, db=db, tools={name: harness},
                             **limites.book_kwargs())
    choice = accounts.choose(db, cfg.host, harness, items, book, now=now, agent=name,
                             environ=environ, simulate=True, critical=critical,
                             paced=paced, margin=margin, cfg=cfg)
    if choice.profile is None:
        return choice.reason, False
    if choice.auth_blocked:
        return choice.why, True
    if not paced:
        # B1 de la R1 (#1021) : avec `limites.per_hour <= 0` l'exécuteur ne
        # consulte pas `book.over` du tout (ni plafond journalier du mesh, ni
        # plafond propre à l'agent) ; les appliquer ici refuserait un tour que
        # l'exécuteur autorise.
        return "", False
    part = getattr(cfg, "noncritical_hourly_share", 0.75) if margin else 1.0
    return book.over(name, pace=False, hourly_share=part, account_checked=True), False


def _fallback_available(cfg, db, name: str, own: str, limites, *, now: float,
                        environ=None) -> bool:
    """Un harnais de repli peut-il porter le tour ? (L242b (3) : un agent
    critique en pause sur son harnais tourne sous un autre s'il a de la
    marge). La même décision que `fallback`, sans ses effets (ni journal, ni
    `_borrowed`) : ici on ne fait que juger une attribution."""
    for harness in getattr(cfg, "critical_fallback_harnesses", None) or ():
        if harness == own:
            continue
        try:
            adapters.adapter_for(harness)
        except Exception:  # noqa: BLE001 - harnais absent de l'hôte : suivant
            continue
        try:
            items = accounts.profiles(cfg, harness)
        except accounts.AccountError:
            continue
        book = cost_mod.CostBook(state_dir=cfg.state_dir, db=db, tools={name: harness},
                                 **limites.book_kwargs())
        try:
            if items:
                choice = accounts.choose(db, cfg.host, harness, items, book, now=now,
                                         agent=name, environ=environ, simulate=True,
                                         critical=True, cfg=cfg)
                if choice.profile is None or choice.auth_blocked:
                    continue
            elif book.pace_exceeded(harness):
                continue
            if book.over(name, pace=False, account_checked=bool(items)):
                continue
        except db_mod.Unavailable:
            raise
        except Exception:  # noqa: BLE001 - état illisible : harnais suivant
            continue
        return True
    return False


def _is_critical(cfg, db, name: str, row: dict) -> bool:
    """`auditor.is_critical` sans exécuteur (rôles du canon, orchestrateurs
    déclarés). Rôles illisibles : repli critique (#424 r6, fail-closed), comme
    `auditor.is_critical` et `Runner.is_critical`."""
    from . import auditor as auditor_mod
    from . import sous_utilisation

    try:
        canons = auditor_mod.load_all(cfg, strict=False) if cfg is not None else []
        declared = sous_utilisation.declared_orchestrators()
        return auditor_mod.is_critical(cfg, db, name, canons, declared=declared, agent=row)
    except Exception:  # noqa: BLE001 - rôles illisibles : repli critique (#424 r6)
        return True


def rotate_harness(worker, old_harness: str, new_harness: str, session: str, *,
                   summary: bool = True) -> bool:
    """L242b (3) : rotation avec résumé au changement de harnais. Le résumé se
    fait sous l'ANCIEN harnais et le compte de la session (sans compte
    déclaré : son environnement par défaut), seul à pouvoir la reprendre.
    `summary=False` (#11298 r4) : brief déterministe, sans tour de résumé."""
    try:
        items = accounts.profiles(worker.cfg, old_harness)
    except accounts.AccountError:
        items = []
    old = None
    if items:
        previous = _session_account(worker)
        old = accounts.by_name(items, previous) if previous else legacy_profile(
            old_harness, items)
    new = getattr(worker, "_account", None)
    new_label = "%s/%s" % (new_harness, new.name if new is not None else "(default)")
    return rotate(worker, old_harness, old, new, session, new_label=new_label,
                  undeclared=not items, summary=summary)


def rotate(worker, harness: str, old, new, session: str, *, new_label: str | None = None,
           undeclared: bool = False, summary: bool = True) -> bool:
    """Rotation avec résumé de reprise (mécanisme L11) pour une bascule de compte.

    L242b (3) : `new_label` (« codex/secondaire ») dit un changement de
    harnais — `harness` est alors l'ANCIEN, sous lequel se fait le résumé ;
    `undeclared` : l'ancien harnais n'a pas de compte déclaré (le résumé
    tourne sous son environnement par défaut). `summary=False` (#11298 r4) :
    aucun tour de résumé, le brief déterministe (L39) — pour une rotation
    faite après la prise de la consigne du tour, qu'un tour interne
    effacerait ou remettrait en attente."""
    switch = new_label is not None
    nom_ancien = old.name if old is not None else ("(default)" if undeclared else "(removed)")
    nom_nouveau = new_label if switch else new.name
    _log("[%s] %s %s: session %s (account %s) cannot be resumed under %s — "
         "rotation with summary" % (worker.name, "harness switch from" if switch
                                    else "account switch", harness, session, nom_ancien,
                                    nom_nouveau))
    resume = ""
    possible = summary and (
        (old is not None and not accounts.check(old)) or (undeclared and old is None))
    if possible and old is not None:
        # L39 : une jauge saturée de l'ancien compte ferait échouer le résumé ;
        # L226b : ni compte en échec d'authentification, ni plafond fixe
        # dépassé, ni overage — dans le doute, pas d'appel de modèle (brief
        # déterministe)
        try:
            book = cost_mod.CostBook(state_dir=worker.cfg.state_dir, db=None,
                                     tools={worker.name: harness})
            possible, raison = summary_possible(
                old, book, accounts.profiles(worker.cfg, harness),
                sick=auth_failure.failing(worker.db, worker.cfg.host, harness),
                # #1580 (tranche 3) : le seau d'un autre modèle ne bloque pas
                # le résumé de cet agent
                model=session_model(worker, book))
        except Exception as exc:
            possible, raison = False, "state of the old account unreadable (%s)" % exc
        if not possible:
            _log("[%s] no summary under account %s: %s" % (worker.name, nom_ancien, raison))
    if possible:
        # #389 r1 : le résumé est un appel de modèle sous l'ANCIEN harnais —
        # payé au token, il tient dans le plafond du mesh comme un tour
        raison = paid_cap(worker, harness)
        if raison:
            possible = False
            _log("[%s] no summary under %s/%s: %s" % (worker.name, harness, nom_ancien,
                                                      raison))
    if possible and not getattr(getattr(worker, "runner", None), "mediated", False):
        # #4164 (B mty-amh-docs-01) : pas de résumé sur un ancien compte sans
        # crédit chez le fournisseur — brief déterministe
        from . import provider_credits
        try:
            epuise = provider_credits.exhausted(
                worker.db, harness, auth_failure.account_name(old))
        except Exception as exc:  # dans le doute, pas d'appel de modèle
            epuise = {"reason": "credit state unreadable (%s)" % exc}
        if epuise:
            possible = False
            _log("[%s] no summary under %s/%s: %s (%s)" % (
                worker.name, harness, nom_ancien, provider_credits.REASON,
                epuise.get("reason") or "?"))

    if possible:
        # le résumé se fait sous l'ANCIEN compte (et l'ancien harnais), qui
        # seul peut reprendre la session
        worker._account_override = old
        if switch:
            worker._harness_override = harness
        try:
            # #10830 : tour interne de rotation — le plafond d'un tour de
            # reprise ne doit pas l'oublier : le résumé porte sur la session
            # qu'il reprend, jamais sur une session neuve vide.
            if worker.run_turn({"kind": "prompt", "prompt": adapters.SUMMARY_PROMPT,
                                "ids": [], "_maintenance": True}):
                resume = worker.turn_summary()  # L218 : entier, borné
        finally:
            worker._account_override = None
            worker._harness_override = None
    sans_resume = not resume
    note = resume
    if sans_resume:
        note = FALLBACK_RESUME % (session, nom_ancien, nom_nouveau)
        # L39 (0030) : ancien compte inutilisable ou résumé en échec — brief de
        # reprise DÉTERMINISTE (registre, lots, fil, courrier, transcript), sans
        # appel de modèle ; le fil n'en garde que la mention.
        resume = note
        try:
            from . import reprise
            resume = note + "\n\n" + reprise.deterministic_brief(
                worker.cfg, worker.db, registry.get(worker.db, worker.name) or worker.agent,
                session=session, account=old,
                reason="%s %s: %s → %s" % ("harness switch from" if switch
                                           else "account switch", harness, nom_ancien,
                                           nom_nouveau),
                consigne="This turn's instruction follows this brief: resume your work "
                         "from there, and end each turn with a clear status.")
        except Exception as exc:  # un brief manquant ne bloque jamais la rotation
            _log("[%s] deterministic resume brief unavailable (%s)" % (worker.name, exc))
    worker._session_history(session, note)
    # le cadre de reprise dit qui a écrit le bloc : l'agent, ou ameesh (L39) ;
    # gardé sur disque avant l'oubli (#389 r1 : une panne ne le perd pas)
    if not worker._resume_keep(resume, "ameesh" if sans_resume else "agent"):
        _log("[%s] switch rotation cancelled: resume summary not kept on disk" % worker.name)
        return False
    if not registry.clear_session(worker.db, worker.name, worker.runner.runner_id,
                                  worker.epoch):
        worker._resume_drop()
        _log("[%s] switch rotation cancelled: lease lost before clearing" % worker.name)
        return False
    try:
        os.unlink(worker._path("session"))
    except OSError:
        pass
    worker.agent = registry.get(worker.db, worker.name) or worker.agent
    worker.session_turns = 0
    worker.session_tokens = 0.0
    worker._compte_session = None
    if switch:
        worker._fil_note(
            "Harness switch: session %s, opened under %s/%s, cannot be resumed under %s "
            "(L242b: critical agent fallback, or back to its own harness). Rotation with "
            "resume summary (L11)%s; the old id is kept in `session-history.jsonl`.\n\n%s"
            % (session, harness, nom_ancien, nom_nouveau,
               " — summary unavailable, resuming from a deterministic brief (L39)"
               if sans_resume else "", note),
            meta={"action": "harnais", "session": session, "continuite": "rotation"})
        return True
    worker._fil_note(
        "Account switch %s: session %s, opened under account %s, cannot be "
        "resumed under account %s (separate session storage). Rotation with resume "
        "summary (L11)%s; the old id is kept in `session-history.jsonl`.\n\n%s"
        % (harness, session, nom_ancien, new.name,
           " — summary unavailable, resuming from a deterministic brief (L39)"
           if sans_resume else "", note),
        meta={"action": "compte", "session": session, "continuite": "rotation"})
    return True


# --------------------------------------------------------------------------
# attach (session interactive)
# --------------------------------------------------------------------------

def attach_profile(cfg, db, harness: str, *, row: dict | None = None):
    """(ok, compte) pour `ameesh attach` : le compte de la session, vérifié.

    #7644 : l'attache reprend la session de l'agent, donc le compte sous
    lequel elle a tourné (`agent_registry.session_account`), jamais le compte
    actif de l'hôte quand il diffère. La règle est celle de l'exécuteur
    (`reprise.plan`, L39/0034 §4) : le compte de la session reste tant qu'il
    est utilisable ; une session portable peut suivre le compte du prochain
    tour ; sinon l'attache refuse et propose une session neuve avec le résumé
    de reprise (`ameesh resume <agent> --fresh`).

    `row` est la ligne du registre de l'agent (`None` pour `ameesh chat`, qui
    ouvre une session neuve et garde le compte actif).
    """
    try:
        items = accounts.profiles(cfg, harness)
    except accounts.AccountError as exc:
        print("attach: invalid account configuration: %s" % exc, file=sys.stderr)
        return False, None
    if not items:
        return True, None
    try:
        profile, handled = _attach_profile_for_row(cfg, db, harness, items, row)
        if handled and profile is None:
            return False, None
        if not handled:
            profile = accounts.current(db, cfg.host, harness, items)
    except db_mod.DbError as exc:
        print("attach: account state unavailable: %s" % db_mod.explain(exc),
              file=sys.stderr)
        return False, None
    problems = accounts.check(profile)
    if problems:
        print("attach: account %s/%s unusable: %s"
              % (harness, profile.name, "; ".join(problems)), file=sys.stderr)
        _propose_fresh(cfg, db, harness, items, row)
        return False, None
    # #7676 : un compte Claude jamais passé par l'accueil interactif ouvre le
    # choix du thème au premier attach, et le premier message de l'humain part
    # dans ce menu. On refuse en disant le geste (l'accueil se fait une fois,
    # par un humain) plutôt que de lancer une session qui n'est pas la sienne.
    interactive = accounts.interactive_problem(profile)
    if interactive:
        print("attach: account %s/%s not ready for an interactive session: %s"
              % (harness, profile.name, interactive), file=sys.stderr)
        print("attach: %s" % accounts.interactive_init_hint(profile),
              file=sys.stderr)
        return False, None
    return True, profile


def _attach_profile_for_row(cfg, db, harness: str, items, row: dict | None):
    """(profil, traité) pour une attache sur une session existante.

    `traité` faux : pas de session, l'appelant prend le compte actif.
    `traité` vrai et profil None : l'attache est refusée, la raison est dite.
    """
    if not row:
        return None, False
    from . import reprise
    normalized = dict(row)
    normalized["harness"] = normalized.get("harness") or harness
    normalized.setdefault("name", "")
    try:
        plan = reprise.plan(cfg, db, normalized)
    except reprise.RepriseError as exc:
        print("attach: %s" % exc, file=sys.stderr)
        return None, True
    if not plan.get("session"):
        return None, False
    name = normalized["name"] or "<agent>"
    target = accounts.by_name(items, plan.get("next")) if plan.get("next") else None
    old = plan.get("old")
    previous = plan.get("previous")
    if plan.get("keep") and target is not None:
        if (previous == target.name
                or (previous is None and old is not None
                    and old.home() == target.home())
                or accounts.session_portable(harness, old, target)):
            return target, True
        # Session non portable, mais son compte d'origine encore utilisable :
        # l'attache reprend la conversation là où elle vit. La rotation avec
        # résumé reste le travail du runner au tour suivant.
        if old is not None:
            return old, True
        return target, True
    reason = plan.get("why") or "the session cannot be resumed"
    nxt = target.name if target is not None else accounts.current(
        db, cfg.host, harness, items).name
    print("attach: session %s cannot be resumed: %s"
          % (plan.get("session"), reason), file=sys.stderr)
    print("attach: run `ameesh resume %s --fresh` to open a new session on "
          "account %s with a resume summary." % (name, nxt), file=sys.stderr)
    return None, True


def _propose_fresh(cfg, db, harness: str, items, row: dict | None) -> None:
    """Après un compte inutilisable : la suite lisible, jamais un harnais muet."""
    name = ((row or {}).get("name") or "<agent>")
    try:
        nxt = accounts.current(db, cfg.host, harness, items).name
    except db_mod.DbError:
        nxt = "another account"
    print("attach: run `ameesh resume %s --fresh` to open a new session on "
          "account %s with a resume summary." % (name, nxt), file=sys.stderr)


def apply_env_attach(env: dict, profile, cfg=None) -> bool:
    """Même nettoyage et même validation au lancement que pour un tour."""
    try:
        declared = accounts.parse(getattr(cfg, "accounts", None) or {}) if cfg else {}
        if declared:
            accounts.launch_env(env, declared, profile)
        elif profile is not None:
            accounts.apply_env(env, profile)
        return True
    except accounts.AccountError as exc:
        print("attach: %s" % exc, file=sys.stderr)
        return False
