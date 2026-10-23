"""Root-side operations. Called over SSH stdin; credentials never enter argv/logs."""

import base64
import hashlib
import json
import os
from pathlib import Path
import pwd
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid


CONFIG = Path('/usr/local/etc/xray/config.json')
STATE = Path('/var/lib/xray/dual-exit.json')
XRAY = '/usr/local/bin/xray'


def run(args, *, required=True):
    result = subprocess.run(args, capture_output=True, text=True, timeout=45)
    if required and result.returncode:
        # Xray errors and nginx paths may contain credentials; keep diagnostics private.
        atomic_write('/root/dual-exit-last-error.txt', result.stdout + result.stderr)
        raise RuntimeError('Command failed: ' + args[0])
    return result


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def atomic_write(path, content, mode=0o600, group=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.dual-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content if isinstance(content, bytes) else content.encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        if group is not None:
            import grp
            os.chown(tmp, 0, grp.getgrnam(group).gr_gid)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def public_key(private):
    output = run([XRAY, 'x25519', '-i', private]).stdout
    values = dict(line.split(':', 1) for line in output.splitlines() if ':' in line)
    return next(value.strip() for label, value in values.items()
                if label.startswith(('Public', 'Password')))


def snapshot():
    config = read_json(CONFIG)
    info = {'config': config, 'users': read_json(Path('/var/lib/xray/users.json'), []),
            'state': read_json(STATE), 'architecture': run(['uname', '-m']).stdout.strip(),
            'active': run(['systemctl', 'is-active', 'xray'], required=False).returncode == 0,
            'version': run([XRAY, 'version']).stdout.splitlines()[0] if Path(XRAY).exists() else None}
    for label, path in [('binary', Path(XRAY)), ('geoip', Path('/usr/local/share/xray/geoip.dat'))]:
        info[label + '_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    if config:
        reality = next((i.get('streamSettings', {}).get('realitySettings')
                        for i in config.get('inbounds', [])
                        if i.get('streamSettings', {}).get('realitySettings')), None)
        if reality:
            info['public_key'] = public_key(reality['privateKey'])
    return info


def prepare_europe(request):
    if CONFIG.exists() and not STATE.exists():
        raise RuntimeError('Existing unmanaged European Xray configuration; inspection required')
    if not Path(XRAY).exists():
        source = Path(request['binary_source'])
        if hashlib.sha256(source.read_bytes()).hexdigest() != request['binary_sha256']:
            raise RuntimeError('Xray binary checksum mismatch')
        Path(XRAY).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, XRAY)
        os.chmod(XRAY, 0o755)
    if not Path('/usr/local/share/xray/geoip.dat').exists():
        source = Path(request['geoip_source'])
        if hashlib.sha256(source.read_bytes()).hexdigest() != request['geoip_sha256']:
            raise RuntimeError('GeoIP checksum mismatch')
        source_target = Path('/usr/local/share/xray/geoip.dat')
        source_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, source_target)
        os.chmod(source_target, 0o644)
    state = read_json(STATE)
    if state:
        return state
    output = run([XRAY, 'x25519']).stdout
    values = dict(line.split(':', 1) for line in output.splitlines() if ':' in line)
    state = {'role': 'europe', 'uuid': str(uuid.uuid4()),
             'private_key': values['PrivateKey'].strip(),
             'public_key': next(value.strip() for label, value in values.items()
                                if label.startswith(('Public', 'Password'))),
             'short_id': secrets.token_hex(8), 'sni': request['sni'],
             'port': request['port'], 'address': request['address']}
    # Save before applying: retries reuse the same identity after interruption.
    STATE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write(STATE, json.dumps(state))
    return state


def apply(request):
    files = request['files']
    # Test the Xray candidate before touching any live configuration.
    with tempfile.TemporaryDirectory(prefix='dual-test-') as folder:
        path = Path(folder) / 'config.json'
        path.write_text(files[str(CONFIG)]['content'])
        run([XRAY, 'run', '-test', '-config', str(path)])
    previous = {name: {'exists': Path(name).exists(),
                       'content': base64.b64encode(Path(name).read_bytes()).decode() if Path(name).exists() else None,
                       'mode': Path(name).stat().st_mode & 0o777 if Path(name).exists() else None,
                       'uid': Path(name).stat().st_uid if Path(name).exists() else None,
                       'gid': Path(name).stat().st_gid if Path(name).exists() else None}
                for name in files}
    changed = [name for name, spec in files.items()
               if not previous[name]['exists'] or Path(name).read_text() != spec['content']]
    if not changed:
        run(['systemctl', 'start', 'xray'])
        run(['systemctl', 'is-active', 'xray'])
        return {'changed': False, 'active': True}
    was_active = run(['systemctl', 'is-active', 'xray'], required=False).returncode == 0
    was_enabled = run(['systemctl', 'is-enabled', 'xray'], required=False).returncode == 0
    backup = Path('/root/vless-backups') / ('dual-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + secrets.token_hex(3))
    backup.mkdir(parents=True, mode=0o700)
    atomic_write(backup / 'rollback.json', json.dumps({'files': previous, 'was_active': was_active,
                                                     'was_enabled': was_enabled}))
    try:
        if request['role'] == 'primary' and Path('/usr/local/bin/vless-traffic').exists():
            run(['/usr/local/bin/vless-traffic', 'collect'])
        try:
            pwd.getpwnam('xray')
        except KeyError:
            run(['useradd', '--system', '--no-create-home', '--shell', '/usr/sbin/nologin', 'xray'])
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        shutil.chown(CONFIG.parent, user='root', group='xray')
        os.chmod(CONFIG.parent, 0o750)
        for name in changed:
            spec = files[name]
            atomic_write(name, spec['content'], spec.get('mode', 0o600), spec.get('group'))
        if request['role'] == 'primary':
            run(['nginx', '-t'])
        run(['systemctl', 'daemon-reload'])
        run(['systemctl', 'enable', 'xray'])
        if request['role'] == 'europe' and any('firewall' in p for p in changed):
            run(['systemctl', 'restart', 'vless-relay-firewall'])
        if str(CONFIG) in changed or not was_active or any('xray.service' in p for p in changed):
            run(['systemctl', 'restart', 'xray'])
        if request['role'] == 'primary':
            run(['systemctl', 'reload', 'nginx'])
        time.sleep(1)
        run(['systemctl', 'is-active', 'xray'])
        return {'changed': True, 'active': True, 'backup': str(backup), 'file_count': len(changed)}
    except Exception:
        restore(backup)
        raise


def restore(backup):
    rollback = read_json(Path(backup) / 'rollback.json')
    if not rollback:
        raise RuntimeError('Missing rollback manifest')
    if '/etc/systemd/system/vless-relay-firewall.service' in rollback['files']:
        run(['systemctl', 'stop', 'vless-relay-firewall'], required=False)
    for name, spec in rollback['files'].items():
        path = Path(name)
        if spec['exists']:
            atomic_write(path, base64.b64decode(spec['content']), spec['mode'])
            os.chown(path, spec['uid'], spec['gid'])
        elif path.exists():
            path.unlink()
    run(['systemctl', 'daemon-reload'])
    if rollback['was_active']:
        run(['systemctl', 'restart', 'xray'])
    else:
        run(['systemctl', 'stop', 'xray'], required=False)
    if not rollback['was_enabled']:
        run(['systemctl', 'disable', 'xray'], required=False)
    if run(['systemctl', 'is-active', 'nginx'], required=False).returncode == 0:
        run(['nginx', '-t'])
        run(['systemctl', 'reload', 'nginx'])
    return {'restored': True}


def main(request):
    if os.getuid() != 0:
        raise RuntimeError('Root SSH access is required')
    action = request['action']
    if action == 'snapshot':
        result = snapshot()
    elif action == 'prepare_europe':
        result = prepare_europe(request)
    elif action == 'apply':
        result = apply(request)
    elif action == 'restore':
        result = restore(request['backup'])
    elif action == 'public_key':
        result = {'public_key': public_key(request['private_key'])}
    else:
        raise ValueError('Unknown action')
    print(json.dumps(result))
