# SPDX-License-Identifier: AGPL-3.0-only
"""Moteur statistique d'estimation : effort, délai et coût en p50/p80.

Module **pur** : il ne lit que les observations qu'on lui donne. Aucun accès
réseau, aucune écriture, aucune horloge lue (l'horodatage du schéma est un
paramètre). Les appelants — la commande `work estimate`, `work add`, le
rapport de biais — rassemblent les lots livrés et les passent ici. Le contrat
du schéma `ameesh-estimate/1` est recopié dans `docs/design/estimation-engine.md`.

Une **observation** est un lot livré, déjà mesuré (une par lot) :

* `project` (ou `app`), `type`, `size` (déclarée : `s`, `m`, `l`), `profile`
  (le couple modèle/effort de #9770 ; `human:<id>` pour un humain ; un profil
  de relecteur reste distinct). Les valeurs absentes ou `?` ne forment pas un
  groupe : le repli saute les niveaux qui en dépendent.
* `effort_minutes` (ou `agent_minutes`) : le temps de travail actif mesuré
  (somme des tours attribués, phase `agent` de `work_item_measures`).
* `delay_minutes` : le délai total, de la demande à la livraison. Les étapes
  sont facultatives, sous `stages` ou en clés plates `<étape>_minutes` :
  `assignment`, `work`, `human`, `review`, `ci`, `delivery` (paquet et
  staging). Elles devraient partitionner le délai ; le moteur les prend
  telles quelles.
* `cost_usd` (ou `usd`) : les coûts de tours attribués au lot.
* `lot` et `delivered_ts` : facultatifs, pour la trace et la fenêtre de
  conservation ; ils n'entrent dans aucun calcul.

Les **groupes** vont du plus fin au plus large, en retirant une dimension à
chaque cran : projet × type × taille × profil, puis projet × type × taille,
projet × type, et enfin la table par type. Un groupe n'est retenu que s'il
porte au moins `min_samples` valeurs **pour la grandeur demandée** : l'effort,
le délai et le coût ont chacun leur effectif et leur chemin de repli, car les
trois ne sont pas mesurés sur les mêmes lots. Les étapes du délai sont lues
dans le groupe retenu pour le délai ; leur effectif propre est rendu.

Les **quantiles** sont ceux de `estimates.quantile` : interpolation linéaire
sur les valeurs triées (`index = (n − 1) × q`). Les minutes sont arrondies à
0,1 et les dollars à 10⁻⁶.

Aucune valeur n'est inventée : une grandeur absente rend `p50`/`p80` nuls et
`insufficient: true` avec le chemin de repli complet, jamais une estimation
tirée d'un groupe vide. Les entrées ne sont pas modifiées.
"""
from __future__ import annotations

import math
from collections.abc import Mapping

#: Le schéma du contrat rendu par :meth:`Model.estimate`.
SCHEMA = "ameesh-estimate/1"

#: Les dimensions d'un groupe, dans l'ordre canonique.
DIMENSIONS = ("project", "type", "size", "profile")

#: Le repli, du groupe le plus fin au plus large (#7034 §4).
LEVELS = (
    ("project", "type", "size", "profile"),
    ("project", "type", "size"),
    ("project", "type"),
    ("type",),
)

#: Les étapes du délai, de la demande à la livraison.
STAGES = ("assignment", "work", "human", "review", "ci", "delivery")

#: Effectif minimal d'un groupe, configurable par appel.
MIN_SAMPLES = 5

#: Valeur d'une dimension ou d'une mesure inconnue.
UNKNOWN = "?"

#: Les tailles déclarées et leurs alias lisibles.
_SIZES = {"s": "s", "small": "s", "m": "m", "medium": "m",
          "l": "l", "large": "l"}

#: Champ d'observation, unité et précision de chaque grandeur.
_METRICS = {
    "effort": {"field": "effort_minutes", "unit": "minutes", "digits": 1},
    "delay": {"field": "delay_minutes", "unit": "minutes", "digits": 1},
    "cost": {"field": "cost_usd", "unit": "USD", "digits": 6},
}


class EstimationError(ValueError):
    """Une observation ou un réglage illisible : rien n'est deviné."""


# --------------------------------------------------------------------------
# lecture des valeurs (pure)
# --------------------------------------------------------------------------

def quantile(values, q, *, digits: int = 3):
    """Quantile par interpolation linéaire, ou None sans valeur.

    `index = (n − 1) × q` entre les deux valeurs voisines ; `q` est borné à
    [0, 1]. C'est la définition de `estimates.quantile`, reprise ici pour que
    le moteur reste pur et ne dépende pas de la couche de stockage.
    """
    data = sorted(float(v) for v in values)
    if not data:
        return None
    q = min(1.0, max(0.0, float(q)))
    pos = (len(data) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    value = data[lo] + (data[hi] - data[lo]) * (pos - lo)
    value = round(value, int(digits))
    return 0.0 if value == 0 else value


def _number(value):
    """Un nombre fini et positif, ou None (booléen, texte illisible, NaN,
    infini et négatif sont des trous, jamais des zéros)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return 0.0 if number == 0 else number


def _text(value):
    """Un texte nettoyé, ou `?` s'il manque."""
    if value is None or isinstance(value, bool):
        return UNKNOWN
    text = str(value).strip()
    return text or UNKNOWN


def _key(value):
    """Une dimension de groupe : nettoyée et en minuscules."""
    return _text(value).lower()


def _size(value):
    """`s`, `m`, `l` (ou small/medium/large), sinon `?`."""
    return _SIZES.get(_text(value).lower(), UNKNOWN)


def _known(value) -> bool:
    """Une dimension utile : ni absente, ni `?`."""
    return value not in (None, "", UNKNOWN)


def _known_profile(value) -> bool:
    """Un profil complet : `modèle/effort`, `human:<id>`.

    `?/?`, `modèle/?`, `?/effort` et `human:?` gardent le trou visible mais ne
    forment pas un groupe : leur mélange ne prouverait rien sur un exécutant.
    """
    if not _known(value):
        return False
    text = str(value)
    if text == "human:" + UNKNOWN or text.endswith("/" + UNKNOWN) \
            or text.startswith(UNKNOWN + "/"):
        return False
    return True


def _field(row: Mapping, *names):
    """Le premier champ présent et non vide de `row`."""
    for name in names:
        value = row.get(name)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _profile(row: Mapping):
    """Le profil déclaré, sinon celui des champs du lot (#9770)."""
    explicit = row.get("profile")
    if explicit is not None and not (isinstance(explicit, str) and not explicit.strip()):
        text = _text(explicit)
    else:
        # Import paresseux : la lecture d'un profil ne charge pas la couche de
        # stockage dans un module qui doit rester pur.
        from .estimates import profile_key
        text = profile_key(row)
    return text if _known_profile(text) else UNKNOWN


def _stage_values(row: Mapping) -> dict:
    """Les étapes présentes : `stages` imbriqué, puis les clés plates.

    Une clé plate `<étape>_minutes` l'emporte quand les deux formes sont là :
    c'est la forme explicite de l'appelant.
    """
    out: dict = {}
    nested = row.get("stages")
    if isinstance(nested, Mapping):
        for stage in STAGES:
            value = _number(nested.get(stage))
            if value is not None:
                out[stage] = value
    for stage in STAGES:
        value = _number(row.get("%s_minutes" % stage))
        if value is not None:
            out[stage] = value
    return out


# --------------------------------------------------------------------------
# observation et cible
# --------------------------------------------------------------------------

def _mapping(row, what: str) -> Mapping:
    if not isinstance(row, Mapping):
        raise EstimationError("%s must be a mapping, got %s"
                              % (what, type(row).__name__))
    return row


def target_key(row) -> dict:
    """La cible normalisée d'une estimation : lot, projet, type, taille,
    profil. Un champ absent vaut `?` (jamais une valeur devinée)."""
    row = _mapping(row, "target")
    out = {"project": _key(_field(row, "project", "app")),
           "type": _key(_field(row, "type")),
           "size": _size(_field(row, "size", "change_size", "declared_size")),
           "profile": _profile(row)}
    lot = _field(row, "lot", "work_item_id", "id")
    if lot is not None:
        out = {"lot": lot, **out}
    return out


def observation(row) -> dict:
    """Un lot livré normalisé. Les mesures absentes restent None ; les étapes
    absentes ne sont pas inventées. L'entrée n'est pas modifiée."""
    row = _mapping(row, "observation")
    out = dict(target_key(row))
    out["effort_minutes"] = _number(_field(row, "effort_minutes",
                                           "agent_minutes"))
    out["delay_minutes"] = _number(_field(row, "delay_minutes"))
    out["cost_usd"] = _number(_field(row, "cost_usd", "usd"))
    out["stages"] = _stage_values(row)
    delivered = _number(_field(row, "delivered_ts"))
    if delivered is not None:
        out["delivered_ts"] = delivered
    return out


# --------------------------------------------------------------------------
# groupes
# --------------------------------------------------------------------------

def _dims(level) -> tuple:
    """Les dimensions d'un niveau : `\"type,profile\"` ou `(\"type\", \"profile\")`."""
    if isinstance(level, str):
        dims = tuple(part.strip() for part in level.split(",") if part.strip())
    else:
        try:
            dims = tuple(level)
        except TypeError:
            raise EstimationError("unreadable group level: %r" % (level,)) from None
    unknown = [dim for dim in dims if dim not in DIMENSIONS]
    if unknown:
        raise EstimationError("unknown group dimension(s): %s (known: %s)"
                              % (", ".join(map(str, unknown)), ", ".join(DIMENSIONS)))
    if len(set(dims)) != len(dims):
        raise EstimationError("duplicate group dimension in %r" % (dims,))
    return dims


def _dim_known(dimension: str, value) -> bool:
    return _known_profile(value) if dimension == "profile" else _known(value)


def _metric_stats(members, metric: str, *, min_samples: int = 0) -> dict:
    spec = _METRICS[metric]
    values = [member[spec["field"]] for member in members
              if member.get(spec["field"]) is not None]
    return {"samples": len(values),
            "p50": quantile(values, 0.5, digits=spec["digits"]),
            "p80": quantile(values, 0.8, digits=spec["digits"]),
            "insufficient": len(values) < int(min_samples)}


def _stage_stats(members, stage: str, *, min_samples: int = 0) -> dict:
    values = [member["stages"][stage] for member in members
              if stage in member.get("stages", {})]
    return {"samples": len(values),
            "p50": quantile(values, 0.5, digits=1),
            "p80": quantile(values, 0.8, digits=1),
            "insufficient": len(values) < int(min_samples)}


class Model:
    """Les lots livrés et leurs groupes, prêts à estimer une cible.

    Le modèle est figé à la construction : il ne relit ni la base ni l'horloge
    et ne modifie pas les observations fournies. Une même instance rend les
    mêmes résultats pour la même cible.
    """

    def __init__(self, observations=(), *, min_samples: int = MIN_SAMPLES):
        if isinstance(min_samples, bool) or not isinstance(min_samples, int) \
                or min_samples < 1:
            raise EstimationError("min_samples must be a positive integer, got %r"
                                  % (min_samples,))
        if observations is None:
            observations = ()
        self.min_samples = min_samples
        self.observations = tuple(observation(row) for row in observations)
        #: cache des groupes : dimensions -> {clé -> membres}
        self._buckets: dict = {}

    def __len__(self) -> int:
        return len(self.observations)

    def _bucket(self, dims) -> dict:
        dims = _dims(dims)
        cached = self._buckets.get(dims)
        if cached is not None:
            return cached
        buckets: dict = {}
        for member in self.observations:
            if any(not _dim_known(dim, member.get(dim)) for dim in dims):
                continue
            key = tuple(member[dim] for dim in dims)
            buckets.setdefault(key, []).append(member)
        self._buckets[dims] = buckets
        return buckets

    def _members(self, target: dict, dims) -> list:
        dims = _dims(dims)
        return self._bucket(dims).get(tuple(target[dim] for dim in dims), [])

    def table(self, level) -> list:
        """Tous les groupes d'un niveau, triés, avec leurs effectifs.

        Utile à la table de référence (#9774) : `level` accepte toute
        combinaison de `DIMENSIONS`, par exemple `(\"type\", \"profile\")`.
        Les observations dont une dimension du niveau vaut `?` sont exclues :
        un groupe inconnu n'est pas un groupe. Aucun effectif minimal n'est
        appliqué ici ; `insufficient` dit si le groupe est sous le seuil.
        """
        dims = _dims(level)
        rows = []
        for key, members in sorted(self._bucket(dims).items()):
            row = dict(zip(dims, key))
            row["level"] = ",".join(dims) or "*"
            row["lots"] = len(members)
            for metric in _METRICS:
                row[metric] = _metric_stats(members, metric,
                                            min_samples=self.min_samples)
            row["stages"] = {stage: _stage_stats(members, stage,
                                                 min_samples=self.min_samples)
                             for stage in STAGES}
            rows.append(row)
        return rows

    def _resolve(self, target: dict, metric: str) -> dict:
        """Le premier groupe du repli qui porte assez de valeurs pour `metric`."""
        spec = _METRICS[metric]
        path = []
        for dims in LEVELS:
            missing = [dim for dim in dims if not _dim_known(dim, target.get(dim))]
            group = {dim: target[dim] for dim in dims if dim not in missing}
            entry = {"level": ",".join(dims), "group": group, "samples": 0,
                     "selected": False}
            if missing:
                entry["reason"] = "unknown_dimension"
                entry["missing"] = missing
                path.append(entry)
                continue
            members = self._members(target, dims)
            stats = _metric_stats(members, metric,
                                  min_samples=self.min_samples)
            entry["samples"] = stats["samples"]
            if not stats["insufficient"]:
                entry["selected"] = True
                entry["reason"] = "selected"
                path.append(entry)
                return {"unit": spec["unit"], "p50": stats["p50"],
                        "p80": stats["p80"], "samples": stats["samples"],
                        "level": entry["level"], "group": group,
                        "insufficient": False, "fallback": path}
            entry["reason"] = "below_min_samples"
            path.append(entry)
        return {"unit": spec["unit"], "p50": None, "p80": None, "samples": 0,
                "level": None, "group": None, "insufficient": True,
                "fallback": path}

    def _stages_in(self, target: dict, delay: dict) -> dict:
        """Les étapes du délai, lues dans le groupe retenu pour le délai."""
        if delay.get("insufficient") or not delay.get("level"):
            return {stage: {"p50": None, "p80": None, "samples": 0,
                            "insufficient": True}
                    for stage in STAGES}
        members = self._members(target, _dims(delay["level"]))
        return {stage: _stage_stats(members, stage,
                                    min_samples=self.min_samples)
                for stage in STAGES}

    def estimate(self, target, *, now=None) -> dict:
        """L'estimation `ameesh-estimate/1` d'une cible.

        `now` n'est écrit que s'il est fourni : sans lui, le résultat ne
        dépend d'aucune horloge. Chaque grandeur porte son groupe, son
        effectif et son chemin de repli ; le délai porte en plus ses étapes,
        lues dans le même groupe que son total.
        """
        wanted = target_key(target)
        out = {"schema": SCHEMA, "target": wanted,
               "min_samples": self.min_samples,
               "observations": len(self.observations)}
        for metric in _METRICS:
            out[metric] = self._resolve(wanted, metric)
        out["delay"]["stages"] = self._stages_in(wanted, out["delay"])
        if now is not None:
            out["generated_ts"] = round(float(now), 3)
        return out


def build(observations=(), *, min_samples: int = MIN_SAMPLES) -> Model:
    """Construit le modèle depuis les lots livrés (une observation par lot)."""
    return Model(observations, min_samples=min_samples)


def estimate(observations, target, *, min_samples: int = MIN_SAMPLES,
             now=None) -> dict:
    """Raccourci : construit le modèle et estime `target` en un appel."""
    return build(observations, min_samples=min_samples).estimate(target, now=now)
