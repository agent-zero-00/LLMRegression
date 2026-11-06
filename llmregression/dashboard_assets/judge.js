"use strict";
(() => {
  if(document.body.dataset.page!=='judge')return;
  const bridge=window.dashboardBridge,api=bridge.request,$=id=>document.getElementById(id);
  const el=(tag,text='',cls='')=>{const n=document.createElement(tag);n.textContent=String(text);if(cls)n.className=cls;return n;};
  const slots=['ollama_a','ollama_b'];
  const sourceCohortKey=r=>JSON.stringify([r.alignment,r.max_output_tokens,r.comparison_kind || 'prompt_change',r.generation_contract_sha256 ?? null]);
  let connectionOK=false,startError='',refreshError='',busy=false,pendingRefresh=false,submitting=new Set(),state=null,snapshot=null,selected=null,detail=null,detailId=null,pending=null,selectedBatch=null,jobsSignature='',historySignature='';
  function table(headers,rows){const wrap=el('div','','table-scroll'),t=el('table'),head=document.createElement('thead'),hr=el('tr'),body=el('tbody');headers.forEach(v=>hr.append(el('th',v)));head.append(hr);for(const values of rows){const tr=el('tr');values.forEach(v=>{const cell=el('td');if(v instanceof Node)cell.append(v);else cell.textContent=String(v ?? 'Unavailable');tr.append(cell);});body.append(tr);}t.append(head,body);wrap.append(t);return wrap;}
  function metric(label,value){const n=el('div','','assurance-metric');n.append(el('span',label),el('strong',value));return n;}
  function options(target,values,preferred){const signature=JSON.stringify(values);const current=target.value;if(target.dataset.signature!==signature){target.dataset.signature=signature;target.replaceChildren();for(const [value,label] of values){const o=el('option',label);o.value=value;target.append(o);}}if(values.some(v=>v[0]===current))target.value=current;else if(values.some(v=>v[0]===preferred))target.value=preferred;}
  function selectedSources(){try{return JSON.parse($('judge-source').value);}catch{return null;}}
  function activeFor(slot){return snapshot?.jobs.find(j=>j.source_slot===slot && ['preparing','queued','running'].includes(j.status));}
  function form(){
    const pairs=snapshot?.source_pairs || [],roles=state?.model_roles,judgeRole=roles?.models.find(m=>m.role==='judge');
    options($('judge-source'),pairs.map(p=>[JSON.stringify(Object.fromEntries(slots.map(slot=>[slot,p.run_ids[slot]]))),`${p.case_count} shared case${p.case_count===1?'':'s'} · seed ${p.seed} · source cap ${p.source_output_cap} · ${new Date(p.captured_at_utc).toLocaleString()}`]));
    const sources=selectedSources(),sourceRows=slots.map(slot=>state?.runs.find(r=>r.id===sources?.[slot] && r.provider===slot));
    const sourceKinds=sourceRows.every(Boolean)?[...new Set(sourceRows.map(r=>r.answer_protocol || 'numeric_equals'))]:[];
    const selectedProtocol=sourceKinds.length===1?(sourceKinds[0]==='final_numeric_equals_v1'?'gsm8k_pairwise_final_v1 · worked solutions and an explicit final answer':'gsm8k_pairwise_v1 · historical numeric-only answers'):'Unavailable until matching sources are selected';
    if(snapshot)$('judge-protocol').textContent=`Selected source rubric: ${selectedProtocol}.\n\nDefault / historical numeric-only protocol shown below. Each completed review preserves its actual source-specific rubric and protocol.\n${JSON.stringify(snapshot.protocol,null,2)}`;
    const maxCount=sourceRows.every(Boolean)?Math.min(...sourceRows.map(r=>r.case_count)):0;
    const counts=[1,2,4].filter(n=>n<=maxCount);options($('judge-count'),counts.map(n=>[String(n),String(n)]),'1');
    const judgeModels=roles?.models.filter(m=>m.role==='judge') || [];
    options($('judge-model'),judgeModels.map(m=>[m.tag,`${m.tag} · dedicated judge${m.eligible?'':' · unavailable'}`]),roles?.judge_model);
    const eligible=sourceRows.every(source=>source && ['baseline','candidate'].every(v=>roles?.models.some(m=>m.role==='generator' && m.tag===source[v+'_model'] && m.digest===source.local_runtime?.[v]?.model_digest)));
    const active=slots.some(activeFor),locked=active || submitting.size>0;
    const connected=connectionOK && bridge.isConnected() && state?.judge_api_version===3 && snapshot?.judge_api_version===3 && state?.local_runtime?.available;
    const blocked=state?.access?.enabled && !state.access.operator?'Public visitors can inspect judge evidence. Operator sign-in is required to launch judge reviews.':!sources?'No matched completed A/B source pair is available. Save both generators with matching questions and settings on Compare.':sourceRows.every(Boolean) && sourceCohortKey(sourceRows[0])!==sourceCohortKey(sourceRows[1])?'Selected source generation settings differ; select a matching pair.':!judgeRole?.eligible?judgeRole?.reason || 'Dedicated judge unavailable.':!eligible?'Both source generator identities must match the pinned role policy.':'';
    const requests=2*Number($('judge-count').value || 0);
    $('judge-cost').textContent=!snapshot || !sources || !requests?'Checking request estimate for matching saved sources…':`${requests} requests per source · ${2*requests} for both · ${2*requests*Number($('judge-cap').value)} total reserved output tokens · no source regeneration or automatic retry.`;
    $('judge-readiness').textContent=startError || refreshError || (!state || !snapshot?'Checking saved sources and judge eligibility…':!connected?'Dashboard/runtime unavailable or older judge API. Refresh the current backend before submitting.':blocked || 'Submit both reviews asynchronously. One shared inference worker executes requests sequentially; each slot has its own progress, cancellation and outcome. Judge calibration remains pending.');
    for(const id of ['judge-source','judge-model','judge-count','judge-cap'])$(id).disabled=locked || !snapshot || !maxCount;
    for(const slot of slots){const button=$('judge-run-'+slot);button.disabled=!connected || Boolean(blocked) || !counts.length || Boolean(activeFor(slot)) || submitting.has(slot);button.textContent=submitting.has(slot)?'Submitting…':activeFor(slot)?'Review queued / running':`Judge Model ${slot==='ollama_a'?'A':'B'}`;}
    $('judge-run').disabled=!connected || Boolean(blocked) || !counts.length || locked;
  }
  function jobCard(j){
    const card=el('div','',`judge-job ${j.status}`);card.dataset.jobId=j.id;card.dataset.signature=JSON.stringify([j,connectionOK,bridge.isConnected()]);
    card.append(el('strong',`${j.source_slot==='ollama_a'?'Model A':j.source_slot==='ollama_b'?'Model B':'Source'} · ${j.status.toUpperCase()} · ${j.id}`));
    card.append(el('p',`Source: ${j.source_run || 'Preparing source'} · judge: ${j.judge_model || 'Preparing model'}`));
    const status=el('p',j.status==='completed'?`Review completed · ${j.verdict}. Advisory; the numeric gate is independent.`:`${j.completed ?? 0}/${j.total ?? '?'} valid assessments saved · ${j.requests_reserved ?? 0} requests reserved. ${j.status==='queued'?'Waiting for the shared inference worker.':''}`);status.setAttribute('role','status');card.append(status);
    if(j.error)card.append(el('p',`${j.error_category || 'execution_error'} · ${j.error}`));
    if(['error','interrupted','cancelled'].includes(j.status)){
      card.append(el('p','No completed advisory verdict. Saved raw responses and consumed reservations remain evidence.'));
      const inspect=el('button','Inspect saved execution evidence','text-button'),evidence=el('pre');inspect.type='button';evidence.hidden=true;
      inspect.addEventListener('click',async()=>{inspect.disabled=true;try{evidence.textContent=JSON.stringify(await api('/api/judge/attempts/'+encodeURIComponent(j.id)),null,2);evidence.hidden=false;inspect.textContent='Saved evidence loaded';}catch(error){evidence.textContent=error.message;evidence.hidden=false;}finally{inspect.disabled=false;}});card.append(inspect,evidence);
    }
    if(['preparing','queued','running'].includes(j.status)){
      const stop=el('button',j.cancellation_requested?'Stop requested; in-flight completion may finish':'Stop this review after current request','text-button');stop.type='button';stop.disabled=Boolean(state?.access?.enabled && !state.access.operator) || !connectionOK || !bridge.isConnected() || Boolean(j.cancellation_requested);
      stop.addEventListener('click',async()=>{stop.disabled=true;try{await api('/api/judge/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:j.id})});stop.textContent='Stop requested; the other review is unaffected';}catch(error){startError=error.message;}finally{await refresh(state);}});card.append(stop);
    }
    return card;
  }
  function jobs(){
    const signature=JSON.stringify([snapshot?.jobs,pending,connectionOK,bridge.isConnected()]);if(signature===jobsSignature)return;jobsSignature=signature;
    const target=$('judge-jobs'),old=new Map([...target.querySelectorAll('[data-job-id]')].map(n=>[n.dataset.jobId,n]));target.replaceChildren();
    const grid=el('div','','judge-execution-grid'),sources=selectedSources();
    for(const slot of slots){const section=el('section'),heading=el('h3',`Model ${slot==='ollama_a'?'A':'B'} review`);section.append(heading);const j=activeFor(slot) || snapshot?.jobs.find(job=>job.source_slot===slot && job.source_run===sources?.[slot]);
      if(j){const retained=old.get(j.id);section.append(retained?.dataset.signature===JSON.stringify([j,connectionOK,bridge.isConnected()])?retained:jobCard(j));old.delete(j.id);}else section.append(el('p','No review for this selected source. No result is assumed.','empty-state'));grid.append(section);}
    target.append(grid);
    const ledger=el('details');ledger.append(el('summary','All recent judge attempts'));
    for(const j of snapshot?.jobs || []){if(grid.querySelector(`[data-job-id="${j.id}"]`))continue;const retained=old.get(j.id);ledger.append(retained?.dataset.signature===JSON.stringify([j,connectionOK,bridge.isConnected()])?retained:jobCard(j));}
    const prior=target.dataset.ledgerOpen==='true';ledger.open=prior;ledger.addEventListener('toggle',()=>{target.dataset.ledgerOpen=String(ledger.open);});target.append(ledger);
  }
  function history(){
    const rows=snapshot?.reviews || [],signature=JSON.stringify([rows,pending]);if(signature===historySignature)return;historySignature=signature;const target=$('judge-history');target.replaceChildren();
    if(!rows.length){target.append(el('p','No verified completed judge review exists yet. Errors are shown above, not scored.','empty-state'));$('judge-result').replaceChildren();$('judge-review').disabled=true;return;}
    const finished=rows.find(r=>r.id===pending);if(finished){selected=finished.id;pending=null;}
    if(!rows.some(r=>r.id===selected))selected=rows[0].id;
    options($('judge-review'),rows.map(r=>[r.id,`${r.slot==='ollama_a'?'Model A':'Model B'} · ${r.judge_model} · ${r.verdict} · ${new Date(r.finished_at_utc).toLocaleString()}`]),selected);$('judge-review').value=selected;$('judge-review').disabled=false;
    target.append(table(['Source slot','Judge','Cases','Advisory result','Eligibility','Action'],rows.map(r=>{const view=el('button','View review','text-button');view.type='button';view.addEventListener('click',()=>{pending=null;selected=r.id;$('judge-review').value=selected;loadDetail();});return [r.slot==='ollama_a'?'Model A':'Model B',r.judge_model,r.case_count,r.verdict,r.independence_status==='legacy_exploratory'?'Legacy exploratory':'Dedicated · calibration pending',view];})));
    if(detailId!==selected)loadDetail();
  }
  function matched(){
    const target=$('judge-matched'),batches=snapshot?.batches || [];
    if(selectedBatch===null)selectedBatch=batches[0]?.id || 'legacy';
    options($('judge-batch-view'),[['legacy','Historical matched reviews · no paired submission'],...batches.map(b=>[b.id,`${b.id} · ${new Date(b.accepted_at_utc).toLocaleString()}`])],selectedBatch);$('judge-batch-view').value=selectedBatch;
    target.replaceChildren();
    const batch=batches.find(b=>b.id===selectedBatch);
    if(batch){
      const reviews=slots.map(slot=>snapshot.reviews.find(r=>r.id===batch.jobs[slot])),jobs=slots.map(slot=>snapshot.jobs.find(j=>j.id===batch.jobs[slot]));
      const value=(r,fn)=>r?fn(r):'Unavailable · no completed review';
      target.append(el('p',`Paired submission ${batch.id}. Only these exact source/review IDs are shown. An older successful peer is never substituted for an incomplete or rejected review.`));
      const rows=[['Source run',...slots.map(slot=>batch.run_ids[slot])],['Review ID',...slots.map(slot=>batch.jobs[slot])],['Execution status',...jobs.map(j=>j?.status || 'Unavailable')],['Requests reserved / allowed',...jobs.map(j=>j?`${j.requests_reserved ?? 0}/${j.total}`:'Unavailable')],
        ['Baseline mean / 5',...reviews.map(r=>value(r,x=>x.summary.baseline_mean_score.toFixed(2)))],['Candidate mean / 5',...reviews.map(r=>value(r,x=>x.summary.candidate_mean_score.toFixed(2)))],['Advisory result',...reviews.map(r=>value(r,x=>x.verdict))],['Order disagreements',...reviews.map(r=>value(r,x=>x.summary.order_disagreements))],['Exact-rule agreement; not human alignment',...reviews.map(r=>value(r,x=>`${x.summary.rule_agreement.matched}/${x.summary.rule_agreement.assessments}`))]];
      target.append(table(['Measure','Model A source','Model B source'],rows));ruleConflict(target,reviews);return;
    }
    const groups=new Map();for(const row of snapshot?.reviews || []){if(!row.cohort_sha256)continue;if(!groups.has(row.cohort_sha256))groups.set(row.cohort_sha256,{});const group=groups.get(row.cohort_sha256);if(!group[row.slot])group[row.slot]=row;}
    const pair=[...groups.values()].find(g=>g.ollama_a && g.ollama_b);
    if(!pair){target.append(el('p','No complete historical matched A/B reviews. Missing scores remain unavailable.','empty-state'));return;}
    const a=pair.ollama_a,b=pair.ollama_b,rate=r=>`${r.summary.rule_agreement.matched}/${r.summary.rule_agreement.assessments}`;
    target.append(el('p',`Historical cohort ${a.cohort_sha256.slice(0,12)} · same judge/settings · no paired submission receipt · calibration pending`),table(['Measure','Model A source','Model B source'],[
      ['Source run',a.source_run,b.source_run],['Baseline mean / 5',a.summary.baseline_mean_score.toFixed(2),b.summary.baseline_mean_score.toFixed(2)],['Candidate mean / 5',a.summary.candidate_mean_score.toFixed(2),b.summary.candidate_mean_score.toFixed(2)],['Advisory result',a.verdict,b.verdict],['Order disagreements',a.summary.order_disagreements,b.summary.order_disagreements],['Exact-rule agreement; not human alignment',rate(a),rate(b)],['Review ID',a.id,b.id]]));ruleConflict(target,[a,b]);
  }
  function ruleConflict(target,reviews){
    const conflicts=reviews.filter(r=>r && r.verdict==='ADVISORY_PASS' && r.summary.rule_agreement.rate<1);
    if(conflicts.length)target.append(el('p',`Judge quality warning: ${conflicts.map(r=>r.slot==='ollama_a'?'Model A':'Model B').join(' and ')} received ADVISORY_PASS despite disagreement with exact source rules. The model's original verdict is preserved; it is not approval to release. Inspect both orientations and retain the independent numeric gate.`,'warning-state'));
  }
  async function loadDetail(){
    const id=selected;if(!id)return;detailId=id;detail=null;$('judge-result').replaceChildren(el('p','Loading verified judge evidence…','loading-state'));
    try{const result=await api('/api/judge/reviews/'+encodeURIComponent(id));if(selected!==id)return;detail=result;renderDetail();}
    catch(error){if(selected===id){detailId=null;$('judge-result').replaceChildren(el('p',`Judge evidence unavailable: ${error.message}`,'error-state'));}}
  }
  function renderDetail(){
    const target=$('judge-result'),r=detail,s=r.summary;target.replaceChildren();
    target.append(el('h3',s.verdict),el('p',s.verdict==='INCONCLUSIVE'?'No clear decision under the review rules. Inspect both orderings below; the original answer checks still apply.':'This is an advisory model review. It does not replace the original answer checks.','qa-scope-help'),el('p',`${r.judge.model} · ${r.source.slot==='ollama_a'?'Model A':'Model B'} source · ${r.source.cases.length} case${r.source.cases.length===1?'':'s'} · rubric ${r.protocol.policy.version}`));
    ruleConflict(target,[{slot:r.source.slot,verdict:s.verdict,summary:s}]);
    const sourceLink=el('a','Open original numeric comparison','text-link');const parameters=new URLSearchParams({[r.source.slot]:r.source.run_id}),original=state?.runs.find(run=>run.id===r.source.run_id);const peer=original && state.runs.find(run=>run.provider!==r.source.slot && sourceCohortKey(run)===sourceCohortKey(original));if(peer)parameters.set(peer.provider,peer.id);sourceLink.href='/compare?'+parameters+'#comparison-results';target.append(sourceLink);
    if(r.version===2)target.append(el('p',`Dedicated judge policy verified · calibration pending · cohort ${r.independence.cohort_sha256.slice(0,12)}. Scores are comparable only within the same judge/protocol/source cohort.`,'notice'));
    else target.append(el('p','Legacy exploratory review: the current dedicated-judge eligibility policy was not applied. Preserve this evidence; do not pool it with dedicated Phi reviews.','warning-state'));
    const numeric=state?.runs.find(run=>run.id===r.source.run_id);if(numeric)target.append(el('p',`Original numeric gate: ${numeric.gate_passed?'PASS':'FAIL'} · unchanged by this review.`));
    const metrics=el('div','','assurance-metrics');metrics.append(metric('Baseline mean / 5',s.baseline_mean_score.toFixed(2)),metric('Candidate mean / 5',s.candidate_mean_score.toFixed(2)),metric('Order disagreements',s.order_disagreements));target.append(metrics);
    const reasons=el('ul');s.reasons.forEach(text=>reasons.append(el('li',text)));if(reasons.children.length)target.append(reasons);
    target.append(el('p',`Rule agreement: ${s.rule_agreement.matched}/${s.rule_agreement.assessments} assessments · ${(100*s.rule_agreement.rate).toFixed(1)}%. This is exact-rule agreement, not human alignment.`,s.rule_agreement.rate<1?'warning-state':'notice'));
    if(r.self_judging)target.append(el('p','Same-model judging: evaluator and generator tags overlap. Self preference remains an unmeasured risk.','warning-state'));
    for(const caseResult of s.cases){
      const source=r.source.cases.find(c=>c.id===caseResult.case_id),card=el('article','','judge-observation');card.append(el('h3',caseResult.case_id),el('p',source.question),el('p',`Source reference: ${source.reference}`));if(caseResult.order_disagreement)card.append(el('p','Position-sensitive result: inspect both orientations.','warning-state'));
      const raw=el('div','','judge-case-grid');for(const v of ['baseline','candidate']){const b=el('div');b.append(el('strong',v==='baseline'?'Baseline · original answer':'Candidate · original answer'),el('pre',source.responses[v].output,'judge-answer'),el('p',`Exact numeric/format rule: ${source.responses[v].rule_passed?'PASS':'FAIL'}`));raw.append(b);}card.append(raw);
      const observations=r.observations.filter(o=>o.case_id===source.id);
      for(const obs of observations){const fold=el('details'),summary=el('summary',`Orientation ${obs.orientation+1} · A=${obs.mapping.A}, B=${obs.mapping.B}`);fold.append(summary);
        const normalized=caseResult.orientations[observations.indexOf(obs)];fold.append(table(['Version','Judge score','Correctness','Format','Judge explanation'],['baseline','candidate'].map(v=>[v,normalized[v].score,normalized[v].correct,normalized[v].format_compliant?'Compliant':'Noncompliant',normalized[v].reason])),el('p',`${obs.usage.prompt_tokens} input + ${obs.usage.completion_tokens} output tokens · ${Math.round(obs.latency_ms)} ms`),el('pre',obs.response_id));card.append(fold);}
      target.append(card);
    }
    const trace=el('details');trace.append(el('summary','Provenance, limits and original JSON'),el('pre',JSON.stringify({id:r.id,source_sha256:r.source_sha256,protocol_sha256:r.protocol_sha256,judge:r.judge,independence:r.independence || 'Legacy exploratory; eligibility not established',request_limits:r.request_limits,release_gate_enabled:r.release_gate_enabled},null,2)));
    const jsonLink=el('a','Download verified review JSON','text-link');jsonLink.href='/api/judge/reviews/'+encodeURIComponent(r.id);jsonLink.download=r.id+'.json';trace.append(jsonLink);target.append(trace);
  }
  async function refresh(nextState){
    state=nextState || bridge.getState();if(busy){pendingRefresh=true;return;}busy=true;
    try{snapshot=await api('/api/judge');connectionOK=true;refreshError='';form();jobs();history();matched();if(selected && !detailId)loadDetail();}
    catch(error){connectionOK=false;refreshError=`Judge connection/evidence error: ${error.message}`;form();jobsSignature='';jobs();}
    finally{busy=false;if(pendingRefresh){pendingRefresh=false;refresh(bridge.getState());}}
  }
  async function submit(selectedSlots){
    if(!bridge.isConnected() || selectedSlots.some(slot=>submitting.has(slot) || activeFor(slot)))return;
    const sources=selectedSources();if(!sources)return;
    const common={model:$('judge-model').value,case_count:Number($('judge-count').value),max_output_tokens:Number($('judge-cap').value)};
    startError='';selectedSlots.forEach(slot=>submitting.add(slot));form();
    try{const both=selectedSlots.length===2,result=await api(both?'/api/judge/both':'/api/judge',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(both?{...common,run_ids:sources}:{...common,run_id:sources[selectedSlots[0]]})});
      if(both){selectedBatch=result.id;pending=result.jobs.find(j=>j.source_slot==='ollama_a').id;}else pending=result.id;
      await refresh(state);
    }catch(error){startError=`Judge could not start: ${error.message}`;}finally{selectedSlots.forEach(slot=>submitting.delete(slot));form();}
  }
  $('judge-run').addEventListener('click',()=>submit(slots));
  for(const slot of slots)$('judge-run-'+slot).addEventListener('click',()=>submit([slot]));
  ['judge-source','judge-model','judge-count','judge-cap'].forEach(id=>$(id).addEventListener('change',()=>{startError='';form();jobsSignature='';jobs();}));
  $('judge-review').addEventListener('change',()=>{pending=null;selected=$('judge-review').value;loadDetail();});
  $('judge-batch-view').addEventListener('change',()=>{selectedBatch=$('judge-batch-view').value;matched();});
  window.judgePage={render:refresh,connectionError:()=>{connectionOK=false;form();jobsSignature='';jobs();}};refresh(bridge.getState());
})();
