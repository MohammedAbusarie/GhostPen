"""Process the highlighted passages of a report through the reverse-engineered API.

Pipeline per group: humanize (≤ provider word cap) → pick alternative per sentence → scan the
composed text → record verdicts. Writes JSON + a reviewable Markdown sheet.

Usage:
    $env:SW_COOKIE="__Secure-better-auth.session_token=…"
    python tools/run_report.py --fixture fixtures/paper_a_highlights.json --level 8 --cap 1000
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from sw_api import Client  # noqa: E402

OUT = ROOT / "out"


def pack(passages: list[dict[str, Any]], cap: int) -> list[list[dict[str, Any]]]:
    """First-fit packing in document order, never exceeding ``cap`` words."""
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    words = 0
    for passage in passages:
        count = int(passage["words"])
        if current and words + count > cap:
            groups.append(current)
            current, words = [], 0
        current.append(passage)
        words += count
    if current:
        groups.append(current)
    return groups


def verdict(score: float, pass_below: float, flag_above: float) -> str:
    if score <= pass_below:
        return "passed"
    if score >= flag_above:
        return "flagged"
    return "uncertain"


def chunk_text(text: str, cap: int) -> list[str]:
    """Split composed text into <= cap-word chunks on sentence boundaries."""
    sentences = [s.strip() for s in text.replace("\n", " ").split(". ") if s.strip()]
    chunks: list[str] = []
    current: list[str] = []
    words = 0
    for sentence in sentences:
        piece = sentence if sentence.endswith(".") else sentence + "."
        count = len(piece.split())
        if current and words + count > cap:
            chunks.append(" ".join(current))
            current, words = [], 0
        current.append(piece)
        words += count
    if current:
        chunks.append(" ".join(current))
    return chunks


def scan_chunked(client, text: str, cap: int, pass_below: float, flag_above: float):
    """Scan long text in chunks; return merged sentence verdicts and the worst normal_score."""
    merged = []
    worst = 0.0
    for chunk in chunk_text(text, cap):
        payload = client.scan(chunk)
        worst = max(worst, float(payload.get("normal_score") or 0))
        for sentence in payload.get("sentences", []):
            score = float(sentence.get("score", 0))
            merged.append(
                {
                    "id": len(merged),
                    "text": sentence.get("sentence"),
                    "score": score,
                    "status": verdict(score, pass_below, flag_above),
                }
            )
    return merged, worst


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", default="fixtures/paper_a_highlights.json")
    parser.add_argument("--level", type=int, default=8)
    parser.add_argument("--model", default="ghost-5.2-mini")
    parser.add_argument("--cap", type=int, default=900)
    parser.add_argument("--alts", type=int, default=3)
    parser.add_argument("--choice", type=int, default=0)
    parser.add_argument("--scan-cap", type=int, default=900)
    parser.add_argument("--pass-below", type=float, default=0.35)
    parser.add_argument("--flag-above", type=float, default=0.6)
    parser.add_argument("--limit-groups", type=int, default=0, help="0 = all")
    args = parser.parse_args(argv)

    data = json.loads((ROOT / args.fixture).read_text(encoding="utf-8"))
    passages = data["passages"]
    groups = pack(passages, args.cap)
    if args.limit_groups:
        groups = groups[: args.limit_groups]
    print(f"passages={len(passages)} words={sum(p['words'] for p in passages)} groups={len(groups)}")

    client = Client()
    results: list[dict[str, Any]] = []
    for index, group in enumerate(groups, start=1):
        text = "\n\n".join(p["text"] for p in group)
        words = len(text.split())
        print(f"\n[group {index}/{len(groups)}] {len(group)} passages, {words} words")
        human = client.humanize(text, level=args.level, model=args.model, alternatives=args.alts)
        composed = Client.pick(human, args.choice)
        merged, worst = scan_chunked(client, composed, args.scan_cap, args.pass_below, args.flag_above)
        scores = [s["score"] for s in merged]
        flagged = [s for s in merged if s["status"] == "flagged"]

        results.append(
            {
                "group": index,
                "passage_ids": [p.get("order") for p in group],
                "pages": sorted({p["page"] for p in group}),
                "words_in": words,
                "original": text,
                "humanized": composed,
                "sentences": merged,
                "normal_score": worst,
                "flagged": len(flagged),
                "usage": human.get("usage"),
                "request_id": human.get("requestId"),
            }
        )
        print(f"    normal_score={worst} flagged={len(flagged)}/{len(scores)}")

    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    payload = {
        "generated_at": stamp,
        "provider": "session-api",
        "level": args.level,
        "model": args.model,
        "thresholds": {"pass_below": args.pass_below, "flag_above": args.flag_above},
        "groups": results,
    }
    (OUT / f"report_humanized_{stamp}.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    md: list[str] = [
        f"# Humanization run {stamp}",
        "",
        f"level **{args.level}** · model `{args.model}` · cap {args.cap} words · "
        f"pass ≤ {args.pass_below} · flagged ≥ {args.flag_above}",
        "",
        "| group | pages | words in | sentences | flagged | normal_score |",
        "|---|---|---|---|---|---|",
    ]
    for group in results:
        md.append(
            f"| {group['group']} | {', '.join(map(str, group['pages']))} | {group['words_in']} | "
            f"{len(group['sentences'])} | {group['flagged']} | {group['normal_score']} |"
        )
    md.append("")
    for group in results:
        md += [f"## Group {group['group']} — pages {', '.join(map(str, group['pages']))}", "", "**Humanized**", "", "> " + group["humanized"].replace("\n", "\n> "), ""]
        md += ["| # | score | status | sentence |", "|---|---|---|---|"]
        for sentence in group["sentences"]:
            md.append(f"| {sentence['id']} | {sentence['score']:.4f} | {sentence['status']} | {str(sentence['text'])[:160]} |")
        md.append("")
    (OUT / f"report_humanized_{stamp}.md").write_text("\n".join(md), encoding="utf-8")
    print(f"\nwritten: out/report_humanized_{stamp}.json and .md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
