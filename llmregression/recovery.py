"""Verify every frozen input and saved response before authorizing resumed calls."""
from pathlib import Path
from .capture_journal import CaptureJournal
from .data import ValidationError, load_gate_config, load_responses, load_suite, sha256_file, strict_json_loads
from .logging_utils import get_logger
from .provenance import validate_live_capture

logger = get_logger(__name__)
SOURCES = {'gemini':'google_gemini_generate_content','openrouter':'openrouter_chat_completions',
           'openai':'openai_responses_api','ollama_a':'ollama_native_chat','ollama_b':'ollama_native_chat'}


def resume_plan(path: Path, request: dict) -> dict:
    suite_path = path/'suite.json'
    suite = load_suite(suite_path)
    if len(suite.cases) != request['case_count'] or not suite.source or suite.source['selection_seed'] != request['selection_seed']:
        raise ValidationError('Recovery requires the original case count and source selection')
    load_gate_config(path/'run_config/gate.json')
    completed = {}
    for version in ('baseline','candidate'):
        instructions = path/f'run_config/{version}_instructions.txt'
        if not instructions.read_text(encoding='utf-8').strip():
            raise ValidationError('Recovery requires nonempty frozen instructions')
        model = request.get(version+'_model') or request['model']
        identity = dict(source=SOURCES[request['provider']],model=model,
                        max_output_tokens=request['max_output_tokens'],suite_sha256=sha256_file(suite_path),
                        instructions_sha256=sha256_file(instructions))
        if request['provider'].startswith('ollama_'):
            from .ollama_local import journal_identity
            identity['ollama']=journal_identity(request['ollama'],identity['model'],request['provider'])
        if request['provider']=='openai':
            identity['reasoning_effort'] = request['reasoning_effort']
        if request.get('openrouter_reasoning','default')!='default': identity['reasoning_mode']=request['openrouter_reasoning']
        out,meta = path/f'{version}.jsonl',path/f'{version}.metadata.json'
        journal = CaptureJournal(out,suite,identity)
        if out.exists() != meta.exists():
            if len(journal.records) != len(suite.cases):
                raise ValidationError('Capture finalization is incomplete and journal is not complete')
            completed[version] = len(suite.cases)
            continue
        if out.exists():
            validate_live_capture(suite,suite_path,out,instructions,meta)
            load_responses(out,suite)
            metadata = strict_json_loads(meta.read_text(encoding='utf-8'),'recovery metadata')
            if metadata['source'] != identity['source'] or metadata['requested_model'] != identity['model'] or metadata['max_output_tokens_per_case'] != identity['max_output_tokens']:
                raise ValidationError('Recovery provider, model or token cap differs')
            if request['provider'].startswith('ollama_') and metadata.get('ollama')!=identity['ollama']:
                raise ValidationError('Recovery local model/runtime/config differs')
            if request['provider']=='openai' and metadata.get('reasoning_effort') != identity['reasoning_effort']:
                raise ValidationError('Recovery reasoning settings differ')
            completed[version] = len(suite.cases)
        else:
            completed[version] = len(journal.records)
    remaining = 2*len(suite.cases)-sum(completed.values())
    logger.info('Verified recovery path=%s saved_responses=%d remaining_requests=%d',path,sum(completed.values()),remaining)
    return dict(completed=completed,remaining_requests=remaining,total_responses=2*len(suite.cases),
                uses_frozen_inputs=True)


def recover_finalizations(path: Path, request: dict):
    """Repair projections under an owned execution claim; dashboard planning stays read-only."""
    suite=load_suite(path/'suite.json')
    for version in ('baseline','candidate'):
        out,meta=path/f'{version}.jsonl',path/f'{version}.metadata.json'
        identity=dict(source=SOURCES[request['provider']],model=request.get(version+'_model') or request['model'],
                      max_output_tokens=request['max_output_tokens'],suite_sha256=sha256_file(path/'suite.json'),
                      instructions_sha256=sha256_file(path/f'run_config/{version}_instructions.txt'))
        if request['provider'].startswith('ollama_'):
            from .ollama_local import journal_identity
            identity['ollama']=journal_identity(request['ollama'],identity['model'],request['provider'])
        if request['provider']=='openai': identity['reasoning_effort']=request['reasoning_effort']
        if request.get('openrouter_reasoning','default')!='default': identity['reasoning_mode']=request['openrouter_reasoning']
        journal=CaptureJournal(out,suite,identity)
        if len(journal.records)==len(suite.cases) and (not out.exists() or not meta.exists()):
            journal.recover_legacy_finalization(out,meta)
