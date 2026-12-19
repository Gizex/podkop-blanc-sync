#!/usr/bin/env python3
"""Подмена Blanc Extra в podkop urltest. Запускать на роутере.

Подписку podkop сам не качает. Запрос выглядит как Happ Android 4.7.1:
стабильные User-Agent и x-hwid (файл client.json), не wget.

Cron раз в 5 минут. Каждый запуск снимает живость адресов Blanc (один
delay-запрос на host через Clash API) и решает, идти ли в подписку:
  • плановый опрос: Blanc просит обновление раз в час, адреса он меняет
    около :07, поэтому опрос ставится на :12–:15 (ROTATE_OFFSET_S);
  • внеочередной: отвечает меньше половины адресов Blanc, не чаще раза
    в 10 минут.

Прямой TLS с WAN до подписки рвётся, тогда запрос идёт через mixed
sing-box, заголовки те же. Если mixed тоже RST (селектор сидит на мёртвой
ноде), селектор кратко переключается на живой outbound и запрос повторён.
Потом селектор возвращается на тот конфиг, что был выбран. На urltest
(«авто») скрипт сам не переключает: иначе urltest берёт другую ноду.

Дальше Blanc Extra → только города из KEEP_CITIES, без Whitelist.
xhttp и старое имя splithttp оставляем: их разбирает podkop 0.7.24
вместе с podkop-engine. Обычный sing-box такой транспорт не понимает.
Sirius и любой другой провайдер из providers.json качаются так же,
если на роутере лежит их url-файл. Ссылки, которые в этот заход не
обновлялись (HoneyHole и прочие), остаются в UCI.
В UCI и podkop reload — только если сменились адреса
(uuid@host:port). sni и sid Blanc отдаёт новыми на каждый запрос, на адреса
они не влияют и сами по себе reload не запускают. Исключение — внеочередной
опрос: свежие sni/sid берутся, даже если адреса те же (не чаще раза в 30 минут).
Reload не чаще раза в 10 минут.

URL подписки в репозиторий не класть. На роутере одна строка:
  /etc/podkop-sub/blanc.url   mode 600

N/A не режет: мёртвую ноду urltest и так не выбирает. Режем города вне
KEEP_CITIES и чужой транспорт.

Метрика (textfile): hosts_alive / hosts_total — активная проба адресов
Blanc, extra_kept — города после фильтра, не живые ответы.

На роутере: /usr/bin/podkop-blanc-sync, cron `*/5 * * * *` без аргументов.
--probe: только метрика живости, без подписки.
--check: скачать и сравнить, UCI, reload и расписание не трогать.
--force: опросить сейчас, не ждать расписания.
--self-test <файл base64>: прогнать фильтр по локальному файлу подписки.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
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
SELECTOR_TAG = "main-out"
URLTEST_TAG = "main-urltest-out"
# Свои HoneyHole. Их IP не ротируется вместе с Blanc, через них и качаем подписку.
HH_FETCH_SERVERS = frozenset({"132.243.213.233", "163.5.16.84"})

# Оставляем только эти города Blanc Extra (имя в подписке содержит город).
# 38 нод на 6 IP давали ~760 Reality-проб в час. Новые города Blanc не попадают
# в podkop, пока их не добавят сюда. Выбор по замеру 2026-10-13: Лондон, Мадрид,
# Загреб, Лиссабон медленные (11–18 Мбит/с против 23–30), Азия и Океания не нужны.
KEEP_CITIES = (
    "Цюрих",
    "Стокгольм",
    "Копенгаген",
    "Франкфурт",
    "Берлин",
    "Амстердам",
    "Милан",
    "Дублин",
    "Брюссель",
    "Прага",
    "Осло",
    "Будапешт",
    "Алматы",
    "Нью-Йорк",
)


class SyncError(Exception):
    """Отказ без записи UCI. Текст без URI и без URL подписки."""


class Provider:
    """Одна подписка. Секрет — в url_file, не здесь."""

    def __init__(
        self,
        id: str,
        prefix: str,
        url_file: Path,
        min_kept: int,
        name_must_contain: str | None = None,
        name_drop: tuple[str, ...] = (),
        keep_cities: tuple[str, ...] | None = None,
        transports: frozenset[str] = frozenset({"tcp"}),
        tcp_security: frozenset[str] = frozenset({"tls", "reality"}),
        xhttp_security: frozenset[str] = frozenset({"reality", "tls"}),
        profile_file: Path = PROFILE_FILE,
    ) -> None:
        self.id = id
        self.prefix = prefix
        self.url_file = url_file
        self.min_kept = min_kept
        self.name_must_contain = name_must_contain or None
        self.name_drop = name_drop
        self.keep_cities = keep_cities
        self.transports = transports
        self.tcp_security = tcp_security
        self.xhttp_security = xhttp_security
        self.profile_file = profile_file


PROVIDERS_FILE = Path("/etc/podkop-sub/providers.json")
SIRIUS_URL = Path("/etc/podkop-sub/sirius.url")


def blanc_provider() -> Provider:
    return Provider(
        id="blanc",
        prefix="BlancVPN",
        url_file=URL_FILE,
        min_kept=MIN_EXTRA,
        name_must_contain="extra",
        name_drop=("whitelist",),
        keep_cities=KEEP_CITIES,
        transports=frozenset({"tcp", "xhttp", "splithttp"}),
        tcp_security=frozenset({"reality"}),
        xhttp_security=frozenset({"reality", "tls"}),
        profile_file=PROFILE_FILE,
    )


def sirius_provider() -> Provider:
    # Короткое «рф» режется как отдельное слово, не как кусок «серфинг».
    return Provider(
        id="sirius",
        prefix="SiriusVPN",
        url_file=SIRIUS_URL,
        min_kept=1,
        name_drop=("whitelist", "россия", "russia", "москва", "moscow", "рф"),
        transports=frozenset({"tcp"}),
        tcp_security=frozenset({"tls", "reality"}),
        xhttp_security=frozenset({"reality", "tls"}),
        profile_file=PROFILE_FILE,
    )


def read_providers_file() -> dict | None:
    if not PROVIDERS_FILE.is_file():
        return None
    try:
        data = json.loads(PROVIDERS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError("providers.json не читается") from exc
    if not isinstance(data, dict):
        raise SyncError("providers.json: нужен объект")
    return data


def _tuple_field(item: dict, key: str, fallback: tuple[str, ...] | None) -> tuple[str, ...] | None:
    if key not in item:
        return fallback
    value = item[key]
    if value in (None, []):
        return None if key == "keep_cities" else ()
    if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
        raise SyncError(f"providers.json: {key} должен быть списком строк")
    return tuple(value)


def load_providers() -> list[Provider]:
    """Blanc и Sirius вшиты. providers.json дописывает провайдера или перекрывает поля."""
    specs = {spec.id: spec for spec in (blanc_provider(), sirius_provider())}
    order = ["blanc", "sirius"]
    data = read_providers_file()
    if not data:
        return [specs[key] for key in order]
    items = data.get("providers") or []
    if not isinstance(items, list):
        raise SyncError("providers.json: providers должен быть списком")
    for item in items:
        if not isinstance(item, dict) or not str(item.get("id") or "") or not str(item.get("prefix") or ""):
            raise SyncError("providers.json: у провайдера нужны id и prefix")
        pid = str(item["id"])
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", pid):
            raise SyncError("providers.json: id латиницей, со строчной буквы")
        base = specs.get(pid)
        url_raw = item.get("url_file")
        url_file = Path(str(url_raw)) if url_raw else (base.url_file if base else None)
        if url_file is None:
            raise SyncError("providers.json: нет url_file")
        must = item["name_must_contain"] if "name_must_contain" in item else (base.name_must_contain if base else None)
        spec = Provider(
            id=pid,
            prefix=str(item["prefix"]),
            url_file=url_file,
            min_kept=int(item.get("min_kept", base.min_kept if base else 1)),
            name_must_contain=str(must) if must else None,
            name_drop=_tuple_field(item, "name_drop", base.name_drop if base else ()) or (),
            keep_cities=_tuple_field(item, "keep_cities", base.keep_cities if base else None),
            transports=frozenset(_tuple_field(item, "transports", tuple(base.transports) if base else ("tcp",)) or ()),
            tcp_security=frozenset(
                _tuple_field(item, "tcp_security", tuple(base.tcp_security) if base else ("tls", "reality")) or ()
            ),
            xhttp_security=frozenset(
                _tuple_field(item, "xhttp_security", tuple(base.xhttp_security) if base else ("reality", "tls")) or ()
            ),
            profile_file=Path(str(item["profile_file"])) if item.get("profile_file") else (base.profile_file if base else PROFILE_FILE),
        )
        if pid not in specs:
            order.append(pid)
        specs[pid] = spec
    return [specs[key] for key in order]


def load_fetch_servers() -> frozenset[str]:
    """Через какие адреса качать подписку в первую очередь. Пустой список — любая живая нода."""
    data = read_providers_file()
    if not data or "fetch_servers" not in data:
        return HH_FETCH_SERVERS
    value = data["fetch_servers"]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SyncError("providers.json: fetch_servers должен быть списком строк")
    return frozenset(value)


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
    if name.startswith(spec.prefix):
        return uri
    base = uri.split("#", 1)[0]
    if name:
        label = f"{spec.prefix} · {name}"
    elif spec.id == "blanc":
        label = "BlancVPN · Extra"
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
    if "vless://" in text and not text.startswith("vless://"):
        # смесь мусора и ссылок, всё равно пробуем base64 целиком
        pass
    if text.startswith("vless://"):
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


def filter_links(uris: list[str], spec: Provider) -> tuple[list[str], list[str]]:
    """Вернуть (оставить, причины отказа по имени). Причины без URI."""
    kept: list[str] = []
    dropped: list[str] = []
    seen: set[str] = set()
    xhttp_ok = "xhttp" in spec.transports or "splithttp" in spec.transports
    for uri in uris:
        name = name_of(uri)
        low = name.lower()
        query = query_of(uri)
        transport = (query.get("type") or "").lower()
        security = (query.get("security") or "").lower()
        xhttp = transport in {"xhttp", "splithttp"}
        reason = ""
        for token in spec.name_drop:
            if name_dropped(low, token):
                reason = token.casefold()
                break
        if not reason and xhttp and not xhttp_ok:
            reason = f"transport {transport}"
        elif not reason and not xhttp and transport and transport not in spec.transports:
            reason = f"transport {transport}"
        elif not reason and xhttp and security and security not in spec.xhttp_security:
            reason = f"security {security}"
        elif not reason and not xhttp and security and security not in spec.tcp_security:
            reason = f"security {security}"
        elif not reason and spec.name_must_contain and spec.name_must_contain.casefold() not in low:
            reason = "не Extra" if spec.name_must_contain.casefold() == "extra" else f"не {spec.name_must_contain}"
        elif not reason and spec.keep_cities and not any(city in name for city in spec.keep_cities):
            reason = "не в списке"
        if reason:
            dropped.append(f"{reason}: {name or '(без имени)'}")
            continue
        key = endpoint_key(uri)
        if key in seen:
            dropped.append(f"дубль: {name}")
            continue
        seen.add(key)
        kept.append(titled(uri, spec))
    return kept, dropped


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
    return rest.partition("?")[0]


def fingerprint(uris: list[str]) -> str:
    keys = sorted(identity_key(uri) for uri in uris)
    return hashlib.sha256("\n".join(keys).encode()).hexdigest()[:16]


def read_uci_links() -> list[str]:
    result = subprocess.run(
        ["uci", "get", "podkop.main.urltest_proxy_links"],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        raise SyncError("uci get urltest_proxy_links не удался")
    return [part for part in result.stdout.split() if part.startswith("vless://")]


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
    ua = header_value.strip().splitlines()[0][:200]
    if not ua or not path.is_file():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("user_agent") == ua:
        return
    data["user_agent"] = ua
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def mixed_proxy() -> str | None:
    """Локальный mixed sing-box. Прямой TLS до подписки с WAN режется (RST)."""
    if not SING_BOX_CONFIG.is_file():
        return None
    try:
        data = json.loads(SING_BOX_CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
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


def _read_response(response) -> tuple[bytes, str | None, str | None]:
    raw = response.read(BODY_LIMIT + 1)
    if len(raw) > BODY_LIMIT:
        raise SyncError("подписка слишком большая")
    if response.headers.get("Content-Encoding", "").lower() == "gzip":
        raw = gzip.decompress(raw)
    return raw, response.headers.get("profile-update-interval"), response.headers.get("change-user-agent")


def fetch_once(url: str, profile: dict[str, str], proxy: str | None) -> tuple[bytes, str | None, str | None]:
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


def clash_base() -> str | None:
    if not SING_BOX_CONFIG.is_file():
        return None
    try:
        data = json.loads(SING_BOX_CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    listen = str(((data.get("experimental") or {}).get("clash_api") or {}).get("external_controller") or "")
    if not listen or ":" not in listen:
        return None
    if listen.startswith(":"):
        listen = "127.0.0.1" + listen
    return "http://" + listen


def clash_proxies() -> dict | None:
    base = clash_base()
    if not base:
        return None
    request = urllib.request.Request(base + "/proxies", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None
    return payload if isinstance(payload, dict) else None


def outbound_servers() -> dict[str, str]:
    if not SING_BOX_CONFIG.is_file():
        return {}
    try:
        data = json.loads(SING_BOX_CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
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
    rest = uri[len("vless://") :].split("#", 1)[0]
    auth, _, _query = rest.partition("?")
    _uuid, _, hostport = auth.partition("@")
    host, _, _port = hostport.partition(":")
    return host


def probe_hosts(links: list[str], only: str = "blanc") -> tuple[int, int] | None:
    """(живых адресов провайдера, всего). Один delay-запрос на host.

    История urltest при простое устаревает и показывает мёртвое живым.
    None — Clash API не отвечает: это не повод считать провайдера мёртвым.
    """
    base = clash_base()
    if not base or not clash_proxies():
        return None
    first: dict[str, int] = {}
    for index, uri in enumerate(links, start=1):
        if provider(uri) == only:
            first.setdefault(host_of(uri), index)
    if not first:
        return None
    query = urllib.parse.urlencode({"timeout": PROBE_TIMEOUT_MS, "url": PROBE_URL})

    def alive(index: int) -> bool:
        request = urllib.request.Request(f"{base}/proxies/main-{index}-out/delay?{query}")
        try:
            with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_MS / 1000 + 2) as response:
                return int(json.loads(response.read().decode("utf-8")).get("delay") or 0) > 0
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return False

    with ThreadPoolExecutor(max_workers=len(first)) as pool:
        results = list(pool.map(alive, first.values()))
    return sum(results), len(results)


def choose_fetch_tag(proxies: dict, servers: dict[str, str]) -> str | None:
    """Живая нода для повторного скачивания. Сначала свои HoneyHole, потом любой delay."""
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
        rank = 0 if servers.get(tag) in load_fetch_servers() else 1
        key = (rank, delay, tag)
        if best_key is None or key < best_key:
            best_key = key
            best_tag = tag
    return best_tag


def selector_now(proxies: dict | None) -> str | None:
    if not proxies:
        return None
    node = (proxies.get("proxies") or {}).get(SELECTOR_TAG)
    if not isinstance(node, dict):
        return None
    now = node.get("now")
    return now if isinstance(now, str) else None


def name_for_tag(tag: str | None, links: list[str]) -> str | None:
    """Имя конфига, на котором сидит селектор. Группа urltest — отдельная метка.

    Номер main-N-out после reload съезжает, имя в подписке остаётся.
    """
    if not tag:
        return None
    if tag == URLTEST_TAG:
        return URLTEST_TAG
    match = re.fullmatch(r"main-(\d+)-out", tag)
    if not match:
        return None
    index = int(match.group(1)) - 1
    if index < 0 or index >= len(links):
        return None
    return name_of(links[index]) or None


def tag_for_saved(saved: str | None, links: list[str]) -> str | None:
    if not saved:
        return None
    if saved == URLTEST_TAG:
        return URLTEST_TAG
    for index, uri in enumerate(links, start=1):
        if name_of(uri) == saved:
            return f"main-{index}-out"
    return None


def set_selector(tag: str) -> bool:
    base = clash_base()
    if not base:
        return False
    request = urllib.request.Request(
        base + "/proxies/" + urllib.parse.quote(SELECTOR_TAG),
        data=json.dumps({"name": tag}).encode("utf-8"),
        method="PUT",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status in (200, 204)
    except urllib.error.HTTPError as exc:
        return exc.code in (200, 204)
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def hold_selector(tag: str, *, after_reload: bool) -> None:
    """Дождаться, пока Clash API отдаёт нужный tag. После reload cache.db может вернуть старый pin."""
    settled = False
    for _ in range(12):
        if selector_now(clash_proxies()) == tag:
            settled = True
            break
        set_selector(tag)
        time.sleep(2)
    if not settled:
        log("selector на " + tag + " не встал")
        return
    if after_reload:
        time.sleep(3)
        if selector_now(clash_proxies()) != tag:
            set_selector(tag)
            time.sleep(1)
    now = selector_now(clash_proxies())
    log("selector " + (now if now else "не прочитан"))


def restore_selector(saved_name: str | None, links: list[str], *, after_reload: bool) -> None:
    """Вернуть ручной выбор. urltest только если на нём и сидели до запуска."""
    if not saved_name:
        log("selector не читался, не трогаю")
        return
    tag = tag_for_saved(saved_name, links)
    if not tag:
        log("прежний конфиг в списке не найден, на urltest не перевожу")
        return
    if selector_now(clash_proxies()) == tag and not after_reload:
        log("selector " + tag)
        return
    hold_selector(tag, after_reload=after_reload)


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
) -> tuple[str, int | None]:
    # URL и hwid не логируем. urllib не светит их в argv, в отличие от wget.
    # Сначала напрямую, как телефон. Если WAN рвёт TLS или отдаёт 503 — через mixed.
    # Mixed выходит в селектор: если там мёртвая нода, берём живую и повторяем.
    # Временный outbound снимаем сразу, ручной выбор не оставляем на этой ноде.
    previous = selector_now(clash_proxies())
    moved = False
    try:
        try:
            raw, interval_raw, provider_ua = fetch_once(url, profile, proxy=None)
        except SyncError as exc:
            if not retryable_fetch_error(exc):
                raise
            proxy = mixed_proxy()
            if not proxy:
                raise
            log(f"{exc}, повтор через mixed")
            try:
                raw, interval_raw, provider_ua = fetch_once(url, profile, proxy=proxy)
            except SyncError as mixed_exc:
                if not retryable_fetch_error(mixed_exc):
                    raise
                tag = choose_fetch_tag(clash_proxies() or {}, outbound_servers())
                if not tag or not set_selector(tag):
                    raise mixed_exc
                moved = tag != previous
                log(f"{mixed_exc}, повтор через {tag}")
                raw, interval_raw, provider_ua = fetch_once(url, profile, proxy=proxy)
        if not raw:
            raise SyncError("пустой ответ подписки")
        remember_provider_ua(provider_ua, profile_path)
        interval: int | None = None
        if interval_raw and interval_raw.strip().isdigit():
            interval = int(interval_raw.strip())
        return raw.decode("utf-8", errors="replace"), interval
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
    STATE_DIR.mkdir(parents=True, exist_ok=True)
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


def write_uci(links: list[str]) -> None:
    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup = PODKOP_UCI.parent / f"{BACKUP_PREFIX}{stamp}"
    shutil.copy2(PODKOP_UCI, backup)
    os.chmod(backup, 0o600)
    prune_backups()
    try:
        subprocess.run(
            ["uci", "-q", "delete", "podkop.main.urltest_proxy_links"],
            check=False,
            timeout=15,
        )
        for uri in links:
            subprocess.run(
                ["uci", "add_list", f"podkop.main.urltest_proxy_links={uri}"],
                check=True,
                timeout=15,
            )
        subprocess.run(["uci", "commit", "podkop"], check=True, timeout=15)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        shutil.copy2(backup, PODKOP_UCI)
        subprocess.run(["uci", "revert", "podkop"], check=False, timeout=15)
        raise SyncError("запись UCI не удалась, вернул бэкап файла") from exc


def reload_podkop() -> None:
    subprocess.run(
        ["/usr/bin/podkop", "reload"],
        check=True,
        timeout=RELOAD_TIMEOUT_S,
    )


def apply_uci_and_reload(links: list[str]) -> None:
    # Marker precedes UCI commit so a crash between commit and reload is recoverable.
    write_ts(PENDING_RELOAD_FILE)
    write_uci(links)
    retry_reload()


def retry_reload() -> None:
    write_ts(RELOAD_FILE)
    reload_podkop()
    PENDING_RELOAD_FILE.unlink()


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


class Fetched:
    def __init__(
        self,
        spec: Provider,
        links: list[str],
        dropped: list[str],
        repair: bool,
        interval_h: int | None,
    ) -> None:
        self.spec = spec
        self.links = links
        self.dropped = dropped
        self.repair = repair
        self.interval_h = interval_h


# Другие провайдеры, уже скачанные в этом тике. run_sync забирает их в ту же запись UCI.
PENDING: list[Fetched] = []


def other_specs() -> list[Provider]:
    return [spec for spec in load_providers() if spec.id != "blanc" and spec.url_file.is_file()]


def attempt_path(spec: Provider) -> Path:
    return STATE_DIR / f"last_attempt_{spec.id}"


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


def note_schedules(items: list[Fetched], *, check: bool, when: int | None = None) -> None:
    if check:
        return
    now = int(time.time())
    for item in items:
        stamp = when if when is not None else plan_next(now, item.interval_h, failed=False)
        write_provider_schedule(item.spec.id, stamp)


def collect_others(check: bool, force: bool) -> list[Fetched]:
    specs = other_specs()
    if not specs:
        return []
    now = int(time.time())
    links = read_uci_links()
    found: list[Fetched] = []
    for spec in specs:
        snap = None if check else probe_hosts(links, spec.id)
        repair = is_unhealthy(snap)
        if not (check or force):
            if repair:
                if now - read_ts(attempt_path(spec)) < URGENT_GAP_S:
                    continue
            else:
                due = read_provider_schedule(spec.id)
                if due is not None and now < due:
                    continue
        try:
            if not check:
                write_ts(attempt_path(spec))
            url = read_url(spec.url_file)
            profile = load_profile(spec.profile_file)
            body, interval_h = fetch_subscription(url, profile, spec.profile_file)
            kept, dropped = filter_links(decode_subscription(body), spec)
            if len(kept) < spec.min_kept:
                raise SyncError(f"{spec.id} после фильтра {len(kept)} < {spec.min_kept}, UCI не трогаю")
            found.append(Fetched(spec, kept, dropped, repair and not check, interval_h))
        except SyncError as exc:
            log(f"{spec.id}: отказ: {exc}")
            if not check:
                write_provider_schedule(spec.id, plan_next(now, None, failed=True))
                write_provider_metric(spec, ok=False, changed=False, kept=None, dropped=None)
    return found


def apply_fetched(items: list[Fetched], *, check: bool) -> int:
    """Записать провайдеров, которых Blanc в этот заход не забрал."""
    if not items:
        return 0
    current = read_uci_links()
    nxt = merge_links(current, {item.spec.id: item.links for item in items})
    guard_links(current, nxt)
    repair = any(item.repair for item in items)
    same = True
    for item in items:
        old = [uri for uri in current if provider(uri) == item.spec.id]
        if fingerprint(item.links) != fingerprint(old):
            same = False
        log(f"{item.spec.id} kept={len(item.links)} dropped={len(item.dropped)}")
        if not check:
            write_provider_metric(
                item.spec,
                ok=True,
                changed=False,
                kept=len(item.links),
                dropped=len(item.dropped),
            )
    if check or (same and not repair):
        note_schedules(items, check=check)
        log("check only" if check else "без reload")
        return 0
    since = int(time.time()) - read_ts(RELOAD_FILE)
    gap = TOKEN_REFRESH_GAP_S if same else RELOAD_GAP_S
    if since < gap:
        note_schedules(items, check=False, when=int(time.time()) + gap - since)
        log(f"reload был {since // 60} мин назад, жду")
        return 0
    try:
        apply_uci_and_reload(nxt)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        log("UCI уже новый, podkop reload не удался")
        note_schedules(items, check=False)
        return 1
    for item in items:
        write_provider_metric(
            item.spec,
            ok=True,
            changed=True,
            kept=len(item.links),
            dropped=len(item.dropped),
        )
    note_schedules(items, check=False)
    log("uci записан, podkop reload")
    return 0


def run_sync(check: bool, repair: bool, snap: tuple[int, int] | None) -> int:
    """Скачать подписку Blanc и при необходимости обновить UCI.

    repair — Blanc не отвечает, нужны свежие sni/sid, даже если адреса те же.
    PENDING, если он ещё не пуст, попадает в ту же запись, что и Blanc.
    """
    global PENDING
    if not URL_FILE.is_file():
        if PENDING:
            log("нет blanc.url, Blanc не трогаю")
            return 0
        raise SyncError(f"нет {URL_FILE}")
    url = read_url()
    profile = load_profile()
    # Имя снимаем до fetch: повтор через живую ноду временно двигает селектор.
    current = read_uci_links()
    saved_name = name_for_tag(selector_now(clash_proxies()), current)
    if not check:
        write_ts(ATTEMPT_FILE)
    try:
        body, interval_h = fetch_subscription(url, profile)
    except SyncError:
        if not check:
            write_schedule(plan_next(int(time.time()), None, failed=True))
        raise
    extra, dropped = filter_extra(decode_subscription(body))
    more_items = list(PENDING)
    more = {item.spec.id: item.links for item in more_items}
    if any(item.repair for item in more_items):
        repair = True
    nxt, hh, other, sirius = build_next(current, extra, more)
    PENDING = []
    hosts_same = fingerprint(extra) == fingerprint(
        [uri for uri in current if provider(uri) == "blanc"]
    )
    for item in more_items:
        old = [uri for uri in current if provider(uri) == item.spec.id]
        if fingerprint(item.links) != fingerprint(old):
            hosts_same = False
        log(f"{item.spec.id} kept={len(item.links)} dropped={len(item.dropped)}")
    nxt_fetch = plan_next(int(time.time()), interval_h, failed=False)
    if not check:
        write_schedule(nxt_fetch)
    log(summarize(extra, dropped, len(hh), len(other), len(sirius)))
    log("hosts " + ("same" if hosts_same else "changed") + (", repair" if repair else ""))

    def state(ok: bool, changed: bool) -> None:
        write_state(
            ok=ok,
            changed=changed,
            kept=len(extra),
            dropped=len(dropped),
            next_fetch=nxt_fetch,
            live=snap,
        )

    if check or (hosts_same and not repair):
        if not check:
            state(ok=True, changed=False)
        note_schedules(more_items, check=check)
        log("check only" if check else "без reload")
        if not check:
            restore_selector(saved_name, current, after_reload=False)
        return 0
    gap = TOKEN_REFRESH_GAP_S if hosts_same else RELOAD_GAP_S
    since = int(time.time()) - read_ts(RELOAD_FILE)
    if since < gap:
        write_schedule(int(time.time()) + gap - since)
        note_schedules(more_items, check=False, when=int(time.time()) + gap - since)
        state(ok=True, changed=False)
        log(f"reload был {since // 60} мин назад, жду")
        restore_selector(saved_name, current, after_reload=False)
        return 0
    try:
        apply_uci_and_reload(nxt)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        log("UCI уже новый, podkop reload не удался")
        note_schedules(more_items, check=False)
        state(ok=False, changed=True)
        restore_selector(saved_name, current, after_reload=False)
        return 1
    state(ok=True, changed=True)
    note_schedules(more_items, check=False)
    log("uci записан, podkop reload")
    restore_selector(saved_name, nxt, after_reload=True)
    return 0


def is_unhealthy(snap: tuple[int, int] | None) -> bool:
    return snap is not None and snap[0] * 2 < snap[1]


def tick_blanc(check: bool, force: bool) -> int:
    """Живость Blanc и решение, пора ли в его подписку. Без файла URL Blanc пропускается."""
    if not URL_FILE.is_file():
        return 0
    now = int(time.time())
    snap = probe_hosts(read_uci_links())
    if snap is not None and not check:
        write_liveness(snap)
    repair = is_unhealthy(snap)
    if not (check or force):
        if repair:
            if now - read_ts(ATTEMPT_FILE) < URGENT_GAP_S:
                return 0
            log("Blanc отвечает %d из %d адресов, внеочередной опрос" % snap)
        else:
            due = read_schedule()
            if due is not None and now < due:
                return 0
    return run_sync(check=check, repair=repair and not check, snap=snap)


def tick(check: bool, force: bool) -> int:
    """Каждые 5 минут: Blanc и остальные подписки, у которых есть url-файл."""
    global PENDING
    if not check and PENDING_RELOAD_FILE.exists():
        if int(time.time()) - read_ts(RELOAD_FILE) < RELOAD_GAP_S:
            return 1
        try:
            links = read_uci_links()
            saved_name = name_for_tag(selector_now(clash_proxies()), links)
            retry_reload()
            restore_selector(saved_name, links, after_reload=True)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            log("отложенный podkop reload не удался")
            return 1
    PENDING = collect_others(check, force)
    other_rc = 0
    try:
        blanc_rc = tick_blanc(check, force)
    finally:
        leftover = PENDING
        PENDING = []
        if leftover:
            try:
                other_rc = apply_fetched(leftover, check=check)
            except SyncError as exc:
                log(f"отказ: {exc}")
                other_rc = 1
    return blanc_rc or other_rc


def run_probe() -> int:
    """Только метрика живости, без подписки. Clash API молчит — метрику не трогаем."""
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
    parser = argparse.ArgumentParser(description="Синхронизация Blanc Extra в podkop")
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
        except SyncError as exc:
            log(f"отказ: {exc}")
            if not args.check:
                write_state(ok=False, changed=False)
            return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
