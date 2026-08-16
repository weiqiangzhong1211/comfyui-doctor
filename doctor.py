"""ComfyUI 体检：自己跑一次，告诉你为什么装不上 / 跑不动 / 出图慢。

不联网、不上传任何东西，只读你本机的文件和日志。

设计原则：**只报能拿出证据的结论。**
通用建议（"显存不够试试降分辨率"）到处都有，没价值。这个工具只检查那些
真实踩过、且用眼睛看不出来的坑 —— 每条结论都附实测数字或文件路径。

用法：
    python doctor.py                        # 自动找 ComfyUI
    python doctor.py --root D:\\ComfyUI      # 指定安装目录
    python doctor.py --quick                # 跳过磁盘测速（省 30 秒）
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

MODEL_EXT = (".safetensors", ".ckpt", ".gguf", ".pt", ".pth", ".bin")
CANDIDATE_PORTS = (8188, 8000, 8199)


@dataclass
class Finding:
    level: str          # 严重 / 警告 / 提示 / 正常
    title: str
    detail: str
    fix: str = ""

    RANK = {"严重": 0, "警告": 1, "提示": 2, "正常": 3}


@dataclass
class Env:
    root: Path | None = None
    model_dirs: list[Path] = field(default_factory=list)
    vram_gb: float = 0.0
    gpu: str = ""
    ram_gb: float = 0.0
    server: str | None = None


# ---------------------------------------------------------------- 采集

def run(cmd: list[str], timeout: int = 20) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, errors="replace").stdout
    except Exception:
        return ""


def detect_gpu(env: Env) -> None:
    out = run(["nvidia-smi", "--query-gpu=name,memory.total",
               "--format=csv,noheader,nounits"])
    if out.strip():
        first = out.strip().splitlines()[0]
        parts = [p.strip() for p in first.split(",")]
        env.gpu = parts[0]
        try:
            env.vram_gb = float(parts[1]) / 1024
        except Exception:
            pass


def detect_ram(env: Env) -> None:
    # wmic 在新版 Windows 上已被移除，不能依赖它。GlobalMemoryStatusEx 一直可用。
    if platform.system() == "Windows":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                env.ram_gb = st.ullTotalPhys / 1024 ** 3
        except Exception:
            pass
    else:
        try:
            import os as _os
            env.ram_gb = _os.sysconf("SC_PAGE_SIZE") * _os.sysconf("SC_PHYS_PAGES") / 1024 ** 3
        except Exception:
            pass


def find_server(env: Env) -> None:
    for p in CANDIDATE_PORTS:
        url = f"http://127.0.0.1:{p}"
        try:
            with urllib.request.urlopen(url + "/system_stats", timeout=3):
                env.server = url
                return
        except Exception:
            continue


def find_root(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    seeds = [Path.cwd(), Path.cwd().parent, Path.home()]
    if platform.system() == "Windows":
        seeds += [Path(f"{d}:/") for d in "CDEFGH" if Path(f"{d}:/").exists()]
    # 桌面版会装到 ComfyUI-Installs\<名字>\ComfyUI，实测要翻到第 4 层才命中；
    # 早先只翻 3 层，装在默认位置的用户会直接被判成"没装"。
    pats = ("ComfyUI/main.py", "*/ComfyUI/main.py", "*/*/ComfyUI/main.py",
            "*/*/*/ComfyUI/main.py", "*/*/*/*/ComfyUI/main.py")
    for s in seeds:
        for pat in pats:
            try:
                hit = next(s.glob(pat), None)
            except (OSError, PermissionError, ValueError):
                continue
            if hit:
                return hit.parent
    return None


def check_broken_dirs(broken: list[tuple[Path, str]]) -> list[Finding]:
    if not broken:
        return []
    drives = sorted({os.path.splitdrive(real)[0] for _, real in broken if os.path.splitdrive(real)[0]})
    lines = "\n".join(f"    {p}\n      → 实际指向 {real}（打不开）" for p, real in broken[:6])
    return [Finding(
        "严重", f"{len(broken)} 个模型目录指向了当前不可用的位置",
        "这些目录是链接（junction/符号链接），目标盘现在挂不上。\n"
        "    配置文件里一切正常，资源管理器里文件夹也还在，但 ComfyUI 只会报\n"
        "    「找不到模型」，很难自己查出来。\n" + lines,
        (f"确认盘符 {'、'.join(drives)} 是否已连接。" if drives else "确认链接目标是否可访问。")
        + "\n    如果是移动硬盘，插上并确认分配到的还是原来那个盘符 —— 盘符变了链接一样会断。")]


def discover_model_dirs(root: Path | None) -> tuple[list[Path], list[tuple[Path, str]]]:
    """模型很少只待在 ComfyUI/models 里。

    实测一台机器上同时存在三处：安装目录自带的 models、`extra_model_paths.yaml`
    指出去的 SSD 分流目录、以及 Desktop 版自己生成的 shared_model_paths.yaml。
    只看第一处会严重低估（实测只找到 2 个文件，真实有几十个），而慢盘问题恰恰
    就发生在被指出去的那些目录里 —— 漏掉它们等于漏掉最该查的东西。
    """
    dirs: list[Path] = []
    broken: list[tuple[Path, str]] = []

    def add(p: Path) -> None:
        try:
            if p.exists() and p.is_dir():
                if p not in dirs:
                    dirs.append(p)
                return
            # 路径不存在，但能解析出一个不同的真实目标 —— 典型是 junction/符号链接
            # 指向一块当前没挂上的盘（移动硬盘被拔了、网络盘断了）。
            # 这种情况下配置文件看起来完全正常，文件夹在资源管理器里也还画得出来，
            # ComfyUI 却只会说"找不到模型"，几乎没人能自己查出来。
            real = os.path.realpath(p)
            if real and Path(real) != p:
                broken.append((p, real))
        except OSError:
            pass

    if root:
        add(root / "models")

    cfgs: list[Path] = []
    if root:
        cfgs.append(root / "extra_model_paths.yaml")
    appdata = os.environ.get("APPDATA")
    if appdata:
        cfgs += [Path(appdata) / "Comfy Desktop" / "shared_model_paths.yaml",
                 Path(appdata) / "ComfyUI" / "extra_models_config.yaml"]

    for cfg in cfgs:
        if not cfg.exists():
            continue
        try:
            text = cfg.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # 只认 base_path。逐行抓路径会把 'checkpoints/' 这类相对项也抓进来。
        # 引号必须剥掉 —— 早先没剥，Path("D:\\X'") 判定不存在，配置等于白读。
        for m in re.finditer(r"^\s*base_path\s*:\s*(.+?)\s*$", text, re.M):
            add(Path(m.group(1).strip().strip("'\"")))

    # models 下的一级子目录也可能各自是 junction，逐个探一下
    if root:
        try:
            for sub in (root / "models").iterdir():
                add(sub)
        except OSError:
            pass

    return dirs, broken


def collect_model_files(dirs: list[Path], limit: int = 4000) -> list[Path]:
    out: list[Path] = []
    for d in dirs:
        if not d.exists():
            continue
        for p in d.rglob("*"):
            if len(out) >= limit:
                return out
            try:
                if p.is_file() and p.suffix.lower() in MODEL_EXT:
                    out.append(p)
            except OSError:
                continue
    return out


# ---------------------------------------------------------------- 检查项

def check_disk_speed(files: list[Path], vram_gb: float, quick: bool) -> list[Finding]:
    """最有价值的一项：模型放在慢盘上，出图会慢一个数量级。

    2026-08-16 实测：Qwen-Image-Edit（19.5GB）放在 USB 机械盘上采样 466 秒/步，
    搬到 NVMe 后 85 秒/步。19.5GB ÷ 466s = 52MB/s，正好是那块盘的读速 ——
    因为 8GB 显存装不下模型，每一步都要把整个模型重读一遍。
    显存越小、模型越大，这个惩罚越狠，而且从任务管理器上完全看不出来。
    """
    if not files:
        return []
    big = sorted(files, key=lambda p: p.stat().st_size, reverse=True)[:6]
    by_drive: dict[str, Path] = {}
    for p in big:
        by_drive.setdefault(str(p.resolve().anchor), p)

    out = []
    for drive, sample in by_drive.items():
        size_gb = sample.stat().st_size / 1024 ** 3
        if quick:
            speed = None
        else:
            speed = measure_read(sample)
        loc = f"{drive}  最大模型 {sample.name} ({size_gb:.1f}GB)"

        if speed is None:
            continue
        if speed < 120:
            # 估算每步惩罚：显存装不下时，每步都要重新流式读取整个模型
            per_step = size_gb * 1024 / speed
            out.append(Finding(
                "严重", f"模型所在磁盘太慢：{drive} 实测 {speed:.0f} MB/s",
                f"{loc}\n"
                f"    显存 {vram_gb:.1f}GB 装不下 {size_gb:.1f}GB 的模型时，每个采样步都要\n"
                f"    把整个模型重读一遍，理论上每步就要 {per_step:.0f} 秒。\n"
                f"    这类速度通常是机械硬盘或 USB 外接盘。",
                f"把常用模型移到内置 SSD（NVMe 实测可到 2000+ MB/s，同一模型从\n"
                f"    466 秒/步降到 85 秒/步）。搬完务必校验，见下面的「文件损坏」检查。"))
        elif speed < 500:
            out.append(Finding(
                "警告", f"模型磁盘偏慢：{drive} 实测 {speed:.0f} MB/s",
                loc, "如果出图明显慢于同配置的人，优先考虑换到 NVMe。"))
        else:
            out.append(Finding("正常", f"模型磁盘速度正常：{drive} {speed:.0f} MB/s", loc))
    return out


def measure_read(path: Path, mb: int = 256) -> float | None:
    """顺序读一段算 MB/s。从文件三分之一处开始，避开大概率已缓存的文件头。

    计时门槛必须压得很低。早先写的是 `dt > 0.05 else None`，结果 NVMe 上
    几十毫秒就读完了，直接被判成"测不准"返回 None —— 磁盘测速这一项在快盘上
    永远不出结果，而这恰恰是整个工具最有价值的检查。

    读得太快时算出来的是速度**下限**（可能命中了系统缓存），但我们只用它区分
    120 / 500 MB/s 两档，下限足够判断，不会把快盘误判成慢盘。
    """
    try:
        size = path.stat().st_size
        chunk = 4 << 20
        start = size // 3
        avail = max(size - start, 0)
        want = min(mb << 20, avail)
        if want <= 0:
            return None
        t0 = time.perf_counter()
        read = 0
        with path.open("rb") as f:
            f.seek(start)
            while read < want:
                b = f.read(chunk)
                if not b:
                    break
                read += len(b)
        dt = time.perf_counter() - t0
        if read == 0 or dt < 0.002:
            return None
        return (read / 1024 ** 2) / dt
    except Exception:
        return None


def check_corrupt(files: list[Path]) -> list[Finding]:
    """跨盘/网盘搬运会写出「长度对但内容全 0」的文件。

    这种文件大小校验、md5 列表都发现不了，加载时才炸，报错还五花八门。
    抽样查全零段几秒就能查完。
    """
    bad = []
    for p in sorted(files, key=lambda x: x.stat().st_size, reverse=True)[:25]:
        size = p.stat().st_size
        if size < 50 << 20:
            continue
        try:
            zeros = 0
            with p.open("rb") as f:
                for frac in (0.2, 0.45, 0.7, 0.9):
                    f.seek(int(size * frac))
                    b = f.read(1 << 20)
                    if b and b.count(0) == len(b):
                        zeros += 1
            if zeros:
                bad.append((p, zeros))
        except Exception:
            continue
    if not bad:
        return [Finding("正常", "模型文件抽样完好", "未发现全零区段")]
    lines = "\n".join(f"    {p}  ({z}/4 个抽样点全是 0)" for p, z in bad)
    return [Finding(
        "严重", f"{len(bad)} 个模型文件内容损坏",
        "文件大小是对的，但内容里有整段的 0 —— 典型是跨盘或从网盘搬运时写坏了。\n"
        "    加载时才会炸，报错信息通常和真实原因无关。\n" + lines,
        "重新下载这些文件。如果原始下载还在，只补损坏的那一段即可（HTTP Range）。")]


def check_part_files(dirs: list[Path]) -> list[Finding]:
    """GGUF 分块下载没合并完，会报 reshape 之类完全看不懂的错。"""
    parts: list[Path] = []
    for d in dirs:
        if d.exists():
            parts += [p for p in d.rglob("*.part*") if p.is_file()]
            parts += [p for p in d.rglob("*.gguf.tmp") if p.is_file()]
    if not parts:
        return []
    groups: dict[str, list[Path]] = {}
    for p in parts:
        groups.setdefault(re.sub(r"\.part\d*$|\.tmp$", "", p.name), []).append(p)
    lines = []
    for base, ps in groups.items():
        total = sum(x.stat().st_size for x in ps) / 1024 ** 3
        lines.append(f"    {base}：{len(ps)} 个分块，合计 {total:.1f}GB")
    return [Finding(
        "严重", f"发现 {len(groups)} 组没合并完的分块文件",
        "下载器把大模型切成 .part 分块，但没有拼回去。ComfyUI 加载时通常报\n"
        "    reshape / tensor 尺寸不匹配之类的错，和真实原因毫无关系。\n"
        + "\n".join(lines),
        "分块大小相等且总和等于目标体积，说明其实已经下完了，按序号顺序\n"
        "    二进制拼接即可，不用重下。")]


def check_vram_fit(files: list[Path], vram_gb: float, ram_gb: float) -> list[Finding]:
    if not files or vram_gb <= 0:
        return []
    big = max(files, key=lambda p: p.stat().st_size)
    gb = big.stat().st_size / 1024 ** 3
    if gb <= vram_gb * 0.75:
        return []
    lvl = "严重" if gb > vram_gb * 2 else "警告"
    extra = ""
    if ram_gb and gb * 1.2 > ram_gb * 0.7:
        extra = (f"\n    内存也吃紧：模型展开后约 {gb * 1.05:.0f}GB，本机内存 {ram_gb:.0f}GB，\n"
                 f"    很容易开始用页面文件，速度会再掉一截。")
    return [Finding(
        lvl, f"最大模型 {gb:.1f}GB 超出显存 {vram_gb:.1f}GB",
        f"{big.name}\n"
        f"    显存装不下时 ComfyUI 会边跑边把权重从内存搬进显存，每步都搬一次。{extra}",
        "用 fp8 或 GGUF 量化版；文本编码器加 --lowvram 或在 CLIPLoader 里把 device 设成 cpu。\n"
        "    注意 GGUF 只省磁盘不省内存 —— 运行时仍会展开成接近原始体积。")]


def check_hf_mirror() -> list[Finding]:
    """国内镜像 + 系统代理同时开着，镜像会 308 跳回官方站，等于没配。"""
    ep = os.environ.get("HF_ENDPOINT", "")
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    noproxy = (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").lower()
    if not ep:
        return []
    host = re.sub(r"^https?://", "", ep).strip("/")
    if proxy and host.lower() not in noproxy:
        return [Finding(
            "警告", "HF 镜像被系统代理架空",
            f"HF_ENDPOINT={ep}\n    HTTPS_PROXY={proxy}\n"
            f"    代理会把镜像请求 308 跳回官方站，镜像等于没配，下载依旧龟速。",
            f"把镜像域名加进 NO_PROXY：\n"
            f"    set NO_PROXY=%NO_PROXY%;{host}\n"
            f"    实测配好后下载从 0.5MB/s 提到 23MB/s。")]
    return [Finding("正常", "HF 镜像配置无冲突", f"HF_ENDPOINT={ep}")]


def check_console_encoding() -> list[Finding]:
    """中文 Windows 用命令行启动 ComfyUI，会因为日志里的 emoji 直接崩掉。

    2026-08-16 实测：`UnicodeEncodeError: 'gbk' codec can't encode character
    '\\U0001f389'` —— 进程当场结束。报错出现在一长串正常日志之后的最后一行，
    而且堆栈全是 colorama / traceback 的内部帧，看不出跟编码有关。
    桌面版启动不受影响（它不走控制台），所以只在命令行启动时才会遇到，
    这也是为什么很多人以为"官方版能跑、自己启动就崩"。
    """
    if platform.system() != "Windows":
        return []
    if os.environ.get("PYTHONUTF8") == "1" or "utf" in os.environ.get(
            "PYTHONIOENCODING", "").lower():
        return [Finding("正常", "控制台编码已设为 UTF-8", "命令行启动不会因 emoji 崩溃")]
    cp = ""
    try:
        import ctypes
        cp = str(ctypes.windll.kernel32.GetACP())
    except Exception:
        pass
    if cp and cp != "65001":
        return [Finding(
            "提示", f"命令行启动可能因编码崩溃（当前代码页 {cp}）",
            "ComfyUI 的启动日志里带 emoji，非 UTF-8 控制台打印时会抛\n"
            "    UnicodeEncodeError 并终止进程。桌面版启动不受影响。",
            "命令行启动前先设环境变量：\n"
            "    set PYTHONUTF8=1\n"
            "    （或在 .bat 里加 chcp 65001）")]
    return []


LOG_RULES: list[tuple[str, str, str, str]] = [
    (r"torch\.cuda\.OutOfMemoryError|CUDA out of memory",
     "严重", "显存溢出",
     "降低分辨率或批量；模型换 fp8/GGUF；把 CLIP 放 cpu；启动加 --lowvram。"),
    (r"reshape.*tensor|shape .* is invalid for input of size",
     "严重", "张量尺寸不匹配，通常是模型文件不完整",
     "先查 models 目录有没有 .part 分块没合并，再查文件是否有全零段。"),
    (r"No module named '(\w+)'",
     "严重", "缺 Python 依赖",
     "多数是自定义节点没装依赖，进该节点目录执行 pip install -r requirements.txt。"),
    # 顺序有意：上一条会误伤下面这类"提示性"日志，靠 BENIGN 过滤掉。
    (r"Cannot import .*custom_nodes|IMPORT FAILED",
     "警告", "自定义节点加载失败",
     "看这行上方的具体报错。常见是依赖冲突或节点与当前 ComfyUI 版本不兼容。"),
    (r"ERROR: Could not detect model type|Unknown model type",
     "警告", "模型类型识别失败",
     "多半是把模型放错目录（如 unet 放进了 checkpoints），或文件下载不完整。"),
    (r"SSLError|ConnectionError|Max retries exceeded",
     "提示", "网络请求失败",
     "国内环境建议配 HF_ENDPOINT 镜像，并把镜像域名加入 NO_PROXY。"),
    (r"UnicodeEncodeError.*(gbk|cp936|charmap)|'gbk' codec can't encode",
     "严重", "控制台编码崩溃（中文 Windows 高发）",
     "启动时加 PYTHONUTF8=1。ComfyUI 日志里有 emoji，中文 Windows 的控制台默认\n"
     "    GBK 编码，打印时直接抛异常并终止进程 —— 报错在最后一行，看起来和编码毫无关系。"),
]


# ComfyUI 正常启动时就会打这些，它们不是故障。
# 第一版没有这层过滤，把 "No OpenGL_accelerate module loaded" 报成了「严重·缺依赖」。
# 诊断工具误报比不报更糟 —— 用户按着假线索折腾一晚上，就不会再信第二次。
BENIGN = re.compile(
    r"OpenGL_accelerate|no module named 'triton'|xformers|"
    r"module loaded|falling back|using default|not installed, skipping|"
    r"optional dependency", re.I)


def check_logs(root: Path | None) -> list[Finding]:
    if not root:
        return []
    logs = []
    for pat in ("comfyui.log", "*.log", "user/comfyui.log", "logs/*.log"):
        logs += list(root.glob(pat))
    if not logs:
        return []
    newest = max(logs, key=lambda p: p.stat().st_mtime)
    try:
        text = newest.read_text(encoding="utf-8", errors="replace")[-400_000:]
    except Exception:
        return []
    lines = text.splitlines()
    out = []
    for pat, lvl, title, fix in LOG_RULES:
        hit = next((l.strip() for l in lines
                    if re.search(pat, l) and not BENIGN.search(l)), None)
        if hit:
            out.append(Finding(lvl, f"日志里发现：{title}",
                               f"{newest.name}\n    {hit[:160]}", fix))
    return out


# ---------------------------------------------------------------- 输出

def report(findings: list[Finding], env: Env) -> None:
    print("=" * 68)
    print("  ComfyUI 体检报告")
    print("=" * 68)
    print(f"  显卡    {env.gpu or '未检测到 NVIDIA 显卡'}"
          + (f"  {env.vram_gb:.1f}GB 显存" if env.vram_gb else ""))
    print(f"  内存    {env.ram_gb:.0f}GB" if env.ram_gb else "  内存    未知")
    print(f"  安装在  {env.root or '未找到（可用 --root 指定）'}")
    print(f"  服务    {env.server or '未运行'}")
    print()

    findings.sort(key=lambda f: Finding.RANK.get(f.level, 9))
    bad = [f for f in findings if f.level in ("严重", "警告")]
    if not bad:
        print("  没查出问题。\n")
    for f in findings:
        if f.level == "正常":
            continue
        mark = {"严重": "[X]", "警告": "[!]", "提示": "[.]"}.get(f.level, "[ ]")
        print(f"{mark} {f.title}")
        if f.detail:
            print(f"    {f.detail}")
        if f.fix:
            print(f"    → {f.fix}")
        print()

    ok = [f for f in findings if f.level == "正常"]
    if ok:
        print("-" * 68)
        print("  已确认正常：" + "；".join(f.title for f in ok))
    print("=" * 68)
    print(f"  严重 {sum(1 for f in findings if f.level=='严重')} 项 · "
          f"警告 {sum(1 for f in findings if f.level=='警告')} 项")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", help="ComfyUI 安装目录")
    ap.add_argument("--quick", action="store_true", help="跳过磁盘测速")
    a = ap.parse_args()

    env = Env()
    print("[.] 正在检查……")
    detect_gpu(env)
    detect_ram(env)
    find_server(env)
    env.root = find_root(a.root)

    env.model_dirs, broken_dirs = discover_model_dirs(env.root)

    files = collect_model_files(env.model_dirs)
    print(f"[.] 找到 {len(files)} 个模型文件"
          + ("，正在测磁盘速度（约 30 秒）……" if files and not a.quick else ""))

    findings: list[Finding] = []
    findings += check_broken_dirs(broken_dirs)
    findings += check_part_files(env.model_dirs)
    findings += check_disk_speed(files, env.vram_gb, a.quick)
    findings += check_corrupt(files)
    findings += check_vram_fit(files, env.vram_gb, env.ram_gb)
    findings += check_hf_mirror()
    findings += check_console_encoding()
    findings += check_logs(env.root)

    if not env.root:
        findings.append(Finding(
            "警告", "没找到 ComfyUI 安装目录",
            "自动搜索只翻了当前目录、用户目录和各盘根下两层。",
            "用 --root 指定，例如：python doctor.py --root D:\\ComfyUI"))

    print()
    report(findings, env)


if __name__ == "__main__":
    main()
