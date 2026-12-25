## 2026-12-25 - Finish-line gate follows a session's edits across checkouts
<!-- devlog-id: 2026-12-25-finish-line-linked-worktree-edits -->

### Result

- An edit marks the checkout that contains the edited file, not the one that
  contains the current directory. Stop gates the session on each such checkout.
- The recorder keeps one small record per session and checkout in shared
  runtime state, and Stop reads only its own session's records.

### Why / context

- Both hooks took the repository from the process directory. A session that
  started in the primary checkout and edited a linked worktree by absolute path
  could stop with nothing validated.
- Listing all worktrees at Stop was rejected: the cost grows with other
  sessions' worktrees, and it misses separate clones.
- A nested repository without its own `VALIDATION.toml` still counts as part of
  the enclosing checkout, as before.

### Evidence

- Three new tests failed on the missing marker or the missing block before the
  change and passed after it.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/545>
