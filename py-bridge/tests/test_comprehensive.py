"""Comprehensive regression tests: Japanese paths, multi-page PDFs, malformed inputs,
stdout isolation, config_override non-mutation, and live cancel_ocr."""

from __future__ import annotations

import json
import os
from pathlib import Path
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
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "ndlocr_gpui_bridge"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self._id = 0
        self._write_lock = threading.Lock()

    def write_raw(self, raw_line: str) -> None:
        assert self.proc.stdin is not None
        with self._write_lock:
            self.proc.stdin.write(raw_line + "\n")
            self.proc.stdin.flush()

    def read_line(self) -> dict:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"Bridge closed stdout unexpectedly. stderr={err}")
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

    def call(self, method: str, params: dict | None = None):
        req_id = self.send_request(method, params)
        events = []
        while True:
            msg = self.read_line()
            if msg.get("method") == "event":
                events.append(msg["params"])
                continue
            if msg.get("id") == req_id:
                return msg, events

    def close(self) -> int:
        try:
            self.call("shutdown")
            return self.proc.wait(timeout=10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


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

                msg, _ = client.call("load_models")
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
                            "txt": True,
                        },
                    },
                )
                self.assertNotIn("error", msg)
                self.assertEqual(msg["result"]["completed"], 2)
                self.assertTrue((out_dir / "multi_text.pdf").is_file())
                self.assertTrue((out_dir / "multi.md").is_file())
                self.assertTrue((out_dir / "multi_00001.txt").is_file())
                self.assertTrue((out_dir / "multi_00002.txt").is_file())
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
