# 2. Use an in-process event bus

Status: Accepted

## Context

Venues send many messages per second. Strategies, the tracker, risk,
execution, the recorder, persistence and the API all need to see the same
events. The product guidelines ask for the newest data to win over old data,
and for one slow part never to stall the others (product.md, sections 5.10
and 10).

`product.md` lists external brokers such as Redis Streams, NATS and ZeroMQ as
options. They would add a network hop, a separate process to run and failure
modes of their own. Arbiter runs on one local machine, so these costs buy
nothing here.

## Decision

The platform runs as one asyncio process. `arbiter.bus.bus.EventBus` is an
in-memory publish and subscribe bus:

* Topics are the `Topic` enum. A subscriber can also use `*` to receive
  everything as `(topic, event)` pairs.
* `publish` never blocks. Each subscription has its own bounded queue. When a
  plain queue is full, the oldest event is dropped and the drop is counted.
* A subscription can pass a `conflate` key function. It then keeps only the
  newest event per key, for example per order book.
* `consume()` runs a handler for each event. A failing handler is logged and
  does not stop the loop.

The bus is only used on the event loop thread.

## Consequences

* Latency is low, and there is no broker to install or run for the demo.
* Events are not persisted by the bus. A crash loses queued events. Durable
  history comes from the recorder (planned, T10) and the database (planned,
  T10), not from the bus.
* Bounded queues mean that under overload the platform drops data on purpose.
  Drop counts are exposed so that the operator can see them (planned, T16).
* Scaling beyond one process would require a new bus implementation behind the
  same publish and subscribe calls. That is not planned for the launch.
* Because the bus is not thread-safe, any future background thread must hand
  its events to the loop first.
