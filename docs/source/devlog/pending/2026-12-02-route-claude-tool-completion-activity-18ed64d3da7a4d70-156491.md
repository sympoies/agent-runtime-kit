## 2026-12-02 - Route Claude tool completion activity
<!-- devlog-id: 2026-12-02-route-claude-tool-completion-activity-18ed64d3da7a4d70-156491 -->

### Result

- Claude tool result hooks reach the activity journal for tracked tools.

### Why / context

- Idle admission needs the result event to close a tool call.

### Evidence

- The policy contract test detects missing completion routes.

### Links

- <https://github.com/sympoies/nils-cli/issues/4303>
