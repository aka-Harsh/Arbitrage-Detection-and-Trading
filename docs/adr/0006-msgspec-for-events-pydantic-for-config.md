# 6. Use msgspec for events and Pydantic for configuration

Status: Accepted

## Context

Two kinds of data need validation and serialisation, and they have different
needs:

* **Events** are created many times per second, sent across the bus, written to
  recordings and read back during replay. They need to be fast to create and
  to encode and decode, and they must be immutable so that many consumers can
  share them safely.
* **Configuration** is written by a human in YAML. It needs clear error
  messages, strict checking of unknown keys, and defaults.

## Decision

* Events and domain models (`core/models.py`) are `msgspec.Struct` types,
  frozen and keyword-only. Each event class has a `tag`, so one
  `msgspec.json.Decoder` over the `Event` union can rebuild the right class from
  a recording. `core/events.py` encodes decimals as strings.
* Configuration (`config/schema.py`) uses Pydantic v2 models with
  `extra="forbid"` and `frozen=True`. A misspelt key is an error. Validation
  errors are re-raised as `ConfigError` with the full message, and the app
  refuses to start.
* The API layer (planned, T13) uses FastAPI. Its serialiser converts msgspec
  models with `to_builtins` and renames the `_ns` keys to `_ms`.

## Consequences

* Two validation libraries are in use. Each stays within its own area: models
  for data in motion, Pydantic for data a human writes.
* msgspec structs cannot be mutated, so a change means building a new value.
  That suits events and is intended.
* Adding a new event type needs a tag, a class in `TOPIC_OF` (or the topic
  mapping), and an entry in the `Event` union. Missing one breaks decoding,
  which the replay tests should catch.
* Config changes need only a schema field and a YAML entry.
