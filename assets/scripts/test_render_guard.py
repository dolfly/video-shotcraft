#!/usr/bin/env python3
"""test_render_guard.py — render-guard 的端到端回归。

覆盖四条验收：
  1. 强制 loseContext() 的测试页 → 非零退出、报错含帧号与建议开关、无半成品残留
  2. 全空白帧样本（成片 / 帧目录）→ 判定失败，样张路径写进报告
  3. 正常渲染 → 退出码 0，零误报
  4. 渲染包装（render 子命令）失败时删掉半成品

零新依赖：ffmpeg（blackframe/entropy）+ node + 可选的本机 Chrome。
没有 Chrome 时浏览器用例自动跳过；CI 里设 SHOTCRAFT_REQUIRE_CHROME=1 强制要求。

用法（从仓库根）：
    python3 -m unittest discover -s assets/scripts -p 'test_render_guard.py' -v
"""

import functools
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
GUARD = ROOT / 'assets' / 'scripts' / 'render-guard.mjs'
FFMPEG = shutil.which('ffmpeg')

# 页面主动丢上下文（应被排除）与外部丢上下文（应被拦）的最小测试页。
# 每帧画一条随 t 移动的色带，保证正常帧不是全同色。
PAGE = """<!doctype html>
<html><body style="margin:0;background:#000">
<canvas id="c" width="1920" height="1080"></canvas>
<script>
const c = document.getElementById('c');
const g = c.getContext('webgl2') || c.getContext('webgl');
window.render = (t) => {
  if (g) {
    g.clearColor(0.05, 0.07, 0.1, 1); g.clear(g.COLOR_BUFFER_BIT);
    g.enable(g.SCISSOR_TEST); g.scissor(0, 0, 200 + t * 40, 1080);
    g.clearColor(0.9, 0.4, 0.2, 1); g.clear(g.COLOR_BUFFER_BIT);
  }
  if (t === 3) %s
};
</script></body></html>
"""

PAGES = {
    # 外部丢上下文：不是页面通过 WEBGL_lose_context 主动放掉的 → 必须拦
    'lost.html': PAGE % "c.dispatchEvent(new Event('webglcontextlost'));",
    # 页面主动 loseContext()（three.js forceContextLoss 走这条）→ 不算上下文丢失事故
    'own.html': PAGE % "g.getExtension('WEBGL_lose_context').loseContext();",
    # 丢了又恢复 → 不算
    'restored.html': PAGE % (
        "{ c.dispatchEvent(new Event('webglcontextlost'));"
        " c.dispatchEvent(new Event('webglcontextrestored')); }"
    ),
}


def find_chrome():
    env = os.environ.get('SHOTCRAFT_CHROME')
    if env and Path(env).is_file():
        return env
    for name in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'chrome'):
        p = shutil.which(name)
        if p:
            return p
    home = Path.home()
    for root in (home / '.cache' / 'ms-playwright', home / '.cache' / 'puppeteer',
                 home / 'Library' / 'Caches' / 'ms-playwright'):
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            for rel in ('chrome-headless-shell-linux64/chrome-headless-shell',
                        'chrome-linux/chrome',
                        'chrome-headless-shell-mac-arm64/chrome-headless-shell'):
                cand = entry / rel
                if cand.is_file():
                    return str(cand)
    return None


CHROME = find_chrome()
CHROME_MSG = '找不到 Chrome；设置 SHOTCRAFT_CHROME 或安装 chrome-headless-shell'
if os.environ.get('SHOTCRAFT_REQUIRE_CHROME') == '1' and not CHROME:
    CHROME_MSG = 'SHOTCRAFT_REQUIRE_CHROME=1 但找不到 Chrome'


def run_guard(args, timeout=180, cwd=None):
    return subprocess.run(['node', str(GUARD), *args],
                          capture_output=True, text=True, timeout=timeout, cwd=cwd)


def ffmpeg_video(out, source):
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi', '-i', source,
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(out)], check=True)


@unittest.skipUnless(FFMPEG, 'ffmpeg 不可用')
class GuardCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='render-guard-test-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_blank_video_fails(self):
        out = self.tmp / 'blank.mp4'
        ffmpeg_video(out, 'color=c=black:size=320x240:rate=10:duration=2')
        r = run_guard(['check', str(out)])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('帧 0', r.stderr)
        self.assertIn('swiftshader', r.stderr)
        samples = list((self.tmp / 'blank.mp4-guard-samples').glob('*.png'))
        self.assertTrue(samples, '失败时必须保留样张')
        self.assertIn(str(samples[0]), r.stderr)

    def test_solid_color_video_fails(self):
        out = self.tmp / 'solid.mp4'
        ffmpeg_video(out, 'color=c=0x203040:size=320x240:rate=10:duration=2')
        r = run_guard(['check', str(out)])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('空白', r.stderr)

    def test_normal_video_passes(self):
        out = self.tmp / 'ok.mp4'
        ffmpeg_video(out, 'testsrc2=size=320x240:rate=10:duration=1')
        r = run_guard(['check', str(out)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('全部通过', r.stdout)
        self.assertFalse((self.tmp / 'ok.mp4-guard-samples').exists(), '通过时不应留样张目录')

    def test_blank_frame_dir_fails(self):
        d = self.tmp / 'frames'
        d.mkdir()
        ffmpeg_video(self.tmp / 'b.mp4', 'color=c=black:size=320x240:rate=10:duration=2')
        subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-i', str(self.tmp / 'b.mp4'),
                        str(d / 'w0-%06d.png')], check=True)
        r = run_guard(['check', str(d), '--fps', '10'])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('worker 0', r.stderr)

    def test_normal_frame_dir_passes(self):
        d = self.tmp / 'frames'
        d.mkdir()
        ffmpeg_video(self.tmp / 'a.mp4', 'testsrc2=size=320x240:rate=10:duration=1')
        subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-i', str(self.tmp / 'a.mp4'),
                        str(d / 'w1-%06d.png')], check=True)
        r = run_guard(['check', str(d)])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_render_wrapper_drops_half_product_on_failure(self):
        out = self.tmp / 'promo.mp4'
        r = run_guard(['render', '--out', str(out), '--',
                       'ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi',
                       '-i', 'color=c=black:size=320x240:rate=10:duration=2',
                       '-c:v', 'libx264', '-pix_fmt', 'yuv420p'])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertFalse(out.exists(), '门禁失败时不得留下半成品')
        leftovers = list(self.tmp.glob('.promo.guard-*'))
        self.assertEqual(leftovers, [], f'临时产物未清理: {leftovers}')
        self.assertTrue((self.tmp / 'promo.mp4-guard-samples').is_dir())

    def test_short_blank_run_inside_a_normal_film_passes(self):
        # 入场淡入：开头 15 帧近全同色，但整片正常 → 不得误报
        out = self.tmp / 'fade.mp4'
        subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi',
                        '-i', 'color=c=black:size=320x240:rate=30:duration=0.5',
                        '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=30:duration=9.5',
                        '-filter_complex', '[0:v][1:v]concat=n=2:v=1:a=0', '-c:v', 'libx264',
                        '-pix_fmt', 'yuv420p', str(out)], check=True)
        r = run_guard(['check', str(out)])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_render_wrapper_passes_through(self):
        out = self.tmp / 'promo.mp4'
        r = run_guard(['render', '--out', str(out), '--',
                       'ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi',
                       '-i', 'testsrc2=size=320x240:rate=10:duration=1',
                       '-c:v', 'libx264', '-pix_fmt', 'yuv420p'])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(out.is_file() and out.stat().st_size > 0)


@unittest.skipUnless((ROOT / 'template' / 'node_modules').is_dir(), 'template 未 npm ci')
class TemplateRenderTest(unittest.TestCase):
    """验收 3：template 的真实整片渲染过门禁，零误报。"""

    def test_template_render_passes_gate(self):
        tmp = Path(tempfile.mkdtemp(prefix='render-guard-tpl-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        out = tmp / 'promo.mp4'
        r = run_guard(['render', '--out', str(out), '--',
                       'npx', 'remotion', 'render', 'src/index.ts', 'AiflPromo'],
                      timeout=1800, cwd=str(ROOT / 'template'))
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertTrue(out.is_file() and out.stat().st_size > 0)


@unittest.skipUnless(CHROME, CHROME_MSG)
class GuardCaptureTest(unittest.TestCase):
    """capture 子命令：真实无头 Chrome + WebGL。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix='render-guard-gl-'))
        for name, body in PAGES.items():
            (cls.tmp / name).write_text(body, encoding='utf-8')

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0),
                                                     functools.partial(Handler, directory=str(cls.tmp)))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.tmp, True)

    def capture(self, page, out, extra=()):
        env = {**os.environ, 'SHOTCRAFT_CHROME': CHROME}
        return subprocess.run(['node', str(GUARD), 'capture',
                               '--page', f'http://127.0.0.1:{self.port}/{page}',
                               '--frames', '6', '--poll-every', '3',
                               '--eval', 'window.render(t)', '--gl', 'swiftshader',
                               '--out', str(out), *extra],
                              capture_output=True, text=True, timeout=180, env=env)

    def test_forced_context_loss_fails(self):
        out = self.tmp / 'cap-lost'
        r = self.capture('lost.html', out)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('帧', r.stderr)
        self.assertIn('worker 0', r.stderr)
        self.assertIn('swiftshader', r.stderr)
        self.assertFalse(out.exists(), '失败时不得留下半成品帧目录')
        samples = list((self.tmp / 'cap-lost-samples').glob('*.png'))
        self.assertTrue(samples, '失败时必须保留样张')

    def test_page_initiated_lose_context_is_not_a_context_loss(self):
        out = self.tmp / 'cap-own'
        r = self.capture('own.html', out)
        self.assertNotIn('上下文丢失', r.stderr, r.stderr)

    def test_restored_context_passes(self):
        out = self.tmp / 'cap-restored'
        r = self.capture('restored.html', out)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(out.glob('*.png')))


if __name__ == '__main__':
    unittest.main(verbosity=2)