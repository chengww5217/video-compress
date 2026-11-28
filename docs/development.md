# 开发与测试

## 环境准备

依赖和虚拟环境由 [uv](https://docs.astral.sh/uv/) 管理，`uv.lock` 与 `.python-version` 都已提交：

```bash
uv sync                 # 创建 .venv，安装项目和 dev 依赖（ruff）
uv sync --all-extras    # 连可选的 Send2Trash（--recycle）一起装
```

`uv sync` 默认以 **editable** 模式安装本项目：`vcompress/` 下的源码改完即生效，`uv run vcompress ...` 不需要重装。

需要 Python ≥ 3.11；开发环境默认用 `.python-version` 里的 3.15，uv 会按需下载。

## 运行命令

文档和脚本里的命令行入口统一写 `vcompress`；从源码目录运行时用 `uv run vcompress ...`。`uv run python -m vcompress ...` 也保留可用，适合排查模块加载或没有 console script 的场景，但不是推荐写法。

## 运行 lint

```bash
uv run ruff check .
```

规则配置在 `pyproject.toml` 的 `[tool.ruff]`。

## 运行全部测试

```bash
# 单元测试无需 ffmpeg；集成测试缺 ffmpeg 时自动跳过
uv run python -m unittest discover -s tests -v

# 只跑集成测试
uv run python -m unittest tests.test_integration -v
```

CI（`.github/workflows/ci.yml`）在 push / PR 时跑 lint，并在 Python 3.11 与 3.15 上跑测试；3.15 任务会装发行版 ffmpeg，没有 libvmaf 的相关用例自动跳过。

## 模块职责

| 模块 | 职责 |
|---|---|
| `__main__.py` | 入口（`python -m vcompress`） |
| `cli.py` | 参数解析、构建自检、调度与汇总 |
| `config.py` | 内置默认值、深合并、配置校验 |
| `pipeline.py` | 单文件流程（探测→编码→校验→落地）与运行上下文 |
| `probe.py` | ffprobe 探测与跳过判定 |
| `caps.py` | 这个 ffmpeg 构建能干什么 + 像素格式决策 |
| `tracks.py` | 音轨/字幕处置与按此预估体积 |
| `encode.py` | 编码参数生成与编码执行（含进度解析） |
| `adaptive.py` | 自适应 CRF 搜索（0.25 级二分） |
| `vmaf.py` | 抽无损样本 + libvmaf 打分（搜索与校验共用） |
| `verify.py` | 解码校验、基础比对、VMAF 抽检与校验链编排（解码与 VMAF 并行） |
| `files.py` | 文件发现、命名规则、输出名预留、删除策略 |
| `results.py` | results.jsonl 读写与缓存新鲜度判断 |
| `progress.py` | 单行进度渲染 |
| `proc.py` | 子进程注册表、取消守卫（取消后拒绝再起进程）、从 ffmpeg stderr 里提取失败原因 |
| `scratch.py` | 临时工作目录：无损样本片段放哪里（默认不放系统临时目录，那多半是内存盘） |
| `resources.py` | 机器资源：可用 CPU（认亲和性与 cgroup 配额）、可用内存（Linux/Windows/macOS 各走各的接口）、此刻同时在处理的文件数，以及按此定的 VMAF 线程数和解码/VMAF 能否并行 |
| `power.py` | 完成后自动关机（结束时重读配置、写回 false、下发关机命令） |
| `logfmt.py` | 日志呈现：控制台上色与重点高亮、文件日志的会话分隔 |
| `util.py` | 类型宽松转换与格式化 |

测试目录 `tests/` 一个模块对应一份测试。集成测试覆盖真实 ffmpeg 端到端（缺 ffmpeg 自动跳过）。

模块之间的依赖是单向的：`caps`/`tracks`/`vmaf` 只依赖 `proc`/`util`（`vmaf` 另外向 `resources` 要线程数），`encode` 用 `tracks` 的容器分类，`adaptive` 用 `encode`+`vmaf`，`verify` 用 `vmaf`（另外向 `resources` 问解码和 VMAF 能不能并行）。校验模块不再为了量 VMAF 去依赖编码模块。
