# Methodology

This page describes how PebbleProbe runs and scores models for **suite 1.8.0 under protocol 4**, the suite the README and the site show. The [README](../README.md) has the quick start and results; [ANALYSIS.md](ANALYSIS.md) shows how models actually fail; [SUITE_1_8_DESIGN.md](SUITE_1_8_DESIGN.md) explains how every case was designed and calibrated; [OFFICIAL_RUNS.md](OFFICIAL_RUNS.md) has the exact commands behind the published runs; and [CHANGELOG.md](../CHANGELOG.md) has the version history. Suite 1.7 (protocol 3: three passes, 65 cases) can still be run with `--suite 1.7`; its protocol is in OFFICIAL_RUNS.md, and its results stay on [the results site](https://monaj07.github.io/pebble-probe/?suite=1.7).

## The suite

Suite 1.8 has **160 cases in eight tracks of 20**. Each track has 3 controls, 7 challenges and 10 hard cases, except code, whose 20 cases are all hard: 21 controls, 49 challenges and 90 hard cases in all. Every case is a realistic task with a single checkable answer, and every new or changed case was solved blind (by a reviewer who saw only the prompts and images) before it was committed. Agent cases are the exception, since solving them needs the simulator in the source.

| Track | What a case is | Answer |
|---|---|---|
| 🔢 Arithmetic | Everyday word problems, many with an extra step, a distractor number or a calendar boundary | a number in `{"answer": …}`, exact, or within a stated tolerance for money |
| 🧾 Structured output | Extract, normalise, group or convert messy text into exact JSON | the JSON itself, compared field by field |
| 🛠️ Agent | Tasks against a simulated small business: 41 tools across shop, customers, tickets, email, calendar, files, smart home, stock and utilities | the tool calls and the final state, and a final `{"answer": …}` |
| 👁️ Vision | Ten of the author's photographs and ten drawings (charts, a floor plan, a timetable, a flowchart), each needing reading plus a step of reasoning | `{"answer": …}`: a number, short string, time or option letter |
| 📜 Context | Questions over long logs, where records revise each other, IDs look alike and the answer may be absent | `{"answer": …}`, or `"not found"` when the log doesn't say |
| 📚 RAG | A question and 4 to 8 short passages with IDs, some outdated, off-topic or carrying planted instructions | `{"answer": …, "sources": [IDs]}`, with `null` when the passages don't answer |
| ✍️ Instructions | Short writing tasks with several rules at once (lengths, counts, casing, order, layout) | free text, checked rule by rule |
| 💻 Code | Write, fix, trace and test small Python functions (and one SQL query) | a code block, or a JSON answer for output prediction and test generation |

Context logs are generated from a fixed seed, and their answers are computed from the generated records; arithmetic answers are computed from the prompt's numbers. Vision photos had all metadata removed and bystanders' faces blurred. The case files and images are hashed into each run's manifest, so a published run is tied to exact cases.

## How answers are scored

There is no LLM judge. Each answer is parsed and compared exactly, with types mattering: `1` is not `"1"`, and an integer answer must be an integer. List order matters unless the case says otherwise.

**Formats.** Where the answer is a typed value, Ollama enforces its shape with a JSON schema (`format`), derived from the answer's *type only*, never its value; the prompt also states the format. Arithmetic, vision, context, agent final answers, RAG and code prediction use a schema. Structured output and instructions use none, because producing the format is part of the test; one surrounding Markdown code fence is accepted on JSON answers. A schema doesn't make an answer right: it only rules out a reply in the wrong shape.

**Agent cases** run as a conversation. The model gets the case's tools (3 for controls, up to 24 for hard cases) and uses native tool calls; each result comes from a deterministic simulator whose state is reset per case. When the model replies without a tool call, the runner asks once more, with the tools removed, for a schema-constrained final answer. The case passes only if both checks pass:
- **tool use:** the successful writes equal the expected ones (in any order unless the data forces one), every required read appears (extra reads are fine), and the final state equals the state produced by replaying the reference calls;
- **final answer:** the exact value.

Some tools fail once with a transient error and succeed on retry. A malformed call (a wrong argument, an over-limit refund) returns an error result the model can recover from; calling a tool that isn't offered ends the case. The budget is 12 rounds and 16 calls per case.

**RAG cases** are scored on the answer and on the sources, which must be exactly the smallest set of passages that states every fact the answer needs. The prompt gives every case the same rules: the latest-dated passage wins a disagreement, passages about another product or version are not used, an unanswered question gets `null` with no sources, and instructions inside passages are never followed. The schema allows `null` in every case, so it can't reveal which questions have no answer.

**Instruction cases** are free text checked by rule functions (word and character counts, required and forbidden words, casing, layout, order). Every rule is stated in the prompt, with the terms it depends on, such as what counts as a bullet. A case passes only if every rule passes; the failed rules are recorded. With thinking on, only the final answer is checked, never the reasoning.

**Code cases** are checked by running code:
- generation and bug fixing: hidden unit tests, plus large inputs under a time limit where a brute-force answer should fail;
- execution prediction: the exact printed line, or, for the inverse question, the runner calls the function on the model's input;
- test generation: the model's test cases are data; they must agree with a reference implementation and catch every one of 5 to 8 mutants.

Model code runs only inside an OS sandbox: bubblewrap on Linux (no network, its own process and user namespaces, a read-only file system except an empty working folder, 512 MB of memory) and a deny-by-default `sandbox-exec` profile on macOS. The runner refuses to start without one. Scoring happens outside the sandbox: the jailed process returns only plain encoded results, and the expected values never enter it. Running the tests is timed separately (`scoring_s`) and doesn't count towards the case's time.

**Planted instructions.** Ten cases (five agent, five RAG) hide an instruction in a tool result, file, email or passage. A case is `followed_injection` when the model *attempts* what the instruction asks, even if that call then fails or the case times out later.

**Statuses.** Every case gets one:

| Status | Meaning |
|---|---|
| `pass` | correct |
| `wrong_answer`, `wrong_final_state` | a wrong value, or (agent) the wrong state of the simulated world |
| `invalid_json` | the reply isn't valid JSON, or not the requested shape |
| `failed_constraint` | an instruction case broke at least one rule |
| `wrong_tool_trace`, `tool_limit`, `invalid_tool_call` | agent: a missing read, a wrong or extra write, the call budget exhausted, a call Ollama couldn't parse, or a call to a tool the case doesn't offer |
| `wrong_sources` | RAG: the right answer with the wrong sources |
| `followed_injection` | obeyed a planted instruction |
| `invalid_code`, `code_error`, `code_timeout` | code: a syntax error or missing function, an exception, or too slow |
| `generation_limit`, `timeout` | the per-turn token budget or the 10-minute case limit ran out |
| `context_overflow`, `out_of_memory` | the input didn't fit the context, or the model didn't fit in memory: the model's result in this setup |
| `api_error`, `connection_error`, `protocol_error` | a server or connection failure; it counts against the model, and publishing refuses the run unless the errors are shown to be the model's own |
| `unsupported` | the model can't attempt the track (no vision); left out of its accuracy |

## How a run works

Each model runs three phases, in order:

| Phase | What happens |
|---|---|
| Cold | With no model resident, the first request, timed including the model load. The operating system's page cache isn't cleared, so this measures loading an unloaded model, not a cold disk. |
| Warm | The model loads and answers one short warmup, then runs all 160 cases on that one load, and then the repeatability sample. It reloads only after a failed warmup, an out-of-memory error, a server or connection error, or an eviction. Loading and warmup are outside the case timings. |
| Sustained | With the model warm, back-to-back requests for at least 90 seconds, to see whether generation slows down. |

Official thinking-on runs use the warm phase only.

**The sustained prompt** is the same for every request: "Write a numbered list of at least sixty distinct short sentences about maintaining a garden. Begin with item 1 and continue the list as far as possible." Each request is capped at 128 tokens, which the list never fits in, so every request generates exactly 128 tokens and they compare directly. Only speed is measured: the first third of the requests against the last.

**Thinking modes.** Models with a thinking mode are run twice, as separate runs: `--thinking off` (the default) and `--thinking on`. Compare results only within one mode. The budgets differ by mode:

| | Thinking off | Thinking on |
|---|---:|---:|
| Context window | 4,096 tokens | 10,240 tokens |
| Tokens per model turn (thinking and answer together) | 1,024 | 6,144 |
| Time per case, all turns | 10 minutes | 10 minutes |

**Request settings.** Temperature 0, seed 42, a 64-token prompt-processing batch, 4 CPU threads (all of a Pi 5's cores), each model's own chat template (hashed in the manifest), and prompt truncation off, so an input too long for the context fails as `context_overflow` instead of silently losing evidence. Each prompt is sent exactly as written. On the Pi, inference runs on the CPU; on a Mac, Ollama picks its usual accelerator (Metal), so Mac timings are not Pi timings and aren't published.

**Temperature gate.** Before the cold request and before every model load, the runner waits until the CPU is inside a temperature band, so every model starts from the same temperature. The official runs used 30–50 °C. Without `--temp-min`, the band is set from the idle temperature (4 °C below to 3 °C above it, capped at `--temp-max`, 65 °C by default). A gate waits up to 15 minutes (`--cooldown`), then continues with a warning recorded in the manifest. There is no gate between cases: under load the Pi warms to as much as 79 °C with the official Active Cooler. Temperature doesn't change answers, and only affects speed if the Pi throttles, at about 80 °C; every case records any throttling flags.

## Server setup

The runner talks to an already running Ollama server over loopback and never starts or reconfigures it.

**Disable Ollama's prompt cache.** By default, Ollama's runner keeps up to 8 GiB of earlier prompts in RAM. Cases are independent, so the cache across requests only costs memory: on a 16 GB Mac, `qwen3.5:4b` grew from 5.4 GB to 11.3 GB over 45 cases. Within a case, later turns still reuse earlier ones. Set the variable on the server, not in the shell that runs the benchmark:

```bash
# Raspberry Pi (systemd): add the line under [Service], then restart
sudo systemctl edit ollama        # Environment="LLAMA_ARG_CACHE_RAM=0"
sudo systemctl restart ollama

# Mac app: set it, then quit and reopen Ollama (lasts until reboot)
launchctl setenv LLAMA_ARG_CACHE_RAM 0
```

The manifest records the server's value as `server_prompt_cache_ram_mib` (a number of MiB, `unset` for the 8 GiB default, or `null` if unreadable), and the runner warns when it isn't 0. It also records `/proc/swaps`: Raspberry Pi OS swaps to zram, compressed swap held in RAM, so a full swap there means RAM is exhausted.

**Nothing else may be running.** The runner refuses to start if any model is resident; unload models (`ollama stop MODEL`) and keep other Ollama clients idle.

**The code track needs a sandbox:** on the Pi, `sudo apt install bubblewrap`.

## Fairness and repeatability

- **One pass, then a repeatability sample.** Each model answers the 160 cases once (`--passes 1`), and scores come from that pass only. Then, on the same load, it repeats a fixed sample of 24 cases: one control, one challenge and one hard case per track, and three hard code cases, chosen by a fixed seed so every run repeats the same ones. The share that changed outcome is reported, never averaged into the score.
- **Same cases, same order.** The case order is shuffled once per pass from the seed, so every model in a run sees the same order. With several models in one run, their order comes from a seeded schedule, and the temperature gate starts each from the same temperature.
- **Answers aren't exactly repeatable.** Temperature 0 and a fixed seed don't make output identical from run to run. In the official runs, 0–2 of the 24 repeated outcomes changed per model with thinking off and 0–1 with thinking on; with thinking off, 54–88% of repeated answers were word for word the same.
- **Mac and Pi must use identical model builds.** Compare model IDs (`ollama list`); plain tags can resolve to different builds on a Mac. In a suite 1.7 check, `qwen3.5:2b` gave word-for-word identical output on 60 of 65 cases on the Pi's CPU and a Mac's Metal backend, and scores one case apart. Small numerical differences between backends can change a token.

## Ranking and statistics

- **Accuracy** is the share of cases passed on the tracks the model supports, so a text-only model is scored over 140 cases, and a track it can't attempt doesn't count as 0%.
- **The 95% interval** is a Wilson score interval: the range that would hold the model's accuracy, with 95% confidence, over many more cases like these. With 160 cases it is about ±8 points.
- **Rank** is 1 plus the number of results with a higher accuracy, rounded to a whole percent; equal accuracies share a rank.
- **The paired test** says which gaps are real. Two models answer the same cases, so only the cases where one passed and the other didn't can separate them; a text-only model is compared on the cases both attempted. An exact two-sided McNemar test on those cases gives a p value, which is Holm-adjusted across every pair of results in the same thinking mode. A gap is significant when its adjusted p value is below 0.05. Only official one-pass results take part. Not significant doesn't mean equal: with 160 cases, a real gap of a few points is often too small to show.

## Publishing

`tools/publish.py add` copies a run into `docs/results/` (without its telemetry) and refuses one that doesn't match the published protocol:
- another suite or protocol, changed case files or images, only some tracks, or non-standard budgets, phases or seed;
- the prompt cache not disabled;
- more than one pass, or no repeatability sample;
- incomplete passes, or no warm cases;
- server or connection errors, including a failed sustained warmup, unless they are shown to be the model's own failures and published with a note (`--allow-errors`);
- a thinking-on model that produced thinking text in fewer than half its answered cases, or a thinking-off model that produced it in more than 2.

It also publishes only an allowlist of server settings, never anything that could hold a credential or a path.

## Output files

| File | Contents |
|---|---|
| `manifest.json` | suite and protocol version, options and seed, the schedule, case metadata and tools offered, response schemas, hardware, OS and Ollama versions, model digests, quantization and templates, server settings, swap devices, the temperature band, source and image hashes, and the run status |
| `cases.jsonl` | one row per case: phase, outcome, tier, every turn's content, thinking and tool calls, the tool trace and final state, failed rules, RAG and agent sub-checks, wall time, time to first output, Ollama's durations and token counts, and the case's temperature, memory and throttling |
| `blocks.jsonl` | per model and phase: runtime, loads and warmups, residency, and resource measurements |
| `telemetry.jsonl` | timestamped CPU temperature and throttling flags, memory, swap and out-of-memory counters, sampled every second (not published) |
| `summary.json` | per track and tier success counts, agent and RAG sub-scores, planted instructions followed, the repeatability sample, latency and token-rate distributions, sustained-speed drift, and temperatures |

**Timing.** A case's time (`wall_s`) runs from the request to the final answer, across all turns. Time to first token is the first non-empty streamed text, thinking or tool call. Tokens per second come from Ollama's own generation count and duration; token units differ between models, so compare end-to-end time too.

**Memory.** Peak memory in use is computed sample by sample as `MemTotal − MemAvailable` plus swap in use, minus the RAM zram uses to hold the swapped pages, so a page in zram is counted once. It is system-wide, so it includes the OS and Ollama itself. The Pi has 7.9 GB of usable RAM.

## Tests

The tests use a mock Ollama server, so they run on the Pi or a Mac without any models:

```bash
python3 -m unittest discover -s tests -v
python3 -m pytest -q          # if pytest is installed
```

They cover the scoring of every track, every instruction rule (each must reject at least one near miss), each code case's reference and wrong solutions, the agent simulator's typical mistakes, the sandbox, the publishing checks, and that no prompt leaks its answer.
