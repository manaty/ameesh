# SPDX-License-Identifier: AGPL-3.0-only
"""Ressources de l'hôte (L63, décisions 0028 et L106) : mémoire, swap,
charge, alimentation, système de fichiers, adresses IP locales.

Mesures NON sensibles : ce qui n'est pas mesurable sur cet OS est rendu
inconnu (None, ou clé absente) — la répartition et les gardes ne se
déclenchent jamais sur un inconnu. `memory` lève `NotAvailable` pour que
l'appelant sache que rien n'a été lu.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import struct
import time
from fractions import Fraction

try:  # fcntl est absent sous Windows ; les adresses IPv4 y sont inconnues.
    import fcntl
except ImportError:  # pragma: no cover - depends on the host OS
    fcntl = None  # type: ignore

from . import NotAvailable, is_linux
from .process import PROC, _proc_ok, _psutil

#: sources d'alimentation sous Linux
POWER_SUPPLY_DIR = "/sys/class/power_supply"


# --------------------------------------------------------------------------
# adresses IP locales
# --------------------------------------------------------------------------

def _local_ipv4(ifname: str):
    """IPv4 address of one interface, or None where the OS cannot say."""
    if fcntl is None:
        return None
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = struct.pack("256s", ifname.encode("ascii", "ignore")[:15])
        value = fcntl.ioctl(sock.fileno(), 0x8915, packed)[20:24]  # SIOCGIFADDR
        return ipaddress.IPv4Address(socket.inet_ntoa(value))
    except (OSError, ValueError):
        return None
    finally:
        sock.close()


def local_addresses() -> set:
    """Every IP assigned to this host, loopback included.

    #9725 uses this to prove that a relay URL resolves to this same host: a
    spool directory is not reachable from another machine.  An OS that cannot
    enumerate its interfaces yields only loopback, so the caller fails closed.
    """
    found = {ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")}
    if is_linux():
        try:
            for _, name in socket.if_nameindex():
                address = _local_ipv4(name)
                if address is not None:
                    found.add(address)
        except OSError:
            pass
        try:
            with open(os.path.join(PROC, "net", "if_inet6"), encoding="ascii") as stream:
                for line in stream:
                    value = line.split()[0]
                    groups = [value[i:i + 4] for i in range(0, 32, 4)]
                    found.add(ipaddress.IPv6Address(":".join(groups)))
        except (OSError, ValueError):
            pass
    if len(found) == 2:
        ps = _psutil()
        if ps is not None:
            try:
                for entries in ps.net_if_addrs().values():
                    for entry in entries:
                        if entry.family not in (socket.AF_INET, socket.AF_INET6):
                            continue
                        try:
                            found.add(ipaddress.ip_address(entry.address.split("%")[0]))
                        except ValueError:
                            continue
            except Exception:
                pass
    return found


# --------------------------------------------------------------------------
# mémoire et swap
# --------------------------------------------------------------------------

def memory(meminfo: str | None = None) -> dict[str, int]:
    """`mem_available_bytes` et `swap_used_bytes` (octets), quand connus.

    `meminfo` : un fichier au format /proc/meminfo (tests, ou repli Linux).
    Un noyau sans `MemAvailable` est traité comme muet pour la mémoire :
    mieux vaut ne rien publier qu'un zéro trompeur."""
    ps = _psutil()
    if meminfo is None and ps is not None:
        out: dict[str, int] = {}
        try:
            vm = ps.virtual_memory()
            out["mem_available_bytes"] = int(vm.available)
            out["mem_total_bytes"] = int(vm.total)
        except Exception:
            pass
        try:
            out["swap_used_bytes"] = int(ps.swap_memory().used)
        except Exception:
            pass
        if not out:
            raise NotAvailable("host memory", "psutil does not report it")
        return out
    if meminfo is None:
        if not _proc_ok():
            raise NotAvailable("host memory", "neither psutil nor /proc")
        meminfo = os.path.join(PROC, "meminfo")
    values: dict[str, int] = {}
    try:
        with open(meminfo, encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if not rest:
                    continue
                values[key.strip()] = int(rest.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError) as exc:
        raise NotAvailable("host memory", "%s unreadable: %s" % (meminfo, exc)) from None
    out = {}
    if "MemAvailable" in values:
        out["mem_available_bytes"] = values["MemAvailable"]
        # L159d: total memory, for the prudent lendable share
        if "MemTotal" in values:
            out["mem_total_bytes"] = values["MemTotal"]
    total, free = values.get("SwapTotal"), values.get("SwapFree")
    if total is not None and free is not None:
        out["swap_used_bytes"] = max(0, total - free)
    return out


def load_average() -> float | None:
    """Charge sur 1 minute ; None sans équivalent fiable (Windows)."""
    getter = getattr(os, "getloadavg", None)
    if getter is None:
        return None
    try:
        return float(getter()[0])
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------
# alimentation (L106)
# --------------------------------------------------------------------------

def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


def _float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _percent(value) -> float | None:
    number = _float(value)
    if number is None or not 0.0 <= number <= 100.0:
        return None
    return number


def power(base: str | None = None) -> dict:
    """`{"on_ac": bool|None, "battery_percent": float|None}`.

    `base` : un dossier au format /sys/class/power_supply (tests). Sans
    `base` : sysfs sous Linux, `psutil.sensors_battery()` ailleurs (macOS,
    Windows). Inconnu : None — on ne devine pas."""
    if base is not None or is_linux():
        return _power_sysfs(base or POWER_SUPPLY_DIR)
    out: dict = {"on_ac": None, "battery_percent": None}
    ps = _psutil()
    sensor = getattr(ps, "sensors_battery", None) if ps is not None else None
    if sensor is None:
        return out
    try:
        battery = sensor()
    except Exception:
        return out
    if battery is None:  # pas de batterie : poste fixe, serveur
        return out
    out["battery_percent"] = _percent(getattr(battery, "percent", None))
    plugged = getattr(battery, "power_plugged", None)
    if isinstance(plugged, bool):
        out["on_ac"] = plugged
    return out


def _power_sysfs(base: str) -> dict:
    """Secteur (`Mains`, `USB*`, champ `online`) et batteries du SYSTÈME
    (`scope` ≠ `Device` : pas la souris), pourcentage pondéré par la capacité
    quand plusieurs batteries. Sans source de secteur déclarée, l'état de
    charge des batteries tranche (`Discharging` = sur batterie)."""
    out: dict = {"on_ac": None, "battery_percent": None}
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out
    mains: list[bool] = []
    batteries: list[tuple[float, float, str]] = []  # (pourcentage, poids, état)
    for name in names:
        root = os.path.join(base, name)
        kind = (_read(os.path.join(root, "type")) or "").lower()
        if kind in ("mains", "usb", "usb_c", "usb_pd", "usb_pd_drp", "wireless"):
            online = _read(os.path.join(root, "online"))
            if online in ("0", "1", "2"):
                mains.append(online != "0")
        elif kind == "battery":
            if (_read(os.path.join(root, "scope")) or "").lower() == "device":
                continue
            if _read(os.path.join(root, "present")) == "0":
                continue
            percent = _percent((_read(os.path.join(root, "capacity")) or "").rstrip("%")
                               or None)
            poids = 1.0
            for now_key, full_key in (("energy_now", "energy_full"),
                                      ("charge_now", "charge_full")):
                now_v = _float(_read(os.path.join(root, now_key)))
                full_v = _float(_read(os.path.join(root, full_key)))
                if now_v is not None and full_v:
                    if percent is None:
                        percent = max(0.0, min(100.0, 100.0 * now_v / full_v))
                    poids = full_v
                    break
            if percent is None:
                continue
            etat = (_read(os.path.join(root, "status")) or "").lower()
            batteries.append((percent, poids, etat))
    if batteries:
        total = sum(b[1] for b in batteries) or 1.0
        out["battery_percent"] = round(sum(b[0] * b[1] for b in batteries) / total, 1)
    if any(mains):
        out["on_ac"] = True
    elif mains:
        out["on_ac"] = False
    elif batteries:
        etats = {b[2] for b in batteries}
        if "discharging" in etats:
            out["on_ac"] = False
        elif etats & {"charging", "full", "not charging"}:
            out["on_ac"] = True
    return out


# --------------------------------------------------------------------------
# système de fichiers
# --------------------------------------------------------------------------

def mount_of(path: str, mounts: str | None = None) -> tuple[str, str] | None:
    """(point de montage, type) du système de fichiers qui porte `path`, ou
    None. `mounts` : un fichier au format /proc/mounts (tests)."""
    real = os.path.realpath(path)
    entries: list[tuple[str, str]] = []
    if mounts is not None or _proc_ok():
        try:
            with open(mounts or os.path.join(PROC, "mounts"), encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 3:
                        entries.append((parts[1].replace("\\040", " "), parts[2]))
        except OSError:
            return None
    else:
        ps = _psutil()
        if ps is None:
            return None
        try:
            entries = [(p.mountpoint, p.fstype) for p in ps.disk_partitions(all=True)]
        except Exception:
            return None
    best: tuple[str, str] | None = None
    for point, fstype in entries:
        root = point.rstrip("/\\")
        if real == point or real.startswith(root + os.sep) or point in ("/", os.sep):
            if best is None or len(point) > len(best[0]):
                best = (point, fstype)
    return best


def _unescape(field: str) -> str:
    """A path field of /proc/self/mountinfo (octal escapes: `\\040` etc.)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def mountinfo(path: str | None = None) -> list[dict]:
    """The mounts of this process (#306), in mount order: `id` (the mount
    id), `point`, `dev` (an st_dev value), `fstype`, `source`, from
    /proc/self/mountinfo (`path`: a file in that format, tests). Read without touching the mount points: a mount behind a
    directory that denies traversal is listed too. Not Linux, unreadable: []."""
    if path is None:
        if not _proc_ok():
            return []
        path = os.path.join(PROC, "self", "mountinfo")
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                head, sep, tail = line.partition(" - ")
                fields, rest = head.split(), tail.split()
                if not sep or len(fields) < 5 or len(rest) < 2:
                    continue
                major, _, minor = fields[2].partition(":")
                try:
                    dev = os.makedev(int(major), int(minor))
                except ValueError:
                    continue
                out.append({"id": int(fields[0]) if fields[0].isdigit() else None,
                            "point": _unescape(fields[4]), "dev": dev,
                            "fstype": rest[0], "source": _unescape(rest[1])})
    except OSError:
        return []
    return out


def _under(path: str, point: str) -> bool:
    return path == point or path.startswith(point.rstrip(os.sep) + os.sep)


def covering_mount(path: str, mounts: list[dict] | None = None) -> dict | None:
    """The deepest visible mount whose point is `path` or one of its
    parents, by the path's text alone (no stat: works behind an
    untraversable directory). A mount is hidden by any later one on its
    point or on a parent of it (#289 r1: /rescue mounted over /rescue/fs).
    None without mount table."""
    path = os.path.abspath(path)
    best = None
    for entry in mountinfo() if mounts is None else mounts:
        point = entry["point"]
        if best is not None and _under(best["point"], point):
            best = None     # mounted over
        if _under(path, point) and (best is None or len(point) > len(best["point"])):
            best = entry
    return best


def mount_id(path: str) -> int | None:
    """The id of the mount `path` resolves to (#289 r1), the `mnt_id` the
    kernel gives an O_PATH descriptor in /proc/self/fdinfo: no read
    permission needed. None when unreadable or not Linux."""
    try:
        fd = os.open(path, getattr(os, "O_PATH", 0) or os.O_RDONLY)
    except OSError:
        return None
    try:
        text = _read(os.path.join(PROC, "self", "fdinfo", str(fd))) or ""
    finally:
        os.close(fd)
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key == "mnt_id" and value.strip().isdigit():
            return int(value)
    return None


# --------------------------------------------------------------------------
# pressure, CPU time and cgroups (L159d)
# --------------------------------------------------------------------------

#: pressure stall information of the host (Linux 4.20 and later)
PSI_DIR = os.path.join(PROC, "pressure")
#: busy CPU time of the host
PROC_STAT = os.path.join(PROC, "stat")
#: root of the cgroup v2 hierarchy
CGROUP_ROOT = "/sys/fs/cgroup"


def parse_pressure(text: str) -> dict:
    """A PSI file (`some avg10=0.00 avg60=0.00 avg300=0.00 total=0`):
    {line: {key: value}}; unreadable lines are skipped."""
    out: dict = {}
    for line in (text or "").splitlines():
        kind, _, rest = line.strip().partition(" ")
        if kind not in ("some", "full"):
            continue
        values = {}
        for item in rest.split():
            key, _, value = item.partition("=")
            number = _float(value)
            if number is not None:
                values[key] = number
        out[kind] = values
    return out


def pressure(resource: str, base: str | None = None) -> dict:
    """PSI of `resource` (`cpu`, `memory`, `io`), parsed; {} when unknown
    (outside Linux, before Linux 4.20, `psi=0`). `base`: a folder in the
    format of /proc/pressure, for the tests."""
    if base is None and not is_linux():
        return {}
    return parse_pressure(_read(os.path.join(base or PSI_DIR, resource)) or "")


def cgroup_pressure(resource: str, path: str | None = None) -> dict:
    """PSI of a cgroup v2 (`<path>/<resource>.pressure`), parsed; {} when
    unreadable. The files are named `cpu.pressure`, `memory.pressure` and
    `io.pressure`, unlike /proc/pressure's `cpu`, `memory`, `io`."""
    text = _read(os.path.join(path, resource + ".pressure")) if path else None
    return parse_pressure(text or "")


def cpu_busy_seconds(stat: str | None = None) -> float | None:
    """Busy CPU time of the host since boot (line `cpu` of /proc/stat), in
    seconds: everything but `idle` and `iowait`; `guest` and `guest_nice`
    are already counted in `user` and `nice`. None when unknown. `stat`: a
    file in the format of /proc/stat, for the tests."""
    if stat is None and not is_linux():
        return None
    for line in (_read(stat or PROC_STAT) or "").splitlines():
        fields = line.split()
        if not fields or fields[0] != "cpu":
            continue
        try:
            ticks = [float(x) for x in fields[1:9]]
        except ValueError:
            return None
        while len(ticks) < 8:
            ticks.append(0.0)
        user, nice, system, _idle, _iowait, irq, softirq, steal = ticks
        try:
            hz = float(os.sysconf("SC_CLK_TCK"))
        except (AttributeError, OSError, ValueError):
            hz = 100.0
        return (user + nice + system + irq + softirq + steal) / (hz or 100.0)
    return None


def cgroup_cpu_seconds(path: str) -> float | None:
    """CPU time used by a cgroup (`cpu.stat`, `usage_usec`), in seconds."""
    for line in (_read(os.path.join(path, "cpu.stat")) or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "usage_usec":
            number = _float(value)
            return None if number is None else number / 1e6
    return None


def cgroup_memory_bytes(path: str) -> int | None:
    """Memory charged to a cgroup (`memory.current`), in bytes."""
    number = _float(_read(os.path.join(path, "memory.current")))
    return None if number is None else int(number)


def cgroup_cpu_max(path: str | None) -> tuple[float | None, float | None]:
    """`(quota_us, period_us)` from a cgroup's `cpu.max`; quota is None for
    `max` (no limit) and both are None when unreadable. The quota is a
    microsecond budget per period, not a number of CPUs."""
    text = _read(os.path.join(path, "cpu.max")) if path else None
    if not text:
        return None, None
    fields = text.split()
    if len(fields) != 2:
        return None, None
    period = _float(fields[1])
    if period is None or period <= 0:
        return None, None
    if fields[0] == "max":
        return None, period
    quota = _float(fields[0])
    return (None, period) if quota is None else (quota, period)


def cgroup_cpu_stat(path: str | None) -> dict:
    """The integer counters of a cgroup's `cpu.stat` (`usage_usec`,
    `nr_periods`, `nr_throttled`, `throttled_usec`, `burst_usec`…); {} when
    unreadable. They are cumulative: a share needs two readings."""
    out: dict = {}
    text = _read(os.path.join(path, "cpu.stat")) if path else None
    for line in (text or "").splitlines():
        key, _, value = line.partition(" ")
        if not key or not value:
            continue
        number = _float(value)
        if number is not None:
            out[key] = int(number)
    return out


def cgroup_memory_max(path: str | None) -> int | None:
    """The memory ceiling of a cgroup (`memory.max`), None when unreadable or
    `max` (no ceiling). `memory.current` is `cgroup_memory_bytes`."""
    text = _read(os.path.join(path, "memory.max")) if path else None
    if not text or text.strip() == "max":
        return None
    number = _float(text)
    return None if number is None else int(number)


# --------------------------------------------------------------------------
# btrfs allocation (#246)
# --------------------------------------------------------------------------

#: sysfs root (tests pass a fake tree)
SYSFS = "/sys"
#: unprivileged btrfs ioctls (linux/btrfs.h): _IOR(0x94, 31, 1024 bytes) and
#: _IOWR(0x94, 30, 4096 bytes)
BTRFS_IOC_FS_INFO = (2 << 30) | (1024 << 16) | (0x94 << 8) | 31
BTRFS_IOC_DEV_INFO = (3 << 30) | (4096 << 16) | (0x94 << 8) | 30
#: offset of `path` in btrfs_ioctl_dev_info_args (devid, uuid, bytes_used,
#: total_bytes, fsid, unused[377]): empty for a missing device
BTRFS_DEV_PATH = 8 + 16 + 8 + 8 + 16 + 377 * 8
#: total_bytes, then every space-info counter the kernel deducts from it
#: (btrfs_space_info_used, fs/btrfs/space-info.h); bytes_zone_unusable too,
#: when the kernel has it
BTRFS_UNAVAILABLE = ("total_bytes", "bytes_used", "bytes_may_use", "bytes_reserved",
                     "bytes_pinned", "bytes_readonly")


def _int_file(path: str) -> int | None:
    value = _read(path)
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def btrfs_fs_info(path: str) -> tuple[str, list[tuple[int, int]] | None] | None:
    """(fsid as hex, (size, allocated bytes) of each device as the
    filesystem uses it) of the filesystem visible at `path`, through the
    unprivileged BTRFS_IOC_FS_INFO and BTRFS_IOC_DEV_INFO ioctls on `path`
    itself: the kernel resolves the path, overmounts and propagated mounts
    included. None when not btrfs or the ioctls are unavailable; the devices
    alone are None when one does not answer. The size is the device's
    `total_bytes` in the chunk tree, which can be smaller than the block
    device (filesystem shrunk, device grown without `btrfs filesystem
    resize`); the allocated bytes its `bytes_used`, the chunks carved on it
    (#252) — all of its size for a missing device (DEV_INFO still answers,
    with an empty path): nothing can be allocated on it."""
    try:
        import fcntl
        import struct
        fd = os.open(path, os.O_RDONLY)
    except (ImportError, OSError):
        return None
    try:
        info = bytearray(1024)
        try:
            fcntl.ioctl(fd, BTRFS_IOC_FS_INFO, info)
        except OSError:         # ENOTTY: not btrfs
            return None
        max_id, count = struct.unpack_from("=QQ", info)
        fsid = bytes(info[16:32]).hex()
        devices: list[tuple[int, int]] = []
        for devid in range(1, max_id + 1):
            dev = bytearray(4096)
            struct.pack_into("=Q", dev, 0, devid)
            try:
                fcntl.ioctl(fd, BTRFS_IOC_DEV_INFO, dev)
            except OSError:     # ENODEV: a device id freed by `device remove`
                continue
            used, size = struct.unpack_from("=QQ", dev, 24)
            if not dev[BTRFS_DEV_PATH:BTRFS_DEV_PATH + 1].strip(b"\0"):
                used = size     # #311 r1: a missing device (empty path) takes nothing
            devices.append((size, used))
        return fsid, (devices if devices and len(devices) == count else None)
    except struct.error:
        return None
    finally:
        os.close(fd)


#: copies of a metadata chunk on distinct devices, per mirrored profile (the
#: sysfs name of its directory under allocation/<kind>/)
BTRFS_MIRRORS = {"raid1": 2, "raid1c3": 3, "raid1c4": 4}
#: the kernel's stripe unit (volumes.h): a device with less room holds no
#: chunk, and every stripe is a multiple of it
BTRFS_STRIPE_LEN = 64 * 1024
#: parity stripes and minimum devices of a parity profile
BTRFS_PARITY = {"raid5": (1, 2), "raid6": (2, 3)}


def _mirrored(free: list[int], copies: int) -> int:
    """What chunks of `copies` copies, each copy on a distinct device, can
    still take of the per-device `free` space: the smallest, for j from 0 to
    copies - 1, of (free outside the j largest devices) / (copies - j) — for
    RAID1 min(sum / 2, sum - largest). The kernel caps a chunk (1 GiB of
    metadata at most) and gives each one the devices with the most room,
    which spreads it that evenly."""
    largest = sorted(free, reverse=True)
    return min((sum(free) - sum(largest[:j])) // (copies - j) for j in range(copies))


def _striped_parity(free: list[int], parity: int, devs_min: int) -> int:
    """What RAID5/6 chunks can still take of the per-device `free` space:
    each chunk spans every device with room, its stripe the smallest room
    among them, `parity` of its stripes parity; none below `devs_min`."""
    left = [f for f in free if f > 0]
    growth = 0
    while len(left) >= devs_min:
        stripe = min(left)
        growth += stripe * (len(left) - parity)
        left = [f - stripe for f in left if f > stripe]
    return growth


def _raid10(free: list[int]) -> int:
    """What RAID10 chunks can still take of the per-device `free` space
    (#311 r1, r2), in whole stripes (`BTRFS_STRIPE_LEN`). The kernel
    (fs/btrfs/volumes.c, `btrfs_raid_array`: devs_min 2, devs_increment 2
    since 5.15) gives each chunk the devices with the most room, as many as
    there are rounded down to an even number, its stripes equal — the
    smallest room among them, 1 GiB at most — half of them copies. Unlike
    RAID1 a small device fills with the others: [100 GiB, 400 MiB x 3] holds
    800 MiB, not 1200; and two devices still hold chunks once the others are
    full.

    Simulated by events, not by chunks (O(n log n), however large the
    devices): with an even number of devices all of them shrink together
    until the smallest is full; with an odd number the one left out is one
    of the smallest, those tied at the minimum taking turns: together they
    shrink at (t - 1) / t of the others' pace, until a larger device comes
    down to them or they are full. That turn-taking is continuous, the
    kernel's is chunk by chunk: the result is an approximation, the limit of
    small chunks (L229e). Against an allocator of one-stripe chunks it is
    never above and at most one stripe below ([1, 1, 1, 1, 2] stripes: 2,
    the allocator 3); against chunks of k stripes, within -k/2 and +k, on
    every case of up to 6 devices checked (tests/test_246_btrfs_guard.py)."""
    above = sorted(f // BTRFS_STRIPE_LEN for f in free if f >= BTRFS_STRIPE_LEN)
    shift = low = Fraction(0)   # all above shrink alike; the tied smallest: `low`
    tied = growth = at = 0      # above[at:] are still above
    while True:
        if not low:             # the smallest are full: the next ones are
            tied = 0
            if at < len(above):
                low = above[at] - shift
        while at < len(above) and above[at] - shift == low:
            at += 1
            tied += 1
        n = tied + len(above) - at
        if n < 2:
            return int(growth) * BTRFS_STRIPE_LEN
        if n % 2 == 0:          # every device, until the smallest is full
            span, pace = low, 1
        else:                   # the smallest take turns being left out
            pace = Fraction(tied - 1, tied)
            span = min(([(above[at] - shift - low) * tied] if at < len(above) else [])
                       + ([low / pace] if pace else []))
        growth += span * (n - n % 2) / 2
        shift += span
        low -= span * pace


def btrfs_growth(profile: str | None, free: list[int], copies: int) -> int:
    """What metadata of `profile` (the sysfs name, None when the kernel
    names none) can still grow into, given each device's unallocated
    `free` bytes (#252): single and RAID0 all of it, DUP half of each
    device, a mirror (RAID1, RAID1C3, RAID1C4) only what its copies
    find on distinct devices, RAID10 what equal stripes on an even number of
    devices leave (`_raid10`) — two devices, the smaller full, leave RAID1
    nothing — RAID5/6 the stripes left. An unknown profile reads as
    `copies` copies (disk_total / total_bytes, rounded up): on one device
    DUP, on several a mirror, the smaller of what it could be."""
    free = [f - f % BTRFS_STRIPE_LEN for f in free]     # whole stripes only (L229e)
    if profile in ("single", "raid0"):
        return sum(free)
    if profile == "dup":
        return sum(f // 2 for f in free)
    if profile in BTRFS_MIRRORS:
        return _mirrored(free, BTRFS_MIRRORS[profile])
    if profile == "raid10":
        return _raid10(free)
    if profile in BTRFS_PARITY:
        return _striped_parity(free, *BTRFS_PARITY[profile])
    if copies <= 1:
        return sum(free)
    if len(free) == 1:
        return free[0] // copies
    return _mirrored(free, copies)


def btrfs_allocation(path: str | None, *, sysfs: str | None = None, fs_info=None) -> dict:
    """`btrfs_unallocated_bytes` and `btrfs_metadata_headroom_bytes` of the
    btrfs filesystem visible at `path`, read without root.

    The 2026-10-11 outage: btrfs had 1 MiB unallocated and no metadata left
    while `df` still showed 4.7 then 16 GB free — `statvfs` does not see
    chunk allocation. The filesystem is the one `fs_info` (`btrfs_fs_info`
    by default) finds at `path`, read under /sys/fs/btrfs/<its fsid>.

    unallocated = sum of the device sizes the filesystem uses - sum of the
    `disk_total` of every space-info directory under `allocation/` (data,
    metadata, system, and mixed, data-reloc, metadata-treelog where the
    kernel has them); without those sizes it is unknown — the block device
    can be larger than the filesystem, its size would invent free space.

    Metadata headroom = what metadata can still take: `total_bytes` minus
    every counter the kernel holds unavailable (`bytes_used`,
    `bytes_may_use`, `bytes_reserved`, `bytes_pinned`, `bytes_readonly`,
    `bytes_zone_unusable`), 0 when they exceed it, PLUS the unallocated
    space metadata can still grow into (`btrfs_growth`: per device and per
    profile, #252) — btrfs grows metadata into unallocated space, a small
    metadata group on a filesystem with room to spare is no shortage. The
    profile is the directory under the metadata kind (`dup`, `raid1`...);
    during a conversion there are two, the smaller growth is read. Read
    from `metadata` (from `mixed` on a mixed-group filesystem); unknown when
    unallocated is. Not btrfs, not Linux, or unreadable: None (no guard
    fires on an unknown)."""
    out: dict = {"btrfs_unallocated_bytes": None, "btrfs_metadata_headroom_bytes": None}
    if not path or (fs_info is None and not is_linux()):
        return out
    found = (fs_info or btrfs_fs_info)(path)
    if found is None:
        return out
    fsid, devices = found
    if len(fsid) != 32:
        return out
    uuid = "-".join((fsid[:8], fsid[8:12], fsid[12:16], fsid[16:20], fsid[20:]))
    allocation = os.path.join(sysfs or SYSFS, "fs", "btrfs", uuid, "allocation")
    try:
        kinds = sorted(name for name in os.listdir(allocation)
                       if os.path.isdir(os.path.join(allocation, name)))
    except OSError:
        return out
    carved = [_int_file(os.path.join(allocation, kind, "disk_total")) for kind in kinds]
    if not kinds or None in carved or not devices:
        return out
    unallocated = max(0, sum(size for size, _ in devices) - sum(carved))
    out["btrfs_unallocated_bytes"] = unallocated
    meta_kind = os.path.join(allocation, "metadata" if "metadata" in kinds else "mixed")
    meta = [_int_file(os.path.join(meta_kind, name)) for name in BTRFS_UNAVAILABLE]
    disk_total = _int_file(os.path.join(meta_kind, "disk_total"))
    if None in meta or not meta[0] or not disk_total:
        return out
    # bytes_zone_unusable only exists from Linux 5.12 (zoned devices)
    zone = _int_file(os.path.join(meta_kind, "bytes_zone_unusable")) or 0
    free = [max(0, size - used) for size, used in devices]
    copies = -(-disk_total // meta[0])
    try:
        profiles = [name for name in os.listdir(meta_kind)
                    if os.path.isdir(os.path.join(meta_kind, name))] or [None]
    except OSError:
        profiles = [None]
    growth = min(btrfs_growth(profile, free, copies) for profile in profiles)
    out["btrfs_metadata_headroom_bytes"] = max(0, meta[0] - sum(meta[1:]) - zone) + growth
    return out


# --------------------------------------------------------------------------
# the process's own cgroup and the boot (L159e: the capacity guard's freeze)
# --------------------------------------------------------------------------

#: identifier of the current boot, new at every boot
BOOT_ID = os.path.join(PROC, "sys", "kernel", "random", "boot_id")
#: the boot clock as a shell reads it: seconds since the boot, suspend
#: included (CLOCK_BOOTTIME), first field
UPTIME = os.path.join(PROC, "uptime")

#: test/recovery override of the file that names this process's cgroup;
#: empty means the real `/proc/self/cgroup`
OWN_CGROUP_FILE_ENV = "AMEESH_OWN_CGROUP_FILE"
#: test override of the cgroup v2 directory itself (highest priority)
CGROUP_DIR_ENV = "AMEESH_CGROUP_DIR"
#: the cgroup v2 hierarchy root (`AMEESH_CGROUP_ROOT` moves it for the tests
#: and for a chrooted runner; the same name the resources layer uses)
CGROUP_ROOT_ENV = "AMEESH_CGROUP_ROOT"


def own_cgroup(path: str | None = None) -> str | None:
    """The cgroup v2 path of this process (`/system.slice/x.service`), None
    when unknown. `path`: a file in the format of /proc/self/cgroup;
    `AMEESH_OWN_CGROUP_FILE` does the same for a test or a chrooted runner."""
    if path is None and not is_linux():
        explicit = os.environ.get(OWN_CGROUP_FILE_ENV)
        if not explicit:
            return None
        path = explicit
    if path is None:
        path = os.environ.get(OWN_CGROUP_FILE_ENV) or os.path.join(PROC, "self", "cgroup")
    for line in (_read(path) or "").splitlines():
        if line.startswith("0::"):
            return line[3:] or "/"
    return None


def cgroup_dir(path: str | None = None, root: str | None = None) -> str | None:
    """The absolute cgroup v2 directory of this process, None when unknown.

    `path` wins (`AMEESH_CGROUP_DIR` when not given): the tests point it at a
    fake tree, and a supervised runner can name its own. Otherwise the
    process's cgroup path is resolved under `root`
    (`AMEESH_CGROUP_ROOT`, `/sys/fs/cgroup`). Inside a container with a
    cgroup namespace the path reads `/`, so the root itself is the container
    cgroup — the building block this lot needs."""
    if path:
        return path
    explicit = os.environ.get(CGROUP_DIR_ENV)
    if explicit:
        return explicit
    rel = own_cgroup()
    if rel is None:
        return None
    base = root or os.environ.get(CGROUP_ROOT_ENV) or CGROUP_ROOT
    return base if rel == "/" else os.path.join(base, rel.lstrip("/"))


#: files a container runtime leaves behind (Docker, Podman)
CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")
#: environment variables a Kubernetes pod (or a container manager) sets
CONTAINER_ENV = ("KUBERNETES_SERVICE_HOST", "CONTAINER", "container")
#: fragments of the cgroup path that name a container runtime
CONTAINER_CGROUP_MARKERS = ("docker", "kubepods", "containerd", "libpod", "lxc")


def in_container(path: str | None = None, root: str | None = None) -> bool:
    """Is this process running inside a container?

    Signals, from the strongest: `AMEESH_CONTAINER` (`1`/`0`, an explicit
    answer for an unusual runtime), Kubernetes' service variables, the
    runtime's marker file, a cgroup path named after a runtime. In a cgroup
    namespace (`/proc/self/cgroup` reads `0::/`), the root cgroup carrying a
    finite `cpu.max` or `memory.max` is the runtime's cgroup: also a
    container. None of these is guessed: no signal means `False` (a
    workstation)."""
    override = os.environ.get("AMEESH_CONTAINER")
    if override is not None:
        return override.strip().lower() in ("1", "true", "yes", "on")
    if any(os.environ.get(key) for key in CONTAINER_ENV):
        return True
    if any(os.path.exists(marker) for marker in CONTAINER_MARKERS):
        return True
    rel = own_cgroup(path)
    if rel is None:
        return False
    if rel != "/" and any(marker in rel for marker in CONTAINER_CGROUP_MARKERS):
        return True
    if rel == "/" or path is not None:
        if path is not None:
            base = root or os.environ.get(CGROUP_ROOT_ENV) or CGROUP_ROOT
            directory = base if rel == "/" else os.path.join(base, rel.lstrip("/"))
        else:
            directory = cgroup_dir(root=root)
        if not directory:
            return False
        quota, _period = cgroup_cpu_max(directory)
        return quota is not None or cgroup_memory_max(directory) is not None
    return False


def own_cgroup_bounded(path: str | None = None, root: str | None = None) -> bool:
    """Does the process's own cgroup impose a finite CPU or memory limit?

    A systemd service with `CPUQuota=`/`MemoryMax=` counts, like a container:
    measuring it says more about this process than the node-wide load. A
    cgroup without either limit says nothing (own-cgroup pressure would then
    be blind); callers fall back to the host scope."""
    directory = path or cgroup_dir(root=root)
    if not directory:
        return False
    quota, _period = cgroup_cpu_max(directory)
    return quota is not None or cgroup_memory_max(directory) is not None


def boot_id(path: str | None = None) -> str | None:
    """The identifier of the current boot, None when unknown."""
    if path is None and not is_linux():
        return None
    return _read(path or BOOT_ID) or None


def boottime() -> float | None:
    """Seconds since the boot, on a clock the wall clock never moves
    (CLOCK_BOOTTIME); None where it does not exist."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None:
        return None
    try:
        return time.clock_gettime(clock)
    except OSError:
        return None
