"""Transcribe finished calls in the background and publish ``CallTranscribed``.

The call's own events are never delayed: work starts only after ``CallClosed`` and the
transcript arrives later as a separate event. Jobs wait on a bounded queue; when it is
full the oldest waiting call is dropped, because the newest page is the one people read.
Transcript text is never logged.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import select, update

from tonewatch.alerts.urlsafety import UnsafeURL, resolve_and_validate
from tonewatch.events import CallClosed, CallTranscribed, EventBus, RecordingReady, Subscription
from tonewatch.storage.models import Call, CallToneSet
from tonewatch.transcribe import TranscriptionError, TranscriptionResult, openai_compat, wyoming
from tonewatch.transcribe.audio import SAMPLE_RATE, decode_voice, wav_bytes

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    import httpx

    from tonewatch.config.models import AppConfig, TranscriptionConfig

LOGGER = structlog.get_logger("tonewatch.transcribe")
MIN_VOICE_S = 0.3
MAX_STORED_CHARS = 10_000
MAX_PROMPT_CHARS = 1000
_PENDING_CALLS = 256
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FORMAT_PREFERENCE = {"mp3": 0, "opus": 1}


@dataclass(frozen=True)
class TranscriptionJob:
    """One closed call waiting for transcription."""

    call_id: UUID
    recordings: tuple[tuple[str, str], ...]
    voice_offset_s: float
    source_id: str = ""
    test: bool = False
    drill: bool = False


class TranscriptionService:
    """Own the bounded transcription queue and its single worker."""

    # Network seams. Tests replace them on the class so the app-built service uses fakes.
    resolver: Callable[..., Any] | None = None
    wyoming_connect: wyoming.Connect | None = None
    http_transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None

    def __init__(
        self,
        config: AppConfig,
        bus: EventBus,
        session_factory: Any,
        *,
        clock: Callable[[], datetime] | None = None,
        resolver: Callable[..., Any] | None = None,
        wyoming_connect: wyoming.Connect | None = None,
        http_transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
    ) -> None:
        """Create a stopped service; ``start`` does nothing while transcription is off."""
        self.config, self.bus, self.session_factory = config, bus, session_factory
        self.clock = clock or (lambda: datetime.now(UTC))
        if resolver is not None:
            self.resolver = resolver
        if wyoming_connect is not None:
            self.wyoming_connect = wyoming_connect
        if http_transport_factory is not None:
            self.http_transport_factory = http_transport_factory
        self.jobs: deque[TranscriptionJob] = deque()
        self.dropped = self.failures = self.timeouts = self.completed = 0
        self._recordings: OrderedDict[UUID, list[tuple[str, str]]] = OrderedDict()
        self._ready = asyncio.Event()
        self._subscription: Subscription | None = None
        self._consumer: asyncio.Task[None] | None = None
        self._worker: asyncio.Task[None] | None = None
        self._started = False

    @property
    def settings(self) -> TranscriptionConfig:
        """The active transcription section."""
        return self.config.transcription

    @property
    def running(self) -> bool:
        """Whether the service is listening for closed calls."""
        return self._subscription is not None

    async def start(self) -> None:
        """Start listening when transcription is enabled."""
        if self._started or self.session_factory is None:
            return
        self._started = True
        await self._sync()

    async def stop(self) -> None:
        """Stop listening and cancel the in-flight job; queued jobs are discarded."""
        self._started = False
        await self._sync()

    async def reload(self, config: AppConfig) -> None:
        """Apply a new configuration, starting or stopping the worker as needed."""
        self.config = config
        while len(self.jobs) > self.settings.queue_size:
            self._drop_oldest()
        await self._sync()

    async def _sync(self) -> None:
        wanted = self._started and self.settings.enabled
        if wanted and self._subscription is None:
            self._subscription = self.bus.subscribe()
            self._consumer = asyncio.create_task(
                self._consume(), name="tonewatch-transcribe-events"
            )
            self._worker = asyncio.create_task(self._work(), name="tonewatch-transcribe")
        elif not wanted and self._subscription is not None:
            self.bus.unsubscribe(self._subscription)
            self._subscription = None
            tasks = [task for task in (self._consumer, self._worker) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._consumer = self._worker = None
            self.jobs.clear()
            self._recordings.clear()

    async def _consume(self) -> None:
        subscription = self._subscription
        if subscription is None:
            return
        async for event in subscription:
            if isinstance(event, RecordingReady):
                self._recordings.setdefault(event.call_id, []).append((event.format, event.path))
                while len(self._recordings) > _PENDING_CALLS:
                    self._recordings.popitem(last=False)
            elif isinstance(event, CallClosed):
                recordings = self._recordings.pop(event.call_id, [])
                if event.status == "recorded" and recordings:
                    self.enqueue(
                        TranscriptionJob(
                            event.call_id,
                            tuple(recordings),
                            event.voice_offset_s or 0.0,
                            event.source_id,
                            event.test,
                            event.drill,
                        )
                    )

    def enqueue(self, job: TranscriptionJob) -> None:
        """Queue a call, dropping the oldest waiting call when the queue is full."""
        while len(self.jobs) >= self.settings.queue_size:
            self._drop_oldest()
        self.jobs.append(job)
        self._ready.set()

    def _drop_oldest(self) -> None:
        dropped = self.jobs.popleft()
        self.dropped += 1
        LOGGER.warning(
            "transcription queue full; dropped the oldest call", call_id=str(dropped.call_id)
        )

    async def _work(self) -> None:
        while True:
            if not self.jobs:
                self._ready.clear()
                await self._ready.wait()
                continue
            await self.process(self.jobs.popleft())

    async def process(self, job: TranscriptionJob) -> bool:
        """Transcribe, store and publish one call; return whether a transcript was stored."""
        settings = self.settings
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(self._transcribe(job, settings), settings.timeout_s)
        except TimeoutError:
            self.timeouts += 1
            LOGGER.warning(
                "transcription timed out", call_id=str(job.call_id), timeout_s=settings.timeout_s
            )
            return False
        except TranscriptionError as exc:
            self.failures += 1
            LOGGER.warning("transcription failed", call_id=str(job.call_id), error=str(exc)[:300])
            return False
        except Exception as exc:
            self.failures += 1
            # Never log the exception text: database errors can echo bound parameters.
            LOGGER.warning(
                "transcription failed", call_id=str(job.call_id), error=type(exc).__name__
            )
            return False
        text = " ".join(_CONTROL.sub(" ", result.text).split())[:MAX_STORED_CHARS]
        if not text:
            LOGGER.info("transcription returned no speech", call_id=str(job.call_id))
            return False
        created_at = self.clock()
        if not await self._store(job.call_id, text, result, settings.engine, created_at):
            return False
        self.completed += 1
        self.bus.publish(
            CallTranscribed(
                job.call_id,
                text,
                settings.engine,
                result.model,
                result.language,
                created_at,
                job.source_id,
                job.test,
                job.drill,
            )
        )
        LOGGER.info(
            "call transcribed",
            call_id=str(job.call_id),
            engine=settings.engine,
            characters=len(text),
            elapsed_s=round(time.monotonic() - started, 3),
        )
        return True

    async def _transcribe(
        self, job: TranscriptionJob, settings: TranscriptionConfig
    ) -> TranscriptionResult:
        path = self._recording(job)
        pcm = await asyncio.to_thread(
            decode_voice, path, offset_s=job.voice_offset_s, max_s=settings.max_audio_s
        )
        if pcm.size < MIN_VOICE_S * SAMPLE_RATE:
            return TranscriptionResult("")
        if settings.engine == "wyoming":
            host, port = settings.wyoming.host, settings.wyoming.port
            try:
                resolved = await resolve_and_validate(
                    f"tcp://{host}:{port}",
                    schemes=frozenset({"tcp"}),
                    allow_private=settings.allow_private_hosts,
                    resolver=self.resolver,
                )
            except (UnsafeURL, OSError) as exc:
                raise TranscriptionError(f"Wyoming host is not allowed: {exc}") from exc
            return await wyoming.transcribe(
                str(resolved.address),
                port,
                pcm.tobytes(),
                language=settings.language,
                model=settings.wyoming.model,
                connect=self.wyoming_connect,
            )
        return await openai_compat.transcribe(
            settings,
            wav_bytes(pcm),
            prompt=await self._prompt(job.call_id, settings),
            resolver=self.resolver,
            transport_factory=self.http_transport_factory,
        )

    @staticmethod
    def _recording(job: TranscriptionJob) -> Path:
        candidates = sorted(job.recordings, key=lambda item: _FORMAT_PREFERENCE.get(item[0], 9))
        for _format, raw in candidates:
            path = Path(raw)
            if path.is_file():
                return path
        raise TranscriptionError("the call recording is not available")

    async def _prompt(self, call_id: UUID, settings: TranscriptionConfig) -> str:
        """Join the global vocabulary prompt with the prompts of the call's agencies."""
        parts = [settings.prompt] if settings.prompt else []
        if settings.agency_prompts:
            async with self.session_factory() as session:
                agencies = (
                    await session.scalars(
                        select(CallToneSet.agency_id).where(CallToneSet.call_id == call_id)
                    )
                ).all()
            for agency_id in sorted({item for item in agencies if item is not None}):
                prompt = settings.agency_prompts.get(agency_id)
                if prompt and prompt not in parts:
                    parts.append(prompt)
        return " ".join(parts)[:MAX_PROMPT_CHARS]

    async def _store(
        self,
        call_id: UUID,
        text: str,
        result: TranscriptionResult,
        engine: str,
        created_at: datetime,
    ) -> bool:
        try:
            async with self.session_factory() as session:
                outcome: Any = await session.execute(
                    update(Call)
                    .where(Call.id == call_id)
                    .values(
                        transcript_text=text,
                        transcript_engine=engine,
                        transcript_model=(result.model or "")[:200] or None,
                        transcript_language=(result.language or "")[:20] or None,
                        transcript_created_at=created_at,
                    )
                )
                await session.commit()
        except Exception as exc:
            self.failures += 1
            LOGGER.warning(
                "transcript storage failed", call_id=str(call_id), error=type(exc).__name__
            )
            return False
        if not outcome.rowcount:
            LOGGER.info("transcribed call no longer exists", call_id=str(call_id))
            return False
        return True
