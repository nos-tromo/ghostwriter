"""The agent loop: rounds, tool calls within the caps, the wall time, the audit order, stops and failures.

A hand clock stands for the monotonic clock; the stop's waits pass on it. Every name, id and value
here is invented.
"""

import base64
import dataclasses
import itertools
import json
import logging
import re
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
import openai
import pytest
from loguru import logger
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session
from typing_extensions import override

from ghostwriter.agent.context import estimate_tokens, finished_turn, next_prompt_tokens
from ghostwriter.agent.images import LEFT_OUT, LEGEND, NO_ROOM, NOT_LOADED, NOT_RESENT, RETIRED, UNSEEN, ImageBudget
from ghostwriter.agent.limits import (
    BUSY_RETRY_S,
    HISTORY_RESULT_CHARS,
    MAX_ANSWER_TOKENS,
    MAX_SUMMARY_PASSES,
    PROMPT_TOKENS,
    REASONING_ANSWER_TOKENS,
    REASONING_PROMPT_TOKENS,
    SUMMARY_TOKENS,
    prompt_tokens,
)
from ghostwriter.agent.loop import (
    CONTEXT_ERROR,
    CONTEXT_REFUSALS,
    MODEL_ERROR,
    AgentLoop,
    ErrorEvent,
    NoticeEvent,
    ResultEvent,
    StatusEvent,
    StepEvent,
    TokenEvent,
    Turn,
    TurnEvent,
    TurnOutcome,
    _refuses_context,
)
from ghostwriter.agent.prompt import (
    CONTINUE,
    DECK_CHECK,
    MEDIA,
    PAGING,
    PRESENTATIONS,
    RESULTS,
    SEARCH,
    UNREACHABLE,
    VISION,
)
from ghostwriter.agent.summary import pass_batches
from ghostwriter.agent.tools import cut
from ghostwriter.config import Settings
from ghostwriter.db import init_db, make_engine
from ghostwriter.inference import CONTINUE_BODY, ModelClient
from ghostwriter.models import Message
from ghostwriter.nextext import NextextClient, NextextHealth
from ghostwriter.schemas import SummaryOut
from ghostwriter.store import ChatStore
from ghostwriter.utils.audit_event import AuditWriteError
from ghostwriter.vision import Vision
from ghostwriter.workbench import (
    CallFor,
    OutputFile,
    RenditionRequest,
    TablePreview,
    ToolFailure,
    ToolImage,
    ToolResult,
    chat_folder,
)
from tests.conftest import KEY, make_settings
from tests.fakes import (
    CONTRACT_TOOLS,
    READ_DOCUMENT_TEXT,
    TINY_JPEG,
    Chunk,
    FakeOpenAI,
    FakeWorkbench,
    RecordingAudit,
    Round,
    bare,
    call_chunk,
    contract_tools,
    finish_chunk,
    reasoning_chunk,
    stock_manifest,
    text_chunk,
    usage_chunk,
)

T0 = datetime(2026, 11, 16, tzinfo=UTC)
CHAT = "c0ffee00-0000-4000-8000-000000000001"
FOLDER = chat_folder(KEY, CHAT)
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
READ_SALES = json.dumps({"path": f"{FOLDER}/sales.xlsx"})
RESULT = ToolResult('{"text": "Monat;Summe\\n2026-01;1200"}', ())
BUSY_TEXT = "workbench is busy; tell the user to try again in a minute."
CUT_TEXT = (
    "the call to write_presentation was cut off at the answer's length limit; make the arguments shorter "
    "(fewer or shorter slides, rows or text) and call it again. If you cannot call it again in this message, "
    "tell the user the deck was too long for one call and offer fewer or shorter slides."
)
HALF_DECK = '{"name": "deck", "slides": [{"title": "Q1", "bullets": ["a'
#: How a round ends at its cap: as OpenAI says, and as vLLM does once a call's name streamed.
AT_THE_CAP = {
    "length": [finish_chunk("length")],
    "vllm": [finish_chunk("tool_calls"), usage_chunk(900, MAX_ANSWER_TOKENS, "served-model")],
}
PHOTO = "harbour-photo.jpg"
PHOTO_PATH = f"{FOLDER}/{PHOTO}"
SCAN_PATH = f"{FOLDER}/quay-scan.pdf"
VIEW_SCAN = json.dumps({"path": SCAN_PATH})
TIMES = "\N{MULTIPLICATION SIGN}"
JPEG_URL = "data:image/jpeg;base64," + base64.b64encode(TINY_JPEG).decode("ascii")


class StoreClock:
    """The store's time of day, set by hand.

    Attributes:
        now: The time it reads.
    """

    def __init__(self) -> None:
        """Start at ``T0``."""
        self.now = T0

    def __call__(self) -> datetime:
        """Read the clock.

        Returns:
            The time it is set to.
        """
        return self.now


class HandClock:
    """The monotonic clock, set by hand.

    Attributes:
        t: The seconds it reads.
    """

    def __init__(self) -> None:
        """Start at 0."""
        self.t = 0.0

    def __call__(self) -> float:
        """Read the clock.

        Returns:
            The seconds it is set to.
        """
        return self.t


class HandStop(threading.Event):
    """A turn's stop whose waits pass on the hand clock instead of in real time."""

    def __init__(self, clock: HandClock) -> None:
        """Bind the stop to its clock.

        Args:
            clock: The clock a wait moves on.
        """
        super().__init__()
        self._clock = clock

    @override
    def wait(self, timeout: float | None = None) -> bool:
        """Wait on the hand clock: a wait the stop does not end moves the clock by its timeout.

        Args:
            timeout: The seconds to wait.

        Returns:
            Whether the stop is set.
        """
        if not self.is_set() and timeout is not None:
            self._clock.t += timeout
        return self.is_set()


@dataclass
class LoopEnv:
    """A chat with a scripted router, workbench and audit, and the loop over them.

    Attributes:
        settings: The settings.
        store: The chat store.
        fake: The router.
        workbench: workbench.
        audit: The turn's audit.
        clock: The monotonic clock.
        cancel: The turn's stop.
        today: The store's time of day.
        engine: The database, for what the store keeps as it is stored.
        answer_id: The answer the last run wrote.
        loop: The loop every :meth:`run` answers with, as one process's loop does; ``None`` builds one per run.
    """

    settings: Settings
    store: ChatStore
    fake: FakeOpenAI
    workbench: FakeWorkbench
    audit: RecordingAudit
    clock: HandClock
    cancel: HandStop
    today: StoreClock
    engine: Engine
    answer_id: str = ""
    loop: AgentLoop | None = None

    def run(
        self,
        *rounds: Round,
        content: str = "Summe der Spalte B",
        workbench: FakeWorkbench | None | str = "default",
        reasoning: bool = False,
        vision: bool = False,
        media: NextextHealth | None = None,
        attach: Sequence[tuple[str, dict[str, Any]]] = (),
        outcome: TurnOutcome | None = None,
        measures: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[TurnEvent]:
        """Send a message and run its turn to the end.

        Args:
            *rounds: The router's rounds, in order.
            content: The user's message.
            workbench: workbench, the env's own by default; ``None`` for none at all.
            reasoning: The message's reasoning switch.
            vision: Whether the model sees images.
            media: Nextext's health, as ``app.state.media`` holds it; ``None`` is Nextext off.
            attach: The files the message sends, by name and manifest, each settled ``ready`` first:
                a manifest of kind ``image`` makes a picture, ``media`` a clip, any other a document.
            outcome: What the turn fills in when it ends; ``None`` keeps none.
            measures: workbench's measure of an attached document, by its name: it is ``pending`` when attached,
                then ``measured``; a document not named here is never measured.

        Returns:
            The turn's events.
        """
        self.fake.script = list(rounds)
        chosen = self.workbench if workbench == "default" else workbench
        ids: list[str] = []
        for name, manifest in attach:
            picture, clip = manifest.get("kind") == "image", manifest.get("kind") == "media"
            attachment = self.store.add_attachment(
                CHAT,
                file_id=uuid4().hex,
                path=f"{FOLDER}/{name}",
                name=name,
                size=4_096,
                mime="image/jpeg" if picture else "video/mp4" if clip else "application/pdf",
                kind="image" if picture else "media" if clip else "document",
                status="processing",
                measure_state="pending" if measures and name in measures else None,
            )
            self.store.settle_attachment(attachment.id, status="ready", manifest=manifest, failure=None)
            if measures and name in measures:
                self.store.settle_measure(attachment.id, measures[name])
            ids.append(attachment.id)
        user = self.store.add_user_message("user-a", CHAT, content, ids)
        self.answer_id = self.store.start_assistant_message(CHAT)
        loop = self.loop or self._loop(
            self.settings, chosen if isinstance(chosen, FakeWorkbench) else None, vision=vision, media=media
        )
        headers = {"X-Request-ID": "req-0001"}
        turn = Turn(
            chat_id=CHAT,
            owner="user-a",
            user_message_id=user.id,
            assistant_message_id=self.answer_id,
            call=CallFor("user-a", CHAT, headers),
            request_id="req-0001",
            cancel=self.cancel,
            reasoning=reasoning,
        )
        return list(loop.run(turn, self.audit, outcome=outcome))

    def go_on(
        self,
        *rounds: Round,
        provider: str = "vllm",
        outcome: TurnOutcome | None = None,
        vision: bool = False,
    ) -> list[TurnEvent]:
        """Continue the last answer in place, as the Continue route does, and run its turn to the end.

        Args:
            *rounds: The router's rounds, in order; a continuation asks for one.
            provider: The provider behind the router, ``INFERENCE_PROVIDER``.
            outcome: What the turn fills in when it ends; ``None`` keeps none.
            vision: Whether the model sees images.

        Returns:
            The turn's events.
        """
        self.fake.script = list(rounds)
        settings = dataclasses.replace(self.settings, inference_provider=provider)
        question = self.store.question_of(CHAT, self.answer_id)
        assert question is not None
        turn = Turn(
            chat_id=CHAT,
            owner="user-a",
            user_message_id=question,
            assistant_message_id=self.answer_id,
            call=CallFor("user-a", CHAT, {"X-Request-ID": "req-0002"}),
            request_id="req-0002",
            cancel=self.cancel,
            continued=True,
        )
        return list(self._loop(settings, self.workbench, vision=vision).run(turn, self.audit, outcome=outcome))

    def again(self, *rounds: Round, vision: bool = False) -> list[TurnEvent]:
        """Answer the last question again, as the regenerate route does, and run its turn to the end.

        Args:
            *rounds: The router's rounds, in order.
            vision: Whether the model sees images.

        Returns:
            The turn's events.
        """
        self.fake.script = list(rounds)
        question = self.store.question_of(CHAT, self.answer_id)
        assert question is not None
        self.store.drop_message(self.answer_id)
        self.answer_id = self.store.start_assistant_message(CHAT)
        turn = Turn(
            chat_id=CHAT,
            owner="user-a",
            user_message_id=question,
            assistant_message_id=self.answer_id,
            call=CallFor("user-a", CHAT, {"X-Request-ID": "req-0003"}),
            request_id="req-0003",
            cancel=self.cancel,
        )
        return list(self._loop(self.settings, self.workbench, vision=vision).run(turn, self.audit))

    def _loop(
        self,
        settings: Settings,
        workbench: FakeWorkbench | None,
        *,
        vision: bool = False,
        media: NextextHealth | None = None,
    ) -> AgentLoop:
        """Return the loop over the env's neighbours.

        Args:
            settings: The settings.
            workbench: workbench; ``None`` for none at all.
            vision: Whether the model sees images.
            media: Nextext's health; ``None`` is Nextext off.

        Returns:
            The loop.
        """
        return AgentLoop(
            model=ModelClient(settings, client=self.fake.as_client()),
            workbench=workbench.as_client() if workbench is not None else None,
            store=self.store,
            settings=settings,
            clock=self.clock,
            now=lambda: T0,
            vision=Vision(dataclasses.replace(settings, vision=True)) if vision else None,
            media=media,
        )

    def stored(self) -> str:
        """Return the stored text of the last answer."""
        return self.store.chat_detail("user-a", CHAT).messages[-1].content

    def notices(self) -> list[dict[str, Any]]:
        """Return the last answer's notices, as they are stored."""
        return self.store.answer_notices(self.answer_id)

    def sent(self, round: int) -> list[dict[str, Any]]:
        """Return the messages a round sent to the model, 1-based."""
        return self.fake.calls[round - 1]["messages"]


@pytest.fixture
def loop_env(tmp_path: Path) -> Iterator[LoopEnv]:
    """Yield a fresh chat of ``user-a`` with the loop's neighbours scripted."""
    settings = make_settings(tmp_path, text_model="chat-model")
    engine = make_engine(settings.db_path)
    init_db(engine)
    today = StoreClock()
    store = ChatStore(engine, file_days=settings.file_days, notice_days=30, now=today)
    store.create_chat("user-a", id=CHAT)
    audit = RecordingAudit()
    clock = HandClock()
    yield LoopEnv(
        settings, store, FakeOpenAI(), FakeWorkbench(audit=audit), audit, clock, HandStop(clock), today, engine
    )
    engine.dispose()


def _calls(*arguments: str, name: str = "read_document") -> list[dict[str, Any]]:
    """Return one round's chunks calling a tool once per arguments."""
    return [call_chunk(i, f"call_{i}", name, raw) for i, raw in enumerate(arguments)]


@contextmanager
def _logged() -> Iterator[list[tuple[str, str]]]:
    """Collect what loguru logs at INFO and above, as its level and message."""
    lines: list[tuple[str, str]] = []
    sink = logger.add(lambda line: lines.append((line.record["level"].name, line.record["message"])), level="INFO")
    try:
        yield lines
    finally:
        logger.remove(sink)


def _steps(events: list[TurnEvent]) -> list[StepEvent]:
    return [e for e in events if isinstance(e, StepEvent)]


def _file(name: str, mime: str, size: int, *, id: str, preview: TablePreview | None = None) -> OutputFile:
    return OutputFile(id, f"{FOLDER}/out/{name}", name, mime, size, preview)


def _router_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(request=httpx2.Request("POST", "http://router.test/v1/chat/completions"))


def _then(effect: Callable[[], object], answer: ToolResult | ToolFailure) -> Callable[[], ToolResult | ToolFailure]:
    """Return a call's answer that first has an effect, as time passing or a stop while it runs."""

    def answered() -> ToolResult | ToolFailure:
        effect()
        return answer

    return answered


def _at(clock: HandClock, t: float) -> Callable[[], None]:
    def move() -> None:
        clock.t = t

    return move


def test_a_turn_reads_calls_and_answers(loop_env: LoopEnv) -> None:
    """A round asks for a tool, workbench runs it, the next round answers; the step's frames share one id."""
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42"), usage_chunk(900, 12, "served-model")])
    assert [type(e).__name__ for e in events] == ["StepEvent", "StepEvent", "TokenEvent"]
    running, done = _steps(events)
    assert (running.step.status, running.step.detail, running.step.tool) == ("running", "sales.xlsx", "read_document")
    assert (done.step.status, done.step.detail) == ("ok", "sales.xlsx")
    assert running.step.id == done.step.id and done.step.result == RESULT.text
    assert events[2] == TokenEvent("Summe: 42")
    assert loop_env.stored() == "Summe: 42"
    [sent] = loop_env.workbench.calls
    assert (sent.name, sent.arguments, sent.timeout_s) == ("read_document", {"path": f"{FOLDER}/sales.xlsx"}, 150.0)
    assert sent.call == CallFor("user-a", CHAT, {"X-Request-ID": "req-0001"})
    assert [m["role"] for m in loop_env.sent(2)] == ["system", "user", "assistant", "tool"]
    assert loop_env.sent(2)[2]["tool_calls"] == [
        {"id": "call_0", "type": "function", "function": {"name": "read_document", "arguments": READ_SALES}}
    ]
    stored = loop_env.store.chat_detail("user-a", CHAT).messages[-1].steps
    assert [(s.id, s.status, s.result) for s in stored] == [(done.step.id, "ok", RESULT.text)]


def test_a_call_marks_the_chat_before_it_is_sent(loop_env: LoopEnv) -> None:
    """While a call runs, the chat is already one that used workbench, so its delete asks workbench."""
    seen: list[set[str]] = []
    loop_env.workbench.answers = [_then(lambda: seen.append(loop_env.store.workbench_chats([CHAT])), RESULT)]
    assert loop_env.store.workbench_chats([CHAT]) == set()
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert seen == [{CHAT}]


def test_outputs_become_result_cards(loop_env: LoopEnv) -> None:
    """Each new output is a card: a small raster image inline, a table with its preview, the rest as files."""
    preview = TablePreview(("Monat", "Summe"), (("2026-01", "1200"),), 12, True)
    png = _file("plot.png", "image/png", 2048, id="a" * 32)
    outputs = (
        png,
        _file("sums.xlsx", XLSX, 48_213, id="b" * 32, preview=preview),
        _file("bericht.docx", DOCX, 9_000, id="c" * 32),
        _file("gross.png", "image/png", 11 * 1024 * 1024, id="d" * 32),
        png,
        _file("roh.csv", "text/csv", 300, id="e" * 32),
    )
    loop_env.workbench.answers = [ToolResult('{"stdout": ""}', outputs)]
    events = loop_env.run(_calls('{"code": "plot()"}', name="run_python"), [text_chunk("Fertig.")])
    cards = [e.result for e in events if isinstance(e, ResultEvent)]
    assert [c.kind for c in cards] == ["image", "table", "file", "file", "file"]
    assert [c.file_id for c in cards] == ["a" * 32, "b" * 32, "c" * 32, "d" * 32, "e" * 32]
    assert cards[1].preview is not None and cards[1].preview.rows == [["2026-01", "1200"]]
    assert [type(e).__name__ for e in events[:2]] == ["StepEvent", "StepEvent"]
    stored = loop_env.store.chat_detail("user-a", CHAT).messages[-1].results
    assert {r.id for r in stored} == {c.id for c in cards}


def test_the_cards_of_a_message_are_capped(loop_env: LoopEnv) -> None:
    """At most 20 cards per message, the last of all its calls' files; the model still reads every call's text."""
    outputs = tuple(_file(f"teil-{n}.docx", DOCX, 100, id=f"{n:032x}") for n in range(15))
    more = tuple(_file(f"mehr-{n}.pdf", "application/pdf", 100, id=f"{n + 100:032x}") for n in range(15))
    loop_env.workbench.answers = [ToolResult("erste", outputs), ToolResult("zweite", more)]
    events = loop_env.run(_calls('{"code": "a()"}', '{"code": "b()"}', name="run_python"), [text_chunk("Fertig.")])
    cards = [e.result.name for e in events if isinstance(e, ResultEvent)]
    assert cards == [*(f"teil-{n}.docx" for n in range(10, 15)), *(f"mehr-{n}.pdf" for n in range(15))]
    assert [m["content"] for m in loop_env.sent(2) if m["role"] == "tool"] == ["erste", "zweite"]


def _deck(n: int) -> OutputFile:
    """Return the nth version of a deck, a file of its own."""
    return _file(f"deck_{n}.pptx", PPTX, 170_000 + n, id=f"{n:032x}")


def _cards(loop_env: LoopEnv) -> list[str]:
    """Return the names of the answer's stored cards."""
    return [result.name for result in loop_env.store.chat_detail("user-a", CHAT).messages[-1].results]


def test_only_the_last_version_is_a_card_and_only_once_the_answer_ends(loop_env: LoopEnv) -> None:
    """A deck written three times: no card while the answer is at work, then the last one, after the text."""
    during: list[list[str]] = []
    loop_env.workbench.answers = [
        ToolResult("erste", (_deck(1),)),
        _then(lambda: during.append(_cards(loop_env)), ToolResult("zweite", (_deck(2),))),
        _then(lambda: during.append(_cards(loop_env)), ToolResult("dritte", (_deck(3),))),
    ]
    rounds = [_calls('{"title": "Bericht"}', name="write_presentation") for _ in range(3)]
    events = loop_env.run(*rounds, [text_chunk("Das Deck ist deck_3.pptx.")])
    assert during == [[], []]
    assert [type(e).__name__ for e in events[-2:]] == ["TokenEvent", "ResultEvent"]
    assert [e.result.name for e in events if isinstance(e, ResultEvent)] == _cards(loop_env) == ["deck_3.pptx"]
    # A download finds a file by its card: an earlier version has none.
    assert loop_env.store.find_file("user-a", CHAT, _deck(3).id) is not None
    assert loop_env.store.find_file("user-a", CHAT, _deck(1).id) is None


def test_the_cards_come_before_the_file_notices_and_the_error(loop_env: LoopEnv) -> None:
    """An answer that ends in the model error still gives the file its calls left, before the error."""
    loop_env.workbench.answers = [ToolResult("erste", (_deck(1),)), ToolResult("zweite", (_deck(2),))]
    rounds = [_calls('{"title": "Bericht"}', name="write_presentation") for _ in range(2)]
    events = loop_env.run(*rounds, _router_error())
    assert [type(e).__name__ for e in events[-2:]] == ["ResultEvent", "ErrorEvent"]
    assert _cards(loop_env) == ["deck_2.pptx"]


def test_a_stopped_answer_gives_the_file_it_had(loop_env: LoopEnv) -> None:
    """A stop while the second version is written: that version is the card, and no round follows."""
    loop_env.workbench.answers = [
        ToolResult("erste", (_deck(1),)),
        _then(loop_env.cancel.set, ToolResult("zweite", (_deck(2),))),
    ]
    rounds = [_calls('{"title": "Bericht"}', name="write_presentation") for _ in range(2)]
    events = loop_env.run(*rounds, [text_chunk("nie")])
    assert isinstance(events[-1], ResultEvent) and _cards(loop_env) == ["deck_2.pptx"]
    assert len(loop_env.fake.calls) == 2


def test_a_record_that_cannot_be_written_loses_no_file(loop_env: LoopEnv) -> None:
    """The turn ends on the failed record, raised as before; the file a call had written is a card all the same."""
    loop_env.workbench.answers = [_then(lambda: loop_env.audit.failing.add("model"), ToolResult("erste", (_deck(1),)))]
    with pytest.raises(AuditWriteError):
        loop_env.run(_calls('{"title": "Bericht"}', name="write_presentation"), [text_chunk("Fertig.")])
    assert _cards(loop_env) == ["deck_1.pptx"]


def test_two_charts_from_two_calls_are_two_cards(loop_env: LoopEnv) -> None:
    """Several files asked for are several results: each call's chart is a card when the answer ends."""
    loop_env.workbench.answers = [
        ToolResult("erste", (_file("diagramm1.png", "image/png", 2048, id="a" * 32),)),
        ToolResult("zweite", (_file("diagramm2.png", "image/png", 2048, id="b" * 32),)),
    ]
    rounds = [_calls('{"code": "plot()"}', name="run_python") for _ in range(2)]
    loop_env.run(*rounds, [text_chunk("Hier sind die beiden Diagramme.")])
    assert _cards(loop_env) == ["diagramm1.png", "diagramm2.png"]


def test_a_file_the_answer_names_at_its_end_is_a_result(loop_env: LoopEnv) -> None:
    """What the answer says after its last file was written names its results; what it said before does not."""
    q1, q2 = (_file(f"bericht_q{n}.docx", DOCX, 9_000, id=f"{n:032x}") for n in (1, 2))
    loop_env.workbench.answers = [ToolResult("erste", (q1,)), ToolResult("zweite", (q2,))]
    write = '{"title": "Bericht"}'
    narrated = [text_chunk("Ich schreibe bericht_q1.docx."), *_calls(write, name="write_document")]
    loop_env.run(narrated, _calls(write, name="write_document"), [text_chunk("Fertig.")])
    assert _cards(loop_env) == ["bericht_q2.docx"]
    loop_env.workbench.answers = [ToolResult("erste", (q1,)), ToolResult("zweite", (q2,))]
    closing = [text_chunk("Die Berichte: bericht_q1.docx und bericht_q2.docx.")]
    loop_env.run(_calls(write, name="write_document"), _calls(write, name="write_document"), closing)
    assert _cards(loop_env) == ["bericht_q1.docx", "bericht_q2.docx"]


def test_the_prompt_says_which_files_the_user_gets(loop_env: LoopEnv) -> None:
    """With tools, the prompt says that files are shown when the answer ends, and which."""
    loop_env.run([text_chunk("Hallo!")])
    assert RESULTS in loop_env.sent(1)[0]["content"]


def test_the_model_reads_workbenchs_text_and_never_a_preview(loop_env: LoopEnv) -> None:
    """The tool message is workbench's text; the preview goes to the card only."""
    preview = TablePreview(("month", "sum"), (("2026-01", "1200"),), 12, True)
    text = json.dumps({"path": f"{FOLDER}/out/sums.xlsx", "rows": 12, "outputs": [{"name": "sums.xlsx"}]})
    loop_env.workbench.answers = [ToolResult(text, (_file("sums.xlsx", XLSX, 48_213, id="b" * 32, preview=preview),))]
    loop_env.run(_calls('{"name": "sums.xlsx", "rows": []}', name="write_table"), [text_chunk("Fertig.")])
    assert loop_env.sent(2)[-1] == {"role": "tool", "tool_call_id": "call_0", "content": text}
    assert all("2026-01" not in json.dumps(call["messages"]) for call in loop_env.fake.calls)


def test_a_refused_call_is_an_error_step_the_model_reads(loop_env: LoopEnv) -> None:
    """Workbench's refusal is a step in error, and the model reads its token and text."""
    loop_env.workbench.answers = [ToolFailure("not_completed", "the code did not finish", True)]
    events = loop_env.run(_calls('{"code": "while True: pass"}', name="run_python"), [text_chunk("Das ging nicht.")])
    assert [s.step.status for s in _steps(events)] == ["running", "error"]
    assert loop_env.sent(2)[-1]["content"] == '{"error":"not_completed","detail":"the code did not finish"}'


def test_a_busy_workbench_is_tried_once_more(loop_env: LoopEnv) -> None:
    """A busy answer is disclosed and sent again after the pause; the second answer counts."""
    loop_env.workbench.answers = [ToolFailure("queue_full", "busy, retry later", True), RESULT]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert [s.step.status for s in _steps(events)] == ["running", "ok"]
    assert len(loop_env.workbench.calls) == 2 and loop_env.clock.t == BUSY_RETRY_S
    assert loop_env.audit.log == [
        "model:1:ok",
        "disclose:read_document:1:1",
        "disclose:read_document:1:2",
        "model:2:ok",
    ]
    assert loop_env.workbench.sent_after == ["disclose:read_document:1:1", "disclose:read_document:1:2"]


def test_a_workbench_busy_twice_tells_the_model_to_say_so(loop_env: LoopEnv) -> None:
    """A second busy answer ends the call: an error step, and the model reads the busy text."""
    loop_env.workbench.answers = [
        ToolFailure("wait_timeout", "busy, retry later", True),
        ToolFailure("executor_busy", "busy, retry later", True),
    ]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("workbench ist ausgelastet.")])
    assert [s.step.status for s in _steps(events)] == ["running", "error"]
    assert len(loop_env.workbench.calls) == 2
    assert loop_env.sent(2)[-1]["content"] == json.dumps(
        {"error": "executor_busy", "detail": BUSY_TEXT}, separators=(",", ":")
    )


def test_a_busy_retry_takes_what_is_left_of_the_wall(loop_env: LoopEnv) -> None:
    """With 151 s of the wall left, the retry after the pause goes with the 149 s left as its timeout."""
    busy = ToolFailure("queue_full", "busy, retry later", True)
    loop_env.workbench.answers = [_then(_at(loop_env.clock, 149.0), busy), RESULT]
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert [sent.timeout_s for sent in loop_env.workbench.calls] == [150.0, 149.0]


def test_a_busy_workbench_is_not_tried_again_without_the_time_for_it(loop_env: LoopEnv) -> None:
    """With 11 s of the wall left, 9 after the pause, below the 10 s a call needs: no retry is sent."""
    busy = ToolFailure("queue_full", "busy, retry later", True)
    loop_env.workbench.answers = [_then(_at(loop_env.clock, 289.0), busy)]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("Später.")])
    assert len(loop_env.workbench.calls) == 1 and loop_env.clock.t == 289.0
    assert [s.step.status for s in _steps(events)] == ["running", "error"]
    assert loop_env.audit.log == ["model:1:ok", "disclose:read_document:1:1", "model:2:ok"]


def test_a_stop_during_the_busy_pause_sends_nothing_more(loop_env: LoopEnv) -> None:
    """The pause ends at a stop: no retry, the step is kept, and no round follows."""
    busy = ToolFailure("queue_full", "busy, retry later", True)
    loop_env.workbench.answers = [_then(loop_env.cancel.set, busy)]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("nie")])
    assert len(loop_env.workbench.calls) == 1 and len(loop_env.fake.calls) == 1
    assert [s.step.status for s in _steps(events)] == ["running", "error"]


def test_unknown_tools_and_bad_arguments_never_reach_workbench(loop_env: LoopEnv) -> None:
    """A tool not offered, or arguments that are not an object, are refused to the model; workbench hears nothing."""
    chunks = [call_chunk(0, "call_a", "delete_everything", "{}"), call_chunk(1, "call_b", "read_document", "[1]")]
    events = loop_env.run(chunks, [text_chunk("Das kann ich nicht.")])
    assert loop_env.workbench.calls == [] and _steps(events) == []
    assistant, unknown, bad = loop_env.sent(2)[-3:]
    names = "fill_template, inspect_template, list_files, read_document, run_python, search_files, "
    names += "write_document, write_presentation, write_table"
    assert json.loads(unknown["content"]) == {
        "error": "unknown_tool",
        "detail": f"there is no tool named 'delete_everything'; the tools you can call are {names}.",
    }
    assert json.loads(bad["content"]) == {
        "error": "bad_arguments",
        "detail": "the arguments for read_document must be a JSON object.",
    }
    assert [c["function"]["arguments"] for c in assistant["tool_calls"]] == ["{}", "{}"]
    assert loop_env.audit.log == ["model:1:ok", "model:2:ok"]


def test_a_call_cut_at_the_length_limit_says_so(loop_env: LoopEnv) -> None:
    """A call the stream cut at the answer's length limit is not sent; the model reads that it was cut."""
    cut = [call_chunk(0, "call_0", "write_presentation", HALF_DECK), finish_chunk("length")]
    events = loop_env.run(cut, [text_chunk("Ich fasse mich kürzer.")])
    assert loop_env.workbench.calls == [] and _steps(events) == []
    assistant, answer = loop_env.sent(2)[-2:]
    assert json.loads(answer["content"]) == {"error": "cut_arguments", "detail": CUT_TEXT}
    assert [c["function"]["arguments"] for c in assistant["tool_calls"]] == ["{}"]
    assert loop_env.audit.log == ["model:1:ok", "model:2:ok"]
    first = loop_env.audit.rounds[0]
    assert first is not None and first.finish_reason == "length" and len(first.calls) == 1


@pytest.mark.parametrize(
    ("reasoning", "completion", "error"),
    [
        (False, MAX_ANSWER_TOKENS, "cut_arguments"),
        (True, REASONING_ANSWER_TOKENS, "cut_arguments"),
        (False, MAX_ANSWER_TOKENS - 1, "bad_arguments"),
        (True, MAX_ANSWER_TOKENS, "bad_arguments"),
    ],
    ids=["at-the-cap", "reasoning-at-its-cap", "below-the-cap", "reasoning-below-its-cap"],
)
def test_a_call_cut_at_the_cap_is_named_cut_when_vllm_says_tool_calls(
    loop_env: LoopEnv, reasoning: bool, completion: int, error: str
) -> None:
    """VLLM ends a round whose call's name streamed with ``tool_calls``, at the cap too: the usage tells the cut.

    The round's own cap counts: a reasoning round's is the larger, its thinking included.
    """
    chunks = [
        call_chunk(0, "call_0", "write_presentation", HALF_DECK),
        finish_chunk("tool_calls"),
        usage_chunk(900, completion, "served-model"),
    ]
    loop_env.run(chunks, [text_chunk("Ich fasse mich kürzer.")], reasoning=reasoning)
    assert loop_env.workbench.calls == []
    assert json.loads(loop_env.sent(2)[-1]["content"])["error"] == error


@pytest.mark.parametrize("ending", AT_THE_CAP.values(), ids=AT_THE_CAP.keys())
def test_a_whole_last_call_of_a_round_at_the_cap_still_runs(loop_env: LoopEnv, ending: list[Chunk]) -> None:
    """The cap reached right after a call's last brace leaves it whole: it is sent."""
    loop_env.workbench.answers = [RESULT]
    loop_env.run([call_chunk(0, "call_0", "read_document", READ_SALES), *ending], [text_chunk("Summe: 42")])
    assert [(c.name, c.arguments) for c in loop_env.workbench.calls] == [("read_document", json.loads(READ_SALES))]
    assert loop_env.audit.log == ["model:1:ok", "disclose:read_document:1:1", "model:2:ok"]


@pytest.mark.parametrize("raw", ["", " \n"], ids=["empty", "blank"])
@pytest.mark.parametrize("ending", AT_THE_CAP.values(), ids=AT_THE_CAP.keys())
def test_a_last_call_cut_right_after_its_name_is_named_cut(loop_env: LoopEnv, ending: list[Chunk], raw: str) -> None:
    """At the cap, a last call without arguments was cut after its name: it is refused as cut, never sent as ``{}``."""
    loop_env.run([call_chunk(0, "call_0", "write_presentation", raw), *ending], [text_chunk("Ich fasse mich kürzer.")])
    assert loop_env.workbench.calls == []
    assert json.loads(loop_env.sent(2)[-1]["content"]) == {"error": "cut_arguments", "detail": CUT_TEXT}


def test_a_call_without_arguments_below_the_cap_is_sent(loop_env: LoopEnv) -> None:
    """Below the cap, no arguments are no arguments: the call goes out with ``{}``."""
    loop_env.workbench.answers = [RESULT]
    chunks = [
        call_chunk(0, "call_0", "list_files", ""),
        finish_chunk("tool_calls"),
        usage_chunk(900, 40, "served-model"),
    ]
    loop_env.run(chunks, [text_chunk("Ok")])
    assert [(c.name, c.arguments) for c in loop_env.workbench.calls] == [("list_files", {})]


def test_only_the_last_call_of_a_round_cut_at_the_limit_is_named_cut(loop_env: LoopEnv) -> None:
    """An earlier call of that round was written whole and runs; one with bad arguments there is not called cut."""
    chunks = [
        call_chunk(0, "call_0", "read_document", READ_SALES),
        call_chunk(1, "call_1", "read_document", "[1]"),
        call_chunk(2, "call_2", "run_python", '{"code": "x = 1'),
        finish_chunk("length"),
    ]
    loop_env.workbench.answers = [RESULT]
    loop_env.run(chunks, [text_chunk("Ich fasse mich kürzer.")])
    assert [c.name for c in loop_env.workbench.calls] == ["read_document"]
    answers = loop_env.sent(2)[-3:]
    assert [json.loads(a["content"]).get("error") for a in answers] == [None, "bad_arguments", "cut_arguments"]


def test_a_round_that_ends_normally_keeps_bad_arguments_bad(loop_env: LoopEnv) -> None:
    """Without the length limit, and with no usage to show the cap, half-written arguments are the generic refusal."""
    loop_env.run(
        [call_chunk(0, "call_0", "run_python", '{"code": "x = 1'), finish_chunk("tool_calls")], [text_chunk("Ok")]
    )
    assert json.loads(loop_env.sent(2)[-1]["content"])["error"] == "bad_arguments"


def test_the_loop_sets_presentations_from_the_offered_tools(loop_env: LoopEnv) -> None:
    """Only a workbench that offers write_presentation gets the outline-first rule in the prompt."""
    loop_env.run([text_chunk("Hallo!")])
    system = loop_env.sent(1)[0]["content"]
    assert PRESENTATIONS in system and f"This chat's files are in {FOLDER};" in system
    without = tuple(tool for tool in contract_tools() if tool.name != "write_presentation")
    loop_env.run([text_chunk("Hallo!")], workbench=FakeWorkbench(tools=without, audit=loop_env.audit))
    assert "write_presentation" not in loop_env.fake.calls[-1]["messages"][0]["content"]


def test_a_call_id_the_record_cannot_hold_is_refused(loop_env: LoopEnv) -> None:
    """An id past 64 characters, or with other characters, never reaches workbench, the store or the audit.

    The call is refused as bad arguments, and the round is answered under an id the loop mints.
    """
    long_id, odd_id = "x" * 65, "call 1\nAnmerkung"
    chunks = [
        call_chunk(0, long_id, "read_document", READ_SALES),
        call_chunk(1, odd_id, "read_document", READ_SALES),
        call_chunk(2, "call_ok-1", "read_document", READ_SALES),
    ]
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run(chunks, [text_chunk("Summe: 42")])
    assert len(loop_env.workbench.calls) == 1 and len(_steps(events)) == 2
    assert loop_env.audit.log == ["model:1:ok", "disclose:read_document:1:1", "model:2:ok"]
    assistant, *answers = loop_env.sent(2)[-4:]
    ids = [call["id"] for call in assistant["tool_calls"]]
    assert ids[2] == "call_ok-1" and len(set(ids)) == 3
    assert all(re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", i) for i in ids)
    assert [answer["tool_call_id"] for answer in answers] == ids
    assert [json.loads(answer["content"]).get("error") for answer in answers[:2]] == ["bad_arguments"] * 2
    [turn], _ = loop_env.store.past_turns(CHAT, before_position=99)
    assert [call.call_id for calls in turn.rounds for call in calls] == ["call_ok-1"]


def test_a_call_id_with_dots_and_colons_is_kept(loop_env: LoopEnv) -> None:
    """Some models name a call ``functions.<tool>:<n>``: it is sent, stored and answered under that id."""
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run(
        [call_chunk(0, "functions.read_document:0", "read_document", READ_SALES)], [text_chunk("Summe: 42")]
    )
    assert len(loop_env.workbench.calls) == 1 and len(_steps(events)) == 2
    assistant, answer = loop_env.sent(2)[-2:]
    assert [c["id"] for c in assistant["tool_calls"]] == ["functions.read_document:0"]
    assert answer["tool_call_id"] == "functions.read_document:0"
    [turn], _ = loop_env.store.past_turns(CHAT, before_position=99)
    assert [call.call_id for calls in turn.rounds for call in calls] == ["functions.read_document:0"]


def test_at_most_four_calls_run_per_round(loop_env: LoopEnv) -> None:
    """The first four calls of a round run; the rest are refused, to be asked again in the next round."""
    loop_env.run(_calls(*[json.dumps({"path": f"{FOLDER}/teil-{n}.pdf"}) for n in range(6)]), [text_chunk("Fertig.")])
    assert [c.arguments["path"] for c in loop_env.workbench.calls] == [f"{FOLDER}/teil-{n}.pdf" for n in range(4)]
    refused = [json.loads(m["content"]) for m in loop_env.sent(2) if m["role"] == "tool"][4:]
    limit = "at most 4 tool calls run per round; call it again in your next round."
    assert refused == [{"error": "call_limit", "detail": limit}] * 2


def test_after_eight_rounds_the_model_must_answer(loop_env: LoopEnv) -> None:
    """Eight rounds may call tools; the ninth is offered none."""
    rounds: list[Round] = [_calls(READ_SALES) for _ in range(8)]
    loop_env.run(*rounds, [text_chunk("Summe: 42")])
    assert ["tools" in call for call in loop_env.fake.calls] == [True] * 8 + [False]
    assert len(loop_env.workbench.calls) == 8 and loop_env.stored() == "Summe: 42"


def test_a_round_offered_no_tools_ends_the_turn(loop_env: LoopEnv) -> None:
    """A round offered no tools is the last; a call it asks for anyway is not run, and the answer ends in an error."""
    rounds: list[Round] = [_calls(READ_SALES) for _ in range(9)]
    with _logged() as lines:
        events = loop_env.run(*rounds)
    assert len(loop_env.fake.calls) == 9 and len(loop_env.workbench.calls) == 8
    assert events[-1] == ErrorEvent("model", MODEL_ERROR)
    assert ("INFO", "Round 9 is offered no tools: round limit") in lines
    assert ("WARNING", "Round 9 ended the answer without a result: 0 characters, 1 calls not run") in lines


def test_the_tool_rounds_follow_the_setting(loop_env: LoopEnv) -> None:
    """GHOSTWRITER_MAX_TOOL_ROUNDS sets how many rounds may call tools."""
    loop_env.settings = dataclasses.replace(loop_env.settings, max_tool_rounds=2)
    loop_env.run(_calls(READ_SALES), _calls(READ_SALES), [text_chunk("Summe: 42")])
    assert ["tools" in call for call in loop_env.fake.calls] == [True, True, False]


def test_the_wall_follows_the_setting(loop_env: LoopEnv) -> None:
    """GHOSTWRITER_MESSAGE_WALL sets the wall: at 500 s of 600, a call is still sent, with the 100 s left."""
    loop_env.settings = dataclasses.replace(loop_env.settings, message_wall_s=600.0)
    loop_env.audit.on_model = lambda round: _at(loop_env.clock, 500.0)() if round == 1 else None
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert [call.timeout_s for call in loop_env.workbench.calls] == [100.0]


@pytest.mark.parametrize("last", [[], [text_chunk("  ")]], ids=["nothing", "blank"])
def test_a_last_round_without_text_is_an_error(loop_env: LoopEnv, last: list[Chunk]) -> None:
    """A turn whose last round says nothing ends with the model error, after what earlier rounds said."""
    with _logged() as lines:
        events = loop_env.run([text_chunk("Ich lese."), *_calls(READ_SALES)], last)
    assert events[-1] == ErrorEvent("model", MODEL_ERROR)
    assert loop_env.stored().startswith("Ich lese.")
    assert any(level == "WARNING" and "Round 2 ended the answer without a result" in line for level, line in lines)


def test_a_last_round_at_its_cap_without_text_is_an_answer_cut(loop_env: LoopEnv) -> None:
    """A last round that spent its cap and said nothing is told as answer_cut, not as an error too."""
    events = loop_env.run([usage_chunk(900, MAX_ANSWER_TOKENS, "served-model")])
    assert events == [NoticeEvent("answer_cut")]


def test_each_round_and_each_call_not_sent_is_logged(loop_env: LoopEnv) -> None:
    """Each round logs its end, time, calls and tokens, its prompt's too, counted and estimated; a refused call why."""
    with _logged() as lines:
        loop_env.run(
            [*_calls("[1]"), usage_chunk(900, 40, "served-model")],
            [text_chunk("Summe: 42"), usage_chunk(900, 12, "served-model")],
        )
    ended = [line for level, line in lines if level == "INFO" and line.startswith("Model round")]
    counted = r"; prompt 900 tokens, estimated (\d+)"
    first = re.fullmatch(r"Model round 1 ended at 0 s: None, 1 calls, 40 output tokens" + counted, ended[0])
    second = re.fullmatch(r"Model round 2 ended at 0 s: None, 0 calls, 12 output tokens" + counted, ended[1])
    assert first is not None and second is not None and len(ended) == 2
    # The estimate is of the request as it was fitted: the second round holds the first one's call and its result.
    assert 0 < int(first.group(1)) < int(second.group(1))
    assert ("INFO", "Call 1 of round 1 not sent: bad_arguments (read_document)") in lines


def test_tools_stop_at_the_wall_time(loop_env: LoopEnv) -> None:
    """At 295 s a call is refused unsent, and the next round is offered no tools."""
    loop_env.audit.on_model = lambda round: _at(loop_env.clock, 295.0)() if round == 1 else None
    events = loop_env.run(_calls(READ_SALES), [text_chunk("Keine Zeit mehr.")])
    assert loop_env.workbench.calls == [] and _steps(events) == []
    no_time = "not run: the time for tools in this answer is used up; answer with what you have."
    assert json.loads(loop_env.sent(2)[-1]["content"]) == {"error": "no_time", "detail": no_time}
    assert "tools" not in loop_env.fake.calls[1]


@pytest.mark.parametrize(("elapsed", "offered"), [(285.0, True), (295.0, False)])
def test_tools_are_offered_until_ten_seconds_before_the_wall(loop_env: LoopEnv, elapsed: float, offered: bool) -> None:
    """A round is offered tools while at least 10 s of the 300 s wall remain."""
    loop_env.workbench.answers = [_then(_at(loop_env.clock, elapsed), RESULT)]
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert ("tools" in loop_env.fake.calls[1]) is offered


@pytest.mark.parametrize(("elapsed", "timeout"), [(150.0, 150.0), (151.0, 149.0), (290.0, 10.0), (291.0, None)])
def test_a_call_takes_what_is_left_of_the_wall(loop_env: LoopEnv, elapsed: float, timeout: float | None) -> None:
    """A call goes while 10 s of the wall are left, its timeout cut to them; later, tools are withdrawn."""
    loop_env.audit.on_model = lambda round: _at(loop_env.clock, elapsed)() if round == 2 else None
    loop_env.run(_calls(READ_SALES), _calls(READ_SALES), [text_chunk("Summe: 42")])
    sent = [call.timeout_s for call in loop_env.workbench.calls]
    assert sent == ([150.0] if timeout is None else [150.0, timeout])
    assert ("tools" in loop_env.fake.calls[2]) is (timeout is not None)
    if timeout is None:
        assert json.loads(loop_env.sent(3)[-1]["content"])["error"] == "no_time"


def test_each_call_is_disclosed_before_it_is_sent(loop_env: LoopEnv) -> None:
    """The disclosure is written before workbench hears the call, and each round is recorded after it."""
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert loop_env.audit.log == ["model:1:ok", "disclose:read_document:1:1", "model:2:ok"]
    assert loop_env.workbench.sent_after == ["disclose:read_document:1:1"]
    first, second = loop_env.audit.rounds
    assert first is not None and [c.name for c in first.calls] == ["read_document"]
    assert second is not None and second.text == "Summe: 42"


def test_a_failed_disclosure_sends_nothing(loop_env: LoopEnv) -> None:
    """A disclosure that cannot be written stops the turn before workbench hears it; the text so far is kept."""
    loop_env.audit.failing.add("disclose")
    with pytest.raises(AuditWriteError):
        loop_env.run([text_chunk("Ich lese."), *_calls(READ_SALES)])
    assert loop_env.workbench.calls == [] and loop_env.stored() == "Ich lese."


def test_a_failed_model_record_ends_the_turn_and_keeps_the_text(loop_env: LoopEnv) -> None:
    """A round that cannot be recorded raises after the text is stored; no call follows."""
    loop_env.audit.failing.add("model")
    with pytest.raises(AuditWriteError):
        loop_env.run([text_chunk("Ich lese."), *_calls(READ_SALES)])
    assert loop_env.workbench.calls == [] and loop_env.stored() == "Ich lese."


def test_without_workbench_no_tool_is_offered(loop_env: LoopEnv) -> None:
    """With workbench off a chat still answers: no tools, the prompt says so, and no notice is told."""
    events = loop_env.run([text_chunk("Hallo!")], workbench=None)
    assert events == [TokenEvent("Hallo!")]
    assert "tools" not in loop_env.fake.calls[0]
    assert "You have no tools in this chat" in loop_env.sent(1)[0]["content"]
    assert UNREACHABLE not in loop_env.sent(1)[0]["content"]
    assert "/workspace/" not in loop_env.sent(1)[0]["content"]
    assert PAGING not in loop_env.sent(1)[0]["content"]
    assert loop_env.notices() == []


@pytest.mark.parametrize("vision", [False, True], ids=["blind", "seeing"])
def test_an_unreachable_workbench_is_told_before_the_text(loop_env: LoopEnv, vision: bool) -> None:
    """With workbench on but no listing: no tool, the prompt asks to send again, ``tools_unavailable`` comes first."""
    events = loop_env.run([text_chunk("Bitte später.")], workbench=FakeWorkbench(tools=()), vision=vision)
    assert events == [NoticeEvent("tools_unavailable"), TokenEvent("Bitte später.")]
    system = loop_env.sent(1)[0]["content"]
    assert UNREACHABLE in system and "You have no tools in this chat" not in system
    assert "/workspace/" not in system and PAGING not in system
    assert "tools" not in loop_env.fake.calls[0]
    assert loop_env.notices() == [{"code": "tools_unavailable"}]


def test_an_unreachable_workbench_tells_no_attachment_unread(loop_env: LoopEnv) -> None:
    """The cause is told, so an attachment no call could open is not told unread as well."""
    notes = (NOTES, stock_manifest(f"{FOLDER}/{NOTES}"))
    events = loop_env.run([text_chunk("Bitte später.")], workbench=FakeWorkbench(tools=()), attach=[notes])
    assert events == [NoticeEvent("tools_unavailable"), TokenEvent("Bitte später.")]
    assert loop_env.notices() == [{"code": "tools_unavailable"}]


@pytest.mark.parametrize("listed", [True, False], ids=["search_files listed", "search_files not listed"])
def test_the_search_rule_comes_with_search_files(loop_env: LoopEnv, listed: bool) -> None:
    """The prompt says to search a long document first only while workbench lists search_files."""
    tools = [tool for tool in contract_tools() if listed or tool.name != "search_files"]
    loop_env.run([text_chunk("Hallo!")], workbench=FakeWorkbench(tools=tools))
    assert (SEARCH in loop_env.sent(1)[0]["content"]) is listed


def test_with_workbench_the_prompt_names_the_chats_folder(loop_env: LoopEnv) -> None:
    """The prompt names this chat's folder and how to page a long document; discovery asks for this chat."""
    loop_env.run([text_chunk("Hallo!")])
    assert f"This chat's files are in {FOLDER};" in loop_env.sent(1)[0]["content"]
    assert PAGING in loop_env.sent(1)[0]["content"]
    assert loop_env.workbench.discoveries == [(CallFor("user-a", CHAT, {"X-Request-ID": "req-0001"}), False)]


@pytest.mark.parametrize(
    ("second", "tokens"),
    [
        (_router_error(), []),
        ([text_chunk("Ich rechne."), _router_error()], [TokenEvent("\n\n"), TokenEvent("Ich rechne.")]),
    ],
)
def test_a_model_failure_ends_with_an_error_event(loop_env: LoopEnv, second: Round, tokens: list[TokenEvent]) -> None:
    """A refused or broken round ends the turn with the model error; what was shown is kept."""
    events = loop_env.run([text_chunk("Ich lese."), *_calls(READ_SALES)], second)
    assert events[-1] == ErrorEvent("model", "The model did not answer.")
    assert [e for e in events if isinstance(e, TokenEvent)] == [TokenEvent("Ich lese."), *tokens]
    assert loop_env.audit.log[-1] == "model:2:error" and loop_env.audit.rounds[-1] is None
    assert loop_env.stored() == "".join(t.text for t in [TokenEvent("Ich lese."), *tokens])


def test_an_unexpected_failure_ends_with_an_internal_error_and_keeps_the_text(loop_env: LoopEnv) -> None:
    """Anything else that breaks a turn is an internal error event; the loop raises nothing but the audit's error."""

    def broken() -> ToolResult:
        raise RuntimeError("synthetic fault")

    loop_env.workbench.answers = [broken]
    events = loop_env.run([text_chunk("Ich lese."), *_calls(READ_SALES)])
    assert isinstance(events[-1], ErrorEvent) and events[-1].code == "internal"
    assert "synthetic" not in events[-1].message and loop_env.stored() == "Ich lese."


def test_a_stop_ends_the_turn_after_the_call_in_flight(loop_env: LoopEnv) -> None:
    """A stop while a call runs keeps that call's step; no further call and no further round runs."""
    loop_env.workbench.answers = [_then(loop_env.cancel.set, RESULT)]
    events = loop_env.run(_calls(READ_SALES, json.dumps({"path": f"{FOLDER}/b.pdf"})), [text_chunk("nie")])
    assert len(loop_env.workbench.calls) == 1 and len(loop_env.fake.calls) == 1
    assert [s.step.status for s in _steps(events)] == ["running", "ok"]
    assert [s.status for s in loop_env.store.chat_detail("user-a", CHAT).messages[-1].steps] == ["ok"]


def test_a_round_that_breaks_after_a_stop_ends_the_turn_as_stopped(loop_env: LoopEnv) -> None:
    """A stalled round that fails once the stop is set is no model error; it is recorded as a failed round."""

    def stalled() -> Chunk:
        loop_env.cancel.set()
        raise _router_error()

    events = loop_env.run([text_chunk("Ich lese."), stalled])
    assert events == [TokenEvent("Ich lese.")]
    assert loop_env.audit.log == ["model:1:error"] and loop_env.stored() == "Ich lese."


def test_no_round_starts_once_the_turn_is_stopped(loop_env: LoopEnv) -> None:
    """A stop that came first sends nothing to the model; the answer stays empty."""
    loop_env.cancel.set()
    assert loop_env.run([text_chunk("nie")]) == []
    assert loop_env.fake.calls == [] and loop_env.stored() == ""
    assert loop_env.workbench.discoveries == []


def test_the_stored_answer_is_what_was_streamed(loop_env: LoopEnv) -> None:
    """Texts of two rounds are joined by a blank line, as streamed; the stored answer is exactly that."""
    events = loop_env.run([text_chunk("Ich lese."), *_calls(READ_SALES)], [text_chunk("Fertig.")])
    tokens = [e.text for e in events if isinstance(e, TokenEvent)]
    assert tokens == ["Ich lese.", "\n\n", "Fertig."]
    assert loop_env.stored() == "Ich lese.\n\nFertig."
    assert loop_env.sent(2)[2] == {
        "role": "assistant",
        "content": "Ich lese.",
        "tool_calls": [
            {"id": "call_0", "type": "function", "function": {"name": "read_document", "arguments": READ_SALES}}
        ],
    }


def test_a_follow_up_reads_the_earlier_turn_with_its_tool_results(loop_env: LoopEnv) -> None:
    """The next message replays the earlier question, its call and result, and its answer."""
    loop_env.workbench.answers = [RESULT]
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    loop_env.run([text_chunk("Im Vorjahr: 40")], content="Und im Vorjahr?")
    sent = loop_env.sent(3)
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert sent[3] == {"role": "tool", "tool_call_id": "call_0", "content": RESULT.text}
    assert (sent[4]["content"], sent[5]["content"]) == ("Summe: 42", "Und im Vorjahr?")


def test_a_reasoning_message_writing_long_documents_stays_within_its_budget(loop_env: LoopEnv) -> None:
    """Three rounds each writing a document of 30 000 characters: every round's prompt fits 26 000."""
    rounds: list[Round] = []
    for n in range(3):
        markdown = f"# Fassung {n}\n" + "Absatz. " * 3_750
        rounds.append(_calls(json.dumps({"name": f"bericht-{n}.docx", "markdown": markdown}), name="write_document"))
    loop_env.run(*rounds, [text_chunk("Der Bericht steht.")], reasoning=True)
    assert len(loop_env.fake.calls) == 4 and len(loop_env.workbench.calls) == 3
    for call in loop_env.fake.calls:
        assert estimate_tokens(call["messages"]) + estimate_tokens(call["tools"]) <= REASONING_PROMPT_TOKENS
    written = [m["tool_calls"][0]["function"]["arguments"] for m in loop_env.sent(4) if m.get("tool_calls")]
    assert [json.loads(arguments)["name"] for arguments in written] == [f"bericht-{n}.docx" for n in range(3)]
    assert len(written[0]) <= 2_000 and len(written[2]) > 30_000


def test_arguments_that_cannot_be_encoded_are_refused(loop_env: LoopEnv) -> None:
    """An unpaired surrogate in the arguments is refused unsent and unstored; the chat still opens and goes on."""
    events = loop_env.run(_calls('{"path": "a\\ud800.pdf"}'), [text_chunk("Das ging nicht.")])
    assert loop_env.workbench.calls == [] and _steps(events) == []
    assistant, refused = loop_env.sent(2)[-2:]
    assert assistant["tool_calls"][0]["function"]["arguments"] == "{}"
    assert json.loads(refused["content"])["error"] == "bad_arguments"
    loop_env.store.chat_detail("user-a", CHAT).model_dump_json()
    loop_env.run([text_chunk("Gern.")], content="Dann lies sales.xlsx")
    assert len(loop_env.fake.calls) == 3
    for call in loop_env.fake.calls:
        json.dumps(call["messages"], ensure_ascii=False).encode("utf-8")


def test_lone_surrogates_from_the_stream_are_replaced(loop_env: LoopEnv) -> None:
    """A stray surrogate in a text delta, a call's id or its name becomes U+FFFD; the next round still goes out.

    An id holding U+FFFD is no id the record takes: that call is refused and answered under one the loop mints.
    """
    loop_env.workbench.answers = [RESULT]
    first = [
        text_chunk("Ich lese\ud800."),
        call_chunk(0, "call_\udc00", "read_document", READ_SALES),
        call_chunk(1, "call_1", "read\ud800", "{}"),
    ]
    events = loop_env.run(first, [text_chunk("Summe: 42, Größe ✓ 😀")])
    tokens = [e.text for e in events if isinstance(e, TokenEvent)]
    assert tokens == ["Ich lese\ufffd.", "\n\n", "Summe: 42, Größe ✓ 😀"]
    assert loop_env.stored() == "".join(tokens)
    assert len(loop_env.fake.calls) == 2 and loop_env.workbench.calls == []
    sent = loop_env.sent(2)
    minted, kept = (c["id"] for c in sent[2]["tool_calls"])
    assert re.fullmatch(r"call_[0-9a-f]{32}", minted) and kept == "call_1"
    assert [m["tool_call_id"] for m in sent[3:]] == [minted, kept]
    assert sent[2]["tool_calls"][1]["function"]["name"] == "read\ufffd"
    json.dumps(sent, ensure_ascii=False).encode("utf-8")
    loop_env.store.chat_detail("user-a", CHAT).model_dump_json()


def test_a_fault_while_building_the_context_is_an_internal_error(
    loop_env: LoopEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A round whose messages cannot be built never reaches the router and is no model error."""

    def broken(*args: object, **kwargs: object) -> list[dict[str, Any]]:
        raise ValueError("synthetic fault")

    monkeypatch.setattr("ghostwriter.agent.loop.fit", broken)
    events = loop_env.run([text_chunk("nie")])
    assert events == [ErrorEvent("internal", "The answer could not be finished.")]
    assert loop_env.fake.calls == [] and loop_env.audit.log == []


def test_a_reasoning_message_reasons_in_every_round_within_its_budget(loop_env: LoopEnv) -> None:
    """Every round of a reasoning message asks for thinking and a longer answer, and its prompt fits 26_000."""
    for n in range(30):
        loop_env.store.add_user_message("user-a", CHAT, f"{n}: " + "Größe " * 700, [])
        loop_env.store.finish_assistant_message(loop_env.store.start_assistant_message(CHAT), "Übersicht " * 400)
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")], reasoning=True)
    for call in loop_env.fake.calls:
        assert call["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
        assert call["max_tokens"] == 12_000
        assert estimate_tokens(call["messages"]) + estimate_tokens(call["tools"]) <= REASONING_PROMPT_TOKENS
    reasoned = len(loop_env.sent(1))
    loop_env.run([text_chunk("Gut.")], content="Danke")
    plain = loop_env.fake.calls[-1]
    assert plain["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}} and plain["max_tokens"] == 4000
    assert REASONING_PROMPT_TOKENS < estimate_tokens(plain["messages"]) + estimate_tokens(plain["tools"])
    assert estimate_tokens(plain["messages"]) + estimate_tokens(plain["tools"]) <= PROMPT_TOKENS
    assert len(plain["messages"]) > reasoned


@pytest.mark.parametrize("reasoning", [False, True])
def test_a_smaller_context_fits_every_round_to_what_it_leaves(loop_env: LoopEnv, reasoning: bool) -> None:
    """At a context of 24 576 a long chat's rounds still replay earlier turns, within that context's budget."""
    loop_env.settings = dataclasses.replace(loop_env.settings, context_tokens=24_576)
    for n in range(30):
        loop_env.store.add_user_message("user-a", CHAT, f"{n}: " + "Größe " * 700, [])
        loop_env.store.finish_assistant_message(loop_env.store.start_assistant_message(CHAT), "Übersicht " * 400)
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")], reasoning=reasoning)
    budget = prompt_tokens(24_576, reasoning=reasoning)
    for call in loop_env.fake.calls:
        assert estimate_tokens(call["messages"]) + estimate_tokens(call["tools"]) <= budget
    assert len(loop_env.sent(1)) > 3


# --- notices: a chat trimmed in the first round, an answer cut at its cap -----


def _questions(messages: list[dict[str, Any]]) -> int:
    """Return how many user messages a round sent, the current question included."""
    return sum(message["role"] == "user" for message in messages)


def test_a_trimmed_chat_is_told_once_in_the_first_round(loop_env: LoopEnv) -> None:
    """Earlier turns the first round leaves out are told before any text; a later round's trim is not told again."""
    for n in range(30):
        loop_env.store.add_user_message("user-a", CHAT, f"{n}: " + "Größe " * 700, [])
        loop_env.store.finish_assistant_message(loop_env.store.start_assistant_message(CHAT), "Übersicht " * 400)
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert [e for e in events if isinstance(e, NoticeEvent)] == [NoticeEvent("context_trimmed")]
    first_token = next(i for i, e in enumerate(events) if isinstance(e, TokenEvent))
    assert events.index(NoticeEvent("context_trimmed")) < first_token
    assert events[0] == NoticeEvent("context_trimmed")
    assert len(loop_env.fake.calls) == 2
    assert all(_questions(loop_env.sent(n)) < 31 for n in (1, 2))


def test_no_trim_notice_when_every_turn_fits(loop_env: LoopEnv) -> None:
    """A chat whose earlier turns all fit is told nothing."""
    for n in range(3):
        loop_env.store.add_user_message("user-a", CHAT, f"Frage {n}", [])
        loop_env.store.finish_assistant_message(loop_env.store.start_assistant_message(CHAT), f"Antwort {n}")
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert not any(isinstance(e, NoticeEvent) for e in events)
    assert _questions(loop_env.sent(1)) == 4


@pytest.mark.parametrize(
    "ending",
    [[finish_chunk("length")], [usage_chunk(900, MAX_ANSWER_TOKENS, "served-model")]],
    ids=["length", "usage"],
)
def test_an_answer_cut_at_the_cap_says_so(loop_env: LoopEnv, ending: list[Chunk]) -> None:
    """The last round, one without calls, ending at the cap is an answer cut: the user is told after its text."""
    events = loop_env.run([text_chunk("Kapitel 1 …"), *ending])
    assert events == [TokenEvent("Kapitel 1 …"), NoticeEvent("answer_cut")]
    assert loop_env.stored() == "Kapitel 1 …"


@pytest.mark.parametrize(
    ("completion", "told"),
    [(4_000, []), (12_000, [NoticeEvent("answer_cut")])],
    ids=["at-the-plain-cap", "at-its-own-cap"],
)
def test_a_reasoning_answer_is_cut_at_its_own_cap(loop_env: LoopEnv, completion: int, told: list[NoticeEvent]) -> None:
    """A reasoning answer has the larger cap, its thinking included: 4,000 tokens out is no cut there."""
    events = loop_env.run([text_chunk("Kapitel 1 …"), usage_chunk(900, completion, "served-model")], reasoning=True)
    assert [e for e in events if isinstance(e, NoticeEvent)] == told


@pytest.mark.parametrize("ending", AT_THE_CAP.values(), ids=AT_THE_CAP.keys())
def test_a_tool_round_at_the_cap_is_no_answer_cut(loop_env: LoopEnv, ending: list[Chunk]) -> None:
    """A round with calls at the cap goes on to the next round; only the last round's cap is the answer's."""
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run(
        [call_chunk(0, "call_0", "read_document", READ_SALES), *ending],
        [text_chunk("Summe: 42"), usage_chunk(900, 12, "served-model")],
    )
    assert not any(isinstance(e, NoticeEvent) for e in events) and len(loop_env.fake.calls) == 2


def test_a_stopped_round_is_not_cut(loop_env: LoopEnv) -> None:
    """A round the stop ended says nothing of the cap, though its finish reason came in before the stop."""

    def stop() -> Chunk:
        loop_env.cancel.set()
        return usage_chunk(900, MAX_ANSWER_TOKENS, "served-model")

    events = loop_env.run([text_chunk("Kapitel 1 …"), finish_chunk("length"), stop])
    assert events == [TokenEvent("Kapitel 1 …")]
    stopped = loop_env.audit.rounds[0]
    assert stopped is not None and stopped.stopped and stopped.finish_reason == "length"


def _long_turns(env: LoopEnv, turns: int) -> None:
    """Store earlier turns of about 3,000 tokens each."""
    for n in range(turns):
        env.store.add_user_message("user-a", CHAT, f"{n}: " + "Größe " * 1_000, [])
        env.store.finish_assistant_message(env.store.start_assistant_message(CHAT), "Übersicht " * 300)


def test_no_trim_notice_when_the_turns_fit_once_the_pictures_are_dropped(loop_env: LoopEnv) -> None:
    """A first round trimmed for its picture alone, refused for it, goes again with every turn: no trim is told.

    The trim told is the one of the request the router took, never of one it refused.
    """
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=10_000)
    _long_turns(loop_env, 8)
    events = loop_env.run(_refused(), [text_chunk("Ohne Bild.")], vision=True, attach=[_photo()])
    assert events == [NoticeEvent("images_dropped"), TokenEvent("Ohne Bild.")]
    assert _questions(loop_env.sent(1)) < 9
    assert _questions(loop_env.sent(2)) == 9


def test_a_chat_still_trimmed_without_its_pictures_is_told_once(loop_env: LoopEnv) -> None:
    """A first round that leaves turns out without its picture too tells the trim once, as the retry streams."""
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=10_000)
    _long_turns(loop_env, 30)
    events = loop_env.run(_refused(), [text_chunk("Ohne Bild.")], vision=True, attach=[_photo()])
    assert events == [NoticeEvent("images_dropped"), NoticeEvent("context_trimmed"), TokenEvent("Ohne Bild.")]
    assert _questions(loop_env.sent(2)) < 31


# --- the estimate of the next prompt, left with every answer -----


def _estimate_after(env: LoopEnv, *, images: ImageBudget | None = None) -> int:
    """Return the estimate of the prompt that follows the last answer, from what its last round sent.

    Args:
        env: The chat the last turn ran in.
        images: What an image costs when the turn saw, which counts the earlier turns' pictures and reads their lines
            as a turn that sees does; ``None`` for a turn that did not.

    Returns:
        The tokens of the last round's system prompt and tools with the chat's turns, the last answer included.
    """
    call = env.fake.calls[-1]
    past, _ = env.store.past_turns(CHAT, before_position=10**6, seen=images is not None)
    return next_prompt_tokens(call["messages"][0]["content"], call.get("tools", []), past, images=images)


def _stored_estimate(env: LoopEnv) -> int | None:
    return env.store.chat_detail("user-a", CHAT).messages[-1].context_estimate


def test_every_answer_leaves_its_estimate(loop_env: LoopEnv) -> None:
    """The stored estimate is what the next prompt starts with: the system prompt, the tools, every turn replayed.

    The answer just finished is among the turns, tool calls and all; the outcome carries the same number.
    """
    loop_env.workbench.answers = [RESULT]
    outcome = TurnOutcome()
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42"), usage_chunk(900, 12, "served-model")], outcome=outcome)
    assert len(loop_env.fake.calls) == 2 and loop_env.fake.calls[-1]["tools"]
    stored = _stored_estimate(loop_env)
    assert stored == _estimate_after(loop_env) and stored is not None and stored > 0
    assert outcome.context_estimate == stored
    again = TurnOutcome()
    loop_env.run([text_chunk("Und noch eine.")], outcome=again)
    assert again.context_estimate == _stored_estimate(loop_env) == _estimate_after(loop_env)
    assert again.context_estimate is not None and again.context_estimate > stored


def test_an_answer_without_tools_leaves_its_estimate_too(loop_env: LoopEnv) -> None:
    """With workbench off there is no tool to count; the estimate is the prompt without any."""
    loop_env.run([text_chunk("Hallo!")], workbench=None)
    assert "tools" not in loop_env.fake.calls[-1]
    assert _stored_estimate(loop_env) == _estimate_after(loop_env)


def test_a_finished_turn_matches_what_the_loop_stored(loop_env: LoopEnv) -> None:
    """The turn as the loop holds it, finished, is the turn the store replays: the estimate counts the same."""
    loop_env.workbench.answers = [RESULT]
    loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    [stored, *_] = loop_env.store.past_turns(CHAT, before_position=10**6)
    current = loop_env.sent(2)[1:]
    assert [m["role"] for m in current] == ["user", "assistant", "tool"]
    assert bare(stored[-1]) == finished_turn("Summe der Spalte B", (), current, "Summe: 42")
    assert len(stored[-1].rounds) == 1


def test_a_picture_counts_as_its_note_when_the_turn_saw(loop_env: LoopEnv) -> None:
    """A turn that saw its picture estimates the next prompt with the picture's note, as its base form sends it."""
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=280)
    loop_env.run([text_chunk("Ein Hafen.")], content="Was zeigt das Bild?", vision=True, attach=[_photo()])
    images = ImageBudget(280, loop_env.settings.max_images)
    counted = _estimate_after(loop_env, images=images)
    assert _stored_estimate(loop_env) == counted
    past, _ = loop_env.store.past_turns(CHAT, before_position=10**6, seen=True)
    call = loop_env.fake.calls[-1]
    without_note = next_prompt_tokens(call["messages"][0]["content"], call["tools"], past)
    assert without_note < counted < without_note + 280


def test_after_a_refusal_the_estimate_is_of_the_offer_without_sight(loop_env: LoopEnv) -> None:
    """A turn whose images were refused goes on as without sight: the next prompt is counted from that offer."""
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=280)
    events = loop_env.run(_refused(), [text_chunk("Ohne Bild.")], vision=True, attach=[_photo()])
    assert events == [NoticeEvent("images_dropped"), TokenEvent("Ohne Bild.")]
    seeing, blind = loop_env.fake.calls
    assert "view_file" in _tool_names(seeing) and "view_file" not in _tool_names(blind)
    images = ImageBudget(280, loop_env.settings.max_images)
    assert _stored_estimate(loop_env) == _estimate_after(loop_env, images=images)
    past, _ = loop_env.store.past_turns(CHAT, before_position=10**6, seen=True)
    first = next_prompt_tokens(seeing["messages"][0]["content"], seeing["tools"], past, images=images)
    assert _stored_estimate(loop_env) != first


def test_a_stopped_or_failed_answer_still_leaves_its_estimate(loop_env: LoopEnv) -> None:
    """However the turn ends, what it did is in the chat, and so is the estimate of the prompt after it."""

    def stop() -> Chunk:
        loop_env.cancel.set()
        return usage_chunk(900, 12, "served-model")

    outcome = TurnOutcome()
    loop_env.run([text_chunk("Ich lese"), stop], outcome=outcome)
    assert loop_env.stored() == "Ich lese"
    stopped = _stored_estimate(loop_env)
    assert stopped == _estimate_after(loop_env) == outcome.context_estimate and stopped is not None
    loop_env.cancel.clear()
    failed = TurnOutcome()
    events = loop_env.run(_router_error(), outcome=failed)
    assert events == [ErrorEvent("model", "The model did not answer.")]
    estimate = _stored_estimate(loop_env)
    assert estimate == _estimate_after(loop_env) == failed.context_estimate
    assert estimate is not None and stopped is not None and estimate > stopped


def test_an_answer_ended_by_a_context_refusal_leaves_its_estimate(loop_env: LoopEnv) -> None:
    """A chat the router found too long still shows how long it is: the estimate is not capped at the budget."""
    refused = _context_refused("synthetic router: maximum context exceeded")
    events = loop_env.run(refused)
    assert [type(e).__name__ for e in events] == ["ErrorEvent"]
    assert _stored_estimate(loop_env) == _estimate_after(loop_env)


def test_a_turn_stopped_before_it_began_has_no_estimate(loop_env: LoopEnv) -> None:
    """Nothing was asked of the model, no offer was made: there is no estimate to store, and the outcome says so."""
    loop_env.cancel.set()
    outcome = TurnOutcome(context_estimate=5)
    assert loop_env.run([text_chunk("nie")], outcome=outcome) == []
    assert loop_env.stored() == "" and _stored_estimate(loop_env) is None and outcome.context_estimate is None


def test_a_chat_over_the_budget_is_estimated_whole(loop_env: LoopEnv) -> None:
    """Earlier turns the round left out still count: the estimate is of the whole chat, over the prompt budget."""
    _long_turns(loop_env, 30)
    events = loop_env.run([text_chunk("Summe: 42")])
    assert events == [NoticeEvent("context_trimmed"), TokenEvent("Summe: 42")]
    estimate = _stored_estimate(loop_env)
    assert estimate == _estimate_after(loop_env) and estimate is not None
    assert estimate > PROMPT_TOKENS > estimate_tokens(loop_env.sent(1))


def test_an_estimate_that_fails_is_none(
    loop_env: LoopEnv, monkeypatch: pytest.MonkeyPatch, loguru_caplog: pytest.LogCaptureFixture
) -> None:
    """A failed estimate stores none, says so once by its type, and leaves the answer and its events as they are."""

    def broken(*args: object, **kwargs: object) -> int:
        raise ZeroDivisionError("synthetic: no estimate")

    monkeypatch.setattr("ghostwriter.agent.loop.next_prompt_tokens", broken)
    outcome = TurnOutcome(context_estimate=7)
    events = loop_env.run([text_chunk("Summe: 42")], outcome=outcome)
    assert events == [TokenEvent("Summe: 42")]
    assert loop_env.stored() == "Summe: 42" and _stored_estimate(loop_env) is None
    assert outcome.context_estimate is None
    warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "ZeroDivisionError" in warnings[0]
    assert "synthetic" not in loguru_caplog.text


# --- images: attached pictures, tool images, strips, the cap and a refusal -----


def _page(n: int, *, width: int = 1131, height: int = 1600, data: bytes = TINY_JPEG) -> ToolImage:
    """Return page ``n`` of the scan, as a tool shows it."""
    return ToolImage(f"quay-scan.pdf, page {n}", width, height, "image/jpeg", data)


def _shown(*pages: ToolImage) -> ToolResult:
    """Return a tool's answer that shows ``pages``."""
    return ToolResult(json.dumps({"path": SCAN_PATH, "shown": len(pages)}), (), pages)


def _url(data: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


def _photo(width: int = 64, height: int = 48, *, name: str = PHOTO) -> tuple[str, dict[str, Any]]:
    """Return a photo as it is attached: its name, and its manifest of one rendition of that size."""
    manifest = stock_manifest(f"{FOLDER}/{name}")
    return name, {**manifest, "renditions": [{**manifest["renditions"][0], "width": width, "height": height}]}


def _content(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message["content"]
    return content if isinstance(content, list) else []


def _image_urls(messages: list[dict[str, Any]]) -> list[str]:
    """Return the data URLs of messages, in order."""
    return [p["image_url"]["url"] for m in messages for p in _content(m) if p.get("type") == "image_url"]


def _labelled(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Return each image's label text and its data URL, in order."""
    parts = [part for message in messages for part in _content(message)]
    return [(a["text"], b["image_url"]["url"]) for a, b in itertools.pairwise(parts) if b.get("type") == "image_url"]


def _tool_names(call: dict[str, Any]) -> list[str]:
    """Return the names of the tools a model call offered."""
    return [tool["function"]["name"] for tool in call.get("tools", [])]


def _read_document_told(call: dict[str, Any]) -> str:
    """Return what a model call was told of ``read_document``."""
    return next(t["function"]["description"] for t in call["tools"] if t["function"]["name"] == "read_document")


#: What a call that takes images is told of ``read_document``: its pages without text come back as images.
READ_DOCUMENT_IMAGES = CONTRACT_TOOLS["read_document"][0]


def _refused() -> openai.BadRequestError:
    """Return the router's refusal of a request with images."""
    request = httpx2.Request("POST", "http://router.test/v1/chat/completions")
    return openai.BadRequestError("image refused", response=httpx2.Response(400, request=request), body=None)


def _context_refused(text: str, *, status: int = 400, body: object = None) -> openai.APIStatusError:
    """Return the router's refusal of a request, with ``text`` as its message, for the status ``status``."""
    request = httpx2.Request("POST", "http://router.test/v1/chat/completions")
    response = httpx2.Response(status, request=request)
    if status == 400:
        return openai.BadRequestError(text, response=response, body=body)
    if status == 422:
        return openai.UnprocessableEntityError(text, response=response, body=body)
    return openai.APIStatusError(text, response=response, body=body)


def _failed_otherwise() -> dict[str, Callable[[], Round]]:
    request = httpx2.Request("POST", "http://router.test/v1/chat/completions")
    return {
        "server-error": lambda: openai.InternalServerError(
            "router down", response=httpx2.Response(500, request=request), body=None
        ),
        "after-text": lambda: [text_chunk("Ich sehe"), _refused()],
        "unreachable": _router_error,
    }


def test_an_attached_image_goes_into_the_users_message(loop_env: LoopEnv) -> None:
    """The question carries its text, then the picture's label and its data URL; its rendition is fetched once.

    view_file is offered, and no tool's schema shows ``strips``; the cached discovery keeps it.
    """
    events = loop_env.run([text_chunk("Ein Hafen.")], content="Was zeigt das Bild?", vision=True, attach=[_photo()])
    assert events == [TokenEvent("Ein Hafen.")]
    text, label, image = loop_env.sent(1)[-1]["content"]
    assert text["type"] == "text" and text["text"].startswith("Was zeigt das Bild?\n")
    assert f"[Attached: {PHOTO} ({PHOTO_PATH}, 4096 bytes; image 64{TIMES}48)]" in text["text"]
    assert label == {"type": "text", "text": f"[Image: {PHOTO}]"}
    assert image == {"type": "image_url", "image_url": {"url": JPEG_URL}}
    assert loop_env.workbench.fetched == [(RenditionRequest(PHOTO_PATH, n=1, strips=1, strip=1),)]
    assert loop_env.audit.images == [1]
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in loop_env.fake.calls[0]["tools"]}
    assert "view_file" in schemas
    for name in ("view_file", "read_document"):
        assert "strips" not in schemas[name]["properties"] and "strips" not in schemas[name]["required"]
    discovery = loop_env.workbench.discovery
    assert discovery is not None
    cached = {tool.name: tool.input_schema for tool in discovery.tools}
    assert "strips" in cached["read_document"]["properties"] and "strips" in cached["read_document"]["required"]


def test_a_fixed_image_cost_sends_two_strips_of_a_large_image(loop_env: LoopEnv) -> None:
    """At a fixed cost, a picture longer than 1024 pixels goes as two strips, each labelled and fetched."""
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=280)
    loop_env.run([text_chunk("Ein Hafen.")], vision=True, attach=[_photo(2048, 1536)])
    assert loop_env.sent(1)[-1]["content"][1:] == [
        {"type": "text", "text": f"[Image: {PHOTO}, strip 1 of 2]"},
        {"type": "image_url", "image_url": {"url": JPEG_URL}},
        {"type": "text", "text": f"[Image: {PHOTO}, strip 2 of 2]"},
        {"type": "image_url", "image_url": {"url": JPEG_URL}},
    ]
    assert loop_env.workbench.fetched == [
        (RenditionRequest(PHOTO_PATH, n=1, strips=2, strip=1), RenditionRequest(PHOTO_PATH, n=1, strips=2, strip=2))
    ]
    assert loop_env.audit.images == [2]


def test_tool_images_follow_the_tool_messages_in_one_user_message(loop_env: LoopEnv) -> None:
    """A round's images go in one user message after its tool messages: per call its legend, then its images.

    Each tool message names how many images were returned; the stored steps hold that same text, never the bytes.
    """
    loop_env.workbench.answers = [_shown(_page(1), _page(2)), _shown(_page(3))]
    first = [call_chunk(0, "call_0", "view_file", VIEW_SCAN), call_chunk(1, "call_1", "read_document", VIEW_SCAN)]
    loop_env.run(first, [text_chunk("Drei Seiten.")], vision=True)
    sent = loop_env.sent(2)
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "tool", "user"]
    image = {"type": "image_url", "image_url": {"url": JPEG_URL}}

    def label(n: int) -> dict[str, str]:
        return {"type": "text", "text": f"[Image: quay-scan.pdf, page {n}]"}

    both = "quay-scan.pdf, page 1; quay-scan.pdf, page 2"
    assert sent[-1]["content"] == [
        {"type": "text", "text": LEGEND.format(tool="view_file", call_id="call_0", labels=both)},
        label(1),
        image,
        label(2),
        image,
        {"type": "text", "text": LEGEND.format(tool="read_document", call_id="call_1", labels="quay-scan.pdf, page 3")},
        label(3),
        image,
    ]
    view, read = sent[3]["content"], sent[4]["content"]
    assert view == json.dumps({"path": SCAN_PATH, "shown": 2}) + "\n[2 images were returned]"
    assert read == json.dumps({"path": SCAN_PATH, "shown": 1}) + "\n[1 images were returned]"
    steps = loop_env.store.chat_detail("user-a", CHAT).messages[-1].steps
    assert [step.result for step in steps] == [view, read]
    stored = json.dumps([step.model_dump(mode="json") for step in steps])
    assert base64.b64encode(TINY_JPEG).decode("ascii") not in stored and "data:image" not in stored
    assert [call.images for call in loop_env.workbench.calls] == [True, True]
    assert loop_env.audit.images == [0, 3]


def test_ghostwriter_sets_strips_and_the_model_cannot(loop_env: LoopEnv) -> None:
    """At a fixed cost a PDF is viewed in 2 strips and an attached picture by its size; the model's strips go.

    A file that is neither gets none, and without a fixed cost no call carries strips.
    """
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=280)
    sheet = f"{FOLDER}/sales.xlsx"
    calls = [
        call_chunk(0, "call_0", "view_file", json.dumps({"path": SCAN_PATH, "strips": 3})),
        call_chunk(1, "call_1", "view_file", json.dumps({"path": PHOTO_PATH, "strips": 3})),
        call_chunk(2, "call_2", "read_document", json.dumps({"path": sheet, "strips": 2})),
    ]
    loop_env.run(calls, [text_chunk("Ok.")], vision=True, attach=[_photo(2048, 1536)])
    assert [call.arguments for call in loop_env.workbench.calls] == [
        {"path": SCAN_PATH, "strips": 2},
        {"path": PHOTO_PATH, "strips": 2},
        {"path": sheet},
    ]
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=None)
    loop_env.run(calls, [text_chunk("Ok.")], vision=True)
    assert [call.arguments for call in loop_env.workbench.calls[3:]] == [
        {"path": SCAN_PATH},
        {"path": PHOTO_PATH},
        {"path": sheet},
    ]


def test_a_follow_up_replays_tool_steps_as_text_and_attached_images_again(loop_env: LoopEnv) -> None:
    """The next message sends the earlier question with its picture again, fetched anew, and its tool step as text.

    The earlier turn's tool images are not sent again: its legend message is gone.
    """
    loop_env.workbench.answers = [_shown(_page(1))]
    view = [call_chunk(0, "call_0", "view_file", VIEW_SCAN)]
    loop_env.run(view, [text_chunk("Ein Hafen.")], vision=True, attach=[_photo()])
    loop_env.run([text_chunk("Ja.")], content="Und das Wasser?", vision=True)
    sent = loop_env.sent(3)
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert sent[1]["content"][1:] == [
        {"type": "text", "text": f"[Image: {PHOTO}]"},
        {"type": "image_url", "image_url": {"url": JPEG_URL}},
    ]
    assert sent[3]["content"] == json.dumps({"path": SCAN_PATH, "shown": 1}) + "\n[1 images were returned]"
    assert "Images returned by" not in json.dumps(sent) and _image_urls(sent) == [JPEG_URL]
    assert len(loop_env.workbench.fetched) == 2


def test_without_vision_view_file_is_not_offered_and_tool_images_are_named(loop_env: LoopEnv) -> None:
    """A model that does not see gets no image anywhere: no view_file, no strips, a tool's images named as not shown.

    Its calls do not ask workbench for images, and an attached picture is named in the text alone, never fetched.
    """
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=280)
    loop_env.workbench.answers = [_shown(_page(1))]
    read = [call_chunk(0, "call_0", "read_document", json.dumps({"path": SCAN_PATH, "strips": 2}))]
    loop_env.run(read, [text_chunk("Seite 1 hat keinen Text.")], attach=[_photo()])
    assert _image_urls([m for call in loop_env.fake.calls for m in call["messages"]]) == []
    assert "image_url" not in json.dumps([call["messages"] for call in loop_env.fake.calls])
    assert loop_env.sent(2)[-1] == {
        "role": "tool",
        "tool_call_id": "call_0",
        "content": json.dumps({"path": SCAN_PATH, "shown": 1})
        + "\n[1 images could not be shown: this model does not take images]",
    }
    assert "view_file" not in [tool["function"]["name"] for tool in loop_env.fake.calls[0]["tools"]]
    [sent] = loop_env.workbench.calls
    assert (sent.arguments, sent.images) == ({"path": SCAN_PATH}, False)
    assert loop_env.workbench.fetched == [] and loop_env.audit.images == [0, 0]
    question = loop_env.sent(1)[-1]["content"]
    assert isinstance(question, str) and f"image 64{TIMES}48; not shown to the model)]" in question
    assert VISION not in loop_env.sent(1)[0]["content"]


def test_an_expired_or_missing_image_is_noted_and_the_turn_goes_on(loop_env: LoopEnv) -> None:
    """A follow-up whose picture's rendition is gone sends a note that it could not be loaded, and answers.

    Once the picture has expired, its line says so, and nothing is fetched.
    """
    loop_env.run([text_chunk("Ein Hafen.")], vision=True, attach=[_photo()])
    loop_env.workbench.missing = {PHOTO_PATH}
    assert loop_env.run([text_chunk("Ein Kran.")], content="Und links?", vision=True) == [TokenEvent("Ein Kran.")]
    assert loop_env.sent(2)[1]["content"][1:] == [{"type": "text", "text": NOT_LOADED.format(label=PHOTO)}]
    assert len(loop_env.workbench.fetched) == 2 and loop_env.audit.images == [1, 0]
    loop_env.today.now = T0 + timedelta(days=loop_env.settings.file_days, seconds=1)
    assert loop_env.run([text_chunk("Nicht mehr.")], content="Und rechts?", vision=True) == [TokenEvent("Nicht mehr.")]
    assert loop_env.sent(3)[1]["content"] == f"Summe der Spalte B\n[Attached: {PHOTO}; expired]"
    assert len(loop_env.workbench.fetched) == 2 and loop_env.audit.images == [1, 0, 0]


def test_a_refused_image_round_is_tried_once_without_images(loop_env: LoopEnv) -> None:
    """A round refused with its images goes once more with a note in each image's place, after one notice.

    The rest of the turn goes without sight: view_file is no longer offered and the prompt no longer says how
    to look; the calls ask workbench for no images and carry no strips, and a tool's images are named as not
    shown, none sent.
    """
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=280)
    loop_env.workbench.answers = [_shown(_page(1))]
    read = [call_chunk(0, "call_0", "read_document", json.dumps({"path": SCAN_PATH, "strips": 2}))]
    events = loop_env.run(_refused(), read, [text_chunk("Ohne Bild.")], vision=True, attach=[_photo()])
    assert [e for e in events if isinstance(e, NoticeEvent)] == [NoticeEvent("images_dropped")]
    assert (events[0], events[-1]) == (NoticeEvent("images_dropped"), TokenEvent("Ohne Bild."))
    first, second = loop_env.fake.calls[:2]
    assert VISION in first["messages"][0]["content"] and "view_file" in _tool_names(first)
    assert VISION not in second["messages"][0]["content"] and "view_file" not in _tool_names(second)
    assert second["messages"][1]["content"][1:] == [{"type": "text", "text": LEFT_OUT.format(label=PHOTO)}]
    assert "image_url" not in json.dumps(second["messages"])
    assert loop_env.audit.log[:2] == ["model:1:error", "model:1:ok"] and loop_env.audit.images[:2] == [1, 0]
    [sent] = loop_env.workbench.calls
    assert (sent.arguments, sent.images) == ({"path": SCAN_PATH}, False)
    third = loop_env.sent(3)
    assert "image_url" not in json.dumps(third) and third[1]["content"] == second["messages"][1]["content"]
    assert VISION not in third[0]["content"] and "view_file" not in _tool_names(loop_env.fake.calls[2])
    assert third[-1]["role"] == "tool"
    assert third[-1]["content"].endswith("\n[1 images could not be shown: this model does not take images]")
    assert loop_env.audit.images == [1, 0, 0]


def test_a_turn_is_offered_the_listing_its_sight_takes(loop_env: LoopEnv) -> None:
    """A seeing turn is offered workbench's listing for images; a turn without vision 0.6's, without view_file.

    So a model that is shown no image is never told that pages come back as images.
    """
    loop_env.run([text_chunk("Hallo!")], vision=True)
    loop_env.run([text_chunk("Hallo!")])
    seeing, blind = loop_env.fake.calls
    assert "view_file" in _tool_names(seeing) and _read_document_told(seeing) == READ_DOCUMENT_IMAGES
    assert "view_file" not in _tool_names(blind) and _read_document_told(blind) == READ_DOCUMENT_TEXT
    call = CallFor("user-a", CHAT, {"X-Request-ID": "req-0001"})
    assert loop_env.workbench.discoveries == [(call, True), (call, False)]


def test_after_a_refusal_the_turn_is_offered_the_listing_without_images(loop_env: LoopEnv) -> None:
    """The round sent again without images, and every round after it, get the listing of a call without images."""
    read = [call_chunk(0, "call_0", "read_document", VIEW_SCAN)]
    loop_env.run(_refused(), read, [text_chunk("Ohne Bild.")], vision=True, attach=[_photo()])
    first, again, last = loop_env.fake.calls
    assert _read_document_told(first) == READ_DOCUMENT_IMAGES
    for call in (again, last):
        assert "view_file" not in _tool_names(call) and _read_document_told(call) == READ_DOCUMENT_TEXT
    assert [images for _, images in loop_env.workbench.discoveries] == [True, False]
    assert [sent.images for sent in loop_env.workbench.calls] == [False]


def test_after_a_refusal_the_clip_sentence_goes_with_the_images(loop_env: LoopEnv) -> None:
    """A round refused with images is sent again, and the turn goes on, without the sentence on clips."""
    workbench = _workbench_of(loop_env)
    read = [call_chunk(0, "call_0", "read_document", VIEW_SCAN)]
    loop_env.run(
        _refused(),
        read,
        [text_chunk("Ohne Bild.")],
        vision=True,
        media=_clips(),
        workbench=workbench,
        attach=[_photo()],
    )
    first, again, last = (call["messages"][0]["content"] for call in loop_env.fake.calls)
    assert MEDIA in first and VISION in first
    assert MEDIA not in again and VISION not in again and MEDIA not in last and VISION not in last
    assert [images for _, images in workbench.discoveries] == [True, False]


def test_vision_with_a_workbench_that_shows_no_images_has_no_sight(loop_env: LoopEnv) -> None:
    """With vision on and no view_file listed, the turn goes as without vision: no picture, and no note of one.

    A follow-up's earlier picture is not sent, and no note says view_file shows it: there is none.
    """
    loop_env.run([text_chunk("Ein Hafen.")], vision=True, attach=[_photo()])
    older = FakeWorkbench(tools=[t for t in contract_tools() if t.name != "view_file"], audit=loop_env.audit)
    older.answers = [_shown(_page(1))]
    read = [call_chunk(0, "call_0", "read_document", VIEW_SCAN)]
    events = loop_env.run(read, [text_chunk("Ein Kran.")], content="Und links?", vision=True, workbench=older)
    assert events[-1] == TokenEvent("Ein Kran.")
    sent = [loop_env.sent(n) for n in (2, 3)]
    assert "image_url" not in json.dumps(sent) and "view_file" not in json.dumps(sent)
    assert NOT_LOADED.format(label=PHOTO) not in json.dumps(sent)
    assert VISION not in sent[0][0]["content"] and "view_file" not in _tool_names(loop_env.fake.calls[1])
    assert _read_document_told(loop_env.fake.calls[1]) == READ_DOCUMENT_TEXT
    assert older.fetched == [] and [call.images for call in older.calls] == [False]
    assert (
        f"[Attached: {PHOTO} ({PHOTO_PATH}, 4096 bytes; image 64{TIMES}48; not shown to the model)]"
        in sent[0][1]["content"]
    )
    assert sent[1][-1]["content"].endswith("\n[1 images could not be shown: this model does not take images]")
    assert loop_env.audit.images == [1, 0, 0]


def _promises_view_file(messages: list[dict[str, Any]]) -> list[str]:
    """Return the texts of messages that send the model to view_file."""
    texts = [m["content"] for m in messages if isinstance(m["content"], str)]
    texts += [p["text"] for m in messages for p in _content(m) if p.get("type") == "text"]
    return [t for t in texts if "view_file shows it" in t or "view it again with view_file" in t]


def test_after_a_refusal_an_earlier_turn_replayed_as_notes_names_no_view_file(loop_env: LoopEnv) -> None:
    """An earlier turn's pictures replayed as notes say they are not shown again, and nothing of view_file."""
    loop_env.settings = dataclasses.replace(loop_env.settings, max_images=1)
    loop_env.run([text_chunk("Zwei Bilder.")], vision=True, attach=[_photo(), _photo(name="quay-photo.jpg")])
    events = loop_env.run(
        _refused(), [text_chunk("Ohne Bild.")], content="Und das?", vision=True, attach=[_photo(name="pier.jpg")]
    )
    assert events[0] == NoticeEvent("images_dropped")
    first, again = loop_env.sent(2), loop_env.sent(3)
    assert NOT_RESENT.format(label=PHOTO) in json.dumps(first)
    assert _promises_view_file(again) == [] and "view_file" not in json.dumps(again)
    for name in (PHOTO, "quay-photo.jpg"):
        assert f"[Image: {name}; not shown again]" in again[1]["content"]


def test_after_a_refusal_a_retired_tool_image_names_no_view_file(loop_env: LoopEnv) -> None:
    """A tool image retired before the refusal is named in the rounds after it without a word of view_file."""
    loop_env.settings = dataclasses.replace(loop_env.settings, max_images=1)
    loop_env.workbench.answers = [_shown(_page(1)), _shown(_page(2))]
    view = [call_chunk(0, "call_0", "view_file", VIEW_SCAN)]
    again = [call_chunk(0, "call_1", "view_file", VIEW_SCAN)]
    loop_env.run(view, again, _refused(), [text_chunk("Zwei Seiten.")], vision=True)
    refused, retried = loop_env.sent(3), loop_env.sent(4)
    assert RETIRED.format(label="quay-scan.pdf, page 1") in json.dumps(refused)
    assert _promises_view_file(retried) == []
    assert "[Image: quay-scan.pdf, page 1; not shown again to make room]" in json.dumps(retried)


def test_a_second_refusal_is_the_model_error(loop_env: LoopEnv) -> None:
    """The round sent again without images and refused again ends the turn with the model error."""
    events = loop_env.run(_refused(), _refused(), vision=True, attach=[_photo()])
    assert events == [NoticeEvent("images_dropped"), ErrorEvent("model", "The model did not answer.")]
    assert loop_env.audit.log == ["model:1:error", "model:1:error"] and loop_env.audit.images == [1, 0]


def test_a_refusal_without_images_is_not_retried(loop_env: LoopEnv) -> None:
    """A refused round that carried no image is the model error at once: one call, no notice."""
    events = loop_env.run(_refused(), vision=True)
    assert events == [ErrorEvent("model", "The model did not answer.")]
    assert len(loop_env.fake.calls) == 1 and loop_env.audit.log == ["model:1:error"]


#: The router's words for a prompt longer than the model's context, as the spec lists them.
CONTEXT_WORDS = (
    "context length",
    "context window",
    "maximum context",
    "contextwindowexceeded",
    "too many tokens",
    "prompt is too long",
    "input is too long",
)
#: A refusal text no router sends, naming a context for the logs to never hold.
REFUSAL_TEXT = "synthetic router: maximum context exceeded"


def test_the_context_refusals_are_the_spec_s() -> None:
    """The patterns are the seven the spec names, lower case."""
    assert CONTEXT_REFUSALS == CONTEXT_WORDS


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        *[
            pytest.param(_context_refused(f"Synthetic router: {word.title()}, sorry."), True, id=f"message-{word}")
            for word in CONTEXT_WORDS
        ],
        pytest.param(
            _context_refused(
                "synthetic router: bad request", body={"error": {"message": "Synthetic: ContextWindowExceeded"}}
            ),
            True,
            id="body",
        ),
        pytest.param(_context_refused(REFUSAL_TEXT, status=413), True, id="413"),
        pytest.param(_context_refused(REFUSAL_TEXT, status=422), False, id="422"),
        pytest.param(_context_refused("synthetic router: image refused"), False, id="no-pattern"),
        pytest.param(ValueError(REFUSAL_TEXT), False, id="not-a-status-error"),
    ],
)
def test_refuses_context_reads_the_message_and_the_body(exc: Exception, expected: bool) -> None:
    """A 400 or 413 whose message or body holds a pattern, in any case, is a refusal for length; nothing else is."""
    assert _refuses_context(exc) is expected


def test_a_context_refusal_without_images_is_the_context_error(
    loop_env: LoopEnv, loguru_caplog: pytest.LogCaptureFixture
) -> None:
    """A round refused for its length, with no image to drop, ends the turn with the context error.

    The log says what to look at, and holds neither the router's text nor the question; the round is audited.
    """
    events = loop_env.run(_context_refused(REFUSAL_TEXT), content="Summe der Spalte B", vision=True)
    assert events == [ErrorEvent("context", "This chat is too long for the model.")]
    assert CONTEXT_ERROR == "This chat is too long for the model."
    assert len(loop_env.fake.calls) == 1 and loop_env.audit.log == ["model:1:error"] and loop_env.audit.images == [0]
    errors = [r.getMessage() for r in loguru_caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "GHOSTWRITER_CONTEXT_TOKENS" in errors[0]
    assert REFUSAL_TEXT not in loguru_caplog.text and "Summe der Spalte B" not in loguru_caplog.text


def test_a_context_refusal_with_images_goes_again_without_them(loop_env: LoopEnv) -> None:
    """A round with a picture refused for its length goes once more without it, after the notice."""
    events = loop_env.run(_context_refused(REFUSAL_TEXT), [text_chunk("Ohne Bild.")], vision=True, attach=[_photo()])
    assert events == [NoticeEvent("images_dropped"), TokenEvent("Ohne Bild.")]
    first, second = loop_env.fake.calls
    assert "image_url" in json.dumps(first["messages"]) and "image_url" not in json.dumps(second["messages"])
    assert loop_env.audit.log == ["model:1:error", "model:1:ok"] and loop_env.audit.images == [1, 0]


def test_a_second_context_refusal_is_the_context_error(loop_env: LoopEnv) -> None:
    """The round sent again without images and refused again for its length is the context error."""
    events = loop_env.run(
        _context_refused(REFUSAL_TEXT), _context_refused(REFUSAL_TEXT), vision=True, attach=[_photo()]
    )
    assert events == [NoticeEvent("images_dropped"), ErrorEvent("context", CONTEXT_ERROR)]
    assert loop_env.audit.log == ["model:1:error", "model:1:error"] and loop_env.audit.images == [1, 0]


def test_a_context_refusal_after_text_is_the_model_error(loop_env: LoopEnv) -> None:
    """A round that failed once it had said something is the model error, as any failure after text."""
    events = loop_env.run([text_chunk("Ich sehe"), _context_refused(REFUSAL_TEXT)], vision=True)
    assert events == [TokenEvent("Ich sehe"), ErrorEvent("model", "The model did not answer.")]


@pytest.mark.parametrize(
    ("attach", "expected"),
    [
        pytest.param(
            [_photo()], [NoticeEvent("images_dropped"), TokenEvent("Ohne Bild.")], id="with-images-they-are-dropped"
        ),
        pytest.param([], [ErrorEvent("model", "The model did not answer.")], id="without-images-the-model-error"),
    ],
)
def test_other_refusals_stay_as_they_were(
    loop_env: LoopEnv, attach: list[tuple[str, dict[str, Any]]], expected: list[TurnEvent]
) -> None:
    """A 400 that is no refusal for length still drops a picture, and without one is still the model error."""
    events = loop_env.run(_refused(), [text_chunk("Ohne Bild.")], vision=True, attach=attach)
    assert events == expected


@pytest.mark.parametrize("failed", _failed_otherwise().values(), ids=_failed_otherwise().keys())
def test_a_round_with_images_that_failed_otherwise_is_not_retried(
    loop_env: LoopEnv, failed: Callable[[], Round]
) -> None:
    """A failure that is no refusal before any text, a server error or none from the router, is the model error."""
    events = loop_env.run(failed(), vision=True, attach=[_photo()])
    assert events[-1] == ErrorEvent("model", "The model did not answer.")
    assert not any(isinstance(e, NoticeEvent) for e in events) and len(loop_env.fake.calls) == 1


def test_the_prompt_tells_the_model_how_to_look_only_with_vision(loop_env: LoopEnv) -> None:
    """How to look at files follows the folder, and the deck check the outline rule, only with sight and tools."""
    loop_env.run([text_chunk("Hallo!")], vision=True)
    loop_env.run([text_chunk("Hallo!")])
    loop_env.run([text_chunk("Hallo!")], vision=True, workbench=None)
    seeing, plain, toolless = (call["messages"][0]["content"] for call in loop_env.fake.calls)
    assert VISION in seeing and seeing.index("days after they were made.") < seeing.index(VISION)
    assert seeing.index(VISION) < seeing.index(PRESENTATIONS) < seeing.index(DECK_CHECK)
    assert VISION not in plain and VISION not in toolless
    assert DECK_CHECK not in plain and DECK_CHECK not in toolless and PRESENTATIONS in plain
    assert (
        "Images tools showed earlier are not sent again, and attached pictures only while there is room: "
        "use view_file to see one again."
    ) in VISION


def _clips(*, healthy: bool = True) -> NextextHealth:
    """Return Nextext's health as the app holds it."""
    health = NextextHealth(NextextClient(make_settings(Path("unused"))))
    health.healthy = healthy
    return health


def _workbench_of(loop_env: LoopEnv, version: str = "0.9.0") -> FakeWorkbench:
    """Return a workbench that names ``version``, apart from the env's own."""
    found = FakeWorkbench(audit=loop_env.audit)
    assert found.discovery is not None
    found.discovery = dataclasses.replace(found.discovery, server_version=version)
    return found


def test_the_prompt_tells_the_model_of_clips_only_with_vision_and_media(loop_env: LoopEnv) -> None:
    """The clip sentence follows the sight sentence, only with tools, sight and clips offered at the turn.

    Clips are offered while Nextext is healthy and the discovery the turn holds names workbench 0.9.0 or later,
    which asks workbench for no further listing; the others keep their order.
    """
    loop_env.run([text_chunk("Hallo!")], vision=True, media=_clips(), workbench=_workbench_of(loop_env))
    loop_env.run([text_chunk("Hallo!")], vision=True, workbench=_workbench_of(loop_env))
    loop_env.run([text_chunk("Hallo!")], media=_clips(), workbench=_workbench_of(loop_env))
    loop_env.run([text_chunk("Hallo!")], vision=True, media=_clips(), workbench=None)
    loop_env.run([text_chunk("Hallo!")], vision=True, media=_clips(healthy=False), workbench=_workbench_of(loop_env))
    loop_env.run([text_chunk("Hallo!")], vision=True, media=_clips(), workbench=_workbench_of(loop_env, "0.8.1"))
    full, off, blind, toolless, down, old = (call["messages"][0]["content"] for call in loop_env.fake.calls)
    assert MEDIA in full and full.index(VISION) + len(VISION) + 1 == full.index(MEDIA)
    assert full.index(VISION) < full.index(MEDIA) < full.index(PRESENTATIONS) < full.index(DECK_CHECK)
    for prompt in (off, blind, toolless, down, old):
        assert MEDIA not in prompt
    assert VISION in off and VISION in down and VISION in old and VISION not in blind


def test_a_turn_with_clips_asks_workbench_for_no_further_listing(loop_env: LoopEnv) -> None:
    """The offer comes from the discovery the turn holds: one listing that takes images, as without clips."""
    workbench = _workbench_of(loop_env)
    loop_env.run([text_chunk("Hallo!")], vision=True, media=_clips(), workbench=workbench)
    assert [images for _, images in workbench.discoveries] == [True]


def test_view_file_on_a_clip_sends_no_strips(loop_env: LoopEnv) -> None:
    """At a fixed image cost a clip's calls carry no strips, even a model's own, and its line names its facts."""
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=280)
    clip = f"{FOLDER}/harbour-tour.mp4"
    manifest: dict[str, Any] = {
        "kind": "media",
        "total": 8,
        "pages_without_text": [],
        "renditions": [],
        "frames": None,
        "unit": "frame",
        "duration_s": 134.2,
        "transcript": True,
    }
    calls = [
        call_chunk(0, "call_0", "view_file", json.dumps({"path": clip, "part": "at 00:04", "strips": 3})),
        call_chunk(1, "call_1", "read_document", json.dumps({"path": clip})),
    ]
    workbench = _workbench_of(loop_env)
    loop_env.run(
        calls,
        [text_chunk("Ok.")],
        vision=True,
        media=_clips(),
        workbench=workbench,
        attach=[("harbour-tour.mp4", manifest)],
    )
    assert [call.arguments for call in workbench.calls] == [
        {"path": clip, "part": "at 00:04"},
        {"path": clip},
    ]
    assert f"[Attached: harbour-tour.mp4 ({clip}, 4096 bytes; video 02:14, 8 frames; transcript)]" in json.dumps(
        loop_env.sent(1)[1]
    )


def test_tool_images_past_the_cap_are_retired(loop_env: LoopEnv) -> None:
    """With at most 2 images a request, three rounds of one image each leave the oldest as a note."""
    loop_env.settings = dataclasses.replace(loop_env.settings, max_images=2)
    loop_env.workbench.answers = [_shown(_page(n)) for n in (1, 2, 3)]
    views: list[Round] = [[call_chunk(0, f"call_{n}", "view_file", VIEW_SCAN)] for n in range(3)]
    loop_env.run(*views, [text_chunk("Drei Seiten.")], vision=True)
    fourth = loop_env.sent(4)
    assert [label for label, _ in _labelled(fourth)] == [f"[Image: quay-scan.pdf, page {n}]" for n in (2, 3)]
    assert json.dumps(fourth).count(RETIRED.format(label="quay-scan.pdf, page 1")) == 1
    assert loop_env.audit.images == [0, 1, 2, 2]


def test_a_reused_call_id_keeps_each_image_its_own(loop_env: LoopEnv) -> None:
    """A model that names a call ``call_0`` in two rounds gets two ids: each image keeps its own label and bytes.

    The id is the same in the call, its tool message, the legend and the stored step.
    """
    one, two = TINY_JPEG + b"\x01", TINY_JPEG + b"\x02"
    loop_env.workbench.answers = [_shown(_page(1, data=one)), _shown(_page(2, data=two))]
    view = [call_chunk(0, "call_0", "view_file", VIEW_SCAN)]
    loop_env.run(view, view, [text_chunk("Zwei Seiten.")], vision=True)
    third = loop_env.sent(3)
    ids = [m["tool_calls"][0]["id"] for m in third if m.get("tool_calls")]
    assert ids[0] == "call_0" and len(set(ids)) == 2 and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", ids[1])
    assert [m["tool_call_id"] for m in third if m["role"] == "tool"] == ids
    assert _labelled(third) == [
        ("[Image: quay-scan.pdf, page 1]", _url(one)),
        ("[Image: quay-scan.pdf, page 2]", _url(two)),
    ]
    legends = [p["text"] for m in third for p in _content(m) if p.get("text", "").startswith("[Images returned by")]
    assert legends == [
        LEGEND.format(tool="view_file", call_id=ids[0], labels="quay-scan.pdf, page 1"),
        LEGEND.format(tool="view_file", call_id=ids[1], labels="quay-scan.pdf, page 2"),
    ]
    [turn], _ = loop_env.store.past_turns(CHAT, before_position=99)
    assert [call.call_id for calls in turn.rounds for call in calls] == ids
    assert loop_env.audit.call_ids == ids


def test_an_image_never_shown_is_never_said_to_be_shown_before(loop_env: LoopEnv) -> None:
    """A tool image the request had no room for stays named as never shown in later rounds, never as retired."""
    loop_env.settings = dataclasses.replace(loop_env.settings, context_tokens=24_576)
    loop_env.workbench.answers = [_shown(_page(1, width=4096, height=3072), _page(2, width=4096, height=3072)), RESULT]
    view = [call_chunk(0, "call_0", "view_file", VIEW_SCAN)]
    listing = [call_chunk(0, "call_1", "list_files", "{}")]
    loop_env.run(view, listing, [text_chunk("Seite 2.")], vision=True)
    unseen = UNSEEN.format(label="quay-scan.pdf, page 1")
    retired = RETIRED.format(label="quay-scan.pdf, page 1")
    for n in (2, 3):
        sent = loop_env.sent(n)
        assert unseen in json.dumps(sent) and retired not in json.dumps(sent)
        assert [label for label, _ in _labelled(sent)] == ["[Image: quay-scan.pdf, page 2]"]
    steps = loop_env.store.chat_detail("user-a", CHAT).messages[-1].steps
    assert [step.result for step in steps if step.tool == "view_file"] == [
        json.dumps({"path": SCAN_PATH, "shown": 2}) + "\n[2 images were returned]"
    ]


def test_a_picture_without_room_is_never_said_to_be_shown_before(loop_env: LoopEnv) -> None:
    """A question's picture the request has no room for is named so in every round, and never fetched.

    It stays the question's own: no round calls it retired or not shown again, and the round's result is kept.
    """
    loop_env.settings = dataclasses.replace(loop_env.settings, context_tokens=22_000)
    quay = "quay-photo.jpg"
    loop_env.workbench.answers = [RESULT]
    attach = [_photo(4096, 3072), _photo(4096, 3072, name=quay)]
    loop_env.run(_calls(READ_SALES), [text_chunk("Zwei Bilder.")], vision=True, attach=attach)
    # Both were attached at one instant, so which of them is the question's last is the store's choice.
    [went] = [name for name in (PHOTO, quay) if f"[Image: {name}]" in json.dumps(loop_env.sent(1))]
    left = quay if went == PHOTO else PHOTO
    for n in (1, 2):
        sent = json.dumps(loop_env.sent(n))
        assert NO_ROOM.format(label=left) in sent
        assert RETIRED.format(label=left) not in sent and NOT_RESENT.format(label=left) not in sent
        assert [label for label, _ in _labelled(loop_env.sent(n))] == [f"[Image: {went}]"]
    assert loop_env.sent(2)[-1]["content"] == RESULT.text
    assert loop_env.workbench.fetched == [(RenditionRequest(f"{FOLDER}/{went}", n=1, strips=1, strip=1),)]
    assert loop_env.audit.images == [1, 1]


def test_images_past_the_cap_in_one_round_are_returned_and_named_unseen(loop_env: LoopEnv) -> None:
    """Two calls of 8 images in one round, at most 8 a request: the tool messages say 16 were returned, never shown.

    The first call's 8 go as notes that they were never shown, the second's as images; the stored steps say
    the same as the tool messages.
    """
    first, second = (tuple(_page(n) for n in pages) for pages in (range(1, 9), range(9, 17)))
    loop_env.workbench.answers = [_shown(*first), _shown(*second)]
    views = [call_chunk(0, "call_0", "view_file", VIEW_SCAN), call_chunk(1, "call_1", "view_file", VIEW_SCAN)]
    loop_env.run(views, [text_chunk("Sechzehn Seiten.")], vision=True)
    sent = loop_env.sent(2)
    returned = json.dumps({"path": SCAN_PATH, "shown": 8}) + "\n[8 images were returned]"
    assert [m["content"] for m in sent if m["role"] == "tool"] == [returned, returned]
    steps = loop_env.store.chat_detail("user-a", CHAT).messages[-1].steps
    assert [step.result for step in steps] == [returned, returned]
    assert [label for label, _ in _labelled(sent)] == [f"[Image: quay-scan.pdf, page {n}]" for n in range(9, 17)]
    text = json.dumps(sent)
    assert all(UNSEEN.format(label=f"quay-scan.pdf, page {n}") in text for n in range(1, 9))
    assert "were shown" not in text


# --- what the message read: document_partial and document_unread ------------------------------------------------------

REPORT = "long-report.pdf"
REPORT_PATH = f"{FOLDER}/{REPORT}"
REPORT_MANIFEST = {**stock_manifest(REPORT_PATH), "total": 500, "pages_without_text": list[int]()}
REPORT_MEASURE = {"path": REPORT_PATH, "kind": "pdf", "unit": "page", "total": 500, "chars": 1_200_000, "capped": False}
READ_REPORT = json.dumps({"path": REPORT_PATH})
NOTES = "tide-notes.txt"


def _report_read(*spans: tuple[int, int]) -> ToolResult:
    """Return workbench 0.10's answer to a read of the report: one part per span, none cut."""
    parts = [{"label": f"pages {a}-{b}", "text": "Gezeitentabelle", "units": [a, b], "cut": False} for a, b in spans]
    body = {
        "path": REPORT_PATH,
        "kind": "pdf",
        "parts": parts,
        "total_parts": 500,
        "pages_without_text": list[int](),
        "shown": list[Any](),
        "truncated": True,
        "next_part": f"page {spans[-1][1] + 1}",
        "hint": None,
    }
    return ToolResult(json.dumps(body, separators=(",", ":")), ())


def _file_id(loop_env: LoopEnv, name: str) -> str:
    """Return workbench's id of the chat's attachment of that name."""
    [file_id] = [
        attachment.file_id
        for message in loop_env.store.chat_detail("user-a", CHAT).messages
        for attachment in message.attachments
        if attachment.name == name
    ]
    return file_id


def test_the_notices_come_last_and_are_stored(loop_env: LoopEnv) -> None:
    """A measured report read in part is told after the text; stored, the notice holds its counts and no name."""
    loop_env.workbench.answers = [_report_read((1, 4), (5, 9))]
    events = loop_env.run(
        _calls(READ_REPORT),
        [text_chunk("Kurz gefasst.")],
        content="Fass den Bericht zusammen",
        attach=[(REPORT, REPORT_MANIFEST)],
        measures={REPORT: REPORT_MEASURE},
    )
    file_id = _file_id(loop_env, REPORT)
    assert [type(e).__name__ for e in events] == ["StepEvent", "StepEvent", "TokenEvent", "NoticeEvent"]
    assert events[-2:] == [
        TokenEvent("Kurz gefasst."),
        NoticeEvent("document_partial", file_id, REPORT, 9, 500, "page"),
    ]
    with Session(loop_env.engine) as s:
        stored = s.scalars(select(Message.notices).where(Message.id == loop_env.answer_id)).one()
    assert stored is not None and REPORT not in stored
    assert json.loads(stored) == [
        {"code": "document_partial", "file_id": file_id, "read": 9, "total": 500, "unit": "page"}
    ]


def test_an_attachment_not_read_without_tools_is_unread(loop_env: LoopEnv) -> None:
    """With workbench off no tool is offered, so the attached notes were not read, and the user is told so."""
    events = loop_env.run(
        [text_chunk("Ohne Werkzeuge.")], workbench=None, attach=[(NOTES, stock_manifest(f"{FOLDER}/{NOTES}"))]
    )
    assert events == [
        TokenEvent("Ohne Werkzeuge."),
        NoticeEvent("document_unread", file_id=_file_id(loop_env, NOTES), name=NOTES),
    ]


def test_an_earlier_attachment_read_in_part_is_named(loop_env: LoopEnv) -> None:
    """A follow-up that reads part of a report an earlier question attached names it; it is not this one's unread."""
    loop_env.run(
        [text_chunk("Ein langer Bericht.")], attach=[(REPORT, REPORT_MANIFEST)], measures={REPORT: REPORT_MEASURE}
    )
    loop_env.workbench.answers = [_report_read((1, 9))]
    events = loop_env.run(_calls(READ_REPORT), [text_chunk("Seiten 1 bis 9.")], content="Was steht am Anfang?")
    assert [e for e in events if isinstance(e, NoticeEvent)] == [
        NoticeEvent("document_partial", _file_id(loop_env, REPORT), REPORT, 9, 500, "page")
    ]


def test_the_file_notices_follow_answer_cut_and_precede_an_error(loop_env: LoopEnv) -> None:
    """``answer_cut`` comes first; after a model error, the file notices still come, and the error stays last."""
    notes = (NOTES, stock_manifest(f"{FOLDER}/{NOTES}"))
    events = loop_env.run([text_chunk("Kapitel 1 …"), finish_chunk("length")], attach=[notes])
    unread = NoticeEvent("document_unread", file_id=_file_id(loop_env, NOTES), name=NOTES)
    assert events == [TokenEvent("Kapitel 1 …"), NoticeEvent("answer_cut"), unread]
    other = ("quay-notes.txt", stock_manifest(f"{FOLDER}/quay-notes.txt"))
    events = loop_env.run(_router_error(), content="Und die?", attach=[other])
    assert events == [
        NoticeEvent("document_unread", file_id=_file_id(loop_env, "quay-notes.txt"), name="quay-notes.txt"),
        ErrorEvent("model", "The model did not answer."),
    ]


def test_a_stopped_turn_still_tells_what_was_not_read(loop_env: LoopEnv) -> None:
    """A stop during the first call: the call is stored, and the attached notes, never opened, are unread."""
    loop_env.workbench.answers = [_then(loop_env.cancel.set, RESULT)]
    events = loop_env.run(_calls(READ_SALES), attach=[(NOTES, stock_manifest(f"{FOLDER}/{NOTES}"))])
    assert events[-1] == NoticeEvent("document_unread", file_id=_file_id(loop_env, NOTES), name=NOTES)


def test_a_template_the_answer_filled_is_not_unread(loop_env: LoopEnv) -> None:
    """A template attached and filled was used, though never read: no ``document_unread`` names it."""
    template = "harbour-template.docx"
    loop_env.workbench.answers = [ToolResult(json.dumps({"path": f"{FOLDER}/out/harbour-letter.docx"}), ())]
    fill = json.dumps({"path": f"{FOLDER}/{template}", "values": {"Kunde": "Hafenamt"}})
    events = loop_env.run(
        _calls(fill, name="fill_template"),
        [text_chunk("Ausgefüllt.")],
        content="Füll die Vorlage aus",
        attach=[(template, stock_manifest(f"{FOLDER}/{template}"))],
    )
    assert [e for e in events if isinstance(e, NoticeEvent)] == []


# --- Continue: one round appended to an answer cut at the length limit -----

#: A first answer cut at the length limit, mid-sentence.
CUT: Round = [text_chunk("Kapitel 1 … und"), finish_chunk("length")]
#: A continuation that ends cleanly, below the cap.
GO_ON: Round = [text_chunk(" weiter."), finish_chunk("stop"), usage_chunk(900, 3, "served-model")]


def _notes() -> tuple[str, dict[str, Any]]:
    return (NOTES, stock_manifest(f"{FOLDER}/{NOTES}"))


def test_a_continuation_appends_to_the_answer(loop_env: LoopEnv) -> None:
    """The new text goes on the same answer, its seam as the model wrote it; the cut is gone, the estimate made again.

    The estimate counts the offer's system prompt and tools, and the chat with the answer as it now reads.
    """
    loop_env.run(CUT)
    assert loop_env.stored() == "Kapitel 1 … und" and loop_env.notices() == [{"code": "answer_cut"}]
    before = _stored_estimate(loop_env)
    outcome = TurnOutcome()
    events = loop_env.go_on(GO_ON, outcome=outcome)
    assert events == [TokenEvent(" weiter.")]
    assert loop_env.stored() == "Kapitel 1 … und weiter." and loop_env.notices() == []
    assert [m.role for m in loop_env.store.chat_detail("user-a", CHAT).messages] == ["user", "assistant"]
    assert loop_env.audit.log[-1] == "model:1:ok" and len(loop_env.fake.calls) == 2
    past, _ = loop_env.store.past_turns(CHAT, before_position=10**6)
    system = loop_env.fake.calls[-1]["messages"][0]["content"]
    estimate = next_prompt_tokens(system, loop_env.fake.calls[0]["tools"], past)
    assert _stored_estimate(loop_env) == outcome.context_estimate == estimate
    assert before is not None and estimate > before


def test_on_vllm_the_last_message_is_the_answer_so_far(loop_env: LoopEnv) -> None:
    """VLLM goes on in the answer's own message, the request's last, with no tool and no thinking.

    A reasoning answer cut at its own cap goes on without thinking, in up to the cap of a round without it.
    """
    loop_env.run(
        [text_chunk("Kapitel 1 … und"), usage_chunk(900, REASONING_ANSWER_TOKENS, "served-model")], reasoning=True
    )
    assert loop_env.notices() == [{"code": "answer_cut"}]
    loop_env.go_on(GO_ON)
    call = loop_env.fake.calls[-1]
    assert [m["role"] for m in call["messages"]] == ["system", "user", "assistant"]
    assert call["messages"][-1] == {"role": "assistant", "content": "Kapitel 1 … und"}
    assert call["extra_body"] == CONTINUE_BODY and call["max_tokens"] == MAX_ANSWER_TOKENS
    assert "tools" not in call and "tool_choice" not in call
    assert loop_env.stored() == "Kapitel 1 … und weiter."


def test_elsewhere_the_model_is_asked_to_go_on(loop_env: LoopEnv) -> None:
    """Another provider gets the answer so far, then the instruction to go on, and no body field of its own."""
    assert CONTINUE == "Go on exactly where your answer stopped; repeat nothing."
    loop_env.run(CUT)
    loop_env.go_on(GO_ON, provider="ollama")
    call = loop_env.fake.calls[-1]
    assert call["messages"][-2:] == [
        {"role": "assistant", "content": "Kapitel 1 … und"},
        {"role": "user", "content": CONTINUE},
    ]
    assert "extra_body" not in call and "tools" not in call
    assert loop_env.stored() == "Kapitel 1 … und weiter." and loop_env.notices() == []


def test_a_continuation_replays_its_calls_in_history_form(loop_env: LoopEnv) -> None:
    """The answer's own calls go as an earlier turn's do: each call, its result cut to HISTORY_RESULT_CHARS."""
    loop_env.workbench.answers = [ToolResult(json.dumps({"text": "Monat;Summe\n" * 600}), ())]
    loop_env.run(_calls(READ_SALES), CUT)
    [step] = loop_env.store.chat_detail("user-a", CHAT).messages[-1].steps
    assert step.result is not None and len(step.result) > HISTORY_RESULT_CHARS
    loop_env.go_on(GO_ON)
    sent = loop_env.sent(3)
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "assistant"]
    assert sent[2] == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "call_0", "type": "function", "function": {"name": "read_document", "arguments": READ_SALES}}
        ],
    }
    assert sent[3] == {"role": "tool", "tool_call_id": "call_0", "content": cut(step.result, HISTORY_RESULT_CHARS)}
    assert sent[4] == {"role": "assistant", "content": "Kapitel 1 … und"}


@pytest.mark.parametrize("ending", AT_THE_CAP.values(), ids=AT_THE_CAP.keys())
def test_a_continuation_cut_again_keeps_answer_cut(loop_env: LoopEnv, ending: list[Chunk]) -> None:
    """A continuation that ends at its cap is cut too: the user is told again, and the answer stays continuable."""
    loop_env.run(CUT)
    events = loop_env.go_on([text_chunk(" weiter …"), *ending])
    assert events == [TokenEvent(" weiter …"), NoticeEvent("answer_cut")]
    assert loop_env.stored() == "Kapitel 1 … und weiter …" and loop_env.notices() == [{"code": "answer_cut"}]


@pytest.mark.parametrize(
    "silent",
    [
        [finish_chunk("stop"), usage_chunk(900, 0, "served-model")],
        [text_chunk(" \n"), finish_chunk("stop"), usage_chunk(900, 1, "served-model")],
        [call_chunk(0, "call_0", "read_document", READ_SALES), finish_chunk("tool_calls")],
    ],
    ids=["nothing", "white-space", "a-stray-call"],
)
def test_a_continuation_without_text_keeps_answer_cut(loop_env: LoopEnv, silent: Round) -> None:
    """A continuation that ends cleanly but wrote nothing leaves the answer as cut as it was: told, and continuable.

    It is no model error: the answer has its text. A later continuation that writes ends the cut as ever.
    """
    loop_env.run(CUT)
    events = loop_env.go_on(silent)
    assert [event for event in events if not isinstance(event, TokenEvent)] == [NoticeEvent("answer_cut")]
    assert loop_env.stored().rstrip() == "Kapitel 1 … und" and loop_env.notices() == [{"code": "answer_cut"}]
    assert loop_env.go_on(GO_ON)[-1] == TokenEvent(" weiter.") and loop_env.notices() == []


def test_a_clean_continuation_keeps_the_other_notices(loop_env: LoopEnv) -> None:
    """Continue recomputes only ``answer_cut``: the unread notes stay, with their details, and no notice is told."""
    loop_env.run(CUT, attach=[_notes()])
    unread = {"code": "document_unread", "file_id": _file_id(loop_env, NOTES)}
    assert loop_env.notices() == [{"code": "answer_cut"}, unread]
    assert loop_env.go_on(GO_ON) == [TokenEvent(" weiter.")]
    assert loop_env.notices() == [unread]


def test_a_continuation_tells_no_unreachable_workbench(loop_env: LoopEnv) -> None:
    """A continuation offers no tool in any case: workbench gone meanwhile tells no ``tools_unavailable``."""
    loop_env.run(CUT)
    loop_env.workbench.discovery = None
    assert loop_env.go_on(GO_ON) == [TokenEvent(" weiter.")]
    assert loop_env.notices() == []


def test_a_continuation_tells_no_trim(loop_env: LoopEnv) -> None:
    """A continuation of a long chat leaves earlier turns out as any round does, but tells no trim again."""
    _long_turns(loop_env, 30)
    loop_env.run(CUT)
    assert loop_env.notices() == [{"code": "context_trimmed"}, {"code": "answer_cut"}]
    assert loop_env.go_on(GO_ON) == [TokenEvent(" weiter.")]
    assert _questions(loop_env.sent(2)) < 31
    assert loop_env.notices() == [{"code": "context_trimmed"}]


def test_a_stopped_continuation_keeps_what_it_appended(loop_env: LoopEnv) -> None:
    """A stop after two pieces keeps them on the answer; still incomplete, the answer stays cut, where it was told."""
    loop_env.run(CUT, attach=[_notes()])

    def stop() -> Chunk:
        loop_env.cancel.set()
        return text_chunk(" nie")

    events = loop_env.go_on([text_chunk(" wei"), text_chunk("ter"), stop, finish_chunk("stop")])
    assert events == [TokenEvent(" wei"), TokenEvent("ter"), NoticeEvent("answer_cut")]
    assert loop_env.stored() == "Kapitel 1 … und weiter"
    unread = {"code": "document_unread", "file_id": _file_id(loop_env, NOTES)}
    assert loop_env.notices() == [{"code": "answer_cut"}, unread]
    assert loop_env.audit.rounds[-1] is not None and loop_env.audit.rounds[-1].stopped


def test_a_failed_continuation_changes_nothing_but_the_estimate(loop_env: LoopEnv) -> None:
    """A model error appends nothing and keeps every notice in its place; only the estimate is made again, the same.

    The answer stays cut, and the user is told so before the error, which comes last.
    """
    loop_env.run(CUT, attach=[_notes()])
    notices, estimate = loop_env.notices(), _stored_estimate(loop_env)
    with Session(loop_env.engine) as s, s.begin():
        s.execute(update(Message).where(Message.id == loop_env.answer_id).values(context_estimate=1))
    outcome = TurnOutcome()
    events = loop_env.go_on(_router_error(), outcome=outcome)
    assert events == [NoticeEvent("answer_cut"), ErrorEvent("model", "The model did not answer.")]
    assert loop_env.stored() == "Kapitel 1 … und" and loop_env.notices() == notices
    assert _stored_estimate(loop_env) == outcome.context_estimate == estimate
    assert loop_env.audit.log[-1] == "model:1:error"


def test_a_context_refusal_of_a_continuation_is_the_context_error(loop_env: LoopEnv) -> None:
    """A continuation the router refuses for its length ends with the context error; the answer stays as it was."""
    loop_env.run(CUT)
    events = loop_env.go_on(_context_refused("synthetic router: maximum context exceeded"))
    assert events == [NoticeEvent("answer_cut"), ErrorEvent("context", CONTEXT_ERROR)]
    assert loop_env.stored() == "Kapitel 1 … und" and loop_env.notices() == [{"code": "answer_cut"}]


def test_a_continuation_stopped_before_it_began_changes_nothing(loop_env: LoopEnv) -> None:
    """A stop before the turn reads the answer: no round, and the answer keeps its text, notices and estimate."""
    loop_env.run(CUT, attach=[_notes()])
    before = (loop_env.stored(), loop_env.notices(), _stored_estimate(loop_env))
    loop_env.cancel.set()
    outcome = TurnOutcome(context_estimate=5)
    assert loop_env.go_on(GO_ON, outcome=outcome) == []
    assert (loop_env.stored(), loop_env.notices(), _stored_estimate(loop_env)) == before
    assert outcome.context_estimate is None and len(loop_env.fake.calls) == 1


def test_an_answer_that_follows_no_question_is_not_continued(loop_env: LoopEnv) -> None:
    """An answer stored after another answer pairs with no question of its own: nothing is sent, nothing changes.

    Read as history, the question before it would be the earlier answer's, and its text would be appended to.
    """
    loop_env.run(CUT)
    first = loop_env.answer_id
    loop_env.answer_id = loop_env.store.start_assistant_message(CHAT)
    loop_env.store.finish_assistant_message(loop_env.answer_id, "Zweite Antwort …", notices=[{"code": "answer_cut"}])
    events = loop_env.go_on(GO_ON)
    assert events == [ErrorEvent("internal", "The answer could not be finished.")]
    assert len(loop_env.fake.calls) == 1
    assert [m.content for m in loop_env.store.chat_detail("user-a", CHAT).messages if m.id != first] == [
        "Summe der Spalte B",
        "Zweite Antwort …",
    ]
    assert loop_env.notices() == [{"code": "answer_cut"}]


def test_a_continuation_does_not_say_a_picture_was_not_shown_while_the_model_sees(loop_env: LoopEnv) -> None:
    """With vision on, the question is replayed as the answer being continued read it: its picture was shown.

    The answer may be cut in the middle of describing the picture, so a prompt that said it was "not shown to the
    model" would have the model contradict itself. The round itself stays blind: no tool, no image sent again.
    """
    loop_env.run(CUT, content="Beschreib das Bild", vision=True, attach=[_photo()])
    loop_env.go_on(GO_ON, vision=True)
    went_on = loop_env.fake.calls[-1]
    told = json.dumps(went_on["messages"], ensure_ascii=False)
    assert f"image 64{TIMES}48" in told and "not shown to the model" not in told
    assert "tools" not in went_on and not _image_urls(went_on["messages"])


def test_a_continuation_says_a_picture_was_not_shown_while_the_model_does_not_see(loop_env: LoopEnv) -> None:
    """Without vision the answer never saw the picture, and the continuation's prompt says so, as the answer's did."""
    loop_env.run(CUT, content="Beschreib das Bild", attach=[_photo()])
    loop_env.go_on(GO_ON)
    told = json.dumps(loop_env.fake.calls[-1]["messages"], ensure_ascii=False)
    assert f"image 64{TIMES}48; not shown to the model" in told


def test_a_continuation_estimates_the_next_prompt_as_a_fresh_answer_does(loop_env: LoopEnv) -> None:
    """With vision on, the estimate after a Continue is the one a fresh answer of the same text stores.

    It counts what the next message is offered: the system prompt's vision lines, ``view_file`` and the attached
    picture's tokens. The continuation's own round stays blind and offers no tool.
    """
    loop_env.settings = dataclasses.replace(loop_env.settings, image_tokens=280)
    loop_env.run(CUT, content="Beschreib das Bild", vision=True, attach=[_photo()])
    assert loop_env.notices() == [{"code": "answer_cut"}]
    loop_env.go_on(GO_ON, vision=True)
    went_on = loop_env.fake.calls[-1]
    assert "tools" not in went_on and VISION not in went_on["messages"][0]["content"]
    assert not _image_urls(went_on["messages"])
    continued = _stored_estimate(loop_env)
    assert loop_env.stored() == "Kapitel 1 … und weiter."
    loop_env.again([text_chunk("Kapitel 1 … und weiter."), finish_chunk("stop")], vision=True)
    fresh = loop_env.fake.calls[-1]
    assert "view_file" in _tool_names(fresh) and VISION in fresh["messages"][0]["content"]
    assert _image_urls(fresh["messages"]) == [JPEG_URL]
    assert loop_env.stored() == "Kapitel 1 … und weiter."
    assert continued is not None and continued == _stored_estimate(loop_env)


# --- a question with a file to open: vllm's first round must call a tool ----------------------------------------------


def _choices(loop_env: LoopEnv) -> list[str | None]:
    return [call.get("tool_choice") for call in loop_env.fake.calls]


def test_a_question_with_a_document_asks_vllm_for_a_call_first(loop_env: LoopEnv) -> None:
    """An attached document must be opened: vllm's first round requires a call, the next is free again."""
    loop_env.run(_calls(READ_SALES), [text_chunk("Gelesen.")], attach=[_notes()])
    assert _choices(loop_env) == ["required", "auto"]


def test_a_picture_the_turn_does_not_see_asks_for_a_call(loop_env: LoopEnv) -> None:
    """A picture that does not go to the model as an image is opened with a tool, as a document is."""
    loop_env.run(_calls(READ_SALES), [text_chunk("Gesehen.")], attach=[_photo()])
    assert _choices(loop_env) == ["required", "auto"]


@pytest.mark.parametrize("case", ["no file", "a picture it sees", "ollama", "a follow-up"])
def test_a_first_round_is_free_without_a_file_to_open(loop_env: LoopEnv, case: str) -> None:
    """No file of the question to open, a picture already in the message, or a provider other than vllm: ``auto``."""
    if case == "no file":
        loop_env.run([text_chunk("Hallo!")])
    elif case == "a picture it sees":
        loop_env.run([text_chunk("Ein Hafen.")], vision=True, attach=[_photo()])
    elif case == "ollama":
        loop_env.settings = dataclasses.replace(loop_env.settings, inference_provider="ollama")
        loop_env.run([text_chunk("Ohne Pflicht.")], attach=[_notes()])
    else:
        loop_env.run(_calls(READ_SALES), [text_chunk("Gelesen.")], attach=[_notes()])
        loop_env.run([text_chunk("Und weiter.")], content="Was noch?")
        assert _choices(loop_env)[-1] == "auto"
        return
    assert _choices(loop_env) == ["auto"]


def test_a_refused_required_round_goes_again_free(loop_env: LoopEnv) -> None:
    """A router that refuses ``required`` before any text is asked once more with ``auto``; the turn goes on."""
    events = loop_env.run(_refused(), [text_chunk("Ohne Pflicht.")], attach=[_notes()])
    assert _choices(loop_env) == ["required", "auto"]
    assert events == [
        TokenEvent("Ohne Pflicht."),
        NoticeEvent("document_unread", file_id=_file_id(loop_env, NOTES), name=NOTES),
    ]
    assert loop_env.audit.log == ["model:1:error", "model:1:ok"]
    assert loop_env.stored() == "Ohne Pflicht."


def test_a_round_refused_again_without_required_is_the_model_error(loop_env: LoopEnv) -> None:
    """The free try refused too ends the turn as any refused round does, with the model error."""
    events = loop_env.run(_refused(), _refused(), attach=[_notes()])
    assert _choices(loop_env) == ["required", "auto"]
    assert events[-1] == ErrorEvent("model", "The model did not answer.")


# --- the chat's summary: the oldest turns folded at Send, before the first round -------------------------------------

SUMMARY = "## Wünsche\nAntworten auf Deutsch.\n\n## Protokoll\nLager 7 hat 40 Paletten."
SUMMARISED: Round = [text_chunk(SUMMARY), usage_chunk(30_000, 40, "served-model")]
OPENED = [StatusEvent("summarising"), StatusEvent("answering")]
#: An answer of about 20,000 tokens: alone, it is more than half the room of a round at the default context.
LONG_ANSWER = "Übersicht " * 6_000


def _summaries_on(env: LoopEnv, **overrides: Any) -> None:
    """Turn summaries on for the env's next runs, with any other settings."""
    env.settings = dataclasses.replace(env.settings, summary=True, **overrides)


def _chat_of(env: LoopEnv, turns: int, *, first: int = 0, answer: str = "Übersicht " * 400) -> list[str]:
    """Store earlier turns as the trim test does, about 2,800 tokens each, and return their answers' ids.

    Args:
        env: The chat.
        turns: How many.
        first: The number the first question starts with.
        answer: Each answer's text.

    Returns:
        The answers' ids, oldest first.
    """
    answers: list[str] = []
    for n in range(first, first + turns):
        env.store.add_user_message("user-a", CHAT, f"{n}: " + "Größe " * 700, [])
        answers.append(env.store.start_assistant_message(CHAT))
        env.store.finish_assistant_message(answers[-1], answer)
    return answers


def _told(call: dict[str, Any]) -> str:
    """Return everything a call's messages hold, as one text."""
    return json.dumps(call["messages"], ensure_ascii=False)


def _asked_first(messages: list[dict[str, Any]]) -> list[str]:
    """Return what each user message of a round starts with: an earlier question's number, or the question."""
    return [m["content"].split(":")[0] for m in messages if m["role"] == "user"]


def test_a_chat_that_would_lose_turns_is_summarised_before_the_first_round(loop_env: LoopEnv) -> None:
    """The oldest turns are folded, recorded and stored, then the first round reads the summary and no trim is told.

    The summariser gets no tool and no thinking, its own token cap, and no tool's arguments or results.
    """
    _summaries_on(loop_env)
    answers = _chat_of(loop_env, 14)
    loop_env.store.add_step(
        answers[0],
        id=str(uuid4()),
        position=0,
        round=1,
        call_id="call_7",
        tool="read_document",
        arguments=json.dumps({"path": f"{FOLDER}/lager-4711.xlsx"}),
        result=json.dumps({"text": "Geheimzahl 4711"}),
        status="ok",
    )
    events = loop_env.run(SUMMARISED, [text_chunk("Summe: 42")])
    assert events == [*OPENED, TokenEvent("Summe: 42")]
    summariser, answered = loop_env.fake.calls
    assert "tools" not in summariser and "tool_choice" not in summariser
    assert summariser["max_tokens"] == SUMMARY_TOKENS
    assert summariser["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert "0: Größe" in _told(summariser) and "4711" not in _told(summariser)
    assert "Lager 7 hat 40 Paletten." in answered["messages"][0]["content"]
    summary = loop_env.store.summary(CHAT)
    assert summary is not None and summary.content == SUMMARY
    assert 0 < summary.turns < 14 and summary.through == answers[summary.turns - 1]
    assert _asked_first(answered["messages"]) == [*(str(n) for n in range(summary.turns, 14)), "Summe der Spalte B"]
    assert loop_env.audit.log == [f"summary:1:{summary.turns}:ok", "model:1:ok"]
    assert loop_env.notices() == []


def test_the_newest_turn_stays_verbatim_after_a_summary(loop_env: LoopEnv) -> None:
    """The turn before the question is never folded, even when it alone keeps the chat over its target."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 5)
    _chat_of(loop_env, 1, first=5, answer=LONG_ANSWER)
    events = loop_env.run(SUMMARISED, [text_chunk("Summe: 42")])
    assert events == [*OPENED, TokenEvent("Summe: 42")]
    summariser = _told(loop_env.fake.calls[0])
    assert "4: Größe" in summariser and "5: Größe" not in summariser
    replayed = loop_env.sent(2)
    assert _asked_first(replayed) == ["5", "Summe der Spalte B"]
    assert replayed[-2] == {"role": "assistant", "content": LONG_ANSWER}
    assert replayed[-3]["content"] == "5: " + "Größe " * 700
    summary = loop_env.store.summary(CHAT)
    assert summary is not None and summary.turns == 5


def test_a_failed_summary_falls_back_to_the_trim(loop_env: LoopEnv, loguru_caplog: pytest.LogCaptureFixture) -> None:
    """A summary call that fails stores nothing, is recorded as failed, and the message goes on trimmed and told."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)
    events = loop_env.run(_router_error(), [text_chunk("Summe: 42")])
    assert events == [*OPENED, NoticeEvent("context_trimmed"), TokenEvent("Summe: 42")]
    assert loop_env.store.summary(CHAT) is None
    assert re.fullmatch(r"summary:1:\d+:error", loop_env.audit.log[0]) and loop_env.audit.log[1:] == ["model:1:ok"]
    assert loop_env.audit.passes == [None]
    assert "APIConnectionError" in loguru_caplog.text and "Größe" not in loguru_caplog.text
    assert EMPTY_PASS not in loguru_caplog.text


def test_an_empty_summary_is_not_stored_and_the_chat_is_trimmed(loop_env: LoopEnv) -> None:
    """A summariser that only thinks writes nothing to keep: the pass is recorded, and the message goes on trimmed."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)
    thought: Round = [reasoning_chunk("Ich fasse zusammen."), usage_chunk(30_000, 900, "served-model")]
    events = loop_env.run(thought, [text_chunk("Summe: 42")])
    assert events == [*OPENED, NoticeEvent("context_trimmed"), TokenEvent("Summe: 42")]
    assert loop_env.store.summary(CHAT) is None
    assert re.fullmatch(r"summary:1:\d+:ok", loop_env.audit.log[0]) and loop_env.audit.log[1:] == ["model:1:ok"]


#: What the log says of a pass that ended empty, neither stopped nor failed.
EMPTY_PASS = "wrote nothing"


def test_an_empty_summary_is_logged_once(loop_env: LoopEnv, loguru_caplog: pytest.LogCaptureFixture) -> None:
    """A pass that ends empty says so once per process, by its number alone: two such passes, one warning.

    A summariser that thinks however it is asked would otherwise cost a silent call per message.
    """
    _summaries_on(loop_env)
    loop_env.loop = loop_env._loop(loop_env.settings, loop_env.workbench)
    _chat_of(loop_env, 14)
    thought: Round = [reasoning_chunk("Ich fasse zusammen."), usage_chunk(30_000, 900, "served-model")]
    trimmed = [*OPENED, NoticeEvent("context_trimmed")]
    assert loop_env.run(thought, [text_chunk("Summe: 42")]) == [*trimmed, TokenEvent("Summe: 42")]
    assert loop_env.run(thought, [text_chunk("Summe: 43")], content="Und weiter?") == [
        *trimmed,
        TokenEvent("Summe: 43"),
    ]
    assert len(loop_env.fake.calls) == 4 and loop_env.store.summary(CHAT) is None
    warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
    empty = [warning for warning in warnings if EMPTY_PASS in warning]
    assert empty == [
        "Summary pass 1 wrote nothing; the message goes on trimmed. A model that thinks however it is asked "
        "writes no summary; later empty passes are not logged."
    ]
    for absent in ("Größe", "Übersicht", "Ich fasse", "Summe"):
        assert absent not in loguru_caplog.text


def test_a_summary_that_cannot_be_stored_falls_back_to_the_trim(
    loop_env: LoopEnv, monkeypatch: pytest.MonkeyPatch, loguru_caplog: pytest.LogCaptureFixture
) -> None:
    """A pass recorded but not stored ends the passes; the message goes on trimmed, its log naming the error's type."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("synthetic: the summary is not stored")

    monkeypatch.setattr(loop_env.store, "set_summary", broken)
    events = loop_env.run(SUMMARISED, [text_chunk("Summe: 42")])
    assert events == [*OPENED, NoticeEvent("context_trimmed"), TokenEvent("Summe: 42")]
    assert re.fullmatch(r"summary:1:\d+:ok", loop_env.audit.log[0]) and loop_env.audit.log[1:] == ["model:1:ok"]
    assert "Lager 7" not in loop_env.sent(2)[0]["content"]
    assert "RuntimeError" in loguru_caplog.text and "synthetic" not in loguru_caplog.text


def test_a_stop_during_the_summary_stores_nothing_and_starts_no_round(
    loop_env: LoopEnv, loguru_caplog: pytest.LogCaptureFixture
) -> None:
    """A stop in the summary's call ends the turn as a stop before the first token: no summary, no round.

    A stopped pass is no empty one: nothing is logged of it. A message with no round is no answer without a result
    either: no model error.
    """
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)

    def stop() -> Chunk:
        loop_env.cancel.set()
        return usage_chunk(30_000, 40, "served-model")

    events = loop_env.run([text_chunk(SUMMARY), finish_chunk("length"), stop], [text_chunk("nie")])
    assert events == OPENED and EMPTY_PASS not in loguru_caplog.text
    assert "without a result" not in loguru_caplog.text
    assert len(loop_env.fake.calls) == 1 and loop_env.store.summary(CHAT) is None
    stopped = loop_env.audit.passes[0]
    assert stopped is not None and stopped.stopped
    assert re.fullmatch(r"summary:1:\d+:ok", loop_env.audit.log[0]) and len(loop_env.audit.log) == 1
    assert loop_env.stored() == ""


def test_a_stop_after_a_stored_pass_starts_no_other(loop_env: LoopEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stop once a pass is stored keeps that pass, and no further pass or round goes to the model."""
    _summaries_on(loop_env, context_tokens=22_000)
    _chat_of(loop_env, 30)
    store_summary = loop_env.store.set_summary

    def stored_then_stopped(chat_id: str, *, through: str, content: str, turns: int) -> SummaryOut:
        kept = store_summary(chat_id, through=through, content=content, turns=turns)
        loop_env.cancel.set()
        return kept

    monkeypatch.setattr(loop_env.store, "set_summary", stored_then_stopped)
    events = loop_env.run(SUMMARISED, SUMMARISED, [text_chunk("nie")])
    assert events == OPENED and len(loop_env.fake.calls) == 1
    summary = loop_env.store.summary(CHAT)
    assert summary is not None and summary.content == SUMMARY
    assert re.fullmatch(r"summary:1:\d+:ok", loop_env.audit.log[0]) and len(loop_env.audit.log) == 1


def test_an_audit_failure_of_the_summary_ends_the_turn_and_stores_no_summary(loop_env: LoopEnv) -> None:
    """A summary whose record cannot be written is never stored, and the audit's error ends the turn."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)
    loop_env.audit.failing = {"summary"}
    with pytest.raises(AuditWriteError):
        loop_env.run(SUMMARISED, [text_chunk("nie")])
    assert loop_env.store.summary(CHAT) is None and len(loop_env.fake.calls) == 1
    assert loop_env.stored() == ""


@pytest.mark.parametrize("ended", ["stored", "empty"])
def test_the_wall_starts_after_the_summary(loop_env: LoopEnv, ended: str) -> None:
    """The time the summary took is not the tools', at the wall GHOSTWRITER_MESSAGE_WALL sets, however it ended.

    A summary that ran past that wall leaves the first round its tools, and the call its whole timeout.
    """
    _summaries_on(loop_env, message_wall_s=600.0)
    _chat_of(loop_env, 14)

    def late() -> Chunk:
        loop_env.clock.t = 600.0 + 30
        return usage_chunk(30_000, 40, "served-model")

    summarised = text_chunk(SUMMARY) if ended == "stored" else reasoning_chunk("Ich fasse zusammen.")
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run([summarised, late], _calls(READ_SALES), [text_chunk("Summe: 42")])
    assert events[:2] == OPENED and events[-1] == TokenEvent("Summe: 42")
    assert (loop_env.store.summary(CHAT) is not None) is (ended == "stored")
    assert loop_env.fake.calls[1]["tools"] and [call.timeout_s for call in loop_env.workbench.calls] == [150.0]


@pytest.mark.parametrize(("elapsed", "timeout"), [(151.0, 149.0), (290.0, 10.0), (291.0, None)])
def test_the_tool_cutoff_counts_from_the_end_of_the_summary(
    loop_env: LoopEnv, elapsed: float, timeout: float | None
) -> None:
    """After a summary of 200 s, a call takes what is left of the 300 s wall counted from the summary's end.

    It goes while 10 s of that are left; later, it is refused unsent and the next round is offered no tools.
    """
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)

    def late() -> Chunk:
        loop_env.clock.t = 200.0
        return usage_chunk(30_000, 40, "served-model")

    loop_env.audit.on_model = lambda round: _at(loop_env.clock, 200.0 + elapsed)() if round == 1 else None
    loop_env.workbench.answers = [RESULT]
    loop_env.run([text_chunk(SUMMARY), late], _calls(READ_SALES), [text_chunk("Summe: 42")])
    assert [call.timeout_s for call in loop_env.workbench.calls] == ([] if timeout is None else [timeout])
    assert ("tools" in loop_env.fake.calls[2]) is (timeout is not None)
    if timeout is None:
        assert json.loads(loop_env.sent(3)[-1]["content"])["error"] == "no_time"


def test_an_answer_round_stopped_after_a_summary_is_a_stop(
    loop_env: LoopEnv, loguru_caplog: pytest.LogCaptureFixture
) -> None:
    """A stop in the first answer round, before any text, keeps the summary and is a stop, never the model error."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)

    def stop() -> Chunk:
        loop_env.cancel.set()
        return text_chunk("nie")

    events = loop_env.run(SUMMARISED, [stop, finish_chunk("stop")])
    assert events == OPENED and loop_env.stored() == ""
    assert loop_env.store.summary(CHAT) is not None
    stopped = loop_env.audit.rounds[-1]
    assert stopped is not None and stopped.stopped and not stopped.text
    assert "without a result" not in loguru_caplog.text


@pytest.mark.parametrize("ended", ["failed", "empty"])
def test_a_trimmed_message_after_a_summary_that_gave_way_ends_as_any_other(loop_env: LoopEnv, ended: str) -> None:
    """A pass that failed or wrote nothing leaves the message trimmed, and its rounds under the usual rules.

    A last round that says nothing is the model error, after the trim's notice.
    """
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)
    thought: Round = [reasoning_chunk("Ich fasse zusammen."), usage_chunk(30_000, 900, "served-model")]
    events = loop_env.run(_router_error() if ended == "failed" else thought, [])
    assert events == [*OPENED, NoticeEvent("context_trimmed"), ErrorEvent("model", MODEL_ERROR)]
    assert loop_env.store.summary(CHAT) is None


def test_passes_are_capped_and_each_is_stored(loop_env: LoopEnv) -> None:
    """A chat far over its budget folds in three passes at most, each read by the next and stored; the rest is trimmed.

    Every pass fits the budget of a round without thinking.
    """
    _summaries_on(loop_env, context_tokens=22_000)
    _chat_of(loop_env, 30)
    past, _ = loop_env.store.past_turns(CHAT, before_position=10**6)
    plain = prompt_tokens(22_000, reasoning=False)
    batches = pass_batches(past, budget=plain)[:MAX_SUMMARY_PASSES]
    texts = [f"## Wünsche\nKurz.\n\n## Protokoll\nTeil {n} der Lagerliste." for n in (1, 2, 3)]
    rounds: list[Round] = [[text_chunk(text), usage_chunk(12_000, 40, "served-model")] for text in texts]
    events = loop_env.run(*rounds, [text_chunk("Summe: 42")])
    assert events == [*OPENED, NoticeEvent("context_trimmed"), TokenEvent("Summe: 42")]
    calls = loop_env.fake.calls
    assert len(calls) == 4 and len(batches) == MAX_SUMMARY_PASSES
    assert loop_env.audit.log == [
        *(f"summary:{n}:{len(batch)}:ok" for n, batch in enumerate(batches, start=1)),
        "model:1:ok",
    ]
    assert texts[0] in calls[1]["messages"][1]["content"] and texts[1] in calls[2]["messages"][1]["content"]
    assert texts[0] not in calls[0]["messages"][1]["content"] and texts[2] in calls[3]["messages"][0]["content"]
    for call in calls[:3]:
        assert estimate_tokens(call["messages"]) <= plain
    summary = loop_env.store.summary(CHAT)
    assert summary is not None and summary.content == texts[2]
    assert summary.turns == sum(len(batch) for batch in batches) and summary.through == batches[-1][-1].end_id


def test_a_question_alone_over_the_budget_folds_nothing(
    loop_env: LoopEnv, loguru_caplog: pytest.LogCaptureFixture
) -> None:
    """A question that leaves no room for any turn calls no summariser: the round goes as before, trimmed and told.

    Folding could not make room for it, and would move the anchor for nothing. The over-budget warning is logged once.
    """
    _summaries_on(loop_env)
    _chat_of(loop_env, 3)
    events = loop_env.run([text_chunk("Zu lang.")], content="Größe " * 20_000)
    assert events == [NoticeEvent("context_trimmed"), TokenEvent("Zu lang.")]
    assert len(loop_env.fake.calls) == 1 and loop_env.audit.log == ["model:1:ok"]
    assert loop_env.store.summary(CHAT) is None
    warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "over the prompt budget" in warnings[0]


def test_a_summary_rolls_over_the_one_stored(loop_env: LoopEnv) -> None:
    """A chat with a summary folds on from it: the pass reads it, and the new one covers its turns and the folded."""
    earlier = "## Wünsche\nKurz antworten.\n\n## Protokoll\nKai 3 ist gesperrt."
    _summaries_on(loop_env)
    first = _chat_of(loop_env, 3)
    loop_env.store.set_summary(CHAT, through=first[-1], content=earlier, turns=3)
    later = _chat_of(loop_env, 14, first=3)
    events = loop_env.run(SUMMARISED, [text_chunk("Summe: 42")])
    assert events == [*OPENED, TokenEvent("Summe: 42")]
    summariser, answered = loop_env.fake.calls
    asked = summariser["messages"][1]["content"]
    assert asked.startswith(f"<summary>\n{earlier}\n</summary>")
    assert "User: 3: Größe" in asked and not any(f"User: {n}: Größe" in asked for n in range(3))
    folded = re.fullmatch(r"summary:1:(\d+):ok", loop_env.audit.log[0])
    assert folded is not None
    count = int(folded.group(1))
    summary = loop_env.store.summary(CHAT)
    assert summary is not None and summary.content == SUMMARY
    assert summary.turns == 3 + count and summary.through == later[count - 1]
    assert _asked_first(answered["messages"]) == [*(str(n) for n in range(3 + count, 17)), "Summe der Spalte B"]
    assert "Kai 3" not in answered["messages"][0]["content"]


def test_summaries_off_never_call_the_summariser(loop_env: LoopEnv) -> None:
    """With summaries off, a long chat is trimmed and told as before, and no summary call is made."""
    _chat_of(loop_env, 30)
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert len(loop_env.fake.calls) == 2 and events[0] == NoticeEvent("context_trimmed")
    assert not any(isinstance(e, StatusEvent) for e in events) and loop_env.store.summary(CHAT) is None


def test_a_thinned_chat_is_told_once(loop_env: LoopEnv) -> None:
    """Earlier turns that fit only without their tool rounds are told thinned, once, before any text; none is folded."""
    _summaries_on(loop_env)
    answers = _chat_of(loop_env, 10)
    for n, answer in enumerate(answers):
        loop_env.store.add_step(
            answer,
            id=str(uuid4()),
            position=0,
            round=1,
            call_id=f"call_{n}",
            tool="read_document",
            arguments=json.dumps({"path": f"{FOLDER}/teil-{n}.pdf", "note": "x" * 1_900}),
            result=json.dumps({"text": "Zeile " * 400}),
            status="ok",
        )
    loop_env.workbench.answers = [RESULT]
    events = loop_env.run(_calls(READ_SALES), [text_chunk("Summe: 42")])
    assert events[0] == NoticeEvent("context_thinned")
    assert [e for e in events if isinstance(e, NoticeEvent)] == [NoticeEvent("context_thinned")]
    assert not any(isinstance(e, StatusEvent) for e in events) and len(loop_env.fake.calls) == 2
    assert loop_env.notices() == [{"code": "context_thinned"}]
    assert _questions(loop_env.sent(1)) == 11


#: A tool result of about 5,400 tokens, near the most a round keeps of one.
BIG_RESULT = ToolResult(json.dumps({"text": "Zeile " * 2_700}), ())


def test_a_later_round_that_leaves_turns_out_is_told_there_once(loop_env: LoopEnv) -> None:
    """A tool result that takes the room of earlier turns is told with the round that first leaves them out.

    The first round replays every turn and tells nothing; the second, holding the result, leaves turns out and tells
    it before its text; the third, as short of room, tells nothing again. The notice is stored with the answer.
    """
    _chat_of(loop_env, 11)
    loop_env.workbench.answers = [BIG_RESULT, RESULT]
    events = loop_env.run(_calls(READ_SALES), _calls(READ_SALES), [text_chunk("Summe: 42")])
    assert _questions(loop_env.sent(1)) == 12
    assert _questions(loop_env.sent(2)) < 12 and _questions(loop_env.sent(3)) < 12
    assert [e for e in events if isinstance(e, NoticeEvent)] == [NoticeEvent("context_trimmed")]
    told = events.index(NoticeEvent("context_trimmed"))
    assert isinstance(events[0], StepEvent) and told < events.index(TokenEvent("Summe: 42"))
    assert loop_env.notices() == [{"code": "context_trimmed"}]


def test_a_later_round_that_thins_turns_is_told_there_once(loop_env: LoopEnv) -> None:
    """Earlier turns sent whole by the first round and without their tool rounds by a later one are told thinned."""
    answers = _chat_of(loop_env, 7)
    for n, answer in enumerate(answers):
        loop_env.store.add_step(
            answer,
            id=str(uuid4()),
            position=0,
            round=1,
            call_id=f"call_{n}",
            tool="read_document",
            arguments=json.dumps({"path": f"{FOLDER}/teil-{n}.pdf", "note": "x" * 1_900}),
            result=json.dumps({"text": "Zeile " * 400}),
            status="ok",
        )
    loop_env.workbench.answers = [BIG_RESULT, RESULT]
    events = loop_env.run(_calls(READ_SALES), _calls(READ_SALES), [text_chunk("Summe: 42")])
    replayed = [sum(m["role"] == "tool" for m in loop_env.sent(n)) for n in (1, 2, 3)]
    assert replayed[0] == 7 and replayed[1] - 1 < 7
    assert all(_questions(loop_env.sent(n)) == 8 for n in (1, 2, 3))
    assert [e for e in events if isinstance(e, NoticeEvent)] == [NoticeEvent("context_thinned")]
    assert isinstance(events[0], StepEvent)
    assert loop_env.notices() == [{"code": "context_thinned"}]


def test_a_continuation_that_leaves_turns_out_tells_it(loop_env: LoopEnv) -> None:
    """A continuation whose answer so far takes the room of earlier turns tells the trim, kept with the answer."""
    _chat_of(loop_env, 9)
    loop_env.run([text_chunk("Kapitel " * 4_000), finish_chunk("length")])
    assert _questions(loop_env.sent(1)) == 10 and loop_env.notices() == [{"code": "answer_cut"}]
    assert loop_env.go_on(GO_ON) == [NoticeEvent("context_trimmed"), TokenEvent(" weiter.")]
    assert _questions(loop_env.sent(2)) < 10
    assert loop_env.notices() == [{"code": "context_trimmed"}]


def _cramped(env: LoopEnv, **overrides: Any) -> None:
    """Give the env the smallest context: 8,000 tokens for a reasoning round's prompt, 16,000 for a plain one's."""
    env.settings = dataclasses.replace(env.settings, context_tokens=22_000, **overrides)


#: A question of about 9,000 tokens: over a reasoning round's prompt at the smallest context, within a plain one's.
NO_ROOM_QUESTION = "Größe " * 4_500
NO_ROOM_TOLD = [NoticeEvent("context_trimmed"), NoticeEvent("reasoning_no_room")]


@pytest.mark.parametrize("summaries", [False, True], ids=["summaries-off", "summaries-on"])
def test_reasoning_that_leaves_no_room_is_told_with_the_trim(loop_env: LoopEnv, summaries: bool) -> None:
    """A reasoning message with no room for any turn, which a plain one would have, says so after the trim.

    Summaries on or off: no summary could make room, so none is asked for.
    """
    _cramped(loop_env, summary=summaries)
    _chat_of(loop_env, 2)
    events = loop_env.run([text_chunk("Knapp.")], content=NO_ROOM_QUESTION, reasoning=True)
    assert events == [*NO_ROOM_TOLD, TokenEvent("Knapp.")]
    assert len(loop_env.fake.calls) == 1 and _questions(loop_env.sent(1)) == 1
    assert loop_env.notices() == [{"code": "context_trimmed"}, {"code": "reasoning_no_room"}]


def test_no_room_is_not_laid_on_reasoning_without_it(loop_env: LoopEnv) -> None:
    """The same message without reasoning has room, and tells nothing of reasoning."""
    _cramped(loop_env)
    _chat_of(loop_env, 2)
    events = loop_env.run([text_chunk("Knapp.")], content=NO_ROOM_QUESTION)
    assert NoticeEvent("reasoning_no_room") not in events and _questions(loop_env.sent(1)) > 1


def test_no_room_is_not_laid_on_reasoning_when_a_plain_round_has_none_either(loop_env: LoopEnv) -> None:
    """A question over a plain round's budget too is trimmed as any other: turning reasoning off would not help."""
    _chat_of(loop_env, 2)
    events = loop_env.run([text_chunk("Zu lang.")], content="Größe " * 20_000, reasoning=True)
    assert events == [NoticeEvent("context_trimmed"), TokenEvent("Zu lang.")]


def test_a_reasoning_trim_with_room_says_nothing_of_reasoning(loop_env: LoopEnv) -> None:
    """A reasoning message that has room for some turns and leaves others out is a trim alone."""
    _chat_of(loop_env, 12)
    events = loop_env.run([text_chunk("Summe: 42")], reasoning=True)
    assert events == [NoticeEvent("context_trimmed"), TokenEvent("Summe: 42")]
    assert 1 < _questions(loop_env.sent(1)) < 13


def test_a_summary_that_gives_way_is_told_as_a_trim(loop_env: LoopEnv) -> None:
    """A round with no room for the chat's summary leaves it out and tells the trim, though no turn was left out."""
    answers = _chat_of(loop_env, 2)
    loop_env.store.set_summary(CHAT, through=answers[-1], content=SUMMARY, turns=2)
    _cramped(loop_env)
    events = loop_env.run([text_chunk("Knapp.")], content=NO_ROOM_QUESTION, reasoning=True)
    assert "Lager 7" not in loop_env.sent(1)[0]["content"] and _questions(loop_env.sent(1)) == 1
    assert events == [*NO_ROOM_TOLD, TokenEvent("Knapp.")]


def test_a_reasoning_message_compacts_on_its_own_budget(loop_env: LoopEnv) -> None:
    """A chat that fits a plain round but not a reasoning one is summarised for the reasoning message only."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 10)
    assert loop_env.run([text_chunk("Gut.")]) == [TokenEvent("Gut.")]
    events = loop_env.run(SUMMARISED, [text_chunk("Summe: 42")], reasoning=True)
    assert events == [*OPENED, TokenEvent("Summe: 42")]
    _, summariser, reasoned = loop_env.fake.calls
    assert summariser["max_tokens"] == SUMMARY_TOKENS
    assert summariser["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert reasoned["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert estimate_tokens(reasoned["messages"]) + estimate_tokens(reasoned["tools"]) <= REASONING_PROMPT_TOKENS
    assert loop_env.store.summary(CHAT) is not None


def test_a_continuation_reads_the_summary_and_replays_only_turns_after_it(loop_env: LoopEnv) -> None:
    """Continue sends what the answer was written from: the summary, then the turns after its anchor."""
    answers = _chat_of(loop_env, 6)
    loop_env.store.set_summary(CHAT, through=answers[3], content=SUMMARY, turns=4)
    loop_env.run(CUT)
    assert _asked_first(loop_env.sent(1)) == ["4", "5", "Summe der Spalte B"]
    assert loop_env.go_on(GO_ON) == [TokenEvent(" weiter.")]
    went_on = loop_env.sent(2)
    assert "Lager 7 hat 40 Paletten." in went_on[0]["content"]
    assert _asked_first(went_on) == ["4", "5", "Summe der Spalte B"]
    assert went_on[-1] == {"role": "assistant", "content": "Kapitel 1 … und"}
    past, _ = loop_env.store.past_turns(CHAT, before_position=10**6)
    assert [turn.question.split(":")[0] for turn in past] == ["4", "5", "Summe der Spalte B"]
    estimate = next_prompt_tokens(went_on[0]["content"], loop_env.fake.calls[0]["tools"], past)
    assert _stored_estimate(loop_env) == estimate


def test_a_continuation_never_compacts_nor_ends_as_an_answer_without_a_result(loop_env: LoopEnv) -> None:
    """Continue in a chat over its budget, summaries on, folds nothing; its round, offered no tool, is no model error.

    A stray call after its text is not run, and the text it wrote is the answer's: the cut is gone.
    """
    _chat_of(loop_env, 14)
    loop_env.run(CUT)
    assert loop_env.notices() == [{"code": "context_trimmed"}, {"code": "answer_cut"}]
    _summaries_on(loop_env)
    stray = [call_chunk(0, "call_0", "read_document", READ_SALES), finish_chunk("tool_calls")]
    events = loop_env.go_on([text_chunk(" weiter."), *stray, usage_chunk(900, 40, "served-model")])
    assert events == [TokenEvent(" weiter.")]
    assert len(loop_env.fake.calls) == 2 and loop_env.store.summary(CHAT) is None and loop_env.workbench.calls == []
    assert loop_env.stored() == "Kapitel 1 … und weiter." and loop_env.notices() == [{"code": "context_trimmed"}]


def test_a_regenerated_answer_reads_the_summary(loop_env: LoopEnv) -> None:
    """Regenerate drops only the latest answer, after the anchor: the summary stays, and the new answer reads it."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)
    loop_env.run(SUMMARISED, [text_chunk("Summe: 42")])
    summary = loop_env.store.summary(CHAT)
    assert loop_env.again([text_chunk("Summe: 43")]) == [TokenEvent("Summe: 43")]
    assert len(loop_env.fake.calls) == 3 and loop_env.store.summary(CHAT) == summary
    assert "Lager 7 hat 40 Paletten." in loop_env.sent(3)[0]["content"]
    assert _asked_first(loop_env.sent(3)) == _asked_first(loop_env.sent(2))


def test_the_estimate_falls_after_a_summary(loop_env: LoopEnv) -> None:
    """The estimate stored with the answer counts the summary and the turns after it: about half the budget."""
    _summaries_on(loop_env)
    _chat_of(loop_env, 14)
    outcome = TurnOutcome()
    loop_env.run(SUMMARISED, [text_chunk("Summe: 42")], outcome=outcome)
    budget = prompt_tokens(loop_env.settings.context_tokens, reasoning=False)
    assert outcome.context_estimate is not None and outcome.context_estimate < 0.6 * budget
    assert _stored_estimate(loop_env) == outcome.context_estimate == _estimate_after(loop_env)


def test_the_target_warning_is_logged_once(loop_env: LoopEnv, loguru_caplog: pytest.LogCaptureFixture) -> None:
    """A fold that cannot meet its target says so once per process, naming the setting, never a turn's text.

    Both messages keep a newest turn longer than half the room, so neither fold meets the target.
    """
    _summaries_on(loop_env)
    loop_env.loop = loop_env._loop(loop_env.settings, loop_env.workbench)
    _chat_of(loop_env, 5)
    _chat_of(loop_env, 1, first=5, answer=LONG_ANSWER)
    assert loop_env.run(SUMMARISED, [text_chunk("Summe: 42")]) == [*OPENED, TokenEvent("Summe: 42")]
    _chat_of(loop_env, 1, first=6)
    _chat_of(loop_env, 1, first=7, answer=LONG_ANSWER)
    assert loop_env.run(SUMMARISED, [text_chunk("Summe: 43")], content="Und weiter?") == [
        *OPENED,
        TokenEvent("Summe: 43"),
    ]
    assert len(loop_env.fake.calls) == 4
    warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "GHOSTWRITER_CONTEXT_TOKENS" in warnings[0]
    assert "Größe" not in loguru_caplog.text and "Lager" not in loguru_caplog.text
