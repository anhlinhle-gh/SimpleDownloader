"""Dùng Chrome/Edge có sẵn trên máy qua DevTools Protocol.

- login(): mở cửa sổ riêng để người dùng tự đăng nhập, lưu cookie của cửa sổ đó.
- sniff(): mở trang trong trình duyệt ẩn và bắt link video mà trang tự tải.
"""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

import websocket

from .common import COOKIES, DATA, NO_WINDOW, DownloadError, Stopped

_login_lock, _sniff_lock = threading.Lock(), threading.Semaphore(2)


def find_browser():
    roots = [os.environ.get(k, "") for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    for rel in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
        for root in roots:
            p = os.path.join(root, rel)
            if root and os.path.isfile(p):
                return p
    raise DownloadError("Không tìm thấy Chrome hoặc Edge trên máy")


class CDP:
    def __init__(self, profile, *args, url="about:blank"):
        os.makedirs(profile, exist_ok=True)
        port_file = os.path.join(profile, "DevToolsActivePort")
        if os.path.exists(port_file):
            os.remove(port_file)
        self.proc = subprocess.Popen(
            [find_browser(), f"--user-data-dir={profile}", "--remote-debugging-port=0", "--no-first-run",
             "--no-default-browser-check", *args, url], creationflags=NO_WINDOW)
        self.id, self.events, self.ws = 0, [], None
        try:
            for _ in range(100):
                try:
                    with open(port_file) as f:
                        port, path = f.read().split()
                    break
                except (OSError, ValueError):
                    time.sleep(0.15)
            else:
                raise DownloadError("Không khởi động được trình duyệt")
            self.ws = websocket.create_connection(f"ws://127.0.0.1:{port}{path}", timeout=10,
                                                  suppress_origin=True)
        except BaseException:
            self.close()
            raise

    def send(self, method, params=None, session=None):
        self.id += 1
        msg = {"id": self.id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.ws.send(json.dumps(msg))
        return self.id

    def call(self, method, params=None, session=None, timeout=10):
        i, end = self.send(method, params, session), time.monotonic() + timeout
        while time.monotonic() < end:
            msg = self.recv(end - time.monotonic())
            if msg and msg.get("id") == i:
                return msg.get("result", {})
            if msg:
                self.events.append(msg)
        raise DownloadError("Trình duyệt không phản hồi")

    def recv(self, timeout):
        self.ws.settimeout(max(0.05, timeout))
        try:
            return json.loads(self.ws.recv())
        except websocket.WebSocketTimeoutException:
            return None

    def close(self):
        try:
            if self.ws:
                self.send("Browser.close")
                self.ws.close()
            self.proc.wait(5)
        except Exception:
            self.proc.kill()


def login(url):
    """Chặn đến khi người dùng đóng cửa sổ; trả về số cookie đã lưu."""
    if not _login_lock.acquire(blocking=False):
        raise DownloadError("Cửa sổ đăng nhập đang mở")
    try:
        b, count = CDP(os.path.join(DATA, "login-profile"), "--new-window", url=url), 0
        try:
            while True:
                cookies = b.call("Storage.getCookies").get("cookies", [])
                b.events.clear()
                if cookies:
                    save_cookies(cookies)
                    count = len(cookies)
                # Đóng tab cuối cùng là coi như xong
                pages = b.call("Target.getTargets").get("targetInfos", [])
                if not any(t["type"] == "page" for t in pages):
                    return count
                time.sleep(1.5)
        except (websocket.WebSocketException, OSError):
            return count  # người dùng đã đóng trình duyệt
        finally:
            b.close()
    finally:
        _login_lock.release()


def forget_login():
    if not _login_lock.acquire(blocking=False):
        raise DownloadError("Hãy đóng cửa sổ đăng nhập trước")
    try:
        if os.path.exists(COOKIES):
            os.remove(COOKIES)
        profile = os.path.join(DATA, "login-profile")
        if os.path.isdir(profile):
            shutil.rmtree(profile)
    finally:
        _login_lock.release()


def save_cookies(cookies, path=COOKIES):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Netscape HTTP Cookie File\n")
        for c in cookies:
            if any(ch in c["name"] + c["value"] for ch in "\t\r\n"):
                continue
            exp = int(c.get("expires", 0))
            f.write("\t".join([
                ("#HttpOnly_" if c.get("httpOnly") else "") + c["domain"],
                "TRUE" if c["domain"].startswith(".") else "FALSE", c.get("path", "/"),
                "TRUE" if c.get("secure") else "FALSE", str(max(0, exp)), c["name"], c["value"]]) + "\n")
    os.replace(tmp, path)


def load_cookies(url, path=COOKIES):
    """Chỉ lấy cookie thuộc tên miền của url, để không gửi nhầm sang trang khác."""
    host, out = (urlsplit(url).hostname or "").lower(), []
    aliases = {"youtu.be": "www.youtube.com", "fb.watch": "www.facebook.com", "twitter.com": "x.com"}
    host = aliases.get(host, host)
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        http_only = line.startswith("#HttpOnly_")
        p = line.removeprefix("#HttpOnly_").split("\t")
        if len(p) != 7:
            continue
        d = p[0].lstrip(".").lower()
        # www.facebook.com và m.facebook.com dùng chung cookie .facebook.com
        if host == d or host.endswith("." + d):
            out.append({"domain": p[0], "path": p[2], "secure": p[3] == "TRUE", "expires": int(p[4]),
                        "name": p[5], "value": p[6], "httpOnly": http_only})
    return out


PLAY_JS = """(() => { for (const v of document.querySelectorAll('video,audio')) { v.muted = true; v.play().catch(()=>{}); }
for (const s of ['.vjs-big-play-button','.jw-icon-display','.plyr__control--overlaid','[class*=play-button]',
'[class*=playBtn]','[class*=btn-play]','button[aria-label*=play i]','button[title*=play i]'])
{ const e = document.querySelector(s); if (e) { e.click(); break; } } })()"""

MANIFESTS = {"application/vnd.apple.mpegurl": "hls", "application/x-mpegurl": "hls", "audio/mpegurl": "hls",
             "audio/x-mpegurl": "hls", "application/dash+xml": "dash"}


def media_kind(url, mime):
    path = urlsplit(url).path.lower()
    if mime in MANIFESTS or path.endswith(".m3u8"):
        return MANIFESTS.get(mime, "hls")
    if path.endswith(".mpd"):
        return "dash"
    # .ts/.m4s chỉ là mảnh của một luồng, tải riêng không có ích
    if mime.startswith(("video/", "audio/")) and not path.endswith((".ts", ".m4s", ".aac")) and mime != "video/mp2t":
        return "file"
    return None


def sniff(url, stop, seconds=35):
    """Trả về (tiêu đề, [{url, kind, headers, size}]) theo thứ tự tốt nhất trước."""
    while not _sniff_lock.acquire(timeout=0.3):
        if stop.is_set():
            raise Stopped
    profile = tempfile.mkdtemp(prefix="sdl-sniff-")
    b = None
    try:
        b = CDP(profile, "--headless=new", "--mute-audio", "--autoplay-policy=no-user-gesture-required",
                "--window-size=1280,800")
        ua = b.call("Browser.getVersion").get("userAgent", "").replace("HeadlessChrome", "Chrome")
        cookies = load_cookies(url)
        if cookies:
            b.call("Storage.setCookies", {"cookies": [
                {k: v for k, v in c.items() if k != "expires" or v > 0} for c in cookies]})
        target = b.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        page = b.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]

        def prepare(sess):
            b.send("Network.enable", session=sess)
            b.send("Network.setUserAgentOverride", {"userAgent": ua}, sess)
            b.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False,
                                            "flatten": True}, sess)
        prepare(page)
        b.send("Page.navigate", {"url": url}, page)
        sessions, reqs, found = [page], {}, {}
        begin = time.monotonic()
        next_play, deadline = begin + 3, begin + seconds
        while time.monotonic() < deadline:
            if stop.is_set():
                raise Stopped
            msg = b.events.pop(0) if b.events else b.recv(0.4)
            if time.monotonic() > next_play:
                for s in sessions:
                    b.send("Runtime.evaluate", {"expression": PLAY_JS, "userGesture": True}, s)
                next_play += 5
            if not msg:
                continue
            m, p, sess = msg.get("method"), msg.get("params", {}), msg.get("sessionId")
            if m == "Target.attachedToTarget" and p["targetInfo"]["type"] == "iframe":
                sessions.append(p["sessionId"])
                prepare(p["sessionId"])
            elif m == "Network.requestWillBeSent":
                reqs[sess, p["requestId"]] = p["request"].get("headers", {})
            elif m == "Network.responseReceived":
                r = p["response"]
                kind = media_kind(r["url"], r.get("mimeType", "").lower())
                if not kind or not r["url"].startswith("http") or r.get("status", 0) >= 400:
                    continue
                h = {k.lower(): v for k, v in r.get("headers", {}).items()}
                total = h.get("content-range", "").rsplit("/", 1)[-1] or h.get("content-length", "")
                size = int(total) if total.isdigit() else 0
                src = {k.title(): v for k, v in reqs.get((sess, p["requestId"]), {}).items()}
                headers = {k: src[k] for k in ("Referer", "Origin") if k in src}
                headers.setdefault("Referer", url)
                headers["User-Agent"] = ua
                if r["url"] not in found:
                    found[r["url"]] = {"url": r["url"], "kind": kind, "headers": headers, "size": size}
                    # Đợi thêm một chút phòng khi link đầu chỉ là quảng cáo/bản xem trước
                    deadline = min(deadline, time.monotonic() + 6)
        title = b.call("Runtime.evaluate", {"expression": "document.title"}, page).get("result", {}).get("value")
        # Manifest đầu tiên thường là master playlist; file thì lấy file lớn nhất
        items = sorted(found.values(), key=lambda x: (x["kind"] == "file", -x["size"] if x["kind"] == "file" else 0))
        return title or "", [x for x in items if x["kind"] != "file" or not 0 < x["size"] < 50_000]
    except (websocket.WebSocketException, OSError, KeyError) as e:
        raise DownloadError(f"Trình duyệt ẩn gặp lỗi: {type(e).__name__}") from e
    finally:
        if b:
            b.close()
        # Chrome còn giữ file thêm một lúc sau khi nhận lệnh đóng
        for _ in range(20):
            shutil.rmtree(profile, ignore_errors=True)
            if not os.path.exists(profile):
                break
            time.sleep(0.25)
        _sniff_lock.release()
