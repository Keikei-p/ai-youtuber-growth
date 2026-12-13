from __future__ import annotations

import math
import re
import shutil
import subprocess
from pathlib import Path


_MEAN_RE = re.compile(
    r"mean_volume:\\s*(-?inf|-?\\d+(?:\\.\\d+)?)\\s*dB",
    re.IGNORECASE,
)
_PEAK_RE = re.compile(
    r"max_volume:\\s*(-?inf|-?\\d+(?:\\.\\d+)?)\\s*dB",
    re.IGNORECASE,
)

# Speech below both thresholds is treated as absent/inaudible. These limits
# are deliberately conservative for normal VOICEVOX and recorded narration.
SILENCE_MEAN_DBFS = -55.0
SILENCE_PEAK_DBFS = -50.0


def _parse_dbfs(pattern: re.Pattern[str], output: str) -> float | None:
    match = pattern.search(output)
    if not match:
        return None
    value = float(match.group(1))
    return value if math.isfinite(value) else None


def inspect_audio_signal(
    audio_path: str | Path,
    *,
    timeout: int = 60,
) -> dict:
    """Measure an audio stream with FFmpeg volumedetect without changing it."""
    path = Path(audio_path)
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError("AUDIO_FILE_MISSING_OR_EMPTY")

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFMPEG_REQUIRED_FOR_AUDIO_VALIDATION")

    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=max(5, int(timeout)),
        check=False,
    )
    output = (result.stderr or "") + "\\n" + (result.stdout or "")
    if result.returncode != 0:
        raise ValueError("AUDIO_DECODE_OR_STREAM_VALIDATION_FAILED")

    mean_db = _parse_dbfs(_MEAN_RE, output)
    peak_db = _parse_dbfs(_PEAK_RE, output)
    if mean_db is None and peak_db is None:
        # FFmpeg reports digital silence as -inf; distinguish it from a
        # missing volumedetect report by checking for the explicit tokens.
        if "mean_volume: -inf" in output and "max_volume: -inf" in output:
            return {
                "mean_volume_dbfs": None,
                "peak_volume_dbfs": None,
                "silent": True,
            }
        raise ValueError("AUDIO_SIGNAL_METRICS_UNAVAILABLE")

    silent = (
        mean_db is None
        or peak_db is None
        or mean_db <= SILENCE_MEAN_DBFS
        or peak_db <= SILENCE_PEAK_DBFS
    )
    return {
        "mean_volume_dbfs": mean_db,
        "peak_volume_dbfs": peak_db,
        "silent": silent,
    }


def validate_audio_signal(audio_path: str | Path) -> dict:
    """Raise ValueError before rendering when narration is silent or inaudible."""
    result = inspect_audio_signal(audio_path)
    if result["silent"]:
        raise ValueError("AUDIO_SILENT_OR_NEAR_SILENT")
    return result
