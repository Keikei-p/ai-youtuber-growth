from __future__ import annotations

import math
import shutil
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from mirai_engines.quality_engine import analyze_probe_data
from video.audio_validation import inspect_audio_signal, validate_audio_signal


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
class AudioSignalValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_wave(self, name: str, amplitude: int) -> Path:
        path = self.root / name
        rate = 24000
        count = rate * 2
        samples = bytearray()
        for index in range(count):
            value = int(amplitude * math.sin(2 * math.pi * 220 * index / rate))
            samples.extend(struct.pack("<h", value))
        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            handle.writeframes(bytes(samples))
        return path

    def test_digital_silence_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "AUDIO_SILENT_OR_NEAR_SILENT"):
            validate_audio_signal(self.write_wave("silent.wav", 0))

    def test_near_silent_voice_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "AUDIO_SILENT_OR_NEAR_SILENT"):
            validate_audio_signal(self.write_wave("quiet.wav", 1))

    def test_valid_voice_is_accepted(self) -> None:
        report = validate_audio_signal(self.write_wave("voice.wav", 1800))
        self.assertFalse(report["silent"])
        self.assertIsNotNone(report["mean_volume_dbfs"])
        self.assertIsNotNone(report["peak_volume_dbfs"])

    def test_missing_audio_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "AUDIO_FILE_MISSING_OR_EMPTY"):
            inspect_audio_signal(self.root / "missing.wav")

    def test_silent_audio_fails_technical_quality_gate(self) -> None:
        probe = {
            "streams": [
                {
                    "codec_type": "video",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "24/1",
                },
                {"codec_type": "audio", "codec_name": "aac"},
            ],
            "format": {"duration": "2.0"},
        }
        report = analyze_probe_data(
            probe,
            file_size=100_000,
            audio_signal={
                "mean_volume_dbfs": None,
                "peak_volume_dbfs": None,
                "silent": True,
            },
        )
        self.assertFalse(report.passed)
        self.assertIn(
            "audio_silent_or_near_silent",
            [issue.code for issue in report.issues],
        )


if __name__ == "__main__":
    unittest.main()
