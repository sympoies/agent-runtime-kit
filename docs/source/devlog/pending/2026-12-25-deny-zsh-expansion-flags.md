## 2026-12-25 - Deny zsh expansion flags in Claude Bash calls
<!-- devlog-id: 2026-12-25-2026-12-25-deny-zsh-expansion-flags -->

### Result

- The foreground Bash limit hook now also denies a Claude Bash command with a
  live zsh expansion flag and suggests syntax that bash and zsh both read.

### Why / context

- Claude Code 2.1.354 opens its dangerous-removal dialog for such a command
  even in bypass mode, and an unattended session waits until it is denied. No
  hook or allow rule can answer the dialog.
- The check extends an existing handler because agent-hook compiles its handler
  list; a new handler would need a nils-cli release first.

### Evidence

- In isolated sessions the flag alone caused the prompt. Quoted, escaped and
  commented flags and quoted here-documents did not. The 24 deny cases failed
  before the change and passed after it.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/542>
