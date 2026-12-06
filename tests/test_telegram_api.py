"""The Bot API client: results, error kinds without the token, uploads, downloads, kept-alive connections."""
import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import telegram_api
from telegram_fake import TOKEN, FakeTelegram


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeTelegram()
        self.addCleanup(self.fake.close)
        self.client = telegram_api.Client(TOKEN, None, host='127.0.0.1', port=self.fake.port, secure=False)
        self.addCleanup(self.client.close)

    def test_result_and_one_connection_for_many_calls(self):
        self.assertEqual(self.client.call('getMe')['username'], 'fake_bot')
        first = self.client.lanes['send']['connection'].sock
        self.client.call('sendMessage', {'chat_id': 1, 'text': 'x'})
        self.assertIs(self.client.lanes['send']['connection'].sock, first)

    def test_api_error_carries_status_and_description_but_never_the_token(self):
        self.fake.fail['sendMessage'] = [(429, 'Too Many Requests: retry after 3')]
        with self.assertRaises(telegram_api.TelegramError) as caught:
            self.client.call('sendMessage', {'chat_id': 1, 'text': 'x'})
        error = caught.exception
        self.assertEqual((error.kind, error.status), ('api', 429))
        self.assertIn('Too Many Requests', error.description)
        self.assertNotIn(TOKEN, str(error) + repr(error.args) + error.summary())

    def test_network_error_kind_and_no_token(self):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        client = telegram_api.Client(TOKEN, None, host='127.0.0.1', port=port, secure=False)
        with self.assertRaises(telegram_api.TelegramError) as caught:
            client.call('getMe', timeout=2)
        self.assertEqual(caught.exception.kind, 'network')
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_a_connection_closed_by_the_far_end_is_replaced_once(self):
        self.client.call('getMe')
        self.client.lanes['send']['connection'].sock.shutdown(socket.SHUT_RDWR)
        self.assertEqual(self.client.call('getMe')['username'], 'fake_bot')

    def test_multipart_upload_and_download(self):
        self.client.call('sendDocument', {'chat_id': 1, 'message_thread_id': 7, 'caption': '说明'},
                         files={'document': ('报告.pdf', b'%PDF-1')})
        sent = self.fake.sent('sendDocument')[0]
        self.assertEqual((sent['chat_id'], sent['message_thread_id'], sent['caption']), ('1', '7', '说明'))
        self.assertEqual(sent['document'], {'filename': '报告.pdf', 'data': b'%PDF-1'})
        self.fake.files['files/a'] = b'abc'
        self.assertEqual(self.client.download('files/a', 10), b'abc')
        with self.assertRaises(telegram_api.TelegramError) as caught:
            self.client.download('files/a', 2)
        self.assertEqual(caught.exception.kind, 'too_large')

    def test_proxy_setting(self):
        self.assertEqual(telegram_api.parse_proxy('http://127.0.0.1:1082'), ('127.0.0.1', 1082))
        self.assertIsNone(telegram_api.parse_proxy(''))
        for bad in ('socks5://127.0.0.1:1080', 'http://user:pw@host:1'):
            with self.assertRaises(ValueError):
                telegram_api.parse_proxy(bad)


if __name__ == '__main__':
    unittest.main()
