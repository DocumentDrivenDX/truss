// Cache only the local application shell. Never cache a sync response.
const key = 'fieldnotes-v1'
self.addEventListener('install', e => e.waitUntil((async () => {
  const assets = await (await fetch('/assets')).json()
  await (await caches.open(key)).addAll(assets)
  await self.skipWaiting()
})()))
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()))
self.addEventListener('fetch', e => {
  const path = new URL(e.request.url).pathname
  if (path === '/sync' || path === '/revise') return
  e.respondWith(fetch(e.request).then(async response => {
    if (path === '/workspace' && response.ok) {
      await (await caches.open(key)).put(e.request,response.clone())
    }
    return response
  }).catch(() => caches.match(e.request)))
})
