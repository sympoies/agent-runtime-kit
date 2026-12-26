## 2026-12-26 - Guard container environment output
<!-- devlog-id: 2026-12-26-guard-container-environment-output -->

### Result

- The shared sensitive-read guard checks container inspection and Docker exec
  before downstream filters.

### Why / context

- Images can carry environment values too. Only network and volume types permit
  an unformatted inspection. A single recognized field keeps routine health and
  port queries available.

### Evidence

- The synthetic hook test reproduced 87 missing refusals before the fix. All
  nine sensitive-read tests passed afterward.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/592>
