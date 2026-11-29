"""The chat page's output over a slow link: the end of the pane first, then only what changed, gzipped."""
import gzip
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server


def applied(old, change):  # what static/app.js patched() does
    lines = old.split('\n')
    return '\n'.join(lines[change['drop']:change['drop'] + change['keep']] + change['tail'])


HISTORY = '\n'.join(f'{n} 第 {n} 行输出' if n % 7 else '' for n in range(2000))


class Patch(unittest.TestCase):
    def check(self, old, new, most_tail):
        change = server.output_patch(old, new)
        self.assertEqual(applied(old, change), new)
        self.assertLessEqual(len(change['tail']), most_tail)

    def test_new_lines_at_the_end(self):
        self.check(HISTORY, HISTORY + '\n⏺ 新的回复\n  第二行', 2)

    def test_last_lines_redrawn(self):
        self.check(HISTORY + '\n✻ Working… (3s)', HISTORY + '\n✻ Working… (4s)\n  ⎿ 读取文件', 2)

    def test_top_lines_scrolled_off_as_the_history_fills(self):
        lines = HISTORY.split('\n')
        self.check(HISTORY, '\n'.join(lines[40:] + ['新的一行', '']), 2)
        self.check(HISTORY, '\n'.join(lines[43:] + ['新的一行']), 1)  # starting on a line repeated above

    def test_unrelated_and_empty_texts(self):
        for old, new in ((HISTORY, '全新的屏幕\n第二行'), ('', HISTORY), (HISTORY, ''), ('a\n\nb', 'a\n\nb'), ('', '')):
            change = server.output_patch(old, new)
            self.assertEqual(applied(old, change), new)


class Endpoint(unittest.TestCase):
    def test_first_screen_then_full_then_changes_only(self):
        screen = {'text': HISTORY}
        with (
            tempfile.TemporaryDirectory() as data,
            patch.object(server, 'DATA', Path(data)),
            patch.object(server, 'list_sessions', side_effect=lambda only=None: [dict(name='s', agent=None, state='unknown')]),
            patch.object(server, 'capture', side_effect=lambda name: screen['text']),
            patch.dict(server.recent_output, clear=True),
            ThreadingHTTPServer(('127.0.0.1', 0), server.Handler) as httpd,
        ):
            cookie = server.COOKIE + '=' + server.new_login(False)
            worker = threading.Thread(target=httpd.serve_forever)
            worker.start()

            def get(query='', zipped=False):
                headers = {'Cookie': cookie, **({'Accept-Encoding': 'gzip, deflate, br'} if zipped else {})}
                req = Request(f'http://127.0.0.1:{httpd.server_port}/api/sessions/s/output' + query, headers=headers)
                with build_opener(ProxyHandler({})).open(req, timeout=5) as response:
                    body = response.read()
                    self.assertEqual(response.headers.get('Content-Encoding'), 'gzip' if zipped else None)
                    return json.loads(gzip.decompress(body) if zipped else body), len(body)

            try:
                first, _ = get('?first=1', zipped=True)
                self.assertTrue(first['partial'])
                self.assertNotIn('version', first)
                self.assertEqual(first['text'], '\n'.join(HISTORY.split('\n')[-server.FIRST_LINES:]))

                full, plain_size = get()
                _, zipped_size = get(zipped=True)
                self.assertEqual(full['text'], HISTORY)
                self.assertLess(zipped_size, plain_size / 3)

                held = full['text']
                for step in range(server.OUTPUT_VERSIONS + 2):  # each poll answered against the copy the page holds
                    screen['text'] += f'\n⏺ 第 {step} 段回复'
                    reply, size = get('?have=' + full['version'])
                    self.assertNotIn('text', reply)
                    self.assertLess(size, 500)
                    held, full = applied(held, reply['patch']), reply
                    self.assertEqual(held, screen['text'])

                for ask in ('have', 'since'):
                    unchanged, _ = get(f'?{ask}=' + full['version'])
                    self.assertEqual(set(unchanged) - {'session'}, {'version'})
                self.assertEqual(get('?have=0123456789abcdef')[0]['text'], screen['text'])  # a copy no longer kept
                # A page still running the script from before patches asks with since= and reads only full text.
                screen['text'] += '\n⏺ 给旧页面的回复'
                self.assertEqual(get('?since=' + full['version'])[0]['text'], screen['text'])
                short = 'only\nthree\nlines'
                screen['text'] = short
                self.assertEqual(get('?first=1')[0], {**get()[0], 'text': short})  # short enough to send whole
            finally:
                httpd.shutdown()
                worker.join()


if __name__ == '__main__':
    unittest.main()
