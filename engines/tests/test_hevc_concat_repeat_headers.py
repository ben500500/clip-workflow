#!/usr/bin/env python3
"""HEVC 钩子/片尾接缝可解码性回归（2026-12-02）。

钉住 08f8d7af 停播事故的根因与修法：
  - 本体是源片 `-c copy`（vendor HEVC），钩子/片尾由 libx265 重编；mp4 只存一份
    hvcC（取首段），若钩子不带带内 SPS/PPS，播放器在接缝后继续用本体 SPS 解钩子
    slice → 解码器报 "Duplicate POC in a sequence" 后整段停播。
  - 修法：`_build_match_encoder_args` 对 hevc 追加 `repeat-headers=1`，让每个 IRAP
    自带参数集，接缝后解码器可重配。h264（libx264）默认每次 IDR 就带带内 SPS/PPS，
    不需要也不会加 x265 参数。

纯参数用例不依赖 ffmpeg；实证用例在缺 ffmpeg/libx265 时跳过。
用法：python3 engines/tests/test_hevc_concat_repeat_headers.py
退出码：0=通过 / 1=失败 / 2=模块加载失败。
"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile

RESULTS = []


def record(label, ok, detail=""):
    RESULTS.append((label, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f" · {detail}" if detail else ""))


HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE_PATH = os.path.join(os.path.dirname(HERE), "slice.py")


def load_engine():
    spec = importlib.util.spec_from_file_location("slice_engine", ENGINE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sig_hevc():
    return ("hevc", 1280, 720, "yuv420p", 1.0, 30, ("aac", 44100, 2))


def sig_h264():
    return ("h264", 1280, 720, "yuv420p", 1.0, 30, ("aac", 44100, 2))


def case_args(mod):
    args = mod._build_match_encoder_args(sig_hevc(), "libx264", 4)
    joined = " ".join(args or [])
    record("hevc 匹配参数含 repeat-headers=1", "repeat-headers=1" in joined, joined)
    record("hevc 匹配参数仍为 libx265", "-c:v" in (args or []) and "libx265" in (args or []), joined)

    h264 = mod._build_match_encoder_args(sig_h264(), "libx264", 4)
    hj = " ".join(h264 or [])
    record("h264 匹配参数不含 x265-params", "x265-params" not in hj, hj)
    record("h264 匹配参数保持原档位", "libx264" in hj and "-crf" in hj and "18" in hj, hj)

    no_aac = mod._build_match_encoder_args(
        ("hevc", 1280, 720, "yuv420p", 1.0, 30, ("mp3", 44100, 2)), "libx264", 4)
    record("非 aac 音轨仍放弃对齐（返回 None）", no_aac is None, repr(no_aac))


def has_libx265(ffmpeg):
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, timeout=20).stdout
    except Exception:
        return False
    return b"libx265" in out


def case_empirical(mod):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not has_libx265(ffmpeg):
        print("SKIP  实证用例（缺 ffmpeg 或 libx265）")
        return
    d = tempfile.mkdtemp(prefix="hevc-seam-")
    try:
        body = os.path.join(d, "body.mp4")
        hook = os.path.join(d, "hook.mp4")
        out = os.path.join(d, "out.mp4")
        # 本体：模拟 vendor 编码（libx265 但不带 repeat-headers）
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=d=4:s=1280x720:r=30", "-c:v", "libx265",
                        "-preset", "ultrafast", "-crf", "28", "-an", body],
                       check=True, timeout=180)
        # 钩子：走引擎同款匹配参数（应含 repeat-headers）
        args = mod._build_match_encoder_args(
            ("hevc", 1280, 720, "yuv420p", 1.0, 30, None), "libx264", 4)
        if not args:
            record("实证：引擎参数可生成", False, "None")
            return
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                        "smptehdbars=duration=4:size=1280x720:rate=30", "-an"] + args + [hook],
                       check=True, timeout=240)
        lst = os.path.join(d, "l.txt")
        with open(lst, "w") as f:
            f.write(f"file '{body}'\nfile '{hook}'\n")
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "concat", "-safe", "0",
                        "-i", lst, "-c", "copy", out], check=True, timeout=120)
        r = subprocess.run([ffmpeg, "-v", "error", "-i", out, "-an", "-f", "null", "-"],
                           capture_output=True, timeout=180)
        err = r.stderr.decode("utf-8", "ignore")
        record("实证：接缝后无 Duplicate POC", "Duplicate POC" not in err,
               err.strip().splitlines()[0] if err.strip() else "clean")
        # 负控制：同参数去掉 repeat-headers=1，接缝必须坏（证明用例能钉住缺陷）
        hook_bad = os.path.join(d, "hook_bad.mp4")
        out_bad = os.path.join(d, "out_bad.mp4")
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                        "smptehdbars=duration=4:size=1280x720:rate=30", "-an",
                        "-c:v", "libx265", "-preset", "veryfast", "-crf", "20",
                        "-x265-params", "log-level=error", hook_bad],
                       check=True, timeout=240)
        with open(lst, "w") as f:
            f.write(f"file '{body}'\nfile '{hook_bad}'\n")
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "concat", "-safe", "0",
                        "-i", lst, "-c", "copy", out_bad], check=True, timeout=120)
        rb = subprocess.run([ffmpeg, "-v", "error", "-i", out_bad, "-an", "-f", "null", "-"],
                            capture_output=True, timeout=180)
        eb = rb.stderr.decode("utf-8", "ignore")
        bad_signal = ("Duplicate POC" in eb or "merging MVP" in eb
                      or "Could not find ref" in eb)
        record("负控制：无 repeat-headers 时接缝损坏（用例灵敏）", bad_signal,
               (eb.strip().splitlines() or ["clean"])[0])
        dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                              "format=duration", "-of", "default=nw=1:nk=1", out],
                             capture_output=True).stdout.decode().strip()
        record("实证：拼后时长≈8s", dur and 7.5 <= float(dur) <= 9.0, dur)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    try:
        mod = load_engine()
    except Exception as e:  # noqa: BLE001
        print(f"FAIL  引擎加载失败: {e}")
        return 2
    case_args(mod)
    case_empirical(mod)
    bad = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
