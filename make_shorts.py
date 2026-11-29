"""Write Short plans from an episode plan's `shorts` list.

    python make_shorts.py episodes/ep02_ram.json      # writes episodes/ep02_ram_short_*.json
    python generate_from_plan.py episodes/ep02_ram_short_cold_open.json --out outputs/ep02_short1.mp4
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from services.plan_mode.schema import ProductionPlan
from services.plan_mode.shorts import build_short_plans


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    path = Path(argv[0])
    raw = json.loads(path.read_text(encoding="utf-8"))
    ProductionPlan.model_validate(raw)  # the episode itself must be valid
    for stem, plan in build_short_plans(raw, path.stem):
        ProductionPlan.model_validate(plan)  # and so must every Short
        out = path.with_name(f"{stem}.json")
        out.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        words = len(plan["sections"][0]["narration"].split())
        print(f"{out}  (~{words / 2.6:.0f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
