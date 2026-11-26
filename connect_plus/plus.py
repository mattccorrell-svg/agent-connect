# Copyright 2016-2021 Alex Yatskov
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

import base64
import difflib
import functools
import importlib
import inspect
import json
import os
import re
import subprocess
import sys
import time
import uuid

import anki.collection
import anki.errors
import anki.notes
import aqt.gui_hooks

from . import core, firstaid, mechanic, tuning, util
from . import devtools  # test bench (rev 24, SPEC 36)


def _signature_string(method):
    """Render a bound wrapper's signature as a JSON-flavored one-liner for
    plusInfo's actionDocs, e.g. "notes, atomic=true, dryRun=false" (bound
    methods already exclude self)."""
    parts = []
    for param in inspect.signature(method).parameters.values():
        if param.default is inspect.Parameter.empty:
            parts.append(param.name)
        else:
            try:
                default = json.dumps(param.default)
            except (TypeError, ValueError):
                default = repr(param.default)
            parts.append('{}={}'.format(param.name, default))
    return ', '.join(parts)


def _resolve_suspension_config(config_key, documented_default):
    """(value, source) for a SPEC 27 config key when the caller said nothing.

    The config-fallback ladder of _resolve_suspension_param, split out so
    plusInfo's effectiveConfig (SPEC 31.3) reports — through this same code,
    by construction — the value the next parameterless write will use.

    value: read config.json through the same util.setting() accessor
    webBindPort uses. util.setting already falls back to util.DEFAULT_CONFIG
    when the key is missing, so an OLDER config.json that predates these keys
    still resolves to the documented default. The except branch covers the
    other ways that read can fail (no aqt.mw yet — headless —, an unreadable
    config), and a hand-edited non-boolean value falls back too — a config
    typo must not fail a write action; the fallback is documented in SPEC 27
    / config.md rather than being a silent surprise.

    source: 'user_config' ONLY when the user's SAVED config — meta.json's
    'config' dict, probed via addonManager.addonMeta — carries the key with
    a usable boolean. Deliberately NOT addonManager.getConfig: getConfig
    returns the SHIPPED config.json defaults with the user's meta.json keys
    merged over them (aqt 25.09.4 aqt/addons.py), and this add-on ships both
    SPEC 27 keys in config.json, so a merged-view probe would see a boolean
    for every key on every intact install and claim 'user_config'
    unconditionally (the round-5 review's blocker). Everything else is
    'shipped_default': key absent from the user store (util.setting then
    answers the shipped value — config.json's, or util.DEFAULT_CONFIG for an
    older config.json — not a user choice), config unreadable, no aqt.mw
    (headless: the value reported is the shipped default, which a lockstep
    test holds equal to the core constant), or a non-boolean typo, which the
    value resolution above deliberately ignored. Honest caveat (SPEC 31.3):
    saving Anki's add-on config dialog writes the ENTIRE merged dict into
    meta.json (writeConfig), so after any dialog save both keys are
    genuinely user-stored and report 'user_config' from then on.
    """
    try:
        configured = util.setting(config_key)
    except Exception:
        return documented_default, 'shipped_default'
    if not isinstance(configured, bool):
        return documented_default, 'shipped_default'
    try:
        manager = util.aqt.mw.addonManager
        stored = manager.addonMeta(
            manager.addonFromModule(util.__name__)).get('config')
    except Exception:
        stored = None
    if isinstance(stored, dict) and isinstance(stored.get(config_key), bool):
        return configured, 'user_config'
    return configured, 'shipped_default'


def _effective_config_entry(config_key, documented_default):
    """One plusInfo effectiveConfig row (SPEC 31.3): {value, source}."""
    value, source = _resolve_suspension_config(config_key, documented_default)
    return {'value': value, 'source': source}


def _resolve_suspension_param(value, config_key, documented_default):
    """Resolve a SPEC 27 suspension-control parameter to a concrete value.

    Precedence: an explicit parameter ALWAYS wins over config, and config wins
    over the documented default. A non-None value is passed through untouched
    — including a bad one (say the string "yes"), so core raises the normal
    [invalid_param] instead of this layer silently swallowing it. None means
    "nothing said by the caller": defer to _resolve_suspension_config — the
    same ladder plusInfo's effectiveConfig reports, so the report and the
    writes cannot drift.
    """
    if value is not None:
        return value
    return _resolve_suspension_config(config_key, documented_default)[0]


#
# Argument-binding TypeError -> house format (SPEC 25.3, revision 13; round-3
# field feedback ASK 11b). CPython renders these with the bound method's
# __qualname__, which put this add-on's internal class name on the wire
# ("PlusMixin.renderCard() missing 1 required positional argument: 'cardIds'")
# right beside house-format messages like "invalid parameter: field: string
# required". Strip the qualifier, unquote the argument names.
#
_ARITY_QUALNAME_RE = re.compile(r'^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\.(\w+\(\))')
_ARITY_MISSING_RE = re.compile(
    r'^(\w+\(\)) missing \d+ required (?:positional|keyword-only) arguments?: (.+)$')
_ARITY_UNEXPECTED_RE = re.compile(
    r"^(\w+\(\)) got an unexpected keyword argument '([^']*)'$")
_ARITY_NAME_RE = re.compile(r"'([^']*)'")


def _normalize_arity_message(message):
    """House-format an argument-binding TypeError message.

    Recognized forms collapse to '<action>() missing required argument(s): a, b'
    and '<action>() unexpected keyword argument: b'. Anything unrecognized is
    returned with only the leading class qualifier removed, so no message ever
    keeps the internal class name.
    """
    message = _ARITY_QUALNAME_RE.sub(r'\1', message, count=1)
    match = _ARITY_MISSING_RE.match(message)
    if match:
        names = _ARITY_NAME_RE.findall(match.group(2))
        if names:
            return '{} missing required argument{}: {}'.format(
                match.group(1), '' if len(names) == 1 else 's', ', '.join(names))
    match = _ARITY_UNEXPECTED_RE.match(message)
    if match:
        return '{} unexpected keyword argument: {}'.format(
            match.group(1), match.group(2))
    return message


def plus_api(guard_sync=True):
    """@util.api() plus the SPEC 25 stable-error-code guarantee.

    Wraps the action so every exception leaving it is a core.PlusError whose
    str() is '[code] message'. core/plus raise PlusError directly with the
    right code; anything else is unexpected and leaves as '[internal] ' with
    the original message body unchanged, except two recognized boundaries:
    upstream self.collection()'s 'collection is not available' maps to
    [collection_unavailable] (retryable — open a profile), and a TypeError
    from the dispatch splat failing to bind the request's params to the
    action's real signature (unexpected/missing argument) maps to
    [invalid_param] — that one is a caller mistake, not an add-on bug.

    functools.wraps keeps the wrapped signature reachable (__wrapped__), so
    plusInfo's actionDocs still reflect the real parameter list.

    self is declared positional-only so a request whose params object carries
    a "self" key cannot fail bound-method binding BEFORE this wrapper runs
    (which would let the raw TypeError escape unprefixed); it lands in
    **kwargs instead, and the binding failure moves to the inner func(...)
    call, where the tb_next-is-None branch maps it to [invalid_param]. Those
    binding messages are house-formatted by _normalize_arity_message so the
    internal class name never reaches the wire (SPEC 25.3).

    guard_sync (SPEC 25.2, revision 13) adds the sync guard: while a syncNow
    job is in state 'syncing' the backend holds the collection mutex for the
    whole sync_collection call, so any collection touch here would block the
    Qt main thread — and with it this HTTP server — until the sync finished.
    Guarded actions refuse with the retryable [sync_in_progress] instead of
    blocking. This is what makes sync_in_progress genuinely REACHABLE rather
    than a reserved code. Pass guard_sync=False for the four actions that must
    never be refused: syncStatus and syncNow are how a caller observes and
    drives the sync (guarding them would make the state unobservable and
    would break syncNow's documented {started: false, reason:
    'already_syncing'} contract), and plusInfo/ankihubStatus touch no
    collection at all. 'media_syncing' is deliberately NOT guarded — by then
    sync_collection has returned and the collection mutex is free, exactly as
    in stock Anki, where reviewing during a media sync is normal.
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(self, /, *args, **kwargs):
            if guard_sync:
                # read-only probe: never creates the lazy job slot
                job = getattr(self, '_plusSyncJobState', None)
                if job is not None and job.get('state') == 'syncing':
                    # LIVENESS (round-3 review): [sync_in_progress] is
                    # documented RETRYABLE, so 'syncing' must be a state the
                    # add-on can always leave. _plusSyncDone guarantees that
                    # under try/finally; this is the backstop for a
                    # completion callback that never arrives at all. Reaping
                    # (not just ignoring) keeps the guard, syncNow and
                    # syncStatus reading the SAME state, so the documented
                    # recovery loop terminates.
                    if not _reap_stale_sync_job(job):
                        raise core.PlusError('sync_in_progress',
                                             core.SYNC_IN_PROGRESS_MESSAGE)
            try:
                return func(self, *args, **kwargs)
            except core.PlusError:
                raise
            except TypeError as e:
                if e.__traceback__ is not None and e.__traceback__.tb_next is None:
                    # raised AT our call expression (no deeper frame): the
                    # params failed to bind — unexpected keyword / missing
                    # required argument from the JSON request
                    raise core.PlusError(
                        'invalid_param', _normalize_arity_message(str(e))) from None
                raise core.PlusError('internal', str(e)) from e
            except Exception as e:
                if str(e) == 'collection is not available':
                    # upstream self.collection() before a profile is open
                    raise core.PlusError('collection_unavailable', str(e)) from e
                raise core.PlusError('internal', str(e)) from e
        return util.api()(wrapper)
    return decorator


# restartAnki (SPEC 35). The helper is a tiny shell process started BEFORE
# Anki closes: it waits for this pid to exit and only then reopens the app, so
# the new Anki never meets the old one's single-instance check or its port.
RESTART_CLOSE_DELAY_MS = 500   # lets the HTTP answer go out before the window closes
RESTART_GIVE_UP_SECS = 90      # a human may be answering a discard prompt meanwhile
RESTART_BUNDLE_ID = 'net.ankiweb.anki'
RESTART_HELPER_SCRIPT = (
    'pid=$1; secs=$2; shift 2; n=0; '
    'while kill -0 "$pid" 2>/dev/null; do '
    'n=$((n+1)); [ "$n" -gt $((secs*4)) ] && exit 1; sleep 0.25; done; '
    'sleep 1; exec "$@"')
RESTART_NOT_MACOS_MESSAGE = ('restartAnki only knows how to reopen Anki on macOS so far - '
                             'quit and reopen Anki by hand')
RESTART_NO_WINDOW_MESSAGE = ("Anki's main window is not up yet, so there is nothing to "
                             "restart - retry in a moment")
# plusInfo 'instance': when this add-on loaded, about when Anki started
_LOADED_MS = int(time.time() * 1000)
# helper scripts that ship inside the add-on download (SPEC 39, revision 25)
TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tools')
TOOLS_HELP = {
    'ac.py': 'compact command line for this API; any python3 (python3 ac.py help)',
    'anki_sandbox.py': 'throwaway offline test Ankis for building add-ons, several at '
                       'once; macOS for now (python3 anki_sandbox.py -h)',
}


def _restart_relaunch_target(executable):
    """{'app': path} for the OUTERMOST .app bundle holding executable, else
    {'bundleId': ...}. Outermost, because the Python framework bundled inside
    Anki.app can carry a nested Python.app of its own."""
    parts = os.path.realpath(executable).split(os.sep)
    for i, part in enumerate(parts):
        if part.endswith('.app'):
            return {'app': os.sep.join(parts[:i + 1])}
    return {'bundleId': RESTART_BUNDLE_ID}


def _restart_open_argv(relaunch):
    if 'app' in relaunch:
        return ['/usr/bin/open', relaunch['app']]
    return ['/usr/bin/open', '-b', relaunch['bundleId']]


def _reap_stale_sync_job(job):
    """Force a 'syncing' job that outlived core.SYNC_JOB_STALE_MS into a
    terminal error state, in place; return True iff it reaped.

    Round-3 review fix. The SPEC 25.2 guard refuses 23 actions while the job
    reads 'syncing', with a code documented as retryable — a promise that is
    only true if something always clears the state. _plusSyncDone now does
    (try/finally), but it can only do so if taskman actually delivers the
    completion callback; this covers the case where it never does. A missing
    or non-int startedMs on a 'syncing' job is itself unaccountable state and
    reaps immediately.

    Called from the plus_api guard, syncNow and syncStatus so all three read
    the same state. Main-thread only, like every other mutation of this dict
    (SPEC 18).
    """
    if job.get('state') != 'syncing':
        return False
    started = job.get('startedMs')
    if isinstance(started, int) and not isinstance(started, bool) \
            and (time.time() * 1000) - started <= core.SYNC_JOB_STALE_MS:
        return False
    job['state'] = 'error'
    job['error'] = {
        # 'error' is the SPEC 18 generic job code; the vocabulary is unchanged
        'code': 'error',
        'message': 'no sync completion was observed within {} seconds; the '
                   'job state was reset so it cannot refuse other actions '
                   'indefinitely - check Anki, then re-run syncNow'.format(
                       core.SYNC_JOB_STALE_MS // 1000),
    }
    return True


#
# Agent Connect actions
#

class PlusMixin:
    def _plusEmbedNoteMedia(self, note):
        if not isinstance(note, dict):
            return note
        if not any(key in note for key in ('audio', 'video', 'picture')):
            return note

        collection = self.collection()
        modelName = note.get('modelName')
        model = collection.models.by_name(modelName) if isinstance(modelName, str) and modelName else None
        if model is None:
            return note

        fields = note.get('fields') or {}
        if not isinstance(fields, dict):
            # pass through untouched so core reports the validation skip
            return note
        ankiNote = anki.notes.Note(collection, model)
        for name, value in fields.items():
            if name in ankiNote and isinstance(value, str):
                ankiNote[name] = value
        self.addMediaFromNote(ankiNote, note)

        prepared = {key: value for key, value in note.items() if key not in ('audio', 'video', 'picture')}
        preparedFields = dict(fields)
        for name in ankiNote.keys():
            if name in preparedFields:
                # never fold back over a non-string original: core must still
                # see it and report 'string required' instead of '' data loss
                if isinstance(preparedFields[name], str):
                    preparedFields[name] = ankiNote[name]
            elif ankiNote[name]:
                preparedFields[name] = ankiNote[name]
        prepared['fields'] = preparedFields
        return prepared


    # suspend=None (SPEC 27) means "use config key 'suspendNewCards'", which
    # SHIPS FALSE (revision 16): stock-compatible by default; setting the key
    # true opts into the suspended-draft workflow. Explicit true/false wins.
    @plus_api()
    def bulkAddNotes(self, notes, atomic=True, allowDuplicates=False, dryRun=False,
                     suspend=None, undoLabel=None):
        if not isinstance(notes, list):
            raise core.PlusError('invalid_param', 'invalid parameter: notes: list required')
        if dryRun:
            # dry run writes NOTHING: media embedding stores files, so it is
            # skipped and fields are validated as submitted (SPEC 15)
            prepared = notes
        else:
            prepared = [self._plusEmbedNoteMedia(note) for note in notes]
        return core.bulk_add_notes(self.collection(), prepared, atomic=atomic,
                                   allow_duplicates=allowDuplicates, dry_run=dryRun,
                                   suspend=_resolve_suspension_param(
                                       suspend, core.CONFIG_SUSPEND_NEW_CARDS,
                                       core.DEFAULT_SUSPEND_NEW_CARDS),
                                   undo_label=undoLabel)


    @plus_api()
    def bulkUpdateNoteFields(self, notes, atomic=True, dryRun=False, diff=False,
                             maxPreview=20, undoLabel=None):
        return core.bulk_update_note_fields(self.collection(), notes, atomic=atomic,
                                            dry_run=dryRun, diff=diff,
                                            max_preview=maxPreview, undo_label=undoLabel)


    @plus_api()
    def bulkAddTags(self, noteIds, tags, atomic=True, dryRun=False, undoLabel=None):
        return core.bulk_add_tags(self.collection(), noteIds, tags, atomic=atomic,
                                  dry_run=dryRun, undo_label=undoLabel)


    @plus_api()
    def addImageOcclusionNote(self, image, occlusions, deckName, header='', backExtra='', tags=None, hideAllGuessOne=True, undoLabel=None):
        if not isinstance(image, dict):
            raise core.PlusError('invalid_param', 'invalid parameter: image: object required')
        return core.add_image_occlusion_note(
            self.collection(),
            image_path=image.get('path'),
            image_data_b64=image.get('data'),
            image_filename=image.get('filename'),
            occlusions=occlusions,
            header=header,
            back_extra=backExtra,
            tags=tags,
            deck_name=deckName,
            hide_all_guess_one=hideAllGuessOne,
            undo_label=undoLabel
        )


    @plus_api()
    def getImageOcclusionNote(self, noteId):
        return core.get_image_occlusion_note(self.collection(), noteId)


    @plus_api()
    def updateImageOcclusionNote(self, noteId, occlusions=None, header=None, backExtra=None, tags=None, hideAllGuessOne=True, undoLabel=None):
        return core.update_image_occlusion_note(
            self.collection(),
            noteId,
            occlusions=occlusions,
            header=header,
            back_extra=backExtra,
            tags=tags,
            hide_all_guess_one=hideAllGuessOne,
            undo_label=undoLabel
        )


    @plus_api()
    def cropImage(self, filename, rect, noteIds=None, undoLabel=None):
        return core.crop_image(self.collection(), filename, rect, note_ids=noteIds,
                               undo_label=undoLabel)


    @plus_api()
    def cropImageOcclusionImage(self, noteId, rect, undoLabel=None):
        return core.crop_image_occlusion_image(self.collection(), noteId, rect,
                                               undo_label=undoLabel)


    @plus_api()
    def queryRevlog(self, cardIds=None, noteIds=None, deckName=None, sinceMs=None, untilMs=None, limit=5000, offset=0):
        return core.query_revlog(
            self.collection(),
            card_ids=cardIds,
            note_ids=noteIds,
            deck_name=deckName,
            since_ms=sinceMs,
            until_ms=untilMs,
            limit=limit,
            offset=offset
        )


    @plus_api()
    def createBackup(self, force=True):
        return core.create_backup(self.collection(), force=force)


    @plus_api()
    def renderCard(self, cardIds, format='html', cssMode=None):
        return core.render_card(self.collection(), cardIds, render_format=format,
                                css_mode=cssMode)


    @plus_api()
    def notesSlim(self, query=None, noteIds=None, fields=None, stripHtml=True,
                  maxFieldLength=400, offset=0, limit=200, omitEmptyFields=False):
        return core.notes_slim(
            self.collection(),
            query=query,
            note_ids=noteIds,
            fields=fields,
            strip_html=stripHtml,
            max_field_length=maxFieldLength,
            offset=offset,
            limit=limit,
            omit_empty_fields=omitEmptyFields
        )


    @plus_api()
    def mediaThumbnails(self, filenames, maxDim=320, format='jpeg', quality=70):
        return core.media_thumbnails(self.collection(), filenames, max_dim=maxDim,
                                     image_format=format, quality=quality)


    @plus_api()
    def mediaExists(self, filenames):
        return core.media_exists(self.collection(), filenames)


    @plus_api()
    def storeMediaFilesBulk(self, files):
        return core.store_media_files_bulk(self.collection(), files)


    @plus_api()
    def bulkSuspend(self, cardIds, suspend=True, undoLabel=None):
        return core.bulk_suspend(self.collection(), cardIds, suspend=suspend,
                                 undo_label=undoLabel)


    # preserveSuspended=None (SPEC 27) means "use config key
    # 'preserveSuspendedOnReschedule'", which SHIPS TRUE: by default this
    # action puts back the suspensions anki's set_due_date clears, deviating
    # from Anki on purpose. An explicit true/false wins over config.
    @plus_api()
    def bulkSetDueDate(self, cardIds, days, preserveSuspended=None, dryRun=False,
                       undoLabel=None):
        return core.bulk_set_due_date(self.collection(), cardIds, days,
                                      preserve_suspended=_resolve_suspension_param(
                                          preserveSuspended,
                                          core.CONFIG_PRESERVE_SUSPENDED,
                                          core.DEFAULT_PRESERVE_SUSPENDED_ON_RESCHEDULE),
                                      dry_run=dryRun,
                                      undo_label=undoLabel)


    @plus_api()
    def exportDeckApkg(self, deckName, outPath=None, includeScheduling=True,
                       includeMedia=True, allowFilteredOmission=False):
        return core.export_deck_apkg(
            self.collection(),
            deckName,
            out_path=outPath,
            include_scheduling=includeScheduling,
            include_media=includeMedia,
            allow_filtered_omission=allowFilteredOmission
        )


    # orphanMediaLimit's default is spelled as a literal, not as
    # core.ORPHAN_MEDIA_DEFAULT_LIMIT: plusInfo's actionDocs render defaults
    # with json.dumps, and every wrapper default must be a JSON literal so the
    # params string stays readable ('orphanMediaLimit=100'). The two are held
    # in lockstep by a test (headless_sync_ankihub_test test5).
    @plus_api()
    def checkDeckIntegrity(self, deckName, includeOrphanMedia=False,
                           orphanMediaLimit=100):
        return core.check_deck_integrity(self.collection(), deckName,
                                         include_orphan_media=includeOrphanMedia,
                                         orphan_media_limit=orphanMediaLimit)


    @plus_api()
    def bulkReplaceInFields(self, query=None, noteIds=None, field=None, find=None,
                            replace=None, isRegex=False, caseSensitive=True,
                            dryRun=False, atomic=True, maxPreview=20, undoLabel=None):
        return core.bulk_replace_in_fields(
            self.collection(),
            query=query,
            note_ids=noteIds,
            field=field,
            find=find,
            replace=replace,
            is_regex=isRegex,
            case_sensitive=caseSensitive,
            dry_run=dryRun,
            atomic=atomic,
            max_preview=maxPreview,
            undo_label=undoLabel
        )


    @plus_api()
    def undoStatus(self):
        return core.undo_status(self.collection())


    #
    # Round-4 maintenance actions (SPEC 28)
    #

    @plus_api()
    def renameDeck(self, oldName, newName, dryRun=False, undoLabel=None):
        return core.rename_deck(self.collection(), oldName, newName,
                                dry_run=dryRun, undo_label=undoLabel)


    @plus_api()
    def bulkSetFlag(self, cardIds, flag, dryRun=False, undoLabel=None):
        return core.bulk_set_flag(self.collection(), cardIds, flag,
                                  dry_run=dryRun, undo_label=undoLabel)


    @plus_api()
    def renameTag(self, oldTag, newTag, dryRun=False, undoLabel=None):
        return core.rename_tag(self.collection(), oldTag, newTag,
                               dry_run=dryRun, undo_label=undoLabel)


    #
    # Round-4 filtered-deck safety + empty cards (SPEC 29, SPEC 30)
    #

    @plus_api()
    def filteredDeckReport(self, deckName=None):
        return core.filtered_deck_report(self.collection(), deck_name=deckName)


    @plus_api()
    def emptyFilteredDeck(self, deckName=None, deckId=None, dryRun=False,
                          undoLabel=None):
        return core.empty_filtered_deck(self.collection(), deck_name=deckName,
                                        deck_id=deckId, dry_run=dryRun,
                                        undo_label=undoLabel)


    #
    # Filtered-deck build (SPEC 32, revision 19)
    #

    @plus_api()
    def createFilteredDeck(self, name, searchQuery, limit=100, order=None,
                           secondFilter=None, reschedule=True, dryRun=False,
                           undoLabel=None):
        return core.create_filtered_deck(self.collection(), name, searchQuery,
                                         limit=limit, order=order,
                                         second_filter=secondFilter,
                                         reschedule=reschedule, dry_run=dryRun,
                                         undo_label=undoLabel)


    @plus_api()
    def rebuildFilteredDeck(self, deckName=None, deckId=None, dryRun=False,
                            undoLabel=None):
        return core.rebuild_filtered_deck(self.collection(),
                                          deck_name=deckName, deck_id=deckId,
                                          dry_run=dryRun, undo_label=undoLabel)


    @plus_api()
    def getEmptyCards(self, deckName=None):
        return core.get_empty_cards(self.collection(), deck_name=deckName)


    @plus_api()
    def deleteEmptyCards(self, noteIds=None, dryRun=False, undoLabel=None):
        return core.delete_empty_cards(self.collection(), note_ids=noteIds,
                                       dry_run=dryRun, undo_label=undoLabel)


    #
    # Sync (SPEC 18): async job + polling; normal sync only, zero dialogs.
    # The job dict is mutated ONLY on the Qt main thread: HTTP handlers run
    # there (SPEC 3.1) and taskman marshals on_done there (aqt/taskman.py:86-88).
    #

    def _plusSyncJob(self):
        # PlusMixin has no __init__, so the job slot is created lazily
        job = getattr(self, '_plusSyncJobState', None)
        if job is None:
            job = {'state': 'idle', 'startedMs': None, 'result': None, 'error': None}
            self._plusSyncJobState = job
        return job


    def _plusSyncWatchMedia(self, job):
        # media_syncing -> done|error. col.media_sync_status() take()s and
        # join()s the FINISHED backend media task (rslib/src/backend/sync.rs),
        # so a media-sync failure raises exactly ONCE, to the first caller
        # that observes it (probe-verified: first call raises, every later
        # call returns active=False cleanly). aqt's
        # mw.media_syncer.start_monitoring() is deliberately NOT used: its
        # monitor thread would consume that single raise before we could
        # (making media_sync_failed unreachable) and then pop a show_info
        # dialog on failure (aqt/mediasync.py:89-96) — this add-on is zero
        # dialogs. Instead plus owns the error: this watcher mirrors aqt's
        # monitor loop (aqt/mediasync.py:57-65) and lets the failure raise
        # into its future. media_sync_did_start_or_stop is fired around the
        # watch so the toolbar sync icon still tracks.
        mw = self.window()
        collection = mw.col
        if collection is None:
            # cannot verify the media phase without a collection; an
            # unverified media sync is never reported 'done'
            job['state'] = 'error'
            job['error'] = {'code': 'media_sync_failed',
                            'message': 'collection closed before the media '
                                       'sync could be verified'}
            return
        aqt.gui_hooks.media_sync_did_start_or_stop(True)

        def watch():
            # worker thread (uses_collection=False: media status polling
            # must not queue behind collection ops)
            while True:
                resp = collection.media_sync_status()  # raises on failure
                if not resp.active:
                    return
                time.sleep(0.25)

        def onWatchDone(future):
            # main thread (marshalled by taskman)
            try:
                future.result()
            except Exception as err:
                job['state'] = 'error'
                job['error'] = {'code': 'media_sync_failed',
                                'message': str(err)}
            else:
                job['state'] = 'done'
            aqt.gui_hooks.media_sync_did_start_or_stop(False)

        mw.taskman.run_in_background(watch, onWatchDone, uses_collection=False)


    def _plusSyncFinishGui(self):
        # post-sync bookkeeping, mirroring aqt/sync.py:105-125 and
        # aqt/main.py:1098-1111 (incl. _refresh_after_sync) — runs on error
        # paths too, exactly like aqt
        mw = self.window()
        if mw.col is not None:
            mw.col.models._clear_cache()
        aqt.gui_hooks.sync_did_finish()
        if mw.col is not None:
            mw.reset()
            mw.toolbar.redraw()
            mw.flags.require_refresh()


    def _plusSyncDone(self, future, syncMedia):
        """on_done: main thread (marshalled by taskman).

        LIVENESS (round-3 review). This is the ONLY thing that can move the
        job out of 'syncing', and the SPEC 25.2 guard refuses 23 actions
        (with a code documented RETRYABLE) for exactly as long as it sits
        there. Every statement in the body can raise if the profile is
        closing mid-sync — self.window()/mw.col._load_scheduler() and the two
        mw.pm writes most obviously — and a raise inside a taskman on_done
        callback is swallowed, so an unguarded escape used to strand the job
        at 'syncing' until Anki restarted: an unsatisfiable retry promise.

        So: the body runs under try/except/finally. Any unexpected escape is
        recorded as a terminal job error, the finally clause asserts the job
        is no longer 'syncing' whatever happened, and the GUI bookkeeping
        (_plusSyncFinishGui, which aqt also runs on error paths) runs on
        every path instead of being skipped by the raise. The body itself is
        ordered so the terminal state is assigned BEFORE any statement that
        can fail, which is what makes the finally clause a backstop rather
        than the primary mechanism.
        """
        job = self._plusSyncJob()
        try:
            self._plusSyncDoneBody(job, future, syncMedia)
        except Exception as err:
            job['state'] = 'error'
            job['error'] = {'code': 'error',
                            'message': 'sync completion handler failed: {}'.format(err)}
        finally:
            if job.get('state') == 'syncing':
                # unreachable by construction; kept because the cost of being
                # wrong is a permanent refusal of 23 actions
                job['state'] = 'error'
                job['error'] = {'code': 'error',
                                'message': 'the sync completion handler did not '
                                           'reach a terminal state'}
            try:
                self._plusSyncFinishGui()
            except Exception:
                # GUI bookkeeping must never resurrect the liveness bug it is
                # cleaning up after; the job state above is already terminal
                pass


    def _plusSyncDoneBody(self, job, future, syncMedia):
        # ORDERING RULE (round-3 review): read the sync OUTCOME and assign the
        # terminal job state first; only then run the profile/scheduler
        # bookkeeping that can raise when the profile closed mid-sync.
        mw = self.window()
        try:
            out = future.result()
        except Exception as err:
            code = core.classify_sync_error(err)
            job['state'] = 'error'
            job['error'] = {'code': code, 'message': str(err)}
            if code == 'auth_failed':
                # mirror aqt.sync.handle_sync_error: stale keys are dropped
                mw.pm.clear_sync_auth()
            if mw.col is not None:
                mw.col._load_scheduler()  # scheduler version may have changed
            return

        job['result'] = {'serverMessage': out.server_message,
                         'hostNumber': out.host_number}
        if out.required != out.NO_CHANGES:
            # a full sync is NEVER run unattended (SPEC 18, Deviation #9d)
            job['state'] = 'error'
            job['error'] = {
                'code': 'full_sync_required',
                'message': 'server requires {}; refusing to run a full sync '
                           'unattended - resolve it in Anki'.format(
                               core.SYNC_COLLECTION_REQUIRED.get(out.required, out.required)),
            }
        elif syncMedia:
            job['state'] = 'media_syncing'
        else:
            job['state'] = 'done'

        if mw.col is not None:
            mw.col._load_scheduler()  # scheduler version may have changed
        mw.pm.set_host_number(out.host_number)
        if out.new_endpoint:
            mw.pm.set_current_sync_url(out.new_endpoint)
        if job['state'] == 'media_syncing':
            # sync_collection already started the backend media sync; watch
            # it ourselves — plus must be the single consumer of the one-shot
            # failure signal (see _plusSyncWatchMedia). Started last: it can
            # itself flip the job to 'error', and it must not run before the
            # bookkeeping above.
            self._plusSyncWatchMedia(job)


    # guard_sync=False: syncNow's own busy states are DATA, not errors — it
    # reports {started: false, reason: 'already_syncing'} (SPEC 18.1), and the
    # guard raising [sync_in_progress] here would break that contract.
    @plus_api(guard_sync=False)
    def syncNow(self):
        mw = self.window()
        if mw.col is None:
            return {'started': False, 'reason': 'collection_unavailable'}
        auth = mw.pm.sync_auth()
        if auth is None:
            return {'started': False, 'reason': 'not_logged_in'}
        job = self._plusSyncJob()
        # liveness: never report already_syncing for a job that outlived the
        # ceiling (round-3 review) — the guard reaps it too, so both agree
        _reap_stale_sync_job(job)
        if job['state'] in ('syncing', 'media_syncing'):
            return {'started': False, 'reason': 'already_syncing'}
        if mw.media_syncer.is_syncing():
            # aqt's own auto/periodic media sync owns the media queue:
            # state, not an error (SPEC 18.1)
            return {'started': False, 'reason': 'media_sync_in_progress'}

        syncMedia = mw.pm.media_syncing_enabled()
        collection = mw.col
        job.update(state='syncing', startedMs=int(time.time() * 1000),
                   result=None, error=None)
        aqt.gui_hooks.sync_will_start()
        mw.taskman.run_in_background(
            lambda: collection.sync_collection(auth, syncMedia),
            lambda future: self._plusSyncDone(future, syncMedia))
        return {'started': True, 'mediaSync': syncMedia}


    # guard_sync=False: syncStatus is the ONLY way to observe a running sync
    # and the documented way to wait one out — it already skips all collection
    # access while job.state == 'syncing' (Deviation #9b), so it is safe to
    # call throughout and must never be refused.
    @plus_api(guard_sync=False)
    def syncStatus(self, localOnly=False, timeoutSecs=8):
        if not isinstance(localOnly, bool):
            raise core.PlusError('invalid_param', 'invalid parameter: localOnly: boolean required')
        if isinstance(timeoutSecs, bool) or not isinstance(timeoutSecs, int) \
                or not (1 <= timeoutSecs <= 300):
            raise core.PlusError('invalid_param', 'invalid parameter: timeoutSecs: int 1-300 required')

        mw = self.window()
        job = self._plusSyncJob()
        # liveness: syncStatus is the documented way to WAIT OUT a sync, so
        # the poll loop itself must be what breaks a stuck 'syncing' state
        # (round-3 review). Reaped before the snapshot below, so the caller
        # observes the terminal state, not the stale one.
        _reap_stale_sync_job(job)
        auth = mw.pm.sync_auth()
        status = {
            'loggedIn': auth is not None,
            'job': dict(job),
            'mediaSyncing': mw.media_syncer.is_syncing(),
            'mediaSecondsSinceLastSync': mw.media_syncer.seconds_since_last_sync(),
            'lastSyncMs': None,
            'modMs': None,
            'required': None,
            # SPEC 18.2, revision 12 (round-3 field feedback): 'required' used
            # to be indistinguishable between a server-verified answer and a
            # purely local inference — measured localOnly true/false latencies
            # were identical (26.3/17.2/21.9 ms vs 24.9/24.6/23.7 ms) because
            # rslib short-circuits the request whenever the collection is
            # locally dirty. serverChecked is true ONLY when this call
            # completed a network status round trip; false always means "not
            # verified by this call", never "the server says no".
            'serverChecked': False,
        }
        if job['state'] == 'syncing':
            # the backend holds the collection lock for the whole sync: any
            # col/col.db touch here would block the Qt main thread until the
            # sync finished (SPEC 18.2, Deviation #9b)
            return status

        collection = mw.col
        local = None
        if collection is not None:
            local = core.local_sync_dirty(collection)
            status['lastSyncMs'] = local['lastSyncMs']
            status['modMs'] = local['modMs']
        if auth is None:
            status['required'] = 'not_logged_in'
            return status
        if collection is None:
            status['required'] = 'error'
            return status
        if localOnly:
            if not local['dirty']:
                status['required'] = 'unknown_no_network'
            elif collection.schema_changed():
                # revision 12: a schema-changed collection cannot converge with
                # a normal sync, and the backend's OWN local verdict for
                # scm > ls is full_sync_required (measured against an
                # unreachable endpoint: no socket opened, required=2). Reporting
                # 'normal_sync' here under-reported exactly that case.
                status['required'] = 'full_sync_required'
            else:
                status['required'] = 'normal_sync'
            return status

        try:
            resp = collection.sync_status(core.bounded_sync_auth(auth, timeoutSecs))
        except Exception as err:
            code = core.classify_sync_error(err)
            # passive probe: NEVER clears auth (mirrors aqt get_sync_status,
            # Deviation #9a); 'aborted' has no place in required (#9c)
            status['required'] = code if code in ('offline', 'auth_failed') else 'error'
            return status
        if resp.new_endpoint:
            mw.pm.set_current_sync_url(resp.new_endpoint)
        status['required'] = core.SYNC_STATUS_REQUIRED.get(resp.required, 'error')
        # the response proto carries no round-trip flag, but the short-circuit
        # rule is decidable locally and exactly: rslib answers from the local
        # state iff the collection is dirty (mod > ls or scm > ls) — the same
        # predicate core.local_sync_dirty already computed above, verified
        # against an unreachable endpoint (dirty: 0.018 ms, no socket; clean:
        # NetworkError, socket attempted). Never guessed true.
        status['serverChecked'] = not local['dirty']
        return status


    #
    # AnkiHub suggestion bridge (SPEC 19): reuses the installed AnkiHub
    # add-on's own suggestion functions — nothing AnkiHub is re-implemented
    # here. Deliberately NO bulk suggestion action (etiquette guardrail).
    # The suggest actions run synchronously on the Qt main thread, the same
    # context as the add-on's own single-note dialog flow
    # (gui/suggestion_dialog.py:339-391). The stored AnkiHub token is NEVER
    # read — only settings.config.is_logged_in().
    #

    def _plusAnkiHubVersion(self):
        # manifest.json 'version', falling back to the VERSION file
        try:
            folder = self.window().addonManager.addonsFolder(core.ANKIHUB_ADDON_PACKAGE)
        except Exception:
            return None
        try:
            with open(os.path.join(folder, 'manifest.json'), encoding='utf-8') as handle:
                version = json.load(handle).get('version')
            if isinstance(version, str) and version:
                return version
        except Exception:
            pass
        try:
            with open(os.path.join(folder, 'VERSION'), encoding='utf-8') as handle:
                return handle.read().strip() or None
        except Exception:
            return None


    def _plusAnkiHubIncompatible(self, problems):
        raise core.PlusError(
            'incompatible_ankihub_addon',
            'INCOMPATIBLE_ANKIHUB_ADDON: installed AnkiHub add-on version {} '
            'does not match what this bridge was built against (tested: {}): '
            '{}'.format(self._plusAnkiHubVersion(),
                        core.ANKIHUB_TESTED_ADDON_VERSION, '; '.join(problems)))


    def _plusAnkiHubImport(self, gui=True):
        # Access the add-on modules Anki has ALREADY loaded. When the package
        # is in sys.modules, import_module is a cached no-op; when it is not
        # (add-on enabled without a restart), importing it ourselves would run
        # its entry_point (real AnkiHub sync machinery) — never attempted.
        # gui=False (SPEC 33): the staging action deliberately imports NOTHING
        # from the add-on's gui/ package — its boundary is "everything local".
        pkg = core.ANKIHUB_ADDON_PACKAGE
        manager = self.window().addonManager
        if pkg not in manager.allAddons():
            raise core.PlusError('incompatible_ankihub_addon',
                                 'ANKIHUB_ADDON_MISSING: the AnkiHub add-on ({}) '
                                 'is not installed'.format(pkg))
        if not manager.isEnabled(pkg):
            raise core.PlusError('incompatible_ankihub_addon',
                                 'ANKIHUB_ADDON_DISABLED: the AnkiHub add-on is '
                                 'installed but disabled')
        if pkg not in sys.modules:
            raise core.PlusError('incompatible_ankihub_addon',
                                 'ANKIHUB_ADDON_DISABLED: the AnkiHub add-on is '
                                 'enabled but was not loaded this session - '
                                 'restart Anki')
        imports = [('suggestions', '.main.suggestions'),
                   ('models', '.ankihub_client.models'),
                   ('client', '.ankihub_client.ankihub_client'),
                   ('settings', '.settings'),
                   ('db', '.db')]
        if gui:
            imports.append(('media_sync', '.gui.media_sync'))
        modules = {}
        try:
            for alias, name in imports:
                modules[alias] = importlib.import_module(pkg + name)
        except Exception as err:
            self._plusAnkiHubIncompatible(['import failed: {}'.format(err)])
        return modules


    def _plusAnkiHubProblems(self, modules):
        # feature detection before every call: inspect.signature on every
        # function this bridge passes kwargs to, plus the enums/singletons it
        # reads. Empty list = compatible.
        problems = []
        for name in sorted(core.ANKIHUB_REQUIRED_SIGNATURES):
            fn = getattr(modules['suggestions'], name, None)
            if fn is None:
                problems.append('main.suggestions.{} is missing'.format(name))
                continue
            try:
                params = list(inspect.signature(fn).parameters)
            except (TypeError, ValueError):
                problems.append('main.suggestions.{} has an unreadable '
                                'signature'.format(name))
                continue
            missing = core.ankihub_missing_params(params, name)
            if missing:
                problems.append('main.suggestions.{} lacks parameter(s): '
                                '{}'.format(name, ', '.join(missing)))
        suggestionType = getattr(modules['models'], 'SuggestionType', None)
        if suggestionType is None:
            problems.append('models.SuggestionType is missing')
        else:
            wireValues = set()
            for member in suggestionType:
                value = member.value[0] if isinstance(member.value, tuple) else member.value
                wireValues.add(value)
            missingTypes = sorted(set(core.ANKIHUB_CHANGE_TYPES) - wireValues)
            if missingTypes:
                problems.append('SuggestionType lost wire value(s): '
                                '{}'.format(', '.join(missingTypes)))
        results = getattr(modules['suggestions'], 'ChangeSuggestionResult', None)
        if results is None:
            problems.append('main.suggestions.ChangeSuggestionResult is missing')
        else:
            memberNames = {member.name for member in results}
            missingResults = sorted(set(core.ANKIHUB_CHANGE_RESULTS) - memberNames)
            if missingResults:
                problems.append('ChangeSuggestionResult lost member(s): '
                                '{}'.format(', '.join(missingResults)))
        for attr in ('AnkiHubHTTPError', 'AnkiHubRequestException'):
            if getattr(modules['client'], attr, None) is None:
                problems.append('ankihub_client.{} is missing'.format(attr))
        if 'media_sync' in modules:
            # only imported on the gui=True path (the suggest actions); the
            # SPEC 33 staging action never imports the add-on's gui/ package
            mediaSync = getattr(modules['media_sync'], 'media_sync', None)
            if mediaSync is None or not callable(getattr(mediaSync, 'start_media_upload', None)):
                problems.append('gui.media_sync.media_sync.start_media_upload is missing')
        config = getattr(modules['settings'], 'config', None)
        if config is None or not callable(getattr(config, 'is_logged_in', None)):
            problems.append('settings.config.is_logged_in is missing')
        elif not hasattr(config, 'anking_deck_id'):
            # read unguarded by the AnKing SOURCE_REQUIRED gate in
            # ankihubSuggestNoteUpdate (None is a legitimate value there, so
            # only absence is a problem)
            problems.append('settings.config.anking_deck_id is missing')
        database = getattr(modules['db'], 'ankihub_db', None)
        for name in ('ankihub_nid_for_anki_nid', 'ankihub_did_for_anki_nid',
                     'ankihub_did_for_note_type',
                     # SPEC 33: the staging flow's single-deck validation
                     'ankihub_dids_for_anki_nids'):
            if database is None or not callable(getattr(database, name, None)):
                problems.append('db.ankihub_db.{} is missing'.format(name))
        return problems


    def _plusAnkiHubModules(self, gui=True):
        modules = self._plusAnkiHubImport(gui=gui)
        problems = self._plusAnkiHubProblems(modules)
        if problems:
            self._plusAnkiHubIncompatible(problems)
        return modules


    def _plusAnkiHubSuggestionType(self, modules, wireValue):
        for member in modules['models'].SuggestionType:
            value = member.value[0] if isinstance(member.value, tuple) else member.value
            if value == wireValue:
                return member
        self._plusAnkiHubIncompatible(
            ["SuggestionType has no wire value '{}'".format(wireValue)])


    def _plusAnkiHubNote(self, note):
        if isinstance(note, bool) or not isinstance(note, int):
            raise core.PlusError('invalid_param', 'invalid parameter: note: int note id required')
        try:
            return self.collection().get_note(anki.notes.NoteId(note))
        except anki.errors.NotFoundError:
            raise core.PlusError('not_found', 'note was not found: {}'.format(note))


    def _plusAnkiHubLoginCheck(self, modules):
        if not modules['settings'].config.is_logged_in():
            # local logged-out state -> not_logged_in; a server 401 (stored
            # token rejected) maps to auth_failed instead (SPEC 25)
            raise core.PlusError('not_logged_in',
                                 'ANKIHUB_NOT_LOGGED_IN: log in through the '
                                 'AnkiHub add-on first')


    def _plusAnkiHubHttpError(self, err):
        try:
            body = err.response.json()
        except Exception:
            body = (err.response.text or '')[:500]
        code, message = core.map_ankihub_http_error(err.response.status_code, body)
        # message keeps the SPEC 19 taxonomy code verbatim; the SPEC 25
        # machine prefix is layered on top via ANKIHUB_CODE_TO_PLUS_CODE
        return core.PlusError(core.ANKIHUB_CODE_TO_PLUS_CODE[code],
                              '{}: {}'.format(code, message))


    # guard_sync=False: touches the AnkiHub add-on's own config/db, never the
    # anki collection, so a running sync cannot block it (SPEC 25.2)
    @plus_api(guard_sync=False)
    def ankihubStatus(self):
        # read-only probe: NEVER network, never raises for a missing/disabled
        # add-on, never imports an add-on Anki did not load itself
        pkg = core.ANKIHUB_ADDON_PACKAGE
        manager = self.window().addonManager
        installed = pkg in manager.allAddons()
        enabled = bool(installed and manager.isEnabled(pkg))
        status = {
            'installed': installed,
            'enabled': enabled,
            'loggedIn': False,
            'addonVersion': self._plusAnkiHubVersion() if installed else None,
            'testedAddonVersion': core.ANKIHUB_TESTED_ADDON_VERSION,
            'appUrl': None,
            'decks': [],
            'compatible': False,
        }
        if not enabled or pkg not in sys.modules:
            return status
        try:
            modules = self._plusAnkiHubImport()
        except Exception as err:
            status['problems'] = [str(err)]
            return status
        problems = self._plusAnkiHubProblems(modules)
        status['compatible'] = not problems
        if problems:
            status['problems'] = problems
        try:
            config = modules['settings'].config
            status['loggedIn'] = bool(config.is_logged_in())
            status['appUrl'] = config.app_url
            ankingId = config.anking_deck_id
            for ankihubDeckId in config.deck_ids():
                deck = config.deck_config(ankihubDeckId)
                if deck is None:
                    continue
                relation = getattr(deck, 'user_relation', None)
                status['decks'].append({
                    'ankihubDeckId': str(ankihubDeckId),
                    'ankiDeckId': int(deck.anki_id),
                    'name': deck.name,
                    'userRelation': getattr(relation, 'value', relation),
                    'isAnkingDeck': ankihubDeckId == ankingId,
                })
        except Exception as err:
            status['compatible'] = False
            status.setdefault('problems', []).append(
                'config read failed: {}'.format(err))
        return status


    @plus_api()
    def ankihubSuggestNoteUpdate(self, note, changeType, rationale, source=None,
                                 autoAccept=False):
        if not isinstance(autoAccept, bool):
            raise core.PlusError('invalid_param', 'invalid parameter: autoAccept: boolean required')
        changeType = core.validate_ankihub_change_type(changeType)
        core.validate_ankihub_rationale(rationale)
        modules = self._plusAnkiHubModules()
        self._plusAnkiHubLoginCheck(modules)
        ankiNote = self._plusAnkiHubNote(note)
        database = modules['db'].ankihub_db
        if database.ankihub_nid_for_anki_nid(ankiNote.id) is None:
            raise core.PlusError('not_found',
                                 'NOT_AN_ANKIHUB_NOTE: note {} is not on AnkiHub '
                                 '(or is deleted there) - use ankihubSuggestNewNote '
                                 'for brand-new notes'.format(note))
        deckId = database.ankihub_did_for_anki_nid(ankiNote.id)
        forAnking = (deckId is not None
                     and deckId == modules['settings'].config.anking_deck_id)
        comment = core.ankihub_comment_for_update(rationale, changeType, source,
                                                  forAnking)
        suggestionType = self._plusAnkiHubSuggestionType(modules, changeType)
        client = modules['client']
        try:
            # synchronous, main thread — mirrors the add-on's own dialog flow;
            # side effect: newly-added media is content-hash renamed across
            # the collection before background S3 upload (SPEC 19)
            result = modules['suggestions'].suggest_note_update(
                note=ankiNote,
                change_type=suggestionType,
                comment=comment,
                media_upload_cb=modules['media_sync'].media_sync.start_media_upload,
                auto_accept=autoAccept,
            )
        except client.AnkiHubHTTPError as err:
            raise self._plusAnkiHubHttpError(err)
        except client.AnkiHubRequestException as err:
            raise core.PlusError('network_error', 'NETWORK_ERROR: {}'.format(err))
        return {'result': core.map_ankihub_change_result(result.name),
                'comment': comment}


    def _plusAnkiHubResubmit(self, modules, err, ankiNote, targetDeck, comment,
                             autoAccept, allowResubmit):
        # duplicate-anki_id 400 -> resubmit as a change suggestion, mirroring
        # the add-on's own conflict dialog (suggestion_dialog.py:208-228:
        # change type UPDATED_CONTENT, same comment). Returns the action
        # result, or None when this is not that conflict (caller then maps
        # the original error generically).
        if err.response.status_code != 400:
            return None
        try:
            body = err.response.json()
        except Exception:
            return None
        parsed = modules['suggestions'].parse_duplicate_anki_id_error(body)
        if parsed is None:
            return None
        conflictingId, wasDeleted = parsed
        if wasDeleted:
            raise core.PlusError('not_found',
                                 'NOTE_DELETED_ON_ANKIHUB: this note was deleted '
                                 'on AnkiHub - no new suggestions can be made for it')
        if conflictingId is None or not allowResubmit:
            return None
        client = modules['client']
        try:
            result = modules['suggestions'].resubmit_new_note_as_change_suggestion(
                note=ankiNote,
                ah_did=targetDeck,
                conflicting_ah_nid=conflictingId,
                change_type=self._plusAnkiHubSuggestionType(modules, 'updated_content'),
                comment=comment,
                auto_accept=autoAccept,
            )
        except client.AnkiHubHTTPError as resubmitErr:
            raise self._plusAnkiHubHttpError(resubmitErr)
        except client.AnkiHubRequestException as resubmitErr:
            raise core.PlusError('network_error', 'NETWORK_ERROR: {}'.format(resubmitErr))
        return {'result': core.map_ankihub_change_result(result.name),
                'resubmittedAsChange': True}


    @plus_api()
    def ankihubSuggestNewNote(self, note, rationale, source=None, deckId=None,
                              autoAccept=False, resubmitAsChangeOnDuplicate=True):
        if not isinstance(autoAccept, bool):
            raise core.PlusError('invalid_param', 'invalid parameter: autoAccept: boolean required')
        if not isinstance(resubmitAsChangeOnDuplicate, bool):
            raise core.PlusError('invalid_param', 'invalid parameter: resubmitAsChangeOnDuplicate: '
                            'boolean required')
        core.validate_ankihub_rationale(rationale)
        modules = self._plusAnkiHubModules()
        self._plusAnkiHubLoginCheck(modules)
        ankiNote = self._plusAnkiHubNote(note)
        database = modules['db'].ankihub_db
        if database.ankihub_nid_for_anki_nid(ankiNote.id) is not None:
            raise core.PlusError('validation_error',
                                 'VALIDATION_ERROR: note {} is already on AnkiHub '
                                 '- use ankihubSuggestNoteUpdate'.format(note))
        if deckId is not None:
            if not isinstance(deckId, str):
                raise core.PlusError('invalid_param', 'invalid parameter: deckId: AnkiHub deck uuid '
                                'string required')
            try:
                targetDeck = uuid.UUID(deckId)
            except ValueError:
                raise core.PlusError('invalid_param', 'invalid parameter: deckId: AnkiHub deck uuid '
                                'string required')
        else:
            targetDeck = database.ankihub_did_for_note_type(ankiNote.mid)
            if targetDeck is None:
                raise core.PlusError('not_found',
                                     "NOT_AN_ANKIHUB_NOTE: the note's notetype is "
                                     'not linked to any AnkiHub deck - pass deckId '
                                     'explicitly')
        comment = core.ankihub_comment_for_new_note(rationale, source)
        if modules['suggestions'].has_empty_first_field(ankiNote):
            # mirrors the dialog's pre-submit check (suggestion_dialog.py:368)
            return {'result': 'emptyFirstField', 'resubmittedAsChange': False}
        client = modules['client']
        try:
            submitted = modules['suggestions'].suggest_new_note(
                note=ankiNote,
                comment=comment,
                ankihub_did=targetDeck,
                media_upload_cb=modules['media_sync'].media_sync.start_media_upload,
                auto_accept=autoAccept,
            )
        except client.AnkiHubHTTPError as err:
            handled = self._plusAnkiHubResubmit(
                modules, err, ankiNote, targetDeck, comment, autoAccept,
                resubmitAsChangeOnDuplicate)
            if handled is not None:
                return handled
            raise self._plusAnkiHubHttpError(err)
        except client.AnkiHubRequestException as err:
            raise core.PlusError('network_error', 'NETWORK_ERROR: {}'.format(err))
        return {'result': 'success' if submitted else 'noChanges',
                'resubmittedAsChange': False}


    # Staged optional-tag suggestion (SPEC 33). DELIBERATELY STAGED, NEVER
    # SUBMITTED — AND NEVER TOUCHING ANKIHUB'S CODE OR SERVERS: AnkiHub's ToS
    # (effective 2025-01-14) prohibits scripted posting, and this project's
    # own constraints require written permission for ANY programmatic AnkiHub
    # access. So the action's boundary is "everything local": validate, tag
    # (one undoable batch), open Anki's Browser on exactly the staged notes,
    # then STOP. The human right-clicks the selection -> AnkiHub -> "Suggest
    # Optional Tags" and presses Submit — every touch of AnkiHub's code and
    # servers (even opening their dialog, whose __init__ fetches deck
    # extensions and fires a prevalidation op) happens on a human's click.
    # No module from the add-on's gui/ package is imported here, and no call
    # made here can reach the network; the add-on reads used (config login
    # flag, ankihub_db deck mapping) are local file reads.
    @plus_api()
    def ankihubStageOptionalTagSuggestion(self, tag, noteIds, dryRun=False,
                                          undoLabel=None):
        # Guard order per the family rule (SPEC 19/33): cheap param
        # validation -> add-on presence + feature detection -> login check ->
        # local db checks -> dryRun exit -> tag write -> Browser. The login
        # check runs even though nothing here talks to AnkiHub: a logged-out
        # human could not submit the staged suggestion, so failing fast here
        # beats a dead-end Browser handoff.
        if not isinstance(dryRun, bool):
            raise core.PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
        core.sanitize_undo_label(undoLabel)  # early shape check; None passes
        tag = core.validate_ankihub_optional_tag(tag)
        noteIds = core.validate_ankihub_optional_tag_note_ids(noteIds)
        modules = self._plusAnkiHubModules(gui=False)
        self._plusAnkiHubLoginCheck(modules)

        # all-or-nothing (SPEC 33): one missing note refuses the WHOLE
        # request before anything is tagged or opened — staging a partial
        # set is worse than staging nothing
        collection = self.collection()
        for nid in noteIds:
            try:
                collection.get_note(anki.notes.NoteId(nid))
            except anki.errors.NotFoundError:
                raise core.PlusError('not_found',
                                     'note was not found: {}'.format(nid))
        # every note must sit on exactly ONE AnkiHub deck — AnkiHub's own
        # dialog enforces the same rule, but only after the human opens it;
        # checking the same add-on db mapping here (a local read of the
        # add-on's database file) refuses a doomed staging before any write
        database = modules['db'].ankihub_db
        ankihubDeckIds = list(database.ankihub_dids_for_anki_nids(noteIds))
        if not ankihubDeckIds:
            raise core.PlusError('not_found',
                                 'NOT_AN_ANKIHUB_NOTE: none of these notes is on '
                                 'AnkiHub (or they were deleted there) - optional '
                                 'tags can only be suggested for AnkiHub notes')
        if len(ankihubDeckIds) > 1:
            raise core.PlusError('validation_error',
                                 'VALIDATION_ERROR: the notes span {} AnkiHub '
                                 "decks; AnkiHub's dialog accepts one deck per "
                                 'suggestion - split the call per '
                                 'deck'.format(len(ankihubDeckIds)))
        ankihubDeckId = str(ankihubDeckIds[0])

        # the tag write reuses core.bulk_add_tags: same single-undo-entry,
        # dryRun and idempotence (already-tagged notes skipped) contracts as
        # bulkAddTags, under this action's own default entry name
        label = undoLabel if undoLabel is not None else core.ANKIHUB_STAGE_TAG_LABEL
        tagReport = core.bulk_add_tags(collection, noteIds, [tag], atomic=True,
                                       dry_run=dryRun, undo_label=label)
        if dryRun:
            wouldTag = tagReport['wouldUpdate']
            written = set(wouldTag)
            return {'wouldTag': wouldTag,
                    'alreadyTagged': [nid for nid in noteIds if nid not in written],
                    'ankihubDeckId': ankihubDeckId,
                    'wouldOpenBrowser': True,
                    'undoEntry': None}

        tagged = tagReport['updated']
        written = set(tagged)
        alreadyTagged = [nid for nid in noteIds if nid not in written]

        # tag -> Browser -> STOP (SPEC 33). The Browser is opened on exactly
        # the staged notes, in request order; search takes a 1-TUPLE — a bare
        # string would splat character-by-character into garbage terms
        # (aqt 25.09.4 Browser.__init__/reopen both call
        # search_for_terms(*search)). Everything past this point is the
        # human's: right-click the selection -> AnkiHub -> "Suggest Optional
        # Tags", review, Submit. Should the Browser open fail after the tag
        # write, the write is kept (one undo entry) and a re-run is safe:
        # bulk_add_tags skips already-tagged notes.
        aqt.dialogs.open(
            'Browser', self.window(),
            search=('nid:' + ','.join(str(nid) for nid in noteIds),))
        return {'tagged': tagged,
                'alreadyTagged': alreadyTagged,
                'ankihubDeckId': ankihubDeckId,
                'browserOpened': True,
                'nextStep': core.ANKIHUB_STAGE_NEXT_STEP,
                'undoEntry': tagReport['undoEntry']}


    #
    # SPEC 34 — First Aid pages from the user's own PDF (revision 21, ported
    # from UBridge). firstaid.py finds and draws the pages; these wrappers
    # hold the parts that need Anki: the config key, the add-on's user_files
    # folder, the collection's tag list, and the file dialog. The PDF's path
    # comes ONLY from config, which only firstAidPick's dialog (or the user,
    # in Anki's config editor) sets — no request parameter is ever a path.
    # All four keep the default sync guard: nothing here is needed to watch
    # or drive a sync.
    #

    def _plusFirstAidIndexPath(self):
        """The page-text index, in the add-on's own user_files (Anki keeps
        that folder across add-on updates; .gitignore keeps it out of the
        repo). Never sent anywhere."""
        return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'user_files', core.FIRST_AID_INDEX_FILE)


    def _plusFirstAidPath(self):
        """The chosen PDF's path from config; '' for none (or a hand-edited
        non-string value)."""
        try:
            path = util.setting(core.FIRST_AID_CONFIG_KEY)
        except Exception:
            return ''
        return path if isinstance(path, str) else ''


    def _plusFirstAidSavePath(self, path):
        """Save the chosen path as config key 'first_aid_pdf'. Writes back
        the user's SAVED keys plus this one — not getConfig's merged view,
        which would store every shipped default as if the user had chosen
        it and flip plusInfo's effectiveConfig sources (SPEC 31.3)."""
        manager = util.aqt.mw.addonManager
        stored = manager.addonMeta(manager.addonFromModule(__name__)).get('config')
        stored = dict(stored) if isinstance(stored, dict) else {}
        stored[core.FIRST_AID_CONFIG_KEY] = path
        manager.writeConfig(__name__, stored)


    def _plusFirstAidStatus(self):
        path = self._plusFirstAidPath()
        return firstaid.status_of(path, firstaid.current(path, self._plusFirstAidIndexPath()))


    @plus_api()
    def firstAidStatus(self):
        return self._plusFirstAidStatus()


    # Main thread (every handler is, SPEC 3.1) and modal: the dialog's own
    # event loop keeps the server's QTimer ticking, so OTHER requests are
    # answered while it is open (SPEC 34.3). This handler holds no
    # collection state across the dialog; the flag below refuses a second
    # pick instead of stacking dialogs.
    @plus_api()
    def firstAidPick(self):
        if not firstaid.available():
            return self._plusFirstAidStatus()  # nothing to choose a PDF for
        if getattr(self, '_plusFirstAidPicking', False):
            raise core.PlusError('validation_error',
                                 'a First Aid PDF dialog is already open in Anki - '
                                 'choose a file there or cancel it first')
        mw = util.aqt.mw
        if mw is None:
            # Anki is still starting (or this is not Anki): no window to show
            # a dialog over, and Qt would abort the process trying
            raise core.PlusError('collection_unavailable', core.FIRST_AID_NO_WINDOW_MESSAGE)
        from aqt.qt import QFileDialog

        old = self._plusFirstAidPath()
        if old and os.path.isfile(old):
            start = old
        elif old and os.path.isdir(os.path.dirname(old)):
            start = os.path.dirname(old)
        else:
            start = os.path.expanduser('~')
        self._plusFirstAidPicking = True
        try:
            # over the browser that asked, as UBridge's gear does
            mw.raise_()
            mw.activateWindow()
            path, _ = QFileDialog.getOpenFileName(
                mw, core.FIRST_AID_DIALOG_TITLE, start, 'PDF (*.pdf)')
        finally:
            self._plusFirstAidPicking = False
        if not path:
            return {'cancelled': True}
        self._plusFirstAidSavePath(path)
        return self._plusFirstAidStatus()  # starts indexing the new PDF


    @plus_api()
    def firstAidFind(self, tags):
        tags = core.validate_first_aid_tags(tags)
        path = self._plusFirstAidPath()
        fa = firstaid.current(path, self._plusFirstAidIndexPath())
        status = firstaid.status_of(path, fa)
        pages = {}
        if status['ready']:
            # the collection's own tags, read once per PDF for AnKing's order
            pages = fa.pages_for(tags, lambda: self.collection().tags.all())
        return {'ready': status['ready'], 'progress': status['progress'],
                'near': firstaid.NEAR, 'pageCount': status['pageCount'],
                'pages': pages}


    @plus_api()
    def firstAidPage(self, page, tag=None):
        page = core.validate_first_aid_page(page)
        tag = core.validate_first_aid_tag(tag)
        if not firstaid.available():
            raise core.PlusError('unsupported_format',
                                 "this Anki can't read PDFs (PyQt6.QtPdf is not available)")
        path = self._plusFirstAidPath()
        if not path:
            raise core.PlusError('not_found',
                                 'no First Aid PDF is chosen yet - call firstAidPick')
        # index=False: drawing a page starts no indexing (read-only)
        fa = firstaid.current(path, self._plusFirstAidIndexPath(), index=False)
        if fa is None:
            raise core.PlusError('not_found',
                                 'the First Aid PDF is not there any more: {} - call '
                                 'firstAidPick'.format(os.path.basename(path)))
        chain = firstaid.topic_of(tag) if tag else None
        try:
            png, label, pageCount = fa.render(page, firstaid.headings_of(chain) if chain else [])
        except firstaid.PageOutOfRange as e:
            raise core.first_aid_page_range_error(e.page_count) from None
        except firstaid.PdfProblem as e:
            if e.problem == firstaid.MISSING:
                raise core.PlusError('not_found',
                                     'the First Aid PDF is not there any more: {} - call '
                                     'firstAidPick'.format(os.path.basename(path))) from None
            raise core.PlusError('unsupported_format', str(e)) from None
        return {'type': 'image/png', 'data': base64.b64encode(png).decode('ascii'),
                'page': page, 'label': label, 'pageCount': pageCount}


    # guard_sync stays on: quitting mid-syncNow would cut the sync off, so a
    # running job refuses with the retryable [sync_in_progress] (SPEC 25.2)
    @plus_api()
    def restartAnki(self, syncOnClose=False, dryRun=False):
        if not isinstance(syncOnClose, bool):
            raise core.PlusError('invalid_param', 'invalid parameter: syncOnClose: boolean required')
        if not isinstance(dryRun, bool):
            raise core.PlusError('invalid_param', 'invalid parameter: dryRun: boolean required')
        if sys.platform != 'darwin':
            raise core.PlusError('validation_error', RESTART_NOT_MACOS_MESSAGE)
        mw = util.aqt.mw
        if mw is None:
            raise core.PlusError('collection_unavailable', RESTART_NO_WINDOW_MESSAGE)
        if getattr(self, '_plusRestart', None) is not None:
            return {'scheduled': False, 'reason': 'already_scheduled', 'pid': os.getpid()}

        relaunch = _restart_relaunch_target(sys.executable)
        # on the profile screen there is no profile to read the setting from
        reopenSyncs = bool(mw.col is not None and mw.pm.auto_syncing_enabled()
                           and mw.pm.sync_auth() is not None)
        if dryRun:
            return {'dryRun': True, 'wouldRestart': True, 'pid': os.getpid(),
                    'relaunch': relaunch, 'syncOnClose': syncOnClose,
                    'reopenSyncs': reopenSyncs, 'giveUpSecs': RESTART_GIVE_UP_SECS}

        argv = (['/bin/sh', '-c', RESTART_HELPER_SCRIPT, 'agent-connect-restart',
                 str(os.getpid()), str(RESTART_GIVE_UP_SECS)]
                + _restart_open_argv(relaunch))
        try:
            helper = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, close_fds=True,
                                      start_new_session=True)
        except OSError as e:
            # nothing is closed yet: Anki carries on as if never asked
            raise core.PlusError('internal', 'could not start the helper that reopens '
                                 'Anki, so Anki was not closed: {}'.format(e)) from e
        self._plusRestart = {'helper': helper, 'syncOnClose': syncOnClose}
        from aqt.qt import QTimer
        QTimer.singleShot(RESTART_CLOSE_DELAY_MS, self._plusRestartClose)
        # still running once the helper has given up = the quit was cancelled
        QTimer.singleShot((RESTART_GIVE_UP_SECS + 5) * 1000, self._plusRestartAbandoned)
        return {'scheduled': True, 'pid': os.getpid(), 'relaunch': relaunch,
                'syncOnClose': syncOnClose, 'reopenSyncs': reopenSyncs,
                'closeInMs': RESTART_CLOSE_DELAY_MS, 'giveUpSecs': RESTART_GIVE_UP_SECS}


    def _plusRestartClose(self):
        mw = util.aqt.mw
        if mw is None or getattr(self, '_plusRestart', None) is None:
            return
        if not self._plusRestart['syncOnClose']:
            # aqt asks mw.can_auto_sync() on the way out; an instance attribute
            # shadows the method for this quit only (_plusRestartAbandoned
            # removes it again if the human cancels the quit)
            mw.can_auto_sync = lambda: False
        mw.close()  # Anki's own quit path, as if the human closed the window


    def _plusRestartAbandoned(self):
        pending = getattr(self, '_plusRestart', None)
        if pending is None:
            return
        self._plusRestart = None
        mw = util.aqt.mw
        if mw is not None:
            mw.__dict__.pop('can_auto_sync', None)
        pending['helper'].poll()  # reap the helper, which gave up by now

    def _plusInfoHeader(self):
        return {
            'name': 'Agent Connect',
            'version': core.PLUS_VERSION,
            'specRevision': core.PLUS_SPEC_REVISION,
            'apiVersion': util.setting('apiVersion'),
        }

    def _plusInfoBrief(self):
        info = self._plusInfoHeader()
        info['detail'] = 'brief'
        info['actions'] = {name: core.brief_summary(
            core.PLUS_ACTION_SUMMARIES.get(name, ''))
            for name in core.PLUS_ACTIONS}
        info['recipes'] = [recipe['name'] for recipe in core.PLUS_RECIPES]
        info['effectiveConfig'] = self.plusInfo()['effectiveConfig']
        info['instance'] = {'pid': os.getpid(), 'loadedMs': _LOADED_MS}
        if os.path.isdir(TOOLS_DIR):  # the helper scripts ship in the download (rev 25)
            info['tools'] = dict(TOOLS_HELP, dir=TOOLS_DIR)
        info['next'] = core.PLUS_INFO_BRIEF_NEXT
        return info

    def _plusInfoFor(self, actions):
        if isinstance(actions, str):
            actions = [actions]
        if not isinstance(actions, list) or not actions or not all(
                isinstance(name, str) for name in actions):
            raise core.PlusError(
                'invalid_param',
                'invalid parameter: actions: non-empty list of action '
                'names required')
        full = self.plusInfo()
        docs, upstream, unknown = {}, {}, []
        for name in actions:
            if name in full['actionDocs']:
                docs[name] = full['actionDocs'][name]
                continue
            method = getattr(self, name, None)
            if callable(method) and getattr(method, 'api', False):
                # an upstream AnkiConnect action: signature only, the
                # upstream docs carry the rest
                upstream[name] = {'params': _signature_string(method),
                                  'docs': core.DOCS_UPSTREAM}
            else:
                unknown.append(name)
        if unknown:
            hints = {name: difflib.get_close_matches(
                name, core.PLUS_ACTIONS, n=3, cutoff=0.5) for name in unknown}
            raise core.PlusError(
                'invalid_param',
                'invalid parameter: actions: unknown {} (close matches: {})'
                .format(unknown, hints))
        wanted = set(docs) | set(upstream)
        info = self._plusInfoHeader()
        info['actionDocs'] = docs
        if upstream:
            info['upstreamActions'] = upstream
        # every code's retryable flag is tiny; the long meanings stay in
        # the full payload
        info['errorCodes'] = {code: {'retryable': retryable}
                              for code, retryable in
                              core.PLUS_ERROR_CODES.items()}
        info['errorPrefixNote'] = core.PLUS_ERROR_PREFIX_NOTE
        info['recipes'] = [dict(recipe) for recipe in core.PLUS_RECIPES
                           if any(name in recipe['description']
                                  or name in json.dumps(recipe.get('example'))
                                  for name in wanted)]
        return info

    #
    # Collection doctor (SPEC 37, rev 24): logic in mechanic.py
    #

    @plus_api()
    def collectionOverview(self, limit=50):
        return mechanic.collection_overview(self.collection(), limit=limit)


    @plus_api()
    def collectionDoctor(self, deckName=None, checks=None, sampleLimit=20):
        return mechanic.collection_doctor(self.collection(), deck_name=deckName,
                                          checks=checks, sample_limit=sampleLimit)


    @plus_api()
    def findDuplicateNotes(self, fieldName, search='', tagDuplicates=False, limit=100,
                           dryRun=False, undoLabel=None):
        return mechanic.find_duplicate_notes(self.collection(), fieldName, search=search,
                                             tag_duplicates=tagDuplicates, limit=limit,
                                             dry_run=dryRun, undo_label=undoLabel)


    @plus_api()
    def leechReport(self, deckName=None, minLapses=None, limit=20):
        return mechanic.leech_report(self.collection(), deck_name=deckName,
                                     min_lapses=minLapses, limit=limit)


    @plus_api()
    def checkDatabase(self, dryRun=False, acceptFullSync=False):
        result = mechanic.check_database(self.collection(), dry_run=dryRun,
                                         accept_full_sync=acceptFullSync)
        if not dryRun:
            # what Anki's own Tools > Check Database does afterwards (aqt/dbcheck.py)
            mw = getattr(util.aqt, 'mw', None)
            if mw is not None and getattr(mw, 'reset', None) is not None:
                try:
                    mw.reset()
                except Exception:
                    pass
        return result


    @plus_api()
    def checkMedia(self, dryRun=False, limit=100):
        return mechanic.check_media(self.collection(), dry_run=dryRun, limit=limit)


    @plus_api()
    def trashUnusedMedia(self, names=None, dryRun=False, limit=100):
        return mechanic.trash_unused_media(self.collection(), names=names, dry_run=dryRun,
                                           limit=limit)


    @plus_api()
    def restoreTrashedMedia(self, dryRun=False, limit=100):
        return mechanic.restore_trashed_media(self.collection(), dry_run=dryRun, limit=limit)


    @plus_api()
    def workloadForecast(self, days=30, deckName=None):
        return mechanic.workload_forecast(self.collection(), days=days, deck_name=deckName)


    # guard_sync=False: pure reflection over module constants and the wrapper
    # signatures — no collection access at all, and discoverability must keep
    # working before a profile is open and during a sync (SPEC 4.9, 25.2)
    @plus_api(guard_sync=False)
    def plusInfo(self, detail='full', actions=None):
        # Token budget (SPEC 39): the full payload is ~20-30k tokens and an
        # agent pays for it on every later turn of its chat. detail='brief'
        # returns names + one-line summaries (~2k tokens); actions=[...]
        # returns the full docs for just those actions. Default unchanged.
        if detail not in ('full', 'brief'):
            raise core.PlusError(
                'invalid_param',
                "invalid parameter: detail: 'full' or 'brief' required")
        if actions is not None:
            return self._plusInfoFor(actions)
        if detail == 'brief':
            return self._plusInfoBrief()
        # actionDocs = the discoverability surface (SPEC 4.9): one-line summary
        # from core.PLUS_ACTION_SUMMARIES + params read live off the wrapper
        # signatures at call time. No collection access — plusInfo must keep
        # working before a profile is open.
        # 'returns' (revision 13): actionDocs used to document INPUTS only, so
        # callers guessed output shapes and took KeyErrors against the real
        # ones. Static sketches from core.PLUS_ACTION_RETURNS — the signatures
        # are read live, but a return shape is not introspectable.
        actionDocs = {}
        for name in core.PLUS_ACTIONS:
            actionDocs[name] = {
                'summary': core.PLUS_ACTION_SUMMARIES.get(name, ''),
                'params': _signature_string(getattr(self, name)),
                'returns': core.PLUS_ACTION_RETURNS.get(name, ''),
            }
            # 'preserves' (SPEC 31.1, revision 18): what a side-effectful
            # action does NOT touch. Only actions with side effects carry
            # the key — read-only actions' summaries already say read-only.
            preserves = core.PLUS_ACTION_PRESERVES.get(name)
            if preserves is not None:
                actionDocs[name]['preserves'] = preserves
        # errorCodes (revision 13): the full wire vocabulary with retryable
        # read from the single source of truth (core.PLUS_ERROR_CODES) plus
        # reachable/meaning, so a client can build its retry table at runtime
        # instead of hardcoding the SPEC's table.
        errorCodes = {}
        for code, retryable in core.PLUS_ERROR_CODES.items():
            doc = core.PLUS_ERROR_CODE_DOCS.get(code, {})
            errorCodes[code] = {
                'retryable': retryable,
                'reachable': doc.get('reachable', True),
                'meaning': doc.get('meaning', ''),
            }
        return {
            'name': 'Agent Connect',
            'version': core.PLUS_VERSION,
            # the SPEC revision this build implements (revision 15+). Both
            # fields move whenever DEFAULT BEHAVIOR changes, so a client that
            # caches plusInfo has a machine-readable signal instead of having
            # to diff prose (revision 15 fix pass).
            'specRevision': core.PLUS_SPEC_REVISION,
            'apiVersion': util.setting('apiVersion'),
            'actions': list(core.PLUS_ACTIONS),
            'actionDocs': actionDocs,
            'errorCodes': errorCodes,
            # effectiveConfig (SPEC 31.3, revision 18): the SPEC 27 knobs
            # RESOLVED for this install at call time, through the very ladder
            # the write actions use (_resolve_suspension_config), so what
            # this reports is by construction what the next parameterless
            # bulkAddNotes/bulkSetDueDate will do. Headless (no aqt.mw): the
            # shipped defaults, source 'shipped_default'. Config reads only —
            # still works before a profile is open (addonManager needs no
            # collection).
            'effectiveConfig': {
                core.CONFIG_SUSPEND_NEW_CARDS: _effective_config_entry(
                    core.CONFIG_SUSPEND_NEW_CARDS,
                    core.DEFAULT_SUSPEND_NEW_CARDS),
                core.CONFIG_PRESERVE_SUSPENDED: _effective_config_entry(
                    core.CONFIG_PRESERVE_SUSPENDED,
                    core.DEFAULT_PRESERVE_SUSPENDED_ON_RESCHEDULE),
                # test bench (rev 24, SPEC 36): same boolean ladder
                devtools.DEVTOOLS_CONFIG_KEY: _effective_config_entry(
                    devtools.DEVTOOLS_CONFIG_KEY, devtools.DEFAULT_DEVTOOLS),
                devtools.AGENT_LOG_CONFIG_KEY: _effective_config_entry(
                    devtools.AGENT_LOG_CONFIG_KEY, devtools.DEFAULT_AGENT_LOG),
            },
            # which Anki process answered (SPEC 35): a new pid after
            # restartAnki means the reopened Anki is up
            'instance': {'pid': os.getpid(), 'loadedMs': _LOADED_MS},
            # where the '[code] ' prefix and the errorCode/retryable response
            # fields do and do NOT apply (Plus + unknown-action vs upstream)
            'errorPrefixNote': core.PLUS_ERROR_PREFIX_NOTE,
            # named call patterns callers repeatedly failed to discover from
            # per-action docs alone (SPEC 4.9, revision 10)
            'recipes': [dict(recipe) for recipe in core.PLUS_RECIPES],
            'docs': {
                'plus': core.DOCS_PLUS,
                'upstream': core.DOCS_UPSTREAM,
                'upstreamSource': core.DOCS_UPSTREAM_SOURCE,
            },
        }


    # --- test bench (rev 24): SPEC 36 -------------------------------------
    # Logic and Qt helpers live in devtools.py; these wrappers validate,
    # gate (devTools) and shape small replies. All run on the main thread.

    def _plusDevToolsOn(self):
        try:
            return util.setting(devtools.DEVTOOLS_CONFIG_KEY) is True
        except Exception:
            return False


    def _plusGate(self, action):
        devtools.gate(self._plusDevToolsOn(), action)


    def _plusMainWindow(self):
        mw = util.aqt.mw
        if mw is None:
            raise core.PlusError('collection_unavailable',
                                 "Anki's main window is not up yet - retry in a moment")
        return mw


    def _plusAddonFolder(self, folder):
        devtools.check_str(folder, 'folder')
        manager = self._plusMainWindow().addonManager
        folders = manager.allAddons()
        if folder not in folders:
            raise core.PlusError('not_found', 'no add-on folder {} (installed: {})'.format(
                folder, ', '.join(devtools.capped(folders))))
        return manager


    def _plusIsSelf(self, folder):
        return folder in devtools.SELF_FOLDERS or folder == __name__.split('.')[0]


    def _plusAgentLogRecord(self, action, params, result):
        """Called once per successful request by the dispatcher (SPEC 36.9).
        Never raises: the audit log must not break a reply."""
        try:
            if not devtools.should_log(action, params):
                return
            try:
                if util.setting(devtools.AGENT_LOG_CONFIG_KEY) is False:
                    return
            except Exception:
                pass
            devtools.AGENT_LOG.append(devtools.agent_log_entry(action, params, result))
        except Exception:
            pass


    @plus_api()
    def guiScreenshot(self, target='main', title=None, path=None, maxWidth=None,
                      returnBase64=False, overlays=True):
        mw = self._plusMainWindow()
        devtools.check_bool(returnBase64, 'returnBase64')
        devtools.check_bool(overlays, 'overlays')
        if maxWidth is not None:
            maxWidth = devtools.check_int(maxWidth, 'maxWidth', 16, 20000)
        if title is not None and target != 'window':
            raise core.PlusError('invalid_param', "invalid parameter: title: only with target 'window'")
        if target == 'main':
            widget = mw
        elif target == 'active':
            widget = devtools.active_window(mw)
        elif target == 'window':
            widget = self._plusOneWindow(devtools.check_str(title, 'title'), mw, True)
        else:
            raise core.PlusError('invalid_param',
                                 "invalid parameter: target: 'main', 'active' or 'window' required")
        out = devtools.check_screenshot_path(path) if path is not None else None
        drawn = devtools.overlay_windows(widget, mw) if overlays else []
        png, width, height = devtools.grab_png(widget, maxWidth, drawn)
        if out is None:
            out = devtools.default_screenshot_path()
        with open(out, 'wb') as fh:
            fh.write(png)
        if path is None:
            devtools.prune_screenshots()
        result = {'path': out, 'width': width, 'height': height, 'target': target,
                  'windowTitle': widget.windowTitle(),
                  'overlays': [w.windowTitle() or type(w).__name__ for w in drawn]}
        if returnBase64:
            result['data'] = base64.b64encode(png).decode('ascii')
        return result


    def _plusOneWindow(self, title, mw, include_main):
        matches = devtools.find_windows(title, mw, include_main)
        if not matches:
            if not include_main and devtools.find_windows(title, mw, True):
                raise core.PlusError('validation_error', "that is Anki's main window; use "
                                     "guiExitAnki to quit, or name a dialog")
            raise core.PlusError('not_found', 'no visible window titled like {!r} (open: {})'.format(
                title, ', '.join(repr(w.windowTitle()) for w in devtools.visible_windows()[:20])))
        if len(matches) > 1:
            raise core.PlusError('validation_error', '{} windows match {!r}: {} - be more specific'
                                 .format(len(matches), title,
                                         ', '.join(repr(w.windowTitle()) for w in matches[:20])))
        return matches[0]


    @plus_api()
    def guiWindows(self):
        mw = self._plusMainWindow()
        from aqt.qt import QApplication
        rows = [devtools.window_info(w, mw) for w in devtools.visible_windows()]
        modal = QApplication.activeModalWidget()
        return {'windows': rows[:devtools.WINDOWS_CAP], 'total': len(rows),
                'truncated': len(rows) > devtools.WINDOWS_CAP, 'mainState': mw.state,
                'activeModal': modal.windowTitle() if modal is not None else None}


    # A short nested event loop with a hard deadline (<= 10 s) waits for the
    # page's answer, so one call returns the value. The server keeps answering
    # other requests meanwhile (as during firstAidPick's dialog); a second
    # guiWebEval while one waits is refused rather than nested (SPEC 36.3).
    @plus_api()
    def guiWebEval(self, js, target='reviewer', timeoutMs=5000):
        self._plusGate('guiWebEval')
        devtools.check_str(js, 'js')
        if len(js) > devtools.WEB_EVAL_JS_CAP:
            raise core.PlusError('invalid_param', 'invalid parameter: js: at most {} characters'
                                 .format(devtools.WEB_EVAL_JS_CAP))
        timeoutMs = devtools.check_int(timeoutMs, 'timeoutMs', 1, devtools.WEB_EVAL_TIMEOUT_MAX_MS)
        mw = self._plusMainWindow()
        if getattr(self, '_plusWebEvalBusy', False):
            raise core.PlusError('validation_error', 'another guiWebEval is still waiting for its '
                                 'page - retry when it returns')
        web, windowTitle = devtools.web_target(mw, target)
        started = time.monotonic()
        self._plusWebEvalBusy = True
        try:
            out = devtools.run_js(web, js, timeoutMs)
        finally:
            self._plusWebEvalBusy = False
        if not isinstance(out, dict):
            out = {'ok': True, 'value': out}
        out.update({'target': target, 'windowTitle': windowTitle,
                    'elapsedMs': int((time.monotonic() - started) * 1000)})
        return out


    @plus_api()
    def guiMenuAction(self, path):
        self._plusGate('guiMenuAction')
        devtools.check_str(path, 'path')
        mw = self._plusMainWindow()
        items = devtools.menu_items(mw.form.menubar)
        action = devtools.match_menu_path(path, items)
        if action is None:
            raise core.PlusError('not_found', 'no menu item {!r}; available: {}'.format(
                path, ', '.join('/'.join(labels) for labels, _ in items[:devtools.LIST_SAMPLE_CAP])))
        if not action.isEnabled():
            raise core.PlusError('validation_error', 'menu item {!r} is disabled right now'.format(path))
        labels = next(labels for labels, a in items if a is action)
        from aqt.qt import QTimer
        # deferred: a modal dialog it opens must not block this reply
        QTimer.singleShot(0, action.trigger)
        return {'path': '/'.join(labels), 'triggered': True,
                'checkable': action.isCheckable(),
                'checked': action.isChecked() if action.isCheckable() else None}


    @plus_api()
    def guiDialogAction(self, window, button=None, close=False):
        self._plusGate('guiDialogAction')
        devtools.check_str(window, 'window')
        devtools.check_bool(close, 'close')
        if (button is None) == (not close):
            raise core.PlusError('invalid_param',
                                 'invalid parameter: exactly one of button / close=true required')
        mw = self._plusMainWindow()
        target = self._plusOneWindow(window, mw, False)
        from aqt.qt import QTimer
        if close:
            QTimer.singleShot(0, target.close)  # deferred, like a human's click
            return {'window': target.windowTitle(), 'closed': True}
        devtools.check_str(button, 'button')
        buttons = devtools.dialog_buttons(target)
        labels = [devtools.display_label(b.text()) for b in buttons]
        index = devtools.match_button(button, labels)
        if index is None:
            raise core.PlusError('not_found', 'no single button {!r} in {!r}; buttons: {}'.format(
                button, target.windowTitle(), ', '.join(repr(x) for x in labels[:40])))
        if not buttons[index].isEnabled():
            raise core.PlusError('validation_error', 'button {!r} is disabled'.format(labels[index]))
        QTimer.singleShot(0, buttons[index].click)
        return {'window': target.windowTitle(), 'pressed': labels[index]}


    @plus_api()
    def addonList(self):
        manager = self._plusMainWindow().addonManager
        rows = []
        for folder in manager.allAddons():
            meta = manager.addon_meta(folder)
            path = manager.addonsFolder(folder)
            rows.append({'folder': folder, 'name': meta.human_name(),
                         'ankiwebId': meta.ankiweb_id(), 'enabled': bool(meta.enabled),
                         'compatible': bool(meta.compatible()),
                         'loaded': folder in sys.modules,
                         'modifiedMs': devtools.addon_modified_ms(path),
                         'hasConfig': os.path.isfile(os.path.join(path, 'config.json')),
                         'version': devtools.addon_version(path, manager.addonMeta(folder))})
        return {'addons': rows, 'total': len(rows)}


    @plus_api()
    def addonErrors(self, sinceMs=None, clear=False, limit=20):
        sinceMs = devtools.check_since(sinceMs)
        devtools.check_bool(clear, 'clear')
        limit = devtools.check_int(limit, 'limit', 1, devtools.ERROR_LIMIT_MAX)
        rows, total = devtools.CAPTURE.read(sinceMs, limit, clear)
        failed = []
        mw = util.aqt.mw
        if mw is not None:
            for meta in mw.addonManager.all_addon_meta():
                if meta.enabled and meta.compatible() and meta.dir_name not in sys.modules:
                    failed.append({'folder': meta.dir_name, 'name': meta.human_name()})
        return {'errors': rows, 'total': total, 'truncated': total > len(rows),
                'failedToLoad': failed, 'capturing': devtools.CAPTURE.hooked()}


    @plus_api()
    def addonConfig(self, folder, set=None, dryRun=False, allowNewKeys=False):
        manager = self._plusAddonFolder(folder)
        if set is None:
            config = manager.getConfig(folder)
            masked = []
            if config is not None and not self._plusDevToolsOn():
                config, masked = devtools.redact_secrets(config)
            return {'folder': folder, 'config': config, 'hasConfig': config is not None,
                    'redacted': masked}
        self._plusGate('addonConfig')
        devtools.check_bool(dryRun, 'dryRun')
        devtools.check_bool(allowNewKeys, 'allowNewKeys')
        if self._plusIsSelf(folder):
            raise core.PlusError('validation_error', "Agent Connect's own config (port, apiKey, "
                                 "devTools, agentLog) is the human's to change, in Tools > "
                                 "Add-ons > Config")
        newStored, after, diff = devtools.config_change(
            folder, manager.addonConfigDefaults(folder),
            manager.addonMeta(folder).get('config'), set, allowNewKeys)
        live = manager.configUpdatedAction(folder)
        result = {'folder': folder, 'config': after, 'changed': diff,
                  'restartRecommended': bool(diff) and live is None}
        if dryRun:
            result['dryRun'] = True
            return result
        result['appliedLive'] = False
        if diff:
            manager.writeConfig(folder, newStored)  # the user's saved keys + these
            if live is not None:
                try:
                    live(after)  # what Anki's own config editor does on Save
                    result['appliedLive'] = True
                except Exception as e:
                    result['liveUpdateError'] = str(e)[:500]
                    result['restartRecommended'] = True
        return result


    @plus_api()
    def addonSetEnabled(self, folder, enabled, dryRun=False):
        self._plusGate('addonSetEnabled')
        manager = self._plusAddonFolder(folder)
        devtools.check_bool(enabled, 'enabled')
        devtools.check_bool(dryRun, 'dryRun')
        if self._plusIsSelf(folder):
            raise core.PlusError('validation_error', 'refusing to toggle Agent Connect itself: '
                                 'it would cut this API off')
        meta = manager.addon_meta(folder)
        changed = bool(meta.enabled) != enabled
        if enabled and changed:
            installed = manager.allAddons()
            clash = {d for d in meta.conflicts if d in installed and manager.isEnabled(d)}
            clash.update(manager.allAddonConflicts().get(folder, []))
            if clash:
                # Anki would disable them and show a dialog; that is the human's call
                raise core.PlusError('validation_error', '{} conflicts with enabled add-on(s): {}'
                                     .format(folder, ', '.join(sorted(clash))))
        if dryRun:
            return {'folder': folder, 'dryRun': True, 'wouldChange': changed,
                    'enabled': bool(meta.enabled)}
        if changed:
            manager.toggleEnabled(folder, enable=enabled)
        return {'folder': folder, 'enabled': bool(manager.isEnabled(folder)),
                'changed': changed, 'restartRequired': changed}


    @plus_api()
    def agentLog(self, limit=50, sinceMs=None):
        limit = devtools.check_int(limit, 'limit', 1, devtools.AGENT_LOG_LIMIT_MAX)
        sinceMs = devtools.check_since(sinceMs)
        rows, total = devtools.AGENT_LOG.read(limit, sinceMs)
        try:
            enabled = util.setting(devtools.AGENT_LOG_CONFIG_KEY) is not False
        except Exception:
            enabled = devtools.DEFAULT_AGENT_LOG
        return {'entries': rows, 'total': total, 'truncated': total > len(rows),
                'enabled': enabled, 'file': devtools.AGENT_LOG_FILE}

    #
    # --- tuning (rev 24): SPEC 38 — presets, FSRS optimizer/simulator jobs,
    # note-type report, Change Note Type. Logic lives in tuning.py.
    #

    @plus_api()
    def deckPresetReport(self, includeParams=False):
        return tuning.deck_preset_report(self.collection(), include_params=includeParams)


    @plus_api()
    def updateDeckPreset(self, presetId=None, presetName=None, set=None, dryRun=False,
                         undoLabel=None):
        return tuning.update_deck_preset(self.collection(), preset_id=presetId,
                                         preset_name=presetName, set_values=set,
                                         dry_run=dryRun, undo_label=undoLabel)


    @plus_api()
    def assignDeckPreset(self, deckNames=None, deckIds=None, presetId=None, presetName=None,
                         includeSubdecks=False, dryRun=False, undoLabel=None):
        return tuning.assign_deck_preset(self.collection(), deck_names=deckNames,
                                         deck_ids=deckIds, preset_id=presetId,
                                         preset_name=presetName,
                                         include_subdecks=includeSubdecks,
                                         dry_run=dryRun, undo_label=undoLabel)


    @plus_api()
    def createDeckPreset(self, name, cloneFrom=None, dryRun=False, undoLabel=None):
        if cloneFrom is not None and not isinstance(cloneFrom, (int, str)) \
                or isinstance(cloneFrom, bool):
            raise core.PlusError('invalid_param',
                                 'invalid parameter: cloneFrom: preset id (int) or name (string) required')
        return tuning.create_deck_preset(
            self.collection(), name,
            clone_from_id=cloneFrom if isinstance(cloneFrom, int) else None,
            clone_from_name=cloneFrom if isinstance(cloneFrom, str) else None,
            dry_run=dryRun, undo_label=undoLabel)


    @plus_api()
    def noteTypeReport(self, limit=200, offset=0):
        return tuning.note_type_report(self.collection(), limit=limit, offset=offset)


    @plus_api()
    def changeNoteType(self, noteIds, newNoteType, fieldMap=None, templateMap=None,
                       dryRun=False, acceptFullSync=False, allowAnkiHubNotes=False,
                       undoLabel=None):
        return tuning.change_note_type(self.collection(), noteIds, newNoteType,
                                       field_map=fieldMap, template_map=templateMap,
                                       dry_run=dryRun, accept_full_sync=acceptFullSync,
                                       allow_ankihub_notes=allowAnkiHubNotes,
                                       undo_label=undoLabel)


    # FSRS jobs. The optimizer and simulator are long backend calls, so they run
    # the way aqt runs its own background ops: mw.taskman.run_in_background with
    # uses_collection=True (Anki's collection worker), and the HTTP answer is a
    # jobId to poll with fsrsJobStatus. Anything that WRITES (fsrsOptimize
    # apply=true) happens afterwards in on_done, which taskman runs on the main
    # thread. The job dict is touched only on the main thread (like syncNow's).

    def _plusFsrsJobs(self):
        state = getattr(self, '_plusFsrsJobState', None)
        if state is None:
            state = self._plusFsrsJobState = {'order': [], 'jobs': {}}
        return state


    def _plusFsrsSubmit(self, kind, plan, work, finish):
        state = self._plusFsrsJobs()
        for job in state['jobs'].values():
            if job['state'] == 'running':
                return {'started': False, 'reason': 'job_running', 'jobId': job['jobId']}
        collection = self.collection()
        mw = self.window()
        job = {'jobId': uuid.uuid4().hex[:12], 'kind': kind, 'state': 'running',
               'startedMs': int(time.time() * 1000), 'finishedMs': None,
               'result': None, 'error': None}
        state['jobs'][job['jobId']] = job
        state['order'].append(job['jobId'])
        while len(state['order']) > FSRS_JOBS_KEPT:
            state['jobs'].pop(state['order'].pop(0), None)

        def onDone(future):
            # main thread (marshalled by taskman)
            try:
                job['result'] = finish(future.result())
                job['state'] = 'done'
            except _FsrsJobError as e:
                job['result'] = e.result
                job['error'] = {'code': e.code, 'message': e.message}
                job['state'] = 'error'
            except core.PlusError as e:
                job['error'] = {'code': e.code, 'message': e.message}
                job['state'] = 'error'
            except Exception as e:
                job['error'] = {'code': 'internal', 'message': str(e)}
                job['state'] = 'error'
            finally:
                job['finishedMs'] = int(time.time() * 1000)

        mw.taskman.run_in_background(lambda: work(collection, plan), onDone,
                                     uses_collection=True)
        return {'started': True, 'jobId': job['jobId'], 'kind': kind}


    @plus_api()
    def fsrsOptimize(self, presetId=None, presetName=None, all=False, apply=False,
                     force=False, dryRun=False, undoLabel=None):
        for value, name in ((apply, 'apply'), (force, 'force'), (dryRun, 'dryRun')):
            if not isinstance(value, bool):
                raise core.PlusError('invalid_param',
                                     'invalid parameter: {}: boolean required'.format(name))
        if force and not apply:
            raise core.PlusError('invalid_param',
                                 'invalid parameter: force: only meaningful with apply=true')
        core.sanitize_undo_label(undoLabel)  # validate before any work
        collection = self.collection()
        plan = tuning.fsrs_optimize_plan(collection, preset_id=presetId,
                                         preset_name=presetName, all_presets=all)
        if dryRun:
            return {'dryRun': True, 'fsrsEnabled': plan['fsrsEnabled'], 'wouldOptimize': [
                {'presetId': p['presetId'], 'name': p['name'], 'search': p['search'],
                 'currentParamsCount': len(p['currentParams']),
                 'ignoreRevlogsBeforeMs': p['ignoreRevlogsBeforeMs']}
                for p in plan['presets']], 'apply': apply, 'undoEntry': None}

        started_path = self.collection().path

        def finish(results):
            # the job outlives the request: if the profile was switched while
            # it ran, these results belong to another collection (rev 24 review)
            if self.collection().path != started_path:
                raise core.PlusError('validation_error', 'the open profile changed while the '
                                     'optimizer ran; nothing was applied - run fsrsOptimize '
                                     'again in the profile you want')
            syncing = getattr(self, '_plusSyncJobState', None)
            if apply and syncing is not None and syncing.get('state') == 'syncing':
                raise core.PlusError('sync_in_progress', 'a sync started while the optimizer '
                                     'ran; nothing was applied - run fsrsOptimize again')
            out = tuning.fsrs_optimize_apply(self.collection(), plan, results, apply=apply,
                                             force=force, undo_label=undoLabel)
            out['fsrsEnabled'] = plan['fsrsEnabled']
            if not all and out['presets'][0]['decision'] == 'insufficient_reviews':
                row = out['presets'][0]
                raise _FsrsJobError('insufficient_reviews', (
                    "Anki's optimizer found too little review history in preset {!r} ({} "
                    'trainable reviews) to fit parameters; nothing was changed. Keep '
                    'reviewing (or check ignoreRevlogsBeforeDate / the preset search).').format(
                        row['name'], row['reviewCount']), out)
            return out

        return self._plusFsrsSubmit('fsrsOptimize', plan, tuning.fsrs_optimize_compute, finish)


    @plus_api()
    def fsrsSimulate(self, presetId=None, presetName=None, desiredRetention=None, days=365,
                     newCardsPerDay=None, reviewsPerDay=None, additionalNewCards=0,
                     series='none'):
        collection = self.collection()
        if desiredRetention is None:
            config = tuning.resolve_preset(collection, presetId, presetName)
            desiredRetention = round(config.config.desired_retention, 4)
        plan = tuning.fsrs_simulate_plan(
            collection, preset_id=presetId, preset_name=presetName,
            desired_retention=desiredRetention, days=days, new_cards_per_day=newCardsPerDay,
            reviews_per_day=reviewsPerDay, additional_new_cards=additionalNewCards,
            series=series)
        return self._plusFsrsSubmit('fsrsSimulate', plan, tuning.fsrs_simulate_run,
                                    lambda result: result)


    # guarded like the rest (refused, retryable, while a sync runs) although it
    # reads only this add-on's job dict: the sync guard's exempt set stays the four
    # actions that drive or observe the sync itself
    @plus_api()
    def fsrsJobStatus(self, jobId=None):
        state = self._plusFsrsJobs()
        if jobId is None:
            if not state['order']:
                raise core.PlusError('not_found', 'no FSRS job has run since Anki started')
            jobId = state['order'][-1]
        if not isinstance(jobId, str):
            raise core.PlusError('invalid_param', 'invalid parameter: jobId: string required')
        job = state['jobs'].get(jobId)
        if job is None:
            raise core.PlusError('not_found', 'FSRS job was not found (only the last {} are '
                                 'kept, and none survive a restart): {}'.format(FSRS_JOBS_KEPT, jobId))
        return dict(job)


FSRS_JOBS_KEPT = 10


class _FsrsJobError(Exception):
    """A job that finished with a coded failure AND a result worth keeping."""

    def __init__(self, code, message, result):
        super().__init__(message)
        self.code = code
        self.message = message
        self.result = result


def _addon_path_aliases():
    """realpath -> folder for symlinked add-on folders (a dev install), so
    addonErrors attributes their frames too."""
    mw = util.aqt.mw
    if mw is None:
        return {}
    root = mw.addonManager.addonsFolder()
    aliases = {}
    for name in os.listdir(root):
        path = os.path.join(root, name)
        real = os.path.realpath(path)
        if real != os.path.abspath(path):
            aliases[real] = name
    return aliases


def start_error_capture():
    """Install the addonErrors hooks (once, at add-on load; SPEC 36.6)."""
    devtools.CAPTURE.aliases_fn = _addon_path_aliases
    devtools.CAPTURE.install()
