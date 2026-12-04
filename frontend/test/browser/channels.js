// 使用实际前端页面和合成频道接口，验证浏览器中的导航、配置及扫码流程。
async (page, { origin, screenshotDirectory }) => {
  const check = (condition, description) => {
    if (!condition) throw new Error(description)
  }
  const records = []
  const writes = []
  const errors = []
  const shortButton = (dialog, label) =>
    dialog.locator('.ant-modal-footer').getByRole('button', { name: new RegExp(label.split('').join('\\s*')) })
  let listUnavailable = true
  let registrationPending = false
  let registrationCancelled = false
  page.on('pageerror', (error) => errors.push(error.message))
  await page.addInitScript(() => {
    localStorage.setItem('user_token', 'fixture-token')
    localStorage.setItem('theme', localStorage.getItem('theme') || 'light')
  })
  await page.route('**/api/**', async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const method = request.method()
    let status = 200
    let data = {}
    if (path === '/api/auth/me') {
      data = { id: 1, uid: 'fixture-user', username: '频道验收', role: 'superadmin' }
    } else if (path === '/api/system/discovery') {
      data = { capabilities: { features: { knowledge: false } } }
    } else if (path === '/api/system/info') {
      data = { success: true, data: { branding: { name: '智枢', logo: '/favicon.svg' } } }
    } else if (path === '/api/projects') {
      data = [{ id: 'workspace-1', name: '频道工作目录' }]
    } else if (path === '/api/archives') {
      data = { items: [], projects: [] }
    } else if (path === '/api/archives/retention') {
      data = { days: 30 }
    } else if (path === '/api/v1/agents/sessions') {
      data = { data: [], has_more: false }
    } else if (path === '/api/agent') {
      data = {
        agents: [
          { agent_id: 'default-chatbot', name: '频道智能体', can_run: true, is_default: true },
          { agent_id: 'unavailable-agent', name: '不可运行智能体', can_run: false }
        ]
      }
    } else if (path === '/api/channels') {
      if (method === 'POST') {
        const input = request.postDataJSON()
        writes.push(input)
        const { secrets, ...channel } = input
        const item = {
          ...channel,
          id: String(records.length + 1),
          enabled: false,
          status: 'disabled',
          configured_secrets: Object.keys(secrets || {})
        }
        records.push(item)
        data = item
      } else if (listUnavailable) {
        status = 503
      } else {
        data = records
      }
    } else if (path.startsWith('/api/channels/')) {
      const [, , , id, action] = path.split('/')
      const item = records.find((record) => record.id === id)
      if (action === 'logs') {
        data = [{ at: '2026-12-04T00:00:00Z', level: 'info', message: '机器人已订阅消息' }]
      } else if (action === 'registration') {
        if (method === 'POST') {
          registrationPending = true
          data = {
            request_id: 'registration-1',
            status: 'pending',
            qr_url: 'https://example.test/authorize/fixture'
          }
        } else {
          check(new URL(request.url()).searchParams.get('request_id') === 'registration-1', '缺少扫码请求 ID')
          if (method === 'DELETE') {
            registrationPending = false
            registrationCancelled = true
          }
          data = { request_id: 'registration-1', status: registrationPending ? 'scanned' : 'cancelled' }
        }
      } else if (method === 'PATCH') {
        const input = request.postDataJSON()
        writes.push(input)
        const { secrets, ...changes } = input
        for (const [key, value] of Object.entries(secrets || {})) {
          item.configured_secrets = item.configured_secrets.filter((name) => name !== key)
          if (value !== null) item.configured_secrets.push(key)
        }
        Object.assign(item, changes)
        if (changes.enabled !== undefined) item.status = changes.enabled ? 'connected' : 'disabled'
        data = item
      } else if (method === 'DELETE') {
        records.splice(records.indexOf(item), 1)
      }
    }
    await route.fulfill({ status, json: data })
  })

  await page.goto(`${origin}/channels`)
  await page.getByRole('heading', { name: '频道', exact: true }).waitFor()
  await page.getByRole('alert').filter({ hasText: '服务器内部错误' }).waitFor()
  const platformNav = page.getByRole('navigation', { name: '频道平台切换' })
  const platforms = ['飞书', 'QQ', '微信', '钉钉', '企业微信']
  const links = platformNav.getByRole('link')
  const current = platformNav.locator('[aria-current="page"]')
  const headerIcon = page.locator('.channel-heading img')
  check(
    (await links.allTextContents()).map((label) => label.trim()).join(',') === platforms.join(','),
    '平台顺序不一致'
  )
  const platformIcons = platformNav.locator('img.channel-platform-icon')
  check(await platformIcons.count() === platforms.length, '每个平台入口都应包含品牌图标')
  const iconUrls = await platformIcons.evaluateAll(async (images) => {
    await Promise.all(images.map((image) => image.decode()))
    return images.map((image) => image.currentSrc)
  })
  check(new Set(iconUrls).size === platforms.length, '平台入口复用了其他平台的图标')
  const verifySelection = async (name) => {
    check(await current.count() === 1 && (await current.textContent()).trim() === name, '当前平台应唯一高亮')
    await page.getByRole('heading', { name, exact: true }).waitFor()
    const currentIconSrc = await current.locator('img').getAttribute('src')
    check(await headerIcon.getAttribute('src') === currentIconSrc, '页头品牌图标与选中平台不匹配')
  }
  const verifyLayout = async (width) => {
    await page.setViewportSize({ width, height: 900 })
    const bounds = await links.evaluateAll((elements) => elements.map((element) => element.getBoundingClientRect().toJSON()))
    const content = await page.locator('.channels-main').boundingBox()
    check(bounds.every((item, index) =>
      item.left === bounds[0].left && (!index || item.top >= bounds[index - 1].bottom)
    ), `${width}px 平台入口未保持纵向排列`)
    check(bounds[0].right <= content.x, `${width}px 平台入口未显示在内容左侧`)
    check(await page.locator('.channels-view').evaluate(
      (element) => element.scrollWidth <= element.clientWidth
    ), `${width}px 频道页面横向溢出`)
  }

  await verifySelection('飞书')
  listUnavailable = false
  await page.getByRole('button', { name: '刷新频道' }).click()
  for (const name of platforms) {
    await platformNav.getByRole('link', { name, exact: true }).click()
    await page.getByRole('heading', { name: `暂无${name}频道` }).waitFor()
    await verifySelection(name)
  }
  await platformNav.getByRole('link', { name: 'QQ', exact: true }).click()
  await page.getByRole('button', { name: '添加频道' }).click()
  let editor = page.getByRole('dialog', { name: '添加QQ频道' })
  await editor.getByLabel('频道名称').fill('QQ 内部问答')
  await editor.getByLabel('绑定智能体').click()
  await page.getByText('频道智能体', { exact: true }).click()
  await editor.getByLabel('工作目录').click()
  await page.getByText('频道工作目录', { exact: true }).click()
  await editor.getByLabel('App ID', { exact: true }).fill('qq-fixture')
  await editor.getByLabel('Client Secret', { exact: true }).fill('fixture-secret')
  await editor.getByRole('button', { name: '保存配置' }).click()
  await page.getByText('QQ 内部问答', { exact: true }).waitFor()
  check(writes[0].agent_id === 'default-chatbot' && writes[0].project_id === 'workspace-1', '配置关联资源不一致')
  await page.getByRole('switch', { name: '启用QQ 内部问答' }).click()
  await page.getByText('仅响应 ID 查询', { exact: true }).waitFor()
  await page.getByRole('button', { name: '编辑频道' }).click()
  editor = page.getByRole('dialog', { name: '编辑QQ频道' })
  check(await editor.getByLabel('Client Secret', { exact: true }).inputValue() === '', '编辑表单回显了凭证')
  await editor.getByLabel('允许的会话 ID').fill('chat-1，chat-1\nchat-2')
  await editor.getByRole('button', { name: '保存配置' }).click()
  await editor.waitFor({ state: 'hidden' })
  check(writes[2].secrets === undefined, '未更改的凭证被覆盖')
  check(writes[2].settings.allowed_chat_ids.join(',') === 'chat-1,chat-2', '会话列表没有正确标准化')
  await page.getByText('仅响应 ID 查询', { exact: true }).waitFor({ state: 'hidden' })
  await page.getByText('已连接', { exact: true }).waitFor()
  for (const width of [1280, 1024, 768]) await verifyLayout(width)
  await verifyLayout(1280)
  await page.mouse.move(0, 0)
  await page.screenshot({ path: `${screenshotDirectory}/yuxi-channels-platform-nav-light.png`, animations: 'disabled' })
  await page.getByRole('button', { name: '连接日志' }).click()
  const logs = page.getByRole('dialog', { name: 'QQ 内部问答 · 连接日志' })
  await logs.getByText('机器人已订阅消息', { exact: false }).waitFor()
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write'], { origin })
  await logs.getByRole('button', { name: '复制日志' }).click()
  check((await page.evaluate(() => navigator.clipboard.readText())).includes('机器人已订阅消息'), '复制日志未写入剪贴板')
  await shortButton(logs, '关闭').click()
  await logs.waitFor({ state: 'hidden' })

  await platformNav.getByRole('link', { name: '微信', exact: true }).click()
  await page.getByRole('button', { name: '添加频道' }).click()
  editor = page.getByRole('dialog', { name: '添加微信频道' })
  await editor.getByRole('button', { name: '扫码绑定', exact: true }).click()
  const scan = page.getByRole('dialog', { name: '微信扫码绑定' })
  const image = scan.getByRole('img', { name: '频道绑定二维码' })
  await image.waitFor()
  check((await image.getAttribute('src')).startsWith('data:image/'), '扫码图片未在浏览器内生成')
  await scan.getByText('已扫码，请在客户端确认绑定。').waitFor()
  await Promise.all([
    page.waitForResponse((response) => response.request().method() === 'DELETE'
      && new URL(response.url()).pathname.endsWith('/registration')),
    shortButton(scan, '关闭').click()
  ])
  await scan.waitFor({ state: 'hidden' })
  check(registrationCancelled, '关闭扫码未取消请求')
  await shortButton(editor, '取消').click()

  await page.getByRole('button', { name: '删除频道' }).click()
  await page.getByRole('dialog', { name: '删除频道' }).getByRole('button', { name: /删\s*除/ }).click()
  await page.getByRole('heading', { name: '暂无微信频道' }).waitFor()
  await page.setViewportSize({ width: 768, height: 900 })
  await page.evaluate(() => localStorage.setItem('theme', 'dark'))
  await page.reload()
  await page.locator('html.dark').waitFor({ state: 'attached' })
  await page.getByRole('heading', { name: '暂无微信频道' }).waitFor()
  await verifySelection('微信')
  await verifyLayout(768)
  await page.mouse.move(0, 0)
  await page.screenshot({ path: `${screenshotDirectory}/yuxi-channels-platform-nav-dark.png`, animations: 'disabled' })
  check(errors.length === 0, errors.join('\n'))
  return { platforms, widths: [1280, 1024, 768], writes: writes.length, registrationCancelled, errors }
}
