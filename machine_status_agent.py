"""
JAM (Alchemist / omoikane CFM) Machine Status & Production Agent (Windows Service Ready).

Reads:
- C:\\Users\\JAM\\Documents\\JAM\\CFM\\YYYYMMDD\\*_CH1_WithCurve_YYYYMMDD_*.csv
- C:\\Users\\JAM\\Documents\\JAM\\CFM\\YYYYMMDD\\*_CH2_WithCurve_YYYYMMDD_*.csv
- C:\\Users\\JAM\\Documents\\JAM\\Operation\\YYYYMMDD\\OpeLog_*_YYYYMMDD_*.xml (optional SAMPLE/Teach windows)
- Process check: Alchemist.exe

Sends live status, production_count_today, runtime_seconds_today, shift-wise
breakdown (A/B/C), and CFM error counts (F/R) to the FME backend API.
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import glob
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

AGENT_VERSION = "1.0.0"

BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
DATA_DIR = BASE_DIR / "data"
CONFIG_FILE = BASE_DIR / "config.json"
LOG_FILE = LOGS_DIR / "agent.log"
HEARTBEAT_FILE = DATA_DIR / "heartbeat.txt"
LAST_EXIT_FILE = DATA_DIR / "last_exit.txt"
LOCK_FILE = DATA_DIR / "agent.lock"

HEARTBEAT_FILE_INTERVAL_SEC = 60.0
DEFAULT_WATCHDOG_MINUTES = 5
BACKOFF_MIN_SEC = 2.0
BACKOFF_MAX_SEC = 60.0
STALE_PROCESS_TIMEOUT_SEC = 10.0

stop_event = threading.Event()


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def has_console() -> bool:
    try:
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:
        return False


def open_shared_read(path: Path):
    """Open a file for binary reading with FILE_SHARE_READ|WRITE|DELETE on Windows."""
    if os.name == "nt":
        try:
            import msvcrt
            GENERIC_READ = 0x80000000
            FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
            OPEN_EXISTING = 3
            FILE_ATTRIBUTE_NORMAL = 0x00000080
            INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateFileW.restype = ctypes.c_void_p
            handle = kernel32.CreateFileW(
                str(path),
                GENERIC_READ,
                FILE_SHARE_ALL,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if handle is not None and handle != INVALID_HANDLE_VALUE:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
                return os.fdopen(fd, "rb")
        except OSError:
            pass
    return path.open("rb")


def shared_read_bytes(path: Path) -> bytes:
    with open_shared_read(path) as fh:
        return fh.read()


def is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return exit_code.value == 259
        return True
    finally:
        kernel32.CloseHandle(handle)


def setup_logging() -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("jam_agent")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    handler = RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    if has_console():
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    def handle_exception(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return
        logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))

    def handle_thread_exception(args: threading.ExceptHookArgs):
        if issubclass(args.exc_type, SystemExit):
            return
        logger.critical(
            "Uncaught exception in thread %s",
            args.thread.name if args.thread else "unknown",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception
    return logger


def acquire_lock(logger: logging.Logger) -> bool:
    if LOCK_FILE.exists():
        try:
            old_pid = int(LOCK_FILE.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            old_pid = -1
        if old_pid > 0 and old_pid != os.getpid() and is_pid_running(old_pid):
            logger.error("Another instance is already running (PID %d). Exiting.", old_pid)
            return False
        logger.warning("Taking over stale lock file (old PID %d).", old_pid)
    LOCK_FILE.write_text(str(os.getpid()), encoding="utf-8")
    return True


def check_previous_run(logger: logging.Logger) -> None:
    if HEARTBEAT_FILE.exists():
        try:
            last_hb = HEARTBEAT_FILE.read_text(encoding="utf-8").strip()
            logger.info("Previous run last heartbeat: %s", last_hb)
        except OSError as exc:
            logger.warning("Could not read heartbeat.txt: %s", exc)

    if LAST_EXIT_FILE.exists():
        try:
            content = LAST_EXIT_FILE.read_text(encoding="utf-8").strip()
            if content.startswith("clean_shutdown"):
                logger.info("Previous run shut down cleanly (%s)", content)
            else:
                logger.warning("Previous run exit marker unexpected: %s", content)
            LAST_EXIT_FILE.unlink()
        except OSError as exc:
            logger.warning("Could not delete last_exit.txt: %s", exc)
    else:
        if HEARTBEAT_FILE.exists():
            logger.warning("Previous run did not shut down cleanly (crash, kill or power loss)")


def log_startup_info(logger: logging.Logger) -> None:
    username = os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"
    py_ver = sys.version.replace("\n", " ")
    logger.info(
        "Startup | version=%s | pid=%d | exe=%s | python=%s | cwd=%s | user=%s | console=%s",
        AGENT_VERSION,
        os.getpid(),
        sys.executable,
        py_ver,
        os.getcwd(),
        username,
        has_console(),
    )


def check_dependencies(logger: logging.Logger) -> bool:
    required = ("json", "csv", "urllib.request", "logging.handlers", "ctypes", "subprocess", "xml.etree.ElementTree")
    for mod in required:
        try:
            __import__(mod)
        except ImportError as exc:
            logger.critical("Missing required Python module '%s': %s", mod, exc)
            return False
    return True


def load_config(path: Path) -> dict[str, Any]:
    resolved = path if path.is_absolute() else (BASE_DIR / path)
    if not resolved.exists():
        raise FileNotFoundError(f"Config file not found: {resolved}")
    with resolved.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    for key in ("machine_id", "server_url"):
        if not str(cfg.get(key, "")).strip():
            raise ValueError(f"Missing required config value '{key}' in {resolved}")
    return cfg


def is_process_running(process_name: str) -> bool:
    if not process_name:
        return True
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", f"IMAGENAME eq {process_name}", "/NH"],
            stderr=subprocess.DEVNULL,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=STALE_PROCESS_TIMEOUT_SEC,
        )
        return process_name.lower() in out.lower()
    except (subprocess.SubprocessError, OSError):
        return False


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


def get_prod_date_and_shift(dt_local: datetime) -> tuple[str, str]:
    """Return (YYYYMMDD prod_date, shift_id) for 06:00->06:00 production day."""
    mins = dt_local.hour * 60 + dt_local.minute
    if mins < 360:
        prod_dt = dt_local - timedelta(days=1)
        shift_id = "C"
    elif mins < 870:
        prod_dt = dt_local
        shift_id = "A"
    elif mins < 1380:
        prod_dt = dt_local
        shift_id = "B"
    else:
        prod_dt = dt_local
        shift_id = "C"
    return prod_dt.strftime("%Y%m%d"), shift_id


class JamMachineTracker:
    """
    Tracks JAM Alchemist / omoikane CFM logs:
      - CFM CSVs: <docs_dir>\\JAM\\CFM\\YYYYMMDD\\*_CH{1,2}_WithCurve_YYYYMMDD_*.csv
      - Operation XMLs: <docs_dir>\\JAM\\Operation\\YYYYMMDD\\OpeLog_*_YYYYMMDD_*.xml
    """

    IDLE_TIMEOUT_SEC = 35.0

    def __init__(self, idle_timeout_sec: float = IDLE_TIMEOUT_SEC) -> None:
        self.idle_timeout_sec: float = max(15.0, float(idle_timeout_sec))
        self.current_date: str = ""
        self.current_file: Path | None = None
        self.cfm_offsets: dict[Path, int] = {}
        self.ope_offsets: dict[Path, int] = {}

        self.log_status: str = "IDLE"
        self.state_code: int = 2
        self.state_name: str = "JAM_Idle"
        self.last_crimp_at: str | None = None
        self.last_heartbeat_at: str | None = None
        self.last_event: str = "Initialized"
        self.last_log_dt: datetime | None = None
        self.crimp_times: deque[datetime] = deque()

        self.production_count_today: int = 0
        self.shift_totals: dict[str, dict[str, Any]] = {
            "A": {"production_count": 0, "runtime_seconds": 0.0},
            "B": {"production_count": 0, "runtime_seconds": 0.0},
            "C": {"production_count": 0, "runtime_seconds": 0.0},
        }
        self.shift_errors_f: dict[str, int] = {"A": 0, "B": 0, "C": 0}
        self.shift_errors_r: dict[str, int] = {"A": 0, "B": 0, "C": 0}

        self._active_mins: dict[str, set[str]] = {"A": set(), "B": set(), "C": set()}
        self._sample_active: bool = False
        self._sample_intervals: list[tuple[datetime, datetime]] = []
        self._sample_started_at: datetime | None = None
        self._pending_ch: str | None = None
        self._pending_bad_ch: str | None = None
        self._pending_bad_shift: str | None = None
        self._last_activity_mono: float | None = None
        self._last_runtime_mono: float | None = None

    def _prune_crimps(self, now: datetime | None = None) -> None:
        cutoff = (now or datetime.now()) - timedelta(hours=1)
        while self.crimp_times and self.crimp_times[0] < cutoff:
            self.crimp_times.popleft()

    def get_pcs_per_hr(self) -> int:
        self._prune_crimps()
        return len(self.crimp_times)

    def get_shift_totals(self) -> dict[str, dict[str, Any]]:
        return {
            sid: {
                "production_count": int(vals["production_count"]),
                "runtime_seconds": round(float(vals["runtime_seconds"]), 1),
            }
            for sid, vals in self.shift_totals.items()
        }

    def _is_in_sample_window(self, ev_dt: datetime) -> bool:
        pad = timedelta(seconds=1)
        for s_dt, e_dt in self._sample_intervals:
            if (s_dt - pad) <= ev_dt <= (e_dt + pad):
                return True
        if self._sample_started_at is not None and ev_dt >= (self._sample_started_at - pad):
            return True
        return False

    @staticmethod
    def _parse_cfm_dt(date_raw: str, time_raw: str) -> datetime | None:
        try:
            y, m, d = map(int, date_raw.strip().split("."))
            hh, mm, ss = map(int, time_raw.strip().split(":"))
            return datetime(y, m, d, hh, mm, ss)
        except (ValueError, IndexError):
            return None

    @staticmethod
    def _parse_ope_dt(raw: str) -> datetime | None:
        # e.g. 2026-12-22T12:51:06.6783667+05:30
        s = raw.strip()
        if not s:
            return None
        try:
            # Trim fractional seconds to 6 digits and strip timezone offset for naive local comparison
            if "+" in s[10:]:
                s = s[: s.rfind("+")]
            elif "-" in s[10:]:
                s = s[: s.rfind("-")]
            if "." in s:
                head, frac = s.split(".", 1)
                s = f"{head}.{frac[:6]}"
            return datetime.fromisoformat(s)
        except ValueError:
            return None

    def _load_ope_samples(self, docs_dir: Path, date_str: str) -> None:
        base_dt = datetime.strptime(date_str, "%Y%m%d")
        next_str = (base_dt + timedelta(days=1)).strftime("%Y%m%d")
        ope_root = docs_dir / "JAM" / "Operation"
        if not ope_root.exists():
            return

        for d in (date_str, next_str):
            day_dir = ope_root / d
            if not day_dir.exists():
                continue
            for p in sorted(Path(x) for x in glob.glob(str(day_dir / f"OpeLog_*_{d}_*.xml"))):
                try:
                    tree = ET.parse(p)
                    root = tree.getroot()
                    for rec in root.findall("record"):
                        if rec.attrib.get("type") != "2":
                            continue
                        btn = rec.find("button")
                        if btn is None:
                            continue
                        bid = btn.attrib.get("btnID", "")
                        if bid not in ("0x0105", "0x0106", "0x0809"):
                            continue
                        ev_dt = self._parse_ope_dt(rec.attrib.get("datetime", ""))
                        if ev_dt is None:
                            continue
                        st = btn.attrib.get("btnStatus", "")
                        if st == "1":
                            if self._sample_started_at is None:
                                self._sample_started_at = ev_dt
                            self._sample_active = True
                        elif st == "0":
                            if self._sample_started_at is not None and ev_dt >= self._sample_started_at:
                                self._sample_intervals.append((self._sample_started_at, ev_dt))
                            self._sample_started_at = None
                            self._sample_active = False
                    self.ope_offsets[p] = p.stat().st_size
                except (ET.ParseError, OSError):
                    continue

    def _poll_ope_live(self, docs_dir: Path, date_str: str) -> None:
        base_dt = datetime.strptime(date_str, "%Y%m%d")
        next_str = (base_dt + timedelta(days=1)).strftime("%Y%m%d")
        ope_root = docs_dir / "JAM" / "Operation"
        if not ope_root.exists():
            return

        for d in (date_str, next_str):
            day_dir = ope_root / d
            if not day_dir.exists():
                continue
            for p in sorted(Path(x) for x in glob.glob(str(day_dir / f"OpeLog_*_{d}_*.xml"))):
                try:
                    size = p.stat().st_size
                    prev = self.ope_offsets.get(p, 0)
                    if size == prev:
                        continue
                    # Re-parse small XML when it grows to track live SAMPLE/CFM-Teach state
                    tree = ET.parse(p)
                    recs = tree.getroot().findall("record")
                    for rec in recs[-25:]:
                        if rec.attrib.get("type") != "2":
                            continue
                        btn = rec.find("button")
                        if btn is None:
                            continue
                        bid = btn.attrib.get("btnID", "")
                        if bid in ("0x0105", "0x0106", "0x0809"):
                            st = btn.attrib.get("btnStatus", "")
                            ev_dt = self._parse_ope_dt(rec.attrib.get("datetime", "")) or datetime.now()
                            if st == "1":
                                if not self._sample_active:
                                    self._sample_started_at = ev_dt
                                self._sample_active = True
                            elif st == "0":
                                if self._sample_started_at is not None and ev_dt >= self._sample_started_at:
                                    self._sample_intervals.append((self._sample_started_at, ev_dt))
                                self._sample_started_at = None
                                self._sample_active = False
                    self.ope_offsets[p] = size
                except (ET.ParseError, OSError):
                    continue

    def _cfm_files_for_prod_day(self, docs_dir: Path, date_str: str) -> list[Path]:
        base_dt = datetime.strptime(date_str, "%Y%m%d")
        next_str = (base_dt + timedelta(days=1)).strftime("%Y%m%d")
        cfm_root = docs_dir / "JAM" / "CFM"
        if not cfm_root.exists():
            return []
        files: list[Path] = []
        for d in (date_str, next_str):
            day_dir = cfm_root / d
            if not day_dir.exists():
                continue
            files.extend(
                sorted(Path(p) for p in glob.glob(str(day_dir / f"*_CH*_WithCurve_{d}_*.csv")))
            )
        return files

    def _process_cfm_row(self, row: list[str], date_str: str, is_live: bool) -> tuple[bool, datetime | None]:
        if len(row) < 27:
            return False, None
        ch = row[2].strip()
        if ch not in ("1", "2"):
            return False, None
        ev_dt = self._parse_cfm_dt(row[0], row[1])
        if ev_dt is None:
            return False, None

        ev_prod_date, ev_shift = get_prod_date_and_shift(ev_dt)
        if ev_prod_date != date_str:
            return False, None

        self.last_log_dt = ev_dt
        judgement = row[26].strip().lower()
        if judgement == "teaching" or self._is_in_sample_window(ev_dt):
            return False, ev_dt

        if "defect" in judgement:
            if ch == "1":
                self.shift_errors_f[ev_shift] += 1
            else:
                self.shift_errors_r[ev_shift] += 1
            if self._pending_ch is not None and self._pending_ch != ch:
                if self.production_count_today > 0:
                    self.production_count_today -= 1
                if self.shift_totals[ev_shift]["production_count"] > 0:
                    self.shift_totals[ev_shift]["production_count"] -= 1
                if self.crimp_times:
                    self.crimp_times.pop()
                self._pending_ch = None
            else:
                self._pending_bad_ch = ch
                self._pending_bad_shift = ev_shift
            return True, ev_dt

        if judgement != "good item":
            return False, ev_dt

        if self._pending_bad_ch is not None:
            if self._pending_bad_ch != ch and self._pending_bad_shift == ev_shift:
                self._pending_bad_ch = None
                self._pending_bad_shift = None
                return True, ev_dt
            self._pending_bad_ch = None
            self._pending_bad_shift = None

        # Pair CH=1 and CH=2 on the same wire; single-ended repeats increment immediately
        if self._pending_ch is None or self._pending_ch == ch:
            self._pending_ch = ch
            self.production_count_today += 1
            self.shift_totals[ev_shift]["production_count"] += 1
            self.crimp_times.append(ev_dt)
        else:
            self._pending_ch = None

        if not is_live:
            min_key = ev_dt.strftime("%Y-%m-%d %H:%M")
            if min_key not in self._active_mins[ev_shift]:
                self._active_mins[ev_shift].add(min_key)
                self.shift_totals[ev_shift]["runtime_seconds"] += 60.0
        else:
            self.last_crimp_at = datetime.now().isoformat(timespec="milliseconds")

        return True, ev_dt

    def _load_today_history(self, docs_dir: Path, date_str: str) -> None:
        self.current_date = date_str
        self.current_file = None
        self.cfm_offsets.clear()
        self.ope_offsets.clear()
        self.production_count_today = 0
        self.shift_totals = {
            "A": {"production_count": 0, "runtime_seconds": 0.0},
            "B": {"production_count": 0, "runtime_seconds": 0.0},
            "C": {"production_count": 0, "runtime_seconds": 0.0},
        }
        self.shift_errors_f = {"A": 0, "B": 0, "C": 0}
        self.shift_errors_r = {"A": 0, "B": 0, "C": 0}
        self._active_mins = {"A": set(), "B": set(), "C": set()}
        self._sample_active = False
        self._sample_intervals.clear()
        self._sample_started_at = None
        self._pending_ch = None
        self._pending_bad_ch = None
        self._pending_bad_shift = None
        self.crimp_times.clear()

        self._load_ope_samples(docs_dir, date_str)

        # Collect all CFM events across CH1 & CH2 and sort chronologically for accurate pairing
        events: list[tuple[datetime, str, list[str]]] = []
        for path in self._cfm_files_for_prod_day(docs_dir, date_str):
            try:
                raw = shared_read_bytes(path)
                last_nl = raw.rfind(b"\n")
                if last_nl == -1:
                    self.cfm_offsets[path] = 0
                    continue
                text = raw[: last_nl + 1].decode("utf-8", errors="replace")
                self.cfm_offsets[path] = last_nl + 1
                self.current_file = path
                for row in csv.reader(io.StringIO(text)):
                    if len(row) >= 27:
                        dt = self._parse_cfm_dt(row[0], row[1])
                        if dt is not None:
                            events.append((dt, row[2].strip(), row))
            except OSError:
                continue

        events.sort(key=lambda x: (x[0], x[1]))
        for _dt, _ch, row in events:
            self._process_cfm_row(row, date_str, is_live=False)

        self._prune_crimps()
        now_mono = time.monotonic()
        if self.current_file is not None:
            self.last_event = f"Tracking {self.current_file.name}"
            if self.last_log_dt is not None and 0 <= (datetime.now() - self.last_log_dt).total_seconds() <= self.idle_timeout_sec:
                self.log_status = "RUNNING"
                self.state_code = 4
                self.state_name = "JAM_Running"
                self._last_activity_mono = now_mono
                self._last_runtime_mono = now_mono

    def poll_log(self, docs_dir: Path, date_str: str) -> bool:
        if self.current_date != date_str:
            self._load_today_history(docs_dir, date_str)
            return True

        prev_status = self.log_status
        now_mono = time.monotonic()
        self._poll_ope_live(docs_dir, date_str)

        new_events: list[tuple[datetime, str, list[str]]] = []
        for path in self._cfm_files_for_prod_day(docs_dir, date_str):
            prev_offset = self.cfm_offsets.get(path, 0)
            try:
                size = path.stat().st_size
                if size < prev_offset:
                    prev_offset = 0
                if size == prev_offset:
                    continue
                with open_shared_read(path) as fh:
                    fh.seek(prev_offset)
                    raw_chunk = fh.read()
                    last_nl = raw_chunk.rfind(b"\n")
                    if last_nl == -1:
                        continue
                    text = raw_chunk[: last_nl + 1].decode("utf-8", errors="replace")
                    self.cfm_offsets[path] = prev_offset + last_nl + 1
                self.current_file = path
                for row in csv.reader(io.StringIO(text)):
                    if len(row) >= 27:
                        dt = self._parse_cfm_dt(row[0], row[1])
                        if dt is not None:
                            new_events.append((dt, row[2].strip(), row))
            except OSError as exc:
                self.last_event = f"CSV read error: {exc}"

        got_active = False
        new_events.sort(key=lambda x: (x[0], x[1]))
        for _dt, _ch, row in new_events:
            ok, _ = self._process_cfm_row(row, date_str, is_live=True)
            if ok:
                got_active = True

        if got_active:
            self.log_status = "RUNNING"
            self.state_code = 4
            self.state_name = "JAM_Running"
            if self._last_runtime_mono is not None:
                dt_sec = min(self.idle_timeout_sec, max(0.0, now_mono - self._last_runtime_mono))
                _p_date, sid = get_prod_date_and_shift(datetime.now())
                self.shift_totals[sid]["runtime_seconds"] += dt_sec
            self._last_activity_mono = now_mono
            self._last_runtime_mono = now_mono
            self.last_heartbeat_at = datetime.now().isoformat(timespec="milliseconds")
        elif self.log_status == "RUNNING":
            if self._last_activity_mono is not None and (now_mono - self._last_activity_mono) <= self.idle_timeout_sec:
                if self._last_runtime_mono is not None:
                    dt_sec = max(0.0, now_mono - self._last_runtime_mono)
                    _p_date, sid = get_prod_date_and_shift(datetime.now())
                    self.shift_totals[sid]["runtime_seconds"] += dt_sec
                self._last_runtime_mono = now_mono
            else:
                self.log_status = "IDLE"
                self.state_code = 2
                self.state_name = "JAM_Idle"
                self._last_runtime_mono = None

        self._prune_crimps()
        return self.log_status != prev_status


def post_status(server_url: str, payload: dict[str, Any], timeout: float) -> tuple[bool, str | None]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        server_url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                return True, None
            return False, f"HTTP {resp.status}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, str(exc)


def build_payload(
    cfg: dict[str, Any],
    tracker: JamMachineTracker,
    proc_running: bool,
    date_str: str,
) -> dict[str, Any]:
    require_proc = bool(cfg.get("require_process", True))
    if require_proc and not proc_running:
        effective_status = "POWER_OFF"
        state_code = 1
        state_name = "ProcessNotRunning"
    else:
        effective_status = tracker.log_status
        state_code = tracker.state_code
        state_name = tracker.state_name

    shifts = tracker.get_shift_totals()
    for sid in ("A", "B", "C"):
        shifts[sid]["cfm_error_f"] = tracker.shift_errors_f.get(sid, 0)
        shifts[sid]["cfm_error_r"] = tracker.shift_errors_r.get(sid, 0)

    err_f_total = sum(tracker.shift_errors_f.values())
    err_r_total = sum(tracker.shift_errors_r.values())
    runtime_sec = round(sum(s["runtime_seconds"] for s in shifts.values()), 1)
    prod_day_total = sum(s["production_count"] for s in shifts.values())

    return {
        "machine_id": cfg["machine_id"],
        "machine_name": cfg.get("machine_name", cfg["machine_id"]),
        "status": effective_status,
        "state_code": state_code,
        "state_name": state_name,
        "pcs_per_hr": tracker.get_pcs_per_hr(),
        "production_count_today": prod_day_total,
        "runtime_seconds_today": runtime_sec,
        "runtime_formatted_today": format_duration(runtime_sec),
        "prod_date": f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}",
        "shifts": shifts,
        "cfm_f": {"error_count": err_f_total, "wave_records": 0, "last_value": None, "last_time": None},
        "cfm_r": {"error_count": err_r_total, "wave_records": 0, "last_value": None, "last_time": None},
        "cfm_error_total_today": err_f_total + err_r_total,
        "process_running": proc_running,
        "cfm_connected": effective_status != "POWER_OFF",
        "last_crimp_at": tracker.last_crimp_at or tracker.last_heartbeat_at,
        "last_heartbeat_at": tracker.last_heartbeat_at,
        "last_event": tracker.last_event,
        "log_file": str(tracker.current_file) if tracker.current_file else None,
        "agent_timestamp": datetime.now().isoformat(timespec="seconds"),
    }


def _handle_signal(signum, _frame) -> None:
    stop_event.set()


def main() -> int:
    parser = argparse.ArgumentParser(description="JAM (Alchemist) Machine Status Agent")
    parser.add_argument("--config", default=str(CONFIG_FILE), help="Path to config.json")
    parser.add_argument("--date", default=None, help="Override YYYYMMDD date for testing")
    parser.add_argument("--crash-after", type=float, default=None, help="Simulated crash after N seconds")
    parser.add_argument("--hang-after", type=float, default=None, help="Simulated hang after N seconds")
    args = parser.parse_args()

    logger = setup_logging()
    log_startup_info(logger)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_signal)

    if not check_dependencies(logger):
        return 1
    if not acquire_lock(logger):
        return 1

    def release_lock() -> None:
        try:
            if LOCK_FILE.exists() and LOCK_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                LOCK_FILE.unlink()
        except OSError:
            pass

    check_previous_run(logger)

    try:
        cfg = load_config(Path(args.config))
    except Exception as exc:
        logger.critical("Configuration error: %s", exc)
        release_lock()
        return 1

    docs_dir = Path(cfg.get("documents_dir", r"C:\Users\JAM\Documents"))
    server_url = cfg["server_url"]
    heartbeat_sec = float(cfg.get("heartbeat_interval_sec", 2.0))
    poll_sec = max(0.1, float(cfg.get("poll_interval_sec", 0.5)))
    timeout_sec = max(1.0, float(cfg.get("request_timeout_sec", 3.0)))
    process_name = str(cfg.get("process_name", "Alchemist.exe"))
    idle_timeout_sec = float(cfg.get("idle_timeout_sec", JamMachineTracker.IDLE_TIMEOUT_SEC))
    watchdog_sec = max(30.0, float(cfg.get("watchdog_minutes", DEFAULT_WATCHDOG_MINUTES)) * 60.0)
    gap_threshold_sec = max(3.0 * poll_sec, 10.0)

    tracker = JamMachineTracker(idle_timeout_sec=idle_timeout_sec)
    last_sent_at = 0.0
    last_hb_file_wall = 0.0
    last_effective_status: str | None = None
    network_ok: bool | None = None
    backoff_sec = BACKOFF_MIN_SEC
    next_retry_mono = 0.0

    start_wall = time.time()
    last_progress_mono = time.monotonic()
    last_sleep_end_wall: float | None = None
    hanging = False

    def watchdog_loop() -> None:
        while not stop_event.wait(5.0):
            if time.monotonic() - last_progress_mono > watchdog_sec:
                logger.critical("Watchdog timeout: no main loop progress; exiting for restart")
                os._exit(2)

    threading.Thread(target=watchdog_loop, name="watchdog", daemon=True).start()

    logger.info(
        "Configured machine_id=%s | server_url=%s | documents_dir=%s | process=%s",
        cfg["machine_id"],
        server_url,
        docs_dir,
        process_name,
    )

    exit_code = 0
    tick = 0
    try:
        while not stop_event.is_set():
            tick += 1
            now_wall = time.time()
            now_mono = time.monotonic()
            uptime = now_wall - start_wall

            if args.crash_after is not None and uptime >= args.crash_after:
                logger.error("Simulated crash triggered after %.1fs", uptime)
                exit_code = 1
                break

            if args.hang_after is not None and uptime >= args.hang_after and not hanging:
                hanging = True
                logger.warning("Simulated hang triggered after %.1fs", uptime)

            if not hanging:
                if last_sleep_end_wall is not None:
                    gap = now_wall - last_sleep_end_wall
                    if gap > gap_threshold_sec:
                        logger.warning("Time gap detected (%.1fs); resetting retry backoff", gap)
                        backoff_sec = BACKOFF_MIN_SEC
                        next_retry_mono = 0.0

                try:
                    date_str = args.date or get_prod_date_and_shift(datetime.now())[0]
                    state_changed = tracker.poll_log(docs_dir, date_str)
                    proc_running = is_process_running(process_name)
                    payload = build_payload(cfg, tracker, proc_running, date_str)

                    eff_status = payload["status"]
                    status_flipped = eff_status != last_effective_status
                    should_send = state_changed or status_flipped or (now_mono - last_sent_at >= heartbeat_sec)

                    if should_send and now_mono >= next_retry_mono:
                        ok, err_msg = post_status(server_url, payload, timeout=timeout_sec)
                        if ok:
                            last_sent_at = now_mono
                            last_effective_status = eff_status
                            backoff_sec = BACKOFF_MIN_SEC
                            next_retry_mono = 0.0
                            if network_ok is not True:
                                logger.info("network OK (%s)", server_url)
                                network_ok = True
                            if state_changed or status_flipped or tick == 1:
                                logger.info(
                                    "%s -> %s (%s) | Prod=%d pcs/hr=%d Run=%s Err(F/R)=%d/%d",
                                    payload["machine_id"],
                                    eff_status,
                                    payload["state_name"],
                                    payload["production_count_today"],
                                    payload["pcs_per_hr"],
                                    payload["runtime_formatted_today"],
                                    payload["cfm_f"]["error_count"],
                                    payload["cfm_r"]["error_count"],
                                )
                        else:
                            if network_ok is not False:
                                logger.warning("network DOWN (%s): %s", server_url, err_msg)
                                network_ok = False
                            jitter = random.uniform(0.0, min(2.0, backoff_sec * 0.25))
                            next_retry_mono = now_mono + backoff_sec + jitter
                            backoff_sec = min(BACKOFF_MAX_SEC, backoff_sec * 2.0)

                    if (now_wall - last_hb_file_wall) >= HEARTBEAT_FILE_INTERVAL_SEC or tick == 1:
                        HEARTBEAT_FILE.write_text(
                            f"{now_str()} | tick={tick} | status={payload['status']} | prod={payload['production_count_today']}\n",
                            encoding="utf-8",
                        )
                        last_hb_file_wall = now_wall

                    last_progress_mono = time.monotonic()
                except Exception:
                    logger.exception("Unhandled error in main loop iteration (tick=%d)", tick)

            last_sleep_end_wall = time.time()
            stop_event.wait(poll_sec)

        if stop_event.is_set():
            LAST_EXIT_FILE.write_text(f"clean_shutdown | {now_str()}\n", encoding="utf-8")
            logger.info("Stopped cleanly")
    finally:
        release_lock()

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
