import { afterEach, describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { catalogs, type Lang } from '../i18n'
import { LanguageContext } from '../i18n/LanguageContext'
import { AppHelp } from './AppHelp'
import de from './de.md?raw'
import en from './en.md?raw'

const GUIDES: Record<Lang, string> = { de, en }
const LANGS: Lang[] = ['de', 'en']

/** Words of the portal, which no catalog here holds. */
const PORTAL: Record<Lang, string[]> = { de: ['Problem melden'], en: ['Report a problem'] }

const headings = (md: string) => [...md.matchAll(/^#+(?= )/gm)].map(([marks]) => marks.length)
const spans = (md: string, pattern: RegExp) => [...md.matchAll(pattern)].map((m) => m[1].replace(/\s+/g, ' '))

afterEach(() => history.replaceState(null, '', '/'))

describe('the guide', () => {
  it.each(LANGS)('opens from the question mark in %s', async (lang) => {
    render(
      <LanguageContext value={lang}>
        <AppHelp />
      </LanguageContext>,
    )
    const title = catalogs[lang]['help.title']
    await userEvent.click(screen.getByRole('button', { name: title }))
    const dialog = screen.getByRole('dialog', { name: title })
    const first = /^## (.+)$/m.exec(GUIDES[lang])![1]
    expect(within(dialog).getByRole('heading', { level: 2, name: first })).toBeInTheDocument()
    expect(within(dialog).getAllByRole('table')).toHaveLength(2)
  })

  it('has the same outline in both languages, below the dialog’s own h1', () => {
    expect(headings(de)).toEqual(headings(en))
    expect(Math.min(...headings(de))).toBe(2)
  })

  it.each(LANGS)('starts every list item and table cell with a capital letter in %s', (lang) => {
    const lines = GUIDES[lang].split('\n')
    const items = lines.flatMap((line) => /^\s*(?:-|\d+\.) +(.+)/.exec(line)?.[1] ?? [])
    const cells = lines.filter((line) => /^\| /.test(line)).flatMap((line) => line.split(' | '))
    expect([...items, ...cells].filter((text) => /^[|*„“\s]*\p{Ll}/u.test(text))).toEqual([])
  })

  // Bold is for the UI's own words and nothing else, so a renamed control fails here.
  it.each(LANGS)('names every control as the UI does in %s', (lang) => {
    const words = new Set([...Object.values(catalogs[lang]), ...PORTAL[lang]])
    expect(spans(GUIDES[lang], /\*\*(.+?)\*\*/gs).filter((label) => !words.has(label))).toEqual([])
  })

  // Quotation marks are for the messages the app shows.
  it.each(LANGS)('quotes messages the UI has in %s', (lang) => {
    const messages = Object.values(catalogs[lang])
    const quotes = spans(GUIDES[lang], lang === 'de' ? /„(.+?)“/gs : /“(.+?)”/gs)
    expect(quotes.filter((quote) => !messages.some((message) => message.includes(quote)))).toEqual([])
  })
})
