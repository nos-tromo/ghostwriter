// The formulas `liftMath` took out of a text, put back after the Markdown
// parser: set by KaTeX where a formula can stand, as written everywhere else.
import type { ElementContent, Root } from 'hast'
import { fromHtmlIsomorphic } from 'hast-util-from-html-isomorphic'
import katex from 'katex'
import { SKIP, visitParents } from 'unist-util-visit-parents'
import { type Formula, SLOT } from './math'

/** The most a formula may ask for as a size, in em: `\rule{900em}{900em}` covers no page. */
const MAX_SIZE_EM = 20

/** A slot as a link target holds it: mdast-util-to-hast percent-encodes a URL. */
const ENCODED_SLOT = /%EE%80%80(\d+)%EE%80%81/g

/**
 * A formula set by KaTeX, as nodes, or `null` when it is shown as written:
 * KaTeX cannot read it, or it uses a command KaTeX runs only for input it
 * trusts (`\href`, `\includegraphics`, `\htmlClass`, …). The model's text is
 * never trusted, so a formula links to nothing, loads nothing and takes no
 * class, id or style of its own. The HTML parsed here is KaTeX's output,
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
    return refused ? null : (fromHtmlIsomorphic(html, { fragment: true }).children as ElementContent[])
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

/**
 * Put each formula back into its slot.
 *
 * In text it is set by KaTeX. In code, in raw HTML (which is shown as text)
 * and in an attribute (a link's target, an image's text) no formula can
 * stand, so what was written returns. A slot no formula belongs to is removed.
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
      if (parents.some((above) => above.type === 'element' && (above.tagName === 'code' || above.tagName === 'pre'))) {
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
