"""The chat's summary: which earlier turns are folded into it, the passes that fold them, and the text kept.

**What is folded.** A message whose first round would leave earlier turns out folds the oldest of them into the
chat's summary (:func:`fold_plan`): the fewest, oldest first, that bring the summary at its cap
(:func:`summary_cap_tokens`) and the turns left, each in its base form, within ``SUMMARY_TARGET`` of the room. The
turn just before the question is never folded, unless in its base form it cannot fit beside the summary at all.

**What the summariser sees.** Each folded turn as a record (:func:`turn_record`): the question's own text, the files
it attached by name and path, the answer, the names of the tools its steps called, and the files those tools made by
name and path. It never sees a tool's arguments or results, an attachment's size, pages or other facts, or a
picture. Each part of a record starts with its label at the start of a line, and every further line of it is
indented, so that a question, an answer or a file's name never writes a line that reads as another part.

**The passes.** A pass (:func:`summary_messages`) has :data:`~ghostwriter.agent.prompt.SUMMARISE` as its system
message and one user message: the summary so far between ``<summary>`` delimiters, then the records of its turns,
oldest first, between ``<conversation>`` delimiters. Both delimiters are taken out of the summary so far and of every
record (:func:`~ghostwriter.agent.context.strip_tags`), so that each opens and closes once. :func:`pass_batches` fills
the passes oldest first, each with as many turns as fit the room a pass leaves beside the instruction and a summary
so far at ``SUMMARY_CHARS`` (:func:`pass_room`), counted as a prompt is, by its compact JSON, where a line break is
two characters; a turn too long for a pass goes alone, its record cut to the room counted the same way, so that it
fits too. A summary so far is kept to ``SUMMARY_CHARS`` of its own characters, so its line breaks may take a pass
over the room by as many characters, some tens of tokens for one of about 900 words; a pass answers in
``SUMMARY_TOKENS``, below the ``MAX_ANSWER_TOKENS`` a round without thinking keeps free, which leaves room for that.
The text kept of a pass (:func:`summary_text`) is its output, the summary block's tags taken out, trimmed, and cut at
a paragraph to ``SUMMARY_CHARS``.

Nothing here logs: a summary, a question, an answer and a file's name never reach a log.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from ghostwriter.agent.context import (
    SUMMARY_TAG,
    NamedFile,
    PastTurn,
    base_tokens,
    cut_at_paragraph,
    estimate_tokens,
    messages_tokens,
    strip_tags,
)
from ghostwriter.agent.images import ImageBudget
from ghostwriter.agent.limits import CHARS_PER_TOKEN, SUMMARY_BUDGET_SHARE, SUMMARY_CHARS, SUMMARY_TARGET
from ghostwriter.agent.prompt import SUMMARISE, SUMMARY_BLOCK, SUMMARY_RECORD_BLOCK
from ghostwriter.agent.stream import RoundDone
from ghostwriter.agent.tools import CUT_MARK, compact

#: The tag that delimits a pass's turns in its user message.
CONVERSATION_TAG: Final = "conversation"
#: The tags of a pass's user message, taken out of every text put between them.
_DELIMITERS: Final = (SUMMARY_TAG, CONVERSATION_TAG)
#: What starts every line of a record's part after its first, below its label.
INDENT: Final = "  "
#: What stands between two records in a pass's user message: a blank line, which no record holds.
_BETWEEN: Final = "\n\n"
#: What starts the heading of a summary's section, at the start of its line: a level-two Markdown heading.
SECTION: Final = "## "


@dataclass(frozen=True)
class FoldPlan:
    """How many of the oldest earlier turns a compaction folds into the summary.

    Attributes:
        count: The turns to fold, the oldest of them.
        met: Whether the summary at its cap and the turns left, in their base form, are then within
            ``SUMMARY_TARGET`` of the room.
    """

    count: int
    met: bool


def summary_cap_tokens(budget: int) -> int:
    """Return the most tokens the summary's block may take of a round's system message.

    Args:
        budget: The round's budget, in tokens.

    Returns:
        The tokens of the larger of :data:`~ghostwriter.agent.prompt.SUMMARY_BLOCK` and
        :data:`~ghostwriter.agent.prompt.SUMMARY_RECORD_BLOCK`, whichever the summary's shape picks, holding a
        summary of ``SUMMARY_CHARS`` characters, or of ``SUMMARY_BUDGET_SHARE`` of the budget when that is fewer, as
        ``fit`` cuts it.
    """
    chars = min(SUMMARY_CHARS, int(budget * SUMMARY_BUDGET_SHARE) * CHARS_PER_TOKEN)
    return max(estimate_tokens(block.format(summary="x" * chars)) for block in (SUMMARY_BLOCK, SUMMARY_RECORD_BLOCK))


def fold_plan(*, room: int, budget: int, past: Sequence[PastTurn], images: ImageBudget | None) -> FoldPlan:
    """Return how many of the oldest earlier turns to fold into the summary.

    The fewest, oldest first, that leave the summary at its cap and the turns after them, each in its base form,
    within ``SUMMARY_TARGET`` of the room. The newest turn is never folded while it fits beside the summary at its
    cap; when the target cannot be met with it alone left, every turn before it is folded.

    Args:
        room: The tokens the earlier turns and the summary may take: the budget less the system prompt without the
            summary, the tool schemas and the question.
        budget: The round's budget, which sets the summary's cap.
        past: The earlier turns after the summary, oldest first.
        images: What an image costs while the round sees, which turns a question's pictures into notes; ``None``
            while it does not.

    Returns:
        ``FoldPlan(0, True)`` without earlier turns; every turn, not met, when the newest cannot fit beside the
        summary; else the fewest that meet the target, or all but the newest, not met.
    """
    if not past:
        return FoldPlan(0, True)
    cap = summary_cap_tokens(budget)
    sizes = [base_tokens(turn, images) for turn in past]
    if cap + sizes[-1] > room:
        return FoldPlan(len(past), False)
    target = SUMMARY_TARGET * room
    left = sum(sizes)
    for count in range(1, len(past)):
        left -= sizes[count - 1]
        if cap + left <= target:
            return FoldPlan(count, True)
    return FoldPlan(len(past) - 1, False)


def _chars(text: str) -> int:
    """Return a text's characters as a prompt counts them: in its compact JSON, quotes left out.

    Args:
        text: The text.

    Returns:
        Its length once escaped, a line break two characters.
    """
    return len(compact(text)) - 2


def pass_room(budget: int) -> int:
    """Return the tokens a pass's records may take.

    Args:
        budget: The pass's budget, in tokens.

    Returns:
        The budget less the instruction and the user message's frame, the summary so far at ``SUMMARY_CHARS``
        characters: the messages of a pass with no turn, as :func:`~ghostwriter.agent.context.messages_tokens`
        counts them.
    """
    return budget - messages_tokens(summary_messages("x" * SUMMARY_CHARS, (), limit=0), None)


def pass_batches(turns: Sequence[PastTurn], *, budget: int) -> list[tuple[PastTurn, ...]]:
    """Put the turns to fold into passes, oldest first.

    Each pass holds as many turns, in order, as their records (:func:`turn_record`) and the blank lines between them
    fit :func:`pass_room`, in characters of their compact JSON. A turn whose record alone is over it goes alone, cut
    to ``pass_room(budget) * CHARS_PER_TOKEN`` characters, counted the same way, when :func:`summary_messages` is
    given that limit: then it fits the room too.

    Args:
        turns: The turns to fold, oldest first.
        budget: A pass's budget, in tokens.

    Returns:
        The passes' turns, in order; none without turns.
    """
    room = pass_room(budget)
    between = _chars(_BETWEEN)
    batches: list[tuple[PastTurn, ...]] = []
    batch: list[PastTurn] = []
    chars = 0
    for turn in turns:
        size = _chars(turn_record(turn))
        if batch and math.ceil((chars + between + size) / CHARS_PER_TOKEN) > room:
            batches.append(tuple(batch))
            batch.clear()
        if batch:
            batch.append(turn)
            chars += between + size
        elif math.ceil(size / CHARS_PER_TOKEN) > room:
            batches.append((turn,))
        else:
            batch, chars = [turn], size
    if batch:
        batches.append(tuple(batch))
    return batches


def _one_line(text: str) -> str:
    """Return a name, a path or a tool's name on one line.

    Args:
        text: The text.

    Returns:
        The text, each line break (any that :meth:`str.splitlines` knows) a space.
    """
    return " ".join(text.splitlines())


def _indented(text: str) -> str:
    """Return a question's or an answer's text as its part of a record holds it.

    Args:
        text: The text.

    Returns:
        The text trimmed, each line break (any that :meth:`str.splitlines` knows) a newline, and every line after
        the first, an empty one too, starting with :data:`INDENT`.
    """
    return ("\n" + INDENT).join(text.strip().splitlines())


def _files(files: Sequence[NamedFile]) -> str:
    """Return files as a record's line names them.

    Args:
        files: The files.

    Returns:
        ``name (path)`` each, joined by ``; ``.
    """
    return "; ".join(f"{_one_line(file.name)} ({_one_line(file.path)})" for file in files)


def _part(label: str, text: str) -> str:
    """Return a part of a record: its label, then its text.

    Args:
        label: The label, without its colon.
        text: The text; empty for the label alone.

    Returns:
        ``label: text``.
    """
    return f"{label}: {text}" if text else f"{label}:"


def _fitting(text: str, limit: int) -> int:
    """Return how long the longest start of a text is whose characters, as a prompt counts them, are within a limit.

    Args:
        text: The text.
        limit: The most characters, counted by :func:`_chars`.

    Returns:
        The length of that start, in the text's own characters; 0 for a limit below 1.
    """
    low, high = 0, min(len(text), max(0, limit))
    while low < high:
        middle = (low + high + 1) // 2
        if _chars(text[:middle]) <= limit:
            low = middle
        else:
            high = middle - 1
    return low


def _cut(text: str, limit: int) -> str:
    """Cut a text to at most ``limit`` characters as a prompt counts them, ending in the cut mark.

    Args:
        text: The text.
        limit: The most characters, counted by :func:`_chars`: a line break two.

    Returns:
        ``text`` within ``limit``. Else its longest start that leaves room for
        :data:`~ghostwriter.agent.tools.CUT_MARK`, trailing white space and line breaks taken off so that the mark
        stays on the last line kept, and the mark. A limit with no room for the mark cuts the text anywhere, unmarked.
    """
    if _chars(text) <= limit:
        return text
    room = limit - _chars(CUT_MARK)
    if room < 0:
        return text[: _fitting(text, limit)]
    return text[: _fitting(text, room)].rstrip() + CUT_MARK


def _record(turn: PastTurn, question: str, answer: str) -> str:
    """Return a record of a turn with its question's and its answer's parts as given.

    Args:
        turn: The turn.
        question: The question's text, indented (:func:`_indented`).
        answer: The answer's text, likewise.

    Returns:
        The record's lines, joined.
    """
    lines = [_part("User", question)]
    if turn.attached:
        lines.append(_part("Attached", _files(turn.attached)))
    lines.append(_part("Assistant", answer))
    if turn.tools:
        lines.append(_part("Tools used", ", ".join(_one_line(tool) for tool in turn.tools)))
    if turn.made:
        lines.append(_part("Files made", _files(turn.made)))
    return "\n".join(lines)


def turn_record(turn: PastTurn, *, limit: int | None = None) -> str:
    """Return an earlier turn as the summariser reads it.

    The question's own text (never its attachment lines, which tell a file's size and facts), the files it attached
    and the files its tools made by name and path, the answer, and the tools' names. Never a tool's arguments or
    results, nor a picture. Each part starts with its label at the start of a line; every line of the question and
    of the answer after its first is indented by :data:`INDENT`, an empty one too, so that the text never starts a
    line with a label and no record holds a blank line. A name, a path or a tool's name keeps to its one line.
    Delimiters of a pass's user message are taken out (:func:`~ghostwriter.agent.context.strip_tags`).

    Args:
        turn: The turn.
        limit: The most characters of the record as a prompt counts them, in its compact JSON (a line break two, an
            indent's spaces counted), so that it holds in the record's own characters too; ``None`` for no limit.

    Returns:
        ``User: <question>``, ``Attached: <name> (<path>); …``, ``Assistant: <answer>``, ``Tools used: <a>, <b>``
        and ``Files made: <name> (<path>); …``, one a line, each list's line only when it is not empty. Over
        ``limit``, the question is cut to a quarter of it (more when the answer leaves more) and the answer to the
        rest, each ending in :data:`~ghostwriter.agent.tools.CUT_MARK`; when the lists' lines leave too little for
        that, the whole record is cut, marked once.
    """
    question, answer = _indented(turn.question), _indented(turn.answer)
    record = _record(turn, question, answer)
    if limit is not None and _chars(record) > limit:
        # Counted characters add up over a joined text, so the lists' lines and labels take what is left over.
        room = limit - (_chars(record) - _chars(question) - _chars(answer))
        asked = _cut(question, max(limit // 4, room - _chars(answer)))
        record = _record(turn, asked, _cut(answer, room - _chars(asked)))
        if _chars(record) > limit:
            record = _cut(record, limit)
    return strip_tags(record, _DELIMITERS)


def summary_messages(previous: str | None, batch: Sequence[PastTurn], *, limit: int) -> list[dict[str, Any]]:
    """Return the messages of a summary pass.

    Args:
        previous: The summary so far; ``None``, empty, white space or delimiters alone for none.
        batch: The turns the pass folds, oldest first.
        limit: The most characters of each turn's record as a prompt counts them (:func:`turn_record`):
            ``pass_room(budget) * CHARS_PER_TOKEN``, which only a turn that goes alone in its pass is over.

    Returns:
        The instruction, :data:`~ghostwriter.agent.prompt.SUMMARISE`, as the system message; then a user message
        holding the summary so far between ``<summary>`` and ``</summary>`` when there is one, its delimiters taken
        out, trimmed and cut at a paragraph to ``SUMMARY_CHARS``, and then the turns' records in order, a blank line
        between two, between ``<conversation>`` and ``</conversation>``.
    """
    parts: list[str] = []
    summary = strip_tags(previous or "", _DELIMITERS).strip()
    if summary:
        parts.append(f"<summary>\n{cut_at_paragraph(summary, SUMMARY_CHARS)}\n</summary>")
    records = _BETWEEN.join(turn_record(turn, limit=limit) for turn in batch)
    parts.append(f"<conversation>\n{records}\n</conversation>")
    return [{"role": "system", "content": SUMMARISE}, {"role": "user", "content": "\n\n".join(parts)}]


def summary_sections(text: str) -> tuple[str, str] | None:
    """Split a summary into the two sections :data:`~ghostwriter.agent.prompt.SUMMARISE` asks for.

    The text, trimmed, must start with a line beginning :data:`SECTION` and hold exactly two such lines; a line is any
    that :meth:`str.splitlines` breaks at, and only one that starts with ``## `` counts: a ``###`` heading or a
    deeper one, and an indented one, belong to their section. The block the summary is sent in follows from this
    (:func:`~ghostwriter.agent.context.with_summary`): only this shape has a first section that binds.

    Args:
        text: The summary's text.

    Returns:
        The user's requests and the record, each from its heading on, its lines joined by line breaks and trimmed;
        ``None`` for any other shape: a text before the first heading, one heading, three or more, or none.
    """
    lines = text.strip().splitlines()
    headings = [number for number, line in enumerate(lines) if line.startswith(SECTION)]
    if len(headings) != 2 or headings[0] != 0:
        return None
    second = headings[1]
    return "\n".join(lines[:second]).strip(), "\n".join(lines[second:]).strip()


def summary_text(done: RoundDone) -> str | None:
    """Return the summary a pass wrote, as it is kept.

    Args:
        done: How the pass's round ended.

    Returns:
        ``None`` when the pass was stopped, or wrote nothing but white space and the block's tags. Else its text, the
        tags of the block it is sent in taken out (:func:`~ghostwriter.agent.context.strip_tags`), so that the text
        stored, the text the divider shows and the text sent agree; trimmed, and cut at a paragraph
        (:func:`~ghostwriter.agent.context.cut_at_paragraph`) to ``SUMMARY_CHARS``. A pass that ended at its token cap
        is kept, cut the same way.
    """
    text = strip_tags(done.text, (SUMMARY_TAG,)).strip()
    if done.stopped or not text:
        return None
    return cut_at_paragraph(text, SUMMARY_CHARS)
