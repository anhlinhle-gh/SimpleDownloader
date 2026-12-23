"""Chạy: py -m unittest discover tests   (không cần mạng)"""
import hashlib
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from simpledl import engine, extract  # noqa: E402
from simpledl.common import DownloadError, Stopped, clean_name  # noqa: E402
from simpledl import jobs  # noqa: E402
from simpledl.jobs import parse_cookies  # noqa: E402

BLOB = random.Random(1).randbytes(24 * 1024 * 1024 + 123)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    active, peak, fail_after, lock = 0, 0, {}, threading.Lock()

    def log_message(self, *a):
        pass

    def do_GET(self):
        path, cls = self.path, type(self)
        if path == "/page":
            return self.reply(200, b"<html>", {"Content-Type": "text/html"})
        if path == "/old":
            return self.reply(403, b"")
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if path == "/norange" or not m:
            return self.reply(200, BLOB, {"Content-Type": "application/zip"})
        a, b = int(m[1]), int(m[2] or len(BLOB) - 1)
        probe = b == 0
        with cls.lock:
            cls.active += 1
            cls.peak = max(cls.peak, cls.active)
            now = cls.active
        try:
            if path == "/limit" and now > 2 and not probe:
                return self.reply(503, b"")
            data = BLOB[a:b + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(BLOB)}")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''t%E1%BB%87p.zip")
            self.send_header("ETag", '"x"')
            self.end_headers()
            if path == "/flaky" and not probe and random.random() < 0.6:
                self.wfile.write(data[:len(data) // 3])
                self.close_connection = True
                return
            for i in range(0, len(data), 262144):
                self.wfile.write(data[i:i + 262144])
                if path != "/fast":
                    time.sleep(0.01)
        except OSError:
            self.close_connection = True
        finally:
            with cls.lock:
                cls.active -= 1

    def reply(self, code, body, headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class EngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.dest = os.path.join(self.dir.name, "f.bin")
        self.addCleanup(self.dir.cleanup)
        Handler.peak = 0

    def check(self):
        with open(self.dest, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).digest(), hashlib.sha256(BLOB).digest())
        self.assertEqual(os.listdir(self.dir.name), ["f.bin"])

    def test_parallel(self):
        engine.Download(self.base + "/ok", self.dest, connections=8).run()
        self.check()
        self.assertGreaterEqual(Handler.peak, 6)

    def test_many_runs_with_splitting(self):
        for _ in range(8):
            engine.Download(self.base + "/fast", self.dest, connections=16).run()
            self.check()
            os.remove(self.dest)

    def test_dropped_connections(self):
        engine.Download(self.base + "/flaky", self.dest, connections=6).run()
        self.check()

    def test_server_connection_limit(self):
        engine.Download(self.base + "/limit", self.dest, connections=8).run()
        self.check()

    def test_no_range_support(self):
        engine.Download(self.base + "/norange", self.dest).run()
        self.check()

    def test_pause_and_resume(self):
        stop = threading.Event()

        def prog(done, size, *a):
            if done > size // 4:
                stop.set()
        with self.assertRaises(Stopped):
            engine.Download(self.base + "/ok", self.dest, connections=4, stop=stop, on_progress=prog).run()
        d = engine.Download(self.base + "/ok", self.dest, connections=8)
        first = []
        d.on_progress = lambda done, *a: first.append(done)
        d.run()
        self.assertGreater(first[0], len(BLOB) // 4)
        self.check()

    def test_expired_link_refreshed(self):
        engine.Download(self.base + "/old", self.dest, refresh=lambda: (self.base + "/ok", {}, [])).run()
        self.check()

    def test_expired_without_refresh(self):
        with self.assertRaises(engine.LinkExpired):
            engine.Download(self.base + "/old", self.dest).run()

    def test_probe(self):
        p = engine.Probe(self.base + "/ok")
        self.assertEqual((p.name, p.size, p.ranges), ("tệp.zip", len(BLOB), True))
        self.assertTrue(extract.is_file(p))
        self.assertFalse(extract.is_file(engine.Probe(self.base + "/page")))


class ExtractTest(unittest.TestCase):
    def test_normalize(self):
        n = extract.normalize
        self.assertIn("id=ABC&export=download", n("https://drive.google.com/file/d/ABC/view?usp=sharing"))
        self.assertEqual(n("https://www.dropbox.com/s/a/b.zip?dl=0"), "https://www.dropbox.com/s/a/b.zip?dl=1")
        self.assertEqual(n("https://www.dropbox.com/scl/fi/a/b?rlkey=k&dl=0"),
                         "https://www.dropbox.com/scl/fi/a/b?rlkey=k&dl=1")
        self.assertEqual(n("youtu.be/abc"), "https://youtu.be/abc")
        self.assertEqual(n("https://github.com/a/b/blob/main/x.zip"), "https://github.com/a/b/raw/main/x.zip")
        for bad in ("file:///C:/x", "javascript:alert(1)", "ftp://a/b"):
            with self.assertRaises(DownloadError):
                n(bad)

    def test_scan_html(self):
        page = r'''<meta property="og:video" content="https://c.com/a.mp4?x=1&amp;y=2">
          <video><source src="/v/b.mp4"></video><script>{"u":"https:\/\/c.com\/m.m3u8?t=1"}</script>'''
        got = extract.scan_html(page, "https://site.com/p/")
        self.assertEqual(got[0], ("https://c.com/m.m3u8?t=1", "hls"))
        self.assertIn(("https://c.com/a.mp4?x=1&y=2", "file"), got)
        self.assertIn(("https://site.com/v/b.mp4", "file"), got)
        one = '<a href="/f/x.zip">tải</a>'
        self.assertEqual(extract.scan_html(one, "https://s.com/"), [("https://s.com/f/x.zip", "file")])
        self.assertEqual(extract.scan_html(one + '<a href="y.rar">', "https://s.com/"), [])

    def test_names_and_cookies(self):
        self.assertEqual(clean_name('a/b:c?.mp4'), "a_b_c_.mp4")
        self.assertEqual(clean_name("con.txt"), "_con.txt")
        self.assertTrue(clean_name("x" * 300 + ".mp4").endswith(".mp4"))
        got = parse_cookies('tt="a b"; Domain=.tiktok.com; Path=/; Secure; Expires=1799999999; q=1=2; Domain=.t.com; Path=/x')
        self.assertEqual([(c["name"], c["value"], c["domain"], c["path"]) for c in got],
                         [("tt", "a b", ".tiktok.com", "/"), ("q", "1=2", ".t.com", "/x")])


FFMPEG = next((p for p in (os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ffmpeg", "ffmpeg.exe"),
                           shutil.which("ffmpeg")) if p and os.path.exists(p)), None)


@unittest.skipUnless(FFMPEG, "cần ffmpeg")
class CompatTest(unittest.TestCase):
    """Video khó phát phải thành H.264 cùng độ phân giải, hoặc giữ nguyên kèm cảnh báo."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        job = jobs.Job(folder=d.name)
        os.makedirs(job.tmp)
        self.task = jobs.Task(None, job)
        old = jobs.tools._cache.get("ffmpeg")
        jobs.tools._cache["ffmpeg"] = FFMPEG
        self.addCleanup(lambda: jobs.tools._cache.__setitem__("ffmpeg", old) if old else jobs.tools._cache.pop("ffmpeg"))

    def make(self, name, *codec):
        path = os.path.join(self.task.j.tmp, name)
        subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=360x640:d=2:r=30", "-f", "lavfi", "-i",
                        "sine=d=2", *codec, path], check=True)
        return path

    def convert(self, path):
        out = self.task.to_h264(path, self.task.check_media(path))
        return out, self.task.check_media(out)

    def test_vp9_opus_to_h264_aac(self):
        out, s = self.convert(self.make("a.webm", "-c:v", "libvpx-vp9", "-cpu-used", "8", "-c:a", "libopus"))
        self.assertTrue(out.endswith(".mp4"))
        self.assertRegex(s, r"Video: h264.*360x640")
        self.assertIn("Audio: aac", s)
        self.assertIn("Duration: 00:00:02", s)

    def test_h264_untouched(self):
        src = self.make("b.mp4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac")
        self.assertEqual(self.convert(src)[0], src)

    def test_each_encoder_or_fallback(self):
        src, all_, ok = self.make("c.webm", "-c:v", "libvpx-vp9", "-cpu-used", "8", "-c:a", "libopus"), jobs.H264, []
        self.addCleanup(setattr, jobs, "H264", all_)
        for enc in all_:
            jobs.H264, self.task.warning = (enc,), ""
            out, s = self.convert(src)
            if out == src:
                self.assertIn("Không chuyển được", self.task.warning)
            else:
                self.assertRegex(s, r"Video: h264.*yuv420p.*360x640")
                ok.append(enc[0])
        self.assertTrue(ok)
        print("encoders:", ok)
        jobs.H264 = (("khong_ton_tai",),)
        self.assertEqual(self.convert(src)[0], src)


if __name__ == "__main__":
    unittest.main()
