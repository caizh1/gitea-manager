// 使用真实路由与页面、固定接口替身验证导航生命周期，不访问用户服务或业务数据。
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const http = require('node:http')
const { pathToFileURL } = require('node:url')
const { createRequire } = require('node:module')
const frontendRequire = createRequire(path.join(__dirname, '../frontend/package.json'))
const { chromium } = frontendRequire('playwright')

const root = path.resolve(__dirname, '..')
const output = path.resolve(process.env.NAVIGATION_OUTPUT_DIR || path.join(root, 'work/route-navigation'))
const sourceMode = process.argv.includes('--source')
const mode = sourceMode ? '源码' : process.env.NAVIGATION_BASE_URL ? '交付镜像' : '生产构建'
const capabilities = ['dashboard', 'servers', 'backups', 'restore', 'settings', 'schedules', 'mirrors',
  'statistics', 'svn_migrations', 'git_migrations', 'repository_policies', 'approval_rules', 'ai_reviews',
  'commit_gates', 'access', 'management', 'alerts']
const admin = { authenticated: true, needs_config: false, csrf_token: '隔离测试令牌', organizations: [],
  capabilities, user: { id: 1, username: '隔离管理员', display_name: '隔离管理员', is_platform_admin: true,
    auth_source: 'local', must_change_password: false } }
const servers = [{ id: 1, name: '隔离测试服务器', host: '127.0.0.1', role: 'primary', status: 'online',
  gitea_port: 3000, is_local: true, version: '1.26.4', repo_count: 0, user_count: 1 }]
const repositories = [{ id: 1, server_id: 1, server_name: servers[0].name, repo_name: '隔离导航仓库', enabled: true }]
const publicationTask = { id: 'navigation-publication', repository: 1, number: 1, status: 'succeeded',
  stage: '自动发布完成', created: 1700000000, updated: 1700000000 }
const nativePR = 'https://gitea.example/qa/code/pulls/17'
const nativeAttempts = ['failed', 'succeeded'].map((status, index) => ({
  id: 'pr-agent-' + String(index + 1).repeat(32), native_pr_agent: true, repository: 1, number: 17, status,
  stage: index ? '已完成' : '执行失败', progress: { head: 'a'.repeat(40), label: index ? '已完成' : '执行失败' },
  created: 1700000100 + index * 60, updated: 1700000110 + index * 60,
  started_at: 1700000100 + index * 60, finished_at: 1700000110 + index * 60,
  pr_url: nativePR, report_url: index ? nativePR + '#issuecomment-23' : '',
}))
const gitFailureTask = { id: 'navigation-git-failure', repository: 1, number: 2, status: 'failed',
  error: 'Git 仓库认证失败，请核对审查机器人凭据及仓库读取权限',
  diagnostic: { source: 'git_source', error_code: 'GIT_SOURCE_FAILED', phase: 'fetch',
    reason: 'authentication', exit_code: 128, git_error: 'fatal: Authentication failed for [仓库地址]' } }
const preflightTask = { id: 'navigation-preflight-details', repository: 1, number: 3, status: 'incomplete',
  error: '源码证据存在 2 项缺口。first.py · 旧侧第 66 行无法无损解码',
  configuration: { engine: 'pr_agent' }, result: { coverage: { complete: false } },
  snapshot: { coverage: { complete: false, skipped: [
    { path: 'first.py', reason: '旧侧第 66 行无法无损解码' },
    { path: 'second.py', reason: '第二个文件缺少备用编码' },
  ] } } }
const datasetItem = { id: 'navigation-sample', revision: 1, status: 'active', reference_ready: true,
  label: 'confirmed_defect', original: { title: '隔离导航样本', explanation: '固定样本用于核对页面加载与切换。' },
  path: 'example.py', correction: '隔离验证说明' }
const ocrTaskId = '1'.repeat(32)
const ocrTarget = { id: ocrTaskId, batch: ocrTaskId, branch: 'main', sha: 'a'.repeat(40), state: 'complete',
  repository_name: '隔离导航仓库', created: 1700000000, updated: 1700000010,
  completed: 1, total: 1, excluded: 0, failures: 0, findings: 0, formats: ['html'], tokens: 10, scope: [] }
const ocrProfiles = {
  custom: { model: '', api_base_url: '', configured: false, max_input_tokens: 58888 },
  inherited: { model: 'navigation-test-model', configured: true, max_input_tokens: 58888 },
}
let browser, server, vite, session = admin, delayServers = 0, delayReview = 0, failServers = false
const results = [], unknown = new Set(), errors = [], transitionWarnings = []
let serverReads = 0, documentLoads = 0
let completed = false

function fixture(url, method, payload) {
  const p = new URL(url).pathname
  if (p === '/api/session') return session
  if (p === '/api/servers') { serverReads++; return failServers ? { error: '隔离测试：服务器列表暂时不可用' } : servers }
  if (p === '/api/servers/1/detail') return { ...servers[0], detail: { backups: [], restores: [] } }
  if (p === '/api/settings') return { host_ip: '127.0.0.1' }
  if (p === '/api/dashboard/recent') return { recent_backups: [], recent_restores: [] }
  if (p === '/api/alerts/summary') return { active_count: 0, latest_alert: null }
  if (p === '/api/ai-review/attention') return { summary: { pr_count: 0 }, items: [], total: 0 }
  if (p.endsWith('/csrf')) return { token: '隔离测试令牌' }
  if (p === '/api/ai-review/config') return method === 'PUT' ? payload : {
    config: { enabled: false, engine: 'codex_cli', model: 'navigation-test-model' }, health: [],
    changed_line_limits: { pr_agent: 30000, codex_cli: 1200, opencode_native: 1200 },
    engine_budgets: { pr_agent: { model_max_output_tokens: 393216, model_context_tokens: 1000000,
      task_timeout_seconds: 3600, review_timeout_seconds: 3600, model_request_timeout_seconds: 3600,
      thinking_protocol: 'deepseek', thinking_enabled: true, reasoning_effort: 'high' } },
  }
  if (p === '/api/ai-review/ocr/profiles') {
    if (method === 'PUT') {
      assert.deepEqual(payload, { mode: 'inherit', max_input_tokens: 1000000 })
      ocrProfiles.inherited.max_input_tokens = payload.max_input_tokens
    }
    return ocrProfiles
  }
  if (p === '/api/ai-review/ocr/tasks') return { items: [ocrTarget], now: 1700000010 }
  if (p === '/api/ai-review/ocr/plans') return { items: [] }
  if (p === '/api/ai-review/ocr/tasks/' + ocrTaskId) return { task: ocrTarget, events: [], now: 1700000010 }
  if (p === '/api/ai-review/ocr/batches/' + ocrTaskId) return { items: [ocrTarget] }
  if (p === '/api/ai-review/ocr/tasks/' + ocrTaskId + '/report') return { repository: ocrTarget.repository_name,
    branch: 'main', sha: ocrTarget.sha, completed: 1, total: 1, excluded: 0, findings: [], scope: [], seconds: 10, tokens: 10 }
  if (p === '/api/ai-review/repositories') return repositories
  if (p === '/api/ai-review/servers') return servers
  if (p === '/api/ai-review/statistics') return null
  if (p === '/api/ai-review/tasks') return { items: [nativeAttempts[1], nativeAttempts[0], publicationTask], total: 3 }
  const nativeAttempt = nativeAttempts.find(row => p === '/api/ai-review/tasks/' + row.id)
  if (nativeAttempt) return nativeAttempt
  if (p === '/api/ai-review/tasks/navigation-git-failure') return gitFailureTask
  if (p === '/api/ai-review/tasks/navigation-preflight-details') return preflightTask
  if (p === '/api/ai-review/tasks/navigation-preflight-summary') return { ...preflightTask, id: 'navigation-preflight-summary', snapshot: null }
  if (/^\/api\/ai-review\/tasks\/navigation-preflight-(?:details|summary)\/context-reads$/.test(p)) return { items: [], total: 0 }
  if (/^\/api\/ai-review\/tasks\/navigation-preflight-(?:details|summary)\/issues$/.test(p)) return { items: [], total: 0, page: 1, checks: {} }
  if (p === '/api/ai-review/tasks/navigation-git-failure/issues') return { items: [], total: 0, page: 1, checks: {} }
  if (p === '/api/ai-review/repositories/1/dataset') return {
    items: [datasetItem], total: 1, pending_events: 0, sync_error: '',
  }
  if (p === '/api/ai-review/repositories/1/dataset/navigation-sample/history') return [datasetItem]
  if (p === '/api/repository-policies/schema') return { fields: [] }
  if (p === '/api/access/directory') return { enabled: false }
  if (p === '/api/approval-rules/policies' || p === '/api/approval-rules/native-governance') return { items: [] }
  if (p === '/api/management/status') return { runtime: { ready: false, reason: '隔离导航验收不启动执行器' }, csrf: '隔离测试令牌' }
  if (p === '/api/management/ssh-public-key') return { public_key: '隔离测试公钥占位' }
  if (p === '/api/management/diagnostics') return { reports: [] }
  if (p === '/api/management/discover' && method === 'POST') return { instances: [], diagnostic_id: null }
  if (/^\/api\/(svn|git)-migrations\/status$/.test(p)) return { worker: { online: false } }
  if (p === '/api/git-migrations/account-mappings/1') return { id: 1, status: 'succeeded', rows: [],
    stats: { total: 0, confirmed: 0 }, revision: 1, ready: false }
  if (p === '/api/git-migrations/preflights/1') return { id: 1, status: 'blocked', result: { checks: [] } }
  if (/^\/api\/svn-migrations\/(runs|preflights|plans)\/\d+$/.test(p)) return { error: '隔离测试：详情记录不存在' }
  if (p === '/api/engineering-activity/1/options') return {
    repositories: [], teams: [], settings: { labels: ['bug'], teams: [], paths: {} }, collection: { status: 'disabled' } }
  if (p === '/api/engineering-activity/1/dashboard') return {
    summary: {}, series: [], people: [], ranking: [], daily: [], total_rows: 0, page_size: 30,
    coverage: { repositories: 0, synced: 0, partial: false }, collection: { status: 'disabled' } }
  if (p === '/api/statistics/1/overview') return { total_commits: 0, total_code_lines: 0, total_doc_lines: 0,
    total_other_lines: 0, total_repos: 0, top_languages: [] }
  if (/^\/api\/statistics\/1\/authors\/[^/]+$/.test(p)) return { total_commits: 0, total_additions: 0, total_deletions: 0, repo_count: 0 }
  if (p.startsWith('/api/statistics/1/')) return []
  if (['/api/backups', '/api/restore-tasks', '/api/schedules', '/api/mirrors', '/api/commit-rules',
    '/api/commit-gates/repos', '/api/alerts',
    '/api/repository-policies/servers', '/api/access/accounts', '/api/access/organizations'].includes(p)) return []
  if (/^\/api\/(svn|git)-migrations\/(sources|plans|runs|targets)$/.test(p)) return []
  unknown.add(method + ' ' + p)
  return { error: '隔离测试未定义的接口' }
}

async function startServer() {
  if (process.env.NAVIGATION_BASE_URL) return process.env.NAVIGATION_BASE_URL
  if (sourceMode) {
    const { createServer } = await import(pathToFileURL(path.join(root, 'frontend/node_modules/vite/dist/node/index.js')))
    vite = await createServer({ root: path.join(root, 'frontend'), server: { middlewareMode: true }, appType: 'spa' })
  }
  server = http.createServer((request, response) => {
    if (vite) return vite.middlewares(request, response)
    const dist = path.join(root, 'frontend/dist')
    const candidate = path.resolve(dist, '.' + new URL(request.url, 'http://localhost').pathname)
    const file = candidate.startsWith(dist + path.sep) && fs.existsSync(candidate) && fs.statSync(candidate).isFile()
      ? candidate : path.join(dist, 'index.html')
    response.writeHead(200, { 'Content-Type': ({ '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html' })[path.extname(file)] || 'application/octet-stream' })
    fs.createReadStream(file).pipe(response)
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  return `http://127.0.0.1:${server.address().port}`
}

async function navigate(page, target) {
  await page.evaluate(async target => {
    await document.querySelector('#app').__vue_app__.config.globalProperties.$router.push(target)
  }, target)
}

async function ready(page, expected) {
  await page.waitForFunction(expected => {
    const root = document.querySelector('.app-main'), child = root?.firstElementChild
    return child && getComputedStyle(child).opacity !== '0' && root.innerText.trim()
      && !root.querySelector('.page-enter-active, .page-leave-active')
      && (!expected || root.innerText.includes(expected))
  }, expected, { timeout: 5000 })
}

async function serverReady(page) {
  await ready(page, '服务器管理')
  await page.locator('.el-table__body').getByText('隔离测试服务器', { exact: true }).waitFor({ timeout: 5000 })
}

async function reviewReady(page, target) {
  if (target.startsWith('/ai-reviews/ocr')) {
    const heading = target.endsWith('/report') ? '扫描报告' : target.includes('/tasks/') ? '扫描进度' :
      target.endsWith('/new') ? '扫描配置' : target.endsWith('/models') ? '模型配置' : '整仓扫描'
    await ready(page, heading)
    await page.getByRole('heading', { name: heading, exact: true }).waitFor()
    if (target.endsWith('/report')) {
      await page.getByRole('region', { name: '报告概览' }).getByText('1 / 1', { exact: true }).waitFor()
    }
    if (target.includes('/tasks/') && !target.endsWith('/report')) {
      await page.getByRole('region', { name: '扫描概览' }).getByText('1 / 1 个文件', { exact: true }).waitFor()
      await page.getByRole('region', { name: '批次目标' }).getByText('1 / 1', { exact: true }).waitFor()
    }
    return
  }
  const headings = { '/ai-reviews': 'PR 审查', '/ai-reviews/repositories': '审查仓库',
    '/ai-reviews/settings': '模型与设置', '/ai-reviews/dataset': '审查经验数据集' }
  await ready(page, headings[target])
  await page.waitForFunction(target => location.pathname === target, target)
  if (target === '/ai-reviews') {
    await page.getByRole('heading', { name: 'PR 审查', exact: true }).waitFor()
    await page.locator('.app-header .breadcrumb-current').filter({ hasText: /^PR 审查$/ }).waitFor()
  } else if (target === '/ai-reviews/settings') {
    await page.getByLabel('模型', { exact: true }).waitFor()
    await page.waitForFunction(() => [...document.querySelectorAll('.review-page input')]
      .some(input => input.value === 'navigation-test-model'))
  } else if (target === '/ai-reviews/dataset') {
    await page.getByRole('combobox', { name: '数据集仓库' }).waitFor()
  } else if (target === '/ai-reviews/repositories') {
    await page.locator('.repository-table').getByText('隔离导航仓库', { exact: true }).waitFor()
  } else {
    await page.getByRole('button', { name: '详情', exact: true }).waitFor()
  }
}

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const base = await startServer()
  browser = await chromium.launch({ headless: true })
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
  await context.route(/^https?:\/\/[^/]+\/api\//, async route => {
    const p = new URL(route.request().url()).pathname
    const data = fixture(route.request().url(), route.request().method(), route.request().postDataJSON())
    if (p === '/api/servers' && delayServers) await new Promise(resolve => setTimeout(resolve, delayServers))
    if (p.startsWith('/api/ai-review/') && delayReview) await new Promise(resolve => setTimeout(resolve, delayReview))
    const failure = (p === '/api/servers' && failServers) || /^\/api\/svn-migrations\/(runs|preflights|plans)\/\d+$/.test(p)
    await route.fulfill({ status: failure ? 503 : 200, contentType: 'application/json', body: JSON.stringify(data) }).catch(() => {})
  })
  const page = await context.newPage()
  page.setDefaultTimeout(10000)
  page.on('request', request => { if (request.isNavigationRequest() && request.frame() === page.mainFrame()) documentLoads++ })
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => {
    if (message.type() === 'warning' && /Transition.*non-element|non-element root.*animated/i.test(message.text())) transitionWarnings.push(message.text())
  })
  await page.goto(base + '/servers')
  await serverReady(page)

  const reviewMenus = [
    ['PR 审查', '/ai-reviews'], ['模型与设置', '/ai-reviews/settings'],
    ['经验数据集', '/ai-reviews/dataset'], ['仓库管理', '/ai-reviews/repositories'],
  ]
  const initialLoads = documentLoads
  for (let round = 0; round < 3; round++) {
    for (const [name, target] of reviewMenus) {
      await page.getByRole('menuitem', { name, exact: true }).click()
      await reviewReady(page, target)
    }
    await page.getByRole('menuitem', { name: '服务器管理', exact: true }).click()
    await serverReady(page)
  }
  assert.equal(documentLoads, initialLoads, '页面往返必须通过前端路由完成，不能依赖浏览器刷新')
  results.push({ 场景: '四个审查入口与服务器页连续往返', 轮次: 3, 浏览器刷新次数: 0, 结果: '通过' })

  await navigate(page, '/ai-reviews/dataset'); await reviewReady(page, '/ai-reviews/dataset')
  await page.locator('.dataset-toolbar .el-select__wrapper').first().click()
  await page.getByRole('option', { name: '隔离测试服务器 / 隔离导航仓库', exact: true }).click()
  await page.locator('.dataset-panel').getByText('隔离导航样本', { exact: true }).waitFor()
  await page.getByRole('button', { name: '原文与修订' }).click()
  const drawer = page.getByRole('dialog', { name: '样本原文与不可变修订' })
  await drawer.getByText('固定样本用于核对页面加载与切换。', { exact: true }).waitFor()
  await page.keyboard.press('Escape')
  await drawer.waitFor({ state: 'hidden' })
  await navigate(page, '/ai-reviews'); await reviewReady(page, '/ai-reviews')
  assert.equal(await page.getByRole('button', { name: /确认发布|核对发布|确认未发布/ }).count(), 0)
  const nativeRows = page.getByRole('row').filter({ hasText: '隔离导航仓库 #17' }).filter({ hasText: 'PR-Agent' })
  await nativeRows.nth(1).waitFor()
  assert.equal(await nativeRows.count(), 2)
  await nativeRows.filter({ hasText: '执行失败' }).waitFor()
  await nativeRows.filter({ hasText: '已完成' }).getByRole('button', { name: '详情' }).click()
  const nativeDetail = page.getByRole('region', { name: 'PR-Agent 审查详情' })
  await nativeDetail.getByText(nativeAttempts[1].progress.head, { exact: true }).waitFor()
  assert.equal(await nativeDetail.getByRole('link', { name: '打开 Gitea 报告' }).getAttribute('href'), nativeAttempts[1].report_url)
  await nativeDetail.getByRole('button', { name: '返回列表' }).click()
  results.push({ 场景: '同一提交的原生首审与重审分别在任务表显示，详情可打开本次报告', 结果: '通过' })
  await navigate(page, '/ai-reviews?tab=tasks&task=navigation-git-failure')
  const failure = page.getByLabel('任务失败详情', { exact: true })
  await failure.locator(':scope > summary').click()
  await failure.getByText('fetch', { exact: true }).waitFor()
  await failure.getByText('128', { exact: true }).waitFor()
  await failure.getByText(gitFailureTask.diagnostic.git_error, { exact: true }).waitFor()
  results.push({ 场景: '真实任务详情显示 Git 失败阶段、退出码和脱敏原因', 结果: '通过' })
  await page.getByRole('button', { name: '返回完整列表', exact: true }).click()
  await navigate(page, '/ai-reviews?tab=tasks&task=navigation-preflight-details')
  await page.getByRole('tab', { name: '变更与覆盖（2 组缺口）', exact: true }).click()
  await page.getByText('second.py', { exact: true }).click()
  await page.getByText('第二个文件缺少备用编码', { exact: true }).waitFor()
  await navigate(page, '/ai-reviews?tab=tasks&task=navigation-preflight-summary')
  await page.getByRole('tab', { name: '变更与覆盖（2 项缺口）', exact: true }).click()
  await page.getByText('失败摘要记录了 2 项源码缺口', { exact: true }).waitFor()
  assert.equal(await page.getByRole('tab', { name: /0 组缺口/ }).count(), 0)
  results.push({ 场景: '失败任务显示固定快照的两项明细，只有摘要时保留缺口数', 结果: '通过' })
  await page.getByRole('button', { name: '返回完整列表', exact: true }).click()
  await navigate(page, '/ai-reviews/settings'); await reviewReady(page, '/ai-reviews/settings')
  await page.locator('.el-select').filter({ has: page.getByRole('combobox', { name: '执行引擎', exact: true }) }).click()
  await page.getByRole('option', { name: 'PR-Agent 原生审查（Linux amd64）', exact: true }).click()
  await page.getByText('PR-Agent 原生差异审查', { exact: true }).waitFor()
  await page.getByText('通过仓库管理接入后，由 PR-Agent 自动分块，直接在 Gitea 发布结果。', { exact: true }).waitFor()
  await page.getByRole('button', { name: '应用 PR-Agent 实测预算', exact: true }).click()
  await page.locator('.el-radio').filter({ has: page.getByRole('radio', { name: /low/ }) }).click()
  const savedRequest = page.waitForRequest(request => request.method() === 'PUT' && new URL(request.url()).pathname === '/api/ai-review/config')
  await page.getByRole('button', { name: '保存设置', exact: true }).click()
  const selected = (await savedRequest).postDataJSON()
  assert.equal(selected.engine, 'pr_agent')
  assert.equal(selected.model, 'navigation-test-model')
  assert.equal(selected.model_max_output_tokens, 393216)
  assert.equal(selected.task_timeout_seconds, 3600)
  assert.equal(selected.reasoning_effort, 'low')
  assert.equal(selected.thinking_enabled, true)
  await page.getByText('设置已保存，并发上限已生效；资源预算用于新任务', { exact: true }).waitFor()
  assert.equal(await page.getByRole('switch').nth(1).getAttribute('aria-checked'), 'true')
  await page.screenshot({ path: path.join(output, 'pr-agent-settings.png'), fullPage: true })
  await page.locator('.el-select').filter({ has: page.getByRole('combobox', { name: '执行引擎', exact: true }) }).click()
  await page.getByRole('option', { name: '原生 OpenCode 会话（已弃用）', exact: true }).click()
  await page.getByText('OpenCode 执行器已弃用，后续新功能支持 Codex 和 PR-Agent。', { exact: true }).waitFor()
  results.push({ 场景: 'PR-Agent引擎及思考档位保存，OpenCode保持弃用提示', 结果: '通过' })
  await navigate(page, '/servers'); await serverReady(page)
  assert.equal(documentLoads, initialLoads, '弹窗关闭后的导航不能刷新页面')
  results.push({ 场景: '数据集加载、历史抽屉和自动发布页面导航', 结果: '通过' })

  for (const target of ['/ai-reviews/settings', '/ai-reviews/dataset']) {
    await page.goto(base + target); await reviewReady(page, target)
    const directLoads = documentLoads
    await navigate(page, '/servers'); await serverReady(page)
    await navigate(page, target); await reviewReady(page, target)
    assert.equal(documentLoads, directLoads, '直接打开后的往返不能依赖刷新')
    await page.goBack(); await serverReady(page)
    await page.goForward(); await reviewReady(page, target)
    assert.equal(documentLoads, directLoads, '浏览器前进后退不能重新加载页面')
    await page.screenshot({ path: path.join(output, `${sourceMode ? 'source' : 'build'}-${target.split('/').at(-1)}.png`) })
    results.push({ 场景: '直接打开后往返及前进后退', 地址: target, 结果: '通过' })
  }

  const navigationLoads = documentLoads
  const paths = await page.evaluate(() => document.querySelector('#app').__vue_app__.config.globalProperties.$router.getRoutes()
    .filter(route => !route.redirect).map(route => route.path.replace(/:name\b/g, '测试作者').replace(/:\w+/g, '1')))
  for (let index = 0; index < paths.length; index++) {
    paths[index] = paths[index].replace('/ai-reviews/ocr/tasks/1', '/ai-reviews/ocr/tasks/' + ocrTaskId)
  }
  for (const target of paths) {
    await navigate(page, target + (target.startsWith('/statistics') ? '?server_id=1' : ''))
    try {
      if (target.startsWith('/ai-reviews/ocr')) await reviewReady(page, target)
      else await ready(page)
    } catch (error) { throw new Error(`导航入口 ${target}：${error.message}`) }
    // 留出正常的异步回填时间，确保不是只检查尚未完成加载的骨架。
    await page.waitForTimeout(150)
    await navigate(page, '/servers')
    await serverReady(page)
    results.push({ 场景: '页面往返', 地址: target, 结果: '通过' })
  }
  console.log(`${mode}：${paths.length} 个路由入口往返通过`)

  const ocrModelsPath = '/ai-reviews/ocr/models'
  await navigate(page, ocrModelsPath); await reviewReady(page, ocrModelsPath)
  const inputLimit = page.getByRole('spinbutton', { name: 'OCR 输入上限' })
  await page.locator('input[aria-label="OCR 输入上限"]').waitFor()
  assert.equal(await inputLimit.inputValue(), '58888')
  await inputLimit.fill('1000000')
  await inputLimit.press('Tab')
  const savedOcrProfile = page.waitForResponse(response =>
    response.url().endsWith('/api/ai-review/ocr/profiles') && response.request().method() === 'PUT')
  await page.getByRole('button', { name: '保存配置' }).click()
  assert.equal((await savedOcrProfile).status(), 200)
  await navigate(page, '/servers'); await serverReady(page)
  await navigate(page, ocrModelsPath); await reviewReady(page, ocrModelsPath)
  await page.waitForFunction(() => document.querySelector('input[aria-label="OCR 输入上限"]')?.value === '1000000')
  await page.locator('label.el-radio').filter({ has: page.getByRole('radio', { name: 'OCR 专用' }) }).click()
  assert.equal(await inputLimit.inputValue(), '58888')
  results.push({ 场景: 'OCR 模型输入上限独立保存并重新载入', 结果: '通过' })

  for (const reviewPath of ['/ai-reviews/settings', '/ai-reviews/dataset']) {
    await navigate(page, reviewPath); await reviewReady(page, reviewPath)
    for (const target of paths.filter(target => target !== reviewPath)) {
      await navigate(page, target + (target.startsWith('/statistics') ? '?server_id=1' : ''))
      if (target.startsWith('/ai-reviews')) await reviewReady(page, target)
      else await ready(page)
      await page.waitForTimeout(150)
      await navigate(page, reviewPath); await reviewReady(page, reviewPath)
      results.push({ 场景: '故障页面与其他路由逐一往返', 起点: reviewPath, 目标: target, 结果: '通过' })
    }
  }
  console.log(`${mode}：两个故障页面与其余全部路由逐一往返通过`)

  for (const reducedMotion of ['no-preference', 'reduce']) {
    await page.emulateMedia({ reducedMotion })
    for (const gap of [0, 25, 120, 300]) {
      for (let round = 0; round < 3; round++) {
        for (const name of ['PR 审查', '模型与设置', '经验数据集', '仓库管理', '备份管理', '恢复操作', '系统设置', '定时任务', '服务器管理']) {
          await page.getByRole('menuitem', { name, exact: true }).evaluate(node => node.click())
          if (gap) await page.waitForTimeout(gap)
        }
        await serverReady(page)
      }
      results.push({ 场景: '连续菜单切换', 动画: reducedMotion, 点击间隔毫秒: gap, 轮次: 3, 结果: '通过' })
    }
  }

  delayReview = 350
  for (let round = 0; round < 3; round++) {
    await navigate(page, '/ai-reviews/settings'); await ready(page, '模型与设置')
    await page.waitForTimeout(30)
    await navigate(page, '/ai-reviews/dataset'); await ready(page, '审查经验数据集')
    await navigate(page, '/servers'); await serverReady(page)
    await navigate(page, '/ai-reviews/settings'); await reviewReady(page, '/ai-reviews/settings')
  }
  delayReview = 0
  results.push({ 场景: '审查接口延迟期间离开并重新进入', 轮次: 3, 结果: '通过' })

  delayServers = 250
  for (let round = 0; round < 3; round++) {
    await navigate(page, '/settings'); await ready(page, '系统设置')
    await navigate(page, '/servers'); await page.waitForTimeout(30)
    await navigate(page, '/backups'); await ready(page, '备份管理')
    await navigate(page, '/servers'); await serverReady(page)
  }
  delayServers = 0
  results.push({ 场景: '列表请求未完成时离开并返回', 轮次: 3, 结果: '通过' })

  await navigate(page, '/settings'); await ready(page, '系统设置')
  failServers = true
  await navigate(page, '/servers'); await ready(page, '服务器管理')
  await page.getByText('隔离测试：服务器列表暂时不可用', { exact: true }).waitFor()
  failServers = false
  await navigate(page, '/settings'); await ready(page, '系统设置')
  await navigate(page, '/servers'); await serverReady(page)
  // 当前列表缺少本地 catch，失败请求的未处理拒绝是已有行为，单独记录，不能伪装成导航故障。
  const requestFailures = errors.splice(0).filter(error => !/Request failed with status code 503/.test(error))
  assert.deepEqual(requestFailures, [], '不能出现页面渲染异常')
  assert.equal(documentLoads, navigationLoads, '全部路由、快速切换及异常恢复必须无需浏览器刷新')
  results.push({ 场景: '列表接口失败后重新进入可恢复', 结果: '通过', 已有非阻塞行为: '请求失败会产生未处理的 Promise 拒绝，界面错误提示及后续导航正常' })

  session = { ...admin, user: { ...admin.user, id: 2, is_platform_admin: false }, organizations: [
    { binding_id: 1, server_id: 1, organization_id: 1, organization_name: '隔离测试组织', server_name: servers[0].name }],
    capabilities: ['dashboard', 'servers', 'settings', 'ai_reviews'] }
  await page.reload(); await serverReady(page)
  await navigate(page, '/dashboard'); await ready(page, '隔离测试组织')
  await navigate(page, '/settings'); await ready(page, '系统设置')
  await navigate(page, '/servers'); await serverReady(page)
  results.push({ 场景: '组织管理员仪表盘根组件分支', 结果: '通过' })
  await navigate(page, '/ai-reviews/dataset'); await reviewReady(page, '/ai-reviews/dataset')
  await navigate(page, '/ai-reviews/repositories'); await reviewReady(page, '/ai-reviews/repositories')
  await navigate(page, '/ai-reviews/settings'); await ready(page, '无权访问此功能')
  await navigate(page, '/ai-reviews/dataset'); await reviewReady(page, '/ai-reviews/dataset')
  await navigate(page, '/servers'); await serverReady(page)
  results.push({ 场景: '组织管理员审查页与无权访问页面往返', 结果: '通过' })
  await page.screenshot({ path: path.join(output, sourceMode ? 'source-final.png' : 'build-final.png') })

  assert.deepEqual(errors, [], '不能出现新增页面渲染异常')
  assert.deepEqual(transitionWarnings, [], '不能出现非元素根节点动画告警')
  assert.deepEqual([...unknown], [], '接口替身必须覆盖所有实际请求')
  assert.ok(serverReads >= paths.length, '返回服务器页面后必须重新查询列表')
  completed = true
  console.log(`${mode}：全部导航验证通过，服务器列表查询 ${serverReads} 次`)
}

main().catch(error => { results.push({ 场景: '验收失败', 原因: error.message }); console.error(error); process.exitCode = 1 }).finally(async () => {
  fs.mkdirSync(output, { recursive: true })
  fs.writeFileSync(path.join(output, sourceMode ? 'source.json' : process.env.NAVIGATION_BASE_URL ? 'image.json' : 'build.json'), JSON.stringify({
    状态: completed ? '通过' : '失败',
    范围: `${mode}、真实页面与路由、隔离接口、后台浏览器；不代表真实业务或生产环境验收`, 场景: results,
    浏览器异常: errors, 动画告警: transitionWarnings, 未覆盖接口: [...unknown], 服务器查询次数: serverReads,
  }, null, 2) + '\n')
  await browser?.close(); await vite?.close()
  if (server) await new Promise(resolve => server.close(resolve))
})
