import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { HelpDialog } from '@infra/ui'
import type { Lang } from '../i18n'
import { useLang, useT } from '../i18n/LanguageContext'
import de from './de.md?raw'
import en from './en.md?raw'

const GUIDES: Record<Lang, string> = { de, en }

/** The header's question mark and the user guide it opens, in the UI language.
 *  `/ghostwriter/#help` opens it too: the portal links there. */
export function AppHelp() {
  const t = useT()
  return (
    <HelpDialog title={t('help.title')} closeLabel={t('help.close')}>
      <ReactMarkdown remarkPlugins={[remarkGfm]}>{GUIDES[useLang()]}</ReactMarkdown>
    </HelpDialog>
  )
}
