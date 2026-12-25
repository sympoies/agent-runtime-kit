## 2026-12-25 - Read past a here-document in a quoted script
<!-- devlog-id: 2026-12-25-heredoc-in-quoted-script -->

### Result

- The command hooks no longer lose the commands after a here-document that is
  inside a quoted script, such as a `bash -c` script over several lines.

### Why / context

- The step that removes here-document bodies reads one line at a time. It took
  a here-document in a quoted script for one of the outer command and removed
  its closing line. When the script itself was read, the here-document had no
  end, so the rest of the script was dropped as its body.
- The hooks also keep the old reading as a second one, so a command that was
  refused because of it stays refused.
- The checkout lease guard judges the two readings one after the other. It has
  rules that allow one command per call, and a joined list counted one command
  twice.
- The sensitive read guard also judges them one after the other. It treats a
  command in a substitution differently, and the joined list put the old reading
  into a scope of its own.

### Evidence

- The new cases failed on main before the change and passed afterward.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/558>
