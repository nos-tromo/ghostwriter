export const en = {
  // the page
  'app.title': 'Ghostwriter',

  // appheader
  'appheader.home': 'Apps',
  'appheader.theme_system': 'system',
  'appheader.theme_light': 'light',
  'appheader.theme_dark': 'dark',
  'appheader.sign_out': 'Sign out',
  'appheader.sidebar_toggle': 'Toggle sidebar',

  // help (the guide itself: src/help/en.md)
  'help.title': 'User guide',
  'help.close': 'Close',

  // chat list
  'chat.list': 'Chats',
  'chat.list_empty': 'No chats yet.',
  'chat.loading': 'Loading chats…',
  'chat.new': 'New chat',
  'chat.untitled': 'New chat',
  'chat.options': 'Options for {title}',
  'chat.rename': 'Rename',
  'chat.title': 'Chat title',
  'chat.delete': 'Delete',
  'chat.delete_confirm': 'Delete this chat and its files?',
  'chat.delete_busy': 'Stop the answer before deleting the chat.',
  'chat.delete_files': "The chat's files could not be deleted; try again.",

  // conversation
  'chat.empty': 'Ask anything, or attach a document.',
  'chat.empty_text_only': 'Ask anything.',
  'chat.loading_messages': 'Loading the chat…',
  'chat.summarising': 'Summarising earlier messages…',
  'chat.scroll_to_bottom': 'Scroll to the latest message',
  'chat.answer_pending': 'Working on an answer…',
  'chat.thinking': 'thinking…',
  'chat.regenerate': 'Regenerate',
  'chat.copy_answer': 'Copy answer',
  'chat.copy_code': 'Copy code',
  'chat.answer_busy': 'An answer is still being written in this chat.',
  'chat.no_answer': 'There is no answer to regenerate.',
  'chat.not_continuable': 'Only the latest answer cut at the length limit can be continued.',
  'chat.images_dropped': 'The model did not take the pictures; it answered without them.',
  'chat.attachment_processing': 'Wait until the attached files are ready.',

  // the reasoning switch
  'chat.reasoning_state': 'Reasoning: {mode}',
  'chat.reasoning_on': 'On — the model thinks before answering',
  'chat.reasoning_off': 'Off — faster, plain answer',

  // the composer
  'composer.placeholder': 'Write a message',
  'composer.attach': 'Attach files',
  'composer.drop': 'Drop files to attach them',
  'composer.uploading': 'Attaching {name}…',
  'composer.remove': 'Remove {name}',
  'composer.error_type': '{name}: this file type is not supported.',
  'composer.error_size': '{name} is larger than 50 MB.',
  'composer.error_upload': '{name} could not be attached.',
  'composer.error_storage_full':
    'Your files fill the space workbench allows; delete a chat or wait for files to expire.',
  'composer.error_purpose': '{name} was not attached: attaching files needs a stated purpose.',
  'composer.error_too_many_pending': 'Send the attached files before adding more.',
  'composer.error_clip': '{name} cannot be attached now: video and audio are not available.',
  'composer.processing': 'Preparing {name}…',
  'composer.transcribing': 'Transcribing {name}…',
  'composer.removing': 'Removing {name}…',
  'composer.error_remove': '{name} could not be removed.',
  'composer.processing_hint': 'Sending waits until the attached files are ready.',
  'composer.transcribing_hint': 'Video and audio take longer: they are transcribed before they are sent.',
  'composer.unreadable': '{name} could not be read; the model will be told.',
  'composer.too_long': 'Read only in parts',
  'composer.images_cap':
    'At most {max} images go to the model with one message; the others are only named.',
  'composer.send': 'Send',
  'composer.stop': 'Stop',

  // how full the chat's context is: the ring at the composer, and the note above it
  'context.meter': 'Context window: about {n} % used',
  'context.nearly_full': 'Context window nearly full – earlier messages will soon drop out.',
  'context.nearly_full_thinned':
    'Context window nearly full – earlier messages are in it without their tool results and will soon drop out.',
  'context.nearly_full_summary': 'Context window nearly full – earlier messages will soon be summarised.',
  'context.nearly_full_summary_thinned':
    'Context window nearly full – earlier messages are in it without their tool results and will soon be summarised.',
  'context.thinned': 'Earlier messages are in the context window without their tool results.',
  'context.trimmed': 'Earlier messages no longer fit in the context window.',
  'context.trimmed_once': 'For this answer, earlier messages did not fit in the context window.',
  'context.no_room_reasoning': 'With reasoning, the context window is too small – the model misses earlier messages.',
  'context.reasoning_off': 'Turn reasoning off',

  // the divider where earlier messages were summarised
  'summary.divider': 'Earlier messages summarised · {date}',
  'summary.explain': 'The model reads the messages above only as this summary.',

  // a picture at full size
  'lightbox.close': 'Close',

  // dictation
  'mic.start': 'Dictate',
  'mic.stop': 'Stop dictating',
  'mic.denied': 'Microphone access was denied.',
  'mic.unsupported': 'This browser cannot record audio.',
  'mic.unavailable': 'No microphone could be used.',
  'mic.limit': '{s} s left',

  // what an answer says about itself, under it
  'notice.answer_cut': 'The answer was cut at the length limit.',
  'notice.continue': 'Continue',
  'notice.document_partial': "Of '{name}', {read} of {total} {units} were read.",
  'notice.document_partial_generic': 'A document was read only in part.',
  'notice.document_unread': "'{name}' was not read for this answer.",
  'notice.document_unread_generic': 'An attachment was not read for this answer.',
  'notice.tools_unavailable': 'The tools could not be reached for this answer, so attached files were not read.',
  'notice.retry': 'Try again',
  'unit.page': 'pages',
  'unit.page_one': 'page',
  'unit.slide': 'slides',
  'unit.slide_one': 'slide',
  'unit.paragraph': 'paragraphs',
  'unit.paragraph_one': 'paragraph',
  'unit.row': 'rows',
  'unit.row_one': 'row',
  'unit.line': 'lines',
  'unit.line_one': 'line',

  // the trail of tool steps
  'trail.steps': '{n} steps',
  'trail.steps_one': '1 step',
  'trail.list_files': 'Listed the files',
  'trail.read_document': 'Read {detail}',
  'trail.read_document_unnamed': 'Read a document',
  'trail.view_file': 'Looked at {detail}',
  'trail.view_file_unnamed': 'Looked at a file',
  'trail.search_files': 'Searched for {detail}',
  'trail.search_files_unnamed': 'Searched the files',
  'trail.run_python': 'Ran Python',
  'trail.inspect_template': 'Inspected the template {detail}',
  'trail.inspect_template_unnamed': 'Inspected a template',
  'trail.fill_template': 'Filled the template {detail}',
  'trail.fill_template_unnamed': 'Filled a template',
  'trail.write_table': 'Wrote the table {detail}',
  'trail.write_table_unnamed': 'Wrote a table',
  'trail.write_document': 'Wrote the document {detail}',
  'trail.write_document_unnamed': 'Wrote a document',
  'trail.write_presentation': 'Built a presentation from {detail}',
  'trail.write_presentation_unnamed': 'Built a presentation',
  'trail.other': 'Used {tool}',
  'trail.expired': 'Details deleted after {days} days',
  'trail.status_running': 'Running',
  'trail.status_ok': 'Done',
  'trail.status_error': 'Failed',

  // result cards
  'result.more_rows': '{count} more rows',
  'result.more_rows_one': '1 more row',
  'result.more_rows_unknown': 'More rows in the file',
  'result.expired': 'Expired',
  'result.download': 'Download',
  'result.download_named': 'Download {name}',
  'result.loading': 'Loading {name}…',

  // why an answer ended early
  'error.model': 'The model did not answer. Try again.',
  'error.audit': 'The answer stopped: it could not be recorded.',
  'error.internal': 'Something went wrong.',
  'error.context': 'This request does not fit in the context window. Shorten your message or start a new chat.',
  'error.not_stored': 'The answer could not be saved.',
  'error.lost': 'The connection was lost. The answer is shown as far as it was saved.',

  // retention note
  'retention.chats': 'Chats are deleted {days} days after they were started.',
  'retention.files': 'Files and tool results are deleted after {days} days.',

  // purpose (PurposeBar; {max} is filled in by the bar)
  'purpose.label': 'Purpose',
  'purpose.empty': 'No purpose stated',
  'purpose.required': 'Purpose required',
  'purpose.title': 'Purpose',
  'purpose.description':
    'Sent with each request you make in this app until you change or clear it, or the session ends.',
  'purpose.requested': 'This action needs a stated purpose.',
  'purpose.case_ref': 'Case reference',
  'purpose.reason': 'Reason',
  'purpose.save': 'Save',
  'purpose.cancel': 'Cancel',
  'purpose.clear': 'Clear',
  'purpose.error_length': 'At most {max} characters.',
  'purpose.error_control': 'Remove line breaks, tabs and other control characters.',
  'purpose.error_header': 'Too long to send together. Shorten one of the fields.',
  'purpose.error_empty': 'Enter a case reference or a reason.',

  // common
  'common.cancel': 'Cancel',
  'common.copied': 'Copied',
  'common.error_request': 'Something went wrong ({status}). Please try again or contact support.',
  'common.error_unknown': 'Something went wrong. Please try again or contact support.',
  'common.error_network': 'Service unreachable. Please check your connection or try again later.',
  'common.error_purpose_required':
    'This action needs a stated purpose. Please state one in the header and try again.',
}
