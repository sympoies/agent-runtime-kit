## 2026-12-24 - Close more ways to push the default branch unnoticed
<!-- devlog-id: 2026-12-24-push-verdict-gaps -->

### Result

- The delivery hook refuses an expanded refspec destination in every checkout,
  reads the destination after the last colon, and drops redirections before it
  judges a push.

### Why / context

- The first version of the rule covered only checkouts that may be on the
  default branch, although an explicit refspec can push to it from anywhere.
- The tokenizer split a command at the `&` of `2>&1`, so `git push origin 2>&1
  HEAD:main` passed. Redirections are now removed before the text is split.
  Only this hook uses that step.
- Review found targets that ended too early or too late, which hid a later
  refspec. Shells also disagree on forms such as `>! word`, `{fd}>file`,
  `10>file` and `&>file`, so the hook reads those once per shell and refuses the
  push if any reading is refused.

### Evidence

- The new cases failed on main before the change and passed afterward.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/541>
