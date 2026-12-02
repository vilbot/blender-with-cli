# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
A small, dependency free VT100/xterm compatible terminal emulator.

It implements the subset of xterm needed by modern TUI programs (shells, editors,
``claude``, ``htop``, ...): cursor movement, scroll regions, insert/delete,
SGR colors (16/256/true-color), the alternate screen, bracketed paste,
synchronized output, mouse/focus reporting modes and the usual device queries.

The screen is a list of :class:`Line` objects, each holding one character string per cell.
A wide character occupies two cells: the character followed by an empty string.
"""

__all__ = (
    "Terminal",
    "Line",
)

import base64
import collections
import re
import unicodedata

# Attribute flags.
BOLD = 1 << 0
DIM = 1 << 1
ITALIC = 1 << 2
UNDERLINE = 1 << 3
BLINK = 1 << 4
INVERSE = 1 << 5
HIDDEN = 1 << 6
STRIKE = 1 << 7

# An attribute is a tuple: (foreground, background, flags).
# Colors are `None` (default), an `int` (palette index) or an `(r, g, b)` tuple.
DEFAULT_ATTR = (None, None, 0)

_TEXT_RE = re.compile(r"[^\x00-\x1f\x7f-\x9f]+")

_ESC_RE = re.compile(
    r"\x1b(?:"
    r"\[(?P<csi_p>[0-?]*)(?P<csi_i>[ -/]*)(?P<csi_f>[@-~])"
    # An ESC that doesn't start ST aborts the OSC string (like xterm).
    r"|\](?P<osc>[^\x07\x1b]*)(?:\x07|\x1b\\|(?=\x1b[^\\]))"
    r"|[P_^X](?P<str>.*?)\x1b\\"
    r"|(?P<cs>[()*+])(?P<cs_c>.)"
    # Excludes the introducers above, so a sequence cut off by the end of the data is kept pending.
    r"|(?P<esc_i>[ -/]*)(?P<esc_f>(?![\[\]P_^X])[0-~])"
    r")",
    re.S,
)

# Matches an escape sequence cut off by the end of the buffer.
_ESC_PARTIAL_RE = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*"
    r"|\][^\x07\x1b]*\x1b?"
    r"|[P_^X].*"
    r"|[()*+]"
    r"|[ -/]*"
    r")?\Z",
    re.S,
)

# Longest incomplete sequence kept around waiting for more data.
_PENDING_MAX = 1 << 20

# DEC special graphics (line drawing) character set.
_DEC_GRAPHICS = str.maketrans({
    "`": "◆", "a": "▒", "b": "␉", "c": "␌", "d": "␍", "e": "␊", "f": "°", "g": "±",
    "h": "␤", "i": "␋", "j": "┘", "k": "┐", "l": "┌", "m": "└", "n": "┼", "o": "⎺",
    "p": "⎻", "q": "─", "r": "⎼", "s": "⎽", "t": "├", "u": "┤", "v": "┴", "w": "┬",
    "x": "│", "y": "≤", "z": "≥", "{": "π", "|": "≠", "}": "£", "~": "·",
})

_width_cache = {}


def char_width(ch):
    """Number of terminal cells used by ``ch`` (0, 1 or 2)."""
    w = _width_cache.get(ch)
    if w is not None:
        return w
    o = ord(ch[0])
    if o < 0x300:
        w = 1
    elif unicodedata.combining(ch) or unicodedata.category(ch) in {"Mn", "Me", "Cf"}:
        w = 0
    elif unicodedata.east_asian_width(ch) in {"W", "F"}:
        w = 2
    else:
        w = 1
    _width_cache[ch] = w
    return w


class Line:
    __slots__ = (
        "chars",
        "attrs",
        "wrapped",
        "cache",
    )

    def __init__(self, cols, attr=DEFAULT_ATTR):
        self.chars = [" "] * cols
        self.attrs = [attr] * cols
        # True when the line was soft-wrapped into the next line (used for copying text).
        self.wrapped = False
        # Render cache, owned by the drawing code, cleared on every modification.
        self.cache = None

    def resize(self, cols, attr=DEFAULT_ATTR):
        n = len(self.chars)
        if cols > n:
            self.chars.extend([" "] * (cols - n))
            self.attrs.extend([attr] * (cols - n))
        elif cols < n:
            del self.chars[cols:]
            del self.attrs[cols:]
            if cols and self.chars[cols - 1] and char_width(self.chars[cols - 1][0]) == 2:
                self.chars[cols - 1] = " "
        self.cache = None

    def text(self, start=0, end=None):
        return "".join(self.chars[start:end])


class Terminal:
    """
    Terminal state machine. Feed it decoded program output with :meth:`feed`,
    replies to the program (device status reports etc.) are passed to ``write``.
    """

    def __init__(self, cols, rows, *, scrollback=10000, write=None):
        self.cols = max(1, cols)
        self.rows = max(1, rows)
        self.scrollback = collections.deque(maxlen=scrollback)
        self.write = write or (lambda data: None)
        # Callbacks, set by the owner.
        self.on_clipboard = None
        self.on_bell = None
        # Used to answer color queries (OSC 10/11/12), as (r, g, b) floats.
        self.default_fg = (0.85, 0.85, 0.85)
        self.default_bg = (0.1, 0.1, 0.1)
        # Pixel size of a cell (for `CSI 14/16 t` queries), set by the owner.
        self.cell_size = (8, 16)
        self._pending = ""
        self.reset()

    # -------------------------------------------------------------------------
    # State

    def reset(self):
        self.main = [Line(self.cols) for _ in range(self.rows)]
        self.alt = None
        self.lines = self.main
        self.scrollback.clear()
        # Total number of lines ever pushed into the scroll-back,
        # gives stable line numbers for selections.
        self.scrollback_total = 0
        self.title = ""
        self._reset_state()

    def _reset_state(self):
        self.x = 0
        self.y = 0
        self.wrap_pending = False
        self.attr = DEFAULT_ATTR
        self.top = 0
        self.bottom = self.rows - 1
        self.saved_main = None
        self.saved_alt = None
        self.charset_g0 = "B"
        self.charset_g1 = "B"
        self.charset_shift = False
        self.last_char = " "
        self.tabs = set(range(0, self.cols, 8))
        # Modes.
        self.autowrap = True
        self.cursor_visible = True
        self.cursor_style = 0  # DECSCUSR value.
        self.app_cursor = False
        self.app_keypad = False
        self.bracketed_paste = False
        self.insert_mode = False
        self.newline_mode = False
        self.origin_mode = False
        self.mouse_mode = 0  # 0, 9, 1000, 1002 or 1003.
        self.mouse_sgr = False
        self.focus_events = False
        self.sync_output = False
        self.dirty = True

    @property
    def alt_screen(self):
        return self.alt is not None

    def _blank_attr(self):
        # Erasing uses the current background color (BCE).
        bg = self.attr[1]
        return DEFAULT_ATTR if bg is None else (None, bg, 0)

    def _blank_line(self):
        return Line(self.cols, self._blank_attr())

    # -------------------------------------------------------------------------
    # Public API

    def feed(self, data):
        if self._pending:
            data = self._pending + data
            self._pending = ""
        i = 0
        n = len(data)
        text_match = _TEXT_RE.match
        esc_match = _ESC_RE.match
        while i < n:
            m = text_match(data, i)
            if m is not None:
                self._print(m.group())
                i = m.end()
                continue
            c = data[i]
            if c == "\x1b":
                m = esc_match(data, i)
                if m is None:
                    if (n - i) < _PENDING_MAX and _ESC_PARTIAL_RE.match(data, i):
                        self._pending = data[i:]
                        break
                    i += 1
                    continue
                self._escape(m)
                i = m.end()
                continue
            self._control(c)
            i += 1
        self.dirty = True

    def resize(self, cols, rows):
        cols = max(1, cols)
        rows = max(1, rows)
        if cols == self.cols and rows == self.rows:
            return
        for buf in (self.main, self.alt):
            if buf is None:
                continue
            for line in buf:
                line.resize(cols)

        def resize_rows(buf, is_main):
            y = self.y if buf is self.lines else (self.saved_main or (0, 0))[1]
            excess = len(buf) - rows
            if excess > 0:
                # Drop empty lines below the cursor first.
                while excess and len(buf) - 1 > y and not buf[-1].text().strip():
                    buf.pop()
                    excess -= 1
                while excess:
                    line = buf.pop(0)
                    if is_main:
                        self._push_scrollback(line)
                    y -= 1
                    excess -= 1
            elif excess < 0:
                buf.extend(Line(cols) for _ in range(-excess))
            return max(0, y)

        y_main = resize_rows(self.main, True)
        y_alt = resize_rows(self.alt, False) if self.alt is not None else 0
        self.y = y_alt if self.alt is not None else y_main

        self.cols = cols
        self.rows = rows
        self.top = 0
        self.bottom = rows - 1
        self.x = min(self.x, cols - 1)
        self.y = min(self.y, rows - 1)
        self.wrap_pending = False
        self.tabs = set(range(0, cols, 8))
        self.dirty = True

    def line_at(self, g):
        """Line by global line number (scroll-back included), or None."""
        sb_len = len(self.scrollback)
        first = self.scrollback_total - sb_len
        if g < first:
            return None
        if g < self.scrollback_total:
            return self.scrollback[g - first]
        r = g - self.scrollback_total
        if r < self.rows:
            return self.lines[r]
        return None

    def text_range(self, g0, c0, g1, c1):
        """Text between two (line, column) positions, inclusive of the end column."""
        out = []
        for g in range(g0, g1 + 1):
            line = self.line_at(g)
            if line is None:
                continue
            a = c0 if g == g0 else 0
            b = (c1 + 1) if g == g1 else len(line.chars)
            text = line.text(a, b)
            if g != g1:
                out.append(text if line.wrapped else text.rstrip(" ") + "\n")
            else:
                out.append(text.rstrip(" ") if b >= len(line.chars) else text)
        return "".join(out)

    # -------------------------------------------------------------------------
    # Printing

    def _print(self, s):
        if self.charset_shift:
            if self.charset_g1 == "0":
                s = s.translate(_DEC_GRAPHICS)
        elif self.charset_g0 == "0":
            s = s.translate(_DEC_GRAPHICS)
        if s.isascii():
            self._print_ascii(s)
        else:
            for ch in s:
                self._put_char(ch)

    def _wrap(self):
        self.lines[self.y].wrapped = True
        self.x = 0
        self._index()

    def _fix_wide(self, line, a, b):
        # Writing over half of a wide character clears the other half.
        chars = line.chars
        if a > 0 and chars[a] == "":
            chars[a - 1] = " "
        if b < self.cols and chars[b] == "":
            chars[b] = " "

    def _print_ascii(self, s):
        cols = self.cols
        attr = self.attr
        while s:
            if self.wrap_pending:
                self.wrap_pending = False
                if self.autowrap:
                    self._wrap()
            line = self.lines[self.y]
            x = self.x
            if not self.autowrap and len(s) > cols - x:
                # Without auto-wrap the last column is overwritten.
                s = s[:cols - x - 1] + s[-1]
            chunk = s[:cols - x]
            s = s[cols - x:]
            n = len(chunk)
            if self.insert_mode:
                line.chars[x:x] = [" "] * n
                line.attrs[x:x] = [attr] * n
                del line.chars[cols:]
                del line.attrs[cols:]
            self._fix_wide(line, x, x + n)
            line.chars[x:x + n] = chunk
            line.attrs[x:x + n] = [attr] * n
            line.cache = None
            self.last_char = chunk[-1]
            x += n
            if x >= cols:
                self.x = cols - 1
                self.wrap_pending = True
            else:
                self.x = x

    def _put_char(self, ch):
        w = char_width(ch)
        line = self.lines[self.y]
        if w == 0:
            # Combining character: attach to the previous cell.
            x = self.x if self.wrap_pending else self.x - 1
            if x >= 0:
                if line.chars[x] == "" and x > 0:
                    x -= 1
                line.chars[x] += ch
                line.cache = None
            return
        if self.wrap_pending:
            self.wrap_pending = False
            if self.autowrap:
                self._wrap()
                line = self.lines[self.y]
        cols = self.cols
        if w == 2 and self.x >= cols - 1:
            if cols < 2:
                return
            if self.autowrap:
                line.chars[self.x] = " "
                self._wrap()
                line = self.lines[self.y]
            else:
                self.x = cols - 2
        x = self.x
        if self.insert_mode:
            line.chars[x:x] = [" "] * w
            line.attrs[x:x] = [self.attr] * w
            del line.chars[cols:]
            del line.attrs[cols:]
        self._fix_wide(line, x, x + w)
        line.chars[x] = ch
        line.attrs[x] = self.attr
        if w == 2:
            line.chars[x + 1] = ""
            line.attrs[x + 1] = self.attr
        line.cache = None
        self.last_char = ch
        x += w
        if x >= cols:
            self.x = cols - 1
            self.wrap_pending = True
        else:
            self.x = x

    # -------------------------------------------------------------------------
    # Scrolling

    def _push_scrollback(self, line):
        line.cache = None
        self.scrollback.append(line)
        self.scrollback_total += 1

    def _scroll_up(self, n):
        top, bottom = self.top, self.bottom
        n = min(n, bottom - top + 1)
        lines = self.lines
        to_scrollback = top == 0 and lines is self.main
        for _ in range(n):
            line = lines.pop(top)
            if to_scrollback:
                self._push_scrollback(line)
            lines.insert(bottom, self._blank_line())

    def _scroll_down(self, n):
        top, bottom = self.top, self.bottom
        n = min(n, bottom - top + 1)
        lines = self.lines
        for _ in range(n):
            del lines[bottom]
            lines.insert(top, self._blank_line())

    def _index(self):
        if self.y == self.bottom:
            self._scroll_up(1)
        elif self.y < self.rows - 1:
            self.y += 1

    def _reverse_index(self):
        if self.y == self.top:
            self._scroll_down(1)
        elif self.y > 0:
            self.y -= 1

    # -------------------------------------------------------------------------
    # Control characters

    def _control(self, c):
        if c == "\r":
            self.x = 0
            self.wrap_pending = False
        elif c in "\n\x0b\x0c":
            self._index()
            if self.newline_mode:
                self.x = 0
            self.wrap_pending = False
        elif c == "\x08":
            if self.wrap_pending:
                self.wrap_pending = False
            elif self.x > 0:
                self.x -= 1
        elif c == "\t":
            self._tab(1)
        elif c == "\x07":
            if self.on_bell:
                self.on_bell()
        elif c == "\x0e":
            self.charset_shift = True
        elif c == "\x0f":
            self.charset_shift = False

    def _tab(self, n):
        x = self.x
        for _ in range(n):
            x += 1
            while x < self.cols - 1 and x not in self.tabs:
                x += 1
        self.x = min(x, self.cols - 1)
        self.wrap_pending = False

    def _back_tab(self, n):
        x = self.x
        for _ in range(n):
            x -= 1
            while x > 0 and x not in self.tabs:
                x -= 1
        self.x = max(x, 0)
        self.wrap_pending = False

    # -------------------------------------------------------------------------
    # Escape sequences

    def _escape(self, m):
        f = m.group("csi_f")
        if f is not None:
            self._csi(m.group("csi_p"), m.group("csi_i"), f)
            return
        osc = m.group("osc")
        if osc is not None:
            self._osc(osc)
            return
        if m.group("str") is not None:
            self._dcs(m.group(0))
            return
        cs = m.group("cs")
        if cs is not None:
            if cs == "(":
                self.charset_g0 = m.group("cs_c")
            elif cs == ")":
                self.charset_g1 = m.group("cs_c")
            return
        f = m.group("esc_f")
        i = m.group("esc_i")
        if i:
            if i == "#" and f == "8":
                # DECALN: fill the screen with 'E'.
                for line in self.lines:
                    line.chars[:] = ["E"] * self.cols
                    line.attrs[:] = [DEFAULT_ATTR] * self.cols
                    line.cache = None
            return
        if f == "7":
            self._save_cursor()
        elif f == "8":
            self._restore_cursor()
        elif f == "D":
            self._index()
            self.wrap_pending = False
        elif f == "E":
            self._index()
            self.x = 0
            self.wrap_pending = False
        elif f == "M":
            self._reverse_index()
            self.wrap_pending = False
        elif f == "H":
            self.tabs.add(self.x)
        elif f == "c":
            self.reset()
        elif f == "=":
            self.app_keypad = True
        elif f == ">":
            self.app_keypad = False

    def _dcs(self, seq):
        # DECRQSS etc. are not supported, XTGETTCAP gets a "not found" reply.
        if seq.startswith("\x1bP+q"):
            self.write("\x1bP0+r\x1b\\")

    def _save_cursor(self):
        state = (self.x, self.y, self.attr, self.wrap_pending, self.origin_mode,
                 self.charset_g0, self.charset_g1, self.charset_shift)
        if self.alt is None:
            self.saved_main = state
        else:
            self.saved_alt = state

    def _restore_cursor(self):
        state = self.saved_main if self.alt is None else self.saved_alt
        if state is None:
            self.x = self.y = 0
            self.attr = DEFAULT_ATTR
            self.wrap_pending = False
            return
        (x, y, self.attr, self.wrap_pending, self.origin_mode,
         self.charset_g0, self.charset_g1, self.charset_shift) = state
        self.x = min(x, self.cols - 1)
        self.y = min(y, self.rows - 1)

    def _set_alt_screen(self, enable, *, save_cursor=False, clear=True):
        if enable == (self.alt is not None):
            return
        if enable:
            if save_cursor:
                self._save_cursor()
            self.alt = [Line(self.cols) for _ in range(self.rows)]
            self.lines = self.alt
        else:
            self.alt = None
            self.lines = self.main
            if save_cursor:
                self._restore_cursor()
        for line in self.lines:
            line.cache = None
        self.top = 0
        self.bottom = self.rows - 1

    def _mark_all(self):
        for line in self.lines:
            line.cache = None

    def _erase(self, line, a, b):
        a = max(0, a)
        b = min(self.cols, b)
        if a >= b:
            return
        self._fix_wide(line, a, b)
        n = b - a
        line.chars[a:b] = [" "] * n
        line.attrs[a:b] = [self._blank_attr()] * n
        line.cache = None
        if b >= self.cols:
            line.wrapped = False

    def _csi(self, p, inter, f):
        prefix = ""
        if p and p[0] in "<=>?":
            prefix = p[0]
            p = p[1:]
        if f == "m" and not prefix and not inter:
            self._sgr(p)
            return

        params = []
        for item in p.split(";") if p else ():
            item = item.split(":", 1)[0]
            params.append(int(item) if item.isdigit() else 0)

        def arg(i, default=1):
            v = params[i] if i < len(params) else 0
            return v if v else default

        if inter:
            self._csi_intermediate(prefix, params, inter, f)
            return

        if prefix == "?":
            if f in "hl":
                for mode in params:
                    self._set_private_mode(mode, f == "h")
            elif f == "n" and arg(0) == 6:
                self.write("\x1b[?{:d};{:d}R".format(self.y + 1, self.x + 1))
            elif f == "u":
                # Kitty keyboard protocol query: not supported, stay silent.
                pass
            return
        if prefix == ">":
            if f == "c":
                self.write("\x1b[>1;10;0c")
            elif f == "q":
                self.write("\x1bP>|Blender Terminal\x1b\\")
            # Other `>` sequences (modifyOtherKeys, kitty keyboard push, ...) are ignored.
            return
        if prefix:
            return

        rows, cols = self.rows, self.cols
        if f == "A":
            top = self.top if self.y >= self.top else 0
            self.y = max(top, self.y - arg(0))
        elif f in "Be":
            bottom = self.bottom if self.y <= self.bottom else rows - 1
            self.y = min(bottom, self.y + arg(0))
        elif f in "Ca":
            self.x = min(cols - 1, self.x + arg(0))
        elif f == "D":
            self.x = max(0, self.x - arg(0))
        elif f == "E":
            self.y = min(self.bottom if self.y <= self.bottom else rows - 1, self.y + arg(0))
            self.x = 0
        elif f == "F":
            self.y = max(self.top if self.y >= self.top else 0, self.y - arg(0))
            self.x = 0
        elif f in "G`":
            self.x = min(cols - 1, arg(0) - 1)
        elif f in "Hf":
            y = arg(0) - 1
            if self.origin_mode:
                y = min(self.bottom, y + self.top)
            self.y = min(rows - 1, y)
            self.x = min(cols - 1, arg(1) - 1)
        elif f == "d":
            y = arg(0) - 1
            if self.origin_mode:
                y = min(self.bottom, y + self.top)
            self.y = min(rows - 1, y)
        elif f == "I":
            self._tab(arg(0))
            return
        elif f == "Z":
            self._back_tab(arg(0))
            return
        elif f == "J":
            mode = arg(0, 0)
            lines = self.lines
            if mode == 0:
                self._erase(lines[self.y], self.x, cols)
                for line in lines[self.y + 1:]:
                    self._erase(line, 0, cols)
            elif mode == 1:
                for line in lines[:self.y]:
                    self._erase(line, 0, cols)
                self._erase(lines[self.y], 0, self.x + 1)
            elif mode == 2:
                for line in lines:
                    self._erase(line, 0, cols)
            elif mode == 3:
                self.scrollback.clear()
        elif f == "K":
            mode = arg(0, 0)
            line = self.lines[self.y]
            if mode == 0:
                self._erase(line, self.x, cols)
            elif mode == 1:
                self._erase(line, 0, self.x + 1)
            elif mode == 2:
                self._erase(line, 0, cols)
        elif f == "X":
            self._erase(self.lines[self.y], self.x, self.x + arg(0))
        elif f == "@":
            line = self.lines[self.y]
            n = min(arg(0), cols - self.x)
            line.chars[self.x:self.x] = [" "] * n
            line.attrs[self.x:self.x] = [self._blank_attr()] * n
            del line.chars[cols:]
            del line.attrs[cols:]
            line.cache = None
        elif f == "P":
            line = self.lines[self.y]
            n = min(arg(0), cols - self.x)
            self._fix_wide(line, self.x, self.x + n)
            del line.chars[self.x:self.x + n]
            del line.attrs[self.x:self.x + n]
            line.chars.extend([" "] * n)
            line.attrs.extend([self._blank_attr()] * n)
            line.cache = None
        elif f == "L":
            if self.top <= self.y <= self.bottom:
                for _ in range(min(arg(0), self.bottom - self.y + 1)):
                    del self.lines[self.bottom]
                    self.lines.insert(self.y, self._blank_line())
                self.x = 0
        elif f == "M":
            if self.top <= self.y <= self.bottom:
                for _ in range(min(arg(0), self.bottom - self.y + 1)):
                    del self.lines[self.y]
                    self.lines.insert(self.bottom, self._blank_line())
                self.x = 0
        elif f == "S":
            self._scroll_up(arg(0))
        elif f == "T":
            if len(params) <= 1:
                self._scroll_down(arg(0))
        elif f == "b":
            n = min(arg(0), 65535)
            if self.last_char:
                self._print(self.last_char * n)
            return
        elif f == "c":
            if arg(0, 0) == 0:
                self.write("\x1b[?62;22c")
        elif f == "g":
            mode = arg(0, 0)
            if mode == 0:
                self.tabs.discard(self.x)
            elif mode == 3:
                self.tabs.clear()
        elif f in "hl":
            for mode in params:
                if mode == 4:
                    self.insert_mode = f == "h"
                elif mode == 20:
                    self.newline_mode = f == "h"
        elif f == "n":
            mode = arg(0, 0)
            if mode == 5:
                self.write("\x1b[0n")
            elif mode == 6:
                y = self.y - self.top if self.origin_mode else self.y
                self.write("\x1b[{:d};{:d}R".format(y + 1, self.x + 1))
        elif f == "r":
            top = arg(0) - 1
            bottom = arg(1, rows) - 1
            bottom = min(bottom, rows - 1)
            if top < bottom:
                self.top, self.bottom = top, bottom
                self.x = 0
                self.y = top if self.origin_mode else 0
        elif f == "s":
            self._save_cursor()
            return
        elif f == "u":
            self._restore_cursor()
            return
        elif f == "t":
            op = arg(0, 0)
            cw, ch = self.cell_size
            if op == 18:
                self.write("\x1b[8;{:d};{:d}t".format(rows, cols))
            elif op == 14:
                self.write("\x1b[4;{:d};{:d}t".format(int(rows * ch), int(cols * cw)))
            elif op == 16:
                self.write("\x1b[6;{:d};{:d}t".format(int(ch), int(cw)))
            return
        else:
            return
        self.wrap_pending = False

    def _csi_intermediate(self, prefix, params, inter, f):
        if inter == " " and f == "q":
            self.cursor_style = params[0] if params else 0
        elif inter == "!" and f == "p":
            # DECSTR soft reset.
            self.cursor_visible = True
            self.insert_mode = False
            self.origin_mode = False
            self.autowrap = True
            self.app_cursor = False
            self.app_keypad = False
            self.top = 0
            self.bottom = self.rows - 1
            self.attr = DEFAULT_ATTR
            self.saved_main = self.saved_alt = None
        elif inter == "$" and f == "p":
            # DECRQM: report mode state (1 = set, 2 = reset, 0 = unknown).
            mode = params[0] if params else 0
            if prefix == "?":
                state = self._private_mode_state(mode)
                self.write("\x1b[?{:d};{:d}$y".format(mode, state))
            else:
                state = {4: self.insert_mode, 20: self.newline_mode}.get(mode)
                state = 0 if state is None else (1 if state else 2)
                self.write("\x1b[{:d};{:d}$y".format(mode, state))

    def _private_mode_state(self, mode):
        state = {
            1: self.app_cursor,
            6: self.origin_mode,
            7: self.autowrap,
            25: self.cursor_visible,
            47: self.alt_screen,
            1047: self.alt_screen,
            1049: self.alt_screen,
            9: self.mouse_mode == 9,
            1000: self.mouse_mode == 1000,
            1002: self.mouse_mode == 1002,
            1003: self.mouse_mode == 1003,
            1004: self.focus_events,
            1006: self.mouse_sgr,
            2004: self.bracketed_paste,
            2026: self.sync_output,
        }.get(mode)
        if state is None:
            return 0
        return 1 if state else 2

    def _set_private_mode(self, mode, enable):
        if mode == 1:
            self.app_cursor = enable
        elif mode == 6:
            self.origin_mode = enable
            self.x = 0
            self.y = self.top if enable else 0
        elif mode == 7:
            self.autowrap = enable
        elif mode == 25:
            self.cursor_visible = enable
        elif mode in {47, 1047}:
            self._set_alt_screen(enable)
        elif mode == 1049:
            if enable:
                self._set_alt_screen(True, save_cursor=True)
            else:
                self._set_alt_screen(False, save_cursor=True)
        elif mode in {9, 1000, 1002, 1003}:
            self.mouse_mode = mode if enable else 0
        elif mode == 1004:
            self.focus_events = enable
        elif mode == 1006:
            self.mouse_sgr = enable
        elif mode == 2004:
            self.bracketed_paste = enable
        elif mode == 2026:
            self.sync_output = enable

    def _sgr(self, p):
        fg, bg, fl = self.attr
        tokens = p.split(";") if p else ["0"]
        i = 0
        n = len(tokens)

        def to_int(s):
            try:
                return int(s)
            except ValueError:
                return 0

        while i < n:
            t = tokens[i]
            if ":" in t:
                sub = t.split(":")
                code = to_int(sub[0])
                if code in {38, 48, 58}:
                    color = None
                    if len(sub) >= 3 and sub[1] == "5":
                        color = to_int(sub[2]) & 0xff
                    elif len(sub) >= 5 and sub[1] == "2":
                        r, g, b = sub[-3:]
                        color = (to_int(r) & 0xff, to_int(g) & 0xff, to_int(b) & 0xff)
                    if code == 38:
                        fg = color
                    elif code == 48:
                        bg = color
                elif code == 4:
                    if len(sub) > 1 and sub[1] == "0":
                        fl &= ~UNDERLINE
                    else:
                        fl |= UNDERLINE
                i += 1
                continue
            code = to_int(t)
            if code == 0:
                fg = bg = None
                fl = 0
            elif 30 <= code <= 37:
                fg = code - 30
            elif 40 <= code <= 47:
                bg = code - 40
            elif 90 <= code <= 97:
                fg = code - 90 + 8
            elif 100 <= code <= 107:
                bg = code - 100 + 8
            elif code == 39:
                fg = None
            elif code == 49:
                bg = None
            elif code in {38, 48, 58}:
                color = None
                kind = tokens[i + 1] if i + 1 < n else ""
                if kind == "5" and i + 2 < n:
                    color = to_int(tokens[i + 2]) & 0xff
                    i += 2
                elif kind == "2" and i + 4 < n:
                    color = tuple(to_int(v) & 0xff for v in tokens[i + 2:i + 5])
                    i += 4
                else:
                    i += 1
                if code == 38:
                    fg = color
                elif code == 48:
                    bg = color
            elif code == 1:
                fl |= BOLD
            elif code == 2:
                fl |= DIM
            elif code == 3:
                fl |= ITALIC
            elif code in {4, 21}:
                fl |= UNDERLINE
            elif code in {5, 6}:
                fl |= BLINK
            elif code == 7:
                fl |= INVERSE
            elif code == 8:
                fl |= HIDDEN
            elif code == 9:
                fl |= STRIKE
            elif code == 22:
                fl &= ~(BOLD | DIM)
            elif code == 23:
                fl &= ~ITALIC
            elif code == 24:
                fl &= ~UNDERLINE
            elif code == 25:
                fl &= ~BLINK
            elif code == 27:
                fl &= ~INVERSE
            elif code == 28:
                fl &= ~HIDDEN
            elif code == 29:
                fl &= ~STRIKE
            i += 1
        self.attr = (fg, bg, fl)

    def _osc(self, s):
        code, _, arg = s.partition(";")
        if code in {"0", "2"}:
            self.title = arg
        elif code in {"10", "11", "12"} and arg == "?":
            color = self.default_bg if code == "11" else self.default_fg
            r, g, b = (int(max(0.0, min(1.0, c)) * 0xffff) for c in color)
            self.write("\x1b]{:s};rgb:{:04x}/{:04x}/{:04x}\x1b\\".format(code, r, g, b))
        elif code == "52":
            # Clipboard: `52;<targets>;<base64 data>`.
            _, _, data = arg.partition(";")
            if data == "?" or self.on_clipboard is None:
                return
            try:
                text = base64.b64decode(data).decode("utf-8", "replace")
            except ValueError:
                return
            self.on_clipboard(text)
