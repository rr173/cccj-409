"""Deterministic acceptance-data generation for the subtitle archive.

The million-line shape used by the performance scenario is:

* every line contains the common, space-delimited token ``演出``;
* one rare token ``星尘琥珀`` occurs on one specially marked line;
* a common caption line is at line 100;
* one insertion before line 100 shifts every later line number by one.

Because the index is keyed by immutable line-block UIDs and layout chunks, the
million existing postings do not need to be rewritten when line numbers move.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Tuple

PLAY_ID = "acceptance"
COMMON_TOKEN = "演出"
RARE_TOKEN = "星尘琥珀"
ANCHOR_TOKEN = "晚安"
INSERT_LINE = "插入提示 请安静 入场"
REINSERT_LINE = INSERT_LINE


def positions_for_size(line_count: int) -> Dict[str, int]:
    if line_count < 1:
        raise ValueError("line_count must be positive")
    anchor = 100 if line_count >= 1000 else max(1, line_count // 10)
    rare = 777777 if line_count >= 777777 else max(anchor + 10, line_count // 2)
    cited = 500000 if line_count >= 500000 else min(line_count, rare + 100)
    # Keep the special lines distinct and inside the file.
    rare = min(rare, line_count)
    cited = min(cited, line_count)
    if rare <= anchor:
        rare = min(line_count, anchor + 1)
    if cited <= anchor or cited == rare:
        cited = min(line_count, max(anchor + 1, rare + 1))
    return {"anchor": anchor, "rare": rare, "cited": cited}


def line_text(index: int, positions: Dict[str, int]) -> str:
    if index == positions["anchor"]:
        return f"{index} 常见字幕 晚安 剧场 演出 谢谢 观看"
    if index == positions["rare"]:
        return f"第 {index} 行 演出 字幕 编号 {index} 稀有词 星尘琥珀 终幕"
    return f"第 {index} 行 演出 字幕 编号 {index}"


def expected_scenario(line_count: int) -> Dict[str, object]:
    positions = positions_for_size(line_count)
    anchor = positions["anchor"]
    rare = positions["rare"]
    cited = positions["cited"]
    return {
        "play_id": PLAY_ID,
        "line_count": line_count,
        "common_token": COMMON_TOKEN,
        "rare_token": RARE_TOKEN,
        "anchor_token": ANCHOR_TOKEN,
        "positions_v1": positions,
        "anchor_line_v1": anchor,
        "anchor_text_v1": line_text(anchor, positions),
        "rare_line_v1": rare,
        "rare_text_v1": line_text(rare, positions),
        "cited_line_v1": cited,
        "cited_text_v1": line_text(cited, positions),
        "insert_line_text": INSERT_LINE,
        "inserted_line_v2": anchor,
        "anchor_line_v2": anchor + 1,
        "rare_line_v2": rare + 1,
        "cited_line_v2": cited + 1,
        "common_caption_reinsert_v3": {
            "citation_version": 2,
            "citation_line": anchor + 1,
            "target_version": 3,
            "target_line": anchor + 1,
            "text": line_text(anchor, positions),
            "reason": "line_occurrence_removed",
        },
        "inserted_line_reinsert_v4": {
            "citation_version": 2,
            "citation_line": anchor,
            "target_version": 4,
            "target_line": anchor,
            "text": INSERT_LINE,
            "reason": "line_occurrence_removed",
        },
        "reinserted_line_v3": anchor,
        "reinsert_text_v3": REINSERT_LINE,
        "citation_to_expire": {
            "old_version": 2,
            "line": anchor,
            "text": INSERT_LINE,
            "target_version": 3,
        },
        "preserved_citation": {
            "old_version": 1,
            "line": cited,
            "text": line_text(cited, positions),
            "target_version": 2,
            "new_line": cited + 1,
        },
        "anchor_citation": {
            "old_version": 1,
            "line": anchor,
            "text": line_text(anchor, positions),
            "target_version": 2,
            "new_line": anchor + 1,
        },
    }


def write_corpus(output_path: str | Path, line_count: int) -> Dict[str, object]:
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    positions = positions_for_size(line_count)
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        for index in range(1, line_count + 1):
            handle.write(line_text(index, positions))
            handle.write("\n")
    expected = expected_scenario(line_count)
    expected_path = output.with_suffix(output.suffix + ".expected.json")
    expected_path.write_text(
        json.dumps(expected, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return expected


def write_acceptance_bundle(output_dir: str | Path, line_count: int) -> Tuple[Path, Path]:
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    corpus_path = directory / "corpus.txt"
    expected = write_corpus(corpus_path, line_count)
    (directory / "insert_line.txt").write_text(INSERT_LINE + "\n", encoding="utf-8")
    (directory / "reinsert_line.txt").write_text(REINSERT_LINE + "\n", encoding="utf-8")
    (directory / "expected.json").write_text(
        json.dumps(expected, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return corpus_path, directory / "expected.json"
