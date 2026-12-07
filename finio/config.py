"""Environment loading. Reads .env from the project root without extra dependencies."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env() -> None:
    f = ROOT / ".env"
    if not f.exists():
        return
    for line in f.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


_load_env()


def get(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name, default)


ROLES = ("preparer", "reviewer", "approver")


def users() -> dict[str, dict]:
    """API_KEYS entries are key:user[:role[:organisation]]. Role defaults to preparer."""
    out = {}
    for item in (get("API_KEYS") or "").split(","):
        p = [x.strip() for x in item.split(":")]
        if len(p) >= 2 and p[0] and p[1]:
            role = p[2] if len(p) > 2 and p[2] in ROLES else "preparer"
            out[p[0]] = {"user": p[1], "role": role, "org": p[3] if len(p) > 3 and p[3] else "default"}
    return out
