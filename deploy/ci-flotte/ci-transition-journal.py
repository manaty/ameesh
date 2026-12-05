#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Crash-safe local recovery obligations for a CI transition (#9779).

Callers serialize every operation with the CI runner drain lock. The journal
belongs in a private root-owned directory under /run and is cleared by reboot.
It does not arm a watchdog or perform any systemd operation by itself.
"""
import json
import os
import re
import secrets
import stat

UNIT = re.compile(r'^actions\.runner\.[A-Za-z0-9_.@-]+\.service$')
NAME = 'transition.json'
RECOVERED = 'recovered.json'
LIMIT = 65536


class Refused(ValueError):
    pass


class Journal:
    def __init__(self, path):
        self.path = path

    def _dir(self):
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            os.close(fd)
            raise Refused('journal directory must be private and owned by the operator')
        return fd

    @staticmethod
    def _validate(data):
        if (not isinstance(data, dict) or set(data) != {'epoch', 'units'}
                or type(data['epoch']) is not int or data['epoch'] < 1
                or not isinstance(data['units'], list) or len(data['units']) > 256
                or any(not isinstance(u, str) or not UNIT.fullmatch(u) for u in data['units'])
                or len(set(data['units'])) != len(data['units'])):
            raise Refused('invalid transition journal')
        return data

    def _read(self, dfd, name=NAME):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_size > LIMIT):
                raise Refused('unsafe transition journal')
            with os.fdopen(fd, 'rb', closefd=False) as f:
                raw = f.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise Refused('oversized transition journal')
            try:
                return self._validate(json.loads(raw))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise Refused('unreadable transition journal') from None
        finally:
            os.close(fd)

    def _write(self, dfd, data):
        raw = json.dumps(self._validate(data), sort_keys=True).encode() + b'\n'
        name = '.transition-' + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=dfd)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, NAME, src_dir_fd=dfd, dst_dir_fd=dfd)
            os.fsync(dfd)
        finally:
            try:
                os.unlink(name, dir_fd=dfd)
            except FileNotFoundError:
                pass

    def begin(self, epoch):
        dfd = self._dir()
        try:
            try:
                os.stat(NAME, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                self._write(dfd, {'epoch': epoch, 'units': []})
            else:
                raise Refused('transition journal already exists')
        finally:
            os.close(dfd)

    def read(self):
        dfd = self._dir()
        try:
            return self._read(dfd)
        finally:
            os.close(dfd)

    def recovered(self, epoch, *, allow_prior=False):
        """Read an atomic completion receipt only if no transition is active."""
        dfd = self._dir()
        try:
            try:
                os.stat(NAME, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise Refused('transition journal already exists')
            try:
                data = self._read(dfd, RECOVERED)
            except FileNotFoundError:
                if allow_prior:
                    return None
                raise
            if allow_prior and data['epoch'] < epoch:
                return None
            if type(epoch) is not int or data['epoch'] != epoch:
                raise Refused('transition epoch mismatch')
            return data
        finally:
            os.close(dfd)

    def record(self, epoch, unit):
        dfd = self._dir()
        try:
            data = self._read(dfd)
            if type(epoch) is not int or data['epoch'] != epoch:
                raise Refused('transition epoch mismatch')
            if not isinstance(unit, str) or not UNIT.fullmatch(unit):
                raise Refused('invalid runner unit')
            if unit not in data['units']:
                data['units'].append(unit)
                self._write(dfd, data)
        finally:
            os.close(dfd)

    def clear(self, epoch):
        dfd = self._dir()
        try:
            data = self._read(dfd)
            if type(epoch) is not int or data['epoch'] != epoch:
                raise Refused('transition epoch mismatch')
            # The rename both clears the obligation and leaves a receipt for
            # an SSH retry whose first reply was lost. It is serialized by
            # the same lock as drain and halt, and disappears on reboot.
            os.replace(NAME, RECOVERED, src_dir_fd=dfd, dst_dir_fd=dfd)
            os.fsync(dfd)
        finally:
            os.close(dfd)
