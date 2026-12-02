# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
A shell running in a pseudo-terminal, connected to a :class:`emulator.Terminal`.
"""

__all__ = (
    "Session",
    "is_supported",
)

import codecs
import os
import signal
import struct
import sys
import time

from .emulator import Terminal


def is_supported():
    return sys.platform != "win32" and hasattr(os, "posix_spawn") and hasattr(os, "openpty")


def default_shell():
    shell = os.environ.get("SHELL")
    if shell and os.path.exists(shell):
        return shell
    try:
        import pwd
        shell = pwd.getpwuid(os.getuid()).pw_shell
        if shell and os.path.exists(shell):
            return shell
    except (ImportError, KeyError):
        pass
    return "/bin/sh"


def _child_env():
    env = dict(os.environ)
    # Don't leak Blender's Python setup into programs started from the terminal.
    for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONNOUSERSITE", "LINES", "COLUMNS"):
        env.pop(key, None)
    # Markers of a Claude Code session, present when Blender itself was started from one.
    # They would make `claude` inside the terminal behave as a child session.
    for key in (
            "CLAUDECODE", "CLAUDE_PID", "AI_AGENT", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH",
            "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ATTENDED",
            "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
    ):
        env.pop(key, None)
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["TERM_PROGRAM"] = "blender"
    env["BLENDER_TERMINAL"] = "1"
    return env


# Signals that Blender (or Python) may ignore or handle, reset to default in the child.
_RESET_SIGNALS = {
    getattr(signal, name) for name in (
        "SIGPIPE", "SIGINT", "SIGQUIT", "SIGTERM", "SIGHUP", "SIGCHLD", "SIGTSTP",
        "SIGTTIN", "SIGTTOU", "SIGXFSZ", "SIGUSR1", "SIGUSR2", "SIGALRM", "SIGWINCH",
    ) if hasattr(signal, name)
}


class Session:
    """A program (by default the user's shell) running in a PTY."""

    _id_counter = 0

    def __init__(self, cols, rows, *, cwd=None, argv=None):
        Session._id_counter += 1
        self.id = Session._id_counter
        self.term = Terminal(cols, rows, write=self.write)
        self.argv = argv or [default_shell()]
        self.cwd = cwd if (cwd and os.path.isdir(cwd)) else os.path.expanduser("~")

        # View state, owned by the UI.
        self.view_offset = 0  # Lines scrolled back into history.
        self.selection = None  # ((line, col), (line, col)) in global line numbers.
        self.pixel_size = (0, 0)

        self.master_fd = -1
        self.pid = 0
        self.alive = False
        self.exit_status = None
        self._out = b""
        self._decoder = None
        self._sync_started = 0.0
        self._spawn()

    @property
    def title(self):
        return self.term.title or os.path.basename(self.argv[0])

    def _spawn(self):
        master, slave = os.openpty()
        try:
            slave_name = os.ttyname(slave)
            self._set_winsize(master, self.term.cols, self.term.rows)
            # Change directory in a tiny shell wrapper (posix_spawn can't change directory).
            argv = ["/bin/sh", "-c", 'cd -- "$1" 2>/dev/null; shift; exec "$@"', "sh", self.cwd, *self.argv]
            # The child is a new session leader, opening the PTY then makes it the controlling terminal.
            file_actions = [
                (os.POSIX_SPAWN_OPEN, 0, slave_name, os.O_RDWR, 0),
                (os.POSIX_SPAWN_DUP2, 0, 1),
                (os.POSIX_SPAWN_DUP2, 0, 2),
            ]
            self.pid = os.posix_spawn(
                "/bin/sh", argv, _child_env(),
                file_actions=file_actions,
                setsid=True,
                setsigmask=(),
                setsigdef=_RESET_SIGNALS,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        self.master_fd = master
        self.alive = True
        self.exit_status = None
        self._out = b""
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def restart(self):
        self.close()
        self.term.reset()
        self.view_offset = 0
        self.selection = None
        self._spawn()

    @staticmethod
    def _set_winsize(fd, cols, rows, width=0, height=0):
        import fcntl
        import termios
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, width, height))

    def resize(self, cols, rows, width=0, height=0):
        if (cols, rows) == (self.term.cols, self.term.rows):
            return
        self.term.resize(cols, rows)
        if self.alive:
            try:
                # The kernel sends SIGWINCH to the foreground process group.
                self._set_winsize(self.master_fd, cols, rows, width, height)
            except OSError:
                pass

    def write(self, data):
        if not self.alive:
            return
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        self._out += data
        self._flush()

    def _flush(self):
        while self._out:
            try:
                n = os.write(self.master_fd, self._out)
            except BlockingIOError:
                return
            except OSError:
                self._out = b""
                return
            self._out = self._out[n:]

    def poll(self, budget=1 << 18):
        """
        Read pending output, returns True when the screen changed.
        At most ``budget`` bytes are processed to keep the UI responsive.
        """
        if not self.alive:
            if self.pid:
                # Exit status of a program that closed the terminal before exiting.
                self._reap()
                return self.pid == 0
            return False
        if self._out:
            self._flush()
        chunks = []
        total = 0
        dead = False
        while total < budget:
            try:
                data = os.read(self.master_fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                # EIO: all slave ends closed, the program exited.
                dead = True
                break
            if not data:
                dead = True
                break
            chunks.append(data)
            total += len(data)
        changed = False
        if chunks:
            term = self.term
            sb_before = term.scrollback_total
            term.feed(self._decoder.decode(b"".join(chunks)))
            if self.view_offset:
                # Keep the scrolled back view anchored.
                self.view_offset = min(
                    self.view_offset + term.scrollback_total - sb_before,
                    len(term.scrollback),
                )
            changed = True
        if dead:
            self._reap()
            changed = True
        return changed

    def is_synchronized_output_pending(self):
        """True while the program is in the middle of a synchronized update (mode 2026)."""
        if not self.term.sync_output:
            self._sync_started = 0.0
            return False
        now = time.monotonic()
        if not self._sync_started:
            self._sync_started = now
        # Don't trust programs to end the update.
        return (now - self._sync_started) < 0.2

    def _reap(self, block=False):
        if self.master_fd != -1:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = -1
        self.alive = False
        if self.pid:
            try:
                pid, status = os.waitpid(self.pid, 0 if block else os.WNOHANG)
            except ChildProcessError:
                pid, status = self.pid, 0
            if pid:
                self.exit_status = os.waitstatus_to_exitcode(status)
                self.pid = 0

    def close(self):
        """Terminate the program (SIGHUP to its process group, like closing a terminal window)."""
        if self.pid:
            try:
                os.killpg(self.pid, signal.SIGHUP)
            except OSError:
                pass
        if self.master_fd != -1:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = -1
        self.alive = False
        if self.pid:
            # Give the shell a moment to exit, then make sure it's gone.
            deadline = time.monotonic() + 0.2
            while True:
                try:
                    pid, _status = os.waitpid(self.pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if pid:
                    break
                if time.monotonic() > deadline:
                    try:
                        os.killpg(self.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    try:
                        os.waitpid(self.pid, 0)
                    except ChildProcessError:
                        pass
                    break
                time.sleep(0.005)
            self.pid = 0
