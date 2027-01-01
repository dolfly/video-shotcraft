"""test_final_qa.py — final-qa 三件的单元/集成回归。

覆盖：
  1. 两级接缝门：handoff（几何 rms/max px）+ seam（像素比对/裁剪/容差）
  2. 解码帧体检：local_flash（单元闪帧）+ reading（读词时长）+ cadence/inspect（ffmpeg 集成）
  3. AAC 真峰重试：finish（不超标一次过 + 超标降增益重压 + 落盘护栏）

零新依赖：python3 + ffmpeg/ffprobe（媒体集成用例在无 ffmpeg 时自动跳过）。

用法（仓库根）：
    python3 -m unittest discover -s assets/scripts -p 'test_final_qa.py' -v
"""

import importlib.util
import math
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("final_qa", Path(__file__).with_name("final-qa.py"))
qa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qa)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
W, H = 96, 54


def gray_frame(value=0, w=W, h=H):
    return bytes([value]) * (w * h)


class HandoffTests(unittest.TestCase):
    def test_identical_points_drift_zero(self):
        pts = [(0, 0), (10, 0), (0, 10)]
        self.assertEqual(qa.handoff(pts, pts), {"rms_px": 0.0, "max_px": 0.0, "point": 0})

    def test_known_offset(self):
        # 一个点位移 (3,4) → 5 px，另一个点不动
        r = qa.handoff([(0, 0), (10, 0)], [(3, 4), (10, 0)])
        self.assertEqual(r["max_px"], 5.0)
        self.assertEqual(r["point"], 0)
        self.assertAlmostEqual(r["rms_px"], math.sqrt(25 / 2), places=4)

    def test_mismatched_sides_rejected(self):
        with self.assertRaises(ValueError):
            qa.handoff([(0, 0)], [])
        with self.assertRaises(ValueError):
            qa.handoff([(0, 0)], [(1, 2, 3)])
        with self.assertRaises(ValueError):
            qa.handoff([(float("nan"), 0)], [(0, 0)])


class SeamTests(unittest.TestCase):
    def test_identical_frames(self):
        frame = gray_frame(10)
        r = qa.seam(frame, frame, width=W, height=H, channels=1)
        self.assertEqual(r["changed"], 0)
        self.assertEqual(r["max"], 0)
        self.assertEqual(r["mean"], 0.0)
        self.assertIsNone(r["bounds"])

    def test_known_patch(self):
        a = gray_frame(0)
        b = bytearray(a)
        for y in range(10, 16):
            for x in range(10, 16):
                b[y * W + x] = 255
        r = qa.seam(a, bytes(b), width=W, height=H, channels=1)
        self.assertEqual(r["changed"], 36)
        self.assertEqual(r["max"], 255)
        self.assertEqual(r["bounds"], [10, 10, 16, 16])
        self.assertAlmostEqual(r["fraction"], 36 / (W * H), places=6)

    def test_tolerance_threshold(self):
        a = bytes([100]) * 10
        b = bytes([100]) * 9 + bytes([103])
        self.assertEqual(qa.seam(a, b, width=10, height=1, channels=1, tolerance=3)["changed"], 0)
        self.assertEqual(qa.seam(a, b, width=10, height=1, channels=1, tolerance=2)["changed"], 1)

    def test_region_crop(self):
        a = gray_frame(0)
        b = bytearray(a)
        b[5 * W + 5] = 200  # 只在 (5,5) 一个点
        full = qa.seam(a, bytes(b), width=W, height=H)
        self.assertEqual(full["changed"], 1)
        region = qa.seam(a, bytes(b), width=W, height=H, region=(0, 0, 5, 5))
        self.assertEqual(region["changed"], 0)  # 异常点在裁剪区外

    def test_bad_inputs_rejected(self):
        with self.assertRaises(ValueError):
            qa.seam(b"", b"", width=0, height=0, channels=1)
        with self.assertRaises(ValueError):
            qa.seam(gray_frame(0), gray_frame(0), width=W, height=H, channels=2)
        with self.assertRaises(ValueError):
            qa.seam(gray_frame(0), gray_frame(0), width=W, height=H, tolerance=-1)


class FlashTests(unittest.TestCase):
    def test_no_flash(self):
        f = gray_frame(10)
        self.assertIsNone(qa.local_flash(f, f, f))

    def test_four_by_four_patch_detected(self):
        prior = gray_frame(0)
        cur = gray_frame(0)
        mid = bytearray(prior)
        for y in range(10, 16):
            for x in range(10, 16):
                mid[y * W + x] = 255
        hit = qa.local_flash(prior, bytes(mid), cur)
        self.assertIsNotNone(hit)
        self.assertEqual(len(hit), 2)
        self.assertTrue(all(isinstance(v, float) for v in hit))

    def test_too_small_patch_missed(self):
        # 3x3 小片不够 4 像素行 → 不命中（与源口径一致，避免单点噪声误报）
        prior = gray_frame(0)
        cur = gray_frame(0)
        mid = bytearray(prior)
        for y in range(10, 13):
            for x in range(10, 13):
                mid[y * W + x] = 255
        self.assertIsNone(qa.local_flash(prior, bytes(mid), cur))

    def test_wrong_size_rejected(self):
        with self.assertRaises(ValueError):
            qa.local_flash(b"\x00", b"\x00", b"\x00")


class ReadingTests(unittest.TestCase):
    def test_flags_too_short(self):
        segs = [(0, 30, "hello world this is long")]  # 5 词 / 1s，需 5/4.5≈1.11s
        r = qa.reading(segs, fps=30)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["words"], 5)

    def test_ok_length(self):
        segs = [(0, 60, "hello world")]  # 2 词 / 2s，需 0.44s
        self.assertEqual(qa.reading(segs, fps=30), [])

    def test_single_word_never_flagged(self):
        self.assertEqual(qa.reading([(0, 1, "hi")], fps=30), [])

    def test_bad_params_rejected(self):
        with self.assertRaises(ValueError):
            qa.reading([(0, 30, "two words")], fps=0)


@unittest.skipUnless(FFMPEG and FFPROBE, "requires ffmpeg/ffprobe")
class MediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _video(self, name, source, duration=1, rate=30):
        out = self.dir / name
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source,
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)],
            check=True,
        )
        return out

    def _tone(self, name="tone.wav"):
        out = self.dir / name
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=1000:duration=1",
             "-af", "volume=20dB", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(out)],
            check=True,
        )
        return out

    def test_cadence_clean(self):
        v = self._video("clean.mp4", "color=c=gray:size=96x54:rate=30:duration=1")
        self.assertEqual(qa.cadence(v, 30), [])

    def test_inspect_clean_video(self):
        v = self._video("clean.mp4", "color=c=gray:size=96x54:rate=30:duration=1")
        r = qa.inspect_video(v, fps=30)
        self.assertEqual(r["frames"], 30)
        self.assertEqual(r["local_flashes_xy"], {})
        self.assertEqual(r["irregular_timestamps"], [])

    def test_inspect_catches_flash(self):
        base = self._video("base.mp4", "color=c=0x808080:size=96x54:rate=30:duration=1")
        boxed = self.dir / "flash.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(base),
             "-vf", "drawbox=x=20:y=20:w=8:h=8:color=white:t=fill:enable='eq(n,15)'",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(boxed)],
            check=True,
        )
        r = qa.inspect_video(boxed, fps=30)
        self.assertTrue(r["local_flashes_xy"], "expected a detected flash frame")
        self.assertIn(15, r["local_flashes_xy"])  # drawbox 打在 eq(n,15)，键即中帧下标
        self.assertEqual(r["irregular_timestamps"], [])

    def test_extract_frame_size(self):
        v = self._video("clean.mp4", "color=c=gray:size=96x54:rate=30:duration=1")
        data = qa.extract_frame(v, 0.5, width=W, height=H, gray=True)
        self.assertEqual(len(data), W * H)

    def test_finish_under_peak(self):
        pic = self._video("pic.mp4", "color=c=black:size=96x54:rate=30:duration=1")
        tone = self._tone()
        out = self.dir / "out.mp4"
        r = qa.finish(pic, tone, out, lufs=-14.5, max_peak=-1.0)
        self.assertLessEqual(r["true_peak_dbtp"], -1.0)
        self.assertEqual(r["attempts"], 1)
        self.assertTrue(out.exists())

    def test_finish_retry_loop_lowers_peak(self):
        pic = self._video("pic2.mp4", "color=c=black:size=96x54:rate=30:duration=1")
        tone = self._tone()
        out = self.dir / "out2.mp4"
        r = qa.finish(pic, tone, out, lufs=-14.5, max_peak=-20.0)
        self.assertGreaterEqual(r["attempts"], 2)
        self.assertLess(r["trim_db"], 0)
        self.assertLessEqual(r["true_peak_dbtp"], -20.0)

    def test_finish_refuses_existing_output(self):
        pic = self._video("pic3.mp4", "color=c=black:size=96x54:rate=30:duration=1")
        tone = self._tone("tone3.wav")
        out = self.dir / "out3.mp4"
        out.write_bytes(b"")
        with self.assertRaises(FileExistsError):
            qa.finish(pic, tone, out, max_peak=-1.0)

    def test_finish_bad_max_peak(self):
        pic = self._video("pic4.mp4", "color=c=black:size=96x54:rate=30:duration=1")
        tone = self._tone("tone4.wav")
        with self.assertRaises(ValueError):
            qa.finish(pic, tone, self.dir / "out4.mp4", max_peak=-30.0)


if __name__ == "__main__":
    unittest.main()
