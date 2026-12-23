"""Engine tải đa luồng kiểu IDM.

File được chia thành N đoạn tải song song. Luồng nào xong sớm sẽ cắt đôi đoạn còn
lại lớn nhất để tải tiếp, nên các luồng luôn bận đến cuối. Trạng thái được lưu
định kỳ để tạm dừng / tắt máy rồi tải tiếp.
"""
import ctypes
import os
import re
import threading
import time
from collections import deque
from email.message import Message
from urllib.parse import unquote, urlsplit

import requests
from requests.adapters import HTTPAdapter

from .common import UA, DownloadError, Stopped, clean_name, read_json, write_json

CHUNK = 128 * 1024
MIN_SPLIT = 1024 * 1024
MAX_FAILS = 7
TIMEOUT = (15, 30)


class LinkExpired(DownloadError):
    """Máy chủ từ chối link (401/403/404/410); cần lấy link mới."""


class RangeIgnored(Exception):
    pass


def make_session(headers=None, cookies=None):
    s = requests.Session()
    s.mount("http://", HTTPAdapter(pool_maxsize=2))
    s.mount("https://", HTTPAdapter(pool_maxsize=2))
    s.headers.update({"User-Agent": UA, "Accept": "*/*"})
    s.headers.update({k: v for k, v in (headers or {}).items() if k.lower() != "range"})
    # Nén sẽ làm sai vị trí byte
    s.headers["Accept-Encoding"] = "identity"
    for c in cookies or ():
        s.cookies.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
    return s


def filename_from(resp):
    cd = resp.headers.get("Content-Disposition")
    if cd:
        # requests giải mã header bằng latin-1, nhiều máy chủ lại gửi UTF-8 thô
        try:
            cd = cd.encode("latin-1").decode("utf-8")
        except UnicodeError:
            pass
        m = re.search(r"filename\*\s*=\s*([\w-]*)'[^']*'([^;]+)", cd, re.I)
        if m:
            try:
                return clean_name(unquote(m[2].strip(' "'), encoding=m[1] or "utf-8"))
            except LookupError:
                pass
        msg = Message()
        msg["Content-Disposition"] = cd
        name = msg.get_filename()
        if name:
            return clean_name(unquote(name))
    return clean_name(unquote(urlsplit(resp.url).path.rstrip("/").rsplit("/", 1)[-1]))


class Probe:
    """Hỏi thông tin link bằng GET 1 byte (nhiều máy chủ xử lý sai HEAD)."""

    def __init__(self, url, headers=None, cookies=None):
        with make_session(headers, cookies) as s:
            with s.get(url, headers={"Range": "bytes=0-0"}, stream=True, timeout=TIMEOUT) as r:
                self.status = r.status_code
                self.url = r.url
                self.type = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
                self.attachment = "attachment" in r.headers.get("Content-Disposition", "").lower()
                self.name = filename_from(r)
                self.tag = r.headers.get("ETag") or r.headers.get("Last-Modified") or ""
                m = re.match(r"bytes 0-0/(\d+)", r.headers.get("Content-Range", ""))
                self.ranges = r.status_code == 206 and bool(m)
                n = r.headers.get("Content-Length", "")
                self.size = int(m[1]) if m else int(n) if n.isdigit() and r.status_code == 200 else None
        self.ok = self.status in (200, 206) or (self.status == 416)


def _make_sparse(f):
    """Tránh Windows ghi đầy số 0 khi các luồng ghi vào giữa/cuối file lớn."""
    if os.name != "nt":
        return
    import msvcrt
    fn = ctypes.WinDLL("kernel32").DeviceIoControl
    fn.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                   ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p]
    n = ctypes.c_ulong()
    fn(msvcrt.get_osfhandle(f.fileno()), 0x900C4, None, 0, None, 0, ctypes.byref(n), None)


class Segment:
    __slots__ = ("start", "pos", "end", "busy")

    def __init__(self, start, pos, end):  # end không bao gồm
        self.start, self.pos, self.end, self.busy = start, pos, end, False

    @property
    def left(self):
        return self.end - self.pos


class SpeedMeter:
    def __init__(self, window=4.0):
        self.window, self.samples = window, deque()

    def update(self, done):
        now = time.monotonic()
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.window:
            self.samples.popleft()
        t0, d0 = self.samples[0]
        return max(0, (done - d0) / (now - t0)) if now - t0 > 0.2 else 0


class Download:
    """Tải một URL về `dest`. refresh() trả về (url, headers, cookies) mới khi link hết hạn."""

    def __init__(self, url, dest, headers=None, cookies=None, connections=8,
                 stop=None, refresh=None, on_progress=None):
        self.url, self.dest = url, dest
        self.headers, self.cookies = headers or {}, cookies or []
        self.connections = max(1, min(32, connections))
        self.stop = stop or threading.Event()
        self.refresh = refresh
        self.on_progress = on_progress or (lambda *a: None)
        self.part, self.state = dest + ".part", dest + ".state"
        self.lock = threading.Lock()
        self.segments, self.size, self.done = [], None, 0

    def run(self):
        if os.path.exists(self.dest):
            return self.dest
        refreshes = 0
        while True:
            before = self.done
            try:
                self._attempt()
                break
            except LinkExpired:
                # Có tiến triển thì cho làm mới tiếp, không thì tối đa 2 lần
                refreshes = 1 if self.done > before else refreshes + 1
                if not self.refresh or refreshes > 2:
                    raise
                self.url, self.headers, self.cookies = self.refresh()
        os.replace(self.part, self.dest)
        if os.path.exists(self.state):
            os.remove(self.state)
        return self.dest

    def _attempt(self):
        try:
            p = Probe(self.url, self.headers, self.cookies)
        except requests.RequestException as e:
            raise DownloadError(f"Không kết nối được máy chủ: {type(e).__name__}") from e
        if p.status in (401, 403, 404, 410):
            raise LinkExpired(f"Máy chủ từ chối link (HTTP {p.status})")
        if not p.ok:
            raise DownloadError(f"Máy chủ trả lỗi HTTP {p.status}")
        self.size = p.size
        if p.ranges and p.size:
            try:
                return self._multi(p)
            except RangeIgnored:
                pass
        self._single()

    # ---- đa luồng ----
    def _multi(self, p):
        st = read_json(self.state, {})
        if (os.path.exists(self.part) and st.get("size") == p.size
                and (st.get("tag") == p.tag or not st.get("tag") or not p.tag)):
            self.segments = [Segment(*x) for x in st["segments"]]
        else:
            n = max(1, min(self.connections, p.size // MIN_SPLIT))
            step = p.size // n
            self.segments = [Segment(i * step, i * step, p.size if i == n - 1 else (i + 1) * step)
                             for i in range(n)]
            with open(self.part, "wb") as f:
                _make_sparse(f)
                f.truncate(p.size)
        self.tag, self.target = p.tag, p.url
        # YouTube bóp băng thông với request quá dài
        self.max_request = (10 if "googlevideo.com" in p.url else 256) * 1024 * 1024
        self.error, self.abort = None, threading.Event()
        self.done = sum(s.pos - s.start for s in self.segments)
        self.active = self.connections
        workers = [threading.Thread(target=self._worker, daemon=True) for _ in range(self.connections)]
        for w in workers:
            w.start()
        meter, last_save = SpeedMeter(), 0
        while any(w.is_alive() for w in workers):
            workers[0].join(0.25) if workers[0].is_alive() else time.sleep(0.25)
            self.on_progress(self.done, self.size, meter.update(self.done), self.snapshot())
            if time.monotonic() - last_save > 1:
                self._save()
                last_save = time.monotonic()
        self._save()
        self.on_progress(self.done, self.size, 0, self.snapshot())
        if self.stop.is_set():
            raise Stopped
        if self.error:
            raise self.error
        if any(s.left > 0 for s in self.segments):
            raise DownloadError("Tải chưa đủ dữ liệu, hãy bấm Tiếp tục")

    def snapshot(self):
        with self.lock:
            return [(s.start, s.pos, s.end, s.busy) for s in self.segments]

    def _save(self):
        with self.lock:
            data = {"size": self.size, "tag": self.tag,
                    "segments": [(s.start, s.pos, s.end) for s in self.segments]}
        write_json(self.state, data)

    def _take(self):
        with self.lock:
            idle = [s for s in self.segments if not s.busy and s.left > 0]
            if idle:
                seg = max(idle, key=lambda s: s.left)
            else:
                big = max(self.segments, key=lambda s: s.left)
                if big.left < 2 * MIN_SPLIT:
                    self.active -= 1
                    return None
                mid = big.pos + big.left // 2
                seg = Segment(mid, mid, big.end)
                big.end = mid
                self.segments.append(seg)
                self.segments.sort(key=lambda s: s.start)
            seg.busy = True
            return seg

    def _worker(self):
        fails = 0
        try:
            with make_session(self.headers, self.cookies) as session, open(self.part, "r+b", buffering=0) as f:
                while not self._halted():
                    seg = self._take()
                    if seg is None:
                        return
                    start = seg.pos
                    try:
                        while seg.left > 0 and not self._halted():
                            self._fetch(session, f, seg)
                        fails = 0
                    except (requests.RequestException, OSError, DownloadError) as e:
                        if isinstance(e, OSError) and not isinstance(e, requests.RequestException):
                            raise  # lỗi ổ đĩa, thử lại vô ích
                        fails = 1 if seg.pos > start else fails + 1
                        with self.lock:
                            others = self.active > 1
                            refused = isinstance(e, DownloadError)
                            # Máy chủ giới hạn số kết nối: bớt luồng, luồng khác tải nốt phần này
                            if others and (refused or fails >= MAX_FAILS):
                                # Giảm active ngay trong khoá để luôn còn ít nhất một luồng ở lại
                                self.active -= 1
                                return
                        if isinstance(e, LinkExpired) or fails >= MAX_FAILS:
                            raise
                        self.abort.wait(min(2 ** fails * 0.5, 15))
                    finally:
                        with self.lock:
                            seg.busy = False
        except Exception as e:
            if isinstance(e, requests.RequestException):
                e = DownloadError(f"Mất kết nối khi đang tải ({type(e).__name__})")
            elif isinstance(e, OSError):
                e = DownloadError(f"Lỗi ghi file: {e.strerror or e}")
            self.error = e
            self.abort.set()

    def _halted(self):
        return self.stop.is_set() or self.abort.is_set()

    def _fetch(self, session, f, seg):
        begin = seg.pos
        last = min(seg.end, begin + self.max_request) - 1
        with session.get(self.target, headers={"Range": f"bytes={begin}-{last}"},
                         stream=True, timeout=TIMEOUT) as r:
            if r.status_code in (401, 403, 404, 410):
                raise LinkExpired(f"Máy chủ từ chối link (HTTP {r.status_code})")
            if r.status_code == 200:
                raise RangeIgnored
            if r.status_code != 206:
                raise DownloadError(f"Máy chủ trả lỗi HTTP {r.status_code}")
            m = re.match(r"bytes (\d+)-\d+/(\d+|\*)", r.headers.get("Content-Range", ""))
            if not m or int(m[1]) != begin or m[2] not in ("*", str(self.size)):
                raise LinkExpired("File trên máy chủ đã thay đổi")
            f.seek(begin)
            for data in r.iter_content(CHUNK):
                if self._halted():
                    return
                with self.lock:  # đoạn này có thể vừa bị luồng khác cắt bớt
                    data = data[:max(0, seg.end - seg.pos)]
                if data:
                    view = memoryview(data)
                    while view:
                        view = view[f.write(view):]
                    with self.lock:
                        # Bị cắt trong lúc đang ghi: phần thừa thuộc đoạn khác
                        n = min(len(data), max(0, seg.end - seg.pos))
                        seg.pos += n
                        self.done += n
                if seg.left <= 0:
                    return
            if seg.pos == begin:
                raise requests.ConnectionError("empty response")

    # ---- một luồng (máy chủ không hỗ trợ Range) ----
    def _single(self):
        if os.path.exists(self.state):
            os.remove(self.state)
        for attempt in range(4):
            try:
                self.done, meter, shown = 0, SpeedMeter(), 0
                with make_session(self.headers, self.cookies) as s, \
                        s.get(self.url, stream=True, timeout=TIMEOUT) as r, open(self.part, "wb") as f:
                    if r.status_code in (401, 403, 404, 410):
                        raise LinkExpired(f"Máy chủ từ chối link (HTTP {r.status_code})")
                    if r.status_code != 200:
                        raise DownloadError(f"Máy chủ trả lỗi HTTP {r.status_code}")
                    n = r.headers.get("Content-Length", "")
                    self.size = int(n) if n.isdigit() else None
                    encoded = r.headers.get("Content-Encoding", "identity") != "identity"
                    for data in r.iter_content(CHUNK):
                        if self.stop.is_set():
                            raise Stopped
                        f.write(data)
                        self.done += len(data)
                        if time.monotonic() - shown > 0.25:
                            shown = time.monotonic()
                            self.on_progress(self.done, self.size, meter.update(self.done),
                                             [(0, self.done, self.size or self.done, True)])
                if self.size and not encoded and self.done != self.size:
                    raise requests.ConnectionError("incomplete")
                return
            except requests.RequestException as e:
                if attempt == 3:
                    raise DownloadError(f"Mất kết nối khi đang tải ({type(e).__name__})") from e
                if self.stop.wait(2 ** attempt):
                    raise Stopped from e
