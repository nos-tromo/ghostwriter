"""One message's answer: model rounds, and workbench's tools between them, within the message's caps.

The loop discovers workbench's tools, then streams rounds. Each round's messages are
fitted to the prompt budget (:func:`~ghostwriter.agent.context.fit`); a reasoning message has
the smaller budget and every round of it asks the model to think. Text goes out as it
arrives, a blank line between two rounds' texts, and the answer stored is exactly what went
out. A round that asks for calls runs them in order, at most ``MAX_CALLS_PER_ROUND``: a call
to a tool not offered, with arguments that are not an object or an id the record cannot hold
(:data:`CALL_ID`), or with less than ``TOOL_CUTOFF_S`` left of the message's wall is refused to the
model and never sent; the last also withdraws the tools for the rest of the message. A call sent takes
its timeout, or what is left of the wall if that is less. A round
at its cap (its finish reason ``length``, or its output tokens at its ``max_tokens``: vLLM says
``tool_calls`` once a call's name streamed, at the cap too) may have cut its last call: that
call, its arguments not an object or empty, is refused as cut, and the model reads to make them
shorter. Without a usage count, only the finish reason tells the cap. A call workbench answers
busy is sent once more after ``BUSY_RETRY_S``, while its timeout still fits.
Every call is disclosed before it is sent, and every round recorded after it ends. A question that attached a
file the model reads only through a tool (:func:`~ghostwriter.agent.notices.to_open`: a document, a clip, or a
picture the turn does not see) makes its first round call one: on vllm its ``tool_choice`` is ``required``, and a
router that refuses that before any text is asked once more with ``auto``.

Every round reads the chat's summary, when it has one, in its system message, and the earlier turns after its
anchor. Before the first round, a message whose first round would leave earlier turns out (a dry fit of the question
alone, with the first round's offer and sight) folds the oldest of them into the summary while summaries are on
(``GHOSTWRITER_SUMMARY``; off, the message goes on trimmed, as before): :class:`StatusEvent` ``summarising`` first,
then at most ``MAX_SUMMARY_PASSES`` passes (:mod:`ghostwriter.agent.summary`), each one call without tools or
thinking, in up to ``SUMMARY_TOKENS``, recorded (:meth:`TurnAudit.summarised`) once it ended and then stored, anchored
at the last turn it folds; then ``answering``, however the passes ended. A pass that failed, wrote nothing, was
stopped or could not be stored stores nothing and ends the passes: the message goes on trimmed and told, and a stop
ends it as a stop before the first round does. A record that cannot be written ends the turn. The wall starts again
once the passes have ended, so that it bounds the tools alone. The first fold plan in the process that cannot meet
its target logs a warning naming ``GHOSTWRITER_CONTEXT_TOKENS``, and the first pass in the process that ends empty,
neither stopped nor failed, a warning with its number alone. The turns folded are only ever before the question,
so the anchor is never the answer being written, and Regenerate, which replaces only that answer, keeps the summary.

The user is told, as a notice, what limited the answer (:class:`~ghostwriter.agent.notices.NoticeEvent`),
and the answer's progress keeps each notice told. With workbench on but no tool offered to the first round (its
discovery failed), ``tools_unavailable`` comes first, before any text, and the prompt asks the model to have the
message sent again (:data:`~ghostwriter.agent.prompt.UNREACHABLE`); no file notice follows it. Every round, a
continuation's too, fills a
:class:`~ghostwriter.agent.context.FitReport`, filled again when the round goes once more without images:
when the request the router took sent earlier turns without their tool rounds, ``context_thinned`` is told, and
when it left earlier turns out, or did not carry the chat's summary whole, ``context_trimmed``, each with that
request's first event, before that round's text, once per answer: by the first round it holds for, which is a later
one when a tool's results take the room, and never again by a continuation of an answer that already tells it; a
request the router refused tells nothing. A reasoning message whose question leaves no room for any earlier turn,
where a round without thinking would have room (:meth:`_Request.room`), tells ``reasoning_no_room`` after its
``context_trimmed``: turning reasoning off is then what helps, and a new chat is not. The last round,
one without calls and not stopped, that ends at its cap (:func:`_at_cap`, the reasoning cap for a reasoning
message) is followed by ``answer_cut``. Each call goes into the answer's :class:`~ghostwriter.agent.notices.Reading`
with what the model reads back of it; once the rounds have ended, a stop or a model error included, the loop tells
``document_partial`` for each attachment of the chat a ``read_document`` read only in part, then ``document_unread``
for each attachment of the question no call opened, none of either after a ``run_python`` or ``search_files``
call. An error that ended the rounds comes after them, last.

A file a call wrote is no card while the answer is at work: its step says what was made, and nothing can be
downloaded. Once the rounds have ended, however they ended (a stop, an error, a record that could not be
written), its results become the answer's cards, before the file notices
(:func:`~ghostwriter.agent.tools.final_outputs`): several files are several results, and only a file that was
overtaken is left out (written again under its name, made into another by a later call, or an earlier version of
a document); a file the answer names after its last file was written is a result whatever came after it. A draft
the model wants an opinion on is the file of an answer that ends with its question.

A round goes out without tools past ``GHOSTWRITER_MAX_TOOL_ROUNDS``, below ``TOOL_CUTOFF_S`` of the wall
(``GHOSTWRITER_MESSAGE_WALL``), or once the tools were withdrawn, and it is the last: the model must answer.
A last round that leaves the answer without a result (:func:`_ended_empty`: it asked for calls it was not
offered, or said nothing and did not end at its cap) ends it with the model error. The turn also
ends on a round without calls, on a stop (after the call in flight; no round starts once the
stop is set) and on a model error. A round that fails once the stop is set, as a stalled
router's read timing out, ends the turn as stopped, not with the model error. No round is
assumed to end in any given time: the wall is read from the clock before each round, each
call and each retry. A call id an earlier call of the turn already has is made unique, so that
each call's images and records stay its own.

A turn sees when the model sees (:class:`~ghostwriter.vision.Vision`) and workbench's listing for a
call that takes images holds ``view_file``. Then images go with the rounds
(:mod:`ghostwriter.agent.images`): the rounds are offered that listing, ``view_file`` included, the system
prompt says how to look (and, while Nextext is up and workbench is 0.9.0 or later, how to take a clip's
transcript and frames), and the turn's calls ask workbench for images. A turn that does not see is
offered the listing of a call without images, as workbench 0.6 gave it, which promises no image; so is
every round after a refusal. The question carries its attached pictures, and a
follow-up those of earlier questions that fit; their renditions are fetched before the round that
first sends them, once per message, and one not found is a note. A round's tool images follow its
tool messages in one user message, the oldest retired beyond ``GHOSTWRITER_MAX_IMAGES``; one the
request had no room for stays named as never shown, and the tool message says how many were
returned, never that they were shown. Ghostwriter sets the ``strips`` of ``view_file`` and
``read_document`` by the file a call reads. The bytes live in the message's bank, in memory, until
its answer ends, and a data URL exists only in the list a round is streamed with. A round the
router refuses with images before any text
(:data:`REFUSED_IMAGE_STATUSES`) is sent once more without them, after a :class:`NoticeEvent`, and
the rest of the turn goes as for a model that does not see: no ``view_file``, no word on how to look,
no images asked for, no ``strips``, and a tool's images named as not shown; no note, those the turn
wrote before included, sends the model to ``view_file`` any more. Each round is recorded with how many
images it sent.

A round the router refuses before any text for its length (:func:`_refuses_context`: a status of
:data:`REFUSED_CONTEXT_STATUSES` and one of :data:`CONTEXT_REFUSALS` in its message or body) goes the same
way while it carried images. A round without images, or sent again without them and refused again, ends the
turn with the ``context`` error (:data:`CONTEXT_ERROR`), not the model error, and the log names
``GHOSTWRITER_CONTEXT_TOKENS``, which may be above the model's context.

When the answer ends, however it ends, the loop estimates the tokens the next message's prompt starts with
(:func:`~ghostwriter.agent.context.next_prompt_tokens`: the offer's system prompt with the chat's summary, its tools,
and every turn after the summary's anchor, this one among them, each in its base form) and stores it with the
answer; the caller's :class:`TurnOutcome` carries it too. A turn stopped before it began has none, and nor has an
answer whose estimate failed.

A continued turn (:attr:`Turn.continued`, Continue) goes on with an answer cut at its length limit, in place: one
round, without tools or thinking, with the budget of a round without thinking, whose text is appended to the
answer so far (:attr:`_Progress.base`). It never folds turns into the summary. It sends the summary and the earlier
turns after its anchor as any round does, then the turn itself as history replays it, the answer so far last
(:func:`~ghostwriter.agent.context.continuation`): vllm goes on in that message,
any other provider is asked to go on after it. The answer's stored notices are kept as they are, and only
``answer_cut`` is computed again: it goes once the round wrote text and ended cleanly below ``MAX_ANSWER_TOKENS``, and
otherwise (a round without text, a failed round, a stop, a cut) stays where it was and is told again, before an error.
Besides it only a thinning or a trim the answer does not tell yet is told, as for any round. The round calls no tool:
a call it asks for anyway is not run, and is no model error, nor is a round without text (:func:`_ended_empty` holds
only for a message's rounds). Its estimate of the next prompt is made as an answer's is, for the next message as it
will be offered (with sight, while a turn would see), though its own round went without.
A continuation stopped before it began reads and stores nothing.

The log holds round and pass numbers, counts and exception types; never a message, an argument, a result,
a label, an image, a summary or the router's refusal text. Each round logs how it ended (its seconds into the
message's wall, which starts after a summary, finish reason, calls and output tokens), each call not sent its place,
its refusal's token and its tool (``?`` for a tool not offered), and a round offered no tools why.
"""

import dataclasses
import re
import threading
import time
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final, Literal, Protocol, TypeAlias
from uuid import uuid4

import openai
from loguru import logger

from ghostwriter.agent.context import (
    FitReport,
    PastTurn,
    continuation,
    estimate_tokens,
    finished_turn,
    fit,
    messages_tokens,
    next_prompt_tokens,
)
from ghostwriter.agent.images import (
    UNSEEN,
    ImageBank,
    ImageBudget,
    attachment_parts,
    forget_view_file,
    is_ref,
    materialise,
    newest_tool_images,
    note,
    parts_of,
    refs,
    retire_tool_images,
    strips_for_path,
    tool_image_message,
    without_images,
)
from ghostwriter.agent.limits import (
    BUSY_RETRY_S,
    CHARS_PER_TOKEN,
    MAX_ANSWER_TOKENS,
    MAX_CALLS_PER_ROUND,
    MAX_SUMMARY_PASSES,
    REASONING_ANSWER_TOKENS,
    SUMMARY_TOKENS,
    TOOL_CUTOFF_S,
    prompt_tokens,
)
from ghostwriter.agent.notices import NoticeEvent, Reading, to_open
from ghostwriter.agent.prompt import system_prompt
from ghostwriter.agent.stream import RoundDone, TextDelta, ToolCall, stream_round
from ghostwriter.agent.summary import fold_plan, pass_batches, pass_room, summary_messages, summary_text
from ghostwriter.agent.tools import (
    BUSY_TOKENS,
    CUT_ARGUMENTS,
    HIDDEN_ARGUMENTS,
    REFUSALS,
    STRIPPED_TOOLS,
    Refusal,
    compact,
    echoed_arguments,
    final_outputs,
    function_tools,
    parse_arguments,
    result_kind,
    step_detail,
    tool_message,
)
from ghostwriter.config import Settings
from ghostwriter.db import utcnow
from ghostwriter.inference import ModelClient, inference_headers
from ghostwriter.nextext import NextextHealth, serves_media
from ghostwriter.schemas import NoticeCode, ResultOut, StepOut
from ghostwriter.store import ChatStore, UserTurn
from ghostwriter.utils.audit_event import AuditWriteError
from ghostwriter.vision import VIEW_TOOL, Vision
from ghostwriter.workbench import (
    CallFor,
    Discovery,
    OutputFile,
    RenditionRequest,
    ToolFailure,
    ToolImage,
    ToolResult,
    WorkbenchClient,
    chat_folder,
)

#: A call id the store and the audit take; a call with another is refused, and answered under one the loop mints.
CALL_ID: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
#: What the user is told when a model round failed.
MODEL_ERROR = "The model did not answer."
#: What the user is told when the router refused a round for its length.
CONTEXT_ERROR: Final = "This chat is too long for the model."
#: What the user is told when anything else broke the answer.
INTERNAL_ERROR = "The answer could not be finished."
#: What the user is told when the answer was shown but could not be stored.
NOT_STORED_ERROR: Final = "The answer could not be saved."
#: The router's statuses for a request it may have refused for its images; such a round is sent once more without.
REFUSED_IMAGE_STATUSES: Final = frozenset({400, 413, 422})
#: The router's statuses for a request it may have refused for its ``tool_choice`` ``required``.
REFUSED_CHOICE_STATUSES: Final = frozenset({400, 422})
#: The router's statuses for a request it refused for its length.
REFUSED_CONTEXT_STATUSES: Final = frozenset({400, 413})
#: What the router says of a prompt longer than the model's context, lower case: one of these in a refusal's
#: message or body makes it a refusal for length.
CONTEXT_REFUSALS: Final = (
    "context length",
    "context window",
    "maximum context",
    "contextwindowexceeded",
    "too many tokens",
    "prompt is too long",
    "input is too long",
)


@dataclass(frozen=True)
class Turn:
    """One message to answer.

    Attributes:
        chat_id: The chat.
        owner: Its owner.
        user_message_id: The message answered.
        assistant_message_id: The answer being written.
        call: The chat as workbench is called for it.
        request_id: The request's correlation id.
        cancel: Set to stop the answer.
        reasoning: The message's reasoning switch: every round may think first.
        continued: Whether the turn goes on with the answer, cut at its length limit, in place: one round without
            tools or thinking, its text appended to the answer's.
    """

    chat_id: str
    owner: str
    user_message_id: str
    assistant_message_id: str
    call: CallFor
    request_id: str
    cancel: threading.Event
    reasoning: bool = False
    continued: bool = False


@dataclass(frozen=True)
class TokenEvent:
    """Answer text, as it arrived.

    Attributes:
        text: Text not sent before.
    """

    text: str


@dataclass(frozen=True)
class StepEvent:
    """A tool step: ``running``, then ``ok`` or ``error`` under the same id.

    Attributes:
        step: The step.
    """

    step: StepOut


@dataclass(frozen=True)
class ResultEvent:
    """A file a tool wrote, as a card.

    Attributes:
        result: The card.
    """

    result: ResultOut


@dataclass(frozen=True)
class ErrorEvent:
    """Why the answer ended early.

    Attributes:
        code: ``model``, ``audit``, ``internal``, ``context`` (the router refused a round for its length), or
            ``not_stored`` (the answer could not be stored: what was shown is gone on the next read).
        message: What the user is told.
    """

    code: Literal["model", "audit", "internal", "context", "not_stored"]
    message: str


@dataclass(frozen=True)
class StatusEvent:
    """What the answer is doing before its text: summarising earlier turns, then answering.

    Attributes:
        state: ``summarising`` before the first pass of a compaction; ``answering`` once it ended, however it ended.
    """

    state: Literal["summarising", "answering"]


TurnEvent: TypeAlias = TokenEvent | StepEvent | ResultEvent | NoticeEvent | ErrorEvent | StatusEvent


@dataclass
class TurnOutcome:
    """What a turn leaves for its caller once it has ended, filled by :meth:`AgentLoop.run`.

    Attributes:
        context_estimate: The estimated tokens of the prompt after this answer, as stored with it; ``None`` when
            the turn ended before it began or the estimate failed.
        stored: Whether the answer was stored; ``False`` once its store failed, so what was shown is not kept.
    """

    context_estimate: int | None = None
    stored: bool = True


class TurnAudit(Protocol):
    """Where a turn records what it discloses, each model round and each summary pass.

    A pass is recorded (:meth:`summarised`) once its call ended and before anything of it is stored, so a summary
    whose record cannot be written is never kept.
    """

    def disclosed(self, *, tool: str, round: int, call_id: str, attempt: int) -> None:
        """Record a call about to be sent to workbench.

        Args:
            tool: The tool.
            round: The model round that asked for it.
            call_id: The call's id in the turn: the model's, unless an earlier call of the turn had it.
            attempt: 1, or 2 for the retry after a busy answer.

        Raises:
            AuditWriteError: When the record could not be written; the call is not sent.
        """
        ...

    def model_called(
        self, *, round: int, done: RoundDone | None, outcome: Literal["ok", "error"], images: int = 0
    ) -> None:
        """Record a model round once it ended; a round refused with images and sent again is recorded twice.

        Args:
            round: The round.
            done: How it ended; ``None`` when it failed.
            outcome: ``ok``, or ``error`` for a failed round.
            images: How many images it sent.

        Raises:
            AuditWriteError: When the record could not be written.
        """
        ...

    def summarised(self, *, pass_no: int, turns: int, done: RoundDone | None, outcome: Literal["ok", "error"]) -> None:
        """Record a summary pass once its call ended, before anything of it is stored.

        Args:
            pass_no: The pass, from 1.
            turns: The turns it folds.
            done: How its call ended; ``None`` when it failed.
            outcome: ``ok``, or ``error`` for a failed call.

        Raises:
            AuditWriteError: When the record could not be written; nothing of the pass is stored.
        """
        ...


@dataclass
class _Progress:
    """What one message's answer has done so far.

    Attributes:
        started: The clock's reading the message's wall counts from: the answer's start, set again once a
            compaction's passes have ended.
        base: The answer's text before this turn, which a continuation appends to; empty for a new answer.
        shown: Every text sent, in order.
        steps: Steps stored so far.
        writes: Each call that wrote files, in order: its arguments as compact JSON, and its files; the answer's
            cards are picked from them when it ends (:func:`~ghostwriter.agent.tools.final_outputs`).
        written: How many texts had been shown when the last of them was written: what follows is the answer's
            closing text, where the model names its results.
        withdrawn: Whether the tools were withdrawn for the rest of the message.
        notices: Every notice the user was told, in order.
        no_room: Whether the message thinks and so leaves no room for any earlier turn, where a round without
            thinking would have room: told as ``reasoning_no_room`` with the message's trim.
        next_prompt: Estimates the tokens of the next message's prompt from the answer's text, as the turn stands
            when it is called (the offer in force, the turn's messages); set once the turn's messages exist, and
            ``None`` until then.
        reading: What the message's calls opened and read, which the notices about files are told from.
    """

    started: float
    base: str = ""
    shown: list[str] = field(default_factory=list)
    steps: int = 0
    writes: list[tuple[str, tuple[OutputFile, ...]]] = field(default_factory=list)
    written: int = 0
    withdrawn: bool = False
    notices: list[NoticeEvent] = field(default_factory=list)
    no_room: bool = False
    next_prompt: Callable[[str], int] | None = None
    reading: Reading = field(default_factory=Reading)

    @property
    def text(self) -> str:
        """The answer's text as it is stored: the base, then every text sent."""
        return self.base + "".join(self.shown)

    def told(self, event: NoticeEvent) -> NoticeEvent:
        """Keep a notice the user is told, for the answer.

        Args:
            event: The notice.

        Returns:
            The same notice, to be yielded.
        """
        self.notices.append(event)
        return event

    def tells(self, code: NoticeCode) -> bool:
        """Return whether the answer already tells a notice.

        Args:
            code: The notice's code.

        Returns:
            Whether a notice of that code is among those told: of a continuation, the stored ones too.
        """
        return any(notice.code == code for notice in self.notices)


@dataclass
class _Sight:
    """What one message's answer does with images.

    Attributes:
        sees: Whether the turn sees, as the message began: the model sees, and workbench's listing for
            images holds ``view_file``.
        budget: What an image costs a round and how many a request carries; ``None`` while the turn
            does not see.
        known: The sizes of the pictures the chat attached that are ready to be seen, by path.
        bank: The bytes of the message's images, by ref key; it goes when the answer ends.
        tried: The keys of the attached pictures whose renditions were asked for, found or not.
        dropped: Whether the model refused images: the rest of the turn goes as without sight.
    """

    sees: bool
    budget: ImageBudget | None
    known: dict[str, tuple[int, int]]
    bank: ImageBank = field(default_factory=dict)
    tried: set[str] = field(default_factory=set)
    dropped: bool = False

    @property
    def showing(self) -> bool:
        """Whether images go to the model now: it sees, and has not refused them.

        Only then is ``view_file`` offered, do the calls ask workbench for images and carry ``strips``,
        and do a tool's images go to the model.
        """
        return self.sees and not self.dropped

    @property
    def fixed(self) -> int | None:
        """The tokens one image costs, or ``None`` to count it by its pixels."""
        return None if self.budget is None else self.budget.fixed

    def arguments(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return a call's arguments with those Ghostwriter sets.

        Whatever the model sent for :data:`~ghostwriter.agent.tools.HIDDEN_ARGUMENTS` is dropped.
        While images go to the model, a ``view_file`` or ``read_document`` call of a path gets the
        strips :func:`~ghostwriter.agent.images.strips_for_path` names for its file, if any.

        Args:
            tool: The tool.
            arguments: The arguments, as the model wrote them; never changed.

        Returns:
            The arguments to send.
        """
        kept = {key: value for key, value in arguments.items() if key not in HIDDEN_ARGUMENTS}
        path = arguments.get("path")
        if self.showing and tool in STRIPPED_TOOLS and isinstance(path, str):
            strips = strips_for_path(path, fixed=self.fixed, known=self.known)
            if strips is not None:
                kept["strips"] = strips
        return kept


@dataclass(frozen=True)
class _Seen:
    """Whether a message's turn sees, read once as it begins.

    Attributes:
        model_sees: Whether the model sees (:class:`~ghostwriter.vision.Vision`).
        full: workbench's listing for a call that takes images, asked only while the model sees; ``None`` otherwise,
            or when that discovery failed.
        sees: Whether the turn sees: the model sees, and that listing holds ``view_file``.
        budget: What an image costs and how many a request carries while the turn sees; ``None`` otherwise.
    """

    model_sees: bool
    full: Discovery | None
    sees: bool
    budget: ImageBudget | None


@dataclass(frozen=True)
class _Offer:
    """A round's system prompt and the tools it may offer.

    Attributes:
        system: The system prompt.
        tools: The tools, as OpenAI functions.
        names: Their names.
    """

    system: str
    tools: list[dict[str, Any]]
    names: list[str]


@dataclass
class _Request:
    """What each round's request is fitted from, besides the current turn.

    Attributes:
        seeing: The offer while images go to the model: workbench's listing for images, ``view_file``
            among the tools, and the system prompt saying how to look; ``None`` for a turn that does not see.
        blind: Makes the offer without either, from workbench's listing for a call without images, for a
            turn that does not see, or once the model refused images; asked at most once, when a round
            first needs it.
        past: The earlier turns after the summary's anchor, oldest first; a compaction's stored pass takes the
            turns it folded off the front.
        budget: The tokens a round's prompt may take.
        summary: The chat's summary, which every round's system message carries; ``None`` for none. A compaction's
            stored pass replaces it.
    """

    seeing: _Offer | None
    blind: Callable[[], _Offer]
    past: Sequence[PastTurn]
    budget: int
    summary: str | None = None
    _blind: _Offer | None = field(default=None, init=False, repr=False)

    def offer(self, sight: _Sight) -> _Offer:
        """Return the offer of a round.

        Args:
            sight: The turn's images.

        Returns:
            :attr:`seeing` while images go to the model, else the blind offer.
        """
        if sight.showing and self.seeing is not None:
            return self.seeing
        if self._blind is None:
            self._blind = self.blind()
        return self._blind

    def room(self, question: dict[str, Any], sight: _Sight, *, budget: int | None = None) -> int:
        """Return the tokens a message's first round has for the earlier turns and the summary.

        Args:
            question: The question's message.
            sight: The turn's images: the first round's offer, and what an image costs.
            budget: The round's budget; :attr:`budget` when ``None``.

        Returns:
            The budget less the system prompt without the summary, the question and the tool schemas; zero or less
            when the question leaves no room for any turn.
        """
        offer = self.offer(sight)
        head = [{"role": "system", "content": offer.system}, question]
        tools = estimate_tokens(offer.tools) if offer.tools else 0
        return (self.budget if budget is None else budget) - messages_tokens(head, sight.budget) - tools

    def fitted(
        self, current: list[dict[str, Any]], sight: _Sight, *, tooled: bool, report: FitReport | None = None
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return a round's messages, fitted to the budget, and the tools it offers.

        Args:
            current: The current turn's messages.
            sight: The turn's images: the offer, and what an image costs.
            tooled: Whether the round may offer tools.
            report: Filled with the earlier turns there were, those replayed and those of them thinned (sent without
                their tool rounds), and whether the summary was cut; ``None`` for none.

        Returns:
            The messages (:func:`~ghostwriter.agent.context.fit`), the summary in the system message and their refs
            still refs; and the tools.
        """
        offer = self.offer(sight)
        tools = offer.tools if tooled else []
        fitted = fit(
            offer.system,
            tools,
            self.past,
            current,
            budget=self.budget,
            images=sight.budget,
            view=sight.showing,
            report=report,
            summary=self.summary,
        )
        return fitted, tools


def _preview(output: OutputFile) -> dict[str, Any] | None:
    """Return a table preview as the store keeps it.

    Args:
        output: The file.

    Returns:
        The preview's columns, rows, row count and truncation; ``None`` without one.
    """
    preview = output.preview
    if preview is None:
        return None
    return {
        "columns": list(preview.columns),
        "rows": [list(row) for row in preview.rows],
        "row_count": preview.row_count,
        "truncated": preview.truncated,
    }


def _refuses_images(exc: Exception) -> bool:
    """Tell whether a round's failure may be the router refusing its images.

    Args:
        exc: What the round raised.

    Returns:
        Whether the router answered with a status of :data:`REFUSED_IMAGE_STATUSES`.
    """
    return isinstance(exc, openai.APIStatusError) and exc.status_code in REFUSED_IMAGE_STATUSES


def _refuses_choice(exc: Exception) -> bool:
    """Tell whether a round's failure may be the router refusing a required tool call.

    Args:
        exc: What the round raised.

    Returns:
        Whether the router answered with a status of :data:`REFUSED_CHOICE_STATUSES`.
    """
    return isinstance(exc, openai.APIStatusError) and exc.status_code in REFUSED_CHOICE_STATUSES


def _refuses_context(exc: Exception) -> bool:
    """Tell whether a round's failure is the router refusing its prompt as longer than the model's context.

    Args:
        exc: What the round raised.

    Returns:
        Whether the router answered with a status of :data:`REFUSED_CONTEXT_STATUSES` and one of
        :data:`CONTEXT_REFUSALS` is in its message or body, in any case.
    """
    if not isinstance(exc, openai.APIStatusError) or exc.status_code not in REFUSED_CONTEXT_STATUSES:
        return False
    told = f"{exc.message} {exc.body}".lower()
    return any(pattern in told for pattern in CONTEXT_REFUSALS)


def _at_cap(done: RoundDone, cap: int) -> bool:
    """Tell whether a round ended at its token cap.

    vLLM ends a round in which a call's name streamed with ``tool_calls``, at the cap too: the usage tells.
    Without a usage count, only the finish reason does.

    Args:
        done: How the round ended.
        cap: Its ``max_tokens``.

    Returns:
        Whether its finish reason is ``length``, or its output tokens reached ``cap``.
    """
    return done.finish_reason == "length" or (done.output_tokens is not None and done.output_tokens >= cap)


def _untooled(round_no: int, max_rounds: int, withdrawn: bool, left: float) -> str | None:
    """Tell why a round is offered no tools, if it is not.

    Args:
        round_no: The round.
        max_rounds: The rounds that may offer tools (``GHOSTWRITER_MAX_TOOL_ROUNDS``).
        withdrawn: Whether the tools were withdrawn for the rest of the message.
        left: The seconds left of the message's wall.

    Returns:
        ``round limit``, ``withdrawn`` or ``wall``; ``None`` for a round that offers tools.
    """
    if round_no > max_rounds:
        return "round limit"
    if withdrawn:
        return "withdrawn"
    if left < TOOL_CUTOFF_S:
        return "wall"
    return None


def _ended_empty(done: RoundDone, tools: Sequence[Mapping[str, Any]], cap: int) -> bool:
    """Tell whether the round that ends a turn leaves it without a result the user can see.

    That is a round that asked for calls it was not offered, so none ran, or one without text; a round without
    text or calls that ended at its cap is not, as ``answer_cut`` tells it.

    Args:
        done: How the last round ended, not stopped.
        tools: The tools it offered.
        cap: Its ``max_tokens``.

    Returns:
        Whether the turn ends without a result.
    """
    if done.calls and not tools:
        return True
    return not done.text.strip() and not (not done.calls and _at_cap(done, cap))


def _unique(call: ToolCall, used: set[str], round_no: int) -> ToolCall:
    """Return a call under an id no earlier call of the turn has.

    A model may name calls of two rounds alike (``call_0`` each time), and a tool's images are kept
    by their call's id. A reused id gets the round after it, or a minted id when that one is taken
    too or too long. An id the record cannot hold is left as it is, for :meth:`AgentLoop._prepare`
    to refuse.

    Args:
        call: The call.
        used: The ids of the turn's calls so far.
        round_no: Its round.

    Returns:
        The call, its id unique in the turn.
    """
    if not CALL_ID.fullmatch(call.id) or call.id not in used:
        return call
    again = f"{call.id}-{round_no}"
    if again in used or not CALL_ID.fullmatch(again):
        again = f"call_{uuid4().hex}"
    return dataclasses.replace(call, id=again)


def _keep_unseen(current: list[dict[str, Any]], fitted: Sequence[Mapping[str, Any]], bank: ImageBank) -> None:
    """Keep as never shown, in place, the newest tool images a round had no room for.

    :func:`~ghostwriter.agent.context.fit` puts an :data:`~ghostwriter.agent.images.UNSEEN` note in the
    place of those it leaves out of the request, and of no other tool images. In ``current`` they are
    refs still, which a later round, for which they are older images, would retire as "not shown
    again". So each becomes its note in ``current`` and leaves the bank.

    A picture of the question that ``fit`` leaves out (:data:`~ghostwriter.agent.images.NO_ROOM`) stays a
    ref: only tool images ever retire, so no later round calls it shown before, and one with room sends it.

    Args:
        current: The current turn's messages.
        fitted: The messages the round sends, as ``fit`` returned them.
        bank: The bytes of the message's images.
    """
    newest = newest_tool_images(current)
    if newest is None:
        return
    went = {ref["key"] for ref in refs(fitted)}
    content = parts_of(newest)
    for index, part in enumerate(content):
        if is_ref(part) and part["key"] not in went:
            content[index] = note(part, UNSEEN)
            bank.pop(part["key"], None)


def _drop_images(current: list[dict[str, Any]], sight: _Sight) -> None:
    """Go without images for the rest of the turn, the model having refused them.

    Every image of the current turn becomes its :data:`~ghostwriter.agent.images.LEFT_OUT` note in place,
    the notes earlier rounds wrote (a retired tool image) no longer name ``view_file``, which the rest of
    the turn does not offer, and the bank is emptied. The question's own text is left as the user wrote it.

    Args:
        current: The current turn's messages.
        sight: The turn's images.
    """
    sight.dropped = True
    unseen = without_images(current)
    current[:] = [*unseen[:1], *forget_view_file(unseen[1:])]
    sight.bank.clear()


class AgentLoop:
    """Answer messages with the model and workbench's tools."""

    def __init__(
        self,
        *,
        model: ModelClient,
        workbench: WorkbenchClient | None,
        store: ChatStore,
        settings: Settings,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = utcnow,
        vision: Vision | None = None,
        media: NextextHealth | None = None,
    ) -> None:
        """Hold the loop's neighbours.

        Args:
            model: The chat model.
            workbench: workbench; ``None`` when it is not configured.
            store: The chats.
            settings: The tool call timeout, the file period and what images cost.
            clock: The monotonic clock the wall is read from.
            now: The time of day, for the system prompt's date.
            vision: Whether the model sees, read at the start of each message; ``None`` sends no image.
            media: Whether Nextext is up (its ``healthy``), which with the version of the discovery the turn holds
                says whether clips are offered, read at the start of each message; ``None`` while Nextext is off.
        """
        self._model = model
        self._workbench = workbench
        self._store = store
        self._settings = settings
        self._clock = clock
        self._now = now
        self._vision = vision
        self._media = media
        # Whether a fold plan has missed its target yet: the process logs that once.
        self._warned = False
        # Whether a summary pass has ended empty yet, neither stopped nor failed: the process logs that once too.
        self._warned_empty = False

    def run(self, turn: Turn, audit: TurnAudit, *, outcome: TurnOutcome | None = None) -> Iterator[TurnEvent]:
        """Answer a message, or go on with its answer for a continued turn.

        The answer's text, its notices and the estimate of the next prompt are stored when the run ends, however
        it ends; a continuation that never began, which read nothing of the answer, stores nothing. A store that
        fails is logged and told to the caller through ``outcome``, never raised over the turn.

        Args:
            turn: The message.
            audit: Where disclosures, model rounds and summary passes are recorded.
            outcome: Filled with the estimate, and whether the answer was stored, when the run ends; ``None`` keeps
                them for the store alone.

        Yields:
            TurnEvent: Around a compaction, before anything else, :class:`StatusEvent` ``summarising`` and then
            ``answering``, however its passes ended. Then text, steps and notices as they come, each notice also
            kept in the answer's progress; ``answer_cut`` after the last round's text when it ended at its cap; then
            the answer's cards, ``document_partial`` and ``document_unread``; an :class:`ErrorEvent` last when the
            answer ended early. A continuation never compacts: it yields its text, then ``answer_cut`` unless its
            round wrote text and ended cleanly below the cap.

        Raises:
            AuditWriteError: When a record could not be written; raised after the answer is stored.
        """
        message = _Progress(started=self._clock())
        answer = self._continue if turn.continued else self._answer
        try:
            try:
                yield from answer(turn, audit, message)
            except AuditWriteError:
                raise
            except Exception as exc:
                logger.error("An answer broke off: {}", type(exc).__name__)
                yield ErrorEvent("internal", INTERNAL_ERROR)
        finally:
            estimate = _estimated(message)
            if outcome is not None:
                outcome.context_estimate = estimate
            # A continuation's messages exist once it has read the answer; before, storing would empty the answer.
            if not turn.continued or message.next_prompt is not None:
                stored = self._store_answer(turn, message, estimate)
                if outcome is not None:
                    outcome.stored = stored

    def _store_answer(self, turn: Turn, message: _Progress, context_estimate: int | None) -> bool:
        """Store the answer's text, its notices and its estimate; a failure is logged, never raised over the turn.

        Args:
            turn: The message.
            message: The answer: its base and everything shown, and every notice told, stored without its name.
            context_estimate: The estimated tokens of the next prompt, or ``None``.

        Returns:
            Whether it was stored.
        """
        try:
            self._store.finish_assistant_message(
                turn.assistant_message_id,
                message.text,
                notices=[notice.stored() for notice in message.notices],
                context_estimate=context_estimate,
            )
        except Exception as exc:
            logger.error("An answer could not be stored: {}", type(exc).__name__)
            return False
        return True

    def _left(self, message: _Progress) -> float:
        """Return the seconds left of the message's wall.

        Args:
            message: The answer so far.

        Returns:
            The seconds; negative once the wall is past.
        """
        return self._settings.message_wall_s - (self._clock() - message.started)

    def _answer(self, turn: Turn, audit: TurnAudit, message: _Progress) -> Iterator[TurnEvent]:
        """Set the turn up, fold old turns into the summary when needed, run the rounds, then give and tell the files.

        The chat's summary and the turns after its anchor are read first. Before the rounds, a compaction
        (:meth:`_compact`) may fold the oldest of those turns into the summary; the wall (``GHOSTWRITER_MESSAGE_WALL``)
        starts again after it, so ``TOOL_CUTOFF_S`` counts from there. A stop during the compaction runs no round,
        and is a stop, never the model error. A reasoning message whose question leaves no room for any earlier turn,
        where a round without thinking would have room, is marked (:attr:`_Progress.no_room`), and says so with its
        trim. With workbench on and no tool offered to the first round,
        ``tools_unavailable`` is told before the rounds, and no file notice after them. Once the rounds have ended,
        however they ended, the answer's cards are stored and told (:meth:`_cards`), and what the rounds raised is
        raised after them. Otherwise (also on a stop or a model error), each ``document_partial`` of the chat's
        attachments, then each ``document_unread`` of the question's, is told; an error that ended the rounds comes
        after them. A turn stopped before it began tells nothing.

        Args:
            turn: The message.
            audit: The turn's audit.
            message: The answer so far.

        Yields:
            TurnEvent: As :meth:`run`.
        """
        if turn.cancel.is_set():
            return
        settings = self._settings
        seen = self._seen(turn)
        question = self._store.user_turn(turn.chat_id, turn.user_message_id, seen=seen.sees)
        summary = self._store.summary(turn.chat_id)
        past, expired = self._store.past_turns(turn.chat_id, before_position=question.position, seen=seen.sees)
        request = self._request(
            turn,
            seen,
            past=past,
            expired=expired,
            budget=prompt_tokens(settings.context_tokens, reasoning=turn.reasoning),
            summary=None if summary is None else summary.content,
        )
        attached = [*question.images, *(image for earlier in past for image in earlier.images)]
        sight = _Sight(
            sees=seen.sees,
            budget=seen.budget,
            known={image.path: (image.width, image.height) for image in attached},
        )
        cap = REASONING_ANSWER_TOKENS if turn.reasoning else MAX_ANSWER_TOKENS
        headers = inference_headers(turn.owner, turn.request_id)
        current: list[dict[str, Any]] = [_asked(question, sight)]

        def next_prompt(text: str) -> int:
            # As the turn stands when the answer ends: the offer of the last round (the blind one after a refusal),
            # the summary and the turns after it as a compaction left them, and the turn's messages as they were
            # left; read then, never now.
            turns = [*request.past, finished_turn(question.text, question.images, current, text)]
            return _estimate(request, sight, turns)

        message.next_prompt = next_prompt
        # Thinking takes the room of every earlier turn where a round without it would have some: told with the trim,
        # as turning reasoning off is then what helps, and no summary and no new chat is.
        message.no_room = (
            turn.reasoning
            and request.room(current[0], sight) <= 0
            and request.room(current[0], sight, budget=prompt_tokens(settings.context_tokens, reasoning=False)) > 0
        )
        yield from self._compact(turn, audit, sight, request, current[0], headers=headers)
        # The wall bounds the tools alone: the time a summary took is not theirs.
        message.started = self._clock()
        # workbench on, yet the first round offers no tool: the user is told first, and the file notices are not
        # told, as the cause of every file left unread is.
        unreachable = self._workbench is not None and not request.offer(sight).tools
        if unreachable:
            yield message.told(NoticeEvent("tools_unavailable"))
        # The rounds' error, if one ended them, is held back: the file notices come first, and the error is last.
        error: ErrorEvent | None = None
        # A file of the question the model reads only through a tool makes its first round call one (on vllm).
        opens = bool(to_open(question.files, sees=sight.sees))
        rounds = self._rounds(turn, audit, message, sight, request, current, cap=cap, headers=headers, opens=opens)
        # However the rounds end, the files they left are given: a record that could not be written, or a round
        # that broke, loses no file a call already wrote.
        failure: Exception | None = None
        try:
            with closing(rounds):
                for event in rounds:
                    if isinstance(event, ErrorEvent):
                        error = event
                    else:
                        yield event
        except Exception as exc:
            failure = exc
        for card in self._cards(turn, message):
            yield ResultEvent(card)
        if failure is not None:
            raise failure
        reading = message.reading
        told = (
            []
            if unreachable
            else [
                *reading.partial(self._store.chat_files(turn.chat_id)),
                *reading.unread(question.files, sees=sight.sees),
            ]
        )
        for notice in told:
            yield message.told(notice)
        if error is not None:
            yield error

    def _cards(self, turn: Turn, message: _Progress) -> list[ResultOut]:
        """Store the answer's cards, once its rounds have ended: its results, never the versions before them.

        Until then no file of the answer has a card or can be downloaded (a download finds a file by its card).

        Args:
            turn: The message.
            message: The answer, with the files its calls wrote.

        Returns:
            The cards, all stored before the first is told.
        """
        # ponytail: a card is dated when the answer ends, up to the message's wall after its file was written, so
        # it reads expired that much late; pass the call's time to add_result if the file period ever nears the wall.
        return [
            self._store.add_result(
                turn.assistant_message_id,
                kind=result_kind(output),
                file_id=output.id,
                path=output.path,
                name=output.name,
                mime=output.mime,
                size=output.size,
                preview=_preview(output),
            )
            for output in final_outputs(message.writes, "".join(message.shown[message.written :]))
        ]

    def _continue(self, turn: Turn, audit: TurnAudit, message: _Progress) -> Iterator[TurnEvent]:
        """Set a continuation up and run its one round; an error that ended it comes last.

        The answer so far is the base its new text is appended to, and its stored notices, read back
        (:meth:`~ghostwriter.agent.notices.NoticeEvent.from_stored`), are its notices, ``answer_cut`` among them
        until the round wrote text and ended cleanly. The turns are read as the answer being continued read them: the chat's
        summary, and the turns after its anchor, with sight while the message's turn would see (a picture's line then
        does not say it was not shown). A continuation never folds turns into the summary. The round goes as
        for a turn that does not see: the blind offer, no tool, no image sent again. The next prompt is estimated
        as :meth:`_answer` estimates it, for the next message as it will be offered: with the offer that sees and
        what images cost while the message's turn would see, the answer as it then reads. A continuation stopped
        before it began reads nothing.

        Args:
            turn: The continued turn.
            audit: The turn's audit.
            message: The answer so far.

        Yields:
            TurnEvent: As :meth:`run`.
        """
        if turn.cancel.is_set():
            return
        settings = self._settings
        seen = self._seen(turn)
        # The turns are read as the answer being continued read them, and as the next message will: a picture's line
        # says whether the turn sees. Only the round goes blind: it sends no image and offers no tool.
        turns, files_expired = self._store.answered_turns(turn.chat_id, turn.assistant_message_id, seen=seen.sees)
        earlier, this = turns[:-1], turns[-1]
        message.base = this.answer
        stored = self._store.answer_notices(turn.assistant_message_id)
        message.notices = [event for value in stored if (event := NoticeEvent.from_stored(value)) is not None]
        summary = self._store.summary(turn.chat_id)
        request = self._request(
            turn,
            seen,
            past=earlier,
            expired=files_expired,
            budget=prompt_tokens(settings.context_tokens, reasoning=False),
            summary=None if summary is None else summary.content,
        )
        sight = _Sight(sees=False, budget=None, known={})
        upcoming = _Sight(sees=seen.sees, budget=seen.budget, known={})
        current = continuation(this, instruct=settings.inference_provider != "vllm")
        headers = inference_headers(turn.owner, turn.request_id)

        def next_prompt(text: str) -> int:
            return _estimate(request, upcoming, [*earlier, dataclasses.replace(this, answer=text)])

        message.next_prompt = next_prompt
        error: ErrorEvent | None = None
        with closing(self._go_on(turn, audit, message, sight, request, current, headers=headers)) as events:
            for event in events:
                if isinstance(event, ErrorEvent):
                    error = event
                else:
                    yield event
        if error is not None:
            yield error

    def _go_on(
        self,
        turn: Turn,
        audit: TurnAudit,
        message: _Progress,
        sight: _Sight,
        request: _Request,
        current: list[dict[str, Any]],
        *,
        headers: Mapping[str, str],
    ) -> Generator[TurnEvent]:
        """Run a continuation's round, offering no tool, then compute ``answer_cut`` again.

        ``answer_cut`` goes from the answer's notices once the round wrote text and ended cleanly below
        ``MAX_ANSWER_TOKENS``. A round without text, a failed round, a stop (also one before the round, which then
        does not start) or a round at its cap leaves the answer as incomplete as it was: the notice stays where it
        was, and the user is told it again.

        Args:
            turn: The continued turn.
            audit: The turn's audit.
            message: The answer so far, its stored notices among its notices.
            sight: The turn's images: none.
            request: What the round's request is fitted from.
            current: The continuation's turn (:func:`~ghostwriter.agent.context.continuation`).
            headers: The inference headers.

        Yields:
            TurnEvent: The round's text, an :class:`ErrorEvent` if it failed, then ``answer_cut`` unless it wrote
            text and ended cleanly.
        """
        done: RoundDone | None = None
        if not turn.cancel.is_set():
            done, _ = yield from self._round(
                turn, audit, message, sight, request, current, tooled=False, round_no=1, headers=headers
            )
        if done is not None and done.text.strip() and not done.stopped and not _at_cap(done, MAX_ANSWER_TOKENS):
            message.notices = [event for event in message.notices if event.code != "answer_cut"]
            return
        cut = NoticeEvent("answer_cut")
        if any(event.code == "answer_cut" for event in message.notices):
            yield cut
        else:
            yield message.told(cut)

    def _compact(
        self,
        turn: Turn,
        audit: TurnAudit,
        sight: _Sight,
        request: _Request,
        question: dict[str, Any],
        *,
        headers: Mapping[str, str],
    ) -> Generator[TurnEvent]:
        """Fold the oldest earlier turns into the chat's summary when the first round would leave turns out.

        A question that leaves no room beside the system prompt and the tools folds nothing: no summary could make
        room for it. Otherwise a dry fit of the question alone, with the first round's offer and sight, tells whether
        earlier turns would be left out. Only then, with summaries on, are the turns
        :func:`~ghostwriter.agent.summary.fold_plan` names
        folded: in passes of :func:`~ghostwriter.agent.summary.pass_batches`, at most ``MAX_SUMMARY_PASSES``, each
        sized for a round without thinking. Each pass is one call without tools or thinking, in up to
        ``SUMMARY_TOKENS``, with the turn's headers and stop; it is recorded once it ended, and then stored, anchored
        at the last turn it folds, so that the next pass and the rounds read the turns after it. A pass that failed,
        that wrote nothing or that was stopped, or one that could not be stored, stores nothing and ends the passes:
        the message goes on trimmed, or as stopped. A record that cannot be written ends the turn. The first plan in
        the process that cannot meet its target is logged, naming ``GHOSTWRITER_CONTEXT_TOKENS``; so is the first
        pass in the process that ends empty, neither stopped nor failed (a model that thinks however it is asked),
        by its number alone.

        Args:
            turn: The message.
            audit: The turn's audit.
            sight: The turn's images.
            request: What the rounds are fitted from; its turns and summary follow each stored pass.
            question: The question's message.
            headers: The inference headers.

        Yields:
            TurnEvent: ``summarising`` before the first pass, and ``answering`` once the passes have ended, however
            they ended; nothing without a compaction.

        Raises:
            AuditWriteError: When a pass's record could not be written; nothing of that pass is stored.
        """
        if not self._settings.summary:
            return
        room = request.room(question, sight)
        # A question that leaves no room for any turn gains nothing from a summary; nor is the dry fit made, which
        # would log the question over the budget before the first round does.
        if room <= 0:
            return
        report = FitReport()
        request.fitted([question], sight, tooled=True, report=report)
        if not report.trimmed:
            return
        plan = fold_plan(room=room, budget=request.budget, past=request.past, images=sight.budget)
        if plan.count == 0:
            return
        if not plan.met and not self._warned:
            self._warned = True
            logger.warning(
                "A summary cannot bring the chat to its target; GHOSTWRITER_CONTEXT_TOKENS may be too small for the "
                "tools and the summary."
            )
        plain = prompt_tokens(self._settings.context_tokens, reasoning=False)
        batches = pass_batches(request.past[: plan.count], budget=plain)[:MAX_SUMMARY_PASSES]
        limit = pass_room(plain) * CHARS_PER_TOKEN
        stored = self._store.summary(turn.chat_id)
        covered = 0 if stored is None else stored.turns
        yield StatusEvent("summarising")
        try:
            for pass_no, batch in enumerate(batches, start=1):
                if turn.cancel.is_set():
                    break
                done = self._summary_pass(turn, audit, request, batch, pass_no=pass_no, limit=limit, headers=headers)
                text = None if done is None else summary_text(done)
                if text is None:
                    # Ended empty, neither stopped nor failed: a model that thinks however it is asked would cost a
                    # silent call per message, so the first such pass in the process says so, by its number alone.
                    if done is not None and not done.stopped and not self._warned_empty:
                        self._warned_empty = True
                        logger.warning(
                            "Summary pass {} wrote nothing; the message goes on trimmed. A model that thinks however "
                            "it is asked writes no summary; later empty passes are not logged.",
                            pass_no,
                        )
                    break
                try:
                    self._store.set_summary(
                        turn.chat_id, through=batch[-1].end_id, content=text, turns=covered + len(batch)
                    )
                except Exception as exc:
                    logger.error("Summary pass {} could not be stored: {}", pass_no, type(exc).__name__)
                    break
                covered += len(batch)
                request.past = request.past[len(batch) :]
                request.summary = text
        finally:
            yield StatusEvent("answering")

    def _summary_pass(
        self,
        turn: Turn,
        audit: TurnAudit,
        request: _Request,
        batch: Sequence[PastTurn],
        *,
        pass_no: int,
        limit: int,
        headers: Mapping[str, str],
    ) -> RoundDone | None:
        """Run one summary pass's call over the summary so far and its turns, and record it.

        Nothing of the pass's text is shown or logged.

        Args:
            turn: The message: its stop.
            audit: The turn's audit.
            request: Its summary so far.
            batch: The turns the pass folds, oldest first.
            pass_no: The pass, from 1.
            limit: The most characters of a turn's record (:func:`~ghostwriter.agent.summary.summary_messages`).
            headers: The inference headers.

        Returns:
            How the call ended, recorded as ``ok``; ``None`` when it failed, which is logged by its type and recorded
            as ``error``.

        Raises:
            AuditWriteError: When the record could not be written.
        """
        messages = summary_messages(request.summary, batch, limit=limit)
        done: RoundDone | None = None
        try:
            for event in stream_round(
                self._model,
                messages,
                tools=[],
                headers=headers,
                cancel=turn.cancel,
                reasoning=False,
                max_tokens=SUMMARY_TOKENS,
            ):
                if isinstance(event, RoundDone):
                    done = event
        except AuditWriteError:
            raise
        except Exception as exc:
            logger.warning("Summary pass {} failed: {}", pass_no, type(exc).__name__)
            audit.summarised(pass_no=pass_no, turns=len(batch), done=None, outcome="error")
            return None
        if done is None:
            raise RuntimeError("a summary pass ended without its last event")
        audit.summarised(pass_no=pass_no, turns=len(batch), done=done, outcome="ok")
        return done

    def _rounds(
        self,
        turn: Turn,
        audit: TurnAudit,
        message: _Progress,
        sight: _Sight,
        request: _Request,
        current: list[dict[str, Any]],
        *,
        cap: int,
        headers: Mapping[str, str],
        opens: bool = False,
    ) -> Generator[TurnEvent]:
        """Run the rounds, and the calls between them, until the turn ends.

        Each call is recorded in the answer's reading (:class:`~ghostwriter.agent.notices.Reading`) with what the
        model reads back of it. With ``opens``, the first round must call a tool (:meth:`_round`).

        Args:
            turn: The message.
            audit: The turn's audit.
            message: The answer so far.
            sight: The turn's images.
            request: What each round's request is fitted from.
            current: The current turn's messages, which the rounds extend.
            cap: The ``max_tokens`` of a round, which tells an answer cut.
            headers: The inference headers.
            opens: Whether the question attached a file the model reads only through a tool
                (:func:`~ghostwriter.agent.notices.to_open`).

        Yields:
            TurnEvent: As :meth:`run`, the notices about files left out; an :class:`ErrorEvent` ends them.
        """
        workbench = self._workbench
        used: set[str] = set()
        round_no = 0
        while not turn.cancel.is_set():
            round_no += 1
            untooled = _untooled(round_no, self._settings.max_tool_rounds, message.withdrawn, self._left(message))
            tooled = untooled is None
            if untooled is not None:
                logger.info("Round {} is offered no tools: {}", round_no, untooled)
            done, tools = yield from self._round(
                turn,
                audit,
                message,
                sight,
                request,
                current,
                tooled=tooled,
                round_no=round_no,
                headers=headers,
                required=opens and round_no == 1,
            )
            # The last round, one without calls, ending at the cap left the answer cut short.
            if done is not None and not done.stopped and not done.calls and _at_cap(done, cap):
                yield message.told(NoticeEvent("answer_cut"))
            if done is None or done.stopped or not done.calls or not tools or workbench is None:
                if done is not None and not done.stopped and _ended_empty(done, tools, cap):
                    logger.warning(
                        "Round {} ended the answer without a result: {} characters, {} calls not run",
                        round_no,
                        len(done.text),
                        len(done.calls),
                    )
                    yield ErrorEvent("model", MODEL_ERROR)
                return
            names = request.offer(sight).names
            at_cap = _at_cap(done, cap)
            calls: list[dict[str, Any]] = []
            answers: list[dict[str, Any]] = []
            shown: list[tuple[str, str, tuple[ToolImage, ...]]] = []
            for index, asked in enumerate(done.calls):
                if turn.cancel.is_set():
                    return
                call = _unique(asked, used, round_no)
                cut = at_cap and index == len(done.calls) - 1
                outcome = yield from self._call(
                    turn, audit, message, workbench, call, index, round_no, names, cut, sight
                )
                call_id = call.id if CALL_ID.fullmatch(call.id) else f"call_{uuid4().hex}"
                used.add(call_id)
                calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": echoed_arguments(call.arguments)},
                    }
                )
                content = tool_message(outcome, images_seen=sight.showing)
                message.reading.call(call.name, parse_arguments(call.arguments), outcome, content)
                answers.append({"role": "tool", "tool_call_id": call_id, "content": content})
                if isinstance(outcome, ToolResult) and outcome.images:
                    shown.append((call.name, call_id, outcome.images))
            current.append({"role": "assistant", "content": done.text, "tool_calls": calls})
            current.extend(answers)
            self._tool_images(current, sight, shown)

    def _seen(self, turn: Turn) -> _Seen:
        """Read whether a message's turn sees, once as it begins.

        Args:
            turn: The message.

        Returns:
            Whether the model sees, workbench's listing for a call that takes images (asked only then), whether
            a turn sees, and what an image costs while it does.
        """
        settings = self._settings
        workbench = self._workbench
        model_sees = self._vision is not None and self._vision.model_sees
        full = workbench.discover(call=turn.call, images=True) if workbench is not None and model_sees else None
        sees = full is not None and any(tool.name == VIEW_TOOL for tool in full.tools)
        budget = ImageBudget(settings.image_tokens, settings.max_images) if sees else None
        return _Seen(model_sees=model_sees, full=full, sees=sees, budget=budget)

    def _request(
        self,
        turn: Turn,
        seen: _Seen,
        *,
        past: Sequence[PastTurn],
        expired: bool,
        budget: int,
        summary: str | None,
    ) -> _Request:
        """Return what a message's rounds are fitted from: its offers, with sight and without, and its earlier turns.

        Args:
            turn: The message.
            seen: Whether its turn sees, and the listing for images.
            past: The earlier turns after the summary's anchor, oldest first.
            expired: Whether files or tool results of earlier messages have expired.
            budget: The tokens a round's prompt may take.
            summary: The chat's summary; ``None`` for none.

        Returns:
            The request: the offer that sees while the turn does, and the blind one, made when first needed.
        """
        workbench = self._workbench
        today = self._now().date()
        full = seen.full

        def blind() -> _Offer:
            # A workbench that failed the discovery for images offers no tool this turn, as any failed one.
            failed = seen.model_sees and full is None
            plain = workbench.discover(call=turn.call, images=False) if workbench is not None and not failed else None
            return self._offer(plain, seeing=False, chat_id=turn.chat_id, expired=expired, today=today)

        # Clips are offered as NextextHealth.offered says (Nextext healthy, workbench 0.9.0 or later), but from the
        # discovery this turn already holds: no second listing is read on the turn thread.
        clips = (
            seen.sees
            and full is not None
            and self._media is not None
            and self._media.healthy
            and serves_media(full.server_version)
        )
        seeing = (
            self._offer(full, seeing=True, chat_id=turn.chat_id, expired=expired, today=today, media=clips)
            if seen.sees
            else None
        )
        return _Request(seeing=seeing, blind=blind, past=past, budget=budget, summary=summary)

    def _offer(
        self,
        discovery: Discovery | None,
        *,
        seeing: bool,
        chat_id: str,
        expired: bool,
        today: date,
        media: bool = False,
    ) -> _Offer:
        """Return what a round offers, with sight or without it.

        Args:
            discovery: The listing discovery found: for images while ``seeing``, else for a call without
                images; ``None`` offers no tool.
            seeing: Whether images go to the model: only then is ``view_file`` offered and the system
                prompt says how to look.
            chat_id: The chat, whose folder the prompt names while a tool is offered.
            expired: Whether files or tool results of earlier messages have expired.
            today: The date the message is answered on.
            media: Whether clips are offered at this turn; the system prompt says how to read and look at one
                only while ``seeing`` and ``view_file`` is offered.

        Returns:
            The system prompt, and the tools with their names. With workbench on and no ``discovery``, the prompt
            says the tools are not reachable now (:data:`~ghostwriter.agent.prompt.UNREACHABLE`).
        """
        key = self._settings.workbench_api_key
        folder = chat_folder(key, chat_id) if discovery is not None and key else None
        discovered = discovery.tools if discovery is not None else ()
        found = [tool for tool in discovered if seeing or tool.name != VIEW_TOOL]
        names = [tool.name for tool in found]
        system = system_prompt(
            today=today,
            folder=folder,
            file_days=self._settings.file_days,
            expired=expired,
            presentations="write_presentation" in names,
            search="search_files" in names,
            vision=seeing and VIEW_TOOL in names,
            media=media,
            unreachable=self._workbench is not None and discovery is None,
        )
        return _Offer(system, function_tools(found), names)

    def _round(
        self,
        turn: Turn,
        audit: TurnAudit,
        message: _Progress,
        sight: _Sight,
        request: _Request,
        current: list[dict[str, Any]],
        *,
        tooled: bool,
        round_no: int,
        headers: Mapping[str, str],
        required: bool = False,
    ) -> Generator[TurnEvent, None, tuple[RoundDone | None, list[dict[str, Any]]]]:
        """Fit one round, stream it with its images and record it; a round refused with images goes once more.

        Every round, a continuation's too, is fitted with a :class:`~ghostwriter.agent.context.FitReport`, and so
        is its try without images, which fills the report again. ``context_thinned``, then ``context_trimmed``, is
        told with the first event of the try the router took, before the round's text, when that try's fit sent
        earlier turns without their tool rounds, or left earlier turns out or cut the summary: what is told is the
        request sent and taken, never one refused. Each is told once per answer, by the first round it holds for: a
        later round whose tool results take the room of earlier turns tells it then, and a continuation tells what
        the answer's stored notices do not tell already. ``reasoning_no_room`` follows the trim of a message marked
        so (:attr:`_Progress.no_room`).
        The renditions of the attached pictures the round is the first to send are fetched first, and
        the newest tool images it has no room for are kept as never shown. A failure before any text,
        with a status of :data:`REFUSED_IMAGE_STATUSES` (a refusal for length among them,
        :func:`_refuses_context`), of a round that carried images is recorded as a failed round and told
        with a :class:`NoticeEvent`. The round is then fitted again without sight, as the rest of the turn
        is, and sent without images. A failure of a round without images is the ``context`` error when it
        is a refusal for length, which a second failure of a round sent again is too, and the model error
        otherwise; a failure after text, or after a stop, is never the ``context`` error.

        Args:
            turn: The message.
            audit: The turn's audit.
            message: The answer so far.
            sight: The turn's images.
            request: What the round's request is fitted from.
            current: The current turn's messages.
            tooled: Whether the round may offer tools.
            round_no: The round.
            headers: The inference headers.
            required: Whether the round must call a tool (``tool_choice`` ``required``, asked of vllm only). A
                refusal of :data:`REFUSED_CHOICE_STATUSES` before any text, after a stop not and never one for
                length, sends it once more free (``auto``), recorded as a failed round as an image refusal is.

        Yields:
            TurnEvent: ``images_dropped`` when it goes again without images; ``context_thinned`` and
            ``context_trimmed`` (then ``reasoning_no_room``) before the text of the try the router took, when its
            fit is the answer's first to thin or to leave out earlier turns; the round's text.

        Returns:
            How the round ended, ``None`` when the turn ends with it as it failed; and the tools it offered.
        """
        report: FitReport | None = FitReport()
        fitted, tools = request.fitted(current, sight, tooled=tooled, report=report)
        if sight.showing:
            self._fetch(turn, sight, fitted)
            _keep_unseen(current, fitted, sight.bank)
        while True:
            request_sent = without_images(fitted) if sight.dropped else fitted
            wire, count = materialise(request_sent, sight.bank, view=sight.showing)
            said = False
            done: RoundDone | None = None
            try:
                for event in stream_round(
                    self._model,
                    wire,
                    tools=tools,
                    headers=headers,
                    cancel=turn.cancel,
                    reasoning=turn.reasoning,
                    continuation=turn.continued,
                    require_tool=required,
                ):
                    if report is not None:
                        # The router took this attempt: its fit is the one sent, and its thinning and trim are told,
                        # unless the answer tells them already.
                        if report.thinned and not message.tells("context_thinned"):
                            yield message.told(NoticeEvent("context_thinned"))
                        if report.trimmed and not message.tells("context_trimmed"):
                            yield message.told(NoticeEvent("context_trimmed"))
                            if message.no_room:
                                yield message.told(NoticeEvent("reasoning_no_room"))
                        report = None
                    if isinstance(event, TextDelta):
                        if not said and message.shown:
                            message.shown.append("\n\n")
                            yield TokenEvent("\n\n")
                        said = True
                        message.shown.append(event.text)
                        yield TokenEvent(event.text)
                    else:
                        done = event
            except Exception as exc:
                stopped = turn.cancel.is_set()
                logger.warning(
                    "Model round {} failed{}: {}", round_no, " after a stop" if stopped else "", type(exc).__name__
                )
                audit.model_called(round=round_no, done=None, outcome="error", images=count)
                for_length = not said and not stopped and _refuses_context(exc)
                if count and not said and not stopped and (for_length or _refuses_images(exc)):
                    logger.info("Model round {} goes again without its {} images", round_no, count)
                    _drop_images(current, sight)
                    yield message.told(NoticeEvent("images_dropped"))
                    fitted, tools = request.fitted(current, sight, tooled=tooled, report=report)
                    continue
                if required and not said and not stopped and not for_length and _refuses_choice(exc):
                    logger.info("Model round {} goes again without a required call", round_no)
                    required = False
                    continue
                if for_length:
                    logger.error(
                        "The router refused round {} for its length; GHOSTWRITER_CONTEXT_TOKENS may be above the "
                        "model's context.",
                        round_no,
                    )
                    yield ErrorEvent("context", CONTEXT_ERROR)
                elif not stopped:
                    yield ErrorEvent("model", MODEL_ERROR)
                return None, tools
            if done is None:
                raise RuntimeError("a model round ended without its last event")
            audit.model_called(round=round_no, done=done, outcome="ok", images=count)
            # The prompt as the router counted it and as it was fitted, so that the estimate can be measured.
            logger.info(
                "Model round {} ended at {:.0f} s: {}, {} calls, {} output tokens; prompt {} tokens, estimated {}",
                round_no,
                self._clock() - message.started,
                done.finish_reason,
                len(done.calls),
                done.output_tokens,
                done.input_tokens,
                messages_tokens(request_sent, sight.budget) + (estimate_tokens(tools) if tools else 0),
            )
            return done, tools

    def _fetch(self, turn: Turn, sight: _Sight, fitted: Sequence[Mapping[str, Any]]) -> None:
        """Fetch, in one exchange, the renditions of the attached pictures a round is the first to send.

        Each is asked for once per message: one not found stays out of the bank, and its ref goes as
        the :data:`~ghostwriter.agent.images.NOT_LOADED` note.

        Args:
            turn: The message.
            sight: The turn's images; the renditions found go into its bank.
            fitted: The round's messages.
        """
        wanted = {
            ref["key"]: ref
            for ref in refs(fitted)
            if ref.get("origin") == "attachment" and ref["key"] not in sight.bank and ref["key"] not in sight.tried
        }
        if not wanted:
            return
        sight.tried.update(wanted)
        if self._workbench is None:
            return
        asked = list(wanted.values())
        requests = [
            RenditionRequest(ref["path"], n=ref["n"], strips=ref["strips"], strip=ref["strip"]) for ref in asked
        ]
        for ref, picture in zip(asked, self._workbench.fetch_renditions(requests, call=turn.call), strict=True):
            if picture is not None:
                sight.bank[ref["key"]] = picture

    def _tool_images(
        self, current: list[dict[str, Any]], sight: _Sight, shown: Sequence[tuple[str, str, Sequence[ToolImage]]]
    ) -> None:
        """Put a round's tool images after its tool messages, and retire the turn's oldest past the cap.

        While images go to the model, the images the round's calls showed go into one user message
        (:func:`~ghostwriter.agent.images.tool_image_message`), their bytes into the bank, and then the
        turn's tool images beyond the newest ``GHOSTWRITER_MAX_IMAGES`` are retired. Otherwise nothing
        changes: a tool's images were named in its tool message as not shown.

        Args:
            current: The current turn's messages, its tool messages last.
            sight: The turn's images.
            shown: Per call that showed images, in the round's order: the tool, the call's id and the images.
        """
        if not sight.showing:
            return
        if shown:
            images, bank = tool_image_message(shown)
            current.append(images)
            sight.bank.update(bank)
        retire_tool_images(current, sight.bank, keep=self._settings.max_images)

    def _prepare(
        self, message: _Progress, call: ToolCall, index: int, names: list[str], cut: bool, sight: _Sight
    ) -> dict[str, Any] | Refusal:
        """Prepare a call, or refuse it before it is sent.

        Args:
            message: The answer so far; a call without its timeout left withdraws the tools.
            call: The call.
            index: Its place in the round.
            names: The tools offered.
            cut: Whether the round ended at its cap with this call the last, so its arguments may be half
                written, or not begun when it was cut right after its name.
            sight: The turn's images, which set the arguments Ghostwriter sets.

        Returns:
            The arguments to send, those Ghostwriter sets included, or why the call is not sent.
        """
        if index >= MAX_CALLS_PER_ROUND:
            return Refusal("call_limit", REFUSALS["call_limit"])
        if call.name not in names:
            text = REFUSALS["unknown_tool"].format(name=call.name, names=", ".join(names) or "none")
            return Refusal("unknown_tool", text)
        arguments = parse_arguments(call.arguments)
        if cut and (arguments is None or not call.arguments.strip()):
            return Refusal("cut_arguments", CUT_ARGUMENTS.format(tool=call.name))
        if arguments is None or not CALL_ID.fullmatch(call.id):
            return Refusal("bad_arguments", REFUSALS["bad_arguments"].format(name=call.name))
        if message.withdrawn or self._left(message) < TOOL_CUTOFF_S:
            message.withdrawn = True
            return Refusal("no_time", REFUSALS["no_time"])
        return sight.arguments(call.name, arguments)

    def _call(
        self,
        turn: Turn,
        audit: TurnAudit,
        message: _Progress,
        workbench: WorkbenchClient,
        call: ToolCall,
        index: int,
        round_no: int,
        names: list[str],
        cut: bool,
        sight: _Sight,
    ) -> Generator[TurnEvent, None, ToolResult | ToolFailure | Refusal]:
        """Run one call of a round, or refuse it.

        The call asks workbench for images while they go to the model, and its step keeps the text the model reads.

        Args:
            turn: The message.
            audit: The turn's audit.
            message: The answer so far.
            workbench: workbench.
            call: The call, under its id in the turn.
            index: Its place in the round.
            round_no: The round.
            names: The tools offered.
            cut: Whether the length limit cut this call off, as for :meth:`_prepare`.
            sight: The turn's images.

        Yields:
            TurnEvent: The step's ``running`` and final frames. The files it wrote are kept for the answer's end.

        Returns:
            What the model reads back about it.
        """
        arguments = self._prepare(message, call, index, names, cut, sight)
        if isinstance(arguments, Refusal):
            logger.info(
                "Call {} of round {} not sent: {} ({})",
                index + 1,
                round_no,
                arguments.token,
                call.name if call.name in names else "?",
            )
            return arguments
        step_id = str(uuid4())
        detail = step_detail(call.name, arguments)
        running = StepOut(
            id=step_id,
            tool=call.name,
            status="running",
            detail=detail,
            arguments=call.arguments,
            result=None,
            expired=False,
        )
        yield StepEvent(running)
        # Before anything goes out: the chat may hold files from now on, and its delete asks workbench.
        self._store.mark_files(turn.chat_id)
        attempt = 1
        while True:
            # A call may take what is left of the wall, never more than its own timeout.
            timeout = min(self._settings.workbench_timeout_s, self._left(message))
            audit.disclosed(tool=call.name, round=round_no, call_id=call.id, attempt=attempt)
            outcome = workbench.call_tool(call.name, arguments, call=turn.call, timeout_s=timeout, images=sight.showing)
            busy = isinstance(outcome, ToolFailure) and outcome.token in BUSY_TOKENS
            if not busy or attempt == 2 or self._left(message) - BUSY_RETRY_S < TOOL_CUTOFF_S:
                break
            if turn.cancel.wait(BUSY_RETRY_S) or self._left(message) < TOOL_CUTOFF_S:
                break
            attempt = 2
        step = self._store.add_step(
            turn.assistant_message_id,
            id=step_id,
            position=message.steps,
            round=round_no,
            call_id=call.id,
            tool=call.name,
            arguments=call.arguments,
            result=tool_message(outcome, images_seen=sight.showing),
            status="ok" if isinstance(outcome, ToolResult) else "error",
        )
        message.steps += 1
        if isinstance(outcome, ToolResult) and outcome.outputs:
            message.writes.append((compact(arguments), tuple(outcome.outputs)))
            message.written = len(message.shown)
        yield StepEvent(step)
        return outcome


def _estimate(request: _Request, sight: _Sight, turns: Sequence[PastTurn]) -> int:
    """Estimate the tokens the next message's prompt starts with, for an answer and a continuation alike.

    Args:
        request: The message's offers and the chat's summary, as a compaction left it.
        sight: The images of the turn the estimate is made for: its offer in force (the one that sees while images
            go to the model, else the blind one) and what an image costs while it sees.
        turns: Every turn of the chat after the summary's anchor, the one just answered the last; each is counted in
            its base form.

    Returns:
        The estimate (:func:`~ghostwriter.agent.context.next_prompt_tokens`): the system prompt with the summary,
        the tools, and the turns.
    """
    offer = request.offer(sight)
    return next_prompt_tokens(offer.system, offer.tools, turns, images=sight.budget, summary=request.summary)


def _estimated(message: _Progress) -> int | None:
    """Estimate the tokens of the next prompt from the answer as it ended.

    Args:
        message: The answer.

    Returns:
        The estimate; ``None`` when the turn never began, or when the estimate failed, which is logged by its type.
    """
    if message.next_prompt is None:
        return None
    try:
        return message.next_prompt(message.text)
    except Exception as exc:
        logger.warning("The next prompt could not be estimated: {}", type(exc).__name__)
        return None


def _asked(question: UserTurn, sight: _Sight) -> dict[str, Any]:
    """Return the user's message that opens the turn.

    Args:
        question: The question, as the store reads it.
        sight: The turn's images.

    Returns:
        While the model sees and the question attached pictures, its text part and their refs
        (:func:`~ghostwriter.agent.images.attachment_parts`); otherwise its text.
    """
    if not sight.sees or not question.images:
        return {"role": "user", "content": question.text}
    parts = attachment_parts(question.images, fixed=sight.fixed)
    return {"role": "user", "content": [{"type": "text", "text": question.text}, *parts]}
