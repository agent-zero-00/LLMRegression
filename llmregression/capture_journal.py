"""Durable checkpoints of real provider responses with frozen request identity."""
from __future__ import annotations
import hashlib
import json
import math
import uuid
import statistics
from datetime import datetime, timezone
from pathlib import Path
from .data import ValidationError, strict_json_loads
from .io_utils import atomic_text
from .logging_utils import get_logger
from .provenance import validate_usage

logger = get_logger(__name__)


class CaptureJournal:
    def __init__(self, out: Path, suite, identity: dict):
        self.path = out.with_suffix('.journal.json')
        self.suite, self.identity = suite, identity
        self.records = []
        if self.path.exists():
            data = strict_json_loads(self.path.read_text(encoding='utf-8'), 'capture journal')
            if not isinstance(data,dict):
                raise ValidationError('Checkpoint must be an object')
            if data.get('identity') != identity:
                raise ValidationError('Checkpoint request identity differs; resume cannot change inputs')
            self.records = data.get('records')
            if not isinstance(self.records,list) or len(self.records)>len(suite.cases):
                raise ValidationError('Invalid checkpoint records')
            ids = set()
            for case,record in zip(suite.cases,self.records):
                if not isinstance(record,dict) or not isinstance(record.get('row'),dict) or not isinstance(record.get('observation'),dict):
                    raise ValidationError('Checkpoint row/observation must be objects')
                row,obs = record['row'],record['observation']
                if row.get('case_id') != case.id or obs.get('case_id') != case.id:
                    raise ValidationError('Checkpoint cases differ from frozen suite order')
                if not isinstance(row.get('output'),str) or not row['output'].strip():
                    raise ValidationError('Checkpoint output is empty')
                if obs.get('returned_model') != identity['model'] or not isinstance(obs.get('response_id'),str) or not obs['response_id'] or obs['response_id'] in ids:
                    raise ValidationError('Checkpoint model or response identity is invalid')
                latency = obs.get('latency_ms')
                if isinstance(latency,bool) or not isinstance(latency,(int,float)) or not math.isfinite(latency) or latency<0:
                    raise ValidationError('Checkpoint latency is invalid')
                if not isinstance(obs.get('usage'),dict):
                    raise ValidationError('Checkpoint usage must be an object')
                validate_usage(obs['usage'],identity['source'])
                if record.get('sha256') != self.digest(row,obs):
                    raise ValidationError('Checkpoint checksum differs')
                ids.add(obs['response_id'])
            logger.info('Resuming capture checkpoint=%s completed=%d',self.path,len(self.records))

    @staticmethod
    def digest(row,observation):
        return hashlib.sha256(json.dumps([row,observation],sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()

    def raw(self, case_id, payload):
        # Save the actual response even if finish/model/usage validation then fails.
        raw = self.path.parent / f'{self.path.stem}.raw' / f'{case_id}_{uuid.uuid4().hex}.json'
        atomic_text(raw,json.dumps(dict(case_id=case_id,payload=payload),ensure_ascii=False,indent=2)+'\n')

    def append(self,row,observation):
        validate_usage(observation['usage'],self.identity['source'])
        self.records.append(dict(row=row,observation=observation,sha256=self.digest(row,observation)))
        atomic_text(self.path,json.dumps(dict(identity=self.identity,records=self.records),ensure_ascii=False,indent=2)+'\n')
        logger.info('Checkpoint saved path=%s completed=%d',self.path,len(self.records))

    @property
    def commit_path(self):
        return self.path.with_suffix('.commit.json')

    def prepare_finalization(self, metadata: dict):
        """Commit both projections in one durable record before writing either file."""
        if len(self.records) != len(self.suite.cases):
            raise ValidationError('Cannot finalize an incomplete capture')
        text = ''.join(json.dumps(r['row'],ensure_ascii=False)+'\n' for r in self.records)
        if metadata.get('response_sha256') != hashlib.sha256(text.encode()).hexdigest() or metadata.get('observations') != [r['observation'] for r in self.records]:
            raise ValidationError('Capture projections differ from the complete journal')
        payload = dict(identity=self.identity, response_text=text, metadata=metadata)
        encoded = json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False)
        atomic_text(self.commit_path,json.dumps(dict(payload=payload,sha256=hashlib.sha256(encoded.encode()).hexdigest()),ensure_ascii=False,indent=2)+'\n')

    def restore_finalization(self, out: Path, metadata_out: Path):
        saved = strict_json_loads(self.commit_path.read_text(encoding='utf-8'),'capture commit')
        if not isinstance(saved,dict): raise ValidationError('Capture commit must be an object')
        payload = saved.get('payload')
        encoded = json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False)
        if saved.get('sha256') != hashlib.sha256(encoded.encode()).hexdigest() or not isinstance(payload,dict) or payload.get('identity') != self.identity:
            raise ValidationError('Capture commit identity/checksum is invalid')
        expected = ''.join(json.dumps(r['row'],ensure_ascii=False)+'\n' for r in self.records)
        if len(self.records) != len(self.suite.cases) or payload.get('response_text') != expected or payload.get('metadata',{}).get('observations') != [r['observation'] for r in self.records]:
            raise ValidationError('Capture commit does not match its complete journal')
        metadata_text = json.dumps(payload['metadata'],indent=2,sort_keys=True)+'\n'
        for path,text in ((out,expected),(metadata_out,metadata_text)):
            if path.exists() and path.read_bytes() != text.encode('utf-8'):
                raise ValidationError('Existing capture differs from committed evidence; preserve it for inspection')
            if not path.exists():
                atomic_text(path,text)
        logger.info('Capture commit projected response=%s metadata=%s',out,metadata_out)
        return payload['metadata']

    def finalize(self, out: Path, metadata_out: Path, metadata: dict):
        self.prepare_finalization(metadata)
        return self.restore_finalization(out,metadata_out)

    def recover_legacy_finalization(self, out: Path, metadata_out: Path):
        """Recover only complete genuine journals; unknown old capture time stays explicit."""
        if self.commit_path.exists():
            return self.restore_finalization(out,metadata_out)
        if len(self.records) != len(self.suite.cases):
            raise ValidationError('Incomplete journal cannot repair a partial finalization')
        rows = [r['row'] for r in self.records]
        observations = [r['observation'] for r in self.records]
        text = ''.join(json.dumps(row,ensure_ascii=False)+'\n' for row in rows)
        if metadata_out.exists():
            metadata = strict_json_loads(metadata_out.read_text(encoding='utf-8'),'legacy capture metadata')
        else:
            latencies=sorted(o['latency_ms'] for o in observations)
            metadata=dict(source=self.identity['source'],requested_model=self.identity['model'],
                captured_at_utc=datetime.now(timezone.utc).isoformat(),capture_time_basis='complete_journal_recovery; original finalization time unknown',
                suite_id=self.suite.suite_id,suite_version=self.suite.version,
                suite_sha256=self.identity['suite_sha256'],instructions_sha256=self.identity['instructions_sha256'],
                max_output_tokens_per_case=self.identity['max_output_tokens'],case_count=len(rows),
                latency_ms_median=statistics.median(latencies),latency_ms_p95_nearest_rank=latencies[max(0,math.ceil(.95*len(latencies))-1)],
                total_input_tokens=sum(o['usage']['prompt_tokens'] for o in observations),
                total_output_tokens=sum(o['usage']['completion_tokens'] for o in observations),observations=observations,
                response_sha256=hashlib.sha256(text.encode()).hexdigest())
            if 'ollama' in self.identity:
                metadata.update(ollama=self.identity['ollama'],provider_slot=self.identity['ollama']['slot'],response_id_kind='client_sha256_of_native_response')
            if 'reasoning_effort' in self.identity:
                metadata['reasoning_effort']=self.identity['reasoning_effort']
        self.prepare_finalization(metadata)
        return self.restore_finalization(out,metadata_out)
