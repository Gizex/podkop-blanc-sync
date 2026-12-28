"""Edit Podkop's main proxy rules under the subscription worker's lock."""
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile

CONSTANTS = Path("/usr/lib/podkop/constants.sh")
REGIONS = {"russia_inside", "russia_outside", "ukraine_inside"}
WITH_RUSSIA = {
    "russia_inside", "meta", "twitter", "discord", "telegram", "cloudflare",
    "google_ai", "google_play", "hetzner", "ovh", "hodca", "roblox", "digitalocean", "cloudfront",
}
LABELS = {
    "youtube": "YouTube", "tiktok": "TikTok", "google_ai": "Google AI",
    "hdrezka": "HDRezka", "twitter": "Twitter (X)", "ovh": "OVH",
    "digitalocean": "DigitalOcean", "cloudfront": "CloudFront",
}
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
DOMAIN = re.compile(rf"{LABEL}(?:\.{LABEL})+")


def _parse_text(text):
    return [domain for line in text.split("\n")
            for domain in re.split(r"[ ,]+", line.partition("//")[0]) if domain]


def _read(*options):
    raw = subprocess.check_output(["uci", "-q", *options, "show", "podkop.main"],
                                  text=True, timeout=5, stderr=subprocess.DEVNULL)
    fields = {}
    for token in shlex.split(raw):
        name, sep, value = token.partition("=")
        if sep and name.startswith("podkop.main."):
            key = name.removeprefix("podkop.main.")
            fields[key] = [value]
        elif fields:
            fields[key].append(token)
    if fields.get("connection_type") != ["proxy"]:
        raise ValueError("Требуется секция main в режиме Proxy")
    mode = fields.get("user_domain_list_type", ["disabled"])[0]
    text = fields.get("user_domains_text", [""])[0]
    if mode == "text":
        domains = _parse_text(text)
    elif mode in ("dynamic", "disabled"):
        domains = fields.get("user_domains", []) if mode == "dynamic" else []
    else:
        raise ValueError("Неизвестный формат списка доменов")
    return fields.get("community_lists", []), domains, mode, text


def _services():
    # Read the supported list from Podkop itself, without sourcing shell code.
    match = re.search(r'(?m)^COMMUNITY_SERVICES="([a-z0-9_ ]+)"', CONSTANTS.read_text())
    if not match:
        raise ValueError("Список сервисов Podkop недоступен")
    return match[1].split()


def _revision(rules):
    return hashlib.sha256(json.dumps(rules).encode()).hexdigest()


def _display_text(domains, mode, text):
    return text if mode == "text" else "\n".join(domains)


def status():
    try:
        rules = _read()
        active, domains, mode, text = rules
        supported = _services()
        if set(active) - set(supported):
            return {"available": False, "message": "Есть неизвестные списки. Проверьте их в Podkop."}
        services = [{"id": key, "label": LABELS.get(key, key.replace("_", " ").title()),
                     "enabled": key in active, "regional": key in REGIONS,
                     "with_russia_inside": key in WITH_RUSSIA}
                    for key in supported]
        return {"available": True, "services": services, "domains": domains,
                "domain_mode": mode, "domain_text": _display_text(domains, mode, text),
                "revision": _revision(rules)}
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"available": False, "services": [], "domains": [], "revision": ""}


def _edit_text(text, domains):
    """Keep the user's comment blocks and append newly selected domains."""
    remaining = set(domains)
    lines = []
    for line in text.splitlines():
        body, sep, comment = line.partition("//")
        tokens = re.findall(r"[^,\s]+", body)
        kept = [token for token in tokens if token in remaining]
        remaining.difference_update(kept)
        if tokens == kept:
            lines.append(line)
        elif kept or sep:
            lines.append((" ".join(kept) + " " + sep + comment).strip())
    lines.extend(d for d in domains if d in remaining)
    return "\n".join(lines)


def _domain_update(rules, payload, engine):
    _, old_domains, mode, old_text = rules
    if "domain_text" in payload:
        text = payload["domain_text"]
        if not isinstance(text, str) or "\x00" in text:
            raise engine.SyncError("Нужен текстовый список доменов")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if text == _display_text(old_domains, mode, old_text):
            return old_domains, mode, old_text
        domains = _parse_text(text)
        if text.strip() and not domains:
            raise engine.SyncError("Добавьте хотя бы один домен или очистите поле")
    else:
        # Older clients only send domain names. Retain existing layout and comments.
        domains = payload.get("domains")
        if not isinstance(domains, list) or not all(isinstance(d, str) for d in domains):
            raise engine.SyncError("Нужен список доменов")
        if set(domains) == set(old_domains):
            return old_domains, mode, old_text
        domains = list(dict.fromkeys(domains))
        if mode == "text":
            text = _edit_text(old_text, domains)
            ordered = _parse_text(text)
            if set(ordered) != set(domains):
                raise engine.SyncError("Проверьте список доменов")
            domains = ordered
        else:
            text = "\n".join(domains)

    if not domains:
        return [], "disabled", text if mode == "text" else old_text
    if mode == "dynamic" and text == "\n".join(domains):
        return list(dict.fromkeys(domains)), "dynamic", old_text
    if mode != "text" and old_text.strip() and text != old_text:
        raise engine.SyncError("В Podkop сохранён отключённый список доменов. Проверьте его перед заменой.")
    return domains, "text", text


def _stage(engine, directory, rules, services, update):
    active, old_domains, mode, text = rules
    domains, new_mode, new_text = update
    delta = directory / "delta"
    delta.mkdir()
    options = ("-c", str(directory), "-t", str(delta))
    if set(active) != set(services):
        if active:
            engine.uci(*options, "delete", "podkop.main.community_lists")
        for service in services:
            engine.uci(*options, "add_list", "podkop.main.community_lists=" + service)
    if mode == "dynamic" and new_mode != "text" and domains != old_domains:
        if old_domains:
            engine.uci(*options, "delete", "podkop.main.user_domains")
        for domain in domains:
            engine.uci(*options, "add_list", "podkop.main.user_domains=" + domain)
    if text != new_text:
        engine.uci(*options, "set", "podkop.main.user_domains_text=" + new_text)
    if new_mode != mode:
        engine.uci(*options, "set", "podkop.main.user_domain_list_type=" + new_mode)
    engine.uci(*options, "commit", "podkop")
    verify = directory / "verify"
    verify.mkdir()
    saved_services, *saved = _read("-c", str(directory), "-t", str(verify))
    if set(saved_services) != set(services) or tuple(saved) != update:
        raise engine.SyncError("Проверка сохранённых правил не прошла")


def apply(payload, engine):
    """Apply one validated section update, with a private delta and verified backup."""
    try:
        engine.ensure_clean()
        original = engine.PODKOP_UCI.read_bytes()
        rules = _read()
        if payload.get("revision") != _revision(rules):
            raise engine.SyncError("Правила изменились, откройте их заново")
        services = payload.get("services")
        if not isinstance(services, list) or not all(isinstance(s, str) for s in services):
            raise engine.SyncError("Нужен список сервисов")
        services = list(dict.fromkeys(services))
        update = _domain_update(rules, payload, engine)
        domains = update[0]
        if not services and not domains:
            raise engine.SyncError("Оставьте хотя бы один сервис или домен")
        supported = set(_services())
        if set(rules[0]) - supported:
            raise engine.SyncError("В Podkop есть неизвестные списки")
        if set(services) - supported or len(REGIONS.intersection(services)) > 1:
            raise engine.SyncError("Проверьте сервисы и выберите только один регион")
        if "russia_inside" in services and set(services) - WITH_RUSSIA:
            raise engine.SyncError("Часть сервисов уже входит в Russia inside")
        if any(len(d) > 253 or not DOMAIN.fullmatch(d) or d.split(".")[-1].isdigit() for d in domains):
            raise engine.SyncError("Укажите домены без протокола, порта и пути")
        if set(rules[0]) == set(services) and rules[1:] == update:
            return {"ok": True, "changed": False, "message": "Без изменений"}
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "podkop"
            candidate.write_bytes(original)
            _stage(engine, Path(tmp), rules, services, update)
            selected = engine.selector_now(engine.clash_proxies())
            engine.ensure_clean()
            backup = engine.backup_config()
            if original != backup.read_bytes() or original != engine.PODKOP_UCI.read_bytes():
                raise engine.SyncError("Podkop изменился, откройте правила заново")
            engine.write_ts(engine.PENDING_RELOAD_FILE)
            engine.replace_config(candidate)
        try:
            engine.reload_or_restore(backup)
        finally:
            if selected:
                engine.hold_selector(selected, after_reload=True)
        return {"ok": True, "changed": True, "message": "Правила применены"}
    except (engine.SyncError, OSError, ValueError, subprocess.SubprocessError) as exc:
        return engine.failure(exc)
