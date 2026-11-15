# Copyright (C) 2026 Matthew Correll (Agent Connect modifications)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

"""Add-on test bench (SPEC 36): screenshots, window lists, JS eval, menu and
dialog driving, add-on list/errors/config/enable, and the agent audit log.

Part of Agent Connect, a fork of AnkiConnect by Alex Yatskov (FooSoft
Productions). The pure helpers here (attribution, config diff, log entries,
label matching, JS wrapper) import nothing from Qt or aqt so the headless
suites can test them; Qt is imported inside the functions that need it.
"""

import base64
import datetime
import json
import os
import re
import sys
import threading
import time
import traceback

from . import core

#
# Config keys and limits
#
DEVTOOLS_CONFIG_KEY = 'devTools'      # ships False: UI-driving actions refuse until flipped
AGENT_LOG_CONFIG_KEY = 'agentLog'     # ships True: append-only audit trail of writes
DEFAULT_DEVTOOLS = False
DEFAULT_AGENT_LOG = True

# actions refused while devTools is off (addonConfig only when 'set' is given)
GATED_ACTIONS = ('guiWebEval', 'guiMenuAction', 'guiDialogAction', 'addonConfig',
                 'addonSetEnabled')

USER_FILES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'user_files')
SCREENSHOT_DIR_NAME = 'screenshots'
SCREENSHOT_KEEP = 50                  # default folder keeps the newest 50 shots
AGENT_LOG_FILE = 'agent_log.jsonl'
AGENT_LOG_OLD_FILE = 'agent_log.1.jsonl'
AGENT_LOG_MAX_BYTES = 5 * 1024 * 1024
AGENT_LOG_LIMIT_MAX = 500
ERROR_RING_SIZE = 200
ERROR_LIMIT_MAX = 200
ERROR_MESSAGE_CAP = 500
ERROR_TRACEBACK_CAP = 4000
WEB_EVAL_TIMEOUT_MAX_MS = 10000
WEB_EVAL_JS_CAP = 100000
WEB_EVAL_RESULT_CAP = 200000          # chars of JSON; bigger values come back as a preview
WEB_EVAL_PREVIEW = 4000
WINDOWS_CAP = 50
LIST_SAMPLE_CAP = 100
WEB_TARGETS = ('reviewer', 'deckBrowser', 'overview', 'editor', 'bottomBar', 'toolbar')
STATE_OF_TARGET = {'reviewer': 'review', 'deckBrowser': 'deckBrowser', 'overview': 'overview'}
SELF_FOLDERS = ('connect_plus', 'agent_connect')

#
# Agent log: which successful requests are writes. Derived from the upstream
# action list (every action that changes the collection, the media folder, a
# file on disk, the profile, or Anki's UI state in a way that persists) plus
# every Agent Connect write. Read-only actions and dry runs are never logged.
#
AGENT_LOG_UPSTREAM_WRITES = frozenset((
    'loadProfile', 'sync', 'createDeck', 'changeDeck', 'deleteDecks',
    'saveDeckConfig', 'setDeckConfigId', 'cloneDeckConfigId', 'removeDeckConfigId',
    'storeMediaFile', 'deleteMediaFile', 'addNote', 'addNotes', 'updateNoteFields',
    'updateNote', 'updateNoteModel', 'updateNoteTags', 'addTags', 'removeTags',
    'clearUnusedTags', 'replaceTags', 'replaceTagsInAllNotes', 'setEaseFactors',
    'setSpecificValueOfCard', 'suspend', 'unsuspend', 'createModel',
    'updateModelTemplates', 'updateModelStyling', 'findAndReplaceInModels',
    'modelTemplateRename', 'modelTemplateReposition', 'modelTemplateAdd',
    'modelTemplateRemove', 'modelFieldRename', 'modelFieldReposition', 'modelFieldAdd',
    'modelFieldRemove', 'modelFieldSetFont', 'modelFieldSetFontSize',
    'modelFieldSetDescription', 'forgetCards', 'relearnCards', 'answerCards',
    'setDueDate', 'insertReviews', 'deleteNotes', 'removeEmptyNotes', 'guiAnswerCard',
    'guiUndo', 'guiCheckDatabase', 'guiExitAnki', 'importPackage', 'exportPackage',
))
AGENT_LOG_PLUS_WRITES = frozenset((
    'bulkAddNotes', 'bulkUpdateNoteFields', 'bulkAddTags', 'addImageOcclusionNote',
    'updateImageOcclusionNote', 'cropImage', 'cropImageOcclusionImage',
    'storeMediaFilesBulk', 'bulkSuspend', 'bulkSetDueDate', 'bulkReplaceInFields',
    'renameDeck', 'bulkSetFlag', 'renameTag', 'emptyFilteredDeck', 'createFilteredDeck',
    'rebuildFilteredDeck', 'deleteEmptyCards', 'createBackup', 'exportDeckApkg',
    'syncNow', 'ankihubSuggestNoteUpdate', 'ankihubSuggestNewNote',
    'ankihubStageOptionalTagSuggestion', 'firstAidPick', 'restartAnki',
    'guiWebEval', 'guiMenuAction', 'guiDialogAction', 'addonConfig', 'addonSetEnabled',
    # doctor (SPEC 37) and tuning (SPEC 38) writes
    'findDuplicateNotes', 'checkDatabase', 'checkMedia', 'trashUnusedMedia',
    'restoreTrashedMedia', 'updateDeckPreset', 'assignDeckPreset', 'createDeckPreset',
    'fsrsOptimize', 'fsrsSimulate', 'changeNoteType',
))
# Agent Connect actions with a 'preserves' entry that are NOT logged, and why
# (a lockstep test holds PLUS_ACTION_PRESERVES == logged + these)
AGENT_LOG_NOT_LOGGED = {
    'firstAidStatus': 'writes only its own page-text cache',
    'firstAidFind': 'writes only its own page-text cache',
    'guiScreenshot': 'writes only a PNG file the caller asked for',
    'guiWindows': 'read-only', 'addonList': 'read-only', 'addonErrors': 'read-only',
    'agentLog': 'read-only',
}
AGENT_LOG_ACTIONS = AGENT_LOG_UPSTREAM_WRITES | AGENT_LOG_PLUS_WRITES
# results whose numbers may come from page content: log keys only, no counts
AGENT_LOG_NO_COUNTS = frozenset(('guiWebEval',))


def should_log(action, params):
    """True when a SUCCESSFUL request for action should be audit-logged."""
    if action not in AGENT_LOG_ACTIONS:
        return False
    if not isinstance(params, dict):
        params = {}
    if params.get('dryRun') is True:
        return False
    if action == 'addonConfig' and params.get('set') is None:
        return False  # a config read
    if action == 'findDuplicateNotes' and params.get('tagDuplicates') is not True:
        return False  # a report; only tagging writes
    if action == 'fsrsOptimize' and params.get('apply') is not True:
        return False  # computes only; apply=true writes params
    return True


def agent_log_entry(action, params, result, now_ms=None):
    """One audit line. PRIVACY: param KEYS only, never values; from the result
    only integers and the sizes of lists/maps, plus the undo entry name."""
    entry = {'ts': int(time.time() * 1000) if now_ms is None else now_ms,
             'action': action,
             'paramKeys': sorted(str(k) for k in params) if isinstance(params, dict) else []}
    counts = {}
    if action not in AGENT_LOG_NO_COUNTS:
        if isinstance(result, dict):
            for key, value in result.items():
                if isinstance(value, bool):
                    continue
                if isinstance(value, int):
                    counts[str(key)] = value
                elif isinstance(value, (list, dict)):
                    counts[str(key)] = len(value)
            undo = result.get('undoEntry')
            if isinstance(undo, str):
                # a caller's undoLabel is free text (it could hold a search
                # or card text): log the default labels, never custom ones
                custom = isinstance(params, dict) and params.get('undoLabel')
                entry['undoEntry'] = (core.UNDO_LABEL_PREFIX + '(custom label)'
                                      if custom else undo)
        elif isinstance(result, list):
            counts['items'] = len(result)
    entry['counts'] = counts
    return entry


class AgentLog:
    """Append-only JSONL audit log with one rotated backup (~5 MB each)."""

    def __init__(self, folder, max_bytes=AGENT_LOG_MAX_BYTES):
        self.folder = folder
        self.max_bytes = max_bytes
        self.lock = threading.Lock()

    @property
    def path(self):
        return os.path.join(self.folder, AGENT_LOG_FILE)

    @property
    def old_path(self):
        return os.path.join(self.folder, AGENT_LOG_OLD_FILE)

    def append(self, entry):
        line = json.dumps(entry, sort_keys=True, separators=(',', ':')) + '\n'
        with self.lock:
            os.makedirs(self.folder, exist_ok=True)
            try:
                size = os.path.getsize(self.path)
            except OSError:
                size = 0
            if size and size + len(line) > self.max_bytes:
                os.replace(self.path, self.old_path)
            with open(self.path, 'a', encoding='utf-8') as fh:
                fh.write(line)

    def read(self, limit=50, since_ms=None):
        """(entries newest first, total matching)."""
        rows = []
        with self.lock:
            for path in (self.old_path, self.path):
                try:
                    with open(path, encoding='utf-8') as fh:
                        for line in fh:
                            try:
                                row = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(row, dict) and (
                                    since_ms is None or row.get('ts', 0) >= since_ms):
                                rows.append(row)
                except OSError:
                    continue
        rows.reverse()
        return rows[:limit], len(rows)


#
# Error capture (addonErrors)
#
_ADDON_FRAME_RE = re.compile(r'addons21[/\\]([^/\\]+)[/\\]')


def attribute_addon(tb_text, aliases=None):
    """The add-on folder owning the INNERMOST add-on frame of a formatted
    traceback, or None (Anki itself). aliases maps extra path prefixes
    (symlinked dev installs, realpaths) to folder names."""
    best = None
    best_pos = -1
    for match in _ADDON_FRAME_RE.finditer(tb_text):
        if match.start() > best_pos:
            best, best_pos = match.group(1), match.start()
    for prefix, folder in (aliases or {}).items():
        if not prefix:
            continue
        pos = tb_text.rfind(prefix.rstrip('/\\') + os.sep)
        if pos > best_pos:
            best, best_pos = folder, pos
    return best


def _cap(text, cap, keep='head'):
    text = text if isinstance(text, str) else str(text)
    if len(text) <= cap:
        return text
    return (text[:cap] + '…') if keep == 'head' else ('…' + text[-cap:])


class ErrorCapture:
    """Ring buffer of uncaught exceptions. Wraps sys.excepthook (what PyQt and
    Anki's own error handler use for exceptions escaping Qt slots, hooks and
    timers) and threading.excepthook, ALWAYS chaining to the previous hook so
    Anki's normal error dialog still appears."""

    def __init__(self, size=ERROR_RING_SIZE, aliases_fn=None):
        self.size = size
        self.aliases_fn = aliases_fn
        self.records = []
        self.dropped = 0
        self.lock = threading.Lock()
        self.prev_excepthook = None
        self.prev_thread_hook = None
        self.installed = False

    def record(self, etype, value, tb, source='excepthook', now_ms=None):
        try:
            text = ''.join(traceback.format_exception(etype, value, tb))
            try:
                aliases = self.aliases_fn() if self.aliases_fn else None
            except Exception:
                aliases = None
            row = {'ts': int(time.time() * 1000) if now_ms is None else now_ms,
                   'addon': attribute_addon(text, aliases),
                   'type': getattr(etype, '__name__', str(etype)),
                   'message': _cap(str(value), ERROR_MESSAGE_CAP),
                   'traceback': _cap(text, ERROR_TRACEBACK_CAP, keep='tail'),
                   'source': source}
            with self.lock:
                self.records.append(row)
                if len(self.records) > self.size:
                    self.dropped += len(self.records) - self.size
                    del self.records[:len(self.records) - self.size]
        except Exception:
            pass  # recording must never make an error worse

    def _excepthook(self, etype, value, tb):
        self.record(etype, value, tb)
        prev = self.prev_excepthook or sys.__excepthook__
        prev(etype, value, tb)

    def _thread_hook(self, args):
        self.record(args.exc_type, args.exc_value, args.exc_traceback, source='thread')
        prev = self.prev_thread_hook or threading.__excepthook__
        prev(args)

    def install(self):
        if self.installed:
            return
        self.prev_excepthook = sys.excepthook
        sys.excepthook = self._excepthook
        self.prev_thread_hook = threading.excepthook
        threading.excepthook = self._thread_hook
        self.installed = True

    def hooked(self):
        """Is our hook still the one Python calls (another add-on may replace it)?"""
        return self.installed and sys.excepthook == self._excepthook

    def read(self, since_ms=None, limit=20, clear=False):
        with self.lock:
            rows = [r for r in self.records if since_ms is None or r['ts'] >= since_ms]
            if clear:
                self.records = []
                self.dropped = 0
        rows.reverse()
        return rows[:limit], len(rows)


CAPTURE = ErrorCapture()
AGENT_LOG = AgentLog(USER_FILES)

#
# Gating, params
#


def gate(enabled, action):
    """Refuse a devTools action while the config key is off."""
    if enabled is not True:
        raise core.PlusError(
            'dev_tools_disabled',
            "{} needs config key '{}' set to true (Tools > Add-ons > Agent Connect > Config, "
            "then restart Anki). It ships off because it lets anything that can reach this "
            "port drive Anki's windows; set 'apiKey' too.".format(action, DEVTOOLS_CONFIG_KEY))


def check_bool(value, name):
    if not isinstance(value, bool):
        raise core.PlusError('invalid_param', 'invalid parameter: {}: boolean required'.format(name))
    return value


def check_str(value, name, allow_empty=False):
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise core.PlusError('invalid_param',
                             'invalid parameter: {}: non-empty string required'.format(name))
    return value


def check_int(value, name, lo, hi, default=None):
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise core.PlusError('invalid_param', 'invalid parameter: {}: integer {}..{} required'
                             .format(name, lo, hi))
    return value


def check_since(value):
    if value is None:
        return None
    return check_int(value, 'sinceMs', 0, 2 ** 53)


def normalize_label(text):
    """Visible label of a menu item / button: '&' mnemonics stripped ('&&' is a
    literal '&'), shortcut after a tab dropped, trailing '...'/'…' dropped,
    whitespace collapsed, case-folded."""
    text = (text or '').split('\t', 1)[0]
    text = text.replace('&&', '\0').replace('&', '').replace('\0', '&')
    text = re.sub(r'(\.\.\.|…)\s*$', '', text)
    return ' '.join(text.split()).casefold()


def display_label(text):
    text = (text or '').split('\t', 1)[0]
    return ' '.join(text.replace('&&', '\0').replace('&', '').replace('\0', '&').split())


def match_menu_path(path, items):
    """items: [(tuple_of_display_labels, payload)]. Returns the payload whose
    normalized label path equals path ('Tools/Check Database')."""
    wanted = tuple(normalize_label(p) for p in path.split('/') if p.strip())
    if not wanted:
        return None
    for labels, payload in items:
        if tuple(normalize_label(x) for x in labels) == wanted:
            return payload
    return None


def match_button(wanted, labels):
    """Index of the button whose normalized label equals wanted, else of the
    single label containing it; None when absent or ambiguous."""
    key = normalize_label(wanted)
    norm = [normalize_label(x) for x in labels]
    exact = [i for i, x in enumerate(norm) if x == key]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    partial = [i for i, x in enumerate(norm) if key and key in x]
    return partial[0] if len(partial) == 1 else None


def capped(items, cap=LIST_SAMPLE_CAP):
    return list(items)[:cap]


def config_change(folder, shipped, stored, changes, allow_new_keys=False):
    """Validate and apply a config 'set'. shipped = the add-on's config.json
    (None when it ships none), stored = the user's SAVED keys (meta.json).
    Returns (new_stored, merged_after, diff)."""
    if not isinstance(changes, dict) or not changes:
        raise core.PlusError('invalid_param',
                             'invalid parameter: set: non-empty object required')
    if shipped is None:
        raise core.PlusError('validation_error',
                             'add-on {} ships no config.json, so it has no config to set'
                             .format(folder))
    stored = dict(stored) if isinstance(stored, dict) else {}
    unknown = sorted(k for k in changes if k not in shipped)
    if unknown and not allow_new_keys:
        raise core.PlusError(
            'invalid_param',
            'invalid parameter: set: key(s) not in {}\'s shipped config.json: {} (it ships: {}). '
            'Pass allowNewKeys=true to add them anyway.'.format(
                folder, ', '.join(unknown), ', '.join(sorted(shipped)[:40])))
    merged = dict(shipped)
    merged.update(stored)
    diff = []
    new_stored = dict(stored)
    for key in sorted(changes):
        value = changes[key]
        before = merged.get(key)
        if key in merged and json.dumps(before, sort_keys=True) == json.dumps(value, sort_keys=True):
            continue
        diff.append({'key': key, 'before': before, 'after': value, 'new': key not in merged})
        new_stored[key] = value
    after = dict(merged)
    after.update(new_stored)
    return new_stored, after, diff


#
# Web eval: the JS wrapper. The caller's source is passed as a JSON string to
# eval(), so a statement list works (the last expression is the value) and no
# quoting can break out. Promises are awaited by polling a per-call slot.
#
_EVAL_TEMPLATE = r"""(function(){
var __acSer=function(v){try{return JSON.stringify({ok:true,value:(v===undefined?null:v)});}
catch(e){return JSON.stringify({ok:true,value:String(v),note:'not JSON-serializable; String(value) returned'});}};
var __acErr=function(e){return JSON.stringify({ok:false,error:String(e),stack:String((e&&e.stack)||'')});};
var __v;try{__v=(0,eval)(%(src)s);}catch(e){return __acErr(e);}
if(__v&&typeof __v.then==='function'){var s=(window.__agentConnectEval=window.__agentConnectEval||{});
s[%(token)s]={done:false};__v.then(function(r){s[%(token)s]={done:true,json:__acSer(r)};},
function(e){s[%(token)s]={done:true,json:__acErr(e)};});return JSON.stringify({pending:true});}
return __acSer(__v);})()"""
_POLL_TEMPLATE = r"""(function(){var s=window.__agentConnectEval||{};var r=s[%(token)s];
if(!r||!r.done){return null;}delete s[%(token)s];return r.json;})()"""


def eval_js(src, token):
    return _EVAL_TEMPLATE % {'src': json.dumps(src), 'token': json.dumps(token)}


def poll_js(token):
    return _POLL_TEMPLATE % {'token': json.dumps(token)}


def decode_eval_result(raw):
    """The JSON string the wrapper returned -> the action's result dict."""
    if not isinstance(raw, str):
        return {'ok': False, 'error': 'the page returned no result (it may have navigated away)'}
    if len(raw) > WEB_EVAL_RESULT_CAP:
        return {'ok': True, 'value': None, 'truncated': True, 'totalChars': len(raw),
                'preview': raw[:WEB_EVAL_PREVIEW]}
    try:
        out = json.loads(raw)
    except ValueError:
        return {'ok': False, 'error': 'unparseable result from the page'}
    if isinstance(out, dict) and 'stack' in out:
        out['stack'] = _cap(out['stack'], 2000)
    return out


#
# Qt-side helpers (imported lazily: this module must stay importable headless)
#


def _qt():
    from aqt import qt
    return qt


def visible_windows(app=None):
    qt = _qt()
    app = app or qt.QApplication.instance()
    return [w for w in app.topLevelWidgets() if w.isVisible()]


def window_info(widget, mw):
    g = widget.geometry()
    info = {'title': widget.windowTitle(), 'className': type(widget).__name__,
            'objectName': widget.objectName(), 'modal': bool(widget.isModal()),
            'active': bool(widget.isActiveWindow()), 'isMain': widget is mw,
            'geometry': [g.x(), g.y(), g.width(), g.height()]}
    text = getattr(widget, 'text', None)
    if callable(text):
        # message boxes and Anki's tooltip() labels: the text is the message
        # (macOS message boxes carry no title)
        try:
            info['text'] = _cap(re.sub(r'<[^>]+>', ' ', str(text())).strip(), 200)
        except Exception:
            pass
    return info


def _window_text(widget):
    text = getattr(widget, 'text', None)
    try:
        return str(text()) if callable(text) else ''
    except Exception:
        return ''


def find_windows(title, mw, include_main=True):
    """Visible windows whose title contains `title` (case-insensitive); else
    whose class name equals it ('QMessageBox'); else whose message text
    contains it (title-less message boxes and tooltips)."""
    key = title.casefold()
    pool = [w for w in visible_windows() if include_main or w is not mw]
    for test in (lambda w: key in (w.windowTitle() or '').casefold(),
                 lambda w: type(w).__name__.casefold() == key,
                 lambda w: key in _window_text(w).casefold()):
        found = [w for w in pool if test(w)]
        if found:
            return found
    return []


def active_window(mw):
    qt = _qt()
    app = qt.QApplication.instance()
    for w in (app.activeModalWidget(), app.activePopupWidget(), app.activeWindow()):
        if w is not None and w.isVisible():
            return w.window()
    others = [w for w in visible_windows() if w is not mw]
    return others[-1] if others else mw


def overlay_windows(widget, main=None):
    """Other visible top-level windows over widget's area (an add-on's
    frameless overlay, tooltips, dialogs), painted last-on-top. The main
    window and widget's own parents sit BELOW it, so they are never painted
    over it (a dialog shot would otherwise be covered by Anki's window)."""
    qt = _qt()
    origin = widget.mapToGlobal(qt.QPoint(0, 0))
    area = qt.QRect(origin, widget.size())
    below = set()
    parent = widget.parentWidget()
    while parent is not None:
        below.add(id(parent.window()))
        parent = parent.window().parentWidget()
    if main is not None and main is not widget:
        below.add(id(main))
    out = []
    for w in visible_windows():
        if w is widget or id(w) in below:
            continue
        rect = qt.QRect(w.mapToGlobal(qt.QPoint(0, 0)), w.size())
        if area.intersects(rect):
            out.append(w)
    # plain windows first, dialogs next, tooltip/popup windows last
    def rank(w):
        kind = w.windowType()
        if kind in (qt.Qt.WindowType.ToolTip, qt.Qt.WindowType.Popup):
            return 2
        return 1 if isinstance(w, qt.QDialog) else 0
    return sorted(out, key=rank)


def grab_png(widget, max_width=None, overlays=()):
    """(png_bytes, width, height). QWidget.grab() paints the widget offscreen,
    so it needs no screen-recording permission and works under the offscreen
    platform plugin. overlays are painted on top at their screen offsets, as a
    real screenshot would show them."""
    qt = _qt()
    # a dialog shown a moment ago may not have laid out yet: run pending
    # layout/polish events only (no timers, no sockets), then paint
    for w in (widget,) + tuple(overlays):
        w.ensurePolished()
    qt.QApplication.sendPostedEvents(None, qt.QEvent.Type.LayoutRequest.value)
    qt.QApplication.sendPostedEvents(None, qt.QEvent.Type.Polish.value)
    pix = widget.grab()
    if overlays:
        origin = widget.mapToGlobal(qt.QPoint(0, 0))
        painter = qt.QPainter(pix)
        try:
            for w in overlays:
                pos = w.mapToGlobal(qt.QPoint(0, 0)) - origin
                painter.drawPixmap(pos, w.grab())
        finally:
            painter.end()
    if max_width and pix.width() > max_width:
        pix = pix.scaledToWidth(max_width, qt.Qt.TransformationMode.SmoothTransformation)
    buf = qt.QBuffer()
    buf.open(qt.QIODevice.OpenModeFlag.WriteOnly)
    pix.save(buf, 'PNG')
    return bytes(buf.data()), pix.width(), pix.height()


def default_screenshot_path():
    folder = os.path.join(USER_FILES, SCREENSHOT_DIR_NAME)
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')[:-3]
    return os.path.join(folder, 'shot-{}.png'.format(stamp))


def prune_screenshots(keep=SCREENSHOT_KEEP):
    folder = os.path.join(USER_FILES, SCREENSHOT_DIR_NAME)
    try:
        shots = sorted(n for n in os.listdir(folder) if n.startswith('shot-') and n.endswith('.png'))
    except OSError:
        return
    for name in shots[:-keep]:
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass


def check_screenshot_path(path):
    path = os.path.expanduser(check_str(path, 'path'))
    if not os.path.isabs(path) or not path.lower().endswith('.png'):
        raise core.PlusError('invalid_param',
                             'invalid parameter: path: absolute path ending in .png required')
    if not os.path.isdir(os.path.dirname(path)):
        raise core.PlusError('not_found', 'folder does not exist: {}'.format(os.path.dirname(path)))
    return path


def menu_items(menubar):
    """[(labels_tuple, QAction)] for every leaf action under the menubar."""
    out = []

    def walk(menu, prefix):
        for action in menu.actions():
            if action.isSeparator():
                continue
            label = display_label(action.text())
            sub = action.menu()
            if sub is not None:
                walk(sub, prefix + (label,))
            elif label:
                out.append((prefix + (label,), action))

    for action in menubar.actions():
        sub = action.menu()
        if sub is not None:
            walk(sub, (display_label(action.text()),))
    return out


def dialog_buttons(widget):
    qt = _qt()
    return [b for b in widget.findChildren(qt.QAbstractButton)
            if b.isVisible() and display_label(b.text())]


def web_target(mw, target):
    """(AnkiWebView, windowTitle) for a guiWebEval target, or a coded error."""
    if target not in WEB_TARGETS:
        raise core.PlusError('invalid_param', 'invalid parameter: target: one of {} required'
                             .format(', '.join(WEB_TARGETS)))
    if target in STATE_OF_TARGET:
        if mw.state != STATE_OF_TARGET[target]:
            raise core.PlusError('validation_error', '{} is not showing (Anki is on {}); open it '
                                 'first, e.g. guiDeckReview / guiDeckOverview / guiDeckBrowser'
                                 .format(target, mw.state))
        return mw.web, mw.windowTitle()
    if target == 'bottomBar':
        return mw.bottomWeb, mw.windowTitle()
    if target == 'toolbar':
        return mw.toolbar.web, mw.windowTitle()
    import aqt
    for name in ('EditCurrent', 'AddCards', 'Browser'):
        entry = aqt.dialogs._dialogs.get(name)
        inst = entry[1] if entry else None
        editor = getattr(inst, 'editor', None) if inst is not None else None
        web = getattr(editor, 'web', None)
        if web is not None and inst.isVisible():
            return web, inst.windowTitle()
    raise core.PlusError('validation_error', 'no editor is open (open Add, Edit or the Browser '
                         'with a note selected first)')


def run_js(web, src, timeout_ms):
    """Evaluate src in web's page and wait, in a short nested event loop with a
    hard deadline, for the JSON result. Returns the decoded result dict."""
    qt = _qt()
    token = 'ac{}'.format(int(time.time() * 1e6))
    deadline = time.monotonic() + timeout_ms / 1000.0
    box = {}

    def wait_for(key):
        loop = qt.QEventLoop()
        remaining = max(1, int((deadline - time.monotonic()) * 1000))
        timer = qt.QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        timer.start(remaining)
        box['loop'] = loop
        if key not in box:
            loop.exec(qt.QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        timer.stop()
        box.pop('loop', None)
        return box.pop(key, None)

    def callback(key):
        def cb(value):
            box[key] = value if value is not None else ''
            loop = box.get('loop')
            if loop is not None:
                loop.quit()
        return cb

    web.evalWithCallback(eval_js(src, token), callback('first'))
    raw = wait_for('first')
    if raw is None:
        raise core.PlusError('timeout', 'the page did not answer within {} ms'.format(timeout_ms))
    out = decode_eval_result(raw or None)
    while isinstance(out, dict) and out.get('pending'):
        if time.monotonic() >= deadline:
            raise core.PlusError('timeout', 'the promise did not settle within {} ms'
                                 .format(timeout_ms))
        pause = qt.QEventLoop()
        qt.QTimer.singleShot(50, pause.quit)
        pause.exec(qt.QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        web.evalWithCallback(poll_js(token), callback('poll'))
        polled = wait_for('poll')
        if polled is None and time.monotonic() >= deadline:
            raise core.PlusError('timeout', 'the promise did not settle within {} ms'
                                 .format(timeout_ms))
        if polled:
            out = decode_eval_result(polled)
    return out


def addon_modified_ms(path, cap=2000):
    """Newest mtime (ms) of an add-on's own files (user_files, __pycache__ and
    meta.json skipped; at most `cap` files looked at)."""
    newest, seen = 0, 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in ('user_files', '__pycache__', '.git')]
        for name in files:
            if name == 'meta.json':
                continue
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, name)))
            except OSError:
                pass
            seen += 1
            if seen >= cap:
                return int(newest * 1000)
    return int(newest * 1000)


def addon_version(path, meta):
    if isinstance(meta.get('human_version'), str) and meta['human_version']:
        return meta['human_version']
    try:
        with open(os.path.join(path, 'manifest.json'), encoding='utf-8') as fh:
            manifest = json.load(fh)
        for key in ('human_version', 'version'):
            if isinstance(manifest.get(key), (str, int, float)):
                return str(manifest[key])
    except (OSError, ValueError):
        pass
    return None


# addonConfig reads with devTools off (rev 24 review): another add-on's
# config can hold API keys and tokens; their values are masked unless the
# user turned devTools on.
_SECRET_KEY = re.compile(r'key|token|secret|passw|auth|cookie|session|credential',
                         re.IGNORECASE)
REDACTED = '<redacted: turn on devTools to read>'


def redact_secrets(value, path=''):
    """Copy of value with secret-looking keys' non-empty values masked;
    returns (copy, [dotted paths masked])."""
    masked = []
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            here = '{}.{}'.format(path, key) if path else str(key)
            if _SECRET_KEY.search(str(key)) and item not in (None, '', [], {}) \
                    and not isinstance(item, bool):
                out[key] = REDACTED
                masked.append(here)
            else:
                out[key], inner = redact_secrets(item, here)
                masked.extend(inner)
        return out, masked
    if isinstance(value, list):
        out = []
        for i, item in enumerate(value):
            item, inner = redact_secrets(item, '{}[{}]'.format(path, i))
            out.append(item)
            masked.extend(inner)
        return out, masked
    return value, masked
