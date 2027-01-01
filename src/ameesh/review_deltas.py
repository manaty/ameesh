# SPDX-License-Identifier: AGPL-3.0-only
"""#7745 — l'indépendance des avis se lit par delta d'auteur.

Le canon §2 n'exige pas que les deux familles soient distinctes de la famille de
**tout** auteur de la tête : chaque commit, ou chaque delta contigu d'un même
auteur, reçoit le nombre d'avis requis de familles distinctes de la sienne,
portant sur une tête qui le contient. Une tête qui mêle deux familles d'auteurs
reste donc validable avec trois familles : chaque delta est relu par les deux
autres, et une même famille peut relire les deltas qu'elle n'a pas écrits.

Ce module porte la règle unique lue par le gel (`freeze_families.assess`), la
désignation (`review_designation.select`) et la porte de fusion
(`merge_queue.review_gate`). Il ne lit ni base ni dépôt : les familles par
commit viennent de `review_authors.reading` (`commit_families_out`), les
familles « globales » sont celles qu'aucun commit de la tête ne porte : un
auteur reporté d'un gel antérieur dont le contenu subsiste (#2924). #10671 :
chaque famille reportée reste ajoutée à **tous** les deltas de commit (son
contenu survit dans ces commits ; l'en retirer laverait sa provenance, contrat
#2924 maintenu) et forme **aussi** son propre delta d'auteur, qui garde son
besoin de `required` avis hors de sa famille. #10006 : le doute #7324 sur la
famille du gel est porté par les seuls commits de repli, dans leur delta.
#9758 : la famille **historique de la référence** ne s'attache pas au commit
courant qui porte sa propre famille (avis cx2).

#10062 : un delta qui mêle plusieurs familles d'auteurs ne peut pas recevoir
deux avis de deux familles distinctes quand la politique n'en laisse qu'une
éligible. Son besoin est borné par les familles **déclarées par la politique**
moins celles de ses auteurs, sans jamais descendre sous un avis
(`needed_verdicts`) ; un delta à une seule famille d'auteur garde le besoin de
la politique. #10671 : quand c'est la famille reportée (#2924), ajoutée au
delta de commit, qui laisse moins de `required` familles éligibles, la porte
échoue **fermé** avec la raison explicite `IMPOSSIBLE_PROVENANCE` au lieu de
réduire le besoin à un avis : le pilote tranche (réécriture réelle ou
décision). La même fonction nourrit la porte de fusion, le train, la
désignation et le gel, qui ne divergent plus sur ce cas (#6625).
#11677 : la réduction #10062 ne s'applique plus en silence. Tout delta mixte
dont la politique laisse moins de `required` familles éligibles
(`short_families`) échoue **fermé** comme #10671, avec la raison explicite
`SHORT_FAMILIES` (#11666 : auteur claude + deepseek, seule codex éligible,
validé sur un avis à « required 2 ») ; la borne #10062 ne vaut que levée par
la sortie tracée sur cette tête (`lifted`, `review_provenance_exit`).

Aucun nombre n'est en dur : `required` est le compte lu dans la politique
compilée, les familles sont celles qu'elle déclare.
"""
from __future__ import annotations

from itertools import combinations
from typing import Iterable

#: une famille de relecture au plus par delta quand les familles doivent être
#: distinctes ; `select` ne désigne de toute façon qu'un agent par famille.
DISTINCT = True

#: #10671 : raison explicite quand une famille reportée (#2924), ajoutée aux
#: deltas de commit, y laisse moins de `required` familles distinctes
#: éligibles. La porte échoue fermé au lieu de réduire le besoin (#10062).
IMPOSSIBLE_PROVENANCE = "deux familles impossibles : provenance #2924"

#: #11677 : raison explicite quand les auteurs d'un delta occupent assez de
#: familles de la politique pour qu'il en reste moins de `required` éligibles.
#: La porte échoue fermé au lieu de valider sur un avis (#11666).
SHORT_FAMILIES = ("deux familles impossibles : auteurs de plusieurs familles, "
                  "trop peu de familles éligibles (#11677)")


def _family(value) -> str:
    return str(value or "").strip().lower()


def _families(values: Iterable) -> frozenset:
    return frozenset(family for family in (_family(value) for value in values or ())
                     if family)


def delta_families(commits: Iterable, by_commit, global_families: Iterable = ()):
    """Les familles d'auteur de chaque delta gelé, dans l'ordre de la tête.

    `by_commit` est la lecture de `review_authors.reading` :
    `{sha: {famille, ...}}`. Une famille **globale** (un auteur de gel
    antérieur dont le contenu survit sous une autre écriture, #2924) reste
    ajoutée à chaque delta de commit : son contenu survit dans ces commits et
    on ne lave pas sa provenance en découpant la tête. #10671 : elle forme
    **aussi** son propre delta d'auteur, à la suite des deltas des commits, et
    garde ainsi son besoin de `required` avis hors de sa famille. #10006 : la
    famille du gel d'un commit réattribué (#7324) est déjà portée par ses
    commits de repli dans `by_commit`, donc par leur delta seul.

    Rend `None` quand un commit de la tête n'a pas de lecture : l'appelant
    échoue fermé, il ne suppose jamais une famille (canon §2). Un commit sans
    famille prouvée — un humain, une adaptation de tests seule — rend un
    ensemble vide : aucun relecteur n'est exclu par la famille pour ce delta.
    """
    glob = _families(global_families)
    out = []
    for raw in commits or ():
        sha = str(raw or "").strip()
        if not sha:
            continue
        proven = (by_commit or {}).get(sha)
        if proven is None:
            return None
        out.append(_families(proven) | glob)
    # #10671 : la famille reportée demeure exclue de tous les deltas de commit
    # (elle est unie ci-dessus) et forme en plus son propre delta d'auteur.
    for family in sorted(glob):
        out.append(frozenset({family}))
    return out


def with_carried(deltas: Iterable, global_families: Iterable = ()) -> list:
    """#10676 (N2 #10671) : les deltas avec la provenance reportée appliquée.

    Idempotent : des deltas déjà rendus par `delta_families` (chaque delta de
    commit contient les familles reportées, suivi d'un delta propre par
    famille reportée, dans l'ordre) sont rendus tels quels. Sinon, chaque
    delta reçu est un delta de commit : la famille reportée y est unie
    (contrat #2924, son contenu y survit) et forme son propre delta à la
    suite, exactement comme `delta_families`.
    """
    out = [_families(delta) for delta in deltas or ()]
    glob = sorted(_families(global_families))
    if not glob:
        return out
    tail = [frozenset({family}) for family in glob]
    head = out[:-len(tail)] if len(out) > len(tail) else []
    if out[-len(tail):] == tail and head and all(set(glob) <= delta for delta in head):
        return out
    carried = frozenset(glob)
    return [delta | carried for delta in out] + tail


def eligible_families(delta, reviewer_families: Iterable, *, distinct: bool = DISTINCT):
    """Les familles de relecteurs qui peuvent relire ce delta.

    La famille de l'auteur du delta est exclue ; les autres sont éligibles, y
    compris la famille d'un auteur d'un **autre** delta. Sans `distinct`, deux
    avis de la même famille comptent (la politique compilée l'a permis), sinon
    une famille ne fournit qu'un avis.
    """
    families = [_family(value) for value in reviewer_families or ()]
    families = [family for family in families if family and family not in delta]
    if distinct:
        return sorted(set(families))
    return families


def provenance_impossible(delta: Iterable, policy_families: Iterable,
                          required: int, *, distinct: bool = DISTINCT,
                          carried_families: Iterable = ()) -> bool:
    """#10671 : la provenance reportée rend-elle ce delta impossible à couvrir ?

    Un delta mixte qui porte une famille reportée (#2924) a été un sujet par
    cette famille ajoutée ; si la politique laisse moins de `required` familles
    distinctes éligibles, aucune combinaison d'avis ne peut le couvrir. La
    porte échoue fermé et nomme `IMPOSSIBLE_PROVENANCE` ; le pilote tranche.
    Un delta mixte sans famille reportée garde la réduction #10062.
    """
    required = max(int(required or 0), 0)
    if required < 2 or not distinct:
        return False
    delta_f = _families(delta)
    carried = _families(carried_families)
    if len(delta_f) <= 1 or not (delta_f & carried):
        return False
    declared = _families(policy_families)
    if not declared:
        return False
    return len(declared - delta_f) < required


def short_families(delta: Iterable, policy_families: Iterable, required: int,
                   *, distinct: bool = DISTINCT) -> bool:
    """#11677 : ce delta mixte a-t-il moins de `required` familles éligibles ?

    Un delta écrit par **plusieurs familles** (un auteur claude + deepseek)
    peut ne laisser, parmi les familles déclarées par la politique, qu'une
    famille éligible (codex). Deux avis de familles distinctes sont alors
    impossibles : la porte refuse et nomme la sortie, elle ne réduit jamais
    le besoin sans décision tracée (`needed_verdicts`, `lifted`). Sans
    politique lue, sans familles distinctes exigées ou sur un delta à une
    seule famille d'auteur, rien n'est impossible : le besoin reste entier et
    la couverture passe par les autres familles.
    """
    required = max(int(required or 0), 0)
    if required < 2 or not distinct:
        return False
    delta_f = _families(delta)
    declared = _families(policy_families)
    if len(delta_f) <= 1 or not declared:
        return False
    return len(declared - delta_f) < required


def needed_verdicts(delta: Iterable, policy_families: Iterable, required: int,
                    *, distinct: bool = DISTINCT,
                    carried_families: Iterable = (), lifted: bool = False) -> int:
    """#10062 : le besoin d'avis d'un delta, borné par les familles de la politique.

    Un delta qui mêle **plusieurs familles d'auteurs** ne peut pas recevoir
    deux avis de deux familles distinctes quand la politique n'en laisse
    qu'une éligible. Son besoin est le plus petit entre `required` et le
    nombre de familles **déclarées par la politique** moins celles des auteurs
    du delta, sans jamais descendre sous un avis. Ce n'est pas le nombre
    d'avis déjà rendus qui borne le besoin : une famille déclarée et éligible
    mais pas encore entendue reste due.

    Sans `policy_families` (lecture incomplète) ou sans familles distinctes
    (`distinct=False`, deux avis d'une même famille sont permis), aucune
    réduction n'est faite : la porte garde le besoin de la politique et refuse
    par défaut. Un delta à **une seule** famille d'auteur garde aussi ce
    besoin : lui retirer un avis cacherait une famille en pause, absente ou
    non pourvue, alors que la couverture est possible en désignant les autres.
    #10671 : un delta mixte rendu impossible par une famille reportée
    (`provenance_impossible`) garde `required` — jamais de réduction à un avis.
    #11677 : la réduction n'a lieu que levée (`lifted`) par la sortie tracée
    sur cette tête ; sans elle, tout delta `short_families` garde `required`
    et la porte refuse en le disant, au lieu de valider sur un avis (#11666).
    """
    required = max(int(required or 0), 0)
    if required == 0:
        return 0
    declared = _families(policy_families)
    delta_f = _families(delta)
    if not distinct or not declared or len(delta_f) <= 1:
        return required
    if not lifted:
        return required
    eligible = declared - delta_f
    return min(required, max(len(eligible), 1))


def uncovered(deltas: Iterable, reviewer_families: Iterable, required: int,
              *, distinct: bool = DISTINCT,
              policy_families: Iterable | None = None,
              carried_families: Iterable = (), lifted: bool = False) -> list[dict]:
    """Les deltas que les avis retenus ne couvrent pas encore.

    Chaque entrée est `{index, families, eligible, missing}` : `index` est le
    rang du commit dans la tête, `families` les familles d'auteur du delta,
    `eligible` les familles de relecture recevables et `missing` le nombre
    d'avis indépendants qui manquent. Rendre les manques permet à la porte de
    refuser en nommant le delta, au lieu de dire « famille d'auteur » pour un
    avis qui compte sur les autres deltas.

    #10062 : le besoin d'un delta à plusieurs familles d'auteurs est borné par
    les familles déclarées de la politique moins celles de ses auteurs
    (`needed_verdicts`) ; les deux avis ne peuvent pas être exigés quand la
    politique n'en laisse qu'une éligible. #10671 : si la famille reportée
    (#2924) rend le delta impossible à couvrir, `needed_verdicts` garde
    `required` et l'entrée porte `impossible_provenance` (raison explicite).
    Sans `policy_families`, le besoin de la politique s'applique.
    """
    required = max(int(required or 0), 0)
    if required == 0:
        return []
    out = []
    for index, delta in enumerate(deltas or ()):
        got = eligible_families(delta, reviewer_families, distinct=distinct)
        need = needed_verdicts(delta, policy_families, required,
                               distinct=distinct,
                               carried_families=carried_families, lifted=lifted)
        if len(got) < need:
            row = {"index": index, "families": sorted(delta),
                   "eligible": got, "missing": need - len(got)}
            if provenance_impossible(delta, policy_families, required,
                                     distinct=distinct,
                                     carried_families=carried_families):
                row["impossible_provenance"] = IMPOSSIBLE_PROVENANCE
            elif not lifted and short_families(delta, policy_families, required,
                                               distinct=distinct):
                # #11677 : même refus explicite, même sortie tracée.
                row["impossible_provenance"] = SHORT_FAMILIES
            out.append(row)
    return out


def covered(deltas: Iterable, reviewer_families: Iterable, required: int,
            *, distinct: bool = DISTINCT,
            policy_families: Iterable | None = None,
            carried_families: Iterable = (), lifted: bool = False) -> bool:
    """Tous les deltas ont-ils leurs `required` avis de familles recevables ?"""
    return not uncovered(deltas, reviewer_families, required, distinct=distinct,
                         policy_families=policy_families,
                         carried_families=carried_families, lifted=lifted)


def minimal_seats(deltas: Iterable, available: Iterable, required: int, *,
                  already: Iterable = (), distinct: bool = DISTINCT,
                  policy_families: Iterable | None = None,
                  carried_families: Iterable = (), lifted: bool = False):
    """Le plus petit ensemble de familles à ajouter pour couvrir tous les deltas.

    `already` sont les familles des sièges déjà pourvus (manuels ou d'un gel
    antérieur), `available` les familles des candidats disponibles. Rend la
    liste des familles à ajouter, ou `None` quand aucun sous-ensemble de
    `available` ne couvre la tête : le gel ne peut pas être relu et le dit.

    `policy_families` est l'univers déclaré par la politique : il borne le
    besoin d'un delta mixte (#10062). Absent, aucune réduction n'est faite.
    `carried_families` (#10671) : une famille reportée qui rend un delta de
    commit impossible à couvrir garde le besoin `required` et rend la cible
    impossible (`None`).

    Le balayage est borné : les familles d'une politique compilée sont peu
    nombreuses (trois dans le canon ameesh) et `required` vaut 1 ou 2. L'ordre
    de `available` fait foi pour départager deux couvertures de même taille :
    l'appelant y met l'ordre de préférence (plan, charge, nom).
    """
    required = max(int(required or 0), 0)
    if required == 0:
        return []
    seats = [_family(value) for value in already or () if _family(value)]
    pool = []
    seen = set(seats)
    for raw in available or ():
        family = _family(raw)
        if not family or family in seen:
            continue
        seen.add(family)
        pool.append(family)
    # Un delta vide (un humain, une adaptation de tests seule) n'exclut aucune
    # famille : les sièges déjà pourvus peuvent suffire.
    if covered(deltas, seats, required, distinct=distinct,
               policy_families=policy_families,
               carried_families=carried_families, lifted=lifted):
        return []
    if distinct:
        target: tuple = ()
        for size in range(1, len(pool) + 1):
            for combo in combinations(pool, size):
                if covered(deltas, seats + list(combo), required, distinct=distinct,
                           policy_families=policy_families,
                           carried_families=carried_families, lifted=lifted):
                    target = combo
                    break
            if target:
                return list(target)
        return None
    # Sans familles distinctes, plusieurs avis peuvent venir de la même
    # famille. On cherche le plus petit nombre d'avis, famille par famille :
    # chaque siège ajouté est une famille, et une famille peut être répétée.
    for size in range(1, len(pool) + 1):
        for combo in combinations(pool + pool, size):
            if covered(deltas, seats + list(combo), required, distinct=False,
                       policy_families=policy_families,
                       carried_families=carried_families, lifted=lifted):
                return list(combo)
    return None
