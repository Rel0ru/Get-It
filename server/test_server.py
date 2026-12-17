"""
Tests for the parts that decide what gets saved.

No network and no downloads: these cover the logic that produced the
original bug — returning things nobody asked for — plus the cookie handling
that holds a live session.

    python3 server/test_server.py
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import sys
import tempfile
import shutil
import threading
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fetcher  # noqa: E402
from store import CookieJar, PreparedStore  # noqa: E402


class Classification(unittest.TestCase):
    def test_media_kinds(self):
        self.assertEqual(fetcher._classify("a.mp4"), "video")
        self.assertEqual(fetcher._classify("a.MOV"), "video")
        self.assertEqual(fetcher._classify("a.jpg"), "image")
        self.assertEqual(fetcher._classify("a.webp"), "image")
        self.assertEqual(fetcher._classify("a.m4a"), "audio")

    def test_non_media_is_not_classified(self):
        for name in ("a.json", "a.txt", "a.description", "a.vtt"):
            self.assertEqual(fetcher._classify(name), "", name)

    def test_collect_skips_sidecars_and_empty_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, data in (("good.mp4", b"x" * 10), ("meta.json", b"{}"),
                               ("notes.txt", b"x"), ("empty.jpg", b""), (".hidden.jpg", b"x")):
                with open(os.path.join(tmp, name), "wb") as handle:
                    handle.write(data)
            found = [os.path.basename(p) for p in fetcher._collect(tmp)]
        self.assertEqual(found, ["good.mp4"])


class HostParsing(unittest.TestCase):
    def test_www_is_stripped_as_a_prefix_not_a_character_set(self):
        """lstrip("www.") would turn watch.tv into atch.tv."""
        self.assertEqual(fetcher._host("https://watch.tv/x"), "watch.tv")
        self.assertEqual(fetcher._host("https://web.example.com/x"), "web.example.com")
        self.assertEqual(fetcher._host("https://www.instagram.com/p/1/"), "instagram.com")

    def test_matching_covers_subdomains_only(self):
        self.assertTrue(fetcher._matches("instagram.com", ("instagram.com",)))
        self.assertTrue(fetcher._matches("m.instagram.com", ("instagram.com",)))
        self.assertFalse(fetcher._matches("notinstagram.com", ("instagram.com",)))
        self.assertFalse(fetcher._matches("instagram.com.evil.test", ("instagram.com",)))


class Unwrapping(unittest.TestCase):
    """Sharing from Facebook while logged out hands over a login-wall URL
    with the real photo buried in ?next=. Both extractors then correctly
    report that a login page contains no media."""

    def test_facebook_login_wall_yields_the_photo(self):
        wrapped = ("https://www.facebook.com/login.php?next=https%3A%2F%2Fm.facebook.com"
                   "%2Fphoto.php%3Ffbid%3D198611093649159&refsrc=deprecated&__mmr=1&_rdr")
        self.assertEqual(
            fetcher.unwrap(wrapped),
            "https://m.facebook.com/photo.php?fbid=198611093649159",
        )

    def test_facebook_link_shim(self):
        self.assertEqual(
            fetcher.unwrap("https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fv.mp4&h=x"),
            "https://example.com/v.mp4",
        )

    def test_ordinary_urls_are_left_alone(self):
        for url in (
            "https://www.instagram.com/p/ABC/",
            "https://youtube.com/watch",
            "https://www.youtube.com/watch?v=abc123&list=xyz",
            "https://example.com/a?b=c",
        ):
            self.assertEqual(fetcher.unwrap(url), url, url)

    def test_a_non_url_parameter_is_not_mistaken_for_a_target(self):
        url = "https://example.com/x?next=/relative/path&u=notaurl"
        self.assertEqual(fetcher.unwrap(url), url)

    def test_nesting_terminates(self):
        inner = "https://example.com/final"
        once = "https://a.test/l.php?u=" + inner.replace(":", "%3A").replace("/", "%2F")
        self.assertEqual(fetcher.unwrap(once), inner)


class Routing(unittest.TestCase):
    def test_meta_and_image_hosts_try_gallery_dl_first(self):
        for host in ("instagram.com", "m.facebook.com", "pinterest.com"):
            self.assertTrue(fetcher._matches(host, fetcher.GALLERY_FIRST), host)

    def test_video_hosts_do_not(self):
        for host in ("youtube.com", "vimeo.com", "example.com", "notinstagram.com"):
            self.assertFalse(fetcher._matches(host, fetcher.GALLERY_FIRST), host)

    def test_single_post_guards_are_present(self):
        """The flags that stop a shared link becoming a whole feed."""
        cmd = fetcher._ytdlp_cmd("https://x.test/v", "/tmp", "auto", 1080, None)
        self.assertIn("--no-playlist", cmd)

    def test_h264_and_aac_are_preferred(self):
        cmd = fetcher._ytdlp_cmd("https://x.test/v", "/tmp", "auto", 1080, None)
        sort = cmd[cmd.index("-S") + 1]
        self.assertIn("vcodec:h264", sort)
        self.assertIn("acodec:aac", sort)

    def test_max_height_is_applied(self):
        cmd = fetcher._ytdlp_cmd("https://x.test/v", "/tmp", "auto", 720, None)
        self.assertIn("res:720", cmd[cmd.index("-S") + 1])

    def test_vertical_video_is_not_downgraded(self):
        """A 1080x1920 clip must not lose to a 270x480 one.

        The ceiling has to sit in --format-sort, where yt-dlp measures the
        smallest dimension, and never in -f as "height<=N", which reads a
        vertical video's long side and rejects the full-quality rendition.
        """
        cmd = fetcher._ytdlp_cmd("https://x.test/v", "/tmp", "auto", 1080, None)
        fmt = cmd[cmd.index("-f") + 1]
        self.assertNotIn("height", fmt)

    def test_codecs_are_never_hard_requirements(self):
        """Sites that report vcodec "unknown" must still match.

        RedGifs serves H.264 but names no codec; a -f branch requiring avc1
        skips it and the request falls through to a lesser format.
        """
        cmd = fetcher._ytdlp_cmd("https://x.test/v", "/tmp", "auto", 1080, None)
        fmt = cmd[cmd.index("-f") + 1]
        self.assertNotIn("vcodec", fmt)
        self.assertNotIn("acodec", fmt)

    def test_cookies_are_passed_when_present(self):
        cmd = fetcher._ytdlp_cmd("https://x.test/v", "/tmp", "auto", 1080, "/tmp/c.txt")
        self.assertIn("--cookies", cmd)
        self.assertIn("/tmp/c.txt", cmd)


class Rejection(unittest.TestCase):
    def test_non_urls_are_refused_before_any_work_happens(self):
        for bad in ("", "hello", "ftp://x/y", "javascript:alert(1)"):
            with self.assertRaises(fetcher.ResolveError):
                fetcher.resolve(bad, "/tmp")

    def test_login_walls_are_reported_as_login_walls(self):
        message, hint, _ = fetcher._diagnose(
            "instagram.com", ["yt-dlp: ERROR: login required to view this"], had_cookies=False
        )
        self.assertIn("login", message.lower())
        self.assertIn("/login", hint)

    def test_expired_cookies_say_so(self):
        message, _hint, _ = fetcher._diagnose(
            "instagram.com", ["gallery-dl: [instagram][error] Login required"], had_cookies=True
        )
        self.assertIn("expired", message.lower())

    def test_a_rate_limit_is_not_called_an_expired_login(self):
        for err in ("gallery-dl: HTTP 429 rate-limit",
                    "gallery-dl: [instagram][error] HttpError: '429 Too Many Requests' for 'https://www.instagram.com/api/v1/media/1/info/'",
                    "yt-dlp: ERROR: [Instagram] C1: Please wait a few minutes before you try again."):
            message, hint, _ = fetcher._diagnose("instagram.com", [err], had_cookies=True)
            self.assertIn("rate-limiting", message, err)
            self.assertIn("Instagram", message)
            self.assertNotIn("expired", message.lower())
            self.assertIn("Wait", hint)

    def test_a_429_inside_an_id_is_not_a_rate_limit(self):
        self.assertFalse(fetcher._rate_limited("yt-dlp: ERROR: [youtube] ab429cd: Video unavailable"))

    def test_youtube_bot_gate_is_not_called_private(self):
        """The real error from a datacenter IP, on a public video."""
        err = ["yt-dlp: ERROR: [youtube] xwhBRJStz7w: Sign in to confirm you’re not a bot. "
               "This helps protect our community."]
        message, hint, _ = fetcher._diagnose("youtu.be", err, had_cookies=False)
        self.assertNotIn("not public", message)
        self.assertIn("bot", message)
        self.assertIn("/cookies", hint)
        message, _hint, _ = fetcher._diagnose("youtu.be", err, had_cookies=True)
        self.assertIn("rejected", message)

    def test_node_is_offered_to_ytdlp_when_present(self):
        cmd = fetcher._ytdlp_cmd("https://x.test/v", "/tmp", "auto", 1080, None)
        if shutil.which("node"):
            self.assertEqual(cmd[cmd.index("--js-runtimes") + 1], "node")
        else:
            self.assertNotIn("--js-runtimes", cmd)

    def test_drm_is_named(self):
        message, _hint, _ = fetcher._diagnose("x.test", ["drm protected stream"], had_cookies=False)
        self.assertIn("DRM", message)


class Cookies(unittest.TestCase):
    NETSCAPE = (
        "# Netscape HTTP Cookie File\n"
        ".instagram.com\tTRUE\t/\tTRUE\t1799999999\tsessionid\tabc123\n"
    )

    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            self.assertEqual(jar.save_text("instagram.com", self.NETSCAPE), 1)
            self.assertEqual(jar.lookup("www.instagram.com"), jar.path_for_site("instagram.com"))

    def test_stored_cookies_are_not_world_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            jar.save_text("instagram.com", self.NETSCAPE)
            mode = os.stat(jar.path_for_site("instagram.com")).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_garbage_is_rejected_rather_than_silently_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            for bad in ("", "   ", "# only a comment\n", "not tab separated at all"):
                with self.assertRaises(ValueError):
                    jar.save_text("instagram.com", bad)

    def test_httponly_cookies_are_kept_and_readable(self):
        """Cookie-Editor marks session cookies "#HttpOnly_"; dropping them
        as comments threw away the login itself."""
        text = (
            "# Netscape HTTP Cookie File\n"
            "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1830210326\t__Secure-3PSID\tg.a000xyz\n"
            ".youtube.com\tTRUE\t/\tTRUE\t1830210326\tSAPISID\tabc/def\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            self.assertEqual(jar.save_text("youtube.com", text), 2)
            loaded = http.cookiejar.MozillaCookieJar(jar.path_for_site("youtube.com"))
            loaded.load()
            self.assertEqual({c.name for c in loaded}, {"__Secure-3PSID", "SAPISID"})

    def test_tabs_turned_into_spaces_by_a_phone_paste_still_work(self):
        text = "#HttpOnly_.youtube.com    TRUE    /    TRUE    1830403314    LOGIN_INFO    AF:QU==\n"
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            self.assertEqual(jar.save_text("youtube.com", text), 1)
            loaded = http.cookiejar.MozillaCookieJar(jar.path_for_site("youtube.com"))
            loaded.load()
            self.assertEqual([(c.name, c.value) for c in loaded], [("LOGIN_INFO", "AF:QU==")])

    def test_a_meta_login_covers_its_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            jar.save_text("instagram.com", self.NETSCAPE)
            self.assertIsNotNone(jar.lookup("www.facebook.com"))

    def test_a_lookalike_domain_does_not_get_your_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            jar.save_text("instagram.com", self.NETSCAPE)
            self.assertIsNone(jar.lookup("notinstagram.com"))
            self.assertIsNone(jar.lookup("instagram.com.evil.test"))
            self.assertIsNotNone(jar.lookup("m.instagram.com"))

    def test_unknown_hosts_fall_back_to_generic_then_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            self.assertIsNone(jar.lookup("example.com"))
            jar.save_text("generic", self.NETSCAPE)
            self.assertEqual(jar.lookup("example.com"), jar.path_for_site("generic"))

    def test_browser_cookies_convert_to_netscape(self):
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            count = jar.save_browser_cookies(
                "instagram.com",
                [{"domain": ".instagram.com", "path": "/", "secure": True,
                  "expires": 1799999999, "name": "sessionid", "value": "abc"}],
            )
            self.assertEqual(count, 1)
            with open(jar.path_for_site("instagram.com")) as handle:
                body = handle.read()
            self.assertIn("\tsessionid\tabc", body)
            self.assertIn(".instagram.com\tTRUE\t/\tTRUE", body)

    def test_session_cookies_get_a_future_expiry(self):
        """Playwright reports expires=-1 for session cookies; -1 would make
        yt-dlp treat them as already expired."""
        with tempfile.TemporaryDirectory() as tmp:
            jar = CookieJar(tmp)
            jar.save_browser_cookies(
                "facebook.com",
                [{"domain": ".facebook.com", "path": "/", "secure": True,
                  "expires": -1, "name": "xs", "value": "v"}],
            )
            with open(jar.path_for_site("facebook.com")) as handle:
                last = handle.read().strip().split("\n")[-1]
            expires = int(last.split("\t")[4])
            self.assertGreater(expires, 0)


class BrowserDetection(unittest.TestCase):
    """The sign-in path is the one that cannot be exercised without a real
    Meta account, so the parts that can be checked, are."""

    def setUp(self):
        import metalogin

        self.metalogin = metalogin
        self.metalogin._status_cache = None
        self._saved = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")

    def test_sign_in_routes_only_real_meta_domains(self):
        """A lookalike domain must not be sent through a Meta login flow."""
        real_run = self.metalogin._run
        self.metalogin._run = lambda flow, *a, **k: flow.__name__
        try:
            self.assertEqual(self.metalogin.sign_in("www.instagram.com", "u", "p"), "_instagram")
            self.assertEqual(self.metalogin.sign_in("m.facebook.com", "u", "p"), "_facebook")
            for fake in ("notinstagram.com", "evilfacebook.com"):
                with self.assertRaises(self.metalogin.LoginFailed):
                    self.metalogin.sign_in(fake, "u", "p")
        finally:
            self.metalogin._run = real_run

    def tearDown(self):
        self.metalogin._status_cache = None
        if self._saved is None:
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
        else:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = self._saved

    def _make_browser(self, root, build="chromium-1194", name="chrome"):
        d = os.path.join(root, build, "chrome-linux")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        with open(path, "wb") as handle:
            handle.write(b"#!/bin/sh\n")
        os.chmod(path, 0o755)
        return path

    def test_finds_a_browser_under_the_configured_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            expected = self._make_browser(tmp)
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = tmp
            self.assertEqual(self.metalogin._bundled_chromium(), expected)

    def test_headless_shell_counts_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_browser(tmp, "chromium_headless_shell-1194", "headless_shell")
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = tmp
            self.assertIsNotNone(self.metalogin._bundled_chromium())

    def test_a_non_executable_file_is_not_a_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_browser(tmp)
            os.chmod(path, 0o644)
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = tmp
            self.assertIsNone(self.metalogin._bundled_chromium())

    def test_empty_root_finds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = tmp
            self.assertIsNone(self.metalogin._bundled_chromium())

    def test_newest_build_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_browser(tmp, "chromium-1100")
            newer = self._make_browser(tmp, "chromium-1194")
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = tmp
            self.assertEqual(self.metalogin._bundled_chromium(), newer)

    def test_status_is_cached_so_health_stays_cheap(self):
        first = self.metalogin.browser_available()
        self.metalogin._bundled_chromium = lambda: (_ for _ in ()).throw(
            AssertionError("probed again instead of using the cache")
        )
        self.assertEqual(self.metalogin.browser_available(), first)


class Store(unittest.TestCase):
    def test_handles_are_unguessable_and_expire(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PreparedStore(tmp, ttl_seconds=0)
            path = os.path.join(tmp, "f.mp4")
            with open(path, "wb") as handle:
                handle.write(b"x")
            token = store.add(path, "f.mp4", "video")
            self.assertGreaterEqual(len(token), 20)
            self.assertIsNone(store.get(token))

    def test_a_live_handle_resolves(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PreparedStore(tmp, ttl_seconds=600)
            path = os.path.join(tmp, "f.mp4")
            with open(path, "wb") as handle:
                handle.write(b"x")
            item = store.get(store.add(path, "f.mp4", "video"))
            self.assertIsNotNone(item)
            self.assertEqual(item.filename, "f.mp4")

    def test_a_deleted_file_stops_resolving(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PreparedStore(tmp, ttl_seconds=600)
            path = os.path.join(tmp, "f.mp4")
            with open(path, "wb") as handle:
                handle.write(b"x")
            token = store.add(path, "f.mp4", "video")
            os.remove(path)
            self.assertIsNone(store.get(token))


class RateLimitAndCancellation(unittest.TestCase):
    def test_gallerydl_fails_fast_on_429(self):
        with mock.patch.object(fetcher, "_run") as run, tempfile.TemporaryDirectory() as tmp:
            run.return_value = mock.Mock(stderr="", stdout="")
            fetcher._run_gallerydl("https://www.instagram.com/p/x/", tmp, None, 40, 60)
            cmd = run.call_args[0][0]
        self.assertIn("sleep-429=0", cmd)

    def test_a_rate_limit_does_not_fall_through_to_the_other_extractor(self):
        limited = "[instagram][error] HttpError: '429 Too Many Requests' for 'https://www.instagram.com/'"
        with mock.patch.object(fetcher, "_run_gallerydl", return_value=([], limited)), \
             mock.patch.object(fetcher, "_run_ytdlp") as ytdlp, \
             tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(fetcher.ResolveError) as caught:
                fetcher.resolve("https://www.instagram.com/p/abc/", tmp)
        ytdlp.assert_not_called()
        self.assertIn("rate-limiting", caught.exception.message)

    def test_cancel_stops_the_process_and_its_children(self):
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        started = time.monotonic()
        # The shell starts a grandchild that would hold the pipe open.
        with self.assertRaises(fetcher.Cancelled):
            fetcher._run(["sh", "-c", "sleep 30 & sleep 30"], timeout=60, cancel=cancel)
        self.assertLess(time.monotonic() - started, 5)

    def test_timeout_stops_children_too(self):
        started = time.monotonic()
        with self.assertRaises(fetcher.subprocess.TimeoutExpired):
            fetcher._run(["sh", "-c", "sleep 30 & sleep 30"], timeout=1)
        self.assertLess(time.monotonic() - started, 5)

    def test_output_is_still_returned(self):
        proc = fetcher._run(["sh", "-c", "echo out; echo err >&2; exit 3"], timeout=10)
        self.assertEqual((proc.stdout.strip(), proc.stderr.strip(), proc.returncode), ("out", "err", 3))


class SlowResolveKeepsTheConnectionAlive(unittest.TestCase):
    """The phone gives up on a connection that sends nothing for a while
    ("The request timed out."). A slow download must not look like that."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        os.environ["GETIT_DATA"] = cls.tmp
        os.environ["GETIT_TOKEN"] = "test-token"
        import app  # noqa: E402  imported here so it uses the temp data dir
        cls.app = app
        app.KEEPALIVE = 0.3
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _post(self, body: bytes, read_timeout: float) -> dict:
        request = urllib.request.Request(
            self.base + "/api/resolve", data=body, method="POST",
            headers={"Authorization": "Bearer test-token"},
        )
        # urlopen's timeout applies to each socket read, the same idle
        # timeout URLSession applies on the phone.
        with urllib.request.urlopen(request, timeout=read_timeout) as response:
            self.assertEqual(response.status, 200)
            return json.loads(response.read())

    def test_a_job_longer_than_the_client_idle_timeout_still_answers(self):
        def slow(url, workdir, **kwargs):
            time.sleep(2.0)
            path = os.path.join(workdir, "clip.mp4")
            with open(path, "wb") as handle:
                handle.write(b"x" * 10)
            item = fetcher.MediaFile(path=path, kind="video", filename="clip.mp4", bytes=10)
            return fetcher.ResolveResult(title="t", source="yt-dlp", files=[item])

        with mock.patch.object(self.app, "resolve", slow):
            payload = self._post(b"https://example.com/v", read_timeout=1.0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 1)
        self.assertIn("/f/", payload["files"][0]["url"])

    def test_a_client_that_gives_up_frees_its_slot(self):
        seen = {}

        def hangs(url, workdir, cancel=None, **kwargs):
            seen["cancel"] = cancel
            cancel.wait(30)
            raise fetcher.Cancelled()

        with mock.patch.object(self.app, "resolve", hangs):
            with self.assertRaises(TimeoutError):
                self._post(b"https://example.com/v", read_timeout=0.1)
            # The phone is gone; the next keepalive write notices and cancels.
            for _ in range(50):
                if seen.get("cancel") is not None and seen["cancel"].is_set():
                    break
                time.sleep(0.1)
        self.assertTrue(seen["cancel"].is_set())
        for _ in range(20):
            if self.app.SLOTS._value == self.app.CONCURRENCY:
                break
            time.sleep(0.1)
        self.assertEqual(self.app.SLOTS._value, self.app.CONCURRENCY)

    def test_every_outcome_is_logged(self):
        line = self.app._outcome_line("https://www.instagram.com/p/x/", {
            "ok": False, "error": "Instagram is rate-limiting this server.",
            "detail": "gallery-dl: [instagram][error] HttpError: '429 Too Many Requests'\n for x"}, 3.2)
        self.assertIn("FAILED", line)
        self.assertIn("429 Too Many Requests", line)
        self.assertIn("instagram.com/p/x", line)
        self.assertNotIn("\n", line)
        ok = self.app._outcome_line("u", {"ok": True, "via": "gallery-dl", "count": 2, "kinds": ["image"]}, 9)
        self.assertTrue(ok.startswith("resolve ok 9s via gallery-dl 2 image"))

    def test_a_failure_is_reported_in_the_body(self):
        def fails(url, workdir, **kwargs):
            time.sleep(1.0)
            raise fetcher.ResolveError("Nothing downloadable was found at that link.", "hint", "detail")

        with mock.patch.object(self.app, "resolve", fails):
            payload = self._post(b"https://example.com/v", read_timeout=0.8)
        self.assertFalse(payload["ok"])
        self.assertIn("Nothing downloadable", payload["error"])
        self.assertNotIn("files", payload)


if __name__ == "__main__":
    unittest.main(verbosity=2)
