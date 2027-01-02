# SPDX-License-Identifier: AGPL-3.0-only
"""#11795 : versions et spécificateurs PEP 440, sans dépendance externe.

Le canon d'un mesh déclare la version d'ameesh qu'il exige
(`extensions.ameesh.requires_ameesh`) avec un spécificateur PEP 440
(`>=2.66`, `>=2.66,<3`, `~=2.66`, `==2.66.*`…). Le paquet n'emporte ni
`packaging` ni `pip` : ce module en implémente la grammaire et les règles de
comparaison utiles au refus avant attribution — versions, préversions,
postversions, versions de développement, segments locaux, opérateurs
`== != <= >= < > ~= ===` et jokers `==x.y.*`.

Ce n'est pas une réimplémentation complète de `packaging` : les mêmes règles
pour les formes que le canon peut écrire, et un refus explicite
(`InvalidVersion`, `InvalidSpecifier`) pour tout le reste — jamais une
comparaison devinée.
"""
from __future__ import annotations

import re

__all__ = [
    "InvalidSpecifier",
    "InvalidVersion",
    "SpecifierSet",
    "Version",
    "parse_specifier_set",
    "parse_version",
    "satisfies",
]


class InvalidVersion(ValueError):
    """Texte qui n'est pas une version PEP 440."""


class InvalidSpecifier(ValueError):
    """Texte qui n'est pas un spécificateur PEP 440."""


_VERSION_RE = re.compile(
    r"""^\s*
        v?
        (?:(?P<epoch>[0-9]+)!)?
        (?P<release>[0-9]+(?:\.[0-9]+)*)
        (?P<pre>
            [-_.]?
            (?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)
            [-_.]?
            (?P<pre_n>[0-9]+)?
        )?
        (?P<post>
            (?:-(?P<post_n1>[0-9]+))
            |
            (?:[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?)
        )?
        (?P<dev>[-_.]?dev[-_.]?(?P<dev_n>[0-9]+)?)?
        (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
        \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

_PRE_LABELS = {"alpha": "a", "a": "a", "beta": "b", "b": "b",
               "c": "rc", "pre": "rc", "preview": "rc", "rc": "rc"}
_PRE_RANK = {"a": 0, "b": 1, "rc": 2}

_SPEC_RE = re.compile(
    r"""^\s*(?P<op>~=|===|==|!=|<=|>=|<|>)\s*(?P<version>\S+)\s*$""")


def _local_parts(text: str):
    return tuple(
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"[-_.]", text))


class Version:
    """Une version PEP 440 normalisée, comparable selon PEP 440."""

    __slots__ = ("epoch", "release", "pre", "post", "dev", "local", "_raw")

    def __init__(self, text):
        if isinstance(text, Version):
            text = str(text)
        if not isinstance(text, str):
            raise InvalidVersion("version text expected, got %r" % (type(text),))
        raw = text
        match = _VERSION_RE.match(text)
        if match is None:
            raise InvalidVersion("invalid PEP 440 version: %r" % raw)
        self._raw = raw.strip()
        self.epoch = int(match.group("epoch") or 0)
        self.release = tuple(int(part) for part in match.group("release").split("."))
        if match.group("pre"):
            label = _PRE_LABELS[match.group("pre_l").lower()]
            self.pre = (label, int(match.group("pre_n") or 0))
        else:
            self.pre = None
        if match.group("post"):
            number = match.group("post_n1") or match.group("post_n2")
            self.post = int(number or 0)
        else:
            self.post = None
        if match.group("dev"):
            self.dev = int(match.group("dev_n") or 0)
        else:
            self.dev = None
        local = match.group("local")
        self.local = _local_parts(local) if local is not None else None

    @property
    def public(self) -> str:
        """La version sans segment local."""
        return self._format(local=False)

    @property
    def base_version(self) -> str:
        """Époque et segments de version seulement (sans pré/post/dev/local)."""
        epoch = "%d!" % self.epoch if self.epoch else ""
        return epoch + ".".join(str(part) for part in self.release)

    @property
    def is_prerelease(self) -> bool:
        return self.pre is not None or self.dev is not None

    @property
    def is_postrelease(self) -> bool:
        return self.post is not None

    def without_local(self) -> "Version":
        if self.local is None:
            return self
        clone = object.__new__(Version)
        for slot in ("epoch", "release", "pre", "post", "dev", "_raw"):
            setattr(clone, slot, getattr(self, slot))
        clone.local = None
        return clone

    def _cmpkey(self):
        release = list(self.release)
        while len(release) > 1 and release[-1] == 0:
            release.pop()
        if self.pre is None and self.post is None and self.dev is not None:
            pre = (0,)
        elif self.pre is None:
            pre = (2,)
        else:
            pre = (1, _PRE_RANK[self.pre[0]], self.pre[1])
        post = (0,) if self.post is None else (1, self.post)
        dev = (1,) if self.dev is None else (0, self.dev)
        if self.local is None:
            local = ()
        else:
            local = tuple((1, part) if isinstance(part, int) else (0, part)
                          for part in self.local)
        return (self.epoch, tuple(release), pre, post, dev, local)

    def __eq__(self, other):
        if not isinstance(other, Version):
            try:
                other = Version(other)
            except InvalidVersion:
                return NotImplemented
        return self._cmpkey() == other._cmpkey()

    def __ne__(self, other):
        result = self.__eq__(other)
        return NotImplemented if result is NotImplemented else not result

    def __lt__(self, other):
        if not isinstance(other, Version):
            other = Version(other)
        return self._cmpkey() < other._cmpkey()

    def __le__(self, other):
        if not isinstance(other, Version):
            other = Version(other)
        return self._cmpkey() <= other._cmpkey()

    def __gt__(self, other):
        if not isinstance(other, Version):
            other = Version(other)
        return self._cmpkey() > other._cmpkey()

    def __ge__(self, other):
        if not isinstance(other, Version):
            other = Version(other)
        return self._cmpkey() >= other._cmpkey()

    def __hash__(self):
        return hash(self._cmpkey())

    def _format(self, *, local: bool = True) -> str:
        text = self.base_version
        if self.pre is not None:
            text += "%s%d" % self.pre
        if self.post is not None:
            text += ".post%d" % self.post
        if self.dev is not None:
            text += ".dev%d" % self.dev
        if local and self.local is not None:
            text += "+" + ".".join(str(part) for part in self.local)
        return text

    def __str__(self):
        return self._format()

    def __repr__(self):
        return "Version(%r)" % str(self)


def parse_version(text) -> Version:
    return Version(text)


class _Specifier:
    __slots__ = ("operator", "version", "prefix", "wildcard")

    def __init__(self, operator: str, version: str):
        self.operator = operator
        self.version = version
        self.prefix = None
        self.wildcard = False
        if operator == "===":
            if not version:
                raise InvalidSpecifier("empty version after ===")
            return
        if version.endswith(".*"):
            if operator not in ("==", "!="):
                raise InvalidSpecifier(
                    "wildcard not allowed with operator %s: %r" % (operator, version))
            base = version[:-2]
            if not base or "+" in base or "-" in base or "_" in base:
                raise InvalidSpecifier("invalid wildcard version: %r" % version)
            parsed = Version(base)
            if parsed.pre is not None or parsed.post is not None or parsed.dev is not None:
                raise InvalidSpecifier("invalid wildcard version: %r" % version)
            self.wildcard = True
            self.prefix = parsed
            return
        try:
            parsed = Version(version)
        except InvalidVersion as exc:
            raise InvalidSpecifier(str(exc)) from None
        if parsed.local is not None and operator not in ("==", "!="):
            raise InvalidSpecifier(
                "local version not allowed with operator %s: %r" % (operator, version))
        if operator == "~=":
            if len(parsed.release) < 2:
                raise InvalidSpecifier(
                    "compatible release requires at least two release segments: %r"
                    % version)
        self.prefix = parsed

    @property
    def allows_prereleases(self) -> bool:
        if self.wildcard:
            return False
        if self.operator == "===":
            return False
        parsed = self.prefix
        if self.operator in ("==", ">=", "<=", "~=", "==="):
            return parsed.is_prerelease
        return False

    def matches(self, candidate: Version, *, prereleases: bool) -> bool:
        if candidate.is_prerelease and not prereleases:
            return False
        op = self.operator
        if op == "===":
            return str(candidate).lower() == self.version.lower()
        if self.wildcard:
            equal = self._prefix_equal(candidate)
            return equal if op == "==" else not equal
        spec = self.prefix
        if op == "==":
            target = candidate if spec.local is not None else candidate.without_local()
            return target == spec
        if op == "!=":
            target = candidate if spec.local is not None else candidate.without_local()
            return target != spec
        if op == "~=":
            if not (candidate.without_local() >= spec):
                return False
            return self._release_prefix_equal(candidate, spec.epoch, spec.release[:-1])
        if op == "<=":
            return candidate.without_local() <= spec
        if op == ">=":
            return candidate.without_local() >= spec
        if op == "<":
            if not candidate < spec:
                return False
            if not spec.is_prerelease and candidate.is_prerelease:
                if Version(candidate.base_version) == Version(spec.base_version):
                    return False
            return True
        if op == ">":
            if not candidate > spec:
                return False
            if not spec.is_postrelease and candidate.is_postrelease:
                if Version(candidate.base_version) == Version(spec.base_version):
                    return False
            if candidate.local is not None:
                if Version(candidate.base_version) == Version(spec.base_version):
                    return False
            return True
        raise InvalidSpecifier("unknown operator: %r" % op)

    def _prefix_equal(self, candidate: Version, prefix: "Version | None" = None) -> bool:
        if prefix is None:
            prefix = self.prefix
        return self._release_prefix_equal(candidate, prefix.epoch, prefix.release)

    @staticmethod
    def _release_prefix_equal(candidate: Version, epoch: int, release) -> bool:
        if candidate.epoch != epoch:
            return False
        wanted = tuple(release)
        have = candidate.release
        if len(have) < len(wanted):
            have = have + (0,) * (len(wanted) - len(have))
        return have[:len(wanted)] == wanted

    def __str__(self):
        return self.operator + self.version


class SpecifierSet:
    """Un ensemble de spécificateurs séparés par des virgules (ET logique)."""

    __slots__ = ("specifiers", "text")

    def __init__(self, text=""):
        if isinstance(text, SpecifierSet):
            text = text.text
        if not isinstance(text, str):
            raise InvalidSpecifier("specifier text expected, got %r" % (type(text),))
        self.text = text.strip()
        parts = [part.strip() for part in self.text.split(",")] if self.text else []
        if any(not part for part in parts):
            raise InvalidSpecifier("empty specifier in %r" % text)
        specifiers = []
        for part in parts:
            match = _SPEC_RE.match(part)
            if match is None:
                raise InvalidSpecifier("invalid version specifier: %r" % part)
            specifiers.append(_Specifier(match.group("op"), match.group("version")))
        self.specifiers = tuple(specifiers)

    @property
    def prereleases(self) -> bool:
        return any(spec.allows_prereleases for spec in self.specifiers)

    def contains(self, item, prereleases: bool | None = None) -> bool:
        candidate = item if isinstance(item, Version) else Version(item)
        if prereleases is None:
            prereleases = self.prereleases
        if candidate.is_prerelease and not prereleases:
            return False
        return all(spec.matches(candidate, prereleases=prereleases)
                   for spec in self.specifiers)

    def __contains__(self, item) -> bool:
        return self.contains(item)

    def __str__(self):
        return ",".join(str(spec) for spec in self.specifiers)

    def __repr__(self):
        return "SpecifierSet(%r)" % str(self)


def parse_specifier_set(text) -> SpecifierSet:
    return SpecifierSet(text)


def satisfies(version, specifier, *, prereleases: bool | None = None) -> bool:
    """La version satisfait-elle le spécificateur PEP 440 ?"""
    spec = specifier if isinstance(specifier, SpecifierSet) else SpecifierSet(specifier)
    return spec.contains(version, prereleases=prereleases)
