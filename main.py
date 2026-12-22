#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-crypto-race-02-bot.

Copies PREDICTED.json from the bot directory to the output directory.
Standard library only. No network access. No secrets. Deterministic.

Env vars:
  MAKEFUN_BOT_DIR     Directory containing PREDICTED.json (default: /bot).
                      If /bot/PREDICTED.json does not exist, falls back to
                      this script's own directory.
  MAKEFUN_OUTPUT_DIR  Directory to copy PREDICTED.json into (default: /output).

Exit codes:
  0  on success
  1  on any failure (message printed to stderr)
"""

import os
import shutil
import sys

FILENAME = "PREDICTED.json"


def resolve_source_dir():
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "/bot")
    candidate = os.path.join(bot_dir, FILENAME)
    if os.path.isfile(candidate):
        return bot_dir
    # Fallback: the script's own directory.
    script_dir = os.path.dirname(os.path.abspath(__file__))
    return script_dir


def main():
    try:
        source_dir = resolve_source_dir()
        source_path = os.path.join(source_dir, FILENAME)

        if not os.path.isfile(source_path):
            print(
                "error: {} not found in bot dir or fallback dir ({})".format(
                    FILENAME, source_dir
                ),
                file=sys.stderr,
            )
            return 1

        output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
        os.makedirs(output_dir, exist_ok=True)

        dest_path = os.path.join(output_dir, FILENAME)
        shutil.copyfile(source_path, dest_path)
        os.chmod(dest_path, 0o644)

        return 0
    except Exception as exc:  # noqa: BLE001 - top-level entrypoint guard
        print("error: failed to stage {}: {}".format(FILENAME, exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
