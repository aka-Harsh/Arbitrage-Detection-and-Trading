# 1. Record architecture decisions

Status: Accepted

## Context

Arbiter is built by several workers in parallel, most of them AI coding agents
that start each task with no memory of earlier work. Important choices (the
event bus, money as decimals, the clock design) are easy to lose or to undo by
accident. A new engineer also needs to know why the code looks the way it does.

## Decision

We record each significant architecture decision as a short Markdown file in
`docs/adr/`, numbered in order, following Michael Nygard's format: Title,
Status, Context, Decision, Consequences. The index is
[docs/adr/README.md](README.md).

A decision is only changed by writing a new ADR that supersedes the old one.
The old file stays in place, with its status changed to "Superseded by ...".

## Consequences

* Reasons for choices survive after the people who made them have moved on.
* Workers can read the ADRs before they change a shared part of the system.
* Writing an ADR costs a few minutes. We accept that for decisions that affect
  more than one module, and not for small local choices.
