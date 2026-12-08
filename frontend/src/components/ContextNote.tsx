import { Button, InfoIcon, WarningIcon } from '@infra/ui'
import { useT } from '../i18n/LanguageContext'

/**
 * What the chat's context says to the user above the composer: the chat is nearly as long as the model can
 * read at once (with summaries on, that earlier parts will soon be summarised; off, a new chat is the
 * remedy), that tool results of earlier messages are no longer sent (thinned), and that earlier parts are
 * no longer sent at all (trimmed). A new chat is offered only where it is the remedy: trimmed, or nearly full
 * with summaries off. Quiet, like the lines under an answer: the text stays muted and only the icon takes
 * the warning colour, which it does only when a new chat is offered.
 *
 * Not a live region: it is a standing state of the chat, read in its place, and the ring beside the send
 * button carries the same number for a screen reader.
 *
 * @param nearlyFull - The ring is at or above its warning level (`nearlyFull(ratio)`, decided on the same
 *   unrounded ratio the ring gets).
 * @param trimmed - The latest answer's prompt left earlier turns out.
 * @param thinned - The latest answer's prompt left the tool results of earlier turns out.
 * @param summary - Whether the deployment summarises earlier turns.
 * @param onNewChat - Start a new chat.
 * @returns The note, or nothing while no line applies.
 */
export function ContextNote({
  nearlyFull,
  trimmed,
  thinned,
  summary,
  onNewChat,
}: {
  nearlyFull: boolean
  trimmed: boolean
  thinned: boolean
  summary: boolean
  onNewChat: () => void
}) {
  const t = useT()
  if (!nearlyFull && !trimmed && !thinned) return null
  const offerNew = trimmed || (nearlyFull && !summary)
  const Icon = offerNew ? WarningIcon : InfoIcon
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <Icon aria-hidden="true" className={`size-4 shrink-0 ${offerNew ? 'text-warning' : 'text-muted-foreground'}`} />
      <div className="min-w-0 flex-1 space-y-0.5 text-sm text-muted-foreground">
        {nearlyFull && <p>{t(summary ? 'context.nearly_full_summary' : 'context.nearly_full')}</p>}
        {thinned && <p>{t('context.thinned')}</p>}
        {trimmed && <p>{t('context.trimmed')}</p>}
      </div>
      {offerNew && (
        <Button type="button" variant="ghost" size="sm" onClick={onNewChat}>
          {t('chat.new')}
        </Button>
      )}
    </div>
  )
}
