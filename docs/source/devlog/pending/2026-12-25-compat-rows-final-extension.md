## 2026-12-25 - One final extension for compat rows expiring 2026-12-31
<!-- devlog-id: 2026-12-25-compat-rows-final-extension -->

### Result

- own-compat-audit accepts one more move of a scheduled deadline, recorded in
  `final_extension`, only on a row that fetched main already records with
  `extension`. Both fields are immutable once published and there is no third
  move.
- All 51 scheduled rows move to 2027-01-31 and none is dropped. The other 37
  rows are all kept, with dates from 2027-02-24 to 2027-06-23.

### Why / context

- All 88 rows shared one expiry, so every pull request would have failed from
  2026-12-31. The maintainer approved exactly one more move; expired rows still
  fail.
- No scheduled row can be deleted without the prerequisites of its owner issue.
  The replaced-handler annotation names need no host step, but changing them is
  a rename that #331 owns, not a deletion.
- A second field keeps the first decision text intact, so the audit can tell
  the two approvals apart and refuse a third.

### Evidence

- The second-extension case failed on main with `malformed kind fields` before
  the change and passes after it; refusals for a third move, a missing
  decision, a 32-day move and a rewritten first extension are in
  tests/ci/test_own_compat_audit.py.
- The audit passes at --today 2026-12-31 and 2027-01-30, and fails at
  2027-01-31 with the 51 scheduled rows expired.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/550>
