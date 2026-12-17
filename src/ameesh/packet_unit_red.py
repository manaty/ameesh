# SPDX-License-Identifier: AGPL-3.0-only
"""#5971 : mémoire bornée des sources retirées pour tests par unité rouges.

Une note sur le lot survit au porteur et au clone du composeur. La première
note d'une source/cible/base donne au plus deux heures d'exclusion ; les
retraits répétés sur la même base ne renouvellent pas cette borne. Le courrier
reste unique par source/cible, même si la base change. Une source neuve
ou une nouvelle tête de la cible est admise immédiatement. Les non-concluants ne passent pas par ce chemin :
paquet-auto ne les retire pas (§3). La borne protège aussi contre un rouge
initialement attribué au code qui se révèle ensuite instable ou lié au banc.

La cible est normalisée (`origin/main`, `refs/heads/main` et `main` nomment
`main`) à l'écriture comme à la comparaison : une note écrite avec une cible
préfixée n'est jamais une exclusion muette.

#9944 : le rouge d'unité attribué au lot seul ne laisse plus le lot en
`validated` ; `return_to_build` le renvoie en build avec sa cause, sans boucle
d'auteur (`package_exclusion`). L'instable, le rouge de la base et l'unité
innocente ne sont jamais retirés : ils n'arrivent donc pas à ce retour.

#10751 : le retour ne vaut que pour le gel rougi. Un rouge tardif sur un
ancien gel (auto-regel entre la composition et le retrait, #10748) garde la
mémoire et le retrait de l'ancienne source, mais laisse la nouvelle tête en
revue : la comparaison et le déplacement se font sous le verrou de la ligne,
que le gel prend aussi.
"""
from __future__ import annotations

import datetime
import json
import re
import time

PREFIX = 'packet-unit-red: '
PATTERN = '^' + re.escape(PREFIX)
#: #9944 : la note du retour automatique en build, posée sur le lot même.
RETURN_PREFIX = 'unité rouge (#9944) : '
#: #10751 : la note du rouge tardif sur un gel remplacé, sans déplacement.
STALE_PREFIX = 'unité rouge sur un gel remplacé (#10751) : '
#: #10751 : le motif rendu quand le gel du lot n'est plus la source rougie.
STALE_WHY = 'gel périmé'
#: Le tic paquet-horaire passe toutes les dix minutes, mais un porteur ouvert
#: retient la composition suivante ; sa ci-full dure environ une heure (jobs
#: bornés à soixante minutes), puis le tic suivant compose. Deux heures
#: couvrent ce cycle — CI, tic de fermeture, tic de composition — avec une
#: marge, sans exclure indéfiniment un rouge instable.
EXCLUSION_S = 2 * 3600
#: Mêmes préfixes que `merge_queue._remote_branch`, dont `packet_candidates`
#: normalise déjà la cible des candidats.
TARGET_PREFIXES = ('refs/heads/', 'refs/remotes/origin/', 'origin/')


def normalize_target(target):
    """La branche nommée par `target` : `origin/main`, `refs/heads/main`,
    `refs/remotes/origin/main` et `main` nomment tous `main`."""
    text = target if isinstance(target, str) else ''
    for prefix in TARGET_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def read_note(note):
    if not isinstance(note, str) or not note.startswith(PREFIX):
        return None
    try:
        value = json.loads(note[len(PREFIX):])
    except ValueError:
        return None
    if not isinstance(value, dict) or not re.fullmatch('[0-9a-f]{40}', str(value.get('source', ''))):
        return None
    if not isinstance(value.get('target'), str) or not value['target']:
        return None
    if not isinstance(value.get('tests'), list) or not all(isinstance(t, str) for t in value['tests']):
        return None
    if 'base' in value and (not isinstance(value['base'], str)
                            or not re.fullmatch('[0-9a-f]{40}', value['base'])):
        return None
    value['target'] = normalize_target(value['target'])
    if not value['target']:
        return None
    return value


def note(source, target, tests, *, base=None):
    value = dict(source=source, target=normalize_target(target), tests=list(tests))
    if base is not None:
        if not isinstance(base, str) or not re.fullmatch('[0-9a-f]{40}', base):
            raise ValueError('invalid unit-red target base')
        value['base'] = base
    text = PREFIX + json.dumps(value, sort_keys=True)
    if read_note(text) is None:
        raise ValueError('invalid unit-red source, target or tests')
    return text


def apply(candidates, events, *, now=None, base=None):
    """Retire les sources identiques ; aucune écriture ni consommation au tic."""
    now = time.time() if now is None else now
    first = {}
    for event in events:
        value = read_note(event.get('note'))
        stamp = event.get('created_ts')
        if value is None or not isinstance(stamp, (int, float)):
            continue
        key = (int(event['work_item_id']), value['source'], value['target'], value.get('base'))
        if key not in first or stamp < first[key][0]:
            first[key] = (stamp, value)
    for entry in candidates:
        identity = (entry['work_item'], entry.get('source'),
                    normalize_target(entry.get('target')))
        prior = first.get((*identity, base)) or first.get((*identity, None))
        if not entry.get('ready') or prior is None:
            continue
        stamp, value = prior
        if now >= stamp + EXCLUSION_S:
            continue
        until = datetime.datetime.fromtimestamp(
            stamp + EXCLUSION_S, datetime.timezone.utc).strftime('%H:%M UTC')
        entry['ready'] = False
        entry['causes'].append(dict(
            code='unit-tests-red', detail='exclu jusqu’à %s (rouge : %s) ; corriger puis regeler '
            'ou réessayer sur une nouvelle tête de la cible'
            % (until, ', '.join(value['tests'][:3]) or 'module non nommé'),
            source=value['source'], until_ts=stamp + EXCLUSION_S))


def remember(db, lot, source, target, tests, *, actor='', base=None):
    """Une note par source/cible/base, une notification par source/cible.

    Rend True seulement si le premier courrier doit être envoyé ; False peut
    accompagner une nouvelle note sur une autre base. Le verrou du lot couvre
    la déduplication de ces deux identités.

    Lecture ciblée de tout l'historique des marqueurs : work show est limité
    aux cent derniers événements et ne suffit pas pour cette déduplication.
    """
    from . import storage, work
    text = note(source, target, tests, base=base)
    with db.transaction() as tx:
        st = storage.of(tx)
        if st.work.lock(lot) is None:
            raise work.WorkError('lot %s not found' % lot)
        seen_source = False
        wanted = normalize_target(target)
        for event in st.progress.lot_hold_events([lot], [PATTERN]):
            value = read_note(event.get('note'))
            if value and value['source'] == source and value['target'] == wanted:
                seen_source = True
                if value.get('base') == base:
                    return False
        work.note(tx, lot, text, actor=actor, once=True)
    return not seen_source


def return_to_build(db, lot, *, tests=(), source='', target='', base=None,
                    package='', reason='', actor=''):
    """#9944 : renvoie en build le lot dont le rouge d'unité est attribué à lui seul.

    Le composeur n'appelle ce geste qu'après avoir écarté l'instable, le rouge
    de la base et les unités innocentes : le retrait est alors déterministe.
    La note `packet-unit-red` seule laissait le lot en `validated` et le pilote
    devait le déplacer à la main (`#9898`, `#9886`). Le retour ne consomme pas
    de boucle d'auteur (`package_exclusion`, #4043) et ne touche qu'un lot en
    `qa`/`validated` : tout autre état est laissé intact (déjà en build, bloqué,
    livré). La cause est écrite dans la note du déplacement.

    #10751 : `source` est la tête rougie. Si le dernier gel du lot en est une
    autre (regel entre la composition et le retrait), le lot reste où il est :
    une note `STALE_PREFIX` le dit, sans boucle, et le motif commence par
    `STALE_WHY`. Lecture du gel et déplacement tiennent le verrou de la ligne,
    que l'écriture d'un gel prend aussi (`add_milestone`). Sans source ou sans
    gel connu, le retour reste celui de #9944.

    Rend `(ok, pourquoi)` : `ok` vrai si le lot est en build après le geste
    (déplacé maintenant ou déjà), `pourquoi` vide alors, ou le motif du
    non-geste/refus. Un refus de transition est rendu, jamais levé : la
    mémoire du rouge et la recomposition ne dépendent pas de ce retour ;
    l'appelant le consigne. Une panne de base inattendue remonte à l'appelant.
    """
    from . import packet_head, storage, work, work_lifecycle as lifecycle

    tests = [str(test) for test in (tests or ()) if str(test)]
    actor = (actor or '').strip() or work.SYSTEM_SENDER
    refused = None
    with db.transaction() as tx:
        # #10751 : le gel écrit son jalon sous le verrou de cette ligne
        # (`add_milestone`) : entre la lecture du gel et le déplacement, aucun
        # regel ne s'intercale.
        if storage.of(tx).work.lock(lot) is None:
            return False, 'lot introuvable'
        item = work.get(tx, lot)
        if item is None:
            return False, 'lot introuvable'
        current = lifecycle.phase(item)
        if current == lifecycle.IN_PROGRESS:
            return True, ''
        if current not in lifecycle.TO_VALIDATE:
            return False, 'lot en %s, pas en revue' % (current or '?')
        frozen = str(item.get('frozen_sha') or '').strip()
        if source and frozen and not packet_head.same_commit(source, frozen):
            why = '%s : rouge sur %s, lot regelé sur %s' % (STALE_WHY, source[:12], frozen[:12])
            pieces = [STALE_PREFIX + 'rouge sur la source %s, le gel courant est %s'
                      % (source, frozen),
                      'tests : %s' % (', '.join(tests[:5]) or 'non nommés')]
            if package:
                pieces.append('paquet %s' % package)
            pieces.append('ancienne source retirée du paquet ; la nouvelle tête '
                          'reste en revue, admise seulement après ses contrôles')
            work.note(tx, lot, ' ; '.join(pieces), actor=actor, once=True)
            return False, why
        text = _return_text(tests, source, target, base, package, reason)
        try:
            work.move(tx, lot, lifecycle.IN_PROGRESS, note=text, actor=actor,
                      package_exclusion=True)
        except work.WorkError as exc:
            refused = exc
    if refused is None:
        return True, ''
    # Une course peut avoir déjà ramené le lot en build : le geste est fait.
    current = lifecycle.phase(work.get(db, lot) or {})
    if current == lifecycle.IN_PROGRESS:
        return True, ''
    return False, str(refused)


def _return_text(tests, source, target, base, package, reason):
    detail = (reason.strip().rstrip('.')
              or "le rouge des tests ciblés de l'unité est attribué à ce lot seul")
    pieces = [RETURN_PREFIX + detail,
              'tests : %s' % (', '.join(tests[:5]) or 'non nommés')]
    if package:
        pieces.append('paquet %s' % package)
    if source:
        pieces.append('source %s' % source)
    if target:
        base_suffix = '@%s' % base[:12] if isinstance(base, str) and base else ''
        pieces.append('cible %s%s' % (normalize_target(target), base_suffix))
    pieces.append("retour en build automatique, sans boucle d'auteur")
    return ' ; '.join(pieces) + ' ; corrige puis regèle pour revenir au paquet'
