// Minimal service worker so the PWA installs on Android.
// No offline caching for now — the server always has to be there for the app to be useful.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
