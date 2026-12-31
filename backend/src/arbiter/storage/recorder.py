"""Recording of normalised events and raw venue messages.

Events go to ``<data_dir>/recordings/<YYYY-MM-DD>/events-<HH>.jsonl.gz`` as one
JSON line per event (see ``encode_event``). The date and hour come from the
event's own timestamp (``event_ts_ns``), so a replay for a time range only has
to open the files that overlap it. When a file reaches the size limit, writing
continues in ``events-<HH>.<n>.jsonl.gz``. The limit is checked after each
written batch, so a file can exceed it by at most one batch.

Disk writes happen on a worker thread in batches, so the event loop never
waits on compression or I/O. Every batch ends with a gzip sync flush, so a
crash loses at most the batch in flight and the rest stays readable.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import re
import shutil
from collections import OrderedDict, deque
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import IO, Any

import msgspec
import structlog

from arbiter.bus.bus import WILDCARD, EventBus, Subscription
from arbiter.config.schema import StorageConfig
from arbiter.core.clock import NS_PER_SECOND, Clock
from arbiter.core.events import encode_event, event_ts_ns
from arbiter.venues.base import RawSink

log = structlog.get_logger(__name__)

NS_PER_HOUR = 3600 * NS_PER_SECOND
_MAX_OPEN_FILES = 64
_FLUSH_EVERY_LINES = 2000
_EVENT_FILE = re.compile(r"^events-(\d{2})(?:\.(\d+))?\.jsonl\.gz$")


# ---------------------------------------------------------------------------
# Layout helpers (shared with the replay engine)
# ---------------------------------------------------------------------------


def _utc(ts_ns: int) -> datetime:
    return datetime.fromtimestamp(ts_ns // NS_PER_SECOND, tz=UTC)


def recordings_dir(data_dir: Path) -> Path:
    """Directory that holds the per-day event recordings."""
    return data_dir / "recordings"


def raw_dir(data_dir: Path) -> Path:
    """Directory that holds the per-venue raw message recordings."""
    return data_dir / "raw"


@dataclass(frozen=True, order=True)
class RecordingFile:
    """One event recording file, sortable in chronological order."""

    day: date
    hour: int
    part: int
    path: Path

    @property
    def start_ns(self) -> int:
        """First nanosecond of the hour this file covers."""
        midnight = datetime(self.day.year, self.day.month, self.day.day, tzinfo=UTC)
        return int(midnight.timestamp()) * NS_PER_SECOND + self.hour * NS_PER_HOUR

    @property
    def end_ns(self) -> int:
        """First nanosecond after the hour this file covers."""
        return self.start_ns + NS_PER_HOUR


def list_recordings(data_dir: Path, start_ns: int | None = None, end_ns: int | None = None) -> list[RecordingFile]:
    """Event files overlapping ``[start_ns, end_ns)``, oldest first."""
    root = recordings_dir(data_dir)
    found: list[RecordingFile] = []
    if not root.is_dir():
        return found
    for day_dir in root.iterdir():
        if not day_dir.is_dir():
            continue
        try:
            day = date.fromisoformat(day_dir.name)
        except ValueError:
            continue
        for path in day_dir.iterdir():
            match = _EVENT_FILE.match(path.name)
            if match is None:
                continue
            rec = RecordingFile(day, int(match.group(1)), int(match.group(2) or 0), path)
            if start_ns is not None and rec.end_ns <= start_ns:
                continue
            if end_ns is not None and rec.start_ns >= end_ns:
                continue
            found.append(rec)
    return sorted(found)


def read_lines(path: Path) -> Iterator[bytes]:
    """Yield the non-empty lines of a gzip JSON-lines file.

    A file whose tail was cut off by a crash yields every complete line and
    then stops, instead of raising.
    """
    try:
        with gzip.open(path, "rb") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped:
                    yield stripped
    except (EOFError, gzip.BadGzipFile, OSError) as exc:
        log.warning("recording_truncated", path=str(path), error=repr(exc))


# ---------------------------------------------------------------------------
# Thread-side writer
# ---------------------------------------------------------------------------


@dataclass
class _Open:
    path: Path
    part: int
    fileobj: IO[bytes]
    gz: gzip.GzipFile


class _GzipLineWriter:
    """Appends lines to rotating gzip files. Only one thread uses it at a time."""

    def __init__(self, root: Path, rotate_bytes: int) -> None:
        self._root = root
        self._rotate_bytes = rotate_bytes
        self._open: OrderedDict[str, _Open] = OrderedDict()

    def _path(self, stem: str, part: int) -> Path:
        suffix = ".jsonl.gz" if part == 0 else f".{part}.jsonl.gz"
        return self._root / f"{stem}{suffix}"

    def _acquire(self, stem: str, part: int) -> _Open:
        while True:
            path = self._path(stem, part)
            if not path.exists() or path.stat().st_size < self._rotate_bytes:
                break
            part += 1
        path.parent.mkdir(parents=True, exist_ok=True)
        fileobj = path.open("ab")
        gz = gzip.GzipFile(fileobj=fileobj, mode="wb")
        return _Open(path, part, fileobj, gz)

    @staticmethod
    def _sync(handle: _Open) -> None:
        handle.gz.flush()
        handle.fileobj.flush()

    @staticmethod
    def _close(handle: _Open) -> None:
        try:
            handle.gz.close()
        finally:
            handle.fileobj.close()

    def _rotate_if_full(self, stem: str, handle: _Open) -> _Open:
        if handle.fileobj.tell() < self._rotate_bytes:
            return handle
        self._close(handle)
        fresh = self._acquire(stem, handle.part + 1)
        self._open[stem] = fresh
        return fresh

    def write(self, items: list[tuple[str, bytes]]) -> None:
        """Append ``(stem, line)`` pairs, rotating files that grew past the limit."""
        touched: set[str] = set()
        for count, (stem, line) in enumerate(items, start=1):
            handle = self._open.get(stem)
            if handle is None:
                handle = self._acquire(stem, 0)
                self._open[stem] = handle
            self._open.move_to_end(stem)
            handle.gz.write(line + b"\n")
            touched.add(stem)
            if count % _FLUSH_EVERY_LINES == 0:
                # The on-disk size is only exact after a flush, so rotate here too.
                for name in touched:
                    self._sync(self._open[name])
                    self._rotate_if_full(name, self._open[name])
        for name in touched:
            handle = self._open[name]
            self._sync(handle)
            self._rotate_if_full(name, handle)
        while len(self._open) > _MAX_OPEN_FILES:
            _, old = self._open.popitem(last=False)
            self._close(old)

    def close(self) -> None:
        """Finish and close every open file."""
        for handle in self._open.values():
            self._close(handle)
        self._open.clear()


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def apply_retention(data_dir: Path, today: date, retention_days: int) -> list[Path]:
    """Delete recordings and raw files for days older than ``retention_days``.

    A day is kept while ``today - day <= retention_days``. Returns what was removed.
    """
    cutoff = today - timedelta(days=retention_days)
    removed: list[Path] = []
    rec_root = recordings_dir(data_dir)
    if rec_root.is_dir():
        for day_dir in rec_root.iterdir():
            try:
                day = date.fromisoformat(day_dir.name)
            except ValueError:
                continue
            if day < cutoff and day_dir.is_dir():
                shutil.rmtree(day_dir, ignore_errors=True)
                removed.append(day_dir)
    raw_root = raw_dir(data_dir)
    if raw_root.is_dir():
        for venue_dir in raw_root.iterdir():
            if not venue_dir.is_dir():
                continue
            for path in venue_dir.iterdir():
                try:
                    day = date.fromisoformat(path.name.split(".", 1)[0])
                except ValueError:
                    continue
                if day < cutoff:
                    path.unlink(missing_ok=True)
                    removed.append(path)
    if removed:
        log.info("retention_applied", removed=len(removed), retention_days=retention_days)
    return removed


# ---------------------------------------------------------------------------
# Async front ends
# ---------------------------------------------------------------------------


class _BufferedRecorder:
    """Shared plumbing: a line buffer, a flush timer and a thread-side writer."""

    def __init__(
        self,
        clock: Clock,
        config: StorageConfig,
        root: Path,
        *,
        flush_interval_s: float,
        batch_size: int,
        rotate_bytes: int | None,
    ) -> None:
        self._clock = clock
        self._config = config
        self._flush_interval_s = flush_interval_s
        self._batch_size = batch_size
        limit = rotate_bytes if rotate_bytes is not None else config.rotate_mb * 1024 * 1024
        self._writer = _GzipLineWriter(root, max(1, limit))
        self._buffer: deque[tuple[str, bytes]] = deque()
        self._flush_lock = asyncio.Lock()
        self._timer: asyncio.Task[None] | None = None
        self._flush_tasks: set[asyncio.Task[None]] = set()
        self._last_retention_day: date | None = None
        self.written = 0
        self.errors = 0

    @property
    def pending(self) -> int:
        """Lines accepted but not yet written to disk."""
        return len(self._buffer)

    async def flush(self) -> None:
        """Write everything buffered so far. Safe to call at any time."""
        async with self._flush_lock:
            if not self._buffer:
                return
            items = list(self._buffer)
            self._buffer.clear()
            try:
                await asyncio.to_thread(self._writer.write, items)
            except Exception:
                # Put the lines back in front so ordering is kept and the next flush retries.
                self._buffer.extendleft(reversed(items))
                self.errors += 1
                log.exception("recorder_flush_failed", pending=len(self._buffer))
                return
            self.written += len(items)

    async def _retention(self) -> None:
        today = _utc(self._clock.now_ns()).date()
        if today == self._last_retention_day:
            return
        self._last_retention_day = today
        try:
            await asyncio.to_thread(apply_retention, self._config.data_dir, today, self._config.retention_days)
        except Exception:
            log.exception("retention_failed")

    async def _timer_loop(self) -> None:
        while True:
            await self._clock.sleep(self._flush_interval_s)
            await self.flush()
            await self._retention()

    def _start_timer(self) -> None:
        if self._timer is None:
            self._timer = asyncio.get_running_loop().create_task(self._timer_loop(), name="recorder-flush")

    async def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            await asyncio.gather(self._timer, return_exceptions=True)
            self._timer = None
        if self._flush_tasks:
            await asyncio.gather(*self._flush_tasks, return_exceptions=True)

    async def _close_writer(self) -> None:
        await asyncio.to_thread(self._writer.close)

    def _enqueue(self, stem: str, line: bytes) -> None:
        self._buffer.append((stem, line))
        if len(self._buffer) >= self._batch_size:
            task = asyncio.get_running_loop().create_task(self.flush())
            self._flush_tasks.add(task)
            task.add_done_callback(self._flush_tasks.discard)


class EventRecorder(_BufferedRecorder):
    """Records every bus event as gzip JSON lines.

    ``start()`` subscribes to ``*`` and applies retention. ``stop()`` drains
    what is left on the subscription, flushes and closes the files.
    """

    def __init__(
        self,
        bus: EventBus,
        clock: Clock,
        config: StorageConfig,
        *,
        flush_interval_s: float = 1.0,
        batch_size: int = 1000,
        rotate_bytes: int | None = None,
    ) -> None:
        super().__init__(
            clock,
            config,
            recordings_dir(config.data_dir),
            flush_interval_s=flush_interval_s,
            batch_size=batch_size,
            rotate_bytes=rotate_bytes,
        )
        self._bus = bus
        self._sub: Subscription | None = None
        self._consumer: asyncio.Task[None] | None = None
        self.recorded = 0

    @staticmethod
    def _stem(ts_ns: int) -> str:
        moment = _utc(ts_ns)
        return f"{moment:%Y-%m-%d}/events-{moment:%H}"

    def _record(self, item: Any) -> None:
        _, event = item
        try:
            ts = event_ts_ns(event) or self._clock.now_ns()
            line = encode_event(event)
        except Exception:
            self.errors += 1
            log.exception("record_encode_failed", event_type=type(event).__name__)
            return
        self._enqueue(self._stem(ts), line)
        self.recorded += 1

    async def _consume(self, sub: Subscription) -> None:
        while True:
            self._record(await sub.get())

    async def start(self) -> None:
        """Subscribe to the bus and begin recording. A no-op if ``record_events`` is off."""
        if not self._config.record_events or self._sub is not None:
            return
        await self._retention()
        self._sub = self._bus.subscribe(WILDCARD, "event-recorder", maxsize=1_000_000)
        self._consumer = asyncio.get_running_loop().create_task(self._consume(self._sub), name="event-recorder")
        self._start_timer()

    async def stop(self) -> None:
        """Record everything still queued, flush and close the files."""
        if self._sub is None:
            return
        sub, self._sub = self._sub, None
        if self._consumer is not None:
            self._consumer.cancel()
            await asyncio.gather(self._consumer, return_exceptions=True)
            self._consumer = None
        while (item := sub.get_nowait()) is not None:
            self._record(item)
        self._bus.unsubscribe(sub)
        await self._stop_timer()
        await self.flush()
        await self._close_writer()


class RawRecorder(_BufferedRecorder):
    """Provides the connector ``RawSink`` and writes raw venue messages to disk.

    Each line is ``{"venue", "channel", "recv_ts_ns", "payload"}``. Payloads that
    are not valid UTF-8 are stored base64-encoded with ``"enc": "base64"``.
    """

    def __init__(
        self,
        clock: Clock,
        config: StorageConfig,
        *,
        flush_interval_s: float = 1.0,
        batch_size: int = 1000,
        rotate_bytes: int | None = None,
    ) -> None:
        super().__init__(
            clock,
            config,
            raw_dir(config.data_dir),
            flush_interval_s=flush_interval_s,
            batch_size=batch_size,
            rotate_bytes=rotate_bytes,
        )
        self._encoder = msgspec.json.Encoder()
        self._running = False

    @property
    def sink(self) -> RawSink | None:
        """The sink to hand to connectors, or ``None`` when ``record_raw`` is off."""
        return self.record if self._config.record_raw else None

    def record(self, venue: str, channel: str, payload: str | bytes, recv_ts_ns: int) -> None:
        """Queue one raw message. Never blocks and never raises."""
        if not self._config.record_raw:
            return
        try:
            doc: dict[str, Any] = {"venue": venue, "channel": channel, "recv_ts_ns": recv_ts_ns}
            if isinstance(payload, bytes):
                try:
                    doc["payload"] = payload.decode("utf-8")
                except UnicodeDecodeError:
                    doc["payload"] = base64.b64encode(payload).decode("ascii")
                    doc["enc"] = "base64"
            else:
                doc["payload"] = payload
            stem = f"{_safe(venue)}/{_utc(recv_ts_ns):%Y-%m-%d}"
            self._enqueue(stem, self._encoder.encode(doc))
        except Exception:
            self.errors += 1
            log.exception("raw_record_failed", venue=venue)

    async def start(self) -> None:
        """Begin the flush timer and apply retention. A no-op if ``record_raw`` is off."""
        if not self._config.record_raw or self._running:
            return
        self._running = True
        await self._retention()
        self._start_timer()

    async def stop(self) -> None:
        """Flush and close the files."""
        if not self._running:
            return
        self._running = False
        await self._stop_timer()
        await self.flush()
        await self._close_writer()


def _safe(name: str) -> str:
    """A venue id that is safe to use as a directory name."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name) or "unknown"
