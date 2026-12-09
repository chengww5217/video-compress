"""产物校验：基础属性一致、体积真的变小、色彩元数据一致、解码无错、VMAF 抽检。

对外只需要 run_all()：五步校验的顺序（按代价从便宜到贵）、哪一步失败算硬失败、
哪一步失败重跑也没用、哪一步不可用只告警，都是校验策略的一部分，不该散落在
调用方里。

解码校验以源文件为基线：片源自带的解码错误不算产物的问题，详见
added_decode_errors()。
"""

import concurrent.futures
import re
import threading
from collections import Counter
from pathlib import Path

from . import encode, proc, resources, scratch, vmaf
from .logfmt import em
from .util import fmt_size, fmt_size_change, to_float, to_int

# 收集上限：一个真损坏的文件能刷出成千上万行，留够比对用的量就行
MAX_DECODE_ERRORS = 500

# 产物的解码进程不是自己把文件解完退出的，说明全片根本没解完，原因在环境、
# 和片源无关，源文件那边同样被杀也不能拿来抵消：
#
# - POSIX 上被信号杀掉：退出码是负的信号值，OOM killer 是 -9；
# - ffmpeg 收到 SIGTERM/SIGINT 后自行收尾：实测退出码 255，一个字都不打。Linux 上
#   AVERROR(EPERM) 的低字节也是 255，那种失败一并按异常算，宁可重试；
# - Windows 上崩溃：NTSTATUS 错误码 0xC000xxxx（0xC0000005 访问违例、0xC0000409
#   fail-fast）。不能拿「≥ 0xC0000000」判断：ffmpeg 出错时把负的 AVERROR 当退出码，
#   Windows 保留全部 32 位，EINVAL 就是 0xFFFFFFEA；
# - 退出码不为 0 却一个字都没打：ffmpeg 真出错时总会说点什么（实测每种都有），
#   不吭声的多半是被别的程序结束了——Windows 没有信号，被结束时的退出码是对方
#   随便给的，Python 的 Popen.kill() 就给 1。
#
# ffmpeg 正常跑完时，片子里有坏帧也是退出码 0（实测损坏的 h264、null muxer 的
# dts 抱怨都是 0）；打不开文件之类的真错误会打印原因，退出码是 AVERROR 的低字节
# （Linux 上实测 183、234、254）。
FFMPEG_SIGNAL_EXIT = 255
_NTSTATUS_ERROR_MASK = 0xFFFF0000
_NTSTATUS_ERROR = 0xC0000000
_ABNORMAL_PREFIX = "解码进程被异常终止"
_EXIT_PREFIX = "解码进程退出码 "
# 内存不够也是环境问题：Windows 和关了 overcommit 的 Linux 上不会被 OOM killer
# 杀，而是 ffmpeg 自己报分配失败。产物报了这个，结论就已经定了
_ENV_ERROR_RE = re.compile(r"(?i)cannot allocate memory|out of memory|\bENOMEM\b")

# 每次运行都不同、或者两个文件之间本就会变的部分，比对前必须抹掉
_ADDR_RE = re.compile(r"@ 0x[0-9a-fA-F]+")
_STREAM_RE = re.compile(r"#\d+:\d+")
_REPEAT_RE = re.compile(r"Last message repeated (\d+) times?")

# null muxer 对时间戳顺序的抱怨，见 drop_ts_rounding_noise()
_NULL_DTS_RE = re.compile(
    r"\[null @ [^\]]*\] Application provided invalid, non monotonically "
    r"increasing dts to muxer in stream (\d+): (-?\d+) >= (-?\d+)")
# ffmpeg 默认选流是先视频后音频、各最多一路，产物必有视频（check_basic 已保证），
# 所以 null 输出里音频固定是 1 号流
NULL_AUDIO_STREAM = 1
# 音频流的时间基是 1/采样率。毫秒取整最多让时间戳倒退半毫秒（48 kHz 下 24 个
# 采样，192 kHz 下 96 个），这里放宽到 192 kHz 的 1ms。真正的时间戳错乱至少
# 差一整帧（AAC 1024、MP3 1152 个采样），离这个量远得很。
AUDIO_DTS_SLACK = 192


class VerifyError(RuntimeError):
    """产物没通过校验；调用方据此丢弃产物并保留原文件。"""


class PermanentVerifyError(VerifyError):
    """结论由片源和配置决定的校验失败：重跑必然一样，不值得再花几小时。

    只有「换个时间、换台机器，只要片源和配置没变就一定同样结论」的判定配用它：
    体积/实际收益，以及已经量出分数但低于阈值的 VMAF 抽检。磁盘满、被 OOM
    杀掉、量不出 VMAF 这类是环境问题，换个时间重试是有意义的，绝不能归到这里。

    色彩/HDR 元数据带不过来也故意不算：那是 ffmpeg 构建的能力问题，换个构建就
    好了，不该让文件被永久挡住。
    """


def _windows_crash(rc: int) -> bool:
    return rc > 0 and (rc & _NTSTATUS_ERROR_MASK) == _NTSTATUS_ERROR


def abnormal_exit(rc: int, has_output: bool = True) -> bool:
    """解码进程是不是没把文件解完就被终止了，规则见 FFMPEG_SIGNAL_EXIT 上面。"""
    if rc == 0:
        return False
    return (rc < 0 or rc == FFMPEG_SIGNAL_EXIT or _windows_crash(rc)
            or not has_output)


def _fmt_rc(rc: int) -> str:
    """Windows 上 ffmpeg 的负 AVERROR 退出码会变成很大的无符号数，换回负数再带上十六进制。"""
    if rc > 0x7FFFFFFF:
        return f"{rc - (1 << 32)}（0x{rc:08X}）"
    return str(rc)


def _exit_line(rc: int, has_output: bool) -> str:
    """退出码不为 0 时的那一行说明。"""
    if not abnormal_exit(rc, has_output):
        return f"{_EXIT_PREFIX}{_fmt_rc(rc)}"
    if rc < 0:
        why = f"被信号 {-rc} 杀掉" + ("，多半是内存不够被系统杀了" if rc == -9 else "")
    elif rc == FFMPEG_SIGNAL_EXIT:
        why = "ffmpeg 收到终止信号后退出"
    elif _windows_crash(rc):
        why = f"进程崩溃，0x{rc:08X}"
    else:
        why = f"退出码 {rc} 且没打印任何诊断信息，多半是被别的程序结束了"
    return f"{_ABNORMAL_PREFIX}（{why}），全片没解完"


def decode_errors(ffmpeg: str, path: Path):
    """把文件全解一遍，返回报错行；干净返回 None。

    退出码不为 0 时总会多一行说明：以前只在 stderr 为空时才补，结果「打了几行
    源文件也有的报错、然后异常退出」的产物会被基线比对放过去。
    """
    rc, _out, err = proc.run_managed(
        [ffmpeg, "-hide_banner", "-v", "error", "-i", str(path), "-f", "null", "-"]
    )
    errs = [ln for ln in err.splitlines() if ln.strip()][:MAX_DECODE_ERRORS]
    if rc != 0:
        # 只有时间戳取整噪音也算「一声不吭」：那几行不说明 ffmpeg 为什么失败
        said_something = bool(drop_ts_rounding_noise(errs)[0])
        errs.append(_exit_line(rc, said_something))
    return errs or None


def _is_abnormal(line: str) -> bool:
    return line.strip().startswith(_ABNORMAL_PREFIX)


def count_decode_errors(lines) -> Counter:
    """把解码错误行归一化成 {消息: 次数}，让两次解码的同一条消息能对上。

    要抹掉三样东西：

    - 对象地址（`[mp3float @ 0x5f34...]`）每次运行都不一样；
    - 流序号（`[aist#0:1/mp3]`）——同一条音轨在源和产物里的序号未必相同，
      AVI 里是 0:1、产物里可能是 0:0，不抹掉就会把继承来的错误当成新错误。
      消息里仍带着编码器名（`/mp3`、`dec:mp3float`），不会把视频的错误和
      音频的错误混为一谈；
    - "Last message repeated N times"：ffmpeg 把连续重复的消息折叠成这一行，
      不展开的话同一个缺陷在源和产物里的次数对不上。
    """
    counts = Counter()
    previous = ""
    for raw in lines or ():
        line = raw.strip()
        if not line:
            continue
        m = _REPEAT_RE.search(line)
        if m and previous:
            counts[previous] += int(m.group(1))
            continue
        canon = _STREAM_RE.sub("#?:?", _ADDR_RE.sub("@ 0x?", line))
        counts[canon] += 1
        previous = canon
    return counts


def _is_ts_rounding_noise(line: str) -> bool:
    m = _NULL_DTS_RE.search(line)
    if not m or int(m.group(1)) != NULL_AUDIO_STREAM:
        return False
    return 0 <= int(m.group(2)) - int(m.group(3)) <= AUDIO_DTS_SLACK


def drop_ts_rounding_noise(lines):
    """去掉音频时间戳取整引起的 null muxer 报错，返回 (剩下的行, 去掉了几处)。

    mkv 的时间戳只精确到毫秒。片源里间隔不到 1ms 的音频包（拼接过的 mp4 在
    接缝处常有只占 1 个采样的 AAC 包）copy 进 mkv 后会挤到同一个毫秒上，解码时
    ffmpeg 按采样重建时间戳，得到相等或倒退几个采样的值。`-f null` 要求 dts
    严格递增，于是用 error 级别报 "non monotonically increasing dts"。音频本身
    解码正常，源文件在 1/采样率 的时间基下也不会报，基线比对兜不住，只能在这里
    认出来。

    只放过音频流上倒退不超过 AUDIO_DTS_SLACK 的：视频流的时间基是一帧一格，
    相等就意味着帧时间戳真错了；倒退一整帧以上的音频也照样算问题。跟在被去掉的
    行后面的 "Last message repeated" 一并去掉。
    """
    kept = []
    ignored = 0
    dropping = False
    for raw in lines or ():
        line = raw.strip()
        if not line:
            continue
        m = _REPEAT_RE.search(line)
        if m:
            if dropping:
                ignored += int(m.group(1))
            else:
                kept.append(raw)
            continue
        dropping = _is_ts_rounding_noise(line)
        if dropping:
            ignored += 1
        else:
            kept.append(raw)
    return kept, ignored


def added_decode_errors(ffmpeg: str, out: Path, src: Path, log=None):
    """产物比源文件多出来的解码错误；产物没引入新问题时返回空列表。

    只解产物是不够的。片源自带的坏帧——AVI 里帧边界没对齐的 mp3、损坏的包——
    在音轨 copy 时会原样进到产物里，把它们算成「编码把文件弄坏了」，会让一个
    几小时的正常编码结果被丢掉，而且每次重跑都在同一处翻车。所以产物报错时
    再解一遍源文件当基线，只有源里没有的错误才算产物的问题。

    比对是单向的：源文件全流解码会多出一些产物不可能有的噪音（容器层的 dts
    告警、旧编码器的 flag 修正），那些不该影响判断。

    基线是惰性的：产物解码干净就根本不碰源文件，正常流程零开销。音频时间戳的
    毫秒取整噪音在比对前就去掉（见 drop_ts_rounding_noise()），只剩它们时同样
    不碰源文件。
    """
    out_errs, ignored = drop_ts_rounding_noise(decode_errors(ffmpeg, out))
    if ignored and log:
        log.info(f"[校验] {em(src.name)}：忽略 {ignored} 处音频时间戳取整告警"
                 f"（片源里间隔不到 1ms 的音频包进 mkv 后挤到了同一毫秒）")
    if not out_errs:
        return []
    out_counts = count_decode_errors(out_errs)
    # 产物没解完、或者解的时候内存不够：后半部分有没有问题谁也不知道，基线帮
    # 不上忙，源文件也不用解了（刚在这台机器上内存不够，再解一遍全片只会更糟）。
    # 带上被杀之前已经报出来的几条，失败记录里看得出解到哪了
    decisive = [m for m in out_counts
                if _is_abnormal(m) or _ENV_ERROR_RE.search(m)]
    if decisive:
        return decisive + [f"被终止之前报过：{m}" for m in out_counts
                           if m not in decisive][:2]
    if log:
        log.info(f"[校验] {em(src.name)}：产物解码有 {len(out_errs)} 处报错，"
                 f"解一遍源文件做基线比对")
    # 源文件那边没解完不要紧：基线只会少算，少算只会让产物多出「新问题」，
    # 不可能把产物的问题放过去；被杀的那一行在产物里也对不上任何东西
    src_counts = count_decode_errors(decode_errors(ffmpeg, src))
    added = []
    for msg, n in out_counts.items():
        before = src_counts.get(msg, 0)
        if n <= before:
            continue
        if before:
            added.append(f"{msg}（产物 {n} 次，源文件只有 {before} 次）")
        elif n > 1:
            added.append(f"{msg}（{n} 次）")
        else:
            added.append(msg)
    # 退出码那一行排最前：调用方只取前 3 条写进日志和 results.jsonl
    added.sort(key=lambda m: not m.startswith(_EXIT_PREFIX))
    if not added and log:
        sample = "；".join(list(out_counts)[:2])
        log.warning(f"{em(src.name)}：产物解码报的错源文件本来就有"
                    f"（{sample}），不是编码引入的，按通过处理")
    return added


def _fmt_resolution(info) -> str:
    """分辨率的日志写法；带旋转标记时把编码尺寸也带上，方便排查。"""
    text = f"{info.display_width}x{info.display_height}"
    if info.rotation:
        text += (f"（编码尺寸 {info.width}x{info.height}，"
                 f"旋转 {info.rotation}°）")
    return text


def check_basic(orig_info, out_info, cfg):
    """结构是否一致：时长、有没有视频流、分辨率、音轨与字幕条数。

    体积和收益不在这里，见 check_size()——那个结论重跑不会变，这几项会（写到
    一半的产物重跑一次就好了），两者的后果不同，不该混在一个函数里。
    """
    max_diff = to_float(cfg["verify"].get("max_duration_diff_s"), 0.5)
    # 优先比视频轨时长。mp4 的 edit list 会把开头裁掉，但 AAC 的编码器延迟
    # 让音频首包落在负时间戳上；mkv 的容器时长按「最晚结束 - 最早开始」算，
    # 于是裁掉的那一秒又被加了回来，产物凭空多出 ~1s。整段内容其实没丢，
    # 用容器时长比就会误判。视频轨是实际重编码的对象，截短了必须拦住。
    # 容器给不出分轨时长时（老文件/异常容器）退回原来的整容器时长。
    orig_duration, out_duration = orig_info.duration, out_info.duration
    if orig_info.video_duration > 0 and out_info.video_duration > 0:
        orig_duration = orig_info.video_duration
        out_duration = out_info.video_duration
        # 源视频轨不是从 0 开始（剪切工具按音频切、视频首帧落在几秒后）：
        # ffmpeg 做 CFR 时用重复首帧填满了 [0, start) 这段，产物视频轨时长
        # = 源视频内容时长 + start。不补上这个偏移，差值恰好等于 start，
        # 会把正常产物判成时长不符。负 start（mp4 edit list 裁掉开头）不能
        # 加，否则会重现原来的误判。
        orig_duration += max(0.0, orig_info.video_start)
    if orig_duration > 0 and out_duration > 0:
        diff = abs(orig_duration - out_duration)
        if diff > max_diff:
            return False, f"时长差了 {diff:.2f}s，超过允许的 {max_diff}s"
    if not out_info.video_codec:
        return False, "产物里没有视频流"
    # 帧率必须和编码目标一致。VFR 片源按探测出的目标帧率做 CFR，产物若退回标称
    # 帧率，高帧率段就少了一批帧；这一步只比元数据，必须在昂贵的解码/VMAF
    # 之前拦下来。
    target_fps = getattr(orig_info, "encode_fps", 0.0) or 0.0
    if target_fps > 0 and out_info.fps > 0:
        diff = abs(out_info.fps - target_fps)
        if diff > max(0.05, target_fps * 0.001):
            return False, (
                f"帧率变了：{orig_info.fps:g} -> {out_info.fps:g}"
                f"（编码目标 {target_fps:g} fps）"
            )
    # 分辨率必须一致：滤镜链写错、编码器悄悄降采样都会在这里暴露。
    # 比的是显示尺寸而不是编码尺寸：ffmpeg 默认按 Display Matrix 自动旋转，
    # 无损旋转过的片源（1088x1920 + 旋转 90°）编出来就是 1920x1088，拿编码
    # 尺寸比会把完全正常的结果误判成分辨率变了。
    if (orig_info.display_width and orig_info.display_height
            and out_info.display_width and out_info.display_height):
        if ((orig_info.display_width, orig_info.display_height)
                != (out_info.display_width, out_info.display_height)):
            return False, (
                f"分辨率变了：{_fmt_resolution(orig_info)} -> "
                f"{_fmt_resolution(out_info)}"
            )
    # 产物不能再带旋转标记：ffmpeg 默认已按源的 Display Matrix 把帧转正，
    # 旋转进了像素里；产物再带标记，播放器会转第二次。90/270 度的尺寸互换
    # 能兜住，180 度尺寸不变，只能靠这一条拦。
    if getattr(out_info, "rotation", 0):
        return False, (
            f"产物带了 {out_info.rotation}° 旋转标记：画面已经按源转正，"
            f"播放器再转一次就歪了"
        )
    for kind, before, after in (
        ("音轨", len(orig_info.audio_codecs), len(out_info.audio_codecs)),
        ("字幕", len(orig_info.subtitle_codecs),
         len(out_info.subtitle_codecs)),
    ):
        if before != after:
            return False, f"{kind}条数变了：{before} -> {after}"
    return True, ""


def check_size(orig_size: int, new_size: int, cfg):
    """产物有没有真的变小、收益够不够。

    单独成一个函数是因为它的失败和别的不一样：这个结论只取决于片源和编码配置，
    换个时间重跑必然还是同一个数，所以调用方拿 PermanentVerifyError 把它记成
    「不必重试」。判断本身和 [skip] min_saving_ratio 那道编码前的门槛是同一个，
    只是那边靠样本外推、这边量的是真产物。
    """
    if new_size >= orig_size:
        return False, f"产物没比源文件小：{fmt_size_change(orig_size, new_size)}"
    min_saving = to_float(cfg["verify"].get("min_actual_saving"), 0.05)
    saving = 1.0 - new_size / orig_size
    if saving < min_saving:
        return False, (f"实际只省了 {saving:.1%}（{fmt_size(orig_size)} -> "
                       f"{fmt_size(new_size)}），低于要求的 {min_saving:.0%}，"
                       f"丢弃产物")
    return True, ""


def check_growth(orig_size: int, new_size: int, max_ratio: float):
    """重封装版的体积闸门：不要求变小，只要求别超过增长上限。

    压缩的承诺是省体积，重封装的承诺是「最多只大一点点」——多出来的关键帧
    就是修快进的体积代价。失败结论同样只取决于片源和配置（关键帧的开销是
    编码器算出来的定数），配 PermanentVerifyError。
    """
    limit = int(orig_size * (1.0 + max(0.0, max_ratio)))
    if new_size > limit:
        return False, (
            f"产物比允许的上限还大：{fmt_size(orig_size)} -> "
            f"{fmt_size(new_size)}（上限 {fmt_size(limit)}，"
            f"多了 {new_size / max(1, orig_size) - 1:.1%}）"
        )
    return True, ""


COLOR_FIELDS = (
    ("color_primaries", "primaries"),
    ("color_transfer", "transfer"),
    ("color_space", "matrix"),
    ("color_range", "range"),
)


def check_color(orig_info, out_info, cfg):
    """比对色彩属性与 HDR 母版信息是否原样带过来了。

    这一项不能交给 VMAF：色彩属性和 HDR 母版信息丢失时，解码出来的像素值可以
    完全不变（VMAF 照样 99 分），但播放器不知道这是 BT.2020/PQ，会按 SDR 显示，
    画面发灰。逐帧比对压根测不到这种「视觉有损」。

    只在源确实标了某项时才要求产物一致：源本来就没标（unknown）而编码器补了个
    默认值，不算退化。
    """
    if not cfg["verify"].get("color_check", True):
        return True, ""
    problems = []
    for attr, label in COLOR_FIELDS:
        before = getattr(orig_info, attr, "") or ""
        after = getattr(out_info, attr, "") or ""
        if not before:
            continue
        if (attr == "color_space" and before == encode.RGB_MATRIX
                and not (encode.identity_matrix_allowed(orig_info.pix_fmt)
                         and encode.identity_matrix_allowed(out_info.pix_fmt))):
            # identity 矩阵只允许 4:4:4：源把 gbr 标在 4:2:0/4:2:2 上本来就
            # 不合法；或者源是 4:4:4、编码器却只吃 4:2:0，同样装不下。
            # 两种情况编码时都已主动清掉，不算色彩退化。
            continue
        if after != before:
            problems.append(f"{label} {before} -> {after or '未标注'}")
    before_hdr = set(getattr(orig_info, "hdr_metadata", ()) or ())
    after_hdr = set(getattr(out_info, "hdr_metadata", ()) or ())
    lost = sorted(before_hdr - after_hdr)
    if lost:
        problems.append("丢了 " + ", ".join(lost))
    if problems:
        return False, "色彩/HDR 元数据变了：" + "；".join(problems)
    return True, ""


def vmaf_model(info, cfg) -> str:
    """按片源分辨率选 VMAF 模型。

    自适应搜索和这里的抽检必须用同一把尺子，所以模型选择只有一个开关
    （[verify] vmaf_4k_model），搜索那边也读它。按显示尺寸选：手机竖拍或
    无损旋转过的片源，编码尺寸的长边在高度上，拿编码宽高会把 1080p 片源
    错当成 4K，用更宽松的 4K 模型量出一组虚高的分数。
    """
    return vmaf.model_for(
        getattr(info, "display_width", 0), getattr(info, "display_height", 0),
        bool(cfg["verify"].get("vmaf_4k_model", True)),
    )


def _fmt_segments(records) -> str:
    return ", ".join(f"{s:.2f}@{t:.0f}s" for t, s in records)


def _score_segment(tools, ref: Path, dist: Path, threshold: float,
                   index: int, start: float, log=None, model: str = "",
                   pixels: int = 0) -> float:
    """量一段的 VMAF；分数异常低时先确认不是错帧量出来的假警报。

    抽段边界、VFR 片源、时间戳精度都可能让参考段和待测段差一帧，逐帧比
    出来的分数会崩到 30~60。前后各挪一帧再量，如果分数立刻回到正常水平，
    说明是对齐问题而不是画质问题，取对齐后的分数。
    """
    score = vmaf.measure(tools.ffmpeg, dist, ref, model=model, log=log,
                         pixels=pixels)
    if score >= threshold:
        return score
    best, best_shift = score, 0
    for shift in (1, -1):
        try:
            alt = vmaf.measure(tools.ffmpeg, dist, ref, shift,
                               model=model, log=log, pixels=pixels)
        except vmaf.VmafError:
            continue
        if alt > best:
            best, best_shift = alt, shift
    if best_shift and log:
        log.warning(
            f"第 {index} 段（{start:.1f}s 处）只有 VMAF {score:.2f}，"
            f"错开 {best_shift:+d} 帧再量得 {best:.2f}，"
            f"判定为抽样错帧而不是真的画质崩了"
        )
    return best


def vmaf_spot_check(tools, orig: Path, compressed: Path, duration: float,
                    cfg, log=None, fps: float = 0.0, rate: str = "",
                    lossless_codec: str = "libx264", model: str = "",
                    pixels: int = 0, abort=None):
    """返回 (均值, 最低段, 失败原因)；量不出来时前两个是 None。

    最低段也要带出去：自适应校验想按 target_vmaf 复核，[verify] 的单段下限
    是另一套更松的口径，调用方需要原始数据。

    abort 是一个 threading.Event：和解码校验同时跑时，解码那边已经判了失败，
    这边量完手上这一段就停，不再白抽剩下的段。
    """
    vcfg = cfg["verify"]
    if not vcfg.get("vmaf_enabled", True):
        return None, None, ""
    segments = max(1, to_int(vcfg.get("vmaf_segments"), 3))
    seconds = to_float(vcfg.get("vmaf_sample_seconds"), 20.0)
    threshold = to_float(vcfg.get("vmaf_threshold"), 93.0)
    if seconds <= 0:
        seconds = 20.0
    if duration <= 0:
        return None, None, "不知道时长，选不了抽样点"

    records = []
    # 两个文件用同一批切点，且切在帧间隙里，抽出的段才逐帧对应
    starts = vmaf.sample_starts(duration, seconds, segments, fps=fps)
    with scratch.temp_dir(prefix="vcvmaf_") as td:
        root = Path(td)
        for i, start in enumerate(starts):
            if abort is not None and abort.is_set():
                return None, None, "解码校验已经没过，VMAF 抽检提前停下"
            ref = root / f"ref{i}.mkv"
            dist = root / f"dist{i}.mkv"
            if log:
                log.info(f"[校验] VMAF 抽检第 {i + 1}/{len(starts)} 段")
            try:
                vmaf.extract_segment(tools.ffmpeg, orig, start, seconds, ref,
                                     lossless_codec, rate=rate)
                vmaf.extract_segment(tools.ffmpeg, compressed, start,
                                     seconds, dist, lossless_codec, rate=rate)
                score = _score_segment(tools, ref, dist, threshold, i + 1,
                                       start, log, model, pixels)
                if log:
                    log.debug(f"[校验] 第 {i + 1} 段（{start:.1f}s 处）VMAF {score:.2f}")
                records.append((start, score))
            except vmaf.VmafError as e:
                return None, None, str(e)
    if not records:
        return None, None, "一段 VMAF 都没量出来"
    mean = sum(s for _t, s in records) / len(records)
    floor = to_float(vcfg.get("vmaf_min_segment"), 0.0)
    worst_t, worst = min(records, key=lambda r: r[1])
    # 段间取算术平均会掩盖单段崩掉：99/99/81 的均值是 93，照样通过，但那 81 分
    # 的十几分钟是看得出来的。所以除了均值，再给单段设一条下限。
    if floor > 0 and worst < floor:
        return mean, worst, (
            f"{worst_t:.0f}s 处那段只有 VMAF {worst:.2f}，低于单段下限 "
            f"{floor}（各段：{_fmt_segments(records)}）"
        )
    if mean < threshold:
        return mean, worst, (
            f"VMAF 均值 {mean:.2f} 低于阈值 {threshold}"
            f"（各段：{_fmt_segments(records)}）"
        )
    return mean, worst, ""


def pilot_check(tools, src: Path, duration: float, enc_cfg: dict, crf: float,
                cfg, log=None, lossless_codec: str = "libx264",
                model: str = "", fps: float = 0.0, rate: str = "",
                mean_threshold: float = None, min_segment: float = None,
                pixels: int = 0):
    """全片编码前，用抽检窗口把选中的 CRF 预演一遍。

    搜索只抽 8s 窗口，硬场景可能刚好落在窗口之间；日志里多个文件都是搜索
    通过、全片编码几小时后才在 20s 抽检里发现某段崩了。这里直接把产物侧的
    抽检窗口按选中的 CRF 编一遍，提前发现同样的失败，避免白烧一次全片编码。

    返回 ``(均值, 最低段, 视频码率, 失败原因)``。量不出来时前两个是 None，
    调用方应当只告警并继续（最终校验仍会兜底），不要把环境问题当成片源结论。
    ``mean_threshold``/``min_segment`` 不给时用 ``[verify]`` 的硬闸门；重封装
    模式会传 ``[remux] target_vmaf``（默认与压缩目标一致）。

    注意：样本从关键帧开始编码，和全片编码在某一时刻的 GOP 位置不同，预演
    通过不等于最终校验一定通过；它只负责把「内容本身在某段就撑不住」这类
    问题提前暴露出来，最终校验仍是仲裁。
    """
    vcfg = cfg["verify"]
    segments = max(1, to_int(vcfg.get("vmaf_segments"), 5))
    seconds = to_float(vcfg.get("vmaf_sample_seconds"), 20.0)
    threshold = (to_float(vcfg.get("vmaf_threshold"), 93.0)
                 if mean_threshold is None else float(mean_threshold))
    floor = (to_float(vcfg.get("vmaf_min_segment"), 90.0)
             if min_segment is None else float(min_segment))
    if seconds <= 0:
        seconds = 20.0
    if duration <= 0:
        return None, None, 0, "不知道时长，选不了抽样点"

    starts = vmaf.sample_starts(duration, seconds, segments, fps=fps)
    span = min(seconds, duration)
    records = []
    total_bytes = 0
    with scratch.temp_dir(prefix="vcpilot_") as td:
        root = Path(td)
        for i, start in enumerate(starts):
            ref = root / f"ref{i}.mkv"
            dist = root / f"dist{i}.mkv"
            if log:
                log.info(f"[预演] 第 {i + 1}/{len(starts)} 段（crf="
                         f"{encode.fmt_crf(crf)}）")
            vmaf.extract_segment(tools.ffmpeg, src, start, span, ref,
                                 lossless_codec, rate=rate)
            try:
                encode.encode_sample(tools.ffmpeg, ref, crf, enc_cfg, dist)
                total_bytes += dist.stat().st_size
                score = _score_segment(tools, ref, dist, threshold, i + 1,
                                       start, log, model, pixels)
            finally:
                dist.unlink(missing_ok=True)
            if log:
                log.debug(f"[预演] 第 {i + 1} 段（{start:.1f}s 处）VMAF "
                          f"{score:.2f}")
            records.append((start, score))
    mean = sum(s for _t, s in records) / len(records)
    worst_t, worst = min(records, key=lambda r: r[1])
    bitrate = int(total_bytes * 8 / (span * len(records))) \
        if span > 0 and records else 0
    if floor > 0 and worst < floor:
        return mean, worst, bitrate, (
            f"{worst_t:.0f}s 处那段只有 VMAF {worst:.2f}，低于单段下限 "
            f"{floor}（各段：{_fmt_segments(records)}）"
        )
    if mean < threshold:
        return mean, worst, bitrate, (
            f"VMAF 均值 {mean:.2f} 低于阈值 {threshold}"
            f"（各段：{_fmt_segments(records)}）"
        )
    return mean, worst, bitrate, ""


def _decode_failure(errs) -> str:
    return "解码校验没过：" + "；".join(errs[:3])


def frame_pixels(info) -> int:
    """一帧多少像素，给 VMAF 按内存余量定线程数用；读不出来返回 0。"""
    return to_int(getattr(info, "width", 0)) * to_int(getattr(info, "height", 0))


def _decode_job(ffmpeg: str, out: Path, src: Path, log, stop_vmaf):
    """后台的解码校验。判了失败、或者自己出了异常，都让 VMAF 那边尽早停下：
    结论已经由解码定了，剩下的段白抽。"""
    try:
        errs = added_decode_errors(ffmpeg, out, src, log=log)
    except BaseException:
        stop_vmaf.set()
        raise
    if errs:
        stop_vmaf.set()
    return errs


def _in_background(fn, *args) -> concurrent.futures.Future:
    """在后台线程里跑 fn，返回 Future；异常（包括中断）原样存进 Future。

    守护线程：中断退出时它手上的 ffmpeg 已经被 terminate_all 杀掉，不能让
    解释器退出时还去等它。
    """
    fut = concurrent.futures.Future()

    def run():
        if not fut.set_running_or_notify_cancel():
            return
        try:
            fut.set_result(fn(*args))
        except BaseException as e:  # noqa: BLE001 - 原样交给等结果的一方
            fut.set_exception(e)

    threading.Thread(target=run, name="vc-decode-check", daemon=True).start()
    return fut


def _wait(fut, swallow: bool = False):
    """等后台任务的结果。

    带超时一轮轮地等，而不是一直阻塞在 result() 上：有的平台上阻塞在锁上的
    主线程收不到 Ctrl+C，串行模式下校验又正好跑在主线程里。
    """
    if fut is None:
        return None
    # 不能拿 result(timeout) 抛的 TimeoutError 判断「还没完」：任务自己抛出的
    # TimeoutError（含 errno 是 ETIMEDOUT 的 OSError，比如网络盘卡住）是同一个
    # 类，那样会把一个早就失败的任务当成没跑完，永远空转下去
    while not concurrent.futures.wait([fut], timeout=0.5).done:
        pass
    try:
        return fut.result()
    except Exception:
        if swallow:
            return None
        raise


def run_all(tools, src: Path, out: Path, orig_info, out_info, cfg,
            log=None, lossless_codec: str = "libx264",
            vmaf_available: bool = True, max_growth_ratio: float = 0.0):
    """跑完整校验链，任何硬失败抛 VerifyError；返回 (VMAF 均值, 最低段)。

    两个值都可能为 None（这个构建量不了 VMAF 时）。顺序是按代价排的：

    1. 时长 / 分辨率 / 流数量 / 体积 / 色彩与 HDR 元数据——只比 ffprobe 已经读
       出来的字段加一次 stat()，白给；
    2. 解码校验和 VMAF 抽检同时跑。解码校验把产物整个解一遍（产物报错时还要
       再解一遍源做基线），实测一部 1440p 电影约 7 分钟、只用到三四个核；VMAF
       抽检抽无损片段再逐帧打分。两边互不依赖，串着跑等于让大半个 CPU 闲着。

    第 1 步必须排在后面两步前面：体积没比源文件小、时长差太多这类结论，光看
    元数据就能下，没有理由先花十几分钟解码。实际踩过一次，一个 AV1 产物比 h264
    源还大，判它出局之前先白解了一遍全片。

    第 2 步的结论和串行时完全一样：两边都不过时报解码的错（以前解码不过就根本
    不会跑 VMAF）。解码先判了失败或出了异常，VMAF 量完手上那段就停；VMAF 先判了
    失败或出了异常，仍等解码出结论——解码的错优先，而且它不算永久失败，下次
    还会重试。可用内存装不下两边同时跑时（4 GB 的机器压 4K），退回串行：先解码，
    不过就不碰 VMAF。

    体积/收益和「分数量出来了但没达标」都抛 PermanentVerifyError：同样的片源
    和配置重跑必然同样结论，调用方据此让它下次直接跳过，而不是再烧几小时得到
    同一个答案。只有量不出分数（环境问题）才按普通失败重试。

    `vmaf_available` 是构建能力（caps 里有没有 libvmaf 滤镜），由调用方给。
    `max_growth_ratio` > 0 时体积闸门换成重封装口径：不要求变小，只要求
    增长不超过这个比例（见 check_growth）。
    """
    ok, msg = check_basic(orig_info, out_info, cfg)
    if not ok:
        raise VerifyError(msg)

    if max_growth_ratio > 0:
        ok, msg = check_growth(orig_info.size, out.stat().st_size,
                               max_growth_ratio)
    else:
        ok, msg = check_size(orig_info.size, out.stat().st_size, cfg)
    if not ok:
        raise PermanentVerifyError(msg)

    ok, msg = check_color(orig_info, out_info, cfg)
    if not ok:
        raise VerifyError(msg)

    pixels = frame_pixels(orig_info)
    stop_vmaf = threading.Event()
    decode_job = None
    if cfg["verify"].get("decode_check", True):
        vmaf_on = cfg["verify"].get("vmaf_enabled", True) and vmaf_available
        if vmaf_on and resources.decode_overlap_ok(pixels):
            decode_job = _in_background(_decode_job, tools.ffmpeg, out, src,
                                        log, stop_vmaf)
        else:
            # 内存装不下两边同时跑（或者根本不跑 VMAF）：先解码，不过就不碰 VMAF
            if vmaf_on and log:
                log.info(f"[校验] {em(src.name)}：可用内存不够让解码和 VMAF "
                         f"同时跑，先解码再抽检")
            errs = added_decode_errors(tools.ffmpeg, out, src, log=log)
            if errs:
                raise VerifyError(_decode_failure(errs))
    try:
        mean, worst, msg = vmaf_spot_check(
            tools, src, out, orig_info.duration, cfg, log=log,
            fps=getattr(orig_info, "encode_fps", orig_info.fps),
            rate=getattr(orig_info, "encode_rate", ""),
            lossless_codec=lossless_codec,
            model=vmaf_model(orig_info, cfg),
            pixels=pixels,
            abort=stop_vmaf)
    except KeyboardInterrupt:
        # 中断：杀掉所有 ffmpeg（调用方也会再杀一遍），不等解码出结论。但要给
        # 后台线程一两秒收尸：Windows 上进程被杀不是立刻生效，它还开着产物时
        # 调用方去删临时文件会撞上共享冲突，留下一个删不掉的 .tmp.mkv
        if decode_job is not None:
            proc.terminate_all()
            concurrent.futures.wait([decode_job], timeout=2)
        raise
    except BaseException as exc:
        # 别的意外：先让解码收完尾，免得下一个文件已经开工了，这边还有一个
        # 全片解码在后台跑。解码判了失败、或者自己也出了异常，都报解码那边的
        # 结论，和串行时一样
        errs = _wait(decode_job, swallow=True)
        if errs:
            raise VerifyError(_decode_failure(errs)) from exc
        if decode_job is not None and decode_job.exception() is not None:
            raise decode_job.exception() from exc
        raise
    errs = _wait(decode_job)
    if errs:
        raise VerifyError(_decode_failure(errs))

    if msg and mean is None:
        # 「量不出来」分两种，后果差了一个量级：
        #
        # 构建里根本没有 libvmaf——每个文件都一样，谁也拿不到分数，硬失败就等于
        # 这个工具在这台机器上不能用。这种降级为告警。
        #
        # 有 libvmaf 却在这个文件上失败——抽样写不下去（临时目录满了）、片段解不
        # 开、libvmaf 中途崩掉。这种必须硬失败：画质是这个工具唯一的承诺，量不出
        # 来就不能说"通过"，尤其是 --delete-original 会跟着把原文件删掉。实际
        # 踩过一次：一个 4K 片源抽到第 3/5 段时抽样失败，其余检查放行，原文件
        # 就这么没了，而全片画质从来没被量过。
        if vmaf_available:
            raise VerifyError(f"量不出 VMAF，不能确认画质（{msg}）")
        if log:
            log.warning(f"{em(src.name)}：这个 ffmpeg 构建没有 libvmaf，"
                        f"量不了画质（{msg}），其余检查已通过，继续")
    elif msg:
        # 分数已经量出来了，只是没达标：结论由片源和配置决定，重跑必然还是
        # 同一个数。日志里一个文件因此反复重试了 5 次、每次白编一两个小时。
        # 「量不出 VMAF」走的是上面 mean is None 的分支，仍然按环境问题重试。
        raise PermanentVerifyError(msg)
    return mean, worst
