"""Write .env from .env.example with random secrets. The admin token is printed once and is not stored.

    python scripts/make_env.py [--out .env]
    python scripts/make_env.py --add-missing    after an update: add only the settings that .env does not have yet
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


def keys(text: str) -> dict[str, str]:
    pairs = (line.partition("=") for line in text.splitlines() if not line.lstrip().startswith("#"))
    return {k.strip(): v for k, eq, v in pairs if eq}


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


# A new value of these would not match what is already in use: the volume of the database, the storage, a second setting.
NOT_ALONE = {"POSTGRES_PASSWORD", "MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD", "AF_ADMIN_TOKEN_HASH",
             "AF_AGENT_SERVICE_TOKEN", "AF_AGENT_SERVICE_TOKEN_HASH"}


def missing(current: str, template: str) -> tuple[dict[str, str], list[str]]:
    """(settings to add, names the person has to restore themselves)."""
    have = keys(current)
    new = {k: v for k, v in keys(build(template)[0]).items() if k not in have}
    return {k: v for k, v in new.items() if k not in NOT_ALONE}, sorted(NOT_ALONE & set(new))


def add_missing(out: Path, template: str) -> int:
    current = out.read_text(encoding="utf-8")
    new, by_hand = missing(current, template)
    if new:
        with out.open("a", encoding="utf-8", newline="\n") as f:
            f.write(("" if current.endswith("\n") or not current else "\n")
                    + "\n# added by make_env.py --add-missing\n" + "".join(f"{k}={v}\n" for k, v in new.items()))
    print(f"added to {out}: {', '.join(new) or 'nothing, it is complete'}")
    if by_hand:
        print(f"missing, but a new value would not fit the running system, set them yourself: {', '.join(by_hand)}")
    return 1 if by_hand else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=ROOT / ".env")
    ap.add_argument("--add-missing", action="store_true")
    args = ap.parse_args()
    out, template = args.out, (ROOT / ".env.example").read_text(encoding="utf-8")
    if args.add_missing:
        if not out.exists():
            print(f"{out} does not exist; run without --add-missing")
            return 1
        return add_missing(out, template)
    text, admin = build(template)
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"{out} already exists and was not changed (new passwords would not match the database).\n"
              "After an update of the project: python scripts/make_env.py --add-missing")
        return 1
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"{out} is written. The admin token, shown only now:\n{admin}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
