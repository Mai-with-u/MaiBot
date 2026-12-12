'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const { COMMENT_MARKER, evaluateIssue } = require('./issue_guard.cjs');

function makeBugBody({
  version = '1.4.9',
  problem = '在群聊发送图片后触发 reply 工具调用异常退出',
  logs = 'Traceback (most recent call last):\n  File "src/maisaka/runtime.py", line 42\nValueError: invalid image payload',
  repro = '1. 群聊发一张 PNG 图片\n2. 触发回复后观察日志',
  osEnv = 'Ubuntu 24.04',
  pythonVersion = 'Python 3.13.2',
} = {}) {
  return [
    '### 提交前自查',
    '',
    '- [x] 我已搜索现有 Issues，确认无人提交过相同或相似问题',
    '- [x] 我确认已在最新版本上真实复现',
    '',
    '### 使用的分支',
    '',
    'main（正式版）',
    '',
    '### 具体版本号',
    '',
    version,
    '',
    '### 遇到的问题',
    '',
    problem,
    '',
    '### 报错信息 / 脱敏日志',
    '',
    logs,
    '',
    '### 如何重现此问题？',
    '',
    repro,
    '',
    '### 系统环境',
    '',
    osEnv,
    '',
    '### Python 版本',
    '',
    pythonVersion,
  ].join('\n');
}

function makeFeatureBody({
  background = '当前在多群场景下无法按群维度控制工具冷却时长',
  proposal = '建议在聊天配置中增加按群配置的 tool_cooldown_seconds 字段',
} = {}) {
  return [
    '### 背景与痛点',
    '',
    background,
    '',
    '### 期望的功能描述',
    '',
    proposal,
  ].join('\n');
}

test('exports stable HTML comment marker', () => {
  assert.equal(COMMENT_MARKER, '<!-- maibot-issue-guard -->');
});

test('exempts privileged repository maintainers', () => {
  const result = evaluateIssue({
    authorAssociation: 'MEMBER',
    labels: [],
    body: 'internal tracking issue',
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(result.action, 'allow');
  assert.deepEqual(result.addLabels, []);
  assert.equal(result.shouldComment, false);
});

test('auto-closes external issue without template label', () => {
  const result = evaluateIssue({
    authorAssociation: 'NONE',
    labels: [],
    body: '我的麦麦启动不了怎么办',
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(result.action, 'close');
  assert.equal(result.closeReason, 'not_planned');
  assert.equal(result.shouldComment, true);
  assert.ok(result.commentBody.includes('issues/new/choose'));
  assert.ok(result.commentBody.includes(COMMENT_MARKER));
});

test('accepts complete bug report and marks triage', () => {
  const result = evaluateIssue({
    authorAssociation: 'FIRST_TIME_CONTRIBUTOR',
    labels: ['BUG'],
    body: makeBugBody(),
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(result.action, 'allow');
  assert.deepEqual(result.addLabels, ['triage']);
  assert.deepEqual(result.removeLabels, ['需要更多信息', 'stale']);
  assert.equal(result.shouldComment, false);
});

test('marks bug report with placeholder/missing logs or version as 需要更多信息', () => {
  const result = evaluateIssue({
    authorAssociation: 'NONE',
    labels: ['BUG'],
    body: makeBugBody({
      version: '最新',
      logs: '_No response_',
      repro: '无',
    }),
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(result.action, 'needs_info');
  assert.ok(result.addLabels.includes('需要更多信息'));
  assert.ok(result.addLabels.includes('triage'));
  assert.equal(result.shouldComment, true);
  assert.ok(result.missingFields.some((f) => f.includes('报错信息')));
  assert.ok(result.missingFields.some((f) => f.includes('重现')));
  assert.ok(result.commentBody.includes(COMMENT_MARKER));
});

test('accepts complete feature request and flags empty feature request', () => {
  const good = evaluateIssue({
    authorAssociation: 'NONE',
    labels: ['新功能建议'],
    body: makeFeatureBody(),
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(good.action, 'allow');
  assert.deepEqual(good.addLabels, ['triage']);

  const empty = evaluateIssue({
    authorAssociation: 'NONE',
    labels: ['新功能建议'],
    body: makeFeatureBody({ background: '无', proposal: '_No response_' }),
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(empty.action, 'needs_info');
  assert.ok(empty.addLabels.includes('需要更多信息'));
  assert.equal(empty.shouldComment, true);
});

test('ignores ### headings inside fenced code blocks and strips trailing punctuation in placeholders', () => {
  const bugWithCodeFenceHeading = makeBugBody({
    logs: '```text\n### 系统环境\nTraceback: simulated heading inside log\n```',
  });
  const okResult = evaluateIssue({
    authorAssociation: 'NONE',
    labels: ['BUG'],
    body: bugWithCodeFenceHeading,
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(okResult.action, 'allow');
  assert.ok(okResult.removeLabels.includes('需要更多信息'));
  assert.ok(okResult.removeLabels.includes('stale'));

  const punctuated = evaluateIssue({
    authorAssociation: 'NONE',
    labels: ['BUG'],
    body: makeBugBody({ version: 'latest.', repro: '略。' }),
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(punctuated.action, 'needs_info');
  assert.ok(punctuated.missingFields.some((f) => f.includes('版本号')));
  assert.ok(punctuated.missingFields.some((f) => f.includes('重现')));
});

test('does not get trapped in code fence on single-line inline triple-backticks', () => {
  const body = makeBugBody({
    problem: '```ValueError``` 在启动时抛出异常',
  });
  const result = evaluateIssue({
    authorAssociation: 'NONE',
    labels: ['BUG'],
    body,
    owner: 'Mai-with-u',
    repo: 'MaiBot',
  });
  assert.equal(result.action, 'allow');
  assert.deepEqual(result.missingFields, []);
});
