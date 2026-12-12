'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { test } = require('node:test');

const {
  ALLOWED_APPROVERS,
  PROTECTED_APPROVAL_FILES,
  evaluateMaintainerApproval,
  evaluateApprovalPolicyIntegrity,
} = require('./maintainer_approval.cjs');

test('rejects when there are no reviews', () => {
  const result = evaluateMaintainerApproval({ authorLogin: 'contributor', reviews: [] });
  assert.equal(result.approved, false);
  assert.deepEqual(result.approvedBy, []);
  assert.deepEqual(result.changesRequestedBy, []);
  for (const login of ALLOWED_APPROVERS) {
    assert.match(result.reason, new RegExp(login));
  }
});

test('rejects approvals from non-whitelisted collaborators', () => {
  const result = evaluateMaintainerApproval({
    authorLogin: 'contributor',
    reviews: [
      { id: 1, user: { login: 'KX76' }, state: 'APPROVED', submitted_at: '2026-12-09T01:00:00Z' },
      { id: 2, user: { login: 'someone-else' }, state: 'APPROVED', submitted_at: '2026-12-09T02:00:00Z' },
    ],
  });
  assert.equal(result.approved, false);
  assert.deepEqual(result.approvedBy, []);
});

test('approves when any whitelisted maintainer approves (case-insensitive)', () => {
  for (const reviewer of ['tcmofashi', 'a-dawn', 'DRSMOOTHL', 'SengokuCola', 'BBleae', 'UnCLAS-Prommer']) {
    const result = evaluateMaintainerApproval({
      authorLogin: 'contributor',
      reviews: [{ id: 1, user: { login: reviewer }, state: 'APPROVED', submitted_at: '2026-12-09T01:00:00Z' }],
    });
    assert.equal(result.approved, true);
    assert.equal(result.approvedBy.length, 1);
  }
});

test('follow-up COMMENTED review from same maintainer does not revoke prior approval', () => {
  const result = evaluateMaintainerApproval({
    authorLogin: 'contributor',
    reviews: [
      { id: 1, user: { login: 'tcmofashi' }, state: 'APPROVED', submitted_at: '2026-12-09T01:00:00Z' },
      { id: 2, user: { login: 'tcmofashi' }, state: 'COMMENTED', submitted_at: '2026-12-09T02:00:00Z' },
    ],
  });
  assert.equal(result.approved, true);
  assert.deepEqual(result.approvedBy, ['tcmofashi']);
});

test('DISMISSED revokes approval and subsequent APPROVED restores it', () => {
  const dismissed = evaluateMaintainerApproval({
    authorLogin: 'contributor',
    reviews: [
      { id: 1, user: { login: 'A-Dawn' }, state: 'APPROVED', submitted_at: '2026-12-09T01:00:00Z' },
      { id: 2, user: { login: 'A-Dawn' }, state: 'DISMISSED', submitted_at: '2026-12-09T02:00:00Z' },
    ],
  });
  assert.equal(dismissed.approved, false);
  assert.deepEqual(dismissed.approvedBy, []);

  const reApproved = evaluateMaintainerApproval({
    authorLogin: 'contributor',
    reviews: [
      { id: 2, user: { login: 'A-Dawn' }, state: 'DISMISSED', submitted_at: '2026-12-09T02:00:00Z' },
      { id: 1, user: { login: 'A-Dawn' }, state: 'APPROVED', submitted_at: '2026-12-09T01:00:00Z' },
      { id: 3, user: { login: 'A-Dawn' }, state: 'APPROVED', submitted_at: '2026-12-09T03:00:00Z' },
    ],
  });
  assert.equal(reApproved.approved, true);
  assert.deepEqual(reApproved.approvedBy, ['A-Dawn']);
});

test('unresolved CHANGES_REQUESTED blocks even if another maintainer approved', () => {
  const blocked = evaluateMaintainerApproval({
    authorLogin: 'contributor',
    reviews: [
      { id: 1, user: { login: 'DrSmoothl' }, state: 'APPROVED', submitted_at: '2026-12-09T01:00:00Z' },
      { id: 2, user: { login: 'SengokuCola' }, state: 'CHANGES_REQUESTED', submitted_at: '2026-12-09T02:00:00Z' },
    ],
  });
  assert.equal(blocked.approved, false);
  assert.deepEqual(blocked.changesRequestedBy, ['SengokuCola']);

  const clearedByDismiss = evaluateMaintainerApproval({
    authorLogin: 'contributor',
    reviews: [
      { id: 1, user: { login: 'DrSmoothl' }, state: 'APPROVED', submitted_at: '2026-12-09T01:00:00Z' },
      { id: 2, user: { login: 'SengokuCola' }, state: 'CHANGES_REQUESTED', submitted_at: '2026-12-09T02:00:00Z' },
      { id: 3, user: { login: 'SengokuCola' }, state: 'DISMISSED', submitted_at: '2026-12-09T03:00:00Z' },
    ],
  });
  assert.equal(clearedByDismiss.approved, true);
});

test('ignores self-approval even when PR author is a whitelisted maintainer', () => {
  const result = evaluateMaintainerApproval({
    authorLogin: 'DrSmoothl',
    reviews: [{ id: 1, user: { login: 'drsmoothl' }, state: 'APPROVED', submitted_at: '2026-12-09T01:00:00Z' }],
  });
  assert.equal(result.approved, false);
  assert.deepEqual(result.approvedBy, []);
});

test('evaluateApprovalPolicyIntegrity passes on normal files and fails when protected gate files change', () => {
  assert.deepEqual(
    evaluateApprovalPolicyIntegrity([
      { filename: 'src/chat/bot.py' },
      { filename: '.github/labeler.yml' },
    ]),
    {
      passed: true,
      touchedProtectedFiles: [],
      description: '审批门禁配置与校验脚本未被篡改',
    },
  );

  for (const protectedPath of PROTECTED_APPROVAL_FILES) {
    const edited = evaluateApprovalPolicyIntegrity([{ filename: `./${protectedPath}` }]);
    assert.equal(edited.passed, false);
    assert.deepEqual(edited.touchedProtectedFiles, [protectedPath]);

    const renamedAway = evaluateApprovalPolicyIntegrity([
      { filename: '.github/scripts/moved.cjs', previous_filename: protectedPath },
    ]);
    assert.equal(renamedAway.passed, false);
    assert.deepEqual(renamedAway.touchedProtectedFiles, [protectedPath]);
  }
});

test('approval automation loads the protected scripts from trusted revisions', () => {
  assert.deepEqual(PROTECTED_APPROVAL_FILES, [
    '.github/workflows/maintainer-approval.yml',
    '.github/workflows/pr-automation.yml',
    '.github/scripts/maintainer_approval.cjs',
  ]);
  for (const [workflow, ref] of [
    ['maintainer-approval', 'github.event.pull_request.base.sha'],
    ['pr-automation', 'github.sha'],
  ]) {
    const source = readFileSync(resolve(__dirname, `../workflows/${workflow}.yml`), 'utf8');
    const checkouts = source.split(/(?=^      - (?:name:|uses:))/m).filter(step => step.includes('uses: actions/checkout@'));
    assert.ok(checkouts.length > 0);
    for (const checkout of checkouts) {
      assert.match(checkout, /uses: actions\/checkout@[0-9a-f]{40} # v/);
      assert.ok(checkout.includes('ref: ${{ ' + ref + ' }}'));
      assert.ok(checkout.includes('persist-credentials: false'));
      assert.ok(checkout.includes('sparse-checkout:'));
    }
  }
});
