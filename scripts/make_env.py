"""Write .env from .env.example with random secrets. The admin token is printed once and is not stored.

    python scripts/make_env.py [--out .env]
"""

from __future__ import annotations

import argparse
import hashlib
import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARK = "change-me"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def build(template: str) -> tuple[str, str]:
    """(.env text, admin token)."""
    admin, agent = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    fixed = {"AF_ADMIN_TOKEN_HASH": sha256(admin), "AF_AGENT_SERVICE_TOKEN": agent,
             "AF_AGENT_SERVICE_TOKEN_HASH": sha256(agent)}
    lines = []
    for line in template.splitlines():
        key, eq, value = line.partition("=")
        if eq and value == MARK and not line.startswith("#"):
            # hex: safe inside a database address without escaping; access keys of MinIO are at most 20 characters
            short = key.endswith("ACCESS_KEY") or key == "MINIO_ROOT_USER"
            line = f"{key}={fixed.get(key) or secrets.token_hex(10 if short else 20)}"
        lines.append(line)
    return "\n".join(lines) + "\n", admin


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=ROOT / ".env")
    out = ap.parse_args().out
    text, admin = build((ROOT / ".env.example").read_text(encoding="utf-8"))
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"{out} already exists and was not changed (new passwords would not match the database)")
        return 1
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"{out} is written. The admin token, shown only now:\n{admin}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
