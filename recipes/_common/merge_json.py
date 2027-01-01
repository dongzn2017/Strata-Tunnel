#!/usr/bin/env python3
"""merge_json.py FILE KEY=VALUE ...  Set top-level keys and keep the rest. KEY:int=VALUE writes a number."""
import json
import os
import pathlib
import sys


def merge(path: pathlib.Path, pairs: list[str]) -> None:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for pair in pairs:
        key, value = pair.split("=", 1)
        name, _, kind = key.partition(":")
        data[name] = int(value) if kind == "int" else value
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    merge(pathlib.Path(sys.argv[1]), sys.argv[2:])
