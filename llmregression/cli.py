"""Command line entry point with CI-friendly exit codes."""

from __future__ import annotations

import argparse
import json
import platform
import time
from importlib.metadata import version
from pathlib import Path

from .data import ValidationError, load_gate_config, load_responses, load_suite, sha256_file
from .engine import compare, markdown_summary
from .ragtruth import lexical_support, load_corpus, run_study, write_study
from .provenance import validate_live_capture
from .logging_utils import clear_logging, configure_logging, get_logger, set_log_context
from .postgres import DatabaseError, configured_store, database_command


logger = get_logger(__name__)


def main(argv: list[str] | None = None) -> int:
    try:
        return _run_cli(argv)
    finally:
        from .ollama_local import release_worker
        release_worker()
        clear_logging()


def _compare_capture(args: argparse.Namespace, *, fresh_live_run: bool) -> int:
    """Validate provider evidence, evaluate paired outputs, and write the gate report."""
    try:
        suite = load_suite(args.suite)
        baseline = load_responses(args.baseline, suite)
        candidate = load_responses(args.candidate, suite)
        config = load_gate_config(args.config)
        hashes = {name: sha256_file(path) for name, path in (
            ("suite", args.suite), ("baseline", args.baseline),
            ("candidate", args.candidate), ("config", args.config),
        )}
        metrics, rows = compare(suite, baseline, candidate, config, hashes)
        from .evaluation_identity import evaluator_identity
        metrics['evaluator_identity'] = evaluator_identity()
        metrics["response_origin"] = "captured"
        metrics["fresh_live_run"] = fresh_live_run
        if getattr(args,"execution",None): metrics["execution"]=args.execution
        metrics["captures"] = {
            "baseline": validate_live_capture(suite, args.suite, args.baseline,
                                              args.baseline_instructions, args.baseline_metadata),
            "candidate": validate_live_capture(suite, args.suite, args.candidate,
                                               args.candidate_instructions, args.candidate_metadata),
        }
        if set(metrics["captures"]["baseline"]["response_ids"]) & set(metrics["captures"]["candidate"]["response_ids"]):
            raise ValidationError("baseline and candidate captures share a provider response ID")
        metrics["input_sha256"].update({
            "baseline_metadata": sha256_file(args.baseline_metadata),
            "candidate_metadata": sha256_file(args.candidate_metadata),
            "baseline_instructions": sha256_file(args.baseline_instructions),
            "candidate_instructions": sha256_file(args.candidate_instructions),
        })
        args.out.mkdir(parents=True, exist_ok=True)
        from .io_utils import atomic_text
        atomic_text(args.out/"metrics.json",json.dumps(metrics,indent=2,sort_keys=True)+"\n")
        atomic_text(args.out/"case_results.jsonl","".join(json.dumps(row,sort_keys=True)+"\n" for row in rows))
        atomic_text(args.out/"experiment_summary.md",markdown_summary(metrics,rows))
    except (ValidationError, OSError, UnicodeError) as exc:
        logger.error("Comparison error: %s", exc)
        logger.debug("Comparison traceback", exc_info=True)
        if fresh_live_run:
            from .provider_errors import write_failure
            try:
                write_failure(args.out.parent / 'failure.json', exc, args.provider, 'comparison_validation')
            except OSError:
                logger.error("Could not save comparison failure facts")
        return 2

    verdict = "PASS" if metrics["gate"]["passed"] else "FAIL"
    logger.info("Comparison complete suite=%s candidate_passed=%d/%d gate=%s output=%s",
                suite.suite_id, metrics["candidate"]["passed"], len(suite.cases), verdict, args.out)
    print(f"{verdict}: {metrics['candidate']['passed']}/{metrics['suite']['case_count']} candidate cases passed; report: {args.out / 'experiment_summary.md'}")
    return 0 if metrics["gate"]["passed"] else 1


def _run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="llmregression", description="Run and compare paired AI responses")
    subparsers = parser.add_subparsers(dest="command", required=True)
    command = subparsers.add_parser("compare", help="evaluate two response sets and apply a gate")
    command.add_argument("--suite", type=Path, required=True)
    command.add_argument("--baseline", type=Path, required=True)
    command.add_argument("--candidate", type=Path, required=True)
    command.add_argument("--config", type=Path, required=True)
    command.add_argument("--out", type=Path, required=True)
    command.add_argument("--baseline-metadata", type=Path, required=True)
    command.add_argument("--candidate-metadata", type=Path, required=True)
    command.add_argument("--baseline-instructions", type=Path, required=True)
    command.add_argument("--candidate-instructions", type=Path, required=True)
    live = subparsers.add_parser("run-live", help="build a labeled suite, call local Ollama for both versions, and gate")
    live.add_argument("--provider", choices=("ollama_a", "ollama_b"), required=True)
    live.add_argument("--dataset-manifest", type=Path, required=True)
    live.add_argument("--dataset-file", type=Path, required=True)
    live.add_argument("--case-count", type=int, required=True)
    live.add_argument("--selection-seed", required=True)
    live.add_argument("--campaign-manifest", type=Path)
    live.add_argument("--partition", choices=('development','calibration','holdout'))
    live.add_argument("--model", help="same model for both versions; or supply both version model IDs")
    live.add_argument("--additional-requests",type=int,default=0,help="explicit resume-only request allowance extension; appended to ledger")
    live.add_argument("--baseline-model")
    live.add_argument("--candidate-model")
    live.add_argument("--min-request-interval",type=float,default=6,help="pace generation starts; seconds between requests")
    live.add_argument("--max-requests", type=int, help="hard generation request allowance; default 2 x cases for a new run")
    live.add_argument("--max-prompt-bytes", type=int, default=1048576, help="hard sum of UTF-8 instruction/question bytes sent")
    live.add_argument("--max-reserved-output-tokens", type=int, help="sum of per-request output-cap reservations")
    live.add_argument("--max-usd", type=str, help="unsupported hard cost guarantee: fails closed until provider billing bounds exist")
    live.add_argument("--max-input-tokens", type=int, help="unsupported universal token bound: use the explicit prompt-byte allowance")
    live.add_argument("--max-output-tokens", type=int, required=True)
    live.add_argument("--baseline-instructions", type=Path, required=True)
    live.add_argument("--candidate-instructions", type=Path, required=True)
    live.add_argument("--config", type=Path, required=True)
    live.add_argument("--out", type=Path, required=True)
    live.add_argument("--attempt-token", help=argparse.SUPPRESS)
    live.add_argument("--resume", action="store_true", help="resume saved responses using exactly the same request inputs")
    study = subparsers.add_parser("ragtruth-study", help="measure grounding agreement and a paired oracle gate on RAGTruth QA")
    study.add_argument("--manifest", type=Path, required=True)
    study.add_argument("--dataset-dir", type=Path, required=True)
    study.add_argument("--baseline-model", required=True)
    study.add_argument("--candidate-model", required=True)
    study.add_argument("--evaluator", choices=("lexical", "nli"), default="lexical")
    study.add_argument("--model-dir", type=Path)
    study.add_argument("--train-sources", type=int)
    study.add_argument("--test-sources", type=int)
    study.add_argument("--out", type=Path, required=True)
    campaign_command=subparsers.add_parser('campaign-plan',help='freeze source-disjoint partitions; no model calls')
    campaign_command.add_argument('--dataset-manifest',type=Path,required=True)
    campaign_command.add_argument('--selection-seed',required=True)
    campaign_command.add_argument('--development-cases',type=int,default=200)
    campaign_command.add_argument('--calibration-cases',type=int,default=200)
    campaign_command.add_argument('--accuracy-half-width',type=float,default=.05)
    campaign_command.add_argument('--exclude-runs',type=Path,default=Path(__file__).resolve().parents[1]/'results/live_runs')
    campaign_command.add_argument('--out',type=Path,required=True)
    semantic_command=subparsers.add_parser('semantic-audit',help='verify genuine labels and assess semantic readiness without generation')
    for option in ('metrics','case-results','manifest','dataset-dir','out'):
        semantic_command.add_argument('--'+option,type=Path,required=True)
    database = subparsers.add_parser("db", help="initialize, import or verify real PostgreSQL evidence")
    database.add_argument("db_action", choices=("init", "status", "import-runs", "verify"))
    database.add_argument("--runs-dir", type=Path, default=Path(__file__).resolve().parents[1] / "results" / "live_runs")
    database.add_argument("--run-id")
    for subcommand in (command, live, study, database, campaign_command,semantic_command):
        subcommand.add_argument("--log-format",choices=("text","json"),default="text")
        subcommand.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO",
                                help="terminal detail; DEBUG includes case-level events (default: INFO)")
    args = parser.parse_args(argv)
    configure_logging(args.log_level,json_format=args.log_format=="json")
    if args.command=="run-live": set_log_context(run_id=args.out.name,provider=args.provider)
    logger.info("Starting command=%s", args.command)

    if args.command=='semantic-audit':
        try:
            from .semantic_readiness import audit_files
            print(json.dumps(audit_files(args.metrics,args.case_results,args.manifest,args.dataset_dir,args.out),sort_keys=True))
            return 0
        except (ValidationError,OSError,KeyError,TypeError,ValueError) as exc:
            logger.error('Semantic evidence audit failed: %s',exc)
            return 2

    if args.command=='campaign-plan':
        try:
            from .campaign import create_protocol
            protocol=create_protocol(args.dataset_manifest,args.out,args.selection_seed,args.development_cases,args.calibration_cases,args.accuracy_half_width,args.exclude_runs)
            print(json.dumps(protocol,sort_keys=True))
            return 0
        except (ValidationError,OSError,ValueError) as exc:
            logger.error('Campaign planning failed: %s',exc)
            return 2

    if args.command == "db":
        try:
            return database_command(args)
        except (DatabaseError, ValidationError, OSError) as exc:
            logger.error("Database command failed: %s", exc)
            return 2

    if args.command == "run-live":
        store = None
        attempt_started = False
        stage = 'preflight'
        try:
            from .gsm8k import build_suite
            from .ollama_local import capture_ollama,freeze
            root = Path(__file__).resolve().parents[1]
            import re
            models = dict(baseline=args.baseline_model or args.model,candidate=args.candidate_model or args.model)
            if any(not isinstance(m,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:-]{0,99}',m) for m in models.values()):
                raise ValidationError('Supply --model or both --baseline-model and --candidate-model')
            if args.max_usd is not None or args.max_input_tokens is not None:
                raise ValidationError('Hard USD/input-token guarantees are not established for these providers; request, prompt-byte and output-reservation limits are enforceable')
            from .settings import completion_policy, validate_completion_policy
            saved_local = None
            if args.resume:
                from .data import strict_json_loads
                saved_request = strict_json_loads((args.out/'run_config/request.json').read_text(encoding='utf-8'), 'frozen request')
                if not isinstance(saved_request,dict) or not isinstance(saved_request.get('ollama'),dict):
                    raise ValidationError('Resume requires a valid frozen local runtime configuration')
                saved_local = saved_request['ollama']
            completion = (validate_completion_policy(saved_local['completion_policy']) if saved_local and 'completion_policy' in saved_local
                          else None if args.resume else completion_policy())
            max_cap = completion['max_output_tokens'] if completion else 512
            if not 1 <= args.max_output_tokens <= max_cap:
                raise ValidationError(f'Local output cap must be from1 to{max_cap}; negative/unlimited generation is forbidden')
            if args.additional_requests and not args.resume:
                raise ValidationError("Additional allowance is only for explicit resume")
            args.model=models['candidate']
            request=dict(provider=args.provider,model=args.model,case_count=args.case_count,
                         selection_seed=args.selection_seed,max_output_tokens=args.max_output_tokens)
            policy=dict(min_interval_seconds=args.min_request_interval,max_requests=args.max_requests if args.max_requests is not None else 2*args.case_count,
                        max_prompt_bytes=args.max_prompt_bytes,
                        max_reserved_output_tokens=args.max_reserved_output_tokens if args.max_reserved_output_tokens is not None else (args.max_requests if args.max_requests is not None else 2*args.case_count)*args.max_output_tokens)
            if args.baseline_model or args.candidate_model:
                request.update(baseline_model=models['baseline'],candidate_model=models['candidate'])
            # Preserve legacy claim identity, but new model configurations/limits are frozen.
            request["limits"]=policy
            from .run_control import RunControl
            RunControl.validate_policy(policy)
            if policy["max_requests"]<2*args.case_count and not args.resume:
                raise ValidationError("Request allowance cannot complete this comparison")
            if args.resume and not (args.out/'run_control.json').exists() and args.max_requests is None:
                raise ValidationError('Legacy resume needs an explicitly reviewed --max-requests allowance; earlier attempted requests were not recorded')
            if args.provider not in ("ollama_a","ollama_b"):
                raise ValidationError("Cloud generation is retired from this workflow")
            from .model_roles import declared_model
            for tag in models.values():declared_model(tag,'generator')
            local_config=freeze(list(models.values()), existing=saved_local)
            from .model_roles import validate_generators
            validate_generators(list(models.values()),local_config)
            request["ollama"]=local_config
            from .ollama_local import acquire_worker
            if args.resume:
                saved_control=RunControl(args.out/'run_control.json',policy,resume=True,prior_requests_known=(args.out/'run_control.json').exists())
                saved_control.close()
            stage='local_queue'
            acquire_worker(root,args.out/'cancel.requested')
            stage='preflight'
            if (args.out/'cancel.requested').exists() and not args.resume:
                stage='cancel_check'
                from .provider_errors import ProviderFailure
                raise ProviderFailure(args.provider,'cancelled')
            if args.out.exists() and not args.resume:
                raise ValidationError("live run output directory already exists; choose a fresh path")
            load_gate_config(args.config)
            instruction_bytes = {version: path.read_bytes() for version, path in (
                ("baseline", args.baseline_instructions), ("candidate", args.candidate_instructions))}
            instructions = {version: data.decode("utf-8") for version, data in instruction_bytes.items()}
            from .experiment import comparison_kind
            kind=comparison_kind(models["baseline"],models["candidate"],instruction_bytes["baseline"],instruction_bytes["candidate"])
            if any(not text.strip() for text in instructions.values()):
                raise ValidationError("both instruction files must contain text")
            store = configured_store(root)
            if store:
                store.health()
                token = store.begin_attempt(args.out.name, request, args.attempt_token, resume=args.resume)
                store.maintain_lease(args.out.name, token)
                attempt_started = True
            suite_path = args.out / "suite.json"
            stage = 'source_setup'
            if args.resume:
                suite = load_suite(suite_path)
                if len(suite.cases) != args.case_count or suite.source['selection_seed'] != args.selection_seed:
                    raise ValidationError('Resume requires the original source selection and case count')
            else:
                campaign=None
                if bool(args.campaign_manifest) != bool(args.partition):
                    raise ValidationError('Campaign manifest and partition must be supplied together')
                if args.campaign_manifest:
                    from .data import strict_json_loads
                    campaign=dict(protocol=strict_json_loads(args.campaign_manifest.read_text(encoding='utf-8'),'campaign protocol'),partition=args.partition)
                suite = build_suite(args.dataset_manifest,args.dataset_file,args.case_count,args.selection_seed,suite_path,campaign=campaign,
                                    assertion_kind='final_numeric_equals_v1')
            snapshot_dir = args.out / "run_config"
            snapshot_dir.mkdir(parents=True, exist_ok=args.resume)
            snapshot_paths = {version: snapshot_dir / f"{version}_instructions.txt"
                              for version in ("baseline", "candidate")}
            for version, snapshot_path in snapshot_paths.items():
                if args.resume:
                    if snapshot_path.read_bytes() != instruction_bytes[version]:
                        raise ValidationError('Resume requires the original instructions')
                else:
                    snapshot_path.write_bytes(instruction_bytes[version])
            config_snapshot = snapshot_dir / "gate.json"
            if args.resume:
                if config_snapshot.read_bytes() != args.config.read_bytes():
                    raise ValidationError('Resume requires the original gate')
            else:
                config_snapshot.write_bytes(args.config.read_bytes())
            load_gate_config(config_snapshot)
            logger.info("Saved immutable run inputs path=%s", snapshot_dir)
            if not args.resume:
                prompt_bytes=sum(len(instructions[v].encode('utf-8'))+len(case.input.encode('utf-8')) for v in ('baseline','candidate') for case in suite.cases)
                if prompt_bytes>policy['max_prompt_bytes'] or 2*len(suite.cases)*args.max_output_tokens>policy['max_reserved_output_tokens']:
                    raise ValidationError('Known full comparison exceeds its prompt-byte/output-reservation allowance; no model call made')
            from .run_control import RunControl
            control=RunControl(args.out/'run_control.json',policy,resume=args.resume,prior_requests_known=not args.resume or (args.out/'run_control.json').exists())
            reservations_before=len(control.data["requests"])
            reused_responses=0
            request_path=snapshot_dir/'request.json'
            frozen=dict(models=models,limits=policy,provider=args.provider,
                        request_order='baseline_then_candidate',sampling='explicit_local_options')
            frozen['ollama']=local_config
            if request_path.exists():
                from .data import strict_json_loads
                original_request = strict_json_loads(request_path.read_text(encoding='utf-8'),'frozen request')
                if original_request.get('sampling')=='provider_default' and original_request.get('reasoning_effort') is None:
                    frozen.update(sampling='provider_default',reasoning_effort=None)
                if original_request != frozen:
                    raise ValidationError('Resume requires the original model configuration and limits')
            else:
                from .io_utils import atomic_text
                atomic_text(request_path,json.dumps(frozen,sort_keys=True,indent=2)+'\n')
            if args.additional_requests: control.extend_allowance(args.additional_requests,args.max_output_tokens)
            captures = {}
            if args.resume:
                from .recovery import resume_plan
                source = 'ollama_native_chat'
                recovery_request = dict(request)
                recovery_request.update(baseline_model=models["baseline"],candidate_model=models["candidate"])
                remaining_plan=resume_plan(args.out,recovery_request)
                reused_responses=sum(remaining_plan["completed"].values())
                prompt_bytes=sum(len(instructions[v].encode('utf-8'))+len(case.input.encode('utf-8')) for v in ('baseline','candidate') for case in suite.cases[remaining_plan['completed'][v]:])
                control._bounds(remaining_plan['remaining_requests'],prompt_bytes,remaining_plan['remaining_requests']*args.max_output_tokens)
                from .recovery import recover_finalizations
                recover_finalizations(args.out,recovery_request)
            for version in ("baseline", "candidate"):
                stage = version+'_capture'
                path = snapshot_paths[version]
                if args.resume and (args.out / f'{version}.jsonl').exists() and (args.out / f'{version}.metadata.json').exists():
                    validate_live_capture(suite,suite_path,args.out/f'{version}.jsonl',path,args.out/f'{version}.metadata.json')
                    metadata = json.loads((args.out/f'{version}.metadata.json').read_text(encoding='utf-8'))
                    if metadata['source'] != source or metadata['requested_model'] != models[version] or metadata['max_output_tokens_per_case'] != args.max_output_tokens:
                        raise ValidationError('Resume model or output cap differs')
                    captures[version] = metadata
                    logger.info('Reused verified complete capture version=%s cases=%d; no new calls for this version',version,len(suite.cases))
                    continue
                capture = capture_ollama
                capture_args = (suite, models[version], args.max_output_tokens, instructions[version],
                                args.out / f"{version}.jsonl", args.out / f"{version}.metadata.json",
                                sha256_file(suite_path), sha256_file(path))
                captures[version] = capture(*capture_args,control=control,version=version,experiment_models=models,
                                            local_config=local_config,slot=args.provider)
            baseline_ids = {item["response_id"] for item in captures["baseline"]["observations"]}
            candidate_ids = {item["response_id"] for item in captures["candidate"]["observations"]}
            control.check_cancelled()
            if baseline_ids & candidate_ids:
                raise ValidationError("provider reused a response ID across baseline and candidate")
        except (ValidationError, OSError, UnicodeError, ValueError, DatabaseError) as exc:
            logger.error("Live run error: %s", exc)
            error_message = 'Capture or validation failed; inspect the local run log.'
            if attempt_started or stage!='preflight':
                from .provider_errors import write_failure
                try:
                    facts = write_failure(args.out/'failure.json',exc,args.provider,stage)
                    error_message = facts['message']
                except (OSError,ValueError):
                    logger.error('Could not save execution failure facts')
            if store and attempt_started:
                try:
                    store.finish_attempt(args.out.name, "error", error_message,claim_token=token)
                except DatabaseError as db_exc:
                    logger.error("Could not record failed attempt: %s", db_exc)
            return 2
        logger.info("Provider captures complete provider=%s observed_responses=%d unique_response_ids=%d resumed=%s",
                    args.provider, 2 * len(suite.cases), len(baseline_ids | candidate_ids),args.resume)
        comparison_args = argparse.Namespace(
            provider=args.provider, suite=suite_path, baseline=args.out / "baseline.jsonl", candidate=args.out / "candidate.jsonl",
            baseline_metadata=args.out / "baseline.metadata.json",
            candidate_metadata=args.out / "candidate.metadata.json",
            baseline_instructions=snapshot_paths["baseline"],
            candidate_instructions=snapshot_paths["candidate"],
            config=config_snapshot, out=args.out / "comparison",
            execution=dict(resumed=args.resume,requests_this_execution=len(control.data["requests"])-reservations_before,responses_reused=reused_responses,request_allowance=control.snapshot()))
        code = _compare_capture(comparison_args, fresh_live_run=True)
        if store:
            try:
                if code in (0, 1):
                    store.import_run(args.out)
                store.finish_attempt(args.out.name, {0: "passed", 1: "gate_failed"}.get(code, "error"),
                                     "Comparison failed; inspect the local run log." if code == 2 else None,claim_token=token)
            except (DatabaseError, ValidationError, OSError) as exc:
                logger.error("Database persistence failed; real files retained for db import-runs: %s", exc)
                try:
                    store.finish_attempt(args.out.name, "error", "Persistence failed; import retained real files after repair.",claim_token=token)
                except DatabaseError:
                    logger.error("Database attempt status could not be updated")
                return 2
        return code

    if args.command == "ragtruth-study":
        try:
            corpus = load_corpus(args.manifest, args.dataset_dir)
            started = time.perf_counter()
            scorer = None
            if args.evaluator == "nli":
                if args.model_dir is None:
                    raise ValidationError("--model-dir is required for the NLI evaluator")
                from .nli import NliScorer
                scorer = NliScorer(args.model_dir)
                score_fn = scorer.score
                evaluator = {"name": "deberta_v3_small_onnx_entailment", "version": "1",
                             "model_repository": "https://huggingface.co/cross-encoder/nli-deberta-v3-small",
                             "model_revision": "fa2804872c3b4bd748f38c0185cc85775361e735",
                             "software": {"python": platform.python_version(),
                                          "onnxruntime": version("onnxruntime"),
                                          "transformers": version("transformers"),
                                          "numpy": version("numpy")}}
            else:
                score_fn = lexical_support
                evaluator = {"name": "lexical_min_sentence_passage_overlap", "version": "1",
                             "software": {"python": platform.python_version()}}
            train_sources = args.train_sources if args.train_sources is not None else (150 if scorer else None)
            metrics, rows = run_study(corpus, score_fn, evaluator, args.baseline_model, args.candidate_model,
                                      max_train_sources=train_sources, max_test_sources=args.test_sources)
            metrics["evaluator"]["runtime_seconds"] = round(time.perf_counter() - started, 3)
            if scorer is not None:
                metrics["evaluator"].update(scorer.statistics())
            write_study(args.out, metrics, rows)
        except (ValidationError, OSError, UnicodeError, ValueError) as exc:
            logger.error("RAGTruth study error: %s", exc)
            logger.debug("RAGTruth study traceback", exc_info=True)
            return 2
        agreement = metrics["agreement"]["test"]
        gate = metrics["paired_human_labels"]["gate"]
        logger.info("RAGTruth study complete evaluator=%s test_f1=%.3f oracle_gate=%s",
                    args.evaluator, agreement["f1"], "PASS" if gate["passed"] else "FAIL")
        print(f"RAGTruth QA held-out F1={agreement['f1']:.3f}; paired human-label oracle gate={'PASS' if gate['passed'] else 'FAIL'}; report: {args.out / 'experiment_summary.md'}")
        return 0 if gate["passed"] else 1

    return _compare_capture(args, fresh_live_run=False)
