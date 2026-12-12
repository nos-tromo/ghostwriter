# Audit log

The emitter is `ghostwriter` / `backend`: one hash-chained chain per process,
written to the container's stdout (`AUDIT_OUTPUT=container`), which obs-plane
collects. Start-up writes `admin` / `config.audit` with the operating mode. Its
`media` criterion says that video and audio are configured (Nextext's base and
key are set), not that they are offered: that also needs Nextext's readiness probe
to pass and workbench 0.9.0 or later. Its `summary` criterion is a boolean, as `vision`'s is:
`GHOSTWRITER_SUMMARY`.

- **References only.** Ids, counts, MIME types and sizes; never a title, a
  message, a file name, code or a transcript. The actor is the account
  (`X-Auth-User`); the sweep and start-up act as the system.
- **Fail closed.** An event that cannot be written stops its action: a request
  gets `500 Request failed.`, an answer ends with the `audit` error frame, a
  sweep batch deletes nothing.
- **Purpose.** From the SPA's purpose bar (`X-Audit-Purpose`), which the SPA
  shows only while `AUDIT_REQUIRE_PURPOSE` lists actions; without that, no
  purpose is stated. A request whose actions `AUDIT_REQUIRE_PURPOSE` lists and
  that states none gets 428 and a `denied` event. workbench gets the stated purpose, or the reason
  `ghostwriter chat`.
- **Request id.** The gateway's `X-Request-ID`, minted when none (or an invalid
  one) arrives; it goes on to the router and workbench. Each sweep batch has its own.

## Catalogue

`ai_call` events name the output by its hash only; `chat.answer` carries
`reasoning: true|false` and `images` (how many images the round sent) in its
criteria, never the thinking or an image. A round the model refused with its
images, sent again without them, is two `chat.answer` events.

| Route | Action / operation | Target | Children |
|---|---|---|---|
| `GET /api/chats` | `query` `chat.list` | `chat` (count) | — |
| `POST /api/chats` | `collect` `chat.create`, written before the chat exists | `chat` [id] | — |
| `GET /api/chats/{id}` | `query` `chat.read` | `chat` [id] | — |
| `PATCH /api/chats/{id}` | `modify` `chat.rename`, written before the rename | `chat` [id] | — |
| `DELETE /api/chats/{id}` | `delete` `chat.delete`, written first | `chat` [id] | `delete` `chat.workbench` |
| `POST /api/chats/{id}/messages` | `collect` `chat.message` | `message` [user id] | `ai_call` `chat.summary` per summary pass (criteria `pass`, `turns`, `finish_reason`, `stopped`; recipient `inference:chat`; an `error` outcome when the call failed), written after the call and before the summary is stored; `ai_call` `chat.answer` per round; `disclose` `chat.tool` per call attempt, before it is sent |
| `POST /api/chats/{id}/regenerate` | `modify` `chat.regenerate` | `message` [replaced id] | as messages, with the `chat.summary` children |
| `POST /api/chats/{id}/messages/{message_id}/continue` | `modify` `chat.continue`, written before anything is stored | `message` [continued id] | `ai_call` `chat.answer` for its one round |
| `POST /api/chats/{id}/stop` | none | — | — |
| `POST /api/chats/{id}/attachments` | `collect` `chat.attachment` | `attachment` [id] | `disclose` `chat.attachment` (`workbench:upload`), before the upload; an `error` one if it fails; `delete` `chat.workbench` (reason `chat_gone`) for a chat deleted during the upload; for a picture, a PDF or an Office file, `disclose` `chat.attachment` (`workbench:prepare`, criteria `kind`), before the prepare is sent (for an Office file, when its background prepare starts), and an `error` one (`reason`) if it fails; for a document with workbench 0.10.0 or later, `disclose` `chat.attachment` (`workbench:measure`, criteria `kind`) before the measure is sent (after the prepare, for a PDF or an Office file), and an `error` one (`reason`) if it fails; for a video or audio clip, `disclose` `chat.attachment` (`nextext:transcribe`, criteria `kind`, `bytes`) before the clip goes to Nextext (none when nothing can go: Nextext off since the upload, or the clips' gate never opened), and an `error` one (`reason`) if its round trip there fails, then `disclose` `chat.attachment` (`workbench:prepare`, criteria `kind`) before its transcript and frames go to workbench, and an `error` one (`reason`) if that or the prepare fails; and `delete` `chat.nextext` (target `job` [Nextext's id], criteria `deleted`) once its job at Nextext is deleted, `error` when Nextext could not delete it (a reconcile follows 4 minutes later) |
| `DELETE /api/chats/{id}/attachments/{attachment_id}` | `delete` `chat.attachment`, an attachment not yet sent, before anything goes | `attachment` [id], criteria `status` | `delete` `chat.workbench` with the file [workbench id] after workbench's delete: `files_deleted` (0 when workbench held it no more), or an `error` one (`reason`) when workbench could not delete it, the attachment kept |
| `GET /api/chats/{id}/attachments/{attachment_id}` | `query` `chat.attachment`, after its wait | `attachment` [id], criteria `status` | — |
| `GET /api/chats/{id}/attachments/{attachment_id}/preview` | `disclose` `file.preview` (`preview`), criteria `page` | `file` [id] | `error` child on failure |
| `GET /api/chats/{id}/files/{file_id}` | `disclose` `file.download` (`download`) | `file` [id] | `error` child on failure |
| `POST /api/transcribe` | `disclose` `speech.transcribe` (`inference:asr`), criteria `bytes`, `mime`, before the recording goes to the router | — | `ai_call` `speech.transcribe` (`inference:asr`) once the router answered, with the model and the transcript's hash; `error` when it could not transcribe |
| start-up, a chat delete that failed, or a take-back that failed: a `processing` attachment, or a `ready` document whose measure is `pending` | `disclose` `chat.attachment` (`workbench:prepare`; for a clip `nextext:transcribe`; for a `pending` measure `workbench:measure`, a second primary after the prepare's for a `processing` PDF) as the system, criteria `kind`, `requeued` | `attachment` [id] | an `error` one (`reason`) if the prepare or the measure fails; for a clip, the same children as an attached clip's |
| start-up, 4 minutes after a create whose answer was lost or a clip's own delete that failed, and the sweep: Ghostwriter's jobs at Nextext that no clip owns | `delete` `chat.nextext` as the system, written before the deletes, criteria `listed`, `at_start` | `job` (count) | an `error` one (`job`, count) for the jobs Nextext did not delete |
| the sweep | `delete` `retention.chat` | `chat` | `delete` `retention.chat.workbench` |
| the sweep | `delete` `retention.tool_content` | `tool_step` / `result` / `attachment` (manifests and measures) / `message` (an answer's notices, stripped to their codes) | — |

`/api/config`, `/api/whoami`, `/api/health` and `/metrics` are not audited. A
refusal before the action (400, 401, 404, 409, 410, 413, 415, 422, 503) records nothing.

## Reading it

- A primary event records an authorised attempt. A chat its owner deletes is
  gone only once its `chat.workbench` child is `ok` and its rows went; the sweep
  deletes the rows also when workbench failed (`retention.chat.workbench`
  `error`), and workbench's own period takes the files. A chat that never used
  workbench goes without it (`workbench: not_used`). A retry after a 502, or
  the next sweep after an interrupted one, writes a second primary.
- A failed upload records `disclose` `ok`, then `error`. A refusal after the
  hand-over leaves `collect` / `disclose` `ok` for an attachment without a row;
  the file stays in its chat's folder until the chat goes, or for 7 days.
- A picture, a PDF or an Office file is prepared after its upload has answered,
  so its `workbench:prepare` child follows the upload's events, possibly after
  other requests' events. An Office file is prepared in the background, one at a
  time, so its child is recorded when that prepare starts, which may be well
  after the upload answered; if the prepare fails, an `error` child follows and
  the attachment stays `ready` without a manifest, never asked again. A prepare
  whose hand-over cannot be written is not sent (the attachment settles with the
  token `audit`, without a child; an Office file stays `ready`). A prepare tried
  again after a busy workbench is the same hand-over, recorded once. A chat
  deleted meanwhile cancels the job: no `error` child follows. If that delete
  then fails (a 502, or a record that cannot be written) or a sweep batch does,
  the chat stays and its `processing` attachments are handed over again, as at
  start-up (`requeued`).
- A document is measured after its upload has answered (workbench 0.10.0 and
  later), so its `workbench:measure` child follows the upload's events, and a
  PDF's or an Office file's follows its `workbench:prepare` child, in the same
  job. Measures run one at a time, apart from the prepares, so the child may come
  well after the upload answered. A measure that fails gets an `error` child
  (`reason`) and the document reads as before, without a length; one whose
  hand-over cannot be written is not sent, without a child. A measure tried again
  after a busy workbench is the same hand-over, recorded once. A chat deleted or
  an attachment taken back meanwhile cancels it: no `error` child follows.
- A Continue (`POST …/messages/{message_id}/continue`) is recorded as a message is:
  its primary `modify` / `chat.continue`, naming the answer it goes on with, is written
  before anything is stored, and its one round is one `ai_call` / `chat.answer` child
  (`reasoning: false`, `images: 0`; it calls no tool, so no `chat.tool`). A Continue the
  server refuses (409 `busy`, or `not_continuable` for any answer but the chat's latest
  one cut at its length limit) records nothing and changes nothing. A record that cannot
  be written stops it with the `audit` error frame, as for a message.
- A notice is no event. What an answer tells of itself (`answer_cut`, `document_partial`,
  `document_unread`, `images_dropped`, `context_trimmed`, `context_thinned`, `reasoning_no_room`,
  `tools_unavailable`) is stored with the answer as codes, file ids and counts, never a
  name or content, and the `chat.answer` criteria are as they were. The sweep records, as `retention.tool_content` with the target
  `message`, the answers whose notices it strips to their codes
  ([retention.md](retention.md)).
- A video or audio clip goes to Nextext after its upload has answered, on its own
  two slots, so its `nextext:transcribe` child follows the upload's events. Its
  `workbench:prepare` child is written only once Nextext's job completed, also
  one skipped for no speech; the prepare after it is the same hand-over and is
  not recorded again. Its job is deleted at Nextext as soon as its artifacts are
  in workbench, or it failed, or the budget (`NEXTEXT_TIMEOUT`) was spent; the
  `chat.nextext` child records that delete by Nextext's job id only, `deleted:
  true` also for a job Nextext no longer held (it restarted). A clip whose chat
  is deleted, or that is taken back, while it is at Nextext still deletes its job
  and records that `chat.nextext` child, and nothing more. A hand-over to Nextext
  that cannot be written sends nothing (the clip fails with `audit`, without a
  child); one to workbench that cannot be written sends no artifact, and the job
  is still deleted. A clip that cannot reach Nextext at all (Nextext turned off
  since its upload, or the clips' gate never opened at start) records no
  hand-over: it fails `nextext_unavailable` with nothing sent. The `error` child's `reason` is `nextext_unavailable`,
  `nextext_failed`, `undecodable_media`, `timeout`, or workbench's token.
- A reconcile lists Ghostwriter's jobs at Nextext (`listed`: how many) and
  records how many no clip owns before it deletes any, by count only. At start
  (`at_start: true`) it deletes every job listed: each clip waits for it before
  it makes a job, so none is this process's. Four minutes after a create whose
  answer was lost (it timed out or did not read, or the clip was cancelled
  meanwhile, so Nextext may have made a job whose id never came back), or after
  a clip's own delete that failed, it spares the jobs younger than 3 minutes, and
  the sweep's spares those younger than `NEXTEXT_TIMEOUT` and 60 s; both spare
  every job a clip owned when the list went out or owns when it answers. One
  reconcile runs at a time, so no two count the same job. With nothing to
  delete, or a Nextext that cannot list, it records nothing, and neither does
  the probe's list of the jobs after Nextext refused the key, which reads and
  deletes no job; a reconcile whose
  record cannot be written deletes nothing (at start, the clips then go on, and
  the sweep goes on to the chats). Its `error` child counts the jobs Nextext did
  not delete, also those a reconcile past its 60 s left; the next reconcile lists
  them again.
- A download cut off after its 200 keeps its `ok` event.
- A sweep event names at most 200 ids. Its `cutoff` is the sweep's own time;
  `period_days` is the configured period, also during a notice.
