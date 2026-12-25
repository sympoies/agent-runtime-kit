## 2026-12-24 - Refuse privileged containers
<!-- devlog-id: 2026-12-24-refuse-privileged-containers -->

### Result

- Codex and Claude Bash calls that run or create a Docker container with
  `--privileged` are refused, with alternatives in the message.

### Why / context

- An agent started two privileged containers with a full init system to test a
  unit file. They changed a kernel setting on the shared host and stopped its
  console login.
- The handler id is compiled into `agent-hook`, so the policy needs the
  nils-cli release that admits it. Older releases reject the whole bundle, so
  the minimum and validated release moved to `v1.47.17`.
- Every repository was searched for scripts that need the flag. None was found,
  so there is no allowlist.

### Evidence

- The registration test failed before the change and passed after it. The guard
  tests include the two commands from the incident.
