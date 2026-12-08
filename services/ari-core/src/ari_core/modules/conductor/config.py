"""The conductor's settings, all from the environment so `ari-live` and tests can set them.

Caps protect plan capacity Alec needs for his own work. Through ARI_CONDUCTOR_CAPS_UNTIL
(Dec 21, 2026 by default) each agent gets at most ARI_CONDUCTOR_DAILY_CAP real runs in any
24 hours, and only inside ARI_CONDUCTOR_WINDOW (10 PM to 7 AM). After that date neither
limit applies unless the variables are set again. Stub runs never count.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

from ...core.paths import ARI_ROOT, CONFIG_DIR

DEFAULT_CAPS_UNTIL = "2026-12-21"
DEFAULT_DAILY_CAP = 3
DEFAULT_WINDOW = "22:00-07:00"
DEFAULT_WIP_LIMIT = 2
DEFAULT_LIMIT_HOURS = 5.0
DEFAULT_RUN_TIMEOUT_SECONDS = 2 * 60 * 60


@dataclass(frozen=True, slots=True)
class ConductorConfig:
    ari_home: Path
    default_repo: Path
    base_ref: str
    caps_until: date | None
    daily_cap: int
    window: tuple[time, time] | None
    wip_limit: int
    limit_hours: float
    run_timeout_seconds: int
    worker_mode: str
    claude_command: str
    codex_command: str
    schema_path: Path
    score_builds: bool = True
    claude_settings: Path | None = None

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> ConductorConfig:
        env = dict(os.environ if environ is None else environ)
        home = Path(env.get("ARI_HOME") or ARI_ROOT).expanduser()
        caps_raw = env.get("ARI_CONDUCTOR_CAPS_UNTIL", DEFAULT_CAPS_UNTIL).strip()
        return cls(
            ari_home=home,
            default_repo=Path(
                env.get("ARI_CONDUCTOR_REPO") or env.get("ARI_SOURCE_REPO") or "~/Code/ari"
            ).expanduser(),
            base_ref=env.get("ARI_CONDUCTOR_BASE", "main"),
            caps_until=None if caps_raw.lower() in {"", "never", "off"} else date.fromisoformat(caps_raw),
            daily_cap=int(env.get("ARI_CONDUCTOR_DAILY_CAP") or DEFAULT_DAILY_CAP),
            window=_parse_window(env.get("ARI_CONDUCTOR_WINDOW", DEFAULT_WINDOW)),
            wip_limit=int(env.get("ARI_CONDUCTOR_WIP_LIMIT") or DEFAULT_WIP_LIMIT),
            limit_hours=float(env.get("ARI_CONDUCTOR_LIMIT_HOURS") or DEFAULT_LIMIT_HOURS),
            run_timeout_seconds=int(
                env.get("ARI_CONDUCTOR_RUN_TIMEOUT_SECONDS") or DEFAULT_RUN_TIMEOUT_SECONDS
            ),
            worker_mode=(env.get("ARI_CONDUCTOR_WORKERS") or "real").strip().lower(),
            claude_command=env.get("ARI_CLAUDE") or _user_bin("claude"),
            codex_command=env.get("ARI_CODEX") or _user_bin("codex"),
            schema_path=CONFIG_DIR / "schemas" / "worker_result.json",
            score_builds=(env.get("ARI_CONDUCTOR_SCORE") or "on").strip().lower() not in {"off", "0", "no"},
            claude_settings=(
                CONFIG_DIR / "sandbox" / "claude-worker.json"
                if (env.get("ARI_CONDUCTOR_SANDBOX") or "off").strip().lower() in {"on", "1", "yes"}
                else None
            ),
        )

    @property
    def builds_dir(self) -> Path:
        return self.ari_home / "builds"

    @property
    def usage_log(self) -> Path:
        return self.ari_home / "logs" / "conductor-usage.jsonl"

    @property
    def event_log(self) -> Path:
        return self.ari_home / "logs" / "conductor.jsonl"

    @property
    def status_file(self) -> Path:
        return self.ari_home / "state" / "conductor-status.json"

    def caps_apply(self, now: datetime) -> bool:
        return self.caps_until is not None and now.astimezone().date() <= self.caps_until

    def in_window(self, now: datetime) -> bool:
        if self.window is None:
            return True
        start, end = self.window
        current = now.time()
        if start <= end:
            return start <= current < end
        return current >= start or current < end


def _parse_window(raw: str) -> tuple[time, time] | None:
    raw = raw.strip().lower()
    if raw in {"", "any", "off", "always"}:
        return None
    start, end = raw.split("-", 1)
    return time.fromisoformat(start.strip()), time.fromisoformat(end.strip())


def _user_bin(name: str) -> str:
    """launchd's PATH lacks ~/.local/bin, where claude lives; fall back to PATH lookup."""
    import shutil

    found = shutil.which(name)
    if found:
        return found
    local = Path.home() / ".local" / "bin" / name
    return str(local) if local.exists() else name
