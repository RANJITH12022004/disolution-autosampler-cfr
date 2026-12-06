#!/usr/bin/env python3
"""
data_service.py - Data storage and management service for Tap Density
Handles CRUD for recipes, reports, members, and factory settings.
All data stored as JSON files under STORAGE_DIR.
"""

import hashlib
import hmac
import json
import os
import pathlib
import secrets
from datetime import datetime, timedelta
from typing import Optional, Dict, List, Any

import rbac_service

_config = {}
_storage_dir = None
_reports_dir = None
_current_user = None

FACTORY_USERNAME = "RLERLT"
FACTORY_PASSWORD = "Rahul"
FACTORY_USER = {
    "id": 0,
    "name": "Factory",
    "username": FACTORY_USERNAME,
    "role": "Factory",
}

# Biometric for the hardcoded Factory account is stored in factorySettings.json
# (Factory is not a members.json row).
_FACTORY_BIO_TEMPLATE_KEY = "factoryFingerprintTemplateId"
_FACTORY_BIO_STATUS_KEY = "factoryBiometricEnrollmentStatus"
_FACTORY_BIO_ENROLLED_AT_KEY = "factoryBiometricEnrolledAt"

def _creation_password_pepper() -> str:
    return os.environ.get("KIOSK_PASSWORD_PEPPER", "tapdensity-kiosk-default-pepper-v1")


def hash_creation_password(salt: str, password: str) -> str:
    """SHA-256 hex digest of pepper + salt + password (UTF-8). Used to detect reuse of admin-set initial password."""
    raw = f"{_creation_password_pepper()}:{salt}:{password}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _set_creation_password_commitment(member: Dict[str, Any], password: str) -> None:
    salt = secrets.token_hex(16)
    member["creationPasswordSalt"] = salt
    member["creationPasswordHash"] = hash_creation_password(salt, password)


def _clear_creation_password_commitment(member: Dict[str, Any]) -> None:
    member.pop("creationPasswordSalt", None)
    member.pop("creationPasswordHash", None)
    member["mustChangePassword"] = False


def new_password_matches_creation_commitment(member: Dict[str, Any], new_password: str) -> bool:
    """True if new_password matches the stored admin-creation commitment (caller should reject)."""
    salt = str(member.get("creationPasswordSalt") or "")
    expected = str(member.get("creationPasswordHash") or "")
    if not salt or not expected:
        return False
    return hmac.compare_digest(hash_creation_password(salt, new_password), expected)


def sanitize_member_for_client(member: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return a shallow copy safe for JSON responses (no password or creation commitment fields)."""
    if not member:
        return None
    safe = dict(member)
    safe.pop("password", None)
    safe.pop("creationPasswordSalt", None)
    safe.pop("creationPasswordHash", None)
    return safe


def complete_mandatory_password_reset(username: str, new_password: str) -> Dict[str, Any]:
    """Apply new password and clear mandatory-change flags after server-side checks elsewhere."""
    m = get_member_by_username(username)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    if not bool(m.get("mustChangePassword")):
        raise ValueError("Password change is not required for this account")
    m["password"] = str(new_password or "")
    m["passwordLastChangedAt"] = datetime.utcnow().isoformat() + "Z"
    _clear_creation_password_commitment(m)
    _save_member_record(m)
    return m


def clear_mandatory_password_reset_flags(member_id: int) -> None:
    """Clear first-login mandatory flags after a successful password change (e.g. expiry reset)."""
    m = get_member(member_id)
    if not m:
        return
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        return
    _clear_creation_password_commitment(m)
    _save_member_record(m)


PERMISSIONS_VERSION = rbac_service.PERMISSIONS_VERSION
FEATURE_CATALOG_KEYS = rbac_service.FEATURE_CATALOG_KEYS


def init(config):
    """Initialize data service with config."""
    global _config, _storage_dir, _reports_dir
    _config = dict(config)
    _storage_dir = pathlib.Path(_config.get("STORAGE_DIR", "./storage"))
    _reports_dir = pathlib.Path(_config.get("REPORTS_DIR", "./reports"))
    _storage_dir.mkdir(parents=True, exist_ok=True)
    _reports_dir.mkdir(parents=True, exist_ok=True)


def _get_storage_path(filename: str) -> pathlib.Path:
    safe_name = "".join(c for c in filename if c.isalnum() or c in "-_.")
    return _storage_dir / safe_name


def _load_json_file(filepath: pathlib.Path, default=None):
    if default is None:
        default = []
    if not filepath.exists():
        return default
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if data is not None else default
    except Exception:
        return default


def _save_json_file(filepath: pathlib.Path, data):
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


# =================== RECIPE OPERATIONS ==========================


def list_recipes(filter_type=None):
    """List all recipes, optionally filtered by type."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = _load_json_file(recipes_path, default=[])
    if not isinstance(recipes, list):
        recipes = []
    if filter_type:
        recipes = [r for r in recipes if r.get("type") == filter_type]
    return recipes


def get_recipe(recipe_id: int):
    """Get recipe by ID."""
    want = _norm_recipe_id(recipe_id)
    if want is None:
        return None
    recipes = list_recipes()
    for recipe in recipes:
        if _norm_recipe_id(recipe.get("id")) == want:
            return recipe
    return None


def _norm_recipe_id(recipe_id) -> Optional[int]:
    if recipe_id is None:
        return None
    try:
        n = int(recipe_id)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def save_recipe(recipe_data: Dict[str, Any]) -> int:
    """Save recipe (create or update). Enforces maxRecipes from factory settings."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = list_recipes()
    recipe_id = _norm_recipe_id(recipe_data.get("id"))
    if recipe_id is not None:
        recipe_data["id"] = recipe_id
        for i, r in enumerate(recipes):
            if _norm_recipe_id(r.get("id")) == recipe_id:
                recipes[i] = recipe_data
                _save_json_file(recipes_path, recipes)
                return recipe_id

    fs = get_factory_settings()
    max_recipes = int(fs.get("maxRecipes") or 150)
    if len(recipes) >= max_recipes:
        raise ValueError("Your limit for recipes reached. Contact support for upgrade.")

    if recipe_id is not None:
        recipes.append(recipe_data)
    else:
        max_id = max(((_norm_recipe_id(r.get("id")) or 0) for r in recipes), default=0)
        recipe_id = max_id + 1
        recipe_data["id"] = recipe_id
        recipes.append(recipe_data)

    _save_json_file(recipes_path, recipes)
    return recipe_id


def delete_recipe(recipe_id: int) -> bool:
    """Delete recipe by ID."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = list_recipes()
    original_len = len(recipes)
    recipes = [r for r in recipes if r.get("id") != recipe_id]
    if len(recipes) < original_len:
        _save_json_file(recipes_path, recipes)
        return True
    return False


# =================== REPORT OPERATIONS ==========================


def list_reports(filter_type="all"):
    """List reports, optionally filtered by type."""
    reports_path = _get_storage_path("reports.json")
    reports = _load_json_file(reports_path, default=[])
    if not isinstance(reports, list):
        reports = []
    if filter_type and filter_type != "all":
        reports = [r for r in reports if r.get("type") == filter_type]

    def sort_key(r):
        ts = r.get("createdAt") or r.get("completedAt") or ""
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt.timestamp()
        except Exception:
            return float("-inf")

    reports.sort(key=sort_key, reverse=True)
    return reports


def get_report(report_id: int):
    """Get report by ID."""
    reports = list_reports()
    for report in reports:
        if report.get("id") == report_id:
            return report
    return None


def save_report(report_data: Dict[str, Any]) -> int:
    """Save report (create or update)."""
    reports_path = _get_storage_path("reports.json")
    reports = list_reports("all")
    report_id = report_data.get("id")
    if not report_id:
        max_id = max([r.get("id", 0) for r in reports], default=0)
        report_id = max_id + 1
        report_data["id"] = report_id
    if not report_data.get("createdAt"):
        report_data["createdAt"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    found = False
    for i, r in enumerate(reports):
        if r.get("id") == report_id:
            reports[i] = report_data
            found = True
            break
    if not found:
        reports.append(report_data)
    _save_json_file(reports_path, reports)
    return report_id


def delete_report(report_id: int) -> bool:
    """Delete report by ID."""
    reports_path = _get_storage_path("reports.json")
    reports = list_reports("all")
    original_len = len(reports)
    reports = [r for r in reports if r.get("id") != report_id]
    if len(reports) < original_len:
        _save_json_file(reports_path, reports)
        return True
    return False


# =================== MEMBER OPERATIONS ==========================


def list_members():
    """List all members. Excludes hidden factory user. Normalizes status/failedAttempts."""
    members_path = _get_storage_path("members.json")
    members = _load_json_file(members_path, default=[])
    if not isinstance(members, list):
        members = []

    normalized: List[Dict[str, Any]] = []
    for m in members:
        if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
            continue
        status = str(m.get("status") or "active").strip().lower()
        if status not in ("active", "locked", "disabled"):
            status = "active"
        m["status"] = status
        try:
            fa = int(m.get("failedAttempts") or 0)
        except (TypeError, ValueError):
            fa = 0
        if fa < 0:
            fa = 0
        m["failedAttempts"] = fa
        _normalize_member_biometric_fields(m)
        _normalize_member_feature_overrides(m)
        _normalize_member_password_fields(m)
        normalized.append(m)
    return normalized


def get_member(member_id: int):
    """Get member by ID."""
    members = list_members()
    for member in members:
        if member.get("id") == member_id:
            return member
    return None


def count_active_qa_members() -> int:
    """Count members with role QA and status active (not locked/disabled)."""
    members = list_members()
    n = 0
    for m in members:
        if str(m.get("role", "")).strip().lower() != "qa":
            continue
        if str(m.get("status", "active")).strip().lower() == "active":
            n += 1
    return n


def count_active_supervisor_members() -> int:
    """Count members with role Supervisor (Reviewer) and status active."""
    members = list_members()
    n = 0
    for m in members:
        if str(m.get("role", "")).strip().lower() != "supervisor":
            continue
        if str(m.get("status", "active")).strip().lower() == "active":
            n += 1
    return n


def _check_member_limits(members: List[Dict], member_data: Dict[str, Any], existing_member: Optional[Dict] = None):
    """Check factory limits for users, admins, supervisors, QA. Raise ValueError if exceeded."""
    fs = get_factory_settings()
    max_users = int(fs.get("maxUsers") or 10)
    max_admins = int(fs.get("maxAdmins") or 2)
    max_supervisors = int(fs.get("maxSupervisors") or 3)
    max_qa = int(fs.get("maxQa") or 3)

    def count_role(ms: List, r: str) -> int:
        return sum(1 for m in ms if str(m.get("role", "")).strip().lower() == r)

    new_role = str(member_data.get("role", "User")).strip().lower()
    users = count_role(members, "user")
    admins = count_role(members, "admin")
    supervisors = count_role(members, "supervisor")
    qas = count_role(members, "qa")

    if existing_member:
        old_role = str(existing_member.get("role", "")).strip().lower()
        if old_role == "user":
            users -= 1
        elif old_role == "admin":
            admins -= 1
        elif old_role == "supervisor":
            supervisors -= 1
        elif old_role == "qa":
            qas -= 1

    if new_role == "user":
        users += 1
    elif new_role == "admin":
        admins += 1
    elif new_role == "supervisor":
        supervisors += 1
    elif new_role == "qa":
        qas += 1

    if users > max_users:
        raise ValueError("Your limit for users reached. Contact support for upgrade.")
    if admins > max_admins:
        raise ValueError("Your limit for admins reached. Contact support for upgrade.")
    if supervisors > max_supervisors:
        raise ValueError("Your limit for reviewers reached. Contact support for upgrade.")
    if qas > max_qa:
        raise ValueError("Your limit for QA users reached. Contact support for upgrade.")


def _member_username_key(member: Dict[str, Any]) -> str:
    return str(member.get("username", "")).strip().lower()


def _to_bool(v, default=True):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        t = v.strip().lower()
        if t in ("false", "0", "off", "no", "disabled"):
            return False
        if t in ("true", "1", "on", "yes", "enabled"):
            return True
    return bool(default)


def _normalize_member_biometric_fields(member: Dict[str, Any]) -> None:
    member["biometricEnabled"] = _to_bool(member.get("biometricEnabled", True), default=True)
    t = member.get("fingerprintTemplateId")
    if t is None or t == "":
        member["fingerprintTemplateId"] = None
    else:
        try:
            member["fingerprintTemplateId"] = int(t)
        except (TypeError, ValueError):
            member["fingerprintTemplateId"] = None
    if "biometricEnrolledAt" not in member:
        member["biometricEnrolledAt"] = None
    if "biometricEnrollmentStatus" not in member:
        member["biometricEnrollmentStatus"] = "not_enrolled"


def _normalize_member_feature_overrides(member: Dict[str, Any]) -> None:
    rbac_service.migrate_member_permissions_v1_to_v2(member)
    member["permissionsVersion"] = int(member.get("permissionsVersion") or PERMISSIONS_VERSION)
    raw = member.get("featureOverrides")
    if not isinstance(raw, dict):
        raw = {}
    allow_in = raw.get("allow")
    deny_in = raw.get("deny")
    allow = []
    deny = []
    if isinstance(allow_in, list):
        for item in allow_in:
            key = str(item or "").strip()
            if key and key in FEATURE_CATALOG_KEYS and key not in allow:
                allow.append(key)
    if isinstance(deny_in, list):
        for item in deny_in:
            key = str(item or "").strip()
            if key and key in FEATURE_CATALOG_KEYS and key not in deny:
                deny.append(key)
    # deny wins in allow/deny conflict
    allow = [k for k in allow if k not in deny]
    member["featureOverrides"] = {
        "allow": sorted(allow),
        "deny": sorted(deny),
    }


def _normalize_member_password_fields(member: Dict[str, Any]) -> None:
    """Normalize member password metadata used for expiry policy and mandatory first-change migration."""
    created_at = str(member.get("createdAt") or "").strip()
    if not created_at:
        created_at = datetime.utcnow().isoformat() + "Z"
        member["createdAt"] = created_at
    plc = str(member.get("passwordLastChangedAt") or "").strip()
    if not plc:
        member["passwordLastChangedAt"] = created_at

    # Legacy: members without mustChangePassword must reset on next login.
    if "mustChangePassword" not in member:
        member["mustChangePassword"] = True
    pwd0 = str(member.get("password") or "")
    if bool(member.get("mustChangePassword")) and pwd0:
        if not member.get("creationPasswordSalt") or not member.get("creationPasswordHash"):
            _set_creation_password_commitment(member, pwd0)


def _parse_isoish_datetime(value: Any) -> Optional[datetime]:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        # Normalize to naive datetime for safe comparisons with local-naive policy dates.
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _parse_installation_date(value: Any) -> Optional[datetime]:
    """Parse installation date from yyyy-mm-dd or dd-mm-yyyy."""
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            continue
    return None


def get_password_policy_for_members() -> Dict[str, Any]:
    """Return parsed password policy from factory settings."""
    fs = get_factory_settings()
    install_dt = _parse_installation_date(fs.get("installationDate"))
    try:
        period_days = int(fs.get("passwordResetPeriodDays"))
    except (TypeError, ValueError):
        period_days = 0
    if period_days < 1:
        period_days = 0
    enabled = bool(install_dt and period_days > 0)
    return {
        "enabled": enabled,
        "installationDate": install_dt,
        "periodDays": period_days,
    }


def get_member_password_expiry_state(member: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Compute password expiry status for a non-factory member.
    Recurring cycle: password expires every periodDays after passwordLastChangedAt
    (fallback createdAt). First cycle is also bounded by installationDate + periodDays
    so brand-new installs do not expire until the policy window opens.
    """
    policy = get_password_policy_for_members()
    if not policy.get("enabled"):
        return {"expired": False, "reason": "policy-disabled"}
    anchor = policy.get("installationDate")
    period_days = int(policy.get("periodDays") or 0)
    now_dt = now or datetime.now()
    if now_dt.tzinfo is not None:
        now_dt = now_dt.replace(tzinfo=None)
    if not anchor or period_days < 1:
        return {"expired": False, "reason": "invalid-policy"}
    if now_dt < anchor:
        return {"expired": False, "reason": "before-anchor"}

    plc_dt = _parse_isoish_datetime(member.get("passwordLastChangedAt")) or _parse_isoish_datetime(member.get("createdAt"))
    if not plc_dt:
        plc_dt = anchor

    # Earliest enforcement: after one full period from installation (day after N days).
    first_boundary = anchor + timedelta(days=period_days + 1)
    # Rolling: expire when now >= last change + periodDays (recurring forever).
    next_expiry = plc_dt + timedelta(days=period_days)
    # Do not expire before the first policy boundary opens.
    if next_expiry < first_boundary:
        next_expiry = first_boundary

    expired = now_dt >= next_expiry
    return {
        "expired": bool(expired),
        "expiresOn": next_expiry.strftime("%Y-%m-%d"),
        "cycleStart": next_expiry.strftime("%Y-%m-%dT%H:%M:%S"),
        "passwordLastChangedAt": plc_dt.strftime("%Y-%m-%dT%H:%M:%S"),
        "periodDays": period_days,
    }


def save_member(member_data: Dict[str, Any], acting_user_id: Optional[Any] = None) -> int:
    """Save member (create or update). Cannot create or modify factory user.

    acting_user_id: session member id when updating own profile (self password change clears mandatory reset).
    """
    username = str(member_data.get("username", "")).strip().upper()
    if username == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be created or modified.")
    members_path = _get_storage_path("members.json")
    members = _load_json_file(members_path, default=[])
    if not isinstance(members, list):
        members = []
    key_new = _member_username_key(member_data)
    if not key_new:
        raise ValueError("User ID is required.")
    member_id = member_data.get("id")
    existing = next((m for m in members if m.get("id") == member_id), None) if member_id else None
    if existing:
        for m in members:
            if m.get("id") != member_id and _member_username_key(m) == key_new:
                raise ValueError("Another member already uses this User ID.")
        _check_member_limits(members, member_data, existing_member=existing)
        # Preserve existing status/failedAttempts unless explicitly provided
        if "status" not in member_data:
            member_data["status"] = existing.get("status", "active")
        if "failedAttempts" not in member_data:
            member_data["failedAttempts"] = existing.get("failedAttempts", 0)
        if "biometricEnabled" not in member_data:
            member_data["biometricEnabled"] = existing.get("biometricEnabled", True)
        if "fingerprintTemplateId" not in member_data:
            member_data["fingerprintTemplateId"] = existing.get("fingerprintTemplateId")
        if "biometricEnrolledAt" not in member_data:
            member_data["biometricEnrolledAt"] = existing.get("biometricEnrolledAt")
        if "biometricEnrollmentStatus" not in member_data:
            member_data["biometricEnrollmentStatus"] = existing.get("biometricEnrollmentStatus", "not_enrolled")
        if "permissionsVersion" not in member_data:
            member_data["permissionsVersion"] = existing.get("permissionsVersion", PERMISSIONS_VERSION)
        if "featureOverrides" not in member_data:
            member_data["featureOverrides"] = existing.get("featureOverrides", {"allow": [], "deny": []})
        if "password" not in member_data:
            member_data["password"] = existing.get("password", "")
        old_pwd = str(existing.get("password", ""))
        new_pwd = str(member_data.get("password", ""))
        try:
            actor_int = int(acting_user_id) if acting_user_id is not None else None
        except (TypeError, ValueError):
            actor_int = None
        mid = int(member_id)
        if new_pwd != old_pwd and new_pwd:
            if actor_int is not None and actor_int == mid:
                member_data["mustChangePassword"] = False
                _clear_creation_password_commitment(member_data)
            else:
                member_data["mustChangePassword"] = True
                _set_creation_password_commitment(member_data, new_pwd)
        else:
            for k in ("mustChangePassword", "creationPasswordSalt", "creationPasswordHash"):
                if k not in member_data and k in existing:
                    member_data[k] = existing[k]
        if "passwordLastChangedAt" not in member_data:
            if new_pwd != old_pwd:
                member_data["passwordLastChangedAt"] = datetime.utcnow().isoformat() + "Z"
            else:
                member_data["passwordLastChangedAt"] = existing.get("passwordLastChangedAt") or existing.get("createdAt") or datetime.utcnow().isoformat() + "Z"
        if "createdAt" not in member_data:
            member_data["createdAt"] = existing.get("createdAt") or datetime.utcnow().isoformat() + "Z"
        _normalize_member_biometric_fields(member_data)
        _normalize_member_feature_overrides(member_data)
        _normalize_member_password_fields(member_data)
        for i, m in enumerate(members):
            if m.get("id") == member_id:
                members[i] = member_data
                break
        _save_json_file(members_path, members)
        return member_id

    for m in members:
        if _member_username_key(m) == key_new:
            raise ValueError("Another member already uses this User ID.")
    _check_member_limits(members, member_data)
    max_id = max([m.get("id", 0) for m in members], default=0)
    member_id = max_id + 1
    member_data["id"] = member_id
    # Defaults for new member
    status = str(member_data.get("status") or "active").strip().lower()
    if status not in ("active", "locked", "disabled"):
        status = "active"
    member_data["status"] = status
    try:
        fa = int(member_data.get("failedAttempts") or 0)
    except (TypeError, ValueError):
        fa = 0
    if fa < 0:
        fa = 0
    member_data["failedAttempts"] = fa
    if "createdAt" not in member_data:
        member_data["createdAt"] = datetime.utcnow().isoformat() + "Z"
    if "passwordLastChangedAt" not in member_data:
        member_data["passwordLastChangedAt"] = member_data.get("createdAt")
    member_data["mustChangePassword"] = True
    _set_creation_password_commitment(member_data, str(member_data.get("password") or ""))
    _normalize_member_biometric_fields(member_data)
    _normalize_member_feature_overrides(member_data)
    _normalize_member_password_fields(member_data)
    members.append(member_data)
    _save_json_file(members_path, members)
    return member_id


def delete_member(member_id: int) -> bool:
    """Delete member by ID. Cannot delete factory user."""
    members_path = _get_storage_path("members.json")
    members = _load_json_file(members_path, default=[])
    if not isinstance(members, list):
        members = []
    member_to_delete = next((m for m in members if m.get("id") == member_id), None)
    if member_to_delete and str(member_to_delete.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be deleted.")
    original_len = len(members)
    members = [m for m in members if m.get("id") != member_id]
    if len(members) < original_len:
        _save_json_file(members_path, members)
        return True
    return False


def clear_member_biometric(member_id: int) -> Dict[str, Any]:
    """Clear biometric template linkage and enrollment metadata for a member."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["fingerprintTemplateId"] = None
    m["biometricEnrollmentStatus"] = "not_enrolled"
    m["biometricEnrolledAt"] = None
    _save_member_record(m)
    return m


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    """Authenticate user by username and password. Hardcoded factory user always valid."""
    username_clean = (username or "").strip()
    pwd_raw = password if isinstance(password, str) else str(password or "")
    if username_clean.upper() == FACTORY_USERNAME.upper() and pwd_raw == FACTORY_PASSWORD:
        return dict(FACTORY_USER)
    members = list_members()
    username_lower = username_clean.lower()
    for member in members:
        member_username = str(member.get("username", "")).strip().lower()
        member_password = str(member.get("password", ""))
        if member_username == username_lower and member_password == pwd_raw:
            user = dict(member)
            user.pop("password", None)
            user.pop("creationPasswordSalt", None)
            user.pop("creationPasswordHash", None)
            return user
    return None


def get_member_by_username(username: str) -> Optional[Dict[str, Any]]:
    """Lookup member by username (case-insensitive, excluding factory user)."""
    username_clean = (username or "").strip()
    if not username_clean:
        return None
    if username_clean.upper() == FACTORY_USERNAME.upper():
        return None
    username_lower = username_clean.lower()
    members_path = _get_storage_path("members.json")
    members = _load_json_file(members_path, default=[])
    if not isinstance(members, list):
        members = []
    for m in members:
        u = str(m.get("username", "")).strip().lower()
        if u == username_lower:
            _normalize_member_biometric_fields(m)
            _normalize_member_feature_overrides(m)
            _normalize_member_password_fields(m)
            return m
    return None


def has_non_empty_feature_overrides(member_data: Dict[str, Any]) -> bool:
    """True when payload attempts to persist allow/deny feature overrides."""
    if not isinstance(member_data, dict):
        return False
    raw = member_data.get("featureOverrides")
    if not isinstance(raw, dict):
        return False
    allow = raw.get("allow")
    deny = raw.get("deny")
    return bool((isinstance(allow, list) and len(allow) > 0) or (isinstance(deny, list) and len(deny) > 0))


def get_factory_biometric_record() -> Dict[str, Any]:
    """Synthetic member-like record for Factory biometric enroll/login."""
    fs = get_factory_settings() or {}
    rec = dict(FACTORY_USER)
    tid = fs.get(_FACTORY_BIO_TEMPLATE_KEY)
    try:
        rec["fingerprintTemplateId"] = int(tid) if tid is not None and tid != "" else None
    except (TypeError, ValueError):
        rec["fingerprintTemplateId"] = None
    rec["biometricEnrollmentStatus"] = str(
        fs.get(_FACTORY_BIO_STATUS_KEY) or ("enrolled" if rec["fingerprintTemplateId"] else "not_enrolled")
    )
    rec["biometricEnrolledAt"] = fs.get(_FACTORY_BIO_ENROLLED_AT_KEY)
    rec["biometricEnabled"] = True
    rec["status"] = "active"
    rec["mustChangePassword"] = False
    return rec


def link_factory_biometric(template_id: int) -> Dict[str, Any]:
    """Store Factory fingerprint template id in factory settings after successful enroll."""
    tid = int(template_id)
    if tid <= 0:
        raise ValueError("Invalid fingerprint template id")
    fs = dict(get_factory_settings() or {})
    fs[_FACTORY_BIO_TEMPLATE_KEY] = tid
    fs[_FACTORY_BIO_STATUS_KEY] = "enrolled"
    fs[_FACTORY_BIO_ENROLLED_AT_KEY] = int(datetime.utcnow().timestamp())
    save_factory_settings(fs)
    return get_factory_biometric_record()


def clear_factory_biometric() -> Dict[str, Any]:
    """Clear Factory fingerprint linkage from factory settings."""
    fs = dict(get_factory_settings() or {})
    fs[_FACTORY_BIO_TEMPLATE_KEY] = None
    fs[_FACTORY_BIO_STATUS_KEY] = "not_enrolled"
    fs[_FACTORY_BIO_ENROLLED_AT_KEY] = None
    save_factory_settings(fs)
    return get_factory_biometric_record()


def resolve_enroll_target(username: str) -> Optional[Dict[str, Any]]:
    """Member row or Factory biometric record for enrollment username."""
    un = str(username or "").strip()
    if not un:
        return None
    if un.upper() == FACTORY_USERNAME.upper():
        return get_factory_biometric_record()
    return get_member_by_username(un)


def clear_biometric_link_for_record(record: Dict[str, Any]) -> None:
    """Clear fingerprint linkage for a member or the Factory synthetic record."""
    if not record:
        return
    un = str(record.get("username") or "").strip()
    if un.upper() == FACTORY_USERNAME.upper() or int(record.get("id") or -1) == 0:
        clear_factory_biometric()
        return
    mid = record.get("id")
    if mid is None:
        return
    clear_member_biometric(int(mid))


def get_member_by_fingerprint_template(template_id: int) -> Optional[Dict[str, Any]]:
    """Lookup member (or Factory) by fingerprint template id."""
    try:
        tid = int(template_id)
    except (TypeError, ValueError):
        return None
    factory = get_factory_biometric_record()
    ft = factory.get("fingerprintTemplateId")
    try:
        if ft is not None and int(ft) == tid:
            return factory
    except (TypeError, ValueError):
        pass
    members = list_members()
    for m in members:
        t = m.get("fingerprintTemplateId")
        if t is None:
            continue
        try:
            if int(t) == tid:
                return m
        except (TypeError, ValueError):
            continue
    return None


def get_next_fingerprint_template_id(max_templates: int = 1000) -> int:
    """Find next available template id in [1, max_templates]."""
    used = set()
    factory = get_factory_biometric_record()
    ft = factory.get("fingerprintTemplateId")
    if ft is not None:
        try:
            ftid = int(ft)
            if 1 <= ftid <= max_templates:
                used.add(ftid)
        except (TypeError, ValueError):
            pass
    for m in list_members():
        t = m.get("fingerprintTemplateId")
        if t is None:
            continue
        try:
            tid = int(t)
            if 1 <= tid <= max_templates:
                used.add(tid)
        except (TypeError, ValueError):
            continue
    for candidate in range(1, max_templates + 1):
        if candidate not in used:
            return candidate
    raise ValueError("No biometric template slots available.")


def _save_member_record(updated: Dict[str, Any]) -> None:
    """Internal helper to persist a single member record by id."""
    members_path = _get_storage_path("members.json")
    members = _load_json_file(members_path, default=[])
    if not isinstance(members, list):
        members = []
    _normalize_member_password_fields(updated)
    mid = updated.get("id")
    replaced = False
    for i, m in enumerate(members):
        if m.get("id") == mid:
            members[i] = updated
            replaced = True
            break
    if not replaced:
        members.append(updated)
    _save_json_file(members_path, members)


def set_member_password(member_id: int, new_password: str, changed_at: Optional[str] = None) -> Dict[str, Any]:
    """Set password for member and stamp passwordLastChangedAt."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("Factory user password cannot be changed from this flow.")
    m["password"] = str(new_password or "")
    m["passwordLastChangedAt"] = str(changed_at or (datetime.utcnow().isoformat() + "Z"))
    _save_member_record(m)
    return m


def record_failed_login(username: str) -> Optional[Dict[str, Any]]:
    """Increment failedAttempts and return updated member (if exists and not factory)."""
    m = get_member_by_username(username)
    if not m:
        return None
    status = str(m.get("status") or "active").strip().lower()
    if status not in ("active", "locked", "disabled"):
        status = "active"
    try:
        fa = int(m.get("failedAttempts") or 0)
    except (TypeError, ValueError):
        fa = 0
    fa += 1
    if fa >= 3 and status == "active":
        status = "locked"
    m["failedAttempts"] = fa
    m["status"] = status
    _save_member_record(m)
    return m


def record_successful_login(username: str) -> Optional[Dict[str, Any]]:
    """Reset failedAttempts on successful login for non-factory users."""
    m = get_member_by_username(username)
    if not m:
        return None
    m["failedAttempts"] = 0
    if str(m.get("status") or "").strip().lower() == "locked":
        # Do not silently unlock locked accounts; admin must unlock.
        pass
    _save_member_record(m)
    return m


def unlock_member(member_id: int) -> Dict[str, Any]:
    """Reactivate a locked account; admin must then set a temporary password."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["status"] = "active"
    m["failedAttempts"] = 0
    # Temp password + mustChangePassword are applied by reset-password after unlock.
    _save_member_record(m)
    return m


def apply_admin_temporary_password(member_id: int, new_password: str) -> Dict[str, Any]:
    """Set an admin temporary password and require the user to change it on next login."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    pwd = str(new_password or "")
    if not pwd:
        raise ValueError("New password is required.")
    m["password"] = pwd
    m["passwordLastChangedAt"] = datetime.utcnow().isoformat() + "Z"
    m["status"] = "active"
    m["failedAttempts"] = 0
    m["mustChangePassword"] = True
    _set_creation_password_commitment(m, pwd)
    _save_member_record(m)
    return m


def disable_member(member_id: int) -> Dict[str, Any]:
    """Set member status to disabled. Preserves remaining member data."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["status"] = "disabled"
    _save_member_record(m)
    return m


def enable_member(member_id: int) -> Dict[str, Any]:
    """Reactivate a disabled account; admin must then set a temporary password."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["status"] = "active"
    m["failedAttempts"] = 0
    # Temp password + mustChangePassword are applied by reset-password after enable.
    _save_member_record(m)
    return m


def factory_reset() -> Dict[str, Any]:
    """Delete all operational data. Preserves factorySettings.json only."""
    recipes_path = _get_storage_path("recipes.json")
    reports_path = _get_storage_path("reports.json")
    members_path = _get_storage_path("members.json")
    test_run_path = _get_storage_path("test_run.json")
    recipes = _load_json_file(recipes_path, default=[])
    reports = _load_json_file(reports_path, default=[])
    members = _load_json_file(members_path, default=[])
    n_recipes = len(recipes) if isinstance(recipes, list) else 0
    n_reports = len(reports) if isinstance(reports, list) else 0
    n_members = len(members) if isinstance(members, list) else 0
    _save_json_file(recipes_path, [])
    _save_json_file(reports_path, [])
    _save_json_file(members_path, [])
    n_report_files = 0
    if _reports_dir and _reports_dir.exists():
        for f in list(_reports_dir.iterdir()):
            if f.is_file():
                try:
                    f.unlink()
                    n_report_files += 1
                except Exception:
                    pass
    n_storage_files = 0
    for extra_name in ("test_run.json", "datetime.json", "audit_entries.json", "audit_log.json", "audit_export.json", "systemSettings.json"):
        extra_path = _get_storage_path(extra_name)
        if extra_path.exists():
            try:
                extra_path.unlink()
                n_storage_files += 1
            except Exception:
                pass
    clear_current_user()
    delete_session_power_audit_pending()
    clean_flag = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    if clean_flag.exists():
        try:
            clean_flag.unlink()
        except Exception:
            pass
    if test_run_path.exists():
        try:
            test_run_path.unlink()
            n_storage_files += 1
        except Exception:
            pass
    
    ug_path = _get_storage_path("userGroups.json")
    try:
        _save_json_file(ug_path, [])
    except Exception:
        pass
    try:
        ug_bak = ug_path.with_suffix(ug_path.suffix + ".bak")
        if ug_bak.exists():
            ug_bak.unlink()
    except Exception:
        pass
    return {
        "deleted": {
            "recipes": n_recipes,
            "reports": n_reports,
            "members": n_members,
            "reportFiles": n_report_files,
            "storageFiles": n_storage_files,
        }
    }



def _load_user_groups_raw() -> list:
    path = _get_storage_path("userGroups.json")
    data = _load_json_file(path, default={"groups": []})
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        groups = data.get("groups")
        return groups if isinstance(groups, list) else []
    return []


def _save_user_groups_raw(groups: list) -> None:
    path = _get_storage_path("userGroups.json")
    _save_json_file(path, {"groups": groups if isinstance(groups, list) else []})


def list_user_groups(status: str = "active") -> list:
    groups = _load_user_groups_raw()
    want = str(status or "active").strip().lower()
    out = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        st = str(g.get("status") or "active").strip().lower()
        if want == "all" or st == want:
            out.append(g)
    return out


def save_user_group(group_data: Dict[str, Any]) -> int:
    groups = _load_user_groups_raw()
    name = str((group_data or {}).get("name") or "").strip()
    if not name:
        raise ValueError("Group name is required.")
    allow = (group_data or {}).get("allow") or []
    if not isinstance(allow, list) or not allow:
        raise ValueError("Select at least one permission for the group.")
    allow_clean = [str(k).strip() for k in allow if str(k).strip()]
    group_id = (group_data or {}).get("id")
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    if group_id is not None:
        for i, g in enumerate(groups):
            if int(g.get("id") or 0) == int(group_id):
                updated = dict(g)
                updated["name"] = name
                updated["allow"] = allow_clean
                updated["status"] = str(g.get("status") or "active")
                updated["updatedAt"] = now
                groups[i] = updated
                _save_user_groups_raw(groups)
                return int(group_id)
        raise ValueError("Group not found")
    if group_id is None:
        active_count = 0
        for g in groups:
            if str(g.get("status") or "active").strip().lower() == "active":
                active_count += 1
        if active_count >= 10:
            raise ValueError("Maximum of 10 profile power groups allowed.")
    next_id = 1
    for g in groups:
        try:
            next_id = max(next_id, int(g.get("id") or 0) + 1)
        except (TypeError, ValueError):
            pass
    groups.append({
        "id": next_id,
        "name": name,
        "allow": allow_clean,
        "status": "active",
        "createdAt": now,
        "updatedAt": now,
    })
    _save_user_groups_raw(groups)
    return next_id


def disable_user_group(group_id: int) -> Dict[str, Any]:
    groups = _load_user_groups_raw()
    for i, g in enumerate(groups):
        if int(g.get("id") or 0) == int(group_id):
            updated = dict(g)
            updated["status"] = "disabled"
            updated["updatedAt"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            groups[i] = updated
            _save_user_groups_raw(groups)
            return updated
    raise ValueError("Group not found")


def enable_user_group(group_id: int) -> Dict[str, Any]:
    """Re-enable a disabled user group. Caps active groups at 10."""
    groups = _load_user_groups_raw()
    target = None
    target_idx = None
    active_count = 0
    for i, g in enumerate(groups):
        st = str(g.get("status") or "active").strip().lower()
        if st == "active":
            active_count += 1
        if int(g.get("id") or 0) == int(group_id):
            target = g
            target_idx = i
    if target is None:
        raise ValueError("Group not found")
    if str(target.get("status") or "active").strip().lower() == "active":
        return dict(target)
    if active_count >= 10:
        raise ValueError("Maximum of 10 profile power groups allowed.")
    updated = dict(target)
    updated["status"] = "active"
    updated["updatedAt"] = datetime.utcnow().isoformat() + "Z"
    groups[target_idx] = updated
    _save_user_groups_raw(groups)
    return updated



# =================== REPORT OPERATIONS ==========================


# =================== FACTORY SETTINGS ==========================


def get_factory_settings() -> Dict[str, Any]:
    """Get factory settings."""
    settings_path = _get_storage_path("factorySettings.json")
    settings = _load_json_file(settings_path, default={})
    if not isinstance(settings, dict):
        settings = {}
    if "biometricEnabled" not in settings:
        settings["biometricEnabled"] = True
    if "passwordResetPeriodDays" not in settings:
        settings["passwordResetPeriodDays"] = 30
    if "autoLogoutMinutes" not in settings:
        settings["autoLogoutMinutes"] = 0
    if "maxQa" not in settings:
        settings["maxQa"] = 3
    return settings


def save_factory_settings(settings: Dict[str, Any]):
    """Save factory settings with validation. Merges with existing file; drops deprecated loadCellRange."""
    def _to_bool(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        if isinstance(v, str):
            t = v.strip().lower()
            if t in ("false", "0", "off", "no", "disabled"):
                return False
            if t in ("true", "1", "on", "yes", "enabled"):
                return True
        return True

    if not isinstance(settings, dict):
        settings = {}
    merged = dict(get_factory_settings())
    merged.update(settings)
    merged.pop("loadCellRange", None)
    merged["biometricEnabled"] = _to_bool(merged.get("biometricEnabled", True))
    for key, default, min_val, max_val in [
        ("maxRecipes", 150, 1, 999),
        ("maxUsers", 10, 1, 999),
        ("maxAdmins", 2, 1, 99),
        ("maxSupervisors", 3, 1, 99),
        ("maxQa", 3, 1, 99),
        ("passwordResetPeriodDays", 30, 0, 3650),
        ("autoLogoutMinutes", 0, 0, 10080),
    ]:
        val = merged.get(key)
        if val is not None:
            try:
                val = max(min_val, min(max_val, int(val)))
            except (ValueError, TypeError):
                val = default
            merged[key] = val
    settings_path = _get_storage_path("factorySettings.json")
    _save_json_file(settings_path, merged)


# =================== SYSTEM SETTINGS ==========================


_SYSTEM_SETTINGS_DEFAULTS = {
    "beep": "Enable",
    "tempTolerance": "Disable",
    "tempToleranceValue": None,
    "printInterval": "Disable",
    "printIntervalValue": None,
    "printIntervalUnit": "seconds",
}

_SYSTEM_SETTINGS_ENABLE_KEYS = (
    "beep",
    "tempTolerance",
    "printInterval",
)


def _normalize_enable_disable(value: Any, default: str = "Enable") -> str:
    if isinstance(value, bool):
        return "Enable" if value else "Disable"
    text = str(value or "").strip()
    low = text.lower()
    if low in ("enable", "enabled", "on", "yes", "true", "1"):
        return "Enable"
    if low in ("disable", "disabled", "off", "no", "false", "0"):
        return "Disable"
    return default if default in ("Enable", "Disable") else "Enable"


def _normalize_temp_tolerance_value(value: Any, enabled: bool) -> Any:
    if not enabled:
        return None
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    return round(num, 2)


# Print interval bounds: minimum 5 seconds, maximum 59 minutes.
PRINT_INTERVAL_MIN_SEC = 5
PRINT_INTERVAL_MAX_SEC = 59 * 60  # 3540


def _normalize_print_interval_unit(value: Any) -> str:
    text = str(value or "minutes").strip().lower()
    if text in ("second", "seconds", "sec", "s"):
        return "seconds"
    return "minutes"


def _print_interval_to_seconds(value: Any, unit: Any) -> Optional[int]:
    """Convert value+unit to seconds, or None if invalid / out of bounds."""
    if value is None or value == "":
        return None
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return None
    if num < 1:
        return None
    u = _normalize_print_interval_unit(unit)
    sec = int(num) if u == "seconds" else int(num) * 60
    if sec < PRINT_INTERVAL_MIN_SEC or sec > PRINT_INTERVAL_MAX_SEC:
        return None
    return sec


def _normalize_print_interval_value(value: Any, enabled: bool, unit: Any = "minutes") -> Any:
    if not enabled:
        return None
    if value is None or value == "":
        return None
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return None
    if num < 1:
        return None
    if _print_interval_to_seconds(num, unit) is None:
        return None
    return num


def get_print_interval_seconds(settings: Optional[Dict[str, Any]] = None) -> int:
    """Return interval seconds for live A4 slips, or 0 if disabled / out of bounds."""
    s = settings if isinstance(settings, dict) else get_system_settings()
    if _normalize_enable_disable(s.get("printInterval"), "Disable") != "Enable":
        return 0
    unit = _normalize_print_interval_unit(s.get("printIntervalUnit"))
    sec = _print_interval_to_seconds(s.get("printIntervalValue"), unit)
    return int(sec) if sec else 0


def get_system_settings() -> Dict[str, Any]:
    """Get Dissolution instrument system settings."""
    path = _get_storage_path("systemSettings.json")
    raw = _load_json_file(path, default={})
    if not isinstance(raw, dict):
        raw = {}
    settings = dict(_SYSTEM_SETTINGS_DEFAULTS)
    # Only keep known keys from stored file
    for key in _SYSTEM_SETTINGS_DEFAULTS.keys():
        if key in raw:
            settings[key] = raw[key]

    for key in _SYSTEM_SETTINGS_ENABLE_KEYS:
        settings[key] = _normalize_enable_disable(settings.get(key), _SYSTEM_SETTINGS_DEFAULTS[key])

    temp_enabled = settings.get("tempTolerance") == "Enable"
    settings["tempToleranceValue"] = _normalize_temp_tolerance_value(
        settings.get("tempToleranceValue"), temp_enabled
    )
    print_enabled = settings.get("printInterval") == "Enable"
    settings["printIntervalUnit"] = _normalize_print_interval_unit(settings.get("printIntervalUnit"))
    settings["printIntervalValue"] = _normalize_print_interval_value(
        settings.get("printIntervalValue"),
        print_enabled,
        settings.get("printIntervalUnit"),
    )

    return settings


def save_system_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Save Dissolution instrument system settings."""
    if not isinstance(settings, dict):
        settings = {}
    merged = get_system_settings()
    for key in _SYSTEM_SETTINGS_DEFAULTS.keys():
        if key in settings:
            merged[key] = settings[key]

    for key in _SYSTEM_SETTINGS_ENABLE_KEYS:
        merged[key] = _normalize_enable_disable(merged.get(key), _SYSTEM_SETTINGS_DEFAULTS[key])

    temp_enabled = merged.get("tempTolerance") == "Enable"
    merged["tempToleranceValue"] = _normalize_temp_tolerance_value(
        merged.get("tempToleranceValue"), temp_enabled
    )
    print_enabled = merged.get("printInterval") == "Enable"
    merged["printIntervalUnit"] = _normalize_print_interval_unit(merged.get("printIntervalUnit"))
    if print_enabled:
        raw_val = merged.get("printIntervalValue")
        if raw_val is None or raw_val == "":
            raise ValueError(
                "Print interval must be between 00:05 and 59:00 (MM:SS)."
            )
        if _print_interval_to_seconds(raw_val, merged.get("printIntervalUnit")) is None:
            raise ValueError(
                "Print interval must be between 00:05 and 59:00 (MM:SS)."
            )
    merged["printIntervalValue"] = _normalize_print_interval_value(
        merged.get("printIntervalValue"),
        print_enabled,
        merged.get("printIntervalUnit"),
    )

    path = _get_storage_path("systemSettings.json")
    payload = {k: merged[k] for k in _SYSTEM_SETTINGS_DEFAULTS.keys()}
    _save_json_file(path, payload)
    return payload


# =================== WAKEUP SCHEDULE ==========================


_WAKEUP_DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_WAKEUP_SCHEDULE_DEFAULTS = {
    "enabled": False,
    "wakeupTime": "",
    "targetTemperature": None,
    "days": [],
    "lastFiredDate": "",
    "lastFiredTime": "",
}


def _normalize_wakeup_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    # Accept H:MM or HH:MM
    parts = text.split(":")
    if len(parts) != 2:
        return ""
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except (TypeError, ValueError):
        return ""
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return ""
    return f"{hour:02d}:{minute:02d}"


def _normalize_wakeup_days(value: Any) -> list:
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    seen = set()
    for item in value:
        key = str(item or "").strip().lower()
        if key in _WAKEUP_DAY_KEYS and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def get_wakeup_schedule() -> Dict[str, Any]:
    """Get Dissolution wakeup / auto-heat schedule."""
    path = _get_storage_path("wakeupSchedule.json")
    raw = _load_json_file(path, default={})
    if not isinstance(raw, dict):
        raw = {}
    settings = dict(_WAKEUP_SCHEDULE_DEFAULTS)
    if "enabled" in raw:
        settings["enabled"] = bool(raw.get("enabled"))
    settings["wakeupTime"] = _normalize_wakeup_time(raw.get("wakeupTime", settings["wakeupTime"]))
    settings["days"] = _normalize_wakeup_days(raw.get("days", settings["days"]))
    settings["lastFiredDate"] = str(raw.get("lastFiredDate") or "")[:10]
    settings["lastFiredTime"] = _normalize_wakeup_time(raw.get("lastFiredTime") or "")

    temp_raw = raw.get("targetTemperature", settings["targetTemperature"])
    if temp_raw is None or temp_raw == "":
        settings["targetTemperature"] = None
    else:
        try:
            temp = float(temp_raw)
            settings["targetTemperature"] = max(20.0, min(50.0, temp))
        except (TypeError, ValueError):
            settings["targetTemperature"] = None
    return settings


def save_wakeup_schedule(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Save Dissolution wakeup / auto-heat schedule."""
    if not isinstance(settings, dict):
        settings = {}
    merged = get_wakeup_schedule()
    if "enabled" in settings:
        merged["enabled"] = bool(settings.get("enabled"))
    if "wakeupTime" in settings:
        merged["wakeupTime"] = _normalize_wakeup_time(settings.get("wakeupTime"))
    if "days" in settings:
        merged["days"] = _normalize_wakeup_days(settings.get("days"))
    if "targetTemperature" in settings:
        temp_raw = settings.get("targetTemperature")
        if temp_raw is None or temp_raw == "":
            merged["targetTemperature"] = None
        else:
            try:
                temp = float(temp_raw)
                merged["targetTemperature"] = max(20.0, min(50.0, temp))
            except (TypeError, ValueError):
                merged["targetTemperature"] = None
    if "lastFiredDate" in settings:
        merged["lastFiredDate"] = str(settings.get("lastFiredDate") or "")[:10]
    if "lastFiredTime" in settings:
        merged["lastFiredTime"] = _normalize_wakeup_time(settings.get("lastFiredTime") or "")

    path = _get_storage_path("wakeupSchedule.json")
    payload = {
        "enabled": bool(merged.get("enabled")),
        "wakeupTime": merged.get("wakeupTime") or "",
        "targetTemperature": merged.get("targetTemperature"),
        "days": list(merged.get("days") or []),
        "lastFiredDate": str(merged.get("lastFiredDate") or "")[:10],
        "lastFiredTime": _normalize_wakeup_time(merged.get("lastFiredTime") or ""),
    }
    _save_json_file(path, payload)
    return payload


def mark_wakeup_fired(fired_date: str, fired_time: str) -> Dict[str, Any]:
    """Remember that this calendar day and clock time already started the heater."""
    current = get_wakeup_schedule()
    current["lastFiredDate"] = str(fired_date or "")[:10]
    current["lastFiredTime"] = _normalize_wakeup_time(fired_time)
    return save_wakeup_schedule(current)


# =================== SESSION ==========================


def save_current_user(user: Dict[str, Any]):
    """Save current logged-in user session."""
    global _current_user
    _current_user = dict(user)
    session_path = _get_storage_path("current_user.json")
    _save_json_file(session_path, _current_user)


def get_current_user() -> Optional[Dict[str, Any]]:
    """Get current logged-in user."""
    global _current_user
    if _current_user:
        return _current_user
    session_path = _get_storage_path("current_user.json")
    _current_user = _load_json_file(session_path, default=None)
    return _current_user


def refresh_current_user_from_member() -> Optional[Dict[str, Any]]:
    """Reload role/permissions on the session from members.json (e.g. after admin grants access)."""
    cur = get_current_user()
    if not cur:
        return None
    username = str(cur.get("username") or "").strip()
    if not username:
        return cur
    if username.upper() == FACTORY_USERNAME.upper():
        return cur
    member = get_member_by_username(username)
    if not member:
        return cur
    updated = dict(cur)
    updated["id"] = member.get("id", cur.get("id"))
    updated["name"] = member.get("name", cur.get("name"))
    updated["role"] = member.get("role", cur.get("role"))
    updated["featureOverrides"] = member.get("featureOverrides")
    updated["permissionsVersion"] = member.get("permissionsVersion")
    save_current_user(updated)
    return updated


def clear_current_user():
    """Clear current user session."""
    global _current_user
    _current_user = None
    session_path = _get_storage_path("current_user.json")
    if session_path.exists():
        try:
            session_path.unlink()
        except Exception:
            pass


_SESSION_POWER_AUDIT_PENDING = "session_power_audit_pending.json"
_APP_CLEAN_STOP_FLAG = "app_clean_stop.flag"


def write_session_power_audit_pending(user: Dict[str, Any]):
    """Mark an open logged-in session for unclean-shutdown detection on next process start."""
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    payload = {
        "username": (user.get("username") or user.get("name") or "").strip(),
        "role": (user.get("role") or "").strip(),
        "ts_ms": int(datetime.now().timestamp() * 1000),
    }
    _save_json_file(path, payload)


def read_session_power_audit_pending() -> Optional[Dict[str, Any]]:
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    if not path.exists():
        return None
    data = _load_json_file(path, default=None)
    return data if isinstance(data, dict) else None


def delete_session_power_audit_pending():
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    if path.exists():
        try:
            path.unlink()
        except Exception:
            pass


def consume_app_clean_stop_flag() -> bool:
    """If the previous process exit was marked clean (SIGTERM/SIGINT), return True and remove the flag."""
    path = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    if not path.exists():
        return False
    try:
        path.unlink()
        return True
    except Exception:
        return False


def touch_app_clean_stop_flag():
    """Mark a clean application shutdown (best-effort; used to avoid false power-interruption audits)."""
    path = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except Exception:
        pass


# =================== TEST RUN DATA ==========================


def save_test_run_data(test_data: Dict[str, Any], compact: bool = True):
    """Save in-progress test checkpoint (compact JSON for fast USB writes)."""
    test_path = _get_storage_path("test_run.json")
    test_path.parent.mkdir(parents=True, exist_ok=True)
    with open(test_path, "w", encoding="utf-8") as f:
        if compact:
            json.dump(test_data, f, indent=None, separators=(",", ":"), ensure_ascii=False)
        else:
            json.dump(test_data, f, indent=2, ensure_ascii=False)


def get_test_run_data() -> Dict[str, Any]:
    """Get last test run data."""
    test_path = _get_storage_path("test_run.json")
    return _load_json_file(test_path, default={})


def clear_test_run_data() -> None:
    """Remove in-progress test run checkpoint (after normal complete/abort save)."""
    test_path = _get_storage_path("test_run.json")
    if test_path.exists():
        try:
            test_path.unlink()
        except Exception:
            pass


# =================== REPORT EXPORT SCHEDULE (24h purge) ==========================

REPORT_EXPORT_SCHEDULE_FILE = "report_export_schedule.json"
REPORT_EXPORT_PURGE_AFTER_MS = 24 * 60 * 60 * 1000


def _report_export_schedule_path() -> pathlib.Path:
    return _get_storage_path(REPORT_EXPORT_SCHEDULE_FILE)


def read_report_export_schedule() -> List[Dict[str, Any]]:
    path = _report_export_schedule_path()
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def write_report_export_schedule(batches: List[Dict[str, Any]]) -> None:
    path = _report_export_schedule_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(batches, f, indent=2, ensure_ascii=False)


def stage_report_export(report_ids: List[int], exporter_username: str, approver_username: str) -> Dict[str, Any]:
    import secrets
    import time
    ids = []
    for rid in report_ids or []:
        try:
            n = int(rid)
            if n > 0:
                ids.append(n)
        except (TypeError, ValueError):
            continue
    batch_id = secrets.token_hex(8)
    batch = {
        "id": batch_id,
        "reportIds": ids,
        "exporterUsername": (exporter_username or "").strip(),
        "approverUsername": (approver_username or "").strip(),
        "stagedAt": int(time.time() * 1000),
        "confirmedAt": None,
        "purged": False,
    }
    batches = read_report_export_schedule()
    batches.append(batch)
    write_report_export_schedule(batches)
    return batch


def confirm_report_export_batch(batch_id: str) -> Optional[Dict[str, Any]]:
    import time
    batches = read_report_export_schedule()
    found = None
    for b in batches:
        if str(b.get("id")) == str(batch_id):
            b["confirmedAt"] = int(time.time() * 1000)
            found = b
            break
    if found:
        write_report_export_schedule(batches)
    return found


def purge_report_files(report_id: int, reports_dir: pathlib.Path) -> None:
    """Remove PDF and text artifacts for a report id."""
    rid = int(report_id)
    patterns = [
        reports_dir / "report_{}.pdf".format(rid),
        reports_dir / "report_{}_a4.txt".format(rid),
        reports_dir / "report_{}_thermal.txt".format(rid),
    ]
    for p in patterns:
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass


def purge_due_report_exports(reports_dir: pathlib.Path, now_ms: Optional[int] = None) -> int:
    """Purge exported reports 24h after confirm. Returns count of reports removed."""
    import time
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    batches = read_report_export_schedule()
    if not batches:
        return 0
    total_removed = 0
    changed = False
    for b in batches:
        if b.get("purged"):
            continue
        confirmed = b.get("confirmedAt")
        if not confirmed:
            continue
        try:
            confirmed_ms = int(confirmed)
        except (TypeError, ValueError):
            continue
        if now_ms - confirmed_ms < REPORT_EXPORT_PURGE_AFTER_MS:
            continue
        for rid in b.get("reportIds") or []:
            try:
                rid_int = int(rid)
            except (TypeError, ValueError):
                continue
            if delete_report(rid_int):
                total_removed += 1
            purge_report_files(rid_int, reports_dir)
        b["purged"] = True
        b["purgedAt"] = now_ms
        changed = True
    if changed:
        write_report_export_schedule(batches)
    return total_removed
