#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Attestation « staging actif » (#1323).

Appelee par `deploy/mise-a-jour/staging.sh` a la fin d'une sequence staging
reussie (#1155), cette sonde lit le journal JSONL de la sequence et n'ecrit
le signal que si l'ACTIVATION est prouvee, hote par hote :

* `installer`, `redemarrer`, `controler` et `sante` tous « ok » dans la
  fenetre de cette execution (depuis `--depuis`), chaque evenement portant le
  commit vise (un journal d'une autre execution ne prouve rien) ;
* aucun `retour` (rollback) non suivi d'un rejeu sain : un retour n'invalide
  que son hote ; s'il est suivi, dans la fenetre, d'une sequence posterieure
  du meme commit qui reinstalle cet hote (`installer`, `redemarrer`,
  `controler`, `sante` ok), l'hote est prouve par ce rejeu et les autres
  gardent leurs preuves (#6289) ;
* un hote declare absent (`--absent nom=raison`) est prouve par un evenement
  `absent`/`reporte` portant le commit vise et une raison, et par AUCUNE preuve
  d'activation. Seuls le poste pc-smichea (mise a jour a son retour) et le
  serveur manaty-mesh-1 (aucun executant, sans acces root : bureau #147558)
  sont reportables ; les trois VM d'agents ne le sont jamais. L'attestation
  porte alors les hotes prouves et le champ `reportes` qui nomme chaque hote
  et sa mise a jour a son retour ; un staging complet le remplace plus tard
  pour le meme commit. Un hote VM d'agents absent, une absence non tracee ou
  contredite ne prouvent rien ;
* le detail de `sante` est le rapport JSON de `sante-courrier.py` : verdict
  `ok` et sonde reellement remise (message, destinataire, hote destinataire,
  delai), du bon hote et du bon commit — un detail absent, textuel ou
  `sans-sonde` ne prouve rien ;
* #4126 (decision du pilote, canon §3 et analogie §12) : une sante non
  concluante (trace `non-concluant`, ou rapport `sans-sonde`/`non-concluant`)
  ne retient plus l'attestation. L'hote y figure sans preuve de remise, avec
  la mention « sonde non concluante : <raison> », reportee au staging suivant
  (`non_concluants`). Seul un negatif (tour en echec, courrier non remis, ko)
  la retient ; sans AUCUNE remise reelle, rien n'est prouve (comme
  `--sans-sonde`) ;
* #9946 : une trace `sans-objet` (hote en drainage, prises fermees, ou sans
  persona menee) porte un etat attendu, pas un non-concluant a repeter. Elle
  est verifiee comme les autres (hote, commit, rapport structure `sans_objet`
  avec sa raison), l'hote reste exige avec installer/redemarrer/controler
  verts, et l'attestation la range dans `sans_objet`, jamais dans
  `non_concluants` ni dans un report « staging suivant » ; elle ne prouve
  aucune remise, donc au moins une vraie sonde reste exigee ;
* un hote en mode `serveur` sans executant (0 persona locale, comme
  manaty-mesh-1) ne peut pas etre prouve par une remise locale : sa preuve est
  une sonde CROISEE remise a une persona d'un autre hote canonique, dont la
  remise en base est posterieure a son `redemarrer` — elle traverse donc sa
  base (`--mode nom=serveur` ; avis R2 B1). Un hote a executants garde la
  remise locale, et une sante `sans-sonde` ne prouve rien ;
* le message de sonde existe en base, a bien ete remis, par le systeme, a
  cette persona, pour cet hote, ce commit et l'hote destinataire annonce ;
* le commit relu sur l'hote apres la sequence est le commit vise (`--hote
  nom=sha_actif`, comparaison par prefixe : le poste publie un nom court).

Le signal est durable — une attestation JSON sous
`~/.local/state/ameesh/mise-a-jour/actif-<sha>.json` — et borne : un courrier
par rapporteur, jamais deux fois pour le meme commit, meme apres une erreur
d'ecriture survenue apres l'envoi. Depuis #10017, il n'est urgent (reveil
immediat) que pour un rapporteur qui porte encore un lot actif de
l'attestation ; les autres le lisent en `info`, a leur tour suivant, sans
reveil. Le serveur sans acces root reporte est nomme dans ce meme courrier
avec son geste de rattrapage : `staging_deferred` ne renvoie pas un second
courrier a un destinataire deja servi pour ce commit. La cle d'emission est
ecrite dans l'attestation AVANT l'envoi ; une relance recherche le courrier
deja depose
portant cette cle avant de renvoyer. La recherche filtre en base sur le
destinataire, l'expediteur systeme et la cle, sans plafond historique. Si la
lecture echoue (base injoignable), la marque d'emission est preservee et
le courrier n'est PAS renvoye automatiquement : le relais operateur prend le
signal (code de sortie 5, distinct d'un echec). Une preuve manquante n'ecrit
ni attestation ni courrier de reussite. Aucun lot n'est clos automatiquement
et aucun sondage n'est arme : le rapporteur reprend sa verification apres
deploiement lui-meme.

#3981 : la meme preuve est aussi deposee dans le journal du mesh
(`ameesh_events`, type `staging.attested`) sous une forme compacte (hotes
actifs, reportes, commit, date, sans le detail de sante ni les marques
d'emission). C'est la seule forme qu'un autre hote — en particulier le poste
qui fait la coupure — peut relire sans ssh : le fichier local reste la preuve
complete et l'etat d'emission, l'evenement la rend partagee. Le depot de
l'evenement echoue sans annuler le deploiement : l'attestation locale est
ecrite, le code de sortie 4 le dit, et une relance reconcilie le courrier deja
depose (cle d'emission). Depuis une VM sans venv ni base (bureau-goal), cet
outil n'est pas lance localement : staging.sh l'execute sur `HOTE_OUTILS`
(#3976) avec le journal recopie.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from ameesh import config, db as db_mod, mail, storage, vm_adapter, work

SCHEMA = "ameesh-staging-actif/1"
#: #3981 : type de l'evenement partage dans `ameesh_events` ; le journal est
#: append-only et lisible de tout hote qui a la base, sans ssh ni fichier.
EVENEMENT_TYPE = "staging.attested"
EVENEMENT_PROJET = "ameesh"
#: instants du journal, tel que produits par `date -u +%Y-%m-%dT%H:%M:%SZ`
ISO_UTC = "%Y-%m-%dT%H:%M:%SZ"
#: instant ISO UTC, tel que produit par `date -u +%Y-%m-%dT%H:%M:%SZ`
DEPUIS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
#: VM d'agents requises sauf arret solde de l'adaptateur (#9984, canon §14).
HOTES_AGENTS = ("ameesh-agents-1", "ameesh-agents-2", "ameesh-agents-3")
HOTE_SERVEUR = "manaty-mesh-1"
HOTES_VMS = (*HOTES_AGENTS, HOTE_SERVEUR)
HOTES_CANON = (*HOTES_VMS, "pc-smichea")
#: Seuls le serveur sans executant et le poste peuvent etre reportes ; une VM
#: d'agents seulement avec la preuve d'arret solde, prefixe exact (#9984).
HOTES_REPORTABLES = (HOTE_SERVEUR, "pc-smichea")
MARQUEUR_BURST = "burst idle-drained"
#: etape de trace qui prouve l'absence declaree d'un hote
ETAPE_ABSENCE = "absent"
VERDICT_ABSENCE = "reporte"
#: modes d'hote connus : `serveur` (sans executant) prouve son activation par
#: une sonde croisee, tout autre mode exige une remise locale.
MODES = ("agents", "poste", "serveur")
#: mode par defaut, ferme : sans `--mode`, la remise locale est exigee.
MODE_DEFAUT = "agents"
#: etapes qui, par hote, prouvent l'activation et pas seulement l'installation
ETAPES_REQUISES = ("installer", "redemarrer", "controler", "sante")
#: #4126 : verdicts de sante qui ne concluent pas (ni preuve ni negatif)
NON_CONCLUANT = "non-concluant"
VERDICTS_NON_CONCLUANTS = ("sans-sonde", NON_CONCLUANT)
#: #9946 : verdict d'une sonde sans objet (hote en drainage ou sans persona
#: menee) : etat attendu, ni preuve de remise ni report au staging suivant.
SANS_OBJET = "sans-objet"
#: report d'une sonde non concluante, dans l'attestation et le courrier
REPORT_NON_CONCLUANT = "staging suivant"
#: #4616 : mention de l'attestation d'une sequence lancee avec --sans-retour
RETOUR_DESACTIVE = "desactive"
#: etat par defaut des attestations (meme arbre que le journal de staging)
ETAT_DEFAUT = Path.home() / ".local/state/ameesh/mise-a-jour"
#: code de sortie d'une emission ambigue : rien n'a ete renvoye, le relais
#: operateur doit verifier le depot avant toute relance manuelle.
CODE_AMBIGU = 5
#: code de sortie d'un echec (attestation non ecrite, courrier non remis).
CODE_ECHEC = 4


class PreuveManquante(Exception):
    """Une preuve d'activation manque : aucun signal de reussite."""


def prefixe_du_commit(sha: str, vu: str) -> bool:
    """`vu` est un prefixe non vide de `sha` (le poste publie un nom court)."""
    sha, vu = (sha or "").lower(), (vu or "").lower()
    return bool(vu) and len(vu) <= len(sha) and sha.startswith(vu)


def lire_journal(chemin: Path, depuis: str) -> list[dict]:
    """Evenements du journal a partir de `depuis` (ISO UTC, ordre lexical).

    Le journal est quotidien : une execution precedente du meme jour ne doit
    pas disqualifier celle-ci. Un journal illisible ne prouve rien.
    """
    try:
        lignes = chemin.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise PreuveManquante("journal illisible (%s) : %s" % (chemin, exc))
    evenements = []
    for ligne in lignes:
        if not ligne.strip():
            continue
        try:
            evenement = json.loads(ligne)
        except json.JSONDecodeError as exc:
            raise PreuveManquante("journal illisible (%s) : %s" % (chemin, exc))
        if str(evenement.get("ts") or "") >= depuis:
            evenements.append(evenement)
    if not evenements:
        raise PreuveManquante("journal vide depuis %s : %s" % (depuis, chemin))
    return evenements


def preuve_sonde(hote: str, detail: object, sha: str,
                 mode: str = MODE_DEFAUT) -> dict:
    """Preuve structuree de la sonde, extraite du detail de l'etape `sante`.

    Le detail est le rapport JSON de `sante-courrier.py` : un texte libre, un
    detail absent ou un verdict `sans-sonde` ne prouvent pas la remise reelle.
    Un hote en mode `serveur` a 0 persona locale est prouve par une sonde
    croisee vers un autre hote canonique ; partout ailleurs la remise doit
    etre locale (avis R2 B1).
    """
    if not isinstance(detail, str) or not detail.strip():
        raise PreuveManquante(
            "%s : preuve de sonde absente (detail de sante vide)" % hote)
    try:
        rapport = json.loads(detail)
    except json.JSONDecodeError as exc:
        raise PreuveManquante("%s : preuve de sonde illisible (%s)" % (hote, exc))
    if not isinstance(rapport, dict):
        raise PreuveManquante("%s : preuve de sonde d'une forme inconnue" % hote)
    if rapport.get("hote") != hote:
        raise PreuveManquante("%s : preuve de sonde d'un autre hote (%r)"
                              % (hote, rapport.get("hote")))
    if not prefixe_du_commit(sha, str(rapport.get("sha") or "")):
        raise PreuveManquante("%s : preuve de sonde d'un autre commit" % hote)
    if rapport.get("verdict") != "ok":
        raise PreuveManquante("%s : sonde non remise (verdict %s)"
                              % (hote, rapport.get("verdict") or "absent"))
    sonde = rapport.get("sonde")
    if not isinstance(sonde, dict):
        raise PreuveManquante("%s : aucune sonde de remise reelle" % hote)
    message = sonde.get("message")
    destinataire = sonde.get("destinataire")
    delai = sonde.get("delai_s")
    destinataire_hote = sonde.get("hote_destinataire")
    if not isinstance(message, int) or isinstance(message, bool) or message <= 0:
        raise PreuveManquante("%s : message de sonde illisible" % hote)
    if not isinstance(destinataire, str) or not destinataire.strip():
        raise PreuveManquante("%s : destinataire de sonde illisible" % hote)
    if not isinstance(delai, (int, float)) or isinstance(delai, bool) or delai < 0:
        raise PreuveManquante("%s : delai de sonde illisible" % hote)
    if not isinstance(destinataire_hote, str) or not destinataire_hote.strip():
        raise PreuveManquante("%s : hote du destinataire de sonde illisible" % hote)
    personas = rapport.get("personas")
    if not isinstance(personas, int) or isinstance(personas, bool) or personas < 0:
        raise PreuveManquante("%s : nombre de personas illisible" % hote)
    # un serveur sans executant n'a aucune persona locale : la preuve doit
    # alors traverser un autre hote canonique. Un hote a executants garde la
    # remise locale, meme si le rapport se declare a 0 persona (porte fermee).
    croisee = mode == "serveur" and personas == 0
    if croisee:
        if destinataire_hote == hote:
            raise PreuveManquante(
                "%s : aucune persona locale, sonde non croisee" % hote)
        if destinataire_hote not in HOTES_CANON:
            raise PreuveManquante(
                "%s : sonde croisee vers un hote hors staging (%s)"
                % (hote, destinataire_hote))
    elif destinataire_hote != hote:
        raise PreuveManquante("%s : sonde remise a un autre hote (%s)"
                              % (hote, destinataire_hote))
    return {"message": message, "destinataire": destinataire,
            "delai_s": float(delai), "hote_destinataire": destinataire_hote}


def mention_non_concluante(hote: str, evenement: dict, sha: str) -> str | None:
    """« sonde non concluante : <raison> » pour une sante qui n'a pas conclu,
    None si la sante doit prouver une remise (#4126).

    La trace `non-concluant` de staging.sh porte le rapport en objet
    `rapport` (absent si l'outil n'a pas tourne : la raison est alors le
    texte de la trace) ; une trace `ok` dont le rapport dit `sans-sonde` ou
    `non-concluant` n'a rien prouve non plus. Un rapport d'un autre hote ou
    d'un autre commit reste une preuve etrangere, jamais une mention.
    """
    rapport = evenement.get("rapport")
    if not isinstance(rapport, dict):
        try:
            rapport = json.loads(evenement.get("detail") or "")
        except (TypeError, ValueError):
            rapport = None
        rapport = rapport if isinstance(rapport, dict) else None
    trace_nc = evenement.get("verdict") == NON_CONCLUANT
    if not trace_nc and (rapport is None
                         or rapport.get("verdict") not in VERDICTS_NON_CONCLUANTS):
        return None
    raison = ""
    if rapport is not None:
        if rapport.get("hote") != hote:
            raise PreuveManquante("%s : rapport de sonde d'un autre hote (%r)"
                                  % (hote, rapport.get("hote")))
        if not prefixe_du_commit(sha, str(rapport.get("sha") or "")):
            raise PreuveManquante("%s : rapport de sonde d'un autre commit" % hote)
        sonde = rapport.get("sonde") if isinstance(rapport.get("sonde"), dict) else {}
        raison = str(rapport.get("erreur") or sonde.get("tour")
                     or rapport.get("pourquoi") or "")
        if sonde.get("destinataire"):
            raison = "%s (sonde %s a %s)" % (raison, sonde.get("message"),
                                             sonde["destinataire"])
    if not raison and trace_nc:
        raison = str(evenement.get("detail") or "")
    return "sonde non concluante : %s" % ((raison.strip() or "raison non dite")[:300])


def mention_sans_objet(hote: str, evenement: dict, sha: str) -> str | None:
    """« sonde sans objet : <raison> » pour un etat attendu, None sinon (#9946).

    Seule la trace `sans-objet` de staging.sh declenche cette lecture : elle
    porte obligatoirement le rapport JSON de `sante-courrier.py`, qui nomme le
    motif (`hote-en-drainage` ou `sans-persona-menee`) et sa raison. Un
    rapport absent, d'un autre hote ou d'un autre commit est une preuve
    etrangere : il ne devient jamais une simple mention.
    """
    if evenement.get("verdict") != SANS_OBJET:
        return None
    rapport = evenement.get("rapport")
    if not isinstance(rapport, dict):
        try:
            rapport = json.loads(evenement.get("detail") or "")
        except (TypeError, ValueError):
            rapport = None
    if not isinstance(rapport, dict):
        raise PreuveManquante(
            "%s : sonde sans objet sans rapport structure" % hote)
    if rapport.get("hote") != hote:
        raise PreuveManquante("%s : rapport de sonde d'un autre hote (%r)"
                              % (hote, rapport.get("hote")))
    if not prefixe_du_commit(sha, str(rapport.get("sha") or "")):
        raise PreuveManquante("%s : rapport de sonde d'un autre commit" % hote)
    if rapport.get("verdict") != SANS_OBJET:
        raise PreuveManquante(
            "%s : trace sans objet, rapport %s" % (hote, rapport.get("verdict")))
    motif = rapport.get("sans_objet")
    if not isinstance(motif, dict):
        raise PreuveManquante("%s : sonde sans objet sans motif" % hote)
    raison = str(motif.get("raison") or "").strip()
    if not raison:
        raise PreuveManquante("%s : sonde sans objet sans raison" % hote)
    return "sonde sans objet : %s" % raison[:300]


def horodatage(ts: object) -> float | None:
    """Instant ISO UTC du journal en epoch, ou None s'il est illisible."""
    if not isinstance(ts, str):
        return None
    try:
        return datetime.strptime(ts, ISO_UTC).replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def preuve_absence(hote: str, evenements: list[dict], sha: str,
                   raison: str = "") -> str:
    """Raison de l'absence d'un hote, prouvee par la trace, ou PreuveManquante.

    Une absence declaree sans evenement `absent`/`reporte` au commit vise est
    une simple affirmation ; une preuve d'activation du meme hote la contredit.
    Le detail de l'evenement (la trace de staging.sh) fait foi ; la raison de
    la ligne de commande n'est qu'un repli.
    """
    siens = [e for e in evenements if e.get("hote") == hote]
    if not siens:
        raise PreuveManquante("%s : absence declaree mais aucune trace" % hote)
    autres = [e for e in siens if e.get("etape") != ETAPE_ABSENCE]
    if autres:
        raise PreuveManquante(
            "%s : absence declaree mais %d evenement(s) d'activation la contredisent"
            % (hote, len(autres)))
    valides = [e for e in siens
               if e.get("etape") == ETAPE_ABSENCE
               and e.get("verdict") == VERDICT_ABSENCE
               and prefixe_du_commit(sha, str(e.get("sha") or ""))]
    if not valides:
        raise PreuveManquante(
            "%s : absence non prouvee (etape %s et verdict %s attendus)"
            % (hote, ETAPE_ABSENCE, VERDICT_ABSENCE))
    detail = str(valides[-1].get("detail") or "").strip()
    detail = detail or str(raison or "").strip()
    if not detail:
        raise PreuveManquante("%s : absence sans raison" % hote)
    return detail


def non_attestes_partiel(actifs: dict[str, str], absents: dict[str, str],
                         declares: dict, *, partiel: bool,
                         reveilles=()) -> dict:
    """Hotes non attestes d'une preuve partielle (#10564).

    `declares` vient des options `--ko` (etat `ko`) et `--non-atteste` (etat
    `non-atteste`). En mode partiel, tout hote canonique ni actif ni reporte
    qui n'est pas declare est ajoute en `non-atteste` : la partition des
    hotes reste explicite. Une partielle sans non-atteste reste possible si
    elle nomme au moins un reporte en reveil non verifie (`reveilles`).
    """
    declares = {nom: dict(detail) for nom, detail in (declares or {}).items()}
    if not partiel:
        if declares or list(reveilles or ()):
            raise PreuveManquante(
                "hote(s) non atteste(s) ou en reveil declares sans --partiel : %s"
                % ", ".join(sorted(set(declares) | set(reveilles or ()))))
        return {}
    inconnus = sorted(h for h in declares if h not in HOTES_CANON)
    if inconnus:
        raise PreuveManquante(
            "hote(s) non atteste(s) inconnu(s) : %s" % ", ".join(inconnus))
    conflits = sorted(set(declares) & (set(actifs) | set(absents)))
    if conflits:
        raise PreuveManquante(
            "hote(s) a la fois non atteste(s) et actif(s)/absent(s) : %s"
            % ", ".join(conflits))
    for nom in HOTES_CANON:
        if nom in actifs or nom in absents or nom in declares:
            continue
        declares[nom] = {"raison": "hors sequence partielle : non atteste",
                         "etat": "non-atteste"}
    if not declares and not list(reveilles or ()):
        raise PreuveManquante(
            "attestation partielle sans hote non atteste ni reveil non verifie : "
            "preuve complete attendue")
    for nom, detail in declares.items():
        raison = str((detail or {}).get("raison") or "").strip()
        if not raison:
            raise PreuveManquante("%s : hote non atteste sans raison" % nom)
        detail["raison"] = raison
        detail["etat"] = str(detail.get("etat") or "non-atteste")
    return declares


def preuves(evenements: list[dict], sha: str, actifs: dict[str, str],
            modes: dict[str, str] | None = None,
            absents: dict[str, str] | None = None,
            *, partiel: bool = False,
            non_attestes: dict | None = None,
            reveilles=None
            ) -> tuple[dict, dict]:
    """(preuves, reportes) pour la sequence attestee, ou PreuveManquante.

    La comparaison du commit actif est un prefixe dans les deux sens : le
    poste publie un nom court (`src-<7>`), les VM un SHA complet. `modes`
    (nom -> mode, defaut `agents`) decide quelle remise prouve chaque hote.
    `absents` (nom -> raison) declare les hotes reportes : les trois VM d'agents
    restent requises, sauf celle dont la raison porte la preuve d'arret solde
    (`burst idle-drained`, #9984), et chaque absence doit etre prouvee par la
    trace. `partiel` (#10564) atteste seulement les hotes actifs declares et
    accepte les hotes `non_attestes` (raison et etat `ko`/`non-atteste`) : la
    preuve des actifs reste aussi stricte que pour une sequence complete.
    `reveilles` nomme les VM burst reportees dont la preuve d'arret est perdue
    (reveil pendant la sequence, non verifiees) : la preuve reste partielle et
    un reveil de rattrapage est demande apres l'attestation.
    """
    modes = modes or {}
    absents = dict(absents or {})
    non_attestes = dict(non_attestes or {})
    reveilles = sorted(set(reveilles or ()))
    sha = sha.lower()
    inconnus = sorted(h for h in absents if h not in HOTES_CANON)
    if inconnus:
        raise PreuveManquante(
            "hote(s) absent(s) inconnu(s) : %s" % ", ".join(inconnus))
    inconnus_actifs = sorted(h for h in actifs if h not in HOTES_CANON)
    if inconnus_actifs:
        raise PreuveManquante(
            "hote(s) actif(s) inconnu(s) : %s" % ", ".join(inconnus_actifs))
    arretes = {h for h, raison in absents.items()
               if h in HOTES_AGENTS
               and str(raison or "").strip().startswith(MARQUEUR_BURST)}
    non_reportables = sorted(h for h in absents
                             if h not in HOTES_REPORTABLES and h not in arretes)
    if non_reportables:
        raise PreuveManquante(
            "seuls %s et une VM d'agents arret solde (%s) peuvent etre reportes : %s"
            % (", ".join(HOTES_REPORTABLES), MARQUEUR_BURST,
               ", ".join(non_reportables)))
    contradictoires = sorted(h for h in absents if h in actifs)
    if contradictoires:
        raise PreuveManquante(
            "hote(s) a la fois actif(s) et absent(s) : %s"
            % ", ".join(contradictoires))
    if reveilles:
        if not partiel:
            raise PreuveManquante(
                "hote(s) en reveil declares sans --partiel : %s"
                % ", ".join(reveilles))
        inconnus_reveil = sorted(h for h in reveilles if h not in arretes)
        if inconnus_reveil:
            raise PreuveManquante(
                "reveil non verifie sans report burst solde : %s"
                % ", ".join(inconnus_reveil))
    if partiel:
        inconnus_non = sorted(h for h in non_attestes if h not in HOTES_CANON)
        if inconnus_non:
            raise PreuveManquante(
                "hote(s) non atteste(s) inconnu(s) : %s"
                % ", ".join(inconnus_non))
        conflits = sorted(set(non_attestes) & (set(actifs) | set(absents)))
        if conflits:
            raise PreuveManquante(
                "hote(s) a la fois non atteste(s) et actif(s)/absent(s) : %s"
                % ", ".join(conflits))
        if not non_attestes and not reveilles:
            raise PreuveManquante(
                "attestation partielle sans hote non atteste ni reveil non verifie : "
                "preuve complete attendue")
        manquants = [h for h in HOTES_CANON
                     if h not in actifs and h not in absents
                     and h not in non_attestes]
        if manquants:
            raise PreuveManquante(
                "hote(s) ni actif(s), ni reporte(s), ni non atteste(s) : %s"
                % ", ".join(manquants))
        requis = [h for h in HOTES_CANON if h in actifs]
    else:
        if non_attestes:
            raise PreuveManquante(
                "hote(s) non atteste(s) declares sans --partiel : %s"
                % ", ".join(sorted(non_attestes)))
        requis = [h for h in HOTES_CANON if h not in absents]
        agents_manquants = [h for h in HOTES_AGENTS if h not in requis and h not in arretes]
        if agents_manquants or sorted(actifs) != sorted(requis):
            raise PreuveManquante(
                "sequence partielle (%s) : les trois VM d'agents sont requises"
                % ", ".join(sorted(actifs)))
    retours = [e for e in evenements if e.get("etape") == "retour"]
    inconnus = sorted({str(e.get("hote")) for e in retours
                       if e.get("hote") not in HOTES_CANON})
    if inconnus:
        raise PreuveManquante(
            "retour/rollback d'un hote hors du canon : %s"
            % ", ".join(inconnus))
    # un evenement de la fenetre sans le commit vise vient d'une autre
    # execution : le journal ne prouve alors rien pour celle-ci (avis R1 B2).
    etrangers = [e for e in evenements
                 if not prefixe_du_commit(sha, str(e.get("sha") or ""))]
    if etrangers:
        raise PreuveManquante(
            "evenement(s) d'une autre execution dans la fenetre (%d) :"
            " journal d'un autre commit" % len(etrangers))
    fins = [e for e in evenements if e.get("etape") == "sequence"]
    if not fins or fins[-1].get("verdict") != "ok":
        raise PreuveManquante("sequence staging non terminee (verdict ok absent)")
    reportes = {}
    for hote in sorted(absents):
        reportes[hote] = {
            "raison": preuve_absence(hote, evenements, sha, absents[hote]),
            "mise_a_jour": "a son retour au commit actif, jamais en dessous",
        }
    resultat = {}
    for hote in requis:
        actif = (actifs.get(hote) or "").lower()
        if not actif:
            raise PreuveManquante("%s : commit actif illisible" % hote)
        if not prefixe_du_commit(sha, actif):
            raise PreuveManquante("%s : commit actif %s different de la cible %s"
                                  % (hote, actif[:12], sha[:12]))
        # #6289 : un retour n'invalide que son hote ; seules les preuves
        # POSTERIEURES (rejeu du meme commit) le rehabilitent. Le dernier
        # « ko » borne aussi les preuves : une sequence qui echoue ne prouve
        # rien pour cet hote tant qu'elle n'est pas rejouee.
        siens = [e for e in evenements if e.get("hote") == hote]
        bornes = [i for i, e in enumerate(siens)
                  if e.get("etape") == "retour" or e.get("verdict") == "ko"]
        apres = siens[(bornes[-1] + 1) if bornes else 0:]
        if any(e.get("etape") == "retour" for e in siens) and not apres:
            raise PreuveManquante(
                "%s : retour/rollback sans rejeu sain posterieur" % hote)
        etapes = {}
        for evenement in apres:
            if evenement.get("etape") in ETAPES_REQUISES:
                etapes[evenement["etape"]] = evenement.get("verdict")
        manquantes = [etape for etape in ETAPES_REQUISES if etapes.get(etape) != "ok"
                      and not (etape == "sante" and etapes.get(etape) in (
                          NON_CONCLUANT, SANS_OBJET))]
        if manquantes:
            raise PreuveManquante("%s : preuve(s) manquante(s) ou en echec : %s"
                                  % (hote, ", ".join(manquantes)))
        sante = next(e for e in reversed(apres) if e.get("etape") == "sante")
        detail = sante.get("detail")
        sans_objet = mention_sans_objet(hote, sante, sha)
        if sans_objet is not None:
            # #9946 : etat attendu (drainage, aucune persona menee) : l'hote
            # reste atteste par installer/redemarrer/controler, la sonde n'a
            # pas d'objet et n'est pas reportee au staging suivant.
            resultat[hote] = {"actif": actif,
                              "etapes": {e: etapes[e] for e in ETAPES_REQUISES},
                              "sante": detail, "sonde": None,
                              "sans_objet": sans_objet,
                              "redemarrage_ts": None}
            continue
        mention = mention_non_concluante(hote, sante, sha)
        if mention is not None:
            # #4126 : ni preuve ni negatif ; l'hote est atteste avec la
            # mention, reportee au staging suivant, sans remise a relire.
            resultat[hote] = {"actif": actif,
                              "etapes": {e: etapes[e] for e in ETAPES_REQUISES},
                              "sante": detail, "sonde": None,
                              "non_concluant": mention,
                              "report": REPORT_NON_CONCLUANT,
                              "redemarrage_ts": None}
            continue
        sonde = preuve_sonde(hote, detail, sha, modes.get(hote, MODE_DEFAUT))
        redemarrages = [e for e in apres
                        if e.get("etape") == "redemarrer" and e.get("verdict") == "ok"]
        redemarrage_ts = redemarrages[-1].get("ts") if redemarrages else None
        if sonde["hote_destinataire"] != hote and not redemarrage_ts:
            raise PreuveManquante(
                "%s : redemarrage non horodate, remise croisee non datable" % hote)
        resultat[hote] = {"actif": actif,
                          "etapes": {e: etapes[e] for e in ETAPES_REQUISES},
                          "sante": detail, "sonde": sonde,
                          "redemarrage_ts": redemarrage_ts}
    # #4126 : une mention ne remplace la preuve que pour un hote ; sans aucune
    # remise reelle, rien ne prouve la chaine (comme --sans-sonde). #9946 : un
    # `sans-objet` est un etat attendu, mais ne prouve pas davantage une remise.
    if all(p.get("sonde") is None for p in resultat.values()):
        raisons = []
        for h, p in sorted(resultat.items()):
            raisons.append("%s : %s" % (
                h, p.get("non_concluant") or p.get("sans_objet") or "sans sonde"))
        raise PreuveManquante(
            "aucune sonde concluante (%s) : activation non prouvee"
            % "; ".join(raisons))
    return resultat, reportes


#: #9623 : etapes d'observation qui ne prouvent pas l'activation et ne
#: doivent jamais borner une preuve (verdict `retard`, pas `ko`).
CONTROLES_VM_ETAPE = "controles-vm"


def controles_vm(evenements: list[dict], hotes=None) -> dict | None:
    """#9623: the root VM controls compared with the deployed commit.

    `staging.sh` traces one `controles-vm` report per host.  The report names,
    per diverging file, the lots whose delivered change still sits in the
    repository and not under `/opt` (the helper walks the file history back to
    the installed copy).  Those lots are **not active** on that host: the
    attestation carries the lot/host/file link, removes them from its per-lot
    proof (`lots`) and says so in the mail, so a lot touching
    `deploy/vm-adapter/remote/**` is never declared done through a stale root
    copy (canon §5).  An incomplete attribution excludes every requested lot
    instead of guessing: an unnamed fix may touch any of them.  Host
    activation itself is not withheld (canon §3): the host does run the
    deployed commit.  Returns None when the launcher of the journal did not
    run the comparison (older checkout), so the attestation schema stays
    unchanged for them.
    """
    retenus = set(hotes) if hotes is not None else None
    hotes_vus = {}
    inactifs: dict[str, dict] = {}
    for evenement in evenements:
        if evenement.get("etape") != CONTROLES_VM_ETAPE:
            continue
        hote = evenement.get("hote")
        if not isinstance(hote, str) or not hote:
            continue
        if retenus is not None and hote not in retenus:
            continue
        rapport = evenement.get("rapport")
        if not isinstance(rapport, dict):
            hotes_vus[hote] = {
                "verdict": "non-concluant",
                "detail": str(evenement.get("detail") or "rapport illisible"),
                "fichiers": {},
                "lots": [],
                "lots_complets": True,
            }
            continue
        fichiers = rapport.get("fichiers") if isinstance(
            rapport.get("fichiers"), dict) else {}
        verdict_hote = str(rapport.get("verdict") or "non-concluant")
        lots_hote = set()
        if verdict_hote == "retard":
            # Only a stale or missing copy hides a delivered fix; under a
            # `non-concluant` read the same files are a doubt, not a lot
            # declared inactive.
            for chemin, fiche in sorted(fichiers.items()):
                if not isinstance(fiche, dict) or fiche.get("verdict") not in (
                        "retard", "manquant"):
                    continue
                for lot in fiche.get("lots") or ():
                    if (not isinstance(lot, str) or not lot.startswith("#")
                            or not lot[1:].isdigit()):
                        continue
                    lots_hote.add(lot)
                    entree = inactifs.setdefault(
                        lot, {"lot": lot, "hotes": [], "fichiers": []})
                    if hote not in entree["hotes"]:
                        entree["hotes"].append(hote)
                    if chemin not in entree["fichiers"]:
                        entree["fichiers"].append(chemin)
        hotes_vus[hote] = {
            "verdict": verdict_hote,
            "detail": str(rapport.get("detail") or ""),
            "fichiers": fichiers,
            "lots": sorted(lots_hote, key=lambda lot: int(lot[1:])),
            "lots_complets": bool(rapport.get("lots_complets", True)),
        }
    if not hotes_vus:
        return None
    verdicts = [fiche["verdict"] for fiche in hotes_vus.values()]
    if "retard" in verdicts:
        verdict = "retard"
    elif "non-concluant" in verdicts:
        verdict = "non-concluant"
    elif all(v == "absent" for v in verdicts):
        verdict = "absent"
    else:
        verdict = "ok"
    return {
        "verdict": verdict,
        "hotes": hotes_vus,
        "lots": sorted(inactifs, key=lambda lot: int(lot[1:])),
        "lots_inactifs": [
            dict(entree, hotes=sorted(entree["hotes"]),
                 fichiers=sorted(entree["fichiers"]))
            for _, entree in sorted(inactifs.items(),
                                    key=lambda item: int(item[0][1:]))],
        "lots_complets": all(fiche["lots_complets"]
                             for fiche in hotes_vus.values()),
    }


def controle_message(row: object, hote: str, sonde: dict, sha: str,
                     apres_ts: object = None) -> dict:
    """Le message de sonde existe, a ete remis, pour cet hote et ce commit.

    Pour une sonde croisee (`hote_destinataire` different de l'hote mesure),
    la remise doit etre posterieure au redemarrage `apres_ts` : c'est elle qui
    prouve que la chaine de l'hote fonctionne apres son activation.
    """
    message = sonde["message"]
    if not row:
        raise PreuveManquante("sonde %s introuvable dans le courrier" % message)
    if row.get("sender") != work.SYSTEM_SENDER:
        raise PreuveManquante("sonde %s : expediteur inattendu" % message)
    if row.get("recipient") != sonde["destinataire"]:
        raise PreuveManquante("sonde %s : destine a %r, pas a %r"
                              % (message, row.get("recipient"), sonde["destinataire"]))
    if not row.get("delivered_ts"):
        raise PreuveManquante("sonde %s : message non remis" % message)
    charge = mail.message_payload(row).get("staging") or {}
    if not isinstance(charge, dict) or charge.get("hote") != hote:
        raise PreuveManquante("sonde %s : message d'un autre hote" % message)
    if not prefixe_du_commit(sha, str(charge.get("sha") or "")):
        raise PreuveManquante("sonde %s : message d'un autre commit" % message)
    if (charge.get("destinataire_hote") or "") != sonde["hote_destinataire"]:
        raise PreuveManquante("sonde %s : hote destinataire inattendu (%r)"
                              % (message, charge.get("destinataire_hote")))
    if sonde["hote_destinataire"] != hote:
        seuil = horodatage(apres_ts)
        if seuil is None:
            raise PreuveManquante("sonde %s : redemarrage de %s non horodate"
                                  % (message, hote))
        livre = row.get("delivered_ts")
        if not isinstance(livre, (int, float)) or isinstance(livre, bool) or livre < seuil:
            raise PreuveManquante(
                "sonde %s : remise a %s anterieure au redemarrage de %s"
                % (message, sonde["hote_destinataire"], hote))
    return sonde


def verifier_remise(conn, hote: str, sonde: dict, sha: str,
                    apres_ts: object = None) -> dict:
    """Relit le message de sonde en base : sans lui, aucune preuve de remise."""
    return controle_message(mail.get(conn, sonde["message"]), hote, sonde, sha,
                            apres_ts)


def verifier_remises(preuve: dict, sha: str) -> None:
    """Relit en base les messages de sonde des hotes prouves."""
    conn = db_mod.connect(config.load())
    try:
        for hote in preuve:
            sonde = preuve[hote]["sonde"]
            if sonde is None:
                continue  # #4126 : sonde non concluante, aucune remise a relire
            apres_ts = (preuve[hote].get("redemarrage_ts")
                        if sonde["hote_destinataire"] != hote else None)
            verifier_remise(conn, hote, sonde, sha, apres_ts)
    finally:
        conn.close()


def emission_cle(sha: str, nom: str, *, partiel: bool = False) -> str:
    """Cle d'emission stable : une par (commit, rapporteur, preuve).

    #10564 : l'attestation partielle a sa propre cle, elle ne peut pas etre
    prise pour la preuve complete ni empecher son courrier.
    """
    suffixe = ":partiel" if partiel else ""
    return "%s:%s%s" % (sha[:12], nom, suffixe)


def deja_emis(nom: str, cle: str) -> int | None:
    """Id du signal de cette clé, ou None si son absence est prouvée.

    #4180 : la recherche filtre en base sur le destinataire, l'expéditeur
    système et la clé, sans fenêtre sur l'historique. Elle retrouve aussi un
    dépôt ancien après une erreur d'écriture des marques. Toute erreur de
    lecture se propage : l'appelant garde alors l'émission ambiguë sans renvoi.
    """
    conn = db_mod.connect(config.load())
    try:
        return mail.staging_emission(conn, nom, work.SYSTEM_SENDER, cle)
    finally:
        conn.close()


def ecrire_attestation(chemin: Path, attestation: dict) -> None:
    """Ecrit l'attestation en place (temporaire unique 0600 + remplacement),
    lisible du seul proprietaire."""
    chemin.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    donnees = json.dumps(attestation, ensure_ascii=False, indent=2) + "\n"
    # mkstemp cree le fichier en 0600 des l'ouverture et sous un nom unique :
    # aucune fenetre ou le contenu est lisible par un autre (avis R1 N1).
    fd, temporaire = tempfile.mkstemp(prefix=chemin.name + ".", suffix=".tmp",
                                      dir=str(chemin.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as flux:
            flux.write(donnees)
            flux.flush()
            os.fsync(flux.fileno())
        os.chmod(temporaire, 0o600)
        os.replace(temporaire, chemin)
    except BaseException:
        try:
            os.unlink(temporaire)
        except OSError:
            pass
        raise


def attestation_partagee(attestation: dict) -> dict:
    """La preuve compacte deposee dans le journal du mesh (#3981).

    Le fichier local reste la preuve complete et l'etat d'emission ; l'evenement
    partage ne porte que ce que `release_cutoff` et `staging_pending` relisent
    d'un autre hote : commit, date, hotes actifs, reportes, lots. Le detail de
    sante (rapport de sonde, journal) et les marques d'emission restent locaux.
    #9946 : la mention compacte `sans_objet` (motif explique) est partagee avec
    l'hote, et la carte de premier niveau la reprend pour que la lecture d'un
    autre hote distingue un etat attendu d'un non-concluant a reprendre.
    """
    hotes = {}
    for hote, preuve in (attestation.get("hotes") or {}).items():
        if not isinstance(preuve, dict):
            continue
        compacte = {"actif": preuve.get("actif")}
        if isinstance(preuve.get("etapes"), dict):
            compacte["etapes"] = preuve["etapes"]
        if preuve.get("non_concluant"):
            compacte["non_concluant"] = preuve["non_concluant"]
        if preuve.get("sans_objet"):
            compacte["sans_objet"] = preuve["sans_objet"]
        hotes[hote] = compacte
    partage = {
        "schema": attestation.get("schema"),
        "cle": attestation.get("cle"),
        "date": attestation.get("date"),
        "sha": attestation.get("sha"),
        "sha_court": attestation.get("sha_court"),
        "hotes": hotes,
        "reportes": attestation.get("reportes") or {},
        "non_concluants": attestation.get("non_concluants") or {},
        "sans_objet": attestation.get("sans_objet") or {},
        "lots": attestation.get("lots") or [],
        #: #9623 : la preuve par lot se lit avec son exclusion.  Un lot absent
        #: de `lots` n'est pas actif (copie root ancienne) ; `lots_demandes`
        #: garde la demande du staging pour le diagnostic et le courrier.
        "lots_demandes": attestation.get("lots_demandes") or [],
        "lots_inactifs": attestation.get("lots_inactifs") or [],
        "rapporteurs": attestation.get("rapporteurs") or [],
    }
    if attestation.get("partiel"):
        partage["partiel"] = True
    if "non_attestes" in attestation:
        partage["non_attestes"] = attestation["non_attestes"]
    if attestation.get("reveilles"):
        partage["reveilles"] = list(attestation["reveilles"])
    if "vm_adapter" in attestation:
        partage["vm_adapter"] = attestation["vm_adapter"]
    if attestation.get("controles_vm"):
        #: #9623 : la preuve des copies root reste lisible des autres hotes
        #: (alerte `vm_checks_stale`) sans ssh ni fichier local.
        partage["controles_vm"] = attestation["controles_vm"]
    if attestation.get("retour_automatique"):
        partage["retour_automatique"] = attestation["retour_automatique"]
    return partage


def enregistrer_attestation(attestation: dict) -> int:
    """Depose la preuve partagee (deja compacte) dans `ameesh_events` ; son id.

    L'evenement est append-only et se relit de tout hote qui a la base : sans
    lui, une attestation ecrite sur `HOTE_OUTILS` (staging lance depuis une VM)
    resterait invisible du poste qui fait la coupure. Un echec de depot ne
    remet pas en cause le deploiement : l'attestation locale est deja ecrite,
    l'appelant rend le code 4 et une relance reconcilie le courrier.
    """
    conn = db_mod.connect(config.load())
    try:
        return storage.of(conn).events.record(
            EVENEMENT_TYPE, "staging:%s" % attestation["sha"],
            EVENEMENT_PROJET, attestation)
    finally:
        conn.close()


def demander_reveils(attestation: dict, *, conn=None, cfg=None) -> list[dict]:
    """Demande le reveil de rattrapage des VM burst reveillees non verifiees.

    #10564 : la sequence a vu la preuve d'arret disparaitre avant ou pendant
    son deroulement ; l'hote est reporte `burst idle-drained` dans une preuve
    PARTIELLE et n'a ete ni verifie ni mis a jour. Apres l'attestation, une
    demande `staging.wake` durable est creee pour chacun (l'executeur elu la
    consomme des que rien ne tourne plus) : meme si l'adaptateur a deja fini
    son retour sur l'ancien runtime, le rattrapage a lieu.
    """
    from ameesh import staging_wake
    sha = str(attestation.get("sha") or "").lower()
    reveilles = list(attestation.get("reveilles") or [])
    if not reveilles:
        return []
    reportes = attestation.get("reportes") or {}
    propre = conn is None
    if propre:
        cfg = config.load()
        conn = db_mod.connect(cfg)
    try:
        resultats = []
        evenement = attestation.get("evenement_id")
        for hote in reveilles:
            detail = reportes.get(hote) if isinstance(reportes, dict) else None
            raison = (str(detail.get("raison") or "")
                      if isinstance(detail, dict) else "")
            cible = {"sha": sha, "raison": raison}
            if isinstance(evenement, int) and not isinstance(evenement, bool):
                cible["event_id"] = evenement
            resultats.append(staging_wake.ensure_request(
                conn, cfg, hote, cible, allow_busy=True))
        return resultats
    finally:
        if propre:
            conn.close()


#: Etats de workflow qui ne sont plus « actifs » pour le signal de staging :
#: un lot promu a deja ete rendu actif, un lot ferme n'attend plus rien
#: (canon §5 : fait = actif en staging).
LOTS_CLOS = ("promoted", "closed")


def porteurs_actifs(lots) -> set[str]:
    """#10017 : les agents qui portent encore un lot actif de ce staging.

    Un lot fusionne mais pas encore promu attend le signal (canon §5) : son
    porteur est reveille. Un lot deja promu ou ferme, ou un lot illisible,
    ne reveille personne. Une base injoignable propage l'erreur : l'appelant
    garde alors l'urgence d'avant, pour ne pas perdre le geste.

    #10609 : un porteur de paquet (`integration/paquet*`) n'attend aucun geste
    de son pilote a l'activation : ses membres sont les lots actifs, leurs
    porteurs sont reveilles ; le pilote recoit le courrier en info.
    """
    from ameesh import packet_composition, work_lifecycle
    noms = set()
    if not lots:
        return noms
    conn = db_mod.connect(config.load())
    try:
        for lot in lots:
            try:
                item = work.get_brief(conn, int(lot))
            except (TypeError, ValueError):
                continue
            if not item:
                continue
            if work_lifecycle.phase(item) in LOTS_CLOS:
                continue
            if packet_composition.is_carrier(branch=str(item.get("branch") or ""),
                                             title=str(item.get("title") or "")):
                continue
            nom = str(item.get("assignee") or "").strip()
            if nom:
                noms.add(nom)
    finally:
        conn.close()
    return noms


def envoyer(dest: str, corps: str, charge: dict, *, urgent: bool = True) -> int:
    """Un courrier signale comme evenement de staging.

    Urgent (reveil immediat, sans fenetre de regroupement) seulement quand le
    destinataire porte un lot actif de ce staging (#10017) ; sinon il reste
    lisible a son tour suivant (`info`). Une seule voie d'envoi, comme le
    courrier d'echec de staging.sh."""
    charge_utile = {"staging_actif": charge}
    charge_utile["urgent" if urgent else "info"] = True
    conn = db_mod.connect(config.load())
    try:
        return mail.send(conn, work.SYSTEM_SENDER, dest, corps, kind="event",
                         payload=charge_utile)
    finally:
        conn.close()


def rapport_worker(sha):
    """#8547: read-only evidence; deployment never runs the privileged worker."""
    conn = None
    try:
        from ameesh import staging_watch
        cfg = config.load()
        conn = db_mod.connect(cfg)
        return staging_watch.vm_adapter_report(conn, cfg=cfg, sha=sha, now=time.time())
    except Exception as exc:
        return {"state": "reporte", "sha": sha,
                "detail": "preuve worker illisible: %s: %s"
                          % (type(exc).__name__, exc)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def corps_courrier(attestation: dict, chemin: Path, *, now=None) -> str:
    reportes = attestation.get("reportes") or {}
    non_attestes = attestation.get("non_attestes") or {}
    partiel = bool(attestation.get("partiel"))
    if partiel:
        entete = ("Staging partiel : commit %s, actif sur %d hotes ; "
                  "%d reporte(s) ; %d non atteste(s)." % (
                      attestation["sha"][:9], len(attestation["hotes"]),
                      len(reportes), len(non_attestes)))
    else:
        entete = "Staging actif : commit %s, installe ET actif sur %d hotes." % (
            attestation["sha"][:9], len(attestation["hotes"]))
        if reportes:
            entete = "Staging actif : commit %s, installe ET actif sur %d hotes ; %d reporte(s)." % (
                attestation["sha"][:9], len(attestation["hotes"]), len(reportes))
    lignes = [entete, ""]
    if attestation.get("retour_automatique"):
        lignes[1:1] = ["Retour automatique %s (--sans-retour, #4616)."
                       % attestation["retour_automatique"]]
    for hote, preuve in sorted(attestation["hotes"].items()):
        sonde = preuve.get("sonde") or {}
        detail = ""
        if sonde:
            via = ""
            if sonde.get("hote_destinataire") != hote:
                via = " (via %s)" % sonde.get("hote_destinataire")
            detail = " — sonde %s remise a %s en %ss%s" % (
                sonde.get("message"), sonde.get("destinataire"),
                sonde.get("delai_s"), via)
        if preuve.get("non_concluant"):
            detail = " — %s ; reportee au %s" % (
                preuve["non_concluant"], preuve.get("report") or REPORT_NON_CONCLUANT)
        elif preuve.get("sans_objet"):
            # #9946 : etat attendu, rien a reprendre au staging suivant.
            detail = " — %s ; sans objet, non reportee" % preuve["sans_objet"]
        lignes.append("- %s : actif %s (%s)%s"
                      % (hote, preuve["actif"][:9],
                         ", ".join("%s %s" % (e, (preuve.get("etapes") or {}).get(e, "ok"))
                                   for e in ETAPES_REQUISES), detail))
    for hote, detail in sorted(reportes.items()):
        raison = (detail or {}).get("raison") or "absent"
        rappel = "mise a jour a son retour, jamais en dessous"
        if rappel not in raison:
            raison += " ; " + rappel
        lignes.append("- %s : REPORTE — %s" % (hote, raison))
    if attestation.get("reveilles"):
        lignes.append("Hotes burst en reveil non verifies (mise a jour demandee "
                      "au staging suivant) : %s"
                      % ", ".join(attestation["reveilles"]))
    for hote, detail in sorted(non_attestes.items()):
        if not isinstance(detail, dict):
            detail = {"raison": str(detail)}
        etat = str(detail.get("etat") or "non-atteste")
        libelle = "KO" if etat == "ko" else "NON ATTESTE"
        lignes.append("- %s : %s — %s" % (
            hote, libelle, detail.get("raison") or "raison inconnue"))
    if HOTE_SERVEUR in reportes:
        # #10017 : le serveur sans acces root ne se rattrape pas tout seul ;
        # ce courrier est le seul du staging, il porte donc le geste.
        lignes += [
            "",
            "Serveur sans acces root (%s) : le staging ne peut pas l'installer."
            " Geste de rattrapage root de l'avatar apres chaque coupure, puis"
            " `ameesh release catchup` (procedure : docs/DEPLOIEMENT-HOTE-AGENTS.md,"
            " « Serveur sans acces root »)." % HOTE_SERVEUR,
        ]
    worker = attestation.get("vm_adapter")
    if worker:
        lignes.append("- VM adapter : %s — instantane du staging a %s ; "
                      "etat courant : `ameesh alerts` (vm_adapter_drift) ; "
                      "runtime %s ; installe %s ; version %s ; %s" % (
            worker["state"].upper(), attestation.get("date") or "date inconnue",
            worker.get("running") or "inconnu",
            worker.get("installed") or "inconnu", worker.get("version") or "inconnue",
            worker.get("detail") or "preuve runtime et canon conforme"))
        if worker["state"] != "rattrape":
            # #9941 : nommer l'etiquette du commit staging quand elle existe ;
            # « attend tag » ne vaut que pour une tete non etiquetee.
            tag = worker.get("tag")
            if tag:
                # #9987 : le geste disponible au bureau est R3, pas l'outil
                # de rattrapage tant qu'il n'est pas posé.
                # #10000 : R3 expire le 01/02/2027 00:00 UTC (#10401) ; après,
                # nommer le repli (feu root de l'owner en séance), jamais un
                # geste expiré.
                # #11110 : outil posé (sonde du worker) : le prescrire avec
                # l'étiquette et le commit, R3 en repli.
                lignes.append("  taguée %s : %s ; "
                              "jamais en dessous."
                              % (tag, vm_adapter.catchup_guidance(
                                  tag, worker.get("sha"),
                                  posed=worker.get("catchup"), now=now,
                                  automatic=worker.get("automatic_catchup"))))
            else:
                lignes.append("  Rattrapage au bureau par mecanisme autorise ; "
                              "sans tag : en retard, attend tag ; jamais en dessous.")
    controles = attestation.get("controles_vm")
    if controles:
        #: #9623 : les copies root ne suivent pas le staging ; le dire dans la
        #: preuve et nommer le geste. L'activation de l'HOTE n'est pas retenue
        #: (canon §3), mais les lots dont le correctif est dans la copie
        #: ancienne ne sont pas actifs (canon §5).
        lignes.append("- Contrôles VM (/opt/ameesh-vm-adapter) : %s"
                      % controles.get("verdict"))
        for hote, fiche in sorted((controles.get("hotes") or {}).items()):
            if fiche.get("verdict") == "ok":
                continue
            lignes.append("  - %s : %s — %s" % (
                hote, fiche.get("verdict"), fiche.get("detail") or "sans detail"))
        inactifs = [entree for entree in (controles.get("lots_inactifs") or ())
                    if isinstance(entree, dict) and entree.get("lot")]
        if inactifs:
            lignes.append("  Lots NON actifs tant que la copie root n'est pas "
                          "reposee (ne pas les declarer faits, canon §5) :")
            for entree in inactifs:
                lignes.append("  - %s : hote(s) %s ; %s" % (
                    entree["lot"], ", ".join(entree.get("hotes") or ["?"]),
                    ", ".join(entree.get("fichiers") or ["fichier inconnu"])))
            if not controles.get("lots_complets", True):
                lignes.append("  (liste incomplete : un correctif de la copie "
                              "ancienne n'est pas attribue a un lot ; aucun lot "
                              "touchant ces fichiers n'est actif tant que la copie "
                              "reste en retard)")
        if controles.get("verdict") == "retard":
            lignes.append("  Tant que la copie root est en retard, aucun lot "
                          "touchant ces fichiers n'est actif (canon §5).")
        if controles.get("verdict") in ("retard", "non-concluant"):
            lignes.append("  Geste root attendu (bureau) : reposer les fichiers "
                          "/opt/ameesh-vm-adapter et son venv cible depuis le "
                          "commit deploye (pose-AG1-vm-operator.sh, etape 2 du "
                          "README vm-adapter), puis verifier le recu de sante ; "
                          "l'activation des hotes n'est pas retenue.")
    demandes = attestation.get("lots_demandes") or []
    exclus = attestation.get("lots_inactifs") or []
    if demandes:
        #: #9623 : `lots` est la preuve par lot (actifs seulement).  Un lot
        #: demande mais absent de la preuve est nomme ici : la copie root
        #: ancienne, ou une liste d'attribution incomplete, l'a exclu.
        texte = ", ".join("#%s" % lot for lot in attestation["lots"]) or "aucun"
        lignes += ["", "Lots actifs : %s" % texte]
        if exclus:
            lignes.append("Lots NON actifs (copie root ancienne ou liste "
                          "incomplete) : %s"
                          % ", ".join("#%s" % lot for lot in exclus))
    lignes += ["", "Preuves : journal %s ; attestation %s"
               % (attestation["journal"], chemin),
               "Aucune cloture automatique : reprends ta verification apres "
               "deploiement et clos le lot selon tes regles."]
    return "\n".join(lignes)


def analyseur() -> argparse.ArgumentParser:
    """L'analyseur d'options, construit a part pour que l'aide soit testable
    (un `%` nu dans un help casse `add_argument` a partir de Python 3.13)."""
    parser = argparse.ArgumentParser(description="attestation staging actif (#1323)")
    parser.add_argument("--journal", required=True, help="journal JSONL de la sequence")
    parser.add_argument("--sha", required=True, help="commit vise par la sequence")
    parser.add_argument("--depuis", required=True,
                        help="debut de l'execution (ISO UTC, AAAA-MM-JJTHH:MM:SSZ)")
    parser.add_argument("--hote", action="append", default=[], metavar="NOM=SHA_ACTIF",
                        help="commit relu actif sur l'hote apres la sequence")
    parser.add_argument("--absent", action="append", default=[], metavar="NOM=RAISON",
                        help="hote reporte (manaty-mesh-1 ou pc-smichea ; une trace %s/%s"
                             " est exigee)" % (ETAPE_ABSENCE, VERDICT_ABSENCE))
    parser.add_argument("--mode", action="append", default=[], metavar="NOM=MODE",
                        help="mode de l'hote (%s ; defaut %s)"
                             % (", ".join(MODES), MODE_DEFAUT))
    parser.add_argument("--partiel", action="store_true",
                        help="attestation partielle des seuls hotes actifs (#10564)")
    parser.add_argument("--reveille", action="append", default=[], metavar="NOM",
                        help="VM burst reportee dont la preuve d'arret est perdue "
                             "(reveil en cours, non verifiee ; #10564)")
    parser.add_argument("--non-atteste", action="append", default=[],
                        metavar="NOM=RAISON",
                        help="hote canonique hors sequence partielle, non atteste")
    parser.add_argument("--ko", action="append", default=[], metavar="NOM=RAISON",
                        help="hote canonique en echec dans une sequence partielle")
    parser.add_argument("--lot", action="append", default=[], help="lot concerne")
    parser.add_argument("--rapporteur", action="append", default=[],
                        help="agent a reveiller (repete)")
    parser.add_argument("--sans-sonde", action="store_true",
                        help="sequence sans sonde de remise reelle : activation non prouvee")
    parser.add_argument("--sans-retour", action="store_true",
                        help="sequence sans retour automatique (#4616) : mention dans l'attestation")
    parser.add_argument("--etat-dir", default=str(ETAT_DEFAUT))
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = analyseur()
    args = parser.parse_args(argv)

    actifs = {}
    for entree in args.hote:
        nom, _, valeur = entree.partition("=")
        if not nom or not valeur:
            parser.error("--hote attend NOM=SHA_ACTIF (recu : %s)" % entree)
        actifs[nom] = valeur
    absents = {}
    for entree in args.absent:
        nom, _, valeur = entree.partition("=")
        if not nom or not valeur.strip():
            parser.error("--absent attend NOM=RAISON (recu : %s)" % entree)
        absents[nom] = valeur.strip()
    modes = {}
    for entree in args.mode:
        nom, _, valeur = entree.partition("=")
        if not nom or valeur not in MODES:
            parser.error("--mode attend NOM=%s (recu : %s)"
                         % ("|".join(MODES), entree))
        if nom not in actifs:
            parser.error("--mode : hote inconnu « %s » (declarer --hote)" % nom)
        modes[nom] = valeur
    declares_non_attestes = {}
    for option, etat, valeur_attendue in (
            (args.non_atteste, "non-atteste", "--non-atteste"),
            (args.ko, "ko", "--ko")):
        for entree in option:
            nom, _, valeur = entree.partition("=")
            if not nom or not valeur.strip():
                parser.error("%s attend NOM=RAISON (recu : %s)"
                             % (valeur_attendue, entree))
            if nom in declares_non_attestes:
                parser.error("%s : hote deja declare non atteste « %s »"
                             % (valeur_attendue, nom))
            declares_non_attestes[nom] = {"raison": valeur.strip(), "etat": etat}
    sha = args.sha.strip().lower()
    if not sha:
        parser.error("--sha vide")
    if not DEPUIS_RE.match(args.depuis):
        parser.error("--depuis attend un instant ISO UTC (AAAA-MM-JJTHH:MM:SSZ)")
    journal = Path(args.journal)
    partiel = bool(args.partiel)
    reveilles = sorted(set(args.reveille))

    try:
        if args.sans_sonde:
            raise PreuveManquante(
                "sante sans sonde de remise reelle : activation non prouvee")
        evenements = lire_journal(journal, args.depuis)
        non_attestes = non_attestes_partiel(actifs, absents,
                                            declares_non_attestes,
                                            partiel=partiel,
                                            reveilles=reveilles)
        preuve, reportes = preuves(evenements, sha, actifs, modes, absents,
                                   partiel=partiel,
                                   non_attestes=non_attestes,
                                   reveilles=reveilles)
        controles = controles_vm(evenements, set(preuve))
        try:
            verifier_remises(preuve, sha)
        except PreuveManquante:
            raise
        except Exception as exc:  # noqa: BLE001 — la base porte la preuve de remise
            raise PreuveManquante("base du courrier injoignable : %s" % exc)
    except PreuveManquante as exc:
        print("signal actif NON emis : %s" % exc, file=sys.stderr)
        return 3

    #: #9623 : un lot dont le correctif est reste dans une copie root ancienne
    #: n'est pas actif (canon §5), meme si le commit de l'hote l'est (canon §3).
    #: La preuve par lot (`lots`) ne le porte donc pas ; `lots_inactifs` le
    #: nomme.  Liste d'attribution incomplete : aucun lot demande ne peut etre
    #: prouve actif, un correctif non attribue peut toucher n'importe lequel.
    lots_demandes = sorted(set(args.lot))
    lots_inactifs: set[str] = set()
    if controles is not None:
        for entree in controles.get("lots_inactifs") or ():
            if not isinstance(entree, dict):
                continue
            lot = str(entree.get("lot") or "")
            if lot.startswith("#") and lot[1:].isdigit():
                if lot[1:] in lots_demandes:
                    lots_inactifs.add(lot[1:])
        if (controles.get("verdict") == "retard"
                and not controles.get("lots_complets", True)):
            lots_inactifs.update(lots_demandes)
    lots_actifs = [lot for lot in lots_demandes if lot not in lots_inactifs]

    etat_dir = Path(args.etat_dir)
    chemin = etat_dir / ("actif-%s%s.json" % (
        sha[:12], "-partiel" if partiel else ""))
    ancienne = {}
    if chemin.exists():
        try:
            ancienne = json.loads(chemin.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ancienne = {}
    notifies = dict(ancienne.get("notifies") or {})
    emissions = dict(ancienne.get("emissions") or {})
    attestation = {
        "schema": SCHEMA,
        "cle": "%s-%dhotes%s%s" % (
            sha[:12], len(preuve),
            ("-%dreporte" % len(reportes)) if reportes else "",
            "-partiel" if partiel else ""),
        "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sha": sha,
        "sha_court": sha[:9],
        "journal": str(journal),
        "hotes": preuve,
        "vm_adapter": rapport_worker(sha),
        "reportes": reportes,
        #: #4126 : hotes attestes sans preuve de remise, sonde a reprendre
        "non_concluants": {h: p["non_concluant"] for h, p in sorted(preuve.items())
                           if p.get("non_concluant")},
        #: #9946 : hotes sans sonde pour un motif attendu (drainage, aucune
        #: persona menee) : consigne une fois, jamais reporte au staging suivant.
        "sans_objet": {h: p["sans_objet"] for h, p in sorted(preuve.items())
                       if p.get("sans_objet")},
        "lots": lots_actifs,
        #: #9623 : la demande et l'exclusion restent lisibles separement ; un
        #: consommateur qui exige une preuve par lot ne voit que `lots`.
        "lots_demandes": lots_demandes,
        "lots_inactifs": sorted(lots_inactifs,
                                key=lambda lot: int(lot) if lot.isdigit() else 0),
        "rapporteurs": sorted(set(args.rapporteur)),
        "notifies": notifies,
        #: emissions en cours : cle ecrite AVANT l'envoi, pour reconcilier
        #: une relance apres une erreur d'ecriture posterieure a l'envoi.
        "emissions": emissions,
        "cloture": "aucune : verification apres deploiement par le rapporteur",
    }
    if partiel:
        #: #10564 : preuve partielle explicite : les hotes actifs sont prouves,
        #: les autres sont nommes (reportes ou non attestes) ; elle n'est
        #: jamais lue comme une preuve complete (release_cutoff la rejette).
        attestation["partiel"] = True
        attestation["non_attestes"] = non_attestes
        if reveilles:
            attestation["reveilles"] = reveilles
    if controles is not None:
        #: #9623 : preuve que les copies root de l'adaptateur VM suivent (ou
        #: non) le commit deploye ; absente d'un ancien journal.
        attestation["controles_vm"] = controles
    if args.sans_retour:
        #: #4616 : sequence menee avec --sans-retour (migration non additive)
        attestation["retour_automatique"] = RETOUR_DESACTIVE

    # #10017 : un seul critere d'urgence, calcule une fois sur les lots
    # attestes. Une lecture impossible garde l'urgence d'avant : on ne perd
    # pas le geste sur un doute de base.
    try:
        porteurs = porteurs_actifs(attestation["lots"])
    except Exception as exc:  # noqa: BLE001 — l'urgence d'avant reste le repli
        porteurs = None
        print("porteurs de lots illisibles, courrier urgent a tous : %s" % exc,
              file=sys.stderr)
    echecs = []
    ambigus = []
    for nom in attestation["rapporteurs"]:
        if nom in notifies:
            continue
        cle = emission_cle(sha, nom, partiel=partiel)
        # une marque d'emission deja durable signifie qu'une tentative
        # anterieure n'a pas enregistre son resultat : elle est PRESERVEE
        # telle quelle, jamais reinitialisee (avis R1 B3).
        if not emissions.get(nom):
            emissions[nom] = {"cle": cle, "ts": attestation["date"]}
            try:
                # la cle doit etre durable AVANT l'envoi : sinon un arret entre
                # l'envoi et la sauvegarde des marques produirait un doublon.
                ecrire_attestation(chemin, attestation)
            except OSError as exc:
                emissions.pop(nom, None)
                echecs.append(nom)
                print("cle d'emission non ecrite pour %s (aucun envoi) : %s"
                      % (nom, exc), file=sys.stderr)
                continue
        try:
            deja = deja_emis(nom, cle)
        except Exception as exc:  # noqa: BLE001 — sans relecture, absence non prouvee
            # la relecture a echoue (base injoignable, erreur de lecture), donc
            # l'absence du depot n'est pas prouvee. La marque durable reste ambigue et le
            # relais operateur verifie le depot avant toute relance (code 5,
            # libelle « ambigu », comme annonce par la doc et la docstring).
            ambigus.append(nom)
            print("emission ambigue pour %s, aucun renvoi "
                  "(relecture impossible, relais operateur) : %s"
                  % (nom, exc), file=sys.stderr)
            continue
        if deja is not None:
            notifies[nom] = {"ts": attestation["date"], "message": deja,
                             "cle": cle, "reconcilie": True}
            emissions.pop(nom, None)
            continue
        try:
            charge = {"sha": sha, "hotes": sorted(preuve),
                      "reportes": sorted(reportes),
                      "lots": attestation["lots"], "emission": cle,
                      # #10257 : l'alerte `vm_adapter_drift` du meme
                      # commit lit cet etat et ne refait pas de courrier.
                      "vm_adapter": (attestation.get("vm_adapter")
                                     or {}).get("state")}
            if partiel:
                charge["partiel"] = True
                charge["non_attestes"] = sorted(non_attestes)
                if reveilles:
                    charge["reveilles"] = sorted(reveilles)
            message = envoyer(nom, corps_courrier(attestation, chemin,
                                                  now=time.time()),
                              charge,
                              urgent=porteurs is None or nom in porteurs)
        except Exception as exc:  # noqa: BLE001 — le signal durable reste ecrit
            echecs.append(nom)
            print("courrier non remis a %s : %s" % (nom, exc), file=sys.stderr)
            continue
        notifies[nom] = {"ts": attestation["date"], "message": message, "cle": cle}
        emissions.pop(nom, None)

    try:
        ecrire_attestation(chemin, attestation)
    except OSError as exc:
        print("attestation non ecrite (%s) : %s" % (chemin, exc), file=sys.stderr)
        return CODE_ECHEC
    try:
        evenement_id = enregistrer_attestation(attestation_partagee(attestation))
    except Exception as exc:  # noqa: BLE001 — la preuve locale reste ecrite
        # le fichier local est la preuve de ce lancement ; sans l'evenement
        # partage, un autre hote ne peut pas la lire (#3981). Relancer le meme
        # commit reessaie le depot sans renvoyer un courrier deja depose.
        print("attestation non partagee (journal du mesh) : %s" % exc,
              file=sys.stderr)
        return CODE_ECHEC
    #: #9845 : le fichier local nomme l'evenement partage qu'il est. Sans ce
    #: lien, a date egale, la vue d'activation garde la preuve locale (jamais
    #: effacee par une relecture) plutot que de supposer l'identite.
    if isinstance(evenement_id, int):
        attestation["evenement_id"] = evenement_id
        try:
            ecrire_attestation(chemin, attestation)
        except OSError as exc:
            print("identifiant d'evenement non reporte dans %s : %s"
                  % (chemin, exc), file=sys.stderr)
    reveils_rate = False
    if partiel and reveilles:
        try:
            demandes = demander_reveils(attestation)
            for hote, resultat in zip(reveilles, demandes):
                etat = (resultat or {}).get("state")
                if etat not in ("requested", "pending", "done"):
                    reveils_rate = True
                    print("reveil staging non demande pour %s : %s"
                          % (hote, etat or "resultat illisible"),
                          file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 — l'attestation reste la preuve
            reveils_rate = True
            print("reveil staging non demande pour %s : %s"
                  % (", ".join(reveilles), exc), file=sys.stderr)
    if args.json:
        print(json.dumps(attestation, ensure_ascii=False))
    else:
        print("staging actif : %s sur %d hotes%s (attestation %s)"
              % (sha[:9], len(preuve),
                 (" (%d reporte(s))" % len(reportes)) if reportes else "", chemin))
        if attestation["rapporteurs"]:
            print("rapporteurs : %s" % ", ".join(
                "%s%s" % (nom, "" if nom in notifies else " (non remis)")
                for nom in attestation["rapporteurs"]))
    if ambigus:
        return CODE_AMBIGU
    return CODE_ECHEC if echecs or reveils_rate else 0


if __name__ == "__main__":
    sys.exit(main())
