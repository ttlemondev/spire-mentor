"""The view contract in machine-readable form (``spire-bench/view-schema/``).

One file per game build: every path an observation may carry, its type,
whether it may be absent, the enums, and the hidden paths. The host generates
it from its allow-list (``RefereeView.cs``); a test fails when the generated
schema differs from the checked-in file, so a change to the view is always a
visible diff. ``spire-bench/PROTOCOL.md`` keeps the prose and the reasons.

    just bench-view-schema            # rewrite the file of the default build
    just bench-view-schema v0.113.0   # of another build
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import sts2_client

SCHEMA_DIR = Path(sts2_client.REPO_ROOT).parent / "spire-bench" / "view-schema"


class ViewSchemaError(RuntimeError):
    """The host did not produce a schema, or produced an incomplete one."""


def schema_path(game_version: str | None = None) -> Path:
    return SCHEMA_DIR / f"{game_version or sts2_client.GAME_VERSION}.json"


def generate() -> dict[str, Any]:
    """The schema of the build ``sts2_client`` drives, from a fresh host.

    Raises:
        ViewSchemaError: the host gave no schema, or its allow-list has a
            field without a type.
    """
    proc = subprocess.run(
        sts2_client.headless_cmd(),
        input='{"cmd":"dump_view_schema"}\n{"cmd":"quit"}\n',
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=sts2_client.REPO_ROOT,
        timeout=sts2_client.reply_timeout(),
        check=False,
    )
    for line in proc.stdout.splitlines():
        if not line.startswith("{"):
            continue
        reply = json.loads(line)
        if reply.get("type") != "view_schema":
            continue
        if reply["untyped"]:
            raise ViewSchemaError(f"allow-list fields without a type: {reply['untyped']}")
        return reply["schema"]
    raise ViewSchemaError(f"the host sent no view schema (exit {proc.returncode})")


def render(schema: dict[str, Any]) -> str:
    """The file's text: stable key order, one field, enum or decision per line."""

    def line(value: Any) -> str:
        return json.dumps(value, sort_keys=True)

    head = ("view_version", "game_version", "legal_actions")
    sections = ("decisions", "enums", "fields")
    unknown = set(schema) - set(head) - set(sections) - {"hidden"}
    if unknown:
        raise ViewSchemaError(f"schema keys this writer does not know: {sorted(unknown)}")
    out = ["{"]
    out += [f" {line(key)}: {line(schema[key])}," for key in head]
    for section in sections:
        out.append(f" {line(section)}: {{")
        rows = [f"  {line(k)}: {line(v)}" for k, v in sorted(schema[section].items())]
        out.append(",\n".join(rows))
        out.append(" },")
    out.append(f' "hidden": {line(schema["hidden"])}')
    out.append("}")
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="Write or check the view schema of one game build.")
    ap.add_argument("--check", action="store_true", help="fail if the file is out of date")
    args = ap.parse_args()
    path = schema_path()
    text = render(generate())
    if args.check:
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            print(f"{path} is out of date: run `just bench-view-schema {sts2_client.GAME_VERSION}`")
            return 1
        print(f"{path} is up to date")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
