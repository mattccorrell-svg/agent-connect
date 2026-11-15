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

import os
import sys

import anki
import anki.sync
import aqt
import enum
import itertools

#
# Utilities
#

class MediaType(enum.Enum):
    Audio = 1
    Video = 2
    Picture = 3


def download(url):
    client = anki.sync.AnkiRequestsClient()
    client.timeout = setting('webTimeout') / 1000

    resp = client.get(url)
    if resp.status_code != 200:
        raise Exception('{} download failed with return code {}'.format(url, resp.status_code))

    return client.streamContent(resp)


def api(*versions):
    def decorator(func):
        setattr(func, 'versions', versions)
        setattr(func, 'api', True)
        return func

    return decorator


def cardQuestion(card):
    if getattr(card, 'question', None) is None:
        return card._getQA()['q']

    return card.question()


def cardAnswer(card):
    if getattr(card, 'answer', None) is None:
        return card._getQA()['a']

    return card.answer()


DEFAULT_CONFIG = {
    'apiKey': None,
    'apiLogPath': None,
    'apiPollInterval': 25,
    'apiVersion': 6,
    'webBacklog': 5,
    'webBindAddress': os.getenv('ANKICONNECT_PLUS_BIND_ADDRESS', '127.0.0.1'),
    'webBindPort': 8766,
    'webCorsOrigin': os.getenv('ANKICONNECT_PLUS_CORS_ORIGIN', None),
    'webCorsOriginList': ['http://localhost'],
    'ignoreOriginList': [],
    'webTimeout': 10000,
    # SPEC 3.1 (revision 22): read-only requests run on Anki's collection worker
    'webBackgroundReads': True,
    # SPEC 27 suspension control (revision 16 split): preserveSuspendedOnReschedule
    # ships True (protects against Anki's silent resurrection of suspended cards);
    # suspendNewCards ships False (stock-compatible; opt in for the suspended-draft
    # workflow). preserveSuspendedOnReschedule is a DELIBERATE deviation from Anki; they are held in lockstep with
    # core.DEFAULT_PRESERVE_SUSPENDED_ON_RESCHEDULE / core.DEFAULT_SUSPEND_NEW_CARDS
    # and connect_plus/config.json by a test. Spelled as literals rather than
    # imported from core so this upstream module keeps its import graph.
    'preserveSuspendedOnReschedule': True,
    'suspendNewCards': False,
    # SPEC 34 (revision 21): the user's own First Aid PDF, set by firstAidPick's
    # file dialog ('' = none chosen). UBridge's key name, kept on purpose.
    'first_aid_pdf': '',
    # SPEC 36 (revision 24): the add-on test bench. devTools ships OFF (it lets
    # anything that reaches the port drive the UI); agentLog ships ON.
    'devTools': False,
    'agentLog': True,
}

def setting(key):
    try:
        return aqt.mw.addonManager.getConfig(__name__).get(key, DEFAULT_CONFIG[key])
    except:
        raise Exception('setting {} not found'.format(key))


# see https://github.com/FooSoft/anki-connect/issues/308
# fixed in https://github.com/ankitects/anki/commit/0b2a226d
def patch_anki_2_1_50_having_null_stdout_on_windows():
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf8")


# ref https://docs.python.org/3.12/library/itertools.html#itertools.batched
if sys.version_info >= (3, 12):
    batched = itertools.batched
else:
    def batched(iterable, n):
        iterator = iter(iterable)
        while True:
            batch = tuple(itertools.islice(iterator, n))
            if not batch:
                break
            yield batch
