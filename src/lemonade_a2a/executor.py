from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types import Message, Part, Task, TaskState, TaskStatus
from a2a.utils.errors import ContentTypeNotSupportedError, InvalidParamsError
from google.protobuf.json_format import MessageToDict

from .conversations import ConversationStore
from .lemonade_client import (
    BackendStreamError,
    Delta,
    LemonadeClient,
    describe_stream_error,
)
from .telemetry import NOOP, Telemetry, truncate

LOG = logging.getLogger("lemonade_a2a.executor")

ARTIFACT_NAME = "lemonade-response"
REASONING_ARTIFACT_NAME = "lemonade-reasoning"
REASONING_MODES = ("drop", "artifact")
DEFAULT_MAX_FILE_BYTES = 512 * 1024
# Files whose bytes are text: decoded and given to the model inside a <file> fence.
TEXT_MEDIA_TYPES = (
    "text/plain",
    "text/markdown",
    "text/csv",
    "text/html",
    "text/xml",
    "application/json",
    "application/xml",
    "application/yaml",
    "application/x-yaml",
)
# Images go to the model as OpenAI-style image_url parts (needs a vision model).
IMAGE_MEDIA_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")


def accepted_media_types(*, files: bool, images: bool) -> list[str]:
    """Input modes for the Agent Card (the SDK refuses parts of any other media type)."""
    modes = ["text"]
    if files:
        modes += [*TEXT_MEDIA_TYPES, *(IMAGE_MEDIA_TYPES if images else ())]
    return modes


def normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One leading system message and alternating turns, as strict chat templates require.

    Some models' templates (Gemma, for one) refuse a second system message or two user
    turns in a row, and a composed prompt (agent instructions + a caller's system prompt +
    history) easily has both. System texts are joined, in order, into the first message;
    consecutive text turns of the same role are joined; a turn with image parts is kept as is.
    """
    systems = [m["content"] for m in messages if m.get("role") == "system" and m.get("content")]
    result: list[dict[str, Any]] = (
        [{"role": "system", "content": "\n\n".join(str(text) for text in systems)}]
        if systems
        else []
    )
    for message in messages:
        if message.get("role") == "system":
            continue
        previous = result[-1] if result else None
        if (
            previous is not None
            and previous["role"] == message["role"]
            and isinstance(previous["content"], str)
            and isinstance(message["content"], str)
        ):
            previous["content"] = f"{previous['content']}\n\n{message['content']}"
        else:
            result.append(dict(message))
    return result


def _fence(label: str, body: str) -> str:
    label = re.sub(r'["<>\r\n]', "_", label)[:120]
    body = re.sub(r"</?\s*file\b", "[file]", body, flags=re.IGNORECASE)
    return f'<file name="{label}">\n{body}\n</file>'


@dataclass
class Turn:
    """One incoming message, read and checked, plus what the task should end with."""

    text: str  # the user's text, followed by any text files and data parts in <file> fences
    images: list[str] = field(default_factory=list)  # data: URLs (LEMONADE_A2A_FILE_IMAGES)
    parts: list[Part] = field(default_factory=list)  # file/data parts as received (to forward)
    owner: str = ""  # authenticated caller: conversation memory is per caller
    context_id: str = ""
    task_id: str = ""
    # Earlier turns supplied by the caller (OpenAI-style requests carry the whole
    # conversation); None means "use conversation memory".
    history: list[dict[str, Any]] | None = None
    # Set while executing:
    question: str = ""  # non-empty: the task ends INPUT_REQUIRED with this question
    artifacts: list[tuple[str, list[Part]]] = field(default_factory=list)  # extra outputs

    def user_message(self, text: str | None = None) -> dict[str, Any]:
        content = self.text if text is None else text
        if not self.images:
            return {"role": "user", "content": content}
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": content},
                *({"type": "image_url", "image_url": {"url": url}} for url in self.images),
            ],
        }


DEFAULT_MAX_INPUT_CHARS = 100_000
DEFAULT_MAX_INPUT_PARTS = 32
DEFAULT_MAX_TASK_SECONDS = 600.0
DEFAULT_MAX_CONCURRENT_TASKS = 8

NO_ANSWER_TEXT = (
    "Lemonade returned reasoning but no answer; the model may have run out of output budget."
)


def describe_backend_error(exc: httpx.HTTPError) -> str:
    """Client-safe failure text; raw exception details stay in the server log."""
    if isinstance(exc, httpx.TimeoutException):
        return "Lemonade did not respond in time."
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Lemonade rejected the request (HTTP {exc.response.status_code})."
    return "Lemonade backend is unavailable."


class NoAnswerError(Exception):
    """The model produced reasoning but never an answer."""


class BusyError(RuntimeError):
    """The concurrency cap is reached."""


@dataclass
class _Progress:
    """What a task has streamed so far, so a failure can close its artifacts cleanly."""

    artifact_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    emitted: bool = False
    closed: bool = False
    reasoning_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    reasoning_seen: bool = False
    reasoning_emitted: bool = False
    reasoning_closed: bool = False
    started: float = field(default_factory=time.perf_counter)
    last_chunk_at: float = 0.0
    response: list[str] = field(default_factory=list)
    response_chars: int = 0
    answer: list[str] = field(default_factory=list)  # kept (bounded) for conversation memory
    answer_chars: int = 0


async def _close_reasoning_artifact(updater: TaskUpdater, progress: _Progress) -> None:
    if progress.reasoning_emitted and not progress.reasoning_closed:
        await updater.add_artifact(
            parts=[Part(text="")],
            artifact_id=progress.reasoning_id,
            name=REASONING_ARTIFACT_NAME,
            metadata={"lemonade_a2a.kind": "reasoning"},
            append=True,
            last_chunk=True,
        )
        progress.reasoning_closed = True


async def _close_partial_artifact(updater: TaskUpdater, progress: _Progress) -> None:
    await _close_reasoning_artifact(updater, progress)
    if progress.emitted and not progress.closed:
        await updater.add_artifact(
            parts=[Part(text="")],
            artifact_id=progress.artifact_id,
            name=ARTIFACT_NAME,
            append=True,
            last_chunk=True,
        )
        progress.closed = True


class LemonadeAgentExecutor(AgentExecutor):
    """Execute A2A text tasks using a Lemonade OpenAI-compatible endpoint.

    Active inference coroutines are tracked by A2A task id so a protocol-level
    cancel request can stop the local streaming request instead of only changing
    task metadata. Backend failures end the task in ``TASK_STATE_FAILED`` rather
    than surfacing as a protocol-level internal error.

    Resource bounds: input size/parts, a wall-clock deadline per task and a cap
    on concurrently running tasks (excess tasks are ``REJECTED``). A client that
    disconnects from a stream does not cancel its task (A2A tasks outlive
    connections and can be resubscribed); the deadline bounds abandoned work and
    ``CancelTask`` stops it explicitly. ``cancel_on_disconnect`` opts into the
    opposite policy for the streaming request that started a task: when that
    client goes away the task is cancelled like an explicit ``CancelTask``.

    A stream that fails part-way (backend error or deadline) closes its artifact
    with ``last_chunk`` before the task becomes ``FAILED``, so clients never see
    an artifact that is left open.

    A reasoning model's thinking (``reasoning_content``) is not part of the answer:
    it is dropped (``reasoning="drop"``, default) or, opt-in, streamed as a separate
    ``lemonade-reasoning`` artifact (``reasoning="artifact"``). A response that is
    all reasoning and no answer fails the task instead of completing empty.
    """

    def __init__(
        self,
        client: LemonadeClient,
        *,
        max_input_chars: int = DEFAULT_MAX_INPUT_CHARS,
        max_input_parts: int = DEFAULT_MAX_INPUT_PARTS,
        max_task_seconds: float = DEFAULT_MAX_TASK_SECONDS,
        max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS,
        cancel_on_disconnect: bool = False,
        reasoning: str = "drop",
        telemetry: Telemetry = NOOP,
        accept_files: bool = False,
        accept_images: bool = False,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        conversations: ConversationStore | None = None,
    ) -> None:
        if reasoning not in REASONING_MODES:
            raise ValueError(f"reasoning must be one of {', '.join(REASONING_MODES)}")
        self.client = client
        self.max_input_chars = max_input_chars
        self.max_input_parts = max_input_parts
        self.max_task_seconds = max_task_seconds
        self.max_concurrent_tasks = max_concurrent_tasks
        self.cancel_on_disconnect = cancel_on_disconnect
        self.reasoning = reasoning
        self.telemetry = telemetry
        self.accept_files = accept_files
        self.accept_images = accept_images
        self.max_file_bytes = max_file_bytes
        # Memory is off unless a store is given (the server builds one from the settings).
        self.conversations = (
            ConversationStore(max_turns=0) if conversations is None else conversations
        )
        self._active: dict[str, asyncio.Task[None]] = {}
        self._active_lock = asyncio.Lock()

    def _read_part(self, part: Part, files: list[str], images: list[str]) -> None:
        """Add one non-text part to the turn, or refuse it."""
        kind = part.WhichOneof("content")
        if not self.accept_files or kind not in ("raw", "url", "data"):
            raise ContentTypeNotSupportedError()
        label = part.filename or part.media_type or kind
        if kind == "data":
            body = json.dumps(MessageToDict(part.data), ensure_ascii=False, indent=1)
            if len(body.encode("utf-8")) > self.max_file_bytes:
                # Data parts are inlined into the prompt like a file: same bound.
                raise InvalidParamsError(f"Data part exceeds the {self.max_file_bytes} byte limit")
            files.append(_fence(label, body))
            return
        if kind == "url":
            # Not fetched (no server-side fetching, see docs/security.md); the model sees the
            # reference and marketplace agents receive the part itself.
            files.append(f"[file {label!r} at {part.url}]")
            return
        if len(part.raw) > self.max_file_bytes:
            raise InvalidParamsError(f"File exceeds the {self.max_file_bytes} byte limit")
        media = part.media_type.split(";", 1)[0].strip().lower()
        if media in IMAGE_MEDIA_TYPES:
            if not self.accept_images:
                raise ContentTypeNotSupportedError()
            images.append(f"data:{media};base64,{base64.b64encode(part.raw).decode('ascii')}")
            return
        if media and media not in TEXT_MEDIA_TYPES:
            raise ContentTypeNotSupportedError()
        try:
            files.append(_fence(label, part.raw.decode("utf-8")))
        except UnicodeDecodeError as exc:
            raise ContentTypeNotSupportedError() from exc

    def _read_turn(self, context: RequestContext, message: Message) -> Turn:
        try:
            if len(message.parts) > self.max_input_parts:
                raise InvalidParamsError(f"Input exceeds {self.max_input_parts} parts")
            texts: list[str] = []
            files: list[str] = []
            images: list[str] = []
            forward: list[Part] = []
            for part in message.parts:
                if part.WhichOneof("content") == "text":
                    texts.append(part.text)
                    continue
                self._read_part(part, files, images)
                forward.append(part)
            query = "\n".join(texts)
            if not query.strip() and not files and not images:
                raise InvalidParamsError("A2A request did not contain non-empty text input")
            text = "\n\n".join(item for item in (query, *files) if item)
            if len(text) > self.max_input_chars:
                raise InvalidParamsError(
                    f"Input exceeds the {self.max_input_chars} character limit"
                )
        except (InvalidParamsError, ContentTypeNotSupportedError):
            self.telemetry.rejected("invalid")
            raise
        call_context = getattr(context, "call_context", None)
        user = getattr(getattr(call_context, "user", None), "user_name", "") or ""
        return Turn(
            text=text,
            images=images,
            parts=forward,
            owner=user,
            context_id=getattr(context, "context_id", None) or "",
            task_id=getattr(context, "task_id", None) or "",
        )

    def _validated_query(self, context: RequestContext, message: Message) -> str:
        """The checked input text (kept for callers of the previous API)."""
        return self._read_turn(context, message).text

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        task_id = context.task_id
        context_id = context.context_id
        if message is None or not task_id or not context_id:
            raise InvalidParamsError("A2A request is missing message/task/context identifiers")

        turn = self._read_turn(context, message)
        telemetry = self.telemetry
        with telemetry.span(
            "a2a.task.execute",
            attributes={
                "a2a.task.id": task_id if telemetry.captures_metadata else None,
                "a2a.context.id": context_id if telemetry.captures_metadata else None,
                "a2a.input.chars": len(turn.text),
            },
        ) as span:
            telemetry.remember_task(task_id, span.get_span_context())
            if telemetry.captures_content:
                telemetry.event(
                    span,
                    "lemonade_a2a.prompt",
                    content=truncate(turn.text, telemetry.content_max_chars),
                )
            await self._execute(context, event_queue, message, task_id, context_id, turn, span)

    async def _execute(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        message: Message,
        task_id: str,
        context_id: str,
        turn: Turn,
        span,
    ) -> None:
        telemetry = self.telemetry
        current = asyncio.current_task()
        async with self._active_lock:
            busy = len(self._active) >= self.max_concurrent_tasks
            if current is not None and not busy:
                self._active[task_id] = current

        outcome = "failed"
        work_started = False
        started_at = time.perf_counter()
        try:
            if getattr(context, "current_task", None) is None:
                await event_queue.enqueue_event(
                    Task(
                        id=task_id,
                        context_id=context_id,
                        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                        history=[message],
                    )
                )
            # else: a reply to this task's INPUT_REQUIRED; the SDK has already added the
            # message to the stored task, which must keep its history and artifacts.
            updater = TaskUpdater(
                event_queue=event_queue,
                task_id=task_id,
                context_id=context_id,
            )
            if busy:
                telemetry.rejected("concurrency")
                outcome = "rejected"
                await updater.reject(
                    updater.new_agent_message(
                        [Part(text="Too many concurrent tasks; retry later.")]
                    )
                )
                return
            await updater.start_work()
            work_started = True
            telemetry.task_started()

            watcher, fired = self._watch_disconnect(context, event_queue, span)
            progress = _Progress()
            try:
                async with asyncio.timeout(self.max_task_seconds):
                    await self._stream_artifact(updater, turn, progress, span)
            except TimeoutError:
                LOG.warning(
                    "Task %s exceeded %.0fs deadline",
                    task_id,
                    self.max_task_seconds,
                    extra={"event": "task.deadline"},
                )
                telemetry.event(span, "deadline", seconds=self.max_task_seconds)
                telemetry.fail(span, "task exceeded its time limit")
                await self._fail(updater, progress, "Task exceeded its time limit.")
                return
            except httpx.HTTPError as exc:
                LOG.warning(
                    "Lemonade request failed for task %s: %r",
                    task_id,
                    exc,
                    extra={"event": "backend.error"},
                )
                text = describe_backend_error(exc)
                telemetry.fail(span, text)
                await self._fail(updater, progress, text)
                return
            except NoAnswerError:
                LOG.warning(
                    "Lemonade returned only reasoning for task %s",
                    task_id,
                    extra={"event": "backend.no_answer"},
                )
                telemetry.fail(span, NO_ANSWER_TEXT)
                await self._fail(updater, progress, NO_ANSWER_TEXT)
                return
            except BackendStreamError as exc:  # error event inside a 200 stream
                LOG.warning(
                    "Lemonade reported an error in the stream for task %s: code=%s type=%s",
                    task_id,
                    exc.code,
                    exc.kind,
                    extra={"event": "backend.stream_error"},
                )
                text = describe_stream_error(exc)
                telemetry.fail(span, text)
                await self._fail(updater, progress, text)
                return
            except ValueError as exc:  # unparseable stream from the backend
                LOG.warning(
                    "Lemonade sent an unreadable response for task %s: %r",
                    task_id,
                    exc,
                    extra={"event": "backend.unreadable"},
                )
                telemetry.fail(span, "unreadable backend response")
                await self._fail(updater, progress, "Lemonade returned an unreadable response.")
                return
            except asyncio.CancelledError:
                outcome = "canceled"
                telemetry.event(span, "cancel")
                raise
            finally:
                if watcher is not None:
                    if fired.is_set():  # let it finish publishing the CANCELED status
                        await asyncio.gather(watcher, return_exceptions=True)
                    else:
                        watcher.cancel()
            if telemetry.captures_content:
                telemetry.event(
                    span,
                    "lemonade_a2a.response",
                    content="".join(progress.response)[: telemetry.content_max_chars],
                )
            for name, parts in turn.artifacts:
                await updater.add_artifact(parts=parts, name=name, last_chunk=True)
            if turn.question:
                await updater.requires_input(updater.new_agent_message([Part(text=turn.question)]))
                outcome = "input_required"
                answer = turn.question
            else:
                await updater.complete()
                outcome = "completed"
                answer = "".join(progress.answer)
            self.conversations.record(turn.owner, turn.context_id, turn.text, answer)
        finally:
            if work_started:
                telemetry.task_finished(outcome, time.perf_counter() - started_at)
            span.set_attribute("a2a.task.state", outcome)
            async with self._active_lock:
                if self._active.get(task_id) is current:
                    self._active.pop(task_id, None)

    @staticmethod
    async def _fail(updater: TaskUpdater, progress: _Progress, text: str) -> None:
        await _close_partial_artifact(updater, progress)
        await updater.failed(updater.new_agent_message([Part(text=text)]))

    def _watch_disconnect(
        self, context: RequestContext, event_queue: EventQueue, span=None
    ) -> tuple[asyncio.Task[None] | None, asyncio.Event]:
        """Cancel this task when the request that started it disconnects (opt-in).

        Returns the watcher (None when the mode is off or the request has no
        disconnect signal) and an event that is set once the watcher has fired.
        """
        fired = asyncio.Event()
        if not self.cancel_on_disconnect:
            return None, fired
        disconnected = context.call_context.state.get("disconnected")
        if disconnected is None:
            return None, fired

        async def watch() -> None:
            await disconnected.wait()
            fired.set()
            LOG.info(
                "Client of task %s disconnected; cancelling it",
                context.task_id,
                extra={"event": "task.disconnect"},
            )
            self.telemetry.disconnect("canceled")
            self.telemetry.event(span, "disconnect")
            await self.cancel(context, event_queue)

        return asyncio.create_task(watch()), fired

    def history(self, turn: Turn) -> list[dict[str, Any]]:
        """Earlier turns of this caller's conversation (``contextId``), oldest first."""
        if turn.history is not None:
            return list(turn.history)
        return self.conversations.history(turn.owner, turn.context_id)

    async def run_turn(self, turn: Turn) -> AsyncIterator[Delta]:
        """Stream one turn outside the A2A task machinery (the OpenAI-compatible surface).

        The same bounds as a task apply: it counts against the concurrency cap (raising
        :class:`BusyError` when full), it is cut off after ``max_task_seconds``
        (``TimeoutError``), and server shutdown cancels it.
        """
        current = asyncio.current_task()
        key = f"openai-{uuid.uuid4().hex}"
        async with self._active_lock:
            if len(self._active) >= self.max_concurrent_tasks:
                self.telemetry.rejected("concurrency")
                raise BusyError("Too many concurrent tasks; retry later.")
            if current is not None:
                self._active[key] = current
        self.telemetry.task_started()
        started, outcome = time.perf_counter(), "failed"
        try:
            async with asyncio.timeout(self.max_task_seconds):
                async for delta in self._deltas(turn):
                    yield delta
            outcome = "input_required" if turn.question else "completed"
        except (asyncio.CancelledError, GeneratorExit):
            # A consumer that stops reading (``aclose()``) raises GeneratorExit, not
            # CancelledError: it is a cancellation, not a failed turn.
            outcome = "canceled"
            raise
        finally:
            self.telemetry.task_finished(outcome, time.perf_counter() - started)
            async with self._active_lock:
                self._active.pop(key, None)

    async def _deltas(self, turn: Turn | str) -> AsyncIterator[Delta]:
        turn = Turn(text=turn) if isinstance(turn, str) else turn
        async for delta in self._stream_messages([*self.history(turn), turn.user_message()]):
            yield delta

    async def _stream_messages(self, messages: list[dict[str, Any]]) -> AsyncIterator[Delta]:
        messages = normalize_messages(messages)
        events = getattr(self.client, "stream_events", None)
        if events is not None:
            async for delta in events(messages):
                yield delta
        else:  # a client that only streams answer text
            async for text in self.client.stream(messages):
                yield Delta("content", text)

    async def _stream_artifact(
        self,
        updater: TaskUpdater,
        turn: Turn | str,
        progress: _Progress | None = None,
        span=None,
    ) -> None:
        turn = Turn(text=turn) if isinstance(turn, str) else turn
        progress = progress or _Progress()
        telemetry = self.telemetry
        keep = self.conversations.max_chars if self.conversations.max_turns > 0 else 0
        async for delta in self._deltas(turn):
            if delta.kind == "reasoning":
                progress.reasoning_seen = True
                if self.reasoning == "artifact":
                    await updater.add_artifact(
                        parts=[Part(text=delta.text)],
                        artifact_id=progress.reasoning_id,
                        name=REASONING_ARTIFACT_NAME,
                        metadata={"lemonade_a2a.kind": "reasoning"},
                        append=progress.reasoning_emitted,
                        last_chunk=False,
                    )
                    progress.reasoning_emitted = True
                continue

            now = time.perf_counter()
            if not progress.emitted:
                await _close_reasoning_artifact(updater, progress)
                telemetry.first_chunk(now - progress.started)
                telemetry.event(span, "first_chunk")
            else:
                telemetry.chunk_interval(now - progress.last_chunk_at)
            progress.last_chunk_at = now
            if telemetry.captures_content and progress.response_chars < telemetry.content_max_chars:
                progress.response.append(delta.text)
                progress.response_chars += len(delta.text)
            if progress.answer_chars < keep:
                progress.answer.append(delta.text)
                progress.answer_chars += len(delta.text)
            await updater.add_artifact(
                parts=[Part(text=delta.text)],
                artifact_id=progress.artifact_id,
                name=ARTIFACT_NAME,
                append=progress.emitted,
                last_chunk=False,
            )
            progress.emitted = True

        if not progress.emitted and turn.question:
            # Waiting for the caller: the question travels in the INPUT_REQUIRED status.
            await _close_reasoning_artifact(updater, progress)
            return
        if not progress.emitted and progress.reasoning_seen:
            raise NoAnswerError

        await updater.add_artifact(
            parts=[Part(text="")],
            artifact_id=progress.artifact_id,
            name=ARTIFACT_NAME,
            append=progress.emitted,
            last_chunk=True,
        )
        progress.closed = True

    async def shutdown(self) -> None:
        """Cancel in-flight inference and wait for it to unwind (server shutdown)."""
        async with self._active_lock:
            running = [task for task in self._active.values() if not task.done()]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or ""
        updater = TaskUpdater(
            event_queue=event_queue,
            task_id=task_id,
            context_id=context.context_id or "",
        )

        async with self._active_lock:
            running = self._active.get(task_id)
        if running is not None and not running.done():
            running.cancel()

        await updater.cancel()
