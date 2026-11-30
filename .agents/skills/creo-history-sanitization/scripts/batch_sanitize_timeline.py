#!/usr/bin/env python3
"""Batch-sanitize a directory of Creo Parametric part (.prt.x) and assembly (.asm.x) models.

Generates realistic, reproducible, monotonically increasing timestamps and revision progressions
from read-only source files into an isolated output directory:
  - Preserves canonical template baseline records (5 rows for MMNS_PART_SOLID_ABS.PRT or
    MMNS_ASM_DESIGN_ABS.ASM)
  - Sets the initial post-template creation row to `MdlCopied` ('模型被复制')
  - Adds `x` `MdlStored` ('模型已存储') records matching `<name>.(prt|asm).<x>`
  - Guarantees distinct creation times, daily working-hour window adherence, minimum intervals
    between consecutive saves (`>= --min-gap-hours`), and ensures `.asm` creation starts at least
    `--asm-delay-hours` after the latest `.prt` final save.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import creo_sanitize_history as csh  # noqa: E402

MODEL_FILE_RE = re.compile(r"^(?P<stem>.+?)\.(?P<ext>prt|asm)\.(?P<x>\d+)$", re.IGNORECASE)


def _in_hour_window(epoch: int, hour_min: int, hour_max: int) -> bool:
    dt = datetime.fromtimestamp(epoch)
    return hour_min <= dt.hour <= hour_max


def _snap_to_window(epoch: int, hour_min: int, hour_max: int, rng: random.Random) -> int:
    dt = datetime.fromtimestamp(epoch)
    if hour_min <= dt.hour <= hour_max:
        return epoch
    if dt.hour < hour_min:
        base = dt.replace(hour=hour_min, minute=0, second=0, microsecond=0)
    else:
        base = (dt + timedelta(days=1)).replace(hour=hour_min, minute=0, second=0, microsecond=0)
    span_s = max(300, min(4800, (hour_max - hour_min) * 1800))
    return int(base.timestamp()) + rng.randint(120, span_s)


def _build_timeline(
    start_day: datetime,
    n_saves: int,
    final_rev: int,
    hour_min: int,
    hour_max: int,
    min_gap_s: int,
    rng: random.Random,
    min_copy_ep: int = 0,
) -> Tuple[int, List[Tuple[int, str]]]:
    day_base = int(start_day.replace(hour=hour_min, minute=0, second=0, microsecond=0).timestamp())
    first_jitter_max = max(600, min(14400, (hour_max - hour_min) * 1800))
    t_copy = day_base + rng.randint(180, first_jitter_max)
    if min_copy_ep > 0 and t_copy < min_copy_ep:
        t_copy = _snap_to_window(min_copy_ep + rng.randint(300, 3600), hour_min, hour_max, rng)

    events: List[int] = [t_copy]
    cur = t_copy
    step_lo = max(min_gap_s, min_gap_s + 300)
    step_hi = max(step_lo + 1800, int(min_gap_s * 2.25))
    for _ in range(n_saves):
        nxt = cur + rng.randint(step_lo, step_hi)
        if not _in_hour_window(nxt, hour_min, hour_max):
            nxt = _snap_to_window(nxt, hour_min, hour_max, rng)
        while nxt - cur < min_gap_s or not _in_hour_window(nxt, hour_min, hour_max):
            nxt = _snap_to_window(max(nxt + 600, cur + min_gap_s), hour_min, hour_max, rng)
        events.append(nxt)
        cur = nxt

    copy_ep = events[0]
    save_eps = events[1:]

    if n_saves == 1:
        revs = [str(final_rev)]
    else:
        raw_revs: List[int] = []
        base_start = max(1, min(final_rev - n_saves + 1, round(final_rev * rng.uniform(0.18, 0.35))))
        for i in range(n_saves - 1):
            frac = (i + 1) / n_saves
            val = round(base_start + (final_rev - base_start) * frac * rng.uniform(0.88, 1.05))
            prev = raw_revs[-1] if raw_revs else 0
            val = max(prev + 1, min(final_rev - (n_saves - 1 - i), val))
            raw_revs.append(val)
        raw_revs.append(final_rev)
        revs = [str(r) for r in raw_revs]

    return copy_ep, list(zip(save_eps, revs))


def _read_model_rev(raw: bytes) -> int:
    ugc = csh.parse_ugc(raw)
    mdec = csh.unlzw_unix(ugc.sections["ND:0:Model_L05_PX:1"])
    rev, _ = csh.extract_model_l05_extra(mdec)
    return int(rev or "1")


def plan_batch_schedule(
    src_files: List[Path],
    dst_dir: Path,
    start_date: datetime,
    hour_min: int = 10,
    hour_max: int = 22,
    min_gap_hours: float = 2.0,
    asm_delay_hours: float = 6.0,
    seed: int = 20261129,
) -> Dict[str, dict]:
    """Compute and validate per-file creation timestamps and `x`-save schedules."""
    if not (0 <= hour_min <= hour_max <= 23):
        raise ValueError(f"Invalid daily hour window: {hour_min}..{hour_max}")
    rng = random.Random(seed)
    min_gap_s = round(min_gap_hours * 3600)
    asm_delay_s = round(asm_delay_hours * 3600)

    prts: List[Tuple[Path, int]] = []
    asms: List[Tuple[Path, int]] = []
    for p in sorted(src_files, key=lambda x: x.name.lower()):
        m = MODEL_FILE_RE.match(p.name)
        if not m:
            continue
        x_num = int(m.group("x"))
        if x_num < 1:
            raise ValueError(f"Expected version suffix >= 1 in filename: {p.name}")
        if m.group("ext").lower() == "asm":
            asms.append((p, x_num))
        else:
            prts.append((p, x_num))

    if not prts and not asms:
        raise ValueError("No *.prt.<ver> or *.asm.<ver> files found")

    # Start multi-revision parts earlier in descending order of version count so dates stay compact
    prts.sort(key=lambda item: (-item[1], item[0].name.lower()))
    used_copy_eps: set[int] = set()
    plan: Dict[str, dict] = {}
    max_prt_last_save = 0

    for idx, (p, x_num) in enumerate(prts):
        final_rev = _read_model_rev(p.read_bytes())
        day = start_date + timedelta(days=idx)
        copy_ep, saves = _build_timeline(day, x_num, final_rev, hour_min, hour_max, min_gap_s, rng)
        while copy_ep in used_copy_eps:
            copy_ep += rng.randint(60, 300)
        if saves[0][0] - copy_ep < min_gap_s:
            # Maintain min_gap_s after any distinct-creation bump
            _, saves = _build_timeline(day, x_num, final_rev, hour_min, hour_max, min_gap_s, rng, min_copy_ep=copy_ep)
        used_copy_eps.add(copy_ep)
        max_prt_last_save = max(max_prt_last_save, saves[-1][0])
        plan[p.name] = {
            "src": str(p),
            "dst": str(dst_dir / p.name),
            "ext": "prt",
            "x": x_num,
            "final_rev": final_rev,
            "copy_ep": copy_ep,
            "saves": saves,
        }

    for idx, (p, x_num) in enumerate(asms):
        final_rev = _read_model_rev(p.read_bytes())
        min_asm_copy = (max_prt_last_save + asm_delay_s + 300) if prts else int(start_date.timestamp())
        asm_day = datetime.fromtimestamp(min_asm_copy).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=idx)
        copy_ep, saves = _build_timeline(
            asm_day,
            x_num,
            final_rev,
            hour_min,
            hour_max,
            min_gap_s,
            rng,
            min_copy_ep=min_asm_copy,
        )
        while copy_ep in used_copy_eps:
            copy_ep += rng.randint(60, 300)
        used_copy_eps.add(copy_ep)
        plan[p.name] = {
            "src": str(p),
            "dst": str(dst_dir / p.name),
            "ext": "asm",
            "x": x_num,
            "final_rev": final_rev,
            "copy_ep": copy_ep,
            "saves": saves,
        }

    return plan


def run_batch(
    src_dir: Path,
    dst_dir: Path,
    start_date: datetime,
    user: Optional[str] = None,
    host: Optional[str] = None,
    lang: str = "zh",
    proe_version: str = "Creo 8.0.0.0",
    hour_min: int = 10,
    hour_max: int = 22,
    min_gap_hours: float = 2.0,
    asm_delay_hours: float = 6.0,
    seed: int = 20261129,
    dry_run: bool = False,
) -> Dict[str, dict]:
    """Execute timeline planning, history rebuild, and binary verification across a folder."""
    if src_dir.resolve() == dst_dir.resolve():
        raise ValueError("--dst must be different from --src so source originals remain untouched")

    src_files = [p for p in src_dir.iterdir() if p.is_file() and MODEL_FILE_RE.match(p.name)]
    plan = plan_batch_schedule(
        src_files=src_files,
        dst_dir=dst_dir,
        start_date=start_date,
        hour_min=hour_min,
        hour_max=hour_max,
        min_gap_hours=min_gap_hours,
        asm_delay_hours=asm_delay_hours,
        seed=seed,
    )

    if dry_run:
        return plan

    dst_dir.mkdir(parents=True, exist_ok=True)
    for fname, item in sorted(plan.items()):
        res = csh.sanitize_part(
            input_path=Path(item["src"]),
            output_path=Path(item["dst"]),
            user=user,
            host=host,
            lang=lang,
            proe_version=proe_version,
            rebuild_template=True,
            copy_timestamp=item["copy_ep"],
            save_history=item["saves"],
        )
        assert res["bad_checksums"] == 0 and not res["leaks"], f"{fname} verification failed: {res}"
        orig_u = csh.parse_ugc(Path(item["src"]).read_bytes())
        san_u = csh.parse_ugc(Path(item["dst"]).read_bytes())
        changed = [n for n in orig_u.sections if orig_u.sections[n] != san_u.sections[n]]
        assert set(changed).issubset({"ND:0:Model_L05_PX:1", "ND:0:PDMTrail_L03:1", "MdlStatus"}), (
            f"{fname} altered unexpected sections: {changed}"
        )
        item["size_out"] = res["size_out"]
        item["changed_sections"] = changed
    return plan


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Batch-sanitize Creo .prt.<x> / .asm.<x> files with coherent multi-save timelines"
    )
    parser.add_argument("--src", required=True, type=Path, help="Read-only source folder of *.prt.<x> / *.asm.<x>")
    parser.add_argument("--dst", required=True, type=Path, help="Clean output folder (must differ from --src)")
    parser.add_argument("--start-date", required=True, help="Start date YYYY-MM-DD (local time)")
    parser.add_argument("--hour-min", default=10, type=int, help="Earliest local hour of day (default 10)")
    parser.add_argument("--hour-max", default=22, type=int, help="Latest inclusive local hour of day (default 22 => <23:00)")
    parser.add_argument("--min-gap-hours", default=2.0, type=float, help="Minimum hours between consecutive records (default 2.0)")
    parser.add_argument("--asm-delay-hours", default=6.0, type=float, help="Minimum hours after latest .prt save before .asm creation (default 6.0)")
    parser.add_argument("--user", default=None, help="User name override (default local OS user uppercased)")
    parser.add_argument("--host", default=None, help="Hostname override (default local machine hostname)")
    parser.add_argument("--lang", default="zh", choices=("zh", "en"), help="Comment label language ('zh' or 'en')")
    parser.add_argument("--version", default="Creo 8.0.0.0", help="Creo version string (default 'Creo 8.0.0.0')")
    parser.add_argument("--seed", default=20261129, type=int, help="Deterministic PRNG seed (default 20261129)")
    parser.add_argument("--json-out", default=None, type=Path, help="Optional path to write schedule & audit JSON")
    parser.add_argument("--dry-run", action="store_true", help="Plan and print schedule without writing binaries")
    args = parser.parse_args(argv)

    start_dt = datetime.strptime(args.start_date, "%Y-%m-%d")
    plan = run_batch(
        src_dir=args.src,
        dst_dir=args.dst,
        start_date=start_dt,
        user=args.user,
        host=args.host,
        lang=args.lang,
        proe_version=args.version,
        hour_min=args.hour_min,
        hour_max=args.hour_max,
        min_gap_hours=args.min_gap_hours,
        asm_delay_hours=args.asm_delay_hours,
        seed=args.seed,
        dry_run=args.dry_run,
    )

    for fname, item in sorted(plan.items()):
        ct = datetime.fromtimestamp(item["copy_ep"]).strftime("%m/%d %H:%M:%S")
        s0 = datetime.fromtimestamp(item["saves"][0][0]).strftime("%m/%d %H:%M:%S")
        sN = datetime.fromtimestamp(item["saves"][-1][0]).strftime("%m/%d %H:%M:%S")
        tag = "DRY" if args.dry_run else "OK"
        print(f"[{tag}] {fname:24s} copy={ct} saves={item['x']:2d} [{s0} .. {sN}] rev={item['final_rev']}")

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
