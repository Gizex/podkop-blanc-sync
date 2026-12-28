"""Fetch only Perekop releases. No URLs or target paths come from LuCI."""
import hashlib
import json
from pathlib import Path
import re
import time
import urllib.request

REPO = "Gizex/podkop-blanc-sync"
RELEASES = f"https://github.com/{REPO}/releases"
MANIFEST = f"{RELEASES}/latest/download/perekop-release.json"
ASSET = "perekop.json"
CACHE = Path("/var/lib/podkop-sub/software.json")
VERSION = Path(__file__).with_name("VERSION")
DAY = 86400
LIMIT = 1024 * 1024


def number(tag):
    match = re.fullmatch(r"v(\d{1,6})\.(\d{1,6})\.(\d{1,6})(-dev)?", tag)
    if not match:
        raise ValueError("Invalid version")
    return (*map(int, match.groups()[:3]), not match[4])


def status():
    current = VERSION.read_text().strip()
    try:
        info = json.loads(CACHE.read_text())
        if not isinstance(info, dict) or not isinstance(info.get("attempt"), int):
            raise ValueError("Bad cache")
        available = False
        if "digest" in info:
            tag = number(info["latest"])
            available = bool(tag[-1] and tag > number(current)
                             and re.fullmatch(r"sha256:[a-f0-9]{64}", info["digest"]))
        return {**info, "current": current, "available": available}
    except (OSError, ValueError, TypeError, KeyError):
        return {"current": current, "available": False}


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Perekop"})
    with urllib.request.urlopen(request, timeout=12) as response:
        if not response.url.startswith("https://"):
            raise ValueError("HTTPS required")
        data = response.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Oversized release")
    return data


def latest(current):
    release = json.loads(fetch(MANIFEST))
    tag = release["version"]
    if not number(tag)[-1]:
        raise ValueError("Not a stable release")
    digest = release["digest"]
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("Missing SHA-256")
    info = {"latest": tag}
    if number(tag) > number(current):
        info.update(digest=digest, notes=release["notes"][:2000])
    return info


def run(manager, version=None, scheduled=False):
    """Called with the subscription lock held. A check can never install."""
    now = int(time.time())
    previous = status()
    if scheduled and 0 <= now - previous.get("attempt", 0) < DAY:
        return True
    info = {"attempt": now}
    try:
        info.update(latest(previous["current"]), checked=now)
        if version is not None:
            if (not previous["available"] or info["latest"] != version or
                    previous.get("latest") != version or info.get("digest") != previous["digest"]):
                raise ValueError("Release changed")
            data = fetch(f"{RELEASES}/download/{version}/{ASSET}")
            if "sha256:" + hashlib.sha256(data).hexdigest() != info["digest"]:
                raise ValueError("Checksum mismatch")
            files = {key: value.encode() for key, value in json.loads(data).items()}
            manager.upgrade(Path("/"), files, version)
    except manager.RollbackError:
        info["error"] = "rollback"
    except Exception:
        info["error"] = "check" if version is None else "install"
    manager.atomic_write(CACHE, json.dumps(info).encode(), 0o600)
    return "error" not in info


if __name__ == "__main__":
    # Only ship the same text files as the SDK payload. No tar extraction on OpenWrt.
    import manage
    import sys
    tag = sys.argv[1]
    if not number(tag)[-1]:
        raise ValueError("Stable release required")
    bundle = {dest: (manage.SOURCE / src).read_text() for dest, src in manage.FILES.items()}
    bundle[manage.VERSION] = tag + "\n"
    data = json.dumps(bundle, ensure_ascii=False).encode()
    if len(data) > LIMIT:
        raise ValueError("Oversized release")
    Path(sys.argv[2]).write_bytes(data)
    notes = (manage.SOURCE / "CHANGELOG.md").read_text().partition(f"## [{tag}]")[2]
    notes = notes.split("\n## ", 1)[0].strip()[:2000]
    manifest = {"version": tag, "digest": "sha256:" + hashlib.sha256(data).hexdigest(), "notes": notes}
    Path(sys.argv[2]).with_name("perekop-release.json").write_text(json.dumps(manifest, ensure_ascii=False))
