// The only stored response is the standalone phone status page.
const offlineCache = 'lights-offline-v3';
const offlineURL = '/phone-offline';

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const offline = await fetch(offlineURL, {cache:'no-store'});
    if (!offline.ok) throw new Error('Could not load the offline page');
    await (await caches.open(offlineCache)).put(offlineURL, offline);
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) {
      if (name.startsWith('lights-offline-') && name !== offlineCache) await caches.delete(name);
    }
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', event => {
  if (event.request.mode !== 'navigate' || new URL(event.request.url).origin !== self.location.origin) return;
  event.respondWith((async () => {
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 6000);
    try {
      const response = await fetch(event.request, {cache:'no-cache', signal:controller.signal});
      if (response.headers.get('X-Lights-Response') === '1') {
        // A stalled HTML body would leave a blank page with no retry code.
        await response.clone().arrayBuffer();
        return response;
      }
    } catch (_) {} finally { clearTimeout(timeout); }
    return (await (await caches.open(offlineCache)).match(offlineURL)) || Response.error();
  })());
});
