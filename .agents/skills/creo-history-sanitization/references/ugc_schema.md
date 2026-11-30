# Creo Parametric UGC Container & Audit History Schema Reference

Detailed binary layout and serialization invariants implemented in [creo_sanitize_history.py](../scripts/creo_sanitize_history.py) and [batch_sanitize_timeline.py](../scripts/batch_sanitize_timeline.py).

## 1. UGC Container & Header Layout

1. **Header (`#-END_OF_UGC_HEADER\n`)**:
   - Fixed-width space-padded ASCII lines ending in `\`.
   - **Line 0**: ends with an 8-hex-digit `base` offset equal to `len(header_bytes)` (byte offset immediately after `#-END_OF_UGC_HEADER\n`).
   - **`#- UOBJ_ID <time> <random_num> <hostid>`**:
     - **Critical invariant**: Word 2 `random_num` (`orig_hdr_uobj[1]`) **must stay identical** to the input file; replacing it causes `ORDER_DEBUG` during Creo load.
     - Word 1 (`time`) and Word 3 (`hostid`, negative signed 32-bit CRC32-derived `-(crc & 0x7FFFFFFF)`) can be safely updated (`--rebuild-template` aligns `time` with `copy_ts`).
   - **`#- CMNM <3-hex-len><name_lower>.<ext>`** (present when Common Name is tracked):
     - Prefix is 3 lowercase hex digits giving the **UTF-8 byte length** of `<name_lower>.<ext>`, padded with spaces before `\` to preserve original header line width.

2. **TOC Blocks & Section Framing**:
   - `#UGC_TOC` blocks (`Block 0` + optional chained `Block 1` via `NEXT_TOC_ENTRY`).
   - Record format: `{name} {rel_off:x} {slen:x} {ulen:x} {f1} {f2} {c1} {chk1:04x} {chk2:04x}`, right-padded with `#` to original width (`81` bytes incl. `\n`).
   - Each section sits at `base + rel_off` as `#{name}\n` + `body` + `#\n`, with `slen = len("#{name}\n" + body)`.
   - **Fletcher-16 `calc_chk(body)`** (over `body` only): `r1 = (r1 + b) & 0xFFFF`, `r2 = (r2 + r1) & 0xFFFF`.
   - Container terminates with `#END_OF_UGC\n`.

## 2. Unix `compress` (LZW) Compression

- TOC entries with `c1 != "-1"` and `f2 != "c"` store `\x1f\x9d` LZW payloads.
- Creo-compatible output uses `maxbits=16, block_mode=False` (`flags = 0x10`), aligning the bit buffer when bit width bumps (`9..16`) and updating TOC `ulen` to `len(decompressed_bytes)`.

## 3. Creo ND Integer & UTF-8 String Encoding

1. **ND Integers (`parse_nd_val` / `encode_nd_int`)**:
   - `0 <= v < 0x80` -> 1B: `v`
   - `0x80 <= v <= 0x3FFF` -> 2B: `0x80 | (v >> 8), v & 0xFF`
   - `0x4000 <= v <= 0x1FFFFF` -> **3B**: `0xC0 | (v >> 16), (v >> 8) & 0xFF, v & 0xFF` (required for high revisions / record counts)
   - `>= 0x200000` -> 5B: `0xEB` + 4B big-endian uint
   - `0xEA` -> 2B big-endian uint on read
   - `v < 0` -> `0xF5` + `encode_nd_int(-v)` (special sentinel `-0x80000000` -> `\xf5\xeb\x80\x00\x00\x00`)
   - `None` -> `\xF6`
2. **ND Strings (`encode_nd_str` / `decode_nd_str`)**:
   - Non-ASCII UTF-8 strings (containing any byte `>= 0x80`, such as localized `"主机名:'...'"` comments or CJK model names) require a leading `\xE8` byte inside ND streams.

## 4. Modified Metadata / Audit Sections

All remaining ~50 geometry, B-rep, feature, and persistence sections (`SolidPersistTable`, etc.) remain **byte-for-byte untouched**:

1. **`ND:0:Model_L05_PX:1`** (`PSB_Tokens`, LZW): updates `Name`, `MODELED_BY`, optional `RevNum`, and `VerKey` `(time, random_num, hostid)`.
2. **`BasicData`**: updates `\xe0\nmodel_name\x00\xf1<NEW_UPPER>\x00` (skip if name is unchanged).
3. **`MdlRefInfo`**: updates `\xe0\x01object_type\x00[\x01\x02]\xe0\nname\x00` and `top_to_part_models` target name (skip if name is unchanged).
4. **`MdlStatus`** (`Sld_MdlStatus`):
   - Action codes: `10105` (`\xa7\x79`, `MdlCopied`), `10100` (`\xa7\x74`, `MdlStored`), `5045` (`\x93\xb5`, `RenameData`).
   - UTC C `struct tm` encoding (`tm_mon` in `0..11`, `tm_year = year - 1900`).
   - Canonical `.prt` template prefix `_TMPL_MS_ITEMS_0_7` contains `8` `rec_arr` items representing 5 visible rows (`MMNS_PART_SOLID_ABS.PRT` by `PTC` + `KJAGTAP` rev `114/115`), followed by `1` `MdlCopied` + `x` `MdlStored` (`total_recs = 9 + x`, `elder_rev_back_idx = total_recs`, `mtrack_sess_start_rec = total_recs - 1`).
5. **`ND:0:PDMTrail_L03:1`** (`PSB_Tokens`, LZW): `type_har` repeats `QMOMOFCOFOFOIOIOIOFOFC` for `4 + 1 + x` records (`Action=1007` copy, `Action=1000` save, `Action=1006` rename), ending with `OwnerIdx` and `LastSaveIdx` (`-0x80000000`).

## 5. Advanced Invariants & Assembly (`.asm.*`) Rules

1. **1-Based `\xe0` Dictionary Slots & `\xf7` Polymorphic Tags**:
   - Every `\xe0 <kind> <name>\x00` descriptor in `MdlStatus` implicitly claims the next sequential 1-based tag (`1..N`).
   - Never delete an isolated record that *defines* `\xe0` schemas (such as a first-seen `typed_data(RenameData)`) in-place without shifting every later `\xf7<id>` reference.
   - Consecutive records with the same `typed_data(...)` subclass omit `\xf7<id>`; when `--rename-to-copy` replaces a `RenameData` (`\xf7E`) entry with `MdlCopied` (`typed_data(MdlStored)`), strip the now-redundant `\xf7M` prefix from the immediately following `MdlStored` record so serializer state stays consistent.
2. **`fix_rec_arr` Archival Ring**:
   - Models exceeding ~500 modification records roll early milestones (`PTC`, `KJAGTAP`, and initial `MdlRenamed`/`MdlCopied`) from the circular `rec_arr` into trailing `fix_rec_arr` (`{rec_ptr, rec_id}`). `--rename-to-copy` searches both `rec_arr` and `fix_rec_arr`; `--rebuild-template` cleanly resets both to a canonical flat `rec_arr`.
3. **Assembly (`.asm.*`) Differences**:
   - **Template baseline**: Assemblies use `_TMPL_ASM_ITEMS_0_7` (`MMNS_ASM_DESIGN_ABS.ASM`, `rev 125/126`, `_TMPL_ASM_CUR_UOBJ`) instead of `MMNS_PART_SOLID_ABS.PRT`, and must **not** mark `.prt` component names as leaks during verification.
   - **`ND:0:Model_L05_PX:1` transform arrays**: Assembly `int_har` contains component transformation arrays (`0xe4` / floating-point values) after `DbkeySize`. Parse scalar head entries (`Name`, `Type`, `RevNum`, `DbkeySize`) and update `VerKey` via exact `[vk_idx, vk_idx+1, time_idx]` byte-anchor matching without re-encoding matrix blocks.
   - **`MdlStatus` `model_items_data`**: Assemblies store component item descriptors in `model_items_data` between `db_type` and `cur_uiobj` (`\xf2\xe3\xf7 \xe3...`). Rebuilding `MdlStatus` drops intermediate feature `\xe0` definitions, so recompute the 1-based count of `\xe0[\x00-\x0a][A-Za-z0-9_():]+\x00` tokens before `u_item` inside `model_items_data` and remap its `\xf7<elem_tag>` references before `\xfb`/`\xe3`.
