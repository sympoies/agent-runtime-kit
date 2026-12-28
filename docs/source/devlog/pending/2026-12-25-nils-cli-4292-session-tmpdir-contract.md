## 2026-12-25 - Session TMPDIR contract is a real short path
<!-- devlog-id: 2026-12-25-nils-cli-4292-session-tmpdir-contract -->

### Result

- The write-location contract names the session tmp directory with eight
  characters derived from the session ID and requires TMPDIR to be its resolved
  path.

### Why / context

- The earlier short symlink under /tmp kept socket paths short but broke tools
  that reject symlink ancestors, and left entries under /tmp to reclaim.

### Evidence

- agent-session implements the contract in the linked issue; this change is
  documentation only.

### Links

- <https://github.com/sympoies/nils-cli/issues/4292>
