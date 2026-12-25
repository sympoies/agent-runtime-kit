## 2026-12-25 - Find the shell behind a leading redirection
<!-- devlog-id: 2026-12-25-heredoc-leading-redirection -->

### Result

- The delivery hook now finds the shell that runs a quoted here-document when a
  redirection comes before its name, as in `>log bash <<'E'`, or when the
  command has a duplication such as `2>&1`. It refuses a default-branch push in
  that body, as it does without the redirection.

### Why / context

- The hook took the first word after the operators as the command name, and the
  tokenizer splits `2>&1` at the `&`. In both cases it treated the body as
  data.
- Which here-document counts as a validation run did not change. That decision
  is shared code, so the change is only in the step that blocks.

### Evidence

- The new refusal cases failed on main before the change and passed afterward.
  A comparison of 58,000 generated here-document commands found none that main
  refuses and the change allows.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/567>
