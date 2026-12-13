// The formulas `liftMath` took out of a text, put back after the Markdown
// parser: set by KaTeX where a formula can stand, as written everywhere else.
import type { ElementContent, Root } from 'hast'
import { fromHtmlIsomorphic } from 'hast-util-from-html-isomorphic'
import katex from 'katex'
import { SKIP, visitParents } from 'unist-util-visit-parents'
import { type Formula, SLOT } from './math'

/** The most a formula may ask for as a size, in em: `\rule{900em}{900em}` covers no page. */
const MAX_SIZE_EM = 20

/** The longest length, in em, KaTeX may write into a formula's styles. It caps a size a formula asks for
 *  only upward (`maxSize`); `\kern-900em` and `\raisebox{-900em}{x}` pass it. Thirty lines of `aligned`
 *  stand about 45 em high. */
const MAX_LENGTH_EM = 100
const LENGTH = /(-?\d+(?:\.\d+)?)em/g
/** What keeps a part of a formula from painting outside its box. A glyph's ink reaches past the box KaTeX
 *  measured (the tail of an italic f), so the box is clipped a quarter em out: the padding makes the room,
 *  the margin takes it back, and nothing moves. */
const CLIP = 'overflow:clip;padding:0.25em;margin:-0.25em;'
const NEGATIVE_LENGTH = /:\s*-\d/

/**
 * Keep a formula inside its own box, or say that it cannot be kept there.
 *
 * `trust` and `maxSize` do not stop a formula from painting over what stands
 * around it: a negative `\kern`, `\smash` or `\llap` moves ink out of the
 * formula's box, and over a link's shown target, say. So:
 *
 * - every unbreakable part of a formula (KaTeX's `katex-base`, an inline
 *   block as high and wide as KaTeX measured it) clips what it holds
 *   ({@link CLIP});
 * - between those parts only a line break may stand, and none that pulls
 *   what follows upward (`\\[-5em]`); a tag only in a formula set apart,
 *   whose own box (`.katex-display`, `globals.css`) clips it;
 * - no length is beyond {@link MAX_LENGTH_EM}.
 *
 * KaTeX's markup is read by its class names; markup this does not know is
 * not kept, so the formula is shown as written.
 *
 * @returns Whether the formula is contained; `nodes` are changed in place.
 */
function contain(nodes: ElementContent[], display: boolean): boolean {
  let known = false
  const walk = (node: ElementContent, between: boolean): boolean => {
    if (node.type !== 'element') return !between
    const classes = Array.isArray(node.properties.className) ? node.properties.className : []
    const style = typeof node.properties.style === 'string' ? node.properties.style : ''
    for (const [, length] of style.matchAll(LENGTH)) {
      if (Math.abs(Number(length)) > MAX_LENGTH_EM) return false
    }
    if (classes.includes('katex-base')) node.properties.style = `${style}${CLIP}`
    else if (between) {
      const allowed = classes.includes('katex-newline') || (display && classes.includes('katex-tag'))
      if (!allowed || NEGATIVE_LENGTH.test(style)) return false
    }
    const parts = classes.includes('katex-html')
    known ||= parts
    return node.children.every((child) => walk(child, parts))
  }
  return nodes.every((node) => walk(node, false)) && known
}

/** A slot as a link target holds it: mdast-util-to-hast percent-encodes a URL. */
const ENCODED_SLOT = /%EE%80%80(\d+)%EE%80%81/g

/**
 * A formula set by KaTeX, as nodes, or `null` when it is shown as written:
 * KaTeX cannot read it, or it uses a command KaTeX runs only for input it
 * trusts (`\href`, `\includegraphics`, `\htmlClass`, …). The model's text is
 * never trusted, so a formula links to nothing, loads nothing and takes no
 * class, id or style of its own. Nor is one shown that {@link contain}
 * cannot keep inside its own box. The HTML parsed here is KaTeX's output,
 * never the model's text.
 */
function typeset(formula: Formula): ElementContent[] | null {
  let refused = false
  try {
    const html = katex.renderToString(formula.tex, {
      displayMode: formula.display,
      throwOnError: true,
      strict: 'ignore',
      maxSize: MAX_SIZE_EM,
      trust: () => {
        refused = true
        return false
      },
    })
    if (refused) return null
    const nodes = fromHtmlIsomorphic(html, { fragment: true }).children as ElementContent[]
    return contain(nodes, formula.display) ? nodes : null
  } catch {
    return null
  }
}

/** What KaTeX made of each formula so far, by its kind and LaTeX. */
const SET = new Map<string, readonly ElementContent[] | null>()
/** The most formulas kept; past it the memory starts again, empty. */
const SET_MAX = 2000

/** Freeze a node and everything in it. */
function frozen<T>(value: T): T {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    Object.freeze(value)
    Object.values(value).forEach(frozen)
  }
  return value
}

/**
 * A formula as {@link typeset} set it, set once for as long as the page lives.
 *
 * An answer being written is parsed again with every token, and the answers
 * above it whenever they are rendered; a formula comes out the same each time.
 * The nodes are shared by every tree that holds the formula, so they are
 * frozen: a plugin that tried to change one would fail at once, in a test.
 */
function set(formula: Formula): readonly ElementContent[] | null {
  const key = `${formula.display ? 'display' : 'inline'}:${formula.tex}`
  let nodes = SET.get(key)
  if (nodes === undefined) {
    nodes = frozen(typeset(formula))
    if (SET.size >= SET_MAX) SET.clear()
    SET.set(key, nodes)
  }
  return nodes
}

/** The elements in which a formula stays as written: code, and a link's text. */
const PLAIN: ReadonlySet<string> = new Set(['code', 'pre', 'a'])

/**
 * Put each formula back into its slot.
 *
 * In text it is set by KaTeX. In code, in raw HTML (which is shown as text)
 * and in an attribute (a link's target, an image's text) no formula can
 * stand, so what was written returns. So it does in a link's text: a link is
 * shown with its target unless its text is that target, and that text must
 * be what the user sees. A slot no formula belongs to is removed.
 */
export function rehypeMath({ formulas }: { formulas: readonly Formula[] }) {
  const source = (_: string, index: string): string => formulas[Number(index)]?.source ?? ''
  const written = (value: string): string =>
    value.replace(SLOT, source).replace(ENCODED_SLOT, (slot, index: string) => encodeURI(source(slot, index)))

  return (tree: Root): undefined => {
    visitParents(tree, (node, parents) => {
      if (node.type === 'element') {
        for (const [name, value] of Object.entries(node.properties)) {
          if (typeof value === 'string') node.properties[name] = written(value)
        }
        return
      }
      if (node.type === 'raw') {
        node.value = written(node.value)
        return
      }
      if (node.type !== 'text' || !SLOT.test(node.value)) return
      SLOT.lastIndex = 0
      const parent = parents[parents.length - 1]
      if (parents.some((above) => above.type === 'element' && PLAIN.has(above.tagName))) {
        node.value = written(node.value)
        return
      }
      const parts: ElementContent[] = []
      let last = 0
      for (const match of node.value.matchAll(SLOT)) {
        const formula = formulas[Number(match[1])]
        const nodes = formula ? (set(formula) ?? [{ type: 'text' as const, value: formula.source }]) : []
        if (match.index > last) parts.push({ type: 'text', value: node.value.slice(last, match.index) })
        parts.push(...nodes)
        last = match.index + match[0].length
      }
      if (last < node.value.length) parts.push({ type: 'text', value: node.value.slice(last) })
      const index = parent.children.indexOf(node)
      parent.children.splice(index, 1, ...parts)
      return [SKIP, index + parts.length]
    })
  }
}
