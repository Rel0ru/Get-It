"""
Resolve a shared link into files an iPhone can actually keep.

The rule this module exists to enforce: one shared link means the media of
that one post. Not the page it sits on, not the feed around it, not the
account that posted it. Every tool invocation below is scoped to a single
item, and the result is capped again before it is returned.

Two extractors do the work, because they are good at different things and
both are maintained against the platforms far more often than any
hand-written extractor could be:

  yt-dlp      video, everywhere. 1700+ site extractors plus a generic
              fallback that handles ordinary <video> tags and HLS.
  gallery-dl  image posts and carousels, where "the post" is several files
              and yt-dlp would return only the first or none.

Whatever comes back is then normalised to something Photos will accept.
That last step is not optional: yt-dlp's honest "best" for YouTube is AV1
video with Opus audio, which iOS will save and then refuse to play.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import tempfile
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlparse

# Photos plays H.264 and HEVC in an MP4/MOV container with AAC audio.
# Anything else is re-encoded rather than handed over as a file that saves
# successfully and then plays as a black screen.
SAFE_VIDEO_CODECS = {"h264", "hevc"}
SAFE_AUDIO_CODECS = {"aac", "alac"}
SAFE_VIDEO_CONTAINERS = {".mp4", ".m4v", ".mov"}

# Formats Photos imports directly. WebP and AVIF are common on the web and
# are not on this list, so they get converted.
SAFE_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif"}
CONVERT_IMAGE_EXTS = {".webp", ".avif", ".bmp", ".tif", ".tiff", ".jxl"}

VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".flv", ".ts", ".3gp"}
IMAGE_EXTS = SAFE_IMAGE_EXTS | CONVERT_IMAGE_EXTS
AUDIO_EXTS = {".m4a", ".mp3", ".opus", ".ogg", ".flac", ".wav", ".aac"}

# Junk the extractors write alongside the media.
IGNORE_EXTS = {".json", ".txt", ".description", ".part", ".ytdl", ".temp", ".vtt", ".srt"}

# Hosts where a post is usually several images and yt-dlp would under-return.
# gallery-dl is tried first for these; it fetches videos too, so a reel still
# works. Everything else goes to yt-dlp first.
GALLERY_FIRST = (
    "instagram.com",
    "facebook.com",
    "fb.watch",
    "pinterest.com",
    "pin.it",
    "tumblr.com",
    "flickr.com",
    "deviantart.com",
    "imgur.com",
)


class ResolveError(Exception):
    """Raised with a message meant to be shown on a phone, not logged."""

    def __init__(self, message: str, hint: str = "", detail: str = ""):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.detail = detail


@dataclass
class MediaFile:
    path: str
    kind: str  # video | image | audio
    filename: str
    bytes: int = 0
    width: int = 0
    height: int = 0
    duration: float = 0.0
    converted: str = ""  # what normalisation did, empty if the file was already fine


@dataclass
class ResolveResult:
    title: str
    source: str  # which extractor produced the files
    files: list[MediaFile] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _host(url: str) -> str:
    try:
        # removeprefix, not lstrip: lstrip takes a character set, so
        # lstrip("www.") turns watch.tv into atch.tv.
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def unwrap(url: str, depth: int = 4) -> str:
    """Dig the real target out of a redirect or login-wall URL.

    Sharing from Facebook while logged out hands over
    `facebook.com/login.php?next=<the actual photo>`, and its outbound links
    are `l.facebook.com/l.php?u=<target>`. Handed either one, both extractors
    correctly report that a login page has no media in it. The content URL is
    sitting in the query string.
    """
    for _ in range(depth):
        try:
            parts = urlparse(url)
        except ValueError:
            return url
        if not parts.query:
            return url

        params = parse_qs(parts.query)
        target = ""
        for key in ("next", "u", "url", "target", "redirect", "continue"):
            values = params.get(key) or []
            if values and re.match(r"^https?://", unquote(values[0]), re.I):
                target = unquote(values[0])
                break

        if not target or target == url:
            return url
        url = target
    return url


def _matches(host: str, domains: tuple[str, ...]) -> bool:
    """True for the domain itself or a subdomain of it, and nothing else.

    Plain endswith would make notinstagram.com look like instagram.com.
    """
    return any(host == d or host.endswith("." + d) for d in domains)


class Cancelled(Exception):
    """The phone stopped waiting, so the work was abandoned."""


def _run(
    cmd: list[str],
    timeout: int,
    env: dict | None = None,
    cancel: threading.Event | None = None,
) -> subprocess.CompletedProcess:
    """subprocess.run, plus two things it cannot do.

    It stops early when `cancel` is set, so a job the phone gave up on frees
    its download slot instead of holding it for the full timeout. And it
    kills the whole process group, so an ffmpeg that yt-dlp started for a
    merge does not keep running after yt-dlp itself is gone.
    """
    merged = dict(os.environ)
    if env:
        merged.update(env)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=merged,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=min(1.0, max(0.0, deadline - time.monotonic())))
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            cancelled = cancel is not None and cancel.is_set()
            if not cancelled and time.monotonic() < deadline:
                continue
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            if cancelled:
                raise Cancelled()
            raise subprocess.TimeoutExpired(cmd, timeout)


def _ffprobe(path: str) -> dict:
    proc = _run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
        timeout=60,
    )
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {}


def _classify(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    return ""


def _collect(directory: str) -> list[str]:
    """Every media file the extractor left behind, newest-largest first.

    The extractors do not reliably report where they wrote (yt-dlp's JSON
    leaves `filepath` empty once a merge happens), so the directory is the
    source of truth. It is created per request, so nothing else is in it.
    """
    found: list[str] = []
    for root, _dirs, names in os.walk(directory):
        for name in names:
            full = os.path.join(root, name)
            ext = os.path.splitext(name)[1].lower()
            if ext in IGNORE_EXTS or name.startswith("."):
                continue
            if not _classify(full):
                continue
            if os.path.getsize(full) == 0:
                continue
            found.append(full)
    found.sort()
    return found


# --------------------------------------------------------------------------
# Extractors
# --------------------------------------------------------------------------


def _ytdlp_cmd(url: str, outdir: str, prefer: str, max_height: int, cookies: str | None) -> list[str]:
    # Quality preferences belong in --format-sort, not in the -f filter, and
    # the resolution ceiling belongs with them.
    #
    # Two defects lived in the hard-filtered selector this replaces. First,
    # "height<=N" measures the long side, so any vertical video — a Reel, a
    # Short, anything shot on a phone — is 1080x1920 and fails a 1080 cap,
    # dropping the request onto whatever small rendition does fit. RedGifs
    # offered 1080x1920 and 270x480 and the cap chose 270x480. Second,
    # requiring vcodec^=avc1 skipped the preferred branches entirely on every
    # site that reports its codec as unknown, RedGifs among them, even when
    # the file is already H.264.
    #
    # -S res:N measures the *smallest* dimension and acts as a ceiling, which
    # is the cap that was intended; codecs named there are preferences rather
    # than requirements, so H.264 + AAC still wins wherever it exists and
    # normalisation re-encodes what is left.
    if prefer == "audio":
        fmt = "ba/b"
        sort = "acodec:aac,ext:m4a"
    else:
        fmt = "bv*+ba/b"
        sort = f"res:{max_height},vcodec:h264,acodec:aac,ext:mp4"

    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--no-progress",
        # The single most important flag here. Without it, sharing a video
        # that happens to sit in a playlist or on a channel page returns the
        # whole collection.
        "--no-playlist",
        "--no-part",
        "--restrict-filenames",
        "--retries", "3",
        "--socket-timeout", "30",
        # Deliberately not passing --impersonate. Extractors behind bot
        # detection (TikTok among them) request a browser TLS fingerprint on
        # their own when curl_cffi is installed, which the installer does.
        # Forcing it globally would route every site through that transport,
        # so one broken impersonation backend would take down downloads that
        # were working fine.
        "-f", fmt,
        "-S", sort,
        # yt-dlp now solves YouTube's player challenges in JavaScript and
        # only looks for deno unless told otherwise; without a runtime it
        # warns that extraction is deprecated and formats may be missing.
        # node is what this box has.
        *(["--js-runtimes", "node"] if shutil.which("node") else []),
        "-o", os.path.join(outdir, "%(title).80s-%(id)s.%(ext)s"),
        "--dump-json",
        "--no-simulate",
    ]
    if prefer == "audio":
        cmd += ["-x", "--audio-format", "m4a"]
    else:
        cmd += ["--merge-output-format", "mp4"]
    if cookies:
        cmd += ["--cookies", cookies]
    cmd.append(url)
    return cmd


def _run_ytdlp(url: str, outdir: str, prefer: str, max_height: int, cookies: str | None, timeout: int,
               cancel: threading.Event | None = None) -> tuple[list[str], str, str]:
    proc = _run(_ytdlp_cmd(url, outdir, prefer, max_height, cookies), timeout=timeout, cancel=cancel)
    title = ""
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            title = json.loads(line).get("title") or title
        except json.JSONDecodeError:
            continue
    return _collect(outdir), title, (proc.stderr or "").strip()


def _run_gallerydl(url: str, outdir: str, cookies: str | None, max_items: int, timeout: int,
                   cancel: threading.Event | None = None) -> tuple[list[str], str]:
    cmd = [
        "gallery-dl",
        "--quiet",
        "--no-part",
        "--dest", outdir,
        # Flat output; without this gallery-dl builds site/user/ trees.
        "-o", "directory=[]",
        # The same single-post guard as --no-playlist: if the link turns out
        # to name a profile rather than a post, stop after max_items instead
        # of downloading an account.
        "--range", f"1-{max_items}",
        # On a 429 gallery-dl otherwise sleeps 60s and retries, several
        # times, sending nothing back meanwhile. Instagram rate-limits after
        # a run of downloads, and that wait held a download slot for minutes
        # per job until every later request queued behind it. 0 disables
        # the wait, so a 429 fails at once and is reported as a rate limit.
        "-o", "sleep-429=0",
    ]
    if cookies:
        cmd += ["--cookies", cookies]
    cmd.append(url)
    proc = _run(cmd, timeout=timeout, cancel=cancel)
    return _collect(outdir), (proc.stderr or "").strip()


# --------------------------------------------------------------------------
# Make it something Photos will take
# --------------------------------------------------------------------------


def _normalise_video(path: str, cancel: threading.Event | None = None) -> tuple[str, str]:
    """Return (path, note). Re-encodes only the stream that needs it."""
    info = _ffprobe(path)
    streams = info.get("streams") or []
    if not streams:
        return path, ""

    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    ext = os.path.splitext(path)[1].lower()

    vcodec = (video or {}).get("codec_name", "")
    acodec = (audio or {}).get("codec_name", "")

    video_ok = (not video) or vcodec in SAFE_VIDEO_CODECS
    audio_ok = (not audio) or acodec in SAFE_AUDIO_CODECS
    container_ok = ext in SAFE_VIDEO_CONTAINERS

    if video_ok and audio_ok and container_ok:
        return path, ""

    target = os.path.splitext(path)[0] + ".ios.mp4"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", path]
    cmd += ["-c:v", "copy"] if video_ok else [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
    ]
    if audio:
        cmd += ["-c:a", "copy"] if audio_ok else ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-movflags", "+faststart", target]

    proc = _run(cmd, timeout=1800, cancel=cancel)
    if proc.returncode != 0 or not os.path.exists(target) or os.path.getsize(target) == 0:
        # Better to hand over the original than nothing; it may still play.
        return path, "left as-is (conversion failed)"

    os.remove(path)
    if video_ok and audio_ok:
        note = f"remuxed {ext.lstrip('.')} to mp4"
    else:
        changed = [n for n, ok in (("video", video_ok), ("audio", audio_ok)) if not ok]
        note = f"re-encoded {' and '.join(changed)} ({vcodec or '-'}/{acodec or '-'}) for iOS"
    return target, note


def _normalise_image(path: str) -> tuple[str, str]:
    ext = os.path.splitext(path)[1].lower()
    if ext in SAFE_IMAGE_EXTS:
        return path, ""
    if ext not in CONVERT_IMAGE_EXTS:
        return path, ""

    target = os.path.splitext(path)[0] + ".jpg"
    # -q:v 2 is near-visually-lossless. The source here is already a
    # compressed delivery format, so there is no original to preserve.
    proc = _run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-q:v", "2", target],
        timeout=300,
    )
    if proc.returncode != 0 or not os.path.exists(target) or os.path.getsize(target) == 0:
        return path, "left as-is (conversion failed)"
    os.remove(path)
    return target, f"converted {ext.lstrip('.')} to jpg"


def _describe(path: str, kind: str, note: str) -> MediaFile:
    width = height = 0
    duration = 0.0
    if kind in ("video", "image"):
        info = _ffprobe(path)
        stream = next(
            (s for s in (info.get("streams") or []) if s.get("codec_type") == "video"),
            None,
        )
        if stream:
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
        try:
            duration = float((info.get("format") or {}).get("duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0

    return MediaFile(
        path=path,
        kind=kind,
        filename=os.path.basename(path),
        bytes=os.path.getsize(path),
        width=width,
        height=height,
        duration=duration,
        converted=note,
    )


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def resolve(
    url: str,
    workdir: str,
    *,
    prefer: str = "auto",
    max_height: int = 1080,
    max_items: int = 40,
    cookies_for: callable | None = None,
    timeout: int = 900,
    cancel: threading.Event | None = None,
) -> ResolveResult:
    """Download the media of one shared link and make it iPhone-safe.

    `cookies_for(host)` returns a path to a Netscape cookies.txt for that
    host, or None. Kept as a callback so this module never has to know where
    cookies are stored or how they got there.
    """
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise ResolveError(
            "That is not a web link.",
            hint="Share a post, video, or page URL. The share sheet usually provides one.",
        )

    url = unwrap(url)
    host = _host(url)
    cookies = cookies_for(host) if cookies_for else None
    notes: list[str] = []

    order = ["gallery-dl", "yt-dlp"] if _matches(host, GALLERY_FIRST) else ["yt-dlp", "gallery-dl"]

    errors: list[str] = []
    files: list[str] = []
    title = ""
    used = ""

    for tool in order:
        attempt = os.path.join(workdir, tool)
        os.makedirs(attempt, exist_ok=True)
        try:
            if tool == "yt-dlp":
                files, title, err = _run_ytdlp(url, attempt, prefer, max_height, cookies, timeout, cancel)
            else:
                if prefer == "audio":
                    continue  # gallery-dl does not do audio extraction
                files, err = _run_gallerydl(url, attempt, cookies, max_items, timeout, cancel)
        except subprocess.TimeoutExpired:
            errors.append(f"{tool}: timed out after {timeout}s")
            shutil.rmtree(attempt, ignore_errors=True)
            continue

        if files:
            used = tool
            break

        if err:
            errors.append(f"{tool}: {err.splitlines()[-1][:300]}")
        shutil.rmtree(attempt, ignore_errors=True)
        # The other extractor would ask the same site again, which only
        # extends the limit and doubles the wait for an answer.
        if err and _rate_limited(err):
            break

    if not files:
        raise ResolveError(*_diagnose(host, errors, bool(cookies)))

    if len(files) > max_items:
        notes.append(f"Kept the first {max_items} of {len(files)} files found.")
        files = files[:max_items]

    prepared: list[MediaFile] = []
    for path in files:
        kind = _classify(path)
        if kind == "video":
            path, note = _normalise_video(path, cancel)
        elif kind == "image":
            path, note = _normalise_image(path)
        else:
            note = ""
        # The extension can change during normalisation.
        prepared.append(_describe(path, _classify(path) or kind, note))

    if prefer == "image":
        chosen = [f for f in prepared if f.kind == "image"] or prepared
    elif prefer == "video":
        chosen = [f for f in prepared if f.kind == "video"] or prepared
    elif prefer == "audio":
        chosen = [f for f in prepared if f.kind == "audio"] or prepared
    else:
        chosen = prepared

    # Biggest first, so a shortcut that only takes files.1 gets the good one.
    chosen.sort(key=lambda f: (f.width * f.height, f.bytes), reverse=True)

    return ResolveResult(
        title=title or "Saved media",
        source=used,
        files=chosen,
        notes=notes,
    )


def _rate_limited(text: str) -> bool:
    """HTTP 429, or the site's own words for it."""
    text = text.lower()
    return any(marker in text for marker in (
        "http error 429", "too many requests", "rate-limit", "rate limit", "ratelimit",
        "please wait a few minutes",
    ))


def _diagnose(host: str, errors: list[str], had_cookies: bool) -> tuple[str, str, str]:
    """Turn extractor stderr into something worth reading on a phone."""
    blob = " ".join(errors).lower()
    detail = " | ".join(errors)[:800]

    meta = _matches(host, ("instagram.com", "facebook.com", "fb.watch"))

    # YouTube gates whole datacenter IP ranges, public videos included. Left
    # to the generic sign-in branch below this read "That post is not
    # public", which is false and points at the wrong fix.
    if "not a bot" in blob:
        if had_cookies:
            return (
                "YouTube rejected the saved cookies.",
                "Export fresh ones: private window, sign in, open youtube.com/robots.txt, "
                "Cookie-Editor → Netscape, paste at /cookies as youtube.com, close the window.",
                detail,
            )
        return (
            "YouTube is blocking this server as a bot.",
            "Add YouTube cookies: private window, sign in, open youtube.com/robots.txt, "
            "Cookie-Editor → Netscape, paste at /cookies as youtube.com, close the window.",
            detail,
        )

    if _rate_limited(blob):
        site = "Instagram" if _matches(host, ("instagram.com",)) else (
            "Facebook" if meta else (host.removeprefix("www.") or "The site"))
        return (
            f"{site} is rate-limiting this server.",
            "Too many downloads in a short time. Wait a while before the next one; "
            "retrying straight away keeps the limit in place. If it still fails after an hour, "
            "sign in again at /login: a flagged login can also get 429s.",
            detail,
        )

    if "login" in blob or "sign in" in blob or "authentication" in blob:
        if meta and not had_cookies:
            return (
                "That post needs your Instagram/Facebook login.",
                "Open /login on this server and sign in once. Cookies are stored on the box and reused.",
                detail,
            )
        if had_cookies:
            return (
                "The saved login was rejected or has expired.",
                "Open /login and sign in again to refresh the cookies.",
                detail,
            )
        return (
            "That post is not public.",
            "Sign in on the /login page so the downloader can see what you see.",
            detail,
        )

    if "private" in blob or "not available" in blob or "unavailable" in blob:
        return ("That post is private, deleted, or region-locked.", "Check the link opens in Safari while logged in.", detail)

    if "unsupported url" in blob or "no suitable extractor" in blob:
        return (
            "Nothing downloadable was found at that link.",
            "If the page plays a video, share the video's own page rather than a feed or profile.",
            detail,
        )

    if "drm" in blob or "protected" in blob:
        return ("That video is DRM-protected.", "Netflix, Disney+ and similar cannot be saved.", detail)

    if "timed out" in blob:
        return ("The download took too long and was stopped.", "Try again, or ask for a lower quality.", detail)

    return ("Could not get any media from that link.", "The extractor's own message is below.", detail)
