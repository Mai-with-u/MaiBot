'use strict';

const LABEL = '在下个版本修复';

function closingIssues(body, repository) {
  // Ignore examples, quoted messages and the contributor template's HTML comments.
  let fence = null;
  const prose = (body || '').replace(/<!--[\s\S]*?(?:-->|$)/g, '').split(/\r?\n/).filter(line => {
    const delimiter = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
    if (fence) {
      if (delimiter && !delimiter[2].trim() && delimiter[1][0] === fence[0] && delimiter[1].length >= fence.length) fence = null;
      return false;
    }
    if (delimiter) { fence = delimiter[1]; return false; }
    return !/^(?: {0,3}>| {4}|\t)/.test(line);
  }).join('\n').replace(/(`+)[\s\S]*?\1(?!`)/g, ' ');

  const issues = new Set();
  const keyword = /\b(?:fix(?:es|ed)?|clos(?:e[sd]?)|resolv(?:e[sd]?))\b:?[ \t]+/gi;
  const reference = /^(?:([a-z0-9_.-]+\/[a-z0-9_.-]+))?#([1-9]\d*)\b/i;
  for (const match of prose.matchAll(keyword)) {
    let rest = prose.slice(match.index + match[0].length);
    let ref;
    while ((ref = reference.exec(rest))) {
      const number = Number(ref[2]);
      if ((!ref[1] || ref[1].toLowerCase() === repository.toLowerCase()) && Number.isSafeInteger(number)) {
        issues.add(number);
      }
      rest = rest.slice(ref[0].length);
      const separator = /^(?:[ \t]*,[ \t]*(?:and[ \t]+)?|[ \t]+and[ \t]+)/i.exec(rest);
      if (!separator) break;
      rest = rest.slice(separator[0].length);
    }
  }
  return [...issues];
}

async function markDevFixes({github, context, core}) {
  const pr = context.payload.pull_request;
  const {owner, repo} = context.repo;
  if (!pr.merged || pr.base.ref !== 'dev') return [];
  const numbers = closingIssues(pr.body, `${owner}/${repo}`);
  if (!numbers.length) return [];
  const api = github.rest.issues;
  let hasLabel = true;
  try {
    await api.getLabel({owner, repo, name: LABEL});
  } catch (error) {
    if (error.status !== 404) throw error;
    core.notice(`Repository label "${LABEL}" is absent. Recording the fix in comments.`);
    hasLabel = false;
  }
  const issueIds = [];
  const marker = `<!-- maibot:dev-fix:pr-${pr.number} -->`;
  for (const number of numbers) {
    const args = {owner, repo, issue_number: number};
    let issue;
    try {
      ({data: issue} = await api.get(args));
    } catch (error) {
      if (error.status !== 404) throw error;
      core.warning(`Closing reference #${number} could not be found.`);
      continue;
    }
    if (issue.state !== 'open' || issue.pull_request) continue;
    if (hasLabel && !issue.labels.some(label => label.name === LABEL)) {
      await api.addLabels({...args, labels: [LABEL]});
    }
    const comments = await github.paginate(api.listComments, {...args, per_page: 100});
    if (!comments.some(comment => comment.user?.login === 'github-actions[bot]' && comment.body?.includes(marker))) {
      await api.createComment({...args, body: `${marker}\nPR #${pr.number} 已合入 \`dev\`。此 Issue 保持打开，等待修复随 \`main\` 发版。`});
    }
    issueIds.push(issue.node_id);
  }
  return [pr.node_id, ...issueIds];
}

function projectLocation(url) {
  const parsed = new URL(url);
  const match = /^\/(orgs|users)\/([a-z0-9-]+)\/projects\/([1-9]\d*)(?:\/views\/[1-9]\d*)?\/?$/i.exec(parsed.pathname);
  if (parsed.origin !== 'https://github.com' || parsed.username || parsed.password || !match || !Number.isSafeInteger(Number(match[3]))) {
    throw new Error('MAIBOT_PROJECT_URL must identify a GitHub organization or user Projects v2 board.');
  }
  return {kind: match[1] === 'orgs' ? 'organization' : 'user', login: match[2], number: Number(match[3])};
}

async function syncProject({graphql, url, nodes, issueStatus = 'In Progress', prStatus = 'Done'}) {
  if (!nodes.length) return;
  const {kind, login, number} = projectLocation(url);
  const {owner} = await graphql(`query($login:String!, $number:Int!) {
    owner: ${kind}(login:$login) { projectV2(number:$number) {
      id field(name:"Status") { ... on ProjectV2SingleSelectField { id options { id name } } }
    } }
  }`, {login, number});
  const project = owner?.projectV2;
  if (!project?.field?.options) throw new Error('The project token must have access to a board with a Status single-select field.');
  const items = nodes.map((contentId, index) => {
    const name = index === 0 ? prStatus : issueStatus;
    const option = project.field.options.find(entry => entry.name === name);
    if (!option) throw new Error(`Missing project Status option: ${name}`);
    return {contentId, optionId: option.id};
  });
  for (const {contentId, optionId} of items) {
    // GitHub returns the existing item when its content already belongs to the project.
    const result = await graphql(`mutation($project:ID!, $content:ID!) {
      addProjectV2ItemById(input:{projectId:$project,contentId:$content}) {
        item { id fieldValueByName(name:"Status") { ... on ProjectV2ItemFieldSingleSelectValue { optionId } } }
      }
    }`, {project: project.id, content: contentId});
    const {item} = result.addProjectV2ItemById;
    if (item.fieldValueByName?.optionId === optionId) continue;
    await graphql(`mutation($project:ID!, $item:ID!, $field:ID!, $option:String!) {
      updateProjectV2ItemFieldValue(input:{projectId:$project,itemId:$item,fieldId:$field,value:{singleSelectOptionId:$option}}) { projectV2Item { id } }
    }`, {project: project.id, item: item.id, field: project.field.id, option: optionId});
  }
}

module.exports = {closingIssues, markDevFixes, projectLocation, syncProject};
