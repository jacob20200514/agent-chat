// Run with node --test tests/push_worker.test.cjs.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const code = fs.readFileSync(path.join(__dirname, '../static/push-worker.js'), 'utf8');

test('background push sets a numeric badge; read clears it and late pushes cannot restore it', async () => {
  const values = new Map(), counts = [], notices = [];
  function worker() {
    const handlers = {};
    const self = {
      addEventListener: (name, fn) => { handlers[name] = fn; },
      registration: {scope: 'https://agent.example/', showNotification: async (title, options) => notices.push({title, ...options})},
      navigator: {setAppBadge: async (count) => counts.push(count), clearAppBadge: async () => counts.push(0)},
    };
    const caches = {open: async () => ({
      match: async (key) => values.get(key)?.clone(), put: async (key, response) => values.set(key, response),
    })};
    vm.runInNewContext(code, {self, caches, URL, Response});
    return async (name, data) => {
      let result;
      handlers[name]({data: name === 'push' ? {json: () => data} : data, waitUntil: (future) => { result = future; }});
      await result;
    };
  }
  const dispatch = worker();
  await dispatch('push', {revision: 1, count: 1});
  await dispatch('push', {revision: 2, count: 2});
  await dispatch('message', {type: 'agent-chat-badge', revision: 3, count: 1});
  await dispatch('message', {type: 'agent-chat-badge', revision: 4, count: 0});
  await worker()('push', {revision: 2, count: 2});  // OS can restart the worker between events.
  assert.deepEqual(counts, [1, 2, 1, 0]);
  assert.equal(notices.length, 3);
  assert.ok(notices.every((notice) => notice.title === 'Agent Chat' && notice.body === '有新的 Agent 回复' && notice.silent));
});
