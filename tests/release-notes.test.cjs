const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { createRequire } = require('node:module');
const { test } = require('node:test');

const config = JSON.parse(readFileSync(new URL('../.releaserc.json', require('node:url').pathToFileURL(__filename)), 'utf8'));
const plugins = Object.fromEntries(config.plugins);
const githubRequire = createRequire(require.resolve('@semantic-release/github'));

for (const [previous, version, type, category] of [
  ['1.1.1', '1.1.2', 'fix', 'Fixed'],
  ['1.1.1', '1.2.0', 'feat', 'Added'],
  [null, '1.0.0', 'feat', 'Added'],
]) {
  test(`formats GitHub release ${version} from generated notes`, async () => {
    const { generateNotes } = await import('@semantic-release/release-notes-generator');
    const { template } = githubRequire('lodash-es');
    const context = {
      cwd: process.cwd(),
      options: { repositoryUrl: 'https://github.com/abdukabirov/dotawatch.git' },
      commits: [{ hash: '0123456789abcdef0123456789abcdef01234567', message: `${type}: improve match cards` }],
      lastRelease: previous ? { version: previous, gitTag: `v${previous}` } : {},
      nextRelease: { version, gitTag: `v${version}` },
      logger: { log() {} },
    };
    const notes = await generateNotes(plugins['@semantic-release/release-notes-generator'], context);
    context.nextRelease.notes = notes;
    const body = template(plugins['./scripts/publish-github-release.mjs'].releaseBodyTemplate)(context);

    assert.match(notes, /^#{1,2} /);
    assert.equal(context.nextRelease.notes, notes);
    assert.ok(body.startsWith(`### ${category}\n`));
    assert.match(body, /improve match cards.*\/commit\/0123456789abcdef/);
    assert.doesNotMatch(body, /abduk%61birov/);
    if (previous) {
      const range = `v${previous}...v${version}`;
      assert.ok(body.endsWith(`**Full Changelog**: [${range}](https://github.com/abdukabirov/dotawatch/compare/${range})`));
    } else {
      assert.doesNotMatch(body, /Full Changelog/);
    }
  });
}

test('credits a merged PR once and leaves direct commits and ambiguous matches alone', async () => {
  const { creditPullRequests } = await import('../scripts/publish-github-release.mjs');
  const hashes = ['a', 'b', 'c', 'd'].map((char) => char.repeat(40));
  const lines = hashes.map((hash) => `* fix ([${hash.slice(0, 7)}](https://github.com/abduk%61birov/dotawatch/commit/${hash}))`);
  const pr = {
    number: 42, user: { login: 'contributor' }, merged_at: '2026-01-01',
    base: { ref: 'master', repo: { full_name: 'abdukabirov/dotawatch' } },
  };
  const results = [[pr], [pr], [], [pr, { ...pr, number: 43 }]];
  const notes = await creditPullRequests(lines.join('\n'), async (hash) => results[hashes.indexOf(hash)]);
  lines[0] += ' · [#42](https://github.com/abdukabirov/dotawatch/pull/42) by @contributor';
  assert.equal(notes, lines.join('\n'));
});
