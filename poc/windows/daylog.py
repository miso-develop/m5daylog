"""Local Capsule PoC. Keep the original files and verify incremental copies."""

import argparse
import array
import ctypes
import json
import os
import statistics
import sys
import time
import uuid
import wave
import winreg
from datetime import datetime, timezone
from pathlib import Path

from discharge import measured_curve, time_hint, update_curve
from enhance import generate

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "pc/src"))
from m5daylog.capacity import CapacityStatus, VerifiedSession, probe_capacity
from m5daylog.cli import inspect_device
from m5daylog.db import resolve_db_path
from m5daylog.release import SyncReleaseCoordinator, UsbSessionIoGate
from m5daylog.sync import resolve_library_root, sync_device, transient_io_error
from m5daylog.windows_capacity import WindowsCapacityReader
from m5daylog.windows_release import NativeWin32DeviceApi, WindowsHostReleasePort

LIB = resolve_library_root(
    os.getenv("M5DAYLOG_LIBRARY_DIR") or ROOT / ".local/recordings"
)
DB = resolve_db_path(
    explicit_db=os.getenv("M5DAYLOG_DB"),
    data_dir=os.getenv("M5DAYLOG_DATA_DIR") or str(ROOT / ".local"),
)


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


def command(link, name, **args):
    request = {"id": str(uuid.uuid4()), "cmd": name, "args": args}
    link.write((json.dumps(request, separators=(",", ":")) + "\n").encode("ascii"))
    reply = json.loads(link.read_until(b"\n", 1024))
    if reply.get("id") != request["id"] or reply.get("ok") is not True:
        raise RuntimeError(f"{name} not confirmed")
    return reply["result"]


def set_clock(cdc, expected_id):
    import serial

    with serial.Serial(cdc, 115200, timeout=4, write_timeout=2) as link:
        if command(link, "GET_INFO")["deviceId"] != expected_id:
            raise RuntimeError("Device changed")
        status = command(link, "GET_STATUS")
        if status["state"] != "USB_SYNC":
            raise RuntimeError("Device not ready")
        if isinstance(status.get("batteryMv"), int):
            print(f"本体の最終測定値 {status['batteryMv']} mV", flush=True)
        if status["rtcCorrectionPending"]:
            print("前回の時刻補正が記録待ちのため、今回はスキップします。", flush=True)
            return
        now = datetime.now(timezone.utc).replace(microsecond=0)
        result = command(link, "SET_TIME", time=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        if (
            datetime.fromisoformat(result["time"]) != now
            or result["eventPending"] is not True
        ):
            raise RuntimeError("Clock change not confirmed")
        print("本体の時計をPCの時刻に合わせました。", flush=True)


def battery_text(mv):
    if type(mv) is not int or not 2500 <= mv <= 4300:
        return "測定値なし"
    # Voltage margin above the recorder cutoff, not a calibrated fuel gauge.
    percent = min(100, max(0, (mv - 3600 + 15) // 30 * 5))
    near_full = "（満充電に近い可能性）" if mv >= 4150 else ""
    return f"{mv / 1000:.3f} V・約{percent}%{near_full}"


def report_battery(root):
    # A USB-powered restart may add a short session after a battery stop.
    # Never pair an earlier start with a later boot's end.
    stops = {"USB_PREPARE": "USB接続", "LOW_BATTERY_STOP": "低電圧", "ERROR": "エラー"}
    sessions = []
    active = False
    samples = None
    calibration = None
    try:
        with (root / "M5DAYLOG/events.jsonl").open("rb") as log:
            for line in log:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("event") == "rotation_battery" and samples is not None:
                    # The writer may flush a queued sample after the stop event.
                    segment = row.get("segment")
                    if type(segment) is int and 1 <= segment <= 10000:
                        samples[segment] = row.get("batteryMv")
                    continue
                if row.get("event") != "state":
                    continue
                state = row.get("to")
                if state == "RECORDING":
                    start_event = row
                    samples = {}
                    sessions = sessions[-1:] + [[row.get("batteryMv"), samples, None, "終了記録なし"]]
                    active = True
                elif state == "RECOVER":
                    active = False
                    samples = None
                elif (
                    active
                    and row.get("from") == "RECORDING"
                    and isinstance(state, str)
                    and state in stops
                ):
                    sessions[-1][2:] = [row.get("batteryMv"), stops[state]]
                    if state == "LOW_BATTERY_STOP":
                        calibration = (start_event, row, samples)
                    active = False
    except FileNotFoundError:
        return
    except OSError:
        print("電池ログを読み出せませんでした。")
        return
    if not sessions:
        return
    points = measured_curve(*calibration) if calibration else []
    try:
        points = update_curve(LIB / "battery", points)
    except OSError:
        print("放電曲線を読み書きできませんでした。録音の取り込みは続行します。")
    print("推定録音残量（3.60～4.20 Vの電圧目安、USB給電中は高めに出る場合があります）")
    if points:
        print("残り時間は低電圧停止までの実測曲線に基づく目安です（各測定時点）。")
    else:
        print("残り時間は、分割2回以上の低電圧停止記録が揃うと表示します。")
    for label, (start, samples, end, reason) in zip(["前回", "直近"][-len(sessions):], sessions):
        print(f"{label} 開始 {battery_text(start)}{time_hint(points, start)}"
              f" → 終了 {battery_text(end)}{time_hint(points, end)} [{reason}]")
        for segment, mv in sorted(samples.items()):
            hours, minutes = divmod(segment * 30, 60)
            print(f"  約{hours:02d}:{minutes:02d} 経過  {battery_text(mv)}{time_hint(points, mv)}")


def copy_recordings(root):
    number = 0

    def report(done, size, retry):
        nonlocal number
        if not done and not retry:
            number += 1
        action = "再読み込み" if retry else "コピー"
        print(
            f"今回の{number}本目 {action} {done * 100 // max(1, size)}% "
            f"({done / 1048576:.2f}/{size / 1048576:.2f} MiB)",
            flush=True,
        )

    result = sync_device(
        root,
        library_root=LIB,
        db_path=DB,
        contracts_dir=ROOT / "contracts",
        progress=report,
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
    paths = {p.stem: p for p in LIB.glob("*/*/*/raw/*.wav")}
    for row in manifest["recordings"]:
        inspect_audio(paths[row["recordingId"]], row)
    print("WAV検証完了", flush=True)
    report_battery(root)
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


def release(root, *, adjust_clock=True):
    contracts = str(ROOT / "contracts")
    port = WindowsHostReleasePort(NativeWin32DeviceApi(), contracts_dir=contracts)
    gate = UsbSessionIoGate()
    cdc = wait_for_port(root)
    with gate.ordinary("msc"):
        identity = inspect_device(root, contracts_dir=contracts)["deviceId"]
        target = port.resolve_target(str(root), identity)
        port.revalidate_target(target, cdc)
    session = VerifiedSession(target, cdc, uuid.uuid4().hex)

    def sync():
        try:
            result = copy_recordings(root)
        except OSError as exc:
            print(f"コピー失敗 errno={exc.errno} winerror={getattr(exc, 'winerror', None)}")
            if not transient_io_error(exc):
                raise
            print("コピー中に入出力エラーが発生しました。2秒後に接続を再確認します。")
            time.sleep(2)
            if list(devices()) != [root]:
                raise
            port.revalidate_target(target, cdc)
            result = copy_recordings(root)
        if result.conflicts:
            return result
        capacity = probe_capacity(
            session,
            gate=gate,
            validator=port,
            reader=WindowsCapacityReader(),
            durable_sync_complete=lambda: not result.conflicts,
            current_session_epoch=lambda: session.session_epoch,
        )
        if capacity.release_blocked:
            raise RuntimeError("Device changed during capacity check")
        if capacity.estimated_seconds is None:
            print("SDの空き容量を確認できませんでした。")
        else:
            print(f"SDの録音可能時間の目安 {capacity.estimated_seconds // 60} 分")
            if capacity.status == CapacityStatus.ACTION_REQUIRED:
                print("注意　16時間分の空き容量がありません。")
        return result

    outcome = SyncReleaseCoordinator(port).run(
        mount_root=str(root),
        cdc_port=cdc,
        device_id=lambda: identity,
        sync=sync,
        gate=gate,
        cdc_mutations=(lambda: set_clock(cdc, identity)) if adjust_clock else None,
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


def inspect_audio(path, row):
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (
            1,
            2,
            16000,
        ):
            raise ValueError("Unexpected WAV format")
        count = wav.getnframes()
        if count // 16 != row["durationMs"] or 44 + 2 * count != row["sizeBytes"]:
            raise ValueError("WAV duration or size mismatch")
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
    parser.add_argument(
        "--no-clock", action="store_true", help="Skip automatic RTC update"
    )
    args = parser.parse_args()
    if args.set_clock:
        if args.watch or args.release or args.no_clock:
            parser.error("--set-clock must be run separately")
        (root,) = devices()
        identity = inspect_device(root, contracts_dir=str(ROOT / "contracts"))[
            "deviceId"
        ]
        set_clock(wait_for_port(root), identity)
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
                code = release(root, adjust_clock=not args.no_clock)
                if code:
                    print(
                        "停止を確認できません。USBを抜かずにエラーを確認してください。"
                    )
                    return code
                # Release confirmed disappearance. A new arrival can reuse
                # the same drive letter while FFmpeg is still working.
                previous = None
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
