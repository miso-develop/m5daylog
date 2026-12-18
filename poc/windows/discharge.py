"""Local voltage history for one Capsule. No device IDs, wall times or audio."""

import csv
from datetime import datetime
from itertools import pairwise


def valid_curve(points):
    return (
        len(points) >= 4
        and points[0][0] == 0
        and 3600 < points[0][1] <= 4300
        and 2500 <= points[-1][1] <= 3600
        and all(3600 < mv <= 4300 for _, mv in points[1:-1])
        and all(0 < t2 - t1 <= 1830 for (t1, _), (t2, _) in pairwise(points))
    )


def measured_curve(start, stop, samples):
    """Only fit a continuous, timestamped run that actually reached cutoff."""
    if stop.get("to") != "LOW_BATTERY_STOP" or len(samples) < 2:
        return []
    try:
        elapsed = datetime.fromisoformat(stop["timestamp"]) - datetime.fromisoformat(
            start["timestamp"]
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return []
    # Each full segment contains 57,606,144 bytes of PCM at 32,000 B/s.
    points = [(0, start.get("batteryMv"))]
    points.extend((round(n * 1800.192), mv) for n, mv in sorted(samples.items()))
    points.append((round(elapsed.total_seconds()), stop.get("batteryMv")))
    if not all(type(mv) is int for _, mv in points):
        return []
    return points if valid_curve(points) else []


def remaining(points, mv):
    """Interpolate seconds to the recorder's stop, without extrapolating."""
    if not points or type(mv) is not int or not 2500 <= mv <= points[0][1]:
        return None
    if mv <= 3600:
        return 0
    # Preserve raw samples for plotting. Merge small rebounds into the
    # preceding plateau and use its later time for a conservative estimate.
    levels = {}
    level = points[0][1]
    for t, value in points:
        level = min(level, max(3600, value))
        levels[level] = t
    for (hi, a), (lo, b) in pairwise(levels.items()):
        if hi >= mv >= lo:
            return round(points[-1][0] - a - (hi - mv) * (b - a) / (hi - lo))
    return None


def time_hint(points, mv):
    seconds = remaining(points, mv)
    if seconds is None:
        return ""
    if seconds == 0:
        return "・残り0分"
    if seconds < 300:
        return "・残り5分未満"
    return f"・残り約{round(seconds / 300) * 5}分"


def plot(points):
    duration = points[-1][0]
    bottom = min(3500, points[-1][1] // 100 * 100)
    top = max(4200, (max(v for _, v in points) + 99) // 100 * 100)
    xy = [(85 + 700 * t / duration, 315 - 235 * (v - bottom) / (top - bottom))
          for t, v in points]
    coords = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 860 403" '
        'font-family="sans-serif" font-size="14" fill="#15334b">',
        '<rect width="860" height="403" fill="#fafcfe"/>',
        '<text x="38" y="35" font-size="22" font-weight="bold">M5Daylog　内蔵電池の放電曲線</text>',
        f'<text x="38" y="60">録音開始から低電圧停止まで　{duration//3600}時間{duration//60%60}分{duration%60}秒</text>',
    ]
    for v in range(bottom, top + 1, 100):
        y = 315 - 235 * (v - bottom) / (top - bottom)
        color = "#cc643a" if v == 3600 else "#d5dfe7"
        lines.append(f'<path d="M85 {y}h700" stroke="{color}"/>')
        lines.append(f'<text x="74" y="{y+5}" text-anchor="end">{v/1000:.1f} V</text>')
    for i in range(6):
        minutes = round(duration * i / 300)
        lines.append(f'<text x="{85+i*140}" y="340" text-anchor="middle">{minutes//60}:{minutes%60:02d}</text>')
    lines.append(f'<polyline points="{coords}" fill="none" stroke="#00796b" stroke-width="3"/>')
    for (x, y), (t, mv) in zip(xy, points):
        lines.append(f'<circle cx="{x}" cy="{y}" r="4" fill="#00796b">'
                     f'<title>{t//60}分 {mv} mV　実残り{(duration-t)//60}分</title></circle>')
    lines.append('<text x="435" y="380" text-anchor="middle">経過時間（時:分）　● 測定値　橙線は停止基準 3.60 V</text></svg>')
    return "\n".join(lines)


def update_curve(folder, points):
    """Keep the last usable run when a subsequent intake is incomplete."""
    table = folder / "discharge.csv"
    chart = folder / "discharge.svg"
    try:
        with table.open(encoding="utf-8") as source:
            old = [(int(r["elapsed_s"]), int(r["battery_mV"])) for r in csv.DictReader(source)]
        if not valid_curve(old):
            old = []
    except (FileNotFoundError, ValueError, KeyError, TypeError, csv.Error):
        old = []
    if not points:
        return old
    if old == points and chart.exists():
        return old
    folder.mkdir(parents=True, exist_ok=True)
    rows = ["elapsed_s,battery_mV,remaining_s"]
    rows.extend(f"{t},{mv},{points[-1][0]-t}" for t, mv in points)
    for dest, content in [(table, "\n".join(rows) + "\n"), (chart, plot(points))]:
        temp = dest.with_suffix(dest.suffix + ".tmp")
        temp.write_text(content, encoding="utf-8")
        temp.replace(dest)
    print("放電曲線と測定値を保存しました（battery/discharge.svg・discharge.csv）")
    return points
