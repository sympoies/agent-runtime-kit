## 2026-12-25 - Stop gate ignores completed attempts of unidentified payloads
<!-- devlog-id: 2026-12-25-stop-gate-completed-unkeyed-attempts -->

### Result

- A validation attempt without a session identity gates only payloads without
  an identity, also when it completed and its result could not be stored in the
  repository.

### Why / context

- The earlier fix covered only attempts without an outcome, because an existing
  test required a completed one to block every session. That test now expects
  other sessions to be allowed.

### Evidence

- The new test failed on an unwanted block for both products before the change
  and passed after it.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/549>
