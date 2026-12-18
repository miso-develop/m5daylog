import errno
import io
import json
import sys
import tempfile
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import daylog as d
from discharge import measured_curve, remaining, update_curve

sys.path.insert(0, str(d.ROOT / "pc/tests"))
from test_sync import DEVICE_ID, write_device
from m5daylog.sync import IntegrityError
from m5daylog.capacity import FreeSpace64
from m5daylog.release import EjectTarget


class ClockTests(TestCase):
    def test_intake(self):
        with (
            patch.object(d, "NativeWin32DeviceApi"),
            patch.object(d, "WindowsHostReleasePort") as host,
            patch.object(d, "wait_for_port", return_value="MOCK_PORT"),
            patch.object(d, "inspect_device", return_value={"deviceId": DEVICE_ID}),
            patch.object(d, "copy_recordings") as sync,
            patch.object(d, "WindowsCapacityReader") as capacity,
            patch.object(d, "set_clock") as clock,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            port = host.return_value
            volume = r"\\?\Volume{00000000-0000-0000-0000-000000000000}" + "\\"
            port.resolve_target.return_value = EjectTarget(
                DEVICE_ID, "X:\\", volume, 1, "disk", "parent", "usb"
            )
            sync.return_value.conflicts = 1
            self.assertEqual(d.release("X:\\"), 3)
            clock.assert_not_called()
            port.release_storage.assert_not_called()
            sync.return_value.conflicts = 0
            capacity.return_value.query.return_value = FreeSpace64(100, 200, 100)
            self.assertEqual(d.release("X:\\"), 0)
            capacity.return_value.query.assert_called_once_with(volume)
            self.assertIn("16時間分", output.getvalue())
            clock.assert_called_once_with("MOCK_PORT", DEVICE_ID)
            port.release_storage.assert_called_once()
            clock.side_effect = TimeoutError()
            self.assertEqual(d.release("X:\\"), 3)
            port.release_storage.assert_called_once()
            clock.side_effect = None
            root = "X:\\"
            failure = OSError(errno.EIO, "test")
            with (
                patch.object(d, "devices", return_value=[root]) as devices,
                patch.object(d.time, "sleep"),
            ):
                sync.side_effect = [failure, sync.return_value]
                port.release_storage.reset_mock()
                clock.reset_mock()
                self.assertEqual(d.release(root), 0)
                port.release_storage.assert_called_once()
                clock.assert_called_once()
                for error, count in (
                    (failure, 2),
                    (IntegrityError(errno.EIO, "test"), 1),
                    (OSError(errno.ENOSPC, "test"), 1),
                ):
                    sync.reset_mock()
                    sync.side_effect = error
                    self.assertEqual(d.release(root), 3)
                    self.assertEqual(sync.call_count, count)
                devices.return_value = ["Y:\\"]
                sync.reset_mock()
                sync.side_effect = failure
                self.assertEqual(d.release(root), 3)
                sync.assert_called_once()
                port.release_storage.assert_called_once()
                clock.assert_called_once()

    def test_clock(self):
        with patch("serial.Serial") as serial:
            link = serial.return_value.__enter__.return_value
            commands = []

            def respond(*_):
                request = json.loads(link.write.call_args.args[0])
                name = request["cmd"]
                commands.append(name)
                if name == "GET_INFO":
                    result = {"deviceId": DEVICE_ID}
                elif name == "GET_STATUS":
                    result = {"state": "USB_SYNC", "rtcCorrectionPending": pending}
                else:
                    result = {"time": request["args"]["time"], "eventPending": True}
                return json.dumps({"id": request["id"], "ok": True, "result": result})

            link.read_until.side_effect = respond
            pending = False
            d.set_clock("MOCK_PORT", DEVICE_ID)
            self.assertEqual(commands, ["GET_INFO", "GET_STATUS", "SET_TIME"])
            commands.clear()
            pending = True
            d.set_clock("MOCK_PORT", DEVICE_ID)
            self.assertEqual(commands, ["GET_INFO", "GET_STATUS"])
            commands.clear()
            with self.assertRaises(RuntimeError):
                d.set_clock("MOCK_PORT", "different")
            self.assertEqual(commands, ["GET_INFO"])


class BatteryTests(TestCase):
    def test_curve(self):
        start = dict(event="state", to="RECORDING", batteryMv=4170,
                     timestamp="2026-01-01T23:00:00+09:00")
        stop = {"event": "state", "from": "RECORDING", "to": "LOW_BATTERY_STOP",
                "batteryMv": 3598, "timestamp": "2026-01-02T00:30:00+09:00"}
        samples = {1: 4000, 2: 3800}
        points = measured_curve(start, stop, samples)
        self.assertEqual(remaining(points, 3900), 2700)
        self.assertEqual(remaining(points, 3598), 0)
        self.assertIsNone(remaining(points, 4200))
        self.assertIsNone(remaining(points, None))
        self.assertEqual(measured_curve(start, dict(stop, to="ERROR"), samples), [])
        self.assertEqual(measured_curve(start, dict(stop, to="USB_PREPARE"), samples), [])
        self.assertEqual(measured_curve(start, stop, {1: 4000, 3: 3800}), [])
        self.assertEqual(measured_curve(start, dict(stop, timestamp=None), samples), [])
        self.assertEqual(remaining([(0, 4150), (1800, 3900), (3600, 3910),
                                    (5400, 3600)], 3900), 1800)
        with tempfile.TemporaryDirectory() as tmp, patch.object(d, "LIB", Path(tmp) / "out"):
            root = Path(tmp) / "card"
            log = root / "M5DAYLOG/events.jsonl"
            log.parent.mkdir(parents=True)
            events = [start, *[dict(event="rotation_battery", segment=n, batteryMv=mv)
                               for n, mv in samples.items()], stop,
                      dict(event="state", to="RECOVER"), dict(start, batteryMv=3900)]
            log.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
            with patch("sys.stdout", new_callable=io.StringIO) as out:
                d.report_battery(root)
            self.assertIn("残り約45分", out.getvalue())
            folder = d.LIB / "battery"
            self.assertEqual(update_curve(folder, []), points)
            self.assertNotIn("2026", (folder / "discharge.csv").read_text())
            ET.parse(folder / "discharge.svg")
            self.assertFalse((root / "battery").exists())

    def test_battery(self):
        self.assertEqual(d.battery_text(None), "測定値なし")
        self.assertIn("約50%", d.battery_text(3900))
        self.assertIn("約100%", d.battery_text(4200))
        self.assertIn("約0%", d.battery_text(3550))
        with tempfile.TemporaryDirectory() as tmp, patch.object(d, "LIB", Path(tmp) / "out"):
            root = Path(tmp)
            d.report_battery(root)
            log = root / "M5DAYLOG/events.jsonl"
            log.parent.mkdir()
            rows = [
                ("RECOVER", "RECORDING", None),
                ("RECORDING", "ERROR", None),
                ("RECOVER", "RECORDING", 4180),
                ("RECORDING", "LOW_BATTERY_STOP", 3598),
                ("BOOT", "RECOVER", None),
                ("RECOVER", "RECORDING", 3890),
                ("RECORDING", "USB_PREPARE", 3880),
            ]
            log.write_text("\n".join(
                json.dumps({"event": "state", "from": a, "to": b, "batteryMv": mv})
                for a, b, mv in rows
            ) + "\n{", encoding="utf-8")
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                d.report_battery(root)
            previous, latest = output.getvalue().splitlines()[-2:]
            self.assertIn("4.180 V", previous)
            self.assertIn("3.598 V", previous)
            self.assertIn("低電圧", previous)
            self.assertIn("3.890 V", latest)
            self.assertIn("3.880 V", latest)
            self.assertIn("USB接続", latest)

            events = [
                {"event": "state", "to": "RECORDING", "batteryMv": 4150},
                {"event": "rotation_battery", "segment": 1, "batteryMv": 4030},
                {"event": "state", "from": "RECORDING", "to": "LOW_BATTERY_STOP", "batteryMv": 3600},
                {"event": "rotation_battery", "segment": 3, "batteryMv": 3740},
                {"event": "state", "to": "RECOVER"},
                {"event": "rotation_battery", "segment": 4, "batteryMv": 4200},
                {"event": "state", "to": "RECORDING", "batteryMv": 3900},
                {"event": "rotation_battery", "segment": 1, "batteryMv": 3800},
            ]
            log.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                d.report_battery(root)
            first, second = output.getvalue().split("直近")
            self.assertIn("00:30 経過  4.030 V", first)
            self.assertIn("01:30 経過  3.740 V", first)
            self.assertNotIn("02:00", first)
            self.assertIn("00:30 経過  3.800 V", second)
            self.assertNotIn("01:30", second)


def main():
    BatteryTests().test_battery()
    BatteryTests().test_curve()
    ClockTests().test_intake()
    ClockTests().test_clock()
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

        # The first segment must be checked even if the newest one is valid.
        manifest = src / "M5DAYLOG/manifest.json"
        data = json.loads(manifest.read_text())
        first = data["recordings"][0]
        second = dict(
            first,
            recordingId="33333333-3333-4333-8333-333333333333",
            filename="recordings/second.wav",
            startedAt=data["updatedAt"],
        )
        (manifest.parent / second["filename"]).write_bytes(buf.getvalue())
        data["recordings"].append(second)
        first["durationMs"] = 999
        manifest.write_text(json.dumps(data))
        with TestCase().assertRaisesRegex(ValueError, "WAV duration"):
            d.copy_recordings(src)
        first["durationMs"] = 1000
        manifest.write_text(json.dumps(data))
        assert d.copy_recordings(src).reused == 2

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
            patch.object(d, "devices", side_effect=[[], [src], [src]]),
            patch.object(d, "release", side_effect=[0, 3]) as release,
        ):
            assert d.run() == 3 and release.call_count == 2
        print("PASS: delayed port, disconnect, one release per arrival, stop on error")


if __name__ == "__main__":
    main()
