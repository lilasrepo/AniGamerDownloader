// 探索 — browse the site's public catalog (本季新番 / 熱門榜 / 完整目錄) and
// add series to sn_list. EVERY network read is a button press: opening the
// tab only paints what is already in the server-side cache (GET
// /catalog/cache, which never touches the site). The server throttles the site
// to one request per 3 s, anonymously; see app/catalog.py.

const byId = (id) => document.getElementById(id);

let deps = null;          // { showToast, postJson, onFollowed }
let cache = null;         // last /catalog/cache snapshot
let tracked = new Set();  // sns already in sn_list
let view = 'schedule';
let listQuery = { tags: '全部', category: '全部', target: '全部', sort: 2, page: 1 };
let day = null;           // weekday shown in 本季新番 ('' = all); null = not chosen yet
let listResult = null;    // last loaded 熱門榜 page
let batch = null;         // { cancelled } while a 查評分 batch runs
let fullTimer = null;
let fullShown = 50;       // rows of the full catalog currently rendered
const FULL_STEP = 50;

// ---- helpers ------------------------------------------------------------------

function el(tag, cls, text) {
	const e = document.createElement(tag);
	if (cls) e.className = cls;
	if (text != null) e.textContent = text;
	return e;
}

function btn(label, cls, onClick) {
	const b = el('button', 'btn btn-sm ' + cls, label);
	b.type = 'button';
	b.addEventListener('click', onClick);
	return b;
}

function fmtTime(ts) {
	if (!ts) return '';
	const d = new Date(ts * 1000);
	const p = (n) => String(n).padStart(2, '0');
	return d.getFullYear() + '/' + p(d.getMonth() + 1) + '/' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
}

function fmtCount(n) {
	return typeof n === 'number' ? n.toLocaleString('zh-TW') : '—';
}

function setStatus(text) {
	byId('explore_status').textContent = text || '';
}

// sn_list text -> the sns it names (same rule as core.catalog.tracked_sns)
function parseTracked(text) {
	const out = new Set();
	(text || '').split(/\r?\n/).forEach((raw) => {
		if (raw.startsWith('@')) return;
		const m = raw.replace(/#.*/, '').trim().match(/^(\d+)\b/);
		if (m) out.add(Number(m[1]));
	});
	return out;
}

async function refreshTracked() {
	try {
		const resp = await fetch('data/sn_list');
		tracked = parseTracked(await resp.text());
	} catch (e) { /* keep the old set */ }
}

// cached series meta for a video sn or a series ref sn
function metaFor(item) {
	if (!cache) return null;
	let sn = item.sn;
	if (sn == null && item.ref_sn != null) sn = cache.ref_to_sn[String(item.ref_sn)];
	return sn != null ? cache.meta[String(sn)] || null : null;
}

function videoSnFor(item) {
	if (item.sn != null) return item.sn;
	return cache ? cache.ref_to_sn[String(item.ref_sn)] : undefined;
}

// ---- server calls (each is one button press) ------------------------------------

async function loadCache() {
	const resp = await fetch('/catalog/cache');
	if (!resp.ok) throw new Error('HTTP ' + resp.status);
	cache = await resp.json();
}

async function call(url, body) {
	const resp = await fetch(url, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json; charset=utf-8' },
		body: JSON.stringify(body || {}),
	});
	const data = await resp.json().catch(() => ({}));
	if (!resp.ok) throw new Error(data.error || ('HTTP ' + resp.status));
	return data;
}

async function lookupMeta(item, force) {
	const body = item.sn != null ? { sn: item.sn } : { ref_sn: item.ref_sn };
	body.force = !!force;
	const meta = await call('/catalog/meta', body);
	cache.meta[String(meta.sn)] = meta;
	if (item.ref_sn != null) cache.ref_to_sn[String(item.ref_sn)] = meta.sn;
	return meta;
}

async function followItem(item, button) {
	// the 追番清單 editor on the 片單 tab may hold unsaved edits; saving them later would
	// overwrite this addition, so ask for them to be settled first
	if (deps.snListDirty && deps.snListDirty()) {
		deps.showToast('追番清單有尚未儲存的修改。請先到「片單」儲存或放棄修改，再加入追番。', 'error');
		return;
	}
	button.disabled = true;
	try {
		const body = item.sn != null ? { sn: item.sn } : { ref_sn: item.ref_sn };
		body.name = item.name || '';
		const r = await call('/catalog/follow', body);
		if (item.ref_sn != null) cache.ref_to_sn[String(item.ref_sn)] = r.sn;
		tracked.add(r.sn);
		deps.showToast(r.added ? '已加入追番：' + (item.name || 'sn ' + r.sn) + '（預設下載模式）。'
			: '已經在追番清單裡了。');
		if (r.added && deps.onFollowed) deps.onFollowed();
		render();
	} catch (e) {
		deps.showToast('加入追番失敗：' + e.message, 'error');
		button.disabled = false;
	}
}

// Look up ratings one by one (the server spaces them 3 s apart). Cancellable.
async function lookupMany(items, label) {
	if (batch) return;
	const todo = items.filter((i) => !metaFor(i));
	if (!todo.length) { deps.showToast('這些作品的評分都已經查過了。'); return; }
	batch = { cancelled: false };
	render();
	let done = 0;
	try {
		for (const item of todo) {
			if (batch.cancelled) break;
			setStatus('查評分（' + label + '）' + (done + 1) + ' / ' + todo.length + '，每部約 3 秒…');
			await lookupMeta(item, false);
			done += 1;
			render();
		}
		setStatus(batch.cancelled ? '已停止，查了 ' + done + ' / ' + todo.length + ' 部。' : '評分查詢完成（' + done + ' 部）。');
	} catch (e) {
		setStatus('');
		deps.showToast('查評分中止：' + e.message, 'error');
	} finally {
		batch = null;
		render();
	}
}

// ---- rendering ----------------------------------------------------------------------

function ratingCell(item) {
	const td = el('td', 'explore-rating');
	td.dataset.label = '評分';
	const meta = metaFor(item);
	if (meta) {
		td.textContent = meta.rating != null
			? meta.rating.toFixed(1) + ' ★（' + fmtCount(meta.rating_count) + ' 人）'
			: '尚無評分';
		const bits = [meta.series_name || meta.name, meta.content_rating, meta.studio && '製作 ' + meta.studio,
			meta.director && '導演 ' + meta.director].filter(Boolean);
		td.title = bits.join(' ・ ');
	} else {
		td.appendChild(btn('查評分', 'btn-secondary', async (ev) => {
			const b = ev.currentTarget;
			b.disabled = true;
			try {
				await lookupMeta(item, false);
				render();
			} catch (e) {
				deps.showToast('查評分失敗：' + e.message, 'error');
				b.disabled = false;
			}
		}));
		if (batch) td.querySelector('button').disabled = true;
	}
	return td;
}

function followCell(item) {
	const td = el('td', 'explore-actions');
	const sn = videoSnFor(item);
	if (sn != null && tracked.has(Number(sn))) {
		td.appendChild(el('span', 'explore-tracked', '已追番'));
	} else {
		const b = btn('加入追番', 'btn-secondary', (ev) => followItem(item, ev.currentTarget));
		if (item.sn == null && sn == null) b.title = '加入時會先讀一次作品頁的轉址，取得影片 sn';
		td.appendChild(b);
	}
	return td;
}

// Cover image, only when 設定 → 探索顯示封面 is on: the browser fetches it from the
// site's image host, lazily and without a referrer. Decorative, so alt="".
function coverFor(item) {
	if (!deps.covers || !deps.covers()) return null;
	const url = item.image || (metaFor(item) || {}).thumbnail;
	if (!/^https:\/\//.test(url || '')) return null;
	const img = el('img', 'explore-cover');
	img.loading = 'lazy';
	img.decoding = 'async';
	img.referrerPolicy = 'no-referrer';
	img.alt = '';
	img.width = 48;
	img.height = 67;
	img.addEventListener('error', () => img.remove());
	img.src = url;
	return img;
}

// columns: [[header, (item) => text], ...]; first column is the row header
function makeTable(caption, columns, items) {
	const table = el('table', 'inv-table explore-table');
	const cap = el('caption', 'sr-only', caption);
	table.appendChild(cap);
	const thead = el('thead');
	const hr = el('tr');
	columns.concat([['評分'], ['操作']]).forEach(([h]) => {
		const th = el('th', null, h);
		th.scope = 'col';
		hr.appendChild(th);
	});
	thead.appendChild(hr);
	table.appendChild(thead);
	const tbody = el('tbody');
	items.forEach((item) => {
		const tr = el('tr');
		columns.forEach(([h, get], i) => {
			const cell = el(i === 0 ? 'th' : 'td', null, get(item));
			if (i === 0) {
				cell.scope = 'row';
				const cover = coverFor(item);
				if (cover) cell.prepend(cover);
			}
			else cell.dataset.label = h;
			tr.appendChild(cell);
		});
		tr.appendChild(ratingCell(item));
		tr.appendChild(followCell(item));
		tbody.appendChild(tr);
	});
	table.appendChild(tbody);
	return table;
}

function renderSchedule(box) {
	const entry = cache && cache.schedule;
	const bar = el('div', 'explore-bar');
	bar.appendChild(btn(entry ? '重新讀取時刻表' : '讀取本季新番', entry ? 'btn-secondary' : 'btn-primary', async (ev) => {
		const b = ev.currentTarget;
		b.disabled = true;
		setStatus('讀取首頁時刻表…');
		try {
			cache.schedule = await call('/catalog/schedule', { force: !!entry });
			setStatus('');
		} catch (e) {
			setStatus('');
			deps.showToast('讀取失敗：' + e.message, 'error');
		}
		render();
	}));
	bar.appendChild(el('span', 'meta', entry ? '上次讀取 ' + fmtTime(entry.fetched) + ' · ' + entry.items.length + ' 部' : '尚未讀取（1 次請求）'));
	box.appendChild(bar);
	if (!entry) return;

	const days = [];
	entry.items.forEach((i) => {
		let d = days.find((x) => x.name === i.weekday);
		if (!d) { d = { name: i.weekday, items: [] }; days.push(d); }
		d.items.push(i);
	});
	if (day === null) {
		const today = '週' + '日一二三四五六'[new Date().getDay()];
		day = days.some((d) => d.name === today) ? today : '';
	}
	const picker = el('div', 'explore-views');
	picker.setAttribute('role', 'group');
	picker.setAttribute('aria-label', '播出日');
	[['', '全部']].concat(days.map((d) => [d.name, d.name])).forEach(([value, label]) => {
		const b = btn(label, 'btn-secondary', () => { day = value; render(); });
		b.setAttribute('aria-pressed', day === value ? 'true' : 'false');
		picker.appendChild(b);
	});
	box.appendChild(picker);
	days.filter((d) => !day || d.name === day).forEach((d) => {
		const head = el('div', 'explore-day-head');
		head.appendChild(el('h3', null, d.name));
		head.appendChild(el('span', 'meta', d.items.length + ' 部'));
		const many = btn(batch ? '停止查詢' : '查本日評分', 'btn-secondary', () => {
			if (batch) batch.cancelled = true;
			else lookupMany(d.items, d.name);
		});
		head.appendChild(many);
		box.appendChild(head);
		box.appendChild(makeTable(d.name + ' 新番', [
			['番名', (i) => i.name],
			['播出', (i) => i.time],
			['最新', (i) => i.episode],
		], d.items));
	});
}

function filterSelect(id, label, values, current) {
	const wrap = el('label', 'field explore-filter');
	wrap.htmlFor = id;
	wrap.appendChild(el('span', 'field-label', label));
	const sel = el('select');
	sel.id = id;
	const opts = values && values.length ? values.slice() : ['全部'];
	if (!opts.includes('全部')) opts.unshift('全部');
	opts.forEach((v) => {
		const o = el('option', null, v);
		o.value = v;
		sel.appendChild(o);
	});
	sel.value = opts.includes(current) ? current : '全部';
	wrap.appendChild(sel);
	return wrap;
}

async function loadListPage(page, force) {
	listQuery.page = page;
	setStatus('讀取第 ' + page + ' 頁…');
	try {
		listResult = await call('/catalog/list', Object.assign({}, listQuery, { force: !!force }));
		await loadCache();   // filters may have arrived with the page
		setStatus('');
	} catch (e) {
		setStatus('');
		deps.showToast('讀取失敗：' + e.message, 'error');
	}
	render();
}

function renderPopular(box) {
	const f = (cache && cache.filters) || {};
	const form = el('div', 'explore-filters');
	form.appendChild(filterSelect('ex_tags', '屬性', f.tags, listQuery.tags));
	form.appendChild(filterSelect('ex_category', '分類', f.category, listQuery.category));
	form.appendChild(filterSelect('ex_target', '對象', f.target, listQuery.target));
	const sortWrap = el('label', 'field explore-filter');
	sortWrap.htmlFor = 'ex_sort';
	sortWrap.appendChild(el('span', 'field-label', '排序'));
	const sortSel = el('select');
	sortSel.id = 'ex_sort';
	[['2', '依月人氣（近一個月）'], ['1', '依年份（新到舊）']].forEach(([v, t]) => {
		const o = el('option', null, t);
		o.value = v;
		sortSel.appendChild(o);
	});
	sortSel.value = String(listQuery.sort);
	sortWrap.appendChild(sortSel);
	form.appendChild(sortWrap);
	form.appendChild(btn('讀取', 'btn-primary', () => {
		listQuery.tags = byId('ex_tags').value;
		listQuery.category = byId('ex_category').value;
		listQuery.target = byId('ex_target').value;
		listQuery.sort = Number(byId('ex_sort').value);
		loadListPage(1, false);
	}));
	box.appendChild(form);
	if (!f.tags) box.appendChild(el('p', 'intro', '屬性／分類的選項會在第一次讀取後出現。每讀一頁是 1 次請求（28 部），快取 12 小時。'));

	if (!listResult) return;
	const bar = el('div', 'explore-bar');
	const prev = btn('上一頁', 'btn-secondary', () => loadListPage(listQuery.page - 1, false));
	prev.disabled = listQuery.page <= 1;
	const next = btn('下一頁', 'btn-secondary', () => loadListPage(listQuery.page + 1, false));
	next.disabled = listQuery.page >= (listResult.last_page || 1);
	bar.appendChild(prev);
	bar.appendChild(el('span', 'meta', '第 ' + listQuery.page + ' / ' + (listResult.last_page || 1) + ' 頁 · 讀取於 ' + fmtTime(listResult.fetched)));
	bar.appendChild(next);
	bar.appendChild(btn('重新讀取本頁', 'btn-secondary', () => loadListPage(listQuery.page, true)));
	bar.appendChild(btn(batch ? '停止查詢' : '查本頁評分', 'btn-secondary', () => {
		if (batch) batch.cancelled = true;
		else lookupMany(listResult.items, '第 ' + listQuery.page + ' 頁');
	}));
	box.appendChild(bar);
	box.appendChild(makeTable('熱門榜第 ' + listQuery.page + ' 頁', [
		['番名', (i) => i.name],
		['年份', (i) => i.year],
		['集數', (i) => (i.episodes != null ? i.episodes + ' 集' : '—')],
		['觀看', (i) => i.views_text || '—'],
	], listResult.items));
}

const FULL_SORTS = {
	views: (a, b) => (b.views || 0) - (a.views || 0),
	year: (a, b) => String(b.year).localeCompare(String(a.year)),
	rating: (a, b) => ((metaFor(b) || {}).rating || 0) - ((metaFor(a) || {}).rating || 0),
	episodes: (a, b) => (b.episodes || 0) - (a.episodes || 0),
};

function renderFull(box) {
	const full = cache && cache.full;
	const job = (cache && cache.full_job) || {};
	const bar = el('div', 'explore-bar');
	if (job.running) {
		const prog = el('progress', 'progress explore-progress');
		prog.max = job.pages || 1;
		prog.value = job.page || 0;
		prog.setAttribute('aria-label', '完整目錄讀取進度');
		bar.appendChild(el('span', 'meta', '讀取中 ' + (job.page || 0) + ' / ' + (job.pages || '?') + ' 頁（每頁約 3 秒）'));
		bar.appendChild(prog);
		bar.appendChild(btn('取消', 'btn-danger', async () => {
			await call('/catalog/full/cancel', {});
			pollFull();
		}));
	} else {
		bar.appendChild(btn(full ? '更新完整目錄' : '建立完整目錄', full ? 'btn-secondary' : 'btn-primary', async () => {
			if (!confirm('建立完整目錄會逐頁讀取動畫瘋的作品目錄（約 70 頁，每頁間隔 3 秒，約 3～4 分鐘）。確定開始？')) return;
			try {
				await call('/catalog/full/start', {});
				pollFull();
			} catch (e) {
				deps.showToast('無法開始：' + e.message, 'error');
			}
		}));
		bar.appendChild(el('span', 'meta', full
			? '建立於 ' + fmtTime(full.fetched) + ' · ' + full.items.length + ' 部' + (full.complete ? '' : '（未完成）')
			: '尚未建立。建立後可在本機依觀看數排序、搜尋，不再發出請求。'));
		if (job.error) bar.appendChild(el('span', 'field-error', '上次中止：' + job.error));
	}
	box.appendChild(bar);
	if (!full) return;

	const tools = el('div', 'explore-filters');
	const search = el('input', 'inv-sn-input');
	search.type = 'search';
	search.id = 'ex_full_search';
	search.placeholder = '搜尋番名';
	search.setAttribute('aria-label', '搜尋完整目錄');
	search.autocomplete = 'off';
	search.value = renderFull.query || '';
	let timer = null;
	search.addEventListener('input', (ev) => {
		if (ev.isComposing) return;
		clearTimeout(timer);
		timer = setTimeout(() => { renderFull.query = search.value; fullShown = FULL_STEP; render(); byId('ex_full_search').focus(); }, 200);
	});
	search.addEventListener('compositionend', () => search.dispatchEvent(new Event('input')));
	tools.appendChild(search);
	const sortSel = el('select');
	sortSel.id = 'ex_full_sort';
	sortSel.setAttribute('aria-label', '排序');
	[['views', '依觀看數（歷年熱門）'], ['year', '依年份'], ['rating', '依評分（已查過的）'], ['episodes', '依集數']].forEach(([v, t]) => {
		const o = el('option', null, t);
		o.value = v;
		sortSel.appendChild(o);
	});
	sortSel.value = renderFull.sort || 'views';
	sortSel.addEventListener('change', () => { renderFull.sort = sortSel.value; fullShown = FULL_STEP; render(); });
	tools.appendChild(sortSel);
	box.appendChild(tools);

	const q = (renderFull.query || '').trim().toLowerCase();
	const rows = full.items.filter((i) => !q || String(i.name).toLowerCase().includes(q))
		.sort(FULL_SORTS[renderFull.sort || 'views']);
	const shown = rows.slice(0, fullShown);
	box.appendChild(el('p', 'meta', '符合 ' + rows.length + ' 部，顯示前 ' + shown.length + ' 部'));
	box.appendChild(makeTable('完整目錄', [
		['番名', (i) => i.name],
		['年份', (i) => i.year],
		['集數', (i) => (i.episodes != null ? i.episodes + ' 集' : '—')],
		['觀看', (i) => i.views_text || '—'],
	], shown));
	if (rows.length > shown.length) {
		const more = el('div', 'explore-bar');
		more.appendChild(btn('顯示更多（本機，不發請求）', 'btn-secondary', () => { fullShown += FULL_STEP; render(); }));
		more.appendChild(btn(batch ? '停止查詢' : '查顯示中的評分', 'btn-secondary', () => {
			if (batch) batch.cancelled = true;
			else lookupMany(shown, '目錄');
		}));
		box.appendChild(more);
	}
}

async function pollFull() {
	clearTimeout(fullTimer);
	try {
		const resp = await fetch('/catalog/full/status');
		const data = await resp.json();
		cache.full_job = data.job;
		if (!data.job.running) await loadCache();
		render();
		if (data.job.running) fullTimer = setTimeout(pollFull, 2000);
	} catch (e) {
		fullTimer = setTimeout(pollFull, 5000);
	}
}

function render() {
	const box = byId('explore_body');
	if (!box || !cache) return;
	// keep the user's place: re-rendering replaces the table under the pointer
	const y = window.scrollY;
	box.replaceChildren();
	if (view === 'schedule') renderSchedule(box);
	else if (view === 'popular') renderPopular(box);
	else renderFull(box);
	window.scrollTo(0, y);
	document.querySelectorAll('[data-explore-view]').forEach((b) => {
		b.setAttribute('aria-pressed', b.dataset.exploreView === view ? 'true' : 'false');
	});
}

// Called when the 探索 tab opens. Reads only the local cache, never the site.
export async function openExplore() {
	try {
		await Promise.all([loadCache(), refreshTracked()]);
		render();
		if (cache.full_job && cache.full_job.running) pollFull();
	} catch (e) {
		setStatus('探索快取讀取失敗：' + e.message);
	}
}

export function noteSnListChanged() {
	refreshTracked().then(render);
}

export function initExplore(d) {
	deps = d;
	document.querySelectorAll('[data-explore-view]').forEach((b) => {
		b.addEventListener('click', () => {
			view = b.dataset.exploreView;
			render();
		});
	});
}
