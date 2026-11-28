# 使用指南

## 环境要求

| 组件 | 要求 | 说明 |
|---|---|---|
| 操作系统 | Windows / macOS / Linux | 主要在 Windows 与 macOS 上使用 |
| Python | ≥ 3.11 | 仅用标准库（需内置 `tomllib`） |
| ffmpeg / ffprobe | 至少含所选编码器：`libsvtav1`（默认）或 `libx265` | **强烈建议带 `libvmaf`**：整套策略（自适应 CRF、画质闸门）都建立在它上面，没有它就只能用固定 CRF 且校验少一道。`libx264` 用来抽无损样本片段，没有会退回 ffv1，只是临时文件更大 |
| Send2Trash（可选） | 安装时带上 `.[recycle]` extra（见下文） | 使用 `--recycle` 回收站模式时需要；未安装时会退化为直接删除 |

启动时会自检一次 ffmpeg 构建能力：选定的视频编码器不存在就直接退出、不动任何文件；缺 `libvmaf`/`libx264`/`libopus` 只告警并说明会退化成什么行为。

### 安装 ffmpeg

已安装的可跳过。脚本按以下顺序自动查找：

1. `config.toml` 中 `[tools]` 手动指定的路径（**指定了但找不到会直接报错**，不会悄悄改用别的 ffmpeg）
2. 系统 `PATH`
3. 平台常见目录（Windows：`C:\Program Files\ffmpeg\bin`；macOS/Linux：`/opt/homebrew/bin`、`/usr/local/bin`、`/usr/bin`）

常见安装方式：

```bash
# macOS
brew install ffmpeg

# Debian / Ubuntu（发行版构建通常不带 libvmaf）
sudo apt install ffmpeg
```

Windows 可从 https://www.gyan.dev/ffmpeg/builds/ 下载 **full** 构建，解压后把 `bin` 目录加进 `PATH`。

装完先验证构建能力：

```bash
ffmpeg -version
ffmpeg -hide_banner -encoders | grep -E "libsvtav1|libx265"
ffmpeg -hide_banner -filters | grep libvmaf   # 可选，但强烈建议有
```

Windows PowerShell：

```powershell
ffmpeg -hide_banner -encoders | findstr "svtav1 x265"
ffmpeg -hide_banner -filters | findstr libvmaf
```

没有 `libvmaf` 也能跑，但自适应 CRF 会退化为固定 CRF，校验也少一道画质抽检。

## 安装 vcompress

```bash
git clone https://github.com/chengww5217/video-compress.git
cd video-compress
uv tool install ".[recycle]"   # 不需要回收站：uv tool install .
# 没有 uv：pip install ".[recycle]"
```

提示找不到 `vcompress` 时执行 `uv tool update-shell` 并重开终端。

不想全局安装时，在仓库目录执行：

```bash
uv sync
uv run vcompress ~/videos --dry-run
```

之后每次都用 `uv run vcompress ...`。`uv sync` 默认以 editable 模式安装本项目，改源码后运行的就是新代码。

装成命令后，如果默认位置找不到 `config.toml`，会使用代码内置的默认配置，日志与记录写到**当前工作目录**下的 `logs/`。想固定配置、日志和缓存的位置，用 `--config 路径` 指定配置文件，`logs/` 与 `results.jsonl` 的相对路径会按配置文件所在目录解析。

> 新安装 Python 后需**重开终端**才能使用 `python` 命令。

## 快速开始

第一次建议先拿一个小目录试，确认速度和产物后再跑整个库。

```bash
# 1. 预览：只探测并打印计划，不改任何文件
vcompress ~/videos/sample --dry-run

# 2. 压缩：默认保留原片，产物形如 a.av1.mkv
vcompress ~/videos/sample

# 3. 决定原片怎么处理：删除要在这次运行前定好
vcompress ~/videos --delete-original            # 校验通过后删除
vcompress ~/videos --delete-original --recycle  # 删进回收站
```

只处理单个或多个文件也可以：

```bash
vcompress "D:\movies\a.mkv" "D:\movies\b.mp4"
```

> 已经按保留模式跑过的文件再次运行会命中缓存跳过，**不会补删原片**。要补删就手动核对后清理，或加 `--force` 重跑（会重新编码）。删除只发生在对应产物通过全部校验之后；失败、跳过、中断都不动原片。

默认保留原片，目标盘要能同时放下原片和副本；4K 的抽样临时文件可能上 GB，压之前给 `logs/tmp` 所在盘留够空间。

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

## 运行流程

1. 启动时自检 ffmpeg 能力。选定的编码器不存在会直接退出，不动任何文件。
2. 扫描文件，跳过已压缩、码率已经很低、交错源等不该再压的片源，并在日志里说明原因。
3. 对每个文件：探测 → 自适应搜索 CRF → 编码 → 校验。校验不过就保留原片。
4. 产物落地、按需删除原片，写入 `results.jsonl`，最后打印汇总（节省空间、失败数、耗时）。

压缩是慢工：默认极限压缩档（preset 2 / placebo），自适应搜索和 VMAF 校验也要时间，一部电影跑几小时是正常的。先用小目录试，或先用 `--workers` 并行处理多个文件。

## 命令行参数

| 参数 | 说明 |
|---|---|
| `paths...` | 要处理的视频文件或目录（至少一个）。不存在的路径会打警告；全部失效按用法错误退出（exit 2） |
| `-o, --output 目录` | 输出目录（默认：源文件所在目录）。目录必须已存在，否则报错退出 |
| `--dry-run` | 只分析并打印将要执行的操作，不改任何文件 |
| `--no-recursive` | 不递归子目录 |
| `--encoder 名字` | 临时覆盖配置中的编码器；名字必须有对应的 `[encode.<名字>]` 配置节 |
| `--no-adaptive` | 关闭自适应 CRF，直接用固定 CRF |
| `--remux` | 重封装模式：「不用再压」的文件不做检测，一律按配置的编码器重编视频轨，关键帧间隔收紧到 `[remux] max_keyframe_gap_s`(5s) 以内（画质按 `[remux] target_vmaf`（默认 VMAF 95）闸门控制、体积允许小涨 10%，达不到就不动）；该压缩的文件照常压缩、但同样收紧关键帧间隔。详见[重封装模式](#重封装模式---remux) |
| `--workers N` | 并发处理的文件数（默认 1；单文件编码本身已是多线程）。真正并发时没有实时进度条，只保留各阶段日志；只有一个待处理文件时仍然串行执行并显示进度条 |
| `--sort 方式` | 处理顺序（默认 `name`，按完整路径名排序，多次运行顺序一致）。`name-desc` 按路径名反序；`size` / `size-desc` 按体积小→大 / 大→小（想先快速验证流程用前者，想先啃最省空间的用后者）；`mtime` / `mtime-desc` 按修改时间旧→新 / 新→旧；`none` 保持传入与目录扫描的先后。体积/时间并列时按路径名分先后。默认值取自 `[run] sort`，非默认顺序会在「本次设置」里播报 |
| `--force` | 忽略 `results.jsonl` 缓存，重新处理所有文件（含上次「压不小」被永久判出局的；元数据标记仍生效） |
| `--recycle` | 删除原文件时进回收站而不是直接删除 |
| `--keep` | 只生成压缩副本、不删原文件（**默认行为**） |
| `--delete-original` | 压缩校验通过后删除原文件（与 `--keep` 互斥，覆盖默认的保留行为） |
| `--config 路径` | 指定配置文件（源码运行时默认仓库根目录的 `config.toml`，安装后默认找不到就用内置值；显式指定但文件不存在会报错退出） |

退出码：`0` 全部成功；`1` 存在失败；`2` 配置或环境有问题（没跑任何编码）；`130` 被 Ctrl+C 中断。

中断是安全的：Ctrl+C 会立刻终止所有 ffmpeg 子进程、删掉半成品临时文件，原文件不受影响。串行和并发两种模式都一样。中断之后不会再启动任何新的 ffmpeg——包括「搜索被打断了就退回固定 CRF 继续压」这种绕道；并发模式下主线程会等所有 worker 收尾完再打汇总。漏下的临时文件会在下次处理同一个文件时清掉。

## 编码器怎么选

默认 `av1`（libsvtav1），同画质体积最小；老播放器、电视盒子或硬件解码兼容性优先时换 `x265`（libx265）。

| 编码器 | 配置节 | 特点 |
|---|---|---|
| `av1` | `[encode.av1]` | 默认，体积最小；需要较新的播放器或硬件解码 |
| `x265` | `[encode.x265]` | H.265 兼容性更好，体积略大 |

临时切换：`vcompress ~/videos --encoder x265`。想长期改就改配置里的 `[encode] encoder`，也可以新增自己的 `[encode.<名字>]` 节。

## 重封装模式 `--remux`

有些文件已经压到位了（再压省不出 15%），快进/拖进度条却卡。`--remux` 把这些文件按 `[encode]` 配置的编码器重编一遍视频轨，关键帧间隔收紧到 `max_keyframe_gap_s`（默认 5s）以内。

**不做检测**：以前会先扫一遍关键帧，间隔没超 5s 就放过。但在播放机上的实测里，关键帧间隔 4.17s 的 h264 原片快进明显卡，重编成 5s 间隔的 AV1 反而顺——量出来的间隔和体感对不上，按它筛只会把该修的文件放过去。所以现在「不用再压」的文件一律重编。

```bash
# 先预览：列出每个文件会被重编还是照常压缩
vcompress ~/videos --remux --dry-run

# 正式跑。建议先看完预览再决定
vcompress ~/videos --remux
```

| 文件 | 处理 | 体积 | 画质 |
|---|---|---|---|
| 不用再压的文件 | 只重编视频轨：CRF 按自适应搜索定，画质闸门用 `[remux] target_vmaf`（默认 95）；keyint 绑定到间隔上限；音轨/字幕/章节原样复制 | 预计增长超过 10% 就放弃不动 | VMAF ≥ 95（默认与压缩一致；想留代际余量可调到 98） |
| 该压缩的文件（还没压到位） | 照常压缩，但 keyint 一并收紧 | 同正常压缩 | 同正常压缩 |

几个值得知道的行为：

- **产物打 `vcompress-remux-v1` 标记**：普通模式看到它直接跳过（含 `vcompress` 标记）；重封装模式看到它也跳过（不会重编两遍）
- **缓存按模式区分**：上次压缩过的文件，重封装模式会重新处理；反过来，重封装过的文件普通模式也不会再碰。旧版 `--remux` 体检后跳过的记录（「关键帧间隔与容器都没有问题」这类）不再生效，下次运行会自动重新处理，不用加 `--force`
- **音轨一律复制**：重封装的承诺是「只动该动的」，Opus 重编码省的那点体积不在承诺内
- **交错源一律不重编**：重编码会丢交错标记（和压缩模式跳过交错源同一个理由）
- **没有 libvmaf 或关了自适应（`--no-adaptive`）时不动文件**：重编必须先量得出画质，量不出来就不动
- 预估超限/画质达不到的跳过都会记进 `results.jsonl`，带 `mode: "remux"`；`--force` 可以重查

三个旋钮（间隔上限、画质闸门、允许涨幅）见[配置说明](configuration.md#重封装-remux)。流程细节见[架构说明](architecture.md#重封装模式)。

## 完成后自动关机

挂着跑一晚上、跑完自己关机：把配置文件里 `[run] shutdown_when_done` 改成 `true` 即可。**没有对应的命令行参数**，每次想关机都要手动改这一行。

```toml
[run]
shutdown_when_done = true
shutdown_delay_seconds = 60   # 关机前的倒计时，期间 Ctrl+C 可取消
```

- 任务**开始**时控制台会播报当前设置（`auto shutdown: ON/OFF`）；关着的时候会顺带提示怎么打开
- 开关是在**所有任务结束后**重新读一次配置文件才生效的，所以压缩已经跑起来了再改主意也来得及：直接改配置存盘，不用中断重跑
- 关机前脚本会把 `shutdown_when_done` 写回 `false`——一次性开关，下次想关机得再手动打开；写不回去就放弃关机（避免留下每次运行都关机的隐患）
- `--dry-run`、Ctrl+C 中断、倒计时期间再按 Ctrl+C，都不会关机；有文件压缩失败**不影响**关机
- 全过程写日志：重读结果、写回 `false`、实际下发的关机命令都在 `logs/vcompress.log` 里

规则的来龙去脉、各平台用的关机命令、macOS 的授权提示见 [配置说明](configuration.md#完成后自动关机-shutdown_when_done)。

## 输出命名与覆盖保护

输出容器由 `[encode].output_container` 决定（默认 `.mkv`），输出目录默认是源文件所在目录，可用 `-o/--output` 改到别的目录（必须在运行前已存在，可以指向另一块盘）：

- 输出名一律带上编码器后缀：`a.mp4` → `a.av1.mkv`（`--encoder x265` 时是 `a.x265.mkv`）。目录里一眼能看出哪些是压过的、拿什么压的，同名不同容器的源（`a.mp4`、`a.avi`、`a.mkv`）也永远不会撞名
- 目标名已经被**另一个文件**（或并发里另一个待处理文件的预定）占用时，输出改名为 `a.av1-2.mkv`、`a.av1-3.mkv`… 并打一条警告，绝不覆盖已有文件
- 连让位后的名字也被占光，这个文件直接报错跳过
- 默认**保留原文件**，只产出 `a.av1.mkv` 这类副本；想要压缩后删除原文件，加 `--delete-original`（或把 `[run] delete_original = true`）。删除模式要在本次运行前决定：已经按保留模式完成的文件会命中缓存跳过，不会补删原片。

名字冲突在编码开始前就会判定，不会白跑几小时才失败。并发模式下输出名会在内存里预留：`a.mp4` 和 `a.avi` 都想产出 `a.av1.mkv` 时，第二个自动让位到 `a.av1-2.mkv`，两个 worker 不会抢同一个名字。

临时文件名是 `<源文件完整名>.tmp<扩展名>`（如 `a.mp4.tmp.mkv`）。带上源文件的扩展名是必要的：只用主干名的话 `a.mp4` 和 `a.avi` 会共用一个 `a.tmp.mkv`，并发时两个 ffmpeg 往同一个文件写。

抽样用的无损片段是另一回事，它们放在 `[run] temp_dir`（默认项目下的 `logs/tmp`）里，用完立即删。默认不放系统临时目录是因为那多半是内存盘，而 4K 片源的无损样本一段就是 1 GB 量级，详见 [temp_dir](configuration.md#临时工作目录-temp_dir)。

## 日志与记录

日志一律是中文。控制台和文件两路刻意分工：

- **控制台**：INFO 起，带颜色。行格式与文件日志完全一致（`17:34:10 INFO    消息`，行内不带日期——日期在日志文件名里），级别名、行首的 `[编码]`/`[完成]`/`[跳过]`/`[失败]` 这类状态标签单独上色，文件名、CRF、VMAF、体积这些关键值加粗高亮。输出重定向到文件、或设了环境变量 `NO_COLOR` 时自动退化成纯文本（此时与文件日志逐字节一致）；`FORCE_COLOR=1` 可以强制上色
- **文件**：DEBUG 起（含每次 VMAF 探测值），不含颜色转义。按日期分卷（`vcompress.log` → 实际写入 `vcompress-2026-08-26.log`），单天内按 `log_max_bytes`（默认 5 MB）轮转、保留 `log_backups`（默认 3）份；旧日期的日志文件不自动删除，要清理自己删

文件日志每天一个文件、天内追加写，所以**每次启动会先空三行、打一条分隔线**，翻历史时好定位某一次运行：

```
==== 0825 21:30:01 启动程序 ====
命令行: vcompress /videos --delete-original
21:30:01 INFO    待检查 42 个文件
21:30:01 INFO    本次设置：编码器 av1（libsvtav1 preset 2），自适应 CRF，目标 VMAF 95.0，压缩后删除原文件
```

运行一开始就会打一条「本次设置」，把编码器、CRF 策略、原文件处置、并发数摆在最前面，事后不用猜这批文件是按什么档压的。结束时打一条 `[汇总]`：各类计数、本次耗时、本次与累计省下的空间；只要有文件失败，这条汇总就是**警告级**（黄色），不会用绿色的「完成」糊过去。

`logs/results.jsonl`：每个文件一行 JSON 的处理记录，用于断点续跑和统计。`--dry-run` 预览不写这个文件——它是状态记录，预览不该留下状态。

压缩成功的记录里带画质：`vmaf`（抽检均值）、`vmaf_worst`（最低段），以及自适应产物没达到 `target_vmaf` 时的 `below_target`。想知道"哪些文件画质欠了账"直接查这个文件就行，不用去 grep 几万行日志：

```bash
grep '"below_target": "' logs/results.jsonl
```

失败的记录里带 `error`，以及 `permanent`——`true` 表示这个结论重跑也一样（产物压不小、收益不够，或 VMAF 分数量出来了但没达标），下次会自动跳过并打一条 `[缓存]` 说明原因；没有这个标记的失败（量不出 VMAF、编码器/磁盘问题）下次照常重试。想看有哪些片源被永久判了出局：

```bash
grep '"permanent": true' logs/results.jsonl
```

`results.jsonl` 是追加写的，同一个文件反复重跑（`--force`）会攒下多条记录。启动时如果发现一半以上的行都已经被后来的记录顶掉、且总行数超过 1000，会自动压实成"每个路径一条"：先写临时文件再原子替换，压实失败或中途中断时磁盘上仍是原来那份。一万个不同文件的一万行不算冗余，不会被动。

`[run]` 里这两个路径写相对路径时，按 **配置文件所在目录** 解析（不是当前工作目录），所以从任何目录运行都读写同一份记录；写绝对路径或 `~/...` 也支持。没有配置文件时（打包安装且未提供 `config.toml`）按当前工作目录解析。

每次运行结束会打印本次和累计省下的空间。
