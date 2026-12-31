"""Audit and remux .m4b audiobooks with staged, failure-safe remediation."""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypedDict

from mutagen.mp4 import MP4, MutagenError

REQUIRED_TOOLS = ("ffmpeg", "ffprobe", "mp4chaps", "MP4Box")

STEP_DEFINITIONS: dict[str, str] = {
    "mutagen-tags": "Reads MP4 atoms/tags directly (cover art digest and copyright atom).",
    "ffprobe-meta": "Reads container/stream headers, codec, frame count, and chapter table.",
    "mp4chaps-chapters": "Exports and parses chapter markers via mp4chaps.",
    "mp4box-info": "Reads top-level MP4 atoms (read-only) and checks track metadata via MP4Box.",
    "header-durations": "Reads raw mvhd and mdhd durations/timescales directly from MP4 headers.",
    "ffmpeg-null-walk": "Streams audio packets through ffmpeg -f null to measure true copy duration.",
    "ffprobe-packets": "Inspects every audio packet for PTS jumps, back-DTS, and variable duration.",
}

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _clean_tool_output(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = _ANSI_RE.sub("", raw).replace("\r", "\n")
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return ""
    non_progress = [line for line in lines if "ISO File Writing:" not in line]
    if non_progress:
        return " | ".join(non_progress[-4:])
    return lines[-1]


@dataclass(frozen=True, slots=True)
class IssueSpec:
    code: str
    kind: Literal["fix", "unfixable"]
    fix_code: str | None = None
    handler: str | None = None


ISSUE_REGISTRY: dict[str, IssueSpec] = {
    "moov-after-mdat": IssueSpec(
        code="moov-after-mdat",
        kind="fix",
        fix_code="relocate-moov",
        handler="relocate_moov_before_mdat",
    ),
    "multi-mdat": IssueSpec(
        code="multi-mdat",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "bad-chapters": IssueSpec(
        code="bad-chapters",
        kind="fix",
        fix_code="repair-chapters",
        handler="_restore_chapters_in_stage",
    ),
    "chapter-conflict": IssueSpec(
        code="chapter-conflict",
        kind="fix",
        fix_code="repair-chapters",
        handler="_restore_chapters_in_stage",
    ),
    "missing-format-duration": IssueSpec(
        code="missing-format-duration",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "missing-stream-duration": IssueSpec(
        code="missing-stream-duration",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "dur-drift": IssueSpec(
        code="dur-drift",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "null-walk-drift": IssueSpec(
        code="null-walk-drift",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "start-offset": IssueSpec(
        code="start-offset",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "missing-nb_frames": IssueSpec(
        code="missing-nb_frames",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "frame-mismatch": IssueSpec(
        code="frame-mismatch",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "pts-jumps": IssueSpec(
        code="pts-jumps",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "back-dts": IssueSpec(
        code="back-dts",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "var-frame-dur": IssueSpec(
        code="var-frame-dur",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "multi-moov": IssueSpec(
        code="multi-moov",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "multi-elst": IssueSpec(
        code="multi-elst",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "zero-delta": IssueSpec(
        code="zero-delta",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "huge-delta": IssueSpec(
        code="huge-delta",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "missing-tags": IssueSpec(
        code="missing-tags",
        kind="fix",
        fix_code="remux-container",
        handler="restore_tags",
    ),
    "header-duration-mismatch": IssueSpec(
        code="header-duration-mismatch",
        kind="fix",
        fix_code="remux-container",
        handler="fix_file",
    ),
    "stts-entries": IssueSpec(
        code="stts-entries",
        kind="unfixable",
    ),
}


def issue_code_of(raw_issue: str) -> str:
    head = raw_issue.split("=", 1)[0]
    return head.split("(", 1)[0]


def format_duration_human(seconds: float) -> str:
    if seconds < 0.001:
        return f"{seconds * 1_000_000:.0f} us"
    if seconds < 1.0:
        return f"{seconds * 1_000:.1f} ms"
    if seconds < 60.0:
        return f"{seconds:.2f} s"
    mins, rem = divmod(seconds, 60.0)
    if mins < 60.0:
        return f"{int(mins)}m {rem:.1f}s"
    hrs, mins = divmod(mins, 60.0)
    return f"{int(hrs)}h {int(mins)}m {rem:.0f}s"


def format_us_pair(us: int | None) -> str:
    if us is None:
        return "n/a"
    return f"{us / 1_000_000:.6f} s ({us} us)"


@dataclass(slots=True)
class DiagnosticField:
    label: str
    value: str
    meaning: str


@dataclass(slots=True)
class StepTiming:
    name: str
    status: str
    elapsed_s: float
    summary: str
    fields: list[DiagnosticField] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "elapsed_s": round(self.elapsed_s, 6),
            "elapsed_human": format_duration_human(self.elapsed_s),
            "summary": self.summary,
            "details": self.details,
            "error": self.error,
        }


class LayoutInfo(TypedDict):
    moov_pos: str
    moov_count: int
    mdat_count: int
    audio_stts_entries: int
    audio_elst_count: int
    zero_delta: int
    huge_delta: int


@dataclass(slots=True)
class TagSnapshot:
    keys: tuple[str, ...] = ()
    digest: str = ""
    cover_sha256: str = ""
    cprt: tuple[Any, ...] = ()
    raw_tags: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class DiagnosticReport:
    path: Path
    fmt_dur_us: int | None = None
    stream_dur_us: int | None = None
    null_walk_dur_us: int | None = None
    start_time_us: int | None = None
    nb_frames: int | None = None
    audio_codec: str = ""
    time_base: str = ""
    bit_rate: int | None = None
    chapters: list[tuple[float, float, str]] = field(default_factory=list)
    mp4chaps_chapters: list[tuple[float, str]] = field(default_factory=list)
    mp4chaps_text: str = ""
    chapters_valid: bool = True
    has_cover: bool = False
    cover_sha256: str = ""
    tag_keys: tuple[str, ...] = ()
    cprt_tags: tuple[Any, ...] = ()
    tag_snapshot: TagSnapshot = field(default_factory=TagSnapshot)
    header_durations: dict[str, float] = field(default_factory=dict)
    header_raw: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    boxes: LayoutInfo = field(
        default_factory=lambda: {
            "moov_pos": "unknown",
            "moov_count": 0,
            "mdat_count": 0,
            "audio_stts_entries": 0,
            "audio_elst_count": 0,
            "zero_delta": 0,
            "huge_delta": 0,
        }
    )
    pkt_count: int | None = None
    pkt_jumps: int = 0
    back_dts: int = 0
    var_frame_dur: int = 0
    steps: list[StepTiming] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    needed_fixes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def fmt_dur(self) -> float | None:
        return self.fmt_dur_us / 1_000_000 if self.fmt_dur_us is not None else None

    @property
    def stream_dur(self) -> float | None:
        return (
            self.stream_dur_us / 1_000_000 if self.stream_dur_us is not None else None
        )

    @property
    def needs_fix(self) -> bool:
        return bool(self.needed_fixes) or bool(self.errors)

    @property
    def verdict(self) -> str:
        return "FIX" if self.needs_fix else "OK"


@dataclass(slots=True)
class RemediationPlan:
    remux_audio_container: bool = False
    repair_chapters: bool = False
    restore_chapters_external: bool = False
    relocate_moov: bool = False
    restore_copyright: bool = False
    restore_tags: bool = False

    def actions(self) -> list[str]:
        items: list[str] = []
        if self.remux_audio_container:
            items.append("remux-container (copy audio/cover, strip stale chapters)")
        if self.restore_chapters_external or self.repair_chapters:
            items.append("restore-chapters (mp4chaps --remove/--import)")
        if self.relocate_moov:
            items.append(
                "relocate-moov (ffmpeg +faststart / MP4Box -inter 500 fallback)"
            )
        if self.restore_copyright:
            items.append("restore-copyright (mutagen cprt atom)")
        if self.restore_tags:
            items.append("restore-tags (mutagen metadata snapshot)")
        return items


@dataclass(slots=True)
class FixResult:
    src: Path
    dest: Path | None
    ok: bool
    message: str
    backup: Path | None = None
    skipped: bool = False
    before: DiagnosticReport | None = None
    after: DiagnosticReport | None = None
    staged_file: Path | None = None
    debug_log: list[str] = field(default_factory=list)


def _dbg(enabled: bool, log: list[str] | None, msg: str) -> None:
    if log is not None:
        log.append(msg)
    if enabled:
        print(f"[DEBUG] {msg}", file=sys.stderr)


def check_required_tools(tools: tuple[str, ...]) -> list[str]:
    missing: list[str] = []
    for tool in tools:
        if shutil.which(tool) is None:
            missing.append(f"missing required tool: {tool}")
    return missing


def which(tool: str) -> str:
    path = shutil.which(tool)
    assert path is not None, f"required tool not verified at startup: {tool}"
    return path


def _next_backup_path(src: Path) -> Path:
    candidate = src.with_name(f"{src.name}.bak")
    if not candidate.exists():
        return candidate
    idx = 2
    while True:
        candidate = src.with_name(f"{src.name}.{idx}.bak")
        if not candidate.exists():
            return candidate
        idx += 1


def _next_fixed_path(src: Path) -> Path:
    candidate = src.with_name(f"{src.stem}.fixed{src.suffix}")
    if not candidate.exists():
        return candidate
    idx = 2
    while True:
        candidate = src.with_name(f"{src.stem}.fixed{idx}{src.suffix}")
        if not candidate.exists():
            return candidate
        idx += 1


def _make_stage_path(src: Path) -> Path:
    pid = os.getpid()
    nonce = int(time.time() * 1_000_000)
    candidate = src.with_name(f".{src.stem}.stage.{pid}.{nonce}{src.suffix}")
    idx = 2
    while candidate.exists():
        candidate = src.with_name(f".{src.stem}.stage.{pid}.{nonce}.{idx}{src.suffix}")
        idx += 1
    return candidate


def _scan_root_atoms_readonly(path: Path) -> list[tuple[str, int, int]]:
    """Read-only scan of top-level MP4 atom headers (type, start_offset, size)."""
    atoms: list[tuple[str, int, int]] = []
    file_size = path.stat().st_size
    with path.open("rb") as fh:
        pos = 0
        while pos + 8 <= file_size:
            fh.seek(pos)
            hdr = fh.read(8)
            if len(hdr) < 8:
                break
            size = struct.unpack(">I", hdr[:4])[0]
            atom_type = hdr[4:8].decode("latin1", errors="replace")
            hdr_len = 8
            if size == 1:
                if pos + 16 > file_size:
                    break
                ext = fh.read(8)
                if len(ext) < 8:
                    break
                size = struct.unpack(">Q", ext)[0]
                hdr_len = 16
            elif size == 0:
                size = file_size - pos
            if size < hdr_len:
                break
            atoms.append((atom_type, pos, size))
            pos += size
    return atoms


def inspect_header_durations(
    path: Path,
) -> tuple[dict[str, float], dict[str, tuple[int, int, int]]]:
    """Read raw mvhd and mdhd durations/timescales directly from MP4 headers."""
    durations: dict[str, float] = {}
    raw: dict[str, tuple[int, int, int]] = {}
    try:
        data = path.read_bytes()
    except OSError:
        return durations, raw

    mvhd_idx = data.find(b"mvhd")
    if mvhd_idx >= 4:
        start = mvhd_idx - 4
        if start + 40 <= len(data):
            ver = data[start + 8]
            if ver == 0:
                ts, dur = struct.unpack(">II", data[start + 20 : start + 28])
            elif ver == 1:
                ts, dur = struct.unpack(">IQ", data[start + 28 : start + 40])
            else:
                ts, dur = 0, 0
            raw["mvhd"] = (ver, ts, dur)
            if ts:
                durations["mvhd_s"] = dur / ts

    search_from = 0
    track_i = 0
    while True:
        idx = data.find(b"mdhd", search_from)
        if idx < 4:
            break
        start = idx - 4
        if start + 36 <= len(data):
            ver = data[start + 8]
            if ver == 0:
                ts, dur = struct.unpack(">II", data[start + 20 : start + 28])
            elif ver == 1:
                ts, dur = struct.unpack(">IQ", data[start + 28 : start + 40])
            else:
                ts, dur = 0, 0
            key = f"mdhd_{track_i}"
            raw[key] = (ver, ts, dur)
            if ts:
                durations[f"{key}_s"] = dur / ts
            track_i += 1
        search_from = idx + 4

    return durations, raw


def _sync_mvhd_duration(
    path: Path,
    target_seconds: float,
    *,
    debug: bool = False,
    log: list[str] | None = None,
) -> tuple[bool, str]:
    """Repair an out-of-range mvhd duration atom in-place to match target_seconds."""
    try:
        buf = bytearray(path.read_bytes())
    except OSError as exc:
        return False, f"read-failed:{exc}"

    mvhd_idx = buf.find(b"mvhd")
    if mvhd_idx < 4:
        return False, "mvhd-not-found"

    start = mvhd_idx - 4
    if start + 40 > len(buf):
        return False, "mvhd-truncated"

    ver = buf[start + 8]
    if ver == 0:
        ts, old_dur = struct.unpack(">II", buf[start + 20 : start + 28])
        if ts <= 0:
            return False, "mvhd-zero-timescale"
        new_dur = int(round(target_seconds * ts))
        if new_dur > 0xFFFFFFFF:
            return False, "mvhd-v0-overflow"
        struct.pack_into(">I", buf, start + 24, new_dur)
    elif ver == 1:
        ts, old_dur = struct.unpack(">IQ", buf[start + 28 : start + 40])
        if ts <= 0:
            return False, "mvhd-zero-timescale"
        new_dur = int(round(target_seconds * ts))
        struct.pack_into(">Q", buf, start + 32, new_dur)
    else:
        return False, f"mvhd-unsupported-version:{ver}"

    tmp_path = path.with_name(f"{path.stem}.mvhd_fix{path.suffix}")
    try:
        tmp_path.write_bytes(buf)
        tmp_path.replace(path)
    except OSError as exc:
        tmp_path.unlink(missing_ok=True)
        return False, f"write-failed:{exc}"

    _dbg(
        debug,
        log,
        f"repaired mvhd v{ver} ts={ts}: {old_dur / ts / 3600:.2f}h -> {new_dur / ts / 3600:.2f}h",
    )
    return True, ""


def inspect_layout_with_tools(path: Path) -> LayoutInfo:
    info: LayoutInfo = {
        "moov_pos": "unknown",
        "moov_count": 0,
        "mdat_count": 0,
        "audio_stts_entries": 0,
        "audio_elst_count": 0,
        "zero_delta": 0,
        "huge_delta": 0,
    }

    try:
        atoms = _scan_root_atoms_readonly(path)
    except OSError:
        atoms = []

    moov_offsets = [off for t, off, _ in atoms if t == "moov"]
    mdat_offsets = [off for t, off, _ in atoms if t == "mdat"]
    info["moov_count"] = len(moov_offsets)
    info["mdat_count"] = len(mdat_offsets)

    if moov_offsets and mdat_offsets:
        info["moov_pos"] = (
            "before-mdat" if moov_offsets[0] < mdat_offsets[0] else "after-mdat"
        )

    proc = subprocess.run(
        [which("MP4Box"), "-info", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    m_samples = re.search(r"(\d+)\s+samples", combined, re.IGNORECASE)
    if m_samples:
        info["audio_stts_entries"] = int(m_samples.group(1))

    return info


def relocate_moov_before_mdat(
    path: Path, *, debug: bool = False, log: list[str] | None = None
) -> tuple[bool, str]:
    relocated = path.with_name(f"{path.stem}.faststart{path.suffix}")
    try:
        proc = subprocess.run(
            [
                which("ffmpeg"),
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(path),
                "-map",
                "0",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(relocated),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        _dbg(
            debug,
            log,
            f"ffmpeg faststart rc={proc.returncode} err={_clean_tool_output(proc.stderr)!r}",
        )
        if proc.returncode == 0 and relocated.exists() and relocated.stat().st_size > 0:
            relocated.replace(path)
            return True, ""
        relocated.unlink(missing_ok=True)
    except OSError as exc:
        relocated.unlink(missing_ok=True)
        _dbg(debug, log, f"ffmpeg faststart error: {exc}")

    interleaved = path.with_name(f"{path.stem}.inter{path.suffix}")
    box = subprocess.run(
        [
            which("MP4Box"),
            "-inter",
            "500",
            "-tmp",
            str(path.parent),
            "-out",
            str(interleaved),
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    _dbg(
        debug,
        log,
        f"MP4Box -inter 500 rc={box.returncode} err={_clean_tool_output(box.stderr or box.stdout)!r}",
    )
    if box.returncode == 0 and interleaved.exists() and interleaved.stat().st_size > 0:
        interleaved.replace(path)
        return True, ""
    interleaved.unlink(missing_ok=True)
    return False, (box.stderr or box.stdout or f"exit={box.returncode}").strip()


def ffprobe_json(args: list[str]) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            [which("ffprobe"), "-v", "quiet", "-print_format", "json", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def _parse_seconds_to_us(value: Any) -> int | None:
    if value is None or value == "N/A":
        return None
    try:
        return int(round(float(value) * 1_000_000))
    except TypeError, ValueError:
        return None


def _parse_float(value: Any) -> float | None:
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _cover_digest(mp4: MP4) -> tuple[bool, str]:
    if mp4.tags is None or "covr" not in mp4.tags:
        return False, ""
    covr = mp4.tags["covr"]
    if not covr:
        return True, ""
    h = hashlib.sha256()
    for item in covr:
        h.update(bytes(item))
    return True, h.hexdigest()[:16]


def _normalize_tag_value(val: Any) -> Any:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return hashlib.sha256(bytes(val)).hexdigest()
    if isinstance(val, (list, tuple)):
        return [_normalize_tag_value(x) for x in val]
    if hasattr(val, "value") and not isinstance(val, (str, bytes)):
        return {"type": type(val).__name__, "value": _normalize_tag_value(val.value)}
    return val


def _snapshot_mp4_tags(mp4: MP4) -> TagSnapshot:
    if mp4.tags is None:
        return TagSnapshot()
    keys = tuple(sorted(str(k) for k in mp4.tags.keys()))
    normalized: dict[str, Any] = {k: _normalize_tag_value(mp4.tags[k]) for k in keys}
    digest = hashlib.sha256(
        json.dumps(normalized, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]
    has_cov, cov_sha = _cover_digest(mp4)
    cprt = tuple(mp4.tags["cprt"]) if "cprt" in mp4.tags else ()
    return TagSnapshot(
        keys=keys,
        digest=digest,
        cover_sha256=cov_sha if has_cov else "",
        cprt=cprt,
        raw_tags=dict(mp4.tags.items()),
    )


def _snapshot_chapters(
    raw_chapters: list[dict[str, Any]],
) -> list[tuple[float, float, str]]:
    snap: list[tuple[float, float, str]] = []
    for ch in raw_chapters:
        s = _parse_float(ch.get("start_time"))
        e = _parse_float(ch.get("end_time"))
        if s is None or e is None:
            continue
        tags = ch.get("tags") or {}
        title = str(tags.get("title") or "") if isinstance(tags, dict) else ""
        snap.append((s, e, title))
    return snap


def _parse_mp4chaps_text(text: str) -> list[tuple[float, str]]:
    parsed: list[tuple[float, str]] = []
    pattern = re.compile(r"^\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)\s*(.*)$")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = pattern.match(line)
        if not m:
            continue
        h, m_str, s_str, title = m.groups()
        start_s = int(h) * 3600 + int(m_str) * 60 + float(s_str)
        parsed.append((start_s, title.strip()))
    return parsed


def _format_chapters_text(chapters: list[tuple[float, float, str]]) -> str:
    lines: list[str] = []
    for idx, (s, _, title) in enumerate(chapters, start=1):
        sec = max(0.0, s)
        hours = int(sec // 3600)
        rem = sec - hours * 3600
        minutes = int(rem // 60)
        seconds = rem - minutes * 60
        label = title.strip() or f"Chapter {idx:02d}"
        lines.append(f"{hours:02d}:{minutes:02d}:{seconds:06.3f} {label}")
    return "\n".join(lines) + "\n"


def _chapters_valid(
    chapters: list[tuple[float, float, str]], fmt_dur: float | None
) -> bool:
    if not chapters:
        return True
    prev_end = -1.0
    seen_titles: set[str] = set()
    for s, e, title in chapters:
        if s < 0 or e <= s:
            return False
        if (e - s) < 0.05 and s < 600.0:
            return False
        if prev_end >= 0 and (s < prev_end - 1.0 or s > prev_end + 10.0):
            return False
        clean_title = title.strip()
        if clean_title:
            if clean_title in seen_titles:
                return False
            seen_titles.add(clean_title)
        prev_end = e
    if fmt_dur and abs(prev_end - fmt_dur) > 5.0:
        return False
    return True


def _chapters_conflict(
    ffprobe_chapters: list[tuple[float, float, str]],
    mp4chaps_chapters: list[tuple[float, str]],
) -> str | None:
    if not ffprobe_chapters or not mp4chaps_chapters:
        return None
    if len(ffprobe_chapters) != len(mp4chaps_chapters):
        return f"count({len(ffprobe_chapters)}!={len(mp4chaps_chapters)})"
    for (fs, _, _), (ms, _) in zip(ffprobe_chapters, mp4chaps_chapters):
        if abs(fs - ms) > 1.0:
            return f"start-drift({fs:.2f}!={ms:.2f})"
    return None


def _run_null_walk_duration(path: Path) -> tuple[int | None, str | None]:
    proc = subprocess.run(
        [
            which("ffmpeg"),
            "-hide_banner",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
            "-nostats",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return None, (proc.stderr or f"exit={proc.returncode}").strip()

    last_us: int | None = None
    for m in re.finditer(r"out_time_us=(\d+)", proc.stdout or ""):
        last_us = int(m.group(1))
    if last_us is not None:
        return last_us, None

    matches = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
    if matches:
        h, m_str, s_str = matches[-1]
        total_s = int(h) * 3600 + int(m_str) * 60 + float(s_str)
        return int(round(total_s * 1_000_000)), None
    return None, "no-progress-duration-reported"


def _header_duration_mismatches(report: DiagnosticReport) -> list[str]:
    ref_s = report.stream_dur or report.fmt_dur
    if not ref_s or ref_s <= 0:
        return []
    mismatches: list[str] = []
    mvhd_s = report.header_durations.get("mvhd_s")
    if mvhd_s is not None and (mvhd_s > ref_s * 1.5 or abs(mvhd_s - ref_s) > 60.0):
        mismatches.append(f"mvhd={mvhd_s / 3600:.1f}h(ref={ref_s / 3600:.2f}h)")
    for key, val in sorted(report.header_durations.items()):
        if key.startswith("mdhd_") and (val > ref_s * 1.5 or abs(val - ref_s) > 60.0):
            mismatches.append(f"{key}={val / 3600:.1f}h(ref={ref_s / 3600:.2f}h)")
    return mismatches


def analyze_report(report: DiagnosticReport) -> None:
    report.issues.clear()
    report.needed_fixes.clear()

    boxes = report.boxes
    fmt_dur = report.fmt_dur
    stream_dur = report.stream_dur

    def _add_issue(code: str, raw: str) -> None:
        report.issues.append(raw)
        spec = ISSUE_REGISTRY.get(code)
        if spec and spec.kind == "fix" and spec.fix_code:
            report.needed_fixes.append(spec.fix_code)

    if report.fmt_dur_us is None or report.fmt_dur_us <= 0:
        _add_issue("missing-format-duration", "missing-format-duration")
    if report.stream_dur_us is None or report.stream_dur_us <= 0:
        _add_issue("missing-stream-duration", "missing-stream-duration")
    if fmt_dur and stream_dur and abs(fmt_dur - stream_dur) > 1.0:
        _add_issue("dur-drift", f"dur-drift={abs(fmt_dur - stream_dur):.2f}s")

    if report.null_walk_dur_us is not None and fmt_dur:
        null_s = report.null_walk_dur_us / 1_000_000
        if null_s > 0 and abs(fmt_dur - null_s) > 1.0:
            _add_issue(
                "null-walk-drift", f"null-walk-drift={abs(fmt_dur - null_s):.2f}s"
            )

    if report.start_time_us is not None:
        start_s = report.start_time_us / 1_000_000
        if start_s < -0.05 or start_s > 1.0:
            _add_issue("start-offset", f"start-offset={start_s:.3f}s")

    if report.nb_frames is None or report.nb_frames <= 0:
        _add_issue("missing-nb_frames", "missing-nb_frames")

    if report.pkt_count is not None and report.nb_frames:
        if abs(report.nb_frames - report.pkt_count) > 2:
            _add_issue(
                "frame-mismatch",
                f"frame-mismatch({report.nb_frames}!={report.pkt_count})",
            )
    if report.pkt_jumps > 0:
        _add_issue("pts-jumps", f"pts-jumps={report.pkt_jumps}")
    if report.back_dts > 0:
        _add_issue("back-dts", f"back-dts={report.back_dts}")
    if report.var_frame_dur > 2:
        _add_issue("var-frame-dur", f"var-frame-dur={report.var_frame_dur}")

    if boxes["mdat_count"] > 1:
        _add_issue("multi-mdat", f"multi-mdat={boxes['mdat_count']}")
    if boxes["moov_count"] > 1:
        _add_issue("multi-moov", "multi-moov")
    if boxes["audio_elst_count"] > 1:
        _add_issue("multi-elst", f"multi-elst={boxes['audio_elst_count']}")
    if boxes["zero_delta"] > 0:
        _add_issue("zero-delta", f"zero-delta={boxes['zero_delta']}")
    if boxes["huge_delta"] > 0:
        _add_issue("huge-delta", f"huge-delta={boxes['huge_delta']}")
    if boxes["audio_stts_entries"] > 16:
        _add_issue("stts-entries", f"stts-entries={boxes['audio_stts_entries']}")

    if boxes["moov_pos"] == "after-mdat":
        _add_issue("moov-after-mdat", "moov-after-mdat")

    if report.tag_keys and not report.tag_snapshot.digest:
        _add_issue("missing-tags", "missing-tags")

    hdr_mismatches = _header_duration_mismatches(report)
    if hdr_mismatches:
        _add_issue(
            "header-duration-mismatch",
            f"header-duration-mismatch({', '.join(hdr_mismatches)})",
        )

    if report.chapters and not report.chapters_valid:
        _add_issue("bad-chapters", "bad-chapters")

    conflict = _chapters_conflict(report.chapters, report.mp4chaps_chapters)
    if conflict:
        _add_issue("chapter-conflict", f"chapter-conflict({conflict})")

    report.issues = list(dict.fromkeys(report.issues))
    report.needed_fixes = list(dict.fromkeys(report.needed_fixes))


def build_plan(report: DiagnosticReport) -> RemediationPlan:
    plan = RemediationPlan()
    if "remux-container" in report.needed_fixes:
        plan.remux_audio_container = True
    if "relocate-moov" in report.needed_fixes:
        plan.relocate_moov = True
    if "repair-chapters" in report.needed_fixes:
        plan.repair_chapters = True
    if (report.chapters or report.mp4chaps_chapters) and plan.remux_audio_container:
        plan.restore_chapters_external = True
    if "cprt" in report.tag_keys:
        plan.restore_copyright = True
    if report.tag_snapshot.keys:
        plan.restore_tags = True
    return plan


def audit_file(path: Path, *, deep: bool = False) -> DiagnosticReport:
    report = DiagnosticReport(path=path)

    def _step_mutagen() -> StepTiming:
        t0 = time.perf_counter()
        try:
            mp4 = MP4(path)
            if mp4.info is not None and mp4.info.length:
                report.fmt_dur_us = int(round(float(mp4.info.length) * 1_000_000))
            if mp4.tags is not None:
                report.tag_keys = tuple(sorted(str(k) for k in mp4.tags.keys()))
                report.has_cover, report.cover_sha256 = _cover_digest(mp4)
                if "cprt" in mp4.tags:
                    report.cprt_tags = tuple(mp4.tags["cprt"])
                report.tag_snapshot = _snapshot_mp4_tags(mp4)
            fields = [
                DiagnosticField(
                    "tag_count", str(len(report.tag_keys)), "Metadata atoms present"
                ),
                DiagnosticField(
                    "tag_digest",
                    report.tag_snapshot.digest or "none",
                    "Normalized metadata snapshot hash",
                ),
                DiagnosticField(
                    "has_cover", str(report.has_cover), "Embedded cover art present"
                ),
                DiagnosticField(
                    "cover_sha256",
                    report.cover_sha256 or "none",
                    "Cover image fingerprint",
                ),
                DiagnosticField(
                    "has_cprt",
                    str("cprt" in report.tag_keys),
                    "Copyright atom preserved across remux",
                ),
            ]
            return StepTiming(
                "mutagen-tags",
                "ok",
                time.perf_counter() - t0,
                f"tags={len(report.tag_keys)}, cover={report.has_cover}, cprt={'cprt' in report.tag_keys}",
                fields=fields,
            )
        except MutagenError as exc:
            err = f"mutagen-error:{exc}"
            report.errors.append(err)
            return StepTiming(
                "mutagen-tags", "error", time.perf_counter() - t0, err, error=err
            )

    def _step_ffprobe() -> StepTiming:
        t0 = time.perf_counter()
        probe = ffprobe_json(
            ["-show_format", "-show_streams", "-show_chapters", str(path)]
        )
        if not probe:
            err = "ffprobe-failed"
            report.errors.append(err)
            return StepTiming(
                "ffprobe-meta", "error", time.perf_counter() - t0, err, error=err
            )

        fmt = probe.get("format")
        if isinstance(fmt, dict):
            fmt_us = _parse_seconds_to_us(fmt.get("duration"))
            if fmt_us is not None:
                report.fmt_dur_us = fmt_us

        streams = probe.get("streams") or []
        audio = next(
            (
                s
                for s in streams
                if isinstance(s, dict) and s.get("codec_type") == "audio"
            ),
            None,
        )
        if isinstance(audio, dict):
            report.audio_codec = str(audio.get("codec_name") or "")
            report.time_base = str(audio.get("time_base") or "")
            report.stream_dur_us = _parse_seconds_to_us(audio.get("duration"))
            report.start_time_us = _parse_seconds_to_us(audio.get("start_time"))
            nb_raw = _parse_float(audio.get("nb_frames"))
            report.nb_frames = int(nb_raw) if nb_raw is not None else None
            br_raw = _parse_float(audio.get("bit_rate"))
            report.bit_rate = int(br_raw) if br_raw is not None else None

        raw_ch = probe.get("chapters") or []
        report.chapters = _snapshot_chapters(raw_ch)
        fmt_dur_s = report.fmt_dur_us / 1_000_000 if report.fmt_dur_us else None
        report.chapters_valid = _chapters_valid(report.chapters, fmt_dur_s)

        fields = [
            DiagnosticField(
                "codec", report.audio_codec or "unknown", "Audio stream codec"
            ),
            DiagnosticField(
                "time_base",
                report.time_base or "unknown",
                "Audio clock tick resolution",
            ),
            DiagnosticField(
                "bit_rate_bps", str(report.bit_rate or "n/a"), "Audio stream bitrate"
            ),
            DiagnosticField(
                "format_duration",
                format_us_pair(report.fmt_dur_us),
                "Container header duration",
            ),
            DiagnosticField(
                "stream_duration",
                format_us_pair(report.stream_dur_us),
                "Audio track header duration",
            ),
            DiagnosticField(
                "start_offset",
                format_us_pair(report.start_time_us),
                "Initial audio offset (0s expected)",
            ),
            DiagnosticField(
                "frame_count",
                str(report.nb_frames or "n/a"),
                "Header audio frame count",
            ),
            DiagnosticField(
                "chapters",
                f"{len(report.chapters)} (valid={report.chapters_valid})",
                "Chapter table sanity check",
            ),
        ]
        return StepTiming(
            "ffprobe-meta",
            "ok",
            time.perf_counter() - t0,
            f"codec={report.audio_codec or '?'}, fmt={format_us_pair(report.fmt_dur_us)}, chapters={len(report.chapters)}",
            fields=fields,
        )

    def _step_chapters() -> StepTiming:
        t0 = time.perf_counter()
        chap_out = path.with_suffix(".chapters.txt")
        proc = subprocess.run(
            [which("mp4chaps"), "--export", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        try:
            if proc.returncode == 0 and chap_out.exists():
                text = chap_out.read_text(encoding="utf-8", errors="replace")
                report.mp4chaps_text = text
                report.mp4chaps_chapters = _parse_mp4chaps_text(text)
                status = "ok"
                err = None
            else:
                status = "error"
                err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        finally:
            chap_out.unlink(missing_ok=True)

        count = len(report.mp4chaps_chapters)
        fields = [
            DiagnosticField("entries", str(count), "Parsed mp4chaps chapter markers"),
            DiagnosticField(
                "has_text",
                str(bool(report.mp4chaps_text.strip())),
                "Exported chapter text present",
            ),
        ]
        return StepTiming(
            "mp4chaps-chapters",
            status,
            time.perf_counter() - t0,
            err or f"entries={count}",
            fields=fields,
            error=err,
        )

    def _step_layout() -> StepTiming:
        t0 = time.perf_counter()
        info = inspect_layout_with_tools(path)
        report.boxes = info
        fields = [
            DiagnosticField(
                "moov_layout",
                f"{info['moov_pos']} (count={info['moov_count']})",
                "Metadata atom position relative to audio",
            ),
            DiagnosticField(
                "mdat_count", str(info["mdat_count"]), "Root audio data atoms"
            ),
            DiagnosticField(
                "stts_entries",
                str(info["audio_stts_entries"]),
                "Sample count / stts entries",
            ),
        ]
        return StepTiming(
            "mp4box-info",
            "ok",
            time.perf_counter() - t0,
            f"moov={info['moov_pos']}, mdat_count={info['mdat_count']}, stts_entries={info['audio_stts_entries']}",
            fields=fields,
        )

    def _step_headers() -> StepTiming:
        t0 = time.perf_counter()
        durations, raw = inspect_header_durations(path)
        report.header_durations = durations
        report.header_raw = raw
        fields = [
            DiagnosticField(
                k,
                f"{v / 3600:.2f} h (raw={raw.get(k.removesuffix('_s'), ('?', '?', '?'))})",
                "Raw atom duration/timescale",
            )
            for k, v in sorted(durations.items())
        ]
        summary = ", ".join(
            f"{k}={v / 3600:.2f}h" for k, v in sorted(durations.items())
        )
        return StepTiming(
            "header-durations",
            "ok",
            time.perf_counter() - t0,
            summary or "none",
            fields=fields,
            details={"durations_s": durations, "raw": raw},
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        step_results = list(
            pool.map(
                lambda fn: fn(),
                (
                    _step_mutagen,
                    _step_ffprobe,
                    _step_chapters,
                    _step_layout,
                    _step_headers,
                ),
            )
        )
    report.steps.extend(step_results)

    if deep and not report.errors:
        t0 = time.perf_counter()
        null_us, null_err = _run_null_walk_duration(path)
        report.null_walk_dur_us = null_us
        drift_us = (
            abs(report.fmt_dur_us - null_us)
            if (report.fmt_dur_us is not None and null_us is not None)
            else None
        )
        fields = [
            DiagnosticField(
                "null_walk_duration",
                format_us_pair(null_us),
                "Duration measured by streaming copy to null",
            ),
            DiagnosticField(
                "header_vs_walk_drift",
                format_us_pair(drift_us),
                "Difference vs container header duration",
            ),
        ]
        report.steps.append(
            StepTiming(
                "ffmpeg-null-walk",
                "error" if null_err else "ok",
                time.perf_counter() - t0,
                null_err
                or f"null_walk={format_us_pair(null_us)}, drift={format_us_pair(drift_us)}",
                fields=fields,
                error=null_err,
            )
        )

        t0 = time.perf_counter()
        pkt_data = ffprobe_json(
            [
                "-select_streams",
                "a:0",
                "-show_packets",
                "-show_entries",
                "packet=pts_time,dts_time,duration_time",
                str(path),
            ]
        )
        packets = (pkt_data or {}).get("packets") or []
        if isinstance(packets, list) and packets:
            report.pkt_count = len(packets)
            prev_end = -1.0
            prev_dts = -1.0
            d0 = -1.0
            for pkt in packets:
                pts = _parse_float(pkt.get("pts_time"))
                dts = _parse_float(pkt.get("dts_time"))
                dur = _parse_float(pkt.get("duration_time")) or 0.0
                if dts is not None and prev_dts >= 0 and dts < prev_dts:
                    report.back_dts += 1
                if dts is not None:
                    prev_dts = dts
                if dur > 0:
                    if d0 < 0:
                        d0 = dur
                    elif dur / d0 < 0.7 or dur / d0 > 1.4:
                        report.var_frame_dur += 1
                if pts is not None and prev_end >= 0 and abs(pts - prev_end) > 0.05:
                    report.pkt_jumps += 1
                if pts is not None:
                    prev_end = pts + dur if dur > 0 else pts
        fields = [
            DiagnosticField(
                "packets_scanned",
                str(report.pkt_count or 0),
                "Total audio packets walked",
            ),
            DiagnosticField(
                "pts_jumps", str(report.pkt_jumps), "Timestamp discontinuities (>50ms)"
            ),
            DiagnosticField(
                "backwards_dts",
                str(report.back_dts),
                "Decode timestamps moving backward",
            ),
            DiagnosticField(
                "variable_frame_dur",
                str(report.var_frame_dur),
                "Packets deviating from base frame duration",
            ),
        ]
        report.steps.append(
            StepTiming(
                "ffprobe-packets",
                "ok",
                time.perf_counter() - t0,
                f"packets={report.pkt_count}, jumps={report.pkt_jumps}, back_dts={report.back_dts}",
                fields=fields,
            )
        )

    analyze_report(report)
    return report


def restore_copyright(report: DiagnosticReport, stage_path: Path) -> str | None:
    if "cprt" not in report.tag_keys:
        return None
    try:
        mp4 = MP4(stage_path)
        if mp4.tags is None:
            return "cprt-restore-failed:missing-tags"
        if "cprt" in mp4.tags and tuple(mp4.tags["cprt"]) == report.cprt_tags:
            return None
        mp4.tags["cprt"] = list(report.cprt_tags)
        mp4.save()
        return None
    except MutagenError as exc:
        return f"cprt-restore-failed:{exc}"


def restore_tags(
    before: DiagnosticReport,
    stage_path: Path,
    *,
    debug: bool = False,
    log: list[str] | None = None,
) -> str | None:
    snap = before.tag_snapshot
    if not snap.keys:
        return None
    try:
        mp4 = MP4(stage_path)
        if mp4.tags is None:
            mp4.add_tags()
        assert mp4.tags is not None
        restored: list[str] = []
        for k, v in snap.raw_tags.items():
            if k == "covr":
                continue
            cur = mp4.tags.get(k)
            if cur is None or _normalize_tag_value(cur) != _normalize_tag_value(v):
                try:
                    mp4.tags[k] = v
                    restored.append(k)
                except (KeyError, TypeError, ValueError, MutagenError) as exc:
                    _dbg(debug, log, f"tag-restore-skip {k}: {exc}")
        if restored:
            mp4.save()
            _dbg(debug, log, f"restored tags: {', '.join(restored)}")
        return None
    except MutagenError as exc:
        return f"tag-restore-failed:{exc}"


def _restore_chapters_in_stage(
    report: DiagnosticReport,
    stage_path: Path,
    *,
    debug: bool,
    keep_chapters: bool,
    log: list[str],
) -> str | None:
    chapters_text = report.mp4chaps_text or _format_chapters_text(report.chapters)
    if not chapters_text.strip():
        return None
    staged_chap = stage_path.with_suffix(".chapters.txt")
    keep_on_exit = False
    try:
        staged_chap.write_text(chapters_text, encoding="utf-8")
        _dbg(debug, log, f"wrote staged chapters: {staged_chap}")
        rm = subprocess.run(
            [which("mp4chaps"), "--remove", str(stage_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        _dbg(debug, log, f"mp4chaps --remove rc={rm.returncode}")
        imp = subprocess.run(
            [which("mp4chaps"), "--import", str(stage_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        _dbg(debug, log, f"mp4chaps --import rc={imp.returncode}")
        if imp.returncode == 0:
            return None
        keep_on_exit = keep_chapters
        return f"mp4chaps:{(imp.stderr or imp.stdout).strip()}"
    finally:
        if not keep_on_exit:
            staged_chap.unlink(missing_ok=True)


def _format_diff(before: DiagnosticReport, after: DiagnosticReport) -> str:
    parts = [
        f"moov:{before.boxes['moov_pos']}->{after.boxes['moov_pos']}",
        f"mdat:{before.boxes['mdat_count']}->{after.boxes['mdat_count']}",
        f"stts:{before.boxes['audio_stts_entries']}->{after.boxes['audio_stts_entries']}",
        f"chapters:{len(before.chapters)}->{len(after.chapters)}",
        f"tags:{before.tag_snapshot.digest or 'none'}->{after.tag_snapshot.digest or 'none'}",
        f"issues:{before.issues}->{after.issues}",
    ]
    if after.errors:
        parts.append(f"errors:{after.errors}")
    return ", ".join(parts)


def _post_fix_violations(
    before: DiagnosticReport, after: DiagnosticReport
) -> list[str]:
    violations: list[str] = []
    if after.errors:
        violations.extend(f"error:{e}" for e in after.errors)
    if after.boxes["moov_pos"] != "before-mdat":
        violations.append(
            f"expected moov_pos=before-mdat, got {after.boxes['moov_pos']}"
        )
    if after.boxes["mdat_count"] != 1:
        violations.append(f"expected mdat_count=1, got {after.boxes['mdat_count']}")
    if before.fmt_dur and after.fmt_dur:
        if (
            after.fmt_dur > before.fmt_dur * 1.5
            or abs(after.fmt_dur - before.fmt_dur) > 60.0
        ):
            violations.append(
                f"duration-blown-up({before.fmt_dur / 3600:.2f}h->{after.fmt_dur / 3600:.2f}h)"
            )
    if before.tag_snapshot.keys and not after.tag_snapshot.keys:
        violations.append("tags-wiped")
    elif (
        before.tag_snapshot.digest
        and after.tag_snapshot.digest
        and before.tag_snapshot.digest != after.tag_snapshot.digest
    ):
        violations.append(
            f"tag-digest-drift({before.tag_snapshot.digest}->{after.tag_snapshot.digest})"
        )
    if before.tag_snapshot.cover_sha256 and (
        before.tag_snapshot.cover_sha256 != after.tag_snapshot.cover_sha256
    ):
        violations.append("cover-drift")
    violations.extend(_header_duration_mismatches(after))
    for issue in after.issues:
        code = issue_code_of(issue)
        if code not in ("moov-after-mdat", "multi-mdat"):
            violations.append(issue)
    return violations


def fix_file(
    before: DiagnosticReport,
    *,
    in_place: bool,
    keep_original: bool,
    dry_run: bool,
    on_unfixable: str,
    deep: bool,
    debug: bool,
) -> FixResult:
    src = before.path
    dest = src if in_place else _next_fixed_path(src)

    plan = build_plan(before)
    if dry_run:
        return FixResult(
            src=src,
            dest=dest,
            ok=True,
            message=f"dry-run -> {dest}",
            before=before,
        )

    if before.errors and "mutagen-error" in " ".join(before.errors):
        return FixResult(
            src=src,
            dest=None,
            ok=False,
            message=f"cannot-fix-audit-errors: {before.errors}",
            before=before,
        )

    has_chapters = bool(before.mp4chaps_text.strip() or before.chapters)
    if plan.repair_chapters and not has_chapters:
        if on_unfixable == "fail":
            return FixResult(
                src=src,
                dest=None,
                ok=False,
                message="unfixable: bad-chapters (no chapter source available)",
                before=before,
            )
        return FixResult(
            src=src,
            dest=None,
            ok=False,
            skipped=True,
            message="skipped: bad-chapters (no chapter source available)",
            before=before,
        )

    log: list[str] = []
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_path = _make_stage_path(src)
    _dbg(debug, log, f"staging path: {stage_path}")
    keep_stage = False

    def _fail(msg: str, after: DiagnosticReport | None = None) -> FixResult:
        nonlocal keep_stage
        keep_stage = debug
        return FixResult(
            src=src,
            dest=dest,
            ok=False,
            message=msg,
            before=before,
            after=after,
            staged_file=stage_path if keep_stage and stage_path.exists() else None,
            debug_log=log,
        )

    try:
        cmd = [
            which("ffmpeg"),
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(src),
            "-map_metadata",
            "0",
            "-map",
            "0:a",
            "-map",
            "0:v?",
            "-dn",
            "-map_chapters",
            "-1",
            "-c",
            "copy",
            "-disposition:v:0",
            "attached_pic",
            "-movflags",
            "+faststart",
            str(stage_path),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        _dbg(debug, log, f"ffmpeg rc={proc.returncode} err={proc.stderr.strip()!r}")
        if (
            proc.returncode != 0
            or not stage_path.exists()
            or stage_path.stat().st_size == 0
        ):
            return _fail(
                f"ffmpeg-failed: {(proc.stderr or f'exit={proc.returncode}').strip()}"
            )

        if has_chapters and (plan.repair_chapters or plan.restore_chapters_external):
            ch_err = _restore_chapters_in_stage(
                before,
                stage_path,
                debug=debug,
                keep_chapters=debug,
                log=log,
            )
            if ch_err:
                return _fail(f"chapter-restore-failed: {ch_err}")

        stage_layout = inspect_layout_with_tools(stage_path)
        if stage_layout["moov_pos"] == "after-mdat" or plan.relocate_moov:
            ok_rel, rel_err = relocate_moov_before_mdat(
                stage_path, debug=debug, log=log
            )
            if not ok_rel:
                return _fail(f"moov-relocate-failed: {rel_err}")

        if plan.restore_copyright:
            cprt_err = restore_copyright(before, stage_path)
            if cprt_err:
                return _fail(cprt_err)

        if plan.restore_tags:
            tag_err = restore_tags(before, stage_path, debug=debug, log=log)
            if tag_err:
                return _fail(tag_err)

        ref_s = before.stream_dur or before.fmt_dur
        hdr_dur, hdr_raw = inspect_header_durations(stage_path)
        _dbg(debug, log, f"post-remux headers: {hdr_dur} raw={hdr_raw}")
        if ref_s and ref_s > 0:
            mvhd_s = hdr_dur.get("mvhd_s")
            if mvhd_s is not None and (
                mvhd_s > ref_s * 1.5 or abs(mvhd_s - ref_s) > 60.0
            ):
                fixed_mvhd, mvhd_err = _sync_mvhd_duration(
                    stage_path, ref_s, debug=debug, log=log
                )
                if not fixed_mvhd:
                    return _fail(f"mvhd-repair-failed: {mvhd_err}")

        after = audit_file(stage_path, deep=deep)
        violations = _post_fix_violations(before, after)
        if violations:
            return _fail(
                f"post-audit-failed ({'; '.join(violations)}; {_format_diff(before, after)})",
                after=after,
            )

        backup: Path | None = None
        if in_place:
            backup = _next_backup_path(src)
            shutil.move(str(src), str(backup))
            try:
                shutil.move(str(stage_path), str(src))
            except OSError as exc:
                if backup.exists() and not src.exists():
                    shutil.move(str(backup), str(src))
                return _fail(f"commit-failed (rolled back): {exc}", after=after)
            if not keep_original:
                backup.unlink(missing_ok=True)
                backup = None
        else:
            shutil.move(str(stage_path), str(dest))

        return FixResult(
            src=src,
            dest=dest,
            ok=True,
            message=f"{dest} ({_format_diff(before, after)})",
            backup=backup,
            before=before,
            after=after,
            debug_log=log,
        )
    except OSError as exc:
        return _fail(f"stage-io-error: {exc}")
    finally:
        if not keep_stage:
            stage_path.unlink(missing_ok=True)


def collect_targets(inputs: list[Path]) -> list[Path]:
    files: list[Path] = []
    for item in inputs:
        if item.is_dir():
            files.extend(
                sorted(
                    p
                    for p in item.rglob("*")
                    if p.is_file() and p.suffix.lower() == ".m4b"
                )
            )
        elif item.exists():
            files.append(item)
        else:
            print(f"[MISSING] {item}", file=sys.stderr)
    return files


def _print_aligned_step(step: StepTiming, *, verbose: bool) -> None:
    desc = STEP_DEFINITIONS.get(step.name, "")
    print(f"    {step.name} ({step.status}, {format_duration_human(step.elapsed_s)})")

    if verbose and step.fields:
        rows = [(f.label, f.value, f.meaning) for f in step.fields]
        label_w = max(len("purpose"), *(len(lbl) for lbl, _, _ in rows))
        print(f"      {'purpose':<{label_w}s} : {desc}")
        val_w = max(len(val) for _, val, _ in rows)
        for lbl, val, meaning in rows:
            print(f"      {lbl:<{label_w}s} : {val:<{val_w}s} -- {meaning}")
    else:
        label_w = max(len("purpose"), len("summary"))
        print(f"      {'purpose':<{label_w}s} : {desc}")
        print(f"      {'summary':<{label_w}s} : {step.summary}")

    if step.error:
        print(f"      {'error':<{label_w}s} : {step.error}")


def print_audit_report(report: DiagnosticReport, *, verbose: bool) -> None:
    dur_h = f"{report.fmt_dur / 3600:.2f} h" if report.fmt_dur else "unknown"
    total_s = sum(s.elapsed_s for s in report.steps)
    print(f"=== {report.verdict} : {report.path} ===")

    overview = [
        ("length", dur_h),
        ("chapters", str(len(report.chapters))),
        ("moov_position", report.boxes["moov_pos"]),
        ("mdat_count", str(report.boxes["mdat_count"])),
        ("stts_entries", str(report.boxes["audio_stts_entries"])),
        ("tag_digest", report.tag_snapshot.digest or "none"),
        ("total_audit_time", format_duration_human(total_s)),
    ]
    ov_w = max(len(k) for k, _ in overview)
    for k, v in overview:
        print(f"  {k:<{ov_w}s} : {v}")

    if verbose or report.needs_fix or report.errors:
        print("\n  [Diagnostics]")
        for step in report.steps:
            _print_aligned_step(step, verbose=verbose)

    print("\n  [Analysis]")
    analysis_rows = [
        ("verdict", report.verdict),
        ("issues_count", str(len(report.issues))),
        ("fixes_count", str(len(report.needed_fixes))),
        ("errors_count", str(len(report.errors))),
    ]
    an_w = max(len(k) for k, _ in analysis_rows)
    for k, v in analysis_rows:
        print(f"    {k:<{an_w}s} : {v}")

    print("\n  [Results]")
    if not report.issues and not report.errors:
        print("    none")
    for raw_issue in report.issues:
        code = issue_code_of(raw_issue)
        spec = ISSUE_REGISTRY.get(code)
        print(f"    {raw_issue}")
        if spec is None:
            pairs = [("classification", "unknown"), ("fix_code", "none")]
        elif spec.kind == "fix":
            pairs = [
                ("classification", "fix"),
                ("fix_code", spec.fix_code or "none"),
                ("handler", spec.handler or "none"),
            ]
        else:
            pairs = [("classification", "unfixable"), ("fix_code", "none")]
        pw = max(len(lbl) for lbl, _ in pairs)
        for lbl, val in pairs:
            print(f"      {lbl:<{pw}s} : {val}")

    for err in report.errors:
        print(f"    error:{err}")
        print(f"      {'classification':<14s} : error")
    print()


def _print_fix_plan(report: DiagnosticReport, args: argparse.Namespace) -> None:
    plan = build_plan(report)
    dest = report.path if args.in_place else _next_fixed_path(report.path)
    mode = "dry-run" if args.dry_run else ("in-place" if args.in_place else "sibling")
    actions = plan.actions() or ["none"]

    print(f"=== FIX PLAN : {report.path} ===")
    rows = [
        ("mode", mode),
        ("destination", str(dest)),
        ("keep_original", str(args.keep_original if args.in_place else False)),
        ("deep_verify", str(args.deep)),
        ("debug_keep_stage", str(args.debug)),
        ("issues", ", ".join(report.issues) or "none"),
        ("actions", "; ".join(actions)),
    ]
    w = max(len(k) for k, _ in rows)
    for k, v in rows:
        print(f"  {k:<{w}s} : {v}")
    print()


def _print_fix_failure(fr: FixResult) -> None:
    print(f"=== FAIL : {fr.src} ===", file=sys.stderr)
    rows: list[tuple[str, str]] = [("reason", fr.message)]
    if fr.dest is not None:
        rows.append(("destination", str(fr.dest)))
    if fr.before is not None and fr.after is not None:
        rows.extend(
            [
                (
                    "moov",
                    f"{fr.before.boxes['moov_pos']} -> {fr.after.boxes['moov_pos']}",
                ),
                (
                    "mdat_count",
                    f"{fr.before.boxes['mdat_count']} -> {fr.after.boxes['mdat_count']}",
                ),
                (
                    "chapters",
                    f"{len(fr.before.chapters)} -> {len(fr.after.chapters)}",
                ),
                (
                    "tag_digest",
                    f"{fr.before.tag_snapshot.digest or 'none'} -> {fr.after.tag_snapshot.digest or 'none'}",
                ),
                (
                    "headers",
                    f"{fr.before.header_durations} -> {fr.after.header_durations}",
                ),
                (
                    "remaining_issues",
                    ", ".join(fr.after.issues) or "none",
                ),
            ]
        )
    if fr.staged_file is not None:
        rows.append(("kept_stage_file", str(fr.staged_file)))

    w = max(len(k) for k, _ in rows)
    for k, v in rows:
        print(f"  {k:<{w}s} : {v}", file=sys.stderr)

    if fr.debug_log:
        print("  [Debug Log]", file=sys.stderr)
        for line in fr.debug_log:
            print(f"    {line}", file=sys.stderr)
    print(file=sys.stderr)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audit-m4b",
        description="Audit and remux .m4b audiobooks with staged, failure-safe remediation.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("paths", nargs="+", type=Path, help="Files or directories")
    common.add_argument(
        "--deep",
        action="store_true",
        help="Run ffmpeg null-mux duration walk and packet inspection",
    )
    common.add_argument(
        "--workers", type=int, default=4, help="Parallel audit workers (default: 4)"
    )
    common.add_argument(
        "--verbose", "-v", action="store_true", help="Show step details"
    )
    common.add_argument(
        "--debug",
        action="store_true",
        help="Emit debug logs and keep staged/chapter files alongside original on failure",
    )
    common.add_argument("--in-place", action="store_true")
    common.add_argument(
        "--keep-original",
        action="store_true",
        help="Keep numbered .bak next to original only after a verified successful in-place fix",
    )
    common.add_argument("--dry-run", action="store_true")
    common.add_argument("--on-unfixable", choices=("skip", "fail"), default="skip")

    audit_p = sub.add_parser("audit", parents=[common], help="Diagnostic audit mode")
    audit_p.add_argument(
        "--fix",
        action="store_true",
        help="Remediate files that need fixes after auditing",
    )
    audit_p.add_argument("--json", action="store_true", dest="as_json")
    audit_p.add_argument("--csv", action="store_true")

    sub.add_parser("fix", parents=[common], help="Staged remediation mode")

    return parser


def _run_fixes(reports: list[DiagnosticReport], args: argparse.Namespace) -> int:
    failures = 0
    skipped = 0
    for r in reports:
        if not r.needs_fix and not args.dry_run:
            print(f"OK    {r.path} (no fixes needed)")
            continue
        if args.verbose:
            _print_fix_plan(r, args)
        fr = fix_file(
            r,
            in_place=args.in_place,
            keep_original=args.keep_original,
            dry_run=args.dry_run,
            on_unfixable=args.on_unfixable,
            deep=args.deep,
            debug=args.debug,
        )
        if fr.ok:
            label = "DRY  " if args.dry_run else "FIXED"
            bak_note = f", backup={fr.backup}" if fr.backup else ""
            print(f"{label} {fr.src} -> {fr.message}{bak_note}")
        elif fr.skipped:
            skipped += 1
            print(f"SKIP  {fr.src} -> {fr.message}")
        else:
            failures += 1
            _print_fix_failure(fr)

    return 1 if (failures > 0 or skipped > 0) else 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv
    if raw_argv and raw_argv[0] not in ("audit", "fix", "-h", "--help"):
        raw_argv = ["audit", *raw_argv]

    args = _build_parser().parse_args(raw_argv)
    if args.keep_original and not args.in_place:
        print("ERROR --keep-original requires --in-place", file=sys.stderr)
        return 2

    missing = check_required_tools(REQUIRED_TOOLS)
    if missing:
        for msg in missing:
            print(f"ERROR {msg}", file=sys.stderr)
        return 2

    targets = collect_targets(args.paths)
    if not targets:
        return 2

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, args.workers)
    ) as pool:
        reports = list(pool.map(lambda p: audit_file(p, deep=args.deep), targets))

    if args.command == "audit":
        if getattr(args, "as_json", False):
            payload = [
                {
                    "path": str(r.path),
                    "verdict": r.verdict,
                    "fmt_dur_us": r.fmt_dur_us,
                    "stream_dur_us": r.stream_dur_us,
                    "null_walk_dur_us": r.null_walk_dur_us,
                    "chapters": len(r.chapters),
                    "mp4chaps_chapters": len(r.mp4chaps_chapters),
                    "chapters_valid": r.chapters_valid,
                    "tag_digest": r.tag_snapshot.digest,
                    "header_durations": r.header_durations,
                    "boxes": r.boxes,
                    "issues": r.issues,
                    "needed_fixes": r.needed_fixes,
                    "errors": r.errors,
                    "steps": [s.to_dict() for s in r.steps],
                }
                for r in reports
            ]
            print(json.dumps(payload, indent=2))
        elif getattr(args, "csv", False):
            writer = csv.writer(sys.stdout)
            writer.writerow(
                [
                    "verdict",
                    "path",
                    "fmt_dur_us",
                    "stream_dur_us",
                    "null_walk_dur_us",
                    "chapters",
                    "mp4chaps_chapters",
                    "tag_digest",
                    "moov_pos",
                    "mdat_count",
                    "stts",
                    "issues",
                    "needed_fixes",
                ]
            )
            for r in reports:
                writer.writerow(
                    [
                        r.verdict,
                        str(r.path),
                        r.fmt_dur_us or "",
                        r.stream_dur_us or "",
                        r.null_walk_dur_us or "",
                        len(r.chapters),
                        len(r.mp4chaps_chapters),
                        r.tag_snapshot.digest,
                        r.boxes["moov_pos"],
                        r.boxes["mdat_count"],
                        r.boxes["audio_stts_entries"],
                        ";".join(r.issues),
                        ";".join(r.needed_fixes),
                    ]
                )
        else:
            for r in reports:
                print_audit_report(r, verbose=args.verbose)
            fix_cnt = sum(1 for r in reports if r.needs_fix)
            after_mdat_cnt = sum(
                1 for r in reports if r.boxes["moov_pos"] == "after-mdat"
            )
            print(
                f"Summary: {len(reports)} checked, {fix_cnt} need fixing, "
                f"{after_mdat_cnt} have moov after mdat"
            )

        if getattr(args, "fix", False):
            return _run_fixes(reports, args)
        return 1 if any(r.needs_fix for r in reports) else 0

    return _run_fixes(reports, args)


if __name__ == "__main__":
    raise SystemExit(main())
