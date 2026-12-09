import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import logging
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

import helpers
from helpers import make_cfg, make_info

from vcompress import encode, proc, resources, verify, vmaf
from vcompress.verify import check_basic, check_color, check_size, count_decode_errors


class CheckColorTests(unittest.TestCase):
    """色彩/HDR 元数据丢失是 VMAF 测不出来的「视觉有损」，必须单独拦。"""

    def setUp(self):
        self.cfg = make_cfg()

    def hdr_info(self, **kw):
        base = dict(color_primaries="bt2020", color_transfer="smpte2084",
                    color_space="bt2020nc", color_range="tv",
                    hdr_metadata=["content-light-level", "mastering-display"])
        base.update(kw)
        return make_info(**base)

    def test_identical_metadata_passes(self):
        ok, msg = check_color(self.hdr_info(), self.hdr_info(), self.cfg)
        self.assertTrue(ok, msg)

    def test_lost_transfer_fails(self):
        out = self.hdr_info(color_transfer="")
        ok, msg = check_color(self.hdr_info(), out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("transfer smpte2084 -> 未标注", msg)

    def test_changed_primaries_fails(self):
        out = self.hdr_info(color_primaries="bt709")
        ok, msg = check_color(self.hdr_info(), out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("primaries bt2020 -> bt709", msg)

    def test_lost_mastering_display_fails(self):
        out = self.hdr_info(hdr_metadata=["content-light-level"])
        ok, msg = check_color(self.hdr_info(), out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("丢了 mastering-display", msg)

    def test_untagged_source_gaining_defaults_is_fine(self):
        """源本来没标，编码器补了默认值，不算退化。"""
        orig = make_info(color_primaries="", color_transfer="",
                         color_space="", color_range="")
        out = self.hdr_info(hdr_metadata=[])
        ok, msg = check_color(orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_rgb_matrix_on_subsampled_source_is_not_required(self):
        """yuvj420p 上标 gbr 本来就不合法，AV1 4:2:0 也装不下，清掉不算退化。"""
        orig = make_info(color_space="gbr", pix_fmt="yuvj420p")
        out = make_info(color_space="", pix_fmt="yuv420p10le")
        ok, msg = check_color(orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_rgb_matrix_on_a_format_that_can_carry_it_is_still_required(self):
        orig = make_info(color_space="gbr", pix_fmt="gbrp10le")
        out = make_info(color_space="", pix_fmt="gbrp10le")
        ok, msg = check_color(orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("matrix gbr -> 未标注", msg)

    def test_rgb_matrix_is_not_required_when_the_output_cannot_carry_it(self):
        """源是 4:4:4、编码器只吃 4:2:0 时 identity 也无处安放。"""
        orig = make_info(color_space="gbr", pix_fmt="gbrp10le")
        out = make_info(color_space="", pix_fmt="yuv420p10le")
        ok, msg = check_color(orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_can_be_disabled(self):
        self.cfg["verify"]["color_check"] = False
        out = self.hdr_info(color_transfer="", hdr_metadata=[])
        ok, msg = check_color(self.hdr_info(), out, self.cfg)
        self.assertTrue(ok, msg)


class CheckBasicTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()
        self.orig = make_info(duration=600.0)

    def test_happy_path(self):
        out = make_info(video_codec="av1", duration=600.2)
        ok, msg = check_basic(self.orig, out, self.cfg)
        self.assertTrue(ok, msg)
        self.assertEqual(msg, "")

    def test_duration_mismatch_fails(self):
        out = make_info(video_codec="av1", duration=601.5)
        ok, msg = check_basic(self.orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("时长", msg)

    def test_negative_audio_start_is_not_a_duration_mismatch(self):
        """源带 edit list 时，mkv 容器时长会比视频轨多出裁掉的开头。

        音频首包落在负时间戳上，容器时长按「最晚结束 - 最早开始」算，把
        裁掉的开头又加了回来；视频内容其实一帧没少，不能因此判失败。
        """
        orig = make_info(duration=600.0, video_duration=600.0)
        out = make_info(video_codec="av1", duration=601.01,
                        video_duration=600.03)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_video_track_truncation_fails_even_if_container_matches(self):
        """容器时长只能看整体，视频轨被截短必须单独拦住。"""
        orig = make_info(duration=600.0, video_duration=600.0)
        out = make_info(video_codec="av1", duration=600.0,
                        video_duration=598.4)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("时长", msg)

    def test_positive_video_start_is_padded_not_a_mismatch(self):
        """剪切产物音频从 0 开始、视频晚 6s：CFR 编码会用静帧补齐开头。"""
        orig = make_info(duration=606.0, video_duration=600.0,
                         video_start=6.0)
        out = make_info(video_codec="av1", duration=606.0,
                        video_duration=606.0)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_positive_video_start_still_catches_truncation(self):
        """补偏移不能把真正的视频轨截短放过去。"""
        orig = make_info(duration=606.0, video_duration=600.0,
                         video_start=6.0)
        out = make_info(video_codec="av1", duration=606.0,
                        video_duration=598.4)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("时长", msg)

    def test_missing_video_stream_fails(self):
        out = make_info(video_codec="", duration=600.0)
        ok, msg = check_basic(self.orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("没有视频流", msg)

    def test_dropped_audio_track_fails(self):
        orig = make_info(duration=600.0, audio_codecs=["dts", "aac"],
                         audio_bitrates=[1_500_000, 192_000],
                         audio_channels=[6, 2])
        out = make_info(video_codec="av1", duration=600.0,
                        audio_codecs=["opus"], audio_bitrates=[480_000],
                        audio_channels=[6])
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("音轨条数变了：2 -> 1", msg)

    def test_dropped_subtitle_fails(self):
        orig = make_info(duration=600.0, subtitle_codecs=["subrip", "ass"])
        out = make_info(video_codec="av1", duration=600.0,
                        subtitle_codecs=["subrip"])
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("字幕条数变了：2 -> 1", msg)

    def test_converted_streams_with_same_count_pass(self):
        orig = make_info(duration=600.0, audio_codecs=["flac"],
                         subtitle_codecs=["mov_text"])
        out = make_info(video_codec="av1", duration=600.0,
                        audio_codecs=["opus"], subtitle_codecs=["subrip"])
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_resolution_change_fails(self):
        """滤镜链写错或编码器悄悄降采样，这里必须拦住。"""
        out = make_info(video_codec="av1", duration=600.0,
                        width=1280, height=720)
        ok, msg = check_basic(self.orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("分辨率变了：1920x1080 -> 1280x720", msg)

    def test_unknown_resolution_is_not_a_failure(self):
        out = make_info(video_codec="av1", duration=600.0, width=0, height=0)
        ok, msg = check_basic(self.orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_rotated_source_matches_upright_output(self):
        """1088x1920 + 旋转 90° 的源，ffmpeg 会自动转正编成 1920x1088。"""
        orig = make_info(duration=600.0, width=1088, height=1920,
                         rotation=90)
        out = make_info(video_codec="av1", duration=600.0,
                        width=1920, height=1088)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_rotated_source_still_catches_wrong_resolution(self):
        orig = make_info(duration=600.0, width=1088, height=1920,
                         rotation=90)
        out = make_info(video_codec="av1", duration=600.0,
                        width=1280, height=720)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("分辨率变了：1920x1088", msg)

    def test_half_turn_source_passes_dimension_check(self):
        """180 度不换宽高，分辨率这项看不出问题；方向由 VMAF 抽检兜底。"""
        orig = make_info(duration=600.0, width=1920, height=1080,
                         rotation=180)
        out = make_info(video_codec="av1", duration=600.0,
                        width=1920, height=1080)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertTrue(ok, msg)

    def test_output_must_not_carry_rotation_metadata(self):
        """ffmpeg 已把画面转正，产物再带旋转标记会被播放器转第二次。"""
        out = make_info(video_codec="av1", duration=600.0,
                        width=1920, height=1080, rotation=180)
        ok, msg = check_basic(self.orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("产物带了 180° 旋转标记", msg)

    def test_vfr_output_must_keep_the_target_frame_rate(self):
        """混合帧率按 30fps CFR 编码，产物退回 24.75 就是高帧率段丢了帧。"""
        orig = make_info(duration=600.0, fps=24.75, avg_fps=27.85,
                         vfr=True, target_fps=30.0, target_rate="30")
        out = make_info(video_codec="av1", duration=600.0, fps=24.75)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertFalse(ok)
        self.assertIn("帧率变了", msg)
        self.assertIn("30", msg)

    def test_vfr_output_at_the_target_rate_passes(self):
        orig = make_info(duration=600.0, fps=24.75, avg_fps=27.85,
                         vfr=True, target_fps=30.0, target_rate="30")
        out = make_info(video_codec="av1", duration=600.0, fps=30.0)
        ok, msg = check_basic(orig, out, self.cfg)
        self.assertTrue(ok, msg)


class CheckSizeTests(unittest.TestCase):
    """体积与实际收益。和 check_basic 分开是因为失败的后果不同：这个结论重跑
    不会变，调用方据此让文件下次直接跳过。"""

    def setUp(self):
        self.cfg = make_cfg()

    def test_real_saving_passes(self):
        ok, msg = check_size(100_000_000, 40_000_000, self.cfg)
        self.assertTrue(ok, msg)
        self.assertEqual(msg, "")

    def test_output_not_smaller_fails(self):
        ok, msg = check_size(100, 101, self.cfg)
        self.assertFalse(ok)
        self.assertIn("没比源文件", msg)

    def test_equal_size_fails(self):
        ok, msg = check_size(100, 100, self.cfg)
        self.assertFalse(ok)
        self.assertIn("没比源文件", msg)

    def test_tiny_saving_discarded(self):
        ok, msg = check_size(100_000_000, 98_000_000, self.cfg)
        self.assertFalse(ok)
        self.assertIn("丢弃产物", msg)


class DecodeErrorCountTests(unittest.TestCase):
    """错误行归一化：地址和"重复 N 次"折叠必须先摊平，否则源和产物对不上。"""

    def test_object_addresses_are_stripped(self):
        a = count_decode_errors(["[mp3float @ 0x5f344f064d80] Header missing"])
        b = count_decode_errors(["[mp3float @ 0x62296f83db00] Header missing"])
        self.assertEqual(a, b)

    def test_stream_indexes_are_stripped(self):
        """同一条音轨在 AVI 里是 0:1，在产物里可能是 0:0。"""
        a = count_decode_errors(["[aist#0:1/mp3 @ 0x1] [dec:mp3float @ 0x2] "
                                 "Error submitting packet to decoder"])
        b = count_decode_errors(["[aist#0:0/mp3 @ 0x3] [dec:mp3float @ 0x4] "
                                 "Error submitting packet to decoder"])
        self.assertEqual(a, b)

    def test_different_decoders_stay_different(self):
        """抹序号不能抹掉「哪个解码器报的」，视频和音频的错不能混为一谈。"""
        a = count_decode_errors(["[vist#0:0/mpeg4 @ 0x1] Error submitting"])
        b = count_decode_errors(["[aist#0:0/mp3 @ 0x1] Error submitting"])
        self.assertNotEqual(a, b)

    def test_repeat_line_expands_the_previous_message(self):
        counts = count_decode_errors([
            "[mp3float @ 0x1] Header missing",
            "    Last message repeated 3 times",
        ])
        self.assertEqual(list(counts.values()), [4])

    def test_repeat_singular_form(self):
        counts = count_decode_errors([
            "[mp3float @ 0x1] Header missing",
            "    Last message repeated 1 times",
            "[mp3float @ 0x2] Header missing",
        ])
        self.assertEqual(list(counts.values()), [3])

    def test_blank_lines_and_none_are_ignored(self):
        self.assertEqual(count_decode_errors(None), Counter())
        self.assertEqual(count_decode_errors(["", "  "]), Counter())


class AddedDecodeErrorTests(unittest.TestCase):
    """解码校验的源文件基线：片源自带的坏帧不算产物的错。

    真实案例：一个 mpeg4+mp3 的 AVI 片源，mp3 轨有 4 个坏帧，音轨 copy 后
    原样进了产物，结果三个多小时的正常编码被判「解码校验没过」，而且每次
    重跑都在同一处翻车。
    """

    def setUp(self):
        self.calls = []
        self.errs = {}
        self.orig_decode = verify.decode_errors
        verify.decode_errors = self.fake_decode

    def tearDown(self):
        verify.decode_errors = self.orig_decode

    def fake_decode(self, ffmpeg, path):
        self.calls.append(Path(path).name)
        return self.errs.get(Path(path).name)

    def added(self):
        return verify.added_decode_errors("ffmpeg", Path("a.tmp.mkv"),
                                          Path("a.avi"))

    def test_clean_output_never_touches_the_source(self):
        self.assertEqual(self.added(), [])
        self.assertEqual(self.calls, ["a.tmp.mkv"],
                         "产物解码干净时不该再解一遍源文件")

    def test_errors_inherited_from_the_source_pass(self):
        """取自真实片源的错误文本：音轨序号从 0:1 变成 0:0 也算同一条。"""
        self.errs["a.tmp.mkv"] = [
            "[mp3float @ 0xaaa] Header missing",
            "    Last message repeated 1 times",
            "[mp3float @ 0xbbb] Header missing",
            "[aist#0:0/mp3 @ 0xccc] [dec:mp3float @ 0xddd] Error submitting "
            "packet to decoder: Invalid data found when processing input",
        ]
        self.errs["a.avi"] = [
            "[mp3float @ 0x111] Header missing",
            "    Last message repeated 1 times",
            "[mp3float @ 0x222] Header missing",
            "[aist#0:1/mp3 @ 0x333] [dec:mp3float @ 0x444] Error submitting "
            "packet to decoder: Invalid data found when processing input",
            "[mpeg4 @ 0x555] low_delay flag set incorrectly, clearing it",
        ]
        self.assertEqual(self.added(), [])
        self.assertEqual(self.calls, ["a.tmp.mkv", "a.avi"])

    # 以下几条是「两边都被 OOM 杀掉、报错互相抵消、校验就过了」那个漏洞的回归测试。
    # 真实的 decode_errors 会把退出码变成一行，这里直接用它生成的文本
    KILLED = verify._exit_line(-9, False)
    MP3 = "[mp3float @ 0xaaa] Header missing"

    def test_both_decodes_killed_do_not_cancel_out(self):
        """产物和源文件的解码都被 OOM 杀掉、都没打印任何东西：以前两行一样的
        「退出码 -9」互相抵消，全片没解完的产物就这么过了。"""
        self.errs["a.tmp.mkv"] = [self.KILLED]
        self.errs["a.avi"] = [self.KILLED]
        added = self.added()
        self.assertEqual(len(added), 1)
        self.assertIn("异常终止", added[0])
        self.assertEqual(self.calls, ["a.tmp.mkv"],
                         "产物没解完，基线帮不上忙，不该再去解源文件")

    def test_killed_output_fails_even_with_inherited_errors(self):
        """被杀之前打出来的几行源文件也有，但后半部分根本没解。"""
        self.errs["a.tmp.mkv"] = [self.MP3, self.KILLED]
        self.errs["a.avi"] = [self.MP3]
        added = self.added()
        self.assertIn("异常终止", added[0])
        self.assertIn("被终止之前报过", added[1])
        self.assertIn("Header missing", added[1], "被杀之前报的也要留着")
        self.assertEqual(self.calls, ["a.tmp.mkv"])

    def test_killed_baseline_still_vouches_for_what_it_reached(self):
        """源文件那边没解完只会少算，不会把产物的问题放过去：产物解完了、报的
        错源文件被杀之前也报过，照旧按片源自带算。"""
        self.errs["a.tmp.mkv"] = [self.MP3]
        self.errs["a.avi"] = [self.MP3, self.KILLED]
        self.assertEqual(self.added(), [])

    def test_killed_baseline_cannot_cover_what_it_never_reached(self):
        self.errs["a.tmp.mkv"] = [self.MP3, "[h264 @ 0x1] error while decoding"]
        self.errs["a.avi"] = [self.MP3, self.KILLED]
        self.assertEqual(self.added(), ["[h264 @ 0x?] error while decoding"])

    def test_out_of_memory_on_both_sides_does_not_cancel_out(self):
        """Windows 上内存不够不会被 OOM killer 杀，而是 ffmpeg 自己报分配失败。
        结论已经定了，也别在刚内存不够的机器上再解一遍源文件。"""
        line = "[h264 @ 0x1] Cannot allocate memory"
        self.errs["a.tmp.mkv"] = [line]
        self.errs["a.avi"] = [line]
        self.assertTrue(self.added())
        self.assertEqual(self.calls, ["a.tmp.mkv"])

    def test_output_exiting_non_zero_on_inherited_errors_fails(self):
        """报错行源文件都有，但产物的解码以失败告终、源文件没有：不是一回事。"""
        self.errs["a.tmp.mkv"] = [self.MP3, verify._exit_line(1, True)]
        self.errs["a.avi"] = [self.MP3]
        self.assertEqual(self.added(), ["解码进程退出码 1"])

    def test_exit_code_leads_the_message(self):
        """调用方只取前 3 条：新错误一多，退出码那行不能被挤掉。"""
        self.errs["a.tmp.mkv"] = [f"[h264 @ 0x1] bad {i}" for i in range(4)] + [
            verify._exit_line(1, True)]
        self.errs["a.avi"] = []
        self.assertEqual(self.added()[0], "解码进程退出码 1")

    def test_same_fatal_error_inherited_from_the_source_still_passes(self):
        """片源自带、copy 过来的致命错误，两边退出码一样：照旧算片源的。"""
        self.errs["a.tmp.mkv"] = [self.MP3, verify._exit_line(183, True)]
        self.errs["a.avi"] = [self.MP3, verify._exit_line(183, True)]
        self.assertEqual(self.added(), [])

    def test_new_error_in_the_output_still_fails(self):
        self.errs["a.tmp.mkv"] = [
            "[mp3float @ 0xaaa] Header missing",
            "[matroska @ 0xbbb] Invalid data found when processing input",
        ]
        self.errs["a.avi"] = ["[mp3float @ 0xccc] Header missing"]
        added = self.added()
        self.assertEqual(len(added), 1)
        self.assertIn("Invalid data found", added[0])

    def test_more_occurrences_than_the_source_fails(self):
        """同一条消息在产物里多出来，也是产物的问题。"""
        self.errs["a.tmp.mkv"] = [
            "[mp3float @ 0xaaa] Header missing",
            "    Last message repeated 9 times",
        ]
        self.errs["a.avi"] = ["[mp3float @ 0xccc] Header missing"]
        added = self.added()
        self.assertEqual(len(added), 1)
        self.assertIn("产物 10 次，源文件只有 1 次", added[0])

    def test_repeated_new_error_reports_its_count(self):
        self.errs["a.tmp.mkv"] = [
            "[av1 @ 0xaaa] Bad frame",
            "    Last message repeated 4 times",
        ]
        added = self.added()
        self.assertEqual(len(added), 1)
        self.assertIn("（5 次）", added[0])

    def test_source_noise_absent_from_the_output_is_not_a_failure(self):
        """比对是单向的：源里多出来的行不该反过来算问题。"""
        self.errs["a.tmp.mkv"] = ["[mp3float @ 0xaaa] Header missing"]
        self.errs["a.avi"] = [
            "[mp3float @ 0xccc] Header missing",
            "[null @ 0xddd] non monotonically increasing dts",
        ]
        self.assertEqual(self.added(), [])

    def test_audio_ts_rounding_alone_passes_without_a_baseline(self):
        """真实案例：拼接过的 mp4 接缝处有只占 1 个采样的 AAC 包，copy 进 mkv
        后挤到同一毫秒，源文件解码是干净的，十几个小时的编码结果被判失败。"""
        self.errs["a.tmp.mkv"] = NULL_DTS_LINES
        self.assertEqual(self.added(), [])
        self.assertEqual(self.calls, ["a.tmp.mkv"],
                         "只剩取整噪音时不该再解一遍源文件")

    def test_real_errors_next_to_ts_rounding_still_fail(self):
        self.errs["a.tmp.mkv"] = NULL_DTS_LINES + [
            "[av1 @ 0xaaa] Bad frame",
        ]
        added = self.added()
        self.assertEqual(len(added), 1)
        self.assertIn("Bad frame", added[0])


# 前三条取自真实产物的解码输出，第四条是同一片源复现出来的（4 处拼接点，
# 分别倒退 0/16/24/8 个采样）
NULL_DTS_LINES = [
    "[null @ 0x5f1] Application provided invalid, non monotonically "
    "increasing dts to muxer in stream 1: 192890448 >= 192890448",
    "[null @ 0x5f1] Application provided invalid, non monotonically "
    "increasing dts to muxer in stream 1: 199134256 >= 199134240",
    "[null @ 0x5f1] Application provided invalid, non monotonically "
    "increasing dts to muxer in stream 1: 214656936 >= 214656912",
    "    Last message repeated 3 times",
    "[null @ 0x5f1] Application provided invalid, non monotonically "
    "increasing dts to muxer in stream 1: 230657720 >= 230657712",
    "    Last message repeated 2 times",
]


def null_dts(stream: int, prev: int, cur: int) -> str:
    return (f"[null @ 0x5f1] Application provided invalid, non monotonically "
            f"increasing dts to muxer in stream {stream}: {prev} >= {cur}")


class DecodeExitCodeTests(unittest.TestCase):
    """解码进程的退出码要变成一行报错，异常终止的那种要认得出来。"""

    def decode(self, rc, err=""):
        with mock.patch.object(verify.proc, "run_managed",
                               return_value=(rc, "", err)):
            return verify.decode_errors("ffmpeg", Path("a.mkv"))

    def test_clean_decode(self):
        self.assertIsNone(self.decode(0))

    def test_errors_with_a_clean_exit_are_just_the_errors(self):
        """损坏的 h264、null muxer 的 dts 抱怨，ffmpeg 都是退出码 0。"""
        self.assertEqual(self.decode(0, "[h264 @ 0x1] error while decoding\n"),
                         ["[h264 @ 0x1] error while decoding"])

    def test_killed_by_the_oom_killer(self):
        lines = self.decode(-9)
        self.assertEqual(len(lines), 1)
        self.assertTrue(verify._is_abnormal(lines[0]))
        self.assertIn("信号 9", lines[0])
        self.assertIn("内存", lines[0])

    def test_other_signals_do_not_blame_memory(self):
        line = self.decode(-11)[0]
        self.assertTrue(verify._is_abnormal(line))
        self.assertNotIn("内存", line)

    def test_ffmpeg_exiting_on_a_signal(self):
        """实测 SIGTERM/SIGINT 下 ffmpeg 自己收尾退出，退出码 255，一个字都不打。"""
        self.assertTrue(verify._is_abnormal(self.decode(255)[0]))

    def test_windows_crash(self):
        """0xC0000005 访问违例、0xC0000409 fail-fast：Windows 上的崩溃。"""
        for rc in (0xC0000005, 0xC0000409):
            line = self.decode(rc, "[h264 @ 0x1] something\n")[-1]
            self.assertTrue(verify._is_abnormal(line), hex(rc))
            self.assertIn(f"0x{rc:08X}", line)

    def test_windows_keeps_ffmpeg_error_codes_whole(self):
        """ffmpeg 出错时拿负的 AVERROR 当退出码，Windows 保留全部 32 位：
        EINVAL 是 0xFFFFFFEA、AVERROR_EOF 是 0xDFB9B0BB，都不是崩溃。"""
        for rc in (0xFFFFFFEA, 0xFFFFFFFE, 0xDFB9B0BB):
            lines = self.decode(rc, "[in#0 @ 0x1] Error opening input\n")
            self.assertFalse(verify._is_abnormal(lines[-1]), hex(rc))
            self.assertIn(f"0x{rc:08X}", lines[-1])
        self.assertIn("-22（0xFFFFFFEA）",
                      self.decode(0xFFFFFFEA, "[in#0 @ 0x1] x\n")[-1])

    def test_only_ts_noise_before_a_non_zero_exit_counts_as_silent(self):
        noise = ("[null @ 0x1] Application provided invalid, non monotonically "
                 "increasing dts to muxer in stream 1: 2048 >= 2048\n")
        self.assertTrue(verify._is_abnormal(self.decode(1, noise)[-1]))

    def test_real_errors_exit_with_a_small_positive_code(self):
        lines = self.decode(183, "[in#0 @ 0x1] Error opening input\n")
        self.assertEqual(lines, ["[in#0 @ 0x1] Error opening input",
                                 "解码进程退出码 183"])
        self.assertFalse(any(verify._is_abnormal(ln) for ln in lines))

    def test_silent_failure_is_abnormal(self):
        """Windows 没有信号：被别的程序结束时退出码随对方给（Popen.kill() 给 1），
        ffmpeg 自己出错却总会说点什么。不吭声的非零退出按「没解完」算。"""
        lines = self.decode(1)
        self.assertEqual(len(lines), 1)
        self.assertTrue(verify._is_abnormal(lines[0]))
        self.assertIn("被别的程序结束", lines[0])

    def test_exit_line_survives_the_error_cap(self):
        err = "".join(f"[h264 @ 0x1] bad {i}\n"
                      for i in range(verify.MAX_DECODE_ERRORS + 50))
        lines = self.decode(-9, err)
        self.assertEqual(len(lines), verify.MAX_DECODE_ERRORS + 1)
        self.assertTrue(verify._is_abnormal(lines[-1]))


class DecodeBaselineEndToEndTests(unittest.TestCase):
    """走真实的 decode_errors，只把 ffmpeg 换成「这次退出码和 stderr 是什么」。"""

    def setUp(self):
        self.results = {}
        self.calls = []

    def fake_run(self, cmd, cwd=None):
        name = Path(cmd[cmd.index("-i") + 1]).name
        self.calls.append(name)
        return self.results[name]

    def added(self):
        with mock.patch.object(verify.proc, "run_managed", self.fake_run):
            return verify.added_decode_errors("ffmpeg", Path("a.tmp.mkv"),
                                              Path("a.avi"))

    def test_both_decodes_oom_killed(self):
        """原来的漏洞：两边都被 OOM 杀掉、都没打印东西，两行「退出码 -9」抵消。"""
        self.results = {"a.tmp.mkv": (-9, "", ""), "a.avi": (-9, "", "")}
        added = self.added()
        self.assertEqual(len(added), 1)
        self.assertIn("异常终止", added[0])
        self.assertEqual(self.calls, ["a.tmp.mkv"])

    def test_both_silently_exit_non_zero(self):
        """Windows 上两边都被结束（退出码 1、不吭声）也不能抵消。"""
        self.results = {"a.tmp.mkv": (1, "", ""), "a.avi": (1, "", "")}
        self.assertIn("异常终止", self.added()[0])

    def test_ts_noise_then_killed(self):
        """只有时间戳取整噪音的产物被杀了：噪音照旧去掉，被杀那一行留着。"""
        noise = ("[null @ 0x1] Application provided invalid, non monotonically "
                 "increasing dts to muxer in stream 1: 2048 >= 2048\n")
        self.results = {"a.tmp.mkv": (-9, "", noise), "a.avi": (0, "", "")}
        added = self.added()
        self.assertEqual(len(added), 1)
        self.assertIn("异常终止", added[0])

    def test_same_windows_error_code_on_both_sides_is_inherited(self):
        err = "[mp3float @ 0x1] Header missing\n"
        self.results = {"a.tmp.mkv": (0xFFFFFFEA, "", err),
                        "a.avi": (0xFFFFFFEA, "", err)}
        self.assertEqual(self.added(), [])

    def test_ts_noise_alone_with_a_clean_exit_still_passes(self):
        noise = ("[null @ 0x1] Application provided invalid, non monotonically "
                 "increasing dts to muxer in stream 1: 2048 >= 2048\n")
        self.results = {"a.tmp.mkv": (0, "", noise)}
        self.assertEqual(self.added(), [])
        self.assertEqual(self.calls, ["a.tmp.mkv"])


class TsRoundingNoiseTests(unittest.TestCase):
    """只放过音频流上毫秒取整级别的倒退，别的时间戳错乱照样留着。"""

    def test_real_case_is_dropped_entirely(self):
        kept, ignored = verify.drop_ts_rounding_noise(NULL_DTS_LINES)
        self.assertEqual(kept, [])
        self.assertEqual(ignored, 9, "4 行 + 重复折叠的 3 + 2 次")

    def test_large_audio_backstep_is_kept(self):
        """倒退一整帧（AAC 1024 个采样）不是取整能解释的。"""
        line = null_dts(1, 1_000_000, 1_000_000 - 1024)
        kept, ignored = verify.drop_ts_rounding_noise([line])
        self.assertEqual(kept, [line])
        self.assertEqual(ignored, 0)

    def test_slack_boundary(self):
        at = null_dts(1, 5000, 5000 - verify.AUDIO_DTS_SLACK)
        past = null_dts(1, 5000, 5000 - verify.AUDIO_DTS_SLACK - 1)
        kept, _ = verify.drop_ts_rounding_noise([at, past])
        self.assertEqual(kept, [past])

    def test_video_stream_is_never_dropped(self):
        """视频流一格就是一帧，相等就是帧时间戳真错了。"""
        line = null_dts(0, 300, 300)
        kept, _ = verify.drop_ts_rounding_noise([line])
        self.assertEqual(kept, [line])

    def test_repeat_line_stays_with_a_kept_message(self):
        lines = [
            "[av1 @ 0x1] Bad frame",
            "    Last message repeated 2 times",
        ]
        kept, ignored = verify.drop_ts_rounding_noise(lines)
        self.assertEqual(kept, lines)
        self.assertEqual(ignored, 0)
        self.assertEqual(list(count_decode_errors(kept).values()), [3])

    def test_none_is_empty(self):
        self.assertEqual(verify.drop_ts_rounding_noise(None), ([], 0))


class RunAllTests(unittest.TestCase):
    """校验链的编排：按代价从便宜到贵，环境缺能力只告警，画质不过才算失败。"""

    def setUp(self):
        self.cfg = make_cfg()
        self.orig = make_info(duration=600.0, size=100_000)
        self.out_info = make_info(video_codec="av1", duration=600.0)
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "a.tmp.mkv"
        self.out.write_bytes(b"x" * 40_000)
        self.calls = []
        self.decode = None
        self.src_decode = None
        self.spot = (96.0, 95.0, "")
        self.orig_decode = verify.decode_errors
        self.orig_spot = verify.vmaf_spot_check
        verify.decode_errors = self.fake_decode
        verify.vmaf_spot_check = self.fake_spot
        # 并行与否取决于这台机器的内存，测试里钉死，别让结果随机器变
        self.overlap = True
        p = mock.patch.object(resources, "decode_overlap_ok",
                              side_effect=lambda *a, **kw: self.overlap)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        verify.decode_errors = self.orig_decode
        verify.vmaf_spot_check = self.orig_spot
        self.tmp.cleanup()

    def fake_decode(self, ffmpeg, path):
        """产物和源文件的解码分别记账：基线是惰性的，得看出它有没有被跑到。"""
        out = Path(path) == self.out
        self.calls.append("decode" if out else "baseline")
        return self.decode if out else self.src_decode

    def fake_spot(self, *a, **kw):
        self.calls.append("vmaf")
        return self.spot

    def run_all(self):
        return verify.run_all(FakeTools(), Path("src.mp4"), self.out,
                              self.orig, self.out_info, self.cfg)

    def test_happy_path_returns_the_score(self):
        mean, worst = self.run_all()
        self.assertAlmostEqual(mean, 96.0)
        self.assertAlmostEqual(worst, 95.0)
        self.assertCountEqual(self.calls, ["decode", "vmaf"])

    def test_decode_and_vmaf_run_at_the_same_time(self):
        """两边互不依赖：解码只吃三四个核，串着跑等于让一半 CPU 闲着。"""
        decode_started = threading.Event()
        vmaf_started = threading.Event()
        seen = {}

        def slow_decode(ffmpeg, path):
            decode_started.set()
            seen["decode saw vmaf"] = vmaf_started.wait(5)
            return None

        def slow_spot(*a, **kw):
            vmaf_started.set()
            seen["vmaf saw decode"] = decode_started.wait(5)
            return self.spot

        verify.decode_errors = slow_decode
        verify.vmaf_spot_check = slow_spot
        self.assertEqual(self.run_all(), (96.0, 95.0))
        self.assertEqual(seen, {"decode saw vmaf": True,
                                "vmaf saw decode": True})

    def test_decode_failure_stops_vmaf_early(self):
        """解码先判了失败：VMAF 量完手上那段就停，别把剩下几段白抽完。"""
        self.decode = ["Invalid data found"]
        seen = {}

        def spot(*a, abort=None, **kw):
            seen["aborted"] = abort is not None and abort.wait(5)
            return None, None, "解码校验已经没过，VMAF 抽检提前停下"

        verify.vmaf_spot_check = spot
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("解码校验没过", str(cm.exception))
        self.assertTrue(seen["aborted"])

    def test_decode_failure_wins_over_a_vmaf_failure(self):
        """两边都不过时报解码的错，和串行时一样：解码的错不算永久失败，
        下次还会重试；要是报成 VMAF 不及格，这个文件就再也不会被重压。"""
        def slow_decode(ffmpeg, path):
            time.sleep(0.2)  # VMAF 先出结论，也得等解码
            return ["Invalid data found"] if Path(path) == self.out else None

        verify.decode_errors = slow_decode
        self.spot = (70.0, 68.0, "vmaf mean 70.00 below threshold 93.0")
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("解码校验没过", str(cm.exception))
        self.assertNotIsInstance(cm.exception, verify.PermanentVerifyError)

    def test_interrupt_during_vmaf_does_not_wait_for_the_decode(self):
        """中断时调用方会 terminate_all，不能卡在等一个全片解码上。"""
        release = threading.Event()
        self.addCleanup(release.set)
        # run_all 会 terminate_all 置上全局取消标志，别漏给后面的测试
        self.addCleanup(proc.clear_cancel)

        def stuck_decode(ffmpeg, path):
            release.wait(30)
            return None

        def interrupted(*a, **kw):
            raise proc.Cancelled("子进程被中断")

        verify.decode_errors = stuck_decode
        verify.vmaf_spot_check = interrupted
        t0 = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            self.run_all()
        self.assertLess(time.monotonic() - t0, 5)
        self.assertTrue(proc.is_cancelled(),
                        "后台解码的 ffmpeg 得跟着被杀掉")

    def test_interrupted_decode_is_an_interrupt(self):
        """解码那边的 ffmpeg 被中断杀掉，得按中断收尾，不能当成「这个文件失败」。"""
        def interrupted(ffmpeg, path):
            raise proc.Cancelled("子进程被中断")

        verify.decode_errors = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.run_all()

    def test_unexpected_vmaf_error_waits_for_the_decode(self):
        """VMAF 那边出了意外，也先让后台解码收尾，别和下一个文件抢资源。"""
        finished = threading.Event()

        def slow_decode(ffmpeg, path):
            time.sleep(0.2)
            finished.set()
            return None

        def broken(*a, **kw):
            raise OSError("No space left on device")

        verify.decode_errors = slow_decode
        verify.vmaf_spot_check = broken
        with self.assertRaises(OSError):
            self.run_all()
        self.assertTrue(finished.is_set())

    def test_decode_exception_stops_vmaf_early(self):
        """解码自己出了异常（起不了 ffmpeg 之类），VMAF 也别把剩下几段抽完。"""
        def broken_decode(ffmpeg, path):
            raise OSError("cannot start ffmpeg")

        seen = {}

        def spot(*a, abort=None, **kw):
            seen["aborted"] = abort is not None and abort.wait(5)
            return None, None, "解码校验已经没过，VMAF 抽检提前停下"

        verify.decode_errors = broken_decode
        verify.vmaf_spot_check = spot
        with self.assertRaises(OSError):
            self.run_all()
        self.assertTrue(seen["aborted"])

    def test_decode_failure_wins_over_a_vmaf_exception(self):
        """VMAF 那边抛了异常、解码判了失败：报解码的错，和串行时一样。"""
        def broken(*a, **kw):
            raise OSError("No space left on device")

        self.decode = ["Invalid data found"]
        verify.vmaf_spot_check = broken
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("解码校验没过", str(cm.exception))

    def test_decode_exception_wins_when_both_sides_raise(self):
        """两边都抛异常：报解码那边的，和串行时一样（串行时 VMAF 根本跑不到）。"""
        def broken_decode(ffmpeg, path):
            raise OSError("decode spawn failed")

        def broken_spot(*a, abort=None, **kw):
            abort.wait(5)
            raise OSError("vmaf ENOSPC")

        verify.decode_errors = broken_decode
        verify.vmaf_spot_check = broken_spot
        with self.assertRaises(OSError) as cm:
            self.run_all()
        self.assertIn("decode spawn failed", str(cm.exception))

    def test_without_vmaf_the_decode_runs_in_the_foreground(self):
        """不跑 VMAF 时没东西可并行，也不该打「内存不够」这种误导人的日志。"""
        self.cfg["verify"]["vmaf_enabled"] = False
        self.overlap = False
        self.spot = (None, None, "")
        logger = logging.getLogger("run-all-test")
        with self.assertLogs(logger, level="INFO") as logs:
            logger.info("marker")
            verify.run_all(FakeTools(), Path("src.mp4"), self.out, self.orig,
                           self.out_info, self.cfg, log=logger)
        self.assertFalse(any("内存不够" in m for m in logs.output))
        self.assertEqual(self.calls, ["decode", "vmaf"])

    def test_tight_memory_falls_back_to_decode_first(self):
        """内存装不下两边同时跑：先解码，不过就不碰 VMAF，和以前一样。"""
        self.overlap = False
        self.decode = ["Invalid data found"]
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("解码校验没过", str(cm.exception))
        self.assertEqual(self.calls, ["decode", "baseline"],
                         "vmaf must not have run")

    def test_tight_memory_still_runs_both_in_order(self):
        self.overlap = False
        self.assertEqual(self.run_all(), (96.0, 95.0))
        self.assertEqual(self.calls, ["decode", "vmaf"])

    def test_source_inherited_decode_errors_do_not_fail_the_run(self):
        self.decode = ["[mp3float @ 0xaaa] Header missing"]
        self.src_decode = ["[mp3float @ 0xbbb] Header missing"]
        mean, worst = self.run_all()
        self.assertAlmostEqual(mean, 96.0)
        self.assertCountEqual(self.calls, ["decode", "baseline", "vmaf"])

    def test_frame_size_reaches_the_spot_check(self):
        """VMAF 按分辨率估内存定线程数，抽检得拿到帧的像素数。"""
        seen = {}

        def spot(*a, pixels=0, **kw):
            seen["pixels"] = pixels
            return self.spot

        verify.vmaf_spot_check = spot
        self.run_all()
        self.assertEqual(seen["pixels"], 1920 * 1080)

    def test_decode_check_can_be_disabled(self):
        self.cfg["verify"]["decode_check"] = False
        self.run_all()
        self.assertEqual(self.calls, ["vmaf"])

    def test_basic_failure_stops_before_vmaf(self):
        self.out_info.duration = 700.0
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("时长差了", str(cm.exception))
        self.assertEqual(self.calls, [], "元数据就能判的事，不该先解码")

    def test_bigger_output_is_judged_without_decoding(self):
        """产物比源文件大：这是 stat() 就能下的结论，别先白解一遍全片。"""
        self.out.write_bytes(b"x" * 200_000)
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("没比源文件", str(cm.exception))
        self.assertEqual(self.calls, [])

    def test_size_verdict_is_permanent(self):
        """压不小是片源属性，重跑还是同一个数——调用方据此不再重试。"""
        self.out.write_bytes(b"x" * 200_000)
        with self.assertRaises(verify.PermanentVerifyError):
            self.run_all()

    def test_structural_failures_stay_retryable(self):
        """时长对不上更像这次编码出了岔子（写到一半的产物），下次该重试。"""
        self.out_info.duration = 700.0
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertNotIsInstance(cm.exception, verify.PermanentVerifyError)

    def test_low_vmaf_is_permanent(self):
        """分数量出来了、只是没达标：片源和配置没变，重跑还是同一个数。

        日志里一个文件因此反复失败了 5 次、每次白编一两个小时。真正量不出
        分数（环境问题）才走上面 mean is None 的分支按普通失败重试。
        """
        self.spot = (70.0, 68.0, "vmaf mean 70.00 below threshold 93.0")
        with self.assertRaises(verify.PermanentVerifyError) as cm:
            self.run_all()
        self.assertIn("below threshold", str(cm.exception))

    def test_color_metadata_loss_stops_before_vmaf(self):
        self.orig.color_transfer = "smpte2084"
        self.out_info.color_transfer = ""
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("色彩/HDR 元数据变了", str(cm.exception))
        self.assertEqual(self.calls, [], "元数据就能判的事，不该先解码")

    def test_low_vmaf_is_a_failure(self):
        self.spot = (70.0, 68.0, "vmaf mean 70.00 below threshold 93.0")
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("below threshold", str(cm.exception))

    def test_measurement_failure_is_a_hard_failure(self):
        """有 libvmaf 却量不出这个文件——不能说通过，原文件可能跟着被删。"""
        self.spot = (None, None, "抽取样本片段失败：No space left on device")
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_all()
        self.assertIn("量不出 VMAF", str(cm.exception))
        self.assertIn("No space left", str(cm.exception))

    def test_build_without_libvmaf_only_warns(self):
        """整个构建都没有 libvmaf：硬失败等于这台机器上没法用，降级告警。"""
        self.spot = (None, None, "libvmaf failed: no such filter")
        self.assertEqual(
            verify.run_all(FakeTools(), Path("src.mp4"), self.out, self.orig,
                           self.out_info, self.cfg, vmaf_available=False),
            (None, None))

    def test_disabled_vmaf_passes(self):
        self.spot = (None, None, "")
        self.assertEqual(self.run_all(), (None, None))


class WaitTests(unittest.TestCase):
    """等后台任务：带超时轮询，但任务自己抛的 TimeoutError 不能当成「还没完」。"""

    def test_stored_timeout_error_is_raised_not_spun_on(self):
        """ETIMEDOUT 的 OSError 也是 TimeoutError：网络盘卡住时起 ffmpeg 就会
        拿到它。当成轮询超时的话，worker 会占满一个核永远转下去。"""
        fut = verify._in_background(self.raise_timeout)
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            verify._wait(fut)
        self.assertLess(time.monotonic() - t0, 3)

    def test_swallow_returns_none_on_errors(self):
        fut = verify._in_background(self.raise_timeout)
        self.assertIsNone(verify._wait(fut, swallow=True))

    def test_swallow_still_lets_interrupts_through(self):
        def cancelled():
            raise proc.Cancelled("子进程被中断")

        with self.assertRaises(KeyboardInterrupt):
            verify._wait(verify._in_background(cancelled), swallow=True)

    def test_result_comes_back(self):
        self.assertEqual(verify._wait(verify._in_background(lambda: 42)), 42)
        self.assertIsNone(verify._wait(None))

    @staticmethod
    def raise_timeout():
        # 等价于 OSError(errno.ETIMEDOUT, ...)：Python 会把它构造成 TimeoutError
        raise TimeoutError("Connection timed out")


class PilotCheckTests(unittest.TestCase):
    """编码前预演：用抽检窗口把选中的 CRF 先编一遍。"""

    def setUp(self):
        self.cfg = make_cfg()
        self.cfg["verify"]["vmaf_segments"] = 2
        self.cfg["verify"]["vmaf_sample_seconds"] = 5
        self.scores = [96.0, 94.0]
        self.extracted = []
        self.encoded = []
        self.orig_extract = vmaf.extract_segment
        self.orig_encode = encode.encode_sample
        self.orig_score = vmaf.measure
        vmaf.extract_segment = self.fake_extract
        encode.encode_sample = self.fake_encode
        vmaf.measure = self.fake_score
        self.log = logging.getLogger("pilot-test")
        self.log.addHandler(logging.NullHandler())

    def tearDown(self):
        vmaf.extract_segment = self.orig_extract
        encode.encode_sample = self.orig_encode
        vmaf.measure = self.orig_score

    def fake_extract(self, ff, src, start, seconds, out, codec="libx264",
                     **kw):
        self.extracted.append((Path(src).name, round(start, 3)))
        Path(out).write_bytes(b"ref")

    def fake_encode(self, ff, ref, crf, cfg, out):
        self.encoded.append((Path(ref).name, round(crf, 2)))
        Path(out).write_bytes(b"x" * 1000)

    def fake_score(self, ff, dist, ref, shift=0, **kw):
        return self.scores[len(self.encoded) - 1]

    def check(self, **kw):
        return verify.pilot_check(
            helpers.FakeTools(), Path("a.mkv"), 600.0,
            self.cfg["encode"]["av1"], 30.0, self.cfg, log=self.log, **kw)

    def test_pass_reports_mean_worst_and_bitrate(self):
        mean, worst, bitrate, msg = self.check()
        self.assertAlmostEqual(mean, 95.0)
        self.assertAlmostEqual(worst, 94.0)
        self.assertEqual(bitrate, 1600)  # 2 × 1000 字节 / (2 段 × 5s) × 8
        self.assertEqual(msg, "")
        self.assertEqual(len(self.extracted), 2, "每段一条参考片段")
        self.assertEqual([crf for _name, crf in self.encoded], [30.0, 30.0])

    def test_bad_segment_reports_failure(self):
        self.scores = [99.0, 80.0]
        _mean, worst, _bitrate, msg = self.check()
        self.assertAlmostEqual(worst, 80.0)
        self.assertIn("低于单段下限", msg)
        self.assertIn("80.00", msg)

    def test_threshold_can_be_overridden_for_remux(self):
        self.scores = [97.0, 97.0]
        mean, worst, _bitrate, msg = self.check(mean_threshold=98.0,
                                                min_segment=98.0)
        self.assertAlmostEqual(mean, 97.0)
        self.assertAlmostEqual(worst, 97.0)
        self.assertIn("低于单段下限 98.0", msg)

    def test_unknown_duration_is_not_measured(self):
        mean, worst, bitrate, msg = verify.pilot_check(
            helpers.FakeTools(), Path("a.mkv"), 0.0,
            self.cfg["encode"]["av1"], 30.0, self.cfg, log=self.log)
        self.assertIsNone(mean)
        self.assertIsNone(worst)
        self.assertEqual(bitrate, 0)
        self.assertIn("时长", msg)
        self.assertEqual(self.extracted, [])

    def test_encode_failure_propagates_to_the_caller(self):
        def boom(*a, **kw):
            raise encode.EncodeError("sample encode failed")

        encode.encode_sample = boom
        with self.assertRaises(encode.EncodeError):
            self.check()


class VmafModelSelectionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()

    def test_4k_source_gets_the_4k_model(self):
        info = make_info(width=3840, height=2160)
        self.assertEqual(verify.vmaf_model(info, self.cfg),
                         vmaf.MODEL_4K)

    def test_1080p_source_gets_the_default(self):
        self.assertEqual(verify.vmaf_model(make_info(), self.cfg), "")

    def test_rotated_1080p_source_uses_display_dimensions(self):
        """1088x1920 + 旋转 90° 转正后是 1920x1088，不是 4K。"""
        info = make_info(width=1088, height=1920, rotation=90)
        self.assertEqual(verify.vmaf_model(info, self.cfg), "")

    def test_switch_can_be_turned_off(self):
        self.cfg["verify"]["vmaf_4k_model"] = False
        info = make_info(width=3840, height=2160)
        self.assertEqual(verify.vmaf_model(info, self.cfg), "")


class VmafSpotCheckTests(unittest.TestCase):
    """用替身挡掉 ffmpeg，只验证参数处理与结果判定。"""

    def setUp(self):
        self.cfg = make_cfg()
        self.cfg["verify"]["vmaf_segments"] = 2
        self.cfg["verify"]["vmaf_sample_seconds"] = 5
        self.extracted = []
        self.rates = []
        self.scores = [96.0, 94.0]
        self.shifts = []
        self.orig_extract = vmaf.extract_segment
        self.orig_score = vmaf.measure
        vmaf.extract_segment = lambda ff, src, start, secs, out, codec="libx264", **kw: (
            self.extracted.append((Path(src).name, round(start, 3))),
            self.rates.append(kw.get("rate", "")))
        vmaf.measure = self.fake_score

    def fake_score(self, ff, dist, ref, shift=0, **kw):
        self.shifts.append(shift)
        return self.scores[len(self.extracted) // 2 - 1]

    def tearDown(self):
        vmaf.extract_segment = self.orig_extract
        vmaf.measure = self.orig_score

    def check(self, duration=600.0, fps=0.0, rate=""):
        return verify.vmaf_spot_check(FakeTools(), Path("a.mkv"),
                                      Path("b.mkv"), duration, self.cfg,
                                      fps=fps, rate=rate)

    def check_mean_msg(self, duration=600.0, fps=0.0, rate=""):
        mean, _worst, msg = self.check(duration, fps, rate)
        return mean, msg

    def test_disabled_is_not_reported_as_unavailable(self):
        self.cfg["verify"]["vmaf_enabled"] = False
        self.assertEqual(self.check(), (None, None, ""))
        self.assertEqual(self.extracted, [])

    def test_mean_above_threshold_passes(self):
        mean, worst, msg = self.check()
        self.assertAlmostEqual(mean, 95.0)
        self.assertAlmostEqual(worst, 94.0)
        self.assertEqual(msg, "")
        self.assertEqual(len(self.extracted), 4, "2 segments x ref+dist")

    def test_abort_before_the_first_segment_extracts_nothing(self):
        stop = threading.Event()
        stop.set()
        mean, worst, msg = verify.vmaf_spot_check(
            FakeTools(), Path("a.mkv"), Path("b.mkv"), 600.0, self.cfg,
            abort=stop)
        self.assertIsNone(mean)
        self.assertIn("提前停下", msg)
        self.assertEqual(self.extracted, [])

    def test_abort_stops_after_the_current_segment(self):
        """解码那边判了失败：手上这段量完就停，不再抽下一段。"""
        stop = threading.Event()

        def score_then_abort(ff, dist, ref, shift=0, **kw):
            stop.set()
            return 96.0

        vmaf.measure = score_then_abort
        mean, _worst, msg = verify.vmaf_spot_check(
            FakeTools(), Path("a.mkv"), Path("b.mkv"), 600.0, self.cfg,
            abort=stop)
        self.assertIsNone(mean)
        self.assertEqual(len(self.extracted), 2, "only the first segment")

    def test_target_rate_is_used_for_every_extraction(self):
        """参考段和产物段都按目标帧率抽，VFR 才不会两套丢帧网格错位。"""
        self.check(fps=30.0, rate="30")
        self.assertEqual(self.rates, ["30", "30", "30", "30"])

    def test_mean_below_threshold_reports_every_segment(self):
        self.cfg["verify"]["vmaf_min_segment"] = 0.0
        self.scores = [80.0, 82.0]
        mean, msg = self.check_mean_msg()
        self.assertAlmostEqual(mean, 81.0)
        self.assertIn("低于阈值", msg)
        self.assertIn("80.00", msg)
        self.assertIn("82.00", msg)

    def test_one_bad_segment_fails_even_when_the_mean_passes(self):
        """99/99/81 的均值是 93，够过阈值，但那一段是看得出来的。"""
        self.cfg["verify"]["vmaf_segments"] = 3
        self.scores = [99.0, 99.0, 81.0]
        mean, msg = self.check_mean_msg()
        self.assertAlmostEqual(mean, 93.0)
        self.assertIn("低于单段下限", msg)
        self.assertIn("81.00", msg)

    def test_per_segment_floor_can_be_disabled(self):
        self.cfg["verify"]["vmaf_segments"] = 3
        self.cfg["verify"]["vmaf_min_segment"] = 0.0
        self.scores = [99.0, 99.0, 81.0]
        mean, msg = self.check_mean_msg()
        self.assertAlmostEqual(mean, 93.0)
        self.assertEqual(msg, "")

    def test_zero_segments_still_measures_once(self):
        self.cfg["verify"]["vmaf_segments"] = 0
        mean, msg = self.check_mean_msg()
        self.assertAlmostEqual(mean, 96.0)
        self.assertEqual(msg, "")

    def test_garbage_segment_count_falls_back_to_default(self):
        self.cfg["verify"]["vmaf_segments"] = "three"
        self.scores = [96.0, 96.0, 96.0]
        mean, _ = self.check_mean_msg()
        self.assertEqual(len(self.extracted), 6)
        self.assertAlmostEqual(mean, 96.0)

    def test_unknown_duration_is_reported(self):
        mean, msg = self.check_mean_msg(duration=0.0)
        self.assertIsNone(mean)
        self.assertIn("时长", msg)
        self.assertEqual(self.extracted, [])

    def test_ffmpeg_failure_is_surfaced_not_raised(self):
        def boom(*a, **kw):
            raise vmaf.VmafError("libvmaf failed: no such filter")

        vmaf.measure = boom
        mean, msg = self.check_mean_msg()
        self.assertIsNone(mean)
        self.assertIn("no such filter", msg)

    def test_sample_never_starts_past_the_end(self):
        self.check(duration=8.0)
        for _name, start in self.extracted:
            self.assertGreaterEqual(start, 0.0)
            self.assertLessEqual(start, 8.0)

    def test_short_file_is_not_measured_five_times(self):
        """片子比样本还短时几段会挤到同一个切点，量一次就够。"""
        self.cfg["verify"]["vmaf_segments"] = 5
        self.cfg["verify"]["vmaf_sample_seconds"] = 20
        mean, msg = self.check_mean_msg(duration=10.0)
        self.assertEqual(msg, "")
        self.assertAlmostEqual(mean, 96.0)
        self.assertEqual(len(self.extracted), 2,
                         "1 segment x ref+dist, not 5 copies of the same one")

    def test_reference_and_distorted_share_one_cut_point(self):
        self.check(fps=24000 / 1001)
        starts = [s for _n, s in self.extracted]
        self.assertEqual(starts[0], starts[1], "ref/dist must be cut alike")
        self.assertEqual(starts[2], starts[3])

    def test_cut_points_land_between_frames(self):
        """切点必须落在帧间隙里，否则容器时间戳取整会让两边错开一帧。"""
        fps = 24000 / 1001
        self.check(fps=fps)
        for _name, start in self.extracted:
            offset = (start * fps) % 1.0
            self.assertAlmostEqual(offset, 0.5, places=2,
                                   msg=f"{start}s sits on a frame boundary")

    def test_low_segment_is_rechecked_for_a_frame_offset(self):
        """错帧量出来的低分不该判死刑：挪一帧还原后按真实分数算。"""
        def score(ff, dist, ref, shift=0, **kw):
            self.shifts.append(shift)
            return 95.0 if shift else 40.0

        vmaf.measure = score
        mean, msg = self.check_mean_msg()
        self.assertAlmostEqual(mean, 95.0)
        self.assertEqual(msg, "")
        self.assertIn(1, self.shifts)

    def test_genuinely_bad_segment_still_fails(self):
        """挪帧也救不回来的低分说明画质真的坏了，必须照旧判失败。"""
        vmaf.measure = lambda ff, dist, ref, shift=0, **kw: 70.0
        mean, msg = self.check_mean_msg()
        self.assertAlmostEqual(mean, 70.0)
        self.assertIn("70.00", msg)

    def test_good_scores_are_not_rechecked(self):
        self.check()
        self.assertEqual(self.shifts, [0, 0], "no extra vmaf runs when passing")

    def test_failure_message_says_where_it_measured(self):
        self.scores = [80.0, 82.0]
        _mean, msg = self.check_mean_msg(duration=600.0)
        self.assertRegex(msg, r"80\.00@\d+s")
        self.assertRegex(msg, r"82\.00@\d+s")


class FakeTools:
    ffmpeg = "ffmpeg"
    ffprobe = "ffprobe"


if __name__ == "__main__":
    unittest.main()

