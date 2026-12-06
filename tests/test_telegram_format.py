"""Agent replies as Telegram HTML: inline marks, code, tables as groups, splitting, send-file lines."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import telegram_format as fmt


class InlineTest(unittest.TestCase):
    def test_marks_links_and_escaping(self):
        self.assertEqual(fmt.inline('**粗** 和 *斜* 和 `a<b>` 还有 ~~删~~'),
                         '<b>粗</b> 和 <i>斜</i> 和 <code>a&lt;b&gt;</code> 还有 <s>删</s>')
        self.assertEqual(fmt.inline('[文档](https://example.com/a?b=1&c=2)'),
                         '<a href="https://example.com/a?b=1&amp;c=2">文档</a>')
        self.assertEqual(fmt.inline('a < b && c > d'), 'a &lt; b &amp;&amp; c &gt; d')

    def test_identifiers_and_arithmetic_stay_plain(self):
        self.assertEqual(fmt.inline('snake_case_name 和 2 * 3 * 4'), 'snake_case_name 和 2 * 3 * 4')
        self.assertEqual(fmt.inline('`**not bold**`'), '<code>**not bold**</code>')


class BlocksTest(unittest.TestCase):
    def test_heading_list_quote_and_code(self):
        text = '# 标题\n\n- 一\n- 二\n\n> 引用 <x>\n\n```python\nif a < b:\n    pass\n```\n结尾'
        html = fmt.chunks(text)[0][0]
        self.assertIn('<b>标题</b>', html)
        self.assertIn('• 一\n• 二', html)
        self.assertIn('<blockquote>引用 &lt;x&gt;</blockquote>', html)
        self.assertIn('<pre><code class="language-python">if a &lt; b:\n    pass</code></pre>', html)
        self.assertTrue(html.endswith('结尾'))

    def test_table_becomes_groups(self):
        text = '| 品种 | 仓位 | 盈亏 |\n|---|---:|---|\n| BTC | 1.5 | **+3%** |\n| ETH | 2 | -1% |'
        html, plain = fmt.chunks(text)[0]
        self.assertEqual(html, '<b>BTC</b>\n  仓位：1.5\n  盈亏：<b>+3%</b>\n\n<b>ETH</b>\n  仓位：2\n  盈亏：-1%')
        self.assertNotIn('|', plain)

    def test_two_column_table_is_one_line_a_row(self):
        html = fmt.chunks('| 键 | 值 |\n| --- | --- |\n| a | 1 |\n| b | 2 |')[0][0]
        self.assertEqual(html, '• <b>a</b>：1\n\n• <b>b</b>：2')

    def test_unclosed_fence_runs_to_the_end(self):
        self.assertIn('<pre><code>x = 1</code></pre>', fmt.chunks('```\nx = 1')[0][0])


class ChunksTest(unittest.TestCase):
    def test_every_chunk_fits_and_paragraphs_are_kept_whole(self):
        paragraphs = ['第%d段 ' % i + '字' * 900 for i in range(10)]
        chunks = fmt.chunks('\n\n'.join(paragraphs))
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(html) <= fmt.LIMIT for html, _ in chunks))
        joined = '\n\n'.join(plain for _, plain in chunks)
        self.assertEqual(joined, '\n\n'.join(paragraphs))

    def test_long_code_is_split_into_closed_blocks(self):
        code = '\n'.join('line %d <tag>' % i for i in range(1500))
        chunks = fmt.chunks('```\n%s\n```' % code)
        self.assertGreater(len(chunks), 3)
        for html, _ in chunks:
            self.assertLessEqual(len(html), fmt.LIMIT)
            self.assertEqual(html.count('<pre>'), html.count('</pre>'))
        self.assertEqual('\n'.join(plain for _, plain in chunks), code)

    def test_one_huge_line(self):
        chunks = fmt.chunks('x' * 10000)
        self.assertTrue(all(len(html) <= fmt.LIMIT for html, _ in chunks))
        self.assertEqual(''.join(plain for _, plain in chunks), 'x' * 10000)

    def test_empty(self):
        self.assertEqual(fmt.chunks(''), [('（空答复）', '（空答复）')])


class SendFileTest(unittest.TestCase):
    def test_directives_are_taken_out_except_in_code(self):
        text = ('做好了。\n[[send-file: /tmp/a.png | 截图]]\n```\n[[send-file: /tmp/in-code.txt]]\n```\n'
                '  [[send-file: /tmp/b.pdf]]  \n见上。')
        body, files = fmt.extract_send_files(text)
        self.assertEqual(files, [('/tmp/a.png', '截图'), ('/tmp/b.pdf', '')])
        self.assertIn('[[send-file: /tmp/in-code.txt]]', body)
        self.assertNotIn('/tmp/a.png', body)
        self.assertTrue(body.startswith('做好了。') and body.endswith('见上。'))


if __name__ == '__main__':
    unittest.main()
