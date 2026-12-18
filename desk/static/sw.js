const CACHE = "desk-shell-v26";
const ASSETS = ["/", "/style.css", "/app.js", "/canvas.js", "/storage.js", "/school.js", "/plan.js", "/learning.js", "/self-study.js", "/homework-files.js", "/pdf-notes.js", "/pdf-preview.js", "/socket.js"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(
    keys.filter((key) => key.startsWith("desk-shell-") && key !== CACHE).map((key) => caches.delete(key)),
  )).then(() => self.clients.claim()));
});

async function networkFirst(request, cacheKey) {
  try {
    const response = await fetch(request);
    if (response.ok) {
      const cache = await caches.open(CACHE);
      await cache.put(cacheKey, response.clone());
    }
    return response;
  } catch {
    const cached = await caches.match(cacheKey);
    if (cached) return cached;
    throw new Error("Offline and not cached");
  }
}

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin) return;
  if (event.request.mode === "navigate" && (["/", "/teacher", "/students", "/student", "/student/register"].includes(url.pathname) || /^\/(?:board|join|student\/board)\/[a-f0-9-]{36}$/.test(url.pathname))) {
    event.respondWith(networkFirst(event.request, "/"));
  } else if (ASSETS.includes(url.pathname) && url.pathname !== "/") {
    event.respondWith(networkFirst(event.request, url.pathname));
  }
});

self.addEventListener("message", (event) => {
  const { type, url, body } = event.data || {};
  if (type !== "desk-leave" || typeof body !== "string"
      || !/^\/api\/boards\/[a-f0-9-]{36}\/leave$/.test(url)) return;
  event.waitUntil(fetch(url, { method: "POST", body }).catch(() => {}));
});
