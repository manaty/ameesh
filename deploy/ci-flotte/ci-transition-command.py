#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Privileged local CI transition command; not an SSH authorization policy.

The caller is responsible for a committed cross-host lease and fresh GitHub
proofs. Nothing here authorizes or installs a remote entry point.
"""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import stat
import sys

CONFIG = '/etc/ameesh-ci-transition.json'
RUNTIME = '/run/ameesh-ci-transition'
EPOCH_DIR = '/var/lib/ameesh-ci-transition'
COMMAND_LOCK = '/run/lock/ameesh-ci-transition-command.lock'
DRAIN = '/usr/local/sbin/ameesh-ci-runner-drain'


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def enrollment(path, unit_re):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > 65536):
            raise ValueError('unsafe enrollment')
        data = json.load(stream)
    if (not isinstance(data, dict) or set(data) != {'units', 'watchdog_seconds'}
            or not isinstance(data['units'], list) or not data['units']
            or len(data['units']) > 256 or len(set(data['units'])) != len(data['units'])
            or any(not isinstance(unit, str) or not unit_re.fullmatch(unit)
                   for unit in data['units'])
            or type(data['watchdog_seconds']) is not int
            or not 30 <= data['watchdog_seconds'] <= 3600):
        raise ValueError('invalid enrollment')
    return data


def execute(verb, epoch, data, journal, watchdog, exclusion, drain, prepare, resume, fence):
    if verb not in ('quiesce', 'status', 'halt', 'resume'):
        raise ValueError('invalid operation')
    # This outer lock spans the remote effect. The inner drain lock remains
    # shared with the existing periodic drain and systemd recovery checks.
    with exclusion.transition_lock(COMMAND_LOCK):
        fence.apply(epoch, {'quiesce': 'open', 'status': 'require',
                            'halt': 'require', 'resume': 'close'}[verb])
        return _execute(verb, epoch, data, journal, watchdog, exclusion, drain, prepare, resume)


def _execute(verb, epoch, data, journal, watchdog, exclusion, drain, prepare, resume):
    expected = frozenset(data['units'])
    if verb == 'quiesce':
        try:
            prepare.drain_once(epoch, data['watchdog_seconds'], expected, journal,
                               watchdog, exclusion, drain, drain.Host())
        except Exception:
            # A reply may be lost after a completed drain. Accept a retry only
            # when the complete local proof still holds for this epoch; never
            # repeat a partial drain or re-arm its recovery deadline.
            with exclusion.transition_lock():
                exclusion.ensure_not_stopping()
                prepare.ready_check(epoch, expected, journal, watchdog, drain,
                                    drain.Host(), resume.Systemd())
    elif verb == 'resume':
        exclusion.recover_if_safe(lambda: resume.resume(journal, epoch, resume.Systemd(), expected))
    elif verb == 'status':
        with exclusion.transition_lock():
            exclusion.ensure_not_stopping()
            prepare.ready_check(epoch, expected, journal, watchdog, drain,
                                drain.Host(), resume.Systemd())
    elif verb == 'halt':
        prepare.halt_once(epoch, expected, journal, watchdog, exclusion,
                          drain, drain.Host(), resume.Systemd())
    else:
        raise ValueError('invalid operation')


def main(argv):
    if (os.geteuid() != 0 or len(argv) != 2 or argv[0] not in ('quiesce', 'resume', 'status', 'halt')
            or not argv[1].isascii() or not argv[1].isdigit()
            or not 1 <= int(argv[1]) <= 9223372036854775807):
        raise ValueError('invalid request')
    here = pathlib.Path(__file__).resolve().parent
    drain = load(DRAIN, 'ci_drain')
    data = enrollment(CONFIG, drain.UNIT_RE)
    try:
        os.mkdir(RUNTIME, 0o700)
    except FileExistsError:
        pass
    exclusion = load(here / 'ci-transition-exclusion.py', 'ci_exclusion')
    journal = load(here / 'ci-transition-journal.py', 'ci_journal').Journal(RUNTIME)
    watchdog = load(here / 'ci-transition-watchdog.py', 'ci_watchdog')
    prepare = load(here / 'ci-transition-prepare.py', 'ci_prepare')
    resume = load(here / 'ci-transition-resume.py', 'ci_resume')
    fence = load(here / 'ci-transition-epoch.py', 'ci_epoch').Fence(EPOCH_DIR)
    execute(argv[0], int(argv[1]), data, journal, watchdog, exclusion, drain, prepare, resume, fence)


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception:
        print('CI transition refused', file=sys.stderr)
        sys.exit(1)
