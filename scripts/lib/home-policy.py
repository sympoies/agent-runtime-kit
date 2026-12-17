#!/usr/bin/env python3
"""Durable home-policy copy and its bounded health probe.

The Claude and Codex home-policy links point at an owner-managed copy under the
product state home instead of the disposable `build/<product>/AGENT_HOME.md`
render output, so cleaning build output cannot orphan an installed link.

  agy      preview, publish, verify or remove a standalone author policy
  publish  atomically refresh the owner-managed copy and its source record
  check    read-only probe of each home link; one JSON envelope on stdout,
           exit 0 only when every link is healthy
"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

POLICY_NAME = "AGENT_HOME.md"
RECORD_NAME = "source.json"
SCHEMA = "agent-runtime-kit.home-policy.v1"
SYNC_SCRIPT = "scripts/sync-runtime-surfaces.sh"
POLICIES_MARKER = b"@KIT_POLICIES_PATH@"


def canon(path):
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def link_target(link):
    raw = os.readlink(link)
    return canon(raw if os.path.isabs(raw) else os.path.join(os.path.dirname(link), raw))


def source_commit(source_root):
    proc = subprocess.run(["git", "-C", source_root, "rev-parse", "HEAD"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    return proc.stdout.decode().strip() or None if proc.returncode == 0 else None


def write_atomic(path, data):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    handle = open(tmp, "xb")
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def materialize(args):
    with open(args.source, "rb") as handle:
        data = handle.read()
    if POLICIES_MARKER not in data:
        sys.exit("home policy is missing the policies path marker")
    path = os.path.join(os.path.realpath(args.source_root), "core", "policies") + os.sep
    if not os.path.isdir(path):
        sys.exit("Installed source lacks core/policies/.")
    write_atomic(args.source, data.replace(POLICIES_MARKER, os.fsencode(path)))


def publish(args, *, template_digest=None):
    with open(args.source, "rb") as handle:
        data = handle.read()
    if not data.strip():
        sys.exit("home policy source is empty: %s" % args.source)
    if os.path.islink(args.store_dir):
        sys.exit("home policy store is a symlink; refusing to write through it: %s" % args.store_dir)
    os.makedirs(args.store_dir, exist_ok=True)
    write_atomic(os.path.join(args.store_dir, POLICY_NAME), data)
    record = {"schema_version": SCHEMA, "product": args.product,
              "source_root": args.source_root, "source_commit": source_commit(args.source_root),
              "sha256": hashlib.sha256(data).hexdigest()}
    if template_digest is not None:
        record["template_sha256"] = template_digest
    write_atomic(os.path.join(args.store_dir, RECORD_NAME),
                 (json.dumps(record, sort_keys=True) + "\n").encode())


def read_state(target):
    """Classify a link target that the owner would accept."""
    if not os.path.exists(target):
        return "dangling"
    try:
        with open(target, "rb") as handle:
            data = handle.read()
    except OSError:
        return "unreadable"
    return "ok" if data.strip() else "empty"


def installed_record(store_dir):
    try:
        with open(os.path.join(store_dir, RECORD_NAME), encoding="utf-8") as handle:
            record = json.load(handle)
        return {"source_commit": record.get("source_commit"), "sha256": record.get("sha256")}
    except (OSError, ValueError, AttributeError):
        return None


def probe(product, link, store_dir, source_root):
    owned = canon(os.path.join(store_dir, POLICY_NAME))
    target = None
    if not os.path.lexists(link):
        state = "absent"
    elif not os.path.islink(link):
        state = "foreign"
    else:
        target = link_target(link)
        if target == owned:
            state = read_state(target)
            if state == "ok":
                expected_path = os.fsencode(os.path.join(os.path.realpath(source_root), "core", "policies") + os.sep)
                with open(target, "rb") as handle:
                    state = "healthy" if b"`" + expected_path + b"`" in handle.read() else "wrong-policy-path"
        elif not os.path.exists(target):
            state = "dangling"
        else:
            state = "foreign"
    sync = "bash %s --apply --product %s" % (os.path.join(source_root, SYNC_SCRIPT), product)
    manual = state == "foreign" or (target is not None and target != owned)
    remediation = ("review the link and move it aside manually, then run: " + sync
                   if manual else sync)
    return {"product": product, "state": state, "healthy": state == "healthy", "link": link,
            "target": target, "expected_target": owned,
            "source": {"root": source_root, "installed": installed_record(store_dir)},
            "remediation": None if state == "healthy" else remediation}


def check(args):
    products = [probe(p, link, store, args.source_root) for p, link, store in args.entry]
    policies = os.path.join(os.path.realpath(args.source_root), "core", "policies")
    policy_ok = os.path.isdir(policies)
    ok = policy_ok and all(item["healthy"] for item in products)
    print(json.dumps({"schema_version": SCHEMA, "ok": ok, "products": products,
                      "policies": {"path": policies, "healthy": policy_ok,
                                   "message": None if policy_ok else "Installed source lacks core/policies/."}}, sort_keys=True))
    return 0 if ok else 1


def validate_agy_content(data, root):
    content = data.decode("utf-8")
    headings = [line for line in content.splitlines() if line.startswith("#")]
    expected = ["# AGENT_HOME.md", "## Authority And Safety", "## Autonomous Work",
                "## Conditional Routing", "## Files, Git, And Delivery"]
    required = ("Do not infer authorization", "Never bypass hooks",
                "expected assertion fails first", "stable-interface tests before merge",
                "`files-hooks-validation.md`", "`session-coordination.md`",
                "Read `git-delivery.md` before Git mutation or delivery.",
                "Delivery requires explicit authority.", "`semantic-commit default-branch`",
                "disable signing or continue if signing fails.")
    if (headings != expected or content.count(f"`{root}/core/policies/`") != 1
            or not all(marker in content for marker in required)
            or any(marker in content for marker in ("@KIT_POLICIES_PATH@", "{%", "{{"))):
        sys.exit("Invalid agy policy structure or guide path.")


def agy_pair(root, store):
    """Accept valid stale pairs for refresh, but never malformed or foreign state."""
    state = store.parent
    policy = store / POLICY_NAME
    receipt = store / RECORD_NAME
    for path in (state, store, policy, receipt):
        if path.is_symlink():
            sys.exit("Refusing symlinked agy state.")
    for path in (policy, receipt):
        if path.exists() and not path.is_file():
            sys.exit("Expected regular agy policy files.")

    record = None
    data = None
    if receipt.exists():
        record = json.loads(receipt.read_text(encoding="utf-8"))
        if (not isinstance(record, dict) or record.get("schema_version") != SCHEMA
                or record.get("product") != "agy" or record.get("source_root") != str(root)
                or "source_commit" not in record
                or not all(isinstance(record.get(key), str) and re.fullmatch("[0-9a-f]{64}", record[key])
                           for key in ("sha256", "template_sha256"))):
            sys.exit("Unrecognized agy policy receipt.")
    if policy.exists():
        data = policy.read_bytes()
        if not record or hashlib.sha256(data).hexdigest() != record.get("sha256"):
            sys.exit("Refusing unowned or altered agy policy.")
        validate_agy_content(data, root)
    return data, record


@contextmanager
def agy_writer(root, store, previous):
    # Serialize kit writers without leaving a lock file. The renderer runs
    # outside the lock, so recheck both destinations before committing.
    fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if agy_pair(root, store) != previous:
            sys.exit("The agy policy changed during the operation. Preview again.")
        yield
    finally:
        os.close(fd)


def restore_entry(saved, target):
    # Never overwrite a competing writer during rollback. Keep the private
    # copy for manual recovery if its original name has been taken.
    try:
        os.link(saved, target, follow_symlinks=False)
    except OSError:
        return
    saved.unlink()


def change_agy_pair(root, store, previous, staged=None):
    """Capture and verify the actual displaced files before releasing either."""
    names = (POLICY_NAME, RECORD_NAME)
    with agy_writer(root, store, previous):
        saved = Path(tempfile.mkdtemp(prefix=".agy-recovery-", dir=store))
        captured = []
        published = []
        try:
            for name, old in zip(names, previous):
                if old is None:
                    continue
                identity = (store / name).lstat()
                os.rename(store / name, saved / name)
                captured.append(name)
                if not os.path.samestat(identity, (saved / name).lstat()):
                    sys.exit("An agy policy entry changed during capture.")
            if agy_pair(root, saved) != previous:
                sys.exit("The captured agy policy changed.")
            if staged is not None:
                for name in names:
                    # Both names must still be free, even on refresh.
                    os.link(staged / name, store / name)
                    published.append(name)
        except BaseException:
            for name in published:
                # A late replacement belongs to its writer. Move it aside
                # before comparing with the inode linked from private staging.
                partial = saved / ("partial-" + name)
                try:
                    os.rename(store / name, partial)
                except FileNotFoundError:
                    continue
                if os.path.samestat(partial.lstat(), (staged / name).lstat()):
                    partial.unlink()
                else:
                    restore_entry(partial, store / name)
            for name in captured:
                restore_entry(saved / name, store / name)
            raise
        else:
            for name in captured:
                (saved / name).unlink()
        finally:
            if any(saved.iterdir()):
                print(f"Conflicting agy files preserved in {saved}", file=sys.stderr)
            else:
                saved.rmdir()


def agy(args):
    """The agy launcher consumes a verified file, without a provider-home link."""
    root = Path(__file__).resolve().parents[2]
    state = args.state_home.absolute()
    store = state / "home-policy"
    previous = agy_pair(root, store)
    data, record = previous
    if args.remove:
        if record is not None:
            change_agy_pair(root, store, previous)
        return 0

    template = (root / POLICY_NAME).read_bytes()
    template_digest = hashlib.sha256(template).hexdigest()
    if not (root / "core/policies").is_dir():
        sys.exit("Installed source lacks core/policies/.")
    if args.check:
        if not record or data is None:
            sys.exit("Missing agy policy or receipt.")
        if (record.get("template_sha256") != template_digest
                or record.get("source_commit") != source_commit(root)):
            sys.exit("Stale agy policy. Apply again from the current source.")
        print(record["sha256"])
        return 0
    if not args.apply:
        print(f"Would install {store / POLICY_NAME} and {store / RECORD_NAME}")
        return 0

    store.mkdir(parents=True, exist_ok=True)
    # Render the exact template snapshot recorded below, outside the checkout.
    with tempfile.TemporaryDirectory(dir=store) as scratch:
        (Path(scratch) / POLICY_NAME).write_bytes(template)
        subprocess.run(["agent-runtime", "render", "--source-root", scratch,
                        "--target", "home-prompt", "--product", "agy"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        source = Path(scratch) / "build/agy" / POLICY_NAME
        install = argparse.Namespace(product="agy", source=source, source_root=str(root),
                                     store_dir=Path(scratch) / "staged")
        materialize(install)
        validate_agy_content(source.read_bytes(), root)
        publish(install, template_digest=template_digest)
        change_agy_pair(root, store, previous, install.store_dir)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    author = sub.add_parser("agy", help="Install the opt-in agy author policy (default preview)")
    author.add_argument("--state-home", type=Path, required=True)
    action = author.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="Preview paths without writing")
    action.add_argument("--apply", action="store_true", help="Render and install the policy")
    action.add_argument("--check", action="store_true", help="Print SHA-256 only if healthy")
    action.add_argument("--remove", action="store_true", help="Remove only owned files")
    mat = sub.add_parser("materialize")
    mat.add_argument("--source", required=True)
    mat.add_argument("--source-root", required=True)
    pub = sub.add_parser("publish")
    pub.add_argument("--product", required=True)
    pub.add_argument("--source", required=True)
    pub.add_argument("--store-dir", required=True)
    pub.add_argument("--source-root", required=True)
    chk = sub.add_parser("check")
    chk.add_argument("--source-root", required=True)
    chk.add_argument("--entry", nargs=3, action="append", required=True,
                     metavar=("PRODUCT", "LINK", "STORE_DIR"))
    args = parser.parse_args()
    if args.command == "agy":
        try:
            return agy(args)
        except subprocess.CalledProcessError:
            sys.exit("Cannot render the agy policy. Check agent-runtime and the template.")
        except (OSError, ValueError):
            sys.exit("Cannot read or write agy policy. Check the source, renderer and owned state.")
    if args.command == "materialize":
        materialize(args)
        return 0
    if args.command == "publish":
        publish(args)
        return 0
    return check(args)


if __name__ == "__main__":
    sys.exit(main())
