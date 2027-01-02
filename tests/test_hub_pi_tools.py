"""Unit tests for pi-agent style truncation and slicing in `swarm_hub.device_ops`."""

from __future__ import annotations

import base64
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from swarm_hub.device_ops import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    op_apply_patch,
    op_read_file,
    op_run_command,
    op_search_files,
)
from swarm_hub.mcp_server import TOOLS


class TestHubPiTools(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._temp_logs: list[Path] = []

    def tearDown(self) -> None:
        for log_path in self._temp_logs:
            try:
                if log_path.exists():
                    log_path.unlink()
            except OSError:
                pass
        self.tmp.cleanup()

    def test_01_read_file_head_truncate_2000_lines_and_continue(self) -> None:
        big = self.root / "lines.txt"
        total = DEFAULT_MAX_LINES + 50
        big.write_text(
            "".join(f"line-{i:04d}\n" for i in range(1, total + 1)),
            encoding="utf-8",
        )

        res1 = op_read_file([self.root], path="lines.txt")
        self.assertTrue(res1["truncated"])
        self.assertEqual(res1["start_line"], 1)
        self.assertEqual(res1["end_line"], DEFAULT_MAX_LINES)
        self.assertEqual(res1["total_lines"], total)
        self.assertEqual(res1["next_line"], DEFAULT_MAX_LINES + 1)
        self.assertIn("line-0001\n", res1["content"])
        self.assertIn(f"line-{DEFAULT_MAX_LINES:04d}\n", res1["content"])
        self.assertNotIn(f"line-{DEFAULT_MAX_LINES + 1:04d}\n", res1["content"])
        self.assertIn(
            f"[Output truncated: showing lines 1-{DEFAULT_MAX_LINES} of {total}",
            res1["content"],
        )
        self.assertIn(f"Use start_line={DEFAULT_MAX_LINES + 1} to continue.]", res1["content"])

        res2 = op_read_file([self.root], path="lines.txt", start_line=res1["next_line"])
        self.assertFalse(res2["truncated"])
        self.assertEqual(res2["start_line"], DEFAULT_MAX_LINES + 1)
        self.assertEqual(res2["end_line"], total)
        self.assertIsNone(res2["next_line"])
        self.assertIn(f"line-{DEFAULT_MAX_LINES + 1:04d}\n", res2["content"])
        self.assertIn(f"line-{total:04d}\n", res2["content"])

    def test_02_read_file_head_truncate_50kb_and_limit_alias(self) -> None:
        big = self.root / "bytes.txt"
        # 600 lines * 120 bytes ~= 72 KB (< 2000 lines, > 50 KB)
        line_payload = "x" * 110
        big.write_text(
            "".join(f"{i:04d}:{line_payload}\n" for i in range(1, 601)),
            encoding="utf-8",
        )

        res1 = op_read_file([self.root], path="bytes.txt")
        self.assertTrue(res1["truncated"])
        self.assertLessEqual(res1["bytes_read"], DEFAULT_MAX_BYTES)
        self.assertLess(res1["end_line"], 600)
        self.assertIsNotNone(res1["next_line"])
        self.assertIn(f"Use start_line={res1['next_line']} to continue.]", res1["content"])

        # Continue reading with `limit` alias
        res2 = op_read_file(
            [self.root],
            path="bytes.txt",
            start_line=res1["next_line"],
            limit=5,
        )
        self.assertTrue(res2["truncated"])
        self.assertEqual(res2["start_line"], res1["next_line"])
        self.assertEqual(res2["end_line"], res1["next_line"] + 4)

        # Read with explicit `line_limit`
        res3 = op_read_file(
            [self.root],
            path="bytes.txt",
            start_line=10,
            line_limit=3,
        )
        self.assertEqual(res3["start_line"], 10)
        self.assertEqual(res3["end_line"], 12)
        self.assertIn("0010:", res3["content"])
        self.assertIn("0012:", res3["content"])

    def test_03_read_file_backward_compat_offset_and_base64(self) -> None:
        f = self.root / "compat.txt"
        f.write_text("0123456789ABCDEF", encoding="utf-8")

        res_off = op_read_file([self.root], path="compat.txt", offset=5, max_bytes=4)
        self.assertEqual(res_off["offset"], 5)
        self.assertEqual(res_off["bytes_read"], 4)
        self.assertEqual(res_off["next_offset"], 9)
        self.assertTrue(res_off["content"].startswith("5678"))
        self.assertTrue(res_off["truncated"])

        res_b64 = op_read_file([self.root], path="compat.txt", offset=0, max_bytes=4, encoding="base64")
        self.assertEqual(base64.b64decode(res_b64["content"]), b"0123")
        self.assertEqual(res_b64["next_offset"], 4)

    def test_04_run_command_tail_truncation_and_temp_log_readback(self) -> None:
        cmd = f"{sys.executable} -c \"print('\\n'.join(f'cmd-line-{{i:04d}}' for i in range(1, 2501)))\""
        res = op_run_command([self.root], command=cmd)
        self.assertTrue(res["ok"])
        self.assertTrue(res["truncated"])
        self.assertIsNotNone(res["full_output_path"])

        log_path = Path(res["full_output_path"])
        self._temp_logs.append(log_path)
        self.assertTrue(log_path.name.startswith("swarm-hub-cmd-"))
        self.assertTrue(log_path.exists())

        # Tail keeps last line, omits first line
        self.assertNotIn("cmd-line-0001\n", res["stdout"])
        self.assertIn("cmd-line-2500\n", res["stdout"])
        self.assertIn(f"Full output saved to: {res['full_output_path']}", res["stdout"])

        # Full temp log can be read back with op_read_file
        full_read = op_read_file([log_path.parent], path=log_path.name, start_line=1, line_limit=3)
        self.assertIn("cmd-line-0001\n", full_read["content"])
        self.assertEqual(full_read["total_lines"], 2500)

        # Also test stderr / byte tail truncation
        cmd_bytes = f"{sys.executable} -c \"import sys; sys.stderr.write(('E'*100 + '\\n') * 700)\""
        res_err = op_run_command([self.root], command=cmd_bytes)
        self.assertTrue(res_err["truncated"])
        self.assertIsNotNone(res_err["full_output_path"])
        err_log = Path(res_err["full_output_path"])
        self._temp_logs.append(err_log)
        self.assertTrue(err_log.exists())
        self.assertIn("Full output saved to:", res_err["stderr"])

    def test_05_search_files_glob_filter_and_omitted_footer(self) -> None:
        (self.root / "src").mkdir()
        (self.root / "docs").mkdir()
        (self.root / "src" / "a.py").write_text("\n".join(["needle"] * 5), encoding="utf-8")
        (self.root / "docs" / "b.md").write_text("\n".join(["needle"] * 5), encoding="utf-8")

        res_py = op_search_files([self.root], query="needle", glob="*.py", max_results=2)
        self.assertEqual(len(res_py["matches"]), 2)
        self.assertEqual(res_py["total_matches"], 5)
        self.assertEqual(res_py["omitted"], 3)
        self.assertTrue(res_py["truncated"])
        self.assertIn("3 omitted", res_py["footer"])
        self.assertTrue(all(m["path"].endswith(".py") for m in res_py["matches"]))

        res_md = op_search_files([self.root], query="needle", glob="*.md", max_results=10)
        self.assertEqual(len(res_md["matches"]), 5)
        self.assertEqual(res_md["omitted"], 0)
        self.assertFalse(res_md["truncated"])
        self.assertTrue(all(m["path"].endswith(".md") for m in res_md["matches"]))

    def test_06_apply_patch_diff_head_truncation_50kb(self) -> None:
        f = self.root / "huge.txt"
        old_block = "OLD_" + ("a" * 30000)
        new_block = "NEW_" + ("b" * 30000)
        f.write_text(old_block + "\n", encoding="utf-8")

        res = op_apply_patch(
            [self.root],
            path="huge.txt",
            old_text=old_block,
            new_text=new_block,
            dry_run=True,
        )
        self.assertTrue(res["diff_truncated"])
        self.assertGreater(res["diff_omitted_bytes"], 0)
        self.assertIn("[Diff truncated:", res["diff"])
        self.assertIn(f"({res['diff_omitted_bytes']} bytes omitted).", res["diff"])

    def test_07_mcp_tool_schemas_expose_pi_params(self) -> None:
        by_name = {t["name"]: t for t in TOOLS}
        read_props = by_name["hub_read_file"]["inputSchema"]["properties"]
        self.assertIn("start_line", read_props)
        self.assertIn("line_limit", read_props)
        self.assertIn("limit", read_props)
        self.assertEqual(read_props["max_bytes"]["default"], DEFAULT_MAX_BYTES)

        search_props = by_name["hub_search_files"]["inputSchema"]["properties"]
        self.assertIn("glob", search_props)


if __name__ == "__main__":
    unittest.main()
