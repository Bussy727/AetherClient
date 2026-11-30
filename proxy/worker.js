/**
 * AetherClient · Riot API proxy (Cloudflare Workers)
 *
 * Why: the desktop app must not ship a Riot API key. The app calls this Worker instead; the Worker adds the
 * key from a server-side secret, caches responses at the edge and only forwards the routes the Tracker needs.
 *
 * Routes (GET only):  /<host>/<riot path>
 *   /euw1/lol/summoner/v4/summoners/by-puuid/{puuid}                       SUMMONER-V4   (platform host)
 *   /euw1/lol/league/v4/entries/by-summoner/{summonerId}                   LEAGUE-V4     (platform host)
 *   /euw1/lol/league/v4/entries/by-puuid/{puuid}                           LEAGUE-V4     (platform host)
 *   /europe/riot/account/v1/accounts/by-puuid/{puuid}                      ACCOUNT-V1    (regional host)
 *   /europe/riot/account/v1/accounts/by-riot-id/{gameName}/{tagLine}       ACCOUNT-V1    (regional host)
 *   /europe/lol/match/v5/matches/by-puuid/{puuid}/ids?start&count&queue…   MATCH-V5      (regional host)
 *   /europe/lol/match/v5/matches/{matchId}                                 MATCH-V5      (regional host)
 *   /health                                                                 (no Riot call)
 *
 * Deploy:  npx wrangler secret put RIOT_API_KEY   ·   npx wrangler deploy      (see proxy/README.md)
 *
 * Bindings / vars (all optional except the secret):
 *   RIOT_API_KEY   (secret)  Riot API key. Never logged, never returned.
 *   ALLOWED_ORIGIN (var)     Adds Access-Control-Allow-Origin for browser callers. Unset = no CORS header
 *                            (the desktop app is not a browser and does not need it).
 *   RATE_LIMITER   (binding) Workers Rate Limiting binding; when present, limits requests per client IP.
 */

const PLATFORMS = new Set([
  "br1", "eun1", "euw1", "jp1", "kr", "la1", "la2", "me1", "na1", "oc1", "ru", "sg2", "tr1", "tw2", "vn2",
]);
const REGIONS = new Set(["americas", "asia", "europe", "sea"]);

const ID = "[A-Za-z0-9_-]{20,100}";          // puuid / encrypted summoner id
const SEG = "[^/]{1,120}";                    // percent-encoded Riot ID part (validated again after decoding)

// Only these routes exist. `kind` = which host type may serve it, `ttl` = edge/browser cache seconds.
const ROUTES = [
  { api: "SUMMONER-V4", kind: "platform", re: new RegExp(`^/lol/summoner/v4/summoners/by-puuid/${ID}$`), ttl: 3600 },
  { api: "LEAGUE-V4", kind: "platform", re: new RegExp(`^/lol/league/v4/entries/by-summoner/${ID}$`), ttl: 120 },
  { api: "LEAGUE-V4", kind: "platform", re: new RegExp(`^/lol/league/v4/entries/by-puuid/${ID}$`), ttl: 120 },
  { api: "ACCOUNT-V1", kind: "region", re: new RegExp(`^/riot/account/v1/accounts/by-puuid/${ID}$`), ttl: 86400 },
  { api: "ACCOUNT-V1", kind: "region", re: new RegExp(`^/riot/account/v1/accounts/by-riot-id/${SEG}/${SEG}$`), ttl: 3600, riotId: true },
  { api: "MATCH-V5", kind: "region", re: new RegExp(`^/lol/match/v5/matches/by-puuid/${ID}/ids$`), ttl: 120, query: true },
  { api: "MATCH-V5", kind: "region", re: /^\/lol\/match\/v5\/matches\/[A-Z0-9]{2,8}_[0-9]{4,15}$/, ttl: 604800 },   // finished matches are immutable
];

// Query parameters accepted by match-v5 "ids" (value must match). Anything else -> 400.
const QUERY_RULES = {
  start: /^\d{1,4}$/,
  count: /^(?:[1-9]|[1-9]\d|100)$/,
  queue: /^\d{1,4}$/,
  type: /^(?:ranked|normal|tourney|tutorial)$/,
  startTime: /^\d{1,12}$/,
  endTime: /^\d{1,12}$/,
};

const NEGATIVE_TTL = 60;   // cache 404s briefly (unranked players, unknown Riot IDs)

function json(body, status, extra = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "x-content-type-options": "nosniff", ...extra },
  });
}

function withCors(res, env) {
  if (env.ALLOWED_ORIGIN) {
    const h = new Headers(res.headers);
    h.set("access-control-allow-origin", env.ALLOWED_ORIGIN);
    h.set("vary", "origin");
    return new Response(res.body, { status: res.status, headers: h });
  }
  return res;
}

function matchRoute(host, path) {
  const isPlatform = PLATFORMS.has(host);
  const isRegion = REGIONS.has(host);
  if (!isPlatform && !isRegion) return null;
  const kind = isPlatform ? "platform" : "region";
  return ROUTES.find((r) => r.kind === kind && r.re.test(path)) || null;
}

function validRiotId(path) {
  // .../by-riot-id/{gameName}/{tagLine}: gameName 3-16, tagLine 2-5 chars, no control characters
  try {
    const parts = path.split("/");
    const name = decodeURIComponent(parts[parts.length - 2]);
    const tag = decodeURIComponent(parts[parts.length - 1]);
    const ok = (s, lo, hi) => s.length >= lo && s.length <= hi && !/[\u0000-\u001f\u007f/\\?#]/.test(s);
    return ok(name, 3, 16) && ok(tag, 2, 5);
  } catch {
    return false;
  }
}

function cleanQuery(searchParams) {
  const out = new URLSearchParams();
  for (const key of [...new Set(searchParams.keys())].sort()) {
    const rule = QUERY_RULES[key];
    const values = searchParams.getAll(key);
    if (!rule || values.length !== 1 || !rule.test(values[0])) return null;
    out.set(key, values[0]);
  }
  return out;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return withCors(new Response(null, { status: 204, headers: { "access-control-allow-methods": "GET, HEAD, OPTIONS" } }), env);
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return withCors(json({ error: "method_not_allowed" }, 405, { allow: "GET, HEAD, OPTIONS" }), env);
    }

    if (url.pathname === "/health" || url.pathname === "/") {
      return withCors(json({ ok: true, service: "aetherclient-proxy", configured: Boolean(env.RIOT_API_KEY) }, 200,
        { "cache-control": "no-store" }), env);
    }

    // /<host>/<riot path>
    const m = url.pathname.match(/^\/([a-z0-9]{2,8})(\/.+)$/);
    const route = m ? matchRoute(m[1], m[2]) : null;
    if (!route || (route.riotId && !validRiotId(m[2]))) {
      return withCors(json({ error: "route_not_allowed" }, 403, { "cache-control": "no-store" }), env);
    }
    const host = m[1];
    const path = m[2];

    let query = new URLSearchParams();
    if (url.search) {
      if (!route.query) return withCors(json({ error: "query_not_allowed" }, 400, { "cache-control": "no-store" }), env);
      query = cleanQuery(url.searchParams);
      if (!query) return withCors(json({ error: "bad_query" }, 400, { "cache-control": "no-store" }), env);
    }
    const qs = query.toString();

    if (!env.RIOT_API_KEY) {
      return withCors(json({ error: "server_not_configured" }, 500, { "cache-control": "no-store" }), env);
    }

    // Edge cache first: a hit costs no Riot request and no rate-limit budget.
    const cache = caches.default;
    const cacheKey = new Request(`${url.origin}/${host}${path}${qs ? "?" + qs : ""}`, { method: "GET" });
    const hit = await cache.match(cacheKey);
    if (hit) {
      const h = new Headers(hit.headers);
      h.set("x-proxy-cache", "HIT");
      return withCors(new Response(request.method === "HEAD" ? null : hit.body, { status: hit.status, headers: h }), env);
    }

    if (env.RATE_LIMITER) {
      const ip = request.headers.get("cf-connecting-ip") || "anon";
      const { success } = await env.RATE_LIMITER.limit({ key: ip });
      if (!success) return withCors(json({ error: "rate_limited" }, 429, { "retry-after": "10", "cache-control": "no-store" }), env);
    }

    let upstream;
    try {
      upstream = await fetch(`https://${host}.api.riotgames.com${path}${qs ? "?" + qs : ""}`, {
        headers: { "X-Riot-Token": env.RIOT_API_KEY, accept: "application/json" },
        cf: { cacheTtl: 0 },
      });
    } catch {
      return withCors(json({ error: "upstream_unreachable" }, 502, { "cache-control": "no-store" }), env);
    }

    // The upstream key must never leak: forward only the status, a content-type and Retry-After.
    const headers = new Headers({ "content-type": "application/json; charset=utf-8", "x-content-type-options": "nosniff", "x-proxy-cache": "MISS" });
    if (upstream.status === 200) {
      headers.set("cache-control", `public, max-age=${route.ttl}, s-maxage=${route.ttl}`);
    } else if (upstream.status === 404) {
      headers.set("cache-control", `public, max-age=${NEGATIVE_TTL}, s-maxage=${NEGATIVE_TTL}`);
    } else {
      headers.set("cache-control", "no-store");
      const ra = upstream.headers.get("retry-after");
      if (ra) headers.set("retry-after", ra);
    }

    // Upstream 401/403 means the proxy's own key is bad: hide the detail from clients.
    if (upstream.status === 401 || upstream.status === 403) {
      return withCors(json({ error: "upstream_forbidden" }, 502, { "cache-control": "no-store" }), env);
    }

    const response = new Response(request.method === "HEAD" ? null : upstream.body, { status: upstream.status, headers });
    if (request.method === "GET" && (upstream.status === 200 || upstream.status === 404)) {
      ctx.waitUntil(cache.put(cacheKey, response.clone()));
    }
    return withCors(response, env);
  },
};
