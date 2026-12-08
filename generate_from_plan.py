"""Plan-file mode CLI: render a documentary from production.json with NO LLM calls.

    python generate_from_plan.py path/to/production.json [--out my.mp4] [--dry-run]

See PLAN_MODE.md.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import sys
from pathlib import Path

from pydantic import ValidationError

# Only the dependency-light schema module is imported at top level, so --dry-run
# works with no ffmpeg / TTS / network / API keys.
from services.plan_mode.lint import format_coverage
from services.plan_mode.schema import format_summary, load_plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a documentary from a production plan (no LLM).")
    parser.add_argument("plan", type=Path, help="path to production.json")
    parser.add_argument("--out", type=Path, default=None, help="output mp4 (default: renders/<Video Title>/<Video Title>.mp4)")
    parser.add_argument("--allow-fallback", action="store_true",
                        help="render even if Kokoro is unavailable (uses the robotic gTTS/Edge voice)")
    parser.add_argument("--dry-run", action="store_true", help="validate and summarise only; no network")
    args = parser.parse_args(argv)

    try:
        plan = load_plan(args.plan)
    except (ValidationError, ValueError, OSError) as exc:
        print(f"Invalid plan: {exc}", file=sys.stderr)
        return 2

    print(format_summary(plan))
    print(format_coverage(plan))
    if args.dry_run:
        print("\nDry run OK - plan is valid.")
        return 0

    if not shutil.which("ffmpeg"):
        print("ffmpeg not found on PATH.", file=sys.stderr)
        return 1

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.out is None or args.out.is_dir():
        # Name everything after the video title so the file is easy to find and upload.
        from services.plan_mode.packaging import safe_filename

        name = safe_filename(plan.title)
        out = (args.out or Path("renders") / name) / f"{name}.mp4"
    else:
        out = args.out

    from services.audio import _kokoro
    from services.plan_mode.runner import run_plan  # heavy imports only for a real run

    if not _kokoro.is_ready and not args.allow_fallback:
        print("\nKokoro voice is NOT available, so this would render with the robotic fallback voice.", file=sys.stderr)
        print(f"Reason: {_kokoro.error or 'unknown'}", file=sys.stderr)
        print("Fix that and rerun, or add --allow-fallback to render anyway.", file=sys.stderr)
        return 3

    result = asyncio.run(run_plan(plan, out, plan_dir=args.plan.resolve().parent))
    print(f"\nDone: {result.video_path.resolve()} ({result.duration_seconds:.0f}s)")
    print(f"Credits/metadata: {result.credits_path}")
    for w in result.warnings:
        print(f"warning: {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
