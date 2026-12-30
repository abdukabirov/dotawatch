import { publish as publishToGitHub } from '@semantic-release/github';

export { addChannel, fail, success, verifyConditions } from '@semantic-release/github';

const repository = 'abdukabirov/dotawatch';
const commitLink = /https:\/\/github\.com\/abduk(?:a|%61)birov\/dotawatch\/commit\/([a-f0-9]{40})\)/i;

export async function creditPullRequests(notes, lookup) {
  const lines = notes.split('\n');
  const credited = new Set();
  for (const [index, line] of lines.entries()) {
    const hash = /^\s*[*-] /.test(line) && commitLink.exec(line)?.[1];
    if (!hash) continue;

    const pulls = await lookup(hash);
    const matches = pulls.filter((pr) => pr.merged_at && pr.base?.repo?.full_name === repository && pr.base.ref === 'master');
    const exact = matches.find((pr) => pr.merge_commit_sha === hash);
    const pr = exact ?? (matches.length === 1 ? matches[0] : undefined);
    if (!Number.isSafeInteger(pr?.number) || !/^[a-z\d][a-z\d-]*$/i.test(pr.user?.login ?? '') || credited.has(pr.number)) continue;

    credited.add(pr.number);
    lines[index] += ` · [#${pr.number}](https://github.com/${repository}/pull/${pr.number}) by @${pr.user.login}`;
  }
  return lines.join('\n');
}

export async function publish(config, context) {
  const token = context.env.GITHUB_TOKEN || context.env.GH_TOKEN;
  let notes = context.nextRelease.notes ?? '';
  if (token) {
    try {
      notes = await creditPullRequests(notes, async (hash) => {
        const response = await fetch(`https://api.github.com/repos/${repository}/commits/${hash}/pulls`, {
          headers: { Accept: 'application/vnd.github+json', Authorization: `Bearer ${token}` },
          signal: AbortSignal.timeout(5000),
        });
        if (!response.ok) throw new Error(`GitHub returned HTTP ${response.status}`);
        return response.json();
      });
    } catch {
      context.logger.warn('Could not look up pull request authors. Publishing the original release notes.');
    }
  }
  return publishToGitHub(config, { ...context, nextRelease: { ...context.nextRelease, notes } });
}
