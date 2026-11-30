// playwright-cli -s=<session> --raw run-code --filename=frontend/test/browser/loginBackdrop.js
// 固定品牌配置，验证默认图和历史路径的自定义图片。
async originalPage => {
  const check = (condition, message) => { if (!condition) throw new Error(message) }
  const origin = originalPage.url().split('/').slice(0, 3).join('/')
  const context = await originalPage.context().browser().newContext()
  let loginBg = ''
  let imageAvailable = true
  let stockImageAvailable = true
  try {
    const page = await context.newPage()
    await page.route('**/api/**', route => {
      const path = route.request().url().split('?')[0].replace(origin, '')
      let json = { data: [] }
      if (path.endsWith('/system/health')) json = { status: 'ok' }
      if (path.endsWith('/system/info')) json = { success: true, data: { branding: { name: '语析', logo: '', title: '', login_bg: loginBg }, footer: {} } }
      if (path.endsWith('/check-first-run')) json = { first_run: false }
      return route.fulfill({ json })
    })
    await page.route('**/login-bg.jpg', route => imageAvailable
      ? route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10" fill="red"/></svg>' })
      : route.fulfill({ status: 404, body: 'missing' }))
    await page.route('**/qms-assembly-line.jpg', route => stockImageAvailable
      ? route.continue()
      : route.fulfill({ status: 404, body: 'missing' }))
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.goto(`${origin}/login`)
    const stockPhoto = () => page.waitForFunction(() => {
      const image = document.querySelector('.login-bg-image')
      return image?.naturalWidth > 10 && image.getAttribute('src') === '/qms-assembly-line.jpg'
    })
    await stockPhoto()
    await page.locator('.login-visual-caption .photo-credit').waitFor()
    await page.screenshot({ path: '/tmp/zs-login-review.png' })
    await page.evaluate(() => document.documentElement.classList.add('dark'))
    check(await page.locator('.login-bg-image').isVisible(), '深色模式没有显示登录图片')
    await page.screenshot({ path: '/tmp/zs-login-review-dark.png' })

    loginBg = '/login-bg.jpg'
    await page.reload()
    await page.waitForFunction(() => document.querySelector('.login-bg-image')?.naturalWidth === 10)
    check(await page.locator('.login-visual-caption').count() === 0, '为自定义图片展示了默认图署名')

    imageAvailable = false
    await page.reload()
    await stockPhoto()
    stockImageAvailable = false
    await page.reload()
    await page.locator('.login-visual-caption').waitFor()
    await page.locator('.login-bg-image').waitFor({ state: 'detached' })
    check(await page.locator('.photo-credit').count() === 0, '缺失默认图片时仍显示图片署名')
    await page.setViewportSize({ width: 375, height: 800 })
    check(await page.locator('.card-side.is-image').isHidden(), '窄屏没有隐藏装饰图')
    check(await page.getByRole('button', { name: /登录/ }).isVisible(), '窄屏登录入口不可见')
    return { builtin: true, darkTheme: true, legacyCustomImage: true, missingLegacyFallback: true, missingStockFallback: true, mobile: true }
  } finally {
    await context.close()
  }
}
