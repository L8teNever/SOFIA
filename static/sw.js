// Cache version is injected at serve-time — changes on every new deployment
const CACHE = 'sofia-v__BUILD__';
const PRECACHE = [
  '/',
  '/static/css/base.css',
  '/static/css/components.css',
  '/static/js/theme.js',
  '/static/js/app.js',
  '/static/js/markdown.js',
  '/static/js/fileviewer.js',
  '/static/js/errorlog.js',
  '/static/js/api.js',
  '/static/js/notifications.js',
  '/static/manifest.json',
];

self.addEventListener('install', e => {
  self.skipWaiting();
  e.waitUntil(
    caches.open(CACHE).then(c => {
      // frisch vom Server, nicht aus dem Browser-Cache (sonst bleibt nach einem Update die alte Version)
      return c.addAll(PRECACHE.map(u => new Request(u, { cache: 'reload' }))).catch(err => {
        console.warn('SW precache error:', err);
      });
    })
  );
});

self.addEventListener('activate', e => {
  e.waitUntil(
    Promise.all([
      self.clients.claim(),
      caches.keys().then(keys => {
        const oldKeys = keys.filter(k => k !== CACHE);
        return Promise.all(oldKeys.map(k => caches.delete(k))).then(() => {
          if (oldKeys.length > 0) {
            return self.clients.matchAll({ type: 'window' }).then(clients => {
              clients.forEach(c => c.postMessage({ type: 'SW_UPDATED' }));
            });
          }
        });
      })
    ])
  );
});

// Allow the page to trigger skipWaiting
self.addEventListener('message', e => {
  if (e.data && e.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
});

self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET') return;
  const url = new URL(e.request.url);
  // Never cache: API calls, page templates, favicon, or the SW itself
  if (
    url.pathname.startsWith('/api/') ||
    url.pathname.startsWith('/pages/') ||
    url.pathname === '/favicon.ico' ||
    url.pathname === '/sw.js'
  ) return;

  e.respondWith(
    caches.match(e.request).then(cached => {
      // Network-first for every SPA navigation. Cache-first on paths like
      // /settings left HTML/`__GIT_COMMIT__` stale while /api/v1/version was
      // fresh, so Settings showed "update available" forever.
      const isNavigate = e.request.mode === 'navigate';
      if (isNavigate) {
        return fetch(e.request)
          .then(res => {
            if (res.ok) caches.open(CACHE).then(c => c.put(e.request, res.clone()));
            return res;
          })
          .catch(() => cached);
      }
      const fresh = fetch(e.request, { cache: 'no-cache' }).then(res => {
        if (res.ok) caches.open(CACHE).then(c => c.put(e.request, res.clone()));
        return res;
      });
      return cached || fresh;
    })
  );
});

self.addEventListener('push', e => {
  const data = e.data?.json() || {};
  e.waitUntil(self.registration.showNotification(data.title || 'Sofia', {
    body: data.body || '',
    icon: '/static/icons/icon-192.png',
    badge: '/static/icons/badge-96.png',
    vibrate: [100, 50, 100],
    // tag groups related notifications (e.g. several messages from the
    // same chat) so a new one replaces the last instead of piling up in
    // the tray — renotify makes the replacement still alert the user.
    ...(data.tag ? { tag: data.tag, renotify: true } : {}),
    data: { url: data.url || '/' },
  }));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = new URL(e.notification.data?.url || '/', self.location.origin).href;
  // Ist die App schon offen, dorthin wechseln statt ein zweites Fenster aufzumachen
  e.waitUntil((async () => {
    const list = await clients.matchAll({ type: 'window', includeUncontrolled: true });
    const win = list.find(c => new URL(c.url).origin === self.location.origin);
    if (win) {
      try {
        const focused = await win.focus();
        if ((focused || win).url !== url && 'navigate' in (focused || win)) await (focused || win).navigate(url);
        return;
      } catch (err) { /* dann eben neu öffnen */ }
    }
    return clients.openWindow(url);
  })());
});
