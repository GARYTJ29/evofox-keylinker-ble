"""Controller address lookup.

The BLE address is kept out of the source. It comes from, in order:
  1. a command-line argument (handled by each script),
  2. the EVOFOX_ADDRESS environment variable,
  3. an EVOFOX_ADDRESS=... line in .env next to this file (gitignored).
"""
import os
import sys
from pathlib import Path

ENV_FILE = Path(__file__).with_name(".env")
# Settings dumps and reports (gitignored: they contain the controller address)
STATES_DIR = Path(__file__).with_name("states")


def _load_env_file() -> None:
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def env_address() -> str | None:
    """EVOFOX_ADDRESS from the environment or .env, or None if unset."""
    _load_env_file()
    return os.environ.get("EVOFOX_ADDRESS", "").strip() or None


def controller_address() -> str:
    """Like env_address(), but exits with setup instructions if unset."""
    address = env_address()
    if not address:
        sys.exit("EVOFOX_ADDRESS is not set. Copy .env.example to .env and fill in "
                 "the controller's BLE address (see README), or pass it as an argument.")
    return address
