#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#11710 — arrêter les boucles résidentes restées de N au retour vers N-1.

Les passes courtes de #11710 sont des services `Type=simple` (`role run
--loop S -- ... notify --interval ... --only ...`). Au retour vers un CLI
N-1, `ameesh role timers --install` réécrit leurs unités en oneshot et
recharge les minuteries, mais ne stoppe pas les processus résidents déjà
actifs : ils continuent à exécuter N et empêchent la minuterie N-1 de
démarrer son oneshot.

Joué après la repose des unités par le CLI installé, ce helper arrête les
services de rôle actifs dont l'unité sur disque n'est plus résidente et dont
le MainPID porte encore `--loop`, puis prouve que l'ancien processus est mort
et qu'aucune nouvelle boucle ne prend sa place. Un service N-1 oneshot en
cours, dont la ligne de commande ne porte pas `--loop`, n'est pas touché.

Ce fichier est volontairement autonome (ni base, ni import d'ameesh) : les
scripts de mise à jour l'envoient à l'hôte et l'exécutent avec le python du
compte, avant ou après la bascule.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

GLOB = "ameesh-role-*.service"


def systemd_dir() -> Path:
    override = (os.environ.get("AMEESH_SYSTEMD_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "systemd" / "user"


def unit_is_resident(path: Path) -> bool:
    """L'unité sur disque est-elle encore une boucle résidente (#11710) ?"""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        if line.strip() == "Type=simple":
            return True
        if line.startswith("ExecStart=") and "--loop" in line.split():
            return True
    return False


def systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args],
                          capture_output=True, text=True)


def main_pid(unit: str) -> tuple[int | None, str]:
    result = systemctl("show", "-p", "MainPID", "--value", unit)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:200]
        return None, detail or "exit %d" % result.returncode
    text = (result.stdout or "").strip()
    if not text:
        return 0, ""
    try:
        return int(text), ""
    except ValueError:
        return None, text[:200]


def cmdline(pid: int) -> list[str]:
    try:
        raw = Path("/proc/%d/cmdline" % pid).read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace")
            for part in raw.split(b"\0") if part]


def alive(pid: int) -> bool:
    try:
        stat = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8",
                                                     errors="replace")
    except OSError:
        return False
    # format : pid (comm) state ... ; « Z » est un zombie, déjà mort.
    clos = stat.rfind(")")
    state = stat[clos + 2:clos + 3] if clos >= 0 else ""
    if state == "Z":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def active_role_units() -> tuple[list[str], str]:
    result = systemctl("list-units", "--plain", "--no-legend",
                       "--type=service", GLOB)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:200]
        return [], detail or "exit %d" % result.returncode
    units = []
    for line in (result.stdout or "").splitlines():
        fields = line.split()
        if len(fields) < 3 or not fields[0].startswith("ameesh-role-"):
            continue
        if fields[2] not in ("active", "activating", "reloading"):
            continue
        units.append(fields[0])
    return sorted(set(units)), ""


def run() -> int:
    units, error = active_role_units()
    if error:
        print("boucles résidentes : lecture systemd impossible (%s)" % error,
              file=sys.stderr)
        return 1
    errors = []
    stopped = 0
    for unit in units:
        path = systemd_dir() / unit
        if unit_is_resident(path):
            continue  # l'unité posée reste résidente (CLI N) : rien à faire
        pid, detail = main_pid(unit)
        if pid is None:
            errors.append("%s : MainPID illisible (%s)" % (unit, detail))
            continue
        if not pid or not alive(pid):
            continue
        if "--loop" not in cmdline(pid):
            continue  # oneshot N-1 ou passage déjà remplacé
        result = systemctl("stop", unit)
        if result.returncode != 0:
            reason = (result.stderr or result.stdout or "").strip()[:200]
            errors.append("%s : arrêt impossible (%s)"
                          % (unit, reason or "exit %d" % result.returncode))
            continue
        if alive(pid):
            errors.append("%s : le processus résident %d vit encore après "
                          "l'arrêt" % (unit, pid))
            continue
        # La minuterie peut avoir déjà relancé un oneshot N-1 ; il ne doit
        # pas être une nouvelle boucle résidente.
        again, detail = main_pid(unit)
        if again is None:
            errors.append("%s : MainPID illisible après arrêt (%s)"
                          % (unit, detail))
            continue
        if again and alive(again) and "--loop" in cmdline(again):
            errors.append("%s : une boucle résidente %d tourne encore"
                          % (unit, again))
            continue
        print("boucle résidente arrêtée : %s (pid %d)" % (unit, pid))
        stopped += 1
    for message in errors:
        print("boucles résidentes : " + message, file=sys.stderr)
    if errors:
        return 1
    if not stopped:
        print("boucles résidentes : aucune à arrêter")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
