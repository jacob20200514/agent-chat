"""Run with Python and Google Chrome; deterministic recorder and network events."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r"""
<script>
const session = (name, agent) => ({name, nickname: name, agent, state: 'idle', created: 1});
const sessions = {A: session('A', 'claude'), B: session('B', 'codex'), G: session('G', 'agy'), Shell: session('Shell', null)};
let allowed = false, uploads = [], sends = [], releases = 0, requests = 0, pausePermission = false, grant, voiceMenu = false;
const output = {A: [], B: [], G: [], Shell: []};
let imageUploads = 0, statusChecks = [];
const response = (data, status = 200) => ({ok: status === 200, status, json: async () => data});
Object.defineProperty(navigator, 'mediaDevices', {value: {getUserMedia: async () => {
  requests++;
  if (!allowed) throw new DOMException('denied', 'NotAllowedError');
  if (pausePermission) await new Promise(resolve => { grant = resolve; });
  return {getTracks: () => [{stop: () => releases++, addEventListener() {}}]};
}}});
// Safari can advertise both formats, but its WebM can contain broken audio timestamps.
// Exercise MP4 preference and the fallback on browsers without MP4.
window.MediaRecorder = class {
  static isTypeSupported(type) { return type === 'audio/webm;codecs=opus' || (innerWidth < 900 && type === 'audio/mp4'); }
  constructor(_, {mimeType}) { this.mimeType = mimeType; this.state = 'inactive'; }
  start() { this.state = 'recording'; }
  stop() {
    this.state = 'inactive';
    queueMicrotask(() => { this.ondataavailable({data: new Blob(['recorded'])}); this.onstop(); });
  }
};
function send(name, body, background = false) {
  sends.push({name, ...body, background});
  if (voiceMenu) return response({code: 'VOICE_CHOICE_OPEN', error: '请先退出菜单', ...(background && {text: body.text})}, 409);
  output[name].push('❯ ' + body.text);
  return response({});
}
window.fetch = async (url, options) => {
  if (url === '/api/me') return response({login: true, password_set: true});
  if (url === '/api/sessions') return response({sessions: Object.values(sessions), agents:{}, options:{}, transcription_supported: true});
  if (url.startsWith('/api/upload')) { imageUploads++; return response({path: '/tmp/test.png', image: true}); }
  const [,name,action] = url.match(/^\/api\/sessions\/([^/]+)\/(\w+)/);
  if (action === 'output') return response({session: sessions[name], text: ['Ready', ...output[name]].join('\n\n'), version: String(output[name].length)});
  if (action === 'voice' && !options?.method) {
    // The page asks whether a message whose reply was lost reached the Mac.
    const id = new URL(url, location.href).searchParams.get('id');
    statusChecks.push(id);
    return response({sent: sends.some((sent) => sent.id === id), working: false});
  }
  if (action === 'voice') {
    const query = new URL(url, location.href).searchParams;
    const args = {id: query.get('id'), voice_session: {agent: query.get('agent'), created: Number(query.get('created'))}};
    // Like server.py: the attachment lines follow the transcript.
    const text = (transcript) => [transcript, ...query.getAll('attach')].join('\n');
    return new Promise((resolve, reject) => uploads.push({options, id: args.id, attach: query.getAll('attach'), reply: (data, status = 200) =>
      resolve(status === 200 ? send(name, {...args, text: text(data.text)}, true) : response(data, status)),
      fail: () => reject(new TypeError('Failed to fetch'))}));
  }
  if (action === 'send') return send(name, JSON.parse(options.body));
  throw Error(url);
};
// Headless Chrome has a mouse: the phone-in-landscape query is turned on and off by the test.
const landscapeQuery = Object.assign(new EventTarget(), {matches: false});
const pageMatchMedia = matchMedia.bind(window);
window.matchMedia = (query) => query.includes('orientation: landscape') ? landscapeQuery : pageMatchMedia(query);
function rotate(on) { landscapeQuery.matches = on; landscapeQuery.dispatchEvent(new Event('change')); }
const q = (id) => document.getElementById(id);
const check = (condition, error) => { if (!condition) throw Error(error); };
const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));
async function wait(fn, error) {
  const limit = Date.now() + 3500;
  while (!fn()) { check(Date.now() < limit, error); await sleep(20); }
}
function open(name) {
  if (q('chat').classList.contains('on') && innerWidth < 900) q('back').click();
  document.querySelector(`.card[data-name="${name}"]`).click();
}
const status = () => q('voice-status').textContent;
const recording = () => q('voice-hold').classList.contains('listening');
function pointer(type, y = 160) {
  q('voice-hold').dispatchEvent(new PointerEvent(type, {pointerId: 1, isPrimary: true, button: 0, clientY: y, cancelable: true, bubbles: true}));
}
const press = () => pointer('pointerdown');
const release = () => pointer('pointerup');
function visibility(hidden) {
  Object.defineProperty(document, 'hidden', { configurable: true, value: hidden });
  document.dispatchEvent(new Event('visibilitychange'));
}
const enter = (opts) => q('input').dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', cancelable:true, ...opts}));
window.addEventListener('load', async () => {
  const result = document.body.appendChild(document.createElement('pre')); result.id = 'voice-test';
  try {
    await wait(() => document.querySelector('.card'), 'no sessions');
    open('A');
    check(q('attach').nextElementSibling === q('mic') && !q('mic').hidden &&
      q('input').getBoundingClientRect().width >= 100 && q('send').getBoundingClientRect().right <= innerWidth, 'composer layout');
    q('input').value = '原草稿';
    const files = new DataTransfer(); files.items.add(new File(['img'], 'one.png', {type:'image/png'}));
    q('pick').files = files.files; q('pick').dispatchEvent(new Event('change'));
    q('mic').click();
    const hold = q('voice-hold');
    check(q('input').hidden && q('send').hidden && !hold.hidden && hold.getBoundingClientRect().width >= 180 &&
      hold.textContent === '按住说话' && requests === 0 && q('mic').title === '切换到文字输入', 'mode must replace input without starting the microphone');
    press(); await wait(() => status().includes('权限未开启'), 'permission failure');
    allowed = true; pausePermission = true;
    press(); await wait(() => grant, 'permission request not pending'); release(); grant();
    await wait(() => releases === 1, 'late permission leaked microphone');
    check(uploads.length === 0 && !recording(), 'releasing before permission uploaded an audio clip');
    pausePermission = false;
    press(); await wait(recording, 'did not record');
    q('compose').requestSubmit(); enter({});
    check(q('send').disabled && sends.length === 0 && uploads.length === 0, 'holding sent a message');
    release(); await wait(() => uploads.length === 1, 'no upload after release');
    check(releases === 2 && uploads[0].options.body instanceof Blob &&
      uploads[0].options.body.type.includes(innerWidth < 900 ? 'mp4' : 'webm'), 'wrong recording body or mic left open');
    // The picture picked before recording was uploaded first and goes with the recording.
    check(imageUploads === 1 && uploads[0].attach.join() === '图片：/tmp/test.png', 'picture did not go with the recording');
    uploads[0].reply({text:'Termius 和 tmux'});
    await wait(() => status().includes('已发送'), 'transcript not sent after release');
    check(q('input').hidden && hold.textContent === '按住说话' && sends.length === 1 && sends[0].name === 'A' &&
      sends[0].text === 'Termius 和 tmux\n图片：/tmp/test.png' && sends[0].background && sends[0].voice_session.agent === 'claude' && sends[0].voice_session.created === 1 && imageUploads === 1,
      'release did not send the transcript and the picture to the original agent');
    await wait(() => document.querySelector('#log .block.user')?.textContent.includes('Termius 和 tmux'), 'transcript did not become a user bubble');
    q('mic').click();
    check(!q('input').hidden && hold.hidden && q('input').value === '原草稿' && q('attached').hidden, 'switching back lost draft or kept the sent picture');
    q('mic').click(); press(); await wait(recording, 'second recording failed');
    pointer('pointermove', 60); check(hold.textContent === '松开取消', 'upward cancellation not indicated');
    pointer('pointerup', 60); await sleep(30);
    check(releases === 3 && uploads.length === 1, 'slide to cancel uploaded or leaked mic');
    press(); await wait(recording, 'third recording failed');
    pointer('pointercancel'); await sleep(30);
    check(releases === 4 && uploads.length === 1, 'interrupted press uploaded or leaked mic');
    hold.focus(); hold.dispatchEvent(new KeyboardEvent('keydown', {key:' '}));
    await wait(recording, 'keyboard hold failed');
    hold.dispatchEvent(new KeyboardEvent('keyup', {key:' '})); await wait(() => uploads.length === 2, 'missing keyboard upload');
    q('mic').click();
    q('input').value += '，还在编辑';
    voiceMenu = true;
    uploads[1].reply({text:'第二段'});
    await wait(() => !q('voice-retry').hidden, 'voice retry not shown after a blocked send');
    check(sends.length === 2 && q('input').value === '原草稿，还在编辑', 'blocked voice overwrote draft or retried the menu');
    voiceMenu = false; q('voice-retry').click();
    await wait(() => sends.length === 3 && status().includes('已发送'), 'voice retry failed');
    check(sends[2].id === sends[1].id && sends[2].text === '第二段' && imageUploads === 1 && q('input').value === '原草稿，还在编辑', 'voice retry changed text or its identity');
    const more = new DataTransfer(); more.items.add(new File(['img'], 'two.png', {type:'image/png'}));
    q('pick').files = more.files; q('pick').dispatchEvent(new Event('change'));
    q('mic').click(); press(); await wait(recording, 'failure recording did not start');
    release(); await wait(() => uploads.length === 3, 'missing third upload');
    uploads[2].reply({error:'测试转写失败'}, 503);
    await wait(() => status().includes('测试转写失败'), 'failure not displayed');
    check(!q('attached').hidden && imageUploads === 2 && q('input').value === '原草稿，还在编辑' && sends.length === 3, 'failure lost draft or image or sent something');
    press(); await wait(recording, 'switch-session recording did not start');
    release(); open('B'); // Switch before the recorder even dispatches its final chunk.
    q('input').value = 'B 的草稿';
    await wait(() => uploads.length === 4, 'navigation dropped audio before upload');
    uploads[3].reply({text:'切换会话后仍发送'});
    await sleep(60);
    // The picture stayed after the failed recording, so this one takes it, without uploading it again.
    check(sends.length === 4 && sends[3].background && sends[3].name === 'A' && sends[3].text === '切换会话后仍发送\n图片：/tmp/test.png' && imageUploads === 2,
      'background upload went to the wrong chat, sent twice or lost the picture');
    // The voice/text choice is kept across sessions (README, ec71864): B opens in voice mode, ready to record.
    check(!status() && q('input').value === 'B 的草稿' && !hold.hidden && !hold.disabled, 'background send changed the active composer');
    open('A');
    check(status().includes('已发送') && q('input').value === '原草稿，还在编辑' && !hold.hidden, 'returning to original chat lost voice result or draft');
    press(); await wait(recording, 'background recording did not start');
    release(); await wait(() => uploads.length === 5, 'no upload before backgrounding');
    visibility(true); window.dispatchEvent(new Event('pagehide'));
    voiceMenu = true;
    uploads[4].reply({text:'切到后台后继续转写'});
    await sleep(60);
    visibility(false);
    check(sends.length === 5 && sends[4].background && sends[4].name === 'A' && !q('voice-retry').hidden && status().includes('退出菜单'), 'backgrounding lost the send attempt or its retry');
    voiceMenu = false; q('voice-retry').click();
    await wait(() => sends.length === 6 && status().includes('已发送'), 'background voice retry failed');
    check(sends[5].id === sends[4].id && sends[5].text === '切到后台后继续转写', 'background retry changed message identity');
    // The network drops before the reply: the recording stays, the page asks the Mac, and uploads it again.
    press(); await wait(recording, 'network-loss recording did not start');
    release(); await wait(() => uploads.length === 6, 'no upload before the network failed');
    uploads[5].fail();
    await wait(() => status().includes('自动重试') && !q('voice-cancel').hidden && hold.disabled, 'network failure dropped the recording');
    await wait(() => uploads.length === 7, 'recording was not uploaded again');
    check(statusChecks.join() === uploads[5].id && uploads[6].id === uploads[5].id &&
      uploads[6].options.body === uploads[5].options.body, 'retry did not ask first or changed the recording or its id');
    uploads[6].reply({text:'网络恢复后补发'});
    await wait(() => sends.length === 7 && status().includes('已发送'), 'retried recording not sent');
    // Lost again after the Mac typed it: asking is enough, nothing goes up twice.
    press(); await wait(recording, 'second network-loss recording did not start');
    release(); await wait(() => uploads.length === 8, 'no upload before the reply was lost');
    send('A', {id: uploads[7].id, text: '已到 Mac'}, true); uploads[7].fail();
    await wait(() => status().includes('已发送'), 'delivered recording not confirmed');
    check(uploads.length === 8 && sends.length === 8 && statusChecks.length === 2, 'a delivered recording was uploaded again');
    press(); await wait(recording, 'unreleased recording did not start');
    q('back').click(); release();
    await sleep(30);
    check(uploads.length === 8 && !recording(), 'leaving before release sent a recording');
    open('A');
    q('mic').click(); q('send').click(); await wait(() => sends.length === 9 && !q('input').value && !q('send').disabled, 'manual send failed');
    check(sends[8].name === 'A' && sends[8].text === '原草稿，还在编辑' && !sends[8].voice_session, 'incorrect manual send');
    open('B'); check(q('input').value === 'B 的草稿', 'draft entered the wrong chat');
    open('Shell'); check(q('mic').hidden && !q('send').disabled, 'Shell unexpectedly got a microphone or lost send');
    // Landscape: voice mode fills the screen with the conversation and leaves only the ball (2026-12-04).
    open('A'); rotate(true);
    const full = () => document.body.classList.contains('voice-full');
    const shown = (id) => q(id).getClientRects().length > 0;
    check(!full() && shown('input') && !shown('voice-font'), 'landscape text mode went full screen');
    q('mic').click();
    let ball = hold.getBoundingClientRect(), log = q('log').getBoundingClientRect();
    check(full() && !shown('input') && !shown('send') && !shown('attach') && !shown('mic') && !shown('keys') &&
      !shown('home') && !q('chat').querySelector('header').getClientRects().length && !q('chat').querySelector('.bar').getClientRects().length,
      'full screen left more than the ball');
    // A text-free rail on the very left edge: the ball at its top, + and − at its bottom; the conversation fills the rest.
    const rail = getComputedStyle(q('chat'), '::before'), railWidth = parseFloat(rail.width);
    const [bigger, smaller] = q('voice-font').querySelectorAll('button');
    const fontUp = bigger.getBoundingClientRect(), fontDown = smaller.getBoundingClientRect();
    check(rail.position === 'fixed' && rail.left === '0px' && railWidth === 56 &&
      log.top === 0 && log.left === railWidth && log.right === innerWidth && log.bottom === innerHeight &&
      ball.width === 44 && ball.height === 44 && ball.right <= railWidth && ball.left >= 0 && ball.top === 40 &&
      hold.textContent === '按住说话', 'full screen layout');
    check(shown('voice-font') && bigger.textContent === '+' && smaller.textContent === '−' && fontDown.bottom === innerHeight - 12 && fontUp.width === ball.width && fontUp.bottom <= fontDown.top &&
      fontUp.top > innerHeight * 2 / 3 && fontUp.right <= railWidth && Math.abs(fontUp.left + fontUp.right - ball.left - ball.right) <= 1 &&
      Math.abs(fontDown.left + fontDown.right - ball.left - ball.right) <= 1, 'font buttons not at the bottom of the rail');
    const size = () => getComputedStyle(document.documentElement).getPropertyValue('--reading-size');
    const before = size(); bigger.click(); const larger = size(); smaller.click();
    check(larger !== before && size() === before && full(), 'font buttons below the ball did not change the reading size');
    const asked = requests;
    press(); await sleep(50); release();
    check(!full() && shown('input') && hold.hidden && requests === asked && !recording(), 'a tap on the ball did not go back to text or opened the microphone');
    q('mic').click(); check(full(), 'microphone button did not go full screen again');
    // The ball is at the top edge: only a long slide down cancels; a short roll of the thumb or a slide up does not.
    press(); await wait(recording, 'holding the ball did not record');
    const calm = getComputedStyle(hold).color, freed = releases;
    check(status().includes('下滑取消'), 'landscape recording did not say to slide down to cancel');
    pointer('pointermove', 160 + 119); check(!hold.classList.contains('discard'), 'a short slide down cancelled');
    pointer('pointermove', 0); check(!hold.classList.contains('discard'), 'a slide up cancelled in landscape');
    pointer('pointermove', 160 + 121); check(hold.classList.contains('discard') && getComputedStyle(hold).color !== calm, 'a long slide down was not shown as cancelling');
    pointer('pointerup', 160 + 121); await sleep(30);
    check(releases === freed + 1 && uploads.length === 8 && status().includes('已取消') && full(), 'sliding down did not cancel the ball recording');
    press(); await wait(recording, 'holding the ball did not record');
    const row = q('voice-row').getBoundingClientRect();
    check(status().includes('录音中') && q('log').getBoundingClientRect().bottom === innerHeight && row.left >= ball.right && row.width > 0,
      'recording status pushed the conversation up or covered the ball');
    release(); await wait(() => uploads.length === 9, 'ball recording not uploaded');
    check(full() && !hold.disabled && hold.classList.contains('busy'), 'ball disabled while sending');
    press(); await sleep(50); release();
    check(!full() && shown('input'), 'a tap while sending did not leave full screen');
    uploads[8].reply({text:'横屏语音'});
    await wait(() => sends.length === 10 && status().includes('已发送'), 'ball recording not sent after leaving full screen');
    check(sends[9].name === 'A' && sends[9].text === '横屏语音', 'wrong ball recording send');
    q('mic').click(); rotate(false);
    check(!full() && !hold.hidden && hold.getBoundingClientRect().width >= 180 && shown('mic') && !shown('voice-font'), 'portrait did not restore the hold button');
    await wait(() => q('log').firstElementChild, 'portrait conversation was not drawn');
    const portraitBlock = q('log').firstElementChild, portraitText = q('log').textContent;
    rotate(true);
    check(full() && q('log').firstElementChild === portraitBlock, 'turning to landscape replaced the conversation');
    // A quick swipe to the right over the conversation goes back to the session list, at any landscape width.
    const swipe = (dx) => {
      const log = q('log');
      const touch = (x) => new Touch({identifier: 1, target: log, clientX: x, clientY: 200});
      log.dispatchEvent(new TouchEvent('touchstart', {touches: [touch(100)], changedTouches: [touch(100)], bubbles: true}));
      log.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [touch(100 + dx)], bubbles: true}));
    };
    swipe(40); check(full() && q('chat').classList.contains('on'), 'a short swipe left the chat');
    swipe(120); check(!full() && q('home').classList.contains('on') && !q('chat').classList.contains('on'), 'a swipe to the right in landscape did not go back to the list');
    open('A');
    check(full() && q('log').textContent === portraitText, 'reopening the chat in landscape did not show the conversation immediately');
    q('back').click(); check(!full(), 'leaving the chat stayed full screen');
    rotate(false);
    open('G');
    check(shown('mic') && shown('voice-hold') && !shown('attach'), 'AGY voice must work without file access');
    press(); await wait(recording, 'AGY did not record'); release();
    await wait(() => uploads.length === 10, 'AGY did not upload');
    uploads[9].reply({text: '给 Gemini 的语音'});
    await wait(() => sends.length === 11 && status().includes('已发送'), 'AGY voice did not send');
    check(sends[10].name === 'G' && sends[10].voice_session.agent === 'agy' && sends[10].text === '给 Gemini 的语音',
      'AGY voice went to the wrong agent');
    result.textContent = 'PASS';
  } catch (error) { result.textContent = 'FAIL: ' + error.message; }
});
</script>
"""


def main():
    chrome = (os.environ.get('CHROME_BIN') or shutil.which('google-chrome')
              or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    html = (ROOT / 'static/index.html').read_text().replace('<script src="/app.js"></script>', HARNESS + '<script src="app.js"></script>')
    with tempfile.TemporaryDirectory(prefix='agentchat-voice-test-') as directory:
        path = Path(directory)
        (path / 'index.html').write_text(html)
        shutil.copyfile(ROOT / 'static/app.js', path / 'app.js')
        for width in (1200, 375):
            result = subprocess.run([
                chrome, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                f'--user-data-dir={path / str(width)}', f'--window-size={width},820',
                '--virtual-time-budget=16000', '--dump-dom', (path / 'index.html').as_uri(),
            ], capture_output=True, text=True, timeout=30, check=True)
            marker = re.search(r'<pre id="voice-test">(.*?)</pre>', result.stdout)
            status = marker[1] if marker else 'no browser result'
            print(f'{width}px: {status}', flush=True)
            if status != 'PASS':
                raise SystemExit(1)


if __name__ == '__main__':
    main()
