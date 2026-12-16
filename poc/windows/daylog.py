"""Local Capsule PoC. Keep the original files and verify incremental copies."""

import argparse
import array
import ctypes
import json
import os
import statistics
import sys
import time
import wave
import winreg
from pathlib import Path

from enhance import generate

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "pc/src"))
from m5daylog.cli import inspect_device
from m5daylog.db import resolve_db_path
from m5daylog.release import SyncReleaseCoordinator, UsbSessionIoGate
from m5daylog.sync import resolve_library_root, sync_device
from m5daylog.windows_release import NativeWin32DeviceApi, WindowsHostReleasePort

LIB = resolve_library_root(os.getenv("M5DAYLOG_LIBRARY_DIR") or ROOT / ".local/recordings")
DB = resolve_db_path(data_dir=os.getenv("M5DAYLOG_DATA_DIR") or str(ROOT / ".local"))


class PortPending(RuntimeError):
    pass


def matched_port(root):
    api = NativeWin32DeviceApi()
    port = WindowsHostReleasePort(api, contracts_dir=str(ROOT / "contracts"))
    identity = json.loads((root / "M5DAYLOG/device.json").read_text(encoding="utf-8"))[
        "deviceId"
    ]
    target = port.resolve_target(str(root), identity)
    matches = []
    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM"
    ) as key:
        for i in range(winreg.QueryInfoKey(key)[1]):
            name = winreg.EnumValue(key, i)[1]
            try:
                endpoint = api.cdc_interface(name)
            except Exception:
                continue
            if endpoint.physical_usb_instance_id == target.usb_physical_instance_id:
                matches.append(name)
    if not matches:
        raise PortPending("USB serial port not ready")
    if len(matches) != 1:
        raise RuntimeError("Cannot identify a unique matching USB port")
    port.revalidate_target(target, matches[0])
    return matches[0]


def set_clock(root):
    import uuid
    from datetime import datetime, timezone

    import serial

    with serial.Serial(matched_port(root), 115200, timeout=4, write_timeout=2) as link:
        request = {
            "id": str(uuid.uuid4()),
            "cmd": "SET_TIME",
            "args": {"time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        }
        link.write((json.dumps(request, separators=(",", ":")) + "\n").encode("ascii"))
        reply = json.loads(link.read_until(b"\n", 1024))
        if reply.get("id") != request["id"] or reply.get("ok") is not True:
            raise RuntimeError(
                "Clock change not confirmed: " + str(reply.get("error", {}).get("code"))
            )
        print("Device clock set:", reply["result"]["time"])


def copy_recordings(root):
    result = sync_device(
        root, library_root=LIB, db_path=DB, contracts_dir=ROOT / "contracts"
    )
    print(
        f"Copied {result.copied}, existing {result.reused}, conflicts {result.conflicts}",
        flush=True,
    )
    if result.conflicts:
        return result
    manifest = json.loads((root / "M5DAYLOG/manifest.json").read_text(encoding="utf-8"))
    if not manifest["recordings"]:
        raise ValueError("No WAV files")
    latest = max(manifest["recordings"], key=lambda r: r["startedAt"])
    folder = LIB.joinpath(*latest["startedAt"][:10].split("-"), "raw")
    path = next(p for p in folder.glob("*.wav") if p.stem == latest["recordingId"])
    inspect_audio(path)
    print("WAV検証完了", flush=True)
    return result


def wait_for_port(root):
    # Windows may expose MSC before CDC. Only retry discovery, never release.
    for attempt in range(15):
        if list(devices()) != [root]:
            raise RuntimeError("USB drive changed before intake")
        try:
            return matched_port(root)
        except (PortPending, FileNotFoundError):
            if attempt == 14:
                raise
            time.sleep(1)


def release(root):
    contracts = str(ROOT / "contracts")
    port = WindowsHostReleasePort(NativeWin32DeviceApi(), contracts_dir=contracts)
    outcome = SyncReleaseCoordinator(port).run(
        mount_root=str(root),
        cdc_port=wait_for_port(root),
        device_id=lambda: inspect_device(root, contracts_dir=contracts)["deviceId"],
        sync=lambda: copy_recordings(root),
        gate=UsbSessionIoGate(),
    )
    print(outcome.status, outcome.reason, flush=True)
    return 0 if outcome.success else 3


def devices():
    kernel = ctypes.windll.kernel32
    drives = kernel.GetLogicalDrives()
    for i in range(2, 26):
        if drives & (1 << i):
            root = Path(chr(65 + i) + ":/")
            try:
                if (
                    kernel.GetDriveTypeW(str(root)) == 2
                    and (root / "M5DAYLOG/device.json").is_file()
                ):
                    yield root
            except OSError:
                continue


def inspect_audio(path):
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (
            1,
            2,
            16000,
        ):
            raise ValueError("Unexpected WAV format")
        count = wav.getnframes()
        samples = array.array("h", wav.readframes(min(count, 16000 * 15)))
        if not samples or len(samples) != min(count, 16000 * 15):
            raise ValueError("Empty or truncated WAV")
        wav.setpos(count - 1)
        if len(wav.readframes(1)) != 2:
            raise ValueError("Missing final sample")
        rms = statistics.pstdev(samples)
        print(
            f"WAV {count / 16000:.3f}s, AC RMS {rms:.1f}, peak {max(map(abs, samples))}",
            flush=True,
        )
        if rms < 1:
            raise ValueError("No varying audio detected")


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--set-clock", action="store_true", help="Set the connected clock once and exit"
    )
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--release", action="store_true")
    args = parser.parse_args()
    if args.set_clock:
        if args.watch or args.release:
            parser.error("--set-clock must be run separately")
        (root,) = devices()
        set_clock(root)
        return 0
    previous = None
    if args.watch:
        print("M5Daylog 接続待ち。取り込み中はUSBを抜かないでください。", flush=True)
    while True:
        roots = list(devices())
        if len(roots) > 1:
            raise RuntimeError("Multiple devices detected")
        if not roots:
            previous = None
            if not args.watch:
                print("No M5Daylog drive")
                return 1
        elif roots[0] != previous:
            root = roots[0]
            time.sleep(2)
            previous = root
            if args.release:
                code = release(root)
                if code:
                    print(
                        "停止を確認できません。USBを抜かずにエラーを確認してください。"
                    )
                    return code
                print(
                    "取り込み・安全停止完了。USBを抜けます。次の録音はWAKEを押してください。",
                    flush=True,
                )
            else:
                if copy_recordings(root).conflicts:
                    return 2
                print("Copied. Device still connected. Release separately.", flush=True)
            if generate(LIB):
                print(
                    "原音は保存済みです。補正版の再作成には enhance.py を実行してください。"
                )
        if not args.watch:
            return 0
        time.sleep(2)


if __name__ == "__main__":
    try:
        sys.exit(run())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        print("処理を中断しました。USBを抜かないでください。", type(error).__name__)
        sys.exit(1)
