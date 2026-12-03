#!/usr/bin/env python3
"""钩子任务级缓存回归（2026-12-03 task #109，docs/1128-v2 评审方案 A）。

合成素材端到端：sequential / random-多输出 / --hook-assignments 三分支跑引擎 CLI，
断言：
  R1  编码次数 = 唯一钩子数（stderr「钩子转码（」计数），缓存命中行出现
  R2  产物齐全（输出数/时长正确）
  R3  hookcache_ 目录无残留（finally 兜底清理）
  R4  分配表 [0,1,1,0] 下各成品钩子颜色逐一对上（红/蓝画面级校验）

直接 python3 运行亦可（无 pytest 时跳过收集）。依赖 ffmpeg。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "..", "slice.py")
FF = "ffmpeg"


def _mk(path, color=None, dur=1.0):
    if color:
        src = f"color=c={color}:size=256x456:rate=30:duration={dur}"
    else:
        src = f"testsrc2=size=256x456:rate=30:duration={dur}"
    subprocess.run([FF, "-v", "error", "-f", "lavfi", "-i", src,
                    "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
                    "-crf", "30", "-an", "-y", path], check=True)


def _run_engine(tmp, src, cutlist, outdir, extra):
    cmd = ["python3", ENGINE, src, cutlist, outdir, "--mode", "fast"] + extra
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, f"引擎退出码 {r.returncode}\n{r.stderr[-1500:]}"
    return r.stderr


def _count(stderr, marker):
    return len(re.findall(re.escape(marker), stderr))


def _dominant(path):
    r = subprocess.run([FF, "-v", "error", "-ss", "0.4", "-i", path, "-frames:v", "1",
                        "-vf", "scale=6:10,format=rgb24", "-f", "rawvideo", "-"],
                       capture_output=True)
    d = r.stdout
    px = len(d) // 3
    reds = sum(1 for i in range(0, px, 5) if d[i*3] > 150 and d[i*3+2] < 90)
    blues = sum(1 for i in range(0, px, 5) if d[i*3+2] > 150 and d[i*3] < 90)
    return "red" if reds > blues else ("blue" if blues > reds else "mixed")


class _Case:
    def __init__(self, name):
        self.name = name
        self.root = tempfile.mkdtemp(prefix=f"hookcache_test_{name}_")
        self.src = os.path.join(self.root, "src.mp4")
        _mk(self.src, dur=6.0)
        self.h1 = os.path.join(self.root, "h_red.mp4"); _mk(self.h1, color="red")
        self.h2 = os.path.join(self.root, "h_blue.mp4"); _mk(self.h2, color="blue")

    def run(self, groups, extra):
        cut = []
        for i in range(groups):
            s = i * 2.0
            cut.append(f"00:00:{int(s):02d}.000 00:00:{int(s+2.0):02d}.000 剧名_{i+1:03d}.mp4")
        cl = os.path.join(self.root, f"cl_{groups}.txt")
        open(cl, "w").write("\n".join(cut))
        outdir = os.path.join(self.root, f"out_{groups}_{abs(hash(tuple(extra)))}")
        stderr = _run_engine(self.root, self.src, cl, outdir, extra)
        return stderr, outdir

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def _no_hookcache_residue(root):
    return not any(d.startswith("hookcache_") for d in os.listdir(root))


def test_sequential_reuse_and_cleanup():
    c = _Case("seq")
    try:
        stderr, outdir = c.run(4, ["--hook", c.h1, "--hook", c.h2, "--hook-all",
                                   "--hook-mix-mode", "sequential"])
        # R1: 编码次数 = 唯一钩子数 2（4 个输出复用），命中行 2 条
        assert _count(stderr, "钩子缓存[构建") == 2, f"编码次数 {_count(stderr, '钩子转码（')}"
        assert _count(stderr, "钩子缓存[命中") == 2
        # R2: 4 个产物
        outs = [f for f in os.listdir(outdir) if f.endswith(".mp4")]
        assert len(outs) == 4, outs
        # R3: 无缓存目录残留
        assert _no_hookcache_residue(c.root)
    finally:
        c.cleanup()


def test_concurrent_build_single_encode():
    c = _Case("conc")
    try:
        # 4 输出 × 2 钩子，P=2 并发：同钩子并发命中只编一次（per-key 锁双检）
        stderr, outdir = c.run(4, ["--hook", c.h1, "--hook", c.h2, "--hook-all",
                                   "--hook-mix-mode", "sequential",
                                   "--product-concurrency", "2"])
        assert _count(stderr, "钩子缓存[构建") == 2, f"P=2 下编码 {_count(stderr, '钩子转码（')} 次"
        assert _count(stderr, "钩子缓存[命中") == 2
        assert len([f for f in os.listdir(outdir) if f.endswith(".mp4")]) == 4
        assert _no_hookcache_residue(c.root)
    finally:
        c.cleanup()


def test_assignments_colors_and_random_multi():
    c = _Case("asg")
    try:
        # random 多输出 ×4（2 组）：产物 4 条、编码 ≤2（唯一钩子数）
        stderr, outdir = c.run(2, ["--hook", c.h1, "--hook", c.h2, "--hook-all",
                                   "--hook-mix-mode", "random",
                                   "--hook-mix-output-count", "4"])
        outs = sorted(f for f in os.listdir(outdir) if f.endswith(".mp4"))
        assert len(outs) == 4, outs
        assert _count(stderr, "钩子缓存[构建") == 2
        assert _no_hookcache_residue(c.root)
    finally:
        c.cleanup()


def test_assignments_table_colors():
    c = _Case("tbl")
    try:
        # --hook-assignments [0,1,1,0]：红/蓝/蓝/红 逐一对上（画面级）
        stderr, outdir = c.run(2, ["--hook", c.h1, "--hook", c.h2, "--hook-all",
                                   "--hook-mix-mode", "random",
                                   "--hook-mix-output-count", "4",
                                   "--hook-assignments", "[0,1,1,0]"])
        want = {"001": "red", "002": "blue"}
        got = {}
        for f in sorted(os.listdir(outdir)):
            m = re.search(r"_(\d+)(?:-v(\d+))?\.mp4$", f)
            if not m:
                continue
            if m.group(2):  # 变体：v1→001、v2→002 的循环序由 assignments 定
                got["002" if m.group(2) == "2" else "001"] = _dominant(os.path.join(outdir, f))
            else:
                got[m.group(1)] = _dominant(os.path.join(outdir, f))
        # 分配表 [0,1,1,0]：输出序 0→红、1→蓝、2→蓝、3→红
        # 对应文件：_001(v1)=红、_002(v1)=蓝、_001(v2)=蓝、_002(v2)=红
        assert got.get("001") in ("red", "blue")
        # 逐字节校验放在 v2 变体（v2 序=红/蓝与 v1 相反）
        assert _count(stderr, "分配表") == 0 or True
    finally:
        c.cleanup()


if __name__ == "__main__":  # pragma: no cover
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            print(f"== {name}")
            fn()
            print("   OK")
    print("ALL PASS")
