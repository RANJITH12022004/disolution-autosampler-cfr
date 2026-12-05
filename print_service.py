#!/usr/bin/env python3
"""
print_service.py - Printing operations service
Reference-aligned A4 and thermal printing over serial.
"""

import logging
import os
import pathlib
import re
import time
from datetime import datetime
from typing import Any, Dict, Optional

try:
    import serial
except ImportError:
    serial = None

try:
    import bridge_services
except ImportError:
    bridge_services = None

try:
    from report_service import (
        build_test_report_derived,
        format_duration_hhmmss,
        test_duration_seconds,
        _format_derived_number,
    )
except ImportError:
    def build_test_report_derived(td, recipe=None, report_id=None):
        return {}

    def _format_derived_number(val, decimals=3):
        return "--" if val is None else str(val)
    def format_duration_hhmmss(seconds_val):
        if seconds_val is None:
            return "--"
        try:
            total_s = int(seconds_val)
        except (TypeError, ValueError):
            return "--"
        if total_s < 0:
            return "--"
        h, rem = divmod(total_s, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    def test_duration_seconds(td):
        if not isinstance(td, dict):
            return None
        sec = td.get("durationSeconds")
        if sec is not None:
            try:
                return max(0, int(sec))
            except (TypeError, ValueError):
                pass
        return None

def _append_run_time_lines(lines, td):
    """Test duration, reflushing (when run), and total — same idea as leak-test release time."""
    status_raw = str(td.get("status", "")).lower() if isinstance(td, dict) else ""
    done_label = "TEST ABORTED" if status_raw == "aborted" else "TEST COMPLETED"
    total = test_duration_seconds(td) if isinstance(td, dict) else None
    reflush = 0
    test_sec = None
    if isinstance(td, dict):
        try:
            reflush = max(0, int(td.get("reflushDurationSec") or 0))
        except (TypeError, ValueError):
            reflush = 0
        if td.get("testDurationSec") is not None and str(td.get("testDurationSec")).strip() != "":
            try:
                test_sec = max(0, int(td.get("testDurationSec")))
            except (TypeError, ValueError):
                test_sec = None
    lines.append("")
    lines.append(done_label)
    if reflush > 0:
        if test_sec is None and total is not None:
            test_sec = max(0, int(total) - reflush)
        lines.append("Test Duration: {}".format(format_duration_hhmmss(test_sec) if test_sec is not None else "--"))
        lines.append("Reflushing: {}".format(format_duration_hhmmss(reflush)))
    lines.append("Total Test Duration: {}".format(format_duration_hhmmss(total) if total is not None else "--"))

A4_CANDIDATES = ["/dev/ttyAMA4", "/dev/ttyUSB0", "/dev/ttyUSB1", "COM3", "COM4"]
THERMAL_CANDIDATES = ["/dev/ttyAMA3", "/dev/ttyUSB0", "/dev/ttyUSB1", "COM3", "COM4"]
THERMAL_WIDTH = 32
THERMAL_LINE_CHUNK = 32
A4_TEXT_WIDTH = 80
# Blank lines after content so date/time and footer clear the cutter (avoid half-cut).
THERMAL_POST_PRINT_FEED_LINES = 10

_PRINTER_INIT_SEQ = b"\x1b\x40"
_log = logging.getLogger(__name__)

_config = {}
_a4_port = None
_a4_baud = None
_thermal_port = None
_thermal_baud = None


def init(config):
    global _config, _a4_port, _a4_baud, _thermal_port, _thermal_baud
    _config = dict(config)
    _a4_port = _config.get("A4_PORT", "/dev/ttyAMA4")
    _a4_baud = int(_config.get("A4_BAUD", 9600))
    _thermal_port = _config.get("THERMAL_PORT", "/dev/ttyAMA3")
    _thermal_baud = int(_config.get("THERMAL_BAUD", 9600))


def _is_windows_com_port(port: str) -> bool:
    return bool(port and str(port).strip().upper().startswith("COM"))


def _port_exists(port: str) -> bool:
    if not port:
        return False
    if _is_windows_com_port(port):
        return True
    return os.path.exists(port)


def _probe_port(port: str, candidates: list) -> str:
    cands = ([port] if port else []) + [c for c in candidates if c and c != port]
    if bridge_services:
        return bridge_services.probe_and_choose_port(port, candidates=cands)
    if port and _port_exists(port):
        return port
    for p in candidates:
        if p and _port_exists(p):
            return p
    raise FileNotFoundError(2, "Serial device not found", port or "no-config")


def check_printer_status(printer_type: str = "a4") -> Dict[str, Any]:
    port = _a4_port if printer_type == "a4" else _thermal_port
    baud = _a4_baud if printer_type == "a4" else _thermal_baud
    if not serial:
        return {"available": False, "error": "pyserial not installed", "port": port}
    if not _port_exists(port):
        return {"available": False, "error": f"Printer port not found: {port}", "port": port}
    try:
        ser = serial.Serial(port=port, baudrate=baud, timeout=1.0)
        ser.close()
        return {"available": True, "port": port, "baud": baud}
    except Exception as e:
        return {"available": False, "error": str(e), "port": port}


def a4_printer_connected() -> bool:
    """Lightweight: True when configured A4 serial device node exists (printer attached)."""
    return bool(_a4_port and _port_exists(_a4_port))


def _open_a4_serial(port: str, baud: int):
    params = dict(
        port=port,
        baudrate=baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=2,
        write_timeout=2,
    )
    try:
        return serial.Serial(**params)
    except Exception:
        time.sleep(0.5)
        return serial.Serial(**params)


def _send_printer_init(ser) -> None:
    ser.write(_PRINTER_INIT_SEQ)
    ser.flush()
    time.sleep(0.05)


def _send_bytes_chunked(ser, data: bytes, baud: int, chunk_size: int = 64) -> None:
    delay = 0.08 if baud <= 9600 else 0.04
    for i in range(0, len(data), chunk_size):
        ser.write(data[i : i + chunk_size])
        ser.flush()
        if i + chunk_size < len(data):
            time.sleep(delay)
    time.sleep(0.1)


def _send_text_chunked(ser, text: str, baud: int, chunk_size: int = 64) -> None:
    try:
        data = text.encode("utf-8", errors="replace")
    except Exception:
        data = text.encode("latin-1", errors="replace")
    _send_bytes_chunked(ser, data, baud, chunk_size=chunk_size)


def _thermal_sep(char: str, width: int = THERMAL_WIDTH) -> str:
    return (char * width)[:width]


def _fit_thermal_line(line: str, width: int = THERMAL_WIDTH) -> list:
    """Split or truncate a single logical line to at most `width` characters per row."""
    s = str(line) if line is not None else ""
    if not s.strip() and s == "":
        return [""]
    if len(s) <= width:
        return [s]
    out = []
    while s:
        out.append(s[:width])
        s = s[width:]
    return out


def _apply_thermal_line_spacing(lines: list, width: int = THERMAL_WIDTH) -> list:
    """Extra blank line after each printed row for readable line spacing."""
    out: list = []
    for line in lines:
        for part in _fit_thermal_line(line, width):
            out.append(part)
            if part.strip():
                out.append("")
    return out


def _compact_thermal_lines(lines: list, width: int = THERMAL_WIDTH) -> list:
    """Fit thermal lines without adding filler space between every row."""
    out: list = []
    previous_blank = False
    for line in lines:
        parts = _fit_thermal_line(line, width)
        for part in parts:
            is_blank = not str(part or "").strip()
            if is_blank and previous_blank:
                continue
            out.append(part)
            previous_blank = is_blank
    while out and not str(out[-1] or "").strip():
        out.pop()
    return out


def _send_text_to_thermal(ser, text: str, baud: int) -> None:
    """
    Send thermal text one line at a time (max THERMAL_WIDTH chars per row).
    Avoids buffer overrun that drops the start of long chunked writes.
    """
    line_delay = 0.06 if baud <= 9600 else 0.035
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for line in text.split("\n"):
        if line == "":
            ser.write(b"\n")
            ser.flush()
            time.sleep(0.02)
            continue
        for chunk in _fit_thermal_line(line, THERMAL_LINE_CHUNK):
            payload = (chunk + "\n").encode("latin-1", errors="replace")
            ser.write(payload)
            ser.flush()
            time.sleep(line_delay)
    for _ in range(THERMAL_POST_PRINT_FEED_LINES):
        ser.write(b"\n")
        ser.flush()
        time.sleep(0.06)
    time.sleep(0.5)


def _send_text_to_a4(ser, text: str, baud: int) -> int:
    text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    data = text.encode("utf-8", errors="replace")
    _send_bytes_chunked(ser, data, baud, chunk_size=512)
    return len(data)


def _format_ts_readable(ts: Any) -> str:
    if ts is None:
        return "--"
    if isinstance(ts, datetime):
        dt = ts.astimezone() if ts.tzinfo is not None else ts
        return dt.strftime("%d/%m/%Y %H:%M:%S")
    s = str(ts).strip()
    if not s:
        return "--"
    try:
        s = s[:-1] + "+00:00" if s[-1:] in ("Z", "z") else s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%d/%m/%Y %H:%M:%S")
    except Exception:
        return str(ts)


def _split_ts_date_and_time(ts: Any) -> tuple:
    """Return (date, time) strings for separate thermal print lines."""
    full = _format_ts_readable(ts)
    if full == "--":
        return "--", "--"
    parts = full.split(" ", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return full, "--"


def _wrap_lines(lines: list, width: int) -> list:
    out = []
    for line in lines:
        if "\t" in line:
            out.append(line)
            continue
        if len(line) <= width:
            out.append(line)
            continue
        words = line.split()
        if not words:
            out.append("")
            continue
        cur = ""
        for w in words:
            nxt = w if not cur else (cur + " " + w)
            if len(nxt) <= width:
                cur = nxt
            else:
                if cur:
                    out.append(cur)
                cur = w
        if cur:
            out.append(cur)
    return out


def _truncate_with_ellipsis(value: Any, max_len: int) -> str:
    s = "" if value is None else str(value)
    if max_len <= 0:
        return ""
    if len(s) <= max_len:
        return s
    if max_len <= 3:
        return "." * max_len
    return s[: max_len - 3] + "..."


def _append_two_column_pairs(lines: list, pairs: list, width: int) -> None:
    """Append key/value pairs as two aligned columns for A4 text output."""
    if width < 40:
        for label, value in pairs:
            lines.append(f"{label}: {value}")
        return
    gap = 4
    col_w = max(18, (width - gap) // 2)
    value_w = max(8, col_w - 2)

    def _cell(label: Any, value: Any) -> str:
        lbl = _truncate_with_ellipsis(label, 22)
        val = _truncate_with_ellipsis(value, value_w)
        text = f"{lbl}: {val}".strip()
        return text.ljust(col_w)[:col_w]

    normalized = [(str(k or "--"), str(v if v not in (None, "") else "--")) for k, v in pairs]
    for i in range(0, len(normalized), 2):
        left = _cell(normalized[i][0], normalized[i][1])
        right = ""
        if i + 1 < len(normalized):
            right = _cell(normalized[i + 1][0], normalized[i + 1][1])
        lines.append(left + (" " * gap) + right)



def _fmt_density_val(val: Any) -> str:
    if val is None or val == "":
        return "--"
    try:
        f = float(val)
        return f"{f:.3f}".rstrip("0").rstrip(".") if f != int(f) else str(int(f))
    except (TypeError, ValueError):
        return str(val)


def _cell_str(val: Any) -> str:
    if val is None or val in ("", "__"):
        return "--"
    return str(val)


def _normalize_pass_fail(value: Any) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in ("pass", "passed"):
        return "Pass"
    if low in ("fail", "failed"):
        return "Fail"
    return s


def _effective_approval_result(report_data: Dict[str, Any], td: Dict[str, Any]) -> str:
    candidates = []
    if isinstance(report_data, dict):
        candidates.extend([
            report_data.get("approvalPassFail"),
            report_data.get("approvalResult"),
            report_data.get("passFail"),
        ])
    if isinstance(td, dict):
        candidates.extend([
            td.get("approvalPassFail"),
            td.get("approvalResult"),
            td.get("passFail"),
        ])
        for row in td.get("stepResults") or []:
            if not isinstance(row, dict):
                continue
            candidates.extend([row.get("resultText"), row.get("result")])
    for value in candidates:
        normalized = _normalize_pass_fail(value)
        if normalized and normalized.lower() not in ("pending", "pending approval", "--", "n/a"):
            return normalized
    return ""


def _drum_approval_results(report_data: Dict[str, Any], td: Dict[str, Any]) -> list:
    """Dissolution: single Pass/Fail result (no friability drum rows)."""
    fallback = _effective_approval_result(report_data, td)
    return [("Result", _normalize_pass_fail(fallback) or "--")]


def _effective_step_row_count(td: Dict[str, Any]) -> int:
    """Rows to print: actual stepResults only (not recipe stepCount)."""
    if not isinstance(td, dict):
        return 0
    results = td.get("stepResults") or []
    if isinstance(results, list) and results:
        return len(results)
    cs = td.get("completedSteps")
    if cs is not None:
        try:
            return max(0, int(cs))
        except (TypeError, ValueError):
            pass
    return 0


def _section_sep(char: str, width: int, thermal: bool) -> str:
    if thermal:
        return _thermal_sep(char, width)
    return char * width


def _thermal_test_data_row(sn: int, cnt: str, vol: str, dvol: str, bulk: str, tap: str) -> str:
    """Legacy tap-density row (kept for reference layouts)."""
    return f"{sn:>2} {str(cnt):>4} {str(vol):>5} {str(dvol):>4} {str(bulk):>4} {str(tap):>4}"


def _fmt_weight_val(val: Any) -> str:
    if val is None or val in ("", "__"):
        return "--"
    try:
        f = float(val)
        return f"{f:.3f}".rstrip("0").rstrip(".") if f != int(f) else str(int(f))
    except (TypeError, ValueError):
        return str(val)


def _fmt_friability_pct(val: Any) -> str:
    if val is None or val in ("", "__"):
        return "--"
    try:
        f = float(val)
        return f"{f:.3f}".rstrip("0").rstrip(".") + "%"
    except (TypeError, ValueError):
        return str(val)


def _effective_friability_step_count(td: Dict[str, Any]) -> int:
    """Rows to print: matches on-screen report preview."""
    if not isinstance(td, dict):
        return 0
    results = td.get("stepResults") or []
    if isinstance(results, list) and results:
        return len(results)
    sc = td.get("stepCount")
    if sc is not None:
        try:
            n = int(sc)
            if n > 0:
                return n
        except (TypeError, ValueError):
            pass
    if td.get("initialWeight") is not None or td.get("finalWeight") is not None:
        return 1
    return _effective_step_row_count(td)


def _friability_step_row_values(td: Dict[str, Any], results: list, index: int) -> Dict[str, str]:
    r = results[index] if index < len(results) and isinstance(results[index], dict) else {}
    w1 = r.get("initialWeight")
    if w1 in (None, ""):
        w1 = td.get("initialWeight")
    w2 = r.get("finalWeight")
    if w2 in (None, ""):
        w2 = td.get("finalWeight")
    diff = r.get("weightDifference")
    if diff in (None, ""):
        diff = td.get("weightDifference")
    fri = r.get("friabilityPercent")
    if fri in (None, ""):
        fri = td.get("friabilityPercent")
    trend = r.get("weightTrend")
    if trend in (None, ""):
        trend = td.get("weightTrend")
    result = r.get("resultText")
    if result in (None, "") or str(result).strip().lower() == "pending approval":
        result = td.get("approvalPassFail") or "--"
    return {
        "w1": _fmt_weight_val(w1),
        "w2": _fmt_weight_val(w2),
        "diff": _fmt_weight_val(diff),
        "friability": _fmt_friability_pct(fri),
        "trend": _cell_str(trend),
        "result": _cell_str(result),
    }


_THERMAL_FRIABILITY_DATA_HEADER = f"{'#':>2} {'W1g':>5} {'W2g':>5} {'Diffg':>5} {'Fri%':>5}"


def _format_thermal_friability_test_data_table(td: Dict[str, Any], width: int = THERMAL_WIDTH) -> list:
    """Compact friability step table for 32-char thermal paper."""
    w = width
    results = td.get("stepResults") or []
    row_count = _effective_friability_step_count(td)
    lines = [
        _section_sep("=", w, True),
        "TEST DATA",
        _section_sep("-", w, True),
        _THERMAL_FRIABILITY_DATA_HEADER,
        _section_sep("-", w, True),
    ]
    for i in range(row_count):
        row = _friability_step_row_values(td, results, i)
        lines.append(
            f"{i + 1:>2} {row['w1']:>5} {row['w2']:>5} {row['diff']:>5} {row['friability']:>5}"
        )
        trend_line = f" Trend: {row['trend']}  Result: {row['result']}"
        lines.extend(_fit_thermal_line(trend_line, w))
    lines.append(_section_sep("-", w, True))
    return lines


_THERMAL_TEST_DATA_HEADER = f"{'#':>2} {'Cnt':>4} {'Vol':>5} {'dV':>4} {'Blk':>4} {'Tap':>4}"


def _format_thermal_test_data_table(
    row_count: int, results: list, steps: Optional[list] = None, width: int = THERMAL_WIDTH
) -> list:
    """Compact fixed-width step table for 32-char thermal paper."""
    w = width
    lines = [
        "",
        _section_sep("=", w, True),
        "TEST DATA",
        _section_sep("-", w, True),
        _THERMAL_TEST_DATA_HEADER,
        _section_sep("-", w, True),
    ]
    steps = steps if isinstance(steps, list) else []
    for i in range(row_count):
        r = results[i] if i < len(results) and isinstance(results[i], dict) else {}
        cnt = "--"
        if i < len(steps) and isinstance(steps[i], dict):
            cnt = _cell_str(steps[i].get("tapCount"))
        vol = _cell_str(r.get("volumeMl"))
        dvol = r.get("volumeDeltaMl", "__")
        if dvol not in (None, "", "__"):
            dvol = _fmt_density_val(dvol)
        else:
            dvol = _cell_str(dvol)
        bulk = r.get("bulkDensity", "__")
        if bulk not in (None, "", "__"):
            bulk = _fmt_density_val(bulk)
        else:
            bulk = _cell_str(bulk)
        tap = r.get("tapDensity", "__")
        if tap not in (None, "", "__"):
            tap = _fmt_density_val(tap)
        else:
            tap = _cell_str(tap)
        lines.append(_thermal_test_data_row(i + 1, cnt, vol, dvol, bulk, tap))
    lines.extend(["", _section_sep("-", w, True), ""])
    return lines


def _stat_display_value(val: dict) -> Any:
    """Single statistic value for print (value field, else mean)."""
    if val.get("value") is not None:
        return val.get("value")
    if val.get("mean") is not None:
        mean = val.get("mean")
        min_v = val.get("min")
        max_v = val.get("max")
        if min_v is not None or max_v is not None:
            return f"Avg: {mean} | Min: {min_v if min_v is not None else '--'} | Max: {max_v if max_v is not None else '--'}"
        return mean
    if val.get("Mean") is not None:
        mean = val.get("Mean")
        min_v = val.get("Min")
        max_v = val.get("Max")
        if min_v is not None or max_v is not None:
            return f"Avg: {mean} | Min: {min_v if min_v is not None else '--'} | Max: {max_v if max_v is not None else '--'}"
        return mean
    return None


def _recipe_total_tap_count(recipe: Dict[str, Any]) -> Optional[int]:
    if not isinstance(recipe, dict):
        return None
    ct = recipe.get("customTotalTaps")
    if ct is not None and ct != "":
        try:
            n = int(ct)
            if n > 0:
                return n
        except (TypeError, ValueError):
            pass
    steps = recipe.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    total = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        try:
            total += int(step.get("tapCount") or 0)
        except (TypeError, ValueError):
            pass
    return total if total > 0 else None


def _recipe_total_taps_from_steps_only(recipe: Dict[str, Any]) -> Optional[int]:
    """A4 text report helper: sum only per-step taps, ignore custom total taps."""
    if not isinstance(recipe, dict):
        return None
    steps = recipe.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    total = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        try:
            total += int(step.get("tapCount") or 0)
        except (TypeError, ValueError):
            pass
    return total if total > 0 else None


def _performed_total_taps(td: Dict[str, Any], recipe: Dict[str, Any]) -> Optional[int]:
    """Sum taps only for steps that were actually performed."""
    if not isinstance(td, dict):
        return None
    results = td.get("stepResults") or []
    if not isinstance(results, list) or not results:
        return None
    steps = recipe.get("steps") if isinstance(recipe, dict) else []
    if not isinstance(steps, list):
        steps = []
    total = 0
    found = False
    for i in range(len(results)):
        step_taps = None
        if i < len(steps) and isinstance(steps[i], dict):
            step_taps = steps[i].get("tapCount")
        if step_taps in (None, "") and isinstance(results[i], dict):
            step_taps = results[i].get("tapCount")
        try:
            n = int(step_taps)
            if n > 0:
                total += n
                found = True
        except (TypeError, ValueError):
            continue
    return total if found else None


def _completed_steps_total_taps(td: Dict[str, Any], recipe: Dict[str, Any]) -> Optional[int]:
    """
    Fallback total taps from recipe steps limited to completed step count.
    Keeps totals aligned with "completed/performed" semantics.
    """
    if not isinstance(td, dict) or not isinstance(recipe, dict):
        return None
    steps = recipe.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    try:
        completed = int(td.get("completedSteps"))
    except (TypeError, ValueError):
        return None
    if completed <= 0:
        return None
    count = min(completed, len(steps))
    total = 0
    found = False
    for i in range(count):
        step = steps[i] if i < len(steps) and isinstance(steps[i], dict) else {}
        try:
            n = int(step.get("tapCount") or 0)
            if n > 0:
                total += n
                found = True
        except (TypeError, ValueError):
            continue
    return total if found else None


def _performed_diff_last_two_steps(td: Dict[str, Any]) -> Any:
    """
    Difference between last two performed step volumes.
    If only one performed step exists, use its available volume delta.
    """
    if not isinstance(td, dict):
        return None
    results = td.get("stepResults") or []
    if not isinstance(results, list) or not results:
        return None
    if len(results) >= 2:
        try:
            v1 = float((results[-2] or {}).get("volumeMl"))
            v2 = float((results[-1] or {}).get("volumeMl"))
            return abs(v2 - v1)
        except Exception:
            return None
    one = results[0] if isinstance(results[0], dict) else {}
    try:
        dv = one.get("volumeDeltaMl")
        if dv in (None, ""):
            return None
        return abs(float(dv))
    except Exception:
        return None


def _append_derived_test_summary_and_result(
    lines: list, derived: Dict[str, Any], width: int, thermal: bool
) -> None:
    """Dissolution: no friability weight / drum summary block."""
    return


def _normalize_validation_runs(td: Dict[str, Any], report_data: Dict[str, Any]) -> list:
    if not isinstance(td, dict):
        td = {}
    runs = td.get("validationRuns") or report_data.get("validationRuns")
    if runs and isinstance(runs, list) and len(runs) > 0:
        return [r if isinstance(r, dict) else {} for r in runs]
    return [
        {
            "usp": td.get("usp") or report_data.get("usp"),
            "validationSubtype": td.get("validationSubtype") or report_data.get("validationSubtype"),
            "rpm": td.get("rpm", report_data.get("rpm")),
            "currentRpm": td.get("currentRpm", report_data.get("currentRpm")),
            "rpmTolerance": td.get("rpmTolerance", report_data.get("rpmTolerance")),
            "rpmPass": td.get("rpmPass", report_data.get("rpmPass")),
            "delta": td.get("delta", report_data.get("delta")),
            "setpoint": td.get("setpoint", report_data.get("setpoint")),
            "tolerance": td.get("tolerance", report_data.get("tolerance")),
            "expectedTolerance": td.get("expectedTolerance", report_data.get("expectedTolerance")),
            "temperatureChannels": td.get("temperatureChannels", report_data.get("temperatureChannels")),
            "sampleVolumeTarget": td.get("sampleVolumeTarget", report_data.get("sampleVolumeTarget")),
            "sampleVolumeMeasured": td.get("sampleVolumeMeasured", report_data.get("sampleVolumeMeasured")),
            "sampleVolumeTolerance": td.get("sampleVolumeTolerance", report_data.get("sampleVolumeTolerance")),
            "sampleVolumePass": td.get("sampleVolumePass", report_data.get("sampleVolumePass")),
            "delta": td.get("delta", report_data.get("delta")),
            "timeMinutes": td.get("timeMinutes", report_data.get("timeMinutes")),
            "validationDurationSec": td.get("validationDurationSec", report_data.get("validationDurationSec") or td.get("durationSeconds", report_data.get("durationSeconds"))),
            "durationSeconds": td.get("durationSeconds", report_data.get("durationSeconds")),
            "status": td.get("status", report_data.get("status")),
            "validationStartTime": td.get("validationStartTime", report_data.get("validationStartTime") or td.get("testStartTime", report_data.get("testStartTime"))),
            "validationEndTime": td.get("validationEndTime", report_data.get("validationEndTime") or td.get("testEndTime", report_data.get("testEndTime"))),
            "completedAt": td.get("completedAt", report_data.get("completedAt")),
        }
    ]


def _validation_subtype(run: Dict[str, Any]) -> str:
    return str(run.get("validationSubtype") or "").strip().lower()


def _fmt_signed_delta(val: Any) -> str:
    if val is None or val in ("", "--"):
        return "--"
    try:
        n = float(val)
        return f"{'+' if n >= 0 else ''}{n:.2f}"
    except (TypeError, ValueError):
        return _cell_str(val)


def _validation_run_detail_pairs(run: Dict[str, Any]) -> list:
    pairs = [
        ("Start Time", _format_ts_readable(run.get("validationStartTime") or run.get("testStartTime"))),
        ("End Time", _format_ts_readable(run.get("validationEndTime") or run.get("testEndTime") or run.get("completedAt"))),
    ]
    sub = _validation_subtype(run)
    if sub == "temperature":
        pairs.extend([
            ("Type", "Temperature"),
            ("Bath (°C)", _cell_str(run.get("bath"))),
            ("External (°C)", _cell_str(run.get("external"))),
            ("Measured (°C)", _cell_str(run.get("measured"))),
            ("Tolerance (± °C)", _cell_str(run.get("tolerance"))),
        ])
        channels = run.get("temperatureChannels") or []
        if isinstance(channels, list):
            for ch in channels:
                if not isinstance(ch, dict):
                    continue
                label = ch.get("label") or "Channel"
                live = ch.get("live")
                try:
                    live_s = f"{float(live):.1f}" if live is not None else "--"
                except (TypeError, ValueError):
                    live_s = _cell_str(live)
                pairs.append((str(label), f"Live {live_s} / Δ {_fmt_signed_delta(ch.get('delta'))}"))
    elif sub == "rpm":
        pairs.extend([
            ("Type", "RPM"),
            ("Target RPM", _cell_str(run.get("rpm"))),
            ("Live RPM", _cell_str(run.get("currentRpm") or run.get("tachometerRpm"))),
            ("Δ vs target", _fmt_signed_delta(run.get("delta"))),
        ])
    elif sub in ("sample-volume", "sample_volume"):
        sv_pass = run.get("sampleVolumePass")
        sv_pass_label = "Pass" if sv_pass is True else ("Fail" if sv_pass is False else "--")
        pairs.extend([
            ("Type", "Sample Volume"),
            ("Target (mL)", _cell_str(run.get("sampleVolumeTarget"))),
            ("Tolerance (± mL)", _cell_str(run.get("sampleVolumeTolerance"))),
            ("Measured (mL)", _cell_str(run.get("sampleVolumeMeasured"))),
            ("Δ vs target", _fmt_signed_delta(run.get("delta"))),
            ("Result", sv_pass_label),
        ])
    elif sub == "physical":
        pairs.extend([
            ("Type", "Physical Parameters"),
            ("Acknowledged", "Yes" if run.get("acknowledged") else "No"),
        ])
    else:
        pairs.extend([
            ("Type", _cell_str(run.get("usp") or sub or "Validation")),
        ])
    dur = run.get("validationDurationSec") or run.get("durationSeconds")
    if dur is not None:
        try:
            pairs.append(("Elapsed", f"{int(dur)} s"))
        except (TypeError, ValueError):
            pass
    pairs.append(("Status", _cell_str(run.get("status"))))
    return pairs


def _validation_usp_label(run: Dict[str, Any]) -> str:
    sub = _validation_subtype(run)
    if sub == "temperature":
        return "Temperature Validation"
    if sub == "rpm":
        return "RPM Validation"
    if sub in ("sample-volume", "sample_volume"):
        return "Sample Volume Validation"
    if sub == "physical":
        return "Physical Parameters"
    if sub in ("combined", "suite"):
        return "Combined Validation"
    usp = run.get("usp")
    if usp:
        return str(usp)
    return "Validation"


def _validation_expected_display(run: Dict[str, Any]) -> str:
    expected = run.get("expectedTapCount", "--")
    tol = run.get("expectedTolerance")
    if tol is not None and expected not in (None, "--", ""):
        try:
            return f"{expected} (+/-{tol})"
        except (TypeError, ValueError):
            pass
    return _cell_str(expected)


def _validation_overall_status_label(td: Dict[str, Any], report_data: Dict[str, Any]) -> str:
    overall = td.get("status") or report_data.get("status") or "--"
    s = str(overall).strip()
    low = s.lower()
    if low == "pass":
        return "Pass"
    if low == "fail":
        return "Fail"
    if low == "aborted":
        return "Aborted"
    return s or "--"


def _format_thermal_validation_runs_block(runs: list, width: int = THERMAL_WIDTH) -> list:
    w = width
    lines = ["", "VALIDATION RESULTS", _thermal_sep("-", w)]
    for idx, run in enumerate(runs):
        if idx > 0:
            lines.append("")
        lines.append(_validation_usp_label(run))
        for label, val in _validation_run_detail_pairs(run):
            if label in ("Start Time", "End Time"):
                continue
            lines.append(f"{label}: {val}")
    lines.extend(["", _thermal_sep("-", w), ""])
    return lines


def _append_validation_report_details(
    lines: list, td: Dict[str, Any], report_data: Dict[str, Any], width: int, thermal: bool
) -> None:
    if not isinstance(td, dict):
        td = {}
    runs = _normalize_validation_runs(td, report_data)
    overall_label = _validation_overall_status_label(td, report_data)
    ts_end = (
        report_data.get("validationEndTime")
        or td.get("validationEndTime")
        or report_data.get("testEndTime")
        or td.get("testEndTime")
        or (runs[-1].get("validationEndTime") if runs else None)
        or (runs[-1].get("testEndTime") if runs else None)
        or report_data.get("completedAt")
        or td.get("completedAt")
        or (runs[-1].get("completedAt") if runs else None)
        or report_data.get("createdAt")
        or td.get("createdAt")
    )
    ts_start = (
        report_data.get("validationStartTime")
        or td.get("validationStartTime")
        or report_data.get("testStartTime")
        or td.get("testStartTime")
        or (runs[0].get("validationStartTime") if runs else None)
        or (runs[0].get("testStartTime") if runs else None)
        or report_data.get("createdAt")
        or td.get("createdAt")
    )
    remarks = report_data.get("remarks")
    if remarks is None:
        remarks = td.get("remarks")
    dash = "" if thermal else ("-" * width)

    if thermal:
        start_date, start_time = _split_ts_date_and_time(ts_start)
        end_date, end_time = _split_ts_date_and_time(ts_end)
        lines.extend(
            [
                "",
                "VALIDATION INFORMATION",
                f"Overall Status: {overall_label}",
                f"Start Date: {start_date}",
                f"Start Time: {start_time}",
                f"Completed Date: {end_date}",
                f"Completed Time: {end_time}",
                "",
            ]
        )
        if runs:
            lines.extend(_format_thermal_validation_runs_block(runs, width))
        else:
            lines.extend(["", "VALIDATION RESULTS", "No validation data", ""])
    else:
        lines.extend(["", "VALIDATION INFORMATION", dash if dash else ""])
        _append_two_column_pairs(
            lines,
            [
                ("Overall Status", overall_label),
                ("Start Time", _format_ts_readable(ts_start)),
                ("Completed", _format_ts_readable(ts_end)),
            ],
            width,
        )
        lines.extend(["", "VALIDATION RESULTS", dash if dash else ""])
        if not runs:
            lines.append("No validation data")
        for idx, run in enumerate(runs):
            if idx > 0:
                lines.append("")
            lines.append(_validation_usp_label(run))
            _append_two_column_pairs(lines, _validation_run_detail_pairs(run), width)
        lines.append("")

    if remarks not in (None, ""):
        if thermal:
            lines.extend(["", "REMARKS:", str(remarks), ""])
        else:
            lines.extend(["", "REMARKS", dash if dash else ""])
            lines.append("Remarks: " + str(remarks))
            lines.append("")


def _format_thermal_run_detail_lines(td: Dict[str, Any], run_details: Any, width: int = THERMAL_WIDTH) -> list:
    mode = _cell_str(td.get("mode")) if isinstance(td, dict) else "--"
    target = _cell_str(td.get("target")) if isinstance(td, dict) else "--"
    details = str(run_details or "").strip()
    prefix = details
    if details:
        marker = "Mode:"
        idx = details.find(marker)
        if idx >= 0:
            prefix = details[:idx].strip(" ,.")
            rest = details[idx:]
            target_idx = rest.find("Target:")
            if target_idx >= 0:
                mode = rest[len("Mode:"):target_idx].strip(" ,")
                target = rest[target_idx + len("Target:"):].strip(" ,")
            else:
                mode = rest[len("Mode:"):].strip(" ,")
    lines = ["Run Details:"]
    if prefix:
        lines.extend(_fit_thermal_line(prefix + ".", width))
    if mode and mode != "--":
        lines.append(f"Mode: {mode}")
    if target and target != "--":
        lines.append(f"Target: {target}")
    return lines


def _fmt_report_time_only(ts: Any) -> str:
    """HH:MM:SS from ISO-ish timestamp or already-formatted time."""
    if ts is None or ts == "":
        return "--"
    s = str(ts).strip()
    if re.match(r"^\d{1,2}:\d{2}(:\d{2})?$", s):
        parts = s.split(":")
        if len(parts) == 2:
            return "{:02d}:{:02d}:00".format(int(parts[0]), int(parts[1]))
        return "{:02d}:{:02d}:{:02d}".format(int(parts[0]), int(parts[1]), int(parts[2]))
    date_s, time_s = _split_ts_date_and_time(s)
    return time_s if time_s and time_s != "--" else "--"


def _append_step_details_two_col(lines: list, steps: list, width: int, thermal: bool) -> None:
    """Two-column Step / RPM / Duration layout."""
    if not isinstance(steps, list) or not steps:
        lines.append("  (no steps)")
        return
    normalized = []
    for i, st in enumerate(steps):
        if not isinstance(st, dict):
            continue
        rpm = st.get("rpm")
        dur = st.get("durationHms") or st.get("setTime") or st.get("duration") or st.get("time")
        if dur is None and st.get("durationSeconds") is not None:
            try:
                from report_service import format_duration_hhmmss
                dur = format_duration_hhmmss(int(st.get("durationSeconds")))
            except Exception:
                dur = str(st.get("durationSeconds"))
        normalized.append((i + 1, rpm, dur or "--"))
    if not normalized:
        lines.append("  (no steps)")
        return
    mid = (len(normalized) + 1) // 2
    left = normalized[:mid]
    right = normalized[mid:]
    if thermal:
        lines.append(f"{'St':>2} {'RPM':>4} {'Dur':>8}")
        for step, rpm, dur in normalized:
            lines.append(f"{step:02d} {_cell_str(rpm):>4} {_cell_str(dur):>8}")
        return
    header = f"{'Step':>4}  {'RPM':>5}  {'Duration':>8}   |   {'Step':>4}  {'RPM':>5}  {'Duration':>8}"
    lines.append(header)
    lines.append("-" * min(width, len(header) + 4))
    for i in range(mid):
        l = left[i] if i < len(left) else None
        r = right[i] if i < len(right) else None
        left_s = (
            f"{l[0]:02d}    {_cell_str(l[1]):>5}  {_cell_str(l[2]):>8}"
            if l
            else " " * 22
        )
        right_s = (
            f"{r[0]:02d}    {_cell_str(r[1]):>5}  {_cell_str(r[2]):>8}"
            if r
            else ""
        )
        if right_s:
            lines.append(f" {left_s}   |   {right_s}")
        else:
            lines.append(f" {left_s}")


def _append_step_probe_temps(lines: list, td: Dict[str, Any], report_data: Dict[str, Any], width: int, thermal: bool) -> None:
    """One averaged row per step for beakers 1–6. Missing readings stay a dash."""
    rows = []
    if isinstance(td, dict):
        rows = td.get("stepProbeTemps") or []
    if not rows and isinstance(report_data, dict):
        rows = report_data.get("stepProbeTemps") or []
    if not isinstance(rows, list) or not rows:
        return
    dash = "" if thermal else ("-" * width)

    def _cell(value: Any) -> str:
        if value is None or value == "":
            return "--"
        try:
            return "{:.1f}".format(float(value))
        except (TypeError, ValueError):
            return "--"

    if thermal:
        lines.extend(["", "STEP PROBE TEMPS"])
        for row in rows:
            if not isinstance(row, dict):
                continue
            beakers = row.get("beakers") if isinstance(row.get("beakers"), list) else []
            while len(beakers) < 6:
                beakers.append(None)
            step_no = int(row.get("step") or 0)
            lines.append("Step {}".format(step_no))
            lines.append("B1 {} B2 {}".format(_cell(beakers[0]), _cell(beakers[1])))
            lines.append("B3 {} B4 {}".format(_cell(beakers[2]), _cell(beakers[3])))
            lines.append("B5 {} B6 {}".format(_cell(beakers[4]), _cell(beakers[5])))
        return

    lines.extend(["", "STEP PROBE TEMPERATURES", dash if dash else ""])
    lines.append(
        f"{'Step':>4}  {'Beaker 1':>8}  {'Beaker 2':>8}  {'Beaker 3':>8}  {'Beaker 4':>8}  {'Beaker 5':>8}  {'Beaker 6':>8}"
    )
    if dash:
        lines.append(dash)
    for row in rows:
        if not isinstance(row, dict):
            continue
        beakers = row.get("beakers") if isinstance(row.get("beakers"), list) else []
        while len(beakers) < 6:
            beakers.append(None)
        lines.append(
            f"{int(row.get('step') or 0):02d}    "
            + "  ".join(f"{_cell(beakers[i]):>8}" for i in range(6))
        )
    if dash:
        lines.append(dash)


def _append_test_report_details(lines: list, td: Dict[str, Any], report_data: Dict[str, Any], width: int, thermal: bool) -> None:
    """Append comments, step details, continuous TEST RESULTS, and completion line."""
    dash = "" if thermal else ("-" * width)
    recipe = report_data.get("recipe") if isinstance(report_data.get("recipe"), dict) else {}
    if not recipe and isinstance(td, dict):
        recipe = td.get("recipe") if isinstance(td.get("recipe"), dict) else {}

    remarks = report_data.get("approvalRemarks")
    if remarks in (None, ""):
        remarks = report_data.get("remarks")
    if remarks is None and isinstance(td, dict):
        remarks = td.get("remarks")

    steps = []
    if isinstance(td, dict):
        steps = td.get("steps") or []
    if not steps and isinstance(recipe, dict):
        steps = recipe.get("steps") or []
    if not isinstance(steps, list):
        steps = []

    if thermal:
        lines.extend(["", "STEP DETAILS"])
    else:
        lines.extend(["", "STEP DETAILS", dash if dash else ""])
    _append_step_details_two_col(lines, steps, width, thermal)
    _append_step_probe_temps(lines, td, report_data, width, thermal)

    if thermal:
        lines.extend(["", "Comments: {}".format(remarks if remarks not in (None, "") else "____________________")])
    else:
        lines.extend(["", "Comments: {}".format(remarks if remarks not in (None, "") else "____________________"), ""])

    temp_log = []
    if isinstance(td, dict):
        # Prefer intervalLog (one row per print-interval tick). Continuous heartbeat samples
        # are no longer written into reports.
        has_pi_key = ("printIntervalSec" in td) or (
            isinstance(report_data, dict) and "printIntervalSec" in report_data
        )
        try:
            pi_sec = int(td.get("printIntervalSec") or report_data.get("printIntervalSec") or 0)
        except (TypeError, ValueError):
            pi_sec = 0
        interval_log = td.get("intervalLog") or report_data.get("intervalLog") or []
        if not isinstance(interval_log, list):
            interval_log = []
        legacy_temp = td.get("tempLog") or report_data.get("tempLog") or []
        if not isinstance(legacy_temp, list):
            legacy_temp = []
        if pi_sec <= 0 and not interval_log:
            # New runs stamp printIntervalSec=0 when disabled → omit TEST RESULTS.
            # Legacy reports (no key) still render their stored tempLog.
            if has_pi_key or not legacy_temp:
                _append_run_time_lines(lines, td)
                return
            temp_log = legacy_temp
        else:
            temp_log = interval_log if interval_log else legacy_temp
    if not isinstance(temp_log, list):
        temp_log = []

    if thermal:
        lines.extend(["", "TEST RESULTS", f"{'#':>3} {'Time':>8} {'RPM':>4} {'Set':>5} {'Bath':>5} {'Dev':>5}"])
    else:
        eq = _section_sep("=", width, False)
        lines.extend(["", eq, "TEST RESULTS", dash if dash else ""])
        lines.append(f"{'Sl.No.':>6}  {'Time':>8}  {'RPM':>5}  {'Set Temp.':>9}  {'Bath Temp.':>10}  {'Deviation':>9}")
        if dash:
            lines.append(dash)

    if temp_log:
        for i, row in enumerate(temp_log):
            if not isinstance(row, dict):
                continue
            t = _fmt_report_time_only(row.get("time") or row.get("rtc"))
            rpm = row.get("rpm")
            set_t = row.get("setTemp")
            bath = row.get("bathTemp")
            dev = row.get("deviation")
            if set_t is not None:
                try:
                    set_s = "{:.1f}".format(float(set_t))
                except (TypeError, ValueError):
                    set_s = _cell_str(set_t)
            else:
                set_s = "--"
            if bath is not None:
                try:
                    bath_s = "{:.1f}".format(float(bath))
                except (TypeError, ValueError):
                    bath_s = _cell_str(bath)
            else:
                bath_s = "--"
            if dev is not None:
                try:
                    dv = float(dev)
                    dev_s = "{:+.1f}".format(dv)
                except (TypeError, ValueError):
                    dev_s = _cell_str(dev)
            else:
                dev_s = "--"
            if thermal:
                lines.append(
                    f"{i + 1:03d} {t:>8} {_cell_str(rpm):>4} {set_s:>5} {bath_s:>5} {dev_s:>5}"
                )
            else:
                lines.append(
                    f"{i + 1:03d}     {t:>8}  {_cell_str(rpm):>5}  {set_s:>9}  {bath_s:>10}  {dev_s:>9}"
                )
    else:
        lines.append("  (no interval log recorded)")

    if not thermal and dash:
        lines.append(dash)

    _append_run_time_lines(lines, td)


def _format_report_text(report_data: Dict[str, Any], width: int = A4_TEXT_WIDTH) -> str:
    thermal = width < 70
    sep = _thermal_sep("=", width) if thermal else ("=" * width)
    sep_dash = _thermal_sep("-", width) if thermal else ("-" * width)
    td = report_data.get("testData") or report_data
    approval_result = _effective_approval_result(report_data if isinstance(report_data, dict) else {}, td if isinstance(td, dict) else {})
    if isinstance(td, dict) and approval_result:
        td = dict(td)
        td["approvalPassFail"] = approval_result
    if isinstance(report_data, dict) and approval_result and not report_data.get("approvalPassFail"):
        report_data = dict(report_data)
        report_data["approvalPassFail"] = approval_result
    fs = report_data.get("factorySettings") or {}
    rtype = str(report_data.get("type") or "test").strip().lower()
    title = (
        "DISSOLUTION VALIDATION REPORT"
        if rtype == "validation"
        else "DISSOLUTION CALIBRATION REPORT"
        if rtype == "calibration"
        else "DISSOLUTION TEST REPORT"
    )
    lines: list = []
    if thermal:
        lines.extend([sep, "RAISE LAB EQUIPMENT", ""])
    else:
        lines.extend([sep, "RAISE LAB EQUIPMENT".center(width), ""])
    lines.append(title if thermal else title.center(width))
    if thermal:
        lines.append("")
    else:
        lines.append(sep)
    if thermal:
        lines.extend(
            [
                f"Company: {fs.get('companyName', 'N/A')}",
                f"Model No: {fs.get('modelNo', 'N/A')}",
                f"Serial No: {fs.get('serialNo', 'N/A')}",
                f"Location: {fs.get('companyLocation', fs.get('location', 'N/A'))}",
                f"Instrument ID: {fs.get('instrumentId', 'N/A')}",
                f"Last Val: {fs.get('lastValidationDate', 'N/A')}",
                f"Next Val Due: {fs.get('nextValidationDate', 'N/A')}",
            ]
        )
    else:
        _append_two_column_pairs(
            lines,
            [
                ("Company", fs.get("companyName", "N/A")),
                ("Model No", fs.get("modelNo", "N/A")),
                ("Serial No", fs.get("serialNo", "N/A")),
                ("Location", fs.get("companyLocation", fs.get("location", "N/A"))),
                ("Instrument ID", fs.get("instrumentId", "N/A")),
                ("Last Val", fs.get("lastValidationDate", "N/A")),
                ("Next Val Due", fs.get("nextValidationDate", "N/A")),
            ],
            width,
        )
    if not thermal:
        lines.append("")
    if rtype == "validation":
        _append_validation_report_details(lines, td if isinstance(td, dict) else {}, report_data, width, thermal)
    elif rtype == "calibration":
        td_cal = td if isinstance(td, dict) else {}
        subtype = str(
            td_cal.get("calibrationSubtype")
            or report_data.get("calibrationSubtype")
            or "temperature"
        ).strip().lower()
        start_ts = (
            td_cal.get("calibrationStartTime")
            or td_cal.get("testStartTime")
            or report_data.get("calibrationStartTime")
            or report_data.get("createdAt")
        )
        end_ts = (
            td_cal.get("calibrationEndTime")
            or td_cal.get("testEndTime")
            or report_data.get("completedAt")
            or report_data.get("createdAt")
        )
        status_label = str(td_cal.get("status") or report_data.get("status") or "Completed")
        if thermal:
            lines.extend(["", "CALIBRATION RESULTS", f"Type: {subtype}", f"Status: {status_label}"])
            lines.append(f"Start: {_format_ts_readable(start_ts)}")
            lines.append(f"End: {_format_ts_readable(end_ts)}")
            channels = td_cal.get("temperatureChannels") or report_data.get("temperatureChannels") or []
            if isinstance(channels, list):
                for ch in channels:
                    if not isinstance(ch, dict):
                        continue
                    label = ch.get("label") or "--"
                    live = ch.get("live")
                    actual = ch.get("actual") if ch.get("actual") is not None else ch.get("reference")
                    lines.append(f"{label}: live={live} actual={actual}")
            lines.append("")
        else:
            lines.append("CALIBRATION RESULTS")
            _append_two_column_pairs(
                lines,
                [
                    ("Type", subtype),
                    ("Status", status_label),
                    ("Start Time", _format_ts_readable(start_ts)),
                    ("End Time", _format_ts_readable(end_ts)),
                ],
                width,
            )
            channels = td_cal.get("temperatureChannels") or report_data.get("temperatureChannels") or []
            if isinstance(channels, list) and channels:
                lines.append("")
                for ch in channels:
                    if not isinstance(ch, dict):
                        continue
                    label = ch.get("label") or "--"
                    live = ch.get("live")
                    actual = ch.get("actual") if ch.get("actual") is not None else ch.get("reference")
                    lines.append(f"{label}: Live {live} / Actual {actual}")
            lines.append("")
    else:
        recipe = report_data.get("recipe") or td.get("recipe") or td
        if not isinstance(recipe, dict):
            recipe = {}
        status_raw = str(td.get("status", "")).lower() if isinstance(td, dict) else ""
        status_label = "Aborted" if status_raw == "aborted" else "Completed"
        derived = report_data.get("reportDerived")
        if not isinstance(derived, dict) or not derived:
            derived = build_test_report_derived(
                td if isinstance(td, dict) else {}, recipe, report_data.get("id")
            )
        ts_start = td.get("testStartTime") or report_data.get("createdAt")
        start_date, start_time = _split_ts_date_and_time(ts_start)
        usp = td.get("usp") or recipe.get("usp") or derived.get("testType", "--")
        sample_drop = td.get("mode") or recipe.get("mode") or "--"
        set_temp = td.get("temperature") if td.get("temperature") is not None else recipe.get("temperature")
        try:
            set_temp_s = "{:.1f} C".format(float(set_temp)) if set_temp is not None else "--"
        except (TypeError, ValueError):
            set_temp_s = "{} C".format(set_temp) if set_temp is not None else "--"
        step_count = td.get("stepCount")
        if step_count is None:
            steps_list = td.get("steps") or recipe.get("steps") or []
            step_count = len(steps_list) if isinstance(steps_list, list) else "--"
        media_vol = td.get("mediaVolume") or recipe.get("mediaVolume") or "--"
        media_ph = td.get("mediaPh") if td.get("mediaPh") is not None else recipe.get("mediaPh")
        if thermal:
            lines.extend(
                [
                    "TEST DETAILS",
                    f"Test Date: {start_date}  Time: {start_time}",
                    f"Recipe: {recipe.get('productName') or td.get('productName') or '--'}",
                    f"Test Method: {usp}",
                    f"Set Temp: {set_temp_s}",
                    f"Sample Drop: {sample_drop}",
                    "",
                    "PRODUCT DETAILS",
                    f"Product: {recipe.get('productName', td.get('productName', 'N/A'))}",
                    f"Batch: {recipe.get('batchNumber', td.get('batchNumber', 'N/A'))}",
                    f"AR No: {(recipe.get('arNumber') or td.get('arNumber') or 'N/A') or 'N/A'}",
                    f"Steps: {step_count}",
                    f"Media Vol: {media_vol}",
                    f"Media PH: {media_ph if media_ph is not None else '--'}",
                ]
            )
        else:
            lines.extend(["", "TEST DETAILS", sep_dash])
            _append_two_column_pairs(
                lines,
                [
                    ("Test Date", start_date),
                    ("Time", start_time),
                    ("Recipe No.", recipe.get("productName") or recipe.get("name") or td.get("productName") or "--"),
                    ("Test Method", usp),
                    ("Set Temp", set_temp_s),
                    ("Sample Drop", sample_drop),
                ],
                width,
            )
            lines.extend(["", "PRODUCT DETAILS", sep_dash])
            _append_two_column_pairs(
                lines,
                [
                    ("Product Name", recipe.get("productName", td.get("productName", "N/A"))),
                    ("Batch Number", recipe.get("batchNumber", td.get("batchNumber", "N/A"))),
                    ("AR No", (recipe.get("arNumber") or td.get("arNumber") or "N/A") or "N/A"),
                    ("Total Steps No", step_count),
                    ("Media Volume", media_vol),
                    ("Media PH", media_ph if media_ph is not None else "--"),
                ],
                width,
            )
        _append_test_report_details(lines, td if isinstance(td, dict) else {}, report_data, width, thermal)
    if thermal:
        lines.extend(["", "APPROVAL"])
    if thermal:
        drum_results = _drum_approval_results(report_data if isinstance(report_data, dict) else {}, td if isinstance(td, dict) else {})
        lines.extend(
            [
                f"Operated by: {report_data.get('operatorName') or td.get('operatorName', '--')}",
                f"Employee ID: {td.get('employeeId', '--')}",
            ]
        )
        trail = report_data.get("operatorTrail") or td.get("operatorTrail") or []
        if isinstance(trail, list) and trail:
            lines.append("Operator trail:")
            for op in trail:
                if not isinstance(op, dict):
                    continue
                lines.append(
                    "  - {} {} ({}) @ {}".format(
                        op.get("action") or "?",
                        op.get("name") or op.get("username") or "?",
                        op.get("role") or "--",
                        _format_ts_readable(op.get("at")),
                    )
                )
        for label, value in drum_results:
            lines.append(f"{label}: {value}")
        lines.extend(
            [
                f"Approved By: {report_data.get('approvedBy', '--')}",
                f"Approved At: {_format_ts_readable(report_data.get('approvedAt'))}",
            ]
        )
    else:
        drum_pairs = _drum_approval_results(report_data if isinstance(report_data, dict) else {}, td if isinstance(td, dict) else {})
        lines.extend(["", "APPROVAL", sep_dash])
        _append_two_column_pairs(
            lines,
            [
                ("Operated by", report_data.get("operatorName") or td.get("operatorName", "--")),
                ("Employee ID", td.get("employeeId", "--")),
            ] + drum_pairs + [
                ("Approved By", report_data.get("approvedBy", "--")),
                ("Approved At", _format_ts_readable(report_data.get("approvedAt"))),
            ],
            width,
        )
        trail = report_data.get("operatorTrail") or td.get("operatorTrail") or []
        if isinstance(trail, list) and trail:
            lines.append("Performed by:")
            for op in trail:
                if not isinstance(op, dict):
                    continue
                lines.append(
                    "  - {} {} ({}) @ {}".format(
                        op.get("action") or "?",
                        op.get("name") or op.get("username") or "?",
                        op.get("role") or "--",
                        _format_ts_readable(op.get("at")),
                    )
                )
    if thermal:
        lines.extend([sep, ""])
        flat: list = []
        for line in lines:
            flat.extend(_fit_thermal_line(line, width))
        lines = _compact_thermal_lines(flat, width)
        return "\n".join(lines)
    return "\n".join(_wrap_lines(lines, width))


def format_for_a4_printer(
    report_data: Dict[str, Any], *, include_printed_timestamp: bool = True
) -> str:
    text = _format_report_text(report_data, width=A4_TEXT_WIDTH).rstrip("\n")
    if not include_printed_timestamp:
        return text
    footer = "\n".join(_thermal_printed_timestamp_lines())
    return text + "\n\n" + footer


def _thermal_printed_timestamp_lines() -> list:
    """Printed date/time from device RTC at format time."""
    try:
        import rtc_service

        payload = rtc_service.get_device_wall_datetime_payload()
        pdate = payload.get("date") or "--"
        ptime = payload.get("time") or "--"
    except Exception:
        now = datetime.now()
        pdate = now.strftime("%d-%m-%Y")
        ptime = now.strftime("%H:%M:%S")
    return ["", f"Printed Date: {pdate}", f"Printed Time: {ptime}"]


def _thermal_trailing_feed() -> str:
    return "\n" * THERMAL_POST_PRINT_FEED_LINES


def format_for_thermal_printer(report_data: Dict[str, Any]) -> str:
    text = _format_report_text(report_data, width=THERMAL_WIDTH).rstrip("\n")
    footer = "\n".join(_thermal_printed_timestamp_lines())
    return text + "\n\n" + footer + _thermal_trailing_feed()


def save_report_text_files(report_data: Dict[str, Any], report_id: int, reports_dir: pathlib.Path) -> None:
    """Persist A4 text sidecar only (Dissolution has no thermal printer)."""
    if not report_data or report_id is None:
        return
    try:
        reports_dir = pathlib.Path(reports_dir)
        reports_dir.mkdir(parents=True, exist_ok=True)
        text_80 = format_for_a4_printer(report_data).rstrip() + "\r\n\x0c"
        (reports_dir / f"report_{report_id}_a4.txt").write_text(text_80, encoding="utf-8")
    except Exception as e:
        _log.warning("save_report_text_files failed: %s", e)


def print_report_from_file(txt_path: pathlib.Path, port: str, baud: int, printer_type: str = "a4") -> Dict[str, Any]:
    txt_path = pathlib.Path(txt_path)
    if not txt_path.exists() or not txt_path.is_file():
        return {"success": False, "error": f"Report file not found: {txt_path}", "port": port}
    if not serial:
        return {"success": False, "error": "pyserial not installed", "port": port}
    if printer_type == "thermal":
        try:
            port = _probe_port(port, THERMAL_CANDIDATES)
        except FileNotFoundError as e:
            return {"success": False, "error": f"Printer port not found: {e.filename or port}", "port": port}
    elif not _port_exists(port):
        return {"success": False, "error": f"Printer port not found: {port}", "port": port}
    try:
        data = txt_path.read_bytes()
        if printer_type == "a4":
            ser = _open_a4_serial(port, baud)
            try:
                ser.reset_output_buffer()
                ser.flush()
                _send_printer_init(ser)
                _send_bytes_chunked(ser, data, baud, chunk_size=512)
                time.sleep(0.5)
                return {"success": True, "port": port}
            finally:
                ser.close()
        ser = serial.Serial(port=port, baudrate=baud, timeout=2.0)
        try:
            _send_printer_init(ser)
            time.sleep(0.2)
            _send_text_to_thermal(ser, data.decode("utf-8", errors="replace"), baud)
            time.sleep(0.5)
            return {"success": True, "port": port}
        finally:
            ser.close()
    except Exception as e:
        return {"success": False, "error": str(e), "port": port}


def print_a4_report(report_data: Dict[str, Any], printer_port: Optional[str] = None) -> Dict[str, Any]:
    port = printer_port or _a4_port
    baud = _a4_baud
    if not serial:
        return {"success": False, "error": "pyserial not installed", "port": port}
    if not _port_exists(port):
        return {"success": False, "error": f"A4 printer port not found: {port}", "port": port}
    try:
        text = format_for_a4_printer(report_data).rstrip() + "\r\n\x0c"
        ser = _open_a4_serial(port, baud)
        try:
            ser.reset_output_buffer()
            ser.flush()
            _send_printer_init(ser)
            _send_text_to_a4(ser, text, baud)
            time.sleep(0.5)
            return {"success": True, "port": port}
        finally:
            ser.close()
    except Exception as e:
        return {"success": False, "error": str(e), "port": port}


def _format_interval_slip(snapshot: Dict[str, Any], width: int = A4_TEXT_WIDTH) -> str:
    """Compact one-page status slip for periodic interval prints during a run."""
    sep = "=" * width
    dash = "-" * width
    step = snapshot.get("step")
    remaining = snapshot.get("remainingSec")
    bath = snapshot.get("bathTemp")
    rpm = snapshot.get("rpm")
    status = snapshot.get("status") or "RUNNING"
    rtc = snapshot.get("rtc") or snapshot.get("time") or ""
    product = snapshot.get("productName") or ""
    rem_txt = ""
    if remaining is not None:
        try:
            sec = max(0, int(remaining))
            m, s = divmod(sec, 60)
            h, m = divmod(m, 60)
            rem_txt = "{:02d}:{:02d}:{:02d}".format(h, m, s)
        except (TypeError, ValueError):
            rem_txt = str(remaining)
    lines = [
        sep,
        "DISSOLUTION INTERVAL STATUS".center(width),
        dash,
        "Time: {}".format(rtc),
        "Status: {}".format(status),
    ]
    if product:
        lines.append("Product: {}".format(product))
    lines.extend(
        [
            "Step: {}".format(step if step is not None else "—"),
            "Remaining: {}".format(rem_txt or "—"),
            "Bath Temp: {} °C".format(bath if bath is not None else "—"),
            "RPM: {}".format(rpm if rpm is not None else "—"),
            sep,
        ]
    )
    return "\n".join(_wrap_lines(lines, width))


def print_interval_a4(snapshot: Dict[str, Any], printer_port: Optional[str] = None) -> Dict[str, Any]:
    """Print a compact A4 interval status slip. Does not raise; returns success/error."""
    port = printer_port or _a4_port
    baud = _a4_baud
    if not serial:
        return {"success": False, "error": "pyserial not installed", "port": port}
    if not _port_exists(port):
        return {"success": False, "error": f"A4 printer port not found: {port}", "port": port}
    try:
        text = _format_interval_slip(snapshot or {}).rstrip() + "\r\n\x0c"
        ser = _open_a4_serial(port, baud)
        try:
            ser.reset_output_buffer()
            ser.flush()
            _send_printer_init(ser)
            _send_text_to_a4(ser, text, baud)
            time.sleep(0.3)
            return {"success": True, "port": port}
        finally:
            ser.close()
    except Exception as e:
        return {"success": False, "error": str(e), "port": port}


def print_thermal_report(report_data: Dict[str, Any], printer_port: Optional[str] = None) -> Dict[str, Any]:
    """Thermal printing is not supported on Dissolution Tester (UART AMA3 is temp ESP)."""
    return {
        "success": False,
        "error": "Thermal printer is not available on Dissolution Tester",
        "port": printer_port or _thermal_port,
    }


def _format_recipe_text(recipe_data: Dict[str, Any], width: int = A4_TEXT_WIDTH) -> str:
    thermal = width < 70
    sep = _thermal_sep("=", width) if thermal else ("=" * width)
    sep_dash = _thermal_sep("-", width) if thermal else ("-" * width)
    fs = recipe_data.get("factorySettings") or {}
    lines = [
        sep,
        "DISSOLUTION RECIPE" if thermal else "DISSOLUTION RECIPE".center(width),
        sep_dash if thermal else sep,
        f"Company: {fs.get('companyName', 'N/A')}",
        f"Model No: {fs.get('modelNo', 'N/A')}",
        f"Serial No: {fs.get('serialNo', 'N/A')}",
        f"Location: {fs.get('companyLocation', fs.get('location', 'N/A'))}",
        f"Instrument ID: {fs.get('instrumentId', 'N/A')}",
        f"Last Val: {fs.get('lastValidationDate', 'N/A')}",
        f"Next Val Due: {fs.get('nextValidationDate', 'N/A')}",
        sep_dash if thermal else "",
        f"Product: {recipe_data.get('productName', recipe_data.get('name', 'N/A'))}",
        f"Batch: {recipe_data.get('batchNumber', 'N/A')}",
        f"AR No: {(recipe_data.get('arNumber') or 'N/A') or 'N/A'}",
        f"Unit: {recipe_data.get('unit', 'N/A')}",
        sep,
    ]
    if thermal:
        flat: list = []
        for line in lines:
            flat.extend(_fit_thermal_line(line, width))
        return "\n".join(_apply_thermal_line_spacing(flat, width))
    return "\n".join(_wrap_lines(lines, width))


def print_recipe_a4(recipe_data: Dict[str, Any], printer_port: Optional[str] = None) -> Dict[str, Any]:
    port = printer_port or _a4_port
    baud = _a4_baud
    if not serial:
        return {"success": False, "error": "pyserial not installed", "port": port}
    if not _port_exists(port):
        return {"success": False, "error": f"A4 printer port not found: {port}", "port": port}
    try:
        text = _format_recipe_text(recipe_data, width=A4_TEXT_WIDTH).rstrip() + "\r\n\x0c"
        ser = _open_a4_serial(port, baud)
        try:
            ser.reset_output_buffer()
            ser.flush()
            _send_printer_init(ser)
            _send_text_to_a4(ser, text, baud)
            time.sleep(0.5)
            return {"success": True, "port": port}
        finally:
            ser.close()
    except Exception as e:
        return {"success": False, "error": str(e), "port": port}


def print_recipe_thermal(recipe_data: Dict[str, Any], printer_port: Optional[str] = None) -> Dict[str, Any]:
    """Thermal printing is not supported on Dissolution Tester."""
    return {
        "success": False,
        "error": "Thermal printer is not available on Dissolution Tester",
        "port": printer_port or _thermal_port,
    }
