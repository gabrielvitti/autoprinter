import signal
import subprocess
import sys
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from auto_api import order_fulfill as printer


class DaemonShutdownTests(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(exclude_tag=[], require_tag=[], fulfillment_status="",
            q_hold_seconds=1.5, limit=100, poll_seconds=2, idle_refresh_seconds=30,
            interval=120, no_prefetch=False)
        self.handler = None
        self.previous_handler = object()
        self.pending = [{"order_id": "1", "order_name": "#1"},
                        {"order_id": "2", "order_name": "#2"}]
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        def patch(name, **kwargs):
            return self.stack.enter_context(mock.patch.object(printer, name, **kwargs))
        def install(sig, handler):
            self.assertEqual(sig, signal.SIGINT)
            if self.handler is None:
                self.handler = handler
            return self.previous_handler
        self.signal = self.stack.enter_context(mock.patch.object(printer.signal, "signal", side_effect=install))
        self.output = self.stack.enter_context(mock.patch("builtins.print"))
        patch("load_config", return_value={})
        patch("make_client", return_value=(None, SimpleNamespace(printed_tag=""), {}))
        patch("HoldQStopMonitor")
        tracker = self.stack.enter_context(mock.patch.object(printer.supply_tracking, "SupplyTracker"))
        tracker.return_value.update.return_value = (None, [])
        patch("run_maintenance")
        patch("_active_confirmed_ledgers", side_effect=lambda: list(self.pending))
        patch("_maybe_disable_stale_active_ledger", return_value=None)
        self.rows = patch("_read_jobs_rows", side_effect=lambda: [(1, '{"jobState": 1}')] if self.pending else [])
        self.queue = patch("_queue_order_for_daemon")
        self.next_order = patch("_next_shopify_order_to_queue", side_effect=AssertionError("Must not fetch another order"))
        self.sleep = patch("_sleep_until")
        self.reconcile = patch("reconcile_order")
        self.patch = patch

    def stop(self):
        self.handler(signal.SIGINT, None)

    def completed(self):
        return {"all_printed": True, "order_labeled": True}

    def assert_restored(self):
        self.signal.assert_called_with(signal.SIGINT, self.previous_handler)

    def test_first_interrupt_finishes_current_and_queued_orders_without_prefetching_more(self):
        watched = []
        def watch(name, **kwargs):
            watched.append(name)
            if name == "#1":
                self.assertTrue(kwargs["prefetch_allowed"]())
                self.stop()
            self.assertFalse(kwargs["prefetch_allowed"]())
            self.pending.pop(0)
            return self.completed()
        self.patch("watch_order", side_effect=watch)
        self.assertEqual(printer.cmd_daemon(self.args), 0)
        self.assertEqual(watched, ["#1", "#2"])
        self.next_order.assert_not_called()
        self.queue.assert_not_called()
        self.assert_restored()

    def test_prefetch_search_already_underway_can_finish_after_the_queue_becomes_empty(self):
        self.pending = self.pending[:1]
        thread = mock.Mock()
        thread.is_alive.side_effect = [True, False]
        def watch(name, **kwargs):
            self.pending.pop(0)
            if name == "#1":
                kwargs["prefetch_threads"].append(thread)
                self.stop()
            return self.completed()
        def wait(*args, **kwargs):
            self.assertFalse(self.pending)
            self.pending.append({"order_id": "2", "order_name": "#2"})
        self.sleep.side_effect = wait
        watching = self.patch("watch_order", side_effect=watch)
        self.assertEqual(printer.cmd_daemon(self.args), 0)
        self.assertEqual([call.args[0] for call in watching.call_args_list], ["#1", "#2"])
        self.next_order.assert_not_called()

    def test_second_interrupt_forces_exit_and_keeps_unfinished_jobs(self):
        def watch(*args, **kwargs):
            self.stop()
            self.stop()
        self.patch("watch_order", side_effect=watch)
        self.assertEqual(printer.cmd_daemon(self.args), 130)
        self.assertEqual(len(self.pending), 2)
        self.assert_restored()

    def test_completion_errors_are_retried_before_a_successful_exit(self):
        self.pending = self.pending[:1]
        def watch(*args, **kwargs):
            self.stop()
            self.pending.clear()
            return {"all_printed": True, "order_labeled": False, "shopify_sync_error": "offline"}
        self.patch("watch_order", side_effect=watch)
        self.reconcile.side_effect = [
            {"all_printed": True, "order_labeled": False, "shopify_sync_error": "offline"},
            self.completed(),
        ]
        self.assertEqual(printer.cmd_daemon(self.args), 0)
        self.assertEqual(self.reconcile.call_count, 2)
        self.reconcile.assert_called_with("#1", confirm=True)
        self.sleep.assert_called_once()

    def test_interrupt_during_order_lookup_does_not_queue_the_result(self):
        self.pending.clear()
        def lookup(*args, **kwargs):
            self.stop()
            return {"id": "new", "name": "#3"}
        self.next_order.side_effect = lookup
        self.assertEqual(printer.cmd_daemon(self.args), 0)
        self.queue.assert_not_called()

    def test_idle_interrupt_wakes_the_poll_wait_and_exits(self):
        self.pending.clear()
        self.next_order.side_effect = None
        self.next_order.return_value = None
        def wait(*args, **kwargs):
            self.stop()
            self.assertTrue(kwargs["wake_check"]())
        self.sleep.side_effect = wait
        self.assertEqual(printer.cmd_daemon(self.args), 0)
        self.assertEqual(self.next_order.call_count, 1)

    def test_failed_jobs_do_not_claim_everything_was_printed(self):
        self.pending = self.pending[:1]
        def watch(*args, **kwargs):
            self.stop()
            self.pending.clear()
            return {"all_printed": False}
        self.patch("watch_order", side_effect=watch)
        self.assertEqual(printer.cmd_daemon(self.args), 1)
        self.assertTrue(any("Some sheets failed" in str(call) for call in self.output.call_args_list))


class DaemonSignalIntegrationTests(unittest.TestCase):
    def test_real_sigint_drains_once_and_second_sigint_interrupts(self):
        script = r"""
import sys, time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock
from auto_api import order_fulfill as printer
args = SimpleNamespace(exclude_tag=[], require_tag=[], fulfillment_status="",
    q_hold_seconds=1.5, limit=100, poll_seconds=2, idle_refresh_seconds=30,
    interval=120, no_prefetch=False)
pending = [{"order_id": "1", "order_name": "#1"}]
def watch(name, **kwargs):
    print("READY_FOR_INTERRUPT", flush=True)
    while kwargs["prefetch_allowed"]():
        time.sleep(0.01)
    if sys.argv[1] == "force":
        print("READY_FOR_SECOND_INTERRUPT", flush=True)
        while True:
            time.sleep(0.01)
    pending.clear()
    return {"all_printed": True, "order_labeled": True}
with ExitStack() as stack:
    def patch(name, **kwargs):
        return stack.enter_context(mock.patch.object(printer, name, **kwargs))
    patch("load_config", return_value={})
    patch("make_client", return_value=(None, SimpleNamespace(printed_tag=""), {}))
    patch("HoldQStopMonitor")
    tracker = stack.enter_context(mock.patch.object(printer.supply_tracking, "SupplyTracker"))
    tracker.return_value.update.return_value = (None, [])
    patch("run_maintenance")
    patch("_active_confirmed_ledgers", side_effect=lambda: list(pending))
    patch("_maybe_disable_stale_active_ledger", return_value=None)
    patch("_read_jobs_rows", side_effect=lambda: [(1, '{"jobState": 1}')] if pending else [])
    patch("watch_order", side_effect=watch)
    patch("_announce_daemon_status")
    patch("_next_shopify_order_to_queue", side_effect=AssertionError("Unexpected next order"))
    raise SystemExit(printer.cmd_daemon(args))
"""
        for mode, expected_exit in (("finish", 0), ("force", 130)):
            with self.subTest(mode=mode):
                process = subprocess.Popen([sys.executable, "-B", "-c", script, mode],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    # A timeout also catches startup failures or a signal handler regression.
                    import threading
                    timer = threading.Timer(10, process.kill)
                    timer.start()
                    lines = []
                    for line in process.stdout:
                        lines.append(line)
                        if line.strip() == "READY_FOR_INTERRUPT":
                            process.send_signal(signal.SIGINT)
                        elif line.strip() == "READY_FOR_SECOND_INTERRUPT":
                            process.send_signal(signal.SIGINT)
                    _, errors = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, expected_exit, errors + "".join(lines))
                    self.assertIn("Finishing queued orders", "".join(lines))
                    if mode == "finish":
                        self.assertIn("Safe to shut down", "".join(lines))
                    else:
                        self.assertNotIn("Safe to shut down", "".join(lines))
                finally:
                    timer.cancel()
                    if process.poll() is None:
                        process.kill()
                        process.wait()


class PrefetchShutdownGateTests(unittest.TestCase):
    def test_watch_does_not_start_a_prefetch_after_stop_is_requested(self):
        ledger = {"confirmed": True, "order_id": "1", "order_name": "#1", "sheets": [
            {"url": "https://example.com/a.png", "index": 0, "quantity": 1, "status": "pending"}]}
        with ExitStack() as stack:
            def patch(name, **kwargs):
                return stack.enter_context(mock.patch.object(printer, name, **kwargs))
            patch("load_ledger", return_value=ledger)
            patch("load_config", return_value={})
            patch("make_client", return_value=(None, None, {}))
            stack.enter_context(mock.patch.object(printer.queue_monitor, "LogCursor"))
            patch("_read_jobs_rows", return_value=[])
            patch("_maybe_retry_failed_rows", return_value=([], False))
            patch("_update_ledger_from_rows", return_value=(ledger, False))
            patch("_order_is_terminal", side_effect=[False, True])
            stack.enter_context(mock.patch.object(printer.queue_monitor, "printer_is_in_fail_state", return_value=False))
            stack.enter_context(mock.patch.object(printer.time, "sleep"))
            thread = stack.enter_context(mock.patch.object(printer.threading, "Thread"))
            result = printer.watch_order("#1", confirm_label=True, poll_seconds=2,
                idle_refresh_seconds=30, prefetch_next=True, prefetch_allowed=lambda: False)
        self.assertIs(result, ledger)
        thread.assert_not_called()

    def test_successful_sync_clears_an_old_error(self):
        ledger = {"shopify_sync_error": "offline"}
        with mock.patch.object(printer, "_sync_shopify_tracking"):
            self.assertTrue(printer._safe_sync_shopify_tracking({}, [], ledger,
                client=None, sc=None, context="test"))
        self.assertNotIn("shopify_sync_error", ledger)


if __name__ == "__main__":
    unittest.main()
