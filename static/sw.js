// Service Worker untuk Web Push
self.addEventListener('install', (event) => {
    console.log('Service Worker installed');
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    console.log('Service Worker activated');
    event.waitUntil(clients.claim());
});

// Terima push notification
self.addEventListener('push', (event) => {
    console.log('Push received');
    let data = { title: 'Pesan Baru', body: 'Ada pesan masuk', icon: '/static/icon-192.png' };
    
    if (event.data) {
        try {
            data = event.data.json();
        } catch (e) {
            data.body = event.data.text();
        }
    }
    
    const options = {
        body: data.body,
        icon: data.icon || '/static/icon-192.png',
        badge: data.badge || '/static/icon-192.png',
        vibrate: [200, 100, 200],
        // Satu notifikasi per pengirim: pesan baru menggantikan yang lama (tidak menumpuk)
        tag: data.tag || 'chat',
        renotify: true,
        data: { url: data.url || '/' }
    };

    event.waitUntil(
        self.registration.showNotification(data.title, options)
            .then(() => {
                // Badge = jumlah pesan belum dibaca dari server (tidak turun walau notifikasi digeser)
                if (self.navigator && 'setAppBadge' in self.navigator) {
                    const jumlah = Number.isFinite(data.unread) ? data.unread : 1;
                    return jumlah > 0 ? self.navigator.setAppBadge(jumlah) : self.navigator.clearAppBadge();
                }
            })
            .catch((err) => console.log('Badge error:', err))
    );
});

// Klik notifikasi → buka aplikasi
self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    if (self.navigator && 'clearAppBadge' in self.navigator) {
        self.navigator.clearAppBadge().catch(() => {});
    }
    event.waitUntil(
        clients.matchAll({ type: 'window' }).then((clientList) => {
            for (const client of clientList) {
                if (new URL(client.url).pathname === '/' && 'focus' in client) {
                    return client.focus();
                }
            }
            if (clients.openWindow) {
                return clients.openWindow('/');
            }
        })
    );
});
