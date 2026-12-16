import io
import sys
import tempfile
import wave
from pathlib import Path
from unittest.mock import patch

import daylog as d

sys.path.insert(0, str(d.ROOT / "pc/tests"))
from test_sync import write_device


def main():
    with tempfile.TemporaryDirectory() as name:
        root = Path(name)
        src = root / "source"
        d.LIB = root / "archive"
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setparams((1, 2, 16000, 0, "NONE", ""))
            w.writeframes(bytes([0, 0, 0, 1]) * 8000)
        write_device(src, buf.getvalue())
        d.DB = root / "state/library.db"
        d.time.sleep = lambda _: None
        with patch.object(d, "devices", return_value=[src]):
            assert d.run() == 0 and d.run() == 0
            (raw,) = d.LIB.glob("*/*/*/raw/*.wav")
            (enhanced,) = d.LIB.glob("*/*/*/enhanced/*.wav")
            assert raw.read_bytes() == buf.getvalue()
            with wave.open(str(enhanced)) as out:
                assert out.getnframes() == 16000
            assert d.generate(d.LIB) == 0

        with (
            patch.object(d, "devices", return_value=[src]),
            patch.object(
                d, "matched_port", side_effect=[d.PortPending(), "MOCK_PORT"]
            ) as probe,
        ):
            assert d.wait_for_port(src) == "MOCK_PORT" and probe.call_count == 2
        with (
            patch.object(d, "devices", side_effect=[[src], []]),
            patch.object(d, "matched_port", side_effect=d.PortPending()),
        ):
            try:
                d.wait_for_port(src)
            except RuntimeError as err:
                assert "changed" in str(err)
            else:
                raise AssertionError("Disconnected device accepted")
        with (
            patch.object(sys, "argv", ["daylog.py", "--watch", "--release"]),
            patch.object(d, "devices", side_effect=[[], [src], [src], [], [src]]),
            patch.object(d, "release", side_effect=[0, 3]) as release,
        ):
            assert d.run() == 3 and release.call_count == 2
        print("PASS: delayed port, disconnect, one release per arrival, stop on error")


if __name__ == "__main__":
    main()
