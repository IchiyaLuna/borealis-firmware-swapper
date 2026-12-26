"""Pure battery analytics: coulomb integration, wear/SoH estimation, discharge rate, and peer ranking."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field


@dataclass(frozen=True)
class DischargeSample:
    ts: float
    battery_pct: float
    is_charging: bool = False


@dataclass(frozen=True)
class DischargeMetrics:
    rate_pct_per_hr: float | None
    estimated_remaining_min: float | None
    window_duration_s: float
    window_drop_pct: float


@dataclass(frozen=True)
class ChargeSample:
    ts: float
    battery_pct: float
    voltage_mv: int | None
    current_ma: int | None
    charger_state: str = ""


@dataclass(frozen=True)
class ChargeEstimate:
    start_pct: float
    end_pct: float
    delta_pct: float
    duration_s: float
    integrated_mah: float
    integrated_wh: float
    estimated_fcc_mah: float | None
    estimated_soh_pct: float | None
    estimated_wear_pct: float | None
    confidence: str  # "high" | "medium" | "low" | "incomplete"
    completed: bool


@dataclass(frozen=True)
class PeerComparisonEntry:
    serial: str
    group_key: str
    avg_rate_pct_per_hr: float
    peer_median_pct_per_hr: float
    relative_delta_pct: float  # +30.0 means 30% faster drain than peer median
    status: str  # "normal" | "faster" | "degraded_suspect" | "better"


def compute_discharge_metrics(
    samples: list[DischargeSample],
    *,
    window_s: float = 1200.0,
    min_duration_s: float = 120.0,
    min_drop_pct: float = 1.0,
) -> DischargeMetrics:
    """Compute wireless discharge rate (%/h) and estimated remaining minutes using linear regression.

    Uses only contiguous non-charging trailing samples so brief charging pauses do not skew
    the estimated drain rate.
    """
    if len(samples) < 2:
        return DischargeMetrics(None, None, 0.0, 0.0)

    # Walk backwards to gather the latest contiguous non-charging segment
    segment: list[DischargeSample] = []
    for s in reversed(samples):
        if s.is_charging:
            break
        segment.append(s)
    segment.reverse()

    if len(segment) < 2:
        return DischargeMetrics(None, None, 0.0, 0.0)

    latest_ts = segment[-1].ts
    cutoff_ts = latest_ts - window_s
    window = [s for s in segment if s.ts >= cutoff_ts]
    if len(window) < 2:
        window = segment[-2:]

    duration_s = window[-1].ts - window[0].ts
    drop_pct = window[0].battery_pct - window[-1].battery_pct
    if duration_s < min_duration_s or drop_pct < min_drop_pct:
        # Try full contiguous segment if rolling window didn't drop enough yet
        full_dur = segment[-1].ts - segment[0].ts
        full_drop = segment[0].battery_pct - segment[-1].battery_pct
        if full_dur < min_duration_s or full_drop < min_drop_pct:
            return DischargeMetrics(None, None, max(0.0, full_dur), max(0.0, full_drop))
        window = segment
        duration_s = full_dur
        drop_pct = full_drop

    # Least-squares linear regression of battery_pct vs elapsed hours
    t0 = window[0].ts
    xs = [(s.ts - t0) / 3600.0 for s in window]
    ys = [s.battery_pct for s in window]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 1e-12:
        return DischargeMetrics(None, None, duration_s, drop_pct)

    slope_pct_per_hr = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom
    rate = -slope_pct_per_hr  # positive means discharging
    if rate <= 0.05:
        return DischargeMetrics(None, None, duration_s, max(0.0, drop_pct))

    current_pct = max(0.0, window[-1].battery_pct)
    remaining_min = (current_pct / rate) * 60.0
    return DischargeMetrics(
        rate_pct_per_hr=round(rate, 2),
        estimated_remaining_min=round(remaining_min, 1),
        window_duration_s=duration_s,
        window_drop_pct=round(max(0.0, drop_pct), 2),
    )


def compute_cycle_discharge_delta(
    prev_pct: float | None,
    curr_pct: float | None,
    *,
    is_charging: bool,
    dt_s: float,
    max_plausible_jump_pct: float = 25.0,
) -> float:
    """Return non-negative discharge delta (%) to add to the software cycle counter."""
    if prev_pct is None or curr_pct is None or is_charging:
        return 0.0
    drop = prev_pct - curr_pct
    if drop <= 0.0:
        return 0.0
    # Guard against single-sample telemetry glitches (e.g., 90% -> 10% in 5s)
    if dt_s < 15.0 and drop > max_plausible_jump_pct:
        return 0.0
    return drop


@dataclass
class ChargeIntegrator:
    """Trapezoidal coulomb & energy integrator for wired Borealis USB charging sessions."""

    design_capacity_mah: float | None = None
    min_delta_pct: float = 20.0
    max_step_gap_s: float = 60.0
    samples: list[ChargeSample] = field(default_factory=list)
    integrated_mah: float = 0.0
    integrated_wh: float = 0.0
    _low_current_at_full_streak: int = 0

    def add_sample(self, sample: ChargeSample) -> ChargeEstimate:
        if self.samples:
            prev = self.samples[-1]
            dt = sample.ts - prev.ts
            if 0.0 < dt <= self.max_step_gap_s:
                if prev.current_ma is not None and sample.current_ma is not None:
                    i0 = max(0, prev.current_ma)
                    i1 = max(0, sample.current_ma)
                    if i0 > 0 or i1 > 0:
                        avg_ma = 0.5 * (i0 + i1)
                        self.integrated_mah += avg_ma * (dt / 3600.0)
                        if prev.voltage_mv is not None and sample.voltage_mv is not None:
                            p0_mw = (prev.voltage_mv * i0) / 1000.0
                            p1_mw = (sample.voltage_mv * i1) / 1000.0
                            self.integrated_wh += (0.5 * (p0_mw + p1_mw)) * (dt / 3_600_000.0)
                        else:
                            # Fallback to nominal 3.85V if voltage temporarily missing
                            self.integrated_wh += (avg_ma * 3.85) * (dt / 3_600_000.0)

        self.samples.append(sample)

        if sample.battery_pct >= 100.0 and sample.current_ma is not None and 0 <= sample.current_ma <= 25:
            self._low_current_at_full_streak += 1
        elif sample.charger_state.strip().lower() == "charge term":
            self._low_current_at_full_streak += 1
        else:
            self._low_current_at_full_streak = 0

        return self.estimate()

    @property
    def is_completed(self) -> bool:
        if not self.samples:
            return False
        last = self.samples[-1]
        if last.charger_state.strip().lower() == "charge term":
            return True
        if last.battery_pct >= 100.0 and self._low_current_at_full_streak >= 2:
            return True
        return False

    def estimate(self) -> ChargeEstimate:
        if not self.samples:
            return ChargeEstimate(
                start_pct=0.0,
                end_pct=0.0,
                delta_pct=0.0,
                duration_s=0.0,
                integrated_mah=0.0,
                integrated_wh=0.0,
                estimated_fcc_mah=None,
                estimated_soh_pct=None,
                estimated_wear_pct=None,
                confidence="incomplete",
                completed=False,
            )

        start = self.samples[0]
        end = self.samples[-1]
        delta_pct = max(0.0, end.battery_pct - start.battery_pct)
        duration_s = max(0.0, end.ts - start.ts)
        completed = self.is_completed

        est_fcc: float | None = None
        est_soh: float | None = None
        est_wear: float | None = None
        confidence = "incomplete"

        if delta_pct >= self.min_delta_pct and self.integrated_mah > 5.0:
            est_fcc = round(self.integrated_mah / (delta_pct / 100.0), 1)
            if completed and delta_pct >= 75.0:
                confidence = "high"
            elif completed and delta_pct >= 50.0:
                confidence = "medium"
            else:
                confidence = "low"

            if self.design_capacity_mah and self.design_capacity_mah > 0:
                raw_soh = (est_fcc / self.design_capacity_mah) * 100.0
                est_soh = round(min(115.0, max(0.0, raw_soh)), 1)
                est_wear = round(max(0.0, 100.0 - est_soh), 1)

        return ChargeEstimate(
            start_pct=round(start.battery_pct, 1),
            end_pct=round(end.battery_pct, 1),
            delta_pct=round(delta_pct, 1),
            duration_s=round(duration_s, 1),
            integrated_mah=round(self.integrated_mah, 1),
            integrated_wh=round(self.integrated_wh, 3),
            estimated_fcc_mah=est_fcc,
            estimated_soh_pct=est_soh,
            estimated_wear_pct=est_wear,
            confidence=confidence,
            completed=completed,
        )


def compute_peer_comparison(
    device_rates: list[tuple[str, str, float]],
) -> dict[str, PeerComparisonEntry]:
    """Compare wireless drain rates across peer devices of the same hardware group.

    Args:
        device_rates: list of `(serial, group_key, avg_rate_pct_per_hr)` where `avg_rate_pct_per_hr > 0`.
    """
    groups: dict[str, list[tuple[str, float]]] = {}
    for serial, group_key, rate in device_rates:
        if rate <= 0.0:
            continue
        groups.setdefault(group_key or "other", []).append((serial, rate))

    out: dict[str, PeerComparisonEntry] = {}
    for group_key, items in groups.items():
        if len(items) < 2:
            continue
        median_rate = statistics.median(r for _, r in items)
        if median_rate <= 0.0:
            continue
        for serial, rate in items:
            rel = ((rate - median_rate) / median_rate) * 100.0
            if rel >= 25.0:
                status = "degraded_suspect"
            elif rel >= 12.0:
                status = "faster"
            elif rel <= -12.0:
                status = "better"
            else:
                status = "normal"
            out[serial] = PeerComparisonEntry(
                serial=serial,
                group_key=group_key,
                avg_rate_pct_per_hr=round(rate, 2),
                peer_median_pct_per_hr=round(median_rate, 2),
                relative_delta_pct=round(rel, 1),
                status=status,
            )
    return out
