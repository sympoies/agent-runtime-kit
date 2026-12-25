## 2026-12-25 - Read uncertain push words without a model of each shell
<!-- devlog-id: 2026-12-25-drop-per-shell-push-model -->

### Result

- The delivery hook reads a word that a shell may pass on in both ways, instead
  of once per shell. It also refuses a push with an unquoted expansion before
  its dry-run option, and `{ git push origin }`, which zsh runs without a
  refspec.

### Why / context

- The earlier change refuses a push that it cannot read, so the table of what
  zsh, bash and dash do was no longer needed. Each uncertain word is read
  independently, because one choice for all of them allowed a push that bash
  runs.
- A command with too many uncertain words to read every way is refused if its
  command line names Git, or if it has an expansion that can. Review found that
  a limit note from an earlier command hid the limit of a later push, and that a
  glob can spell Git.
- Correction to the entry about unreadable push syntax of the same day: it says
  that no allowed push reached the default branch. One could: `{ git push
  origin }` in zsh. The hook also allowed it before that change.

### Evidence

- The new refusal cases failed on main before the change and passed afterward.
  The verdicts of about 9,700 paragraphs of real shell scripts did not change.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/544>
