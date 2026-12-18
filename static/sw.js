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
        data: { url: data.url || '/' }
    };
    
    event.waitUntil(
        self.registration.showNotification(data.title, options)
            .then(() => self.registration.getNotifications())
            .then((list) => {
                // Badge = jumlah notifikasi yang belum dibuka
                if (self.navigator && 'setAppBadge' in self.navigator) {
                    return self.navigator.setAppBadge(list.length);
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
