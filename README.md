# video-compress

[![CI](https://github.com/chengww5217/video-compress/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/chengww5217/video-compress/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.15-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

基于 ffmpeg 的批量视频压缩工具。目标：**视觉无损**前提下尽可能压缩体积，压缩校验通过后才删除原文件，并通过元数据标记与码率阈值防止重复压缩。

**边界：只换编码，不动画面**——不裁黑边、不缩放、不主动改帧率、不修片源；VFR 片源按主帧率做 CFR，默认最多丢弃 5% 的高帧（可配置为 0）。唯一画面级改动是位深提到 10-bit 和必要时的色度降级，详情见 [架构说明](docs/architecture.md#边界只换编码不动画面)。

## 快速开始

```powershell
# 1. 先预览（不做任何修改，显示哪些会被压缩/跳过）
python -m vcompress D:\videos --dry-run

# 2. 正式压缩整个目录（递归），默认保留原文件、产出 a.av1.mkv 这类副本
python -m vcompress D:\videos

# 3. 压缩校验通过后删除原文件
python -m vcompress D:\videos --delete-original
```

也可以装成命令用：

```bash
uv tool install .         # 或 uv tool install ".[recycle]"
# 没有 uv 时：pip install .  /  pip install ".[recycle]"
vcompress ~/videos --dry-run
```

> 环境要求（Python ≥ 3.11 + ffmpeg，建议带 libvmaf）、安装 ffmpeg、完整命令行参数与退出码见 [使用指南](docs/usage.md)。

## 常用参数速览

| 参数 | 作用 |
|---|---|
| `--dry-run` | 只预览，不改任何文件 |
| `-o, --output 目录` | 输出到指定目录（默认源文件所在目录） |
| `--delete-original` | 压缩校验通过后删除原文件（默认保留） |
| `--keep` | 明确保留原文件（默认行为） |
| `--encoder x265` | 换编码器（播放兼容性更好，体积略大） |
| `--remux` | 重封装模式：「不用再压」的文件不做检测，一律按配置的编码器重编视频轨、关键帧间隔收紧到 5s 以内（画质按 `[remux] target_vmaf`（默认 VMAF 95）控制、体积允许小涨，达不到就不动），详见[使用指南](docs/usage.md#重封装模式---remux) |
| `--workers N` | 并发处理多个文件 |
| `--sort 方式` | 处理顺序（默认按路径名）：`name-desc` 反序、`size`/`size-desc` 按体积、`mtime`/`mtime-desc` 按修改时间、`none` 按传入顺序 |
| `--recycle` | 删除原文件时进回收站 |
| `--force` | 忽略缓存重新处理 |

## 配置

所有默认值内置在代码里，`config.toml` 只是覆盖层。写错键名或取值越界会直接报错并指出问题。详见 [配置说明](docs/configuration.md)。

主要旋钮：

- **`[encode].encoder`**：`av1`（默认，体积最小）/ `x265`（兼容性更好）
- **`[adaptive].target_vmaf`**（默认 95）：视觉无损基准，降到 92~93 体积更小
- **`[adaptive].enabled`**：自适应 CRF 搜索（默认开），关闭则用固定 CRF
- **`[adaptive].pilot_check`**：可选，编码前用抽检窗口预演选中的 CRF；不过就降 CRF 或跳过，避免几小时后才发现某段画质崩了。默认关，开启后每个文件多花 5 段 × 20s 的样本编码
- **`[remux]`**：`--remux` 重封装模式的旋钮——重编后的关键帧间隔上限（默认 5s）、画质闸门（默认 VMAF 95，想留代际余量可调到 98）、允许体积涨幅（默认 10%）
- **`[run].delete_original`**：默认 `false`（保留原文件），设 `true` 则默认删除原文件
- **`[run].shutdown_when_done`**：默认 `false`；设 `true` 则所有任务结束后自动关机。压缩过程中改也生效（结束时才重读配置），关机前会自动写回 `false`，属于一次性开关。详见 [完成后自动关机](docs/configuration.md#完成后自动关机-shutdown_when_done)

## 设计要点

- 自适应 CRF 搜索：多段抽样 + VMAF 二分，0.25 级粒度，取最差段成绩；搜索的取样窗口嵌在校验抽检的窗口里，两边量的是同一段画面
- 校验链：时长 / 分辨率 / 流数量 / 体积 / 色彩与 HDR / 解码 / VMAF 抽检，任何一项不过都保留原文件。顺序按代价从便宜到贵——元数据就能下的结论不会先花十几分钟解码。解码校验以源文件为基线，片源自带的坏帧不算产物的错；量不出 VMAF 也算不过（除非整个 ffmpeg 构建都没有 libvmaf）
- 防重复压缩三道保险：元数据标记 + 每像素码率粗筛 + 收益门槛。BPP 低只说明源码率低，默认先做 1 段 × 4s 的短样本预检，确认没收益才跳过，不直接判死。「压出来反而更大」的片源会被记成不必重试，下次直接跳过，不再白烧几小时
- 日志中文、控制台带颜色高亮重点，文件日志每次启动打一条 `==== 启动程序 ====` 分隔线，详见 [日志与记录](docs/usage.md#日志与记录)
- 压缩慢是设计取向：默认极限压缩档（preset 2/placebo），一部电影可能需要数小时

详见 [架构与工作原理](docs/architecture.md)。

## 开发

环境和依赖由 [uv](https://docs.astral.sh/uv/) 管理，仓库提交了 `uv.lock`：

```bash
uv sync                                             # 安装项目与开发依赖
uv run ruff check .                                 # lint
uv run python -m unittest discover -s tests -v      # 单元 + 集成测试
```

CI 会在 push / PR 时跑 lint 和 Python 3.11 / 3.15 的测试。详见 [开发与测试](docs/development.md)。

## 文档导航

| 文档 | 内容 |
|---|---|
| [docs/usage.md](docs/usage.md) | 环境要求、安装 ffmpeg、快速开始、命令行参数、输出命名、日志与记录 |
| [docs/configuration.md](docs/configuration.md) | config.toml 全量配置说明 |
| [docs/architecture.md](docs/architecture.md) | 边界、工作流程、自适应搜索与校验原理、项目结构 |
| [docs/development.md](docs/development.md) | 开发与测试 |
| [docs/limitations.md](docs/limitations.md) | 已知限制与常见问题 |

## 项目结构

```
video-compress/
├── .github/workflows/   # CI：lint + 测试
├── config.toml          # 配置覆盖层（可选，默认值在 config.py 里）
├── pyproject.toml       # 打包、入口、ruff 与 uv 配置
├── uv.lock              # 依赖锁定
├── vcompress/           # 源码（入口、CLI、配置、流水线、编码、校验等）
├── tests/               # unittest 测试（含真实 ffmpeg 端到端）
└── docs/                # 文档
```

模块结构与依赖关系见 [开发与测试](docs/development.md) 和 [项目结构](docs/architecture.md#项目结构)。
