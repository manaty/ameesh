#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Durable epoch fence. Caller holds the local transition lock throughout."""
import json
import os
import secrets
import stat


class Refused(ValueError):
    pass


class Fence:
    def __init__(self, path):
        self.path = path

    def _dir(self):
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            os.close(fd)
            raise Refused('unsafe epoch directory')
        return fd

    def _read(self, dfd):
        try:
            fd = os.open('epoch.json', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 256):
                raise Refused('unsafe epoch record')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                raw = stream.read(257)
            try:
                data = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise Refused('unreadable epoch record') from None
            if (not isinstance(data, dict) or set(data) != {'epoch', 'open'}
                    or type(data['epoch']) is not int or data['epoch'] < 1
                    or type(data['open']) is not bool):
                raise Refused('invalid epoch record')
            return data
        finally:
            os.close(fd)

    def _write(self, dfd, data):
        name = '.epoch-' + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=dfd)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(json.dumps(data, sort_keys=True).encode() + b'\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, 'epoch.json', src_dir_fd=dfd, dst_dir_fd=dfd)
            os.fsync(dfd)
        finally:
            try:
                os.unlink(name, dir_fd=dfd)
            except FileNotFoundError:
                pass

    def apply(self, epoch, action):
        """Open a new epoch, require an open epoch, or durably close it.

        Closure is idempotent and precedes recovery; retries can finish a
        recovery interrupted after closure. Older commands always fail.
        """
        if type(epoch) is not int or not 1 <= epoch <= 9223372036854775807:
            raise Refused('invalid epoch')
        if action not in ('open', 'require', 'close'):
            raise Refused('invalid action')
        dfd = self._dir()
        try:
            data = self._read(dfd)
            if action == 'open':
                if data and (epoch < data['epoch'] or
                             (epoch == data['epoch'] and not data['open']) or
                             (epoch > data['epoch'] and data['open'])):
                    raise Refused('epoch cannot be opened')
                if data is None or epoch > data['epoch']:
                    self._write(dfd, {'epoch': epoch, 'open': True})
            elif action == 'close' and (data is None or
                                        (epoch > data['epoch'] and not data['open'])):
                # Recovery may beat a delayed first quiesce, including after
                # a crash immediately following slot acquisition. Persist the
                # closure before that delayed command can open this epoch.
                self._write(dfd, {'epoch': epoch, 'open': False})
            elif data is None or data['epoch'] != epoch:
                raise Refused('epoch mismatch')
            elif action == 'require' and not data['open']:
                raise Refused('epoch closed')
            elif action == 'close' and data['open']:
                self._write(dfd, {'epoch': epoch, 'open': False})
        finally:
            os.close(dfd)
