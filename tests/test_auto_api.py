import json
import sqlite3
import tempfile
import unittest
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from auto_api import auto_print, order_fulfill, queue_monitor, render_sheet, resume_native, supply_tracking
from liene_bot import shopify


class ResumeNativeTests(unittest.TestCase):
    def test_resolve_dylib_path_returns_existing_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dylib = Path(tmp) / "libdevice_sdk.dylib"
            dylib.write_text("stub")
            self.assertEqual(resume_native.resolve_dylib_path(dylib), dylib)

    def test_resolve_dylib_path_raises_for_missing_file(self) -> None:
        with self.assertRaises(FileNotFoundError):
            resume_native.resolve_dylib_path(Path("/tmp/definitely-missing-sdk.dylib"))


class AutoPrintSnapshotTests(unittest.TestCase):
    def test_load_job_snapshot_reads_job_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ht_device_kit.db"
            jobdir = root / "printJob" / "123"
            jobdir.mkdir(parents=True)

            con = sqlite3.connect(db_path)
            try:
                con.execute("CREATE TABLE jobs (db_id INTEGER PRIMARY KEY, jobInfo TEXT)")
                con.execute(
                    "INSERT INTO jobs (db_id, jobInfo) VALUES (?, ?)",
                    (7, json.dumps({"jobState": 2})),
                )
                con.commit()
            finally:
                con.close()

            snap = auto_print.load_job_snapshot(db_path=db_path, db_row_id=7, jobdir=jobdir)
            self.assertTrue(snap.row_present)
            self.assertEqual(snap.job_state, 2)
            self.assertTrue(snap.jobdir_exists)

    def test_load_job_snapshot_reports_completed_when_row_and_folder_gone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ht_device_kit.db"
            con = sqlite3.connect(db_path)
            try:
                con.execute("CREATE TABLE jobs (db_id INTEGER PRIMARY KEY, jobInfo TEXT)")
                con.commit()
            finally:
                con.close()

            snap = auto_print.load_job_snapshot(
                db_path=db_path,
                db_row_id=999,
                jobdir=root / "missing-jobdir",
            )
            self.assertFalse(snap.row_present)
            self.assertIsNone(snap.job_state)
            self.assertFalse(snap.jobdir_exists)


class RenderSheetTests(unittest.TestCase):
    def test_render_sheet_uses_background_crop_size(self) -> None:
        root = Path(__file__).resolve().parents[1]
        canvas_json = root / "auto_api" / "samples" / "project" / "canvas.json"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "rendered.jpg"
            render_sheet.render_sheet(canvas_json=canvas_json, out_path=out)
            self.assertTrue(out.exists())
            with Image.open(out) as im:
                self.assertEqual(im.size, (1024, 1806))


class QueueMonitorTests(unittest.TestCase):
    def test_count_job_states(self) -> None:
        rows = [
            (1, json.dumps({"jobState": 1})),
            (2, json.dumps({"jobState": 2})),
            (3, json.dumps({"jobState": 5})),
            (4, json.dumps({"jobState": 99})),
            (5, "{bad json"),
        ]
        counts = queue_monitor.count_job_states(rows)
        self.assertEqual(counts.pending, 1)
        self.assertEqual(counts.processing, 1)
        self.assertEqual(counts.failed, 1)
        self.assertEqual(counts.other, 2)

    def test_describe_failure_reason_prefers_known_error_code(self) -> None:
        lines = [
            "[warn] something else",
            "[info] [HtDeviceManager][WARN] 设备连接失败 | {errorCode: 5401}",
        ]
        self.assertEqual(
            queue_monitor.describe_failure_reason(lines),
            "Out of paper (code 5401)",
        )

    def test_describe_supply_issue_detects_ribbon_code(self) -> None:
        lines = [
            "[info] flutter ... 成功获取错误处理参数 | {errorCode: 8101, title: error_ribbon_empty_title}",
        ]
        self.assertEqual(
            queue_monitor.describe_supply_issue(lines),
            "Out of ink / ribbon (code 8101)",
        )

    def test_latest_device_status_parses_app_log_response(self) -> None:
        lines = [
            '[info] [RESP] id=226 op=getDeviceStatus elapsedMs=96 mode=PayloadTransportMode.usbAtt json={"result":["60","3015","::5401"],"id":226}'
        ]
        status = queue_monitor.latest_device_status(lines)
        self.assertIsNotNone(status)
        self.assertEqual(status.printer_state, 60)
        self.assertEqual(status.printer_sub_state, 3015)
        self.assertEqual(status.alerts_raw, "::5401")

    def test_describe_supply_issue_detects_device_status_alert_code(self) -> None:
        lines = [
            '[info] [RESP] id=226 op=getDeviceStatus elapsedMs=96 mode=PayloadTransportMode.usbAtt json={"result":["60","3015","::5401"],"id":226}'
        ]
        self.assertEqual(
            queue_monitor.describe_supply_issue(lines),
            "Out of paper (code 5401)",
        )

    def test_printer_is_in_fail_state_detects_job_info_failure(self) -> None:
        lines = [
            '[info] [RESP] id=243 op=getJobInfo elapsedMs=8 mode=PayloadTransportMode.usbAtt json={"result":[{"job-id":1056,"job-state":5,"job-sub-state":5000,"job-state-reason":50000}],"id":243}'
        ]
        self.assertTrue(queue_monitor.printer_is_in_fail_state(lines))

    def test_describe_supply_issue_ignores_ocr_fallback_without_explicit_signal(self) -> None:
        with mock.patch.object(queue_monitor, "read_screen_text", return_value="Ink and paper need replacing"):
            self.assertIsNone(queue_monitor.describe_supply_issue(["[info] no supply errors here"]))

    def test_reason_from_screen_text_detects_supplies(self) -> None:
        self.assertEqual(
            queue_monitor.reason_from_screen_text("Ink and paper need replacing"),
            "Ink and paper need replacing",
        )
        self.assertEqual(
            queue_monitor.reason_from_screen_text("please insert tray / paper"),
            "Replace paper",
        )

    def test_run_queue_refresh_click_flow_restarts_when_continue_missing(self) -> None:
        match = SimpleNamespace(bbox=(0, 0, 10, 10))
        with mock.patch.object(
            queue_monitor, "ensure_app_open_and_foreground"
        ), mock.patch.object(
            queue_monitor, "restart_app_to_foreground"
        ) as restart_mock, mock.patch.object(
            queue_monitor, "_click_match"
        ) as click_mock, mock.patch(
            "time.sleep"
        ):
            find_sequence = [
                None,
                match,
                None,
                None,
                match,
                match,
                match,
            ]
            with mock.patch.object(queue_monitor, "_find_template", side_effect=find_sequence):
                result = queue_monitor.run_queue_refresh_click_flow(step_delay=0.0)

        self.assertTrue(result.success)
        self.assertEqual(
            result.actions,
            ["restart_app", "open_queue", "restart_app", "open_queue", "continue_printing", "close_queue"],
        )
        self.assertIn("restarted app after missing continue_printing", result.details)
        self.assertEqual(restart_mock.call_count, 2)
        self.assertEqual(click_mock.call_count, 4)

    def test_run_queue_refresh_click_flow_does_not_retry_for_other_failures(self) -> None:
        with mock.patch.object(
            queue_monitor, "ensure_app_open_and_foreground"
        ), mock.patch.object(
            queue_monitor, "restart_app_to_foreground"
        ) as restart_mock, mock.patch(
            "time.sleep"
        ), mock.patch.object(
            queue_monitor, "_find_template", return_value=None
        ):
            result = queue_monitor.run_queue_refresh_click_flow(step_delay=0.0)

        self.assertFalse(result.success)
        self.assertEqual(result.details, "open_queue was not visible")
        restart_mock.assert_called_once()


class SupplyTrackingTests(unittest.TestCase):
    @staticmethod
    def _status(state, substate, alerts="::0") -> str:
        payload = json.dumps({"result": [str(state), str(substate), alerts]})
        return f"[info] [RESP] op=getDeviceStatus elapsedMs=5 json={payload}\n"

    def test_resumes_saved_cycle_after_restart_and_log_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "usage.sqlite3"
            log = root / "liene_photo_pc_20261126_120000.log"
            ejecting = self._status(40, 3031)
            ready = self._status(20, 2000)
            log.write_text(self._status(60, 3015, "::8101") + (ejecting + ready) * 12 + ejecting)
            usage, _ = supply_tracking.SupplyTracker(state_path, root).update()
            self.assertEqual(usage.position, 12)

            log.unlink()
            tracker = supply_tracking.SupplyTracker(state_path, root)
            self.assertEqual(tracker.update()[0].position, 12)
            resumed = root / "liene_photo_pc_20261127_080000.log"
            resumed.write_text(ready + ejecting + ready)
            self.assertEqual(tracker.update()[0].position, 14)
            self.assertEqual(supply_tracking.SupplyTracker(state_path, root).update()[0].position, 14)

    def test_recovers_if_liene_reopens_a_truncated_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "usage.sqlite3"
            log = root / "liene_photo_pc_20261126_120000.log"
            sheet = self._status(40, 3031) + self._status(20, 2000)
            log.write_text(sheet * 13)
            self.assertEqual(supply_tracking.SupplyTracker(state_path, root).update()[0].position, 13)

            log.write_text(sheet)
            tracker = supply_tracking.SupplyTracker(state_path, root)
            self.assertEqual(tracker.update()[0].position, 14)
            self.assertEqual(tracker.update()[0].position, 14)

    def test_warns_at_the_start_of_threshold_sheets_and_counts_on_ejection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "liene_photo_pc_20261126_120000.log"
            start = self._status(40, 3018)
            finish = self._status(40, 3030) + self._status(40, 3031) * 2 + self._status(40, 2000)
            sheet = start + finish
            log.write_text(self._status(60, 3015, "::8101") + sheet * 14)
            state_path = root / "usage.sqlite3"
            tracker = supply_tracking.SupplyTracker(state_path, root)
            usage, warnings = tracker.update()
            self.assertEqual((usage.position, warnings), (14, []))

            with log.open("a") as output:
                output.write(sheet + self._status(60, 3015, "::5306"))
            usage, warnings = tracker.update()
            self.assertEqual((usage.position, warnings), (15, []))

            with log.open("a") as output:
                output.write(start * 2)
            usage, warnings = tracker.update()
            self.assertEqual(usage.position, 15)
            self.assertEqual(warnings, [supply_tracking.WARNING_MESSAGES["paper"]])

            with log.open("a") as output:
                output.write(self._status(40, 3023) + start + finish)
            tracker = supply_tracking.SupplyTracker(state_path, root)
            usage, warnings = tracker.update()
            self.assertEqual((usage.position, warnings), (16, []))

            usage, warnings = tracker.update(refilled="paper")
            self.assertEqual((usage.position, warnings), (16, []))
            rotated = root / "liene_photo_pc_20261126_121000.log"
            rotated.write_text(sheet * 15)
            usage, warnings = tracker.update()
            self.assertEqual((usage.position, warnings), (31, []))

            with rotated.open("a") as output:
                output.write(start)
            usage, warnings = tracker.update()
            self.assertEqual(usage.position, 31)
            self.assertEqual(warnings, [supply_tracking.WARNING_MESSAGES["ink"]])

            with rotated.open("a") as output:
                output.write(finish + self._status(60, 3015, "::5401"))
            usage, warnings = tracker.update()
            self.assertEqual((usage.position, warnings), (0, []))

    def test_rebuilds_one_cycle_from_logs_with_previous_counters_present(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "usage.sqlite3"
            with sqlite3.connect(state_path) as db:
                db.execute("""CREATE TABLE usage (id INTEGER PRIMARY KEY, paper INTEGER,
                    ink INTEGER, log_name TEXT, offset INTEGER, ejecting INTEGER)""")
                db.execute("INSERT INTO usage VALUES (1, 15, 31, '', 0, 0)")
            log = root / "liene_photo_pc_20261126_120000.log"
            log.write_text(self._status(60, 3015, "::5401"))
            tracker = supply_tracking.SupplyTracker(state_path, root)
            usage, warnings = tracker.update()
            self.assertEqual((usage.position, warnings), (16, []))

            with log.open("a") as output:
                output.write(self._status(60, 3015, "::8101") + self._status(60, 3015, "::5401"))
            usage, warnings = tracker.update()
            self.assertEqual((usage.position, warnings), (0, []))
            with sqlite3.connect(state_path) as db:
                self.assertEqual(db.execute("SELECT paper, ink FROM usage WHERE id = 1").fetchone(), (15, 31))

    def test_waits_for_complete_status_line_across_polls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "liene_photo_pc_20261126_120000.log"
            ready = self._status(20, 2000)
            log.write_text(self._status(60, 3015, "::5401") + self._status(40, 3031) + ready[:15])
            tracker = supply_tracking.SupplyTracker(root / "usage.sqlite3", root)
            usage, _ = tracker.update()
            self.assertEqual(usage.position, 16)
            with log.open("a") as output:
                output.write(ready[15:] + ready)
            usage, _ = tracker.update()
            self.assertEqual(usage.position, 17)


class SpeechNotificationTests(unittest.TestCase):
    def test_disabled_speech_keeps_logs_and_push_warnings(self) -> None:
        cfg = {"notifications": {"speech_enabled": False}}
        with (
            mock.patch.object(order_fulfill, "load_config", return_value=cfg),
            mock.patch.object(order_fulfill.subprocess, "run") as say,
            mock.patch("builtins.print") as log,
            mock.patch.object(order_fulfill, "notify") as notify,
        ):
            order_fulfill._report_supply_warnings(cfg, ["Paper is low."])
        say.assert_not_called()
        log.assert_called_once_with("Paper is low.", flush=True)
        notify.assert_called_once_with(cfg, "Paper is low.")

    def test_speech_defaults_on_and_can_be_enabled(self) -> None:
        for cfg in ({}, {"notifications": {}}, {"notifications": {"speech_enabled": True}}):
            with (
                self.subTest(cfg=cfg),
                mock.patch.object(order_fulfill, "load_config", return_value=cfg),
                mock.patch.object(order_fulfill.subprocess, "run") as say,
                mock.patch("builtins.print"),
            ):
                order_fulfill._announce_daemon_status("Completed order #42.")
            self.assertEqual(say.call_count, 1)
            self.assertEqual(say.call_args.args[0], ["/usr/bin/say", "Completed order #42."])


class OrderFulfillProgressTests(unittest.TestCase):
    def test_parse_assets_value_reads_quantity_from_url(self) -> None:
        assets = shopify.parse_assets_value(
            "https://example.com/a_generated_grid_x3-sheets_123.png"
        )
        self.assertEqual(len(assets), 1)
        self.assertEqual(assets[0].quantity, 3)

    def test_background_theme_from_url_supports_mischief_maker_slug(self) -> None:
        url = "https://example.com/1855/mischief-maker_generated_grid_x2-sheets_1784775580322.png"
        self.assertEqual(shopify.background_theme_from_url(url), "Mischief Makers")

    def test_background_image_path_from_url_supports_mischief_maker_slug(self) -> None:
        url = "https://example.com/1855/mischief-maker_generated_grid_x2-sheets_1784775580322.png"
        self.assertTrue(shopify.background_image_path_from_url(url).endswith("/_mischief_maker.png"))

    def test_silly_hours_background_accepts_url_format_variations(self) -> None:
        urls = [
            "https://example.com/silly-hours_generated_grid_x1-sheets_123.png",
            "https://example.com/SILLY_HOURS/image.png",
            "https://example.com/sillyhours.png",
            "https://example.com/silly%20launch/hours/image.png",
        ]

        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(shopify.background_theme_from_url(url), "Silly Hours")
                background_path = Path(shopify.background_image_path_from_url(url))
                self.assertEqual(background_path.name, "_silly_hours.png")
                self.assertTrue(background_path.is_file())

    def test_winter_chills_uses_its_own_background(self) -> None:
        for slug in ("winter-chills", "WINTER_CHILLS"):
            url = f"https://example.com/{slug}_generated_grid_x2-sheets_123.png"
            with self.subTest(slug=slug):
                self.assertEqual(shopify.background_theme_from_url(url), "Winter Chills")
                background = Path(shopify.background_image_path_from_url(url))
                self.assertEqual(background.name, "_winter_chills.png")
                self.assertTrue(background.is_file())

    def test_cached_winter_chills_sheet_refreshes_background_only(self) -> None:
        url = "https://example.com/winter-chills_generated_grid_x2-sheets_123.png"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            size = (order_fulfill.OUT_W, order_fulfill.OUT_H)
            jpg = root / "sheet_0.jpg"
            preview = root / "sheet_0_preview.jpg"
            plt = root / "sheet_0.plt"
            jpg.write_bytes(b"Daily Paws")
            preview.write_bytes(b"Daily Paws preview")
            plt.write_text("original cut path")
            Image.new("RGBA", size).save(root / "sheet_0_fg.png")
            sheet = order_fulfill.Sheet(url=url, index=0, jpg=str(jpg), plt=str(plt), theme="Daily Paws")

            with mock.patch.object(order_fulfill, "prepare_sheet") as prepare:
                order_fulfill.ensure_sheet_prepared(sheet, root)
                prepare.assert_not_called()

            self.assertEqual(sheet.theme, "Winter Chills")
            self.assertEqual(plt.read_text(), "original cut path")
            self.assertEqual(Path(sheet.background).name, "_winter_chills.png")
            with Image.open(sheet.background) as background, Image.open(jpg) as print_image:
                reference = Image.alpha_composite(
                    Image.new("RGBA", size, "white"),
                    background.convert("RGBA").resize(size, Image.Resampling.LANCZOS),
                )
                point = (100, 100)
                for value, expected in zip(print_image.getpixel(point), reference.getpixel(point)[:3]):
                    self.assertLessEqual(abs(value - expected), 5)
            with Image.open(preview) as image:
                self.assertEqual(image.size, (size[0] // 3, size[1] // 3))

    def test_merge_plan_with_existing_marks_remote_printed_copies(self) -> None:
        assets = [order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=3)]
        progress = order_fulfill.PrintProgress(
            status="in_progress",
            assets=[
                order_fulfill.AssetProgress(
                    url="https://example.com/a.png",
                    quantity=3,
                    printed=2,
                    status="pending",
                )
            ],
        )
        sheets = order_fulfill._merge_plan_with_existing(assets, None, progress, [])
        self.assertEqual(len(sheets), 1)
        self.assertEqual(sheets[0].status, "prepared")
        self.assertEqual(sheets[0].printed_count, 2)
        self.assertEqual(sheets[0].quantity, 3)

    def test_progress_assets_from_sheets_aggregates_by_url(self) -> None:
        assets = [order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=3)]
        sheets = [
            order_fulfill.Sheet(
                url="https://example.com/a.png",
                index=0,
                quantity=3,
                printed_count=2,
                copy_total=3,
                status="pending",
            ),
        ]
        progress_assets = order_fulfill._progress_assets_from_sheets(assets, sheets)
        self.assertEqual(len(progress_assets), 1)
        self.assertEqual(progress_assets[0].printed, 2)
        self.assertEqual(progress_assets[0].quantity, 3)
        self.assertEqual(progress_assets[0].status, "pending")

    def test_reset_sheet_for_requeue_preserves_printed(self) -> None:
        printed = order_fulfill.Sheet(
            url="https://example.com/a.png",
            index=0,
            quantity=2,
            printed_count=2,
            copy_index=0,
            copy_total=2,
            status="printed",
            job_id=111,
            db_row_id=222,
            file_path="/tmp/111/111.jpg",
        )
        queued = order_fulfill.Sheet(
            url="https://example.com/a.png",
            index=1,
            copy_index=1,
            copy_total=2,
            status="queued",
            job_id=333,
            db_row_id=444,
            file_path="/tmp/333/333.jpg",
            failure_reason="old failure",
            failed_at="2026-07-08T00:00:00+00:00",
            failure_notified_at="2026-07-08T00:01:00+00:00",
        )

        order_fulfill._reset_sheet_for_requeue(printed)
        order_fulfill._reset_sheet_for_requeue(queued)

        self.assertEqual(printed.status, "printed")
        self.assertEqual(printed.job_id, 111)
        self.assertEqual(queued.status, "prepared")
        self.assertIsNone(queued.job_id)
        self.assertIsNone(queued.db_row_id)
        self.assertIsNone(queued.file_path)
        self.assertIsNone(queued.failure_reason)
        self.assertIsNone(queued.failed_at)
        self.assertIsNone(queued.failure_notified_at)

    def test_queue_sheet_uses_remaining_copy_count(self) -> None:
        sheet = order_fulfill.Sheet(
            url="https://example.com/a.png",
            index=0,
            quantity=3,
            printed_count=2,
            jpg="/tmp/a.jpg",
            plt="/tmp/a.plt",
        )
        with mock.patch.object(order_fulfill, "stage_sheet_job", return_value=(123, Path("/tmp/jobdir"))), mock.patch.object(
            order_fulfill.inject, "build_job_info", return_value={"filePath": "/tmp/jobdir/123.jpg"}
        ) as build_job_info_mock, mock.patch.object(
            order_fulfill.inject, "insert_job_row", return_value=(77, None)
        ):
            queued = order_fulfill.queue_sheet(sheet, confirm=True)

        build_job_info_mock.assert_called_once_with(123, Path("/tmp/jobdir"), copies=1)
        self.assertEqual(queued.db_row_id, 77)
        self.assertEqual(queued.status, "queued")

    def test_queue_sheet_calibrates_staged_cut_from_cached_source(self) -> None:
        source_cut = "IN VER0.1.0 KP42 U100,200 D100,200 D800,300 U800,0  @ "
        expected_cut = "IN VER0.1.0 KP42 U120,190 D120,190 D820,290 U820,0  @ "
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jpg = root / "prepared.jpg"
            plt = root / "prepared.plt"
            jpg.write_bytes(b"original artwork")
            plt.write_text(source_cut)
            (root / "profile.json").write_text(json.dumps({"rows_plt": [[0, -20, 10], [1000, -20, 10]]}))
            cfg = {"auto_api": {"cut_calibration_profile": "profile.json"}}
            sheet = order_fulfill.Sheet(url="https://example.com/sheet.png", index=0, jpg=str(jpg), plt=str(plt))

            with mock.patch.object(order_fulfill, "CONFIG_PATH", root / "config.yaml"), mock.patch.object(
                order_fulfill.inject, "APP_SUPPORT", root / "app"
            ), mock.patch.object(order_fulfill.inject, "insert_job_row", return_value=(77, None)) as insert:
                order_fulfill.queue_sheet(sheet, confirm=True, cut_calibration=order_fulfill._cut_calibration_rows(cfg))

            job_info = insert.call_args.args[0]
            self.assertEqual(Path(job_info["pltPath"]).read_text(), expected_cut)
            self.assertEqual(Path(job_info["filePath"]).read_bytes(), jpg.read_bytes())
            self.assertEqual(plt.read_text(), source_cut)

    def test_daemon_announces_completed_orders_and_drained_batches(self) -> None:
        args = SimpleNamespace(
            exclude_tag=[], require_tag=[], fulfillment_status="", q_hold_seconds=1.5,
            limit=100, poll_seconds=2, idle_refresh_seconds=30, interval=10, no_prefetch=True,
        )
        orders = {str(i): {"id": str(i), "name": f"#{i}"} for i in range(1, 5)}
        pending = []

        def queue(order_id, **_):
            pending.append({"order_id": order_id, "order_name": orders[order_id]["name"]})

        def watch(order_name, **_):
            self.assertEqual(pending.pop(0)["order_name"], order_name)
            return {"all_printed": order_name != "#3"}

        with (
            mock.patch.object(order_fulfill, "load_config", return_value={}),
            mock.patch.object(order_fulfill, "make_client", return_value=(None, SimpleNamespace(printed_tag=""), {})),
            mock.patch.object(order_fulfill, "HoldQStopMonitor"),
            mock.patch.object(supply_tracking, "SupplyTracker") as supplies,
            mock.patch.object(order_fulfill, "run_maintenance"),
            mock.patch.object(order_fulfill, "_active_confirmed_ledgers", side_effect=lambda: list(pending)),
            mock.patch.object(order_fulfill, "_maybe_disable_stale_active_ledger", return_value=None),
            mock.patch.object(order_fulfill, "_read_jobs_rows", side_effect=lambda: [(1, '{"jobState": 1}')] if pending else []),
            mock.patch.object(order_fulfill, "_queue_order_for_daemon", side_effect=queue),
            mock.patch.object(order_fulfill, "watch_order", side_effect=watch),
            mock.patch.object(order_fulfill, "_sleep_until"),
            mock.patch.object(order_fulfill, "_next_shopify_order_to_queue", side_effect=[
                None, orders["1"], orders["2"], None, None, orders["3"], None,
                orders["4"], None, order_fulfill.DaemonStopRequested(),
            ]),
            mock.patch.object(order_fulfill.subprocess, "run") as speak,
        ):
            supplies.return_value.update.return_value = (supply_tracking.SupplyUsage(), [])
            self.assertEqual(order_fulfill.cmd_daemon(args), 0)
            supplies.return_value.update.assert_called_once_with()

        self.assertEqual([call.args[0] for call in speak.call_args_list], [
            ["/usr/bin/say", "Completed order #1."],
            ["/usr/bin/say", "Completed order #2."],
            ["/usr/bin/say", "Completed batch. Watching for more orders."],
            ["/usr/bin/say", "Completed order #4."],
            ["/usr/bin/say", "Completed batch. Watching for more orders."],
        ])

    def test_select_assets_can_filter_by_index_and_match(self) -> None:
        assets = [
            order_fulfill.PrintAsset(url="https://example.com/daily-paws.png", quantity=1),
            order_fulfill.PrintAsset(url="https://example.com/jurassic-paws.png", quantity=1),
            order_fulfill.PrintAsset(url="https://example.com/lazy-days.png", quantity=1),
        ]

        selected = order_fulfill._select_assets(assets, asset_index=1)
        self.assertEqual([asset.url for asset in selected], ["https://example.com/jurassic-paws.png"])

        selected = order_fulfill._select_assets(assets, match="jurassic")
        self.assertEqual([asset.url for asset in selected], ["https://example.com/jurassic-paws.png"])

    def test_apply_copies_override_replaces_selected_asset_quantity(self) -> None:
        assets = [order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=2)]
        overridden = order_fulfill._apply_copies_override(assets, copies=1)
        self.assertEqual(len(overridden), 1)
        self.assertEqual(overridden[0].url, "https://example.com/a.png")
        self.assertEqual(overridden[0].quantity, 1)

    def test_apply_copies_override_requires_single_asset(self) -> None:
        assets = [
            order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=2),
            order_fulfill.PrintAsset(url="https://example.com/b.png", quantity=2),
        ]
        with self.assertRaises(SystemExit):
            order_fulfill._apply_copies_override(assets, copies=1)

    def test_cmd_print_order_queues_without_shopify_tracking(self) -> None:
        args = SimpleNamespace(
            order="1781",
            limit=0,
            copies=None,
            confirm=True,
            no_watch=True,
            poll_seconds=2.0,
            idle_refresh_seconds=30.0,
        )
        order = {"id": "gid://shopify/Order/1781", "name": "#1781"}
        assets = [
            order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=2),
            order_fulfill.PrintAsset(url="https://example.com/b.png", quantity=1),
        ]

        def fake_prepare(sheet, _workdir):
            sheet.jpg = f"/tmp/{sheet.index}.jpg"
            sheet.plt = f"/tmp/{sheet.index}.plt"
            return sheet

        def fake_queue(sheet, *, confirm, cut_calibration=None):
            self.assertTrue(confirm)
            sheet.job_id = 1000 + sheet.index
            sheet.db_row_id = 2000 + sheet.index
            sheet.status = "queued"
            return sheet

        with mock.patch.object(order_fulfill, "make_client", return_value=(object(), object(), {})), mock.patch.object(
            order_fulfill, "fetch_order", return_value=(order, assets)
        ), mock.patch.object(
            order_fulfill, "ensure_sheet_prepared", side_effect=fake_prepare
        ), mock.patch.object(
            order_fulfill, "clear_live_queue",
            return_value=order_fulfill.QueueClearResult(removed_rows=0, removed_dirs=0, cleared_file_paths=set()),
        ) as clear_mock, mock.patch.object(
            order_fulfill, "queue_sheet", side_effect=fake_queue
        ) as queue_mock, mock.patch.object(
            order_fulfill, "save_ledger"
        ) as save_mock, mock.patch.object(
            order_fulfill, "_sync_shopify_tracking"
        ) as sync_mock, mock.patch.object(
            order_fulfill, "_run_post_queue_click_flow"
        ) as click_flow_mock, mock.patch.object(
            order_fulfill, "watch_untracked_queue"
        ) as watch_mock:
            rc = order_fulfill.cmd_print_order(args)

        self.assertEqual(rc, 0)
        clear_mock.assert_called_once()
        self.assertEqual(queue_mock.call_count, 2)
        save_mock.assert_not_called()
        sync_mock.assert_not_called()
        click_flow_mock.assert_called_once()
        watch_mock.assert_not_called()

    def test_cmd_print_order_copies_override_queues_single_copy(self) -> None:
        args = SimpleNamespace(
            order="1861",
            limit=0,
            asset_index=0,
            match="",
            copies=1,
            confirm=True,
            no_watch=True,
            poll_seconds=2.0,
            idle_refresh_seconds=30.0,
        )
        order = {"id": "gid://shopify/Order/1861", "name": "#1861"}
        assets = [order_fulfill.PrintAsset(url="https://example.com/all-the-feels.png", quantity=2)]

        def fake_prepare(sheet, _workdir):
            sheet.jpg = f"/tmp/{sheet.index}.jpg"
            sheet.plt = f"/tmp/{sheet.index}.plt"
            return sheet

        def fake_queue(sheet, *, confirm, cut_calibration=None):
            self.assertTrue(confirm)
            self.assertEqual(sheet.quantity, 1)
            sheet.job_id = 1000 + sheet.index
            sheet.db_row_id = 2000 + sheet.index
            sheet.status = "queued"
            return sheet

        with mock.patch.object(order_fulfill, "make_client", return_value=(object(), object(), {})), mock.patch.object(
            order_fulfill, "fetch_order", return_value=(order, assets)
        ), mock.patch.object(
            order_fulfill, "ensure_sheet_prepared", side_effect=fake_prepare
        ), mock.patch.object(
            order_fulfill, "clear_live_queue",
            return_value=order_fulfill.QueueClearResult(removed_rows=0, removed_dirs=0, cleared_file_paths=set()),
        ), mock.patch.object(
            order_fulfill, "queue_sheet", side_effect=fake_queue
        ) as queue_mock, mock.patch.object(
            order_fulfill, "_run_post_queue_click_flow"
        ) as click_flow_mock, mock.patch.object(
            order_fulfill, "watch_untracked_queue"
        ) as watch_mock:
            rc = order_fulfill.cmd_print_order(args)

        self.assertEqual(rc, 0)
        self.assertEqual(queue_mock.call_count, 1)
        click_flow_mock.assert_called_once()
        watch_mock.assert_not_called()

    def test_cmd_time_order_queues_and_reports(self) -> None:
        args = SimpleNamespace(
            order="1809",
            limit=0,
            asset_index=None,
            match="",
            copies=None,
            confirm=True,
            poll_seconds=1.0,
            idle_refresh_seconds=30.0,
        )
        order = {"id": "gid://shopify/Order/1809", "name": "#1809"}
        assets = [order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=1)]

        def fake_prepare(sheet, _workdir):
            sheet.jpg = f"/tmp/{sheet.index}.jpg"
            sheet.plt = f"/tmp/{sheet.index}.plt"
            return sheet

        def fake_queue(sheet, *, confirm, cut_calibration=None):
            sheet.job_id = 1000 + sheet.index
            sheet.db_row_id = 2000 + sheet.index
            sheet.file_path = f"/tmp/{sheet.index}.jpg"
            sheet.status = "queued"
            return sheet

        report = order_fulfill.TimedPrintReport(
            order_id=order["id"],
            order_name=order["name"],
            started_at="2026-07-17T00:00:00+00:00",
            finished_at="2026-07-17T00:00:05+00:00",
            laps=[
                order_fulfill.TimedLap(
                    sheet_index=0,
                    file_path="/tmp/0.jpg",
                    url=assets[0].url,
                    copies=1,
                    started_at="2026-07-17T00:00:00+00:00",
                    finished_at="2026-07-17T00:00:05+00:00",
                    duration_seconds=5.0,
                )
            ],
            total_jobs=1,
            total_copies=1,
            report_path="/tmp/report.json",
        )

        with mock.patch.object(order_fulfill, "make_client", return_value=(object(), object(), {})), mock.patch.object(
            order_fulfill, "fetch_order", return_value=(order, assets)
        ), mock.patch.object(
            order_fulfill, "ensure_sheet_prepared", side_effect=fake_prepare
        ), mock.patch.object(
            order_fulfill, "clear_live_queue",
            return_value=order_fulfill.QueueClearResult(removed_rows=0, removed_dirs=0, cleared_file_paths=set()),
        ), mock.patch.object(
            order_fulfill, "queue_sheet", side_effect=fake_queue
        ) as queue_mock, mock.patch.object(
            order_fulfill, "_run_post_queue_click_flow"
        ) as click_flow_mock, mock.patch.object(
            order_fulfill, "watch_timed_untracked_queue", return_value=report
        ) as watch_mock:
            rc = order_fulfill.cmd_time_order(args)

        self.assertEqual(rc, 0)
        self.assertEqual(queue_mock.call_count, 1)
        click_flow_mock.assert_called_once()
        watch_mock.assert_called_once()

    def test_refill_stop_count_only_counts_refills_before_next_batch(self) -> None:
        self.assertEqual(order_fulfill._refill_stop_count(0, 18), 0)
        self.assertEqual(order_fulfill._refill_stop_count(18, 18), 0)
        self.assertEqual(order_fulfill._refill_stop_count(19, 18), 1)
        self.assertEqual(order_fulfill._refill_stop_count(36, 18), 1)
        self.assertEqual(order_fulfill._refill_stop_count(37, 18), 2)

    def test_estimate_unfulfilled_prints_counts_only_remaining_copies(self) -> None:
        class FakeClient:
            def list_orders_with_note_attributes(self, limit):
                self.limit = limit
                return [
                    {
                        "id": "gid://shopify/Order/1",
                        "name": "#1001",
                        "createdAt": "2026-07-17T00:00:00Z",
                        "displayFulfillmentStatus": "UNFULFILLED",
                        "closedAt": None,
                        "cancelledAt": None,
                        "tags": [],
                        "customAttributes": [],
                    },
                    {
                        "id": "gid://shopify/Order/2",
                        "name": "#1002",
                        "createdAt": "2026-07-17T00:01:00Z",
                        "displayFulfillmentStatus": "UNFULFILLED",
                        "closedAt": None,
                        "cancelledAt": None,
                        "tags": ["Stickers Printed"],
                        "customAttributes": [],
                    },
                    {
                        "id": "gid://shopify/Order/3",
                        "name": "#1003",
                        "createdAt": "2026-07-17T00:02:00Z",
                        "displayFulfillmentStatus": "FULFILLED",
                        "closedAt": None,
                        "cancelledAt": None,
                        "tags": [],
                        "customAttributes": [],
                    },
                ]

        def fake_fetch_order_state(client, _sc, order_id):
            if order_id.endswith("/1"):
                return (
                    {"id": order_id, "name": "#1001", "createdAt": "2026-07-17T00:00:00Z"},
                    [order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=3)],
                    order_fulfill.PrintProgress(
                        status="in_progress",
                        assets=[
                            order_fulfill.AssetProgress(
                                url="https://example.com/a.png",
                                quantity=3,
                                printed=1,
                                status="pending",
                            )
                        ],
                    ),
                    [],
                )
            raise AssertionError(f"unexpected order fetch: {order_id}")

        sc = SimpleNamespace(printed_tag="Stickers Printed")
        with mock.patch.object(order_fulfill, "fetch_order_state", side_effect=fake_fetch_order_state), mock.patch.object(
            order_fulfill, "load_ledger", return_value=None
        ):
            estimate = order_fulfill.estimate_unfulfilled_prints(
                FakeClient(),
                sc,
                limit=25,
                require_tags=[],
                exclude_tags=["Stickers Printed"],
                fulfillment_status="unfulfilled",
                sheet_seconds=162.0,
                refill_every_sheets=18,
                refill_seconds=120.0,
            )

        self.assertEqual(len(estimate.orders), 1)
        self.assertEqual(estimate.orders[0].order_name, "#1001")
        self.assertEqual(estimate.orders[0].remaining_jobs, 1)
        self.assertEqual(estimate.orders[0].remaining_sheets, 2)
        self.assertEqual(estimate.total_jobs, 1)
        self.assertEqual(estimate.total_sheets, 2)
        self.assertEqual(estimate.refill_stops, 0)
        self.assertEqual(estimate.print_seconds, 324.0)
        self.assertEqual(estimate.total_seconds, 324.0)

    def test_watch_timed_untracked_queue_records_lap_when_row_disappears(self) -> None:
        order = {"id": "gid://shopify/Order/1809", "name": "#1809"}
        sheet = order_fulfill.Sheet(
            url="https://example.com/a.png",
            index=0,
            quantity=1,
            file_path="/tmp/a.jpg",
            status="queued",
        )
        rows_processing = [(1, json.dumps({"filePath": "/tmp/a.jpg", "jobState": 2}))]
        rows_done = []
        with tempfile.TemporaryDirectory() as tmp:
            timing_dir = Path(tmp)
            with mock.patch.object(order_fulfill, "load_config", return_value={}), mock.patch.object(
                order_fulfill.queue_monitor, "LogCursor"
            ) as cursor_cls, mock.patch.object(
                order_fulfill, "_read_jobs_rows", side_effect=[rows_processing, rows_done]
            ), mock.patch.object(
                order_fulfill, "_maybe_retry_failed_rows", side_effect=lambda rows, **kwargs: (rows, False)
            ), mock.patch.object(
                order_fulfill, "_monitor_untracked_queue"
            ), mock.patch.object(
                order_fulfill.queue_monitor, "count_job_states", side_effect=[
                    SimpleNamespace(pending=0, processing=1, failed=0, other=0),
                    SimpleNamespace(pending=0, processing=0, failed=0, other=0),
                ]
            ), mock.patch.object(
                order_fulfill.queue_monitor, "printer_is_in_fail_state", return_value=False
            ), mock.patch.object(
                order_fulfill, "run_maintenance"
            ), mock.patch.object(
                order_fulfill, "TIMING_DIR", timing_dir
            ), mock.patch(
                "time.sleep"
            ):
                cursor = cursor_cls.return_value
                cursor.recent_lines.return_value = []
                report = order_fulfill.watch_timed_untracked_queue(
                    order,
                    [sheet],
                    started_at=time.time() - 5,
                    poll_seconds=0.1,
                    idle_refresh_seconds=30.0,
                )

        self.assertEqual(len(report.laps), 1)
        self.assertEqual(report.laps[0].sheet_index, 0)
        self.assertTrue(report.report_path)

    def test_clear_order_local_state_removes_ledger_and_prep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_dir = Path(tmp)
            ledger_path = ledger_dir / "1794.json"
            prep_dir = ledger_dir / "1794_prep"
            ledger_path.write_text("{}")
            prep_dir.mkdir()
            (prep_dir / "sheet_0.jpg").write_text("x")

            with mock.patch.object(order_fulfill, "LEDGER_DIR", ledger_dir), mock.patch.object(
                order_fulfill, "clear_live_queue",
                return_value=order_fulfill.QueueClearResult(
                    removed_rows=8, removed_dirs=8, cleared_file_paths=set()
                ),
            ) as clear_mock:
                summary = order_fulfill.clear_order_local_state("#1794", confirm=True)

        clear_mock.assert_called_once()
        self.assertEqual(summary["queue_rows_removed"], 8)
        self.assertTrue(summary["ledger_removed"])
        self.assertTrue(summary["prep_removed"])
        self.assertFalse(ledger_path.exists())
        self.assertFalse(prep_dir.exists())

    def test_clear_order_local_state_dry_run_does_not_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_dir = Path(tmp)
            ledger_path = ledger_dir / "1794.json"
            prep_dir = ledger_dir / "1794_prep"
            ledger_path.write_text("{}")
            prep_dir.mkdir()

            with mock.patch.object(order_fulfill, "LEDGER_DIR", ledger_dir), mock.patch.object(
                order_fulfill, "clear_live_queue"
            ) as clear_mock:
                summary = order_fulfill.clear_order_local_state("#1794", confirm=False)
                clear_mock.assert_not_called()
                self.assertEqual(summary["queue_rows_removed"], 0)
                self.assertTrue(ledger_path.exists())
                self.assertTrue(prep_dir.exists())

    def test_cmd_clear_order_normalizes_hash_and_calls_local_reset(self) -> None:
        args = SimpleNamespace(order="1794", confirm=True)
        summary = {
            "ledger_path": "/tmp/1794.json",
            "prep_dir": "/tmp/1794_prep",
            "queue_rows_removed": 8,
            "queue_dirs_removed": 8,
            "ledger_removed": True,
            "prep_removed": True,
        }
        with mock.patch.object(
            order_fulfill, "clear_order_local_state", return_value=summary
        ) as clear_mock:
            rc = order_fulfill.cmd_clear_order(args)

        self.assertEqual(rc, 0)
        clear_mock.assert_called_once_with("#1794", confirm=True)

    def test_watch_untracked_queue_returns_false_when_only_exhausted_failures_remain(self) -> None:
        rows = [(7, json.dumps({"filePath": "/tmp/a.jpg", "jobState": 5}))]
        counts = SimpleNamespace(pending=0, processing=0, failed=1, other=0)

        def fake_retry(_rows, *, ledger, alert_state, cfg, recent_log_lines, tesseract_path):
            self.assertIsNone(ledger)
            alert_state.exhausted_failed_files.add("/tmp/a.jpg")
            return rows, False

        with mock.patch.object(order_fulfill, "load_config", return_value={}), mock.patch.object(
            order_fulfill.queue_monitor, "LogCursor"
        ) as cursor_cls, mock.patch.object(
            order_fulfill, "_read_jobs_rows", return_value=rows
        ), mock.patch.object(
            order_fulfill, "_maybe_retry_failed_rows", side_effect=fake_retry
        ), mock.patch.object(
            order_fulfill, "_monitor_untracked_queue"
        ), mock.patch.object(
            order_fulfill.queue_monitor, "count_job_states", return_value=counts
        ):
            cursor = cursor_cls.return_value
            cursor.recent_lines.return_value = []
            result = order_fulfill.watch_untracked_queue(
                poll_seconds=0.1,
                idle_refresh_seconds=30.0,
            )

        self.assertFalse(result)

    def test_run_post_queue_click_flow_skips_when_printer_in_fail_state(self) -> None:
        cfg = {"template_threshold": 0.9, "click_pause": 0.2}
        with mock.patch.object(
            order_fulfill.queue_monitor, "read_recent_log_lines", return_value=["x"]
        ), mock.patch.object(
            order_fulfill.queue_monitor, "printer_is_in_fail_state", return_value=True
        ), mock.patch.object(
            order_fulfill.queue_monitor, "run_queue_refresh_click_flow"
        ) as click_mock:
            order_fulfill._run_post_queue_click_flow(cfg)

        click_mock.assert_not_called()

    def test_run_post_queue_click_flow_runs_with_config_thresholds(self) -> None:
        cfg = {"template_threshold": 0.9, "click_pause": 0.2}
        result = SimpleNamespace(success=True, details="ok", actions=["restart_app", "continue_printing"])
        with mock.patch.object(
            order_fulfill.queue_monitor, "read_recent_log_lines", return_value=["x"]
        ), mock.patch.object(
            order_fulfill.queue_monitor, "printer_is_in_fail_state", return_value=False
        ), mock.patch.object(
            order_fulfill.queue_monitor, "run_queue_refresh_click_flow", return_value=result
        ) as click_mock:
            order_fulfill._run_post_queue_click_flow(cfg)

        click_mock.assert_called_once_with(threshold=0.9, click_pause=0.2)

    def test_is_transient_shopify_error_detects_internal_error(self) -> None:
        exc = shopify.ShopifyError("Shopify API error: [{'extensions': {'code': 'INTERNAL_SERVER_ERROR'}}]")
        self.assertTrue(order_fulfill._is_transient_shopify_error(exc))

    def test_safe_sync_shopify_tracking_swallows_shopify_error(self) -> None:
        ledger = {}
        with mock.patch.object(
            order_fulfill, "_sync_shopify_tracking", side_effect=shopify.ShopifyError("boom")
        ):
            changed = order_fulfill._safe_sync_shopify_tracking(
                {"id": "gid://shopify/Order/1"},
                [order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=1)],
                ledger,
                client=object(),
                sc=object(),
                context="test",
            )

        self.assertFalse(changed)
        self.assertEqual(ledger["shopify_sync_error"], "boom")

    def test_label_order_if_complete_swallows_shopify_error(self) -> None:
        ledger = {
            "order_id": "gid://shopify/Order/1",
            "order_name": "#1001",
            "sheets": [{"status": "printed", "quantity": 1, "printed_count": 1}],
        }
        fake_client = mock.Mock()
        fake_client.mark_order_printed.side_effect = shopify.ShopifyError("mark failed")
        sc = SimpleNamespace(printed_at_key="printed_at", printed_tag="Stickers Printed")
        with mock.patch.object(order_fulfill, "make_client", return_value=(fake_client, sc, {})):
            changed = order_fulfill._label_order_if_complete(ledger, confirm=True)

        self.assertTrue(changed)
        self.assertFalse(ledger["order_labeled"])
        self.assertEqual(ledger["order_label_error"], "mark failed")

    def test_clear_live_queue_deletes_rows_and_jobdirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_support = root / "Application Support/com.hannto.photomacos"
            queue_root = app_support / "user123" / "printJob"
            queue_root.mkdir(parents=True)
            db_path = app_support / "ht_device_kit.db"

            jobdir = queue_root / "1001"
            jobdir.mkdir()
            (jobdir / "1001.jpg").write_text("jpg")
            (jobdir / "cut.plt").write_text("plt")

            orphan_dir = queue_root / "orphan"
            orphan_dir.mkdir()
            (orphan_dir / "stale.txt").write_text("stale")

            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, jobInfo TEXT)")
                conn.execute(
                    "INSERT INTO jobs (jobInfo) VALUES (?)",
                    (json.dumps({"filePath": str(jobdir / "1001.jpg"), "jobState": 1}),),
                )
                conn.commit()
            finally:
                conn.close()

            with mock.patch.object(order_fulfill.inject, "DB_PATH", db_path), mock.patch.object(
                order_fulfill.inject, "APP_SUPPORT", app_support
            ), mock.patch.object(order_fulfill.inject, "ACTIVE_USER_ID", "user123"):
                result = order_fulfill.clear_live_queue()

            self.assertEqual(result.removed_rows, 1)
            self.assertEqual(result.removed_dirs, 2)
            self.assertIn(str(jobdir / "1001.jpg"), result.cleared_file_paths)
            self.assertFalse(jobdir.exists())
            self.assertFalse(orphan_dir.exists())
            self.assertTrue(any(p.name.startswith("ht_device_kit.db.bak.") for p in app_support.iterdir()))

            conn = sqlite3.connect(db_path)
            try:
                remaining = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(remaining, 0)

    def test_retry_failed_rows_sets_jobstate_back_to_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ht_device_kit.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, update_time INTEGER, jobInfo TEXT)"
                )
                conn.execute(
                    "INSERT INTO jobs (jobInfo, update_time) VALUES (?, ?)",
                    (json.dumps({"filePath": "/tmp/a.jpg", "jobState": 5}), 1),
                )
                conn.commit()
            finally:
                conn.close()

            with mock.patch.object(order_fulfill.inject, "DB_PATH", db_path):
                rows = [(1, json.dumps({"filePath": "/tmp/a.jpg", "jobState": 5}))]
                result = order_fulfill.retry_failed_rows(rows)

            self.assertEqual(result.retried_rows, 1)
            self.assertEqual(result.retried_files, ["/tmp/a.jpg"])

            conn = sqlite3.connect(db_path)
            try:
                stored = conn.execute("SELECT jobInfo FROM jobs").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(json.loads(stored)["jobState"], 1)

    def test_clear_failure_state_for_retried_files_resets_sheet_failure(self) -> None:
        ledger = {
            "sheets": [
                {
                    "file_path": "/tmp/a.jpg",
                    "status": "failed",
                    "failure_reason": "Unknown error",
                    "failed_at": "2026-07-08T00:00:00+00:00",
                    "failure_notified_at": "2026-07-08T00:01:00+00:00",
                }
            ]
        }
        changed = order_fulfill._clear_failure_state_for_retried_files(ledger, ["/tmp/a.jpg"])
        self.assertTrue(changed)
        self.assertEqual(ledger["sheets"][0]["status"], "pending")
        self.assertIsNone(ledger["sheets"][0]["failure_reason"])
        self.assertEqual(ledger["sheets"][0]["retry_count"], 1)

    def test_refresh_failed_prints_summary_tracks_counts_and_clears_on_print(self) -> None:
        ledger = {
            "sheets": [
                {
                    "index": 2,
                    "url": "https://example.com/a.png",
                    "file_path": "/tmp/a.jpg",
                    "status": "pending",
                    "failure_reason": None,
                    "failed_at": None,
                    "fail_count": 2,
                    "retry_count": 2,
                }
            ]
        }
        changed = order_fulfill._refresh_failed_prints_summary(ledger)
        self.assertTrue(changed)
        self.assertEqual(ledger["failed_prints"][0]["fail_count"], 2)
        self.assertEqual(ledger["failed_prints"][0]["retry_count"], 2)

        ledger["sheets"][0]["status"] = "printed"
        ledger["sheets"][0]["printed_count"] = 1
        changed = order_fulfill._refresh_failed_prints_summary(ledger)
        self.assertTrue(changed)
        self.assertEqual(ledger["failed_prints"], [])

    def test_maybe_retry_failed_rows_stops_after_three_retries(self) -> None:
        rows = [(7, json.dumps({"filePath": "/tmp/a.jpg", "jobState": 5}))]
        ledger = {
            "order_name": "#1001",
            "sheets": [
                {
                    "index": 0,
                    "file_path": "/tmp/a.jpg",
                    "retry_count": 3,
                    "failure_notified_at": None,
                    "retry_exhausted_notified_at": None,
                }
            ],
        }
        cfg = {"notifications": {"later_url": ""}}
        with mock.patch.object(order_fulfill.queue_monitor, "describe_supply_issue", return_value=None), mock.patch.object(
            order_fulfill.queue_monitor, "describe_failure_reason", return_value="Unknown error"
        ), mock.patch.object(order_fulfill, "retry_failed_rows") as retry_mock:
            retry_mock.return_value = order_fulfill.RetryResult(retried_rows=0, retried_files=[])
            next_rows, changed = order_fulfill._maybe_retry_failed_rows(
                rows,
                ledger=ledger,
                alert_state=None,
                cfg=cfg,
                recent_log_lines=[],
                tesseract_path="",
            )

        self.assertTrue(changed)
        self.assertEqual(next_rows, rows)
        retry_mock.assert_called_once_with(rows, allowed_file_paths=set())
        self.assertIsNotNone(ledger["sheets"][0]["retry_exhausted_notified_at"])

    def test_active_confirmed_ledgers_only_returns_incomplete_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_dir = Path(tmp)
            (ledger_dir / "a.json").write_text(
                json.dumps(
                    {
                        "order_name": "#1001",
                        "confirmed": True,
                        "started_at": "2026-07-08T00:00:01+00:00",
                        "sheets": [{"status": "queued"}],
                    }
                )
            )
            (ledger_dir / "b.json").write_text(
                json.dumps(
                    {
                        "order_name": "#1002",
                        "confirmed": True,
                        "started_at": "2026-07-08T00:00:00+00:00",
                        "sheets": [{"status": "printed", "quantity": 1, "printed_count": 1}],
                    }
                )
            )
            (ledger_dir / "c.json").write_text(
                json.dumps(
                    {
                        "order_name": "#1003",
                        "confirmed": False,
                        "started_at": "2026-07-08T00:00:02+00:00",
                        "sheets": [{"status": "queued"}],
                    }
                )
            )
            (ledger_dir / "d.json").write_text(
                json.dumps(
                    {
                        "order_name": "#1004",
                        "confirmed": True,
                        "daemon_ignore": True,
                        "started_at": "2026-07-08T00:00:03+00:00",
                        "sheets": [{"status": "queued"}],
                    }
                )
            )

            with mock.patch.object(order_fulfill, "LEDGER_DIR", ledger_dir):
                active = order_fulfill._active_confirmed_ledgers()

        self.assertEqual([ledger["order_name"] for ledger in active], ["#1001"])

    def test_next_shopify_order_to_queue_returns_first_pending_candidate(self) -> None:
        class FakeClient:
            def list_orders_with_note_attributes(self, limit):
                return [
                    {
                        "id": "gid://shopify/Order/1",
                        "name": "#1001",
                        "createdAt": "2026-07-08T00:00:00Z",
                        "displayFulfillmentStatus": "UNFULFILLED",
                        "closedAt": "2026-07-08T00:10:00Z",
                        "cancelledAt": None,
                        "tags": [],
                        "customAttributes": [],
                    },
                    {
                        "id": "gid://shopify/Order/2",
                        "name": "#1002",
                        "createdAt": "2026-07-08T00:01:00Z",
                        "displayFulfillmentStatus": "UNFULFILLED",
                        "closedAt": None,
                        "cancelledAt": None,
                        "tags": [],
                        "customAttributes": [],
                    },
                ]

        sc = type("SC", (), {"assets_note_key": "", "printed_tag": "Stickers Printed"})()

        def fake_fetch_order_state(client, _sc, order_id):
            if order_id.endswith("/1"):
                return (
                    {"id": order_id, "name": "#1001"},
                    [order_fulfill.PrintAsset(url="https://example.com/a.png", quantity=1)],
                    order_fulfill.PrintProgress(
                        status="completed",
                        assets=[
                            order_fulfill.AssetProgress(
                                url="https://example.com/a.png",
                                quantity=1,
                                printed=1,
                                status="printed",
                            )
                        ],
                    ),
                    ["https://example.com/a.png"],
                )
            return (
                {"id": order_id, "name": "#1002"},
                [order_fulfill.PrintAsset(url="https://example.com/b.png", quantity=1)],
                None,
                [],
            )

        with mock.patch.object(order_fulfill, "fetch_order_state", side_effect=fake_fetch_order_state), mock.patch.object(
            order_fulfill, "load_ledger", return_value=None
        ):
            order = order_fulfill._next_shopify_order_to_queue(
                FakeClient(),
                sc,
                limit=10,
                require_tags=[],
                exclude_tags=[],
                fulfillment_status="unfulfilled",
            )

        self.assertIsNotNone(order)
        self.assertEqual(order["name"], "#1002")

    def test_maybe_disable_stale_active_ledger_marks_closed_remote_order_ignored(self) -> None:
        ledger = {
            "order_id": "gid://shopify/Order/1792",
            "order_name": "#1792",
            "confirmed": True,
            "sheets": [{"status": "queued"}],
        }
        sc = type("SC", (), {"printed_tag": "Stickers Printed"})()
        remote_order = {
            "id": "gid://shopify/Order/1792",
            "name": "#1792",
            "closedAt": "2026-07-09T05:57:57Z",
            "cancelledAt": None,
            "tags": ["Stickers Printed"],
        }

        with mock.patch.object(
            order_fulfill, "fetch_order_state", return_value=(remote_order, [], None, [])
        ), mock.patch.object(order_fulfill, "_write_ledger") as write_mock:
            reason = order_fulfill._maybe_disable_stale_active_ledger(
                ledger,
                client=object(),
                sc=sc,
            )

        self.assertIn("closed", reason)
        self.assertTrue(ledger["daemon_ignore"])
        self.assertEqual(ledger["daemon_ignore_reason"], reason)
        write_mock.assert_called_once()

    def test_cleanup_completed_order_preps_removes_old_terminal_prep_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_dir = Path(tmp)
            prep_dir = ledger_dir / "1001_prep"
            prep_dir.mkdir()
            (prep_dir / "sheet_0.jpg").write_text("jpg")
            ledger_path = ledger_dir / "1001.json"
            ledger_path.write_text(json.dumps({"order_name": "#1001", "all_printed": True}))
            old_ts = time.time() - 20 * 86400
            os.utime(prep_dir, (old_ts, old_ts))

            with mock.patch.object(order_fulfill, "LEDGER_DIR", ledger_dir):
                removed = order_fulfill._cleanup_completed_order_preps(retention_days=14)

        self.assertEqual(removed, 1)
        self.assertFalse(prep_dir.exists())

    def test_monitor_liene_app_size_notifies_once_on_threshold_crossing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob = root / "blob.bin"
            blob.write_bytes(b"x" * 4096)
            cfg = {"auto_api": {"liene_app_size_alert_gb": 0.000001, "liene_app_size_path": str(root)}}
            state = {}

            with mock.patch.object(order_fulfill, "notify") as notify_mock:
                summary = order_fulfill._monitor_liene_app_size(cfg, state)
                self.assertEqual(summary["liene_app_size_alert_state_changed"], 1)
                notify_mock.assert_called_once()

                summary = order_fulfill._monitor_liene_app_size(cfg, state)
                self.assertEqual(summary["liene_app_size_alert_state_changed"], 0)
                notify_mock.assert_called_once()

            blob.unlink()
            summary = order_fulfill._monitor_liene_app_size(cfg, state)
            self.assertEqual(summary["liene_app_size_alert_state_changed"], 1)
            self.assertFalse(state["alerts"]["liene_app_size_above_threshold"])


if __name__ == "__main__":
    unittest.main()
