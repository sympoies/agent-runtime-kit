## 2026-12-26 - Keep hook handlers available during policy changes
<!-- devlog-id: 2026-12-26-hook-policy-cutover -->

### Result

- Sync installs all selected handler sets before publishing the shared policy
  and retires obsolete files after validation.

### Why / context

- Replacing handlers first can strand the previous policy during removals. The
  temporary inventory includes verified files from both revisions, and an
  atomic directory exchange keeps the live path present.

### Evidence

- The two policy publication tests failed on both products before the change.
  All five focused tests passed afterward, including interruption before and
  after publication and a successful retry.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/586>
