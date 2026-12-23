"""Đường dẫn, cấu hình và tiện ích dùng chung."""
import json
import os
import re
import subprocess
import sys
import threading

DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "SimpleDownloader")
TOOLS = os.path.join(DATA, "tools")
COOKIES = os.path.join(DATA, "cookies.txt")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

os.makedirs(TOOLS, exist_ok=True)


class Stopped(Exception):
    """Người dùng tạm dừng hoặc huỷ."""


class DownloadError(Exception):
    """Lỗi có thông báo dành cho người dùng."""


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


class Config(dict):
    PATH = os.path.join(DATA, "config.json")
    DEFAULTS = {
        "folder": os.path.join(os.path.expanduser("~"), "Downloads"),
        "connections": 8, "parallel": 3, "quality": "best",
        "subs": False, "embed": False, "compat": True, "clipboard": True, "last_update": 0,
    }

    def __init__(self):
        super().__init__(self.DEFAULTS)
        saved = read_json(self.PATH, {})
        if isinstance(saved, dict):
            self.update(saved)

    def save(self):
        write_json(self.PATH, dict(self))


RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


def clean_name(name, limit=150):
    """Tên file hợp lệ trên Windows, giữ nguyên phần mở rộng khi phải cắt."""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(name or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > limit:
        stem, ext = os.path.splitext(name)
        if len(ext) > 10:
            stem, ext = name, ""
        name = stem[:limit - len(ext)].rstrip(" .") + ext
    if name.split(".")[0].upper() in RESERVED:
        name = "_" + name
    return name or "download"


_place_lock = threading.Lock()


def place_file(src, folder, name):
    """Chuyển file hoàn tất vào thư mục đích, không bao giờ ghi đè file có sẵn."""
    stem, ext = os.path.splitext(clean_name(name))
    with _place_lock:
        dest, i = os.path.join(folder, stem + ext), 1
        while os.path.exists(dest):
            dest = os.path.join(folder, f"{stem} ({i}){ext}")
            i += 1
        os.rename(src, dest)
    return dest


def fmt_size(n):
    if not n:
        return "—"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_time(s):
    if s is None or s < 0 or s > 359999:
        return "—"
    s = int(s)
    return f"{s//3600}:{s//60%60:02d}:{s%60:02d}" if s >= 3600 else f"{s//60}:{s%60:02d}"
