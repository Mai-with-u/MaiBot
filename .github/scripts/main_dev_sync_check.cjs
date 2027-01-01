'use strict';

const { execFileSync } = require('child_process');

const RELEASE_META_FILES = new Set([
  'pyproject.toml',
  'requirements.txt',
  'dashboard/package.json',
  'changelogs/changelog.md',
]);

const RAW_LINE_RE = /^:(\d{6}) (\d{6}) ([0-9a-f]{40}) ([0-9a-f]{40}) ([A-Z])\d*$/;
const LS_TREE_RE = /^(\d{6}) (\S+) ([0-9a-f]{40})\t/;
const GIT_MAX_BUFFER = 32 * 1024 * 1024;

function runGit(args, { cwd, input } = {}) {
  const options = {
    encoding: 'utf8',
    maxBuffer: GIT_MAX_BUFFER,
  };
  if (cwd) {
    options.cwd = cwd;
  }
  if (input !== undefined) {
    options.input = input;
  }
  return execFileSync('git', args, options);
}

function parseRawEntries(rawOutput) {
  const entries = [];
  const tokens = String(rawOutput || '').split('\0');
  for (let i = 0; i < tokens.length; i += 1) {
    const line = tokens[i].trim();
    if (!line) {
      continue;
    }
    const match = line.match(RAW_LINE_RE);
    if (!match) {
      continue;
    }
    const filepath = tokens[i + 1];
    if (filepath === undefined) {
      break;
    }
    i += 1;
    entries.push({
      oldMode: match[1],
      newMode: match[2],
      oldBlob: match[3],
      newBlob: match[4],
      status: match[5],
      filepath,
    });
  }
  return entries;
}

function isPatchAlreadyInDev(sha, devRef = 'origin/dev', options = {}) {
  const cherry = runGit(['cherry', devRef, sha], { cwd: options.cwd }).trim();
  return cherry.startsWith('-');
}

function resolveMergeBase(sha, devRef, cwd) {
  try {
    return runGit(['merge-base', sha, devRef], { cwd }).trim() || null;
  } catch (err) {
    // 无共同祖先（不相关历史）时 exit status 为 1，回退为扫描整个 devRef 历史。
    if (err && err.status === 1) {
      return null;
    }
    throw err;
  }
}

function isFileSyncedAtTip(entry, devRef, cwd) {
  const out = runGit(['ls-tree', '-z', '--full-tree', devRef, '--', entry.filepath], { cwd });
  if (entry.status === 'D') {
    return out === '';
  }
  if (!out) {
    return false;
  }
  const firstToken = out.split('\0')[0] || '';
  const match = firstToken.match(LS_TREE_RE);
  if (!match) {
    return false;
  }
  return match[1] === entry.newMode && match[3] === entry.newBlob;
}

function isFileSyncedInHistoryBlobs(entry, historyRange, cwd) {
  const out = runGit(
    ['log', '-m', '--first-parent', '--raw', '--no-renames', '--abbrev=40', '-z', '--format=', historyRange, '--', entry.filepath],
    { cwd },
  );
  const historyEntries = parseRawEntries(out);
  if (entry.status === 'D') {
    return historyEntries.some(
      (item) => item.filepath === entry.filepath && item.status === 'D' && item.oldBlob === entry.oldBlob,
    );
  }
  return historyEntries.some(
    (item) => item.filepath === entry.filepath && item.newMode === entry.newMode && item.newBlob === entry.newBlob,
  );
}

function isFileSyncedByPatchId(sha, entry, historyRange, cwd) {
  const diff = runGit(
    ['diff-tree', '-p', '--no-commit-id', '-m', '--first-parent', '--root', '--no-ext-diff', '--no-textconv', sha, '--', entry.filepath],
    { cwd },
  );
  if (!diff.trim()) {
    return false;
  }
  const targetPatchOut = runGit(['patch-id', '--stable'], { cwd, input: diff }).trim();
  const targetPatchId = targetPatchOut.split(/\s+/)[0];
  if (!targetPatchId) {
    return false;
  }
  const historyLog = runGit(
    ['log', '-p', '-m', '--first-parent', '--no-ext-diff', '--no-textconv', '--format=commit %H', historyRange, '--', entry.filepath],
    { cwd },
  );
  if (!historyLog.trim()) {
    return false;
  }
  const historyPatchIds = runGit(['patch-id', '--stable'], { cwd, input: historyLog });
  const prefix = `${targetPatchId} `;
  return historyPatchIds.split('\n').some((line) => line.startsWith(prefix));
}

function isEntrySyncedToDev(sha, entry, devRef, historyRange, cwd) {
  return (
    isFileSyncedAtTip(entry, devRef, cwd) ||
    isFileSyncedInHistoryBlobs(entry, historyRange, cwd) ||
    isFileSyncedByPatchId(sha, entry, historyRange, cwd)
  );
}

function isCommitSyncedToDev(sha, devRef = 'origin/dev', options = {}) {
  const { cwd, ignoreFiles } = options;

  if (isPatchAlreadyInDev(sha, devRef, { cwd })) {
    return true;
  }

  const rawOut = runGit(
    ['diff-tree', '--no-commit-id', '--raw', '--no-renames', '--abbrev=40', '-r', '-m', '--first-parent', '--root', '-z', sha],
    { cwd },
  );
  const allEntries = parseRawEntries(rawOut);
  const entries = ignoreFiles ? allEntries.filter((entry) => !ignoreFiles.has(entry.filepath)) : allEntries;

  if (entries.length === 0) {
    return true;
  }

  const mergeBase = resolveMergeBase(sha, devRef, cwd);
  const historyRange = mergeBase ? `${mergeBase}..${devRef}` : devRef;

  for (const entry of entries) {
    if (!isEntrySyncedToDev(sha, entry, devRef, historyRange, cwd)) {
      return false;
    }
  }
  return true;
}

module.exports = {
  RELEASE_META_FILES,
  parseRawEntries,
  isPatchAlreadyInDev,
  isCommitSyncedToDev,
};
