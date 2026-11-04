"""Optional local ONNX NLI score for grounded QA responses."""

from __future__ import annotations

import json
from pathlib import Path

from .data import ValidationError, sha256_file
from .ragtruth import Response, Source, claims, content_tokens
from .logging_utils import get_logger


logger = get_logger(__name__)


class NliScorer:
    """Minimum claim support using the best of two lexically shortlisted passages."""

    def __init__(self, model_dir: Path) -> None:
        logger.info("Loading local NLI model directory=%s", model_dir)
        try:
            import numpy as np
            import onnxruntime as ort
            from transformers import AutoTokenizer
        except ImportError as exc:
            raise ValidationError("NLI dependencies missing; install requirements-semantic.txt") from exc
        self.np = np
        config_path = model_dir / "config.json"
        model_path = model_dir / "onnx" / "model_quint8_avx2.onnx"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        labels = config.get("id2label", {})
        if {str(index): labels.get(str(index), "").lower() for index in range(3)} != {
            "0": "contradiction", "1": "entailment", "2": "neutral"
        }:
            raise ValidationError("NLI model label mapping differs from the verified model card")
        self.tokenizer = AutoTokenizer.from_pretrained(str(model_dir), local_files_only=True, use_fast=True)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.session = ort.InferenceSession(str(model_path), sess_options=options, providers=["CPUExecutionProvider"])
        self.input_names = {value.name for value in self.session.get_inputs()}
        if self.input_names != {"input_ids", "attention_mask"}:
            raise ValidationError(f"unexpected NLI ONNX inputs: {sorted(self.input_names)}")
        self.model_sha256 = sha256_file(model_path)
        self.pair_count = 0
        self.response_count = 0
        self.max_tokens_seen = 0
        logger.info("Loaded NLI ONNX model inputs=%s", sorted(self.input_names))

    def score(self, response: Response, source: Source) -> float:
        claim_texts = claims(response.output)
        passage_tokens = [content_tokens(passage) for passage in source.passages]
        premises: list[str] = []
        hypotheses: list[str] = []
        claim_indices: list[int] = []
        for index, claim in enumerate(claim_texts):
            tokens = content_tokens(claim)
            ranked = sorted(range(len(source.passages)),
                            key=lambda passage_index: (-len(tokens & passage_tokens[passage_index]), passage_index))[:2]
            for passage_index in ranked:
                premises.append(source.passages[passage_index])
                hypotheses.append(claim)
                claim_indices.append(index)
        features = self.tokenizer(premises, hypotheses, padding=True, truncation=False, return_tensors="np")
        sequence_length = int(features["input_ids"].shape[1])
        self.max_tokens_seen = max(self.max_tokens_seen, sequence_length)
        if sequence_length > 512:
            raise ValidationError(f"response {response.id}: premise/claim pair has {sequence_length} tokens; refusing silent truncation")
        logits = self.session.run(None, {name: features[name] for name in self.input_names})[0]
        probabilities = self.np.exp(logits - logits.max(axis=1, keepdims=True))
        probabilities /= probabilities.sum(axis=1, keepdims=True)
        best = [0.0] * len(claim_texts)
        for claim_index, entailment in zip(claim_indices, probabilities[:, 1]):
            best[claim_index] = max(best[claim_index], float(entailment))
        self.pair_count += len(premises)
        self.response_count += 1
        score = min(best)
        logger.debug("Scored NLI response=%s pairs=%d support=%.6f", response.id, len(premises), score)
        if self.response_count % 100 == 0:
            logger.info("NLI progress responses=%d pairs=%d", self.response_count, self.pair_count)
        return score

    def statistics(self) -> dict[str, int | str]:
        logger.info("NLI totals responses=%d pairs=%d max_tokens_seen=%d",
                    self.response_count, self.pair_count, self.max_tokens_seen)
        return {"onnx_sha256": self.model_sha256, "pairs_scored": self.pair_count,
                "responses_scored": self.response_count, "max_tokens_seen": self.max_tokens_seen,
                "max_tokens_allowed": 512, "passages_per_claim": 2}
