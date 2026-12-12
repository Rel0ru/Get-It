# Get It

iPhone Shortcut posts a shared link to a Python service on the user's own box
(Oracle Cloud ARM VM), which downloads it with yt-dlp / gallery-dl, converts to
iOS-safe MP4/JPEG and returns direct file links. `src/` is only a Cloudflare
Worker status page that pings the box.

## Checks

```bash
python3 server/test_server.py   # server unit tests, no network
bash -n server/install.sh
npm ci && npm run typecheck && npm test   # Worker
```

CI (`.github/workflows/deploy.yml`) runs all of these on every PR and push.

## Deploy

- **Worker:** GitHub Actions deploys with Wrangler on push to `main`
  (secrets `CF_KEY`, `CF_ID`). `BOX_URL` in `wrangler.toml` is the box's public
  hostname (`https://getit.tail21fb93.ts.net`, Tailscale Funnel).
- **Box service:** not deployed by CI. On the box:
  `cd ~/Get-It && git pull && sudo bash server/install.sh --with-login`.
  It installs `server/*.py` into `/opt/get-it` and restarts `get-it.service`.
  A weekly timer upgrades yt-dlp and gallery-dl only, not the repo code.

## Conventions

- `/api/resolve` sends `200` and headers immediately, then a space every
  `GETIT_KEEPALIVE` seconds, then the JSON. iOS Shortcuts abandons a silent
  connection with "The request timed out.", so never make that endpoint hold
  the response until the work is done. Errors are `ok: false` in the body.
- A job is cancelled (whole process group killed) when the client goes away,
  so abandoned requests do not hold one of the `GETIT_CONCURRENCY` slots.
- gallery-dl runs with `-o sleep-429=0`: a 429 fails at once and is reported
  as a rate limit, never as an expired login, and is not retried via yt-dlp.
- Failures never return a file, so an error page cannot land in Photos.
- Messages in `ResolveError` are shown on a phone: short, actionable.
