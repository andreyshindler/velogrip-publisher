"""yt-dlp is retried as a browser (--impersonate) only when a site blocks bots (Pixabay's Cloudflare check)."""
import unittest
from unittest import mock

from pipeline import download
from pipeline.media import PipelineError


class Retry(unittest.TestCase):
    def calls(self, errors):
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            if errors:
                raise PipelineError(errors.pop(0))
            return mock.Mock(stdout="Title\n")
        with mock.patch.object(download, "run", fake_run):
            try:
                download._ytdlp(["-x", "https://pixabay.com/music/x/"])
            except PipelineError:
                pass
        return seen

    def test_plain_first(self):
        seen = self.calls([])
        self.assertEqual(seen, [["yt-dlp", "-x", "https://pixabay.com/music/x/"]])

    def test_cloudflare_block_retries_as_chrome(self):
        seen = self.calls(["ERROR: [generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge"])
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1][:3], ["yt-dlp", "--impersonate", "chrome"])

    def test_other_errors_are_not_retried(self):
        seen = self.calls(["ERROR: Unsupported URL: https://photos.google.com/x"])
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
