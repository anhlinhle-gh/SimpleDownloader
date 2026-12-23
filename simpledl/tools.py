"""Thành phần ngoài: yt-dlp, JavaScript runtime, ffmpeg - tự tải và tự cập nhật.

yt-dlp nằm ngoài file exe vì các trang web thay đổi liên tục; một bản yt-dlp đóng
cứng trong exe sẽ hỏng dần sau vài tuần.
"""
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile

import requests

from .common import NO_WINDOW, TOOLS, DownloadError, app_dir, read_json, write_json
from .engine import Download

_lock = threading.RLock()
_cache = {}
VERSIONS = os.path.join(TOOLS, "versions.json")


def _release(repo, asset):
    try:
        r = requests.get(f"https://api.github.com/repos/{repo}/releases/latest", timeout=20)
        r.raise_for_status()
        rel = r.json()
        a = next(a for a in rel["assets"] if a["name"] == asset)
    except (requests.RequestException, StopIteration, ValueError, KeyError) as e:
        raise DownloadError(f"Không lấy được {repo} từ GitHub, hãy kiểm tra mạng ({type(e).__name__})") from e
    return rel["tag_name"], a["browser_download_url"], a.get("digest") or ""


def _install(name, repo, asset, exe, notify, release=None):
    """Tải zip, kiểm tra SHA-256, giải nén vào tools/<name>/<version>."""
    tag, url, digest = release or _release(repo, asset)
    if not digest.startswith("sha256:"):
        raise DownloadError(f"Bản phát hành {name} không có mã SHA-256 để kiểm tra")
    folder = os.path.join(TOOLS, name, f"{tag}-{digest[7:15]}")
    os.makedirs(os.path.join(TOOLS, name), exist_ok=True)
    zpath = folder + ".zip"

    def prog(done, size, speed, segs):
        notify(f"Đang tải {name}: {done * 100 // size if size else 0}%")
    Download(url, zpath, on_progress=prog).run()
    with open(zpath, "rb") as f:
        actual = hashlib.file_digest(f, "sha256").hexdigest()
    if actual != digest[7:]:
        os.remove(zpath)
        raise DownloadError(f"{name} tải về bị sai mã kiểm tra, đã bỏ")
    notify(f"Đang cài {name}...")
    shutil.rmtree(folder, ignore_errors=True)
    with zipfile.ZipFile(zpath) as z:
        z.extractall(folder)
    os.remove(zpath)
    path = next((os.path.join(d, exe) for d, _, fs in os.walk(folder) if exe in fs), None)
    if not path:
        raise DownloadError(f"Gói {name} không chứa {exe}")
    v = read_json(VERSIONS, {})
    v[name] = {"tag": tag, "path": path}
    write_json(VERSIONS, v)
    return path


def _installed(name):
    v = read_json(VERSIONS, {}).get(name) or {}
    return v if os.path.isfile(v.get("path", "")) else {}


YTDLP = ("yt-dlp", "yt-dlp/yt-dlp", "yt-dlp_win.zip", "yt-dlp.exe")


def ytdlp(notify=lambda m: None):
    with _lock:
        return _installed("yt-dlp").get("path") or _install(*YTDLP, notify)


def ytdlp_version():
    return _installed("yt-dlp").get("tag", "chưa cài")


def update_ytdlp(notify=lambda m: None):
    """Trả về phiên bản mới nếu có cập nhật, None nếu đã mới nhất."""
    with _lock:
        rel = _release(YTDLP[1], YTDLP[2])
        if rel[0] == _installed("yt-dlp").get("tag"):
            return None
        _install(*YTDLP, notify, release=rel)
        return rel[0]


def cleanup_old():
    """Xoá các bản yt-dlp cũ; chỉ gọi lúc khởi động, khi chưa có gì đang chạy."""
    cur = _installed("yt-dlp").get("path")
    base = os.path.join(TOOLS, "yt-dlp")
    if cur and os.path.isdir(base):
        for d in os.listdir(base):
            p = os.path.join(base, d)
            if os.path.isdir(p) and not cur.startswith(p + os.sep):
                shutil.rmtree(p, ignore_errors=True)


def js_runtime(notify=lambda m: None):
    """Giá trị cho --js-runtimes. YouTube cần chạy JavaScript mới lấy được link."""
    with _lock:
        if "js" in _cache:
            return _cache["js"]
        got = None
        for name, minimum in (("deno", (2, 3)), ("node", (22, 0))):
            p = shutil.which(name)
            if not p:
                continue
            try:
                out = subprocess.run([p, "--version"], capture_output=True, text=True, timeout=15,
                                     creationflags=NO_WINDOW).stdout
            except (OSError, subprocess.SubprocessError):
                continue
            m = re.search(r"(\d+)\.(\d+)", out)
            if m and (int(m[1]), int(m[2])) >= minimum:
                got = f"{name}:{p}"
                break
        if not got:
            p = _installed("deno").get("path") or _install(
                "deno", "denoland/deno", "deno-x86_64-pc-windows-msvc.zip", "deno.exe", notify)
            got = "deno:" + p
        _cache["js"] = got
        return got


def ffmpeg(notify=lambda m: None):
    with _lock:
        if "ffmpeg" in _cache:
            return _cache["ffmpeg"]
        here = app_dir()
        for p in (os.path.join(here, "ffmpeg", "ffmpeg.exe"), os.path.join(here, "ffmpeg.exe"),
                  os.path.join(os.path.dirname(here), "ffmpeg", "ffmpeg.exe"),
                  _installed("ffmpeg").get("path"), shutil.which("ffmpeg")):
            if p and os.path.isfile(p):
                break
        else:
            p = _install("ffmpeg", "BtbN/FFmpeg-Builds", "ffmpeg-master-latest-win64-lgpl-shared.zip",
                         "ffmpeg.exe", notify)
        _cache["ffmpeg"] = p
        return p


def due_for_update(cfg):
    return time.time() - cfg.get("last_update", 0) > 86400
