"""test_final_qa_acceptance.py — TO 独立验收用例（DO-905，对照卡面两条验收标准）。

与开发自测 test_final_qa.py 的关系：交叉验证，不复用其用例与素材。差异点：
  1. 走真实 CLI（python3 assets/scripts/final-qa.py ...），覆盖 argparse/打印/退出码，
     而不是只调函数；
  2. 素材不同：硬切接缝视频、暗块闪帧（开发用白块）、掉帧 VFR 时间戳（cadence 正向，
     开发只测了干净 cadence）、削波热音源；
  3. 覆盖开发未测分支：finish 的 audio=None（用 picture 自带音轨）、seam --video 抽帧路径；
  4. handoff 期望值由本文件独立计算，不借实现里的公式。

验收对照：
  标准1「现有成片过一次门，能抓出至少 1 处接缝或闪帧」→ SeamCliTests / InspectCliTests
  标准2「AAC 编码后峰值不再超标（附前后峰值数字）」  → FinishCliTests

零新依赖：python3 + ffmpeg/ffprobe；无 ffmpeg/ffprobe 时媒体用例自动跳过。

用法（仓库根）：
    python3 -m unittest discover -s assets/scripts -p 'test_final_qa_acceptance.py' -v
"""

import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("final-qa.py")
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
W, H = 96, 54
FPS = 30


def run_cli(*args, check=True):
    """以 CLI 方式调 final-qa.py，返回 CompletedProcess（stdout 为文本）。"""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=check,
    )


def ffprobe_json(*args):
    out = subprocess.run(
        ["ffprobe", "-v", "error", *map(str, args), "-of", "json"],
        stdout=subprocess.PIPE, check=True,
    ).stdout
    return json.loads(out)


@unittest.skipUnless(FFMPEG and FFPROBE, "requires ffmpeg/ffprobe")
class AcceptanceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _ffmpeg(self, *args):
        subprocess.run(["ffmpeg", "-v", "error", *map(str, args)], check=True)

    def _hard_cut_video(self, name="cut.mp4"):
        """前 1s 纯黑、后 1s 纯白，t=1.0 处硬切（帧 29 黑 / 帧 30 白）。"""
        out = self.dir / name
        self._ffmpeg(
            "-f", "lavfi", "-i", f"color=c=black:size={W}x{H}:rate={FPS}:duration=1",
            "-f", "lavfi", "-i", f"color=c=white:size={W}x{H}:rate={FPS}:duration=1",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1[v]", "-map", "[v]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", out,
        )
        return out

    def _flat_video(self, name, color="0x808080", frames=45):
        out = self.dir / name
        self._ffmpeg(
            "-f", "lavfi", "-i", f"color=c={color}:size={W}x{H}:rate={FPS}:duration={frames / FPS}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", out,
        )
        return out

    def _hot_tone(self, name="hot.wav"):
        """+18dB 提升的正弦，写 s16 必然削波（采样峰值顶格 0 dBFS）。"""
        out = self.dir / name
        self._ffmpeg(
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-af", "volume=18dB", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", out,
        )
        return out

    def _black_picture(self, name="pic.mp4", duration=1.5):
        return self._flat_video(name, color="black", frames=int(duration * FPS))


class SeamCliTests(AcceptanceBase):
    """验收标准 1a：接缝门（seam --video 路径，开发只测了原始字节/函数级）。"""

    def test_hard_cut_detected_with_full_frame_bounds(self):
        cut = self._hard_cut_video()
        # ffmpeg 精确 seek 交付 pts >= 目标的首帧：0.950 → 帧 29（黑），1.000 → 帧 30（白）
        r = run_cli("seam", "--video", cut, "--before-at", "0.950", "--after-at", "1.000")
        report = json.loads(r.stdout)
        self.assertGreater(report["fraction"], 0.9, f"硬切整帧应变：{report}")
        self.assertEqual(report["bounds"], [0, 0, W, H])
        self.assertGreater(report["max"], 100)

    def test_same_scene_instant_is_quiet(self):
        """负面对照：同场景两个瞬间比对应基本无变化（防误报）。"""
        flat = self._flat_video("flat.mp4", frames=60)
        r = run_cli("seam", "--video", flat, "--before-at", "0.500", "--after-at", "0.533")
        report = json.loads(r.stdout)
        self.assertLess(report["fraction"], 0.05, f"同场景不应报大面积变化：{report}")

    def test_region_crop_on_cut(self):
        """region 裁剪走 CLI：在硬切帧上裁中央 32x32，changed 应≈区域面积。"""
        cut = self._hard_cut_video()
        r = run_cli(
            "seam", "--video", cut, "--before-at", "0.950", "--after-at", "1.000",
            "--region", "32,11,64,43", "--tolerance", "10",
        )
        report = json.loads(r.stdout)
        self.assertEqual(report["changed"], 32 * 32)
        self.assertEqual(report["bounds"], [32, 11, 64, 43])


class HandoffTests(unittest.TestCase):
    """验收标准 1b：几何接缝门（期望值由本测试独立计算）。"""

    def test_rms_and_max_recomputed_independently(self):
        # 均匀 1px 漂移 + 一个 (6,8)=10px 离群点
        outgoing = [(0, 0), (10, 10), (20, 20), (30, 30)]
        incoming = [(1, 0), (11, 10), (21, 20), (36, 38)]
        expected_drifts = [1.0, 1.0, 1.0, 10.0]
        expected_rms = math.sqrt(sum(d * d for d in expected_drifts) / len(expected_drifts))

        import importlib.util
        spec = importlib.util.spec_from_file_location("final_qa", SCRIPT)
        qa = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(qa)
        r = qa.handoff(outgoing, incoming)

        self.assertAlmostEqual(r["rms_px"], round(expected_rms, 4), places=4)
        self.assertEqual(r["max_px"], 10.0)
        self.assertEqual(r["point"], 3)


class InspectCliTests(AcceptanceBase):
    """验收标准 1c：解码帧体检（闪帧 + cadence 正向 + 退出码契约）。"""

    def test_dark_flash_on_light_background_detected(self):
        """与开发相反方向：亮底暗块，闪帧打在帧 30（开发用帧 15 白块）。"""
        base = self._flat_video("light.mp4", color="white", frames=45)
        flash = self.dir / "flash.mp4"
        self._ffmpeg(
            "-i", base,
            "-vf", "drawbox=x=40:y=30:w=8:h=8:color=black:t=fill:enable='eq(n,30)'",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", flash,
        )
        r = run_cli("inspect", flash, "--fps", FPS, check=False)
        self.assertEqual(r.returncode, 1, "命中闪帧必须退出码 1")
        report = json.loads(r.stdout)
        flashes = {int(k): v for k, v in report["local_flashes_xy"].items()}  # JSON 键是字符串
        self.assertIn(30, flashes)
        self.assertEqual(report["irregular_timestamps"], [])

    def test_clean_video_exit_zero(self):
        clean = self._flat_video("clean.mp4", frames=45)
        r = run_cli("inspect", clean, "--fps", FPS, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        report = json.loads(r.stdout)
        self.assertEqual(report["local_flashes_xy"], {})
        self.assertEqual(report["irregular_timestamps"], [])
        self.assertEqual(report["frames"], 45)

    def test_dropped_frame_flags_cadence(self):
        """cadence 正向用例（开发只测了干净流）：抽掉帧 10 保留原始 pts → 间隔翻倍被抓。"""
        base = self._flat_video("base.mp4", frames=45)
        gapped = self.dir / "gap.mp4"
        self._ffmpeg(
            "-i", base, "-vf", "select='not(eq(n,10))'", "-fps_mode", "vfr",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", gapped,
        )
        r = run_cli("inspect", gapped, "--fps", FPS, check=False)
        self.assertEqual(r.returncode, 1, "不规则时间戳必须退出码 1")
        report = json.loads(r.stdout)
        self.assertTrue(report["irregular_timestamps"], "掉帧应被抓")
        self.assertTrue(any(abs(i - 10) <= 1 for i in report["irregular_timestamps"]),
                        f"命中位置应在帧 10 附近：{report['irregular_timestamps']}")

    def test_reading_cli_flags_fast_segment(self):
        clean = self._flat_video("reading.mp4", frames=90)
        segs = self.dir / "segs.json"
        segs.write_text(json.dumps([
            {"start_frame": 0, "end_frame": 30, "text": "one two three four five six"},  # 6 词/1s，需 1.33s
            {"start_frame": 30, "end_frame": 90, "text": "short ok"},                      # 2 词/2s
        ]), encoding="utf-8")
        r = run_cli("inspect", clean, "--fps", FPS, "--reading", segs, check=False)
        self.assertEqual(r.returncode, 0)  # 读词超速只报告，不抬退出码
        report = json.loads(r.stdout)
        flagged = report["reading_flagged"]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["words"], 6)
        self.assertEqual(flagged[0]["start_frame"], 0)


class FinishCliTests(AcceptanceBase):
    """验收标准 2：AAC 真峰重试（前后峰值数字 + 视频轨复制完整性 + audio=None 分支）。"""

    def _decoded_peak(self, path):
        """独立复测解码真峰（不借实现里的 decoded_peak，直接跑 ebur128 解析）。"""
        run = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
             "-map", "0:a:0", "-af", "ebur128=peak=true", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )
        import re
        summary = run.stderr.decode("utf8", "replace").rsplit("Summary:", 1)[-1]
        m = re.search(r"Peak:\s*(-?\d+\.?\d*)\s+dBFS", summary)
        self.assertIsNotNone(m, "ebur128 摘要缺 Peak")
        return float(m.group(1))

    def test_peak_retry_loop_before_and_after_numbers(self):
        """削波热音源：先按旧行为（loudnorm→AAC，无回测）取「前」峰值；
        finish --max-peak -6 重压取「后」峰值，必须 ≤ -6 且 attempts ≥ 2。"""
        pic = self._black_picture()
        hot = self._hot_tone()

        naive = self.dir / "naive.mp4"
        self._ffmpeg(
            "-i", pic, "-i", hot, "-map", "0:v:0", "-map", "1:a:0",
            "-af", "loudnorm=I=-14.5:TP=-1.8:LRA=10",
            "-c:v", "copy", "-ar", "48000", "-c:a", "aac", "-b:a", "320k", naive,
        )
        before_peak = self._decoded_peak(naive)

        # 该音源经两遍 loudnorm 后首编实测真峰约 -13.8 dBTP；上限取 -18 必然逼出重试
        out = self.dir / "mastered.mp4"
        r = run_cli("finish", "--picture", pic, "--audio", hot,
                    "--out", out, "--max-peak", "-18")
        result = json.loads(r.stdout)

        self.assertGreaterEqual(result["attempts"], 2, f"首编 -13.8 压 -18 应重试：{result}")
        self.assertLess(result["trim_db"], 0)
        self.assertLessEqual(result["true_peak_dbtp"], -18.0)
        after_peak = self._decoded_peak(out)  # 独立复测，不采信自报值
        self.assertLessEqual(after_peak, -18.0)
        self.assertGreater(before_peak, after_peak,
                           f"前 {before_peak} dBTP 应高于后 {after_peak} dBTP")
        print(f"\n[验收2] 前(旧行为) {before_peak} dBTP → 后(finish) {after_peak} dBTP, "
              f"attempts={result['attempts']}, trim={result['trim_db']} dB")

    def test_audio_none_uses_picture_track_and_copies_video(self):
        """开发未测分支：audio=None（picture 自带音轨）+ 视频轨必须流复制不损帧。"""
        pic = self.dir / "withaudio.mp4"
        self._ffmpeg(
            "-f", "lavfi", "-i", f"color=c=black:size={W}x{H}:rate={FPS}:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-af", "volume=6dB", "-ar", "48000", "-ac", "2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", pic,
        )
        src_probe = ffprobe_json("-select_streams", "v:0", "-show_entries",
                                 "stream=codec_name,nb_frames", pic)

        out = self.dir / "out.mp4"
        r = run_cli("finish", "--picture", pic, "--out", out, "--max-peak", "-1.0")
        result = json.loads(r.stdout)
        self.assertLessEqual(result["true_peak_dbtp"], -1.0)

        out_v = ffprobe_json("-select_streams", "v:0", "-show_entries",
                             "stream=codec_name,nb_frames", out)["streams"][0]
        self.assertEqual(out_v["codec_name"], src_probe["streams"][0]["codec_name"])
        self.assertEqual(out_v["nb_frames"], src_probe["streams"][0]["nb_frames"],
                         "视频轨应流复制、帧数不变")
        out_a = ffprobe_json("-select_streams", "a:0", "-show_entries",
                             "stream=codec_name,sample_rate", out)["streams"][0]
        self.assertEqual(out_a["codec_name"], "aac")
        self.assertEqual(out_a["sample_rate"], "48000")

    def test_default_max_peak_one_pass_on_quiet_source(self):
        """温和音源默认参数一次过：对照组，证明重试只在需要时发生。"""
        pic = self._black_picture()
        tone = self.dir / "tone.wav"
        self._ffmpeg(
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-af", "volume=-6dB", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", tone,
        )
        out = self.dir / "quiet.mp4"
        r = run_cli("finish", "--picture", pic, "--audio", tone, "--out", out)
        result = json.loads(r.stdout)
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(result["trim_db"], 0.0)
        self.assertLessEqual(result["true_peak_dbtp"], -1.0)


if __name__ == "__main__":
    unittest.main()
