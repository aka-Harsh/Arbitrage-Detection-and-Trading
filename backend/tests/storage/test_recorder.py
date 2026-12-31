from __future__ import annotations

import asyncio
import gzip
import json
from datetime import UTC, date, datetime
from pathlib import Path

from arbiter.bus.bus import EventBus
from arbiter.config.schema import StorageConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.events import decode_event, topic_for
from arbiter.core.models import Event
from arbiter.storage.recorder import (
    NS_PER_HOUR,
    EventRecorder,
    RawRecorder,
    apply_retention,
    list_recordings,
    read_lines,
)
from tests.conftest import make_book
from tests.storage.factories import make_alert, make_fill, make_opp

DAY0 = int(datetime(2026, 3, 10, 0, 0, tzinfo=UTC).timestamp()) * 1_000_000_000


def config(tmp_path: Path, **kw: object) -> StorageConfig:
    return StorageConfig(data_dir=tmp_path, **kw)  # type: ignore[arg-type]


def read_all(tmp_path: Path) -> list[Event]:
    out: list[Event] = []
    for rec in list_recordings(tmp_path):
        out.extend(decode_event(line) for line in read_lines(rec.path))
    return out


async def test_round_trip_all_event_kinds(tmp_path: Path) -> None:
    bus, clock = EventBus(), SimulatedClock(DAY0)
    rec = EventRecorder(bus, clock, config(tmp_path))
    await rec.start()
    events: list[Event] = [
        make_book(ts=DAY0 + 1),
        make_opp(detected_ns=DAY0 + 2),
        make_fill(ts=DAY0 + 3),
        make_alert(ts=DAY0 + 4),
    ]
    for ev in events:
        bus.publish(topic_for(ev), ev)
    await rec.stop()
    assert read_all(tmp_path) == events
    assert rec.recorded == 4


async def test_files_follow_event_hour_and_layout(tmp_path: Path) -> None:
    bus, clock = EventBus(), SimulatedClock(DAY0)
    rec = EventRecorder(bus, clock, config(tmp_path))
    await rec.start()
    for ev in (make_book(ts=DAY0 + 5 * NS_PER_HOUR + 7), make_book(ts=DAY0 + 6 * NS_PER_HOUR)):
        bus.publish(topic_for(ev), ev)
    await rec.stop()
    base = tmp_path / "recordings" / "2026-03-10"
    assert sorted(p.name for p in base.iterdir()) == ["events-05.jsonl.gz", "events-06.jsonl.gz"]
    with gzip.open(base / "events-05.jsonl.gz", "rt") as fh:
        assert json.loads(fh.readline())["type"] == "book"


async def test_rotation_at_size_limit(tmp_path: Path) -> None:
    bus, clock = EventBus(), SimulatedClock(DAY0)
    rec = EventRecorder(bus, clock, config(tmp_path), rotate_bytes=150, batch_size=10)
    await rec.start()
    sent = [make_book(ts=DAY0 + i, bids=[(str(100 + i), "1.123456")]) for i in range(200)]
    for i, ev in enumerate(sent):
        bus.publish(topic_for(ev), ev)
        if i % 10 == 9:  # let the recorder write in small batches, as it does live
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await rec.flush()
    await rec.stop()
    files = list_recordings(tmp_path)
    assert len(files) > 2
    assert [f.part for f in files] == list(range(len(files)))
    assert read_all(tmp_path) == sent  # nothing lost or reordered across parts


async def test_reopen_appends_to_existing_file(tmp_path: Path) -> None:
    clock = SimulatedClock(DAY0)
    for i in range(2):
        bus = EventBus()
        rec = EventRecorder(bus, clock, config(tmp_path))
        await rec.start()
        bus.publish("book", make_book(ts=DAY0 + i))
        await rec.stop()
    assert len(list_recordings(tmp_path)) == 1
    assert len(read_all(tmp_path)) == 2


async def test_periodic_flush_uses_clock(tmp_path: Path) -> None:
    bus, clock = EventBus(), SimulatedClock(DAY0)
    rec = EventRecorder(bus, clock, config(tmp_path), flush_interval_s=2.0)
    await rec.start()
    bus.publish("book", make_book(ts=DAY0))
    for _ in range(5):
        await asyncio.sleep(0)
    assert rec.pending == 1
    clock.advance_to(DAY0 + 3_000_000_000)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if rec.written:
            break
    assert rec.written == 1
    assert len(read_all(tmp_path)) == 1
    await rec.stop()


async def test_record_events_disabled(tmp_path: Path) -> None:
    bus, clock = EventBus(), SimulatedClock(DAY0)
    rec = EventRecorder(bus, clock, config(tmp_path, record_events=False))
    await rec.start()
    bus.publish("book", make_book(ts=DAY0))
    await rec.stop()
    assert not (tmp_path / "recordings").exists()


def test_truncated_file_yields_complete_lines(tmp_path: Path) -> None:
    path = tmp_path / "x.jsonl.gz"
    with gzip.open(path, "wb") as fh:
        for i in range(500):
            fh.write(f'{{"n": {i}}}\n'.encode())
    path.write_bytes(path.read_bytes()[:-12])
    lines = list(read_lines(path))
    assert lines
    assert lines[0] == b'{"n": 0}'


def test_retention_deletes_old_days(tmp_path: Path) -> None:
    for day in ("2026-03-01", "2026-03-05", "2026-03-10"):
        d = tmp_path / "recordings" / day
        d.mkdir(parents=True)
        (d / "events-00.jsonl.gz").write_bytes(b"x")
    venue = tmp_path / "raw" / "alpha"
    venue.mkdir(parents=True)
    (venue / "2026-03-01.jsonl.gz").write_bytes(b"x")
    (venue / "2026-03-09.jsonl.gz").write_bytes(b"x")
    (tmp_path / "recordings" / "notes").mkdir()
    removed = apply_retention(tmp_path, date(2026, 3, 10), 5)
    assert len(removed) == 2
    assert sorted(p.name for p in (tmp_path / "recordings").iterdir()) == ["2026-03-05", "2026-03-10", "notes"]
    assert [p.name for p in venue.iterdir()] == ["2026-03-09.jsonl.gz"]


async def test_start_applies_retention(tmp_path: Path) -> None:
    old = tmp_path / "recordings" / "2026-01-01"
    old.mkdir(parents=True)
    (old / "events-00.jsonl.gz").write_bytes(b"x")
    rec = EventRecorder(EventBus(), SimulatedClock(DAY0), config(tmp_path, retention_days=14))
    await rec.start()
    await rec.stop()
    assert not old.exists()


async def test_raw_recorder_writes_per_venue_per_day(tmp_path: Path) -> None:
    raw = RawRecorder(SimulatedClock(DAY0), config(tmp_path, record_raw=True))
    assert raw.sink is not None
    await raw.start()
    raw.record("alpha", "book", '{"a": 1}', DAY0 + 1)
    raw.record("alpha", "trade", b'{"b": 2}', DAY0 + 2)
    raw.record("beta", "book", b"\xff\xfe", DAY0 + 3)
    await raw.stop()
    alpha = tmp_path / "raw" / "alpha" / "2026-03-10.jsonl.gz"
    rows = [json.loads(line) for line in read_lines(alpha)]
    assert [r["channel"] for r in rows] == ["book", "trade"]
    assert rows[0]["payload"] == '{"a": 1}'
    assert rows[1]["payload"] == '{"b": 2}'
    beta = [json.loads(line) for line in read_lines(tmp_path / "raw" / "beta" / "2026-03-10.jsonl.gz")]
    assert beta[0]["enc"] == "base64"


async def test_raw_recorder_disabled(tmp_path: Path) -> None:
    raw = RawRecorder(SimulatedClock(DAY0), config(tmp_path, record_raw=False))
    assert raw.sink is None
    await raw.start()
    raw.record("alpha", "book", "x", DAY0)
    await raw.stop()
    assert not (tmp_path / "raw").exists()
