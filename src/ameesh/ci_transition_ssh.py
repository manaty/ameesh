# SPDX-License-Identifier: AGPL-3.0-only
"""Bounded SSH transport for the restricted CI transition endpoint (#9779).

The caller must hold the committed transition lease and obtain GitHub proofs.
A transport failure is ambiguous: the remote command may still be running.
"""
import ipaddress
import os
import subprocess


class TransportError(RuntimeError):
    pass


def invoke(address, identity, known_hosts, verb, epoch, *, timeout=125,
           runner=subprocess.run):
    if verb not in ('quiesce', 'status', 'resume', 'halt'):
        raise ValueError('invalid transition verb')
    if type(epoch) is not int or not 1 <= epoch <= 9223372036854775807:
        raise ValueError('invalid transition epoch')
    try:
        address = str(ipaddress.ip_address(address))
    except ValueError:
        raise ValueError('invalid transition address') from None
    if any(not isinstance(p, str) or not os.path.isabs(p) or '\x00' in p
           for p in (identity, known_hosts)):
        raise ValueError('invalid SSH paths')
    if type(timeout) is not int or not 1 <= timeout <= 180:
        raise ValueError('invalid SSH timeout')
    argv = ['/usr/bin/ssh', '-F', '/dev/null', '-T',
            '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
            '-o', 'IdentityAgent=none', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'GlobalKnownHostsFile=/dev/null',
            '-o', 'UserKnownHostsFile=' + known_hosts,
            '-o', 'ConnectTimeout=10', '-o', 'ClearAllForwardings=yes',
            '-i', identity, 'vm-operator@' + address,
            'ci-%s %d' % (verb, epoch)]
    try:
        result = runner(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, timeout=timeout, check=False,
                        env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
    except (OSError, subprocess.SubprocessError):
        raise TransportError('CI transition transport outcome unknown') from None
    if result.returncode != 0:
        raise TransportError('CI transition transport outcome unknown')
