# DO-905 final-qa 三件 — TO 独立验收测试

对照卡面两条验收标准，由 TO 独立设计执行的交叉验证（与开发自测 `assets/scripts/test_final_qa.py`
不复用用例与素材）。用例文件：`assets/scripts/test_final_qa_acceptance.py`（11 例，零新依赖）。

## 验收标准 ↔ 用例对照

| 验收标准 | 用例 | 结果 |
| --- | --- | --- |
| 1. 现有成片过一次门，能抓出至少 1 处接缝或闪帧 | `SeamCliTests`（3 例）+ `InspectCliTests`（4 例） | 通过 |
| 2. AAC 编码后峰值不再超标（附前后峰值数字） | `FinishCliTests`（3 例） | 通过 |
| （机制正确性）几何接缝门数值 | `HandoffTests`（1 例，期望值独立计算） | 通过 |

## 与开发自测的差异（交叉验证刻意换的视角）

1. **走真实 CLI**（`python3 assets/scripts/final-qa.py ...`），覆盖 argparse / JSON 输出 / 退出码
   契约；开发自测只调函数。
2. **素材不同**：硬切接缝视频（前 1s 黑 / 后 1s 白）、亮底暗块闪帧（开发用灰底白块）且打在
   帧 30（开发用帧 15）、抽帧 VFR 制造不规则时间戳、削波热音源（+18dB 正弦写 s16）。
3. **开发未覆盖的路径**：
   - `seam --video` 抽帧路径（开发只测原始字节入参）；
   - `finish` 的 `audio=None` 分支（用 picture 自带音轨），并断言视频轨流复制、帧数不变；
   - cadence 正向用例（开发只测干净流）。
4. **前后峰值数字独立复测**：「前」取自按旧行为（loudnorm→AAC，无解码回测）的产物，
   「后」取 finish 输出，且两边都用测试自带的 ebur128 解析复测，不采信实现自报值。

## 实测证据（本机 ffmpeg 9.1 / python 3.10）

- **标准 1**：
  - 硬切门：`seam --video cut.mp4 --before-at 0.950 --after-at 1.000` →
    `changed=5184, fraction=1.0, bounds=[0,0,96,54], max=255`（整帧命中）；同场景负面对照
    `fraction<0.05`；`--region 32,11,64,43 --tolerance 10` → `changed=1024`（=区域面积）。
  - 闪帧门：亮底 8×8 暗块打在帧 30 → `inspect` 退出码 1，`local_flashes_xy` 命中帧 30；
    干净视频退出码 0、零误报。
  - cadence 正向：抽掉帧 10 保留原始 pts → 退出码 1，`irregular_timestamps` 命中帧 10 附近。
  - 读词时长：6 词/1s 段被判超速（需 1.33s），2 词/2s 段不判；只报告、不抬退出码。
- **标准 2**：削波热音源，旧行为（loudnorm→AAC）产物实测 **-13.8 dBTP**；
  `finish --max-peak -18` → **-18.2 dBTP**，`attempts=2`，`trim=-4.45 dB`（首编 -13.8 超 -18，
  自动降增益从源重编一次即达标）。温和音源默认参数一次过（`attempts=1, trim=0`），
  证明重试只在需要时发生。
- 全套回归：`python3 -m unittest discover -s assets/scripts -p 'test_*.py'` →
  59 例 OK（开发 48 + 本文件 11），1 例 Chrome 依赖跳过。

## 发现的问题

- **阻断**：无。
- **一般**：无。
- **建议**：
  1. `pr-checks.yml` 未把 `test_final_qa*.py` 接入任何 CI job（现有 python job 只跑
     `test_sfx_source.py` / `test_render_guard.py`），三件回归目前只能靠本地跑；建议补一个 job。
  2. `seam --video` 的取帧语义是「pts ≥ 目标时刻的首帧」，文档示例的「切点前瞬间 0.967」
     实际取到的是切点后帧（帧 30）；建议在 `references/final-qa.md` 注明按帧号/间隔选取时刻。
  3. `inspect` 输出 JSON 里 `local_flashes_xy` 的键经 JSON 序列化为字符串（函数内是 int），
     CLI 消费方需自行转回；建议在设计文档里点明。

## 边界声明

- 卡面标准 1 的「现有成片」：仓库无已提交的成片 mp4，本次以合成素材（硬切 / 注入闪帧 /
  抽帧）验收，开发自测亦同口径；真实成片过门建议放到 rd_verify 线上回归补跑。
- 媒体用例在无 ffmpeg/ffprobe 的环境自动跳过。

## 重跑方法

```bash
python3 -m unittest discover -s assets/scripts -p 'test_final_qa_acceptance.py' -v
```
