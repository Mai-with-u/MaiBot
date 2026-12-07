'use strict';

const COMMENT_MARKER = '<!-- maibot-issue-guard -->';

const PRIVILEGED_ASSOCIATIONS = new Set(['OWNER', 'MEMBER', 'COLLABORATOR']);
const BUG_LABEL = 'BUG';
const FEATURE_LABEL = '新功能建议';
const TRIAGE_LABEL = 'triage';
const NEEDS_INFO_LABEL = '需要更多信息';

const PLACEHOLDER_VALUES = new Set([
  '',
  '_no response_',
  'no response',
  '无',
  '无。',
  '暂无',
  '暂无。',
  '略',
  '同上',
  '不知道',
  '不清楚',
  '最新',
  'latest',
  'none',
  'n/a',
  'na',
  'null',
  '-',
  '--',
  '...',
]);

function normalizeText(raw) {
  return String(raw || '').replace(/\r\n/g, '\n');
}

function parseIssueSections(body) {
  const sections = new Map();
  const lines = normalizeText(body).split('\n');
  let currentHeading = null;
  let buffer = [];
  let activeFenceChar = '';
  let activeFenceLength = 0;

  const flush = () => {
    if (currentHeading !== null) {
      sections.set(currentHeading, buffer.join('\n').trim());
    }
  };

  for (const line of lines) {
    const trimmed = line.trim();
    const fenceMatch = trimmed.match(/^(`{3,}|~{3,})/);
    if (fenceMatch) {
      const marker = fenceMatch[1];
      const char = marker[0];
      const rest = trimmed.slice(marker.length);
      if (!activeFenceChar) {
        const isInlineSpan =
          (char === '`' && rest.includes('`')) ||
          (char === '~' && rest.includes(marker));
        if (!isInlineSpan) {
          activeFenceChar = char;
          activeFenceLength = marker.length;
        }
      } else if (char === activeFenceChar && marker.length >= activeFenceLength && trimmed === marker) {
        activeFenceChar = '';
        activeFenceLength = 0;
      }
      if (currentHeading !== null) {
        buffer.push(line);
      }
      continue;
    }

    if (!activeFenceChar) {
      const match = line.match(/^###\s+(.+?)\s*$/);
      if (match) {
        flush();
        currentHeading = match[1].trim();
        buffer = [];
        continue;
      }
    }

    if (currentHeading !== null) {
      buffer.push(line);
    }
  }
  flush();
  return sections;
}

function isSubstantive(raw) {
  const cleaned = String(raw || '')
    .trim()
    .replace(/^(`{3,}|~{3,})[^\n]*\n([\s\S]*?)\n?\1$/, '$2')
    .replace(/^[`"'*_:\-：\s。\.]+|[`"'*_:\-：\s。\.]+$/g, '')
    .trim();
  if (!cleaned) {
    return false;
  }
  return !PLACEHOLDER_VALUES.has(cleaned.toLowerCase());
}

function findSectionValue(sections, candidates) {
  for (const heading of candidates) {
    if (sections.has(heading)) {
      return sections.get(heading);
    }
  }
  for (const [key, value] of sections.entries()) {
    if (candidates.some((candidate) => key.includes(candidate))) {
      return value;
    }
  }
  return '';
}

function evaluateIssue({ authorAssociation, labels, body, owner, repo }) {
  const association = String(authorAssociation || '').toUpperCase();
  if (PRIVILEGED_ASSOCIATIONS.has(association)) {
    return {
      action: 'allow',
      addLabels: [],
      removeLabels: [],
      missingFields: [],
      shouldComment: false,
      commentBody: '',
      resolvedCommentBody: '',
    };
  }

  const labelSet = new Set((labels || []).map((name) => String(name)));
  const isBug = labelSet.has(BUG_LABEL);
  const isFeature = labelSet.has(FEATURE_LABEL);

  if (!isBug && !isFeature) {
    const chooser = `https://github.com/${owner}/${repo}/issues/new/choose`;
    const discussions = `https://github.com/${owner}/${repo}/discussions`;
    return {
      action: 'close',
      closeReason: 'not_planned',
      addLabels: [],
      removeLabels: [],
      missingFields: [],
      shouldComment: true,
      commentBody: [
        COMMENT_MARKER,
        '感谢你的反馈。',
        '',
        '本仓库的 Issue 需要通过 **Bug Report** 或 **Feature Request** 模板提交，以便我们准确、高效地处理。',
        '直接创建的空白 / 自定义 Issue 会被自动关闭，请通过模板重新提交。',
        '',
        `- 使用模板重新创建：${chooser}`,
        `- 使用咨询 / 部署求助请前往 Discussions：${discussions}`,
        '',
        '本 Issue 将自动关闭，感谢理解。',
      ].join('\n'),
      resolvedCommentBody: '',
    };
  }

  const sections = parseIssueSections(body);
  const missingFields = [];

  if (isBug) {
    const requiredBugFields = [
      { label: '具体版本号（请填具体版本号或 commit hash，不要只写“最新”）', keys: ['具体版本号'] },
      { label: '遇到的问题', keys: ['遇到的问题'] },
      { label: '报错信息 / 脱敏日志', keys: ['报错信息 / 脱敏日志', '报错信息'] },
      { label: '如何重现此问题', keys: ['如何重现此问题？', '如何重现此问题'] },
      { label: '系统环境', keys: ['系统环境'] },
      { label: 'Python 版本', keys: ['Python 版本'] },
    ];
    for (const field of requiredBugFields) {
      const value = findSectionValue(sections, field.keys);
      if (!isSubstantive(value)) {
        missingFields.push(field.label);
      }
    }
  } else if (isFeature) {
    const hasProposal = isSubstantive(findSectionValue(sections, ['期望的功能描述']));
    const hasBackground = isSubstantive(findSectionValue(sections, ['背景与痛点']));
    if (!hasProposal) {
      missingFields.push('期望的功能描述');
    }
    if (sections.has('背景与痛点') && !hasBackground) {
      missingFields.push('背景与痛点');
    }
  }

  if (missingFields.length > 0) {
    return {
      action: 'needs_info',
      addLabels: [TRIAGE_LABEL, NEEDS_INFO_LABEL],
      removeLabels: [],
      missingFields,
      shouldComment: true,
      commentBody: [
        COMMENT_MARKER,
        '### ℹ️ 需要补充必要信息',
        '',
        '感谢反馈！为了便于复现与定位，请编辑主楼补充以下缺失或未填实质内容的字段：',
        '',
        ...missingFields.map((field) => `- ${field}`),
        '',
        '补充并保存后系统会自动移除 `需要更多信息` 标签；如长期未补充，该 Issue 将由自动化流程关闭。',
      ].join('\n'),
      resolvedCommentBody: '',
    };
  }

  return {
    action: 'allow',
    addLabels: [TRIAGE_LABEL],
    removeLabels: [NEEDS_INFO_LABEL, 'stale'],
    missingFields: [],
    shouldComment: false,
    commentBody: '',
    resolvedCommentBody: [
      COMMENT_MARKER,
      '### ✅ 信息已补全',
      '',
      '感谢补充必要信息，已自动移除 `需要更多信息` 标签，等待维护者分流处理。',
    ].join('\n'),
  };
}

module.exports = {
  COMMENT_MARKER,
  evaluateIssue,
};
