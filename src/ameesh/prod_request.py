# SPDX-License-Identifier: AGPL-3.0-only
"""#11406 : la demande de prod quotidienne (canon §17).

À l'heure locale déclarée par `projects.<projet>.prod_request`, la version la
plus récente attestée en staging et en avance sur la branche de prod reçoit sa
demande de go owner : un lot « prod <projet> <version> : go owner » et sa
décision prod-go/1. Ce module ne signe, ne fusionne ni ne déploie rien : le go
reste à l'owner, l'exécution au bureau.

Le cœur (`decide`) est pur : une horloge et des faits lus ailleurs, un plan
en sortie. Un jour se ferme par un seul constat (`EVENT`), demande déposée ou
motif d'absence ; un second passage le même jour ne dépose rien, et un hôte
éteint à l'heure dite rattrape au premier passage (le créneau échu le plus
récent, jamais un créneau supposé).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

#: le constat d'un jour, un par projet et par créneau (`object` = DAY_KEY)
EVENT = "prod_request.day"

#: les motifs d'absence de demande (critère 4 du lot)
NOTHING_NEW = "rien de nouveau"
INCIDENT = "incident de prod en cours"
NEGATIVE = "test négatif sur la version"
REASONS = (NOTHING_NEW, INCIDENT, NEGATIVE)


def day_key(project: str, day: str) -> str:
    return "prod-request:%s:%s" % (project, day)


def slot(setting, now: float) -> tuple[float, str]:
    """Le créneau échu le plus récent : (instant, jour local ISO).

    Avant l'heure du jour, c'est celui de la veille : le rattrapage d'un hôte
    éteint à l'heure dite, jamais une demande avant l'heure."""
    tz = ZoneInfo(setting.timezone)
    hour, minute = (int(part) for part in setting.time.split(":"))
    local = datetime.fromtimestamp(now, tz)
    day = local.date()
    at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    if at.timestamp() > now:
        day = day - timedelta(days=1)
        at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    return at.timestamp(), day.isoformat()


@dataclass(frozen=True)
class Candidate:
    """Une version attestée en staging, en avance sur la branche de prod."""

    version: str
    sha: str
    lot: int | None = None
    key: tuple = ()


@dataclass(frozen=True)
class Facts:
    """Ce que la passe a lu ; rien n'y est supposé."""

    candidates: tuple[Candidate, ...] = ()
    #: demandes prod-go/1 en attente du projet : {"id", "sha", "version"}
    pending: tuple[dict, ...] = ()
    #: incident de prod en cours (texte), sinon None
    incident: str | None = None
    #: test négatif par version : {version: texte}
    negative: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Plan:
    """`off` (aucun réglage), `done` (jour fermé), `skip` (motif), `ask`."""

    action: str
    day: str = ""
    reason: str = ""
    detail: str = ""
    candidate: Candidate | None = None
    supersedes: tuple[int, ...] = ()

    def line(self, project: str) -> str:
        """La ligne du bilan pour ce jour."""
        if self.action == "ask":
            text = "%s %s : demande de prod %s" % (project, self.day,
                                                   self.candidate.version)
            if self.supersedes:
                text += ", remplace %s" % ", ".join("#%d" % i for i in self.supersedes)
            return text
        if self.action == "skip":
            return "%s %s : pas de demande de prod, %s%s" % (
                project, self.day, self.reason, " (%s)" % self.detail if self.detail else "")
        return "%s %s : %s" % (project, self.day, self.action)


def decide(setting, now: float, closed_days, facts: Facts) -> Plan:
    """Le plan du créneau échu ; `closed_days` : les jours déjà constatés."""
    if setting is None:
        return Plan("off")
    _, day = slot(setting, now)
    if day in set(closed_days or ()):
        return Plan("done", day)
    if facts.incident:
        return Plan("skip", day, INCIDENT, facts.incident)
    if not facts.candidates:
        return Plan("skip", day, NOTHING_NEW, "aucune version attestée en avance sur la prod")
    newest = max(facts.candidates, key=lambda c: c.key or (c.version,))
    if newest.version in facts.negative:
        return Plan("skip", day, NEGATIVE, "%s : %s" % (newest.version,
                                                        facts.negative[newest.version]),
                    candidate=newest)
    same = [p for p in facts.pending if p.get("sha") == newest.sha]
    if same:
        return Plan("skip", day, NOTHING_NEW, "demande #%d déjà ouverte pour %s"
                    % (int(same[0]["id"]), newest.version), candidate=newest)
    older = tuple(sorted(int(p["id"]) for p in facts.pending))
    return Plan("ask", day, candidate=newest, supersedes=older)
