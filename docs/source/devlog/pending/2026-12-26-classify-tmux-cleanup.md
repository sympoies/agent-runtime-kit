## 2026-12-26 - Classify unsafe tmux cleanup before policy registration
<!-- devlog-id: 2026-12-26-classify-tmux-cleanup -->

### Result

- The shared classifier refuses ambiguous server cleanup and tmux
  process-pattern termination with the same probe guidance.

### Why / context

- An inherited TMUX can override isolation by TMUX_TMPDIR. Registration waits
  for a released agent-hook mapping on every managed host because one unknown
  handler invalidates the bundle.

### Evidence

- The baseline allowed 39 unsafe forms per product. An isolated dispatcher with
  the candidate mapping blocked all 49 denial cases and allowed all 24 controls
  per product.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/587>
