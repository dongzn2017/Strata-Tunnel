#!/usr/bin/env python3
"""Ready means: /v1/models lists a model AND one text request and one picture request succeed."""
import argparse
import base64
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib


def red_square_png(size: int = 64) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    rows = (b"\x00" + b"\xff\x00\x00" * size) * size
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def call(base: str, path: str, key: str, body, timeout: float):
    request = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode())
    request.add_header("Content-Type", "application/json")
    if key:
        request.add_header("Authorization", "Bearer " + key)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def answer_of(reply: dict) -> str:
    message = reply["choices"][0]["message"]
    return ((message.get("content") or "") + (message.get("reasoning_content") or "")).strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:%s" % os.environ.get("MAYA_HTTP_PORT", "8080"))
    parser.add_argument("--timeout", type=float, default=240, help="seconds for the whole check")
    parser.add_argument("--no-vision", action="store_true", help="skip the picture request")
    args = parser.parse_args()
    key = os.environ.get("MAYA_API_KEY", "").split(",")[0]
    deadline = time.monotonic() + args.timeout

    def left() -> float:
        return max(1.0, deadline - time.monotonic())

    model = ""
    last = "no answer"
    while time.monotonic() < deadline and not model:
        try:
            model = call(args.base, "/v1/models", key, None, min(10.0, left()))["data"][0]["id"]
        except urllib.error.HTTPError as error:
            if error.code == 401:
                print("NOT READY: 401, set MAYA_API_KEY to the server's key", file=sys.stderr)
                return 1
            last = "HTTP %d" % error.code
            time.sleep(2)
        except (OSError, ValueError, LookupError) as error:
            last = type(error).__name__
            time.sleep(2)
    if not model:
        print("NOT READY: /v1/models not available (%s)" % last, file=sys.stderr)
        return 1
    print("model: " + model)

    picture = "data:image/png;base64," + base64.b64encode(red_square_png()).decode()
    checks = [("text", "Reply with the single word: ready")]
    if not args.no_vision:
        checks.append(("picture", [{"type": "text", "text": "What color is this image? One word."},
                                   {"type": "image_url", "image_url": {"url": picture}}]))
    for name, content in checks:
        body = {"model": model, "max_tokens": 256, "temperature": 0,
                "messages": [{"role": "user", "content": content}]}
        try:
            answer = answer_of(call(args.base, "/v1/chat/completions", key, body, left()))
        except urllib.error.HTTPError as error:
            print("NOT READY: %s request failed: HTTP %d %s" % (name, error.code, error.read()[:300].decode("utf-8", "replace")), file=sys.stderr)
            return 1
        except (OSError, ValueError, LookupError) as error:
            print("NOT READY: %s request failed: %s" % (name, error), file=sys.stderr)
            return 1
        if not answer:
            print("NOT READY: %s request returned an empty answer" % name, file=sys.stderr)
            return 1
        print("%s ok: %s" % (name, answer.replace("\n", " ")[-80:]))
    print("READY")
    return 0


if __name__ == "__main__":
    sys.exit(main())
