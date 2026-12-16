"""Make local listening copies without changing the synced WAVs."""

import array
import os
import subprocess
import tempfile
import wave
from pathlib import Path


def enhance(source):
    if source.parent.name != "raw":
        raise ValueError("Expected raw folder")
    dest = source.parent.parent / "enhanced" / source.name
    if dest.is_file():
        return False
    with wave.open(str(source), "rb") as wav:
        frames = wav.getnframes()
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (
            1,
            2,
            16000,
        ):
            raise ValueError("Expected mono PCM16 at 16 kHz")
        start = array.array("h", wav.readframes(640))
    if not frames:
        return False
    filters = ["highpass=f=80:p=2:precision=f64"]
    # Only fade the Capsule startup transient, not every rotated segment.
    if frames > 3200 and max(map(abs, start[:16])) >= 32767:
        filters.append("afade=t=in:st=0.04:d=0.08")
    filters += [
        "acompressor=threshold=0.025:ratio=3:attack=5:release=220:makeup=12:detection=rms",
        "alimiter=limit=0.88:attack=5:release=80:level=false:latency=true",
        f"apad=whole_len={frames}",
        f"atrim=end_sample={frames}",
    ]
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        output = Path(tmp) / "listening.wav"
        subprocess.run(
            [
                os.getenv("M5DAYLOG_FFMPEG") or "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-i",
                str(source),
                "-af",
                ",".join(filters),
                "-c:a",
                "pcm_s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(output),
            ],
            check=True,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        with wave.open(str(output), "rb") as wav:
            if wav.getnframes() != frames:
                raise ValueError("Length mismatch")
        output.rename(dest)
    return True


def generate(library):
    count = failures = 0
    for source in sorted(library.glob("*/*/*/raw/*.wav")):
        try:
            count += int(enhance(source))
        except (
            OSError,
            subprocess.CalledProcessError,
            ValueError,
            wave.Error,
            EOFError,
        ) as err:
            failures += 1
            print("補正失敗", type(err).__name__, flush=True)
            if isinstance(err, FileNotFoundError):
                break
    print(f"音量補正済みWAV 新規 {count} 件、失敗 {failures} 件", flush=True)
    return failures


if __name__ == "__main__":
    from daylog import LIB

    raise SystemExit(bool(generate(LIB)))
