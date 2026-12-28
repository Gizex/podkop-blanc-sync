#!/usr/bin/env python3
"""Shared OpenWrt installer and SDK payload builder."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

SOURCE = Path(__file__).resolve().parents[1]
SHARE = "usr/share/podkop-subscriptions"
PLUGIN = "usr/libexec/rpcd/podkop.subscriptions"
CLI = "usr/bin/podkop-blanc-sync"
CONFIG = "etc/config/podkop_subscriptions"
CRONTAB = "etc/crontabs/root"
CRON = f"*/5 * * * * /{PLUGIN} tick\n"
JOB = re.compile(r"^\s*(?:\S+\s+){5}(?:/usr/bin/podkop-blanc-sync(?:\s+--probe)?|/usr/libexec/rpcd/podkop\.subscriptions\s+tick)\s*$")
DATA = "etc/podkop-sub"
INSTALL_LOCK = "var/run/podkop-subscriptions-install.lock"
VERSION = f"{SHARE}/VERSION"
PODKOP_INSTALLER = "https://raw.githubusercontent.com/itdoginfo/podkop/0.7.24/install.sh"
PODKOP_SHA256 = "292da42b060f2eea935de80e3dd9ace4bb980a9559afb1af175f4468b7c9263f"
FILES = {
    CLI: "podkop-blanc-sync.py",
    PLUGIN: "backend/podkop.subscriptions",
    f"{SHARE}/install.sh": "install.sh",
    f"{SHARE}/manage.py": "scripts/manage.py",
    f"{SHARE}/update.py": "scripts/update.py",
    VERSION: "VERSION",
    f"{SHARE}/routes.py": "backend/routes.py",
}
for preset in ("blanc", "sirius", "generic"):
    FILES[f"{SHARE}/presets/{preset}.json"] = f"presets/{preset}.json"
for resource in (
    "www/luci-static/resources/view/podkop-subscriptions.js",
    "www/luci-static/resources/podkop-subscriptions.css",
    "usr/share/luci/menu.d/luci-app-podkop-subscriptions.json",
    "usr/share/rpcd/acl.d/luci-app-podkop-subscriptions.json",
):
    FILES[resource] = f"luci/{resource}"


def atomic_write(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
        try:
            temp.write(data)
            temp.flush()
            name.chmod(mode)
            name.replace(path)
        finally:
            name.unlink(missing_ok=True)


def payload(root, files=None):
    for dest, src in FILES.items():
        data = (SOURCE / src).read_bytes() if files is None else files[dest]
        if not isinstance(data, bytes) or not data.strip():
            raise ValueError(f"Invalid file: {src}")
        if src.endswith(".json"):
            json.loads(data)
        if dest == PLUGIN or src.endswith(".py"):
            compile(data, src, "exec")
        mode = 0o755 if dest in (CLI, PLUGIN) or src.endswith(".sh") else 0o644
        atomic_write(root / dest, data, mode)


def ensure_podkop(root):
    binary = root / "usr/bin/podkop"
    if os.access(binary, os.X_OK):
        return
    if any((root / path).exists() for path in ("etc/init.d/podkop", "etc/config/podkop", "usr/bin/podkop")):
        raise RuntimeError("Incomplete Podkop installation. Repair Podkop before retrying.")
    # Upstream selects apk/opkg and asks about conflicts and translations.
    with tempfile.TemporaryDirectory() as folder:
        script = Path(folder) / "install.sh"
        subprocess.run(["wget", "-O", script, PODKOP_INSTALLER], check=True, timeout=90)
        if hashlib.sha256(script.read_bytes()).hexdigest() != PODKOP_SHA256:
            raise RuntimeError("Podkop installer checksum mismatch")
        subprocess.run(["sh", script], check=True, input=None if sys.stdin.isatty() else b"n\n")
    if not os.access(binary, os.X_OK):
        raise RuntimeError("Podkop installation failed. Check the package manager output.")


def service(root, name, action):
    subprocess.run([root / "etc/init.d" / name, action], timeout=30, check=True)


def cron(root, jobs):
    path = root / CRONTAB
    old = path.read_text() if path.exists() else ""
    kept = "".join(line for line in old.splitlines(True) if not JOB.match(line))
    if kept and not kept.endswith("\n"):
        kept += "\n"
    new = kept + "".join(jobs)
    if old != new:
        atomic_write(path, new.encode(), 0o600)
    if jobs:
        service(root, "cron", "enable")
    if old != new or jobs:
        service(root, "cron", "reload")


def refresh(root, *, verify):
    for cache in (root / "tmp").glob("luci-indexcache*"):
        if cache.is_file():
            cache.unlink()
    service(root, "rpcd", "reload")
    if verify:
        for _ in range(25):
            result = subprocess.run(["ubus", "list", "podkop.subscriptions"],
                                    capture_output=True, timeout=3)
            if b"podkop.subscriptions" in result.stdout.splitlines():
                return
            time.sleep(0.2)
        raise RuntimeError("rpcd did not register podkop.subscriptions")


def backup(root, items=(*FILES, CONFIG, CRONTAB)):
    directory = root / DATA
    saved = Path(tempfile.mkdtemp(dir=directory, prefix=".backup-"))
    try:
        for item in items:
            path = root / item
            if path.exists():
                (saved / item).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, saved / item)
    except BaseException:
        shutil.rmtree(saved)
        raise
    return saved


class RollbackError(RuntimeError):
    """The previous Perekop installation could not be restored or verified."""


def check_software(root, version):
    refresh(root, verify=True)
    result = subprocess.run(["ubus", "call", "podkop.subscriptions", "status"],
                            capture_output=True, timeout=15, check=True)
    status = json.loads(result.stdout)
    if status.get("ok") is not True or status.get("software", {}).get("current") != version:
        raise RuntimeError("Perekop health check failed")


def upgrade(root, files, version):
    """Replace only Perekop code. The caller holds the subscription worker lock."""
    if files.keys() != FILES.keys() or files[VERSION].strip() != version.encode():
        raise ValueError("Incompatible Perekop release")
    directory = root / DATA
    saved = directory / ".code-rollback"
    with (root / INSTALL_LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for item in FILES:
            target = root / item
            if not target.is_file() or target.resolve() != target:
                raise ValueError(f"Invalid installation: {item}")
        if directory.resolve() != directory or saved.is_symlink():
            raise ValueError("Invalid backup path")
        previous = (root / VERSION).read_text().strip()
        # Stage on the same filesystem so a full disk fails before replacing live code.
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            stage = Path(tmp)
            payload(stage, files)
            snapshot = backup(root, FILES)
            changed = []
            try:
                for item in FILES:
                    (stage / item).replace(root / item)
                    changed.append(item)
                check_software(root, version)
                if saved.exists():
                    shutil.rmtree(saved)
                snapshot.rename(saved)
            except BaseException:
                failure = None
                for item in reversed(changed):
                    try:
                        (snapshot / item).replace(root / item)
                    except OSError as exc:
                        failure = exc
                if changed:
                    try:
                        check_software(root, previous)
                    except Exception as exc:
                        failure = exc
                if failure:
                    raise RollbackError("Perekop rollback failed") from failure
                shutil.rmtree(snapshot)
                raise


def restore(root, saved):
    if not saved.is_dir():
        raise RuntimeError("No installer backup found")
    cron(root, [])
    for item in [*FILES, CONFIG]:
        original = saved / item
        target = root / item
        if original.exists():
            atomic_write(target, original.read_bytes(), original.stat().st_mode & 0o777)
        else:
            target.unlink(missing_ok=True)
    tab = saved / CRONTAB
    previous = tab.read_text().splitlines(True) if tab.exists() else []
    cron(root, [line for line in previous if JOB.match(line)])
    refresh(root, verify=False)


def activate(root, defer):
    subprocess.run([root / PLUGIN, "migrate"], timeout=30, check=True)
    refresh(root, verify=True)
    if not defer:
        cron(root, [CRON])


def run(root, action, defer=False):
    directory = root / DATA
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    saved = directory / ".rollback"
    if action == "install":
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            payload(stage)
            ensure_podkop(root)
            previous = backup(root)
            try:
                cron(root, [])
                for item in FILES:
                    path = stage / item
                    atomic_write(root / item, path.read_bytes(), path.stat().st_mode & 0o777)
                activate(root, defer)
            except BaseException:
                print(f"Installation failed, restoring {previous}")
                restore(root, previous)
                raise
            if saved.exists():
                shutil.rmtree(saved)
            previous.rename(saved)
            print(f"Installed. Backup: {saved}")
    elif action == "rollback":
        restore(root, saved)
    elif action == "enable":
        if not (root / PLUGIN).is_file():
            raise RuntimeError("Install the application first")
        cron(root, [CRON])
    elif action == "postinst":
        activate(root, False)
    elif action in ("uninstall", "prerm"):
        cron(root, [])
        if action == "uninstall":
            for item in FILES:
                (root / item).unlink(missing_ok=True)
            refresh(root, verify=False)


if __name__ == "__main__":
    os.umask(0o022)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["install", "uninstall", "rollback", "enable", "stage", "postinst", "prerm"])
    parser.add_argument("--defer-cron", action="store_true")
    parser.add_argument("--dest", type=Path)
    args = parser.parse_args()
    if args.action == "stage":
        if not args.dest:
            parser.error("stage requires --dest")
        payload(args.dest)
    else:
        if os.getuid() != 0:
            parser.error("Run as root on OpenWrt")
        with (Path("/") / INSTALL_LOCK).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(Path("/"), args.action, args.defer_cron)
