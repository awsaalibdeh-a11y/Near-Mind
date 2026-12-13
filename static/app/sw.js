// NearMind app: offline shell + push notifications.
const SHELL = 'nm-shell-v2'
self.addEventListener('install', e => {
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(['/app/', '/app/manifest.json', '/app/icon-192.png'])))
  self.skipWaiting()
})
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()))
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url)
  if (e.request.method !== 'GET' || u.pathname.startsWith('/api/')) return
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request).then(r => r || caches.match('/app/'))))
})
self.addEventListener('push', e => {
  let d = {}
  try { d = e.data.json() } catch { d = { title: 'NearMind', body: e.data ? e.data.text() : '' } }
  e.waitUntil(self.registration.showNotification(d.title || 'NearMind', {
    body: d.body || '', icon: '/app/icon-192.png', badge: '/app/icon-192.png', tag: 'nearmind', renotify: true
  }))
})
self.addEventListener('notificationclick', e => {
  e.notification.close()
  e.waitUntil(self.clients.matchAll({ type: 'window' }).then(ws => {
    const w = ws.find(w => w.url.includes('/app'))
    return w ? w.focus() : self.clients.openWindow('/app/')
  }))
})
