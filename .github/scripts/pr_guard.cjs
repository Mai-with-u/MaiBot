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
const MAX_OPEN_PRS_FOR_EXTERNAL = 5;
const NEEDS_VERIFICATION_LABEL = 'needs-human-verification';
const LARGE_UNTESTED_LINE_THRESHOLD = 250;
const FIRST_TIME_MAX_SUBSYSTEMS = 5;

const FROZEN_MIGRATION_PATH = 'src/config/legacy_migration.py';
const A_MEMORIX_PREFIX = 'src/A_memorix/';
const CROWDIN_TARGET_LOCALE_RE = /^locales\/(?!zh-CN\/)/;
const CROWDIN_DASHBOARD_TARGET_RE = /^dashboard\/src\/i18n\/locales\/(?!zh\.json$)[^/]+\.json$/;
const CORE_CODE_PATH_RE = /^(?:src|dashboard\/src)\//;
const TEST_FILE_PATH_RE = /^(?:pytests|tests)\/|(?:\.test\.|\.spec\.|_test\.py$|test_[^/]+\.py$)/;
const SRC_SUBSYSTEM_RE = /^src\/([^/]+)\//;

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
        if (/^(?:#{1,6}\s|[-*]\s*\[[ xX]\]|[-*]\s*\*\*)/.test(nextLine)) {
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
        if (/^(?:#{1,6}\s|[-*]\s*\[[ xX]\]|[-*]\s*\*\*)/.test(nextLine)) {
          break;
        }
        chunks.push(nextLine);
      }
      return chunks.join('\n').trim();
    }
  }
  return '';
}

function buildComment({ action, reasons, advisoryReasons = [], isDraft }) {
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
  } else if (action === 'pass' && advisoryReasons.length > 0) {
    lines.push('### ✅ PR 守卫检查已通过（已标记需重点人工核验）');
    lines.push('');
    lines.push('基础规范与 AI 披露已通过，但以下变更特征触发了维护者重点核验标记（不阻断 CI，不自动关闭）：');
    lines.push('');
    for (const reason of advisoryReasons) {
      lines.push(`- ${reason}`);
    }
    lines.push('');
    lines.push('补充相应测试或本地验证记录后，本标记会在下次同步时自动移除。');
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
    if (advisoryReasons.length > 0) {
      lines.push('');
      lines.push('#### 🔍 额外人工核验提示');
      lines.push('');
      for (const reason of advisoryReasons) {
        lines.push(`- ${reason}`);
      }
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
      advisoryReasons: [],
      addLabels: [],
      removeLabels: [],
      commentBody: '',
      resolvedCommentBody: buildResolvedComment(),
    };
  }

  const association = String(pr.authorAssociation || '').toUpperCase();
  const isPrivileged = PRIVILEGED_ASSOCIATIONS.has(association);
  const baseRef = String(pr.baseRef || '');
  const headRef = String(pr.headRef || '');
  const body = normalizeText(pr.body);
  const files = Array.isArray(pr.files) ? pr.files : [];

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
    const openPrCount = Number(pr.openPrCountByAuthor || 0);
    if (NEW_EXTERNAL_ASSOCIATIONS.has(association)) {
      if (openPrCount > MAX_OPEN_PRS_FOR_NEW_EXTERNAL) {
        closeReasons.push(
          `首次外部贡献者同时打开的 Open PR 数量上限为 **${MAX_OPEN_PRS_FOR_NEW_EXTERNAL}** 个（当前已有 ${openPrCount} 个），请先完成现有 PR 的评审与合并后再提交新 PR。`,
        );
      }
    } else if (openPrCount > MAX_OPEN_PRS_FOR_EXTERNAL) {
      closeReasons.push(
        `外部贡献者同时打开的 Open PR 数量上限为 **${MAX_OPEN_PRS_FOR_EXTERNAL}** 个（当前已有 ${openPrCount} 个），请先完成现有 PR 的评审与合并后再提交新 PR。`,
      );
    }

    if (closeReasons.length > 0) {
      return {
        action: 'close',
        status: 'failure',
        shouldComment: true,
        reasons: closeReasons,
        advisoryReasons: [],
        addLabels: [],
        removeLabels: [],
        commentBody: buildComment({ action: 'close', reasons: closeReasons, isDraft: Boolean(pr.isDraft) }),
        resolvedCommentBody: buildResolvedComment(),
      };
    }
  }

  // 2. PR 描述与强制 AI 使用程度披露检查（不关闭，标红阻断合并，允许编辑后自动转绿）
  const failReasons = [];
  const advisoryReasons = [];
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

  // 外部贡献者需完整遵守 PR 模板、受保护路径与第二层启发式核验规则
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

    if (files.length > 0) {
      const touchedPaths = [];
      for (const file of files) {
        if (file?.filename) touchedPaths.push(String(file.filename));
        if (file?.previous_filename) touchedPaths.push(String(file.previous_filename));
      }

      // 2a. 禁止修改或重命名冻结迁移文件
      if (touchedPaths.includes(FROZEN_MIGRATION_PATH)) {
        failReasons.push(
          `禁止修改历史迁移文件 \`${FROZEN_MIGRATION_PATH}\`（该文件已冻结，请撤销对该文件的改动）。`,
        );
      }

      // 2b. 修改/移动 src/A_memorix/ 必须勾选 MODIFICATION_POLICY.md 确认项
      const touchesMemorix = touchedPaths.some((name) => name.startsWith(A_MEMORIX_PREFIX));
      if (touchesMemorix) {
        const confirmedPolicy = /^\s*[-*]\s*\[[xX]\][^\n]*MODIFICATION_POLICY\.md/m.test(visibleBody);
        if (!confirmedPolicy) {
          failReasons.push(
            '检测到修改了 `src/A_memorix/` 上游同步目录，请先阅读 `src/A_memorix/MODIFICATION_POLICY.md` 并在 PR 模板中勾选对应确认项。',
          );
        }
      }

      // 2c. 禁止外部 PR 直接修改或重命名 Crowdin 托管的非源语言翻译文件
      const crowdinTargets = touchedPaths.filter(
        (name) => CROWDIN_TARGET_LOCALE_RE.test(name) || CROWDIN_DASHBOARD_TARGET_RE.test(name),
      );
      if (crowdinTargets.length > 0) {
        failReasons.push(
          `检测到直接修改了 Crowdin 托管的非源语言翻译文件（如 \`${crowdinTargets[0]}\`）；常规翻译请仅修改 \`locales/zh-CN/\` 或 \`dashboard/src/i18n/locales/zh.json\` 并由 Crowdin 回流（详见 \`docs/i18n.md\`）。`,
        );
      }

      // 3. 第二层软性启发式提示（仅贴标签并提醒维护者人工核验，不阻断 CI、不自动关闭）
      let coreChangedLines = 0;
      let hasTestChanges = false;
      const srcSubsystems = new Set();

      for (const file of files) {
        const name = String(file?.filename || '');
        const churn = Number(file?.additions || 0) + Number(file?.deletions || 0);
        if (CORE_CODE_PATH_RE.test(name)) {
          coreChangedLines += churn;
        }
        if (TEST_FILE_PATH_RE.test(name)) {
          hasTestChanges = true;
        }
        const subsystemMatch = name.match(SRC_SUBSYSTEM_RE);
        if (subsystemMatch) {
          srcSubsystems.add(subsystemMatch[1]);
        }
      }

      const verifyField = extractLabeledField(body, '本地测试\\s*/\\s*验证方式与结果');
      if (
        coreChangedLines > LARGE_UNTESTED_LINE_THRESHOLD &&
        !hasTestChanges &&
        !isMeaningfulValue(verifyField)
      ) {
        advisoryReasons.push(
          `核心代码改动达 **${coreChangedLines}** 行，但未包含测试文件改动且「本地测试 / 验证方式与结果」缺少具体验证记录，已标记需维护者重点人工核验。`,
        );
      }

      if (NEW_EXTERNAL_ASSOCIATIONS.has(association) && srcSubsystems.size >= FIRST_TIME_MAX_SUBSYSTEMS) {
        const preview = Array.from(srcSubsystems).slice(0, 6).join(', ');
        advisoryReasons.push(
          `首次外部贡献者单次 PR 横跨 **${srcSubsystems.size} 个** \`src/\` 子系统（${preview}），建议拆分聚焦 PR 或由维护者重点人工核验。`,
        );
      }
    }
  }

  const addLabels = advisoryReasons.length > 0 ? [NEEDS_VERIFICATION_LABEL] : [];
  const removeLabels = advisoryReasons.length > 0 ? [] : [NEEDS_VERIFICATION_LABEL];

  if (failReasons.length > 0) {
    return {
      action: 'fail',
      status: 'failure',
      shouldComment: true,
      reasons: failReasons,
      advisoryReasons,
      addLabels,
      removeLabels,
      commentBody: buildComment({
        action: 'fail',
        reasons: failReasons,
        advisoryReasons,
        isDraft: Boolean(pr.isDraft),
      }),
      resolvedCommentBody: buildResolvedComment(),
    };
  }

  if (advisoryReasons.length > 0) {
    return {
      action: 'pass',
      status: 'success',
      shouldComment: true,
      reasons: [],
      advisoryReasons,
      addLabels,
      removeLabels,
      commentBody: buildComment({
        action: 'pass',
        reasons: [],
        advisoryReasons,
        isDraft: Boolean(pr.isDraft),
      }),
      resolvedCommentBody: buildResolvedComment(),
    };
  }

  return {
    action: 'pass',
    status: 'success',
    shouldComment: false,
    reasons: [],
    advisoryReasons: [],
    addLabels,
    removeLabels,
    commentBody: '',
    resolvedCommentBody: buildResolvedComment(),
  };
}

module.exports = {
  COMMENT_MARKER,
  NEEDS_VERIFICATION_LABEL,
  isTrustedAutomatedPr,
  evaluatePullRequest,
};
