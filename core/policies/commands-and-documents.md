# Commands for procedures, documents for judgment

A repeated procedure belongs in a command: a script or CLI subcommand, not shell
lines pasted into a document. A document explains when and why.

**Asked to document steps that repeat unchanged? Do not write them down yet.**
Reply with the existing command, or propose one. Write the steps out only if the
requester declines the command.

1. **Command for the action.** When agents repeat fixed steps, or often get them
   wrong, provide a command. Its defaults do the right thing: bounded output,
   safe scope, and a clear error before any effect.
2. **`--help` for usage.** Syntax, options, examples and exit codes live in
   `--help`, not in a second copy in a document. A rule names the command to run.
3. **Document for judgment.** Keep background, trade-offs, exceptions and
   recovery in a document. Link it from `--help` or the rule.
4. **Not everything becomes a command.** Check native and existing tools first.
   Do not build a command for a rare task or one that needs judgment. Remove a
   command that shows no measured benefit.
5. **Prefer a check to a sentence.** If a tool can prevent a mistake, enforce it
   there instead of adding another rule to read.
