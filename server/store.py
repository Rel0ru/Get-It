"""
Where prepared files and saved logins live.

Two small stores:

  PreparedStore  Files that have been downloaded and made iPhone-safe, held
                 under an unguessable id until the Shortcut fetches them or
                 they expire. Handing back an id rather than requiring an
                 auth header on every file means the Shortcut's download
                 loop is one action instead of three.

  CookieJar      Netscape cookies.txt per site, which is the format both
                 yt-dlp and gallery-dl read. Written 0600; this is the file
                 that holds a live Instagram session.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import threading
import time
import traceback
from dataclasses import dataclass


@dataclass
class Prepared:
    path: str
    filename: str
    kind: str
    created: float


class PreparedStore:
    """Short-lived, id-addressed handles onto files on disk."""

    def __init__(self, root: str, ttl_seconds: int = 3600, max_bytes: int = 20 * 1024**3):
        self.root = root
        self.ttl = ttl_seconds
        self.max_bytes = max_bytes
        self._items: dict[str, Prepared] = {}
        self._lock = threading.Lock()
        os.makedirs(self.root, exist_ok=True)

    def workdir(self) -> str:
        path = os.path.join(self.root, f"job-{secrets.token_hex(8)}")
        os.makedirs(path, exist_ok=True)
        return path

    def add(self, path: str, filename: str, kind: str) -> str:
        token = secrets.token_urlsafe(18)
        with self._lock:
            self._items[token] = Prepared(path=path, filename=filename, kind=kind, created=time.time())
        return token

    def get(self, token: str) -> Prepared | None:
        with self._lock:
            item = self._items.get(token)
        if not item:
            return None
        if time.time() - item.created > self.ttl:
            self.forget(token)
            return None
        if not os.path.exists(item.path):
            self.forget(token)
            return None
        return item

    def forget(self, token: str) -> None:
        with self._lock:
            self._items.pop(token, None)

    def sweep(self) -> None:
        """Drop expired handles, delete job directories nothing points at."""
        now = time.time()
        with self._lock:
            dead = [t for t, i in self._items.items() if now - i.created > self.ttl]
            for token in dead:
                self._items.pop(token, None)
            live_dirs = {self._job_dir(i.path) for i in self._items.values()}

        if not os.path.isdir(self.root):
            return

        jobs = []
        for name in os.listdir(self.root):
            if not name.startswith("job-"):
                continue
            full = os.path.join(self.root, name)
            if not os.path.isdir(full):
                continue
            if full in live_dirs:
                jobs.append((full, os.path.getmtime(full)))
                continue
            if now - os.path.getmtime(full) > self.ttl:
                shutil.rmtree(full, ignore_errors=True)
            else:
                jobs.append((full, os.path.getmtime(full)))

        # A phone asking for 4K repeatedly should not fill the disk. Oldest
        # jobs go first once the cap is passed.
        total = 0
        sized = []
        for full, mtime in jobs:
            size = _dir_size(full)
            sized.append((mtime, full, size))
            total += size
        if total <= self.max_bytes:
            return
        sized.sort()
        for _mtime, full, size in sized:
            if total <= self.max_bytes:
                break
            shutil.rmtree(full, ignore_errors=True)
            total -= size
            with self._lock:
                for token in [t for t, i in self._items.items() if self._job_dir(i.path) == full]:
                    self._items.pop(token, None)

    def _job_dir(self, path: str) -> str:
        rel = os.path.relpath(path, self.root)
        return os.path.join(self.root, rel.split(os.sep)[0])

    def start_sweeper(self, every: int = 300) -> None:
        def loop() -> None:
            while True:
                time.sleep(every)
                # Anything but OSError used to end this thread for good,
                # silently, and the work directory then only ever grew.
                try:
                    self.sweep()
                except Exception:  # noqa: BLE001
                    traceback.print_exc()

        threading.Thread(target=loop, daemon=True, name="sweeper").start()


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                continue
    return total


# Sites whose cookies are worth keeping separately. A cookies.txt for
# instagram.com is offered to facebook.com too and vice versa, because one
# Meta login commonly produces both.
COOKIE_SITES = ("instagram.com", "facebook.com", "youtube.com", "reddit.com", "generic")


class CookieJar:
    def __init__(self, root: str):
        self.root = root
        os.makedirs(self.root, mode=0o700, exist_ok=True)

    def path_for_site(self, site: str) -> str:
        safe = "".join(c for c in site if c.isalnum() or c in ".-_")
        return os.path.join(self.root, f"{safe}.txt")

    def lookup(self, host: str) -> str | None:
        """Best cookies.txt for a hostname, or None."""
        host = (host or "").lower().removeprefix("www.")

        def under(*domains: str) -> bool:
            # The domain itself or a subdomain of it. Bare endswith would
            # match notinstagram.com against instagram.com.
            return any(host == d or host.endswith("." + d) for d in domains)

        candidates: list[str] = []
        if under("instagram.com", "cdninstagram.com"):
            candidates = ["instagram.com", "facebook.com"]
        elif under("facebook.com", "fb.watch", "fbcdn.net"):
            candidates = ["facebook.com", "instagram.com"]
        elif under("youtube.com", "youtu.be", "googlevideo.com"):
            candidates = ["youtube.com"]
        elif under("reddit.com"):
            candidates = ["reddit.com"]
        candidates.append("generic")

        for site in candidates:
            path = self.path_for_site(site)
            if os.path.exists(path) and os.path.getsize(path) > 0:
                return path
        return None

    def save_text(self, site: str, text: str) -> int:
        """Store a Netscape cookies.txt. Returns the number of cookie lines."""
        kept = []
        for raw in text.replace("\r\n", "\n").split("\n"):
            line = raw.strip()
            # "#HttpOnly_" is not a comment: it marks an httpOnly cookie, and
            # those are the session cookies that actually sign you in.
            # yt-dlp reads the prefix itself, so the line is kept as written.
            if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                continue
            # Copying from a phone often turns the tabs into runs of spaces.
            # The first six fields never contain whitespace, so splitting at
            # most six times leaves the value intact.
            fields = line.split("\t") if "\t" in line else line.split(None, 6)
            if len(fields) < 7:
                raise ValueError(
                    "That does not look like cookies.txt — each line needs 7 fields."
                )
            kept.append("\t".join(fields))
        if not kept:
            raise ValueError("No cookie lines found. Expected Netscape cookies.txt format.")
        body = "# Netscape HTTP Cookie File\n" + "\n".join(kept) + "\n"
        self._write(self.path_for_site(site), body)
        return len(kept)

    def save_browser_cookies(self, site: str, cookies: list[dict]) -> int:
        """Store cookies in the shape Playwright hands them back."""
        rows = []
        for c in cookies:
            domain = c.get("domain") or ""
            if not domain:
                continue
            include_sub = "TRUE" if domain.startswith(".") else "FALSE"
            secure = "TRUE" if c.get("secure") else "FALSE"
            expires = int(c.get("expires") or 0)
            if expires <= 0:
                expires = int(time.time()) + 60 * 60 * 24 * 365
            rows.append(
                "\t".join(
                    [
                        domain,
                        include_sub,
                        c.get("path") or "/",
                        secure,
                        str(expires),
                        c.get("name") or "",
                        c.get("value") or "",
                    ]
                )
            )
        if not rows:
            raise ValueError("The browser returned no cookies.")
        self._write(self.path_for_site(site), "# Netscape HTTP Cookie File\n" + "\n".join(rows) + "\n")
        return len(rows)

    def status(self) -> list[dict]:
        out = []
        for site in COOKIE_SITES:
            path = self.path_for_site(site)
            if os.path.exists(path):
                out.append(
                    {
                        "site": site,
                        "cookies": sum(
                            1
                            for ln in open(path, encoding="utf-8", errors="replace")
                            if ln.strip() and not ln.startswith("#")
                        ),
                        "updated": int(os.path.getmtime(path)),
                    }
                )
        return out

    def delete(self, site: str) -> bool:
        path = self.path_for_site(site)
        if os.path.exists(path):
            os.remove(path)
            return True
        return False

    def _write(self, path: str, body: str) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def load_or_create_token(path: str) -> str:
    """The bearer token the Shortcut sends. Generated once, then reused."""
    if os.path.exists(path):
        token = open(path, encoding="utf-8").read().strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return token


def read_json_body(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}
