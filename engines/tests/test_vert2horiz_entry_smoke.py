#!/usr/bin/env python3
"""竖转横入口 apply_vert2horiz() 的冒烟回归测试。

背景（2026-11-30 生产事故）：
  commit 27a415c（切片进度细粒度文案）在 apply_vert2horiz 里新增了一行
  `_stage(f"竖转横预处理中（… {vert2horiz_cfg.get('output_size') …}）")`，
  但该函数的形参叫 `cfg`，`vert2horiz_cfg` 只是**调用方 main() 的局部名**，
  在函数作用域里不存在 -> 每次真跑竖转横都在第一行进度文案处 NameError 退出。
  生产表现：slice-worker-1 / slice-worker-2 / 112 三个节点 2026-11-25 起
  5/5 竖转横任务 progress=10、output_count=0、退出码 1。

为什么旧测试没拦住：
  test_vert2horiz_sar_regression.py 直接调内层 apply_fixed_crop /
  apply_dynamic_crop，**从未经过 apply_vert2horiz 这个入口**，所以入口里的
  名字写错对测试完全隐形。本用例把「入口可调用」本身固化为断言。

本用例不依赖 OpenCV / ffmpeg / 真实片源：
  用假的 vert2horiz_crop 模块桩，只验证
    A. 竖屏素材能顺利走过 _stage 那行（即缺陷点），并发出正确文案；
    B. 横屏素材按设计提前返回原路径、不发竖转横文案；
    C. 缺 OpenCV 时抛的是可读的 RuntimeError，而不是 NameError。

用法：
  python3 engines/tests/test_vert2horiz_entry_smoke.py
退出码：0=通过 / 1=失败。
"""
import contextlib
import importlib.util
import io
import os
import sys
import types

_ENGINES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _ENGINES_DIR not in sys.path:
    sys.path.insert(0, _ENGINES_DIR)

_SPEC = importlib.util.spec_from_file_location(
    "slice_v2h_entry_mod", os.path.join(_ENGINES_DIR, "slice.py")
)
_slice = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_slice)


class _StubBreaker(Exception):
    """桩在缺陷点之后立刻抛它，用来证明代码确实执行到了那里。"""


def _make_stub(src_w, src_h):
    def _boom(*a, **k):
        raise _StubBreaker("已越过缺陷点，进入人脸检测阶段")

    return types.SimpleNamespace(
        get_video_info=lambda source: (src_w, src_h, 30.0, 8.0),
        MIN_STEP_DEFAULT=5,
        FACE_MARGIN_DEFAULT=0.3,
        FaceDetector=_boom,
        analyze_faces=_boom,
        generate_dynamic_crop_params=_boom,
        generate_fixed_crop_params=_boom,
        apply_dynamic_crop=_boom,
        apply_fixed_crop=_boom,
    )


def _call_entry(src_w, src_h, cfg):
    """调真实入口，返回 (捕获的 stdout, 抛出的异常或 None, 返回值)。"""
    real = _slice.vert2horiz_crop
    _slice.vert2horiz_crop = _make_stub(src_w, src_h)
    buf = io.StringIO()
    err = None
    ret = None
    try:
        with contextlib.redirect_stdout(buf):
            try:
                ret = _slice.apply_vert2horiz("/nonexistent/source.mp4", cfg)
            except _StubBreaker:
                pass  # 预期：越过缺陷点后由桩接管
            except Exception as exc:  # noqa: BLE001 - 需要按类型判定
                err = exc
    finally:
        _slice.vert2horiz_crop = real
    return buf.getvalue(), err, ret


def test_vertical_source_reaches_stage_label():
    """A. 竖屏素材：必须越过 _stage 那行，并打出 720x1280 → 1280x720 的文案。"""
    out, err, _ret = _call_entry(720, 1280, {"mode": "dynamic", "output_size": "1280x720"})
    if isinstance(err, NameError):
        raise AssertionError(
            "apply_vert2horiz 里存在跨作用域变量名（回归 27a415c 的 "
            f"vert2horiz_cfg 缺陷）：{err}"
        )
    if err is not None:
        raise AssertionError(f"入口在到达进度文案前就异常退出：{type(err).__name__}: {err}")
    if "STAGE:竖转横预处理中（720x1280 → 1280x720" not in out:
        raise AssertionError(f"未输出预期的竖转横进度文案，实际 stdout=\n{out!r}")
    print("  [A] 竖屏入口越过缺陷点并输出 STAGE 文案 OK")


def test_horizontal_source_short_circuits():
    """B. 横屏素材：原路径返回，不发竖转横文案。"""
    out, err, ret = _call_entry(1280, 720, {"mode": "fixed"})
    if err is not None:
        raise AssertionError(f"横屏素材不应抛异常：{type(err).__name__}: {err}")
    if ret != "/nonexistent/source.mp4":
        raise AssertionError(f"横屏素材应原样返回路径，实际 {ret!r}")
    if "STAGE:竖转横预处理中" in out:
        raise AssertionError("横屏素材不应触发竖转横预处理")
    print("  [B] 横屏素材提前返回、不触发预处理 OK")


def test_stage_size_follows_cfg():
    """C. 文案里的目标尺寸必须来自本次 cfg，而不是写死的 1280x720。"""
    out, err, _ret = _call_entry(1080, 1920, {"mode": "dynamic", "output_size": "1920x1080"})
    if err is not None:
        raise AssertionError(f"不应抛异常：{type(err).__name__}: {err}")
    if "STAGE:竖转横预处理中（1080x1920 → 1920x1080" not in out:
        raise AssertionError(f"进度文案未采用 cfg 的 output_size，实际 stdout=\n{out!r}")
    print("  [C] 进度文案随 cfg.output_size 变化 OK")


def test_missing_opencv_raises_readable_error():
    """D. 缺 OpenCV 时应给可读 RuntimeError，而不是 NameError。"""
    real = _slice.vert2horiz_crop
    _slice.vert2horiz_crop = None
    try:
        _slice.apply_vert2horiz("/nonexistent/source.mp4", {"mode": "fixed"})
        raise AssertionError("缺 OpenCV 时应抛 RuntimeError")
    except RuntimeError as exc:
        if "OpenCV" not in str(exc):
            raise AssertionError(f"报错信息应指向 OpenCV 缺失，实际：{exc}")
        print("  [D] 缺 OpenCV 抛可读 RuntimeError OK")
    except NameError as exc:
        raise AssertionError(f"缺 OpenCV 分支出现 NameError：{exc}")
    finally:
        _slice.vert2horiz_crop = real


def main():
    print("竖转横入口 apply_vert2horiz 冒烟回归")
    for fn in (
        test_vertical_source_reaches_stage_label,
        test_horizontal_source_short_circuits,
        test_stage_size_follows_cfg,
        test_missing_opencv_raises_readable_error,
    ):
        fn()
    print("\nPASS: 竖转横入口可调用、进度文案正确、短路分支与缺依赖提示均符合预期")
    return 0


if __name__ == "__main__":
    sys.exit(main())
