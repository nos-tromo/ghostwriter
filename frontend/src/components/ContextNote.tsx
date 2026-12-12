import { Button, InfoIcon, WarningIcon } from '@infra/ui'
import { useT } from '../i18n/LanguageContext'

/**
 * What the chat's context window says to the user above the composer: one line, for the state that matters most.
 * In this order:
 *
 * - reasoning takes the room of every earlier message, which the chat would have without it: turning it off is
 *   the remedy, so that is the offer, and the line goes with the switch;
 * - earlier messages were left out (trimmed), and the window is still nearly full: they no longer fit. What would
 *   come next is not said;
 * - the window is nearly full, and what happens then: earlier messages are summarised, or drop out with
 *   summaries off. If they are already sent without their tool results, the same line says so;
 * - earlier messages were left out of this answer alone: a tool's results took their room, or its reasoning, and the
 *   next message has room again, as the ring shows;
 * - earlier messages are sent without their tool results (thinned).
 *
 * A new chat is offered only where it is the remedy: still trimmed, or nearly full with summaries off. Quiet, like the
 * lines under an answer: the text stays muted, and only the icon takes the warning colour, which it does when
 * there is something to do.
 *
 * Not a live region: it is a standing state of the chat, read in its place, and the ring beside the send
 * button carries the same number for a screen reader.
 *
 * @param nearlyFull - The ring is at or above its warning level (`nearlyFull(ratio)`, decided on the same
 *   unrounded ratio the ring gets).
 * @param trimmed - The latest answer's prompt left earlier turns out.
 * @param thinned - The latest answer's prompt left the tool results of earlier turns out.
 * @param noRoom - The latest answer was trimmed because it reasoned.
 * @param reasoning - Whether the next message thinks first.
 * @param summary - Whether the deployment summarises earlier turns.
 * @param onNewChat - Start a new chat.
 * @param onReasoningOff - Turn the reasoning switch off.
 * @returns The note, or nothing while no line applies.
 */
export function ContextNote({
  nearlyFull,
  trimmed,
  thinned,
  noRoom,
  reasoning,
  summary,
  onNewChat,
  onReasoningOff,
}: {
  nearlyFull: boolean
  trimmed: boolean
  thinned: boolean
  noRoom: boolean
  reasoning: boolean
  summary: boolean
  onNewChat: () => void
  onReasoningOff: () => void
}) {
  const t = useT()
  const newChat = { label: t('chat.new'), onClick: onNewChat }
  let text: string
  let action: { label: string; onClick: () => void } | undefined
  if (noRoom && reasoning) {
    text = t('context.no_room_reasoning')
    action = { label: t('context.reasoning_off'), onClick: onReasoningOff }
  } else if (trimmed && !noRoom && nearlyFull) {
    text = t('context.trimmed')
    action = newChat
  } else if (nearlyFull && summary) {
    text = t(thinned ? 'context.nearly_full_summary_thinned' : 'context.nearly_full_summary')
  } else if (nearlyFull) {
    text = t(thinned ? 'context.nearly_full_thinned' : 'context.nearly_full')
    action = newChat
  } else if (trimmed && !noRoom) {
    text = t('context.trimmed_once')
  } else if (thinned) {
    text = t('context.thinned')
  } else {
    return null
  }
  const Icon = action ? WarningIcon : InfoIcon
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
      {/* One item, so that where the line is too narrow for both, the button goes below the text. */}
      <div className="flex min-w-0 items-center gap-x-2">
        <Icon aria-hidden="true" className={`size-3.5 shrink-0 ${action ? 'text-warning' : 'text-muted-foreground'}`} />
        <p className="min-w-0 text-xs text-muted-foreground">{text}</p>
      </div>
      {action && (
        <Button type="button" variant="ghost" size="sm" className="h-6 shrink-0 px-2 text-xs" onClick={action.onClick}>
          {action.label}
        </Button>
      )}
    </div>
  )
}
