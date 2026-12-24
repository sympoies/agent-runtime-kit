## 2026-12-24 - Close more ways to push the default branch unnoticed
<!-- devlog-id: 2026-12-24-push-verdict-gaps -->

### Result

- The delivery hook refuses an expanded refspec destination in every checkout,
  reads the destination after the last colon, and gives a push the same verdict
  with and without redirections.

### Why / context

- The first version of the rule covered only checkouts that may be on the
  default branch, although an explicit refspec can push to it from anywhere.
- The tokenizer split a command at the `&` of `2>&1`, so `git push origin 2>&1
  HEAD:main` passed. Redirections are now removed before the text is split.
  Only this hook uses that step.

### Evidence

- The new cases failed on main before the change and passed afterward.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/541>
