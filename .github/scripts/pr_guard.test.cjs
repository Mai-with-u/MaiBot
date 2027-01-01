'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const { COMMENT_MARKER, evaluatePullRequest } = require('./pr_guard.cjs');

function makeValidBody({
  aiChoice = 'none',
  aiNote = '',
  tested = true,
  isFeature = false,
  summary = '修复 WebUI 插件更新接口在 FastAPI 导入时的类型报错',
  issue = 'Close #2589',
  crlf = false,
} = {}) {
  const aiLines = [
    `- [${aiChoice === 'none' ? 'x' : ' '}] 未使用 AI：代码、测试与 PR 描述完全由人工编写`,
    `- [${aiChoice === 'assisted' ? 'x' : ' '}] AI 辅助：使用 AI 辅助排查或编写部分代码，我已逐行审查改动并完成本地实测`,
    `- [${aiChoice === 'led' ? 'x' : ' '}] AI 主导：主要由 AI 生成代码，我已完全理解所有改动、逐行审查并完成本地实测`,
  ];
  const lines = [
    '## 1. 基础确认',
    '- [x] 本次 PR 目标分支为 `dev`，不是 `main`',
    `- [${tested ? 'x' : ' '}] 我已本地运行相关测试或完成实测验证，并在下方说明验证方式`,
    '',
    '## 2. 更新类型（单选）',
    `- [${isFeature ? ' ' : 'x'}] BUG 修复`,
    `- [${isFeature ? 'x' : ' '}] 功能新增（需在下方关联已讨论的 Issue）`,
    '- [ ] 重构 / 性能优化 / 文档与工程维护',
    '',
    '## 3. AI 使用程度披露（必选且单选）',
    ...aiLines,
    '',
    `- **AI 工具与核验说明**（如勾选“AI 辅助”或“AI 主导”，请填写使用的工具及人工核验/实测方式）：${aiNote}`,
    '',
    '## 4. 变更与验证说明',
    `- **本次更新的内容和目的**：${summary}`,
    '- **本地测试 / 验证方式与结果**：uv run pytest -q pytests/webui/test_plugin_management_routes.py 全部通过',
    '- **破坏性更新说明**（如有）：无',
    '',
    '# 其他信息',
    `- **关联 Issue**：${issue}`,
  ];
  return lines.join(crlf ? '\r\n' : '\n');
}

function makePr(overrides = {}) {
  return {
    baseRef: 'dev',
    headRef: 'fix/webui-plugin-update',
    headRepoFullName: 'external-user/MaiBot',
    repoFullName: 'Mai-with-u/MaiBot',
    title: 'fix(webui): 修复插件更新路由参数注解',
    body: makeValidBody(),
    isDraft: false,
    authorAssociation: 'CONTRIBUTOR',
    authorLogin: 'external-user',
    isBot: false,
    openPrCountByAuthor: 1,
    ...overrides,
  };
}

test('exports stable idempotent HTML comment marker', () => {
  assert.equal(COMMENT_MARKER, '<!-- maibot-pr-guard -->');
});

test('passes valid external PR declaring no AI usage', () => {
  const result = evaluatePullRequest(makePr());
  assert.equal(result.action, 'pass');
  assert.equal(result.status, 'success');
  assert.deepEqual(result.reasons, []);
});

test('passes valid external PR declaring AI-assisted with explanation and CRLF', () => {
  const result = evaluatePullRequest(
    makePr({
      body: makeValidBody({
        aiChoice: 'assisted',
        aiNote: '使用 Cursor 辅助定位报错并生成测试，已逐行审查并在本地运行 pytest 验证',
        crlf: true,
      }),
    }),
  );
  assert.equal(result.action, 'pass');
  assert.equal(result.status, 'success');
});

test('passes valid external PR declaring AI-led with uppercase [X] and explanation', () => {
  const body = makeValidBody({
    aiChoice: 'led',
    aiNote: 'Claude Code 生成初版实现，本人已通读全部 diff 并实机测试验证',
  }).replace('- [x] AI 主导', '- [X] AI 主导');
  const result = evaluatePullRequest(makePr({ body }));
  assert.equal(result.action, 'pass');
  assert.equal(result.status, 'success');
});

test('auto-closes external PR targeting main branch', () => {
  const result = evaluatePullRequest(makePr({ baseRef: 'main' }));
  assert.equal(result.action, 'close');
  assert.equal(result.status, 'failure');
  assert.ok(result.reasons.some((r) => r.includes('main')));
  assert.ok(result.commentBody.includes(COMMENT_MARKER));
});

test('auto-closes external PR with automated PR-farming branch names', () => {
  for (const headRef of [
    'contribot/issue-2520',
    'auto/issue-2186',
    'octo/20261021-minimax',
    'swe-agent/fix-123',
    'ai-auto/patch-1',
  ]) {
    const result = evaluatePullRequest(makePr({ headRef }));
    assert.equal(result.action, 'close', `expected close for ${headRef}`);
    assert.equal(result.status, 'failure');
    assert.ok(result.reasons.some((r) => r.includes('自动化')));
  }
});

test('auto-closes when first-time external contributor exceeds 2 concurrent open PRs', () => {
  const result = evaluatePullRequest(
    makePr({
      authorAssociation: 'FIRST_TIME_CONTRIBUTOR',
      openPrCountByAuthor: 3,
    }),
  );
  assert.equal(result.action, 'close');
  assert.equal(result.status, 'failure');
  assert.ok(result.reasons.some((r) => r.includes('2')));
});

test('fails (does not close) when AI disclosure checkbox is missing or multiple selected', () => {
  const noneChecked = evaluatePullRequest(makePr({ body: makeValidBody({ aiChoice: 'unset' }) }));
  assert.equal(noneChecked.action, 'fail');
  assert.equal(noneChecked.status, 'failure');
  assert.ok(noneChecked.reasons.some((r) => r.includes('AI 使用程度')));

  const multiBody = makeValidBody({ aiChoice: 'none' }).replace('- [ ] AI 辅助', '- [x] AI 辅助');
  const multiChecked = evaluatePullRequest(makePr({ body: multiBody }));
  assert.equal(multiChecked.action, 'fail');
  assert.equal(multiChecked.status, 'failure');
  assert.ok(multiChecked.reasons.some((r) => r.includes('单选')));
});

test('fails when AI-assisted or AI-led is selected without tool/verification explanation', () => {
  const emptyNote = evaluatePullRequest(
    makePr({
      body: makeValidBody({ aiChoice: 'assisted', aiNote: '<!-- 请填写 -->' }),
    }),
  );
  assert.equal(emptyNote.action, 'fail');
  assert.equal(emptyNote.status, 'failure');
  assert.ok(emptyNote.reasons.some((r) => r.includes('AI 工具与核验说明')));

  const placeholderNote = evaluatePullRequest(
    makePr({
      body: makeValidBody({ aiChoice: 'led', aiNote: '无' }),
    }),
  );
  assert.equal(placeholderNote.action, 'fail');
  assert.equal(placeholderNote.status, 'failure');
});

test('fails when PR template is stripped or empty', () => {
  const result = evaluatePullRequest(
    makePr({
      body: '## Summary\n- Some AI generated summary without template.',
    }),
  );
  assert.equal(result.action, 'fail');
  assert.equal(result.status, 'failure');
  assert.ok(result.reasons.length >= 2);
});

test('fails when feature PR does not link an Issue, passes when linked', () => {
  const missingIssue = evaluatePullRequest(
    makePr({
      body: makeValidBody({ isFeature: true, issue: 'Close #' }),
    }),
  );
  assert.equal(missingIssue.action, 'fail');
  assert.ok(missingIssue.reasons.some((r) => r.includes('Issue')));

  const withIssue = evaluatePullRequest(
    makePr({
      body: makeValidBody({ isFeature: true, issue: 'Close #2580' }),
    }),
  );
  assert.equal(withIssue.action, 'pass');
});

test('fails when testing checkbox or summary is missing for external PR', () => {
  const untested = evaluatePullRequest(makePr({ body: makeValidBody({ tested: false }) }));
  assert.equal(untested.action, 'fail');
  assert.ok(untested.reasons.some((r) => r.includes('测试')));

  const emptySummary = evaluatePullRequest(
    makePr({ body: makeValidBody({ summary: '<!-- 请简要说明 -->' }) }),
  );
  assert.equal(emptySummary.action, 'fail');
  assert.ok(emptySummary.reasons.some((r) => r.includes('更新的内容和目的')));
});

test('exempts trusted automated PRs (release/*, dependabot, l10n_*, github-actions)', () => {
  for (const overrides of [
    {
      baseRef: 'main',
      headRef: 'release/1.5.0',
      headRepoFullName: 'Mai-with-u/MaiBot',
      authorLogin: 'github-actions[bot]',
      isBot: true,
      body: 'Release notes without PR template',
    },
    {
      baseRef: 'dev',
      headRef: 'dependabot/docker/dev/base',
      headRepoFullName: 'Mai-with-u/MaiBot',
      authorLogin: 'dependabot[bot]',
      isBot: true,
      body: 'Bumps docker image',
    },
    {
      baseRef: 'main',
      headRef: 'l10n_main',
      headRepoFullName: 'Mai-with-u/MaiBot',
      authorLogin: 'github-actions[bot]',
      isBot: true,
      body: 'Automated translation sync from Crowdin.',
    },
  ]) {
    const result = evaluatePullRequest(makePr(overrides));
    assert.equal(result.action, 'pass');
    assert.equal(result.status, 'success');
    assert.equal(result.shouldComment, false);
  }
});

test('never auto-closes maintainer PRs, but still enforces AI disclosure check', () => {
  const missingAi = evaluatePullRequest(
    makePr({
      baseRef: 'main',
      headRef: 'hotfix/urgent-fix',
      headRepoFullName: 'Mai-with-u/MaiBot',
      authorAssociation: 'MEMBER',
      authorLogin: 'DrSmoothl',
      openPrCountByAuthor: 5,
      body: 'quick hotfix description without AI disclosure',
    }),
  );
  assert.equal(missingAi.action, 'fail');
  assert.equal(missingAi.status, 'failure');
  assert.ok(missingAi.reasons.some((r) => r.includes('AI 使用程度')));

  const withAi = evaluatePullRequest(
    makePr({
      baseRef: 'main',
      headRef: 'hotfix/urgent-fix',
      headRepoFullName: 'Mai-with-u/MaiBot',
      authorAssociation: 'OWNER',
      authorLogin: 'SengokuCola',
      body: makeValidBody({
        aiChoice: 'assisted',
        aiNote: '使用 Codex 排查并手动核对',
      }),
    }),
  );
  assert.equal(withAi.action, 'pass');
  assert.equal(withAi.status, 'success');
});

test('supports multi-line indented bold sub-bullets in AI note and summary', () => {
  const body = makeValidBody({
    aiChoice: 'assisted',
    aiNote: '\n  - **工具**：Claude Code\n  - **核验**：逐行 diff 审查并运行 pytest',
    summary: '\n  - **背景**：插件更新接口报错\n  - **修复**：移除 Optional 注解',
  });
  const result = evaluatePullRequest(makePr({ body }));
  assert.equal(result.action, 'pass');
  assert.equal(result.status, 'success');
});

test('ignores HTML-commented AI disclosure checkboxes', () => {
  const body = [
    '<!--',
    '- [x] 未使用 AI：注释里的示例',
    '-->',
    makeValidBody({
      aiChoice: 'assisted',
      aiNote: '使用 Codex 辅助排查，已人工逐行检查并本地实测',
    }),
  ].join('\n');
  const result = evaluatePullRequest(makePr({ body }));
  assert.equal(result.action, 'pass');
  assert.equal(result.status, 'success');
});

test('auto-closes when FIRST_TIMER external contributor exceeds 2 concurrent open PRs', () => {
  const result = evaluatePullRequest(
    makePr({
      authorAssociation: 'FIRST_TIMER',
      openPrCountByAuthor: 3,
    }),
  );
  assert.equal(result.action, 'close');
  assert.equal(result.status, 'failure');
  assert.ok(result.reasons.some((r) => r.includes('2')));
});

test('supports asterisk bullets, rejects trailing-punctuation placeholders, and ignores CSS hex colors', () => {
  const asteriskBody = makeValidBody({ aiChoice: 'none' }).replace(/^- \[/gm, '* [');
  assert.equal(evaluatePullRequest(makePr({ body: asteriskBody })).action, 'pass');

  const punctuatedPlaceholder = makeValidBody({ aiChoice: 'assisted', aiNote: '无。' });
  assert.equal(evaluatePullRequest(makePr({ body: punctuatedPlaceholder })).action, 'fail');

  const hexColorFeature = makeValidBody({
    isFeature: true,
    summary: '调整主题主色为 #123456',
    issue: 'Close #',
  });
  const hexResult = evaluatePullRequest(makePr({ body: hexColorFeature }));
  assert.equal(hexResult.action, 'fail');
  assert.ok(hexResult.reasons.some((r) => r.includes('Issue')));
});

test('Layer 2: fails external PR touching frozen legacy_migration.py', () => {
  const result = evaluatePullRequest(
    makePr({
      files: [{ filename: 'src/config/legacy_migration.py', additions: 5, deletions: 2 }],
    }),
  );
  assert.equal(result.action, 'fail');
  assert.equal(result.status, 'failure');
  assert.ok(result.reasons.some((r) => r.includes('legacy_migration.py')));
});

test('Layer 2: requires MODIFICATION_POLICY checkbox when external PR touches src/A_memorix/', () => {
  const missingCheckbox = evaluatePullRequest(
    makePr({
      files: [{ filename: 'src/A_memorix/runtime.py', additions: 10, deletions: 2 }],
    }),
  );
  assert.equal(missingCheckbox.action, 'fail');
  assert.ok(missingCheckbox.reasons.some((r) => r.includes('MODIFICATION_POLICY.md')));

  const bodyWithPolicy = makeValidBody().replace(
    '## 2. 更新类型（单选）',
    '- [x] （若涉及 `src/A_memorix`）我已阅读并遵守 `src/A_memorix/MODIFICATION_POLICY.md`\n\n## 2. 更新类型（单选）',
  );
  const withCheckbox = evaluatePullRequest(
    makePr({
      body: bodyWithPolicy,
      files: [{ filename: 'src/A_memorix/runtime.py', additions: 10, deletions: 2 }],
    }),
  );
  assert.equal(withCheckbox.action, 'pass');
});

test('Layer 2: blocks direct edits to Crowdin-managed non-source locales for external PRs', () => {
  for (const filename of [
    'locales/en-US/core.json',
    'locales/ja-JP/startup.json',
    'dashboard/src/i18n/locales/en.json',
    'dashboard/src/i18n/locales/ja.json',
    'dashboard/src/i18n/locales/ko.json',
  ]) {
    const result = evaluatePullRequest(
      makePr({ files: [{ filename, additions: 3, deletions: 1 }] }),
    );
    assert.equal(result.action, 'fail', `expected fail for ${filename}`);
    assert.ok(result.reasons.some((r) => r.includes('Crowdin')));
  }

  // zh-CN 和 dashboard zh.json 以及 prompts/* 允许正常编辑
  for (const filename of [
    'locales/zh-CN/core.json',
    'dashboard/src/i18n/locales/zh.json',
    'prompts/en-US/replyer.prompt',
  ]) {
    const result = evaluatePullRequest(
      makePr({ files: [{ filename, additions: 3, deletions: 1 }] }),
    );
    assert.equal(result.action, 'pass', `expected pass for ${filename}`);
  }
});

test('Layer 2 heuristic: labels large untested external PR without concrete verification', () => {
  const bodyWithoutVerify = makeValidBody().replace(
    '- **本地测试 / 验证方式与结果**：uv run pytest -q pytests/webui/test_plugin_management_routes.py 全部通过',
    '- **本地测试 / 验证方式与结果**：无',
  );
  const flagged = evaluatePullRequest(
    makePr({
      body: bodyWithoutVerify,
      files: [{ filename: 'src/maisaka/runtime.py', additions: 260, deletions: 20 }],
    }),
  );
  assert.equal(flagged.action, 'pass');
  assert.equal(flagged.status, 'success');
  assert.deepEqual(flagged.addLabels, ['needs-human-verification']);
  assert.equal(flagged.shouldComment, true);
  assert.ok(flagged.commentBody.includes('人工核验'));

  // 补充了测试文件后自动消除标记
  const withTests = evaluatePullRequest(
    makePr({
      body: bodyWithoutVerify,
      files: [
        { filename: 'src/maisaka/runtime.py', additions: 260, deletions: 20 },
        { filename: 'pytests/maisaka/test_runtime.py', additions: 40, deletions: 0 },
      ],
    }),
  );
  assert.equal(withTests.action, 'pass');
  assert.deepEqual(withTests.addLabels, []);
  assert.deepEqual(withTests.removeLabels, ['needs-human-verification']);
  assert.equal(withTests.shouldComment, false);
});

test('Layer 2 heuristic: labels first-time external PR touching >= 5 src subsystems', () => {
  const result = evaluatePullRequest(
    makePr({
      authorAssociation: 'FIRST_TIME_CONTRIBUTOR',
      files: [
        { filename: 'src/maisaka/a.py', additions: 5, deletions: 1 },
        { filename: 'src/webui/b.py', additions: 5, deletions: 1 },
        { filename: 'src/config/c.py', additions: 5, deletions: 1 },
        { filename: 'src/services/d.py', additions: 5, deletions: 1 },
        { filename: 'src/llm_models/e.py', additions: 5, deletions: 1 },
      ],
    }),
  );
  assert.equal(result.action, 'pass');
  assert.equal(result.status, 'success');
  assert.deepEqual(result.addLabels, ['needs-human-verification']);
  assert.ok(result.advisoryReasons.some((r) => r.includes('5 个')));
});

test('Layer 2: stops field extraction at asterisk bold bullets', () => {
  const body = makeValidBody({ aiChoice: 'assisted', aiNote: '' }).replace(
    '- **AI 工具与核验说明**（如勾选“AI 辅助”或“AI 主导”，请填写使用的工具及人工核验/实测方式）：',
    '- **AI 工具与核验说明**：\n* **相邻字段**：不该被误吸收进 AI 说明',
  );
  const result = evaluatePullRequest(makePr({ body }));
  assert.equal(result.action, 'fail');
  assert.ok(result.reasons.some((r) => r.includes('AI 工具与核验说明')));
});

test('Layer 2: catches protected-path bypass via file rename (previous_filename)', () => {
  const renamedMigration = evaluatePullRequest(
    makePr({
      files: [
        {
          filename: 'src/config/moved_migration.py',
          previous_filename: 'src/config/legacy_migration.py',
          additions: 1,
          deletions: 1,
        },
      ],
    }),
  );
  assert.equal(renamedMigration.action, 'fail');
  assert.ok(renamedMigration.reasons.some((r) => r.includes('legacy_migration.py')));

  const renamedMemorix = evaluatePullRequest(
    makePr({
      files: [
        {
          filename: 'src/services/extracted.py',
          previous_filename: 'src/A_memorix/runtime.py',
          additions: 1,
          deletions: 1,
        },
      ],
    }),
  );
  assert.equal(renamedMemorix.action, 'fail');
  assert.ok(renamedMemorix.reasons.some((r) => r.includes('MODIFICATION_POLICY.md')));

  const renamedLocale = evaluatePullRequest(
    makePr({
      files: [
        {
          filename: 'locales/zh-CN/moved.json',
          previous_filename: 'locales/en-US/core.json',
          additions: 1,
          deletions: 1,
        },
      ],
    }),
  );
  assert.equal(renamedLocale.action, 'fail');
  assert.ok(renamedLocale.reasons.some((r) => r.includes('Crowdin')));
});

test('limits external CONTRIBUTOR to 5 concurrent open PRs while maintainers stay unlimited', () => {
  const atLimit = evaluatePullRequest(
    makePr({
      authorAssociation: 'CONTRIBUTOR',
      openPrCountByAuthor: 5,
    }),
  );
  assert.equal(atLimit.action, 'pass');
  assert.equal(atLimit.status, 'success');

  const overLimit = evaluatePullRequest(
    makePr({
      authorAssociation: 'CONTRIBUTOR',
      openPrCountByAuthor: 6,
    }),
  );
  assert.equal(overLimit.action, 'close');
  assert.equal(overLimit.status, 'failure');
  assert.ok(overLimit.reasons.some((r) => r.includes('5')));

  for (const association of ['OWNER', 'MEMBER', 'COLLABORATOR']) {
    const maintainer = evaluatePullRequest(
      makePr({
        headRepoFullName: 'Mai-with-u/MaiBot',
        authorAssociation: association,
        openPrCountByAuthor: 10,
      }),
    );
    assert.equal(maintainer.action, 'pass');
    assert.equal(maintainer.status, 'success');
  }
});
