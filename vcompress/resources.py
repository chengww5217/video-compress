"""这台机器能给多少资源：可用 CPU、可用内存，以及按此定的 VMAF 线程数。

单独成模块、做成进程级设置的理由和 scratch 一样：线程预算横跨自适应搜索、
编码前预演和产物校验三处，却只取决于机器和并发数，穿成参数要在一串函数
签名里传一路。

探测要照顾到不同的机器，只看 os.cpu_count() 是不够的：

- CPU：先认进程的 CPU 亲和性——Linux 的 taskset、Windows 的 start /affinity
  （单处理器组的机器）、Python 3.13+ 的 PYTHON_CPU_COUNT；再按 Linux cgroup
  的 CPU 配额收紧（Docker --cpus、systemd CPUQuota）。不收紧的话，跑在 2 核
  配额容器里的进程会按宿主机的 64 核开线程。macOS 没有进程亲和性，按全部 CPU 算。
- 内存：Linux 读 /proc/meminfo 的 MemAvailable，再和 cgroup 的内存限额取小；
  Windows 调 GlobalMemoryStatusEx；其余平台（macOS、BSD）没有现成的「可用
  内存」，按物理内存的一半估。都读不出来时返回 None，调用方只按 CPU 定。

每次要用时现读，不缓存：并发跑的另一个文件可能刚开始一个占好几 G 的编码，
按启动时的余量开线程就会把机器推进 OOM。CPU 和内存也按「此刻同时在处理几个
文件」分（见 busy()），批次收尾只剩一个文件时它拿到整台机器。
"""

import contextlib
import math
import os
import sys
import threading
from pathlib import Path

MIB = 1024 * 1024

CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_SELF_CGROUP = Path("/proc/self/cgroup")
PROC_MEMINFO = Path("/proc/meminfo")

# cgroup v1 用一个接近 2^63 的数表示「不限」
_V1_UNLIMITED = 1 << 60

# v1 的控制器挂在哪个目录：cpu 常和 cpuacct 合挂，名字两种顺序都见过
_V1_MOUNTS = {
    "cpu": ("cpu", "cpu,cpuacct", "cpuacct,cpu"),
    "memory": ("memory",),
}


# ------------------------------------------------------------------ cgroup

def _read(path: Path) -> "str | None":
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _parts(rel: str) -> list:
    return [p for p in rel.strip().strip("/").split("/") if p and p != ".."]


def _walk_up(base: Path, parts: list) -> list:
    """base/parts 及其所有祖先，从叶子到 base 本身。"""
    return [base.joinpath(*parts[:i]) for i in range(len(parts), -1, -1)]


def _v2_dirs(root: Path = CGROUP_ROOT,
             self_cgroup: Path = PROC_SELF_CGROUP) -> list:
    """本进程所在的 cgroup v2 目录及其所有祖先，从叶子到根。

    限额可以设在任何一级（systemd 的 slice、容器的根），生效的是最紧的那个，
    所以要逐级往上看。不是 v2 时返回空列表。
    """
    for line in (_read(self_cgroup) or "").splitlines():
        if line.startswith("0::"):
            return _walk_up(root, _parts(line[3:]))
    return []


def _v1_dirs(controller: str, root: Path = CGROUP_ROOT,
             self_cgroup: Path = PROC_SELF_CGROUP) -> list:
    """cgroup v1 某个控制器下本进程所在的目录及其祖先，从叶子到层级根。

    宿主机上 systemd 把服务放在 system.slice/xxx.service 这样的子目录里，限额
    也设在那；容器里挂进来的就是容器自己那一级，/proc/self/cgroup 里的路径
    在挂载点下面不存在。逐级往上走两种情况都能落到对的目录。
    """
    parts = []
    for line in (_read(self_cgroup) or "").splitlines():
        fields = line.split(":", 2)
        if len(fields) == 3 and controller in fields[1].split(","):
            parts = _parts(fields[2])
            break
    for name in _V1_MOUNTS.get(controller, (controller,)):
        base = root / name
        if base.is_dir():
            return _walk_up(base, parts)
    return []


def _stat_value(path: Path, key: str) -> int:
    """从 memory.stat 里取一个计数，没有就当 0。"""
    for line in (_read(path) or "").splitlines():
        name, _, value = line.partition(" ")
        if name == key:
            try:
                return int(value)
            except ValueError:
                return 0
    return 0


def cgroup_cpu_limit(root: Path = CGROUP_ROOT,
                     self_cgroup: Path = PROC_SELF_CGROUP) -> "float | None":
    """cgroup 给的 CPU 配额（单位：核），没有限额返回 None。"""
    limits = []
    for d in _v2_dirs(root, self_cgroup):
        quota, _, period = (_read(d / "cpu.max") or "").partition(" ")
        try:
            if quota and quota != "max" and float(period) > 0:
                limits.append(float(quota) / float(period))
        except ValueError:
            continue
    for d in _v1_dirs("cpu", root, self_cgroup):
        quota = _read(d / "cpu.cfs_quota_us")
        period = _read(d / "cpu.cfs_period_us")
        try:
            if quota and period and int(quota) > 0 and int(period) > 0:
                limits.append(int(quota) / int(period))
        except ValueError:
            continue
    return min(limits) if limits else None


def cgroup_memory_headroom(root: Path = CGROUP_ROOT,
                           self_cgroup: Path = PROC_SELF_CGROUP) -> "int | None":
    """cgroup 内存限额还剩多少字节，没有限额返回 None。

    用量要扣掉可回收的页缓存（inactive_file），和 Docker、kubelet 的算法一样。
    直接拿 memory.current 算是错的：这个工具要把源文件和产物各读一遍，几个 G
    的页缓存全记在用量里，限额 3G 的容器读完一个 2 GB 文件，余量就从 3 GB
    掉到 1.4 GB，VMAF 被压到单线程——实际一点内存都没用。
    """
    room = []
    for d in _v2_dirs(root, self_cgroup):
        limit = _read(d / "memory.max")
        used = _read(d / "memory.current")
        if not limit or limit == "max" or used is None:
            continue
        try:
            working = max(0, int(used) - _stat_value(d / "memory.stat",
                                                     "inactive_file"))
            room.append(max(0, int(limit) - working))
        except ValueError:
            continue
    for d in _v1_dirs("memory", root, self_cgroup):
        limit = _read(d / "memory.limit_in_bytes")
        used = _read(d / "memory.usage_in_bytes")
        try:
            if limit and used and int(limit) < _V1_UNLIMITED:
                working = max(0, int(used) - _stat_value(
                    d / "memory.stat", "total_inactive_file"))
                room.append(max(0, int(limit) - working))
        except ValueError:
            continue
    return min(room) if room else None


# --------------------------------------------------------------------- CPU

def _affinity_from_masks(proc_mask: int, sys_mask: int, total: int):
    """Windows 亲和性掩码里有几个 CPU；掩码不可信时返回 None。

    掩码只描述一个处理器组（最多 64 个逻辑 CPU）。系统掩码比全部 CPU 少，
    说明这台机器有多个处理器组，进程掩码说明不了全局，不用它。
    """
    n = bin(proc_mask).count("1")
    system = bin(sys_mask).count("1")
    if n <= 0 or system <= 0 or (total and system < total):
        return None
    return n


def _windows_affinity_count() -> "int | None":
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.GetProcessAffinityMask.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
            ctypes.POINTER(ctypes.c_size_t)]
        proc_mask = ctypes.c_size_t()
        sys_mask = ctypes.c_size_t()
        if not k32.GetProcessAffinityMask(k32.GetCurrentProcess(),
                                          ctypes.byref(proc_mask),
                                          ctypes.byref(sys_mask)):
            return None
        return _affinity_from_masks(proc_mask.value, sys_mask.value,
                                    os.cpu_count() or 0)
    except (AttributeError, OSError, ValueError):
        return None


def usable_cpus() -> int:
    """这个进程实际能用的逻辑 CPU 数，至少是 1。"""
    n = None
    getter = getattr(os, "process_cpu_count", None)  # Python 3.13+
    if getter is not None:
        n = getter()
    if not n and hasattr(os, "sched_getaffinity"):
        try:
            n = len(os.sched_getaffinity(0))
        except OSError:
            n = None
    if not n:
        n = os.cpu_count() or 1
    if sys.platform == "win32":
        # os.process_cpu_count 在 Windows 上就是 cpu_count，不看亲和性
        pinned = _windows_affinity_count()
        if pinned:
            n = min(n, pinned)
    elif sys.platform.startswith("linux"):
        quota = cgroup_cpu_limit()
        if quota:
            n = min(n, max(1, math.ceil(quota)))
    return max(1, int(n))


# -------------------------------------------------------------------- 内存

def _meminfo_available(path: Path = PROC_MEMINFO) -> "int | None":
    for line in (_read(path) or "").splitlines():
        if line.startswith("MemAvailable:"):
            try:
                return int(line.split()[1]) * 1024
            except (IndexError, ValueError):
                return None
    return None


def _windows_available() -> "int | None":
    try:
        import ctypes

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(MemoryStatusEx)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullAvailPhys)
    except (AttributeError, OSError, ValueError):
        pass
    return None


def _half_of_physical() -> "int | None":
    """没有「可用内存」接口的平台：按物理内存的一半估。

    macOS 会把空闲内存几乎全拿去当缓存，「空闲页」常年只剩几百 MB，按它算
    会把线程数压到 1；物理内存的一半是个保守又不至于饿死的估计。
    """
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return None
    if pages <= 0 or size <= 0:
        return None
    return pages * size // 2


def available_memory() -> "int | None":
    """现在还能用多少字节内存；读不出来返回 None。"""
    if sys.platform.startswith("linux"):
        values = [v for v in (_meminfo_available(), cgroup_memory_headroom())
                  if v is not None]
        return min(values) if values else _half_of_physical()
    if sys.platform == "win32":
        return _windows_available()
    return _half_of_physical()


# ------------------------------------------------------- 同时在处理几个文件

_active = 0
_active_lock = threading.Lock()


@contextlib.contextmanager
def busy():
    """标记「有一个文件正在处理」；CPU 和内存按此刻同时在处理的文件数分。

    启动时按 --workers 定死的话，批次收尾只剩一个文件时它仍只拿 1/N。
    """
    global _active
    with _active_lock:
        _active += 1
    try:
        yield
    finally:
        with _active_lock:
            _active -= 1


def active_files() -> int:
    """此刻同时在处理几个文件，至少按 1 算。"""
    with _active_lock:
        return max(1, _active)


# --------------------------------------------------------------- VMAF 线程

# libvmaf 的 n_threads 默认是 0，也就是单线程。实测（i7-12700，后台还压着一个
# 编码）8s 的 1440p 片段：单线程 47.3s，8 线程 10.8s；1080p：27.8s -> 6.65s，
# 分数一位不差。
#
# 自动档最多开 8 个：再往上，ffmpeg 这边解两路输入、往 libvmaf 拷帧是单线程的，
# 收益很快变平（按 8 线程 4.2 倍反推，16 线程也只到 5.5 倍左右），内存却是
# 线性涨的。想在核多的机器上开更多，配置里显式写 [verify] vmaf_threads。
VMAF_MAX_AUTO_THREADS = 8

# 内存模型：总量 ≈ 每百万像素 (基础 + 线程数 × 每线程)。实测 1080p 8-bit 和
# 1440p 10-bit 两组数都落在 222~229 MB/MP 基础、44 MB/MP 每线程，这里各留
# 一点余量。4K 按这个算：基础约 2 GB，每多一个线程多 400 MB。
VMAF_MEM_BASE_PER_MP = 240 * MIB
VMAF_MEM_PER_THREAD_PER_MP = 48 * MIB
# 全片解码校验（dav1d）的内存：实测 1440p 10-bit 334 MB，约 90 MB/MP
DECODE_MEM_PER_MP = 100 * MIB
# 只拿当前可用内存的一半：同时可能还有另一个文件的编码在长内存
VMAF_MEM_SHARE = 0.5
# 不知道分辨率时按 4K 估，宁可少开几个线程
ASSUMED_PIXELS = 3840 * 2160

_vmaf_threads = 0
# 没调过 configure() 时（测试、被当库直接调用）不知道 ffmpeg 认不认 n_threads，
# 按单线程走：慢一点，但不会让老构建的 libvmaf 滤镜直接报错
_vmaf_threads_supported = False


def configure(vmaf_threads: int = 0,
              vmaf_threads_supported: bool = True) -> None:
    """进程级设置，cli 启动时调一次。

    vmaf_threads > 0 表示用户显式指定，原样使用，不再按 CPU/内存收紧。
    vmaf_threads_supported=False 表示这个 ffmpeg 的 libvmaf 滤镜没有
    n_threads 选项（很老的构建），这时一律单线程，免得滤镜直接报错。
    """
    global _vmaf_threads, _vmaf_threads_supported
    _vmaf_threads = max(0, int(vmaf_threads))
    _vmaf_threads_supported = bool(vmaf_threads_supported)


def _megapixels(pixels: int) -> float:
    return (pixels if pixels > 0 else ASSUMED_PIXELS) / 1e6


def _memory_budget(files: int) -> "float | None":
    """这一个文件能拿多少字节内存；读不出可用内存时返回 None。"""
    avail = available_memory()
    if avail is None:
        return None
    return avail * VMAF_MEM_SHARE / files


def vmaf_threads(pixels: int = 0, files: "int | None" = None) -> int:
    """一次 libvmaf 打分该开几个线程；1 表示单线程（不传 n_threads）。

    pixels 是一帧的像素数（宽 × 高），用来估内存；不知道就给 0。
    files 是按几个文件分资源，默认取此刻同时在处理的文件数。
    """
    if not _vmaf_threads_supported:
        return 1
    if _vmaf_threads > 0:
        return _vmaf_threads
    files = active_files() if files is None else max(1, int(files))
    n = min(VMAF_MAX_AUTO_THREADS, max(1, usable_cpus() // files))
    budget = _memory_budget(files)
    if budget is not None:
        mp = _megapixels(pixels)
        budget -= mp * VMAF_MEM_BASE_PER_MP
        n = min(n, max(1, int(budget // (mp * VMAF_MEM_PER_THREAD_PER_MP))))
    return max(1, n)


def decode_overlap_ok(pixels: int = 0, files: "int | None" = None) -> bool:
    """内存够不够让全片解码校验和 VMAF 抽检同时跑。

    同时跑时峰值是两者之和，串着跑是两者取大。余量装不下「解码 + VMAF 基础
    开销 + 一个线程」就该退回串行——4 GB 的机器压 4K 时，并行省下的几分钟
    换来的是 OOM，而 OOM 不算永久失败，下次又要重编几个小时。读不出可用内存
    时按够算，和线程数那边只按 CPU 定是同一个口径。
    """
    files = active_files() if files is None else max(1, int(files))
    budget = _memory_budget(files)
    if budget is None:
        return True
    # 自动档按一个线程算：打分时线程数是现算的，解码占掉的内存会让它自己少开。
    # 显式指定的线程数不会收紧，得按它实打实地算
    threads = (_vmaf_threads
               if _vmaf_threads > 0 and _vmaf_threads_supported else 1)
    mp = _megapixels(pixels)
    need = mp * (DECODE_MEM_PER_MP + VMAF_MEM_BASE_PER_MP
                 + threads * VMAF_MEM_PER_THREAD_PER_MP)
    return budget >= need


def explicit_threads_ignored() -> bool:
    """用户显式写了线程数，但这个 libvmaf 不认 n_threads、只能单线程。"""
    return _vmaf_threads > 0 and not _vmaf_threads_supported


def describe(workers: int = 1) -> str:
    """一行人话，写进日志，事后能看出这台机器被认成了什么样。"""
    avail = available_memory()
    mem = f"{avail / 1024 ** 3:.1f} GB" if avail is not None else "读不出来"
    if not _vmaf_threads_supported:
        threads = "单线程（这个 libvmaf 不支持 n_threads）"
    elif _vmaf_threads > 0:
        threads = f"{_vmaf_threads}（配置指定）"
    else:
        threads = (f"自动，{workers} 个文件同时处理时 1080p 下 "
                   f"{vmaf_threads(1920 * 1080, files=workers)}")
    return (f"可用 CPU {usable_cpus()} 个，可用内存 {mem}，"
            f"并发上限 {workers}，VMAF 线程 {threads}")
