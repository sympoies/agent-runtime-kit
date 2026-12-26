const assert = require('node:assert/strict');
const { execFileSync, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const entry = path.resolve(__dirname, 'bin/docs-check');
const cwd = fs.mkdtempSync(path.join(os.tmpdir(), 'docs-check-'));
const env = {
  PATH: process.env.PATH, HOME: cwd, GIT_CONFIG_GLOBAL: os.devNull, GIT_CONFIG_NOSYSTEM: '1',
  GIT_AUTHOR_NAME: 'Fixture', GIT_AUTHOR_EMAIL: 'fixture@example.invalid',
  GIT_COMMITTER_NAME: 'Fixture', GIT_COMMITTER_EMAIL: 'fixture@example.invalid'
};
const git = (...args) => execFileSync('git', args, { cwd, env, encoding: 'utf8' }).trim();
function commit(files) {
  for (const [file, content] of Object.entries(files)) {
    const dest = path.join(cwd, file);
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    if (content === null) fs.unlinkSync(dest);
    else fs.writeFileSync(dest, content);
  }
  git('add', '.');
  git('commit', '-qm', 'fixture');
  return git('rev-parse', 'HEAD');
}
const term = 'quartz-otter';
function run(status, args = ['.'], denylist) {
  const child = spawnSync(entry, args, {
    cwd, encoding: 'utf8', env: denylist === undefined ? env : { ...env, DOCS_CHECK_DENYLIST: denylist }
  });
  if (child.error) throw child.error;
  assert.ok(!(child.stdout + child.stderr).toLowerCase().includes(term), 'private text disclosed');
  assert.equal(child.status, status, args.join(' ') + '\n' + child.stderr);
  return child;
}
const baseline = '.docs-check-baseline.json';
const generate = ['--write-baseline', '.'];
const records = ['journal', 'devlog', 'reports', 'evidence', 'archive'];
try {
  git('init', '-q');
  const page = [
    '# Start', '[here](#start) [guide][ref] ![picture](../art.png) [site](https://example.invalid)',
    '', '[ref]: more%20text.md?view=1#the-guide-1', '',
    'Use `./src/task.js`, `make build` and `npm run build`.',
    'Example: `./src/missing.js` or `make missing`.',
    'Ignore `../other/src/file.js` `other/src/file.js` `./src/*.js` `./src/<name>.js`.',
    'Ignore `make $target` `npm run <script>` `make test && exit`.',
    '', '```sh', '`make absent` [bad](missing)', '```'
  ].join('\n');
  fs.symlinkSync('../outside.md', path.join(cwd, 'escape.md'));
  const first = commit({
    'docs/page.md': page, 'docs/more text.md': '# The *Guide*!\n\n# The Guide!',
    'art.png': 'image', 'src/task.js': '', Makefile: 'probe := $(shell touch executed)\nbuild clean:\n\ttouch executed\n',
    'package.json': JSON.stringify({ scripts: { build: 'touch executed' } }),
    [baseline]: '{"version":1,"counts":{}}'
  });
  run(0);
  commit({ 'art.png': null });
  fs.writeFileSync(path.join(cwd, 'art.png'), 'untracked');
  assert.match(run(1).stderr, /docs\/page.md:2 link/);
  run(0, ['--revision', first, '.']);
  run(2, ['--revision', 'absent', '.']);
  run(2, ['absent']);
  commit({ 'docs/page.md': '| Target |\n| --- |\n| [outside](../escape.md) |' });
  assert.equal(run(1).stderr, 'docs/page.md:3 link\n');
  commit({
    'examples/task.js': '',
    'docs/page.md': 'Run `./examples/gone.js`.\nExample: `./examples/sample.js`.'
  });
  assert.equal(run(1).stderr, 'docs/page.md:1 path\n');
  commit({ 'docs/page.md': [
    'Use `src/task.js` and `src/gone.js`.',
    'Ignore `src/*.js`, `src/<file>.js`, `https://example.invalid/src/file.js` and `Makefile/file.js`.',
    'Example: `src/illustration.js`.'
  ].join('\n') });
  assert.equal(run(1).stderr, 'docs/page.md:1 path\n');
  const broken = [
    '[bad](more%20text.md#missing)', '[local](#absent)', '[escape](../../art.png)',
    '`./src/gone.js`', '`make gone`', '`npm run gone`'
  ].join('\n');
  commit({ 'docs/page.md': broken, ...Object.fromEntries(records.map(dir =>
    [`docs/${dir}/log.md`, '[bad](missing.md)'])) });
  assert.deepEqual(run(1, ['docs/page.md']).stderr.trim().split('\n'), [
    'docs/page.md:1 anchor', 'docs/page.md:2 anchor', 'docs/page.md:3 link',
    'docs/page.md:4 path', 'docs/page.md:5 make', 'docs/page.md:6 npm'
  ]);
  const warnings = run(0, records.map(dir => 'docs/' + dir)).stderr;
  for (const dir of records) assert.ok(warnings.includes(`docs/${dir}/log.md:1 link`));
  assert.ok(!fs.existsSync(path.join(cwd, 'executed')));

  const debt = run(0, generate).stdout;
  const base = commit({ [baseline]: debt });
  run(0);
  commit({ 'docs/page.md': '\n\n' + broken });
  run(0);
  commit({ 'docs/page.md': broken.replace('gone.js', 'other.js') });
  assert.match(run(1).stderr, /:4 path/);
  commit({ 'docs/page.md': broken + '\n`make gone`' });
  assert.match(run(1).stderr, /:7 make/);
  commit({ [baseline]: run(0, generate).stdout });
  run(2, ['--base', base, '.']);
  for (const invalid of ['{', '{}', '{"version":1,"counts":{"bad":0}}', null]) {
    commit({ [baseline]: invalid });
    run(2);
  }

  const missing = git('rev-parse', 'HEAD');
  const trusted = commit({ [baseline]: debt, 'docs/page.md': term });
  run(2, ['--base', missing, '.']);
  const privacy = ['--public', '--base', trusted, '.'];
  const list = JSON.stringify([term]);
  run(0, privacy, list);
  assert.match(run(2, privacy).stderr, /DOCS_CHECK_DENYLIST/);
  for (const bad of [term, '[]', '[" "]', '[1]']) run(2, privacy, bad);
  run(2, ['--public', '.'], list);
  const named = commit({ [`docs/archive/notes/${term.toUpperCase()}.md`]: '# Notes' });
  const names = ['--public', '--base', trusted, 'docs/archive/notes'];
  assert.equal(run(1, names, list).stderr, '[redacted]:1 privacy\n');
  run(0, ['--public', '--base', named, 'docs/archive/notes'], list);
  commit({
    'docs/page.md': term + '\n\n' + term.toUpperCase(),
    'docs/devlog/log.md': '```\n' + term + '\n```',
    [`docs/${term}.md`]: `[bad](${term}.md#${term})`
  });
  const diagnostics = run(1, privacy, list).stderr;
  assert.match(diagnostics, /^docs\/page.md:3 privacy$/m);
  assert.match(diagnostics, /^docs\/devlog\/log.md:2 privacy$/m);
  run(0, generate, list);
  console.log('Documentation reference and privacy checks passed.');
} finally {
  fs.rmSync(cwd, { recursive: true, force: true });
}
