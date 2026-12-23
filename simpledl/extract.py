"""Biến một đường dẫn bất kỳ thành thứ tải được.

Thứ tự: file trực tiếp -> yt-dlp (hơn 1000 trang) -> đọc mã HTML -> trình duyệt ẩn.
"""
import html
import json
import os
import re
import subprocess
import tempfile
import threading
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from . import browser, tools
from .common import NO_WINDOW, UA, DownloadError, Stopped
from .engine import Probe, make_session

# Các trang mà link luôn là bài đăng/trang xem, không cần dò file trực tiếp
VIDEO_SITES = ("youtube.com", "youtu.be", "facebook.com", "fb.watch", "tiktok.com", "instagram.com",
               "x.com", "twitter.com", "vimeo.com", "dailymotion.com", "twitch.tv", "bilibili.com",
               "reddit.com", "threads.net", "threads.com", "soundcloud.com")
FILE_EXT = r"zip|rar|7z|exe|msi|iso|pdf|docx?|xlsx?|pptx?|apk|dmg|mp3|m4a|flac|wav|mp4|mkv|webm|mov|avi|torrent"

FORMATS = {
    "best": ["-f", "bv*+ba/b", "-S", "res,fps,vcodec:h264,acodec:aac"],
    "mp3": ["-f", "ba/b"],
    "m4a": ["-f", "ba[ext=m4a]/ba/b"],
}
for _h in (2160, 1440, 1080, 720, 480, 360):
    FORMATS[str(_h)] = ["-f", "bv*+ba/b", "-S", f"res:{_h},fps,vcodec:h264,acodec:aac"]


def host_in(url, sites):
    h = (urlsplit(url).hostname or "").lower()
    return any(h == s or h.endswith("." + s) for s in sites)


def normalize(url):
    """Đổi link xem của các dịch vụ lưu trữ thành link tải."""
    url = url.strip().strip("<>\"'")
    if not re.match(r"[a-z][a-z0-9+.-]*:", url, re.I) or re.match(r"[\w.-]+:\d+(/|$)", url):
        url = "https://" + url
    u = urlsplit(url)
    if u.scheme.lower() not in ("http", "https") or not u.hostname:
        raise DownloadError("Chỉ hỗ trợ đường dẫn http/https")
    host = u.hostname.lower()
    if host in ("drive.google.com", "docs.google.com", "drive.usercontent.google.com"):
        if "/folders/" in u.path:
            raise DownloadError("Đây là thư mục Google Drive. Hãy mở và chép link từng file.")
        m = re.search(r"/file/d/([\w-]+)", u.path)
        fid = m[1] if m else parse_qs(u.query).get("id", [""])[0]
        if fid:
            return f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
        m = re.match(r"/(document|spreadsheets|presentation)/d/([\w-]+)", u.path)
        if m:
            ext = {"document": "docx", "spreadsheets": "xlsx", "presentation": "pptx"}[m[1]]
            tail = f"export/{ext}" if m[1] == "presentation" else f"export?format={ext}"
            return f"https://docs.google.com/{m[1]}/d/{m[2]}/{tail}"
    if host in ("www.dropbox.com", "dropbox.com"):
        q = re.sub(r"(^|&)dl=\d", "", u.query).strip("&")
        return f"https://www.dropbox.com{u.path}?{q + '&' if q else ''}dl=1"
    if host == "github.com" and re.match(r"/[^/]+/[^/]+/blob/", u.path):
        return url.replace("/blob/", "/raw/", 1)
    return url


# ---------- yt-dlp ----------
class YtDlp:
    def __init__(self, stop, notify=lambda m: None):
        self.stop, self.notify = stop, notify

    def run(self, args, url=None, cookies_for=None, on_line=None):
        """Trả về (mã thoát, stdout, stderr). Dừng ngay khi stop được bật."""
        cmd = [tools.ytdlp(self.notify), "--ignore-config", "--encoding", "utf-8", "--no-playlist",
               "--js-runtimes", tools.js_runtime(self.notify), "--ffmpeg-location", tools.ffmpeg(self.notify),
               "--socket-timeout", "20", "--retries", "5", "--extractor-args", "generic:impersonate", *args]
        jar = None
        cookies = browser.load_cookies(cookies_for) if cookies_for else []
        if cookies:
            # yt-dlp ghi đè file cookie khi thoát, nên đưa cho nó một bản tạm
            fd, jar = tempfile.mkstemp(prefix="sdl-", suffix=".txt")
            os.close(fd)
            browser.save_cookies(cookies, jar)
            cmd += ["--cookies", jar]
        if url:
            cmd += ["--", url]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
            out, err = [], []

            def read(pipe, sink, cb):
                for line in pipe:
                    if not (cb and cb(line)):
                        sink.append(line)
            threads = [threading.Thread(target=read, args=a, daemon=True)
                       for a in ((proc.stdout, out, on_line), (proc.stderr, err, None))]
            for t in threads:
                t.start()
            while proc.poll() is None:
                if self.stop.wait(0.15):
                    # /T: dừng cả ffmpeg con do yt-dlp này mở
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   capture_output=True, creationflags=NO_WINDOW)
                    proc.wait()
                    raise Stopped
            for t in threads:
                t.join(5)
            return proc.returncode, "".join(out), "".join(err)
        finally:
            if jar and os.path.exists(jar):
                os.remove(jar)

    def info(self, url, quality, item=None, headers=None, use_cookies=False):
        args = ["-J", "--flat-playlist", *FORMATS[quality]]
        if item:
            args += ["--playlist-items", str(item)]
        for k, v in (headers or {}).items():
            args += ["--add-headers", f"{k}:{v}"]
        code, out, err = self.run(args, url, url if use_cookies else None)
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if not data or (data.get("_type") == "playlist" and not data.get("entries")):
            raise DownloadError(explain(err))
        return data


def explain(err):
    """Rút lỗi yt-dlp thành câu dễ hiểu."""
    lines = [ln for ln in err.splitlines() if ln.startswith("ERROR")]
    msg = lines[-1][6:].strip() if lines else "Không tìm thấy video trong đường dẫn này"
    msg = re.split(r"; please report this|\. Use --cookies|, use --cookies|, then use --cookies", msg)[0]
    low = (lines[-1] if lines else msg).lower()
    for keys, text in (
        (("drm",), "Nội dung có bảo vệ bản quyền DRM, không tải được"),
        (("not a bot",), "YouTube nghi ngờ truy cập tự động. Bấm 'Đăng nhập trang web' rồi thử lại"),
        (("ip address is blocked",), "Bài đã bị xoá, để riêng tư, hoặc trang chặn mạng của bạn"),
        (("no video could be found", "no video in this"), "Bài đăng này không có video"),
        (("no video found",), "Bài không có video, đã bị xoá, hoặc phải đăng nhập mới xem được"),
        (("private",), "Nội dung riêng tư: cần đăng nhập tài khoản có quyền xem"),
        (("log in", "login", "logged in", "sign in", "cookies", "logged-in", "empty media response", "registered users"),
         "Trang yêu cầu đăng nhập. Bấm 'Đăng nhập trang web' rồi thử lại"),
        (("not available in your country", "geo"), "Nội dung bị chặn ở quốc gia của bạn"),
        (("429", "rate-limit", "rate limit"), "Trang đang giới hạn truy cập, hãy thử lại sau ít phút"),
        (("unsupported url",), "Không tìm thấy video hay file trong trang này"),
        (("unavailable", "removed", "does not exist"), "Nội dung không tồn tại hoặc đã bị xoá"),
    ):
        if any(k in low for k in keys):
            return f"{text}  [{msg[:160]}]"
    return msg[:300]


# ---------- đọc HTML ----------
def scan_html(text, base):
    """Tìm link media/file trong mã nguồn trang: [(url, kind)]."""
    found = []
    flat = html.unescape(text).replace("\\/", "/").replace("\\u0026", "&").replace("\\u002F", "/")

    def add(u):
        u = urljoin(base, u.strip())
        path = urlsplit(u).path.lower()
        kind = "hls" if path.endswith(".m3u8") else "dash" if path.endswith(".mpd") else "file"
        if u.startswith("http") and (u, kind) not in found:
            found.append((u, kind))
    for tag in re.findall(r"<meta\b[^>]*>", text, re.I):
        if re.search(r"og:video|twitter:player:stream|og:audio", tag, re.I):
            m = re.search(r'content\s*=\s*["\']([^"\']+)', tag, re.I)
            if m and re.search(r"\.(mp4|m3u8|webm|mp3|mov)\b", m[1], re.I):
                add(html.unescape(m[1]))
    for m in re.finditer(r'<(?:video|source|audio)\b[^>]*?\ssrc\s*=\s*["\']([^"\']+)', text, re.I):
        if not m[1].startswith(("blob:", "data:")):
            add(html.unescape(m[1]))
    for m in re.finditer(r'https?://[^\s"\'<>\\]+?\.(?:m3u8|mpd|mp4)(?:\?[^\s"\'<>\\]*)?', flat, re.I):
        add(m[0])
    if not found:
        links = {urljoin(base, html.unescape(m[1])) for m in re.finditer(
            rf'<a\b[^>]*?\shref\s*=\s*["\']([^"\']+?\.(?:{FILE_EXT})(?:\?[^"\']*)?)["\']', text, re.I)}
        button = re.search(r'<a\b[^>]*\bid="downloadButton"[^>]*>', text)
        href = re.search(r'\shref="(https?://[^"]+)"', button[0]) if button else None
        if href:
            add(html.unescape(href[1]))
        elif len(links) == 1:  # nhiều file thì không đoán bừa
            add(links.pop())
    return sorted(found, key=lambda x: x[1] == "file")


# ---------- tổng hợp ----------
def direct(probe, headers=None):
    return {"type": "file", "url": probe.url, "name": probe.name, "size": probe.size,
            "mime": probe.type, "headers": headers or {}}


def is_file(p):
    if not p.ok or is_manifest(p):
        return False
    if not p.type:
        return bool(re.search(rf"\.({FILE_EXT})$", p.name, re.I))
    return p.attachment or p.type not in ("text/html", "application/xhtml+xml")


def is_manifest(p):
    return p.type in browser.MANIFESTS or urlsplit(p.url).path.lower().endswith((".m3u8", ".mpd"))


def resolve(url, quality, stop, notify, item=None):
    """Trả về {'type': 'file', ...} hoặc {'type': 'media', 'info': <json yt-dlp>}."""
    url = normalize(url)
    if not host_in(url, VIDEO_SITES):
        notify("Đang kiểm tra link...")
        try:
            p = Probe(url)
            if is_file(p):
                return direct(p)
            if p.status in (404, 410):
                raise DownloadError(f"Đường dẫn không tồn tại (HTTP {p.status})")
            if host_in(url, ("drive.usercontent.google.com",)):
                raise DownloadError("Google Drive không cho tải: file riêng tư hoặc đã vượt lượt tải trong ngày")
        except requests.RequestException:
            pass  # có thể trang chặn client lạ, yt-dlp giả lập trình duyệt được
    if stop.is_set():
        raise Stopped

    yt = YtDlp(stop, notify)
    have = bool(browser.load_cookies(url))
    # YouTube: dùng tài khoản khi không cần dễ bị giới hạn, nên thử ẩn danh trước
    order = [False, True] if host_in(url, ("youtube.com", "youtu.be")) else [True, False]
    error = None
    for use in order if have else [False]:
        notify("Đang phân tích trang...")
        try:
            return {"type": "media", "info": yt.info(url, quality, item, use_cookies=use), "cookies": use}
        except DownloadError as e:
            error = error or e
    # Mạng xã hội: trang lỗi hay chứa video gợi ý khác, dò tiếp dễ tải nhầm
    if "DRM" in str(error) or (host_in(url, VIDEO_SITES) and not host_in(url, ("vimeo.com",))):
        raise error

    notify("Đang dò video trong trang...")
    title, cands = "", []
    try:
        with make_session({"User-Agent": UA}) as s, s.get(url, timeout=(15, 20), stream=True) as r:
            raw = r.raw.read(5_000_000, decode_content=True)
            text = raw.decode(r.encoding if r.encoding and r.encoding != "ISO-8859-1" else "utf-8", "replace")
            m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            title = html.unescape(m[1]).strip() if m else ""
            cands = [{"url": u, "kind": k, "headers": {"Referer": r.url}} for u, k in scan_html(text, r.url)]
    except Exception:
        pass
    got = _first_working(cands[:6], title, quality, yt, stop)
    if got:
        return got
    notify("Đang mở trang bằng trình duyệt ẩn...")
    try:
        title, cands = browser.sniff(url, stop)
    except DownloadError:
        raise error from None
    got = _first_working(cands[:6], title, quality, yt, stop)
    if got:
        return got
    raise error


def _first_working(cands, title, quality, yt, stop):
    for c in cands:
        if stop.is_set():
            raise Stopped
        try:
            if c["kind"] == "file":
                p = Probe(c["url"], c["headers"])
                if is_file(p) and not is_fragment(p, c["headers"]):
                    d = direct(p, c["headers"])
                    if title and p.type.startswith(("video/", "audio/")):
                        d["name"] = title + (os.path.splitext(p.name)[1] or ".mp4")
                    return d
            else:
                info = yt.info(c["url"], quality, headers=c["headers"])
                info["title"] = title or info.get("title")
                return {"type": "media", "info": info, "cookies": False}
        except requests.RequestException:
            continue
        except DownloadError as e:
            if "DRM" in str(e):
                raise  # các file còn lại chỉ là mảnh của chính luồng được bảo vệ này
    return None


def is_fragment(p, headers):
    """Mảnh DASH/HLS bắt đầu bằng sidx/styp/moof, không phát được khi đứng riêng."""
    if p.type not in ("video/mp4", "audio/mp4"):
        return False
    with make_session(headers) as s, s.get(p.url, headers={"Range": "bytes=0-15"}, stream=True, timeout=15) as r:
        return r.raw.read(16)[4:8] in (b"sidx", b"styp", b"moof")
