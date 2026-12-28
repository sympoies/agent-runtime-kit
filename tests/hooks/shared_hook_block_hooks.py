"""Shared hook tests: block hooks."""
from __future__ import annotations

from shared_hook_helpers import (
    HookTestCase,
    json,
    Path,
    command_payload,
    run_hook,
    shlex,
    tempfile,
    subprocess,
)


class BlockHooksTests(HookTestCase):

    def test_sensitive_read_guard_commands_and_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sensitive = root / "sample.env"
            ordinary = root / "ordinary.txt"
            sensitive.write_text("TOKEN=fake-value\n", encoding="utf-8")
            ordinary.write_text("example\n", encoding="utf-8")
            env = {"AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS": str(root / "*.env")}
            readers = ("cat", "awk '{print $1}'", "sed -n p", "head", "tail", "less", "bat")
            for reader in readers:
                with self.subTest(reader=reader):
                    code, decision, stderr = run_hook(
                        "block-sensitive-file-reads.py",
                        command_payload(f"{reader} {shlex.quote(str(sensitive))}"),
                        cwd=root, env=env,
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assert_blocked(decision, "secret-structure")
                    self.assertNotIn("fake-value", str(decision))
            for command in (
                f"grep -c TOKEN {shlex.quote(str(sensitive))}",
                f"secret-structure {shlex.quote(str(sensitive))}",
                f"cat {shlex.quote(str(ordinary))}",
            ):
                with self.subTest(command=command):
                    code, decision, stderr = run_hook(
                        "block-sensitive-file-reads.py", command_payload(command),
                        cwd=root, env=env,
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assert_allowed(decision)
            code, decision, stderr = run_hook(
                "block-sensitive-file-reads.py", command_payload(f"cat {shlex.quote(str(sensitive))}"),
                cwd=root, env={"AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS": str(ordinary)},
            )
            self.assertEqual(code, 0, stderr)
            self.assert_allowed(decision)

    def test_secret_structure_outputs_names_and_counts_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "synthetic.env"
            fixture.write_text("TOKEN=fake-value\nMODE=other-fake-value\nPrivateKey fake-private-value\n", encoding="utf-8")
            helper = Path(__file__).resolve().parents[2] / "core/hooks/shared/secret-structure"
            result = subprocess.run([str(helper), str(fixture)], text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("TOKEN", result.stdout)
            self.assertIn("MODE", result.stdout)
            self.assertIn("PrivateKey", result.stdout)
            self.assertIn("3", result.stdout)
            self.assertNotIn("fake-value", result.stdout + result.stderr)
            self.assertNotIn("fake-private-value", result.stdout + result.stderr)

    def assert_sensitive_guard(self, blocked: tuple[str, ...], allowed: tuple[str, ...]) -> None:
        for commands, check in ((blocked, self.assert_blocked), (allowed, self.assert_allowed)):
            for command in commands:
                with self.subTest(command=command):
                    code, decision, stderr = run_hook(
                        "block-sensitive-file-reads.py", command_payload(command),
                        env={"DEMO_SERVICE_TOKEN": "fake-value"},
                    )
                    self.assertEqual(code, 0, stderr)
                    check(decision, *(("blocked",) if commands is blocked else ()))
                    self.assertNotIn("fake-value", str(decision))

    def test_sensitive_read_guard_blocks_environment_dumps(self) -> None:
        self.assert_sensitive_guard(
            blocked=(
                "env",
                "env | grep '^DEMO_'",
                "cd /tmp && env -u HOME | sort | head",
                "env 2>/dev/null",
                "env | tee names.txt",
                "bash -c 'env | sort'",
                "printenv",
                "export -p",
                "declare -x | grep DEMO",
                "set",
                "tmux show-environment -g",
                "tmux show-env -g",
                "cat /proc/self/environ",
                "tr '\\0' '\\n' < /proc/$PPID/environ",
                "strings /proc/1234/environ",
                "xargs -0 -n1 < /proc/self/environ",
                'echo "$(env)"',
                "bash <<EOF\nenv\nEOF",
                "env | cut -d= -f2",
                "env | wc -l; env",
            ),
            allowed=(
                "env | cut -d= -f1",
                "env | grep '^DEMO_' | cut -d = -f 1 | sort",
                "env | sed 's/=.*//'",
                "env | awk -F= '{print $1}'",
                "env | grep -c DEMO",
                "env -0 | cut -z -d= -f1",
                "env | grep -oE '^[A-Z_]+'",
                "command -v env",
                "env --version",
                "env > /tmp/snapshot",
                "env | sort > /tmp/snapshot",
                "env 2>&1 | cut -d= -f1",
                "tr '\\0' '\\n' < /proc/self/environ | cut -d= -f1",
                "names=$(env)",
                "VENV=/tmp/env",
                'D=$PWD/env; mkdir -p "$D"',
                'case "$1" in prod|env) make ;; esac',
                'case "$1" in env|prod) make ;; set) make ;; esac',
                "cat > run.sh <<EOF\nenv\nset\nEOF",
                "tmux show-environment -g | cut -d= -f1",
                "awk 'BEGIN { for (name in ENVIRON) print name }'",
                "env MODE=test make check",
                "export MODE=test",
                "set -euo pipefail",
                "declare -a names",
                "echo env",
            ),
        )

    def test_sensitive_read_guard_container_environments(self) -> None:
        dumps = [
            f"{inspect} {options}sample"
            for inspect in ("docker inspect", "docker container inspect", "podman inspect")
            for options in (
                "", "--format '{{.Config}}' ", "-f '{{json .Config.Env}}' ",
                "--format='{{.}}' ", "-f'{{json .}}' ",
            )
        ]
        dumps.extend(
            f"{engine} image inspect {options}sample"
            for engine in ("docker", "podman")
            for options in ("", "--format '{{json .Config}}' ", "-f '{{.Config.Env}}' ")
        )
        dumps.extend((
            "timeout 10 docker inspect sample",
            "timeout 5 docker exec sample env",
            "stdbuf -oL docker inspect sample",
            "timeout 10 ssh host docker inspect sample",
            "ssh host 'timeout 5 docker inspect sample'",
            "ssh $OPTS host docker inspect sample",
            "docker $OPTS inspect sample",
            "docker $OPTS image inspect sample",
            "podman --root /tmp/x inspect sample",
            "podman exec -l env",
            "podman exec -l=0 sample env",
            "podman exec --latest printenv",
            "docker exec $FLAGS sample env",
            "docker exec $NAME env",
            "podman exec sample env",
            "podman exec sample printenv",
            "podman container exec sample env",
            "docker exec sample env",
            "docker exec sample printenv",
            "docker inspect --type image sample",
            "docker inspect sample -f '{{.State.Status}} {{.Config.Env}}'",
            "docker inspect -f '{{index .Config \"Env\"}}' sample",
            "docker inspect -f \"$template\" sample",
            "docker inspect sample -- --format '{{.Image}}'",
            "docker inspect -f '{{.Image}}' sample --format json",
            "sudo docker --context demo container inspect sample",
            "sh -c 'podman inspect sample'",
            "ssh -p 2222 host 'docker inspect sample'",
            "ssh host docker exec sample printenv",
            "docker exec -it -u 1000 sample sh -c 'env | grep DEMO'",
            "docker container exec --env DEMO=fake-value sample bash -lc 'printenv | jq .'",
        ))
        for dump in dumps:
            for pipe in ("", " | grep DEMO", " | jq ."):
                with self.subTest(command=dump + pipe):
                    code, decision, stderr = run_hook(
                        "block-sensitive-file-reads.py", command_payload(dump + pipe),
                        env={"DEMO_TOKEN": "fake-value"},
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assertEqual(stderr, "")
                    self.assertNotIn("fake-value", str(decision))
                    self.assert_blocked(decision, "docker port")
                    for hint in ("docker ps --format", "docker inspect --format", "{{.State.Health.Status}}"):
                        self.assertIn(hint, str(decision))

        self.assert_sensitive_guard(
            blocked=(),
            allowed=(
                "docker inspect -f '{{.State.Status}}' sample",
                "docker container inspect sample --format='{{.State.Health.Status}}'",
                "podman inspect -f '{{.Image}}' sample",
                "podman --root /tmp/x inspect -f '{{.State.Status}}' sample",
                "docker image inspect -f '{{json .Config.Labels}}' sample",
                "podman image inspect --format '{{.Labels}}' sample",
                "timeout 10 docker ps",
                "docker inspect -f'{{.Config.Image}}' sample",
                "docker inspect --format '{{json .Config.Labels}}' sample",
                "docker inspect -f '{{index .Config.Labels \"app.name\"}}' sample",
                "docker inspect -f '{{json .NetworkSettings.Ports}}' sample | jq .",
                "docker inspect --type network sample",
                "docker inspect sample --type=volume",
                "docker port sample",
                "docker ps --format '{{.Ports}}'",
                "ssh host 'docker inspect -f {{.Image}} sample'",
                "docker exec sample sh -c 'echo env'",
                "docker exec sample env MODE=test make check",
                "echo 'docker inspect sample'",
            ),
        )

    def test_sensitive_read_guard_blocks_printing_a_token_variable(self) -> None:
        self.assert_sensitive_guard(
            blocked=(
                "echo $DEMO_SERVICE_TOKEN",
                'printf "%s\\n" "${DEMO_SERVICE_TOKEN:-none}"',
                'echo "${DEMO_SERVICE_TOKEN:0:4}"',
                "printenv DEMO_SERVICE_TOKEN",
                "declare -p DEMO_SERVICE_TOKEN",
                "declare -px DEMO_SERVICE_TOKEN",
                "/bin/echo $DEMO_SERVICE_TOKEN",
                'cat <<< "$DEMO_SERVICE_TOKEN"',
                'echo "$(printenv DEMO_SERVICE_TOKEN)"',
                'echo "$DEMO_SERVICE_TOKEN" | cut -c1-4',
                "tmux show-environment -g DEMO_SERVICE_TOKEN",
            ),
            allowed=(
                'echo "${DEMO_SERVICE_TOKEN:+set}" "${#DEMO_SERVICE_TOKEN}"',
                '[ -n "$DEMO_SERVICE_TOKEN" ] && echo present',
                """printf 'header = "authorization: Bearer %s"' "$DEMO_SERVICE_TOKEN" | curl -K - http://127.0.0.1""",
                'printf "%s" "$DEMO_SERVICE_TOKEN" > /tmp/token',
                'printf "%s" "$DEMO_SERVICE_TOKEN" 2>&1 | curl -K -',
                'printf "%s" "$DEMO_SERVICE_TOKEN" |\n docker login --password-stdin',
                "echo \"$DEMO_SERVICE_TOKEN\" | tr -d '\\n' | docker login --password-stdin",
                "T=$(printenv DEMO_SERVICE_TOKEN)",
                '[ -z "$(printenv DEMO_SERVICE_TOKEN)" ]',
                'curl -H "Authorization: Bearer $(printenv DEMO_SERVICE_TOKEN)" http://127.0.0.1',
                'AUTH=$(printf "user:%s" "$DEMO_SERVICE_TOKEN" | base64)',
                "printenv PATH",
                "tmux show-environment -g PATH",
                "echo $DEMO_SERVICE_NAME",
            ),
        )

    def test_sensitive_read_guard_allows_writing_a_sensitive_path(self) -> None:
        self.assert_sensitive_guard(
            blocked=("cat < sample.env", "cat <sample.env", "cat sample.env >copy.txt"),
            allowed=(
                "cat > sample.env <<'EOF'\nMODE=test\nEOF",
                "cat >sample.env <<'EOF'\nMODE=test\nEOF",
                "cat >>sample.env <<'EOF'\nMODE=test\nEOF",
                "cat >|sample.env <<'EOF'\nMODE=test\nEOF",
                "cat a.txt 1>sample.env",
                "sed 's/a/b/' template >sample.env",
                "sed -i 's/a/b/' sample.env",
            ),
        )

    def test_sensitive_read_guard_allows_public_ssh_files(self) -> None:
        self.assert_sensitive_guard(
            blocked=(
                "cat ~/.ssh/id_ed25519",
                "head ~/.ssh/config.d/work",
                "cat ~/.ssh/config ~/.ssh/id_ed25519",
            ),
            allowed=(
                "cat ~/.ssh/config",
                "tail ~/.ssh/known_hosts",
                "cat ~/.ssh/id_ed25519.pub",
            ),
        )

    def test_sensitive_read_guard_default_patterns_and_nested_shell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("sample.env", "sample.enc.txt", ".ssh/id_ed25519"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("VALUE=fake\n", encoding="utf-8")
                command = f"bash -c {shlex.quote('cat ' + shlex.quote(str(path)))}"
                with self.subTest(name=name):
                    code, decision, stderr = run_hook(
                        "block-sensitive-file-reads.py", command_payload(command),
                        cwd=root, env={"HOME": str(root)},
                        unset_env=("AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS",),
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assert_blocked(decision, "secret-structure")

    def test_sensitive_read_guard_resolves_shell_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            protected = root / ".ssh"
            protected.mkdir()
            (protected / "id_ed25519").write_text("Key=fake-value\n", encoding="utf-8")
            (root / "alias").symlink_to(protected / "id_ed25519")
            for command in ('cat "$HOME/.ssh/id_ed25519"',
                            f"cd {shlex.quote(str(protected))} && cat id_ed25519",
                            f"cd -- {shlex.quote(str(protected))} && cat id_ed25519",
                            f"cd -P {shlex.quote(str(protected))} && cat id_ed25519",
                            f"cat {shlex.quote(str(root / 'alias'))}"):
                with self.subTest(command=command):
                    code, decision, stderr = run_hook(
                        "block-sensitive-file-reads.py", command_payload(command), cwd=root,
                        env={"HOME": str(root)}, unset_env=("AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS",),
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assert_blocked(decision, str(Path(__file__).resolve().parents[2] / "core/hooks/shared/secret-structure"))

    def test_secret_structure_omits_multiline_quoted_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "synthetic.env"
            fixture.write_text(
                'TOKEN="first\nSYNTHETIC_VALUE_FRAGMENT=remaining-value\nListenPort fake-directive-value\nlast"\n'
                "MODE='first\nSYNTHETIC_SINGLE_FRAGMENT=remaining-value\nlast'\n"
                'PrivateKey "first\nSYNTHETIC_DIRECTIVE_FRAGMENT=remaining-value\nlast"\n'
                'DATA="\nU1lOVEhFVElDX1ZBTFVF==\n"\n'
                'BLOCK: |\n  SYNTHETIC_BLOCK_FRAGMENT=remaining-value\nEND=done\n'
                '"json-key": "first\nSYNTHETIC_JSON_FRAGMENT=remaining-value\nlast"\n'
                'CONTINUED=first\\\nSYNTHETIC_CONTINUATION_FRAGMENT=remaining-value\n'
                '<auth-user-pass>\nSYNTHETIC_INLINE_FRAGMENT=remaining-value\n</auth-user-pass>\n', encoding="utf-8")
            helper = Path(__file__).resolve().parents[2] / "core/hooks/shared/secret-structure"
            result = subprocess.run([str(helper), str(fixture)], text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("structure suppressed: uncertain construct", result.stdout)
            self.assertNotIn("TOKEN", result.stdout)
            for fragment in ("ListenPort", "SYNTHETIC_VALUE_FRAGMENT", "SYNTHETIC_SINGLE_FRAGMENT", "SYNTHETIC_DIRECTIVE_FRAGMENT", "SYNTHETIC_BLOCK_FRAGMENT", "SYNTHETIC_JSON_FRAGMENT", "SYNTHETIC_CONTINUATION_FRAGMENT", "SYNTHETIC_INLINE_FRAGMENT", "U1lOVEhFVElDX1ZBTFVF"):
                self.assertNotIn(fragment, result.stdout + result.stderr)

    def test_sensitive_read_guard_matches_dash_prefixed_file_after_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "-secret.env").write_text("TOKEN=fake-value\n", encoding="utf-8")
            for env in ({}, {"AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS": str(root / "*.env")}):
                with self.subTest(configured=bool(env)):
                    code, decision, stderr = run_hook(
                        "block-sensitive-file-reads.py", command_payload("cat -- -secret.env"),
                        cwd=root, env=env,
                        unset_env=() if env else ("AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS",),
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assert_blocked(decision, "secret-structure")

    def test_secret_structure_omits_heredoc_value_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "synthetic.env"
            fixture.write_text("TOKEN=$(cat <<'EOF'\nSYNTHETIC_FRAGMENT=hidden\nEOF\n)\nAFTER=ok\n", encoding="utf-8")
            helper = Path(__file__).resolve().parents[2] / "core/hooks/shared/secret-structure"
            result = subprocess.run([str(helper), str(fixture)], text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("structure suppressed: uncertain construct", result.stdout)
            self.assertNotIn("TOKEN", result.stdout)
            self.assertNotIn("AFTER", result.stdout)
            self.assertNotIn("SYNTHETIC_FRAGMENT", result.stdout + result.stderr)

    def test_secret_structure_fails_closed_on_uncertain_constructs(self) -> None:
        cases = {
            "quoted delimiter": "TOKEN=$(cat <<'EOF'\nSYNTHETIC_FRAGMENT=hidden\nEOF\n)\nAFTER=ok\n",
            "unquoted delimiter": "TOKEN=$(cat <<EOF\nSYNTHETIC_FRAGMENT=hidden\nEOF\n)\nAFTER=ok\n",
            "tab-stripping delimiter": "TOKEN=$(cat <<-EOF\n\tSYNTHETIC_FRAGMENT=hidden\n\tEOF\n)\nAFTER=ok\n",
            "nested substitution": "TOKEN=$(echo $(cat <<EOF\nSYNTHETIC_FRAGMENT=hidden\nEOF\n))\nAFTER=ok\n",
            "heredoc in function": "read_value() {\ncat <<EOF\nSYNTHETIC_FRAGMENT=hidden\nEOF\n}\nAFTER=ok\n",
            "here-string": "TOKEN=$(cat <<< value)\nAFTER=ok\n",
            "multiline substitution": "TOKEN=$(echo\nSYNTHETIC_FRAGMENT=hidden\n)\nAFTER=ok\n",
            "backtick substitution": "TOKEN=`echo\nSYNTHETIC_FRAGMENT=hidden\n`\nAFTER=ok\n",
            "process substitution": "TOKEN=<(echo\nSYNTHETIC_FRAGMENT=hidden\n)\nAFTER=ok\n",
            "shell array": "TOKEN=(\nSYNTHETIC_FRAGMENT=hidden\n)\nAFTER=ok\n",
            "unknown opener": "unknown construct\nSYNTHETIC_FRAGMENT=hidden\nAFTER=ok\n",
            "yaml block": "TOKEN: |\n  SYNTHETIC_FRAGMENT=hidden\nAFTER=ok\n",
            "yaml plain continuation": "TOKEN: first\n  SYNTHETIC_FRAGMENT=hidden\nAFTER=ok\n",
            "yaml tagged block": "TOKEN: !!str |\n  SYNTHETIC_FRAGMENT=hidden\nAFTER=ok\n",
            "toml multiline": 'TOKEN = """first\nSYNTHETIC_FRAGMENT=hidden\nlast"""\nAFTER=ok\n',
            "toml literal multiline": "TOKEN = '''first\nSYNTHETIC_FRAGMENT=hidden\nlast'''\nAFTER=ok\n",
            "json multiline": '{\n"TOKEN": "value",\n"SYNTHETIC_FRAGMENT": "hidden"\n}\n',
            "escaped quote": 'TOKEN="one\\"two"\nAFTER=ok\n',
            "inline block": '<auth-user-pass>\nSYNTHETIC_FRAGMENT=hidden\n</auth-user-pass>\nAFTER=ok\n',
            "unterminated quote": 'TOKEN="first\nSYNTHETIC_FRAGMENT=hidden\n',
            "continuation": "TOKEN=first\\\nSYNTHETIC_FRAGMENT=hidden\nAFTER=ok\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "synthetic.env"
            helper = Path(__file__).resolve().parents[2] / "core/hooks/shared/secret-structure"
            for name, contents in cases.items():
                with self.subTest(name=name):
                    fixture.write_text(contents, encoding="utf-8")
                    result = subprocess.run([str(helper), str(fixture)], text=True, capture_output=True, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [f"lines: {len(contents.splitlines())}", "structure suppressed: uncertain construct"])
                    self.assertNotIn("SYNTHETIC_FRAGMENT", result.stdout + result.stderr)

    def test_block_hooks_descend_into_nested_shell_wrappers(self) -> None:
        cases = (
            (
                "block-direct-git-commit.py",
                "bash -c 'git commit -m test'",
                "semantic-commit",
            ),
            (
                "block-direct-git-commit.py",
                "eval 'git commit -m test'",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "sh -c 'git worktree add ../repo-topic'",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "bash -lc 'gh pr create --draft'",
                "forge-cli",
            ),
            (
                "block-direct-git-commit.py",
                "cat <(git commit -m test)",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "cat <(git worktree add ../repo-topic)",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "diff <(gh pr create --draft) /dev/null",
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook, command=command):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload("bash -c 'python -m pytest'", workdir=str(repo)),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")


    def test_block_hooks_parse_combined_wrapper_options(self) -> None:
        cases = (
            (
                "block-direct-git-commit.py",
                "/usr/bin/time -af %e git commit -m test",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "/usr/bin/time -pvo /dev/null git worktree remove ../victim",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "exec -ca renamed gh pr create --draft",
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook, command=command):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload("exec -aname python -m pytest", workdir=str(repo)),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")


    def test_block_hooks_ignore_inert_heredoc_prose(self) -> None:
        # A quoted-delimiter here-doc body is data with no expansion at all;
        # prose that merely mentions command-like words must not trip the
        # command classifiers (it blocked commit-message heredocs in practice).
        inert_prose = (
            "cat > /tmp/notes.txt <<'EOF'\n"
            "- a bare `env python3` resolved to the Apple CLT interpreter; the\n"
            "  dispatcher then reported capability-failure-closed and denied\n"
            "  all mutations, e.g. git commit -m test never ran.\n"
            "EOF\n"
            "echo done"
        )
        code, decision, stderr = run_hook(
            "block-direct-git-commit.py", command_payload(inert_prose)
        )
        self.assertEqual(code, 0, stderr)
        self.assert_allowed(decision)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload(inert_prose, workdir=str(repo)),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_allowed(decision)

        # An unquoted delimiter expands only its substitutions; fed to a data
        # consumer, the rest of the body is data as well (issue #206).
        code, decision, stderr = run_hook(
            "block-direct-git-commit.py",
            command_payload("cat <<EOF\ngit commit -m test $HOME\nEOF"),
        )
        self.assertEqual(code, 0, stderr)
        self.assert_allowed(decision)

        # The conservative bias is preserved where real ambiguity exists: a
        # shell-executor body is script text, a substitution in an expanding
        # body runs, and a body for an unknown command or one whose output
        # feeds a pipe stays visible to the guards.
        for visible in (
            "bash <<'EOF'\ngit commit -m test\nEOF",
            "cat <<EOF\n$(git commit -m test)\nEOF",
            "runner <<EOF\ngit commit -m test\nEOF",
            "cat <<EOF | bash\ngit commit -m test\nEOF",
        ):
            with self.subTest(command=visible):
                code, decision, stderr = run_hook(
                    "block-direct-git-commit.py", command_payload(visible)
                )
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, "semantic-commit")


    def test_block_hooks_fail_closed_on_opaque_wrapper_candidates(self) -> None:
        cases = (
            (
                "block-direct-git-commit.py",
                "/usr/bin/time --future-option git commit -m test",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "exec --future-option git worktree remove ../victim",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "agent-run exec --future-option gh pr create --draft",
                "forge-cli",
            ),
            (
                "block-direct-git-commit.py",
                "/usr/bin/time --future-option env -S 'git commit -m test'",
                "semantic-commit",
            ),
            (
                "block-direct-pr-create.py",
                "agent-run exec --future-option bash -c 'gh pr create --draft'",
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook, command=command):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        opaque_nested = "git commit -m test"
        for _ in range(6):
            opaque_nested = f"bash -c {shlex.quote(opaque_nested)}"
        code, decision, stderr = run_hook(
            "block-direct-git-commit.py",
            command_payload(f"/usr/bin/time --future-option {opaque_nested}"),
        )
        self.assertEqual(code, 0, stderr)
        self.assert_blocked(decision, "rule=opaque-executable")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload("command --future-option python -m pytest", workdir=str(repo)),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")


    def test_block_hooks_parse_gnu_time_values_and_unique_abbreviations(self) -> None:
        cases = (
            (
                "block-direct-git-commit.py",
                "/usr/bin/time -fV git commit -m test",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "/usr/bin/time -pvoV git worktree remove ../victim",
                "git-cli worktree",
            ),
            (
                "block-direct-git-commit.py",
                "/usr/bin/time --fo=V env -S 'git commit -m test'",
                "semantic-commit",
            ),
            (
                "block-direct-pr-create.py",
                "/usr/bin/time --fo=V bash -c 'gh pr create --draft'",
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook, command=command):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload(
                    "/usr/bin/time --fo=V agent-run exec --cwd . -- "
                    "command -- python -m pytest",
                    workdir=str(repo),
                ),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")


    def test_block_hooks_parse_gnu_env_lone_dash_and_attached_values(self) -> None:
        cases = (
            (
                "block-direct-git-commit.py",
                "env - git commit -m test",
                "semantic-commit",
            ),
            (
                "block-direct-git-commit.py",
                "env -uSOMETHING git commit -m test",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "env -iuSOMETHING git worktree remove ../victim",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "env - gh pr create --draft",
                "forge-cli",
            ),
            (
                "block-direct-git-commit.py",
                "env --block-signal=PIPE git commit -m test",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "env --default-signal git worktree remove ../victim",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "env --ignore-signal=PIPE gh pr create --draft",
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook, command=command):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            for command in (
                "env -uSOMETHING python -m pytest",
                "env --debug python -m pytest",
            ):
                with self.subTest(command=command):
                    code, decision, stderr = run_hook(
                        "block-direct-python.py",
                        command_payload(command, workdir=str(repo)),
                        cwd=repo,
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assert_blocked(decision, "uv run --locked python")


    def test_block_hooks_fail_closed_at_nested_shell_depth_limit(self) -> None:
        def nested(command: str) -> str:
            for _ in range(6):
                command = f"bash -c {shlex.quote(command)}"
            return command

        cases = (
            (
                "block-direct-git-commit.py",
                nested("git commit -m test"),
                "rule=opaque-executable",
            ),
            (
                "block-direct-git-worktree.py",
                nested("git worktree remove ../victim"),
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                nested("gh pr create --draft"),
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        read_only = "git status --short"
        for _ in range(5):
            read_only = f"bash -c {shlex.quote(read_only)}"
        code, decision, stderr = run_hook(
            "block-direct-git-commit.py", command_payload(read_only)
        )
        self.assertEqual(code, 0, stderr)
        self.assert_allowed(decision)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload(nested("python -m pytest"), workdir=str(repo)),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")


    def test_block_hooks_fail_closed_at_env_split_depth_limit(self) -> None:
        def nested(command: str) -> str:
            split_value = command
            for _ in range(5):
                split_value = f"-S {shlex.quote(split_value)}"
            return f"env -S {shlex.quote(split_value)}"

        cases = (
            (
                "block-direct-git-commit.py",
                nested("git commit -m test"),
                "rule=opaque-executable",
            ),
            (
                "block-direct-git-worktree.py",
                nested("git worktree remove ../victim"),
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                nested("gh pr create --draft"),
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload(nested("python -m pytest"), workdir=str(repo)),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")


    def test_block_hooks_fail_closed_on_env_split_variable_expansion(self) -> None:
        cases = (
            (
                "block-direct-git-commit.py",
                "CMD=git env -S '${CMD} commit -m test'",
                "rule=opaque-executable",
            ),
            (
                "block-direct-git-commit.py",
                "CMD=git env -S '\"${CMD}\" commit -m test'",
                "rule=opaque-executable",
            ),
            (
                "block-direct-git-commit.py",
                "export CMD=git; env -S \"'${CMD}' commit -m test\"",
                "rule=opaque-executable",
            ),
            (
                "block-direct-git-commit.py",
                "env -S \"'`printf git`' commit -m test\"",
                "rule=opaque-executable",
            ),
            (
                "block-direct-git-worktree.py",
                "CMD=git env -S '${CMD} worktree remove ../victim'",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "CMD=gh env -S '${CMD} pr create --draft'",
                "forge-cli",
            ),
            (
                "block-direct-git-worktree.py",
                "export CMD=git; env -S \"'${CMD}' worktree remove ../victim\"",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "export CMD=gh; env -S \"'${CMD}' pr create --draft\"",
                "forge-cli",
            ),
            (
                "block-direct-git-worktree.py",
                "env -S \"'`printf git`' worktree remove ../victim\"",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "env -S \"'`printf gh`' pr create --draft\"",
                "forge-cli",
            ),
            (
                "block-direct-git-commit.py",
                "env -S '# ignored' git commit -m test",
                "rule=opaque-executable",
            ),
            (
                "block-direct-git-worktree.py",
                "env -S '# ignored' git worktree remove ../victim",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "env -S '# ignored' gh pr create --draft",
                "forge-cli",
            ),
            (
                "block-direct-git-commit.py",
                "env -S 'git\\_commit -m test'",
                "rule=opaque-executable",
            ),
            (
                "block-direct-git-worktree.py",
                "env -S 'git\\_worktree remove ../victim'",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "env -S 'gh\\_pr create --draft'",
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload(
                    "CMD=python env -S '${CMD} -m pytest'", workdir=str(repo)
                ),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")

            for command in (
                "export CMD=python; env -S \"'${CMD}' -m pytest\"",
                "env -S \"'`printf python`' -m pytest\"",
                "env -S '# ignored' python -m pytest",
            ):
                with self.subTest(command=command):
                    code, decision, stderr = run_hook(
                        "block-direct-python.py",
                        command_payload(command, workdir=str(repo)),
                        cwd=repo,
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assert_blocked(decision, "uv run --locked python")

            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload("env -S 'python\\_-m pytest'", workdir=str(repo)),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")


    def test_block_hooks_allow_legitimate_nested_shell_commands(self) -> None:
        cases = (
            ("block-direct-git-commit.py", "bash -c 'git status'"),
            ("block-direct-git-worktree.py", "bash -c 'git worktree list'"),
            ("block-direct-pr-create.py", "sh -c 'forge-cli pr view 123'"),
            ("block-direct-git-commit.py", "/usr/bin/time --future-option printf ok"),
            ("block-direct-git-worktree.py", "exec --future-option printf ok"),
            ("block-direct-pr-create.py", "agent-run exec --future-option printf ok"),
            ("block-direct-git-commit.py", "env if git commit -m test"),
            ("block-direct-git-worktree.py", "env then git worktree remove ../victim"),
            ("block-direct-pr-create.py", "env do gh pr create --draft"),
            ("block-direct-git-commit.py", "env -S 'printf foo#bar'"),
            ("block-direct-git-worktree.py", "env -S 'printf foo#bar'"),
            ("block-direct-pr-create.py", "env -S 'printf foo#bar'"),
            ("block-direct-git-commit.py", "env -S 'printf foo\u00a0#bar'"),
            ("block-direct-git-worktree.py", "env -S 'printf foo\u00a0#bar'"),
            ("block-direct-pr-create.py", "env -S 'printf foo\u00a0#bar'"),
        )
        for hook, command in cases:
            with self.subTest(hook=hook, command=command):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_allowed(decision)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload(
                    "bash -c 'uv run --locked python -m pytest'",
                    workdir=str(repo),
                ),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_allowed(decision)


    def test_block_hooks_handle_env_wrappers_and_shell_terminators(self) -> None:
        cases = (
            (
                "block-direct-git-commit.py",
                "env -S 'git commit -m test'",
                "semantic-commit",
            ),
            (
                "block-direct-pr-create.py",
                "env -S 'gh pr create --draft'",
                "forge-cli",
            ),
            (
                "block-direct-git-worktree.py",
                "env -C /tmp git worktree add ../repo-topic",
                "git-cli worktree",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook, command=command):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "uv.lock").write_text("# fixture\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload("env -S 'python -m pytest'", workdir=str(repo)),
                cwd=repo,
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "uv run --locked python")

        allowed_shell_terminator_cases = (
            ("block-direct-git-commit.py", "bash -- -c 'git commit -m test'"),
            ("block-direct-pr-create.py", "sh -- -c 'gh pr create --draft'"),
            ("block-direct-git-commit.py", "bash --command 'git commit -m test'"),
        )
        for hook, command in allowed_shell_terminator_cases:
            with self.subTest(hook=hook, command=command):
                code, decision, stderr = run_hook(
                    hook,
                    command_payload(command),
                )
                self.assertEqual(code, 0, stderr)
                self.assert_allowed(decision)


    def test_block_hooks_are_not_bypassed_by_multiline_commands(self) -> None:
        # Regression: an unquoted newline must act as a command separator in the
        # block guards. Otherwise a blocked command placed after a preamble line
        # (commonly `cd <dir>`) is glued onto that line's command, so the guard
        # inspects the preamble's command position and never sees the blocked
        # one. Same root cause fixed in simple_commands() for the finish-line
        # matcher; here it is a guard bypass, not just a missed validation.
        cases = (
            (
                "block-direct-git-commit.py",
                "cd repo\ngit commit -m test",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "cd repo\ngit worktree add ../repo-topic",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "cd repo\ngh pr create --draft",
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

        # block-direct-python: a python invocation on a second physical line, in
        # a workspace with a project virtualenv, must still be blocked.
        with tempfile.TemporaryDirectory() as tmp:
            venv = Path(tmp) / ".venv"
            venv.mkdir()
            (venv / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
            code, decision, stderr = run_hook(
                "block-direct-python.py",
                command_payload("echo setup\npython manage.py migrate"),
                cwd=Path(tmp),
            )
            self.assertEqual(code, 0, stderr)
            self.assert_blocked(decision, "local virtualenv")


    def test_block_hooks_are_not_bypassed_by_line_continuations(self) -> None:
        # Regression: a backslash-newline line continuation between an executable
        # and its subcommand must not bypass the guards. A real shell removes the
        # `\<newline>` entirely and runs e.g. `git commit`, but a normalizer that
        # preserves the pair leaves a stray newline token between `git` and
        # `commit`, so the subcommand walker returns that token instead of the
        # real subcommand and the guard allows the command (agent-runtime-kit#351).
        cases = (
            (
                "block-direct-git-commit.py",
                "git \\\n commit -m test",
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                "git \\\n worktree add ../repo-topic",
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                "gh \\\n pr create --draft",
                "forge-cli",
            ),
            # Bash also removes a backslash-LF continuation INSIDE double quotes,
            # so a quoted subcommand split this way still runs the forbidden
            # command and must be blocked (agent-runtime-kit#351 review).
            (
                "block-direct-git-commit.py",
                'git "com\\\nmit" -m test',
                "semantic-commit",
            ),
            (
                "block-direct-git-worktree.py",
                'git "work\\\ntree" add ../repo-topic',
                "git-cli worktree",
            ),
            (
                "block-direct-pr-create.py",
                'gh pr "cre\\\nate" --draft',
                "forge-cli",
            ),
        )
        for hook, command, fragment in cases:
            with self.subTest(hook=hook):
                code, decision, stderr = run_hook(hook, command_payload(command))
                self.assertEqual(code, 0, stderr)
                self.assert_blocked(decision, fragment)

    def test_tmux_cleanup(self) -> None:
        fixture = Path(__file__).parent / "fixtures/tmux-cleanup.json"
        cases = json.loads(fixture.read_text(encoding="utf-8"))
        for product in ("codex", "claude"):
            for verdict in ("block", "allow"):
                for command in cases[verdict]:
                    with self.subTest(product=product, command=command):
                        code, decision, stderr = run_hook(
                            "block-unsafe-tmux-cleanup.py",
                            command_payload(command),
                            env={"AGENT_RUNTIME_PRODUCT": product},
                        )
                        self.assertEqual(code, 0, stderr)
                        if verdict == "block":
                            self.assertEqual(decision, {"decision": "block", "reason": cases["reason"]})
                        else:
                            self.assert_allowed(decision)

    def test_privileged_container_guard_refuses_run_and_create(self) -> None:
        for command in (
            # The two forms that changed a shared host.
            "docker run -d --name ci --privileged --cgroupns=private "
            "--tmpfs /run --tmpfs /tmp ci-systemd",
            "docker create --privileged ci-systemd",
            "docker container run -itv /a:/b --privileged=true ci-systemd",
            "docker --context lab run --rm --privileged ci-systemd",
            "sudo docker run --privileged ci-systemd",
            "timeout 60 docker run --privileged ci-systemd",
            "docker build -t x . && docker run --privileged x",
            "bash -c 'docker run --privileged ci-systemd'",
            "ssh -o BatchMode=yes host.test 'cd /srv && docker run --privileged x'",
            "ssh host.test docker run --privileged x",
            "remote-cli exec host.test -- docker run --privileged x",
            "ssh -p 22 host.test -l me docker run --privileged x",
            "ssh -P tag host.test 'docker run --privileged x'",
            # An expansion can be ssh options or the host.
            "ssh $SSH_OPTS host.test 'docker run --privileged x'",
            "ssh \"${SSH_OPTS[@]}\" host.test 'docker run --privileged x'",
            "ssh $(cat opts) -p 22 host.test docker run --privileged x",
            "ssh $HOST docker run --privileged x",
            "ssh $SSH_OPTS $HOST 'cd /srv && docker run --privileged x'",
            "timeout 60 ssh $SSH_OPTS host.test 'docker run --privileged x'",
            # A shell string or ssh behind a launcher.
            "timeout 60 ssh host.test 'docker run --privileged x'",
            "timeout 60 bash -c 'docker run --privileged x'",
            "sudo timeout 60 bash -c 'docker run --privileged x'",
            "systemd-run --user --scope bash -c 'docker run --privileged x'",
            "remote-cli exec host.test -- bash -lc 'docker run --privileged x'",
            "remote-cli exec host.test -- eval 'docker run --privileged x'",
            "setsid stdbuf -oL docker run --privileged x",
            "flock /tmp/l -c 'docker run --privileged x'",
            "sg docker -c 'docker run --privileged x'",
            "sg docker 'docker run --privileged x'",
            "sudo su -c 'docker run --privileged x' me",
            "su --command 'docker run --privileged x' me",
            "su --session-command 'docker run --privileged x' me",
            "su --session-command='docker run --privileged x' me",
            "flock /tmp/l --command='docker run --privileged x'",
            # An expansion or a redirection is not the image.
            "docker run $EXTRA --privileged x",
            'docker run "${ARGS[@]}" --privileged x',
            "docker run $(cat flags) --privileged x",
            "docker run -d >log --privileged x",
            "docker run -d >log 2>&1 --privileged x",
            "docker run -d &>log --privileged x",
            ">log docker run --privileged x",
            "docker run -e 'A=>' --privileged x",
        ):
            with self.subTest(command=command):
                code, decision, stderr = run_hook(
                    "block-privileged-containers.py", command_payload(command)
                )
                self.assertEqual(code, 0, stderr)
                for alternative in (
                    "fake `systemctl` result",
                    "systemd-analyze verify",
                    "systemd-run --user",
                    "unprivileged LXD container",
                ):
                    self.assert_blocked(decision, alternative)

    def test_privileged_container_guard_allows_other_docker_calls(self) -> None:
        for command in (
            "docker run --rm -it -v /a:/b ubuntu:26.04 bash",
            "docker run --privileged=false ubuntu:26.04",
            "docker ps -a",
            "docker inspect --format '{{.HostConfig.Privileged}}' ci",
            # After the image the option belongs to the container's program.
            "docker run --rm ubuntu:26.04 tool --privileged",
            "docker run --name --privileged ubuntu:26.04",
            'docker run --rm "$IMAGE" tool --privileged',
            "docker run --rm $REGISTRY/tool --privileged",
            "ssh host.test docker ps",
            "ssh -p 22 host.test grep -rn 'docker run --privileged' /srv",
            "timeout 60 grep -rn 'docker run --privileged' /srv",
            "git grep -n -e 'docker run --privileged'",
            "cat > notes.md <<'EOF'\ndocker run --privileged ci-systemd\nEOF",
        ):
            with self.subTest(command=command):
                code, decision, stderr = run_hook(
                    "block-privileged-containers.py", command_payload(command)
                )
                self.assertEqual(code, 0, stderr)
                self.assert_allowed(decision)

