# SPDX-License-Identifier: AGPL-3.0-only
"""#10822 : mémoire déterministe d'une unité retirée d'un paquet rouge (§11 bis).

Constat (#10413, cas #10437 à `421b4e304e5c`) : le retrait d'une unité d'un
paquet rouge par le pilote ne laissait aucune trace lisible par la liste
calculée ; seul un hold manuel la tenait hors du paquet suivant, et sans hold
la même tête fautive redevenait « prête » — créneau manqué puis recomposition
vouée au rouge.

Une note `packet-withdrawn: {...}` est écrite sur le lot au moment où une
recomposition l'écarte (`--exclude` : ci-full rouge attribuée ou retrait du
pilote). Elle nomme la tête gelée (`head`) et la source composée (`source`)
retirées, la cible et le paquet. `packet_candidates` refuse alors le lot tant
que sa tête n'a pas changé : sans borne de temps et sans réadmission sur une
nouvelle base de la cible (contrairement à la mémoire bornée des rouges
d'unité #5971, qui garde ses règles). Une nouvelle tête gelée est admise
immédiatement.
"""
from __future__ import annotations

import json
import re

PREFIX = 'packet-withdrawn: '
PATTERN = '^' + re.escape(PREFIX)
#: Mêmes préfixes que `packet_unit_red.normalize_target`.
TARGET_PREFIXES = ('refs/heads/', 'refs/remotes/origin/', 'origin/')


def normalize_target(target):
    """La branche nommée par `target` (`origin/main`, `main`, …)."""
    text = target if isinstance(target, str) else ''
    for prefix in TARGET_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def _is_sha(value):
    return isinstance(value, str) and bool(re.fullmatch('[0-9a-f]{40}', value))


def read_note(note):
    if not isinstance(note, str) or not note.startswith(PREFIX):
        return None
    try:
        value = json.loads(note[len(PREFIX):])
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    if not _is_sha(value.get('source')) or not _is_sha(value.get('head')):
        return None
    if not isinstance(value.get('target'), str) or not value['target']:
        return None
    if 'package' in value and not isinstance(value['package'], str):
        return None
    value['target'] = normalize_target(value['target'])
    if not value['target']:
        return None
    return value


def note(source, head, target, *, package=''):
    value = dict(source=source, head=head, target=normalize_target(target))
    if package:
        value['package'] = str(package)
    text = PREFIX + json.dumps(value, sort_keys=True)
    if read_note(text) is None:
        raise ValueError('invalid withdrawal source, head or target')
    return text


def apply(candidates, events):
    """Retire les têtes retirées ; aucune écriture ni consommation au tic."""
    withheld: dict[tuple[int, str], list[dict]] = {}
    for event in events:
        value = read_note(event.get('note'))
        if value is None:
            continue
        try:
            lot = int(event['work_item_id'])
        except (KeyError, TypeError, ValueError):
            continue
        withheld.setdefault((lot, value['target']), []).append(value)
    for entry in candidates:
        if not entry.get('ready'):
            continue
        identity = (int(entry['work_item']),
                    normalize_target(entry.get('target')))
        prior = withheld.get(identity)
        if not prior:
            continue
        head = str(entry.get('frozen_sha') or entry.get('published_head') or '')
        source = str(entry.get('source') or '')
        matches = [value for value in prior
                   if (head and head in (value['head'], value['source']))
                   or (source and source in (value['head'], value['source']))]
        if not matches:
            continue
        value = matches[0]
        shown = head or value['head']
        package = (' (paquet %s)' % value['package']) if value.get('package') else ''
        entry['ready'] = False
        entry['causes'].append(dict(
            code='withdrawn-red',
            detail='retiré d’un paquet rouge sur la tête %s%s : tête inchangée, '
            'corriger puis regeler' % (shown[:12], package),
            source=value['source'], head=value['head'],
            package=value.get('package', '')))


def remember(db, lot, source, head, target, *, package='', actor=''):
    """Écrit la note de retrait (idempotente) sur le lot."""
    from . import storage, work
    text = note(source, head, target, package=package)
    with db.transaction() as tx:
        st = storage.of(tx)
        if st.work.lock(lot) is None:
            raise work.WorkError('lot %s not found' % lot)
        work.note(tx, lot, text, actor=actor, once=True)
