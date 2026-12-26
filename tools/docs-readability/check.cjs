const { execFileSync } = require('node:child_process');
const { createHash } = require('node:crypto');
const path = require('node:path/posix');
const MarkdownIt = require('markdown-it');

class CheckError extends Error {}
const markdown = new MarkdownIt({ html: true });
const documentPath = /\.(md|markdown)$/i;
const record = /(^|\/)(devlog|journal|reports|evidence|archive)\//i;

function git(...args) {
  try {
    return execFileSync('git', args, {
      encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 64 * 1024 * 1024
    });
  } catch {
    throw new CheckError('cannot read Git revision or object');
  }
}

// Use object IDs for all reads. A symlink or an untracked file cannot supply content.
function revision(ref) {
  const commit = git('rev-parse', '--verify', '--end-of-options', ref + '^{commit}').trim();
  const entries = new Map();
  for (const row of git('ls-tree', '-rtz', '--full-tree', commit).split('\0')) {
    if (!row) continue;
    const tab = row.indexOf('\t');
    const [mode, , oid] = row.slice(0, tab).split(' ');
    entries.set(row.slice(tab + 1), { mode, oid });
  }
  const regular = file => entries.get(file)?.mode.startsWith('100');
  function read(file) {
    if (!regular(file)) throw new CheckError('missing or unreadable tracked file');
    return git('cat-file', 'blob', entries.get(file).oid);
  }
  const exists = file => regular(file) || entries.get(file)?.mode === '040000';
  return { entries, exists, regular, read };
}

function select(tree, paths) {
  const files = new Set();
  for (const input of paths) {
    const name = path.normalize(input).replace(/\/$/, '');
    if (name !== '.' && !tree.entries.has(name)) throw new CheckError('unknown document path');
    for (const file of tree.entries.keys()) {
      if (name !== '.' && file !== name && !file.startsWith(name + '/')) continue;
      if (documentPath.test(file) && tree.regular(file)) files.add(file);
    }
  }
  if (!files.size) throw new CheckError('no Markdown files selected');
  return [...files].sort();
}

function parseDocument(text, Slugger) {
  const tokens = markdown.parse(text, {});
  const slugger = new Slugger();
  const anchors = new Set();
  const refs = [];
  const prose = new Map();
  // Table cells inherit the source range of their row.
  let line = 1;
  for (const [i, token] of tokens.entries()) {
    if (token.map) line = token.map[0] + 1;
    if (token.type !== 'inline') continue;
    if (tokens[i - 1]?.type === 'heading_open') {
      const heading = token.children.filter(t => ['text', 'code_inline', 'image'].includes(t.type))
        .map(t => t.content).join('');
      anchors.add(slugger.slug(heading));
    }
    for (const child of token.children) {
      if (child.type === 'softbreak' || child.type === 'hardbreak') line++;
      if (child.type === 'text') prose.set(line, (prose.get(line) || '') + ' ' + child.content);
      if (child.type === 'link_open') refs.push({ line, url: child.attrGet('href') });
      if (child.type === 'image') refs.push({ line, url: child.attrGet('src') });
      if (child.type === 'code_inline') refs.push({ line, code: child.content });
    }
  }
  const illustration = /\b(?:examples?|e\.g\.|for instance|placeholder|(?:another|other) repo)/i;
  return { anchors, refs: refs.filter(ref => !ref.code || !illustration.test(prose.get(ref.line))) };
}

function link(tree, document, file, url) {
  if (/^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(url)) return;
  const hash = url.indexOf('#');
  let target, fragment;
  try {
    const name = decodeURIComponent(url.split(/[?#]/, 1)[0]);
    target = name ? path.join(path.dirname(file), name).replace(/\/$/, '') : file;
    if (name.startsWith('/')) return ['link', url];
    fragment = hash < 0 ? '' : decodeURIComponent(url.slice(hash + 1));
  } catch {
    return ['link', url];
  }
  if (target !== '.' && !tree.exists(target)) return ['link', target + (fragment ? '#' + fragment : '')];
  if (!fragment) return;
  if (target === '.' || tree.entries.get(target).mode === '040000') {
    target = path.join(target, 'README.md');
  }
  if (documentPath.test(target) && (!tree.regular(target) || !document(target).anchors.has(fragment))) {
    return ['anchor', target + '#' + fragment];
  }
}

function commands(tree) {
  const targets = new Set();
  if (tree.regular('Makefile')) {
    for (const line of tree.read('Makefile').split('\n')) {
      const match = /^([\w.-]+(?: +[\w.-]+)*) *:(?!=)/.exec(line);
      if (match) for (const name of match[1].split(/ +/)) targets.add(name);
    }
  }
  const scripts = tree.regular('package.json') ? JSON.parse(tree.read('package.json')).scripts : {};
  return { targets, scripts: new Set(Object.keys(scripts || {})) };
}

function reference(tree, manifests, code) {
  const make = /^make ([a-z0-9][\w.-]*)$/.exec(code);
  if (make && tree.regular('Makefile') && !manifests.targets.has(make[1])) return ['make', make[1]];
  const npm = /^npm run ([a-z0-9][\w.:-]*)$/.exec(code);
  if (npm && tree.regular('package.json') && !manifests.scripts.has(npm[1])) return ['npm', npm[1]];
  if (code.includes('/') && /^(?:\.\/)?(?:[\w-]+\/)*[\w-]+(?:\.[\w-]+)+$/.test(code)) {
    const file = code.replace(/^\.\//, '');
    if (file.includes('/') && tree.entries.get(file.split('/')[0])?.mode !== '040000') return;
    if (!tree.regular(file)) return ['path', file];
  }
}

function baseline(tree, file) {
  try {
    const data = JSON.parse(tree.read(file));
    if (data.version !== 1 || Object.keys(data).length !== 2 ||
        !data.counts || typeof data.counts !== 'object' || Array.isArray(data.counts)) throw new Error();
    const counts = Object.entries(data.counts);
    for (const [key, count] of counts) {
      if (!/^[a-f0-9]{64}$/.test(key) || !Number.isSafeInteger(count) || count < 1) throw new Error();
    }
    return new Map(counts);
  } catch {
    throw new CheckError('missing, unreadable or invalid baseline');
  }
}

function denylist() {
  try {
    const values = JSON.parse(process.env.DOCS_CHECK_DENYLIST);
    if (Array.isArray(values) && values.length && values.every(v => typeof v === 'string' && v.trim() && !/[\r\n]/.test(v))) {
      return [...new Set(values.map(v => v.toLowerCase()))];
    }
  } catch {}
  throw new CheckError('--public requires DOCS_CHECK_DENYLIST as a nonempty JSON array of nonblank strings');
}

function privacy(text, previous, terms, report) {
  const lines = text.toLowerCase().split('\n');
  for (const term of terms) {
    let allowed = previous.toLowerCase().split(term).length - 1;
    lines.forEach((line, i) => {
      const count = line.split(term).length - 1;
      if (count > allowed) report(i + 1, 'privacy');
      allowed = Math.max(0, allowed - count);
    });
  }
}

function check(options, paths, Slugger) {
  const writing = options['write-baseline'];
  const terms = options.public ? denylist() : [];
  if (options.public && !options.base) throw new CheckError('--public requires a trusted --base commit');
  const tree = revision(options.revision);
  const base = options.base === undefined ? null : revision(options.base);
  const filename = options.baseline ?? '.docs-check-baseline.json';
  const allowed = writing ? new Map() : baseline(tree, filename);
  if (base) {
    const trusted = baseline(base, filename);
    for (const [key, count] of allowed) {
      if (count > (trusted.get(key) || 0)) throw new CheckError('baseline increased since --base');
    }
  }

  const manifests = commands(tree);
  const cache = new Map();
  function document(file) {
    if (!cache.has(file)) {
      const text = tree.read(file);
      cache.set(file, { text, ...parseDocument(text, Slugger) });
    }
    return cache.get(file);
  }

  let failed = false;
  const counts = new Map();
  for (const file of select(tree, paths)) {
    const { text, refs } = document(file);
    const privatePath = terms.some(t => file.toLowerCase().includes(t));
    const advisory = record.test(file);
    function report(line, rule) {
      const name = privatePath ? '[redacted]' : file;
      console.error('%s:%d %s', name.replace(/\p{Cc}/gu, '?'), line, rule);
      if (!advisory || rule === 'privacy') failed = true;
    }
    if (privatePath && !base.entries.has(file)) report(1, 'privacy');
    if (terms.length) privacy(text, base.regular(file) ? base.read(file) : '', terms, report);
    for (const { line, url, code } of refs) {
      const finding = code === undefined ? link(tree, document, file, url) : reference(tree, manifests, code);
      if (!finding) continue;
      if (advisory) {
        if (!writing) report(line, finding[0]);
        continue;
      }
      const key = createHash('sha256').update(JSON.stringify([file, ...finding])).digest('hex');
      const count = (counts.get(key) || 0) + 1;
      counts.set(key, count);
      if (!writing && count > (allowed.get(key) || 0)) report(line, finding[0]);
    }
  }
  if (writing) console.log(JSON.stringify({ version: 1, counts: Object.fromEntries(counts) }, null, 2));
  return failed ? 1 : 0;
}

module.exports = { check, CheckError };
