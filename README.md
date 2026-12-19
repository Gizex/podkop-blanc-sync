# podkop-blanc-sync

Podkop на OpenWrt не умеет subscription URL: `settings.update_interval` обновляет списки доменов, не VLESS. Скрипт подменяет в urltest те подписки, для которых на роутере лежит url-файл. Имя бинарника историческое: внутри не только Blanc.

Вшиты два провайдера:

| id | Префикс в UCI | Файл URL | Фильтр |
| --- | --- | --- | --- |
| `blanc` | `BlancVPN ·` | `/etc/podkop-sub/blanc.url` | только Extra, города `KEEP_CITIES`, без Whitelist |
| `sirius` | `SiriusVPN ·` | `/etc/podkop-sub/sirius.url` | TCP + TLS/Reality, без Whitelist и без РФ |

Нет файла — эту подписку скрипт не качает и уже лежащие ссылки не трогает. HoneyHole и любые другие имена, которые в этот заход не обновлялись, остаются на месте. HoneyHole в подписку не превращается: свои ноды по-прежнему руками.

Ещё один провайдер — объект в `/etc/podkop-sub/providers.json`, без правки Python. Пример: [providers.example.json](providers.example.json).

Зависимостей нет, только Python 3 стандартной библиотеки. Ставится на роутер, не на рабочую машину.

Агенту: сначала [AGENTS.md](AGENTS.md). Там порядок установки и что нельзя трогать.

## Что делает

Cron `*/5 * * * *` будит скрипт. Каждый запуск проверяет адреса тех провайдеров, у которых есть url-файл (один delay-запрос на host через Clash API). В подписку ходит не каждый тик, у каждого своё расписание:

- по расписанию, когда Blanc просит обновление (часто раз в час, окно :12–:15);
- вне очереди, если жива меньше половины адресов, не чаще раза в 10 минут.

Запрос выглядит как Happ Android 4.7.1: стабильные `User-Agent` и `x-hwid` из `/etc/podkop-sub/client.json`. Новый hwid на каждый запрос панель считает новым устройством и может отрезать подписку. Прямой TLS с WAN до подписки часто рвётся, тогда запрос идёт через локальный mixed sing-box.

Фильтр Blanc — города из `KEEP_CITIES` (или `keep_cities` в `providers.json` для id `blanc`). У Sirius списка городов нет. UCI переписывается один раз за заход и вызывается `podkop reload`, только если у кого-то из обновлённых провайдеров сменились адреса `uuid@host:port`. Новые sni/sid сами по себе reload не запускают. Исключение — внеочередной опрос при мёртвых адресах, не чаще раза в 30 минут.

## Файлы на роутере

| Путь | Кто пишет | Что |
| --- | --- | --- |
| `/usr/bin/podkop-blanc-sync` | установка | скрипт, mode 755 |
| `/etc/podkop-sub/blanc.url` | руками | Blanc, одна строка `https://…`, mode 600 |
| `/etc/podkop-sub/sirius.url` | руками | Sirius, так же. Нет файла — Sirius в UCI не трогается |
| `/etc/podkop-sub/providers.json` | руками | необязательно: новый провайдер или перекрытие полей |
| `/etc/podkop-sub/client.json` | скрипт при первом запуске | hwid и User-Agent, mode 600 |
| `/etc/crontabs/root` | установка | `*/5 * * * * /usr/bin/podkop-blanc-sync` |
| `/var/lib/podkop-sub/` | скрипт | расписание и метки времени |
| `/var/lib/node_exporter/podkop_blanc_sync.prom` | скрипт | метрики textfile |
| `/etc/config/podkop.bak-blanc-sync-*` | скрипт перед записью UCI | бэкап, хранит 24 штуки, mode 600 |

Живые URL и `client.json` в git не класть. Шаблоны: [blanc.url.example](blanc.url.example), [sirius.url.example](sirius.url.example).

## Установка

Нужен уже работающий podkop: `connection_type=proxy`, `proxy_config_type=urltest`. Ссылки HoneyHole и Sirius заранее не обязательны. Если HoneyHole в списке уже есть, скрипт откажется записать UCI, когда после склейки их не осталось.

Какие подписки обновлять — решает наличие url-файла, не код. Sirius включается тем же способом, что Blanc: файл `/etc/podkop-sub/sirius.url`. Чужой провайдер — секция ниже.

Города Blanc и предпочтительные адреса, через которые качать подписку, можно не править в Python: `keep_cities` у id `blanc` и `fetch_servers` в `providers.json`. Пустой `fetch_servers` значит «любая живая нода». Нет ключа — остаются адреса HoneyHole из скрипта.

```sh
ssh router 'mkdir -p /etc/podkop-sub && chmod 700 /etc/podkop-sub'
ssh router 'cat > /usr/bin/podkop-blanc-sync' < podkop-blanc-sync.py
ssh router 'chmod 755 /usr/bin/podkop-blanc-sync && python3 -m py_compile /usr/bin/podkop-blanc-sync'
```

URL каждой подписки положи отдельной командой и сразу закрой mode 600. Для Blanc это `/etc/podkop-sub/blanc.url`, для Sirius — `/etc/podkop-sub/sirius.url`. Скрипт не возьмёт файл, если его могут читать не только root. `client.json` один на все подписки: личность Happ, не пароль провайдера.

Одна строка cron. Повторная установка не должна добавлять вторую.

```sh
ssh router 'grep -q "^[^#]* /usr/bin/podkop-blanc-sync$" /etc/crontabs/root || echo "*/5 * * * * /usr/bin/podkop-blanc-sync" >> /etc/crontabs/root'
ssh router '/etc/init.d/cron enable; /etc/init.d/cron restart'
```

Перезапуск cron podkop не трогает.

Первый прогон без записи UCI:

```sh
ssh router '/usr/bin/podkop-blanc-sync --check'
```

В логе будут числа `hh`, `sirius`, `extra` и имена городов. Полные `vless://` оттуда не печатай.

`--force` скачивает сразу и может сделать `podkop reload`. Reload снимает nft и sing-box: SSH через этот же podkop обрывается. Команду давай только после явного согласия и в фоне, проверку — новой сессией.

## Другой провайдер

Тот же запрос, что у Blanc: заголовки Happ, ответ base64 или список `vless://`. В `/etc/podkop-sub/providers.json` дописывается объект, вшитые Blanc и Sirius из-за этого не пропадают. Поля, которых нет в объекте, остаются как у вшитого провайдера с тем же `id`.

```json
{
  "providers": [
    {
      "id": "example",
      "prefix": "ExampleVPN",
      "url_file": "/etc/podkop-sub/example.url",
      "min_kept": 1,
      "name_drop": ["whitelist"],
      "transports": ["tcp"],
      "tcp_security": ["tls", "reality"]
    }
  ]
}
```

`id` — латиница со строчной буквы. `prefix` — начало имени в UCI, скрипт допишет `ExampleVPN · …`, если в подписке этого префикса ещё нет. `min_kept` — меньше узлов после фильтра, и старые ссылки этого префикса не меняются. `keep_cities` пустым списком снимает фильтр городов. `name_must_contain` оставляет только имена с этой подстрокой (`extra` у Blanc). Короткое слово в `name_drop` (до 3 букв, например `рф`) ищется отдельно, длинное — как подстрока.

Дальше url-файл mode 600 и `--check`. Пока файла нет, провайдер в списке просто спит.

## Ручки

| Флаг | Эффект |
| --- | --- |
| без флагов | тик cron: проба, и в подписку только если пора |
| `--check` | скачать и сравнить, UCI, reload, метрики и расписание не трогать |
| `--force` | опросить сейчас, не ждать расписания; может reload |
| `--probe` | только живость адресов в метрику |
| `--self-test FILE` | фильтр по локальному файлу подписки, без сети и UCI |

Локальные тесты, без роутера:

```sh
python3 -m unittest test_podkop_blanc_sync.py
```

## Откат

Скрипт перед записью копирует `/etc/config/podkop` в `/etc/config/podkop.bak-blanc-sync-<время>`. Вернуть файл бэкапа на место и сделать `podkop reload` (reload снова оборвёт сессию через podkop). `client.json` не удалять: тот же hwid нужен и после отката.

## Метрики

Файл `/var/lib/node_exporter/podkop_blanc_sync.prom`:

- `podkop_blanc_sync_ok` — последний заход в подписку удался
- `podkop_blanc_sync_changed` — был reload
- `podkop_blanc_sync_extra_kept` / `extra_dropped` — города после фильтра, не живые ответы
- `podkop_blanc_sync_hosts_alive` / `hosts_total` — активная проба адресов Blanc
- `podkop_blanc_sync_next_fetch_unixtime` — когда скрипт пойдёт в подписку Blanc снова

У остальных провайдеров свой файл `/var/lib/node_exporter/podkop_<id>_sync.prom` с `ok`, `changed`, `extra_kept`, `extra_dropped`. Расписание каждого лежит в `/var/lib/podkop-sub/schedule.json` в объекте `providers`, ключ Blanc по-прежнему `next_fetch`.

После успешной записи UCI маркер `pending_reload` сохраняется до успешного reload. При ошибке следующий обычный тик повторяет reload спустя минимум 10 минут, даже если список подписок уже совпадает. При `--check` повтор не выполняется.
