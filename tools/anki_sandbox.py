#!/usr/bin/env python3
# Copyright (C) 2026 Matthew Correll (Agent Connect)
# License: GNU GPLv3 or later (see LICENSE)
"""Sandbox Anki instances for testing add-ons (Agent Connect test bench, SPEC 36).

Each sandbox is its own Anki base folder, single-instance key and port, with
Agent Connect installed (devTools on). It never touches your own Anki: the
base folder may not sit inside ~/Library/Application Support/Anki2, ports
8765/8766 are refused, and the instance is OFFLINE by default (proxies point
at a dead port). Stdlib only; it launches Anki's bundled Python.

  anki_sandbox.py create [NAME] [--addon DIR]... [--package FILE.ankiaddon]... [--port N] [--sample]
  anki_sandbox.py start NAME [--visible] [--online]
  anki_sandbox.py stop NAME
  anki_sandbox.py reload NAME [--visible] [--online]   # stop, re-copy add-ons, start, show addonErrors
  anki_sandbox.py status [NAME]                      # also lists other agents' sandboxes
  anki_sandbox.py destroy NAME
  anki_sandbox.py call NAME ACTION ['{"json": "params"}']
  anki_sandbox.py package [--src DIR] [--out FILE]      # build an .ankiaddon from a folder

Sandboxes live in $AGENT_CONNECT_SANDBOX_HOME or ~/.cache/agent-connect/sandboxes.

Many sandboxes can run at once, for one agent or several. Leave out NAME and
--port and each create gets a fresh name and a free port: ports are handed out
under a lock from one machine-wide registry ($AGENT_CONNECT_PORTS_DIR or
~/.cache/agent-connect/ports.json), so agents working in different sandbox
homes never collide, and ports other software already holds (UBridge's 8767,
or anything listening) are skipped. If an auto port is taken by the time a
sandbox starts, it moves to a new one by itself.
"""

import argparse
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile

try:
    import fcntl
except ImportError:  # Windows: no cross-process lock, ports still checked
    fcntl = None

ANKI_APP = os.environ.get('AGENT_CONNECT_ANKI_APP', '/Applications/Anki.app')
ANKI_PYTHON = os.path.join(ANKI_APP, 'Contents/Frameworks/Python.framework/Versions/3.13/bin/python3.13')
APP_PACKAGES = os.path.join(ANKI_APP, 'Contents/Resources/app_packages')
REAL_ANKI_BASE = os.path.expanduser('~/Library/Application Support/Anki2')
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _installed_layout(folder):
    """True when this script runs from tools/ inside an installed Agent Connect
    (the AnkiWeb download ships it there), not from the repo."""
    core = os.path.join(folder, 'core.py')
    return (os.path.isfile(os.path.join(folder, '__init__.py')) and os.path.isfile(core)
            and 'PLUS_VERSION' in open(core, encoding='utf-8', errors='replace').read())


INSTALLED = _installed_layout(REPO)
# the Agent Connect copied into each sandbox: the add-on this script ships in,
# or the repo's connect_plus
AGENT_CONNECT_SRC = REPO if INSTALLED else os.path.join(REPO, 'connect_plus')
AGENT_CONNECT_PACKAGE = 'agent_connect'
SELF_FOLDERS = ('connect_plus', 'agent_connect')
FORBIDDEN_PORTS = (8765, 8766)          # stock AnkiConnect / your real Agent Connect
# never handed out automatically: other software on 127.0.0.1 (pick with --port)
RESERVED_PORTS = {8767: 'UBridge'}
AUTO_PORTS = range(8770, 9000)
STALE_RESERVATION_SECS = 600            # a create that died before writing its state
FORBIDDEN_FOLDERS = ('1322529746',)     # AnkiHub: networked, never in a sandbox
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$')
COPY_IGNORE = ('__pycache__', '.git', 'user_files', 'meta.json', '*.pyc', '.DS_Store')
DEAD_PROXY = 'http://127.0.0.1:9'
# keys of a manifest that Anki copies into meta.json on install
MANIFEST_META_KEYS = ('name', 'mod', 'conflicts', 'min_point_version', 'max_point_version',
                      'branch_index', 'human_version', 'homepage')
START_TIMEOUT = 90


class SandboxError(Exception):
    pass


def sandbox_home():
    return os.path.abspath(os.path.expanduser(
        os.environ.get('AGENT_CONNECT_SANDBOX_HOME') or '~/.cache/agent-connect/sandboxes'))


def inside(path, root):
    # casefolded: macOS volumes are case-insensitive, so ~/library/... is the
    # same folder as ~/Library/... (rev 24 review); on a case-sensitive disk
    # this only refuses more
    path = os.path.realpath(path).casefold()
    root = os.path.realpath(root).casefold()
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def check_base_safe(base):
    """Refuse any base folder inside the real Anki2 folder (realpath check)."""
    if inside(base, REAL_ANKI_BASE):
        raise SandboxError('refusing: {} is inside your real Anki folder {}'.format(
            base, REAL_ANKI_BASE))
    return base


def check_name(name):
    if not NAME_RE.match(name or ''):
        raise SandboxError('sandbox name must match {}'.format(NAME_RE.pattern))
    return name


def check_port(port):
    if not isinstance(port, int) or not 1024 < port < 65536:
        raise SandboxError('port must be an integer 1025..65535')
    if port in FORBIDDEN_PORTS:
        raise SandboxError('refusing port {}: reserved for your real Anki'.format(port))
    return port


def registry_dir():
    return os.path.abspath(os.path.expanduser(
        os.environ.get('AGENT_CONNECT_PORTS_DIR') or '~/.cache/agent-connect'))


@contextlib.contextmanager
def port_lock():
    """One machine-wide lock around the port registry, so two agents creating
    sandboxes at the same moment can never be handed the same port."""
    folder = registry_dir()
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, 'ports.lock'), 'a') as fh:
        if fcntl:
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(fh, fcntl.LOCK_UN)


def _registry_path():
    return os.path.join(registry_dir(), 'ports.json')


def load_registry():
    """{port (str): {dir, name, home, reservedMs}}, minus entries whose sandbox
    folder is gone (destroyed or deleted by hand) or that never finished
    creating."""
    try:
        with open(_registry_path(), encoding='utf-8') as fh:
            reg = json.load(fh)
    except (OSError, ValueError):
        return {}
    now = time.time() * 1000
    live = {}
    for port, entry in reg.items():
        folder = entry.get('dir', '')
        if not os.path.isdir(folder):
            continue
        if (not os.path.isfile(os.path.join(folder, 'sandbox.json'))
                and now - entry.get('reservedMs', 0) > STALE_RESERVATION_SECS * 1000):
            continue
        live[port] = entry
    return live


def save_registry(reg):
    path = _registry_path()
    tmp = path + '.%d.tmp' % os.getpid()
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(reg, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def reserve_port(sb, wanted=None):
    """Give sandbox sb a port nobody else holds and record it. wanted=None picks
    the first free port in AUTO_PORTS that no sandbox (in any home) owns, that
    is not reserved for other software, and that nothing is listening on."""
    with port_lock():
        reg = {p: e for p, e in load_registry().items() if e['dir'] != sb.dir}
        owners = {int(p): e for p, e in reg.items()}
        for other in list_sandboxes(sb.home):   # sandboxes made before the registry
            if other['name'] != sb.name:
                owners.setdefault(other['port'], {'name': other['name'], 'home': sb.home})
        if wanted is not None:
            port = check_port(wanted)
            if port in owners:
                raise SandboxError('port {} is already used by sandbox {} (in {}); leave out '
                                   '--port to get a free one'.format(
                                       port, owners[port]['name'], owners[port].get('home')))
        else:
            port = next((p for p in AUTO_PORTS if p not in owners and p not in RESERVED_PORTS
                         and p not in FORBIDDEN_PORTS and not port_busy(p)), None)
            if port is None:
                raise SandboxError('no free port in {}-{}: destroy sandboxes you no longer '
                                   'need'.format(AUTO_PORTS[0], AUTO_PORTS[-1]))
        reg[str(port)] = {'dir': sb.dir, 'name': sb.name, 'home': sb.home,
                          'reservedMs': int(time.time() * 1000)}
        save_registry(reg)
        return port


def release_port(sb):
    with port_lock():
        # always write: load_registry() already dropped entries whose folder
        # is gone, and that pruning only sticks once it is saved
        save_registry({p: e for p, e in load_registry().items() if e['dir'] != sb.dir})


def new_name(home):
    while True:
        name = 'sb-' + secrets.token_hex(3)
        if not os.path.exists(os.path.join(home, name)):
            return name


class Sandbox:
    def __init__(self, name, home=None):
        self.name = check_name(name)
        self.home = home or sandbox_home()
        self.dir = os.path.join(self.home, name)
        self.base = check_base_safe(os.path.join(self.dir, 'base'))
        self.addons = os.path.join(self.base, 'addons21')
        self.state_path = os.path.join(self.dir, 'sandbox.json')
        self.pid_path = os.path.join(self.dir, 'anki.pid')
        self.launch_path = os.path.join(self.dir, 'launch.py')
        self.log_path = os.path.join(self.dir, 'anki.log')

    # --- state -------------------------------------------------------------
    def exists(self):
        return os.path.isfile(self.state_path)

    def load(self):
        if not self.exists():
            raise SandboxError('no sandbox named {} (in {})'.format(self.name, self.home))
        with open(self.state_path, encoding='utf-8') as fh:
            return json.load(fh)

    def save(self, state):
        tmp = self.state_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    # --- process -----------------------------------------------------------
    def pid(self):
        try:
            with open(self.pid_path) as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            return None

    def owns(self, pid):
        """True only when pid is alive AND its command line runs THIS sandbox's
        launch.py: we never signal anything else."""
        if not pid:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        out = subprocess.run(['ps', '-o', 'command=', '-p', str(pid)],
                             capture_output=True, text=True).stdout
        # the command must END with "-I <this launch.py>" (how start() runs
        # it): a substring match could adopt a recycled pid such as
        # `tail -f .../launch.py` (rev 24 review)
        out = out.strip()
        return any(out.endswith(' -I ' + path)
                   for path in (os.path.realpath(self.launch_path), self.launch_path))

    def running_pid(self):
        pid = self.pid()
        return pid if self.owns(pid) else None


# --- add-on installation ----------------------------------------------------

def copy_addon(src, addons_dir, allow_self=False):
    src = os.path.realpath(os.path.expanduser(src))
    if not os.path.isfile(os.path.join(src, '__init__.py')):
        raise SandboxError('not an add-on folder (no __init__.py): {}'.format(src))
    folder = os.path.basename(src)
    if folder in FORBIDDEN_FOLDERS:
        raise SandboxError('refusing to copy add-on {} (AnkiHub) into a sandbox'.format(folder))
    if (folder in SELF_FOLDERS or _installed_layout(src)) and not allow_self:
        raise SandboxError('Agent Connect is installed automatically; do not pass it with --addon')
    dest = os.path.join(addons_dir, folder)
    clear_addon_folder(dest)
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns(*COPY_IGNORE), dirs_exist_ok=True)
    return folder


def clear_addon_folder(dest):
    """Empty an installed add-on folder but keep its user_files and meta.json
    (the sandbox's own state, as Anki keeps them across updates)."""
    if not os.path.isdir(dest):
        return
    for name in os.listdir(dest):
        if name in ('user_files', 'meta.json'):
            continue
        path = os.path.join(dest, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)


def read_manifest(zf):
    try:
        manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
    except KeyError:
        raise SandboxError('package has no manifest.json (Anki refuses those too)')
    package = manifest.get('package')
    if not isinstance(package, str) or not re.match(r'^[A-Za-z0-9_.-]+$', package) \
            or package in ('.', '..'):
        raise SandboxError('manifest.json has no valid "package" name')
    return manifest


def install_package(path, addons_dir):
    """Install a .ankiaddon the way Anki's AddonManager.install does for a
    local file: folder = manifest 'package', unsafe paths skipped, existing
    user_files kept, manifest meta keys copied into meta.json."""
    path = os.path.realpath(os.path.expanduser(path))
    with zipfile.ZipFile(path) as zf:
        manifest = read_manifest(zf)
        folder = manifest['package']
        if folder in FORBIDDEN_FOLDERS:
            raise SandboxError('refusing to install AnkiHub into a sandbox')
        dest = os.path.join(addons_dir, folder)
        clear_addon_folder(dest)
        os.makedirs(dest, exist_ok=True)
        base = os.path.realpath(dest)
        for member in zf.namelist():
            if member.endswith('/'):
                continue
            target = os.path.realpath(os.path.join(base, member))
            if not target.startswith(base + os.sep):
                continue
            if os.path.exists(target) and member.startswith('user_files/'):
                continue
            zf.extract(member, base)
    meta = read_meta(dest)
    meta.update({k: manifest[k] for k in MANIFEST_META_KEYS if k in manifest})
    write_meta(dest, meta)
    return folder, manifest


def read_meta(folder):
    try:
        with open(os.path.join(folder, 'meta.json'), encoding='utf-8') as fh:
            meta = json.load(fh)
        return meta if isinstance(meta, dict) else {}
    except (OSError, ValueError):
        return {}


def write_meta(folder, meta):
    with open(os.path.join(folder, 'meta.json'), 'w', encoding='utf-8') as fh:
        json.dump(meta, fh)


def configure_agent_connect(addons_dir, folder, port):
    dest = os.path.join(addons_dir, folder)
    meta = read_meta(dest)
    config = meta.get('config') if isinstance(meta.get('config'), dict) else {}
    config.update({'webBindPort': port, 'devTools': True, 'webBindAddress': '127.0.0.1'})
    meta['config'] = config
    write_meta(dest, meta)


def build_package(src, out, extra=()):
    """Zip an add-on folder's files at the archive root, as AnkiWeb expects:
    no meta.json, no __pycache__/user_files, no dotfiles. extra = (path,
    archive name) pairs added after the folder (Agent Connect's LICENSE and
    helper scripts)."""
    src = os.path.realpath(src)
    if not os.path.isfile(os.path.join(src, 'manifest.json')):
        raise SandboxError('{} has no manifest.json'.format(src))
    names = []
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(src):
            dirs[:] = sorted(d for d in dirs if d not in ('__pycache__', 'user_files')
                             and not d.startswith('.'))
            for name in sorted(files):
                if name == 'meta.json' or name.startswith('.') or name.endswith('.pyc'):
                    continue
                full = os.path.join(root, name)
                arc = os.path.relpath(full, src)
                zf.write(full, arc)
                names.append(arc)
        for full, arc in extra:
            if arc not in names:
                zf.write(full, arc)
                names.append(arc)
    return names


HELPER_SCRIPTS = ('ac.py', 'anki_sandbox.py')


def agent_connect_extras(src):
    """What the Agent Connect download carries beyond connect_plus/: the
    license and the two helper scripts under tools/ (SPEC 39, revision 25)."""
    if os.path.realpath(src) != os.path.realpath(os.path.join(REPO, 'connect_plus')):
        return ()
    tools = os.path.join(REPO, 'tools')
    return ((os.path.join(REPO, 'LICENSE'), 'LICENSE'),) + tuple(
        (os.path.join(tools, name), 'tools/' + name) for name in HELPER_SCRIPTS)


# --- launching ---------------------------------------------------------------

def launch_script(name, base, app_packages=APP_PACKAGES):
    """The generated launch.py: Anki with its own single-instance key (so it
    never contacts your running Anki), English, and our base folder."""
    return '\n'.join([
        '# generated by anki_sandbox.py - a sandbox Anki, never your own profile',
        'import os, sys',
        'sys.path.insert(0, {!r})'.format(app_packages),
        'import aqt, aqt.profiles',
        'aqt.AnkiApp.KEY = "agent-connect-sandbox-{}-%d" % os.getpid()'.format(name),
        'aqt.profiles.ProfileManager.setDefaultLang = lambda self, idx: self.setLang("en_US")',
        'sys.argv = ["anki", "-b", {!r}, "-l", "en_US"]'.format(base),
        'aqt.run()',
        ''])


def launch_env(visible=False, online=False, environ=None):
    environ = os.environ if environ is None else environ
    env = {k: environ[k] for k in ('HOME', 'PATH', 'USER', 'TMPDIR') if k in environ}
    env['LANG'] = 'en_US.UTF-8'
    if len(env.get('TMPDIR', '')) > 70:   # Qt's local sockets need a short path
        env['TMPDIR'] = '/tmp'
    flags = '--disable-gpu --disable-gpu-compositing'
    if not visible:
        env['QT_QPA_PLATFORM'] = 'offscreen'
    if not online:
        env.update({'HTTPS_PROXY': DEAD_PROXY, 'HTTP_PROXY': DEAD_PROXY,
                    'https_proxy': DEAD_PROXY, 'http_proxy': DEAD_PROXY,
                    'NO_PROXY': '127.0.0.1,localhost', 'no_proxy': '127.0.0.1,localhost'})
        flags = '--proxy-server=127.0.0.1:9 ' + flags
    env['QTWEBENGINE_CHROMIUM_FLAGS'] = flags
    return env


def api(port, action, params=None, timeout=15):
    check_port(port)
    body = json.dumps({'action': action, 'version': 6, 'params': params or {}}).encode('utf-8')
    req = urllib.request.Request('http://127.0.0.1:{}'.format(port), body,
                                 {'Content-Type': 'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def port_busy(port):
    """True when something holds the port. Two probes: a connection (catches
    servers on any address) and a bind the way Agent Connect's own server binds
    (SO_REUSEADDR, so a port left in TIME_WAIT by a stopped sandbox still counts
    as free). The bind catches a listener that never accepts: once its backlog
    fills, connections time out and a connect-only probe calls it free."""
    with socket.socket() as s:
        s.settimeout(0.5)
        if s.connect_ex(('127.0.0.1', port)) == 0:
            return True
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(('127.0.0.1', port))
        except OSError:
            return True
    return False


def log_tail(path, lines=25):
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            return ''.join(fh.readlines()[-lines:])
    except OSError:
        return ''


SAMPLE_BASIC = [
    ('Which ion carries the upstroke of a ventricular action potential?', 'Na+ (fast sodium channels)'),
    ('Main buffer of extracellular fluid?', 'Bicarbonate'),
    ('Normal resting membrane potential of a neuron?', 'About -70 mV'),
    ('Hormone made by the juxtaglomerular cells?', 'Renin'),
    ('Which valve sits between the left atrium and left ventricle?', 'Mitral valve'),
    ('Primary site of nutrient absorption?', 'Small intestine (jejunum)'),
    ('Cells that make surfactant?', 'Type II pneumocytes'),
    ('Pacemaker of the heart?', 'Sinoatrial node'),
    ('Enzyme that converts angiotensin I to II?', 'ACE (mostly in the lung)'),
    ('Oxygen-carrying protein of muscle?', 'Myoglobin'),
    ('Nerve that innervates the diaphragm?', 'Phrenic nerve (C3-C5)'),
    ('Main inhibitory neurotransmitter of the brain?', 'GABA'),
]
SAMPLE_CLOZE = [
    'The {{c1::loop of Henle}} creates the medullary concentration gradient.',
    'Insulin is made by {{c1::beta cells}} of the pancreatic islets.',
    'Cardiac output = {{c1::heart rate}} x {{c2::stroke volume}}.',
    'Erythropoietin is made mainly by the {{c1::kidney}}.',
    'The {{c1::vagus}} nerve slows the heart rate.',
    'Pepsinogen is secreted by {{c1::chief cells}}.',
    'ADH acts on the {{c1::collecting duct}} to insert aquaporin-2.',
    'Hemoglobin binds {{c1::four}} oxygen molecules.',
]
SAMPLE_DECK = 'Sandbox Sample'


def seed_sample(port):
    api(port, 'createDeck', {'deck': SAMPLE_DECK})
    notes = [{'deckName': SAMPLE_DECK, 'modelName': 'Basic',
              'fields': {'Front': f, 'Back': b}, 'tags': ['sandbox_sample']}
             for f, b in SAMPLE_BASIC]
    notes += [{'deckName': SAMPLE_DECK, 'modelName': 'Cloze',
               'fields': {'Text': t, 'Back Extra': ''}, 'tags': ['sandbox_sample']}
              for t in SAMPLE_CLOZE]
    reply = api(port, 'bulkAddNotes', {'notes': notes, 'undoLabel': 'sandbox sample'})
    if reply.get('error'):
        raise SandboxError('seeding sample notes failed: ' + reply['error'])
    return len(reply['result']['added'])


# --- commands ---------------------------------------------------------------

def cmd_create(args):
    sb = Sandbox(args.name or new_name(sandbox_home()))
    if sb.exists():
        raise SandboxError('sandbox {} already exists (destroy it, or leave out the name to '
                           'get a fresh one)'.format(sb.name))
    fresh_dir = not os.path.exists(sb.dir)
    os.makedirs(sb.addons, exist_ok=True)
    try:
        port = reserve_port(sb, args.port)
    except SandboxError:
        if fresh_dir:
            shutil.rmtree(sb.dir, ignore_errors=True)
        raise
    addons, ac = [], None
    for path in args.package or []:
        folder, manifest = install_package(path, sb.addons)
        entry = {'kind': 'package', 'source': os.path.realpath(path), 'folder': folder}
        if folder == AGENT_CONNECT_PACKAGE:
            ac = entry
        else:
            addons.append(entry)
    for path in args.addon or []:
        folder = copy_addon(path, sb.addons)
        addons.append({'kind': 'dir', 'source': os.path.realpath(path), 'folder': folder})
    if ac is None:
        folder = copy_addon(AGENT_CONNECT_SRC, sb.addons, allow_self=True)
        ac = {'kind': 'dir', 'source': os.path.realpath(AGENT_CONNECT_SRC), 'folder': folder}
    configure_agent_connect(sb.addons, ac['folder'], port)
    state = {'name': sb.name, 'port': port, 'base': sb.base, 'agentConnect': ac,
             'addons': addons, 'sample': bool(args.sample), 'seeded': False,
             'autoPort': args.port is None, 'createdMs': int(time.time() * 1000)}
    sb.save(state)
    with open(sb.launch_path, 'w', encoding='utf-8') as fh:
        fh.write(launch_script(sb.name, sb.base))
    return {'created': sb.name, 'dir': sb.dir, 'port': port,
            'agentConnect': ac['folder'] + ' (' + ac['kind'] + ')',
            'addons': [a['folder'] for a in addons]}


def cmd_start(args, sb=None):
    sb = sb or Sandbox(args.name)
    state = sb.load()
    port = check_port(state['port'])
    if sb.running_pid():
        raise SandboxError('sandbox {} is already running (pid {})'.format(sb.name, sb.running_pid()))
    warnings = []
    if port_busy(port):
        if not state.get('autoPort'):
            raise SandboxError('port {} is in use by something else; not starting (recreate '
                               'without --port to get a free one)'.format(port))
        old, port = port, reserve_port(sb)
        state['port'] = port
        sb.save(state)
        configure_agent_connect(sb.addons, state['agentConnect']['folder'], port)
        warnings.append('port {} was taken by something else; moved to {}'.format(old, port))
    else:
        reserve_port(sb, port)   # re-registers it (e.g. after a registry reset)
    with open(sb.launch_path, 'w', encoding='utf-8') as fh:
        fh.write(launch_script(sb.name, sb.base))
    if args.online:
        warnings.append('ONLINE: this sandbox can reach the network (AnkiWeb, add-on updates)')
        print('WARNING: ' + warnings[0], file=sys.stderr)
    log = open(sb.log_path, 'a', encoding='utf-8')
    log.write('\n=== start {} ===\n'.format(time.strftime('%Y-%m-%d %H:%M:%S')))
    log.flush()
    if not os.path.isfile(ANKI_PYTHON):
        raise SandboxError("Anki's own Python is not at {}. This tool supports macOS for now; "
                           "if Anki.app is somewhere else, set AGENT_CONNECT_ANKI_APP to "
                           "it".format(ANKI_PYTHON))
    proc = subprocess.Popen([ANKI_PYTHON, '-I', sb.launch_path], cwd=sb.dir,
                            env=launch_env(args.visible, args.online),
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    log.close()
    with open(sb.pid_path, 'w') as fh:
        fh.write(str(proc.pid))
    deadline = time.time() + START_TIMEOUT
    info = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SandboxError('Anki exited during startup (code {}). Log tail:\n{}'.format(
                proc.returncode, log_tail(sb.log_path)))
        try:
            info = api(port, 'plusInfo', timeout=3)['result']
            break
        except Exception:
            time.sleep(0.5)
    if info is None:
        raise SandboxError('Agent Connect did not answer on port {} within {} s (pid {} left '
                           'running; stop it). Log tail:\n{}'.format(
                               port, START_TIMEOUT, proc.pid, log_tail(sb.log_path)))
    if info.get('instance', {}).get('pid') != proc.pid:
        proc.terminate()
        raise SandboxError('port {} answered from another process; stopped ours'.format(port))
    # wait for the profile to open (main window on the deck list), or report
    # the dialog that blocks it
    windows, blocked_since = {}, None
    while time.time() < deadline:
        windows = api(port, 'guiWindows')['result'] or {}
        if windows.get('mainState') in ('deckBrowser', 'overview', 'review'):
            time.sleep(1.5)  # Anki shows some startup dialogs a second later
            windows = api(port, 'guiWindows')['result'] or {}
            break
        if any(w['title'] and not w['isMain'] for w in windows.get('windows', [])):
            blocked_since = blocked_since or time.time()
            if time.time() - blocked_since > 3:
                break  # a dialog is holding startup up: report it
        time.sleep(0.5)
    blockers = [{'title': w['title'], 'className': w['className'], 'modal': w['modal']}
                for w in windows.get('windows', []) if not w.get('isMain')]
    result = {'started': sb.name, 'pid': proc.pid, 'port': port,
              'mainState': windows.get('mainState'), 'otherWindows': blockers,
              'actions': len(info.get('actions', [])), 'log': sb.log_path}
    if windows.get('mainState') not in ('deckBrowser', 'overview', 'review'):
        result['warning'] = 'the main window did not reach the deck list; see otherWindows'
    if state.get('sample') and not state.get('seeded'):
        result['sampleNotes'] = seed_sample(port)
        state['seeded'] = True
        sb.save(state)
        api(port, 'guiDeckBrowser')
    if warnings:
        result['warnings'] = warnings
    return result


def wait_gone(pid, secs):
    end = time.time() + secs
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        time.sleep(0.25)
    return False


def cmd_stop(args, sb=None):
    sb = sb or Sandbox(args.name)
    state = sb.load()
    pid = sb.pid()
    if not sb.owns(pid):
        if os.path.exists(sb.pid_path):
            os.remove(sb.pid_path)
        return {'stopped': sb.name, 'wasRunning': False}
    how = None
    try:  # polite: Anki's own quit path, only if the port really is this pid
        if api(state['port'], 'plusInfo', timeout=3)['result']['instance']['pid'] == pid:
            api(state['port'], 'guiExitAnki', timeout=5)
            if wait_gone(pid, 20):
                how = 'guiExitAnki'
    except Exception:
        pass
    if how is None and sb.owns(pid):
        os.kill(pid, signal.SIGTERM)
        how = 'SIGTERM'
        if not wait_gone(pid, 10) and sb.owns(pid):
            os.kill(pid, signal.SIGKILL)
            how = 'SIGKILL'
            wait_gone(pid, 5)
    if os.path.exists(sb.pid_path):
        os.remove(sb.pid_path)
    return {'stopped': sb.name, 'wasRunning': True, 'how': how or 'exited'}


def cmd_reload(args):
    sb = Sandbox(args.name)
    state = sb.load()
    stopped = cmd_stop(args, sb)
    for entry in state['addons'] + [state['agentConnect']]:
        is_ac = entry is state['agentConnect']
        if entry['kind'] == 'package':
            install_package(entry['source'], sb.addons)
        else:
            copy_addon(entry['source'], sb.addons, allow_self=is_ac)
    configure_agent_connect(sb.addons, state['agentConnect']['folder'], state['port'])
    started = cmd_start(args, sb)
    errors = api(started['port'], 'addonErrors', {'limit': 5})['result']
    return {'reloaded': sb.name, 'stop': stopped.get('how'), 'start': started,
            'addonErrors': errors}


def list_sandboxes(home=None):
    home = home or sandbox_home()
    out = []
    if not os.path.isdir(home):
        return out
    for name in sorted(os.listdir(home)):
        if NAME_RE.match(name) and os.path.isfile(os.path.join(home, name, 'sandbox.json')):
            sb = Sandbox(name, home)
            state = sb.load()
            out.append({'name': name, 'port': state['port'], 'running': bool(sb.running_pid()),
                        'pid': sb.running_pid(), 'addons': [a['folder'] for a in state['addons']],
                        'agentConnect': state['agentConnect']['folder']})
    return out


def cmd_status(args):
    rows = list_sandboxes()
    if args.name:
        rows = [r for r in rows if r['name'] == args.name]
        if not rows:
            raise SandboxError('no sandbox named {}'.format(args.name))
    mine = {os.path.join(sandbox_home(), r['name']) for r in rows}
    elsewhere = []
    for port, entry in sorted(load_registry().items()):
        if entry['dir'] in mine or args.name:
            continue
        try:
            running = bool(Sandbox(entry['name'], entry['home']).running_pid())
        except SandboxError:
            running = False
        elsewhere.append({'name': entry['name'], 'port': int(port), 'home': entry['home'],
                          'running': running})
    out = {'home': sandbox_home(), 'sandboxes': rows}
    if elsewhere:
        out['otherHomes'] = elsewhere   # other agents' sandboxes: leave them alone
    return out


def cmd_destroy(args):
    sb = Sandbox(args.name)
    sb.load()
    stopped = cmd_stop(args, sb)
    if not inside(sb.dir, sb.home) or os.path.realpath(sb.dir) == os.path.realpath(sb.home):
        raise SandboxError('refusing to delete {}'.format(sb.dir))
    shutil.rmtree(sb.dir)
    release_port(sb)
    return {'destroyed': sb.name, 'wasRunning': stopped['wasRunning']}


def cmd_call(args):
    state = Sandbox(args.name).load()
    params = json.loads(args.params) if args.params else {}
    return api(state['port'], args.action, params, timeout=args.timeout)


def cmd_package(args):
    src = args.src or AGENT_CONNECT_SRC
    out = args.out
    if not out:
        version = 'dev'
        core = os.path.join(src, 'core.py')
        if os.path.isfile(core):
            match = re.search(r'^PLUS_VERSION = "([^"]+)"', open(core, encoding='utf-8').read(), re.M)
            version = match.group(1) if match else version
        # never write into an installed add-on's folder
        dist = (os.path.join(os.path.dirname(sandbox_home()), 'dist') if INSTALLED
                else os.path.join(REPO, 'dist'))
        os.makedirs(dist, exist_ok=True)
        out = os.path.join(dist, 'agent-connect-{}.ankiaddon'.format(version))
    names = build_package(src, out, agent_connect_extras(src))
    return {'package': out, 'files': names, 'count': len(names)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('create')
    p.add_argument('name', nargs='?', help='default: a fresh sb-xxxxxx name')
    p.add_argument('--addon', action='append', help='add-on folder to copy in (repeatable)')
    p.add_argument('--package', action='append', help='.ankiaddon to install (repeatable)')
    p.add_argument('--port', type=int, default=None, help='default: a free port (8770+)')
    p.add_argument('--sample', action='store_true', help='seed 20 Basic+Cloze notes on first start')
    for cmd in ('start', 'reload'):
        p = sub.add_parser(cmd)
        p.add_argument('name')
        p.add_argument('--visible', action='store_true', help='show real windows (default offscreen)')
        p.add_argument('--online', action='store_true', help='allow network access (default offline)')
    for cmd in ('stop', 'destroy'):
        sub.add_parser(cmd).add_argument('name')
    sub.add_parser('status').add_argument('name', nargs='?')
    p = sub.add_parser('call')
    p.add_argument('name')
    p.add_argument('action')
    p.add_argument('params', nargs='?')
    p.add_argument('--timeout', type=float, default=30)
    p = sub.add_parser('package')
    p.add_argument('--src')
    p.add_argument('--out')
    args = parser.parse_args(argv)
    handler = {'create': cmd_create, 'start': cmd_start, 'stop': cmd_stop,
               'reload': cmd_reload, 'status': cmd_status, 'destroy': cmd_destroy,
               'call': cmd_call, 'package': cmd_package}[args.cmd]
    try:
        print(json.dumps(handler(args), indent=1))
        return 0
    except SandboxError as e:
        print('anki_sandbox: ' + str(e), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
