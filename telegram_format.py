"""Agent replies (Markdown) as Telegram messages: HTML parse mode, at most LIMIT characters a message.

Telegram shows a small HTML subset (b, i, s, code, pre, a, blockquote). A Markdown table does not line up in a
phone's proportional font, so each row becomes a group: its first cell as the title, the other cells as
"column: value" lines. Every chunk also keeps its plain text, sent instead if Telegram refuses the HTML.
"""
import html
import re

# Telegram's limit is 4096 characters of text after entities are parsed; the HTML is longer than the text, so
# measuring the HTML against a lower bound always stays inside it.
LIMIT = 3800
MAX_FILES = 10

FENCE = re.compile(r'^\s*(`{3,}|~{3,})\s*([\w+#.-]*)\s*$')
HEADING = re.compile(r'^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$')
TABLE_ROW = re.compile(r'^\s*\|.*\|\s*$')
TABLE_RULE = re.compile(r'^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$')
QUOTE = re.compile(r'^\s{0,3}>\s?(.*)$')
BULLET = re.compile(r'^(\s*)[-*+]\s+(.*)$')
RULE = re.compile(r'^\s{0,3}([-*_])(\s*\1){2,}\s*$')
SEND_FILE = re.compile(r'^\s*\[\[send-file:\s*(.+?)\s*(?:\|\s*(.*?)\s*)?\]\]\s*$')


def extract_send_files(text):
    """Lines '[[send-file: path | caption]]' outside fenced code: (text without them, [(path, caption)])."""
    out, files, fence = [], [], None
    for line in text.split('\n'):
        match = FENCE.match(line)
        if match and (fence is None or match.group(1)[0] == fence):
            fence = None if fence else match.group(1)[0]
        elif fence is None:
            found = SEND_FILE.match(line)
            if found:
                files.append((found.group(1).strip(), (found.group(2) or '').strip()))
                continue
        out.append(line)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(out)).strip(), files


def inline(text):
    """One line of Markdown as Telegram HTML: code spans, links, bold, italic and strikethrough."""
    keep = []

    def hold(markup):
        keep.append(markup)
        return '\x00%d\x00' % (len(keep) - 1)

    text = re.sub(r'`([^`\n]+)`', lambda m: hold('<code>%s</code>' % html.escape(m.group(1), quote=False)), text)
    text = re.sub(r'\[([^\]\n]+)\]\((https?://[^)\s]+)\)',
                  lambda m: hold('<a href="%s">%s</a>' % (html.escape(m.group(2)), html.escape(m.group(1), quote=False))),
                  text)
    text = html.escape(text, quote=False)
    text = re.sub(r'\*\*(?=\S)(.+?)(?<=\S)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'(?<![*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*\w])', r'<i>\1</i>', text)
    text = re.sub(r'~~(?=\S)(.+?)(?<=\S)~~', r'<s>\1</s>', text)
    return re.sub(r'\x00(\d+)\x00', lambda m: keep[int(m.group(1))], text)


def plain_inline(text):
    """The same line without Markdown marks, for the plain-text fallback."""
    text = re.sub(r'\[([^\]\n]+)\]\((https?://[^)\s]+)\)', r'\1 (\2)', text)
    return re.sub(r'\*\*(?=\S)(.+?)(?<=\S)\*\*', r'\1', text).replace('`', '')


def cells(line):
    line = line.strip()
    if line.startswith('|'):
        line = line[1:]
    if line.endswith('|') and not line.endswith('\\|'):
        line = line[:-1]
    return [cell.strip().replace('\\|', '|') for cell in re.split(r'(?<!\\)\|', line)]


def table_blocks(lines):
    """A Markdown table as one (html, plain) block per row."""
    header = cells(lines[0])
    blocks = []
    for line in lines[2:]:
        row = cells(line)
        row += [''] * (len(header) - len(row))
        title = row[0] or '—'
        if len(header) == 2:
            blocks.append(('• <b>%s</b>：%s' % (inline(title), inline(row[1])),
                           '• %s：%s' % (plain_inline(title), plain_inline(row[1]))))
            continue
        html_lines, plain_lines = ['<b>%s</b>' % inline(title)], [plain_inline(title)]
        for name, value in zip(header[1:], row[1:]):
            if value:
                html_lines.append('  %s：%s' % (inline(name), inline(value)))
                plain_lines.append('  %s：%s' % (plain_inline(name), plain_inline(value)))
        blocks.append(('\n'.join(html_lines), '\n'.join(plain_lines)))
    return blocks


def code_blocks(lines, language):
    """A fenced block as <pre>, cut into pieces that each fit a message."""
    attr = ' class="language-%s"' % html.escape(language) if language else ''
    pieces, current = [], []

    def flush():
        if current:
            body = '\n'.join(current)
            pieces.append(('<pre><code%s>%s</code></pre>' % (attr, html.escape(body, quote=False)), body))

    size = 0
    for line in lines:
        line = line[:LIMIT - 100]
        cost = len(html.escape(line, quote=False)) + 1
        if current and size + cost > LIMIT - 100:
            flush()
            current, size = [], 0
        current.append(line)
        size += cost
    flush()
    return pieces or [('<pre><code%s></code></pre>' % attr, '')]


def blocks(text):
    """The reply as (html, plain) blocks, joined by blank lines in a message."""
    lines = text.replace('\r\n', '\n').split('\n')
    out, paragraph = [], []

    def flush():
        if paragraph:
            out.append(('\n'.join(inline(line) for line in paragraph), '\n'.join(plain_inline(line) for line in paragraph)))
            paragraph.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        fence = FENCE.match(line)
        if fence:
            flush()
            mark = fence.group(1)
            end = next((k for k in range(i + 1, len(lines))
                        if lines[k].strip().startswith(mark[0] * len(mark)) and not lines[k].strip().strip(mark[0])), len(lines))
            out.extend(code_blocks(lines[i + 1:end], fence.group(2)))
            i = end + 1
            continue
        if TABLE_ROW.match(line) and i + 1 < len(lines) and TABLE_RULE.match(lines[i + 1]):
            flush()
            end = i + 2
            while end < len(lines) and TABLE_ROW.match(lines[end]):
                end += 1
            out.extend(table_blocks(lines[i:end]))
            i = end
            continue
        if not line.strip():
            flush()
        elif HEADING.match(line):
            flush()
            title = HEADING.match(line).group(1)
            out.append(('<b>%s</b>' % inline(title), plain_inline(title)))
        elif RULE.match(line):
            flush()
        elif QUOTE.match(line):
            flush()
            quoted = []
            while i < len(lines) and QUOTE.match(lines[i]):
                quoted.append(QUOTE.match(lines[i]).group(1))
                i += 1
            out.append(('<blockquote>%s</blockquote>' % '\n'.join(inline(q) for q in quoted), '\n'.join('> ' + q for q in quoted)))
            continue
        else:
            bullet = BULLET.match(line)
            paragraph.append(bullet.group(1) + '• ' + bullet.group(2) if bullet else line)
        i += 1
    flush()
    return split_long(out)


def split_long(items):
    """A paragraph longer than a message is cut at line breaks, a single huge line at LIMIT characters."""
    out = []
    for markup, plain in items:
        if len(markup) <= LIMIT:
            out.append((markup, plain))
            continue
        if markup.startswith('<pre>'):
            out.append((markup[:LIMIT], plain[:LIMIT]))  # code_blocks() already keeps each piece inside LIMIT
            continue
        lines, current, size = plain.split('\n'), [], 0
        for line in lines:
            cost = len(html.escape(line, quote=False)) + 1
            if current and size + cost > LIMIT:
                out.append((html.escape('\n'.join(current), quote=False), '\n'.join(current)))
                current, size = [], 0
            while cost > LIMIT:  # one line longer than a message: pieces that each fill one
                piece, end = '', 0
                while end < len(line) and len(html.escape(line[:end + 1], quote=False)) <= LIMIT - 2:
                    end += 1
                piece, line = line[:end], line[end:]
                out.append((html.escape(piece, quote=False), piece))
                cost = len(html.escape(line, quote=False)) + 1
            if line:
                current.append(line)
                size += cost
        if current:
            out.append((html.escape('\n'.join(current), quote=False), '\n'.join(current)))
    return out


def chunks(text):
    """The reply as messages: [(html, plain)], each within LIMIT."""
    out, markup, plain = [], [], []
    size = 0
    for block_html, block_plain in blocks(text):
        cost = len(block_html) + 2
        if markup and size + cost > LIMIT:
            out.append(('\n\n'.join(markup), '\n\n'.join(plain)))
            markup, plain, size = [], [], 0
        markup.append(block_html)
        plain.append(block_plain)
        size += cost
    if markup:
        out.append(('\n\n'.join(markup), '\n\n'.join(plain)))
    return out or [('（空答复）', '（空答复）')]


def escape(text):
    return html.escape(text, quote=False)
