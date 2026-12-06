import json
import threading
import unittest
from functools import partial
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import push_badge
import server


SUBSCRIPTION = {'endpoint': 'https://web.push.apple.com/push/test', 'keys': {'p256dh': 'A' * 87, 'auth': 'A' * 22}}


class FakePush:
    status = 201

    def __init__(self):
        self.sent = []

    def public_key(self):
        return 'test-public-key'

    def seal(self, subscription):
        return 'sealed-test-subscription'

    def send(self, subscription, badge):
        self.sent.append(badge)
        return self.status


class BadgeTest(unittest.TestCase):
    def setUp(self):
        self.clock = 1000
        self.stored = {}
        self.logins = {'phone': 100, 'other': 100}
        self.push = FakePush()
        self.badges = self.open_badges()
        self.badges.enable('phone', SUBSCRIPTION)
        self.assertNotIn(SUBSCRIPTION['endpoint'], self.stored['push-badges.json'])
        self.assertNotIn(SUBSCRIPTION['keys']['auth'], self.stored['push-badges.json'])

    def open_badges(self):
        return push_badge.Badges(lambda name, default: json.loads(self.stored.get(name, json.dumps(default))),
                                 lambda name, value: self.stored.update({name: json.dumps(value)}),
                                 lambda: self.logins, self.push, lambda: self.clock)

    @staticmethod
    def reply(ident, at, scope='a'):
        return [scope * 24, ident * 24, at]

    def advance(self):
        self.clock += 5000

    def test_background_count_and_read(self):
        a, b = self.reply('1', 1001), self.reply('2', 1002, 'b')
        self.badges.scan({'A:1': self.reply('0', 500), 'B:1': None})
        self.assertEqual(self.badges.status('phone')['count'], 0)
        self.advance()
        self.badges.scan({'A:1': a})
        self.badges.deliver()
        self.assertFalse(self.push.sent)  # The foreground reader gets first chance.
        self.advance()
        self.badges.scan({'A:1': a, 'B:1': b})
        self.badges.deliver()
        self.advance()
        self.badges.deliver()
        self.assertEqual([item['count'] for item in self.push.sent], [2])
        self.assertEqual(self.badges.status('other')['count'], 0)
        self.badges = self.open_badges()
        self.badges.scan({'A:1': a, 'B:1': b})
        self.badges.deliver()
        self.assertEqual(len(self.push.sent), 1)
        read = self.badges.read('phone', {'session': 'A:1', 'ref': a})
        self.assertEqual(read['unread'], ['B:1'])
        self.assertGreater(read['revision'], self.push.sent[0]['revision'])
        self.assertEqual(self.badges.read('phone', {'session': 'B:1', 'ref': b})['count'], 0)
        self.badges.scan({'A:1': a, 'B:1': b})
        self.assertEqual(self.badges.status('phone')['count'], 0)

    def test_read_advanced_before_background_scan(self):
        a, new_a = self.reply('1', 1100), self.reply('2', 1200)
        self.advance()
        self.badges.scan({'A:1': a})
        self.assertEqual(self.badges.read('phone', {'session': 'A:1', 'ref': new_a})['count'], 0)
        for ref in (a, new_a):
            self.badges.scan({'A:1': ref})
            self.assertEqual(self.badges.status('phone')['count'], 0)
        self.badges.scan({'A:1': self.reply('3', 1300)})
        self.assertEqual(self.badges.status('phone')['count'], 1)
        self.badges.read('phone', {'session': 'A:1', 'ref': a})
        self.assertEqual(self.badges.status('phone')['count'], 1)

    def test_read_everywhere_before_and_after_the_scan(self):
        a, b = self.reply('1', 1100), self.reply('2', 1200)
        self.badges.read_everywhere('A:1', a)   # delivered to Telegram before the scan saw it
        self.badges.scan({'A:1': a})
        self.assertEqual(self.badges.status('phone')['count'], 0)
        self.badges.scan({'A:1': b})
        self.assertEqual(self.badges.status('phone')['count'], 1)
        self.badges.read_everywhere('A:1', b)
        self.advance()
        self.badges.deliver()
        self.assertEqual(self.badges.status('phone')['count'], 0)
        self.assertFalse(self.push.sent)
        self.badges.read_everywhere('A:1', a)   # an older reply never takes back a newer read
        self.assertEqual(self.badges.status('phone')['count'], 0)

    def test_one_per_session_and_scope_change(self):
        self.badges.scan({'A:1': self.reply('1', 1100)})
        self.badges.scan({'A:1': self.reply('2', 1200)})
        self.assertEqual(self.badges.status('phone')['count'], 1)
        self.badges.scan({'A:1': None})  # unread survives an unavailable transcript
        self.assertEqual(self.badges.status('phone')['count'], 1)
        self.badges.scan({'A:1': ['b' * 24, None, None]})
        self.assertEqual(self.badges.status('phone')['count'], 0)
        self.badges.scan({'A:1': self.reply('3', 1300, 'b')})
        self.badges.scan({})  # session closed
        self.assertEqual(self.badges.status('phone')['count'], 0)

    def test_retry_invalid_subscription_and_expired_login(self):
        self.badges.scan({'A:1': self.reply('1', 1100)})
        self.advance()
        self.push.status = 503
        self.badges.deliver()
        self.badges.deliver()
        self.assertEqual(len(self.push.sent), 1)
        self.advance()
        self.push.status = 410
        self.badges.deliver()
        self.assertFalse(self.badges.status('phone')['enabled'])
        self.badges.enable('phone', SUBSCRIPTION)
        self.badges.scan({'A:1': self.reply('2', self.clock + 1)})
        del self.logins['phone']
        self.advance()
        self.badges.deliver()
        self.assertEqual(len(self.push.sent), 2)
        self.badges.scan({})
        self.assertFalse(self.badges.status('phone')['enabled'])

    def test_endpoint_is_deduplicated_across_logins(self):
        self.badges.enable('other', SUBSCRIPTION)
        self.assertTrue(self.badges.status('other')['enabled'])
        self.assertFalse(self.badges.status('phone')['enabled'])

    def test_apple_https_origin_only(self):
        for endpoint in ('http://web.push.apple.com/push/test', 'https://push.apple.com.example/a',
                         'https://web.push.apple.com:443/a', 'https://web.push.apple.com@127.0.0.1/a',
                         'https://127.0.0.1/push', 'https://web.push.apple.com/a\n'):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                push_badge.subscription_info(dict(SUBSCRIPTION, endpoint=endpoint))

    def test_pi_completion_requires_idle(self):
        pi = {'agent': 'pi', 'state': 'busy', 'reply': {'scope': 'a', 'id': 'b', 'at': 1}}
        self.assertIsNone(push_badge.reply_ref(pi))
        self.assertEqual(push_badge.reply_ref(dict(pi, state='idle')), ['a', 'b', 1])


class BadgeHttpTest(unittest.TestCase):
    def test_enrollment_requires_login_and_same_origin_and_logout_revokes(self):
        auth = {'logins': {}}
        load = lambda name, default: auth if name == 'auth.json' else default
        badges = push_badge.Badges(load, lambda *_: None, lambda: auth['logins'], FakePush())
        with patch.multiple(server, load=load, save=lambda *_: None, badges=badges):
            with ThreadingHTTPServer(('127.0.0.1', 0), server.Handler) as httpd:
                thread = threading.Thread(target=partial(httpd.serve_forever, poll_interval=0.02), daemon=True)
                thread.start()
                headers = {'X-Agent-Chat': '1'}

                def call(path, body=None, **extra):
                    connection = HTTPConnection(*httpd.server_address, timeout=4)
                    try:
                        connection.request('GET' if body is None else 'POST', path,
                                           None if body is None else json.dumps(body), headers={**headers, **extra})
                        result = connection.getresponse()
                        return result.status, json.loads(result.read())
                    finally:
                        connection.close()

                try:
                    enable = {'action': 'enable', 'subscription': SUBSCRIPTION}
                    self.assertEqual(call('/api/push', enable)[0], 401)
                    headers['Cookie'] = server.COOKIE + '=' + server.new_login(True)
                    self.assertEqual(call('/api/push', enable, Origin='https://different.example')[0], 403)
                    self.assertEqual(call('/api/push')[1]['key'], 'test-public-key')
                    self.assertTrue(call('/api/push', enable)[1]['badge']['enabled'])
                    self.assertEqual(len(badges.devices), 1)
                    self.assertFalse(call('/api/logout', {})[1]['badge']['enabled'])
                    self.assertFalse(badges.devices)
                    self.assertEqual(call('/api/push')[0], 401)
                finally:
                    httpd.shutdown()
                    thread.join()
