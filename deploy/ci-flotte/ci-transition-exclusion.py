#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Local exclusion for a CI VM halt and its recovery (#9779).

The caller must hold the shared lock while checking its own transition state.
This module only provides the local systemd fence; it is not an endpoint.
"""
import contextlib
import fcntl
import os
import subprocess

LOCK = '/run/lock/ameesh-ci-runner-drain.lock'


class Refused(RuntimeError):
    pass


@contextlib.contextmanager
def transition_lock(path=LOCK):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _systemctl(*args):
    result = subprocess.run(['systemctl', *args], check=False, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=30)
    # systemctl reports degraded/maintenance with exit status 1 even though
    # these are valid, observable states; every other command must succeed.
    if result.returncode and not (args == ('is-system-running',)
                                  and result.returncode == 1
                                  and result.stdout.strip() in ('degraded', 'maintenance')):
        raise subprocess.CalledProcessError(result.returncode, result.args)
    return result.stdout


def ensure_not_stopping(run=_systemctl):
    """Fail closed when systemd is stopping or its job list is unreadable."""
    try:
        state = run('is-system-running').strip()
        if state not in ('running', 'degraded', 'maintenance'):
            raise Refused('system state does not permit recovery')
        jobs = run('list-jobs', '--no-legend', '--plain')
        for line in jobs.splitlines():
            fields = line.split()
            if len(fields) < 4 or not fields[0].isdigit():
                raise Refused('unreadable systemd job list')
            if fields[1] in ('shutdown.target', 'poweroff.target', 'halt.target', 'reboot.target'):
                raise Refused('shutdown job pending')
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused('systemd state unavailable') from exc


def enqueue_poweroff(check_transition, run=_systemctl, lock_path=LOCK):
    """Recheck transition and enqueue poweroff before releasing the lock."""
    with transition_lock(lock_path):
        ensure_not_stopping(run)
        if not check_transition():
            raise Refused('transition no longer permits poweroff')
        try:
            run('poweroff', '--no-block')
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused('poweroff enqueue failed') from exc


def recover_if_safe(recover, run=_systemctl, lock_path=LOCK):
    """Run recovery under the same lock only before shutdown is queued.

    The service invoking this function must keep systemd default dependencies,
    so that systemd itself excludes it once shutdown is queued.
    """
    with transition_lock(lock_path):
        ensure_not_stopping(run)
        return recover()
