#!/usr/bin/env node
/**
 * render-guard.mjs — 截图式 / 逐帧渲染链路的出片门禁。
 *
 * 堵的是一类"退出码 0 但片子是废的"事故：无头浏览器里的 WebGL 上下文被 GPU 丢掉
 * （虚拟机、CI runner 上最常见）后，页面还活着、截图循环照跑，但从此每一帧都是
 * 空白；渲染进程正常退出，成片是一段黑片，流水线判成功。
 *
 * 三个子命令：
 *   check   成片（mp4/mov/webm…）或帧目录 → 逐帧算「纯黑占比 / 归一化熵」，命中即非零退出
 *   capture 用无头 Chrome 抓一个页面的连续帧：capture 阶段挂 webglcontextlost 监听，
 *           抓帧循环里每 N 帧轮询一次，命中即非零退出（帧号 + worker + 建议开关）
 *   render  包一层任意渲染命令（如 npx remotion render）：先渲到临时文件，门禁过了才
 *           落到 --out，失败时删掉半成品
 *
 * 退出码：0 通过；1 门禁命中（空帧 / 上下文丢失）；2 用法或环境错误。
 *
 * 零新依赖：只用 node 内置模块 + ffmpeg（blackframe / entropy 滤镜）+ 本机 Chrome。
 *
 * 用法：
 *   node assets/scripts/render-guard.mjs check out/promo.mp4
 *   node assets/scripts/render-guard.mjs check out/frames/ --max-black-percent 95
 *   node assets/scripts/render-guard.mjs capture --page http://localhost:3000 --frames 30 \
 *        --eval 'window.render(t)' --out out/frames
 *   node assets/scripts/render-guard.mjs render --out out/promo.mp4 -- npx remotion render src/index.ts AiflPromo
 *
 * 降级开关（显式、必须告警）：--gl=swiftshader，等价环境变量 LEMO_ANGLE=swiftshader。
 * 失败语义与降级口径见 SKILL.md「渲染门禁」一节。
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync, execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

// ======================================================================
// 1. 上下文丢失：注入页面的监视脚本 + 判定辅助
// ======================================================================

// 页面主动放掉的上下文（WEBGL_lose_context.loseContext()，three.js 的
// forceContextLoss() 走的就是它）不算事故；已经 webglcontextrestored 的也不算。
// 其余情况一旦丢失，从那一帧起画面不再更新。
export const GL_LOST_HELP =
  '上下文丢失后从这一帧起画面不再更新（每一帧都是空白）。常见原因：' +
  '①页面同时存活的 WebGL canvas 超过 Chrome 上限（16 个，超出会丢最旧的那个）；' +
  '②GPU 把上下文丢了——虚拟机 / CI runner 上最常见，Chrome 建好上下文后立刻丢弃。\n' +
  '  建议：加 --gl=swiftshader（等价 LEMO_ANGLE=swiftshader，软件渲染，较慢）重渲；' +
  '或先减少页面里同时存活的 WebGL 上下文数量。';

// 以字符串导出：capture 子命令用 Page.addScriptToEvaluateOnNewDocument 注入，
// capture-template.mjs 用 page.evaluate 注入。技巧参考 lemo-opuscar 的
// core/render/browser.mjs（MIT），实现独立。
export const WATCH_GL_LOST = `(() => {
  const own = new WeakSet(), wrapped = new WeakSet(), lost = new Map();
  const label = c => (c && c.id ? 'canvas#' + c.id : 'canvas');
  const sync = () => { window.__glLost = lost.size ? [...lost.values()][0] : null; };
  for (const C of [self.WebGLRenderingContext, self.WebGL2RenderingContext]) if (C) {
    const get = C.prototype.getExtension;
    C.prototype.getExtension = function (n) {
      const x = get.apply(this, arguments);
      if (x && /webgl_lose_context/i.test(n) && !wrapped.has(x)) {
        wrapped.add(x);
        const cv = this.canvas, lose = x.loseContext;
        x.loseContext = function () { own.add(cv); return lose.apply(this, arguments); };
      }
      return x;
    };
  }
  addEventListener('webglcontextlost', e => {
    if (own.has(e.target)) { own.delete(e.target); return; }
    lost.set(e.target, label(e.target)); sync();
  }, true);
  addEventListener('webglcontextrestored', e => {
    own.delete(e.target); lost.delete(e.target); sync();
  }, true);
})();`;

// puppeteer / playwright 通用：页面上还有处于丢失状态的 canvas 时返回它的名字。
export const glLost = (page) => page.evaluate(() => window.__glLost || null);

const SOFTWARE_GL_RE = /swiftshader|llvmpipe|softpipe|software|basic render/i;

// 探测当前页面的 WebGL 渲染器名；软件渲染返回名字，否则 null。探测用的 canvas
// 自己放掉，避免污染页面的上下文计数。
export async function softwareGLName(page) {
  try {
    return await page.evaluate(() => {
      const c = document.createElement('canvas');
      const g = c.getContext('webgl2') || c.getContext('webgl');
      if (!g) return null;
      const e = g.getExtension('WEBGL_debug_renderer_info');
      const name = e ? String(g.getParameter(e.UNMASKED_RENDERER_WEBGL)) : '';
      g.getExtension('WEBGL_lose_context')?.loseContext();
      return name || null;
    });
  } catch {
    return null;
  }
}

export function isSoftwareGL(name) {
  return !!name && SOFTWARE_GL_RE.test(name);
}

// 降级告警：软件渲染能出片但慢一个数量级，必须让用户看见。
export function warnSoftwareGL(name, log = console.error) {
  if (!isSoftwareGL(name)) return false;
  log(`⚠️  降级：WebGL 运行在软件渲染（${String(name).slice(0, 80)}）。` +
    `能出片但明显更慢；这是 --gl=swiftshader / LEMO_ANGLE=swiftshader 的预期代价。`);
  return true;
}

// ======================================================================
// 2. 纯函数：帧名解析、单帧判定、汇总
// ======================================================================

export const DEFAULT_THRESHOLDS = {
  maxBlackPercent: 95,   // 纯黑像素占比 ≥ 该值 → 这一帧算空帧
  minEntropy: 0.02,      // 归一化熵 ≤ 该值 → 全同色 / 低熵，这一帧算空帧
  blackPixelThreshold: 32,
  // 单帧判空之后还要看"持续多久"：入场淡入、单帧闪白都是正常镜头语言，
  // 真正的废片是"连续空白一大段"或"整片都空"。
  minBlankSeconds: 1,    // 连续空帧 ≥ 该秒数 → 失败
  maxBlankRatio: 0.5,    // 空帧占全片比例 ≥ 该值 → 失败
};

// 从帧文件名里取 (worker, frame)。识别渲染器常见的几种命名：
//   w3-000123.png / worker2_000123.png / seg_1_000045.png / frame-000123.png / 000123.png
export function parseFrameName(name) {
  const base = path.basename(String(name));
  const m = /^(?:w|worker|seg|part|chunk|p)[-_.]?(\d+)[-_.](\d+)/i.exec(base);
  if (m) return { worker: Number(m[1]), frame: Number(m[2]) };
  const n = /(\d+)/.exec(base);
  return { worker: null, frame: n ? Number(n[1]) : null };
}

// 单帧判定：metrics 是 ffmpeg metadata=print 解析出来的一帧的键值。
export function classifyFrame(metrics = {}, thresholds = DEFAULT_THRESHOLDS) {
  const t = { ...DEFAULT_THRESHOLDS, ...thresholds };
  const rawBlack = metrics['lavfi.blackframe.pblack'];
  const rawEntropy = metrics['lavfi.entropy.normalized_entropy.normal.Y'];
  const pblack = rawBlack === undefined ? 0 : Number(rawBlack);
  const entropy = rawEntropy === undefined ? 1 : Number(rawEntropy);
  const reasons = [];
  if (Number.isFinite(pblack) && pblack >= t.maxBlackPercent) {
    reasons.push({ code: 'black', detail: `纯黑占比 ${pblack}% ≥ ${t.maxBlackPercent}%` });
  }
  if (Number.isFinite(entropy) && entropy <= t.minEntropy) {
    reasons.push({ code: 'low-entropy', detail: `归一化熵 ${entropy.toFixed(4)} ≤ ${t.minEntropy}` });
  }
  return { pblack, entropy, reasons, ok: reasons.length === 0 };
}

// 汇总：frames = [{ index, name, metrics }]，index 为抽样序号（从 0 起）。
export function summarizeFrames(frames, {
  thresholds = DEFAULT_THRESHOLDS, sampleEvery = 1, fps = 30,
} = {}) {
  const t = { ...DEFAULT_THRESHOLDS, ...thresholds };
  const blanks = [];
  for (const f of frames) {
    const verdict = classifyFrame(f.metrics, t);
    if (verdict.ok) continue;
    const parsed = f.name ? parseFrameName(f.name) : { worker: null, frame: null };
    blanks.push({
      index: f.index,
      frame: parsed.frame === null ? f.index * sampleEvery : parsed.frame,
      worker: parsed.worker,
      name: f.name ?? null,
      pblack: verdict.pblack,
      entropy: verdict.entropy,
      reasons: verdict.reasons,
    });
  }

  // 连续空帧段（按抽样序号相邻判断）
  const runs = [];
  let cur = null;
  for (const b of blanks) {
    if (cur && b.index === cur.end + 1) { cur.end = b.index; cur.frames.push(b); }
    else { cur = { start: b.index, end: b.index, frames: [b] }; runs.push(cur); }
  }
  const minRunFrames = Math.max(1, Math.ceil((t.minBlankSeconds * fps) / sampleEvery));
  const longRuns = runs.filter((r) => r.frames.length >= minRunFrames);
  const ratio = frames.length ? blanks.length / frames.length : 0;

  const failures = [];
  for (const r of longRuns) {
    const first = r.frames[0], last = r.frames[r.frames.length - 1];
    failures.push({
      kind: 'blank-run',
      index: first.index,
      frame: first.frame,
      endFrame: last.frame,
      worker: first.worker ?? last.worker ?? null,
      name: first.name,
      pblack: first.pblack,
      entropy: first.entropy,
      runFrames: r.frames.length * sampleEvery,
      runSeconds: (r.frames.length * sampleEvery) / fps,
      reasons: [{ code: 'blank-run', detail: `连续 ${r.frames.length * sampleEvery} 帧空白` +
        `（约 ${((r.frames.length * sampleEvery) / fps).toFixed(2)}s，帧 ${first.frame}–${last.frame}）` }],
    });
  }
  if (ratio >= t.maxBlankRatio) {
    failures.push({
      kind: 'blank-ratio',
      index: blanks[0]?.index ?? 0,
      frame: blanks[0]?.frame ?? 0,
      worker: blanks[0]?.worker ?? null,
      name: blanks[0]?.name ?? null,
      pblack: blanks[0]?.pblack ?? 0,
      entropy: blanks[0]?.entropy ?? 0,
      ratio,
      blanks: blanks.length,
      checked: frames.length,
      reasons: [{ code: 'blank-ratio', detail: `空帧 ${blanks.length}/${frames.length}（${(ratio * 100).toFixed(1)}%）≥ ${(t.maxBlankRatio * 100).toFixed(0)}%` }],
    });
  }
  return { ok: failures.length === 0, failures, blanks, runs, checked: frames.length, blankRatio: ratio };
}

// ffmpeg metadata=print 的输出 → [{ index, ptsTime, metrics }]
export function parseFrameMetadata(text) {
  const frames = [];
  let cur = null;
  for (const raw of String(text).split('\n')) {
    const line = raw.trim();
    if (!line) continue;
    const head = /^frame:(\d+)\s+pts:\S+\s+pts_time:(\S+)/.exec(line);
    if (head) {
      cur = { index: Number(head[1]), ptsTime: Number(head[2]), metrics: {} };
      frames.push(cur);
      continue;
    }
    const kv = /^([A-Za-z0-9_.]+)=(.*)$/.exec(line);
    if (kv && cur) cur.metrics[kv[1]] = kv[2];
  }
  return frames;
}

// ======================================================================
// 3. 参数解析
// ======================================================================

const EXIT = { pass: 0, gate: 1, usage: 2 };

function usage() {
  return `render-guard — 截图式渲染出片门禁

  node render-guard.mjs check <成片|帧目录> [选项]
  node render-guard.mjs capture --page <url> [选项]
  node render-guard.mjs render --out <文件> [选项] -- <渲染命令...>

check 选项：
  --max-black-percent N   单帧纯黑占比阈值（默认 ${DEFAULT_THRESHOLDS.maxBlackPercent}）
  --min-entropy N         单帧归一化熵下限（默认 ${DEFAULT_THRESHOLDS.minEntropy}）
  --min-blank-seconds N   连续空帧多少秒判失败（默认 ${DEFAULT_THRESHOLDS.minBlankSeconds}）
  --max-blank-ratio N     空帧占全片比例上限（默认 ${DEFAULT_THRESHOLDS.maxBlankRatio}）
  --fps N                 帧率（默认 30；成片会用 ffprobe 探测）
  --sample-every N        每 N 帧抽一帧（默认 1 = 全查）
  --save-samples N        失败时保留的样张数（默认 3）
  --sample-dir DIR        样张目录（默认 <输入>-guard-samples）
  --json                  机器可读输出

capture 选项：
  --page URL              要抓的页面（必填）
  --frames N              抓 N 帧（默认 5）
  --workers N             并行页面数（默认 1）
  --poll-every N          每 N 帧查一次上下文（默认 3）
  --eval JS               每帧前在页面里执行，t 为帧序号（如 'window.render(t)'）
  --delay MS              帧间等待（默认 0）
  --width/--height        视口（默认 1920x1080）
  --gl ANGLE              angle / swiftshader / default（默认取 LEMO_ANGLE 或 SHOTCRAFT_GL）
  --chrome PATH           Chrome 可执行文件（默认自动探测）
  --out DIR               帧输出目录
  --sample-dir DIR        失败样张目录（默认 <out>-samples）

render 选项：
  --out FILE              最终产物（必填）；渲染命令的输出路径由本脚本追加
  其余 check 选项同上；-- 之后是要执行的渲染命令

退出码：0 通过 / 1 门禁命中 / 2 用法或环境错误`;
}

function takeOpt(args, name, def = undefined) {
  const i = args.indexOf(name);
  if (i < 0) return def;
  const v = args[i + 1];
  args.splice(i, 2);
  return v === undefined ? def : v;
}

function takeFlag(args, name) {
  const i = args.indexOf(name);
  if (i < 0) return false;
  args.splice(i, 1);
  return true;
}

export function parseArgs(argv) {
  const args = [...argv];
  const cmd = args.shift();
  const dash = args.indexOf('--');
  let rest = [];
  if (dash >= 0) rest = args.splice(dash + 1);
  const out = {
    cmd,
    rest,
    json: takeFlag(args, '--json'),
    maxBlackPercent: Number(takeOpt(args, '--max-black-percent', DEFAULT_THRESHOLDS.maxBlackPercent)),
    minEntropy: Number(takeOpt(args, '--min-entropy', DEFAULT_THRESHOLDS.minEntropy)),
    blackPixelThreshold: Number(takeOpt(args, '--black-pixel-threshold', DEFAULT_THRESHOLDS.blackPixelThreshold)),
    minBlankSeconds: Number(takeOpt(args, '--min-blank-seconds', DEFAULT_THRESHOLDS.minBlankSeconds)),
    maxBlankRatio: Number(takeOpt(args, '--max-blank-ratio', DEFAULT_THRESHOLDS.maxBlankRatio)),
    fps: Number(takeOpt(args, '--fps', 30)),
    sampleEvery: Number(takeOpt(args, '--sample-every', 1)),
    saveSamples: Number(takeOpt(args, '--save-samples', 3)),
    sampleDir: takeOpt(args, '--sample-dir'),
    page: takeOpt(args, '--page'),
    frames: Number(takeOpt(args, '--frames', 5)),
    workers: Number(takeOpt(args, '--workers', 1)),
    pollEvery: Number(takeOpt(args, '--poll-every', 3)),
    evalJs: takeOpt(args, '--eval'),
    delay: Number(takeOpt(args, '--delay', 0)),
    width: Number(takeOpt(args, '--width', 1920)),
    height: Number(takeOpt(args, '--height', 1080)),
    gl: takeOpt(args, '--gl', process.env.SHOTCRAFT_GL || process.env.LEMO_ANGLE || 'default'),
    chrome: takeOpt(args, '--chrome', process.env.SHOTCRAFT_CHROME || process.env.PUPPETEER_EXECUTABLE_PATH || process.env.PLAYWRIGHT_CHROME),
    out: takeOpt(args, '--out'),
    keepTemp: takeFlag(args, '--keep-temp'),
  };
  out.input = args[0];
  return out;
}

// ======================================================================
// 4. check：成片 / 帧目录 → 逐帧指标
// ======================================================================

function tmpDir(tag) {
  return fs.mkdtempSync(path.join(os.tmpdir(), `render-guard-${tag}-`));
}

// 同步睡眠：清理临时目录时要等 Chrome 放手，异步 setTimeout 在这里用不上。
function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

// 删目录，被占用时重试；Chrome  killed 之后偶尔还攥着 Default/ 里的文件。
function rmrf(dir) {
  for (let i = 0; i < 5; i++) {
    try { fs.rmSync(dir, { recursive: true, force: true }); return true; } catch {}
    sleepSync(150);
  }
  return false;
}

function run(cmd, args, opts = {}) {
  return execFileSync(cmd, args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], ...opts });
}

// 用 ffprobe 拿帧率；拿不到就退回 --fps。
function probeFps(input, fallback = 30) {
  try {
    const out = run('ffprobe', ['-v', 'error', '-select_streams', 'v:0', '-show_entries',
      'stream=r_frame_rate', '-of', 'default=nw=1:nk=1', input]).trim();
    const m = /^(\d+)\/(\d+)$/.exec(out);
    if (m) { const fps = Number(m[1]) / Number(m[2]); if (Number.isFinite(fps) && fps > 0) return fps; }
  } catch {}
  return fallback;
}

function mediaFrames(input, { sampleEvery, thresholds, metaPath, tmp }) {
  const vf = [
    `select=not(mod(n\\,${sampleEvery}))`,
    `blackframe=amount=1:threshold=${thresholds.blackPixelThreshold}`,
    'entropy',
    `metadata=mode=print:file=${metaPath}`,
  ].join(',');
  run('ffmpeg', ['-hide_banner', '-nostats', '-loglevel', 'error', '-i', input,
    '-an', '-sn', '-dn', '-vf', vf, '-f', 'null', '-'], { stdio: ['ignore', 'ignore', 'pipe'] });
  return parseFrameMetadata(fs.readFileSync(metaPath, 'utf8'));
}

function frameDirFrames(dir, { sampleEvery, thresholds, metaPath, tmp }) {
  const names = fs.readdirSync(dir).filter((n) => !n.startsWith('.'))
    .filter((n) => /\.(png|jpe?g|webp|bmp|tiff?)$/i.test(n)).sort();
  if (names.length === 0) return { names, frames: [] };
  const list = path.join(tmp, 'frames.txt');
  fs.writeFileSync(list, ['ffconcat version 1.0', ...names.map((n) => `file '${path.join(dir, n).replace(/'/g, "'\\''")}'`)].join('\n') + '\n');
  const vf = [
    `select=not(mod(n\\,${sampleEvery}))`,
    `blackframe=amount=1:threshold=${thresholds.blackPixelThreshold}`,
    'entropy',
    `metadata=mode=print:file=${metaPath}`,
  ].join(',');
  run('ffmpeg', ['-hide_banner', '-nostats', '-loglevel', 'error', '-f', 'concat', '-safe', '0',
    '-i', list, '-vf', vf, '-f', 'null', '-'], { stdio: ['ignore', 'ignore', 'pipe'] });
  const frames = parseFrameMetadata(fs.readFileSync(metaPath, 'utf8')).map((f) => ({
    ...f, name: names[f.index * sampleEvery] ?? null,
  }));
  return { names, frames };
}

function saveSamples(failures, { input, isDir, sampleDir, saveSamples, tmp }) {
  if (failures.length === 0) return [];
  fs.mkdirSync(sampleDir, { recursive: true });
  const saved = [];
  for (const f of failures.slice(0, saveSamples)) {
    const dest = path.join(sampleDir, `frame-${String(f.frame).padStart(6, '0')}.png`);
    try {
      if (isDir && f.name) {
        fs.copyFileSync(path.join(input, f.name), dest);
      } else {
        run('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-y', '-i', input,
          '-vf', `select=eq(n\\,${f.index})`, '-frames:v', '1', dest]);
      }
      saved.push(dest);
    } catch (e) {
      saved.push(`(样张导出失败: ${e.message.split('\n')[0]})`);
    }
  }
  return saved;
}

export function formatFailure(f, sample) {
  const where = f.kind === 'blank-ratio'
    ? `全片`
    : `帧 ${f.frame}${f.worker === null || f.worker === undefined ? '' : `（worker ${f.worker}）`}`;
  return `  ${where}: ${f.reasons.map((r) => r.detail).join('；')}${sample ? `\n    样张：${sample}` : ''}`;
}

function check(opts) {
  const input = path.resolve(opts.input ?? '');
  if (!input || !fs.existsSync(input)) {
    console.error(`render-guard: 输入不存在: ${opts.input ?? '(未给出)'}`);
    return EXIT.usage;
  }
  const isDir = fs.statSync(input).isDirectory();
  const thresholds = {
    maxBlackPercent: opts.maxBlackPercent,
    minEntropy: opts.minEntropy,
    blackPixelThreshold: opts.blackPixelThreshold,
    minBlankSeconds: opts.minBlankSeconds,
    maxBlankRatio: opts.maxBlankRatio,
  };
  const fps = isDir ? opts.fps : probeFps(input, opts.fps);
  const tmp = tmpDir('check');
  const metaPath = path.join(tmp, 'meta.txt');
  let frames;
  try {
    frames = isDir
      ? frameDirFrames(input, { sampleEvery: opts.sampleEvery, thresholds, metaPath, tmp }).frames
      : mediaFrames(input, { sampleEvery: opts.sampleEvery, thresholds, metaPath, tmp });
  } catch (e) {
    console.error(`render-guard: 读取输入失败: ${String(e.stderr || e.message).split('\n').slice(0, 3).join(' ')}`);
    rmrf(tmp);
    return EXIT.usage;
  }
  const result = summarizeFrames(frames, { thresholds, sampleEvery: opts.sampleEvery, fps });
  const sampleDir = path.resolve(opts.sampleDir ?? `${input.replace(/[\\/]+$/, '')}-guard-samples`);
  const samples = result.ok ? [] : saveSamples(result.failures, {
    input, isDir, sampleDir, saveSamples: opts.saveSamples, tmp,
  });
  if (opts.keepTemp) console.error(`render-guard: 临时目录保留在 ${tmp}`);
  else rmrf(tmp);

  if (opts.json) {
    console.log(JSON.stringify({ ok: result.ok, input, checked: result.checked, failures: result.failures, samples }, null, 2));
    return result.ok ? EXIT.pass : EXIT.gate;
  }
  if (result.ok) {
    console.log(`✓ render-guard: ${result.checked} 帧全部通过（单帧纯黑 <${thresholds.maxBlackPercent}%、熵 >${thresholds.minEntropy}；` +
      `连续空白 <${thresholds.minBlankSeconds}s、空帧占比 <${(thresholds.maxBlankRatio * 100).toFixed(0)}%）`);
    return EXIT.pass;
  }
  console.error(`✗ render-guard: 命中 ${result.failures.length} 项（共 ${result.checked} 帧，空帧 ${result.blanks.length} 帧）`);
  result.failures.slice(0, 20).forEach((f, i) => console.error(formatFailure(f, samples[i])));
  if (result.failures.length > 20) console.error(`  …另有 ${result.failures.length - 20} 项`);
  console.error(`  建议：加 --gl=swiftshader（等价 LEMO_ANGLE=swiftshader）重渲；若页面用了 WebGL，先确认上下文没有丢失。`);
  return EXIT.gate;
}

// ======================================================================
// 5. capture：无头 Chrome 抓帧 + 上下文丢失监听
// ======================================================================

const CHROME_CANDIDATES = [
  '/usr/bin/google-chrome',
  '/usr/bin/google-chrome-stable',
  '/usr/bin/chromium',
  '/usr/bin/chromium-browser',
  '/snap/bin/chromium',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/Applications/Chromium.app/Contents/MacOS/Chromium',
  '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
  'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
];

function firstExisting(paths) {
  for (const p of paths) {
    try { if (p && fs.statSync(p).isFile()) return p; } catch {}
  }
  return null;
}

function cacheChromeCandidates() {
  const out = [];
  const home = os.homedir();
  const roots = [
    path.join(home, '.cache', 'ms-playwright'),
    path.join(home, '.cache', 'puppeteer'),
    path.join(home, 'Library', 'Caches', 'ms-playwright'),
    path.join(home, 'Library', 'Caches', 'puppeteer'),
  ];
  for (const root of roots) {
    let entries = [];
    try { entries = fs.readdirSync(root); } catch { continue; }
    for (const e of entries) {
      out.push(path.join(root, e, 'chrome-headless-shell-linux64', 'chrome-headless-shell'));
      out.push(path.join(root, e, 'chrome-linux', 'chrome'));
      out.push(path.join(root, e, 'chrome-linux64', 'chrome'));
      out.push(path.join(root, e, 'chrome-headless-shell-mac-x64', 'chrome-headless-shell'));
      out.push(path.join(root, e, 'chrome-headless-shell-mac-arm64', 'chrome-headless-shell'));
      out.push(path.join(root, e, 'chrome-mac', 'Chromium.app', 'Contents', 'MacOS', 'Chromium'));
    }
  }
  return out;
}

export function findChrome(explicit) {
  return firstExisting([explicit, ...CHROME_CANDIDATES, ...cacheChromeCandidates()]);
}

class Cdp {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    this.listeners = new Map();
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        msg.error ? reject(new Error(`${msg.error.message} (${msg.error.code})`)) : resolve(msg.result);
        return;
      }
      const set = this.listeners.get(msg.method);
      if (set) for (const fn of [...set]) fn(msg.params);
    };
  }

  static connect(wsUrl) {
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(wsUrl);
      ws.onopen = () => resolve(new Cdp(ws));
      ws.onerror = (e) => reject(new Error(`websocket 连接失败: ${e.message ?? wsUrl}`));
    });
  }

  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  once(method, timeoutMs = 20000) {
    return new Promise((resolve, reject) => {
      const set = this.listeners.get(method) ?? new Set();
      const fn = (params) => { set.delete(fn); clearTimeout(timer); resolve(params); };
      const timer = setTimeout(() => { set.delete(fn); reject(new Error(`等待 ${method} 超时`)); }, timeoutMs);
      set.add(fn);
      this.listeners.set(method, set);
    });
  }

  async evaluate(expression) {
    const r = await this.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error(String(r.exceptionDetails.exception?.description ?? r.exceptionDetails.text));
    return r.result?.value;
  }

  close() { try { this.ws.close(); } catch {} }
}

async function launchChrome({ chrome, gl, width, height, timeoutMs = 20000 }) {
  const profile = tmpDir('chrome');
  const args = [
    '--headless=new', '--no-sandbox', '--disable-dev-shm-usage', '--disable-extensions',
    '--no-first-run', '--no-default-browser-check', '--hide-scrollbars',
    `--user-data-dir=${profile}`, `--window-size=${width},${height}`,
    '--remote-debugging-port=0', 'about:blank',
  ];
  if (gl && gl !== 'default') args.push(`--use-angle=${gl}`);
  if (String(gl).toLowerCase() === 'swiftshader') args.push('--enable-unsafe-swiftshader');
  const proc = spawn(chrome, args, { stdio: ['ignore', 'ignore', 'pipe'] });
  let buf = '';
  const wsUrl = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`Chrome 未在 ${timeoutMs / 1000}s 内就绪: ${buf.slice(-300)}`)), timeoutMs);
    proc.stderr.on('data', (d) => {
      buf += d.toString();
      const m = /DevTools listening on (ws:\/\/[^\s]+)/.exec(buf);
      if (m) { clearTimeout(timer); resolve(m[1]); }
    });
    proc.on('exit', (code) => { clearTimeout(timer); reject(new Error(`Chrome 启动失败（exit ${code}）: ${buf.slice(-300)}`)); });
  });
  const port = new URL(wsUrl).port;
  const close = () => {
    try { proc.kill('SIGKILL'); } catch {}
    rmrf(profile);
  };
  return { proc, wsUrl, port, close };
}

async function captureWorker({ port, pageUrl, opts, worker, tmp }) {
  const target = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: 'PUT' })).json();
  const cdp = await Cdp.connect(target.webSocketDebuggerUrl);
  const frames = [];
  let lost = null;
  try {
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width: opts.width, height: opts.height, deviceScaleFactor: 1, mobile: false,
    });
    await cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: WATCH_GL_LOST });
    const loaded = cdp.once('Page.loadEventFired');
    await cdp.send('Page.navigate', { url: pageUrl });
    await loaded;
    for (let f = 0; f < opts.frames; f++) {
      if (opts.evalJs) await cdp.evaluate(`(() => { const t = ${f}; return (${opts.evalJs}); })()`);
      if (opts.delay) await new Promise((r) => setTimeout(r, opts.delay));
      const shot = await cdp.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
      const file = path.join(tmp, `w${worker}-${String(f).padStart(6, '0')}.png`);
      fs.writeFileSync(file, Buffer.from(shot.data, 'base64'));
      frames.push({ worker, frame: f, file });
      if ((f + 1) % opts.pollEvery === 0 || f === opts.frames - 1) {
        const name = await cdp.evaluate('window.__glLost || null');
        if (name) { lost = { worker, frame: f, name }; break; }
      }
    }
    if (!lost) {
      const name = await cdp.evaluate('window.__glLost || null');
      if (name) lost = { worker, frame: frames.length - 1, name };
    }
    return { frames, lost };
  } finally {
    cdp.close();
  }
}

// 探测页面的 WebGL 渲染器名（软件渲染要告警）。
async function probeSoftwareGL(port) {
  const t = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: 'PUT' })).json();
  const c = await Cdp.connect(t.webSocketDebuggerUrl);
  try {
    await c.send('Runtime.enable');
    return await c.evaluate(`(() => {
      const cv = document.createElement('canvas');
      const g = cv.getContext('webgl2') || cv.getContext('webgl');
      if (!g) return null;
      const e = g.getExtension('WEBGL_debug_renderer_info');
      const n = e ? String(g.getParameter(e.UNMASKED_RENDERER_WEBGL)) : '';
      g.getExtension('WEBGL_lose_context')?.loseContext();
      return n || null;
    })()`);
  } finally { c.close(); }
}

async function capture(opts) {
  if (!opts.page) {
    console.error('render-guard: capture 需要 --page <url>');
    return EXIT.usage;
  }
  const chrome = findChrome(opts.chrome);
  if (!chrome) {
    console.error('render-guard: 找不到 Chrome。用 --chrome <path> 或设置 SHOTCRAFT_CHROME 指定 chrome / chrome-headless-shell。');
    return EXIT.usage;
  }
  const outDir = opts.out ? path.resolve(opts.out) : null;
  const tmp = tmpDir('capture');
  const framesDir = path.join(tmp, 'frames');
  fs.mkdirSync(framesDir, { recursive: true });
  const sampleDir = path.resolve(opts.sampleDir ?? (outDir ? `${outDir}-samples` : path.join(tmp, 'samples')));
  let proc = null;
  const closeChrome = () => { if (proc) { proc.close(); proc = null; } };
  try {
    const launched = await launchChrome({ chrome, gl: opts.gl, width: opts.width, height: opts.height });
    proc = launched;
    const software = await probeSoftwareGL(launched.port);
    warnSoftwareGL(software);
    if (String(opts.gl).toLowerCase() === 'swiftshader' && !isSoftwareGL(software)) {
      console.error('⚠️  降级：已按 --gl=swiftshader 启动（软件渲染）。能出片但明显更慢。');
    }
    const results = await Promise.all([...Array(opts.workers)].map((_, w) => captureWorker({
      port: launched.port, pageUrl: opts.page, opts, worker: w, tmp: framesDir,
    })));
    const lost = results.find((r) => r.lost)?.lost ?? null;
    const frames = results.flatMap((r) => r.frames);

    if (lost) {
      fs.mkdirSync(sampleDir, { recursive: true });
      const keep = [...new Map(
        [frames.find((f) => f.worker === lost.worker && f.frame === lost.frame), ...frames.slice(-2)]
          .filter(Boolean).map((f) => [`${f.worker}:${f.frame}`, f]),
      ).values()];
      const samples = [];
      for (const item of keep) {
        if (!item) continue;
        const dest = path.join(sampleDir, `w${item.worker}-${String(item.frame).padStart(6, '0')}.png`);
        fs.copyFileSync(item.file, dest);
        samples.push(dest);
      }
      closeChrome();
      console.error(`✗ render-guard: 帧 ${lost.frame}（worker ${lost.worker}）检测到 WebGL 上下文丢失（${lost.name}）`);
      console.error(`  ${GL_LOST_HELP}`);
      if (samples.length) console.error(`  样张：${samples.join(', ')}`);
      rmrf(tmp);
      return EXIT.gate;
    }

    // 抓到的帧再过一遍空帧门禁
    const metaPath = path.join(tmp, 'meta.txt');
    const list = path.join(tmp, 'frames.txt');
    fs.writeFileSync(list, ['ffconcat version 1.0', ...frames.map((f) => `file '${f.file}'`)].join('\n') + '\n');
    run('ffmpeg', ['-hide_banner', '-nostats', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', list,
      '-vf', `blackframe=amount=1:threshold=${opts.blackPixelThreshold},entropy,metadata=mode=print:file=${metaPath}`,
      '-f', 'null', '-'], { stdio: ['ignore', 'ignore', 'pipe'] });
    const parsed = parseFrameMetadata(fs.readFileSync(metaPath, 'utf8'))
      .map((f) => ({ ...f, name: frames[f.index]?.file ?? null }));
    const verdict = summarizeFrames(parsed, {
      thresholds: {
        maxBlackPercent: opts.maxBlackPercent,
        minEntropy: opts.minEntropy,
        minBlankSeconds: opts.minBlankSeconds,
        maxBlankRatio: opts.maxBlankRatio,
      },
      fps: opts.fps,
    });
    if (!verdict.ok) {
      fs.mkdirSync(sampleDir, { recursive: true });
      const samples = [];
      for (const f of verdict.failures.slice(0, opts.saveSamples)) {
        const src = frames.find((x) => x.frame === f.frame && (f.worker === null || x.worker === f.worker))?.file;
        if (!src) continue;
        const dest = path.join(sampleDir, `frame-${String(f.frame).padStart(6, '0')}.png`);
        fs.copyFileSync(src, dest);
        samples.push(dest);
      }
      closeChrome();
      console.error(`✗ render-guard: ${verdict.failures.length}/${verdict.checked} 帧为空帧/异常帧`);
      verdict.failures.slice(0, 20).forEach((f, i) => console.error(formatFailure(f, samples[i])));
      rmrf(tmp);
      return EXIT.gate;
    }

    if (outDir) {
      fs.mkdirSync(path.dirname(outDir), { recursive: true });
      fs.renameSync(framesDir, outDir);
    }
    closeChrome();
    rmrf(tmp);
    console.log(`✓ render-guard: 抓到 ${frames.length} 帧，上下文与空帧门禁全部通过${outDir ? ` → ${outDir}` : ''}`);
    return EXIT.pass;
  } catch (e) {
    closeChrome();
    rmrf(tmp);
    console.error(`render-guard: ${String(e.message ?? e).split('\n')[0]}`);
    return EXIT.usage;
  }
}

// ======================================================================
// 6. render：包一层渲染命令，门禁过了才落盘
// ======================================================================

function render(opts) {
  if (!opts.out || opts.rest.length === 0) {
    console.error('render-guard: render 需要 --out <文件> 和 -- <渲染命令...>');
    return EXIT.usage;
  }
  const out = path.resolve(opts.out);
  const ext = path.extname(out) || '.mp4';
  const tmpOut = path.join(path.dirname(out), `.${path.basename(out, ext)}.guard-${process.pid}${ext}`);
  const tmp = tmpDir('render');
  const metaPath = path.join(tmp, 'meta.txt');
  const thresholds = {
    maxBlackPercent: opts.maxBlackPercent,
    minEntropy: opts.minEntropy,
    blackPixelThreshold: opts.blackPixelThreshold,
    minBlankSeconds: opts.minBlankSeconds,
    maxBlankRatio: opts.maxBlankRatio,
  };
  const fps = probeFps(tmpOut, opts.fps);
  const cleanup = () => {
    for (const p of [tmpOut, tmp]) { try { rmrf(p); } catch {} }
  };
  const onSignal = (sig) => { cleanup(); process.exit(128 + (sig === 'SIGINT' ? 2 : 15)); };
  process.on('SIGINT', onSignal);
  process.on('SIGTERM', onSignal);

  const [cmd, ...args] = opts.rest;
  const r = spawnSync(cmd, [...args, tmpOut], { stdio: 'inherit' });
  const rc = r.status ?? 1;
  if (rc !== 0) {
    cleanup();
    process.off('SIGINT', onSignal); process.off('SIGTERM', onSignal);
    console.error(`render-guard: 渲染命令退出码 ${rc}，未产出 ${out}`);
    return rc;
  }

  let frames;
  try {
    frames = mediaFrames(tmpOut, { sampleEvery: opts.sampleEvery, thresholds, metaPath, tmp });
  } catch (e) {
    cleanup();
    process.off('SIGINT', onSignal); process.off('SIGTERM', onSignal);
    console.error(`render-guard: 门禁读取产物失败: ${String(e.stderr || e.message).split('\n')[0]}`);
    return EXIT.usage;
  }
  const result = summarizeFrames(frames, { thresholds, sampleEvery: opts.sampleEvery, fps });
  if (!result.ok) {
    const sampleDir = path.resolve(opts.sampleDir ?? `${out}-guard-samples`);
    const samples = saveSamples(result.failures, { input: tmpOut, isDir: false, sampleDir, saveSamples: opts.saveSamples, tmp });
    cleanup();
    process.off('SIGINT', onSignal); process.off('SIGTERM', onSignal);
    console.error(`✗ render-guard: 命中 ${result.failures.length} 项（共 ${result.checked} 帧，空帧 ${result.blanks.length} 帧），已丢弃半成品 ${path.basename(tmpOut)}`);
    result.failures.slice(0, 20).forEach((f, i) => console.error(formatFailure(f, samples[i])));
    console.error(`  建议：加 --gl=swiftshader（等价 LEMO_ANGLE=swiftshader）重渲；若页面用了 WebGL，先确认上下文没有丢失。`);
    return EXIT.gate;
  }
  fs.mkdirSync(path.dirname(out), { recursive: true });
  fs.renameSync(tmpOut, out);
  rmrf(tmp);
  process.off('SIGINT', onSignal); process.off('SIGTERM', onSignal);
  console.log(`✓ render-guard: ${result.checked} 帧通过 → ${out}`);
  return EXIT.pass;
}

// ======================================================================
// 7. main
// ======================================================================

export async function main(argv = process.argv.slice(2)) {
  const opts = parseArgs(argv);
  if (!opts.cmd || opts.cmd === '--help' || opts.cmd === '-h') {
    console.log(usage());
    return EXIT.pass;
  }
  if (opts.cmd === 'check') return check(opts);
  if (opts.cmd === 'render') return render(opts);
  if (opts.cmd === 'capture') return capture(opts);
  console.error(`render-guard: 未知子命令 ${opts.cmd}`);
  console.log(usage());
  return EXIT.usage;
}

const invokedDirectly = process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));
if (invokedDirectly) {
  main().then((code) => process.exit(code)).catch((e) => {
    console.error(`render-guard: ${e.stack ?? e.message}`);
    process.exit(EXIT.usage);
  });
}