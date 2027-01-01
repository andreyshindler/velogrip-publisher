"""iPhone originals: a spatial-audio track ffmpeg cannot decode must be passed over."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from pipeline import media


def probed(*audio_codecs):
    streams = [{"codec_type": "video", "codec_name": "hevc", "width": 2160, "height": 3840, "avg_frame_rate": "30/1"}]
    streams += [{"codec_type": "audio", "codec_name": c, "codec_tag_string": "apac" if c == "unknown" else "mp4a"}
                for c in audio_codecs]
    out = json.dumps({"streams": streams, "format": {"duration": "4.0"}})
    return mock.patch.object(media, "run", return_value=subprocess.CompletedProcess([], 0, out, ""))


class AudioTracks(unittest.TestCase):
    def test_the_track_ffmpeg_can_decode_is_used(self):
        for codecs, stream in ((["aac"], 0), (["unknown", "aac"], 1), (["aac", "unknown"], 0)):
            with probed(*codecs):
                info = media.probe(Path("clip.mov"))
            self.assertEqual((info.has_audio, info.audio_stream, info.audio_codec), (True, stream, "aac"), codecs)

    def test_only_unreadable_sound_is_no_sound(self):
        with probed("unknown"):
            info = media.probe(Path("clip.mov"))
        self.assertFalse(info.has_audio)

    def test_every_reader_maps_that_track(self):
        with probed("unknown", "aac"), mock.patch.object(media, "audio_stream", return_value=1):
            media.extract_audio(Path("a.mov"), Path("a.wav"))
            media.timeline_audio([(Path("a.mov"), 4.0, True), (Path("b.mov"), 4.0, True)], Path("all.wav"))
            calls = [" ".join(map(str, c.args[0])) for c in media.run.call_args_list]
        self.assertIn("-map 0:a:1", calls[0])
        self.assertIn("[0:a:1]", calls[1])
        self.assertIn("[1:a:1]", calls[1])


if __name__ == "__main__":
    unittest.main()
