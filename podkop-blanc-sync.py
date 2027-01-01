#!/usr/bin/env python3
"""Synchronise VLESS subscriptions with Podkop URLTest sections.

Standalone CLI plus the Python entry points used by the LuCI worker.
The caller must hold LOCK_PATH when running embedded synchronisation.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import io
import importlib.machinery
import importlib.util
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

URL_FILE = Path("/etc/podkop-sub/blanc.url")
PROFILE_FILE = Path("/etc/podkop-sub/client.json")
SING_BOX_CONFIG = Path("/tmp/sing-box/config.json")
STATE_DIR = Path("/var/lib/podkop-sub")
SCHEDULE_FILE = STATE_DIR / "schedule.json"
TEXTFILE_DIR = Path("/var/lib/node_exporter")
PROM_FILE = TEXTFILE_DIR / "podkop_blanc_sync.prom"
PODKOP_UCI = Path("/etc/config/podkop")
LOCK_PATH = Path("/var/run/podkop-blanc-sync.lock")
BACKUP_PREFIX = "podkop.bak-blanc-sync-"
BACKUP_KEEP = 24
MIN_EXTRA = 5
FETCH_TIMEOUT_S = 25
RELOAD_TIMEOUT_S = 90
BODY_LIMIT = 2_000_000
# Happ Android 4.7.1 (релиз 2026-10-05). Формат как в заголовке подписки Happ.
HAPP_VERSION = "4.7.1"
HAPP_USER_AGENT = f"Happ/{HAPP_VERSION}"
# Раз в сколько будить cron. Сам запрос — только когда вышло next_fetch.
POLL_MIN_S = 6 * 3600
POLL_MAX_S = 18 * 3600
RETRY_MIN_S = 10 * 60
RETRY_MAX_S = 20 * 60
# Blanc меняет адреса (host) примерно в :07 каждого часа. Плановый опрос ставим
# на :12–:15, чтобы не попасть на границу и не взять уже умирающие адреса.
ROTATE_OFFSET_S = 12 * 60
ROTATE_JITTER_S = 3 * 60
# Внеочередной опрос при мёртвом Blanc и reload не чаще этих интервалов.
# Без них один сбой превращается в шторм reload.
URGENT_GAP_S = 10 * 60
RELOAD_GAP_S = 10 * 60
# Хосты те же, обновились только sni/sid: с этим можно не спешить.
TOKEN_REFRESH_GAP_S = 30 * 60
PROBE_URL = "https://www.gstatic.com/generate_204"
PROBE_TIMEOUT_MS = 4000
ATTEMPT_FILE = STATE_DIR / "last_attempt"
RELOAD_FILE = STATE_DIR / "last_reload"
PENDING_RELOAD_FILE = STATE_DIR / "pending_reload"
HWID_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
PRESET_DIR = Path(__file__).resolve().parent / "presets"
if not PRESET_DIR.is_dir():
    PRESET_DIR = Path("/usr/share/podkop-subscriptions/presets")


class SyncError(Exception):
    """Отказ без записи UCI. Текст без URI и без URL подписки."""


MANAGED_CONFIG = Path("/etc/config/podkop_subscriptions")
RPC_BRIDGE = "/usr/libexec/rpcd/podkop.subscriptions"
PROVIDERS_FILE = Path("/etc/podkop-sub/providers.json")
SIRIUS_URL = Path("/etc/podkop-sub/sirius.url")


def read_preset(name: str) -> dict:
    if name not in ("blanc", "sirius", "generic"):
        raise SyncError("Неизвестный пресет")
    return json.loads((PRESET_DIR / (name + ".json")).read_text(encoding="utf-8"))


class Provider:
    def __init__(self, config: dict):
        pid = config.get("id")
        if not isinstance(pid, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", pid) or pid in ("hh", "other"):
            raise SyncError("Недопустимый идентификатор подписки")
        self.id = pid
        self.preset = config.get("preset", pid if pid in ("blanc", "sirius") else "generic")
        data = {**read_preset(self.preset), **config}
        self.section = data["section"]
        if not re.fullmatch(r"[A-Za-z0-9_]+", self.section):
            raise SyncError("Недопустимая секция Podkop")
        self.prefix = data["prefix"].strip()
        if not self.prefix or self.prefix.startswith("HoneyHole") or not self.prefix.isprintable():
            raise SyncError("Недопустимый префикс")
        self.enabled = data["enabled"]
        self.convert = config.get("convert") is True
        self.interval_minutes = int(data["interval_minutes"])
        if self.interval_minutes and not 5 <= self.interval_minutes <= 10080:
            raise SyncError("Интервал должен быть от 5 до 10080 минут")
        self.min_kept = int(data["min_kept"])
        if self.min_kept < 1:
            raise SyncError("Нужно сохранить хотя бы один сервер")
        self.url_file = Path(data["url_file"])
        self.profile_file = Path(data.get("profile_file") or PROFILE_FILE)
        self.name_must_contain = data.get("name_must_contain") or ""
        for field in ("keep_cities", "name_drop", "exclude_names", "transports",
                      "tcp_security", "xhttp_security", "fetch_servers"):
            values = data[field] or []
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise SyncError(f"{field}: нужен список строк")
            setattr(self, field, tuple(values))


def blanc_provider() -> Provider:
    return Provider({"id": "blanc", "url_file": URL_FILE})


def sirius_provider() -> Provider:
    return Provider({"id": "sirius", "url_file": SIRIUS_URL})


def read_providers_file() -> dict:
    if not PROVIDERS_FILE.is_file():
        return {}
    try:
        data = json.loads(PROVIDERS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError("providers.json не читается") from exc
    if not isinstance(data, dict):
        raise SyncError("providers.json: нужен объект")
    return data


def legacy_configs() -> list[dict]:
    data = read_providers_file()
    urls = {"blanc": URL_FILE, "sirius": SIRIUS_URL}
    configs = {pid: {"id": pid, "url_file": path} for pid, path in urls.items()}
    for item in data.get("providers", []):
        if not isinstance(item, dict) or not item.get("id"):
            raise SyncError("providers.json: у провайдера нужен id")
        pid = item["id"]
        if pid not in urls and not (item.get("prefix") and item.get("url_file")):
            raise SyncError("providers.json: нужны prefix и url_file")
        configs[pid] = {**configs.get(pid, {}), **item}
    for config in configs.values():
        config.setdefault("fetch_servers", data.get("fetch_servers", []))
    return list(configs.values())


def load_providers() -> list[Provider]:
    return [Provider(config) for config in legacy_configs()]


def load_fetch_servers() -> frozenset[str]:
    return frozenset(read_providers_file().get("fetch_servers", []))


def owns(uri: str, spec: Provider) -> bool:
    name = name_of(uri)
    return uri.startswith("vless://") and (name == spec.prefix or name.startswith(spec.prefix + " · "))


def log(message: str) -> None:
    sys.stderr.write(message.rstrip() + "\n")
    try:
        subprocess.run(
            ["logger", "-t", "podkop-blanc-sync", message],
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return


def name_of(uri: str) -> str:
    if "#" not in uri:
        return ""
    return urllib.parse.unquote(uri.split("#", 1)[1])


def query_of(uri: str) -> dict[str, str]:
    rest = uri.split("#", 1)[0]
    if "?" not in rest:
        return {}
    parsed = urllib.parse.parse_qs(rest.split("?", 1)[1], keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


def endpoint_key(uri: str) -> str:
    """host:port|sni|sid. UUID и pbk в отпечаток не входят."""
    rest = uri[len("vless://") :].split("#", 1)[0]
    auth, _, query = rest.partition("?")
    _uuid, _, hostport = auth.partition("@")
    fields = urllib.parse.parse_qs(query, keep_blank_values=True)
    sni = (fields.get("sni") or [""])[0]
    sid = (fields.get("sid") or [""])[0]
    return f"{hostport}|{sni}|{sid}"


def titled(uri: str, spec: Provider) -> str:
    name = name_of(uri)
    if owns(uri, spec):
        return uri.split("#", 1)[0] + "#" + urllib.parse.quote(name, safe="")
    base = uri.split("#", 1)[0]
    if name:
        label = f"{spec.prefix} · {name}"
    else:
        label = spec.prefix
    return base + "#" + urllib.parse.quote(label, safe="")


def with_prefix(uri: str) -> str:
    return titled(uri, blanc_provider())


def name_dropped(low: str, token: str) -> bool:
    needle = token.casefold()
    if len(needle) <= 3:
        return needle in re.split(r"[^\w]+", low, flags=re.UNICODE)
    return needle in low


def decode_subscription(raw: str) -> list[str]:
    text = raw.strip()
    if not text:
        raise SyncError("пустая подписка")
    if "vless://" in text:
        body = text
    else:
        compact = re.sub(r"\s+", "", text)
        pad = (-len(compact)) % 4
        try:
            body = base64.b64decode(compact + ("=" * pad), validate=False).decode(
                "utf-8", errors="replace"
            )
        except (ValueError, UnicodeError) as exc:
            raise SyncError("подписка не base64 и не список vless") from exc
    uris = [line.strip() for line in body.splitlines() if line.strip().startswith("vless://")]
    if not uris:
        raise SyncError("в подписке нет vless")
    return uris


def inspect_links(uris: list[str], spec: Provider, delays: dict[str, int]) -> tuple[list[str], list[dict]]:
    kept = []
    servers = []
    seen = set()
    if len(uris) > 1024:
        raise SyncError("Слишком много серверов в подписке")
    for uri in uris:
        if len(uri) > 8192 or any(not c.isprintable() for c in uri):
            raise SyncError("Некорректная ссылка VLESS")
        if any(c.isspace() for c in uri.partition("#")[0]):
            raise SyncError("Некорректная ссылка VLESS")
        parsed = urllib.parse.urlsplit(uri)
        if not parsed.hostname or not parsed.port or not parsed.username:
            raise SyncError("В ссылке VLESS отсутствует адрес, порт или идентификатор")
        name = name_of(uri)
        if len(name) > 256 or any(ord(c) < 32 for c in name):
            raise SyncError("Недопустимое имя сервера")
        low = name.casefold()
        query = query_of(uri)
        transport = (query.get("type") or "tcp").lower()
        security = (query.get("security") or "").lower()
        xhttp = transport in {"xhttp", "splithttp"}
        allowed = spec.xhttp_security if xhttp else spec.tcp_security
        key = (endpoint_key(uri), query.get("path", "") if xhttp else "")
        reason = next((token.casefold() for token in spec.name_drop if name_dropped(low, token)), "")
        if not reason:
            if transport not in spec.transports and not (xhttp and {"xhttp", "splithttp"}.intersection(spec.transports)):
                reason = "transport " + transport
            elif security and security not in allowed:
                reason = "security " + security
            elif spec.name_must_contain and spec.name_must_contain.casefold() not in low:
                reason = "не " + spec.name_must_contain
            elif spec.keep_cities and not any(city in name for city in spec.keep_cities):
                reason = "не в списке"
            elif name in spec.exclude_names:
                reason = "excluded"
            elif key in seen:
                reason = "дубль"
        servers.append({
            "name": name, "transport": transport, "security": security,
            "delay": delays.get(identity_key(uri), 0), "selected": not reason, "reason": reason,
        })
        if not reason:
            seen.add(key)
            kept.append(titled(uri, spec))
    return kept, servers


def filter_links(uris: list[str], spec: Provider) -> tuple[list[str], list[str]]:
    kept, servers = inspect_links(uris, spec, {})
    return kept, [s["reason"] + ": " + (s["name"] or "(без имени)") for s in servers if s["reason"]]


def filter_extra(uris: list[str]) -> tuple[list[str], list[str]]:
    return filter_links(uris, blanc_provider())


def provider(uri: str) -> str:
    name = name_of(uri)
    if name.startswith("HoneyHole"):
        return "hh"
    for spec in sorted(load_providers(), key=lambda item: len(item.prefix), reverse=True):
        if spec.prefix and name.startswith(spec.prefix):
            return spec.id
    return "other"


def merge_links(current: list[str], updates: dict[str, list[str]]) -> list[str]:
    """Подменить только переданные id. Остальные ссылки остаются на своём месте."""
    emitted: set[str] = set()
    result: list[str] = []
    for uri in current:
        pid = provider(uri)
        if pid in updates:
            if pid not in emitted:
                result.extend(updates[pid])
                emitted.add(pid)
            continue
        result.append(uri)
    for pid, links in updates.items():
        if pid not in emitted:
            result.extend(links)
    return result


def guard_links(current: list[str], nxt: list[str]) -> None:
    if any(provider(uri) == "hh" for uri in current) and not any(provider(uri) == "hh" for uri in nxt):
        raise SyncError("в списке пропал HoneyHole, UCI не трогаю")


def split_current(uris: list[str]) -> tuple[list[str], list[str], list[str]]:
    hh = [uri for uri in uris if provider(uri) == "hh"]
    sirius = [uri for uri in uris if provider(uri) == "sirius"]
    other = [uri for uri in uris if provider(uri) == "other"]
    return hh, other, sirius


def identity_key(uri: str) -> str:
    """uuid@host:port. sni и sid Blanc выдаёт новыми на каждый запрос, адрес они не меняют."""
    rest = uri[len("vless://") :].split("#", 1)[0]
    address = rest.partition("?")[0]
    query = query_of(uri)
    if query.get("type", "").lower() in ("xhttp", "splithttp"):
        return address + "?xhttp=" + urllib.parse.quote(query.get("path", ""), safe="")
    return address


def fingerprint(uris: list[str]) -> str:
    keys = sorted(identity_key(uri) for uri in uris)
    return hashlib.sha256("\n".join(keys).encode()).hexdigest()[:16]


def uci(*args: str, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["uci", "-q", *args], input=input_text, text=True,
        capture_output=True, timeout=20,
    )
    if result.returncode:
        raise SyncError("Не удалось прочитать или обновить UCI Podkop")
    return result.stdout.rstrip("\n")


def read_uci_links(section: str = "main", *, convert: bool = False) -> list[str]:
    key = "podkop." + section
    options = uci("show", key).splitlines()
    fields = dict(line.split("=", 1) for line in options if "=" in line)
    mode = fields.get(key + ".proxy_config_type", "url").strip("'")
    if fields.get(key + ".connection_type", "").strip("'") != "proxy":
        raise SyncError(f"{section}: требуется секция Proxy")
    if mode == "url" and not convert:
        raise SyncError(f"{section}: подтвердите переход на URLTest в LuCI")
    if mode not in ("url", "urltest"):
        raise SyncError(f"{section}: требуется Connection URL или URLTest")
    if key + ".urltest_proxy_links" not in fields:
        return []
    return uci("-d", "\n", "get", key + ".urltest_proxy_links").splitlines()


def new_hwid() -> str:
    # 16 символов, regexp панелей ^[a-zA-Z0-9=-]{10,64}$. Один раз и навсегда.
    return "".join(secrets.choice(HWID_ALPHABET) for _ in range(16))


def load_profile(path: Path = PROFILE_FILE) -> dict[str, str]:
    """Один «телефон». Новый hwid на каждый запрос панель считает новым устройством."""
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        data = {
            "user_agent": HAPP_USER_AGENT,
            "hwid": new_hwid(),
            "device_os": "Android",
            "ver_os": "14",
            "device_model": "Pixel 7",
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    hwid = str(data.get("hwid") or "")
    if not re.fullmatch(r"[A-Za-z0-9=-]{10,64}", hwid):
        raise SyncError("hwid в client.json не похож на Happ")
    data["user_agent"] = str(data.get("user_agent") or HAPP_USER_AGENT)[:200]
    return {key: str(data[key]) for key in ("user_agent", "hwid", "device_os", "ver_os", "device_model")}


def happ_headers(profile: dict[str, str]) -> dict[str, str]:
    return {
        "User-Agent": profile["user_agent"],
        "Accept": "*/*",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
        "Accept-Encoding": "gzip",
        "x-hwid": profile["hwid"],
        "x-device-os": profile["device_os"],
        "x-ver-os": profile["ver_os"],
        "x-device-model": profile["device_model"],
    }


def remember_provider_ua(header_value: str | None, path: Path = PROFILE_FILE) -> None:
    """Happ применяет change-user-agent из ответа и ходит с ним дальше."""
    if not header_value:
        return
    ua = header_value.strip()[:200].partition("\n")[0]
    if not ua or not ua.isascii() or not ua.isprintable() or not path.is_file():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("user_agent") == ua:
        return
    data["user_agent"] = ua
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _runtime_config_paths():
    """UCI file paths in priority order; legacy default only without a setting."""
    configured_any = False
    seen = set()
    for option in ("sing-box.main.conffile", "podkop.settings.config_path"):
        try:
            configured = uci("get", option)
        except (SyncError, OSError, subprocess.SubprocessError):
            continue
        if not configured:
            continue
        configured_any = True
        path = Path(configured)
        if "\0" not in configured and path.is_absolute() and path not in seen:
            seen.add(path)
            yield path
    if not configured_any:
        yield SING_BOX_CONFIG


def runtime_config() -> dict:
    """Read the first accessible UCI config, not proof of the running process state.

    Unavailable files may fall back to the next explicit UCI path. A readable but
    corrupt file fails closed, as does an exhausted list of explicit paths: do
    not silently use a stale legacy config or log paths, contents or exceptions.
    """
    for path in _runtime_config_paths():
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def clash_settings(config: dict | None = None) -> dict:
    config = runtime_config() if config is None else config
    experimental = config.get("experimental")
    clash = experimental.get("clash_api") if isinstance(experimental, dict) else None
    return clash if isinstance(clash, dict) else {}


def clash_headers(config: dict | None = None) -> dict:
    secret = clash_settings(config).get("secret")
    return {"Authorization": "Bearer " + secret} if secret else {}


def mixed_proxy() -> str | None:
    """Локальный mixed sing-box. Прямой TLS до подписки с WAN режется (RST)."""
    data = runtime_config()
    for inbound in data.get("inbounds") or []:
        if not isinstance(inbound, dict) or inbound.get("type") != "mixed":
            continue
        port = inbound.get("listen_port")
        if not isinstance(port, int):
            continue
        host = str(inbound.get("listen") or "127.0.0.1")
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{port}"
    return None


def _read_response(response) -> tuple[bytes, str | None, str | None, dict]:
    raw = response.read(BODY_LIMIT + 1)
    if len(raw) > BODY_LIMIT:
        raise SyncError("подписка слишком большая")
    if response.headers.get("Content-Encoding", "").lower() == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            raw = stream.read(BODY_LIMIT + 1)
        if len(raw) > BODY_LIMIT:
            raise SyncError("подписка слишком большая")
    info = response.headers.get("subscription-userinfo", "")
    values = {k: int(v) for k, v in re.findall(r"\b(upload|download|total|expire)\s*=\s*(\d{1,18})\b", info)}
    usage = {}
    if values:
        usage = {
            "used": values.get("upload", 0) + values.get("download", 0),
            "total": values.get("total", 0),
            "expire": values.get("expire", 0),
        }
    return raw, response.headers.get("profile-update-interval"), response.headers.get("change-user-agent"), usage


def fetch_once(url: str, profile: dict[str, str], proxy: str | None) -> tuple[bytes, str | None, str | None, dict]:
    request = urllib.request.Request(url, headers=happ_headers(profile), method="GET")
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=FETCH_TIMEOUT_S) as response:
            return _read_response(response)
    except urllib.error.HTTPError as exc:
        raise SyncError(f"подписка ответила HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, gzip.BadGzipFile) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        raise SyncError(f"скачивание подписки не удалось ({type(reason).__name__})") from exc


def clash_base(config: dict | None = None) -> str | None:
    listen = str(clash_settings(config).get("external_controller") or "")
    if not listen or ":" not in listen:
        return None
    if listen.startswith(":"):
        listen = "127.0.0.1" + listen
    elif listen.startswith("0.0.0.0:"):
        listen = "127.0.0.1:" + listen.rsplit(":", 1)[1]
    elif listen.startswith("[::]:"):
        listen = "[::1]:" + listen.rsplit(":", 1)[1]
    return "http://" + listen


def clash_proxies() -> dict | None:
    config = runtime_config()
    base = clash_base(config)
    if not base:
        return None
    request = urllib.request.Request(base + "/proxies", method="GET", headers=clash_headers(config))
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None
    return payload if isinstance(payload, dict) else None


def outbound_servers() -> dict[str, str]:
    data = runtime_config()
    servers: dict[str, str] = {}
    for outbound in data.get("outbounds") or []:
        if not isinstance(outbound, dict) or outbound.get("type") != "vless":
            continue
        tag = outbound.get("tag")
        server = outbound.get("server")
        if isinstance(tag, str) and isinstance(server, str):
            servers[tag] = server
    return servers


def delay_of(node: dict) -> int:
    history = node.get("history") or []
    if not history or not isinstance(history[-1], dict):
        return 0
    delay = history[-1].get("delay")
    if isinstance(delay, int) and delay > 0:
        return delay
    return 0


def host_of(uri: str) -> str:
    return urllib.parse.urlsplit(uri).hostname or ""


def probe_hosts(links: list[str], only: str = "blanc", spec: Provider | None = None) -> tuple[int, int] | None:
    """(живых адресов провайдера, всего). Один delay-запрос на host.

    История urltest при простое устаревает и показывает мёртвое живым.
    None — Clash API не отвечает: это не повод считать провайдера мёртвым.
    """
    base = clash_base()
    if not base or not clash_proxies():
        return None
    first: dict[str, int] = {}
    for index, uri in enumerate(links, start=1):
        matches = owns(uri, spec) if spec else provider(uri) == only
        if matches:
            first.setdefault(host_of(uri), index)
    if not first:
        return None
    section = spec.section if spec else "main"
    tags = [f"{section}-{index}-out" for index in first.values()]
    delays = probe_delays(base, tags)
    if not delays:
        return None
    return sum(delay > 0 for delay in delays.values()), len(tags)


def probe_delays(base: str, tags: list[str]) -> dict[str, int]:
    """Run the same HTTPS check for manual entries and subscription nodes."""
    if not tags:
        return {}
    config = runtime_config()
    # The caller may have resolved base before a reload or fallback path change.
    # Never send the current config's secret to that previous endpoint.
    if not base or base != clash_base(config):
        return {}
    query = urllib.parse.urlencode({"timeout": PROBE_TIMEOUT_MS, "url": PROBE_URL})
    headers = clash_headers(config)

    def measure(tag: str) -> int:
        request = urllib.request.Request(f"{base}/proxies/{urllib.parse.quote(tag, safe='')}/delay?{query}", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_MS / 1000 + 2) as response:
                return max(0, int(json.load(response).get("delay") or 0))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError):
            return 0

    with ThreadPoolExecutor(max_workers=min(8, len(tags))) as pool:
        return dict(zip(tags, pool.map(measure, tags)))


def choose_fetch_tag(proxies: dict, servers: dict[str, str], preferred: tuple[str, ...] = ()) -> str | None:
    """Живая нода для повторного скачивания. Предпочтительные адреса, затем минимальная задержка."""
    nodes = proxies.get("proxies") or {}
    best_tag: str | None = None
    best_key: tuple[int, int, str] | None = None
    for tag, node in nodes.items():
        if not isinstance(tag, str) or not isinstance(node, dict):
            continue
        if str(node.get("type") or "").upper() != "VLESS":
            continue
        delay = delay_of(node)
        if delay <= 0:
            continue
        rank = 0 if servers.get(tag) in preferred else 1
        key = (rank, delay, tag)
        if best_key is None or key < best_key:
            best_key = key
            best_tag = tag
    return best_tag


def selector_now(proxies: dict | None, section: str = "main") -> str | None:
    if not proxies:
        return None
    node = (proxies.get("proxies") or {}).get(f"{section}-out")
    if not isinstance(node, dict):
        return None
    now = node.get("now")
    return now if isinstance(now, str) else None


def name_for_tag(tag: str | None, links: list[str], section: str = "main") -> str | None:
    """Имя конфига, на котором сидит селектор. Группа urltest — отдельная метка.

    Номер main-N-out после reload съезжает, имя в подписке остаётся.
    """
    if not tag:
        return None
    if tag == f"{section}-urltest-out":
        return f"{section}-urltest-out"
    match = re.fullmatch(rf"{section}-(\d+)-out", tag)
    if not match:
        return None
    index = int(match.group(1)) - 1
    if index < 0 or index >= len(links):
        return None
    return name_of(links[index]) or None


def tag_for_saved(saved: str | None, links: list[str], section: str = "main") -> str | None:
    if not saved:
        return None
    if saved == f"{section}-urltest-out":
        return f"{section}-urltest-out"
    for index, uri in enumerate(links, start=1):
        if name_of(uri) == saved:
            return f"{section}-{index}-out"
    return None


def set_selector(tag: str, section: str = "main") -> bool:
    config = runtime_config()
    base = clash_base(config)
    if not base:
        return False
    request = urllib.request.Request(
        base + "/proxies/" + urllib.parse.quote(f"{section}-out"),
        data=json.dumps({"name": tag}).encode("utf-8"),
        method="PUT",
        headers={"Content-Type": "application/json", **clash_headers(config)},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status in (200, 204)
    except urllib.error.HTTPError as exc:
        return exc.code in (200, 204)
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def hold_selector(tag: str, *, after_reload: bool, section: str = "main") -> None:
    """Дождаться, пока Clash API отдаёт нужный tag. После reload cache.db может вернуть старый pin."""
    settled = False
    for _ in range(12):
        if selector_now(clash_proxies(), section) == tag:
            settled = True
            break
        set_selector(tag, section)
        time.sleep(2)
    if not settled:
        log("selector на " + tag + " не встал")
        return
    if after_reload:
        time.sleep(3)
        if selector_now(clash_proxies(), section) != tag:
            set_selector(tag, section)
            time.sleep(1)
    now = selector_now(clash_proxies(), section)
    log("selector " + (now if now else "не прочитан"))


def restore_selector(saved_name: str | None, links: list[str], *, after_reload: bool, section: str = "main") -> None:
    """Вернуть ручной выбор. urltest только если на нём и сидели до запуска."""
    if not saved_name:
        log("selector не читался, не трогаю")
        return
    tag = tag_for_saved(saved_name, links, section)
    if not tag:
        log("прежний конфиг в списке не найден, на urltest не перевожу")
        return
    if selector_now(clash_proxies(), section) == tag and not after_reload:
        log("selector " + tag)
        return
    hold_selector(tag, after_reload=after_reload, section=section)


def retryable_fetch_error(exc: SyncError) -> bool:
    """Транспорт и 502/503/504 повторяем через mixed. 401/403/404 — нет."""
    text = str(exc)
    if text.startswith("подписка ответила HTTP "):
        return text.rsplit(" ", 1)[-1] in {"502", "503", "504"}
    return "HTTP" not in text


def fetch_subscription(
    url: str,
    profile: dict[str, str],
    profile_path: Path = PROFILE_FILE,
    preferred: tuple[str, ...] = (),
    allow_switch: bool = True,
) -> tuple[str, int | None, dict]:
    # URL и hwid не логируем. urllib не светит их в argv, в отличие от wget.
    # Сначала напрямую, как телефон. Если WAN рвёт TLS или отдаёт 503 — через mixed.
    # Mixed выходит в селектор: если там мёртвая нода, берём живую и повторяем.
    # Временный outbound снимаем сразу, ручной выбор не оставляем на этой ноде.
    previous = selector_now(clash_proxies())
    moved = False
    try:
        try:
            raw, interval_raw, provider_ua, usage = fetch_once(url, profile, proxy=None)
        except SyncError as exc:
            if not retryable_fetch_error(exc):
                raise
            proxy = mixed_proxy()
            if not proxy:
                raise
            log(f"{exc}, повтор через mixed")
            try:
                raw, interval_raw, provider_ua, usage = fetch_once(url, profile, proxy=proxy)
            except SyncError as mixed_exc:
                if not allow_switch or not retryable_fetch_error(mixed_exc):
                    raise
                tag = choose_fetch_tag(clash_proxies() or {}, outbound_servers(), preferred)
                if not previous or not tag or not set_selector(tag):
                    raise mixed_exc
                moved = tag != previous
                log(f"{mixed_exc}, повтор через {tag}")
                raw, interval_raw, provider_ua, usage = fetch_once(url, profile, proxy=proxy)
        if not raw:
            raise SyncError("пустой ответ подписки")
        if allow_switch:
            remember_provider_ua(provider_ua, profile_path)
        interval: int | None = None
        if interval_raw and interval_raw.strip().isdigit():
            interval = int(interval_raw.strip())
        return raw.decode("utf-8", errors="replace"), interval, usage
    finally:
        if moved and previous:
            set_selector(previous)


def _read_schedule_data(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def read_schedule(path: Path = SCHEDULE_FILE) -> int | None:
    value = _read_schedule_data(path).get("next_fetch")
    return int(value) if isinstance(value, int) else None


def write_schedule(when: int, path: Path = SCHEDULE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _read_schedule_data(path)
    data["next_fetch"] = when
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_provider_schedule(pid: str, path: Path = SCHEDULE_FILE) -> int | None:
    providers = _read_schedule_data(path).get("providers")
    if isinstance(providers, dict) and isinstance(providers.get(pid), int):
        return int(providers[pid])
    if pid == "blanc":
        return read_schedule(path)
    return None


def write_provider_schedule(pid: str, when: int, path: Path = SCHEDULE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _read_schedule_data(path)
    providers = data.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    providers[pid] = when
    data["providers"] = providers
    if pid == "blanc":
        data["next_fetch"] = when
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def plan_next(now: int, profile_interval_hours: int | None, *, failed: bool) -> int:
    if failed:
        return now + random.randint(RETRY_MIN_S, RETRY_MAX_S)
    if profile_interval_hours == 1:
        slot = now - now % 3600 + ROTATE_OFFSET_S
        if now >= slot - 60:
            slot += 3600
        return slot + random.randint(0, ROTATE_JITTER_S)
    if profile_interval_hours:
        base = max(1, min(48, profile_interval_hours)) * 3600
        jitter = max(60, int(base * 0.15))
        return now + base + random.randint(-jitter, jitter)
    return now + random.randint(POLL_MIN_S, POLL_MAX_S)


def read_ts(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def write_ts(path: Path, value: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(str(int(time.time()) if value is None else value), encoding="utf-8")
    os.replace(tmp, path)


def read_url(path: Path | None = None) -> str:
    path = URL_FILE if path is None else path
    if not path.is_file():
        raise SyncError(f"нет {path}")
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise SyncError(f"{path} доступен не только root, chmod 600")
    line = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            line = stripped
            break
    if not line.startswith("https://"):
        raise SyncError(f"в {path.name} нет https-ссылки")
    return line


def prune_backups() -> None:
    backups = sorted(PODKOP_UCI.parent.glob(BACKUP_PREFIX + "*"))
    for old in backups[:-BACKUP_KEEP]:
        old.unlink(missing_ok=True)


def ensure_clean() -> None:
    if uci("changes", "podkop"):
        raise SyncError("В Podkop есть несохранённые изменения")


def backup_config() -> Path:
    backup = PODKOP_UCI.with_name(BACKUP_PREFIX + time.strftime("%Y%m%dT%H%M%S") + f"-{time.time_ns()}")
    with backup.open("xb") as dest:
        os.fchmod(dest.fileno(), 0o600)
        dest.write(PODKOP_UCI.read_bytes())
    prune_backups()
    return backup


def replace_config(source: Path) -> None:
    with tempfile.NamedTemporaryFile(dir=PODKOP_UCI.parent, delete=False) as tmp:
        tmp.write(source.read_bytes())
    os.replace(tmp.name, PODKOP_UCI)


def write_uci(changes: dict[str, list[str]], before: dict[str, list[str]], convert=frozenset()) -> Path:
    # A private UCI delta prevents a failed update from discarding another editor's changes.
    ensure_clean()
    backup = backup_config()
    with tempfile.TemporaryDirectory() as directory:
        candidate = Path(directory) / "podkop"
        delta = Path(directory) / "delta"
        delta.mkdir()
        shutil.copyfile(backup, candidate)
        options = ("-c", directory, "-t", str(delta))
        commands = []
        for section, links in changes.items():
            key = f"podkop.{section}.urltest_proxy_links"
            if not links:
                raise SyncError("Пустой URLTest")
            if section in convert:
                commands.append(f"set podkop.{section}.proxy_config_type='urltest'")
            if before[section]:
                commands.append("delete " + key)
            for uri in links:
                if any(c in uri for c in ("\r", "\n", "\0")):
                    raise SyncError("Недопустимая ссылка в URLTest")
                quoted = uri.replace("'", "'\\''")
                commands.append(f"add_list {key}='{quoted}'")
        commands.append("commit podkop")
        uci(*options, "batch", input_text="\n".join(commands) + "\n")
        # Read the committed file without the batch's pending changes.
        verify_dir = Path(directory) / "verify"
        verify_dir.mkdir()
        verify = ("-c", directory, "-t", str(verify_dir))
        for section, links in changes.items():
            staged = uci(*verify, "-d", "\n", "get", f"podkop.{section}.urltest_proxy_links")
            if staged.splitlines() != links:
                raise SyncError("Проверка списка UCI не пройдена")
            if section in convert and uci(*verify, "get", f"podkop.{section}.proxy_config_type") != "urltest":
                raise SyncError("Не удалось переключить секцию на URLTest")
            if read_uci_links(section, convert=section in convert) != before[section]:
                raise SyncError("Список Podkop изменился во время синхронизации")
        ensure_clean()
        if PODKOP_UCI.read_bytes() != backup.read_bytes():
            raise SyncError("Конфигурация Podkop изменилась во время синхронизации")
        write_ts(PENDING_RELOAD_FILE)
        replace_config(candidate)
    return backup


def reload_podkop() -> None:
    subprocess.run(
        ["/usr/bin/podkop", "reload"], check=True,
        timeout=RELOAD_TIMEOUT_S, capture_output=True,
    )


def retry_reload() -> None:
    write_ts(RELOAD_FILE)
    reload_podkop()
    PENDING_RELOAD_FILE.unlink(missing_ok=True)


def reload_or_restore(backup: Path) -> None:
    try:
        retry_reload()
    except (OSError, subprocess.SubprocessError) as exc:
        replace_config(backup)
        try:
            retry_reload()
        except (OSError, subprocess.SubprocessError) as second:
            raise SyncError("Конфигурация восстановлена, повторный reload не удался") from second
        raise SyncError("Ошибка reload, предыдущая конфигурация восстановлена") from exc


def apply_uci_and_reload(changes: dict[str, list[str]], before: dict[str, list[str]], convert=frozenset()) -> None:
    proxies = clash_proxies()
    saved = {s: name_for_tag(selector_now(proxies, s), before[s], s) for s in changes}
    backup = write_uci(changes, before, convert)
    try:
        reload_or_restore(backup)
    except SyncError:
        for section, name in saved.items():
            if name:
                restore_selector(name, before[section], after_reload=True, section=section)
        raise
    for section, name in saved.items():
        if name:
            restore_selector(name, changes[section], after_reload=True, section=section)


def rollback_subscription() -> dict:
    try:
        ensure_clean()
        backups = sorted(PODKOP_UCI.parent.glob(BACKUP_PREFIX + "*"), reverse=True)
        if not backups:
            raise SyncError("Нет резервных копий Podkop")
        target = backups[0]
        if not target.is_file() or target.is_symlink() or not target.stat().st_size:
            raise SyncError("Резервная копия недоступна")
        previous = backup_config()
        write_ts(PENDING_RELOAD_FILE)
        replace_config(target)
        reload_or_restore(previous)
        return {"ok": True, "changed": True, "message": "Восстановлена предыдущая конфигурация Podkop"}
    except (OSError, SyncError, subprocess.SubprocessError) as exc:
        return failure(exc)


GAUGE_ORDER = (
    "podkop_blanc_sync_ok",
    "podkop_blanc_sync_changed",
    "podkop_blanc_sync_extra_kept",
    "podkop_blanc_sync_extra_dropped",
    "podkop_blanc_sync_hosts_alive",
    "podkop_blanc_sync_hosts_total",
    "podkop_blanc_sync_probe_unixtime",
    "podkop_blanc_sync_last_success_unixtime",
    "podkop_blanc_sync_last_reload_unixtime",
    "podkop_blanc_sync_next_fetch_unixtime",
)


def _read_gauges() -> dict[str, int]:
    values = dict.fromkeys(GAUGE_ORDER, 0)
    if not PROM_FILE.is_file():
        return values
    for line in PROM_FILE.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        name, _, raw = line.partition(" ")
        if name not in values:
            continue
        try:
            values[name] = int(raw)
        except ValueError:
            continue
    return values


def _write_gauges(values: dict[str, int]) -> None:
    TEXTFILE_DIR.mkdir(parents=True, exist_ok=True)
    lines = ["# podkop blanc sync, без секретов"]
    for key in GAUGE_ORDER:
        lines.append(f"# TYPE {key} gauge")
        lines.append(f"{key} {values.get(key, 0)}")
    lines.append("")
    tmp = TEXTFILE_DIR / "podkop_blanc_sync.prom.tmp"
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, PROM_FILE)


def write_liveness_values(values: dict[str, int], live: tuple[int, int]) -> None:
    values["podkop_blanc_sync_hosts_alive"] = live[0]
    values["podkop_blanc_sync_hosts_total"] = live[1]
    values["podkop_blanc_sync_probe_unixtime"] = int(time.time())


def write_liveness(live: tuple[int, int]) -> None:
    values = _read_gauges()
    write_liveness_values(values, live)
    _write_gauges(values)


def write_state(
    ok: bool,
    changed: bool,
    kept: int | None = None,
    dropped: int | None = None,
    next_fetch: int | None = None,
    live: tuple[int, int] | None = None,
) -> None:
    """kept/dropped=None — не трогать: при отказе подписки старые значения честнее нуля."""
    values = _read_gauges()
    values["podkop_blanc_sync_ok"] = 1 if ok else 0
    values["podkop_blanc_sync_changed"] = 1 if changed else 0
    if kept is not None:
        values["podkop_blanc_sync_extra_kept"] = kept
    if dropped is not None:
        values["podkop_blanc_sync_extra_dropped"] = dropped
    if live is not None:
        write_liveness_values(values, live)
    values["podkop_blanc_sync_last_reload_unixtime"] = read_ts(RELOAD_FILE)
    if ok:
        values["podkop_blanc_sync_last_success_unixtime"] = int(time.time())
    if next_fetch is not None:
        values["podkop_blanc_sync_next_fetch_unixtime"] = next_fetch
    _write_gauges(values)


def build_next(
    current: list[str],
    extra: list[str],
    more: dict[str, list[str]] | None = None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    if len(extra) < MIN_EXTRA:
        raise SyncError(f"Extra после фильтра {len(extra)} < {MIN_EXTRA}, UCI не трогаю")
    updates = {"blanc": extra}
    if more:
        updates.update(more)
    nxt = merge_links(current, updates)
    guard_links(current, nxt)
    hh, other, sirius = split_current(nxt)
    return nxt, hh, other, sirius


def summarize(extra: list[str], dropped: list[str], hh: int, other: int, sirius: int) -> str:
    names = ", ".join(name_of(uri) for uri in extra)
    drop_txt = "; ".join(dropped) if dropped else "—"
    return (
        f"hh={hh} other={other} sirius={sirius} extra={len(extra)} dropped={len(dropped)}\n"
        f"kept: {names}\n"
        f"dropped: {drop_txt}"
    )


def attempt_path(spec: Provider) -> Path:
    return ATTEMPT_FILE if spec.id == "blanc" else STATE_DIR / f"last_attempt_{spec.id}"


def write_provider_metric(
    spec: Provider,
    *,
    ok: bool,
    changed: bool,
    kept: int | None,
    dropped: int | None,
) -> None:
    if spec.id == "blanc":
        return
    try:
        TEXTFILE_DIR.mkdir(parents=True, exist_ok=True)
        lines = [
            f"podkop_{spec.id}_sync_ok {1 if ok else 0}",
            f"podkop_{spec.id}_sync_changed {1 if changed else 0}",
        ]
        if kept is not None:
            lines.append(f"podkop_{spec.id}_sync_extra_kept {kept}")
        if dropped is not None:
            lines.append(f"podkop_{spec.id}_sync_extra_dropped {dropped}")
        path = TEXTFILE_DIR / f"podkop_{spec.id}_sync.prom"
        tmp = path.with_suffix(".prom.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def is_unhealthy(snap: tuple[int, int] | None) -> bool:
    return snap is not None and snap[0] * 2 < snap[1]


def failure(exc: Exception) -> dict:
    # Network, UCI and parser exceptions may contain credentials.
    message = str(exc) if isinstance(exc, SyncError) else "Ошибка синхронизации (" + type(exc).__name__ + ")"
    return {"ok": False, "message": message, "changed": False}


def replace_owned(current: list[str], spec: Provider, links: list[str]) -> list[str]:
    result = []
    inserted = False
    for link in current:
        if not owns(link, spec):
            result.append(link)
        elif not inserted:
            result.extend(links)
            inserted = True
    if not inserted:
        result.extend(links)
    return result


def is_due(spec: Provider, repair: bool, now: int) -> bool:
    if repair:
        return now - read_ts(attempt_path(spec)) >= URGENT_GAP_S
    return now >= (read_provider_schedule(spec.id) or 0)


def inspect_subscription(spec: Provider, action: str, current: list[str]) -> tuple[dict, list[str]]:
    now = int(time.time())
    old = [uri for uri in current if owns(uri, spec)]
    snap = None if action == "preview" else probe_hosts(current, spec=spec)
    repair = is_unhealthy(snap)
    if snap is not None and spec.id == "blanc":
        write_liveness(snap)
    status = {
        "alive": snap[0] if snap else None, "total": snap[1] if snap else len({host_of(u) for u in old}),
        "next_fetch": read_provider_schedule(spec.id), "changed": False,
    }
    if action == "tick" and not is_due(spec, repair, now):
        return {**status, "skipped": True}, []
    proxies = (clash_proxies() or {}).get("proxies", {})
    delays = {
        identity_key(uri): delay_of(proxies.get(f"{spec.section}-{index}-out", {}))
        for index, uri in enumerate(current, 1) if owns(uri, spec)
    }
    if action == "probe":
        _, servers = inspect_links(old, spec, delays)
        return {**status, "ok": True, "message": "Проверка завершена", "servers": servers, "kept": len(old)}, []
    if action != "preview":
        write_ts(attempt_path(spec))
    body, interval_h, usage = fetch_subscription(
        read_url(spec.url_file), load_profile(spec.profile_file), spec.profile_file, spec.fetch_servers,
        allow_switch=action != "preview",
    )
    uris = decode_subscription(body)
    kept, servers = inspect_links(uris, spec, delays)
    old_keys = {identity_key(u) for u in old}
    new_keys = {identity_key(u) for u in kept}
    status.update({
        "servers": servers, "usage": usage, "kept": len(kept), "dropped": len(uris) - len(kept),
        "added": [name_of(u) for u in kept if identity_key(u) not in old_keys],
        "removed": [name_of(u) for u in old if identity_key(u) not in new_keys],
    })
    if len(kept) < spec.min_kept:
        message = f"После фильтра осталось {len(kept)}, минимум {spec.min_kept}"
        return {**status, "ok": False, "message": message}, []
    same = fingerprint(old) == fingerprint(kept)
    update = spec.convert or not same or (repair and old != kept)
    if action == "preview":
        return {**status, "ok": True, "message": "Проверка завершена"}, []
    if spec.interval_minutes:
        status["next_fetch"] = now + spec.interval_minutes * 60
    else:
        status["next_fetch"] = plan_next(now, interval_h, failed=False)
    if update and not spec.convert:
        allowed_at = read_ts(RELOAD_FILE) + (TOKEN_REFRESH_GAP_S if same else RELOAD_GAP_S)
        if now < allowed_at:
            status["next_fetch"] = allowed_at
            return {**status, "ok": True, "message": "Обновление отложено до следующего разрешённого reload"}, []
    if update:
        return {**status, "ok": True, "message": "Обновлено", "changed": True}, kept
    return {**status, "ok": True, "message": "Без изменений"}, []


def record_result(spec: Provider, result: dict) -> None:
    if result.get("skipped"):
        return
    if not result["ok"]:
        result["next_fetch"] = plan_next(int(time.time()), None, failed=True)
    write_provider_schedule(spec.id, result["next_fetch"])
    metrics = {
        "ok": result["ok"], "changed": result["changed"],
        "kept": result.get("kept"), "dropped": result.get("dropped"),
    }
    if spec.id == "blanc":
        write_state(**metrics, next_fetch=result["next_fetch"])
    else:
        write_provider_metric(spec, **metrics)


SYNC_ERRORS = (SyncError, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, EOFError)


def sync_subscriptions(configs: list[dict], action: str) -> dict:
    """One transaction and at most one normal reload for all successful updates."""
    if action not in ("preview", "probe", "apply", "tick"):
        raise SyncError("Неизвестная операция")
    if action in ("apply", "tick") and PENDING_RELOAD_FILE.exists():
        try:
            if int(time.time()) - read_ts(RELOAD_FILE) < RELOAD_GAP_S:
                raise SyncError("Ожидается повторный reload Podkop")
            retry_reload()
        except SYNC_ERRORS as exc:
            return {c["id"]: failure(exc) for c in configs}
    specs = {}
    results = {}
    current = {}
    changes = {}
    convert = set()
    for config in configs:
        pid = config["id"]
        try:
            spec = Provider(config)
            if not spec.enabled and action in ("apply", "tick"):
                results[pid] = {"skipped": True}
                continue
            section = spec.section
            if pid in specs or any(s.section == section and s.prefix == spec.prefix for s in specs.values()):
                raise SyncError("Совпадают идентификаторы или префиксы подписок")
            specs[pid] = spec
            if section not in current:
                if action == "apply" and config.get("convert") is True:
                    convert.add(section)
                current[section] = read_uci_links(section, convert=action == "preview" or section in convert)
            result, kept = inspect_subscription(spec, action, current[section])
            results[pid] = result
            if kept:
                changes[section] = replace_owned(changes.get(section, current[section]), spec, kept)
        except SYNC_ERRORS as exc:
            results[pid] = failure(exc)
    if changes:
        try:
            apply_uci_and_reload(changes, current, convert)
        except SYNC_ERRORS as exc:
            for result in results.values():
                if result.get("changed"):
                    result.update(failure(exc))
    if action in ("apply", "tick"):
        for pid, spec in specs.items():
            record_result(spec, results[pid])
    return results


def sync_subscription(config: dict, action: str) -> dict:
    return sync_subscriptions([config], action)[config["id"]]


def cli_configs() -> list[dict]:
    if not MANAGED_CONFIG.exists():
        return [c for c in legacy_configs() if Path(c["url_file"]).is_file()]
    loader = importlib.machinery.SourceFileLoader("podkop_rpc", RPC_BRIDGE)
    bridge = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(bridge)
    try:
        return [
            {**item, "url_file": bridge.url_file(key)}
            for key, item in bridge.configs().items() if item["enabled"]
        ]
    except bridge.Invalid as exc:
        raise SyncError("Некорректная конфигурация LuCI") from exc


def tick(check: bool, force: bool) -> int:
    configs = cli_configs()
    action = "preview" if check else "apply" if force else "tick"
    results = sync_subscriptions(configs, action)
    rc = 0
    for pid, result in results.items():
        if result.get("skipped"):
            continue
        if not result["ok"]:
            log(f"{pid}: отказ: " + result["message"])
            rc = 1
            continue
        field = "extra" if pid == "blanc" else "kept"
        log(f"{pid} {field}={result['kept']} dropped={result['dropped']} " + result["message"])
    return rc


def run_probe() -> int:
    """Только метрика живости, без подписки. Clash API молчит — метрику не трогаем."""
    if MANAGED_CONFIG.exists():
        results = sync_subscriptions(cli_configs(), "probe")
        return int(any(not result["ok"] for result in results.values()))
    snap = probe_hosts(read_uci_links())
    if snap is None:
        return 0
    write_liveness(snap)
    return 0


def self_test(path: Path) -> int:
    extra, dropped = filter_extra(decode_subscription(path.read_text(encoding="utf-8")))
    print(summarize(extra, dropped, hh=0, other=0, sirius=0))
    if len(extra) < MIN_EXTRA:
        print(f"FAIL extra {len(extra)} < {MIN_EXTRA}")
        return 1
    print("self-test ok")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Синхронизация подписок Podkop")
    parser.add_argument(
        "--check",
        action="store_true",
        help="скачать и сравнить, UCI, reload и расписание не трогать",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="опросить сейчас, не ждать next_fetch",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="только снять живость адресов Blanc в метрику, без подписки, UCI и reload",
    )
    parser.add_argument(
        "--self-test",
        metavar="FILE",
        help="прогнать фильтр по локальному файлу подписки, без сети и UCI",
    )
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test(Path(args.self_test))

    import fcntl

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("уже запущен")
            return 0
        try:
            if args.probe:
                return run_probe()
            return tick(check=args.check, force=args.force)
        except SYNC_ERRORS as exc:
            log("отказ: " + failure(exc)["message"])
            if not args.check:
                write_state(ok=False, changed=False)
            return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
