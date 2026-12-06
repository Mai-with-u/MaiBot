'use strict';

const COMMENT_MARKER = '<!-- maibot-pr-guard -->';

const PRIVILEGED_ASSOCIATIONS = new Set(['OWNER', 'MEMBER', 'COLLABORATOR']);
const NEW_EXTERNAL_ASSOCIATIONS = new Set(['FIRST_TIMER', 'FIRST_TIME_CONTRIBUTOR', 'NONE']);
const TRUSTED_BOT_LOGINS = new Set([
  'github-actions[bot]',
  'dependabot[bot]',
  'renovate[bot]',
  'crowdin-bot',
]);
const AUTOMATED_FARM_BRANCH_RE =
  /^(?:contribot\/|auto\/issue-|octo\/|ai-auto\/|bot-pr\/|swe-agent\/|sweep\/)/i;
const MAX_OPEN_PRS_FOR_NEW_EXTERNAL = 2;

const PLACEHOLDER_TEXT_SET = new Set([
  '',
  '无',
  '暂无',
  '略',
  '同上',
  'none',
  'n/a',
  'na',
  'null',
  'todo',
  'tbd',
  '-',
  '--',
  '...',
]);

function normalizeText(raw) {
  return String(raw || '').replace(/\r\n/g, '\n');
}

function stripHtmlComments(text) {
  return text.replace(/<!--[\s\S]*?-->/g, '');
}

function isMeaningfulValue(raw) {
  const cleaned = stripHtmlComments(String(raw || ''))
    .replace(/^[`"'*_:\-：\s。\.]+|[`"'*_:\-：\s。\.]+$/g, '')
    .trim();
  if (!cleaned) {
    return false;
  }
  return !PLACEHOLDER_TEXT_SET.has(cleaned.toLowerCase());
}

function isTrustedAutomatedPr(pr) {
  const sameRepo = pr.headRepoFullName && pr.repoFullName && pr.headRepoFullName === pr.repoFullName;
  const login = String(pr.authorLogin || '').toLowerCase();

  if (TRUSTED_BOT_LOGINS.has(login)) {
    return true;
  }
  if (sameRepo && /^release\/\d+\.\d+\.\d+$/.test(String(pr.headRef || ''))) {
    return true;
  }
  if (sameRepo && /^l10n_/i.test(String(pr.headRef || ''))) {
    return true;
  }
  return false;
}

function parseAiDisclosure(body) {
  const lines = stripHtmlComments(body).split('\n');
  const selected = [];
  const options = [
    { key: 'none', pattern: /^\s*[-*]\s*\[([xX])\]\s*未使用\s*AI\b/i },
    { key: 'assisted', pattern: /^\s*[-*]\s*\[([xX])\]\s*AI\s*辅助/i },
    { key: 'led', pattern: /^\s*[-*]\s*\[([xX])\]\s*AI\s*主导/i },
  ];

  for (const line of lines) {
    for (const option of options) {
      if (option.pattern.test(line)) {
        selected.push(option.key);
      }
    }
  }

  let note = '';
  const noteRegex =
    /^[\s>-]*\*{0,2}AI\s*工具与核验说明\*{0,2}(?:[（(][^）)]*[）)])?\s*[:：]\s*(.*)$/i;
  for (let i = 0; i < lines.length; i += 1) {
    const match = lines[i].match(noteRegex);
    if (match) {
      const chunks = [match[1]];
      for (let j = i + 1; j < lines.length; j += 1) {
        const nextLine = lines[j];
        if (/^(?:#{1,6}\s|-\s*\[[ xX]\]|-\s*\*\*)/.test(nextLine)) {
          break;
        }
        chunks.push(nextLine);
      }
      note = chunks.join('\n').trim();
      break;
    }
  }

  return { selected, note };
}

function extractLabeledField(body, labelPattern) {
  const lines = stripHtmlComments(body).split('\n');
  const matcher = new RegExp(`^[\\s>-]*\\*{0,2}${labelPattern}\\*{0,2}(?:[（(][^）)]*[）)])?\\s*[:：]\\s*(.*)$`, 'i');
  for (let i = 0; i < lines.length; i += 1) {
    const match = lines[i].match(matcher);
    if (match) {
      const chunks = [match[1]];
      for (let j = i + 1; j < lines.length; j += 1) {
        const nextLine = lines[j];
        if (/^(?:#{1,6}\s|-\s*\[[ xX]\]|-\s*\*\*)/.test(nextLine)) {
          break;
        }
        chunks.push(nextLine);
      }
      return chunks.join('\n').trim();
    }
  }
  return '';
}

function buildComment({ action, reasons, isDraft }) {
  const lines = [COMMENT_MARKER];
  if (action === 'close') {
    lines.push('### ⛔ PR 已被自动关闭');
    lines.push('');
    lines.push('感谢关注 MaiBot，但本 PR 触发了以下仓库准入规则：');
    lines.push('');
    for (const reason of reasons) {
      lines.push(`- ${reason}`);
    }
    lines.push('');
    lines.push('请按上述说明调整后重新提交到 **`dev`** 分支。');
  } else {
    lines.push('### ⚠️ PR 守卫检查未通过（需要补充信息）');
    lines.push('');
    if (isDraft) {
      lines.push('> 当前 PR 为 Draft 状态，请在转为 Ready for review 之前补齐以下信息：');
      lines.push('');
    } else {
      lines.push('请直接编辑本 PR 描述补齐以下必填项，保存后系统会自动重新校验：');
      lines.push('');
    }
    for (const reason of reasons) {
      lines.push(`- ${reason}`);
    }
    lines.push('');
    lines.push('提示：请在对应复选框中将 `[ ]` 改为 `[x]`，并保留模板中的字段标题。');
  }
  return lines.join('\n');
}

function buildResolvedComment() {
  return [
    COMMENT_MARKER,
    '### ✅ PR 守卫检查已通过',
    '',
    '已完成基础规范与 AI 使用程度披露校验，感谢配合！',
  ].join('\n');
}

function evaluatePullRequest(pr) {
  if (isTrustedAutomatedPr(pr)) {
    return {
      action: 'pass',
      status: 'success',
      shouldComment: false,
      reasons: [],
      commentBody: '',
      resolvedCommentBody: buildResolvedComment(),
    };
  }

  const isPrivileged = PRIVILEGED_ASSOCIATIONS.has(String(pr.authorAssociation || '').toUpperCase());
  const baseRef = String(pr.baseRef || '');
  const headRef = String(pr.headRef || '');
  const body = normalizeText(pr.body);

  // 1. 仅针对外部贡献者的硬性准入规则（直接关闭）
  if (!isPrivileged) {
    const closeReasons = [];
    if (baseRef === 'main') {
      closeReasons.push(
        '`main` 分支仅用于正式发版，不接受外部 PR；请将目标分支改为 **`dev`** 后重新提交。',
      );
    }
    if (AUTOMATED_FARM_BRANCH_RE.test(headRef)) {
      closeReasons.push(
        `检测到疑似全自动刷单分支名 \`${headRef}\`；本仓库不接受无人值守的自动化 AI 扫单 PR，请由人工理解、审查并实测后按模板提交。`,
      );
    }
    if (
      NEW_EXTERNAL_ASSOCIATIONS.has(String(pr.authorAssociation || '').toUpperCase()) &&
      Number(pr.openPrCountByAuthor || 0) > MAX_OPEN_PRS_FOR_NEW_EXTERNAL
    ) {
      closeReasons.push(
        `首次外部贡献者同时打开的 Open PR 数量上限为 **${MAX_OPEN_PRS_FOR_NEW_EXTERNAL}** 个（当前已有 ${pr.openPrCountByAuthor} 个），请先完成现有 PR 的评审与合并后再提交新 PR。`,
      );
    }

    if (closeReasons.length > 0) {
      return {
        action: 'close',
        status: 'failure',
        shouldComment: true,
        reasons: closeReasons,
        commentBody: buildComment({ action: 'close', reasons: closeReasons, isDraft: Boolean(pr.isDraft) }),
        resolvedCommentBody: buildResolvedComment(),
      };
    }
  }

  // 2. PR 描述与强制 AI 使用程度披露检查（不关闭，标红阻断合并，允许编辑后自动转绿）
  const failReasons = [];
  const ai = parseAiDisclosure(body);

  if (ai.selected.length === 0) {
    failReasons.push(
      '必须披露 **AI 使用程度**：请在「AI 使用程度披露」中单选勾选 `未使用 AI`、`AI 辅助` 或 `AI 主导` 之一。',
    );
  } else if (ai.selected.length > 1) {
    failReasons.push(
      '**AI 使用程度披露**为单选项，当前勾选了多项，请只保留最符合实际情况的一项。',
    );
  } else if ((ai.selected[0] === 'assisted' || ai.selected[0] === 'led') && !isMeaningfulValue(ai.note)) {
    failReasons.push(
      '已勾选 AI 辅助 / AI 主导，请补全 **AI 工具与核验说明**（写明所用 AI 工具及人工审查、本地实测方式，不能留空或仅写“无”）。',
    );
  }

  // 外部贡献者需完整遵守 PR 模板的其他必填项
  if (!isPrivileged) {
    const visibleBody = stripHtmlComments(body);
    const hasTestingConfirm =
      /^\s*[-*]\s*\[[xX]\]\s*(?:我已本地运行相关测试或完成实测验证|本次更新是否经过测试)/m.test(visibleBody);
    if (!hasTestingConfirm) {
      failReasons.push('请完成本地测试或实测验证，并勾选 **本地测试 / 验证确认** 项。');
    }

    const summary = extractLabeledField(body, '本次更新的内容和目的');
    if (!isMeaningfulValue(summary)) {
      failReasons.push('请按模板填写 **本次更新的内容和目的**（不要清空 PR 模板）。');
    }

    const isFeaturePr = /^\s*[-*]\s*\[[xX]\]\s*(?:功能新增|本次更新类型为：功能新增)/m.test(visibleBody);
    if (isFeaturePr) {
      const hasLinkedIssue = /(?:(?<![0-9a-fA-F])#\d{1,5}(?![0-9a-fA-F])|\/issues\/\d+)/.test(visibleBody);
      if (!hasLinkedIssue) {
        failReasons.push(
          '勾选了 **功能新增**，请先在 Issue 中讨论确认并在 PR 描述中关联对应 Issue（例如 `Close #123`）。',
        );
      }
    }
  }

  if (failReasons.length > 0) {
    return {
      action: 'fail',
      status: 'failure',
      shouldComment: true,
      reasons: failReasons,
      commentBody: buildComment({ action: 'fail', reasons: failReasons, isDraft: Boolean(pr.isDraft) }),
      resolvedCommentBody: buildResolvedComment(),
    };
  }

  return {
    action: 'pass',
    status: 'success',
    shouldComment: false,
    reasons: [],
    commentBody: '',
    resolvedCommentBody: buildResolvedComment(),
  };
}

module.exports = {
  COMMENT_MARKER,
  evaluatePullRequest,
};
