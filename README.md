# Get It

Share a link from any app on your iPhone. Get the video or the photos, at
full quality, in Photos.

---

## What changed, and why

The previous version scanned the **page** you were looking at and returned
every media reference in the DOM. That design is why it behaved the way it
did:

| Symptom | Cause |
| --- | --- |
| 20–70 files saved per run, most unwanted | The scanner returned up to **300** items — the whole preloaded feed, not the post you shared |
| Half of them blank white images | UI sprites, spacer PNGs, avatar rings and tracking pixels are media references too |
| Videos never saved | Instagram, Facebook and TikTok play video from `blob:` MediaSource URLs, which the scanner explicitly dropped because they cannot be fetched by URL |
| Images not full quality | It read `currentSrc` — the variant Safari picked for a phone screen — then guessed at CDN upgrade rules |
| Nothing happened when shared from an app | `Run JavaScript on Web Page` only accepts a *Safari web page*. The Instagram app hands over a plain URL, so the shortcut received nothing |

None of that is fixable by improving the scanner. It answers "what media is
on this page", and the question you are actually asking is "give me the
media of the post I just shared". So the scanner is gone.

**Now:** you share a link, a service on your own box resolves that one post
with [yt-dlp](https://github.com/yt-dlp/yt-dlp) and
[gallery-dl](https://github.com/mikf/gallery-dl), converts the result to
something Photos will actually play, and hands back a short list of files.

### The old README said a server could not do this

It said YouTube was "❌ 403 — 360p-with-sound or silent-1080p". That was a
true measurement of a *hand-written extractor*, and a false conclusion about
the problem. Measured again from an ordinary datacenter IP, with the tool
that is maintained against these sites daily:

```
$ yt-dlp -f "bv*+ba/b" --print "%(width)sx%(height)s" <a youtube url>
3840x2160
```

Downloaded end to end, merged, and re-checked: a 33 MB MP4, 1920×1080,
H.264 video with AAC audio. The ceiling was the extractor, not the server.

---

## How it fits together

```
iPhone share sheet  ──POST the link──▶  Cloudflare Tunnel  ──▶  your box
                                                                  │
                                            yt-dlp / gallery-dl ◀──┘
                                            ffmpeg → iOS-safe MP4/JPEG
                    ◀──list of direct links──
   Save to Photo Album
```

The downloader cannot run on a Cloudflare Worker — it needs Python and
ffmpeg. It runs on your own machine, reached over a Cloudflare Tunnel, so
no inbound ports are open. The Worker in `src/` is now only a status page
that tells you whether the box is answering.

---

## Setup

### 1. Install on the box

Any Ubuntu machine. Built for an Oracle Cloud ARM instance. One command:

```bash
gh repo clone reloru/Get-It ~/Get-It && sudo bash ~/Get-It/server/install.sh --with-login --tailscale
```

Installs yt-dlp, gallery-dl, ffmpeg and a systemd service, adds a weekly
timer that keeps the extractors current, puts the service on a public
HTTPS hostname, and prints the setup link with your token in it.

The repo is private, so `gh` has to be signed in first — `gh auth status`,
and `gh auth login` if it is not.

It pauses twice, both times printing a URL to open on your phone: once to
sign in to Tailscale, and — only the first time Funnel is used on your
tailnet — once to allow Funnel. If the second URL appears, open it and then
run `sudo tailscale funnel --bg 8788`. The script tells you if that is
needed rather than printing a hostname that serves nothing.

Everything else is unattended. Re-run any time to upgrade.

Drop `--with-login` to skip the headless Chromium used for Meta sign-in.

### 2. About that hostname

The service listens on `127.0.0.1` only, so it needs something in front.
**No domain required.**

**Tailscale Funnel** (`--tailscale`) is the default because it asks the least
of you: free, a hostname that survives restarts, and — the part that matters
on Oracle — **outbound only**, so you never edit an ingress rule in Oracle's
web console. Its cost is that traffic is relayed and therefore
bandwidth-limited. For a 20 MB reel that is irrelevant; for a 300 MB 4K
video you will notice.

**Cloudflare named tunnel**, if you have a domain on Cloudflare and want the
faster path:

```bash
sudo TUNNEL_TOKEN=<connector token> bash ~/Get-It/server/install.sh
```

Create it under **Zero Trust → Networks → Tunnels** and point the public
hostname at `http://localhost:8788`.

A cloudflared **quick tunnel** is deliberately not offered: it issues a new
random `trycloudflare.com` hostname on every restart, which a Shortcut with
a fixed URL cannot follow.

### 3. Build the Shortcut

Open `https://YOUR-HOSTNAME/?t=YOUR_TOKEN` on your phone — it lists the
actions with your hostname and token already filled in. Six actions:

1. **Receive** URLs from **Share Sheet** (set Accepted Types to URLs only)
2. **Get Contents of URL** → `https://YOUR-HOSTNAME/api/resolve`, POST,
   header `Authorization: Bearer YOUR_TOKEN`, body = **Shortcut Input**
3. **Get Dictionary Value** → `files`
4. **Repeat with Each**
5. · **Get Contents of URL** → the item's `url`
6. · **Save to Photo Album**

No JavaScript, and it works from every app, because it takes a link rather
than a rendered page.

### 4. Sign in to Instagram and Facebook

Meta shows a logged-out visitor almost nothing. Open `/login?t=TOKEN` and
sign in — a real browser on the box performs the login and keeps the session
cookies. Your password is never written to disk.

This is the awkward part of an iPhone-only setup and it is worth saying why:
Instagram's `sessionid` and Facebook's `xs` are **httpOnly**, so nothing
running inside a page can read them — not a bookmarklet, and not the
Shortcuts JavaScript action. There is no browser profile on a phone to copy
a `cookies.txt` out of either. Running the browser on the box is the way
around that. If Meta challenges the login, approve it in the app and sign in
again. `/cookies?t=TOKEN` accepts a pasted `cookies.txt` if you have one.

---

## Options

Append to the resolve URL:

| Parameter | Effect |
| --- | --- |
| `?max_height=2160` | allow 4K (default 1080) |
| `?prefer=image` | photos only |
| `?prefer=video` | video only |
| `?prefer=audio` | rip the audio as m4a |

## API

| Route | Does |
| --- | --- |
| `POST /api/resolve` | the link in, prepared files out |
| `GET /f/<id>/<name>` | one prepared file; unguessable id, expires in an hour |
| `GET /health` | liveness and which tools are installed, no token |
| `GET /?t=` | setup page with the Shortcut recipe |
| `GET /login?t=` | Instagram / Facebook sign-in |
| `GET /cookies?t=` | paste a `cookies.txt` |
| `GET /api/status` | tools, saved logins, settings |

`/api/resolve` accepts the URL as a JSON body, a form field, or the bare
request body — the last is what makes the Shortcut one action instead of
three. Failures return a readable `error` and `hint` and **never** a file,
so a login wall cannot end up in your camera roll as a `.mp4`.

It answers `200` straight away and sends a space every 10 seconds
(`GETIT_KEEPALIVE`) until the result is ready. A download plus a re-encode
often takes longer than the phone will wait on a silent connection, which
showed up as **"The request timed out."** in Shortcuts. Leading spaces are
valid JSON, so the Shortcut is unchanged. The cost: success and failure share
the `200` status. Read `ok`. The Shortcut does that anyway.

If the phone stops waiting, the box notices on its next keepalive write and
kills the download, so the retry does not queue behind it. When Instagram
answers `429 Too Many Requests`, which it starts doing after a run of
downloads, the box reports "Instagram is rate-limiting this server" at once.
It does not retry with gallery-dl's default 60-second backoff, and it does
not repeat the request with yt-dlp, which would only extend the limit.

---

## What it does, measured

Run end to end against the live service. "Resolves" is not the test;
producing a file that plays is.

| Case | Result |
| --- | --- |
| YouTube, format selection | 3840×2160 available; 1080p H.264 + AAC downloaded and merged |
| YouTube with `&list=…` | **1 file**, not the playlist |
| Plain HTML page with `<video>` | both videos, via the generic extractor, no site-specific code |
| Direct `.mp4` link | saved as-is |
| VP9 + Opus source | re-encoded to H.264 + AAC, reported as `re-encoded video and audio (vp9/opus) for iOS` |
| Bad link | `Nothing downloadable was found at that link` + hint, no file |
| Missing token | 401 |

### Not verified here

**Instagram, Facebook and TikTok were not tested.** The environment this was
built in routes all HTTPS through a TLS-inspecting proxy, and those
extractors depend on `curl_cffi` browser TLS impersonation, which that proxy
resets — `curl_cffi` could not reach `example.com`, let alone Instagram. That
is a property of the build sandbox, not evidence about those sites either
way. They are wired up and the installer installs the impersonation backend
they need; whether they work on your box is untested until you try it.

Honest expectations for the rest:

- **DRM** (Netflix, Spotify, Disney+) — not supported, not planned.
- **Live streams** — a finished file only; an in-progress stream is not.
- **Anything requiring a login you do not have** stays out of reach.

---

## Maintenance

Updating the service code. Merging to `main` only redeploys the status
Worker; the box runs its own copy in `/opt/get-it`:

```bash
cd ~/Get-It && git pull && sudo bash server/install.sh --with-login
```

(Tailscale is already set up, so `--tailscale` is not needed again.)

If the Shortcut still says "The request timed out.", the relay in front of
the box is holding the keepalive spaces back. Check that the box is answering
with `curl https://YOUR-HOSTNAME/health`.

The one thing that matters: platforms change their players, and yt-dlp
tracks those changes. `install.sh` adds a systemd timer that updates
yt-dlp and gallery-dl weekly and restarts the service. If a site stops
working, that update is almost always the fix:

```bash
sudo systemctl start get-it-update.service
journalctl -u get-it -f
```

## Layout

```
server/app.py          HTTP service, routes, the setup and login pages
server/fetcher.py      yt-dlp + gallery-dl orchestration, iOS-safe conversion
server/store.py        prepared-file handles with a TTL, and the cookie jar
server/metalogin.py    headless browser sign-in for Instagram / Facebook
server/install.sh      one-command install, systemd units, weekly updater
server/test_server.py  unit tests, no network
src/index.ts           the status Worker
test/                  Worker tests
```

Only use it on media you have the right to keep.
