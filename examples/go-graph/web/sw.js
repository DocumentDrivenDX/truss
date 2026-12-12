// Cache only the local application shell. Never cache a sync response.
self.addEventListener('install', e => e.waitUntil((async () => {
  const assets = await (await fetch('/assets', {cache:'reload'})).json()
  await (await caches.open(key)).addAll(assets.map(path => new Request(path,{cache:'reload'})))
  await self.skipWaiting()
})()))
self.addEventListener('activate', e => e.waitUntil((async () => {
  for (const name of await caches.keys()) {
    if (name.startsWith('fieldnotes-') && name !== key) await caches.delete(name)
  }
  await self.clients.claim()
})()))
self.addEventListener('fetch', e => {
  const path = new URL(e.request.url).pathname
  if (e.request.method !== 'GET' || path === '/sync' || path === '/assets' || path === '/sw.js') return
  e.respondWith((async () => {
    const cache = await caches.open(key)
    return await cache.match(e.request) || fetch(e.request)
  })())
})
