#!/usr/bin/env python3
"""Automate Creo Parametric 8.0+ GUI verification via single-line mapkeys and PostMessageW.

Supports both parts (.prt.<ver>) and assemblies (.asm.<ver> with companion parts):
  - Launches parametric.exe parametric.psf <isolated_copy> directly without trail playback
    (avoids -g:no_graphics 127-char #RETRIEVE truncation, post-load OosEventHandler trail
    out-of-sequence errors, and locked-screen SendInput ERROR_ACCESS_DENIED).
  - Exports modiflist.inf (+ <stem>.inf.1 for parts), saves <model>.<ver+1>, checks Python
    section checksums/leaks, diffs part .inf.1 against original, and reopens <model>.<ver+1>.
"""

from __future__ import annotations

import argparse
import ctypes
import difflib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SANITIZER = SCRIPT_DIR / "creo_sanitize_history.py"

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
VK_F2 = 0x71
VK_F3 = 0x72
VK_F4 = 0x73
VK_F5 = 0x74


def _discover_creo_binaries() -> Tuple[Optional[Path], Optional[Path]]:
    """Discover Creo parametric.exe + parametric.psf via env, Creo-Automation creobuild_env, or common paths."""
    env_exe = os.environ.get("CREO_SAN_EXE")
    env_psf = os.environ.get("CREO_SAN_PSF")
    if env_exe and env_psf and Path(env_exe).is_file() and Path(env_psf).is_file():
        return Path(env_exe), Path(env_psf)

    for parent in SCRIPT_DIR.parents:
        env_mod_path = parent / "creobuild_env.py"
        if env_mod_path.is_file():
            spec = importlib.util.spec_from_file_location("creobuild_env", str(env_mod_path))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["creobuild_env"] = mod
                spec.loader.exec_module(mod)
                info = mod.discover_creo(config_path=parent / mod.LOCAL_CONFIG_NAME)
                if info.creo_exe and info.creo_psf:
                    return Path(info.creo_exe), Path(info.creo_psf)

    creo_root_env = os.environ.get("CREOBUILD_CREO_ROOT") or os.environ.get("CREO_ROOT")
    if creo_root_env:
        exe = Path(creo_root_env) / "Parametric" / "bin" / "parametric.exe"
        psf = Path(creo_root_env) / "Parametric" / "bin" / "parametric.psf"
        if exe.is_file() and psf.is_file():
            return exe, psf

    for drive in ("C:", "D:", "E:", "F:"):
        for pattern in ("Program Files/PTC/Creo */Parametric/bin", "PTC/Creo */Parametric/bin", "Creo*/Creo */Parametric/bin"):
            for bdir in sorted(Path(drive + "/").glob(pattern), reverse=True):
                exe = bdir / "parametric.exe"
                psf = bdir / "parametric.psf"
                if exe.is_file() and psf.is_file():
                    return exe, psf
    return None, None


def _load_sanitizer(sanitizer_path: Path):
    if not sanitizer_path.exists():
        return None
    spec = importlib.util.spec_from_file_location("creo_sanitize_history", str(sanitizer_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["creo_sanitize_history"] = mod
    spec.loader.exec_module(mod)
    return mod


def _kill_xtop() -> None:
    r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq xtop.exe"], capture_output=True, text=True)
    if "xtop.exe" not in r.stdout:
        return
    subprocess.run(["taskkill", "/F", "/IM", "xtop.exe", "/T"], capture_output=True)
    for _ in range(30):
        r2 = subprocess.run(["tasklist", "/FI", "IMAGENAME eq xtop.exe"], capture_output=True, text=True)
        if "xtop.exe" not in r2.stdout:
            break
        time.sleep(0.2)


def _find_main_and_kids() -> Tuple[Optional[int], List[Tuple[int, int, str]]]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    pids = set()
    tl = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq xtop.exe", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
    )
    for line in tl.stdout.splitlines():
        parts = [s.strip('"') for s in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == "xtop.exe":
            pids.add(int(parts[1]))

    mains: List[int] = []

    def cb_top(hwnd: int, _lp: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            if "Creo Parametric" in buf.value:
                mains.append(hwnd)
        return True

    user32.EnumWindows(enum_proc_t(cb_top), 0)
    if not mains:
        return None, []

    kids: List[Tuple[int, int, str]] = []

    def cb_kid(hwnd: int, _lp: int) -> bool:
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        kids.append((hwnd, user32.IsWindowVisible(hwnd), cls.value))
        return True

    user32.EnumChildWindows(mains[0], enum_proc_t(cb_kid), 0)
    return mains[0], kids


def _post_vk(hwnd: int, vk: int) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    scan = user32.MapVirtualKeyW(vk, 0)
    user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 1 | (scan << 16))
    time.sleep(0.03)
    user32.PostMessageW(hwnd, WM_KEYUP, vk, 1 | (scan << 16) | (1 << 30) | (1 << 31))


def _wait_until(pred: Callable[[], bool], timeout_s: float, step_s: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step_s)
    return pred()


def run_creo_case(
    tag: str,
    src_model: Path,
    workdir: Path,
    creo_exe: Path,
    creo_psf: Path,
    save_too: bool = True,
    export_info: bool = True,
    companion_dir: Optional[Path] = None,
    open_timeout_s: float = 28.0,
) -> dict:
    """Launch Creo on an isolated copy of `src_model` and run audit, optional info, save, and exit."""
    _kill_xtop()
    wdir = workdir / tag
    if wdir.exists():
        shutil.rmtree(wdir)
    wdir.mkdir(parents=True)

    if companion_dir is not None and companion_dir.is_dir():
        for f in companion_dir.iterdir():
            if f.is_file() and re.search(r"\.(?:prt|asm)(?:\.\d+)?$", f.name, re.I) and f.name != src_model.name:
                shutil.copy2(f, wdir / f.name)

    dst = wdir / src_model.name
    shutil.copy2(src_model, dst)

    m = re.match(r"^(?P<stem>.+?)\.(?P<ext>prt|asm)(?:\.(?P<ver>\d+))?$", src_model.name, re.IGNORECASE)
    if not m:
        raise ValueError(f"Expected Creo filename '<name>.(prt|asm).<ver>', got: {src_model.name}")
    stem = m.group("stem")
    ext = m.group("ext").lower()
    ver = int(m.group("ver") or "1")
    is_assembly = ext == "asm"

    next_model = wdir / f"{stem}.{ext}.{ver + 1}"
    inf_file = wdir / f"{stem}.inf.1"
    modif_file = wdir / "modiflist.inf"

    cfg = (
        "web_browser_homepage about:blank\n"
        "prompt_on_exit no\n"
        "save_objects all\n"
        "file_open_default_folder working_directory\n"
        "mapkey $F2 ~ Activate `main_dlg_cur` `page_Tools_control_btn` 1;~ Command `ProCmdInfoAuditTrail` ;\n"
        "mapkey $F3 ~ Command `ProCmdInfoModel` ;\n"
        "mapkey $F4 ~ Command `ProCmdRegenAuto` ;~ Command `ProCmdModelSave` ;~ Activate `file_saveas` `OK`;\n"
        "mapkey $F5 ~ Close `main_dlg_cur` `main_dlg_cur`;~ Activate `UI Message Dialog` `yes`;\n"
    )
    (wdir / "config.pro").write_text(cfg, encoding="utf-8")

    with open(wdir / "proc.log", "w", encoding="utf-8") as fh:
        subprocess.Popen([str(creo_exe), str(creo_psf), str(dst)], cwd=str(wdir), stdout=fh, stderr=fh)

    def _model_ready() -> bool:
        trails = sorted(wdir.glob("trail.txt.*"))
        if not trails:
            return False
        txt = trails[-1].read_text(encoding="utf-8", errors="replace")
        if is_assembly:
            return "MT Asm Design" in txt or "Applied settings for mode" in txt
        return txt.count("MT Part Solid") >= 2

    ready = _wait_until(_model_ready, open_timeout_s, 0.25)
    time.sleep(1.5 if is_assembly else 1.2)

    _mh, kids = _find_main_and_kids()
    candidates = (
        [k for k in kids if k[2] == "PGL_MOGL_WN_CLASS"]
        + [k for k in kids if k[2] == "PGL_STD_WN_CLASS" and k[1]]
        + [k for k in kids if k[2] == "HCS16139C" and k[1]]
    )

    target_hwnd: Optional[Tuple[int, str]] = None
    for kh, _vis, cls in candidates:
        _post_vk(kh, VK_F2)
        if _wait_until(modif_file.exists, 3.5, 0.2):
            target_hwnd = (kh, cls)
            break

    if target_hwnd is not None:
        kh = target_hwnd[0]
        if export_info and not is_assembly:
            # Assembly mode ProCmdInfoModel opens an interactive scope prompt rather than writing <stem>.inf.1 directly
            _post_vk(kh, VK_F3)
            _wait_until(inf_file.exists, 6.0, 0.2)
        if save_too:
            _post_vk(kh, VK_F4)
            _wait_until(next_model.exists, 10.0, 0.2)
        _post_vk(kh, VK_F5)
        _wait_until(
            lambda: "xtop.exe" not in subprocess.run(["tasklist", "/FI", "IMAGENAME eq xtop.exe"], capture_output=True, text=True).stdout,
            6.0,
            0.25,
        )

    _kill_xtop()
    trails = sorted(wdir.glob("trail.txt.*"))
    tlines = trails[-1].read_text(encoding="utf-8", errors="replace").splitlines() if trails else []
    errs = [ln for ln in tlines if any(k in ln for k in ("!%CE", "!%CW", "fail", "Fail", "失序", "无效"))]

    return {
        "tag": tag,
        "wdir": wdir,
        "ready": ready,
        "is_assembly": is_assembly,
        "target": target_hwnd,
        "modif_file": modif_file if modif_file.exists() else None,
        "inf_file": inf_file if inf_file.exists() else None,
        "saved_model": next_model if (save_too and next_model.exists()) else None,
        "errs": errs,
    }


def main(argv: Optional[List[str]] = None) -> int:
    def_exe, def_psf = _discover_creo_binaries()
    parser = argparse.ArgumentParser(description="Verify sanitized Creo part or assembly in Creo Parametric 8.0+")
    parser.add_argument("--san", required=True, type=Path, help="Sanitized .prt.* or .asm.* file to verify")
    parser.add_argument("--orig", default=None, type=Path, help="Original .prt.* file for .inf.1 feature comparison")
    parser.add_argument("--companion-dir", default=None, type=Path, help="Optional dir with companion .prt components for .asm verification")
    parser.add_argument("--creo-exe", default=def_exe, type=Path, help="Path to parametric.exe")
    parser.add_argument("--creo-psf", default=def_psf, type=Path, help="Path to parametric.psf")
    parser.add_argument("--sanitizer", default=DEFAULT_SANITIZER, type=Path, help="Path to creo_sanitize_history.py")
    parser.add_argument("--workdir", default=None, type=Path, help="Isolated sandbox root (default temp dir)")
    parser.add_argument("--leak-tokens", default="", help="Comma-separated forbidden lowercase strings to check in modiflist/saved model")
    parser.add_argument("--skip-reopen", action="store_true", help="Skip reopening the Creo-saved .<ver+1>")
    parser.add_argument("--keep-workdir", action="store_true", help="Keep temporary workdir when auto-created")
    args = parser.parse_args(argv)

    if not args.san.exists():
        print(f"ERROR: sanitized file not found: {args.san}", file=sys.stderr)
        return 2
    if not args.creo_exe or not args.creo_psf or not args.creo_exe.exists() or not args.creo_psf.exists():
        print("ERROR: Creo parametric.exe / parametric.psf not found (pass --creo-exe and --creo-psf)", file=sys.stderr)
        return 2

    auto_tmp = args.workdir is None
    wroot = Path(tempfile.mkdtemp(prefix="creo_verify_")) if auto_tmp else args.workdir
    wroot.mkdir(parents=True, exist_ok=True)
    forbidden = [t.strip().lower().encode("utf-8") for t in args.leak_tokens.split(",") if t.strip()]
    san_mod = _load_sanitizer(args.sanitizer)
    is_asm = ".asm" in args.san.name.lower()
    comp_dir = args.companion_dir or (args.san.parent if is_asm else None)

    failed = False
    try:
        orig_res = None
        if args.orig is not None and not is_asm:
            if not args.orig.exists():
                print(f"ERROR: original file not found: {args.orig}", file=sys.stderr)
                return 2
            orig_res = run_creo_case("orig", args.orig, wroot, args.creo_exe, args.creo_psf, save_too=False, export_info=True)
            print(f"[orig] ready={orig_res['ready']} inf={bool(orig_res['inf_file'])} errs={len(orig_res['errs'])}")

        san_res = run_creo_case(
            "san",
            args.san,
            wroot,
            args.creo_exe,
            args.creo_psf,
            save_too=True,
            export_info=(not is_asm),
            companion_dir=comp_dir,
        )
        print(
            f"[san]  ready={san_res['ready']} target={san_res['target']} modif={bool(san_res['modif_file'])} "
            f"inf={bool(san_res['inf_file'])} saved={bool(san_res['saved_model'])} errs={len(san_res['errs'])}"
        )
        for e in san_res["errs"]:
            print("  CREO ERR:", e)
        if not san_res["ready"] or not san_res["modif_file"] or (not is_asm and not san_res["inf_file"]) or not san_res["saved_model"] or san_res["errs"]:
            failed = True

        if san_res["modif_file"]:
            modif_txt = san_res["modif_file"].read_text(encoding="utf-8", errors="replace")
            print("=== sanitized modiflist.inf ===")
            print(modif_txt.rstrip())
            low_modif = modif_txt.lower().encode("utf-8")
            hit_tokens = [tok.decode("utf-8") for tok in forbidden if tok in low_modif]
            if hit_tokens:
                print("ERROR: forbidden tokens in modiflist.inf:", hit_tokens)
                failed = True

        if orig_res and orig_res["inf_file"] and san_res["inf_file"]:
            a = orig_res["inf_file"].read_text(encoding="utf-8", errors="replace").splitlines()
            b = san_res["inf_file"].read_text(encoding="utf-8", errors="replace").splitlines()
            diffs = list(difflib.unified_diff(a, b, fromfile="orig.inf.1", tofile="san.inf.1", n=2))
            print(f"[inf.1 diff] orig_lines={len(a)} san_lines={len(b)} diff_lines={len(diffs)}")
            if diffs:
                failed = True
                for d in diffs[:40]:
                    print(" ", d)

        if san_res["saved_model"] and san_mod is not None:
            saved_bytes = san_res["saved_model"].read_bytes()
            bad_chk, leaks = san_mod.verify_output(saved_bytes, forbidden, keep_allowed=set())
            print(f"[saved python check] path={san_res['saved_model'].name} size={len(saved_bytes)} bad_chk={bad_chk} leaks={leaks}")
            if bad_chk or leaks:
                failed = True

        if san_res["saved_model"] and not args.skip_reopen:
            re_res = run_creo_case(
                "san_reopen",
                san_res["saved_model"],
                wroot,
                args.creo_exe,
                args.creo_psf,
                save_too=False,
                export_info=False,
                companion_dir=(san_res["wdir"] if is_asm else None),
            )
            print(f"[reopen] ready={re_res['ready']} modif={bool(re_res['modif_file'])} errs={len(re_res['errs'])}")
            if not re_res["ready"] or not re_res["modif_file"] or re_res["errs"]:
                failed = True
            elif re_res["modif_file"]:
                print("=== reopened modiflist.inf ===")
                print(re_res["modif_file"].read_text(encoding="utf-8", errors="replace").rstrip())
    finally:
        if auto_tmp and not args.keep_workdir and wroot.exists():
            shutil.rmtree(wroot, ignore_errors=True)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
