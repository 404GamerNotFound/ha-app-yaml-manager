"""Home Assistant update entity overview and install actions."""

from __future__ import annotations

import json
import base64
import hashlib
import os
import re
import shutil
import socket
import struct
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any

try:
    from .errors import ApiError
except ImportError:  # pragma: no cover - direct execution in the app container
    from errors import ApiError


HISTORY_LIMIT = 40
SESSION_LIMIT = 80
PLAN_LIMIT = 100
UPDATE_ENTITY_PATTERN = re.compile(r"^update\.[A-Za-z0-9_]+$")
history_lock = threading.RLock()
plan_lock = threading.RLock()
session_lock = threading.RLock()
_scheduler_started = False
_scheduler_guard = threading.Lock()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed.astimezone(timezone.utc)


def _history_path(backend: Any):
    return backend.DATA_ROOT / "update_history.json"


def _plan_path(backend: Any):
    return backend.DATA_ROOT / "update_plan.json"


def _sessions_path(backend: Any):
    return backend.DATA_ROOT / "update_sessions.json"


def _report_path(backend: Any):
    return backend.DATA_ROOT / "maintenance-report.md"


def _json_file(path: Any, fallback: dict[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return fallback
    return data if isinstance(data, dict) else fallback


def _save_json(backend: Any, path: Any, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backend.atomic_write_path(
        path,
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
    )


def _clean_string(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _version(value: Any) -> str:
    text = _clean_string(value)
    return "" if text.casefold() in {"", "none", "null", "unknown", "unavailable"} else text


def _load_history(backend: Any) -> dict[str, Any]:
    data = _json_file(_history_path(backend), {"entities": {}})
    if not isinstance(data, dict) or not isinstance(data.get("entities"), dict):
        return {"entities": {}}
    return data


def _save_history(backend: Any, history: dict[str, Any]) -> None:
    _save_json(backend, _history_path(backend), history)


def _load_plan(backend: Any) -> dict[str, Any]:
    data = _json_file(_plan_path(backend), {"jobs": []})
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        jobs = []
    return {"jobs": [job for job in jobs if isinstance(job, dict)][:PLAN_LIMIT]}


def _save_plan(backend: Any, plan: dict[str, Any]) -> None:
    jobs = [job for job in plan.get("jobs", []) if isinstance(job, dict)]
    jobs.sort(key=lambda item: str(item.get("runAt") or ""))
    _save_json(backend, _plan_path(backend), {"jobs": jobs[:PLAN_LIMIT]})


def _load_sessions(backend: Any) -> dict[str, Any]:
    data = _json_file(_sessions_path(backend), {"sessions": []})
    sessions = data.get("sessions")
    if not isinstance(sessions, list):
        sessions = []
    sessions = [session for session in sessions if isinstance(session, dict)]
    sessions.sort(key=lambda item: str(item.get("startedAt") or item.get("createdAt") or ""), reverse=True)
    return {"sessions": sessions[:SESSION_LIMIT]}


def _save_sessions(backend: Any, sessions: dict[str, Any]) -> None:
    entries = [session for session in sessions.get("sessions", []) if isinstance(session, dict)]
    entries.sort(key=lambda item: str(item.get("startedAt") or item.get("createdAt") or ""), reverse=True)
    _save_json(backend, _sessions_path(backend), {"sessions": entries[:SESSION_LIMIT]})


def _new_id(prefix: str) -> str:
    return f"{prefix}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{time.time_ns() % 1_000_000:06d}"


def _registry_index(entity_registry: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(entity_registry, list):
        return {}
    return {
        item["entity_id"]: item
        for item in entity_registry
        if isinstance(item, dict) and isinstance(item.get("entity_id"), str)
    }


def _title(entity_id: str, attributes: dict[str, Any], registry_entry: dict[str, Any]) -> str:
    for key in ("title", "friendly_name", "name"):
        value = _clean_string(attributes.get(key))
        if value:
            return value
    for key in ("name", "original_name"):
        value = _clean_string(registry_entry.get(key))
        if value:
            return value
    return entity_id.removeprefix("update.").replace("_", " ").title()


def _classify_update(
    entity_id: str,
    attributes: dict[str, Any],
    registry_entry: dict[str, Any],
) -> str:
    platform = _clean_string(registry_entry.get("platform")).casefold()
    haystack = " ".join(
        [
            entity_id,
            platform,
            _clean_string(registry_entry.get("unique_id")),
            _clean_string(registry_entry.get("translation_key")),
            _clean_string(attributes.get("title")),
            _clean_string(attributes.get("friendly_name")),
            _clean_string(attributes.get("release_url")),
        ]
    ).casefold()
    return "hacs" if platform == "hacs" or re.search(r"(^|[^a-z0-9])hacs([^a-z0-9]|$)", haystack) else "app"


def _source_label(kind: str, registry_entry: dict[str, Any]) -> str:
    platform = _clean_string(registry_entry.get("platform"))
    if kind == "hacs":
        return "HACS"
    if platform.casefold() in {"hassio", "supervisor"}:
        return "Home Assistant Supervisor"
    return platform or "Home Assistant"


def _status(state: str, has_update: bool) -> str:
    normalized = state.casefold()
    if normalized in {"unavailable", "unknown"}:
        return normalized
    return "available" if has_update else "current"


def _version_parts(value: str) -> tuple[int, int, int, str] | None:
    text = value.strip()
    match = re.search(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?([A-Za-z0-9_.+-]*)", text)
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2) or 0),
        int(match.group(3) or 0),
        match.group(4) or "",
    )


def _risk_for_versions(
    installed_version: str,
    latest_version: str,
    release_summary: str,
    release_url: str,
) -> dict[str, str]:
    if not latest_version or not installed_version or installed_version == latest_version:
        return {"level": "low", "label": "Niedrig", "reason": "Kein Versionssprung erkannt.", "changeType": "none"}
    installed = _version_parts(installed_version)
    latest = _version_parts(latest_version)
    if not installed or not latest:
        level = "medium"
        reason = "Versionsnummern sind nicht eindeutig vergleichbar."
        change_type = "unknown"
    elif latest[0] > installed[0]:
        level = "high"
        reason = "Major-Version steigt."
        change_type = "major"
    elif latest[1] > installed[1]:
        level = "medium"
        reason = "Minor-Version steigt."
        change_type = "minor"
    elif latest[2] > installed[2]:
        level = "low"
        reason = "Patch-Version steigt."
        change_type = "patch"
    else:
        level = "medium"
        reason = "Versionssprung ist ungewöhnlich oder rückwärtsgerichtet."
        change_type = "unknown"
    if level == "low" and not release_url and not release_summary:
        level = "medium"
        reason = f"{reason} Es fehlen Release-Informationen."
    if latest and (latest[3] or "beta" in latest_version.casefold() or "rc" in latest_version.casefold()):
        level = "high"
        reason = "Zielversion wirkt wie Pre-Release oder Release Candidate."
    return {
        "level": level,
        "label": {"low": "Niedrig", "medium": "Mittel", "high": "Hoch"}[level],
        "reason": reason,
        "changeType": change_type,
    }


def _normalize_update(
    item: dict[str, Any],
    registry: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    entity_id = _clean_string(item.get("entity_id"))
    if not UPDATE_ENTITY_PATTERN.fullmatch(entity_id):
        return None
    attributes = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
    registry_entry = registry.get(entity_id, {})
    installed_version = _version(attributes.get("installed_version"))
    latest_version = _version(attributes.get("latest_version"))
    skipped_version = _version(attributes.get("skipped_version"))
    state = _clean_string(item.get("state")).casefold()
    has_update = state == "on" or bool(
        installed_version and latest_version and installed_version != latest_version
    )
    kind = _classify_update(entity_id, attributes, registry_entry)
    in_progress = attributes.get("in_progress")
    risk = _risk_for_versions(
        installed_version,
        latest_version,
        _clean_string(attributes.get("release_summary")),
        _clean_string(attributes.get("release_url")),
    )
    return {
        "entityId": entity_id,
        "title": _title(entity_id, attributes, registry_entry),
        "kind": kind,
        "kindLabel": "HACS Integration" if kind == "hacs" else "App / Add-on",
        "source": _source_label(kind, registry_entry),
        "platform": _clean_string(registry_entry.get("platform")),
        "state": state,
        "status": _status(state, has_update),
        "hasUpdate": has_update,
        "canInstall": has_update and state not in {"unavailable", "unknown"} and not bool(in_progress),
        "installedVersion": installed_version,
        "latestVersion": latest_version,
        "skippedVersion": skipped_version,
        "releaseSummary": _clean_string(attributes.get("release_summary")),
        "releaseUrl": _clean_string(attributes.get("release_url")),
        "deviceClass": _clean_string(attributes.get("device_class")),
        "inProgress": in_progress,
        "risk": risk,
    }


def _history_signature(entry: dict[str, Any]) -> tuple[Any, ...]:
    return (
        entry.get("state"),
        entry.get("installedVersion"),
        entry.get("latestVersion"),
        entry.get("skippedVersion"),
        entry.get("releaseUrl"),
    )


def _history_entry(update: dict[str, Any], observed_at: str) -> dict[str, Any]:
    return {
        "observedAt": observed_at,
        "lastSeenAt": observed_at,
        "state": update["state"],
        "installedVersion": update["installedVersion"],
        "latestVersion": update["latestVersion"],
        "skippedVersion": update["skippedVersion"],
        "releaseUrl": update["releaseUrl"],
    }


def _record_history(backend: Any, updates: list[dict[str, Any]], observed_at: str) -> dict[str, Any]:
    with history_lock:
        history = _load_history(backend)
        entities = history.setdefault("entities", {})
        changed = False
        for update in updates:
            entity_id = update["entityId"]
            entries = entities.setdefault(entity_id, [])
            if not isinstance(entries, list):
                entries = []
                entities[entity_id] = entries
            next_entry = _history_entry(update, observed_at)
            if entries and isinstance(entries[0], dict) and _history_signature(entries[0]) == _history_signature(next_entry):
                if entries[0].get("lastSeenAt") != observed_at:
                    entries[0]["lastSeenAt"] = observed_at
                    changed = True
            else:
                entries.insert(0, next_entry)
                changed = True
            if len(entries) > HISTORY_LIMIT:
                del entries[HISTORY_LIMIT:]
                changed = True
        if changed:
            _save_history(backend, history)
        return history


def _attach_history(update: dict[str, Any], history: dict[str, Any]) -> dict[str, Any]:
    entries = history.get("entities", {}).get(update["entityId"], [])
    clean_entries = [entry for entry in entries if isinstance(entry, dict)]
    return {**update, "history": clean_entries[:8]}


def _update_map(updates: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {update["entityId"]: update for update in updates}


def _record_session(backend: Any, session: dict[str, Any]) -> dict[str, Any]:
    with session_lock:
        sessions = _load_sessions(backend)
        sessions["sessions"] = [session, *sessions["sessions"]]
        _save_sessions(backend, sessions)
    return session


def _session_summary(session: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": session.get("id"),
        "status": session.get("status"),
        "entityId": session.get("entityId"),
        "title": session.get("title"),
        "targetVersion": session.get("targetVersion"),
        "startedAt": session.get("startedAt"),
        "completedAt": session.get("completedAt"),
        "message": session.get("message"),
        "source": session.get("source"),
        "risk": session.get("risk"),
    }


def _reconcile_sessions(backend: Any, updates: list[dict[str, Any]]) -> dict[str, Any]:
    update_by_id = _update_map(updates)
    with session_lock:
        sessions = _load_sessions(backend)
        changed = False
        for session in sessions["sessions"]:
            if session.get("status") not in {"started", "running"}:
                continue
            update = update_by_id.get(str(session.get("entityId") or ""))
            if not update:
                continue
            target = _version(session.get("targetVersion"))
            installed = update.get("installedVersion") or ""
            if not update.get("hasUpdate") and (not target or target == installed):
                session["status"] = "completed"
                session["completedAt"] = _now()
                session["message"] = f"{update['title']} ist auf {installed or 'die Zielversion'} aktualisiert."
                changed = True
        if changed:
            _save_sessions(backend, sessions)
        return sessions


def _sort_key(update: dict[str, Any]) -> tuple[int, str]:
    return (0 if update["hasUpdate"] else 1, update["title"].casefold())


def update_sessions(backend: Any) -> dict[str, Any]:
    sessions = _load_sessions(backend)["sessions"]
    return {"count": len(sessions), "sessions": sessions}


def update_plan(backend: Any) -> dict[str, Any]:
    with plan_lock:
        plan = _load_plan(backend)
    jobs = sorted(plan["jobs"], key=lambda item: str(item.get("runAt") or ""))
    return {
        "count": len(jobs),
        "pending": sum(job.get("status") == "pending" for job in jobs),
        "jobs": jobs,
    }


def _latest_backup(entries: list[dict[str, Any]], backup_type: str | None = None) -> dict[str, Any] | None:
    candidates = [
        entry for entry in entries
        if isinstance(entry, dict) and (backup_type is None or entry.get("type") == backup_type)
    ]
    candidates.sort(key=lambda item: str(item.get("created") or ""), reverse=True)
    return candidates[0] if candidates else None


def rollback_guidance(backend: Any, raw_entity_id: Any = "") -> dict[str, Any]:
    entity_id = _clean_string(raw_entity_id)
    backups = backend.backup_overview()
    sessions = update_sessions(backend)["sessions"]
    if entity_id:
        sessions = [session for session in sessions if session.get("entityId") == entity_id]
    latest_session = sessions[0] if sessions else None
    latest_snapshot = _latest_backup(backups.get("backups", []), "snapshot")
    latest_file_backup = _latest_backup(backups.get("backups", []), "file")
    latest_database_backup = _latest_backup(backups.get("databaseBackups", []))
    steps = [
        "Release-Notizen und die betroffene Integration prüfen.",
        "Bei Core-/Add-on-/HACS-Problemen den letzten Snapshot im Backup-Center wiederherstellen.",
        "Bei YAML-/Package-Problemen lokale Backups oder Git-Historie verwenden.",
    ]
    if latest_database_backup:
        steps.append("Recorder-Datenbank nur separat zurückkopieren, wenn ein Datenbankproblem bestätigt ist.")
    return {
        "entityId": entity_id,
        "latestSession": _session_summary(latest_session) if latest_session else None,
        "latestSnapshot": latest_snapshot,
        "latestFileBackup": latest_file_backup,
        "latestDatabaseBackup": latest_database_backup,
        "backupSummary": backups.get("summary", {}),
        "steps": steps,
    }


def _check(status: str, title: str, message: str, details: Any = None) -> dict[str, Any]:
    result = {"status": status, "title": title, "message": message}
    if details is not None:
        result["details"] = details
    return result


def pre_update_check(backend: Any, raw_entity_id: Any = "") -> dict[str, Any]:
    entity_id = _clean_string(raw_entity_id)
    overview = update_overview(backend, record_history=False, include_related=False)
    update = next((item for item in overview.get("updates", []) if item.get("entityId") == entity_id), None)
    checks: list[dict[str, Any]] = []
    if not overview.get("available"):
        checks.append(_check("error", "Home Assistant API", overview.get("message", "Nicht verfügbar.")))
    elif entity_id and not update:
        checks.append(_check("error", "Update-Entity", f"{entity_id} wurde nicht gefunden."))
    elif update and not update.get("hasUpdate"):
        checks.append(_check("warning", "Update-Entity", "Für diese Entity ist aktuell kein Update offen."))
    else:
        checks.append(_check("ok", "Update-Entity", "Update-Entity ist verfügbar."))

    ha_check = backend.check_home_assistant_configuration()
    checks.append(
        _check(
            "ok" if ha_check.get("valid") else "error" if ha_check.get("valid") is False else "warning",
            "Home-Assistant-Konfiguration",
            ha_check.get("message") or "Konfigurationsstatus unbekannt.",
            ha_check,
        )
    )

    backups = backend.backup_overview()
    backup_summary = backups.get("summary", {})
    if backup_summary.get("errors", 0):
        checks.append(_check("error", "Backup-Integrität", f"{backup_summary.get('errors')} Backup-Fehler gefunden.", backup_summary))
    elif backup_summary.get("snapshots", 0):
        checks.append(_check("ok", "Backup", f"{backup_summary.get('snapshots')} Snapshots verfügbar.", backup_summary))
    elif backup_summary.get("backups", 0):
        checks.append(_check("warning", "Backup", "Datei-Backups vorhanden, aber kein vollständiger Snapshot.", backup_summary))
    else:
        checks.append(_check("error", "Backup", "Vor Updates ist mindestens ein Backup oder Snapshot erforderlich.", backup_summary))

    remote = backend.git_remote_status()
    if not remote.get("available", True):
        checks.append(_check("warning", "Git", remote.get("message", "Git-Status nicht verfügbar."), remote))
    elif remote.get("dirty"):
        checks.append(_check("error", "Git", "Es gibt ungespeicherte Git-Änderungen in configuration.yaml oder packages.", remote))
    elif remote.get("diverged"):
        checks.append(_check("warning", "Git", "Remote und lokaler Branch sind divergiert.", remote))
    else:
        checks.append(_check("ok", "Git", "Git-Arbeitsstand ist sauber genug für Updates.", remote))

    usage = shutil.disk_usage(str(backend.DATA_ROOT))
    free_mib = usage.free // 1024 // 1024
    if free_mib < 512:
        checks.append(_check("error", "Speicherplatz", f"Nur {free_mib} MiB frei."))
    elif free_mib < 2048:
        checks.append(_check("warning", "Speicherplatz", f"{free_mib} MiB frei."))
    else:
        checks.append(_check("ok", "Speicherplatz", f"{free_mib} MiB frei."))

    database = backend.database_health()
    if database.get("available") and database.get("quickCheck") == "ok":
        checks.append(_check("ok", "Recorder-Datenbank", "SQLite quick_check ist OK.", database.get("summary", {})))
    elif database.get("available"):
        checks.append(_check("warning", "Recorder-Datenbank", f"quick_check: {database.get('quickCheck')}", database))
    else:
        checks.append(_check("warning", "Recorder-Datenbank", database.get("message", "Datenbank nicht verfügbar."), database))

    risk = update.get("risk") if update else None
    if risk:
        checks.append(
            _check(
                "warning" if risk.get("level") == "high" else "ok",
                "Update-Risiko",
                f"{risk.get('label')}: {risk.get('reason')}",
                risk,
            )
        )

    errors = sum(check["status"] == "error" for check in checks)
    warnings = sum(check["status"] == "warning" for check in checks)
    return {
        "ready": errors == 0,
        "status": "error" if errors else "warning" if warnings else "ok",
        "entityId": entity_id,
        "title": update.get("title") if update else "",
        "checkedAt": _now(),
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "risk": risk,
    }


def update_overview(
    backend: Any,
    record_history: bool = True,
    include_related: bool = True,
) -> dict[str, Any]:
    observed_at = _now()
    plan = update_plan(backend)
    sessions = update_sessions(backend)
    try:
        states = backend.home_assistant_request("states")
    except ApiError as exc:
        return {
            "available": False,
            "message": exc.message,
            "updatedAt": observed_at,
            "summary": {"total": 0, "available": 0, "apps": 0, "hacs": 0},
            "updates": [],
            "apps": [],
            "hacs": [],
            "plan": plan,
            "sessions": sessions,
            "rollback": rollback_guidance(backend) if include_related else {},
        }
    if not isinstance(states, list):
        states = []
    try:
        entity_registry = backend.home_assistant_request("config/entity_registry/list")
    except ApiError:
        entity_registry = []
    registry = _registry_index(entity_registry)
    updates = [
        update
        for update in (
            _normalize_update(item, registry)
            for item in states
            if isinstance(item, dict)
        )
        if update is not None
    ]
    updates.sort(key=_sort_key)
    history = _record_history(backend, updates, observed_at) if record_history else _load_history(backend)
    updates = [_attach_history(update, history) for update in updates]
    sessions = _reconcile_sessions(backend, updates)
    apps = [update for update in updates if update["kind"] == "app"]
    hacs = [update for update in updates if update["kind"] == "hacs"]
    return {
        "available": True,
        "message": "Update-Entitaeten wurden geladen.",
        "updatedAt": observed_at,
        "summary": {
            "total": len(updates),
            "available": sum(update["hasUpdate"] for update in updates),
            "apps": len(apps),
            "appUpdates": sum(update["hasUpdate"] for update in apps),
            "hacs": len(hacs),
            "hacsUpdates": sum(update["hasUpdate"] for update in hacs),
        },
        "updates": updates,
        "apps": apps,
        "hacs": hacs,
        "plan": plan,
        "sessions": {"count": len(sessions["sessions"]), "sessions": sessions["sessions"]},
        "rollback": rollback_guidance(backend) if include_related else {},
    }


def install_update(backend: Any, body: dict[str, Any]) -> dict[str, Any]:
    entity_id = _clean_string(body.get("entityId") or body.get("entity_id"))
    if not UPDATE_ENTITY_PATTERN.fullmatch(entity_id):
        raise ApiError(HTTPStatus.BAD_REQUEST, "Eine gueltige update-Entity ist erforderlich.")
    source = _clean_string(body.get("source")) or "manual"
    started_at = _now()
    overview = update_overview(backend, record_history=True, include_related=False)
    update = next((item for item in overview.get("updates", []) if item.get("entityId") == entity_id), None)
    if not update:
        raise ApiError(HTTPStatus.NOT_FOUND, "Die Update-Entity wurde nicht gefunden.")
    backup_result = None
    if bool(body.get("backup")):
        backup_result = backend.create_backup_snapshot({"secretsMode": "none"})
    precheck = None
    if not bool(body.get("skipPrecheck")):
        precheck = pre_update_check(backend, entity_id)
        if not precheck.get("ready"):
            session = _record_session(
                backend,
                {
                    "id": _new_id("upd"),
                    "entityId": entity_id,
                    "title": update.get("title"),
                    "source": source,
                    "status": "blocked",
                    "startedAt": started_at,
                    "targetVersion": update.get("latestVersion"),
                    "installedVersion": update.get("installedVersion"),
                    "risk": update.get("risk"),
                    "precheck": precheck,
                    "backup": backup_result.get("snapshot") if isinstance(backup_result, dict) else None,
                    "message": "Pre-Update-Check blockiert das Update.",
                },
            )
            raise ApiError(
                HTTPStatus.CONFLICT,
                "Pre-Update-Check blockiert das Update.",
                {"precheck": precheck, "session": session},
            )
    payload: dict[str, Any] = {"entity_id": entity_id}
    version = _clean_string(body.get("version"))
    if version:
        payload["version"] = version
    if isinstance(body.get("backup"), bool):
        payload["backup"] = body["backup"]
    session: dict[str, Any] = {
        "id": _new_id("upd"),
        "entityId": entity_id,
        "title": update.get("title"),
        "kind": update.get("kind"),
        "source": source,
        "status": "started",
        "startedAt": started_at,
        "targetVersion": version or update.get("latestVersion"),
        "installedVersion": update.get("installedVersion"),
        "risk": update.get("risk"),
        "precheck": precheck,
        "backup": backup_result.get("snapshot") if isinstance(backup_result, dict) else None,
        "message": "Update wurde an Home Assistant übergeben.",
    }
    try:
        response = backend.home_assistant_request(
            "services/update/install",
            method="POST",
            payload=payload,
        )
    except ApiError as exc:
        session["status"] = "failed"
        session["completedAt"] = _now()
        session["message"] = exc.message
        _record_session(backend, session)
        raise
    session["response"] = response
    _record_session(backend, session)
    return {
        "available": True,
        "entityId": entity_id,
        "message": f"Update fuer {entity_id} wurde gestartet.",
        "response": response,
        "precheck": precheck,
        "session": session,
        "rollback": rollback_guidance(backend, entity_id),
    }


def schedule_update(backend: Any, body: dict[str, Any]) -> dict[str, Any]:
    entity_id = _clean_string(body.get("entityId") or body.get("entity_id"))
    if not UPDATE_ENTITY_PATTERN.fullmatch(entity_id):
        raise ApiError(HTTPStatus.BAD_REQUEST, "Eine gueltige update-Entity ist erforderlich.")
    run_at = _parse_iso(body.get("runAt"))
    if run_at is None:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Ein gueltiger Zeitpunkt ist erforderlich.")
    run_at_iso = run_at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    overview = update_overview(backend, record_history=False, include_related=False)
    update = next((item for item in overview.get("updates", []) if item.get("entityId") == entity_id), {})
    job = {
        "id": _new_id("plan"),
        "entityId": entity_id,
        "title": update.get("title") or entity_id,
        "kind": update.get("kind") or "",
        "targetVersion": update.get("latestVersion") or "",
        "runAt": run_at_iso,
        "createdAt": _now(),
        "status": "pending",
        "backup": bool(body.get("backup", True)),
        "strictPrecheck": body.get("strictPrecheck", True) is not False,
    }
    with plan_lock:
        plan = _load_plan(backend)
        plan["jobs"].append(job)
        _save_plan(backend, plan)
    return {"message": f"Update fuer {entity_id} wurde geplant.", "job": job, "plan": update_plan(backend)}


def cancel_scheduled_update(backend: Any, raw_id: Any) -> dict[str, Any]:
    job_id = _clean_string(raw_id)
    if not job_id:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Eine Planungs-ID ist erforderlich.")
    with plan_lock:
        plan = _load_plan(backend)
        before = len(plan["jobs"])
        plan["jobs"] = [
            job for job in plan["jobs"]
            if not (job.get("id") == job_id and job.get("status") == "pending")
        ]
        if len(plan["jobs"]) == before:
            raise ApiError(HTTPStatus.NOT_FOUND, "Geplantes Update wurde nicht gefunden.")
        _save_plan(backend, plan)
    return {"message": "Geplantes Update wurde entfernt.", "plan": update_plan(backend)}


def _run_due_scheduled_updates(backend: Any) -> None:
    now = datetime.now(timezone.utc)
    due: list[dict[str, Any]] = []
    with plan_lock:
        plan = _load_plan(backend)
        for job in plan["jobs"]:
            run_at = _parse_iso(job.get("runAt"))
            if job.get("status") == "pending" and run_at is not None and run_at <= now:
                job["status"] = "running"
                job["startedAt"] = _now()
                due.append(dict(job))
        if due:
            _save_plan(backend, plan)
    for job in due:
        status = "completed"
        message = ""
        session_id = ""
        try:
            result = install_update(
                backend,
                {
                    "entityId": job["entityId"],
                    "backup": bool(job.get("backup")),
                    "source": "scheduled",
                },
            )
            session_id = result.get("session", {}).get("id", "")
            message = result.get("message", "")
        except ApiError as exc:
            status = "failed"
            message = exc.message
            session_id = exc.details.get("session", {}).get("id", "") if isinstance(exc.details, dict) else ""
        with plan_lock:
            plan = _load_plan(backend)
            for saved in plan["jobs"]:
                if saved.get("id") == job.get("id"):
                    saved["status"] = status
                    saved["completedAt"] = _now()
                    saved["message"] = message
                    if session_id:
                        saved["sessionId"] = session_id
            _save_plan(backend, plan)


def _scheduler_loop(backend: Any) -> None:
    time.sleep(30)
    while True:
        try:
            _run_due_scheduled_updates(backend)
        except Exception as exc:  # pragma: no cover - background guard
            print(f"Update scheduler error: {exc!r}", flush=True)
        time.sleep(60)


def start_scheduler(backend: Any) -> None:
    global _scheduler_started
    with _scheduler_guard:
        if _scheduler_started:
            return
        _scheduler_started = True
    threading.Thread(
        target=_scheduler_loop,
        args=(backend,),
        name="ha-update-scheduler",
        daemon=True,
    ).start()


def _read_exact(connection: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            raise OSError("WebSocket-Verbindung wurde geschlossen.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _ws_read_json(connection: socket.socket) -> dict[str, Any]:
    while True:
        first, second = _read_exact(connection, 2)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", _read_exact(connection, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _read_exact(connection, 8))[0]
        mask = _read_exact(connection, 4) if masked else b""
        payload = _read_exact(connection, length) if length else b""
        if masked:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        if opcode == 9:
            _ws_send(connection, payload, opcode=10)
            continue
        if opcode == 8:
            raise OSError("WebSocket wurde geschlossen.")
        if opcode != 1:
            continue
        value = json.loads(payload.decode("utf-8"))
        return value if isinstance(value, dict) else {}


def _ws_send(connection: socket.socket, payload: bytes, opcode: int = 1) -> None:
    mask = os.urandom(4)
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length <= 125:
        header.append(0x80 | length)
    elif length <= 65535:
        header.extend([0x80 | 126])
        header.extend(struct.pack("!H", length))
    else:
        header.extend([0x80 | 127])
        header.extend(struct.pack("!Q", length))
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    connection.sendall(bytes(header) + mask + masked)


def _ws_send_json(connection: socket.socket, value: dict[str, Any]) -> None:
    _ws_send(connection, json.dumps(value, separators=(",", ":")).encode("utf-8"))


def _home_assistant_ws_command(command_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Home-Assistant-WebSocket ist lokal nicht verfuegbar.")
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    with socket.create_connection(("supervisor", 80), timeout=8) as connection:
        request = (
            "GET /core/websocket HTTP/1.1\r\n"
            "Host: supervisor\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        connection.sendall(request.encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response:
            response += connection.recv(4096)
            if len(response) > 16384:
                raise OSError("WebSocket-Handshake ist zu groß.")
        headers = response.decode("iso-8859-1", errors="replace").split("\r\n")
        if not headers or " 101 " not in headers[0]:
            raise OSError(headers[0] if headers else "WebSocket-Handshake fehlgeschlagen.")
        accept = ""
        for header in headers[1:]:
            name, _, value = header.partition(":")
            if name.casefold() == "sec-websocket-accept":
                accept = value.strip()
                break
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if accept != expected:
            raise OSError("WebSocket-Handshake wurde nicht bestätigt.")
        auth_required = _ws_read_json(connection)
        if auth_required.get("type") != "auth_required":
            raise OSError("Home Assistant erwartete keine Authentifizierung.")
        _ws_send_json(connection, {"type": "auth", "access_token": token})
        auth = _ws_read_json(connection)
        if auth.get("type") != "auth_ok":
            raise OSError(str(auth.get("message") or "Home Assistant WebSocket Auth fehlgeschlagen."))
        command = {"id": 1, "type": command_type}
        if payload:
            command.update(payload)
        _ws_send_json(connection, command)
        while True:
            result = _ws_read_json(connection)
            if result.get("id") == 1:
                if result.get("success") is False:
                    raise OSError(str(result.get("error") or "Home Assistant WebSocket-Befehl fehlgeschlagen."))
                return result


def _normalize_repair_issue(issue: dict[str, Any]) -> dict[str, Any]:
    return {
        "issueId": _clean_string(issue.get("issue_id") or issue.get("issueId") or issue.get("id")),
        "domain": _clean_string(issue.get("domain")),
        "severity": _clean_string(issue.get("severity")) or "warning",
        "translationKey": _clean_string(issue.get("translation_key") or issue.get("translationKey")),
        "isFixable": bool(issue.get("is_fixable") or issue.get("isFixable")),
        "created": _clean_string(issue.get("created")),
        "breaksInHaVersion": _clean_string(issue.get("breaks_in_ha_version") or issue.get("breaksInHaVersion")),
        "learnMoreUrl": _clean_string(issue.get("learn_more_url") or issue.get("learnMoreUrl")),
        "placeholderData": issue.get("placeholder_data") if isinstance(issue.get("placeholder_data"), dict) else {},
    }


def repair_issues(backend: Any) -> dict[str, Any]:
    try:
        response = _home_assistant_ws_command("repairs/list_issues")
    except (ApiError, OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        message = exc.message if isinstance(exc, ApiError) else str(exc)
        return {
            "available": False,
            "message": message or "Repair-Issues konnten nicht geladen werden.",
            "summary": {"total": 0, "fixable": 0, "critical": 0},
            "issues": [],
        }
    result = response.get("result")
    if isinstance(result, dict):
        raw_issues = result.get("issues", [])
    else:
        raw_issues = result
    issues = [
        _normalize_repair_issue(issue)
        for issue in raw_issues
        if isinstance(issue, dict)
    ]
    return {
        "available": True,
        "message": f"{len(issues)} Repair-Issues geladen.",
        "summary": {
            "total": len(issues),
            "fixable": sum(issue["isFixable"] for issue in issues),
            "critical": sum(issue["severity"] in {"critical", "error"} for issue in issues),
        },
        "issues": issues,
    }
