# Агенту: поставить podkop-blanc-sync

Читай этот файл до любых команд на роутере. Скрипт обновляет подписки urltest, для которых есть url-файл: Blanc и Sirius вшиты, следующий провайдер добавляется через `providers.json`. Подробности — в [README.md](README.md). HoneyHole скрипт не качает.

## Сначала проверь, не стоит ли уже

Если на роутере есть `/usr/bin/podkop-blanc-sync` и в `/etc/crontabs/root` ровно одна строка `*/5 * * * * /usr/bin/podkop-blanc-sync`, установка не нужна. Обновляй бинарник только когда об этом попросили: сравни `sha256sum` локального `podkop-blanc-sync.py` и файла на роутере, затем залей новый. Cron, url-файлы и `client.json` при обновлении бинарника не трогай. `podkop reload` для смены скрипта не нужен: следующий тик cron подхватит файл.

## Чего не делать

- Не печатать и не коммитить URL подписки, `vless://`, UUID, pbk, sid, hwid и содержимое `client.json`. В чат и в git — только пути и счётчики.
- Не вызывать `podkop reload` и `podkop restart` без явного «да». Сессия на роутер часто идёт через этот podkop и оборвётся. С согласием — только в фоне, без `sleep` в той же SSH: `/usr/bin/podkop reload >/tmp/podkop-reload.log 2>&1 &`. Проверка — новой сессией.
- `--force` пишет UCI и может сделать reload. До «да» допустим только `--check`.
- Не создавать новый `client.json`, если файл уже есть. Новый hwid панель считает новым устройством.
- Не дописывать вторую строку cron и не возвращать старый cron с `--probe`.
- Не класть живые `blanc.url`, `sirius.url` и прочие url-файлы в репозиторий. Шаблоны — `*.url.example`.

Канал к OpenWrt, где нет SFTP: `ssh router 'cat > /tmp/file' < local`. Не `scp`, если на роутере нет `/usr/libexec/sftp-server`.

## Предусловия

Остановись и скажи, чего не хватает, если любое из этого не так:

1. OpenWrt, пакеты `podkop` и `python3`. Проверка: `python3 --version`, `/usr/bin/podkop` есть.
2. Podkop в режиме proxy + urltest. Не выдумывай режим по имени: `uci get podkop.main.connection_type` и `uci get podkop.main.proxy_config_type`.
3. Пользователь дал URL каждой подписки, которую надо качать. В репозитории их нет. Нет файла — этот провайдер не обновляется, старые ссылки остаются.
4. Для чужого роутера не оставляй чужие `fetch_servers`. Свои адреса — ключ `fetch_servers` в `providers.json`, либо пустой список, если качать через любую живую ноду. Города Blanc при необходимости перекрой `keep_cities` у id `blanc`, Python не правь.

Счётчик имён, печатает только числа:

```sh
python3 - <<'PY'
import subprocess, urllib.parse
raw = subprocess.check_output(["uci", "get", "podkop.main.urltest_proxy_links"], text=True)
n = {"hh": 0, "blanc": 0, "sirius": 0, "other": 0}
for part in raw.split():
    if not part.startswith("vless://"):
        continue
    name = urllib.parse.unquote(part.split("#", 1)[1]) if "#" in part else ""
    if name.startswith("HoneyHole"):
        n["hh"] += 1
    elif name.startswith("BlancVPN"):
        n["blanc"] += 1
    elif name.startswith("SiriusVPN"):
        n["sirius"] += 1
    else:
        n["other"] += 1
print(n)
PY
```

Запускай это на роутере. Числа до синхронизации — просто снимок. Ноль у провайдера без url-файла нормален: скрипт его не потребует. `other` — имена без известных префиксов, их скрипт тоже не стирает.

## Установка

Работай из корня этого репозитория. Подставь свой ssh-алиас вместо `router`.

```sh
ssh router 'mkdir -p /etc/podkop-sub && chmod 700 /etc/podkop-sub'
ssh router 'cat > /usr/bin/podkop-blanc-sync' < podkop-blanc-sync.py
ssh router 'chmod 755 /usr/bin/podkop-blanc-sync && python3 -m py_compile /usr/bin/podkop-blanc-sync'
```

Каждый url-файл: одна строка `https://…`, комментарии `#` можно. Mode 600, каталог 700. Скрипт откажется, если файл читает не только root.

Sirius — тот же порядок, путь `/etc/podkop-sub/sirius.url`. Отдельный cron не нужен.

Новый провайдер, не Blanc и не Sirius: объект в `/etc/podkop-sub/providers.json` по [providers.example.json](providers.example.json), свой url-файл mode 600, затем `--check`. Поля фильтра смотри в README, секцию «Другой провайдер». `id` латиницей со строчной буквы, `prefix` — как имена должны начинаться в UCI. Пока не увидел в логе `--check` число `kept` не меньше `min_kept`, UCI не пиши.

```sh
ssh router 'grep -q "^[^#]* /usr/bin/podkop-blanc-sync$" /etc/crontabs/root || echo "*/5 * * * * /usr/bin/podkop-blanc-sync" >> /etc/crontabs/root'
ssh router '/etc/init.d/cron enable; /etc/init.d/cron restart'
```

`client.json` не создавай руками. Его напишет первый `--check` или тик cron.

## Проверка

Локально, до заливки на роутер:

```sh
python3 -m unittest test_podkop_blanc_sync.py
```

На роутере, без записи UCI:

```sh
ssh router '/usr/bin/podkop-blanc-sync --check'; echo exit:$?
```

Успех: код 0. Для Blanc строка `hh=… other=… sirius=… extra=… dropped=…`, `extra` не меньше 5, если `blanc.url` есть. Для остальных в логе `<id> kept=… dropped=…`, `kept` не меньше `min_kept`. Если кода 0 нет, смотри `logread -e podkop-blanc-sync` и текст `отказ:` — там нет URI. Частые отказы: нет файла URL, mode не 600, HTTP не 200, после фильтра мало узлов.

После `--check` убедись, что UCI не менялся: снова счётчик имён и `uci changes` пустой.

Метрика появляется на обычном тике, не на `--check`: `/var/lib/node_exporter/podkop_blanc_sync.prom`.

## Когда можно применить список

Только после явного «да» на reload. Тогда `--force` или дождаться cron. Reload не чаще раза в 10 минут заложен в скрипт. Если SSH оборвался, это ожидаемо: зайди снова и проверь счётчик и `logread -e podkop-blanc-sync`.

Откат: последний `/etc/config/podkop.bak-blanc-sync-*` вернуть на `/etc/config/podkop` и снова reload, тоже только с «да». `client.json` не удалять.
