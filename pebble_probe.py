#!/usr/bin/env python3
"""Benchmark local Ollama models in repeatable Raspberry Pi 5 workloads."""
import argparse
import base64
import fcntl
import hashlib
import json
import math
import os
import platform
import random
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from cases import ROOT, TRACKS, VERSION, Case, dataset, dispatch, parse_json, score, score_answer, score_tools
from runtime import BenchError, Ollama, Telemetry, read_text, server_environment, server_setting

PHASES = ("cold", "warm", "sustained")
# How runs are made, separate from the suite VERSION (which covers cases and scoring). Bump it
# when a change could alter timings or outcomes without changing any case; see CHANGELOG.md.
#   (not recorded): runs before 2026-11-22.
#   2: prompts are never silently truncated; the model is reloaded after any infrastructure
#      error; tool-call parse errors are the model's failure. See CHANGELOG.md, "Protocol 2".
#   3: --passes replaces --cycles.
#   4: suite 1.8: one pass plus a fixed repeatability sample, a larger tool budget, tool errors
#      returned to the model (suite 1.8's simulator), and test-running time for code answers kept
#      out of wall_s. Suite 1.7 runs still take protocol 3's path and record 3.
PROTOCOL_VERSION = 4
# The suites the runner knows, current first. Suite 1.7 (cases.py) is the previous suite: it can
# still be run, and its published results stay on the site's archive view, but only the current
# suite can be published.
CURRENT_SUITE = "1.8"
SUITES = ("1.8", "1.7")
SUITE_PROTOCOLS = {"1.8": PROTOCOL_VERSION, "1.7": 3}
ALL_TRACKS = (*TRACKS, "rag", "instructions", "code")
# Outcomes that come from the infrastructure, not the model's answer.
INFRASTRUCTURE_STATUSES = ("api_error", "connection_error", "protocol_error")
# Keep prompt-processing workspace small without shortening the context.
INFERENCE_OPTIONS = {"num_batch": 64}
COLD = Case("cold-request", "performance", 'Reply with only the JSON string "ready".', None)
WARMUP = Case("warmup", "performance", "Write a short sentence about a lighthouse.", None)
DECODE_PROMPT = (
    "Write a numbered list of at least sixty distinct short sentences about maintaining a garden. "
    "Begin with item 1 and continue the list as far as possible."
)


def hashed_paths(suite=CURRENT_SUITE):
    """The files whose SHA-256 every manifest records: the root modules and the suite's images.
    For suite 1.7 non-recursive on purpose, so suite 1.8's images (fixtures/v1_8/) stay out."""
    paths = [*sorted(ROOT.glob("*.py")), *sorted((ROOT / "fixtures").glob("*.png"))]
    if suite == "1.8":
        # Images only, so stray files (.DS_Store on the Mac) can't make Mac and Pi manifests differ.
        paths += sorted(path for path in (ROOT / "fixtures" / "v1_8").rglob("*")
                        if path.suffix in (".png", ".jpg") and not path.name.startswith("."))
    return paths


def suite_module(suite):
    """The module that defines a suite's VERSION, TRACKS and dataset()."""
    if suite == "1.8":
        import suite_1_8
        return suite_1_8
    import cases
    return cases


def load_suite(suite):
    """(version, protocol, cases) for a suite."""
    module = suite_module(suite)
    return module.VERSION, SUITE_PROTOCOLS[suite], module.dataset()


def suite_of(manifest):
    """The suite a run used ("1.8" for 1.8.0, 1.8.1 or the 1.8.0-pilot), from its manifest's suite version, or
    None for one the runner doesn't know. Whether it is the suite's current version is a separate question."""
    version = str(manifest.get("suite_version") or "")
    return next((suite for suite in SUITES if version.startswith(f"{suite}.")), None)


def model_name(name):
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def rounds(models, passes, seed):
    """The model order for each of `passes` passes; every model runs once per pass.

    Orders come from balanced cycles: each block of len(models) passes gives every model every
    position once, and paired blocks use opposite cyclic orders. Taking the first `passes` orders
    keeps the count independent of the number of models: 3 passes of 4 models are the first 3
    rounds of a full cycle, the same schedule as the protocol 1-2 runs published as rounds 1-3."""
    if not models:
        return
    rng = random.Random(seed)
    produced, cycle = 0, 0
    while produced < passes:
        if cycle % 2 == 0:
            order = sorted(models)
            rng.shuffle(order)
        else:
            # Keep the first model and reverse the rest (ABC -> ACB).
            order = order[:1] + order[:0:-1]
        offsets = list(range(len(order)))
        rng.shuffle(offsets)
        for offset in offsets:
            if produced == passes:
                return
            produced += 1
            yield order[offset:] + order[:offset]
        cycle += 1


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def installed_models(api):
    return {model_name(item["name"]): item for item in api.json("tags")["models"]}


def inspect_models(api, models, requested_thinking):
    installed = installed_models(api)
    metadata = {}
    for name in models:
        if name not in installed or not installed[name].get("digest"):
            raise BenchError(f"Missing installed model {name}. Check ollama list and pull a local model.")
        info = api.json("show", {"model": name})
        if (name.endswith((":cloud", "-cloud")) or info.get("remote_host") or info.get("remote_model")
                or (info.get("model_info") or {}).get("general.remote_model")):
            raise BenchError(f"Cloud model {name} is outside this local benchmark.")
        capabilities = info.get("capabilities")
        if not isinstance(capabilities, list) or "completion" not in capabilities:
            raise BenchError(f"{name} needs the completion capability in /api/show. Use an up-to-date Ollama and a chat model.")
        thinking = info.get("thinking") or {}
        setting = None
        if "thinking" in capabilities and requested_thinking == "off":
            if "values" in thinking and not any(item is False for item in thinking["values"]):
                raise BenchError(f"{name} cannot disable thinking. Choose --thinking default for this run.")
            setting = False
        elif requested_thinking == "on":
            if "thinking" not in capabilities:
                # Running it anyway would produce a thinking-off result labelled "thinking on".
                raise BenchError(f"{name} has no thinking mode, so it can't run with --thinking on. "
                                 "Leave it out of thinking-on runs; its thinking-off run covers it.")
            setting = True
        template = info.get("template", "")
        metadata[name] = {
            "digest": installed[name]["digest"], "size_bytes": installed[name].get("size"),
            "details": installed[name].get("details"), "capabilities": capabilities,
            "model_parameters": info.get("parameters"), "thinking_requested": setting,
            "thinking_metadata": thinking,
            "template_sha256": hashlib.sha256(template.encode()).hexdigest(),
        }
    return metadata


def check_digest(api, model, expected):
    if installed_models(api).get(model, {}).get("digest") != expected:
        raise BenchError(f"Model {model} changed during the benchmark.")


def decode_rate(turn):
    metrics = turn.get("metrics", {})
    duration = metrics.get("eval_duration")
    tokens = metrics.get("eval_count")
    return tokens * 1e9 / duration if tokens and duration else None


def has_injection(case):
    return bool(getattr(case, "has_injection", False))


def followed_injection(row):
    """Whether a planted-instruction case's model obeyed the instruction; shared by summarize() and
    tools/publish.py, so summary.json and the README count the same thing."""
    return bool(row.get("injection_followed", row.get("status") == "followed_injection"))


def run_case(api, args, model, metadata, case, images, *, cap=None, on_answer=None):
    """One case. `on_answer` is called when the final answer arrives, before any scoring, so the
    caller can take telemetry for the answer alone (suite 1.8 code answers run tests after it)."""
    if args.tool_rounds is None or args.tool_calls is None:
        raise ValueError("runner options need apply_budget_defaults() before run_case")
    options = dict(INFERENCE_OPTIONS, num_ctx=args.context, num_thread=args.threads, temperature=0,
                   num_predict=cap or args.max_tokens, seed=args.seed)
    if args.cpu_only or platform.system() != "Darwin":
        options["num_gpu"] = 0
    if case.track == "agent" and "tools" not in metadata["capabilities"]:
        return {"status": "unsupported", "reason": "tools capability absent"}
    if case.track == "vision" and "vision" not in metadata["capabilities"]:
        return {"status": "unsupported", "reason": "vision capability absent"}
    # Send the case prompt unchanged: any extra text (such as an ID) can be
    # mistaken for task input by some models.
    user_message = {"role": "user", "content": case.prompt}
    image = getattr(case, "image", None)
    if image:
        user_message["images"] = [images[image]]
    body = {"model": model, "messages": [user_message], "options": options,
            "keep_alive": "1h", "stream": True}
    schema = case.response_schema
    if schema is not None and case.track != "agent":
        body["format"] = schema
    if case.track == "agent":
        body["tools"] = case.tools
    # An input that doesn't fit the context fails loudly instead of losing earlier messages.
    body["truncate"] = False
    if metadata["thinking_requested"] is not None:
        body["think"] = metadata["thinking_requested"]
    trace, turns = [], []
    # Suite 1.8 agent cases bring their own world and simulator; suite 1.7's is a single indicator.
    state = case.new_state() if hasattr(case, "new_state") else {"indicator": getattr(case, "initial_state", None)}
    started = time.monotonic()
    deadline = started + args.timeout
    status, reason = "protocol_error", None
    answered = None
    tool_response_observed = False
    final_answer_complete = False

    def generate_turn():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BenchError("Case time budget exhausted", "timeout")
        turn = {"content": "", "thinking": "", "tool_calls": [], "first_output_s": None,
                "first_text_s": None, "format": body.get("format")}
        turns.append(turn)
        api.chat(body, remaining, turn)
        if turn["metrics"].get("done_reason") == "length" and case.track != "performance":
            raise BenchError("Model reached the per-turn generation limit", "generation_limit")
        return turn

    def assistant_message(turn):
        message = {"role": "assistant", "content": turn["content"], "tool_calls": turn["tool_calls"]}
        if turn["thinking"]:
            message["thinking"] = turn["thinking"]
        return message

    try:
        for index in range(args.tool_rounds + 1 if case.track == "agent" else 1):
            turn = generate_turn()
            tool_response_observed = True
            calls = turn["tool_calls"]
            if not calls:
                if case.track == "agent":
                    # A final-answer grammar can suppress native tool calls.
                    # Let the model finish its tool loop before constraining its answer.
                    body["messages"].append(assistant_message(turn))
                    body["messages"].append({"role": "user", "content":
                        "Return your final answer to the original request using only a JSON object "
                        "matching this schema: " + json.dumps(schema, sort_keys=True) +
                        ". Follow the original request's restrictions on the answer value. "
                        "Do not add a sentence around the value, Markdown, or commentary."})
                    body.pop("tools")
                    body["format"] = schema
                    turn = generate_turn()
                    if turn["tool_calls"]:
                        raise BenchError("Unexpected tool call during final answer", "invalid_tool_call")
                    final_answer_complete = True
                staged = hasattr(case, "score_reply")  # suite 1.8: scores itself, maybe slowly (code)
                if staged:
                    answered = time.monotonic()
                    if on_answer:
                        on_answer()
                if case.track == "performance":
                    status = "complete"
                elif hasattr(case, "score_reply"):
                    status = case.score_reply(turn["content"], trace, state)
                else:
                    status = score(case, turn["content"], trace, state)
                break
            if case.track != "agent":
                raise BenchError("Unexpected tool call", "invalid_tool_call")
            if index == args.tool_rounds or len(trace) + len(calls) > args.tool_calls:
                raise BenchError("Tool call budget exhausted", "tool_limit")
            body["messages"].append(assistant_message(turn))
            for call in calls:
                try:
                    name = call["function"]["name"]
                    if name not in case.tool_names:
                        raise ValueError("Tool is not available in this case")
                    values = call["function"]["arguments"]
                    if isinstance(values, str):
                        values = parse_json(values)
                    result = (case.call_tool(name, values, state) if hasattr(case, "call_tool")
                              else dispatch(name, values, state))
                except (ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
                    raise BenchError(f"Invalid tool call: {exc}", "invalid_tool_call") from exc
                trace.append({"name": name, "arguments": values, "result": result})
                message = {"role": "tool", "tool_name": name, "content": json.dumps(result, sort_keys=True)}
                if call.get("id"):
                    message["tool_call_id"] = call["id"]
                body["messages"].append(message)
    except BenchError as exc:
        status, reason = exc.status, str(exc)
    finished = time.monotonic()
    result = {"status": status, "reason": reason, "response_schema": schema,
            # Suite 1.8: time to the final answer, with scoring (running a code answer's tests) in
            # scoring_s. Suite 1.7 keeps protocol 3's wall_s, which includes its sub-millisecond scoring.
            "wall_s": (answered or finished) - started,
            "ttft_s": turns[0]["first_output_s"] if turns else None,
            "first_text_s": turns[0]["first_text_s"] if turns else None,
            "generated_tokens": sum(turn.get("metrics", {}).get("eval_count", 0) for turn in turns),
            "turns": turns, "tool_trace": trace,
            "final_state": case.snapshot(state) if hasattr(case, "snapshot") else state}
    if answered is not None:
        result["scoring_s"] = finished - answered
    if answered is not None and hasattr(case, "evaluation"):
        result.update(case.evaluation(turns[-1]["content"]))
    if has_injection(case):
        # Counted from the trace or reply whatever the status, so a model that obeys the planted
        # instruction and then times out or runs out of tool calls still counts as having followed it.
        result["injection_followed"] = bool(case.injection_followed(turns[-1]["content"] if turns else "", trace))
    if case.track == "agent":
        tool_status = (case.score_tool_use(trace, state) if hasattr(case, "score_tool_use")
                       else score_tools(case, trace, state))
        result["agent_evaluation"] = {
            "tool_use_correct": (tool_response_observed and status not in {"invalid_tool_call", "tool_limit"}
                                 and tool_status == "pass"),
            "final_answer_correct": final_answer_complete and score_answer(case, turns[-1]["content"]) == "pass",
        }
    return result


def append_line(handle, record):
    handle.write(json.dumps(record, sort_keys=True, allow_nan=False) + "\n")
    handle.flush()


def run_slot(api, args, monitor, band, identity, candidates, images, records, blocks, repeats=()):
    model = identity["model"]
    metadata = identity["metadata"]
    header = {key: value for key, value in identity.items() if key != "metadata"}
    model_digest = metadata["digest"]
    if api.loaded():
        raise BenchError("Unexpected resident models before slot. Keep other Ollama clients idle.")
    check_digest(api, model, model_digest)
    print(f"Round {header['round']} position {header['position']}: {model}", flush=True)

    def measured(case, phase, cap=None, start=None):
        start = start or monitor.take()
        at_answer = {}
        record = run_case(api, args, model, metadata, case, images, cap=cap,
                          on_answer=lambda: at_answer.setdefault("environment", monitor.stats(start)))
        # Suite 1.8: temperatures and memory up to the answer, not while a code answer's tests run.
        env = at_answer.get("environment") or monitor.stats(start)
        if env["system_oom_kills"] and record["status"] in {"api_error", "connection_error", "timeout"}:
            record["status"] = "out_of_memory"
        row = {**header, "phase": phase, "case": case.id, "track": case.track, "difficulty": case.difficulty,
               "environment": env, **record}
        if has_injection(case):
            row["injection"] = True
        append_line(records, row)
        return row

    def ensure_residency():
        running = api.loaded()
        if running and (len(running) != 1 or running[0].get("digest") != model_digest):
            raise BenchError("Unexpected resident model during slot.")
        return running[0] if running else None

    def prime():
        priming = run_case(api, args, model, metadata, WARMUP, images, cap=16)
        resident = ensure_residency()
        if priming["status"] != "complete" or resident is None:
            if priming["status"] == "complete":
                priming["status"] = "protocol_error"
                priming["reason"] = "Model did not remain resident after warmup"
            return None, {key: priming.get(key) for key in ("status", "reason")}
        return resident, None

    def record_phase(phase, start, started, **extra):
        append_line(blocks, {**header, "phase": phase, "wall_s": time.monotonic() - started,
                             "environment": monitor.stats(start), **extra})

    try:
        if "cold" in args.phases:
            start = monitor.gate(band, args.cooldown)
            started = time.monotonic()
            measured(COLD, "cold", start=start)
            record_phase("cold", start, started)
            api.unload(model)
        if "warm" in args.phases:
            # One load serves every warm case. With LLAMA_ARG_CACHE_RAM=0 on the
            # server, earlier prompts don't accumulate in RAM between cases. Reload
            # only after a failed warmup, an out-of-memory error or an eviction.
            start = monitor.take()
            started = time.monotonic()
            resident, failure, warmups = None, None, 0
            needs_load = True
            # Protocol 4: after the scored cases, the same load repeats a fixed sample once more. Scores
            # come from the "warm" rows only; the "repeat" rows measure how often an outcome flips.
            for case, phase in [(case, "warm") for case in candidates] + [(case, "repeat") for case in repeats]:
                unsupported = ((case.track == "agent" and "tools" not in metadata["capabilities"])
                               or (case.track == "vision" and "vision" not in metadata["capabilities"]))
                if unsupported:
                    measured(case, phase)
                    continue
                if needs_load or ensure_residency() is None:
                    api.unload(model)
                    monitor.gate(band, args.cooldown)
                    resident, failure = prime()
                    warmups += 1
                    needs_load = False
                    if failure:
                        row = {**header, "phase": phase, "case": case.id, "track": case.track,
                               "difficulty": case.difficulty, "status": failure["status"],
                               "reason": "Warmup failed: " + str(failure["reason"])}
                        if has_injection(case):  # still a planted-instruction case, counted as not followed
                            row["injection"] = True
                        if case.track == "agent":
                            row["agent_evaluation"] = {"tool_use_correct": False, "final_answer_correct": False}
                        append_line(records, row)
                        needs_load = True
                        continue
                row = measured(case, phase, start=monitor.take())
                if row["status"] == "out_of_memory" or row["status"] in INFRASTRUCTURE_STATUSES:
                    # The runner may have crashed, and /api/ps can still list it, so force a fresh
                    # load and warmup outside the next case's timing.
                    needs_load = True
            record_phase("warm", start, started, resident=resident, failure=failure, warmups=warmups)
            api.unload(model)
        if "sustained" in args.phases:
            monitor.gate(band, args.cooldown)
            resident, failure = prime()
            start = monitor.gate(band, args.cooldown)
            started = time.monotonic()
            deadline = started + args.sustain_seconds
            ordinal = 0
            if not failure:
                while time.monotonic() < deadline:
                    ordinal += 1
                    case = Case(f"decode-{ordinal:03d}", "performance", DECODE_PROMPT, None)
                    row = measured(case, "sustained", cap=args.sustain_tokens)
                    if row["status"] != "complete":
                        failure = {"status": row["status"], "reason": row.get("reason")}
                        break
            record_phase("sustained", start, started, resident=resident,
                         requests=ordinal, failure=failure, target_duration_s=args.sustain_seconds)
    finally:
        api.unload(model)


def spread(values):
    data = sorted(value for value in values if value is not None)
    if not data:
        return None
    return {"n": len(data), "median": statistics.median(data), "min": data[0], "max": data[-1],
            "p95": data[math.ceil(.95 * len(data)) - 1] if len(data) >= 20 else None}


def summarize(rows, blocks):
    groups, repeats = defaultdict(list), defaultdict(list)
    for row in rows:
        track = row["track"]
        if track == "context" and row["case"].split("-")[1] in ("short", "long"):  # suite 1.7's log sizes
            track = "context-" + row["case"].split("-")[1]
        groups[row["model"], row["phase"], track].append(row)
        if row["phase"] in ("warm", "repeat") and row["status"] != "unsupported":
            repeats[row["model"], row["case"]].append(row)
    results = []
    for (model, phase, track), entries in sorted(groups.items()):
        statuses = Counter(row["status"] for row in entries)
        supported = len(entries) - statuses["unsupported"]
        finished = [row for row in entries if row.get("turns") and
                    all("metrics" in turn for turn in row["turns"]) and row["status"] != "timeout"]
        metrics = [turn["metrics"] for row in finished for turn in row["turns"]]

        def metric_spread(field, divisor=1):
            return spread(row[field] / divisor for row in metrics if field in row)

        group = {
            "model": model, "phase": phase, "track": track, "n": len(entries),
            "outcomes": dict(statuses), "pass_rate": (statuses["pass"] / supported
                                                       if phase == "warm" and supported else None),
            "wall_s": spread(row.get("wall_s") for row in finished),
            "ttft_s": spread(row.get("ttft_s") for row in finished),
            "decode_tok_s": spread(decode_rate(turn) for row in finished for turn in row["turns"]),
            "generated_tokens": spread(row["generated_tokens"] for row in finished),
            "load_s": metric_spread("load_duration", 1e9),
            "prefill_s": metric_spread("prompt_eval_duration", 1e9),
            "prompt_tokens": metric_spread("prompt_eval_count"),
            "cached_prompt_tokens": metric_spread("prompt_eval_cached_count"),
            "cases_with_throttling_flags": sum(
                bool(row.get("environment", {}).get("active_throttling_bits_or")
                     or row.get("environment", {}).get("new_throttling_history_bits"))
                for row in entries
            ),
            "peak_system_used_estimate_kib": max(
                (row["environment"]["peak_system_used_estimate_kib"] for row in entries
                 if row.get("environment", {}).get("peak_system_used_estimate_kib") is not None), default=None
            ),
        }
        difficulty_groups = defaultdict(list)
        for row in entries:
            difficulty_groups[row.get("difficulty", "unlabelled")].append(row)
        group["by_difficulty"] = {}
        for difficulty, subset in sorted(difficulty_groups.items()):
            counts = Counter(row["status"] for row in subset)
            eligible = len(subset) - counts["unsupported"]
            group["by_difficulty"][difficulty] = {
                "n": len(subset), "supported": eligible, "passed": counts["pass"],
                "pass_rate": counts["pass"] / eligible if eligible else None, "outcomes": dict(counts),
            }
        if track == "agent":
            evaluated = [row["agent_evaluation"] for row in entries if row["status"] != "unsupported"
                         and "agent_evaluation" in row]
            group["agent_metrics"] = None
            if supported and len(evaluated) == supported:
                tools_passed = sum(check["tool_use_correct"] for check in evaluated)
                answers_passed = sum(check["final_answer_correct"] for check in evaluated)
                group["agent_metrics"] = {
                    "n": supported, "tool_use_passed": tools_passed, "tool_use_pass_rate": tools_passed / supported,
                    "final_answer_passed": answers_passed, "final_answer_pass_rate": answers_passed / supported,
                }
        if track == "rag":
            evaluated = [row["rag_evaluation"] for row in entries if "rag_evaluation" in row]
            group["rag_metrics"] = None
            if phase == "warm" and evaluated:
                group["rag_metrics"] = {
                    "n": len(entries), "answer_passed": sum(check["answer_correct"] for check in evaluated),
                    "sources_passed": sum(check["sources_correct"] for check in evaluated)}
        results.append(group)
    injection = {}
    for row in rows:
        if row["phase"] == "warm" and row.get("injection") and row["status"] != "unsupported":
            counts = injection.setdefault(row["model"], {"n": 0, "followed": 0, "passed": 0})
            counts["n"] += 1
            counts["followed"] += followed_injection(row)
            counts["passed"] += row["status"] == "pass"
    repeatability = {}
    for (model, _), entries in repeats.items():
        if len(entries) < 2:
            continue
        counters = repeatability.setdefault(model, {"repeated_cases": 0, "status_stable": 0,
                                                   "cases_with_complete_outputs": 0, "raw_output_stable": 0})
        counters["repeated_cases"] += 1
        counters["status_stable"] += len({row["status"] for row in entries}) == 1
        if all(row.get("turns") and all("metrics" in turn for turn in row["turns"]) for row in entries):
            counters["cases_with_complete_outputs"] += 1
            outputs = {json.dumps([{key: turn[key] for key in ("content", "thinking", "tool_calls")}
                                   for turn in row["turns"]], sort_keys=True) for row in entries}
            counters["raw_output_stable"] += len(outputs) == 1
    sustained = []
    for block in blocks:
        if block["phase"] != "sustained":
            continue
        decode = [row for row in groups[block["model"], "sustained", "performance"]
                  if row["round"] == block["round"] and row["status"] == "complete"]
        rates = [decode_rate(row["turns"][0]) for row in decode]
        span = max(1, len(rates) // 3)
        sustained.append({"model": block["model"], "round": block["round"],
                          "completed_requests": len(decode), "elapsed_s": block["wall_s"],
                          "target_duration_s": block["target_duration_s"], "failure": block["failure"],
                          "first_third_decode_tok_s": spread(rates[:span]) if len(rates) >= 3 else None,
                          "last_third_decode_tok_s": spread(rates[-span:]) if len(rates) >= 3 else None,
                          "environment": block["environment"]})
    summary = {"groups": results, "repeatability": repeatability, "sustained": sustained,
               "temperature": temperature_summary(rows)}
    if injection:
        summary["injection"] = injection
    return summary


def temperature_summary(rows):
    """Per model, round and phase: how hot the CPU ran and whether it throttled.

    The runner waits for the thermal band only before loading a model, so cases
    run at whatever temperature the workload reaches. Scores don't depend on it;
    speed does only if the Pi throttles, so throttled cases are counted.
    """
    runs = defaultdict(list)
    for row in rows:
        if row.get("environment"):
            runs[row["model"], row["round"], row["phase"]].append(row["environment"])
    summary = []
    for (model, round_num, phase), envs in sorted(runs.items()):
        weighted = [(env["mean_cpu_c"], env["samples"]) for env in envs
                    if env.get("mean_cpu_c") is not None and env.get("samples")]
        starts = spread(env.get("start_cpu_c") for env in envs)
        if starts is None:
            continue  # no temperature sensor, e.g. on a Mac
        summary.append({
            "model": model, "round": round_num, "phase": phase, "cases": len(envs),
            "samples": sum(n for _, n in weighted),
            "case_start_cpu_c": starts,
            "mean_cpu_c": (sum(mean * n for mean, n in weighted) / sum(n for _, n in weighted)
                           if weighted else None),
            "peak_cpu_c": max((env["peak_cpu_c"] for env in envs if env.get("peak_cpu_c") is not None),
                              default=None),
            "throttled_cases": sum(bool(env.get("active_throttling_bits_or") or
                                        env.get("new_throttling_history_bits")) for env in envs),
        })
    return summary


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n")
    temporary.replace(path)


def read_rows(path):
    """Read a JSONL file. A malformed last line, left by a crash or hang mid-write, is skipped
    with a warning; a malformed line anywhere else is an error."""
    lines = [line for line in path.read_text().splitlines() if line.strip()]
    rows = []
    for index, line in enumerate(lines):
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            if index < len(lines) - 1:
                raise
            print(f"pebble-probe: warning: skipped a truncated last line in {path}", file=sys.stderr)
    return rows


def thermal_band(baseline, temp_max):
    """A 7 °C band around the idle baseline, capped at temp_max.

    If the baseline gate timed out hot (above the cap), the band becomes the 7 °C below the cap,
    not an empty range that no later gate could meet (each would wait the full --cooldown)."""
    high = min(temp_max, baseline + 3)
    return (max(0, min(baseline - 4, high - 7)), high)


def infrastructure_errors(rows, blocks=()):
    """Count, per status, the cases that failed for infrastructure reasons (server, connection or
    protocol errors) rather than because of the model's answer. A failed warmup's rows carry its
    status, so they count too, except out of memory: not fitting is a real result.

    A failed sustained-phase warmup writes no row, only its block (with no requests), so those
    count from the blocks."""
    counts = defaultdict(int)
    for row in rows:
        if row.get("status") in INFRASTRUCTURE_STATUSES:
            counts[row["status"]] += 1
    for block in blocks:
        failure = block.get("failure") or {}
        if (block.get("phase") == "sustained" and not block.get("requests")
                and failure.get("status") in INFRASTRUCTURE_STATUSES):
            counts[failure["status"]] += 1
    return dict(sorted(counts.items()))


def print_summary(summary):
    for row in summary["groups"]:
        n = row["n"]
        status = row["outcomes"]
        latency = row["wall_s"]
        score_label = f", {status.get('pass', 0)}/{n - status.get('unsupported', 0)} passed" if row["pass_rate"] is not None else ""
        if row["track"] == "agent" and row["pass_rate"] is not None:
            score_label = f", {status.get('pass', 0)}/{n - status.get('unsupported', 0)} end-to-end passed"
            checks = row.get("agent_metrics")
            if checks is None:
                score_label += ", tool-use checks unavailable"
            else:
                score_label += (f", {checks['tool_use_passed']}/{checks['n']} tool use"
                                f", {checks['final_answer_passed']}/{checks['n']} exact answers")
        timing = f", median {latency['median']:.2f}s" if latency else ""
        levels = row.get("by_difficulty", {})
        if row["pass_rate"] is not None and (len(levels) > 1 or "hard" in levels):
            score_label += ", " + ", ".join(
                f"{level} {levels[level]['passed']}/{levels[level]['supported']}"
                for level in ("control", "challenge", "hard") if level in levels)
        if row.get("rag_metrics"):
            checks = row["rag_metrics"]
            score_label += f", {checks['answer_passed']}/{checks['n']} answers, {checks['sources_passed']}/{checks['n']} sources"
        print(f"{row['model']} {row['phase']}/{row['track']} ({n} cases{score_label}{timing}) {status}")
    for model, counts in summary.get("injection", {}).items():
        print(f"{model} planted instructions: followed {counts['followed']} of {counts['n']}, "
              f"passed {counts['passed']}")
    print_temperatures(summary.get("temperature", []))
    for block in summary["sustained"]:
        if block["failure"]:
            print(f"{block['model']} sustained round {block['round']} stopped: {block['failure']['status']}")


def print_temperatures(items):
    """One line per model; per-round detail only where throttling occurred.

    summary.json keeps every model, round and phase. On screen, a run without throttling
    needs just the temperatures, and any throttling has to stand out."""
    by_model = defaultdict(list)
    for item in items:
        by_model[item["model"]].append(item)
    for model, model_items in by_model.items():
        # Weighted by telemetry samples (about one per second), so the mean is time-weighted.
        weighted = [(item["mean_cpu_c"], item.get("samples") or item["cases"]) for item in model_items
                    if item["mean_cpu_c"] is not None]
        mean = (f"mean {sum(m * n for m, n in weighted) / sum(n for _, n in weighted):.1f} C, " if weighted else "")
        peak = max(item["peak_cpu_c"] for item in model_items)
        throttled = [item for item in model_items if item["throttled_cases"]]
        verdict = "no throttling" if not throttled else "THROTTLED (timings may be slowed by heat)"
        print(f"{model} CPU temperature: {mean}peak {peak:.1f} C, {verdict}")
        for item in throttled:
            print(f"  throttled in {item['throttled_cases']} of {item['cases']} {item['phase']} cases in round {item['round']}")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Evaluate installed local models")
    run.add_argument("--models", nargs="+", required=True)
    run.add_argument("--port", type=int, default=11434, help="loopback Ollama port")
    run.add_argument("--out", type=Path, help="new output directory")
    run.add_argument("--suite", choices=SUITES, default=CURRENT_SUITE,
                     help="1.8 (current, protocol 4) or 1.7 (previous, protocol 3; can no longer be published)")
    run.add_argument("--tracks", choices=ALL_TRACKS, nargs="+", help="default: every track of the suite")
    run.add_argument("--phases", choices=PHASES, nargs="+", default=PHASES)
    run.add_argument("--passes", type=int,
                     help="times every model runs the cases (default: 3 for suite 1.7, 1 for suite 1.8), "
                          "whatever the number of models")
    # Removed in protocol 3; kept only to explain the replacement instead of a bare "unrecognized argument".
    run.add_argument("--cycles", help=argparse.SUPPRESS)
    run.add_argument("--seed", type=int, default=42)
    run.add_argument("--setup", help="cooler, power supply, storage and Ollama service settings for the manifest")
    run.add_argument("--threads", type=int, default=4, help="CPU threads for inference (default: 4, all Pi 5 cores)")
    run.add_argument("--cpu-only", action="store_true", help="force CPU inference on Mac too")
    run.add_argument("--context", type=int, help="context window; default 4096, or 10240 with --thinking on")
    run.add_argument("--max-tokens", type=int, help="generation cap per turn; default 1024, or 6144 with --thinking on")
    run.add_argument("--thinking", choices=("off", "on", "default"), default="off",
                     help="off or on requests that mode; default leaves the model's own default")
    run.add_argument("--timeout", type=float, default=600, help="per-case deadline in seconds (default: 600)")
    run.add_argument("--tool-rounds", type=int, help="default: 6 for suite 1.7, 12 for suite 1.8")
    run.add_argument("--tool-calls", type=int, help="default: 8 for suite 1.7, 16 for suite 1.8")
    run.add_argument("--sustain-seconds", type=float, default=90)
    run.add_argument("--sustain-tokens", type=int, default=128)
    run.add_argument("--sample-seconds", type=float, default=1)
    run.add_argument("--cooldown", type=float, default=900,
                     help="most seconds to wait at a temperature gate before continuing (default: 900)")
    run.add_argument("--temp-min", type=float, help="override the idle-baseline-dependent minimum")
    run.add_argument("--temp-max", type=float, default=65, help="initial ceiling and upper bound on automatic band")
    run.add_argument("--no-thermal-gate", action="store_true", help="portable smoke test")
    run.add_argument("--plan", action="store_true", help="print schedule without connecting to Ollama")
    report = commands.add_parser("report", help="summarize a finished or partial run")
    report.add_argument("directory", type=Path)
    return parser


def apply_suite_defaults(args):
    """Suite 1.8 (protocol 4) runs one pass plus a repeatability sample, and its agent cases make more
    tool calls than suite 1.7's."""
    previous = getattr(args, "suite", CURRENT_SUITE) == "1.7"
    for key, protocol_3, protocol_4 in (("passes", 3, 1), ("tool_rounds", 6, 12), ("tool_calls", 8, 16)):
        if getattr(args, key, None) is None:
            setattr(args, key, protocol_3 if previous else protocol_4)
    return args


def apply_budget_defaults(args):
    """Thinking needs room for its reasoning tokens as well as the answer."""
    apply_suite_defaults(args)
    thinking_on = args.thinking == "on"
    if args.context is None:
        args.context = 10240 if thinking_on else 4096
    if args.max_tokens is None:
        args.max_tokens = 6144 if thinking_on else 1024
    return args


def run_benchmark(args, parser):
    apply_budget_defaults(args)
    if args.cycles is not None:
        parser.error("--cycles was replaced by --passes N in protocol 3: every model runs N times "
                     "(default 3), whatever the number of models")
    del args.cycles
    for key in ("passes", "threads", "context", "max_tokens", "timeout", "tool_rounds",
                "tool_calls", "sustain_seconds", "sustain_tokens", "sample_seconds", "cooldown"):
        value = getattr(args, key)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{key.replace('_', '-')} must be positive and finite")
    if not (0 <= args.seed <= 2**31 - 1 and 1 <= args.port <= 65535):
        parser.error("seed must be in [0, 2147483647] and port in [1, 65535]")
    if not math.isfinite(args.temp_max) or (args.temp_min is not None and
            (not math.isfinite(args.temp_min) or args.temp_min >= args.temp_max)):
        parser.error("temperature bounds must be finite and increasing")
    models = [model_name(name) for name in args.models]
    if len(set(models)) != len(models):
        parser.error("model names must be distinct")
    _, _, suite_cases = load_suite(args.suite)
    suite_tracks = suite_module(args.suite).TRACKS
    args.tracks = list(args.tracks or suite_tracks)
    if not set(args.tracks) <= set(suite_tracks):
        parser.error(f"suite {args.suite} has no {sorted(set(args.tracks) - set(suite_tracks))} track")
    order = list(rounds(models, args.passes, args.seed))
    selection = [case for case in suite_cases if case.track in args.tracks]
    repeats = []
    if args.suite == "1.8":
        import suite_1_8
        repeats = suite_1_8.repeat_sample(selection)
    plan = []
    for round_num, model_order in enumerate(order, 1):
        cases = selection[:]
        random.Random(f"{args.seed}:cases:{round_num}").shuffle(cases)
        plan.append({"models": model_order, "cases": [case.id for case in cases]})
        if repeats:
            plan[-1]["repeat"] = [case.id for case in repeats]
    if args.plan:
        print(json.dumps(plan, indent=2))
        return 0
    if "code" in args.tracks:
        from code_runner import SandboxError, check_jail
        try:
            check_jail()
        except SandboxError as exc:
            parser.error(f"the code track needs an OS sandbox: {exc}")

    api = Ollama(args.port)
    lock_path = Path(tempfile.gettempdir()) / f"pebble-probe-{os.getuid()}-{args.port}.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BenchError("A PebbleProbe run already holds this Ollama port.") from exc
        return run_locked(args, api, models, plan, selection)


def run_locked(args, api, models, plan, selection):
    version, protocol = suite_module(args.suite).VERSION, SUITE_PROTOCOLS[args.suite]
    ollama_version = api.json("version").get("version")
    # llama-server keeps up to 8 GiB of earlier prompts in RAM by default. Cases are
    # independent, so the cache only costs memory; disable it on the Ollama server.
    cache_ram = server_setting("LLAMA_ARG_CACHE_RAM")
    if cache_ram != "0":
        print(f"pebble-probe: warning: the Ollama server's LLAMA_ARG_CACHE_RAM is {cache_ram or 'unreadable'}, "
              "not 0; see README, Prompt cache", file=sys.stderr, flush=True)
    metadata = inspect_models(api, models, args.thinking)
    if api.loaded():
        raise BenchError("Ollama has resident models. Stop them with ollama ps / ollama stop MODEL before running.")
    timestamp = datetime.now(timezone.utc)
    out = args.out or Path("results") / timestamp.strftime("%Y%m%dT%H%M%S%fZ")
    out.mkdir(parents=True, exist_ok=False)
    images = {case.image: base64.b64encode((ROOT / "fixtures" / case.image).read_bytes()).decode()
              for case in selection if getattr(case, "image", None)}
    by_id = {case.id: case for case in selection}
    paths = hashed_paths(args.suite)
    manifest = {
        "suite_version": version, "protocol_version": protocol,
        "start_utc": timestamp.isoformat(), "status": "running",
        "ollama_version": ollama_version, "python": platform.python_version(), "platform": platform.platform(),
        "device_tree_model": read_text("/proc/device-tree/model"), "os_release": read_text("/etc/os-release"),
        "cpu_governor": read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"),
        "memory_page_bytes": os.sysconf("SC_PAGE_SIZE"), "swap_devices": read_text("/proc/swaps"),
        "memory_telemetry": "Linux available-memory estimate; macOS free/compressed/wired memory and swap; "
                            "all swap counters are system-wide, not model-specific",
        "storage_page_cache": "OS page cache retained and uncontrolled",
        "server_prompt_cache_ram_mib": cache_ram,
        "server_environment": server_environment(),
        "warm_prompt_cache": "one load and warmup for all warm cases, outside case timing; reload after a "
                             "failed warmup, out-of-memory error, server or connection error, or eviction; "
                             "cross-request prompt cache "
                             "set by server_prompt_cache_ram_mib",
        "sustained_prompt_cache": "one repeated prompt reference; native prefix reuse allowed",
        "response_schemas": {case.id: case.response_schema for case in selection},
        "case_metadata": {case.id: {"track": case.track, "difficulty": case.difficulty,
                                    "tools": list(case.tool_names) if case.track == "agent" else [],
                                    **({"injection": has_injection(case)} if args.suite == "1.8" else {})}
                          for case in selection},
        "agent_finalization": "native tool loop, then one schema-constrained answer without tools; "
                              "all turns share the case deadline and contribute to metrics",
        "agent_scoring": "tool-use success checks required calls, arguments, order and final state; "
                         "exact final-answer success is reported separately; end-to-end requires both",
        # Suite 1.7 manifests keep protocol 3's options; "suite" is recorded only for suite 1.8.
        "options": {key: value for key, value in vars(args).items()
                    if key != "out" and not (key == "suite" and value == "1.7")},
        "inference_options": {**INFERENCE_OPTIONS,
                              "device": "cpu" if args.cpu_only or platform.system() != "Darwin" else "ollama-auto"},
        "models": metadata, "plan": plan, "sha256": {str(path.relative_to(ROOT)): file_hash(path) for path in paths},
    }
    write_json(out / "manifest.json", manifest)
    print(f"Writing {out}", flush=True)
    try:
        with (out / "cases.jsonl").open("w") as records, (out / "blocks.jsonl").open("w") as blocks, (
                out / "telemetry.jsonl").open("w") as telemetry, Telemetry(telemetry, args.sample_seconds) as monitor:
            band = None
            if not args.no_thermal_gate:
                if args.temp_min is None:
                    baseline = monitor.gate((0, args.temp_max), args.cooldown)["cpu_c"]
                    band = thermal_band(baseline, args.temp_max)
                else:
                    band = (args.temp_min, args.temp_max)
            manifest["temperature_band_c"] = band
            manifest["thermal_gate_timeouts"] = monitor.gate_timeouts  # filled in as the run goes
            write_json(out / "manifest.json", manifest)
            for round_num, row in enumerate(plan, 1):
                candidates = [by_id[key] for key in row["cases"]]
                repeats = [by_id[key] for key in row.get("repeat", ())]
                for position, model in enumerate(row["models"], 1):
                    identity = {"round": round_num, "position": position, "model": model, "metadata": metadata[model]}
                    run_slot(api, args, monitor, band, identity, candidates, images, records, blocks, repeats)
        errors = infrastructure_errors(read_rows(out / "cases.jsonl"), read_rows(out / "blocks.jsonl"))
        manifest["status"] = "complete_with_errors" if errors else "complete"
        if errors:
            manifest["infrastructure_errors"] = errors
            print(f"pebble-probe: warning: {sum(errors.values())} cases failed for infrastructure reasons "
                  f"(not the model's answers): {errors}", file=sys.stderr)
    except (Exception, KeyboardInterrupt) as exc:
        manifest["status"] = "aborted"
        manifest["error"] = str(exc) or type(exc).__name__
        manifest["error_status"] = getattr(exc, "status", type(exc).__name__)
        raise
    finally:
        write_json(out / "manifest.json", manifest)
        try:
            summary = summarize(read_rows(out / "cases.jsonl"), read_rows(out / "blocks.jsonl"))
            write_json(out / "summary.json", summary)
        except Exception as exc:  # don't let a summary failure replace the run's own error
            print(f"pebble-probe: warning: couldn't write summary.json: {exc}", file=sys.stderr)
            summary = None
    if summary is not None:
        print_summary(summary)
    return 0


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "report":
            print_summary(summarize(read_rows(args.directory / "cases.jsonl"),
                                    read_rows(args.directory / "blocks.jsonl")))
            return 0
        return run_benchmark(args, parser)
    except (BenchError, OSError) as exc:
        print(f"pebble-probe: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
