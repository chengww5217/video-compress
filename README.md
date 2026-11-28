# video-compress

[![CI](https://github.com/chengww5217/video-compress/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/chengww5217/video-compress/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.15-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

批量视频压缩工具：以**视觉无损**为目标，用 VMAF 和完整校验链确认产物合格，默认只生成副本，校验通过后才按需删除原片。

- **默认不删原片**：不加 `--delete-original` 只产出 `a.av1.mkv` 这类副本
- **不合格不交付**：时长、流、体积、色彩、解码、VMAF 任一项不过就保留原片
- **中断安全**：Ctrl+C 会清理临时文件并停止后续任务，原片不受影响
- **防重复压缩**：元数据标记 + 结果缓存，重复运行会直接跳过

## 快速开始

### 1. 准备 Python 和 ffmpeg

- Python ≥ 3.11
- `ffmpeg`、`ffprobe` 在 `PATH` 中
- ffmpeg 需含 `libsvtav1`（默认 AV1）或 `libx265`；**强烈建议带 `libvmaf`**，否则画质闸门和自适应搜索会退化

```bash
ffmpeg -version
ffmpeg -hide_banner -encoders | grep -E "libsvtav1|libx265"
ffmpeg -hide_banner -filters | grep libvmaf   # 有输出最好；没有也能跑
```

Windows PowerShell 用 `findstr` 代替 `grep`。ffmpeg 的安装方式（Windows full 构建、macOS `brew`、Linux 包管理器）见[使用指南](docs/usage.md#安装-ffmpeg)。

### 2. 安装 vcompress

```bash
git clone https://github.com/chengww5217/video-compress.git
cd video-compress
uv tool install ".[recycle]"   # 不需要回收站：uv tool install .
# 没有 uv：pip install ".[recycle]"
```

安装后 `vcompress` 应在 `PATH` 中；提示找不到命令时执行 `uv tool update-shell` 并重开终端。只想从源码运行：`uv sync` 后用 `uv run vcompress ...`（也可以 `uv run python -m vcompress ...`）。

### 3. 先拿一个小目录预览

```bash
vcompress ~/videos/sample --dry-run
```

`--dry-run` 只探测并打印计划，不改任何文件。Windows 把路径换成 `D:\videos\sample`。

### 4. 正式压缩（默认保留原片）

```bash
vcompress ~/videos/sample
```

默认输出到源文件旁边：`a.mp4` → `a.av1.mkv`，原文件保留。第一次建议先用小目录确认速度和效果。

### 5. 需要时删除原片

如果打算压缩后直接删原片，就一开始带参数跑整个目录。**删除要在这次运行前定好**：

```bash
vcompress ~/videos --delete-original            # 校验通过后删除原片
vcompress ~/videos --delete-original --recycle  # 删进回收站
```

删除只发生在对应产物通过全部校验之后；失败、跳过、中断都不会删。已经用保留模式跑过的文件会命中缓存直接跳过，**不会补删原片**；要么手动核对后清理，要么加 `--force` 重跑（会重新编码）。

## 常用命令

| 我想…… | 命令 |
|---|---|
| 处理单个或多个文件 | `vcompress a.mkv b.mp4` |
| 输出到另一个目录（目录需已存在） | `vcompress ~/videos -o /mnt/backup/videos` |
| 优先播放兼容性，改用 x265 | `vcompress ~/videos --encoder x265` |
| 多文件并发 | `vcompress ~/videos --workers 2` |
| 修老片快进/拖进度条卡顿 | `vcompress ~/videos --remux --dry-run`，确认后再去掉 `--dry-run` |
| 不处理子目录 | `vcompress ~/videos --no-recursive` |
| 忽略缓存重新处理 | `vcompress ~/videos --force` |
| 查看全部参数 | `vcompress --help` |

## 跑起来会发生什么

1. 启动时自检 ffmpeg 能力。选定的编码器不存在会直接退出，不动任何文件。
2. 扫描文件，跳过已压缩、码率已经很低、交错源等不该再压的片源，并在日志里说明原因。
3. 对每个文件：探测 → 自适应搜索 CRF → 编码 → 校验。校验不过就保留原片。
4. 产物落地、按需删除原片，写入 `results.jsonl`，最后打印汇总（节省空间、失败数、耗时）。

压缩是慢工：默认极限压缩档（preset 2 / placebo），自适应搜索和 VMAF 校验也要时间，一部电影跑几小时是正常的。先用小目录试，或先用 `--workers` 并行处理多个文件。

## 输出、日志与续跑

- 输出名带编码器后缀：`a.mp4` → `a.av1.mkv`（x265 时是 `a.x265.mkv`），不会覆盖已有文件；重名时自动退让为 `a.av1-2.mkv`
- 默认保留原文件；`--delete-original` 才会在校验通过后删除，`--recycle` 改为进回收站
- 临时文件在源文件旁边，抽样片段在 `logs/tmp`，正常结束或 Ctrl+C 后都会清理
- 默认保留原片，目标盘要同时容纳原片和副本；4K 抽样临时文件可能上 GB，压之前给 `logs/tmp` 所在盘留够空间
- 日志和 `results.jsonl` 默认写在 `logs/`：源码运行时在仓库目录；安装成命令后默认在当前工作目录，想固定位置就用 `--config` 指向固定的 `config.toml`
- 中断后直接重跑即可，已完成的文件命中缓存跳过；确实要重压加 `--force`
- 文件名、日志和缓存的具体规则见[使用指南](docs/usage.md#输出命名与覆盖保护)

## 配置

所有默认值内置在代码里，配置文件只是覆盖层，写错键名或取值越界会直接报错。源码运行时自动读取仓库根目录的 `config.toml`；安装成命令后用 `--config 路径` 指定。

```toml
[encode]
encoder = "av1"        # x265 兼容性更好，体积略大

[adaptive]
target_vmaf = 95.0     # 想再小一点可以降到 92~93

[run]
delete_original = false
shutdown_when_done = false
```

全部配置项见[配置说明](docs/configuration.md)。

## 常见问题

**没有 libvmaf 能用吗？**
能，但会退化成固定 CRF，少一道画质抽检，不建议。安装带 libvmaf 的 ffmpeg 后再用。

**会不会误删原片？**
默认不会。只有显式加 `--delete-original`，且该文件的产物通过全部校验后才删除；失败、跳过、中断都不动原片。

**压出来反而更大怎么办？**
正常压缩默认要求至少省 15%，达不到会跳过并记录原因，不产出更大的文件。`--remux` 是例外，它允许为了修快进最多涨 10%，但同样有画质闸门。

**和 HandBrake 这类转码器有什么区别？**
这里做的是批量、可校验、可续跑的流水线：自适应搜 CRF、逐项校验、失败保留原片、不覆盖已有文件，适合挂着跑一晚上，而不是手动调一部片子。

**只换编码，会改画面吗？**
不裁黑边、不缩放、不主动改帧率、不修片源。VFR 片源按主帧率做 CFR，默认最多丢弃 5% 的高帧；唯一画面级改动是位深提到 10-bit 和必要时的色度降级。详见[架构说明](docs/architecture.md#边界只换编码不动画面)。

## 设计要点

- 自适应 CRF 搜索：多段抽样 + VMAF 二分，取最差段成绩
- 校验链按代价从低到高：元数据、体积、色彩、解码、VMAF；任何一项不过都保留原片
- 防重复压缩：元数据标记 + BPP 预筛 + 收益门槛
- 中文日志，控制台高亮重点，`results.jsonl` 记录画质和失败原因

详见[架构与工作原理](docs/architecture.md)。

## 开发

环境和依赖由 [uv](https://docs.astral.sh/uv/) 管理，仓库提交了 `uv.lock`：

```bash
uv sync                                             # 安装项目与开发依赖
uv run ruff check .                                 # lint
uv run python -m unittest discover -s tests -v      # 单元 + 集成测试
```

CI 会在 push / PR 时跑 lint 和 Python 3.11 / 3.15 的测试。详见[开发与测试](docs/development.md)与 [CONTRIBUTING.md](CONTRIBUTING.md)。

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
