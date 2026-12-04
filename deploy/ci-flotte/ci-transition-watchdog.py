#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Arm a non-persistent local recovery timer for a CI transition (#9779).

The caller must create the epoch journal before arming and may drain only
once arming succeeds. The timer is intentionally left armed through halt.
"""
import subprocess

RESUME = '/usr/local/libexec/ameesh-ci-transition/ci-transition-resume.py'


class Refused(RuntimeError):
    pass


def _run(argv):
    return subprocess.run(argv, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, timeout=30).stdout


def timer_name(epoch):
    if type(epoch) is not int or epoch < 1:
        raise ValueError('invalid transition epoch')
    return 'ameesh-ci-resume-%d.timer' % epoch


def arm(epoch, delay_s, run=_run):
    name = timer_name(epoch)
    if type(delay_s) is not int or not 30 <= delay_s <= 3600:
        raise ValueError('invalid watchdog delay')
    unit = name[:-len('.timer')]
    try:
        run(['systemd-run', '--unit=' + unit, '--on-active=%ds' % delay_s,
             '--property=DefaultDependencies=yes', RESUME, str(epoch)])
        require_armed(epoch, run)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused('cannot arm recovery timer') from exc
    return name


def require_armed(epoch, run=_run):
    """Refuse a drain or halt when the epoch's recovery timer has fired."""
    name = timer_name(epoch)
    try:
        if run(['systemctl', 'is-active', name]).strip() != 'active':
            raise Refused('recovery timer is not active')
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused('cannot inspect recovery timer') from exc
