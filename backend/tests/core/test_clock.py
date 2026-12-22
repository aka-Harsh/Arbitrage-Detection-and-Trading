import asyncio

from arbiter.core.clock import SimulatedClock
from tests.conftest import T0


async def test_simulated_clock_wakes_sleepers_in_deadline_order() -> None:
    clock = SimulatedClock(T0)
    order: list[str] = []

    async def sleeper(name: str, seconds: float) -> None:
        await clock.sleep(seconds)
        order.append(name)

    tasks = [asyncio.create_task(sleeper(n, s)) for n, s in [("late", 2.0), ("early", 1.0), ("mid", 1.5)]]
    await asyncio.sleep(0)
    assert clock.pending_sleepers == 3
    assert clock.advance_to(T0 + 1_600_000_000) == 2
    await asyncio.sleep(0)
    assert order == ["early", "mid"]
    clock.advance_to(T0 + 5_000_000_000)
    await asyncio.gather(*tasks)
    assert order == ["early", "mid", "late"]


def test_simulated_clock_never_moves_backwards() -> None:
    clock = SimulatedClock(T0)
    clock.advance_to(T0 + 10)
    clock.advance_to(T0 + 5)
    assert clock.now_ns() == T0 + 10
