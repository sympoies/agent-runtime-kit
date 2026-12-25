## 2026-12-25 - Refuse a push whose shell syntax cannot be read with certainty
<!-- devlog-id: 2026-12-25-unreadable-push-syntax -->

### Result

- The delivery hook refuses a push with an unquoted expansion, glob or
  parenthesis in its words, a quoted parameter that zsh can modify, or an
  uncertain boundary around it.

### Why / context

- Earlier rules modelled how each shell reads a form, and each review round
  found another form that shells read differently. This change refuses such
  text instead of modelling it.
- A `case` inside parentheses, or a comment there with a quote, parenthesis or
  `$`, now makes a push in the same command unverified. The push then needs its
  own tool call.
- A comment inside parentheses never makes a refused command pass. The hook
  reads such a command without the comment and also as typed, and keeps the
  stricter verdict. The one exception is a subshell that holds only a comment
  line and a literal push.

### Evidence

- The new refusal cases failed on main before the change and passed afterward.
- Random pushes were run in zsh, bash and dash with a stub `git`. No allowed
  push reached the default branch.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/544>
