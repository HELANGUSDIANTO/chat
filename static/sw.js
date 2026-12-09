const CACHE_NAME = 'chat-pwa-v1';

// Saat pertama kali diinstal, simpan halaman utama
self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.add('/'))
  );
});

// Agar bisa dibuka saat offline atau jaringan lemah
self.addEventListener('fetch', (e) => {
  e.respondWith(
    caches.match(e.request).then((response) => response || fetch(e.request))
  );
});