"""给 doctor.py 造假故障，逐条验证规则真的能抓到。

为什么必须有这个：doctor.py 写完时只在一台机器上跑过，那台机器恰好只触发了
3 条规则。剩下的规则一次都没被执行过 —— 没被执行过的检查等于没写。
更糟的是诊断工具的误报成本极高，用户按假线索折腾一晚上就不会再信第二次，
所以每条规则既要验"该报时报得出"，也要验"不该报时不乱报"。

全部在临时目录里造，不碰真实环境。

    python test_doctor.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import doctor  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS, FAIL = [], []


def check(name: str, cond: bool, note: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else '!! '}{name}" + (f"  {note}" if note and not cond else ""))


def make_file(p: Path, size: int, zero_from: float | None = None) -> None:
    """造一个指定大小的文件。zero_from 给了就从那个比例开始全写 0，
    模拟跨盘搬运写坏的情况（大小对、内容是空的）。"""
    p.parent.mkdir(parents=True, exist_ok=True)
    chunk = 1 << 20
    cut = int(size * zero_from) if zero_from is not None else size
    with p.open("wb") as f:
        written = 0
        while written < size:
            n = min(chunk, size - written)
            f.write((b"\xa7\x3f\x91\x0c" * (n // 4 + 1))[:n] if written < cut
                    else b"\x00" * n)
            written += n


# ---------------------------------------------------------------- 各条规则

def test_corrupt(tmp: Path) -> None:
    print("\n[文件损坏检测]")
    good = tmp / "good.safetensors"
    bad = tmp / "bad.safetensors"
    make_file(good, 80 << 20)
    make_file(bad, 80 << 20, zero_from=0.1)   # 10% 之后全是 0

    f = doctor.check_corrupt([bad])
    check("能抓出全零文件", any(x.level == "严重" for x in f))
    check("报告里点名了坏文件", any("bad.safetensors" in x.detail for x in f))

    f = doctor.check_corrupt([good])
    check("正常文件不误报", all(x.level == "正常" for x in f))

    small = tmp / "small.safetensors"
    make_file(small, 5 << 20, zero_from=0.1)
    f = doctor.check_corrupt([small])
    check("小文件跳过不误报（阈值 50MB）", all(x.level == "正常" for x in f))


def test_part_files(tmp: Path) -> None:
    print("\n[分块未合并检测]")
    d = tmp / "models" / "diffusion_models"
    d.mkdir(parents=True, exist_ok=True)
    for i in range(3):
        (d / f"big-model.gguf.part{i}").write_bytes(b"x" * 4096)

    f = doctor.check_part_files([tmp / "models"])
    check("能抓出 .part 残留", any(x.level == "严重" for x in f))
    check("按基名分组统计", any("big-model.gguf" in x.detail for x in f))

    clean = tmp / "clean"
    (clean / "models").mkdir(parents=True, exist_ok=True)
    check("干净目录不误报", doctor.check_part_files([clean / "models"]) == [])


def test_broken_dirs(tmp: Path) -> None:
    print("\n[目录断链检测]")
    link = tmp / "models_link"
    target = tmp / "nowhere" / "models"          # 故意不创建
    made = False
    try:
        os.symlink(target, link, target_is_directory=True)
        made = True
    except (OSError, NotImplementedError):
        pass                                     # 没权限建符号链接就跳过

    if made:
        broken = []
        real = os.path.realpath(link)
        if not link.exists() and Path(real) != link:
            broken.append((link, real))
        f = doctor.check_broken_dirs(broken)
        check("能抓出指向不存在目标的链接", any(x.level == "严重" for x in f))
        check("报告里给出真实指向", any(str(target) in x.detail for x in f))
    else:
        print("  -- 跳过：当前账户无权创建符号链接（需开发者模式或管理员）")

    check("没有断链时不报", doctor.check_broken_dirs([]) == [])


def test_vram_fit(tmp: Path) -> None:
    print("\n[显存匹配检测]")
    big = tmp / "huge.safetensors"
    make_file(big, 12 << 20)
    # 直接构造 stat 依赖太麻烦，改用真实小文件配合极小的假显存值
    f = doctor.check_vram_fit([big], vram_gb=0.001, ram_gb=32)
    check("模型远超显存时报严重", any(x.level == "严重" for x in f))

    f = doctor.check_vram_fit([big], vram_gb=64, ram_gb=128)
    check("显存充裕时不报", f == [])

    f = doctor.check_vram_fit([], vram_gb=8, ram_gb=32)
    check("没有模型文件时不报", f == [])


def test_hf_mirror() -> None:
    print("\n[镜像与代理冲突检测]")
    saved = {k: os.environ.get(k) for k in
             ("HF_ENDPOINT", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")}
    try:
        for k in saved:
            os.environ.pop(k, None)

        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:7890"
        f = doctor.check_hf_mirror()
        check("镜像+代理且未加白名单 → 报警告", any(x.level == "警告" for x in f))

        os.environ["NO_PROXY"] = "localhost,hf-mirror.com"
        f = doctor.check_hf_mirror()
        check("加了 NO_PROXY 白名单 → 不报", all(x.level == "正常" for x in f))

        os.environ.pop("HF_ENDPOINT")
        check("没配镜像时不报", doctor.check_hf_mirror() == [])
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


def test_logs(tmp: Path) -> None:
    print("\n[日志规则]")
    root = tmp / "cui"
    root.mkdir(parents=True, exist_ok=True)
    log = root / "comfyui.log"

    log.write_text(
        "[INFO] starting\n"
        "No OpenGL_accelerate module loaded: No module named 'OpenGL_accelerate'\n"
        "[INFO] xformers not installed, skipping\n"
        "[INFO] done\n", encoding="utf-8")
    f = doctor.check_logs(root)
    check("无害提示不误报（OpenGL/xformers）", f == [],
          note=f"却报出了 {[x.title for x in f]}")

    log.write_text(
        "[INFO] boot\n"
        "Error loading module Foo: No module named 'llama_cpp'\n", encoding="utf-8")
    f = doctor.check_logs(root)
    check("真的缺依赖能报出", any("缺 Python 依赖" in x.title for x in f))

    log.write_text("UnicodeEncodeError: 'gbk' codec can't encode character "
                   "'\\U0001f389' in position 181\n", encoding="utf-8")
    f = doctor.check_logs(root)
    check("GBK 编码崩溃能报出", any("控制台编码崩溃" in x.title for x in f))

    log.write_text("torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to "
                   "allocate 2.00 GiB\n", encoding="utf-8")
    f = doctor.check_logs(root)
    check("显存溢出能报出", any("显存溢出" in x.title for x in f))

    check("没有日志文件时不报", doctor.check_logs(tmp / "empty") == [])


def test_measure_read(tmp: Path) -> None:
    print("\n[磁盘测速]")
    p = tmp / "speed.bin"
    make_file(p, 40 << 20)
    v = doctor.measure_read(p, mb=16)
    check("能测出速度且为正数", v is not None and v > 0, note=f"得到 {v}")


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="doctor_test_"))
    print(f"测试目录：{tmp}")
    try:
        test_corrupt(tmp)
        test_part_files(tmp)
        test_broken_dirs(tmp)
        test_vram_fit(tmp)
        test_hf_mirror()
        test_logs(tmp)
        test_measure_read(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 56)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        for n in FAIL:
            print("  失败：" + n)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
