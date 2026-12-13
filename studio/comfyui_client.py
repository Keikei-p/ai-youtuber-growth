from __future__ import annotations

import io
import os
import secrets
import socket
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from PIL import Image


def _sampler_settings(name: str) -> tuple[str, str]:
    value = str(name or "").strip().lower()
    if "dpm" in value:
        return "dpmpp_2m", "karras"
    if "euler" in value:
        return "euler", "normal"
    return "dpmpp_2m", "karras"


def build_sdxl_workflow(
    *,
    prompt: str,
    negative_prompt: str,
    checkpoint: str,
    width: int,
    height: int,
    steps: int,
    cfg: float,
    seed: int,
    sampler_name: str = "DPM++ 2M",
    reference_image: str | None = None,
    denoise: float = 1.0,
) -> dict[str, dict[str, Any]]:
    """Build a minimal API-format SDXL graph using only ComfyUI core nodes."""
    sampler, scheduler = _sampler_settings(sampler_name)
    width = max(64, min(1536, (int(width) // 8) * 8))
    height = max(64, min(1536, (int(height) // 8) * 8))
    steps = max(4, min(60, int(steps)))
    denoise = max(0.05, min(1.0, float(denoise)))

    graph: dict[str, dict[str, Any]] = {
        "4": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": str(checkpoint)},
        },
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": str(prompt), "clip": ["4", 1]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": str(negative_prompt), "clip": ["4", 1]},
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": int(seed) & ((1 << 63) - 1),
                "steps": steps,
                "cfg": max(1.0, min(20.0, float(cfg))),
                "sampler_name": sampler,
                "scheduler": scheduler,
                "denoise": denoise,
                "model": ["4", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": (
                    ["11", 0] if reference_image else ["5", 0]
                ),
            },
        },
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["4", 2]},
        },
        "9": {
            "class_type": "SaveImage",
            "inputs": {
                "filename_prefix": "mirai_ai_studio",
                "images": ["8", 0],
            },
        },
    }
    if reference_image:
        graph["10"] = {
            "class_type": "LoadImage",
            "inputs": {"image": str(reference_image)},
        }
        graph["11"] = {
            "class_type": "VAEEncode",
            "inputs": {"pixels": ["10", 0], "vae": ["4", 2]},
        }
    else:
        graph["5"] = {
            "class_type": "EmptyLatentImage",
            "inputs": {
                "width": width,
                "height": height,
                "batch_size": 1,
            },
        }
    return graph


class ComfyUIClient:
    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:8188",
        checkpoint: str = "sd_xl_base_1.0.safetensors",
        timeout_seconds: int = 600,
        poll_seconds: float = 1.0,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.checkpoint = str(checkpoint).strip()
        self.timeout_seconds = max(30, min(int(timeout_seconds), 1800))
        self.poll_seconds = max(0.25, min(float(poll_seconds), 5.0))

    def status(self, *, timeout: float = 1.5) -> dict:
        try:
            stats = requests.get(
                self.base_url + "/system_stats",
                timeout=max(0.5, float(timeout)),
            )
            stats.raise_for_status()
            info = requests.get(
                self.base_url + "/object_info/CheckpointLoaderSimple",
                timeout=max(0.5, float(timeout)),
            )
            info.raise_for_status()
            payload = info.json()
            node = payload.get("CheckpointLoaderSimple") or {}
            required = (node.get("input") or {}).get("required") or {}
            spec = required.get("ckpt_name") or []
            choices = spec[0] if spec and isinstance(spec[0], (list, tuple)) else spec
            checkpoints = (
                [str(value) for value in choices]
                if isinstance(choices, (list, tuple))
                else []
            )
            return {
                "available": True,
                "checkpoint": self.checkpoint,
                "checkpoint_available": self.checkpoint in checkpoints,
                "checkpoints": checkpoints,
                "device_count": len((stats.json() or {}).get("devices") or []),
                "reason": (
                    ""
                    if self.checkpoint in checkpoints
                    else "configured_checkpoint_not_found"
                ),
            }
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            return {
                "available": False,
                "checkpoint": self.checkpoint,
                "checkpoint_available": False,
                "checkpoints": [],
                "device_count": 0,
                "reason": type(exc).__name__,
            }

    @staticmethod
    def _port_open(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return True
        except OSError:
            return False

    def ensure_running(
        self,
        *,
        root: str | Path,
        log_dir: str | Path | None = None,
        startup_timeout: int = 180,
    ) -> dict:
        """Start only an existing local Portable install; never install/download."""
        parsed = urlparse(self.base_url)
        host = str(parsed.hostname or "").lower()
        if host not in {"127.0.0.1", "localhost"}:
            raise RuntimeError("COMFYUI_AUTOSTART_LOCAL_ONLY")
        port = int(parsed.port or 8188)

        state = self.status(timeout=1.0)
        if state.get("available"):
            if state.get("checkpoint_available"):
                return state
            raise RuntimeError("COMFYUI_CHECKPOINT_NOT_FOUND")

        portable = Path(root).expanduser()
        python_exe = portable / "python_embeded" / "python.exe"
        main_py = portable / "ComfyUI" / "main.py"
        checkpoint_path = portable / "ComfyUI" / "models" / "checkpoints" / self.checkpoint
        if not python_exe.is_file() or not main_py.is_file():
            raise FileNotFoundError("COMFYUI_PORTABLE_RUNTIME_NOT_FOUND")
        if not checkpoint_path.is_file():
            raise FileNotFoundError("COMFYUI_CHECKPOINT_FILE_MISSING")

        log_root = Path(log_dir) if log_dir else portable / "logs"
        log_root.mkdir(parents=True, exist_ok=True)
        log_path = log_root / "comfyui-mirai.log"
        process = None

        # If the port is already open, assume another startup is in progress
        # and wait for the API instead of launching a duplicate server.
        if not self._port_open(host, port):
            command = [
                str(python_exe),
                "-s",
                "ComfyUI/main.py",
                "--listen",
                "127.0.0.1",
                "--port",
                str(port),
                "--lowvram",
            ]
            if os.name == "nt":
                command.insert(3, "--windows-standalone-build")
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if os.name == "nt"
                else 0
            )
            with log_path.open("ab") as log_handle:
                kwargs = {
                    "cwd": str(portable),
                    "stdin": subprocess.DEVNULL,
                    "stdout": log_handle,
                    "stderr": subprocess.STDOUT,
                    "creationflags": creationflags,
                }
                if os.name != "nt":
                    kwargs["start_new_session"] = True
                process = subprocess.Popen(command, **kwargs)

        deadline = time.monotonic() + max(30, min(int(startup_timeout), 300))
        while time.monotonic() < deadline:
            state = self.status(timeout=2.0)
            if state.get("available"):
                if state.get("checkpoint_available"):
                    return state
                raise RuntimeError("COMFYUI_CHECKPOINT_NOT_FOUND")
            if process is not None and process.poll() is not None:
                tail = ""
                try:
                    tail = "\n".join(
                        log_path.read_text(
                            encoding="utf-8",
                            errors="replace",
                        ).splitlines()[-20:]
                    )
                except OSError:
                    pass
                raise RuntimeError(
                    "COMFYUI_PROCESS_EXITED"
                    + (": " + tail[-2000:] if tail else "")
                )
            time.sleep(2.0)

        raise TimeoutError("COMFYUI_STARTUP_TIMEOUT; log=" + str(log_path))

    def _upload_reference(self, reference: Image.Image | str | Path) -> str:
        buffer = io.BytesIO()
        if isinstance(reference, Image.Image):
            reference.convert("RGB").save(buffer, format="PNG")
            filename = "mirai_reference.png"
        else:
            path = Path(reference)
            if not path.is_file():
                raise FileNotFoundError(str(path))
            with Image.open(path) as raw:
                raw.convert("RGB").save(buffer, format="PNG")
            filename = path.name

        response = requests.post(
            self.base_url + "/upload/image",
            data={"type": "input", "overwrite": "true"},
            files={"image": (filename, buffer.getvalue(), "image/png")},
            timeout=60,
        )
        response.raise_for_status()
        result = response.json()
        name = str(result.get("name") or "").strip()
        subfolder = str(result.get("subfolder") or "").strip("/")
        if not name:
            raise RuntimeError("COMFYUI_REFERENCE_UPLOAD_FAILED")
        return f"{subfolder}/{name}" if subfolder else name

    def generate(
        self,
        prompt: str,
        *,
        negative_prompt: str,
        preset: Any,
        seed: int | None = None,
        reference: Image.Image | str | Path | None = None,
        denoise: float = 1.0,
    ) -> Image.Image:
        reference_name = (
            self._upload_reference(reference)
            if reference is not None
            else None
        )
        workflow = build_sdxl_workflow(
            prompt=prompt,
            negative_prompt=negative_prompt,
            checkpoint=self.checkpoint,
            width=int(preset.width),
            height=int(preset.height),
            steps=int(preset.steps),
            cfg=float(preset.guidance_scale),
            seed=int(seed) if seed is not None else secrets.randbelow(2**63),
            sampler_name=str(preset.sampler_name),
            reference_image=reference_name,
            denoise=denoise,
        )
        submitted = requests.post(
            self.base_url + "/prompt",
            json={"prompt": workflow},
            timeout=30,
        )
        submitted.raise_for_status()
        prompt_id = str(submitted.json().get("prompt_id") or "").strip()
        if not prompt_id:
            errors = submitted.json().get("node_errors")
            raise RuntimeError(
                "COMFYUI_PROMPT_REJECTED"
                + (":" + str(errors)[:500] if errors else "")
            )

        deadline = time.monotonic() + self.timeout_seconds
        image_record = None
        while time.monotonic() < deadline:
            history_response = requests.get(
                self.base_url + "/history/" + prompt_id,
                timeout=10,
            )
            history_response.raise_for_status()
            history = history_response.json()
            entry = history.get(prompt_id) if isinstance(history, dict) else None
            if entry:
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    raise RuntimeError("COMFYUI_PROMPT_EXECUTION_FAILED")
                outputs = entry.get("outputs") or {}
                for output in outputs.values():
                    images = output.get("images") or []
                    if images:
                        image_record = images[0]
                        break
                if image_record:
                    break
                if status.get("completed") is True:
                    raise RuntimeError("COMFYUI_PROMPT_COMPLETED_WITHOUT_IMAGE")
            time.sleep(self.poll_seconds)

        if not image_record:
            raise TimeoutError("COMFYUI_GENERATION_TIMEOUT")

        image_response = requests.get(
            self.base_url + "/view",
            params={
                "filename": image_record.get("filename", ""),
                "subfolder": image_record.get("subfolder", ""),
                "type": image_record.get("type", "output"),
            },
            timeout=30,
        )
        image_response.raise_for_status()
        if not image_response.content:
            raise RuntimeError("COMFYUI_IMAGE_RESPONSE_EMPTY")
        with Image.open(io.BytesIO(image_response.content)) as raw:
            return raw.convert("RGB").copy()
