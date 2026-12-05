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

**Reprise et abandon** (#9772, #7034 §11) : une ligne peut aussi être un lot
clos sans livraison (`close_reason` : `superseded`, `split` ou `abandoned`).
Le temps et le coût d'un lot remplacé ou découpé sont rattachés à ses
remplaçants livrés (`superseded_by`), à parts égales, en suivant les chaînes :
l'effort et le coût d'un remplaçant incluent ce coût de reprise, et ses
quantiles avec lui. Un lot abandonné sans suite n'entre dans aucun quantile ;
il compte dans le taux d'abandon de son profil.

**Lots similaires** (#7034 §3) : les lots livrés du même projet dont le titre
partage au moins trois mots significatifs ou dont le titre et l'énoncé citent
le même fichier — le calcul des voisins de `work add`
(`intake_neighbors`) — sont rendus avec leurs durées réelles, comme signal et
fondement affiché ; ils ne choisissent pas le groupe.
"""
from __future__ import annotations

import math
from collections.abc import Mapping

from . import intake_neighbors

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

#: Nombre maximal de lots similaires rendus par une estimation.
SIMILAR_MAX = 5

#: Les fins d'un lot clos sans livraison, et leurs alias lisibles.
_OUTCOMES = {"delivered": "delivered", "livré": "delivered", "livre": "delivered",
             "superseded": "superseded", "replaced": "superseded",
             "remplacé": "superseded", "remplace": "superseded",
             "split": "split", "découpé": "split", "decoupe": "split",
             "abandoned": "abandoned", "abandonné": "abandoned",
             "abandonne": "abandoned"}

#: Champ d'observation, unité et précision de chaque grandeur.
_METRICS = {
    "effort": {"field": "effort_minutes", "unit": "minutes", "digits": 1},
    "delay": {"field": "delay_minutes", "unit": "minutes", "digits": 1},
    "cost": {"field": "cost_usd", "unit": "USD", "digits": 6},
}


#: Les grandeurs qui reçoivent le coût de reprise, et leur part propre.
_REWORK_FIELDS = {"effort": "effort_own_minutes", "cost": "cost_own_usd"}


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
    for name in ("title", "body"):
        text = row.get(name)
        if isinstance(text, str) and text.strip():
            out[name] = text
    out["outcome"] = _outcome(row)
    successors = _lot_ids(_field(row, "superseded_by", "replaced_by"))
    if successors:
        out["superseded_by"] = successors
        if out["outcome"] == "delivered":
            out["outcome"] = "superseded"
    return out


def _outcome(row: Mapping) -> str:
    """La fin d'un lot : `delivered` par défaut, sinon `superseded`, `split`
    ou `abandoned` (`close_reason` de `work close`). Une fin illisible est
    refusée : la compter comme livrée fausserait les quantiles."""
    value = _field(row, "close_reason", "outcome")
    if value is None:
        return "delivered"
    outcome = _OUTCOMES.get(_key(value))
    if outcome is None:
        raise EstimationError("unknown lot outcome %r (known: delivered, "
                              "superseded, split, abandoned)" % (value,))
    return outcome


def _lot_ids(value) -> tuple:
    """Les lots remplaçants : un identifiant, une liste ou `\"12, 13\"`."""
    if value is None or isinstance(value, bool):
        return ()
    if isinstance(value, str):
        items = [part for part in value.replace(",", " ").replace("#", " ").split()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        items = [value]
    out = []
    for item in items:
        if isinstance(item, bool):
            raise EstimationError("unreadable lot id %r" % (item,))
        try:
            ident = int(str(item).strip().lstrip("#"))
        except ValueError:
            raise EstimationError("unreadable lot id %r" % (item,)) from None
        if ident not in out:
            out.append(ident)
    return tuple(sorted(out))


def _lot_id(value):
    """Un identifiant de lot entier, ou None (le lien reste impossible)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip().lstrip("#"))
    except ValueError:
        return None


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


def _rounded(value, digits: int):
    if value is None:
        return None
    value = round(float(value), int(digits))
    return 0.0 if value == 0 else value


def _pending(origin, amounts: dict, share: float, reason: str,
             successor=None) -> dict:
    """Une part de reprise sans remplaçant livré : rendue, jamais perdue."""
    out = {"lot": origin, "reason": reason, "share": round(share, 6),
           "effort_minutes": _rounded(None if amounts["effort_minutes"] is None
                                      else amounts["effort_minutes"] * share, 1),
           "cost_usd": _rounded(None if amounts["cost_usd"] is None
                                else amounts["cost_usd"] * share, 6)}
    if successor is not None:
        out["successor"] = successor
    return out


def _rework_view(members, metric: str) -> dict:
    """La part de reprise d'un groupe retenu : combien de lots en portent, et
    les quantiles sans elle, pour que son effet sur p50/p80 reste lisible."""
    spec = _METRICS[metric]
    field, own = spec["field"], _REWORK_FIELDS[metric]
    values = []
    lots = 0
    for member in members:
        if member.get(field) is None:
            continue
        if member.get("rework"):
            lots += 1
        values.append(member.get(own, member[field])
                      if "rework" in member else member[field])
    return {"lots": lots,
            "p50_without": quantile(values, 0.5, digits=spec["digits"]),
            "p80_without": quantile(values, 0.8, digits=spec["digits"])}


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
        rows = [observation(row) for row in observations]
        #: les lots livrés : eux seuls portent des quantiles
        self.observations = tuple(row for row in rows
                                  if row["outcome"] == "delivered")
        #: les lots clos sans livraison : remplacés, découpés, abandonnés
        self.ended = tuple(row for row in rows if row["outcome"] != "delivered")
        #: les parts de reprise sans remplaçant livré connu
        self.rework_pending: list = []
        self._carry_rework(rows)
        #: cache des groupes : dimensions -> {clé -> membres}
        self._buckets: dict = {}
        #: cache du texte des lots livrés : index -> (mots, chemins)
        self._texts: dict = {}

    # ------------------------------------------------------------------
    # reprise (#7034 §11)
    # ------------------------------------------------------------------

    def _carry_rework(self, rows) -> None:
        """Rattache l'effort et le coût des lots remplacés ou découpés à leurs
        remplaçants livrés, à parts égales, en suivant les chaînes.

        Un remplaçant lui-même remplacé transmet la part reçue à ses propres
        remplaçants ; un cycle, un remplaçant absent des lignes fournies ou
        abandonné sans suite laissent la part en attente (`rework_pending`),
        jamais perdue en silence. Le temps propre du remplaçant reste lisible
        (`effort_own_minutes`, `cost_own_usd`) ; un trou propre reste un trou.
        """
        index: dict = {}
        for row in rows:
            ident = _lot_id(row.get("lot"))
            if ident is not None and ident not in index:
                index[ident] = row
        carried: dict = {}
        for row in rows:
            if row["outcome"] == "delivered":
                continue
            successors = row.get("superseded_by") or ()
            if not successors and row["outcome"] == "abandoned":
                continue
            amounts = {"effort_minutes": row.get("effort_minutes"),
                       "cost_usd": row.get("cost_usd")}
            origin = _lot_id(row.get("lot"))
            seen = {origin} if origin is not None else set()
            self._attach(index, carried, origin, amounts, successors, 1.0, seen)
        for member in self.observations:
            share = carried.get(id(member))
            if share is None:
                continue
            member["rework"] = {
                "lots": sorted(share["lots"]),
                "effort_minutes": _rounded(share["effort_minutes"], 1),
                "cost_usd": _rounded(share["cost_usd"], 6)}
            member["effort_own_minutes"] = member["effort_minutes"]
            member["cost_own_usd"] = member["cost_usd"]
            for field in ("effort_minutes", "cost_usd"):
                if member[field] is not None and share[field] is not None:
                    member[field] = member[field] + share[field]

    def _attach(self, index, carried, origin, amounts, successors, share,
                seen) -> None:
        if not successors:
            self.rework_pending.append(_pending(origin, amounts, share,
                                                "no_successor"))
            return
        part = share / len(successors)
        for ident in successors:
            successor = index.get(ident)
            if successor is None or ident in seen:
                self.rework_pending.append(_pending(
                    origin, amounts, part,
                    "cycle" if ident in seen else "unknown_successor", ident))
                continue
            if successor["outcome"] == "delivered":
                slot = carried.setdefault(id(successor), {
                    "lots": set(), "effort_minutes": None, "cost_usd": None})
                if origin is not None:
                    slot["lots"].add(origin)
                for field, value in amounts.items():
                    if value is not None:
                        slot[field] = (slot[field] or 0.0) + value * part
                continue
            nxt = successor.get("superseded_by") or ()
            if not nxt:
                self.rework_pending.append(_pending(
                    origin, amounts, part, "abandoned_successor", ident))
                continue
            self._attach(index, carried, origin, amounts, nxt, part,
                         seen | {ident})

    # ------------------------------------------------------------------
    # abandon (#7034 §11)
    # ------------------------------------------------------------------

    def abandonment(self, profile=None):
        """Le taux d'abandon d'un profil, ou de tous les profils (liste triée).

        `lots` compte les lots finis du profil (livrés, remplacés, découpés,
        abandonnés) ; `abandoned` ceux abandonnés sans suite. Un remplacé ou
        un découpé n'est pas un abandon : son coût est déjà dans ses
        remplaçants. Un profil inconnu ne forme pas de taux.
        """
        counts: dict = {}
        for row in self.observations + self.ended:
            key = row.get("profile")
            if not _known_profile(key):
                continue
            slot = counts.setdefault(key, [0, 0])
            slot[0] += 1
            if row["outcome"] == "abandoned" and not row.get("superseded_by"):
                slot[1] += 1

        def entry(key):
            lots, abandoned = counts.get(key, (0, 0))
            return {"profile": key, "lots": lots, "abandoned": abandoned,
                    "rate": round(abandoned / lots, 4) if lots else None,
                    "insufficient": lots < self.min_samples}

        if profile is None:
            return [entry(key) for key in sorted(counts)]
        return entry(profile)

    # ------------------------------------------------------------------
    # lots similaires (#7034 §3)
    # ------------------------------------------------------------------

    def _text_of(self, position: int, member: dict) -> tuple:
        cached = self._texts.get(position)
        if cached is None:
            title = member.get("title") or ""
            full = " ".join((title, member.get("body") or ""))
            cached = (intake_neighbors.significant_words(full),
                      intake_neighbors.cited_paths(full))
            self._texts[position] = cached
        return cached

    def similar(self, target, *, limit: int = SIMILAR_MAX) -> dict:
        """Les lots livrés proches de `target` par le texte, avec leurs durées.

        Le critère est celui des voisins de `work add` : au moins trois mots
        significatifs communs dans le titre, ou un même fichier cité dans le
        titre ou l'énoncé ; le projet doit être le même quand la cible le
        connaît. Tri : fichier et titre, puis fichier, puis titre ; ensuite le
        plus de mots communs (titre et énoncé), puis le lot le plus récent.
        Les quantiles portent sur tous les lots retenus, la liste sur les
        `limit` premiers. Signal affiché : le groupe reste celui du repli.
        """
        row = _mapping(target, "target")
        wanted = target_key(row)
        title = row.get("title") if isinstance(row.get("title"), str) else ""
        body = row.get("body") if isinstance(row.get("body"), str) else ""
        mine_full = " ".join((title, body))
        mine_words = intake_neighbors.significant_words(mine_full)
        mine_paths = intake_neighbors.cited_paths(mine_full)
        own = _lot_id(wanted.get("lot"))
        project = wanted["project"] if _known(wanted["project"]) else None
        found = []
        if title.strip() or body.strip():
            for position, member in enumerate(self.observations):
                if project is not None and member["project"] != project:
                    continue
                ident = _lot_id(member.get("lot"))
                if own is not None and ident == own:
                    continue
                words = intake_neighbors._title_match(title,
                                                      member.get("title") or "")
                theirs_words, theirs_paths = self._text_of(position, member)
                path = intake_neighbors._path_match(mine_paths, theirs_paths)
                if not words and not path:
                    continue
                motifs = []
                if path:
                    motifs.append("même fichier %s"
                                  % (path.get("display") or path["path"]))
                if words:
                    motifs.append("titre proche (%s)" % ", ".join(words))
                common = len(mine_words & theirs_words)
                rank = 0 if (path and words) else (1 if path else 2)
                found.append(((rank, -common, -(ident if ident is not None else -1)),
                              member, motifs, common))
        found.sort(key=lambda item: item[0])
        members = [item[1] for item in found]
        lots = []
        for _key_, member, motifs, common in found[:max(0, int(limit))]:
            entry = {"lot": member.get("lot"), "title": member.get("title") or "",
                     "motifs": motifs, "common_words": common,
                     "effort_minutes": member["effort_minutes"],
                     "delay_minutes": member["delay_minutes"],
                     "cost_usd": member["cost_usd"]}
            if member.get("rework"):
                entry["rework"] = dict(member["rework"])
            lots.append(entry)
        out = {"matches": len(members), "lots": lots}
        for metric in _METRICS:
            stats = _metric_stats(members, metric, min_samples=self.min_samples)
            out[metric] = stats
        return out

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

    def _members(self, target: dict, dims, window=None) -> list:
        dims = _dims(dims)
        members = self._bucket(dims).get(tuple(target[dim] for dim in dims), [])
        return members if window is None else _within(members, window)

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

    def _resolve(self, target: dict, metric: str, window=None) -> dict:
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
            members = self._members(target, dims, window)
            stats = _metric_stats(members, metric,
                                  min_samples=self.min_samples)
            entry["samples"] = stats["samples"]
            if not stats["insufficient"]:
                entry["selected"] = True
                entry["reason"] = "selected"
                path.append(entry)
                out = {"unit": spec["unit"], "p50": stats["p50"],
                       "p80": stats["p80"], "samples": stats["samples"],
                       "level": entry["level"], "group": group,
                       "insufficient": False, "fallback": path}
                if metric in _REWORK_FIELDS:
                    out["rework"] = _rework_view(members, metric)
                return out
            entry["reason"] = "below_min_samples"
            path.append(entry)
        out = {"unit": spec["unit"], "p50": None, "p80": None, "samples": 0,
               "level": None, "group": None, "insufficient": True,
               "fallback": path}
        if metric in _REWORK_FIELDS:
            out["rework"] = _rework_view((), metric)
        return out

    def _stages_in(self, target: dict, delay: dict, window=None) -> dict:
        """Les étapes du délai, lues dans le groupe retenu pour le délai."""
        if delay.get("insufficient") or not delay.get("level"):
            return {stage: {"p50": None, "p80": None, "samples": 0,
                            "insufficient": True}
                    for stage in STAGES}
        members = self._members(target, _dims(delay["level"]), window)
        return {stage: _stage_stats(members, stage,
                                    min_samples=self.min_samples)
                for stage in STAGES}

    def estimate(self, target, *, now=None, delivered_since=None,
                 delivered_before=None) -> dict:
        """L'estimation `ameesh-estimate/1` d'une cible.

        `now` n'est écrit que s'il est fourni : sans lui, le résultat ne
        dépend d'aucune horloge. Chaque grandeur porte son groupe, son
        effectif et son chemin de repli ; le délai porte en plus ses étapes,
        lues dans le même groupe que son total.

        `delivered_since`/`delivered_before` (#9776, le rejeu à l'aveugle) :
        les groupes et les étapes ne retiennent que les lots livrés dans
        `[since, before[` ; un lot sans `delivered_ts` en sort. Un seul modèle
        rejoue ainsi chaque lot comme l'aurait estimé le moteur à sa création,
        sans le reconstruire. Les lots similaires, le taux d'abandon et la
        reprise ne sont pas bornés : ils ne fixent aucun quantile.
        """
        window = None
        if delivered_since is not None or delivered_before is not None:
            window = (None if delivered_since is None else float(delivered_since),
                      None if delivered_before is None else float(delivered_before))
        wanted = target_key(target)
        out = {"schema": SCHEMA, "target": wanted,
               "min_samples": self.min_samples,
               "observations": len(self.observations)}
        for metric in _METRICS:
            out[metric] = self._resolve(wanted, metric, window)
        out["delay"]["stages"] = self._stages_in(wanted, out["delay"], window)
        out["abandonment"] = self.abandonment(wanted["profile"])
        out["rework_pending"] = len(self.rework_pending)
        out["similar"] = self.similar(target)
        if now is not None:
            out["generated_ts"] = round(float(now), 3)
        return out


def _within(members, window) -> list:
    """Les membres livrés dans `[since, before[` (bornes None : ouvertes)."""
    since, before = window
    return [member for member in members
            if member.get("delivered_ts") is not None
            and (since is None or member["delivered_ts"] >= since)
            and (before is None or member["delivered_ts"] < before)]


def build(observations=(), *, min_samples: int = MIN_SAMPLES) -> Model:
    """Construit le modèle depuis les lots livrés (une observation par lot)."""
    return Model(observations, min_samples=min_samples)


def estimate(observations, target, *, min_samples: int = MIN_SAMPLES,
             now=None) -> dict:
    """Raccourci : construit le modèle et estime `target` en un appel."""
    return build(observations, min_samples=min_samples).estimate(target, now=now)
