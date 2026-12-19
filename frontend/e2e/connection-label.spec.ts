import { expect, test } from '@playwright/test'

test('connection action follows the selected and current channels without connecting', async ({ page, request }) => {
  const base = await (await request.get('/api/state')).json()
  const channels = [{ id: 'first', name: 'First room' }, { id: 'second', name: 'Second room' }]
  let status = { ...base.status, bot_ready: true, connected: true, channel_id: 'first', channel_name: 'First room' }
  let connections = 0
  await page.addInitScript(() => {
    class Events extends EventTarget { constructor() { super(); Object.assign(window, { connectionEvents: this }) }; close() {} }
    Object.assign(window, { EventSource: Events })
  })
  await page.route('**/api/state', route => route.fulfill({ json: { ...base, channels, status } }))
  await page.route('**/api/state/interface', route => route.fulfill({ json: { user: base.user, channels, emojis: base.emojis, build_id: base.build_id } }))
  await page.route('**/api/playback', route => route.fulfill({ json: { status } }))
  await page.route('**/voice/connect', route => { connections++; return route.fulfill({ json: { ok: true } }) })
  await page.goto('/soundboard')
  const bar = page.getByRole('banner', { name: 'Discord connection' })
  await expect(bar.getByRole('button', { name: 'Reconnect', exact: true })).toBeVisible()
  await bar.getByRole('button', { name: 'Voice channel', exact: true }).click()
  await page.getByRole('option', { name: 'Second room', exact: true }).click()
  await expect(bar.getByRole('button', { name: 'Move', exact: true })).toBeVisible()
  status = { ...status, channel_id: 'second', channel_name: 'Second room' }
  await page.evaluate(() => (window as unknown as { connectionEvents: EventTarget }).connectionEvents.dispatchEvent(new Event('playback')))
  await expect(bar.getByRole('button', { name: 'Reconnect', exact: true })).toBeVisible()
  status = { ...status, connected: false }
  await page.evaluate(() => (window as unknown as { connectionEvents: EventTarget }).connectionEvents.dispatchEvent(new Event('playback')))
  await expect(bar.getByRole('button', { name: 'Connect', exact: true })).toBeVisible()
  expect(connections).toBe(0)
})
