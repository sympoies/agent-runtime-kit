## 2026-12-25 - Split the shared hook tests over two CI runners
<!-- devlog-id: 2026-12-25-split-hook-suite-ci-shards -->

### Result

- The gate job of the ci workflow runs as two parts. One runs the full gate
  stack with half of the shared hook cases, the other runs the remaining half.
- The hook test runner reads HOOKS_TEST_SHARD (i/N). Without it, every case
  runs, so the local gate command is unchanged.

### Why / context

- Slow hosted runners reached the 15-minute limit without a test failure. The
  serial hook suite took about 75% of the job.
- More worker processes on one runner were ruled out because of the known
  load-sensitive race in the dirty-checkout-adoption tests. Separate runners
  stay serial and add no load.

### Evidence

- The last 20 successful runs on main took 529 to 874 seconds (median 695). The
  recorded per-test times put the slowest of them at about 500 seconds after
  the split. The pull request lists the measured times.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/557>
