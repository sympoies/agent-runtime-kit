## 2026-12-15 - Retire shared startup recall
<!-- devlog-id: 2026-12-15-retire-shared-recall-4733 -->

### Result

- Codex and Claude no longer run the curated notes handler at SessionStart. The
  CLI pin and the store audit no longer require that binary.

### Why / context

- Remove the dependency before the CLI retires. Keep the project-memory write
  guard and native product settings in place.

### Evidence

- The generated hook inventory matches the policy. Project read-back still
  delivers context with the updated dispatcher.

### Links

- Refs sympoies/nils-cli#4733
