# SPDX-License-Identifier: AGPL-3.0-only
"""Versioned review requirements for train admissions (#1467).

The caller explicitly selects an audited canon commit. The checkout, registry
and lot notes supply no policy. A separate per-project declaration of review
counts is mandatory; the existing risk classification alone is insufficient.
The classified exact diff then floors that count with the same reading as the
merge gate (#3542): a rule that names the path is authoritative, SQL, security
and production paths keep two reviews when no rule names them, and an
attrape-tout `**` never lowers that floor. Importing this module installs no
policy or runner.
"""
from __future__ import annotations

import re

from . import canon, lot_class, mechanics, merge_queue, resolutions, review
from .train import TrainError
from .train_admissions import Requirement
from .train_review import SHA


class EmptyDelta(TrainError):
    """#11528 : le gel d'un lot n'emporte aucun fichier depuis sa cible.

    Un tel lot (geste d'exploitation dont le delta Git est vide, ou contenu
    déjà dans la cible) ne peut jamais entrer dans un paquet. La validation
    est refusée sans livraison : un delta Git vide ne prouve aucun geste
    d'exploitation ; le porteur fournit sa preuve et clôt explicitement hors
    fusion, ou gèle une tête qui porte ses fichiers. Jamais un « cannot
    classify » rejoué à chaque passe, ni une livraison automatique supposée.
    """

    def __init__(self, lot, head, reason=None):
        self.lot = int(lot)
        self.head = str(head or "")
        super().__init__(reason or empty_delta_reason(lot, head))


def empty_delta_reason(lot, head, target="") -> str:
    return ("empty-delta: lot #%s frozen at %s changes no file against the target%s; "
            "validation refused without delivery — an empty Git delta proves no "
            "operation gesture: deliver it with its proof (ameesh work close %s "
            "--delivered --sha <reviewed head>) or freeze the head that carries its "
            "files" % (lot, head, " " + str(target) if target else "", lot))


def refuse_empty_delta(path, base, head, lot, target="") -> None:
    """Lève [`EmptyDelta`] si `base...head` ne change aucun fichier (#11528)."""
    try:
        paths = canon.git_range_paths(path, base, head)
    except canon.GitError as exc:
        raise TrainError("cannot read exact lot content: %s" % exc) from exc
    if not paths:
        raise EmptyDelta(lot, head, empty_delta_reason(lot, head, target))


def _git(path, *args):
    proc = resolutions._run(path, *args)
    if proc.returncode:
        raise TrainError("cannot read versioned review policy or lot history")
    return resolutions._text(proc)


class Versioned:
    """Read ``review_policies.train_reviews.projects.<project>.rules``.

    Each rule has nonempty ``paths`` and ``reviews`` (1 or 2). Every changed
    non-light path needs coverage. Overlapping rules use the largest count;
    positive counts also raise an otherwise light path to sensitive. The
    frozen diff's class floors the count with the merge gate's reading
    (#3542): a rule that names the path makes its count authoritative, while
    a critical SQL/security/production path that no rule names keeps two
    reviews, and `**` never lowers that floor.
    Rules must be qualified by the pilot before selecting their canon commit.
    Unknown projects never borrow another project's policy or a fallback.
    """

    def __init__(self, path, commit, project):
        if not isinstance(commit, str) or not SHA.fullmatch(commit):
            raise TrainError("exact audited canon commit required")
        if not isinstance(project, str) or not project.strip():
            raise TrainError("explicit review policy project required")
        if _git(path, "rev-parse", "--verify", commit + "^{commit}") != commit:
            raise TrainError("review policy must name a commit, not another Git object")
        source = _git(path, "ls-tree", commit, "--", "federation.yaml").split()
        if len(source) != 4 or source[0] not in ("100644", "100755") \
                or source[1] != "blob" or source[3] != "federation.yaml":
            raise TrainError("regular versioned federation.yaml required")
        try:
            document = canon.load_yaml(_git(path, "show", commit + ":federation.yaml"))
            policies = document["review_policies"]
            classes = policies["risk_classes"]["projects"][project]
            counts = policies["train_reviews"]
            if counts["schema"] != "ameesh-train-reviews-policy/1":
                raise TrainError("unknown train review policy schema")
            declaration = counts["projects"][project]
        except (KeyError, TypeError, canon.YamlError) as exc:
            raise TrainError("explicit versioned project classification and review counts required") from exc
        self.policy, problems = review.parse(classes)
        if problems or not isinstance(classes, dict) or "default" not in classes:
            raise TrainError("complete unambiguous risk classification required")
        if not isinstance(declaration, dict) or set(declaration) != {"rules"} \
                or not isinstance(declaration["rules"], list):
            raise TrainError("explicit train review rules required; no implicit default")
        rules = []
        patterns = []
        for rule in declaration["rules"]:
            if (not isinstance(rule, dict)
                    or not {"paths", "reviews"} <= set(rule)
                    or set(rule) - {"paths", "reviews", "paused_family_reviews"}
                    or type(rule["reviews"]) is not int or rule["reviews"] not in (1, 2)
                    or not isinstance(rule["paths"], list) or not rule["paths"]
                    or any(not isinstance(p, str) or not p.strip() for p in rule["paths"])):
                raise TrainError("review rules require paths and an explicit count of 1 or 2")
            # #6990 : clé de repli de la porte, lue par `lot_class` et
            # `mechanics` ; ce lecteur de compte la valide sans l'appliquer
            # (la désignation garde ses deux familles au gel).
            paused = rule.get("paused_family_reviews", 0)
            if type(paused) is not int or paused not in (0, 1) \
                    or paused > rule["reviews"]:
                raise TrainError("paused_family_reviews: 0 or 1 expected, "
                                 "at most reviews")
            try:
                rules.append((tuple(review.compile_glob(p) for p in rule["paths"]), rule["reviews"]))
            except re.error as exc:
                raise TrainError("invalid train review path pattern") from exc
            patterns.append((tuple(rule["paths"]), rule["reviews"]))
        self.rules = tuple(rules)
        self.patterns = tuple(patterns)
        self.commit, self.project = commit, project

    def _named(self, paths):
        """La lecture par chemin du canon (#3542) : les règles qui nomment le
        chemin et le compte d'un attrape-tout `**`."""
        return review.declared_reviews(self.patterns, paths)

    def __call__(self, item, row, base, path):
        head = row["frozen_sha"]
        if item.get("app") != self.project or item.get("id") != row["work_item_id"]:
            raise TrainError("review policy belongs to another lot or project")
        if lot_class.release_reason(item, row["target"]):
            raise TrainError("release lots cannot enter an automatic train")
        if not isinstance(base, str) or not SHA.fullmatch(base) \
                or not isinstance(head, str) or not SHA.fullmatch(head):
            raise TrainError("exact base and frozen head required for review policy")
        if _git(path, "rev-parse", "--is-shallow-repository") != "false":
            raise TrainError("complete Git history required for review policy")
        _git(path, "merge-base", base, head)
        try:
            paths = canon.git_range_paths(path, base, head)
            if not paths:
                raise EmptyDelta(row["work_item_id"], head, empty_delta_reason(
                    row["work_item_id"], head, str(row.get("target") or "")))
            if any(changed != review.normalize_path(changed) or "\ufffd" in changed
                   for changed in paths):
                raise TrainError("Git path cannot be normalized without changing its identity")
            classified = review.classify(self.policy, paths)  # validates every Git path
        except (canon.GitError, review.ReviewError) as exc:
            raise TrainError("cannot classify exact lot content: %s" % exc) from exc
        risk, reviews = self._need(paths)
        named, wide = self._named(paths)
        # The merge gate reads the frozen diff again with the same per-path
        # reading (#3542): a rule that names the path is authoritative,
        # `CRITICAL_SCOPE` only floors unnamed paths, and `**` never lowers
        # that floor. Admission uses the same reading so a lot is never
        # withdrawn after its freeze for a count the gate already knew.
        classified["train_reviews_paths"] = named
        classified["train_reviews_wide"] = wide
        classified["project"] = self.project
        risk = max((risk, classified["class"]), key=review.RANK.__getitem__)
        reviews = max(reviews, merge_queue.required_verdicts(classified))
        requirement = Requirement(row["work_item_id"], base, head, risk, reviews, self.commit,
                                  files=tuple(classified["files"]), project=self.project,
                                  train_reviews_paths=named, train_reviews_wide=wide,
                                  target=str(row.get("target") or ""))
        requirement.check(row, base)
        return requirement

    def _need(self, paths):
        risk, reviews = "light", 0
        for changed in paths:
            cls, _ = self.policy.class_of(changed)
            count = max((n for patterns, n in self.rules
                         if any(pattern.fullmatch(changed) for pattern in patterns)), default=0)
            if cls != "light" and not count:
                raise TrainError("review count unknown for non-light path: %s" % changed)
            if count:
                cls = "sensitive"
            if review.RANK[cls] > review.RANK[risk]:
                risk = cls
            reviews = max(reviews, count)
        return risk, reviews


class Compiled(Versioned):
    """Use #1616's compiled object; never parse a second policy or fall back.

    Git range, project, release and exact-subject checks remain shared with
    the standalone reader. Classification/counts belong to mechanics alone.
    """

    #: #2698 : les schémas que `mechanics.load` accepte, dont /2 (bloc
    #: prevalidation, home#120) ; un littéral /1 refusait tout canon ≥ 946011a3.
    SCHEMAS = (mechanics.SCHEMA, mechanics.SCHEMA_PREVALIDATION)

    def __init__(self, rules):
        if rules.schema not in self.SCHEMAS or not SHA.fullmatch(rules.commit):
            raise TrainError("exact compiled canon mechanics required")
        self.mechanics = rules
        self.commit, self.project = rules.commit, rules.project
        self.policy = rules.review_policy

    def _need(self, paths):
        try:
            need = self.mechanics.reviews_for(paths)
        except (canon.CanonError, review.ReviewError) as exc:
            raise TrainError("cannot classify compiled canon policy: %s" % exc) from exc
        return need.risk, need.reviews

    def _named(self, paths):
        """La lecture par chemin du canon compilé, sans reparser (#3542)."""
        provider = getattr(self.mechanics, "_named", None)
        if callable(provider):
            return provider(paths)
        return review.declared_reviews(
            [(getattr(rule, "paths", ()), getattr(rule, "reviews", 0))
             for rule in getattr(self.mechanics, "rules", ()) or ()], paths)
