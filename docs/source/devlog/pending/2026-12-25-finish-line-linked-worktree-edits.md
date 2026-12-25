## 2026-12-25 - Finish-line gate follows a session's edits across checkouts
<!-- devlog-id: 2026-12-25-finish-line-linked-worktree-edits -->

### Result

- An edit marks the checkout that contains the edited file, not the one that
  contains the current directory. Stop gates the session on each such checkout.
- The recorder keeps one small record per session and checkout in shared
  runtime state, and Stop reads only its own session's records.
- `cd <worktree> && <declared command>` is credited to that worktree when it is
  a worktree of the current repository.

### Why / context

- Both hooks took the repository from the process directory. A session that
  started in the primary checkout and edited a linked worktree by absolute path
  could stop with nothing validated.
- Listing all worktrees at Stop was rejected: the cost grows with other
  sessions' worktrees, and it misses separate clones.
- A credited command is also approved, because the rewrite skips the permission
  prompt. Crediting any checkout after `cd` was rejected: an unknown clone could
  then approve the commands it declares. A clone uses the recovery lane.
- Accepted limit: a forged `.git` file at the listed path of a deleted worktree
  is not detected, because it can be identical to the real one. Whoever can
  write there can normally also change `VALIDATION.toml` in a live worktree.
- A nested repository without its own `VALIDATION.toml` still counts as part of
  the enclosing checkout, as before.

### Evidence

- Eight new tests failed before the change and passed after it: on the missing
  marker, the missing block, the uncredited `cd` run, or the release of a
  checkout's record.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/545>
