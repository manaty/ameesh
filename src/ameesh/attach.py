# SPDX-License-Identifier: AGPL-3.0-only
"""Bounded native access to an agent session (L82, decision 0035)."""
from __future__ import annotations

import math
import time

from . import mail, stagnation

DEFAULT_MAX = 2 * 3600.0
NOTICE = 60.0
INPUT_DELAY = 10 * 60.0
INPUT_CHECK = 30.0
HANDOFF_TIMEOUT = 60.0
#: #7291 : délai laissé au harnais pour sortir sur SIGTERM avant SIGKILL.
IDLE_STOP_GRACE = 10.0
#: #7644 : un harnais interactif qui échoue avant ce délai n'a pas ouvert la
#: session (conversation absente du dossier du compte, compte ou dossier
#: invalide) : l'attache dit où elle a cherché et quoi faire, au lieu de
#: laisser l'utilisateur devant le seul message du harnais.
EARLY_FAILURE_S = 10.0


def duration(value: str) -> float:
    seconds = stagnation.parse_duration(value)
    if not math.isfinite(seconds):
        raise ValueError("attach duration must be finite and positive")
    return seconds


class Deadline:
    """Monotonic limit, independent from lease renewal and wall-clock jumps."""
    def __init__(self, seconds: float):
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("attach duration must be finite and positive")
        self.end = time.monotonic() + seconds
        self.notice_at = self.end - min(NOTICE, seconds / 2)
        self.noticed = False

    def notice(self) -> float | None:
        now = time.monotonic()
        if not self.noticed and now >= self.notice_at:
            self.noticed = True
            return max(0.0, self.end - now)
        return None

    def expired(self) -> bool:
        return time.monotonic() >= self.end


def early_failure_lines(cfg, name: str, agent: dict | None, account,
                        elapsed: float, code: int) -> list[str]:
    """Les lignes d'une attache dont le harnais a échoué au démarrage (#7644).

    Le compte et le dossier de sessions cherchés sont nommés, jamais un
    secret : l'échec typique est « No conversation found » parce que la
    session vit dans le dossier d'un autre compte.
    """
    from . import accounts as accounts_mod, reprise
    harness = (agent or {}).get("harness") or "harness"
    session = (agent or {}).get("session_id") or ""
    if account is None:
        account = accounts_mod.Profile(harness=harness, name="(default)")
    folder = account.session_store()
    lines = ["attach: the %s session ended after %.1f s (code %s) before any exchange."
             % (harness, elapsed, code)]
    if session:
        try:
            found = reprise.find_session(harness, account.home(), session)
        except OSError:  # la recherche ne doit pas masquer le diagnostic
            found = None
        lines.append("attach: session %s was %s under account %s (folder %s)."
                     % (session, "found" if found else "not found",
                        account.name, folder))
    else:
        lines.append("attach: no recorded session; the new session would open under "
                     "account %s (folder %s)." % (account.name, folder))
    lines.append("attach: check `ameesh resume %s` (account continuity) or "
                 "`ameesh resume %s --fresh` (new session, resume summary)."
                 % (name, name))
    return lines


def waiting_since(db, name: str, row: dict, prompt_since: float | None) -> float | None:
    """Oldest queued input, including pending instructions. Never consumed.

    L77 chat inputs use the mailbox too, so the same check covers them.
    """
    times = [float(m["created_ts"]) for m in mail.unread_active(db, name, limit=1)]
    if row.get("pending_prompt") and prompt_since is not None:
        times.append(prompt_since)
    return min(times) if times else None


def duration_text(seconds: float) -> str:
    """Durée lisible et bornée pour le journal et la notification (#7291)."""
    try:
        seconds = max(0.0, float(seconds))
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds < 90.0:
        return "%d s" % int(round(seconds))
    minutes = int(round(seconds / 60.0))
    if minutes < 90:
        return "%d min" % minutes
    hours, minutes = divmod(minutes, 60)
    return "%d h %02d" % (hours, minutes)


def critical_idle_threshold(cfg) -> float:
    """#7291 : seuil configuré, ou le défaut sûr de 20 min.

    Une valeur absente, illisible, négative ou non finie retombe sur le
    défaut (le mécanisme reste actif) ; `0` est un choix explicite et le
    désactive.
    """
    try:
        threshold = float(getattr(cfg, "attach_critical_idle_s", 20 * 60.0))
    except (TypeError, ValueError):
        return 20 * 60.0
    if not math.isfinite(threshold) or threshold < 0:
        return 20 * 60.0
    return threshold


def is_critical(cfg, db, name: str, agent: dict | None = None) -> bool:
    """L242c : la détermination existante, sans exécuteur (#7291).

    Même règle que `Runner.is_critical` et `auditor.is_critical` : déclaration
    explicite (`critical_agents`, `AMEESH_CRITICAL_AGENTS`,
    `AMEESH_ALERT_ORCHESTRATORS`), sinon rôle critique de la fiche du canon
    propriétaire ; canon illisible : dernier verdict lu, sinon critique
    (fail-closed) ; canon configuré sur aucun canon de l'hôte : non critique.
    Un échec inattendu reste du côté sûr : critique, jamais « non » par accident.
    """
    try:
        from . import auditor as auditor_mod, canon as canon_mod
        from . import sous_utilisation as su
        canons = canon_mod.load_configured(cfg) if canon_mod.configured(cfg) else []
        return auditor_mod.is_critical(
            cfg, db, name, canons,
            declared=su.declared_orchestrators(), agent=agent)
    except Exception:  # noqa: BLE001 — rôles illisibles : repli critique (#424 r6)
        return True


def idle_return_due(now: float, waiting_since: float | None,
                    last_human: float | None, threshold: float, *,
                    turn_open: bool = False) -> bool:
    """#7291 : un attach critique doit-il rendre le bail ?

    Vrai quand les entrées attendent depuis au moins `threshold` ET qu'aucune
    activité humaine n'a eu lieu dans ce même intervalle. `last_human` None
    signifie « activité non observable » : on ne coupe jamais sur une
    supposition. `turn_open` (prompt humain sans `Stop`) interdit la coupe :
    le harnais travaille encore pour l'humain. `threshold` nul désactive le
    retour.
    """
    try:
        threshold = float(threshold)
        now = float(now)
    except (TypeError, ValueError):
        return False
    if (threshold <= 0 or waiting_since is None or last_human is None
            or turn_open):
        return False
    try:
        waited = now - float(waiting_since)
        idle = now - float(last_human)
    except (TypeError, ValueError):
        return False
    return waited >= threshold and idle >= threshold
