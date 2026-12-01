"""合并上传的拼接改成「委托切片引擎」之后的守卫（1201 混规格方案 §3.3）。

背景：`api/upload.py::_ffmpeg_concat` 原来自己写了第 2、3 步——先 `-f concat -c copy`，
失败再 `-vf scale=1920:1080 … -r 25` 重编码兜底。1201 那两条「播到 8 分钟就不动」的
剧集就是这条链路的产物：混规格时第一步静默照抄段内坏时间戳，第二步把竖屏压进横框。
方案选定的是**把配方请出业务代码**：`_ffmpeg_concat` 只留「逐段体检 + 归一化」，
拼接那一下交给 `asset_compose_service.merge_concat_for_upload` →
`engines/slice.py::concat_segments`（全仓一份配方，守卫：`test_asset_concat_single_impl.py`）。

十条判据：配方去向、循环上界、拦截位置、内存口径靠**读源码**守（静态），分组与分批的实际
调用序列靠**假引擎**跑真逻辑守（不碰 ffmpeg、不连库、不打网络）。
1. upload.py 里不再出现 `-f concat` / `list.txt` / 硬编码横屏 scale，且调用引擎出口一次；
2. 适配层代码里不许出现任何 ffmpeg 配方串（与 test_asset_concat_single_impl 同一口径）；
3. 连续同签名的段**先无损预拼**，减少末轮输入数（1201 实测 20 路输入 2 GiB 下 OOM）；
4. 单段组绝不喂引擎——引擎对一个输入是 `shutil.move`，会把刚做好的归一化件搬走；
5. 组数超上限时分批收拢，且**任何一次调用同时打开的输入数 ≤ 上限**；
6. 探不到 AV 签名时不分组也不炸（引擎版本漂移时合并还得能跑）；
7. 引擎抛异常 → 把 stderr 尾部原话带回去，别让调用方只看到「合并失败」；
8. 引擎"报成功但没产物"必须判失败（历史上静默空文件最难查）；
9. 上限这个数钉在 6，依据是同机实测内存（重编码档 ≈230 MB/路，9 路贴着 2 GiB 闸门，
   20 路秒死，6 路是唯一有「跑完」证据的那档）；
10. 「真缺画面」那道拦截必须排在**拼接成败判定之前**——挪进 `if merged:` 里，
    拼接一失败就退化逐集上传，坏素材照样入库（1201 复盘点名的口径）。
"""

import ast
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:////tmp/_unit_merge_concat.db")
os.environ.setdefault("JWT_SECRET", "u" * 64)
os.environ.setdefault("MINIO_ACCESS_KEY", "test")
os.environ.setdefault("MINIO_SECRET_KEY", "testtest")

from app.api import upload as up                      # noqa: E402
from app.services import asset_compose_service as compose  # noqa: E402

BACKEND_APP = Path(up.__file__).resolve().parents[1]          # backend/app
UPLOAD_SRC = (BACKEND_APP / "api" / "upload.py").read_text(encoding="utf-8")
COMPOSE_SRC = (BACKEND_APP / "services" / "asset_compose_service.py").read_text(encoding="utf-8")


# ── 1) 旧配方必须真的从上传线消失 ──────────────────────────────────────────
def test_upload_concat_no_longer_holds_a_second_recipe():
    """函数**代码**里不许再有第二种 concat 写法（docstring 里叙述事故经过是允许的）。"""
    body = _func_code(UPLOAD_SRC, "_ffmpeg_concat")
    for banned in ('"concat"', "list.txt", "1920:1080", "-safe"):
        assert banned not in body, (
            f"_ffmpeg_concat 里又出现了 {banned!r}——全仓 concat 配方只准在 "
            "engines/slice.py 一份（1123 §9.3 + 1201 复盘），写回这里等于把混规格事故请回来"
        )
    assert "compose.merge_concat_for_upload(" in body, (
        "_ffmpeg_concat 没走合并出口了？它自己不该再有第二套拼接写法"
    )
    assert body.count("norm_paths.append") == 1, (
        "逐段归一化那一步被挪进合并出口了——段级时间戳体检（1201 修复）会一起丢掉"
    )


def test_merge_concat_entry_is_the_only_new_caller_of_the_engine_from_upload():
    """上传线只准有一处调合并出口；多了说明有人在新接口里自己拼整集。"""
    sites = [
        line.strip()[:80]
        for line in UPLOAD_SRC.splitlines()
        if "merge_concat_for_upload(" in line and not line.strip().startswith("async def")
    ]
    assert len(sites) == 1, f"upload.py 里调用合并出口 {len(sites)} 处：{sites}"


# ── 2) 适配层仍然只是适配层 ────────────────────────────────────────────────
def test_merge_concat_service_holds_no_recipe_either():
    """新增的合并出口和 concat_segments 一样：只准有闸门/线程池/话术，不许有配方串。"""
    offenders = [
        marker for marker in ("filter_complex", "concat=n=", "-movflags", '"-f", "concat"')
        if any(marker in lit for lit in _code_strings(COMPOSE_SRC))
    ]
    assert offenders == [], f"asset_compose_service 的代码里出现配方串 {offenders}"


# ── 假引擎：把 engines/slice.py 的 concat_segments 行为契约搬进内存 ─────────
class FakeEngine:
    """`concat_segments(parts, out, **kw)` 的最小可信替身。

    只忠实实现两条真实引擎行为，因为这两条就是本方案的风险点：
    - 对一个输入时 `shutil.move`（搬走而非复制）→ 单段喂引擎会吃掉上一轮的产物；
    - 其余情况写出产物；`fail_on` 里的路径模拟 ffmpeg 失败（抛异常，尾部带 stderr）。
    """

    def __init__(self, sigs=None, fail_on=(), write_output=True):
        self.sigs = sigs or {}
        self.fail_on = set(fail_on)
        self.write_output = write_output
        self.calls: list[tuple[tuple[str, ...], str]] = []

    def _av_signature(self, path):
        sig = self.sigs.get(path)
        if sig == "RAISE":
            raise RuntimeError("ffprobe 挂了")
        return sig

    def concat_segments(self, parts, out, **kw):
        self.calls.append((tuple(parts), out))
        if any(p in self.fail_on for p in parts):
            raise RuntimeError("ffmpeg exit -9\nOOM killed")
        if len(parts) == 1:                      # 引擎真实行为：move，不是 copy
            if os.path.isfile(out):
                os.remove(out)
            os.replace(parts[0], out)
            return
        if self.write_output:
            Path(out).write_bytes(b"ftypfake")
        else:
            Path(out).unlink(missing_ok=True)


@pytest.fixture
def engine_run(monkeypatch):
    """把 compose 的合并出口接到假引擎上，返回造引擎的工厂。"""
    def make(**kw):
        eng = FakeEngine(**kw)
        monkeypatch.setattr(compose, "_load_engine", lambda: (eng, None))
        monkeypatch.setattr(compose.shutil, "which", lambda _x: "/usr/bin/ffmpeg")
        return eng

    return make


def _paths(tmp_path, n, tag="p"):
    out = []
    for i in range(n):
        f = tmp_path / f"{tag}_{i}.mp4"
        f.write_bytes(b"x" * 64)
        out.append(str(f))
    return out


# ── 3) 分组：连续同签名预拼 ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_contiguous_same_signature_parts_are_precopied(tmp_path, engine_run):
    """1–12 同一规格、13–20 同一规格 → 两组各预拼一次，末轮只有 2 路输入。"""
    paths = _paths(tmp_path, 20)
    sigs = {p: ("h264", 1080, 1920, "yuv420p", 1.0, 30, ("aac", 44100, 2)) for p in paths[:12]}
    sigs.update({p: ("h264", 1080, 1918, "yuv420p", 1.0, 24, ("aac", 44100, 2)) for p in paths[12:]})
    eng = engine_run(sigs=sigs)
    out = str(tmp_path / "merged.mp4")

    assert await compose.merge_concat_for_upload(paths, out) is None
    assert len(eng.calls) == 3, f"预拼次数不对：{eng.calls}"
    assert [len(c[0]) for c in eng.calls] == [12, 8, 2], (
        "分组口径变了：应先是两个连续同签名组，末轮 2 路输入"
    )


@pytest.mark.asyncio
async def test_single_part_runs_are_never_fed_to_the_engine(tmp_path, engine_run):
    """规格全不同时，段必须**原样**进末轮，不能一段一次喂引擎（那是 shutil.move）。"""
    paths = _paths(tmp_path, 5)
    sigs = {p: ("h264", 1080, 1920 + i, "yuv420p", 1.0, 30, ("aac", 44100, 2))
            for i, p in enumerate(paths)}
    eng = engine_run(sigs=sigs)
    out = str(tmp_path / "merged.mp4")

    assert await compose.merge_concat_for_upload(paths, out) is None
    assert len(eng.calls) == 1, f"单段被单独喂给引擎了：{eng.calls}"
    assert eng.calls[0][0] == tuple(paths), (
        "末轮输入不是原始段——引擎对单输入是 move，归一化件会被搬走/改名"
    )
    for p in paths:                              # move 语义的副作用必须没发生
        assert Path(p).is_file(), f"{p} 被搬走了（源文件必须原样留下）"


@pytest.mark.asyncio
async def test_unprobeable_parts_do_not_group_or_blow_up(tmp_path, engine_run):
    """探测返回 None 或抛异常 → 该段自成一组，但整次合并照常成功（分组是优化不是前提）。"""
    paths = _paths(tmp_path, 4)
    sigs = {p: None for p in paths[:2]}
    sigs.update({p: "RAISE" for p in paths[2:]})
    eng = engine_run(sigs=sigs)

    assert await compose.merge_concat_for_upload(paths, str(tmp_path / "m.mp4")) is None
    assert len(eng.calls) == 1 and eng.calls[0][0] == tuple(paths)


# ── 5) 分批收拢 ────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_more_inputs_than_the_cap_are_batched(tmp_path, engine_run):
    """40 段全异规格 → 一次开不了 40 路：先按上限分批，末轮吃得下才拼。"""
    paths = _paths(tmp_path, 40)
    sigs = {p: ("h264", 1080, 1920 + i, "yuv420p", 1.0, 30, ("aac", 44100, 2))
            for i, p in enumerate(paths)}
    eng = engine_run(sigs=sigs)
    notes: list[str] = []
    out = str(tmp_path / "merged.mp4")

    assert await compose.merge_concat_for_upload(paths, out, notes=notes) is None
    cap = compose.MERGE_CONCAT_MAX_INPUTS
    assert all(len(c[0]) <= cap for c in eng.calls), (
        f"有次调用同时开了 {[len(c[0]) for c in eng.calls]} 路输入，超过上限 {cap}"
        "（1201 实测 20 路在 2 GiB 闸门下 3 秒被 OOM 打死）"
    )
    assert len(eng.calls[-1][0]) <= cap
    assert any("轮" in n for n in notes), f"分批了却没告诉用户：{notes}"
    assert "无法自动修复" not in " ".join(notes), "分批属正常路径，不该带上拦截关键字"
    assert Path(out).is_file()


def test_batching_is_not_an_infinite_loop():
    """收敛上界写死在代码里（轮数超限就老实放弃），别让畸形素材把请求挂死。"""
    src = _func_src(COMPOSE_SRC, "merge_concat_for_upload")
    assert "while len(inputs) > MERGE_CONCAT_MAX_INPUTS" in src
    assert "if rounds >" in src, "分批循环没有收敛上界"


# ── 6) 「真缺画面」的拦截位置 ──────────────────────────────────────────────
def test_defect_block_is_outside_the_concat_success_branch():
    """「真缺画面」必须**先于**拼接成败判定：拼接一失败就退化逐集上传的话，
    坏素材只是换了个包装入库，1201 那条事故照样复现（守卫也拦不住，因为
    `defects` 那道闸根本没被执行到）。"""
    tree = ast.parse(UPLOAD_SRC)
    parents: dict = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "upload_multi"
    )
    assign = next(
        (
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and any(getattr(t, "id", "") == "defects" for t in n.targets)
        ),
        None,
    )
    assert assign is not None, "upload_multi 里没有 defects 这道闸了"
    anc, wrapped_in_merged = assign, False
    while anc in parents:
        anc = parents[anc]
        if isinstance(anc, ast.If) and re.search(r"\bmerged\b", ast.unparse(anc.test)):
            wrapped_in_merged = True
    assert not wrapped_in_merged, (
        "defects 拦截被挪回 `if merged:` 里面了——拼接失败退化成逐集上传时，"
        "坏画面素材就绕过拦截入库（1201 复盘那条硬口径）"
    )


def test_merge_concat_input_cap_matches_measured_memory():
    """6 是量出来的唯一「跑完」档（1201 现网镜像实测，见常量上的注释）：
    重编码拼接 ≈230 MB/路，clip-backend 闸门 2 GiB ⇒ 6 路 ≈1.37 GB（68%）有余量；
    9 路实测 anon 30 秒就顶到 2050 MB、贴着上限跑 40 分钟（同容器还开着 API，不能赌）；
    20 路 3 秒被 OOM 打死。谁要放大这个数，先在同一台机器上拿到新的 anon-rss 证据。"""
    assert compose.MERGE_CONCAT_MAX_INPUTS == 6, compose.MERGE_CONCAT_MAX_INPUTS
    assert compose.MERGE_CONCAT_MAX_INPUTS * 230 < 2048, "末轮输入数已顶到 2 GiB 闸门"


# ── 7/8) 失败话术 ──────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_engine_exception_text_is_returned_verbatim(tmp_path, engine_run):
    paths = _paths(tmp_path, 2)
    sigs = {p: ("h264", 1080, 1920, "yuv420p", 1.0, 30, ("aac", 44100, 2)) for p in paths}
    eng = engine_run(sigs=sigs, fail_on={paths[1]})
    notes: list[str] = []

    err = await compose.merge_concat_for_upload(paths, str(tmp_path / "m.mp4"), notes=notes)
    assert err and "ffmpeg 拼接失败" in err, err
    assert "OOM killed" in err, (
        f"引擎原话没带出来（只剩「合并失败」等于没诊断）：{err}"
    )


@pytest.mark.asyncio
async def test_silent_empty_output_is_not_success(tmp_path, engine_run):
    """引擎不抛异常也没写文件——历史最难查的一类，必须判失败而不是交付一个空壳。"""
    paths = _paths(tmp_path, 2)
    sigs = {p: ("h264", 1080, 1920, "yuv420p", 1.0, 30, ("aac", 44100, 2)) for p in paths}
    engine_run(sigs=sigs, write_output=False)

    err = await compose.merge_concat_for_upload(paths, str(tmp_path / "m.mp4"))
    assert err and "不存在" in err, err


# ── helpers ────────────────────────────────────────────────────────────────
def _func_src(src: str, name: str) -> str:
    tree = ast.parse(src)
    lines = src.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return "\n".join(lines[node.lineno - 1:node.end_lineno])
    raise AssertionError(f"找不到 {name}")


def _func_code(src: str, name: str) -> str:
    """函数源码去掉 docstring：守卫判的是「代码里还有没有配方」，叙述不算复写。"""
    tree = ast.parse(src)
    lines = src.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            first = node.body[0]
            start = (first.end_lineno + 1) if (
                isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)) else node.lineno
            return "\n".join(lines[start - 1:node.end_lineno])
    raise AssertionError(f"找不到 {name}")


def _code_strings(src: str) -> list[str]:
    """非 docstring 的字符串字面量（配方只可能出现在代码里，叙述里提一句不算）。"""
    tree = ast.parse(src)
    docs = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            docs.add(id(body[0].value))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]
