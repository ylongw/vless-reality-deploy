#!/usr/bin/env python3
"""Verify published subscriptions, both real exits, UDP and fail-closed behavior."""

import argparse
import base64
import concurrent.futures
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from deploy import ROOT, SSH, private_write
from dual_exit import dumps


DEFAULT_CLIENT = '/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo'


class UnexpectedUDPResponse(RuntimeError):
    pass


def get_url(url, agent):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={'User-Agent': agent})
    with opener.open(request, timeout=25) as response:
        return response.read()


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def trace(port, timeout=20, url='https://www.cloudflare.com/cdn-cgi/trace'):
    result = subprocess.run(['curl', '--silent', '--show-error', '--fail', '--noproxy', '',
        '--proxy', f'socks5h://127.0.0.1:{port}', '--max-time', str(timeout), url],
        capture_output=True, text=True, timeout=timeout + 3)
    if result.returncode:
        return {'ok': False, 'curl_exit': result.returncode}
    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    return {'ok': bool(values.get('ip')), 'http_success': True,
            'ip': values.get('ip'), 'country': values.get('loc')}


def recv_exact(sock, count):
    data = b''
    while len(data) < count:
        part = sock.recv(count - len(data))
        if not part:
            raise RuntimeError('Unexpected SOCKS EOF')
        data += part
    return data


def udp_source(port, expected_ip, timeout=8, expect_no_reply=False):
    """Cloudflare CHAOS/TXT returns the source IP of the real UDP DNS packet."""
    with socket.create_connection(('127.0.0.1', port), timeout=timeout) as control:
        control.settimeout(timeout)
        control.sendall(b'\x05\x01\x00')
        if recv_exact(control, 2) != b'\x05\x00':
            raise RuntimeError('SOCKS authentication failed')
        control.sendall(b'\x05\x03\x00\x01' + b'\x00' * 6)
        head = recv_exact(control, 4)
        if head[:2] != b'\x05\x00' or head[3] != 1:
            raise RuntimeError('Unexpected SOCKS UDP relay reply')
        relay_address = socket.inet_ntoa(recv_exact(control, 4))
        relay_port = struct.unpack('!H', recv_exact(control, 2))[0]
        if relay_address == '0.0.0.0':
            relay_address = '127.0.0.1'
        query_id = secrets.randbelow(65536)
        question = b''.join(bytes([len(label)]) + label.encode() for label in 'whoami.cloudflare'.split('.')) + b'\x00'
        query = struct.pack('!HHHHHH', query_id, 0x0100, 1, 0, 0, 0) + question + struct.pack('!HH', 16, 3)
        envelope = b'\x00\x00\x00\x01' + socket.inet_aton('1.1.1.1') + struct.pack('!H', 53)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.settimeout(timeout)
            udp.sendto(envelope + query, (relay_address, relay_port))
            reply = udp.recv(4096)
        if expect_no_reply:
            raise UnexpectedUDPResponse('European UDP received a reply while its relay was blocked')
        if len(reply) < 22 or reply[:4] != b'\x00\x00\x00\x01':
            raise RuntimeError('Unexpected SOCKS UDP payload')
        dns = reply[10:]
        if struct.unpack('!H', dns[:2])[0] != query_id or expected_ip.encode() not in dns:
            raise RuntimeError('UDP egress did not match the expected fixed IPv4')
        return {'ok': True, 'source_matches_expected': True}


def stats(host):
    raw = json.loads(host.run("/usr/local/bin/xray api statsquery --server=127.0.0.1:10085 '-pattern=user>>>' -reset=false"))
    return {item['name']: int(item.get('value', 0)) for item in raw.get('stat', [])}


def fault_test(primary, relay, us_port, eu_port, report):
    # Install an independent timed undo BEFORE adding the fault, then also undo in finally.
    rule = ['OUTPUT', '-p', 'tcp', '-d', relay['address'], '--dport', str(relay['port']),
            '-m', 'comment', '--comment', 'vless-dual-exit-test', '-j', 'REJECT', '--reject-with', 'tcp-reset']
    remove = ' '.join(shlex.quote(x) for x in ['/usr/sbin/iptables', '-D', *rule])
    insert = ' '.join(shlex.quote(x) for x in ['/usr/sbin/iptables', '-I', 'OUTPUT', '1', *rule[1:]])
    unit = 'vless-dual-undo-' + str(int(time.time()))
    undo_command = remove + ' 2>/dev/null || true'
    primary.run('systemd-run --quiet --unit=' + unit + ' --on-active=60s /bin/sh -c ' + shlex.quote(undo_command))
    try:
        primary.run(insert)
        failed = trace(eu_port, timeout=8)
        if failed.get('http_success'):
            raise RuntimeError('European HTTPS still succeeded with its only relay path blocked')
        try:
            udp_source(eu_port, relay['address'], timeout=4, expect_no_reply=True)
        except UnexpectedUDPResponse:
            raise
        except (TimeoutError, OSError, RuntimeError):
            udp_blocked = True
        else:
            raise RuntimeError('European UDP still succeeded with its relay path blocked')
        us = trace(us_port)
        if not us['ok'] or us['country'] != 'US':
            raise RuntimeError('US path failed during the European-only fault')
        report['fault_test'] = {'europe_https_blocked': True, 'europe_udp_blocked': udp_blocked,
                                'us_still_works': True, 'automatic_undo_armed': True}
    finally:
        primary.run(undo_command)
        primary.run('systemctl stop ' + unit + '.timer')
    restored = trace(eu_port)
    if not restored['ok'] or restored['ip'] != relay['address']:
        raise RuntimeError('European exit failed to recover after removing the fault')
    report['fault_test']['europe_recovered'] = True


def verify(args):
    folder = args.deployment or Path((ROOT / 'output' / 'dual-exit-latest').read_text().strip())
    manifest = json.loads((folder / 'manifest.json').read_text())
    primary = SSH(manifest['primary_host'])
    europe = SSH(manifest['europe_host'])
    client = args.client or shutil.which('mihomo') or DEFAULT_CLIENT
    if not Path(client).is_file():
        raise ValueError('Mihomo executable not found; supply --client PATH')
    work = folder / ('verify-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()))
    work.mkdir(mode=0o700)
    report = {'subscriptions': [], 'exits': [], 'udp': {}, 'started_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    nodes, listeners, targets = [], [], []
    identities = {u[k] for u in manifest['users'] for k in ('uuid', 'eu_uuid')}
    for user in manifest['users']:
        data = json.loads(get_url(user['subscription_url'], 'mihomo/verification'))
        encoded = get_url(user['subscription_url'], 'Shadowrocket/verification')
        links = base64.b64decode(encoded, validate=False).decode().splitlines()
        if len(links) != 2 or len(data['proxies']) != 2:
            raise RuntimeError('Subscription must contain exactly two nodes')
        parsed = [urllib.parse.urlsplit(link) for link in links]
        if {link.username for link in parsed} != {user['uuid'], user['eu_uuid']}:
            raise RuntimeError('Shadowrocket subscription identity mismatch')
        if any(link.hostname != manifest['entry']['address'] for link in parsed):
            raise RuntimeError('A subscription unexpectedly bypasses the US entrance')
        serialized = json.dumps(data)
        if any(identity in serialized for identity in identities - {user['uuid'], user['eu_uuid']}):
            raise RuntimeError('Subscription exposes another device identity')
        if get_url(user['subscription_url'] + '/shadowrocket', 'verification') != encoded:
            raise RuntimeError('Explicit Shadowrocket format differs from negotiated format')
        private_write(work / (user['name'] + '.yaml'), dumps(data))
        tested = subprocess.run([client, '-t', '-d', str(work), '-f', str(work / (user['name'] + '.yaml'))],
                                capture_output=True, timeout=45)
        if tested.returncode:
            private_write(work / 'client-config-error.txt', tested.stdout + tested.stderr)
            raise RuntimeError('Published Mihomo configuration validation failed')
        report['subscriptions'].append({'device': user['name'], 'nodes': 2, 'shadowrocket': True, 'mihomo': True})
        for index, node in enumerate(data['proxies']):
            port = free_port()
            nodes.append(node)
            listeners.append({'name': user['name'] + '-' + str(index), 'type': 'socks',
                              'listen': '127.0.0.1', 'port': port, 'udp': True, 'proxy': node['name']})
            targets.append({'device': user['name'], 'route': 'us' if index == 0 else 'eu', 'port': port,
                            'expected_ip': manifest['entry']['address'] if index == 0 else manifest['relay']['address']})
    original_url = urllib.parse.urlsplit(manifest['users'][0]['subscription_url'])
    invalid_url = urllib.parse.urlunsplit((original_url.scheme, original_url.netloc, '/invalid-subscription-test', '', ''))
    try:
        get_url(invalid_url, 'verification')
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    else:
        raise RuntimeError('Invalid subscription token was accepted')
    report['invalid_token_404'] = True
    config = {'allow-lan': False, 'ipv6': True, 'mode': 'rule', 'log-level': 'warning',
              'dns': {'enable': False}, 'listeners': listeners, 'proxies': nodes, 'rules': ['MATCH,REJECT']}
    private_write(work / 'client.json', dumps(config))
    print(f"Verified {len(manifest['users'])} published subscriptions in both formats.", flush=True)
    log = open(work / 'client.log', 'wb')
    process = subprocess.Popen([client, '-d', str(work), '-f', str(work / 'client.json')], stdout=log, stderr=log)
    try:
        for attempt in range(50):
            if process.poll() is not None:
                raise RuntimeError('Isolated verification client failed to start')
            try:
                with socket.create_connection(('127.0.0.1', targets[0]['port']), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError('Isolated verification client did not open its listener')
        before = stats(primary)
        def check_target(target):
            result = trace(target['port'])
            expected_country = 'US' if target['route'] == 'us' else 'DE'
            if not result['ok'] or result['ip'] != target['expected_ip'] or result['country'] != expected_country:
                raise RuntimeError(f"{target['device']} / {target['route']}: unexpected or unreachable exit")
            return {'device': target['device'], 'route': target['route'], **result}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            report['exits'] = list(pool.map(check_target, targets))
        after = stats(primary)
        for user in manifest['users']:
            for key in ('email', 'eu_email'):
                counter = f"user>>>{user[key]}>>>traffic>>>downlink"
                if after.get(counter, 0) <= before.get(counter, 0):
                    raise RuntimeError('Expected per-device route counter did not increase')
        report['all_identity_counters_increased'] = True
        print(f'All {len(targets)} authenticated paths reached their expected US/DE public IPs.', flush=True)
        for target in targets[:2]:
            report['udp'][target['route']] = udp_source(target['port'], target['expected_ip'])
        print('UDP source-address verification passed for both exits.', flush=True)
        if args.fault_test:
            fault_test(primary, manifest['relay'], targets[0]['port'], targets[1]['port'], report)
            print('European HTTPS/UDP failed closed; US stayed online; Europe recovered.', flush=True)
        primary.run('/usr/local/bin/vless-traffic collect')
        totals = json.loads(primary.run('/usr/local/bin/vless-traffic show --json'))
        routes = json.loads(primary.run('/usr/local/bin/vless-traffic show --json --by-route'))
        if len(totals) != len(manifest['users']) or len(routes) != len(manifest['users']) * 2:
            raise RuntimeError('Persistent accounting device/route totals do not match')
        report['accounting'] = {'devices': len(totals), 'routes': len(routes)}
        for host in (primary, europe):
            host.run('systemctl is-active xray')
        report['services_active'] = True
        report['passed'] = True
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        log.close()
        private_write(work / 'report.json', dumps(report))
    private_write(folder / 'verification-latest', str(work) + '\n')
    print(f'PASS. Private verification report: {work / "report.json"}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment', type=Path)
    parser.add_argument('--client')
    parser.add_argument('--fault-test', action='store_true', help='Briefly block only the US-to-EU relay path, with automatic undo')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        verify(args)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        # Do not include HTTP exceptions, whose strings can contain subscription tokens.
        message = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__
        print('[ERROR] ' + message, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
