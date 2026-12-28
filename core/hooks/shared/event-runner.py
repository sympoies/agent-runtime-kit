#!/usr/bin/env python3
"""Run one event's requested Python entry points over a framed pipe.

Sync installs checked-hash bytecode beside the sources. It decides what gets
blocked, so it is loaded only when it matches the current source and the digest
sync recorded; otherwise the source is compiled. Nothing is written.
"""

import hashlib
import importlib.util
import io
import json
import marshal
import os
from pathlib import Path
import re
import stat
import sys
from contextlib import redirect_stdout
from types import CodeType, ModuleType


MARKER = ".agent-runtime-kit-owner.json"
CHECKED_HASH = (3).to_bytes(4, "little")
MAX_PAYLOAD = 1024 * 1024
MAX_OUTPUT = 512 * 1024
REQUEST = re.compile(rb"([0-9]{1,6}) ([a-z][a-z0-9_-]*\.py)\n")


class CappedOutput(io.RawIOBase):
    def __init__(self, limit):
        self.data = bytearray()
        self.limit = limit + 1

    def writable(self):
        return True

    def write(self, data):
        # Keep one extra byte so the dispatcher can detect overflow.
        self.data.extend(data[:self.limit - len(self.data)])
        return len(data)


def read_private(path):
    """Read a regular file that only this user can access, or raise OSError."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(descriptor, "rb") as handle:
        info = os.fstat(descriptor)
        if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and not info.st_mode & 0o077):
            raise OSError(f"not a private file: {path}")
        return handle.read()


def bytecode_digests(root):
    """Return the bytecode digests sync recorded in the installed hook root."""
    try:
        info = os.stat(root)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return {}
        return dict(json.loads(read_private(root / MARKER))["bytecode"])
    except (OSError, ValueError, LookupError, TypeError, RecursionError):
        return {}


def installed_code(path, source, digests):
    name = f"{path.stem}.runner.{sys.implementation.cache_tag}.pyc"
    # Sync compiles without optimization; -O would have to keep its own.
    if name not in digests or sys.flags.optimize:
        return None
    try:
        data = read_private(path.with_name(name))
        if (hashlib.sha256(data).hexdigest() != digests[name]
                or data[:4] != importlib.util.MAGIC_NUMBER
                or data[4:8] != CHECKED_HASH
                or data[8:16] != importlib.util.source_hash(source)):
            return None
        code = marshal.loads(data[16:])
    except (OSError, ValueError, EOFError, TypeError):
        return None
    return code if isinstance(code, CodeType) else None


def load_code(path, digests):
    source = path.read_bytes()
    return installed_code(path, source, digests) or compile(
        source, str(path), "exec", dont_inherit=True
    )


def load_shared(root, digests):
    """Import hook_common once, never through Python's own bytecode caches."""
    module = sys.modules.get("hook_common")
    if module is None:
        path = root / "hook_common.py"
        spec = importlib.util.spec_from_file_location("hook_common", path)
        module = importlib.util.module_from_spec(spec)
        code = load_code(path, digests)
        sys.modules["hook_common"] = module
        exec(code, module.__dict__)
    return module


def run_as_main(path, digests):
    """Execute an entry point in a fresh __main__ module, as runpy.run_path does."""
    code = load_code(path, digests)
    module = ModuleType("__main__")
    module.__dict__.update(__file__=str(path), __cached__=None, __loader__=None,
                           __package__="", __spec__=None)
    main_module, script = sys.modules["__main__"], sys.argv[0]
    sys.modules["__main__"], sys.argv[0] = module, str(path)
    try:
        exec(code, module.__dict__)
    finally:
        sys.modules["__main__"], sys.argv[0] = main_module, script


def run_handler(path, payload, limit, digests):
    reset_handler_state = load_shared(path.parent, digests).reset_handler_state

    captured = CappedOutput(limit)
    original_stdin = sys.stdin
    with (
        io.TextIOWrapper(
            io.BytesIO(payload), encoding=sys.stdin.encoding, errors=sys.stdin.errors
        ) as stdin,
        io.TextIOWrapper(
            captured, encoding=sys.stdout.encoding, errors=sys.stdout.errors, write_through=True
        ) as stdout,
        redirect_stdout(stdout),
    ):
        sys.stdin = stdin
        try:
            run_as_main(path, digests)
            status = 0
        except SystemExit as error:
            code = error.code
            status = (code & 255) if isinstance(code, int) else int(code is not None)
        except (Exception, KeyboardInterrupt):
            status = 1
        finally:
            sys.stdin = original_stdin
            reset_handler_state()
    return status, captured.data


def main():
    if len(sys.argv) != 1:
        return 2
    sys.dont_write_bytecode = True
    source = sys.stdin.buffer
    sink = sys.stdout.buffer
    root = Path(__file__).resolve().parent
    size = source.readline(9)
    if re.fullmatch(rb"[0-9]{1,7}\n", size) is None or int(size) > MAX_PAYLOAD:
        return 2
    payload = source.read(int(size))
    if len(payload) != int(size):
        return 2

    digests = bytecode_digests(root)
    while request := source.readline(128):
        match = REQUEST.fullmatch(request)
        if match is None or int(match[1]) > MAX_OUTPUT:
            return 2
        limit = int(match[1])
        path = root / match[2].decode("ascii")
        status, output = run_handler(path, payload, limit, digests)
        sink.write(f"{status} {len(output)}\n".encode("ascii"))
        sink.write(output)
        sink.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
