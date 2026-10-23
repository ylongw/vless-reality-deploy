#!/usr/bin/env python3
"""Idempotently add a Frankfurt exit behind an existing primary Reality server."""

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

from dual_exit import build_europe, build_primary, clash_subscription, dumps, nginx_site, shadowrocket_subscription
from read_config import normalized_config, parse_simple_yaml


ROOT = Path(__file__).resolve().parent


def private_write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(content if isinstance(content, bytes) else content.encode())
    os.chmod(path, 0o600)


class SSH:
    def __init__(self, target):
        if not re.fullmatch(r'[A-Za-z0-9_.@-]+', target) or target.startswith('-'):
            raise ValueError('Use a configured SSH Host alias')
        self.target = target
        self.options = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=yes']

    def run(self, command, *, data=None, timeout=60):
        result = subprocess.run(['ssh', *self.options, self.target, command], input=data,
                                capture_output=True, timeout=timeout)
        if result.returncode:
            private_write(ROOT / 'output' / ('last-remote-error-' + self.target + '.txt'), result.stderr)
            raise RuntimeError(f'{self.target}: remote operation failed (exit {result.returncode})')
        return result.stdout

    def action(self, action, **payload):
        source = (ROOT / 'remote_manage.py').read_text()
        # Both code and secrets travel on SSH stdin, never shell arguments.
        source += '\nmain(json.loads(' + repr(json.dumps({'action': action, **payload})) + '))\n'
        return json.loads(self.run('python3 -', data=source.encode(), timeout=150))

    def address(self):
        output = subprocess.check_output(['ssh', '-G', self.target], stderr=subprocess.DEVNULL, text=True)
        return next(line.split(' ', 1)[1] for line in output.splitlines() if line.startswith('hostname '))

    def upload(self, local, remote):
        result = subprocess.run(['scp', *self.options, str(local), self.target + ':' + remote],
                                capture_output=True, timeout=150)
        if result.returncode:
            raise RuntimeError(f'{self.target}: private upload failed')


def load_settings(path):
    data = parse_simple_yaml(str(path))
    primary = normalized_config(data)
    if primary['SSH_MODE'] != 'key' or primary['SSH_PORT'] or primary['SSH_USER']:
        raise ValueError('Dual-exit deployment uses SSH aliases; put user/port/key in ~/.ssh/config')
    europe = data.get('europe') or {}
    if not europe.get('ssh_host'):
        raise ValueError('europe.ssh_host is required')
    port = int(europe.get('port', 443))
    if not 1 <= port <= 65535 or port == 22:
        raise ValueError('Invalid European relay port')
    sni = str(europe.get('reality_sni') or primary['REALITY_SNI'])
    if not re.fullmatch(r'[A-Za-z0-9.-]+', sni):
        raise ValueError('Invalid European Reality SNI')
    return primary, {**europe, 'port': port, 'sni': sni}


def file_spec(content, mode=0o600, group=None):
    return {'content': content, 'mode': mode, **({'group': group} if group else {})}


def firewall_script(primary_address, port):
    ipaddress.IPv4Address(primary_address)
    return f'''#!/bin/sh
set -eu
if [ "${{1:-start}}" = stop ]; then
    iptables -D INPUT -p tcp --dport {port} -j VLESS_EU_IN 2>/dev/null || true
    iptables -F VLESS_EU_IN 2>/dev/null || true
    iptables -X VLESS_EU_IN 2>/dev/null || true
    ip6tables -D INPUT -p tcp --dport {port} -m comment --comment vless-eu-ipv6 -j REJECT --reject-with tcp-reset 2>/dev/null || true
    exit 0
fi
iptables -N VLESS_EU_IN 2>/dev/null || true
iptables -F VLESS_EU_IN
iptables -A VLESS_EU_IN -s {primary_address}/32 -j ACCEPT
iptables -A VLESS_EU_IN -p tcp -j REJECT --reject-with tcp-reset
iptables -C INPUT -p tcp --dport {port} -j VLESS_EU_IN 2>/dev/null || iptables -I INPUT 1 -p tcp --dport {port} -j VLESS_EU_IN
ip6tables -C INPUT -p tcp --dport {port} -m comment --comment vless-eu-ipv6 -j REJECT --reject-with tcp-reset 2>/dev/null || ip6tables -I INPUT 1 -p tcp --dport {port} -m comment --comment vless-eu-ipv6 -j REJECT --reject-with tcp-reset
'''


def europe_files(relay, primary_address):
    unit = '''[Unit]
Description=Xray Frankfurt exit for the US relay
After=network-online.target vless-relay-firewall.service
Requires=vless-relay-firewall.service
Wants=network-online.target

[Service]
User=xray
Group=xray
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
ExecStart=/usr/local/bin/xray run -config /usr/local/etc/xray/config.json
Restart=on-failure
RestartSec=3
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
'''
    firewall_unit = '''[Unit]
Description=Restrict the Frankfurt Reality listener to the US relay
Before=xray.service
After=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/vless-relay-firewall start
ExecStop=/usr/local/sbin/vless-relay-firewall stop
'''
    return {
        '/usr/local/etc/xray/config.json': file_spec(dumps(build_europe(relay)), 0o640, 'xray'),
        '/var/lib/xray/dual-exit.json': file_spec(dumps(relay)),
        '/etc/systemd/system/xray.service': file_spec(unit, 0o644),
        '/usr/local/sbin/vless-relay-firewall': file_spec(firewall_script(primary_address, relay['port']), 0o755),
        '/etc/systemd/system/vless-relay-firewall.service': file_spec(firewall_unit, 0o644),
    }


def primary_files(config, users, entry, relay, sub_port):
    public_relay = {k: v for k, v in relay.items() if k != 'private_key'}
    metadata = {'role': 'primary', 'entry': entry, 'relay': public_relay}
    links = ''.join(f"{u['name']}: {u['subscription_url']}\n" for u in users)
    files = {
        '/usr/local/etc/xray/config.json': file_spec(dumps(config), 0o640, 'xray'),
        '/var/lib/xray/users.json': file_spec(dumps(users)),
        '/var/lib/xray/dual-exit.json': file_spec(dumps(metadata)),
        '/root/vless_subscription.txt': file_spec(links),
        '/etc/nginx/sites-available/vless-sub': file_spec(nginx_site(users, sub_port)),
        '/usr/local/bin/vless-traffic': file_spec((ROOT / 'traffic_stats.py').read_text(), 0o755),
    }
    for user in users:
        files[f"/var/www/vless-sub/sub-{user['name']}.yaml"] = file_spec(clash_subscription(user, entry), 0o644)
        files[f"/var/www/vless-sub/sub-{user['name']}.txt"] = file_spec(shadowrocket_subscription(user, entry), 0o644)
        # Preserve the legacy static filenames too, for users of the old installer.
        files[f"/var/www/vless-sub/clash-{user['name']}.yaml"] = file_spec(clash_subscription(user, entry), 0o644)
    return files, metadata, links


def backup_host(host, folder):
    # A private root-only archive also captures configuration outside this tool's managed files.
    command = "tar -czf - --ignore-failed-read -C / usr/local/etc/xray var/lib/xray etc/nginx etc/systemd/system/xray.service etc/systemd/system/xray.service.d etc/systemd/system/vless-relay-firewall.service usr/local/sbin/vless-relay-firewall var/www/vless-sub root/vless_subscription.txt 2>/dev/null"
    private_write(folder / (host.target + '-backup.tar.gz'), host.run(command))


def deploy(args):
    primary_settings, eu_settings = load_settings(args.config)
    primary = SSH(primary_settings['SSH_HOST'])
    europe = SSH(eu_settings['ssh_host'])
    if primary.target == europe.target:
        raise ValueError('Primary and European SSH hosts must differ')
    original = primary.action('snapshot')
    eu_original = europe.action('snapshot')
    if not original['config'] or not original['users']:
        raise ValueError('Bootstrap the primary server with bootstrap.sh before dual-exit deployment')
    if set(primary_settings['USER_NAMES'].split(',')) != {u['name'] for u in original['users']}:
        raise ValueError('Configured devices must match existing devices; no identity deletion is automatic')
    entry_address = primary_settings['SERVER_ADDRESS'] or primary.address()
    eu_address = eu_settings.get('address') or europe.address()
    ipaddress.IPv4Address(entry_address)
    ipaddress.IPv4Address(eu_address)
    if entry_address == eu_address:
        raise ValueError('Primary and European public addresses must differ')
    if original['architecture'] != eu_original['architecture']:
        raise ValueError('Servers must have the same architecture to reuse the pinned Xray binary')
    if eu_original['config'] and (eu_original['state'] or {}).get('role') != 'europe':
        raise ValueError('European server has an unmanaged Xray configuration')
    print(f"Primary: {primary.target}; Europe: {europe.target}; devices: {len(original['users'])}", flush=True)
    print(f"Pinned runtime: {original['version']}", flush=True)
    if args.dry_run:
        print('Read-only preflight passed; no files or services changed.')
        return
    folder = ROOT / 'output' / ('deploy-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()))
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    for host, state in [(primary, original), (europe, eu_original)]:
        private_write(folder / (host.target + '-before.json'), dumps(state))
        backup_host(host, folder)
    print('Both servers backed up privately.', flush=True)
    sources = {}
    for label, remote in [('binary', '/usr/local/bin/xray'), ('geoip', '/usr/local/share/xray/geoip.dat')]:
        if original.get(label + '_sha256') and original.get(label + '_sha256') == eu_original.get(label + '_sha256'):
            continue
        if label == 'binary' and eu_original.get('version'):
            raise ValueError('European Xray binary differs; upgrade it explicitly before deployment')
        content = primary.run('cat ' + shlex.quote(remote), timeout=150)
        local = folder / label
        private_write(local, content)
        destination = '/root/.dual-exit-' + label
        europe.upload(local, destination)
        sources[label + '_source'] = destination
        sources[label + '_sha256'] = hashlib.sha256(content).hexdigest()
    relay = europe.action('prepare_europe', **sources, sni=eu_settings['sni'],
                           port=eu_settings['port'], address=eu_address)
    if any(relay[k] != value for k, value in [('address', eu_address), ('port', eu_settings['port']), ('sni', eu_settings['sni'])]):
        raise ValueError('European endpoint settings changed; explicit migration is required')
    private_write(folder / 'relay.json', dumps(relay))
    eu_applied = europe.action('apply', role='europe', files=europe_files(relay, entry_address))
    private_write(folder / 'europe-apply.json', dumps(eu_applied))
    print('Frankfurt listener active; only the primary IPv4 is admitted.', flush=True)
    config, users = build_primary(original['config'], original['users'], relay)
    inbound = next(i for i in config['inbounds'] if i['tag'] == 'vless-in')
    reality = inbound['streamSettings']['realitySettings']
    entry = {'address': entry_address, 'port': inbound['port'], 'sni': reality['serverNames'][0],
             'public_key': original['public_key'], 'short_id': reality['shortIds'][0]}
    files, metadata, links = primary_files(config, users, entry, relay, int(primary_settings['SUB_PORT']))
    primary_applied = primary.action('apply', role='primary', files=files)
    private_write(folder / 'primary-apply.json', dumps(primary_applied))
    manifest = {'primary_host': primary.target, 'europe_host': europe.target,
                'entry': entry, 'relay': metadata['relay'], 'users': users,
                'primary_apply': primary_applied, 'europe_apply': eu_applied}
    private_write(folder / 'manifest.json', dumps(manifest))
    private_write(ROOT / 'output' / 'dual-exit-latest', str(folder) + '\n')
    private_write(ROOT / 'output' / 'subscription.txt', links)
    for user in users:
        private_write(folder / (user['name'] + '.yaml'), clash_subscription(user, entry))
        private_write(folder / (user['name'] + '-shadowrocket.txt'), shadowrocket_subscription(user, entry))
    europe.run('rm -f /root/.dual-exit-binary /root/.dual-exit-geoip')
    print(f"Primary updated: {primary_applied['changed']}; Europe updated: {eu_applied['changed']}", flush=True)
    print('Existing subscription URLs retained; each device now has two fixed-exit nodes.')
    print(f'Private output: {folder}')
    print('Next: python3 verify.py --fault-test')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path(os.environ.get('CONFIG_FILE', ROOT / 'config.yaml')))
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        deploy(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
