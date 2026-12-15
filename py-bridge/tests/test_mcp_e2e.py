"""End-to-end stdio tests launching the compiled Rust binary in `--mcp` mode."""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import unittest


def _find_mcp_binary() -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        repo_root / "ndlocr-lite-alt.app" / "Contents" / "MacOS" / "ndlocr-lite-alt",
        repo_root / "gpui-frontend" / "target" / "release" / "ndlocr-lite-alt",
        repo_root / "gpui-frontend" / "target" / "release" / "ndlocr-lite-alt.exe",
        repo_root / "gpui-frontend" / "target" / "debug" / "ndlocr-lite-alt",
        repo_root / "gpui-frontend" / "target" / "debug" / "ndlocr-lite-alt.exe",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


class _McpProcess:
    def __init__(self, binary: Path, data_dir: str) -> None:
        env = os.environ.copy()
        env["NDLOCR_DATA_DIR"] = data_dir
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        self.proc = subprocess.Popen(
            [str(binary), "--mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._stdout_thread = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in iter(self.proc.stdout.readline, ""):
                self._stdout_queue.put(line)
        finally:
            self._stdout_queue.put(None)

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in iter(self.proc.stderr.readline, ""):
            with self._stderr_lock:
                self._stderr_lines.append(line)

    def stderr_text(self) -> str:
        with self._stderr_lock:
            return "".join(self._stderr_lines)

    def send(self, obj: dict, timeout: float = 60.0) -> dict | None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        if "id" not in obj:
            return None
        try:
            line = self._stdout_queue.get(timeout=timeout)
        except queue.Empty as exc:
            rc = self.proc.poll()
            raise AssertionError(
                f"Timed out after {timeout:.0f}s waiting for MCP response to {obj!r}. "
                f"returncode={rc} stderr={self.stderr_text()!r}"
            ) from exc
        if line is None:
            rc = self.proc.poll()
            raise AssertionError(
                f"MCP server closed stdout unexpectedly for {obj!r}. "
                f"returncode={rc} stderr={self.stderr_text()!r}"
            )
        return json.loads(line)

    def close(self) -> int:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            return self.proc.wait(timeout=10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=5)
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._stdout_thread.join(timeout=2)
            self._stderr_thread.join(timeout=2)


class TestMcpBinaryE2E(unittest.TestCase):
    def test_mcp_stdio_handshake_tools_list_and_status(self) -> None:
        binary = _find_mcp_binary()
        if binary is None:
            self.skipTest("Compiled ndlocr-lite-gpui binary not found")

        with tempfile.TemporaryDirectory() as tmpdir:
            mcp = _McpProcess(binary, tmpdir)
            try:
                init = mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "unittest", "version": "1.0"},
                        },
                    }
                )
                assert init is not None
                self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
                self.assertEqual(init["result"]["serverInfo"]["name"], "ndlocr-lite-alt")

                # Notification produces no response
                mcp.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

                ping = mcp.send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
                assert ping is not None
                self.assertEqual(ping["result"], {})

                listed = mcp.send({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                assert listed is not None
                tool_names = [t["name"] for t in listed["result"]["tools"]]
                self.assertEqual(
                    tool_names,
                    [
                        "get_ocr_status",
                        "get_config",
                        "update_config",
                        "ocr_image",
                        "ocr_pdf",
                        "ocr_directory",
                        "ocr_crop",
                        "ocr_screen_capture",
                        "check_updates",
                    ],
                )

                status = mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "get_ocr_status", "arguments": {}},
                    }
                )
                assert status is not None
                self.assertFalse(status["result"]["isError"])
                payload = json.loads(status["result"]["content"][0]["text"])
                self.assertEqual(payload["server"], "ndlocr-lite-alt")
                self.assertTrue(payload["ocr_version"])

                # get_config -> update_config -> get_config roundtrip
                cfg_before = mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 41,
                        "method": "tools/call",
                        "params": {"name": "get_config", "arguments": {}},
                    }
                )
                assert cfg_before is not None
                self.assertFalse(cfg_before["result"]["isError"])
                cfg_data = json.loads(cfg_before["result"]["content"][0]["text"])
                self.assertIn("settings_schema", cfg_data)

                cfg_updated = mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 42,
                        "method": "tools/call",
                        "params": {
                            "name": "update_config",
                            "arguments": {"patch": {"markdown": True, "pdf_resolution": 350}},
                        },
                    }
                )
                assert cfg_updated is not None
                self.assertFalse(cfg_updated["result"]["isError"])
                updated_data = json.loads(cfg_updated["result"]["content"][0]["text"])
                self.assertTrue(updated_data["config"]["markdown"])
                self.assertEqual(updated_data["config"]["pdf_resolution"], 350)

                # Fast MCP ocr_pdf on a multi-page embedded-text PDF (works without ONNX models!)
                from reportlab.pdfgen import canvas as rl_canvas

                pdf_path = Path(tmpdir) / "digital_doc.pdf"
                c = rl_canvas.Canvas(str(pdf_path), pagesize=(320, 220))
                for idx in range(1, 3):
                    c.drawString(30, 140, f"MCP Embedded PDF Page {idx}")
                    c.showPage()
                c.save()

                pdf_res = mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 43,
                        "method": "tools/call",
                        "params": {
                            "name": "ocr_pdf",
                            "arguments": {
                                "path": str(pdf_path),
                                "pdf_mode": "smart",
                                "format": "text",
                            },
                        },
                    }
                )
                assert pdf_res is not None
                self.assertFalse(pdf_res["result"]["isError"], pdf_res)
                pdf_text = pdf_res["result"]["content"][0]["text"]
                self.assertIn("MCP Embedded PDF Page 1", pdf_text)
                self.assertIn("MCP Embedded PDF Page 2", pdf_text)
                self.assertIn("[embedded_text]", pdf_text)

                # Invalid tool arguments return MCP isError=true without crashing server
                bad = mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "ocr_image", "arguments": {}},
                    }
                )
                assert bad is not None
                self.assertTrue(bad["result"]["isError"])
            finally:
                rc = mcp.close()
                self.assertEqual(rc, 0)

    @unittest.skipUnless(
        os.environ.get("NDLOCR_RUN_MODEL_TESTS") == "1",
        "Set NDLOCR_RUN_MODEL_TESTS=1 to run full MCP OCR inference test",
    )
    def test_mcp_ocr_image_and_crop_e2e(self) -> None:
        binary = _find_mcp_binary()
        if binary is None:
            self.skipTest("Compiled ndlocr-lite-gpui binary not found")

        env_sample = os.environ.get("NDLOCR_SAMPLE_IMAGE")
        sample_img = (
            Path(env_sample)
            if env_sample
            else Path(__file__).resolve().parents[3]
            / "ndlocr-lite"
            / "resource"
            / "yokogaki2026-04-24-103617.png"
        )
        if not sample_img.is_file():
            self.skipTest("Sample image not found")

        with tempfile.TemporaryDirectory() as tmpdir:
            mcp = _McpProcess(binary, tmpdir)
            try:
                mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"},
                    }
                )
                res = mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "ocr_image",
                            "arguments": {
                                "path": str(sample_img),
                                "format": "text",
                            },
                        },
                    },
                    timeout=300.0,
                )
                assert res is not None
                self.assertFalse(res["result"]["isError"], res)
                text = res["result"]["content"][0]["text"]
                self.assertIn("つれづれ", text)

                crop_res = mcp.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "ocr_crop",
                            "arguments": {
                                "image_path": str(sample_img),
                                "x": 20,
                                "y": 20,
                                "width": 300,
                                "height": 200,
                                "format": "text",
                            },
                        },
                    }
                )
                assert crop_res is not None
                self.assertFalse(crop_res["result"]["isError"], crop_res)
                self.assertTrue(crop_res["result"]["content"][0]["text"].strip())
            finally:
                rc = mcp.close()
                self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
