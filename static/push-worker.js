'use strict';
// Do not cache any application pages or intercept requests. Persist only the last applied revision
// so a push already in flight cannot restore a badge after the user has read the reply.
const badgeCache = 'agent-chat-badge-v1';
const badgeRecord = new URL('push-badge-state', self.registration.scope).href;
let updates = Promise.resolve(), revision = -1;
function applyBadge(data) {
  const next = data?.revision, count = data?.count;
  if (!Number.isSafeInteger(next) || next < 0 || !Number.isSafeInteger(count) || count < 0) return Promise.resolve();
  updates = updates.catch(() => {}).then(async () => {
    const cache = await caches.open(badgeCache).catch(() => null);
    const stored = await cache?.match(badgeRecord).then((entry) => entry?.json()).catch(() => null);
    if (next < Math.max(revision, stored?.revision ?? -1)) return;
    if (count) await self.navigator.setAppBadge(count);
    else await self.navigator.clearAppBadge();
    revision = next;
    await cache?.put(badgeRecord, new Response(JSON.stringify({revision}))).catch(() => {});
  });
  return updates.catch(() => {});
}
self.addEventListener('message', (event) => {
  if (event.data?.type === 'agent-chat-badge') event.waitUntil(applyBadge(event.data));
});
self.addEventListener('push', (event) => {
  let badge;
  try { badge = event.data?.json(); } catch (_) {}
  // Safari requires a visible notification alongside Web Push. Keep it quiet and omit all chat text.
  event.waitUntil(Promise.all([
    self.registration.showNotification('Agent Chat', {
      body: '有新的 Agent 回复', tag: 'agent-chat-replies', silent: true, icon: '/apple-touch-icon.png',
    }),
    applyBadge(badge),
  ]));
});
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
    const app = windows.find((client) => client.url.startsWith(self.registration.scope));
    return app ? app.focus() : self.clients.openWindow(self.registration.scope);
  })());
});
