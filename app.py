 #!/usr/bin/env python3
"""
app.py - Flask application for Dissolution Tester
Serves static files and REST API for data, auth, audit, reports, and print.
"""

import json
import os
import pathlib
import re
import secrets
import atexit
import signal
import subprocess
import sys
import time
import threading
from datetime import datetime
from flask import Flask, jsonify, request, send_from_directory, Response, stream_with_context

try:
    from flask_cors import CORS
except ImportError:
    CORS = None

import data_service
import rbac_service
import audit_service
import calculation_service
import report_service
import print_service
import hardware_service
import biometric_service
import rtc_service
import usb_export
import pdf_generator
import network_service

# ======================= CONFIG ==========================

APP_ROOT = pathlib.Path(os.environ.get("APP_ROOT", os.path.dirname(os.path.abspath(__file__))))
INTERNAL_USB_PATH = pathlib.Path(os.environ.get("INTERNAL_USB_PATH", "/media/usb_internal"))


def _default_storage_dir() -> pathlib.Path:
    """Prefer internal USB (sda1 at /media/usb_internal) when mounted; else APP_ROOT/storage."""
    if os.environ.get("STORAGE_DIR"):
        return pathlib.Path(os.environ["STORAGE_DIR"])
    if INTERNAL_USB_PATH.is_dir():
        return INTERNAL_USB_PATH / "storage"
    return APP_ROOT / "storage"


def _default_reports_dir() -> pathlib.Path:
    """Prefer internal USB when mounted; else APP_ROOT/reports."""
    if os.environ.get("REPORTS_DIR"):
        return pathlib.Path(os.environ["REPORTS_DIR"])
    if INTERNAL_USB_PATH.is_dir():
        return INTERNAL_USB_PATH / "reports"
    return APP_ROOT / "reports"


def _default_audit_db_dir() -> pathlib.Path:
    """Audit SQLite DB: sibling of storage/ on internal USB, else APP_ROOT/db."""
    if os.environ.get("AUDIT_DB_DIR"):
        return pathlib.Path(os.environ["AUDIT_DB_DIR"])
    if INTERNAL_USB_PATH.is_dir():
        return INTERNAL_USB_PATH / "db"
    return APP_ROOT / "db"


STORAGE_DIR = _default_storage_dir()
REPORTS_DIR = _default_reports_dir()
AUDIT_DB_DIR = _default_audit_db_dir()
EXPORT_USB_PATH = os.environ.get("EXPORT_USB_PATH", str(APP_ROOT / "export"))
ESP_PORT = os.environ.get("ESP_PORT", os.environ.get("ESP_CMD_PORT", "/dev/serial0"))
ESP_BAUD = int(os.environ.get("ESP_BAUD", os.environ.get("ESP_CMD_BAUD", "9600")))
ESP_CMD_PORT = os.environ.get("ESP_CMD_PORT", ESP_PORT)
ESP_CMD_BAUD = int(os.environ.get("ESP_CMD_BAUD", str(ESP_BAUD)))
ESP_TEMP_PORT = os.environ.get("ESP_TEMP_PORT", "/dev/ttyAMA3")
ESP_TEMP_BAUD = int(os.environ.get("ESP_TEMP_BAUD", "9600"))
BIOMETRIC_PORT = os.environ.get("BIOMETRIC_PORT", "/dev/ttyAMA5")
BIOMETRIC_BAUD = int(os.environ.get("BIOMETRIC_BAUD", "57600"))
BIOMETRIC_ENROLL_TIMEOUT_SEC = float(os.environ.get("BIOMETRIC_ENROLL_TIMEOUT_SEC", "120"))
BIOMETRIC_LOGIN_TIMEOUT_SEC = float(os.environ.get("BIOMETRIC_LOGIN_TIMEOUT_SEC", "30"))
FLASK_HOST = os.environ.get("FLASK_HOST", "127.0.0.1")
FLASK_PORT = int(os.environ.get("FLASK_PORT", "5000"))
EXPORT_SUBFOLDER = "Dissolution-Tester-Reports-Exported"
DATETIME_STORAGE = STORAGE_DIR / "datetime.json"
APPROVAL_VERIFY_TTL_SECONDS = int(os.environ.get("APPROVAL_VERIFY_TTL_SECONDS", "180"))

# ==========================================================

app = Flask(__name__)
if CORS:
    CORS(app)

try:
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_DB_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass

config = {
    "APP_ROOT": APP_ROOT,
    "STORAGE_DIR": STORAGE_DIR,
    "REPORTS_DIR": REPORTS_DIR,
    "AUDIT_DB_DIR": AUDIT_DB_DIR,
    "A4_PORT": os.environ.get("A4_PORT", "/dev/ttyAMA4"),
    "A4_BAUD": int(os.environ.get("A4_BAUD", "9600")),
    "ESP_PORT": ESP_PORT,
    "ESP_BAUD": ESP_BAUD,
    "ESP_CMD_PORT": ESP_CMD_PORT,
    "ESP_CMD_BAUD": ESP_CMD_BAUD,
    "ESP_TEMP_PORT": ESP_TEMP_PORT,
    "ESP_TEMP_BAUD": ESP_TEMP_BAUD,
    # UART-1 = command ESP; UART-2 = temperature ESP (separate logs)
    "UART1_LOG_PATH": os.environ.get(
        "UART1_LOG_PATH",
        os.environ.get("UART_CMD_LOG_PATH", str(APP_ROOT / "uart1_communications.log")),
    ),
    "UART2_LOG_PATH": os.environ.get(
        "UART2_LOG_PATH",
        os.environ.get("UART_TEMP_LOG_PATH", str(APP_ROOT / "uart2_communications.log")),
    ),
    # Legacy alias → UART-1 (command). Prefer UART1_LOG_PATH / UART2_LOG_PATH.
    "UART_LOG_PATH": os.environ.get(
        "UART_LOG_PATH",
        os.environ.get(
            "UART1_LOG_PATH",
            os.environ.get("UART_CMD_LOG_PATH", str(APP_ROOT / "uart1_communications.log")),
        ),
    ),
    "BIOMETRIC_PORT": BIOMETRIC_PORT,
    "BIOMETRIC_BAUD": BIOMETRIC_BAUD,
    "BIOMETRIC_ENROLL_TIMEOUT_SEC": BIOMETRIC_ENROLL_TIMEOUT_SEC,
    "BIOMETRIC_LOGIN_TIMEOUT_SEC": BIOMETRIC_LOGIN_TIMEOUT_SEC,
    "SIMULATE_HARDWARE": str(os.environ.get("SIMULATE_HARDWARE", "0")).strip().lower() in ("1", "true", "yes", "on"),
}

data_service.init(config)
audit_service.init(config)
calculation_service.init()
report_service.init(config)
print_service.init(config)
hardware_service.init(app, config)

import disso_cmd_hardware
import disso_temp_hardware
import disso_test_service

disso_cmd_hardware.init(app, config)
disso_temp_hardware.init(app, config)
disso_test_service.init(app.logger, config)

_enroll_sessions = {}
_enroll_sessions_lock = threading.Lock()
_audit_timestamp_lock = threading.Lock()
_last_audit_timestamp_ms = 0

biometric_service.init(app, config)
rtc_service.init(app.logger)
rtc_service.schedule_rtc_startup_sync()

import logging as _logging

_cfg_log = _logging.getLogger(__name__)
_cfg_log.info(
    "[CONFIG] INTERNAL_USB_PATH=%s STORAGE_DIR=%s REPORTS_DIR=%s AUDIT_DB_DIR=%s",
    INTERNAL_USB_PATH,
    STORAGE_DIR,
    REPORTS_DIR,
    AUDIT_DB_DIR,
)


def _audit(user, role, action, details=""):
    """Helper to log audit event (user/role from current user if not passed)."""
    u = user
    r = role
    if u is None or r is None:
        cur = data_service.get_current_user()
        if cur:
            u = u if u is not None else cur.get("username") or cur.get("name") or "--"
            r = r if r is not None else cur.get("role") or "--"
    audit_time = _audit_time_fields()
    audit_service.log_structured_event(
        user=u,
        role=r,
        action=action,
        details=details,
        event_type="legacy",
        outcome="success" if action else "",
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
    )


def _audit_time_fields():
    global _last_audit_timestamp_ms
    payload = rtc_service.get_device_wall_datetime_payload()
    dt_raw = (payload.get("datetime") or "").strip()
    dt_obj = None
    if dt_raw:
        try:
            dt_obj = datetime.fromisoformat(dt_raw.replace("Z", "+00:00"))
        except Exception:
            dt_obj = None
    if dt_obj is None:
        dt_obj = datetime.now()
    ts = int(dt_obj.timestamp() * 1000)
    with _audit_timestamp_lock:
        if ts <= _last_audit_timestamp_ms:
            ts = _last_audit_timestamp_ms + 1
        _last_audit_timestamp_ms = ts
    return {
        "timestamp_ms": ts,
        "date_time": dt_obj.strftime("%d/%m/%Y %H:%M:%S"),
    }


def _audit_request_source():
    return "{} {}".format(request.method, request.path)


def _audit_actor():
    cur = data_service.get_current_user() or {}
    cur_user = (cur.get("username") or "").strip() or (cur.get("name") or "").strip()
    cur_role = (cur.get("role") or "").strip()
    cur_name = (cur.get("name") or "").strip() or cur_user
    return {
        "user": cur_user or (request.headers.get("X-User-Username") or "").strip() or "--",
        "role": cur_role or (request.headers.get("X-User-Role") or "").strip() or "--",
        "name": cur_name or (request.headers.get("X-User-Name") or "").strip() or "--",
    }


def _sanitize_audit_payload(value):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in ("password",):
                out[k] = "***"
            else:
                out[k] = _sanitize_audit_payload(v)
        return out
    if isinstance(value, list):
        return [_sanitize_audit_payload(v) for v in value]
    return value


def _changed_fields(before_obj, after_obj):
    before_obj = before_obj or {}
    after_obj = after_obj or {}
    keys = sorted(set(before_obj.keys()) | set(after_obj.keys()))
    changed = []
    for key in keys:
        if before_obj.get(key) != after_obj.get(key):
            changed.append(key)
    return changed




def _member_login_actor(member, username=""):
    """Audit actor for unauthenticated login attempts (user, role, member id)."""
    if member and isinstance(member, dict):
        uname = str(member.get("username") or username or "--").strip() or "--"
        role = str(member.get("role") or "--").strip() or "--"
        name = str(member.get("name") or uname).strip() or uname
        member_id = member.get("id")
    else:
        uname = str(username or "--").strip() or "--"
        role = "--"
        name = uname
        member_id = None
    return {
        "user": uname,
        "role": role,
        "name": name,
        "memberId": member_id,
    }


def _login_attempt_identity_detail(member, username="", event=""):
    """Human-readable identity string for login audit details."""
    ident = _member_login_actor(member, username)
    parts = []
    if ident.get("memberId") is not None:
        parts.append("userID={}".format(ident["memberId"]))
    parts.append("username={}".format(ident["user"]))
    parts.append("role={}".format(ident["role"]))
    identity = " | ".join(parts)
    event = str(event or "").strip()
    if event:
        return "{} | {}".format(event, identity)
    return identity

def _audit_event(
    *,
    action,
    outcome,
    entity_type="",
    entity_id=None,
    entity_name="",
    details="",
    reason="",
    target_user="",
    before=None,
    after=None,
    signature=None,
    event_type="compliance",
    extra=None,
    actor_override=None,
):
    actor = dict(actor_override or _audit_actor())
    actor_user = str(actor.get("user") or actor.get("username") or actor.get("name") or "--").strip() or "--"
    actor_role = str(actor.get("role") or "--").strip() or "--"
    actor["user"] = actor_user
    actor["role"] = actor_role
    actor["name"] = str(actor.get("name") or actor_user).strip() or actor_user
    audit_time = _audit_time_fields()
    signature = signature or {}
    before_clean = _sanitize_audit_payload(before)
    after_clean = _sanitize_audit_payload(after)
    audit_service.log_structured_event(
        user=actor.get("user"),
        role=actor.get("role"),
        action=action,
        details=details,
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_name=entity_name,
        outcome=outcome,
        reason=reason,
        session_user=actor.get("user"),
        session_role=actor.get("role"),
        target_user=target_user,
        signature_mode=signature.get("mode") or "",
        signature_user=signature.get("username") or "",
        signature_role=signature.get("role") or "",
        changed_fields=_changed_fields(before_clean if isinstance(before_clean, dict) else {}, after_clean if isinstance(after_clean, dict) else {}),
        before=before_clean,
        after=after_clean,
        request_source=_audit_request_source(),
        extra=extra,
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
    )




POWER_INTERRUPTION_REMARKS = "power interruption"


def _apply_power_loss_abort_to_report(report: dict) -> dict:
    """Mark a report aborted after power loss with mandatory power-interruption remarks."""
    report = dict(report or {})
    td = report.get("testData")
    if not isinstance(td, dict):
        td = {}
    else:
        td = dict(td)
    td["status"] = "aborted"
    td["remarks"] = POWER_INTERRUPTION_REMARKS
    report["testData"] = td
    report["remarks"] = POWER_INTERRUPTION_REMARKS
    report["status"] = "aborted"
    # Keep approval pending so aborted runs still require reviewer/Admin sign-off.
    report["reportApprovalStatus"] = "pending"
    for k in ("approvalPassFail", "approvalRemarks", "approvedBy", "approvedAt", "approvedByUsername"):
        report.pop(k, None)
    if not report.get("completedAt"):
        report["completedAt"] = _utc_now_iso()
    return report


def _audit_power_loss_aborted_report(report: dict) -> None:
    """Hardness-parity: Power interruption + Report aborted (power loss)."""
    rid = report.get("id")
    if rid is None:
        return
    ctx = _format_report_audit_details(int(rid), report)
    td = report.get("testData") if isinstance(report.get("testData"), dict) else {}
    duration = td.get("durationSeconds")
    if duration is None:
        duration = report.get("durationSeconds")
    try:
        duration_i = int(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration_i = None
    if duration_i is not None:
        h, rem = divmod(max(0, duration_i), 3600)
        m, s = divmod(rem, 60)
        dur_txt = "{:02d}:{:02d}:{:02d}".format(h, m, s)
    else:
        dur_txt = "--"
    start_txt = td.get("testStartTime") or report.get("testStartTime") or "--"
    end_txt = td.get("testEndTime") or report.get("testEndTime") or "--"
    pl_detail = (
        "Power interruption report saved | {} | duration: {} | "
        "start: {} | end: {} | unclean shutdown | status: aborted | remarks: {} | "
        "approved by System (power interruption)"
    ).format(ctx, dur_txt, start_txt, end_txt, POWER_INTERRUPTION_REMARKS)
    _audit("--", "--", "Power interruption", pl_detail)
    _audit("--", "--", "Report aborted (power loss)", pl_detail)


def _audit_power_interruption_logout(user_info: dict, request_source: str = "system/startup") -> None:
    """Hardness-parity: user logged out due to power interruption."""
    user_info = user_info if isinstance(user_info, dict) else {}
    un = (user_info.get("username") or user_info.get("name") or "").strip()
    role = (user_info.get("role") or "").strip()
    audit_time = _audit_time_fields()
    if audit_service.is_hidden_factory_actor(un, role):
        return
    if un:
        details = "User logged out due to {}: {}".format(POWER_INTERRUPTION_REMARKS, un)
        actor_user, actor_role = un, (role or "--")
        if audit_service.is_hidden_factory_actor(actor_user, actor_role):
            actor_user, actor_role = "--", "--"
    else:
        details = "User logged out due to {}".format(POWER_INTERRUPTION_REMARKS)
        actor_user, actor_role = "--", "--"
    audit_service.log_structured_event(
        user=actor_user,
        role=actor_role,
        action="Power interruption logout",
        outcome="success",
        entity_type="session",
        entity_name="logout",
        details=details,
        event_type="compliance",
        reason=POWER_INTERRUPTION_REMARKS,
        target_user=un or None,
        extra={"lastKnownRole": role} if role else None,
        request_source=request_source,
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
    )


def _abort_pending_reports_after_power_loss(session_username):
    """Mark in-progress pending reports as aborted after unclean shutdown (power loss)."""
    un = _norm_username(session_username)
    if not un:
        return 0
    aborted = 0
    for report in data_service.list_reports("all") or []:
        rtype = (report.get("type") or "").strip().lower()
        if rtype not in ("test", "validation"):
            continue
        if (report.get("reportApprovalStatus") or "").strip().lower() != "pending":
            continue
        if _report_operated_by_username(report) != un:
            continue
        report = _apply_power_loss_abort_to_report(report)
        data_service.save_report(report)
        _audit_power_loss_aborted_report(report)
        aborted += 1
    return aborted


def _create_aborted_report_from_power_loss_checkpoint(session_username):
    """If a test was in progress (checkpoint) but no pending report existed, save an aborted report."""
    un = _norm_username(session_username)
    if not un:
        data_service.clear_test_run_data()
        return 0
    cp = data_service.get_test_run_data()
    if not isinstance(cp, dict) or not cp:
        return 0
    rtype = (cp.get("type") or "").strip().lower()
    if rtype != "test":
        data_service.clear_test_run_data()
        return 0
    td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}
    op = _norm_username(
        cp.get("operatedByUsername")
        or td.get("operatedByUsername")
        or td.get("employeeId")
        or cp.get("username")
        or ""
    )
    if op and op != un:
        return 0
    report_data = dict(cp)
    recipe = report_data.get("recipe") or (td.get("recipe") if isinstance(td, dict) else None)
    enriched = report_service.generate_report(
        report_data,
        recipe=recipe,
        factory_settings=report_data.get("factorySettings"),
    )
    enriched = _stamp_report_operator(enriched)
    enriched = _apply_power_loss_abort_to_report(enriched)
    report_id = data_service.save_report(enriched)
    enriched["id"] = report_id
    data_service.save_report(enriched)
    _audit_power_loss_aborted_report(enriched)
    data_service.clear_test_run_data()
    return 1



def _is_active_test_checkpoint(cp) -> bool:
    """True when test_run.json holds an in-progress Dissolution run worth recovering."""
    if not isinstance(cp, dict) or not cp:
        return False
    if cp.get("type") != "test":
        return False
    status = str(cp.get("runStatus") or "").upper()
    if cp.get("active") or status in (
        "RUNNING", "PAUSED", "POWER_RESUME_PENDING", "READY", "PREHEAT", "FINALIZING",
    ):
        return True
    return False


def _should_mark_clean_shutdown() -> bool:
    """False while a test checkpoint is active — power loss often delivers SIGTERM first."""
    try:
        return not _is_active_test_checkpoint(data_service.get_test_run_data())
    except Exception:
        return True

def _startup_session_power_audit():
    """Power-cut / unclean restart: recover Dissolution from test_run.json; audit + abort by window."""
    try:
        had_clean_shutdown = data_service.consume_app_clean_stop_flag()
        pending = data_service.read_session_power_audit_pending()
        checkpoint = data_service.get_test_run_data()
        if not isinstance(checkpoint, dict):
            checkpoint = None
        active_checkpoint = _is_active_test_checkpoint(checkpoint)

        # Clean stop without an active test: skip recovery. Never clear a live checkpoint —
        # SIGTERM from systemd before hard power-off can leave a stale clean-stop flag.
        if had_clean_shutdown and not active_checkpoint:
            if pending and pending.get("powerAuditLogged"):
                pending = dict(pending)
                pending.pop("powerAuditLogged", None)
                data_service.write_session_power_audit_pending(pending)
            cur = data_service.get_current_user()
            if cur and not pending:
                data_service.write_session_power_audit_pending(cur)
            elif not cur:
                data_service.delete_session_power_audit_pending()
            audit_service.prune_power_interruption_overflow(keep=10)
            data_service.clear_current_user()
            return

        unclean_session = bool(pending)
        # Power cut with active test: recover even if session-pending file is missing.
        needs_recovery = active_checkpoint or unclean_session

        if unclean_session and not pending.get("powerAuditLogged"):
            un = (pending.get("username") or "").strip()
            role = (pending.get("role") or "").strip()
            try:
                _audit_power_interruption_logout({"username": un, "role": role, "name": un})
            except Exception:
                app.logger.exception("Power interruption logout audit failed")
            pending = dict(pending)
            pending["powerAuditLogged"] = True
            data_service.write_session_power_audit_pending(pending)

        if needs_recovery:
            try:
                recovery = disso_test_service.try_startup_power_recovery()
                if recovery.get("needs_finalize") and recovery.get("checkpoint"):
                    try:
                        _finalize_interrupted_run_checkpoint(recovery["checkpoint"])
                    except Exception:
                        app.logger.exception("FINALIZING checkpoint recovery failed")
                elif recovery.get("completed") and recovery.get("checkpoint"):
                    try:
                        _save_completion_report_from_power_checkpoint(
                            recovery["checkpoint"],
                            finished_during_outage=True,
                        )
                    except Exception:
                        app.logger.exception("Finished-during-outage report save failed")
                elif recovery.get("aborted") and recovery.get("checkpoint"):
                    cp = recovery["checkpoint"]
                    un = (pending or {}).get("username") or ""
                    try:
                        _abort_pending_reports_after_power_loss(un)
                    except Exception:
                        pass
                    report_data = dict(cp)
                    report_data["abortReason"] = "power_failure_timeout"
                    recipe = report_data.get("recipe")
                    enriched = report_service.generate_report(
                        report_data,
                        recipe=recipe,
                        factory_settings=report_data.get("factorySettings"),
                    )
                    enriched = _stamp_report_operator(enriched)
                    if report_data.get("operators"):
                        enriched["operatorTrail"] = report_data.get("operators")
                        enriched.setdefault("testData", {})["operatorTrail"] = report_data.get("operators")
                    started = report_data.get("startedBy") or {}
                    if started.get("name") or started.get("username"):
                        enriched["operatorName"] = started.get("name") or started.get("username")
                        enriched["operatedByUsername"] = started.get("username")
                    enriched = _apply_power_loss_abort_to_report(enriched)
                    rid = data_service.save_report(enriched)
                    enriched["id"] = rid
                    data_service.save_report(enriched)
                    try:
                        print_service.save_report_text_files(enriched, int(rid), REPORTS_DIR)
                    except Exception:
                        pass
                    _audit_power_loss_aborted_report(enriched)
                    data_service.clear_test_run_data()
                elif not recovery.get("recovered") and not recovery.get("pending") and unclean_session:
                    un = (pending or {}).get("username") or ""
                    _abort_pending_reports_after_power_loss(un)
            except Exception:
                app.logger.exception("Dissolution power recovery failed")
                try:
                    un = (pending or {}).get("username") or ""
                    _abort_pending_reports_after_power_loss(un)
                    _create_aborted_report_from_power_loss_checkpoint(un)
                except Exception:
                    app.logger.exception("Abort pending reports after power loss failed")

        cur = data_service.get_current_user()
        if cur:
            if not pending:
                data_service.write_session_power_audit_pending(cur)
        else:
            data_service.delete_session_power_audit_pending()
        audit_service.prune_power_interruption_overflow(keep=10)
        # Kiosk always requires a fresh login after power-on or service restart.
        data_service.clear_current_user()
    except Exception:
        app.logger.exception("Startup session power audit failed")



def _register_clean_shutdown_atexit():
    """Mark clean shutdown on normal process exit (reduces false power-interruption audits)."""

    def _on_exit():
        try:
            if _should_mark_clean_shutdown():
                data_service.touch_app_clean_stop_flag()
        except Exception:
            pass

    try:
        atexit.register(_on_exit)
    except Exception:
        pass

def _register_clean_shutdown_signals():
    """Mark clean shutdown on SIGTERM/SIGINT so the next start does not log a false power interruption."""

    def _handler(signum, frame):
        try:
            if _should_mark_clean_shutdown():
                data_service.touch_app_clean_stop_flag()
        except Exception:
            pass

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError, AttributeError):
            pass


def _require_user_admin_verification():
    return _consume_approval_verify_token("user_admin")


def _approval_verifier_member(verifier: dict) -> dict:
    """Resolve verifier to a member row with featureOverrides for permission checks."""
    if not verifier:
        return {}
    role = str(verifier.get("role") or "").strip().lower()
    if role == "factory":
        return verifier
    un = str(verifier.get("username") or "").strip()
    m = data_service.get_member_by_username(un) if un else None
    return m if m else verifier


def _approval_verifier_eligible_for_recipe(verifier: dict) -> bool:
    """Recipe approval: verifier must have recipe-approve permission (Factory bypass)."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return rbac_service.member_has_internal(vm, "recipe-approve")


def _report_approve_feature_for_type(report_type) -> str:
    """Map report type to RBAC internal approve feature."""
    rtype = str(report_type or "").strip().lower()
    if rtype == "validation":
        return "validation-report-approve"
    if rtype == "calibration":
        return "calibration-report-approve"
    return "test-report-approve"


def _approval_verifier_eligible_for_report(verifier: dict, report_type=None) -> bool:
    """Report approval: verifier must have type-specific approve permission (Factory bypass)."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    feature = _report_approve_feature_for_type(report_type)
    return rbac_service.member_has_internal(vm, feature)


def _approval_verifier_eligible_for_user_admin(verifier: dict) -> bool:
    """User disable / admin actions: verifier must have profile-management permission."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return rbac_service.member_has_internal(vm, "user-manage")


def _utc_now_iso():
    """Naive local ISO timestamp for reports/labels (hardware RTC wall time)."""
    dt = rtc_service.read_rtc_wall_datetime()
    if dt is not None:
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _norm_username(val):
    return str(val or "").strip().lower()


def _report_operated_by_username(report):
    td = report.get("testData") or {}
    if isinstance(td, dict):
        u = td.get("operatedByUsername") or td.get("employeeId")
        if u:
            return _norm_username(u)
    return _norm_username(report.get("operatedByUsername") or report.get("employeeId"))


def _stamp_report_operator(enriched):
    cur = data_service.get_current_user() or {}
    td = enriched.get("testData")
    if not isinstance(td, dict):
        td = {}
    un = _norm_username(
        enriched.get("operatedByUsername")
        or td.get("operatedByUsername")
        or td.get("employeeId")
        or cur.get("username")
        or cur.get("name")
    )
    name = (
        enriched.get("operatorName")
        or td.get("operatorName")
        or cur.get("name")
        or cur.get("username")
        or "—"
    )
    emp = (
        enriched.get("employeeId")
        or td.get("employeeId")
        or cur.get("username")
        or un
    )
    enriched["operatedByUsername"] = un
    enriched["operatorName"] = name
    enriched["employeeId"] = emp
    td = dict(td)
    td["operatedByUsername"] = un
    td["operatorName"] = name
    td["employeeId"] = emp
    enriched["testData"] = td
    return enriched


def _report_requires_approval(report):
    rtype = (report.get("type") or "").strip().lower()
    return rtype in ("test", "validation", "calibration")


def _check_report_approved_for_print_export(report=None, report_id=None, report_data=None):
    """Return (json_response, status_code) if blocked, else None."""
    if report is None and report_id is not None:
        report = data_service.get_report(report_id)
    if report is None and report_data:
        report = report_data
    if not report or not _report_requires_approval(report):
        return None
    st = (report.get("reportApprovalStatus") or "").strip().lower()
    if st == "approved":
        return None
    if st == "pending" and _effective_request_role() != "factory":
        body = {
            "ok": False,
            "success": False,
            "error": "Report must be approved before print or export.",
        }
        return jsonify(body), 403
    return None


def _display_role_label(role_str):
    """User-facing role label (canonical casing; Supervisor → Reviewer)."""
    r = str(role_str or "").strip()
    if not r:
        return r
    key = r.lower()
    if key in ("supervisor", "reviewer"):
        return "Reviewer"
    if key == "admin":
        return "Admin"
    if key == "qa":
        return "QA"
    if key == "factory":
        return "Factory"
    if key == "user":
        return "User"
    if key == "operator":
        return "Operator"
    # Normalize ALL-CAPS custom profile-power names (ADMIN → Admin, REV → Rev)
    if r.isupper() and any(ch.isalpha() for ch in r) and len(r) > 1:
        return r.capitalize()
    return r


def _audit_self_approval_rejected(purpose, verified=None, entity_type="", entity_id=None, entity_name="", extra=None):
    """Log segregation-of-duties rejection when a user tries to approve their own work."""
    verified = verified or {}
    purpose = str(purpose or "approval").strip() or "approval"
    cur = {}
    try:
        cur = data_service.get_current_user() or {}
    except Exception:
        cur = {}
    uname = (
        verified.get("username")
        or verified.get("name")
        or cur.get("username")
        or "--"
    )
    role = verified.get("role") or cur.get("role") or "--"
    detail = "Approval rejected: self-approval not permitted ({})".format(purpose)
    if entity_name:
        detail = "{} | {}".format(detail, entity_name)
    elif entity_id is not None:
        detail = "{} | id {}".format(detail, entity_id)
    payload_extra = {"purpose": purpose, "reason": "self_approval_not_permitted"}
    if isinstance(extra, dict):
        payload_extra.update(extra)
    try:
        _audit_event(
            action="Approval rejected",
            outcome="denied",
            entity_type=entity_type or purpose,
            entity_id=entity_id,
            entity_name=entity_name or purpose,
            details=detail,
            target_user=uname,
            reason="Self-approval not permitted",
            signature={
                "mode": "verifier",
                "username": str(uname or "--"),
                "role": _display_role_label(role),
            },
            extra=payload_extra,
        )
    except Exception:
        try:
            app.logger.exception("Failed to write self-approval rejection audit")
        except Exception:
            pass


def _format_user_group_powers_for_audit(group):
    """Human-readable permission cards granted by a profile-power group."""
    group = group or {}
    allow = group.get("allow") if isinstance(group.get("allow"), list) else []
    labels = []
    try:
        if hasattr(rbac_service, "_permission_card_labels"):
            labels = rbac_service._permission_card_labels([str(x) for x in allow if x])
        elif hasattr(rbac_service, "PERMISSION_CARD_LABELS"):
            mapping = getattr(rbac_service, "PERMISSION_CARD_LABELS") or {}
            labels = [mapping.get(str(x), str(x)) for x in allow if x]
    except Exception:
        labels = [str(x) for x in allow if x]
    if not labels and allow:
        labels = [str(x) for x in allow if x]
    return ", ".join(labels) if labels else "none"


def _member_permission_card_set(member: dict) -> set:
    raw = (member or {}).get("featureOverrides") or {}
    allow = raw.get("allow") if isinstance(raw, dict) else []
    if not isinstance(allow, list):
        return set()
    valid_cards = set(rbac_service.PERMISSION_CARD_KEYS)
    return {str(k or "").strip() for k in allow if str(k or "").strip() in valid_cards}


def _permission_card_labels(keys) -> list:
    ordered = []
    for key in rbac_service.PERMISSION_CARD_KEYS:
        if key in keys:
            ordered.append(PERMISSION_CARD_LABELS.get(key, key))
    return ordered


def _member_permission_change_detail(before_member: dict, after_member: dict, username: str) -> str:
    before_cards = _member_permission_card_set(before_member)
    after_cards = _member_permission_card_set(after_member)
    enabled = after_cards - before_cards
    disabled = before_cards - after_cards
    if not enabled and not disabled:
        return ""
    parts = ["Permissions updated for {}".format(username or "--")]
    enabled_labels = _permission_card_labels(enabled)
    disabled_labels = _permission_card_labels(disabled)
    if enabled_labels:
        parts.append("Enabled: {}".format(", ".join(enabled_labels)))
    if disabled_labels:
        parts.append("Disabled: {}".format(", ".join(disabled_labels)))
    return " | ".join(parts)


def _member_profile_change_detail(before_member: dict, after_member: dict, username: str) -> str:
    labels = {
        "name": "Full name",
        "username": "User ID",
        "role": "Role",
        "status": "Status",
    }
    changed = []
    for key, label in labels.items():
        before_val = str((before_member or {}).get(key) or "").strip()
        after_val = str((after_member or {}).get(key) or "").strip()
        if key == "role":
            before_val = _display_role_label(before_val)
            after_val = _display_role_label(after_val)
        if before_val != after_val:
            changed.append("{}: {} -> {}".format(label, before_val or "--", after_val or "--"))
    if not changed:
        return ""
    return "Profile updated for {} | {}".format(username or "--", " | ".join(changed))


def _rbac_member_from_session():
    """Member record (with normalized permissions) for RBAC, or factory stub user."""
    cur = data_service.get_current_user()
    if not cur:
        return None
    role = str((cur or {}).get("role") or "").strip().lower()
    un = str((cur or {}).get("username") or "").strip().upper()
    if role == "factory" or un == data_service.FACTORY_USERNAME.upper():
        return cur
    m = data_service.get_member_by_username(cur.get("username") or "")
    return m if m else cur


def _session_has_internal(internal_key: str) -> bool:
    m = _rbac_member_from_session()
    if not m:
        return False
    return rbac_service.member_has_internal(m, internal_key)


def _require_factory_session():
    """Factory profile only (role factory or username RLERLT)."""
    err = _require_auth()
    if err:
        return err
    user = data_service.get_current_user() or {}
    role = str(user.get("role") or "").strip().lower()
    un = str(user.get("username") or "").strip().upper()
    if role == "factory" or un == data_service.FACTORY_USERNAME.upper():
        return None
    return jsonify({"error": "Forbidden. Factory role required."}), 403


def _try_restore_session_from_request_headers() -> bool:
    """Rehydrate bridge session when the UI still has a user after service restart."""
    if data_service.get_current_user():
        return True
    username = (request.headers.get("X-User-Username") or "").strip()
    if not username:
        return False
    un_upper = username.upper()
    if un_upper == data_service.FACTORY_USERNAME.upper():
        role = (request.headers.get("X-User-Role") or "factory").strip().lower()
        if role != "factory":
            return False
        data_service.save_current_user(
            {
                "username": data_service.FACTORY_USERNAME,
                "role": "factory",
                "name": (request.headers.get("X-User-Name") or "").strip() or "Factory",
            }
        )
        return True
    member = data_service.get_member_by_username(username)
    if not member:
        return False
    status = str(member.get("status") or "active").strip().lower()
    if status in ("locked", "disabled"):
        return False
    user = data_service.sanitize_member_for_client(member) or dict(member)
    data_service.save_current_user(user)
    return True


def _require_auth():
    """Return 401 if no logged-in session."""
    if not data_service.get_current_user():
        _try_restore_session_from_request_headers()
    if not data_service.get_current_user():
        return jsonify({"error": "Unauthorized"}), 401
    return None


def _session_member_id():
    """Logged-in member id from session, or None (e.g. factory stub)."""
    cur = data_service.get_current_user() or {}
    try:
        mid = cur.get("id")
        if mid is None:
            return None
        return int(mid)
    except (TypeError, ValueError):
        return None


def _is_self_member(member_id: int) -> bool:
    """True when the session user is updating/viewing their own member record."""
    try:
        target_id = int(member_id)
    except (TypeError, ValueError):
        return False
    sid = _session_member_id()
    if sid is not None and sid == target_id:
        return True
    cur = data_service.get_current_user() or {}
    member = data_service.get_member(target_id)
    if not member:
        return False
    un_cur = str(cur.get("username") or "").strip().lower()
    un_mem = str(member.get("username") or "").strip().lower()
    return bool(un_cur) and un_cur == un_mem


def _require_user_manage_or_self(member_id: int):
    """Allow user-manage admins or any user accessing their own profile."""
    err = _require_auth()
    if err:
        return err
    if _is_self_member(member_id):
        return None
    return _require_session_internal(
        "user-manage",
        "Forbidden. You do not have permission to manage users.",
    )


def _self_profile_payload_from_request(existing: dict, payload: dict) -> dict:
    """Self-service profile PUT: name and password are not editable here.

    Password changes must use POST /api/data/auth/change-password (current + new).
    Full name is immutable after create.
    """
    out = dict(existing)
    if "name" in payload:
        name = str(payload.get("name") or "").strip()
        existing_name = str(existing.get("name") or "").strip()
        if name and name != existing_name:
            raise ValueError("Full name cannot be changed after the profile is created.")
    if payload.get("password") is not None and str(payload.get("password") or "").strip():
        raise ValueError("Use Change Password (current password required) to update your password.")
    return out


@app.route("/api/data/auth/change-password", methods=["POST"])
def change_password():
    """Logged-in user changes password with current + new (profile Edit Password)."""
    try:
        gate = _require_auth()
        if gate:
            return gate
        payload = request.get_json(force=True, silent=True) or {}
        old_password = str(payload.get("oldPassword") or "")
        new_password = str(payload.get("newPassword") or "")
        if not old_password or not new_password:
            return jsonify({"ok": False, "error": "oldPassword and newPassword are required"}), 400
        member, cur = _resolve_session_member_record()
        if not member:
            return jsonify({"ok": False, "error": "Factory account cannot change password here."}), 403
        username = str(member.get("username") or (cur or {}).get("username") or "").strip()
        if not username:
            return jsonify({"ok": False, "error": "Not logged in"}), 401
        auth_user = data_service.authenticate_user(username, old_password)
        if not auth_user:
            return jsonify({"ok": False, "error": "Current password is incorrect"}), 401
        pwd_err = _password_strength_error(new_password)
        if pwd_err:
            return jsonify({"ok": False, "error": pwd_err}), 400
        if old_password == new_password:
            return jsonify({"ok": False, "error": "New password must be different from your current password."}), 400
        mid = int(member.get("id"))
        updated_member = data_service.set_member_password(mid, new_password)
        data_service.clear_mandatory_password_reset_flags(mid)
        updated_member = data_service.get_member(mid) or updated_member
        data_service.refresh_current_user_from_member()
        safe_member = data_service.sanitize_member_for_client(updated_member) or dict(updated_member)
        _audit_event(
            action="Password changed",
            outcome="success",
            entity_type="member",
            entity_id=updated_member.get("id"),
            entity_name=updated_member.get("username") or updated_member.get("name") or "",
            details="Password changed from profile",
            target_user=updated_member.get("username") or "",
        )
        return jsonify({"ok": True, "member": safe_member}), 200
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error changing password")
        return jsonify({"ok": False, "error": str(e)}), 500


def _resolve_session_member_record():
    """Member row for the logged-in user (not factory)."""
    data_service.refresh_current_user_from_member()
    cur = data_service.get_current_user() or {}
    un = str(cur.get("username") or "").strip()
    if un.upper() == data_service.FACTORY_USERNAME.upper():
        return None, cur
    mid = _session_member_id()
    member = data_service.get_member(mid) if mid is not None else None
    if not member and un:
        member = data_service.get_member_by_username(un)
    return member, cur


def _require_session_internal(internal_key: str, message: str = None):
    """Return Flask error response if session lacks internal permission, else None."""
    err = _require_auth()
    if err:
        return err
    data_service.refresh_current_user_from_member()
    if not _session_has_internal(internal_key):
        msg = message or "Forbidden. You do not have permission for this action."
        return jsonify({"error": msg}), 403
    return None


def _require_any_session_internal(internal_keys, message: str = None):
    """Return Flask error response if session lacks all listed permissions, else None."""
    err = _require_auth()
    if err:
        return err
    data_service.refresh_current_user_from_member()
    for key in internal_keys or []:
        if _session_has_internal(key):
            return None
    msg = message or "Forbidden. You do not have permission for this action."
    return jsonify({"error": msg}), 403


def _session_can_edit_datetime() -> bool:
    """True when the logged-in user may change system date/time (RBAC, not role name alone)."""
    data_service.refresh_current_user_from_member()
    m = _rbac_member_from_session()
    if not m:
        return False
    return rbac_service.member_has_internal(m, "edit-datetime")


def _require_edit_datetime():
    """Return a Flask error response if the session may not change date/time, else None."""
    if not data_service.get_current_user():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    if not _session_can_edit_datetime():
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Forbidden. You do not have permission to change date and time.",
                }
            ),
            403,
        )
    return None


def _verifier_payload_has_internal(verified, internal_key: str) -> bool:
    if not verified:
        return False
    vr = str((verified or {}).get("role") or "").strip().lower()
    if vr == "factory":
        return True
    un = (verified or {}).get("username") or ""
    vm = data_service.get_member_by_username(un) if un else None
    if not vm:
        return False
    return rbac_service.member_has_internal(vm, internal_key)


def _session_role_header():
    return (request.headers.get("X-User-Role") or "").strip().lower()


def _effective_request_role():
    """Role for this request: X-User-Role if present, else logged-in user from server session."""
    hr = _session_role_header()
    if hr:
        return hr
    cur = data_service.get_current_user()
    return str((cur or {}).get("role") or "").strip().lower()


def _is_biometric_enabled():
    settings = data_service.get_factory_settings() or {}
    val = settings.get("biometricEnabled", True)
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() not in ("false", "0", "off", "no", "disabled")


def _is_biometric_transient_error(message):
    """Errors expected during passive biometric polling (not true auth failures)."""
    msg = str(message or "").strip().lower()
    if not msg:
        return False
    transient_markers = (
        "timed out waiting for finger",
        "no finger detected",
        "image too messy",
    )
    return any(marker in msg for marker in transient_markers)


def _can_assign_feature_overrides():
    if _effective_request_role() == "factory":
        return True
    return _session_has_internal("user-add")


def _payload_has_protected_feature_overrides(member_data):
    if not isinstance(member_data, dict):
        return False
    raw = member_data.get("featureOverrides")
    if not isinstance(raw, dict):
        return False
    protected = {"dashboard", "factory-settings", "factory-reset"}
    for k in (raw.get("allow") or []):
        if str(k or "").strip() in protected:
            return True
    for k in (raw.get("deny") or []):
        if str(k or "").strip() in protected:
            return True
    return False



def _stamp_recipe_creator(processed):
    """Immutable creator stamp for SoD (do not overwrite once set)."""
    if _norm_username(processed.get("createdByUsername")):
        return
    cur = data_service.get_current_user() or {}
    display_name = (request.headers.get("X-User-Name") or "").strip() or (
        request.headers.get("X-User-Username") or ""
    ).strip() or (cur.get("name") or "").strip() or (cur.get("username") or "").strip() or ""
    username_raw = (
        (request.headers.get("X-User-Username") or "").strip()
        or (cur.get("username") or "").strip()
        or (cur.get("name") or "").strip()
        or display_name
    )
    username_key = _norm_username(username_raw)
    if not username_key:
        return
    processed["createdByUsername"] = username_key
    processed["createdBy"] = display_name or username_key


def _recipe_verifier_is_current_operator(verified):
    """True when verifier is the currently logged-in session user (legacy SoD fallback)."""
    cur = data_service.get_current_user() or {}
    operator_username = _norm_username(cur.get("username") or cur.get("name"))
    verifier_username = _norm_username((verified or {}).get("username"))
    return bool(operator_username and verifier_username and operator_username == verifier_username)


def _recipe_verifier_is_creator(processed, verified):
    """True when verifier matches the stamped recipe creator."""
    creator = _norm_username((processed or {}).get("createdByUsername"))
    verifier_username = _norm_username((verified or {}).get("username"))
    return bool(creator and verifier_username and creator == verifier_username)


def _recipe_self_approval_blocked(processed, verified):
    """Creator stamp SoD; legacy unstamped recipes fall back to session!=verifier."""
    if _recipe_verifier_is_creator(processed, verified):
        return True
    if not _norm_username((processed or {}).get("createdByUsername")):
        return _recipe_verifier_is_current_operator(verified)
    return False


def _apply_recipe_approval_for_session_creator(processed):
    """Factory saves: approve immediately (no QA/Admin verification). Others: pending."""
    if _effective_request_role() != "factory":
        processed["recipeApprovalStatus"] = "pending"
        for k in (
            "recipeApprovedAt",
            "recipeApprovedBy",
            "recipeApprovalRemarks",
            "recipeApprovedByUsername",
        ):
            processed.pop(k, None)
        _stamp_recipe_creator(processed)
        return
    cur = data_service.get_current_user() or {}
    display_name = (request.headers.get("X-User-Name") or "").strip() or (
        request.headers.get("X-User-Username") or ""
    ).strip() or (cur.get("name") or "").strip() or (cur.get("username") or "").strip() or "Factory"
    username_raw = (
        (request.headers.get("X-User-Username") or "").strip()
        or (cur.get("username") or "").strip()
        or (cur.get("name") or "").strip()
        or display_name
    )
    username_key = _norm_username(username_raw)
    by_line = "{} ({})".format(display_name, _display_role_label("factory"))
    processed["recipeApprovalStatus"] = "approved"
    processed["recipeApprovedAt"] = _utc_now_iso()
    processed["recipeApprovedBy"] = by_line
    processed["recipeApprovedByUsername"] = username_key
    processed["recipeApprovalRemarks"] = ""
    _stamp_recipe_creator(processed)


def _apply_recipe_approval_verify_token(processed, remarks=""):
    """
    When X-Approval-Verify-Token is present, approve a pending recipe in the same save
    (avoids save-then-approve creating duplicate recipes or double writes).
    Returns (error_message or None, applied_via_token bool).
    """
    if (request.headers.get("X-Approval-Verify-Token") or "").strip() == "":
        return None, False
    if processed.get("recipeApprovalStatus") != "pending":
        return None, False
    verified, verify_err = _consume_approval_verify_token("recipe")
    if verify_err:
        return verify_err, False
    if _recipe_self_approval_blocked(processed, verified):
        _audit_self_approval_rejected(
            "recipe",
            verified,
            entity_type="recipe",
            entity_name=(processed.get("productName") or processed.get("name") or ""),
        )
        return "The recipe creator cannot approve their own recipe.", False
    verified_name = (verified.get("name") or verified.get("username") or "—").strip()
    verified_role = (verified.get("role") or "").strip()
    verified_username = _norm_username(verified.get("username"))
    by_line = verified_name
    if verified_role:
        by_line = "{} ({})".format(verified_name, _display_role_label(verified_role))
    processed["recipeApprovalStatus"] = "approved"
    processed["recipeApprovedAt"] = _utc_now_iso()
    processed["recipeApprovedBy"] = by_line
    processed["recipeApprovedByUsername"] = verified_username
    processed["recipeApprovalRemarks"] = (remarks or "").strip()
    return None, True


_approval_verify_tokens = {}


def _cleanup_approval_verify_tokens():
    now = int(time.time())
    stale = [token for token, payload in _approval_verify_tokens.items() if int(payload.get("expiresAt", 0)) <= now]
    for token in stale:
        _approval_verify_tokens.pop(token, None)


def _issue_approval_verify_token(verifier_user, purpose, required_feature=None, report_type=None):
    _cleanup_approval_verify_tokens()
    now = int(time.time())
    token = secrets.token_urlsafe(24)
    payload = {
        "username": verifier_user.get("username") or "",
        "name": verifier_user.get("name") or verifier_user.get("username") or "",
        "role": str(verifier_user.get("role") or "").strip().lower(),
        "purpose": str(purpose or "recipe").strip().lower(),
        "issuedAt": now,
        "expiresAt": now + APPROVAL_VERIFY_TTL_SECONDS,
    }
    if required_feature:
        payload["requiredFeature"] = str(required_feature).strip()
    if report_type:
        payload["reportType"] = str(report_type).strip().lower()
    _approval_verify_tokens[token] = payload
    return token, payload


def _consume_approval_verify_token(expected_purpose, required_feature=None):
    _cleanup_approval_verify_tokens()
    token = (request.headers.get("X-Approval-Verify-Token") or "").strip()
    if not token:
        return None, "Approval verification is required."
    payload = _approval_verify_tokens.pop(token, None)
    if not payload:
        return None, "Approval verification is invalid or expired."
    exp = str(expected_purpose or "").strip().lower()
    got = str(payload.get("purpose") or "").strip().lower()
    if got != exp:
        return None, "Approval verification was issued for a different action."
    if exp == "report":
        feature = str(required_feature or payload.get("requiredFeature") or "test-report-approve").strip()
        if not _verifier_payload_has_internal(payload, feature):
            return None, "Verifier does not have permission to approve this report type."
    elif exp == "recipe":
        if not _verifier_payload_has_internal(payload, "recipe-approve"):
            return None, "Verifier does not have recipe approval permission."
    elif exp == "recipe_disable":
        if not _verifier_payload_has_internal(payload, "recipe-approve"):
            return None, "Verifier does not have recipe approval permission."
    elif exp == "user_admin":
        if not _verifier_payload_has_internal(payload, "user-manage"):
            return None, "Verifier does not have profile management permission."
    elif exp == "export":
        if not _verifier_payload_has_internal(payload, "export-approve"):
            return None, "Verifier does not have export approval permission."
    else:
        return None, "Invalid approval purpose."
    return payload, None


def _audit_report_pdf_generated(report_id, report=None) -> None:
    """Audit row when a report PDF file is written (approved or aborted only)."""
    if report is None:
        report = data_service.get_report(report_id)
    rid = report_id if report_id is not None else (report or {}).get("id")
    st = str((report or {}).get("reportApprovalStatus") or "").strip().lower()
    if st == "approved":
        pf = str((report or {}).get("approvalPassFail") or "").strip().upper()
        detail = "Report id {}".format(rid)
        if pf:
            detail = "{} | {} | approved PDF".format(detail, pf)
        else:
            detail = "{} | approved PDF".format(detail)
    elif st == "aborted":
        detail = "Report id {} | aborted PDF".format(rid)
    else:
        return
    _audit(None, None, "Report PDF generated", detail)


def _format_recipe_audit_details(recipe: dict, recipe_id=None) -> str:
    """Operator-facing recipe parameter summary for create/edit audit rows."""
    r = recipe or {}
    parts = []
    rid = recipe_id if recipe_id is not None else r.get("id")
    if rid is not None:
        parts.append("id {}".format(rid))
    name = (r.get("productName") or r.get("name") or "").strip()
    if name:
        parts.append("product {}".format(name))
    mode = (r.get("mode") or "").strip()
    if mode:
        parts.append("mode {}".format(mode))
    usp = (r.get("usp") or r.get("uspMode") or "").strip()
    if usp:
        parts.append("USP {}".format(usp))
    if r.get("temperature") is not None and str(r.get("temperature")).strip() != "":
        parts.append("temperature {} °C".format(r.get("temperature")))
    media = (r.get("media") or "").strip()
    if media:
        parts.append("media {}".format(media))
    mv = (r.get("mediaVolume") or "").strip() if r.get("mediaVolume") is not None else ""
    if mv:
        parts.append("media volume {} mL".format(mv))
    if r.get("mediaPh") is not None and str(r.get("mediaPh")).strip() != "":
        parts.append("media pH {}".format(r.get("mediaPh")))
    sv = "" if r.get("sampleVolume") is None else str(r.get("sampleVolume")).strip()
    if sv != "":
        parts.append("sample volume {} mL".format(sv))
    rv = "" if r.get("rinseVolume") is None else str(r.get("rinseVolume")).strip()
    if rv != "":
        parts.append("rinse volume {} mL".format(rv))
    if r.get("powerFailure") is not None and str(r.get("powerFailure")).strip() != "":
        parts.append("power failure {} min".format(r.get("powerFailure")))
    bs = str(r.get("batchSize") or "").strip()
    if bs:
        parts.append("batch size {}".format(bs))
    rep = str(r.get("replenishment") or "").strip()
    if rep:
        parts.append("replenishment {}".format(rep))
    steps = r.get("steps") if isinstance(r.get("steps"), list) else []
    if steps:
        step_bits = []
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            rpm = step.get("rpm")
            dur = step.get("durationSeconds")
            if dur is None:
                dur = step.get("duration")
            try:
                dur_i = int(float(dur)) if dur is not None and str(dur).strip() != "" else None
            except (TypeError, ValueError):
                dur_i = None
            if dur_i is not None and dur_i >= 0:
                hh = dur_i // 3600
                mm = (dur_i % 3600) // 60
                ss = dur_i % 60
                dur_txt = "{:02d}:{:02d}:{:02d}".format(hh, mm, ss)
            else:
                dur_txt = str(dur or "--")
            s_sv = str(step.get("sampleVolume") or "").strip()
            bit = "step {} RPM {} duration {}".format(i + 1, rpm if rpm is not None else "--", dur_txt)
            if s_sv:
                bit = "{} sample {} mL".format(bit, s_sv)
            step_bits.append(bit)
        if step_bits:
            parts.append("{} step(s): {}".format(len(step_bits), "; ".join(step_bits)))
    return " | ".join(parts) if parts else "—"


def _format_member_permissions_detail(member: dict, username: str = "") -> str:
    """Full permission-card list granted to a profile (operator-facing)."""
    cards = _member_permission_card_set(member)
    labels = _permission_card_labels(cards)
    uname = username or (member or {}).get("username") or (member or {}).get("name") or "--"
    role = _display_role_label((member or {}).get("role") or "")
    parts = ["User {}".format(uname)]
    if role:
        parts.append("role {}".format(role))
    if labels:
        parts.append("permissions: {}".format(", ".join(labels)))
    else:
        parts.append("permissions: none")
    return " | ".join(parts)


def _format_report_audit_details(report_id, enriched):
    """Build audit trail details: saved report name, recipe, batch."""
    if not enriched:
        return str(report_id)
    parts = []
    name = enriched.get("name")
    if name:
        parts.append("saved as: {}".format(name))
    else:
        parts.append("report id {}".format(report_id))
    recipe = enriched.get("recipe") or {}
    test_data = enriched.get("testData") or {}
    recipe_inner = test_data.get("recipe") or {}
    rname = (
        recipe.get("productName")
        or recipe.get("name")
        or test_data.get("productName")
        or recipe_inner.get("productName")
        or recipe_inner.get("name")
        or enriched.get("productName")
    )
    if rname:
        parts.append("recipe: {}".format(rname))
    if report_id is not None:
        parts.append("report id {}".format(report_id))
    batch = recipe.get("batchNumber")
    if batch is None or (isinstance(batch, str) and not batch.strip()):
        batch = test_data.get("batchNumber")
    if batch is None or (isinstance(batch, str) and not batch.strip()):
        batch = recipe_inner.get("batchNumber")
    if batch is not None and str(batch).strip() != "":
        parts.append("batch: {}".format(batch))
    return " | ".join(parts)


# =================== STATIC ==========================


@app.route("/api/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/")
def serve_index():
    return send_from_directory(APP_ROOT, "index.html")


@app.route("/<path:path>", methods=["GET", "HEAD"])
def serve_static(path):
    # Never treat API paths as static files (avoids misleading 405s).
    if str(path or "").replace("\\", "/").startswith("api/"):
        return jsonify({"error": "Not found"}), 404
    return send_from_directory(APP_ROOT, path)


# =================== DATA: RECIPES ==========================


@app.route("/api/data/recipes", methods=["GET"])
def get_recipes():
    try:
        gate = _require_any_session_internal(
            ["recipe-list", "quick-test", "recipe-test", "recipe-edit"],
            "Forbidden. You do not have permission to view recipes.",
        )
        if gate:
            return gate
        recipes = data_service.list_recipes()
        return jsonify({"recipes": recipes}), 200
    except Exception as e:
        app.logger.exception("Error listing recipes")
        return jsonify({"error": str(e)}), 500


def _recipe_display_name(recipe) -> str:
    return str((recipe or {}).get("productName") or (recipe or {}).get("name") or "").strip()


def _recipe_name_conflict(processed, exclude_id=None):
    """Return a Flask error response when another active recipe already uses this name."""
    name = _recipe_display_name(processed).lower()
    if not name:
        return jsonify({"error": "Recipe name is required."}), 400
    skip = data_service._norm_recipe_id(exclude_id)
    for existing in data_service.list_recipes() or []:
        if str((existing or {}).get("status") or "active").strip().lower() == "disabled":
            continue
        if skip is not None and data_service._norm_recipe_id(existing.get("id")) == skip:
            continue
        if _recipe_display_name(existing).lower() == name:
            return jsonify({
                "error": "A recipe with this name is already saved.",
            }), 409
    return None


@app.route("/api/data/recipes", methods=["POST"])
def create_recipe():
    try:
        gate = _require_session_internal(
            "recipe-manage",
            "Forbidden. You do not have permission to create recipes.",
        )
        if gate:
            return gate
        recipe_data = request.get_json(force=True, silent=True) or {}
        validation_result = calculation_service.validate_recipe(recipe_data)
        if not validation_result.get("valid", False):
            return jsonify({"error": validation_result.get("error", "Invalid recipe data")}), 400
        processed = calculation_service.process_recipe_form_data(recipe_data)
        _apply_recipe_approval_for_session_creator(processed)
        remarks = (recipe_data.get("recipeApprovalRemarks") or recipe_data.get("remarks") or "").strip()
        tok_err, via_token = _apply_recipe_approval_verify_token(processed, remarks)
        if tok_err:
            return jsonify({"error": tok_err}), 401
        conflict = _recipe_name_conflict(processed)
        if conflict is not None:
            return conflict
        recipe_id = data_service.save_recipe(processed)
        rd = _format_recipe_audit_details(processed, recipe_id)
        _audit(None, None, "Recipe created", rd)
        if processed.get("recipeApprovalStatus") == "approved":
            if via_token:
                v_user = processed.get("recipeApprovedByUsername") or "--"
                v_role = (request.headers.get("X-User-Role") or "").strip() or "--"
                _audit(v_user, v_role, "Recipe approved", rd)
            elif _effective_request_role() == "factory":
                au = (request.headers.get("X-User-Username") or "").strip() or "--"
                _audit(au, "factory", "Recipe approved", rd)
        return jsonify({"id": recipe_id, "recipe": processed}), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error creating recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/recipes/<int:recipe_id>", methods=["GET"])
def get_recipe(recipe_id):
    try:
        gate = _require_any_session_internal(
            ["recipe-list", "quick-test", "recipe-test", "recipe-edit"],
            "Forbidden. You do not have permission to view recipes.",
        )
        if gate:
            return gate
        recipe = data_service.get_recipe(recipe_id)
        if recipe:
            return jsonify({"recipe": recipe}), 200
        return jsonify({"error": "Recipe not found"}), 404
    except Exception as e:
        app.logger.exception("Error getting recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/recipes/<int:recipe_id>", methods=["PUT"])
def update_recipe(recipe_id):
    try:
        gate = _require_session_internal(
            "recipe-manage",
            "Forbidden. You do not have permission to edit recipes.",
        )
        if gate:
            return gate
        recipe_data = request.get_json(force=True, silent=True) or {}
        recipe_data["id"] = recipe_id
        validation_result = calculation_service.validate_recipe(recipe_data)
        if not validation_result.get("valid", False):
            return jsonify({"error": validation_result.get("error", "Invalid recipe data")}), 400
        processed = calculation_service.process_recipe_form_data(recipe_data)
        _apply_recipe_approval_for_session_creator(processed)
        remarks = (recipe_data.get("recipeApprovalRemarks") or recipe_data.get("remarks") or "").strip()
        tok_err, via_token = _apply_recipe_approval_verify_token(processed, remarks)
        if tok_err:
            return jsonify({"error": tok_err}), 401
        conflict = _recipe_name_conflict(processed, exclude_id=recipe_id)
        if conflict is not None:
            return conflict
        data_service.save_recipe(processed)
        rd = _format_recipe_audit_details(processed, recipe_id)
        _audit(None, None, "Recipe edited", rd)
        if processed.get("recipeApprovalStatus") == "approved":
            if via_token:
                v_user = processed.get("recipeApprovedByUsername") or "--"
                v_role = (request.headers.get("X-User-Role") or "").strip() or "--"
                _audit(v_user, v_role, "Recipe approved", rd)
            elif _effective_request_role() == "factory":
                au = (request.headers.get("X-User-Username") or "").strip() or "--"
                _audit(au, "factory", "Recipe approved", rd)
        return jsonify({"id": recipe_id, "recipe": processed}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error updating recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/recipes/<int:recipe_id>", methods=["DELETE"])
def delete_recipe(recipe_id):
    try:
        gate = _require_any_session_internal(
            ["recipe-manage", "recipe-delete", "disable-recipes", "recipe-enable"],
            "Forbidden. You do not have permission to disable recipes.",
        )
        if gate:
            return gate
        existing = data_service.get_recipe(recipe_id)
        if not existing:
            return jsonify({"error": "Recipe not found"}), 404
        cur = data_service.get_current_user() or {}
        session_un = _norm_username(cur.get("username") or cur.get("name"))
        if _effective_request_role() == "factory":
            verifier_username = (
                (request.headers.get("X-User-Username") or "").strip()
                or (cur.get("username") or "").strip()
                or (cur.get("name") or "").strip()
                or "Factory"
            )
        else:
            verified, verify_err = _consume_approval_verify_token("recipe_disable")
            if verify_err:
                return jsonify({"error": verify_err}), 403
            verifier_username = (verified.get("username") or verified.get("name") or "").strip()
            if session_un and _norm_username(verifier_username) == session_un:
                _audit_self_approval_rejected(
                    "recipe_disable",
                    verified,
                    entity_type="recipe",
                    entity_id=recipe_id,
                    entity_name="recipe disable",
                )
                return jsonify({"error": "You cannot approve your own recipe disable."}), 403
        success = data_service.delete_recipe(recipe_id)
        if success:
            rlabel = existing.get("productName") or existing.get("name") or ""
            details = "Recipe id {}".format(recipe_id)
            if rlabel:
                details = "{}: {}".format(details, rlabel)
            details = "{} | verified by {}".format(details, verifier_username or "--")
            _audit(None, None, "Disable Recipe", details)
            return jsonify({"success": True}), 200
        return jsonify({"error": "Recipe not found"}), 404
    except Exception as e:
        app.logger.exception("Error deleting recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/recipes/<int:recipe_id>/approve", methods=["POST"])
def approve_recipe(recipe_id):
    try:
        verified, verify_err = _consume_approval_verify_token("recipe")
        if verify_err:
            return jsonify({"ok": False, "error": verify_err}), 401
        body = request.get_json(force=True, silent=True) or {}
        remarks = (body.get("remarks") or "").strip()
        approver_name = (body.get("approverName") or "").strip()
        role_header = (request.headers.get("X-User-Role") or "").strip()
        recipe = data_service.get_recipe(recipe_id)
        if not recipe:
            return jsonify({"ok": False, "error": "Recipe not found"}), 404
        verified_username = _norm_username(verified.get("username"))
        if _recipe_self_approval_blocked(recipe, verified):
            _audit_self_approval_rejected(
                "recipe",
                verified,
                entity_type="recipe",
                entity_id=recipe_id,
                entity_name=(recipe.get("productName") or recipe.get("name") or ""),
            )
            return jsonify({"ok": False, "error": "The recipe creator cannot approve their own recipe."}), 403
        st = recipe.get("recipeApprovalStatus")
        if st == "approved":
            existing_approver = _norm_username(recipe.get("recipeApprovedByUsername"))
            if existing_approver and existing_approver == verified_username:
                return jsonify({"ok": False, "error": "Same person cannot approve twice"}), 409
            return jsonify({"ok": True, "recipe": recipe}), 200
        if st not in (None, "pending"):
            return jsonify({"ok": False, "error": "Invalid approval state"}), 400
        if st is None:
            return jsonify({"ok": False, "error": "Legacy recipe does not require approval"}), 400
        verified_name = (verified.get("name") or verified.get("username") or approver_name or "—").strip()
        verified_role = (verified.get("role") or role_header or "").strip()
        by_line = verified_name
        if verified_role:
            by_line = "{} ({})".format(verified_name, _display_role_label(verified_role))
        recipe["recipeApprovalStatus"] = "approved"
        recipe["recipeApprovedAt"] = _utc_now_iso()
        recipe["recipeApprovedBy"] = by_line
        recipe["recipeApprovedByUsername"] = verified_username
        recipe["recipeApprovalRemarks"] = remarks
        data_service.save_recipe(recipe)
        rname = (recipe.get("productName") or recipe.get("name") or "").strip()
        rdetail = "Recipe id {} | verified by {}".format(recipe_id, verified_name)
        if rname:
            rdetail = "{} | recipe: {}".format(rdetail, rname)
        batch = recipe.get("batchNumber")
        if batch is not None and str(batch).strip():
            rdetail = "{} | batch: {}".format(rdetail, str(batch).strip())
        v_audit_user = verified.get("username") or verified_username or verified_name
        v_audit_role = (verified.get("role") or "").strip() or "--"
        _audit(
            v_audit_user,
            v_audit_role,
            "Recipe approved",
            rdetail,
        )
        return jsonify({"ok": True, "recipe": recipe}), 200
    except Exception as e:
        app.logger.exception("Error approving recipe")
        return jsonify({"ok": False, "error": str(e)}), 500


# =================== DATA: TEST RUN CHECKPOINT (power-loss recovery) ==========================


@app.route("/api/data/test-run/checkpoint", methods=["PUT"])
def put_test_run_checkpoint():
    """Persist in-progress test run so a report can be saved after unclean shutdown."""
    try:
        gate = _require_auth()
        if gate:
            return gate
        gate = _require_any_session_internal(
            ["quick-test", "recipe-test"],
            "Forbidden. You do not have permission to run tests.",
        )
        if gate:
            return gate
        body = request.get_json(force=True, silent=True) or {}
        if not body:
            return jsonify({"ok": False, "error": "Checkpoint body required"}), 400
        data_service.save_test_run_data(body)
        return jsonify({"ok": True}), 200
    except Exception as e:
        app.logger.exception("Error saving test run checkpoint")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/test-run/checkpoint", methods=["DELETE"])
def delete_test_run_checkpoint():
    try:
        gate = _require_auth()
        if gate:
            return gate
        data_service.clear_test_run_data()
        return jsonify({"ok": True}), 200
    except Exception as e:
        app.logger.exception("Error clearing test run checkpoint")
        return jsonify({"ok": False, "error": str(e)}), 500


# =================== DATA: REPORTS ==========================


@app.route("/api/data/reports", methods=["GET"])
def get_reports():
    try:
        gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to view reports.")
        if gate:
            return gate
        filter_type = request.args.get("filter", "all")
        reports = data_service.list_reports(filter_type)
        return jsonify({"reports": reports}), 200
    except Exception as e:
        app.logger.exception("Error listing reports")
        return jsonify({"error": str(e)}), 500




def _audit_report_created(report_id, enriched):
    """Write audit row for a newly saved report/test/validation."""
    details = _format_report_audit_details(report_id, enriched)
    approval_st = str(enriched.get("reportApprovalStatus") or "").strip().lower()
    if approval_st == "pending":
        details = "{} | awaiting approval (PDF after approval)".format(details)
    elif approval_st == "aborted":
        details = "{} | aborted".format(details)
    rtype = (enriched.get("type") or "").strip().lower()
    if rtype == "test":
        td = enriched.get("testData") or {}
        recipe = enriched.get("recipe") or td.get("recipe") or {}
        pname = str(recipe.get("productName") or td.get("productName") or "").strip()
        recipe_id = recipe.get("id")
        is_quick = pname.lower() == "quick test" or (recipe_id is None and bool(pname))
        action = "Quick test performed" if is_quick else "Test performed"
        _audit(None, None, action, details)
    elif rtype == "validation":
        _audit(None, None, "Validation performed", details)
    else:
        _audit(None, None, "Report saved", details)

@app.route("/api/data/reports", methods=["POST"])
def create_report():
    try:
        report_data = request.get_json(force=True, silent=True) or {}
        rtype = (report_data.get("type") or "").strip().lower()
        if rtype == "validation":
            gate = _require_session_internal(
                "validation-test",
                "Forbidden. You do not have permission to run validation.",
            )
        elif rtype == "test":
            gate = _require_any_session_internal(
                ["quick-test", "recipe-test"],
                "Forbidden. You do not have permission to save test reports.",
            )
        else:
            gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to save reports.")
        if gate:
            return gate
        recipe = report_data.get("recipe") or (report_data.get("testData") or {}).get("recipe")
        enriched = report_service.generate_report(
            report_data,
            recipe=recipe,
            factory_settings=report_data.get("factorySettings"),
        )
        if (enriched.get("type") or "").strip().lower() in ("test", "validation", "calibration"):
            enriched = _stamp_report_operator(enriched)
            # Aborted test/validation/calibration reports also require approval.
            enriched["reportApprovalStatus"] = "pending"
            for k in ("approvalPassFail", "approvalRemarks", "approvedBy", "approvedAt", "approvedByUsername"):
                enriched.pop(k, None)
        report_id = data_service.save_report(enriched)
        enriched = report_service.enrich_report_context({**enriched, "id": report_id})
        data_service.save_report(enriched)
        if (enriched.get("type") or "").strip().lower() == "validation":
            try:
                report_service.sync_factory_validation_dates()
            except Exception:
                app.logger.exception("Failed to sync factory validation dates after validation report")
        try:
            print_service.save_report_text_files(enriched, report_id, REPORTS_DIR)
        except Exception:
            pass
        approval_st = str(enriched.get("reportApprovalStatus") or "").strip().lower()
        if approval_st == "pending":
            _remove_report_pdf_file(report_id)
        _audit_report_created(report_id, enriched)
        return jsonify({"id": report_id, "report": enriched}), 201
    except Exception as e:
        app.logger.exception("Error creating report")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>/approve", methods=["POST"])
def approve_report(report_id):
    try:
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"ok": False, "error": "Report not found"}), 404
        required_feature = _report_approve_feature_for_type(report.get("type"))
        token = (request.headers.get("X-Approval-Verify-Token") or "").strip()
        verified = None
        if token:
            verified, verify_err = _consume_approval_verify_token("report", required_feature=required_feature)
            if verify_err:
                return jsonify({"ok": False, "error": verify_err}), 401
        else:
            # Factory: no verifier modal — same trust model as recipe save (header + server session).
            if _effective_request_role() != "factory":
                return jsonify({"ok": False, "error": "Approval verification is required."}), 401
            cur = data_service.get_current_user() or {}
            display_name = (request.headers.get("X-User-Name") or "").strip() or (
                (cur.get("name") or "").strip() or (cur.get("username") or "").strip() or "Factory"
            )
            username_raw = (
                (request.headers.get("X-User-Username") or "").strip()
                or (cur.get("username") or "").strip()
                or (cur.get("name") or "").strip()
                or display_name
            )
            verified = {
                "username": username_raw,
                "name": display_name,
                "role": "factory",
            }
        body = request.get_json(force=True, silent=True) or {}
        pf = (body.get("passFail") or body.get("pass_fail") or "").strip().upper()
        if pf not in ("PASS", "FAIL"):
            return jsonify({"ok": False, "error": "passFail must be PASS or FAIL"}), 400
        remarks = (body.get("remarks") or "").strip()
        approver_name = (body.get("approverName") or "").strip()
        role_header = (request.headers.get("X-User-Role") or "").strip()
        verified_username = _norm_username(verified.get("username"))
        st_raw = report.get("reportApprovalStatus")
        st = str(st_raw or "").strip().lower()
        if st_raw is None:
            return jsonify({"ok": False, "error": "Report does not require approval"}), 400
        if st == "approved":
            existing_approver = _norm_username(report.get("approvedByUsername"))
            if existing_approver and existing_approver == verified_username:
                return jsonify({"ok": False, "error": "Same person cannot approve twice"}), 409
            return jsonify({"ok": True, "report": report, "preview": report_service.get_report_preview_data(report)}), 200
        if st != "pending":
            return jsonify({"ok": False, "error": "Invalid approval state"}), 400
        op_username = _report_operated_by_username(report)
        if op_username and verified_username == op_username and _effective_request_role() != "factory":
            _audit_self_approval_rejected(
                "report",
                verified,
                entity_type="report",
                entity_id=report_id,
                entity_name="report id {}".format(report_id),
            )
            return jsonify({"ok": False, "error": "Operator cannot approve their own report."}), 403
        # Non-factory: re-check type-specific permission (token may be stale/wrong type).
        if _effective_request_role() != "factory":
            if not _approval_verifier_eligible_for_report(verified, report.get("type")):
                return jsonify({"ok": False, "error": "Verifier does not have permission to approve this report type."}), 403
        verified_name = (verified.get("name") or verified.get("username") or approver_name or "—").strip()
        verified_role = (verified.get("role") or role_header or "").strip()
        by_line = verified_name
        if verified_role:
            by_line = "{} ({})".format(verified_name, _display_role_label(verified_role))
        report["reportApprovalStatus"] = "approved"
        report["approvalPassFail"] = pf
        report["drumPassFail"] = {"drum1": pf, "drum2": pf}
        report["approvalRemarks"] = remarks
        report["approvedBy"] = by_line
        report["approvedByUsername"] = verified_username
        report["approvedAt"] = _utc_now_iso()
        td = report.get("testData")
        if isinstance(td, dict):
            results = td.get("stepResults")
            if isinstance(results, list):
                for idx, row in enumerate(results):
                    if isinstance(row, dict):
                        row["resultText"] = pf
                        row["approvalPassFail"] = pf
                        if not row.get("drumLabel"):
                            row["drumLabel"] = "Drum {}".format(idx + 1)
            td["approvalPassFail"] = pf
            td["drumPassFail"] = {"drum1": pf, "drum2": pf}
            report["testData"] = td
        data_service.save_report(report)
        pdf_ok = False
        try:
            pdf_ok = _generate_report_pdf_file(report_id, write_audit=False)
        except Exception:
            app.logger.exception("Approved-report PDF generation failed for id %s", report_id)
        if pdf_ok:
            _audit_report_pdf_generated(report_id, report)
        ctx = _format_report_audit_details(report_id, report)
        appr_detail = "{} | {} | verified by {}".format(ctx, pf, verified_name)
        v_audit_user = verified.get("username") or verified_username or verified_name
        v_audit_role = (verified.get("role") or "").strip() or "--"
        _audit(
            v_audit_user,
            v_audit_role,
            "Report approved",
            appr_detail,
        )
        return jsonify({"ok": True, "report": report, "preview": report_service.get_report_preview_data(report)}), 200
    except Exception as e:
        app.logger.exception("Error approving report")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>/abort", methods=["POST"])
def abort_report(report_id):
    try:
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"ok": False, "error": "Report not found"}), 404
        rtype = (report.get("type") or "").strip().lower()
        if rtype == "validation":
            gate = _require_session_internal(
                "validation-test",
                "Forbidden. You do not have permission to abort validation reports.",
            )
        elif rtype == "test":
            gate = _require_any_session_internal(
                ["quick-test", "recipe-test"],
                "Forbidden. You do not have permission to abort test reports.",
            )
        else:
            gate = _require_session_internal("reports-view", "Forbidden.")
        if gate:
            return gate
        if rtype not in ("test", "validation"):
            return jsonify({"ok": False, "error": "Report type cannot be aborted"}), 400
        st = (report.get("reportApprovalStatus") or "").strip().lower()
        if st != "pending":
            return jsonify({"ok": False, "error": "Only pending reports can be aborted"}), 400
        cur = data_service.get_current_user() or {}
        session_un = _norm_username(cur.get("username") or cur.get("name"))
        op_un = _report_operated_by_username(report)
        role = _effective_request_role()
        if role != "factory" and session_un != op_un:
            return jsonify({"ok": False, "error": "Only the operator or Factory can abort this report."}), 403
        td = report.get("testData")
        if not isinstance(td, dict):
            td = {}
        else:
            td = dict(td)
        td["status"] = "aborted"
        report["testData"] = td
        report["status"] = "aborted"
        # Keep aborted reports in pending state to enforce approval workflow.
        report["reportApprovalStatus"] = "pending"
        for k in ("approvalPassFail", "approvalRemarks", "approvedBy", "approvedAt", "approvedByUsername"):
            report.pop(k, None)
        if not report.get("completedAt"):
            report["completedAt"] = _utc_now_iso()
        data_service.save_report(report)
        ctx = _format_report_audit_details(report_id, report)
        abort_detail = "{} | awaiting approval".format(ctx)
        _audit(session_un or None, role or None, "Report aborted", abort_detail)
        return jsonify({"ok": True, "report": report}), 200
    except Exception as e:
        app.logger.exception("Error aborting report")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>", methods=["GET"])
def get_report(report_id):
    try:
        gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to view reports.")
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if report:
            return jsonify({"report": report}), 200
        return jsonify({"error": "Report not found"}), 404
    except Exception as e:
        app.logger.exception("Error getting report")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>", methods=["DELETE"])
def delete_report(report_id):
    try:
        gate = _require_session_internal("reports-delete", "Forbidden. You do not have permission to delete reports.")
        if gate:
            return gate
        existing = data_service.get_report(report_id)
        success = data_service.delete_report(report_id)
        if success:
            details = (
                _format_report_audit_details(report_id, existing)
                if existing
                else str(report_id)
            )
            _audit(None, None, "Report deleted", details)
            return jsonify({"success": True}), 200
        return jsonify({"error": "Report not found"}), 404
    except Exception as e:
        app.logger.exception("Error deleting report")
        return jsonify({"error": str(e)}), 500


# =================== DATA: MEMBERS ==========================


@app.route("/api/data/members", methods=["GET"])
def get_members():
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage users.")
        if gate:
            return gate
        members = data_service.list_members()
        safe = [data_service.sanitize_member_for_client(m) or m for m in members]
        return jsonify({"members": safe}), 200
    except Exception as e:
        app.logger.exception("Error listing members")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members", methods=["POST"])
def create_member():
    try:
        gate = _require_session_internal("user-add", "Forbidden. You do not have permission to add users.")
        if gate:
            return gate
        member_data = request.get_json(force=True, silent=True) or {}
        # TTA51_CREATE_MEMBER_PASSWORD_CHECK
        _pwd_new = member_data.get("password")
        if _pwd_new is not None and str(_pwd_new) != "":
            _pwd_err = _password_strength_error(str(_pwd_new))
            if _pwd_err:
                return jsonify({"error": _pwd_err}), 400
        if _payload_has_protected_feature_overrides(member_data):
            return jsonify({"error": "Protected features cannot be overridden."}), 400
        if data_service.has_non_empty_feature_overrides(member_data) and not _can_assign_feature_overrides():
            return jsonify({"error": "Forbidden. You do not have permission to assign permission cards."}), 403
        member_id = data_service.save_member(member_data)
        created = data_service.get_member(member_id) or dict(member_data)
        cur = data_service.get_current_user() or {}
        sig = {
            "mode": "session",
            "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
            "role": (cur.get("role") or "").strip() or "--",
        }
        uname = created.get("username") or created.get("name") or ""
        urole = created.get("role") or ""
        perm_detail = _format_member_permissions_detail(created, uname)
        _audit_event(
            action="Added new user",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=uname,
            details=perm_detail or "Added new user: {} ({})".format(
                uname, _display_role_label(urole) if urole else "—"
            ),
            target_user=uname,
            after=data_service.sanitize_member_for_client(created) or created,
            signature=sig,
        )
        safe = data_service.sanitize_member_for_client(created) or dict(created)
        return jsonify({"id": member_id, "member": safe}), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error creating member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>", methods=["GET"])
def get_member(member_id):
    try:
        gate = _require_user_manage_or_self(member_id)
        if gate:
            return gate
        member = data_service.get_member(member_id)
        if member:
            return jsonify({"member": data_service.sanitize_member_for_client(member) or member}), 200
        return jsonify({"error": "Member not found"}), 404
    except Exception as e:
        app.logger.exception("Error getting member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>", methods=["PUT"])
def update_member(member_id):
    try:
        gate = _require_user_manage_or_self(member_id)
        if gate:
            return gate
        member_data = request.get_json(force=True, silent=True) or {}
        before_member = data_service.get_member(member_id)
        if not before_member:
            return jsonify({"error": "Member not found"}), 404
        is_self = _is_self_member(member_id)
        # Full name is immutable after create (self or admin).
        if "name" in member_data:
            incoming_name = str(member_data.get("name") or "").strip()
            existing_name = str(before_member.get("name") or "").strip()
            if incoming_name and incoming_name != existing_name:
                return jsonify({"error": "Full name cannot be changed after the profile is created."}), 400
        member_data["name"] = before_member.get("name")
        if is_self:
            try:
                member_data = _self_profile_payload_from_request(before_member, member_data)
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
        elif _payload_has_protected_feature_overrides(member_data):
            return jsonify({"error": "Protected features cannot be overridden."}), 400
        if not is_self and data_service.has_non_empty_feature_overrides(member_data) and not _can_assign_feature_overrides():
            return jsonify({"error": "Forbidden. You do not have permission to assign permission cards."}), 403
        member_data["id"] = member_id
        # Empty password means "keep current" — never wipe credentials by accident.
        if "password" in member_data and not str(member_data.get("password") or "").strip():
            member_data.pop("password", None)
        cur = data_service.get_current_user() or {}
        acting_id = cur.get("id")
        old_password = str((before_member or {}).get("password") or "")
        new_password = str(member_data.get("password") or "")
        password_changed = "password" in member_data and new_password not in ("", old_password)
        if password_changed:
            if is_self:
                return jsonify({
                    "error": "Use Change Password (current password required) to update your password.",
                }), 400
            pwd_err = _password_strength_error(new_password)
            if pwd_err:
                return jsonify({"error": pwd_err}), 400
        data_service.save_member(member_data, acting_user_id=acting_id)
        updated = data_service.get_member(member_id) or dict(member_data)
        sig = {
            "mode": "session",
            "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
            "role": (cur.get("role") or "").strip() or "--",
        }
        uname = updated.get("username") or updated.get("name") or ""
        before_status = str((before_member or {}).get("status") or "active").strip().lower()
        after_status = str((updated or {}).get("status") or "active").strip().lower()
        became_disabled = before_status != "disabled" and after_status == "disabled"
        became_enabled = before_status == "disabled" and after_status == "active"
        if password_changed:
            _audit_event(
                action="Password changed",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                details="Password reset by admin for user: {}".format(uname),
                target_user=uname,
                signature=sig,
            )
        if became_disabled:
            _audit_event(
                action="User disable",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                details="Member disabled by {}".format(sig.get("username") or "--"),
                target_user=uname,
                before=data_service.sanitize_member_for_client(before_member) if before_member else None,
                after=data_service.sanitize_member_for_client(updated) or updated,
                signature=sig,
            )
        elif became_enabled:
            _audit_event(
                action="User enable",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                details="Member enabled by {}".format(sig.get("username") or "--"),
                target_user=uname,
                before=data_service.sanitize_member_for_client(before_member) if before_member else None,
                after=data_service.sanitize_member_for_client(updated) or updated,
                signature=sig,
            )
        permission_detail = _member_permission_change_detail(before_member, updated, uname)
        profile_detail = _member_profile_change_detail(before_member, updated, uname)
        full_perm_labels = _permission_card_labels(_member_permission_card_set(updated))
        full_perm_txt = (
            "permissions: {}".format(", ".join(full_perm_labels))
            if full_perm_labels else "permissions: none"
        )
        detail_parts = []
        if permission_detail:
            detail_parts.append(permission_detail)
        elif profile_detail and not (became_disabled or became_enabled):
            detail_parts.append(profile_detail)
        elif profile_detail and (became_disabled or became_enabled):
            parts = [p for p in str(profile_detail).split(" | ") if "Status:" not in p]
            if not (len(parts) <= 1 and parts and parts[0].startswith("Profile updated")):
                detail_parts.extend(parts)
        if not detail_parts and not password_changed and not became_disabled and not became_enabled:
            detail_parts.append("Profile updated for {}".format(uname or "--"))
        if permission_detail or detail_parts:
            detail_parts.append(full_perm_txt)
        update_details = " | ".join(detail_parts) if detail_parts else None
        if update_details:
            _audit_event(
                action="User update",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                details=update_details,
                target_user=uname,
                before=data_service.sanitize_member_for_client(before_member) if before_member else None,
                after=data_service.sanitize_member_for_client(updated) or updated,
                signature=sig,
            )
        safe = data_service.sanitize_member_for_client(updated) or dict(updated)
        return jsonify({"id": member_id, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error updating member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>", methods=["DELETE"])
def delete_member(member_id):
    try:
        gate = _require_session_internal("user-delete", "Forbidden. You do not have permission to delete users.")
        if gate:
            return gate
        member = data_service.get_member(member_id)
        if not member:
            return jsonify({"error": "Member not found"}), 404
        before_member = dict(member)
        cur = data_service.get_current_user() or {}
        template_id = member.get("fingerprintTemplateId")
        if template_id is not None:
            deleted = biometric_service.delete_template(template_id)
            if not deleted.get("ok"):
                _audit_event(
                    action="User disable",
                    outcome="failed",
                    entity_type="member",
                    entity_id=member_id,
                    entity_name=member.get("username") or member.get("name") or "",
                    details=deleted.get("error") or "Failed to delete fingerprint template from sensor",
                    target_user=member.get("username") or "",
                    before=before_member,
                    signature={"mode": "session", "username": str((cur or {}).get("username") or (cur or {}).get("name") or "--"), "role": str((cur or {}).get("role") or "--")},
                    extra={"templateId": template_id},
                )
                return jsonify({
                    "error": deleted.get("error") or "Failed to delete fingerprint template from sensor",
                    "templateId": int(template_id)
                }), 400
            data_service.clear_member_biometric(member_id)
        member = data_service.disable_member(member_id)
        _audit_event(
            action="User disable",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=member.get("username") or member.get("name") or "",
            details="Member disabled",
            target_user=member.get("username") or "",
            before=before_member,
            after=member,
            signature={"mode": "session", "username": str((cur or {}).get("username") or (cur or {}).get("name") or "--"), "role": str((cur or {}).get("role") or "--")},
            extra={"templateIdFreed": template_id},
        )
        return jsonify({"success": True, "member": member}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error deleting member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>/unlock", methods=["POST"])
def unlock_member_route(member_id):
    if not _session_has_internal("user-unlock"):
        return jsonify({"error": "Forbidden. Unlock requires profile management permission."}), 403
    try:
        before_member = data_service.get_member(member_id)
        cur = data_service.get_current_user() or {}
        sig = {
            "mode": "session",
            "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
            "role": (cur.get("role") or "").strip() or "--",
        }
        member = data_service.unlock_member(member_id)
        _audit_event(
            action="User unlock",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=member.get("username") or member.get("name") or "",
            details="Member unlocked",
            target_user=member.get("username") or "",
            before=data_service.sanitize_member_for_client(before_member) if before_member else None,
            after=data_service.sanitize_member_for_client(member) or member,
            signature=sig,
        )
        safe = data_service.sanitize_member_for_client(member) or dict(member)
        return jsonify({"success": True, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error unlocking member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>/reset-password", methods=["POST"])
def reset_member_password_route(member_id):
    """Admin unlock/enable follow-up: set a temporary password; user must change it on next login."""
    try:
        gate = _require_any_session_internal(
            ["user-unlock", "user-manage", "user-enable"],
            "Forbidden. Password reset requires unlock, enable, or profile management permission.",
        )
        if gate:
            return gate
        before_member = data_service.get_member(member_id)
        if not before_member:
            return jsonify({"error": "Member not found"}), 404
        payload = request.get_json(force=True, silent=True) or {}
        new_pwd = str(payload.get("password") or payload.get("newPassword") or "").strip()
        confirm = str(payload.get("confirmPassword") or "").strip()
        if not new_pwd:
            return jsonify({"error": "New password is required."}), 400
        if confirm and confirm != new_pwd:
            return jsonify({"error": "Password and Confirm Password do not match."}), 400
        pwd_err = _password_strength_error(new_pwd)
        if pwd_err:
            return jsonify({"error": pwd_err}), 400
        updated = data_service.apply_admin_temporary_password(member_id, new_pwd)
        uname = updated.get("username") or updated.get("name") or ""
        cur = data_service.get_current_user() or {}
        actor_name = (cur.get("username") or cur.get("name") or "").strip() or "--"
        detail = "Temporary password set for {} by {} (user must change on next login)".format(uname, actor_name)
        try:
            _audit_event(
                action="Password reset",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                details=detail,
                target_user=uname,
                before=data_service.sanitize_member_for_client(before_member) if before_member else None,
                after=data_service.sanitize_member_for_client(updated) or updated,
            )
        except Exception:
            app.logger.exception("audit temp password reset failed")
        safe = data_service.sanitize_member_for_client(updated) or dict(updated)
        if isinstance(safe, dict):
            safe.pop("password", None)
        return jsonify({"success": True, "member": safe, "mustChangePassword": True}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error resetting member password")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>/enable", methods=["POST"])
def enable_member_route(member_id):
    try:
        before_member = data_service.get_member(member_id)
        cur = data_service.get_current_user() or {}
        enabled_by = str(cur.get("username") or cur.get("name") or "--").strip() or "--"
        enabled_by_role = str(cur.get("role") or "--").strip() or "--"
        enabled_user = str(
            (before_member or {}).get("username")
            or (before_member or {}).get("name")
            or "--"
        ).strip() or "--"
        enabled_user_role = str((before_member or {}).get("role") or "--").strip() or "--"
        enable_detail = "enabledBy={} (role={}) | enabledUser={} (userID={} role={})".format(
            enabled_by, enabled_by_role, enabled_user, member_id, enabled_user_role
        )
        if not _session_has_internal("user-enable"):
            _audit_event(
                action="User enable",
                outcome="denied",
                entity_type="member",
                entity_id=member_id,
                entity_name=enabled_user,
                details="Enable denied | {}".format(enable_detail),
                target_user=enabled_user,
                extra={
                    "enabledBy": enabled_by,
                    "enabledByRole": enabled_by_role,
                    "enabledUser": enabled_user,
                    "enabledUserRole": enabled_user_role,
                    "memberId": member_id,
                    "reason": "permission_denied",
                },
            )
            return jsonify({"error": "Forbidden. Enable requires profile management permission."}), 403
        sig = {
            "mode": "session",
            "username": enabled_by,
            "role": enabled_by_role,
        }
        member = data_service.enable_member(member_id)
        _audit_event(
            action="User enable",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=member.get("username") or member.get("name") or "",
            details=enable_detail,
            target_user=member.get("username") or "",
            before=data_service.sanitize_member_for_client(before_member) if before_member else None,
            after=data_service.sanitize_member_for_client(member) or member,
            signature=sig,
            extra={
                "enabledBy": enabled_by,
                "enabledByRole": enabled_by_role,
                "enabledUser": enabled_user,
                "enabledUserRole": enabled_user_role,
                "memberId": member_id,
            },
        )
        safe = data_service.sanitize_member_for_client(member) or dict(member)
        return jsonify({"success": True, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error enabling member")
        return jsonify({"error": str(e)}), 500


# =================== DATA: USER GROUPS ==========================


@app.route("/api/data/user-groups", methods=["GET"])
def get_user_groups():
    try:
        err = _require_auth()
        if err:
            return err
        status = (request.args.get("status") or "active").strip().lower()
        groups = data_service.list_user_groups(status=status)
        return jsonify({"groups": groups}), 200
    except Exception as e:
        app.logger.exception("Error listing user groups")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/user-groups", methods=["POST"])
def create_user_group():
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage user groups.")
        if gate:
            return gate
        payload = request.get_json(force=True, silent=True) or {}
        group_id = data_service.save_user_group(payload)
        groups = data_service.list_user_groups(status="all")
        created = next((g for g in groups if int(g.get("id") or 0) == int(group_id)), None)
        cur = data_service.get_current_user() or {}
        _audit_event(
            action="User group created",
            outcome="success",
            entity_type="user_group",
            entity_id=group_id,
            entity_name=(created or {}).get("name") or "",
            details="User group created: {} | powers: {}".format(
                (created or {}).get("name") or group_id,
                _format_user_group_powers_for_audit(created),
            ),
            signature={
                "mode": "session",
                "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
                "role": (cur.get("role") or "").strip() or "--",
            },
        )
        return jsonify({"id": group_id, "group": created}), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error creating user group")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/user-groups/<int:group_id>", methods=["PUT"])
def update_user_group(group_id):
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage user groups.")
        if gate:
            return gate
        payload = request.get_json(force=True, silent=True) or {}
        payload["id"] = group_id
        data_service.save_user_group(payload)
        groups = data_service.list_user_groups(status="all")
        updated = next((g for g in groups if int(g.get("id") or 0) == int(group_id)), None)
        cur = data_service.get_current_user() or {}
        _audit_event(
            action="User group updated",
            outcome="success",
            entity_type="user_group",
            entity_id=group_id,
            entity_name=(updated or {}).get("name") or "",
            details="User group updated: {} | powers: {}".format(
                (updated or {}).get("name") or group_id,
                _format_user_group_powers_for_audit(updated),
            ),
            signature={
                "mode": "session",
                "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
                "role": (cur.get("role") or "").strip() or "--",
            },
        )
        return jsonify({"id": group_id, "group": updated}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error updating user group")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/user-groups/<int:group_id>", methods=["DELETE"])
def delete_user_group(group_id):
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage user groups.")
        if gate:
            return gate
        disabled = data_service.disable_user_group(group_id)
        cur = data_service.get_current_user() or {}
        _audit_event(
            action="User group disabled",
            outcome="success",
            entity_type="user_group",
            entity_id=group_id,
            entity_name=(disabled or {}).get("name") or "",
            details="User group disabled: {}".format((disabled or {}).get("name") or group_id),
            signature={
                "mode": "session",
                "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
                "role": (cur.get("role") or "").strip() or "--",
            },
        )
        return jsonify({"success": True, "group": disabled}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error disabling user group")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/user-groups/<int:group_id>/enable", methods=["POST"])
def enable_user_group_route(group_id):
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage user groups.")
        if gate:
            return gate
        enabled = data_service.enable_user_group(group_id)
        cur = data_service.get_current_user() or {}
        _audit_event(
            action="User group enabled",
            outcome="success",
            entity_type="user_group",
            entity_id=group_id,
            entity_name=(enabled or {}).get("name") or "",
            details="User group enabled: {}".format((enabled or {}).get("name") or group_id),
            signature={
                "mode": "session",
                "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
                "role": (cur.get("role") or "").strip() or "--",
            },
        )
        return jsonify({"success": True, "group": enabled}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error enabling user group")
        return jsonify({"error": str(e)}), 500





# =================== DATA: FACTORY SETTINGS ==========================


@app.route("/api/data/factory-settings", methods=["GET"])
def get_factory_settings():
    try:
        settings = report_service.enrich_factory_settings(data_service.get_factory_settings() or {})
        return jsonify({"settings": settings}), 200
    except Exception as e:
        app.logger.exception("Error getting factory settings")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/factory-settings", methods=["POST"])
def save_factory_settings():
    try:
        gate = _require_factory_session()
        if gate:
            return gate
        settings = request.get_json(force=True, silent=True) or {}
        data_service.save_factory_settings(settings)
        _audit(None, None, "Factory settings changed", "")
        return jsonify({"success": True, "settings": settings}), 200
    except Exception as e:
        app.logger.exception("Error saving factory settings")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/system-settings", methods=["GET"])
def get_system_settings():
    try:
        gate = _require_session_internal(
            "system-settings",
            "Forbidden. You do not have permission to view system settings.",
        )
        if gate:
            return gate
        settings = data_service.get_system_settings()
        return jsonify({"settings": settings}), 200
    except Exception as e:
        app.logger.exception("Error getting system settings")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/system-settings", methods=["POST"])
def save_system_settings():
    try:
        gate = _require_session_internal(
            "system-settings",
            "Forbidden. You do not have permission to save system settings.",
        )
        if gate:
            return gate
        settings = request.get_json(force=True, silent=True) or {}
        saved = data_service.save_system_settings(settings)
        _audit(None, None, "Test settings saved", "Instrument test settings updated")
        return jsonify({"success": True, "settings": saved}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error saving system settings")
        return jsonify({"error": str(e)}), 500


@app.route("/api/system/network-addresses", methods=["GET"])
def system_network_addresses():
    try:
        gate = _require_session_internal(
            "settings",
            "Forbidden. You do not have permission to view network addresses.",
        )
        if gate:
            return gate
        payload = network_service.list_non_tailscale_addresses()
        return jsonify(payload), 200
    except Exception as e:
        app.logger.exception("Error listing network addresses")
        return jsonify({"ok": False, "error": str(e)}), 500


def _sysinfo_temp_ok(value):
    if value is None or value == "":
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return number == number


def _sysinfo_probe_label(bath):
    """Bath probe present means the float switch and heater sensor are reporting."""
    return "Working" if _sysinfo_temp_ok(bath) else "Fault"


def _sysinfo_pump_label(test_st):
    status = str((test_st or {}).get("runStatus") or "").upper()
    thermal = status in ("RUNNING", "PAUSED", "REFLUSHING", "FINALIZING")
    try:
        thermal = thermal or bool(disso_cmd_hardware.circulation_is_on())
    except Exception:
        pass
    return "On" if thermal else "Off"


def _sysinfo_collector_label(bath):
    if not _sysinfo_temp_ok(bath):
        return "Fault"
    try:
        return disso_cmd_hardware.sample_collector_label()
    except Exception:
        return "Idle"


@app.route("/api/system/info", methods=["GET"])
def system_info():
    try:
        gate = _require_session_internal(
            "settings",
            "Forbidden. You do not have permission to view system info.",
        )
        if gate:
            return gate

        live = {}
        try:
            live = disso_temp_hardware.get_live() or {}
        except Exception as live_err:
            app.logger.warning("system info temps: %s", live_err)

        test_st = {}
        try:
            test_st = disso_test_service.get_state() or {}
        except Exception as st_err:
            app.logger.warning("system info test state: %s", st_err)

        statues = (live.get("statues") or live.get("status") or {}) if isinstance(live, dict) else {}
        if not isinstance(statues, dict):
            statues = {}

        bath = live.get("bath")

        machine_state = statues.get("state") or test_st.get("runStatus") or "IDLE"
        if not test_st.get("active") and not statues.get("state"):
            machine_state = "IDLE"

        out = {
            "ok": True,
            "bath": hardware_service._format_bath_c(bath) if bath is not None else "—",
            "bath_c": bath,
            "temps": {
                "bath": live.get("bath"),
                "external": live.get("external"),
                "ext": live.get("external"),
                "vessels": list(live.get("vessels") or [None] * 6),
            },
            "vessels": list(live.get("vessels") or [None] * 6),
            "machineState": machine_state,
            "runStatus": test_st.get("runStatus"),
            "stepCurrent": statues.get("stepCurrent") or (
                (int(test_st.get("stepIndex") or 0) + 1) if test_st.get("active") else None
            ),
            "stepTotal": statues.get("stepTotal") or test_st.get("stepCount"),
            "remainingTime": statues.get("remainingTime"),
            "float_switch": _sysinfo_probe_label(bath),
            "heater_sensor": _sysinfo_probe_label(bath),
            "pump": _sysinfo_pump_label(test_st),
            "sample_collector": _sysinfo_collector_label(bath),
            "simulate": bool(live.get("simulate")),
        }
        return jsonify(out), 200
    except Exception as e:
        app.logger.exception("Error getting system info")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/wakeup-schedule", methods=["GET", "POST"])
def wakeup_schedule():
    try:
        if request.method == "GET":
            gate = _require_session_internal(
                "wakeup-schedule",
                "Forbidden. You do not have permission to view wakeup schedule.",
            )
            if gate:
                return gate
            settings = data_service.get_wakeup_schedule()
            return jsonify({"settings": settings}), 200

        gate = _require_session_internal(
            "wakeup-schedule",
            "Forbidden. You do not have permission to save wakeup schedule.",
        )
        if gate:
            return gate
        settings = request.get_json(force=True, silent=True) or {}
        saved = data_service.save_wakeup_schedule(settings)
        _audit(None, None, "Wakeup schedule changed", "")
        return jsonify({"success": True, "settings": saved}), 200
    except Exception as e:
        app.logger.exception("Error handling wakeup schedule")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/factory-reset", methods=["POST"])
def factory_reset():
    try:
        gate = _require_factory_session()
        if gate:
            return gate

        data_service.delete_session_power_audit_pending()
        result = data_service.factory_reset()
        data_service.touch_app_clean_stop_flag()

        audit_removed = audit_service.clear_all_entries()
        audit_remaining = audit_service.entry_count()
        if audit_remaining > 0:
            audit_removed += audit_service.clear_all_entries()
            audit_remaining = audit_service.entry_count()

        biometric_cleared = False
        try:
            bio_result = biometric_service.clear_templates()
            biometric_cleared = bool(bio_result and bio_result.get("ok"))
        except Exception as bio_err:
            app.logger.warning("Factory reset: biometric clear skipped: %s", bio_err)

        if DATETIME_STORAGE.exists():
            try:
                DATETIME_STORAGE.unlink()
            except Exception:
                pass

        return jsonify({
            "success": True,
            "deleted": result["deleted"],
            "auditRowsRemoved": audit_removed,
            "auditRowsRemaining": audit_remaining,
            "biometricTemplatesCleared": biometric_cleared,
            "requiresLogin": True,
        }), 200
    except Exception as e:
        app.logger.exception("Error during factory reset")
        return jsonify({"error": str(e)}), 500


# =================== FACTORY SUPPORT / IP CONFIG ==========================
# Kiosk user needs passwordless sudo for:
#   systemctl enable ssh
#   systemctl start ssh
# Example sudoers line (adjust user name):
#   kiosk ALL=(root) NOPASSWD: /bin/systemctl enable ssh, /bin/systemctl start ssh
_FACTORY_SUPPORT_USER = "raise@service"
_FACTORY_SUPPORT_PASSWORD = "raise@dev"


def _get_ipv4_addresses_for_display():
    """Best-effort global/LAN IPv4 addresses (hostname -I, then iproute2)."""
    try:
        proc = subprocess.run(
            ["hostname", "-I"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        raw = (proc.stdout or "").strip()
        if raw:
            parts = [p for p in raw.split() if p]
            non_lo = [p for p in parts if not p.startswith("127.")]
            return " ".join(non_lo if non_lo else parts)
    except (OSError, subprocess.TimeoutExpired, FileNotFoundError):
        pass
    for ip_cmd in (
        ["ip", "-4", "-o", "addr", "show", "scope", "global"],
        ["/sbin/ip", "-4", "-o", "addr", "show", "scope", "global"],
    ):
        try:
            proc = subprocess.run(
                ip_cmd,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                continue
            found = re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)/", proc.stdout or "")
            if found:
                return " ".join(found)
        except (OSError, subprocess.TimeoutExpired, FileNotFoundError):
            continue
    return ""


def _factory_support_run_systemctl_ssh():
    """Enable and start ssh; return list of error strings (empty if all ok)."""
    errors = []
    for cmd in (
        ["sudo", "systemctl", "enable", "ssh"],
        ["sudo", "systemctl", "start", "ssh"],
    ):
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
                errors.append(f"{' '.join(cmd)}: {err}")
                app.logger.warning("factory_support_run_systemctl_ssh: %s", err)
        except subprocess.TimeoutExpired:
            msg = f"{' '.join(cmd)}: timeout"
            errors.append(msg)
            app.logger.warning("factory_support_run_systemctl_ssh: %s", msg)
        except Exception as e:
            msg = f"{' '.join(cmd)}: {e}"
            errors.append(msg)
            app.logger.exception("factory_support_run_systemctl_ssh")
    return errors


@app.route("/api/support/factory/ping", methods=["GET"])
def factory_support_ping():
    """Sanity check that factory support / IP Config API is loaded."""
    return jsonify({"ok": True, "factory_support_api": True}), 200


@app.route("/api/support/factory/enable-ssh", methods=["POST"])
def factory_support_enable_ssh():
    """Enable and start SSH for remote support. Requires sudo (see comment above)."""
    errors = _factory_support_run_systemctl_ssh()
    if errors:
        return jsonify({"ok": False, "error": "; ".join(errors)}), 200
    return jsonify({"ok": True}), 200


@app.route("/api/support/factory/verify", methods=["POST"])
def factory_support_verify():
    """Validate credentials, run support system commands, return LAN IPv4 addresses."""
    try:
        data = request.get_json(force=True, silent=True) or {}
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""
        if username != _FACTORY_SUPPORT_USER or password != _FACTORY_SUPPORT_PASSWORD:
            return jsonify({"error": "Invalid username or password"}), 401
        ssh_errors = _factory_support_run_systemctl_ssh()
        addresses = _get_ipv4_addresses_for_display()
        return jsonify(
            {
                "ok": True,
                "addresses": addresses,
                "ssh_ok": len(ssh_errors) == 0,
                "ssh_error": "; ".join(ssh_errors) if ssh_errors else "",
            }
        ), 200
    except Exception as e:
        app.logger.exception("factory_support_verify")
        return jsonify({"error": "Could not complete factory support request"}), 500


# =================== DATA: AUTH ==========================


def _password_strength_error(password: str) -> str:
    pwd = str(password or "")
    if len(pwd) < 8:
        return "Password must be at least 8 characters."
    if not any(ch.isupper() for ch in pwd):
        return "Password must include at least one uppercase letter."
    if not any(ch.islower() for ch in pwd):
        return "Password must include at least one lowercase letter."
    if not any(ch.isdigit() for ch in pwd):
        return "Password must include at least one numeric digit."
    if pwd.isalnum():
        return "Password must include at least one special character."
    return ""


@app.route("/api/data/auth/login", methods=["POST"])
def login():
    try:
        credentials = request.get_json(force=True, silent=True) or {}
        if not isinstance(credentials, dict):
            credentials = {}
        username = (credentials.get("username") or "").strip()
        raw_pw = credentials.get("password")
        if isinstance(raw_pw, str):
            password = raw_pw
        elif raw_pw is None:
            password = ""
        else:
            password = str(raw_pw)
        # Factory user: special case, not subject to lockout
        if username.upper() == data_service.FACTORY_USERNAME.upper():
            user = data_service.authenticate_user(username, password)
            if user:
                data_service.save_current_user(user)
                data_service.write_session_power_audit_pending(user)
                _audit_event(
                    action="Login",
                    outcome="success",
                    entity_type="session",
                    entity_name="password",
                    details="User logged in: {}".format(username),
                    target_user=username,
                    after={"username": user.get("username"), "role": user.get("role")},
                )
                return jsonify({"success": True, "user": data_service.sanitize_member_for_client(user) or user}), 200
            _audit_event(
                action="Login",
                outcome="denied",
                entity_type="session",
                entity_name="password",
                details=_login_attempt_identity_detail(None, username, "Wrong password (factory user)"),
                target_user=username,
                actor_override={"user": username, "role": "--", "name": username},
                extra={"attemptedUser": username, "method": "password", "username": username, "role": "--"},
            )
            return jsonify({"error": "Invalid username or password"}), 401

        # Normal member: check status first
        member = data_service.get_member_by_username(username)
        if member:
            status = str(member.get("status") or "active").strip().lower()
            attempted_actor = _member_login_actor(member, username)
            attempted_username = attempted_actor["user"]
            member_id = attempted_actor.get("memberId")
            if status == "locked":
                _audit_event(
                    action="Login",
                    outcome="denied",
                    entity_type="session",
                    entity_id=member_id,
                    entity_name=attempted_username,
                    details=_login_attempt_identity_detail(member, username, "Locked account login attempt"),
                    target_user=attempted_username,
                    actor_override=attempted_actor,
                    extra={"attemptedUser": attempted_username, "method": "password", "accountStatus": "locked", "memberId": member_id, "username": attempted_username, "role": attempted_actor.get("role")},
                )
                return jsonify({"error": "Account locked. Contact admin."}), 403
            if status == "disabled":
                _audit_event(
                    action="Login",
                    outcome="denied",
                    entity_type="session",
                    entity_id=member_id,
                    entity_name=attempted_username,
                    details=_login_attempt_identity_detail(member, username, "Disabled account login attempt"),
                    target_user=attempted_username,
                    actor_override=attempted_actor,
                    extra={"attemptedUser": attempted_username, "method": "password", "accountStatus": "disabled", "memberId": member_id, "username": attempted_username, "role": attempted_actor.get("role")},
                )
                return jsonify({"error": "Account disabled by admin."}), 403

        # Try authenticate
        user = data_service.authenticate_user(username, password)
        if user:
            member = data_service.get_member_by_username(username)
            if member:
                if bool(member.get("mustChangePassword")):
                    _audit_event(
                        action="Login",
                        outcome="denied",
                        entity_type="session",
                        entity_name="password",
                        details="Mandatory password reset required before login",
                        target_user=username,
                    )
                    return jsonify(
                        {
                            "error": "Password change required before login.",
                            "passwordChangeRequired": True,
                            "username": username,
                        }
                    ), 403
                expiry = data_service.get_member_password_expiry_state(member)
                if bool(expiry.get("expired")):
                    _audit_event(
                        action="Login",
                        outcome="denied",
                        entity_type="session",
                        entity_name="password",
                        details="Password expired - reset required",
                        target_user=username,
                        extra={"passwordExpiry": expiry},
                    )
                    return jsonify({
                        "error": "Password expired. Reset required.",
                        "passwordExpired": True,
                        "username": username,
                        "expiry": expiry,
                    }), 403
            data_service.record_successful_login(username)
            data_service.save_current_user(user)
            data_service.refresh_current_user_from_member()
            data_service.write_session_power_audit_pending(data_service.get_current_user() or user)
            _audit_event(
                action="Login",
                outcome="success",
                entity_type="session",
                entity_name="password",
                details="User logged in: {}".format(username),
                target_user=username,
                after={"username": user.get("username"), "role": user.get("role")},
            )
            safe_user = data_service.sanitize_member_for_client(data_service.get_current_user() or user) or user
            return jsonify({"success": True, "user": safe_user}), 200

        # Wrong password: increment failedAttempts (may lock at 3)
        updated = data_service.record_failed_login(username)
        if updated:
            status = str(updated.get("status") or "").strip().lower()
            try:
                fa = int(updated.get("failedAttempts") or 0)
            except (TypeError, ValueError):
                fa = 0
            remaining = max(0, 3 - fa)
            # If this attempt caused the account to become locked, show lockout immediately
            attempted_actor = _member_login_actor(updated, username)
            attempted_username = attempted_actor["user"]
            member_id = attempted_actor.get("memberId")
            if status == "locked":
                _audit_event(
                    action="Login",
                    outcome="denied",
                    entity_type="session",
                    entity_id=member_id,
                    entity_name=attempted_username,
                    details=_login_attempt_identity_detail(updated, username, "Wrong password (attempt {} of 3); account locked".format(fa)),
                    target_user=attempted_username,
                    actor_override=attempted_actor,
                    extra={
                        "attemptedUser": attempted_username,
                        "failedAttempts": fa,
                        "remainingAttempts": 0,
                        "method": "password",
                        "memberId": member_id,
                        "username": attempted_username,
                        "role": attempted_actor.get("role"),
                    },
                )
                _audit_event(
                    action="User locked",
                    outcome="denied",
                    entity_type="member",
                    entity_id=member_id,
                    entity_name=attempted_username,
                    details=_login_attempt_identity_detail(updated, username, "Account locked after failed password attempts"),
                    target_user=attempted_username,
                    actor_override=attempted_actor,
                    extra={"attemptedUser": attempted_username, "failedAttempts": fa, "method": "password", "memberId": member_id},
                )
                return jsonify({
                    "error": "Account locked. Contact admin.",
                    "remainingAttempts": 0
                }), 403
            attempted_actor = _member_login_actor(updated, username)
            attempted_username = attempted_actor["user"]
            member_id = attempted_actor.get("memberId")
            _audit_event(
                action="Login",
                outcome="denied",
                entity_type="session",
                entity_id=member_id,
                entity_name=attempted_username,
                details=_login_attempt_identity_detail(updated, username, "Wrong password (attempt {} of 3)".format(fa)),
                target_user=attempted_username,
                actor_override=attempted_actor,
                extra={
                    "attemptedUser": attempted_username,
                    "failedAttempts": fa,
                    "remainingAttempts": remaining,
                    "method": "password",
                    "memberId": member_id,
                    "username": attempted_username,
                    "role": attempted_actor.get("role"),
                },
            )
            return jsonify({
                "error": "Invalid username or password.",
                "remainingAttempts": remaining
            }), 401
        attempted = (username or "--").strip() or "--"
        _audit_event(
            action="Login",
            outcome="denied",
            entity_type="session",
            entity_name=attempted,
            details=_login_attempt_identity_detail(None, attempted, "Wrong password (unknown user)"),
            target_user=attempted,
            actor_override={"user": attempted, "role": "--", "name": attempted},
            extra={"attemptedUser": attempted, "method": "password", "unknownUser": True, "username": attempted, "role": "--"},
        )
        return jsonify({"error": "Invalid username or password"}), 401
    except Exception as e:
        app.logger.exception("Error during login")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/password-expired-reset", methods=["POST"])
def password_expired_reset():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        old_password = str(payload.get("oldPassword") or "")
        new_password = str(payload.get("newPassword") or "")
        if not username or not old_password or not new_password:
            return jsonify({"ok": False, "error": "username, oldPassword and newPassword are required"}), 400
        member = data_service.get_member_by_username(username)
        if not member:
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401
        if str(member.get("username", "")).strip().upper() == data_service.FACTORY_USERNAME.upper():
            return jsonify({"ok": False, "error": "Factory account is excluded from this flow"}), 403
        auth_user = data_service.authenticate_user(username, old_password)
        if not auth_user:
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401
        expiry = data_service.get_member_password_expiry_state(member)
        if not bool(expiry.get("expired")):
            return jsonify({"ok": False, "error": "Password is not expired for this account"}), 400
        pwd_err = _password_strength_error(new_password)
        if pwd_err:
            return jsonify({"ok": False, "error": pwd_err}), 400
        if old_password == new_password:
            return jsonify({"ok": False, "error": "New password must be different from old password"}), 400
        updated_member = data_service.set_member_password(int(member.get("id")), new_password)
        data_service.clear_mandatory_password_reset_flags(int(member.get("id")))
        updated_member = data_service.get_member(int(member.get("id"))) or updated_member
        data_service.record_successful_login(username)
        safe_member = data_service.sanitize_member_for_client(updated_member) or dict(updated_member)
        _audit_event(
            action="Password reset",
            outcome="success",
            entity_type="member",
            entity_id=updated_member.get("id"),
            entity_name=updated_member.get("username") or updated_member.get("name") or "",
            details="Password reset after expiry",
            target_user=updated_member.get("username") or "",
        )
        return jsonify({"ok": True, "member": safe_member}), 200
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error resetting expired password")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/auth/mandatory-password-reset", methods=["POST"])
def mandatory_password_reset():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        old_password = str(payload.get("oldPassword") or "")
        new_password = str(payload.get("newPassword") or "")
        if not username or not old_password or not new_password:
            return jsonify({"ok": False, "error": "username, oldPassword and newPassword are required"}), 400
        member = data_service.get_member_by_username(username)
        if not member:
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401
        if str(member.get("username", "")).strip().upper() == data_service.FACTORY_USERNAME.upper():
            return jsonify({"ok": False, "error": "Factory account is excluded from this flow"}), 403
        if not bool(member.get("mustChangePassword")):
            return jsonify({"ok": False, "error": "Password change is not required for this account"}), 400
        auth_user = data_service.authenticate_user(username, old_password)
        if not auth_user:
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401
        pwd_err = _password_strength_error(new_password)
        if pwd_err:
            return jsonify({"ok": False, "error": pwd_err}), 400
        if old_password == new_password:
            return jsonify({"ok": False, "error": "New password must be different from your current password."}), 400
        if data_service.new_password_matches_creation_commitment(member, new_password):
            return jsonify(
                {"ok": False, "error": "New password must be different from the password set when your account was created."}
            ), 400
        data_service.complete_mandatory_password_reset(username, new_password)
        data_service.record_successful_login(username)
        refreshed = data_service.get_member(int(member.get("id")))
        user = dict(refreshed) if refreshed else dict(auth_user)
        user.pop("password", None)
        user.pop("creationPasswordSalt", None)
        user.pop("creationPasswordHash", None)
        data_service.save_current_user(user)
        data_service.write_session_power_audit_pending(user)
        safe_user = data_service.sanitize_member_for_client(user) or user
        _audit_event(
            action="Password reset",
            outcome="success",
            entity_type="member",
            entity_id=member.get("id"),
            entity_name=member.get("username") or member.get("name") or "",
            details="Mandatory first password change completed",
            target_user=member.get("username") or "",
        )
        return jsonify({"ok": True, "user": safe_user}), 200
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error during mandatory password reset")
        return jsonify({"ok": False, "error": str(e)}), 500


def _purge_factory_biometric_template(scanned_template_id=None):
    """Clear a Factory fingerprint link and delete only that sensor template.

    Returns True when the scanned template was the Factory template and no member
    owns it, so the caller must reject the login or verification.
    """
    factory = data_service.get_factory_biometric_record() or {}
    ft = factory.get("fingerprintTemplateId")
    try:
        factory_tid = int(ft) if ft not in (None, "") else None
    except (TypeError, ValueError):
        factory_tid = None
    try:
        scanned = int(scanned_template_id) if scanned_template_id not in (None, "") else None
    except (TypeError, ValueError):
        scanned = None
    if factory_tid is None or factory_tid <= 0:
        if scanned is None:
            return False
        member = data_service.get_member_by_fingerprint_template(scanned)
        un = str((member or {}).get("username") or "").strip().upper()
        if un == data_service.FACTORY_USERNAME.upper() or int((member or {}).get("id") or -1) == 0:
            data_service.clear_factory_biometric()
            return True
        return False
    member_owns = False
    for m in data_service.list_members() or []:
        try:
            mt = m.get("fingerprintTemplateId")
            if mt not in (None, "") and int(mt) == factory_tid:
                member_owns = True
                break
        except (TypeError, ValueError):
            continue
    data_service.clear_factory_biometric()
    if not member_owns:
        try:
            biometric_service.delete_template(factory_tid)
        except Exception:
            app.logger.exception("Failed to delete factory fingerprint template %s", factory_tid)
    return scanned == factory_tid and not member_owns


@app.route("/api/data/auth/login-biometric", methods=["POST"])
def login_biometric():
    try:
        if not _is_biometric_enabled():
            return jsonify({"error": "Biometric login is disabled by Factory Settings."}), 403
        payload = request.get_json(force=True, silent=True) or {}
        timeout_sec = float(payload.get("timeoutSec") or BIOMETRIC_LOGIN_TIMEOUT_SEC)
        identified = biometric_service.identify(timeout_sec=timeout_sec)
        if not identified.get("ok"):
            return jsonify({"error": identified.get("error") or "Fingerprint not recognized"}), 401

        template_id = identified.get("templateId")
        if _purge_factory_biometric_template(template_id):
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details="Factory biometric login is not allowed",
                target_user=data_service.FACTORY_USERNAME,
                extra={"templateId": template_id},
            )
            return jsonify({"error": "Factory biometric login is not allowed."}), 403
        member = data_service.get_member_by_fingerprint_template(template_id)
        member_un = str((member or {}).get("username") or "").strip().upper()
        if member and (member_un == data_service.FACTORY_USERNAME.upper() or int(member.get("id") or -1) == 0):
            data_service.clear_factory_biometric()
            return jsonify({"error": "Factory biometric login is not allowed."}), 403
        if not member:
            return jsonify({"error": "Fingerprint is not linked to any member account"}), 404

        username = member.get("username") or ""
        status = str(member.get("status") or "active").strip().lower()
        if status == "locked":
            _audit_event(action="Biometric login", outcome="denied", entity_type="session", entity_name="biometric", details="Account locked", target_user=username, extra={"templateId": template_id})
            return jsonify({"error": "Account locked. Contact admin."}), 403
        if status == "disabled":
            _audit_event(action="Biometric login", outcome="denied", entity_type="session", entity_name="biometric", details="Account disabled", target_user=username, extra={"templateId": template_id})
            return jsonify({"error": "Account disabled by admin."}), 403

        if not bool(member.get("biometricEnabled", True)):
            _audit_event(action="Biometric login", outcome="denied", entity_type="session", entity_name="biometric", details="Biometric disabled for member", target_user=username, extra={"templateId": template_id})
            return jsonify({"error": "Biometric login is disabled for this account"}), 403

        if bool(member.get("mustChangePassword")):
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details="Mandatory password reset required before login",
                target_user=username,
                extra={"templateId": template_id},
            )
            return jsonify(
                {
                    "error": "Password change required before login.",
                    "passwordChangeRequired": True,
                    "username": username,
                }
            ), 403

        user = dict(member)
        user.pop("password", None)
        user.pop("creationPasswordSalt", None)
        user.pop("creationPasswordHash", None)
        data_service.record_successful_login(username)
        data_service.save_current_user(user)
        data_service.write_session_power_audit_pending(user)
        _audit_event(
            action="Biometric login",
            outcome="success",
            entity_type="session",
            entity_name="biometric",
            details="User logged in (biometric): {}".format(username),
            target_user=username,
            after={"username": user.get("username"), "role": user.get("role")},
            extra={"templateId": template_id, "confidence": identified.get("confidence")},
        )
        return jsonify({"success": True, "user": data_service.sanitize_member_for_client(user) or user, "templateId": template_id, "confidence": identified.get("confidence")}), 200
    except Exception as e:
        app.logger.exception("Error during biometric login")
        return jsonify({"error": str(e)}), 500


def _audit_session_logout(user, reason, *, request_source=None):
    """Write one session Logout row for the given user and logout reason."""
    if not user:
        return
    un = (user.get("username") or user.get("name") or "").strip()
    role = (user.get("role") or "").strip()
    reason = str(reason or "user").strip().lower()
    src = request_source or _audit_request_source()
    if audit_service.is_hidden_factory_actor(un, role):
        # Factory privileged sessions must never appear in audit trails.
        return
    if reason == "inactivity":
        fs = data_service.get_factory_settings() or {}
        mins = fs.get("autoLogoutMinutes")
        try:
            mins = int(mins) if mins is not None else 0
        except (TypeError, ValueError):
            mins = 0
        detail = "User logged out due to inactivity timeout: {}".format(un)
        _audit_event(
            action="Logout (inactivity timeout)",
            outcome="success",
            entity_type="session",
            entity_name="logout",
            details=detail,
            target_user=un,
            extra={"autoLogoutMinutes": mins} if mins > 0 else None,
        )
    elif reason == "power_interruption":
        _audit_event(
            action="Power interruption logout",
            outcome="success",
            entity_type="session",
            entity_name="logout",
            details="User logged out due to {}: {}".format(POWER_INTERRUPTION_REMARKS, un),
            reason=POWER_INTERRUPTION_REMARKS,
            target_user=un,
        )
    else:
        _audit_event(
            action="Logout",
            outcome="success",
            entity_type="session",
            entity_name="logout",
            details="User logged out: {}".format(un),
            target_user=un,
        )


@app.route("/api/data/auth/logout", methods=["POST"])
def logout():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        reason = str(payload.get("reason") or "user").strip().lower()
        user = data_service.get_current_user()
        if user:
            _audit_session_logout(user, reason, request_source="POST /api/data/auth/logout")
        data_service.touch_app_clean_stop_flag()
        data_service.delete_session_power_audit_pending()
        data_service.clear_current_user()
        return jsonify({"success": True}), 200
    except Exception as e:
        app.logger.exception("Error during logout")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/session-ui-reset", methods=["POST"])
def session_ui_reset():
    """Clear persisted kiosk session when the browser loads or refreshes.

    If a user was still logged in on the bridge, record Logout (power interruption)
    so audit trails do not show the prior session as still active after re-login.
    """
    try:
        user = data_service.get_current_user()
        if user:
            _audit_session_logout(
                user,
                "power_interruption",
                request_source="POST /api/data/auth/session-ui-reset",
            )
        data_service.delete_session_power_audit_pending()
        data_service.clear_current_user()
        return jsonify({"success": True}), 200
    except Exception as e:
        app.logger.exception("Error during session UI reset")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/approval-verify", methods=["POST"])
def approval_verify():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        method = str(payload.get("method") or "credentials").strip().lower()
        purpose = str(payload.get("purpose") or "recipe").strip().lower()
        if purpose not in ("recipe", "report", "user_admin", "export", "recipe_disable"):
            return jsonify({"ok": False, "error": "purpose must be recipe, report, user_admin, export, or recipe_disable"}), 400
        verifier = None
        username = (payload.get("username") or "").strip()

        if method == "credentials":
            password = str(payload.get("password") or "").strip()
            if not username or not password:
                return jsonify({"ok": False, "error": "Username and password are required"}), 400
            verifier = data_service.authenticate_user(username, password)
            if not verifier:
                _audit_event(
                    action="Approval verification",
                    outcome="failed",
                    entity_type="verification",
                    entity_name=purpose,
                    details="Invalid credentials",
                    target_user=username,
                    extra={"purpose": purpose, "attemptedUser": username, "method": "credentials"},
                )
                return jsonify({"ok": False, "error": "Invalid verifier username or password"}), 401
        elif method == "biometric":
            if not _is_biometric_enabled():
                return jsonify({"ok": False, "error": "Biometric login is disabled by Factory Settings."}), 403
            timeout_sec = float(payload.get("timeoutSec") or BIOMETRIC_LOGIN_TIMEOUT_SEC)
            identified = biometric_service.identify(timeout_sec=timeout_sec)
            if not identified.get("ok"):
                _audit_event(
                    action="Approval verification",
                    outcome="failed",
                    entity_type="verification",
                    entity_name=purpose,
                    details=identified.get("error") or "Biometric identify failed",
                    target_user="--",
                    extra={"purpose": purpose, "method": "biometric"},
                )
                return jsonify({"ok": False, "error": identified.get("error") or "Fingerprint not recognized"}), 401
            template_id = identified.get("templateId")
            if _purge_factory_biometric_template(template_id):
                return jsonify({"ok": False, "error": "Factory biometric cannot be used for verification."}), 403
            member = data_service.get_member_by_fingerprint_template(template_id)
            member_un = str((member or {}).get("username") or "").strip().upper()
            if member and (member_un == data_service.FACTORY_USERNAME.upper() or int(member.get("id") or -1) == 0):
                data_service.clear_factory_biometric()
                return jsonify({"ok": False, "error": "Factory biometric cannot be used for verification."}), 403
            if not member:
                _audit_event(
                    action="Approval verification",
                    outcome="failed",
                    entity_type="verification",
                    entity_name=purpose,
                    details="No member mapped to fingerprint",
                    target_user="--",
                    extra={"purpose": purpose, "method": "biometric", "templateId": template_id},
                )
                return jsonify({"ok": False, "error": "Fingerprint is not linked to any member account"}), 404
            status = str(member.get("status") or "active").strip().lower()
            if status != "active":
                _audit_event(
                    action="Approval verification",
                    outcome="denied",
                    entity_type="verification",
                    entity_name=purpose,
                    details="Verifier account not active",
                    target_user=member.get("username") or "--",
                    extra={"purpose": purpose, "method": "biometric", "templateId": template_id},
                )
                return jsonify({"ok": False, "error": "Verifier account is not active"}), 403
            if not bool(member.get("biometricEnabled", True)):
                _audit_event(
                    action="Approval verification",
                    outcome="denied",
                    entity_type="verification",
                    entity_name=purpose,
                    details="Verifier biometric disabled",
                    target_user=member.get("username") or "--",
                    extra={"purpose": purpose, "method": "biometric", "templateId": template_id},
                )
                return jsonify({"ok": False, "error": "Biometric login is disabled for this account"}), 403
            verifier = dict(member)
            username = verifier.get("username") or ""
        else:
            return jsonify({"ok": False, "error": "Unsupported verification method"}), 400

        verifier_role = str(verifier.get("role") or "").strip().lower()
        report_type = None
        required_feature = None
        if purpose == "report":
            report_id = payload.get("reportId") or payload.get("report_id")
            report_type = str(payload.get("reportType") or payload.get("report_type") or "").strip().lower()
            if report_id is not None and str(report_id).strip() != "":
                try:
                    rid = int(report_id)
                except (TypeError, ValueError):
                    rid = None
                if rid is not None:
                    rp = data_service.get_report(rid)
                    if rp:
                        report_type = str(rp.get("type") or report_type or "test").strip().lower()
            if not report_type:
                report_type = "test"
            required_feature = _report_approve_feature_for_type(report_type)
            eligible = _approval_verifier_eligible_for_report(verifier, report_type)
        elif purpose == "recipe":
            eligible = _approval_verifier_eligible_for_recipe(verifier)
        elif purpose == "recipe_disable":
            eligible = _approval_verifier_eligible_for_recipe(verifier)
            if eligible and _effective_request_role() != "factory":
                cur = data_service.get_current_user() or {}
                session_un = _norm_username(cur.get("username") or cur.get("name"))
                verifier_un = _norm_username(verifier.get("username") or username)
                if session_un and verifier_un and session_un == verifier_un:
                    _audit_self_approval_rejected(
                        "recipe_disable",
                        verifier,
                        entity_type="recipe",
                        entity_name="recipe disable",
                        extra={"method": method},
                    )
                    return jsonify({
                        "ok": False,
                        "error": "You cannot approve your own recipe disable.",
                    }), 403
        else:
            eligible = _approval_verifier_eligible_for_user_admin(verifier)
        if not eligible:
            _audit_event(
                action="Approval verification",
                outcome="denied",
                entity_type="verification",
                entity_name=purpose,
                details="Verifier lacks required permission",
                target_user=verifier.get("username") or username,
                extra={"purpose": purpose, "verifierRole": verifier_role, "method": method,
                       "reportType": report_type, "requiredFeature": required_feature},
            )
            return jsonify({"ok": False, "error": "Verifier does not have permission for this approval"}), 403

        if verifier_role != "factory":
            member = data_service.get_member_by_username(verifier.get("username") or username)
            if member:
                status = str(member.get("status") or "active").strip().lower()
                if status != "active":
                    _audit_event(
                        action="Approval verification",
                        outcome="denied",
                        entity_type="verification",
                        entity_name=purpose,
                        details="Verifier account not active",
                        target_user=verifier.get("username") or username,
                        extra={"purpose": purpose, "method": method},
                    )
                    return jsonify({"ok": False, "error": "Verifier account is not active"}), 403

        token, token_payload = _issue_approval_verify_token(
            verifier, purpose, required_feature=required_feature, report_type=report_type
        )
        vname = verifier.get("username") or username
        _audit_event(
            action="Approval verification",
            outcome="success",
            entity_type="verification",
            entity_name=purpose,
            details="Verification token issued",
            target_user=vname,
            signature={"mode": method, "username": vname, "role": verifier_role},
            extra={"purpose": purpose, "method": method},
        )
        return jsonify(
            {
                "ok": True,
                "token": token,
                "expiresInSec": APPROVAL_VERIFY_TTL_SECONDS,
                "verifier": {
                    "username": token_payload.get("username"),
                    "name": token_payload.get("name"),
                    "role": token_payload.get("role"),
                },
            }
        ), 200
    except Exception as e:
        app.logger.exception("Error during approval verification")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/auth/current-user", methods=["GET"])
def get_current_user_route():
    try:
        user = data_service.refresh_current_user_from_member() or data_service.get_current_user()
        if user:
            user = data_service.sanitize_member_for_client(user) or user
        return jsonify({"user": user}), 200
    except Exception as e:
        app.logger.exception("Error getting current user")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/profile", methods=["GET"])
def get_own_profile():
    """Any logged-in member may read their own profile (for the User Profile screen)."""
    try:
        err = _require_auth()
        if err:
            return err
        member, cur = _resolve_session_member_record()
        if member:
            return jsonify({"member": data_service.sanitize_member_for_client(member) or member}), 200
        if cur:
            return jsonify({"member": data_service.sanitize_member_for_client(cur) or cur}), 200
        return jsonify({"error": "Member not found"}), 404
    except Exception as e:
        app.logger.exception("Error getting own profile")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/profile", methods=["PUT"])
def update_own_profile():
    """Own profile PUT: name/password rejected — use change-password for password."""
    try:
        err = _require_auth()
        if err:
            return err
        payload = request.get_json(force=True, silent=True) or {}
        member, cur = _resolve_session_member_record()
        if not member:
            if cur and str((cur.get("username") or "")).strip().upper() == data_service.FACTORY_USERNAME.upper():
                return jsonify({"error": "Factory profile is managed locally on this device."}), 400
            return jsonify({"error": "Member not found"}), 404
        name_in = "name" in payload and str(payload.get("name") or "").strip()
        pwd_in = "password" in payload and str(payload.get("password") or "").strip()
        if name_in:
            existing_name = str(member.get("name") or "").strip()
            if str(payload.get("name") or "").strip() != existing_name:
                return jsonify({"error": "Full name cannot be changed after the profile is created."}), 400
        if pwd_in:
            return jsonify({"error": "Use Change Password (current password required) to update your password."}), 400
        if not name_in and not pwd_in:
            return jsonify({"error": "No profile fields to update. Use Edit Password to change your password."}), 400
        # Name matches existing (no-op) — return current member.
        safe = data_service.sanitize_member_for_client(member) or dict(member)
        return jsonify({"ok": True, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error updating own profile")
        return jsonify({"error": str(e)}), 500


# =================== DATA: AUDIT LOG ==========================


def _require_export_usb_and_verification_json():
    cur = data_service.get_current_user()
    if not cur:
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    data_service.refresh_current_user_from_member()
    if not _session_has_internal("export-usb"):
        return jsonify({"success": False, "error": "Forbidden. Export to USB is not permitted for this account."}), 403
    role = str(cur.get("role") or "").strip().lower()
    if role != "factory":
        _verified, verify_err = _consume_approval_verify_token("export")
        if verify_err:
            return jsonify({"success": False, "error": verify_err}), 401
    return None


@app.route("/api/data/audit-log", methods=["GET"])
def get_audit_log():
    """Return audit log entries. Requires audit-view permission (Factory bypass in RBAC)."""
    try:
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"error": "Unauthorized"}), 401
        if not _session_has_internal("audit-view"):
            return jsonify({"error": "Forbidden. You do not have permission to view the audit log."}), 403

        if str(request.args.get("log_view") or "").strip() == "1":
            _audit(
                cur.get("username") or cur.get("name"),
                cur.get("role"),
                "Audit log viewed",
                "",
            )

        user = request.args.get("user")
        filter_role = request.args.get("role")
        action = request.args.get("action")
        from_ts = request.args.get("from")
        to_ts = request.args.get("to")
        filters = {}
        if user:
            filters["user"] = user
        if filter_role:
            filters["role"] = filter_role
        if action:
            filters["action"] = action
        if from_ts:
            try:
                filters["from"] = int(from_ts)
            except (TypeError, ValueError):
                pass
        if to_ts:
            try:
                filters["to"] = int(to_ts)
            except (TypeError, ValueError):
                pass
        entries = audit_service.list_entries(filters)
        return jsonify({"entries": _prepare_audit_entries_for_display(entries)}), 200
    except Exception as e:
        app.logger.exception("Error listing audit log")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/audit-log/event", methods=["POST"])
def create_client_audit_event():
    """Allow UI to emit lifecycle audit events for run navigation/actions."""
    try:
        cur = data_service.get_current_user()
        if not cur or not (cur.get("username") or cur.get("name")):
            return jsonify({"ok": False, "error": "Authentication required"}), 401
        payload = request.get_json(force=True, silent=True) or {}
        action = str(payload.get("action") or "").strip()
        details = str(payload.get("details") or "").strip()
        if not action:
            return jsonify({"ok": False, "error": "action is required"}), 400
        actor = _audit_actor()
        outcome = str(payload.get("outcome") or "success").strip() or "success"
        event_type = str(payload.get("eventType") or payload.get("event_type") or "lifecycle").strip() or "lifecycle"
        entity_type = str(payload.get("entityType") or payload.get("entity_type") or "").strip()
        entity_name = str(payload.get("entityName") or payload.get("entity_name") or "").strip()
        entity_id = payload.get("entityId", payload.get("entity_id"))
        reason = str(payload.get("reason") or "").strip()
        extra = payload.get("extra")
        if extra is None and payload.get("extraJson"):
            extra = payload.get("extraJson")
        audit_time = _audit_time_fields()
        audit_service.log_structured_event(
            user=actor.get("user"),
            role=actor.get("role"),
            action=action,
            details=details,
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_name=entity_name,
            outcome=outcome,
            reason=reason,
            session_user=actor.get("user"),
            session_role=actor.get("role"),
            request_source="POST /api/data/audit-log/event",
            extra=extra,
            timestamp_ms=audit_time.get("timestamp_ms"),
            date_time=audit_time.get("date_time"),
        )
        return jsonify({"ok": True}), 200
    except Exception as e:
        app.logger.exception("Error creating client audit event")
        return jsonify({"ok": False, "error": str(e)}), 500


def _html_escape(value):
    """HTML-escape a value, treating None as empty."""
    if value is None:
        return ""
    s = str(value)
    return (
        s.replace("&", "&amp;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
         .replace('"', "&quot;")
         .replace("'", "&#39;")
    )


def _format_wall_datetime_for_audit(dt_value) -> str:
    """Human-readable date/time for audit details (dd/mm/yyyy HH:MM:SS)."""
    if dt_value is None:
        return "--"
    s = str(dt_value).strip()
    if not s:
        return "--"
    try:
        clean = s.replace("Z", "").strip()
        if "+" in clean:
            clean = clean.split("+", 1)[0].strip()
        if clean.count("-") > 2:
            clean = clean.rsplit("-", 1)[0].strip()
        dt_obj = datetime.fromisoformat(clean)
        if getattr(dt_obj, "tzinfo", None) is not None:
            dt_obj = dt_obj.replace(tzinfo=None)
        return dt_obj.strftime("%d/%m/%Y %H:%M:%S")
    except Exception:
        return s


def _humanize_audit_action(action: str) -> str:
    """Map legacy/dev action labels to operator-facing audit trail terms."""
    a = str(action or "").strip()
    mapping = {
        "Report preview viewed": "Report opened",
        "Reports exported": "Report exported",
        "Print A4": "Report printed",
        "Print thermal": "Report printed",
        "ESP recipe uploaded": "Recipe loaded",
        "Loaded recipe": "Recipe loaded",
        "Started dissolution test": "Test started",
        "Resumed dissolution test": "Test resumed",
        "Completed dissolution test": "Test finished",
        "Aborted dissolution test": "Test aborted",
        "ESP START-TEST": "Test started",
        "ESP END-TEST": "Test finished",
        "Heater on": "Heater started",
        "Heater off": "Heater stopped",
    }
    return mapping.get(a, a)


def _humanize_audit_details(action: str, details: str) -> str:
    """Normalize verbose/internal audit detail text for UI and PDF export."""
    action = str(action or "").strip()
    details = audit_service._details_audit_display(details)
    if not details:
        return details
    # Strip known developer protocol jargon only (not general words like USP/RPM).
    import re
    details = re.sub(
        r"#(?:STOP-PRE-HEAT|STOP-HEAT|PRE-HEAT|PRE-DONE|START-TEST|STOP-TEST|END-TEST|RESUME-TEST|PF-RESUME-TEST|SET-TEMP|AUTO-DROP)[A-Z0-9_,.-]*\*?",
        "",
        details,
        flags=re.I,
    )
    details = re.sub(r"\b(?:ACK|ESP)\b", "", details, flags=re.I)
    details = re.sub(r"\s*\|\s*loaded to ESP\b", "", details, flags=re.I)
    details = re.sub(r"Heater accepted preheat command", "Preheat started", details, flags=re.I)
    details = re.sub(r"Operator cancelled preheat[^.|]*", "Preheat stopped", details, flags=re.I)
    details = re.sub(r"\s{2,}", " ", details).strip(" |")
    if action in ("Power interruption", "Power interruption logout"):
        if "privileged factory session" in details.lower():
            return "Unclean shutdown during factory session"
        m = re.search(r"User\s+([^\s]+)\s+was logged in", details, re.I)
        if m:
            return "Unclean shutdown while {} was logged in".format(m.group(1))
        m2 = re.search(r"Unclean shutdown while\s+([^\s]+)", details, re.I)
        if m2:
            return "Unclean shutdown while {} was logged in".format(m2.group(1))
        if "kiosk-bridge" in details.lower() or "clean shutdown" in details.lower():
            return "Unclean shutdown during active session"
        return details
    if action in ("Reports exported", "Report exported"):
        if details.lower().startswith("exported "):
            return details
        m = re.search(r"\bok=(\d+)", details)
        if m:
            n = int(m.group(1))
            return "Exported {} report{} to USB".format(n, "" if n == 1 else "s")
        return "Exported report(s) to USB"
    if action in ("Print thermal", "Print A4", "Report printed"):
        details = (
            details.replace(" | full data", "")
            .replace("| full data", "")
            .replace(" | inline", "")
            .replace("| inline", "")
            .strip()
        )
        m = re.search(r"report\s+id\s+(\d+)", details, re.I)
        if m:
            return "Report id {}".format(m.group(1))
        if details.lower().startswith("recipe"):
            return details
        return details
    if action == "Report PDF generated":
        m = re.search(r"report\s+id\s+(\d+)", details, re.I)
        if not m:
            m = re.search(r"report\s+(\d+)", details, re.I)
        if m:
            rid = m.group(1)
            if "aborted PDF" in details:
                return "Report id {} | aborted PDF".format(rid)
            pf = re.search(r"\|\s*(PASS|FAIL)\s*\|", details, re.I)
            if pf and "approved PDF" in details:
                return "Report id {} | {} | approved PDF".format(rid, pf.group(1))
            if "approved PDF" in details:
                return "Report id {} | approved PDF".format(rid)
            return "Report id {}".format(rid)
        return "Report PDF saved"
    if action in ("Report aborted", "Report aborted (power loss)", "Report approved", "Test performed", "Quick test performed", "Validation performed"):
        details = re.sub(
            r"\s*\|\s*awaiting approval \(PDF after approval\)",
            " | awaiting approval",
            details,
            flags=re.I,
        )
        return details
    if action == "System date change":
        if details.lower().startswith("changed from"):
            return details
        if re.match(r"^\d{4}-\d{2}-\d{2}T", details):
            return "Set to {}".format(_format_wall_datetime_for_audit(details))
        return _format_wall_datetime_for_audit(details)
    if "/opt/kiosk/" in details or "/media/" in details:
        details = re.sub(
            r"report\s+(\d+)\s*->\s*\S+",
            r"Report id \1",
            details,
            flags=re.I,
        )
        details = re.sub(r"\s*\|\s*dir\s+\S+", "", details, flags=re.I)
    return details


def _audit_entry_should_omit(entry: dict) -> bool:
    """Drop noisy or sensitive rows from operator-facing audit views."""
    action = str(entry.get("action") or "").strip()
    details = str(entry.get("details") or "").strip().lower()
    if action == "Login" and "invalid username" in details:
        return True
    # Pure navigation / screen hop noise — only keep meaningful operator actions.
    if action in (
        "Entered screen",
        "Exited screen",
        "Entered USP validation",
        "Opened Quick Test",
        "Opened Load Recipe",
        "Opened Manage Recipe",
        "Opened Create Recipe",
        "Opened disabled recipes",
    ):
        return True
    # Developer / protocol protocol confirmation rows.
    if action in (
        "ESP START-TEST",
        "ESP END-TEST",
        "ESP PF-RESUME-TEST",
        "ESP recipe uploaded",
    ):
        return True
    if "privileged factory session" in details:
        return True
    if "factory session started" in details or "factory session ended" in details:
        return True
    if "unclean shutdown during factory session" in details:
        return True
    return False


def _prepare_audit_entries_for_display(entries):
    out = []
    for entry in entries or []:
        if _audit_entry_should_omit(entry):
            continue
        row = dict(entry)
        orig_action = row.get("action")
        row["role"] = _display_role_label(row.get("role"))
        row["details"] = _humanize_audit_details(orig_action, row.get("details"))
        row["action"] = _humanize_audit_action(orig_action)
        out.append(row)
    return out


def _build_audit_trail_html(entries, filters, factory):
    """Build a printable A4 audit-trail HTML document.

    Layout: branded header (company/model/serial from factory settings),
    filter summary, then a wide rows-table. Long detail strings wrap. The
    document is rendered to PDF by pdf_generator.render_html_to_pdf, which
    produces an inherently write-protected file.
    """
    factory = factory or {}
    company = _html_escape(factory.get("companyName") or "")
    model = _html_escape(factory.get("modelNo") or "")
    serial = _html_escape(factory.get("serialNo") or "")
    location = _html_escape(factory.get("companyLocation") or factory.get("location") or "")
    instrument_no = _html_escape(factory.get("instrumentId") or "")
    generated_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    def _fmt_ts(ts):
        try:
            ts_int = int(ts)
        except (TypeError, ValueError):
            return _html_escape(ts) if ts else ""
        if ts_int <= 0:
            return ""
        if ts_int > 10 ** 12:
            ts_int = ts_int // 1000
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_int))

    def _split_date_time_cell(raw, timestamp_fallback):
        """Return (date_html, time_html). Splits any 'DATE TIME' string on the first space.

        Accepts the pre-formatted 'dateTime' string from the audit entry (preferred)
        or a numeric timestamp fallback. Either field is HTML-escaped before return.
        Empty inputs yield ('--', '').
        """
        raw_str = ""
        if raw:
            raw_str = str(raw).strip()
        elif timestamp_fallback is not None:
            raw_str = _fmt_ts(timestamp_fallback).strip()
        if not raw_str:
            return ("--", "")
        date_part, time_part = raw_str, ""
        idx = raw_str.find(" ")
        if idx > 0:
            date_part = raw_str[:idx].strip()
            time_part = raw_str[idx + 1:].strip()
        return (_html_escape(date_part), _html_escape(time_part))

    chips = []
    if filters.get("user"):
        chips.append("User = " + _html_escape(filters["user"]))
    if filters.get("role"):
        chips.append("Role = " + _html_escape(filters["role"]))
    if filters.get("action"):
        chips.append("Action = " + _html_escape(filters["action"]))
    if filters.get("from"):
        chips.append("From = " + _fmt_ts(filters["from"]))
    if filters.get("to"):
        chips.append("To = " + _fmt_ts(filters["to"]))
    chips_html = (
        '<div class="chips">' +
        "".join('<span class="chip">' + c + "</span>" for c in chips) +
        "</div>"
    ) if chips else '<div class="chips muted">No filters applied (all entries).</div>'

    if entries:
        rows = []
        for i, e in enumerate(entries, start=1):
            date_part, time_part = _split_date_time_cell(e.get("dateTime"), e.get("timestamp"))
            usr = _html_escape(e.get("user") or "--")
            rol = _html_escape(e.get("role") or "--")
            act = _html_escape(e.get("action") or "")
            det = _html_escape(e.get("details") or "")
            outcome = _html_escape(e.get("outcome") or "")
            rows.append(
                "<tr>"
                "<td class=\"col-sl\">{sl}</td>"
                "<td class=\"col-dt\">"
                  "<span class=\"dt-date\">{d}</span>"
                  "<span class=\"dt-time\">{t}</span>"
                "</td>"
                "<td>{usr}</td>"
                "<td>{rol}</td>"
                "<td>{act}</td>"
                "<td class=\"col-out\">{out}</td>"
                "<td class=\"col-det\">{det}</td>"
                "</tr>".format(sl=i, d=date_part, t=time_part, usr=usr, rol=rol, act=act, out=outcome, det=det)
            )
        rows_html = "".join(rows)
    else:
        rows_html = '<tr><td colspan="7" class="empty">No audit entries match the filters.</td></tr>'

    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>Audit Trail Export</title>'
        '<style>'
        '@page { size: A4 landscape; margin: 10mm 8mm; }'
        'html, body { margin: 0; padding: 0; background:#ffffff; color:#111;'
        '   font-family: "Inter", "Segoe UI", Roboto, Arial, sans-serif; font-size: 9.5pt; }'
        'h1 { font-size: 14pt; margin: 0 0 4px 0; letter-spacing: 0.5px; }'
        'h2 { font-size: 11pt; margin: 0 0 8px 0; color:#444; font-weight: 600; }'
        '.brand { display:flex; justify-content:space-between; align-items:flex-end; '
        '         border-bottom: 2px solid #111; padding-bottom: 6px; margin-bottom: 8px; }'
        '.brand .meta { text-align: right; font-size: 9pt; color:#333; }'
        '.brand .meta div { line-height: 1.35; }'
        '.brand .meta strong { color:#111; }'
        '.chips { margin: 4px 0 8px 0; }'
        '.chip { display:inline-block; padding: 2px 8px; margin-right: 6px; margin-bottom: 4px;'
        '        background:#eef2ff; color:#1e3a8a; border-radius: 12px; font-size: 8.5pt; }'
        '.muted { color:#666; font-style: italic; font-size: 8.5pt; }'
        'table { width:100%; border-collapse: collapse; table-layout: fixed; }'
        'thead th { background:#111827; color:#fff; padding: 6px 6px; text-align: left;'
        '           font-weight:600; font-size: 9pt; border: 1px solid #111827; }'
        'tbody td { border: 1px solid #d1d5db; padding: 5px 6px; vertical-align: top;'
        '           word-wrap: break-word; overflow-wrap: break-word; }'
        'tbody tr:nth-child(even) td { background: #f9fafb; }'
        '.col-sl  { width: 4%; text-align: right; font-variant-numeric: tabular-nums; }'
        '.col-dt  { width: 11%; font-variant-numeric: tabular-nums; line-height: 1.25; }'
        '.col-dt .dt-date { display: block; white-space: nowrap; font-weight: 600; }'
        '.col-dt .dt-time { display: block; white-space: nowrap; font-size: 8.5pt; color: #444; }'
        '.col-out { width: 9%; }'
        '.col-det { width: 36%; }'
        '.empty { text-align: center; padding: 18px 0; color:#666; font-style: italic; }'
        '.footer { margin-top: 10px; font-size: 8pt; color:#555; '
        '          border-top: 1px solid #d1d5db; padding-top: 6px; }'
        '.footer .left  { float: left; }'
        '.footer .right { float: right; }'
        '.footer::after { content: ""; display: block; clear: both; }'
        '</style></head><body>'
        '<div class="brand">'
        '  <div>'
        '    <h1>AUDIT TRAIL EXPORT</h1>'
        '    <h2>' + (company or "Dissolution Tester") + '</h2>'
        '  </div>'
        '  <div class="meta">'
        '    <div><strong>Model:</strong> ' + (model or "--") + '</div>'
        '    <div><strong>Serial:</strong> ' + (serial or "--") + '</div>'
        '    <div><strong>Instrument:</strong> ' + (instrument_no or "--") + '</div>'
        '    <div><strong>Location:</strong> ' + (location or "--") + '</div>'
        '    <div><strong>Generated:</strong> ' + _html_escape(generated_at) + '</div>'
        '    <div><strong>Entries:</strong> ' + str(len(entries)) + '</div>'
        '  </div>'
        '</div>'
        + chips_html +
        '<table>'
        '  <thead><tr>'
        '    <th class="col-sl">#</th>'
        '    <th class="col-dt">Date &amp; Time</th>'
        '    <th>User</th>'
        '    <th>Role</th>'
        '    <th>Action</th>'
        '    <th class="col-out">Outcome</th>'
        '    <th class="col-det">Details</th>'
        '  </tr></thead>'
        '  <tbody>' + rows_html + '</tbody>'
        '</table>'
        '<div class="footer">'
        '  <span class="left">This document is auto-generated and write-protected (PDF).</span>'
        '  <span class="right">' + _html_escape(generated_at) + '</span>'
        '</div>'
        '</body></html>'
    )


def _parse_audit_export_filters(data):
    filters_in = (data or {}).get("filters") or {}
    filters = {}
    if filters_in.get("user"):
        filters["user"] = filters_in.get("user")
    if filters_in.get("role"):
        filters["role"] = filters_in.get("role")
    if filters_in.get("action"):
        filters["action"] = filters_in.get("action")
    for key in ("from", "to"):
        if filters_in.get(key) is not None:
            try:
                filters[key] = int(filters_in.get(key))
            except (TypeError, ValueError):
                pass
    return filters


@app.route("/api/audit/export/stage", methods=["POST"])
def audit_export_stage():
    """Stage filtered audit entries for verified USB export (24h purge tracking)."""
    try:
        audit_gate = _require_session_internal(
            "audit-view",
            "Forbidden. You do not have permission to export audit trails.",
        )
        if audit_gate:
            return audit_gate
        cur = data_service.get_current_user()
        data = request.get_json(force=True, silent=True) or {}
        filters = _parse_audit_export_filters(data)
        entries = audit_service.list_entries(filters)
        entry_ids = [e.get("id") for e in entries if e.get("id") is not None]
        exporter = str((cur or {}).get("username") or (cur or {}).get("name") or "").strip()
        batch = audit_service.stage_audit_export(entry_ids, exporter, "")
        return jsonify({
            "success": True,
            "batchId": batch.get("id"),
            "entryCount": len(entry_ids),
            "entryIds": entry_ids,
        }), 200
    except Exception as e:
        app.logger.exception("Error staging audit export")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/reports/export/stage", methods=["POST"])
def reports_export_stage():
    """Stage report IDs for verified USB export (24h purge tracking)."""
    try:
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        if not _session_has_internal("export-usb"):
            return jsonify({"success": False, "error": "Forbidden. Export to USB is not permitted for this account."}), 403
        data = request.get_json(force=True, silent=True) or {}
        raw_ids = data.get("report_ids", [])
        report_ids = []
        for rid in raw_ids:
            try:
                report_ids.append(int(rid))
            except (TypeError, ValueError):
                continue
        if not report_ids:
            return jsonify({"success": False, "error": "No report IDs provided"}), 400
        exporter = str((cur or {}).get("username") or (cur or {}).get("name") or "").strip()
        batch = data_service.stage_report_export(report_ids, exporter, "")
        return jsonify({
            "success": True,
            "batchId": batch.get("id"),
            "reportCount": len(report_ids),
            "reportIds": report_ids,
        }), 200
    except Exception as e:
        app.logger.exception("Error staging report export")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/audit/export", methods=["POST"])
def export_audit_trails():
    """Export filtered audit entries as a write-protected PDF on the external pendrive.

    Restricted to factory/admin roles. The PDF is the read-only "preview" format that
    replaces the previous JSON dump (which was editable).
    """
    mounted_now = None
    try:
        gate = _require_export_usb_and_verification_json()
        if gate is not None:
            return gate
        audit_gate = _require_session_internal(
            "audit-view",
            "Forbidden. You do not have permission to export audit trails.",
        )
        if audit_gate:
            return audit_gate
        cur = data_service.get_current_user()

        data = request.get_json(force=True, silent=True) or {}
        filters_in = data.get("filters") or {}
        device_path = (data.get("device_path") or "").strip() or None
        export_path = (data.get("export_path") or "").strip() or None

        user = filters_in.get("user")
        filter_role = filters_in.get("role")
        action = filters_in.get("action")
        from_ts = filters_in.get("from")
        to_ts = filters_in.get("to")
        filters = {}
        if user:
            filters["user"] = user
        if filter_role:
            filters["role"] = filter_role
        if action:
            filters["action"] = action
        if from_ts:
            try:
                filters["from"] = int(from_ts)
            except (TypeError, ValueError):
                pass
        if to_ts:
            try:
                filters["to"] = int(to_ts)
            except (TypeError, ValueError):
                pass

        export_dir, err, devices, mounted_now = _resolve_export_destination(device_path, export_path)
        if err == "MULTIPLE_PENDRIVES":
            return jsonify({"success": False, "error": "Multiple pendrives detected. Choose one.", "devices": devices, "code": "MULTIPLE_PENDRIVES"}), 409
        if err:
            return jsonify({"success": False, "error": err, "devices": devices}), 400
        export_dir.mkdir(parents=True, exist_ok=True)

        entries = _prepare_audit_entries_for_display(audit_service.list_entries(filters))
        try:
            factory = data_service.get_factory_settings() or {}
        except Exception:
            factory = {}
        html = _build_audit_trail_html(entries, filters, factory)
        timestamp = time.strftime("%Y-%m-%d_%H%M%S", time.localtime())
        out_path = export_dir / "audit_trail_{}.pdf".format(timestamp)
        pdf_generator.render_html_to_pdf(html, out_path)
        # Make the file read-only on the filesystem if the target FS supports it.
        # vfat ignores chmod, but ext4 / exfat-utils etc. will keep it.
        try:
            os.chmod(out_path, 0o444)
        except OSError:
            pass

        unmount_detail = None
        if mounted_now and not export_path:
            power_off = bool(data.get("power_off") or False)
            unmount_detail = usb_export.sync_and_unmount_pendrive(mounted_now, power_off=power_off)

        batch_id = (data.get("batch_id") or data.get("batchId") or "").strip()
        if batch_id:
            audit_service.confirm_audit_export_batch(batch_id, str(out_path))
            _audit(
                cur.get("username") or cur.get("name"),
                cur.get("role"),
                "Audit export cycle started",
                "exporter={} | entries={} | batch={}".format(
                    cur.get("username") or cur.get("name"), len(entries), batch_id
                ),
            )
        _audit(
            cur.get("username") or cur.get("name"),
            cur.get("role"),
            "Audit trail exported",
            "pdf {} | entries {}".format(out_path, len(entries)),
        )
        return jsonify({
            "success": True,
            "path": str(out_path),
            "export_directory": str(export_dir),
            "format": "pdf",
            "entries": len(entries),
            "unmount_detail": unmount_detail,
            "batchId": batch_id or None,
            "retentionNote": "Exported audit rows will be purged from the device 24 hours after successful export.",
        }), 200
    except Exception as e:
        if mounted_now:
            try:
                usb_export.sync_and_unmount_pendrive(mounted_now, power_off=False)
            except Exception:
                pass
        app.logger.exception("Error exporting audit trails")
        return jsonify({"success": False, "error": _friendly_export_error(e)}), 500


# =================== CALCULATE ==========================


@app.route("/api/calculate/recipe-validate", methods=["POST"])
def validate_recipe_endpoint():
    try:
        gate = _require_any_session_internal(
            ["recipe-manage", "recipe-test", "quick-test"],
            "Forbidden. You do not have permission to manage recipes.",
        )
        if gate:
            return gate
        recipe_data = request.get_json(force=True, silent=True) or {}
        result = calculation_service.validate_recipe(recipe_data)
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error validating recipe")
        return jsonify({"error": str(e)}), 500

    
# =================== REPORTS PREVIEW / EXPORT ==========================


@app.route("/api/reports/<int:report_id>/preview", methods=["GET"])
def get_report_preview(report_id):
    try:
        err = _require_auth()
        if err:
            return err
        data_service.refresh_current_user_from_member()
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"error": "Report not found"}), 404
        # Operators must open their own pending abort/complete preview for approval gate
        # even without reports-view (test-run finish/abort path).
        if not _session_has_internal("reports-view"):
            op = _report_operated_by_username(report)
            cur = data_service.get_current_user() or {}
            cur_u = _norm_username(cur.get("username"))
            pending = str(report.get("reportApprovalStatus") or "").strip().lower() == "pending"
            if not (pending and op and cur_u and cur_u == op):
                return jsonify({"error": "Forbidden. You do not have permission to view reports."}), 403
        rtype = (report.get("type") or "").strip().lower() or "report"
        rname = ""
        try:
            recipe = report.get("recipe") or {}
            td = report.get("testData") or {}
            rname = (
                recipe.get("productName")
                or recipe.get("name")
                or td.get("productName")
                or (td.get("recipe") or {}).get("productName")
                or ""
            )
        except Exception:
            rname = ""
        detail = "Report id {}".format(report_id)
        if rname:
            detail = "{} | {}".format(detail, rname)
        if rtype and rtype != "report":
            detail = "{} | {}".format(detail, rtype)
        # Approval-lock poll and silent PDF helpers pass audit=0 to avoid spam.
        audit_flag = str(request.args.get("audit", "1")).strip().lower()
        if audit_flag not in ("0", "false", "no", "off"):
            _audit(None, None, "Report opened", detail)
        preview_data = report_service.get_report_preview_data(report)
        return jsonify({"preview": preview_data}), 200
    except Exception as e:
        app.logger.exception("Error getting report preview")
        return jsonify({"error": str(e)}), 500


@app.route("/api/usb/list", methods=["GET"])
def list_usb_pendrives():
    """List external pendrives suitable for export (excludes OS root + internal USB)."""
    try:
        gate = _require_session_internal("export-usb", "Forbidden. Export to USB is not permitted for this account.")
        if gate:
            return gate
        devices = usb_export.list_external_pendrives()
        return jsonify({"success": True, "devices": devices}), 200
    except Exception as e:
        app.logger.exception("Error listing USB devices")
        return jsonify({"success": False, "error": str(e), "devices": []}), 500


def _report_pdf_path(report_id):
    return REPORTS_DIR / "report_{}.pdf".format(int(report_id))


def _report_pdf_status_allowed(report: dict) -> bool:
    """PDF files are written only for approved or aborted test/validation reports."""
    if not report or not _report_requires_approval(report):
        return True
    st = str(report.get("reportApprovalStatus") or "").strip().lower()
    if st in ("approved", "aborted"):
        return True
    # Dissolution may leave approval pending after abort; run status is authoritative.
    run_st = str(report.get("status") or "").strip().lower()
    return run_st == "aborted"


def _remove_report_pdf_file(report_id: int) -> None:
    try:
        path = _report_pdf_path(report_id)
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _generate_report_pdf_file(report_id: int, write_audit: bool = True) -> bool:
    """Render report PDF from A4 plain-text layout (same as dot-matrix print). Overwrites any existing file."""
    report = data_service.get_report(report_id)
    if not report:
        return False
    if not _report_pdf_status_allowed(report):
        _remove_report_pdf_file(report_id)
        return False
    try:
        # CFR 21: always use server A4 text formatter (====, ----, ****), never UI preview HTML.
        html = report_service.build_report_pdf_html(report)
        out_path = _report_pdf_path(report_id)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_generator.render_html_to_pdf(html, out_path)
        ok = out_path.exists() and out_path.stat().st_size > 0
        if ok and write_audit:
            _audit_report_pdf_generated(report_id, report)
        return ok
    except Exception:
        app.logger.exception("Report PDF generation failed for id %s", report_id)
        return False


def _friendly_export_error(exc_or_msg):
    """Translate any internal export failure into a single short user-facing message.

    The audit/reports export pipeline touches Chromium, udisks2, polkit, vfat/exFAT,
    and the kernel block layer. Their raw messages (dbus warnings, polkit codes,
    SCSI I/O errors, FAT short-name issues, ...) are useless to operators. Almost
    every recoverable failure on this hardware is resolved by re-formatting the
    pendrive cleanly, so we surface a single instruction.
    """
    text = (str(exc_or_msg) if exc_or_msg is not None else "").lower()
    if "no external pendrive" in text or "not detected" in text:
        return "No external pendrive detected. Please connect a USB pendrive and try again."
    if "multiple pendrives" in text:
        return "Multiple pendrives detected. Please disconnect extras and try again."
    if "could not mount" in text or "mount failed" in text or "not authorized" in text:
        return "Could not access the pendrive. Reconnect it and try again."
    if "no space left" in text or "disk full" in text:
        return "Pendrive is full. Free space or use a different pendrive."
    return "Failed to export. Please format the pendrive (FAT32 or exFAT) and try again."


@app.route("/api/reports/<int:report_id>/pdf", methods=["POST"])
def save_report_pdf(report_id):
    """Render report PDF from A4 plain-text layout (same as dot-matrix print).

    Body is optional (legacy ``html`` field is ignored).
    """
    try:
        gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to view reports.")
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"success": False, "error": "Report not found"}), 404
        if not _report_pdf_status_allowed(report):
            return jsonify({
                "success": False,
                "error": "PDF is available only after the report is approved or marked aborted.",
            }), 403
        body = request.get_json(force=True, silent=True) or {}
        # Silent regenerations (client post-approve refresh) must not re-audit.
        write_audit = True
        if str(body.get("audit", "1")).strip().lower() in ("0", "false", "no", "off"):
            write_audit = False
        if not _generate_report_pdf_file(report_id, write_audit=write_audit):
            return jsonify({"success": False, "error": "PDF generation failed"}), 500
        out_path = _report_pdf_path(report_id)
        return jsonify({"success": True, "path": str(out_path), "size_bytes": out_path.stat().st_size}), 200
    except Exception as e:
        app.logger.exception("Error rendering report PDF")
        return jsonify({"success": False, "error": str(e)}), 500


def _resolve_export_destination(device_path, requested_export_path):
    """Pick the destination directory on the external pendrive.

    Returns (pathlib.Path | None, error_str, devices_list, mounted_now_device_path | None).
    The caller may unmount mounted_now_device_path after writing.
    """
    if requested_export_path:
        # Caller forced a path (typically used by dev). No mount magic.
        return pathlib.Path(requested_export_path), None, [], None
    devices = usb_export.list_external_pendrives()
    if not devices:
        return None, "No external pendrive detected. Please connect a USB pendrive and try again.", [], None
    if device_path:
        match = next((d for d in devices if d.get("path") == device_path), None)
        if not match:
            return None, "Selected pendrive '{}' is no longer connected.".format(device_path), devices, None
        chosen = match
    elif len(devices) == 1:
        chosen = devices[0]
    else:
        return None, "MULTIPLE_PENDRIVES", devices, None
    mounted_now = None
    if not chosen.get("mounted") or not chosen.get("mountpoint"):
        mount_res = usb_export.ensure_pendrive_mounted(chosen["path"])
        if not mount_res.get("ok"):
            return None, "Could not mount {}: {}".format(chosen["path"], mount_res.get("error") or "unknown"), devices, None
        chosen["mountpoint"] = mount_res.get("mountpoint")
        if not mount_res.get("already_mounted"):
            mounted_now = chosen["path"]
    mountpoint = chosen.get("mountpoint")
    if not mountpoint:
        return None, "Pendrive {} reported no mountpoint.".format(chosen.get("path")), devices, mounted_now
    subfolder_rel = usb_export.export_subfolder_name(EXPORT_SUBFOLDER)
    export_dir = pathlib.Path(mountpoint) / subfolder_rel
    return export_dir, None, devices, mounted_now


@app.route("/api/reports/export", methods=["POST"])
def export_reports():
    """Export selected reports (PDFs) to the connected external pendrive.

    Body:
      report_ids:        [int, ...]                       (required)
      device_path:       "/dev/sdb1"                      (optional; required if multiple pendrives)
      export_path:       "/abs/path"                      (optional; override mount detection for dev)

    PDFs are generated server-side from the A4 plain-text layout (same as dot-matrix print).

    Returns 409 with `devices` list when multiple pendrives are connected and none chosen.
    """
    mounted_now = None
    try:
        data = request.get_json(force=True, silent=True) or {}
        raw_ids = data.get("report_ids", [])
        report_ids = []
        for rid in raw_ids:
            try:
                report_ids.append(int(rid))
            except (TypeError, ValueError):
                continue
        if not report_ids:
            return jsonify({"success": False, "error": "No report IDs provided"}), 400
        gate = _require_export_usb_and_verification_json()
        if gate is not None:
            return gate
        batch_id = str(data.get("batch_id") or data.get("batchId") or "").strip()
        device_path = (data.get("device_path") or "").strip() or None
        requested_export_path = (data.get("export_path") or "").strip() or None

        # Regenerate PDFs from A4 plain-text layout (same as dot-matrix print).
        generated = []
        missing = []
        for rid in report_ids:
            report = data_service.get_report(rid) or {}
            if _report_requires_approval(report):
                st = str(report.get("reportApprovalStatus") or "").strip().lower()
                if st == "pending":
                    missing.append(rid)
                    continue
            if _generate_report_pdf_file(rid):
                generated.append(rid)
            else:
                missing.append(rid)
        if missing:
            return jsonify({
                "success": False,
                "error": (
                    "PDF unavailable for report(s): {}. Approve the report first, "
                    "or ensure aborted reports were saved correctly."
                ).format(", ".join(str(i) for i in missing)),
                "missing_pdfs": missing,
            }), 400

        export_dir, err, devices, mounted_now = _resolve_export_destination(device_path, requested_export_path)
        if err == "MULTIPLE_PENDRIVES":
            return jsonify({"success": False, "error": "Multiple pendrives detected. Choose one.", "devices": devices, "code": "MULTIPLE_PENDRIVES"}), 409
        if err:
            return jsonify({"success": False, "error": err, "devices": devices}), 400

        for rid in report_ids:
            blocked = _check_report_approved_for_print_export(report_id=rid)
            if blocked is not None:
                return blocked

        export_dir.mkdir(parents=True, exist_ok=True)

        exported_files = []
        failed = []
        for rid in report_ids:
            src = _report_pdf_path(rid)
            if not src.exists():
                failed.append({"id": rid, "error": "PDF missing"})
                continue
            report = data_service.get_report(rid) or {}
            recipe = report.get("recipe") if isinstance(report.get("recipe"), dict) else {}
            product = (recipe.get("productName") or report.get("name") or "report")
            safe_name = "".join(c for c in str(product) if c.isalnum() or c in "-_") or "report"
            ts_raw = str(report.get("createdAt") or "")
            safe_ts = "".join(c for c in ts_raw if c.isalnum() or c in "-_.T") or "ts"
            dest = export_dir / "{}_{}_{}.pdf".format(safe_name, rid, safe_ts)
            try:
                with open(src, "rb") as fin, open(dest, "wb") as fout:
                    while True:
                        chunk = fin.read(1024 * 1024)
                        if not chunk:
                            break
                        fout.write(chunk)
                exported_files.append(str(dest))
            except Exception as e:
                failed.append({"id": rid, "error": str(e)})

        # Best-effort sync + unmount (only if we mounted it here).
        # Default is power_off=False so repeat exports don't require re-plugging.
        unmount_detail = None
        if mounted_now and not requested_export_path:
            power_off = bool(data.get("power_off") or False)
            unmount_detail = usb_export.sync_and_unmount_pendrive(mounted_now, power_off=power_off)

        ok_count = len(exported_files)
        _audit(
            None, None,
            "Report exported",
            "Exported {} report{} to USB".format(
                ok_count, "" if ok_count == 1 else "s"
            ),
        )
        if batch_id and exported_files and not failed:
            data_service.confirm_report_export_batch(batch_id)
        return jsonify({
            "success": (len(failed) == 0),
            "count": len(exported_files),
            "exported_files": exported_files,
            "failed": failed,
            "export_directory": str(export_dir),
            "generated_pdfs_now": generated,
            "unmount_detail": unmount_detail,
            "device_path": device_path or (devices[0]["path"] if len(devices) == 1 else None),
            "batchId": batch_id or None,
        }), 200
    except Exception as e:
        if mounted_now:
            try:
                usb_export.sync_and_unmount_pendrive(mounted_now, power_off=False)
            except Exception:
                pass
        app.logger.exception("Error exporting reports")
        return jsonify({"success": False, "error": _friendly_export_error(e)}), 500


@app.route("/api/reports/export/stream", methods=["POST"])
def export_reports_stream():
    """NDJSON progress stream for bulk report export.

    Emits one JSON object per line. Events:
      {event:"start", total:N}
      {event:"stage", stage:"detect-usb"|"mount"|"copying"|"unmount", percent:int}
      {event:"report", current:i, total:N, percent:int, id:<rid>, status:"generating"|"copied"|"failed"}
      {event:"done", ok:bool, count:int, failed:[...], export_directory:str, percent:100}
      {event:"error", message:str}

    Why streaming: lets the UI show a real progress bar with percentage as each
    report PDF is rendered + copied, instead of a static spinner.
    """
    data = request.get_json(force=True, silent=True) or {}
    batch_id = (data.get("batch_id") or data.get("batchId") or "").strip()
    raw_ids = data.get("report_ids", [])
    report_ids = []
    for rid in raw_ids:
        try:
            report_ids.append(int(rid))
        except (TypeError, ValueError):
            continue
    if not report_ids:
        return jsonify({"success": False, "error": "No report IDs provided"}), 400
    device_path = (data.get("device_path") or "").strip() or None
    requested_export_path = (data.get("export_path") or "").strip() or None
    power_off = bool(data.get("power_off") or False)

    gate = _require_export_usb_and_verification_json()
    if gate is not None:
        return gate
    for rid in report_ids:
        blocked = _check_report_approved_for_print_export(report_id=rid)
        if blocked is not None:
            return blocked

    def _emit(obj):
        return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")

    def gen():
        total = len(report_ids)
        # Budget allocation (sums to 100):
        #   3% detect-usb, 7% mount, 80% per-report PDF + copy, 8% sync+unmount, 2% done
        gen_copy_budget = 80.0
        per_report_pct = (gen_copy_budget / total) if total else 0.0
        accumulated = 10.0  # after detect + mount stages
        mounted_now = None
        result = {
            "ok": False,
            "count": 0,
            "exported_files": [],
            "failed": [],
            "export_directory": None,
            "device_path": None,
        }
        try:
            yield _emit({"event": "start", "total": total, "percent": 0})

            yield _emit({"event": "stage", "stage": "detect-usb", "percent": 3,
                         "message": "Detecting external pendrive..."})

            export_dir, err, devices, mounted_now = _resolve_export_destination(device_path, requested_export_path)
            if err == "MULTIPLE_PENDRIVES":
                yield _emit({"event": "error", "code": "MULTIPLE_PENDRIVES",
                             "message": "Multiple pendrives detected. Choose one.",
                             "devices": devices})
                return
            if err:
                yield _emit({"event": "error", "message": _friendly_export_error(err), "devices": devices})
                return
            result["export_directory"] = str(export_dir)
            result["device_path"] = device_path or (devices[0]["path"] if devices and len(devices) == 1 else None)

            yield _emit({"event": "stage", "stage": "mount", "percent": 10,
                         "message": "Mounted pendrive. Preparing files..."})

            try:
                export_dir.mkdir(parents=True, exist_ok=True)
            except OSError as oe:
                yield _emit({"event": "error", "message": _friendly_export_error(oe)})
                return

            for i, rid in enumerate(report_ids, start=1):
                this_progress_at = accumulated + per_report_pct * (i - 1)
                next_progress_at = accumulated + per_report_pct * i
                report = data_service.get_report(rid) or {}
                if _report_requires_approval(report):
                    st = str(report.get("reportApprovalStatus") or "").strip().lower()
                    if st == "pending":
                        result["failed"].append({"id": rid, "reason": "pending"})
                        yield _emit({"event": "report", "current": i, "total": total,
                                     "percent": int(next_progress_at), "id": rid,
                                     "status": "failed"})
                        continue
                # 1) Regenerate PDF from A4 plain-text layout (same as dot-matrix print).
                pdf_src = _report_pdf_path(rid)
                yield _emit({"event": "report", "current": i, "total": total,
                             "percent": int(this_progress_at + per_report_pct * 0.3), "id": rid,
                             "status": "generating",
                             "message": "Generating PDF for report {} of {}...".format(i, total)})
                if not _generate_report_pdf_file(rid):
                    result["failed"].append({"id": rid, "reason": "render"})
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "failed"})
                    continue

                # 2) Copy to pendrive destination.
                recipe = report.get("recipe") if isinstance(report.get("recipe"), dict) else {}
                product = recipe.get("productName") or report.get("name") or "report"
                safe_name = "".join(c for c in str(product) if c.isalnum() or c in "-_") or "report"
                ts_raw = str(report.get("createdAt") or "")
                safe_ts = "".join(c for c in ts_raw if c.isalnum() or c in "-_.T") or "ts"
                dest = export_dir / "{}_{}_{}.pdf".format(safe_name, rid, safe_ts)
                yield _emit({"event": "report", "current": i, "total": total,
                             "percent": int(this_progress_at + per_report_pct * 0.7), "id": rid,
                             "status": "copying",
                             "message": "Writing report {} of {} to pendrive...".format(i, total)})
                try:
                    pdf_generator._copy_to_destination(pdf_src, dest)  # robust chunked copy
                    result["exported_files"].append(str(dest))
                    result["count"] += 1
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "copied", "file": str(dest)})
                except Exception as e:
                    app.logger.warning("[EXPORT-STREAM] Copy failed for %s: %s", rid, e)
                    result["failed"].append({"id": rid, "reason": "copy"})
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "failed"})

            yield _emit({"event": "stage", "stage": "unmount", "percent": 95,
                         "message": "Syncing and unmounting pendrive..."})
            unmount_detail = None
            if mounted_now and not requested_export_path:
                unmount_detail = usb_export.sync_and_unmount_pendrive(mounted_now, power_off=power_off)
                mounted_now = None

            ok_count = result["count"]
            _audit(
                None, None,
                "Report exported",
                "Exported {} report{} to USB".format(
                    ok_count, "" if ok_count == 1 else "s"
                ),
            )

            result["ok"] = (len(result["failed"]) == 0 and result["count"] > 0)
            if batch_id and result["ok"]:
                data_service.confirm_report_export_batch(batch_id)
            yield _emit({
                "event": "done",
                "percent": 100,
                "ok": result["ok"],
                "count": result["count"],
                "failed": result["failed"],
                "exported_files": result["exported_files"],
                "export_directory": result["export_directory"],
                "device_path": result["device_path"],
                "unmount_detail": unmount_detail,
                "batchId": batch_id or None,
            })
        except Exception as e:
            app.logger.exception("[EXPORT-STREAM] Unexpected failure")
            try:
                yield _emit({"event": "error", "message": _friendly_export_error(e)})
            except Exception:
                pass
        finally:
            # Best-effort unmount on early exit.
            if mounted_now and not requested_export_path:
                try:
                    usb_export.sync_and_unmount_pendrive(mounted_now, power_off=False)
                except Exception:
                    pass

    return Response(stream_with_context(gen()), mimetype="application/x-ndjson")



def _load_report_data_for_print(report_id, report_data_fallback=None):
    """Load full saved report (including testData) for printing."""
    if report_id is not None:
        stored = data_service.get_report(int(report_id))
        if stored:
            return report_service.enrich_report_context(dict(stored))
    if report_data_fallback:
        rd = dict(report_data_fallback)
        if not rd.get("factorySettings"):
            try:
                rd["factorySettings"] = report_service.enrich_factory_settings(
                    data_service.get_factory_settings() or {}
                )
            except Exception:
                pass
        return report_service.enrich_report_context(rd)
    return None

# =================== PRINT ==========================


@app.route("/api/print/a4", methods=["POST"])
def print_a4():
    try:
        data = request.get_json(force=True, silent=True) or {}
        if data.get("type") == "recipe" and data.get("recipe_data"):
            gate = _require_any_session_internal(
                ["recipe-list", "recipe-edit", "reports-view"],
                "Forbidden. You do not have permission to print recipes.",
            )
            if gate:
                return gate
        else:
            gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to print reports.")
            if gate:
                return gate
        if data.get("type") == "recipe" and data.get("recipe_data"):
            recipe_data = dict(data["recipe_data"])
            if not recipe_data.get("factorySettings"):
                try:
                    recipe_data["factorySettings"] = report_service.enrich_factory_settings(
                        data_service.get_factory_settings() or {}
                    )
                except Exception:
                    pass
            result = print_service.print_recipe_a4(recipe_data)
            rname = recipe_data.get("productName") or recipe_data.get("name") or ""
            _audit(None, None, "Report printed", "Recipe | {}".format(rname or "—"))
            return jsonify(result), 200
        report_data = data.get("report_data", {}) or {}
        report_id = report_data.get("id")
        if report_id is not None:
            blocked = _check_report_approved_for_print_export(report_id=report_id)
            if blocked is not None:
                return blocked
            loaded = _load_report_data_for_print(report_id, report_data)
            if loaded:
                report_data = loaded
                try:
                    print_service.save_report_text_files(report_data, int(report_id), REPORTS_DIR)
                except Exception:
                    pass
                result = print_service.print_a4_report(report_data)
                if result.get("success"):
                    _audit(None, None, "Report printed", "Report id {}".format(report_id))
                return jsonify(result), 200 if result.get("success") else 500
        blocked = _check_report_approved_for_print_export(report_data=report_data)
        if blocked is not None:
            return blocked
        if not report_data.get("factorySettings"):
            try:
                report_data = dict(report_data)
                report_data["factorySettings"] = report_service.enrich_factory_settings(
                    data_service.get_factory_settings() or {}
                )
            except Exception:
                pass
        report_data = report_service.enrich_report_context(dict(report_data))
        result = print_service.print_a4_report(report_data)
        rid = report_data.get("id")
        _audit(
            None,
            None,
            "Report printed",
            "Report id {}".format(rid if rid is not None else "—"),
        )
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error printing A4")
        return jsonify({"error": str(e)}), 500


@app.route("/api/print/thermal", methods=["POST"])
def print_thermal():
    """Thermal printer removed — AMA3 is reserved for Dissolution temp ESP."""
    return jsonify({
        "success": False,
        "error": "Thermal printer is not available on Dissolution Tester",
    }), 410


@app.route("/api/print/status", methods=["GET"])
def print_status():
    try:
        printer_type = request.args.get("type", "a4")
        if str(printer_type).strip().lower() == "thermal":
            return jsonify({
                "ok": False,
                "available": False,
                "error": "Thermal printer is not available on Dissolution Tester",
            }), 200
        status = print_service.check_printer_status(printer_type)
        return jsonify(status), 200
    except Exception as e:
        app.logger.exception("Error checking printer status")
        return jsonify({"error": str(e)}), 500


# =================== HARDWARE ==========================


@app.route("/api/hardware/stream", methods=["GET"])
def hardware_stream():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu", "cleaning-cycle", "heater-control", "shaft-control"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    return hardware_service.start_sse_stream()


@app.route("/api/hardware/log", methods=["GET"])
def hardware_log_read():
    """Return tail of ESP↔Pi communication log for mapping / debug.

    Query: channel=1|cmd (UART-1 command) or channel=2|temp (UART-2 temperature).
    """
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu", "cleaning-cycle", "heater-control", "shaft-control"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    try:
        max_lines = int(request.args.get("lines", 500))
    except (TypeError, ValueError):
        max_lines = 500
    channel = request.args.get("channel") or request.args.get("uart") or "1"
    return jsonify(hardware_service.get_uart_log_tail(max_lines=max_lines, channel=channel))


@app.route("/api/hardware/log/reset", methods=["POST"])
def hardware_log_reset():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu", "cleaning-cycle", "heater-control", "shaft-control"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    body = request.get_json(silent=True) or {}
    channel = body.get("channel") or request.args.get("channel") or "all"
    result = hardware_service.reset_uart_log(reason="ui_refresh", channel=channel)
    code = 200 if result.get("ok") else 500
    return jsonify(result), code


@app.route("/api/hardware/command", methods=["POST"])
def hardware_command():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu", "cleaning-cycle", "heater-control", "shaft-control"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    data = request.get_json(force=True, silent=True) or {}
    cmd = data.get("command", "")
    if not cmd:
        return jsonify({"error": "No command provided"}), 400
    result = hardware_service.send_command(cmd)
    c = str(cmd).strip()
    if len(c) > 120:
        c = c[:117] + "…"
    return jsonify(result)


@app.route("/api/hardware/status", methods=["GET"])
def hardware_status():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu", "cleaning-cycle", "heater-control", "shaft-control"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    result = hardware_service.cmd_status()
    return jsonify(result)


@app.route("/api/hardware/calibrate/tare", methods=["POST"])
def calibrate_tare():
    return jsonify({"ok": False, "error": "Tare command is not supported by current ESP firmware"}), 400




@app.route("/api/hardware/friability/start", methods=["POST"])
@app.route("/api/hardware/friability/pause", methods=["POST"])
@app.route("/api/hardware/friability/resume", methods=["POST"])
@app.route("/api/hardware/friability/live", methods=["GET"])
@app.route("/api/hardware/friability/stop", methods=["POST"])
@app.route("/api/hardware/friability/initialise", methods=["POST"])
@app.route("/api/hardware/friability/initialize", methods=["POST"])
@app.route("/api/hardware/friability/dispense", methods=["POST"])
def friability_disabled():
    return jsonify({"ok": False, "error": "Friability hardware is not part of Dissolution Tester"}), 410


@app.route("/api/hardware/temperature/live", methods=["GET"])
def temperature_live():
    """Prefer Dissolution UART-2 live temps; fall back to legacy hardware_service."""
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    try:
        live = disso_temp_hardware.get_live()
        return jsonify({"ok": True, "data": live, "bath": live.get("bath"), "external": live.get("external"), "vessels": live.get("vessels")}), 200
    except Exception:
        state = hardware_service.cmd_get_temperatures()
        return jsonify(state), (200 if state.get("ok") else 400)


@app.route("/api/hardware/validation/load/start", methods=["POST"])
def validation_load_start():
    """Deprecated — friability validation not part of Dissolution."""
    return jsonify({"ok": False, "error": "Not part of Dissolution Tester"}), 410


@app.route("/api/hardware/validation/load/stop", methods=["POST"])
def validation_load_stop():
    """Deprecated — friability validation not part of Dissolution."""
    return jsonify({"ok": False, "error": "Not part of Dissolution Tester"}), 410


@app.route("/api/hardware/validation/rpm", methods=["GET"])
def validation_current_rpm():
    """Deprecated — RPM is derived from rotation timing on the client."""
    gate = _require_session_internal("validation-test", "Forbidden. You do not have permission to run validation.")
    if gate:
        return gate
    return jsonify({"ok": True, "rpm": None, "deprecated": True}), 200


@app.route("/api/hardware/adapter/check", methods=["POST"])
def hardware_check_adapter():
    """Deprecated — Friability has no adapter pre-check."""
    gate = _require_any_session_internal(
        ["validation-test", "quick-test", "recipe-test"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    return jsonify({"ok": False, "error": "adapter_check_not_supported", "deprecated": True}), 410


@app.route("/api/hardware/tap/start", methods=["POST"])
def hardware_tap_start():
    """Deprecated — Tap Density commands are not used on the Friability kiosk."""
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run tests.",
    )
    if gate:
        return gate
    return jsonify({"ok": False, "error": "tap_commands_not_supported", "deprecated": True}), 410


@app.route("/api/hardware/tap/stop", methods=["POST"])
def hardware_tap_stop():
    """Deprecated — use /api/hardware/friability/stop."""
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run tests.",
    )
    if gate:
        return gate
    return jsonify(hardware_service.cmd_stop_friability())


# =================== BIOMETRIC ==========================


@app.route("/api/biometric/status", methods=["GET"])
def biometric_status():
    try:
        if not _is_biometric_enabled():
            return jsonify({"ok": False, "error": "Biometric disabled by factory settings"}), 403
        result = biometric_service.status()
        return jsonify(result), 200 if result.get("ok") else 500
    except Exception as e:
        app.logger.exception("Error checking biometric status")
        return jsonify({"ok": False, "error": str(e)}), 500


def _require_biometric_enroll_permission(username: str, allow_missing: bool = False):
    """Admin or profile management may enroll another active member. Never self. Never Factory."""
    err = _require_auth()
    if err:
        return err
    data_service.refresh_current_user_from_member()
    cur = data_service.get_current_user() or {}
    cur_un = str(cur.get("username") or "").strip()
    cur_role = str(cur.get("role") or "").strip().lower()
    target = str(username or "").strip()
    if not target:
        return jsonify({"ok": False, "error": "username is required"}), 400
    # Reject Factory before resolve_enroll_target / link_factory_biometric.
    if target.upper() == data_service.FACTORY_USERNAME.upper():
        return jsonify({"ok": False, "error": "Factory cannot be enrolled."}), 403
    is_factory_actor = (
        cur_un.upper() == data_service.FACTORY_USERNAME.upper() or cur_role == "factory"
    )
    if is_factory_actor:
        return jsonify({"ok": False, "error": "Factory cannot enroll fingerprints."}), 403
    can_manage = cur_role == "admin" or _session_has_internal("user-manage")
    if not can_manage:
        return jsonify({"ok": False, "error": "Only an Admin or a profile manager can register a fingerprint for another member."}), 403
    if cur_un.lower() == target.lower():
        return jsonify({"ok": False, "error": "You cannot register your own fingerprint."}), 403
    member = data_service.get_member_by_username(target)
    if not member:
        if allow_missing:
            return None
        return jsonify({"ok": False, "error": "Member not found for the provided username"}), 404
    status = str(member.get("status") or "active").strip().lower()
    req_payload = request.get_json(silent=True) or {}
    enable_pending = bool(
        isinstance(req_payload, dict)
        and (req_payload.get("enablePending") or req_payload.get("allowDisabled") or req_payload.get("enableFlow"))
    )
    if status != "active" and not (enable_pending and status == "disabled"):
        return jsonify({"ok": False, "error": "Member account is not active"}), 403
    return None


def _link_fingerprint_after_enroll(member: dict, template_id: int, before_member: dict, username: str) -> dict:
    """Persist new template for member or Factory; clear prior owner if needed; delete old sensor template."""
    previous_owner = data_service.get_member_by_fingerprint_template(template_id)
    if previous_owner and previous_owner.get("id") != member.get("id"):
        prev_un = str(previous_owner.get("username") or "")
        if prev_un.upper() != str(username or "").strip().upper():
            data_service.clear_biometric_link_for_record(previous_owner)

    if str(username or "").strip().upper() == data_service.FACTORY_USERNAME.upper():
        raise ValueError("Factory cannot be enrolled.")
    member["fingerprintTemplateId"] = template_id
    member["biometricEnrollmentStatus"] = "enrolled"
    member["biometricEnrolledAt"] = int(time.time())
    member["biometricEnabled"] = True
    data_service.save_member(member)
    linked = data_service.get_member(member.get("id")) or member

    _delete_previous_biometric_template_after_replace(before_member, template_id, username)
    return linked


def _delete_previous_biometric_template_after_replace(before_member: dict, new_template_id: int, username: str) -> None:
    """After a successful new enroll, delete the member's previous sensor template (if different)."""
    try:
        old_raw = (before_member or {}).get("fingerprintTemplateId")
        if old_raw is None or old_raw == "":
            return
        old_tid = int(old_raw)
    except (TypeError, ValueError):
        return
    if old_tid <= 0 or old_tid == int(new_template_id or 0):
        return
    deleted = biometric_service.delete_template(old_tid)
    ok = bool(deleted.get("ok"))
    _audit_event(
        action="Biometric template delete",
        outcome="success" if ok else "failed",
        entity_type="member",
        entity_id=(before_member or {}).get("id"),
        entity_name=username,
        details=(
            "Previous template {} replaced after successful re-enroll (new {})".format(old_tid, new_template_id)
            if ok
            else (deleted.get("error") or "Failed to delete previous fingerprint template from sensor")
        ),
        target_user=username,
        before=before_member,
        extra={"oldTemplateId": old_tid, "newTemplateId": new_template_id},
    )


@app.route("/api/biometric/enroll", methods=["POST"])
def biometric_enroll():
    try:
        if not _is_biometric_enabled():
            return jsonify({"ok": False, "error": "Biometric enrollment is disabled by Factory Settings."}), 403
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        if not username:
            return jsonify({"ok": False, "error": "username is required"}), 400
        gate = _require_biometric_enroll_permission(username)
        if gate:
            return gate
        member = data_service.resolve_enroll_target(username)
        if not member:
            _audit_event(action="Biometric enroll", outcome="failed", entity_type="member", entity_name=username, details="Member not found for provided username", target_user=username)
            return jsonify({"ok": False, "error": "Member not found for the provided username"}), 404
        before_member = dict(member)
        status = str(member.get("status") or "active").strip().lower()
        enable_pending = bool(isinstance(payload, dict) and (payload.get("enablePending") or payload.get("allowDisabled") or payload.get("enableFlow")))
        if status != "active" and not (enable_pending and status == "disabled"):
            _audit_event(action="Biometric enroll", outcome="denied", entity_type="member", entity_id=member.get("id"), entity_name=username, details="Member account is not active", target_user=username, before=before_member)
            return jsonify({"ok": False, "error": "Member account is not active"}), 403
        template_id_raw = payload.get("templateId")
        if template_id_raw is None:
            template_id = data_service.get_next_fingerprint_template_id()
        else:
            template_id = int(template_id_raw)
        timeout_sec = float(payload.get("captureTimeoutSec") or BIOMETRIC_ENROLL_TIMEOUT_SEC)
        enrolled = biometric_service.enroll(template_id, capture_timeout_sec=timeout_sec)
        if not enrolled.get("ok"):
            _audit_event(action="Biometric enroll", outcome="failed", entity_type="member", entity_id=member.get("id"), entity_name=username, details=enrolled.get("error") or "Unknown error", target_user=username, before=before_member, extra={"templateId": template_id})
            return jsonify(enrolled), 400
        linked = _link_fingerprint_after_enroll(member, template_id, before_member, username)
        replaced = before_member.get("fingerprintTemplateId") not in (None, "", template_id)
        _audit_event(
            action="Biometric enroll",
            outcome="success",
            entity_type="member",
            entity_id=linked.get("id"),
            entity_name=username,
            details="Fingerprint enrolled and linked" + (" (replaced previous template)" if replaced else ""),
            target_user=username,
            before=before_member,
            after=linked,
            extra={"templateId": template_id},
        )
        return jsonify({"ok": True, "templateId": template_id, "linked": True, "memberId": linked.get("id")}), 200
    except Exception as e:
        app.logger.exception("Error during biometric enrollment")
        return jsonify({"ok": False, "error": str(e)}), 500




def _clear_enroll_session(username):
    key = str(username or "").strip().lower()
    if not key:
        return
    with _enroll_sessions_lock:
        _enroll_sessions.pop(key, None)


def _get_enroll_session(username):
    key = str(username or "").strip().lower()
    with _enroll_sessions_lock:
        return dict(_enroll_sessions.get(key) or {})


def _set_enroll_session(username, data):
    key = str(username or "").strip().lower()
    with _enroll_sessions_lock:
        _enroll_sessions[key] = dict(data or {})


@app.route("/api/biometric/enroll/capture", methods=["POST"])
def biometric_enroll_capture():
    """Step 1 or 2 of fingerprint enrollment (two scans of the same finger)."""
    try:
        if not _is_biometric_enabled():
            return jsonify({"ok": False, "error": "Biometric enrollment is disabled by Factory Settings."}), 403
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        if not username:
            return jsonify({"ok": False, "error": "username is required"}), 400
        try:
            step = int(payload.get("step") or 0)
        except (TypeError, ValueError):
            step = 0
        if step not in (1, 2):
            return jsonify({"ok": False, "error": "step must be 1 or 2"}), 400
        draft_requested = bool(payload.get("draftEnroll"))
        gate = _require_biometric_enroll_permission(username, allow_missing=draft_requested)
        if gate:
            return gate
        member = None
        if hasattr(data_service, "resolve_enroll_target"):
            member = data_service.resolve_enroll_target(username)
        if member is None:
            member = data_service.get_member_by_username(username)
        if draft_requested and member:
            return jsonify({"ok": False, "error": "Username already exists"}), 409
        draft_enroll = draft_requested and not member
        if not member and not draft_enroll:
            return jsonify({"ok": False, "error": "Member not found for the provided username"}), 404
        if member:
            status = str(member.get("status") or "active").strip().lower()
            enable_pending = bool(isinstance(payload, dict) and (payload.get("enablePending") or payload.get("allowDisabled") or payload.get("enableFlow")))
            if status != "active" and not (enable_pending and status == "disabled"):
                return jsonify({"ok": False, "error": "Member account is not active"}), 403
            before_member = dict(member)
        else:
            before_member = {}
        timeout_sec = float(payload.get("captureTimeoutSec") or BIOMETRIC_ENROLL_TIMEOUT_SEC)

        if step == 1:
            try:
                if member and hasattr(data_service, "resolve_enroll_template_id"):
                    template_id = data_service.resolve_enroll_template_id(member, payload.get("templateId"))
                elif payload.get("templateId") is not None:
                    template_id = int(payload.get("templateId"))
                else:
                    template_id = data_service.get_next_fingerprint_template_id()
            except ValueError as ve:
                return jsonify({"ok": False, "error": str(ve)}), 400
            captured = biometric_service.capture_enroll_finger(0x01, timeout_sec=timeout_sec)
            if not captured.get("ok"):
                _clear_enroll_session(username)
                return jsonify(captured), 400
            _set_enroll_session(username, {
                "templateId": template_id,
                "step1Done": True,
                "startedAt": int(time.time()),
                "draftEnroll": bool(draft_enroll),
            })
            return jsonify({
                "ok": True,
                "step": 1,
                "nextStep": 2,
                "templateId": template_id,
                "message": "First scan complete. Remove your finger from the scanner.",
                "nextMessage": "Place the same finger on the scanner again for the second scan.",
            }), 200

        session = _get_enroll_session(username)
        if not session.get("step1Done"):
            return jsonify({"ok": False, "error": "Complete capture step 1 before step 2."}), 400
        template_id = int(session.get("templateId") or 0)
        if template_id <= 0:
            _clear_enroll_session(username)
            return jsonify({"ok": False, "error": "Enrollment session expired. Start again."}), 400

        captured = biometric_service.capture_enroll_finger(0x02, timeout_sec=timeout_sec)
        if not captured.get("ok"):
            _clear_enroll_session(username)
            return jsonify(captured), 400

        # When replacing an existing linked template on a real member, delete the old slot after success.
        old_template_id = before_member.get("fingerprintTemplateId") if member else None
        try:
            old_tid = int(old_template_id) if old_template_id is not None else None
        except (TypeError, ValueError):
            old_tid = None

        finalized = biometric_service.finalize_enroll(template_id)
        _clear_enroll_session(username)
        if not finalized.get("ok"):
            if member:
                _audit_event(
                    action="Biometric enroll",
                    outcome="failed",
                    entity_type="member",
                    entity_id=member.get("id"),
                    entity_name=username,
                    details=finalized.get("error") or "Unknown error",
                    target_user=username,
                    before=before_member,
                    extra={"templateId": template_id},
                )
            return jsonify(finalized), 400

        # Create-member flow: fingerprint is captured before the profile exists.
        # Keep template pending and let commitPendingNewMemberDraft link it on save.
        if draft_enroll or not member:
            _set_enroll_session(username, {
                "templateId": template_id,
                "pendingLink": True,
                "draftEnroll": True,
                "finishedAt": int(time.time()),
            })
            return jsonify({
                "ok": True,
                "step": 2,
                "templateId": template_id,
                "linked": False,
                "pendingLink": True,
                "message": "Fingerprint captured. Complete profile save to link it.",
            }), 200

        if old_tid is not None and old_tid != int(template_id):
            try:
                biometric_service.delete_template(old_tid)
            except Exception:
                pass

        linked = _link_fingerprint_after_enroll(member, template_id, before_member, username)
        _audit_event(
            action="Biometric enroll",
            outcome="success",
            entity_type="member",
            entity_id=linked.get("id"),
            entity_name=username,
            details="Fingerprint enrolled and linked (2 captures)",
            target_user=username,
            before=before_member,
            after=linked,
            extra={"templateId": template_id},
        )
        return jsonify({
            "ok": True,
            "step": 2,
            "templateId": template_id,
            "linked": True,
            "memberId": linked.get("id"),
            "message": "Fingerprint registered successfully.",
        }), 200
    except Exception as e:
        app.logger.exception("Error during biometric enroll capture")
        return jsonify({"ok": False, "error": str(e)}), 500
@app.route("/api/biometric/enroll/cancel", methods=["POST"])
def biometric_enroll_cancel():
    try:
        # Stop sensor GenImg polling immediately (same as UI Cancel during login/verify).
        try:
            if hasattr(biometric_service, "request_cancel"):
                biometric_service.request_cancel()
        except Exception:
            pass
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        if username:
            session = _get_enroll_session(username)
            tid = session.get("templateId")
            if session.get("pendingLink") or session.get("draftEnroll"):
                try:
                    if tid is not None:
                        biometric_service.delete_template(int(tid))
                except Exception:
                    pass
            _clear_enroll_session(username)
        return jsonify({"ok": True, "cancelled": True}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
@app.route("/api/biometric/cancel", methods=["POST"])
def biometric_cancel():
    """Cancel in-flight login/identify/enroll scan and idle Aura LED (DT parity)."""
    try:
        result = biometric_service.cancel_and_idle()
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error cancelling biometric scan")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/biometric/delete", methods=["POST"])
def biometric_delete():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        template_id = payload.get("templateId")
        if template_id is None:
            return jsonify({"ok": False, "error": "templateId is required"}), 400
        result = biometric_service.delete_template(template_id)
        if result.get("ok"):
            _audit_event(action="Biometric template delete", outcome="success", entity_type="biometric_template", entity_id=template_id, entity_name="template {}".format(template_id), details="Template deleted from sensor", extra={"templateId": int(template_id)})
            return jsonify({"ok": True, "templateId": int(template_id)}), 200
        _audit_event(action="Biometric template delete", outcome="failed", entity_type="biometric_template", entity_id=template_id, entity_name="template {}".format(template_id), details=result.get("error") or "Delete failed", extra={"templateId": int(template_id)})
        return jsonify(result), 400
    except Exception as e:
        app.logger.exception("Error deleting biometric template")
        return jsonify({"ok": False, "error": str(e)}), 500


# =================== DATETIME / RTC ==========================


def _get_stored_datetime():
    """Return local wall time from the DS1307 (hwclock on /dev/rtc0), not NTP/network."""
    return rtc_service.get_device_wall_datetime_payload()


@app.route("/api/get_datetime", methods=["GET"])
def get_datetime():
    return jsonify(_get_stored_datetime())


def _set_datetime_common():
    denied = _require_edit_datetime()
    if denied:
        return denied
    data = request.get_json(force=True, silent=True) or {}
    dt_str = data.get("datetime", "")
    if not dt_str:
        return jsonify({"ok": False, "error": "datetime required"}), 400
    prev_payload = _get_stored_datetime()
    prev_raw = (prev_payload.get("datetime") or "").strip()
    try:
        clean = dt_str.strip().replace("Z", "")
        if "+" in clean:
            clean = clean.split("+", 1)[0]
        if clean.count("-") > 2:
            clean = clean.rsplit("-", 1)[0]
        dt_obj = datetime.fromisoformat(clean)
        if getattr(dt_obj, "tzinfo", None) is not None:
            dt_obj = dt_obj.replace(tzinfo=None)
    except Exception:
        return jsonify({"ok": False, "error": "invalid datetime"}), 400
    rtc_ok, rtc_err = rtc_service.apply_user_wall_time(dt_obj)
    if not rtc_ok:
        return jsonify({"ok": False, "error": rtc_err or "Failed to set RTC time"}), 500
    try:
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        with open(DATETIME_STORAGE, "w", encoding="utf-8") as f:
            json.dump({"datetime": dt_obj.strftime("%Y-%m-%dT%H:%M:%S"), "last_tick": time.time()}, f)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    applied = rtc_service.get_device_wall_datetime_payload()
    new_raw = (applied.get("datetime") or dt_obj.strftime("%Y-%m-%dT%H:%M:%S")).strip()
    _audit(
        None,
        None,
        "System date change",
        "Changed from {} to {}".format(
            _format_wall_datetime_for_audit(prev_raw),
            _format_wall_datetime_for_audit(new_raw),
        ),
    )
    return jsonify({
        "ok": True,
        "datetime": applied.get("datetime") or dt_obj.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": applied.get("source", "rtc"),
    })


@app.route("/api/set_datetime", methods=["POST"])
def set_datetime():
    # Backward-compatible route used by older frontend builds.
    return _set_datetime_common()


@app.route("/api/set_device_datetime", methods=["POST"])
def set_device_datetime():
    # Reference-project route used by updated frontend flow.
    return _set_datetime_common()


@app.route("/api/rtc/date", methods=["GET"])
def get_rtc_date():
    result = rtc_service.get_rtc_date()
    return jsonify(result), 200


@app.route("/api/rtc/date", methods=["POST"])
def set_rtc_date_route():
    denied = _require_edit_datetime()
    if denied:
        return denied
    data = request.get_json(force=True, silent=True) or {}
    dt_str = data.get("datetime", "")
    if not dt_str:
        return jsonify({"success": False, "error": "datetime required"}), 400
    try:
        from datetime import datetime
        dt_obj = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    except Exception:
        return jsonify({"success": False, "error": "invalid datetime"}), 400
    result = rtc_service.set_rtc_date(dt_obj)
    if result.get("success"):
        _audit(None, None, "RTC date set", dt_str)
    return jsonify(result), 200 if result.get("success") else 500


def _export_purge_loop():
    while True:
        try:
            audit_removed = audit_service.purge_due_audit_exports()
            report_removed = data_service.purge_due_report_exports(REPORTS_DIR)
            if audit_removed or report_removed:
                app.logger.info(
                    "Export purge: audit_rows=%s reports=%s", audit_removed, report_removed
                )
        except Exception:
            app.logger.exception("Export purge loop error")
        time.sleep(300)


def _start_export_purge_thread():
    t = threading.Thread(target=_export_purge_loop, daemon=True, name="export-purge")
    t.start()


# Startup power audit runs after disso report helpers are defined (below).


# =================== DISSOLUTION DUAL-ESP APIs ==========================


def _disso_audit(action, details="", **extra):
    cur = data_service.get_current_user() or {}
    if cur.get("username"):
        _audit(cur.get("username"), cur.get("role"), action, details)
    else:
        _audit("SYSTEM", "--", action, details)


def _save_completion_report_from_power_checkpoint(cp: dict, *, finished_during_outage: bool = False):
    """Save a completed (pending approval) report from a power-recovery checkpoint."""
    run = dict(cp or {})
    run["active"] = False
    run["runStatus"] = "COMPLETE"
    run["paused"] = False
    run["completedAtRtc"] = run.get("completedAtRtc") or _utc_now_iso()
    if finished_during_outage:
        run["abortReason"] = None
        td = dict(run.get("testData") or {})
        td["remarks"] = "Test finished during power outage (remaining time elapsed before restore)"
        td["status"] = "completed"
        run["testData"] = td
        run["remarks"] = td["remarks"]
    try:
        import disso_cmd_hardware as _cmd_hw
        _cmd_hw.stop_test()
    except Exception:
        pass
    report_id = _disso_save_report_from_run(run, aborted=False)
    if finished_during_outage:
        _audit(
            "SYSTEM",
            "--",
            "Test finished during power outage",
            "report id {}".format(report_id or "—"),
        )
    data_service.clear_test_run_data()
    return report_id


def _finalize_interrupted_run_checkpoint(cp: dict):
    """Save report for FINALIZING checkpoint that crashed before lastReportId was set."""
    aborted = bool(cp.get("abortReason")) or str(cp.get("runStatus") or "").upper() == "ABORTED"
    run = dict(cp)
    try:
        rid = _disso_save_report_from_run(run, aborted=aborted)
    except Exception:
        app.logger.exception("Finalize FINALIZING checkpoint failed")
        rid = None
    data_service.clear_test_run_data()
    _audit(
        "SYSTEM",
        "--",
        "Test aborted" if aborted else "Test finished",
        "finalizing recovery | report id {}".format(rid or "—"),
    )
    return rid


def _disso_save_report_from_run(run: dict, aborted: bool = False):
    """Persist completion/abort report from disso_test_service."""
    recipe = run.get("recipe") or {}
    operators = run.get("operators") or []
    started = run.get("startedBy") or {}
    td = dict(run.get("testData") or {})
    td.update(
        {
            "productName": recipe.get("productName") or recipe.get("name"),
            "powerFailure": run.get("powerFailureMinutes") or recipe.get("powerFailure"),
            "usp": recipe.get("usp") or run.get("usp"),
            "mode": recipe.get("mode") or run.get("mode"),
            "temperature": recipe.get("temperature"),
            "mediaVolume": recipe.get("mediaVolume"),
            "mediaPh": recipe.get("mediaPh"),
            "media": recipe.get("media"),
            "steps": recipe.get("steps"),
            "stepIndex": run.get("stepIndex"),
            "stepCount": run.get("stepCount"),
            "arNumber": run.get("arNumber"),
            "batchNumber": run.get("batchNumber"),
            "tempLog": run.get("tempLog") or td.get("tempLog") or [],
            "intervalLog": run.get("intervalLog") or td.get("intervalLog") or [],
            "printIntervalSec": int(run.get("printIntervalSec") or td.get("printIntervalSec") or 0),
            "status": "aborted" if aborted else "completed",
            "abortReason": run.get("abortReason"),
            "testDurationSec": int(run.get("testDurationSec") or run.get("elapsedSec") or 0),
            "reflushDurationSec": 0 if aborted else int(run.get("reflushDurationSec") or 0),
            "operatorTrail": operators,
            "testStartTime": run.get("startedAtRtc"),
            "testEndTime": run.get("completedAtRtc"),
        }
    )
    try:
        test_sec = int(td.get("testDurationSec") or 0)
    except (TypeError, ValueError):
        test_sec = 0
    try:
        reflush_sec = int(td.get("reflushDurationSec") or 0)
    except (TypeError, ValueError):
        reflush_sec = 0
    td["testDurationSec"] = max(0, test_sec)
    td["reflushDurationSec"] = max(0, reflush_sec)
    td["durationSeconds"] = td["testDurationSec"] + td["reflushDurationSec"]
    if run.get("remarks") and not td.get("remarks"):
        td["remarks"] = run.get("remarks")
    payload = {
        "type": "test",
        "recipe": recipe,
        "testData": td,
        "operatorTrail": operators,
        "startedBy": started,
        "operatorName": started.get("name") or started.get("username") or td.get("operatorName"),
        "operatedByUsername": started.get("username"),
        "reportApprovalStatus": "pending",
    }
    if run.get("remarks"):
        payload["remarks"] = run.get("remarks")
    if aborted:
        payload["aborted"] = True
        payload["abortReason"] = run.get("abortReason") or "user_abort"
    enriched = report_service.generate_report(payload, recipe=recipe)
    enriched = _stamp_report_operator(enriched)
    enriched["operatorTrail"] = operators
    enriched.setdefault("testData", {})["operatorTrail"] = operators
    if started:
        enriched["operatorName"] = started.get("name") or started.get("username") or enriched.get("operatorName")
        enriched["operatedByUsername"] = started.get("username") or enriched.get("operatedByUsername")
    if aborted:
        enriched = _apply_power_loss_abort_to_report(enriched) if run.get("abortReason") == "power_failure_timeout" else enriched
        if run.get("abortReason") != "power_failure_timeout":
            enriched["reportApprovalStatus"] = "pending"
            enriched.setdefault("testData", {})["status"] = "aborted"
    report_id = data_service.save_report(enriched)
    enriched["id"] = report_id
    data_service.save_report(enriched)
    try:
        print_service.save_report_text_files(enriched, int(report_id), REPORTS_DIR)
    except Exception:
        pass
    return report_id


try:
    disso_test_service.set_callbacks(audit_fn=_disso_audit, save_report_fn=_disso_save_report_from_run)
except Exception:
    app.logger.exception("Failed to bind disso_test_service callbacks")

_startup_session_power_audit()
_register_clean_shutdown_signals()
_register_clean_shutdown_atexit()
_start_export_purge_thread()


@app.route("/api/disso/test/state", methods=["GET"])
def disso_test_state():
    try:
        public = str(request.args.get("public", "")).lower() in ("1", "true", "yes")
        # Allow unauthenticated public peek for login modal after auth bootstrap
        if not public:
            gate = _require_auth()
            if gate:
                # still allow active flag for login flow
                st = disso_test_service.get_state(public=True)
                return jsonify({"ok": True, "state": st}), 200
        st = disso_test_service.get_state(public=public)
        try:
            st["preheatReady"] = disso_cmd_hardware.is_preheat_ready()
        except Exception:
            st["preheatReady"] = False
        return jsonify({"ok": True, "state": st}), 200
    except Exception as e:
        app.logger.exception("disso test state")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/disso/test/prepare", methods=["POST"])
def disso_test_prepare():
    """Stop orphan ESP runs and clear stale session before Quick Test / Load Recipe."""
    try:
        gate = _require_auth()
        if gate:
            return gate
        gate = _require_any_session_internal(
            ["quick-test", "recipe-test"],
            "Forbidden. You do not have permission to run tests.",
        )
        if gate:
            return gate
        result = disso_test_service.prepare_new_session()
        return jsonify(result), 200 if result.get("ok") else 409
    except Exception as e:
        app.logger.exception("disso test prepare")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/disso/test/start", methods=["POST"])
def disso_test_start():
    try:
        gate = _require_auth()
        if gate:
            return gate
        gate = _require_any_session_internal(
            ["quick-test", "recipe-test"],
            "Forbidden. You do not have permission to run tests.",
        )
        if gate:
            return gate
        body = request.get_json(force=True, silent=True) or {}
        recipe = body.get("recipe") or {}
        user = data_service.get_current_user() or {}
        meta = {
            "arNumber": body.get("arNumber"),
            "batchNumber": body.get("batchNumber"),
            "powerFailure": body.get("powerFailure"),
        }
        result = disso_test_service.start(recipe, user, meta=meta)
        code = 200 if result.get("ok") else 400
        return jsonify(result), code
    except Exception as e:
        app.logger.exception("disso test start")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/disso/test/pause", methods=["POST"])
def disso_test_pause():
    try:
        gate = _require_auth()
        if gate:
            return gate
        user = data_service.get_current_user() or {}
        result = disso_test_service.pause(user)
        return jsonify(result), 200 if result.get("ok") else 400
    except Exception as e:
        app.logger.exception("disso test pause")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/disso/test/resume", methods=["POST"])
def disso_test_resume():
    try:
        gate = _require_auth()
        if gate:
            return gate
        user = data_service.get_current_user() or {}
        result = disso_test_service.resume_esp(user)
        return jsonify(result), 200 if result.get("ok") else 400
    except Exception as e:
        app.logger.exception("disso test resume")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/disso/test/continue", methods=["POST"])
def disso_test_continue():
    try:
        gate = _require_auth()
        if gate:
            return gate
        gate = _require_any_session_internal(
            ["quick-test", "recipe-test"],
            "Forbidden. You do not have permission to continue tests.",
        )
        if gate:
            return gate
        user = data_service.get_current_user() or {}
        result = disso_test_service.continue_run(user)
        return jsonify(result), 200 if result.get("ok") else 400
    except Exception as e:
        app.logger.exception("disso test continue")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/disso/test/abort", methods=["POST"])
@app.route("/api/disso/test/claim-abort", methods=["POST"])
def disso_test_abort():
    try:
        gate = _require_auth()
        if gate:
            return gate
        gate = _require_any_session_internal(
            ["quick-test", "recipe-test"],
            "Forbidden. You do not have permission to abort tests.",
        )
        if gate:
            return gate
        user = data_service.get_current_user() or {}
        result = disso_test_service.claim_abort(user)
        return jsonify(result), 200 if result.get("ok") else 400
    except Exception as e:
        app.logger.exception("disso test abort")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/hardware/disso/temperature/live", methods=["GET"])
def disso_temp_live():
    try:
        # poll=1 triggers a one-shot UART #TEMP* (no background polling)
        do_poll = str(request.args.get("poll") or "").lower() in ("1", "true", "yes")
        if do_poll:
            data = disso_temp_hardware.query_live_temp_now()
        else:
            data = disso_temp_hardware.get_live()
        return jsonify({"ok": True, "data": data, "armed": disso_temp_hardware.is_auto_temp_armed()}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/hardware/disso/temperature/auto", methods=["POST"])
def disso_temp_auto():
    """Arm or disarm UART-2 #TEMP-A-1SEC* streaming."""
    gate = _require_auth()
    if gate:
        return gate
    try:
        body = request.get_json(force=True, silent=True) or {}
        armed = body.get("armed")
        if armed is None:
            armed = body.get("enable")
        reason = str(body.get("reason") or "")
        if armed in (True, 1, "1", "true", "yes", "on", "arm"):
            result = disso_temp_hardware.arm_auto_temp(reason=reason or "api")
        else:
            result = disso_temp_hardware.disarm_auto_temp(reason=reason or "api")
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("disso temp auto")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/hardware/disso/status/live", methods=["GET"])
def disso_status_live():
    try:
        do_poll = str(request.args.get("poll") or "1").lower() in ("1", "true", "yes")
        if do_poll:
            data = disso_temp_hardware.query_live_status_now()
        else:
            data = disso_temp_hardware.get_live()
        return jsonify({"ok": True, "data": data, "armed": disso_temp_hardware.is_auto_temp_armed()}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/hardware/disso/stream", methods=["GET"])
def disso_temp_stream():
    try:
        return disso_temp_hardware.start_sse_stream()
    except Exception as e:
        app.logger.exception("disso stream")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/hardware/disso/events", methods=["GET"])
def disso_cmd_events():
    """Poll async command-ESP events (ENT-TSML-VL, END-TEST, etc.)."""
    gate = _require_auth()
    if gate:
        return gate
    clear = str(request.args.get("clear") or "1").strip().lower() not in ("0", "false", "no")
    try:
        events = disso_cmd_hardware.pop_events() if clear else disso_cmd_hardware.peek_events()
        return jsonify({"ok": True, "events": events}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "events": []}), 500


@app.route("/api/hardware/disso/recipe/upload", methods=["POST"])
def disso_recipe_upload():
    try:
        gate = _require_any_session_internal(
            ["quick-test", "recipe-test"],
            "Forbidden. You do not have permission to run tests.",
        )
        if gate:
            return gate
        body = request.get_json(force=True, silent=True) or {}
        recipe = body.get("recipe") or body
        result = disso_cmd_hardware.upload_recipe(
            recipe,
            from_step_index=int(body.get("fromStepIndex") or 0),
            remaining_sec_in_step=body.get("remainingSecInStep"),
        )
        return jsonify(result), 200 if result.get("ok") else 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/hardware/disso/test/start", methods=["POST"])
def disso_hw_start():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run tests.",
    )
    if gate:
        return gate
    return jsonify(disso_cmd_hardware.start_test()), 200


@app.route("/api/hardware/disso/preheat", methods=["POST"])
def disso_hw_preheat():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "heater-control"],
        "Forbidden. You do not have permission to preheat.",
    )
    if gate:
        return gate
    body = request.get_json(force=True, silent=True) or {}
    timeout = body.get("timeout")
    # Default: return as soon as PRE-HEAT start ACK arrives. PRE-DONE is async.
    wait_done = body.get("waitDone", body.get("wait_done", False))
    try:
        timeout_f = float(timeout) if timeout is not None else 120.0
    except (TypeError, ValueError):
        timeout_f = 120.0
    result = disso_cmd_hardware.pre_heat(
        timeout=timeout_f,
        wait_done=bool(wait_done),
    )
    return jsonify(result), 200 if result.get("ok") else 400


@app.route("/api/hardware/disso/temperature/set", methods=["POST"])
def disso_hw_set_temp():
    """Manual #SET-TEMP-xx.x* (Settings heater card)."""
    gate = _require_any_session_internal(
        ["heater-control", "quick-test", "recipe-test"],
        "Forbidden. You do not have permission to control the heater.",
    )
    if gate:
        return gate
    body = request.get_json(force=True, silent=True) or {}
    temperature = body.get("temperature", body.get("temp"))
    result = disso_cmd_hardware.set_temp(temperature)
    if result.get("ok"):
        _audit(None, None, "Set bath temperature", "{:.1f} C".format(float(result.get("temperature") or temperature or 0)))
    return jsonify(result), 200 if result.get("ok") else 400


@app.route("/api/hardware/disso/heater/on", methods=["POST"])
def disso_hw_heater_on():
    """#HOLD-TEMP-xx.x* for Settings heater ON. No recipe is required."""
    gate = _require_any_session_internal(
        ["heater-control", "quick-test", "recipe-test"],
        "Forbidden. You do not have permission to control the heater.",
    )
    if gate:
        return gate
    try:
        st = disso_test_service.get_state()
        status = str((st or {}).get("runStatus") or "").upper()
        if (st or {}).get("active") and status in ("RUNNING", "PAUSED", "PREHEATING"):
            return jsonify({
                "ok": False,
                "error": "Cannot control heater manually while a dissolution test is active.",
            }), 409
    except Exception:
        pass
    body = request.get_json(force=True, silent=True) or {}
    temperature = body.get("temperature", body.get("temp"))
    wait_done = str(body.get("waitDone") or "").lower() in ("1", "true", "yes")
    timeout = body.get("timeout")
    try:
        timeout_f = float(timeout) if timeout is not None else 180.0
    except (TypeError, ValueError):
        timeout_f = 180.0
    result = disso_cmd_hardware.start_heater(
        temperature=temperature,
        wait_done=wait_done,
        timeout=timeout_f,
    )
    if result.get("ok"):
        _audit(None, None, "Heater started", "Temperature {}".format(result.get("temperature") or temperature or "—"))
    return jsonify(result), 200 if result.get("ok") else 400


@app.route("/api/hardware/disso/heater/off", methods=["POST"])
def disso_hw_heater_off():
    """#HOLD-TEMP-STOP* for Settings heater OFF. Also stops a recipe preheat."""
    gate = _require_any_session_internal(
        ["heater-control", "quick-test", "recipe-test"],
        "Forbidden. You do not have permission to control the heater.",
    )
    if gate:
        return gate
    try:
        st = disso_test_service.get_state()
        status = str((st or {}).get("runStatus") or "").upper()
        if (st or {}).get("active") and status in ("RUNNING", "PAUSED"):
            return jsonify({
                "ok": False,
                "error": "Cannot turn heater off while a dissolution test is running or paused.",
            }), 409
    except Exception:
        pass
    result = disso_cmd_hardware.stop_heater()
    if result.get("ok"):
        _audit(None, None, "Heater stopped", "Heater stopped")
    return jsonify(result), 200 if result.get("ok") else 400


@app.route("/api/hardware/disso/test/pause", methods=["POST"])
def disso_hw_pause():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run tests.",
    )
    if gate:
        return gate
    return jsonify(disso_cmd_hardware.pause_test()), 200


@app.route("/api/hardware/disso/test/stop", methods=["POST"])
def disso_hw_stop():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run tests.",
    )
    if gate:
        return gate
    return jsonify(disso_cmd_hardware.stop_test()), 200


@app.route("/api/hardware/disso/rpm/start", methods=["POST"])
def disso_rpm_start():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to control the stirrer.",
    )
    if gate:
        return gate
    body = request.get_json(force=True, silent=True) or {}
    return jsonify(disso_cmd_hardware.start_rpm(int(body.get("rpm") or 0))), 200


@app.route("/api/hardware/disso/rpm/stop", methods=["POST"])
def disso_rpm_stop():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to control the stirrer.",
    )
    if gate:
        return gate
    body = request.get_json(force=True, silent=True) or {}
    return jsonify(disso_cmd_hardware.stop_rpm(int(body.get("rpm") or 0))), 200


@app.route("/api/hardware/disso/lift/<action>", methods=["POST"])
def disso_lift(action):
    gate = _require_any_session_internal(
        ["shaft-control", "quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to control the shaft.",
    )
    if gate:
        return gate
    try:
        return jsonify(disso_cmd_hardware.lift(action)), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/hardware/disso/clean", methods=["POST"])
def disso_clean():
    gate = _require_session_internal(
        "cleaning-cycle",
        "Forbidden. You do not have permission to run cleaning.",
    )
    if gate:
        return gate
    body = request.get_json(force=True, silent=True) or {}
    return jsonify(disso_cmd_hardware.clean(body.get("channel") or "A", body.get("volumeMl") or body.get("volume") or 5)), 200


@app.route("/api/hardware/disso/init", methods=["POST"])
@app.route("/api/hardware/disso/initialize", methods=["POST"])
def disso_hardware_init():
    gate = _require_session_internal(
        "settings",
        "Forbidden. You do not have permission to initialise hardware.",
    )
    if gate:
        return gate
    try:
        st = disso_test_service.get_state()
        status = str((st or {}).get("runStatus") or "").upper()
        if (st or {}).get("active") and status in ("RUNNING", "PAUSED"):
            return jsonify({
                "ok": False,
                "error": "Cannot initialise hardware while a test is running or paused. Abort or complete the test first.",
            }), 409
        result = disso_cmd_hardware.initialise()
        ok = bool(result.get("ok"))
        _audit(
            None,
            None,
            "Hardware initialise",
            "ok" if ok else (result.get("error") or "failed"),
        )
        return jsonify(result), 200 if ok else 503
    except Exception as e:
        app.logger.exception("Hardware initialise failed")
        _audit(None, None, "Hardware initialise", str(e))
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/hardware/disso/beep", methods=["POST"])
def disso_hardware_beep():
    gate = _require_auth()
    if gate:
        return gate
    body = request.get_json(force=True, silent=True) or {}
    try:
        count = int(body.get("count") or 1)
    except (TypeError, ValueError):
        count = 1
    result = disso_cmd_hardware.beep(count)
    return jsonify(result), 200 if result.get("ok") else 503


@app.route("/api/hardware/disso/cal/temp", methods=["POST"])
def disso_cal_temp():
    gate = _require_auth()
    if gate:
        return gate
    body = request.get_json(force=True, silent=True) or {}
    try:
        target = str(body.get("target") or "BT").strip().upper()
        if target in ("V1", "V2", "V3", "V4", "V5", "V6", "VSL1", "VSL2", "VSL3", "VSL4", "VSL5", "VSL6"):
            return jsonify({"ok": False, "error": "Vessel calibration is not supported; use BT or EXT only"}), 400
        return jsonify(disso_cmd_hardware.cal_temp(target, float(body.get("value")))), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/hardware/disso/cal/sample-volume", methods=["POST"])
def disso_cal_sample():
    gate = _require_auth()
    if gate:
        return gate
    body = request.get_json(force=True, silent=True) or {}
    if body.get("phase") == "start" or body.get("value") is None:
        return jsonify(disso_cmd_hardware.cal_sample_start()), 200
    return jsonify(disso_cmd_hardware.cal_sample_value(float(body.get("value")))), 200


# =================== MAIN ==========================


if __name__ == "__main__":
    app.run(host=FLASK_HOST, port=FLASK_PORT, debug=False)
