"""Hàng đợi tải: mỗi Job là một dòng trong danh sách."""
import ctypes
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import uuid

from . import extract, tools
from .common import DATA, NO_WINDOW, DownloadError, Stopped, clean_name, place_file, read_json, write_json
from .engine import Download, LinkExpired

JOBS_FILE = os.path.join(DATA, "jobs.json")
WAIT, RUN, DONE, PAUSED, ERROR = "Chờ", "Đang tải", "Hoàn tất", "Tạm dừng", "Lỗi"
SAVED = ("id", "url", "folder", "quality", "subs", "embed", "compat", "item", "title", "status", "done", "size",
         "file", "message", "connections")
MAX_ENTRIES = 200
# Nhiều điện thoại, TV và trình phát không đọc được các kiểu nén này: chỉ nghe tiếng, không thấy hình
HARD_TO_PLAY = ("av1", "vp9", "vp8", "hevc")
# Thử lần lượt; bản ffmpeg ứng dụng tự tải không có libx264 nên cuối cùng dùng bộ mã hoá của Windows
H264 = (("h264_nvenc", "-preset", "p5", "-cq", "27", "-b:v", "0"), ("h264_qsv", "-global_quality", "23"),
        ("h264_amf", "-rc", "cqp", "-qp_i", "22", "-qp_p", "24"), ("libx264", "-preset", "veryfast", "-crf", "21"),
        ("h264_mf", "-rate_control", "quality", "-quality", "75"))
_convert_lock = threading.Lock()  # mỗi lúc một video để không quá tải máy


class Job:
    def __init__(self, **kw):
        self.id = uuid.uuid4().hex[:12]
        self.url = self.folder = self.title = self.file = self.message = ""
        self.quality, self.subs, self.embed, self.item = "best", False, False, None
        self.status, self.done, self.size, self.connections = WAIT, 0, None, 8
        self.compat = True
        self.__dict__.update(kw)
        self.speed, self.segments = 0, []
        self.stop, self.thread, self.removed = threading.Event(), None, False

    @property
    def tmp(self):
        return os.path.join(self.folder, ".sdl-tmp", self.id)


class Manager:
    def __init__(self, cfg):
        self.cfg, self.lock = cfg, threading.RLock()
        self.jobs = []
        for d in read_json(JOBS_FILE, []):
            j = Job(**{k: d[k] for k in SAVED if k in d})
            if j.status in (RUN, WAIT):
                j.status = PAUSED
            self.jobs.append(j)

    def save(self):
        with self.lock:
            write_json(JOBS_FILE, [{k: getattr(j, k) for k in SAVED} for j in self.jobs])

    def add(self, url, **kw):
        j = Job(url=url, title=url, **kw)
        with self.lock:
            self.jobs.append(j)
        self.pump()
        return j

    def pump(self):
        """Khởi động các job đang chờ nếu còn chỗ."""
        with self.lock:
            running = sum(j.status == RUN for j in self.jobs)
            for j in self.jobs:
                if running >= self.cfg["parallel"]:
                    break
                # Lượt chạy trước có thể chưa thoát hẳn sau khi tạm dừng
                if j.status == WAIT and not (j.thread and j.thread.is_alive()):
                    j.status, j.message = RUN, "Đang bắt đầu..."
                    j.stop = threading.Event()
                    j.thread = threading.Thread(target=self._run, args=(j,), daemon=True)
                    j.thread.start()
                    running += 1
            self.save()

    def pause(self, j):
        with self.lock:
            if j.status in (RUN, WAIT):
                j.status, j.message, j.speed = PAUSED, "", 0
                j.stop.set()
        self.pump()

    def resume(self, j):
        with self.lock:
            if j.status in (PAUSED, ERROR):
                j.status, j.message = WAIT, ""
        self.pump()

    def remove(self, j):
        """Bỏ khỏi danh sách và dọn dữ liệu tạm; không đụng tới file đã tải xong."""
        with self.lock:
            j.removed = True
            j.stop.set()
            thread = j.thread
            if j in self.jobs:
                self.jobs.remove(j)

        def clean():
            if thread:
                thread.join(20)
            self._clean(j)
        threading.Thread(target=clean, daemon=True).start()
        self.pump()

    def shutdown(self):
        with self.lock:
            threads = [j.thread for j in self.jobs if j.thread]
            for j in self.jobs:
                if j.status in (RUN, WAIT):
                    j.status = PAUSED
                    j.stop.set()
        for t in threads:
            t.join(5)
        self.save()

    @staticmethod
    def _clean(j):
        shutil.rmtree(j.tmp, ignore_errors=True)
        try:
            os.rmdir(os.path.dirname(j.tmp))  # chỉ xoá được khi trống
        except OSError:
            pass

    def _run(self, j):
        try:
            os.makedirs(j.tmp, exist_ok=True)
            if os.name == "nt":
                ctypes.windll.kernel32.SetFileAttributesW(os.path.dirname(j.tmp), 2)
            Task(self, j).run()
            result, message = DONE, j.message
            self._clean(j)
        except Stopped:
            result, message = PAUSED, ""
        except DownloadError as e:
            result, message = ERROR, str(e)
        except Exception as e:
            result, message = ERROR, f"{type(e).__name__}: {e}"
        with self.lock:
            j.speed, j.thread = 0, None
            # Người dùng có thể đã bấm Tiếp tục trong lúc luồng này đang dừng
            if j.status == RUN or result == DONE:
                j.status, j.message = result, message
        self.pump()


class Task:
    """Một lượt chạy của Job."""

    def __init__(self, manager, job):
        self.m, self.j, self.stop = manager, job, job.stop
        self.yt = extract.YtDlp(self.stop, self.notify)
        self.base = 0  # số byte của các phần đã tải xong

    def notify(self, msg):
        self.j.message = msg

    def run(self):
        j = self.j
        res = extract.resolve(j.url, j.quality, self.stop, self.notify, j.item)
        if res["type"] == "file":
            return self.get_file(res)
        info = res["info"]
        if info.get("_type") == "playlist":
            entries = [e for e in info["entries"] if e]
            if len(entries) > 1:
                return self.split(info, entries)
            if not entries:
                raise DownloadError("Danh sách trống")
            info = entries[0]
        if info.get("_type") in ("url", "url_transparent"):
            info = self.yt.info(info["url"], j.quality, use_cookies=res["cookies"])
        self.cookies = res["cookies"]
        self.get_media(info)

    def split(self, info, entries):
        """Danh sách phát hoặc bài có nhiều video: mỗi mục thành một job."""
        j = self.j
        for i, e in enumerate(entries[:MAX_ENTRIES], 1):
            link = e.get("_type") in ("url", "url_transparent")
            new = Job(url=e["url"] if link else j.url, item=None if link else i, folder=j.folder,
                      quality=j.quality, subs=j.subs, embed=j.embed, compat=j.compat, connections=j.connections,
                      title=e.get("title") or f"{info.get('title') or j.url} #{i}")
            with self.m.lock:
                self.m.jobs.append(new)
        j.title = info.get("title") or j.title
        j.message = f"Đã tách thành {min(len(entries), MAX_ENTRIES)} mục"
        if len(entries) > MAX_ENTRIES:
            j.message += f" (danh sách có {len(entries)}, chỉ lấy {MAX_ENTRIES} mục đầu)"

    # ---- file trực tiếp ----
    def get_file(self, res):
        j = self.j
        name = res["name"]
        if not os.path.splitext(name)[1]:
            name += mimetypes.guess_extension(res["mime"]) or ""
        j.title = name

        def refresh():
            new = extract.resolve(j.url, j.quality, self.stop, self.notify, j.item)
            if new["type"] != "file":
                raise DownloadError("Link không còn trỏ tới file")
            return new["url"], new["headers"], []
        path = self.fetch(res["url"], os.path.join(j.tmp, "file.bin"), res["headers"], [], refresh)
        if res["mime"].startswith("video/"):
            self.check_media(path)
        if j.quality in ("mp3", "m4a") and res["mime"].startswith("video/"):
            path, name = self.to_audio(path), os.path.splitext(name)[0] + "." + j.quality
        self.finish(path, name)

    def fetch(self, url, dest, headers, cookies, refresh=None):
        j = self.j

        def progress(done, size, speed, segs):
            j.done, j.speed, j.segments = self.base + done, speed, segs
            j.size = max(self.expected or 0, self.base + (size or 0)) or None
            j.message = ""
        d = Download(url, dest, headers, cookies, j.connections, self.stop, refresh, progress)
        path = d.run()
        self.base += os.path.getsize(path)
        j.done = self.base
        return path

    expected = 0

    # ---- video / âm thanh ----
    def get_media(self, info):
        j = self.j
        if info.get("is_live"):
            raise DownloadError("Đây là buổi phát trực tiếp đang diễn ra, hãy tải lại sau khi kết thúc")
        j.title = self.title(info)
        fmts = info.get("requested_formats") or [info]
        if not all(f.get("url") or f.get("fragments") for f in fmts):
            raise DownloadError("Không tìm thấy định dạng tải được")
        self.expected = sum(f.get("filesize") or f.get("filesize_approx") or 0 for f in fmts)
        info_path = os.path.join(j.tmp, "info.json")
        write_json(info_path, info)

        paths = [self.get_format(info_path, info, f) for f in fmts]
        audio_only = j.quality in ("mp3", "m4a")
        if audio_only:
            out = self.to_audio(paths[0])
        elif len(paths) > 1:
            out = self.merge(paths)
        else:
            out = paths[0]
        streams = self.check_media(out)
        if j.compat and not audio_only:
            out = self.to_h264(out, streams)
        ext = os.path.splitext(out)[1]
        srt = self.subtitles(info_path, info) if j.subs and not audio_only else None
        if srt and j.embed and ext == ".mp4":
            out = self.embed(out, srt)
        dest = self.finish(out, j.title + ext)
        if srt:
            lang = srt.rsplit(".", 2)[-2]
            stem = os.path.splitext(os.path.basename(dest))[0]
            place_file(srt, j.folder, f"{stem}.{lang}.srt")

    @staticmethod
    def title(info):
        t = info.get("title") or info.get("id") or "video"
        # Facebook thường trả tiêu đề kiểu "1,2K views · 30 reactions | ..."
        t = re.sub(r"^[\d.,]+[KM]? (views|reactions)[^|]*\| ", "", t)
        return clean_name(t, 140)

    def get_format(self, info_path, info, f):
        j = self.j
        fid = f["format_id"]
        base = os.path.join(j.tmp, clean_name(f"f{fid}", 40))
        dest = f"{base}.{f.get('ext') or 'mp4'}"
        if os.path.exists(dest):
            self.base += os.path.getsize(dest)
            return dest
        if f.get("protocol") in ("http", "https") and not f.get("fragments"):
            state = {"info": info}

            def refresh():
                self.notify("Link hết hạn, đang lấy link mới...")
                src = info.get("webpage_url") or j.url
                new = self.yt.info(src, j.quality, j.item, use_cookies=self.cookies)
                if new.get("_type") == "playlist":
                    new = next(e for e in new["entries"] if e)
                state["info"] = new
                for g in new.get("requested_formats") or [new]:
                    if g.get("format_id") == fid and g.get("url"):
                        return g["url"], g.get("http_headers"), parse_cookies(g.get("cookies"))
                raise DownloadError("Định dạng đã chọn không còn khả dụng")
            try:
                return self.fetch(f["url"], dest, f.get("http_headers"), parse_cookies(f.get("cookies")), refresh)
            except LinkExpired:
                # Máy chủ chỉ chấp nhận trình duyệt giả lập: để yt-dlp tự tải
                write_json(info_path, state["info"])
        return self.native(info_path, fid, base)

    def native(self, info_path, fid, base):
        """HLS/DASH: yt-dlp tải nhiều mảnh song song."""
        j = self.j
        n = {"done": 0}

        def line(s):
            if not s.startswith("SDL "):
                return False
            try:
                p = json.loads(s[4:])
            except ValueError:
                return True
            n["done"] = p.get("downloaded_bytes") or n["done"]
            total = p.get("total_bytes") or p.get("total_bytes_estimate") or 0
            j.done, j.speed, j.message = self.base + n["done"], p.get("speed") or 0, ""
            j.size = max(self.expected or 0, int(self.base + total)) or None
            fi, fc = p.get("fragment_index"), p.get("fragment_count")
            j.segments = [(0, fi, fc, True)] if fi and fc else []
            return True
        code, _, err = self.yt.run(
            ["--load-info-json", info_path, "-f", fid, "-N", str(j.connections), "--fragment-retries", "10",
             "--abort-on-unavailable-fragments", "--newline", "--progress", "--quiet", "--no-mtime",
             "--progress-delta", "0.3", "--progress-template", "download:SDL %(progress)j",
             "-o", base.replace("%", "%%") + ".%(ext)s"], on_line=line)
        if code:
            raise DownloadError(extract.explain(err))
        folder, stem = os.path.split(base)
        for name in os.listdir(folder):
            if name.startswith(stem + ".") and not name.endswith((".part", ".ytdl", ".state", ".json")):
                path = os.path.join(folder, name)
                self.base += os.path.getsize(path)
                return path
        raise DownloadError("yt-dlp không tạo ra file nào")

    # ---- hậu kỳ ----
    def ff(self, out, *args, on_wait=lambda: None):
        """Chạy ffmpeg ghi ra `out`, chỉ đổi tên khi thành công."""
        root, ext = os.path.splitext(out)
        tmp = root + ".tmp" + ext
        p = subprocess.Popen([tools.ffmpeg(self.notify), "-y", "-v", "error", "-nostdin", *args, tmp],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
        while True:
            try:
                err = p.communicate(timeout=0.2)[1]
                break
            except subprocess.TimeoutExpired:
                on_wait()
                if self.stop.is_set():
                    p.kill()
                    p.communicate()
                    raise Stopped from None
        if p.returncode:
            raise DownloadError("ffmpeg lỗi: " + err.decode("utf-8", "replace").strip()[-200:])
        os.replace(tmp, out)
        return out

    def check_media(self, path):
        """Không báo hoàn tất với file không phát được."""
        p = subprocess.run([tools.ffmpeg(self.notify), "-hide_banner", "-nostdin", "-i", path],
                           capture_output=True, creationflags=NO_WINDOW)
        if not re.search(rb"Stream #\d+.*(Video|Audio):", p.stderr):
            os.remove(path)
            raise DownloadError("File tải về không phải video/âm thanh hợp lệ")
        return p.stderr.decode("utf-8", "replace")

    def to_h264(self, path, streams):
        """Đổi AV1/VP9/HEVC sang H.264, giữ độ phân giải. Không đổi được thì giữ file gốc."""
        m = re.search(r"Stream #\d+.*Video: (\w+).*", streams)
        if not m or m[1] not in HARD_TO_PLAY:
            return path
        if re.search(r"smpte2084|arib-std-b67", m[0]):
            self.warning = f"Video HDR ({m[1].upper()}) giữ nguyên, trình phát cũ có thể không hiện hình"
            return path
        t = re.search(r"Duration: (\d+):(\d+):(\d+)", streams)
        total = int(t[1]) * 3600 + int(t[2]) * 60 + int(t[3]) if t else 0
        audio = ["copy"] if re.search(r"Audio: (aac|mp3)\b", streams) else ["aac", "-b:a", "192k"]
        log = os.path.join(self.j.tmp, "progress.txt")

        def show():
            pct = ""
            try:
                with open(log, encoding="utf-8", errors="replace") as f:
                    done = re.findall(r"out_time_us=(\d+)", f.read())
                pct = f" {min(99, int(done[-1]) / 10000 / total):.0f}%" if done and total else ""
            except OSError:
                pass
            self.notify(f"Đang chuyển {m[1].upper()} sang H.264...{pct}")
        self.notify("Chờ chuyển sang H.264...")
        while not _convert_lock.acquire(timeout=0.2):
            if self.stop.is_set():
                raise Stopped
        try:
            for codec, *opts in H264:
                try:
                    return self.ff(os.path.join(self.j.tmp, "h264.mp4"), "-progress", log, "-i", path,
                                   "-map", "0:v:0", "-map", "0:a?", "-c:v", codec, *opts, "-pix_fmt", "nv12",
                                   "-c:a", *audio, "-movflags", "+faststart", on_wait=show)
                except DownloadError:
                    continue  # máy không có phần cứng hoặc ffmpeg không có bộ mã hoá này
        finally:
            _convert_lock.release()
        self.warning = f"Không chuyển được sang H.264, giữ bản {m[1].upper()}: trình phát cũ có thể không hiện hình"
        return path

    def merge(self, paths):
        self.notify("Đang ghép hình và tiếng...")
        args = [x for p in paths for x in ("-i", p)] + ["-map", "0:v", "-map", "1:a", "-c", "copy"]
        out = os.path.join(self.j.tmp, "merged")
        try:
            return self.ff(out + ".mp4", *args, "-movflags", "+faststart")
        except DownloadError:
            return self.ff(out + ".mkv", *args)  # codec không hợp với MP4

    def to_audio(self, path):
        self.notify("Đang chuyển sang âm thanh...")
        q = self.j.quality
        out = os.path.join(self.j.tmp, "audio." + q)
        if q == "mp3":
            return self.ff(out, "-i", path, "-vn", "-b:a", "192k")
        try:
            return self.ff(out, "-i", path, "-vn", "-c:a", "copy")
        except DownloadError:
            return self.ff(out, "-i", path, "-vn", "-c:a", "aac", "-b:a", "192k")

    def subtitles(self, info_path, info):
        """Phụ đề vi, không có thì en; lỗi phụ đề không làm hỏng việc tải video."""
        for key in ("subtitles", "automatic_captions"):
            subs = info.get(key) or {}
            for want in ("vi", "en"):
                lang = next((k for k in subs if k == want or k.startswith(want + "-")), None)
                if not lang:
                    continue
                self.notify(f"Đang tải phụ đề {lang}...")
                self.yt.run(["--load-info-json", info_path, "--skip-download", "--write-subs", "--write-auto-subs",
                             "--sub-langs", "^" + re.escape(lang) + "$", "--convert-subs", "srt",
                             "-o", os.path.join(self.j.tmp, "sub").replace("%", "%%") + ".%(ext)s"])
                path = os.path.join(self.j.tmp, f"sub.{lang}.srt")
                if os.path.exists(path):
                    return path
        self.warning = "Không có phụ đề vi/en"
        return None

    warning = ""

    def embed(self, video, srt):
        self.notify("Đang nhúng phụ đề...")
        lang = "vie" if srt.rsplit(".", 2)[-2].startswith("vi") else "eng"
        try:
            return self.ff(os.path.join(self.j.tmp, "subbed.mp4"), "-i", video, "-i", srt, "-map", "0", "-map", "1:0",
                           "-c", "copy", "-c:s", "mov_text", "-metadata:s:s:0", f"language={lang}",
                           "-movflags", "+faststart")
        except DownloadError:
            self.warning = "Không nhúng được phụ đề, đã lưu file .srt riêng"
            return video

    def finish(self, path, name):
        j = self.j
        if self.stop.is_set():
            raise Stopped
        size = os.path.getsize(path)
        dest = place_file(path, j.folder, name)
        j.file, j.title, j.message = dest, os.path.basename(dest), self.warning
        j.done = j.size = size
        j.segments = []
        return dest


def parse_cookies(text):
    """Chuỗi cookie của yt-dlp: 'a=1; Domain=.x.com; Path=/; b=2; Domain=...'"""
    out = []
    for part in re.findall(r'[^\s;=]+=(?:"(?:\\.|[^"\\])*"|[^;]*)|[^\s;]+', text or ""):
        k, eq, v = part.partition("=")
        low = k.lower()
        if low in ("domain", "path") and out:
            out[-1][low] = v
        elif low in ("secure", "expires", "version", "max-age", "httponly", "samesite", "discard") or not eq:
            continue
        else:
            if v[:1] == v[-1:] == '"' and len(v) > 1:
                v = re.sub(r"\\(\d{3})", lambda m: chr(int(m[1], 8)), v[1:-1]).replace('\\"', '"')
            out.append({"name": k, "value": v, "domain": "", "path": "/"})
    return out
