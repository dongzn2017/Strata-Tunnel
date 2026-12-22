#!/usr/bin/env python3
"""Local Push-to-Talk (F9) voice commander for OpenCode TUI."""
from __future__ import annotations

import os, queue, sys, threading, time, winsound
import httpx, numpy as np, sounddevice as sd
from faster_whisper import WhisperModel
from pynput import keyboard

OPENCODE_URL = os.environ.get("OPENCODE_URL", "http://127.0.0.1:4096").rstrip("/")
WORKSPACE_URL = os.environ.get("WORKSPACE_URL", "http://127.0.0.1:8787").rstrip("/")
SAMPLE_RATE = 16000
HOTKEY = keyboard.Key.f9
VOICE_MODEL = os.environ.get("VOICE_MODEL", "large-v3-turbo")
VOICE_LANG = os.environ.get("VOICE_LANG", "zh")
INITIAL_PROMPT = (
    "以下是中文和英文混合的编程与终端操作指令，"
    "包含 OpenCode、PowerShell、Python、Git、3060、5070、nvtop、"
    "ComfyUI、YuE2、PolyStrata、Basalt、C盘、D盘、E盘、目录、文件、右侧预览、切换。"
)


def report_voice(state: str, text: str = "", detail: str = "") -> None:
    def _send():
        try:
            httpx.post(
                f"{WORKSPACE_URL}/api/voice-status",
                json={"state": state, "model": VOICE_MODEL, "text": text, "detail": detail},
                timeout=1.5,
            )
        except Exception:
            pass
    threading.Thread(target=_send, daemon=True).start()


print(f"[voice] Loading WhisperModel({VOICE_MODEL}, cpu, int8, threads=8) ...", flush=True)
report_voice("loading", detail=f"加载 {VOICE_MODEL} ...")
_model = WhisperModel(VOICE_MODEL, device="cpu", compute_type="int8", cpu_threads=8)
report_voice("idle", detail="按住 F9 说话")
print(f"[voice] Ready! model={VOICE_MODEL} lang={VOICE_LANG} | Hold F9 to speak -> {OPENCODE_URL}", flush=True)


def transcribe(audio_np: np.ndarray) -> str:
    """Isolated STT hook (swap this function to switch to SenseVoiceSmall)."""
    segments, _ = _model.transcribe(
        audio_np,
        language=VOICE_LANG,
        beam_size=5,
        vad_filter=True,
        initial_prompt=INITIAL_PROMPT,
    )
    return "".join(seg.text for seg in segments).strip()


def beep(freq: int, ms: int) -> None:
    try:
        winsound.Beep(freq, ms)
    except Exception:
        pass


def send_to_opencode(text: str) -> str:
    """Prefer zero-focus TUI injection API; fallback to latest session prompt_async."""
    with httpx.Client(timeout=8.0) as client:
        r1 = client.post(f"{OPENCODE_URL}/tui/append-prompt", json={"text": text})
        r2 = client.post(f"{OPENCODE_URL}/tui/submit-prompt") if r1.is_success else None
        if r1.is_success and r2 is not None and r2.is_success:
            return f"TUI OK ({r1.status_code}/{r2.status_code})"
        sessions = client.get(f"{OPENCODE_URL}/session").json()
        sid = sessions[0]["id"] if sessions else client.post(f"{OPENCODE_URL}/session", json={}).json()["id"]
        r3 = client.post(
            f"{OPENCODE_URL}/session/{sid}/prompt_async",
            json={"parts": [{"type": "text", "text": text}]},
        )
        return f"SESSION:{sid} ({r3.status_code})" if r3.is_success else f"FAIL ({r1.status_code}/{r3.status_code})"


def main() -> int:
    frames: list[np.ndarray] = []
    recording = threading.Event()
    work_q: queue.Queue[np.ndarray] = queue.Queue()

    def audio_cb(indata, frame_count, time_info, status):
        if recording.is_set():
            frames.append(indata[:, 0].copy())

    def worker():
        while True:
            audio = work_q.get()
            t0 = time.perf_counter()
            try:
                text = transcribe(audio)
                dt = time.perf_counter() - t0
                if not text:
                    report_voice("idle", detail=f"未识别/已过滤 ({dt:.2f}s)")
                    print(f"[voice] (empty / filtered) {dt:.2f}s", flush=True)
                    continue
                status = send_to_opencode(text)
                report_voice("sent", text=text, detail=f"{dt:.2f}s · {status}")
                print(f"[voice] {dt:.2f}s | {status} | {text}", flush=True)
            except Exception as exc:
                report_voice("error", detail=str(exc)[:80])
                print(f"[voice] ERROR: {exc}", flush=True)

    threading.Thread(target=worker, daemon=True).start()

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", callback=audio_cb):
        def on_press(key):
            if key == HOTKEY and not recording.is_set():
                frames.clear()
                recording.set()
                report_voice("recording", detail="正在录音，松开 F9 发送...")
                print("[voice] REC ...", flush=True)
                threading.Thread(target=beep, args=(880, 90), daemon=True).start()

        def on_release(key):
            if key == HOTKEY and recording.is_set():
                recording.clear()
                threading.Thread(target=beep, args=(520, 90), daemon=True).start()
                if frames:
                    audio = np.concatenate(frames, axis=0)
                    dur = len(audio) / SAMPLE_RATE
                    print(f"[voice] STOP ({dur:.2f}s), transcribing ...", flush=True)
                    if dur >= 0.2:
                        report_voice("transcribing", detail=f"转写中 ({dur:.1f}s)...")
                        work_q.put(audio)
                    else:
                        report_voice("idle", detail="按键太短")
                else:
                    report_voice("idle", detail="无音频")
                    print("[voice] STOP (no audio)", flush=True)

        with keyboard.Listener(on_press=on_press, on_release=on_release) as listener:
            try:
                listener.join()
            except KeyboardInterrupt:
                return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
