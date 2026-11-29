"""Run with python3 tests/browser_badge.py; mock iOS APIs in Chrome, without sending a real push."""
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r"""
<script>
const standalone = !location.search;
const applied = [], writes = [];
const subscription = {toJSON: () => ({endpoint: 'mock Apple endpoint'}), unsubscribe: async () => writes.push('unsubscribe')};
const worker = {active: {postMessage: (data) => applied.push(data.count)}, pushManager: {
  subscribe: async (options) => {
    if (!options.userVisibleOnly || options.applicationServerKey.length !== 65) throw Error('bad subscribe options');
    return subscription;
  },
  getSubscription: async () => subscription,
}};
Object.defineProperties(navigator, {
  standalone: {value: standalone}, setAppBadge: {value: async () => {}}, clearAppBadge: {value: async () => {}},
  serviceWorker: {value: {register: async (url) => { if (url !== '/push-worker.js') throw Error(url); }, ready: Promise.resolve(worker)}},
});
Object.defineProperty(window, 'PushManager', {value: function () {}});
const rows = ['A', 'B'].map((name) => ({name, nickname: name, agent: 'claude', agent_label: 'Claude', state: 'idle', created: 1,
  reply: {id: 'r' + name, scope: 's' + name, at: Date.now() - 50000}}));
let badge = {enabled: false, revision: 1, count: 0, unread: []};
function unread(keys) { badge = {...badge, revision: badge.revision + 1, count: keys.length, unread: keys}; }
window.fetch = async (url, options) => {
  const ok = (data) => ({ok: true, status: 200, json: async () => structuredClone(data)});
  if (url === '/api/me') return ok({login: true, password_set: true});
  if (url === '/api/sessions') return ok({sessions: rows, options: {}, agents: {}, badge});
  if (url === '/api/push') {
    const body = options.body && JSON.parse(options.body);
    if (body?.action === 'enable') { writes.push(body.subscription.endpoint); badge = {...badge, enabled: true}; unread([]); }
    if (body?.action === 'read') { writes.push(body.session); unread(badge.unread.filter((key) => key !== body.session)); }
    if (body?.action === 'disable') { badge = {...badge, enabled: false}; unread([]); }
    return ok({key: 'A'.repeat(87), badge});
  }
  const match = url.match(/^\/api\/sessions\/([AB])\/output/);
  if (match) return ok({session: rows.find((row) => row.name === match[1]), version: '1', text: 'reply', badge});
  throw Error(url);
};
const element = (id) => document.getElementById(id);
const card = (name) => document.querySelector('.card[data-name="' + name + '"]');
const dots = () => document.querySelectorAll('.dot.unread').length;
async function until(condition, label) {
  const deadline = Date.now() + 5000;
  while (!condition()) {
    if (Date.now() >= deadline) throw Error(label);
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}
window.addEventListener('load', async () => {
  const result = document.body.appendChild(document.createElement('pre')); result.id = 'badge-test';
  try {
    const button = element('badge-toggle');
    await until(() => card('A'), 'list did not load');
    if (standalone) {
      await until(() => !button.hidden, 'enable control missing');
      button.click();
      await until(() => button.textContent === '关闭角标' && writes[0] === 'mock Apple endpoint', 'did not opt in');
      unread(['A:1', 'B:1']);
      await until(() => applied.at(-1) === 2 && dots() === 2, 'no badge for two replies');
      card('A').click();
      await until(() => applied.at(-1) === 1 && writes.includes('A:1'), 'opening A did not decrement');
      element('back').click();
      await until(() => dots() === 1, 'read conversation still has a dot');
      card('B').click();
      await until(() => applied.at(-1) === 0 && writes.includes('B:1'), 'opening B did not clear');
      element('back').click();
      button.click();
      await until(() => writes.includes('unsubscribe') && button.textContent === '开启角标', 'unsubscribe did not finish');
    } else if (!button.hidden || applied.length) throw Error('ordinary Safari-style tab displayed badge controls');
    result.textContent = 'PASS';
  } catch (error) { result.textContent = 'FAIL: ' + error.message; }
});
</script>
"""

if __name__ == '__main__':
    chrome = (os.environ.get('CHROME_BIN') or shutil.which('google-chrome')
              or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    html = (ROOT / 'static/index.html').read_text().replace('<script src="/app.js"></script>', HARNESS + '<script src="app.js"></script>')
    with tempfile.TemporaryDirectory(prefix='agentchat-badge-test-') as directory:
        path = Path(directory)
        (path / 'index.html').write_text(html)
        shutil.copyfile(ROOT / 'static/app.js', path / 'app.js')
        for mode, suffix in (('home-screen app', ''), ('browser tab', '?tab')):
            result = subprocess.run([
                chrome, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                f'--user-data-dir={path / mode}', '--window-size=375,820', '--virtual-time-budget=16000',
                '--dump-dom', (path / 'index.html').as_uri() + suffix,
            ], capture_output=True, text=True, timeout=30, check=True)
            marker = re.search(r'<pre id="badge-test">(.*?)</pre>', result.stdout)
            status = marker[1] if marker else 'no browser result'
            print(f'{mode}: {status}', flush=True)
            if status != 'PASS':
                raise SystemExit(1)
