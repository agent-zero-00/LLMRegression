"use strict";
(() => {
  const page=document.body.dataset.page,concern=document.body.dataset.concern || '';
  if(!['evaluations','qa'].includes(page))return;
  const bridge=window.dashboardBridge, api=bridge.request, byId=id=>document.getElementById(id);
  const el=(tag,text='',cls='')=>{const n=document.createElement(tag);n.textContent=String(text);if(cls)n.className=cls;return n;};
  let busy=false,pendingRefresh=false,submitting=false,report=null,filterPage=0,lastSignature='';
  function table(rows) {
    const t=el('table'),b=document.createElement('tbody');
    for(const [label,value] of rows){const tr=document.createElement('tr');tr.append(el('th',label),el('td',value ?? 'Unavailable'));b.append(tr);}t.append(b);return t;
  }
  function metric(label,value){const n=el('div','','assurance-metric');n.append(el('span',label),el('strong',value));return n;}
  async function evaluation(state){
    const p=await api('/api/evaluations'),runs=state?.runs || [];
    if(byId('evaluation-coverage')){if(state)byId('evaluation-coverage').replaceChildren(metric('Completed comparisons',runs.length),metric('Captured case pairs · includes repetitions',runs.reduce((s,r)=>s+r.case_count,0)),metric('Quality gates passed',runs.filter(r=>r.gate_passed).length));
    else byId('evaluation-coverage').replaceChildren(el('p','Loading verified comparison coverage…','empty-state'));}
    if(byId('evaluation-policy'))byId('evaluation-policy').replaceChildren(table([
      ['Active evaluator',p.active_method],['LLM judge in release gate',p.live_llm_judge?'Enabled':'Not used in the active gate'],['Optional local LLM judge',p.llm_judge_available?'Available on the separate LLM Judge page':'Unavailable'],['Maximum newly failed questions',p.gate.max_new_failures],['Maximum pass-rate drop',`${p.gate.max_pass_rate_drop*100} percentage points`],['Minimum candidate rule-pass rate',`${p.gate.min_candidate_pass_rate*100}%`],['Available declared assertions',p.supported_assertions.join(', ')],['JSON Schema',`Draft ${p.schema_draft}; remote retrieval disabled`],['Schema format annotations',p.schema_formats],['Evaluator identity',p.evaluator.id]]));
    if(byId('evaluation-lineage'))byId('evaluation-lineage').replaceChildren(table([
      ['Dataset / split',`${p.dataset.dataset} / ${p.dataset.split}`],['Original source rows',p.dataset.row_count],['Source revision',p.dataset.revision],['Pinned source SHA256',p.dataset.sha256],['Licence metadata',p.dataset.license],['Configured lineage checks','Original question/label/index, seeded selection, input hashes, native model digest, raw response ID and usage'],['Inspect measured evidence','Compare: actual captures/provenance. History: original saved comparisons.']]));
    renderConcern(p,state);
    const target=byId('evaluation-alignment'),s=p.semantic;if(!target)return;target.replaceChildren(el('p',p.evidence_note));
    if(!s){target.append(el('p','No reconciled human-label report is available. No agreement score is assumed.','empty-state'));return;}
    const pct=n=>typeof n==='number'?`${(n*100).toFixed(1)}%`:'Unavailable',interval=s.source_cluster_uncertainty?.cohen_kappa_95;
    target.append(table([
      ['Evidence scope',s.evidence_scope],['Evaluator',s.evaluator_name],['Human-label reconciliation',s.human_label_reconciliation_verified?'Verified against the pinned corpus':'Not established'],['Held-out labelled responses',s.heldout_response_count],['Source clusters',s.source_cluster_uncertainty?.source_clusters],["Cohen’s kappa",typeof s.agreement?.cohen_kappa==='number'?s.agreement.cohen_kappa.toFixed(4):s.agreement?.kappa_status || 'Unavailable'],['Kappa cluster-bootstrap 95% interval',interval?interval.map(n=>n.toFixed(4)).join(' to '):'Unavailable'],['Observed agreement',pct(s.agreement?.observed_agreement)],['Hallucination precision',pct(s.precision)],['False-positive rate',pct(s.false_positive_rate)],['Semantic release gate',s.release_gate_enabled?'Enabled':'Disabled'],['Production-domain validation',s.production_domain_validated?'Established':'Not established']]));
    target.append(el('p',s.reason,'warning-state'));
  }

  function dataTable(headers,rows){
    const t=el('table'),head=document.createElement('thead'),hr=document.createElement('tr'),body=document.createElement('tbody');
    headers.forEach(text=>hr.append(el('th',text)));head.append(hr);
    rows.forEach(values=>{const tr=document.createElement('tr');values.forEach(value=>{const td=document.createElement('td');if(value instanceof Node)td.append(value);else td.textContent=String(value ?? 'Unavailable');tr.append(td);});body.append(tr);});t.append(head,body);const wrap=el('div','','table-scroll');wrap.append(t);return wrap;
  }
  function runLink(run){const a=el('a',run.id,'text-link');a.href='/compare?'+new URLSearchParams({[run.provider]:run.id})+'#comparison-results';return a;}
  function renderConcern(p,state){
    const runs=[...(state?.runs || [])].sort((a,b)=>Date.parse(b.captured_at_utc)-Date.parse(a.captured_at_utc));
    const rules=byId('evaluation-rules');if(rules)rules.replaceChildren(table([
      ['New-run assertion','final_numeric_equals_v1: worked solution followed by one terminal Final answer: <number>, or a numeric-only answer; equality to the pinned label'],
      ['Historical assertion','numeric_equals: strict numeric-only grammar. Existing frozen suites retain this rule.'],
      ['Available declared assertions',p.supported_assertions.join(', ')],['JSON Schema validator',`Draft ${p.schema_draft}; external references disabled; formats are annotations`],
      ['Malformed JSON','Duplicate keys, NaN/Infinity, trailing prose and incomplete objects are rejected'],['Invalid schema','Configuration error; never silently treated as an answer pass'],
      ['Correctness versus format','A format failure does not automatically establish numeric correctness. Inspect the original answer.'],['Automated evidence','Functional QA: genuine native JSON, schema types and parser mutations. Security QA: remote references and instructions-as-data.']]));
    const regression=byId('evaluation-regression');if(regression){regression.replaceChildren();if(!state)regression.append(el('p','Loading verified evaluations…'));else if(!runs.length)regression.append(el('p','No completed evaluations yet. Run a genuine comparison from Compare.','empty-state'));else regression.append(dataTable(['Slot / model','Baseline passed','Candidate passed','New failures','Gate','Evidence'],runs.slice(0,20).map(r=>[`${r.provider} · ${r.model}`,`${r.baseline_passed}/${r.case_count}`,`${r.candidate_passed}/${r.case_count}`,r.new_failures.length,r.gate_passed?'PASS':'FAIL',runLink(r)])));}
    const comparative=byId('evaluation-comparative');if(comparative){comparative.replaceChildren();if(!state){comparative.append(el('p','Loading matched evidence…'));return;}
      const key=r=>JSON.stringify([r.alignment,r.max_output_tokens,r.comparison_kind || 'prompt_change',r.generation_contract_sha256 ?? null]);let pair=null;
      for(const a of runs.filter(r=>r.provider==='ollama_a')){const b=runs.find(r=>r.provider==='ollama_b' && key(a)===key(r));if(b){pair=[a,b];break;}}
      if(!pair)comparative.append(el('p','No completed matched A/B cohort exists. Unequal settings are not compared as equivalent evidence.','empty-state'));
      else {const [a,b]=pair;comparative.append(el('p',`${a.case_count} shared question${a.case_count===1?'':'s'} · seed ${a.seed} · output cap ${a.max_output_tokens}. Latest matched cohort; model ranking is not established.`),dataTable(['Measure','Model A','Model B'],[
        ['Baseline model',a.baseline_model,b.baseline_model],['Candidate model',a.candidate_model,b.candidate_model],['Baseline passed',`${a.baseline_passed}/${a.case_count}`,`${b.baseline_passed}/${b.case_count}`],['Candidate passed',`${a.candidate_passed}/${a.case_count}`,`${b.candidate_passed}/${b.case_count}`],['Gate',a.gate_passed?'PASS':'FAIL',b.gate_passed?'PASS':'FAIL'],['Candidate median wall latency',`${Math.round(a.candidate_latency_median_ms)} ms`,`${Math.round(b.candidate_latency_median_ms)} ms`],['Reported tokens',a.total_tokens,b.total_tokens],['Original evidence',runLink(a),runLink(b)]]),el('p','Open Detailed comparison & uncertainty on Compare for paired intervals. Serial execution and cold loading affect wall latency; this is descriptive workflow evidence.'));}}
    const provenance=byId('evaluation-provenance');if(provenance){provenance.replaceChildren();if(!state)provenance.append(el('p','Loading native evidence…'));else for(const slot of ['ollama_a','ollama_b']){const r=runs.find(row=>row.provider===slot);const block=el('div','','assurance-integration');block.append(el('h3',slot==='ollama_a'?'Model A':'Model B'));if(!r)block.append(el('p','No completed native evidence for this slot.'));else block.append(table([['Model',r.model],['Baseline digest',r.local_runtime?.baseline?.model_digest],['Candidate digest',r.local_runtime?.candidate?.model_digest],['Identity kind',r.response_id_kind],['Cases',r.case_count],['Captured',new Date(r.captured_at_utc).toLocaleString()],['Inputs snapshotted',r.inputs_snapshotted?'Yes':'No'],['Current evaluation matches saved metrics',r.report_consistent?'Yes':'Current rescore; original preserved']]),runLink(r));provenance.append(block);}}
  }

  function checks(){
    const target=byId('qa-checks');if(!target)return;target.replaceChildren();
    const q=byId('qa-search').value.toLowerCase(),status=byId('qa-status').value;
    const rows=(report?.checks || []).filter(r=>(!concern || r.concerns?.includes(concern))).filter(r=>(!q||r.id.toLowerCase().includes(q))&&(!status||r.status===status));
    const pages=Math.max(1,Math.ceil(rows.length/12));filterPage=Math.min(filterPage,pages-1);
    for(const r of rows.slice(filterPage*12,filterPage*12+12)){const tr=document.createElement('tr');tr.append(el('td',r.id,'qa-check-id'),el('td',r.status),el('td',r.duration_seconds.toFixed(3)),el('td',r.reason || '—'));target.append(tr);}
    if(!rows.length){const tr=document.createElement('tr'),td=el('td',report?'No checks match these filters.':'Run software checks to create measured evidence.');td.colSpan=4;tr.append(td);target.append(tr);}
    byId('qa-page').textContent=`${rows.length} matching checks · page ${filterPage+1} of ${pages}`;byId('qa-prev').disabled=filterPage===0;byId('qa-next').disabled=filterPage===pages-1;
  }
  async function software(state){
    const d=await api('/api/qa'),j=d.job,canRun=state?.assurance_api_version===1 && !(state?.access?.enabled && !state.access.operator);
    if(byId('qa-run'))byId('qa-run').disabled=!canRun||submitting||j?.status==='running';
    const statusLabel=value=>({passed_with_skips:'Passed with skipped checks',passed:'Passed',failed:'Failed',running:'Running'}[value] || value);
    if(byId('qa-job'))byId('qa-job').textContent=d.error || (!state?'Checking dashboard and QA capabilities…':!canRun?(state?.access?.enabled && !state.access.operator?'Public visitors can inspect reports. Operator sign-in is required to run software checks.':'Restart the backend to load software QA controls.'):j?.status==='running'?'Software checks are running. No model generation or database mutation profile is enabled.':j?`Latest software check: ${statusLabel(j.status)}${j.error?` · ${j.error}`:''}`:'Ready. Checks run only when requested.');
    const integration=byId('qa-integration');if(integration){const expanded=new Set([...integration.querySelectorAll('details[open][data-report]')].map(n=>n.dataset.report));integration.replaceChildren();
    for(const r of d.integration_reports || []){const block=el('details','','assurance-integration');block.dataset.report=r.file;block.open=expanded.has(r.file);block.append(el('summary',`${r.source_current?'Current app version':'Earlier app version'} · ${r.error?'Report unavailable':statusLabel(r.status)}${r.finished_at_utc?' · '+new Date(r.finished_at_utc).toLocaleString():''}`),el('p',r.file,'qa-scope-help'));if(r.error){block.append(el('p',r.error,'error-state'));}else{block.append(el('p',`${r.status} · ${r.tests_run} tests in complete run · ${concern || 'all concerns'} counts below · ${new Date(r.finished_at_utc).toLocaleString()}`),table(Object.entries(Object.fromEntries(['passed','failed','error','skipped'].map(status=>[status,r.checks.filter(check=>(!concern || check.concerns?.includes(concern)) && check.status===status).length])))),el('p',r.source_current?'Matches current checked source.':'Stale integration report: source changed.',r.source_current?'notice':'warning-state'),el('p',`Enabled suites: ${Object.entries(r.enabled_integration_suites).filter(([,on])=>on).map(([name])=>name).join(', ') || 'None'}`));}integration.append(block);}
    if(!integration.children.length)integration.append(el('p','No verified isolated integration report is available. Run the documented CLI profile to measure it.','empty-state'));
    }
    const signature=JSON.stringify([d.report,d.error]);if(signature===lastSignature)return;lastSignature=signature;report=d.report;filterPage=0;
    const t=byId('qa-summary');t.replaceChildren();
    if(!report){t.append(el('p',d.error || 'No verified software QA report exists yet.','empty-state'));checks();return;}
    const rows=report.checks.filter(r=>!concern || r.concerns?.includes(concern));const counts=Object.fromEntries(['passed','failed','error','skipped'].map(k=>[k,rows.filter(r=>r.status===k).length]));
    const metrics=el('div','','assurance-metrics');for(const key of ['passed','failed','error','skipped'])metrics.append(metric(key,counts[key]));
    const technical=el('details','','qa-report-details');technical.append(el('summary','Report details · source identity and test scope'),table([['Finished',new Date(report.finished_at_utc).toLocaleString()],['Source snapshot SHA256',report.source_snapshot.sha256],['Mocking used',report.mocking_used?'Yes':'No'],['Model requests',report.model_requests],['Integration scope',report.integration_scope]]));
    t.append(el('p',`${statusLabel(report.status)} · ${rows.length} checks in ${concern || 'all areas'} · ${report.tests_run} tests in the full run`),metrics,el('p',report.source_current?'Report matches the current checked source snapshot.':'Stale report: source changed. Run fresh software checks.',report.source_current?'notice':'warning-state'),el('p','Passed = completed successfully. Failed or error = needs attention. Skipped = not run. The individual check tables list the reasons.','qa-scope-help'),technical);checks();
  }
  async function refresh(state){
    if(busy){pendingRefresh=true;return;}busy=true;
    try{if(page==='evaluations')await evaluation(state);else await software(state);}
    catch(error){(byId('qa-job') || byId('qa-summary') || byId('evaluation-policy') || document.querySelector('main .surface div')).textContent=`Could not load verified evidence: ${error.message}`;if(byId('qa-run'))byId('qa-run').disabled=true;}
    finally{busy=false;if(pendingRefresh){pendingRefresh=false;refresh(bridge.getState());}}
  }
  if(page==='qa' && byId('qa-run')){
    byId('qa-run').addEventListener('click',async()=>{if(submitting)return;submitting=true;byId('qa-run').disabled=true;try{await api('/api/qa',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refresh(bridge.getState());}catch(error){byId('qa-job').textContent=`Software checks could not start: ${error.message}`;}finally{submitting=false;}});
  }
  if(page==='qa' && byId('qa-checks')){
    for(const id of ['qa-search','qa-status'])byId(id).addEventListener('input',()=>{filterPage=0;checks();});
    byId('qa-prev').addEventListener('click',()=>{filterPage--;checks();});byId('qa-next').addEventListener('click',()=>{filterPage++;checks();});
  }
  window.assurancePage={render:refresh};refresh(bridge.getState());
})();
