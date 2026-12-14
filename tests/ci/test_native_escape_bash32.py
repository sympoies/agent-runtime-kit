#!/usr/bin/env python3
"""The personal-escape hook must survive bash 3.2 with an empty array (#509).

bash 3.2 treats `"${arr[@]}"` on an EMPTY array as an unbound variable under
`set -u` and aborts; bash 4.4 and later do not. The personal-escape
publication hook in `REVIEW_OUTCOME_POSTING_CONTRACT.md` extracts as
`native-escape-block.sh` in the runtime-smoke probe and ran with
`THREAD_FILE_ARGS=()` (a clean review carries no `--thread-file`), so it
aborted before reaching forge-cli on macOS system bash 3.2. The guarded form
`"${arr[@]+"${arr[@]}"}"` expands identically for every non-empty array and
yields zero words when empty.

This test runs the contract's own hook block under a bash 3.x when one exists:
`/bin/bash` on a macOS host is the system bash 3.2 that matters (the same
detection `scripts/ci/macos-portability-audit.sh` uses), or the binary named
by the `BASH32_BIN` override — the #506 approach of building bash 3.2 from
release source on Linux, honoring the same override pattern as `AGENT_HOOK_BIN`
in `test_hook_dispatch_budget.py`. Where no bash 3.x exists (Linux CI runners)
the test skips with a notice, the same trade-off the audit's bash32-parse
oracle makes; the macOS acceptance run is the authoritative lane.

The gate is wired into `scripts/ci/all.sh` position 15 next to the
portability audit, so the macOS acceptance lane executes it and Linux runners
skip it visibly. Both reachable empty-array sites are covered: the
publication block's THREAD_FILE_ARGS (a clean review carries no
`--thread-file`) and the final direct-outcome block's FINAL_REVIEW_IDENTITY
(portable mode carries no identity prefix).
"""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = (ROOT / 'core/skills/code-review/code-review-specialists/references/'
            'REVIEW_OUTCOME_POSTING_CONTRACT.md')
ANCHOR = 'In `personal-escape` mode, publish the merged report'
FINAL_ANCHOR = 'For the final direct outcome note'

PROVENANCE_LINES = [
    'publisher refused the author session; independent review identity: unavailable',
    'escape authorization: policy grant grant-0123456789 (principal-a revision 3)',
]

# The harness sets the workflow-local inputs the contract's hook consumes, then
# sources the hook block. bash 3.2-compatible shell only: no mapfile, no
# associative arrays, no `${var,,}`.
HARNESS = '''set -euo pipefail
THREAD_FILE_ARGS=()
if [ "$3" != NONE ]; then
  THREAD_FILE_ARGS=(--thread-file "$3")
fi
REVIEW_LENS_ARGS=(--lens testing)
REVIEW_PUBLICATION_MODE=personal-escape
PR_NUMBER=107
OWNER_REPO=acme/widget
EXPECTED_REVIEW_HEAD=215dc45f08007e4ba1a3c0498e87fa66738760b2
REVIEW_COMMENT_FILE="$2"
REVIEW_PERSONAL_ESCAPE_REASON="publisher refused the author session"
REVIEW_ESCAPE_AUTHORIZATION_SOURCE=policy-grant
REVIEW_ESCAPE_GRANT_ID=grant-0123456789
REVIEW_ESCAPE_GRANT_POLICY="principal-a revision 3"
. "$1"
'''

# Portable-mode harness for the final direct-outcome block: the escape
# pre-check is skipped and FINAL_REVIEW_IDENTITY stays empty — the contract's
# other reachable empty-array site (#509 failure class). bash 3.2-compatible
# shell only: no mapfile, no associative arrays, no `${var,,}`.
FINAL_HARNESS = '''set -euo pipefail
REVIEW_PUBLICATION_MODE=portable
PROVIDER=github
OWNER_REPO=acme/widget
PR_NUMBER=107
REVIEW_DECISION=comments-only
REVIEW_COMMENT_FILE="$2"
REVIEW_LENS_ARGS=(--lens testing)
. "$1"
'''


def bash32_binary():
    """A bash 3.x to run the hook under, or None when the host has none."""
    override = os.environ.get('BASH32_BIN', '').strip()
    candidates = [override] if override else []
    candidates.append('/bin/bash')
    for candidate in candidates:
        if not candidate or not os.access(candidate, os.X_OK):
            continue
        try:
            result = subprocess.run([candidate, '--version'], text=True,
                                    capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        first_line = result.stdout.splitlines()[0] if result.stdout else ''
        if 'version 3.' in first_line:
            return candidate
    if override:
        raise RuntimeError(
            f'BASH32_BIN={override!r} is not an executable bash 3.x; unset it '
            'to fall back to /bin/bash detection, or point it at a bash 3.2 '
            'build (the #506 approach)')
    return None


class NativeEscapeBash32Tests(unittest.TestCase):
    def extract_block(self, anchor):
        """The first bash fence after `anchor` in the contract."""
        text = CONTRACT.read_text(encoding='utf-8')
        match = re.search(r'```bash\n(.*?)\n```', text[text.index(anchor):], re.S)
        self.assertIsNotNone(match, f'hook block not found after {anchor!r}')
        return match.group(1) + '\n'

    def setUp(self):
        self.bash32 = bash32_binary()
        if self.bash32 is None:
            self.skipTest(
                'no bash 3.x on this host; set BASH32_BIN to a locally built '
                'bash 3.2 (the #506 approach) to run this gate anyway')
        block = self.extract_block(ANCHOR)
        self.assertIn('THREAD_FILE_ARGS', block)
        self.assertIn('--submit-review', block)
        final_block = self.extract_block(FINAL_ANCHOR)
        self.assertIn('FINAL_REVIEW_IDENTITY=()', final_block)
        self.assertIn('"${FINAL_REVIEW_IDENTITY[@]+"${FINAL_REVIEW_IDENTITY[@]}"}"',
                      final_block)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.bin_dir = root / 'bin'
        self.bin_dir.mkdir()
        forge = self.bin_dir / 'forge-cli'
        # One argv word per line so the test can pin word granularity: the
        # guarded form must yield zero words when empty and every element as
        # its own word when non-empty.
        # The env marker records FORGE_AS as seen by the provider command, so
        # a test can pin whether an identity prefix rode along.
        forge.write_text('#!/usr/bin/env bash\n'
                         'printf \'%s\\n\' "$@" >>"$FAKE_PROVIDER_CALLS"\n'
                         'printf \'%s\' "${FORGE_AS-__unset__}" >"$FAKE_PROVIDER_ENV"\n')
        forge.chmod(0o755)
        self.calls = root / 'provider-calls'
        self.report = root / 'report.md'
        self.report.write_text('\n'.join(PROVENANCE_LINES) + '\n',
                               encoding='utf-8')
        self.block = root / 'native-escape-block.sh'
        self.block.write_text(block, encoding='utf-8')
        self.harness = root / 'harness.sh'
        self.harness.write_text(HARNESS, encoding='utf-8')
        self.final_block = root / 'final-outcome-block.sh'
        self.final_block.write_text(final_block, encoding='utf-8')
        self.final_harness = root / 'final-harness.sh'
        self.final_harness.write_text(FINAL_HARNESS, encoding='utf-8')
        self.env_marker = root / 'provider-env'

    def run_block(self, harness, block, *extra):
        env = os.environ.copy()
        env['PATH'] = f'{self.bin_dir}{os.pathsep}{env["PATH"]}'
        env['FAKE_PROVIDER_CALLS'] = str(self.calls)
        env['FAKE_PROVIDER_ENV'] = str(self.env_marker)
        return subprocess.run(
            [self.bash32, str(harness), str(block), str(self.report), *extra],
            env=env, text=True, capture_output=True, timeout=60)

    def run_hook(self, thread_file):
        return self.run_block(self.harness, self.block,
                              str(thread_file) if thread_file is not None else 'NONE')

    def provider_args(self):
        self.assertTrue(self.calls.exists(),
                        'forge-cli was never reached by the hook')
        return self.calls.read_text(encoding='utf-8').splitlines()

    def test_personal_escape_hook_runs_under_bash32_with_empty_thread_args(self):
        result = self.run_hook(thread_file=None)
        self.assertEqual(
            result.returncode, 0,
            f'hook aborted under {self.bash32}: {result.stderr}')
        args = self.provider_args()
        # The clean-review shape: no --thread-file anywhere, the comments-only
        # native review posted at the exact expected head.
        self.assertNotIn('--thread-file', args)
        expected_pairs = {
            '--provider': 'github',
            '--repo': 'acme/widget',
            '--decision': 'comments-only',
            '--expected-head': '215dc45f08007e4ba1a3c0498e87fa66738760b2',
            '--comment-file': str(self.report),
            '--lens': 'testing',
            '--format': 'json',
        }
        for index, word in enumerate(args):
            if word in expected_pairs:
                self.assertLess(index + 1, len(args),
                                f'{word} has no value in {args}')
                self.assertEqual(args[index + 1], expected_pairs[word])
        self.assertIn('--submit-review', args)

    def test_personal_escape_hook_passes_thread_file_args_under_bash32(self):
        thread_file = Path(self.tmp.name) / 'review-threads.json'
        thread_file.write_text('[]\n', encoding='utf-8')
        result = self.run_hook(thread_file=thread_file)
        self.assertEqual(
            result.returncode, 0,
            f'hook aborted under {self.bash32}: {result.stderr}')
        args = self.provider_args()
        self.assertIn('--thread-file', args)
        index = args.index('--thread-file')
        self.assertLess(index + 1, len(args))
        self.assertEqual(args[index + 1], str(thread_file),
                         '--thread-file must carry its own argv word')

    def test_final_outcome_hook_runs_under_bash32_with_empty_identity_in_portable_mode(self):
        # Portable mode leaves FINAL_REVIEW_IDENTITY empty: the contract's
        # other reachable empty-array site, the same #509 failure class. Under
        # bash 3.2 + set -u an unguarded expansion aborts the block before it
        # reaches forge-cli.
        result = self.run_block(self.final_harness, self.final_block)
        self.assertEqual(
            result.returncode, 0,
            f'hook aborted under {self.bash32}: {result.stderr}')
        args = self.provider_args()
        self.assertEqual(args, [
            '--provider', 'github', 'pr', 'review', '107',
            '--repo', 'acme/widget',
            '--decision', 'comments-only',
            '--comment-file', str(self.report),
            '--lens', 'testing',
            '--format', 'json',
        ])
        # The guard must yield zero words: portable mode carries no identity
        # prefix, so forge-cli must not see FORGE_AS.
        self.assertEqual(self.env_marker.read_text(encoding='utf-8'), '__unset__')


if __name__ == '__main__':
    unittest.main()