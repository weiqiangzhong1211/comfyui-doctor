# ComfyUI Doctor

A read-only health check for ComfyUI. Run it when ComfyUI won't start, won't load a model,
or generates far slower than it should.

Offline. Nothing is uploaded. It only reads files and logs on your own machine.

```
python doctor.py                     # auto-detect
python doctor.py --root D:\ComfyUI   # point it at your install
python doctor.py --quick             # skip the disk benchmark (~30s faster)
```

Portable builds have no system Python — use the bundled one:

```
ComfyUI\python_embeded\python.exe doctor.py
```

Chinese README: [README_zh.md](README_zh.md) (Windows users can double-click `一键体检.bat`).

---

## Why another diagnostic script

Most troubleshooting advice is generic: *lower your resolution, close other apps, update your
drivers.* That advice is free and everywhere, and it rarely finds the actual problem.

This checks a specific set of failures that are **invisible from the UI and whose error messages
point somewhere else entirely**. Every finding comes with a measured number or a file path,
never a guess.

| Check | Why it matters |
|---|---|
| **Broken model directory links** | A junction/symlink to an external drive that isn't mounted. Config looks fine, the folder still renders in Explorer, and ComfyUI just says the model is missing |
| **Measured read speed of the model drive** | Models on an HDD or USB disk can cost you 5x sampling time. Nothing in Task Manager shows this |
| **Silently corrupted weights** | Copying across drives can produce a file with the right size but long runs of zeros. Size checks pass; it explodes at load time with an unrelated error |
| **Unmerged `.part` chunks** | A downloader split the file and never joined it. You get a reshape/tensor-size error that has nothing to do with the real cause |
| **Model vs VRAM/RAM fit** | Estimates whether you'll be pushed into the pagefile |
| **HF mirror defeated by a system proxy** | The proxy 308-redirects mirror requests back to the official host, so your mirror does nothing |
| **Console encoding crash** | On a non-UTF-8 Windows console, an emoji in ComfyUI's startup log raises `UnicodeEncodeError` and kills the process. The traceback is all colorama internals and looks unrelated to encoding |
| **Known error signatures in the log** | Benign startup notices are filtered out, so only real failures are reported |

---

## The slow-disk finding

This is the check most likely to surprise you.

Same 19.5 GB model, same GPU (8 GB VRAM), only the storage changed:

| Where the model lives | Sampling |
|---|---|
| USB external HDD | **466 s / step** |
| Internal NVMe SSD | **85 s / step** |

19.5 GB ÷ 466 s ≈ 52 MB/s — exactly that drive's sequential read speed. When the model doesn't
fit in VRAM, **every sampling step streams the whole model again**. The GPU is idle most of the
time and the bottleneck never shows up as GPU load.

The larger the model relative to your VRAM, the worse this gets. The tool benchmarks your actual
model drive and estimates the per-step cost for your VRAM.

---

## What it does not do

- **Diagnoses only. It never modifies, moves, or deletes anything.**
- No help with output quality (bad composition, mangled hands, prompt adherence)
- No custom-node version-conflict resolution — that needs the specific traceback
- Tested on Windows. Most checks run on Linux/macOS, but the disk benchmark and RAM detection
  may be unreliable there
- **A clean report does not mean your install is fine.** Log analysis only covers known
  signatures. If your error isn't in the table above, this tool won't find it

---

## Tests

`test_doctor.py` builds synthetic faults in a temp directory — zero-filled weights, `.part`
leftovers, a dangling symlink, proxy/mirror combinations, log fixtures — and asserts each rule
both fires when it should and stays quiet when it shouldn't.

```
python test_doctor.py
```

False positives are the main risk for a tool like this: send someone chasing a fake cause for an
evening and they will never trust it again. So every rule is tested in both directions.
