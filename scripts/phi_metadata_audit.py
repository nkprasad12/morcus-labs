#!/usr/bin/env python3
"""
Text-free metadata auditor for a local PHI 5.x CD-ROM directory using pybycus.

Emits ONLY structural, quantitative, and encoding metadata (file sizes,
AUTHTAB.DIR, .IDT work/citation-level headers, per-work line/word counts,
citation-tuple shapes, Beta Code escape counts, and pybycus parser diagnostics).
Never outputs body text from any work.

Usage:
    PYTHONPATH=/path/to/pybycus python3 scripts/phi_metadata_audit.py \
        --phi-dir /path/to/PHI5 \
        --output data/phi-cd-metadata.json

Optional:
    --include-bib   Also include bibliographic catalog entries from LAT9999.TXT
                    (author/work edition citations only; no ancient text).
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
import traceback
import unicodedata
from typing import Any

import pybycus.authtab
import pybycus.beta
import pybycus.file
import pybycus.idt
import pybycus.txt

# Raw Beta Code escape token: escape char + optional digits + optional backtick
BETA_ESCAPE_RE = re.compile(r"([$&\^@\{\}<>\"\[\]%#])(\d*)(`?)")

# Word token in NFC-normalized UTF-8 text (Latin or Greek letters + any leftover combining marks)
WORD_RE = re.compile(
    r"[A-Za-z\u00C0-\u024F\u0370-\u03FF\u1E00-\u1FFF\u0300-\u036F]+",
    re.UNICODE,
)
LATIN_CHAR_RE = re.compile(r"[A-Za-z\u00C0-\u024F\u1E00-\u1EFF]")
GREEK_CHAR_RE = re.compile(r"[\u0370-\u03FF\u1F00-\u1FFF]")

LEVEL_NAMES = {
    0x8: "z",
    0x9: "y",
    0xA: "x",
    0xB: "w",
    0xC: "v",
    0xD: "n",
}


class RawTxtReader(pybycus.file.File):
    """Subclass of pybycus.file.File that keeps raw Beta Code strings alongside
    converted UTF-8 and records parser anomalies without crashing the whole audit."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.anomalies: list[str] = []
        self.unknown_descriptors: set[int] = set()
        self.records: list[tuple[dict[int, str], str]] = []

        try:
            while True:
                b = self.peek_ubyte()
                if b is None:
                    break
                if b == 0x00:
                    _ = self.read_ubyte()
                elif b > 0x7F:
                    self.read_id()
                else:
                    self.records.append((self._id.copy(), self.read_raw_string()))
        finally:
            self._f.close()

    def read_raw_string(self) -> str:
        chars: list[str] = []
        while True:
            b = self.peek_ubyte()
            if b is None or b > 0x7F:
                break
            chars.append(chr(self.read_ubyte()))
        return "".join(chars)

    def read_id(self):  # noqa: C901 - mirrors pybycus.file.File.read_id safely
        level = None
        token = None

        while True:
            b = self.peek_ubyte()
            if b is None or b <= 0x7F:
                break
            code = self.read_ubyte()
            left, right = (code & 0xF0) >> 4, code & 0x0F

            if left == 0xF:
                continue

            if left == 0xE:
                level = self.read_ubyte()
                if not (0x80 <= level <= 0x83) and level not in (
                    0xE3,
                    0xE4,
                    0xEC,
                    0xFA,
                    0xFB,
                ):
                    self.unknown_descriptors.add(level)
            elif 0x8 <= left <= 0xD:
                level = left

            if right == 0x0:
                prev = self._id.get(level, "0")
                level_s = [i for i in re.split(r"([A-Za-z]+)", prev) if i]
                if not level_s:
                    level_s = ["0"]
                if re.match(r"^1[\-‐]2$", level_s[-1]):
                    level_s[-1] = "1-3"
                elif re.match(r"^39[\-‐]40$", level_s[-1]):
                    level_s[-1] = "40"
                elif re.match(r"^[0-9]+$", level_s[-1]):
                    level_s[-1] = str(int(level_s[-1]) + 1)
                else:
                    level_s[-1] = level_s[-1][:-1] + chr(ord(level_s[-1][-1]) + 1)
                self._id[level] = "".join(level_s)
            elif 0x1 <= right <= 0x7:
                self._id[level] = str(right)
            elif right == 0x8:
                self._id[level] = str(self.read_ubyte7())
            elif right == 0x9:
                self._id[level] = str(self.read_ubyte7()) + chr(self.read_ubyte7())
            elif right == 0xA:
                self._id[level] = str(self.read_ubyte7()) + self.read_cstring()
            elif right == 0xB:
                self._id[level] = str(self.read_ushort14())
            elif right == 0xC:
                self._id[level] = str(self.read_ushort14()) + chr(self.read_ubyte7())
            elif right == 0xD:
                self._id[level] = str(self.read_ushort14()) + self.read_cstring()
            elif right == 0xE:
                # Note: upstream pybycus has `+= self.read_ubyte7()` (int); fix to chr()
                self.anomalies.append("id_right_0x0e_used")
                self._id[level] = self._id.get(level, "") + chr(self.read_ubyte7())
            elif right == 0xF:
                self._id[level] = self.read_cstring()

            if level is not None and 0x8 <= level <= 0xD:
                for i in range(0x8, level):
                    self._id[i] = "1"

        return level, token


def reset_beta_quote_state() -> None:
    """pybycus.beta.BetaCode.ESCAPE_QUOTES stores mutable state on the class dict."""
    for entry in pybycus.beta.BetaCode.ESCAPE_QUOTES.values():
        entry["state"] = True


def audit_txt_file(txt_path: str) -> dict[str, Any]:
    """Compute text-free per-work statistics for a single .TXT file."""
    reader = RawTxtReader(txt_path)
    works: dict[str, dict[str, Any]] = {}

    # Temporary per-work tracking sets
    distinct_level_vals: dict[str, dict[str, set[str]]] = {}
    seen_grouped_ids: dict[str, set[str]] = {}
    last_grouped_id: dict[str, str | None] = {}

    for id_map, raw_line in reader.records:
        author_code = id_map.get(0x80, "")
        work_code = id_map.get(0x81, "")
        key = f"{author_code}.{work_code}"

        if key not in works:
            works[key] = {
                "authorCode": author_code,
                "workCode": work_code,
                "authorAbbr": id_map.get(0x83),
                "workAbbr": id_map.get(0x82),
                "lineCount": 0,
                "wordCount": 0,
                "latinCharCount": 0,
                "greekCharCount": 0,
                "hyphenatedLineEnds": 0,
                "nonLatinGreekLineCount": 0,
                "nonLetterLinePatterns": collections.Counter(),
                "multilineGreekOpenCount": 0,
                "betaCodeCounts": collections.Counter(),
                "descriptorLevelsUsed": set(),
                "hasDotsInId": False,
                "nonContiguousDuplicateIds": 0,
                "nonNumericIdTags": set(),
                "sampleIdTuples": [],
            }
            distinct_level_vals[key] = {name: set() for name in LEVEL_NAMES.values()}
            seen_grouped_ids[key] = set()
            last_grouped_id[key] = None

        w = works[key]
        w["lineCount"] += 1

        # Record descriptor keys present on this line
        for k in id_map:
            if k >= 0xE0:
                w["descriptorLevelsUsed"].add(hex(k))

        # Citation-level shape
        tuple_vals: dict[str, str] = {}
        for k, name in LEVEL_NAMES.items():
            if k in id_map:
                val = id_map[k]
                tuple_vals[name] = val
                distinct_level_vals[key][name].add(val)
                if "." in val:
                    w["hasDotsInId"] = True
                if not val.isdigit() and len(val) <= 12 and len(w["nonNumericIdTags"]) < 30:
                    w["nonNumericIdTags"].add(val)

        if len(w["sampleIdTuples"]) < 3:
            w["sampleIdTuples"].append(tuple_vals)

        # Mirror process_phi_json.ts grouping check: contiguity of parent levels excluding leaf z
        group_key = "|".join(
            f"{name}={tuple_vals[name]}"
            for name in ("n", "v", "w", "x", "y")
            if name in tuple_vals
        )
        if group_key != last_grouped_id[key]:
            if group_key in seen_grouped_ids[key]:
                w["nonContiguousDuplicateIds"] += 1
            seen_grouped_ids[key].add(group_key)
            last_grouped_id[key] = group_key

        # Raw Beta Code escape census + detect unclosed Greek ($) at end of line
        in_greek = False
        for m in BETA_ESCAPE_RE.finditer(raw_line):
            esc, digits, _ = m.groups()
            token = f"{esc}{digits}" if digits else esc
            w["betaCodeCounts"][token] += 1
            if esc == "$":
                in_greek = True
            elif esc == "&":
                in_greek = False
        if in_greek:
            w["multilineGreekOpenCount"] += 1

        # Convert via pybycus for word & script counts (no text stored)
        reset_beta_quote_state()
        converted = unicodedata.normalize("NFC", pybycus.beta.convert(raw_line)).strip()

        words = [
            tok
            for tok in WORD_RE.findall(converted)
            if LATIN_CHAR_RE.search(tok) or GREEK_CHAR_RE.search(tok)
        ]
        w["wordCount"] += len(words)
        w["latinCharCount"] += len(LATIN_CHAR_RE.findall(converted))
        w["greekCharCount"] += len(GREEK_CHAR_RE.findall(converted))

        if converted and converted[-1] in "-\u2010\u2011":
            w["hyphenatedLineEnds"] += 1

        if not words:
            w["nonLatinGreekLineCount"] += 1
            # Safe to record pattern only when strictly free of letters
            if len(converted) <= 20 and not re.search(r"[^\W\d_]", converted):
                if len(w["nonLetterLinePatterns"]) < 15:
                    w["nonLetterLinePatterns"][converted] += 1

    # Finalize JSON-serializable structures
    out_works: dict[str, Any] = {}
    for key, w in sorted(works.items()):
        populated = {
            name: len(vals)
            for name, vals in distinct_level_vals[key].items()
            if vals
        }
        out_works[key] = {
            "authorCode": w["authorCode"],
            "workCode": w["workCode"],
            "authorAbbr": w["authorAbbr"],
            "workAbbr": w["workAbbr"],
            "lineCount": w["lineCount"],
            "wordCount": w["wordCount"],
            "latinCharCount": w["latinCharCount"],
            "greekCharCount": w["greekCharCount"],
            "hyphenatedLineEnds": w["hyphenatedLineEnds"],
            "nonLatinGreekLineCount": w["nonLatinGreekLineCount"],
            "nonLetterLinePatterns": dict(w["nonLetterLinePatterns"]),
            "multilineGreekOpenCount": w["multilineGreekOpenCount"],
            "betaCodeCounts": dict(sorted(w["betaCodeCounts"].items())),
            "idProfile": {
                "populatedLevelDistinctCounts": populated,
                "descriptorLevelsUsed": sorted(w["descriptorLevelsUsed"]),
                "hasDotsInId": w["hasDotsInId"],
                "nonContiguousDuplicateParentIds": w["nonContiguousDuplicateIds"],
                "nonNumericIdTags": sorted(w["nonNumericIdTags"]),
                "sampleIdTuples": w["sampleIdTuples"],
            },
        }

    return {
        "works": out_works,
        "unknownDescriptors": sorted(hex(x) for x in reader.unknown_descriptors),
        "anomalies": sorted(set(reader.anomalies)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Emit a text-free metadata audit JSON for a local PHI CD directory."
    )
    parser.add_argument(
        "--phi-dir",
        required=True,
        help="Path to directory containing AUTHTAB.DIR, LAT*.IDT, LAT*.TXT, etc.",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Path to write JSON metadata report.",
    )
    parser.add_argument(
        "--include-bib",
        action="store_true",
        help="Also include bibliographic catalog lines from LAT9999.TXT (no ancient text).",
    )
    args = parser.parse_args()

    phi_dir = args.phi_dir
    if not os.path.isdir(phi_dir):
        print(f"Error: not a directory: {phi_dir}", file=sys.stderr)
        return 1

    # 1. File inventory (names + exact byte sizes)
    entries = sorted(os.listdir(phi_dir))
    by_upper = {name.upper(): os.path.join(phi_dir, name) for name in entries}
    file_inventory = [
        {"name": name, "bytes": os.path.getsize(os.path.join(phi_dir, name))}
        for name in entries
        if os.path.isfile(os.path.join(phi_dir, name))
    ]

    report: dict[str, Any] = {
        "schemaVersion": 1,
        "fileCount": len(file_inventory),
        "fileInventory": file_inventory,
        "authtab": None,
        "authtabError": None,
        "authors": {},
        "bibliography": None,
        "errors": [],
    }

    # 2. AUTHTAB.DIR
    if "AUTHTAB.DIR" in by_upper:
        try:
            report["authtab"] = pybycus.authtab.content(by_upper["AUTHTAB.DIR"])
        except Exception as exc:  # noqa: BLE001
            report["authtabError"] = f"{type(exc).__name__}: {exc}"

    # 3. Discover all LATxxxx / CIVxxxx stems
    stems = sorted(
        {
            upper[:-4]
            for upper in by_upper
            if re.match(r"^(LAT|CIV)\d{4}\.(IDT|TXT)$", upper)
        }
    )

    for stem in stems:
        if stem == "LAT9999":
            continue

        author_entry: dict[str, Any] = {
            "stem": stem,
            "idt": None,
            "idtError": None,
            "txtStats": None,
            "txtError": None,
        }

        idt_key = f"{stem}.IDT"
        if idt_key in by_upper:
            try:
                author_entry["idt"] = pybycus.idt.content(by_upper[idt_key])
            except Exception as exc:  # noqa: BLE001
                author_entry["idtError"] = f"{type(exc).__name__}: {exc}"
                report["errors"].append({"file": idt_key, "error": author_entry["idtError"]})

        txt_key = f"{stem}.TXT"
        if txt_key in by_upper:
            try:
                author_entry["txtStats"] = audit_txt_file(by_upper[txt_key])
            except Exception as exc:  # noqa: BLE001
                author_entry["txtError"] = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}"
                report["errors"].append({"file": txt_key, "error": f"{type(exc).__name__}: {exc}"})

        report["authors"][stem] = author_entry

    # 4. Optional LAT9999.TXT bibliography catalog
    if args.include_bib and "LAT9999.TXT" in by_upper:
        try:
            bib_reader = RawTxtReader(by_upper["LAT9999.TXT"])
            bib_rows = []
            for id_map, raw_line in bib_reader.records:
                reset_beta_quote_state()
                bib_rows.append(
                    {
                        "id": {hex(k): v for k, v in id_map.items()},
                        "line": pybycus.beta.convert(raw_line),
                    }
                )
            report["bibliography"] = bib_rows
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(
                {"file": "LAT9999.TXT", "error": f"{type(exc).__name__}: {exc}"}
            )

    out_dir = os.path.dirname(os.path.abspath(args.output))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(
        f"Wrote {args.output}: {len(stems)} stems scanned, "
        f"{len(report['errors'])} parser errors."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
