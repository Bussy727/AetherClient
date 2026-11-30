# AetherClient · Riot API proxy (Cloudflare Workers)

The desktop app ships **without** any Riot API key. The Tracker talks to this Worker, which holds the key as a
server-side secret, caches responses at the Cloudflare edge and only forwards the routes the Tracker needs.

## Deploy

```bash
cd proxy
npx wrangler login
npx wrangler secret put RIOT_API_KEY     # paste your key; it is never written to this repo
npx wrangler deploy                      # prints https://aetherclient-proxy.<account>.workers.dev
```

Then in AetherClient: **Ajustes → Tracker (Riot API) → URL del proxy** → paste the URL → *Probar*.

## Allowed routes (everything else → `403 route_not_allowed`)

| API | Route (`/<host>/…`) | Edge cache |
|---|---|---|
| SUMMONER-V4 | `/{platform}/lol/summoner/v4/summoners/by-puuid/{puuid}` | 1 h |
| LEAGUE-V4 | `/{platform}/lol/league/v4/entries/by-summoner/{id}` · `by-puuid/{puuid}` | 2 min |
| ACCOUNT-V1 | `/{region}/riot/account/v1/accounts/by-puuid/{puuid}` | 24 h |
| ACCOUNT-V1 | `/{region}/riot/account/v1/accounts/by-riot-id/{name}/{tag}` | 1 h |
| MATCH-V5 | `/{region}/lol/match/v5/matches/by-puuid/{puuid}/ids?start&count&queue&type&startTime&endTime` | 2 min |
| MATCH-V5 | `/{region}/lol/match/v5/matches/{matchId}` | 7 days |
| — | `/health` | none |

`{platform}`: br1, eun1, euw1, jp1, kr, la1, la2, me1, na1, oc1, ru, sg2, tr1, tw2, vn2 · `{region}`: americas, asia, europe, sea.
Champion-Mastery is **not** forwarded: the Tracker simply hides masteries when it goes through the proxy.

## Behaviour

- GET/HEAD/OPTIONS only. Unknown query parameters → `400`. Upstream `401/403` is reported as `502 upstream_forbidden` (the key never leaks).
- Successful responses and `404`s are cached (`Cache-Control` + Cache API). `429` keeps Riot's `Retry-After`.
- Optional per-IP limiter via the `RATE_LIMITER` binding (see `wrangler.toml`); optional CORS via `ALLOWED_ORIGIN`.
- Development keys expire every 24 h; apply for a Production key at <https://developer.riotgames.com> before relying on it.
