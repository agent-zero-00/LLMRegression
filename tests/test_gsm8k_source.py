"""Verify the pinned public source without invented provider responses."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from llmregression.data import load_suite, sha256_file
from llmregression.gsm8k import build_suite


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "data" / "gsm8k_manifest.json"
DATASET = ROOT / "data" / "external" / "GSM8K" / "test.jsonl"


class Gsm8kSourceTests(unittest.TestCase):
    def test_easy_frontend_preset_uses_genuine_short_multistep_source_rows(self) -> None:
        script=(ROOT/'llmregression/dashboard_assets/dashboard.js').read_text(encoding='utf-8')
        match=re.search(r'EASY_CASE_PRESET = Object.freeze\(\{count:(\d+),seed:\x27([^\x27]+)\x27\}\)',script)
        self.assertIsNotNone(match, 'The frontend must declare its reproducible count/seed configuration')
        count,seed=int(match.group(1)),match.group(2)
        self.assertEqual(count,5)
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temporary:
            suite=build_suite(MANIFEST,DATASET,count,seed,Path(temporary)/'suite.json')
            rows=[json.loads(line) for line in DATASET.read_text(encoding='utf-8').splitlines()]
            for case,index in zip(suite.cases,suite.source['row_indices']):
                row=rows[index]
                self.assertEqual(case.input,row['question'])
                self.assertIn(len(re.findall(r'<<[^<>]+>>',row['answer'])),(2,3))
                self.assertGreaterEqual(len(row['question'].split()),25)
                self.assertLessEqual(len(row['question'].split()),65)
                self.assertLessEqual(len(row['question'].encode('utf-8')),450)

    def test_source_integrity_and_generated_labels(self) -> None:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        work = ROOT / "work"
        work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as temporary:
            path = Path(temporary) / "suite.json"
            suite = build_suite(MANIFEST, DATASET, 8, "source-test", path)
            self.assertEqual(sha256_file(DATASET), manifest["sha256"])
            self.assertEqual(len(DATASET.read_text(encoding="utf-8").splitlines()), manifest["row_count"])
            self.assertEqual(len(suite.cases), 8)
            self.assertEqual(suite.source["sha256"], manifest["sha256"])
            self.assertEqual(suite.source["row_indices"], sorted(suite.source["row_indices"]))
            self.assertEqual(load_suite(path), suite)
            second = Path(temporary) / "second.json"
            build_suite(MANIFEST, DATASET, 8, "source-test", second)
            self.assertEqual(path.read_bytes(), second.read_bytes())


if __name__ == "__main__":
    unittest.main()
