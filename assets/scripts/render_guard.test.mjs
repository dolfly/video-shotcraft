// render-guard 的纯函数回归（node 侧）。
// 由仓库根的 `npm test`（vitest）执行；不碰 ffmpeg / Chrome，
// 需要真实产物与浏览器的端到端用例在 test_render_guard.py。
import { describe, it, expect } from 'vitest';
import {
  DEFAULT_THRESHOLDS,
  classifyFrame,
  parseArgs,
  parseFrameMetadata,
  parseFrameName,
  summarizeFrames,
  isSoftwareGL,
} from './render-guard.mjs';

describe('parseFrameName', () => {
  it('识别常见渲染器命名', () => {
    expect(parseFrameName('w3-000123.png')).toEqual({ worker: 3, frame: 123 });
    expect(parseFrameName('worker2_000123.png')).toEqual({ worker: 2, frame: 123 });
    expect(parseFrameName('seg_1_000045.png')).toEqual({ worker: 1, frame: 45 });
    expect(parseFrameName('frame-000123.png')).toEqual({ worker: null, frame: 123 });
    expect(parseFrameName('000123.png')).toEqual({ worker: null, frame: 123 });
    expect(parseFrameName('/tmp/out/w0-000007.png')).toEqual({ worker: 0, frame: 7 });
  });

  it('没有数字时 frame 为 null', () => {
    expect(parseFrameName('cover.png')).toEqual({ worker: null, frame: null });
  });
});

describe('classifyFrame', () => {
  it('纯黑帧命中 black', () => {
    const v = classifyFrame({ 'lavfi.blackframe.pblack': '100', 'lavfi.entropy.normalized_entropy.normal.Y': '0' });
    expect(v.ok).toBe(false);
    expect(v.reasons.map((r) => r.code)).toContain('black');
  });

  it('全同色帧命中 low-entropy', () => {
    const v = classifyFrame({ 'lavfi.entropy.normalized_entropy.normal.Y': '0.0000' });
    expect(v.ok).toBe(false);
    expect(v.reasons.map((r) => r.code)).toContain('low-entropy');
  });

  it('正常帧通过', () => {
    const v = classifyFrame({
      'lavfi.blackframe.pblack': '0',
      'lavfi.entropy.normalized_entropy.normal.Y': '0.5141',
    });
    expect(v.ok).toBe(true);
    expect(v.reasons).toEqual([]);
  });

  it('缺指标时按通过处理（不做无依据判定）', () => {
    expect(classifyFrame({}).ok).toBe(true);
  });

  it('阈值可覆盖', () => {
    const v = classifyFrame(
      { 'lavfi.blackframe.pblack': '50', 'lavfi.entropy.normalized_entropy.normal.Y': '0.4' },
      { maxBlackPercent: 40 },
    );
    expect(v.ok).toBe(false);
  });
});

describe('summarizeFrames', () => {
  const blank = { 'lavfi.entropy.normalized_entropy.normal.Y': '0' };
  const ok = { 'lavfi.entropy.normalized_entropy.normal.Y': '0.5' };

  it('连续空白达到时长阈值 → 失败并给出帧号/worker', () => {
    const frames = [
      { index: 0, name: 'w0-000000.png', metrics: ok },
      { index: 1, name: 'w0-000001.png', metrics: blank },
      { index: 2, name: 'w0-000002.png', metrics: blank },
      { index: 3, name: 'w0-000003.png', metrics: blank },
    ];
    const r = summarizeFrames(frames, { fps: 30, thresholds: { minBlankSeconds: 0.05 } });
    expect(r.ok).toBe(false);
    expect(r.failures[0].kind).toBe('blank-run');
    expect(r.failures[0].frame).toBe(1);
    expect(r.failures[0].worker).toBe(0);
  });

  it('入场淡入那样的短空白不算失败（正片里 15 帧淡入）', () => {
    const frames = Array.from({ length: 1085 }, (_, i) => ({ index: i, metrics: i < 15 ? blank : ok }));
    const r = summarizeFrames(frames, { fps: 30, thresholds: { minBlankSeconds: 1 } });
    expect(r.ok).toBe(true);
    expect(r.blankRatio).toBeLessThan(0.5);
  });

  it('整片空白 → 空帧占比失败', () => {
    const frames = Array.from({ length: 10 }, (_, i) => ({ index: i, metrics: blank }));
    const r = summarizeFrames(frames, { fps: 10, thresholds: { minBlankSeconds: 10 } });
    expect(r.ok).toBe(false);
    expect(r.failures.some((f) => f.kind === 'blank-ratio')).toBe(true);
  });

  it('正常帧全通过', () => {
    const r = summarizeFrames([{ index: 0, metrics: ok }]);
    expect(r.ok).toBe(true);
    expect(r.failures).toEqual([]);
  });

  it('抽样时帧号按 sampleEvery 还原', () => {
    const frames = [
      { index: 0, metrics: ok },
      { index: 1, metrics: blank },
    ];
    const r = summarizeFrames(frames, { sampleEvery: 30, fps: 30, thresholds: { minBlankSeconds: 0.5 } });
    expect(r.failures[0].frame).toBe(30);
  });
});

describe('parseFrameMetadata', () => {
  it('解析 ffmpeg metadata=print 输出', () => {
    const text = [
      'frame:0    pts:0       pts_time:0',
      'lavfi.blackframe.pblack=0',
      'lavfi.entropy.normalized_entropy.normal.Y=0.514099',
      'frame:1    pts:1024    pts_time:0.1',
      'lavfi.entropy.normalized_entropy.normal.Y=0.514572',
      '',
    ].join('\n');
    const frames = parseFrameMetadata(text);
    expect(frames).toHaveLength(2);
    expect(frames[0].index).toBe(0);
    expect(frames[0].metrics['lavfi.blackframe.pblack']).toBe('0');
    expect(frames[1].metrics['lavfi.entropy.normalized_entropy.normal.Y']).toBe('0.514572');
  });
});

describe('isSoftwareGL', () => {
  it('识别软件渲染器', () => {
    expect(isSoftwareGL('ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero)))')).toBe(true);
    expect(isSoftwareGL('llvmpipe (LLVM 15.0.0, 256 bits)')).toBe(true);
    expect(isSoftwareGL('Apple M2 Metal')).toBe(false);
    expect(isSoftwareGL(null)).toBe(false);
  });
});

describe('parseArgs', () => {
  it('check 子命令', () => {
    const o = parseArgs(['check', 'out/a.mp4', '--max-black-percent', '90', '--json']);
    expect(o.cmd).toBe('check');
    expect(o.input).toBe('out/a.mp4');
    expect(o.maxBlackPercent).toBe(90);
    expect(o.json).toBe(true);
  });

  it('render 子命令把 -- 之后原样放进 rest', () => {
    const o = parseArgs(['render', '--out', 'out/a.mp4', '--', 'npx', 'remotion', 'render', 'src/index.ts', 'AiflPromo']);
    expect(o.out).toBe('out/a.mp4');
    expect(o.rest).toEqual(['npx', 'remotion', 'render', 'src/index.ts', 'AiflPromo']);
  });

  it('默认阈值来自 DEFAULT_THRESHOLDS', () => {
    const o = parseArgs(['check', 'x.mp4']);
    expect(o.maxBlackPercent).toBe(DEFAULT_THRESHOLDS.maxBlackPercent);
    expect(o.minEntropy).toBe(DEFAULT_THRESHOLDS.minEntropy);
    expect(o.sampleEvery).toBe(1);
  });
});