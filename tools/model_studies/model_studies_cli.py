#!/usr/bin/env python3
"""EchoCore tool CLI entrypoint for `model_studies` (AI Model Studies Lab).

Invoked by app/tools/model_studies_tools.ep via:
  python3 -B model_studies_cli.py --input <in.json> --output <out.json> --host-auth <auth.json>
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import traceback

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import study_engine as se  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--host-auth", required=True)
    args = ap.parse_args()

    out_path = pathlib.Path(args.output)
    try:
        raw_in = pathlib.Path(args.input).read_text(encoding="utf-8").strip() or "{}"
        raw_auth = pathlib.Path(args.host_auth).read_text(encoding="utf-8").strip() or "{}"
        req = json.loads(raw_in)
        host_auth = json.loads(raw_auth)
        if not isinstance(req, dict) or not isinstance(host_auth, dict):
            result = {
                "audience": "public-system",
                "status": "invalid-arguments",
                "detail": "Tool arguments and host-auth must be JSON objects.",
            }
        else:
            result = se.handle_request(req, host_auth)
    except Exception as exc:
        result = {
            "audience": "public-system",
            "status": "model-studies-error",
            "detail": f"{type(exc).__name__}: {exc}",
            "trace_tail": traceback.format_exc().splitlines()[-4:],
        }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
