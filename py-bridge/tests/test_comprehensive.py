"""Comprehensive regression tests: Japanese paths, multi-page PDFs, malformed inputs,
stdout isolation, config_override non-mutation, and live cancel_ocr."""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from PIL import Image
from reportlab.pdfgen import canvas


class _BridgeClient:
    def __init__(self, data_dir: str) -> None:
        env = os.environ.copy()
        env["NDLOCR_DATA_DIR"] = data_dir
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env.setdefault("NDLOCR_HANG_DUMP_SEC", "20")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "ndlocr_gpui_bridge"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self._id = 0
        self._write_lock = threading.Lock()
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

    def write_raw(self, raw_line: str) -> None:
        assert self.proc.stdin is not None
        with self._write_lock:
            self.proc.stdin.write(raw_line + "\n")
            self.proc.stdin.flush()

    def read_line(self, timeout: float = 60.0, context: str = "") -> dict:
        try:
            line = self._stdout_queue.get(timeout=timeout)
        except queue.Empty as exc:
            rc = self.proc.poll()
            raise AssertionError(
                f"Timed out after {timeout:.0f}s waiting for bridge stdout ({context}). "
                f"returncode={rc} stderr={self.stderr_text()!r}"
            ) from exc
        if line is None:
            rc = self.proc.poll()
            raise AssertionError(
                f"Bridge closed stdout unexpectedly ({context}). "
                f"returncode={rc} stderr={self.stderr_text()!r}"
            )
        return json.loads(line)

    def send_request(self, method: str, params: dict | None = None) -> int:
        self._id += 1
        req_id = self._id
        self.write_raw(
            json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
                ensure_ascii=False,
            )
        )
        return req_id

    def call(self, method: str, params: dict | None = None, timeout: float = 40.0):
        req_id = self.send_request(method, params)
        events = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.1, deadline - time.monotonic())
            msg = self.read_line(
                timeout=remaining,
                context=f"method={method} params={params!r} events={events!r}",
            )
            if msg.get("method") == "event":
                events.append(msg["params"])
                continue
            if msg.get("id") == req_id:
                return msg, events

    def close(self) -> int:
        try:
            if self.proc.poll() is None:
                try:
                    self.call("shutdown", timeout=15.0)
                except Exception:
                    pass
            return self.proc.wait(timeout=10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=5)
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._stdout_thread.join(timeout=2)
            self._stderr_thread.join(timeout=2)


class TestBridgeComprehensive(unittest.TestCase):
    def test_japanese_and_space_paths_and_multipage_pdf_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data_dir = root / "設定 フォルダ"
            input_dir = root / "入力 資料 (日本語)"
            input_dir.mkdir(parents=True)

            img_path = input_dir / "サンプル 画像 01.png"
            Image.new("RGB", (180, 120), color=(255, 255, 255)).save(img_path)

            pdf_path = input_dir / "複数ページ 資料.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(200, 200))
            for i in range(3):
                c.drawString(20, 100, f"Page {i + 1}")
                c.showPage()
            c.save()

            client = _BridgeClient(str(data_dir))
            try:
                msg, _ = client.call("initialize")
                self.assertNotIn("error", msg)

                # Save Japanese output path to userconf.yaml
                out_dir = str(root / "出力 フォルダ" / "結果")
                msg, _ = client.call("update_config", {"patch": {"selected_output_path": out_dir}})
                self.assertEqual(msg["result"]["config"]["selected_output_path"], out_dir)
                self.assertTrue((data_dir / "userconf.yaml").is_file())

                # Multi-page PDF produces 3 preview pages
                msg, _ = client.call("prepare_input_file", {"path": str(pdf_path)})
                self.assertNotIn("error", msg)
                self.assertEqual(msg["result"]["pdf_count"], 1)
                self.assertEqual(msg["result"]["total_preview_pages"], 3)
                for p in msg["result"]["preview_paths"]:
                    self.assertTrue(Path(p).is_file())

                # Directory scan with Japanese names + spaces
                msg, _ = client.call("prepare_input_directory", {"path": str(input_dir)})
                self.assertNotIn("error", msg)
                self.assertEqual(msg["result"]["image_count"], 1)
                self.assertEqual(msg["result"]["pdf_count"], 1)
                self.assertEqual(msg["result"]["total_preview_pages"], 4)
            finally:
                self.assertEqual(client.close(), 0)

    def test_malformed_json_and_error_recovery_keeps_server_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            client = _BridgeClient(tmpdir)
            try:
                client.call("initialize")

                # 1. Invalid JSON line returns -32700 and server stays responsive
                client.write_raw("{this is broken json")
                err_msg = client.read_line()
                self.assertEqual(err_msg["error"]["code"], -32700)

                # 2. Missing file / missing directory / empty directory
                msg, _ = client.call("prepare_input_file", {"path": str(root / "missing.png")})
                self.assertIn("error", msg)

                msg, _ = client.call("prepare_input_directory", {"path": str(root / "missing_dir")})
                self.assertIn("error", msg)

                empty_dir = root / "empty"
                empty_dir.mkdir()
                msg, _ = client.call("prepare_input_directory", {"path": str(empty_dir)})
                self.assertNotIn("error", msg)
                self.assertEqual(msg["result"]["total_preview_pages"], 0)

                # 3. Calling run_ocr before models loaded returns structured error
                msg, _ = client.call("run_ocr", {"output_dir": str(root / "out")})
                self.assertIn("error", msg)

                # 4. Subsequent normal call still succeeds after all errors
                msg, _ = client.call("set_locale", {"locale": "en"})
                self.assertNotIn("error", msg)
                self.assertEqual(msg["result"]["locale"], "en")
            finally:
                self.assertEqual(client.close(), 0)

    def test_runtime_modules_loaded_strictly_on_main_thread_before_worker_dispatch(self) -> None:
        """Regression guard for Windows OpenBLAS/NumPy DllMain Loader Lock deadlock.

        Importing NumPy/OpenBLAS for the first time inside a ThreadPoolExecutor worker
        thread deadlocks on Windows while the main thread reads piped stdin. This test
        verifies locally (on every OS) that __main__.main() always calls
        ensure_runtime_modules_loaded() on threading.main_thread() before dispatching
        any runtime RPC to the worker pool.
        """
        from unittest import mock
        from ndlocr_gpui_bridge import __main__ as bridge_main

        observed: list[tuple[str, bool]] = []

        class _FakeChannel:
            def __init__(self) -> None:
                self.sent: list[dict] = []

            def send_event(self, event_type: str, payload: dict) -> None:
                self.sent.append({"event": event_type, "payload": payload})

            def send_result(self, req_id, result) -> None:
                self.sent.append({"id": req_id, "result": result})

            def send_error(self, req_id, code: int, message: str, detail: str = "") -> None:
                self.sent.append({"id": req_id, "error": {"code": code, "message": message}})

        prep_done = threading.Event()

        class _FakeService:
            def __init__(self, emit_event) -> None:
                self._emit = emit_event
                self._loaded = False

            def ensure_runtime_modules_loaded(self) -> None:
                observed.append(
                    ("ensure_runtime_modules_loaded", threading.current_thread() is threading.main_thread())
                )
                self._loaded = True

            def initialize(self, cli_args=None) -> dict:
                observed.append(("initialize", threading.current_thread() is threading.main_thread()))
                return {"ok": True}

            def prepare_input_file(self, path: str) -> dict:
                try:
                    observed.append(("prepare_input_file", threading.current_thread() is threading.main_thread()))
                    if not self._loaded:
                        raise AssertionError("Runtime modules were not preloaded on main thread!")
                    return {"path": path}
                finally:
                    prep_done.set()

            def cancel_ocr(self) -> dict:
                return {"cancel_requested": True}

            def cleanup(self) -> None:
                pass

        class _SequencedStdin:
            def __init__(self) -> None:
                self._lines = [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n",
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "prepare_input_file", "params": {"path": "a.pdf"}}) + "\n",
                    json.dumps({"jsonrpc": "2.0", "id": 3, "method": "shutdown", "params": {}}) + "\n",
                ]
                self._idx = 0

            def readline(self) -> str:
                if self._idx == 2:
                    prep_done.wait(timeout=5.0)
                if self._idx >= len(self._lines):
                    return ""
                line = self._lines[self._idx]
                self._idx += 1
                return line

        fake_stdin = _SequencedStdin()
        fake_channel = _FakeChannel()

        with (
            mock.patch.object(bridge_main, "_ProtocolChannel", return_value=fake_channel),
            mock.patch.object(bridge_main, "NdlOcrBackendService", _FakeService),
            mock.patch.object(sys, "stdin", fake_stdin),
        ):
            rc = bridge_main.main()

        self.assertEqual(rc, 0)
        load_calls = [on_main for name, on_main in observed if name == "ensure_runtime_modules_loaded"]
        self.assertTrue(load_calls, f"ensure_runtime_modules_loaded was never called: {observed}")
        self.assertTrue(
            all(load_calls),
            f"Native runtime modules MUST be loaded on main thread, got: {observed}",
        )
        # Ensure prepare_input_file itself ran asynchronously off the main thread
        prep_calls = [on_main for name, on_main in observed if name == "prepare_input_file"]
        self.assertEqual(prep_calls, [False], f"Heavy RPC should still execute on worker thread: {observed}")

    @unittest.skipUnless(
        os.environ.get("NDLOCR_RUN_MODEL_TESTS") == "1",
        "Set NDLOCR_RUN_MODEL_TESTS=1 to run full model comprehensive tests",
    )
    def test_multipage_pdf_config_override_and_live_cancel_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data_dir = root / "cfg"
            out_dir = root / "出力 テスト"
            pdf_path = root / "multi.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(300, 200))
            for i in range(2):
                c.drawString(40, 100, f"NDLOCR Test Page {i + 1}")
                c.showPage()
            c.save()

            client = _BridgeClient(str(data_dir))
            try:
                client.call("initialize")
                client.call("update_config", {"patch": {"txt": True, "pdf": False, "markdown": False}})
                before_yaml = (data_dir / "userconf.yaml").read_text(encoding="utf-8")

                msg, _ = client.call("load_models", timeout=300.0)
                self.assertNotIn("error", msg)

                # Run multi-page PDF with config_override (must NOT mutate userconf.yaml)
                client.call("prepare_input_file", {"path": str(pdf_path)})
                msg, _ = client.call(
                    "run_ocr",
                    {
                        "output_dir": str(out_dir),
                        "config_override": {
                            "pdf": True,
                            "pdf_page_output": True,
                            "markdown": True,
                            "docx": True,
                            "txt": True,
                        },
                    },
                    timeout=300.0,
                )
                self.assertNotIn("error", msg)
                self.assertEqual(msg["result"]["completed"], 2)
                # Multi-page PDF automatically writes final merged files to <out_dir>/<pdf_stem>/
                # and per-page intermediate outputs into <out_dir>/<pdf_stem>/pages/
                sub_dir = out_dir / "multi"
                pages_dir = sub_dir / "pages"
                self.assertEqual(Path(msg["result"]["effective_output_dir"]), sub_dir)
                self.assertTrue((sub_dir / "multi_text.pdf").is_file())
                self.assertTrue((sub_dir / "multi.txt").is_file())
                self.assertTrue((sub_dir / "multi.md").is_file())
                self.assertTrue((sub_dir / "multi.docx").is_file())
                self.assertFalse((sub_dir / "multi_00001.txt").exists())
                self.assertTrue((pages_dir / "multi_00001.txt").is_file())
                self.assertTrue((pages_dir / "multi_00002.txt").is_file())
                self.assertEqual(
                    (data_dir / "userconf.yaml").read_text(encoding="utf-8"),
                    before_yaml,
                    "config_override must not modify persisted userconf.yaml",
                )

                # Live cancel during batch run
                batch_dir = root / "batch"
                batch_dir.mkdir()
                for i in range(4):
                    Image.new("RGB", (400, 300), color=(255, 255, 255)).save(
                        batch_dir / f"p{i:02}.png"
                    )
                client.call("prepare_input_directory", {"path": str(batch_dir)})
                run_id = client.send_request(
                    "run_ocr",
                    {
                        "output_dir": str(root / "cancel_out"),
                        "config_override": {"visualize": False, "tei": False, "pdf": False},
                    },
                )
                time.sleep(0.05)
                cancel_id = client.send_request("cancel_ocr")

                seen = {}
                while len(seen) < 2:
                    m = client.read_line()
                    if m.get("method") == "event":
                        continue
                    if m.get("id") in (run_id, cancel_id):
                        seen[m["id"]] = m
                self.assertTrue(seen[cancel_id]["result"]["cancel_requested"])
                self.assertNotIn("error", seen[run_id])
            finally:
                self.assertEqual(client.close(), 0)


if __name__ == "__main__":
    unittest.main()
