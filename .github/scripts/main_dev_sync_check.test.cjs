'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

const {
  RELEASE_META_FILES,
  parseRawEntries,
  isPatchAlreadyInDev,
  isCommitSyncedToDev,
} = require('./main_dev_sync_check.cjs');

function git(cwd, ...args) {
  return execFileSync('git', args, { cwd, encoding: 'utf8' }).trim();
}

function writeFiles(repoDir, files) {
  for (const [relPath, content] of Object.entries(files)) {
    const absPath = path.join(repoDir, relPath);
    fs.mkdirSync(path.dirname(absPath), { recursive: true });
    fs.writeFileSync(absPath, content, 'utf8');
  }
}

function commitFiles(repoDir, files, message) {
  writeFiles(repoDir, files);
  git(repoDir, 'add', ...Object.keys(files));
  git(repoDir, 'commit', '-m', message);
  return git(repoDir, 'rev-parse', 'HEAD');
}

function withTempRepo(fn) {
  const repoDir = fs.mkdtempSync(path.join(os.tmpdir(), 'maibot-sync-check-'));
  try {
    git(repoDir, 'init', '-b', 'main');
    git(repoDir, 'config', 'user.name', 'Test User');
    git(repoDir, 'config', 'user.email', 'test@example.com');
    commitFiles(
      repoDir,
      {
        'a.txt': 'line1\nline2\nline3\nline4\nline5\nline6\n',
        'b.txt': 'alpha\nbeta\ngamma\n',
        'docs/guide.md': 'initial guide\n',
      },
      'chore: initial commit',
    );
    git(repoDir, 'checkout', '-b', 'dev');
    return fn(repoDir);
  } finally {
    fs.rmSync(repoDir, { recursive: true, force: true });
  }
}

test('parseRawEntries parses NUL-delimited raw records and preserves filenames', () => {
  const blobA = '1'.repeat(40);
  const blobB = '2'.repeat(40);
  const zero = '0'.repeat(40);
  const payload = [
    `:100644 100644 ${blobA} ${blobB} M`,
    'path with spaces.txt',
    `:100644 000000 ${blobB} ${zero} D`,
    'deleted.txt',
    '',
  ].join('\0');

  assert.deepEqual(parseRawEntries(payload), [
    {
      oldMode: '100644',
      newMode: '100644',
      oldBlob: blobA,
      newBlob: blobB,
      status: 'M',
      filepath: 'path with spaces.txt',
    },
    {
      oldMode: '100644',
      newMode: '000000',
      oldBlob: blobB,
      newBlob: zero,
      status: 'D',
      filepath: 'deleted.txt',
    },
  ]);
});

test('1. exact cherry-pick to dev returns true', () => {
  withTempRepo((repo) => {
    git(repo, 'checkout', 'main');
    const hotfixSha = commitFiles(repo, { 'a.txt': 'line1\nhotfix\nline3\nline4\nline5\nline6\n' }, 'fix: hotfix a');

    git(repo, 'checkout', 'dev');
    git(repo, 'cherry-pick', hotfixSha);

    assert.equal(isPatchAlreadyInDev(hotfixSha, 'dev', { cwd: repo }), true);
    assert.equal(isCommitSyncedToDev(hotfixSha, 'dev', { cwd: repo }), true);
  });
});

test('2. multi-file squashed PR on dev with identical file changes returns true (#2694 vs #2693)', () => {
  withTempRepo((repo) => {
    git(repo, 'checkout', 'main');
    const mainSha = commitFiles(
      repo,
      {
        'a.txt': 'line1\nsynced-a\nline3\nline4\nline5\nline6\n',
        'b.txt': 'alpha\nsynced-b\ngamma\n',
      },
      'ci: hotfix main',
    );

    git(repo, 'checkout', 'dev');
    commitFiles(
      repo,
      {
        'a.txt': 'line1\nsynced-a\nline3\nline4\nline5\nline6\n',
        'b.txt': 'alpha\nsynced-b\ngamma\n',
        'docs/guide.md': 'updated docs alongside sync\n',
      },
      'ci: sync hotfix plus docs (#2693)',
    );

    assert.equal(isPatchAlreadyInDev(mainSha, 'dev', { cwd: repo }), false);
    assert.equal(isCommitSyncedToDev(mainSha, 'dev', { cwd: repo }), true);
  });
});

test('3. multi-file PR on dev followed by later edit to one of the files returns true', () => {
  withTempRepo((repo) => {
    git(repo, 'checkout', 'main');
    const mainSha = commitFiles(
      repo,
      {
        'a.txt': 'line1\nsynced-a\nline3\nline4\nline5\nline6\n',
        'b.txt': 'alpha\nsynced-b\ngamma\n',
      },
      'ci: hotfix main',
    );

    git(repo, 'checkout', 'dev');
    commitFiles(
      repo,
      {
        'a.txt': 'line1\nsynced-a\nline3\nline4\nline5\nline6\n',
        'b.txt': 'alpha\nsynced-b\ngamma\n',
        'docs/guide.md': 'updated docs alongside sync\n',
      },
      'ci: sync hotfix plus docs',
    );
    commitFiles(repo, { 'a.txt': 'line1\nsynced-a\nline3\nlater-dev-edit\nline5\nline6\n' }, 'feat: later dev change');

    assert.equal(isCommitSyncedToDev(mainSha, 'dev', { cwd: repo }), true);
  });
});

test('4. diverged lines in same file with identical per-file hunk in multi-file dev PR returns true', () => {
  withTempRepo((repo) => {
    git(repo, 'checkout', 'dev');
    commitFiles(
      repo,
      {
        'a.txt': 'line1\nline2\nline3\nline4\nline5\ndev-only-tail\n',
      },
      'feat: dev change at bottom of a.txt',
    );

    git(repo, 'checkout', 'main');
    const mainSha = commitFiles(
      repo,
      {
        'a.txt': 'main-top-change\nline2\nline3\nline4\nline5\nline6\n',
      },
      'fix: hotfix top of a.txt',
    );

    git(repo, 'checkout', 'dev');
    commitFiles(
      repo,
      {
        'a.txt': 'main-top-change\nline2\nline3\nline4\nline5\ndev-only-tail\n',
        'docs/guide.md': 'unrelated doc tweak in same PR\n',
      },
      'fix: cherry-pick hotfix hunk inside larger PR',
    );

    assert.equal(isPatchAlreadyInDev(mainSha, 'dev', { cwd: repo }), false);
    assert.equal(isCommitSyncedToDev(mainSha, 'dev', { cwd: repo }), true);
  });
});

test('5. partial sync (only 1 of 2 modified files synced to dev) returns false', () => {
  withTempRepo((repo) => {
    git(repo, 'checkout', 'main');
    const mainSha = commitFiles(
      repo,
      {
        'a.txt': 'line1\nsynced-a\nline3\nline4\nline5\nline6\n',
        'b.txt': 'alpha\nunsynced-b\ngamma\n',
      },
      'fix: two files',
    );

    git(repo, 'checkout', 'dev');
    commitFiles(repo, { 'a.txt': 'line1\nsynced-a\nline3\nline4\nline5\nline6\n' }, 'fix: only a');

    assert.equal(isCommitSyncedToDev(mainSha, 'dev', { cwd: repo }), false);
  });
});

test('6. unsynced hotfix on main returns false', () => {
  withTempRepo((repo) => {
    git(repo, 'checkout', 'main');
    const mainSha = commitFiles(repo, { 'a.txt': 'line1\nonly-on-main\nline3\nline4\nline5\nline6\n' }, 'fix: main only');

    git(repo, 'checkout', 'dev');
    commitFiles(repo, { 'docs/guide.md': 'unrelated dev change\n' }, 'docs: dev change');

    assert.equal(isCommitSyncedToDev(mainSha, 'dev', { cwd: repo }), false);
  });
});

test('7. file deletion on main matches deletion in dev and detects missing deletion', () => {
  withTempRepo((repo) => {
    git(repo, 'checkout', 'main');
    git(repo, 'rm', 'b.txt');
    git(repo, 'commit', '-m', 'chore: remove b.txt');
    const deleteSha = git(repo, 'rev-parse', 'HEAD');

    git(repo, 'checkout', 'dev');
    assert.equal(isCommitSyncedToDev(deleteSha, 'dev', { cwd: repo }), false);

    git(repo, 'rm', 'b.txt');
    commitFiles(repo, { 'docs/guide.md': 'deleted b alongside docs\n' }, 'chore: sync deletion with docs');
    assert.equal(isCommitSyncedToDev(deleteSha, 'dev', { cwd: repo }), true);
  });
});

test('8. ignoreFiles ignores release metadata commits', () => {
  withTempRepo((repo) => {
    git(repo, 'checkout', 'main');
    const metaSha = commitFiles(
      repo,
      {
        'pyproject.toml': '[project]\nversion = "1.5.1"\n',
        'changelogs/changelog.md': '# [1.5.1]\n',
      },
      'chore(release): metadata only',
    );

    assert.equal(isCommitSyncedToDev(metaSha, 'dev', { cwd: repo, ignoreFiles: RELEASE_META_FILES }), true);
    assert.equal(isCommitSyncedToDev(metaSha, 'dev', { cwd: repo }), false);
  });
});
