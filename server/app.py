"""
Get It — the service that turns a shared link into files on your phone.

Runs on your own box. The iPhone Shortcut posts a URL here, this downloads
the media of that one post at full quality, converts anything iOS would
refuse to play, and hands back a short list of direct links for the
Shortcut to save.

Routes
  GET  /health                 liveness plus which tools are installed
  GET  /?t=TOKEN               setup page, with the Shortcut recipe
  GET  /cookies?t=TOKEN        paste a cookies.txt
  GET  /login?t=TOKEN          sign in to Instagram/Facebook on the box
  POST /api/resolve            {"url": "..."} -> prepared files
  GET  /f/<id>/<name>          stream one prepared file
  POST /api/cookies            store cookies for a site
  POST /api/login              drive the browser login
  GET  /api/status             what is installed and signed in
"""

from __future__ import annotations

import html
import hmac
import json
import mimetypes
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fetcher import Cancelled, ResolveError, resolve  # noqa: E402
from store import CookieJar, PreparedStore, load_or_create_token, read_json_body  # noqa: E402

DATA_DIR = os.environ.get("GETIT_DATA", "/var/lib/get-it")
PORT = int(os.environ.get("GETIT_PORT", "8788"))
BIND = os.environ.get("GETIT_BIND", "127.0.0.1")
MAX_HEIGHT = int(os.environ.get("GETIT_MAX_HEIGHT", "1080"))
MAX_ITEMS = int(os.environ.get("GETIT_MAX_ITEMS", "40"))
FILE_TTL = int(os.environ.get("GETIT_FILE_TTL", "3600"))
JOB_TIMEOUT = int(os.environ.get("GETIT_TIMEOUT", "900"))
# Two at a time keeps a shared box responsive; a third request waits rather
# than turning every download slow.
CONCURRENCY = int(os.environ.get("GETIT_CONCURRENCY", "2"))
# Seconds between the spaces /api/resolve sends while a download runs, so
# the phone and the relay in front of the box never see an idle connection.
KEEPALIVE = float(os.environ.get("GETIT_KEEPALIVE", "10"))

os.makedirs(DATA_DIR, exist_ok=True)
TOKEN = os.environ.get("GETIT_TOKEN") or load_or_create_token(os.path.join(DATA_DIR, "token"))
STORE = PreparedStore(os.path.join(DATA_DIR, "work"), ttl_seconds=FILE_TTL)
COOKIES = CookieJar(os.path.join(DATA_DIR, "cookies"))
SLOTS = threading.Semaphore(CONCURRENCY)

# In-flight browser sign-ins, keyed by job id. Meta's device approval can
# sit for minutes waiting for a tap, far longer than a phone browser will
# hold a request open, so the sign-in runs detached and the page polls.
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
# How long a paused sign-in waits for a code before giving up.
CODE_WAIT_SECONDS = int(os.environ.get("GETIT_CODE_WAIT", "420"))

EXTRA_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".mov": "video/quicktime",
    ".m4a": "audio/mp4",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".webp": "image/webp",
}


def tool_version(*cmd: str) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or proc.stderr or "").strip().splitlines()[0][:60] if proc.returncode == 0 else ""


def installed() -> dict:
    return {
        "yt_dlp": tool_version("yt-dlp", "--version"),
        "gallery_dl": tool_version("gallery-dl", "--version"),
        "ffmpeg": tool_version("ffmpeg", "-version"),
        "impersonation": bool(_curl_cffi()),
        # A description rather than a bare bool, so /health says *which*
        # chromium it would use. Called once: the result is cached, but the
        # double call this replaced was still two probes per request.
        "browser_login": _browser_status()[1],
    }


def _curl_cffi() -> bool:
    try:
        import curl_cffi  # noqa: F401
    except ImportError:
        return False
    return True


def _browser_status() -> tuple[bool, str]:
    """Whether a sign-in could actually launch a browser right now.

    Checking that `playwright` imports is not the same question: the browser
    binary is a separate download, and under sudo it lands in the invoking
    user's cache, which the service user cannot read.
    """
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import metalogin
    except ImportError as err:
        return False, f"unavailable ({err})"
    return metalogin.browser_available()


def _playwright_ready() -> bool:
    return _browser_status()[0]


PAGE_CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#111;--mut:#666;--line:#d8d8dd;--acc:#0a6cff;--card:#f6f6f8}
@media(prefers-color-scheme:dark){:root{--bg:#0d0d10;--fg:#f2f2f4;--mut:#9a9aa4;--line:#2a2a31;--card:#17171c}}
*{box-sizing:border-box}
body{margin:0;padding:20px 16px 64px;background:var(--bg);color:var(--fg);
 font:16px/1.55 -apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;
 max-width:44rem;margin-inline:auto;-webkit-text-size-adjust:100%}
h1{font-size:1.5rem;margin:0 0 4px} h2{font-size:1.05rem;margin:28px 0 8px}
p{margin:8px 0} .mut{color:var(--mut);font-size:.9rem}
code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
code{background:var(--card);padding:2px 6px;border-radius:5px;font-size:.86em;word-break:break-all}
pre{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;overflow-x:auto;font-size:.82rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin:12px 0}
ol{padding-left:1.25rem} li{margin:7px 0}
input,textarea,select{width:100%;padding:11px;border:1px solid var(--line);border-radius:9px;
 background:var(--bg);color:var(--fg);font-size:16px;font-family:inherit}
textarea{min-height:150px;font-family:ui-monospace,Menlo,monospace;font-size:12px}
label{display:block;margin:12px 0 4px;font-weight:590;font-size:.9rem}
button{margin-top:14px;padding:12px 18px;border:0;border-radius:9px;background:var(--acc);
 color:#fff;font-size:16px;font-weight:590;width:100%}
a{color:var(--acc)} .ok{color:#12855b;font-weight:590} .bad{color:#c02626;font-weight:590}
table{border-collapse:collapse;width:100%;font-size:.88rem}
td,th{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
"""


def page(title: str, body: str) -> bytes:
    return (
        "<!doctype html><html><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{PAGE_CSS}</style></head>"
        f"<body>{body}</body></html>"
    ).encode("utf-8")


def _outcome_line(url: str, outcome: dict, seconds: float) -> str:
    """One journal line per resolve: what was asked, what came of it."""
    if outcome.get("ok"):
        kinds = ",".join(outcome.get("kinds") or [])
        return f"resolve ok {seconds:.0f}s via {outcome.get('via')} {outcome.get('count')} {kinds} <- {url}"
    detail = " ".join(str(outcome.get("detail") or "").split())[:400]
    return f"resolve FAILED {seconds:.0f}s: {outcome.get('error')} <- {url}" + (f" | {detail}" if detail else "")


class Handler(BaseHTTPRequestHandler):
    server_version = "GetIt/4.0"
    protocol_version = "HTTP/1.1"

    # ---------------- plumbing ----------------

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _query(self) -> dict:
        return parse_qs(urlparse(self.path).query)

    def _authorised(self) -> bool:
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            if hmac.compare_digest(header[7:].strip(), TOKEN):
                return True
        # Pages opened in Safari cannot set a header, so a token in the
        # query string is accepted for GET pages as well.
        supplied = (self._query().get("t") or self._query().get("access_token") or [""])[0]
        return bool(supplied) and hmac.compare_digest(supplied, TOKEN)

    def _base_url(self) -> str:
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or f"{BIND}:{PORT}"
        proto = self.headers.get("X-Forwarded-Proto") or ("https" if "." in host and ":" not in host else "http")
        return f"{proto}://{host}"

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, payload: dict) -> None:
        self._send(code, json.dumps(payload, indent=1).encode("utf-8"), "application/json; charset=utf-8")

    def _html(self, code: int, body: bytes) -> None:
        self._send(code, body, "text/html; charset=utf-8")

    def _deny(self) -> None:
        self._json(401, {"ok": False, "error": "Wrong or missing access token."})

    def _body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return b""
        return self.rfile.read(length) if length > 0 else b""

    # ---------------- routing ----------------

    def do_GET(self) -> None:  # noqa: N802
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": "Server error."})

    do_HEAD = do_GET

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": "Server error."})

    def _get(self) -> None:
        path = urlparse(self.path).path

        if path == "/health":
            self._json(200, {"ok": True, "service": "get-it", "version": 4, "keepalive": KEEPALIVE, "tools": installed()})
            return

        if path.startswith("/f/"):
            self._serve_file(path)
            return

        if not self._authorised():
            if path in ("/", "/cookies", "/login"):
                self._html(401, page("Get It", "<h1>Get It</h1><p class=bad>Add your token to the address: "
                                               "<code>?t=YOUR_TOKEN</code></p>"))
            else:
                self._deny()
            return

        if path == "/":
            self._html(200, self._setup_page())
        elif path == "/cookies":
            self._html(200, self._cookies_page())
        elif path == "/login":
            self._html(200, self._login_page())
        elif path == "/api/login/status":
            self._login_status()
        elif path == "/api/status":
            self._json(200, {"ok": True, "tools": installed(), "logins": COOKIES.status(),
                             "settings": {"max_height": MAX_HEIGHT, "max_items": MAX_ITEMS,
                                          "file_ttl": FILE_TTL, "concurrency": CONCURRENCY}})
        else:
            self._json(404, {"ok": False, "error": f"No route for {path}"})

    def _post(self) -> None:
        path = urlparse(self.path).path
        if not self._authorised():
            self._deny()
            return

        if path == "/api/resolve":
            self._resolve()
        elif path == "/api/cookies":
            self._save_cookies()
        elif path == "/api/login":
            self._browser_login()
        elif path == "/api/login/code":
            self._supply_code()
        else:
            self._json(404, {"ok": False, "error": f"No route for {path}"})

    # ---------------- the main endpoint ----------------

    def _target_url(self, raw: bytes) -> str:
        """Accept JSON, a form post, or the bare URL as the request body."""
        data = read_json_body(raw)
        if data.get("url"):
            return str(data["url"]).strip()

        text = raw.decode("utf-8", errors="replace").strip()
        if text.startswith("url=") or "&url=" in text:
            values = parse_qs(text).get("url")
            if values:
                return values[0].strip()
        if text.startswith(("http://", "https://")):
            return text.splitlines()[0].strip()

        from_query = (self._query().get("url") or [""])[0]
        return unquote(from_query).strip()

    def _resolve(self) -> None:
        raw = self._body()
        url = self._target_url(raw)
        query = self._query()
        prefer = (query.get("prefer") or ["auto"])[0].lower()
        if prefer not in ("auto", "video", "image", "audio"):
            prefer = "auto"
        try:
            max_height = int((query.get("max_height") or [str(MAX_HEIGHT)])[0])
        except ValueError:
            max_height = MAX_HEIGHT
        max_height = max(144, min(max_height, 4320))

        if not url:
            self._json(400, {"ok": False, "error": "No URL in the request.",
                             "hint": "POST the link as the body, or as {\"url\": \"...\"}."})
            return

        # Send the status line now and the JSON when it is ready, with a
        # space every few seconds in between. A download plus an iOS
        # re-encode routinely takes longer than the phone will wait on a
        # silent connection: Shortcuts gives up with "The request timed
        # out." while the box is still working. Leading whitespace is valid
        # JSON, so the Shortcut parses the result exactly as before. The
        # cost is that failures can no longer be told apart by status code;
        # they say so in "ok" and "error", which is what the Shortcut reads.
        base = self._base_url()
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()

        outcome: dict = {}
        cancel = threading.Event()

        def run() -> None:
            started = time.monotonic()
            try:
                outcome.update(self._resolve_job(url, prefer, max_height, base, cancel))
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                outcome.update({"ok": False, "error": "Server error. Check the service log."})
            # The access line says 200 for every request now that the status
            # goes out before the work, so the outcome is logged here.
            sys.stderr.write(_outcome_line(url, outcome, time.monotonic() - started) + "\n")

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        while True:
            worker.join(KEEPALIVE)
            if not worker.is_alive():
                break
            try:
                self.wfile.write(b" ")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                # The phone gave up. Stop the download so its slot is free
                # for the retry, instead of making the retry queue behind it.
                cancel.set()
                return

        self.wfile.write(json.dumps(outcome, indent=1).encode("utf-8"))
        self.wfile.flush()

    def _resolve_job(self, url: str, prefer: str, max_height: int, base: str,
                     cancel: threading.Event | None = None) -> dict:
        """Wait for a slot, download, convert. Returns the response body."""
        cancel = cancel or threading.Event()
        workdir = STORE.workdir()
        deadline = time.monotonic() + 600
        acquired = False
        while not cancel.is_set() and time.monotonic() < deadline:
            if SLOTS.acquire(timeout=1):
                acquired = True
                break
        if not acquired:
            shutil.rmtree(workdir, ignore_errors=True)
            return {"ok": False, "error": "The server is busy with other downloads.",
                    "hint": "Try again in a moment."}

        try:
            result = resolve(
                url,
                workdir,
                prefer=prefer,
                max_height=max_height,
                max_items=MAX_ITEMS,
                cookies_for=COOKIES.lookup,
                timeout=JOB_TIMEOUT,
                cancel=cancel,
            )
        except Cancelled:
            shutil.rmtree(workdir, ignore_errors=True)
            sys.stderr.write(f"resolve cancelled, client went away: {url}\n")
            return {"ok": False, "error": "Cancelled: the phone stopped waiting."}
        except ResolveError as err:
            shutil.rmtree(workdir, ignore_errors=True)
            return {"ok": False, "error": err.message, "hint": err.hint, "detail": err.detail}
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            shutil.rmtree(workdir, ignore_errors=True)
            return {"ok": False, "error": "The downloader crashed. Check the service log."}
        finally:
            SLOTS.release()

        files = []
        for item in result.files:
            token = STORE.add(item.path, item.filename, item.kind)
            files.append({
                "url": f"{base}/f/{token}/{item.filename}",
                "kind": item.kind,
                "filename": item.filename,
                "bytes": item.bytes,
                "width": item.width,
                "height": item.height,
                "duration": round(item.duration, 2),
                "converted": item.converted,
            })

        notes = list(result.notes)
        notes += [f"{f['filename']}: {f['converted']}" for f in files if f["converted"]]

        return {
            "ok": True,
            "title": result.title,
            "via": result.source,
            "count": len(files),
            "kinds": sorted({f["kind"] for f in files}),
            "files": files,
            # Convenience for a one-file Shortcut that does not want a loop.
            "best": files[0]["url"] if files else "",
            "notes": notes,
        }

    def _serve_file(self, path: str) -> None:
        parts = path.split("/", 3)
        if len(parts) < 3:
            self._json(404, {"ok": False, "error": "Not found."})
            return
        item = STORE.get(parts[2])
        if not item:
            self._json(404, {"ok": False, "error": "That file has expired. Run the Shortcut again."})
            return

        ext = os.path.splitext(item.path)[1].lower()
        ctype = EXTRA_TYPES.get(ext) or mimetypes.guess_type(item.path)[0] or "application/octet-stream"
        size = os.path.getsize(item.path)

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'inline; filename="{item.filename}"')
        self.send_header("Accept-Ranges", "none")
        self.send_header("Cache-Control", "private, max-age=600")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(item.path, "rb") as handle:
            shutil.copyfileobj(handle, self.wfile, 256 * 1024)

    # ---------------- logins ----------------

    def _save_cookies(self) -> None:
        data = read_json_body(self._body())
        site = str(data.get("site") or "generic").strip().lower()
        text = str(data.get("cookies") or "")
        if not text.strip():
            self._json(400, {"ok": False, "error": "Nothing pasted."})
            return
        try:
            count = COOKIES.save_text(site, text)
        except ValueError as err:
            self._json(400, {"ok": False, "error": str(err)})
            return
        self._json(200, {"ok": True, "site": site, "cookies": count})

    def _browser_login(self) -> None:
        data = read_json_body(self._body())
        site = str(data.get("site") or "instagram.com").strip().lower()
        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")
        code = str(data.get("code") or "").strip()

        if not username or not password:
            self._json(400, {"ok": False, "error": "Username and password are both required."})
            return
        if not _playwright_ready():
            self._json(503, {
                "ok": False,
                "error": "Browser login is not installed on this box.",
                "hint": "Run: sudo /opt/get-it/venv/bin/pip install playwright && "
                        "sudo /opt/get-it/venv/bin/playwright install --with-deps chromium",
            })
            return

        # Run it in the background and hand back a job id. Meta's device
        # approval can sit for minutes waiting for a tap on a phone, and a
        # request held open that long dies in the browser long before the
        # sign-in finishes.
        job_id = secrets.token_urlsafe(12)
        with JOBS_LOCK:
            JOBS[job_id] = {"state": "running", "message": "Starting...", "site": site}

        threading.Thread(
            target=self._run_login_job,
            args=(job_id, site, username, password, code or None),
            daemon=True,
            name=f"login-{job_id}",
        ).start()

        self._json(202, {"ok": True, "job": job_id, "state": "running"})

    @staticmethod
    def _run_login_job(job_id: str, site: str, username: str, password: str, code: str | None) -> None:
        import metalogin  # imported lazily; only needed on this path

        def say(text: str) -> None:
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["message"] = text

        def finish(**fields) -> None:
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id].update(fields)

        def ask_for_code(prompt: str) -> str | None:
            """Pause the job until a code is posted, keeping the browser alive.

            A texted code is bound to the login attempt that requested it, so
            collecting it in a separate later attempt cannot work.
            """
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id].update(state="need_code", message=prompt, code=None)
            deadline = time.time() + CODE_WAIT_SECONDS
            while time.time() < deadline:
                time.sleep(1.5)
                with JOBS_LOCK:
                    supplied = (JOBS.get(job_id) or {}).get("code")
                if supplied:
                    with JOBS_LOCK:
                        if job_id in JOBS:
                            JOBS[job_id].update(state="running", message="Submitting the code...")
                    return str(supplied)
            return None

        try:
            cookies = metalogin.sign_in(site, username, password, code,
                                        on_status=say, ask_for_code=ask_for_code)
        except metalogin.ChallengeRequired as err:
            finish(state="challenge", message=str(err))
            return
        except metalogin.LoginFailed as err:
            finish(state="failed", message=str(err))
            return
        except Exception as err:  # noqa: BLE001
            traceback.print_exc()
            finish(state="failed", message=f"The sign-in crashed: {err}")
            return

        try:
            count = COOKIES.save_browser_cookies(site, cookies)
        except ValueError as err:
            finish(state="failed", message=str(err))
            return
        finish(state="done", message=f"Signed in. Saved {count} cookies for {site}.", cookies=count)

    def _supply_code(self) -> None:
        data = read_json_body(self._body())
        job_id = str(data.get("job") or "")
        supplied = str(data.get("code") or "").strip()
        if not supplied:
            self._json(400, {"ok": False, "error": "No code given."})
            return
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                self._json(404, {"ok": False, "error": "That sign-in is no longer running."})
                return
            job["code"] = supplied
        self._json(200, {"ok": True})

    def _login_status(self) -> None:
        job_id = (self._query().get("job") or [""])[0]
        with JOBS_LOCK:
            job = dict(JOBS.get(job_id) or {})
        if not job:
            self._json(404, {"ok": False, "error": "No such sign-in job. Start again."})
            return
        # Keep finished jobs briefly so a slow poll still sees the outcome.
        job.pop("code", None)
        if job.get("state") in ("done", "failed", "challenge"):
            with JOBS_LOCK:
                JOBS.pop(job_id, None)
        self._json(200, {"ok": True, **job})

    # ---------------- pages ----------------

    def _setup_page(self) -> bytes:
        base = self._base_url()
        tools = installed()
        rows = "".join(
            f"<tr><td>{html.escape(k.replace('_', ' '))}</td>"
            f"<td>{'<span class=ok>' + html.escape(str(v)) + '</span>' if v else '<span class=bad>missing</span>'}</td></tr>"
            for k, v in tools.items()
        )
        logins = COOKIES.status()
        login_html = (
            "".join(f"<li><b>{html.escape(l['site'])}</b> — {l['cookies']} cookies</li>" for l in logins)
            if logins
            else "<li class=mut>None saved yet.</li>"
        )

        return page("Get It — setup", f"""
<h1>Get It</h1>
<p class=mut>Share a link from any app. Get the video or photos, full quality, in Photos.</p>

<h2>The Shortcut</h2>
<p>Shortcuts app &rarr; <b>+</b> &rarr; name it <b>Get It</b>. Turn on
<i>Show in Share Sheet</i>, and set <i>Accepted Types</i> to <b>URLs</b> only.
Then add these actions in order:</p>
<div class=card>
<ol>
<li><b>Receive</b> URLs from <b>Share Sheet</b></li>
<li><b>Get Contents of URL</b>
  <ul>
    <li>URL: <code>{html.escape(base)}/api/resolve</code></li>
    <li>Method: <b>POST</b></li>
    <li>Headers: <code>Authorization</code> = <code>Bearer {html.escape(TOKEN)}</code></li>
    <li>Request Body: <b>File</b> &rarr; pick the <b>Shortcut Input</b> variable</li>
  </ul>
</li>
<li><b>Get Dictionary Value</b> — Get <b>Value</b> for <code>files</code></li>
<li><b>Repeat with Each</b> item in that value
  <ul>
    <li><b>Get Dictionary Value</b> — Value for <code>url</code> in <b>Repeat Item</b></li>
    <li><b>Get Contents of URL</b> — that value, method GET, no headers</li>
    <li><b>Save to Photo Album</b></li>
  </ul>
</li>
</ol>
</div>
<p class=mut>Six actions, no JavaScript, and it works from every app — not just Safari —
because it takes a link rather than a rendered page.</p>

<h2>One file only</h2>
<p>If you would rather not loop, read <code>best</code> instead of <code>files</code>
in step 3 and go straight to <b>Get Contents of URL</b> &rarr; <b>Save to Photo Album</b>.
<code>best</code> is the largest item of the post.</p>

<h2>Options</h2>
<p>Append to the resolve URL:</p>
<ul>
<li><code>?max_height=2160</code> — allow 4K (default is {MAX_HEIGHT}p)</li>
<li><code>?prefer=image</code> — photos only</li>
<li><code>?prefer=audio</code> — rip the audio as m4a</li>
</ul>

<h2>Signed in as</h2>
<ul>{login_html}</ul>
<p><a href="/login?t={html.escape(TOKEN)}">Sign in to Instagram or Facebook &rarr;</a><br>
<a href="/cookies?t={html.escape(TOKEN)}">Paste a cookies.txt instead &rarr;</a></p>

<h2>This box</h2>
<table>{rows}</table>
<p class=mut>Prepared files are deleted after {FILE_TTL // 60} minutes.</p>
""")

    def _cookies_page(self) -> bytes:
        return page("Get It — cookies", f"""
<h1>Paste cookies</h1>
<p>For sites where the browser sign-in does not work. Netscape
<code>cookies.txt</code> format — the same file yt-dlp reads.</p>
<label for=site>Site</label>
<select id=site>
  <option value=instagram.com>instagram.com</option>
  <option value=facebook.com>facebook.com</option>
  <option value=youtube.com>youtube.com</option>
  <option value=reddit.com>reddit.com</option>
  <option value=generic>everything else</option>
</select>
<label for=box>cookies.txt</label>
<textarea id=box placeholder="# Netscape HTTP Cookie File&#10;.instagram.com	TRUE	/	TRUE	1799999999	sessionid	..."></textarea>
<button onclick=save()>Save</button>
<p id=msg class=mut></p>
<script>
async function save(){{
  const msg=document.getElementById('msg'); msg.textContent='Saving...';
  const r=await fetch('/api/cookies',{{method:'POST',
    headers:{{'Authorization':'Bearer {TOKEN}','Content-Type':'application/json'}},
    body:JSON.stringify({{site:document.getElementById('site').value,
                        cookies:document.getElementById('box').value}})}});
  const d=await r.json();
  msg.textContent = d.ok ? ('Saved '+d.cookies+' cookies for '+d.site+'.') : ('Failed: '+(d.error||''));
  msg.className = d.ok ? 'ok' : 'bad';
  if(d.ok) document.getElementById('box').value='';
}}
</script>
<p class=mut><a href="/?t={TOKEN}">&larr; Back</a></p>
""")

    def _login_page(self) -> bytes:
        ready = _playwright_ready()
        warn = "" if ready else (
            "<p class=bad>Browser login is not installed. Run the installer with "
            "<code>--with-login</code>, or paste cookies instead.</p>"
        )
        return page("Get It — sign in", f"""
<h1>Sign in</h1>
<p>Instagram and Facebook only show a logged-out visitor public posts. This
signs in <b>on the box</b> with a real browser and keeps the session cookies,
so the downloader sees what you see.</p>
{warn}
<p class=mut>Your password is used for this one sign-in and is never written to
disk. Only the resulting cookies are stored.</p>
<label for=site>Account</label>
<select id=site>
  <option value=instagram.com>Instagram</option>
  <option value=facebook.com>Facebook</option>
</select>
<label for=u>Username or email</label>
<input id=u autocapitalize=off autocorrect=off autocomplete=username>
<label for=p>Password</label>
<input id=p type=password autocomplete=current-password>
<label for=c>Two-factor code <span class=mut>(leave blank — you will be asked)</span></label>
<input id=c inputmode=numeric autocomplete=one-time-code placeholder="123456">
<button onclick=go()>Sign in</button>
<p id=msg class=mut></p>
<div id=codebox hidden>
  <label for=c2>Enter the code Meta just sent</label>
  <input id=c2 inputmode=numeric autocomplete=one-time-code placeholder="123456">
  <button onclick=sendCode()>Submit code</button>
</div>
<script>
async function go(){{
  const msg=document.getElementById('msg');
  msg.className='mut';
  msg.style.userSelect='text'; msg.style.webkitUserSelect='text'; msg.style.wordBreak='break-word';
  msg.textContent='Starting...';

  const r=await fetch('/api/login',{{method:'POST',
    headers:{{'Authorization':'Bearer {TOKEN}','Content-Type':'application/json'}},
    body:JSON.stringify({{site:document.getElementById('site').value,
      username:document.getElementById('u').value,
      password:document.getElementById('p').value,
      code:document.getElementById('c').value}})}});
  const started=await r.json();
  if(!started.ok||!started.job){{
    msg.textContent=(started.error||'Failed')+(started.hint?' — '+started.hint:'');
    msg.className='bad'; return;
  }}
  document.getElementById('p').value='';
  window.__job = started.job;

  // The sign-in runs on the box. Meta's device approval can sit for minutes
  // waiting for a tap, so poll rather than holding a request open.
  for(;;){{
    await new Promise(function(f){{setTimeout(f,2500);}});
    let d;
    try{{
      const s=await fetch('/api/login/status?job='+encodeURIComponent(started.job),
        {{headers:{{'Authorization':'Bearer {TOKEN}'}}}});
      d=await s.json();
    }}catch(e){{ continue; }}
    if(!d.ok){{ msg.textContent=d.error||'Lost track of the sign-in.'; msg.className='bad'; return; }}
    msg.textContent=d.message||d.state;
    // The browser on the box is parked on the challenge page holding the
    // session open, which is what keeps a texted code valid.
    document.getElementById('codebox').hidden = (d.state !== 'need_code');
    if(d.state==='need_code'){{ document.getElementById('c2').focus(); }}
    if(d.state==='done'){{ msg.className='ok';
      document.getElementById('codebox').hidden = true; return; }}
    if(d.state==='failed'||d.state==='challenge'){{ msg.className='bad';
      document.getElementById('codebox').hidden = true; return; }}
  }}
}}
</script>
<p class=mut><a href="/?t={TOKEN}">&larr; Back</a></p>
""")


def main() -> None:
    missing = [name for name, ok in installed().items() if name in ("yt_dlp", "ffmpeg") and not ok]
    if missing:
        sys.stderr.write(f"FATAL: required tools missing: {', '.join(missing)}\n")
        raise SystemExit(1)

    STORE.start_sweeper()
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    server.daemon_threads = True
    where = f"http://{BIND}:{PORT}"
    sys.stderr.write(f"Get It listening on {where}\n")
    if BIND in ("127.0.0.1", "localhost"):
        sys.stderr.write("Loopback only; reachable from outside through the tunnel, which is the intent.\n")
    sys.stderr.write(f"Setup page: {where}/?t={TOKEN}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    socket.setdefaulttimeout(None)
    main()
