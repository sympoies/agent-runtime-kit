## 2026-12-26 - Check documentation against committed files
<!-- devlog-id: 2026-12-26-docs-check-revisions -->

### Result

- The shared documentation tool checks relative links, literal paths and
  commands against a Git revision. The kit runs it alongside prose lint.

### Why / context

- Counted references survive line moves. The privacy check compares against a
  trusted commit so the baseline never needs to store private terms.

### Evidence

- Consumer fixtures passed for target deletion, line moves, duplicate findings,
  malformed baselines and redacted reports in records.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/280>
