#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Forced SSH command for the dedicated CI transition identity (#9779).

This endpoint is inert until separately enrolled. Its caller owns GitHub
proofs and the durable transition lease; this program only restricts the SSH
language to the installed, root-owned local command and a numeric epoch.
"""
import os
import re
import subprocess
import sys

COMMAND = '/usr/local/libexec/ameesh-ci-transition/ci-transition-command.py'
ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
PATTERN = re.compile(r'ci-(quiesce|status|resume|halt) ([1-9][0-9]{0,18})\Z')


def parse(text):
    if not isinstance(text, str):
        raise ValueError('invalid command')
    match = PATTERN.fullmatch(text)
    if not match or int(match[2]) > 9223372036854775807:
        raise ValueError('invalid command')
    return match[1], match[2]


def main(argv, environ, *, runner=subprocess.run):
    if argv != ['dispatch'] or os.geteuid() == 0:
        return 2
    try:
        verb, epoch = parse(environ.get('SSH_ORIGINAL_COMMAND'))
        result = runner(['/usr/bin/sudo', '-n', COMMAND, verb, epoch], env=ENV,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, timeout=120, check=False)
        return 0 if result.returncode == 0 else 1
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:], os.environ))
