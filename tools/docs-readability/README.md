# Shared documentation readability checks

The [writing policy](../../core/policies/human-docs.md) describes the human
review. The lint rules provide a small, reproducible check alongside that review.
Node.js 22 or newer and npm are required.

Run `npm ci --prefix tools/docs-readability`, then run
`npm test --prefix tools/docs-readability` and
`npm run lint --prefix tools/docs-readability`. The lint command checks the
policy; `bash scripts/ci/all.sh` installs the locked dependencies and runs both.

## Use in another repository

Check out this kit at a reviewed, full merge commit SHA and record that pin in
the consumer's setup or CI. Install its locked dependencies with
`npm ci --ignore-scripts --prefix <kit-checkout>/tools/docs-readability`.
From the consumer's working directory, run:

```sh
<kit-checkout>/tools/docs-readability/bin/docs-lint README.md docs/guide.md
```

Pass the maintained files or directories to check; directories are searched
recursively for Markdown files. Paths are relative to the working directory.
Missing paths fail with exit code 2; findings return 1 and a clean run returns
0. Only the supplied paths are linted. Do not copy the rules or configuration
into the consumer: the entrypoint loads them from the pinned checkout. Expand
the list as maintained documents are cleaned, and run the same command in local
validation and CI using the consumer's resource wrapper where applicable.

The checks flag three consecutive bold-label bullets, prose paragraphs longer
than 600 Unicode code points, and paragraphs with two em dashes or headings
with emoji. Code blocks and tables are excluded; inline code and link URLs do
not count as prose. Reference link definitions permit long URLs. Use a local
lint disable with a reason when preserving a quotation requires an exception.
Lint does not judge whether the answer or example is useful.

## Opt in to reference checks

The separate `bin/docs-check` command reads tracked Markdown from a Git commit.
Upgrading the pinned kit leaves `docs-lint` unchanged. Use the same full SHA
and locked installation described above. Set `KIT` to that checkout outside
the consumer and run from the consumer root. See `bin/docs-check --help` for
options and exit codes.

### Adopt and reduce a baseline

Choose maintained files or directories, or use `.` for all Markdown.
Generate the initial baseline from a reviewed commit before adding new work.

```sh
"$KIT/tools/docs-readability/bin/docs-check" --write-baseline README.md docs > .docs-check-baseline.json
```

Review and commit the file. Each key hashes the source path, rule and
normalized reference. Its count allows that many occurrences after line
moves. A replacement or an extra occurrence fails. Regenerate with the same
scope after repairs and review the reductions. A missing or invalid baseline
stops the check. Keep the baseline under review like the CI workflow itself.

Add the following command to the consumer's `VALIDATION.toml` command list
and run the same validation in CI on the committed tree. Fetch the target
branch and set `BASE_SHA` to its trusted commit with the baseline in place.
The base comparison rejects increases even when a change edits the baseline.

```toml
[[validation]]
context = "project-dev"
commands = ['"$KIT/tools/docs-readability/bin/docs-check" --base "$BASE_SHA" README.md docs']
```

### What counts as a reference

- Markdown links and images resolve from the source document. Queries are
  ignored. Markdown fragments use GitHub heading slugs, including duplicate
  suffixes. Directory fragments use the directory's `README.md`. External
  URLs are skipped. The check never follows symlinks or consults untracked files.
- An inline code span must contain exactly one literal form below. Fences,
  indented code, globs, shell expressions, angle-bracket placeholders, parent
  paths and URLs are outside the grammar. Mark illustrative or cross-repository
  snippets with `Example:` in the prose on the same line or put them in fences.
  Other prose markers include “e.g.”, “for instance”, “placeholder”, “another
  repo” and “other repo”. Words inside code spans never mark a line.
- Both `src/task.js` and `./src/task.js` refer to a file under the repository
  root. An unprefixed path must contain a slash. For either form, the first
  directory must be tracked at the checked revision. Use `./` for root files.
  Filenames require an extension. Components use ASCII letters, digits,
  underscores and hyphens. Dots separate file extensions.
- `make build` checks a literal target in the root Makefile. `npm run build`
  checks a script key in the root package.json. Each check requires the
  corresponding manifest. Names start with a lowercase letter or digit and
  continue with ASCII letters, digits, underscores, dots or hyphens. Script
  names can also contain colons. Only static target lists at the start of a
  Makefile line are read. Commands and manifest content are never executed.
- Structural findings under a directory named `devlog`, `journal`, `reports`,
  `evidence` or `archive` are reported separately from baseline debt and
  never block the check.

### Protect public documentation

Use a trusted job with a reviewed checker and a trusted base. Supply
`DOCS_CHECK_DENYLIST` from the CI secret store or a private environment
outside the checkout as a JSON array of nonblank, single-line literal strings.
Scope it to this step alone. Never put values in the repository, command
arguments or logs. Fetch both commit objects. Run the pinned checker directly
without executing the proposed tree's code, configuration or workflow.
Keep ordinary untrusted PR jobs free of secrets.

```sh
"$KIT/tools/docs-readability/bin/docs-check" --public --base "$BASE_SHA" --revision "$HEAD_SHA" README.md docs
```

Public mode requires the list and a base. It compares case-insensitive
occurrence counts per term and file against the base, including raw code
blocks and records. New matches block delivery. A selected path that contains
a term and is absent from the base also blocks delivery, even when the file
contents are clean. The checker reports that path at line 1. Diagnostics show
only the file, line and rule and redact the entire path whenever it matches.
Privacy counts and terms stay out of the committed baseline. A structural run
alone gives no privacy verdict.
