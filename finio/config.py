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


def api_keys() -> dict[str, str]:
    out = {}
    for pair in (get("API_KEYS") or "").split(","):
        if ":" in pair:
            k, u = pair.split(":", 1)
            out[k.strip()] = u.strip()
    return out
