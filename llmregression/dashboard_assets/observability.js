"use strict";
(() => {
  // Only control identities; never values, prompts, answers, notes or search text.
  let warned=false;
  const knownIds=new Set([...document.querySelectorAll('[id]')].map(element=>element.id));
  const entity=/^(?:dashboard_ollama_[ab]_\d{8}_\d{6}_[0-9a-f]{8}|judge_[0-9a-f]{32}|qa_[0-9a-f]{32})$/;
  function reportInteraction(action,target){
    let identified=target;
    while(identified && !knownIds.has(identified.id))identified=identified.parentElement;
    const control=identified?.id || (target?.tagName==='A'?'link':target?.tagName==='SUMMARY'?'disclosure':'button');
    const record={page:location.pathname,action,control:target?control:'page'};
    const holder=target?.closest('[data-run-id],[data-job-id]'),id=holder?.dataset.runId || holder?.dataset.jobId;
    if(id && entity.test(id))record.entity_id=id;
    const caseId=target?.closest('[data-case-id]')?.dataset.caseId;
    if(/^gsm8k_\d{4}$/.test(caseId || ''))record.case_id=caseId;
    fetch('/api/ui-events',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(record),keepalive:true,cache:'no-store'})
      .then(response=>{if(!response.ok)throw new Error('Interaction logging unavailable');})
      .catch(()=>{if(!warned){warned=true;console.warn('Dashboard interaction log delivery failed. Backend outcomes and saved evidence remain independent.');}});
  }
  document.addEventListener('click',event=>{
    const target=event.target.closest('button,a,summary');
    if(event.isTrusted && target)reportInteraction('click',target);
  },true);
  document.addEventListener('change',event=>{
    if(event.isTrusted && event.target.matches('select,input,textarea'))reportInteraction('change',event.target);
  },true);
  document.addEventListener('toggle',event=>{
    if(event.target.tagName==='DETAILS')reportInteraction(event.target.open?'expand':'collapse',event.target.querySelector('summary'));
  },true);
  reportInteraction('page_view',null);
})();
