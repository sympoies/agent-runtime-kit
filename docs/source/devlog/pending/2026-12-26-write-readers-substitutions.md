## 2026-12-26 - See writes in quoted and backtick substitutions
<!-- devlog-id: 2026-12-26-write-readers-substitutions -->

### Result

- The three shared write readers in the hooks see a write in a double-quoted or
  backtick command substitution. The secret scan, the project memory guard and
  the portable paths scan refuse it as they refuse the plain write.

### Why / context

- The readers split the text into words, so a quoted substitution stayed one
  word and was never read as a command.
- Each substitution body is read as one more command, in addition to the old
  reading, so no earlier result is lost. It takes the directory at the command
  that holds it, or that opens its here-document, found in one pass.
- The extra reading joins the comment and here-document readings. A body is
  read once for each of them, because without that limit the cost grew much
  faster with each level of nesting.
- The extra reading has a CPU budget for each handler. Copying every directory
  for each command exhausted it, so the walk now records a directory count.
  Long lines with many here-document operators can consume the whole budget
  in one step. The readers skip the extra work above the operator-work limit.
- Splitting out substitutions can also take longer than the portable paths
  guard's five-second deadline. Its timeout only warns. Both artifact routing
  and content scanning now get to refuse the original write before any extra
  reading. The guard reads again only if it allowed the command and
  deferred a substitution.

### Evidence

- The new cases failed on main before the change and passed afterward.
- The three costly commands from review and a content-only refusal all
  reached the extra parser before the fix. The order tests now block each
  even with that parser set to raise.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/582>
