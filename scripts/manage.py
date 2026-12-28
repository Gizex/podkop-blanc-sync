#!/usr/bin/env python3
"""Shared OpenWrt installer and SDK payload builder."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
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
FILES = {
    CLI: "podkop-blanc-sync.py",
    PLUGIN: "backend/podkop.subscriptions",
    f"{SHARE}/install.sh": "install.sh",
    f"{SHARE}/manage.py": "scripts/manage.py",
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


def payload(root):
    for dest, src in FILES.items():
        data = (SOURCE / src).read_bytes()
        if src.endswith(".json"):
            json.loads(data)
        if dest in (PLUGIN, CLI):
            compile(data, src, "exec")
        mode = 0o755 if dest in (CLI, PLUGIN) or src.endswith(".sh") else 0o644
        atomic_write(root / dest, data, mode)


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


def backup(root):
    directory = root / DATA
    saved = Path(tempfile.mkdtemp(dir=directory, prefix=".backup-"))
    for item in [*FILES, CONFIG, CRONTAB]:
        path = root / item
        if path.exists():
            (saved / item).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, saved / item)
    return saved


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
        with Path("/var/run/podkop-subscriptions-install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(Path("/"), args.action, args.defer_cron)
