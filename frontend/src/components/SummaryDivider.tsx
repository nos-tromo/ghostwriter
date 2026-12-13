import { useId, useState } from 'react'
import { DisclosureText, Divider } from '@infra/ui'
import type { SummaryOut } from '../api/types'
import { useLang, useT } from '../i18n/LanguageContext'
import { formatDate } from '../lib/format'
import { MarkdownProse } from './MarkdownProse'

/**
 * The line in the conversation where the chat's rolling summary ends: the
 * messages above it reach the model only as the summary. Closed, it names the
 * day it was written; open, it explains that and shows the summary's text.
 * The revealed region stands below the divider, never inside its label.
 */
export function SummaryDivider({ summary }: { summary: SummaryOut }) {
  const t = useT()
  const lang = useLang()
  const [open, setOpen] = useState(false)
  const regionId = useId()

  return (
    <>
      <Divider>
        <DisclosureText
          className="text-center"
          expanded={open}
          controls={regionId}
          onClick={() => setOpen((value) => !value)}
        >
          {t('summary.divider', { date: formatDate(summary.created_at, lang) })}
        </DisclosureText>
      </Divider>
      {open && (
        <div id={regionId} className="flex flex-col gap-2">
          <p className="text-sm text-muted-foreground">{t('summary.explain')}</p>
          <MarkdownProse text={summary.content} />
        </div>
      )}
    </>
  )
}
