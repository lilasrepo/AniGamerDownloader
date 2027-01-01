// AniGamerDownloader Dashboard — single-page app (framework-free vanilla ES module).
// Merges the settings logic (old aniGamerPlus.js) + task polling (old monitor.js)
// + top-tab switching. Five tabs: 儀表板 / 片單 / 探索 / 資料庫 / 設定 (使用說明 is a
// dialog off the top bar). The task poll is gated on the Dashboard tab being
// active AND the document being visible.

import { initExplore, openExplore, noteSnListChanged } from './explore.js';
import { MODES, parseSnList, editEntry, removeEntry, addEntry, snFromInput } from './snlist.js';

// id_list comes from settings_id_list.js (classic <script> loaded before this module).
const id_list = window.id_list;

let dataArrays; // user config json

// ---- helpers ----------------------------------------------------------------

const byId = (id) => document.getElementById(id);

// Write text only when it changed. Several of these elements sit in live
// regions and are refreshed every poll; re-writing the same string would
// replace the text node and could make a screen reader repeat it each second.
function setText(el, text) {
	if (el && el.textContent !== text) el.textContent = text;
}

// Save outcomes used to open a modal that needed a click to dismiss; they are
// non-blocking toasts now (a failure stays until closed).
function showUploadStatus(ok) {
	if (ok) showToast('配置已成功提交。');
	else showToast('配置提交失敗。', 'error');
}

// Transient notice under the top bar. Used instead of alert() for outcomes the
// user does not need to acknowledge — an alert costs a second click for
// information that is already visible in the UI a moment later. Errors are the
// exception: they stay until closed, since they exist nowhere else on screen.
let toastTimer = null;
function hideToast() {
	clearTimeout(toastTimer);
	const el = byId('toast');
	if (el) el.className = 'toast';
}
function showToast(message, kind) {
	const el = byId('toast');
	if (!el) return;
	const isError = kind === 'error';
	byId('toast_msg').textContent = message;
	byId('toast_close').hidden = !isError;
	el.className = 'toast is-shown' + (kind ? ' is-' + kind : '');
	clearTimeout(toastTimer);
	if (!isError) toastTimer = setTimeout(hideToast, 3500);
}

// Disable a button for the duration of an async action (no double submit).
async function withBusy(btn, fn) {
	if (btn) btn.disabled = true;
	try {
		return await fn();
	} finally {
		if (btn) btn.disabled = false;
	}
}

// ============================================================================
// SETTINGS (from aniGamerPlus.js — behaviour preserved exactly)
// ============================================================================

// ---- config load / render ---------------------------------------------------

async function loadConfig() {
	const resp = await fetch('data/config.json');
	dataArrays = await resp.json();
	renderJson();
}

function renderJson() {
	for (const id of id_list) {
		const el = byId(id);
		switch (el.type) {
			case 'text':
			case 'number':
			case 'password':
				el.value = dataArrays[id];
				break;
			case 'checkbox':
				el.checked = dataArrays[id];
				break;
			case 'select-one':
				el.value = dataArrays[id];
				break;
		}
	}
	document.documentElement.dataset.theme = dataArrays.theme;
	renderGroupSummaries();
	updateSettingsDirty();
}

function fieldValue(el) {
	if (el.type === 'checkbox') return el.checked;
	return el.type === 'number' ? Number(el.value) : el.value;
}

// Unsaved edits = the form differs from what the server last reported.
function updateSettingsDirty() {
	if (!dataArrays) return;
	const n = id_list.filter((id) => String(fieldValue(byId(id))) !== String(dataArrays[id])).length;
	setText(byId('settings_dirty'), n ? n + ' 項變更尚未儲存' : '');
	byId('settings_dot').hidden = n === 0;
	byId('min_res_note').hidden = byId('lock_resolution').checked || byId('min_resolution').value === '0';
}

// One-line recaps shown on the COLLAPSED settings groups, so a closed group
// still tells you what it currently holds. Derived purely from dataArrays —
// nothing here is displayed that the config does not actually say.
function renderGroupSummaries() {
	const set = (id, text) => { const el = byId(id); if (el) el.textContent = text; };

	// _dir_missing: the stored dir is not reachable right now (drive offline, or
	// not created yet) and downloads fall back to data/ until it is.
	const missing = dataArrays._dir_missing || {};
	const dirText = (key, fallback) => (dataArrays[key] || fallback)
		+ (missing[key] ? '（目前找不到，暫存到 ' + fallback + '）' : '');
	set('sum_paths', dirText('bangumi_dir', 'data/bangumi') + '　・　暫存 ' + dirText('temp_dir', 'data/temp'));

	const nameBits = [];
	if (dataArrays.add_bangumi_name_to_video_filename) nameBits.push('含番劇名');
	if (dataArrays.add_resolution_to_video_filename) nameBits.push('含解析度');
	if (dataArrays.customized_video_filename_prefix) nameBits.push('前綴 ' + dataArrays.customized_video_filename_prefix);
	if (dataArrays.customized_video_filename_suffix) nameBits.push('後綴 ' + dataArrays.customized_video_filename_suffix);
	set('sum_filename', nameBits.length ? nameBits.join(' ・ ') : '僅集數，無附加');

	const sysBits = [];
	sysBits.push(dataArrays.save_logs ? '保留 ' + dataArrays.quantity_of_logs + ' 份日誌' : '不記錄日誌');
	sysBits.push(dataArrays.check_latest_version ? '啟動時檢查更新' : '不檢查更新');
	set('sum_system', sysBits.join(' ・ '));

	// the summaries are ellipsised on one line: the full text on hover
	for (const id of ['sum_paths', 'sum_filename', 'sum_system']) {
		const el = byId(id);
		if (el) el.title = el.textContent;
	}
}

async function reloadSetting() {
	await loadConfig();
}

// ---- config save ------------------------------------------------------------

// Native constraint validation (min / max / step / required on the inputs).
// Without it an emptied number field saved as 0. Reports the first bad field.
function settingsValid() {
	for (const id of id_list) {
		const el = byId(id);
		if (el && el.willValidate && !el.checkValidity()) {
			const group = el.closest('details');
			if (group) group.open = true;   // the field may sit in a collapsed group
			el.reportValidity();
			return false;
		}
	}
	return true;
}

function readSettings() {
	if (!settingsValid()) return;
	return withBusy(byId('saveBtn'), uploadSettings);
}

async function uploadSettings() {
	const form = Object.assign({}, dataArrays);
	for (const id of id_list) form[id] = fieldValue(byId(id));

	try {
		const resp = await fetch('/uploadConfig', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json; charset=utf-8' },
			body: JSON.stringify(form),
		});
		if (!resp.ok) throw new Error('upload failed');
		showUploadStatus(true);
		await reloadSetting();
	} catch (e) {
		showUploadStatus(false);
	}
}

// ---- UA ---------------------------------------------------------------------

function getUA() {
	byId('ua').value = navigator.userAgent;
	updateSettingsDirty();
	showToast('已取得當前瀏覽器 UA，記得按儲存。');
}

// ---- manual task ------------------------------------------------------------

// Inline error on the link field: aria-invalid + a described-by message, and
// focus goes back to the field so the message is read with it.
function setManualLinkError(message) {
	const input = byId('manual_link');
	const err = byId('manual_link_error');
	err.textContent = message || '';
	err.hidden = !message;
	if (message) {
		input.setAttribute('aria-invalid', 'true');
		input.focus();
	} else {
		input.removeAttribute('aria-invalid');
	}
}

async function readManualConfig() {
	const link = byId('manual_link').value.trim();
	if (!link) {
		setManualLinkError('請輸入影片連結或 sn。');
		return;
	}

	const sn = snFromInput(link);
	if (sn === null) {
		setManualLinkError('看不出 sn：請貼上播放頁網址，或直接填 sn 數字。');
		return;
	}
	setManualLinkError('');

	// Staged, not started — same as every other download path now.
	await doEnqueue([{
		kind: 'manual',
		sn,
		title: '單次任務 sn ' + sn + '（' + byId('manual_mode').value + '）',
		options: {
			mode: byId('manual_mode').value,
			resolution: byId('manual_resolution').value,
			classify: byId('manual_classify').checked,
		},
	}]);
}

// ---- sn_list ----------------------------------------------------------------

function postSnList() {
	return withBusy(byId('snListSubmit'), uploadSnList);
}

async function uploadSnList() {
	try {
		const resp = await fetch('/sn_list', {
			method: 'POST',
			headers: { 'Content-Type': 'text/plain; charset=utf-8' },
			body: byId('sn_list').value,
		});
		if (!resp.ok) throw new Error('sn_list failed');
		const result = await resp.json();
		showToast('追番清單已儲存。');
		await showSnList();
		renderSnListWarnings(result.warnings);
		noteSnListChanged();   // 探索's 已追番 marks follow the saved list
	} catch (e) {
		showUploadStatus(false);
	}
}

// The list is saved as typed; these are the lines the parser will skip or read
// differently (typo'd mode, a URL instead of an sn, a duplicate). Empty = hide.
function renderSnListWarnings(warnings) {
	const box = byId('sn_list_warnings');
	if (!box) return;
	warnings = Array.isArray(warnings) ? warnings : [];
	box.hidden = warnings.length === 0;
	box.textContent = warnings.length === 0 ? '' :
		'已儲存，但有 ' + warnings.length + ' 行不會照字面生效：\n'
		+ warnings.map((w) => '第 ' + w.line + ' 行　' + w.text + '\n　→ ' + w.problem).join('\n');
}

// The text last loaded into the editor: if the textarea differs, it holds
// unsaved edits (探索's 加入追番 refuses to run then — see explore.js).
let snListLoaded = '';

async function showSnList() {
	const resp = await fetch('data/sn_list');
	byId('sn_list').value = await resp.text();
	snListLoaded = byId('sn_list').value;   // read back: a textarea normalises line endings
	renderSnTable();
}

function snListDirty() {
	return byId('sn_list').value !== snListLoaded;
}

// ---- sn_list table (a view over the textarea; rules in snlist.js) -----------

function setSnText(text) {
	byId('sn_list').value = text;
	renderSnTable();
}

function updateSnDirty() {
	const dirty = snListDirty();
	setText(byId('sn_dirty'), dirty ? '有修改尚未儲存' : '');
	byId('snListRevert').disabled = !dirty;
}

function renderSnTable() {
	updateSnDirty();
	const box = byId('sn_table');
	const text = byId('sn_list').value;
	const rows = parseSnList(text).map((l, index) => Object.assign(l, { index })).filter((l) => l.entry);
	if (!rows.length) {
		box.textContent = '清單是空的。在下方貼上連結新增，或到「探索」加入追番。';
		return;
	}
	const withCategory = rows.some((r) => r.category);
	const columns = ['番名', 'sn', '下載模式', '自訂資料夾名'].concat(withCategory ? ['分類'] : [], ['操作']);
	const table = document.createElement('table');
	table.className = 'inv-table sn-table';
	const head = table.createTHead().insertRow();
	columns.forEach((label) => {
		const th = document.createElement('th');
		th.scope = 'col';
		th.textContent = label;
		head.appendChild(th);
	});
	const body = table.createTBody();
	rows.forEach((r) => {
		const tr = body.insertRow();
		const name = r.comment || r.rename || 'sn ' + r.sn;
		const cell = (label, child) => {
			const td = tr.insertCell();
			td.dataset.label = label;
			td.append(child);
			return td;
		};
		const th = document.createElement('th');
		th.scope = 'row';
		th.textContent = name;
		tr.appendChild(th);
		cell('sn', String(r.sn)).className = 'inv-size';

		const mode = document.createElement('select');
		mode.setAttribute('aria-label', name + ' 的下載模式');
		const fallback = dataArrays ? '預設（' + dataArrays.default_download_mode + '）' : '預設';
		[['', fallback], ['all', '全部集數'], ['latest', '最後一集'], ['largest-sn', '最近上傳']].forEach(([v, t]) => {
			mode.add(new Option(t, v));
		});
		mode.value = MODES.includes(r.mode) ? r.mode : '';
		// only this line changes, so the row stays where it is: no re-render
		mode.addEventListener('change', () => {
			byId('sn_list').value = editEntry(byId('sn_list').value, r.index, { mode: mode.value });
			updateSnDirty();
		});
		cell('下載模式', mode);

		const rename = document.createElement('input');
		rename.type = 'text';
		rename.value = r.rename;
		rename.placeholder = '沿用原名';
		rename.setAttribute('aria-label', name + ' 的自訂資料夾名');
		rename.addEventListener('change', () => {
			setSnText(editEntry(byId('sn_list').value, r.index, { rename: rename.value }));
		});
		cell('自訂資料夾名', rename);
		if (withCategory) cell('分類', r.category || '—');
		const act = cell('操作', makeBtn('移除', 'btn-danger btn-sm', () => {
			setSnText(removeEntry(byId('sn_list').value, r.index));
		}));
		act.className = 'inv-row-actions';
		delete act.dataset.label;
	});
	box.replaceChildren(table);
}

function addSnRow() {
	const link = byId('sn_add_link');
	const sn = snFromInput(link.value);
	if (sn === null) {
		showToast('看不出 sn：請貼上播放頁網址，或直接填 sn 數字。', 'error');
		link.focus();
		return;
	}
	const text = addEntry(byId('sn_list').value, { sn, mode: '', comment: byId('sn_add_name').value.replace(/#/g, ' ') });
	if (text === null) {
		showToast('sn ' + sn + ' 已經在清單裡了。');
		return;
	}
	setSnText(text);
	link.value = '';
	byId('sn_add_name').value = '';
	link.focus();
}

function setSnView(view) {
	const table = view === 'table';
	byId('sn_table_view').hidden = !table;
	byId('sn_list').hidden = table;
	byId('sn_legend').hidden = table;
	if (table) renderSnTable();
	document.querySelectorAll('[data-sn-view]').forEach((b) => {
		b.setAttribute('aria-pressed', b.dataset.snView === view ? 'true' : 'false');
	});
}

// ---- cookie -----------------------------------------------------------------
// Cookie editor mirrors the sn_list pattern: GET /data/cookie loads the current
// (masked) value, POST /cookie writes the raw header text. The matching UA field
// is the same config `ua` key — loaded from dataArrays and saved via the existing
// /uploadConfig path so cookie + UA stay consistent without a new endpoint.

async function showCookie() {
	const resp = await fetch('data/cookie');
	const data = await resp.json();
	byId('cookie_masked').value = data.masked || '（尚未設定）';
	byId('cookie_text').value = '';
	const sum = byId('sum_cookie');
	if (sum) sum.textContent = data.masked ? '已設定 cookie' : '尚未設定 cookie';
}

function postCookie() {
	return withBusy(byId('cookieSubmit'), uploadCookie);
}

async function uploadCookie() {
	const cookie = byId('cookie_text').value.trim();
	const ua = byId('ua').value;
	const uaChanged = !!dataArrays && ua !== dataArrays.ua;
	if (!cookie && !uaChanged) {
		showToast('沒有變更：請先貼上新的 cookie，或修改 UA。');
		return;
	}
	try {
		if (cookie) await sendCookie('/cookie', cookie);
		if (uaChanged) {
			// Only the UA changes: other unsaved edits on this page are neither
			// saved nor thrown away. UA and cookie must come from the same browser.
			await postJson('/uploadConfig', Object.assign({}, dataArrays, { ua }));
			dataArrays.ua = ua;
			updateSettingsDirty();
		}
		showToast('已儲存' + (cookie ? ' cookie' : '') + (cookie && uaChanged ? ' 與' : '') + (uaChanged ? ' UA' : '')
			+ (cookie ? '。' : '，cookie 維持不變。'));
		await showCookie();
		await refreshAccountState();
	} catch (e) {
		showToast('儲存失敗：' + e.message, 'error');
	}
}

async function sendCookie(url, body) {
	const resp = await fetch(url, {
		method: 'POST',
		headers: { 'Content-Type': 'text/plain; charset=utf-8' },
		body,
	});
	if (!resp.ok) throw new Error('HTTP ' + resp.status);
}

async function clearCookie() {
	if (!confirm('確定清除 cookie？之後會以遊客身分下載，只有低畫質。')) return;
	try {
		await sendCookie('/cookie?clear=1', '');
		showToast('已清除 cookie。');
		await showCookie();
		await refreshAccountState();
	} catch (e) {
		showToast('清除失敗：' + e.message, 'error');
	}
}

// ============================================================================
// MONITOR (from monitor.js — polling, card add/update/remove, progress bars).
// Polling is gated on BOTH the Monitor tab being active AND the document visible.
// ============================================================================

const POLL_URL = 'data/tasks_progress_json';
const LOG_URL = 'data/log_tail?lines=100';
const POLL_INTERVAL = 1000;
const POLL_TIMEOUT = 8000;   // ms; a poll taking longer counts as a failed poll
let lastLogText = '';      // last rendered log text; skip DOM churn when unchanged

let monitorActive = false; // true only while the Monitor tab is the active tab
let timer = null;          // setTimeout handle for the next poll
let controller = null;     // AbortController for the in-flight fetch
let inFlight = false;      // guards against overlapping requests
let pollFailures = 0;      // consecutive failed polls; 3 in a row raises the banner
const POLL_FAILURES_BEFORE_BANNER = 3;

// Persistent notice while the dashboard cannot reach the program. Empty text hides it.
function setConnBanner(text) {
	const el = byId('conn_banner');
	if (!el) return;
	el.textContent = text || '';
	el.hidden = !text;
}

// Polling is allowed only when the monitor tab is active and the page is visible.
function canPoll() {
	return monitorActive && !document.hidden;
}

// Build a task card. `waiting` cards are scheduled-but-not-started: same row,
// no progress bar (there is no progress to show yet).
function createCard(sn, info, waiting) {
	const card = document.createElement('li');
	card.className = 'task-card' + (waiting ? ' is-waiting' : '');
	card.id = 'task' + sn;
	card.dataset.mode = waiting ? 'waiting' : 'active';

	const header = document.createElement('div');
	header.className = 'task-card-header';
	header.id = 'header' + sn;
	header.textContent = waiting ? waitingTitle(sn, info) : info.filename;
	const top = document.createElement('div');
	top.className = 'task-card-top';
	const cancel = makeBtn('取消', 'btn-danger btn-sm', () => cancelTask(sn, waiting));
	cancel.id = 'cancel' + sn;
	cancel.setAttribute('aria-describedby', header.id);
	top.append(header, cancel);

	const body = document.createElement('div');
	body.className = 'task-card-body';

	const status = document.createElement('div');
	status.className = 'task-status';
	status.id = 'status' + sn;
	status.textContent = waiting ? waitingStatus(info) : info.status;

	body.appendChild(status);

	if (!waiting) {
		// native <progress>: exposes the value to assistive technology. Not a
		// live region — it updates every second.
		const bar = document.createElement('progress');
		bar.className = 'progress';
		bar.id = 'bar' + sn;
		bar.max = 100;
		bar.value = 0;
		bar.setAttribute('aria-labelledby', header.id);

		const text = document.createElement('span');
		text.className = 'progress-text';
		text.id = 'ptext' + sn;

		body.appendChild(bar);
		body.appendChild(text);
		setProgress(bar, text, info.rate, info.eta);
	}

	card.appendChild(top);
	card.appendChild(body);
	return card;
}

async function cancelTask(sn, waiting) {
	if (!waiting && !confirm('取消這個下載？已下載的部分會丟棄，之後也不會自動重抓（到「資料庫」按重置可恢復）。')) return;
	try {
		const r = await postJson('/task/cancel', { sn: Number(sn) });
		showToast(r.result === 'stopping' ? '正在取消，等目前的片段結束就會停止。' : '已取消。');
	} catch (e) {
		showToast('取消失敗：' + e.message, 'error');
	}
}

// Pending entries carry {name, episode} rather than a filename.
function waitingTitle(sn, info) {
	const title = info.name ? '《' + info.name + '》' : 'sn=' + sn;
	return title + (info.episode ? ' 第 ' + info.episode + ' 集' : '');
}

function waitingStatus(info) {
	// queue-dispatched items carry their own reason (they may be parsing, not
	// just queued); for the daemon's own scheduled tasks the concurrency cap IS
	// the reason, so name it when we know it
	if (info && info.status) return info.status;
	const limit = dataArrays && dataArrays['multi-thread'];
	return limit ? '等待中（併發上限 ' + limit + '）' : '等待中';
}

// eta = estimated seconds left (server-side, from how fast the percentage moves);
// null/undefined while there is not enough data, and not shown once finished.
function setProgress(bar, text, rate, eta) {
	const pct = Math.min(100, Math.max(0, Math.round(Number(rate) || 0)));
	bar.value = pct;
	const left = (typeof eta === 'number' && eta > 0 && pct < 100) ? ' · 約剩 ' + formatDuration(eta) : '';
	setText(text, pct + '%' + left);
}

function formatDuration(seconds) {
	const s = Math.max(0, Math.round(seconds));
	if (s < 60) return s + ' 秒';
	if (s < 3600) return Math.floor(s / 60) + ' 分 ' + (s % 60) + ' 秒';
	return Math.floor(s / 3600) + ' 小時 ' + Math.floor((s % 3600) / 60) + ' 分';
}

// Poll payload is { active: {sn:{rate,filename,status}}, pending: {sn:{name,episode}} }.
function renderTasks(payload) {
	payload = payload && typeof payload === 'object' ? payload : {};
	renderWorkList(payload.active || {}, payload.pending || {}, payload.cancelling || []);
	if (payload.history_rev !== historyRev) refreshHistory();
	renderQueue(payload.queue || []);
	// the pause state rides on every poll, so an auto-pause shows up within a
	// second instead of only when the operator next switches tabs
	if (payload.batch) setBatchState(payload.batch);
}

// ---- manual download queue ---------------------------------------------------
// Items staged by the operator (資料庫 / 片單) that have NOT started. Distinct
// from `pending`, which the daemon already scheduled and which starts on its own
// as soon as a concurrency slot frees up.

let queueSignature = '';   // skip the DOM rebuild while the queue is unchanged

function renderQueue(items) {
	const section = byId('queue_section');
	if (!section) return;
	items = Array.isArray(items) ? items : [];

	setText(byId('stat_queue'), String(items.length));
	setText(byId('queue_count'), items.length + ' 項');
	section.hidden = items.length === 0;

	// path is part of the signature: re-adding an item keeps its id but can change
	// where it lands, and a stale path on screen would be worse than a rebuild.
	const signature = items.map((i) => i.id + '@' + (i.path || '') + (i.interrupted ? '!' : '')).join('|');
	if (signature === queueSignature) return;
	queueSignature = signature;

	// Several episodes of one series collapse into one line; a 50-episode series
	// used to push everything else off the page.
	const groups = new Map();
	items.forEach((item) => {
		const name = item.title.replace(/\s*第\s*\S+\s*集$/, '');
		if (!groups.has(name)) groups.set(name, []);
		groups.get(name).push(item);
	});
	const list = byId('queue_list');
	list.replaceChildren();
	groups.forEach((members, name) => {
		list.appendChild(members.length > 1 ? makeQueueGroup(name, members) : makeQueueRow(members[0]));
	});
}

const queueOpen = new Set();   // names of the expanded queue groups

function makeQueueGroup(name, members) {
	const ids = members.map((i) => i.id);
	const group = document.createElement('li');
	const head = document.createElement('div');
	head.className = 'queue-row';
	const toggle = document.createElement('button');
	toggle.type = 'button';
	toggle.className = 'inv-series-toggle queue-group-toggle';
	const label = document.createElement('span');
	label.className = 'queue-name';
	label.textContent = name;
	const meta = document.createElement('span');
	meta.className = 'queue-meta';
	meta.textContent = members.length + ' 集';
	toggle.append(label, meta);
	const acts = document.createElement('span');
	acts.className = 'queue-row-actions';
	acts.appendChild(makeBtn('開始', 'btn-primary btn-sm', () => startQueue(ids)));
	acts.appendChild(makeBtn('移除', 'btn-danger btn-sm', () => {
		if (confirm('從佇列移除「' + name + '」的 ' + ids.length + ' 集？')) removeQueue(ids);
	}));
	head.append(toggle, acts);
	const inner = document.createElement('ul');
	inner.className = 'queue-list queue-group-list';
	inner.setAttribute('aria-label', name);
	members.forEach((i) => inner.appendChild(makeQueueRow(i)));
	const paint = () => {
		inner.hidden = !queueOpen.has(name);
		toggle.setAttribute('aria-expanded', inner.hidden ? 'false' : 'true');
	};
	toggle.addEventListener('click', () => {
		if (!queueOpen.delete(name)) queueOpen.add(name);
		paint();
	});
	paint();
	group.append(head, inner);
	return group;
}

function makeQueueRow(item) {
	const row = document.createElement('li');
	row.className = 'queue-row';

	const main = document.createElement('div');
	main.className = 'queue-main';

	const name = document.createElement('span');
	name.className = 'queue-name';
	name.textContent = item.title;
	name.title = item.title;   // ellipsised on one line: full text on hover
	main.appendChild(name);

	if (item.path) {
		const path = document.createElement('span');
		path.className = 'queue-path';
		path.title = item.path;
		path.textContent = item.path;
		// only a db row that already finished once knows the real filename;
		// everything else can only promise the destination folder
		if (!item.path_exact) {
			const hint = document.createElement('span');
			hint.className = 'queue-path-hint';
			hint.textContent = '（資料夾；檔名於下載時決定）';
			path.appendChild(hint);
		}
		main.appendChild(path);
	}

	const meta = document.createElement('span');
	meta.className = 'queue-meta';
	// interrupted = it had been started when the program stopped; it is staged
	// again and needs another click, like everything else here
	meta.textContent = 'sn ' + item.sn + ' · ' + item.added + (item.interrupted ? ' · 上次未完成' : '');

	const acts = document.createElement('span');
	acts.className = 'queue-row-actions';
	acts.appendChild(makeBtn('開始', 'btn-primary btn-sm', () => startQueue([item.id])));
	acts.appendChild(makeBtn('移除', 'btn-danger btn-sm', () => removeQueue([item.id])));

	row.appendChild(main);
	row.appendChild(meta);
	row.appendChild(acts);
	return row;
}

// ---- recent results ----------------------------------------------------------

const OUTCOME_META = {
	ok: ['完成', 'st-ok'],
	failed: ['失敗', 'st-missing'],
	skipped: ['已跳過', 'st-none'],
	cancelled: ['已取消', 'st-none'],
};
const HISTORY_SHORT = 6;
let historyRev = -1;        // server-side revision last fetched
let historyItems = [];
let historyAll = false;

async function refreshHistory() {
	try {
		const resp = await fetch('data/history');
		if (!resp.ok) return;
		const data = await resp.json();
		historyRev = data.rev;
		historyItems = data.items || [];
		renderHistory();
	} catch (e) { /* the next poll retries */ }
}

function renderHistory() {
	byId('history_section').hidden = historyItems.length === 0;
	const failed = historyItems.filter((i) => i.outcome === 'failed').length;
	setText(byId('history_count'), historyItems.length + ' 筆' + (failed ? ' · 失敗 ' + failed : ''));
	const more = byId('historyMoreBtn');
	more.hidden = historyItems.length <= HISTORY_SHORT;
	more.textContent = historyAll ? '只看最近' : '顯示全部';
	more.setAttribute('aria-expanded', historyAll ? 'true' : 'false');
	byId('history_list').replaceChildren(...(historyAll ? historyItems : historyItems.slice(0, HISTORY_SHORT)).map((item) => {
		const row = document.createElement('li');
		row.className = 'queue-row';
		const badge = document.createElement('span');
		const [label, cls] = OUTCOME_META[item.outcome];
		badge.className = 'badge history-badge ' + cls;
		badge.textContent = label;
		const main = document.createElement('div');
		main.className = 'queue-main';
		const name = document.createElement('span');
		name.className = 'queue-name';
		name.textContent = name.title = item.title;
		main.appendChild(name);
		if (item.reason) {
			const why = document.createElement('span');
			why.className = 'history-reason';
			why.textContent = item.reason;
			main.appendChild(why);
		}
		const meta = document.createElement('span');
		meta.className = 'queue-meta';
		meta.textContent = 'sn ' + item.sn + ' · ' + item.at;
		row.append(badge, main, meta);
		if (item.outcome !== 'ok') {
			const acts = document.createElement('span');
			acts.className = 'queue-row-actions';
			// staged like every other download, never started from here
			acts.appendChild(makeBtn('重新加入佇列', 'btn-secondary btn-sm', () => doEnqueue([item.retry])));
			row.appendChild(acts);
		}
		return row;
	}));
}

async function clearHistory() {
	if (!confirm('清除最近結果的紀錄？不影響檔案與下載紀錄。')) return;
	try {
		await postJson('/history/clear', {});
		await refreshHistory();
	} catch (e) {
		showToast('清除失敗：' + e.message, 'error');
	}
}

async function startQueue(ids) {
	try {
		const r = await postJson('/queue/start', { ids: ids || [] });
		renderQueue(r.items);
		if (r.started || r.skipped) {
			showToast((r.started ? '已開始下載 ' + r.started + ' 項。' : '')
				+ (r.skipped ? r.skipped + ' 項還在下載中，留在佇列裡。' : ''));
		}
	} catch (e) {
		showToast('開始下載失敗：' + e.message, 'error');
	}
}

async function removeQueue(ids) {
	try {
		const r = await postJson('/queue/remove', { ids });
		renderQueue(r.items);
	} catch (e) {
		showToast('移除失敗：' + e.message, 'error');
	}
}

async function clearQueue() {
	const n = Number(byId('stat_queue').textContent) || 0;
	if (n > 1 && !confirm('確定清空下載佇列（' + n + ' 項）？不會影響已經在下載的任務。')) return;
	try {
		const r = await postJson('/queue/clear', {});
		renderQueue(r.items);
		showToast('已清空下載佇列。');
	} catch (e) {
		showToast('清空失敗：' + e.message, 'error');
	}
}

// The queue also changes from other tabs, so refresh it on demand (the 1s poll
// only runs while the dashboard is open).
async function refreshQueue() {
	try {
		const resp = await fetch('data/queue');
		if (!resp.ok) return;
		const data = await resp.json();
		renderQueue(data.items || []);
	} catch (e) { /* dashboard poll will catch up */ }
}

// Live log: { file, exists, lines: [...] } from data/log_tail. Re-render only on
// change so we don't clobber the user's text selection / scroll position each second.
function renderLog(payload) {
	const view = byId('log_view');
	if (!view) return;
	const lines = (payload && payload.lines) || [];
	const text = lines.length
		? lines.join('\n')
		: (payload && payload.exists ? '（今日日誌為空）' : '（今日尚無日誌檔，下載開始後才會出現）');
	byId('log_file').textContent = payload && payload.file ? '(' + payload.file + ')' : '';
	if (text === lastLogText) return;
	lastLogText = text;
	const auto = byId('log_autoscroll');
	const prevTop = view.scrollTop;
	view.textContent = text;
	// stick to the bottom when auto-scroll is on; otherwise keep the user where they were
	view.scrollTop = (!auto || auto.checked) ? view.scrollHeight : prevTop;
}

// Pending list: scheduled tasks still waiting for a concurrency slot (not yet downloading, no progress bar).
// ONE list for everything in flight: downloading tasks first (with a progress
// bar), then scheduled-but-waiting ones. They used to be two separate sections,
// which read as two unrelated queues when they are really the same pipeline —
// only 佇列 (staged by the operator, needs a click) is genuinely different.
// The server dual-writes so active ∩ pending = ∅; the filter below keeps a
// transient overlap from ever rendering the same sn twice.
function renderWorkList(active, pending, cancelling) {
	const stopping = new Set((cancelling || []).map(String));
	const panel = byId('task_info_panel');
	active = active && typeof active === 'object' ? active : {};
	pending = pending && typeof pending === 'object' ? pending : {};

	const activeSns = Object.keys(active);
	const pendingSns = Object.keys(pending).filter((sn) => !(sn in active));

	setText(byId('stat_active'), String(activeSns.length));
	setText(byId('stat_pending'), String(pendingSns.length));
	byId('no_task').hidden = (activeSns.length + pendingSns.length) !== 0;

	const wanted = [];
	activeSns.forEach((sn) => wanted.push({ sn, info: active[sn], waiting: false }));
	pendingSns.forEach((sn) => wanted.push({ sn, info: pending[sn] || {}, waiting: true }));

	wanted.forEach(function (item) {
		const mode = item.waiting ? 'waiting' : 'active';
		let card = byId('task' + item.sn);
		// a card whose mode changed (waiting -> downloading) is rebuilt, since a
		// waiting card has no progress bar to update
		if (card && card.dataset.mode !== mode) {
			card.remove();
			card = null;
		}
		if (card) {
			if (item.waiting) {
				setText(byId('header' + item.sn), waitingTitle(item.sn, item.info));
				setText(byId('status' + item.sn), waitingStatus(item.info));
			} else {
				setText(byId('header' + item.sn), item.info.filename);
				setText(byId('status' + item.sn), item.info.status);
				setProgress(byId('bar' + item.sn), byId('ptext' + item.sn), item.info.rate, item.info.eta);
			}
		} else {
			card = createCard(item.sn, item.info, item.waiting);
		}
		const cancelBtn = card.querySelector('.task-card-top .btn');
		const isStopping = !item.waiting && stopping.has(String(item.sn));
		cancelBtn.disabled = isStopping;
		setText(cancelBtn, isStopping ? '取消中…' : '取消');
		// appendChild moves an existing node, so this also fixes the order
		// (downloading above waiting) without recreating anything
		panel.appendChild(card);
	});

	// drop cards for tasks that finished and left both dicts
	const keep = new Set(wanted.map((i) => 'task' + i.sn));
	[...panel.children].forEach(function (child) {
		if (!keep.has(child.id)) child.remove();
	});
}

function scheduleNext() {
	// only re-arm when polling is currently allowed
	if (timer === null && canPoll()) {
		timer = setTimeout(poll, POLL_INTERVAL);
	}
}

function poll() {
	timer = null;
	if (inFlight || !canPoll()) {
		return;
	}
	inFlight = true;
	controller = new AbortController();
	// A hung request would otherwise leave inFlight set and stop the poll for
	// good; the timeout turns it into an ordinary failure (TimeoutError).
	const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(POLL_TIMEOUT)]);

	// log is best-effort and low priority: a failure or a slow log must not
	// break or delay the progress render, so it renders on its own
	const logDone = fetch(LOG_URL, { signal, priority: 'low' }).then(function (resp) {
		return resp.ok ? resp.json() : null;
	}).then(function (payload) {
		if (payload) renderLog(payload);
	}).catch(function () { /* next poll retries */ });

	const tasksDone = fetch(POLL_URL, { signal }).then(function (resp) {
		if (!resp.ok) {
			const err = new Error('HTTP ' + resp.status);
			err.httpStatus = resp.status;
			throw err;
		}
		return resp.json();
	})
		.then(function (payload) {
			pollFailures = 0;
			setConnBanner('');
			renderTasks(payload);
		})
		.catch(function (err) {
			// stopPolling() aborts the request on every tab switch / hidden page:
			// that is us, not a lost connection
			if (err && err.name === 'AbortError') return;
			pollFailures += 1;
			if (pollFailures < POLL_FAILURES_BEFORE_BANNER) return;   // the next poll retries
			if (err && (err.httpStatus === 401 || err.httpStatus === 403)) {
				setConnBanner('控制臺拒絕了請求（HTTP ' + err.httpStatus + '）。請重新整理頁面，並確認登入與網址。');
			} else {
				setConnBanner('與 AniGamerDownloader 失去連線，程式可能已停止。重新啟動後此頁會自動恢復。');
			}
		});

	Promise.allSettled([tasksDone, logDone]).then(function () {
		inFlight = false;
		controller = null;
		scheduleNext();
	});
}

function stopPolling() {
	if (timer !== null) {
		clearTimeout(timer);
		timer = null;
	}
	if (controller) {
		controller.abort();
	}
}

// Start polling immediately (used when the monitor tab becomes active+visible).
function startPolling() {
	if (canPoll()) {
		poll();
	}
}

// Pause/resume polling when the tab visibility changes.
document.addEventListener('visibilitychange', function () {
	if (document.hidden) {
		stopPolling();
	} else {
		startPolling();
	}
});

// ============================================================================
// DB INVENTORY (Feature 1) + BATCH PAUSE (Feature 2)
// ============================================================================

let inventoryData = []; // last loaded inventory (array of {anime_name, episodes, counts})

const STATE_META = {
	ok:             { label: '完整',     cls: 'st-ok' },
	missing:        { label: '缺檔',     cls: 'st-missing' },
	suspect:        { label: '大小可疑', cls: 'st-suspect' },
	not_downloaded: { label: '尚未下載', cls: 'st-none' },
	skipped:        { label: '已跳過',   cls: 'st-none' },
	corrupt:        { label: '損毀',     cls: 'st-missing' },
	verifying:      { label: '驗證中…',  cls: 'st-suspect' },
	no_ffprobe:     { label: '無ffprobe', cls: 'st-none' },
};

function setBadge(el, state) {
	const meta = STATE_META[state] || STATE_META.not_downloaded;
	el.textContent = meta.label;
	el.className = 'badge ' + meta.cls;
}

function makeBtn(label, cls, onClick) {
	const b = document.createElement('button');
	b.type = 'button';
	b.className = 'btn ' + cls;
	b.textContent = label;
	b.addEventListener('click', onClick);
	return b;
}

async function postJson(url, body) {
	const resp = await fetch(url, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json; charset=utf-8' },
		body: JSON.stringify(body),
	});
	if (!resp.ok) {
		const detail = await resp.json().catch(() => ({}));
		throw new Error(detail.error || 'HTTP ' + resp.status);
	}
	return resp.json();
}

async function loadInventory() {
	const container = byId('inventory_list');
	// a refresh keeps the old list up until the new one is here (no scroll jump)
	if (!inventoryData.length) container.textContent = '載入中…';
	try {
		const resp = await fetch('/data/db_inventory');
		if (!resp.ok) throw new Error('HTTP ' + resp.status);
		inventoryData = await resp.json();
		renderInventory();
	} catch (e) {
		container.textContent = '載入失敗：' + e.message;
	}
}

// Column names of the per-series table. Also re-stated on each cell
// (data-label) for the stacked narrow layout, where the header row is hidden.
const INV_COLUMNS = ['集數', '解析度', '大小（實際 / 紀錄）', '狀態', '操作'];

function makeRow(ep, animeName) {
	const tr = document.createElement('tr');

	// the episode is the row header: each cell is read as "第 N 集, 解析度 …"
	const tdEp = document.createElement('th');
	tdEp.scope = 'row';
	tdEp.textContent = '第 ' + ep.episode + ' 集';

	const tdRes = document.createElement('td');
	tdRes.dataset.label = INV_COLUMNS[1];
	tdRes.textContent = ep.resolution ? ep.resolution + 'P' : '—';

	const tdSize = document.createElement('td');
	tdSize.dataset.label = '大小';
	tdSize.className = 'inv-size';
	if (ep.exists) {
		tdSize.textContent = ep.actual_size + ' / ' + ep.db_size + ' MB';
	} else {
		tdSize.textContent = ep.db_size ? '— / ' + ep.db_size + ' MB' : '—';
	}

	const tdState = document.createElement('td');
	tdState.dataset.label = INV_COLUMNS[3];
	const badge = document.createElement('span');
	badge.id = 'inv_badge_' + ep.sn;
	setBadge(badge, ep.state);
	tdState.appendChild(badge);

	const tdAct = document.createElement('td');
	tdAct.className = 'inv-row-actions';
	tdAct.appendChild(makeBtn('加入佇列', 'btn-secondary btn-sm', () => doEnqueue([{
		kind: 'db', sn: ep.sn, title: animeName + ' 第 ' + ep.episode + ' 集',
		path: ep.path || '',   // empty -> the server fills in the destination folder
	}])));
	tdAct.appendChild(makeBtn('重置', 'btn-dark btn-sm', () => doReset([ep.sn])));
	tdAct.appendChild(makeBtn('移除紀錄', 'btn-danger btn-sm', () => doDelete([ep.sn], '第 ' + ep.episode + ' 集')));

	tr.appendChild(tdEp);
	tr.appendChild(tdRes);
	tr.appendChild(tdSize);
	tr.appendChild(tdState);
	tr.appendChild(tdAct);
	return tr;
}

// Search box: re-filter at most once per pause in typing, and not while an IME
// is still composing (a half-typed 注音 syllable is not a query yet).
let invSearchTimer = null;
function scheduleInventoryFilter(ev) {
	if (ev && ev.isComposing) return;
	clearTimeout(invSearchTimer);
	invSearchTimer = setTimeout(renderInventory, 150);
}

function makeInvTable(series) {
	const table = document.createElement('table');
	table.className = 'inv-table';

	const caption = document.createElement('caption');
	caption.className = 'sr-only';
	caption.textContent = series.anime_name + ' 各集下載狀態';
	table.appendChild(caption);

	const thead = document.createElement('thead');
	const headRow = document.createElement('tr');
	INV_COLUMNS.forEach((label) => {
		const th = document.createElement('th');
		th.scope = 'col';
		th.textContent = label;
		headRow.appendChild(th);
	});
	thead.appendChild(headRow);
	table.appendChild(thead);

	const tbody = document.createElement('tbody');
	series.episodes.forEach((ep) => tbody.appendChild(makeRow(ep, series.anime_name)));
	table.appendChild(tbody);
	return table;
}

// series name -> open? Only what the operator toggled; the rest follow the default.
const invOpen = new Map();
// states that still need a download (已跳過 is terminal, so it is not one of them)
const UNFINISHED = ['missing', 'suspect', 'corrupt', 'not_downloaded'];

let invSeriesSeq = 0;   // unique ids for the disclosure button -> body link

function renderInventory() {
	const container = byId('inventory_list');
	const scrollY = window.scrollY;
	container.replaceChildren();

	if (!inventoryData.length) {
		container.textContent = '資料庫中沒有任何紀錄。';
		byId('inv_summary').textContent = '';
		return;
	}

	let totalEps = 0, totalOk = 0, totalMissing = 0, totalSuspect = 0, totalNone = 0, totalSkipped = 0;

	// View filters. The totals above always describe the WHOLE database; the
	// filters only decide which series are listed.
	const query = (byId('invSearch').value || '').trim().toLowerCase();
	const problemsOnly = byId('invProblemsOnly').checked;
	let shown = 0;

	inventoryData.forEach((series) => {
		const c = series.counts;
		totalEps += series.episodes.length;
		totalOk += c.ok || 0;
		totalMissing += c.missing || 0;
		totalSuspect += (c.suspect || 0) + (c.corrupt || 0);
		totalNone += c.not_downloaded || 0;
		totalSkipped += c.skipped || 0;

		if (query && !String(series.anime_name).toLowerCase().includes(query)) return;
		const problems = (c.missing || 0) + (c.suspect || 0) + (c.corrupt || 0);
		if (problemsOnly && problems === 0) return;
		shown += 1;

		// Disclosure = a button with aria-expanded + a body it shows/hides. Not
		// <details>/<summary>: the action buttons share the head row, and a
		// <summary> may not contain interactive content.
		const group = document.createElement('div');
		group.className = 'inv-series';
		const startOpen = invOpen.has(series.anime_name) ? invOpen.get(series.anime_name)
			: problems > 0; // auto-open problem series
		const bodyId = 'inv_series_body_' + (++invSeriesSeq);

		const head = document.createElement('div');
		head.className = 'inv-series-head';

		const toggle = document.createElement('button');
		toggle.type = 'button';
		toggle.className = 'inv-series-toggle';
		toggle.setAttribute('aria-expanded', startOpen ? 'true' : 'false');
		toggle.setAttribute('aria-controls', bodyId);

		const name = document.createElement('span');
		name.className = 'inv-series-name';
		name.textContent = series.anime_name;

		const meta = document.createElement('span');
		meta.className = 'inv-series-meta';
		meta.textContent = series.episodes.length + ' 集 · 完整 ' + (c.ok || 0)
			+ (c.missing ? ' · 缺檔 ' + c.missing : '')
			+ (c.suspect ? ' · 可疑 ' + c.suspect : '')
			+ (c.corrupt ? ' · 損毀 ' + c.corrupt : '')
			+ (c.not_downloaded ? ' · 尚未下載 ' + c.not_downloaded : '')
			+ (c.skipped ? ' · 已跳過 ' + c.skipped : '');

		const actions = document.createElement('span');
		actions.className = 'inv-series-actions';
		const allSns = series.episodes.map((e) => e.sn);
		const existingSns = series.episodes.filter((e) => e.exists).map((e) => e.sn);
		if (existingSns.length) {
			actions.appendChild(makeBtn('整部驗證', 'btn-secondary btn-sm', (ev) => doVerify(existingSns, ev.currentTarget)));
		}
		actions.appendChild(makeBtn('整部重置', 'btn-dark btn-sm', () => doReset(allSns)));
		const todo = series.episodes.filter((e) => UNFINISHED.includes(e.state));
		const stage = (eps) => doEnqueue(eps.map((e) => ({
			kind: 'db', sn: e.sn, title: series.anime_name + ' 第 ' + e.episode + ' 集',
			path: e.path || '',
		})));
		if (todo.length) actions.appendChild(makeBtn('加入未完成 (' + todo.length + ')', 'btn-secondary btn-sm', () => stage(todo)));
		else actions.appendChild(makeBtn('整部重抓', 'btn-secondary btn-sm', () => stage(series.episodes)));
		const missingSns = series.episodes.filter((e) => e.state === 'missing').map((e) => e.sn);
		if (missingSns.length) {
			actions.appendChild(makeBtn('移除缺檔 (' + missingSns.length + ')', 'btn-danger btn-sm', () => doDelete(missingSns, '《' + series.anime_name + '》的缺檔紀錄')));
		}
		actions.appendChild(makeBtn('整部移除', 'btn-danger btn-sm', () => doDelete(allSns, '《' + series.anime_name + '》全部 ' + allSns.length + ' 集')));

		toggle.appendChild(name);
		toggle.appendChild(meta);
		head.appendChild(toggle);
		head.appendChild(actions);
		group.appendChild(head);

		// Built even while closed: 整部驗證 / 深度驗證 update the episode badges
		// by id, closed series included.
		const body = document.createElement('div');
		body.id = bodyId;
		body.hidden = !startOpen;
		body.appendChild(makeInvTable(series));
		toggle.addEventListener('click', () => {
			const open = toggle.getAttribute('aria-expanded') !== 'true';
			toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
			body.hidden = !open;
			invOpen.set(series.anime_name, open);
		});
		group.appendChild(body);
		container.appendChild(group);
	});

	window.scrollTo(0, scrollY);
	if (!shown) container.textContent = '沒有符合篩選條件的番劇。';

	byId('inv_summary').textContent = '共 ' + totalEps + ' 集 · 完整 ' + totalOk
		+ ' · 缺檔 ' + totalMissing + ' · 可疑 ' + totalSuspect + ' · 尚未下載 ' + totalNone
		+ (totalSkipped ? ' · 已跳過 ' + totalSkipped : '')
		+ (shown !== inventoryData.length ? '　（顯示 ' + shown + ' / ' + inventoryData.length + ' 部）' : '');
}

async function doReset(sns) {
	if (!sns.length) return;
	if (!confirm('確定重置這 ' + sns.length + ' 集的下載狀態？(不會刪除硬碟檔案)')) return;
	try {
		await postJson('/db_reset', { sns });
		await loadInventory();
	} catch (e) {
		showToast('重置失敗：' + e.message, 'error');
	}
}

// Stage downloads instead of starting them. Nothing here touches the network:
// the items sit on the dashboard until the operator presses 開始. No confirm
// prompt — queueing is free and undoable (移除), so asking would be noise.
async function doEnqueue(entries) {
	if (!entries.length) return;
	try {
		const r = await postJson('/queue/add', { items: entries });
		renderQueue(r.items);
		const replaced = r.replaced ? '（其中 ' + r.replaced + ' 項已在佇列中，已更新）' : '';
		showToast('已加入下載佇列 ' + r.added + ' 項' + replaced + '，到「儀表板」按開始。');
	} catch (e) {
		showToast('加入佇列失敗：' + e.message, 'error');
	}
}

// Remove rows from the database. NEVER deletes files on disk.
// The server refuses with status 409 when any sn is still tracked by sn_list
// (the next scan would re-insert and re-download it); we then show exactly which
// ones and re-send with confirmed:true only if the user still wants it.
// `label` describes the target in the confirm prompt. Returns true if rows were deleted.
async function doDelete(sns, label) {
	if (!sns.length) return false;
	if (!confirm('確定從資料庫移除 ' + label + '（共 ' + sns.length + ' 筆紀錄）？\n\n只會刪除資料庫紀錄，硬碟上的檔案完全不會被動到。')) return false;
	try {
		let result = await postJson('/db_delete', { sns });
		if (result.status === 409) {
			if (!confirm(snListWarning(result) + '\n\n仍要移除嗎？')) return false;
			result = await postJson('/db_delete', { sns, confirmed: true });
		}
		await loadInventory();
		return (result.count || 0) > 0;
	} catch (e) {
		showToast('移除失敗：' + e.message, 'error');
		return false;
	}
}

// Build the "these will come back" warning from a 409 / preview payload.
function snListWarning(info) {
	const lines = [];
	if (info.in_sn_list && info.in_sn_list.length) {
		lines.push('⚠ 其中 ' + info.in_sn_list.length + ' 筆仍在下載清單 (sn_list) 的追蹤範圍內。');
		lines.push('移除後，下一次自動檢查會重新加入並重新下載這些集數。');
		lines.push('若不想重抓，請先到「片單」分頁把該部動畫的那一行移除。');
	}
	if (info.unresolved_sn_list && info.unresolved_sn_list.length) {
		if (lines.length) lines.push('');
		lines.push('另有 ' + info.unresolved_sn_list.length + ' 個下載清單項目無法對應到資料庫紀錄 (sn: '
			+ info.unresolved_sn_list.join(', ') + ')，無法判斷是否會重抓，請自行確認。');
	}
	return lines.join('\n');
}

// Global two-step purge: preview first (deletes nothing), confirm second.
async function purgeMissing(btn) {
	btn = btn || byId('invPurgeBtn');
	const orig = btn.textContent;
	btn.disabled = true;
	btn.textContent = '掃描中…';
	let info;
	try {
		const resp = await fetch('/data/db_missing_preview');
		if (!resp.ok) throw new Error('HTTP ' + resp.status);
		info = await resp.json();
	} catch (e) {
		showToast('掃描失敗：' + e.message, 'error');
		return;
	} finally {
		btn.disabled = false;
		btn.textContent = orig;
	}

	if (!info.total) { showToast('沒有任何「缺檔」紀錄，不需要清理。'); return; }

	const lines = ['將從資料庫移除 ' + info.total + ' 筆「缺檔」紀錄（硬碟檔案不會被動到）：', ''];
	info.series.forEach((s) => lines.push('  ・《' + s.anime_name + '》 ' + s.count + ' 集'));
	const warn = snListWarning(info);
	if (warn) { lines.push(''); lines.push(warn); }
	lines.push('');
	lines.push('確定要移除嗎？');
	if (!confirm(lines.join('\n'))) return;

	try {
		const result = await postJson('/db_delete', { sns: info.sns, confirmed: true });
		await loadInventory();
		showToast('已移除 ' + (result.count || 0) + ' 筆資料庫紀錄。');
	} catch (e) {
		showToast('移除失敗：' + e.message, 'error');
	}
}

// sns: optional list to verify (per-series); when omitted, verify ALL files that exist.
// btn: optional triggering button to disable during the request (defaults to the global button).
async function doVerify(sns, btn) {
	if (!sns) {
		sns = [];
		inventoryData.forEach((s) => s.episodes.forEach((e) => { if (e.exists) sns.push(e.sn); }));
	}
	if (!sns.length) { showToast('沒有可驗證的檔案（硬碟上找不到任何已下載檔）。'); return; }
	btn = btn || byId('invVerifyBtn');
	const orig = btn.textContent;
	btn.disabled = true;
	btn.textContent = '驗證中…';
	sns.forEach((sn) => { const b = byId('inv_badge_' + sn); if (b) setBadge(b, 'verifying'); });
	try {
		const results = await postJson('/db_verify', { sns });
		// keep the verdicts, so the counts and 加入未完成 include what ffprobe found
		inventoryData.forEach((s) => {
			s.episodes.forEach((e) => {
				const verdict = results[e.sn];
				if (verdict && verdict !== 'no_ffprobe') e.state = verdict;
			});
			s.counts = {};
			s.episodes.forEach((e) => { s.counts[e.state] = (s.counts[e.state] || 0) + 1; });
		});
		renderInventory();
		if (Object.values(results).includes('no_ffprobe')) showToast('找不到 ffprobe，無法深度驗證。', 'error');
		else {
			const bad = Object.values(results).filter((v) => v !== 'ok').length;
			showToast('驗證完成：' + sns.length + ' 集' + (bad ? '，其中 ' + bad + ' 集有問題。' : '都正常。'));
		}
	} catch (e) {
		showToast('驗證失敗：' + e.message, 'error');
		renderInventory();   // back to the last known states
	} finally {
		btn.disabled = false;
		btn.textContent = orig;
	}
}

// ---- batch pause/resume -----------------------------------------------------

let batchPaused = false;
let batchDaemon = false;
let batchReason = '';
let batchFailures = 0;
let batchLastFailure = '';
let batchDetail = '';

function applyBatchState() {
	const badge = byId('batch_state_badge');
	const btn = byId('batchToggleBtn');
	const checkBtn = byId('checkNowBtn');
	const shutdownBtn = byId('shutdownBtn');
	// whether shutdown is available is independent of the daemon (it stops the serving process itself)
	shutdownBtn.disabled = false;
	if (!batchDaemon) {
		setText(badge, 'daemon 未運行');
		badge.className = 'badge st-none';
		btn.disabled = true;
		btn.textContent = '無法控制';
		btn.className = 'btn btn-secondary';
		checkBtn.disabled = true;
		return;
	}
	btn.disabled = false;
	checkBtn.disabled = false;
	if (batchPaused) {
		if (batchReason === 'startup') {
			setText(badge, '待命中（尚未連線）');
			badge.title = '啟動時不主動連線。按「繼續」或「立即檢查」才會開始更新。';
		} else if (batchReason === 'failures') {
			setText(badge, '已自動暫停（連續失敗 ' + batchFailures + '）');
			badge.title = '連續失敗過多，已停止繼續請求。'
				+ (batchLastFailure ? '最後一次失敗：' + batchLastFailure + ' ' : '')
				+ '建議先跑「網站健檢」與「帳號健檢」找出原因。';
		} else if (batchReason === 'disk') {
			setText(badge, '已自動暫停（磁碟空間不足）');
			badge.title = batchDetail + '。清出空間後按「繼續」。';
		} else if (batchReason === 'account') {
			setText(badge, '已自動暫停（需要重新登入）');
			badge.title = batchDetail + '。到「設定 → 帳號 Cookie」重新登入後按「繼續」，待下載的集數都還在。';
		} else {
			setText(badge, '已暫停');
			badge.title = '';
		}
		badge.className = 'badge st-suspect';
		btn.textContent = '繼續';
		btn.className = 'btn btn-primary';
	} else {
		setText(badge, '運行中');
		badge.title = '';
		badge.className = 'badge st-ok';
		btn.textContent = '暫停';
		btn.className = 'btn btn-secondary';
	}
}

async function checkNow() {
	try {
		const r = await postJson('/daemon/check_now', {});
		showToast('已觸發立即檢查，馬上掃描一次片單。'
			+ (r && r.resumed ? '（原本處於暫停狀態，已一併解除）' : ''));
		await refreshBatchStatus();
	} catch (e) {
		showToast('觸發失敗：' + e.message, 'error');
	}
}

function formatDoctor(r) {
	const lines = [];
	lines.push('網站健檢 sn=' + (r.sn == null ? '(未指定)' : r.sn));
	if (r.error) lines.push('! ' + r.error);
	for (const s of (r.steps || [])) {
		lines.push((s.ok ? '✓ ' : '✗ ') + s.name + ' — ' + s.detail);
	}
	lines.push('結果：' + (r.verdict_text || (r.ok ? '正常。' : '異常。')));
	if (!r.ok && r.first_broken) lines.push('中斷步驟代碼：' + r.first_broken + '（對照 docs/SITE_API.md 找對應端點）');
	if (!r.ok && r.diag) lines.push('原始回應：' + r.diag);
	return lines.join('\n');
}

async function runDoctor() {
	if (!confirm('網站健檢會對動畫瘋發出約 18 個真實請求（解析、1 個影片分段、探索頁面），約需 20～30 秒，確定執行？')) return;
	const btn = byId('doctorBtn');
	const out = byId('doctorResult');
	const prevText = btn.textContent;
	btn.disabled = true;
	btn.textContent = '健檢中…';
	out.hidden = false;
	out.textContent = '健檢中，請稍候…（若帳號非 VIP 需等待廣告時間，約數十秒）';
	try {
		const r = await postJson('/doctor', {});
		out.textContent = formatDoctor(r);
	} catch (e) {
		out.textContent = '健檢失敗：' + e.message;
	} finally {
		btn.disabled = false;
		btn.textContent = prevText;
	}
}

// ---- in-app incognito login (desktop window only) ---------------------------
//
// Only the pywebview desktop shell exposes window.pywebview.api (see
// shells/desktop.py LoginApi). In a plain browser it is absent, so the whole
// box stays hidden and the paste editor below remains the only path.
// pywebview injects the bridge asynchronously, hence the pywebviewready listener
// AND the immediate check — whichever happens first wins.

function hasPywebview() {
	return !!(window.pywebview && window.pywebview.api && window.pywebview.api.open_login);
}

function revealLoginBox() {
	const box = byId('login_window_box');
	if (box && hasPywebview()) box.hidden = false;
}

function setLoginStatus(text, kind) {
	const el = byId('login_status');
	if (!el) return;
	el.textContent = text || '';
	el.className = 'login-status' + (kind ? ' is-' + kind : '');
}

// Shared tail for both entry points: report, then resync everything the new
// cookie affects — masked value, passive badge, and a real server-side check.
async function afterLoginResult(result) {
	if (!result || !result.ok) {
		setLoginStatus((result && result.error) || '擷取失敗', 'fail');
		return;
	}
	setLoginStatus('已擷取 ' + result.keys.length + ' 個 cookie 並寫入，正在驗證帳號…', 'ok');
	await showCookie();
	await refreshAccountState();
	await accountCheckNow();
	setLoginStatus('已擷取 ' + result.keys.length + ' 個 cookie 並寫入。帳號狀態見「儀表板」分頁。', 'ok');
}

async function openLoginWindow() {
	const btn = byId('loginWindowBtn');
	const capBtn = byId('loginCaptureBtn');
	const orig = btn.textContent;
	btn.disabled = true;
	btn.textContent = '等待登入…';
	capBtn.disabled = false;
	setLoginStatus('已開啟登入視窗，請在該視窗完成登入（最多等待 5 分鐘）。', '');
	try {
		await afterLoginResult(await window.pywebview.api.open_login());
	} catch (e) {
		setLoginStatus('登入視窗發生錯誤：' + (e && e.message ? e.message : e), 'fail');
	} finally {
		btn.disabled = false;
		btn.textContent = orig;
		capBtn.disabled = true;
	}
}

async function captureLoginNow() {
	const capBtn = byId('loginCaptureBtn');
	capBtn.disabled = true;
	try {
		await afterLoginResult(await window.pywebview.api.capture_now());
	} catch (e) {
		setLoginStatus('擷取發生錯誤：' + (e && e.message ? e.message : e), 'fail');
	}
}

// ---- account / login state --------------------------------------------------

// Paint the status badge. `net` is the /account_check result when we have one;
// without it we only know what cookie.txt looks like on disk (no network).
function applyAccountState(passive, net) {
	const badge = byId('account_badge');
	const detail = byId('account_detail');
	if (net) {
		if (net.logged_in && net.vip) {
			badge.textContent = '已登入 · VIP';
			badge.className = 'badge st-ok';
		} else if (net.logged_in) {
			badge.textContent = '已登入 · 非 VIP';
			badge.className = 'badge st-suspect';
		} else {
			badge.textContent = '未登入';
			badge.className = 'badge st-missing';
		}
		detail.textContent = net.error ? (net.detail ? net.detail + '（' + net.error + '）' : net.error)
			: (net.detail || '');
		return;
	}
	if (!passive) { badge.textContent = '未知'; badge.className = 'badge'; detail.textContent = ''; return; }
	if (passive.logged_in) {
		badge.textContent = 'cookie 已載入';
		badge.className = 'badge st-ok';
		detail.textContent = (passive.mtime ? '更新於 ' + passive.mtime + ' · ' : '')
			+ '尚未向伺服器確認，按「帳號健檢」可查 VIP 狀態';
	} else {
		badge.textContent = '遊客 cookie';
		badge.className = 'badge st-missing';
		detail.textContent = '目前不是登入狀態，只能下載非 VIP 畫質。請到「設定」分頁更新 cookie。'
			+ (passive.has_invalid_backup ? '（舊 cookie 已被標記失效，存為 invalid_cookie.txt）' : '');
	}
}

async function refreshAccountState() {
	try {
		const resp = await fetch('/data/cookie_state');
		if (!resp.ok) throw new Error('HTTP ' + resp.status);
		applyAccountState(await resp.json(), null);
	} catch (e) {
		applyAccountState(null, null);
	}
}

async function runAccountCheck() {
	if (!confirm('帳號健檢會對動畫瘋發出一次真實請求（等同一次手動查詢），確定執行？')) return;
	await accountCheckNow();
}

// The check itself, without the confirmation prompt — the login flow calls this
// directly, since the user already opted in by logging in.
async function accountCheckNow() {
	const btn = byId('accountCheckBtn');
	const snRaw = byId('accountCheckSn').value.trim();
	const prevText = btn.textContent;
	btn.disabled = true;
	btn.textContent = '檢查中…';
	byId('account_badge').textContent = '檢查中…';
	byId('account_badge').className = 'badge';
	byId('account_detail').textContent = '';
	try {
		const r = await postJson('/account_check', snRaw ? { sn: snRaw } : {});
		applyAccountState(null, r);
	} catch (e) {
		byId('account_badge').textContent = '檢查失敗';
		byId('account_badge').className = 'badge st-missing';
		byId('account_detail').textContent = e.message;
	} finally {
		btn.disabled = false;
		btn.textContent = prevText;
	}
}

// Restore a backup zip (the other half of 備份資料). The server validates the
// archive and keeps a copy of the current files before replacing anything.
async function restoreBackup(file) {
	if (!file) return;
	if (!confirm('還原「' + file.name + '」？\n\n目前的設定、cookie、片單與下載紀錄會被備份裡的內容取代'
		+ '（會先自動另存一份到 data 資料夾）。')) return;
	try {
		const resp = await fetch('/restore', {
			method: 'POST',
			headers: { 'Content-Type': 'application/zip' },
			body: file,
		});
		const r = await resp.json().catch(() => ({}));
		if (!resp.ok) throw new Error(r.error || ('HTTP ' + resp.status));
		showToast('已還原 ' + r.restored.join('、') + '。原本的檔案存為 data/' + r.pre_restore
			+ '。連線埠等設定需重新啟動才生效。');
		await loadConfig();
		await showSnList();
		await showCookie();
		await refreshAccountState();
	} catch (e) {
		showToast('還原失敗：' + e.message, 'error');
	}
}

async function shutdownApp() {
	if (!confirm('確定要停止整個 AniGamerDownloader 程式？\n進行中的下載會中斷，需重新執行 aniGamer.bat 才能再使用。')) return;
	try {
		await postJson('/shutdown', {});
	} catch (e) {
		// the server may shut down before responding; a dropped connection is expected
	}
	showToast('已送出停止指令，程式即將關閉（控制臺將失去連線）。');
}

// s = {paused, daemon, reason, failures, last_failure} from /batch/status or the poll.
function setBatchState(s) {
	batchPaused = !!s.paused;
	batchDaemon = !!s.daemon;
	batchReason = s.reason || '';
	batchFailures = s.failures || 0;
	batchLastFailure = s.last_failure || '';
	batchDetail = s.detail || '';
	applyBatchState();
}

async function refreshBatchStatus() {
	try {
		const resp = await fetch('/batch/status');
		if (!resp.ok) throw new Error('HTTP ' + resp.status);
		setBatchState(await resp.json());
	} catch (e) {
		// leave the control as-is on error
	}
}

async function toggleBatch() {
	try {
		await postJson(batchPaused ? '/batch/resume' : '/batch/pause', {});
		await refreshBatchStatus();
	} catch (e) {
		showToast('切換失敗：' + e.message, 'error');
	}
}

// ============================================================================
// TOP-TAB SWITCHING
// ============================================================================

const TABS = ['dashboard', 'queue', 'explore', 'library', 'settings'];
const DEFAULT_TAB = 'dashboard';
const BASE_TITLE = document.title;

// Hashes from the previous six-tab layout, so old bookmarks still land somewhere
// sensible instead of silently falling back to the default tab.
const TAB_ALIASES = {
	monitor: 'dashboard',
	snlist: 'queue',
	manual: 'queue',
	inventory: 'library',
	help: 'dashboard',   // 使用說明 is now a dialog, not a tab
};

// Map a location (path "/monitor" or hash "#dashboard") onto a known tab name.
function tabFromLocation() {
	const hash = (location.hash || '').replace(/^#/, '');
	if (TABS.includes(hash)) return hash;
	if (TAB_ALIASES[hash]) return TAB_ALIASES[hash];
	if (/\/monitor\/?$/.test(location.pathname)) return 'dashboard';
	return DEFAULT_TAB;
}

// Render a tab (panels, buttons, monitor gating). Does NOT touch the URL —
// the hash is owned by the click handler / initial paint so that genuine tab
// switches create real history entries and back/forward works.
function activateTab(name) {
	const tab = TABS.includes(name) ? name : DEFAULT_TAB;

	for (const t of TABS) {
		const panel = byId('panel-' + t);
		const link = byId('tab-' + t);
		const active = t === tab;
		panel.classList.toggle('is-active', active);
		if (active) link.setAttribute('aria-current', 'page');
		else link.removeAttribute('aria-current');
	}
	document.title = byId('tab-' + tab).firstChild.textContent + ' · ' + BASE_TITLE;

	// gate the task poll on the Dashboard tab being active
	monitorActive = tab === 'dashboard';
	if (monitorActive) {
		refreshBatchStatus(); // sync the pause/resume button when entering Dashboard
		startPolling();
	} else {
		stopPolling();
	}

	// load the DB inventory when entering the Library tab (lazy; refreshable via button)
	if (tab === 'library') {
		loadInventory();
	}
	// 探索 paints from the server-side cache only — no request to the site
	if (tab === 'explore') {
		openExplore();
	}

}

// After an in-page navigation, move focus to the new view's (visually hidden)
// h1, so keyboard and screen-reader users land at the top of what changed.
// preventScroll: the fixed top bar already shows where we are.
function focusPanelHeading(name) {
	const h = byId('h-' + (TABS.includes(name) ? name : DEFAULT_TAB));
	if (h) h.focus({ preventScroll: true });
}

// ============================================================================
// TOOLTIPS — the [data-tip] bubble is drawn by CSS (visual only); this gives
// the same text to assistive technology and adds Esc-to-dismiss.
// ============================================================================

function initTooltips() {
	// One hidden holder of description texts; aria-describedby may point at
	// hidden elements and still reads their text.
	const holder = document.createElement('div');
	holder.hidden = true;
	document.body.appendChild(holder);

	document.querySelectorAll('[data-tip]').forEach((el, i) => {
		const desc = document.createElement('span');
		desc.id = 'tip_desc_' + i;
		desc.textContent = el.dataset.tip;
		holder.appendChild(desc);
		// a tip on a <label> describes the control inside it, not the label
		const target = el.tagName === 'LABEL'
			? el.querySelector('input, select, textarea') || el
			: el;
		const prev = target.getAttribute('aria-describedby');
		target.setAttribute('aria-describedby', prev ? prev + ' ' + desc.id : desc.id);
	});

	// Esc hides any open bubble (WCAG 1.4.13 "dismissible"); it comes back on
	// the next pointer move or focus change.
	const root = document.documentElement;
	document.addEventListener('keydown', (ev) => {
		if (ev.key === 'Escape') root.classList.add('tips-dismissed');
	});
	const restore = () => root.classList.remove('tips-dismissed');
	document.addEventListener('pointermove', restore, { passive: true });
	document.addEventListener('focusin', restore);
}

// ============================================================================
// EVENT WIRING
// ============================================================================

document.addEventListener('DOMContentLoaded', () => {
	// settings actions
	byId('saveBtn').addEventListener('click', readSettings);
	byId('reloadBtn').addEventListener('click', reloadSetting);
	byId('getUaBtn').addEventListener('click', getUA);
	byId('manualSubmit').addEventListener('click', readManualConfig);
	byId('snListSubmit').addEventListener('click', postSnList);

	// cookie editor (account Cookie) actions
	byId('cookieSubmit').addEventListener('click', postCookie);
	byId('cookieReloadBtn').addEventListener('click', showCookie);
	byId('cookieClearBtn').addEventListener('click', clearCookie);
	byId('panel-settings').addEventListener('input', updateSettingsDirty);

	// sn_list table
	document.querySelectorAll('[data-sn-view]').forEach((b) => {
		b.addEventListener('click', () => setSnView(b.dataset.snView));
	});
	byId('sn_list').addEventListener('input', updateSnDirty);
	byId('snListRevert').addEventListener('click', () => setSnText(snListLoaded));
	byId('snAddBtn').addEventListener('click', addSnRow);
	['sn_add_link', 'sn_add_name'].forEach((id) => byId(id).addEventListener('keydown', (ev) => {
		if (ev.key === 'Enter' && !ev.isComposing) addSnRow();
	}));

	// recent results
	byId('historyMoreBtn').addEventListener('click', () => { historyAll = !historyAll; renderHistory(); });
	byId('historyClearBtn').addEventListener('click', clearHistory);
	byId('loginWindowBtn').addEventListener('click', openLoginWindow);
	byId('loginCaptureBtn').addEventListener('click', captureLoginNow);
	window.addEventListener('pywebviewready', revealLoginBox);
	revealLoginBox();  // in case the bridge landed before this listener

	// inventory (Database) + batch pause (Monitor) actions
	byId('invRefreshBtn').addEventListener('click', loadInventory);
	byId('invSearch').addEventListener('input', scheduleInventoryFilter);
	byId('invSearch').addEventListener('compositionend', scheduleInventoryFilter);
	byId('invProblemsOnly').addEventListener('change', renderInventory);
	byId('invVerifyBtn').addEventListener('click', () => doVerify());
	byId('invPurgeBtn').addEventListener('click', (ev) => purgeMissing(ev.currentTarget));
	byId('batchToggleBtn').addEventListener('click', toggleBatch);
	byId('checkNowBtn').addEventListener('click', checkNow);
	byId('doctorBtn').addEventListener('click', runDoctor);
	byId('accountCheckBtn').addEventListener('click', runAccountCheck);
	byId('shutdownBtn').addEventListener('click', shutdownApp);
	byId('restoreBtn').addEventListener('click', () => byId('restoreFile').click());
	byId('restoreFile').addEventListener('change', async (ev) => {
		const file = ev.target.files[0];
		ev.target.value = '';   // so picking the same file again fires `change`
		await restoreBackup(file);
	});

	// 使用說明 — a dialog off the top bar rather than its own tab
	byId('helpBtn').addEventListener('click', () => byId('helpDialog').showModal());

	// download queue (dashboard)
	byId('queueStartAllBtn').addEventListener('click', () => startQueue([]));
	byId('queueClearBtn').addEventListener('click', clearQueue);

	// nav links: the href does the navigation (and the history entry); only a
	// re-click on the current page needs handling, since it fires no hashchange
	for (const t of TABS) {
		byId('tab-' + t).addEventListener('click', (ev) => {
			if (location.hash === '#' + t) {
				ev.preventDefault();
				activateTab(t);
				focusPanelHeading(t);
			}
		});
	}
	// link clicks and back/forward both land here
	window.addEventListener('hashchange', () => {
		const tab = tabFromLocation();
		activateTab(tab);
		focusPanelHeading(tab);
	});

	// toast close (errors stay until closed); the manual-link error clears as
	// soon as the field is edited
	byId('toast_close').addEventListener('click', hideToast);
	byId('manual_link').addEventListener('input', () => {
		if (byId('manual_link').hasAttribute('aria-invalid')) setManualLinkError('');
	});

	initTooltips();
	initExplore({ showToast, snListDirty, onFollowed: showSnList,
		covers: () => !!(dataArrays && dataArrays.explore_covers) });

	// initial tab from path/hash; render without rewriting the URL on first paint
	activateTab(tabFromLocation());

	loadConfig().then(renderSnTable);   // the table names the default mode
	showSnList();
	showCookie();
	refreshAccountState();
	refreshBatchStatus();   // enables 停止程式 whichever tab opens first
	refreshQueue();   // the 1s poll only runs on the dashboard; seed it on any tab
});
