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
- The extra reading has a CPU time limit for each handler run. A guard that
  passes its deadline can only warn, and then a write that was refused before
  would be allowed. A count or depth limit was ruled out, because the cost for
  each character differs far too much between real and nested commands.
- The limit has to cover every step of the extra reading. A copy of the `mkdir`
  directories for each command, outside the checks, let one command pass the
  deadline, so the walk now records only how many directories it has. A line
  with very many here-document operators costs far more than its length in one
  step that cannot stop, so such a command gets no extra reading.

### Evidence

- The new cases failed on main before the change and passed afterward.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/582>
