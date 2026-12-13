import { createElement } from 'react'
import katex from 'katex'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { LanguageContext } from '../i18n/LanguageContext'
import { stubClipboard } from '../test/fixtures'
import { MarkdownProse } from './MarkdownProse'

/** How often the Markdown parser ran: react-markdown itself, counted. */
const parsed = vi.hoisted(() => ({ times: 0 }))
vi.mock('react-markdown', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-markdown')>()
  const Counted: typeof actual.default = (props) => {
    parsed.times++
    return createElement(actual.default, props)
  }
  return { ...actual, default: Counted }
})

afterEach(() => vi.unstubAllGlobals())

describe('MarkdownProse', () => {
  it('copies a code block\'s code, without the fence or the text around it', async () => {
    const writeText = stubClipboard()
    render(<MarkdownProse text={'Die Summe:\n\n```python\nprint(sum([1, 2]))\nprint("Ende")\n```\n\nFertig.'} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy code' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('print(sum([1, 2]))\nprint("Ende")'))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()
  })

  it('names the copy button in German too, and only for code blocks', () => {
    render(
      <LanguageContext value="de">
        <MarkdownProse text={'Mit `inline` Code.\n\n```\nSumme\n```'} />
      </LanguageContext>,
    )
    expect(screen.getAllByRole('button', { name: 'Code kopieren' })).toHaveLength(1)
  })

  it('highlights code without any network request', () => {
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    const { container } = render(<MarkdownProse text={'```python\nprint(1)\n```'} />)

    expect(container.querySelector('code.hljs.language-python')).not.toBeNull()
    expect(container.querySelector('.hljs-built_in')).toHaveTextContent('print')
    expect(fetch).not.toHaveBeenCalled()
  })

  it('leaves a language it does not bundle, and plain text, unhighlighted', () => {
    const { container } = render(<MarkdownProse text={'```cobol\nDISPLAY 1\n```\n\n```text\nprint(1)\n```\n\n```\nprint(1)\n```'} />)
    expect(container.querySelectorAll('pre')).toHaveLength(3)
    expect(container.querySelector('[class^="hljs-"]')).toBeNull()
  })

  it('shows raw HTML in an answer as text', () => {
    const { container } = render(<MarkdownProse text={'Siehe <img src=x onerror=alert(1)> hier'} />)
    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByText(/<img src=x onerror=alert\(1\)>/)).toBeInTheDocument()
  })

  it('shows a model-written image as its alt text, and fetches nothing', () => {
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    const { container } = render(
      <MarkdownProse text={'Siehe ![chart](/ghostwriter/api/chats/c1/files/f1) und ![](https://example.invalid/?q=x)'} />,
    )
    expect(container.querySelector('img')).toBeNull()
    expect(container).toHaveTextContent('Siehe chart und')
    expect(container.innerHTML).not.toContain('/ghostwriter/api/chats/c1/files/f1')
    expect(container.innerHTML).not.toContain('example.invalid')
    expect(fetch).not.toHaveBeenCalled()
  })

  it('links only to the web and to mail, in a new tab', () => {
    const { container } = render(
      <MarkdownProse
        text={
          '[a](javascript:alert(1)) [b](data:text/html;base64,PHNjcmlwdD4=) [c](/ghostwriter/api/chats/c1) ' +
          '[d](vbscript:msgbox) [e](https://example.invalid/report) [f](mailto:team@example.invalid)'
        }
      />,
    )
    const links = Array.from(container.querySelectorAll('a'))
    expect(links.map((a) => a.getAttribute('href'))).toEqual([
      'https://example.invalid/report',
      'mailto:team@example.invalid',
    ])
    for (const link of links) {
      expect(link).toHaveAttribute('target', '_blank')
      expect(link).toHaveAttribute('rel', 'noopener noreferrer')
    }
    // Everything else is its text, never an empty href that would reload the app.
    expect(container.querySelector('a[href=""]')).toBeNull()
    expect(container.querySelector('a:not([href])')).toBeNull()
    expect(container).toHaveTextContent(/^a b c d e \(https:\/\/example\.invalid\/report\) f \(mailto:team@example\.invalid\)$/)
  })

  it('shows where a link goes when its text says something else', () => {
    const { container } = render(<MarkdownProse text={'[click here](https://example.invalid/?q=x)'} />)
    const link = screen.getByRole('link', { name: 'click here' })
    expect(link).toHaveAttribute('href', 'https://example.invalid/?q=x')
    expect(container).toHaveTextContent('click here (https://example.invalid/?q=x)')
  })

  it('shows a bare URL once', () => {
    const { container } = render(
      <MarkdownProse text={'Siehe https://example.invalid/report und <https://example.invalid/b> oder team@example.invalid'} />,
    )
    expect(container.querySelectorAll('a')).toHaveLength(3)
    expect(container).toHaveTextContent(
      /^Siehe https:\/\/example\.invalid\/report und https:\/\/example\.invalid\/b oder team@example\.invalid$/,
    )
  })
})

/** The LaTeX of each formula set, as KaTeX keeps it for assistive technology. */
function texOf(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll('.katex annotation'), (node) => node.textContent ?? '')
}

describe('MarkdownProse formulas', () => {
  const EXAMPLE =
    'Sie addieren den Vektor hinzu: $$\\text{Neu} = \\text{Alt} + (\\alpha \\cdot \\vec{v}_{emotion})$$ ' +
    '(Dabei ist $\\alpha$ ein Faktor.)'

  it('sets a formula in the line and one set apart, in the paragraph they stand in', () => {
    const { container } = render(<MarkdownProse text={EXAMPLE} />)
    expect(texOf(container)).toEqual(['\\text{Neu} = \\text{Alt} + (\\alpha \\cdot \\vec{v}_{emotion})', '\\alpha'])
    expect(container.querySelectorAll('.katex-display')).toHaveLength(1)
    expect(container.querySelectorAll('p')).toHaveLength(1)
    expect(container.querySelector('.katex-display')?.closest('p')).not.toBeNull()
    expect(container).not.toHaveTextContent('$')
    expect(container.querySelector('em')).toBeNull()
  })

  it('sets every way of writing a formula', () => {
    const { container } = render(<MarkdownProse text={'\\[\na^2\n\\]\n\nmit \\(b_1\\) und $c$ und\n$$\nd\n$$'} />)
    expect(texOf(container)).toEqual(['a^2', 'b_1', 'c', 'd'])
    expect(container.querySelectorAll('.katex-display')).toHaveLength(2)
  })

  it('sets a formula inside a table cell, a list item and bold text', () => {
    const { container } = render(<MarkdownProse text={'| a | $|x|$ |\n|---|---|\n| b | c |\n\n- **$y$** hier'} />)
    expect(container.querySelectorAll('th')).toHaveLength(2)
    expect(container.querySelector('th .katex')).not.toBeNull()
    expect(container.querySelector('li strong .katex')).not.toBeNull()
    expect(texOf(container)).toEqual(['|x|', 'y'])
  })

  it('leaves amounts of money as they are', () => {
    const { container } = render(<MarkdownProse text={'Das kostet $5 und $10, nicht $5-$10.'} />)
    expect(container.querySelector('.katex')).toBeNull()
    expect(container).toHaveTextContent(/^Das kostet \$5 und \$10, nicht \$5-\$10\.$/)
  })

  it('leaves code as it is, and copies it as written', async () => {
    const writeText = stubClipboard()
    const { container } = render(
      <MarkdownProse text={'```bash\necho $HOME$USER\n```\n\nMit `$x$` und:\n\n    $a$ plus $$b$$\n'} />,
    )
    expect(container.querySelector('.katex')).toBeNull()
    expect(container.querySelector('p code')).toHaveTextContent(/^\$x\$$/)
    const blocks = Array.from(container.querySelectorAll('pre'), (pre) => pre.textContent)
    expect(blocks).toEqual(['echo $HOME$USER\n', '$a$ plus $$b$$\n'])
    fireEvent.click(screen.getAllByRole('button', { name: 'Copy code' })[1])
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('$a$ plus $$b$$'))
  })

  it('shows what was written where a formula cannot stand: a link target and an image\'s text', () => {
    const { container } = render(
      <MarkdownProse text={'[Suche](https://example.invalid/?q=$x$) und ![Bild $y$](https://example.invalid/a.png)'} />,
    )
    expect(container.querySelector('a')).toHaveAttribute('href', 'https://example.invalid/?q=$x$')
    expect(container).toHaveTextContent('Suche (https://example.invalid/?q=$x$) und Bild $y$')
    expect(container.innerHTML).not.toMatch(/[\uE000\uE001]/)
  })

  it('shows raw HTML with a formula in it as text, as written', () => {
    const { container } = render(<MarkdownProse text={'<div>\n$x$ und $$y$$\n</div>\n\nDann $z$.'} />)
    expect(texOf(container)).toEqual(['z'])
    expect(container.querySelector('.prose div')).toBeNull()
    expect(container).toHaveTextContent('<div> $x$ und $$y$$ </div>')
  })

  it('shows a formula KaTeX cannot read as it was written', () => {
    const { container } = render(<MarkdownProse text={'Hier $\\frac{a$ und $$\\nichtda{x}$$ Ende'} />)
    expect(container.querySelector('.katex')).toBeNull()
    expect(container).toHaveTextContent(/^Hier \$\\frac\{a\$ und \$\$\\nichtda\{x\}\$\$ Ende$/)
  })

  it('shows a formula still being written as text', () => {
    const { container } = render(<MarkdownProse text={'Also:\n\n$$\na = \\frac{b'} />)
    expect(container.querySelector('.katex')).toBeNull()
    expect(container).toHaveTextContent('$$ a = \\frac{b')
  })

  it('lets a formula link to nothing, load nothing and take no class or style', () => {
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    const { container } = render(
      <MarkdownProse
        text={
          '$\\href{javascript:alert(1)}{x}$ $\\url{https://example.invalid}$ ' +
          '$\\includegraphics{https://example.invalid/x.png}$ $\\htmlClass{fixed}{x}$ ' +
          '$\\htmlStyle{position:fixed}{x}$ $\\htmlData{a=b}{x}$ $\\htmlId{root}{x}$'
        }
      />,
    )
    expect(container.querySelector('a, img, .fixed, #root, [data-a], [style*="position"]')).toBeNull()
    expect(container.querySelector('.katex')).toBeNull()
    expect(container).toHaveTextContent('$\\href{javascript:alert(1)}{x}$')
    expect(fetch).not.toHaveBeenCalled()
  })

  it('caps the size a formula asks for', () => {
    const { container } = render(<MarkdownProse text={'$\\rule{900em}{900em}$'} />)
    expect(container.querySelector('.katex')).not.toBeNull()
    expect(container.querySelector('[style*="900em"]')).toBeNull()
    expect(container.querySelector('[style*="20em"]')).not.toBeNull()
  })

  it('sets a formula without any network request, and warns of nothing', () => {
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const { container } = render(<MarkdownProse text={'$ä + \\text{Größe} \\ne 5€$'} />)
    expect(container.querySelector('.katex')).not.toBeNull()
    expect(fetch).not.toHaveBeenCalled()
    expect(warn).not.toHaveBeenCalled()
    warn.mockRestore()
  })

  it('shows a formula in a link\'s text as written, so the link reads as what is seen', () => {
    const { container } = render(
      <MarkdownProse text={'[$\\text{https://bank.example.invalid}$](https://example.invalid/x) und [$y$-Wert](https://example.invalid/y)'} />,
    )
    expect(container.querySelector('.katex')).toBeNull()
    expect(container).toHaveTextContent(
      '$\\text{https://bank.example.invalid}$ (https://example.invalid/x) und $y$-Wert (https://example.invalid/y)',
    )
  })

  it('lets no part of a formula paint outside its own box', () => {
    const { container } = render(<MarkdownProse text={'Sei $a = b + c\\kern-9em d$ und $$e = \\smash{\\raisebox{9em}{f}}$$'} />)
    const bases = Array.from(container.querySelectorAll('.katex-base'))
    expect(bases.length).toBeGreaterThan(3)
    for (const base of bases) {
      const style = base.getAttribute('style') ?? ''
      expect(style).toMatch(/overflow:\s*clip/)
      // The clip leaves a glyph's overhang its room, and that room moves nothing.
      expect(style).toMatch(/padding:\s*0\.25em/)
      expect(style).toMatch(/margin:\s*-0\.25em/)
    }
  })

  it.each([
    '$\\kern-900em x$',
    '$x\\hspace{-900em}y$',
    '$\\raisebox{-900em}{x}$',
    '$\\rule[-900em]{1em}{1em}$',
    '$\\rule{-900em}{1em}$',
    '$$\\begin{array}{c}a\\\\[-900em]b\\end{array}$$',
  ])('shows a formula that asks for a length far beyond any formula as written: %s', (text) => {
    const { container } = render(<MarkdownProse text={`Hier ${text} Ende`} />)
    expect(container.querySelector('.katex')).toBeNull()
    expect(container).toHaveTextContent(`Hier ${text} Ende`)
  })

  it('shows a formula whose line break pulls the next line upward as written', () => {
    const { container } = render(<MarkdownProse text={'Oben\n\nHier $a \\\\[-5em] b$ Ende'} />)
    expect(container.querySelector('.katex')).toBeNull()
    expect(container).toHaveTextContent('Hier $a \\\\[-5em] b$ Ende')
  })

  it('sets a formula with a line break, a tag and a tall array', () => {
    const rows = Array.from({ length: 30 }, (_, row) => `a_{${row}} &= b`).join(' \\\\ ')
    const { container } = render(
      <MarkdownProse text={`$a \\\\ b$ und $$c \\\\[1em] d \\tag{1}$$ sowie $$\\begin{aligned} ${rows} \\end{aligned}$$`} />,
    )
    expect(container.querySelectorAll('.katex')).toHaveLength(3)
  })

  it.each(['$x\\!y$', '$a\\kern-0.2em b$', '$\\raisebox{-0.5em}{y}$', '$a\\mathrlap{/}b$', '$\\sqrt{x}\\xrightarrow{a}\\colorbox{yellow}{y}$'])(
    'sets a formula with the small shifts everyday notation uses: %s',
    (text) => {
      const { container } = render(<MarkdownProse text={`Hier ${text} Ende`} />)
      expect(container.querySelectorAll('.katex')).toHaveLength(1)
    },
  )

  it.each([
    ['a part outside every box', '<span class="katex"><span class="katex-html"><span class="other">x</span></span></span>'],
    ['bare text between the boxes', '<span class="katex"><span class="katex-html">x<span class="katex-base">y</span></span></span>'],
    ['no part KaTeX is known to write', '<span class="other">x</span>'],
  ])('shows a formula as written when KaTeX\'s markup has %s', (name, html) => {
    const set = vi.spyOn(katex, 'renderToString').mockReturnValueOnce(html)
    const { container } = render(<MarkdownProse text={`Hier $q_{${name.length}}^{6}$ Ende`} />)
    expect(container).toHaveTextContent(`Hier $q_{${name.length}}^{6}$ Ende`)
    expect(container.querySelector('.other, .katex')).toBeNull()
    set.mockRestore()
  })

  it('sets a formula once, however often the text around it changes', () => {
    const set = vi.spyOn(katex, 'renderToString')
    const { container, rerender } = render(<MarkdownProse text={'Sei $q_7$'} />)
    rerender(<MarkdownProse text={'Sei $q_7$ und'} />)
    rerender(<MarkdownProse text={'Sei $q_7$ und $$q_7$$ sowie $q_7$'} />)
    expect(set.mock.calls.map(([tex, options]) => [tex, options?.displayMode])).toEqual([
      ['q_7', false],
      ['q_7', true],
    ])
    expect(texOf(container)).toEqual(['q_7', 'q_7', 'q_7'])
    expect(container.querySelectorAll('.katex-display')).toHaveLength(1)
    set.mockRestore()
  })

  it('asks KaTeX once about a formula it cannot read', () => {
    const set = vi.spyOn(katex, 'renderToString')
    const { container, rerender } = render(<MarkdownProse text={'Hier $\\frac{q_8$'} />)
    rerender(<MarkdownProse text={'Hier $\\frac{q_8$ und'} />)
    expect(set).toHaveBeenCalledTimes(1)
    expect(container).toHaveTextContent('Hier $\\frac{q_8$ und')
    set.mockRestore()
  })

  it('is parsed again only when its text changes', () => {
    const { rerender } = render(<MarkdownProse text={'Sei $q_9$ gegeben.'} />)
    const once = parsed.times
    rerender(<MarkdownProse text={'Sei $q_9$ gegeben.'} />)
    expect(parsed.times).toBe(once)
    rerender(<MarkdownProse text={'Sei $q_9$ gegeben. Dann'} />)
    expect(parsed.times).toBe(once + 1)
  })
})
