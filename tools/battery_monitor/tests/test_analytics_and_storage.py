"""Unit tests for config, analytics math, and SQLite storage."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from battery_monitor.analytics import (
    ChargeIntegrator,
    ChargeSample,
    DischargeSample,
    compute_cycle_discharge_delta,
    compute_discharge_metrics,
    compute_peer_comparison,
)
from battery_monitor.config import (
    MonitorSettings,
    get_design_spec,
    infer_board_type_from_model,
    load_settings,
    save_settings,
)
from battery_monitor.storage import BatteryStorage


class TestConfigAndSettings(unittest.TestCase):
    def test_board_inference_and_design_specs(self) -> None:
        self.assertEqual(infer_board_type_from_model("Knuckles Left"), "index_controller")
        self.assertEqual(infer_board_type_from_model("VIVE Tracker 3.0 MV"), "vive_tracker_ver3")
        self.assertEqual(infer_board_type_from_model("VIVE Tracker Pro MV"), "vive_tracker")
        self.assertEqual(infer_board_type_from_model("Unknown Device"), "other")

        idx_spec = get_design_spec("index_controller")
        assert idx_spec is not None
        self.assertAlmostEqual(idx_spec.design_capacity_mah, 1100.0)

        t3_spec = get_design_spec("", "VIVE Tracker 3.0")
        assert t3_spec is not None
        self.assertAlmostEqual(t3_spec.design_capacity_mah, 740.0)

    def test_settings_roundtrip_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "settings.json"
            raw = MonitorSettings(
                wireless_poll_interval_s=0.1,
                wired_poll_interval_s=99.0,
                low_battery_warn_pct=15,
                low_battery_crit_pct=20,  # must clamp below warn
                enable_notifications=False,
            )
            save_settings(p, raw)
            loaded = load_settings(p)
            self.assertEqual(loaded.wireless_poll_interval_s, 2.0)
            self.assertEqual(loaded.wired_poll_interval_s, 30.0)
            self.assertEqual(loaded.low_battery_warn_pct, 15)
            self.assertEqual(loaded.low_battery_crit_pct, 14)
            self.assertFalse(loaded.enable_notifications)


class TestAnalytics(unittest.TestCase):
    def test_charge_integrator_exact_trapezoid_and_wear(self) -> None:
        # Simulate Vive Tracker 3.0 (740 mAh design) charging 20% -> 100% over 1 hour at 500 mA constant
        # Total injected = 500 mAh over 80% delta => estimated FCC = 625.0 mAh => SoH = 84.5%, Wear = 15.5%
        integ = ChargeIntegrator(design_capacity_mah=740.0, min_delta_pct=20.0)
        t0 = 1000.0
        steps = 120  # every 30 seconds for 3600s
        for i in range(steps + 1):
            t = t0 + i * 30.0
            pct = 20.0 + (80.0 * i / steps)
            state = "charge term" if i == steps else "fast charging"
            est = integ.add_sample(
                ChargeSample(
                    ts=t,
                    battery_pct=pct,
                    voltage_mv=4000,
                    current_ma=500,
                    charger_state=state,
                )
            )

        self.assertTrue(est.completed)
        self.assertEqual(est.confidence, "high")
        self.assertAlmostEqual(est.integrated_mah, 500.0, places=1)
        self.assertAlmostEqual(est.integrated_wh, 2.0, places=2)
        self.assertAlmostEqual(est.estimated_fcc_mah or 0.0, 625.0, places=1)
        self.assertAlmostEqual(est.estimated_soh_pct or 0.0, 84.5, places=1)
        self.assertAlmostEqual(est.estimated_wear_pct or 0.0, 15.5, places=1)

    def test_charge_integrator_skips_sleep_gap_and_negative_current(self) -> None:
        integ = ChargeIntegrator(design_capacity_mah=740.0, min_delta_pct=20.0, max_step_gap_s=60.0)
        integ.add_sample(ChargeSample(ts=0.0, battery_pct=20.0, voltage_mv=3800, current_ma=400, charger_state="fast charging"))
        # 1 hour gap (system sleep) must NOT integrate 400 mAh!
        integ.add_sample(ChargeSample(ts=3600.0, battery_pct=25.0, voltage_mv=3850, current_ma=400, charger_state="fast charging"))
        # Discharging negative current must NOT subtract or add
        integ.add_sample(ChargeSample(ts=3630.0, battery_pct=25.0, voltage_mv=3850, current_ma=-120, charger_state="not charging"))
        est = integ.estimate()
        self.assertAlmostEqual(est.integrated_mah, 1.7, delta=0.3)
        self.assertEqual(est.confidence, "incomplete")
        self.assertIsNone(est.estimated_fcc_mah)

    def test_charge_integrator_medium_and_low_confidence_tiers(self) -> None:
        integ_med = ChargeIntegrator(design_capacity_mah=740.0, min_delta_pct=20.0)
        for i in range(61):
            integ_med.add_sample(
                ChargeSample(
                    ts=i * 30.0,
                    battery_pct=40.0 + i,
                    voltage_mv=4000,
                    current_ma=600,
                    charger_state="charge term" if i == 60 else "fast charging",
                )
            )
        est_med = integ_med.estimate()
        self.assertTrue(est_med.completed)
        self.assertEqual(est_med.confidence, "medium")

        integ_low = ChargeIntegrator(design_capacity_mah=740.0, min_delta_pct=20.0)
        for i in range(31):
            integ_low.add_sample(
                ChargeSample(
                    ts=i * 30.0,
                    battery_pct=70.0 + i,
                    voltage_mv=4100,
                    current_ma=400,
                    charger_state="charge term" if i == 30 else "fast charging",
                )
            )
        est_low = integ_low.estimate()
        self.assertEqual(est_low.confidence, "low")

    def test_wireless_discharge_rate_and_remaining_time(self) -> None:
        # 20%/hr steady drop over 15 minutes (900s): 80% -> 75%
        samples = [
            DischargeSample(ts=i * 30.0, battery_pct=80.0 - (5.0 * i / 30.0), is_charging=False)
            for i in range(31)
        ]
        m = compute_discharge_metrics(samples)
        assert m.rate_pct_per_hr is not None
        assert m.estimated_remaining_min is not None
        self.assertAlmostEqual(m.rate_pct_per_hr, 20.0, places=1)
        # 75% remaining at 20%/h = 3.75 hours = 225 minutes
        self.assertAlmostEqual(m.estimated_remaining_min, 225.0, places=0)

        # Too short (<120s) returns None
        short = [DischargeSample(ts=0.0, battery_pct=80.0), DischargeSample(ts=30.0, battery_pct=79.0)]
        self.assertIsNone(compute_discharge_metrics(short).rate_pct_per_hr)

    def test_cycle_delta_filters_glitches_and_charging(self) -> None:
        self.assertAlmostEqual(compute_cycle_discharge_delta(80.0, 78.0, is_charging=False, dt_s=5.0), 2.0)
        self.assertEqual(compute_cycle_discharge_delta(80.0, 82.0, is_charging=False, dt_s=5.0), 0.0)
        self.assertEqual(compute_cycle_discharge_delta(80.0, 75.0, is_charging=True, dt_s=5.0), 0.0)
        # 80% drop in 5s is a telemetry glitch
        self.assertEqual(compute_cycle_discharge_delta(90.0, 10.0, is_charging=False, dt_s=5.0), 0.0)

    def test_peer_comparison_flags_degraded_tracker(self) -> None:
        peers = compute_peer_comparison(
            [
                ("LHR-A", "vive_tracker_ver3", 10.0),
                ("LHR-B", "vive_tracker_ver3", 11.0),
                ("LHR-C", "vive_tracker_ver3", 16.5),  # +50% vs median 11.0
                ("LHR-SOLO", "index_controller", 12.0),  # single device -> omitted
            ]
        )
        self.assertNotIn("LHR-SOLO", peers)
        self.assertEqual(peers["LHR-A"].status, "normal")
        self.assertEqual(peers["LHR-B"].status, "normal")
        self.assertEqual(peers["LHR-C"].status, "degraded_suspect")
        self.assertAlmostEqual(peers["LHR-C"].relative_delta_pct, 50.0, places=1)


class TestStorage(unittest.TestCase):
    def test_device_sessions_health_summary_and_csv_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BatteryStorage(Path(td) / "battery.db")
            try:
                dev = db.upsert_device(
                    "LHR-11223344",
                    model_name="VIVE Tracker 3.0",
                    device_class="tracker",
                    role="허리 (Waist)",
                    is_borealis=True,
                    last_seen_ts=1000.0,
                    last_battery_pct=85.0,
                    last_source="wireless",
                )
                self.assertEqual(dev.board_type, "vive_tracker_ver3")
                self.assertAlmostEqual(dev.effective_design_capacity_mah or 0.0, 740.0)

                db.set_device_alias("LHR-11223344", "허리 트래커")
                # Subsequent upsert must preserve alias
                dev2 = db.upsert_device("LHR-11223344", last_seen_ts=1050.0, last_battery_pct=80.0)
                self.assertEqual(dev2.alias, "허리 트래커")
                self.assertEqual(dev2.display_name, "허리 트래커")

                db.add_discharge_pct("LHR-11223344", 125.0)
                self.assertAlmostEqual(db.get_device("LHR-11223344").software_cycles, 1.25)  # type: ignore[union-attr]

                sid_w = db.start_session("LHR-11223344", "wireless_discharge", start_ts=1000.0, start_pct=90.0)
                db.append_sample(sid_w, "LHR-11223344", ts=1000.0, battery_pct=90.0)
                db.append_sample(sid_w, "LHR-11223344", ts=2800.0, battery_pct=84.0)
                db.update_session_metrics(sid_w, end_ts=2800.0, discharge_rate_pct_per_hr=12.0, completed=True)

                sid_c = db.start_session("LHR-11223344", "wired_charge", start_ts=3000.0, start_pct=15.0)
                db.append_sample(
                    sid_c,
                    "LHR-11223344",
                    ts=3000.0,
                    battery_pct=15.0,
                    is_charging=True,
                    voltage_mv=3750,
                    current_ma=480,
                    charger_state="fast charging",
                )
                db.update_session_metrics(
                    sid_c,
                    end_ts=6600.0,
                    integrated_mah=560.0,
                    integrated_wh=2.15,
                    estimated_fcc_mah=658.8,
                    estimated_soh_pct=89.0,
                    confidence="high",
                    completed=True,
                )

                # Unclosed stale session check
                sid_stale = db.start_session("LHR-11223344", "wireless_discharge", start_ts=7000.0, start_pct=50.0)
                closed_cnt = db.close_stale_open_sessions(now_ts=7500.0)
                self.assertEqual(closed_cnt, 1)
                sessions = db.list_sessions(serial="LHR-11223344")
                stale_rec = next(s for s in sessions if s.id == sid_stale)
                self.assertIsNotNone(stale_rec.end_ts)
                self.assertEqual(stale_rec.notes, "interrupted")

                summary = db.get_device_health_summary("LHR-11223344")
                assert summary is not None
                self.assertAlmostEqual(summary.avg_discharge_rate_pct_per_hr or 0.0, 12.0)
                self.assertAlmostEqual(summary.best_wired_soh_pct or 0.0, 89.0)
                self.assertEqual(summary.best_wired_confidence, "high")

                sess_csv = Path(td) / "sessions.csv"
                smpl_csv = Path(td) / "samples.csv"
                self.assertEqual(db.export_sessions_csv(sess_csv), 3)
                self.assertEqual(db.export_samples_csv(sid_w, smpl_csv), 2)
                with sess_csv.open("r", encoding="utf-8-sig") as f:
                    rows = list(csv.reader(f))
                self.assertEqual(len(rows), 4)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
