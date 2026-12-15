/* Service worker — caches the app shell so the order page still opens when the
 * shop server / internet is down. API calls always go to the network. */
const CACHE = "xerox-shell-v2";
const SHELL = ["./", "./index.html", "./manifest.json", "./icon.svg", "./upi_qr.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(
    caches.open(CACHE)
      .then((c) => Promise.allSettled(SHELL.map((u) => c.add(u))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE)
                                        .map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET") return;
  if (url.pathname.includes("/api/") || url.hostname === "api.github.com") return;

  e.respondWith(
    caches.match(e.request, { ignoreSearch: true }).then((hit) => {
      const netUpdate = fetch(e.request)
        .then((resp) => {
          if (resp.ok && url.origin === location.origin) {
            caches.open(CACHE).then((c) => c.put(e.request, resp.clone()));
          }
          return resp;
        })
        .catch(() => hit);
      return hit || netUpdate;
    })
  );
});
