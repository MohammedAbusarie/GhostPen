"""CLI runner: extract highlights from a report PDF and write a fixture JSON."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aesp.ingest import extract, load_profile  # noqa: E402


def main() -> int:
    pdf = Path(sys.argv[1] if len(sys.argv) > 1 else "fixtures/paper_a_v5_humanized_opus.pdf")
    profile = Path(sys.argv[2] if len(sys.argv) > 2 else "config/ingest/turnitin_ai.yaml")
    out = Path(sys.argv[3] if len(sys.argv) > 3 else "fixtures/paper_a_highlights.json")
    result = extract(pdf, load_profile(profile))
    payload = result.to_dict()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    rep = payload["report"]
    total_words = sum(p["words"] for p in payload["passages"])
    print(json.dumps({**rep, "passage_words_total": total_words}, indent=2))
    print("\n--- first 6 passages ---")
    for p in payload["passages"][:6]:
        print(f"p{p['page']} #{p['order']} [{p['highlight_color']}] {p['words']}w :: {p['text'][:220]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
