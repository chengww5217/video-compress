# video-compress

[![CI](https://github.com/chengww5217/video-compress/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/chengww5217/video-compress/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.15-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

批量视频压缩工具：以**视觉无损**为目标，用 VMAF 和完整校验链确认产物合格，默认只生成副本，校验通过后才按需删除原片。

## 安装

需要 Python ≥ 3.11，以及带 `libsvtav1`（默认）或 `libx265` 的 `ffmpeg`/`ffprobe`；**强烈建议带 `libvmaf`**，否则画质闸门和自适应搜索会退化。ffmpeg 的安装与自检见[使用指南](docs/usage.md#安装-ffmpeg)。

```bash
git clone https://github.com/chengww5217/video-compress.git
cd video-compress
uv tool install ".[recycle]"   # 不需要回收站：uv tool install .
# 没有 uv：pip install ".[recycle]"
```

提示找不到 `vcompress` 时执行 `uv tool update-shell` 并重开终端。

不想全局安装：在仓库目录执行 `uv sync`，之后把示例里的 `vcompress` 换成 `uv run vcompress` 即可。`uv run` 使用仓库内的 `.venv`，不会装到全局，改源码立即生效。

## 使用

```bash
# 预览：只探测并打印计划，不改任何文件
vcompress ~/videos/sample --dry-run

# 压缩：默认保留原片，产物形如 a.av1.mkv
vcompress ~/videos/sample

# 校验通过后删除原片；不想直接删就加 --recycle 进回收站
vcompress ~/videos --delete-original
vcompress ~/videos --delete-original --recycle
```

默认输出到源文件旁边并保留原片；只有显式加 `--delete-original`，且该文件的产物通过全部校验后才删除。已经用保留模式跑过的文件会命中缓存跳过，**不会补删原片**。

| 我想…… | 命令 |
|---|---|
| 输出到另一个目录（目录需已存在） | `vcompress ~/videos -o /mnt/backup/videos` |
| 优先播放兼容性，改用 x265 | `vcompress ~/videos --encoder x265` |
| 多文件并发 | `vcompress ~/videos --workers 2` |
| 修老片快进/拖进度条卡顿 | `vcompress ~/videos --remux --dry-run` |
| 忽略缓存重新处理 | `vcompress ~/videos --force` |
| 查看全部参数 | `vcompress --help` |

完整参数、输出命名、日志与续跑见[使用指南](docs/usage.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/usage.md](docs/usage.md) | 环境要求、安装 ffmpeg、命令行参数、输出命名、日志与记录 |
| [docs/configuration.md](docs/configuration.md) | config.toml 全量配置说明 |
| [docs/architecture.md](docs/architecture.md) | 边界、工作流程、自适应搜索与校验原理、项目结构 |
| [docs/development.md](docs/development.md) | 开发环境、lint 与测试 |
| [docs/limitations.md](docs/limitations.md) | 已知限制与常见问题 |
