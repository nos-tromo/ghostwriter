import { describe, expect, it } from 'vitest'
import { liftMath, slot } from './math'

/** The formulas of a text as `[tex, display]`. */
function found(text: string): Array<[string, boolean]> {
  return liftMath(text).formulas.map((formula) => [formula.tex, formula.display])
}

describe('liftMath', () => {
  it.each([
    ['Es gilt $$a = b$$ hier', 'a = b'],
    ['$$\na = b\n$$', 'a = b'],
    ['Es gilt \\[a = b\\] hier', 'a = b'],
    ['\\[\n\\frac{a}{b}\n  + c\n\\]', '\\frac{a}{b}\n  + c'],
  ])('lifts a display formula out of %j', (text, tex) => {
    expect(found(text)).toEqual([[tex, true]])
  })

  it.each([
    ['mit \\(a_1 + b_1\\) weiter', 'a_1 + b_1'],
    ['von $5$ auf $10$', '5'],
    ['der $\\alpha$-Wert', '\\alpha'],
    ['($x$)', 'x'],
    ['$a_1 * b_1 * c$', 'a_1 * b_1 * c'],
    ['Preis $a\\$b$.', 'a\\$b'],
    ['„$x$“', 'x'],
  ])('lifts a formula in a line out of %j', (text, tex) => {
    expect(found(text)[0]).toEqual([tex, false])
  })

  it('puts a numbered slot where each formula stood, and keeps what was written', () => {
    const lifted = liftMath('Sei $x$ und $$y = 2$$, dann \\(z\\).')
    expect(lifted.text).toBe(`Sei ${slot(0)} und ${slot(1)}, dann ${slot(2)}.`)
    expect(lifted.formulas.map((formula) => formula.source)).toEqual(['$x$', '$$y = 2$$', '\\(z\\)'])
    expect(found('von $5$ auf $10$')).toEqual([
      ['5', false],
      ['10', false],
    ])
  })

  it('takes a formula spanning lines as one slot', () => {
    expect(liftMath('Also:\n$$\na = b\n$$\nund weiter').text).toBe(`Also:\n${slot(0)}\nund weiter`)
  })

  it.each([
    '$5 und $10',
    '$5, $10 und $20',
    '$5-$10',
    '$5/$10',
    'kostet $5 (statt $7)',
    'US$ 5 und US$ 7',
    'Preis: 5$ bis 10$',
    '$HOME und $PATH',
    'https://example.invalid/odata?$filter=a&$top=5',
    '\\$5 und \\$6',
    '$ x $',
    'a$b$c',
    '$x$y',
    '$a\nb$',
  ])('leaves %j as it is', (text) => {
    expect(liftMath(text)).toEqual({ text, formulas: [] })
  })

  it('does not let a dollar that opens nothing hide the formula after it', () => {
    expect(found('$5 und $10 oder $x$')).toEqual([['x', false]])
  })

  it.each([
    '```bash\necho $HOME $USER\n```',
    '~~~\n$$a$$\n~~~',
    '   ```\n   $x$\n   ```',
    '> ```\n> $x$\n> ```',
    '```python\nprice = "$5 and $6"\nprint("\\(a\\)")',
    'Mit `$x$` und ``a ` $y$`` Code.',
    'Die Form `\\[a\\]` und `$$a$$`.',
  ])('leaves code as it is: %j', (text) => {
    expect(liftMath(text)).toEqual({ text, formulas: [] })
  })

  it('finds a formula after a code block and after inline code', () => {
    expect(found('```\n$a$\n```\n\nDann $b$.')).toEqual([['b', false]])
    expect(found('`$a$` und $b$')).toEqual([['b', false]])
  })

  it('takes a backtick with no partner as text, not as code to the end', () => {
    expect(found('ein ` allein, dann $b$')).toEqual([['b', false]])
  })

  it.each(['$$a = b', 'Also \\[a = b', 'mit \\(a', '$$', '$$ $$', '\\[\\]', '\\( \\)', '$$a\n\nb$$', '\\[a\n \nb\\]', '\\(a\n\nb\\)'])(
    'leaves an open, empty or broken formula as text: %j',
    (text) => {
      expect(liftMath(text)).toEqual({ text, formulas: [] })
    },
  )

  it('reads a line break of LaTeX inside a formula, not the end of it', () => {
    expect(found('\\[a \\\\[2pt] b\\]')).toEqual([['a \\\\[2pt] b', true]])
    expect(found('$$a \\\\ b$$')).toEqual([['a \\\\ b', true]])
  })

  it('takes an escaped backslash before a bracket as text', () => {
    const text = 'Pfad a\\\\[b\\\\] hier'
    expect(liftMath(text)).toEqual({ text, formulas: [] })
  })

  it('lifts a formula with a pipe out of a table cell', () => {
    const lifted = liftMath('| a | $|x|$ |\n|---|---|')
    expect(lifted.text).toBe(`| a | ${slot(0)} |\n|---|---|`)
    expect(lifted.formulas[0].tex).toBe('|x|')
  })

  it('drops the slot characters a text brings itself', () => {
    expect(liftMath(`a${slot(0)}b $x$`)).toEqual({
      text: `a0b ${slot(0)}`,
      formulas: [{ tex: 'x', display: false, source: '$x$' }],
    })
  })
})
