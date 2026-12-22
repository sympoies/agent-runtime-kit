## 2026-12-23 - Refuse commands that print environment values
<!-- devlog-id: 2026-12-23-guard-environment-dumps -->

### Result

- The sensitive read guard now also refuses environment listings that show
  values and printing a token variable. It is registered for Codex and Claude
  Bash calls and fails closed.

### Why / context

- An agent listed its environment by prefix and put every service token in its
  transcript. The guard existed but was never registered.
- Registering it unchanged would have refused writing a .env file through a
  here-document and sed -i, so output targets are no longer treated as reads.

### Evidence

- The new guard tests failed on 22 commands before the change and passed
  afterward, including delivery through the released dispatcher for both
  providers.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/424>
