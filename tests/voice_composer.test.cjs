// Run with node --test tests/voice_composer.test.cjs.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const code = readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');

function composer(storage = new Map(), network) {
  const element = () => Object.assign(new EventTarget(), {
    classList: {toggle() {}}, style: {setProperty() {}}, value: '', textContent: '',
    querySelectorAll: () => [], getAttribute: () => null, setAttribute() {}, focus() {}, blur() {},
  });
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  class MediaRecorder {
    static isTypeSupported() { return true; }
    start() { this.state = 'recording'; }
    stop() {
      this.state = 'inactive';
      this.ondataavailable({data: new Blob(['mock audio'])});
      this.onstop();
    }
  }
  const sent = [];
  let complete;
  const context = vm.createContext({
    document: Object.assign(element(), {getElementById: get, querySelector: element, body: element(), documentElement: element()}),
    window: Object.assign(element(), {isSecureContext: true, MediaRecorder}),
    navigator: {mediaDevices: {getUserMedia: async () => ({getTracks: () => []})}},
    localStorage: {getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    matchMedia: () => element(), getComputedStyle: () => ({getPropertyValue: () => ''}), innerHeight: 800,
    fetch: network || ((url) => new Promise((resolve) => {
      if (url.includes('/voice?')) { sent.push(url); complete = () => resolve({ok: true, json: async () => ({})}); }
    })),
    // Retry pauses pass at once here.
    setTimeout: (callback) => setImmediate(callback),
    Event, Blob, URLSearchParams, MediaRecorder, performance, clearTimeout, setInterval, clearInterval,
  });
  const run = (source) => vm.runInContext(source, context);
  run(code);
  run(`state.transcriptionSupported = true;
    state.sessions = [{name: 'agent', agent: 'pi', state: 'idle', created: 1},
      {name: 'other', agent: 'claude', state: 'idle', created: 2}, {name: 'shell', agent: null, created: 3}];`);
  return {
    run, get, sent, complete: () => complete(),
    open: (name) => run(`openCard({dataset: {name: ${JSON.stringify(name)}}})`),
    click: (id) => get(id).dispatchEvent(new Event('click')),
    key: (type) => get('voice-hold').dispatchEvent(Object.assign(new Event(type), {key: ' '})),
    mode: () => [get('input').hidden, get('send').hidden, get('voice-hold').hidden],
  };
}
const textMode = [false, false, true], voiceMode = [true, true, false];
const flush = () => new Promise(setImmediate);

test('sending a recording and leaving the chat do not switch the composer back to text', async () => {
  const app = composer();
  app.open('agent');
  assert.deepEqual(app.mode(), textMode);
  app.click('mic');
  assert.deepEqual(app.mode(), voiceMode);
  app.key('keydown');
  await flush();
  app.key('keyup');
  assert.match(app.sent[0], /^\/api\/sessions\/agent\/voice\?/);
  app.click('back');
  app.complete();
  await flush();
  app.open('other');
  assert.deepEqual(app.mode(), voiceMode);
  app.open('agent');
  assert.equal(app.get('voice-status').textContent, '已发送。');
  assert.deepEqual(app.mode(), voiceMode);
});

test('the last explicit choice survives reload; unavailable voice does not erase it', () => {
  const storage = new Map();
  const app = composer(storage);
  app.open('agent');
  app.click('mic');
  app.open('shell');
  assert.equal(app.get('mic').hidden, true);
  assert.deepEqual(app.mode(), textMode);
  app.open('agent');
  assert.deepEqual(app.mode(), voiceMode);
  app.run('state.transcriptionSupported = false; renderVoice()');
  assert.deepEqual(app.mode(), textMode);
  app.run('state.transcriptionSupported = true; renderVoice()');
  assert.deepEqual(app.mode(), voiceMode);

  const reopened = composer(storage);
  reopened.open('agent');
  assert.deepEqual(reopened.mode(), voiceMode);
  reopened.click('mic');
  const reopenedAgain = composer(storage);
  reopenedAgain.open('other');
  assert.deepEqual(reopenedAgain.mode(), textMode);
});

test('a recording whose reply was lost is sent again only when the Mac does not have it', async () => {
  const reply = (status, body) => Promise.resolve({ok: status === 200, status, json: async () => body});
  for (const [answers, expectedUploads] of [
    // Still being transcribed from the first upload, then delivered: nothing is uploaded again.
    [[{sent: false, working: true}, {sent: true, working: false}], 1],
    // Never reached the Mac: the same recording and id go up again.
    [[{sent: false, working: false}], 2],
  ]) {
    const calls = [], uploads = [];
    const app = composer(new Map(), (url, options) => {
      calls.push(url);
      if (url.includes('/voice?agent=')) {
        uploads.push(options.body);
        // fetch's network error is the page's own TypeError.
        return uploads.length === 1 ? Promise.reject(app.run("new TypeError('Load failed')")) : reply(200, {});
      }
      if (url.includes('/voice?id=')) return reply(200, answers.shift());
      return new Promise(() => {});
    });
    app.open('agent');
    app.click('mic');
    app.key('keydown');
    await flush();
    app.key('keyup');
    for (let i = 0; i < 20 && app.get('voice-status').textContent !== '已发送。'; i++) await flush();
    assert.equal(app.get('voice-status').textContent, '已发送。');
    const voiceCalls = calls.filter((url) => url.includes('/voice?'));
    const id = new URL(voiceCalls[0], 'http://x').searchParams.get('id');
    assert.ok(voiceCalls.slice(1).every((url) => new URL(url, 'http://x').searchParams.get('id') === id));
    assert.equal(uploads.length, expectedUploads);
    assert.ok(uploads.every((body) => body === uploads[0]));
    assert.equal(answers.length, 0);
  }
});
