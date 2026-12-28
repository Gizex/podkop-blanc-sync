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
for (const method of ['status', 'select', 'preview', 'save', 'remove', 'apply', 'probe', 'rollback', 'import_config'])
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
	return el('div', 'ps-metric', el('small', '', label), el('strong', '', value));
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
	const rows = el('div', 'ps-nodes');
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
		rows.append(el('label', 'ps-node', check,
			el('span', '', name, el('small', '', allowed ? detail : describe(server.reason) || t('Фильтр', 'Filtered'))),
			el('span', '', server.delay > 0 ? server.delay + t(' мс', ' ms') : '—')));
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
		this.overview();
		poll.add(async () => {
			if (!this.root.isConnected || this.loading || this.editor)
				return;
			try {
				const data = await request('status');
				if (!this.loading && !this.editor && JSON.stringify(data) !== JSON.stringify(this.data)) {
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
		this.notify(t('Запрос к роутеру…', 'Contacting router…'));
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
		const summary = t('Серверы', 'Servers') + ' · ' + group.servers.length;
		const list = el('details', 'ps-group', el('summary', '', summary,
			current ? el('small', 'ps-online', (group.auto ? t('Авто', 'Auto') : t('Выбран', 'Selected')) + ' · ' + current.name) : null));
		list.dataset.group = JSON.stringify([group.section, group.prefix]);
		list.open = this.openGroups?.has(list.dataset.group) || false;
		const choose = (tag, key) => this.execute('select', {section: group.section, tag, key});
		for (const node of group.servers) {
			const delay = node.delay > 0 ? node.delay + t(' мс', ' ms') : '—';
			const name = el('span', node.active ? 'ps-online' : '', node.name);
			const control = this.writable && node.tag && (!node.active || group.auto)
				? button(t('Выбрать', 'Select'), () => choose(node.tag, node.key))
				: node.active ? '✓' : null;
			list.append(el('div', 'ps-line', name, el('span', '', delay, ' ', control)));
		}
		if (current && !group.auto && this.writable)
			list.append(button(t('Вернуть автовыбор', 'Return to auto'), () => choose(group.section + '-urltest-out')));
		return list;
	},

	card(item, group) {
		const status = item.status || {};
		const badge = !item.has_url ? t('Нужен URL', 'URL required') :
			!item.enabled ? t('Выключено', 'Disabled') :
			status.ok === false ? t('Ошибка', 'Error') :
			status.ok ? t('Включено', 'Enabled') : t('Ожидает обновления', 'Pending update');
		const active = item.enabled && item.has_url;
		const label = active && status.ok === false ? 'ps-error' : active && status.ok ? 'ps-online' : '';
		const count = status.total == null ? '—' : (status.alive ?? '—') + ' / ' + status.total;
		const card = el('section', 'cbi-section ps-card',
			el('div', 'ps-line', el('h3', '', item.prefix), el('strong', label, badge)),
			el('small', '', item.id + ' · Podkop / ' + item.section),
			el('div', 'ps-metrics',
				metric(t('Доступно адресов', 'Hosts online'), count),
				metric(t('Последняя проверка', 'Last check'), dateTime(status.time)),
				metric(t('Следующая проверка подписки', 'Next fetch'), active ? dateTime(status.next_fetch) : '—')),
			usageDetails(status.usage),
			status.message ? el('p', status.ok === false ? 'ps-error' : '', describe(status.message)) : null);
		if (group)
			card.append(this.serverList(group));
		if (this.writable) {
			const actions = el('div', 'ps-actions',
				button(t('Настроить', 'Configure'), () => this.edit(item)),
				item.has_url ? button(t('Проверить подписку', 'Preview subscription'), () => this.edit(item, true)) : null,
				active && !this.data.single?.includes(item.section) ? button(t('Обновить', 'Update'), () => this.apply(item.id), 'cbi-button-apply') : null);
			card.append(actions);
		}
		return card;
	},

	overview() {
		this.editor = false;
		const { subscriptions, events, busy, groups = [] } = this.data;
		this.openGroups = new Set(Array.from(this.content.querySelectorAll('.ps-group[open]'), node => node.dataset.group));
		const add = button(t('Добавить подписку', 'Add subscription'), () => this.edit(), 'cbi-button-add');
		const title = el('div', 'ps-line', el('h2', '', t('Серверы и подписки Podkop', 'Podkop servers and subscriptions')),
			this.writable ? add : null);
		const body = el('div', 'ps-list', ...subscriptions.map(item =>
			this.card(item, groups.find(group => group.subscription === item.id))));
		for (const group of groups.filter(group => !group.subscription))
			body.append(el('section', 'cbi-section ps-card',
				el('div', 'ps-line', el('h3', '', group.prefix || t('Другие серверы', 'Other servers')),
					el('strong', '', t('Вручную', 'Manual'))),
				el('small', '', 'Podkop / ' + group.section), this.serverList(group)));
		if (!body.childElementCount)
			body.append(el('p', '', t('Добавьте ссылку на подписку VLESS.', 'Add a VLESS subscription URL.')));
		const tools = el('div', 'ps-actions');
		if (this.writable && subscriptions.some(item => item.enabled && item.has_url))
			tools.append(button(t('Проверить адреса подписок', 'Check subscription hosts'), () => this.execute('probe', {})),
				button(t('Обновить подписки', 'Update subscriptions'), () => this.apply(), 'cbi-button-apply'));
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
		this.content.replaceChildren(title, body, tools, log, settings);
		if (busy) {
			this.content.insertBefore(el('p', 'spinning', t('Выполняется операция…', 'Operation in progress…')), body);
			for (const control of this.content.querySelectorAll('button'))
				control.disabled = true;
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
				const end = Date.now() + 120000;
				do {
					await new Promise(resolve => setTimeout(resolve, 1500));
					this.data = await request('status');
					if (this.data.busy)
						continue;
					const response = this.data.previews?.[config.id] ||
						this.data.subscriptions.find(sub => sub.id === config.id)?.preview;
					if (!response || typeof response.ok !== 'boolean')
						throw new Error(t('Нет результата проверки. Проверьте журнал.', 'Missing preview. Check the log.'));
					result.replaceChildren(showServers(response, excluded, changed));
					stale.textContent = '';
					this.notify(response.ok ? '' : response.message, !response.ok);
					result.scrollIntoView({ block: 'nearest' });
					return;
				} while (Date.now() < end);
				throw new Error(t('Проверка затянулась. Проверьте журнал.', 'Preview timed out. Check history.'));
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
