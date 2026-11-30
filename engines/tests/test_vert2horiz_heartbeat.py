#!/usr/bin/env python3
"""竖转横长阶段必须发 worker 认得的心跳（stuckTaskLoop 误杀回归）。

背景（2026-11-30 生产）：
  竖转横的两个整片级长阶段——analyze_faces 逐帧人脸分析、apply_*_crop 的
  ffmpeg 整片重编码——原来只往 stdout 打裸文本（「  分析进度: N/M (x%)」），
  或直接 `subprocess.run(...)` 一个字都不写。而 worker 侧
  slice-worker/task_executor.go:452-481 的 parseEngineLine **只认三种前缀**
  （PROGRESS:/STAGE:/OUTPUT:），其它行整条丢弃；只有这三种会走到
  worker.go:1425 emitProgress，而 emitProgress 是 RunningTask.LastProgress
  唯一的刷新点（worker.go:1432）。于是
  worker.go:633 stuckTaskLoop 按 worker.json 的 stuck_task_minutes（现网 30）
  把还在正常跑的任务判成卡死 → Cancel() 强杀 → requeueStuckTask 重投，
  max_retries=2 耗尽后任务判 failed。
  实测：21 分钟竖屏源（720x1280）动态模式分析段 31 分钟无心跳，
  任务 da238038 两次被「检测到卡死任务（进度已停更 31m0s）」误杀。

本用例钉住的契约：
  1. 长阶段必须周期性发 `STAGE:` 行（只用 STAGE：数字进度归切片主循环，
     预处理阶段报 PROGRESS 会让进度条来回跳）。
  2. 心跳必须由「真的观察到推进」驱动——卡住就不发，否则 stuckTaskLoop
     的防挂起保护（#242）形同废掉；所以同时断言 ffmpeg 失败仍按非零抛出。
  3. 两个 apply_*_crop 不得再回到静默的 `subprocess.run(cmd, check=True)`。

依赖：
  用例 1-3 与 5 需要 opencv-python + ffmpeg（生产在 clip-slice-worker 镜像里都有）；
  用例 0 纯静态读源码，无依赖。
  缺依赖时相应用例记为 SKIP 并以退出码 3 结束——**别把 3 当通过**，
  那是「没真正跑起来」，不是「跑通了」。

用法：
  python3 engines/tests/test_vert2horiz_heartbeat.py
退出码：0=全部通过 / 1=失败 / 3=因缺依赖未完整执行。
"""
import contextlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile

_ENGINES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
_ENGINE_PATH = os.path.join(_ENGINES_DIR, "vert2horiz_crop.py")

# worker 侧 parseEngineLine 认可的心跳前缀（要改得同步改 Go）
_WORKER_ACCEPTED = re.compile(r"^(PROGRESS:[^\s]|STAGE:|OUTPUT:)")

_skipped = []
_failures = []


class SkipTest(Exception):
    pass


def _load_engine():
    spec = importlib.util.spec_from_file_location("v2h_hb_mod", _ENGINE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _check(name, fn):
    try:
        fn()
        print(f"  [{name}] OK")
    except SkipTest as exc:
        _skipped.append(f"{name}: {exc}")
        print(f"  [{name}] SKIP（{exc}）")
    except Exception as exc:  # noqa: BLE001
        _failures.append(f"{name}: {type(exc).__name__}: {exc}")
        print(f"  [{name}] FAIL: {type(exc).__name__}: {exc}")


def _relax_throttle(v2h):
    """放开测试内的心跳节流（测试源只有几秒，不放开看不到多次打点）。

    修复前的模块没有 HB_MIN_INTERVAL_S，这里刻意用 hasattr 兜住：
    「符号不存在」不是本用例要钉的缺陷，「长阶段一条心跳都没有」才是。
    直接访问属性会让 B 组（修复前引擎）以 AttributeError 翻红，
    把真正的原因（没有 STAGE 心跳）掩盖掉。
    """
    had = hasattr(v2h, "HB_MIN_INTERVAL_S")
    old = getattr(v2h, "HB_MIN_INTERVAL_S", None)
    if had:
        v2h.HB_MIN_INTERVAL_S = 0.0
    return had, old


def _restore_throttle(v2h, state):
    had, old = state
    if had:
        v2h.HB_MIN_INTERVAL_S = old


def _make_vertical_source(path, seconds=8, size="720x1280", fps=25):
    """造一段无真人脸的竖屏测试源（灰底 + 静音音轨）。"""
    cmd = [
        "ffmpeg", "-f", "lavfi", "-i", f"color=c=0x808080:s={size}:r={fps}:d={seconds}",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-shortest",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "32k", "-y", path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class _NoFaceDetector:
    """免模型检测器桩：心跳契约与是否检到人脸无关。"""

    def detect(self, frame):
        return []


def _capture(fn):
    """跑 fn，收本进程 stdout（ffmpeg 的 stderr 原样走容器日志，不接管）。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ret = fn()
    return buf.getvalue(), ret


def _stage_lines(out, keyword=None):
    lines = [ln for ln in out.splitlines() if ln.startswith("STAGE:")]
    if keyword is not None:
        lines = [ln for ln in lines if keyword in ln]
    return lines


def _percent_sequence(lines):
    return [int(m.group(1)) for ln in lines
            for m in [re.search(r"\b(\d+)%", ln)] if m]


# ---------------------------------------------------------------------------
# 用例 1：analyze_faces 逐帧分析段要发 STAGE 心跳，比例单调不回退
# ---------------------------------------------------------------------------
def test_analyze_phase_emits_prefixed_heartbeat():
    if shutil.which("ffmpeg") is None:
        raise SkipTest("缺少 ffmpeg，无法造测试源")
    try:
        v2h = _load_engine()
    except ImportError as exc:
        raise SkipTest(f"缺少 OpenCV 依赖：{exc}")

    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "src.mp4")
        _make_vertical_source(src, seconds=8)

        state = _relax_throttle(v2h)
        try:
            out, _ret = _capture(
                lambda: v2h.analyze_faces(src, detect_interval=2,
                                          smooth_window=5, detector=_NoFaceDetector()))
        finally:
            _restore_throttle(v2h, state)

        lines = _stage_lines(out)
        if not lines:
            raise AssertionError(
                "analyze_faces 整段没有发出一条 STAGE: 心跳行；裸文本进度 worker "
                f"不认（parseEngineLine 只认三种前缀）。实际 stdout=\n{out!r}"
            )
        for ln in lines:
            if not _WORKER_ACCEPTED.match(ln):
                raise AssertionError(f"心跳行前缀不被 worker 识别：{ln!r}")
        pcts = _percent_sequence(lines)
        if len(pcts) < 2:
            raise AssertionError(f"分析段只打到 {len(pcts)} 个百分比点，无法证明在推进：{lines}")
        if pcts != sorted(pcts):
            raise AssertionError(f"分析段百分比回退：{pcts}")
        if pcts[-1] < 50:
            raise AssertionError(f"分析段结尾百分比应接近完成，实际 {pcts}")
        print(f"        分析段心跳 {len(lines)} 条，百分比 {pcts[0]}%→{pcts[-1]}%")


# ---------------------------------------------------------------------------
# 用例 2/3：ffmpeg 重编码段要发心跳（原 subprocess.run 全程静默＝被误杀的点）
# ---------------------------------------------------------------------------
def _crop_encode_heartbeat(v2h, apply_fn, label, dynamic=False):
    if shutil.which("ffmpeg") is None:
        raise SkipTest("缺少 ffmpeg")

    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "src.mp4")
        dst = os.path.join(td, "out.mp4")
        _make_vertical_source(src, seconds=10, fps=25)
        if dynamic:
            # 250 帧逐帧裁切参数，模拟 generate_dynamic_crop_params 的产物
            params = [{"frame": i, "crop_w": 720, "crop_h": 405, "crop_x": 0,
                       "crop_y": 120 + (i % 30)} for i in range(250)]
            call = lambda: apply_fn(src, dst, params, fps=25,  # noqa: E731
                                    output_size="1280x720")
        else:
            params = {"crop_w": 720, "crop_h": 405, "crop_x": 0, "crop_y": 120}
            call = lambda: apply_fn(src, dst, params)  # noqa: E731

        state = _relax_throttle(v2h)
        try:
            out, _r = _capture(call)
        finally:
            _restore_throttle(v2h, state)

        lines = _stage_lines(out, label)
        if not lines:
            raise AssertionError(
                f"{label} 段没有 STAGE 心跳（正是 2026-11-30 被 stuckTaskLoop "
                f"误杀的那一段）。stdout=\n{out!r}"
            )
        if not os.path.exists(dst) or os.path.getsize(dst) == 0:
            raise AssertionError("心跳有了但成品没出来（-progress 插入破坏了 ffmpeg 命令行）")
        pcts = _percent_sequence(lines)
        if pcts and pcts != sorted(pcts):
            raise AssertionError(f"编码段百分比回退：{pcts}")
        if not pcts or pcts[-1] < 50:
            raise AssertionError(f"编码段心跳未跟到收尾，最后比例 {pcts[-1:]}：{lines[-3:]}")
        print(f"        {label} 心跳 {len(lines)} 条（{pcts[0]}%→{pcts[-1]}%），"
              f"成品 {os.path.getsize(dst)}B")


def test_fixed_crop_encode_heartbeat():
    try:
        v2h = _load_engine()
    except ImportError as exc:
        raise SkipTest(f"缺少 OpenCV 依赖：{exc}")
    _crop_encode_heartbeat(v2h, v2h.apply_fixed_crop, "竖转横固定裁切编码中")


def test_dynamic_crop_encode_heartbeat():
    """动态段是本批生产事故的实际路径（sendcmd + 整片重编码）。"""
    try:
        v2h = _load_engine()
    except ImportError as exc:
        raise SkipTest(f"缺少 OpenCV 依赖：{exc}")
    _crop_encode_heartbeat(v2h, v2h.apply_dynamic_crop, "竖转横动态裁切编码中",
                           dynamic=True)


# ---------------------------------------------------------------------------
# 用例 4：失败语义不能因为改成 Popen 而丢掉（否则真卡死会被心跳掩盖）
# ---------------------------------------------------------------------------
def test_crop_failure_still_raises():
    """走公开入口：源文件不存在必须照样抛错。

    新引擎里 run_ffmpeg_with_heartbeat 不能「无条件定时发心跳」，也不能把
    ffmpeg 的非零退出吞成成功——那是本缺陷的镜像面：把真挂死喂成活着。
    """
    try:
        v2h = _load_engine()
    except ImportError as exc:
        raise SkipTest(f"缺少 OpenCV 依赖：{exc}")
    if shutil.which("ffmpeg") is None:
        raise SkipTest("缺少 ffmpeg")

    with tempfile.TemporaryDirectory() as td:
        missing = os.path.join(td, "nope.mp4")
        params = {"crop_w": 720, "crop_h": 405, "crop_x": 0, "crop_y": 120}
        try:
            _capture(lambda: v2h.apply_fixed_crop(missing, os.path.join(td, "out.mp4"), params))
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 0:
                raise AssertionError("失败退出码为 0，等于把错误吞了")
            return
        raise AssertionError(
            "源文件不存在却正常返回——失败语义丢了，真卡死/真失败会被心跳掩盖"
        )


# ---------------------------------------------------------------------------
# 用例 5：静态契约——两个裁切入口不得再回到静默的 subprocess.run
# ---------------------------------------------------------------------------
def test_source_no_longer_uses_silent_subprocess_run():
    with open(_ENGINE_PATH, encoding="utf-8") as f:
        text = f.read()

    for fn_name in ("apply_fixed_crop", "apply_dynamic_crop"):
        m = re.search(rf"\ndef {fn_name}\(.*?(?=\ndef |\Z)", text, re.S)
        if not m:
            raise AssertionError(f"源码里找不到 {fn_name}")
        body = m.group(0)
        if re.search(r"subprocess\.run\(\s*cmd\s*,\s*check=True\s*\)", body):
            raise AssertionError(
                f"{fn_name} 又用回 subprocess.run(cmd, check=True)——"
                "整段重编码期间没有任何心跳，长片会被 stuckTaskLoop 误杀"
            )
        if "run_ffmpeg_with_heartbeat" not in body:
            raise AssertionError(f"{fn_name} 未走带心跳的 ffmpeg runner")

    if "STAGE:" not in text:
        raise AssertionError("模块里没有任何 STAGE: 心跳输出")
    # 预处理阶段不许发 PROGRESS：数字进度归切片主循环，报了会让进度条来回跳
    if re.search(r'print\(f?"PROGRESS:|emit_heartbeat.*PROGRESS:', text):
        raise AssertionError(
            "vert2horiz 里出现了 PROGRESS: ——预处理阶段应只用 STAGE，"
            "否则会与 slice.py 按分片数算出的进度互相覆盖"
        )


def main():
    print("竖转横长阶段心跳契约回归")
    _check("5-静态", test_source_no_longer_uses_silent_subprocess_run)
    _check("1-分析段", test_analyze_phase_emits_prefixed_heartbeat)
    _check("2-固定裁切编码段", test_fixed_crop_encode_heartbeat)
    _check("3-动态裁切编码段", test_dynamic_crop_encode_heartbeat)
    _check("4-失败语义", test_crop_failure_still_raises)

    if _failures:
        print("\nFAIL：")
        for f in _failures:
            print(f"  - {f}")
        return 1
    if _skipped:
        print("\nINCOMPLETE（退出码 3，不是通过）：")
        for s in _skipped:
            print(f"  - {s}")
        return 3
    print("\nPASS: 竖转横三个长阶段均发 STAGE 心跳、百分比单调、成品照旧产出、失败语义保留")
    return 0


if __name__ == "__main__":
    sys.exit(main())
