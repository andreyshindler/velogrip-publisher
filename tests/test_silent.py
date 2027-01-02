"""A reel without speech: nothing is transcribed, and the editor is told why there are no words."""

import dataclasses
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import config, editor, media, run
from pipeline.jobs import Job


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class Silent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip = Path(self.tmp.name) / "a.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=270x480:r=30:d=3", "-f", "lavfi", "-i",
                        "sine=f=300:d=3", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(self.clip)],
                       check=True)
        self.settings = dataclasses.replace(config.load(), editor="none")

    def prepared(self, how, source):
        job, steps = Job.create(Path(self.tmp.name) / "jobs"), []
        with mock.patch.object(run.transcribe, "sentence_languages") as said, \
                mock.patch.object(run.transcribe, "transcribe_spans") as heard:
            how(job, source, self.settings, speech=False, progress=lambda step, *a: steps.append(step))
        self.assertFalse(said.called or heard.called)
        self.assertNotIn("transcribe", steps)
        meta = job.read_json("meta.json")
        self.assertEqual((meta["silent"], meta["words"], meta["info"]["has_audio"]), (True, 0, True))
        self.assertFalse(run.speech_outdated(job), "a re-edit does not transcribe it either")
        return job

    def test_one_clip(self):
        job = self.prepared(run.prepare, str(self.clip))
        with mock.patch.object(run.editor, "make_plan", side_effect=RuntimeError("stop")) as plan, \
                self.assertRaises(RuntimeError):
            run.draft(job, self.settings)
        self.assertTrue(plan.call_args.kwargs["silent"])

    def test_several_clips(self):
        self.prepared(run.prepare_many, [str(self.clip), str(self.clip)])

    def test_the_editor_is_told(self):
        info = media.MediaInfo(30, 1080, 1920, 30, True, "h264", "yuv420p", "aac")
        for silent in (True, False):
            text = editor.build_prompt(instruction="", info=info, words=[], interval=1, max_seconds=30, silent=silent)
            self.assertEqual("nobody speaks in it" in text, silent)
