# ==========================================================
# FILE: scripts/secret_scan.py
# PURPOSE: Zero-dependency CI secret scanner blocking leaked API keys/tokens
# PART OF FLOW: Step 6 of 6 (security gate in GitHub Actions)
# ==========================================================

from __future__ import annotations

import re
import sys
from pathlib import Path

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("gemini_key", re.compile(r"AIza[0-9A-Za-z_\-]{30,}")),
    ("groq_key", re.compile(r"gsk_[0-9A-Za-z]{25,}")),
    ("openai_like_key", re.compile(r"sk-[0-9A-Za-z]{32,}")),
    ("private_key_block", re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

_SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".hypothesis", ".agentproof_cache"}
_SKIP_EXTS = {".png", ".jpg", ".pdf", ".db", ".sqlite", ".pyc", ".whl"}


def scan_path(root: Path) -> list[str]:
    findings: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() in _SKIP_EXTS:
            continue
        if path.name == ".env":
            findings.append(f"{path}: real .env file should never be tracked")
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for label, rx in _SECRET_PATTERNS:
            if rx.search(text):
                findings.append(f"{path}: potential {label} detected")
    return findings


if __name__ == "__main__":
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    issues = scan_path(root)
    if issues:
        for item in issues:
            print(f"SECRET_SCAN_FAIL: {item}")
        sys.exit(1)
    print("SECRET_SCAN_OK: 0 secrets detected.")
