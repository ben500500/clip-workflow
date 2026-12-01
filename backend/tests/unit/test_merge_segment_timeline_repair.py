"""合并分段的「时间戳体检 + 自动重定时」守卫（1201「合并剧集播到 8 分钟就停」复盘落地）。

现象（生产实测，两条交付剧集一模一样）：声明 24:56 的成片里
0–7:22 正常 → 7:22–11:31 定在「哈哈哈」玉佩帧（248.7s，逐帧 md5 相同）
→ 11:31–12:27 高速闪烁（8507 帧挤在 56.6s ≈ 150fps）→ 12:27–18:40 纯黑（372.8s）
→ 18:40–19:57 又闪（14661 帧 / 76.7s ≈ 191fps）→ 19:57–24:56 **只剩声音**（299.25s）。

根因不在合并，而在**分段素材**：帧声明时长（stts）合计 ≈ 音频总长，PTS 却按
~1/15000s 步进——画面一帧没丢，只是被压进了极短的区间。`-c copy` 拼接不改段内间隔、
只按各段声明时长推进偏移，于是忠实复现了坏结构。

这组用例钉五件事，都是复盘里真金白银换来的口径，改代码的人很容易顺手改掉：

1. `_merge_part_verdict` 的判据三态（ok / retime / broken）与阈值边界——**特别是
   `retime` 的说明里绝不能出现「无法自动修复」**，那是调用方唯一的拦截关键字；
2. 「视频轨提前结束」必须判成 broken。它只查 `max_gap` 是查不出来的（排序后的 PTS
   序列里段尾缺口不构成空洞），而 1201 那 299.25s 有声无画正是这一类；
   反过来压缩判据**不能只靠 Σ帧声明时长**——容器实测 ffmpeg 压出来的坏片 packet
   `duration_time` 是 N/A，Σstts = 0，此时只有「帧数 ÷ PTS 跨度」认得出压缩；
3. 探不出可信依据时**不动**素材（`ok`），别拿体检失败当缺陷拦下一批能用的片子；
4. `_probe_video_track` 算空洞前必须先 `pts.sort()`——packet 是解码序，B 帧会让相邻
   PTS 差出现几千次负值，按解码序差分会把重排误判成断流；
5. `_retime_video` 只能 `libx264` + `-fps_mode`：`h264_videotoolbox` 实测静默丢帧
   （8570 → 5745），`-vsync` 在容器/本机 ffmpeg 9 里已被移除。

外加两道开关守卫：合并产物的拦截阈值用宽档（3s）而不是逐集标注档（0.5s），
以及总闸 `MULTI_UPLOAD_SECOND_DIFF_DETECT` 不许被悄悄改回 False。

全程不连库、不碰 MinIO、不执行 ffmpeg。
"""

import ast
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:////tmp/_unit_merge_retime.db")
os.environ.setdefault("JWT_SECRET", "u" * 64)
os.environ.setdefault("MINIO_ACCESS_KEY", "test")
os.environ.setdefault("MINIO_SECRET_KEY", "testtest")

from app.api import upload as up
from app.config import settings

UPLOAD_SRC = Path(up.__file__).read_text(encoding="utf-8")
BLOCK_KEYWORD = "无法自动修复"   # verdict 与调用方之间唯一的耦合点，改动要同步两处


# ── 1) 三态判据 ────────────────────────────────────────────────────────────
def test_healthy_part_is_left_alone():
    """帧声明时长 ≈ PTS 跨度 ≈ 音频、且无大空洞 → 不动，照旧走秒级 -c copy。"""
    state, note, rate = up._merge_part_verdict(0, {
        "ok": True, "frames": 15000, "pts_span": 500.0,
        "stts_sum": 500.2, "max_gap": 0.04, "audio_dur": 500.5,
    })
    assert (state, note, rate) == ("ok", "", 0.0), f"健康段被判成 {state}：{note}"


def test_compressed_part_becomes_retime_with_audio_derived_rate():
    """1201 ep2 那类：36000 帧只铺了 2.4s（PTS 步进 ~1/15000），音频却有 1200s。"""
    state, note, rate = up._merge_part_verdict(1, {
        "ok": True, "frames": 36000, "pts_span": 2.4,
        "stts_sum": 1200.0, "max_gap": 0.0, "audio_dur": 1200.0,
    })
    assert state == "retime", f"压缩段没被认出来（判成 {state}：{note}）"
    assert rate == 36000 / 1200.0 == 30.0, f"重定时帧率应为 帧数/音频时长，实际 {rate}"
    assert "第2段" in note, "说明要带段号（1 起），否则用户不知道该重导哪一段"
    assert BLOCK_KEYWORD not in note, (
        "retime 是「已修好」，说明里带上拦截关键字会被调用方当成缺陷拦下——"
        f"两处口径必须解耦：{note}"
    )


def test_retime_rate_can_be_non_integer():
    """源是 29.97fps 时 rate 会带小数，取整就变成 1/1000s 级的音画漂移。"""
    state, _, rate = up._merge_part_verdict(0, {
        "ok": True, "frames": 17982, "pts_span": 1.0,
        "stts_sum": 600.0, "max_gap": 0.0, "audio_dur": 600.0,
    })
    assert state == "retime"
    assert rate == 17982 / 600.0 and abs(rate - 29.97) < 0.01, f"帧率被改了：{rate}"


def test_interior_hole_is_broken_not_retime():
    """帧声明时长与 PTS 跨度对得上（不是压缩）但段内有 248.7s 空洞 → 真缺画面。"""
    state, note, rate = up._merge_part_verdict(0, {
        "ok": True, "frames": 20000, "pts_span": 600.0,
        "stts_sum": 595.0, "max_gap": 248.7, "audio_dur": 600.0,
    })
    assert state == "broken", f"248.7s 空洞被判成 {state}"
    assert BLOCK_KEYWORD in note and rate == 0.0
    assert "中间缺" in note, f"段内空洞要说清位置：{note}"


def test_video_track_ending_early_is_broken():
    """1201 尾段那 299.25s「有声无画」：时间戳正常、没有空洞，只有视频轨提前结束。

    只查 max_gap 会判成 ok（缺口在最后一帧之后，排序后的 PTS 序列里不成洞）。
    这条用例就是当年漏判的那一格。
    """
    state, note, _ = up._merge_part_verdict(2, {
        "ok": True, "frames": 15000, "pts_span": 500.0,
        "stts_sum": 500.0, "max_gap": 0.04, "audio_dur": 799.25,
    })
    assert state == "broken", f"视频轨短 299.25s 被判成 {state}——尾段会只剩声音"
    assert BLOCK_KEYWORD in note and "比自己的音频短" in note
    assert "第3段" in note


def test_silent_part_is_never_retimed():
    """没有音频基准就别擅自铺时间轴——无从判断正确时长，改错比不改更糟。"""
    for audio in (None, 0, -1):
        state, note, rate = up._merge_part_verdict(0, {
            "ok": True, "frames": 36000, "pts_span": 2.4,
            "stts_sum": 1200.0, "max_gap": 0.0, "audio_dur": audio,
        })
        assert (state, note, rate) == ("ok", "", 0.0), f"无声段（audio={audio}）被动了"


def test_unprobeable_part_is_never_retimed_or_blocked():
    """体检本身失败（文件读不动/无视频轨）不是素材缺陷，交给总时长校验，别误杀整批。"""
    for prof in ({"ok": False, "frames": 0, "pts_span": 0.0, "stts_sum": 0.0,
                  "max_gap": 0.0, "audio_dur": 600.0},
                 {"ok": True, "frames": 0, "pts_span": 0.0, "stts_sum": 0.0,
                  "max_gap": 0.0, "audio_dur": 600.0}):
        assert up._merge_part_verdict(0, prof)[0] == "ok"


def test_compressed_part_without_stts_is_still_retimed():
    """容器实测的形状：ffmpeg 压出来的坏片 packet `duration_time` 全是 N/A，
    Σstts = 0，此时**只有** 帧数/跨度 能看出压缩。缺这条判据会把可救素材误判成
    「视频轨短于音频 → 无法自动修复」，白白挡掉一批能用的上传。
    """
    state, note, rate = up._merge_part_verdict(1, {
        "ok": True, "frames": 300, "pts_span": 0.024,
        "stts_sum": 0.0, "max_gap": 0.0, "audio_dur": 12.0,
    })
    assert state == "retime", f"stts 探不到时压缩判据失明（判成 {state}：{note}）"
    assert abs(rate - 300 / 12.0) < 1e-9
    assert BLOCK_KEYWORD not in note


def test_single_frame_part_is_left_alone():
    """1 帧的段没有统计意义（跨度恒为 0），别拿它算压缩率。"""
    state, _, _ = up._merge_part_verdict(0, {"ok": True, "frames": 1, "pts_span": 0.0,
                                             "stts_sum": 0.0, "max_gap": 0.0,
                                             "audio_dur": 12.0})
    assert state == "ok"


def test_compress_fps_threshold_sits_above_any_real_source_rate():
    """判据要落在「真实素材帧率」和「被压过的荒谬帧率」之间：短剧源最高 60fps，
    1201 那条实测 ~15000fps。收到 60 以下会把 60fps 源当坏片重编码。"""
    assert 60.0 < up.MERGE_COMPRESS_FPS <= 240.0, up.MERGE_COMPRESS_FPS
    state, _, _ = up._merge_part_verdict(0, {
        "ok": True, "frames": int(60 * 500), "pts_span": 500.0,
        "stts_sum": 500.0, "max_gap": 0.02, "audio_dur": 500.0})
    assert state == "ok", "60fps 源被误判成压缩段"


def test_retime_threshold_is_a_stated_constant_and_borderline_is_ok():
    """边界要写死在常量上：略低于阈值属正常微抖（B 帧/最后一帧取整），不该重编码。"""
    span = 500.0
    for stts, want in ((span * (up.MERGE_STTS_RATIO_RETIME - 0.01), "ok"),
                       (span * up.MERGE_STTS_RATIO_RETIME, "retime")):
        state = up._merge_part_verdict(0, {
            "ok": True, "frames": 15000, "pts_span": span,
            "stts_sum": stts, "max_gap": 0.0, "audio_dur": span,
        })[0]
        assert state == want, f"Σstts/跨度 = {stts / span:.2f} 判成了 {state}（应为 {want}）"
    assert 1.0 < up.MERGE_STTS_RATIO_RETIME < 2.0, "压缩判据阈值被挪出了合理区间"
    assert up.MERGE_PTS_HOLE_WARN >= 3.0, "空洞阈值收到 3s 以下会把正常 GOP 间歇误杀"


# ── 2) 探针自身的两条硬口径（B 帧排序 / 说明话术）──────────────────────────
def test_probe_sorts_pts_before_measuring_gaps():
    """packet 是解码序，B 帧让相邻 PTS 差出现几千次负值——不排序就会把重排当断流。"""
    src = _func_src("_probe_video_track")
    sort_at = src.index("pts.sort()")
    gap_at = src.index("max(")
    assert sort_at < gap_at, "pts.sort() 被挪到空洞计算之后了，B 帧会被误判成缺画面"
    assert re.search(r"max\(\(b - a for a, b in zip\(pts, pts\[1:]\)\)", src), (
        "空洞算法改动前请先读 docstring 里的 B 帧解码序说明"
    )


def test_broken_notes_tell_the_user_to_re_export():
    """两种 broken 的话术都要给出可执行处置（重新导出该段），而不只说「坏了」。"""
    hole = up._merge_part_verdict(0, {"ok": True, "frames": 20000, "pts_span": 600.0,
                                      "stts_sum": 595.0, "max_gap": 248.7,
                                      "audio_dur": 600.0})[1]
    tail = up._merge_part_verdict(0, {"ok": True, "frames": 15000, "pts_span": 500.0,
                                      "stts_sum": 500.0, "max_gap": 0.04,
                                      "audio_dur": 799.25})[1]
    for note in (hole, tail):
        assert "重新导出" in note, f"说明没给处置办法：{note}"


# ── 3) 修复配方 ────────────────────────────────────────────────────────────
def test_retime_recipe_is_libx264_with_fps_mode():
    src = _func_src("_retime_video")
    assert '"libx264"' in src, (
        "重定时改用硬件编码了？h264_videotoolbox 实测会**静默丢帧**（8570 → 5745），"
        "修时间戳反而丢画面，宁可慢"
    )
    assert '"-fps_mode"' in src and '"-vsync"' not in src, (
        "-vsync 在 ffmpeg 9（本机/容器实测）已被移除，命令会当场失败"
    )
    assert "setpts=N/" in src, "重定时靠的是按帧序号铺 PTS，别的写法救不了压缩时间戳"
    assert '"-c:a", "copy"' in src.replace("-c:a copy", '"-c:a", "copy"'), (
        "音轨应保持无损拷贝，重定时只动视频时间轴"
    )


def test_concat_retimes_only_the_flagged_part():
    """正常段必须仍是 -c copy（秒级）：每段都重编码会把 25 分钟的合并拖成小时级。"""
    src = _func_src("_ffmpeg_concat")
    assert 'state == "retime"' in src and '"-c", "copy"' in src
    assert src.count("norm_paths.append") == 1


def test_broken_parts_block_the_merge_and_stay_out_of_the_switch():
    """段级缺陷不受 sec_diff_on 影响：1201 那两条就是被「开关关着」放行的。

    判据走 AST 找 `defects` 赋值的**祖先**，而不是比源码先后——
    写成「defects 那段排在 if sec_diff_on 前面」时，把过滤条件塞进列表推导
    （`merge_notes if sec_diff_on else []`）照样过检，等于没守。
    """
    tree = ast.parse(UPLOAD_SRC)
    parents: dict = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    target = next(
        (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
         and n.name == "upload_multi"),
        None,
    )
    assert target is not None, "找不到 upload_multi"
    assign = next(
        (n for n in ast.walk(target)
         if isinstance(n, ast.Assign)
         and any(getattr(t, "id", "") == "defects" for t in n.targets)),
        None,
    )
    assert assign is not None, "upload_multi 里已经没有 defects 这道闸了"
    # 取数本身也不许看开关脸（写成 `merge_notes if sec_diff_on else []` 是同一件事）
    assert "sec_diff_on" not in ast.unparse(assign), (
        f"defects 的取数被挂到开关上了：{ast.unparse(assign)}"
    )

    guarded = []
    node = assign
    while node in parents:
        anc = parents[node]
        if isinstance(anc, ast.If):
            cond = ast.unparse(anc.test)
            if "sec_diff_on" in cond:
                guarded.append(cond)
        node = anc
    assert not guarded, f"defects 拦截被包进了开关分支 {guarded}——关总闸就又会被绕过"

    caller = _func_src("upload_multi")
    at_defects = caller.index(f'if "{BLOCK_KEYWORD}" in n')
    window = caller[at_defects:at_defects + 300]
    assert "HTTPException" in window and "status_code=400" in window, (
        "defects 只提示没拦截？坏片照样会入库"
    )


def test_merged_av_gate_uses_the_wider_threshold():
    """合并产物用 MERGE_AV_BLOCK_DIFF（3s）拦，逐集仍用 _check_av_sync 默认的 0.5s 标注。"""
    caller = _func_src("upload_multi")
    assert re.search(r"_check_av_sync\(\s*merged_path,\s*MERGE_AV_BLOCK_DIFF\s*\)", caller), (
        "合并产物校验退回 0.5s 会误杀——分段自带 1~2s 画面尾巴属可用成品"
    )
    assert up.MERGE_AV_BLOCK_DIFF > 0.5, "合并拦截阈值不得低于逐集标注阈值"
    assert caller.count("_check_av_sync(") == 2, (
        f"upload_multi 里 _check_av_sync 应为 2 处（合并产物 + 逐集标注），"
        f"实际 {caller.count('_check_av_sync(')}"
    )


def test_ffmpeg_concat_still_only_has_one_caller_and_notes_is_optional():
    """notes 必须带默认值：另有两处旧调用/打桩不传它，签名收紧会让它们 TypeError。"""
    sig = re.search(r"async def _ffmpeg_concat\(([^)]*)\)", UPLOAD_SRC).group(1)
    assert "notes: List[str] = None" in sig, f"notes 不再是可选参数：{sig}"
    call_sites = [
        line for line in UPLOAD_SRC.splitlines()
        if "_ffmpeg_concat(" in line and not line.strip().startswith("async def")
    ]
    assert len(call_sites) == 1, f"_ffmpeg_concat 的调用点变成了 {len(call_sites)} 处：{call_sites}"


def test_second_diff_master_switch_defaults_on():
    assert settings.MULTI_UPLOAD_SECOND_DIFF_DETECT is True, (
        "总闸被改回 False 了：玄门奶爸那两条坏剧集就是被 env=False 静默放行的，"
        "请求没带 second_diff_detect 时全程不检测。要关请在具体环境用 env 显式关掉并留原因。"
    )
    env_example = Path(__file__).resolve().parents[3] / ".env.example"
    if env_example.exists():
        line = [l for l in env_example.read_text(encoding="utf-8").splitlines()
                if l.startswith("MULTI_UPLOAD_SECOND_DIFF_DETECT=")]
        assert line == ["MULTI_UPLOAD_SECOND_DIFF_DETECT=true"], (
            f".env.example 与代码默认值漂移：{line}"
        )


def _func_src(name: str) -> str:
    """按 AST 取某个顶层/嵌套函数源码（切片靠行列，避免手工找右边界）。"""
    tree = ast.parse(UPLOAD_SRC)
    lines = UPLOAD_SRC.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return "\n".join(lines[node.lineno - 1:node.end_lineno])
    raise AssertionError(f"upload.py 里找不到 {name}——是改名了还是被删了？")
