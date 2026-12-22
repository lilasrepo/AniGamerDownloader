// 追番清單 as a table. The text of sn_list.txt stays the only source of truth:
// the table is a view over the textarea, an edit rewrites just the line it
// touches, and nothing is stored until 儲存清單. Comments, blank lines, category
// lines and anything unreadable are carried along untouched.
//
// Line rules mirror core.config.read_sn_list: `sn [mode] [<rename>] [#comment]`,
// with `@category` applying to every line below it.

export const MODES = ['all', 'latest', 'largest-sn'];

export function parseSnList(text) {
	let category = '';
	return String(text || '').split(/\r?\n/).map((raw) => {
		if (raw.startsWith('@')) {
			category = raw.slice(1).trim();
			return { raw, entry: false };
		}
		const hash = raw.indexOf('#');
		const body = (hash < 0 ? raw : raw.slice(0, hash)).trim();
		const m = body.match(/^(\d+)(?:\s+(.*))?$/);
		if (!m) return { raw, entry: false };
		const rest = m[2] || '';
		const rename = rest.match(/<(.*)>/);
		const word = rest.split(/\s+/)[0];
		return {
			raw, entry: true, category,
			sn: Number(m[1]),
			mode: MODES.includes(word) ? word : '',   // '' = the default mode
			rename: rename ? rename[1] : '',
			comment: hash < 0 ? '' : raw.slice(hash + 1).trim(),
		};
	});
}

export function formatEntry(e) {
	// '#', '<', '>' would change what the line means
	const rename = String(e.rename || '').replace(/[<>#\r\n]/g, '').trim();
	const comment = String(e.comment || '').replace(/[\r\n]/g, ' ').trim();
	return e.sn + (e.mode ? ' ' + e.mode : '') + (rename ? ' <' + rename + '>' : '')
		+ (comment ? ' # ' + comment : '');
}

function joined(lines) {
	return lines.map((l) => l.raw).join('\n');
}

export function editEntry(text, index, changes) {
	const lines = parseSnList(text);
	lines[index].raw = formatEntry(Object.assign({}, lines[index], changes));
	return joined(lines);
}

export function removeEntry(text, index) {
	const lines = parseSnList(text);
	lines.splice(index, 1);
	return joined(lines);
}

// Append outside any category. Returns null when the sn is already listed.
export function addEntry(text, entry) {
	const lines = parseSnList(text);
	if (lines.some((l) => l.entry && l.sn === entry.sn)) return null;
	let out = String(text || '').replace(/\s*$/, '');
	if (out) out += '\n';
	const lastCategory = lines.filter((l) => l.raw.startsWith('@')).pop();
	if (lastCategory && lastCategory.raw.slice(1).trim()) out += '@\n';
	return out + formatEntry(entry) + '\n';
}

// "https://ani.gamer.com.tw/animeVideo.php?sn=123" or "123" -> 123, else null
export function snFromInput(value) {
	const sn = String(value || '').trim().replace(/^(https?:\/\/)?ani\.gamer\.com\.tw\/animeVideo\.php\?sn=/i, '');
	return /^\d+$/.test(sn) ? Number(sn) : null;
}
