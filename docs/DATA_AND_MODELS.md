# Data and models

## Dataset

The active source is the original labelled GSM8K test split: 1,319 rows, pinned by upstream Git revision and SHA-256 in `data/gsm8k_manifest.json`. The source is MIT-licensed; consult the upstream repository for its terms. The downloader verifies complete bytes/row count, each selected question/label/index and the declared seed selection. Cached data stays outside Git.

Questions and expected labels come from upstream rows. No support-policy fixture or authored model answer substitutes for them. Normal/Easy are shared frontend configurations over the same dataset and backend; only actually saved sets populate the browser. Public exposure/repetition limits the conclusions that can be drawn; a smoke sample cannot rank models or prove generalization.

## Inference roles

| Role | Approved tag |
|---|---|
| Generator A | `llama3.2:3b` |
| Generator B | `qwen2.5:3b` |
| Dedicated advisory judge | `llmreg-phi4-mini:3.8b` derived from Phi-4-mini |

Exact digests, sources and family/role constraints are in `config/model_roles.json`; the derived judge recipe is in `config/judge_build.json` and its Modelfile. Models are downloaded from their declared upstreams under their separate licenses. No weight file or model access credential is committed. Startup verifies installed identities; model changes need an explicit reviewed configuration.

## What is gated

New suites accept a numeric-only value or optional working ending in one unambiguous terminal `Final answer: <number>` line. The accepted final value is compared with the source label. Historical evidence retains its frozen rule. The default gate checks paired new failures, pass-rate drop and minimum candidate acceptance; JSON Schema components validate declared structured contracts.

Exact numeric acceptance does not prove every reasoning step. Dedicated model family separation does not establish judge accuracy: observed Phi position sensitivity and contradictory output are preserved, with independent human calibration missing. Phi and historical semantic/NLI research remain non-gating. Declared seeds, thresholds and model IDs are configuration, not hardcoded predictions.
