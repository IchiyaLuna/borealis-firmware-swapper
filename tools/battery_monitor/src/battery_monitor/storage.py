"""Thread-safe SQLite (WAL) persistence for devices, sessions, telemetry samples, and wear history."""

from __future__ import annotations

import csv
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from battery_monitor.config import get_design_spec, infer_board_type_from_model

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS devices (
    serial TEXT PRIMARY KEY,
    model_name TEXT NOT NULL DEFAULT '',
    board_type TEXT NOT NULL DEFAULT 'other',
    device_class TEXT NOT NULL DEFAULT 'other',
    role TEXT NOT NULL DEFAULT '',
    alias TEXT NOT NULL DEFAULT '',
    design_capacity_mah REAL,
    is_borealis INTEGER NOT NULL DEFAULT 0,
    cumulative_discharge_pct REAL NOT NULL DEFAULT 0.0,
    early_drop_count INTEGER NOT NULL DEFAULT 0,
    last_seen_ts REAL NOT NULL DEFAULT 0.0,
    last_battery_pct REAL,
    last_is_charging INTEGER,
    last_source TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial TEXT NOT NULL REFERENCES devices(serial) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    start_ts REAL NOT NULL,
    end_ts REAL,
    start_pct REAL,
    end_pct REAL,
    min_pct REAL,
    max_pct REAL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    discharge_rate_pct_per_hr REAL,
    early_drop INTEGER NOT NULL DEFAULT 0,
    early_drop_pct REAL,
    integrated_mah REAL,
    integrated_wh REAL,
    estimated_fcc_mah REAL,
    estimated_soh_pct REAL,
    confidence TEXT NOT NULL DEFAULT '',
    completed INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    serial TEXT NOT NULL,
    ts REAL NOT NULL,
    battery_pct REAL,
    is_charging INTEGER NOT NULL DEFAULT 0,
    voltage_mv INTEGER,
    current_ma INTEGER,
    charger_state TEXT NOT NULL DEFAULT '',
    tracking_valid INTEGER
);

CREATE INDEX IF NOT EXISTS idx_sessions_serial_start ON sessions(serial, start_ts DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_mode_start ON sessions(mode, start_ts DESC);
CREATE INDEX IF NOT EXISTS idx_samples_session_ts ON samples(session_id, ts ASC);
"""


@dataclass(frozen=True)
class DeviceRecord:
    serial: str
    model_name: str
    board_type: str
    device_class: str
    role: str
    alias: str
    design_capacity_mah: float | None
    is_borealis: bool
    cumulative_discharge_pct: float
    early_drop_count: int
    last_seen_ts: float
    last_battery_pct: float | None
    last_is_charging: bool | None
    last_source: str

    @property
    def display_name(self) -> str:
        if self.alias.strip():
            return self.alias.strip()
        spec = get_design_spec(self.board_type, self.model_name)
        base = spec.display_name if spec else (self.model_name or self.serial)
        if self.role and self.role.lower() not in base.lower():
            return f"{base} ({self.role})"
        return base

    @property
    def effective_design_capacity_mah(self) -> float | None:
        if self.design_capacity_mah and self.design_capacity_mah > 0:
            return float(self.design_capacity_mah)
        spec = get_design_spec(self.board_type, self.model_name)
        return spec.design_capacity_mah if spec else None

    @property
    def software_cycles(self) -> float:
        return round(self.cumulative_discharge_pct / 100.0, 2)


@dataclass(frozen=True)
class SessionRecord:
    id: int
    serial: str
    mode: str  # "wireless_discharge" | "wired_charge"
    start_ts: float
    end_ts: float | None
    start_pct: float | None
    end_pct: float | None
    min_pct: float | None
    max_pct: float | None
    sample_count: int
    discharge_rate_pct_per_hr: float | None
    early_drop: bool
    early_drop_pct: float | None
    integrated_mah: float | None
    integrated_wh: float | None
    estimated_fcc_mah: float | None
    estimated_soh_pct: float | None
    confidence: str
    completed: bool
    notes: str

    @property
    def duration_s(self) -> float:
        if self.end_ts is None:
            return 0.0
        return max(0.0, self.end_ts - self.start_ts)


@dataclass(frozen=True)
class SampleRecord:
    id: int
    session_id: int
    serial: str
    ts: float
    battery_pct: float | None
    is_charging: bool
    voltage_mv: int | None
    current_ma: int | None
    charger_state: str
    tracking_valid: bool | None


@dataclass(frozen=True)
class DeviceHealthSummary:
    device: DeviceRecord
    wireless_session_count: int
    avg_discharge_rate_pct_per_hr: float | None
    recent_discharge_rate_pct_per_hr: float | None
    latest_wired_fcc_mah: float | None
    latest_wired_soh_pct: float | None
    latest_wired_wear_pct: float | None
    latest_wired_confidence: str
    latest_wired_ts: float | None
    best_wired_soh_pct: float | None
    best_wired_fcc_mah: float | None
    best_wired_confidence: str


def _row_to_device(row: sqlite3.Row) -> DeviceRecord:
    return DeviceRecord(
        serial=row["serial"],
        model_name=row["model_name"],
        board_type=row["board_type"],
        device_class=row["device_class"],
        role=row["role"],
        alias=row["alias"],
        design_capacity_mah=row["design_capacity_mah"],
        is_borealis=bool(row["is_borealis"]),
        cumulative_discharge_pct=float(row["cumulative_discharge_pct"]),
        early_drop_count=int(row["early_drop_count"]),
        last_seen_ts=float(row["last_seen_ts"]),
        last_battery_pct=row["last_battery_pct"],
        last_is_charging=(None if row["last_is_charging"] is None else bool(row["last_is_charging"])),
        last_source=row["last_source"],
    )


def _row_to_session(row: sqlite3.Row) -> SessionRecord:
    return SessionRecord(
        id=int(row["id"]),
        serial=row["serial"],
        mode=row["mode"],
        start_ts=float(row["start_ts"]),
        end_ts=(None if row["end_ts"] is None else float(row["end_ts"])),
        start_pct=row["start_pct"],
        end_pct=row["end_pct"],
        min_pct=row["min_pct"],
        max_pct=row["max_pct"],
        sample_count=int(row["sample_count"]),
        discharge_rate_pct_per_hr=row["discharge_rate_pct_per_hr"],
        early_drop=bool(row["early_drop"]),
        early_drop_pct=row["early_drop_pct"],
        integrated_mah=row["integrated_mah"],
        integrated_wh=row["integrated_wh"],
        estimated_fcc_mah=row["estimated_fcc_mah"],
        estimated_soh_pct=row["estimated_soh_pct"],
        confidence=row["confidence"],
        completed=bool(row["completed"]),
        notes=row["notes"],
    )


def _row_to_sample(row: sqlite3.Row) -> SampleRecord:
    return SampleRecord(
        id=int(row["id"]),
        session_id=int(row["session_id"]),
        serial=row["serial"],
        ts=float(row["ts"]),
        battery_pct=row["battery_pct"],
        is_charging=bool(row["is_charging"]),
        voltage_mv=row["voltage_mv"],
        current_ma=row["current_ma"],
        charger_state=row["charger_state"],
        tracking_valid=(None if row["tracking_valid"] is None else bool(row["tracking_valid"])),
    )


class BatteryStorage:
    """Thread-safe SQLite repository for battery monitoring history."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def close_stale_open_sessions(self, now_ts: float | None = None) -> int:
        ts = time.time() if now_ts is None else now_ts
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE sessions
                SET end_ts = COALESCE(
                        (SELECT MAX(ts) FROM samples WHERE samples.session_id = sessions.id),
                        start_ts,
                        ?
                    ),
                    notes = CASE WHEN notes = '' THEN 'interrupted' ELSE notes END
                WHERE end_ts IS NULL
                """,
                (ts,),
            )
            self._conn.commit()
            return cur.rowcount

    def upsert_device(
        self,
        serial: str,
        *,
        model_name: str = "",
        board_type: str = "",
        device_class: str = "",
        role: str = "",
        is_borealis: bool | None = None,
        last_seen_ts: float | None = None,
        last_battery_pct: float | None = None,
        last_is_charging: bool | None = None,
        last_source: str = "",
    ) -> DeviceRecord:
        now = time.time() if last_seen_ts is None else last_seen_ts
        resolved_bt = board_type.strip() if board_type else infer_board_type_from_model(model_name)
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM devices WHERE serial = ?",
                (serial,),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO devices (
                        serial, model_name, board_type, device_class, role,
                        is_borealis, last_seen_ts, last_battery_pct, last_is_charging, last_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        serial,
                        model_name,
                        resolved_bt or "other",
                        device_class or "other",
                        role,
                        1 if is_borealis else 0,
                        now,
                        last_battery_pct,
                        (None if last_is_charging is None else (1 if last_is_charging else 0)),
                        last_source,
                    ),
                )
            else:
                new_model = model_name or existing["model_name"]
                new_bt = resolved_bt if resolved_bt and resolved_bt != "other" else existing["board_type"]
                if (not new_bt or new_bt == "other") and new_model:
                    new_bt = infer_board_type_from_model(new_model)
                new_cls = device_class if device_class and device_class != "other" else existing["device_class"]
                new_role = role or existing["role"]
                new_borealis = existing["is_borealis"] if is_borealis is None else (1 if is_borealis else 0)
                new_pct = existing["last_battery_pct"] if last_battery_pct is None else last_battery_pct
                new_chg = (
                    existing["last_is_charging"]
                    if last_is_charging is None
                    else (1 if last_is_charging else 0)
                )
                new_src = last_source or existing["last_source"]
                self._conn.execute(
                    """
                    UPDATE devices
                    SET model_name = ?, board_type = ?, device_class = ?, role = ?,
                        is_borealis = ?, last_seen_ts = ?, last_battery_pct = ?,
                        last_is_charging = ?, last_source = ?
                    WHERE serial = ?
                    """,
                    (
                        new_model,
                        new_bt or "other",
                        new_cls or "other",
                        new_role,
                        new_borealis,
                        max(float(existing["last_seen_ts"]), now),
                        new_pct,
                        new_chg,
                        new_src,
                        serial,
                    ),
                )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM devices WHERE serial = ?", (serial,)).fetchone()
            assert row is not None
            return _row_to_device(row)

    def set_device_alias(self, serial: str, alias: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET alias = ? WHERE serial = ?",
                (alias.strip(), serial),
            )
            self._conn.commit()

    def set_device_design_capacity(self, serial: str, capacity_mah: float | None) -> None:
        val = None if (capacity_mah is None or capacity_mah <= 0) else float(capacity_mah)
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET design_capacity_mah = ? WHERE serial = ?",
                (val, serial),
            )
            self._conn.commit()

    def add_discharge_pct(self, serial: str, delta_pct: float) -> float:
        if delta_pct <= 0.0:
            dev = self.get_device(serial)
            return dev.cumulative_discharge_pct if dev else 0.0
        with self._lock:
            self._conn.execute(
                """
                UPDATE devices
                SET cumulative_discharge_pct = cumulative_discharge_pct + ?
                WHERE serial = ?
                """,
                (float(delta_pct), serial),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT cumulative_discharge_pct FROM devices WHERE serial = ?",
                (serial,),
            ).fetchone()
            return float(row["cumulative_discharge_pct"]) if row else 0.0

    def record_early_drop(self, serial: str, session_id: int, drop_pct: float) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET early_drop_count = early_drop_count + 1 WHERE serial = ?",
                (serial,),
            )
            self._conn.execute(
                "UPDATE sessions SET early_drop = 1, early_drop_pct = ? WHERE id = ?",
                (float(drop_pct), int(session_id)),
            )
            self._conn.commit()

    def start_session(
        self,
        serial: str,
        mode: str,
        *,
        start_ts: float,
        start_pct: float | None = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO sessions (
                    serial, mode, start_ts, start_pct, end_pct, min_pct, max_pct, sample_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (serial, mode, float(start_ts), start_pct, start_pct, start_pct, start_pct),
            )
            self._conn.commit()
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def append_sample(
        self,
        session_id: int,
        serial: str,
        *,
        ts: float,
        battery_pct: float | None,
        is_charging: bool = False,
        voltage_mv: int | None = None,
        current_ma: int | None = None,
        charger_state: str = "",
        tracking_valid: bool | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO samples (
                    session_id, serial, ts, battery_pct, is_charging,
                    voltage_mv, current_ma, charger_state, tracking_valid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(session_id),
                    serial,
                    float(ts),
                    battery_pct,
                    1 if is_charging else 0,
                    voltage_mv,
                    current_ma,
                    charger_state,
                    (None if tracking_valid is None else (1 if tracking_valid else 0)),
                ),
            )
            self._conn.execute(
                """
                UPDATE sessions
                SET sample_count = sample_count + 1,
                    start_pct = COALESCE(start_pct, ?),
                    end_pct = COALESCE(?, end_pct),
                    min_pct = CASE
                        WHEN ? IS NULL THEN min_pct
                        WHEN min_pct IS NULL OR ? < min_pct THEN ?
                        ELSE min_pct
                    END,
                    max_pct = CASE
                        WHEN ? IS NULL THEN max_pct
                        WHEN max_pct IS NULL OR ? > max_pct THEN ?
                        ELSE max_pct
                    END
                WHERE id = ?
                """,
                (
                    battery_pct,
                    battery_pct,
                    battery_pct,
                    battery_pct,
                    battery_pct,
                    battery_pct,
                    battery_pct,
                    battery_pct,
                    int(session_id),
                ),
            )
            self._conn.commit()

    def update_session_metrics(
        self,
        session_id: int,
        *,
        end_ts: float | None = None,
        discharge_rate_pct_per_hr: float | None = None,
        integrated_mah: float | None = None,
        integrated_wh: float | None = None,
        estimated_fcc_mah: float | None = None,
        estimated_soh_pct: float | None = None,
        confidence: str | None = None,
        completed: bool | None = None,
        notes: str | None = None,
    ) -> None:
        fields: list[str] = []
        values: list[object] = []
        if end_ts is not None:
            fields.append("end_ts = ?")
            values.append(float(end_ts))
        if discharge_rate_pct_per_hr is not None:
            fields.append("discharge_rate_pct_per_hr = ?")
            values.append(float(discharge_rate_pct_per_hr))
        if integrated_mah is not None:
            fields.append("integrated_mah = ?")
            values.append(float(integrated_mah))
        if integrated_wh is not None:
            fields.append("integrated_wh = ?")
            values.append(float(integrated_wh))
        if estimated_fcc_mah is not None:
            fields.append("estimated_fcc_mah = ?")
            values.append(float(estimated_fcc_mah))
        if estimated_soh_pct is not None:
            fields.append("estimated_soh_pct = ?")
            values.append(float(estimated_soh_pct))
        if confidence is not None:
            fields.append("confidence = ?")
            values.append(confidence)
        if completed is not None:
            fields.append("completed = ?")
            values.append(1 if completed else 0)
        if notes is not None:
            fields.append("notes = ?")
            values.append(notes)
        if not fields:
            return
        values.append(int(session_id))
        with self._lock:
            self._conn.execute(
                f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?",
                tuple(values),
            )
            self._conn.commit()

    def get_device(self, serial: str) -> DeviceRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM devices WHERE serial = ?", (serial,)).fetchone()
            return _row_to_device(row) if row else None

    def list_devices(self) -> list[DeviceRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM devices ORDER BY last_seen_ts DESC, serial ASC"
            ).fetchall()
            return [_row_to_device(r) for r in rows]

    def list_sessions(
        self,
        *,
        serial: str | None = None,
        mode: str | None = None,
        limit: int = 200,
    ) -> list[SessionRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if serial:
            clauses.append("serial = ?")
            params.append(serial)
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM sessions {where} ORDER BY start_ts DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_row_to_session(r) for r in rows]

    def get_session_samples(self, session_id: int) -> list[SampleRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM samples WHERE session_id = ? ORDER BY ts ASC",
                (int(session_id),),
            ).fetchall()
            return [_row_to_sample(r) for r in rows]

    def get_device_health_summary(self, serial: str) -> DeviceHealthSummary | None:
        dev = self.get_device(serial)
        if dev is None:
            return None
        with self._lock:
            w_rows = self._conn.execute(
                """
                SELECT discharge_rate_pct_per_hr
                FROM sessions
                WHERE serial = ? AND mode = 'wireless_discharge'
                  AND discharge_rate_pct_per_hr IS NOT NULL
                  AND discharge_rate_pct_per_hr > 0
                ORDER BY start_ts DESC
                LIMIT 30
                """,
                (serial,),
            ).fetchall()
            rates = [float(r["discharge_rate_pct_per_hr"]) for r in w_rows]
            avg_rate = round(sum(rates) / len(rates), 2) if rates else None
            recent_rates = rates[:5]
            recent_rate = round(sum(recent_rates) / len(recent_rates), 2) if recent_rates else None

            c_rows = self._conn.execute(
                """
                SELECT estimated_fcc_mah, estimated_soh_pct, confidence, COALESCE(end_ts, start_ts) AS ts
                FROM sessions
                WHERE serial = ? AND mode = 'wired_charge'
                  AND estimated_fcc_mah IS NOT NULL
                ORDER BY start_ts DESC
                LIMIT 20
                """,
                (serial,),
            ).fetchall()

        design_mah = dev.effective_design_capacity_mah

        def _soh_for(fcc: float | None, stored_soh: float | None) -> float | None:
            if fcc is not None and design_mah and design_mah > 0:
                return round(min(115.0, max(0.0, (fcc / design_mah) * 100.0)), 1)
            return stored_soh

        latest_fcc: float | None = None
        latest_soh: float | None = None
        latest_wear: float | None = None
        latest_conf = ""
        latest_ts: float | None = None

        if c_rows:
            r0 = c_rows[0]
            latest_fcc = float(r0["estimated_fcc_mah"])
            latest_soh = _soh_for(latest_fcc, r0["estimated_soh_pct"])
            latest_wear = round(max(0.0, 100.0 - latest_soh), 1) if latest_soh is not None else None
            latest_conf = str(r0["confidence"] or "")
            latest_ts = float(r0["ts"])

        # Pick highest-confidence recent wired measurement (high > medium > low)
        rank = {"high": 3, "medium": 2, "low": 1}
        best_fcc: float | None = None
        best_soh: float | None = None
        best_conf = ""
        best_rank = 0
        for row in c_rows:
            c = str(row["confidence"] or "")
            rk = rank.get(c, 0)
            if rk > best_rank:
                best_rank = rk
                best_conf = c
                best_fcc = float(row["estimated_fcc_mah"])
                best_soh = _soh_for(best_fcc, row["estimated_soh_pct"])
                if best_rank == 3:
                    break

        return DeviceHealthSummary(
            device=dev,
            wireless_session_count=len(rates),
            avg_discharge_rate_pct_per_hr=avg_rate,
            recent_discharge_rate_pct_per_hr=recent_rate,
            latest_wired_fcc_mah=latest_fcc,
            latest_wired_soh_pct=latest_soh,
            latest_wired_wear_pct=latest_wear,
            latest_wired_confidence=latest_conf,
            latest_wired_ts=latest_ts,
            best_wired_soh_pct=best_soh,
            best_wired_fcc_mah=best_fcc,
            best_wired_confidence=best_conf,
        )

    def list_all_device_summaries(self) -> list[DeviceHealthSummary]:
        devices = self.list_devices()
        out: list[DeviceHealthSummary] = []
        for dev in devices:
            s = self.get_device_health_summary(dev.serial)
            if s is not None:
                out.append(s)
        return out

    def export_sessions_csv(self, output_path: Path, *, serial: str | None = None) -> int:
        sessions = self.list_sessions(serial=serial, limit=5000)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "session_id",
                    "serial",
                    "mode",
                    "start_time",
                    "end_time",
                    "duration_min",
                    "start_pct",
                    "end_pct",
                    "discharge_rate_pct_per_hr",
                    "early_drop",
                    "early_drop_pct",
                    "integrated_mah",
                    "integrated_wh",
                    "estimated_fcc_mah",
                    "estimated_soh_pct",
                    "confidence",
                    "completed",
                    "sample_count",
                    "notes",
                ]
            )
            for s in sessions:
                writer.writerow(
                    [
                        s.id,
                        s.serial,
                        s.mode,
                        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s.start_ts)),
                        (
                            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s.end_ts))
                            if s.end_ts is not None
                            else ""
                        ),
                        round(s.duration_s / 60.0, 1),
                        s.start_pct if s.start_pct is not None else "",
                        s.end_pct if s.end_pct is not None else "",
                        s.discharge_rate_pct_per_hr if s.discharge_rate_pct_per_hr is not None else "",
                        int(s.early_drop),
                        s.early_drop_pct if s.early_drop_pct is not None else "",
                        s.integrated_mah if s.integrated_mah is not None else "",
                        s.integrated_wh if s.integrated_wh is not None else "",
                        s.estimated_fcc_mah if s.estimated_fcc_mah is not None else "",
                        s.estimated_soh_pct if s.estimated_soh_pct is not None else "",
                        s.confidence,
                        int(s.completed),
                        s.sample_count,
                        s.notes,
                    ]
                )
        return len(sessions)

    def export_samples_csv(self, session_id: int, output_path: Path) -> int:
        samples = self.get_session_samples(session_id)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "timestamp",
                    "epoch_s",
                    "serial",
                    "battery_pct",
                    "is_charging",
                    "voltage_mv",
                    "current_ma",
                    "charger_state",
                    "tracking_valid",
                ]
            )
            for sm in samples:
                writer.writerow(
                    [
                        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(sm.ts)),
                        round(sm.ts, 2),
                        sm.serial,
                        sm.battery_pct if sm.battery_pct is not None else "",
                        int(sm.is_charging),
                        sm.voltage_mv if sm.voltage_mv is not None else "",
                        sm.current_ma if sm.current_ma is not None else "",
                        sm.charger_state,
                        "" if sm.tracking_valid is None else int(sm.tracking_valid),
                    ]
                )
        return len(samples)
