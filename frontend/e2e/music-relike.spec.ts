import { expect, test } from '@playwright/test'
import { musicFixture } from './musicFixture'

test('a removed YouTube song can be liked again from its search result', async ({ page }) => {
  const app = await musicFixture(page)
  const track = { provider: 'youtube', source_id: '_zJE24UYP_E', youtube_id: '_zJE24UYP_E', title: 'Repeatable like', artist: 'Artist', duration: 180, url: 'https://www.youtube.com/watch?v=_zJE24UYP_E', thumbnail: null }
  await page.route('**/api/music/search?*', route => route.fulfill({ json: { tracks: [track] } }))
  await page.goto('/music')
  const search = async () => {
    await page.getByRole('textbox', { name: 'Search music', exact: true }).fill(track.url)
    await page.getByRole('button', { name: 'Search', exact: true }).click()
    const trigger = page.getByLabel('Search results', { exact: true }).getByRole('button', { name: 'Save Repeatable like to playlists', exact: true })
    await trigger.focus()
    await trigger.press('Enter')
  }
  for (let attempt = 0; attempt < 2; attempt++) {
    await search()
    const dialog = page.getByRole('dialog', { name: 'Save Repeatable like', exact: true })
    const choice = dialog.getByRole('checkbox', { name: /Liked Songs/ })
    const trigger = page.getByLabel('Search results', { exact: true }).getByRole('button', { name: 'Save Repeatable like to playlists', exact: true })
    await expect(choice).toHaveAttribute('aria-checked', 'false')
    await expect(trigger).toHaveAttribute('data-saved', 'false')
    await choice.click()
    await expect(choice).toHaveAttribute('aria-checked', 'true')
    expect(app.likes()).toHaveLength(1)
    await dialog.getByRole('button', { name: 'Close save menu', exact: true }).click()
    await expect(trigger).toHaveAttribute('data-saved', 'true')
    await page.getByRole('button', { name: /Liked Songs Only you/ }).click()
    const rows = page.getByLabel('Playlist songs', { exact: true })
    await rows.getByRole('button', { name: 'More options for Repeatable like', exact: true }).click()
    await page.getByRole('menuitem', { name: 'Remove from Liked Songs', exact: true }).click()
    await expect.poll(() => app.likes().length).toBe(0)
  }
})
