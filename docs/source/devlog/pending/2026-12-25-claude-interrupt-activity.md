## 2026-12-25 - Claude Interrupt reaches session activity
<!-- devlog-id: 2026-12-25-claude-interrupt-activity -->

### Result

- Claude `Interrupt` is registered with the shared activity capability. After a
  denied permission or Escape, agent-session clears the pending approval. The
  turn stays open, so a send that requires an idle session can still be refused.
- The nils-cli minimum and validated release moved from `v1.47.1` to
  `v1.47.15`. Older `agent-hook` releases reject the whole policy bundle.

### Why / context

- The rule warns on helper failure instead of failing closed. Claude ignores
  Interrupt output and exit codes, so a closed posture could not stop anything.
- Claude Code older than 2.1.335 opens a Settings Warning dialog at each
  interactive start when settings name `Interrupt`.

### Evidence

- With a loopback mock API and an isolated home, Claude Code 2.1.354 sent
  `Interrupt` with `permission_denied` for a refused Bash and Write dialog and
  for Escape at a dialog, and with `stop` for Escape during work. An approved
  tool sent none.
- Claude Code 2.1.334 stopped at the Settings Warning dialog and did not run
  `SessionStart` until it was answered. The same settings without the entry
  started normally.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/569>
- <https://github.com/sympoies/nils-cli/pull/5099>
