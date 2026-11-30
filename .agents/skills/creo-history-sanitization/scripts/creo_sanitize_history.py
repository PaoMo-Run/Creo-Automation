#!/usr/bin/env python3
"""Sanitize Creo Parametric part (.prt.*) modification history and identifying metadata.

Removes historical model names, template origins, previous usernames, hostnames,
and timestamps from a Creo part container while preserving parametric features,
geometry, and all internal section framing and checksums. Updates history to a
clean single entry matching the current part name and local environment.
"""

from __future__ import annotations

import argparse
import calendar
import getpass
import re
import secrets
import socket
import sys
import time
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple


@dataclass
class TocEntry:
    name: str
    rel_off: int
    slen: int
    ulen: int
    f1: str
    f2: str
    c1: str
    chk1: int
    chk2: int
    line_width: int = 81


@dataclass
class TocBlock:
    header_line: str
    has_hash_bar: bool
    entries: List[TocEntry]
    bar_width: int = 81


@dataclass
class UgcFile:
    header_lines: List[str]
    banner: bytes
    toc_blocks: List[TocBlock]
    sections: Dict[str, bytes]


# ---------------------------------------------------------------------------
# Unix compress (LZW) codec matching Creo ND / persist compressed sections
# ---------------------------------------------------------------------------

def unlzw_unix(src: bytes) -> bytes:
    """Decompress a Unix `compress` (0x1f 0x9d) stream as written by Creo."""
    if len(src) < 3 or src[:2] != b"\x1f\x9d":
        raise ValueError("Not a Unix LZW stream")
    flags = src[2]
    maxbits = flags & 0x1F
    block_mode = bool(flags & 0x80)
    pos = 3
    n_bits = 9
    maxcode = (1 << n_bits) - 1
    free_ent = 257 if block_mode else 256
    tab = {i: bytes([i]) for i in range(256)}
    out = bytearray()
    oldcode: Optional[int] = None
    clear_flg = False

    while pos < len(src):
        buf = src[pos : pos + n_bits]
        pos += len(buf)
        num_codes = (len(buf) * 8) // n_bits
        bit_pos = 0
        for _ in range(num_codes):
            val = 0
            for b in range(n_bits):
                byte_idx = (bit_pos + b) >> 3
                bit_idx = (bit_pos + b) & 7
                val |= ((buf[byte_idx] >> bit_idx) & 1) << b
            bit_pos += n_bits
            code = val
            if block_mode and code == 256:
                tab = {i: bytes([i]) for i in range(256)}
                free_ent = 257
                clear_flg = True
                oldcode = None
                break
            if code in tab:
                entry = tab[code]
            elif code == free_ent and oldcode is not None:
                entry = tab[oldcode] + tab[oldcode][:1]
            else:
                raise ValueError(f"Bad LZW code {code}")
            out.extend(entry)
            if oldcode is not None and free_ent <= (1 << maxbits) - 1:
                tab[free_ent] = tab[oldcode] + entry[:1]
                free_ent += 1
            oldcode = code
            if free_ent > maxcode and n_bits < maxbits:
                n_bits += 1
                maxcode = (1 << n_bits) - 1
                break
        if clear_flg:
            n_bits = 9
            maxcode = (1 << n_bits) - 1
            clear_flg = False
    return bytes(out)


def lzw_unix(raw: bytes, maxbits: int = 16, block_mode: bool = False) -> bytes:
    """Compress bytes into Creo-compatible Unix `compress` (0x1f 0x9d) stream."""
    flags = (0x80 if block_mode else 0x00) | maxbits
    out = bytearray([0x1F, 0x9D, flags])
    n_bits = 9
    maxcode = (1 << n_bits) - 1
    free_ent = 257 if block_mode else 256
    max_dict = (1 << maxbits) - 1

    buf = bytearray()
    bit_pos = 0

    def flush_buf(pad_to_nbits: bool = False) -> None:
        nonlocal buf, bit_pos
        if bit_pos > 0:
            nbytes = n_bits if pad_to_nbits else (bit_pos + 7) // 8
            while len(buf) < nbytes:
                buf.append(0)
            out.extend(buf[:nbytes])
            buf = bytearray()
            bit_pos = 0

    def emit(code: int) -> None:
        nonlocal bit_pos
        need = bit_pos + n_bits
        while len(buf) * 8 < need:
            buf.append(0)
        for b in range(n_bits):
            if (code >> b) & 1:
                idx = bit_pos + b
                buf[idx >> 3] |= 1 << (idx & 7)
        bit_pos += n_bits
        if bit_pos == n_bits * 8:
            flush_buf(False)

    if not raw:
        return bytes(out)

    tab: Dict[Tuple[int, int], int] = {}
    ent = raw[0]
    for byte in raw[1:]:
        key = (ent, byte)
        if key in tab:
            ent = tab[key]
        else:
            emit(ent)
            if free_ent > maxcode and n_bits < maxbits:
                flush_buf(True)
                n_bits += 1
                maxcode = (1 << n_bits) - 1
            if free_ent <= max_dict:
                tab[key] = free_ent
                free_ent += 1
            ent = byte
    emit(ent)
    flush_buf(False)
    return bytes(out)


# ---------------------------------------------------------------------------
# UGC container parser, checksum calculator, and serializer
# ---------------------------------------------------------------------------

def calc_chk(body: bytes) -> Tuple[int, int]:
    """Compute Creo UGC Fletcher-like 16-bit checksum pair on a section body."""
    r1 = 0
    r2 = 0
    for b in body:
        r1 = (r1 + b) & 0xFFFF
        r2 = (r2 + r1) & 0xFFFF
    return r1, r2


def parse_ugc(data: bytes) -> UgcFile:
    """Parse a Creo Parametric UGC part container into header, TOCs, and sections."""
    marker = b"#-END_OF_UGC_HEADER\n"
    hdr_end = data.find(marker)
    if hdr_end < 0:
        raise ValueError("Missing #-END_OF_UGC_HEADER marker")
    base = hdr_end + len(marker)
    header_lines = data[:base].decode("ascii").splitlines()
    first_tokens = header_lines[0].split()
    declared_base = int(first_tokens[-2], 16)
    if declared_base != base:
        raise ValueError(f"Header base mismatch: {declared_base:#x} vs {base:#x}")

    toc_matches = list(re.finditer(rb"#UGC_TOC[^\n]*\n", data))
    if not toc_matches:
        raise ValueError("No #UGC_TOC blocks found")

    first_toc_start = toc_matches[0].start()
    banner = data[base:first_toc_start]

    toc_blocks: List[TocBlock] = []
    sections: Dict[str, bytes] = {}

    for m in toc_matches:
        toc_hdr = m.group(0)[:-1].decode("ascii")
        pos = m.end()
        entries: List[TocEntry] = []
        has_bar = False
        bar_width = 81
        while pos < len(data):
            nl = data.find(b"\n", pos)
            if nl < 0:
                break
            raw_line = data[pos : nl + 1]
            line = raw_line[:-1].decode("ascii")
            pos = nl + 1
            if line.startswith("#"):
                if set(line) == {"#"}:
                    has_bar = True
                    bar_width = len(raw_line)
                break
            toks = line.rstrip("#").split()
            entry = TocEntry(
                name=toks[0],
                rel_off=int(toks[1], 16),
                slen=int(toks[2], 16),
                ulen=int(toks[3], 16),
                f1=toks[4],
                f2=toks[5],
                c1=toks[6],
                chk1=int(toks[7], 16),
                chk2=int(toks[8], 16),
                line_width=len(raw_line),
            )
            entries.append(entry)
            if entry.name != "NEXT_TOC_ENTRY":
                sec_start = base + entry.rel_off
                sec_raw = data[sec_start : sec_start + entry.slen]
                sec_hdr_end = sec_raw.find(b"\n")
                if sec_hdr_end < 0:
                    raise ValueError(f"Malformed section header for {entry.name}")
                sections[entry.name] = sec_raw[sec_hdr_end + 1 :]
        toc_blocks.append(
            TocBlock(
                header_line=toc_hdr,
                has_hash_bar=has_bar,
                entries=entries,
                bar_width=bar_width,
            )
        )

    return UgcFile(
        header_lines=header_lines,
        banner=banner,
        toc_blocks=toc_blocks,
        sections=sections,
    )


def format_toc_line(text: str, width: int = 81) -> bytes:
    """Format a TOC line padded with '#' to `width - 1` chars + newline."""
    target = width - 1
    if len(text) > target:
        raise ValueError(f"TOC line exceeds {target} chars: {text}")
    return (text + "#" * (target - len(text)) + "\n").encode("ascii")


def build_ugc(
    ugc: UgcFile,
    uobj_time: int,
    uobj_rand: int,
    uobj_hostid: int,
    cmnm_name_lower: str,
    uncompressed_lens: Optional[Dict[str, int]] = None,
    model_ext: str = "prt",
) -> bytes:
    """Serialize header, section payloads, and multi-block TOC back to a UGC file."""
    uncompressed_lens = uncompressed_lens or {}

    cmnm_filename = f"{cmnm_name_lower}.{model_ext}"
    cmnm_val = f"{len(cmnm_filename.encode('utf-8')):03x}{cmnm_filename}"

    # Rebuild fixed-width #- header lines
    rebuilt_hdr: List[str] = []
    for line in ugc.header_lines:
        if line.startswith("#- UOBJ_ID "):
            payload = f"#- UOBJ_ID {uobj_time} {uobj_rand} {uobj_hostid}"
            rebuilt_hdr.append(payload.ljust(len(line) - 1) + "\\")
        elif line.startswith("#- CMNM "):
            payload = f"#- CMNM {cmnm_val}"
            rebuilt_hdr.append(payload.ljust(len(line) - 1) + "\\")
        else:
            rebuilt_hdr.append(line)

    # First compute exact base offset (and update header line 0 hex base if needed)
    hdr_bytes = ("\n".join(rebuilt_hdr) + "\n").encode("ascii")
    base = len(hdr_bytes)
    hdr0_parts = rebuilt_hdr[0].split()
    hdr0_parts[-2] = f"{base:08x}"
    # Preserve spacing in line 0
    rebuilt_hdr[0] = re.sub(
        r"[0-9a-fA-F]{8}(\s+\\)$",
        lambda m: f"{base:08x}{m.group(1)}",
        rebuilt_hdr[0],
    )
    hdr_bytes = ("\n".join(rebuilt_hdr) + "\n").encode("ascii")
    base = len(hdr_bytes)

    out = bytearray(hdr_bytes)
    out.extend(ugc.banner)

    # Layout Strategy:
    # Block 0 TOC sits at current position; its size is deterministic.
    # All sections across blocks sit sequentially right after Block 0 TOC, each followed by b"#\n".
    # Any chained TOC Block 1+ sits immediately after the last section (with its Next offset stored in Block 0's NEXT_TOC_ENTRY).
    b0 = ugc.toc_blocks[0]
    b0_start_rel = len(out) - base
    b0_len = len(b0.header_line.encode("ascii")) + 1 + sum(e.line_width for e in b0.entries)
    if b0.has_hash_bar:
        b0_len += b0.bar_width

    # Reserve Block 0 bytes cleanly
    b0_offset = len(out)
    out.extend(b"\x00" * b0_len)

    # Write all sections in original TOC order
    section_records: Dict[str, Tuple[int, int, int, int, int]] = {}
    for tb in ugc.toc_blocks:
        for entry in tb.entries:
            if entry.name == "NEXT_TOC_ENTRY":
                continue
            body = ugc.sections[entry.name]
            sec_rel = len(out) - base
            sec_hdr = f"#{entry.name}\n".encode("ascii")
            sec_blob = sec_hdr + body
            chk1, chk2 = calc_chk(body)
            slen = len(sec_blob)
            ulen = uncompressed_lens.get(entry.name, entry.ulen)
            if entry.c1 == "-1":
                ulen = len(body)
            section_records[entry.name] = (sec_rel, chk1, chk2, slen, ulen)
            out.extend(sec_blob)
            out.extend(b"#\n")

    # Write chained TOC block(s) (usually Block 1)
    next_toc_info: Dict[int, Tuple[int, int]] = {}
    for b_idx in range(1, len(ugc.toc_blocks)):
        tb = ugc.toc_blocks[b_idx]
        tb_rel = len(out) - base
        tb_buf = bytearray()
        tb_buf.extend((tb.header_line + "\n").encode("ascii"))
        for entry in tb.entries:
            if entry.name == "NEXT_TOC_ENTRY":
                raise ValueError("Chained NEXT_TOC_ENTRY beyond block 1 not expected here")
            sec_rel, chk1, chk2, slen, ulen = section_records[entry.name]
            line_txt = (
                f"{entry.name} {sec_rel:x} {slen:x} {ulen:x} "
                f"{entry.f1} {entry.f2} {entry.c1} {chk1:04x} {chk2:04x}"
            )
            tb_buf.extend(format_toc_line(line_txt, entry.line_width))
        if tb.has_hash_bar:
            tb_buf.extend((("#" * (tb.bar_width - 1)) + "\n").encode("ascii"))
        next_toc_info[b_idx] = (tb_rel, len(tb_buf))
        out.extend(tb_buf)

    out.extend(b"#END_OF_UGC\n")

    # Fill Block 0 TOC back in place
    b0_buf = bytearray()
    b0_buf.extend((b0.header_line + "\n").encode("ascii"))
    for entry in b0.entries:
        if entry.name == "NEXT_TOC_ENTRY":
            next_rel, next_len = next_toc_info[1]
            line_txt = (
                f"NEXT_TOC_ENTRY {next_rel:x} {next_len:x} 0 "
                f"{entry.f1} {entry.f2} {entry.c1} 0000 0000"
            )
            b0_buf.extend(format_toc_line(line_txt, entry.line_width))
        else:
            sec_rel, chk1, chk2, slen, ulen = section_records[entry.name]
            line_txt = (
                f"{entry.name} {sec_rel:x} {slen:x} {ulen:x} "
                f"{entry.f1} {entry.f2} {entry.c1} {chk1:04x} {chk2:04x}"
            )
            b0_buf.extend(format_toc_line(line_txt, entry.line_width))
    if b0.has_hash_bar:
        b0_buf.extend((("#" * (b0.bar_width - 1)) + "\n").encode("ascii"))

    if len(b0_buf) != b0_len:
        raise AssertionError(f"Block 0 length mismatch: {len(b0_buf)} vs {b0_len}")
    out[b0_offset : b0_offset + b0_len] = b0_buf
    return bytes(out)


# ---------------------------------------------------------------------------
# Creo ND binary scalar/string helpers
# ---------------------------------------------------------------------------

def parse_nd_val(buf: bytes, pos: int) -> Tuple[Optional[int], int]:
    """Decode one Creo ND integer/null token at `buf[pos]`."""
    c = buf[pos]
    if c < 0x80:
        return c, pos + 1
    if 0x80 <= c <= 0xBF:
        return ((c - 0x80) << 8) | buf[pos + 1], pos + 2
    if 0xC0 <= c <= 0xDF:
        return ((c - 0xC0) << 16) | (buf[pos + 1] << 8) | buf[pos + 2], pos + 3
    if c == 0xEA:
        return int.from_bytes(buf[pos + 1 : pos + 3], "big"), pos + 3
    if c == 0xEB:
        return int.from_bytes(buf[pos + 1 : pos + 5], "big"), pos + 5
    if c == 0xF5:
        v, npos = parse_nd_val(buf, pos + 1)
        assert v is not None
        return -v, npos
    if c == 0xF6:
        return None, pos + 1
    raise ValueError(f"Unsupported ND token {c:#x} at {pos:#x}")


def encode_nd_int(v: Optional[int]) -> bytes:
    """Encode an integer or None (0xf6) using Creo's ND compact int format."""
    if v is None:
        return b"\xf6"
    if v < 0:
        if v == -0x80000000:
            return b"\xf5\xeb\x80\x00\x00\x00"
        return b"\xf5" + encode_nd_int(-v)
    if v < 0x80:
        return bytes([v])
    if v <= 0x3FFF:
        return bytes([0x80 | (v >> 8), v & 0xFF])
    if v <= 0x1FFFFF:
        return bytes([0xC0 | (v >> 16), (v >> 8) & 0xFF, v & 0xFF])
    return b"\xeb" + v.to_bytes(4, "big")


def encode_nd_str(s: str) -> bytes:
    """Encode string with Creo UTF-8 marker 0xe8 if non-ASCII, without null."""
    b = s.encode("utf-8")
    if any(byte >= 0x80 for byte in b):
        return b"\xe8" + b
    return b


def decode_nd_str(raw: bytes) -> str:
    """Decode a Creo ND string payload (stripping leading 0xe8 marker if present)."""
    if raw.startswith(b"\xe8"):
        return raw[1:].decode("utf-8", errors="replace")
    return raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Section-specific sanitizers
# ---------------------------------------------------------------------------

def _parse_model_l05_strs(dec: bytes) -> Tuple[int, int, int, List[bytes], int]:
    """Parse `int_har` header location and full `string_xar` table from `ND:0:Model_L05_PX:1`."""
    ii = dec.index(b"\xe0\x01int_har\x00")
    ilen_pos = ii + len(b"\xe0\x01int_har\x00")
    assert dec[ilen_pos] == 0xF8
    ilen, ipos = parse_nd_val(dec, ilen_pos + 1)
    assert ilen is not None

    ist = dec.index(b"\xe0\x03string_xar\x00")
    slen_pos = ist + len(b"\xe0\x03string_xar\x00")
    assert dec[slen_pos] == 0xF8
    slen, spos = parse_nd_val(dec, slen_pos + 1)
    assert slen is not None
    strs: List[bytes] = []
    cur_s = spos
    for _ in range(slen):
        nul = dec.index(b"\x00", cur_s)
        strs.append(dec[cur_s:nul])
        cur_s = nul + 1
    return ilen_pos, ilen, ipos, strs, cur_s


def _patch_verkey_bytes(
    int_blob: bytes,
    vk_idx: int,
    time_idx: int,
    rand_idx: int,
    host_idx: int,
    uobj_time: int,
    uobj_rand: int,
    uobj_hostid: int,
) -> bytes:
    """Patch `VerKey` `(time, random_num, hostid)` directly inside an `int_har` raw byte slice."""
    pat = (
        re.escape(encode_nd_int(vk_idx) + encode_nd_int(vk_idx + 1) + encode_nd_int(time_idx))
        + rb"(.{1,6}?)"
        + re.escape(encode_nd_int(rand_idx))
        + rb"(.{1,6}?)"
        + re.escape(encode_nd_int(host_idx))
        + rb"(.{1,6}?)"
        + re.escape(encode_nd_int(host_idx + 1))
    )
    matches = list(re.finditer(pat, int_blob, re.DOTALL))
    if len(matches) != 1:
        raise ValueError(f"Expected 1 VerKey block in int_har, found {len(matches)}")
    m = matches[0]
    repl = (
        encode_nd_int(vk_idx)
        + encode_nd_int(vk_idx + 1)
        + encode_nd_int(time_idx)
        + encode_nd_int(uobj_time)
        + encode_nd_int(rand_idx)
        + encode_nd_int(uobj_rand)
        + encode_nd_int(host_idx)
        + encode_nd_int(uobj_hostid)
        + encode_nd_int(host_idx + 1)
    )
    return int_blob[: m.start()] + repl + int_blob[m.end() :]


def sanitize_model_l05(
    dec: bytes,
    new_name_lower: str,
    new_rev: Optional[str],
    uobj_time: int,
    uobj_rand: int,
    uobj_hostid: int,
) -> Tuple[bytes, str, int]:
    """Update Name, MODELED_BY, PTC_COMMON_NAME, optional RevNum, and VerKey in ND:0:Model_L05_PX:1.

    Returns (updated_decompressed_bytes, detected_old_name_lower, dbkey_size).
    """
    ii = dec.index(b"\xe0\x01int_har\x00")
    ilen_pos = ii + len(b"\xe0\x01int_har\x00")
    assert dec[ilen_pos] == 0xF8
    ilen, ipos = parse_nd_val(dec, ilen_pos + 1)
    assert ilen is not None

    ist = dec.index(b"\xe0\x03string_xar\x00")
    slen_pos = ist + len(b"\xe0\x03string_xar\x00")
    assert dec[slen_pos] == 0xF8
    slen, spos = parse_nd_val(dec, slen_pos + 1)
    assert slen is not None
    strs: List[bytes] = []
    cur_s = spos
    for _ in range(slen):
        nul = dec.index(b"\x00", cur_s)
        strs.append(dec[cur_s:nul])
        cur_s = nul + 1
    strs_end = cur_s

    str_to_idx = {s: idx for idx, s in enumerate(strs)}
    name_label_idx = str_to_idx[b"Name"]
    type_label_idx = str_to_idx[b"Type"]
    revnum_label_idx = str_to_idx[b"RevNum"]
    dbkey_label_idx = str_to_idx[b"DbkeySize"]
    verkey_idx = str_to_idx[b"VerKey"]
    time_label_idx = str_to_idx[b"time"]
    rand_label_idx = str_to_idx[b"random_num"]
    host_label_idx = str_to_idx[b"hostid"]

    # Try full parse (standard for .prt); fall back to head parse + raw VerKey patch for .asm arrays
    ints: List[Optional[int]] = []
    cur = ipos
    full_parse_ok = True
    for _ in range(ilen):
        try:
            val, cur = parse_nd_val(dec, cur)
            ints.append(val)
        except ValueError:
            full_parse_ok = False
            break
    ints_end = cur if full_parse_ok else ist

    old_name_str_idx = ints[ints.index(name_label_idx) + 1]
    assert old_name_str_idx is not None
    old_name = decode_nd_str(strs[old_name_str_idx])
    type_str_idx = ints[ints.index(type_label_idx) + 1]
    mdl_ext = decode_nd_str(strs[type_str_idx]).lower() if type_str_idx is not None else "prt"
    if mdl_ext not in ("prt", "asm"):
        mdl_ext = "prt"

    dbkey_pos = ints.index(dbkey_label_idx) + 1
    dbkey_size = ints[dbkey_pos] or 0

    if full_parse_ok:
        if new_rev is not None:
            rev_pos = ints.index(revnum_label_idx) + 1
            ints[rev_pos] = int(new_rev) if new_rev.isdigit() else 1

        vk_pos = ints.index(verkey_idx)
        for k in range(vk_pos, len(ints) - 1):
            if ints[k] == time_label_idx:
                ints[k + 1] = uobj_time
            elif ints[k] == rand_label_idx:
                ints[k + 1] = uobj_rand
            elif ints[k] == host_label_idx:
                ints[k + 1] = uobj_hostid
        new_ints_blob = b"\xf8" + encode_nd_int(len(ints)) + b"".join(encode_nd_int(v) for v in ints)
    else:
        int_slice_body = dec[ipos:ist]
        if new_rev is not None:
            rev_tok = encode_nd_int(ints[ints.index(revnum_label_idx) + 1])
            new_rev_val = int(new_rev) if new_rev.isdigit() else 1
            head_prefix = b"".join(encode_nd_int(v) for v in ints[: ints.index(revnum_label_idx) + 1])
            pat_rev = re.escape(head_prefix) + re.escape(rev_tok)
            if not re.match(pat_rev, int_slice_body):
                raise ValueError("Unable to patch RevNum in partial int_har parse")
            int_slice_body = head_prefix + encode_nd_int(new_rev_val) + int_slice_body[len(head_prefix) + len(rev_tok) :]
        patched_body = _patch_verkey_bytes(
            int_slice_body, verkey_idx, time_label_idx, rand_label_idx, host_label_idx, uobj_time, uobj_rand, uobj_hostid
        )
        new_ints_blob = dec[ilen_pos:ipos] + patched_body

    # Update strings: Name, MODELED_BY (<old>.<ext>), and any exact match of old_name
    strs[old_name_str_idx] = encode_nd_str(new_name_lower)
    old_mdl_lower = f"{old_name}.{mdl_ext}".lower().encode("utf-8")
    new_mdl_bytes = encode_nd_str(f"{new_name_lower}.{mdl_ext}")
    for idx, raw_s in enumerate(strs):
        if idx == old_name_str_idx:
            continue
        low_s = raw_s.lower()
        if low_s == old_mdl_lower:
            strs[idx] = new_mdl_bytes
        elif idx > 0 and strs[idx - 1] == b"MODELED_BY" and decode_nd_str(raw_s).lower().endswith(f".{mdl_ext}"):
            strs[idx] = new_mdl_bytes
        elif low_s == old_name.lower().encode("utf-8"):
            strs[idx] = encode_nd_str(new_name_lower)

    new_strs_blob = b"\xf8" + encode_nd_int(len(strs)) + b"".join(s + b"\x00" for s in strs)

    rebuilt = (
        dec[:ilen_pos]
        + new_ints_blob
        + dec[ints_end:slen_pos]
        + new_strs_blob
        + dec[strs_end:]
    )
    return rebuilt, old_name, dbkey_size


def _map_epoch(
    orig_t: int,
    orig_start: int,
    orig_end: int,
    target_end: int,
    max_preservable_span: int = 6 * 3600,
    fallback_compressed_span: int = 3600,
) -> int:
    """Shift or compress post-template timestamps so they end at `target_end` in local time."""
    if orig_end <= orig_start:
        return target_end
    clamped = min(max(orig_t, orig_start), orig_end)
    orig_span = orig_end - orig_start
    if orig_span <= max_preservable_span:
        return target_end - (orig_end - clamped)
    ratio = (orig_end - clamped) / orig_span
    return target_end - round(ratio * fallback_compressed_span)


def _decode_utc_tm(vals: List[Optional[int]]) -> Optional[int]:
    """Convert `[sec, min, hour, mday, mon_0, year_since_1900]` into Unix epoch if valid."""
    if len(vals) != 6 or any(v is None for v in vals):
        return None
    sec, mn, hr, md, mo, yr = (int(v) for v in vals)  # type: ignore[arg-type]
    if not (0 <= sec <= 60 and 0 <= mn <= 59 and 0 <= hr <= 23 and 1 <= md <= 31 and 0 <= mo <= 11 and 90 <= yr <= 250):
        return None
    try:
        return int(calendar.timegm((yr + 1900, mo + 1, md, hr, mn, sec, 0, 0, 0)))
    except (OverflowError, ValueError):
        return None


def _encode_utc_tm(epoch_time: int) -> bytes:
    """Encode Unix epoch as 6 Creo ND UTC `tm_*` integers."""
    utc = time.gmtime(epoch_time)
    return b"".join(
        encode_nd_int(v)
        for v in (utc.tm_sec, utc.tm_min, utc.tm_hour, utc.tm_mday, utc.tm_mon - 1, utc.tm_year - 1900)
    )


def _read_nul_str(buf: bytes, pos: int) -> Tuple[bytes, int]:
    nul = buf.index(b"\x00", pos)
    return buf[pos:nul], nul + 1


def _parse_mdl_action_record(buf: bytes, start: int) -> Optional[dict]:
    """Parse an in-place MdlCopied (0xa7 0x79) or MdlStored (0xa7 0x74) record in `rec_arr`."""
    if buf[start : start + 3] not in (b"\xe3\xa7y", b"\xe3\xa7t"):
        return None
    # Locate `<user_name>\x00\xe2<6 tm_ints>` within the fixed short header of the record
    scan_limit = min(len(buf), start + 160)
    pos = start + 3
    found_user = None
    while pos < scan_limit:
        idx = buf.find(b"\x00\xe2", pos, scan_limit)
        if idx < 0:
            break
        u_start = idx - 1
        while u_start > start + 3 and buf[u_start - 1] not in (0x00, 0xE1, 0xF6, 0xF1):
            u_start -= 1
        tm_pos = idx + 2
        try:
            vals: List[Optional[int]] = []
            p = tm_pos
            for _ in range(6):
                v, p = parse_nd_val(buf, p)
                vals.append(v)
            epoch = _decode_utc_tm(vals)
            if epoch is not None and idx > u_start:
                found_user = (u_start, idx, p, epoch)
                break
        except ValueError:
            pass
        pos = idx + 1
    if found_user is None:
        return None

    u_start, u_end, after_tm, epoch = found_user
    p = after_tm
    typed_prefix = bytearray()
    if p < len(buf) and buf[p] == 0xF7:
        ref_id, p2 = parse_nd_val(buf, p + 1)
        typed_prefix.extend(buf[p:p2])
        p = p2
    if p >= len(buf) or buf[p] != 0xE3:
        return None
    typed_prefix.append(0xE3)
    p += 1

    rev_raw, p = _read_nul_str(buf, p)
    rel_raw, p = _read_nul_str(buf, p)
    comment_raw, p = _read_nul_str(buf, p)
    ver_raw, p = _read_nul_str(buf, p)
    if buf[p : p + 2] != b"\xe3\xe3":
        return None
    uobj_start = p
    p += 2
    uobj_vals: List[Optional[int]] = []
    for _ in range(4):
        v, p = parse_nd_val(buf, p)
        uobj_vals.append(v)
    uobj_end = p

    from_has_f1 = p < len(buf) and buf[p] == 0xF1
    if from_has_f1:
        p += 1
    from_raw, p = _read_nul_str(buf, p)
    to_raw, p = _read_nul_str(buf, p)

    return {
        "start": start,
        "action": buf[start : start + 3],
        "user_start": u_start,
        "user_end": u_end,
        "user_raw": buf[u_start:u_end],
        "epoch": epoch,
        "after_tm": after_tm,
        "typed_prefix": bytes(typed_prefix),
        "rev_raw": rev_raw,
        "rel_raw": rel_raw,
        "comment_raw": comment_raw,
        "ver_raw": ver_raw,
        "uobj_start": uobj_start,
        "uobj_end": uobj_end,
        "uobj_vals": uobj_vals,
        "from_has_f1": from_has_f1,
        "from_raw": from_raw,
        "to_raw": to_raw,
        "end": p,
    }


def sanitize_mdlstatus_inplace(
    ms: bytes,
    old_name: str,
    new_name_upper: str,
    user_upper: str,
    comment_text: str,
    target_ts: int,
    rec_uobj: Tuple[int, int, int, int],
    cur_uobj: Tuple[int, int, int, int],
    proe_version: Optional[str] = None,
) -> Tuple[bytes, int, int, str, set]:
    """Update only post-template MdlStatus entries in-place, keeping template history intact.

    Returns (updated_mdlstatus, orig_start_epoch, orig_end_epoch, template_mdl_name, old_sensitive_tokens).
    """
    actions: List[dict] = []
    for sig in (b"\xe3\xa7y", b"\xe3\xa7t"):
        p = 0
        while True:
            idx = ms.find(sig, p)
            if idx < 0:
                break
            parsed = _parse_mdl_action_record(ms, idx)
            if parsed is not None:
                actions.append(parsed)
                p = parsed["end"]
            else:
                p = idx + 1
    actions.sort(key=lambda a: a["start"])
    if not actions:
        raise ValueError("No MdlStored/MdlCopied records parsed in MdlStatus")

    old_prt_upper = f"{old_name}.PRT".upper()
    # Identify the template boundary: first MdlCopied creating `old_name.PRT` (or first MdlCopied)
    boundary = next(
        (a for a in actions if a["action"] == b"\xe3\xa7y" and decode_nd_str(a["to_raw"]).upper() == old_prt_upper),
        None,
    )
    if boundary is None:
        boundary = next((a for a in actions if a["action"] == b"\xe3\xa7y"), None)
    if boundary is not None:
        cut_pos = boundary["start"]
        tmpl_mdl_name = decode_nd_str(boundary["from_raw"]).upper()
    else:
        # No template MdlCopied found: keep initial template actions if any differ from old_name
        first_own = next(
            (a for a in actions if decode_nd_str(a["to_raw"]).upper() == old_prt_upper),
            actions[0],
        )
        cut_pos = first_own["start"]
        tmpl_mdl_name = ""

    post_actions = [a for a in actions if a["start"] >= cut_pos]
    orig_start = min(a["epoch"] for a in post_actions)
    orig_end = max(a["epoch"] for a in post_actions)

    old_tokens = {old_name.lower()}
    known_users = set()
    for a in post_actions:
        u_str = decode_nd_str(a["user_raw"]).strip()
        if u_str:
            known_users.add(a["user_raw"])
            old_tokens.add(u_str.lower())
        c_str = decode_nd_str(a["comment_raw"])
        m_host = re.search(r"'([^']+)'", c_str)
        if m_host:
            old_tokens.add(m_host.group(1).lower())
        for mdl_raw in (a["from_raw"], a["to_raw"]):
            m_name = decode_nd_str(mdl_raw)
            if m_name and m_name.upper() != tmpl_mdl_name:
                old_tokens.add(re.sub(r"\.prt$", "", m_name, flags=re.I).lower())

    tail_meta_pos = ms.index(b"\xe0\x01start_idx\x00", cut_pos)
    middle = ms[cut_pos:tail_meta_pos]

    new_user_b = encode_nd_str(user_upper)
    new_comment_b = encode_nd_str(comment_text)
    new_prt_b = encode_nd_str(f"{new_name_upper}.PRT")
    action_by_rel_start = {a["start"] - cut_pos: a for a in post_actions}

    out = bytearray(ms[:cut_pos])
    cur = 0
    while cur < len(middle):
        act = action_by_rel_start.get(cur)
        if act is not None:
            rel_u_start = act["user_start"] - cut_pos
            out.extend(middle[cur:rel_u_start])
            out.extend(new_user_b + b"\x00\xe2")
            mapped_t = _map_epoch(act["epoch"], orig_start, orig_end, target_ts)
            out.extend(_encode_utc_tm(mapped_t))
            out.extend(act["typed_prefix"])
            out.extend(act["rev_raw"] + b"\x00")
            out.extend(act["rel_raw"] + b"\x00")
            out.extend(new_comment_b + b"\x00")
            ver_out = encode_nd_str(proe_version) if (proe_version and act["action"] == b"\xe3\xa7t") else act["ver_raw"]
            out.extend(ver_out + b"\x00")
            if act["action"] == b"\xe3\xa7t":
                rec_t, rec_rand, rec_host, rec_dbkey = rec_uobj
                out.extend(
                    b"\xe3\xe3"
                    + encode_nd_int(rec_t)
                    + encode_nd_int(rec_rand)
                    + encode_nd_int(rec_host)
                    + encode_nd_int(rec_dbkey)
                )
            else:
                out.extend(ms[act["uobj_start"] : act["uobj_end"]])
            if act["from_has_f1"]:
                out.append(0xF1)
            from_upper = decode_nd_str(act["from_raw"]).upper()
            out.extend((act["from_raw"] if from_upper == tmpl_mdl_name else new_prt_b) + b"\x00")
            out.extend(new_prt_b + b"\x00")
            cur = act["end"] - cut_pos
            continue

        # Check for intermediate feature record `<user_name>\x00\xe2<6 valid tm bytes>`
        if middle[cur] in (0xE1, 0xF6, 0x00) and cur + 1 < len(middle):
            nul = middle.find(b"\x00\xe2", cur + 1, min(len(middle), cur + 96))
            if nul > cur + 1:
                cand_user = middle[cur + 1 : nul]
                try:
                    vals: List[Optional[int]] = []
                    p_tm = nul + 2
                    for _ in range(6):
                        v, p_tm = parse_nd_val(middle, p_tm)
                        vals.append(v)
                    epoch = _decode_utc_tm(vals)
                except (ValueError, IndexError):
                    epoch = None
                if epoch is not None and (orig_start - 300 <= epoch <= orig_end + 300):
                    u_str = decode_nd_str(cand_user).strip()
                    if cand_user in known_users or (len(u_str) >= 2 and all(32 <= b < 127 for b in cand_user)):
                        if u_str:
                            old_tokens.add(u_str.lower())
                        out.append(middle[cur])
                        out.extend(new_user_b + b"\x00\xe2")
                        out.extend(_encode_utc_tm(_map_epoch(epoch, orig_start, orig_end, target_ts)))
                        cur = p_tm
                        continue

        out.append(middle[cur])
        cur += 1

    # Rewrite cur_uiobj in suffix cleanly while keeping start_idx / mtrack indices untouched
    suffix = ms[tail_meta_pos:]
    cu_marker = b"\xe0\x00cur_uiobj\x00\xf1\xe3\xf7 \xe3"
    cu_idx = suffix.index(cu_marker)
    p_cu = cu_idx + len(cu_marker)
    for _ in range(4):
        _, p_cu = parse_nd_val(suffix, p_cu)
    cur_t, cur_rand, cur_host, cur_dbkey = cur_uobj
    out.extend(suffix[: cu_idx + len(cu_marker)])
    out.extend(
        encode_nd_int(cur_t)
        + encode_nd_int(cur_rand)
        + encode_nd_int(cur_host)
        + encode_nd_int(cur_dbkey)
    )
    out.extend(suffix[p_cu:])
    return bytes(out), orig_start, orig_end, tmpl_mdl_name, old_tokens


def sanitize_pdmtrail_inplace(
    dec: bytes,
    orig_start: int,
    orig_end: int,
    target_ts: int,
    user_upper: str,
    comment_text: str,
    tmpl_mdl_name: str = "",
) -> Tuple[bytes, set]:
    """Update only post-template PDMTRecord entries inside ND:0:PDMTrail_L03:1."""
    ii = dec.index(b"\xe0\x01int_har\x00")
    ilen_pos = ii + len(b"\xe0\x01int_har\x00")
    assert dec[ilen_pos] == 0xF8
    ilen, ipos = parse_nd_val(dec, ilen_pos + 1)
    assert ilen is not None
    ints: List[Optional[int]] = []
    cur = ipos
    for _ in range(ilen):
        val, cur = parse_nd_val(dec, cur)
        ints.append(val)
    ints_end = cur

    ist = dec.index(b"\xe0\x03string_xar\x00")
    slen_pos = ist + len(b"\xe0\x03string_xar\x00")
    assert dec[slen_pos] == 0xF8
    slen, spos = parse_nd_val(dec, slen_pos + 1)
    assert slen is not None
    strs: List[bytes] = []
    cur_s = spos
    for _ in range(slen):
        nul = dec.index(b"\x00", cur_s)
        strs.append(dec[cur_s:nul])
        cur_s = nul + 1
    strs_end = cur_s

    str_to_idx = {s: idx for idx, s in enumerate(strs)}
    rec_cls_idx = str_to_idx[b"pdmtrail_proe_l03::PDMTRecord_ProE_L03"]
    time_k = str_to_idx[b"Time"]
    user_k = str_to_idx[b"UserName"]
    comm_k = str_to_idx[b"Comment"]
    act_k = str_to_idx[b"Action"]

    # Locate record boundaries (each PDMTRecord starts with `rec_cls_idx`)
    rec_starts = [i for i in range(3, len(ints)) if ints[i] == rec_cls_idx]
    recs_meta: List[Tuple[int, int, dict]] = []
    for idx_r, rs in enumerate(rec_starts):
        re_end = rec_starts[idx_r + 1] if idx_r + 1 < len(rec_starts) else len(ints)
        fields: Dict[str, int] = {}
        j = rs + 1
        while j + 1 < re_end:
            k = ints[j]
            if k in (time_k, user_k, comm_k, act_k):
                key_name = strs[k].decode("ascii")  # type: ignore[index]
                fields[key_name] = j + 1
                j += 2
            elif ints[j] in (str_to_idx.get(b"OwnerIdx"), str_to_idx.get(b"LastSaveIdx")):
                j += 2
            else:
                j += 1
        recs_meta.append((rs, re_end, fields))

    # Determine post-template boundary: first Action==1007 (MdlCopied) or timestamp >= orig_start - 5
    pdm_cut = next((i for i, (_, _, f) in enumerate(recs_meta) if f.get("Action") and ints[f["Action"]] == 1007), None)
    if pdm_cut is None:
        pdm_cut = next(
            (i for i, (_, _, f) in enumerate(recs_meta) if f.get("Time") and (ints[f["Time"]] or 0) >= orig_start - 5),
            len(recs_meta) - 1,
        )

    tmpl_used_indices = {
        ints[f[key]]
        for _, _, f in recs_meta[:pdm_cut]
        for key in ("UserName", "Comment")
        if key in f and ints[f[key]] is not None
    }

    old_tokens = set()
    new_user_b = encode_nd_str(user_upper)
    new_comm_b = encode_nd_str(comment_text)
    fallback_user_idx: Optional[int] = None
    fallback_comm_idx: Optional[int] = None

    for _, _, f in recs_meta[pdm_cut:]:
        t_pos = f["Time"]
        old_t = ints[t_pos] or orig_end
        ints[t_pos] = _map_epoch(old_t, orig_start, orig_end, target_ts)

        u_pos = f["UserName"]
        old_u_idx = ints[u_pos]
        if old_u_idx is not None and 0 <= old_u_idx < len(strs):
            old_tokens.add(decode_nd_str(strs[old_u_idx]).lower())
            if old_u_idx not in tmpl_used_indices:
                strs[old_u_idx] = new_user_b
                if fallback_user_idx is None:
                    fallback_user_idx = old_u_idx
            else:
                if fallback_user_idx is None:
                    fallback_user_idx = len(strs)
                    strs.append(new_user_b)
                ints[u_pos] = fallback_user_idx

        c_pos = f["Comment"]
        old_c_idx = ints[c_pos]
        if old_c_idx is not None and 0 <= old_c_idx < len(strs):
            c_txt = decode_nd_str(strs[old_c_idx])
            m_host = re.search(r"'([^']+)'", c_txt)
            if m_host:
                old_tokens.add(m_host.group(1).lower())
            if old_c_idx not in tmpl_used_indices:
                strs[old_c_idx] = new_comm_b
                if fallback_comm_idx is None:
                    fallback_comm_idx = old_c_idx
            else:
                if fallback_comm_idx is None:
                    fallback_comm_idx = len(strs)
                    strs.append(new_comm_b)
                ints[c_pos] = fallback_comm_idx

    new_ints_blob = b"\xf8" + encode_nd_int(len(ints)) + b"".join(encode_nd_int(v) for v in ints)
    new_strs_blob = b"\xf8" + encode_nd_int(len(strs)) + b"".join(s + b"\x00" for s in strs)
    rebuilt = (
        dec[:ilen_pos]
        + new_ints_blob
        + dec[ints_end:slen_pos]
        + new_strs_blob
        + dec[strs_end:]
    )
    return rebuilt, old_tokens


def convert_mdlstatus_rename_to_copy(
    ms: bytes,
    target_name_upper: str,
    from_stem: Optional[str] = None,
    comment_text: Optional[str] = None,
    proe_version: Optional[str] = None,
    copy_rev: str = "115",
) -> Tuple[bytes, dict]:
    """Convert model-level MdlRenamed (`0x93 0xb5`, RenameData) in `MdlStatus` to `MdlCopied` (`0xa7 0x79`).

    Leaves all other MdlStatus records (saves, features, copies, templates, timestamps) untouched.
    """
    sig = b"\xe3\x93\xb5\xe2\x02\xf6\xf6\xf6 \x00\xe5\x01\xe1\xf6\xe1"
    matches: List[dict] = []
    pos = 0
    while True:
        idx = ms.find(sig, pos)
        if idx < 0:
            break
        p = idx + len(sig)
        try:
            user_raw, p = _read_nul_str(ms, p)
            if p >= len(ms) or ms[p] != 0xE2:
                pos = idx + 1
                continue
            p += 1
            vals: List[Optional[int]] = []
            for _ in range(6):
                v, p = parse_nd_val(ms, p)
                vals.append(v)
            epoch = _decode_utc_tm(vals)
            if epoch is None:
                pos = idx + 1
                continue
            # Expect cached polymorphic typed_data tag `0xf7 <id> 0xe3 0xe3 0x00 0x02 <from> \x00 \xe1 <to> \x00 <vis> \x00 \x00\xe2\x00`
            if ms[p : p + 1] != b"\xf7" or ms[p + 2 : p + 6] != b"\xe3\xe3\x00\x02":
                pos = idx + 1
                continue
            p_tag = p
            p += 6
            from_raw, p = _read_nul_str(ms, p)
            if ms[p : p + 1] != b"\xe1":
                pos = idx + 1
                continue
            p += 1
            to_raw, p = _read_nul_str(ms, p)
            vis_raw, p = _read_nul_str(ms, p)
            if ms[p : p + 3] != b"\x00\xe2\x00":
                pos = idx + 1
                continue
            end_pos = p + 3
            from_str = decode_nd_str(from_raw)
            to_str = decode_nd_str(to_raw)
            if from_stem and from_str.upper() != from_stem.upper():
                pos = idx + 1
                continue
            if to_str.upper() == target_name_upper:
                matches.append(
                    {
                        "start": idx,
                        "end": end_pos,
                        "user_raw": user_raw,
                        "tm_raw": ms[idx + len(sig) + len(user_raw) + 1 : p_tag],
                        "epoch": epoch,
                        "from_str": from_str,
                        "to_str": to_str,
                    }
                )
        except (ValueError, IndexError):
            pass
        pos = idx + 1

    if len(matches) != 1:
        raise ValueError(f"Expected 1 model rename record for {target_name_upper}, found {len(matches)}")

    rec = matches[0]
    from_mdl_upper = f"{rec['from_str'].upper()}.PRT"
    to_mdl_upper = f"{target_name_upper}.PRT"

    # Inspect adjacent MdlStored/MdlCopied records in MdlStatus so rev/comment/version/uobj match seamlessly
    adj_actions: List[dict] = []
    for act_sig in (b"\xe3\xa7y", b"\xe3\xa7t"):
        ap = 0
        while True:
            aidx = ms.find(act_sig, ap)
            if aidx < 0:
                break
            parsed = _parse_mdl_action_record(ms, aidx)
            if parsed is not None:
                adj_actions.append(parsed)
                ap = parsed["end"]
            else:
                ap = aidx + 1
    adj_actions.sort(key=lambda a: a["start"])

    prev_act = max((a for a in adj_actions if a["end"] <= rec["start"]), key=lambda a: a["start"], default=None)
    next_act = min((a for a in adj_actions if a["start"] >= rec["end"]), key=lambda a: a["start"], default=None)

    eff_rev = copy_rev
    if prev_act is not None and prev_act["rev_raw"]:
        eff_rev = decode_nd_str(prev_act["rev_raw"])

    eff_comment = comment_text
    if eff_comment is None and next_act is not None and next_act["comment_raw"]:
        eff_comment = decode_nd_str(next_act["comment_raw"])
    if eff_comment is None:
        eff_comment = f"主机名:'{socket.gethostname()}'"

    eff_ver = proe_version
    if eff_ver is None and next_act is not None and next_act["ver_raw"]:
        eff_ver = decode_nd_str(next_act["ver_raw"])
    if eff_ver is None:
        eff_ver = "Creo 8.0.0.0"

    if from_mdl_upper == "MMNS_PART_SOLID_ABS.PRT":
        copy_uobj: Tuple[int, int, int, int] = _TMPL_CUR_UOBJ
    elif next_act is not None and all(v is not None for v in next_act["uobj_vals"]):
        copy_uobj = tuple(int(v) for v in next_act["uobj_vals"])  # type: ignore[assignment]
    elif prev_act is not None and all(v is not None for v in prev_act["uobj_vals"]):
        copy_uobj = tuple(int(v) for v in prev_act["uobj_vals"])  # type: ignore[assignment]
    else:
        copy_uobj = _TMPL_CUR_UOBJ

    # Preceding action record uses typed_data(MdlStored), so omit redundant `0xf7 <id>` here
    replacement = b"".join(
        [
            b"\xe3\xa7y\xe2\xf6\xf6\xf6\xf6!\x02\x00\xe4\x01\xe1\xf6\xe1",
            rec["user_raw"] + b"\x00",
            rec["tm_raw"],
            b"\xe3",
            encode_nd_str(eff_rev) + b"\x00\x00",
            encode_nd_str(eff_comment) + b"\x00",
            encode_nd_str(eff_ver) + b"\x00",
            b"\xe3\xe3",
            encode_nd_int(copy_uobj[0]),
            encode_nd_int(copy_uobj[1]),
            encode_nd_int(copy_uobj[2]),
            encode_nd_int(copy_uobj[3]),
            encode_nd_str(from_mdl_upper) + b"\x00",
            encode_nd_str(to_mdl_upper) + b"\x00",
            b"\x00\xe2\x00",
        ]
    )

    out = bytearray(ms[: rec["start"]])
    out.extend(replacement)
    rest = ms[rec["end"] :]

    # If the immediately following record had `0xf7 <MdlStored_tag>` solely to switch back from RenameData,
    # remove those 2 bytes because the replaced record itself now leaves the polymorphic tag at MdlStored.
    if next_act is not None:
        tag_rel = next_act["after_tm"] - rec["end"]
        if (
            0 <= tag_rel <= len(rest) - 3
            and len(next_act["typed_prefix"]) == 3
            and next_act["typed_prefix"].startswith(b"\xf7")
            and rest[tag_rel : tag_rel + 3] == next_act["typed_prefix"]
        ):
            rest = rest[:tag_rel] + b"\xe3" + rest[tag_rel + 3 :]

    out.extend(rest)
    return bytes(out), {
        "epoch": rec["epoch"],
        "user": decode_nd_str(rec["user_raw"]),
        "from_mdl": from_mdl_upper,
        "to_mdl": to_mdl_upper,
        "rev": eff_rev,
        "comment": eff_comment,
        "proe_version": eff_ver,
    }


def convert_pdmtrail_rename_to_copy(
    dec: bytes,
    target_epoch: Optional[int],
    rev_str: str,
    comment_text: str,
) -> Tuple[bytes, int]:
    """Convert `Action == 1006` (rename) in `ND:0:PDMTrail_L03:1` to `Action == 1007` (`MdlCopied`).

    Preserves all other records and their original timestamps/users/comments intact.
    """
    ii = dec.index(b"\xe0\x01int_har\x00")
    ilen_pos = ii + len(b"\xe0\x01int_har\x00")
    assert dec[ilen_pos] == 0xF8
    ilen, ipos = parse_nd_val(dec, ilen_pos + 1)
    assert ilen is not None
    ints: List[Optional[int]] = []
    cur = ipos
    for _ in range(ilen):
        val, cur = parse_nd_val(dec, cur)
        ints.append(val)
    ints_end = cur

    ist = dec.index(b"\xe0\x03string_xar\x00")
    slen_pos = ist + len(b"\xe0\x03string_xar\x00")
    assert dec[slen_pos] == 0xF8
    slen, spos = parse_nd_val(dec, slen_pos + 1)
    assert slen is not None
    strs: List[bytes] = []
    cur_s = spos
    for _ in range(slen):
        nul = dec.index(b"\x00", cur_s)
        strs.append(dec[cur_s:nul])
        cur_s = nul + 1
    strs_end = cur_s

    str_to_idx = {s: idx for idx, s in enumerate(strs)}
    rec_cls_idx = str_to_idx[b"pdmtrail_proe_l03::PDMTRecord_ProE_L03"]
    time_k = str_to_idx[b"Time"]
    rev_k = str_to_idx[b"RevString"]
    comm_k = str_to_idx[b"Comment"]
    act_k = str_to_idx[b"Action"]

    def _ensure_str(val: str) -> int:
        enc = encode_nd_str(val)
        for idx_s, s_raw in enumerate(strs):
            if s_raw == enc:
                return idx_s
        strs.append(enc)
        return len(strs) - 1

    rec_starts = [i for i in range(3, len(ints)) if ints[i] == rec_cls_idx]
    converted = 0
    for idx_r, rs in enumerate(rec_starts):
        re_end = rec_starts[idx_r + 1] if idx_r + 1 < len(rec_starts) else len(ints)
        fields: Dict[str, int] = {}
        j = rs + 1
        while j + 1 < re_end:
            k = ints[j]
            if k in (time_k, rev_k, comm_k, act_k):
                fields[strs[k].decode("ascii")] = j + 1  # type: ignore[index]
                j += 2
            elif ints[j] in (str_to_idx.get(b"OwnerIdx"), str_to_idx.get(b"LastSaveIdx")):
                j += 2
            else:
                j += 1
        act_pos = fields.get("Action")
        t_pos = fields.get("Time")
        if act_pos is None or ints[act_pos] != 1006:
            continue
        rec_t = ints[t_pos] if t_pos is not None else None
        if target_epoch is not None and (rec_t is None or abs(rec_t - target_epoch) > 5):
            continue
        ints[act_pos] = 1007
        if "RevString" in fields:
            ints[fields["RevString"]] = _ensure_str(rev_str)
        if "Comment" in fields:
            ints[fields["Comment"]] = _ensure_str(comment_text)
        converted += 1

    if converted == 0:
        raise ValueError("No matching Action==1006 record found in PDMTrail_L03:1")

    new_ints_blob = b"\xf8" + encode_nd_int(len(ints)) + b"".join(encode_nd_int(v) for v in ints)
    new_strs_blob = b"\xf8" + encode_nd_int(len(strs)) + b"".join(s + b"\x00" for s in strs)
    rebuilt = (
        dec[:ilen_pos]
        + new_ints_blob
        + dec[ints_end:slen_pos]
        + new_strs_blob
        + dec[strs_end:]
    )
    return rebuilt, converted


def build_clean_pdmtrail(
    epoch_time: int,
    rev_str: str,
    user_upper: str,
    comment_text: str,
) -> bytes:
    """Build a fresh 1-record ND:0:PDMTrail_L03:1 decompressed PSB_Tokens payload."""
    base_strings = [
        b"pdmtrail_l03::PDMTrail_L03",            # 0
        b"Records",                               # 1
        b"pdmtrail_proe_l03::PDMTRecord_ProE_L03",# 2
        b"ApplicationId",                         # 3
        b"nd_application_j03::Application_J03",   # 4
        b"Name",                                  # 5
        b"ApplicationInstanceId",                 # 6
        b"Time",                                  # 7
        b"RevString",                             # 8
        b"UserName",                              # 9
        encode_nd_str(user_upper),                # 10
        b"Comment",                               # 11
        encode_nd_str(comment_text),              # 12
        b"Action",                                # 13
        b"StoredInMTM",                           # 14
    ]
    if rev_str:
        rev_idx: Optional[int] = len(base_strings)
        base_strings.append(encode_nd_str(rev_str))  # 15
    else:
        rev_idx = None

    owner_idx = len(base_strings)
    base_strings.append(b"OwnerIdx")
    lastsave_idx = len(base_strings)
    base_strings.append(b"LastSaveIdx")

    type_bytes = b"MOPQMOMOFCOFOFOIOIOIOFOFCROFOFC\xe4"
    int_values: List[Optional[int]] = [
        0, 1, 1,
        2, 3, 4, 5, 1, 6, -2147483648, 7, epoch_time,
        8, rev_idx, 9, 10, 11, 12, 13, 1000, 14, 1,
        owner_idx, -2147483648, lastsave_idx, -2147483648,
    ]

    out = bytearray()
    out.extend(b"\xe0\x00PSB_Tokens\x00\xe2\xe0\x01format\x00\x00")
    out.extend(b"\xe0\x04type_har\x00\xf8" + encode_nd_int(len(type_bytes)) + type_bytes)
    out.extend(
        b"\xe0\x01int_har\x00\xf8"
        + encode_nd_int(len(int_values))
        + b"".join(encode_nd_int(v) for v in int_values)
    )
    out.extend(
        b"\xe0\x03string_xar\x00\xf8"
        + encode_nd_int(len(base_strings))
        + b"".join(s + b"\x00" for s in base_strings)
    )
    out.append(0xF1)
    return bytes(out)


def build_clean_mdlstatus(
    epoch_time: int,
    rev_str: str,
    user_upper: str,
    comment_text: str,
    proe_version: str,
    new_name_upper: str,
    rec_uobj: Tuple[int, int, int, int],
    cur_uobj: Tuple[int, int, int, int],
) -> bytes:
    """Build a fresh 1-record Sld_MdlStatus section payload matching Creo 8.0 schema."""
    utc = time.gmtime(epoch_time)
    tm_sec = utc.tm_sec
    tm_min = utc.tm_min
    tm_hour = utc.tm_hour
    tm_mday = utc.tm_mday
    tm_mon = utc.tm_mon - 1        # C struct tm: 0..11
    tm_year = utc.tm_year - 1900   # C struct tm: years since 1900

    prt_upper = f"{new_name_upper}.PRT"
    rec_t, rec_rand, rec_host, rec_dbkey = rec_uobj
    cur_t, cur_rand, cur_host, cur_dbkey = cur_uobj

    out = bytearray()
    # Header + Record 0 full Element-0 schema definition (mirrors Creo MdlStatus record[0])
    out.extend(b"\xe0\x00Sld_MdlStatus\x00\xe3")
    out.extend(b"\xe0\x00mdl_status_ptr\x00\xe3")
    out.extend(b"\xe0\norig_name\x00\xe1")
    out.extend(b"\xe0\x00mod_track_data\x00\xe3")
    out.extend(b"\xe0\x00rec_arr\x00\xf8\x01")
    out.extend(b"\xf7\x05\xfb\xe2")
    out.extend(b"\xe0\x00mtrack_record_ptr\x00\xe3")
    out.extend(b"\xe0\x01action_type\x00\xa7\x74")  # 10004 (MdlStored)
    out.extend(b"\xe0\x00u_item\x00\xe2")
    out.extend(b"\xe0\x01type\x00\xf6")
    out.extend(b"\xe0\x01aux_type\x00\xf6")
    out.extend(b"\xe0\x01id\x00\xf6")
    out.extend(b"\xe0\x01aux_id\x00\xf6")
    out.extend(b"\xe0\x01mtrack_attrs\x00\xf1\xf8\x04\x21\x02\x00\xe4")
    out.extend(b"\xe0\x01revnum_flags\x00\x01")
    out.extend(b"\xe0\ncomments\x00\xe1")
    out.extend(b"\xe0\x01parent_rec_id\x00\xf6")
    out.extend(b"\xe0\ninstance\x00\xe1")
    out.extend(b"\xe0\nuser_name\x00" + encode_nd_str(user_upper) + b"\x00")
    out.extend(b"\xe0\x00modif_time\x00\xe2")
    out.extend(b"\xe0\x01tm_sec\x00" + encode_nd_int(tm_sec))
    out.extend(b"\xe0\x01tm_min\x00" + encode_nd_int(tm_min))
    out.extend(b"\xe0\x01tm_hour\x00" + encode_nd_int(tm_hour))
    out.extend(b"\xe0\x01tm_mday\x00" + encode_nd_int(tm_mday))
    out.extend(b"\xe0\x01tm_mon\x00" + encode_nd_int(tm_mon))
    out.extend(b"\xe0\x01tm_year\x00" + encode_nd_int(tm_year))
    out.extend(b"\xe0\x00typed_data(MdlStored)\x00\xf1\xe3")
    out.extend(b"\xe0\nrev_string\x00" + encode_nd_str(rev_str) + b"\x00")
    out.extend(b"\xe0\nrel_level\x00\x00")
    out.extend(b"\xe0\ncomment\x00" + encode_nd_str(comment_text) + b"\x00")
    out.extend(b"\xe0\x03Proe_version\x00" + encode_nd_str(proe_version) + b"\x00")
    out.extend(b"\xe0\x00rec_uobj_id\x00\xe3")
    out.extend(b"\xe0\x00uobj_id\x00\xe3")
    out.extend(b"\xe0\x01time\x00" + encode_nd_int(rec_t))
    out.extend(b"\xe0\x01random_num\x00" + encode_nd_int(rec_rand))
    out.extend(b"\xe0\x01hostid\x00" + encode_nd_int(rec_host))
    out.extend(b"\xe0\x01dbkey_count\x00\xf1" + encode_nd_int(rec_dbkey))
    out.extend(b"\xe0\nfrom_mdl_name\x00\xf1" + encode_nd_str(prt_upper) + b"\x00")
    out.extend(b"\xe0\nto_mdl_name\x00" + encode_nd_str(prt_upper) + b"\x00")
    out.extend(b"\xe0\nitem_name\x00\xf1\x00")
    out.extend(b"\xe0\x00gcd_uid\x00\xe2")
    out.extend(b"\xe0\x01app_id\x00\xf1\x00\xf2")

    # Sld_MdlStatus trailing fields
    out.extend(b"\xe0\x01start_idx\x00\xf3\x00")
    out.extend(b"\xe0\x01elder_rev_back_idx\x00\x01")
    out.extend(b"\xe0\x01cur_undo_id\x00\xf6")
    out.extend(b"\xe0\x01cur_redo_id\x00\xf6")
    out.extend(b"\xe0\x01db_type\x00\x02")
    out.extend(b"\xe0\x00cur_uiobj\x00\xf1\xe3\xf7 \xe3")
    out.extend(encode_nd_int(cur_t))
    out.extend(encode_nd_int(cur_rand))
    out.extend(encode_nd_int(cur_host))
    out.extend(encode_nd_int(cur_dbkey))
    out.extend(b"\xe0\x01ignore_notify_mtrack\x00\x00")
    out.extend(b"\xe0\x01mtrack_sess_start_rec\x00\x00")
    out.extend(b"\xe0\x01mtrack_last_record\x00\x00\xf2")
    return bytes(out)


def extract_model_l05_extra(model_dec: bytes) -> Tuple[Optional[str], Optional[str]]:
    """Return `(rev_str, modeled_by_stem)` from an uncompressed `ND:0:Model_L05_PX:1` section."""
    p_int = model_dec.find(b"\xe0\x01int_har\x00\xf8")
    p_str = model_dec.find(b"\xe0\x03string_xar\x00\xf8")
    if p_int < 0 or p_str < 0:
        return None, None
    str_cnt, spos = parse_nd_val(model_dec, p_str + len(b"\xe0\x03string_xar\x00\xf8"))
    assert str_cnt is not None
    strs: List[str] = []
    cur = spos
    for _ in range(str_cnt):
        nul = model_dec.index(b"\x00", cur)
        strs.append(decode_nd_str(model_dec[cur:nul]))
        cur = nul + 1

    int_cnt, ipos = parse_nd_val(model_dec, p_int + len(b"\xe0\x01int_har\x00\xf8"))
    assert int_cnt is not None
    ints: List[Optional[int]] = []
    cur = ipos
    for _ in range(int_cnt):
        try:
            v, cur = parse_nd_val(model_dec, cur)
            ints.append(v)
        except ValueError:
            break

    rev_val: Optional[str] = None
    if "RevNum" in strs:
        rev_idx = strs.index("RevNum")
        for i in range(len(ints) - 1):
            if ints[i] == rev_idx and ints[i + 1] is not None:
                rev_val = str(ints[i + 1])
                break

    modeled_by_stem: Optional[str] = None
    for i, s in enumerate(strs):
        if i > 0 and strs[i - 1] == "MODELED_BY" and s.lower().endswith((".prt", ".asm")):
            modeled_by_stem = s[:-4]
            break
    return rev_val, modeled_by_stem


def sanitize_basicdata(body: bytes, old_name: str, new_name_upper: str) -> bytes:
    """Update `\\xe0\\nmodel_name\\x00\\xf1<OLD>\\x00` inside BasicData."""
    pat = re.compile(rb"\xe0\nmodel_name\x00\xf1([^\x00]+)\x00")
    new_marker = b"\xe0\nmodel_name\x00\xf1" + encode_nd_str(new_name_upper) + b"\x00"
    updated, count = pat.subn(lambda _: new_marker, body)
    if count == 0:
        raise ValueError(f"Could not find model_name (old={old_name}) in BasicData")
    return updated


def sanitize_mdlrefinfo(body: bytes, old_name: str, new_name_upper: str) -> bytes:
    """Update top_to_ref_models and top_to_part_models names inside MdlRefInfo."""
    old_b = old_name.encode("utf-8")
    new_b = encode_nd_str(new_name_upper)
    p1 = re.compile(rb"(\xe0\x01object_type\x00[\x01\x02]\xe0\nname\x00)([^\x00]+)\x00")
    body, c1 = p1.subn(lambda m: m.group(1) + new_b + b"\x00", body)

    p2_dyn = re.compile(rb"(\xe0\x00top_to_part_models\x00.{1,24}?\x06\xe2[\x01\x02])([^\x00]+)\x00", re.DOTALL)
    body, c2 = p2_dyn.subn(lambda m: m.group(1) + new_b + b"\x00", body)
    if c2 == 0:
        p2 = re.compile(re.escape(b"\x06\xe2") + rb"[\x01\x02]" + re.escape(old_b) + b"\x00", re.IGNORECASE)
        body, c2 = p2.subn(lambda m: m.group(0)[:3] + new_b + b"\x00", body)
    if c1 == 0 or c2 == 0:
        raise ValueError(f"MdlRefInfo replacement incomplete (c1={c1}, c2={c2})")
    return body


_TMPL_MS_PRE_COUNT = bytes.fromhex(
    "e000536c645f4d646c53746174757300e3e0006d646c5f7374617475735f70747200e3e0"
    "0a6f7269675f6e616d6500e1e0006d6f645f747261636b5f6461746100e3e0007265635f"
    "61727200f8"
)
_TMPL_MS_ITEMS_0_7 = bytes.fromhex(
    "f705fbe2e0006d747261636b5f7265636f72645f70747200e3e001616374696f6e5f7479"
    "706500a774e000755f6974656d00e2e0017479706500f6e0016175785f7479706500f6e0"
    "01696400f6e0016175785f696400f6e0016d747261636b5f617474727300f1f804210200"
    "e4e0017265766e756d5f666c6167730001e00a636f6d6d656e747300e1e001706172656e"
    "745f7265635f696400f6e00a696e7374616e636500e1e00a757365725f6e616d65005054"
    "4300e0006d6f6469665f74696d6500e2e001746d5f736563002ae001746d5f6d696e0033"
    "e001746d5f686f75720009e001746d5f6d646179001ae001746d5f6d6f6e0004e001746d"
    "5f796561720077e00074797065645f64617461284d646c53746f7265642900f1e3e00a72"
    "65765f737472696e670000e00a72656c5f6c6576656c0000e00a636f6d6d656e7400486f"
    "73746e616d653a20275054432700e00350726f655f76657273696f6e0056657273696f6e"
    "20502d36302d333000e0007265635f756f626a5f696400e3e000756f626a5f696400e3e0"
    "0174696d6500eb5bec385ae00172616e646f6d5f6e756d00eb41194a93e001686f737469"
    "6400eb6a7c2ab9e00164626b65795f636f756e7400f128e00a66726f6d5f6d646c5f6e61"
    "6d6500f158585f4d4d4e535f504152545f534f4c49445f4142532e50525400e00a746f5f"
    "6d646c5f6e616d65004d4d4e535f504152545f534f4c49445f4142532e50525400e00a69"
    "74656d5f6e616d6500f100e0006763645f75696400e2e0016170705f696400f100f2f705"
    "e2e3a774e2f6f6f6f6210200e401e1f6e14b4a414754415000e21e2d07180977e3313134"
    "0000486f73746e616d653a20274b4a4147544150324c31270056657273696f6e20502d36"
    "302d333400e3e3eb5bec385aeb41194a93eb6a7c2ab9284d4d4e535f504152545f534f4c"
    "49445f4142532e505254004d4d4e535f504152545f534f4c49445f4142532e5052540000"
    "e200e2e393dde2f6f6f6f6880400e5c08080e1f6e14b4a414754415000e21e2d07180977"
    "f72700e200e2e393d6e2f6f6f6f6040800e4a002e1f6e14b4a414754415000e21e2d0718"
    "097700e200e2e3a774e2f6f6f6f6210200e401e1f6e14b4a414754415000e21e2d071809"
    "77f71ae33131350000486f73746e616d653a20274b4a4147544150324c31270056657273"
    "696f6e20502d36302d333400e3e3eb5db1569aeb12250a34eb0e11cb3d284d4d4e535f50"
    "4152545f534f4c49445f4142532e505254004d4d4e535f504152545f534f4c49445f4142"
    "532e5052540000e200e2e3a774e2f6f6f6f6210200e401e1f6e14b4a414754415000e22f"
    "0409180977e33131350000486f73746e616d653a20274b4a4147544150324c3127005665"
    "7273696f6e20502d36302d333400e3e3eb5db1569aeb2ff0676beb0e11cb3d284d4d4e53"
    "5f504152545f534f4c49445f4142532e505254004d4d4e535f504152545f534f4c49445f"
    "4142532e5052540000e200e2e393dde2f6f6f6f6880400e5c08080e1f6e14b4a41475441"
    "5000e22f0409180977f72700e200e2e3a774e2f6f6f6f6210200e401e1f6e14b4a414754"
    "415000e22f0409180977f71ae33131350000486f73746e616d653a20274b4a4147544150"
    "324c31270056657273696f6e20502d36302d333400e3e3eb5db1692feb781d164beb0e11"
    "cb3d284d4d4e535f504152545f534f4c49445f4142532e505254004d4d4e535f50415254"
    "5f534f4c49445f4142532e5052540000e200"
)
_TMPL_CUR_UOBJ = (1571907887, 139033791, 236047165, 40)

_TMPL_ASM_ITEMS_0_7 = bytes.fromhex(
    "f705fbe2e0006d747261636b5f7265636f72645f70747200e3e001616374696f6e5f7479"
    "706500a774e000755f6974656d00e2e0017479706500f6e0016175785f7479706500f6e0"
    "01696400f6e0016175785f696400f6e0016d747261636b5f617474727300f1f804210200"
    "e4e0017265766e756d5f666c6167730001e00a636f6d6d656e747300e1e001706172656e"
    "745f7265635f696400f6e00a696e7374616e636500e1e00a757365725f6e616d65005054"
    "4300e0006d6f6469665f74696d6500e2e001746d5f7365630034e001746d5f6d696e0033"
    "e001746d5f686f75720009e001746d5f6d646179001ae001746d5f6d6f6e0004e001746d"
    "5f796561720077e00074797065645f64617461284d646c53746f7265642900f1e3e00a72"
    "65765f737472696e670000e00a72656c5f6c6576656c0000e00a636f6d6d656e7400486f"
    "73746e616d653a20275054432700e00350726f655f76657273696f6e0056657273696f6e"
    "20502d36302d333000e0007265635f756f626a5f696400e3e000756f626a5f696400e3e0"
    "0174696d6500eb5bec3818e00172616e646f6d5f6e756d00eb4682102be001686f737469"
    "6400eb6a7c2ab9e00164626b65795f636f756e7400f128e00a66726f6d5f6d646c5f6e61"
    "6d6500f158585f4d4d4e535f41534d5f44455349474e5f4142532e41534d00e00a746f5f"
    "6d646c5f6e616d65004d4d4e535f41534d5f44455349474e5f4142532e41534d00e00a69"
    "74656d5f6e616d6500f100e0006763645f75696400e2e0016170705f696400f100f2f705"
    "e2e3a774e2f6f6f6f6210200e401e1f6e14b4a414754415000e2232807180977e3313235"
    "0000486f73746e616d653a20274b4a4147544150324c31270056657273696f6e20502d36"
    "302d333400e3e3eb5bec3818eb4682102beb6a7c2ab9284d4d4e535f41534d5f44455349"
    "474e5f4142532e41534d004d4d4e535f41534d5f44455349474e5f4142532e41534d0000"
    "e200e2e393dde2f6f6f6f6880400e5c08080e1f6e14b4a414754415000e2232807180977"
    "f72700e200e2e393d6e2f6f6f6f6040800e4a002e1f6e14b4a414754415000e223280718"
    "097700e200e2e3a774e2f6f6f6f6210200e401e1f6e14b4a414754415000e22328071809"
    "77f71ae33132360000486f73746e616d653a20274b4a4147544150324c31270056657273"
    "696f6e20502d36302d333400e3e3eb5db15573eb6fc14a19eb0e11cb3d284d4d4e535f41"
    "534d5f44455349474e5f4142532e41534d004d4d4e535f41534d5f44455349474e5f4142"
    "532e41534d0000e200e2e3a774e2f6f6f6f6210200e401e1f6e14b4a414754415000e22e"
    "3b08180977e33132360000486f73746e616d653a20274b4a4147544150324c3127005665"
    "7273696f6e20502d36302d333400e3e3eb5db15573eb18e315f7eb0e11cb3d284d4d4e53"
    "5f41534d5f44455349474e5f4142532e41534d004d4d4e535f41534d5f44455349474e5f"
    "4142532e41534d0000e200e2e393dde2f6f6f6f6880400e5c08080e1f6e14b4a41475441"
    "5000e22e3b08180977f72700e200e2e3a774e2f6f6f6f6210200e401e1f6e14b4a414754"
    "415000e22e3b08180977f71ae33132360000486f73746e616d653a20274b4a4147544150"
    "324c31270056657273696f6e20502d36302d333400e3e3eb5db16802eb1d8a5a69eb0e11"
    "cb3d284d4d4e535f41534d5f44455349474e5f4142532e41534d004d4d4e535f41534d5f"
    "44455349474e5f4142532e41534d0000e200"
)
_TMPL_ASM_CUR_UOBJ = (1571907586, 1172778377, 236047165, 40)


def _build_mtrack_mdl_record(
    action_type: int,
    epoch_time: int,
    rev_str: str,
    user_upper: str,
    comment_text: str,
    proe_version: str,
    rec_uobj: Tuple[int, int, int, int],
    from_mdl_upper: str,
    to_mdl_upper: str,
) -> bytes:
    """Serialize one post-template `MdlCopied` or `MdlStored` `rec_arr` entry."""
    return b"".join(
        [
            b"\xe2\xe3",
            encode_nd_int(action_type),
            b"\xe2\xf6\xf6\xf6\xf6!\x02\x00\xe4\x01\xe1\xf6\xe1",
            encode_nd_str(user_upper) + b"\x00",
            b"\xe2" + _encode_utc_tm(epoch_time),
            b"\xe3",
            encode_nd_str(rev_str) + b"\x00\x00",
            encode_nd_str(comment_text) + b"\x00",
            encode_nd_str(proe_version) + b"\x00",
            b"\xe3\xe3",
            encode_nd_int(rec_uobj[0]),
            encode_nd_int(rec_uobj[1]),
            encode_nd_int(rec_uobj[2]),
            encode_nd_int(rec_uobj[3]),
            encode_nd_str(from_mdl_upper) + b"\x00",
            encode_nd_str(to_mdl_upper) + b"\x00",
            b"\x00\xe2\x00",
        ]
    )


def build_template_mdlstatus(
    copy_epoch: int,
    save_epoch: int,
    rev_str: str,
    user_upper: str,
    comment_text: str,
    proe_version: str,
    new_name_upper: str,
    rec_uobj: Tuple[int, int, int, int],
    cur_uobj: Tuple[int, int, int, int],
    save_history: Optional[List[Tuple[int, str]]] = None,
    is_assembly: bool = False,
    orig_mdlstatus: Optional[bytes] = None,
) -> bytes:
    """Rebuild `MdlStatus` with canonical template baseline (`MMNS_PART_SOLID_ABS.PRT` or `MMNS_ASM_DESIGN_ABS.ASM`) + 1 Copy + `x` Saves."""
    tmpl_items = _TMPL_ASM_ITEMS_0_7 if is_assembly else _TMPL_MS_ITEMS_0_7
    tmpl_mdl = "MMNS_ASM_DESIGN_ABS.ASM" if is_assembly else "MMNS_PART_SOLID_ABS.PRT"
    tmpl_rev = "126" if is_assembly else "115"
    tmpl_cur_uobj = _TMPL_ASM_CUR_UOBJ if is_assembly else _TMPL_CUR_UOBJ
    target_mdl = f"{new_name_upper}.{'ASM' if is_assembly else 'PRT'}"

    saves = save_history if save_history is not None else [(save_epoch, rev_str)]
    if not saves:
        raise ValueError("save_history must contain at least 1 save entry")

    rec_copied = _build_mtrack_mdl_record(
        action_type=10105,
        epoch_time=copy_epoch,
        rev_str=tmpl_rev,
        user_upper=user_upper,
        comment_text=comment_text,
        proe_version=proe_version,
        rec_uobj=tmpl_cur_uobj,
        from_mdl_upper=tmpl_mdl,
        to_mdl_upper=target_mdl,
    )

    _, _, rec_host, final_dbkey = rec_uobj
    rec_stored_list: List[bytes] = []
    n_saves = len(saves)
    for k, (sv_ep, sv_rev) in enumerate(saves):
        if k == 0:
            sv_uobj = tmpl_cur_uobj
        else:
            step_dbk = (
                max(40, min(final_dbkey, round(40 + (final_dbkey - 40) * k / n_saves)))
                if final_dbkey >= 40
                else final_dbkey
            )
            sv_rand = secrets.randbelow(0x70000000) + 0x08000000
            sv_uobj = (saves[k - 1][0], sv_rand, rec_host, step_dbk)
        rec_stored_list.append(
            _build_mtrack_mdl_record(
                action_type=10100,
                epoch_time=sv_ep,
                rev_str=sv_rev,
                user_upper=user_upper,
                comment_text=comment_text,
                proe_version=proe_version,
                rec_uobj=sv_uobj,
                from_mdl_upper=target_mdl,
                to_mdl_upper=target_mdl,
            )
        )

    total_recs = 8 + 1 + n_saves
    body_prefix = _TMPL_MS_PRE_COUNT + encode_nd_int(total_recs) + tmpl_items + rec_copied + b"".join(rec_stored_list)
    pre_uiobj = (
        body_prefix
        + b"\xe0\x01start_idx\x00\xf3\x00"
        + b"\xe0\x01elder_rev_back_idx\x00"
        + encode_nd_int(total_recs)
        + b"\xe0\x01cur_undo_id\x00\xf6\xe0\x01cur_redo_id\x00\xf6\xe0\x01db_type\x00\x02"
    )

    model_items_blob = b""
    cur_uiobj_hdr = b"\xe0\x00cur_uiobj\x00\xf1\xe3\xf7 \xe3"
    if orig_mdlstatus and b"\xe0\x00model_items_data\x00" in orig_mdlstatus:
        mid_start = orig_mdlstatus.index(b"\xe0\x00model_items_data\x00")
        cu_start = orig_mdlstatus.index(b"\xe0\x00cur_uiobj\x00", mid_start)
        raw_mid = orig_mdlstatus[mid_start:cu_start]
        m_old = re.search(rb"\xe0\x00model_items_data\x00\xf1\xf8[^\xf7]+\xf7(.)\xfb\xe3", raw_mid)
        if not m_old:
            raise ValueError("Unable to locate element schema tag in model_items_data")
        old_tag = m_old.group(1)[0]
        new_tag = len(re.findall(rb"\xe0[\x00-\x0a][A-Za-z0-9_():]+\x00", pre_uiobj + b"\xe0\x00model_items_data\x00"))
        if new_tag > 127:
            raise ValueError(f"model_items_data element tag out of single-byte range: {new_tag}")
        model_items_blob = re.sub(
            re.escape(bytes([0xF7, old_tag])) + rb"(?=[\xfb\xe3])",
            lambda _: bytes([0xF7, new_tag]),
            raw_mid,
        )
        cur_uiobj_hdr = b"\xe0\x00cur_uiobj\x00\xf2\xe3\xf7 \xe3"

    trailer_tail = b"".join(
        [
            model_items_blob,
            cur_uiobj_hdr,
            encode_nd_int(cur_uobj[0]),
            encode_nd_int(cur_uobj[1]),
            encode_nd_int(cur_uobj[2]),
            encode_nd_int(cur_uobj[3]),
            b"\xe0\x01ignore_notify_mtrack\x00\x00",
            b"\xe0\x01mtrack_sess_start_rec\x00",
            encode_nd_int(total_recs - 1),
            b"\xe0\x01mtrack_last_record\x00\x00\xf2",
        ]
    )
    return pre_uiobj + trailer_tail


def build_template_pdmtrail(
    copy_epoch: int,
    save_epoch: int,
    rev_str: str,
    user_upper: str,
    comment_text: str,
    save_history: Optional[List[Tuple[int, str]]] = None,
    is_assembly: bool = False,
) -> bytes:
    """Rebuild `ND:0:PDMTrail_L03:1` with template baseline (`MMNS_PART_SOLID_ABS` / `MMNS_ASM_DESIGN_ABS`) + Copy + `x` Saves."""
    saves = save_history if save_history is not None else [(save_epoch, rev_str)]
    if not saves:
        raise ValueError("save_history must contain at least 1 save entry")

    total_records = 4 + 1 + len(saves)
    type_har = b"MOP" + b"QMOMOFCOFOFOIOIOIOFOFC" * total_records + b"ROFOFC\xe4"
    t0, t1, t2 = (1558864312, 1571902835, 1571907586) if is_assembly else (1558864302, 1571903130, 1571907887)
    r1_tmpl, r2_tmpl = ("125", "126") if is_assembly else ("114", "115")

    strings = [
        "pdmtrail_l03::PDMTrail_L03",
        "Records",
        "pdmtrail_proe_l03::PDMTRecord_ProE_L03",
        "ApplicationId",
        "nd_application_j03::Application_J03",
        "Name",
        "ApplicationInstanceId",
        "Time",
        "RevString",
        "UserName",
        "PTC",
        "Comment",
        "Hostname: 'PTC'",
        "Action",
        "StoredInMTM",
        r1_tmpl,
        "KJAGTAP",
        "Hostname: 'KJAGTAP2L1'",
        r2_tmpl,
        user_upper,
        comment_text,
    ]
    rev_indices: List[int] = []
    for _, sv_rev in saves:
        if sv_rev in strings[15:]:
            rev_indices.append(strings.index(sv_rev))
        else:
            rev_indices.append(len(strings))
            strings.append(sv_rev)

    owner_idx = len(strings)
    strings.append("OwnerIdx")
    last_save_idx = len(strings)
    strings.append("LastSaveIdx")

    ints: List[Optional[int]] = [
        0, 1, total_records,
        2, 3, 4, 5, 1, 6, -0x80000000, 7, t0,         8, None, 9, 10, 11, 12, 13, 1000, 14, 1,
        2, 3, 4, 5, 1, 6, -0x80000000, 7, t1,         8, 15,   9, 16, 11, 17, 13, 1000, 14, 1,
        2, 3, 4, 5, 1, 6, -0x80000000, 7, t1,         8, 18,   9, 16, 11, 17, 13, 1000, 14, 1,
        2, 3, 4, 5, 1, 6, -0x80000000, 7, t2,         8, 18,   9, 16, 11, 17, 13, 1000, 14, 1,
        2, 3, 4, 5, 1, 6, -0x80000000, 7, copy_epoch, 8, 18,   9, 19, 11, 20, 13, 1007, 14, 1,
    ]
    for (sv_ep, _), ridx in zip(saves, rev_indices):
        ints.extend([2, 3, 4, 5, 1, 6, -0x80000000, 7, sv_ep, 8, ridx, 9, 19, 11, 20, 13, 1000, 14, 1])
    ints.extend([owner_idx, -0x80000000, last_save_idx, -0x80000000])

    out = bytearray(b"\xe0\x00PSB_Tokens\x00\xe2\xe0\x01format\x00\x00")
    out.extend(b"\xe0\x04type_har\x00\xf8" + encode_nd_int(len(type_har)) + type_har)
    out.extend(b"\xe0\x01int_har\x00\xf8" + encode_nd_int(len(ints)))
    for v in ints:
        out.extend(encode_nd_int(v))
    out.extend(b"\xe0\x03string_xar\x00\xf8" + encode_nd_int(len(strings)))
    for s in strings:
        out.extend(encode_nd_str(s) + b"\x00")
    out.append(0xF1)
    return bytes(out)


def extract_rebuild_forbidden_tokens(
    orig_ugc: UgcFile,
    old_name: str,
    orig_bd: bytes,
    orig_mri: bytes,
    modeled_by_stem: Optional[str],
    is_assembly: bool = False,
) -> List[bytes]:
    """Collect all identifying strings from original metadata and history for rebuild verification."""
    tokens = set(extract_sensitive_tokens(orig_ugc, old_name))
    tokens.discard(b"p-60")
    tokens.discard(b"mmns_part_solid_abs")
    tokens.discard(b"mmns_asm_design_abs")
    tokens.discard(b"xx_mmns_part_solid_abs")
    tokens.discard(b"xx_mmns_part_solid_abs.prt")
    tokens.discard(b"xx_mmns_asm_design_abs")
    tokens.discard(b"xx_mmns_asm_design_abs.asm")
    if modeled_by_stem:
        tokens.add(modeled_by_stem.lower().encode("utf-8"))

    for line in orig_ugc.header_lines:
        if line.startswith("#- CMNM "):
            toks = line.rstrip("\\").split()
            if len(toks) >= 3 and len(toks[2]) > 3:
                cmnm_stem = re.sub(r"\.(?:prt|asm)$", "", toks[2][3:], flags=re.I)
                if cmnm_stem:
                    tokens.add(cmnm_stem.lower().encode("utf-8"))

    for pat in (
        rb"\xe0\nmodel_name\x00\xf1([^\x00]+)\x00",
    ):
        for m in re.finditer(pat, orig_bd):
            tokens.add(decode_nd_str(m.group(1)).lower().encode("utf-8"))

    for pat in (
        rb"\xe0\x01object_type\x00[\x01\x02]\xe0\nname\x00([^\x00]+)\x00",
        rb"\xe0\x00top_to_part_models\x00.{1,24}?\x06\xe2[\x01\x02]([^\x00]+)\x00",
    ):
        for m in re.finditer(pat, orig_mri, re.DOTALL):
            tokens.add(decode_nd_str(m.group(1)).lower().encode("utf-8"))

    orig_ms = orig_ugc.sections.get("MdlStatus", b"")
    ext_pat = rb"(?:\xe8)?([A-Za-z0-9_\-\x80-\xff]{2,80})\.asm\x00" if is_assembly else rb"(?:\xe8)?([A-Za-z0-9_\-\x80-\xff]{2,80})\.prt\x00"
    ext_suffix = "asm" if is_assembly else "prt"
    for m in re.finditer(ext_pat, orig_ms, re.I):
        stem = decode_nd_str(m.group(1)).lower()
        if stem in ("mmns_part_solid", "mmns_part_solid_abs", "xx_mmns_part_solid_abs", "mmns_asm_design", "mmns_asm_design_abs", "xx_mmns_asm_design_abs"):
            continue
        tokens.add(f"{stem}.{ext_suffix}".encode("utf-8"))
        tokens.add(stem.encode("utf-8"))
    for m in re.finditer(rb"(?:\xe8)?(?:Hostname|\xe4\xb8\xbb\xe6\x9c\xba\xe5\x90\x8d):\s*'([^']+)'", orig_ms):
        tokens.add(m.group(1).decode("utf-8", errors="replace").lower().encode("utf-8"))
    for m in re.finditer(rb"\xe1([\x20-\x7e\x80-\xff]{2,40})\x00\xe2", orig_ms):
        pos = m.end()
        vals: List[Optional[int]] = []
        ok = True
        for _ in range(6):
            if pos >= len(orig_ms):
                ok = False
                break
            try:
                v, pos = parse_nd_val(orig_ms, pos)
                vals.append(v)
            except ValueError:
                ok = False
                break
        if ok and _decode_utc_tm(vals) is not None:
            tokens.add(decode_nd_str(m.group(1)).lower().encode("utf-8"))

    return sorted(t for t in tokens if len(t) >= 3)


# ---------------------------------------------------------------------------
# Helpers & Verification
# ---------------------------------------------------------------------------

def infer_model_name_from_path(path: Path) -> str:
    """Extract Creo model name stem from `<name>.prt[.ver]` or `<name>.asm[.ver]`."""
    name = path.name
    m = re.match(r"^(?P<stem>.+?)\.(?:prt|asm)(?:\.\d+)?$", name, re.IGNORECASE)
    if not m:
        raise ValueError(f"Cannot infer Creo model name from filename: {name}")
    return m.group("stem")


def default_hostid(hostname: str) -> int:
    """Derive a clean negative 32-bit Creo-style hostid from hostname."""
    crc = zlib.crc32(hostname.encode("utf-8")) & 0x7FFFFFFF
    return -(crc if crc > 0 else 0x12345678)


def extract_sensitive_tokens(orig_ugc: UgcFile, old_name: str) -> List[bytes]:
    """Collect old identifying strings from the original file for leak verification."""
    tokens = {old_name.lower().encode("utf-8")}
    pdm_raw = orig_ugc.sections.get("ND:0:PDMTrail_L03:1")
    if pdm_raw and pdm_raw[:2] == b"\x1f\x9d":
        pdm_dec = unlzw_unix(pdm_raw)
        ist = pdm_dec.find(b"\xe0\x03string_xar\x00")
        if ist >= 0:
            slen, spos = parse_nd_val(pdm_dec, ist + 14)
            if slen is not None:
                cur = spos
                skip_schema = {
                    b"pdmtrail_l03::PDMTrail_L03",
                    b"Records",
                    b"pdmtrail_proe_l03::PDMTRecord_ProE_L03",
                    b"ApplicationId",
                    b"nd_application_j03::Application_J03",
                    b"Name",
                    b"ApplicationInstanceId",
                    b"Time",
                    b"RevString",
                    b"UserName",
                    b"Comment",
                    b"Action",
                    b"StoredInMTM",
                    b"OwnerIdx",
                    b"LastSaveIdx",
                }
                for _ in range(slen):
                    nul = pdm_dec.index(b"\x00", cur)
                    s = pdm_dec[cur:nul]
                    cur = nul + 1
                    if s and s not in skip_schema and not s.isdigit():
                        clean = decode_nd_str(s)
                        tokens.add(clean.lower().encode("utf-8"))
                        m = re.search(r"'([^']+)'", clean)
                        if m:
                            tokens.add(m.group(1).lower().encode("utf-8"))
    tokens.update([b"mmns_part_solid_abs", b"p-60"])
    return sorted(t for t in tokens if len(t) >= 3)


def extract_header_uobj_id(header_lines: List[str]) -> Optional[Tuple[int, int, int]]:
    """Parse `#- UOBJ_ID <time> <random_num> <hostid>` from UGC header lines."""
    for line in header_lines:
        if line.startswith("#- UOBJ_ID "):
            toks = line.rstrip("\\").split()
            if len(toks) >= 5:
                return int(toks[2]), int(toks[3]), int(toks[4])
    return None


def verify_output(
    out_bytes: bytes,
    forbidden_tokens: List[bytes],
    keep_allowed: Optional[set] = None,
) -> Tuple[int, List[Tuple[str, str]]]:
    """Verify UGC checksums and scan header + decodable sections for leaks."""
    keep_allowed = {t.lower().encode("utf-8") for t in (keep_allowed or set())}
    ugc = parse_ugc(out_bytes)
    bad_chk = 0
    leaks: List[Tuple[str, str]] = []

    def has_leak(blob_low: bytes, tok: bytes) -> bool:
        if len(tok) <= 4 or any(tok in ka and tok != ka for ka in keep_allowed):
            # Avoid false positives like ptc_common_name / mmns_part_solid vs mmns_part_solid_abs
            return re.search(rb"(?<![a-z0-9_])" + re.escape(tok) + rb"(?![a-z0-9_])", blob_low) is not None
        return tok in blob_low

    hdr_low = "\n".join(ugc.header_lines).lower().encode("utf-8")
    for tok in forbidden_tokens:
        if tok in keep_allowed:
            continue
        if has_leak(hdr_low, tok):
            leaks.append(("HEADER", tok.decode("utf-8", errors="replace")))

    for tb in ugc.toc_blocks:
        for entry in tb.entries:
            if entry.name == "NEXT_TOC_ENTRY":
                continue
            body = ugc.sections[entry.name]
            r1, r2 = calc_chk(body)
            if (r1, r2) != (entry.chk1, entry.chk2):
                bad_chk += 1
                leaks.append((entry.name, f"CHECKSUM({r1:04x},{r2:04x} != {entry.chk1:04x},{entry.chk2:04x})"))

            dec = body
            if entry.c1 != "-1" and entry.f2 != "c" and body[:2] == b"\x1f\x9d":
                dec = unlzw_unix(body)
            low = dec.lower()
            for tok in forbidden_tokens:
                if tok in keep_allowed:
                    continue
                if has_leak(low, tok):
                    leaks.append((entry.name, tok.decode("utf-8", errors="replace")))
    return bad_chk, leaks


def sanitize_part(
    input_path: Path,
    output_path: Path,
    new_name: Optional[str] = None,
    user: Optional[str] = None,
    host: Optional[str] = None,
    timestamp: Optional[int] = None,
    rev_str: Optional[str] = None,
    proe_version: str = "Creo 8.0.0.0",
    lang: str = "zh",
    hostid: Optional[int] = None,
    strip_template: bool = False,
    rebuild_template: bool = False,
    copy_timestamp: Optional[int] = None,
    rename_to_copy: bool = False,
    from_stem: Optional[str] = None,
    save_history: Optional[List[Tuple[int, str]]] = None,
) -> dict:
    """Read `input_path`, sanitize history and identifying metadata, write `output_path`."""
    if sum(bool(x) for x in (strip_template, rebuild_template, rename_to_copy)) > 1:
        raise ValueError("strip_template, rebuild_template, and rename_to_copy are mutually exclusive")

    raw = input_path.read_bytes()
    ugc = parse_ugc(raw)
    is_assembly = "ASSEMBLY" in ugc.header_lines[0].split()[:4]
    mdl_ext = "asm" if is_assembly else "prt"

    target_name = new_name or infer_model_name_from_path(output_path)
    target_name_lower = target_name.lower()
    target_name_upper = target_name.upper()
    target_user = (user or getpass.getuser()).upper()
    target_host = host or socket.gethostname()
    parsed_saves = [(int(ep), str(rv)) for ep, rv in save_history] if save_history else None
    ts = int(parsed_saves[-1][0] if parsed_saves else (timestamp if timestamp is not None else time.time()))
    hid = hostid if hostid is not None else default_hostid(target_host)

    if lang.lower().startswith("zh"):
        comment_text = f"主机名:'{target_host}'"
    else:
        comment_text = f"Hostname: '{target_host}'"

    r1 = secrets.randbelow(0x70000000) + 0x08000000
    r2 = secrets.randbelow(0x70000000) + 0x08000000
    orig_hdr_uobj = extract_header_uobj_id(ugc.header_lines)
    # Preserve original header UOBJ_ID[1] (`random_num`): Creo's UGC loader triggers ORDER_DEBUG if
    # header word2 is replaced, while header time & hostid can be safely updated to local values.
    hdr_uobj_rand = orig_hdr_uobj[1] if orig_hdr_uobj is not None else r2

    model_dec = unlzw_unix(ugc.sections["ND:0:Model_L05_PX:1"])
    model_rev_str, modeled_by_stem = extract_model_l05_extra(model_dec)
    uncompressed_lens: Dict[str, int] = {}

    if rename_to_copy:
        _, old_name, _dbkey = sanitize_model_l05(model_dec, "tmp", None, ts, r1, hid)
        target_name_lower = old_name.lower()
        target_name_upper = old_name.upper()
        if orig_hdr_uobj is not None:
            hdr_time, hdr_uobj_rand, hid = orig_hdr_uobj
        else:
            hdr_time = ts

        new_ms, conv_info = convert_mdlstatus_rename_to_copy(
            ms=ugc.sections["MdlStatus"],
            target_name_upper=target_name_upper,
            from_stem=from_stem,
            comment_text=(comment_text if host is not None else None),
            proe_version=proe_version if proe_version != "Creo 8.0.0.0" else None,
        )
        ugc.sections["MdlStatus"] = new_ms

        pdm_dec = unlzw_unix(ugc.sections["ND:0:PDMTrail_L03:1"])
        new_pdm_dec, pdm_cnt = convert_pdmtrail_rename_to_copy(
            dec=pdm_dec,
            target_epoch=conv_info["epoch"],
            rev_str=conv_info["rev"],
            comment_text=conv_info["comment"],
        )
        ugc.sections["ND:0:PDMTrail_L03:1"] = lzw_unix(new_pdm_dec, maxbits=16, block_mode=False)
        uncompressed_lens["ND:0:PDMTrail_L03:1"] = len(new_pdm_dec)

        rebuilt = build_ugc(
            ugc,
            uobj_time=hdr_time,
            uobj_rand=hdr_uobj_rand,
            uobj_hostid=hid,
            cmnm_name_lower=target_name_lower,
            uncompressed_lens=uncompressed_lens,
        )
        bad_chk, leaks = verify_output(rebuilt, [], keep_allowed=set())
        if bad_chk or leaks:
            raise RuntimeError(f"Post-sanitize verification failed: bad_chk={bad_chk}, leaks={leaks}")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(rebuilt)
        return {
            "input": str(input_path),
            "output": str(output_path),
            "mode": "rename_to_copy",
            "old_name": old_name,
            "new_name": target_name_upper,
            "converted_from": conv_info["from_mdl"],
            "converted_to": conv_info["to_mdl"],
            "converted_user": conv_info["user"],
            "converted_time": datetime.fromtimestamp(conv_info["epoch"]).strftime("%Y-%m-%d %H:%M:%S"),
            "converted_rev": conv_info["rev"],
            "pdm_records_converted": pdm_cnt,
            "size_in": len(raw),
            "size_out": len(rebuilt),
            "bad_checksums": bad_chk,
            "leaks": leaks,
        }

    new_model_dec, old_name, dbkey_size = sanitize_model_l05(
        model_dec,
        target_name_lower,
        rev_str if rev_str is not None else ("1" if strip_template else None),
        ts,
        r1,
        hid,
    )

    ugc.sections["ND:0:Model_L05_PX:1"] = lzw_unix(new_model_dec, maxbits=16, block_mode=False)
    uncompressed_lens["ND:0:Model_L05_PX:1"] = len(new_model_dec)

    orig_bd = ugc.sections["BasicData"]
    orig_mri = ugc.sections["MdlRefInfo"]
    ugc.sections["BasicData"] = sanitize_basicdata(orig_bd, old_name, target_name_upper)
    ugc.sections["MdlRefInfo"] = sanitize_mdlrefinfo(orig_mri, old_name, target_name_upper)

    extra_keep: set = set()
    if strip_template:
        eff_rev = rev_str if rev_str is not None else "1"
        forbidden_tokens = extract_sensitive_tokens(ugc, old_name)
        new_pdm_dec = build_clean_pdmtrail(ts, eff_rev, target_user, comment_text)
        ugc.sections["ND:0:PDMTrail_L03:1"] = lzw_unix(new_pdm_dec, maxbits=16, block_mode=False)
        uncompressed_lens["ND:0:PDMTrail_L03:1"] = len(new_pdm_dec)

        ugc.sections["MdlStatus"] = build_clean_mdlstatus(
            epoch_time=ts,
            rev_str=eff_rev,
            user_upper=target_user,
            comment_text=comment_text,
            proe_version=proe_version,
            new_name_upper=target_name_upper,
            rec_uobj=(ts, r1, hid, dbkey_size),
            cur_uobj=(ts, r2, hid, dbkey_size),
        )
        hdr_time = ts
        preserved_template = None
    elif rebuild_template:
        eff_rev = (
            parsed_saves[-1][1]
            if parsed_saves
            else (rev_str if rev_str is not None else (model_rev_str or "1"))
        )
        saves_list = parsed_saves if parsed_saves else [(ts, eff_rev)]
        copy_ts = int(copy_timestamp if copy_timestamp is not None else (saves_list[0][0] - 3095))
        forbidden_tokens = extract_rebuild_forbidden_tokens(
            ugc, old_name, orig_bd, orig_mri, modeled_by_stem, is_assembly=is_assembly
        )
        new_pdm_dec = build_template_pdmtrail(
            copy_ts,
            ts,
            eff_rev,
            target_user,
            comment_text,
            save_history=saves_list,
            is_assembly=is_assembly,
        )
        ugc.sections["ND:0:PDMTrail_L03:1"] = lzw_unix(new_pdm_dec, maxbits=16, block_mode=False)
        uncompressed_lens["ND:0:PDMTrail_L03:1"] = len(new_pdm_dec)

        ugc.sections["MdlStatus"] = build_template_mdlstatus(
            copy_epoch=copy_ts,
            save_epoch=ts,
            rev_str=eff_rev,
            user_upper=target_user,
            comment_text=comment_text,
            proe_version=proe_version,
            new_name_upper=target_name_upper,
            rec_uobj=(ts, r1, hid, dbkey_size),
            cur_uobj=(ts, r2, hid, dbkey_size),
            save_history=saves_list,
            is_assembly=is_assembly,
            orig_mdlstatus=ugc.sections["MdlStatus"],
        )
        hdr_time = copy_ts
        preserved_template = "MMNS_ASM_DESIGN_ABS.ASM" if is_assembly else "MMNS_PART_SOLID_ABS.PRT"
        extra_keep.update(
            {
                "PTC",
                "Hostname: 'PTC'",
                "KJAGTAP",
                "KJAGTAP2L1",
                "Hostname: 'KJAGTAP2L1'",
            }
        )
    else:
        new_ms, orig_start, orig_end, tmpl_mdl_name, ms_old_tokens = sanitize_mdlstatus_inplace(
            ms=ugc.sections["MdlStatus"],
            old_name=old_name,
            new_name_upper=target_name_upper,
            user_upper=target_user,
            comment_text=comment_text,
            target_ts=ts,
            rec_uobj=(ts, r1, hid, dbkey_size),
            cur_uobj=(ts, r2, hid, dbkey_size),
            proe_version=proe_version,
        )
        ugc.sections["MdlStatus"] = new_ms

        pdm_dec = unlzw_unix(ugc.sections["ND:0:PDMTrail_L03:1"])
        new_pdm_dec, pdm_old_tokens = sanitize_pdmtrail_inplace(
            dec=pdm_dec,
            orig_start=orig_start,
            orig_end=orig_end,
            target_ts=ts,
            user_upper=target_user,
            comment_text=comment_text,
            tmpl_mdl_name=tmpl_mdl_name,
        )
        ugc.sections["ND:0:PDMTrail_L03:1"] = lzw_unix(new_pdm_dec, maxbits=16, block_mode=False)
        uncompressed_lens["ND:0:PDMTrail_L03:1"] = len(new_pdm_dec)

        forbidden_tokens = sorted(
            {t.encode("utf-8") for t in (ms_old_tokens | pdm_old_tokens) if len(t) >= 3}
        )
        hdr_time = _map_epoch(orig_start, orig_start, orig_end, ts)
        eff_rev = rev_str if rev_str is not None else "preserved"
        preserved_template = tmpl_mdl_name or None

    rebuilt = build_ugc(
        ugc,
        uobj_time=hdr_time,
        uobj_rand=hdr_uobj_rand,
        uobj_hostid=hid,
        cmnm_name_lower=target_name_lower,
        uncompressed_lens=uncompressed_lens,
        model_ext=mdl_ext,
    )

    keep_allowed = {target_name, f"{target_name}.{mdl_ext}", target_user, target_host, comment_text} | extra_keep
    if preserved_template:
        keep_allowed.add(preserved_template)
        keep_allowed.add(re.sub(r"\.(?:prt|asm)$", "", preserved_template, flags=re.I))
    bad_chk, leaks = verify_output(rebuilt, forbidden_tokens, keep_allowed=keep_allowed)
    if bad_chk or leaks:
        raise RuntimeError(f"Post-sanitize verification failed: bad_chk={bad_chk}, leaks={leaks}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(rebuilt)
    return {
        "input": str(input_path),
        "output": str(output_path),
        "old_name": old_name,
        "new_name": target_name_upper,
        "preserved_template": preserved_template,
        "user": target_user,
        "host": target_host,
        "timestamp": ts,
        "copy_time": datetime.fromtimestamp(hdr_time).strftime("%Y-%m-%d %H:%M:%S"),
        "local_time": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
        "rev": eff_rev,
        "proe_version": proe_version,
        "size_in": len(raw),
        "size_out": len(rebuilt),
        "bad_checksums": bad_chk,
        "leaks": leaks,
    }


def parse_timestamp(val: Optional[str]) -> Optional[int]:
    if val is None:
        return None
    if val.isdigit():
        return int(val)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return int(datetime.strptime(val, fmt).timestamp())
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"Invalid --time format: {val}")


def parse_save_history_arg(val: Optional[str]) -> Optional[List[Tuple[int, str]]]:
    if not val:
        return None
    out: List[Tuple[int, str]] = []
    for item in val.split(","):
        item = item.strip()
        if not item:
            continue
        if "@" not in item:
            raise argparse.ArgumentTypeError(f"Expected '<time>@<rev>' in --save-history, got: {item}")
        t_str, r_str = item.split("@", 1)
        t_ep = parse_timestamp(t_str.strip())
        assert t_ep is not None
        out.append((t_ep, r_str.strip()))
    return out or None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sanitize Creo Parametric part modification history")
    parser.add_argument("input", type=Path, help="Source Creo .prt.* file")
    parser.add_argument("output", type=Path, help="Output sanitized .prt.1 file")
    parser.add_argument("--name", default=None, help="Target part name (default inferred from output filename)")
    parser.add_argument("--user", default=None, help="User name (default local Windows user uppercased)")
    parser.add_argument("--host", default=None, help="Hostname (default local machine hostname)")
    parser.add_argument("--time", default=None, type=parse_timestamp, help="Timestamp (epoch or 'YYYY-MM-DD HH:MM:SS')")
    parser.add_argument("--copy-time", default=None, type=parse_timestamp, help="Explicit copy timestamp for --rebuild-template")
    parser.add_argument(
        "--save-history",
        default=None,
        type=parse_save_history_arg,
        help="Optional comma-separated '<epoch_or_iso>@<rev>' save sequence for --rebuild-template",
    )
    parser.add_argument("--rev", default=None, help="Optional override revision string/number (default preserves original)")
    parser.add_argument("--version", default="Creo 8.0.0.0", help="Creo version label (default 'Creo 8.0.0.0')")
    parser.add_argument("--lang", default="zh", choices=("zh", "en"), help="Comment label language ('zh' or 'en')")
    parser.add_argument("--hostid", default=None, type=int, help="Optional explicit 32-bit signed hostid")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--strip-template", action="store_true", help="Strip template history too and keep only 1 clean entry")
    mode_group.add_argument(
        "--rebuild-template",
        action="store_true",
        help="Wipe existing history and rebuild canonical MMNS_PART_SOLID_ABS.PRT baseline + 2 local entries",
    )
    mode_group.add_argument(
        "--rename-to-copy",
        action="store_true",
        help="Convert model-level MdlRenamed ('已重命名模型中的模型或项。') to MdlCopied ('模型被复制') while preserving all other history",
    )
    parser.add_argument(
        "--from-stem",
        default=None,
        help="Optional original stem to match for --rename-to-copy (e.g. MMNS_PART_SOLID_ABS)",
    )
    args = parser.parse_args(argv)

    result = sanitize_part(
        input_path=args.input,
        output_path=args.output,
        new_name=args.name,
        user=args.user,
        host=args.host,
        timestamp=args.time,
        rev_str=args.rev,
        proe_version=args.version,
        lang=args.lang,
        hostid=args.hostid,
        strip_template=args.strip_template,
        rebuild_template=args.rebuild_template,
        copy_timestamp=args.copy_time,
        rename_to_copy=args.rename_to_copy,
        from_stem=args.from_stem,
        save_history=args.save_history,
    )
    for k, v in result.items():
        print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
