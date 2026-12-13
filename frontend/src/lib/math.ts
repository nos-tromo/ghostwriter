// Formulas in model-written Markdown. A formula is LaTeX between `$$…$$` or
// `\[…\]` (set apart) or between `\(…\)` or `$…$` (in a line). `liftMath`
// takes them out before the Markdown parser runs and leaves a slot for each,
// so the parser reads no formula (`_`, `*`, `\\` and `|` in one stay as
// written) and everything that is no formula is parsed as it always was.
// `rehypeMath` puts the set formula, or what was written, back into the slot.

/** One formula of a text. */
export interface Formula {
  /** Its LaTeX, without the delimiters. */
  tex: string
  /** Whether it is set apart (`$$…$$`, `\[…\]`) or stands in the line. */
  display: boolean
  /** What was written, delimiters included. */
  source: string
}

/** A text with a slot in place of each formula, and the formulas by their number. */
export interface Lifted {
  text: string
  formulas: Formula[]
}

// Two characters of the private use area, which Markdown reads as letters.
const SLOT_OPEN = ''
const SLOT_CLOSE = ''

/** A slot anywhere in a string; its group is the formula's number. */
export const SLOT = /(\d+)/g

/** The slot of the formula with this number. */
export function slot(index: number): string {
  return `${SLOT_OPEN}${index}${SLOT_CLOSE}`
}

const SLOT_CHARS = /[]/g
const BLANK_LINE = /\n[ \t]*\n/
const WORD = /[\p{L}\p{N}]/u
const SPACE = /\s/
/** A code fence at the start of a line, indented or quoted: its marks, then the rest of the line. */
const FENCE_OPEN = /[ \t]*(?:>[ \t]*)*(`{3,}|~{3,})([^\n]*)/y
const FENCE_CLOSE = /^[ \t]*(?:>[ \t]*)*(`{3,}|~{3,})[ \t]*$/

/** Where the code block that opens on this line ends (the end of the text, if it is still open), or
 *  `null` when the line opens none. */
function fenceEnd(text: string, lineStart: number): number | null {
  FENCE_OPEN.lastIndex = lineStart
  const open = FENCE_OPEN.exec(text)
  if (!open || (open[1][0] === '`' && open[2].includes('`'))) return null
  let lineEnd = FENCE_OPEN.lastIndex
  while (lineEnd < text.length) {
    const next = text.indexOf('\n', lineEnd + 1)
    const end = next === -1 ? text.length : next
    const close = FENCE_CLOSE.exec(text.slice(lineEnd + 1, end))
    if (close && close[1][0] === open[1][0] && close[1].length >= open[1].length) return end
    lineEnd = end
  }
  return text.length
}

/** Where the inline code that opens with these backticks ends, or the end of the backticks alone when
 *  no run of the same length closes it in the paragraph. */
function codeEnd(text: string, start: number): number {
  let from = start
  while (text[from] === '`') from++
  const length = from - start
  for (let at = text.indexOf('`', from); at !== -1; at = text.indexOf('`', at)) {
    let end = at
    while (text[end] === '`') end++
    if (end - at === length) return BLANK_LINE.test(text.slice(from, at)) ? from : end
    at = end
  }
  return from
}

/** The index of the next `mark` from `from` on that no backslash escapes, or -1. */
function closing(text: string, from: number, mark: string): number {
  for (let at = from; at < text.length; at++) {
    if (text.startsWith(mark, at)) return at
    if (text[at] === '\\') at++
  }
  return -1
}

/** The end of the `$…$` that opens at `start`, or -1: on one line, no space inside either dollar, no
 *  letter or digit around it, and no other dollar in it. That keeps `$5 und $10` and `$HOME` text. */
function dollarEnd(text: string, start: number): number {
  const before = text[start - 1] ?? ''
  const first = text[start + 1] ?? ''
  if (WORD.test(before) || first === '' || SPACE.test(first)) return -1
  for (let at = start + 1; at < text.length; at++) {
    const char = text[at]
    if (char === '\n') return -1
    if (char === '\\') at++
    else if (char === '$') {
      const after = text[at + 1] ?? ''
      return SPACE.test(text[at - 1]) || after === '$' || WORD.test(after) ? -1 : at
    }
  }
  return -1
}

/**
 * Take the formulas out of model-written Markdown.
 *
 * Code is left alone: a fenced block, also one still open, and inline code.
 * A formula that is still open, empty or holds a blank line stays text, so an
 * answer being written shows it as written until its end has come.
 */
export function liftMath(input: string): Lifted {
  const text = input.replace(SLOT_CHARS, '')
  const formulas: Formula[] = []
  if (!/[$\\]/.test(text)) return { text, formulas }
  let out = ''
  let copied = 0
  let at = 0
  /** Take `text[at, end)` as a formula whose LaTeX is `text[from, to)`; `false` when that is none. */
  const lift = (from: number, to: number, end: number, display: boolean): boolean => {
    const tex = text.slice(from, to).trim()
    if (tex === '' || BLANK_LINE.test(tex)) return false
    out += text.slice(copied, at) + slot(formulas.length)
    formulas.push({ tex, display, source: text.slice(at, end) })
    at = copied = end
    return true
  }
  while (at < text.length) {
    if (at === 0 || text[at - 1] === '\n') {
      const end = fenceEnd(text, at)
      if (end !== null) {
        at = end
        continue
      }
    }
    const char = text[at]
    if (char === '`') at = codeEnd(text, at)
    else if (char === '\\') {
      const next = text[at + 1]
      const close = next === '[' ? closing(text, at + 2, '\\]') : next === '(' ? closing(text, at + 2, '\\)') : -1
      // A backslash escapes what follows it: `\$` opens nothing.
      if (close === -1 || !lift(at + 2, close, close + 2, next === '[')) at += 2
    } else if (char === '$' && text[at + 1] === '$') {
      const close = closing(text, at + 2, '$$')
      if (close === -1 || !lift(at + 2, close, close + 2, true)) at += 2
    } else if (char === '$') {
      const close = dollarEnd(text, at)
      if (close === -1 || !lift(at + 1, close, close + 1, false)) at++
    } else at++
  }
  return { text: out + text.slice(copied), formulas }
}
