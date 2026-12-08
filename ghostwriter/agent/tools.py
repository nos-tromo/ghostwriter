"""workbench's tools as the model sees them, and what it reads back.

The model is offered workbench's MCP tools as OpenAI functions. Its arguments are read as
smaller models write them: nothing is no arguments, a JSON string holding an object is decoded
once, anything else is refused to the model. What it reads back is bounded: a result's text
(which workbench writes without the table previews) cut to ``TOOL_RESULT_CHARS``, or a small
JSON object naming why there is none. A paged answer, ``read_document``'s, is cut by parts so that it
stays JSON and keeps ``next_part`` and ``truncated``: a part that does not fit is left out whole (trimmed
only if it is the one part there is room for) and the hint sends the model on at ``next_part``. Any
other text is cut where it falls. A result that showed images says how many it returned, or that they
could not be shown; which of them went to the model, the note in each one's place says. The texts here
are the model-facing protocol.

Ghostwriter sets the arguments of :data:`HIDDEN_ARGUMENTS` itself: their schemas are left out of
what the model is offered, and whatever it sends for them is dropped.
"""

import json
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from ghostwriter.agent.limits import IMAGE_MIMES, INLINE_IMAGE_BYTES, MAX_RESULTS_PER_MESSAGE, TOOL_RESULT_CHARS
from ghostwriter.workbench import McpTool, OutputFile, ToolFailure, ToolResult

#: What the model reads when a call is not run, or workbench was busy.
REFUSALS: Final = {
    "unknown_tool": "there is no tool named {name!r}; the tools you can call are {names}.",
    "bad_arguments": "the arguments for {name} must be a JSON object.",
    "call_limit": "at most 4 tool calls run per round; call it again in your next round.",
    "no_time": "not run: the time for tools in this answer is used up; answer with what you have.",
    "busy": "workbench is busy; tell the user to try again in a minute.",
}
#: What the model reads when the length limit cut the call it was writing: the arguments are not whole.
CUT_ARGUMENTS: Final = (
    "the call to {tool} was cut off at the answer's length limit; make the arguments shorter "
    "(fewer or shorter slides, rows or text) and call it again. If you cannot call it again in this message, "
    "tell the user the deck was too long for one call and offer fewer or shorter slides."
)
#: workbench's tokens for a call it could not take on now; such a call is tried once more.
BUSY_TOKENS: Final = frozenset({"queue_full", "wait_timeout", "executor_busy"})
#: What ends a text that was cut.
CUT_MARK: Final = "…[cut]"
#: What ends the ``hint`` of a paged answer Ghostwriter cut: how the model reads on.
CUT_HINT: Final = "Ghostwriter cut this answer to fit; call read_document again with part set to next_part to read on."
#: workbench's own advice to read on, as it joins it to a hint: a lead-in sentence (its result limit, or its images
#: ending the answer) and the call. It names workbench's ``next_part``, which a cut that leaves parts out moves.
PAGING_ADVICE: Final = re.compile(
    r'(?:The answer is cut [^.]*\. )?Call read_document again with part=".*?" to continue\. ?'
)
#: What the ``hint`` says when a part was trimmed: the only part there was room for, cut at its end. Paging moves past
#: it, so the rest of it is read only with a narrower part, which some kinds of file allow.
CUT_END_HINT: Final = (
    "The text of the last part shown was cut at its end. To read the rest of it, call read_document with a narrower "
    "part (fewer lines or rows) if the file allows one; otherwise tell the user that its end was cut."
)
#: The deepest objects and lists may nest in arguments, as docint allows.
MAX_ARGUMENT_DEPTH: Final = 32
#: The longest detail a step shows in the trail.
DETAIL_CHARS: Final = 120
#: The most of a failure's text the model reads.
FAILURE_CHARS: Final = 500
#: Arguments Ghostwriter sets itself, never offered to the model.
HIDDEN_ARGUMENTS: Final = frozenset({"strips"})
#: The tools whose ``strips`` Ghostwriter sets, by the file a call reads.
STRIPPED_TOOLS: Final = frozenset({"view_file", "read_document"})
#: What ends a result whose images go to the model, as far as the request has room (the note of each says).
SHOWN: Final = "[{n} images were returned]"
#: What ends a result whose images could not go to the model.
NOT_SHOWN: Final = "[{n} images could not be shown: this model does not take images]"


@dataclass(frozen=True)
class Refusal:
    """A call the loop did not send.

    Attributes:
        token: Why, as a token: a key of :data:`REFUSALS`.
        text: What the model reads about it.
    """

    token: str
    text: str


def compact(value: Any) -> str:
    """Return a value as compact JSON, its text unescaped.

    Args:
        value: A JSON-compatible value.

    Returns:
        The JSON.
    """
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def cut(text: str, limit: int) -> str:
    """Cut a text to at most ``limit`` characters, marking the cut.

    Args:
        text: The text.
        limit: The most characters it may keep, the mark included.

    Returns:
        The text, or its start and :data:`CUT_MARK`.
    """
    return text if len(text) <= limit else text[: max(0, limit - len(CUT_MARK))] + CUT_MARK


def _paged(text: str) -> dict[str, Any] | None:
    """Read a paged answer: a JSON object whose ``parts`` are objects with a string ``label`` and ``text``.

    Args:
        text: A result's text.

    Returns:
        The object, or ``None`` when the text is not JSON, not an object, or its ``parts`` are anything else.
    """
    try:
        body = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict):
        return None
    parts = body.get("parts")
    if not isinstance(parts, list):
        return None
    for part in parts:
        if not (isinstance(part, dict) and isinstance(part.get("label"), str) and isinstance(part.get("text"), str)):
            return None
    return body


def _told(hint: str | None, after: Any, *, trimmed: bool) -> str:
    """Return the hint of a cut answer: the hint, then what Ghostwriter says of the cut.

    Args:
        hint: workbench's hint, with its own advice to page on left out if the cut moved ``next_part``; or ``None``.
        after: The ``next_part`` the cut answer carries.
        trimmed: Whether the one part kept was cut at its end.

    Returns:
        The hint, then :data:`CUT_END_HINT` if ``trimmed``, then :data:`CUT_HINT` if there is a ``next_part``.
    """
    sentences = (hint, CUT_END_HINT if trimmed else None, CUT_HINT if after else None)
    return " ".join(sentence for sentence in sentences if sentence)


def _by_parts(body: dict[str, Any], limit: int) -> str | None:
    """Rebuild a paged answer from the whole parts that fit.

    The part that does not fit is left out whole, and ``next_part`` names it, so that reading it again skips no
    tail. It is trimmed (marked ``cut: true``, as much of its text as fits) only when it is the first, so that no
    part is kept and the answer would otherwise say nothing. If ``next_part`` moves, workbench's own advice to page
    on is taken out of the hint, as it names the part workbench would go on at.

    Args:
        body: The answer, as :func:`_paged` read it.
        limit: The most characters the rebuilt JSON may have.

    Returns:
        The JSON, or ``None`` when the fields around the parts leave no room for even the start of the first.
    """
    parts: list[dict[str, Any]] = body["parts"]
    workbench_next = body.get("next_part")
    hint = body.get("hint")
    own = hint if isinstance(hint, str) and hint else None
    moved = PAGING_ADVICE.sub("", own).strip() if own else None  # the hint when ``next_part`` is not workbench's

    def shaped(kept: list[dict[str, Any]], first_left_out: int, *, trimmed: bool = False) -> str:
        after = parts[first_left_out]["label"] if first_left_out < len(parts) else workbench_next
        told = _told(own if after == workbench_next else moved, after, trimmed=trimmed)
        return compact({**body, "parts": kept, "truncated": True, "next_part": after, "hint": told})

    kept: list[dict[str, Any]] = []
    for index, part in enumerate(parts):
        if len(shaped([*kept, part], index + 1)) <= limit:
            kept.append(part)
            continue
        if kept:
            return shaped(kept, index)  # as it was when the last part kept was added, so it fits
        # The first part alone: the most text that fits is searched for, as escaping makes it longer than its
        # characters, by up to six each, so a step of the size of the excess would overshoot and lose the part.
        low = len(CUT_MARK) + 1
        high = limit - len(shaped([{**part, "text": "", "cut": True}], 1, trimmed=True))
        best: str | None = None
        while low <= high:
            middle = (low + high) // 2
            trial = shaped([{**part, "text": cut(part["text"], middle), "cut": True}], 1, trimmed=True)
            if len(trial) <= limit:
                best, low = trial, middle + 1
            else:
                high = middle - 1
        # ``None`` if not even a character of it fits: an answer with no part would only be asked again.
        return best
    whole = compact(body)  # every part fits once compacted: nothing was left out
    return whole if len(whole) <= limit else None


def cut_result(text: str, limit: int) -> str:
    """Cut a tool result to at most ``limit`` characters, keeping a paged answer's paging fields.

    A paged answer, ``read_document``'s, is rebuilt from the whole parts that fit, so it stays JSON: ``truncated``
    is true and ``next_part`` names the first part left out, which is then read whole. No part is trimmed while
    another is kept; the first, if it alone does not fit, is cut to the room there is and carries ``cut: true``,
    and then ``next_part`` is the part after it (workbench's own if there is none) and the hint says its end was
    cut (:data:`CUT_END_HINT`). The ``hint`` ends with :data:`CUT_HINT` whenever there is a ``next_part``; if
    ``next_part`` moved, workbench's own advice to read on at its old one is taken out first. The ``limit`` counts
    the JSON as written, escapes included.

    Args:
        text: The result's text.
        limit: The most characters it may have.

    Returns:
        ``text`` when it fits; the paged answer cut by parts; otherwise, and whenever the fields around the parts
        leave no room or the answer cannot be rebuilt, :func:`cut` of the text. Never raises.
    """
    if len(text) <= limit:
        return text
    paged = _paged(text)
    if paged is not None:
        try:
            rebuilt = _by_parts(paged, limit)
        except (ValueError, RecursionError):
            rebuilt = None
        if rebuilt is not None:
            return rebuilt
    return cut(text, limit)


def _without(schema: Mapping[str, Any], hidden: frozenset[str]) -> dict[str, Any]:
    """Return a copy of an input schema without some of its arguments.

    Args:
        schema: The schema; never changed, as discovery caches it.
        hidden: The arguments to leave out.

    Returns:
        The copy, without them in ``properties`` or in ``required``.
    """
    copy = dict(schema)
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        copy["properties"] = {key: value for key, value in properties.items() if key not in hidden}
    required = schema.get("required")
    if isinstance(required, list):
        copy["required"] = [name for name in required if not (isinstance(name, str) and name in hidden)]
    return copy


def function_tools(tools: Sequence[McpTool], *, hidden: frozenset[str] = HIDDEN_ARGUMENTS) -> list[dict[str, Any]]:
    """Offer workbench's tools as OpenAI functions.

    Args:
        tools: The tools discovery found.
        hidden: The arguments Ghostwriter sets itself, left out of every schema.

    Returns:
        One function per tool, in order, a copy of its input schema without ``hidden`` as the parameters.
    """
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": _without(tool.input_schema, hidden),
            },
        }
        for tool in tools
    ]


def _nested_too_deeply(value: Any) -> bool:
    """Tell whether objects and lists nest deeper than :data:`MAX_ARGUMENT_DEPTH`, without recursion.

    Args:
        value: Parsed arguments.

    Returns:
        Whether they do.
    """
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth > MAX_ARGUMENT_DEPTH:
                return True
            stack.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))
    return False


def _read(raw: str) -> tuple[dict[str, Any] | None, bool]:
    """Read a call's arguments.

    Args:
        raw: The arguments as the model wrote them.

    Returns:
        The object, or ``None``; and whether ``raw`` itself is that object's JSON.
    """
    if not raw.strip():
        return {}, False
    try:
        value = json.loads(raw)
        direct = isinstance(value, dict)
        if isinstance(value, str):
            value = json.loads(value)
    except (ValueError, RecursionError):
        return None, False
    if not isinstance(value, dict) or _nested_too_deeply(value):
        return None, False
    try:
        compact(value).encode("utf-8")
    except UnicodeEncodeError:
        return None, False
    return value, direct


def parse_arguments(raw: str) -> dict[str, Any] | None:
    """Read a call's arguments as smaller models write them.

    Args:
        raw: The arguments as the model wrote them.

    Returns:
        ``{}`` for none, the object, or the object a JSON string holds (decoded once); ``None``
        for anything else, an object nested deeper than :data:`MAX_ARGUMENT_DEPTH` or one that
        holds an unpaired surrogate (it cannot be encoded to be sent, stored or shown) included.
    """
    return _read(raw)[0]


def echoed_arguments(raw: str) -> str:
    """Return a call's arguments as the conversation repeats them to the model.

    Chat templates parse an earlier call's arguments as JSON, so anything but an object would
    fail the next round; the call's own tool message says what was wrong.

    Args:
        raw: The arguments as the model wrote them.

    Returns:
        ``raw`` when it is an object, the object a string held as compact JSON, else ``{}``.
    """
    value, direct = _read(raw)
    if value is None:
        return "{}"
    return raw if direct else compact(value)


def step_detail(tool: str, arguments: Mapping[str, Any]) -> str | None:
    """Name what a step worked on, for the trail.

    Every tool names its subject by the same keys, whatever ``tool`` is; code is never shown.

    Args:
        tool: The tool.
        arguments: Its arguments.

    Returns:
        The base name of ``path``, else ``name``, else ``query``, cut to :data:`DETAIL_CHARS`;
        ``None`` when none is a non-empty string.
    """
    for key in ("path", "name", "query"):
        value = arguments.get(key)
        if not isinstance(value, str):
            continue
        shown = posixpath.basename(value.rstrip("/")) if key == "path" else value.strip()
        if shown:
            return shown[:DETAIL_CHARS]
    return None


def tool_message(outcome: ToolResult | ToolFailure | Refusal, *, images_seen: bool = True) -> str:
    """Return what the model reads back for a call; the store keeps exactly this text.

    Args:
        outcome: What the call returned, why it failed, or why it was not run.
        images_seen: Whether a result's images go to the model.

    Returns:
        A result's text, cut to :data:`TOOL_RESULT_CHARS` (a paged answer by its parts, see :func:`cut_result`;
        anything else where it falls), and after a newline :data:`SHOWN`, or
        :data:`NOT_SHOWN` when not ``images_seen``, if it showed images; otherwise ``{"error", "detail"}``
        as compact JSON: a busy workbench's detail says to try later, a failure's is cut to
        :data:`FAILURE_CHARS`.
    """
    if isinstance(outcome, ToolResult):
        text = cut_result(outcome.text, TOOL_RESULT_CHARS)
        if not outcome.images:
            return text
        return f"{text}\n{(SHOWN if images_seen else NOT_SHOWN).format(n=len(outcome.images))}"
    if isinstance(outcome, Refusal):
        detail = outcome.text
    elif outcome.token in BUSY_TOKENS:
        detail = REFUSALS["busy"]
    else:
        detail = outcome.text[:FAILURE_CHARS]
    return compact({"error": outcome.token, "detail": detail})


def result_kind(output: OutputFile) -> Literal["image", "table", "file"]:
    """Decide how a file a tool wrote is shown.

    Args:
        output: The file.

    Returns:
        ``table`` with a preview; ``image`` for a raster image up to :data:`INLINE_IMAGE_BYTES`;
        otherwise ``file``, a csv or xlsx without a preview included.
    """
    if output.preview is not None:
        return "table"
    mime = output.mime.split(";", 1)[0].strip().lower()
    if mime in IMAGE_MIMES and output.size <= INLINE_IMAGE_BYTES:
        return "image"
    return "file"


def _stem(name: str) -> str:
    """Return a file name without its suffix, its digits and its case: what the versions of a file share."""
    return re.sub(r"\d+", "", posixpath.splitext(name)[0].lower())


def _earlier_version(output: OutputFile, after: Sequence[OutputFile]) -> bool:
    """Tell whether a later file makes a document an earlier version: the same type, under a name like its own.

    Names are alike when one's stem holds the other's (``deck_1`` and ``deck_4``, ``deck`` and ``deck_styled``).
    A picture is never one: two charts are two results, whatever they are called.

    Args:
        output: The file.
        after: The files later calls wrote.

    Returns:
        Whether it is one.
    """
    if output.mime.strip().lower().startswith("image/"):
        return False
    suffix, stem = posixpath.splitext(output.name)[1].lower(), _stem(output.name)
    return any(
        posixpath.splitext(other.name)[1].lower() == suffix and (stem in _stem(other.name) or _stem(other.name) in stem)
        for other in after
    )


def final_outputs(writes: Sequence[tuple[str, Sequence[OutputFile]]], closing: str = "") -> list[OutputFile]:
    """Pick the files of an answer the user is given as cards: its results, not the versions before them.

    Several files are several results, also of one type and from several calls. A file is left out only when it
    was overtaken: a later call wrote a file of its name; or the answer's closing text does not name it and either
    a later call that wrote files names it in its arguments, which made it into something else (a chart put on a
    slide), or it is an earlier version of a document (:func:`_earlier_version`). A file the closing text names
    is a result whatever came after it.

    Args:
        writes: Each call that wrote files, in order: its arguments as compact JSON, and its files.
        closing: What the answer said after its last file was written, where the model names its results.

    Returns:
        The files in the order written, each once, the last :data:`MAX_RESULTS_PER_MESSAGE` at most.
    """
    # Markdown escapes an underscore in a name written as text.
    said = closing.replace("\\", "")
    kept: dict[str, OutputFile] = {}
    for at, (_, outputs) in enumerate(writes):
        later = writes[at + 1 :]
        after = [other for _, others in later for other in others]
        for output in outputs:
            if any(other.name == output.name for other in after):
                continue
            # ponytail: a name is looked for as text, so a.png counts as named where data.png is; compare whole
            # words, or the arguments' own path values, if that ever shows or hides the wrong file.
            used = any(output.name in arguments for arguments, _ in later)
            if output.name not in said and (used or _earlier_version(output, after)):
                continue
            kept.setdefault(output.id, output)
    return list(kept.values())[-MAX_RESULTS_PER_MESSAGE:]
