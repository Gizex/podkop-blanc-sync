# podkop-blanc-sync

Podkop на OpenWrt не умеет subscription URL: `settings.update_interval` обновляет списки доменов, не VLESS. Этот скрипт раз в час подменяет в urltest только **Blanc Extra**. HoneyHole, Sirius и прочие ссылки в UCI остаются как есть.

Зависимостей нет, только Python 3 стандартной библиотеки. Ставится на роутер, не на рабочую машину.

Агенту: сначала [AGENTS.md](AGENTS.md). Там порядок установки и что нельзя трогать.

## Что делает

Cron `*/5 * * * *` будит скрипт. Каждый запуск проверяет, отвечают ли адреса Blanc (один delay-запрос на host через Clash API). В подписку ходит не каждый тик:

- по расписанию, когда Blanc просит обновление (часто раз в час, окно :12–:15);
- вне очереди, если жива меньше половины адресов, не чаще раза в 10 минут.

Запрос выглядит как Happ Android 4.7.1: стабильные `User-Agent` и `x-hwid` из `/etc/podkop-sub/client.json`. Новый hwid на каждый запрос панель считает новым устройством и может отрезать подписку. Прямой TLS с WAN до подписки часто рвётся, тогда запрос идёт через локальный mixed sing-box.

В urltest попадают только города из `KEEP_CITIES` в начале `podkop-blanc-sync.py`. Whitelist и чужой транспорт отбрасываются. UCI переписывается и вызывается `podkop reload`, только если сменились адреса `uuid@host:port`. Новые sni/sid сами по себе reload не запускают: Blanc отдаёт их на каждый запрос. Исключение — внеочередной опрос при мёртвых адресах, не чаще раза в 30 минут.

## Файлы на роутере

| Путь | Кто пишет | Что |
| --- | --- | --- |
| `/usr/bin/podkop-blanc-sync` | установка | скрипт, mode 755 |
| `/etc/podkop-sub/blanc.url` | руками | одна строка `https://…`, mode 600 |
| `/etc/podkop-sub/client.json` | скрипт при первом запуске | hwid и User-Agent, mode 600 |
| `/etc/crontabs/root` | установка | `*/5 * * * * /usr/bin/podkop-blanc-sync` |
| `/var/lib/podkop-sub/` | скрипт | расписание и метки времени |
| `/var/lib/node_exporter/podkop_blanc_sync.prom` | скрипт | метрики textfile |
| `/etc/config/podkop.bak-blanc-sync-*` | скрипт перед записью UCI | бэкап, хранит 24 штуки, mode 600 |

Живой URL и `client.json` в git не класть. Пример без секрета: [blanc.url.example](blanc.url.example).

## Установка

Нужен уже работающий podkop: `connection_type=proxy`, `proxy_config_type=urltest`. В `podkop.main.urltest_proxy_links` уже должны быть ссылки с именами `HoneyHole · …` и `SiriusVPN · …`. Без них скрипт откажется подменять Blanc. Имена Blanc после синхронизации — `BlancVPN · …`.

Перед чужим роутером поправь в скрипте `KEEP_CITIES` и `HH_FETCH_SERVERS` (стабильные ноды, через которые качается подписка, если селектор сидит на мёртвой).

```sh
ssh router 'mkdir -p /etc/podkop-sub && chmod 700 /etc/podkop-sub'
ssh router 'cat > /usr/bin/podkop-blanc-sync' < podkop-blanc-sync.py
ssh router 'chmod 755 /usr/bin/podkop-blanc-sync && python3 -m py_compile /usr/bin/podkop-blanc-sync'
```

URL подписки положи отдельной командой, не через историю с полным URL в чате, и сразу `chmod 600 /etc/podkop-sub/blanc.url`. Скрипт не возьмёт файл, если его могут читать не только root.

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

## Ручки

| Флаг | Эффект |
| --- | --- |
| без флагов | тик cron: проба, и в подписку только если пора |
| `--check` | скачать и сравнить, UCI, reload и расписание не трогать |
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
- `podkop_blanc_sync_next_fetch_unixtime` — когда скрипт пойдёт в подписку снова
