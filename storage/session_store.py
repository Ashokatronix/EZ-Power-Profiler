"""Load, list, and inspect previously recorded simulation sessions."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pandas as pd

from config.settings import SESSIONS_DIR
from storage.session_logger import SessionMetadata

logger = logging.getLogger(__name__)


@dataclass
class StoredSession:
    """Metadata and file pointers for a saved session on disk."""

    session_dir: Path
    metadata: SessionMetadata
    csv_path: Path
    meta_path: Path

    def load_dataframe(self) -> pd.DataFrame:
        """Load session measurements CSV into a Pandas DataFrame."""
        df = pd.read_csv(self.csv_path)
        for col in (
            "elapsed_simulation_s",
            "wall_clock_s",
            "configured_duration_s",
            "soc_percent",
            "voltage_setpoint_mv",
            "measured_current_ua",
            "consumed_capacity_mah",
        ):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        return df


class SessionStore:
    """Discovers and loads saved simulation sessions."""

    def __init__(self, sessions_dir: Path | None = None) -> None:
        self._sessions_dir = sessions_dir or SESSIONS_DIR

    def list_sessions(self) -> list[StoredSession]:
        """Return saved sessions sorted newest-first."""
        if not self._sessions_dir.exists():
            return []
        sessions: list[StoredSession] = []
        for child in sorted(self._sessions_dir.iterdir(), reverse=True):
            if not child.is_dir():
                continue
            loaded = self.load_session(child)
            if loaded is not None:
                sessions.append(loaded)
        return sessions

    def load_session(self, session_dir: Path | str) -> Optional[StoredSession]:
        directory = Path(session_dir)
        meta_path = directory / "session.json"
        csv_path = directory / "measurements.csv"
        if not meta_path.exists() or not csv_path.exists():
            return None
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
            known = {k: v for k, v in raw.items() if k in SessionMetadata.__dataclass_fields__}
            meta = SessionMetadata(**known)
            return StoredSession(
                session_dir=directory,
                metadata=meta,
                csv_path=csv_path,
                meta_path=meta_path,
            )
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("Skipping unreadable session %s: %s", directory, exc)
            return None

    def find_unclosed_sessions(self) -> list[StoredSession]:
        """Find sessions that ended unexpectedly without `ended_at_utc` (crash recovery)."""
        return [s for s in self.list_sessions() if not s.metadata.ended_at_utc]

    def recover_unclosed_session(self, session: StoredSession) -> StoredSession:
        """Finalize an unclosed session's metadata from its surviving CSV rows."""
        from datetime import datetime, timezone

        try:
            df = session.load_dataframe()
        except Exception:
            df = pd.DataFrame()
        meta = session.metadata
        meta.ended_at_utc = datetime.now(timezone.utc).isoformat()
        meta.final_state = "RECOVERED"
        if not df.empty:
            meta.sample_count = int(len(df))
            if "measured_current_ua" in df.columns:
                vals = df["measured_current_ua"].dropna()
                if not vals.empty:
                    meta.avg_current_ua = float(vals.mean())
                    meta.peak_current_ua = float(vals.max())
            if "consumed_capacity_mah" in df.columns:
                caps = df["consumed_capacity_mah"].dropna()
                if not caps.empty:
                    meta.total_consumed_capacity_mah = float(caps.max())
        meta.events.append({
            "timestamp": meta.ended_at_utc,
            "event": "Recovered after unexpected shutdown",
        })
        from dataclasses import asdict
        session.meta_path.write_text(json.dumps(asdict(meta), indent=2), encoding="utf-8")
        logger.info("Recovered unclosed session %s (%d rows)", meta.session_id, meta.sample_count)
        return session
