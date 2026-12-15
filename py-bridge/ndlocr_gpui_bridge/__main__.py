"""JSON-RPC 2.0 over stdio entrypoint for ndlocr_gpui_bridge."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import faulthandler
import json
import os
import sys
import threading
import traceback
from typing import Any, Dict

from .flet_stub import ensure_flet_stub
from .service import NdlOcrBackendService


class _ProtocolChannel:
    """Dedicated stdout channel isolated from print() and native library logs."""

    def __init__(self) -> None:
        orig_stdout_fd = os.dup(1)
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        self._stream = os.fdopen(orig_stdout_fd, "w", encoding="utf-8", buffering=1)
        self._lock = threading.Lock()

    def send(self, obj: Dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False)
        with self._lock:
            self._stream.write(line + "\n")
            self._stream.flush()

    def send_result(self, req_id: Any, result: Any) -> None:
        self.send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def send_error(self, req_id: Any, code: int, message: str, detail: str = "") -> None:
        err: Dict[str, Any] = {"code": code, "message": message}
        if detail:
            err["detail"] = detail
        self.send({"jsonrpc": "2.0", "id": req_id, "error": err})

    def send_event(self, event_type: str, payload: Dict[str, Any]) -> None:
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {"type": event_type, "payload": payload},
            }
        )


def main() -> int:
    if sys.platform == "win32":
        # Guard against OpenBLAS/NumPy DllMain thread-pool deadlocks on Windows.
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        os.environ.setdefault("OMP_NUM_THREADS", "1")
    for stream in (sys.stdin, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ensure_flet_stub()
    channel = _ProtocolChannel()
    hang_dump_sec = os.environ.get("NDLOCR_HANG_DUMP_SEC")
    if hang_dump_sec:
        try:
            faulthandler.dump_traceback_later(float(hang_dump_sec), repeat=True, file=sys.stderr)
        except Exception:
            pass
    service = NdlOcrBackendService(emit_event=channel.send_event)
    default_cli_args = sys.argv[1:]

    # Use a small worker pool so heavy OCR / model-loading calls never block cancel_ocr/shutdown.
    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ndlocr-rpc")
    shutdown_requested = threading.Event()

    def dispatch(req_id: Any, method: str, params: Dict[str, Any]) -> None:
        try:
            if method == "initialize":
                cli_args = params.get("cli_args")
                if cli_args is None:
                    cli_args = default_cli_args
                res = service.initialize(cli_args=cli_args)
            elif method == "load_models":
                res = service.load_models()
            elif method == "set_locale":
                res = service.set_locale(params.get("locale", "ja"))
            elif method == "update_config":
                res = service.update_config(params.get("patch", params))
            elif method == "prepare_input_file":
                res = service.prepare_input_file(params["path"])
            elif method == "prepare_input_directory":
                res = service.prepare_input_directory(params["path"])
            elif method == "run_ocr":
                res = service.run_ocr(
                    output_dir=params.get("output_dir"),
                    config_override=params.get("config_override"),
                    pages=params.get("pages"),
                    auto_load_models=bool(params.get("auto_load_models", False)),
                )
            elif method == "run_crop_ocr":
                res = service.run_crop_ocr(
                    image_path=params["image_path"],
                    crop_rect=params["crop_rect"],
                    output_dir=params.get("output_dir"),
                    config_override=params.get("config_override"),
                )
            elif method == "run_capture_ocr":
                res = service.run_capture_ocr(
                    image_path=params["image_path"],
                    output_dir=params.get("output_dir"),
                    enable_table_structure=params.get("enable_table_structure"),
                )
            else:
                channel.send_error(req_id, -32601, f"Method not found: {method}")
                return
            channel.send_result(req_id, res)
        except Exception as exc:
            channel.send_error(req_id, -32000, str(exc), traceback.format_exc())

    try:
        while True:
            raw_line = sys.stdin.readline()
            if not raw_line:
                break
            line = raw_line.strip()
            if not line:
                continue
            req_id = None
            try:
                msg = json.loads(line)
                req_id = msg.get("id")
                method = str(msg.get("method", ""))
                params = msg.get("params") or {}
            except Exception as exc:
                channel.send_error(req_id, -32700, f"Invalid JSON: {exc}")
                continue

            if method == "cancel_ocr":
                channel.send_result(req_id, service.cancel_ocr())
                continue

            if method == "shutdown":
                shutdown_requested.set()
                service.cancel_ocr()
                service.cleanup()
                channel.send_result(req_id, {"ok": True})
                break

            if method in ("initialize", "set_locale", "update_config"):
                dispatch(req_id, method, params)
            else:
                # Always import native C/DLL modules (numpy, cv2, onnxruntime, pypdfium2)
                # on the main thread before spawning/dispatching to worker threads.
                if method in (
                    "load_models",
                    "prepare_input_file",
                    "prepare_input_directory",
                    "run_ocr",
                    "run_crop_ocr",
                    "run_capture_ocr",
                ):
                    try:
                        service.ensure_runtime_modules_loaded()
                    except Exception as exc:
                        channel.send_error(req_id, -32000, str(exc), traceback.format_exc())
                        continue
                executor.submit(dispatch, req_id, method, params)
    finally:
        service.cancel_ocr()
        executor.shutdown(wait=False, cancel_futures=True)
        service.cleanup()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
