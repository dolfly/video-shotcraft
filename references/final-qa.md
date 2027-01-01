# final-qa — 成片出片 QC 三件（接缝门 + 解码帧体检 + AAC 真峰重试）

把 Leonxlnx/cinetic（MIT）`stage.py` / `graphic.py` / `review.py` 里的三处量化门
抄进 video-shotcraft，整包不装、零新依赖（Python 标准库 + ffmpeg/ffprobe）。
实现见 `assets/scripts/final-qa.py`，回归见 `assets/scripts/test_final_qa.py`。

## 为什么只抄这三件

Cinetic v3.1 已经是和 video-shotcraft 同一格的可用渲染器（numpy 算帧 + 裸流 rgb24 +
两遍 loudnorm）。但整包 37 文件 / 0.97 MB、且带一套 skia 排印栈要长期维护，暂不装。
三件里只取对「精修定稿」有增量的量化门：它们不依赖 skia/cv2，纯 stdlib + ffmpeg 即可落地。

## 三件

### 1. 两级接缝门（`seam` 子命令）

- **几何级 `handoff(outgoing, incoming)`**：编码前判定切点两侧同一批 landmark 的落点漂移，
  返回 `rms_px` / `max_px` / `point`。对应最终终检 A3「切点误差 ≤3 帧」的量化版本——
  把「肉眼看过」变成「切点处要素跳了多少像素」的硬数字。源 `stage.py:272`。
- **像素级 `seam(before, after, ...)`**：编码前比对两帧同一瞬间的渲染态，逐像素取最大
  通道差，返回 `max` / `mean` / `changed` / `fraction` / `bounds`。支持 `region` 裁剪与
  `tolerance` 容差。源 `graphic.py:88`（源用 skia 出 proof PNG，这里裁掉，只保留数值）。

两级组合：几何级在「还没渲染」时用投影坐标拦「跳一下」；像素级在「渲染后、编码前」用
解码帧拦硬切接缝 / 转场穿帮。

### 2. 解码帧体检（`inspect` 子命令）

- `cadence(src, fps)`：ffprobe 读 packet pts_time，列出间隔偏离 `1/fps` 超过 0.15 的帧，
  抓「定帧率导出却出现不规则时间戳」或丢帧/重复帧。源 `review.py:20`。
- `local_flash(prior, prev, cur)`：把整片解码成 96×54 灰阶流，逐三帧找「前后一致、中间
  突兀」的 4×4 小块，抓小面积单元闪帧（整帧均值里看不见的）。源 `review.py:171`。
- `reading(segments, fps)`：读词时长——词数 >1 且可见秒数 < 词数/4.5 的文本段判超速。
  对应最终终检 Q「可读时长」。源 `review.py` `script_windows`。

### 3. `finish` 的 AAC 真峰重试（`finish` 子命令）

两遍 loudnorm（测量遍 + `linear=true` 应用遍）归一 → AAC 编码（视频 `-c:v copy`）→
**解码回测** `ebur128=peak=true` 真峰 → 超标就整体降增益、**从源音频重编**（绝不转码
上一次 AAC，避免二次削波），最多 4 次。返回 `true_peak_dbtp` / `trim_db` / `attempts`。
源 `stage.py:1299`。

我们此前只做 loudnorm、没有「编完解码回测」，这一件补上「真峰超标从未压缩 PCM 重压」的闭环。

## 用法（仓库根）

```bash
# 接缝门：比对切点前后两帧
python3 assets/scripts/final-qa.py seam --video out.mp4 --before-at 1.000 --after-at 1.033 --width 96 --height 54

# 解码帧体检（命中闪帧/不规则时间戳时退出码 1）
python3 assets/scripts/final-qa.py inspect out.mp4 --fps 30

# AAC 真峰重试
python3 assets/scripts/final-qa.py finish --picture video.mp4 --audio mix.wav --out out.mp4 --max-peak -1.0
```

## 测试

```bash
python3 -m unittest discover -s assets/scripts -p 'test_final_qa.py' -v
```

24 个用例：handoff/seam/local_flash/reading 的纯逻辑边界 + ffmpeg 集成（干净视频零误报、
注入白块帧抓闪帧、finish 不超标一次过 / 超标降增益重压 / 落盘护栏）。媒体用例在无
ffmpeg/ffprobe 时自动跳过。

## 边界与已知限制

- `seam` 纯 Python 逐像素，全分辨率 RGB 帧偏慢；出片门建议用 `--width/--height` 缩小或
  `--region` 裁剪到接缝区。
- `local_flash` 与源一致按 4×4 小块判，小片漏报是已知下限（DO-697 实测 36×36 px 漏报、
  44×44 px 命中）。
- `finish` 只做电平归一与真峰回测，不改变混音本身的动态结构；`max_peak` 下限 -20 dBTP。
