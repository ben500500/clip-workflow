#!/usr/bin/env python3
"""slice.py run_ffmpeg 必须发 worker 认得的心跳（F171 同类隐患回归）。

背景（2026-11-30 ~ 12-01 生产）：
  worker 侧只认引擎 stdout 的 PROGRESS:/STAGE:/OUTPUT: 三种前缀行
  （slice-worker/task_executor.go parseEngineLine → worker.go emitProgress 是
  RunningTask.LastProgress 唯一刷新点）。stuckTaskLoop 按 stuck_task_minutes=30
  把「还在正常编码但没发心跳」的任务判成卡死强杀重投，max_retries=2 耗尽后判 failed。
  竖转横的两个整片级阶段已单独修好（vert2horiz_crop.run_ffmpeg_with_heartbeat），
  但**切片主线**的 run_ffmpeg 覆盖着另外一批整片级重编码——角标预叠加到源片、
  字幕打码、文字叠加、拼接、片尾转码——原来一律 subprocess.run 静默阻塞，
  20 分钟级源单段就能超过 30 分钟。本用例把「run_ffmpeg 会发心跳」固化下来。

钉住的契约：
  A. _with_progress_file 只在 ffmpeg 命令上注入，且全局选项紧跟程序名；
     调用方自己写了 -progress 时不得重复注入；
  B. 真跑一段编码：期间必须出现 STAGE: 行，且文案带 out 时间点；
     同时 stderr 不得再出现 ffmpeg 的 \\r 进度刷流行（-nostats 生效）；
  C. 编码失败仍按原样抛 RuntimeError 并带 stderr 片段（心跳不得吃掉报错）；
  D. out_time 不前进时**不得**周期性发心跳——只允许「首次观测」那一条，
     否则 stuckTaskLoop 的防挂起保护（#242）形同废掉，真卡死的任务再也杀不掉；

用法：
  python3 engines/tests/test_slice_ffmpeg_heartbeat.py
退出码：0=全部通过 / 1=失败 / 3=缺 ffmpeg/ffprobe 未完整执行（3 不等于通过）。
"""
import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time

_ENGINES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
_SPEC = importlib.util.spec_from_file_location(
    "slice_hb_mod", os.path.join(_ENGINES_DIR, "slice.py")
)
slice_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(slice_mod)

_failures = []
_skipped = []


def check(name, ok, detail=""):
    print(("  PASS " if ok else "  FAIL ") + name + (f"  —— {detail}" if detail else ""))
    if not ok:
        _failures.append(name)


def skip(name, detail=""):
    print(f"  SKIP {name}  —— {detail}")
    _skipped.append(name)


@contextlib.contextmanager
def capture_stdout():
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        yield buf
    finally:
        sys.stdout = old


# ---------------------------------------------------------------- A. 注入规则
def test_injection_rules():
    prog = "/tmp/x.log"
    args, ok = slice_mod._with_progress_file(["ffmpeg", "-i", "a.mp4", "b.mp4"], prog)
    check("A1 注入并紧跟程序名",
          ok and args[:6] == ["ffmpeg", "-nostdin", "-hide_banner", "-nostats",
                              "-progress", prog] and args[6:] == ["-i", "a.mp4", "b.mp4"],
          " ".join(args))
    _a, ok2 = slice_mod._with_progress_file(["ffprobe", "-i", "a.mp4"], prog)
    check("A2 非 ffmpeg 不注入", not ok2)
    _a, ok3 = slice_mod._with_progress_file(["ffmpeg", "-progress", "-", "-i", "x"], prog)
    check("A3 调用方已有 -progress 时不重复注入", not ok3)
    _a, ok4 = slice_mod._with_progress_file(["/opt/clip-worker/bin/ffmpeg", "-i", "x"], prog)
    check("A4 绝对路径 ffmpeg 也注入", ok4)


# ---------------------------------------------------------------- D. 不发假心跳
def test_no_beat_without_progress(tmp):
    """out_time 恒定不变 → 轮询线程一个字都不许发（保留看门狗杀真卡死的能力）。"""
    path = os.path.join(tmp, "static.log")
    with open(path, "w", encoding="utf-8") as f:
        f.write("out_time_us=1234567\nout_time=00:00:01.234567\nprogress=continue\n")
    hb = slice_mod._ProgressFileHeartbeat(path, "静态源编码中")
    with capture_stdout() as buf:
        hb.start()
        time.sleep(7.0)   # 轮询 2s 一次，跑 3 轮以上
        hb.stop()
    out = buf.getvalue()
    check("D1 out_time 不前进就不发心跳", "STAGE:" not in out, repr(out[:120]))


def test_hms():
    check("D2 时间点格式化", slice_mod._hms(3723_456_789) == "01:02:03",
          slice_mod._hms(3723_456_789))
    p = slice_mod._parse_out_time_us
    check("D3 out_time_us / out_time_ms / out_time= 三种都认",
          p(b"out_time_us=1234567") == 1234567
          and p(b"out_time_ms=1234567") == 1234567
          and p(b"out_time=00:01:02.034567") == 62_034_567
          and p(b"out_time=00:00:03") == 3_000_000
          and p(b"frame=     75") == -1
          and p(b"out_time_us=N/A") == -1
          and p(b"progress=continue") == -1)


# ---------------------------------------------------------------- B/C. 真编码
def _have(binp):
    return shutil.which(binp)


def test_real_encode(tmp):
    src = os.path.join(tmp, "src.mp4")
    # 合成 8 秒 1080p 测试源（含运动，避免空转）
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=size=1920x1080:rate=25:duration=8", "-c:v", "libx264",
         "-preset", "ultrafast", "-y", src],
        check=True, capture_output=True,
    )
    out = os.path.join(tmp, "out.mp4")

    orig_interval = slice_mod.HB_MIN_INTERVAL_S
    slice_mod.HB_MIN_INTERVAL_S = 1.0   # 测机制本身，不等 15 秒
    try:
        with capture_stdout() as buf:
            proc = slice_mod.run_ffmpeg(
                ["ffmpeg", "-i", src, "-vf", "scale=1920:1080", "-c:v", "libx264",
                 "-preset", "veryslow", "-crf", "16", "-an", "-y", out],
                timeout=600, threads=1, stage_label="整片重编码",
            )
    finally:
        slice_mod.HB_MIN_INTERVAL_S = orig_interval

    lines = buf.getvalue()
    stages = [l for l in lines.splitlines() if l.startswith("STAGE:")]
    check("B1 run_ffmpeg 成功返回 0", proc.returncode == 0, f"rc={proc.returncode}")
    # 编码本身可能只有几秒（M3 上 veryslow/1080p/8s 源约 4 秒就跑完），
    # 这里只断言「真实 ffmpeg + 真实注入 + 真实解析」端到端至少发出一条心跳；
    # 周期性由 E 组用可控的进度文件钉死。
    check("B2 真编码端到端发出 STAGE 心跳", len(stages) >= 1, f"{len(stages)} 条：{stages[:2]}")
    check("B3 心跳带 out 时间点", all("out 00:0" in s for s in stages) and bool(stages),
          stages[-1] if stages else "无")
    uniq = {s.split("out ")[1].split("，")[0] for s in stages}
    check("B4 心跳时间点不重复", len(uniq) == len(stages), str(stages))
    check("B5 未污染 proc.stdout（无进度行）", b"out_time" not in (proc.stdout or b""),
          repr((proc.stdout or b"")[:60]))
    check("B6 -nostats 生效（stderr 无 \\r 刷流行）", b"frame=" not in (proc.stderr or b"")
          or b"\r" not in (proc.stderr or b""), repr((proc.stderr or b"")[-60:]))
    dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", out], capture_output=True, text=True)
    check("B7 产物真实存在且时长正确", dur.stdout.strip().startswith("8."),
          dur.stdout.strip())

    # C：失败路径必须照旧抛错并带 stderr 线索
    try:
        with capture_stdout():
            slice_mod.run_ffmpeg(
                ["ffmpeg", "-i", src, "-c:v", "no_such_encoder_xyz", "-y",
                 os.path.join(tmp, "bad.mp4")],
                timeout=60, threads=1,
            )
        check("C1 失败仍抛 RuntimeError", False, "没抛异常")
    except RuntimeError as e:
        msg = str(e)
        check("C1 失败仍抛 RuntimeError", "ffmpeg failed" in msg, msg[:80])
    except Exception as e:  # noqa: BLE001
        check("C1 失败仍抛 RuntimeError", False, f"抛的是 {type(e).__name__}: {e}")


def _stages_of(text):
    return [l for l in text.splitlines() if l.startswith("STAGE:")]


def _out_points(stages):
    return [s.split("out ")[1].split("，")[0] for s in stages]


def test_no_beat_without_progress(tmp):
    """进度文件内容恒定不变 → 最多只发「首次观测」那一条，绝不逐轮发。

    这条是 stuckTaskLoop 防挂起保护（#242）的底线：心跳一旦变成定时无条件发，
    真卡死的 ffmpeg 就再也杀不掉了。
    """
    path = os.path.join(tmp, "static.log")
    with open(path, "w", encoding="utf-8") as f:
        f.write("out_time_us=1234567\nout_time=00:00:01.234567\nprogress=continue\n")
    hb = slice_mod._ProgressFileHeartbeat(path, "静态源编码中")
    with capture_stdout() as buf:
        hb.start()
        time.sleep(9.0)   # 轮询 2s 一次，跑 4 轮以上
        hb.stop()
    beats = _stages_of(buf.getvalue())
    check("D1 out_time 不前进就不发心跳（≤1 条首次观测）", len(beats) <= 1,
          f"{len(beats)} 条：{beats[:3]}")


def test_progress_file_streaming(tmp):
    """进度文件持续增长 → 周期性发心跳且时间点严格递增；中途停更 → 立即闭嘴。

    用可控的合成进度文件代替「等一台慢机器跑完长编码」，判定与机器速度无关。
    """
    path = os.path.join(tmp, "stream.log")
    open(path, "w", encoding="utf-8").close()
    orig = slice_mod.HB_MIN_INTERVAL_S
    slice_mod.HB_MIN_INTERVAL_S = 1.0
    hb = slice_mod._ProgressFileHeartbeat(path, "整片重编码")
    try:
        with capture_stdout() as buf:
            hb.start()
            for i in range(1, 8):
                with open(path, "a", encoding="utf-8") as f:
                    f.write(f"frame={i * 25}\nout_time_us={i * 1000000}\n"
                            f"out_time=00:00:{i:02d}.000000\nprogress=continue\n")
                time.sleep(1.0)
            advancing = _stages_of(buf.getvalue())
            # 同一个 out_time 反复刷新（ffmpeg 挂住时的典型形态），心跳必须闭嘴
            for _ in range(6):
                with open(path, "a", encoding="utf-8") as f:
                    f.write("frame=175\nout_time_us=7000000\nout_time=00:00:07.000000\n"
                            "progress=continue\n")
                time.sleep(1.0)
            total = _stages_of(buf.getvalue())
            hb.stop()
        beats = advancing
        pts = _out_points(beats)
        check("E1 进度前进时周期性发心跳", len(beats) >= 2, f"{len(beats)} 条：{pts}")
        check("E2 心跳时间点严格递增", pts == sorted(set(pts)) and len(set(pts)) == len(pts),
              str(pts))
        stalled = len(total) - len(advancing)
        check("E3 进度停更后立刻闭嘴", stalled <= 1,
              f"前进段 {len(advancing)} 条，停更 6 秒内又发 {stalled} 条")
    finally:
        slice_mod.HB_MIN_INTERVAL_S = orig


def test_no_silent_long_phases_left():
    """静态防回归：整片级长阶段必须仍然挂着心跳发报点。

    这几处没有便宜的确定性单测（要么真跑几十分钟、要么依赖 cv2），
    用源码结构断言把「谁都能顺手改回静默 subprocess.run」这条路堵掉。
    """
    import inspect
    targets = ("detect_subtitle_temporal_windows",
               "detect_subtitle_dynamic_regions",
               "detect_speech_windows")
    for fn in targets:
        try:
            src = inspect.getsource(getattr(slice_mod, fn))
        except (OSError, TypeError) as e:  # pragma: no cover
            skip(f"F1 {fn} 结构断言", f"取不到源码：{e}")
            continue
        ok = "hb.beat(" in src or "_run_ffmpeg_with_heartbeat(" in src
        check(f"F1 {fn} 仍挂心跳发报点", ok)
    rf = inspect.getsource(slice_mod.run_ffmpeg)
    check("F2 run_ffmpeg 不得退回裸 subprocess.run", "subprocess.run(" not in rf)
    check("F3 _run_ffmpeg_with_heartbeat 仍注入进度文件",
          "_with_progress_file(" in inspect.getsource(slice_mod._run_ffmpeg_with_heartbeat))
    # 竖转横侧的两个整片级阶段同理（回归到 vert2horiz 那份用例，这里只兜入口）
    v2h = os.path.join(_ENGINES_DIR, "vert2horiz_crop.py")
    with open(v2h, encoding="utf-8") as f:
        v2h_src = f.read()
    check("F4 竖转横整片重编码仍走带心跳的 runner",
          "run_ffmpeg_with_heartbeat(cmd" in v2h_src)
    check("F5 竖转横抽样解码循环仍发心跳",
          "hb.beat(min(HB_MAX_RATIO, idx / total))" in v2h_src)


def main():
    print("run_ffmpeg 心跳回归（F171 同类隐患）")
    if not _have("ffmpeg") or not _have("ffprobe"):
        skip("B/C 真编录用例", "缺 ffmpeg/ffprobe——本机没跑起来，不等于通过")
    test_injection_rules()
    test_hms()
    test_no_silent_long_phases_left()
    with tempfile.TemporaryDirectory(prefix="clip-hb-test-") as tmp:
        test_no_beat_without_progress(tmp)
        test_progress_file_streaming(tmp)
        if _have("ffmpeg") and _have("ffprobe"):
            test_real_encode(tmp)
    print(f"\n结果：{0 if not _failures else len(_failures)} 条失败，{len(_skipped)} 条跳过")
    if _skipped:
        return 3
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
