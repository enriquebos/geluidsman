import { expect, test } from '@playwright/test'
import { musicFixture } from './musicFixture'

test('narrow music retains sidebar controls and collapses the library without remounting', async ({ page }, info) => {
  await musicFixture(page, { playlist: true })
  await page.setViewportSize({ width: 1400, height: 900 })
  await page.goto('/music?tab=playlists&playlist=existing')
  const library = page.getByRole('complementary', { name: 'Playlist library', exact: true })
  await expect(library).toBeVisible()
  const node = await library.elementHandle()
  const width = (await library.boundingBox())!.width
  expect(width).toBeGreaterThan(64)
  for (const viewport of [{ width: 999, height: 800 }, { width: 600, height: 600 }, { width: 500, height: 450 }]) {
    await page.setViewportSize(viewport)
    await expect(library).toHaveCSS('width', '64px')
    const sidebar = page.locator('.sidebar')
    const bounds = (await sidebar.boundingBox())!
    expect(bounds.x).toBe(0)
    expect(bounds.height).toBeGreaterThanOrEqual(viewport.height)
    for (const selector of ['.brand', 'nav', '.sidebar-collapse', '.audio-mode-switch', '.sidebar-downloads', '.sidebar-bottom']) {
      const control = sidebar.locator(selector)
      await expect(control).toBeVisible()
      await expect(control).toBeInViewport()
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(Math.max(500, viewport.width))
    expect(await node!.evaluate(element => element.isConnected)).toBe(true)
  }
  await page.screenshot({ path: info.outputPath('compact-music.png') })
  await library.getByRole('button', { name: /Favourites Your playlist/ }).scrollIntoViewIfNeeded()
  await expect(library.getByRole('button', { name: /Favourites Your playlist/ })).toBeInViewport()
  await page.getByRole('button', { name: 'Expand sidebar', exact: true }).click()
  await expect(page.locator('.sidebar-nav-label').first()).toBeVisible()
  expect((await page.locator('.sidebar').boundingBox())!.width).toBe(260)
  await page.getByRole('button', { name: 'Collapse sidebar', exact: true }).click()
  await expect(page.locator('.sidebar')).toHaveCSS('width', '64px')
  await page.setViewportSize({ width: 375, height: 300 })
  expect(await page.locator('html').evaluate(element => element.getBoundingClientRect().height)).toBeGreaterThanOrEqual(450)
  expect(await page.locator('html').evaluate(element => element.getBoundingClientRect().width)).toBe(500)
  await page.evaluate(() => window.scrollTo(125, 150))
  await expect.poll(() => page.evaluate(() => ({ x: window.scrollX, y: window.scrollY }))).toEqual(await page.evaluate(() => ({ x: Math.max(0, 500 - window.innerWidth), y: Math.max(0, 450 - window.innerHeight) })))
  await page.evaluate(() => window.scrollTo(0, 0))
  await page.setViewportSize({ width: 1400, height: 900 })
  await expect(library).toHaveCSS('width', `${width}px`)
})

test('sidebar members hide before controls crowd them and return when space is available', async ({ page }) => {
  await musicFixture(page)
  await page.setViewportSize({ width: 1400, height: 1000 })
  await page.goto('/music')
  const members = page.locator('.sidebar-members')
  await expect(members).toBeVisible()
  const node = await members.elementHandle()
  for (const width of [1400, 850, 500, 375]) {
    await page.setViewportSize({ width, height: 1000 })
    await expect(members).toBeVisible()
    await expect(members.locator('.sidebar-member')).toBeVisible()
    const overflow = await members.evaluate(element => [element, ...element.querySelectorAll(':scope > div, .sidebar-member')].map(item => getComputedStyle(item).overflowY))
    expect(overflow.every(value => !['auto', 'scroll'].includes(value))).toBe(true)
    await page.setViewportSize({ width, height: 450 })
    await expect(members).toBeHidden()
    await expect(page.locator('.sidebar-collapse')).toBeVisible()
    await page.setViewportSize({ width, height: 1000 })
    await expect(members).toBeVisible()
    expect(await node!.evaluate(element => element.isConnected)).toBe(true)
  }
})

test('landscape thumbnails cover their square without stretching or remounting on resize', async ({ page }) => {
  await musicFixture(page, { playlist: true })
  await page.route('https://music-artwork.test/**', route => route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="purple"/></svg>' }))
  await page.goto('/music?tab=playlists&playlist=existing')
  const cover = page.locator('.music-playlist-track .music-artwork').first()
  await expect(cover.locator('img')).toBeVisible()
  const node = await cover.locator('img').elementHandle()
  for (const width of [1400, 999, 375]) {
    await page.setViewportSize({ width, height: 800 })
    const { square, image } = await cover.evaluate(element => ({ square: element.getBoundingClientRect().toJSON(), image: element.querySelector('img')!.getBoundingClientRect().toJSON() }))
    expect(square.width).toBe(square.height)
    expect(image).toEqual(square)
    await expect(cover.locator('img')).toHaveCSS('object-fit', 'cover')
    expect(await node!.evaluate(element => element.isConnected)).toBe(true)
  }
})
