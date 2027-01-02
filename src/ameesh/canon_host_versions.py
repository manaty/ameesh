# SPDX-License-Identifier: AGPL-3.0-only
"""#11850 — une clé de canon attend que tous les hôtes inscrits la connaissent.

Le lecteur strict de `processus/mecanique.yaml` refuse toute clé inconnue, et
avec elle le document entier, signature comprise : manaty/home#400 a posé
`deployed.staging_catchup_age_seconds` (lue depuis la v2.60.13) alors que
pc-smichea tournait la v2.57.2 ; l'owner ne pouvait plus signer depuis son
poste. `mechanics.KEYS_SINCE` date chaque clé ajoutée ; ce module confronte
le document aux versions des hôtes inscrits (exécuteurs non révoqués) :

* `canon check` rend une erreur qui nomme les hôtes en retard et la version
  minimale (hors `canon.validate`, que `canon sync` lit aussi : le canon
  n'est jamais retiré aux hôtes à jour) ;
* le gel d'un lot du canon refuse la tête qui introduit une telle clé ; une
  clé déjà à la base ne retient pas un lot étranger.

Une version inconnue ou illisible n'est ni un retard ni un vert : elle se dit
(avertissement), sans refus. Sans base, rien n'est mesuré.
"""
from __future__ import annotations

from . import canon as canon_mod
from . import mechanics
from .host_roster import version_tuple

CODE_BEHIND = "canon-key-unknown-to-host"
CODE_UNKNOWN = "canon-key-host-version-unknown"


def host_versions(db) -> dict[str, list]:
    """Hôte inscrit → versions observées (sessions vivantes, sinon le dernier
    relevé ou la dernière session) ; liste vide : version inconnue."""
    from . import storage
    snapshot = storage.of(db).hosts.roster()
    sessions = {row["host"]: row for row in snapshot.get("sessions") or []}
    latest = {row["host"]: row for row in snapshot.get("latest") or []}
    out: dict[str, list] = {}
    for row in snapshot.get("enrolled") or []:
        host = row["host"]
        session, sample = sessions.get(host) or {}, latest.get(host) or {}
        live = [s.get("version") for s in session.get("active_sessions") or []]
        if live:
            out[host] = live
            continue
        identity = (sample if (sample.get("sampled_ts") or 0)
                    > (session.get("last_seen_ts") or 0) else session)
        version = identity.get("ameesh_version")
        out[host] = [version] if version else []
    return out


def lagging(text: str, versions: dict[str, list]) -> tuple[dict, list]:
    """`({hôte: (plus basse version, clés refusées)}, hôtes de version inconnue)`."""
    behind: dict[str, tuple[str, list[str]]] = {}
    unknown: list[str] = []
    if mechanics.required_version(text) is None:
        return behind, unknown
    for host, seen in sorted(versions.items()):
        parsed = [version for version in seen if version_tuple(version) is not None]
        keys = sorted({key for version in parsed
                       for key in mechanics.unknown_to(text, version)})
        if keys:
            behind[host] = (min(parsed, key=version_tuple), keys)
        # Indépendant du retard : une session de version inconnue ne prouve
        # rien pour les clés que les versions connues acceptent.
        if not seen or len(parsed) < len(seen):
            unknown.append(host)
    return behind, unknown


def _need(behind: dict) -> str:
    """La version minimale qui lit toutes les clés refusées."""
    return max((mechanics.KEYS_SINCE[key] for _version, keys in behind.values()
                for key in keys), key=version_tuple)


def _describe(behind: dict) -> str:
    return "; ".join("%s runs %s (unknown: %s)" % (host, version, ", ".join(keys))
                     for host, (version, keys) in sorted(behind.items()))


def findings(text: str, versions: dict[str, list] | None) -> list:
    """Les constats de `canon check` ; `versions` None : base illisible."""
    required = mechanics.required_version(text)
    if required is None or versions is None:
        return []
    behind, unknown = lagging(text, versions)
    out = []
    if behind:
        out.append(canon_mod.Finding(
            CODE_BEHIND, canon_mod.ERROR,
            "%s: key(s) need ameesh >= %s, but enrolled host(s) lag: %s — their "
            "strict reader refuses the whole document (signatures included); "
            "update those hosts first, then add the key"
            % (mechanics.PATH, _need(behind), _describe(behind)), path=mechanics.PATH))
    if unknown:
        out.append(canon_mod.Finding(
            CODE_UNKNOWN, canon_mod.WARNING,
            "%s needs ameesh >= %s; version unknown for enrolled host(s): %s"
            % (mechanics.PATH, required, ", ".join(unknown)), path=mechanics.PATH))
    return out


def _dated(text: str) -> set[str]:
    return {path for path in mechanics.used_paths(text) if path in mechanics.KEYS_SINCE}


def for_freeze(db, repo: str, base: str, head: str) -> str:
    """Le refus du gel d'un lot du canon dont la tête ajoute une clé datée
    qu'il ne prouve pas lue par chaque hôte inscrit ; "" sinon.

    Seule une clé que le lot introduit est jugée (absente de `base` ; `base`
    vide ou illisible : toute clé datée de la tête). Pour elle, la preuve
    manquante refuse : registre illisible, hôte inscrit de version inconnue.
    Sans document à la tête, rien n'est ajouté."""
    try:
        text = mechanics._regular_blob(repo, head, mechanics.PATH)
    except (mechanics.MechanicsError, canon_mod.CanonError, OSError):
        return ""
    before = ""
    if base:
        try:
            before = mechanics._regular_blob(repo, base, mechanics.PATH)
        except (mechanics.MechanicsError, canon_mod.CanonError, OSError):
            before = ""
    added = _dated(text) - _dated(before)
    if not added:
        return ""
    need = max((mechanics.KEYS_SINCE[key] for key in added), key=version_tuple)
    what = "%s (ameesh >= %s)" % (", ".join(sorted(added)), need)
    try:
        versions = host_versions(db)
    except Exception as exc:  # noqa: BLE001 - registre illisible : aucune preuve
        return ("new key(s) %s: enrolled host versions unreadable (%s); nothing "
                "proves every host reads them" % (what, str(exc)[:200]))
    behind, unknown = lagging(text, versions)
    introduced = {host: (version, [key for key in keys if key in added])
                  for host, (version, keys) in behind.items()
                  if any(key in added for key in keys)}
    refusals = []
    if introduced:
        refusals.append("key(s) need ameesh >= %s, but enrolled host(s) lag: %s — "
                        "update those hosts before adding the key"
                        % (_need(introduced), _describe(introduced)))
    if unknown:
        refusals.append("new key(s) %s: version unknown for enrolled host(s) %s; "
                        "nothing proves they read them" % (what, ", ".join(unknown)))
    return "; ".join(refusals)
