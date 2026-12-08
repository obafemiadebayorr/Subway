// Subway HUD offline shell service worker (R33a).
const CACHE_VERSION = "subway-hud-shell-v4";
const SHELL_ASSETS = [
  "./",
  "./index.html",
  "./manifest.webmanifest",
  "./theme-boot.js",
  "./embed.js",
  "./push.js",
  "./nav.js",
  "./shipcard.js",
  "./profile.js",
  "./chatcore.js",
  "./composer.js",
  "./help.js",
  "./home.js",
  "./homepanel.js",
  "./motion.js",
  "./map.js",
  "./settings.js",
  "./clock.js",
  "./toast.js",
  "./clouds.js",
  "./glance.js",
  "./notifications.js",
  "./usage.js",
  "./devices.js",
  "./automations.js",
  "./workers.js",
  "./threads.js",
  "./tasks.js",
  "./lanes.js",
  "./landing.js",
  "./collab.js",
  "./terminal.js",
  "./mcp.js",
  "./screen.js",
  "./logo/S1s.svg",
  "./logo/S2s.svg",
  "./logo/S3s.svg",
  "./logo/S4s.svg"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_VERSION).then((cache) => cache.addAll(SHELL_ASSETS))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_VERSION).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // Never cache API responses or anything with an X-Subway-Token header.
  if (url.pathname.startsWith("/api/")) return;
  if (req.headers.has("X-Subway-Token")) return;

  // Static images (logos, provider/app icons, device frames): serve cached immediately if present,
  // refresh in background, and NEVER fall back to index.html (which renders a broken-image glyph).
  const isImage = req.destination === "image" || /\.(?:svg|png|jpe?g|webp|gif|ico)$/i.test(url.pathname);
  if (isImage && !url.pathname.startsWith("/wallpaper/custom.")) {
    event.respondWith(
      caches.match(req).then((cached) => {
        const net = fetch(req).then((resp) => {
          if (resp && resp.ok) {
            const copy = resp.clone();
            caches.open(CACHE_VERSION).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return resp;
        });
        return cached || net;
      })
    );
    return;
  }

  event.respondWith(
    fetch(req)
      .then((resp) => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(CACHE_VERSION).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return resp;
      })
      .catch(() => caches.match(req).then((cached) => cached || (req.mode === "navigate" ? caches.match("./index.html") : Response.error())))
  );
});
