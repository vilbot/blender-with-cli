# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Embedded terminal, shown in the "Terminal" tab of the Properties editor.

- Hover the terminal to type into it (focus follows the mouse, like the rest of Blender).
- Ctrl-Shift-C / Ctrl-Shift-V: copy / paste (right click copies a selection or pastes).
- Shift-PageUp/PageDown or the mouse wheel: scroll back, Ctrl-Wheel: zoom.
- Ctrl-Shift-T: new terminal in this editor.
"""

if "bpy" in locals():
    import importlib
    from . import emulator, session  # noqa: F811
    importlib.reload(emulator)
    importlib.reload(session)
    del importlib

import os
import sys
import types

import bpy
from bpy.types import Operator
from bpy.props import IntProperty

from . import emulator
from .session import Session, is_supported

# -----------------------------------------------------------------------------
# Persistent state
#
# Kept in a module that survives "Reload Scripts", so running shells (and the
# programs inside them) are not killed when scripts are reloaded.

_STORE_NAME = "_bl_terminal_store"
_store = sys.modules.get(_STORE_NAME)
if _store is None:
    _store = types.ModuleType(_STORE_NAME)
    _store.sessions = []  # All sessions, in creation order.
    _store.area_map = {}  # `area.as_pointer()` -> Session.
    _store.layouts = {}  # `area.as_pointer()` -> _Layout of the last draw.
    _store.focused_area = 0
    _store.focus_running = False
    _store.focus_last_event = None
    _store.font_size = 13.0
    _store.font = (None, -1)  # (path, font_id)
    sys.modules[_STORE_NAME] = _store


# -----------------------------------------------------------------------------
# Colors

def _hex(value):
    return ((value >> 16) / 255.0, ((value >> 8) & 0xff) / 255.0, (value & 0xff) / 255.0, 1.0)


DEFAULT_FG = _hex(0xd4d4d4)
DEFAULT_BG = _hex(0x121212)
SELECTION_COLOR = (0.30, 0.50, 0.85, 0.40)
CURSOR_COLOR = _hex(0xe0e0e0)

_PALETTE_16 = [
    0x1e1e1e, 0xe5534b, 0x57ab5a, 0xc69026, 0x539bf5, 0xb083f0, 0x39c5cf, 0xd4d4d4,
    0x767676, 0xff6b64, 0x6bc46d, 0xdaaa3f, 0x6cb6ff, 0xdcbdfb, 0x56d4dd, 0xf2f2f2,
]


def _build_palette():
    palette = [_hex(c) for c in _PALETTE_16]
    levels = (0, 95, 135, 175, 215, 255)
    for r in levels:
        for g in levels:
            for b in levels:
                palette.append((r / 255.0, g / 255.0, b / 255.0, 1.0))
    for i in range(24):
        v = (8 + i * 10) / 255.0
        palette.append((v, v, v, 1.0))
    return palette


PALETTE = _build_palette()
_attr_cache = {}


def _color(c, default):
    if c is None:
        return default
    if c.__class__ is int:
        return PALETTE[c]
    return (c[0] / 255.0, c[1] / 255.0, c[2] / 255.0, 1.0)


def _resolve_attr(attr):
    """Returns (fg, bg or None, flags) for an attribute, with inverse/dim/bold applied."""
    result = _attr_cache.get(attr)
    if result is not None:
        return result
    fg, bg, fl = attr
    if (fl & emulator.BOLD) and fg.__class__ is int and fg < 8:
        fg += 8
    fg_rgba = _color(fg, DEFAULT_FG)
    bg_rgba = None if bg is None else _color(bg, DEFAULT_BG)
    if fl & emulator.INVERSE:
        fg_rgba, bg_rgba = (bg_rgba or DEFAULT_BG), fg_rgba
    if fl & emulator.DIM:
        base = bg_rgba or DEFAULT_BG
        fg_rgba = tuple(f * 0.6 + b * 0.4 for f, b in zip(fg_rgba[:3], base[:3])) + (1.0,)
    if fl & emulator.HIDDEN:
        fg_rgba = None
    result = (fg_rgba, bg_rgba, fl & (emulator.BOLD | emulator.UNDERLINE | emulator.STRIKE))
    if len(_attr_cache) > 4096:
        _attr_cache.clear()
    _attr_cache[attr] = result
    return result


# -----------------------------------------------------------------------------
# Fonts & layout

class _Layout:
    __slots__ = ("font_id", "size", "cw", "ch", "baseline", "pad", "width", "height")


def _font_path(context):
    path = context.preferences.view.font_path_ui_mono
    if path and os.path.exists(bpy.path.abspath(path)):
        return bpy.path.abspath(path)
    # NOTE: `system_resource` only resolves directories, so look up the "fonts" directory.
    fonts_dir = bpy.utils.system_resource('DATAFILES', path="fonts")
    if fonts_dir:
        path = os.path.join(fonts_dir, "DejaVuSansMono.woff2")
        if os.path.exists(path):
            return path
    return None


def _font_id(context):
    import blf
    path = _font_path(context)
    cached_path, font_id = _store.font
    if cached_path == path and font_id != -1:
        # Fonts can be unloaded when preferences change, check the font is still valid.
        blf.size(font_id, 12.0)
        if blf.dimensions(font_id, "M")[0] > 0.0:
            return font_id
    font_id = blf.load(path) if path else -1
    if font_id == -1:
        font_id = 0
    _store.font = (path, font_id)
    return font_id


def _layout_compute(context, region):
    import blf
    ui_scale = context.preferences.system.ui_scale
    lay = _Layout()
    lay.font_id = _font_id(context)
    lay.size = max(4.0, _store.font_size * ui_scale)
    blf.size(lay.font_id, lay.size)
    lay.cw = max(1.0, blf.dimensions(lay.font_id, "M" * 64)[0] / 64.0)
    lay.ch = float(int(lay.size * 1.22 + 0.5))
    # DejaVu Sans Mono: descender is ~0.24 of the size, center the glyph box in the cell.
    lay.baseline = int((lay.ch - lay.size * 1.164) / 2.0 + lay.size * 0.236 + 0.5)
    lay.pad = int(6 * ui_scale)
    lay.width = region.width
    lay.height = region.height
    return lay


def _grid_size(lay):
    cols = max(2, int((lay.width - 2 * lay.pad) // lay.cw))
    rows = max(1, int((lay.height - 2 * lay.pad) // lay.ch))
    return cols, rows


# -----------------------------------------------------------------------------
# Sessions

def _new_session_cwd():
    if bpy.data.filepath:
        return os.path.dirname(bpy.data.filepath)
    return os.getcwd()


def _live_area_keys():
    keys = set()
    for window in bpy.context.window_manager.windows:
        screen = window.screen
        if screen is None:
            continue
        for area in screen.areas:
            if area.type == 'PROPERTIES':
                keys.add(area.as_pointer())
    return keys


def session_get(area, *, create_size=None):
    """
    The session shown in ``area``. Areas without one take the first session not shown
    anywhere else (so sessions survive loading files and changing layouts),
    or a new one is created when ``create_size`` is passed.
    """
    key = area.as_pointer()
    sess = _store.area_map.get(key)
    if sess is not None and sess in _store.sessions:
        return sess
    live = _live_area_keys()
    for k in list(_store.area_map.keys()):
        if k not in live or _store.area_map[k] not in _store.sessions:
            del _store.area_map[k]
    used = {id(s) for s in _store.area_map.values()}
    for sess in _store.sessions:
        if id(sess) not in used:
            _store.area_map[key] = sess
            return sess
    if create_size is None:
        return None
    return session_new(area, *create_size)


def session_new(area, cols, rows):
    sess = Session(cols, rows, cwd=_new_session_cwd())
    sess.term.default_fg = DEFAULT_FG[:3]
    sess.term.default_bg = DEFAULT_BG[:3]
    sess.term.on_clipboard = _set_clipboard
    _store.sessions.append(sess)
    _store.area_map[area.as_pointer()] = sess
    _timer_ensure()
    return sess


def session_remove(sess):
    sess.close()
    if sess in _store.sessions:
        _store.sessions.remove(sess)
    for k, v in list(_store.area_map.items()):
        if v is sess:
            del _store.area_map[k]


def _set_clipboard(text):
    try:
        bpy.context.window_manager.clipboard = text
    except Exception:
        pass


# -----------------------------------------------------------------------------
# Drawing

def _line_render(line, cols):
    """
    Build (cached) drawing data for a line: background runs, text runs and decorations.
    Cell positions are in columns, the caller converts them to pixels.
    """
    cache = line.cache
    if cache is not None and cache[0] == cols:
        return cache[1]

    chars = line.chars
    attrs = line.attrs
    n = min(cols, len(chars))
    bgs = []  # (col_start, col_end, rgba)
    texts = []  # (col, text, rgba, flags)
    decos = []  # (col_start, col_end, rgba, flags)

    bg_start = 0
    bg_cur = None
    run_start = 0
    run_chars = []
    run_key = None

    def flush_run():
        if run_chars:
            text = "".join(run_chars).rstrip(" ")
            if text:
                texts.append((run_start, text, run_key[0], run_key[1]))
            if run_key[1] & (emulator.UNDERLINE | emulator.STRIKE):
                decos.append((run_start, run_start + len(run_chars), run_key[0], run_key[1]))

    resolve = _resolve_attr
    for i in range(n):
        fg, bg, fl = resolve(attrs[i])
        if bg != bg_cur:
            if bg_cur is not None:
                bgs.append((bg_start, i, bg_cur))
            bg_cur = bg
            bg_start = i
        ch = chars[i]
        if ch == "":
            continue
        if fg is None:
            flush_run()
            run_chars = []
            run_key = None
            continue
        o = ord(ch[0])
        simple = len(ch) == 1 and (
            o < 0x80 or ((o < 0x2000 or 0x2500 <= o < 0x2580) and emulator.char_width(ch) == 1)
        )
        key = (fg, fl)
        if simple:
            if key == run_key and run_start + len(run_chars) == i:
                run_chars.append(ch)
            else:
                flush_run()
                run_start = i
                run_chars = [ch]
                run_key = key
        else:
            # Characters that may come from fallback fonts are placed on their own,
            # so a different glyph width doesn't shift the rest of the line.
            flush_run()
            run_chars = []
            run_key = None
            texts.append((i, ch, fg, fl))
            if fl & (emulator.UNDERLINE | emulator.STRIKE):
                decos.append((i, i + emulator.char_width(ch[0]), fg, fl))
    flush_run()
    if bg_cur is not None:
        bgs.append((bg_start, n, bg_cur))

    result = (bgs, texts, decos)
    line.cache = (cols, result)
    return result


def _rects_draw(rects):
    """Draw a list of (x0, y0, x1, y1, rgba) rectangles in one batch."""
    if not rects:
        return
    import gpu
    from gpu_extras.batch import batch_for_shader
    pos = []
    col = []
    for x0, y0, x1, y1, c in rects:
        pos += ((x0, y0), (x1, y0), (x1, y1), (x0, y0), (x1, y1), (x0, y1))
        col += (c,) * 6
    shader = gpu.shader.from_builtin('FLAT_COLOR')
    batch = batch_for_shader(shader, 'TRIS', {"pos": pos, "color": col})
    batch.draw(shader)


def _selection_normalized(sel):
    if sel is None:
        return None
    a, b = sel
    if a > b:
        a, b = b, a
    if a == b:
        return None
    return a, b


def draw_callback():
    context = bpy.context
    space = context.space_data
    if space is None or space.type != 'PROPERTIES' or space.context != 'TERMINAL':
        return
    area = context.area
    region = context.region
    if area is None or region is None:
        return

    import blf
    import gpu

    lay = _layout_compute(context, region)
    cols, rows = _grid_size(lay)
    key = area.as_pointer()
    _store.layouts[key] = lay

    gpu.state.blend_set('ALPHA')
    _rects_draw([(0, 0, lay.width, lay.height, DEFAULT_BG)])

    if not is_supported():
        blf.color(lay.font_id, *DEFAULT_FG)
        blf.position(lay.font_id, lay.pad, lay.height - lay.pad - lay.ch + lay.baseline, 0)
        blf.draw(lay.font_id, "The terminal is not supported on this platform")
        return

    sess = session_get(area, create_size=(cols, rows))
    sess.resize(cols, rows, int(cols * lay.cw), int(rows * lay.ch))
    term = sess.term
    term.cell_size = (lay.cw, lay.ch)
    term.dirty = False

    font_id = lay.font_id
    cw, ch = lay.cw, lay.ch
    pad = lay.pad
    top = lay.height - pad

    if term.alt_screen:
        sess.view_offset = 0
    view_offset = min(sess.view_offset, len(term.scrollback))
    first_g = term.scrollback_total - view_offset
    sel = _selection_normalized(sess.selection)

    rects = []
    deco_rects = []
    text_items = []
    for r in range(rows):
        g = first_g + r
        line = term.line_at(g)
        if line is None:
            continue
        bgs, texts, decos = _line_render(line, cols)
        y1 = top - r * ch
        y0 = y1 - ch
        for c0, c1, color in bgs:
            rects.append((pad + c0 * cw, y0, pad + c1 * cw, y1, color))
        if texts:
            text_items.append((y0 + lay.baseline, texts))
        for c0, c1, color, fl in decos:
            x0 = pad + c0 * cw
            x1 = pad + c1 * cw
            thick = max(1, int(lay.size / 14))
            if fl & emulator.UNDERLINE:
                uy = y0 + max(1, lay.baseline - 2 * thick)
                deco_rects.append((x0, uy, x1, uy + thick, color))
            if fl & emulator.STRIKE:
                sy = y0 + lay.baseline + int(lay.size * 0.3)
                deco_rects.append((x0, sy, x1, sy + thick, color))
        if sel is not None:
            (g0, c0), (g1, c1) = sel
            if g0 <= g <= g1:
                a = c0 if g == g0 else 0
                b = (c1 + 1) if g == g1 else cols
                if b > a:
                    rects.append((pad + a * cw, y0, pad + min(b, cols) * cw, y1, SELECTION_COLOR))

    _rects_draw(rects + deco_rects)

    for y, texts in text_items:
        for c, text, color, fl in texts:
            x = pad + c * cw
            blf.position(font_id, x, y, 0)
            blf.color(font_id, *color)
            blf.draw(font_id, text)
            if fl & emulator.BOLD:
                # Fake bold, the font has no bold variant loaded.
                blf.position(font_id, x + max(1.0, lay.size / 16.0), y, 0)
                blf.draw(font_id, text)

    # Cursor.
    focused = _store.focused_area == key
    if term.cursor_visible and view_offset == 0 and sess.alive:
        x0 = pad + term.x * cw
        y1 = top - term.y * ch
        y0 = y1 - ch
        line = term.lines[term.y]
        cell = line.chars[term.x] if term.x < len(line.chars) else " "
        cell_w = cw * (2 if cell and emulator.char_width(cell[0]) == 2 else 1)
        style = term.cursor_style
        t = max(1, int(lay.size / 10))
        if not focused:
            _rects_draw([
                (x0, y0, x0 + cell_w, y0 + 1, CURSOR_COLOR),
                (x0, y1 - 1, x0 + cell_w, y1, CURSOR_COLOR),
                (x0, y0, x0 + 1, y1, CURSOR_COLOR),
                (x0 + cell_w - 1, y0, x0 + cell_w, y1, CURSOR_COLOR),
            ])
        elif style in {5, 6}:
            _rects_draw([(x0, y0, x0 + t * 2, y1, CURSOR_COLOR)])
        elif style in {3, 4}:
            _rects_draw([(x0, y0, x0 + cell_w, y0 + t * 2, CURSOR_COLOR)])
        else:
            _rects_draw([(x0, y0, x0 + cell_w, y1, CURSOR_COLOR)])
            if cell and cell.strip():
                bg = _resolve_attr(line.attrs[term.x])[1] or DEFAULT_BG
                blf.position(font_id, x0, y0 + lay.baseline, 0)
                blf.color(font_id, *bg)
                blf.draw(font_id, cell)

    # Status overlays.
    status = None
    if view_offset:
        status = "Scrolled back {:d} lines".format(view_offset)
    if not sess.alive:
        code = sess.exit_status
        status = "Process exited{:s}. Press Enter to restart".format(
            "" if code in {None, 0} else " with code {:d}".format(code))
    if status:
        tw = blf.dimensions(font_id, status)[0]
        x1 = lay.width - pad
        x0 = x1 - tw - 2 * pad
        y1 = lay.height - pad
        y0 = y1 - ch - pad
        _rects_draw([(x0, y0, x1, y1, (0.25, 0.25, 0.3, 0.92))])
        blf.position(font_id, x0 + pad, y0 + pad / 2 + lay.baseline, 0)
        blf.color(font_id, 1.0, 1.0, 1.0, 1.0)
        blf.draw(font_id, status)

    gpu.state.blend_set('NONE')


def draw_header(header, context):
    """Drawn in place of the search field in the Properties editor header."""
    layout = header.layout
    area = context.area
    if not is_supported():
        layout.label(text="Terminal not supported on this platform")
        return
    sess = session_get(area) if area else None
    sessions = _store.sessions
    row = layout.row(align=True)
    if len(sessions) > 1:
        row.operator("terminal.cycle", text="", icon='TRIA_LEFT').direction = -1
    if sess is not None:
        index = sessions.index(sess) + 1
        title = sess.title
        if len(title) > 48:
            title = "…" + title[-47:]
        row.label(text="{:d}/{:d}  {:s}".format(index, len(sessions), title), icon='CONSOLE')
    if len(sessions) > 1:
        row.operator("terminal.cycle", text="", icon='TRIA_RIGHT').direction = 1
    row = layout.row(align=True)
    row.operator("terminal.new", text="", icon='ADD')
    row.operator("terminal.restart", text="", icon='FILE_REFRESH')
    row.operator("terminal.close", text="", icon='X')


def _redraw_session(sess, *, header=False):
    for window in bpy.context.window_manager.windows:
        screen = window.screen
        if screen is None:
            continue
        for area in screen.areas:
            if area.type != 'PROPERTIES' or _store.area_map.get(area.as_pointer()) is not sess:
                continue
            for region in area.regions:
                if region.type == 'WINDOW' or (header and region.type == 'HEADER'):
                    region.tag_redraw()


# -----------------------------------------------------------------------------
# Polling program output

_TIMER_FAST = 1.0 / 120.0
_TIMER_SLOW = 1.0 / 30.0
_timer_state = {"idle": 0}


def _timer():
    if not _store.sessions:
        return None
    any_output = False
    for sess in list(_store.sessions):
        title = sess.title
        alive = sess.alive
        try:
            changed = sess.poll()
        except Exception as ex:
            print("Terminal:", ex)
            changed = False
        if changed:
            any_output = True
            if not sess.is_synchronized_output_pending():
                _redraw_session(sess, header=(title != sess.title or alive != sess.alive))
        elif sess.term.dirty and not sess.is_synchronized_output_pending():
            _redraw_session(sess)
    if any_output:
        _timer_state["idle"] = 0
        return _TIMER_FAST
    _timer_state["idle"] += 1
    return _TIMER_FAST if _timer_state["idle"] < 30 else _TIMER_SLOW


def _timer_ensure():
    if not bpy.app.timers.is_registered(_timer):
        bpy.app.timers.register(_timer, first_interval=0.0, persistent=True)


# -----------------------------------------------------------------------------
# Keyboard input

_CURSOR_KEYS = {
    'UP_ARROW': "A", 'DOWN_ARROW': "B", 'RIGHT_ARROW': "C", 'LEFT_ARROW': "D", 'HOME': "H", 'END': "F",
}
_TILDE_KEYS = {
    'INSERT': 2, 'DEL': 3, 'PAGE_UP': 5, 'PAGE_DOWN': 6,
    'F5': 15, 'F6': 17, 'F7': 18, 'F8': 19, 'F9': 20, 'F10': 21, 'F11': 23, 'F12': 24,
}
_SS3_KEYS = {'F1': "P", 'F2': "Q", 'F3': "R", 'F4': "S"}
_CTRL_PUNCT = {
    'SPACE': "\x00", 'TWO': "\x00", 'LEFT_BRACKET': "\x1b", 'THREE': "\x1b", 'BACK_SLASH': "\x1c",
    'FOUR': "\x1c", 'RIGHT_BRACKET': "\x1d", 'FIVE': "\x1d", 'SIX': "\x1e", 'SLASH': "\x1f",
    'MINUS': "\x1f", 'SEVEN': "\x1f", 'EIGHT': "\x7f",
}
_PLAIN_KEYS = {
    'SPACE': " ", 'ZERO': "0", 'ONE': "1", 'TWO': "2", 'THREE': "3", 'FOUR': "4", 'FIVE': "5",
    'SIX': "6", 'SEVEN': "7", 'EIGHT': "8", 'NINE': "9", 'MINUS': "-", 'EQUAL': "=", 'COMMA': ",",
    'PERIOD': ".", 'SLASH': "/", 'BACK_SLASH': "\\", 'SEMI_COLON': ";", 'QUOTE': "'",
    'ACCENT_GRAVE': "`", 'LEFT_BRACKET': "[", 'RIGHT_BRACKET': "]",
}
_MODIFIER_KEYS = {
    'LEFT_CTRL', 'RIGHT_CTRL', 'LEFT_SHIFT', 'RIGHT_SHIFT', 'LEFT_ALT', 'RIGHT_ALT', 'OSKEY',
    'HYPER', 'APP', 'NONE',
}


def encode_key(event, term):
    """Bytes (as str) a terminal sends for a key press, or None."""
    t = event.type
    shift, alt, ctrl = event.shift, event.alt, event.ctrl
    mods = (1 if shift else 0) | (2 if alt else 0) | (4 if ctrl else 0)

    if t in _CURSOR_KEYS:
        f = _CURSOR_KEYS[t]
        if mods:
            return "\x1b[1;{:d}{:s}".format(mods + 1, f)
        return ("\x1bO" if term.app_cursor else "\x1b[") + f
    if t in _TILDE_KEYS:
        n = _TILDE_KEYS[t]
        if mods:
            return "\x1b[{:d};{:d}~".format(n, mods + 1)
        return "\x1b[{:d}~".format(n)
    if t in _SS3_KEYS:
        if mods:
            return "\x1b[1;{:d}{:s}".format(mods + 1, _SS3_KEYS[t])
        return "\x1bO" + _SS3_KEYS[t]
    if t == 'TAB':
        if shift:
            return "\x1b[Z"
        return "\x1b\t" if alt else "\t"
    if t in {'RET', 'NUMPAD_ENTER'}:
        # Shift/Alt-Enter insert a new-line in programs such as `claude`.
        return "\x1b\r" if (alt or shift) else "\r"
    if t == 'BACK_SPACE':
        return ("\x1b" if alt else "") + ("\x08" if ctrl else "\x7f")
    if t == 'ESC':
        return "\x1b"

    text = event.unicode
    if ctrl and not (alt and text):  # Ctrl-Alt with text is AltGr on some platforms.
        c = None
        if len(t) == 1 and "A" <= t <= "Z":
            c = chr(ord(t) - 64)
        elif t in _CTRL_PUNCT:
            c = _CTRL_PUNCT[t]
        if c is not None:
            return ("\x1b" + c) if alt else c
        return None

    if not text and alt:
        if len(t) == 1 and "A" <= t <= "Z":
            text = t if shift else t.lower()
        elif t in _PLAIN_KEYS:
            text = _PLAIN_KEYS[t]
    if text:
        return ("\x1b" + text) if alt else text
    return None


def _paste(sess, text):
    if not text or not sess.alive:
        return
    text = text.replace("\r\n", "\r").replace("\n", "\r")
    if sess.term.bracketed_paste:
        text = "\x1b[200~" + text.replace("\x1b[201~", "") + "\x1b[201~"
    sess.view_offset = 0
    sess.write(text)


def _word_bounds(line, col):
    chars = line.chars
    n = len(chars)
    if col >= n:
        return col, col

    def is_word(c):
        return bool(c) and (c.isalnum() or c in "-_./~:@%+#?&=")
    if not is_word(chars[col]):
        return col, col
    a = col
    while a > 0 and (is_word(chars[a - 1]) or chars[a - 1] == ""):
        a -= 1
    b = col
    while b + 1 < n and (is_word(chars[b + 1]) or chars[b + 1] == ""):
        b += 1
    return a, b


def _event_key(event):
    return (event.type, event.value, event.mouse_x, event.mouse_y, event.unicode)


class TERMINAL_OT_focus(Operator):
    """Send keyboard and mouse input to the terminal while the mouse is over it"""
    bl_idname = "terminal.focus"
    bl_label = "Focus Terminal"
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        if not is_supported():
            return False
        space = context.space_data
        region = context.region
        return (
            space is not None and space.type == 'PROPERTIES' and space.context == 'TERMINAL' and
            region is not None and region.type == 'WINDOW'
        )

    # -------------------------------------------------------------------------

    def _session(self, context):
        area = context.area
        if area is None:
            return None
        return session_get(area)

    def _cell(self, context, event, clamp=True):
        lay = _store.layouts.get(self._area_key)
        if lay is None:
            return None
        sess = self._session(context)
        if sess is None:
            return None
        term = sess.term
        col = int((event.mouse_region_x - lay.pad) // lay.cw)
        row = int((lay.height - lay.pad - event.mouse_region_y) // lay.ch)
        if clamp:
            col = max(0, min(term.cols - 1, col))
            row = max(0, min(term.rows - 1, row))
        view_offset = 0 if term.alt_screen else min(sess.view_offset, len(term.scrollback))
        return term.scrollback_total - view_offset + row, col, row

    def _inside(self, context, event):
        region = context.region
        if region is None:
            return False
        x, y = event.mouse_region_x, event.mouse_region_y
        return 0 <= x < region.width and 0 <= y < region.height

    def _redraw(self, context, header=False):
        area = context.area
        if area is None:
            return
        for region in area.regions:
            if region.type == 'WINDOW' or (header and region.type == 'HEADER'):
                region.tag_redraw()

    def _set_focus(self, context, sess, focus):
        _store.focused_area = self._area_key if focus else 0
        if sess is not None and sess.term.focus_events:
            sess.write("\x1b[I" if focus else "\x1b[O")
        self._redraw(context)

    def _finish(self, context):
        _store.focus_running = False
        self._set_focus(context, self._session(context), False)

    # -------------------------------------------------------------------------

    def invoke(self, context, event):
        if _store.focus_running:
            # Events the running modal handler passed through end up here again.
            # When it didn't see this event, it was removed without being cancelled, take over.
            if _store.focus_last_event == _event_key(event):
                return {'PASS_THROUGH'}
        self._area_key = context.area.as_pointer()
        self._dragging = False
        self._mouse_button = None
        _store.focus_running = True
        context.window_manager.modal_handler_add(self)
        self._set_focus(context, self._session(context), True)
        if event.type != 'MOUSEMOVE':
            result = self.modal(context, event)
            if 'FINISHED' in result or 'CANCELLED' in result:
                return result
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        _store.focus_running = False
        _store.focused_area = 0

    def modal(self, context, event):
        _store.focus_last_event = _event_key(event)
        space = context.space_data
        if (
                context.area is None or space is None or space.type != 'PROPERTIES' or
                space.context != 'TERMINAL'
        ):
            _store.focus_running = False
            _store.focused_area = 0
            return {'FINISHED', 'PASS_THROUGH'}

        sess = self._session(context)
        t = event.type
        value = event.value

        if t in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            if self._dragging:
                self._drag_update(context, event, sess)
                return {'RUNNING_MODAL'}
            if not self._inside(context, event):
                self._finish(context)
                return {'FINISHED', 'PASS_THROUGH'}
            if sess is not None and sess.term.mouse_mode in {1002, 1003} and self._mouse_button is not None:
                self._mouse_report(context, event, sess, self._mouse_button + 32, True)
            return {'PASS_THROUGH'}

        if t in {'WINDOW_DEACTIVATE'}:
            self._finish(context)
            return {'FINISHED', 'PASS_THROUGH'}

        if t.startswith("TIMER") or t.startswith("NDOF") or t in _MODIFIER_KEYS:
            return {'PASS_THROUGH'}

        # Keep a few Blender shortcuts (maximize area / full-screen).
        if t == 'SPACE' and event.ctrl and value == 'PRESS':
            self._finish(context)
            return {'FINISHED', 'PASS_THROUGH'}

        if sess is None:
            return {'PASS_THROUGH'}
        term = sess.term

        # Mouse.
        if t in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'}:
            if not self._inside(context, event):
                return {'PASS_THROUGH'}
            up = t == 'WHEELUPMOUSE'
            if event.ctrl:
                _store.font_size = max(6.0, min(48.0, _store.font_size + (1.0 if up else -1.0)))
                self._redraw(context)
            elif term.mouse_mode and not event.shift:
                self._mouse_report(context, event, sess, 64 if up else 65, True)
            elif term.alt_screen:
                key = ("\x1bOA" if term.app_cursor else "\x1b[A") if up else (
                    "\x1bOB" if term.app_cursor else "\x1b[B")
                sess.write(key * 3)
            else:
                self._scroll(context, sess, 3 if up else -3)
            return {'RUNNING_MODAL'}
        if t == 'TRACKPADPAN':
            dy = event.mouse_y - event.mouse_prev_y
            lay = _store.layouts.get(self._area_key)
            if lay and not term.alt_screen and dy:
                self._scroll(context, sess, int(dy / lay.ch) or (1 if dy > 0 else -1))
            return {'RUNNING_MODAL'}

        if t in {'LEFTMOUSE', 'MIDDLEMOUSE', 'RIGHTMOUSE'}:
            if not self._inside(context, event) and not self._dragging:
                self._finish(context)
                return {'FINISHED', 'PASS_THROUGH'}
            return self._mouse_button_event(context, event, sess)

        if t.endswith("MOUSE") or t.startswith("EVT_") or t.startswith("ACTIONZONE"):
            return {'PASS_THROUGH'}

        if value not in {'PRESS'}:
            return {'RUNNING_MODAL'}

        # Terminal shortcuts.
        if event.ctrl and event.shift and not event.alt:
            if t == 'C':
                self._copy(context, sess)
                return {'RUNNING_MODAL'}
            if t == 'V':
                _paste(sess, context.window_manager.clipboard)
                return {'RUNNING_MODAL'}
            if t == 'T':
                session_new(context.area, term.cols, term.rows)
                self._redraw(context, header=True)
                return {'RUNNING_MODAL'}
            if t in {'EQUAL', 'NUMPAD_PLUS', 'MINUS', 'NUMPAD_MINUS'}:
                step = 1.0 if t in {'EQUAL', 'NUMPAD_PLUS'} else -1.0
                _store.font_size = max(6.0, min(48.0, _store.font_size + step))
                self._redraw(context)
                return {'RUNNING_MODAL'}
        if event.shift and not event.ctrl and t in {'PAGE_UP', 'PAGE_DOWN'} and not term.alt_screen:
            self._scroll(context, sess, (term.rows - 1) * (1 if t == 'PAGE_UP' else -1))
            return {'RUNNING_MODAL'}

        if not sess.alive:
            if t in {'RET', 'NUMPAD_ENTER'}:
                sess.restart()
                _timer_ensure()
                self._redraw(context, header=True)
            return {'RUNNING_MODAL'}

        data = encode_key(event, term)
        if data:
            sess.view_offset = 0
            if sess.selection is not None:
                sess.selection = None
            sess.write(data)
            self._redraw(context)
        return {'RUNNING_MODAL'}

    # -------------------------------------------------------------------------

    def _scroll(self, context, sess, lines):
        sess.view_offset = max(0, min(len(sess.term.scrollback), sess.view_offset + lines))
        self._redraw(context)

    def _copy(self, context, sess):
        sel = _selection_normalized(sess.selection)
        if sel is None:
            return False
        (g0, c0), (g1, c1) = sel
        text = sess.term.text_range(g0, c0, g1, c1)
        if text:
            context.window_manager.clipboard = text
        return True

    def _mouse_report(self, context, event, sess, button, press):
        cell = self._cell(context, event)
        if cell is None:
            return
        _g, col, row = cell
        term = sess.term
        mods = (4 if event.shift else 0) | (8 if event.alt else 0) | (16 if event.ctrl else 0)
        if term.mouse_sgr:
            sess.write("\x1b[<{:d};{:d};{:d}{:s}".format(button | mods, col + 1, row + 1, "M" if press else "m"))
        else:
            b = (3 if not press else button) | mods
            sess.write("\x1b[M" + chr(32 + b) + chr(min(255, 33 + col)) + chr(min(255, 33 + row)))

    def _drag_update(self, context, event, sess):
        cell = self._cell(context, event)
        if cell is None:
            return
        g, col, row = cell
        # Auto-scroll when dragging past the top/bottom edge.
        if event.mouse_region_y >= context.region.height and not sess.term.alt_screen:
            self._scroll(context, sess, 1)
        elif event.mouse_region_y < 0 and sess.view_offset:
            self._scroll(context, sess, -1)
        if sess.selection is not None:
            sess.selection = (sess.selection[0], (g, col))
        self._redraw(context)

    def _mouse_button_event(self, context, event, sess):
        t = event.type
        value = event.value
        term = sess.term
        button = {'LEFTMOUSE': 0, 'MIDDLEMOUSE': 1, 'RIGHTMOUSE': 2}[t]

        # Programs that track the mouse get the clicks (hold Shift to select instead).
        if term.mouse_mode and not event.shift and term.mouse_mode != 9:
            if value == 'PRESS':
                self._mouse_button = button
                self._mouse_report(context, event, sess, button, True)
            elif value == 'RELEASE':
                self._mouse_button = None
                self._mouse_report(context, event, sess, button, False)
            return {'RUNNING_MODAL'}

        if t == 'LEFTMOUSE':
            cell = self._cell(context, event)
            if cell is None:
                return {'RUNNING_MODAL'}
            g, col, _row = cell
            if value == 'PRESS':
                sess.selection = ((g, col), (g, col))
                self._dragging = True
            elif value == 'DOUBLE_CLICK':
                line = term.line_at(g)
                if line is not None:
                    a, b = _word_bounds(line, col)
                    sess.selection = ((g, a), (g, b))
                self._dragging = False
            elif value == 'RELEASE':
                self._dragging = False
                if _selection_normalized(sess.selection) is None:
                    sess.selection = None
            self._redraw(context)
        elif value == 'PRESS':
            if t == 'MIDDLEMOUSE':
                _paste(sess, context.window_manager.clipboard)
            elif t == 'RIGHTMOUSE':
                if self._copy(context, sess):
                    sess.selection = None
                    self._redraw(context)
                else:
                    _paste(sess, context.window_manager.clipboard)
        return {'RUNNING_MODAL'}


class TERMINAL_OT_new(Operator):
    """Start a new terminal and show it in this editor"""
    bl_idname = "terminal.new"
    bl_label = "New Terminal"

    @classmethod
    def poll(cls, context):
        return is_supported() and context.area is not None and context.area.type == 'PROPERTIES'

    def execute(self, context):
        old = session_get(context.area)
        cols, rows = (old.term.cols, old.term.rows) if old else (80, 24)
        session_new(context.area, cols, rows)
        context.area.tag_redraw()
        return {'FINISHED'}


class TERMINAL_OT_restart(Operator):
    """Restart the shell of this terminal (the running program is terminated)"""
    bl_idname = "terminal.restart"
    bl_label = "Restart Terminal"

    @classmethod
    def poll(cls, context):
        return context.area is not None and session_get(context.area) is not None

    def execute(self, context):
        session_get(context.area).restart()
        _timer_ensure()
        context.area.tag_redraw()
        return {'FINISHED'}


class TERMINAL_OT_close(Operator):
    """Close this terminal (the running program is terminated)"""
    bl_idname = "terminal.close"
    bl_label = "Close Terminal"

    @classmethod
    def poll(cls, context):
        return context.area is not None and session_get(context.area) is not None

    def execute(self, context):
        session_remove(session_get(context.area))
        context.area.tag_redraw()
        return {'FINISHED'}


class TERMINAL_OT_cycle(Operator):
    """Show the next/previous terminal in this editor"""
    bl_idname = "terminal.cycle"
    bl_label = "Switch Terminal"

    direction: IntProperty(default=1)

    @classmethod
    def poll(cls, context):
        return context.area is not None and len(_store.sessions) > 1

    def execute(self, context):
        sessions = _store.sessions
        cur = session_get(context.area)
        index = sessions.index(cur) if cur in sessions else 0
        sess = sessions[(index + self.direction) % len(sessions)]
        key = context.area.as_pointer()
        # Swap with the area currently showing it (if any).
        for k, v in list(_store.area_map.items()):
            if v is sess and k != key:
                if cur is not None:
                    _store.area_map[k] = cur
                else:
                    del _store.area_map[k]
        _store.area_map[key] = sess
        sess.term.dirty = True
        for line in sess.term.lines:
            line.cache = None
        _redraw_session(sess, header=True)
        if cur is not None:
            _redraw_session(cur, header=True)
        context.area.tag_redraw()
        return {'FINISHED'}


# -----------------------------------------------------------------------------
# Registration

classes = (
    TERMINAL_OT_focus,
    TERMINAL_OT_new,
    TERMINAL_OT_restart,
    TERMINAL_OT_close,
    TERMINAL_OT_cycle,
)

_draw_handle = None
_keymaps = []


@bpy.app.handlers.persistent
def _load_pre(*_args):
    # Modal handlers are removed when loading a file.
    _store.focus_running = False
    _store.focused_area = 0


def _close_all():
    for sess in list(_store.sessions):
        try:
            sess.close()
        except Exception:
            pass
    _store.sessions.clear()
    _store.area_map.clear()


def register():
    global _draw_handle
    for cls in classes:
        bpy.utils.register_class(cls)

    _store.focus_running = False
    _store.focused_area = 0

    if bpy.app.background:
        return

    _draw_handle = bpy.types.SpaceProperties.draw_handler_add(draw_callback, (), 'WINDOW', 'POST_PIXEL')
    bpy.app.handlers.load_pre.append(_load_pre)

    kc = bpy.context.window_manager.keyconfigs.addon
    if kc is not None:
        km = kc.keymaps.new(name="Property Editor", space_type='PROPERTIES')
        # Focus follows the mouse: entering the terminal (or clicking/typing in it) starts input capture.
        for event_type, value in (
                ('MOUSEMOVE', 'ANY'),
                ('LEFTMOUSE', 'PRESS'),
                ('TEXTINPUT', 'ANY'),
        ):
            kmi = km.keymap_items.new("terminal.focus", event_type, value)
            _keymaps.append((km, kmi))

    if _store.sessions:
        _timer_ensure()

    import atexit
    atexit.unregister(_close_all)
    atexit.register(_close_all)


def unregister():
    global _draw_handle
    if _draw_handle is not None:
        bpy.types.SpaceProperties.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None
    if _load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_load_pre)
    for km, kmi in _keymaps:
        try:
            km.keymap_items.remove(kmi)
        except (ReferenceError, RuntimeError):
            pass
    _keymaps.clear()
    if bpy.app.timers.is_registered(_timer):
        bpy.app.timers.unregister(_timer)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
