"""Pictures and files sent from the page: stored under DATA/uploads, path returned, old day folders removed."""
import http.client
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32


class Upload(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        os.environ['AGENT_CHAT_HOME'] = self.home.name
        self.server = importlib.reload(importlib.import_module('server'))
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), self.server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        status, _, headers = self.post('/api/setup', json.dumps({'password': 'first-password'}).encode())
        self.assertEqual(status, 200)
        self.cookie = headers['Set-Cookie'].split(';')[0]
        self.uploads = Path(self.home.name) / 'uploads'

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.home.cleanup()
        del os.environ['AGENT_CHAT_HOME']

    def post(self, path, data, cookie=None, length=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.httpd.server_address[1], timeout=20)
        headers = {'X-Agent-Chat': '1', 'Content-Length': str(len(data) if length is None else length)}
        if cookie:
            headers['Cookie'] = cookie
        connection.request('POST', path, body=data, headers=headers)
        response = connection.getresponse()
        body = json.loads(response.read() or b'{}')
        connection.close()
        return response.status, body, response.headers

    def test_picture_is_saved_privately_and_its_path_returned(self):
        status, body, _ = self.post('/api/upload?name=' + quote('截图.png'), PNG, self.cookie)
        self.assertEqual(status, 200)
        self.assertIs(body['image'], True)
        path = Path(body['path'])
        self.assertEqual(path.parent, self.uploads / time.strftime('%Y%m%d'))
        self.assertRegex(path.name, r'^\d{6}-[0-9a-f]{6}\.png$')
        self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600')
        self.assertEqual(oct(self.uploads.stat().st_mode & 0o777), '0o700')
        self.assertEqual(oct(path.parent.stat().st_mode & 0o777), '0o700')

    def test_formats_are_told_by_content(self):
        self.assertEqual(self.server.image_type(b'\xff\xd8\xff\xe0rest'), 'jpg')
        self.assertEqual(self.server.image_type(b'GIF89a...'), 'gif')
        self.assertEqual(self.server.image_type(b'RIFF\x10\x00\x00\x00WEBPVP8 '), 'webp')
        self.assertIsNone(self.server.image_type(b'\x00\x00\x00\x18ftypheic'))

    def test_other_files_keep_their_name_and_are_not_pictures(self):
        data = b'%PDF-1.7\n...'
        status, body, _ = self.post('/api/upload?name=' + quote('季度 报告(终版).pdf'), data, self.cookie)
        self.assertEqual(status, 200)
        self.assertIs(body['image'], False)
        path = Path(body['path'])
        self.assertEqual(path.parent, self.uploads / time.strftime('%Y%m%d'))
        self.assertRegex(path.name, r'^\d{6}-[0-9a-f]{6}-季度_报告_终版\.pdf$')
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600')
        # A HEIC photo is not one the agents view as a picture: it goes as a file, under its own name.
        status, body, _ = self.post('/api/upload?name=IMG_0001.HEIC', b'\x00\x00\x00\x18ftypheic', self.cookie)
        self.assertIs(body['image'], False)
        self.assertTrue(body['path'].endswith('-IMG_0001.HEIC'))

    def test_file_names_cannot_leave_the_day_folder(self):
        for name, expected in (('../../.ssh/authorized_keys', 'ssh_authorized_keys'), ('', 'file'), ('...', 'file'),
                               ('a' * 200 + '.tar.gz', 'a' * 60 + '.gz'), ('Résumé.docx', 'Résumé.docx'),
                               ('noext', 'noext')):
            self.assertEqual(self.server.file_name(name), expected, name)
        status, body, _ = self.post('/api/upload?name=' + quote('../../evil.sh'), b'echo hi\n', self.cookie)
        self.assertEqual(status, 200)
        self.assertEqual(Path(body['path']).parent, self.uploads / time.strftime('%Y%m%d'))
        # No name (a page from before files): still saved, as "file".
        status, body, _ = self.post('/api/upload', b'notes', self.cookie)
        self.assertTrue(body['path'].endswith('-file'))

    def test_refused_before_the_body_is_read(self):
        # Only headers go out: the server must answer without waiting for the body.
        self.assertEqual(self.post('/api/upload', b'', length=10)[0], 401)
        status, body, _ = self.post('/api/upload', b'', self.cookie, length=self.server.UPLOAD_LIMIT + 1)
        self.assertEqual(status, 413)
        self.assertIn('20 MB', body['error'])
        self.assertEqual(self.post('/api/upload', b'', self.cookie)[0], 400)
        self.assertFalse(self.uploads.exists())

    def test_day_folders_past_the_keep_period_go_with_the_next_picture(self):
        old = time.strftime('%Y%m%d', time.localtime(time.time() - (self.server.UPLOAD_DAYS + 1) * 86400))
        kept = time.strftime('%Y%m%d', time.localtime(time.time() - (self.server.UPLOAD_DAYS - 1) * 86400))
        for name in (old, kept, 'notes'):
            (self.uploads / name).mkdir(parents=True)
            (self.uploads / name / 'a.png').write_bytes(PNG)
        self.assertEqual(self.post('/api/upload', PNG, self.cookie)[0], 200)
        self.assertFalse((self.uploads / old).exists())
        self.assertTrue((self.uploads / kept / 'a.png').exists())
        self.assertTrue((self.uploads / 'notes' / 'a.png').exists())


if __name__ == '__main__':
    unittest.main()
