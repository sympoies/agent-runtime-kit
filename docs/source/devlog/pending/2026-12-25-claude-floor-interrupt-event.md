## 2026-12-25 - Claude floor moves to 2.1.335
<!-- devlog-id: 2026-12-25-claude-floor-interrupt-event -->

### Result

- The Claude minimum and recommended version and the container pin moved from
  2.1.261 to 2.1.335, effective 2026-12-26.

### Why / context

- The hook policy is about to register `Interrupt`. Settings that name it make
  an older Claude Code stop at a Settings Warning dialog at each interactive
  start.
- The baseline audit requires one version for minimum and recommended, so the
  floor did not move to a newer release that nothing here needs.
- The effective date leaves one day instead of the usual 14, so that the documents
  do not allow a version that stops at the dialog once the hook is on `main`.

### Evidence

- 2.1.261 and 2.1.334 opened the dialog. 2.1.335 started normally with the same
  settings and sent `Interrupt` for a denied permission.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/569>
