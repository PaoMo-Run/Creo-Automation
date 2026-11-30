---
name: creo-history-sanitization
description: >-
  Creo Parametric part (.prt.*) and assembly (.asm.*) modification history (modiflist)
  sanitization, multi-version save timeline rebuilding, rename-to-copy conversion, and isolated
  Creo 8.0+ GUI verification without trail out-of-sequence failures.
  Use when preparing Creo models for external delivery, cleaning template/workstation history
  (hostname, username, old model names, timestamps), converting "模型中的模型或项已重命名"
  (Action 1006 / RenameData) to "模型被复制" (MdlCopied), generating staggered `1 + x` save
  histories matching `.prt.x`/`.asm.x` suffixes, or verifying modiflist in real Creo UI.
---

# Creo Modification History Sanitization Guide

This sub-skill pairs with `creo-parametric-automation` to inspect, sanitize, rebuild, batch-schedule, and verify PTC Creo Parametric `.prt.*` and `.asm.*` binary audit trails (`UGC`, `LZW`, `Sld_MdlStatus`, `ND:0:PDMTrail_L03:1`) using pure stdlib Python scripts bundled under [`scripts/`](./scripts/).

---

## 1. Safety & Compatibility Guardrails

1. **Never modify source files in place**: Always treat the input directory as read-only and write outputs to a separate target folder. Run Creo open/save verification only in isolated temporary sandbox copies so `.prt.<ver+1>` / `.asm.<ver+1>` never pollute deliverables or originals.
2. **Assembly component compatibility**: Renaming a part internally (`#- CMNM`, `ND:0:Model_L05_PX:1`, `BasicData`, `MdlRefInfo`) breaks existing `.asm` component links that reference the old part name unless the `.asm` mappings are updated alongside it. When sanitizing histories *without* renaming (keeping original `<model>` stems/filenames), assembly links stay 100% intact.
3. **Assembly sandbox staging**: When verifying an `.asm.*` in Creo, copy all referenced `.prt.*` components into the same isolated sandbox (`--companion-dir`).
4. **Manual UI handoff gate (>30 min)**: If Python full-container verification passes (`bad_checksums=0`, `leaks=[]`, only expected identity/history sections changed) while local GUI automation fails repeatedly and debugging exceeds **30 minutes**, stop retrying automation and invite the user to open and inspect the sanitized model directly in Creo UI; treat user confirmation of clean history and intact geometry as completion.

---

## 2. Four Mutually Exclusive Modes ([`scripts/creo_sanitize_history.py`](./scripts/creo_sanitize_history.py))

1. **Default in-place mode** (no mode flag):
   - Preserves underlying template rows up to the first `MdlCopied` (`0xe3 0xa7 0x79` / `Action==1007`), updates post-template user, hostname comment, `rec_uobj_id`, `cur_uiobj`, and model names, and shifts/compresses local timestamps onto `--time`.
2. **`--rebuild-template` (Clean Baseline + `1` Copy + `1` or `x` Saves)**:
   - Wipes prior multi-owner/workstation history (including `fix_rec_arr`), restores the canonical template baseline (`MMNS_PART_SOLID_ABS.PRT` for parts; `MMNS_ASM_DESIGN_ABS.ASM` for assemblies with `model_items_data` `\xf7` tag remapping), adds `1` `MdlCopied` creation entry (`--copy-time`) plus `x` `MdlStored` entries (single save via `--time`/`--rev`, or multi-save sequence via `--save-history "<t1>@<r1>,<t2>@<r2>,..."`), updates `VerKey` (bypassing `.asm` `0xe4` transform arrays), and syncs `#- UOBJ_ID` timestamp + hostid while **always preserving `orig_hdr_uobj[1]` (`random_num`)**.
3. **`--strip-template` (Minimal 1-Row Mode)**:
   - Strips template history as well, leaving a single local `MdlStored` entry (`--rev` defaults to `"1"`).
4. **`--rename-to-copy` (Surgical Rename Fix, optional `--from-stem`)**:
   - Converts model-level `MdlRenamed` (`action_type=5045` / `RenameData`, `Action=1006`, UI `"已重命名模型中的模型或项。"`) inside either `rec_arr` or `fix_rec_arr` into `MdlCopied` (`10105` / `Action=1007`, `"模型被复制"`), strips any now-redundant `\xf7M` subclass switch prefix on the immediately following `MdlStored` record, and leaves UGC Header, `ND:0:Model_L05_PX:1`, `BasicData`, `MdlRefInfo`, timestamps, and all feature ops byte-identical.

### Single-File Usage Examples (PowerShell)

```powershell
# Rebuild clean template + 1 copy + 1 save on a renamed part
python "<SKILL_DIR>/scripts/creo_sanitize_history.py" `
  "<src.prt.N>" "<out_dir>/new_name.prt.1" `
  --rebuild-template --name "new_name" `
  --copy-time "2026-11-14 10:15:00" --time "2026-11-14 13:40:00"

# Surgical fix: convert template rename row to "模型被复制", preserve all else
python "<SKILL_DIR>/scripts/creo_sanitize_history.py" `
  "<src.prt.1>" "<out_dir>/part.prt.1" `
  --rename-to-copy --from-stem MMNS_PART_SOLID_ABS
```

---

## 3. Batch Multi-Part + Assembly Timeline Workflow ([`scripts/batch_sanitize_timeline.py`](./scripts/batch_sanitize_timeline.py))

Use when delivering a complete assembly plus `*.prt.<x>` components whose audit history should reflect `5 template + 1 MdlCopied + x MdlStored` (`1 + x` local rows matching `.prt.x`/`.asm.x`), staggered start dates, daily working-hour bounds (`10:00–22:59`), `>= 2h` consecutive save gaps, monotonic revisions ending at true `RevNum`, and `.asm` creation delayed `>= 6h` after the latest `.prt` save:

```powershell
python "<SKILL_DIR>/scripts/batch_sanitize_timeline.py" `
  --src "<readonly_input_dir>" `
  --dst "<clean_output_dir>" `
  --start-date "2026-11-14" `
  --hour-min 10 --hour-max 22 `
  --min-gap-hours 2 --asm-delay-hours 6 `
  --json-out "<schedule_audit.json>"
```

---

## 4. Python & Creo Parametric 8.0+ Verification ([`scripts/verify_sanitized_creo.py`](./scripts/verify_sanitized_creo.py))

1. **Python pre-flight**:
   - `creo_sanitize_history.verify_output(...)` reports `bad_checksums=0` and `leaks=[]`.
   - Decompressed section diff confirms only metadata/audit sections (`ND:0:Model_L05_PX:1`, `ND:0:PDMTrail_L03:1`, `MdlStatus`, plus `BasicData`/`MdlRefInfo` when renaming) changed; all ~50 geometry/persistence sections are byte-identical.
2. **Creo Parametric 8.0+ Closed-Loop GUI Verification**:
   - **Avoid unreliable channels**: `-g:no_graphics` trail `#RETRIEVE` truncates paths around ~127 chars, full trail playback hits `OosEventHandler:: trail file out of sequence` after loading, and `SendInput` fails with `ERROR_ACCESS_DENIED (5)` on locked desktops.
   - `verify_sanitized_creo.py` launches `parametric.exe parametric.psf <isolated_copy>` directly with single-line `mapkey $F2..$F5`, waits for `MT Part Solid >= 2` (parts) or `MT Asm Design` / `Applied settings for mode` (assemblies, auto-staging `--companion-dir` `.prt`s), and sends `PostMessageW` to visible `PGL_MOGL_WN_CLASS`.
   - **Assembly `ProCmdInfoModel` nuance**: In Assembly mode `ProCmdInfoModel` pops an interactive scope prompt rather than writing `<stem>.inf.1` automatically; verify assemblies via clean multi-component load, `modiflist.inf` exact rows (`$F2`), save `.asm.<x+1>` (`$F4`), reopen `.asm.<x+1>`, and Python section-diff (`57/60` untouched sections).

```powershell
# Verify a part against original (.inf.1 diff + save + reopen)
python "<SKILL_DIR>/scripts/verify_sanitized_creo.py" `
  --orig "<src_part.prt.x>" --san "<out_part.prt.x>" --leak-tokens "oldname,oldhost,已重命名"

# Verify an assembly together with all companion sanitized .prt files
python "<SKILL_DIR>/scripts/verify_sanitized_creo.py" `
  --san "<out_dir>/top_asm.asm.4" --companion-dir "<out_dir>" --leak-tokens "已重命名"
```

## 5. Binary Format Reference

See [references/ugc_schema.md](./references/ugc_schema.md) when inspecting `ORDER_DEBUG`, `\xe0`/`\xf7` index remapping, `fix_rec_arr`, ND multi-byte integers, UTF-8 markers, or LZW flags.
