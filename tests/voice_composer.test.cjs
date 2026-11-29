// Run with node --test tests/voice_composer.test.cjs.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const code = readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');

function composer(storage = new Map()) {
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
    fetch: (url) => new Promise((resolve) => {
      if (url.includes('/voice?')) { sent.push(url); complete = () => resolve({ok: true, json: async () => ({})}); }
    }),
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
