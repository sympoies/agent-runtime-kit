## 2026-12-26 - Guard container environment output
<!-- devlog-id: 2026-12-26-guard-container-environment-output -->

### Result

- The shared sensitive-read guard checks inspection and exec output for both
  Docker and Podman before downstream filters.

### Why / context

- Images can carry environment values too. Only network and volume types permit
  an unformatted inspection. A single recognized field keeps routine health and
  port queries available. Both container guards share a launcher and SSH
  reader so wrappers cannot hide commands from just one guard.

### Evidence

- The synthetic hook test reproduced 87 missing refusals initially and 45
  more during review. All nine sensitive-read tests and both unchanged
  privileged-container tests passed after the repair.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/592>
