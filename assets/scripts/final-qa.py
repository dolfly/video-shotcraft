#!/usr/bin/env python3
"""final-qa.py — 成片出片 QC 三件（接缝门 + 解码帧体检 + AAC 真峰重试）。

改编自 Leonxlnx/cinetic（MIT）stage.py / graphic.py / review.py 的三处量化门，
整包不装、落到 video-shotcraft 内部。Python 标准库 + ffmpeg/ffprobe，零新依赖。

三件（子命令）：
  seam     两级接缝门：handoff()（几何 rms/max px 判定）+ seam()（编码前像素比对）
  inspect  解码帧体检：cadence()（时间戳节律）+ local_flash()（单元闪帧）+ reading()（读词时长）
  finish   AAC 真峰重试：两遍 loudnorm → AAC 编码 → 解码回测 dBTP → 超标降增益重压

用法（仓库根）：
  python3 assets/scripts/final-qa.py seam --video out.mp4 --before-at 1.000 --after-at 1.033
  python3 assets/scripts/final-qa.py seam --before a.gray --after b.gray --width 96 --height 54
  python3 assets/scripts/final-qa.py inspect out.mp4 --fps 30
  python3 assets/scripts/final-qa.py finish --picture video.mp4 --audio mix.wav --out out.mp4
"""

import argparse
import json
import math
import re
import subprocess
import tempfile
from pathlib import Path

# 单元闪帧检测使用的小尺寸灰阶网格（与源一致：96x54 分块）。
GRID_W = 96
GRID_H = 54


def _run(cmd, *, input=None, check=True):
    return subprocess.run(
        cmd, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check
    )


# ---------------------------------------------------------------------------
# 1) 两级接缝门
# ---------------------------------------------------------------------------

def handoff(outgoing, incoming):
    """几何接缝门：切点两侧同一批 landmark 的落点漂移（rms / max px）。

    outgoing / incoming 是等长的 (x, y) 点序列，代表同一组屏幕要素在切点
    两侧的投影位置。返回 rms_px、max_px 与最大漂移点的下标，单位都是像素。
    这一级在编码前就能判定：切点处要素有没有「跳一下」。
    """
    a = [tuple(map(float, p)) for p in outgoing]
    b = [tuple(map(float, p)) for p in incoming]
    if not a or len(a) != len(b):
        raise ValueError("The two sides need the same nonempty points.")
    if any(len(p) != 2 or not all(math.isfinite(v) for v in p) for p in a + b):
        raise ValueError("Each point must be a finite (x, y) pair.")
    drift = [math.hypot(ax - bx, ay - by) for (ax, ay), (bx, by) in zip(a, b)]
    rms = math.sqrt(sum(d * d for d in drift) / len(drift))
    idx = max(range(len(drift)), key=drift.__getitem__)
    return {"rms_px": round(rms, 4), "max_px": round(drift[idx], 4), "point": idx}


def seam(before, after, *, width, height, channels=1, region=None, tolerance=0):
    """像素接缝门：编码前比对两帧同一瞬间的渲染态。

    before / after 是等长的原始帧字节（每像素 channels 个通道，灰阶 channels=1）。
    可选 region=(left, top, right, bottom) 整数裁剪（绝对、半开区间）。
    每像素取最大通道差，统计 changed（超 tolerance 的像素数）、fraction、max、
    mean 与异常像素的包围盒 bounds=[left, top, right, bottom]（无异常为 None）。
    """
    a, b = bytes(before), bytes(after)
    if channels not in (1, 3, 4):
        raise ValueError("channels must be 1, 3 or 4.")
    expected = width * height * channels
    if len(a) != expected or len(b) != expected:
        raise ValueError(f"Expected {expected} bytes per frame, got {len(a)} and {len(b)}.")
    if not 0 <= tolerance <= 255:
        raise ValueError("tolerance must be in [0, 255].")
    if region is None:
        left, top, right, bottom = 0, 0, width, height
    else:
        if len(region) != 4:
            raise ValueError("Supply four integer crop edges.")
        left, top, right, bottom = map(int, region)
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        raise ValueError("Use a nonempty crop inside the frame.")

    row_bytes = width * channels
    max_diff = 0
    total = 0
    changed = 0
    count = 0
    min_x, min_y, max_x, max_y = right, bottom, left, top
    for y in range(top, bottom):
        a_row = a[y * row_bytes:(y + 1) * row_bytes]
        b_row = b[y * row_bytes:(y + 1) * row_bytes]
        for x in range(left, right):
            o = x * channels
            d = max(abs(a_row[o + i] - b_row[o + i]) for i in range(channels))
            max_diff = d if d > max_diff else max_diff
            total += d
            count += 1
            if d > tolerance:
                changed += 1
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    bounds = [min_x, min_y, max_x + 1, max_y + 1] if changed else None
    return {
        "max": max_diff,
        "mean": round(total / count, 4),
        "changed": changed,
        "fraction": round(changed / count, 6),
        "bounds": bounds,
    }


def _probe_fps(src):
    raw = _run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=avg_frame_rate", "-of", "json", str(src)]
    ).stdout
    streams = json.loads(raw)["streams"]
    if not streams:
        raise ValueError("No video stream.")
    from fractions import Fraction
    fps = float(Fraction(streams[0]["avg_frame_rate"]))
    if fps <= 0:
        raise ValueError("Invalid playback rate.")
    return fps


def extract_frame(video, at, *, width=GRID_W, height=GRID_H, gray=True):
    """抽出一帧解码后的原始像素（灰阶 gray 或 rgb24），返回 bytes。

    -ss 放在 -i 之后做精确 seek（单帧，速度无碍），确保切点两侧取到正确帧。
    """
    vf = f"scale={width}:{height}:flags=area,format={'gray' if gray else 'rgb24'}"
    data = _run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", str(at), "-i", str(video),
         "-frames:v", "1", "-vf", vf, "-pix_fmt", "gray" if gray else "rgb24",
         "-f", "rawvideo", "-"]
    ).stdout
    return data


# ---------------------------------------------------------------------------
# 2) 解码帧体检
# ---------------------------------------------------------------------------

def cadence(src, fps):
    """时间戳节律：列出 packet pts 间隔偏离 1/fps 超过 0.15 的帧下标。

    封装顺序可能与呈现顺序不同（尤其 B 帧），所以按 pts_time 排序后再算间隔。
    """
    raw = _run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "packet=pts_time", "-of", "json", str(src)]
    ).stdout
    pts = sorted(float(p["pts_time"]) for p in json.loads(raw)["packets"] if "pts_time" in p)
    return [i for i in range(1, len(pts)) if abs((pts[i] - pts[i - 1]) * fps - 1) > 0.15]


def local_flash(prior, prev, cur, grid_w=GRID_W, grid_h=GRID_H):
    """单元闪帧：检测「前后两帧一致、中间一帧突兀」的小面积一闪帧。

    prior / prev / cur 是连续三帧灰阶字节（每像素一字节）。要求一个 4x4 小块里
    两侧帧一致、中间帧突出（>15 且 > 前后各 15）。命中返回归一化 [x_frac, y_frac]，
    否则 None。小矩形闪帧在整帧均值里可能看不见，所以按列统计连续异常行。
    """
    if not (len(prior) == len(prev) == len(cur) == grid_w * grid_h):
        raise ValueError(f"Expected {grid_w * grid_h}-byte gray frames.")
    vertical = [0] * grid_w
    length = 0
    for i in range(grid_w * grid_h):
        before, mid, after = prior[i], prev[i], cur[i]
        if abs(before - mid) > 15 and abs(before - after) < 9 and abs(mid - after) > 15:
            x = i % grid_w
            length = length + 1 if x else 1
            if length >= 4:
                vertical[x] += 1
                if vertical[x] >= 4:
                    return [round((x - 1) / grid_w, 3), round((i // grid_w - 1) / grid_h, 3)]
                continue
        else:
            length = 0
        vertical[i % grid_w] = 0
    return None


def reading(segments, fps, words_per_second=4.5):
    """读词时长：标出「字词停留时间短到读不完」的文本段。

    segments 是可迭代的 (start_frame, end_frame, text)，帧号零基、半开。
    词数 > 1 且可见秒数 < 词数 / words_per_second 时判超速（默认按每秒 4.5 词）。
    返回 flagged 列表，每项含帧区间、秒数、词数与缺额。
    """
    if fps <= 0 or words_per_second <= 0:
        raise ValueError("Positive frame rate and reading speed required.")
    flagged = []
    for start, end, text in segments:
        words = len(text.split())
        if words <= 1:
            continue
        visible = (end - start) / fps
        if visible * words_per_second < words:
            flagged.append({
                "start_frame": int(start),
                "end_frame": int(end),
                "words": words,
                "visible_seconds": round(visible, 4),
                "needed_seconds": round(words / words_per_second, 4),
            })
    return flagged


def inspect_video(src, *, fps=None, grid=(GRID_W, GRID_H)):
    """解码帧体检主入口：cadence + 单元闪帧，返回报告 dict。

    把整条视频解码成 96x54 灰阶流，逐三帧跑 local_flash；cadence 走 ffprobe。
    不落中间文件，逐帧流式读取。
    """
    gw, gh = grid
    size = gw * gh
    if fps is None:
        fps = _probe_fps(src)
    proc = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(src),
         "-map", "0:v:0", "-vf", f"scale={gw}:{gh}:flags=area,format=gray",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        stdout=subprocess.PIPE,
    )
    flashes = {}
    prior = prev = None
    index = 0
    try:
        while True:
            frame = proc.stdout.read(size)
            if not frame:
                break
            if len(frame) != size:
                raise ValueError("Incomplete frame in decoder.")
            if prior is not None:
                hit = local_flash(prior, prev, frame, grid_w=gw, grid_h=gh)
                if hit is not None:
                    flashes[index - 1] = hit
            prior, prev = prev, frame
            index += 1
    finally:
        proc.stdout.close()
    if proc.wait() != 0 or index == 0:
        raise ValueError("Frame decode failed.")
    irregular = cadence(src, fps)
    return {
        "fps": fps,
        "frames": index,
        "local_flashes_xy": flashes,
        "irregular_timestamps": irregular,
    }


# ---------------------------------------------------------------------------
# 3) finish 的 AAC 真峰重试循环
# ---------------------------------------------------------------------------

def _loudnorm_filter(audio, lufs, tp, lra):
    """两遍 loudnorm 的测量遍：返回 (apply_filter, measured)。"""
    scan = _run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio), "-map", "0:a:0",
         "-af", f"loudnorm=I={lufs}:TP={tp}:LRA={lra}:print_format=json",
         "-f", "null", "-"]
    )
    stats = scan.stderr.decode(errors="replace")
    v = json.loads(stats[stats.rindex("{"):stats.rindex("}") + 1])
    for key in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset"):
        if key not in v or not math.isfinite(float(v[key])):
            raise ValueError("Premix cannot be measured.")
    loud = f"loudnorm=I={lufs}:TP={tp}:LRA={lra}"
    filt = loud + ":linear=true" + "".join(
        ":" + a + "=" + v[b]
        for a, b in (
            ("measured_I", "input_i"),
            ("measured_TP", "input_tp"),
            ("measured_LRA", "input_lra"),
            ("measured_thresh", "input_thresh"),
            ("offset", "target_offset"),
        )
    )
    return filt


def decoded_peak(path):
    """解码第一条 AAC 流，用 ebur128 测真峰，返回 dBTP。"""
    run = _run(
        ["ffmpeg", "-hide_banner", "-nostats", "-xerror", "-filter_threads", "1",
         "-i", str(path), "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=verbose",
         "-f", "null", "-"]
    )
    summary = run.stderr.decode("utf8", "replace").rsplit("Summary:", 1)[-1]
    m = re.search(r"Peak:\s*(-?\d+\.?\d*)\s+dBFS", summary)
    if not m:
        raise ValueError("No measurable true peak in the delivered audio.")
    return float(m[1])


def finish(picture, audio, output, *, lufs=-14.5, max_peak=-1.0, tp=-1.8, lra=10,
           bitrate="320k", rate=48000, attempts=4):
    """AAC 真峰重试循环：两遍 loudnorm 归一 → AAC 编码（复制视频）→ 解码回测 dBTP。

    picture 提供视频轨（原样复制），audio 提供待母带的音轨（可省略，用 picture 自带音轨）。
    编码后立即解码测真峰；超过 max_peak 就整体降增益、从源音频重新编码（绝不转码上一次
    的 AAC），最多 attempts 次。返回 {"true_peak_dbtp", "trim_db", "attempts"}。
    """
    if Path(picture).resolve() == Path(output).resolve():
        raise ValueError("Use a new delivery path.")
    if Path(output).exists():
        raise FileExistsError(output)
    if not math.isfinite(max_peak) or not -20 <= max_peak <= 0:
        raise ValueError("Choose a decoded true peak ceiling from -20 to 0 dBTP.")
    if audio is not None and Path(audio).resolve() == Path(output).resolve():
        raise ValueError("Keep audio and delivery separate.")
    if not 1 <= attempts <= 10:
        raise ValueError("Use 1..10 attempts.")
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    source_audio = str(Path(audio).resolve()) if audio is not None else str(Path(picture).resolve())
    filt = _loudnorm_filter(source_audio, lufs, tp, lra)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        pending = Path(tmp) / output.name
        trim = 0.0
        peak = None
        for attempt in range(1, attempts + 1):
            chain = filt
            if trim:
                chain += f",volume={trim:.3f}dB"
            cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-n",
                   "-i", str(Path(picture).resolve())]
            maps = ["-map", "0:v:0"]
            if audio is not None:
                cmd += ["-i", str(Path(audio).resolve())]
                maps += ["-map", "1:a:0"]
            else:
                maps += ["-map", "0:a:0"]
            _run(cmd + maps + [
                "-af", chain, "-c:v", "copy", "-ar", str(rate),
                "-c:a", "aac", "-b:a", bitrate, "-movflags", "+faststart",
                str(pending),
            ])
            peak = decoded_peak(pending)
            if peak <= max_peak:
                break
            pending.unlink()
            trim -= peak - max_peak + 0.25 * attempt
        else:
            raise ValueError("AAC exceeds the peak ceiling. Lower the premix or tame its transients.")
        if output.exists():
            raise FileExistsError(output)
        pending.rename(output)
    return {"true_peak_dbtp": peak, "trim_db": round(trim, 3), "attempts": attempt}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_region(text):
    return [int(v) for v in text.split(",")]


def _cmd_seam(args):
    if args.video:
        if args.before_at is None or args.after_at is None:
            raise ValueError("Use --before-at and --after-at with --video.")
        before = extract_frame(args.video, args.before_at, width=args.width, height=args.height, gray=args.gray)
        after = extract_frame(args.video, args.after_at, width=args.width, height=args.height, gray=args.gray)
    else:
        if args.before is None or args.after is None:
            raise ValueError("Supply --video with two instants, or --before/--after raw frames.")
        before = Path(args.before).read_bytes()
        after = Path(args.after).read_bytes()
    print(json.dumps(
        seam(before, after, width=args.width, height=args.height,
             channels=1 if args.gray else 3, region=args.region, tolerance=args.tolerance),
        indent=2,
    ))


def _cmd_inspect(args):
    report = inspect_video(args.movie, fps=args.fps)
    if args.reading is not None:
        segs = json.loads(Path(args.reading).read_text(encoding="utf-8"))
        fps = args.fps or report["fps"]
        report["reading_flagged"] = reading(
            [(s["start_frame"], s["end_frame"], s["text"]) for s in segs], fps
        )
    print(json.dumps(report, indent=2))
    if report["irregular_timestamps"] or report["local_flashes_xy"]:
        raise SystemExit(1)


def _cmd_finish(args):
    result = finish(args.picture, args.audio, args.out, lufs=args.lufs,
                    max_peak=args.max_peak, bitrate=args.bitrate)
    print(json.dumps(result, indent=2))


def main(argv=None):
    p = argparse.ArgumentParser(description="成片出片 QC 三件：接缝门 / 解码帧体检 / AAC 真峰重试")
    sub = p.add_subparsers(dest="command", required=True)

    ps = sub.add_parser("seam", help="两级接缝门（几何 rms/max px + 编码前像素比对）")
    ps.add_argument("--video", type=Path, help="从视频抽帧比对")
    ps.add_argument("--before-at", type=float, help="切点前瞬间（秒）")
    ps.add_argument("--after-at", type=float, help="切点后瞬间（秒）")
    ps.add_argument("--before", type=Path, help="原始帧文件 A")
    ps.add_argument("--after", type=Path, help="原始帧文件 B")
    ps.add_argument("--width", type=int, default=GRID_W)
    ps.add_argument("--height", type=int, default=GRID_H)
    ps.add_argument("--gray", action="store_true", default=True, help="灰阶单通道（默认）")
    ps.add_argument("--rgb", action="store_true", help="三通道 RGB")
    ps.add_argument("--region", type=_parse_region, help="left,top,right,bottom 裁剪")
    ps.add_argument("--tolerance", type=int, default=0)
    ps.set_defaults(func=_cmd_seam)

    pi = sub.add_parser("inspect", help="解码帧体检（cadence + 单元闪帧 + 读词时长）")
    pi.add_argument("movie", type=Path)
    pi.add_argument("--fps", type=float)
    pi.add_argument("--reading", type=Path, help="JSON 数组 [{start_frame, end_frame, text}]")
    pi.set_defaults(func=_cmd_inspect)

    pf = sub.add_parser("finish", help="AAC 真峰重试循环（两遍 loudnorm + 解码回测）")
    pf.add_argument("--picture", type=Path, required=True, help="带视频轨的文件（视频原样复制）")
    pf.add_argument("--audio", type=Path, help="待母带的音轨文件（缺省用 picture 自带音轨）")
    pf.add_argument("--out", type=Path, required=True)
    pf.add_argument("--lufs", type=float, default=-14.5)
    pf.add_argument("--max-peak", type=float, default=-1.0, help="解码真峰上限 dBTP（默认 -1.0）")
    pf.add_argument("--bitrate", default="320k")
    pf.set_defaults(func=_cmd_finish)

    args = p.parse_args(argv)
    # --rgb 覆盖默认灰阶
    if getattr(args, "command", None) == "seam" and getattr(args, "rgb", False):
        args.gray = False
    args.func(args)


if __name__ == "__main__":
    main()
