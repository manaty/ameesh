# SPDX-License-Identifier: AGPL-3.0-only
"""Import dated absences from a CSV into a local Member card."""
from __future__ import annotations

import csv
import json
import os
import re
import stat
import sys
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import canon, member_availability


def _sequence_item(line):
    """True for a YAML block-sequence entry (`- value`) at column zero."""
    return re.match(r'^-[ \t]', line) is not None


def _field_stop(lines, start, end):
    """Exclusive end of the top-level field opened on line `start`.

    A block sequence value may be indented, or -- as YAML allows -- start in
    its key's own column ("indentless"). Comments and blank lines between
    entries belong to the field; trailing ones are left in place.
    """
    stop = last = start + 1
    while stop < end:
        line = lines[stop]
        body = line.strip()
        if not body or body.startswith('#'):
            stop += 1
        elif line[0] in ' \t' or _sequence_item(line):
            stop += 1
            last = stop
        else:
            break
    return last


def import_csv(card_path, source_path):
    """Merge start,end[,reason] CSV records into a card, idempotently.

    An absence is identified by its date range: a row with the same dates as
    an existing absence is a duplicate even when its reason differs, and the
    existing entry (with its reason) is kept.

    This edits a working file only: the normal canon Git review and publication
    workflow remains responsible for making the change authoritative.
    """
    if os.path.islink(card_path) or not os.path.isfile(card_path):
        raise ValueError('card must be a regular file, not a symlink')
    with open(card_path, encoding='utf-8', newline='') as handle:
        text = handle.read()
    front = canon.split_frontmatter(text)
    if front is None:
        raise ValueError('card needs a frontmatter block')
    data = canon.load_yaml(front)
    if not isinstance(data, dict) or data.get('type') != 'Member':
        raise ValueError('card must be a Member')
    try:
        ZoneInfo(data.get('timezone'))
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise ValueError('Member requires a readable timezone') from None
    existing = member_availability.absences(data.get('absences'))
    with open(source_path, encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or set(reader.fieldnames) - {'start', 'end', 'reason'} or not {'start', 'end'} <= set(reader.fieldnames):
            raise ValueError('CSV requires start,end and optional reason columns')
        rows = []
        for row in reader:
            if None in row or any(v is None for v in row.values()):
                raise ValueError('invalid CSV row')
            entry = {'start': row['start'].strip(), 'end': row['end'].strip()}
            if row.get('reason'):
                entry['reason'] = row['reason']
            rows.append(entry)
    rows = member_availability.absences(rows)
    merged = list(existing)
    known = {(entry['start'], entry['end']) for entry in merged}
    for row in rows:
        range_key = (row['start'], row['end'])
        if range_key not in known:
            merged.append(row)
            known.add(range_key)
    if merged == existing:
        return 0
    # Replace or add the top-level field only; preserve every unrelated byte,
    # including the body. JSON is a YAML subset supported by the canon parser.
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].lstrip('\ufeff').rstrip('\r\n \t') != '---':
        raise ValueError('card needs a frontmatter block')
    # Mirror canon.split_frontmatter exactly: only an unindented `---` or `...`
    # closes the block, never a delimiter-looking line inside a scalar.
    end = next((i for i in range(1, len(lines))
                if lines[i].rstrip('\r\n \t') in ('---', '...')), None)
    if end is None:
        raise ValueError('card needs a closed frontmatter block')
    starts = [i for i in range(1, end) if re.match(r'^absences\s*:', lines[i])]
    if len(starts) > 1:
        raise ValueError('duplicate absences fields')
    if starts:
        start = starts[0]
        stop = _field_stop(lines, start, end)
    else:
        # Insert before the first field, never after the last one: adding a line
        # after a trailing block scalar would change its clipped value.
        start = stop = 1
    newline = '\r\n' if '\r\n' in text else '\n'
    replacement = 'absences: ' + json.dumps(merged, ensure_ascii=True) + newline
    updated = ''.join(lines[:start] + [replacement] + lines[stop:])
    # Check that the generated frontmatter round-trips without changing any
    # other declaration before replacing the file.
    written = canon.load_yaml(canon.split_frontmatter(updated))
    expected = dict(data)
    expected['absences'] = merged
    if written != expected:
        raise ValueError('generated card could not be verified')
    if updated == text:
        return 0
    mode = stat.S_IMODE(os.stat(card_path).st_mode)
    fd, temporary = tempfile.mkstemp(prefix='.absence-import-', dir=os.path.dirname(os.path.abspath(card_path)))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
            handle.write(updated)
        os.replace(temporary, card_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return len(merged) - len(existing)


def cmd_import(cfg, args):
    try:
        count = import_csv(args.card, args.csv)
    except (OSError, ValueError, canon.YamlError, csv.Error) as exc:
        print('absence import failed: %s' % exc, file=sys.stderr)
        return 1
    print('Imported %d new absence(s); review and commit the Member card.' % count)
    return 0
