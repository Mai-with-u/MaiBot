'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const {closingIssues, markDevFixes, projectLocation, syncProject} = require('./issue_dev_lifecycle.cjs');

const repo = 'Mai-with-u/MaiBot';
const label = '在下个版本修复';

test('closing keywords accept case, local qualified references and lists, and deduplicate', () => {
  assert.deepEqual(closingIssues('FIXES: #4, #6 and #7\nClosed mai-with-u/MaiBot#4; Resolves #8', repo), [4, 6, 7, 8]);
  assert.deepEqual(closingIssues('prefixes #4, fixes Other/Repo#10, refs #9; closes #0', repo), []);
});

test('examples in comments, quoted text, inline code and fenced blocks do not mark issues', () => {
  const body = ['<!-- fixes #1 -->', '> fixes #2', '    fixes #3', '`fixes #4`', '````md', '```',
    'fixes #5', '````', '~~~', 'closes #6', '~~~', 'Resolved #7'].join('\n');
  assert.deepEqual(closingIssues(body, repo), [7]);
});

function fixture({hasLabel = true, merged = true} = {}) {
  const issues = {
    1: {state: 'open', labels: [], node_id: 'I1'},
    2: {state: 'closed', labels: [], node_id: 'I2'},
    3: {state: 'open', labels: [], pull_request: {}},
  };
  const comments = [{user: {login: 'contributor'}, body: '<!-- maibot:dev-fix:pr-7 -->'}];
  const calls = [];
  const missing = () => Object.assign(new Error('missing'), {status: 404});
  const api = {
    async getLabel() { if (!hasLabel) throw missing(); },
    async get({issue_number}) {
      if (!issues[issue_number]) throw missing();
      return {data: issues[issue_number]};
    },
    async addLabels({issue_number, labels}) {
      issues[issue_number].labels.push({name: labels[0]});
      calls.push('label');
    },
    async listComments() {},
    async createComment({body}) { calls.push('comment'); comments.push({user: {login: 'github-actions[bot]'}, body}); },
  };
  const input = {
    github: {rest: {issues: api}, paginate: async (endpoint, args) => {
      assert.equal(endpoint, api.listComments);
      assert.equal(args.per_page, 100);
      return comments;
    }},
    core: {notice() {}, warning() {}}, context: {repo: {owner: 'Mai-with-u', repo: 'MaiBot'},
      payload: {pull_request: {number: 7, node_id: 'P7', merged, base: {ref: 'dev'}, body: 'Fixes #1, #2, #3, #4'}}},
  };
  return {input, calls, issues, comments};
}

test('retry after labeling/commenting does not duplicate either and ignores spoofed markers', async () => {
  const {input, calls, issues, comments} = fixture();
  for (let i = 0; i < 2; i++) assert.deepEqual(await markDevFixes(input), ['P7', 'I1']);
  assert.deepEqual(issues[1].labels, [{name: label}]);
  assert.deepEqual(calls, ['label', 'comment']);
  assert.match(comments.at(-1).body, /PR #7/);
  assert.equal(issues[1].state, 'open');
});

test('missing label is optional, unexpected REST failures are retryable errors', async () => {
  const {input, calls} = fixture({hasLabel: false});
  assert.deepEqual(await markDevFixes(input), ['P7', 'I1']);
  assert.deepEqual(calls, ['comment']);
  input.github.rest.issues.getLabel = async () => { throw Object.assign(new Error('rate limit'), {status: 403}); };
  await assert.rejects(markDevFixes(input), /rate limit/);
});

test('unmerged PRs, other bases and bodies without local closing keywords do nothing', async () => {
  const {input, calls} = fixture({merged: false});
  const pr = input.context.payload.pull_request;
  assert.deepEqual(await markDevFixes(input), []);
  pr.merged = true;
  pr.base.ref = 'main';
  assert.deepEqual(await markDevFixes(input), []);
  pr.base.ref = 'dev';
  pr.body = 'See #1';
  assert.deepEqual(await markDevFixes(input), []);
  assert.deepEqual(calls, []);
});

test('project URL accepts organization and user views and rejects other origins or resources', () => {
  assert.deepEqual(projectLocation('https://github.com/orgs/Mai-with-u/projects/1/views/2'),
    {kind: 'organization', login: 'Mai-with-u', number: 1});
  assert.equal(projectLocation('https://github.com/users/test/projects/2/').kind, 'user');
  for (const url of ['https://example.com/orgs/x/projects/2', 'https://github.com/x/y/issues/1']) {
    assert.throws(() => projectLocation(url), /MAIBOT_PROJECT_URL/);
  }
});

test('Project retry reuses items and does not write an already-correct Status', async () => {
  const writes = [];
  const status = new Map();
  const options = [{id: 'progress', name: 'In Progress'}, {id: 'done', name: 'Done'}];
  const graphql = async (query, args) => {
    if (query.includes('projectV2(number:')) return {owner: {projectV2: {id: 'board', field: {id: 'field', options}}}};
    if (query.includes('addProjectV2ItemById')) {
      return {addProjectV2ItemById: {item: {id: args.content, fieldValueByName: {optionId: status.get(args.content)}}}};
    }
    assert.match(query, /updateProjectV2ItemFieldValue/);
    writes.push([args.item, args.option]);
    status.set(args.item, args.option);
  };
  const input = {graphql, url: 'https://github.com/orgs/Mai-with-u/projects/1', nodes: ['P7', 'I1']};
  await syncProject(input);
  await syncProject(input);
  assert.deepEqual(writes, [['P7', 'done'], ['I1', 'progress']]);
  await assert.rejects(syncProject({...input, issueStatus: 'missing'}), /Missing project Status option/);
  assert.equal(writes.length, 2);
});
