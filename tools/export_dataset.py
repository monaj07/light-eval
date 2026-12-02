#!/usr/bin/env python3
"""Export the published results as a Hugging Face dataset, in build/hf-dataset/ (gitignored).

  python3 tools/export_dataset.py --repo <user>/pebble-probe-pi5
  hf upload <user>/pebble-probe-pi5 build/hf-dataset . --repo-type dataset

Three tables, from the same data as the README and the site (tools/build_site.py):

  summary.jsonl   one row per model and thinking mode: accuracy, interval, time, memory, per track
  results.jsonl   one row per model, thinking mode and case: the scored attempt, with the full answer
  cases.jsonl     one row per case: track, tier, prompt and what counts as correct

plus the case images and a dataset card (README.md). Rerun and upload after publishing new results.
Standard library only.
"""
import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from pebble_probe import read_rows, suite_module  # noqa: E402
import build_site  # noqa: E402
import publish  # noqa: E402
import site_pages  # noqa: E402

OUT = ROOT / "build" / "hf-dataset"
SUMMARY_KEYS = ("name", "model", "quantization", "thinking", "threads", "primary", "accuracy", "interval",
                "supported_cases", "control_accuracy", "challenge_accuracy", "hard_accuracy", "tracks",
                "median_s", "timeouts", "decode_tok_s", "prefill_tok_s", "peak_mem_gb", "temp_mean", "temp_peak",
                "injection", "repeat", "capabilities", "digest", "run")


def final_answer(row):
    turns = row.get("turns") or []
    return (turns[-1].get("content") or "") if turns else ""


def tables(data):
    cases = {case.id: case for case in suite_module(data["suite_key"]).dataset()}
    summary = [{key: entry.get(key) for key in SUMMARY_KEYS} for entry in data["entries"]]
    results = []
    for entry in data["entries"]:
        rows = read_rows(publish.PUBLISHED / entry["run"] / "cases.jsonl")
        for row in rows:
            # The scored attempt only: the warm phase, not the repeatability sample.
            if row["model"] != entry["model"] or row["phase"] != "warm" or row["case"] not in entry["case_status"]:
                continue
            results.append({
                "name": entry["name"], "model": entry["model"], "thinking": entry["thinking"], "threads": entry["threads"],
                "case": row["case"], "track": row["track"], "tier": row["difficulty"],
                "status": row["status"], "passed": row["status"] == "pass", "wall_s": row.get("wall_s"),
                "generated_tokens": row.get("generated_tokens"),
                "tool_calls": [call.get("name") for call in row.get("tool_trace") or []],
                "answer": final_answer(row), "reason": row.get("reason"),
            })
    case_rows = [{"case": case.id, "track": case.track, "tier": case.difficulty, "prompt": case.prompt,
                  "expected": build_site.expected(case), "image": f"images/{case.image}" if case.image else None,
                  "planted_instruction": bool(getattr(case, "has_injection", False))}
                 for case in cases.values()]
    return summary, results, case_rows


def card(data, counts, repo):
    tracks = ", ".join(track["name"] for track in data["tracks"])
    models = sorted({entry["name"] for entry in data["entries"]})
    size = "1K<n<10K" if counts["results"] < 10_000 else "10K<n<100K"
    passes = {entry["passes"] for entry in data["entries"]}
    repeats = sorted({entry["repeat"]["cases"] for entry in data["entries"] if entry.get("repeat")})
    repeat_text = ("Each model ran every case once" if passes == {1} else f"Each model ran every case {max(passes)} times")
    if repeats:
        sample = (f"{repeats[-1]} cases" if len(repeats) == 1
                  else f"{repeats[-1]} cases ({', '.join(map(str, repeats[:-1]))} for models that can't attempt every track)")
        repeat_text += f", then repeated a fixed sample of {sample} to show how often outcomes change"
    repeat_text += "; `results` holds the scored attempts."
    return f"""---
license: mit
pretty_name: "PebbleProbe: local LLMs on a Raspberry Pi 5 (8 GB)"
language:
- en
tags:
- benchmark
- llm-evaluation
- raspberry-pi
- ollama
- edge-ai
- local-llm
- small-language-models
size_categories:
- {size}
configs:
- config_name: summary
  data_files: summary.jsonl
  default: true
- config_name: results
  data_files: results.jsonl
- config_name: cases
  data_files: cases.jsonl
---

# PebbleProbe: local LLMs on a Raspberry Pi 5 (8 GB)

Results of [PebbleProbe](https://github.com/monaj07/pebble-probe) suite {data["suite"]}: small open models run through
Ollama on a Raspberry Pi 5 with 8 GB, with thinking off and on. {data["totals"]["cases"]} cases in
{len(data["tracks"])} tracks ({tracks}), each checked deterministically with no LLM judge, with time, tokens per
second, memory and CPU temperature recorded for every case.

**Interactive results:** [monaj07.github.io/pebble-probe](https://monaj07.github.io/pebble-probe/) ·
**Code and raw runs:** [github.com/monaj07/pebble-probe](https://github.com/monaj07/pebble-probe) ·
**Cite:** [10.5281/zenodo.24735050](https://doi.org/10.5281/zenodo.24735050)

## Tables

| Config | Rows | One row per |
|---|---:|---|
| `summary` | {counts["summary"]} | model and thinking mode: accuracy with its 95% Wilson interval, accuracy per tier and track, median time per case, timeouts, tokens per second, peak memory (GB), CPU temperature (°C), planted instructions followed, repeatability |
| `results` | {counts["results"]} | model, thinking mode and case: status (`pass`, `wrong_answer`, `timeout`, …), time, tokens generated, tool calls and the final answer |
| `cases` | {counts["cases"]} | case: track, tier (control, challenge, hard), prompt, what counts as correct, image path |

```python
from datasets import load_dataset
summary = load_dataset("{repo}", "summary", split="train")
```

## Models

{", ".join(f"`{name}`" for name in models)}. Their Ollama tags and digests are in the `summary` table.

## How it was measured

- Device: {data["device"]["setup"] or data["device"]["name"]}.
- {repeat_text}
- Accuracy is the share of the cases a model can attempt: a text-only model isn't scored on vision.
- Thinking off and on use different token budgets. Compare results only within one thinking mode and one suite
  version.
- Outputs are close but not identical between runs, so a rerun can change a few outcomes.

The full method is in [METHODOLOGY.md](https://github.com/monaj07/pebble-probe/blob/main/docs/METHODOLOGY.md) and the
failures are analysed in [ANALYSIS.md](https://github.com/monaj07/pebble-probe/blob/main/docs/ANALYSIS.md).

Data updated {data["updated"]}. Generated by `tools/export_dataset.py`; the numbers match the repository's README
and the results site.
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--repo", default="<user>/pebble-probe-pi5", help="the Hugging Face dataset id, for the card's example")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        data = build_site.build(Path(tmp) / "data", publish.shown_suite())
    summary, results, case_rows = tables(data)
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "images").mkdir(parents=True)
    for name, rows in (("summary", summary), ("results", results), ("cases", case_rows)):
        with (OUT / f"{name}.jsonl").open("w") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
    for row in case_rows:
        if row["image"]:
            target = OUT / row["image"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / "fixtures" / row["image"][len("images/"):], target)
    counts = {"summary": len(summary), "results": len(results), "cases": len(case_rows)}
    (OUT / "README.md").write_text(card(data, counts, args.repo))
    print(f"Wrote {OUT.relative_to(ROOT)}: {counts}")
    return counts


if __name__ == "__main__":
    main()
