#!/usr/bin/env python3
"""Synthetic unit tests for Creo history sanitization, batch timeline scheduling, and UGC codecs.

Uses purely synthetic in-memory UGC/LZW/ND payloads (no proprietary CAD fixtures required).
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
SAN_SCRIPTS = ROOT / ".agents" / "skills" / "creo-history-sanitization" / "scripts"
if str(SAN_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SAN_SCRIPTS))

import batch_sanitize_timeline as bst  # noqa: E402
import creo_sanitize_history as csh  # noqa: E402


def _build_synthetic_ugc(
    *,
    model_name: str = "legacy_part",
    is_assembly: bool = False,
    rev: int = 39982,
    dbkey: int = 128,
    hdr_uobj: Tuple[int, int, int] = (1700000000, 987654321, -555555555),
    include_rename_record: bool = False,
    with_asm_matrix_token: bool = False,
) -> bytes:
    """Construct a minimal, checksum-valid Creo UGC .prt/.asm byte stream for offline tests."""
    ext = "asm" if is_assembly else "prt"
    name_low = model_name.lower()
    name_up = model_name.upper()
    mdl_up = f"{name_up}.{ext.upper()}"

    # 1. ND:0:Model_L05_PX:1 (PSB_Tokens)
    m_strs = [
        b"ndmodel_l05_px::Model_L05_PX",  # 0
        b"Name",                          # 1
        csh.encode_nd_str(name_low),      # 2
        b"Type",                          # 3
        ext.encode("ascii"),              # 4
        b"RevNum",                        # 5
        b"DbkeySize",                     # 6
        b"MODELED_BY",                    # 7
        csh.encode_nd_str(f"{name_low}.{ext}"),  # 8
        b"VerKey",                        # 9
        b"ndmodel_l03::UobjId_L03",       # 10
        b"time",                          # 11
        b"random_num",                    # 12
        b"hostid",                        # 13
        b"DesignatedItems",               # 14
    ]
    if with_asm_matrix_token:
        # Insert raw 0xe4 matrix byte between DbkeySize and VerKey to exercise partial int_har bypass
        int_raw = b"".join(
            [
                csh.encode_nd_int(1), csh.encode_nd_int(2),
                csh.encode_nd_int(3), csh.encode_nd_int(4),
                csh.encode_nd_int(5), csh.encode_nd_int(rev),
                csh.encode_nd_int(6), csh.encode_nd_int(dbkey),
                csh.encode_nd_int(7), csh.encode_nd_int(8),
                b"\xe4\x01\x02",
                csh.encode_nd_int(9), csh.encode_nd_int(10),
                csh.encode_nd_int(11), csh.encode_nd_int(hdr_uobj[0]),
                csh.encode_nd_int(12), csh.encode_nd_int(hdr_uobj[1]),
                csh.encode_nd_int(13), csh.encode_nd_int(hdr_uobj[2]),
                csh.encode_nd_int(14),
            ]
        )
        int_count = 23
    else:
        m_ints = [
            1, 2, 3, 4, 5, rev, 6, dbkey, 7, 8,
            9, 10, 11, hdr_uobj[0], 12, hdr_uobj[1], 13, hdr_uobj[2], 14,
        ]
        int_raw = b"".join(csh.encode_nd_int(v) for v in m_ints)
        int_count = len(m_ints)

    model_dec = b"".join(
        [
            b"\xe0\x00PSB_Tokens\x00\xe2\xe0\x01format\x00\x00",
            b"\xe0\x04type_har\x00\xf8\x01M",
            b"\xe0\x01int_har\x00\xf8" + csh.encode_nd_int(int_count) + int_raw,
            b"\xe0\x03string_xar\x00\xf8" + csh.encode_nd_int(len(m_strs)) + b"".join(s + b"\x00" for s in m_strs),
            b"\xf1",
        ]
    )

    # 2. BasicData + MdlRefInfo + untouched SyntheticGeom section
    bd = b"\xe0\x00BasicData\x00\xe0\nmodel_name\x00\xf1" + csh.encode_nd_str(name_up) + b"\x00\xf2"
    obj_tag = b"\x01" if is_assembly else b"\x02"
    mri = (
        b"\xe0\x00Sld_MdlRefInfo\x00\xe0\x01object_type\x00" + obj_tag + b"\xe0\nname\x00"
        + csh.encode_nd_str(name_up) + b"\x00\xe0\x00top_to_part_models\x00\xf8\x01\x06\xe2" + obj_tag
        + csh.encode_nd_str(name_up) + b"\x00\xf2"
    )
    geom_sec = b"\x01\x02\x03\x04SYNTHETIC_GEOM_BREP_IMMUTABLE\xfe\xff"

    # 3. MdlStatus + PDMTrail_L03:1
    if include_rename_record:
        # Construct MdlStatus mirroring `fix_rec_arr` with a feature RenameData defining `\xf7E` (`69`-slot style),
        # plus model RenameData and trailing MdlStored with `\xf7M`.
        # Re-use canonical prefix up to item 7, add minimal dummy records defining RenameData & MdlStored,
        # then append model RenameData + MdlStored with `\xf7<tag>`.
        import re as _re

        base_ms = csh.build_template_mdlstatus(
            copy_epoch=1700001000,
            save_epoch=1700002000,
            rev_str="10",
            user_upper="OLDUSER",
            comment_text="Hostname: 'OLDHOST'",
            proe_version="Creo 8.0.0.0",
            new_name_upper=name_up,
            rec_uobj=(1700001000, 111111, -12345, 40),
            cur_uobj=(1700002000, 222222, -12345, dbkey),
        )
        # Split before start_idx so we can insert explicit typed_data definitions cleanly
        si_pos = base_ms.index(b"\xe0\x01start_idx\x00")
        head_ms = base_ms[:si_pos]
        # Compute 1-based tag for typed_data(RenameData) appended after existing records
        rn_tag = len(_re.findall(rb"\xe0[\x00-\x0a][A-Za-z0-9_():]+\x00", head_ms)) + 1
        ms_tag = 26  # index of typed_data(MdlStored) in _TMPL_MS_ITEMS_0_7
        feat_rename_def = (
            b"\xe2\xe3\x93\xb5\xe2\x03\x01\x02\xf6\x04\x08\x00\xe4\x04\x01\xf6\xe1OLDUSER\x00"
            b"\xe2" + csh._encode_utc_tm(1700002100)
            + b"\xe0\x00typed_data(RenameData)\x00\xe3\xe0\x00p_typed_obj\x00\xe3\xe0\x01id\x00\x01"
            + b"\xe0\x01type\x00\x03\xe0\nname\x00\xf1FEAT1\x00\xe0\x00p_sf_data\x00\xe1\xe0\nto_name\x00FEAT2\x00"
            + b"\xe0\nuser_vis_name\x00FEAT1\x00\x00\xe2\x00"
        )
        mdl_stored_mid = (
            b"\xe2\xe3\xa7t\xe2\xf6\xf6\xf6\xf6!\x02\x00\xe4\x01\xe1\xf6\xe1OLDUSER\x00"
            b"\xe2" + csh._encode_utc_tm(1700002200)
            + bytes([0xF7, ms_tag]) + b"\xe311\x00\x00Hostname: 'OLDHOST'\x00Creo 8.0.0.0\x00\xe3\xe3"
            + csh.encode_nd_int(1700002000) + csh.encode_nd_int(333333) + csh.encode_nd_int(-12345) + csh.encode_nd_int(40)
            + csh.encode_nd_str(mdl_up) + b"\x00" + csh.encode_nd_str(mdl_up) + b"\x00\x00\xe2\x00"
        )
        mdl_rename = (
            b"\xe3\xe3\x93\xb5\xe2\x02\xf6\xf6\xf6 \x00\xe5\x01\xe1\xf6\xe1OLDUSER\x00"
            b"\xe2" + csh._encode_utc_tm(1700002500)
            + bytes([0xF7, rn_tag]) + b"\xe3\xe3\x00\x02MMNS_PART_SOLID_ABS\x00\xe1"
            + csh.encode_nd_str(name_up) + b"\x00MMNS_PART_SOLID_ABS\x00\x00\xe2\x00"
        )
        mdl_stored_after = (
            b"\x08\xe3\xe3\xa7t\xe2\xf6\xf6\xf6\xf6!\x02\x00\xe4\x01\xe1\xf6\xe1OLDUSER\x00"
            b"\xe2" + csh._encode_utc_tm(1700002600)
            + bytes([0xF7, ms_tag]) + b"\xe3" + str(rev).encode("ascii") + b"\x00\x00Hostname: 'OLDHOST'\x00Creo 8.0.0.0\x00\xe3\xe3"
            + csh.encode_nd_int(1571907887) + csh.encode_nd_int(139033791) + csh.encode_nd_int(236047165) + csh.encode_nd_int(40)
            + csh.encode_nd_str(mdl_up) + b"\x00" + csh.encode_nd_str(mdl_up) + b"\x00\x00\xe2\x00\x09"
        )
        ms = head_ms + feat_rename_def + mdl_stored_mid + b"\xe0\x00fix_rec_arr\x00\xf3\xf8\x02" + mdl_rename + mdl_stored_after + base_ms[si_pos:]

        # Build matching PDMTrail with Action=1006 record at 1700002500
        pdm_strs = [
            b"pdmtrail_l03::PDMTrail_L03", b"Records", b"pdmtrail_proe_l03::PDMTRecord_ProE_L03",
            b"ApplicationId", b"nd_application_j03::Application_J03", b"Name", b"ApplicationInstanceId",
            b"Time", b"RevString", b"UserName", b"PTC", b"Comment", b"Hostname: 'PTC'", b"Action",
            b"StoredInMTM", b"115", b"OLDUSER", b"Hostname: 'OLDHOST'", str(rev).encode("ascii"),
            b"OwnerIdx", b"LastSaveIdx",
        ]
        pdm_ints: List[Optional[int]] = [
            0, 1, 3,
            2, 3, 4, 5, 1, 6, -0x80000000, 7, 1558864302, 8, None, 9, 10, 11, 12, 13, 1000, 14, 1,
            2, 3, 4, 5, 1, 6, -0x80000000, 7, 1700002500, 8, None, 9, 16, 11, None, 13, 1006, 14, 1,
            2, 3, 4, 5, 1, 6, -0x80000000, 7, 1700002600, 8, 18,   9, 16, 11, 17,   13, 1000, 14, 1,
            19, -0x80000000, 20, -0x80000000,
        ]
        t_har = b"MOP" + b"QMOMOFCOFOFOIOIOIOFOFC" * 3 + b"ROFOFC\xe4"
        pdm_dec = (
            b"\xe0\x00PSB_Tokens\x00\xe2\xe0\x01format\x00\x00"
            + b"\xe0\x04type_har\x00\xf8" + csh.encode_nd_int(len(t_har)) + t_har
            + b"\xe0\x01int_har\x00\xf8" + csh.encode_nd_int(len(pdm_ints)) + b"".join(csh.encode_nd_int(v) for v in pdm_ints)
            + b"\xe0\x03string_xar\x00\xf8" + csh.encode_nd_int(len(pdm_strs)) + b"".join(s + b"\x00" for s in pdm_strs)
            + b"\xf1"
        )
    else:
        orig_mid = None
        if is_assembly:
            # Synthesize model_items_data right before cur_uiobj matching real Creo `.asm` format (`\xf7I\xfb`)
            orig_mid = (
                b"\xe0\x00model_items_data\x00\xf1\xf8\x02"
                b"\xf7I\xfb\xe3\xe0\x00u_item\x00\xe2\xe0\x01type\x00\x03\xe0\x01aux_type\x00\xf5\x05"
                b"\xe0\x01id\x00(\xe0\x01aux_id\x00\xf5\x05\xe0\x01reg_status\x00\xf1\x00\xe0\x01revnum\x00\x00"
                b"\xe0\x01passw\x00\x00\xe0\x01prev_feat_id\x00\x07\xf1"
                b"\xf7I\xe3\xe2\x03\xf5\x05)\xf5\x05\x00\x00\x00(\xe0\x00cur_uiobj\x00"
            )
            # Prepend 26 dummy \xe0 entries into fake old MdlStatus only to force old tag 'I' (73) -> should remap down!
            ms_base = csh.build_template_mdlstatus(
                copy_epoch=1700001000,
                save_epoch=1700002000,
                rev_str=str(rev),
                user_upper="OLDUSER",
                comment_text="Hostname: 'OLDHOST'",
                proe_version="Creo 8.0.0.0",
                new_name_upper=name_up,
                rec_uobj=(1700001000, 111111, -12345, 40),
                cur_uobj=(1700002000, 222222, -12345, dbkey),
                is_assembly=True,
                orig_mdlstatus=None,
            )
            # Splice orig_mid cleanly before cur_uiobj inside fake original
            cu_pos = ms_base.index(b"\xe0\x00cur_uiobj\x00")
            dummy_e0 = b"".join(b"\xe0\x01d" + str(i).encode("ascii") + b"\x00\x00" for i in range(26))
            # Insert dummy \xe0 right before start_idx (doesn't alter template tests)
            si_pos = ms_base.index(b"\xe0\x01start_idx\x00")
            ms = ms_base[:si_pos] + dummy_e0 + ms_base[si_pos:cu_pos] + orig_mid.replace(b"\xe0\x00cur_uiobj\x00", b"") + ms_base[cu_pos:]
        else:
            ms = csh.build_template_mdlstatus(
                copy_epoch=1700001000,
                save_epoch=1700002000,
                rev_str=str(rev),
                user_upper="OLDUSER",
                comment_text="Hostname: 'OLDHOST'",
                proe_version="Creo 8.0.0.0",
                new_name_upper=name_up,
                rec_uobj=(1700001000, 111111, -12345, 40),
                cur_uobj=(1700002000, 222222, -12345, dbkey),
            )
        pdm_dec = csh.build_template_pdmtrail(
            copy_epoch=1700001000,
            save_epoch=1700002000,
            rev_str=str(rev),
            user_upper="OLDUSER",
            comment_text="Hostname: 'OLDHOST'",
            is_assembly=is_assembly,
        )

    model_lzw = csh.lzw_unix(model_dec, maxbits=16, block_mode=False)
    pdm_lzw = csh.lzw_unix(pdm_dec, maxbits=16, block_mode=False)

    cmnm_str = f"{name_low}.{ext}"
    cmnm_val = f"{len(cmnm_str.encode('utf-8')):03x}{cmnm_str}"
    hdr_type = "ASSEMBLY" if is_assembly else "PART"
    header_lines = [
        f"#UGC:2 {hdr_type} 1991 1660 810 1 1 15 3900 2021063 00000000 \\",
        f"#- UOBJ_ID {hdr_uobj[0]} {hdr_uobj[1]} {hdr_uobj[2]}".ljust(69) + "\\",
        f"#- CMNM {cmnm_val}".ljust(69) + "\\",
        "#-END_OF_UGC_HEADER",
    ]
    # Note: non-ASCII CMNM bytes are UTF-8
    raw_hdr_list: List[bytes] = []
    for line in header_lines:
        raw_hdr_list.append(line.encode("utf-8"))
    # Ensure CMNM line uses ASCII placeholder length during synthetic parse_ugc (parse_ugc decodes header ascii):
    # Note real Creo writes UTF-8 in CMNM; for synthetic pure-ASCII base tests, use ASCII old_name in header and test Unicode via target `--name`!
    sections: Dict[str, bytes] = {
        "ND:0:Model_L05_PX:1": model_lzw,
        "BasicData": bd,
        "MdlRefInfo": mri,
        "SyntheticGeom": geom_sec,
        "MdlStatus": ms,
        "ND:0:PDMTrail_L03:1": pdm_lzw,
    }
    ulens = {
        "ND:0:Model_L05_PX:1": len(model_dec),
        "BasicData": len(bd),
        "MdlRefInfo": len(mri),
        "SyntheticGeom": len(geom_sec),
        "MdlStatus": len(ms),
        "ND:0:PDMTrail_L03:1": len(pdm_dec),
    }

    b0_entries = [
        csh.TocEntry("ND:0:Model_L05_PX:1", 0, 0, ulens["ND:0:Model_L05_PX:1"], "1991", "a", "1", 0, 0, 81),
        csh.TocEntry("BasicData", 0, 0, ulens["BasicData"], "1991", "9", "-1", 0, 0, 81),
        csh.TocEntry("MdlRefInfo", 0, 0, ulens["MdlRefInfo"], "1991", "9", "-1", 0, 0, 81),
        csh.TocEntry("SyntheticGeom", 0, 0, ulens["SyntheticGeom"], "1991", "9", "-1", 0, 0, 81),
        csh.TocEntry("NEXT_TOC_ENTRY", 0, 0, 0, "0", "0", "0", 0, 0, 81),
    ]
    b1_entries = [
        csh.TocEntry("MdlStatus", 0, 0, ulens["MdlStatus"], "1991", "9", "-1", 0, 0, 81),
        csh.TocEntry("ND:0:PDMTrail_L03:1", 0, 0, ulens["ND:0:PDMTrail_L03:1"], "1991", "a", "1", 0, 0, 81),
    ]

    ugc = csh.UgcFile(
        header_lines=header_lines,
        banner=b"",
        toc_blocks=[
            csh.TocBlock("#UGC_TOC 1 5 2", True, b0_entries, 81),
            csh.TocBlock("#UGC_TOC 2 2 0", True, b1_entries, 81),
        ],
        sections=sections,
    )
    return csh.build_ugc(
        ugc,
        uobj_time=hdr_uobj[0],
        uobj_rand=hdr_uobj[1],
        uobj_hostid=hdr_uobj[2],
        cmnm_name_lower=name_low,
        uncompressed_lens=ulens,
        model_ext=ext,
    )


class TestCreoHistorySanitizer(unittest.TestCase):
    def test_lzw_and_nd_codecs(self) -> None:
        raw = b"Hello Creo UGC! \xe0\x01int_har\x00\xf8" * 12
        comp = csh.lzw_unix(raw, maxbits=16, block_mode=False)
        self.assertTrue(comp.startswith(b"\x1f\x9d\x10"))
        self.assertEqual(csh.unlzw_unix(comp), raw)

        for v in (0, 1, 127, 128, 16383, 16384, 39982, 2097151, 2097152, 1794733744, -1, -1437127801, -0x80000000, None):
            enc = csh.encode_nd_int(v)
            if v is not None and 0x4000 <= v <= 0x1FFFFF:
                self.assertEqual(len(enc), 3)
            dec, pos = csh.parse_nd_val(enc, 0)
            self.assertEqual(dec, v)
            self.assertEqual(pos, len(enc))

        self.assertEqual(csh.encode_nd_str("ASCII_OK"), b"ASCII_OK")
        self.assertEqual(csh.encode_nd_str("零件测试"), b"\xe8" + "零件测试".encode("utf-8"))
        self.assertEqual(csh.decode_nd_str(csh.encode_nd_str("零件测试")), "零件测试")

    def test_inplace_and_rebuild_preserve_random_num_and_geom(self) -> None:
        orig_bytes = _build_synthetic_ugc(model_name="secret_orig", rev=39982, hdr_uobj=(1700001000, 777888999, -111222333))
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            src = tp / "secret_orig.prt.4"
            dst_in = tp / "clean_part.prt.1"
            dst_rb = tp / "clean_rb.prt.1"
            src.write_bytes(orig_bytes)

            res_in = csh.sanitize_part(
                src, dst_in, user="ALICE", host="Workstation01", timestamp=1794700000
            )
            self.assertEqual(res_in["bad_checksums"], 0)
            self.assertEqual(res_in["leaks"], [])
            u_orig = csh.parse_ugc(orig_bytes)
            u_in = csh.parse_ugc(dst_in.read_bytes())
            self.assertEqual(u_orig.sections["SyntheticGeom"], u_in.sections["SyntheticGeom"])
            self.assertEqual(csh.extract_header_uobj_id(u_in.header_lines)[1], 777888999)

            saves = [(1794700000, "12000"), (1794710000, "25000"), (1794720000, "39982")]
            res_rb = csh.sanitize_part(
                src,
                dst_rb,
                user="BOB",
                host="CleanHost",
                copy_timestamp=1794690000,
                save_history=saves,
                rebuild_template=True,
            )
            self.assertEqual(res_rb["bad_checksums"], 0)
            self.assertEqual(res_rb["leaks"], [])
            u_rb = csh.parse_ugc(dst_rb.read_bytes())
            self.assertEqual(u_orig.sections["SyntheticGeom"], u_rb.sections["SyntheticGeom"])
            self.assertEqual(csh.extract_header_uobj_id(u_rb.header_lines)[1], 777888999)
            self.assertEqual(u_rb.sections["MdlStatus"].count(b"CLEAN_RB.PRT"), 7)  # 1 copy (to_mdl) + 3 saves * 2 (from+to)
            self.assertEqual(u_rb.sections["MdlStatus"].count(b"\xe3\xa7y"), 1)
            self.assertEqual(u_rb.sections["MdlStatus"].count(b"\xa7t"), 8)  # 5 template MdlStored + 3 local MdlStored

    def test_strip_template_single_entry(self) -> None:
        orig_bytes = _build_synthetic_ugc(model_name="secret_orig", rev=55)
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            src = tp / "secret_orig.prt.1"
            dst = tp / "stripped.prt.1"
            src.write_bytes(orig_bytes)
            res = csh.sanitize_part(src, dst, user="CAROL", host="CleanBox", timestamp=1794700000, strip_template=True)
            self.assertEqual(res["bad_checksums"], 0)
            u_dst = csh.parse_ugc(dst.read_bytes())
            self.assertEqual(u_dst.sections["MdlStatus"].count(b"\xa7t"), 1)
            self.assertEqual(u_dst.sections["MdlStatus"].count(b"STRIPPED.PRT"), 2)
            self.assertEqual(u_dst.sections["MdlStatus"].count(b"\xa7y"), 0)

    def test_rename_to_copy_surgical_and_redundant_tag_strip(self) -> None:
        orig_bytes = _build_synthetic_ugc(model_name="renamed_part", rev=888, include_rename_record=True)
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            src = tp / "renamed_part.prt.1"
            out_dir = tp / "out"
            out_dir.mkdir()
            dst = out_dir / "renamed_part.prt.1"
            src.write_bytes(orig_bytes)
            res = csh.sanitize_part(
                src, dst, rename_to_copy=True, from_stem="MMNS_PART_SOLID_ABS"
            )
            self.assertEqual(res["bad_checksums"], 0)
            self.assertEqual(res["pdm_records_converted"], 1)
            u_orig = csh.parse_ugc(orig_bytes)
            u_dst = csh.parse_ugc(dst.read_bytes())
            # Only MdlStatus and PDMTrail changed; Model_L05, BasicData, MdlRefInfo, Geom untouched
            changed = {k for k in u_orig.sections if u_orig.sections[k] != u_dst.sections[k]}
            self.assertEqual(changed, {"MdlStatus", "ND:0:PDMTrail_L03:1"})
            self.assertNotIn(b"\xe3\x93\xb5\xe2\x02", u_dst.sections["MdlStatus"])
            # Earlier feature rename (u_item.type=3) must stay preserved
            self.assertIn(b"\xe3\x93\xb5\xe2\x03", u_dst.sections["MdlStatus"])
            # Redundant `\xf7<ms_tag>` on subsequent MdlStored must be stripped cleanly
            self.assertNotIn(b"\xf7\x1a\xe3888\x00", u_dst.sections["MdlStatus"])
            self.assertIn(b"\xe3888\x00", u_dst.sections["MdlStatus"])

    def test_assembly_model_items_data_and_0xe4_verkey(self) -> None:
        asm_bytes = _build_synthetic_ugc(
            model_name="top_asm",
            is_assembly=True,
            rev=676,
            dbkey=65,
            hdr_uobj=(1558864312, 1854085890, 1786521980),
            with_asm_matrix_token=True,
        )
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            src = tp / "top_asm.asm.4"
            out_dir = tp / "out"
            out_dir.mkdir()
            dst = out_dir / "top_asm.asm.4"
            src.write_bytes(asm_bytes)
            saves = [(1795600000, "200"), (1795610000, "400"), (1795620000, "550"), (1795630000, "676")]
            res = csh.sanitize_part(
                src,
                dst,
                user="ENGINEER",
                host="BuildHost",
                copy_timestamp=1795590000,
                save_history=saves,
                rebuild_template=True,
            )
            self.assertEqual(res["bad_checksums"], 0)
            self.assertEqual(res["leaks"], [])
            u_dst = csh.parse_ugc(dst.read_bytes())
            ms = u_dst.sections["MdlStatus"]
            self.assertIn(b"MMNS_ASM_DESIGN_ABS.ASM", ms)
            # Old 26 dummy \xe0 removed -> model_items_data elem tag must remap from 'I'(73) to '/'(47)
            self.assertIn(b"\xe0\x00model_items_data\x00\xf1\xf8\x02\xf7/\xfb\xe3", ms)
            self.assertNotIn(b"\xf7I", ms)
            self.assertIn(b"\xe0\x00cur_uiobj\x00\xf2\xe3\xf7 \xe3", ms)
            # Verify 0xe4 transform bytes in Model_L05_PX stayed intact while VerKey updated
            mdec = csh.unlzw_unix(u_dst.sections["ND:0:Model_L05_PX:1"])
            self.assertIn(b"\xe4\x01\x02", mdec)
            self.assertIn(csh.encode_nd_int(1795630000), mdec)

    def test_batch_timeline_constraints_and_readonly_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            src = tp / "src"
            dst = tp / "dst"
            src.mkdir()
            (src / "comp_a.prt.2").write_bytes(_build_synthetic_ugc(model_name="comp_a", rev=400))
            (src / "comp_b.prt.5").write_bytes(_build_synthetic_ugc(model_name="comp_b", rev=1200))
            (src / "top_asm.asm.4").write_bytes(
                _build_synthetic_ugc(model_name="top_asm", is_assembly=True, rev=676, with_asm_matrix_token=True)
            )

            with self.assertRaises(ValueError):
                bst.run_batch(src, src, datetime(2026, 11, 14))

            plan = bst.run_batch(
                src_dir=src,
                dst_dir=dst,
                start_date=datetime(2026, 11, 14),
                user="ENGINEER",
                host="Workstation",
                hour_min=10,
                hour_max=22,
                min_gap_hours=2.0,
                asm_delay_hours=6.0,
                seed=42,
            )
            self.assertEqual(len(plan), 3)
            copy_times = [item["copy_ep"] for item in plan.values()]
            self.assertEqual(len(set(copy_times)), 3)

            max_prt_last = 0
            for fname, item in plan.items():
                ts_all = [item["copy_ep"]] + [ep for ep, _ in item["saves"]]
                self.assertEqual(len(item["saves"]), item["x"])
                self.assertEqual(item["saves"][-1][1], str(item["final_rev"]))
                for ep in ts_all:
                    hr = datetime.fromtimestamp(ep).hour
                    self.assertTrue(10 <= hr <= 22)
                for a, b in zip(ts_all, ts_all[1:]):
                    self.assertGreaterEqual(b - a, 7200)
                if fname.endswith(".4") and ".asm." in fname:
                    asm_copy = item["copy_ep"]
                else:
                    max_prt_last = max(max_prt_last, ts_all[-1])
            self.assertGreaterEqual(asm_copy - max_prt_last, 6 * 3600)


if __name__ == "__main__":
    unittest.main()
