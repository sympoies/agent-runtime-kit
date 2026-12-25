## 2026-12-25 - Stop gate ignores unfinished attempts of unidentified payloads
<!-- devlog-id: 2026-12-25-stop-gate-unkeyed-attempts -->

### Result

- A validation attempt without a session identity that has no outcome gates
  only payloads without an identity. Its edit time is no longer copied into an
  identified session.

### Why / context

- A killed validation never records an outcome, so its runtime tombstone kept
  blocking sessions that had edited nothing.
- A completed attempt whose repo-local record could not be stored still binds
  every session. An existing test requires that.

### Evidence

- The new tests kill a running validation with SIGKILL. Two failed on an
  unwanted block before the change and passed after it.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/537>
