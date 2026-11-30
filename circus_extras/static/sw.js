// Makes the dashboard installable and lets the shell open without a network.
// Only the static shell is cached; build data, logs and streams always go to
// the network, so what the page shows is never stale.
const CACHE = "circus-extras-shell-v1";
const SHELL = ["/", "/app.js", "/style.css", "/favicon.svg", "/icon-192.png", "/manifest.webmanifest"];

self.addEventListener("install", event => {
  event.waitUntil(
    caches.open(CACHE)
      .then(cache => Promise.all(SHELL.map(path => cache.add(new Request(path, {credentials: "include"})).catch(() => null))))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(key => key !== CACHE).map(key => caches.delete(key))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin) return;
  const shell = request.mode === "navigate" || SHELL.includes(url.pathname) || /^\/(icon-[\w-]+|apple-touch-icon)\.png$/.test(url.pathname);
  if (!shell) return;  // data, logs and event streams: straight to the network
  // Network first, so a deploy shows up at once; fall back to the cached shell offline.
  event.respondWith(
    fetch(request)
      .then(response => {
        // Only keep real pages, never a sign-in redirect or an error.
        if (response.ok && response.type === "basic") {
          const copy = response.clone();
          caches.open(CACHE).then(cache => cache.put(request.mode === "navigate" ? "/" : request, copy));
        }
        return response;
      })
      .catch(() => caches.match(request.mode === "navigate" ? "/" : request).then(hit => hit || Response.error())),
  );
});
