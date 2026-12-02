#!/usr/bin/env python3
"""End-to-end acceptance and record-budget check.

Default run uses a small deterministic corpus so CI is fast:

    python3 scripts/acceptance_check.py

The required million-line performance sample is:

    python3 scripts/acceptance_check.py --million --work-dir acceptance-run/million

The script starts real HTTP server subprocesses, restarts them to measure from
an empty process cache, exercises versioned search/pagination/citation
migration, and performs a SIGKILL recovery test between correction and
publication.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC))

from subtitle_archive.acceptance_data import (  # noqa: E402
    INSERT_LINE,
    PLAY_ID,
    RARE_TOKEN,
    write_acceptance_bundle,
)
from subtitle_archive.store import ArchiveStore  # noqa: E402

RARE_INDEX_BUDGET = 512
CORRECTION_RECORD_BUDGET = 4096


class FailureCollector:
    def __init__(self) -> None:
        self.failures: List[str] = []
        self.checks = 0

    def check(self, condition: bool, name: str, detail: Any = "") -> bool:
        self.checks += 1
        if condition:
            print(f"  PASS  {name}")
            return True
        message = f"FAIL  {name}"
        if detail != "":
            message += f" :: {detail}"
        print(f"  {message}")
        self.failures.append(name)
        return False

    def require(self, condition: bool, name: str, detail: Any = "") -> None:
        if not self.check(condition, name, detail):
            raise AssertionError(name)


def http_request(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 120.0,
) -> Tuple[int, Dict[str, Any]]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            body = {"raw": raw.decode("utf-8", errors="replace")}
        return exc.code, body


def query_url(base: str, path: str, params: Dict[str, Any]) -> str:
    query = urllib.parse.urlencode(
        {key: str(value) for key, value in params.items() if value is not None}
    )
    return f"{base}{path}?{query}" if query else f"{base}{path}"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ServerProcess:
    def __init__(self, db_path: Path, name: str, work_dir: Path):
        self.db_path = db_path
        self.name = name
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path = work_dir / f"server-{name}.log"
        self.log_handle = self.log_path.open("wb")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "subtitle_archive.cli",
                "--db",
                str(db_path),
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=self.log_handle,
            stderr=subprocess.STDOUT,
        )

    def wait_healthy(self, timeout: float = 40.0) -> None:
        deadline = time.time() + timeout
        last_error = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"server {self.name} exited early; see {self.log_path}\n"
                    + self.log_path.read_text(errors="replace")[-4000:]
                )
            try:
                status, body = http_request("GET", f"{self.base}/health", timeout=2)
                if status == 200 and body.get("ok") is True:
                    return
            except Exception as exc:  # noqa: BLE001
                last_error = repr(exc)
            time.sleep(0.1)
        raise RuntimeError(f"server {self.name} did not become healthy: {last_error}")

    def stop(self, kill: bool = False) -> None:
        if self.proc.poll() is None:
            if kill:
                self.proc.kill()
            else:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=8)
        self.log_handle.close()

    def get_metrics(self) -> Dict[str, int]:
        status, body = http_request("GET", f"{self.base}/admin/metrics")
        if status != 200:
            raise RuntimeError(f"metrics failed: {status} {body}")
        return body["counts"]

    def reset_metrics(self) -> Dict[str, int]:
        status, body = http_request("POST", f"{self.base}/admin/metrics/reset", {})
        if status != 200:
            raise RuntimeError(f"metrics reset failed: {status} {body}")
        return body["counts"]


def search(server: ServerProcess, version: int, q: str, **params: Any) -> Dict[str, Any]:
    status, body = http_request(
        "GET", query_url(server.base, f"/plays/{PLAY_ID}/versions/{version}/search", {"q": q, **params})
    )
    if status != 200:
        raise AssertionError(f"search failed {status}: {body}")
    return body


def verify(server: ServerProcess, payload: Dict[str, Any]) -> Dict[str, Any]:
    status, body = http_request(
        "POST", f"{server.base}/plays/{PLAY_ID}/citations/verify", payload
    )
    if status != 200:
        raise AssertionError(f"verify failed {status}: {body}")
    return body["verification"]


def stage_and_publish_insert(
    server: ServerProcess, expected: Dict[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    status, body = http_request(
        "POST",
        f"{server.base}/plays/{PLAY_ID}/corrections",
        {
            "operation": "insert",
            "base_version": 1,
            "before_line": expected["anchor_line_v1"],
            "text": INSERT_LINE,
        },
    )
    if status != 201:
        raise AssertionError(f"stage insertion failed {status}: {body}")
    correction = body["correction"]
    status, body = http_request(
        "POST", f"{server.base}/corrections/{correction['correction_id']}/publish", {}
    )
    if status != 200:
        raise AssertionError(f"publish insertion failed {status}: {body}")
    return correction, body["publication"]


def run_main_scenario(work_dir: Path, line_count: int, checks: FailureCollector) -> Dict[str, Any]:
    data_dir = work_dir / "acceptance-data"
    corpus_path, expected_path = write_acceptance_bundle(data_dir, line_count)
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    db_path = work_dir / "archive.db"

    print(f"\n[setup] generating/importing {line_count} lines into {db_path}")
    store = ArchiveStore(db_path)
    corpus_text = corpus_path.read_text(encoding="utf-8")
    store.import_play(play_id=PLAY_ID, title="剧场字幕验收", text=corpus_text)
    checks.check(db_path.exists(), "archive database created", db_path)

    # First process: ordinary HTTP API and smoke tests from a fresh server.
    server1 = ServerProcess(db_path, "api", work_dir)
    try:
        server1.wait_healthy()
        status, health = http_request("GET", f"{server1.base}/health")
        checks.require(status == 200 and health["ok"] is True, "health endpoint")

        smoke = {
            "play_id": "http-smoke",
            "title": "HTTP smoke",
            "text": "Hello WORLD\nhello world\nHello hello HELLO\n剧场 谢谢",
        }
        status, body = http_request("POST", f"{server1.base}/plays", smoke)
        checks.require(status == 201, "HTTP initial import", body)

        status, body = http_request(
            "GET", query_url(server1.base, "/plays/http-smoke/versions/1/search", {"q": "HELLO", "limit": 50})
        )
        lines = [item["line"] for item in body.get("results", [])] if status == 200 else []
        checks.check(status == 200 and lines == [1, 2, 3], "NFC/casefold search and one hit per line", (status, lines, body))

        status, body = http_request(
            "GET", query_url(server1.base, "/plays/http-smoke/versions/1/search", {"q": "剧场"})
        )
        checks.check(status == 200 and [r["line"] for r in body["results"]] == [4], "Unicode token search", body)

        status, body = http_request(
            "GET", query_url(server1.base, f"/plays/{PLAY_ID}/versions/1/search", {"q": "演出", "limit": 50})
        )
        first_lines = [r["line"] for r in body.get("results", [])] if status == 200 else []
        checks.check(status == 200 and len(first_lines) == 50 and first_lines == list(range(1, 51)),
                     "first paginated common-word page", (status, first_lines[:5], body))
        cursor = body.get("next_cursor")
        checks.check(bool(cursor) and body.get("has_more") is True, "cursor returned for more pages", body)
        if cursor:
            status, page2 = http_request(
                "GET", query_url(
                    server1.base,
                    f"/plays/{PLAY_ID}/versions/1/search",
                    {"q": "演出", "limit": 50, "cursor": cursor},
                )
            )
            second_lines = [r["line"] for r in page2.get("results", [])] if status == 200 else []
            checks.check(status == 200 and second_lines[:3] == [51, 52, 53],
                         "cursor next page continues at line 51", (status, second_lines[:5]))

        status, line_body = http_request(
            "GET", f"{server1.base}/plays/{PLAY_ID}/versions/1/lines/{expected['rare_line_v1']}"
        )
        checks.check(status == 200 and line_body["line"]["text"] == expected["rare_text_v1"],
                     "original rare line is readable", line_body)

        verification = verify(server1, {
            "old_version": 1,
            "line": expected["cited_line_v1"],
            "quote": expected["cited_text_v1"],
            "target_version": 1,
        })
        checks.check(verification["valid"] is True and verification["reason"] == "same_version",
                     "same-version citation verifies", verification)
    finally:
        server1.stop()

    # Restart from an empty server-process cache for the measured sample.
    print("\n[performance] restarting server with empty process cache")
    server = ServerProcess(db_path, "performance", work_dir)
    report: Dict[str, Any] = {"line_count": line_count}
    try:
        server.wait_healthy()
        server.reset_metrics()

        rare = search(server, 1, RARE_TOKEN, limit=50)
        rare_counts = server.get_metrics()
        report["rare_query_counts"] = rare_counts
        checks.require(rare["returned"] == 1, "rare word returns one line", rare)
        checks.check(
            rare["results"][0]["line"] == expected["rare_line_v1"]
            and rare["results"][0]["text"] == expected["rare_text_v1"],
            "rare query returns correct v1 line and verbatim text",
            rare["results"],
        )
        non_returned_records = rare_counts["index_reads"] + rare_counts["metadata_reads"]
        checks.check(
            non_returned_records <= RARE_INDEX_BUDGET
            and rare_counts["body_reads"] <= rare["returned"],
            f"rare page reads <= {RARE_INDEX_BUDGET} index/metadata records plus returned bodies",
            rare_counts,
        )
        print(f"  INFO rare query counts: {rare_counts}")

        server.reset_metrics()
        correction, publication = stage_and_publish_insert(server, expected)
        correction_counts = server.get_metrics()
        report["insert_correction_counts"] = correction_counts
        report["insert_publication"] = publication
        checks.check(publication["version"] == 2 and publication["line_count"] == line_count + 1,
                     "insertion publishes complete version 2", publication)
        checks.check(
            correction_counts["total_records"] <= CORRECTION_RECORD_BUDGET,
            f"small correction+publication touches <= {CORRECTION_RECORD_BUDGET} records",
            correction_counts,
        )
        print(f"  INFO insertion correction counts: {correction_counts}")

        versions_status, versions_body = http_request(
            "GET", f"{server.base}/plays/{PLAY_ID}/versions"
        )
        versions = versions_body.get("versions", [])
        checks.check(versions_status == 200 and [v["version"] for v in versions] == [1, 2],
                     "version list contains immutable v1 and new v2", versions)

        rare_v2 = search(server, 2, RARE_TOKEN, limit=50)
        checks.require(rare_v2["returned"] == 1, "rare word still found in v2", rare_v2)
        checks.check(
            rare_v2["results"][0]["line"] == expected["rare_line_v2"]
            and rare_v2["results"][0]["text"] == expected["rare_text_v1"],
            "insertion shifts rare hit line number without changing text/identity",
            rare_v2["results"],
        )

        preserved = verify(server, {
            "old_version": 1,
            "line": expected["cited_line_v1"],
            "quote": expected["cited_text_v1"],
            "target_version": 2,
        })
        checks.check(
            preserved["valid"] is True
            and preserved["target_line"] == expected["cited_line_v2"]
            and preserved["target_text"] == expected["cited_text_v1"],
            "old citation maps to shifted same line in v2",
            preserved,
        )

        anchor_citation = verify(server, {
            "old_version": 1,
            "line": expected["anchor_line_v1"],
            "quote": expected["anchor_text_v1"],
            "target_version": 2,
        })
        checks.check(
            anchor_citation["valid"] is True
            and anchor_citation["target_line"] == expected["anchor_line_v2"],
            "caption immediately after insertion shifts by one and remains valid",
            anchor_citation,
        )

        common_first = search(server, 2, "演出", limit=50)
        checks.check(
            [r["line"] for r in common_first["results"]] == list(range(1, 51)),
            "v2 first page before insertion remains numbered 1..50",
            [r["line"] for r in common_first["results"][:5]],
        )
        shifted_page = search(server, 2, "演出", limit=50, after_line=expected["cited_line_v1"])
        first_shifted = shifted_page["results"][0] if shifted_page["results"] else {}
        checks.check(
            shifted_page["returned"] > 0
            and first_shifted.get("line") == expected["cited_line_v2"]
            and first_shifted.get("text") == expected["cited_text_v1"],
            "common-word page reads shifted million-corpus coordinate correctly",
            shifted_page["results"][:3],
        )

        wrong_quote = verify(server, {
            "old_version": 1,
            "line": expected["cited_line_v1"],
            "quote": "这个引文与存档原文不一致",
            "target_version": 2,
        })
        checks.check(wrong_quote["valid"] is False and wrong_quote["reason"] == "quote_mismatch",
                     "incorrect quote is rejected", wrong_quote)

        # v3: delete the common caption (now at v2 line anchor+1) and insert
        # the identical text back as a new physical line occurrence.
        common_v2_line = int(expected["anchor_line_v2"])
        status, body = http_request(
            "POST",
            f"{server.base}/plays/{PLAY_ID}/corrections",
            {
                "operation": "replace",
                "base_version": 2,
                "start_line": common_v2_line,
                "end_line": common_v2_line,
                "text": expected["anchor_text_v1"],
            },
        )
        checks.require(status == 201, "stage common-caption delete/reinsert", body)
        common_corr = body["correction"]
        status, body = http_request(
            "POST", f"{server.base}/corrections/{common_corr['correction_id']}/publish", {}
        )
        checks.require(status == 200 and body["publication"]["version"] == 3,
                       "publish common-caption verbatim reinsertion as v3", body)

        common_expired_from_v2 = verify(server, {
            "old_version": 2,
            "line": common_v2_line,
            "quote": expected["anchor_text_v1"],
            "target_version": 3,
        })
        checks.check(
            common_expired_from_v2["valid"] is False
            and common_expired_from_v2["reason"] == "line_occurrence_removed",
            "common caption deleted and reinserted identically expires v2 citation",
            common_expired_from_v2,
        )
        common_expired_from_v1 = verify(server, {
            "old_version": 1,
            "line": expected["anchor_line_v1"],
            "quote": expected["anchor_text_v1"],
            "target_version": 3,
        })
        checks.check(
            common_expired_from_v1["valid"] is False
            and common_expired_from_v1["reason"] == "line_occurrence_removed",
            "original v1 common-caption citation also expires after verbatim reinsert",
            common_expired_from_v1,
        )

        common_new_hit = search(server, 3, "晚安", limit=50)
        checks.check(
            common_new_hit["returned"] == 1
            and common_new_hit["results"][0]["line"] == common_v2_line
            and common_new_hit["results"][0]["text"] == expected["anchor_text_v1"],
            "new v3 search hits verbatim reinserted common caption",
            common_new_hit,
        )
        status, common_v2_body = http_request(
            "GET", f"{server.base}/plays/{PLAY_ID}/versions/2/lines/{common_v2_line}"
        )
        status, common_v3_body = http_request(
            "GET", f"{server.base}/plays/{PLAY_ID}/versions/3/lines/{common_v2_line}"
        )
        checks.check(
            common_v2_body["line"]["text"] == expected["anchor_text_v1"]
            and common_v3_body["line"]["text"] == expected["anchor_text_v1"]
            and common_v2_body["line"]["line_uid"] != common_v3_body["line"]["line_uid"],
            "common caption identical text has distinct UIDs in v2 and v3",
            (common_v2_body.get("line"), common_v3_body.get("line")),
        )

        # v4: perform the same delete/reinsert identity check for the line that
        # was inserted before the common caption in v2.
        status, body = http_request(
            "POST",
            f"{server.base}/plays/{PLAY_ID}/corrections",
            {
                "operation": "replace",
                "base_version": 3,
                "start_line": expected["inserted_line_v2"],
                "end_line": expected["inserted_line_v2"],
                "text": INSERT_LINE,
            },
        )
        checks.require(status == 201, "stage inserted-line verbatim replacement", body)
        reinsert_corr = body["correction"]
        status, body = http_request(
            "POST", f"{server.base}/corrections/{reinsert_corr['correction_id']}/publish", {}
        )
        checks.require(status == 200 and body["publication"]["version"] == 4,
                       "publish inserted-line verbatim reinsertion as v4", body)

        expired = verify(server, {
            "old_version": 2,
            "line": expected["inserted_line_v2"],
            "quote": INSERT_LINE,
            "target_version": 4,
        })
        checks.check(
            expired["valid"] is False and expired["reason"] == "line_occurrence_removed",
            "delete-and-reinsert inserted line same text invalidates old citation",
            expired,
        )

        new_hit = search(server, 4, "请安静", limit=50)
        checks.check(
            new_hit["returned"] == 1
            and new_hit["results"][0]["line"] == expected["reinserted_line_v3"]
            and new_hit["results"][0]["text"] == INSERT_LINE,
            "new v4 search hits reinserted inserted text at same displayed line",
            new_hit,
        )

        old_v2_hit = search(server, 2, "请安静", limit=50)
        checks.check(
            old_v2_hit["returned"] == 1
            and old_v2_hit["results"][0]["line"] == expected["inserted_line_v2"],
            "old v2 body and original citation remain queryable",
            old_v2_hit,
        )
        status, v2_line = http_request(
            "GET", f"{server.base}/plays/{PLAY_ID}/versions/2/lines/{expected['inserted_line_v2']}"
        )
        status, v4_line = http_request(
            "GET", f"{server.base}/plays/{PLAY_ID}/versions/4/lines/{expected['reinserted_line_v3']}"
        )
        checks.check(
            v2_line["line"]["text"] == INSERT_LINE and v4_line["line"]["text"] == INSERT_LINE
            and v2_line["line"]["line_uid"] != v4_line["line"]["line_uid"],
            "inserted line identical text in v2/v4 has distinct stable line UIDs",
            (v2_line.get("line"), v4_line.get("line")),
        )

        status, versions_body = http_request(
            "GET", f"{server.base}/plays/{PLAY_ID}/versions"
        )
        all_versions = [v["version"] for v in versions_body.get("versions", [])]
        checks.check(all_versions == [1, 2, 3, 4], "all four published versions remain available", all_versions)

        still_preserved = verify(server, {
            "old_version": 1,
            "line": expected["cited_line_v1"],
            "quote": expected["cited_text_v1"],
            "target_version": 4,
        })
        checks.check(
            still_preserved["valid"] is True
            and still_preserved["target_line"] == expected["cited_line_v2"],
            "unrelated preserved citation still maps through v4",
            still_preserved,
        )

        report["final_metrics"] = server.get_metrics()
        report["checks_passed"] = checks.checks - len(checks.failures)
        report["checks_total"] = checks.checks
        (work_dir / "acceptance-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    finally:
        server.stop()

    return report


def run_crash_recovery(work_dir: Path, checks: FailureCollector) -> None:
    print("\n[recovery] SIGKILL between correction staging and publication")
    crash_dir = work_dir / "crash"
    crash_dir.mkdir(parents=True, exist_ok=True)
    db_path = crash_dir / "crash.db"
    store = ArchiveStore(db_path)
    lines = [f"崩溃 测试 行 {i} 剧场 字幕" for i in range(1, 101)]
    store.import_play(play_id="crash", title="Crash recovery", lines=lines)

    server = ServerProcess(db_path, "crash-before", crash_dir)
    correction_id: Optional[str] = None
    try:
        server.wait_healthy()
        status, body = http_request(
            "POST",
            f"{server.base}/plays/crash/corrections",
            {"operation": "insert", "base_version": 1, "before_line": 5, "text": "崩溃恢复 插入行"},
        )
        checks.require(status == 201, "stage correction before simulated crash", body)
        correction_id = body["correction"]["correction_id"]
        server.stop(kill=True)
    finally:
        # stop() is idempotent enough; ensure process is gone if an assertion
        # failed before the explicit kill.
        server.stop(kill=True)

    recovered = ServerProcess(db_path, "crash-after", crash_dir)
    try:
        recovered.wait_healthy()
        status, body = http_request("GET", f"{recovered.base}/plays/crash/versions")
        versions = body.get("versions", []) if status == 200 else []
        checks.check(status == 200 and [v["version"] for v in versions] == [1],
                     "after recovery only complete old version is published", versions)

        status, body = http_request(
            "GET", query_url(recovered.base, "/plays/crash/versions/1/search", {"q": "测试", "limit": 50})
        )
        checks.check(status == 200 and body["returned"] == 50 and body["has_more"] is True,
                     "old version paginates normally after recovery", body)

        status, body = http_request(
            "GET", f"{recovered.base}/plays/crash/corrections"
        )
        corrections = body.get("corrections", []) if status == 200 else []
        checks.check(any(c["correction_id"] == correction_id and c["status"] == "staged"
                         for c in corrections),
                     "staged correction survives and remains unpublished", corrections)

        status, body = http_request(
            "POST", f"{recovered.base}/corrections/{correction_id}/publish", {}
        )
        checks.require(status == 200 and body["publication"]["version"] == 2,
                       "staged correction can be published after recovery", body)
        status, body = http_request(
            "GET",
            query_url(
                recovered.base,
                "/plays/crash/versions/2/search",
                {"q": "崩溃恢复", "limit": 10},
            ),
        )
        checks.check(status == 200 and [r["line"] for r in body["results"]] == [5],
                     "recovered publication contains inserted line at position 5", body)
    finally:
        recovered.stop()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lines", type=int, default=2000, help="corpus size (default 2000)")
    parser.add_argument("--million", action="store_true", help="use exactly 1,000,000 lines")
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--skip-crash", action="store_true")
    parser.add_argument("--keep", action="store_true", help="keep temporary work directory")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    line_count = 1_000_000 if args.million else args.lines
    if line_count < 1:
        print("--lines must be positive", file=sys.stderr)
        return 2

    if args.work_dir is None:
        work_dir = Path(tempfile.mkdtemp(prefix="subtitle-acceptance-"))
        if args.keep:
            args.work_dir = work_dir
    else:
        work_dir = args.work_dir
        work_dir.mkdir(parents=True, exist_ok=True)

    print(f"Work directory: {work_dir}")
    checks = FailureCollector()
    try:
        run_main_scenario(work_dir, line_count, checks)
        if not args.skip_crash:
            run_crash_recovery(work_dir, checks)
    except Exception as exc:  # noqa: BLE001
        print(f"\nACCEPTANCE ABORTED: {type(exc).__name__}: {exc}")
        checks.failures.append(f"exception: {exc}")

    print(f"\nAcceptance checks: {checks.checks - len(checks.failures)}/{checks.checks} passed")
    if checks.failures:
        print("Failures:")
        for failure in checks.failures:
            print(f" - {failure}")
        return 1
    print("ACCEPTANCE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
