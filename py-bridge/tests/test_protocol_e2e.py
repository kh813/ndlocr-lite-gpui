"""End-to-end JSON-RPC stdio tests for ndlocr_gpui_bridge."""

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


class _BridgeSession:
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
        self._req_id = 0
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

    def call(self, method: str, params: dict | None = None, timeout: float = 40.0):
        assert self.proc.stdin is not None
        self._req_id += 1
        req_id = self._req_id
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

        events = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.1, deadline - time.monotonic())
            try:
                line = self._stdout_queue.get(timeout=remaining)
            except queue.Empty as exc:
                rc = self.proc.poll()
                raise AssertionError(
                    f"Timed out after {timeout:.0f}s during {method} (params={params!r}, events={events!r}). "
                    f"returncode={rc} stderr={self.stderr_text()!r}"
                ) from exc
            if line is None:
                rc = self.proc.poll()
                raise AssertionError(
                    f"Unexpected EOF during {method}. returncode={rc} stderr={self.stderr_text()!r}"
                )
            msg = json.loads(line)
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


class TestBridgeProtocol(unittest.TestCase):
    def test_initialize_config_persistence_locale_and_input_prep(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            session = _BridgeSession(tmpdir)
            try:
                msg, _ = session.call("initialize")
                self.assertNotIn("error", msg)
                init = msg["result"]
                self.assertIn("app_version", init)
                self.assertEqual(init["locale"], "ja")
                self.assertTrue(init["settings_schema"]["sections"])

                # Update config and verify clamping + YAML persistence
                msg, _ = session.call(
                    "update_config",
                    {"patch": {"markdown": True, "pdf_resolution": 99999}},
                )
                self.assertEqual(msg["result"]["config"]["markdown"], True)
                self.assertEqual(msg["result"]["config"]["pdf_resolution"], 1200)
                self.assertTrue((Path(tmpdir) / "userconf.yaml").is_file())

                # Locale switching
                msg, _ = session.call("set_locale", {"locale": "en"})
                self.assertEqual(msg["result"]["locale"], "en")
                self.assertIn("Please select", msg["result"]["translations"]["main_explain"])

                # Prepare single image + single PDF + directory with duplicate PDF names
                img_path = Path(tmpdir) / "sample.png"
                Image.new("RGB", (120, 80), color=(255, 255, 255)).save(img_path)

                msg, _ = session.call("prepare_input_file", {"path": str(img_path)})
                self.assertEqual(msg["result"]["image_count"], 1)
                self.assertEqual(msg["result"]["pdf_count"], 0)
                self.assertEqual(msg["result"]["preview_paths"], [str(img_path.resolve())])

                # Unsupported file returns structured JSON-RPC error
                bad_path = Path(tmpdir) / "notes.txt"
                bad_path.write_text("hello", encoding="utf-8")
                msg, _ = session.call("prepare_input_file", {"path": str(bad_path)})
                self.assertIn("error", msg)

                # Directory with nested images and duplicate-named PDFs
                batch_dir = Path(tmpdir) / "batch"
                (batch_dir / "a").mkdir(parents=True)
                (batch_dir / "b").mkdir(parents=True)
                Image.new("RGB", (64, 64), color=(240, 240, 240)).save(batch_dir / "a" / "01.jpg")
                for sub in ("a", "b"):
                    pdf_file = batch_dir / sub / "doc.pdf"
                    c = canvas.Canvas(str(pdf_file), pagesize=(100, 100))
                    c.drawString(10, 50, sub)
                    c.save()

                msg, _ = session.call("prepare_input_directory", {"path": str(batch_dir)})
                self.assertNotIn("error", msg)
                self.assertEqual(msg["result"]["image_count"], 1)
                self.assertEqual(msg["result"]["pdf_count"], 2)
                self.assertEqual(msg["result"]["total_preview_pages"], 3)
                # Duplicate PDF names must produce distinct preview filenames
                self.assertEqual(len(set(msg["result"]["preview_paths"])), 3)

                # cancel_ocr responds immediately without blocking
                msg, _ = session.call("cancel_ocr")
                self.assertTrue(msg["result"]["cancel_requested"])

                # Unknown method returns standard -32601 error
                msg, _ = session.call("nonexistent_method")
                self.assertEqual(msg["error"]["code"], -32601)
            finally:
                rc = session.close()
                self.assertEqual(rc, 0)

    @unittest.skipUnless(
        os.environ.get("NDLOCR_RUN_MODEL_TESTS") == "1",
        "Set NDLOCR_RUN_MODEL_TESTS=1 to run full ONNX model inference tests",
    )
    def test_full_model_ocr_crop_and_capture(self) -> None:
        env_sample = os.environ.get("NDLOCR_SAMPLE_IMAGE")
        if env_sample:
            sample_img = Path(env_sample)
        else:
            sample_img = (
                Path(__file__).resolve().parents[3]
                / "ndlocr-lite"
                / "resource"
                / "yokogaki2026-04-24-103617.png"
            )
        if not sample_img.is_file():
            self.skipTest("Sample image not found; set NDLOCR_SAMPLE_IMAGE to run")

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / "out"
            session = _BridgeSession(tmpdir)
            try:
                session.call("initialize")
                msg, _ = session.call("load_models", timeout=300.0)
                self.assertNotIn("error", msg)
                self.assertTrue(msg["result"]["capabilities"]["models_ready"])
                self.assertTrue(msg["result"]["capabilities"]["table_structure_ready"])

                session.call(
                    "update_config",
                    {"patch": {"markdown": True, "html": True, "text_daisy": True, "pdf": True}},
                )
                session.call("prepare_input_file", {"path": str(sample_img)})
                msg, events = session.call("run_ocr", {"output_dir": str(out_dir)}, timeout=300.0)
                self.assertNotIn("error", msg)
                self.assertEqual(msg["result"]["completed"], 1)
                self.assertFalse(msg["result"]["cancelled"])
                self.assertTrue(any(e["type"] == "ocr_progress" for e in events))

                stem = sample_img.stem
                for expected in (
                    f"{stem}.txt",
                    f"{stem}.json",
                    f"{stem}.xml",
                    f"{stem}.md",
                    f"{stem}.html",
                    f"{stem}.pdf",
                    f"{stem}_tei.xml",
                    f"{stem}_textdaisy.zip",
                    f"viz_{sample_img.name}",
                ):
                    self.assertTrue((out_dir / expected).exists(), f"Missing output: {expected}")

                msg, _ = session.call(
                    "run_crop_ocr",
                    {
                        "image_path": str(sample_img),
                        "crop_rect": {"x": 20, "y": 20, "width": 300, "height": 200},
                        "output_dir": str(out_dir),
                    },
                )
                self.assertNotIn("error", msg)
                self.assertTrue(Path(msg["result"]["crop_image_path"]).is_file())

                msg, _ = session.call(
                    "run_capture_ocr",
                    {
                        "image_path": str(sample_img),
                        "output_dir": str(out_dir),
                        "enable_table_structure": False,
                    },
                )
                self.assertNotIn("error", msg)
                self.assertTrue(msg["result"]["plain_text"])
            finally:
                rc = session.close()
                self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
