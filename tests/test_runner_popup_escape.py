import logging
import unittest
from unittest.mock import patch

from src.liene_bot.runner import handle_post_cut, try_press_escape_once


class TryPressEscapeOnceTests(unittest.TestCase):
    def test_presses_escape_once_and_returns_true(self) -> None:
        logger = logging.getLogger("test")
        with patch("src.liene_bot.runner.ui.press_key") as press_key, patch(
            "src.liene_bot.runner.safe_sleep"
        ) as safe_sleep:
            result = try_press_escape_once(None, logger, reason="clear popup check")

        self.assertTrue(result)
        press_key.assert_called_once_with("esc")
        safe_sleep.assert_called_once()

    def test_returns_false_when_pressing_escape_fails(self) -> None:
        logger = logging.getLogger("test")
        with patch("src.liene_bot.runner.ui.press_key", side_effect=RuntimeError("boom")):
            result = try_press_escape_once(None, logger, reason="clear popup check")

        self.assertFalse(result)

    def test_handle_post_cut_runs_cleanup_helpers(self) -> None:
        logger = logging.getLogger("test")
        with patch("src.liene_bot.runner.clear_start_back_later") as clear_popups, patch(
            "src.liene_bot.runner.maybe_clear_stuck_print_page"
        ) as maybe_clear_stuck:
            handle_post_cut(None, None, logger)

        clear_popups.assert_called_once()
        maybe_clear_stuck.assert_called_once()
