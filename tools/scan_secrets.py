#!/usr/bin/env python3
"""Scan a directory for secrets before publishing it.

Exit code 0 = clean, 1 = something suspicious was found.

This is a convenience check, not a guarantee. Review the diff by eye as well.
"""
from __future__ import annotations

import argparse
import os
import re
import sys

# Patterns that should never appear in a public repository.
PATTERNS = [
    ("Xiaomi passToken", re.compile(r"V1:[A-Za-z0-9+/=_-]{16,}")),
    ("xiaomi resolved signature", re.compile(r"[?&]sign=[0-9a-f]{32,}")),
    ("xiaomi client_private", re.compile(r"[?&]client_private=[0-9a-f]{32,}")),
    ("xiaomi client_public", re.compile(r"[?&]client_public=[0-9a-f]{32,}")),
    ("xiaomi device_public", re.compile(r"[?&]device_public=[0-9a-f]{32,}")),
    ("ssecurity", re.compile(r"ssecurity[=:\s\"']+[0-9a-f]{16,}", re.I)),
    ("serviceToken", re.compile(r"serviceToken[=:\s\"']+[A-Za-z0-9]{16,}", re.I)),
    ("HA long-lived token", re.compile(r"\bey[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("generic password assignment", re.compile(
        r"(?i)\b(pass(word)?|secret|token|api[_-]?key)\b\s*[:=]\s*[\"'][^\"'\s]{12,}[\"']")),
]

# Files that are expected to look "secret-ish" because they document formats.
ALLOW = {
    "tools/scan_secrets.py",
    "README.md",
    "docs/protocol-notes.md",
}

SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".cache"}


def iter_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            yield path, rel


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", nargs="?", default=".")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    hits = []

    for path, rel in iter_files(root):
        if rel in ALLOW:
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except (UnicodeDecodeError, OSError):
            continue

        for lineno, line in enumerate(text.split("\n"), 1):
            for label, pattern in PATTERNS:
                if pattern.search(line):
                    hits.append((rel, lineno, label))

    if hits:
        print("POSSIBLE SECRETS FOUND:")
        for rel, lineno, label in hits:
            print(f"  {rel}:{lineno}  [{label}]")
        print()
        print("Remove or redact these before publishing.")
        return 1

    print(f"clean: no secrets matched in {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
