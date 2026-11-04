// Compare browser's pure arithmetic with independent Python calculations on real captures.
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const source = fs.readFileSync('llmregression/dashboard_assets/dashboard.js','utf8');
const pure = source.split('// BEGIN PURE PROVIDER STATISTICS')[1].split('// END PURE PROVIDER STATISTICS')[0].split('\n').slice(1).join('\n');
const calculations = vm.runInNewContext(pure + '\n({commonCohorts,wilson95,pairedOutcomes})');
const data = JSON.parse(fs.readFileSync('work/ollama_statistics_evidence.json','utf8'));
const matched = calculations.commonCohorts(data.state.runs,'matched');
assert.deepEqual(Array.from(matched.runs,r=>r.id).sort(),data.reference.ids);
for(const [i,item] of [data.a,data.b].entries()) {
  const interval = calculations.wilson95(item.summary.candidate_passed,item.summary.case_count);
  interval.forEach((v,j)=>assert.ok(Math.abs(v-data.reference.intervals[i][j])<1e-12));
}
const paired = calculations.pairedOutcomes(data.a,data.b);
assert.ok(Math.abs(paired.p-data.reference.p)<1e-12);
assert.equal(paired.modelAOnly,data.reference.g_only);
assert.equal(paired.modelBOnly,data.reference.o_only);
const capUnknown = data.state.runs.map(({max_output_tokens,...run})=>run);
assert.equal(calculations.commonCohorts(capUnknown,'matched').runs.length,0);
assert.equal(calculations.commonCohorts(data.state.runs,'all').runs.length,data.state.runs.length);
// Explicit contract-mismatch mutation of genuine metadata, never new model evidence.
const changedContract = data.state.runs.map(run => ({...run,
  generation_contract_sha256: run.provider === 'ollama_b' ? `${run.generation_contract_sha256 || 'legacy'}-changed` : run.generation_contract_sha256}));
assert.equal(calculations.commonCohorts(changedContract,'matched').runs.length,0);
console.log('PROVIDER_STATISTICS_OK matched_ids=true equal_case_coverage=true intervals=true exact_p='+paired.p+' missing_cap_excluded=true');
