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

"""Tuning and restructuring (SPEC 38): deck presets, the FSRS optimizer and
simulator, note-type report, Change Note Type.

Every write goes through the same backend op Anki's own screens use, so the
side effects are Anki's: presets are saved with update_deck_configs (the deck
options Save button, undoable as one step), and notes change type with
change_notetype_of_notes (Browse > Notes > Change Note Type, also undoable).
The upstream preset actions (saveDeckConfig, cloneDeckConfigId, setDeckConfigId)
use the legacy config calls, which are NOT undoable and wipe Anki's whole undo
history (probe-verified on 26.9.4) — that, plus validation, diffs and dry runs,
is why these exist.

Like core.py this module never imports aqt: plus.py runs the FSRS jobs on
Anki's collection worker; the functions here are plain and synchronous.
"""

import datetime
import math
import re

import anki.collection  # first: anki's own modules import in this order
from anki import deck_config_pb2, scheduler_pb2
from anki.decks import UpdateDeckConfigs
from anki.errors import InvalidInput

from . import core
from .core import PlusError

UNDO_UPDATE_PRESET = 'Agent Connect: Update Deck Preset'
UNDO_ASSIGN_PRESET = 'Agent Connect: Assign Deck Preset'
UNDO_CREATE_PRESET = 'Agent Connect: Create Deck Preset'
UNDO_FSRS_OPTIMIZE = 'Agent Connect: FSRS Optimize'
UNDO_CHANGE_NOTETYPE = 'Agent Connect: Change Note Type'

LIST_CAP = 20          # decks per preset in deckPresetReport
NOTETYPE_LIMIT = 200   # note types per noteTypeReport page (plus.py repeats the literal)
RETENTION_MIN = 0.70
RETENTION_MAX = 0.99
SIM_DAYS_MAX = 3650
SIM_RETENTIONS_MAX = 10
FSRS_PARAM_COUNT = 21  # FSRS-6, what this Anki's optimizer produces
ANKIHUB_FIELD = 'ankihub_id'
_CLONE_RE = re.compile(r'^(.*)-[0-9a-f]{5}$')

GATHER = {'deck': 0, 'deckThenRandomNotes': 5, 'lowestPosition': 1,
          'highestPosition': 2, 'randomNotes': 3, 'randomCards': 4}
SORT = {'template': 0, 'noSort': 1, 'templateThenRandom': 2,
        'randomNoteThenTemplate': 3, 'randomCard': 4}
REVIEW_ORDER = {'day': 0, 'dayThenDeck': 1, 'deckThenDay': 2,
                'intervalsAscending': 3, 'intervalsDescending': 4,
                'easeAscending': 5, 'easeDescending': 6,
                'retrievabilityAscending': 7, 'retrievabilityDescending': 11,
                'relativeOverdueness': 12, 'random': 8, 'added': 9,
                'reverseAdded': 10}
LEECH = {'suspend': 0, 'tagOnly': 1}

# camelCase key -> (proto field, kind, arg). kind: int (arg=(lo, hi)),
# float (arg=(lo, hi)), bool, enum (arg=name->value map), steps, params.
PRESET_KEYS = {
    'newPerDay': ('new_per_day', 'int', (0, 99999)),
    'reviewsPerDay': ('reviews_per_day', 'int', (0, 99999)),
    'learningSteps': ('learn_steps', 'steps', None),
    'relearningSteps': ('relearn_steps', 'steps', None),
    'maximumInterval': ('maximum_review_interval', 'int', (1, 36500)),
    'desiredRetention': ('desired_retention', 'float', (RETENTION_MIN, RETENTION_MAX)),
    'buryNew': ('bury_new', 'bool', None),
    'buryReviews': ('bury_reviews', 'bool', None),
    'buryInterdayLearning': ('bury_interday_learning', 'bool', None),
    'newCardGatherPriority': ('new_card_gather_priority', 'enum', GATHER),
    'newCardSortOrder': ('new_card_sort_order', 'enum', SORT),
    'reviewOrder': ('review_order', 'enum', REVIEW_ORDER),
    'leechThreshold': ('leech_threshold', 'int', (1, 9999)),
    'leechAction': ('leech_action', 'enum', LEECH),
    'graduatingIntervalGood': ('graduating_interval_good', 'int', (1, 36500)),
    'graduatingIntervalEasy': ('graduating_interval_easy', 'int', (1, 36500)),
    'minimumLapseInterval': ('minimum_lapse_interval', 'int', (1, 36500)),
    'fsrsParams': (None, 'params', None),
}
STEPS_MAX = 20
STEP_MAX_MINUTES = 525600  # one year


#
# small helpers
#

def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float (rev 24 review)
        return False


def _r(value, places=4):
    return round(float(value), places)


def _bad(name, why):
    return PlusError('invalid_param', 'invalid parameter: {}: {}'.format(name, why))


def _check_bool(value, name):
    if not isinstance(value, bool):
        raise _bad(name, 'boolean required')


def _effective_params(config):
    """The params FSRS would use for this preset (Anki prefers v6, then 5, 4)."""
    for field, version in (('fsrs_params_6', 6), ('fsrs_params_5', 5), ('fsrs_params_4', 4)):
        params = list(getattr(config, field))
        if params:
            return params, version
    return [], None


def _search_for_preset(col, name):
    # anki's own escaping for a name inside a search (wildcards, quotes,
    # backslashes), borrowed from the deck node: '"deck:x"' -> '"preset:x"'
    from anki.collection import SearchNode
    deck = col.build_search_string(SearchNode(deck=name))
    if deck.startswith('"deck:'):
        node = '"preset:' + deck[len('"deck:'):]
    elif deck.startswith('deck:'):
        node = 'preset:' + deck[len('deck:'):]
    else:  # pragma: no cover - anki always emits one of the two
        raise PlusError('internal', 'unexpected search form: {}'.format(deck))
    return '{} -is:suspended'.format(node)


def _any_normal_deck(col):
    for entry in col.decks.all_names_and_ids(include_filtered=False):
        return int(entry.id)
    raise PlusError('internal', 'collection has no regular deck')  # pragma: no cover


def _deck_conf_map(col):
    """{deck id: preset id} for every REGULAR deck, plus {deck id: name}."""
    conf, names = {}, {}
    for deck in col.decks.all():
        names[int(deck['id'])] = deck['name']
        if not deck.get('dyn'):
            conf[int(deck['id'])] = int(deck['conf'])
    return conf, names


def _configs_for_update(col, did=None):
    return col.decks.get_deck_configs_for_update(did if did is not None else _any_normal_deck(col))


def _all_presets(col):
    """[(DeckConfig proto, use_count)] in anki's own order, and the
    DeckConfigsForUpdate they came from (collection flags, defaults)."""
    dc = _configs_for_update(col)
    return [(entry.config, entry.use_count) for entry in dc.all_config], dc


def resolve_preset(col, preset_id=None, preset_name=None, presets=None):
    """Exactly one of presetId/presetName -> DeckConfig proto. Name: exact
    match first, then case-insensitive (refused if that is ambiguous)."""
    if (preset_id is None) == (preset_name is None):
        raise _bad('presetId', 'exactly one of presetId/presetName required')
    if presets is None:
        presets, _dc = _all_presets(col)
    if preset_id is not None:
        if not _is_int(preset_id):
            raise _bad('presetId', 'int required')
        for config, _count in presets:
            if config.id == preset_id:
                return config
        raise PlusError('not_found', 'deck preset was not found: {}'.format(preset_id))
    if not isinstance(preset_name, str) or not preset_name.strip():
        raise _bad('presetName', 'non-empty string required')
    exact = [c for c, _n in presets if c.name == preset_name]
    if exact:
        return exact[0]
    folded = [c for c, _n in presets if c.name.strip().casefold() == preset_name.strip().casefold()]
    if len(folded) == 1:
        return folded[0]
    if len(folded) > 1:
        raise PlusError('validation_error', 'more than one deck preset is named {!r}; use presetId'.format(preset_name))
    raise PlusError('not_found', 'deck preset was not found: {}'.format(preset_name))


def preset_settings(config, include_params=False):
    """The PRESET_KEYS view of one DeckConfig proto (what updateDeckPreset sets)."""
    inner = config.config
    out = {}
    for key, (field, kind, arg) in PRESET_KEYS.items():
        if kind == 'params':
            params, version = _effective_params(inner)
            out['fsrsParamsVersion'] = version
            out['fsrsParamsCount'] = len(params)
            if include_params:
                out['fsrsParams'] = [_r(p) for p in params]
            continue
        value = getattr(inner, field)
        if kind == 'float':
            value = _r(value)
        elif kind == 'steps':
            value = [_r(step) for step in value]
        elif kind == 'enum':
            names = {v: k for k, v in arg.items()}
            value = names.get(int(value), int(value))
        elif kind == 'int':
            value = int(value)
        else:
            value = bool(value)
        out[key] = value
    return out


def _validate_set(set_values):
    if not isinstance(set_values, dict) or not set_values:
        raise _bad('set', 'non-empty object required')
    unknown = sorted(k for k in set_values if k not in PRESET_KEYS)
    if unknown:
        raise _bad('set', 'unknown key(s) {}; supported: {}'.format(
            ', '.join(unknown), ', '.join(PRESET_KEYS)))
    clean = {}
    for key, value in set_values.items():
        _field, kind, arg = PRESET_KEYS[key]
        name = 'set.' + key
        if kind == 'int':
            if not _is_int(value) or not arg[0] <= value <= arg[1]:
                raise _bad(name, 'int {}-{} required'.format(*arg))
        elif kind == 'float':
            if not _is_num(value) or not arg[0] <= value <= arg[1]:
                raise _bad(name, 'number {:.2f}-{:.2f} required'.format(*arg))
            value = float(value)
        elif kind == 'bool':
            _check_bool(value, name)
        elif kind == 'enum':
            if not isinstance(value, str) or value not in arg:
                raise _bad(name, 'one of {} required'.format(', '.join(arg)))
        elif kind == 'steps':
            if not isinstance(value, list) or len(value) > STEPS_MAX or not all(
                    _is_num(step) and 0 < step <= STEP_MAX_MINUTES for step in value):
                raise _bad(name, 'list of up to {} step lengths in minutes (each > 0 and '
                                 '<= {}) required'.format(STEPS_MAX, STEP_MAX_MINUTES))
            value = [float(step) for step in value]
        elif kind == 'params':
            # FSRS parameters are all non-negative and none exceeds 100 (initial
            # stability's ceiling); Anki clamps each further on use
            if not isinstance(value, list) or len(value) not in (0, FSRS_PARAM_COUNT) \
                    or not all(_is_num(p) and 0 <= p <= 100 for p in value):
                raise _bad(name, '[] (clear: FSRS uses its defaults) or {} numbers, each '
                                 '0-100, required'.format(FSRS_PARAM_COUNT))
            value = [float(p) for p in value]
        clean[key] = value
    return clean


def _apply_set(config, clean):
    """Write validated values into a COPY of config; returns the copy."""
    new = deck_config_pb2.DeckConfig()
    new.CopyFrom(config)
    inner = new.config
    for key, value in clean.items():
        field, kind, arg = PRESET_KEYS[key]
        if kind == 'params':
            for name in ('fsrs_params_4', 'fsrs_params_5', 'fsrs_params_6'):
                del getattr(inner, name)[:]
            inner.fsrs_params_6.extend(value)
        elif kind == 'steps':
            del getattr(inner, field)[:]
            getattr(inner, field).extend(value)
        elif kind == 'enum':
            setattr(inner, field, arg[value])
        else:
            setattr(inner, field, value)
    return new


def _diff(old, new):
    old_view = preset_settings(old, include_params=True)
    new_view = preset_settings(new, include_params=True)
    changes = []
    for key in PRESET_KEYS:
        if old_view.get(key) != new_view.get(key):
            changes.append({'key': key, 'old': old_view.get(key), 'new': new_view.get(key)})
    return changes


def _save_configs(col, configs, target_did=None, mode=0):
    """ONE update_deck_configs call (the deck options Save) writing configs.

    The backend assigns the LAST config to target_did, sets that deck's limits
    and the collection-level options from the request; this passes the target
    deck's own limits and the current collection options straight back, and
    (unless target_did is given — assignment) picks a target whose CURRENT
    preset ends the list, so no deck changes preset."""
    configs = list(configs)
    if target_did is None:
        conf_map, _names = _deck_conf_map(col)
        ids = [c.id for c in configs]
        target_did = next((did for did, cid in conf_map.items() if cid in ids), None)
        if target_did is None:
            target_did = _any_normal_deck(col)
        current = conf_map[target_did]
        if current in ids:
            mine = configs.pop(ids.index(current))
            configs.append(mine)
        else:
            dc = _configs_for_update(col, target_did)
            own = next(e.config for e in dc.all_config if e.config.id == current)
            configs.append(own)
    dc = _configs_for_update(col, target_did)
    request = UpdateDeckConfigs(
        target_deck_id=target_did, configs=configs, removed_config_ids=[], mode=mode,
        card_state_customizer=dc.card_state_customizer, limits=dc.current_deck.limits,
        new_cards_ignore_review_limit=dc.new_cards_ignore_review_limit, fsrs=dc.fsrs,
        apply_all_parent_limits=dc.apply_all_parent_limits, fsrs_reschedule=False,
        fsrs_health_check=dc.fsrs_health_check)
    return col.decks.update_deck_configs(request)


def _in_undo(col, undo_name, action, ops):
    """Run ops (callables) merged into ONE custom undo entry; revert on error."""
    target = col.add_custom_undo_entry(undo_name)
    try:
        for op in ops:
            op()
        col.merge_undo_entries(target)
    except PlusError:
        core._revert_batch(col, undo_name)
        raise
    except Exception as e:
        core._revert_batch(col, undo_name)
        raise PlusError('batch_reverted', '{} failed (batch reverted): {}'.format(action, e))


#
# deckPresetReport (38.1)
#

def deck_preset_report(col, include_params=False):
    _check_bool(include_params, 'includeParams')
    presets, dc = _all_presets(col)
    conf_map, names = _deck_conf_map(col)
    users = {}
    for did, cid in conf_map.items():
        users.setdefault(cid, []).append(names[did])
    rows = []
    for config, use_count in presets:
        decks = sorted(users.get(config.id, []), key=str.casefold)
        row = {'id': config.id, 'name': config.name}
        row.update(preset_settings(config, include_params=include_params))
        row['decks'] = {'total': len(decks), 'names': decks[:LIST_CAP],
                        'truncated': len(decks) > LIST_CAP}
        rows.append(row)
    return {'fsrsEnabled': bool(dc.fsrs), 'presets': rows, 'total': len(rows),
            'supportedKeys': list(PRESET_KEYS)}


#
# updateDeckPreset (38.2)
#

def update_deck_preset(col, preset_id=None, preset_name=None, set_values=None,
                       dry_run=False, undo_label=None):
    undo_name = core.sanitize_undo_label(undo_label) or UNDO_UPDATE_PRESET
    _check_bool(dry_run, 'dryRun')
    clean = _validate_set(set_values)
    config = resolve_preset(col, preset_id, preset_name)
    new = _apply_set(config, clean)
    changes = _diff(config, new)
    base = {'presetId': config.id, 'name': config.name}
    if dry_run:
        base.update({'wouldChange': changes, 'undoEntry': None})
        return base
    if not changes:
        base.update({'changed': [], 'undoEntry': None})
        return base
    _in_undo(col, undo_name, 'updateDeckPreset', [lambda: _save_configs(col, [new])])
    after = resolve_preset(col, preset_id=config.id)
    base.update({'changed': _diff(config, after), 'undoEntry': undo_name})
    return base


#
# assignDeckPreset (38.3)
#

def assign_deck_preset(col, deck_names=None, deck_ids=None, preset_id=None,
                       preset_name=None, include_subdecks=False, dry_run=False,
                       undo_label=None):
    undo_name = core.sanitize_undo_label(undo_label) or UNDO_ASSIGN_PRESET
    _check_bool(include_subdecks, 'includeSubdecks')
    _check_bool(dry_run, 'dryRun')
    if (deck_names is None) == (deck_ids is None):
        raise _bad('deckNames', 'exactly one of deckNames/deckIds required')
    config = resolve_preset(col, preset_id, preset_name)
    conf_map, names = _deck_conf_map(col)
    targets = []
    if deck_names is not None:
        if not isinstance(deck_names, list) or not deck_names or \
                not all(isinstance(n, str) and n for n in deck_names):
            raise _bad('deckNames', 'non-empty list of strings required')
        for name in deck_names:
            did = col.decks.id_for_name(name)
            if did is None:
                raise PlusError('deck_not_found', 'deck was not found: {}'.format(name))
            targets.append(int(did))
    else:
        if not isinstance(deck_ids, list) or not deck_ids or not all(_is_int(d) for d in deck_ids):
            raise _bad('deckIds', 'non-empty list of ints required')
        for did in deck_ids:
            if did not in names:
                raise PlusError('deck_not_found', 'deck was not found: {}'.format(did))
            targets.append(did)
    targets = list(dict.fromkeys(targets))
    filtered = [names[d] for d in targets if d not in conf_map]
    if filtered:
        raise PlusError('validation_error', 'filtered decks have no options preset (they '
                        'schedule by their home decks\' presets): {}'.format(', '.join(filtered)))
    affected = set(targets)
    if include_subdecks:
        for did in targets:
            for child in col.decks.deck_and_child_ids(did):
                if int(child) in conf_map:  # filtered children have no preset
                    affected.add(int(child))
    changes = sorted(({'deck': names[d], 'deckId': d, 'oldPresetId': conf_map[d]}
                      for d in affected if conf_map[d] != config.id),
                     key=lambda c: c['deck'].casefold())
    unchanged = sorted((names[d] for d in affected if conf_map[d] == config.id), key=str.casefold)
    base = {'presetId': config.id, 'name': config.name}
    if dry_run:
        base.update({'wouldAssign': changes, 'alreadyUsing': unchanged, 'undoEntry': None})
        return base
    if not changes:
        base.update({'assigned': [], 'alreadyUsing': unchanged, 'undoEntry': None})
        return base
    # one NORMAL Save per deck that changes, merged into ONE undo entry. Not
    # APPLY_TO_CHILDREN: Anki's "Save to All Subdecks" also wipes every
    # subdeck's own limits (new/review/today-only overrides), and a per-deck
    # Save passes each deck's own limits straight back (rev 24 review)
    mode = deck_config_pb2.UPDATE_DECK_CONFIGS_MODE_NORMAL
    pending = [c['deckId'] for c in changes]
    _in_undo(col, undo_name, 'assignDeckPreset',
             [(lambda did=did: _save_configs(col, [resolve_preset(col, preset_id=config.id)],
                                             target_did=did, mode=mode)) for did in pending])
    after, _names = _deck_conf_map(col)
    landed = [dict(c, newPresetId=after.get(c['deckId'])) for c in changes]
    base.update({'assigned': landed, 'alreadyUsing': unchanged,
                 'allLanded': all(c['newPresetId'] == config.id for c in landed),
                 'undoEntry': undo_name})
    return base


#
# createDeckPreset (38.4)
#

def create_deck_preset(col, name, clone_from_id=None, clone_from_name=None,
                       dry_run=False, undo_label=None):
    undo_name = core.sanitize_undo_label(undo_label) or UNDO_CREATE_PRESET
    _check_bool(dry_run, 'dryRun')
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        raise _bad('name', 'non-empty string without leading/trailing whitespace required')
    presets, dc = _all_presets(col)
    if any(c.name.strip().casefold() == name.casefold() for c, _n in presets):
        raise PlusError('duplicate', 'deck preset already exists: {}'.format(name))
    if clone_from_id is None and clone_from_name is None:
        source, source_name = dc.defaults, None
    else:
        source = resolve_preset(col, clone_from_id, clone_from_name, presets=presets)
        source_name = source.name
    new = deck_config_pb2.DeckConfig()
    new.CopyFrom(source)
    new.id = 0
    new.name = name
    new.mtime_secs = 0
    new.usn = 0
    settings = preset_settings(new)
    if dry_run:
        return {'wouldCreate': name, 'clonedFrom': source_name, 'settings': settings,
                'undoEntry': None}
    before = {c.id for c, _n in presets}
    _in_undo(col, undo_name, 'createDeckPreset', [lambda: _save_configs(col, [new])])
    created = [c for c, _n in _all_presets(col)[0] if c.id not in before]
    if len(created) != 1:  # pragma: no cover - the op adds exactly one
        raise PlusError('internal', 'expected one new preset, found {}'.format(len(created)))
    return {'presetId': created[0].id, 'name': created[0].name, 'clonedFrom': source_name,
            'settings': preset_settings(created[0]), 'undoEntry': undo_name}


#
# fsrsOptimize (38.5) — plan (main thread), compute (worker), apply (main)
#

def _ignore_before_ms(config):
    text = config.config.ignore_revlogs_before_date
    if not text:
        return 0
    try:
        day = datetime.datetime.strptime(text, '%Y-%m-%d').replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return 0
    # the options screen parses the date the way JS Date('YYYY-MM-DD') does: UTC midnight
    return int(day.timestamp() * 1000)


def fsrs_optimize_plan(col, preset_id=None, preset_name=None, all_presets=False):
    _check_bool(all_presets, 'all')
    presets, dc = _all_presets(col)
    if all_presets:
        if preset_id is not None or preset_name is not None:
            raise _bad('all', 'all=true takes no presetId/presetName')
        chosen = [c for c, _n in presets]
    else:
        chosen = [resolve_preset(col, preset_id, preset_name, presets=presets)]
    plan = []
    for config in chosen:
        params, version = _effective_params(config.config)
        plan.append({
            'presetId': config.id, 'name': config.name,
            'search': config.config.param_search or _search_for_preset(col, config.name),
            'currentParams': params, 'currentParamsVersion': version,
            'ignoreRevlogsBeforeMs': _ignore_before_ms(config),
            'relearningSteps': len(config.config.relearn_steps),
            'healthCheck': bool(dc.fsrs_health_check),
        })
    return {'fsrsEnabled': bool(dc.fsrs), 'presets': plan,
            'defaultParams': list(dc.defaults.config.fsrs_params_6)}


def _same(a, b):
    return len(a) == len(b) and all(abs(x - y) < 1e-5 for x, y in zip(a, b))


def _evaluate(col, params, search, ignore_ms):
    try:
        resp = col._backend.evaluate_params_legacy(
            params=params, search=search, ignore_revlogs_before_ms=ignore_ms)
    except InvalidInput:
        return None  # "insufficient review history" — nothing to score against
    return {'logLoss': _r(resp.log_loss, 6), 'rmse': _r(resp.rmse_bins, 6)}


def fsrs_optimize_compute(col, plan):
    """Worker-thread half: Anki's own optimizer (the Optimize button's backend
    call, with the same inputs the options screen sends) + before/after
    evaluation. Reads only (tests prove the collection byte-identical).

    An EMPTY answer means anki kept the preset's (empty) params because what it
    trained did not beat FSRS's defaults (too little history); reported as
    insufficient_reviews, as is an answer equal to the defaults themselves."""
    out = []
    for item in plan['presets']:
        resp = col._backend.compute_fsrs_params(
            search=item['search'], current_params=item['currentParams'],
            ignore_revlogs_before_ms=item['ignoreRevlogsBeforeMs'],
            num_of_relearning_steps=item['relearningSteps'],
            health_check=item['healthCheck'])
        new = list(resp.params)
        row = {'presetId': item['presetId'], 'name': item['name'], 'search': item['search'],
               'reviewCount': int(resp.fsrs_items),
               'currentParams': [_r(p) for p in item['currentParams']],
               'newParams': [_r(p) for p in new], '_new': new}
        if item['healthCheck']:
            row['healthCheckPassed'] = bool(resp.health_check_passed)
        if not new:
            row.update(decision='insufficient_reviews', evaluation=None)
            out.append(row)
            continue
        if item['currentParams'] and _same(new, plan['defaultParams']):
            # fsrs-rs answers too-little-history with its DEFAULT params (probe-
            # verified); trained params never equal them exactly
            row.update(decision='insufficient_reviews', evaluation=None)
            out.append(row)
            continue
        baseline = item['currentParams'] or plan['defaultParams']
        before = _evaluate(col, baseline, item['search'], item['ignoreRevlogsBeforeMs'])
        after = _evaluate(col, new, item['search'], item['ignoreRevlogsBeforeMs'])
        row['evaluation'] = None if before is None or after is None else {
            'current': before, 'new': after,
            'currentIs': 'preset' if item['currentParams'] else 'fsrs_defaults'}
        if before is None or after is None:
            row['decision'] = 'insufficient_reviews'
        elif _same(new, item['currentParams']):
            row['decision'] = 'keep_current'
        elif after['logLoss'] < before['logLoss']:
            row['decision'] = 'apply'
        else:
            row['decision'] = 'keep_current'
        out.append(row)
    return out


def fsrs_optimize_apply(col, plan, results, apply, force, undo_label=None):
    """Main-thread half: write the improved params as ONE undo entry (one
    deck-options Save covering every applied preset)."""
    undo_name = core.sanitize_undo_label(undo_label) or UNDO_FSRS_OPTIMIZE
    planned = {p['presetId']: p for p in plan['presets']}
    to_write, applied = [], []
    for row in results:
        new = row.pop('_new')
        want = row['decision'] == 'apply' or (
            force and row['decision'] == 'keep_current' and new and
            not _same(new, planned[row['presetId']]['currentParams']))
        row['applied'] = False
        if not (apply and want):
            continue
        config = resolve_preset(col, preset_id=row['presetId'])
        if _effective_params(config.config)[0] != planned[row['presetId']]['currentParams']:
            raise PlusError('validation_error', 'preset {!r} changed its FSRS parameters while '
                            'the optimizer ran; nothing was applied - run fsrsOptimize again'
                            .format(row['name']))
        to_write.append(_apply_set(config, {'fsrsParams': new}))
        applied.append(row)
    if not to_write:
        return {'presets': results, 'applied': [], 'undoEntry': None}
    _in_undo(col, undo_name, 'fsrsOptimize', [lambda: _save_configs(col, to_write)])
    for row in applied:
        row['applied'] = True
    return {'presets': results, 'applied': [r['presetId'] for r in applied],
            'undoEntry': undo_name}


#
# fsrsSimulate (38.6) — validate (main thread), run (worker)
#

def fsrs_simulate_plan(col, preset_id=None, preset_name=None, desired_retention=None,
                       days=365, new_cards_per_day=None, reviews_per_day=None,
                       additional_new_cards=0, series='none'):
    values = desired_retention if isinstance(desired_retention, list) else [desired_retention]
    if not values or len(values) > SIM_RETENTIONS_MAX or not all(
            _is_num(v) and RETENTION_MIN <= v <= RETENTION_MAX for v in values):
        raise _bad('desiredRetention', 'number or list of 1-{} numbers, each {:.2f}-{:.2f}, '
                   'required'.format(SIM_RETENTIONS_MAX, RETENTION_MIN, RETENTION_MAX))
    if not _is_int(days) or not 1 <= days <= SIM_DAYS_MAX:
        raise _bad('days', 'int 1-{} required'.format(SIM_DAYS_MAX))
    for name, value in (('newCardsPerDay', new_cards_per_day), ('reviewsPerDay', reviews_per_day)):
        if value is not None and (not _is_int(value) or not 0 <= value <= 99999):
            raise _bad(name, 'int 0-99999 required')
    if not _is_int(additional_new_cards) or not 0 <= additional_new_cards <= 1000000:
        raise _bad('additionalNewCards', 'int 0-1000000 required')
    if series not in ('none', 'weekly', 'daily'):
        raise _bad('series', "one of 'none', 'weekly', 'daily' required")
    presets, dc = _all_presets(col)
    config = resolve_preset(col, preset_id, preset_name, presets=presets)
    inner = config.config
    params, _version = _effective_params(inner)
    source = 'preset'
    if not params:
        params, source = list(dc.defaults.config.fsrs_params_6), 'fsrs_defaults'
    new_limit = inner.new_per_day if new_cards_per_day is None else new_cards_per_day
    review_limit = inner.reviews_per_day if reviews_per_day is None else reviews_per_day
    request = dict(
        params=params, deck_size=additional_new_cards, days_to_simulate=days,
        new_limit=new_limit, review_limit=review_limit,
        max_interval=inner.maximum_review_interval,
        search=_search_for_preset(col, config.name),
        new_cards_ignore_review_limit=dc.new_cards_ignore_review_limit,
        easy_days_percentages=list(inner.easy_days_percentages),
        review_order=inner.review_order, historical_retention=inner.historical_retention,
        learning_step_count=len(inner.learn_steps),
        relearning_step_count=len(inner.relearn_steps))
    if inner.leech_action == LEECH['suspend']:
        request['suspend_after_lapse_count'] = inner.leech_threshold
    return {'presetId': config.id, 'name': config.name, 'search': request['search'],
            'paramsSource': source, 'currentDesiredRetention': _r(inner.desired_retention),
            'days': days, 'newCardsPerDay': int(new_limit), 'reviewsPerDay': int(review_limit),
            'additionalNewCards': additional_new_cards, 'series': series,
            'retentions': [float(v) for v in values], '_request': request}


def _avg(values):
    return _r(sum(values) / len(values), 1) if values else 0.0


def fsrs_simulate_run(col, plan):
    """Worker-thread half: Anki's own simulator (the options screen's
    simulator), once per retention. Changes no settings or schedules, but the
    backend stores the memory states it computes in the cards' data (no undo
    entry, no mod/usn bump), exactly as when run from the options screen."""
    plan = dict(plan)
    request = plan.pop('_request')
    series = plan.pop('series')
    results = []
    for retention in plan.pop('retentions'):
        resp = col._backend.simulate_fsrs_review(
            scheduler_pb2.SimulateFsrsReviewRequest(desired_retention=retention, **request))
        reviews = [int(x) for x in resp.daily_review_count]
        new = [int(x) for x in resp.daily_new_count]
        minutes = [float(x) / 60.0 for x in resp.daily_time_cost]
        tail = slice(-30, None)
        row = {'desiredRetention': _r(retention), 'totalReviews': sum(reviews),
               'totalNewCards': sum(new), 'totalMinutes': _r(sum(minutes), 0),
               'avgReviewsPerDay': _avg(reviews), 'avgMinutesPerDay': _avg(minutes),
               'peakReviewsPerDay': max(reviews) if reviews else 0,
               'last30AvgReviewsPerDay': _avg(reviews[tail]),
               'last30AvgMinutesPerDay': _avg(minutes[tail]),
               'memorizedAtEnd': (_r(resp.accumulated_knowledge_acquisition[-1], 0)
                                  if resp.accumulated_knowledge_acquisition else 0.0)}
        if series == 'daily':
            row['series'] = {'reviews': reviews, 'newCards': new,
                             'minutes': [_r(m, 1) for m in minutes]}
        elif series == 'weekly':
            weeks = range(0, len(reviews), 7)
            row['series'] = {'reviews': [sum(reviews[i:i + 7]) for i in weeks],
                             'newCards': [sum(new[i:i + 7]) for i in weeks],
                             'minutes': [_r(sum(minutes[i:i + 7]), 1) for i in weeks]}
        results.append(row)
    plan['results'] = results
    return plan


#
# noteTypeReport (38.7)
#

def note_type_report(col, limit=NOTETYPE_LIMIT, offset=0):
    if not _is_int(limit) or not 1 <= limit <= 1000:
        raise _bad('limit', 'int 1-1000 required')
    if not _is_int(offset) or offset < 0:
        raise _bad('offset', 'int >= 0 required')
    counts = {int(e.id): int(e.use_count) for e in col.models.all_use_counts()}
    names = {int(e.id): e.name for e in col.models.all_names_and_ids()}
    card_counts = dict(col.db.all('select n.mid, count() from cards c join notes n on n.id = c.nid '
                                  'group by n.mid'))
    rows = []
    for ntid in sorted(names, key=lambda i: names[i].casefold()):
        model = col.models.get(ntid)
        fields = [f['name'] for f in model['flds']]
        match = _CLONE_RE.match(model['name'])
        rows.append({
            'id': ntid, 'name': model['name'],
            'kind': 'cloze' if model['type'] == 1 else 'standard',
            'noteCount': counts.get(ntid, 0), 'cardCount': int(card_counts.get(ntid, 0)),
            'fields': fields, 'templates': [t['name'] for t in model['tmpls']],
            'sortField': fields[model['sortf']] if 0 <= model['sortf'] < len(fields) else None,
            'cloneOf': match.group(1) if match else None,
            'ankihubManaged': ANKIHUB_FIELD in fields,
            'unused': counts.get(ntid, 0) == 0,
        })
    total = len(rows)
    page = rows[offset:offset + limit]
    return {'noteTypes': page, 'total': total, 'truncated': offset + len(page) < total,
            'unused': sum(1 for r in rows if r['unused']),
            'clones': sum(1 for r in rows if r['cloneOf'])}


#
# changeNoteType (38.8)
#

def _resolve_notetype(col, value, name):
    if _is_int(value):
        model = col.models.get(value)
    elif isinstance(value, str) and value:
        model = col.models.by_name(value)
    else:
        raise _bad(name, 'note type name or id required')
    if model is None:
        raise PlusError('not_found', 'note type was not found: {}'.format(value))
    return model


def _check_map(mapping, old_names, new_names, name):
    """{old: new|null} covering every old name exactly once -> list for the
    backend: for each NEW index, the old index or -1."""
    if not isinstance(mapping, dict):
        raise _bad(name, 'object {old: new|null} required')
    unknown = [k for k in mapping if k not in old_names]
    missing = [k for k in old_names if k not in mapping]
    if unknown:
        raise _bad(name, 'not in the current note type: {}'.format(', '.join(unknown)))
    if missing:
        raise _bad(name, 'every current name must be listed (null = drop): missing {}'
                   .format(', '.join(missing)))
    bad = [v for v in mapping.values() if v is not None and v not in new_names]
    if bad:
        raise _bad(name, 'not in the new note type: {}'.format(', '.join(map(str, bad))))
    targets = [v for v in mapping.values() if v is not None]
    if len(targets) != len(set(targets)):
        raise _bad(name, 'two current names map to the same new name')
    inverse = {v: old_names.index(k) for k, v in mapping.items() if v is not None}
    return [inverse.get(n, -1) for n in new_names]


def _map_from_backend(indexes, old_names, new_names):
    mapping = {n: None for n in old_names}
    for new_index, old_index in enumerate(indexes):
        if old_index >= 0:
            mapping[old_names[old_index]] = new_names[new_index]
    return mapping


def _chunks(ids):
    for start in range(0, len(ids), core.SQL_IN_CHUNK):
        yield ids[start:start + core.SQL_IN_CHUNK]


def change_note_type(col, note_ids, new_note_type, field_map=None, template_map=None,
                     dry_run=False, accept_full_sync=False, allow_ankihub_notes=False,
                     undo_label=None):
    undo_name = core.sanitize_undo_label(undo_label) or UNDO_CHANGE_NOTETYPE
    for value, name in ((dry_run, 'dryRun'), (accept_full_sync, 'acceptFullSync'),
                        (allow_ankihub_notes, 'allowAnkiHubNotes')):
        _check_bool(value, name)
    if not isinstance(note_ids, list) or not note_ids or not all(_is_int(n) for n in note_ids):
        raise _bad('noteIds', 'non-empty list of ints required')
    ids = list(dict.fromkeys(note_ids))
    mids, found = {}, set()
    for chunk in _chunks(ids):
        for nid, mid in col.db.all('select id, mid from notes where id in ({})'.format(
                ','.join('?' * len(chunk))), *chunk):
            found.add(nid)
            mids.setdefault(mid, 0)
            mids[mid] += 1
    missing = [n for n in ids if n not in found]
    if missing:
        raise PlusError('not_found', 'note(s) not found, nothing changed: {}{}'.format(
            ', '.join(map(str, missing[:10])), ' ...' if len(missing) > 10 else ''))
    if len(mids) != 1:
        raise PlusError('validation_error', 'the notes use {} different note types; Change Note '
                        'Type converts one source note type at a time, so nothing changed'
                        .format(len(mids)))
    old = col.models.get(next(iter(mids)))
    new = _resolve_notetype(col, new_note_type, 'newNoteType')
    old_fields = [f['name'] for f in old['flds']]
    new_fields = [f['name'] for f in new['flds']]
    managed = [m['name'] for m in (old, new)
               if ANKIHUB_FIELD in [f['name'] for f in m['flds']]]
    if managed and not allow_ankihub_notes:
        raise PlusError('validation_error', 'AnkiHub-managed note type ({}: it has an {} field). '
                        'Changing the type of AnkiHub notes breaks their link to the AnkiHub deck '
                        'for every subscriber, so this refuses unless allowAnkiHubNotes=true'
                        .format(', '.join(dict.fromkeys(managed)), ANKIHUB_FIELD))

    info = col.models.change_notetype_info(old_notetype_id=old['id'], new_notetype_id=new['id'])
    old_tmpls = list(info.old_template_names)
    new_tmpls = list(info.new_template_names)
    old_cloze, new_cloze = old['type'] == 1, new['type'] == 1
    both_standard = not old_cloze and not new_cloze

    if field_map is None:
        if not dry_run:
            raise _bad('fieldMap', 'required for a real run - a dry run shows Anki\'s suggested '
                       'mapping to echo back')
        field_list, field_source = list(info.input.new_fields), 'anki_suggestion'
    else:
        field_list, field_source = _check_map(field_map, old_fields, new_fields, 'fieldMap'), 'caller'
    if both_standard:
        if template_map is None:
            if not dry_run:
                raise _bad('templateMap', 'required between two standard note types for a real '
                           'run - a dry run shows Anki\'s suggested mapping to echo back')
            tmpl_list, tmpl_source = list(info.input.new_templates), 'anki_suggestion'
        else:
            tmpl_list = _check_map(template_map, old_tmpls, new_tmpls, 'templateMap')
            tmpl_source = 'caller'
    else:
        if template_map is not None:
            raise _bad('templateMap', 'only applies between two standard note types (cloze '
                       'cards keep their numbers)')
        tmpl_list, tmpl_source = [], None

    # ---- impact, from the notes themselves (read-only)
    dropped = [i for i in range(len(old_fields)) if i not in field_list]
    lost = {old_fields[i]: 0 for i in dropped}
    cards = []
    for chunk in _chunks(ids):
        marks = ','.join('?' * len(chunk))
        for (flds,) in col.db.all('select flds from notes where id in ({})'.format(marks), *chunk):
            values = flds.split('\x1f')
            for i in dropped:
                if i < len(values) and values[i].strip():
                    lost[old_fields[i]] += 1
        cards.extend(col.db.all('select id, ord, type from cards where nid in ({})'.format(marks),
                                *chunk))
    if both_standard:
        kept = {o for o in tmpl_list if o >= 0}
        doomed = [c for c in cards if c[1] not in kept]
    elif old_cloze and not new_cloze:
        doomed = [c for c in cards if c[1] >= len(new_tmpls)]  # probe-verified
    else:
        doomed = []
    doomed_ids = [c[0] for c in doomed]
    revlog_rows = 0
    for chunk in _chunks(doomed_ids):
        revlog_rows += col.db.scalar('select count() from revlog where cid in ({})'.format(
            ','.join('?' * len(chunk))), *chunk)
    warnings = []
    for field, count in lost.items():
        if count:
            warnings.append('DATA LOSS: field {!r} is not mapped; its content in {} note(s) '
                            'will be deleted'.format(field, count))
    if doomed:
        warnings.append('DATA LOSS: {} card(s) will be deleted ({} of them review cards) with '
                        'their scheduling; {} review-log row(s) belong to them'.format(
                            len(doomed), sum(1 for c in doomed if c[2] == 2), revlog_rows))
    if new_cloze and not old_cloze:
        warnings.append('cards keep their numbers as cloze cards; a card whose cloze number '
                        'is missing from the text becomes an empty card (see getEmptyCards)')
    report = {
        'noteCount': len(ids),
        'from': {'id': old['id'], 'name': old['name']},
        'to': {'id': new['id'], 'name': new['name']},
        'fieldMap': _map_from_backend(field_list, old_fields, new_fields),
        'fieldMapSource': field_source,
        'templateMap': (_map_from_backend(tmpl_list, old_tmpls, new_tmpls)
                        if both_standard else None),
        'templateMapSource': tmpl_source,
        'newFieldsLeftEmpty': [new_fields[j] for j, o in enumerate(field_list) if o < 0],
        'fieldsDropped': [{'field': f, 'notesWithContent': n} for f, n in lost.items()],
        'cardsToDelete': len(doomed), 'reviewCardsToDelete': sum(1 for c in doomed if c[2] == 2),
        'revlogRowsOfDeletedCards': revlog_rows,
        'warnings': warnings,
        'fullSyncRequired': True,
        'fullSyncAlreadyPending': bool(col.schema_changed()),
    }
    if dry_run:
        report['undoEntry'] = None
        return report
    if not accept_full_sync:
        raise PlusError('validation_error', 'Change Note Type is a schema change: the next '
                        'AnkiWeb sync becomes a one-way FULL sync (the whole collection is '
                        'uploaded or downloaded, overwriting the other side). Nothing changed. '
                        'Pass acceptFullSync=true once the user agrees; run dryRun=true to see '
                        'the impact first')

    request = info.input
    del request.note_ids[:]
    request.note_ids.extend(ids)
    del request.new_fields[:]
    request.new_fields.extend(field_list)
    del request.new_templates[:]
    request.new_templates.extend(tmpl_list)
    _in_undo(col, undo_name, 'changeNoteType',
             [lambda: col.models.change_notetype_of_notes(request)])
    landed = 0
    for chunk in _chunks(ids):
        landed += col.db.scalar('select count() from notes where mid = ? and id in ({})'.format(
            ','.join('?' * len(chunk))), new['id'], *chunk)
    still = 0
    for chunk in _chunks(doomed_ids):
        still += col.db.scalar('select count() from cards where id in ({})'.format(
            ','.join('?' * len(chunk))), *chunk)
    report.update({'changed': landed, 'cardsDeleted': len(doomed_ids) - still,
                   'undoEntry': undo_name})
    return report
