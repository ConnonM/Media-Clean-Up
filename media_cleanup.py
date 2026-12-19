#!/usr/bin/env python3
"""media_cleanup - find duplicate, empty and corrupt files in a media library.

A single-file, standard-library-only command line tool that runs on Windows,
macOS and Linux.  It walks one or more directory roots (local disks or mounted
network shares such as SMB/CIFS, NFS, or Windows UNC paths), reports duplicate
files, empty files and folders, and corrupted media, suggests which copy to
keep and why, proposes a tidier directory layout, and writes native action
scripts that can carry those suggestions out.

Run ``python media_cleanup.py --help`` for the full option list.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

TOOL = "media_cleanup"
VERSION = "1.0.0"
REPORT_DIR_NAME = "media-cleanup-report"

HEAD_BYTES = 131072
TAIL_BYTES = 8192
SAMPLE_BYTES = 65536
HASH_CHUNK = 1048576

DEFAULT_SKIP_DIRS = [
    "$RECYCLE.BIN",
    "System Volume Information",
    "@eaDir",
    "#recycle",
    "#snapshot",
    ".Trash",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    ".TemporaryItems",
    "lost+found",
    ".git",
    ".svn",
    "__pycache__",
]

EXT_KIND = {}


def _register_kind(kind, extensions):
    for extension in extensions.split():
        EXT_KIND[extension] = kind


_register_kind(
    "image",
    "jpg jpeg jpe jfif png gif bmp dib tif tiff webp heic heif avif dng cr2 cr3 "
    "nef arw raf orf rw2 srw pef psd svg ico jxl",
)
_register_kind(
    "video",
    "mp4 m4v mov avi mkv wmv flv webm mpg mpeg m2ts mts ts vob 3gp 3g2 ogv divx "
    "rm rmvb asf f4v",
)
_register_kind(
    "audio",
    "mp3 flac wav aiff aif aifc m4a m4b aac ogg oga opus wma alac ape dsf dff mid midi",
)
_register_kind(
    "document",
    "pdf doc docx xls xlsx ppt pptx txt md rtf odt ods odp epub mobi azw3 cbz cbr",
)

KIND_DIR = {
    "image": "Images",
    "video": "Video",
    "audio": "Audio",
    "document": "Documents",
    "other": "Other",
}

CODEC_RANK = {}
for _extension in (
    "mkv mp4 m4v mov webm flac alac wav aiff aif tiff tif png bmp psd dng cr2 cr3 "
    "nef arw raf orf rw2 jxl"
).split():
    CODEC_RANK[_extension] = 0
for _extension in "avi m4a aac ogg oga opus jpg jpeg heic heif avif gif webp".split():
    CODEC_RANK[_extension] = 1
for _extension in "wmv flv mpg mpeg vob rm rmvb wma mp3 asf f4v 3gp 3g2 m2ts mts ts".split():
    CODEC_RANK[_extension] = 2

COPY_NAME_RE = re.compile(
    r"(?:\bcopy\b|\bcopia\b|\bkopie\b|\bduplicate\b|\bbackup\b|\bbak\b|"
    r"\(\s*\d+\s*\)|\bnew file\b|\buntitled\b|\bunnamed\b)",
    re.IGNORECASE,
)
QUALITY_TOKEN_RE = re.compile(
    r"\b(?:480p|576p|720p|1080p|1440p|2160p|4k|8k|uhd|hdr|hdr10|dv|x264|x265|h264|"
    r"h265|hevc|avc|aac|ac3|dts|ddp|web[- ]?dl|webrip|bluray|blu[- ]?ray|brrip|"
    r"dvdrip|hdtv|remux|proper|repack|extended|unrated)\b",
    re.IGNORECASE,
)
NAME_NOISE_RE = re.compile(r"[\[\]\(\)\{\}_\.\-\s]+")
DATE_IN_NAME_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")

SIZE_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024 ** 2,
    "mb": 1024 ** 2,
    "mib": 1024 ** 2,
    "g": 1024 ** 3,
    "gb": 1024 ** 3,
    "gib": 1024 ** 3,
    "t": 1024 ** 4,
    "tb": 1024 ** 4,
    "tib": 1024 ** 4,
}


def parse_size(value):
    """Parse a human readable byte size such as ``10``, ``512k`` or ``1.5 GiB``."""
    if isinstance(value, bool):
        raise ValueError("invalid size: %r" % (value,))
    if isinstance(value, int):
        return value
    text = str(value).strip().lower().replace(",", "").replace(" ", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([a-z]*)", text)
    if not match:
        raise ValueError("invalid size: %r" % (value,))
    unit = match.group(2)
    if unit not in SIZE_UNITS:
        raise ValueError("unknown size unit in %r" % (value,))
    return int(float(match.group(1)) * SIZE_UNITS[unit])


def plural(count, word):
    """Render '1 copy' or '3 copies' without guessing."""
    if count == 1:
        return "%d %s" % (count, word)
    if word.endswith("y"):
        return "%d %sies" % (count, word[:-1])
    return "%d %ss" % (count, word)


def human_bytes(count):
    """Render a byte count with a binary unit suffix."""
    if count is None:
        return "?"
    value = float(count)
    sign = "-" if value < 0 else ""
    value = abs(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            if unit == "B":
                return "%s%d B" % (sign, int(value))
            return "%s%.1f %s" % (sign, value, unit)
        value /= 1024.0
    return "%s%d B" % (sign, int(value))


def normalize_root(path):
    """Expand and absolutize a scan root without resolving symlinks."""
    expanded = os.path.expanduser(path)
    return os.path.normpath(os.path.abspath(expanded))


def root_label(root):
    """Derive a filesystem-safe label for a scan root, stable across platforms."""
    cleaned = root.replace("\\", "/").rstrip("/")
    unc = re.fullmatch(r"//([^/]+)/([^/]+)", cleaned)
    if unc:
        base = "%s_%s" % (unc.group(1), unc.group(2))
    else:
        base = os.path.basename(cleaned) or cleaned.strip("/") or "root"
    label = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    return label or "root"


def unique_labels(roots):
    """Make root labels unique so report paths never collide."""
    seen = {}
    labels = []
    for root in roots:
        label = root_label(root)
        count = seen.get(label, 0) + 1
        seen[label] = count
        labels.append(label if count == 1 else "%s-%d" % (label, count))
    return labels


def relative_posix(path, root):
    """Return a root-relative path with forward slashes."""
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return os.path.basename(path)
    return rel.replace(os.sep, "/")


def kind_for_extension(extension):
    return EXT_KIND.get(extension, "other")


def extension_of(name):
    return os.path.splitext(name)[1].lower().lstrip(".")


def sh_quote(value):
    """Quote a string for a POSIX shell using single quotes."""
    return "'" + value.replace("'", "'\\''") + "'"


def ps_quote(value):
    """Quote a string for PowerShell using single quotes."""
    return "'" + value.replace("'", "''") + "'"


def timestamp_slug(when=None):
    moment = when or datetime.datetime.now()
    return moment.strftime("%Y%m%d-%H%M%S")


def iso_now():
    return datetime.datetime.now().replace(microsecond=0).isoformat()


def parent_dir(path):
    return os.path.dirname(path.rstrip("\\/")) or path


def matches_any(value, patterns):
    """Match a glob, anchored at the value or free-floating inside the path."""
    lowered = value.lower()
    for pattern in patterns:
        candidate = str(pattern).lower()
        if fnmatch.fnmatch(lowered, candidate) or fnmatch.fnmatch(lowered, "*/" + candidate):
            return True
    return False


def safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def truncate_text(text, limit=160):
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


@dataclass
class MediaInfo:
    """Technical properties detected for a media file."""

    width: int = 0
    height: int = 0
    duration: float = 0.0
    bitrate: int = 0
    codec: str = ""
    date_taken: str = ""
    source: str = "none"

    @property
    def pixels(self):
        return self.width * self.height

    def describe(self):
        parts = []
        if self.width and self.height:
            parts.append("%dx%d" % (self.width, self.height))
        if self.duration:
            parts.append(format_duration(self.duration))
        if self.bitrate:
            parts.append("%s/s" % human_bytes(self.bitrate))
        if self.codec:
            parts.append(self.codec)
        return ", ".join(parts)


def format_duration(seconds):
    total = int(round(seconds or 0))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return "%dh%02dm%02ds" % (hours, minutes, secs)
    if minutes:
        return "%dm%02ds" % (minutes, secs)
    return "%ds" % secs


@dataclass
class Entry:
    """A regular file discovered during the scan."""

    path: str
    root: str
    root_label: str
    rel: str
    size: int
    mtime: float
    ext: str
    kind: str
    dev: int
    ino: int
    depth: int = 0
    sample_hash: str = ""
    full_hash: str = ""
    media: MediaInfo = field(default_factory=MediaInfo)
    issues: list = field(default_factory=list)
    unreadable: bool = False

    @property
    def directory(self):
        return parent_dir(self.path)

    @property
    def name(self):
        return os.path.basename(self.path)


@dataclass
class DirInfo:
    """A directory discovered during the scan."""

    path: str
    root: str
    root_label: str
    rel: str
    depth: int
    entries: int = 0
    files_under: int = 0
    bytes_under: int = 0
    readable: bool = True
    unreadable_below: bool = False


@dataclass
class ScanResult:
    entries: list = field(default_factory=list)
    dirs: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    skipped: int = 0
    roots: list = field(default_factory=list)


def record_error(errors, path, action, exc):
    errors.append(
        {
            "path": path,
            "action": action,
            "error": truncate_text(exc, 300),
            "type": type(exc).__name__,
        }
    )


ISSUE_HIGH = "high"
ISSUE_MEDIUM = "medium"

FTYP_EXTS = {
    "mp4",
    "m4v",
    "m4a",
    "m4b",
    "mov",
    "3gp",
    "3g2",
    "heic",
    "heif",
    "avif",
    "f4v",
}
RIFF_EXTS = {"wav", "avi", "webp"}
TIFF_EXTS = {"tif", "tiff", "dng", "cr2", "nef", "arw", "raf", "orf", "rw2", "srw", "pef"}

PLAIN_MAGIC = {
    "jpg": [b"\xff\xd8\xff"],
    "jpeg": [b"\xff\xd8\xff"],
    "jpe": [b"\xff\xd8\xff"],
    "jfif": [b"\xff\xd8\xff"],
    "png": [b"\x89PNG\r\n\x1a\n"],
    "gif": [b"GIF87a", b"GIF89a"],
    "bmp": [b"BM"],
    "dib": [b"BM"],
    "psd": [b"8BPS"],
    "flac": [b"fLaC"],
    "ogg": [b"OggS"],
    "oga": [b"OggS"],
    "opus": [b"OggS"],
    "mkv": [b"\x1aE\xdf\xa3"],
    "webm": [b"\x1aE\xdf\xa3"],
    "mpg": [b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"],
    "mpeg": [b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"],
    "vob": [b"\x00\x00\x01\xba"],
    "wmv": [b"\x30\x26\xb2\x75"],
    "wma": [b"\x30\x26\xb2\x75"],
    "asf": [b"\x30\x26\xb2\x75"],
    "pdf": [b"%PDF"],
    "epub": [b"PK\x03\x04"],
    "cbz": [b"PK\x03\x04"],
    "docx": [b"PK\x03\x04"],
    "xlsx": [b"PK\x03\x04"],
    "pptx": [b"PK\x03\x04"],
    "odt": [b"PK\x03\x04"],
    "ods": [b"PK\x03\x04"],
    "odp": [b"PK\x03\x04"],
}


def read_head_tail(path, size):
    """Read the head and tail samples of a file in a single open."""
    with open(path, "rb") as handle:
        head = handle.read(min(size, HEAD_BYTES))
        if size > TAIL_BYTES:
            handle.seek(max(0, size - TAIL_BYTES))
            tail = handle.read(TAIL_BYTES)
        else:
            tail = head
    return head, tail


def magic_matches(extension, head):
    """Return True/False/None whether the header matches the extension."""
    if not head:
        return None
    if extension in FTYP_EXTS:
        return len(head) >= 8 and head[4:8] == b"ftyp"
    if extension in RIFF_EXTS:
        return head[:4] == b"RIFF" and head[8:12] in (b"WAVE", b"AVI ", b"WEBP")
    if extension in TIFF_EXTS:
        return head[:4] in (b"II*\x00", b"MM\x00*") or head[:4] == b"II+\x00"
    if extension == "mp3":
        if head[:3] == b"ID3":
            return True
        return len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0
    if extension in ("aif", "aiff", "aifc"):
        return head[:4] == b"FORM"
    if extension == "ts" or extension == "m2ts" or extension == "mts":
        return head[0] == 0x47 or head[4] == 0x47
    if extension == "jxl":
        return head[:2] == b"\xff\x0a" or head[:12] == b"\x00\x00\x00\x0cJXL \r\n\x87\n"
    if extension == "ape":
        return head[:4] == b"MAC "
    if extension == "dsf":
        return head[:4] == b"DSD "
    if extension == "dff":
        return head[:4] in (b"FRM8",)
    if extension == "mid" or extension == "midi":
        return head[:4] == b"MThd"
    if extension == "svg":
        return head.lstrip()[:5] in (b"<svg ", b"<?xml")
    if extension == "ico":
        return head[:4] == b"\x00\x00\x01\x00"
    if extension in PLAIN_MAGIC:
        return any(head.startswith(magic) for magic in PLAIN_MAGIC[extension])
    return None


def _exif_value_offset(tiff, entry_offset, endian):
    raw = tiff[entry_offset + 8 : entry_offset + 12]
    if len(raw) < 4:
        return None
    return struct.unpack(endian + "I", raw)[0]


def _tiff_find(tiff, tags, endian):
    """Look up numeric tags in TIFF IFD0."""
    if len(tiff) < 8:
        return {}
    ifd_offset = struct.unpack(endian + "I", tiff[4:8])[0]
    if ifd_offset + 2 > len(tiff):
        return {}
    count = struct.unpack(endian + "H", tiff[ifd_offset : ifd_offset + 2])[0]
    found = {}
    for index in range(min(count, 4096)):
        entry_offset = ifd_offset + 2 + index * 12
        if entry_offset + 12 > len(tiff):
            break
        tag, value_type = struct.unpack(endian + "HH", tiff[entry_offset : entry_offset + 4])
        if tag not in tags:
            continue
        if value_type == 3:
            found[tag] = struct.unpack(endian + "H", tiff[entry_offset + 8 : entry_offset + 10])[0]
        elif value_type == 4:
            found[tag] = struct.unpack(endian + "I", tiff[entry_offset + 8 : entry_offset + 12])[0]
        elif value_type == 2:
            length = struct.unpack(endian + "I", tiff[entry_offset + 4 : entry_offset + 8])[0]
            offset = _exif_value_offset(tiff, entry_offset, endian)
            if offset and 0 <= offset < len(tiff):
                found[tag] = tiff[offset : offset + min(length, 64)].rstrip(b"\x00")
    return found


def _tiff_dims(tiff):
    if tiff[:4] == b"II*\x00":
        endian = "<"
    elif tiff[:4] in (b"MM\x00*", b"II+\x00"):
        endian = ">" if tiff[:2] == b"MM" else "<"
    else:
        return 0, 0
    found = _tiff_find(tiff, {256, 257}, endian)
    return safe_int(found.get(256)), safe_int(found.get(257))


def _exif_date_taken(segment):
    if len(segment) < 20 or segment[:6] != b"Exif\x00\x00":
        return ""
    tiff = segment[6:]
    if tiff[:4] == b"II*\x00":
        endian = "<"
    elif tiff[:4] in (b"MM\x00*", b"II+\x00"):
        endian = ">"
    else:
        return ""
    if len(tiff) < 8:
        return ""
    ifd_offset = struct.unpack(endian + "I", tiff[4:8])[0]
    if ifd_offset + 2 > len(tiff):
        return ""
    count = struct.unpack(endian + "H", tiff[ifd_offset : ifd_offset + 2])[0]
    exif_ifd = 0
    for index in range(min(count, 4096)):
        entry_offset = ifd_offset + 2 + index * 12
        if entry_offset + 12 > len(tiff):
            break
        tag = struct.unpack(endian + "H", tiff[entry_offset : entry_offset + 2])[0]
        if tag == 0x8769:
            exif_ifd = _exif_value_offset(tiff, entry_offset, endian) or 0
            break
    if not exif_ifd or exif_ifd + 2 > len(tiff):
        return ""
    exif_count = struct.unpack(endian + "H", tiff[exif_ifd : exif_ifd + 2])[0]
    for index in range(min(exif_count, 4096)):
        entry_offset = exif_ifd + 2 + index * 12
        if entry_offset + 12 > len(tiff):
            break
        tag = struct.unpack(endian + "H", tiff[entry_offset : entry_offset + 2])[0]
        if tag not in (0x9003, 0x9004, 0x0132):
            continue
        length = struct.unpack(endian + "I", tiff[entry_offset + 4 : entry_offset + 8])[0]
        offset = _exif_value_offset(tiff, entry_offset, endian)
        if offset is None:
            continue
        if offset + min(length, 32) > len(tiff):
            continue
        raw = tiff[offset : offset + min(length, 32)].split(b"\x00")[0]
        try:
            text = raw.decode("ascii", "ignore").strip()
        except Exception:
            continue
        if len(text) >= 10 and text[4] in ":-":
            return text
    return ""


def _jpeg_info(head):
    info = MediaInfo(source="header")
    position = 2
    length = len(head)
    while position + 3 < length:
        if head[position] != 0xFF:
            position += 1
            continue
        marker = head[position + 1]
        if marker == 0xFF:
            position += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            position += 2
            continue
        if marker == 0xDA:
            break
        segment_length = int.from_bytes(head[position + 2 : position + 4], "big")
        if segment_length < 2:
            break
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if position + 9 <= length:
                info.height = int.from_bytes(head[position + 5 : position + 7], "big")
                info.width = int.from_bytes(head[position + 7 : position + 9], "big")
        elif marker == 0xE1 and head[position + 4 : position + 10] == b"Exif\x00\x00":
            info.date_taken = _exif_date_taken(head[position + 4 : position + 2 + segment_length])
        position += 2 + segment_length
    return info


def _png_info(head):
    info = MediaInfo(source="header")
    if len(head) >= 24 and head[12:16] == b"IHDR":
        info.width = int.from_bytes(head[16:20], "big")
        info.height = int.from_bytes(head[20:24], "big")
    return info


def _gif_info(head):
    info = MediaInfo(source="header")
    if len(head) >= 10:
        info.width = int.from_bytes(head[6:8], "little")
        info.height = int.from_bytes(head[8:10], "little")
    return info


def _bmp_info(head):
    info = MediaInfo(source="header")
    if len(head) >= 26:
        info.width = abs(int.from_bytes(head[18:22], "little", signed=True))
        info.height = abs(int.from_bytes(head[22:26], "little", signed=True))
    return info


def _webp_info(head):
    info = MediaInfo(source="header")
    position = 12
    while position + 8 <= len(head):
        fourcc = head[position : position + 4]
        chunk_size = int.from_bytes(head[position + 4 : position + 8], "little")
        payload = position + 8
        if fourcc == b"VP8X" and payload + 10 <= len(head):
            info.width = 1 + int.from_bytes(head[payload + 4 : payload + 7], "little")
            info.height = 1 + int.from_bytes(head[payload + 7 : payload + 10], "little")
            return info
        if fourcc == b"VP8L" and payload + 5 <= len(head):
            bits = int.from_bytes(head[payload + 1 : payload + 5], "little")
            info.width = (bits & 0x3FFF) + 1
            info.height = ((bits >> 14) & 0x3FFF) + 1
            return info
        if fourcc == b"VP8 " and payload + 10 <= len(head):
            info.width = int.from_bytes(head[payload + 6 : payload + 8], "little") & 0x3FFF
            info.height = int.from_bytes(head[payload + 8 : payload + 10], "little") & 0x3FFF
            return info
        position = payload + chunk_size + (chunk_size & 1)
    return info


def walk_mp4_boxes(handle, start, end, limit=20000):
    """Iterate ISO base media file format boxes between start and end."""
    boxes = []
    position = start
    truncated = False
    count = 0
    while position < end:
        count += 1
        if count > limit:
            break
        handle.seek(position)
        header = handle.read(8)
        if len(header) < 8:
            truncated = True
            break
        size, fourcc = struct.unpack(">I4s", header)
        header_length = 8
        if size == 1:
            extended = handle.read(8)
            if len(extended) < 8:
                truncated = True
                break
            size = struct.unpack(">Q", extended)[0]
            header_length = 16
        elif size == 0:
            size = end - position
        if size < header_length or position + size > end:
            truncated = True
            break
        boxes.append((fourcc, position, size, header_length))
        position += size
    return boxes, truncated


def _mp4_moov_info(handle, start, end, info, depth=0):
    if depth > 6:
        return
    boxes, _ = walk_mp4_boxes(handle, start, end)
    for fourcc, position, size, header_length in boxes:
        payload = position + header_length
        if fourcc == b"mvhd":
            handle.seek(payload)
            data = handle.read(min(size - header_length, 128))
            if len(data) >= 4:
                version = data[0]
                if version == 1 and len(data) >= 32:
                    timescale = int.from_bytes(data[20:24], "big")
                    duration = int.from_bytes(data[24:32], "big")
                    created = int.from_bytes(data[4:12], "big")
                elif len(data) >= 20:
                    timescale = int.from_bytes(data[12:16], "big")
                    duration = int.from_bytes(data[16:20], "big")
                    created = int.from_bytes(data[4:8], "big")
                else:
                    timescale = duration = created = 0
                if timescale and duration and duration != 0xFFFFFFFF:
                    info.duration = duration / float(timescale)
                if created > 0 and not info.date_taken:
                    try:
                        moment = datetime.datetime(1904, 1, 1) + datetime.timedelta(seconds=created)
                        if 1970 <= moment.year <= 2200:
                            info.date_taken = moment.strftime("%Y:%m:%d %H:%M:%S")
                    except (OverflowError, ValueError):
                        pass
        elif fourcc == b"tkhd":
            handle.seek(payload)
            data = handle.read(min(size - header_length, 120))
            if len(data) >= 4:
                version = data[0]
                if version == 1 and len(data) >= 96:
                    width = int.from_bytes(data[88:92], "big") >> 16
                    height = int.from_bytes(data[92:96], "big") >> 16
                elif len(data) >= 84:
                    width = int.from_bytes(data[76:80], "big") >> 16
                    height = int.from_bytes(data[80:84], "big") >> 16
                else:
                    width = height = 0
                if width and height and width * height > info.width * info.height:
                    info.width = width
                    info.height = height
        elif fourcc in (b"trak", b"moov", b"mdia", b"minf", b"stbl"):
            _mp4_moov_info(handle, payload, payload + size - header_length, info, depth + 1)


def mp4_structure(path, size):
    """Return a list of structural issues for an ISO media container."""
    issues = []
    try:
        with open(path, "rb") as handle:
            boxes, truncated = walk_mp4_boxes(handle, 0, size)
    except OSError as exc:
        return [
            {
                "code": "unreadable",
                "severity": ISSUE_HIGH,
                "detail": truncate_text(exc),
            }
        ]
    names = {fourcc for fourcc, _, _, _ in boxes}
    if truncated:
        issues.append(
            {
                "code": "container_truncated",
                "severity": ISSUE_HIGH,
                "detail": "box structure ends before the file does; the download or copy was cut short",
            }
        )
    if b"moov" not in names:
        issues.append(
            {
                "code": "missing_moov",
                "severity": ISSUE_HIGH,
                "detail": "no moov atom found; the file cannot be played because its index is missing",
            }
        )
    if not names:
        issues.append(
            {
                "code": "no_boxes",
                "severity": ISSUE_HIGH,
                "detail": "no container boxes could be parsed",
            }
        )
    return issues


def _flac_info(head):
    info = MediaInfo(source="header", codec="flac")
    if len(head) < 42:
        return info
    position = 4
    while position + 4 <= len(head):
        block_header = head[position]
        block_type = block_header & 0x7F
        block_length = int.from_bytes(head[position + 1 : position + 4], "big")
        payload = position + 4
        if block_type == 0 and payload + 34 <= len(head):
            data = head[payload : payload + 34]
            packed = int.from_bytes(data[10:18], "big")
            sample_rate = (packed >> 44) & 0xFFFFF
            total_samples = packed & 0xFFFFFFFFF
            if sample_rate:
                info.duration = total_samples / float(sample_rate) if total_samples else 0.0
            break
        if block_header & 0x80:
            break
        position = payload + block_length
    return info


MP3_BITRATES = {
    (1, 1): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0],
    (1, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0],
    (1, 3): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0],
    (2, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256, 0],
    (2, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0],
    (2, 3): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0],
}

MP3_SAMPLE_RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def _mp3_frame(head, offset):
    if offset + 4 > len(head):
        return None
    b1, b2, b3, _b4 = head[offset : offset + 4]
    if b1 != 0xFF or (b2 & 0xE0) != 0xE0:
        return None
    version_bits = (b2 >> 3) & 0x03
    layer_bits = (b2 >> 1) & 0x03
    if version_bits == 1 or layer_bits == 0:
        return None
    bitrate_index = (b3 >> 4) & 0x0F
    rate_index = (b3 >> 2) & 0x03
    if rate_index == 3 or bitrate_index in (0, 15):
        return None
    version_key = 1 if version_bits == 3 else 2
    table = MP3_BITRATES.get((version_key, layer_bits))
    rates = MP3_SAMPLE_RATES.get(version_bits)
    if not table or not rates:
        return None
    bitrate = table[bitrate_index] * 1000
    sample_rate = rates[rate_index]
    frame_samples = 1152 if version_bits == 3 else 576
    if layer_bits != 1:
        frame_samples = 1152 if layer_bits == 3 else 1152
    return {
        "bitrate": bitrate,
        "sample_rate": sample_rate,
        "frame_samples": frame_samples,
    }


def _mp3_info(head, size):
    info = MediaInfo(source="header", codec="mp3")
    audio_start = 0
    if head[:3] == b"ID3" and len(head) >= 10:
        tag_size = (
            ((head[6] & 0x7F) << 21)
            | ((head[7] & 0x7F) << 14)
            | ((head[8] & 0x7F) << 7)
            | (head[9] & 0x7F)
        )
        audio_start = 10 + tag_size
    frame = None
    frame_offset = audio_start
    limit = min(len(head) - 4, audio_start + 65536)
    while frame_offset < limit:
        frame = _mp3_frame(head, frame_offset)
        if frame:
            break
        frame_offset += 1
    if not frame:
        return info
    info.bitrate = frame["bitrate"]
    search_end = min(len(head), frame_offset + 256)
    marker = head.find(b"Xing", frame_offset, search_end)
    if marker < 0:
        marker = head.find(b"Info", frame_offset, search_end)
    if marker >= 0 and marker + 12 <= len(head):
        flags = int.from_bytes(head[marker + 4 : marker + 8], "big")
        if flags & 0x1:
            frames = int.from_bytes(head[marker + 8 : marker + 12], "big")
            if frames:
                info.duration = frames * frame["frame_samples"] / float(frame["sample_rate"])
    if not info.duration and info.bitrate and size > audio_start:
        info.duration = (size - audio_start) * 8 / float(info.bitrate)
    return info


def _wav_info(head, size):
    info = MediaInfo(source="header", codec="wav")
    if len(head) < 44 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return info
    position = 12
    byte_rate = 0
    data_offset = 0
    while position + 8 <= len(head):
        fourcc = head[position : position + 4]
        chunk_size = int.from_bytes(head[position + 4 : position + 8], "little")
        payload = position + 8
        if fourcc == b"fmt " and payload + 16 <= len(head):
            byte_rate = int.from_bytes(head[payload + 8 : payload + 12], "little")
        elif fourcc == b"data":
            data_offset = payload
            if byte_rate:
                info.duration = (size - data_offset) / float(byte_rate) if byte_rate else 0.0
            break
        position = payload + chunk_size + (chunk_size & 1)
    return info


def probe_header(path, extension, head, tail, size):
    """Derive technical properties from file headers without external tools."""
    if extension in ("jpg", "jpeg", "jpe", "jfif"):
        return _jpeg_info(head)
    if extension == "png":
        return _png_info(head)
    if extension == "gif":
        return _gif_info(head)
    if extension in ("bmp", "dib"):
        return _bmp_info(head)
    if extension == "webp":
        return _webp_info(head)
    if extension in TIFF_EXTS:
        width, height = _tiff_dims(head[: min(len(head), 262144)])
        return MediaInfo(width=width, height=height, source="header")
    if extension in FTYP_EXTS:
        try:
            with open(path, "rb") as handle:
                info = MediaInfo(source="header")
                boxes, _ = walk_mp4_boxes(handle, 0, size)
                for fourcc, position, box_size, header_length in boxes:
                    if fourcc == b"moov":
                        _mp4_moov_info(
                            handle,
                            position + header_length,
                            position + box_size,
                            info,
                        )
                        break
        except OSError:
            return MediaInfo()
        if info.duration and size:
            info.bitrate = int(size * 8 / info.duration)
        return info
    if extension == "flac":
        return _flac_info(head)
    if extension == "mp3":
        return _mp3_info(head, size)
    if extension == "wav":
        return _wav_info(head, size)
    return MediaInfo()


def _zero_filled(head, tail, size):
    if size <= 0:
        return False
    if head.strip(b"\x00"):
        return False
    if tail is head or not tail:
        return True
    return not tail.strip(b"\x00")


def _riff_issues(head, size):
    issues = []
    if len(head) < 12 or head[:4] != b"RIFF":
        issues.append(
            {
                "code": "riff_header_invalid",
                "severity": ISSUE_HIGH,
                "detail": "file does not start with a RIFF header",
            }
        )
        return issues
    declared = int.from_bytes(head[4:8], "little")
    expected = declared + 8
    if abs(expected - size) > 64:
        issues.append(
            {
                "code": "riff_size_mismatch",
                "severity": ISSUE_HIGH,
                "detail": "RIFF header declares %d bytes but the file is %d bytes; the file is truncated"
                % (expected, size),
            }
        )
    return issues


def _jpeg_issues(head, tail, size):
    issues = []
    if size < 125:
        issues.append(
            {
                "code": "file_too_small",
                "severity": ISSUE_HIGH,
                "detail": "JPEG file is only %d bytes, far below a usable image" % size,
            }
        )
    if not head.startswith(b"\xff\xd8\xff"):
        issues.append(
            {
                "code": "jpeg_missing_soi",
                "severity": ISSUE_HIGH,
                "detail": "missing JPEG start-of-image marker",
            }
        )
    if not tail.rstrip(b"\x00").endswith(b"\xff\xd9"):
        issues.append(
            {
                "code": "jpeg_missing_eoi",
                "severity": ISSUE_HIGH,
                "detail": "missing JPEG end-of-image marker; the image data is incomplete",
            }
        )
    if b"\xff\xc0" not in head and b"\xff\xc2" not in head:
        issues.append(
            {
                "code": "jpeg_missing_sof",
                "severity": ISSUE_MEDIUM,
                "detail": "no frame header was found in the first %d bytes" % min(size, HEAD_BYTES),
            }
        )
    return issues


def _png_issues(head, tail):
    issues = []
    if not head.startswith(b"\x89PNG\r\n\x1a\n"):
        issues.append(
            {
                "code": "png_bad_signature",
                "severity": ISSUE_HIGH,
                "detail": "missing PNG signature",
            }
        )
    if b"IEND" not in tail:
        issues.append(
            {
                "code": "png_missing_iend",
                "severity": ISSUE_HIGH,
                "detail": "missing IEND chunk; the image is truncated",
            }
        )
    return issues


def _gif_issues(tail):
    issues = []
    stripped = tail.rstrip(b"\x00")
    if not stripped or stripped[-1:] != b"\x3b":
        issues.append(
            {
                "code": "gif_missing_trailer",
                "severity": ISSUE_HIGH,
                "detail": "missing GIF trailer byte; the file is truncated",
            }
        )
    return issues


def detect_type(head):
    """Guess which media type a header actually belongs to."""
    for extension, magics in PLAIN_MAGIC.items():
        if any(head.startswith(magic) for magic in magics):
            return extension
    if len(head) >= 12 and head[:4] == b"RIFF":
        riff = head[8:12]
        if riff == b"WAVE":
            return "wav"
        if riff == b"AVI ":
            return "avi"
        if riff == b"WEBP":
            return "webp"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "mp4"
    if len(head) >= 4 and head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3"
    return ""


def validate_file(entry, head, tail):
    """Return structural problems for one file."""
    issues = list(entry.issues)
    size = entry.size
    if size == 0:
        return issues
    if _zero_filled(head, tail, size):
        issues.append(
            {
                "code": "zero_filled",
                "severity": ISSUE_HIGH,
                "detail": "body samples are entirely zero bytes; the file holds no data",
            }
        )
        return issues
    extension = entry.ext
    if size < 16:
        issues.append(
            {
                "code": "file_too_small",
                "severity": ISSUE_HIGH,
                "detail": "file is only %d bytes" % size,
            }
        )
        return issues
    if magic_matches(extension, head) is False:
        alternative = detect_type(head)
        if alternative:
            issues.append(
                {
                    "code": "signature_mismatch",
                    "severity": ISSUE_MEDIUM,
                    "detail": "the .%s file actually holds %s data; it was renamed or mislabelled"
                    % (extension, alternative),
                }
            )
            return issues
        issues.append(
            {
                "code": "signature_mismatch",
                "severity": ISSUE_MEDIUM,
                "detail": "the .%s file does not start with the expected signature; it may be damaged"
                % extension,
            }
        )
    if extension in ("jpg", "jpeg", "jpe", "jfif"):
        issues.extend(_jpeg_issues(head, tail, size))
    elif extension == "png":
        issues.extend(_png_issues(head, tail))
    elif extension == "gif":
        issues.extend(_gif_issues(tail))
    elif extension in FTYP_EXTS:
        issues.extend(mp4_structure(entry.path, size))
    elif extension in RIFF_EXTS:
        issues.extend(_riff_issues(head, size))
    elif extension == "flac":
        if not head.startswith(b"fLaC"):
            issues.append(
                {
                    "code": "flac_bad_signature",
                    "severity": ISSUE_HIGH,
                    "detail": "missing FLAC stream marker",
                }
            )
    elif extension == "pdf":
        if b"%%EOF" not in tail:
            issues.append(
                {
                    "code": "pdf_missing_eof",
                    "severity": ISSUE_MEDIUM,
                    "detail": "missing %%EOF marker; the document may be truncated",
                }
            )
    return issues


def ffprobe_path():
    return shutil.which("ffprobe")


def ffprobe_probe(path, timeout=30):
    """Inspect a file with ffprobe when it is installed."""
    binary = ffprobe_path()
    if not binary:
        return None, None
    command = [
        binary,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        path,
    ]
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, {"code": "ffprobe_failed", "severity": ISSUE_MEDIUM, "detail": truncate_text(exc)}
    stderr = completed.stderr.decode("utf-8", "replace").strip()
    if completed.returncode != 0:
        detail = truncate_text(stderr or "ffprobe could not decode the file")
        return None, {"code": "ffprobe_rejected", "severity": ISSUE_HIGH, "detail": detail}
    try:
        payload = json.loads(completed.stdout.decode("utf-8", "replace") or "{}")
    except ValueError:
        return None, None
    info = MediaInfo(source="ffprobe")
    for stream in payload.get("streams", []):
        if stream.get("codec_type") == "video":
            width = safe_int(stream.get("width"))
            height = safe_int(stream.get("height"))
            if width and height and width * height > info.pixels:
                info.width = width
                info.height = height
                info.codec = stream.get("codec_name", "") or info.codec
        elif stream.get("codec_type") == "audio" and not info.codec:
            info.codec = stream.get("codec_name", "")
    fmt = payload.get("format", {}) or {}
    duration = fmt.get("duration")
    if duration:
        try:
            info.duration = float(duration)
        except (TypeError, ValueError):
            info.duration = 0.0
    bit_rate = fmt.get("bit_rate")
    if bit_rate:
        info.bitrate = safe_int(bit_rate)
    tags = fmt.get("tags", {}) or {}
    for key in ("creation_time", "date", "com.apple.quicktime.creationdate"):
        if tags.get(key):
            info.date_taken = str(tags[key])[:19].replace("T", " ")
            break
    issue = None
    if stderr:
        lowered = stderr.lower()
        if any(word in lowered for word in ("error", "invalid", "corrupt", "truncat", "missing", "no such")):
            issue = {
                "code": "ffprobe_warning",
                "severity": ISSUE_MEDIUM,
                "detail": truncate_text(stderr),
            }
    return info, issue


CONFIG_KEYS = (
    "exclude",
    "skip_dirs",
    "min_size",
    "follow_symlinks",
    "fast",
    "jobs",
    "organize",
    "structure",
    "organize_dir",
    "mode",
    "scripts",
    "ffprobe",
    "include_review",
)


@dataclass
class Options:
    """Fully resolved run configuration."""

    roots: list
    out_dir: str
    exclude: list = field(default_factory=list)
    skip_dirs: list = field(default_factory=lambda: list(DEFAULT_SKIP_DIRS))
    min_size: int = 0
    follow_symlinks: bool = False
    fast: bool = False
    jobs: int = 0
    organize: bool = True
    structure: str = "{kind}/{year}"
    organize_dir: str = ""
    mode: str = "quarantine"
    scripts: str = "auto"
    ffprobe: str = "auto"
    include_review: bool = False
    verbose: bool = False


def default_config():
    return {
        "exclude": [],
        "skip_dirs": list(DEFAULT_SKIP_DIRS),
        "min_size": 0,
        "follow_symlinks": False,
        "fast": False,
        "jobs": 0,
        "organize": True,
        "structure": "{kind}/{year}",
        "organize_dir": "",
        "mode": "quarantine",
        "scripts": "auto",
        "ffprobe": "auto",
        "include_review": False,
    }


def load_config(path, warnings):
    """Read a JSON configuration file into the default configuration."""
    config = default_config()
    if not path:
        return config
    with open(path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    if not isinstance(raw, dict):
        raise ValueError("configuration file must contain a JSON object")
    for key, value in raw.items():
        if key not in CONFIG_KEYS:
            warnings.append("ignoring unknown configuration key %r" % key)
            continue
        if key == "min_size":
            value = parse_size(value)
        if key in ("exclude", "skip_dirs") and isinstance(value, str):
            value = [value]
        config[key] = value
    return config


def effective_jobs(requested):
    if requested and requested > 0:
        return requested
    return max(1, min(8, (os.cpu_count() or 2)))


def scan(options, skip_paths):
    """Walk every root and collect files and directories."""
    result = ScanResult()
    roots = [normalize_root(root) for root in options.roots]
    labels = unique_labels(roots)
    skip_norm = {os.path.normcase(os.path.normpath(path)) for path in skip_paths if path}
    skip_names = set(options.skip_dirs or [])
    result.roots = [{"path": root, "label": label} for root, label in zip(roots, labels)]
    for root, label in zip(roots, labels):
        if not os.path.isdir(root):
            record_error(
                result.errors,
                root,
                "scan",
                FileNotFoundError("root does not exist or is not a directory"),
            )
            continue
        walk_root(root, label, options, skip_names, skip_norm, result)
    result.entries.sort(key=lambda entry: entry.path)
    result.dirs.sort(key=lambda item: (item.depth, item.path))
    return result


def walk_root(root, label, options, skip_names, skip_norm, result):
    visited = set()
    dir_infos = {}
    try:
        root_stat = os.stat(root)
        visited.add((root_stat.st_dev, root_stat.st_ino))
    except OSError as exc:
        record_error(result.errors, root, "stat", exc)
    pending = [(root, 0)]
    while pending:
        path, depth = pending.pop()
        if os.path.normcase(os.path.normpath(path)) in skip_norm:
            continue
        try:
            with os.scandir(path) as iterator:
                children = sorted(iterator, key=lambda item: item.name.lower())
        except OSError as exc:
            dir_infos[path] = DirInfo(
                path=path,
                root=root,
                root_label=label,
                rel=relative_posix(path, root),
                depth=depth,
                readable=False,
            )
            record_error(result.errors, path, "list", exc)
            continue
        info = DirInfo(
            path=path,
            root=root,
            root_label=label,
            rel=relative_posix(path, root),
            depth=depth,
            entries=len(children),
        )
        dir_infos[path] = info
        for child in children:
            child_path = child.path
            try:
                is_link = child.is_symlink()
            except OSError:
                is_link = False
            if is_link and not options.follow_symlinks:
                result.notes.append({"kind": "symlink_skipped", "path": child_path})
                result.skipped += 1
                continue
            try:
                is_directory = child.is_dir(follow_symlinks=options.follow_symlinks)
            except OSError as exc:
                record_error(result.errors, child_path, "inspect", exc)
                continue
            if is_directory:
                if child.name in skip_names:
                    continue
                if os.path.normcase(os.path.normpath(child_path)) in skip_norm:
                    continue
                try:
                    child_stat = child.stat(follow_symlinks=options.follow_symlinks)
                except OSError as exc:
                    record_error(result.errors, child_path, "stat directory", exc)
                    continue
                key = (child_stat.st_dev, child_stat.st_ino)
                if key in visited:
                    result.notes.append({"kind": "directory_already_visited", "path": child_path})
                    continue
                visited.add(key)
                pending.append((child_path, depth + 1))
                continue
            rel = relative_posix(child_path, root)
            if options.exclude and (matches_any(rel, options.exclude) or matches_any(child.name, options.exclude)):
                result.skipped += 1
                continue
            try:
                child_stat = child.stat(follow_symlinks=options.follow_symlinks)
            except OSError as exc:
                record_error(result.errors, child_path, "stat file", exc)
                continue
            if not stat.S_ISREG(child_stat.st_mode):
                result.notes.append({"kind": "not_a_regular_file", "path": child_path})
                continue
            if child_stat.st_size < options.min_size:
                result.skipped += 1
                continue
            extension = extension_of(child.name)
            result.entries.append(
                Entry(
                    path=child_path,
                    root=root,
                    root_label=label,
                    rel=rel,
                    size=child_stat.st_size,
                    mtime=child_stat.st_mtime,
                    ext=extension,
                    kind=kind_for_extension(extension),
                    dev=child_stat.st_dev,
                    ino=child_stat.st_ino,
                    depth=depth,
                )
            )
            info.files_under += 1
            info.bytes_under += child_stat.st_size
    for current in sorted(dir_infos.values(), key=lambda item: item.depth, reverse=True):
        parent = dir_infos.get(os.path.dirname(current.path))
        if parent is None:
            continue
        parent.files_under += current.files_under
        parent.bytes_under += current.bytes_under
        if not current.readable or current.unreadable_below:
            parent.unreadable_below = True
    result.dirs.extend(dir_infos.values())


def sample_hash(path, size):
    digest = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as handle:
        if size <= SAMPLE_BYTES * 2:
            digest.update(handle.read(size))
        else:
            digest.update(handle.read(SAMPLE_BYTES))
            handle.seek(size - SAMPLE_BYTES)
            digest.update(handle.read(SAMPLE_BYTES))
    return digest.hexdigest()


def full_hash(path):
    digest = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def map_parallel(function, items, jobs):
    if not items:
        return []
    if jobs <= 1 or len(items) < 2:
        return [function(item) for item in items]
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        return list(executor.map(function, items))


def inspect_entry(entry, options, use_ffprobe):
    """Read headers, probe media properties and validate structure."""
    if entry.size == 0:
        return
    try:
        head, tail = read_head_tail(entry.path, entry.size)
    except OSError as exc:
        entry.unreadable = True
        entry.issues.append(
            {"code": "unreadable", "severity": ISSUE_HIGH, "detail": truncate_text(exc)}
        )
        return
    entry.media = probe_header(entry.path, entry.ext, head, tail, entry.size)
    entry.issues.extend(validate_file(entry, head, tail))
    if use_ffprobe and entry.kind in ("image", "video", "audio"):
        info, issue = ffprobe_probe(entry.path)
        if issue:
            entry.issues.append(issue)
        if info is not None:
            if not info.width or not info.height:
                info.width = entry.media.width
                info.height = entry.media.height
            if not info.date_taken:
                info.date_taken = entry.media.date_taken
            entry.media = info


def find_duplicate_sets(entries, options, jobs):
    """Group byte-identical files, returning (sets, hardlink groups)."""
    by_size = {}
    for entry in entries:
        if entry.size <= 0 or entry.unreadable:
            continue
        by_size.setdefault(entry.size, []).append(entry)
    hardlinks = []
    candidates = []
    for bucket in by_size.values():
        by_inode = {}
        for entry in bucket:
            by_inode.setdefault((entry.dev, entry.ino), []).append(entry)
        for paths in by_inode.values():
            if len(paths) > 1:
                hardlinks.append(sorted(paths, key=lambda item: item.path))
        distinct = [paths[0] for paths in by_inode.values()]
        if len(distinct) > 1:
            candidates.extend(distinct)
    if not candidates:
        return [], hardlinks

    def compute_sample(entry):
        try:
            return sample_hash(entry.path, entry.size)
        except OSError as exc:
            entry.unreadable = True
            entry.issues.append(
                {"code": "unreadable", "severity": ISSUE_HIGH, "detail": truncate_text(exc)}
            )
            return ""

    for entry, value in zip(candidates, map_parallel(compute_sample, candidates, jobs)):
        entry.sample_hash = value
    by_sample = {}
    for entry in candidates:
        if entry.sample_hash:
            by_sample.setdefault((entry.size, entry.sample_hash), []).append(entry)

    sets = []
    for bucket in by_sample.values():
        if len(bucket) < 2:
            continue
        if options.fast:
            sets.append((sorted(bucket, key=lambda item: item.path), "sample"))
            continue

        def compute_full(entry):
            try:
                return full_hash(entry.path)
            except OSError as exc:
                entry.unreadable = True
                entry.issues.append(
                    {"code": "unreadable", "severity": ISSUE_HIGH, "detail": truncate_text(exc)}
                )
                return ""

        for entry, value in zip(bucket, map_parallel(compute_full, bucket, jobs)):
            entry.full_hash = value
        by_hash = {}
        for entry in bucket:
            if entry.full_hash:
                by_hash.setdefault(entry.full_hash, []).append(entry)
        for members in by_hash.values():
            if len(members) > 1:
                sets.append((sorted(members, key=lambda item: item.path), "full"))
    return sets, hardlinks


def _distinct(values):
    cleaned = set()
    for value in values:
        cleaned.add(round(float(value), 3))
    return len(cleaned) > 1


def _dims(entry):
    media = entry.media
    return "%dx%d" % (media.width, media.height) if media.width and media.height else "unknown size"


def _issue_penalty(entry):
    penalty = 0
    codes = []
    for issue in entry.issues:
        weight = 30 if issue.get("severity") == ISSUE_HIGH else 10
        penalty += weight
        codes.append(issue.get("code", "issue"))
    return penalty, codes


def score_candidates(members):
    """Score each candidate and record a human readable reason per point."""
    results = [{"entry": member, "score": 0, "reasons": []} for member in members]

    pixels = [item["entry"].media.pixels for item in results]
    best_pixels = max(pixels) if pixels else 0
    if best_pixels > 0 and _distinct(pixels):
        for item in results:
            entry = item["entry"]
            points = int(round(40 * entry.media.pixels / best_pixels))
            item["score"] += points
            if entry.media.pixels == best_pixels:
                item["reasons"].append("+%d highest resolution in the group (%s)" % (points, _dims(entry)))
            else:
                item["reasons"].append(
                    "+%d resolution %s is below the best copy at %s"
                    % (
                        points,
                        _dims(entry),
                        _dims(next(candidate["entry"] for candidate in results if candidate["entry"].media.pixels == best_pixels)),
                    )
                )

    durations = [item["entry"].media.duration for item in results]
    best_duration = max(durations) if durations else 0
    if best_duration > 0 and _distinct(durations):
        for item in results:
            entry = item["entry"]
            value = entry.media.duration
            points = int(round(25 * value / best_duration)) if value else 0
            item["score"] += points
            if value >= best_duration * 0.999:
                item["reasons"].append("+%d longest runtime %s" % (points, format_duration(value)))
            else:
                item["reasons"].append(
                    "+%d runtime %s is shorter than the longest copy at %s, so it may be cut off early"
                    % (points, format_duration(value) if value else "unknown", format_duration(best_duration))
                )

    bitrates = [item["entry"].media.bitrate for item in results]
    best_bitrate = max(bitrates) if bitrates else 0
    if best_bitrate > 0 and _distinct(bitrates):
        for item in results:
            entry = item["entry"]
            points = int(round(20 * entry.media.bitrate / best_bitrate)) if entry.media.bitrate else 0
            item["score"] += points
            if entry.media.bitrate == best_bitrate:
                item["reasons"].append("+%d highest bitrate %s/s" % (points, human_bytes(entry.media.bitrate)))
            elif entry.media.bitrate:
                item["reasons"].append(
                    "+%d bitrate %s/s is lower than the best copy at %s/s"
                    % (points, human_bytes(entry.media.bitrate), human_bytes(best_bitrate))
                )
            else:
                item["reasons"].append("+0 bitrate could not be read from this file")

    ranks = [CODEC_RANK.get(item["entry"].ext, 2) for item in results]
    if _distinct(ranks):
        best_rank = min(ranks)
        best_entry = next(item["entry"] for item in results if CODEC_RANK.get(item["entry"].ext, 2) == best_rank)
        for item in results:
            entry = item["entry"]
            rank = CODEC_RANK.get(entry.ext, 2)
            points = max(0, 15 - 5 * (rank - best_rank))
            item["score"] += points
            if rank == best_rank:
                item["reasons"].append("+%d format .%s is preferred for quality and compatibility" % (points, entry.ext))
            else:
                item["reasons"].append(
                    "+%d format .%s ranks below .%s for quality"
                    % (points, entry.ext, best_entry.ext)
                )

    for item in results:
        entry = item["entry"]
        stem = os.path.splitext(entry.name)[0]
        if COPY_NAME_RE.search(stem):
            item["score"] -= 8
            item["reasons"].append("-8 filename looks like a copy (%s)" % entry.name)
        else:
            item["score"] += 5
            item["reasons"].append("+5 clean filename without copy markers")
        if entry.depth <= 1:
            item["score"] += 3
            item["reasons"].append("+3 stored near the top of the tree")
        elif entry.depth >= 4:
            item["score"] -= 3
            item["reasons"].append("-3 buried %d folders deep" % entry.depth)

    times = [item["entry"].mtime for item in results]
    newest = max(times)
    oldest = min(times)
    if newest > oldest:
        span = newest - oldest
        for item in results:
            ratio = (item["entry"].mtime - oldest) / span
            points = int(round(10 * ratio))
            item["score"] += points
            if item["entry"].mtime >= newest:
                item["reasons"].append("+%d most recently modified copy (%s)" % (points, format_mtime(item["entry"].mtime)))
            elif points:
                item["reasons"].append(
                    "+%d older modification time (%s)" % (points, format_mtime(item["entry"].mtime))
                )

    for item in results:
        entry = item["entry"]
        penalty, codes = _issue_penalty(entry)
        if penalty:
            item["score"] -= penalty
            item["reasons"].append(
                "-%d structural problems detected (%s)" % (penalty, ", ".join(sorted(set(codes))))
            )
        elif entry.media.source != "none" and (entry.media.width or entry.media.duration):
            item["score"] += 5
            item["reasons"].append("+5 media metadata read successfully, so the file is intact")
    return results


def format_mtime(value):
    try:
        return datetime.datetime.fromtimestamp(value).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return "unknown date"


def rank_candidates(members):
    scored = score_candidates(members)
    scored.sort(key=lambda item: (-item["score"], len(item["entry"].path), item["entry"].path))
    return scored


def build_duplicate_groups(sets, options):
    groups = []
    for index, (members, confidence) in enumerate(sets, start=1):
        scored = rank_candidates(members)
        keeper = scored[0]
        size = members[0].size
        notes = []
        if confidence == "full":
            notes.append("every copy is byte identical (BLAKE2b of the full file matches)")
        else:
            notes.append(
                "matched on size and head/tail samples only (fast mode); verify before deleting"
            )
        if all(not member.issues for member in members):
            notes.append("all copies pass structural checks")
        groups.append(
            {
                "id": "dup-%04d" % index,
                "confidence": confidence,
                "review_only": confidence != "full",
                "size": size,
                "count": len(members),
                "wasted_bytes": size * (len(members) - 1),
                "hash": members[0].full_hash or members[0].sample_hash,
                "notes": notes,
                "keeper": {
                    "path": keeper["entry"].path,
                    "score": keeper["score"],
                    "reasons": keeper["reasons"],
                },
                "copies": [
                    {
                        "path": item["entry"].path,
                        "score": item["score"],
                        "reasons": item["reasons"],
                    }
                    for item in scored[1:]
                ],
            }
        )
    groups.sort(key=lambda group: (-group["wasted_bytes"], group["keeper"]["path"]))
    return groups


def normalize_stem(name):
    stem = os.path.splitext(name)[0].lower()
    stem = stem.replace("_", " ").replace(".", " ")
    stem = QUALITY_TOKEN_RE.sub(" ", stem)
    stem = re.sub(r"\bcopy\b|\(\s*\d+\s*\)|\[\s*\d+\s*\]|\b\d+ ?bit\b", " ", stem)
    stem = NAME_NOISE_RE.sub(" ", stem)
    return " ".join(stem.split())


def build_variant_groups(entries, duplicate_copies):
    """Group differently encoded versions of the same media for review only."""
    buckets = {}
    for entry in entries:
        if entry.path in duplicate_copies or entry.size <= 0 or entry.unreadable:
            continue
        if entry.kind not in ("image", "video", "audio"):
            continue
        key = normalize_stem(entry.name)
        if len(key) < 3:
            continue
        buckets.setdefault((entry.kind, key), []).append(entry)
    groups = []
    index = 0
    for (_kind, key), members in sorted(buckets.items()):
        if len(members) < 2:
            continue
        clusters = cluster_by_duration(members)
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            index += 1
            scored = rank_candidates(cluster)
            groups.append(
                {
                    "id": "var-%04d" % index,
                    "key": key,
                    "size": sum(member.size for member in cluster),
                    "count": len(cluster),
                    "review_only": True,
                    "notes": [
                        "these files share a name but are not byte identical; they look like "
                        "different encodings or resolutions of the same media"
                    ],
                    "keeper": {
                        "path": scored[0]["entry"].path,
                        "score": scored[0]["score"],
                        "reasons": scored[0]["reasons"],
                    },
                    "others": [
                        {
                            "path": item["entry"].path,
                            "score": item["score"],
                            "reasons": item["reasons"],
                        }
                        for item in scored[1:]
                    ],
                }
            )
    return groups


def cluster_by_duration(members):
    known = [member for member in members if member.media.duration > 0]
    unknown = [member for member in members if member.media.duration <= 0]
    if not known:
        return [members]
    known.sort(key=lambda member: member.media.duration)
    clusters = [[known[0]]]
    for member in known[1:]:
        reference = clusters[-1][-1].media.duration
        tolerance = max(3.0, 0.02 * max(reference, member.media.duration))
        if abs(member.media.duration - reference) <= tolerance:
            clusters[-1].append(member)
        else:
            clusters.append([member])
    if len(clusters) == 1 and unknown:
        clusters[0].extend(unknown)
    return clusters


def folder_date(entry):
    """Find a year/month token in the nearest folder name at or above the file."""
    current = entry.directory
    while True:
        name = os.path.basename(current)
        match = DATE_IN_NAME_RE.search(name)
        if match:
            year = match.group(1)
            month_match = re.search(year + r"[-_]?(0[1-9]|1[0-2])", name)
            month = month_match.group(1) if month_match else "unknown"
            return year, month, name
        if os.path.normcase(current) == os.path.normcase(entry.root):
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return "", "", ""


def resolve_date(entry):
    date_taken = (entry.media.date_taken or "").strip()
    if date_taken:
        match = re.match(r"(\d{4})[-:](\d{2})[-:](\d{2})", date_taken)
        if match and 1900 <= safe_int(match.group(1)) <= 2200:
            return match.group(1), match.group(2), "capture date %s from embedded metadata" % date_taken[:19]
    folder_year, folder_month, folder_name = folder_date(entry)
    if folder_year:
        return folder_year, folder_month, "year %s taken from the folder name %r" % (folder_year, folder_name)
    name_match = DATE_IN_NAME_RE.search(os.path.basename(entry.path))
    if name_match:
        year = name_match.group(1)
        month = "unknown"
        month_match = re.search(year + r"[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])", entry.name)
        if month_match:
            month = month_match.group(1)
        return year, month, "year %s taken from the filename" % year
    moment = datetime.datetime.fromtimestamp(entry.mtime)
    return moment.strftime("%Y"), moment.strftime("%m"), "year from the filesystem modification date"


def template_values(entry):
    reasons = []
    kind_dir = KIND_DIR.get(entry.kind, "Other")
    if entry.ext:
        reasons.append("kind=%s because the file is .%s" % (kind_dir, entry.ext))
    else:
        reasons.append("kind=%s because the file has no recognised extension" % kind_dir)
    year, month, year_reason = resolve_date(entry)
    reasons.append("year=%s (%s)" % (year, year_reason))
    if month != "unknown":
        reasons.append("month=%s from the same date" % month)
    stem = os.path.splitext(entry.name)[0]
    values = {
        "kind": kind_dir,
        "kind_lower": entry.kind,
        "year": year,
        "month": month if month != "unknown" else "00",
        "ext": entry.ext or "none",
        "root": entry.root_label,
        "stem": stem,
        "name": entry.name,
    }
    return values, reasons


def render_structure(template, values):
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", str(value))
    if "{" in rendered:
        raise ValueError("unknown placeholder in structure template %r" % template)
    parts = [part for part in rendered.replace("\\", "/").split("/") if part not in ("", ".", "..")]
    return parts


def unique_target(target, used):
    if os.path.normcase(target) not in used and not os.path.exists(target):
        return target
    stem, extension = os.path.splitext(target)
    counter = 2
    while True:
        candidate = "%s-%d%s" % (stem, counter, extension)
        if os.path.normcase(candidate) not in used and not os.path.exists(candidate):
            return candidate
        counter += 1


def plan_structure(options, entries, removed_paths):
    """Propose a tidier location for every file that is not being removed."""
    moves = []
    if not options.organize:
        return moves
    base_override = normalize_root(options.organize_dir) if options.organize_dir else ""
    used = set(os.path.normcase(os.path.normpath(entry.path)) for entry in entries)
    for entry in entries:
        if entry.path in removed_paths or entry.unreadable:
            continue
        values, reasons = template_values(entry)
        try:
            parts = render_structure(options.structure, values)
        except ValueError:
            parts = [KIND_DIR.get(entry.kind, "Other"), values["year"]]
            reasons.append("fell back to {kind}/{year} because the template is invalid")
        base = base_override or entry.root
        target_dir = os.path.join(base, *parts) if parts else base
        target = os.path.join(target_dir, entry.name)
        if os.path.normcase(os.path.normpath(target)) == os.path.normcase(os.path.normpath(entry.path)):
            continue
        target = unique_target(target, used)
        used.add(os.path.normcase(target))
        moves.append(
            {
                "source": entry.path,
                "target": target,
                "size": entry.size,
                "kind": entry.kind,
                "reasons": reasons,
            }
        )
    moves.sort(key=lambda move: (move["target"].lower(), move["source"]))
    for index, move in enumerate(moves, start=1):
        move["id"] = "move-%04d" % index
    return moves


def plan_emptied_folders(dir_infos, removal_paths, moves):
    """Folders that hold no files once the plan has run."""
    dirs = {info.path: info for info in dir_infos}
    remaining = {path: info.files_under for path, info in dirs.items()}
    changed = set(removal_paths) | set(move["source"] for move in moves)
    for path in changed:
        current = parent_dir(path)
        while current in dirs:
            remaining[current] = max(0, remaining[current] - 1)
            current = parent_dir(current)
    protected = set()
    for move in moves:
        current = parent_dir(move["target"])
        while True:
            protected.add(os.path.normcase(os.path.normpath(current)))
            parent = parent_dir(current)
            if parent == current:
                break
            current = parent
    emptied = []
    for path, info in dirs.items():
        if info.files_under == 0 or not info.readable or info.unreadable_below:
            continue
        if remaining.get(path, 0) > 0:
            continue
        if os.path.normcase(os.path.normpath(path)) in protected:
            continue
        emptied.append(
            {
                "path": path,
                "depth": info.depth,
                "reasons": ["every file in this folder is removed or moved by this plan"],
            }
        )
    emptied.sort(key=lambda item: (-item["depth"], item["path"]))
    return emptied


def unsupported_for_scripting(path):
    return any(character in path for character in ("\n", "\r", "\x00"))


def build_findings(options):
    """Run the full analysis and return everything the reports need."""
    warnings = []
    out_dir = normalize_root(options.out_dir)
    quarantine_dir = os.path.join(out_dir, "quarantine", timestamp_slug())
    scan_result = scan(options, [out_dir])
    entries = scan_result.entries
    jobs = effective_jobs(options.jobs)
    probe_binary = ffprobe_path()
    if options.ffprobe == "off":
        use_ffprobe = False
    elif options.ffprobe == "always" and not probe_binary:
        use_ffprobe = False
        warnings.append("ffprobe was requested but is not installed; using built-in header parsing")
    else:
        use_ffprobe = bool(probe_binary)

    for entry in entries:
        inspect_entry(entry, options, use_ffprobe)

    duplicate_sets, hardlinks = find_duplicate_sets(entries, options, jobs)
    duplicates = build_duplicate_groups(duplicate_sets, options)
    duplicate_copies = set()
    for group in duplicates:
        for copy in group["copies"]:
            duplicate_copies.add(copy["path"])
    variants = build_variant_groups(entries, duplicate_copies)

    empty_files = [
        {
            "path": entry.path,
            "size": entry.size,
            "mtime": entry.mtime,
            "reasons": ["-25 file contains no data at all (0 bytes)"],
        }
        for entry in entries
        if entry.size == 0
    ]
    empty_files.sort(key=lambda item: item["path"])

    empty_dirs = [
        {
            "path": info.path,
            "depth": info.depth,
            "reasons": [
                "folder holds no files at any depth"
                + (" and could not be read fully" if info.unreadable_below else "")
            ],
        }
        for info in scan_result.dirs
        if info.readable and not info.unreadable_below and info.files_under == 0
    ]
    root_paths = {os.path.normcase(os.path.normpath(root["path"])) for root in scan_result.roots}
    empty_dirs = [
        item
        for item in empty_dirs
        if os.path.normcase(os.path.normpath(item["path"])) not in root_paths
    ]
    empty_dirs.sort(key=lambda item: (-item["depth"], item["path"]))
    empty_paths = set(item["path"] for item in empty_files)

    corrupt = []
    for entry in entries:
        if entry.size == 0 or not entry.issues:
            continue
        severities = set(issue.get("severity", ISSUE_MEDIUM) for issue in entry.issues)
        severity = ISSUE_HIGH if ISSUE_HIGH in severities else ISSUE_MEDIUM
        corrupt.append(
            {
                "path": entry.path,
                "size": entry.size,
                "kind": entry.kind,
                "ext": entry.ext,
                "severity": severity,
                "review_only": severity != ISSUE_HIGH,
                "issues": entry.issues,
                "reasons": [
                    "-%d %s: %s"
                    % (
                        30 if issue.get("severity") == ISSUE_HIGH else 10,
                        issue.get("code", "issue"),
                        issue.get("detail", ""),
                    )
                    for issue in entry.issues
                ],
            }
        )
    corrupt.sort(key=lambda item: (item["severity"] != ISSUE_HIGH, item["path"]))

    removal_paths = set(empty_paths)
    for item in corrupt:
        if item["severity"] == ISSUE_HIGH or options.include_review:
            removal_paths.add(item["path"])
    for group in duplicates:
        if group["confidence"] == "full" or options.include_review:
            for copy in group["copies"]:
                removal_paths.add(copy["path"])

    moves = plan_structure(options, entries, removal_paths)
    emptied_dirs = plan_emptied_folders(scan_result.dirs, removal_paths, moves)
    root_path_set = {os.path.normcase(os.path.normpath(root["path"])) for root in scan_result.roots}
    emptied_dirs = [
        item for item in emptied_dirs if os.path.normcase(os.path.normpath(item["path"])) not in root_path_set
    ]
    unscriptable = [
        path
        for path in sorted(removal_paths | set(move["source"] for move in moves) | set(move["target"] for move in moves))
        if unsupported_for_scripting(path)
    ]
    if unscriptable:
        removal_paths = set(path for path in removal_paths if path not in unscriptable)
        moves = [move for move in moves if move["source"] not in unscriptable]
        warnings.append(
            "%d path(s) contain line breaks and were left out of the generated scripts" % len(unscriptable)
        )

    reclaimable = sum(
        group["wasted_bytes"] for group in duplicates if group["confidence"] == "full" or options.include_review
    )
    analysis = {
        "generated_at": iso_now(),
        "tool": TOOL,
        "version": VERSION,
        "options": options,
        "roots": scan_result.roots,
        "scan": {
            "files": len(entries),
            "directories": len(scan_result.dirs),
            "bytes": sum(entry.size for entry in entries),
            "skipped": scan_result.skipped,
            "errors": scan_result.errors,
            "notes": scan_result.notes[:200],
            "hardlink_groups": [
                {"paths": [entry.path for entry in group], "size": group[0].size}
                for group in hardlinks
            ],
        },
        "duplicates": duplicates,
        "variants": variants,
        "empty_files": empty_files,
        "empty_dirs": empty_dirs,
        "empty_dirs_after_plan": emptied_dirs,
        "corrupt": corrupt,
        "moves": moves,
        "removal_paths": removal_paths,
        "empty_paths": empty_paths,
        "quarantine_dir": quarantine_dir,
        "unscriptable": unscriptable,
        "warnings": warnings,
        "reclaimable_bytes": reclaimable,
        "use_ffprobe": use_ffprobe,
    }
    analysis["stats"] = compute_stats(analysis)
    return analysis


def compute_stats(analysis):
    duplicates = analysis["duplicates"]
    corrupt = analysis["corrupt"]
    return {
        "files_scanned": analysis["scan"]["files"],
        "directories_scanned": analysis["scan"]["directories"],
        "bytes_scanned": analysis["scan"]["bytes"],
        "duplicate_groups": len(duplicates),
        "duplicate_files": sum(group["count"] - 1 for group in duplicates),
        "duplicate_bytes": sum(group["wasted_bytes"] for group in duplicates),
        "variant_groups": len(analysis["variants"]),
        "empty_files": len(analysis["empty_files"]),
        "empty_dirs": len(analysis["empty_dirs"]),
        "empty_dirs_after_plan": len(analysis["empty_dirs_after_plan"]),
        "corrupt_high": len([item for item in corrupt if item["severity"] == ISSUE_HIGH]),
        "corrupt_medium": len([item for item in corrupt if item["severity"] != ISSUE_HIGH]),
        "planned_moves": len(analysis["moves"]),
        "removals_planned": len(analysis["removal_paths"]),
    }


def quarantine_target(path, analysis):
    best = None
    for root in analysis["roots"]:
        root_path = root["path"]
        try:
            rel = os.path.relpath(path, root_path)
        except ValueError:
            continue
        if rel == os.curdir or rel.startswith(".." + os.sep) or rel == "..":
            continue
        if best is None or len(root_path) > len(best[0]):
            best = (root_path, root["label"], rel)
    if best is None:
        return os.path.join(analysis["quarantine_dir"], "external", os.path.basename(path))
    return os.path.join(analysis["quarantine_dir"], best[1], best[2])


def action_plan(analysis):
    """Flatten every suggestion into the ordered list of actions to perform."""
    actions = []
    seen = set()
    removal_paths = analysis["removal_paths"]
    for group in analysis["duplicates"]:
        for copy in group["copies"]:
            path = copy["path"]
            if path not in removal_paths or path in seen:
                continue
            seen.add(path)
            actions.append(
                {
                    "kind": "remove",
                    "path": path,
                    "label": "duplicate",
                    "reason": "%s byte-identical to %s" % (group["id"], group["keeper"]["path"]),
                }
            )
    for item in analysis["corrupt"]:
        path = item["path"]
        if path not in removal_paths or path in seen:
            continue
        seen.add(path)
        codes = ", ".join(sorted({issue.get("code", "issue") for issue in item["issues"]}))
        actions.append(
            {
                "kind": "remove",
                "path": path,
                "label": "corrupt (%s)" % item["severity"],
                "reason": codes,
            }
        )
    for item in analysis["empty_files"]:
        path = item["path"]
        if path in seen:
            continue
        seen.add(path)
        actions.append(
            {
                "kind": "remove",
                "path": path,
                "label": "empty",
                "reason": "zero-byte file",
            }
        )
    for move in analysis["moves"]:
        actions.append(
            {
                "kind": "move",
                "path": move["source"],
                "target": move["target"],
                "label": "move",
                "reason": move["id"],
            }
        )
    for item in analysis["empty_dirs"]:
        actions.append(
            {
                "kind": "rmdir",
                "path": item["path"],
                "label": "empty folder",
                "reason": "contains no files",
            }
        )
    for item in analysis["empty_dirs_after_plan"]:
        actions.append(
            {
                "kind": "rmdir",
                "path": item["path"],
                "label": "folder emptied by the plan",
                "reason": "every file here is removed or moved",
            }
        )
    return actions


SH_HEADER = r"""#!/usr/bin/env bash
# Generated by {tool} {version} on {generated}
# Suggested actions for {file_count} scanned files under {root_count} root(s).
# Duplicates: {duplicates}  Corrupt: {corrupt}  Empty files: {empty_files}  Empty folders: {empty_dirs}  Moves: {moves}
# Mode: {mode}
#
# Nothing changes unless you pass --execute. Read report.md first, then run:
#   ./actions.sh              (dry run, prints every planned action)
#   ./actions.sh --execute    (performs them)
#
set -u

EXECUTE=0
for argument in "$@"; do
  case "$argument" in
    --execute) EXECUTE=1 ;;
    -h|--help)
      printf 'usage: %s [--execute]\n' "$0"
      printf 'Without --execute this script only prints the planned actions.\n'
      exit 0
      ;;
    *)
      printf 'unknown option: %s\n' "$argument" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
LOG="$SCRIPT_DIR/actions.log"
ACTION=0
FAILED=0

say() {
  printf '%s\n' "$*"
  printf '%s\n' "$*" >> "$LOG"
}

ensure_dir() {
  if [ -d "$1" ]; then return 0; fi
  if [ "$EXECUTE" -eq 1 ]; then
    if ! mkdir -p -- "$1"; then
      say "ERROR cannot create directory: $1"
      return 1
    fi
  fi
  return 0
}

move_file() {
  source=$1
  target=$2
  note=${3:-}
  if [ ! -e "$source" ]; then
    say "skip (already gone): $source"
    return 0
  fi
  if [ -e "$target" ]; then
    stem=${target%.*}
    extension=""
    case "$target" in
      *.*) extension=".${target##*.}" ;;
      *) stem=$target ;;
    esac
    counter=2
    while [ -e "${stem}-${counter}${extension}" ]; do counter=$((counter + 1)); done
    target="${stem}-${counter}${extension}"
    say "collision resolved, using: $target"
  fi
  ensure_dir "$(dirname "$target")"
  ACTION=$((ACTION + 1))
  if [ "$EXECUTE" -eq 1 ]; then
    if mv -- "$source" "$target"; then
      say "moved: $source -> $target $note"
    else
      say "ERROR move failed: $source"
      FAILED=$((FAILED + 1))
    fi
  else
    say "[dry-run] mv -- $source $target $note"
  fi
}

delete_file() {
  path=$1
  note=${2:-}
  if [ ! -e "$path" ]; then
    say "skip (already gone): $path"
    return 0
  fi
  ACTION=$((ACTION + 1))
  if [ "$EXECUTE" -eq 1 ]; then
    if rm -f -- "$path"; then
      say "deleted: $path $note"
    else
      say "ERROR delete failed: $path"
      FAILED=$((FAILED + 1))
    fi
  else
    say "[dry-run] rm -f -- $path $note"
  fi
}

remove_empty_dir() {
  path=$1
  if [ ! -d "$path" ]; then
    say "skip (already gone): $path"
    return 0
  fi
  ACTION=$((ACTION + 1))
  if [ "$EXECUTE" -eq 1 ]; then
    if rmdir -- "$path" 2>/dev/null; then
      say "removed empty folder: $path"
    else
      say "kept (not empty): $path"
    fi
  else
    say "[dry-run] rmdir -- $path"
  fi
}
"""

PS_HEADER = r"""<#
Generated by {tool} {version} on {generated}
Suggested actions for {file_count} scanned files under {root_count} root(s).
Duplicates: {duplicates}  Corrupt: {corrupt}  Empty files: {empty_files}  Empty folders: {empty_dirs}  Moves: {moves}
Mode: {mode}

Nothing changes unless you pass -Execute. Read report.md first, then run:
  powershell -NoProfile -ExecutionPolicy Bypass -File .\actions.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File .\actions.ps1 -Execute
#>
[CmdletBinding()]
param(
    [switch]$Execute
)

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogPath = Join-Path $ScriptDir 'actions.log'
$script:ExecuteNow = $Execute.IsPresent
$script:ActionCount = 0
$script:FailureCount = 0

function Write-Action {
    param([string]$Message)
    Write-Host $Message
    try { Add-Content -LiteralPath $LogPath -Value $Message -ErrorAction SilentlyContinue } catch { }
}

function New-ParentDirectory {
    param([string]$Path)
    $parent = Split-Path -Path $Path -Parent
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        if ($script:ExecuteNow) {
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
        }
    }
}

function Move-FileSafe {
    param([string]$Source, [string]$Target, [string]$Note = '')
    if (-not (Test-Path -LiteralPath $Source -PathType Leaf)) {
        Write-Action "skip (already gone): $Source"
        return
    }
    if (Test-Path -LiteralPath $Target) {
        $stem = [System.IO.Path]::GetFileNameWithoutExtension($Target)
        $extension = [System.IO.Path]::GetExtension($Target)
        $directory = Split-Path -Path $Target -Parent
        $counter = 2
        while (Test-Path -LiteralPath (Join-Path $directory "$stem-$counter$extension")) {
            $counter++
        }
        $Target = Join-Path $directory "$stem-$counter$extension"
        Write-Action "collision resolved, using: $Target"
    }
    New-ParentDirectory -Path $Target
    $script:ActionCount++
    if (-not $script:ExecuteNow) {
        Write-Action "[dry-run] move: $Source -> $Target $Note"
        return
    }
    try {
        Move-Item -LiteralPath $Source -Destination $Target -ErrorAction Stop
        Write-Action "moved: $Source -> $Target $Note"
    } catch {
        Write-Action "ERROR move failed: $Source ($($_.Exception.Message))"
        $script:FailureCount++
    }
}

function Remove-FileSafe {
    param([string]$Path, [string]$Note = '')
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        Write-Action "skip (already gone): $Path"
        return
    }
    $script:ActionCount++
    if (-not $script:ExecuteNow) {
        Write-Action "[dry-run] delete: $Path $Note"
        return
    }
    try {
        Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
        Write-Action "deleted: $Path $Note"
    } catch {
        Write-Action "ERROR delete failed: $Path ($($_.Exception.Message))"
        $script:FailureCount++
    }
}

function Remove-EmptyDirectory {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Container)) {
        Write-Action "skip (already gone): $Path"
        return
    }
    $script:ActionCount++
    if (-not $script:ExecuteNow) {
        Write-Action "[dry-run] remove empty folder: $Path"
        return
    }
    try {
        [System.IO.Directory]::Delete($Path, $false)
        Write-Action "removed empty folder: $Path"
    } catch {
        Write-Action "kept (not empty): $Path"
    }
}
"""



def script_header(template, analysis):
    stats = analysis["stats"]
    values = {
        "tool": TOOL,
        "version": VERSION,
        "generated": analysis["generated_at"],
        "file_count": stats["files_scanned"],
        "root_count": len(analysis["roots"]),
        "duplicates": stats["duplicate_files"],
        "corrupt": stats["corrupt_high"],
        "empty_files": stats["empty_files"],
        "empty_dirs": stats["empty_dirs"],
        "moves": stats["planned_moves"],
        "mode": analysis["options"].mode,
    }
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", str(value))
    return rendered


def render_sh_script(analysis):
    options = analysis["options"]
    lines = [script_header(SH_HEADER, analysis)]
    remove_function = "delete_file" if options.mode == "delete" else "move_file"
    sections = []
    actions = action_plan(analysis)
    removals = [action for action in actions if action["kind"] == "remove"]
    moves = [action for action in actions if action["kind"] == "move"]
    directories = [action for action in actions if action["kind"] == "rmdir"]
    if removals:
        block = ["", "# --- remove duplicates, corrupt files and empty files ---"]
        for action in removals:
            note = "# %s, %s" % (action["label"], action["reason"])
            if options.mode == "delete":
                block.append(
                    "%s %s %s" % (remove_function, sh_quote(action["path"]), note)
                )
            else:
                target = quarantine_target(action["path"], analysis)
                block.append(
                    "%s %s %s %s"
                    % (remove_function, sh_quote(action["path"]), sh_quote(target), note)
                )
        sections.append("\n".join(block))
    if moves:
        block = ["", "# --- reorganise the kept files ---"]
        for action in moves:
            block.append(
                "%s %s %s # %s"
                % (
                    "move_file",
                    sh_quote(action["path"]),
                    sh_quote(action["target"]),
                    "%s to the suggested layout" % action["reason"],
                )
            )
        sections.append("\n".join(block))
    if directories:
        block = ["", "# --- remove folders that are empty once duplicate handling is done ---"]
        for action in directories:
            block.append("remove_empty_dir %s" % sh_quote(action["path"]))
        sections.append("\n".join(block))
    lines.extend(sections)
    lines.append("")
    lines.append('say "actions planned: $ACTION, failures: $FAILED"')
    lines.append('if [ "$EXECUTE" -eq 0 ]; then say "dry run only: re-run with --execute to apply"; fi')
    lines.append('exit 0')
    lines.append("")
    return "\n".join(lines)


def render_ps1_script(analysis):
    options = analysis["options"]
    lines = [script_header(PS_HEADER, analysis)]
    remove_function = "Remove-FileSafe" if options.mode == "delete" else "Move-FileSafe"
    actions = action_plan(analysis)
    removals = [action for action in actions if action["kind"] == "remove"]
    moves = [action for action in actions if action["kind"] == "move"]
    directories = [action for action in actions if action["kind"] == "rmdir"]
    if removals:
        lines.append("")
        lines.append("# --- remove duplicates, corrupt files and empty files ---")
        for action in removals:
            note = ps_quote("%s, %s" % (action["label"], action["reason"]))
            if options.mode == "delete":
                lines.append("%s %s -Note %s" % (remove_function, ps_quote(action["path"]), note))
            else:
                target = quarantine_target(action["path"], analysis)
                lines.append(
                    "%s %s %s -Note %s"
                    % (remove_function, ps_quote(action["path"]), ps_quote(target), note)
                )
    if moves:
        lines.append("")
        lines.append("# --- reorganise the kept files ---")
        for action in moves:
            lines.append(
                "Move-FileSafe %s %s -Note %s"
                % (
                    ps_quote(action["path"]),
                    ps_quote(action["target"]),
                    ps_quote("%s to the suggested layout" % action["reason"]),
                )
            )
    if directories:
        lines.append("")
        lines.append("# --- remove folders that are empty once duplicate handling is done ---")
        for action in directories:
            lines.append("Remove-EmptyDirectory %s" % ps_quote(action["path"]))
    lines.append("")
    lines.append('Write-Action "actions planned: $script:ActionCount, failures: $script:FailureCount"')
    lines.append('if (-not $script:ExecuteNow) { Write-Action "dry run only: re-run with -Execute to apply" }')
    lines.append("")
    return "\n".join(lines)


def render_cmd_wrapper():
    return (
        "@echo off\r\n"
        "rem Runs actions.ps1 with the same arguments (pass -Execute to apply).\r\n"
        'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0actions.ps1" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )


def md_table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        cells = [str(cell).replace("|", "\\|").replace("\n", " ") for cell in row]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render_markdown(analysis):
    stats = analysis["stats"]
    options = analysis["options"]
    lines = []
    lines.append("# Media clean-up report")
    lines.append("")
    lines.append("Generated %s by %s %s." % (analysis["generated_at"], TOOL, VERSION))
    lines.append("")
    lines.append("## What was scanned")
    lines.append("")
    for root in analysis["roots"]:
        lines.append("- `%s` (label `%s`)" % (root["path"], root["label"]))
    lines.append("")
    lines.append(
        "- %d files, %s, in %d folders"
        % (
            stats["files_scanned"],
            human_bytes(stats["bytes_scanned"]),
            stats["directories_scanned"],
        )
    )
    lines.append(
        "- %s (%s to remove, %s reclaimable)"
        % (
            plural(stats["duplicate_groups"], "duplicate group"),
            plural(stats["duplicate_files"], "copy"),
            human_bytes(stats["duplicate_bytes"]),
        )
    )
    lines.append(
        "- probable versions needing a human decision: %s"
        % plural(stats["variant_groups"], "group")
    )
    lines.append(
        "- %s, %s (%d more become empty once the plan runs)"
        % (
            plural(stats["empty_files"], "empty file"),
            plural(stats["empty_dirs"], "empty folder"),
            stats["empty_dirs_after_plan"],
        )
    )
    lines.append(
        "- corrupted files: %d high confidence, %d needing review"
        % (stats["corrupt_high"], stats["corrupt_medium"])
    )
    lines.append("- planned moves into the suggested layout: %d" % stats["planned_moves"])
    lines.append(
        "- media probing: %s"
        % ("ffprobe plus built-in header parsing" if analysis["use_ffprobe"] else "built-in header parsing only")
    )
    lines.append("")

    lines.append("## How suggestions are scored")
    lines.append("")
    lines.append(
        "Every candidate in a group is scored and each point is explained, so you can disagree with the "
        "reasoning instead of trusting an opaque number. The weights are:"
    )
    lines.append("")
    lines.append(
        md_table(
            ["Signal", "Weight", "Why"],
            [
                ["resolution", "up to +40", "more pixels means a better master copy"],
                ["runtime", "up to +25", "a shorter runtime often means a cut-off or truncated copy"],
                ["bitrate", "up to +20", "higher bitrate at the same source means less compression"],
                ["container/format", "up to +15", "mkv/mp4/flac/png/tiff survive re-encoding better than avi/wmv/mp3/gif"],
                ["filename and depth", "-8 to +5", "`copy`, `(1)`, `backup` names and deeply buried files are weaker keepers"],
                ["age", "up to +10", "the most recently written copy is usually the intended one"],
                ["structural checks", "-10 to -30 each", "a file that fails validation should not be the copy you keep"],
                ["readable metadata", "+5", "confirms the file parses and is intact"],
            ],
        )
    )
    lines.append("")

    lines.append("## Duplicates")
    lines.append("")
    if not analysis["duplicates"]:
        lines.append("No byte-identical duplicates were found.")
        lines.append("")
    for group in analysis["duplicates"]:
        lines.append(
            "### %s - %s of %s, %s recoverable"
            % (
                group["id"],
                plural(group["count"], "copy"),
                human_bytes(group["size"]),
                human_bytes(group["wasted_bytes"]),
            )
        )
        lines.append("")
        for note in group["notes"]:
            lines.append("- %s" % note)
        lines.append("")
        lines.append("**Suggested to keep:** `%s` (score %d)" % (group["keeper"]["path"], group["keeper"]["score"]))
        lines.append("")
        for reason in group["keeper"]["reasons"]:
            lines.append("- %s" % reason)
        lines.append("")
        if group["copies"]:
            lines.append("**Suggested to remove:**")
            lines.append("")
            for copy in group["copies"]:
                lines.append("- `%s` (score %d)" % (copy["path"], copy["score"]))
                for reason in copy["reasons"]:
                    lines.append("  - %s" % reason)
            lines.append("")

    lines.append("## Probable versions of the same media (review only)")
    lines.append("")
    if not analysis["variants"]:
        lines.append("No differently encoded versions of the same media were detected.")
        lines.append("")
    for group in analysis["variants"]:
        lines.append(
            "### %s - %s named like `%s`"
            % (group["id"], plural(group["count"], "version"), group["key"])
        )
        lines.append("")
        for note in group["notes"]:
            lines.append("- %s" % note)
        lines.append("")
        lines.append("**Best quality copy:** `%s` (score %d)" % (group["keeper"]["path"], group["keeper"]["score"]))
        lines.append("")
        for reason in group["keeper"]["reasons"]:
            lines.append("- %s" % reason)
        lines.append("")
        for other in group["others"]:
            lines.append("- `%s` (score %d)" % (other["path"], other["score"]))
            for reason in other["reasons"]:
                lines.append("  - %s" % reason)
        lines.append("")

    lines.append("## Empty files and folders")
    lines.append("")
    if not analysis["empty_files"] and not analysis["empty_dirs"]:
        lines.append("Nothing empty was found.")
        lines.append("")
    for item in analysis["empty_files"]:
        lines.append("- empty file: `%s`" % item["path"])
    for item in analysis["empty_dirs"]:
        lines.append("- empty folder: `%s`" % item["path"])
    if analysis["empty_dirs_after_plan"]:
        lines.append("")
        lines.append("These folders hold only files that are moved out by this plan, so they can go too:")
        lines.append("")
        for item in analysis["empty_dirs_after_plan"]:
            lines.append("- `%s` (%s)" % (item["path"], item["reasons"][0]))
    lines.append("")

    lines.append("## Corrupted or suspicious files")
    lines.append("")
    if not analysis["corrupt"]:
        lines.append("All media files passed the structural checks.")
        lines.append("")
    for item in analysis["corrupt"]:
        marker = "HIGH" if item["severity"] == ISSUE_HIGH else "REVIEW"
        lines.append("- **%s** `%s` (%s)" % (marker, item["path"], human_bytes(item["size"])))
        for issue in item["issues"]:
            lines.append("  - `%s`: %s" % (issue.get("code"), issue.get("detail")))
    lines.append("")

    lines.append("## Suggested directory structure")
    lines.append("")
    if not options.organize:
        lines.append("Structure suggestions were disabled for this run (`--no-organize`).")
        lines.append("")
    elif not analysis["moves"]:
        lines.append("Every file already sits in the suggested layout.")
        lines.append("")
    else:
        lines.append("Template: `%s`, relative to each scanned root." % options.structure)
        lines.append("")
        lines.append(
            md_table(
                ["Source", "Suggested location", "Why"],
                [
                    [
                        "`%s`" % move["source"],
                        "`%s`" % move["target"],
                        "; ".join(move["reasons"]),
                    ]
                    for move in analysis["moves"][:500]
                ],
            )
        )
        if len(analysis["moves"]) > 500:
            lines.append("")
            lines.append("_%d further moves are listed in report.json._" % (len(analysis["moves"]) - 500))
        lines.append("")

    lines.append("## Generated action scripts")
    lines.append("")
    lines.append(
        "The scripts replay every suggestion above with absolute paths, resolving name collisions by "
        "appending a counter instead of overwriting anything."
    )
    lines.append("")
    if options.mode == "quarantine":
        lines.append(
            "Removals are moved into `%s` rather than deleted, so a mistaken suggestion is recoverable by "
            "moving the file back." % analysis["quarantine_dir"]
        )
    else:
        lines.append("Removals delete files permanently (`--mode delete`).")
    lines.append("")
    lines.append("- POSIX: `./actions.sh` for a dry run, `./actions.sh --execute` to apply")
    lines.append("- Windows: `powershell -NoProfile -ExecutionPolicy Bypass -File .\\actions.ps1` then add `-Execute`")
    lines.append("- Windows shortcut: `actions.cmd` (pass `-Execute` for a real run)")
    lines.append("")
    lines.append("Dry runs change nothing and log every planned action to `actions.log`.")
    lines.append("")

    lines.append("## Notes and warnings")
    lines.append("")
    if analysis["warnings"]:
        for warning in analysis["warnings"]:
            lines.append("- %s" % warning)
    for error in analysis["scan"]["errors"][:50]:
        lines.append("- could not %s `%s`: %s" % (error["action"], error["path"], error["error"]))
    if not analysis["warnings"] and not analysis["scan"]["errors"]:
        lines.append("- nothing to report")
    lines.append("")
    return "\n".join(lines)


def render_csv_rows(analysis):
    rows = []
    for group in analysis["duplicates"]:
        rows.append(
            [
                "duplicate",
                group["id"],
                "keep",
                group["keeper"]["path"],
                "",
                group["size"],
                group["hash"],
                group["keeper"]["score"],
                "full" if group["confidence"] == "full" else "sample",
                "no",
                " | ".join(group["keeper"]["reasons"]),
            ]
        )
        for copy in group["copies"]:
            planned = "yes" if copy["path"] in analysis["removal_paths"] else "no"
            target = quarantine_target(copy["path"], analysis) if planned == "yes" else ""
            rows.append(
                [
                    "duplicate",
                    group["id"],
                    "remove",
                    copy["path"],
                    target,
                    group["size"],
                    group["hash"],
                    copy["score"],
                    "full" if group["confidence"] == "full" else "sample",
                    "no" if group["confidence"] == "full" else "yes",
                    " | ".join(copy["reasons"]),
                ]
            )
    for group in analysis["variants"]:
        rows.append(
            [
                "variant",
                group["id"],
                "keep (suggested)",
                group["keeper"]["path"],
                "",
                "",
                "",
                group["keeper"]["score"],
                "",
                "yes",
                " | ".join(group["keeper"]["reasons"]),
            ]
        )
        for other in group["others"]:
            rows.append(
                [
                    "variant",
                    group["id"],
                    "review",
                    other["path"],
                    "",
                    "",
                    "",
                    other["score"],
                    "",
                    "yes",
                    " | ".join(other["reasons"]),
                ]
            )
    for item in analysis["empty_files"]:
        rows.append(
            [
                "empty_file",
                "",
                "remove",
                item["path"],
                quarantine_target(item["path"], analysis),
                0,
                "",
                "",
                "full",
                "no",
                "zero-byte file",
            ]
        )
    for item in analysis["corrupt"]:
        planned = "yes" if item["path"] in analysis["removal_paths"] else "no"
        rows.append(
            [
                "corrupt",
                "",
                "remove" if planned == "yes" else "review",
                item["path"],
                quarantine_target(item["path"], analysis) if planned == "yes" else "",
                item["size"],
                "",
                "",
                item["severity"],
                "no" if item["severity"] == ISSUE_HIGH else "yes",
                " | ".join(issue.get("code", "") for issue in item["issues"]),
            ]
        )
    for item in analysis["empty_dirs"]:
        rows.append(
            ["empty_dir", "", "remove", item["path"], "", "", "", "", "full", "no", "contains no files"]
        )
    for item in analysis["empty_dirs_after_plan"]:
        rows.append(
            [
                "empty_dir",
                "",
                "remove",
                item["path"],
                "",
                "",
                "",
                "",
                "full",
                "no",
                "empty once the planned removals and moves run",
            ]
        )
    for move in analysis["moves"]:
        rows.append(
            [
                "move",
                move["id"],
                "move",
                move["source"],
                move["target"],
                move["size"],
                "",
                "",
                "",
                "no",
                " | ".join(move["reasons"]),
            ]
        )
    return rows


def json_ready(analysis):
    payload = {
        "tool": analysis["tool"],
        "version": analysis["version"],
        "generated_at": analysis["generated_at"],
        "options": {key: value for key, value in vars(analysis["options"]).items()},
        "roots": analysis["roots"],
        "stats": analysis["stats"],
        "scan": analysis["scan"],
        "duplicates": analysis["duplicates"],
        "variants": analysis["variants"],
        "empty_files": analysis["empty_files"],
        "empty_dirs": analysis["empty_dirs"],
        "empty_dirs_after_plan": analysis["empty_dirs_after_plan"],
        "corrupt": analysis["corrupt"],
        "moves": analysis["moves"],
        "removal_paths": sorted(analysis["removal_paths"]),
        "quarantine_dir": analysis["quarantine_dir"],
        "unscriptable": analysis["unscriptable"],
        "warnings": analysis["warnings"],
        "reclaimable_bytes": analysis["reclaimable_bytes"],
        "scoring": {
            "resolution": 40,
            "runtime": 25,
            "bitrate": 20,
            "format": 15,
            "filename_and_depth": "5 bonus, 8 penalty for copy markers, 3 penalty beyond four levels",
            "age": 10,
            "structural_issue": "30 per high confidence issue, 10 per review issue",
            "readable_metadata": 5,
        },
    }
    return payload


def write_reports(analysis):
    options = analysis["options"]
    out_dir = normalize_root(options.out_dir)
    os.makedirs(out_dir, exist_ok=True)
    written = {}
    json_path = os.path.join(out_dir, "report.json")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(json_ready(analysis), handle, indent=2, sort_keys=False)
        handle.write("\n")
    written["json"] = json_path

    markdown_path = os.path.join(out_dir, "report.md")
    with open(markdown_path, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(analysis))
    written["markdown"] = markdown_path

    csv_path = os.path.join(out_dir, "findings.csv")
    with open(csv_path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "category",
                "id",
                "decision",
                "path",
                "target",
                "size_bytes",
                "hash",
                "score",
                "severity",
                "review_only",
                "reasons",
            ]
        )
        for row in render_csv_rows(analysis):
            writer.writerow(row)
    written["csv"] = csv_path

    wanted = options.scripts
    if wanted == "auto":
        platforms = ["ps1"] if os.name == "nt" else ["sh"]
    elif wanted == "both":
        platforms = ["sh", "ps1"]
    else:
        platforms = [wanted]
    if "sh" in platforms:
        sh_path = os.path.join(out_dir, "actions.sh")
        with open(sh_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(render_sh_script(analysis))
        try:
            os.chmod(sh_path, 0o755)
        except OSError:
            pass
        written["sh"] = sh_path
    if "ps1" in platforms:
        ps1_path = os.path.join(out_dir, "actions.ps1")
        with open(ps1_path, "w", encoding="utf-8", newline="\r\n") as handle:
            handle.write(render_ps1_script(analysis))
        written["ps1"] = ps1_path
        cmd_path = os.path.join(out_dir, "actions.cmd")
        with open(cmd_path, "w", encoding="utf-8", newline="") as handle:
            handle.write(render_cmd_wrapper())
        written["cmd"] = cmd_path
    return written


def print_summary(analysis, written, limit=10):
    stats = analysis["stats"]
    print("%s %s" % (TOOL, VERSION))
    print(
        "Scanned %d files (%s) in %d folders"
        % (stats["files_scanned"], human_bytes(stats["bytes_scanned"]), stats["directories_scanned"])
    )
    print(
        "Duplicates: %s, %s to remove, %s reclaimable"
        % (
            plural(stats["duplicate_groups"], "group"),
            plural(stats["duplicate_files"], "copy"),
            human_bytes(stats["duplicate_bytes"]),
        )
    )
    print(
        "Empty: %s, %s (+%d emptied by the plan)"
        % (
            plural(stats["empty_files"], "file"),
            plural(stats["empty_dirs"], "folder"),
            stats["empty_dirs_after_plan"],
        )
    )
    print(
        "Corrupt: %d high confidence, %d needing review"
        % (stats["corrupt_high"], stats["corrupt_medium"])
    )
    print("Planned moves into the suggested layout: %d" % stats["planned_moves"])

    shown = 0
    if analysis["duplicates"] and shown < limit:
        print("")
        print("Suggested keepers, with the reasons behind each choice:")
    for group in analysis["duplicates"]:
        if shown >= limit:
            print("... %d more duplicate group(s) in report.md" % (len(analysis["duplicates"]) - shown))
            break
        shown += 1
        print("  %s keep %s (score %d)" % (group["id"], group["keeper"]["path"], group["keeper"]["score"]))
        for reason in group["keeper"]["reasons"][:4]:
            print("       %s" % reason)
        for copy in group["copies"][:3]:
            print("      remove %s (score %d)" % (copy["path"], copy["score"]))
    if analysis["variants"]:
        print("")
        print(
            "Probable versions needing your decision: %s, see report.md"
            % plural(len(analysis["variants"]), "group")
        )
    if analysis["corrupt"]:
        print("")
        print("Corrupted or suspicious files:")
        for item in analysis["corrupt"][:limit]:
            codes = ", ".join(sorted({issue.get("code", "issue") for issue in item["issues"]}))
            print("  [%s] %s (%s)" % (item["severity"], item["path"], codes))

    print("")
    print("Reports written to %s" % normalize_root(analysis["options"].out_dir))
    for key in ("markdown", "json", "csv", "sh", "ps1", "cmd"):
        if key in written:
            print("  %s" % written[key])
    if "sh" in written:
        print("Next: read report.md, then run %s for a dry run and %s --execute to apply" % (written["sh"], written["sh"]))
    if "ps1" in written:
        print(
            "Next: read report.md, then run powershell -NoProfile -ExecutionPolicy Bypass -File %s"
            % written["ps1"]
        )


def build_parser():
    parser = argparse.ArgumentParser(
        prog="media_cleanup.py",
        description=(
            "Find duplicate, empty and corrupt files in a media library, suggest which copy to keep "
            "and why, propose a tidier folder layout, and write native scripts that can apply the plan."
        ),
        epilog=(
            "Examples:\n"
            "  python media_cleanup.py /mnt/photos /mnt/video --out ./cleanup\n"
            "  python media_cleanup.py //nas/media/photos --structure \"{kind}/{year}/{month}\" --out ./cleanup\n"
            "  python media_cleanup.py /media --mode delete --include-review --out ./cleanup\n"
            "\nRun the generated actions.sh, actions.ps1 or actions.cmd without arguments for a dry run."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("roots", nargs="+", metavar="PATH", help="folder to scan (repeatable, recursive)")
    parser.add_argument(
        "--out",
        default=REPORT_DIR_NAME,
        help="folder for reports and generated scripts (default: %(default)s)",
    )
    parser.add_argument("--config", help="JSON configuration file")
    parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        metavar="GLOB",
        help="skip paths matching a glob relative to the root, e.g. '*/private/*' (repeatable)",
    )
    parser.add_argument(
        "--skip-dir",
        action="append",
        default=None,
        metavar="NAME",
        help="additional folder name to ignore anywhere in the tree (repeatable)",
    )
    parser.add_argument("--min-size", metavar="SIZE", help="ignore files smaller than this, e.g. 10k, 1.5MiB")
    parser.add_argument(
        "--follow-symlinks",
        dest="follow_symlinks",
        action="store_true",
        default=None,
        help="descend into symlinks and junctions (cycle-safe)",
    )
    parser.add_argument(
        "--fast",
        dest="fast",
        action="store_true",
        default=None,
        help="stop after head/tail sampling; results become review-only",
    )
    parser.add_argument("--jobs", type=int, help="parallel hashing workers (default: CPU count, max 8)")
    parser.add_argument(
        "--structure",
        metavar="TEMPLATE",
        help="layout template, default '{kind}/{year}'; placeholders: kind, year, month, ext, root, stem, name",
    )
    parser.add_argument("--organize-dir", help="copy the suggested layout under this folder instead of each root")
    parser.add_argument("--organize", dest="organize", action="store_true", default=None, help="suggest a folder layout")
    parser.add_argument("--no-organize", dest="organize", action="store_false", help="do not suggest a folder layout")
    parser.add_argument(
        "--mode",
        choices=["quarantine", "delete"],
        help="how generated scripts remove files: move to quarantine (default) or delete permanently",
    )
    parser.add_argument(
        "--scripts",
        choices=["auto", "sh", "ps1", "both"],
        help="which action scripts to generate (default: the platform this runs on)",
    )
    parser.add_argument(
        "--ffprobe",
        choices=["auto", "always", "off"],
        help="use ffprobe for deeper validation when installed (default: auto)",
    )
    parser.add_argument(
        "--include-review",
        dest="include_review",
        action="store_true",
        default=None,
        help="also let the scripts act on review-only findings",
    )
    parser.add_argument("--verbose", action="store_true", default=None, help="print scan progress details")
    parser.add_argument("--quiet", action="store_true", help="only print the report location")
    parser.add_argument("--limit", type=int, default=10, help="how many suggestions to print (default: %(default)s)")
    parser.add_argument("--version", action="version", version="%s %s" % (TOOL, VERSION))
    return parser


def options_from_args(args, warnings):
    config = load_config(args.config, warnings)
    if args.exclude:
        config["exclude"] = list(config["exclude"]) + list(args.exclude)
    if args.skip_dir:
        config["skip_dirs"] = list(config["skip_dirs"]) + list(args.skip_dir)
    overrides = {
        "follow_symlinks": args.follow_symlinks,
        "fast": args.fast,
        "jobs": args.jobs,
        "organize": args.organize,
        "structure": args.structure,
        "organize_dir": args.organize_dir,
        "mode": args.mode,
        "scripts": args.scripts,
        "ffprobe": args.ffprobe,
        "include_review": args.include_review,
        "verbose": args.verbose,
    }
    for key, value in overrides.items():
        if value is not None:
            config[key] = value
    if args.min_size is not None:
        config["min_size"] = parse_size(args.min_size)
    if config["min_size"] < 0:
        raise ValueError("min_size cannot be negative")
    if not str(config["structure"]).strip():
        raise ValueError("structure template cannot be empty")
    return Options(roots=args.roots, out_dir=args.out, **config)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    warnings = []
    try:
        options = options_from_args(args, warnings)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
        return 2
    try:
        analysis = build_findings(options)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    analysis["warnings"] = warnings + analysis["warnings"]
    if not analysis["scan"]["files"] and analysis["scan"]["errors"]:
        for error in analysis["scan"]["errors"]:
            print("error: %s: %s" % (error["path"], error["error"]), file=sys.stderr)
        return 2
    written = write_reports(analysis)
    if args.quiet:
        print(written["markdown"])
    else:
        print_summary(analysis, written, limit=max(1, args.limit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
