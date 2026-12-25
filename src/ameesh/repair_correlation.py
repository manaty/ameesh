# SPDX-License-Identifier: AGPL-3.0-only
"""#6317 (étude #6308, A4) : corrélation pure d'un signal à la version active.

Le diagnostic d'un signal n'est pas la corrélation : ce lecteur joint un
signal à la version réellement attestée sur chaque hôte, et rend
`version-active`, `version-anterieure`, `version-differente`, `mixte` ou
`inconnu`, avec ses références. Une proximité temporelle ne prouve rien :
seule une attestation `actif-<sha>.json` (ou sa forme partagée
`staging.attested`, #3981) nomme le contenu actif d'un hôte. Le journal de
staging (`staging-<jour>.jsonl`) sert de contrôle : une attestation
antérieure à un événement postérieur (autre commit, retour, hôte absent) ne
prouve plus l'état courant.

Contrat d'entrée (les champs utiles de l'enveloppe `repair-signal/1` d'A1) :

  {"project": "ameesh", "environment": "staging",
   "observed_version": "<commit observé>"}

Le reçu de U2 (#6315) est donc accepté tel quel ; `revision` est l'alias
court, `environnement`/`hote` les alias français. L'enveloppe A1 ne porte
**pas** d'hôte : le rapport U1 fournit `hosts=` (ou `hote=`/`hotes` dans le
dict). Les autres champs (horodatage, source, identifiant natif) sont
ignorés : la corrélation ne lit que le projet, l'environnement, l'hôte et la
révision. `hotes` (liste) décrit une flotte ; `hote` un seul émetteur.
`active` est la vue `staging_pending.active_hosts()` (dernière attestation
par hôte) et `journal` les lignes de `release_cutoff.read_journal()` ;
`active_view()` et `journal_view()` les rendent sans dupliquer ces lecteurs.
Le cœur `correlate()` est pur : ni base, ni fichier, ni horloge implicite
quand `now` est fourni.

**Ce que la relation prouve, et ce qu'elle ne prouve pas.**
`version-active` : sur chaque hôte de la portée, l'attestation explicite
nomme la révision observée par le signal ; l'hôte exécute le contenu qui a
émis le signal. `version-anterieure` : la révision observée est un ancêtre
**strict** de la version attestée, selon la relation d'ascendance injectée
(`is_ancestor`) ; le signal précède la version active. `version-differente` :
les deux SHA ne sont ni égaux ni ancêtres, ou aucune relation d'ascendance
n'est fournie ; l'étiquette couvre le rollback et la divergence sans
affirmer de direction. `mixte` : les hôtes connus se partagent entre plusieurs
de ces relations. `inconnu` couvre l'absence de preuve : attestation absente
ou périmée, hôte reporté absent, journal postérieur à l'attestation, projet
ou environnement distinct, hôte ou révision illisible.

Aucune de ces relations ne dit qu'une version **corrige** le symptôme :
déduire la causalité reste du diagnostic, et une version absente/inconnue
n'autorise ni fermeture ni relance de demande. Juger qu'une version de
correction est active (son SHA contenu dans la version attestée) appartient à
U16 (A10), qui prend ce SHA en entrée et peut réutiliser la même relation
d'ascendance.

#11148 : `correlate()` juge la version active à `now`. Pour un signal passé,
`correlate_at_observation()` prend son `observed_at` comme instant, la
version de chaque hôte dans l'historique de ses attestations
(`history_view()`, `active_at()`), et le journal staging de toute la fenêtre
(`journal_view(since, until)`) ; sans attestation à cet instant ni date
d'observation, il rend `inconnu`.

Le lecteur est borné : `MAX_HOTES` hôtes et des références tronquées. Il ne
lit aucun secret, aucun contenu brut de signal, et ne journalise rien. Le
prédicat d'ascendance réel est fourni séparément par `git_is_ancestor`
(#6486) : `correlate()` reste pur, et U16 peut réutiliser ce prédicat borné.
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re
import subprocess
import time
from collections.abc import Mapping, Sequence

#: schéma du rapport rendu, stable pour le lecteur U1 (#6313)
SCHEMA = "ameesh-repair-correlation/1"
#: seul projet corrélé : les attestations de staging ne portent aucun projet
#: (`activation.py`), et ce lecteur est celui d'ameesh.
PROJET = "ameesh"
#: seul environnement corrélé : les attestations sont celles du staging
#: d'ameesh (canon §14), sans champ projet ni environnement.
ENVIRONNEMENT = "staging"
#: la révision observée est la version active de l'hôte
VERSION_ACTIVE = "version-active"
#: la révision observée est un ancêtre strict de la version active
VERSION_ANTERIEURE = "version-anterieure"
#: ni égale ni ancêtre, ou relation d'ascendance non fournie : sans direction
VERSION_DIFFERENTE = "version-differente"
#: les hôtes connus se partagent entre plusieurs relations
MIXTE = "mixte"
#: aucune preuve suffisante pour conclure
INCONNU = "inconnu"
VERDICTS = (VERSION_ACTIVE, VERSION_ANTERIEURE, VERSION_DIFFERENTE, MIXTE,
            INCONNU)
#: les relations concluantes d'un hôte, dans l'ordre du rapport global
RELATIONS = (VERSION_ACTIVE, VERSION_ANTERIEURE, VERSION_DIFFERENTE)
#: fraîcheur par défaut d'une attestation : la fenêtre du rapport U1 est
#: d'une semaine et les coupures sont deux fois par jour (canon §11 bis) ;
#: une preuve plus vieille ne décrit plus la version active. Le lecteur
#: appelant peut la réduire (tests, rapport court).
DUREE_MAX_ATTESTATION_S = 7 * 24 * 3600.0
#: borne d'un rapport : la flotte canon en compte cinq, une alerte peut en
#: citer davantage ; au-delà, la portée est tronquée.
MAX_HOTES = 64
#: longueur maximale d'une référence (chemin d'attestation, ligne de journal)
_REFERENCE_MAX = 240
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
#: borne d'une commande git d'ascendance (#6486) : un processus court, sans
#: réseau ; au-delà, la relation n'est pas prouvée et le verdict reste
#: `version-differente`, jamais une direction inventée.
GIT_ANCESTOR_TIMEOUT_S = 2.0
#: paires mémorisées par prédicat : une page de signaux répète souvent la même
#: paire sur plusieurs hôtes, et la borne évite une mémoire non bornée.
_GIT_CACHE_MAX = 1024


def _texte(value) -> str:
    """Un champ texte borné, ou vide : aucun objet n'est interprété."""
    if not isinstance(value, str):
        return ""
    return value.strip()[:_REFERENCE_MAX]


def _sha(value) -> str:
    """Un commit hexadécimal court ou complet, en minuscules, ou vide."""
    text = _texte(value).lower()
    return text if _SHA.fullmatch(text) else ""


def _instant(value) -> float | None:
    """Un instant epoch ou ISO 8601, en secondes UTC ; None si illisible."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    text = _texte(value)
    if not text:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # le journal et les attestations écrivent UTC (`...Z`) ; un instant
        # sans fuseau n'est pas une heure locale devinée.
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.timestamp()


def _meme(left: str, right: str) -> bool:
    """Deux commits désignent le même contenu (préfixe, comme les attestations)."""
    if not left or not right:
        return False
    return left.startswith(right) or right.startswith(left)


def _signal(signal) -> dict:
    """Les champs utiles de l'enveloppe, sans interpréter le reste."""
    if not isinstance(signal, Mapping):
        return {"projet": "", "environnement": "", "revision": "", "hotes": []}
    projet = _texte(signal.get("project") or signal.get("projet")
                    or signal.get("app"))
    environnement = _texte(signal.get("environnement")
                           or signal.get("environment")
                           or signal.get("env")).lower()
    revision = _sha(signal.get("observed_version")
                    or signal.get("revision")
                    or signal.get("version")
                    or signal.get("sha_observe")
                    or signal.get("sha"))
    hotes = []
    declared = signal.get("hotes")
    if isinstance(declared, (list, tuple)):
        for value in declared:
            hote = _texte(value)
            if hote and hote not in hotes:
                hotes.append(hote)
    single = _texte(signal.get("hote") or signal.get("host")
                    or signal.get("hote_id"))
    if single and single not in hotes:
        hotes.insert(0, single)
    return {"projet": projet, "environnement": environnement,
            "revision": revision, "hotes": hotes}


def _portee(signal, hosts) -> list[str]:
    """Les hôtes à corréler : argument explicite, puis `hotes`, puis `hote`."""
    if hosts is not None:
        values = hosts
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple)):
            return []
    else:
        values = signal["hotes"]
    out = []
    for value in values:
        hote = _texte(value)
        if hote and hote not in out:
            out.append(hote)
    return out[:MAX_HOTES]


def _journal_par_hote(journal) -> dict[str, dict]:
    """La dernière ligne valide de chaque hôte, pour le contrôle de fraîcheur.

    Une ligne sans instant ou sans hôte est ignorée : elle ne prouve rien.
    À instant égal, la dernière du fichier l'emporte (ordre append-only).
    Seule la dernière ligne est retenue : une séquence postérieure non
    terminée peut donc passer si sa dernière ligne nomme le commit attesté
    (rejeu, #6289) ; un passage intermédiaire non terminé n'est pas vu.
    """
    if not isinstance(journal, Sequence) or isinstance(journal, (str, bytes)):
        return {}
    out: dict[str, dict] = {}
    for row in journal:
        if not isinstance(row, Mapping):
            continue
        hote = _texte(row.get("hote") or row.get("host"))
        stamp = _instant(row.get("ts") or row.get("at"))
        if not hote or stamp is None:
            continue
        previous = out.get(hote)
        if previous is not None and stamp < previous["at"]:
            continue
        out[hote] = {
            "at": stamp,
            "sha": _sha(row.get("sha")),
            "precedent": _sha(row.get("precedent")),
            "etape": _texte(row.get("etape") or row.get("step")).lower(),
            "verdict": _texte(row.get("verdict")).lower(),
        }
    return out


def _contradiction(ligne: dict | None, attestation_at: float,
                   actif: str) -> str:
    """Pourquoi une ligne postérieure invalide l'attestation, ou vide.

    L'attestation nomme le contenu actif au moment où elle a été écrite. Une
    ligne de journal plus récente décrit un passage postérieur : si elle a
    changé le contenu (autre commit, retour, hôte absent) ou si elle a échoué
    sans prouver que le contenu est resté, l'attestation ne prouve plus l'état
    courant. Une ligne postérieure qui vise le **même** commit et réussit ne
    la contredit pas.
    """
    if ligne is None or ligne["at"] <= attestation_at:
        return ""
    etape, verdict = ligne["etape"], ligne["verdict"]
    if etape == "absent":
        return "hôte déclaré absent après l'attestation"
    if etape == "retour" and verdict == "ok":
        precedent = ligne["precedent"]
        if precedent and _meme(precedent, actif):
            return ""
        return "retour vers %s après l'attestation" % (precedent or "un commit inconnu")
    if verdict != "ok":
        # un passage en échec ne prouve pas un nouveau contenu : si le journal
        # nomme le contenu précédent et que c'est l'attesté, l'état tient.
        precedent = ligne["precedent"]
        if precedent and _meme(precedent, actif):
            return ""
        return "dernier passage en échec (%s/%s) après l'attestation" % (
            etape or "?", verdict or "?")
    cible = ligne["sha"]
    if cible and not _meme(cible, actif):
        return "journal postérieur sur %s" % cible
    return ""


def _rapport_hote(hote: str, active, journal: Mapping[str, dict], *,
                  revision: str, now: float, max_age_s: float,
                  is_ancestor, journal_since: float | None = None) -> dict:
    """L'état d'un hôte : relation, preuve active et référence bornée."""
    rapport = {"hote": hote, "verdict": INCONNU, "actif": None,
               "attestation": "", "at": None, "raison": "", "journal": None}
    evidence = active.get(hote) if isinstance(active, Mapping) else None
    if not isinstance(evidence, Mapping):
        rapport["raison"] = "attestation absente"
        return rapport
    actif = _sha(evidence.get("sha") or evidence.get("actif"))
    stamp = _instant(evidence.get("at") or evidence.get("date"))
    rapport["actif"] = actif or None
    rapport["attestation"] = _texte(evidence.get("attestation"))
    rapport["at"] = stamp
    if evidence.get("absent"):
        raison = _texte(evidence.get("raison")) or "hôte reporté absent"
        rapport["raison"] = "hôte reporté absent : " + raison
        return rapport
    if not actif:
        rapport["raison"] = "attestation sans commit actif"
        return rapport
    if stamp is None:
        rapport["raison"] = "attestation sans date"
        return rapport
    if now - stamp > max_age_s:
        rapport["raison"] = "attestation périmée (%s)" % _dt.datetime.fromtimestamp(
            stamp, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return rapport
    if journal_since is not None and stamp < journal_since:
        # #11148 : le journal fourni ne couvre pas l'intervalle entre
        # l'attestation et l'instant jugé ; un passage non lu pourrait la
        # contredire.
        rapport["raison"] = "journal staging non lu depuis l'attestation"
        return rapport
    ligne = journal.get(hote)
    if ligne is not None:
        rapport["journal"] = {
            "at": ligne["at"], "sha": ligne["sha"] or None,
            "etape": ligne["etape"], "verdict": ligne["verdict"]}
        raison = _contradiction(ligne, stamp, actif)
        if raison:
            rapport["raison"] = raison
            return rapport
    if _meme(actif, revision):
        rapport["verdict"] = VERSION_ACTIVE
        return rapport
    if is_ancestor is not None:
        try:
            if is_ancestor(revision, actif) is True:
                rapport["verdict"] = VERSION_ANTERIEURE
                return rapport
        except Exception:  # noqa: BLE001 — un prédicat défaillant ne prouve rien
            pass
    rapport["verdict"] = VERSION_DIFFERENTE
    rapport["raison"] = "relation d'ascendance absente ou non prouvée"
    return rapport


def _refus(raison: str, *, projet: str = "", environnement: str = "",
           revision: str = "") -> dict:
    """Un rapport `inconnu` motivé, de forme stable pour le lecteur U1."""
    return {"schema": SCHEMA, "verdict": INCONNU, "projet": projet or PROJET,
            "environnement": environnement, "revision": revision,
            "hotes": [], "raison": raison}


def correlate(signal, active, *, journal=(), hosts=None, now=None,
              max_age_s: float = DUREE_MAX_ATTESTATION_S,
              is_ancestor=None, journal_since: float | None = None) -> dict:
    """Joint un signal à la version active par hôte (A4, #6317).

    `signal` : enveloppe `repair-signal/1` (environnement, hôte(s), révision
    observée). `active` : la vue `staging_pending.active_hosts()`, la dernière
    attestation explicite par hôte. `journal` : les lignes
    `release_cutoff.read_journal()`, pour refuser une attestation antérieure
    à un passage postérieur. `now` : l'instant du rapport (secondes epoch ;
    défaut : l'horloge courante, à fournir dans un test).

    `is_ancestor(observe, actif)` : prédicat pur injecté par l'appelant, vrai
    si `observe` est un **ancêtre strict** de `actif` (l'égalité est vérifiée
    avant). Sans lui, ou s'il ne prouve pas la relation, une paire inégale est
    `version-differente` : le lecteur n'affirme aucune direction et couvre
    ainsi le rollback et la divergence. U16 (A10) peut réutiliser le même
    prédicat pour son propre jugement d'activation.

    Rend un rapport `SCHEMA` : verdict global, un rapport par hôte avec sa
    référence d'attestation, et la liste des hôtes connus/inconnus. Une portée
    vide, un environnement non-staging, une révision ou une attestation
    illisible rendent `inconnu` : ce lecteur ne complète jamais une preuve
    manquante par une proximité temporelle ou par défaut.

    `journal_since` (#11148) : l'instant depuis lequel `journal` est complet.
    Une attestation antérieure n'est pas contrôlée sur tout l'intervalle
    jusqu'à `now` : l'hôte est `inconnu`. `None` : le journal fourni est tenu
    pour complet (vue du jour, appelant qui le garantit).
    """
    view = _signal(signal)
    revision = view["revision"]
    projet = view["projet"] or PROJET
    environnement = view["environnement"]
    if not environnement:
        return _refus("environnement absent", projet=projet, revision=revision)
    if environnement != ENVIRONNEMENT:
        return _refus("environnement distinct : %s" % environnement,
                      projet=projet, environnement=environnement,
                      revision=revision)
    if projet != PROJET:
        return _refus("projet distinct : %s" % projet, projet=projet,
                      environnement=environnement, revision=revision)
    if not revision:
        return _refus("révision observée absente ou illisible", projet=projet,
                      environnement=environnement)
    scope = _portee(view, hosts)
    if not scope:
        return _refus("aucun hôte à corréler", environnement=environnement,
                      revision=revision)
    instant = time.time() if now is None else float(now)
    try:
        max_age = float(max_age_s)
    except (TypeError, ValueError):
        max_age = DUREE_MAX_ATTESTATION_S
    rows = _journal_par_hote(journal)
    rapports = [_rapport_hote(hote, active, rows, revision=revision,
                              now=instant, max_age_s=max_age,
                              is_ancestor=is_ancestor,
                              journal_since=journal_since)
                for hote in sorted(scope)]
    connus = [r for r in rapports if r["verdict"] in RELATIONS]
    inconnus = [r for r in rapports if r["verdict"] == INCONNU]
    if not connus:
        verdict = INCONNU
        raisons = sorted({r["raison"] for r in inconnus})
        raison = "aucune attestation utilisable : " + "; ".join(raisons)
    elif inconnus:
        verdict = INCONNU
        raison = ("%d hôte(s) sans preuve (%s) ; %d relation(s) connue(s)"
                  % (len(inconnus), ", ".join(r["hote"] for r in inconnus),
                     len(connus)))
    else:
        comptes = {relation: len([r for r in connus
                                  if r["verdict"] == relation])
                   for relation in RELATIONS}
        presentes = [relation for relation in RELATIONS if comptes[relation]]
        if len(presentes) == 1:
            verdict = presentes[0]
            raison = {
                VERSION_ACTIVE: "révision observée active sur %d hôte(s)",
                VERSION_ANTERIEURE: "révision observée antérieure à la "
                                    "version active sur %d hôte(s)",
                VERSION_DIFFERENTE: "révision observée ni active ni "
                                    "antérieure sur %d hôte(s)",
            }[verdict] % comptes[verdict]
        else:
            verdict = MIXTE
            raison = "flotte mixte : " + ", ".join(
                "%d %s" % (comptes[relation], relation)
                for relation in presentes)
    return {"schema": SCHEMA, "verdict": verdict, "projet": projet,
            "environnement": environnement, "revision": revision,
            "hotes": rapports,
            "connus": sorted(r["hote"] for r in connus),
            "inconnus": sorted(r["hote"] for r in inconnus),
            "raison": raison}


def git_is_ancestor(repo, *, timeout: float = GIT_ANCESTOR_TIMEOUT_S):
    """Un prédicat d'ascendance borné, adossé à un clone local (#6486).

    Rend ``is_ancestor(observe, actif)`` : ``True`` si ``observe`` est un
    ancêtre de ``actif`` — git compte un commit comme son propre ancêtre,
    :func:`correlate` vérifie l'égalité avant —, ``False`` s'il ne l'est
    pas, ``None`` quand git ne peut pas conclure (dépôt absent, objet
    manquant, argument non hexadécimal, délai dépassé, sortie d'erreur).
    Une seule commande ``git merge-base --is-ancestor`` par paire, sans
    réseau ni écriture ; ``None`` laisse :func:`correlate` rendre
    ``version-differente``, jamais une direction inventée.

    ``None`` est aussi rendu quand ``repo`` n'est pas un dossier : l'appelant
    n'a pas de clone à interroger et n'injecte alors aucun prédicat.
    """
    text = str(repo or "").strip()
    if not text:
        return None
    root = os.path.abspath(os.path.expanduser(text))
    if not os.path.isdir(root):
        return None
    try:
        limit = float(timeout)
    except (TypeError, ValueError):
        limit = GIT_ANCESTOR_TIMEOUT_S
    if not math.isfinite(limit) or limit <= 0:
        limit = GIT_ANCESTOR_TIMEOUT_S
    cache: dict[tuple[str, str], bool | None] = {}
    env = dict(os.environ)
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
                "LC_ALL": "C", "LANG": "C"})
    # Un GIT_DIR/GIT_WORK_TREE hérité désignerait un autre dépôt que `repo`.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_COMMON_DIR", "GIT_NAMESPACE"):
        env.pop(key, None)

    def predicate(observe, actif) -> bool | None:
        left, right = _sha(observe), _sha(actif)
        if not left or not right:
            return None
        key = (left, right)
        if key in cache:
            return cache[key]
        if len(cache) >= _GIT_CACHE_MAX:
            cache.clear()
        try:
            done = subprocess.run(
                ["git", "-C", root, "-c", "gc.auto=0",
                 "-c", "maintenance.auto=false", "merge-base",
                 "--is-ancestor", left, right],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=limit, env=env, check=False)
        except (OSError, subprocess.SubprocessError):
            answer = None
        else:
            # Git sort 1 pour « pas ancêtre » ; un objet manquant ou une
            # histoire illisible sortent un autre code et parlent sur stderr.
            if done.returncode == 0 and not done.stderr:
                answer = True
            elif done.returncode == 1 and not done.stderr:
                answer = False
            else:
                answer = None
        cache[key] = answer
        return answer
    return predicate


def active_view(db=None) -> dict:
    """La dernière attestation par hôte, au format de `staging_pending`.

    Le lecteur existant (#3981) fusionne les fichiers `actif-<sha>.json` et les
    événements `staging.attested` ; ce module ne duplique ni leur validation
    ni leur précédence. `db=None` garde la lecture locale seule.
    """
    from . import staging_pending
    return staging_pending.active_hosts(db=db)


def history_view(db=None) -> dict[str, list[dict]]:
    """#11148 : toutes les attestations connues de chaque hôte, chronologiques.

    Mêmes sources et même validation que :func:`active_view`
    (`staging_pending._merge_attestation`), mais chaque attestation est
    gardée au lieu de ne retenir que la dernière : :func:`active_at` y lit la
    version attestée à un instant passé. Les fichiers `actif-<sha>.json` sont
    réécrits à chaque passage du même commit (seule leur dernière date reste)
    et les événements partagés sont bornés par `release_cutoff`
    (`STAGING_EVENT_DAYS`, `STAGING_EVENT_LIMIT`) : un instant que ces preuves
    ne couvrent plus reste `inconnu`.
    """
    from pathlib import Path
    from . import release_cutoff as rc, staging_pending
    sources = []
    folder = Path(rc.attestation_path("0" * 40)).parent
    for path in sorted(folder.glob("actif-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            sources.append((data, staging_pending._stamp(
                data, path.stat().st_mtime), str(path)))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    for data in rc.stored_attestations(db):
        sha = data.get("sha") if isinstance(data, dict) else None
        sources.append((data, staging_pending._stamp(data, 0.0),
                        "ameesh_events:%s" % (sha or "?")))
    out: dict[str, list[dict]] = {}
    seen = set()
    for data, at, source in sources:
        one: dict = {}
        try:
            staging_pending._merge_attestation(one, data, at, source)
        except (TypeError, AttributeError):
            continue
        for host, entry in one.items():
            # la même preuve lue en fichier et en événement ne compte qu'une fois
            key = (host, entry["at"], entry["sha"], entry["absent"])
            if key in seen:
                continue
            seen.add(key)
            out.setdefault(host, []).append(entry)
    for entries in out.values():
        entries.sort(key=lambda entry: entry["at"])
    return out


def active_at(history, instant: float) -> dict[str, dict]:
    """#11148 : la dernière attestation de chaque hôte à `instant` ou avant.

    `history` est :func:`history_view` (hôte → liste) ; une valeur qui est
    déjà une attestation unique (la vue :func:`active_view`) compte comme un
    historique d'une entrée. Une attestation postérieure à l'instant n'en
    dit rien : l'hôte sans attestation antérieure est absent de la vue, et
    :func:`correlate` le rend `inconnu`. Pure : ni fichier, ni horloge.
    """
    if not isinstance(history, Mapping):
        return {}
    out: dict[str, dict] = {}
    for host, entries in history.items():
        if isinstance(entries, Mapping):
            entries = [entries]
        if not isinstance(entries, (list, tuple)):
            continue
        best = None
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            stamp = _instant(entry.get("at") or entry.get("date"))
            if stamp is None or stamp > instant:
                continue
            # à instant égal, la dernière lue l'emporte (comme active_hosts)
            if best is None or stamp >= best[0]:
                best = (stamp, entry)
        if best is not None:
            out[host] = dict(best[1])
    return out


def correlate_at_observation(signal, history, *, journal=(), hosts=None,
                             max_age_s: float = DUREE_MAX_ATTESTATION_S,
                             is_ancestor=None,
                             journal_since: float | None = None) -> dict:
    """#11148 : corrèle un signal à la version attestée à son observation.

    L'instant est l'`observed_at` de l'enveloppe (A1), jamais l'heure du
    relevé : la version de chaque hôte est sa dernière attestation à cet
    instant ou avant (:func:`active_at`), et seules les lignes de journal
    jusqu'à cet instant peuvent la contredire (un passage en cours à
    l'observation rend l'hôte `inconnu`). Sans date d'observation lisible, le
    rapport est `inconnu` : aucune corrélation par défaut à la version
    courante. Le rapport porte `observe_a`, l'instant retenu.

    `journal_since` : l'instant depuis lequel `journal` est complet
    (:func:`journal_start`) ; une attestation retenue antérieure rend l'hôte
    `inconnu` (voir :func:`correlate`).
    """
    observed = None
    if isinstance(signal, Mapping):
        observed = _instant(signal.get("observed_at")
                            or signal.get("observe_a"))
    if observed is None:
        view = _signal(signal)
        report = _refus("date d'observation absente ou illisible",
                        projet=view["projet"],
                        environnement=view["environnement"],
                        revision=view["revision"])
        report["observe_a"] = None
        return report
    rows = []
    if isinstance(journal, Sequence) and not isinstance(journal, (str, bytes)):
        for row in journal:
            if not isinstance(row, Mapping):
                continue
            stamp = _instant(row.get("ts") or row.get("at"))
            if stamp is not None and stamp <= observed:
                rows.append(row)
    report = correlate(signal, active_at(history, observed), journal=rows,
                       hosts=hosts, now=observed, max_age_s=max_age_s,
                       is_ancestor=is_ancestor, journal_since=journal_since)
    report["observe_a"] = _dt.datetime.fromtimestamp(
        observed, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return report


#: borne des fichiers quotidiens lus par :func:`journal_view` : la durée de
#: l'historique partagé des attestations (`release_cutoff.STAGING_EVENT_DAYS`).
JOURNAL_JOURS_MAX = 60


def _journal_days(since: str, until: str):
    """Le premier et le dernier jour lus, et l'instant de début réel."""
    start = _instant(since)
    end = _instant(until) if until else None
    if start is None:
        return None
    first = _dt.datetime.fromtimestamp(start, _dt.timezone.utc).date()
    last = (_dt.datetime.fromtimestamp(end, _dt.timezone.utc).date()
            if end is not None else _dt.datetime.now(_dt.timezone.utc).date())
    if last < first:
        return None
    floor = last - _dt.timedelta(days=JOURNAL_JOURS_MAX - 1)
    if first < floor:
        first = floor
        start = _dt.datetime.combine(
            floor, _dt.time(), _dt.timezone.utc).timestamp()
    return first, last, start, end


def journal_start(since: str, until: str = "") -> float | None:
    """#11148 : l'instant depuis lequel :func:`journal_view` lit le journal.

    `since`, sauf quand la borne `JOURNAL_JOURS_MAX` tronque la fenêtre : le
    début du premier jour lu. `None` si la fenêtre est illisible ou vide. À
    passer en `journal_since` de :func:`correlate_at_observation`.
    """
    days = _journal_days(since, until)
    return None if days is None else days[2]


def journal_view(since: str = "", until: str = "") -> list[dict]:
    """Les lignes du journal de staging (`release_cutoff`), sur une fenêtre.

    Le journal est quotidien et append-only. Sans `since`, seul le fichier du
    jour est lu (le lecteur existant). #11148 : avec `since` (ISO UTC), chaque
    fichier quotidien de ce jour jusqu'à `until` (ou aujourd'hui) est lu, au
    plus `JOURNAL_JOURS_MAX` jours (les plus récents) : une contradiction
    antérieure au jour du relevé reste visible. Les instants hors de
    `[since, until)` sont écartés. Un fichier quotidien absent se lit comme
    un jour sans passage : le journal n'enregistre pas les jours sans
    staging, ce lecteur ne peut pas distinguer un fichier perdu.
    """
    from . import release_cutoff
    if not since:
        return release_cutoff.read_journal(since)
    days = _journal_days(since, until)
    if days is None:
        return []
    first, last, start, end = days
    out = []
    for offset in range((last - first).days + 1):
        day = (first + _dt.timedelta(days=offset)).isoformat()
        try:
            with open(release_cutoff.staging_journal(day),
                      encoding="utf-8") as stream:
                lines = list(stream)
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            stamp = _instant(row.get("ts"))
            if stamp is None or stamp < start or (end is not None
                                                  and stamp >= end):
                continue
            out.append(row)
    return out
