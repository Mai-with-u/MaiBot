'use strict';

const ALLOWED_APPROVERS = Object.freeze([
  'DrSmoothl',
  'SengokuCola',
  'BBleae',
  'UnCLAS-Prommer',
  'tcmofashi',
  'A-Dawn',
]);

const ALLOWED_APPROVER_MAP = new Map(
  ALLOWED_APPROVERS.map((login) => [login.toLowerCase(), login]),
);

const PROTECTED_APPROVAL_FILES = Object.freeze([
  '.github/workflows/maintainer-approval.yml',
  '.github/workflows/pr-automation.yml',
  '.github/scripts/maintainer_approval.cjs',
]);

const PROTECTED_APPROVAL_FILE_SET = new Set(PROTECTED_APPROVAL_FILES);
const DECISIVE_STATES = new Set(['APPROVED', 'CHANGES_REQUESTED', 'DISMISSED']);

function sortReviewsChronologically(reviews) {
  const indexed = reviews.map((review, index) => ({ review, index }));
  const allHaveSubmittedAt = indexed.every(
    ({ review }) => typeof review?.submitted_at === 'string' && review.submitted_at.trim() !== '',
  );
  if (!allHaveSubmittedAt) {
    return reviews;
  }
  return indexed
    .sort((a, b) => {
      const timeA = Date.parse(a.review.submitted_at);
      const timeB = Date.parse(b.review.submitted_at);
      if (Number.isFinite(timeA) && Number.isFinite(timeB) && timeA !== timeB) {
        return timeA - timeB;
      }
      const idA = Number(a.review?.id);
      const idB = Number(b.review?.id);
      if (Number.isFinite(idA) && Number.isFinite(idB) && idA !== idB) {
        return idA - idB;
      }
      return a.index - b.index;
    })
    .map(({ review }) => review);
}

function evaluateMaintainerApproval({ authorLogin = '', reviews = [] } = {}) {
  const authorLower = String(authorLogin || '').trim().toLowerCase();
  const latestStateByMaintainer = new Map();

  for (const review of sortReviewsChronologically(Array.isArray(reviews) ? reviews : [])) {
    const rawLogin = String(review?.user?.login || '').trim();
    if (!rawLogin) continue;
    const loginLower = rawLogin.toLowerCase();
    if (authorLower && loginLower === authorLower) continue;

    const canonicalLogin = ALLOWED_APPROVER_MAP.get(loginLower);
    if (!canonicalLogin) continue;

    const state = String(review?.state || '').trim().toUpperCase();
    if (!DECISIVE_STATES.has(state)) continue;

    latestStateByMaintainer.set(canonicalLogin, state);
  }

  const approvedBy = [];
  const changesRequestedBy = [];
  for (const login of ALLOWED_APPROVERS) {
    const state = latestStateByMaintainer.get(login);
    if (state === 'APPROVED') {
      approvedBy.push(login);
    } else if (state === 'CHANGES_REQUESTED') {
      changesRequestedBy.push(login);
    }
  }

  if (changesRequestedBy.length > 0) {
    const reason = `存在未解决的维护者修改请求（${changesRequestedBy.join(', ')}），需重新 Approve 或 Dismiss 后才可合并。`;
    return {
      approved: false,
      approvedBy,
      changesRequestedBy,
      summary: reason,
      reason,
    };
  }

  if (approvedBy.length < 1) {
    const reason = `缺少授权维护者（${ALLOWED_APPROVERS.join(', ')}）中至少 1 人的有效 Approve。`;
    return {
      approved: false,
      approvedBy,
      changesRequestedBy,
      summary: reason,
      reason,
    };
  }

  const summary = `已获得授权维护者审批通过：${approvedBy.join(', ')}`;
  return {
    approved: true,
    approvedBy,
    changesRequestedBy,
    summary,
    reason: '',
  };
}

function normalizeRepoPath(filePath) {
  return String(filePath || '')
    .replace(/\\/g, '/')
    .replace(/^(\.\/|\/)+/, '');
}

function evaluateApprovalPolicyIntegrity(files = []) {
  const touchedSet = new Set();
  for (const file of Array.isArray(files) ? files : []) {
    for (const candidate of [file?.filename, file?.previous_filename]) {
      const normalized = normalizeRepoPath(candidate);
      if (normalized && PROTECTED_APPROVAL_FILE_SET.has(normalized)) {
        touchedSet.add(normalized);
      }
    }
  }

  const touchedProtectedFiles = Array.from(touchedSet);
  if (touchedProtectedFiles.length > 0) {
    return {
      passed: false,
      touchedProtectedFiles,
      description: `PR 修改了受保护的审批门禁文件（${touchedProtectedFiles.join(', ')}），禁止通过普通 PR 流程自改门禁。`,
    };
  }

  return {
    passed: true,
    touchedProtectedFiles: [],
    description: '审批门禁配置与校验脚本未被篡改',
  };
}

module.exports = {
  ALLOWED_APPROVERS,
  ALLOWED_APPROVER_MAP,
  PROTECTED_APPROVAL_FILES,
  evaluateMaintainerApproval,
  evaluateApprovalPolicyIntegrity,
};
