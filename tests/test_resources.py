import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401 - 把项目根目录放进 sys.path

from vcompress import resources

GIB = 1024 ** 3


class CgroupTests(unittest.TestCase):
    """容器和 systemd 的配额：只看 os.cpu_count() 会按宿主机的核数开线程。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "cgroup"
        self.root.mkdir()
        self.self_cgroup = Path(self.tmp.name) / "self_cgroup"

    def write(self, rel: str, text: str):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="ascii")

    def cpu(self):
        return resources.cgroup_cpu_limit(self.root, self.self_cgroup)

    def mem(self):
        return resources.cgroup_memory_headroom(self.root, self.self_cgroup)

    def test_no_cgroup_means_no_limit(self):
        self.assertIsNone(self.cpu())
        self.assertIsNone(self.mem())

    def test_v2_quota_is_found_on_an_ancestor(self):
        """限额可以设在任何一级（slice、容器根），生效的是最紧的那个。"""
        self.self_cgroup.write_text("0::/user.slice/app.scope\n")
        self.write("user.slice/app.scope/cpu.max", "max 100000")
        self.write("user.slice/cpu.max", "150000 100000")
        self.write("cpu.max", "400000 100000")
        self.assertAlmostEqual(self.cpu(), 1.5)

    def test_v2_unlimited_quota_is_ignored(self):
        self.self_cgroup.write_text("0::/\n")
        self.write("cpu.max", "max 100000")
        self.assertIsNone(self.cpu())

    def test_v1_quota(self):
        self.write("cpu/cpu.cfs_quota_us", "200000")
        self.write("cpu/cpu.cfs_period_us", "100000")
        self.assertAlmostEqual(self.cpu(), 2.0)

    def test_v1_minus_one_means_unlimited(self):
        self.write("cpu,cpuacct/cpu.cfs_quota_us", "-1")
        self.write("cpu,cpuacct/cpu.cfs_period_us", "100000")
        self.assertIsNone(self.cpu())

    def test_garbage_is_ignored(self):
        self.self_cgroup.write_text("0::/\n")
        self.write("cpu.max", "lots 0")
        self.write("memory.max", "much")
        self.write("memory.current", "1")
        self.assertIsNone(self.cpu())
        self.assertIsNone(self.mem())

    def test_v2_memory_headroom_is_limit_minus_usage(self):
        self.self_cgroup.write_text("0::/docker\n")
        self.write("docker/memory.max", str(4 * GIB))
        self.write("docker/memory.current", str(1 * GIB))
        self.assertEqual(self.mem(), 3 * GIB)

    def test_v2_unlimited_memory(self):
        self.self_cgroup.write_text("0::/\n")
        self.write("memory.max", "max")
        self.write("memory.current", str(GIB))
        self.assertIsNone(self.mem())

    def test_v1_huge_limit_means_unlimited(self):
        self.write("memory/memory.limit_in_bytes", "9223372036854771712")
        self.write("memory/memory.usage_in_bytes", str(GIB))
        self.assertIsNone(self.mem())

    def test_v2_page_cache_does_not_count_as_used(self):
        """读完源文件和产物后页缓存能有几个 G，那是可回收的，不能当成用掉了。"""
        self.self_cgroup.write_text("0::/docker\n")
        self.write("docker/memory.max", str(3 * GIB))
        self.write("docker/memory.current", str(2 * GIB))
        self.write("docker/memory.stat",
                   f"anon 1048576\nfile {2 * GIB}\n"
                   f"inactive_file {2 * GIB - GIB // 4}\n")
        self.assertEqual(self.mem(), 3 * GIB - GIB // 4)

    def test_v1_page_cache_does_not_count_as_used(self):
        self.write("memory/memory.limit_in_bytes", str(3 * GIB))
        self.write("memory/memory.usage_in_bytes", str(2 * GIB))
        self.write("memory/memory.stat",
                   f"cache {2 * GIB}\ntotal_inactive_file {GIB}\n")
        self.assertEqual(self.mem(), 2 * GIB)

    def test_v1_limits_on_a_systemd_unit_are_found(self):
        """宿主机上 systemd 把限额设在服务那一级，不在层级根上。"""
        self.self_cgroup.write_text(
            "4:cpu,cpuacct:/system.slice/vc.service\n"
            "9:memory:/system.slice/vc.service\n")
        self.write("cpu,cpuacct/cpu.cfs_quota_us", "-1")
        self.write("cpu,cpuacct/cpu.cfs_period_us", "100000")
        self.write("cpu,cpuacct/system.slice/vc.service/cpu.cfs_quota_us",
                   "300000")
        self.write("cpu,cpuacct/system.slice/vc.service/cpu.cfs_period_us",
                   "100000")
        self.write("memory/system.slice/vc.service/memory.limit_in_bytes",
                   str(2 * GIB))
        self.write("memory/system.slice/vc.service/memory.usage_in_bytes",
                   str(GIB))
        self.assertAlmostEqual(self.cpu(), 3.0)
        self.assertEqual(self.mem(), GIB)

    def test_v1_container_path_missing_under_the_mount_falls_back_up(self):
        """没开 cgroupns 的老容器：路径是宿主机视角的 /docker/<id>，挂载点下
        不存在，往上走到挂载点本身——那就是容器自己那一级。"""
        self.self_cgroup.write_text("4:cpu,cpuacct:/docker/abc123\n")
        self.write("cpu,cpuacct/cpu.cfs_quota_us", "150000")
        self.write("cpu,cpuacct/cpu.cfs_period_us", "100000")
        self.assertAlmostEqual(self.cpu(), 1.5)

    def test_v1_memory_limit(self):
        self.write("memory/memory.limit_in_bytes", str(2 * GIB))
        self.write("memory/memory.usage_in_bytes", str(GIB // 2))
        self.assertEqual(self.mem(), GIB + GIB // 2)


class MeminfoTests(unittest.TestCase):
    def test_mem_available_is_read_in_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "meminfo"
            path.write_text("MemTotal: 16000000 kB\n"
                            "MemFree:    500000 kB\n"
                            "MemAvailable: 7000000 kB\n")
            self.assertEqual(resources._meminfo_available(path),
                             7_000_000 * 1024)

    def test_missing_field(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "meminfo"
            path.write_text("MemTotal: 16000000 kB\n")
            self.assertIsNone(resources._meminfo_available(path))
            self.assertIsNone(resources._meminfo_available(Path(td) / "x"))

    def test_windows_path_degrades_gracefully_elsewhere(self):
        """没有 kernel32 的系统上走到 Windows 分支，也只是「读不出来」。"""
        with mock.patch.object(resources.sys, "platform", "win32"):
            avail = resources.available_memory()
        if sys.platform != "win32":
            self.assertIsNone(avail)

    def test_platforms_without_mem_available_use_half_of_physical(self):
        with mock.patch.object(resources.sys, "platform", "darwin"), \
                mock.patch.object(resources.os, "sysconf", create=True,
                                  side_effect=lambda k: {
                                      "SC_PHYS_PAGES": 4 * 1024 * 1024,
                                      "SC_PAGE_SIZE": 4096}[k]):
            self.assertEqual(resources.available_memory(), 8 * GIB)

    def test_this_machine_answers_something_sane(self):
        avail = resources.available_memory()
        if avail is not None:
            self.assertGreater(avail, 0)
        self.assertGreaterEqual(resources.usable_cpus(), 1)


class UsableCpuTests(unittest.TestCase):
    def test_container_quota_caps_the_host_count(self):
        """2 核配额的容器里不能按宿主机的 64 核开线程。"""
        with mock.patch.object(resources.os, "process_cpu_count",
                               return_value=64, create=True), \
                mock.patch.object(resources.sys, "platform", "linux"), \
                mock.patch.object(resources, "cgroup_cpu_limit",
                                  return_value=1.5):
            self.assertEqual(resources.usable_cpus(), 2)

    def test_affinity_is_preferred_over_the_machine_total(self):
        with mock.patch.object(resources.os, "process_cpu_count", None,
                               create=True), \
                mock.patch.object(resources.os, "sched_getaffinity",
                                  return_value={0, 1, 2}, create=True), \
                mock.patch.object(resources.os, "cpu_count", return_value=32), \
                mock.patch.object(resources.sys, "platform", "linux"), \
                mock.patch.object(resources, "cgroup_cpu_limit",
                                  return_value=None):
            self.assertEqual(resources.usable_cpus(), 3)

    def test_cgroups_are_not_consulted_off_linux(self):
        with mock.patch.object(resources.os, "process_cpu_count",
                               return_value=8, create=True), \
                mock.patch.object(resources.sys, "platform", "win32"), \
                mock.patch.object(resources, "cgroup_cpu_limit",
                                  side_effect=AssertionError("linux only")):
            self.assertEqual(resources.usable_cpus(), 8)

    def test_unknown_count_is_one(self):
        with mock.patch.object(resources.os, "process_cpu_count",
                               return_value=None, create=True), \
                mock.patch.object(resources.os, "sched_getaffinity",
                                  side_effect=OSError, create=True), \
                mock.patch.object(resources.os, "cpu_count",
                                  return_value=None), \
                mock.patch.object(resources.sys, "platform", "darwin"):
            self.assertEqual(resources.usable_cpus(), 1)


class VmafThreadTests(unittest.TestCase):
    """线程数按 CPU ÷ 同时处理的文件数、内存余量和分辨率定，换台机器不会开出 OOM。"""

    def setUp(self):
        self.addCleanup(resources.configure, 0, False)
        self.cpus = 20
        self.mem = 16 * GIB
        patches = [
            mock.patch.object(resources, "usable_cpus",
                              side_effect=lambda: self.cpus),
            mock.patch.object(resources, "available_memory",
                              side_effect=lambda: self.mem),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        resources.configure()

    def test_unconfigured_stays_single_threaded(self):
        """没调过 configure 就不知道 ffmpeg 认不认 n_threads：单线程最安全。"""
        resources.configure(0, False)
        self.assertEqual(resources.vmaf_threads(1920 * 1080), 1)

    def test_auto_is_capped(self):
        self.assertEqual(resources.vmaf_threads(1920 * 1080),
                         resources.VMAF_MAX_AUTO_THREADS)

    def test_cpus_are_shared_between_files(self):
        self.assertEqual(resources.vmaf_threads(1920 * 1080, files=4), 5)

    def test_share_follows_the_files_being_processed_right_now(self):
        """批次收尾只剩一个文件时它拿到整台机器，而不是启动时定死的 1/N。"""
        with resources.busy(), resources.busy(), resources.busy(), \
                resources.busy():
            self.assertEqual(resources.active_files(), 4)
            self.assertEqual(resources.vmaf_threads(1920 * 1080), 5)
        with resources.busy():
            self.assertEqual(resources.vmaf_threads(1920 * 1080),
                             resources.VMAF_MAX_AUTO_THREADS)
        self.assertEqual(resources.active_files(), 1)

    def test_busy_is_released_on_errors(self):
        with self.assertRaises(RuntimeError):
            with resources.busy():
                raise RuntimeError("boom")
        self.assertEqual(resources._active, 0)

    def test_small_machine_gets_what_it_has(self):
        self.cpus = 2
        self.assertEqual(resources.vmaf_threads(1920 * 1080), 2)

    def test_more_files_than_cpus_still_gets_one(self):
        self.cpus = 2
        self.assertEqual(resources.vmaf_threads(1920 * 1080, files=8), 1)

    def test_4k_on_a_tight_machine_falls_back_to_one_thread(self):
        """4K 每个线程约 400 MB：4 GB 余量只拿一半，连基础开销都快不够了。"""
        self.mem = 4 * GIB
        self.assertEqual(resources.vmaf_threads(3840 * 2160), 1)

    def test_1080p_on_the_same_machine_is_not_starved(self):
        self.mem = 4 * GIB
        self.assertEqual(resources.vmaf_threads(1920 * 1080),
                         resources.VMAF_MAX_AUTO_THREADS)

    def test_memory_limits_before_the_cap(self):
        self.mem = 8 * GIB
        # 4K：4096 MB 的一半预算，扣掉 ~1990 MB 基础，再按 ~398 MB/线程分
        self.assertEqual(resources.vmaf_threads(3840 * 2160), 5)

    def test_unknown_resolution_is_treated_as_4k(self):
        self.mem = 8 * GIB
        self.assertEqual(resources.vmaf_threads(0),
                         resources.vmaf_threads(3840 * 2160))

    def test_unknown_memory_only_uses_the_cpu_rule(self):
        self.mem = None
        self.cpus = 6
        self.assertEqual(resources.vmaf_threads(3840 * 2160), 6)

    def test_explicit_setting_is_used_as_is(self):
        """用户显式写了线程数就原样用，哪怕内存看起来不够。"""
        self.mem = 1 * GIB
        resources.configure(vmaf_threads=12)
        self.assertEqual(resources.vmaf_threads(3840 * 2160, files=4), 12)
        self.assertFalse(resources.explicit_threads_ignored())

    def test_explicit_setting_cannot_force_an_unsupported_option(self):
        resources.configure(vmaf_threads=12, vmaf_threads_supported=False)
        self.assertEqual(resources.vmaf_threads(1920 * 1080), 1)
        self.assertTrue(resources.explicit_threads_ignored())

    def test_describe_mentions_what_was_detected(self):
        text = resources.describe(2)
        self.assertIn("可用 CPU 20 个", text)
        self.assertIn("16.0 GB", text)
        self.assertIn("并发上限 2", text)


class DecodeOverlapTests(unittest.TestCase):
    """解码和 VMAF 同时跑时峰值是两者之和，内存装不下就该退回串行。"""

    def setUp(self):
        self.mem = 16 * GIB
        p = mock.patch.object(resources, "available_memory",
                              side_effect=lambda: self.mem)
        p.start()
        self.addCleanup(p.stop)

    def test_plenty_of_memory_overlaps(self):
        self.assertTrue(resources.decode_overlap_ok(3840 * 2160))

    def test_4k_on_a_4gb_machine_runs_serially(self):
        self.mem = 4 * GIB
        self.assertFalse(resources.decode_overlap_ok(3840 * 2160))
        self.assertTrue(resources.decode_overlap_ok(1920 * 1080))

    def test_files_share_the_budget(self):
        self.mem = 8 * GIB
        self.assertTrue(resources.decode_overlap_ok(3840 * 2160, files=1))
        self.assertFalse(resources.decode_overlap_ok(3840 * 2160, files=2))

    def test_explicit_thread_count_is_priced_in(self):
        """显式线程数不会再按内存收紧，能不能并行得按它实打实地算。"""
        self.addCleanup(resources.configure, 0, False)
        self.mem = 14 * GIB  # 一半是 7 GiB
        resources.configure(vmaf_threads=0, vmaf_threads_supported=True)
        self.assertTrue(resources.decode_overlap_ok(3840 * 2160))
        resources.configure(vmaf_threads=12, vmaf_threads_supported=True)
        self.assertFalse(resources.decode_overlap_ok(3840 * 2160))

    def test_unknown_memory_overlaps(self):
        self.mem = None
        self.assertTrue(resources.decode_overlap_ok(3840 * 2160))


class WindowsAffinityTests(unittest.TestCase):
    """os.process_cpu_count 在 Windows 上就是 cpu_count，亲和性得自己问。"""

    def test_pinned_process_counts_its_mask(self):
        self.assertEqual(resources._affinity_from_masks(0b11, 0xFFFF, 16), 2)

    def test_multiple_processor_groups_make_the_mask_meaningless(self):
        """掩码只描述一个处理器组：128 核的机器上它最多 64 位。"""
        self.assertIsNone(resources._affinity_from_masks(
            (1 << 64) - 1, (1 << 64) - 1, 128))

    def test_empty_masks_are_ignored(self):
        self.assertIsNone(resources._affinity_from_masks(0, 0xFF, 8))

    def test_affinity_tightens_the_count_on_windows(self):
        with mock.patch.object(resources.os, "process_cpu_count",
                               return_value=16, create=True), \
                mock.patch.object(resources.sys, "platform", "win32"), \
                mock.patch.object(resources, "_windows_affinity_count",
                                  return_value=2):
            self.assertEqual(resources.usable_cpus(), 2)

    def test_affinity_query_degrades_gracefully_elsewhere(self):
        if sys.platform != "win32":
            self.assertIsNone(resources._windows_affinity_count())


if __name__ == "__main__":
    unittest.main()
