"""
Centralized configuration, atomic persistence, path-traversal protection,
and Docker/VM cgroup-aware resource telemetry for InstaFlow Studio.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import time
from typing import Any, Dict, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data")))
AUDIO_DIR = os.path.join(BASE_DIR, "audio_library")

ALLOWED_MEDIA_EXTS = {".mp4", ".mov", ".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm"}

STARTED_AT = time.time()
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def get_data_dir() -> str:
    """Returns active data directory (respecting runtime overrides in tests/containers)."""
    env_dir = os.environ.get("DATA_DIR", "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    return os.path.abspath(DATA_DIR)


def ensure_data_dirs() -> Dict[str, str]:
    """Creates all required persistent runtime directories under DATA_DIR."""
    root = get_data_dir()
    dirs = {
        "data": root,
        "media": os.path.join(root, "media"),
        "references": os.path.join(root, "references"),
        "supoclip_clips": os.path.join(root, "supoclip_clips"),
        "supoclip_workspace": os.path.join(root, "supoclip_workspace"),
        "models": os.path.join(root, "models"),
    }
    for d in dirs.values():
        os.makedirs(d, exist_ok=True)
    os.makedirs(AUDIO_DIR, exist_ok=True)
    return dirs


def load_dotenv(env_path: Optional[str] = None, override: bool = False) -> Dict[str, str]:
    """Loads key=value pairs from .env into os.environ safely without shell execution."""
    target = env_path or os.path.join(BASE_DIR, ".env")
    loaded: Dict[str, str] = {}
    if not os.path.isfile(target):
        return loaded
    try:
        with open(target, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if not _ENV_KEY_RE.match(k):
                    continue
                v = v.strip()
                if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
                    v = v[1:-1]
                loaded[k] = v
                if v and (override or k not in os.environ or not os.environ.get(k, "").strip()):
                    os.environ[k] = v
    except Exception:
        pass
    return loaded


def update_env_vars(updates: Dict[str, str], env_path: Optional[str] = None) -> None:
    """Safely updates keys in .env atomically and syncs os.environ, rejecting newline injection."""
    target = env_path or os.path.join(BASE_DIR, ".env")
    cleaned: Dict[str, str] = {}
    for raw_k, raw_v in updates.items():
        k = str(raw_k or "").strip()
        if not _ENV_KEY_RE.match(k):
            raise ValueError(f"Invalid environment variable name: {k!r}")
        v = "" if raw_v is None else str(raw_v).strip()
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"Environment variable value for {k} contains invalid control characters.")
        cleaned[k] = v

    lines: list[str] = []
    if os.path.isfile(target):
        with open(target, "r", encoding="utf-8") as f:
            lines = f.readlines()

    remaining = dict(cleaned)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                val = remaining.pop(k)
                new_lines.append(f"{k}={val}\n")
                continue
        new_lines.append(line if line.endswith("\n") else line + "\n")

    for k, val in remaining.items():
        new_lines.append(f"{k}={val}\n")

    parent = os.path.dirname(os.path.abspath(target))
    os.makedirs(parent, exist_ok=True)
    tmp_path = os.path.join(parent, f".tmp_env_{os.getpid()}_{time.time_ns()}")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)
    os.replace(tmp_path, target)

    for k, val in cleaned.items():
        if val:
            os.environ[k] = val
        else:
            os.environ.pop(k, None)


def atomic_save_json(file_path: str, data: Any) -> None:
    """Writes JSON atomically via temp file + os.replace."""
    abs_target = os.path.abspath(file_path)
    parent = os.path.dirname(abs_target)
    os.makedirs(parent, exist_ok=True)
    tmp_file = os.path.join(parent, f".tmp_{os.path.basename(abs_target)}_{os.getpid()}_{time.time_ns()}")
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_file, abs_target)


def load_json_safe(file_path: str, default: Any = None) -> Any:
    """Loads JSON safely, returning a shallow copy of default if absent or invalid."""
    if not os.path.isfile(file_path):
        return [] if default is None else default
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return [] if default is None else default


def safe_resolve_under(base_dir: str, target_path: str, allow_base: bool = False) -> Optional[str]:
    """
    Resolves symlinks and verifies target_path resides strictly inside base_dir
    using os.path.commonpath (immune to sibling-prefix traversal).
    """
    if not base_dir or not target_path or "\x00" in str(target_path):
        return None
    try:
        real_base = os.path.realpath(base_dir)
        candidate = target_path if os.path.isabs(target_path) else os.path.join(real_base, target_path)
        real_target = os.path.realpath(candidate)
        if os.path.commonpath([real_base, real_target]) != real_base:
            return None
        if not allow_base and real_target == real_base:
            return None
        return real_target
    except Exception:
        return None


def sanitize_slug(raw: str, fallback: str = "account", max_len: int = 48) -> str:
    """Produces a filesystem-safe identifier slug."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(raw or "").strip().lstrip("@")).strip("_-").lower()
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len]


def sanitize_filename(raw: str, fallback: str = "upload") -> str:
    """Sanitizes an untrusted uploaded filename, stripping path traversal components."""
    base = os.path.basename(str(raw or "").replace("\\", "/")).strip()
    stem, ext = os.path.splitext(base)
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._-") or fallback
    safe_ext = re.sub(r"[^a-zA-Z0-9.]", "", ext.lower())[:10]
    return f"{safe_stem[:64]}{safe_ext}"


def _read_cgroup_memory_limit_bytes() -> Optional[int]:
    for path in (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    ):
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as f:
                    raw = f.read().strip()
                if raw and raw != "max":
                    val = int(raw)
                    if 0 < val < (1 << 50):
                        return val
        except Exception:
            pass
    return None


def _read_proc_meminfo_kb() -> tuple[Optional[int], Optional[int]]:
    total_kb: Optional[int] = None
    avail_kb: Optional[int] = None
    try:
        if os.path.isfile("/proc/meminfo"):
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        total_kb = int(line.split()[1])
                    elif line.startswith("MemAvailable:"):
                        avail_kb = int(line.split()[1])
    except Exception:
        pass
    return total_kb, avail_kb


def is_low_memory_host() -> bool:
    """Detects <= 2.2 GB RAM VMs or memory-capped Docker containers."""
    override = os.environ.get("LOW_MEMORY_MODE", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False

    cg_limit = _read_cgroup_memory_limit_bytes()
    if cg_limit is not None:
        return cg_limit < 2_250_000_000

    total_kb, _ = _read_proc_meminfo_kb()
    if total_kb is not None:
        return total_kb < 2_200_000
    return False


def effective_cpu_count() -> int:
    """Returns effective vCPU count honoring LOW_CPU_MODE and Docker cgroup v2 cpu.max."""
    override = os.environ.get("LOW_CPU_MODE", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return 1
    try:
        cpu_max = "/sys/fs/cgroup/cpu.max"
        if os.path.isfile(cpu_max):
            with open(cpu_max, "r", encoding="utf-8") as f:
                parts = f.read().strip().split()
            if len(parts) == 2 and parts[0] != "max":
                quota = int(parts[0])
                period = max(1, int(parts[1]))
                return max(1, math.ceil(quota / period))
    except Exception:
        pass
    return max(1, int(os.cpu_count() or 2))


def get_system_telemetry() -> Dict[str, Any]:
    """Collects cross-platform CPU, memory, disk, and uptime telemetry for the local host/container."""
    import platform

    cpus = effective_cpu_count()
    load_1m: Optional[float] = None
    try:
        if hasattr(os, "getloadavg"):
            load_1m = round(os.getloadavg()[0], 2)
    except Exception:
        load_1m = None

    cg_limit = _read_cgroup_memory_limit_bytes()
    total_kb, avail_kb = _read_proc_meminfo_kb()
    ram_total_mb: Optional[int] = None
    ram_used_mb: Optional[int] = None
    ram_pct: Optional[float] = None

    if cg_limit is not None:
        ram_total_mb = round(cg_limit / (1024 * 1024))
        for cur_path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
            if os.path.isfile(cur_path):
                try:
                    with open(cur_path, "r", encoding="utf-8") as f:
                        cur_b = int(f.read().strip())
                    ram_used_mb = round(cur_b / (1024 * 1024))
                    if ram_total_mb > 0:
                        ram_pct = round(min(100.0, (ram_used_mb / ram_total_mb) * 100.0), 1)
                    break
                except Exception:
                    pass
    elif total_kb:
        ram_total_mb = round(total_kb / 1024)
        if avail_kb is not None:
            ram_used_mb = round(max(0, total_kb - avail_kb) / 1024)
            ram_pct = round((ram_used_mb / max(1, ram_total_mb)) * 100.0, 1)

    data_root = get_data_dir()
    os.makedirs(data_root, exist_ok=True)
    disk_total_gb: Optional[float] = None
    disk_used_gb: Optional[float] = None
    disk_free_gb: Optional[float] = None
    disk_pct: Optional[float] = None
    try:
        du = shutil.disk_usage(data_root)
        disk_total_gb = round(du.total / (1024 ** 3), 1)
        disk_used_gb = round(du.used / (1024 ** 3), 1)
        disk_free_gb = round(du.free / (1024 ** 3), 1)
        disk_pct = round((du.used / max(1, du.total)) * 100.0, 1)
    except Exception:
        pass

    return {
        "os": platform.system(),
        "arch": platform.machine(),
        "profile": os.environ.get("INSTAFLOW_PROFILE", "lite").strip().lower() or "lite",
        "cpu_count": cpus,
        "load_1m": load_1m,
        "ram_total_mb": ram_total_mb,
        "ram_used_mb": ram_used_mb,
        "ram_pct": ram_pct,
        "disk_total_gb": disk_total_gb,
        "disk_used_gb": disk_used_gb,
        "disk_free_gb": disk_free_gb,
        "disk_pct": disk_pct,
        "low_memory_mode": is_low_memory_host(),
        "uptime_sec": int(max(0.0, time.time() - STARTED_AT)),
    }


load_dotenv()
ensure_data_dirs()
