#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Resume only runner units recorded by a CI transition (#9779).

The caller must hold the shared drain lock, check systemd's shutdown fence,
verify the transition epoch, and invoke this from a service with systemd's
normal shutdown dependencies. This helper does not cancel the watchdog.
"""
import os
import subprocess
import importlib.util
import pathlib
import sys


class Refused(RuntimeError):
    pass


class Systemd:
    def __init__(self, cgroup_root='/sys/fs/cgroup'):
        self.cgroup_root = cgroup_root

    def _run(self, *args):
        return subprocess.run(['systemctl', *args], check=True, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=30).stdout

    def state(self, unit):
        out = self._run('show', '--property=LoadState,ActiveState,Job', unit)
        properties = {}
        for line in out.splitlines():
            key, sep, value = line.partition('=')
            if not sep or key in properties:
                raise Refused('unreadable runner state')
            properties[key] = value
        if set(properties) != {'LoadState', 'ActiveState', 'Job'}:
            raise Refused('incomplete runner state')
        if properties['LoadState'] != 'loaded' or properties['Job']:
            raise Refused('runner is unloaded or has a pending job')
        return properties['ActiveState']

    def thaw(self, unit, state):
        # SIGKILL of the draining process can leave its cgroup frozen. An
        # active systemd state alone is not proof that its listener can run.
        group = self._run('show', '--property=ControlGroup', '--value', unit).strip()
        if not group:
            if state in ('inactive', 'failed'):
                return
            raise Refused('active runner has no cgroup')
        if not group.startswith('/') or group == '/' or os.path.normpath(group) != group:
            raise Refused('invalid runner cgroup')
        path = self.cgroup_root + group + '/cgroup.freeze'
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(fd, 'r+') as freezer:
            value = freezer.read().strip()
            if value not in ('0', '1'):
                raise Refused('unreadable runner freezer')
            if value == '1':
                freezer.seek(0)
                freezer.write('0')
                freezer.flush()

    def start(self, unit):
        self._run('start', '--job-mode=fail', unit)


def resume(journal, epoch, systemd, expected=None):
    """Keep obligations on any failure; clear only after all runners are active."""
    try:
        data = journal.read()
    except FileNotFoundError:
        # A previous resume may have completed while its SSH reply was lost.
        # Never act on an old receipt when a new transition is present.
        data = journal.recovered(epoch, allow_prior=True) if expected is not None else journal.recovered(epoch)
        if data is None:
            # The worker may have died before quiesce reached the VM. Only a
            # complete active baseline proves there is no recovery obligation.
            if not expected or any(systemd.state(unit) != 'active' for unit in expected):
                raise Refused('runner baseline unavailable')
            for unit in expected:
                systemd.thaw(unit, 'active')
            if any(systemd.state(unit) != 'active' for unit in expected):
                raise Refused('runner baseline changed')
            return
        if any(systemd.state(unit) != 'active' for unit in data['units']):
            raise Refused('recovered runner is no longer active')
        for unit in data['units']:
            systemd.thaw(unit, 'active')
        if any(systemd.state(unit) != 'active' for unit in data['units']):
            raise Refused('recovered runner is no longer active')
        return
    if type(epoch) is not int or data['epoch'] != epoch:
        raise Refused('transition epoch mismatch')
    for unit in data['units']:
        state = systemd.state(unit)
        systemd.thaw(unit, state)
        state = systemd.state(unit)
        if state == 'active':
            continue
        if state not in ('inactive', 'failed'):
            raise Refused('runner state does not permit recovery')
        systemd.start(unit)
        if systemd.state(unit) != 'active':
            raise Refused('runner did not become active')
    # Recheck the whole set: a previously started unit may have failed while
    # the remaining units were started. A retry is safe and idempotent.
    if any(systemd.state(unit) != 'active' for unit in data['units']):
        raise Refused('a recovered runner is no longer active')
    journal.clear(epoch)


def _sibling(name):
    path = pathlib.Path(__file__).resolve().with_name('ci-transition-' + name + '.py')
    spec = importlib.util.spec_from_file_location('ci_transition_' + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv):
    if len(argv) != 1 or not argv[0].isascii() or not argv[0].isdigit() or int(argv[0]) < 1:
        raise ValueError('expected a positive transition epoch')
    epoch = int(argv[0])
    exclusion = _sibling('exclusion')
    journal = _sibling('journal').Journal('/run/ameesh-ci-transition')
    fence = _sibling('epoch').Fence('/var/lib/ameesh-ci-transition')
    with exclusion.transition_lock('/run/lock/ameesh-ci-transition-command.lock'):
        fence.apply(epoch, 'close')
        exclusion.recover_if_safe(lambda: resume(journal, epoch, Systemd()))


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception as exc:
        print('CI transition recovery refused: %s' % exc, file=sys.stderr)
        sys.exit(1)
