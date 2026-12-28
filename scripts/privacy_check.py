#!/usr/bin/env python3
"""
Privacy & Secret Hygiene Scanner for InstaFlow Studio.
Scans project files for accidental credentials, API tokens, private keys,
personal handles/IDs/IPs, and forbidden sensitive files before publishing.
Exits with code 0 when clean, 1 when any finding is detected.
"""

from __future__ import annotations

import base64
import os
import re
import sys
from typing import List, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)

SKIP_DIRS = {
    ".git",
    "data",
    "venv",
    ".venv",
    "__pycache__",
    "scratch",
    "node_modules",
    "models",
    "vendor",
    "extracted_flow",
    "flow_downloads",
    "supoclip_clips",
    "supoclip_workspace",
    "influencer_reference",
    "whop_edge_profile",
    "ext_user_data",
}

FORBIDDEN_FILENAMES = {
    ".env",
    "youtube_cookies.txt",
    "whop_creator_session.json",
    "whop_submissions.json",
    "whop_agent_config.json",
    "whop_agent_state.json",
    "whop_rules_cache.json",
    "used_whop_videos.json",
    "used_audio_history.json",
    "carousel_tray.json",
    "accounts.json",
    "watchlist.json",
    "watchlist_state.json",
    "supoclip_history.json",
    "used_pins.json",
    "deleted_posts.json",
    "followers_history.json",
    "media_source_map.json",
}

FORBIDDEN_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".onnx", ".pkl", ".npz", ".mp4", ".mov", ".mkv", ".webm", ".jpg", ".jpeg", ".webp", ".pdf"}

SECRET_REGEXES: List[Tuple[str, re.Pattern[str]]] = [
    ("Google API Key", re.compile(r"AIza[0-9A-Za-z\-_]{35}")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b")),
    ("Private Key Block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("OpenAI Key", re.compile(r"\bsk-(?:proj-)?[0-9A-Za-z\-_]{24,}\b")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Meta/IG Graph Token", re.compile(r"\b(?:IGAA|EAAG|EAA)[0-9A-Za-z\-_]{25,}\b")),
    ("Windows User Path", re.compile(r"C:\\\\?Users\\\\?[A-Za-z0-9._-]+", re.IGNORECASE)),
]

# Encoded private-data signatures so this scanner contains zero plaintext personal identifiers
_B64_BLOCKLIST = [
    "d2llbGs=",                          # local username
    "OTIuNS4xMDIuMjIy",                  # personal VM IP
    "Y2FfN01xanU2VHNKSnQ2",              # personal connected ID 1
    "Y2FfMmVCLV9CWGxCNDJy",              # personal connected ID 2
    "cm9ja2RvcmF0aGV0aGlyZA==",          # personal IG handle 1
    "a3kubGxpaWllZWU=",                  # personal IG handle 2
    "MjgyMjIyOTc5MDQwNzg2MTI=",          # personal IG user ID 1
    "Mjg2NzcxNTgzMjUyMTU3MjU=",          # personal IG user ID 2
    "d2hvcF93b3JrZXI=",                  # old remote dir
    "c3NoLWtleS0yMDI2",                  # old ssh key name
    "c3ludGhpZA==",                      # deleted watermark keyword
    "Y2ViZXVxX3N5bnRoaWRfYnlwYXNz",      # deleted bypass module
    "RGZ1NXFxY3pEajBU",                  # unrelated check
    "RGY1QXFjekRqMFQ=",                  # old IG shortcode
    "aW5zdGhvdXNl",                      # old repo name
    "a3lsaWU=",                          # old persona name
]

PRIVATE_LITERALS = [base64.b64decode(item).decode("utf-8") for item in _B64_BLOCKLIST]

BINARY_EXTENSIONS = {".mp3", ".mp4", ".mov", ".jpg", ".jpeg", ".png", ".webp", ".ico", ".zip", ".gz"}


def scan_directory(root_dir: str) -> List[str]:
    findings: List[str] = []
    root_abs = os.path.abspath(root_dir)

    for dirpath, dirnames, filenames in os.walk(root_abs):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            if fname == ".git":
                continue
            full_path = os.path.join(dirpath, fname)
            rel_path = os.path.relpath(full_path, root_abs).replace("\\", "/")
            low_name = fname.lower()
            ext = os.path.splitext(low_name)[1]

            if low_name in FORBIDDEN_FILENAMES or ext in FORBIDDEN_EXTENSIONS or low_name.startswith("id_rsa") or low_name.startswith("id_ed25519"):
                findings.append(f"[FORBIDDEN_FILE] {rel_path}")
                continue

            if ext in BINARY_EXTENSIONS:
                continue

            try:
                with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
            except Exception as exc:
                findings.append(f"[READ_ERROR] {rel_path}: {exc}")
                continue

            for lineno, line in enumerate(lines, start=1):
                for label, pattern in SECRET_REGEXES:
                    if pattern.search(line):
                        findings.append(f"[{label}] {rel_path}:{lineno}")
                low_line = line.lower()
                for literal in PRIVATE_LITERALS:
                    if literal in low_line:
                        findings.append(f"[PRIVATE_LITERAL] {rel_path}:{lineno} (matched blocklisted token)")
    return findings


def main() -> int:
    target = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else REPO_ROOT
    findings = scan_directory(target)
    if findings:
        print(f"Privacy scan FAILED with {len(findings)} finding(s):", file=sys.stderr)
        for f in findings:
            print(f"  - {f}", file=sys.stderr)
        return 1
    print(f"Privacy scan PASSED: 0 secrets or private identifiers found in {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
