"""The messages a round sends: the system prompt and the chat's summary, earlier turns that fit, and the current turn.

The budget is counted as characters of the messages' compact JSON over ``CHARS_PER_TOKEN``,
the tool schemas included. The system message carries the chat's summary, when it has one, after the
system prompt (:func:`with_summary`: in :data:`~ghostwriter.agent.prompt.SUMMARY_BLOCK` while it has the two
sections asked for, else in :data:`~ghostwriter.agent.prompt.SUMMARY_RECORD_BLOCK`), cut at a paragraph to
``SUMMARY_BUDGET_SHARE`` of the round's budget, so that a smaller budget (a reasoning round, a lowered context)
is never crowded out by it, and to the room the system prompt, the tool schemas and the current turn leave, so that
it never takes a request over the budget nor makes the current turn give way; one cut to nothing is left out, and
either cut is a trim in the round's report. It counts as part of that message, its characters as a prompt counts them
(:func:`prompt_chars`, a line break two). The current turn is always sent; while it alone
is over budget, its oldest tool results are cleared, one at a time, and then, still over, its oldest calls'
arguments are cut as a replayed call's are.

An earlier turn is replayed whole (its question, per round an assistant message with its calls and one tool
message per call, then its answer) or bare (its question and its answer, its tool rounds left out); its
answer is always whole. A replayed call's arguments stay a JSON object, which chat templates parse, and are cut
to ``HISTORY_ARGUMENT_CHARS``; its result is cut to ``HISTORY_RESULT_CHARS``. With an image budget and pictures
attached to its question, its forms are, richest first: whole with images, whole with a note per picture, bare
with images, and bare with notes, its base form; otherwise whole, and bare, its base form. A turn without
rounds is the same bare and whole. The earlier turns go in two passes, both newest first:

- pass A takes each turn in its base form while it fits the budget and the image cap, and stops at the first
  that does not, so that the replay is a run of the newest turns;
- pass B raises each turn taken to the richest form whose extra size still fits the budget and the cap; a turn
  that cannot be raised stays as it is, and older turns are still tried.

A chat of text alone replays as it did before thinning: the newest whole turns that fit. A :class:`FitReport`
counts the earlier turns, those replayed and those thinned (taken with tool rounds, sent bare).

With an :class:`~ghostwriter.agent.images.ImageBudget`, an image ref counts as its label's
characters plus :func:`~ghostwriter.agent.images.estimate_image_tokens`, and a request carries
at most ``max_images``. While the current turn is over the budget or the cap, it gives way in
this order:

1. the tool images of its earlier rounds retire, oldest first;
2. past the cap, the question's own pictures give way, last first, so the newest tool images (the
   latest round's, while they end the turn: see :func:`~ghostwriter.agent.images.newest_tool_images`),
   which the model has not seen yet, stay within the cap; after a round without images, every tool
   image is an earlier round's;
3. tool results are cleared, oldest first, except the latest round's (the tool messages after the
   turn's last assistant message with calls);
4. arguments are cut;
5. the question's pictures give way, last first, each with a note that ``view_file`` shows it;
6. the newest tool images give way, oldest first;
7. the latest round's own results are cleared, oldest first.

So the document the model just asked for outlasts the pictures of the question, which it has seen
or can look at, and the images it just asked for outrank text it has already read. Each image
leaves a note in its place, and a picture's strips give way together. A question's picture that
gives way stays a ref in the turn: a later round sends it when there is room, and never says it
was shown before. An earlier turn's pictures go as images in a form that carries them while the budget and the
cap allow, else as a note per image that ``view_file`` shows it; a tool image is never replayed.
In a round that does not offer ``view_file`` (``view=False``), every note keeps what happened and
leaves the tool out (:data:`~ghostwriter.agent.images.WITHOUT_VIEW`).
Without an image budget, the current turn's results are cleared oldest first and then arguments
cut, as before; an earlier turn is replayed as its text, and the current turn must hold no image ref.

At the end of an answer :func:`next_prompt_tokens` estimates what the next message's prompt starts with: the
system prompt with the whole summary, the tool schemas and every turn in its base form, the answer just finished
(:func:`finished_turn`) among them. It is sized by the same code and holds no turn back for a budget or an image
cap; a turn's tool rounds and pictures are never counted, as thinning drops them before any turn is left out.

A continuation (Continue) sends its turn as :func:`continuation` gives it: the turn replayed as an earlier one is,
the answer so far its last message, and for a provider that does not go on in that message, an instruction after it.
"""

import functools
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Final, Literal, TypeGuard

from loguru import logger

from ghostwriter.agent.images import (
    LABEL,
    NO_ROOM,
    NOT_RESENT,
    OVER_CAP,
    RETIRED,
    UNSEEN,
    AttachedImage,
    ImageBudget,
    attachment_parts,
    estimate_image_tokens,
    is_ref,
    newest_tool_images,
    note,
    parts_of,
    ref_places,
    refs,
    rendition_size,
    siblings,
    told,
)
from ghostwriter.agent.limits import (
    CHARS_PER_TOKEN,
    HISTORY_ARGUMENT_CHARS,
    HISTORY_RESULT_CHARS,
    PROMPT_TOKENS,
    SUMMARY_BUDGET_SHARE,
)
from ghostwriter.agent.prompt import CONTINUE, SUMMARY_BLOCK, SUMMARY_RECORD_BLOCK
from ghostwriter.agent.tools import CUT_MARK, compact, cut, echoed_arguments, parse_arguments
from ghostwriter.schemas import AttachmentOut
from ghostwriter.upload import media_kind

#: What a current tool result reads once it was cleared to make room.
CLEARED: Final = "[cleared to make room; call the tool again if you need it]"
#: How an earlier turn is replayed: with its images, with a note per image, or as its text alone.
ReplayMode = Literal["images", "notes", "none"]
#: A form an earlier turn is replayed in: whether it is bare (sent without its tool rounds), and how the pictures of
#: its question go.
_Form = tuple[bool, ReplayMode]
#: The tag of the summary's block, which a summary's text may hold: taken out of the text, so that the block opens and
#: closes only where :data:`~ghostwriter.agent.prompt.SUMMARY_BLOCK` does.
SUMMARY_TAG: Final = "summary"
#: How far back from the end of its room :func:`cut_at_paragraph` still cuts at a blank line, as a share of the room;
#: farther back, the last line break is taken instead, so that a long list is not lost to an early paragraph's end.
PARAGRAPH_REACH: Final = 0.25
#: The most pages or slides without text an attachment's line lists.
LISTED_PAGES: Final = 10
#: What an Office attachment's line calls its format, by the name's suffix: the keys are
#: :data:`~ghostwriter.upload.OFFICE_SUFFIXES`.
OFFICE_FORMATS: Final[Mapping[str, str]] = {
    ".docx": "Word document",
    ".dotx": "Word document",
    ".pptx": "PowerPoint",
    ".potx": "PowerPoint",
    ".odt": "OpenDocument text",
}
#: What an attachment's line calls a data or text file, by the name's suffix: a document with no pages to tell. The
#: keys are among :data:`~ghostwriter.upload.ATTACHMENT_TYPES`, never a PDF or one of the Office suffixes.
DATA_FORMATS: Final[Mapping[str, str]] = {
    ".csv": "CSV table",
    ".xlsx": "Excel workbook",
    ".json": "JSON data",
    ".jsonl": "JSON Lines data",
    ".ndjson": "JSON Lines data",
    ".txt": "text",
    ".md": "Markdown text",
}
#: What a document's line says once it is measured longer than one prompt holds.
LONGER_THAN_A_PROMPT: Final = (
    "longer than one prompt: read it in parts, only those the question needs, and say which parts you read"
)
#: What a picture's line says while the turn does not see, whatever the cause: vision off, a model
#: that takes no images, or a workbench that shows none.
UNSEEN_PICTURE: Final = "not shown to the model"


@dataclass(frozen=True)
class PastCall:
    """A call of an earlier turn whose content has not expired.

    Attributes:
        call_id: The model's id for the call.
        tool: The tool.
        arguments: The arguments as the model wrote them.
        result: What the model read back.
    """

    call_id: str
    tool: str
    arguments: str
    result: str


@dataclass(frozen=True)
class NamedFile:
    """A file of a turn, by its name and its path in the chat's workbench folder.

    Attributes:
        name: The file's name.
        path: Its path.
    """

    name: str
    path: str


@dataclass(frozen=True)
class PastTurn:
    """An earlier question and its answer.

    Attributes:
        user: The question, its attachments named.
        rounds: The calls of each round that called tools, in order; only those not expired.
        answer: The answer's text.
        expired: Whether any of its files or tool contents have expired.
        images: The pictures its question attached that are still ready to be seen.
        end_id: The id of the turn's last message: its answer, or its question when it has none.
        question: The question's own text, without attachment lines.
        attached: The files its question attached.
        made: The files its answer made.
        tools: The tools its steps called, in order of first use, expired steps included.
    """

    user: str
    rounds: tuple[tuple[PastCall, ...], ...]
    answer: str
    expired: bool
    images: tuple[AttachedImage, ...] = ()
    end_id: str = ""
    question: str = ""
    attached: tuple[NamedFile, ...] = ()
    made: tuple[NamedFile, ...] = ()
    tools: tuple[str, ...] = ()


def estimate_tokens(value: str | Sequence[Mapping[str, Any]]) -> int:
    """Estimate the tokens of a text, or of messages as their compact JSON.

    Args:
        value: The text, or the messages.

    Returns:
        Its characters over ``CHARS_PER_TOKEN``, rounded up.
    """
    text = value if isinstance(value, str) else compact(list(value))
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def prompt_chars(text: str) -> int:
    """Return a text's characters as a prompt counts them: in its compact JSON, quotes left out.

    Args:
        text: The text.

    Returns:
        Its length once escaped: a line break, a tab, a quote or a backslash two characters, another control
        character six. They add up over a joined text.
    """
    return len(compact(text)) - 2


def prompt_prefix(text: str, limit: int) -> int:
    """Return how long the longest start of a text is whose characters, as a prompt counts them, are within a limit.

    Args:
        text: The text.
        limit: The most characters, counted by :func:`prompt_chars`.

    Returns:
        The length of that start, in the text's own characters; 0 for a limit below 1.
    """
    low, high = 0, min(len(text), max(0, limit))
    while low < high:
        middle = (low + high + 1) // 2
        if prompt_chars(text[:middle]) <= limit:
            low = middle
        else:
            high = middle - 1
    return low


def cut_at_paragraph(text: str, limit: int) -> str:
    """Cut a text to at most ``limit`` characters as a prompt counts them, where a paragraph ends, marking the cut.

    The characters are counted by :func:`prompt_chars`, as the budget counts them: a line break is two, so that a
    text of many short lines is cut as short as its size in a prompt needs.

    Args:
        text: The text.
        limit: The most characters, as a prompt counts them.

    Returns:
        ``text`` when it is within ``limit``. Else its longest prefix that ends before a blank line (where a
        paragraph ends) in the last :data:`PARAGRAPH_REACH` of the room the mark leaves, else before its last line
        break, else anywhere, followed by a line with :data:`~ghostwriter.agent.tools.CUT_MARK`: the whole at most
        ``limit`` characters. A limit that leaves no room beside the mark cuts the text anywhere, unmarked.
    """
    if prompt_chars(text) <= limit:
        return text
    mark = "\n" + CUT_MARK
    room = limit - prompt_chars(mark)
    if room < 1:
        return text[: prompt_prefix(text, limit)]
    end = prompt_prefix(text, room)
    # A joint that starts by the end of the room: the text before it is within the room too.
    paragraph = text.rfind("\n\n", 1, end + 2)
    if paragraph > 0 and prompt_chars(text[:paragraph]) >= (1 - PARAGRAPH_REACH) * room:
        return text[:paragraph] + mark
    line = text.rfind("\n", 1, end + 1)
    while line > 0 and text[line - 1] == "\n":  # the first of a run of line breaks: the text before ends there
        line -= 1
    if line > 0:
        return text[:line] + mark
    return text[:end] + mark


@functools.cache
def _tags(names: tuple[str, ...]) -> re.Pattern[str]:
    """Return the pattern of the opening and closing tags of some names, in any case, with anything inside after them.

    A name matches as a whole word, followed by anything up to the tag's end but another tag's bracket: white space,
    attributes, trailing text, line breaks too.

    Args:
        names: The tags' names.

    Returns:
        The compiled pattern.
    """
    alternatives = "|".join(re.escape(name) for name in names)
    return re.compile(rf"<\s*/?\s*(?:{alternatives})\b[^<>]*>", re.IGNORECASE)


def strip_tags(text: str, names: Sequence[str]) -> str:
    """Take every opening or closing tag of the given names out of a text, until none is left.

    A tag is taken out in any case, with white space inside it (``< / Summary >``) and with attributes or any text
    after its name (``</summary x="y">``, ``</summary foo>``), and again and again until the text stops changing, as
    taking one out may join the text around it into another (``</sum</summary>mary>``), of the same name or of another.

    Args:
        text: The text.
        names: The tags' names, such as ``("summary",)``.

    Returns:
        The text without those tags.
    """
    pattern = _tags(tuple(names))
    while (stripped := pattern.sub("", text)) != text:
        text = stripped
    return text


def with_summary(system: str, summary: str | None, *, limit: int | None = None, room: int | None = None) -> str:
    """Return the system message's text: the system prompt, then the chat's summary in its block.

    The summary is model text, written from the chat's questions and answers, which may quote anything: every
    ``<summary>`` or ``</summary>`` tag in it, in any case and with white space, attributes or text inside, is taken out
    first, again and again until none is left (:func:`strip_tags`), so that nothing in it closes the block early and
    reads as system text outside it. Its block follows from its shape, judged whole before any cut, so that every stored
    summary is judged the same way: only a summary of the two sections the summariser is asked for
    (:func:`~ghostwriter.agent.summary.summary_sections`) goes in :data:`~ghostwriter.agent.prompt.SUMMARY_BLOCK`,
    whose first section binds as the user's messages do; any other in
    :data:`~ghostwriter.agent.prompt.SUMMARY_RECORD_BLOCK`, a record alone. The text is sent as it is either way, or cut
    at a paragraph (:func:`cut_at_paragraph`) to the smaller of ``limit`` and what ``room`` leaves beside its block.

    Args:
        system: The system prompt.
        summary: The chat's summary; ``None``, empty, white space or delimiters alone for none.
        limit: The most characters of the summary, as a prompt counts them (:func:`prompt_chars`); ``None`` for no
            such limit.
        room: The most characters, as a prompt counts them, the summary may add to the system message: its text, its
            block and the blank line before it; ``None`` for no such bound.

    Returns:
        ``system`` without a summary, or when nothing of it is left once it is cut; else ``system``, a blank line and
        the summary's block holding the summary, its delimiters taken out.
    """
    # The summary module reads this one's turns, so its shape is read here, once both are loaded.
    from ghostwriter.agent.summary import summary_sections

    text = strip_tags("" if summary is None else summary, (SUMMARY_TAG,))
    if not text.strip():
        return system
    block = SUMMARY_BLOCK if summary_sections(text) is not None else SUMMARY_RECORD_BLOCK
    limits = [] if limit is None else [limit]
    if room is not None:
        limits.append(room - prompt_chars("\n\n" + block.format(summary="")))
    if limits:
        text = cut_at_paragraph(text, min(limits))
        if not text.removesuffix("\n" + CUT_MARK).strip():
            return system
    return f"{system}\n\n{block.format(summary=text)}"


def user_content(
    text: str,
    attachments: Sequence[AttachmentOut],
    *,
    path_of: Callable[[AttachmentOut], str],
    facts_of: Callable[[AttachmentOut], str | None] = lambda _: None,
) -> str:
    """Return a user's message as the model reads it: the text, then a line per attachment.

    Args:
        text: The message.
        attachments: The files it sent.
        path_of: Where an attachment is in the chat's folder.
        facts_of: What an attachment is (:func:`attachment_facts`), or ``None`` to say nothing.

    Returns:
        The text and ``[Attached: name (path, size bytes)]``, its facts after the size
        (``[Attached: name (path, size bytes; facts)]``); ``[Attached: name; expired]``, or
        ``[Attached: name; could not be read]`` for one that failed.
    """
    lines = [text] if text else []
    for attachment in attachments:
        if attachment.expired:
            lines.append(f"[Attached: {attachment.name}; expired]")
        elif attachment.status == "failed":
            lines.append(f"[Attached: {attachment.name}; could not be read]")
        else:
            facts = facts_of(attachment)
            told = f"; {facts}" if facts else ""
            lines.append(f"[Attached: {attachment.name} ({path_of(attachment)}, {attachment.size} bytes{told})]")
    return "\n".join(lines)


def attachment_facts(
    kind: str,
    manifest: Mapping[str, Any] | None,
    *,
    seen: bool,
    name: str,
    too_long: bool = False,
    length: tuple[int, str] | None = None,
) -> str | None:
    """Say what an attachment is, from what workbench reported of it.

    Args:
        kind: The attachment's kind: ``document``, ``image`` or ``media``.
        manifest: Its manifest as the chat keeps it, or ``None``.
        seen: Whether the turn sees images.
        name: The attachment's name, whose suffix says an Office file's format, a data or text file's
            (:data:`DATA_FORMATS`) and whether a clip is video or audio.
        too_long: Whether a document is longer than one prompt holds (measured by the store); a picture or a clip is
            never, and this leaves its line as it was.
        length: A document's measured length, its count and unit (a :data:`~ghostwriter.schemas.MeasureUnit`), or
            ``None``; only a data or text file's line tells it, as a PDF and an Office file count their own pages.

    Returns:
        For a picture ``image`` and its first rendition's size, followed by :data:`UNSEEN_PICTURE`
        when not ``seen``; for a PDF its pages, for an Office file (``PowerPoint``, ``Word document`` or
        ``OpenDocument text``) its slides or pages as the manifest's ``unit`` says, and for either those
        without text (:func:`_pages_told`), whether ``seen`` or not; for a clip (``media``) its length,
        frames and transcript (:func:`_clip_told`); for a data or text file its format and then its ``length``
        (``CSV table, 91 lines``), whatever its manifest; else ``None``, which a PDF with a manifest of kind
        ``none`` also gives. A ``document`` that is ``too_long`` adds :data:`LONGER_THAN_A_PROMPT` after its
        facts, or is that phrase alone when it has none.
    """
    data = DATA_FORMATS.get(PurePosixPath(name).suffix.lower()) if kind == "document" else None
    facts = _facts(kind, manifest, seen=seen, name=name) if data is None else _data_told(data, length)
    if too_long and kind == "document":
        return LONGER_THAN_A_PROMPT if facts is None else f"{facts}; {LONGER_THAN_A_PROMPT}"
    return facts


def _facts(kind: str, manifest: Mapping[str, Any] | None, *, seen: bool, name: str) -> str | None:
    """Say what an attachment is, before whether it is too long.

    Args:
        kind: The attachment's kind: ``document``, ``image`` or ``media``.
        manifest: Its manifest as the chat keeps it, or ``None``.
        seen: Whether the turn sees images.
        name: The attachment's name.

    Returns:
        What :func:`attachment_facts` gives of a file that is not too long.
    """
    if kind == "image":
        size = rendition_size(manifest)
        facts = "image" if size is None else f"image {size[0]}\N{MULTIPLICATION SIGN}{size[1]}"
        return facts if seen else f"{facts}; {UNSEEN_PICTURE}"
    if manifest is None:
        return None
    if kind == "media":
        return _clip_told(manifest, name, seen=seen)
    if manifest.get("kind") == "pdf":
        return _pages_told(manifest, "PDF", "page")
    if manifest.get("kind") == "office":
        office = OFFICE_FORMATS.get(PurePosixPath(name).suffix.lower())
        if office is None:
            return None
        return _pages_told(manifest, office, "slide" if manifest.get("unit") == "slide" else "page")
    return None


def _data_told(format_name: str, length: tuple[int, str] | None) -> str:
    """Say what a data or text file is: its format, then its measured length.

    Args:
        format_name: What the line calls the format (:data:`DATA_FORMATS`).
        length: Its count and unit, or ``None``.

    Returns:
        ``CSV table, 91 lines`` or ``Excel workbook, 1 row``; the format alone without a length.
    """
    if length is None:
        return format_name
    total, unit = length
    return f"{format_name}, {total} {unit}" if total == 1 else f"{format_name}, {total} {unit}s"


def _is_length(value: object) -> TypeGuard[int | float]:
    """Tell whether a manifest's value is a clip's length in seconds.

    Args:
        value: The value.

    Returns:
        ``True`` for a finite number of zero or more that is no ``bool``; ``False`` for any other, an integer too
        large for a float included.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _clip_told(manifest: Mapping[str, Any], name: str, *, seen: bool) -> str | None:
    """Say what a video or audio clip holds: its length, its frames and its transcript.

    Args:
        manifest: Its manifest as the chat keeps it.
        name: The clip's name, whose suffix says video or audio.
        seen: Whether the turn sees images, which a video's frames are shown to.

    Returns:
        ``video 02:14, 8 frames; transcript``: ``video`` or ``audio``, then its length as ``mm:ss``
        (``h:mm:ss`` from one hour; whole seconds, cut) when the manifest has one, then for a video its frames
        (``, 1 frame``, ``, no frames``), followed by :data:`UNSEEN_PICTURE` when it has some and the turn is not
        ``seen``, and last ``; transcript`` or ``; no speech``. A figure that is not a number is left out.
        ``None`` for a manifest that is not a clip's.
    """
    if manifest.get("kind") != "media":
        return None
    clip = media_kind(name)
    facts = clip
    duration = manifest.get("duration_s")
    if _is_length(duration):
        seconds = int(duration)
        hours, rest = divmod(seconds, 3600)
        clock = f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60:02d}:{rest % 60:02d}"
        facts = f"{facts} {clock}"
    total = manifest.get("total")
    if clip == "video" and isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        if total == 0:
            facts = f"{facts}, no frames"
        else:
            facts = f"{facts}, {total} frame" if total == 1 else f"{facts}, {total} frames"
            facts = facts if seen else f"{facts} {UNSEEN_PICTURE}"
    return f"{facts}; transcript" if manifest.get("transcript") is True else f"{facts}; no speech"


def _pages_told(manifest: Mapping[str, Any], format_name: str, unit: str) -> str | None:
    """Say how many pages or slides a document has, and which have no text.

    Args:
        manifest: Its manifest as the chat keeps it.
        format_name: What the line calls the format: ``PDF``, ``PowerPoint``.
        unit: The noun for one of them: ``page`` or ``slide``.

    Returns:
        ``PDF, 12 pages`` or ``PowerPoint, 1 slide``, then ``; page 3 has no text`` for one without
        text, ``; pages 3, 7 have no text`` for more, at most :data:`LISTED_PAGES` of them and how many
        more, or ``; no page has text`` when that holds for more than one; ``None`` without a count
        of at least one.
    """
    total = manifest.get("total")
    if not isinstance(total, int) or isinstance(total, bool) or total < 1:
        return None
    facts = f"{format_name}, 1 {unit}" if total == 1 else f"{format_name}, {total} {unit}s"
    listed = manifest.get("pages_without_text")
    blank: list[int] = [page for page in listed if isinstance(page, int)] if isinstance(listed, list) else []
    distinct = {page for page in blank if 1 <= page <= total}
    if total > 1 and len(distinct) == total:
        return f"{facts}; no {unit} has text"
    if len(blank) == 1:
        return f"{facts}; {unit} {blank[0]} has no text"
    if not blank:
        return facts
    numbers = ", ".join(str(page) for page in blank[:LISTED_PAGES])
    more = f", and {len(blank) - LISTED_PAGES} more" if len(blank) > LISTED_PAGES else ""
    return f"{facts}; {unit}s {numbers}{more} have no text"


def _cut_arguments(raw: str, limit: int) -> str:
    """Return a call's arguments as a JSON object of at most ``limit`` characters.

    The longest string values are cut first, each marked; arguments that still do not fit
    become ``{}``.

    Args:
        raw: The arguments as the model wrote them.
        limit: The most characters.

    Returns:
        The arguments.
    """
    echoed = echoed_arguments(raw)
    if len(echoed) <= limit:
        return echoed
    value = dict(parse_arguments(raw) or {})
    for key in sorted((k for k, v in value.items() if isinstance(v, str)), key=lambda k: -len(value[k])):
        over = len(compact(value)) - limit
        if over <= 0:
            break
        text: str = value[key]
        value[key] = text[: max(0, len(text) - over - len(CUT_MARK))] + CUT_MARK
    shortened = compact(value)
    return shortened if len(shortened) <= limit else "{}"


def _with_cut_arguments(call: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of one of the current turn's ``tool_calls``, its arguments cut as a replayed call's are.

    Args:
        call: The entry; never changed.

    Returns:
        The entry, its arguments a JSON object of at most ``HISTORY_ARGUMENT_CHARS``.
    """
    function = call["function"]
    return {
        **call,
        "function": {**function, "arguments": _cut_arguments(function["arguments"], HISTORY_ARGUMENT_CHARS)},
    }


def _question(turn: PastTurn, mode: ReplayMode, images: ImageBudget | None, *, view: bool = True) -> dict[str, Any]:
    """Return an earlier turn's question as it is replayed.

    Args:
        turn: The turn.
        mode: ``images``: the text and its images' refs; ``notes``: the text and a
            :data:`~ghostwriter.agent.images.NOT_RESENT` line per image; ``none``: the text.
        images: What images cost; read in ``images`` mode, for the strips.
        view: Whether the round offers ``view_file``, which a ``notes`` line names.

    Returns:
        The user's message.
    """
    if mode == "images":
        fixed = None if images is None else images.fixed
        parts = attachment_parts(turn.images, fixed=fixed)
        return {"role": "user", "content": [{"type": "text", "text": turn.user}, *parts]}
    if mode == "notes":
        lines = [turn.user, *(told(NOT_RESENT, view=view).format(label=image.name) for image in turn.images)]
        return {"role": "user", "content": "\n".join(line for line in lines if line)}
    return {"role": "user", "content": turn.user}


def _replayed(
    turn: PastTurn,
    *,
    mode: ReplayMode = "none",
    images: ImageBudget | None = None,
    view: bool = True,
    bare: bool = False,
) -> list[dict[str, Any]]:
    """Return an earlier turn as the messages that replay it.

    Args:
        turn: The turn.
        mode: How its question's images are replayed (:func:`_question`).
        images: What images cost.
        view: Whether the round offers ``view_file``.
        bare: Whether its tool rounds are left out.

    Returns:
        Its question, each round's calls and results unless ``bare``, and its answer.
    """
    messages: list[dict[str, Any]] = [_question(turn, mode, images, view=view)]
    for calls in () if bare else turn.rounds:
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call.call_id,
                        "type": "function",
                        "function": {
                            "name": call.tool,
                            "arguments": _cut_arguments(call.arguments, HISTORY_ARGUMENT_CHARS),
                        },
                    }
                    for call in calls
                ],
            }
        )
        messages.extend(
            {"role": "tool", "tool_call_id": call.call_id, "content": cut(call.result, HISTORY_RESULT_CHARS)}
            for call in calls
        )
    messages.append({"role": "assistant", "content": turn.answer})
    return messages


def _base(turn: PastTurn, images: ImageBudget | None) -> _Form:
    """Return the form an earlier turn takes least room in: bare, a note per picture while the round sees.

    Args:
        turn: The turn.
        images: What images cost, or ``None`` when the round sends none.

    Returns:
        Bare with ``notes`` when the round sees and the question attached pictures; else bare, its text alone.
    """
    return (True, "notes") if images is not None and turn.images else (True, "none")


def _richer(turn: PastTurn, images: ImageBudget | None) -> list[_Form]:
    """Return the forms an earlier turn may be raised to from its base form, richest first.

    Args:
        turn: The turn.
        images: What images cost, or ``None`` when the round sends none.

    Returns:
        While the round sees and the question attached pictures: whole with images, whole with notes, bare with
        images; else whole. A turn without rounds is the same bare and whole, so only the first form of each
        replay is kept, and none that replays as the base form does.
    """
    pictured = images is not None and bool(turn.images)
    forms: list[_Form] = [(False, "images"), (False, "notes"), (True, "images")] if pictured else [(False, "none")]
    if turn.rounds:
        return forms
    seen = {_base(turn, images)[1]}
    richer: list[_Form] = []
    for form in forms:
        if form[1] not in seen:
            seen.add(form[1])
            richer.append(form)
    return richer


def continuation(this: PastTurn, *, instruct: bool) -> list[dict[str, Any]]:
    """Return the current turn of a continuation: the turn so far, its answer the last assistant message.

    The turn is replayed as an earlier one is (:func:`_replayed`), its text alone: its calls' arguments and
    results in the history form, and no image.

    Args:
        this: The turn whose answer goes on, as the store replays it.
        instruct: Whether a user message asks the model to go on (:data:`~ghostwriter.agent.prompt.CONTINUE`),
            for a provider that does not go on in the last assistant message itself; vllm does.

    Returns:
        The question, each round's calls and results, then the answer so far; with ``instruct``, the instruction
        after it.
    """
    messages = _replayed(this)
    if instruct:
        messages.append({"role": "user", "content": CONTINUE})
    return messages


def _latest_round(messages: Sequence[Mapping[str, Any]]) -> list[int]:
    """Return where the latest round's results are: the tool messages after the last assistant message with calls.

    Args:
        messages: The messages.

    Returns:
        Their places, in order; none before a round has called a tool.
    """
    asked = [
        place for place, message in enumerate(messages) if message["role"] == "assistant" and message.get("tool_calls")
    ]
    if not asked:
        return []
    return [place for place in range(asked[-1] + 1, len(messages)) if messages[place]["role"] == "tool"]


def _copied(message: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of a message of the current turn that ``fit`` may change.

    Args:
        message: The message; never changed.

    Returns:
        The copy, with its own list of content parts when it has one.
    """
    content = message.get("content")
    return {**message, "content": list(content)} if isinstance(content, list) else dict(message)


class _Size:
    """The tokens of a message list: its compact JSON's characters, and its images' estimates.

    ``[`` and ``]``, each message's JSON, and a comma between two: the sum is the length of
    :func:`compact` of the whole list, without serialising it again. An image ref counts as
    its :data:`~ghostwriter.agent.images.LABEL` text part in the characters, and as
    :func:`~ghostwriter.agent.images.estimate_image_tokens` in :attr:`image_tokens`; :attr:`images`
    counts the refs.
    """

    def __init__(self, messages: Sequence[Mapping[str, Any]], images: ImageBudget | None = None) -> None:
        self.fixed = None if images is None else images.fixed
        self.count = len(messages)
        self.chars = 0
        self.image_tokens = 0
        self.images = 0
        for message in messages:
            chars, image_tokens, count = self.measure(message)
            self.chars += chars
            self.image_tokens += image_tokens
            self.images += count

    def measure(self, message: Mapping[str, Any]) -> tuple[int, int, int]:
        """Measure one message.

        Args:
            message: The message.

        Returns:
            Its characters, with each ref as its label; its images' tokens; its images.
        """
        found = [part for part in parts_of(message) if is_ref(part)]
        if not found:
            return len(compact(message)), 0, 0
        counted = {**message, "content": [note(p, LABEL) if is_ref(p) else p for p in message["content"]]}
        image_tokens = sum(estimate_image_tokens(r["width"], r["height"], fixed=self.fixed) for r in found)
        return len(compact(counted)), image_tokens, len(found)

    def total(self, messages: Sequence[Mapping[str, Any]]) -> tuple[int, int, int]:
        """Measure messages not yet counted.

        Args:
            messages: The messages.

        Returns:
            Their characters, their images' tokens and their images, as :meth:`measure` counts them.
        """
        sizes = [self.measure(message) for message in messages]
        return sum(s[0] for s in sizes), sum(s[1] for s in sizes), sum(s[2] for s in sizes)

    def tokens(self, *, more: int = 0, chars: int = 0, image_tokens: int = 0) -> int:
        count = self.count + more
        text = math.ceil((2 + self.chars + chars + max(0, count - 1)) / CHARS_PER_TOKEN)
        return text + self.image_tokens + image_tokens

    def left(self, budget: int) -> int:
        """Return the characters that may still go into the messages counted, within a budget.

        Args:
            budget: The tokens the messages counted may take.

        Returns:
            The most characters, as a prompt counts them, that one of the messages may grow by while
            :meth:`tokens` stays within ``budget``; below 0 when it is over already.
        """
        return (budget - self.image_tokens) * CHARS_PER_TOKEN - (2 + self.chars + max(0, self.count - 1))

    def fits(self, piece: "_Piece", *, budget: int, cap: int | None, instead: "_Piece | None" = None) -> bool:
        """Tell whether messages fit beside those counted, in place of others counted.

        Args:
            piece: The messages, not counted.
            budget: The tokens the messages counted may take.
            cap: The most images they may carry, or ``None`` for no cap.
            instead: Messages counted that ``piece`` takes the place of, or ``None``.

        Returns:
            Whether the tokens stay within ``budget`` and the images within ``cap``.
        """
        more, chars, image_tokens, count = len(piece.messages), piece.chars, piece.image_tokens, piece.images
        if instead is not None:
            more, chars = more - len(instead.messages), chars - instead.chars
            image_tokens, count = image_tokens - instead.image_tokens, count - instead.images
        tokens = self.tokens(more=more, chars=chars, image_tokens=image_tokens)
        return tokens <= budget and (cap is None or self.images + count <= cap)

    def add(self, piece: "_Piece", *, sign: int = 1) -> None:
        """Count messages in, or out with a ``sign`` of -1.

        Args:
            piece: The messages, measured.
            sign: 1 to count them in, -1 to count them out.
        """
        self.count += sign * len(piece.messages)
        self.chars += sign * piece.chars
        self.image_tokens += sign * piece.image_tokens
        self.images += sign * piece.images

    def replace(self, message: dict[str, Any], index: int, part: dict[str, Any]) -> None:
        """Put a part in place of one of a counted message's parts, keeping the counts in step.

        Args:
            message: The message, one of those counted.
            index: The part's index in its content.
            part: The new part.
        """
        chars, image_tokens, images = self.measure(message)
        message["content"][index] = part
        now = self.measure(message)
        self.chars += now[0] - chars
        self.image_tokens += now[1] - image_tokens
        self.images += now[2] - images


@dataclass(frozen=True)
class _Piece:
    """An earlier turn's messages in one form, and what they measure (:meth:`_Size.measure`).

    Attributes:
        messages: The messages.
        chars: Their characters, each ref as its label.
        image_tokens: Their images' tokens.
        images: Their images.
        form: The form they replay the turn in.
    """

    messages: list[dict[str, Any]]
    chars: int
    image_tokens: int
    images: int
    form: _Form

    @classmethod
    def of(cls, turn: PastTurn, form: _Form, size: _Size, *, images: ImageBudget | None, view: bool) -> "_Piece":
        """Replay an earlier turn in a form and measure it.

        Args:
            turn: The turn.
            form: Whether it is bare, and how its question's pictures go.
            size: What measures the messages.
            images: What images cost.
            view: Whether the round offers ``view_file``.

        Returns:
            Its messages and their measure.
        """
        messages = _replayed(turn, bare=form[0], mode=form[1], images=images, view=view)
        chars, image_tokens, count = size.total(messages)
        return cls(messages, chars, image_tokens, count, form)


def _replay(
    size: _Size, past: Sequence[PastTurn], *, budget: int, images: ImageBudget | None, view: bool
) -> list[tuple[PastTurn, _Piece]]:
    """Take the earlier turns that fit beside the messages counted, each in the richest form there is room for.

    Pass A takes each turn, newest first, in its base form (:func:`_base`) while it fits the budget and the image
    cap, and stops at the first that does not: the replay is a run of the newest turns. Pass B raises each turn
    taken, newest first, to the richest form (:func:`_richer`) whose extra size still fits; one that cannot be
    raised stays as it is, and older turns are still tried.

    Args:
        size: The count of the messages the round holds so far; the turns taken are counted in.
        past: The earlier turns, oldest first.
        budget: The tokens the messages may take, the tool schemas' left out.
        images: What images cost and how many a request carries; ``None`` when the round sends none.
        view: Whether the round offers ``view_file``.

    Returns:
        The turns taken, newest first, each with its messages in the form it is sent in.
    """
    cap = None if images is None else images.max_images
    taken: list[tuple[PastTurn, _Piece]] = []
    for turn in reversed(past):
        piece = _Piece.of(turn, _base(turn, images), size, images=images, view=view)
        if not size.fits(piece, budget=budget, cap=cap):
            break
        size.add(piece)
        taken.append((turn, piece))
    for index, (turn, piece) in enumerate(taken):
        for form in _richer(turn, images):
            raised = _Piece.of(turn, form, size, images=images, view=view)
            if size.fits(raised, budget=budget, cap=cap, instead=piece):
                size.add(piece, sign=-1)
                size.add(raised)
                taken[index] = (turn, raised)
                break
    return taken


def messages_tokens(messages: Sequence[Mapping[str, Any]], images: ImageBudget | None) -> int:
    """Return the tokens of messages as :func:`fit` counts them.

    Args:
        messages: The messages.
        images: What an image costs, which counts each image ref; ``None`` while the round sends none.

    Returns:
        Their compact JSON's characters over ``CHARS_PER_TOKEN``, rounded up, each ref as its label, plus the
        refs' estimates.
    """
    return _Size(messages, images).tokens()


def base_tokens(turn: PastTurn, images: ImageBudget | None) -> int:
    """Return the tokens of an earlier turn in its base form, alone: bare, a note per picture while the round sees.

    Args:
        turn: The turn.
        images: What an image costs, or ``None`` while the round sends none.

    Returns:
        The tokens of its messages as :func:`messages_tokens` counts them.
    """
    bare, mode = _base(turn, images)
    return messages_tokens(_replayed(turn, bare=bare, mode=mode, images=images), images)


@dataclass
class FitReport:
    """How many earlier turns a round's messages replay, and how many bare, as :func:`fit` fills it.

    Attributes:
        past_turns: The earlier turns there were.
        replayed_turns: Those replayed, the newest of them.
        thinned_turns: Those replayed that have tool rounds, sent without them.
        summary_cut: Whether the chat's summary was cut for the round, or left out of it.
    """

    past_turns: int = 0
    replayed_turns: int = 0
    thinned_turns: int = 0
    summary_cut: bool = False

    @property
    def trimmed(self) -> bool:
        """Whether earlier turns were left out, or the summary of those before them was not sent whole."""
        return self.replayed_turns < self.past_turns or self.summary_cut

    @property
    def thinned(self) -> bool:
        """Whether earlier turns were sent without their tool rounds."""
        return self.thinned_turns > 0


def fit(
    system: str,
    tools: list[dict[str, Any]],
    past: Sequence[PastTurn],
    current: list[dict[str, Any]],
    *,
    budget: int = PROMPT_TOKENS,
    images: ImageBudget | None = None,
    view: bool = True,
    report: FitReport | None = None,
    summary: str | None = None,
) -> list[dict[str, Any]]:
    """Return the messages of a round, within the budget as far as the current turn allows.

    A report, when given, is filled once the replay ends: how many earlier turns there were, how many
    were replayed, how many of those were sent bare, and whether the summary was cut or left out. It changes nothing
    of the messages. The loop gives one to every round, and to its try without images, and tells the first trim and
    the first thinning of an answer (``context_trimmed``, ``context_thinned``).

    Args:
        system: The system prompt.
        tools: The tool schemas the round offers; they count against the budget.
        past: The earlier turns, oldest first.
        current: The current turn: the question, then each round's calls and results, and the
            messages that carry its tool images. Not changed.
        budget: The tokens the messages and the tool schemas may take.
        images: What an image costs and how many a request carries; ``None`` when the model is
            sent no images, and earlier turns are replayed as their text.
        view: Whether the round offers ``view_file``; without it no note names the tool.
        report: Filled with the earlier turns there were, those replayed and those thinned, and whether the summary
            was cut; ``None`` for none.
        summary: The chat's summary, which the system message carries after the system prompt
            (:func:`with_summary`), cut at a paragraph to the smaller of ``SUMMARY_BUDGET_SHARE`` of the budget and
            the room the system prompt, the tool schemas and the current turn, as given, leave; left out when nothing
            of it fits. ``None`` for none.

    Returns:
        The system message, the earlier turns that fit, and the current turn, in order; their
        image refs still refs (:func:`~ghostwriter.agent.images.materialise` makes them images).

    Raises:
        ValueError: If ``current`` holds an image ref while ``images`` is ``None``.
    """
    if images is None and refs(current):
        raise ValueError("the current turn holds images, but fit was given no image budget")
    fixed = estimate_tokens(tools) if tools else 0
    kept: list[dict[str, Any]] = [{"role": "system", "content": system}, *(_copied(m) for m in current)]
    size = _Size(kept, images)
    # The summary takes a quarter of the budget at most, and never more than the system prompt, the tools and the
    # current turn leave: it never takes a request over the budget, nor makes the current turn give way.
    share = int(budget * SUMMARY_BUDGET_SHARE) * CHARS_PER_TOKEN
    head = with_summary(system, summary, limit=share, room=size.left(budget - fixed))
    if report is not None:
        report.summary_cut = head != with_summary(system, summary)
    if head != system:
        summarised = {"role": "system", "content": head}
        size.chars += len(compact(summarised)) - len(compact(kept[0]))
        kept[0] = summarised

    def over() -> bool:
        return size.tokens() + fixed > budget or (images is not None and size.images > images.max_images)

    tool_places = ref_places(kept, origin="tool")
    newest = newest_tool_images(kept)

    def give_way(message: dict[str, Any], index: int, template: str, **values: Any) -> None:
        if is_ref(message["content"][index]):
            for sibling in siblings(message, index):
                size.replace(message, sibling, note(message["content"][sibling], template, **values))

    def clear(places: Sequence[int]) -> None:
        for place in places:
            if size.tokens() + fixed <= budget:
                break
            message = kept[place]
            if message["role"] == "tool" and message.get("content") != CLEARED:
                size.chars += len(compact({**message, "content": CLEARED})) - len(compact(message))
                message["content"] = CLEARED

    # With images, the latest round's results are cleared last of all (step 7); without, as any other.
    latest: list[int] = _latest_round(kept) if images is not None else []
    if images is not None:
        for message, index in tool_places:
            if message is newest or not over():
                break
            give_way(message, index, told(RETIRED, view=view))
        for message, index in reversed(ref_places(kept[1:2], origin="attachment")):
            if size.images <= images.max_images:
                break
            give_way(message, index, told(OVER_CAP, view=view), max=images.max_images)
    clear([place for place in range(1, len(kept)) if place not in latest])
    for index, message in enumerate(kept):
        if size.tokens() + fixed <= budget:
            break
        if message["role"] != "assistant" or not message.get("tool_calls"):
            continue
        shortened = {**message, "tool_calls": [_with_cut_arguments(call) for call in message["tool_calls"]]}
        size.chars += len(compact(shortened)) - len(compact(message))
        kept[index] = shortened
    if images is not None:
        for message, index in reversed(ref_places(kept[1:2], origin="attachment")):
            if not over():
                break
            give_way(message, index, told(NO_ROOM, view=view))
        for message, index in tool_places:
            if message is not newest:
                continue
            if not over():
                break
            give_way(message, index, UNSEEN)
        clear(latest)
    if size.tokens() + fixed > budget:
        logger.warning("The current turn alone is over the prompt budget: about {} tokens", size.tokens() + fixed)
    taken = _replay(size, past, budget=budget - fixed, images=images, view=view)
    if report is not None:
        report.past_turns, report.replayed_turns = len(past), len(taken)
        report.thinned_turns = sum(1 for turn, piece in taken if turn.rounds and piece.form[0])
    replayed = [message for _, piece in reversed(taken) for message in piece.messages]
    return [kept[0], *replayed, *kept[1:]]


def next_prompt_tokens(
    system: str,
    tools: list[dict[str, Any]],
    past: Sequence[PastTurn],
    *,
    images: ImageBudget | None = None,
    summary: str | None = None,
) -> int:
    """Estimate the tokens the prompt of the next message starts with.

    The system message with the whole summary, and every turn in its base form (bare, a note per picture while the
    turn sees), sized as :func:`fit` sizes its messages, plus the tool schemas. A turn's tool rounds and its
    pictures are never counted, as thinning drops them before any turn is left out. Nothing is left out for a
    budget or an image cap: a chat past its budget shows as past it, which is where the next message summarises.

    Args:
        system: The system prompt.
        tools: The tool schemas the next round is offered; none counts none.
        past: The turns, oldest first, the one just finished the last of them.
        images: What an image costs when the turn sees, which turns a question's pictures into notes; ``None``
            when it does not, and every turn counts as its text.
        summary: The chat's summary, counted whole in the system message (:func:`with_summary`); ``None`` for none.

    Returns:
        The estimated tokens.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": with_summary(system, summary)}]
    for turn in past:
        bare, mode = _base(turn, images)
        messages.extend(_replayed(turn, bare=bare, mode=mode, images=images))
    fixed = estimate_tokens(tools) if tools else 0
    return messages_tokens(messages, images) + fixed


def finished_turn(
    question: str, images: tuple[AttachedImage, ...], current: Sequence[Mapping[str, Any]], answer: str
) -> PastTurn:
    """Return the current turn as the store will replay it once its answer is stored.

    Each round of the turn that called tools is one round of calls, each with the result the model read back; a
    message that carries a tool's images is no part of it, as no tool image is replayed. A call no tool message
    answers is left out, as a step is only stored with its result, and so is a round left with no call.

    Args:
        question: The question as the model reads it: its text and the lines naming its attachments.
        images: The pictures its question attached that are ready to be seen.
        current: The turn's messages as the loop holds them: the question, then each round's calls and results.
        answer: The answer's text, as it is stored.

    Returns:
        The turn, none of its content expired.
    """
    results = {message["tool_call_id"]: message["content"] for message in current if message["role"] == "tool"}
    rounds: list[tuple[PastCall, ...]] = []
    for message in current:
        if message["role"] != "assistant" or not message.get("tool_calls"):
            continue
        calls = tuple(
            PastCall(call["id"], call["function"]["name"], call["function"]["arguments"], results[call["id"]])
            for call in message["tool_calls"]
            if call["id"] in results
        )
        if calls:
            rounds.append(calls)
    return PastTurn(question, tuple(rounds), answer, False, images)
