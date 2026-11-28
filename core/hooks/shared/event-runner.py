#!/usr/bin/env python3
"""Run one event's requested Python entry points over a framed pipe."""

import io
from pathlib import Path
import re
import runpy
import sys
from contextlib import redirect_stdout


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


def run_handler(path, payload, limit):
    from hook_common import reset_handler_state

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
            runpy.run_path(str(path), run_name="__main__")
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

    while request := source.readline(128):
        match = REQUEST.fullmatch(request)
        if match is None or int(match[1]) > MAX_OUTPUT:
            return 2
        limit = int(match[1])
        path = root / match[2].decode("ascii")
        status, output = run_handler(path, payload, limit)
        sink.write(f"{status} {len(output)}\n".encode("ascii"))
        sink.write(output)
        sink.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
