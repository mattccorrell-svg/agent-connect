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

"""The collection doctor (SPEC 37): diagnose a whole collection in one call
and run the repairs Anki's Tools menu runs, safely and reportably.

Like core.py this module never imports aqt. It reuses core's audits (the
SPEC 20 integrity scan and orphan-media rule, SPEC 29 filtered-deck report,
SPEC 30 empty cards, SPEC 4.8 backup) instead of re-implementing them.
Raw SQL here is read-only SELECTs only (SPEC 37 lists them); every write
goes through Anki's own API.

Responses are built small on purpose: agents call collectionOverview and
collectionDoctor first, on huge collections, so every long list is capped
and carries its true total.
"""

import datetime
import hashlib
import os
import re
import time
import unicodedata

import anki.consts
import anki.utils
from anki.errors import SearchError

try:
    from . import core
except ImportError:  # loaded standalone by the headless suites
    import core

PlusError = core.PlusError

UNDO_TAG_DUPLICATES = 'Agent Connect: Tag Duplicates'

DOCTOR_CHECKS = (
    'databaseIntegrity', 'missingMedia', 'brokenClozes', 'emptyCards',
    'duplicateNotes', 'emptyFirstField', 'largeFields', 'leeches',
    'deckPresets', 'overdue', 'filteredDecks', 'emptyDecks', 'noteTypes',
    'unusedTags', 'unusedMedia', 'largeMedia',
)
# checks that cannot be narrowed to a deck: they are about the whole collection
COLLECTION_WIDE_CHECKS = ('databaseIntegrity', 'noteTypes', 'unusedTags',
                          'unusedMedia', 'largeMedia')
SEVERITY_ORDER = {'error': 0, 'warn': 1, 'info': 2}

LARGE_MEDIA_BYTES = 2 * 1024 * 1024
MEDIA_SYNC_LIMIT_BYTES = 100 * 1024 * 1024  # AnkiWeb skips bigger files
LARGE_FIELD_BYTES = 100 * 1024
OVERDUE_WARN_CARDS = 200
NEW_TO_REVIEW_RATIO = 10      # Anki's own deck-options warning
FSRS_OPTIMIZE_MIN_REVIEWS = 1000
RETENTION_RANGE = (0.80, 0.95)
MAX_IVL_MIN_DAYS = 365
DAY_MINUTES = 1440
NEW_DUE_LIMIT = 1000000       # Check Database warns at or above this position
SAMPLE_LIMIT_CAP = 500
LIST_LIMIT_CAP = 1000
FORECAST_DAYS_CAP = 365
FIELD_PREVIEW_CHARS = 120
TRASH_CHUNK = 500

# checkDatabase predictions whose fix Anki marks as a schema change (forces a
# full sync) — probe-verified on 26.9.4, see SPEC 37.5
FULL_SYNC_KINDS = ('orphanCards', 'missingTemplate', 'fieldCountMismatch',
                   'missingNotetype', 'badOdid')

# Anki's media filename rules (what Check Media renames). On macOS the NFC
# rule is moot (the filesystem is normalization-insensitive), so it is not
# predicted here.
_MEDIA_BAD_CHARS = frozenset('[]<>:"/?*^\\|')
_WINDOWS_RESERVED = frozenset(
    ['con', 'prn', 'aux', 'nul'] + ['com%d' % i for i in range(1, 10)]
    + ['lpt%d' % i for i in range(1, 10)])
MEDIA_NAME_MAX_BYTES = 120
_CLONE_RE = re.compile(r'^(?P<base>.+?)(?:-[0-9a-f]{5}| copy(?: \d+)?)$')
_HOME = '(case when odid != 0 then odid else did end)'
_HOME_C = '(case when c.odid != 0 then c.odid else c.did end)'
_RESTORE_RENAME_RE = re.compile(r'^(?P<stem>.*)-[0-9a-f]{40}(?P<ext>\.[^.]*)?$')


#
# small helpers
#

def _bool(value, name):
    if not isinstance(value, bool):
        raise PlusError('invalid_param', 'invalid parameter: {}: boolean required'.format(name))
    return value


def _int(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise PlusError('invalid_param', 'invalid parameter: {}: int {}..{} required'.format(
            name, low, high))
    return value


def _scope(col, deck_name):
    """None (whole collection) or the set of deck ids in deck_name's subtree."""
    if deck_name is None:
        return None
    if not isinstance(deck_name, str) or not deck_name:
        raise PlusError('invalid_param', 'invalid parameter: deckName: string required')
    did = col.decks.id_for_name(deck_name)
    if did is None:
        raise PlusError('deck_not_found', 'deck was not found: {}'.format(deck_name))
    return {int(x) for x in col.decks.deck_and_child_ids(did)}


def _in(ids):
    return ','.join(str(int(x)) for x in ids) or 'null'


def _scope_nids(col, scope):
    if scope is None:
        return col.db.list('select id from notes order by id')
    return col.db.list('select distinct nid from cards where {} in ({}) order by nid'.format(
        _HOME, _in(scope)))


def _media_listing(col):
    """({NFC name: bytes} for plain files, [subfolder names]) — read-only."""
    files, dirs = {}, []
    folder = col.media.dir()
    with os.scandir(folder) as it:
        for entry in it:
            if entry.is_dir(follow_symlinks=False):
                dirs.append(entry.name)
            elif entry.is_file():
                files[core._nfc(entry.name)] = entry.stat().st_size
    return files, sorted(dirs)


def _trash_folder(col):
    # Anki keeps trashed media beside the media folder (probe-verified)
    return os.path.join(os.path.dirname(col.media.dir()), 'media.trash')


def _trash_listing(col):
    folder = _trash_folder(col)
    out = {}
    if os.path.isdir(folder):
        with os.scandir(folder) as it:
            for entry in it:
                if entry.is_file():
                    out[entry.name] = entry.stat().st_size
    return out


def _media_name_invalid(name):
    """Would Anki's Check Media rename this file? (its filename rules)"""
    if any(c in _MEDIA_BAD_CHARS or ord(c) < 32 or ord(c) == 127 for c in name):
        return True
    if name.endswith(' ') or name.endswith('.'):
        return True
    if name.split('.', 1)[0].lower() in _WINDOWS_RESERVED:
        return True
    return len(name.encode('utf-8')) > MEDIA_NAME_MAX_BYTES


def _sha1(path):
    digest = hashlib.sha1()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def _cap(items, limit):
    items = list(items)
    return items[:limit], len(items) > limit


def _short(text):
    text = ' '.join(anki.utils.strip_html_media(text).split())
    return text if len(text) <= FIELD_PREVIEW_CHARS else text[:FIELD_PREVIEW_CHARS - 1] + '…'


def _clip(text, chars=80):
    return text if len(text) <= chars else text[:chars - 1] + '\u2026'


def _real_missing(rows):
    # an inline data: URI is not a missing file: Anki's Check Media extracts it
    # into a media file instead (probe-verified)
    return [row for row in rows if not row['filename'].lower().startswith('data:')]


def _inline_image_notes(col):
    return col.db.list("select id from notes where flds like '%src=\"data:%' "
                       "or flds like '%src=''data:%' order by id")


def _today_date(col):
    # the calendar date of Anki's current scheduling day (rollover-aware)
    return datetime.date.fromtimestamp(col.sched.day_cutoff - 86400).isoformat()


def _deck_presets(col):
    """{deck id: preset id} for regular decks, {preset id: preset dict}."""
    deck_conf = {}
    for deck in col.decks.all():
        if not deck.get('dyn'):
            deck_conf[int(deck['id'])] = int(deck.get('conf', 1))
    presets = {int(conf['id']): conf for conf in col.decks.all_config()}
    return deck_conf, presets


#
# collectionOverview
#

def collection_overview(col, limit=50):
    limit = _int(limit, 'limit', 1, LIST_LIMIT_CAP)
    import anki.buildinfo
    started = time.time()

    media, subfolders = _media_listing(col)
    trash = _trash_listing(col)
    queues = dict(col.db.all('select queue, count() from cards group by queue'))
    ls, mod, scm = col.db.first('select ls, mod, scm from col')

    # per-deck suspended/total by CURRENT deck (what the deck list counts)
    per_deck = {did: (total, susp or 0) for did, total, susp in col.db.all(
        'select did, count(), sum(queue = -1) from cards group by did')}
    rows = []

    def subtree(node, path):
        total, susp = per_deck.get(node.deck_id, (0, 0))
        for child in node.children:
            child_total, child_susp = subtree(child, path + [child.name])
            total += child_total
            susp += child_susp
        if path:
            rows.append((len(path), '::'.join(path), node, total, susp))
        return total, susp

    subtree(col.sched.deck_due_tree(), [])
    rows.sort(key=lambda r: (r[0], r[1].lower()))  # top-level decks first
    decks = []
    for depth, name, node, total, susp in rows[:limit]:
        row = {'name': name, 'new': node.new_count, 'learn': node.learn_count,
               'review': node.review_count, 'suspended': susp, 'total': total}
        if node.filtered:
            row['filtered'] = True
        decks.append(row)

    use = sorted(col.models.all_use_counts(), key=lambda m: (-m.use_count, m.name.lower()))
    note_types = []
    for entry in use[:limit]:
        model = col.models.get(entry.id)
        note_types.append({'name': entry.name, 'notes': entry.use_count,
                           'cloze': bool(model and model['type'] == anki.consts.MODEL_CLOZE)})

    deck_conf, presets = _deck_presets(col)
    names = {int(d.id): d.name for d in col.decks.all_names_and_ids()}
    using = {}
    for did, cid in deck_conf.items():
        using.setdefault(cid, []).append(names.get(did, str(did)))
    preset_rows = []
    for cid, conf in sorted(presets.items(), key=lambda kv: kv[1]['name'].lower()):
        users = sorted(using.get(cid, []), key=str.lower)
        preset_rows.append({'name': conf['name'], 'id': cid, 'deckCount': len(users),
                            'decks': users[:5],
                            'newPerDay': conf['new']['perDay'],
                            'reviewsPerDay': conf['rev']['perDay']})

    return {
        'ankiVersion': anki.buildinfo.version,
        'scheduler': 'v3' if col.v3_scheduler() else 'v{}'.format(col.sched_ver()),
        'fsrs': bool(col.get_config('fsrs', False)),
        'today': _today_date(col),
        'collectionBytes': os.path.getsize(col.path),
        'media': {'files': len(media), 'bytes': sum(media.values()),
                  'subfolders': len(subfolders),
                  'trashFiles': len(trash), 'trashBytes': sum(trash.values())},
        'notes': col.note_count(),
        'cards': col.card_count(),
        'cardsByQueue': {'new': queues.get(0, 0),
                         'learning': queues.get(1, 0) + queues.get(3, 0),
                         'review': queues.get(2, 0), 'suspended': queues.get(-1, 0),
                         'buried': queues.get(-2, 0) + queues.get(-3, 0)},
        'decks': decks, 'deckTotal': len(rows), 'decksTruncated': len(rows) > limit,
        'noteTypes': note_types, 'noteTypeTotal': len(use),
        'noteTypesTruncated': len(use) > limit,
        'presets': preset_rows[:limit], 'presetTotal': len(preset_rows),
        'presetsTruncated': len(preset_rows) > limit,
        'tags': len(col.tags.all()),
        'lastModifiedMs': mod, 'lastSyncMs': ls, 'schemaModifiedMs': scm,
        'elapsedMs': int((time.time() - started) * 1000),
    }


#
# collectionDoctor
#

class _Doctor:
    def __init__(self, col, deck_name, scope, sample_limit):
        self.col = col
        self.deck_name = deck_name
        self.scope = scope
        self.limit = sample_limit
        self.findings = []
        self._nids = None
        self._media = None
        self._scan = None

    # shared, computed once
    def nids(self):
        if self._nids is None:
            self._nids = _scope_nids(self.col, self.scope)
        return self._nids

    def media(self):
        if self._media is None:
            self._media = _media_listing(self.col)
        return self._media

    def scan(self):
        if self._scan is None:
            files = set(self.media()[0])
            self._scan = core._integrity_scan(self.col, self.nids(), files)
        return self._scan

    def in_scope_nids(self, nids):
        if self.scope is None:
            return list(nids)
        keep = set(self.nids())
        return [n for n in nids if n in keep]

    def add(self, check, kind, severity, ids, id_type, summary, fix=None, hint=None,
            count=None, breakdown=None):
        ids = list(ids)
        count = len(ids) if count is None else count
        if not count:
            return
        sample = ids[:self.limit]
        finding = {'check': check, 'kind': kind, 'severity': severity, 'count': count,
                   'summary': summary, 'idType': id_type, 'sampleIds': sample,
                   'truncated': count > len(sample), 'fix': fix, 'manualHint': hint}
        if breakdown:
            items = list(breakdown.items())
            if all(isinstance(v, int) for _, v in items):
                items.sort(key=lambda kv: (-kv[1], str(kv[0])))
            finding['breakdown'] = {_clip(str(k)): v for k, v in items[:self.limit]}
        self.findings.append(finding)

    def deck_param(self):
        return {'deckName': self.deck_name} if self.deck_name else {}


def _check_database_integrity(doc):
    col = doc.col
    decks = {int(d.id) for d in col.decks.all_names_and_ids()}
    filtered = {int(d['id']) for d in col.decks.all() if d.get('dyn')}
    fix = {'action': 'checkDatabase', 'params': {'dryRun': True}}
    full = ' Fixing it forces a full sync.'

    ids = col.db.list('select id from cards where did not in ({}) order by id'.format(_in(decks)))
    doc.add('databaseIntegrity', 'missingDeck', 'error', ids, 'card',
            '{} cards sit in a deck that does not exist.'.format(len(ids)), fix=fix)

    ids = col.db.list(
        'select id from cards where (odid != 0 and (odid not in ({d}) or did not in ({f}))) '
        'or (odid = 0 and did in ({f})) order by id'.format(d=_in(decks), f=_in(filtered)))
    doc.add('databaseIntegrity', 'badOdid', 'error', ids, 'card',
            '{} cards have broken filtered-deck bookkeeping (home deck id).'.format(len(ids)) + full,
            fix=fix)

    ids = col.db.list('select id from cards where nid not in (select id from notes) order by id')
    doc.add('databaseIntegrity', 'orphanCards', 'error', ids, 'card',
            '{} cards belong to no note.'.format(len(ids)) + full, fix=fix)

    models = {}
    for mid in col.db.list('select distinct mid from notes'):
        models[mid] = col.models.get(mid)
    missing = [mid for mid, model in models.items() if model is None]
    ids = col.db.list('select id from notes where mid in ({}) order by id'.format(_in(missing))) \
        if missing else []
    doc.add('databaseIntegrity', 'missingNotetype', 'error', ids, 'note',
            '{} notes use a note type that does not exist.'.format(len(ids)) + full, fix=fix)

    bad = []
    for mid, count, nf in col.db.all(
            "select mid, count(), length(flds) - length(replace(flds, char(31), '')) + 1 "
            "from notes group by mid, 3"):
        model = models.get(mid)
        if model is not None and nf != len(model['flds']):
            bad.append((mid, nf))
    ids = []
    for mid, nf in bad:
        ids += col.db.list(
            "select id from notes where mid = ? and "
            "length(flds) - length(replace(flds, char(31), '')) + 1 = ? order by id", mid, nf)
    doc.add('databaseIntegrity', 'fieldCountMismatch', 'error', ids, 'note',
            '{} notes have a different number of fields than their note type.'.format(len(ids))
            + full, fix=fix)

    ids = []
    for mid, ord_ in col.db.all('select distinct n.mid, c.ord from cards c join notes n '
                                'on n.id = c.nid'):
        model = models.get(mid)
        if model is not None and model['type'] != anki.consts.MODEL_CLOZE \
                and ord_ >= len(model['tmpls']):
            ids += col.db.list('select c.id from cards c join notes n on n.id = c.nid '
                               'where n.mid = ? and c.ord = ? order by c.id', mid, ord_)
    doc.add('databaseIntegrity', 'missingTemplate', 'error', ids, 'card',
            '{} cards point at a card template that no longer exists.'.format(len(ids)) + full,
            fix=fix)

    ids = col.db.list('select id from cards where type = 0 and due >= ? order by id',
                      NEW_DUE_LIMIT)
    doc.add('databaseIntegrity', 'duePositionTooHigh', 'warn', ids, 'card',
            '{} new cards have a queue position of 1,000,000 or more.'.format(len(ids)),
            hint='Browse: select them, Cards > Reposition (start 0).')


def _check_missing_media(doc):
    missing = _real_missing(doc.scan()[0])
    nids = list(dict.fromkeys(row['noteId'] for row in missing))
    files = {}
    for row in missing:
        files[row['filename']] = files.get(row['filename'], 0) + 1
    doc.add('missingMedia', 'missingMedia', 'error', nids, 'note',
            '{} notes reference {} media files that are not in the media folder.'.format(
                len(nids), len(files)),
            fix={'action': 'checkMedia', 'params': {'dryRun': True}},
            hint='Re-add the files (storeMediaFilesBulk) or edit the references; '
                 'checkMedia dryRun lists the missing names.',
            breakdown=files)


def _check_broken_clozes(doc):
    _, unbalanced, mismatch, without = doc.scan()
    nids = list(dict.fromkeys(row['noteId'] for row in unbalanced))
    doc.add('brokenClozes', 'unbalancedCloze', 'warn', nids, 'note',
            '{} notes have a cloze opening {{{{c1:: without its closing }}}}.'.format(len(nids)),
            hint='Edit the field so every {{cN:: has a matching }}.')
    extra = [row['noteId'] for row in mismatch if set(row['actualOrds']) - set(row['expectedOrds'])]
    doc.add('brokenClozes', 'cardsWithoutCloze', 'warn', extra, 'note',
            '{} cloze notes have cards whose cloze number is gone (empty cards).'.format(len(extra)),
            fix={'action': 'deleteEmptyCards', 'params': {'noteIds': extra[:doc.limit],
                                                          'dryRun': True}})
    gone = [row['noteId'] for row in mismatch if set(row['expectedOrds']) - set(row['actualOrds'])]
    doc.add('brokenClozes', 'missingClozeCards', 'warn', gone, 'note',
            '{} cloze notes are missing the card for one of their cloze numbers.'.format(len(gone)),
            fix={'action': 'checkDatabase', 'params': {'dryRun': True}},
            hint='Check Database regenerates the missing cards.')
    doc.add('brokenClozes', 'noClozeNumbers', 'warn', without, 'note',
            '{} cloze-type notes contain no cloze deletion.'.format(len(without)),
            hint='Add a {{c1::...}} deletion, or change the note type.')


def _check_empty_cards(doc):
    report = core.get_empty_cards(doc.col, deck_name=doc.deck_name)
    nids = [n['noteId'] for n in report['notes']]
    cards = sum(len(n['willDeleteCards']) for n in report['notes'])
    fix = ({'action': 'getEmptyCards', 'params': doc.deck_param()} if doc.deck_name
           else {'action': 'deleteEmptyCards', 'params': {'dryRun': True}})
    doc.add('emptyCards', 'emptyCards', 'warn', nids, 'note',
            '{} notes have {} empty cards to delete.'.format(len(nids), cards), fix=fix,
            hint='Scoped: pass getEmptyCards\' note ids to deleteEmptyCards.' if doc.deck_name
            else None)


def _check_duplicates(doc):
    col = doc.col
    groups = col.db.all('select mid, csum, group_concat(id) from notes group by mid, csum '
                        'having count() > 1')
    if not groups:
        return
    scoped = set(doc.nids()) if doc.scope is not None else None
    dup_groups, by_type, first_field = [], {}, {}
    for mid, _csum, joined in groups:
        nids = sorted(int(x) for x in joined.split(','))
        values = {}
        for nid, flds in col.db.all('select id, flds from notes where id in ({})'.format(
                _in(nids))):
            key = anki.utils.strip_html_media(flds.split('\x1f', 1)[0]).strip()
            if key:
                values.setdefault(key, []).append(nid)
        model = col.models.get(mid)
        name = model['name'] if model else str(mid)
        for same in values.values():
            if len(same) > 1 and (scoped is None or any(n in scoped for n in same)):
                dup_groups.append(sorted(same))
                by_type[name] = by_type.get(name, 0) + 1
                if model:
                    first_field[name] = model['flds'][0]['name']
    if not dup_groups:
        return
    dup_groups.sort(key=lambda g: (-len(g), g[0]))
    notes = sum(len(g) for g in dup_groups)
    top = max(by_type.items(), key=lambda kv: kv[1])[0]
    from anki.collection import SearchNode
    fix = None
    if top in first_field:
        fix = {'action': 'findDuplicateNotes',
               'params': {'fieldName': first_field[top],
                          'search': col.build_search_string(SearchNode(note=top))}}
    doc.add('duplicateNotes', 'duplicateNotes', 'warn',
            [nid for g in dup_groups for nid in g], 'note',
            '{} groups of duplicate notes ({} notes; same note type and first field).'.format(
                len(dup_groups), notes),
            fix=fix, count=notes, breakdown=by_type,
            hint='Review each group; delete or merge by hand. tagDuplicates=true tags them for '
                 'the Browser.')


def _check_first_field_and_large(doc, want_empty, want_large):
    col = doc.col
    if want_empty:
        empty = []
        for nid, first in col.db.all(
                "select id, substr(flds, 1, instr(flds || char(31), char(31)) - 1) "
                "from notes order by id"):
            if not first.strip() or not anki.utils.strip_html_media(first).strip():
                empty.append(nid)
        empty = doc.in_scope_nids(empty)
        doc.add('emptyFirstField', 'emptyFirstField', 'warn', empty, 'note',
                '{} notes have an empty first field.'.format(len(empty)),
                hint='Fill or delete them in the Browser (search nid:<ids>).')
    if want_large:
        large, base64 = [], 0
        for nid, flds in col.db.all('select id, flds from notes where length(cast(flds as blob)) '
                                    '> ? order by id', LARGE_FIELD_BYTES):
            big = [v for v in flds.split('\x1f') if len(v.encode('utf-8')) > LARGE_FIELD_BYTES]
            if big:
                large.append(nid)
                if any(';base64,' in v for v in big):
                    base64 += 1
        large = doc.in_scope_nids(large)
        doc.add('largeFields', 'largeFields', 'warn', large, 'note',
                '{} notes have a field over 100 KB ({} contain base64-pasted images).'.format(
                    len(large), base64),
                fix={'action': 'checkMedia', 'params': {'dryRun': True}} if base64 else None,
                hint='Anki\'s Check Media turns pasted base64 images into media files and '
                     'rewrites those notes; otherwise trim the field. Big fields slow search '
                     'and sync.')


def _check_leeches(doc):
    cids = _leech_card_ids(doc.col, doc.scope, None)
    doc.add('leeches', 'leeches', 'warn', cids, 'card',
            '{} leech cards (leech tag, or lapses at the preset\'s leech threshold).'.format(
                len(cids)),
            fix={'action': 'leechReport', 'params': doc.deck_param()})


def _check_presets(doc):
    col = doc.col
    deck_conf, presets = _deck_presets(col)
    used = {cid for did, cid in deck_conf.items() if doc.scope is None or did in doc.scope}
    fsrs = bool(col.get_config('fsrs', False))
    issues = {}

    def flag(kind, conf, value):
        issues.setdefault(kind, {})[conf['name']] = value

    revlog_by_conf = None
    for cid in sorted(used):
        conf = presets.get(cid)
        if conf is None:
            continue
        new, rev = conf['new']['perDay'], conf['rev']['perDay']
        if new > 0 and rev < new * NEW_TO_REVIEW_RATIO:
            flag('newVsReviewLimit', conf, '{} new / {} reviews'.format(new, rev))
        if conf['rev'].get('maxIvl', 36500) < MAX_IVL_MIN_DAYS:
            flag('maxIntervalShort', conf, conf['rev']['maxIvl'])
        if not fsrs:
            continue
        steps = list(conf['new'].get('delays', [])) + list(conf['lapse'].get('delays', []))
        if any(step >= DAY_MINUTES for step in steps):
            flag('learningStepsDayFsrs', conf, max(steps))
        retention = conf.get('desiredRetention', 0.9)
        if not RETENTION_RANGE[0] <= retention <= RETENTION_RANGE[1]:
            flag('retentionOutOfRange', conf, retention)
        if not any(conf.get(k) for k in ('fsrsParams6', 'fsrsParams5', 'fsrsWeights')):
            if revlog_by_conf is None:
                revlog_by_conf = {}
                for home, count in col.db.all(
                        'select {}, count() from revlog r join cards c on c.id = r.cid '
                        'where r.type < 4 group by 1'.format(_HOME_C)):
                    key = deck_conf.get(home)
                    revlog_by_conf[key] = revlog_by_conf.get(key, 0) + count
            reviews = revlog_by_conf.get(cid, 0)
            if reviews >= FSRS_OPTIMIZE_MIN_REVIEWS:
                flag('fsrsNotOptimized', conf, reviews)

    texts = {
        'newVsReviewLimit': ('warn', 'presets allow many new cards for their review limit '
                             '(Anki suggests reviews/day >= 10 x new/day).',
                             'Deck Options > Daily Limits: raise Maximum reviews/day or lower '
                             'New cards/day.'),
        'maxIntervalShort': ('info', 'presets cap the maximum interval under a year.',
                             'Deck Options > Advanced > Maximum interval.'),
        'learningStepsDayFsrs': ('warn', 'presets use (re)learning steps of 1 day or more with '
                                 'FSRS on (FSRS should schedule day-long gaps itself).',
                                 'Deck Options > Learning/Relearning steps: keep steps under 1d.'),
        'retentionOutOfRange': ('warn', 'presets set desired retention outside 0.80-0.95.',
                                'Deck Options > FSRS > Desired retention.'),
        'fsrsNotOptimized': ('info', 'presets run FSRS on default parameters despite enough '
                             'review history to optimize.',
                             'Deck Options > FSRS > Optimize.'),
    }
    for kind, by_name in issues.items():
        severity, text, hint = texts[kind]
        doc.add('deckPresets', kind, severity, sorted(by_name, key=str.lower), 'preset',
                '{} {}'.format(len(by_name), text), hint=hint, breakdown=by_name)


def _check_overdue(doc):
    col = doc.col
    where = '' if doc.scope is None else ' and {} in ({})'.format(_HOME, _in(doc.scope))
    rows = col.db.all(
        'select id, (case when odid != 0 and odue != 0 then odue else due end) as d '
        'from cards where queue in (2, 3) and d < ?{} order by d, id'.format(where),
        col.sched.today)
    if not rows:
        return
    oldest = col.sched.today - rows[0][1]
    severity = 'warn' if len(rows) >= OVERDUE_WARN_CARDS else 'info'
    params = {'days': 30}
    params.update(doc.deck_param())
    doc.add('overdue', 'overdue', severity, [r[0] for r in rows], 'card',
            '{} review/learning cards are overdue (oldest by {} days).'.format(len(rows), oldest),
            fix={'action': 'workloadForecast', 'params': params},
            hint='Review them, or spread a big backlog with bulkSetDueDate (e.g. days "0-14").')


def _check_filtered(doc):
    report = core.filtered_deck_report(doc.col, deck_name=doc.deck_name)
    rows = [r for r in report['filteredDecks'] if r['cardCount']]
    if not rows:
        return
    rows.sort(key=lambda r: -r['cardCount'])
    doc.add('filteredDecks', 'cardsInFilteredDecks', 'info', [r['filteredDeck'] for r in rows],
            'deck', '{} cards sit in {} filtered decks (normal while cramming; a deck export '
            'refuses them).'.format(report['totalCards'], len(rows)),
            count=report['totalCards'],
            fix={'action': 'emptyFilteredDeck',
                 'params': {'deckName': rows[0]['filteredDeck'], 'dryRun': True}},
            breakdown={r['filteredDeck']: r['cardCount'] for r in rows})


def _check_empty_decks(doc):
    col = doc.col
    decks = col.decks.all()
    by_id = {int(d['id']): d for d in decks}
    occupied = set(col.db.list('select distinct did from cards'))
    occupied |= set(col.db.list('select distinct odid from cards where odid != 0'))
    occupied |= {did for did, d in by_id.items() if d.get('dyn')}  # keep filters' parents
    busy = set()
    for did in occupied:
        deck = by_id.get(did)
        if deck is None:
            continue
        parts = deck['name'].split('::')
        for i in range(1, len(parts) + 1):
            busy.add('::'.join(parts[:i]).lower())
    candidates = {deck['name'].lower(): deck['name'] for did, deck in by_id.items()
                  if not deck.get('dyn') and did != 1 and deck['name'].lower() not in busy
                  and (doc.scope is None or did in doc.scope)}
    # top-most only: deleting a listed deck removes its (also empty) subdecks
    empty = sorted((name for key, name in candidates.items()
                    if '::' not in key or key.rsplit('::', 1)[0] not in candidates),
                   key=str.lower)
    doc.add('emptyDecks', 'emptyDecks', 'info', empty, 'deck',
            '{} decks hold no cards (listed top-most; subdecks included).'.format(len(empty)),
            fix={'action': 'deleteDecks', 'params': {'decks': empty[:doc.limit], 'cardsToo': True}},
            hint='They hold no cards, so deleting them loses no cards (upstream deleteDecks).')


def _check_note_types(doc):
    col = doc.col
    import anki.stdmodels
    use = list(col.models.all_use_counts())
    names = {m.name.lower() for m in use}
    # a stock type under its stock name (Basic, Cloze, ...) is part of every
    # collection: unused is normal there. originalStockKind cannot tell them
    # apart, because every new note type is born from a stock one.
    stock = {name for name, _ in anki.stdmodels.get_stock_notetypes(col)}
    unused, clones = [], []
    for entry in use:
        clone = _CLONE_RE.match(entry.name)
        is_clone = bool(clone and clone.group('base').lower() in names)
        if is_clone:
            clones.append(entry.name)
        if entry.use_count == 0 and entry.name not in stock:
            unused.append(entry.name)
    doc.add('noteTypes', 'unusedNoteTypes', 'info', sorted(unused, key=str.lower), 'notetype',
            '{} note types have no notes.'.format(len(unused)),
            hint='Tools > Manage Note Types > Delete.')
    doc.add('noteTypes', 'cloneNoteTypes', 'info', sorted(clones, key=str.lower), 'notetype',
            '{} note types look like import clones of another (name-xxxxx).'.format(len(clones)),
            hint='Move their notes to the original (Browse > Change Note Type), then delete '
                 'the clone in Manage Note Types.')


def _check_unused_tags(doc):
    col = doc.col
    used = set()
    for tags in col.db.list("select distinct tags from notes where tags != ''"):
        for tag in tags.split():
            parts = tag.lower().split('::')
            for i in range(1, len(parts) + 1):
                used.add('::'.join(parts[:i]))
    unused = sorted((t for t in col.tags.all() if t.lower() not in used), key=str.lower)
    doc.add('unusedTags', 'unusedTags', 'info', unused, 'tag',
            '{} registered tags are on no note.'.format(len(unused)),
            fix={'action': 'clearUnusedTags', 'params': {}})


def _check_unused_media(doc):
    files = doc.media()[0]
    unused = core._unused_media_names(doc.col, set(files))
    size = sum(files.get(n, 0) for n in unused)
    doc.add('unusedMedia', 'unusedMedia', 'info', unused, 'file',
            '{} media files ({} bytes) are used by no note or template.'.format(len(unused), size),
            fix={'action': 'trashUnusedMedia', 'params': {'dryRun': True}})


def _check_large_media(doc):
    files = doc.media()[0]
    big = sorted((n for n, s in files.items() if s > LARGE_MEDIA_BYTES), key=lambda n: -files[n])
    huge = sum(1 for n in big if files[n] > MEDIA_SYNC_LIMIT_BYTES)
    doc.add('largeMedia', 'largeMedia', 'info', big, 'file',
            '{} media files are over 2 MB ({} bytes in all; {} over 100 MB, which AnkiWeb will '
            'not sync).'.format(len(big), sum(files[n] for n in big), huge),
            hint='Compress or resize them outside Anki, keeping the same file names.')


_RUNNERS = {
    'databaseIntegrity': _check_database_integrity,
    'missingMedia': _check_missing_media,
    'brokenClozes': _check_broken_clozes,
    'emptyCards': _check_empty_cards,
    'duplicateNotes': _check_duplicates,
    'leeches': _check_leeches,
    'deckPresets': _check_presets,
    'overdue': _check_overdue,
    'filteredDecks': _check_filtered,
    'emptyDecks': _check_empty_decks,
    'noteTypes': _check_note_types,
    'unusedTags': _check_unused_tags,
    'unusedMedia': _check_unused_media,
    'largeMedia': _check_large_media,
}


def collection_doctor(col, deck_name=None, checks=None, sample_limit=20):
    started = time.time()
    sample_limit = _int(sample_limit, 'sampleLimit', 0, SAMPLE_LIMIT_CAP)
    if checks is None:
        wanted = list(DOCTOR_CHECKS)
    else:
        if not isinstance(checks, list) or not checks or \
                not all(isinstance(c, str) for c in checks):
            raise PlusError('invalid_param', 'invalid parameter: checks: non-empty list of '
                            'check names required')
        unknown = [c for c in checks if c not in DOCTOR_CHECKS]
        if unknown:
            raise PlusError('invalid_param', 'invalid parameter: checks: unknown {}; valid: '
                            '{}'.format(', '.join(unknown), ', '.join(DOCTOR_CHECKS)))
        wanted = [c for c in DOCTOR_CHECKS if c in checks]
    scope = _scope(col, deck_name)
    doc = _Doctor(col, deck_name, scope, sample_limit)
    for check in wanted:
        if check in ('emptyFirstField', 'largeFields'):
            continue
        _RUNNERS[check](doc)
    if 'emptyFirstField' in wanted or 'largeFields' in wanted:
        _check_first_field_and_large(doc, 'emptyFirstField' in wanted, 'largeFields' in wanted)
    order = {c: i for i, c in enumerate(DOCTOR_CHECKS)}
    doc.findings.sort(key=lambda f: (SEVERITY_ORDER[f['severity']], order[f['check']]))
    counts = {'error': 0, 'warn': 0, 'info': 0}
    for finding in doc.findings:
        counts[finding['severity']] += 1
    out = {'scope': deck_name, 'checks': wanted, 'findings': doc.findings,
           'counts': counts, 'healthy': counts['error'] == 0 and counts['warn'] == 0,
           'notesInScope': col.note_count() if scope is None else len(doc.nids()),
           'elapsedMs': int((time.time() - started) * 1000)}
    if deck_name is not None:
        out['collectionWide'] = [c for c in wanted if c in COLLECTION_WIDE_CHECKS]
    return out


#
# leeches
#

def _leech_card_ids(col, scope, min_lapses):
    """Card ids that are leeches: tagged 'leech' (Anki's own marker), or with
    lapses >= the leech threshold of their HOME deck's preset (min_lapses
    overrides it). Sorted by lapses desc, then id."""
    deck_conf, presets = _deck_presets(col)
    where = '' if scope is None else ' and {} in ({})'.format(_HOME, _in(scope))
    if min_lapses is None:
        floor = min((c['lapse'].get('leechFails', 8) for c in presets.values()), default=8)
    else:
        floor = min_lapses
    out = {}
    for cid, home, lapses in col.db.all(
            'select id, {h}, lapses from cards where lapses >= ?{w}'.format(h=_HOME, w=where),
            max(floor, 1)):
        if min_lapses is None:
            conf = presets.get(deck_conf.get(home, 1)) or {}
            threshold = conf.get('lapse', {}).get('leechFails', 8)
            if threshold <= 0 or lapses < threshold:
                continue
        out[cid] = lapses
    where_c = '' if scope is None else ' and {} in ({})'.format(_HOME_C, _in(scope))
    for cid, lapses in col.db.all(
            "select c.id, c.lapses from cards c join notes n on n.id = c.nid where "
            "(' ' || lower(n.tags) || ' ') like '% leech %'{}".format(where_c)):
        out.setdefault(cid, lapses)
    return [cid for cid, _ in sorted(out.items(), key=lambda kv: (-kv[1], kv[0]))]


def leech_report(col, deck_name=None, min_lapses=None, limit=20):
    limit = _int(limit, 'limit', 1, LIST_LIMIT_CAP)
    if min_lapses is not None:
        min_lapses = _int(min_lapses, 'minLapses', 1, 10000)
    scope = _scope(col, deck_name)
    cids = _leech_card_ids(col, scope, min_lapses)
    page = cids[:limit]
    last = dict(col.db.all('select cid, max(id) from revlog where cid in ({}) group by cid'.format(
        _in(page)))) if page else {}
    names = {int(d.id): d.name for d in col.decks.all_names_and_ids()}
    rows = []
    field_names = {}
    for cid in page:
        card = col.get_card(cid)
        note = card.note()
        mid = note.mid
        if mid not in field_names:
            field_names[mid] = [f['name'] for f in note.note_type()['flds']]
        fields = {}
        for name, value in zip(field_names[mid], note.fields):
            if value.strip() and len(fields) < 2:
                fields[name] = _short(value)
        row = {'cardId': cid, 'noteId': note.id,
               'deck': names.get(card.odid or card.did, str(card.odid or card.did)),
               'lapses': card.lapses, 'reps': card.reps,
               'suspended': card.queue == -1,
               'tagged': any(t.lower() == 'leech' for t in note.tags),
               'lastReviewMs': last.get(cid), 'fields': fields}
        state = card.memory_state
        if state is not None:
            row['difficultyPct'] = int(round((state.difficulty - 1) / 9 * 100))
            row['stabilityDays'] = round(state.stability, 1)
        elif card.factor:
            row['easePct'] = card.factor // 10
        rows.append(row)
    return {'cards': rows, 'total': len(cids), 'truncated': len(cids) > limit,
            'threshold': {'minLapses': min_lapses, 'perPreset': min_lapses is None}}


#
# workloadForecast
#

def workload_forecast(col, days=30, deck_name=None):
    days = _int(days, 'days', 1, FORECAST_DAYS_CAP)
    scope = _scope(col, deck_name)
    today = col.sched.today
    cutoff = col.sched.day_cutoff
    where = '' if scope is None else ' and {} in ({})'.format(_HOME, _in(scope))
    review = [0] * days
    learning = [0] * days
    overdue = {'review': 0, 'learning': 0}
    for queue, due, count in col.db.all(
            'select queue, (case when odid != 0 and odue != 0 then odue else due end), count() '
            'from cards where queue in (1, 2, 3){} group by 1, 2'.format(where)):
        if queue == 1:  # intraday learning: due is an epoch second
            if due < cutoff - 86400:
                overdue['learning'] += count
                continue
            day = 0 if due < cutoff else (due - cutoff) // 86400 + 1
            bucket = learning
        else:
            day = due - today
            bucket = review if queue == 2 else learning
            if day < 0:
                overdue['review' if queue == 2 else 'learning'] += count
                continue
        if day < days:
            bucket[day] += count
    return {'startDate': _today_date(col), 'days': days, 'review': review,
            'learning': learning, 'overdue': overdue,
            'total': sum(review) + sum(learning) + overdue['review'] + overdue['learning']}


#
# findDuplicateNotes
#

def find_duplicate_notes(col, field_name, search='', tag_duplicates=False, limit=100,
                         dry_run=False, undo_label=None):
    undo_name = core.sanitize_undo_label(undo_label) or UNDO_TAG_DUPLICATES
    if not isinstance(field_name, str) or not field_name.strip():
        raise PlusError('invalid_param', 'invalid parameter: fieldName: string required')
    if not isinstance(search, str):
        raise PlusError('invalid_param', 'invalid parameter: search: string required')
    _bool(tag_duplicates, 'tagDuplicates')
    _bool(dry_run, 'dryRun')
    limit = _int(limit, 'limit', 1, LIST_LIMIT_CAP)
    try:
        dupes = col.find_dupes(field_name, search)
    except SearchError as e:
        raise PlusError('invalid_param', 'invalid parameter: search: {}'.format(e)) from None
    groups = sorted(([v, sorted(n)] for v, n in dupes), key=lambda g: (-len(g[1]), g[0]))
    all_nids = sorted({nid for _, nids in groups for nid in nids})
    out = {'groups': [{'value': v if len(v) <= FIELD_PREVIEW_CHARS
                       else v[:FIELD_PREVIEW_CHARS - 1] + '…', 'noteIds': n}
                      for v, n in groups[:limit]],
           'totalGroups': len(groups), 'totalNotes': len(all_nids),
           'truncated': len(groups) > limit, 'undoEntry': None}
    if not tag_duplicates:
        return out
    tag = col.tr.browsing_duplicate()  # the GUI's own (translated) tag
    tagged_already = set()
    rows = col.db.all('select id, tags from notes where id in ({})'.format(
        _in(all_nids))) if all_nids else []
    for nid, tags in rows:
        if tag.lower() in (t.lower() for t in tags.split()):
            tagged_already.add(nid)
    to_tag = [nid for nid in all_nids if nid not in tagged_already]
    out['tag'] = tag
    out['alreadyTagged'] = len(tagged_already)
    if dry_run:
        out['wouldTag'] = len(to_tag)
        return out
    if not to_tag:
        out['tagged'] = 0
        return out
    target = col.add_custom_undo_entry(undo_name)
    try:
        changed = col.tags.bulk_add(to_tag, tag).count
        col.merge_undo_entries(target)
    except Exception as e:
        core._revert_batch(col, undo_name)
        raise PlusError('batch_reverted',
                        'findDuplicateNotes tagging failed (batch reverted): {}'.format(e))
    out['tagged'] = changed
    out['undoEntry'] = undo_name
    return out


#
# checkDatabase
#

def _backup_files(folder):
    if not os.path.isdir(folder):
        return {}
    return {e.name: e.stat().st_mtime for e in os.scandir(folder)
            if e.is_file() and e.name.endswith('.colpkg')}


def check_database(col, dry_run=False, sample_limit=20, accept_full_sync=False):
    _bool(dry_run, 'dryRun')
    _bool(accept_full_sync, 'acceptFullSync')
    ls, scm = col.db.first('select ls, scm from col')
    predicted = collection_doctor(col, checks=['databaseIntegrity', 'brokenClozes'],
                                  sample_limit=sample_limit)['findings']
    predicted = [f for f in predicted if f['check'] == 'databaseIntegrity'
                 or f['kind'] == 'missingClozeCards']
    full_sync_likely = any(f['kind'] in FULL_SYNC_KINDS for f in predicted)
    if dry_run:
        return {'dryRun': True, 'wouldBackup': True, 'predicted': predicted,
                'fullSyncLikely': full_sync_likely,
                'fullSyncRequiredNow': bool(scm > ls), 'undoEntry': None}
    if full_sync_likely and not accept_full_sync:
        # same contract as changeNoteType: a forced one-way full sync needs
        # the user's explicit yes (rev 24 review)
        raise PlusError('validation_error', 'Check Database would repair problems that force '
                        'the next AnkiWeb sync to be a one-way FULL sync (the whole collection '
                        'is uploaded or downloaded, overwriting the other side). Nothing '
                        'changed. Run dryRun=true to see them; pass acceptFullSync=true once '
                        'the user agrees')
    started = time.time()
    folder = os.path.join(os.path.dirname(col.path), 'backups')
    before = _backup_files(folder)
    # Anki's own Tools > Check Database backs up first (aqt/dbcheck.py); so do we,
    # and we refuse to run the check at all without a backup to roll back to
    created = core.create_backup(col, force=True)['created']
    after = _backup_files(folder)
    # only a backup made by THIS call counts (a same-second name collision
    # shows up as an existing name with a fresh mtime); an older .colpkg is
    # no rollback point for the state about to be repaired (rev 24 review)
    fresh = sorted((n for n in after
                    if n not in before or after[n] > before[n] or after[n] >= started - 1),
                   key=lambda n: after[n])
    if not (created and fresh):
        raise PlusError('validation_error', 'no fresh backup could be taken, so Check '
                        'Database was not run (nothing changed)')
    backup_path = os.path.join(folder, fresh[-1])
    problems, ok = col.fix_integrity()
    rebuilt = col.tr.database_check_rebuilt()
    lines = [line for line in problems.split('\n') if line.strip() and line != rebuilt]
    ls2, scm2 = col.db.first('select ls, scm from col')
    return {'ok': bool(ok), 'problems': lines, 'backupPath': backup_path,
            'backupCreated': True,
            'schemaChanged': scm2 != scm, 'fullSyncRequired': bool(scm2 > ls2),
            'undoEntry': None, 'elapsedMs': int((time.time() - started) * 1000)}


#
# checkMedia / trashUnusedMedia / restoreTrashedMedia
#

def _media_scan(col):
    files, dirs = _media_listing(col)
    unused = [n for n in core._unused_media_names(col, set(files)) if files.get(n, 0) > 0]
    nids = col.db.list('select id from notes order by id')
    missing_rows = _real_missing(core._integrity_scan(col, nids, set(files))[0])
    missing = sorted({row['filename'] for row in missing_rows})
    missing_notes = sorted({row['noteId'] for row in missing_rows})
    rename = sorted(n for n in files if _media_name_invalid(n))
    return files, dirs, unused, missing, missing_notes, rename


def check_media(col, dry_run=False, limit=100):
    _bool(dry_run, 'dryRun')
    limit = _int(limit, 'limit', 0, LIST_LIMIT_CAP)
    if dry_run:
        files, dirs, unused, missing, missing_notes, rename = _media_scan(col)
        out = {'dryRun': True}
        out.update(_media_lists(missing, missing_notes, unused, limit))
        out.update({'unusedBytes': sum(files[n] for n in unused),
                    'wouldRename': rename[:limit], 'wouldRenameCount': len(rename),
                    'wouldExtractInlineNotes': len(_inline_image_notes(col)),
                    'emptyFiles': sum(1 for s in files.values() if s == 0),
                    'subfolders': dirs[:limit], 'haveTrash': bool(_trash_listing(col)),
                    'undoEntry': None})
        out['truncated'] = out['truncated'] or len(rename) > limit or len(dirs) > limit
        return out
    folder = col.media.dir()
    before = {core._nfc(n) for n in os.listdir(folder)}
    hashes = {}
    for name in os.listdir(folder):
        if _media_name_invalid(name) and os.path.isfile(os.path.join(folder, name)):
            hashes[_sha1(os.path.join(folder, name))] = name
    # field CONTENT, not mod: a rename inside the note's creation second keeps mod
    note_flds = {nid: hash(flds) for nid, flds in col.db.all('select id, flds from notes')}
    scm = col.db.scalar('select scm from col')
    result = col.media.check()
    renamed = []
    for name in sorted(set(os.listdir(folder)) - set(before)):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            old = hashes.get(_sha1(path))
            if old is not None:
                renamed.append({'from': old, 'to': name})
    modified = sum(1 for nid, flds in col.db.all('select id, flds from notes')
                   if note_flds.get(nid) not in (None, hash(flds)))
    out = _media_lists(sorted(result.missing), sorted(result.missing_media_notes),
                       sorted(result.unused), limit)
    out.update({'renamed': renamed[:limit], 'renamedCount': len(renamed),
                'notesModified': modified, 'haveTrash': bool(result.have_trash),
                'schemaChanged': col.db.scalar('select scm from col') != scm,
                'undoEntry': None})
    out['truncated'] = out['truncated'] or len(renamed) > limit
    return out


def _media_lists(missing, missing_notes, unused, limit):
    return {'missing': missing[:limit], 'missingCount': len(missing),
            'missingNoteIds': missing_notes[:limit], 'missingNoteCount': len(missing_notes),
            'unused': unused[:limit], 'unusedCount': len(unused),
            'truncated': max(len(missing), len(missing_notes), len(unused)) > limit}


def _bare_media_name(name):
    return (isinstance(name, str) and name and name not in ('.', '..')
            and '/' not in name and '\\' not in name and '\x00' not in name)


def trash_unused_media(col, names=None, dry_run=False, limit=100):
    _bool(dry_run, 'dryRun')
    limit = _int(limit, 'limit', 0, LIST_LIMIT_CAP)
    if names is not None and (not isinstance(names, list)
                              or not all(isinstance(n, str) for n in names)):
        raise PlusError('invalid_param', 'invalid parameter: names: list of strings required')
    files = _media_listing(col)[0]
    unused = set(core._unused_media_names(col, set(files)))
    skipped = []
    if names is None:
        targets = sorted(unused)
    else:
        targets, refused = [], []
        for raw in dict.fromkeys(names):
            if not _bare_media_name(raw):
                raise PlusError('invalid_param', 'invalid parameter: names: bare media file '
                                'names only: {!r}'.format(raw))
            name = core._nfc(raw)
            if name not in files:
                skipped.append({'name': raw, 'reason': 'not in the media folder'})
            elif name in unused:
                targets.append(name)
            else:
                refused.append(raw)
        if refused:
            raise PlusError('validation_error', 'refusing to trash media that is still in use '
                            '(referenced by a note or template, or an _underscore/.dot file '
                            'Anki treats as in use) - nothing was moved: {}'.format(
                                ', '.join(refused[:20])))
    folder = _trash_folder(col)
    size = sum(files[n] for n in targets)
    if dry_run:
        return {'dryRun': True, 'wouldTrash': targets[:limit], 'count': len(targets),
                'bytes': size, 'truncated': len(targets) > limit, 'skipped': skipped,
                'trashFolder': folder, 'undoEntry': None}
    for start in range(0, len(targets), TRASH_CHUNK):
        col.media.trash_files(targets[start:start + TRASH_CHUNK])
    media_dir = col.media.dir()
    moved = [n for n in targets if not os.path.exists(os.path.join(media_dir, n))]
    left = [n for n in targets if n not in set(moved)]
    return {'trashed': moved[:limit], 'trashedCount': len(moved),
            'bytes': sum(files[n] for n in moved), 'truncated': len(moved) > limit,
            'notMoved': left[:limit], 'skipped': skipped, 'trashFolder': folder,
            'recoverWith': 'restoreTrashedMedia', 'undoEntry': None}


def restore_trashed_media(col, dry_run=False, limit=100):
    _bool(dry_run, 'dryRun')
    limit = _int(limit, 'limit', 0, LIST_LIMIT_CAP)
    trash = _trash_listing(col)
    media_dir = col.media.dir()
    trash_dir = _trash_folder(col)
    names = sorted(trash)
    conflicts = []
    for name in names:
        live = os.path.join(media_dir, name)
        if os.path.isfile(live) and (os.path.getsize(live) != trash[name]
                                     or _sha1(live) != _sha1(os.path.join(trash_dir, name))):
            conflicts.append(name)
    if dry_run:
        return {'dryRun': True, 'wouldRestore': names[:limit], 'count': len(names),
                'bytes': sum(trash.values()), 'conflicts': conflicts[:limit],
                'conflictCount': len(conflicts),
                'truncated': len(names) > limit or len(conflicts) > limit, 'undoEntry': None}
    if not names:
        return {'restored': [], 'restoredCount': 0, 'renamedOnConflict': [],
                'stillInTrash': 0, 'truncated': False, 'undoEntry': None}
    before = set(os.listdir(media_dir))
    col.media.restore_trash()
    new = sorted(set(os.listdir(media_dir)) - before)
    renamed = []
    for name in new:
        match = _RESTORE_RENAME_RE.match(name)
        if match and match.group('stem') + (match.group('ext') or '') in conflicts:
            renamed.append({'from': match.group('stem') + (match.group('ext') or ''), 'to': name})
    left = _trash_listing(col)
    # a trashed copy identical to the live file is dropped, not duplicated
    identical = sum(1 for n in names if n in before and n not in conflicts and n not in left)
    return {'restored': new[:limit], 'restoredCount': len(new),
            'alreadyPresent': identical, 'renamedOnConflict': renamed[:limit],
            'stillInTrash': len(left), 'truncated': len(new) > limit, 'undoEntry': None}
