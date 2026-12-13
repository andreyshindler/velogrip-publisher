"""The owner is told when the footage arrived below 1080p (often Telegram's compression)."""
import os
import unittest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:fake")
os.environ.setdefault("TELEGRAM_ALLOWED_USER_ID", "42")

from bot.app import low_resolution_warning


def meta(w, h):
    return {"info": {"width": w, "height": h}}


class LowResolution(unittest.TestCase):
    def test_warns_below_1080p(self):
        for w, h in ((1280, 720), (720, 1280), (854, 480)):
            text = low_resolution_warning(meta(w, h))
            self.assertIsNotNone(text, (w, h))
            self.assertIn(f"{w}x{h}", text)
            self.assertIn("כקובץ", text)

    def test_quiet_at_1080p_and_up(self):
        for w, h in ((1920, 1080), (1080, 1920), (3840, 2160), (2160, 3840)):
            self.assertIsNone(low_resolution_warning(meta(w, h)), (w, h))

    def test_missing_info(self):
        self.assertIsNone(low_resolution_warning({}))
        self.assertIsNone(low_resolution_warning(meta(0, 0)))


if __name__ == "__main__":
    unittest.main()
