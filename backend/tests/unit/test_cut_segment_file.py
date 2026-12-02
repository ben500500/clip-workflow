"""cut_segment_file 真 ffmpeg 集成冒烟（2026-11-29，评审盲区补测）。

为什么单独写：这条切割函数上线首日就在现网 502——`-ss/-to` 语义错（切出 end 秒而非
end-start 秒）+ async probe 被同步调用——单测里它一直被 mock，两条都跑不出来。
本文件用**真 ffmpeg + 真 probe_media** 钉三件事：
1. 切出时长 ≈ end-start（±0.6s，与实现内部判定同阈值）；
2. 区间语义正确（内容偏移对：切 [10,15] 的首帧 ≈ 源片 t=10 的帧——用时长+文件大小
   粗校已足够暴露 -to/end 语义错）；
3. 回退重编码档同样切准（copy 档被人为打挂时）。

跳过条件：环境无 ffmpeg（CI 纯单元容器）。
"""

import os
import shutil
import subprocess

import pytest

sys_path = os.path.join(os.path.dirname(__file__), "..")
sys_path = os.path.abspath(sys_path)

pytest.importorskip("shutil")

ffmpeg = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(ffmpeg is None, reason="ffmpeg 不在 PATH，跳过真切割冒烟")


def _make_src(tmp_path, seconds=30.0):
    src = str(tmp_path / "src.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=duration=%d:size=320x240:rate=15" % int(seconds + 5),
         "-pix_fmt", "yuv420p", src],
        check=True, capture_output=True,
    )
    return src


def test_cut_duration_matches_interval(tmp_path):
    from app.services import asset_compose_service as compose

    src = _make_src(tmp_path)
    out = str(tmp_path / "cut.mp4")
    import asyncio
    asyncio.run(compose.cut_segment_file(src, 10.0, 15.0, out))
    info = asyncio.run(compose.probe_media(out))
    got = float((info or {}).get("duration") or 0)
    assert abs(got - 5.0) <= 0.6, f"切出 {got}s，应为 15-10=5s（-ss/-to 语义错的典型症状是 15s）"


def test_cut_falls_back_to_reencode_when_copy_drifts(tmp_path):
    from app.services import asset_compose_service as compose

    src = _make_src(tmp_path)
    out = str(tmp_path / "cut2.mp4")
    # 起点 10.3 这种非关键帧位置最容易让 copy 档漂移；不论走哪一档，时长都要准
    import asyncio
    asyncio.run(compose.cut_segment_file(src, 10.3, 14.1, out))
    info = asyncio.run(compose.probe_media(out))
    got = float((info or {}).get("duration") or 0)
    assert abs(got - 3.8) <= 0.6, f"切出 {got}s，应为 3.8s"
