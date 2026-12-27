// Cloudflare Worker «tgkanban-board»: публичный HTTPS-вход на веб-борд.
//
// Публикуется в аккаунте Cloudflare vldkr (id 196ab49baa53dde3b54fa93b78a23741)
// на поддомене workers.dev: tgkanban-board.tgkanban.workers.dev.
// Проксирует всё в Tailscale Funnel боевого MSI (serve 443 -> 127.0.0.1:8787).
//
// Деплой (нужен API-токен с Account/Workers Scripts/Edit, см. заметку Joplin):
//   PUT /accounts/<acct>/workers/scripts/tgkanban-board  (multipart: metadata + index.js)
//   + включить маршрут workers.dev для скрипта — только в дашборде
//     (Workers & Pages -> tgkanban-board -> Domains -> switch «Production Worker URL»),
//     API-токен его не включает (10405).
//
// Почему так: у пользователей бота нет Tailscale, а мобильные сети плохо ходят
// к ts.net-эджам; edge Cloudflare проходим почти везде. Именованный туннель
// Cloudflare (grinders, 891905ab-…) оставлен запасным: удалённый ingress для него
// нельзя настроить ни API-токеном (10405), ни cloudflared 2026.12 (команда
// update configuration удалена), а Zero Trust Free требует карту в аккаунте.

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/__health") {
      return new Response("ok", { status: 200 });
    }
    url.protocol = "https:";
    url.hostname = "msi.tail8f857b.ts.net";
    url.port = "";
    const headers = new Headers(request.headers);
    headers.set("host", "msi.tail8f857b.ts.net");
    headers.set("x-forwarded-host", new URL(request.url).host);
    try {
      return await fetch(url.toString(), {
        method: request.method,
        headers,
        body:
          request.method === "GET" || request.method === "HEAD"
            ? null
            : request.body,
        redirect: "manual",
      });
    } catch (e) {
      return new Response("worker fetch failed: " + e, { status: 502 });
    }
  },
};
