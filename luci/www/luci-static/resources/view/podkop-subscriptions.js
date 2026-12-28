'use strict';
'require view';
'require rpc';
'require poll';

const ru = (document.documentElement.lang || navigator.language).toLowerCase().startsWith('ru');
const t = (russian, english) => ru ? russian : english;
const configKeys = [
	'id', 'preset', 'prefix', 'section', 'enabled', 'interval_minutes', 'min_kept',
	'keep_cities', 'name_must_contain', 'name_drop', 'transports', 'tcp_security',
	'xhttp_security', 'exclude_names', 'fetch_servers'
];

function configOf(source) {
	const config = {};
	for (const key of configKeys)
		if (source[key] !== undefined)
			config[key] = source[key];
	return config;
}

const calls = {};
for (const method of ['status', 'check_update', 'update', 'routes', 'select', 'preview', 'save', 'remove', 'apply', 'probe', 'rollback', 'import_config'])
	calls[method] = rpc.declare({
		object: 'podkop.subscriptions',
		method: method,
		params: ['payload'],
		expect: { '': {} },
		reject: true
	});

async function request(method, payload = {}) {
	const response = await calls[method](JSON.stringify(payload));
	if (!response.ok)
		throw new Error(response.message || t('Ошибка запроса к роутеру', 'Router request failed'));
	return response;
}

async function waitForJob() {
	const end = Date.now() + 150000;
	do {
		await new Promise(resolve => setTimeout(resolve, 1500));
		let data;
		try {
			data = await request('status');
		} catch (error) {
			// Podkop reload can briefly interrupt the status request.
			if (Date.now() >= end)
				throw error;
			continue;
		}
		if (!data.busy)
			return data;
	} while (Date.now() < end);
	throw new Error(t('Операция затянулась. Проверьте журнал.', 'Operation timed out. Check history.'));
}

// Use text nodes for all provider-supplied names, status messages and log entries.
function el(tag, className, ...children) {
	const node = document.createElement(tag);
	if (className)
		node.className = className;
	for (const child of children)
		if (child != null)
			node.append(child);
	return node;
}

function button(label, onClick, type = '') {
	const node = el('button', 'cbi-button ' + type, label);
	node.type = 'button';
	node.addEventListener('click', onClick);
	return node;
}

function dateTime(epoch) {
	return epoch > 0 ? new Date(epoch * 1000).toLocaleString(ru ? 'ru-RU' : 'en-GB', {
		day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'
	}) : '—';
}

function bytes(value) {
	if (!value)
		return '0 B';
	const unit = Math.min(4, Math.max(0, Math.floor(Math.log(value) / Math.log(1024))));
	return (value / Math.pow(1024, unit)).toFixed(1) + ' ' + ['B', 'KiB', 'MiB', 'GiB', 'TiB'][unit];
}

function metric(label, value) {
	return el('div', 'ps-metric', el('small', '', label), el('strong', '', value ?? '—'));
}

function latency(ms) {
	if (!(ms > 0))
		return el('span', 'ps-muted', t('Нет данных', 'No data'));
	return el('b', ms < 150 ? 'ps-online' : ms < 300 ? 'ps-warning' : 'ps-error', ms + t(' мс', ' ms'));
}

function usageDetails(usage) {
	if (!usage || usage.used == null)
		return null;
	const volume = usage.total > 0 ? bytes(usage.used) + ' / ' + bytes(usage.total) : bytes(usage.used);
	return el('div', 'ps-metrics',
		metric(t('Трафик', 'Usage'), volume),
		usage.expire ? metric(t('Действует до', 'Expires'), dateTime(usage.expire)) : null);
}

function describe(message) {
	if (ru || !message)
		return message;
	return message
		.replace('Проверка завершена', 'Check complete')
		.replace('Обновление отложено до следующего разрешённого reload', 'Waiting for the next allowed reload')
		.replace('Обновлено', 'Updated')
		.replace('Без изменений', 'No changes')
		.replace('После фильтра осталось', 'Selected after filtering')
		.replace(', минимум', ', minimum')
		.replace('не в списке', 'City not listed')
		.replace('дубль', 'Duplicate');
}

function updateError(error) {
	if (error === 'rollback')
		return t('Не удалось подтвердить откат Perekop. Проверьте установку по SSH.',
			'Could not verify the Perekop rollback. Check the installation over SSH.');
	if (error === 'install')
		return t('Обновление Perekop не установлено. Проверьте релиз и свободное место.',
			'Perekop update failed. Check the release and available space.');
	return t('Не удалось проверить релиз Perekop на GitHub.', 'Could not check the Perekop release on GitHub.');
}

function download(subscriptions) {
	const json = JSON.stringify({ subscriptions: subscriptions.map(configOf) }, null, 2);
	const link = el('a');
	link.href = URL.createObjectURL(new Blob([json], { type: 'application/json' }));
	link.download = 'podkop-subscriptions.json';
	link.click();
	setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function field(label, input) {
	return el('label', 'ps-field', el('span', '', label), input);
}

function input(type, value, options = {}) {
	return Object.assign(el('input'), { type, value: value == null ? '' : value }, options);
}

function select(items, value) {
	const node = el('select');
	for (const [key, label] of Object.entries(items))
		node.add(new Option(label, key));
	node.value = value;
	return node;
}

function splitList(value) {
	return value.split(',').map(item => item.trim()).filter(Boolean);
}

function showServers(result, excluded, onChange) {
	const box = el('section', 'ps-preview');
	if (!result)
		return box;
	const added = result.added || [];
	const removed = result.removed || [];
	box.append(el('div', 'ps-metrics',
		metric(t('Подходит', 'Selected'), result.kept ?? '—'),
		metric(t('Исключено', 'Filtered'), result.dropped ?? '—'),
		metric(t('Добавится', 'To add'), '+' + added.length),
		metric(t('Удалится', 'To remove'), '−' + removed.length)));
	if (result.message)
		box.append(el('p', result.ok ? '' : 'ps-error', describe(result.message)));
	for (const [label, names] of [[t('Добавятся', 'Additions'), added], [t('Удалятся', 'Removals'), removed]])
		if (names.length)
			box.append(el('details', '', el('summary', '', label), el('p', '', names.join(', '))));
	const nodes = result.servers || [];
	if (!nodes.length)
		return box;
	const rows = el('div', 'ps-grid ps-nodes');
	const search = input('search', '', { placeholder: t('Поиск сервера', 'Find a server') });
	search.setAttribute('aria-label', search.placeholder);
	search.addEventListener('input', () => {
		for (const row of rows.children)
			row.hidden = !row.textContent.toLowerCase().includes(search.value.toLowerCase());
	});
	const choices = new Map();
	for (const server of nodes) {
		const name = server.name;
		const allowed = server.selected || server.reason === 'excluded';
		const check = input('checkbox', '', { checked: allowed && !excluded.has(name), disabled: !allowed });
		if (allowed) {
			if (!choices.has(name))
				choices.set(name, []);
			choices.get(name).push(check);
			check.addEventListener('change', () => {
				if (check.checked)
					excluded.delete(name);
				else
					excluded.add(name);
				for (const peer of choices.get(name))
					peer.checked = check.checked;
				onChange();
			});
		}
		const detail = [server.transport, server.security].filter(Boolean).join(' / ');
		rows.append(el('label', 'ps-tile', el('strong', '', check, ' ', name),
			el('div', 'ps-foot', el('span', '', allowed ? detail : describe(server.reason) || t('Фильтр', 'Filtered')),
				server.delay > 0 ? latency(server.delay) : null)));
	}
	box.append(search, rows);
	return box;
}

return view.extend({
	handleSave: null,
	handleSaveApply: null,
	handleReset: null,

	load() {
		return request('status');
	},

	render(data) {
		this.data = data;
		this.content = el('div');
		this.note = el('div', 'ps-note');
		this.note.setAttribute('role', 'status');
		this.root = el('div', 'podkop-subscriptions', this.note, this.content);
		const css = el('link');
		css.rel = 'stylesheet';
		css.href = L.resource('podkop-subscriptions.css');
		this.root.prepend(css);
		this.writable = L.hasViewPermission();
		this.page = 'servers';
		this.overview();
		poll.add(async () => {
			if (!this.root.isConnected || this.loading || this.editor || this.dirty || (this.page === 'routes' && !this.data.busy))
				return;
			try {
				const previous = this.data;
				const data = await request('status');
				if (previous !== this.data || (this.page === 'routes' && !previous.busy))
					return;
				if (!this.loading && !this.editor && !this.dirty && (this.page === 'diagnostics' ||
					JSON.stringify({ ...data, diagnostics: null }) !== JSON.stringify({ ...previous, diagnostics: null }))) {
					this.data = data;
					this.overview();
				}
			} catch (err) {
				this.notify(err.message, true);
			}
		}, 15);
		return this.root;
	},

	notify(message, error = false) {
		this.note.textContent = describe(message) || '';
		this.note.classList.toggle('ps-error', error);
	},

	async run(action) {
		if (this.loading)
			return;
		this.loading = true;
		this.content.inert = true;
		this.root.setAttribute('aria-busy', 'true');
		this.notify('');
		try {
			await action();
		} catch (err) {
			this.notify(err.message, true);
		} finally {
			this.loading = false;
			this.content.inert = false;
			this.root.removeAttribute('aria-busy');
		}
	},

	async refresh() {
		this.data = await request('status');
		this.overview();
	},

	execute(method, payload, confirmation) {
		if (confirmation && !window.confirm(confirmation))
			return;
		this.run(async () => {
			const reply = await request(method, payload);
			if (method === 'probe') {
				this.notify(t('Проверяю DNS и HTTPS…', 'Checking DNS and HTTPS…'));
				this.data = await waitForJob();
				this.overview();
				this.notify(this.data.events?.[0]?.message || '', this.data.overview?.dns === false);
				return;
			}
			await this.refresh();
			this.notify(reply.message || t('Запрос принят', 'Request accepted'));
		});
	},

	apply(id) {
		this.execute('apply', id ? { id } : {}, t(
			'Обновить подписки? При изменениях Podkop перезагрузит конфигурацию. VPN может кратковременно отключиться.',
			'Update subscriptions? Podkop will reload if needed. VPN connectivity may briefly drop.'));
	},

	importSettings() {
		const file = input('file', '', { accept: '.json,application/json' });
		file.onchange = () => this.run(async () => {
			const selected = file.files[0];
			if (!selected || selected.size > 262144)
				throw new Error(t('Выберите JSON до 256 КиБ', 'Choose a JSON file up to 256 KiB'));
			let subscriptions;
			try {
				subscriptions = JSON.parse(await selected.text()).subscriptions;
			} catch {
				throw new Error(t('Некорректный JSON', 'Invalid JSON'));
			}
			if (!Array.isArray(subscriptions) || !subscriptions.length)
				throw new Error(t('В файле нет подписок', 'No subscriptions in the file'));
			const accepted = window.confirm(t(
				'Импортировать настройки подписок? Проверьте URL после импорта. Количество подписок — ',
				'Import settings? Check URLs after importing. Subscriptions to import — ') + subscriptions.length);
			if (accepted) {
				await request('import_config', { subscriptions: subscriptions.map(configOf) });
				await this.refresh();
			}
			this.notify(accepted ? t('Настройки импортированы', 'Settings imported') : '');
		});
		file.click();
	},

	serverList(group) {
		const current = group.servers.find(node => node.active);
		const known = group.servers.filter(node => node.delay > 0).length;
		const title = group.prefix || t('Другие серверы', 'Other servers');
		const grid = el('div', 'ps-grid');
		const header = el('div', 'ps-line',
			el('h3', '', title, this.data.sections.length > 1 ? ' · ' + group.section : ''),
			el('small', '', t('Ответили ', 'Responding ') + known + ' / ' + group.servers.length));
		for (const node of group.servers) {
			const selectable = this.writable && node.tag && (!node.active || group.auto);
			const tile = el(selectable ? 'button' : 'div', 'ps-tile' + (node.active ? ' ps-selected' : ''),
				el('strong', '', node.name),
				el('div', 'ps-foot', el('span', '', node.active ? t('✓ Выбран', '✓ Selected') : node.transport),
					latency(node.delay)));
			if (selectable) {
				tile.type = 'button';
				tile.title = node.active ? t('Закрепить вручную', 'Pin manually') : t('Выбрать сервер', 'Select server');
				tile.onclick = () => this.execute('select', {
					section: group.section, tag: node.tag, key: node.key
				});
			}
			grid.append(tile);
		}
		if (current && !group.auto && this.writable && group.section !== this.data.overview?.section)
			header.append(this.autoButton(group.section));
		return el('section', 'ps-group', header, grid);
	},

	autoButton(section) {
		return button(t('Вернуть автовыбор', 'Return to auto'), () => this.execute('select', {
			section, tag: section + '-urltest-out'
		}), 'cbi-button-apply');
	},

	servers() {
		const { groups = [], overview, subscriptions } = this.data;
		const box = el('div');
		if (groups.length) {
			const bar = el('div', 'ps-line ps-active');
			if (overview?.active)
				bar.append(el('div', '', el('small', '', overview.auto ? t('Автовыбор · URLTest', 'Automatic · URLTest') :
					t('Ручной выбор', 'Manual selection')), el('strong', '', overview.active), ' ', latency(overview.delay)));
			if (this.writable)
				bar.append(el('div', 'ps-actions',
					overview?.active && !overview.auto ? this.autoButton(overview.section) : null, this.probeButton()));
			box.append(bar, ...groups.map(group => this.serverList(group)));
		} else {
			box.append(el('p', '', t('В URLTest пока нет серверов. Проверьте подписки.', 'No URLTest servers yet. Check subscriptions.')));
		}
		if (this.writable && !subscriptions.length)
			box.append(this.addButton());
		return box;
	},

	addButton() {
		return button(t('Добавить подписку', 'Add subscription'), () => this.edit(), 'cbi-button-add');
	},

	probeButton() {
		return button(t('Проверить доступность', 'Check availability'), () => this.execute('probe', {}));
	},

	card(item) {
		const status = item.status || {};
		const badge = !item.has_url ? t('Нужен URL', 'URL required') :
			!item.enabled ? t('Выключено', 'Disabled') :
			status.ok === false ? t('Ошибка', 'Error') :
			status.ok ? t('Включено', 'Enabled') : t('Ожидает обновления', 'Pending update');
		const active = item.enabled && item.has_url;
		const label = active && status.ok === false ? 'ps-error' : active && status.ok ? 'ps-online' : '';
		const count = status.total == null ? '—' : (status.alive ?? '—') + ' / ' + status.total;
		const group = this.data.groups?.find(g => g.subscription === item.id);
		const card = el('section', 'cbi-section ps-card',
			el('div', 'ps-line', el('h3', '', item.prefix), el('strong', label, badge)),
			el('small', '', item.id + ' · Podkop / ' + item.section),
			el('div', 'ps-metrics',
				metric(t('Серверы в URLTest', 'URLTest servers'), group?.servers.length ?? 0),
				metric(t('Доступно уникальных адресов', 'Unique hosts online'), count),
				metric(t('Последняя проверка', 'Last check'), dateTime(status.time)),
				metric(t('Следующая проверка подписки', 'Next fetch'), active ? dateTime(status.next_fetch) : '—')),
			usageDetails(status.usage),
			status.message ? el('p', status.ok === false ? 'ps-error' : '', describe(status.message)) : null);
		if (this.writable) {
			const actions = el('div', 'ps-actions',
				button(t('Настроить', 'Configure'), () => this.edit(item)),
				item.has_url ? button(t('Проверить', 'Preview'), () => this.edit(item, true)) : null,
				active && !this.data.single?.includes(item.section) ? button(t('Обновить', 'Update'), () => this.apply(item.id), 'cbi-button-apply') : null);
			card.append(actions);
		}
		return card;
	},

	subscriptions() {
		const { subscriptions } = this.data;
		const actions = el('div', 'ps-line', this.writable ? this.addButton() : null);
		if (this.writable && subscriptions.some(item => item.enabled && item.has_url && !this.data.single?.includes(item.section)))
			actions.append(button(t('Обновить подписки', 'Update subscriptions'), () => this.apply(), 'cbi-button-apply'));
		return el('div', '', actions, el('div', 'ps-list', ...subscriptions.map(item => this.card(item))));
	},

	routes() {
		const routes = this.data.routes;
		if (!routes?.available)
			return el('p', '', routes?.message || t('Правила для main недоступны.', 'Rules for main are unavailable.'));
		const form = el('form', 'ps-routes');
		const services = el('div', 'ps-services');
		const regions = el('div', 'ps-regions');
		const choices = routes.services.map(item => {
			const check = input('checkbox', item.id, { checked: item.enabled, disabled: !this.writable });
			const label = el('label', 'ps-enable', check, item.label);
			(item.regional ? regions : services).append(label);
			return { item, check };
		});
		const domains = el('textarea');
		domains.rows = 18;
		domains.spellcheck = false;
		domains.placeholder = '// ' + t('Работа', 'Work') + '\nexample.org';
		domains.value = routes.domain_text ?? routes.domains.join('\n');
		domains.readOnly = !this.writable;
		const count = el('small');
		const hint = el('small');
		const selected = () => choices.filter(x => x.check.checked).map(x => x.item);
		const sync = () => {
			const region = selected().find(item => item.regional);
			const inside = region?.id === 'russia_inside';
			for (const { item, check } of choices) {
				const conflict = item.regional ? region : inside && !item.with_russia_inside;
				check.disabled = !this.writable || (!check.checked && !!conflict);
			}
			hint.textContent = inside ? t('Серые сервисы уже входят в Russia Inside.', 'Dimmed services are included in Russia Inside.') : '';
			const tokens = domains.value.split('\n').flatMap(line => line.split('//')[0].split(/[ ,]+/)).filter(Boolean);
			count.textContent = t('Доменов — ', 'Domains — ') + tokens.length;
		};
		sync();
		const title = t('Свои домены', 'Custom domains');
		domains.setAttribute('aria-label', title);
		form.append(el('div', 'ps-list',
			el('section', 'cbi-section ps-panel',
				el('h3', '', t('Через VPN · main', 'Via VPN · main')),
				el('small', '', t('Можно выбрать один регион. Чтобы сменить его, снимите галочку.', 'Choose at most one region. Uncheck it to switch.')),
				regions, el('h4', '', t('Сервисы', 'Services')), hint, services),
			el('section', 'cbi-section ps-panel ps-domains',
				el('div', 'ps-line', el('h3', '', title), count),
				el('small', '', t('Пишите без https://. Всё после // до конца строки — комментарий.',
					'Omit https://. Use // for comments until the end of the line.')),
				domains)));
		form.onsubmit = event => event.preventDefault();
		if (this.writable) {
			const apply = button(t('Применить', 'Apply'), () => {
				const enabled = selected();
				const payload = {
					services: enabled.map(item => item.id),
					domain_text: domains.value,
					revision: routes.revision
				};
				if (enabled.filter(item => item.regional).length > 1)
					return this.notify(t('Выберите один регион.', 'Choose one region.'), true);
				if (payload.services.includes('russia_inside')) {
					const conflicts = enabled.filter(item => !item.with_russia_inside);
					if (conflicts.length)
						return this.notify(t('Уже входят в Russia inside — ', 'Already in Russia inside — ') +
							conflicts.map(item => item.label).join(', '), true);
				}
				if (!window.confirm(t('Применить правила? VPN может кратко отключиться.',
					'Apply routing rules? VPN may briefly disconnect.')))
					return;
				this.run(async () => {
					await request('routes', payload);
					this.notify(t('Применение правил…', 'Applying rules…'));
					const data = await waitForJob();
					if (!data.last_routes?.ok)
						throw new Error(data.last_routes?.message || t('Проверьте журнал.', 'Check history.'));
					this.data = data;
					this.overview();
					this.notify(t('Правила применены', 'Rules applied'));
				});
			}, 'cbi-button-apply');
			apply.disabled = true;
			form.addEventListener('input', () => {
				sync();
				this.dirty = true;
				apply.disabled = false;
			});
			form.append(el('div', 'ps-actions', apply, button(t('Сбросить', 'Reset'), () => this.run(async () => {
				await this.refresh();
				this.notify('');
			}))));
		}
		return form;
	},

	updateSoftware(version) {
		if (this.dirty) {
			this.notify(t('Сначала примените или сбросьте изменения правил.', 'Apply or reset rule changes first.'), true);
			return;
		}
		if (version && !window.confirm([
			t('Обновить Perekop до ', 'Update Perekop to ') + version + '?',
			this.data.software.notes,
			t('Страница перезагрузится. Настройки VPN сохранятся.', 'The page will reload. VPN settings will be kept.')
		].filter(Boolean).join('\n\n')))
			return;
		this.run(async () => {
			this.notify(version ? t('Обновляю Perekop…', 'Updating Perekop…') : t('Проверяю GitHub…', 'Checking GitHub…'));
			await request(version ? 'update' : 'check_update', version ? { version, digest: this.data.software.digest } : {});
			this.data = await waitForJob();
			const info = this.data.software;
			this.overview();
			if (info.error)
				throw new Error(updateError(info.error));
			if (version) {
				if (info.current !== version)
					throw new Error(t('Не удалось подтвердить версию Perekop.', 'Could not verify Perekop version.'));
				window.location.reload();
				return;
			}
			this.notify(info.available ? t('Доступна версия ', 'Available version ') + info.latest :
				t('Новых версий Perekop нет.', 'No new Perekop release.'));
		});
	},

	diagnostics() {
		const { subscriptions, events, overview: o = {}, diagnostics: d = {}, groups = [] } = this.data;
		const state = value => value == null ? '—' : value ? el('span', 'ps-online', t('Работает', 'OK')) :
			el('span', 'ps-error', t('Недоступен', 'Unavailable'));
		const panel = (name, ...rows) => el('section', 'cbi-section ps-panel', el('h3', '', name), ...rows);
		const uptime = d.uptime == null ? '—' : Math.floor(d.uptime / 86400) + t(' д ', ' d ') +
			Math.floor(d.uptime / 3600 % 24) + t(' ч ', ' h ') + Math.floor(d.uptime / 60 % 60) + t(' мин', ' min');
		const box = el('div', '',
			el('div', 'ps-line', el('span', '', o.checked_at ? t('Проверка DNS и HTTPS · ', 'DNS and HTTPS checked · ') + dateTime(o.checked_at) :
				t('Запустите проверку DNS и HTTPS', 'Run DNS and HTTPS checks')), this.writable ? this.probeButton() : null),
			el('div', 'ps-list ps-diagnostics',
				panel(t('Соединение', 'Connection'),
					metric('Podkop', state(o.running)), metric('DNS', state(o.dns)),
					metric(t('Режим DNS', 'DNS mode'), d.dns_mode),
					metric(t('Автообновление · cron', 'Update scheduler · cron'), state(d.cron))),
				panel(t('Роутер', 'Router'),
					metric('OpenWrt', d.openwrt), metric('Podkop', d.podkop), metric(t('Движок', 'Engine'), d.engine),
					metric(t('Время работы', 'Uptime'), uptime),
					metric(t('Доступно ОЗУ', 'Available RAM'), d.memory_total ? bytes(d.memory_available) + ' / ' + bytes(d.memory_total) : '—')),
				panel(t('Маршрутизация', 'Routing'),
					metric(t('Режим', 'Mode'), d.proxy_mode), metric(t('Правила DNS', 'DNS rules'), d.dns_rules),
					metric(t('Правила маршрутов', 'Route rules'), d.route_rules), metric(t('Наборы правил', 'Rule sets'), d.rule_sets)),
				panel(t('Серверы с ответом', 'Responding servers'),
					...groups.map(g => metric((g.prefix || t('Другие', 'Other')) + (this.data.sections.length > 1 ? ' · ' + g.section : ''),
						g.servers.filter(n => n.delay > 0).length + ' / ' + g.servers.length)),
					o.interval ? metric(t('Интервал URLTest', 'URLTest interval'), o.interval) : null,
					o.tolerance != null ? metric(t('Порог переключения', 'Switch threshold'), o.tolerance + t(' мс', ' ms')) : null)));
		const info = this.data.software;
		if (info)
			box.prepend(el('div', 'ps-line',
				el('div', '', el('strong', '', 'Perekop ' + info.current),
					info.error ? el('small', 'ps-error', updateError(info.error)) :
						el('small', '', t('Проверка обновлений · ', 'Update check · ') + dateTime(info.checked))),
				this.writable ? button(t('Проверить обновления', 'Check for updates'), () => this.updateSoftware()) : null));
		const settings = el('details', 'ps-tools', el('summary', '', t('Настройки и восстановление', 'Settings and recovery')),
			el('p', '', t('В экспорт входят настройки подписок без URL и идентификаторов устройств.',
				'The export contains subscription settings without URLs or device identifiers.')),
			el('div', 'ps-actions',
				subscriptions.length ? button(t('Экспорт JSON', 'Export JSON'), () => download(subscriptions)) : null,
				this.writable ? button(t('Импорт JSON', 'Import JSON'), () => this.importSettings()) : null,
				this.writable ? button(t('Откатить Podkop', 'Roll back Podkop'), () => this.execute('rollback', {},
					t('Восстановить последнюю резервную копию всей конфигурации Podkop и перезагрузить её?',
						'Restore and reload the last backup of the entire Podkop configuration?')), 'cbi-button-negative') : null));
		const log = el('section', 'cbi-section ps-log', el('h3', '', t('Журнал', 'History')));
		for (const event of events || [])
			log.append(el('div', 'ps-event', el('time', '', dateTime(event.time)), el('b', '', event.id), el('span', '', describe(event.message))));
		if (!events || !events.length)
			log.append(el('p', '', t('Событий пока нет', 'No events yet')));
		box.append(log, settings);
		return box;
	},

	overview() {
		this.editor = false;
		this.dirty = false;
		const logPosition = this.content.querySelector('.ps-log')?.scrollTop;
		const recoveryOpen = this.content.querySelector('.ps-tools')?.open;
		const info = this.data.software;
		const title = el('div', 'ps-actions', el('h2', '', 'Perekop'), info ? el('small', '', info.current) : null);
		const header = el('div', 'ps-line', title);
		if (info?.available && this.writable && !this.data.busy)
			title.append(button(t('Обновить до ', 'Update to ') + info.latest,
				() => this.updateSoftware(info.latest), 'cbi-button-apply'));
		const overview = this.data.overview;
		if (overview)
			header.append(el('span', overview.running ? 'ps-online' : 'ps-error', el('span', 'ps-dot'),
				overview.running ? t('Podkop запущен', 'Podkop running') : t('Podkop недоступен', 'Podkop unavailable')));
		const nav = el('nav', 'ps-nav');
		const pages = {
			servers: t('Серверы', 'Servers'),
			subscriptions: t('Подписки', 'Subscriptions'),
			routes: t('Правила', 'Rules'),
			diagnostics: t('Диагностика', 'Diagnostics')
		};
		for (const [key, title] of Object.entries(pages)) {
			const link = button(title, () => {
				if (key === this.page)
					return;
				if (this.dirty && !window.confirm(t('Отменить изменения правил?', 'Discard unsaved routing changes?')))
					return;
				this.page = key;
				this.notify('');
				this.overview();
			});
			if (key === this.page)
				link.setAttribute('aria-current', 'page');
			nav.append(link);
		}
		const body = this[this.page]();
		this.content.replaceChildren(header, nav, body);
		if (logPosition && body.querySelector('.ps-log'))
			body.querySelector('.ps-log').scrollTop = logPosition;
		if (recoveryOpen && body.querySelector('.ps-tools'))
			body.querySelector('.ps-tools').open = true;
		if (this.data.busy) {
			this.content.insertBefore(el('p', 'spinning', t('Выполняется операция…', 'Operation in progress…')), body);
			body.inert = true;
		}
	},

	edit(item, previewNow = false) {
		this.editor = true;
		this.notify('');
		const presets = this.data.presets;
		const current = item || presets.blanc;
		const single = section => this.data.single?.includes(section);
		const sections = Object.fromEntries(this.data.sections.map(section =>
			[section, single(section) ? section + ' · Connection URL → URLTest' : section]));
		const fields = {
			preset: select({ blanc: 'BlancVPN', sirius: 'SiriusVPN', generic: t('Свой провайдер', 'Custom') }, current.preset || 'blanc'),
			id: input('text', current.id, { required: true, pattern: '[a-z][a-z0-9_]{0,31}', readOnly: !!item }),
			prefix: input('text', current.prefix, { required: true }),
			section: select(sections, current.section in sections ? current.section : this.data.sections[0]),
			url: input('password', '', { autocomplete: 'new-password', required: !item?.has_url,
				placeholder: item?.has_url ? t('Сохранён. Вставьте новый для замены', 'Saved. Paste a new URL to replace') : 'https://…' }),
			enabled: input('checkbox', '', { checked: current.enabled !== false }),
			interval_minutes: input('number', '', { required: true, min: 0, max: 10080 }),
			min_kept: input('number', '', { required: true, min: 1, max: 500 }),
			name_must_contain: input('text', '')
		};
		const lists = {
			keep_cities: t('Города (пусто — все)', 'Cities (blank for all)'),
			name_drop: t('Исключить по имени', 'Exclude by name'),
			transports: t('Транспорты', 'Transports'),
			tcp_security: t('Защита TCP', 'TCP security'),
			xhttp_security: t('Защита XHTTP', 'XHTTP security'),
			fetch_servers: t('Предпочтительные адреса для загрузки', 'Preferred fetch servers')
		};
		for (const key of Object.keys(lists))
			fields[key] = input('text', '');

		const excluded = new Set();
		const result = el('div');
		const stale = el('p', 'ps-warning');
		const changed = () => {
			if (result.childElementCount)
				stale.textContent = t('Настройки изменились. Повторите проверку.', 'Settings changed. Preview again.');
		};
		const fill = config => {
			fields.interval_minutes.value = config.interval_minutes || 0;
			fields.min_kept.value = config.min_kept || 1;
			fields.name_must_contain.value = config.name_must_contain || '';
			for (const key of Object.keys(lists))
				fields[key].value = (config[key] || []).join(', ');
			excluded.clear();
			for (const name of config.exclude_names || [])
				excluded.add(name);
			if (!item) {
				const preset = fields.preset.value;
				const prefix = config.prefix || (preset === 'generic' ? 'VPN' : preset);
				let n = 1;
				do {
					fields.id.value = n === 1 ? preset : preset + '_' + n;
					fields.prefix.value = n === 1 ? prefix : n + ' ' + prefix;
					n++;
				} while (n <= 100 && this.data.subscriptions.some(sub => sub.id === fields.id.value ||
					fields.prefix.value.startsWith(sub.prefix) || sub.prefix.startsWith(fields.prefix.value)));
			}
		};
		fill(current);
		fields.preset.onchange = () => {
			fill(presets[fields.preset.value]);
			result.replaceChildren();
			stale.textContent = '';
		};

		const form = el('form', 'cbi-section ps-editor');
		form.onsubmit = event => event.preventDefault();
		form.addEventListener('input', changed);
		const read = () => {
			const config = {};
			for (const [key, control] of Object.entries(fields)) {
				if (key in lists)
					config[key] = splitList(control.value);
				else if (control.type === 'checkbox')
					config[key] = control.checked;
				else if (control.type === 'number')
					config[key] = control.valueAsNumber;
				else
					config[key] = control.value.trim();
			}
			config.exclude_names = Array.from(excluded);
			return config;
		};
		const submit = preview => {
			if (!form.reportValidity())
				return;
			const config = read();
			if (!config.section)
				return this.notify(t('В Podkop выберите Proxy → Connection URL или URLTest', 'Choose Proxy → Connection URL or URLTest in Podkop'), true);
			if (!item && this.data.subscriptions.some(sub => sub.id === config.id))
				return this.notify(t('Такой ID уже существует', 'ID already exists'), true);
			if (config.interval_minutes > 0 && config.interval_minutes < 5)
				return this.notify(t('Интервал — 0 или от 5 минут', 'Use 0 or at least 5 minutes'), true);
			this.run(async () => {
				if (!preview) {
					if (item && (item.section !== config.section || item.prefix !== config.prefix) &&
						!window.confirm(t('Старые серверы останутся в прежней секции с прежним префиксом. Продолжить?',
							'Existing entries will keep their old section and prefix. Continue?')))
						return;
					const convert = single(config.section) && config.enabled;
					if (convert && !window.confirm(t(
						'Переключить ' + config.section + ' на URLTest и применить подписку? Старое подключение сохранится в резервной копии. VPN может кратко отключиться.',
						'Switch ' + config.section + ' to URLTest and apply the subscription? The old connection will be backed up. VPN may briefly disconnect.')))
						return;
					await request('save', config);
					this.page = 'subscriptions';
					fields.url.value = '';
					if (convert) {
						await request('apply', { id: config.id, convert: true });
						await this.refresh();
						this.notify(t('Применение запущено. Результат появится в журнале.', 'Applying subscription. See history for the result.'));
						return;
					}
					await this.refresh();
					this.notify(t('Настройки сохранены. Нажмите «Обновить», чтобы применить их сейчас.', 'Settings saved. Click Update to apply now.'));
					return;
				}
				await request('preview', config);
				this.notify(t('Загрузка подписки…', 'Fetching subscription…'));
				this.data = await waitForJob();
				const response = this.data.previews?.[config.id] ||
					this.data.subscriptions.find(sub => sub.id === config.id)?.preview;
				if (!response || typeof response.ok !== 'boolean')
					throw new Error(t('Нет результата проверки. Проверьте журнал.', 'Missing preview. Check the log.'));
				result.replaceChildren(showServers(response, excluded, changed));
				stale.textContent = '';
				this.notify(response.ok ? '' : response.message, !response.ok);
				result.scrollIntoView({ block: 'nearest' });
			});
		};
		const cancel = () => {
			this.notify('');
			this.overview();
		};
		const filters = el('details', '', el('summary', '', t('Фильтры и расписание', 'Filters and schedule')),
			el('p', '', t('Разделяйте значения запятыми.', 'Separate values with commas.')),
			el('div', 'ps-fields',
				field(t('Интервал, мин (0 — авто)', 'Interval, min (0 = auto)'), fields.interval_minutes),
				field(t('Минимум серверов', 'Minimum servers'), fields.min_kept),
				field(t('Имя содержит', 'Name contains'), fields.name_must_contain),
				...Object.entries(lists).map(([key, label]) => field(label, fields[key]))));
		const save = button('', () => submit(false), 'cbi-button-apply');
		const updateLabel = () => {
			save.textContent = single(fields.section.value) && fields.enabled.checked
				? t('Применить', 'Apply') : t('Сохранить', 'Save');
		};
		fields.section.onchange = fields.enabled.onchange = updateLabel;
		updateLabel();
		const actions = el('div', 'ps-actions',
			button(t('Проверить подписку', 'Preview subscription'), () => submit(true)),
			save,
			button(t('Отмена', 'Cancel'), cancel));
		if (item)
			actions.append(button(t('Удалить', 'Delete'), () => this.execute('remove', { id: item.id },
				t('Удалить подписку и её URL? Серверы останутся в Podkop.', 'Delete subscription and its URL? Servers will remain in Podkop.')), 'cbi-button-negative'));
		form.append(el('div', 'ps-fields',
			field(t('Провайдер', 'Provider'), fields.preset),
			field(t('Секция Podkop', 'Podkop section'), fields.section),
			field(t('Префикс серверов', 'Server prefix'), fields.prefix),
			field('ID', fields.id)),
			field(t('URL подписки', 'Subscription URL'), fields.url),
			el('label', 'ps-enable', fields.enabled, t('Автообновление', 'Automatic updates')),
			filters, actions, stale, result);
		this.content.replaceChildren(el('h2', '', item ? item.prefix : t('Новая подписка', 'New subscription')), form);
		if (previewNow)
			submit(true);
	}
});
