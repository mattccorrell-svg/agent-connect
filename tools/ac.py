#!/usr/bin/env python3
"""ac: a small command line for Agent Connect, built to keep agent token use low.

    ac ACTION [key=value ...]        call an action; values parse as JSON when they can
    ac ACTION --params '{"k": 1}'    or pass params as one JSON object
    ac ACTION --params @file.json    or from a file
    ac help                          brief catalog (one line per action, ~2k tokens)
    ac help ACTION [ACTION ...]      full docs for just those actions

Options:
    --table [KEY]  print a list of objects as tab-separated rows (keys once, not per
                   row); KEY picks a list inside the result, e.g. --table notes
    --keys a,b     keep only these keys of each object (works with --table)
    --max N        cap printed characters (prints how much was cut)
    --port N       default $AGENT_CONNECT_PORT or 8766
    --pretty       indented JSON (costs more tokens)

Output is compact JSON on stdout. Errors go to stderr as "ERROR [code] message"
with exit status 1, so a failed call is one short line, not a stack trace.
Stdlib only; any python3 runs it. Set $AGENT_CONNECT_KEY if you configured apiKey.
"""
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_PORT = 8766


def parse_value(text):
    """'3' -> 3, 'true' -> True, '[1,2]' -> [1, 2], 'Basic' -> 'Basic'."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def parse_args(argv):
    opts = {'port': int(os.environ.get('AGENT_CONNECT_PORT', DEFAULT_PORT)),
            'table': None, 'keys': None, 'max': 0, 'pretty': False}
    action, params, rest = None, {}, list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == '--params':
            raw = rest.pop(0)
            if raw.startswith('@'):
                with open(raw[1:], encoding='utf-8') as fh:
                    raw = fh.read()
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise SystemExit('ERROR --params must be a JSON object')
            params.update(loaded)
        elif arg == '--table':
            opts['table'] = ''
            if rest and not rest[0].startswith('--') and '=' not in rest[0]:
                opts['table'] = rest.pop(0)
        elif arg == '--keys':
            opts['keys'] = [k for k in rest.pop(0).split(',') if k]
        elif arg == '--max':
            opts['max'] = int(rest.pop(0))
        elif arg == '--port':
            opts['port'] = int(rest.pop(0))
        elif arg == '--pretty':
            opts['pretty'] = True
        elif action is None:
            action = arg
        elif action == 'help':
            params.setdefault('actions', []).append(arg)
        elif '=' in arg:
            key, _, value = arg.partition('=')
            params[key] = parse_value(value)
        else:
            raise SystemExit('ERROR expected key=value, got %r' % arg)
    if action == 'help':
        action = 'plusInfo'
        if not params:
            params = {'detail': 'brief'}
    return action, params, opts


def call(action, params, port, key=None):
    body = {'action': action, 'version': 6, 'params': params}
    if key:
        body['key'] = key
    req = urllib.request.Request(
        'http://127.0.0.1:%d' % port, data=json.dumps(body).encode('utf-8'),
        headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _rows(result, table_key):
    if table_key:
        return result.get(table_key) if isinstance(result, dict) else None
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        for value in result.values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value
    return None


def _cell(value):
    if isinstance(value, str):
        return value.replace('\t', ' ').replace('\n', ' ')
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def render(result, opts):
    keys = opts['keys']
    if opts['table'] is not None:
        rows = _rows(result, opts['table'])
        if isinstance(rows, list) and all(isinstance(r, dict) for r in rows):
            cols = keys or list(dict.fromkeys(k for r in rows for k in r))
            lines = ['\t'.join(cols)]
            lines += ['\t'.join(_cell(r.get(c, '')) for c in cols) for r in rows]
            if isinstance(result, dict) and len(result) > 1:
                rest = {k: v for k, v in result.items() if v is not rows}
                lines.append('# ' + json.dumps(rest, ensure_ascii=False,
                                               separators=(',', ':')))
            return '\n'.join(lines)
    if keys:
        def keep(obj):
            if isinstance(obj, dict):
                return {k: obj[k] for k in keys if k in obj}
            if isinstance(obj, list):
                return [keep(o) for o in obj]
            return obj
        result = keep(result)
    if opts['pretty']:
        return json.dumps(result, ensure_ascii=False, indent=1)
    return json.dumps(result, ensure_ascii=False, separators=(',', ':'))


def cap(text, limit):
    if limit and len(text) > limit:
        return text[:limit] + '\n# cut %d of %d chars (raise --max)' % (
            len(text) - limit, len(text))
    return text


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ('-h', '--help'):
        print(__doc__.strip())
        return 0
    action, params, opts = parse_args(argv)
    try:
        reply = call(action, params, opts['port'],
                     os.environ.get('AGENT_CONNECT_KEY'))
    except urllib.error.URLError as err:
        sys.stderr.write('ERROR [unreachable] nothing answered on port %d '
                         '(is Anki open with Agent Connect?): %s\n'
                         % (opts['port'], err.reason))
        return 1
    if not isinstance(reply, dict) or 'result' not in reply:
        print(render(reply, opts))
        return 0
    if reply.get('error') is not None:
        sys.stderr.write('ERROR %s\n' % reply['error'])
        return 1
    print(cap(render(reply['result'], opts), opts['max']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
