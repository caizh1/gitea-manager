/* 在后台浏览器验证重审按钮的权限、回执、重复点击和网络故障。 */
const { after, before, test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require('../frontend/node_modules/playwright');

const script = fs.readFileSync(require.resolve('../backend/ai_review/assets/progress.js'), 'utf8');
const origin = 'http://gitea.test';
const pr = '/git/team/code/pulls/7';
const head = 'b'.repeat(40);
const mark = '<!-- ai-review:summary:v1 -->';
let browser;
before(async () => { browser = await chromium.launch({headless: true}); });
after(async () => { await browser?.close(); });

async function open(t, {status = 'failed', user = '42', closed = false, form = true, engine = 'pr_agent_native', reply} = {}) {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  t.after(() => page.close());
  const requests = [];
  const payload = {version: 1, repository_id: 4, repository: 'team/code', number: 7, enabled: true,
    job: 'a'.repeat(32), head, current_head: head, generation: 1, job_generation: 1, sequence: 1,
    status, review_engine: engine, native_epoch: 0, native_partial: false, stage: '', detail: '', error: '',
    units_completed: 0, units_total: null, received_at: 1, started_at: 1, finished_at: null, checked_at: 2,
    lease_until: null, findings: null, review_id: null, review_fragment: '', coverage: null};
  const content = '&lt;!-- ai-review:progress:v1:' + Buffer.from(JSON.stringify(payload)).toString('base64url') + ' --&gt;';
  const row = status ? '<div data-comment-id="5" data-author-id="9">' + mark.replace('<','&lt;') + content + '</div>' : '';
  const html = '<!doctype html><meta charset="utf-8"><div class="repository view issue pull"><header class="issue-title-header"></header></div>' +
    (form ? '<form id="comment-form"><textarea name="content">草稿</textarea></form>' : '') +
    `<template id="ai-review-page-data" data-repository-id="4" data-repository="team/code" data-number="7" data-head="${head}" data-closed="${closed}" data-review-user="${user}">${row}</template>` +
    '<script src="/widget.js" data-review-base="/git" data-review-bots="9" defer></script>';
  await page.route('**/*', async route => {
    const request = route.request();
    if (request.method() === 'POST') {
      requests.push({path: new URL(request.url()).pathname, fields: [...new URLSearchParams(request.postData())]});
      if (reply) return reply(route);
      return route.fulfill({json: {redirect: pr + '#issuecomment-21'}});
    }
    if (request.url() === origin + '/widget.js') return route.fulfill({contentType: 'text/javascript; charset=utf-8', body: script});
    return route.fulfill({contentType: 'text/html; charset=utf-8', body: html});
  });
  const loaded = page.waitForResponse(r => r.url() === origin + pr && r.request().resourceType() === 'fetch');
  await page.goto(origin + pr + '/files');
  await loaded;
  await page.locator('#ai-review-progress[data-status]').waitFor();
  const button = page.getByRole('button', {name: '重新审查'});
  return {page, button, requests};
}

test('当前提交失败时双击只发表一次普通命令，刷新后仍在等待，草稿保留', async t => {
  const {page, button, requests} = await open(t);
  await button.evaluate(el => { el.click(); el.click(); });
  await page.getByText('已发表 /review 评论，等待审查结果。').waitFor();
  assert.deepEqual(requests, [{path: '/git/team/code/issues/7/comments', fields: [['content','/review']]}]);
  assert.equal(await page.locator('textarea').inputValue(), '草稿');
  assert.equal(await button.isDisabled(), true);
  await page.reload();
  await button.waitFor();
  assert.equal(await button.isDisabled(), true);
});

test('没有状态记录的原生仓库也能发起审查', async t => {
  const {button} = await open(t, {status: null});
  await button.waitFor();
  assert.equal(await button.isEnabled(), true);
});

for (const [reason, options] of [
  ['未登录或未接入原生通道', {user: ''}], ['没有原生评论表单', {form: false}], ['PR 已关闭', {closed: true}],
  ['已有任务正在执行', {status: 'running'}], ['审查已成功', {status: 'succeeded'}], ['当前任务由 Codex 执行', {engine: 'codex_cli'}],
]) {
  test(reason + '时隐藏重审入口', async t => {
    const {button, requests} = await open(t, options);
    assert.equal(await button.isVisible(), false); assert.deepEqual(requests, []);
  });
}

for (const [reason, reply] of [
  ['写入后网络中断', route => route.abort()], ['其他 PR 的回执', route => route.fulfill({json: {redirect: '/other/pulls/7#issuecomment-5'}})],
  ['登录页返回成功状态码', route => route.fulfill({contentType: 'text/html', body: '请登录'})],
]) {
  test(reason + '时不提示评论已发出，也不自动重复提交', async t => {
    const {page, button, requests} = await open(t, {reply});
    await button.click();
    await page.getByText('发送结果待确认，请先在 PR 对话中核对 /review 评论。').waitFor();
    assert.equal(await button.isDisabled(), true); assert.equal(requests.length, 1);
  });
}

test('权限被撤销后显示 Gitea 的拒绝结果', async t => {
  const {page, button} = await open(t, {reply: route => route.fulfill({status: 403})});
  await button.click();
  await page.getByText('Gitea 拒绝了评论，请检查登录状态和评论权限。').waitFor();
});
