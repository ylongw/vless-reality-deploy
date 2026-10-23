import base64
import copy
import json
import sqlite3
import unittest
from urllib.parse import parse_qs, urlparse

from dual_exit import BLOCK_TAG, EU_TAG, build_primary, clash_subscription, shadowrocket_subscription
from traffic_stats import record_sample, report


class DualExitTests(unittest.TestCase):
    def setUp(self):
        self.user = {'name': 'phone', 'email': 'phone@vps', 'uuid': '00000000-0000-4000-8000-000000000001',
                     'token': 'a' * 32, 'subscription_url': 'http://192.0.2.1/' + 'a' * 32}
        self.config = {'inbounds': [{'tag': 'vless-in', 'port': 443, 'protocol': 'vless',
            'settings': {'clients': [{'id': self.user['uuid'], 'email': self.user['email']}]},
            'streamSettings': {'security': 'reality'}}],
            'outbounds': [{'tag': 'direct', 'protocol': 'freedom'}],
            'routing': {'rules': [{'type': 'field', 'inboundTag': ['api-in'], 'outboundTag': 'api'}]}}
        self.relay = {'uuid': '00000000-0000-4000-8000-000000000002', 'address': '192.0.2.2',
                      'port': 443, 'public_key': 'test-key', 'sni': 'example.org', 'short_id': '1234abcd'}
        self.entry = {**self.relay, 'address': '192.0.2.1'}

    def test_migration_preserves_old_identity_and_is_idempotent(self):
        before = copy.deepcopy(self.config)
        config, users = build_primary(self.config, [self.user], self.relay)
        self.assertEqual(self.config, before)
        for field in ('uuid', 'token', 'subscription_url'):
            self.assertEqual(users[0][field], self.user[field])
        again, again_users = build_primary(config, users, self.relay)
        self.assertEqual((config, users), (again, again_users))

    def test_fixed_exit_and_deny_by_default(self):
        config, users = build_primary(self.config, [self.user], self.relay)
        self.assertEqual(config['outbounds'][0]['protocol'], 'blackhole')
        rules = config['routing']['rules']
        self.assertEqual(rules[0]['outboundTag'], 'api')
        self.assertEqual(rules[1]['user'], [users[0]['eu_email']])
        self.assertEqual(rules[1]['outboundTag'], EU_TAG)
        self.assertEqual(rules[2]['user'], [self.user['email']])
        self.assertEqual(rules[2]['outboundTag'], 'direct')
        self.assertEqual(rules[-1]['outboundTag'], BLOCK_TAG)
        self.assertNotIn('balancers', config['routing'])

    def test_unknown_client_or_rule_is_not_silently_overwritten(self):
        self.config['routing']['rules'].append({'network': 'tcp', 'outboundTag': 'direct'})
        with self.assertRaises(ValueError):
            build_primary(self.config, [self.user], self.relay)

    def test_both_formats_point_to_us_with_distinct_credentials(self):
        _, users = build_primary(self.config, [self.user], self.relay)
        user = users[0]
        links = base64.b64decode(shadowrocket_subscription(user, self.entry)).decode().splitlines()
        self.assertEqual(len(links), 2)
        self.assertEqual({urlparse(link).hostname for link in links}, {'192.0.2.1'})
        self.assertEqual(len({urlparse(link).username for link in links}), 2)
        for link in links:
            self.assertEqual(parse_qs(urlparse(link).query)['security'], ['reality'])
        clash = json.loads(clash_subscription(user, self.entry))
        self.assertEqual(len(clash['proxies']), 2)
        self.assertNotIn('DIRECT', clash['proxy-groups'][0]['proxies'])
        self.assertNotIn(self.relay['uuid'], json.dumps(clash))
        self.assertNotIn(self.relay['address'], json.dumps(clash))

    def test_traffic_history_merges_devices_without_double_counting(self):
        db = sqlite3.connect(':memory:')
        db.executescript('CREATE TABLE state(user TEXT PRIMARY KEY,session TEXT,uplink INTEGER,downlink INTEGER);'
                         'CREATE TABLE samples(captured_at TEXT,user TEXT,uplink INTEGER,downlink INTEGER,session TEXT);')
        users = ['phone@vps', 'phone+eu@vps']
        counters = {users[0]: {'uplink': 10, 'downlink': 20}, users[1]: {'uplink': 30, 'downlink': 40}}
        record_sample(db, users, counters, 'session1', '2026-10-16')
        record_sample(db, users, counters, 'session1', '2026-10-16')
        self.assertEqual(report(db)[0]['total_bytes'], 100)
        self.assertEqual(len(report(db, by_route=True)), 2)
        record_sample(db, users, {users[1]: {'uplink': 2, 'downlink': 3}}, 'session2', '2026-10-17')
        self.assertEqual(report(db)[0]['total_bytes'], 105)


if __name__ == '__main__':
    unittest.main()
