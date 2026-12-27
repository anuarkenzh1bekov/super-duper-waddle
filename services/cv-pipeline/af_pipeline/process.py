"""Child processes of stages (ffmpeg, ffprobe, models): their own process group, a minimal environment, and a stage's
cancel and time limit checked while they run.

The kernel kills the child when the worker process dies without a chance to clean up (out of memory, the hard time limit of
Celery): otherwise ffmpeg would go on for hours with nobody waiting for it. That is done by ``setpriv``, a part of the image,
because code between fork and exec (``preexec_fn``) is not safe in a process with threads.

A child gets no secrets: the worker's environment holds passwords and keys, so only a short list of harmless variables
is passed on, and the caller adds what the child needs. The whole group is killed when the child is done, cancelled or
the stage is stopped, so a child of a child does not stay behind.
"""

from __future__ import annotations

import collections
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from typing import IO

from af_common.jsonlog import redact

INHERITED = ("PATH", "HOME", "TMP", "TEMP", "TMPDIR", "LANG", "LC_ALL")
POLL_SECONDS = 0.5
KILL_WAIT_SECONDS = 5.0
TAIL_LINES = 10


_NETWORK = re.compile(r"HTTP error (?:5\d\d|429)|Server returned 5|Connection (?:refused|reset|timed out)|Failed to resolve|"
                      r"Network is unreachable|No route to host|Input/output error", re.IGNORECASE)


class ProcessFailed(Exception):
    """The child exited with an error. The message has the last lines of its stderr, not the command: a command can
    carry signed addresses."""

    def __init__(self, message: str, returncode: int = 1, *, network: bool = False) -> None:
        super().__init__(message)
        self.returncode = returncode  # negative: the number of the signal that killed it
        self.network = network  # it could not read from the storage


def minimal_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    return {k: os.environ[k] for k in INHERITED if k in os.environ} | dict(extra or {})


def run_child(cmd: list[str], *, check: Callable[[], None], on_line: Callable[[str], None] | None = None,
              env: Mapping[str, str] | None = None) -> None:
    """Run ``cmd`` until it ends. ``check`` is called every ``POLL_SECONDS`` and raises to stop the child (cancel, time
    limit). ``on_line`` gets every line of stdout in the calling thread, so its exceptions reach the stage."""
    setpriv = shutil.which("setpriv")
    guard = [setpriv, "--pdeathsig", "KILL"] if setpriv else []  # not on macOS and Windows
    proc = subprocess.Popen(  # a list, no shell; the caller chooses the program
        [*guard, *cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
        env=minimal_env(env), start_new_session=True)  # own process group: the whole group is killed below
    assert proc.stdout is not None and proc.stderr is not None
    out: queue.Queue[str | None] = queue.Queue()
    err_tail: collections.deque[str] = collections.deque(maxlen=TAIL_LINES)
    readers = [
        threading.Thread(target=_pump, args=(proc.stdout, out.put, lambda: out.put(None)), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, err_tail.append), daemon=True),
    ]
    for t in readers:
        t.start()
    try:
        while True:
            check()
            try:
                line = out.get(timeout=POLL_SECONDS)
            except queue.Empty:
                continue
            if line is None:  # stdout is closed: the child is done or about to be
                break
            if on_line is not None:
                on_line(line)
        while proc.poll() is None:
            check()
            time.sleep(POLL_SECONDS / 5)
    finally:
        _kill_group(proc)
        for t in readers:
            t.join(timeout=KILL_WAIT_SECONDS)
    if proc.returncode != 0:
        tail = redact(" | ".join(line.strip() for line in err_tail if line.strip()))  # before the cut: ffmpeg repeats addresses
        if guard and proc.returncode in (126, 127) and tail.startswith("setpriv:"):  # what Popen says without the guard
            raise FileNotFoundError(f"{cmd[0]} cannot be started: {tail[-400:]}")
        raise ProcessFailed(f"{os.path.basename(cmd[0])} exited with code {proc.returncode}: {tail[-400:]}", proc.returncode,
                            network=bool(_NETWORK.search(tail)))


def _pump(stream: IO[str], sink: Callable[[str], object], done: Callable[[], object] | None = None) -> None:
    """Read a pipe to its end, so that the child never blocks on a full pipe. ``done`` tells the caller it is over."""
    try:
        for line in iter(stream.readline, ""):
            sink(line.rstrip("\r\n"))
    finally:
        if done is not None:
            done()


def _kill_group(proc: subprocess.Popen) -> None:
    """Terminate the child's group, wait a little, then kill it. Also when the child has already exited: what it left
    behind is in the same group."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(timeout=KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()
