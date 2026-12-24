## 2026-12-24 - Stop gate ignores the shared dirty marker for identified sessions
<!-- devlog-id: 2026-12-24-stop-gate-own-session-state -->

### Result

- An identified session is no longer gated by the shared dirty marker and no
  longer deletes it. Payloads without a session identity are still gated by it.

### Why / context

- The shared marker was honored as a transition for state written before
  session namespaces existed. Any payload without an identity kept refreshing
  it, so it gated sessions that had edited nothing.
- Runtime tombstones without a session identity still bind every session. They
  protect a running attempt and were left out of this change.

### Evidence

- The two new gate tests failed before the change, on an unwanted block and on
  a deleted shared marker, and passed after it.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/504>
