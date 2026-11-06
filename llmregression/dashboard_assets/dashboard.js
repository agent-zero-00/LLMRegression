"use strict";

const providers = ["ollama_a", "ollama_b"];
const page = document.body.dataset.page || "compare";
// Configuration only. Questions, labels, model answers and scores come from the
// existing verified backend. Selection method: docs/EASY_TESTCASES_2026-10-22.md.
const EASY_CASE_PRESET = Object.freeze({count:5,seed:'gsm8k-easy-v1-9'});
let refreshing = false;
let refreshPending = false;
const ui = {
  state: null,
  connected: false,
  runtimeSubmitting: false,
  completionInitialized: false,
  selected: {ollama_a: null, ollama_b: null},
  details: {ollama_a: null, ollama_b: null},
  caseId: null,
  initialSelectionMade: false,
  lastFinishedJob: {},
  submitting: new Set(),
  launchErrors: {},
  acceptedJobs: {},
  message: null,
  loading: new Set(),
  jobSignatures: {},
  panelSignatures: {},
  outcomeSignature: null,
  detailCache: new Map(),
  detailLoads: new Map(),
  caseView: {selected:null,caseId:null,signature:null},
  caseErrors: new Map(),
};

const byId = id => document.getElementById(id);
const node = (tag, className = "", value = "") => {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (value !== "") item.textContent = String(value);
  return item;
};
const percent = (part, total) => total ? Math.round(100 * part / total) : 0;
const signed = number => `${number > 0 ? "+" : ""}${number.toFixed(1)} pp`;

async function api(path, options) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch(path, {cache: "no-store", ...options, signal: controller.signal});
    const data = await response.json();
    if (!response.ok) {
      const error = new Error(data.error || `Request failed (${response.status})`);
      error.outcome = data.outcome;
      throw error;
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("Server did not respond within 15 seconds. Refresh to check whether the request was accepted.");
    throw error;
  } finally { clearTimeout(timer); }
}

function pairAligned() {
  const a = ui.details.ollama_a?.summary;
  const b = ui.details.ollama_b?.summary;
  return Boolean(a && b && cohortKey(a) === cohortKey(b));
}

function chooseInitialRuns(runs) {
  const ollama_a = runs.filter(run => run.provider === "ollama_a");
  const ollama_b = runs.filter(run => run.provider === "ollama_b");
  let best = null;
  for (const a of ollama_a) for (const b of ollama_b) {
    if (cohortKey(a) !== cohortKey(b)) continue;
    const score = a.case_count * 100000 + Date.parse(a.captured_at_utc) / 1000000000 + Date.parse(b.captured_at_utc) / 1000000000;
    if (!best || score > best.score) best = {a, b, score};
  }
  ui.selected.ollama_a = best?.a.id || ollama_a[0]?.id || null;
  ui.selected.ollama_b = best?.b.id || ollama_b[0]?.id || null;
  ui.initialSelectionMade = true;
}

function renderHistory() {
  for (const provider of providers) {
    const select = byId(`${provider}-history`);
    const runs = ui.state.runs.filter(run => run.provider === provider);
    const signature = JSON.stringify(runs.map(run => [run.id, run.model, run.case_count, run.captured_at_utc]));
    if (select.dataset.optionsSignature === signature) { select.value = ui.selected[provider] || ""; continue; }
    select.dataset.optionsSignature = signature;
    select.replaceChildren();
    if (!runs.length) {
      const option = node("option", "", "No complete runs yet");
      option.value = "";
      select.append(option);
      select.disabled = true;
      continue;
    }
    select.disabled = false;
    const unselected=node('option','','No saved run selected');unselected.value='';unselected.disabled=true;select.append(unselected);
    for (const run of runs) {
      const date = new Date(run.captured_at_utc).toLocaleString();
      const option = node("option", "", `${run.case_count} case${run.case_count===1?'':'s'} · ${run.model} · ${date}`);
      option.value = run.id;
      select.append(option);
    }
    select.value = ui.selected[provider] || '';
  }
}

async function loadSelected(provider) {
  const id = ui.selected[provider];
  if (!id) {
    ui.details[provider] = null;
    render();
    return;
  }
  ui.loading.add(provider);
  render();
  try {
    const detail = await getRunDetail(id);
    if (ui.selected[provider] === id) ui.details[provider] = detail;
  } catch (error) {
    if (ui.selected[provider] === id) {
      ui.details[provider] = null;
      ui.message = `Could not load ${provider} run: ${error.message}`;
    }
  }
  ui.loading.delete(provider);
  render();
}

async function refresh() {
  if (refreshing) { refreshPending=true; return; }
  refreshing = true;
  try {
    const nextState = await api("/api/state");
    // A poll begun before POST acceptance must not unlock or replace that job.
    nextState.jobs ||= {};
    for (const [provider, accepted] of Object.entries(ui.acceptedJobs)) {
      const observed = nextState.jobs[provider];
      if (observed?.id === accepted.id || Date.parse(observed?.started_at_utc) >= Date.parse(accepted.started_at_utc)) delete ui.acceptedJobs[provider];
      else nextState.jobs[provider] = accepted;
    }
    if (nextState.storage?.mode === 'postgresql') {
      const persisted=new Set([...(nextState.attempts || []),...nextState.runs].map(item=>item.id));
      for (const [provider,job] of Object.entries(nextState.jobs)) if (job.status!=='running' && !persisted.has(job.id)) delete nextState.jobs[provider];
    }
    for (const provider of providers) if (ui.selected[provider] && !nextState.runs.some(run=>run.id===ui.selected[provider])) {ui.selected[provider]=null;ui.details[provider]=null;}
    ui.state = nextState;
    ui.connected = true;
    const storage = ui.state.storage;
    byId("storage-status").textContent = storage
      ? ui.state.dashboard_schema !== 8 || ui.state.observability_api_version!==1 ? "Older backend connected · restart required for current logging and execution" : `Storage: ${storage.mode === "postgresql" ? "PostgreSQL" : "local files"} · ${storage.local_run_count} local runs · ${storage.legacy_run_count} archived cloud runs`
      : "Restart server to identify storage";
    if (page !== "compare") { render(); return; }
    const firstSnapshot = !ui.initialSelectionMade;
    if (firstSnapshot) {
      chooseInitialRuns(ui.state.runs);
      const query=new URL(location.href).searchParams;
      for (const provider of providers) {const id=query.get(provider);if(ui.state.runs.some(run=>run.id===id && run.provider===provider))ui.selected[provider]=id;}
      const id=query.get('case');if(id && /^gsm8k_\d{4}$/.test(id))ui.caseId=id;
    }
    for (const provider of providers) {
      const job = ui.state.jobs?.[provider];
      if (job && job.status !== "running" && ui.lastFinishedJob[provider] !== job.id) {
        ui.lastFinishedJob[provider] = job.id;
        if (!firstSnapshot && ["passed", "gate_failed"].includes(job.status)) {
          ui.selected[provider] = job.id;
          ui.details[provider] = null;
        }
      }
    }
    renderHistory();
    await Promise.all(providers.map(async provider => {
      if (ui.selected[provider] && ui.details[provider]?.summary.id !== ui.selected[provider]) await loadSelected(provider);
    }));
    await primeCaseView();
    render();
  } catch (error) {
    ui.connected = false;
    window.judgePage?.connectionError(error.message);
    if (ui.state) render();
    for (const id of ['runtime-start','run-both','ollama_a-run','ollama_b-run','configure-cases']) if(byId(id)) byId(id).disabled=true;
    if(byId('runtime-status')) byId('runtime-status').textContent='Dashboard connection unavailable. Keep its terminal running and select Refresh; model requests are disabled until the connection is verified.';
    if(byId("alignment-status")) byId("alignment-status").textContent = `TECHNICAL ERROR · ${error.outcome?.origin_label || "Dashboard connection; cause unclassified"}: ${error.message}`;
    byId("global-feedback").textContent="Dashboard connection unavailable. Displayed evidence may be stale; keep the server terminal running and select Refresh.";byId("global-feedback").hidden=false;
    byId("storage-status").textContent = "Storage connection unavailable · displayed data may be stale";
    window.dashboardAnalytics?.connectionError(error.message);
  } finally {
    refreshing = false;
    if(refreshPending){refreshPending=false;refresh();}
  }
}

function executionPhaseLabel(job) {
  if (job.execution_phase === 'queued') return 'Queued for the local inference worker';
  if (job.execution_phase === 'inference') return 'Running local inference';
  return 'Execution active · detailed worker phase unavailable';
}

function terminalLog(log, scope, open = false) {
  const details = node('details', 'terminal-log');
  details.open = open;
  details.dataset.runId = log.run_id;
  details.setAttribute('aria-label', `${scope} terminal log · ${log.run_id}`);
  details.append(node('summary', '', `Terminal log (last 12 lines) · ${scope}`));
  details.append(node('p', 'log-context', `${scope} · Run: ${log.run_id}`));
  details.append(node('p', 'log-context', 'Operational log; separate from verified model evidence. Up to 12 lines, 400 characters per line.'));
  if (log.available) details.append(node('pre', '', log.lines?.length ? log.lines.join('\n') : 'The log file exists but has no lines yet.'));
  else details.append(node('p', 'log-unavailable', log.reason || 'Terminal log availability is not supplied by this backend. Restart it to load the current log API.'));
  return details;
}

function renderJob(provider) {
  const container = byId(`${provider}-job`);
  const job = ui.state?.jobs?.[provider];
  const signature = JSON.stringify([job, ui.selected[provider], ui.submitting.has(provider), ui.connected, ui.state.dashboard_schema]);
  if (ui.jobSignatures[provider] === signature) return;
  ui.jobSignatures[provider] = signature;
  const logOpen = container.dataset.jobId === job?.id && Boolean(container.querySelector("details.terminal-log")?.open);
  container.dataset.jobId = job?.id || "";
  container.replaceChildren();
  if (!job || (["passed","gate_failed"].includes(job.status) && ui.selected[provider] !== job.id)) return;
  const classes = {running: "pending", passed: "", gate_failed: "fail", error: "error"};
  const labels = {
    running: `${executionPhaseLabel(job)} · ${job.case_count} case${job.case_count===1?'':'s'} · ${job.progress?.baseline ?? 0} baseline and ${job.progress?.candidate ?? 0} candidate responses saved / ${job.case_count * 2} total. Both jobs may be submitted; one comparison executes at a time.`,
    passed: "EVALUATION PASS · Execution completed and configured evaluation rules passed.",
    gate_failed: "EVALUATION FAIL · Execution completed; configured evaluation rules rejected the result. See the exact rule reasons in the selected result.",
    error: `TECHNICAL ERROR · ${job.outcome?.origin_label || "Origin not established"}. ${job.error || "Execution could not complete."} Saved ${job.progress?.baseline ?? 0} baseline + ${job.progress?.candidate ?? 0} candidate responses / ${job.case_count * 2}. ${job.evaluation_available ? "A saved evaluation is available; its verdict is separate from this execution error." : "No completed evaluation is available for this attempt."}`,
  };
  const message = node("div", `job-message ${classes[job.status] || ""}`, labels[job.status] || job.status);
  message.setAttribute('role', 'status');
  if(job.outcome?.kind==='cancelled') {
    message.className='job-message';message.textContent='CANCELLED · User requested stop. Saved responses are retained; no evaluation failure is implied.';
  }
  if (job.status === "error") {
    message.append(node("p", "", `Original request: ${job.model} · ${job.case_count} case${job.case_count===1?'':'s'} · seed ${job.selection_seed} · output cap ${job.max_output_tokens ?? "unknown"}. Resume uses these saved settings.`));
    if (job.failure) message.append(node("p", "", `Failure category: ${job.failure.category}${job.failure.finish_reason ? ` · finish: ${job.failure.finish_reason}` : ""}`));
    if (job.resumable || job.recovery_available) {
      const extensionLabel=node('label','resume-allowance','Additional request allowance (explicitly approved)');
      const extension=node('input'); extension.type='number';extension.min='0';extension.max='64';extension.step='1';extension.value='0';
      extensionLabel.append(extension);message.append(extensionLabel);
      const resume = node("button", "run-button", `Resume saved run · up to ${job.remaining_requests} new request${job.remaining_requests===1?'':'s'}`);
      resume.type = "button";
      resume.title = "Uses the original source, model, cap, prompts and gate. Only missing responses are requested; local compute uses the inference host’s CPU/GPU.";
      resume.disabled = publicVisitor() || !ui.connected || ui.state.dashboard_schema !== 8 || ui.submitting.has(provider);
      resume.addEventListener("click", () => {
        const additional=Number(extension.value);
        extension.setCustomValidity(Number.isInteger(additional) && additional>=0 && additional<=64 && additional+(job.remaining_request_allowance ?? 0)>=job.remaining_requests ? '' : 'Approve enough additional requests to complete the missing responses; original settings remain frozen.');
        if(!extension.reportValidity()) return;
        resumeRun(provider,job.id,additional);
      });
      message.append(resume);
    } else if (job.resume_blocked_reason) message.append(node("p", "", job.resume_blocked_reason));
  }
  if (job.status === 'running') {
    const cancel=node('button','text-button','Stop after current request');
    cancel.type='button';cancel.disabled=publicVisitor();cancel.title=publicVisitor()?'Operator sign-in is required to stop shared work.':'';
    cancel.addEventListener('click',async()=>{
      try { const response=await api('/api/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({run_id:job.id})}); ui.message=response.message; render(); }
      catch(error) {ui.message=`Cancellation could not be confirmed: ${error.message}`; render();}
    });
    message.append(cancel);
  }
  if (job.outcome?.kind === 'cancelled') message.firstChild.textContent='CANCELLED · No further requests sent. Saved evidence is retained; this is not an evaluation failure.';
  container.append(message);
  // Keep verbose logs outside the live status announcement. Completed selected
  // comparisons have their own log below, independent of this latest job.
  if (!['passed', 'gate_failed'].includes(job.status)) {
    const log = job.execution_log || {run_id:job.id,available:Boolean(job.log_tail?.length),lines:job.log_tail || []};
    container.append(terminalLog(log, 'Latest execution', logOpen));
  }
}

function metric(label, value, denominator, className = "") {
  const item = node("div", `metric ${className}`);
  item.append(node("label", "", label));
  const strong = node("strong", "", value);
  if (denominator !== undefined) strong.append(node("small", "", ` / ${denominator}`));
  item.append(strong);
  return item;
}

function meter(label, passed, count, className = "") {
  const row = node("div", `meter-row ${className}`);
  row.append(node("span", "meter-label", label));
  const track = node("progress", "meter");
  track.max = 100;
  track.value = percent(passed, count);
  row.append(track, node("span", "meter-value", `${percent(passed, count)}%`));
  return row;
}

function answerCard(title, version) {
  const card = node("div", "answer-card");
  const top = node("div", "answer-top");
  const versionLabel=title.startsWith("BASELINE")?"Original version (baseline)":title.startsWith("CANDIDATE")?"Changed version (candidate)":title;
  top.append(node("span", "", versionLabel));
  top.append(node("strong", version.passed ? "" : "quality-fail-text", version.passed ? "RULE PASS" : "RULE FAIL"));
  card.append(top);
  card.append(node('p','response-label','Model response answer'),node('pre','answer-output model-response-answer',version.output));
  if(!version.output)card.append(node('p','empty-state','The model returned an empty response.'));
  const check=version.diagnostics;
  if (check) {
    const labels={accepted:'Accepted answer',wrong_answer:'Wrong numeric answer',format_failure:'Numeric format failure'};
    card.dataset.category=check.category;
    const checks=node('details','acceptance-checks');
    checks.append(node('summary','',`Acceptance checks · ${labels[check.category] || 'Evaluation result'}`),node('p','answer-explanation',check.explanation));
    const criteria=node('ul','answer-criteria');
    for (const criterion of check.criteria) {
      const item=node('li',`criterion-${criterion.status}`);
      item.append(node('strong','',`${criterion.status==='passed'?'PASS':criterion.status==='failed'?'FAIL':'NOT ASSESSED'} · ${criterion.label}`));
      item.title=criterion.detail;criteria.append(item);
    }
    checks.append(criteria);
    if(version.reason)checks.append(node('p','answer-reason',`Recorded rule: ${version.reason}`));
    card.append(checks);
  } else card.append(node('p','warning-state','Detailed answer checks unavailable. Restart the dashboard server to load the current answer diagnostics.'));
  const meta = node("div", "answer-meta");
  meta.append(node("span", "", `${version.usage.total_tokens} tokens · ${Math.round(version.latency_ms)} ms`));
  const capture=node('details','capture-identity');capture.append(node('summary','','Capture ID'),node('span','',version.response_id));meta.append(capture);
  card.append(meta);
  return card;
}

function latestAttemptNotice(provider, detail, chosen, hasAnswer = true) {
  const job=ui.state?.jobs?.[provider];
  if (!job || job.id===detail?.summary.id || !['running','error'].includes(job.status)) return null;
  const notice=node('aside','case-attempt-notice');notice.dataset.runId=job.id;
  const outcome=job.outcome;
  const cancelled=outcome?.kind==='cancelled';
  notice.append(node('strong','',`Separate latest attempt · ${cancelled?'CANCELLED':job.status==='running'?'IN PROGRESS':'TECHNICAL ERROR'}`));
  notice.append(node('p','',`Attempt ${job.id}. ${hasAnswer && detail ? `The model response above belongs to saved run ${detail.summary.id}.` : 'No verified answer is shown for this model and selected testcase.'}`));
  if(job.status==='error') {
    notice.append(node('p','',cancelled?'User requested stop; this is not a failed model answer.':`${outcome?.origin_label || 'Origin not established by recorded evidence'}: ${job.error || 'No diagnostic message recorded.'}`));
    const facts=job.failure;
    if(facts)notice.append(node('p','',`Recorded category: ${facts.category}${facts.stage?` · stage ${facts.stage}`:''}${facts.http_status?` · HTTP ${facts.http_status}`:''}.`));
    if(!cancelled)notice.append(node('p','',facts?.case_id
      ? `Recorded error testcase: ${facts.case_id}${facts.case_id===chosen.id?' (same question ID; a different execution)':''}. No replacement answer is assumed.`
      : 'This is a run-level error; the recorded evidence does not identify a failed testcase.'));
  }
  return notice;
}

function testcaseAnswers(preview, chosen, details, aligned) {
  const expected=node('div','source-answer');
  expected.append(node('span','','Expected answer · GSM8K source label'),node('strong','',chosen.expected));
  preview.append(expected,node('p','answer-scope','These are the full saved answers from the changed prompt (candidate). Open Acceptance checks for the scoring explanation; the original prompt (baseline) is below.'));
  if(details.ollama_a && details.ollama_b && !aligned)preview.append(node('p','warning-state','Saved runs do not form a matched comparison. Only evidence for this exact question and label is shown; do not rank these runs.'));
  const grid=node('div','testcase-answer-grid');
  for(const provider of providers) {
    const detail=details[provider],match=detail?.cases.find(row=>row.id===chosen.id && row.prompt===chosen.prompt && row.expected===chosen.expected);
    const title=provider==='ollama_a'?'Model A':'Model B',section=node('section',`testcase-model-answer ${provider}`);
    section.setAttribute('aria-label',`${title} answer for ${chosen.id}`);section.dataset.caseId=chosen.id;
    section.append(node('h3','',title));
    if(!match) {
      section.append(node('p','empty-state','No verified answer is available for this model and exact testcase. No PASS/FAIL is assigned.'));
      const attempt=latestAttemptNotice(provider,detail,chosen,false);if(attempt)section.append(attempt);
      grid.append(section);continue;
    }
    section.dataset.runId=detail.summary.id;
    section.append(node('p','prediction-model',detail.summary.model),answerCard('CANDIDATE',match.candidate));
    const baseline=node('details','baseline-answer');
    baseline.append(node('summary','',`Baseline answer · ${detail.summary.baseline_model || detail.summary.model}`),answerCard('BASELINE',match.baseline));
    section.append(baseline,node('p','answer-run-id',`Saved run: ${detail.summary.id}`));
    const attempt=latestAttemptNotice(provider,detail,chosen);if(attempt)section.append(attempt);
    for(const [index,disclosure] of [...section.querySelectorAll('details')].entries())disclosure.dataset.answerDisclosure=`${provider}:${index}`;
    grid.append(section);
  }
  preview.append(grid);
}

function renderPanel(provider) {
  const target = byId(`${provider}-results`);
  const detail = ui.details[provider];
  const signature = JSON.stringify([detail, ui.caseId, pairValue(ui.selected), pairAligned(), [pairValue(ui.caseView.selected),ui.caseView.caseId], ui.state.jobs?.[provider]?.id, ui.state.jobs?.[provider]?.status, ui.loading.has(provider)]);
  if (ui.panelSignatures[provider] === signature) return;
  ui.panelSignatures[provider] = signature;
  const provenanceOpen=Boolean(target.querySelector("details.provenance")?.open);
  const responseOpen=target.dataset.runId===detail?.summary.id && Boolean(target.querySelector('details.response-details')?.open);
  const logOpen=target.dataset.runId === detail?.summary.id && Boolean(target.querySelector('details.terminal-log')?.open);
  target.dataset.runId=detail?.summary.id || '';
  target.replaceChildren();
  target.setAttribute("aria-busy", String(ui.loading.has(provider)));
  if (!detail) {
    target.append(node("div", "empty-state", ui.loading.has(provider) ? "Loading verified run and case evidence…" : "No verified result selected. Run this model slot or choose a saved run."));
    return;
  }
  const s = detail.summary;
  const latest = ui.state.jobs?.[provider];
  if (latest && latest.id !== s.id) {
    if (["running","error"].includes(latest.status)) target.append(node("p", "notice", "Showing a saved comparison. The newer execution status is shown separately above; these scores belong to the selected saved run."));
  }
  const count = s.case_count;
  const delta = 100 * (s.candidate_passed - s.baseline_passed) / count;
  const top = node("div", "result-top");
  const model = node("div", "result-model", "REQUESTED & RETURNED MODEL");
  model.append(node("strong", "", s.baseline_model && s.baseline_model !== s.model ? `${s.baseline_model} → ${s.model}` : s.model));
  top.append(model, node("span", `verdict ${s.gate_passed ? "" : "evaluation-fail"}`, s.gate_passed ? "EVALUATION PASS" : "EVALUATION FAIL"));
  target.append(top, node("div", "result-date", `Captured ${new Date(s.captured_at_utc).toLocaleString()} · ${count} paired case${count===1?'':'s'}`));
  target.append(terminalLog(detail.execution_log || {run_id:s.id,available:false}, 'Selected comparison', logOpen));
  const metrics = node("div", "metrics-grid");
  metrics.append(metric("Original version passed", s.baseline_passed, count));
  metrics.append(metric("Changed version passed", s.candidate_passed, count, "candidate"));
  metrics.append(metric("Candidate − baseline", signed(delta), undefined, `delta ${delta < 0 ? "negative" : delta > 0 ? "positive" : ""}`));
  target.append(metrics, meter("Baseline", s.baseline_passed, count), meter("Candidate", s.candidate_passed, count, "candidate"));
  if (s.gate_reasons.length) {
    const reasons = node("div", "gate-reasons");
    reasons.append(node("strong", "", "Evaluation rules that failed"));
    reasons.append(node("p", "", "Scoring completed. These reasons come from the configured evaluation policy."));
    const list = node("ul");
    for (const reason of s.gate_reasons) list.append(node("li", "", reason));
    reasons.append(list);
    target.append(reasons);
  }
  if (!s.report_consistent) target.append(node("p", "notice", "Saved report differs from the current evaluator. Scores shown here were recalculated from verified captures; the original report is preserved."));
  const evidence=node('details','provenance');evidence.open=provenanceOpen;
  evidence.append(node('summary','','Run details · provenance and request limits'));
  if (s.evidence_status) evidence.append(node('p','evaluation-meta',s.evidence_status.reason));
  if (s.run_limits) evidence.append(node('p','evaluation-meta',`Request reservations ${s.run_limits.requests_reserved}/${s.run_limits.policy.max_requests} · prompt bytes ${s.run_limits.prompt_bytes_reserved}/${s.run_limits.policy.max_prompt_bytes} · output-cap reservations ${s.run_limits.output_tokens_reserved}/${s.run_limits.policy.max_reserved_output_tokens}. Local compute; no cloud generation calls.`));
  const identity = detail.evaluation?.current;
  if (identity?.kind === "numeric_gsm8k") evidence.append(node("p", "evaluation-meta", "Evaluation method: numeric-answer and output-format assertions against the GSM8K source labels. No LLM judge was used for this score."));
  if (identity) evidence.append(node("p", "evaluation-meta", `Evaluator ${identity.version} · source SHA ${identity.id.slice(0,12)} · saved evaluator ${detail.evaluation.saved.version}`));
  const foot = node("div", "run-foot");
  const token = node("span", "", "Reported tokens: ");
  token.append(node("strong", "", `${s.total_tokens ?? (s.input_tokens + s.output_tokens)}`));
  const id = node("span", "", "Run: ");
  id.append(node("strong", "", s.id));
  foot.append(token, id);
  evidence.append(foot);

  target.append(evidence);

  const chosen = detail.cases.find(item => item.id === ui.caseId) || detail.cases[0];
  if (chosen) {
    const caseSection = node("div", "case-detail");
    caseSection.append(node("div", "case-overline", `CASE ${chosen.id} · ${chosen.change.toUpperCase()}`));
    if (!pairAligned()) caseSection.append(node("p", "case-prompt", chosen.prompt));
    const expected = node("div", "expected", "Expected answer: ");
    expected.append(node("strong", "", chosen.expected));
    caseSection.append(expected);
    const answers = node("div", "answer-grid");
    answers.append(answerCard("BASELINE RESPONSE", chosen.baseline), answerCard("CANDIDATE RESPONSE", chosen.candidate));
    caseSection.append(answers);
    const shownAbove=pairValue(ui.caseView.selected)===pairValue(ui.selected) && ui.caseView.caseId===chosen.id;
    if(!shownAbove){
      const responseDetails=node('details','response-details');responseDetails.open=responseOpen;
      responseDetails.append(node('summary','','Original and changed-prompt responses · selected question'),caseSection);target.append(responseDetails);
    }
  }
}

const caseProfile = run => run.seed===EASY_CASE_PRESET.seed && run.case_count===EASY_CASE_PRESET.count ? 'easy' : 'standard';
const pairValue = selected => JSON.stringify(Object.fromEntries(providers.map(p=>[p,selected?.[p] || null])));
const CASE_BROWSER_IDS={section:'case-section',select:'case-set-select',rail:'case-rail',summary:'case-set-summary',preview:'testcase-preview'};

async function getRunDetail(id) {
  if (ui.detailCache.has(id)) return ui.detailCache.get(id);
  if (!ui.detailLoads.has(id)) ui.detailLoads.set(id,api(`/api/runs/${encodeURIComponent(id)}`).then(detail=>{
    ui.detailCache.set(id,detail);ui.caseErrors.delete(id);return detail;
  }).catch(error=>{ui.caseErrors.set(id,error.message);throw error;}).finally(()=>ui.detailLoads.delete(id)));
  return ui.detailLoads.get(id);
}

function savedCaseSets() {
  const groups=new Map();
  for (const run of ui.state.runs) {
    if (!providers.includes(run.provider)) continue;
    const key=cohortKey(run);
    if (!groups.has(key)) groups.set(key,{});
    const group=groups.get(key), previous=group[run.provider];
    if (!previous || Date.parse(run.captured_at_utc)>Date.parse(previous.captured_at_utc)) group[run.provider]=run;
  }
  return [...groups.values()].sort((a,b)=>Object.keys(b).length-Object.keys(a).length ||
    Math.max(...Object.values(b).map(r=>r.case_count))-Math.max(...Object.values(a).map(r=>r.case_count)) ||
    Math.max(...Object.values(b).map(r=>Date.parse(r.captured_at_utc)))-Math.max(...Object.values(a).map(r=>Date.parse(r.captured_at_utc))));
}

function validCasePair(selected) {
  if (!selected) return false;
  const rows=providers.filter(p=>selected[p]).map(p=>ui.state.runs.find(r=>r.id===selected[p] && r.provider===p));
  return rows.length>0 && rows.every(Boolean) && (rows.length===1 || cohortKey(rows[0])===cohortKey(rows[1]));
}

function prepareCaseView() {
  const view=ui.caseView;
  if (validCasePair(ui.selected)) view.selected={...ui.selected};
  if (!validCasePair(view.selected)) {
    const group=savedCaseSets()[0];
    view.selected=group ? Object.fromEntries(providers.map(p=>[p,group[p]?.id || null])) : null;
    view.caseId=null;
  }
}

async function primeCaseView() {
  prepareCaseView();
  const ids=new Set(providers.map(p=>ui.caseView.selected?.[p]).filter(Boolean));
  await Promise.allSettled([...ids].map(getRunDetail));
}

async function activateCaseView(caseId=null) {
  const view=ui.caseView;
  if (!view.selected) return;
  ui.selected={...view.selected};ui.caseId=caseId || view.caseId;
  for (const p of providers) ui.details[p]=ui.detailCache.get(ui.selected[p]) || null;
  renderHistory();render();
  await Promise.all(providers.map(loadSelected));
}

function renderSavedCaseSets() {
  const view=ui.caseView,select=byId(CASE_BROWSER_IDS.select),sets=savedCaseSets();
  const signature=JSON.stringify(sets.map(group=>providers.map(p=>group[p]?.id || null)));
  if (select.dataset.optionsSignature!==signature) {
    select.dataset.optionsSignature=signature;select.replaceChildren();
    const placeholder=node('option','',sets.length?'Custom saved-run selection below':'No saved question sets yet');placeholder.value='';placeholder.disabled=true;select.append(placeholder);
    for (const [profile,label] of [['standard','Normal'],['easy','Easy']]) {
      const group=node('optgroup');group.label=label+' testcases';
      for (const set of sets) {
        const source=set.ollama_a || set.ollama_b;
        if(caseProfile(source)!==profile)continue;
        const scope=set.ollama_a && set.ollama_b?'':` · ${set.ollama_a?'Model A':'Model B'} only`;
        const option=node('option','',`${label} · ${source.case_count} question${source.case_count===1?'':'s'}${scope} · ${new Date(source.captured_at_utc).toLocaleString()}`);
        option.value=pairValue(Object.fromEntries(providers.map(p=>[p,set[p]?.id || null])));group.append(option);
      }
      if(group.children.length)select.append(group);
    }
  }
  const current=pairValue(view.selected);select.value=[...select.options].some(option=>option.value===current)?current:'';
  select.disabled=!sets.length;
}

function renderCaseBrowser() {
  renderSavedCaseSets();
  const view=ui.caseView,ids=CASE_BROWSER_IDS;
  const rail=byId(ids.rail),summary=byId(ids.summary),preview=byId(ids.preview);
  const active=Boolean(view.selected && pairValue(view.selected)===pairValue(ui.selected));
  const details=Object.fromEntries(providers.map(p=>[p,ui.detailCache.get(view.selected?.[p]) || null]));
  if (active && ui.caseId) view.caseId=ui.caseId;
  const pending=Object.values(ui.state.jobs || {}).filter(j=>j.status==='running');
  const signature=JSON.stringify([view.selected,view.caseId,active,pending.map(j=>[j.id,j.progress]),providers.map(p=>[details[p]?.summary.id,ui.caseErrors.get(view.selected?.[p]),ui.state.jobs?.[p]]),ui.connected]);
  if (view.signature===signature) return;
  view.signature=signature;
  const focusedCase=rail.contains(document.activeElement) ? document.activeElement.dataset.caseId : null;
  const renderKey=JSON.stringify([view.selected,view.caseId]);
  const expanded=preview.dataset.renderKey===renderKey ? new Set([...preview.querySelectorAll('details[open][data-answer-disclosure]')].map(item=>item.dataset.answerDisclosure)) : null;
  rail.replaceChildren();preview.replaceChildren();
  preview.dataset.renderKey=renderKey;
  byId(ids.section).classList.toggle('case-browser-active',active);
  const failed=providers.map(p=>ui.caseErrors.get(view.selected?.[p])).find(Boolean);
  if (failed) {summary.textContent=`Could not load verified testcase evidence: ${failed}. Refresh to retry.`;return;}
  if (view.selected && providers.some(p=>view.selected[p] && !details[p])) {
    summary.textContent='Loading verified testcase evidence…';return;
  }
  const a=details.ollama_a,b=details.ollama_b;
  if (!a && !b) {
    summary.textContent=pending.length?'A comparison is running or queued. Questions and answers appear after a model finishes; no answer is assumed.':'No saved testcases yet. Configure the 5-question Easy set here, or choose a question count in the run controls below. Browsing makes no model calls.';
    byId('configure-cases').textContent='Use 5-question Easy set';
    return;
  }
  const source=a || b,aligned=Boolean(a && b && cohortKey(a.summary)===cohortKey(b.summary));
  if (!source.cases.some(item=>item.id===view.caseId)) view.caseId=source.cases[0]?.id || null;
  if (active) ui.caseId=view.caseId;
  const count=source.cases.length;
  byId('configure-cases').textContent='Use selected questions';
  const setLabel=caseProfile(source.summary)==='easy'?'Easy':'Normal';
  const guidance=active?'Showing this selection in the shared model results below.':'Select a question to show this comparison in the shared model results below.';
  summary.textContent=`${setLabel} · ${count} distinct evaluated testcase${count===1?'':'s'} · ${aligned?'saved results for both models':`saved ${a?'Model A':'Model B'} results only`} · seed ${source.summary.seed}. ${guidance}${pending.length?' A fresh comparison is running or queued; these are saved results.':''}${!ui.connected?' Connection unavailable; saved evidence may be stale.':''}`;
  for (const item of source.cases) {
    const button=node('button',`case-pill ${item.id===view.caseId?'active':''}`,item.id.replace('gsm8k_','#'));
    button.type='button';button.dataset.caseId=item.id;button.setAttribute('aria-pressed',String(item.id===view.caseId));
    if (aligned) {
      const other=b.cases.find(row=>row.id===item.id);
      button.append(node('span','',`A ${item.candidate.passed?'PASS':'FAIL'} / B ${other ? other.candidate.passed?'PASS':'FAIL' : 'UNAVAILABLE'}`));
      button.title='Model A candidate / Model B candidate';
    }
    button.addEventListener('click',()=>{view.caseId=item.id;activateCaseView(item.id);});rail.append(button);
    if (focusedCase===item.id) button.focus({preventScroll:true});
  }
  const chosen=source.cases.find(item=>item.id===view.caseId);
  if (chosen) {
    preview.append(node('strong','',`Selected testcase · ${chosen.id}`),node('p','case-question',chosen.prompt));
    testcaseAnswers(preview,chosen,details,aligned);
    if(expanded)for(const disclosure of preview.querySelectorAll('details[data-answer-disclosure]'))disclosure.open=expanded.has(disclosure.dataset.answerDisclosure);
  }
}

function updateInstalledChoices(provider) {
  const select=byId(`${provider}-model`), value=select.value;
  const models=Object.keys(ui.state.local_runtime?.models || {}).filter(model=>!modelProblem(model)).sort();
  const signature=JSON.stringify([models,value]);
  if (select.dataset.catalogSignature===signature) return;
  select.dataset.catalogSignature=signature;select.replaceChildren();
  if (!models.includes(value)) {const option=node('option','',`${value || 'Choose a model'} · unavailable`);option.value=value;option.disabled=true;select.append(option);}
  for (const model of models) {const option=node('option','',model);option.value=model;select.append(option);}
  select.value=value;
}

function publicVisitor() { return Boolean(ui.state?.access?.enabled && !ui.state.access.operator); }

function renderAccess() {
  const access=ui.state?.access;
  let banner=byId('public-access');
  if(!access?.enabled) {if(banner)banner.remove();return;}
  if(!banner) {
    banner=node('aside','notice');banner.id='public-access';banner.setAttribute('aria-label','Demo access and shared limits');
    document.querySelector('main').prepend(banner);
  }
  banner.replaceChildren();
  if(access.operator) {banner.append(node('strong','','Operator session · advanced actions enabled.'));return;}
  banner.append(node('strong','','Public demo · real model inference on the hosted CPU. '),
    node('span','',access.ready ? `${access.remaining_requests}/${access.policy.daily_requests} shared requests remain today (UTC). One question per model: 2 requests for A or B, 4 for both. ${access.policy.max_output_tokens} output tokens per response; one inference request runs at a time. ` : `${access.error} `),
    node('span','',`Allowance resets ${new Date(access.resets_at_utc).toLocaleString()}. Accepted work reserves its allowance even if it fails. Saved results remain available. `));
  const login=node('a','text-button','Operator sign-in');login.href=access.operator_url;banner.append(login);
}

function applyPublicProfile() {
  if(!publicVisitor() || page!=='compare') return;
  const access=ui.state.access;
  for(const [id,value] of Object.entries({'case-count':access.policy.case_count,'token-cap':access.policy.max_output_tokens,'request-allowance':access.run_limits.max_requests,'prompt-byte-allowance':access.run_limits.max_prompt_bytes,'request-interval':access.run_limits.min_interval_seconds})) {
    byId(id).value=String(value);byId(id).disabled=true;
  }
  for(const provider of providers) {
    byId(`${provider}-model`).value=ui.state.providers[provider].default_model;
    byId(`${provider}-model`).disabled=true;
    byId(`${provider}-migration`).checked=false;
    byId(`${provider}-migration`).disabled=true;
    byId(`${provider}-baseline-config`).hidden=true;
    if(!access.ready || access.remaining_requests<2) byId(`${provider}-run`).disabled=true;
  }
  if(!access.ready || access.remaining_requests<4) byId('run-both').disabled=true;
  byId('advanced-settings').hidden=true;
  byId('runtime-start').hidden=true;
  byId('configure-cases').disabled=true;
  byId('configure-cases').title='Public runs use one question. Inspect any saved set here; advanced sampling requires operator sign-in.';
  byId('run-profile').textContent='Public quick check · one shared question for both models.';
  if(!access.ready || access.remaining_requests<2) byId('run-availability').textContent=access.error || 'Today’s shared allowance is exhausted. Browse saved results or return after the reset time above.';
}

function render() {
  if (!ui.state) return;
  renderAccess();
  byId('global-feedback').textContent=ui.message || '';
  byId('global-feedback').hidden=!ui.message;
  for(const id of ['export-csv','download-pdf','copy-share']) if(byId(id)) byId(id).disabled=ui.state.dashboard_schema!==8;
  if(page!=='compare') {
    byId('server-version-warning').hidden=ui.state.dashboard_schema===8 && ui.state.observability_api_version===1;
    byId('server-version-warning').textContent='Restart the dashboard backend to load the current execution and terminal logging APIs.';
    if(page==='diagnostics') {renderAttempts();renderOutcomeHistory();}
    if(page==='history') window.dashboardAnalytics?.render();
    window.assurancePage?.render(ui.state);
    window.judgePage?.render(ui.state);
    return;
  }
  if (ui.state.dashboard_schema !== 8 || ui.state.observability_api_version!==1 || ui.state.completion_api_version!==1) {
    byId('server-version-warning').hidden=false;
    byId('server-version-warning').textContent='Restart the dashboard backend to load the current completion, execution and terminal logging APIs.';
    byId('run-availability').textContent='Restart your known owning dashboard terminal, or use the current verified port. Current logging/execution APIs are required.';
    for(const id of ['run-both','ollama_a-run','ollama_b-run','configure-cases']) byId(id).disabled=true;
    byId('alignment-status').textContent='Ollama results will load after the server restart. Cloud history remains archived.';
    return;
  }
  const runFeedback=ui.message && /^(Settings need attention:|Run could not start|Could not resume|Cancellation)/.test(ui.message);
  const profile=ui.state.generation_profile;
  if(publicVisitor()) {byId('case-count').value='1';byId('token-cap').value=ui.state.access.policy.max_output_tokens;}
  if(!ui.completionInitialized) {
    byId('token-cap').value=profile.default_output_tokens;
    ui.completionInitialized=true;
  }
  byId('token-cap').max=profile.max_output_tokens;
  byId('completion-profile').textContent=`New runs: worked solution + explicit final answer · ${profile.num_ctx.toLocaleString()} context tokens · ${byId('token-cap').value} output tokens per response · ${profile.response_timeout_seconds}s response deadline. Both models use the same settings. Natural completion and answer correctness are checked separately; old runs retain their original rules.`;
  byId('action-message').textContent=runFeedback ? ui.message : '';
  byId('global-feedback').textContent=runFeedback ? '' : (ui.message || '');
  byId('global-feedback').hidden=!byId('global-feedback').textContent;
  const runtime=ui.state.runtime_control, availableRuntime=ui.state.local_runtime?.available;
  const runtimeButton=byId('runtime-start');
  runtimeButton.hidden=Boolean(availableRuntime) || runtime?.manager==='external';
  runtimeButton.disabled=!ui.connected || !runtime?.supported || runtime.can_start===false || runtime.starting || ui.runtimeSubmitting;
  runtimeButton.textContent=runtime?.starting || ui.runtimeSubmitting ? 'Starting Ollama…' : 'Start Ollama';
  const runtimeOwner=runtime?.manager==='external' ? 'managed by the host service' : runtime?.managed ? 'managed by this dashboard' : 'existing local runtime';
  byId('runtime-status').textContent=!ui.connected ? 'Dashboard connection is unavailable. Select Refresh after its server is running.' : availableRuntime ? `Ollama ${ui.state.local_runtime.runtime_version} is ready · ${runtimeOwner}. Cached models are reused.` : runtime?.starting || ui.runtimeSubmitting ? 'Starting the pinned local runtime. No download or model request is sent.' : runtime?.error || runtime?.message || (runtime?.supported ? 'Ollama is stopped. Start it here to enable the installed models; no generation runs automatically.' : 'This older server has no runtime recovery action. Restart the dashboard to load the current backend.');
  const semantic=ui.state.semantic_readiness;
  byId('science-status').textContent=semantic ? `Descriptive scores only; model ranking not established. Numeric/format rules are active. Historical NLI: precision ${(semantic.precision*100).toFixed(1)}%, false-positive rate ${(semantic.false_positive_rate*100).toFixed(1)}% on ${semantic.heldout_response_count} held-out labeled responses. Semantic release gate: disabled.` : 'Descriptive scores only; model ranking not established. Numeric/format rules are active; no validated semantic release gate.';
  prepareCaseView();renderCaseBrowser();
  for (const provider of providers) {
    updateInstalledChoices(provider);
    const available = ui.state.providers[provider]?.available;
    const installed=!modelProblem(byId(`${provider}-model`).value.trim());
    const badge = byId(`${provider}-key`);
    badge.textContent = !available ? "Ollama unavailable" : installed ? "Model cached locally" : "Model not installed";
    badge.title = "Local runtime status; the selected model and digest are checked before execution.";
    badge.classList.toggle("missing", !available || !installed);
    const button = byId(`${provider}-run`);
    button.disabled = !ui.connected || ui.state.dashboard_schema !== 8 || !available || !installed || ui.state.jobs?.[provider]?.status === "running" || ui.submitting.has(provider);
    button.textContent = ui.submitting.has(provider) ? "Starting…" : ui.state.jobs?.[provider]?.status === "running" ? "Queued / running…" : `Run ${provider === "ollama_a" ? "Model A" : "Model B"}`;
    byId(`${provider}-baseline-model`).disabled = ui.state.jobs?.[provider]?.status === 'running' || ui.submitting.has(provider);
    byId(`${provider}-migration`).disabled = ui.state.jobs?.[provider]?.status === 'running' || ui.submitting.has(provider);
    byId(`${provider}-model`).disabled = ui.state.jobs?.[provider]?.status === "running" || ui.submitting.has(provider);
    const blocked = !ui.connected ? 'Dashboard connection is unavailable; refresh before starting a run.' : !available ? (runtime?.starting ? 'Waiting for local runtime startup.' : 'Ollama is offline. Use Start Ollama above.') : !installed ? `Selected model ${byId(`${provider}-model`).value.trim() || '(empty)'} is not cached. Choose an installed tag or pull it in Ollama.` : "";
    button.title = button.disabled ? (ui.state.dashboard_schema !== 8 ? "Restart the dashboard server." : blocked || "This model slot already has an accepted run.") : "Start real local baseline and candidate inference for this model slot.";
    renderLaunchStatus(provider, blocked);
    renderJob(provider);
    renderPanel(provider);
  }
  byId("run-both").disabled = !ui.connected || ui.state.dashboard_schema !== 8 || providers.some(p => !ui.state.providers[p]?.available || Boolean(modelProblem(byId(`${p}-model`).value.trim())) || ui.state.jobs?.[p]?.status === "running" || ui.submitting.has(p));
  const busy = providers.some(p => ui.state.jobs?.[p]?.status === "running" || ui.submitting.has(p));
  byId('configure-cases').disabled=busy || !ui.connected || ui.state.dashboard_schema!==8 || ui.state.observability_api_version!==1;
  byId('run-profile').textContent=Number(byId('case-count').value)===EASY_CASE_PRESET.count && byId('selection-seed').value===EASY_CASE_PRESET.seed
    ? 'Easy testcases · five sourced multi-step questions.' : 'Standard selection · same questions for both models.';
  for (const id of ["case-count", "selection-seed", "token-cap","request-allowance","prompt-byte-allowance","request-interval"]) byId(id).disabled = busy;
  byId("run-availability").textContent = ui.state.dashboard_schema !== 8 ? "Restart the server to enable live execution." : busy ? "Shared settings are locked during execution. The other model slot can still run with the same settings; progress is below." : providers.some(p=>!ui.state.providers[p]?.available) ? "Start Ollama locally to enable inference. No cloud API keys are used." : "Submits both model comparisons. One inference worker runs them sequentially; progress and errors stay separate.";
  if(!busy && !availableRuntime) byId('run-availability').textContent=runtime?.starting ? 'Waiting for Ollama to become ready.' : 'Start the local runtime above before sending model requests.';
  if(!busy && ui.state.local_runtime?.available && providers.some(p=>!ui.state.local_runtime.models[byId(`${p}-model`).value.trim()])) byId('run-availability').textContent='The selected model is not in this runtime catalog. Choose an installed tag or explicitly install it; no automatic download is attempted.';
  updateRequestCount();
  const alignment = byId("alignment-status");
  alignment.className = "";
  if (pairAligned()) {
    const count = ui.details.ollama_a.summary.case_count;
    const cap = ui.details.ollama_a.summary.max_output_tokens;
    const setName=caseProfile(ui.details.ollama_a.summary)==='easy'?'Easy testcases':'Testcases';
    alignment.textContent = `Showing ${setName} · ${count} shared question${count===1?'':'s'} · matched source and test settings${Number.isInteger(cap)?'':' · request cap unknown'}`;
    alignment.classList.add("match");
  } else if (ui.details.ollama_a && ui.details.ollama_b) {
    alignment.textContent = "Runs differ in cases or instructions. Select matching runs before reading scores side by side.";
    alignment.classList.add("mismatch");
  } else {
    alignment.textContent = ui.message || "Run each model slot or choose two saved runs to compare.";
  }
  renderPairEvidence();
  applyPublicProfile();
}

function renderAttempts() {
  const attempts = byId("attempt-history");
  attempts.replaceChildren();
  for (const attempt of ui.state.attempts || []) {
    const outcome = attempt.outcome;
    attempts.append(node("p", "", `${attempt.provider} · ${attempt.model} · ${new Date(attempt.started_at_utc).toLocaleString()} · ${outcome?.label || (attempt.status === "gate_failed" ? "Evaluation failed" : attempt.status === "error" ? "Technical error" : attempt.status)}${outcome?.origin_label ? ` · ${outcome.origin_label}` : ""}${attempt.error ? ` · ${attempt.error}` : ""} · ${attempt.id}`));
  }
  if (!attempts.children.length) attempts.append(node("p", "empty-state", "No recorded attempts yet."));
}

function updateRequestCount() {
  const requests = Number(byId("case-count").value) * 2;
  byId("call-count").textContent = `${requests} requests per model · ${requests * 2} for both`;
}

function modelProblem(value) {
  if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$/.test(value) || value.includes(':cloud') || value.includes('-cloud')) return 'Use an installed local model tag (letters, digits, dot, underscore, colon or hyphen); cloud/repository IDs are disabled.';
  if (!ui.state?.model_roles) return 'Restart the dashboard backend to load model-role enforcement.';
  const role=ui.state.model_roles.models.find(item=>item.tag===value);
  if (!role || role.role!=='generator') return `Model ${value} is not an approved generator; the dedicated judge cannot generate comparison answers.`;
  if (!role.eligible) return role.reason;
  if (!ui.state?.local_runtime?.models?.[value]) return `Model ${value} is not installed. Choose a cached local tag or pull it in Ollama.`;
  return '';
}

function revealInvalid(field) {
  for (let parent=field.parentElement; parent; parent=parent.parentElement) if (parent.tagName==='DETAILS') parent.open=true;
  field.scrollIntoView({behavior:'smooth',block:'center'});
  field.focus();
  field.reportValidity();
}

function validateRunSettings(selectedProviders) {
  const fields = [byId('case-count'),byId('selection-seed'),byId('token-cap'),byId('request-allowance'),byId('prompt-byte-allowance'),byId('request-interval')];
  for (const provider of selectedProviders) {
    fields.push(byId(`${provider}-model`));
    if (byId(`${provider}-migration`).checked) fields.push(byId(`${provider}-baseline-model`));
  }
  for (const field of fields) field.setCustomValidity('');
  const seed=byId('selection-seed');
  seed.setCustomValidity(/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(seed.value.trim()) ? '' : 'Enter a seed of 1–64 letters, digits, dots, underscores or hyphens, starting with a letter or digit.');
  // Shared inputs may be disabled while the other slot runs; validate their values explicitly.
  for (const [id,min,max] of [['case-count',1,8],['token-cap',32,ui.state.generation_profile.max_output_tokens],['request-allowance',2,64],['prompt-byte-allowance',1,1048576],['request-interval',0,60]]) {
    const field=byId(id), value=Number(field.value);
    field.setCustomValidity(field.value.trim()!=='' && Number.isInteger(value) && value>=min && value<=max ? '' : `${field.labels[0]?.textContent.trim() || id}: enter a whole number from ${min} to ${max}.`);
  }
  const allowance=byId('request-allowance');
  if (Number(allowance.value)<Number(byId('case-count').value)*2) allowance.setCustomValidity('Request allowance must cover baseline and candidate for every case. Reduce Cases or increase Max requests per model.');
  for (const provider of selectedProviders) {
    const candidate=byId(`${provider}-model`), baseline=byId(`${provider}-baseline-model`);
    candidate.setCustomValidity(modelProblem(candidate.value.trim()));
    baseline.setCustomValidity('');
    if (byId(`${provider}-migration`).checked) baseline.setCustomValidity(modelProblem(baseline.value.trim()) || (baseline.value.trim()===candidate.value.trim() ? 'Choose different baseline and candidate model tags, or turn off Compare different models to test a prompt change.' : ''));
  }
  for (const field of fields) field.setAttribute('aria-invalid',String(!field.validity.valid));
  const invalid=fields.find(field=>!field.validity.valid);
  if (invalid) {
    const message=`Settings need attention: ${invalid.validationMessage}`;
    ui.message=message;
    for (const provider of selectedProviders) ui.launchErrors[provider]=message;
    render(); revealInvalid(invalid); return false;
  }
  return true;
}

function runRequest(provider) {
  const count=Number(byId('case-count').value), cap=Number(byId('token-cap').value);
  const model=byId(`${provider}-model`).value.trim();
  if(publicVisitor()) return {provider,model:ui.state.providers[provider].default_model,case_count:ui.state.access.policy.case_count,selection_seed:byId('selection-seed').value.trim(),max_output_tokens:ui.state.access.policy.max_output_tokens,limits:ui.state.access.run_limits};
  return {provider,model,case_count:count,selection_seed:byId('selection-seed').value.trim(),max_output_tokens:cap,
    limits:{max_requests:Number(byId('request-allowance').value),max_prompt_bytes:Number(byId('prompt-byte-allowance').value),max_reserved_output_tokens:Number(byId('request-allowance').value)*cap,min_interval_seconds:Number(byId('request-interval').value)},
    ...(byId(`${provider}-migration`).checked ? {baseline_model:byId(`${provider}-baseline-model`).value.trim(),candidate_model:model} : {})};
}

function renderLaunchStatus(provider, blocked='') {
  const target=byId(`${provider}-launch-status`), job=ui.state?.jobs?.[provider];
  let text=blocked || 'Ready · real local inference; one baseline and one candidate per case.', kind=blocked ? 'blocked' : 'ready';
  if (ui.submitting.has(provider)) {text='Submitting request… waiting for the server to accept this comparison.';kind='running';}
  else if (ui.launchErrors[provider]) {text=ui.launchErrors[provider];kind='blocked';}
  else if (job && !blocked) {
    const saved=(job.progress?.baseline ?? 0)+(job.progress?.candidate ?? 0), total=job.case_count*2;
    if (job.status==='running') {const elapsed=Math.max(0,Math.floor((Date.now()-Date.parse(job.started_at_utc))/1000));text=`${executionPhaseLabel(job)} · ${saved}/${total} responses saved · ${Number.isFinite(elapsed)?elapsed:0}s since accepted. ${job.execution_phase==='inference'?'Cached-weight loading, runtime warm-up and configured request pacing are included.':''}`;kind='running';}
    else if (['passed','gate_failed'].includes(job.status)) {text=`Latest run completed · ${job.progress?.total ?? total}/${total} responses saved · Evaluation ${job.status==='passed'?'PASS':'FAIL'}. ${job.status==='gate_failed'?'Inspect the rule failures in results.':'All configured rules passed.'}`;kind='complete';}
    else {text=job.outcome?.kind==='cancelled' ? 'Stopped · saved responses retained. Resume is available in results when recovery is valid.' : `Technical error · ${job.error || 'See results for diagnostic details.'}`;kind='blocked';}
    target.title=`Latest accepted run: ${job.id}`;
  }
  target.textContent=text;target.dataset.state=kind;
}

async function submitRun(request) {
  const provider=request.provider;
  try {
    const job=await api('/api/runs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(request)});
    ui.acceptedJobs[provider]=job;
    ui.state.jobs ||= {}; ui.state.jobs[provider]=job;
    render();
    await refresh();
  } catch(error) {
    ui.launchErrors[provider]=`Run could not start: ${error.message}`;
    ui.message=ui.launchErrors[provider];
  } finally {ui.submitting.delete(provider);render();}
}

async function startRuns(selectedProviders) {
  if (!ui.connected) {ui.message='Run could not start: verify the dashboard connection with Refresh first.';render();return;}
  if (selectedProviders.some(provider=>ui.submitting.has(provider) || ui.state?.jobs?.[provider]?.status==='running')) return;
  // Validate and snapshot every selected slot before either submission locks shared controls.
  if (!validateRunSettings(selectedProviders)) return;
  const requests=selectedProviders.map(runRequest);
  for (const provider of selectedProviders) {ui.submitting.add(provider);delete ui.launchErrors[provider];}
  ui.message=null;render();
  await Promise.allSettled(requests.map(submitRun));
  await refresh();
}

async function startRun(provider) { return startRuns([provider]); }

async function resumeRun(provider, runId, additionalRequests=0) {
  if (!ui.connected) {ui.message='Could not resume: verify the dashboard connection with Refresh first.';render();return;}
  if (ui.submitting.has(provider)) return;
  try {
    ui.submitting.add(provider);
    ui.message = null;
    render();
    await api("/api/resume",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({run_id:runId,additional_requests:additionalRequests})});
    await refresh();
  } catch (error) {
    ui.message = `Could not resume ${provider}: ${error.message}`;
  } finally { ui.submitting.delete(provider); render(); }
}

function renderOutcomeHistory() {
  if (!ui.state || !byId("evaluation-failure-history")) return;
  const filters = ["quality-failure-provider","technical-error-provider","technical-error-origin"].map(id=>byId(id).value);
  const signature = JSON.stringify([ui.state.runs, ui.state.attempts, filters]);
  if (ui.outcomeSignature === signature) return;
  ui.outcomeSignature = signature;
  const scrolls = ["evaluation-failure-history","technical-error-history"].map(id=>byId(id).scrollTop);
  const failed = ui.state.runs.filter(run => !run.gate_passed && providers.includes(run.provider));
  const errors = (ui.state.attempts || []).filter(attempt => attempt.status === "error" && attempt.outcome?.kind !== 'cancelled' && providers.includes(attempt.provider));
  const qualityCounts = byId("evaluation-failure-counts");
  const errorCounts = byId("technical-error-counts");
  qualityCounts.replaceChildren(); errorCounts.replaceChildren();
  for (const provider of providers) {
    const title = provider === "ollama_a" ? "Model A" : "Model B";
    qualityCounts.append(node("span", "quality-counter", `${title}: ${failed.filter(run=>run.provider===provider).length} evaluation failures`));
    const rows = errors.filter(attempt=>attempt.provider===provider);
    const counts = ["external","internal","unclassified"].map(origin=>rows.filter(row=>(row.outcome?.origin || "unclassified")===origin).length);
    errorCounts.append(node("span", "error-counter", `${title}: ${rows.length} technical errors · ${counts[0]} external / ${counts[1]} internal / ${counts[2]} unclassified`));
  }
  const quality = byId("evaluation-failure-history");
  quality.replaceChildren();
  const providerFilter = byId("quality-failure-provider").value;
  for (const run of failed.filter(run=>!providerFilter || run.provider===providerFilter)) {
    const card = node("div", "outcome-record evaluation-failure");
    card.append(node("strong", "", `EVALUATION FAIL · ${run.provider} · ${run.model}`),
      node("p", "", `${new Date(run.captured_at_utc).toLocaleString()} · ${run.candidate_passed}/${run.case_count} candidate case${run.case_count===1?'':'s'} passed · scoring completed`));
    const rules = node("ul");
    for (const reason of run.gate_reasons) rules.append(node("li", "", reason));
    card.append(rules,node("small", "", `Run: ${run.id}`));
    const view = node("a", "text-button", "View evaluation and case answers");
    const parameters=new URLSearchParams({[run.provider]:run.id});
    const peer=ui.state.runs.find(item=>item.provider!==run.provider && cohortKey(item)===cohortKey(run));
    if(peer)parameters.set(peer.provider,peer.id);
    view.href=`/compare?${parameters.toString()}#comparison-results`;
    card.append(view); quality.append(card);
  }
  if (!quality.children.length) quality.append(node("p", "empty-state", "No evaluation failures in this provider selection."));
  const technical = byId("technical-error-history");
  technical.replaceChildren();
  const errorProvider = byId("technical-error-provider").value;
  const originFilter = byId("technical-error-origin").value;
  for (const attempt of errors.filter(row=>(!errorProvider || row.provider===errorProvider) && (!originFilter || (row.outcome?.origin || "unclassified")===originFilter))) {
    const facts = attempt.failure;
    const card = node("div", "outcome-record technical-error");
    card.append(node("strong", "", `TECHNICAL ERROR · ${attempt.provider} · ${attempt.model}`),
      node("p", "", attempt.outcome?.origin_label || "Origin not established by recorded evidence"),
      node("p", "", facts?.message || attempt.error || "Cause was not recorded."),
      node("p", "", `${new Date(attempt.started_at_utc).toLocaleString()} · ${attempt.evaluation_available ? "Saved evaluation available; its rule verdict is independent." : "No completed evaluation available; excluded from evaluation score denominators."}`));
    if (facts) card.append(node("p", "", `Category: ${facts.category}${facts.http_status ? ` · HTTP ${facts.http_status}` : ""}${facts.stage ? ` · Stage: ${facts.stage}` : ""}${facts.case_id ? ` · Case: ${facts.case_id}` : ""}`));
    card.append(node("small", "", `Run: ${attempt.id}`));
    technical.append(card);
  }
  if (!technical.children.length) technical.append(node("p", "empty-state", "No technical errors in this provider/origin selection."));
  quality.scrollTop = scrolls[0]; technical.scrollTop = scrolls[1];
}

function revealHashTarget() {
  let id;try {id=decodeURIComponent(location.hash.slice(1));}catch {return;}
  const target=byId(id);
  if (target) {
    for (let parent=target;parent;parent=parent.parentElement) if (parent.tagName==='DETAILS') parent.open=true;
    requestAnimationFrame(()=>target.scrollIntoView({block:'start'}));
  }

}

function bind() {
  const oldHash=location.hash;
  if(page==='compare' && ['#analytics','#comparison-history'].includes(oldHash)) {location.replace('/history'+location.search+oldHash);return;}
  if(page==='compare' && ['#outcomes','#legacy-archive'].includes(oldHash)) {location.replace('/diagnostics'+location.search+oldHash);return;}
  byId('refresh-data').addEventListener('click',()=>refresh());
  window.addEventListener('hashchange',revealHashTarget);
  if(page!=='compare') {
    if(page==='diagnostics') for(const id of ['quality-failure-provider','technical-error-provider','technical-error-origin'])byId(id).addEventListener('change',renderOutcomeHistory);
    refresh();setInterval(refresh,5000);revealHashTarget();return;
  }
  byId('runtime-start').addEventListener('click',async()=>{
    if (!ui.connected || ui.runtimeSubmitting || !ui.state?.runtime_control?.supported) return;
    ui.runtimeSubmitting=true;ui.message=null;render();
    try {await api('/api/runtime/start',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refresh();}
    catch(error) {ui.message=`Local runtime could not start: ${error.message}`;}
    finally {ui.runtimeSubmitting=false;render();}
  });
  for (const link of document.querySelectorAll('a[href^="#"]')) link.addEventListener('click',()=>requestAnimationFrame(revealHashTarget));
  revealHashTarget();
  byId(CASE_BROWSER_IDS.select).addEventListener('change',async event=>{
    if(!event.target.value)return;
    ui.caseView.selected=JSON.parse(event.target.value);ui.caseView.caseId=null;
    await activateCaseView();
  });
  byId('configure-cases').addEventListener('click',()=>{
    if(!ui.connected || providers.some(p=>ui.submitting.has(p) || ui.state?.jobs?.[p]?.status==='running'))return;
    const source=providers.map(p=>ui.state.runs.find(r=>r.id===ui.caseView.selected?.[p])).find(Boolean);
    const count=source?.case_count ?? EASY_CASE_PRESET.count,seed=source?.seed ?? EASY_CASE_PRESET.seed;
    if(!Number.isInteger(count) || count<1 || count>8){ui.message='This saved set is larger than the browser run limit. Choose1–8questions below or use the CLI.';render();return;}
    if(![...byId('case-count').options].some(option=>option.value===String(count))){const option=node('option','',`${count} · selected saved set`);option.value=String(count);byId('case-count').append(option);}
    byId('case-count').value=String(count);byId('selection-seed').value=seed;byId('request-allowance').value=String(2*count);
    clearSettingsFeedback();render();byId('run-workspace').scrollIntoView({block:'start'});byId('case-count').focus({preventScroll:true});
  });

  byId("run-both").addEventListener("click", async () => {
    await startRuns(providers);
  });
  for (const provider of providers) {
    byId(`${provider}-run`).addEventListener("click", () => startRun(provider));
    byId(`${provider}-history`).addEventListener("change", event => {
      ui.selected[provider] = event.target.value;
      ui.details[provider] = null;
      loadSelected(provider);
    });
  }
  function clearSettingsFeedback() {
    for (const id of ['selection-seed','token-cap','request-allowance','prompt-byte-allowance','request-interval',...providers.flatMap(p=>[`${p}-model`,`${p}-baseline-model`])]) {byId(id).setCustomValidity('');byId(id).removeAttribute('aria-invalid');}
    for (const provider of providers) if (ui.launchErrors[provider]?.startsWith('Settings need attention:')) delete ui.launchErrors[provider];
    if (ui.message?.startsWith('Settings need attention:')) ui.message=null;
  }
  byId('case-count').addEventListener('change',()=>{byId('request-allowance').value=Number(byId('case-count').value)*2;clearSettingsFeedback();render();});
  for (const provider of providers) byId(`${provider}-migration`).addEventListener('change',event=>{byId(`${provider}-baseline-config`).hidden=!event.target.checked;clearSettingsFeedback();render();});
  for (const id of ['selection-seed','token-cap','request-allowance','prompt-byte-allowance','request-interval',...providers.flatMap(p=>[`${p}-model`,`${p}-baseline-model`])]) byId(id).addEventListener('input',()=>{clearSettingsFeedback();render();});
  refresh();
  setInterval(refresh, 5000);
}

window.dashboardBridge = {
  request: api,
  isConnected: () => ui.connected && ui.state?.observability_api_version===1,
  getState: () => ui.state,
  getDetails: () => ui.details,
  getCaseId: () => ui.caseId,
  selectCase: id => { ui.caseId = id; render(); },
  getSelected: () => ({...ui.selected}),
  getRun: id => api(`/api/runs/${encodeURIComponent(id)}`),
  selectRun: (provider, id) => {
    ui.selected[provider] = id;
    ui.details[provider] = null;
    return loadSelected(provider);
  },
  refresh,
  message: value => { ui.message = value; render(); },
};

bind();

"use strict";

/* All figures in this view come from /api/state and verified /api/runs/{id} artifacts. */
const bridge = window.dashboardBridge;
const $ = id => document.getElementById(id);
const el = (tag, className = "", value = "") => {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (value !== "") item.textContent = String(value);
  return item;
};
const svgEl = (tag, attrs = {}) => {
  const item = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) item.setAttribute(key, String(value));
  return item;
};
const pct = (a, b) => b ? 100 * a / b : null;
const fmtPct = value => value === null ? "—" : `${value.toFixed(1)}%`;
const fmtPp = value => value === null ? "No prior data" : `${value > 0 ? "+" : ""}${value.toFixed(1)} pp vs previous`;
const localISO = date => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
const shiftDate = (iso, days) => {
  const date = new Date(`${iso}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
};
const daysInclusive = (start, end) => Math.round((Date.parse(`${end}T00:00:00Z`) - Date.parse(`${start}T00:00:00Z`)) / 86400000) + 1;
const runDay = run => localISO(new Date(run.captured_at_utc));
const runLabel = run => `${new Date(run.captured_at_utc).toLocaleString()} · ${run.provider} · ${run.model} · ${run.case_count} case${run.case_count===1?'':'s'} · ${run.gate_passed ? "EVALUATION PASS" : "EVALUATION FAIL"}`;
const aggregate = runs => ({
  runs: runs.length,
  gates: runs.filter(run => run.gate_passed).length,
  cases: runs.reduce((sum, run) => sum + run.case_count, 0),
  correct: runs.reduce((sum, run) => sum + run.candidate_passed, 0),
  failures: runs.reduce((sum, run) => sum + run.new_failures.length, 0),
});

const analytics = {
  current: null, previous: null, noteRun: null, pending: new Map(), details: new Map(),
  error: null, initialized: false, lastHistoryKey: "", selectedHistoryCase: null,
  shareSelection: null, shareRestored: false, lastSeenJob: null,
};

function readFilters() {
  return {start: $("range-start").value, end: $("range-end").value,
    modelA: $("filter-ollama_a-model").value, modelB: $("filter-ollama_b-model").value,
    scope: $("filter-scope").value,
    gate: $("filter-gate").value};
}

function filterRuns(runs, filters, start = filters.start, end = filters.end) {
  return runs.filter(run => runDay(run) >= start && runDay(run) <= end &&
    (!(run.provider === "ollama_a" ? filters.modelA : filters.modelB) ||
      run.model === (run.provider === "ollama_a" ? filters.modelA : filters.modelB)) &&
    (!filters.gate || (run.gate_passed ? "pass" : "fail") === filters.gate));
}

// BEGIN PURE PROVIDER STATISTICS: measured inputs only; no generated responses.
function cohortKey(run) { return JSON.stringify([run.alignment, run.max_output_tokens ?? "unknown",run.comparison_kind || "prompt_change",run.generation_contract_sha256 || null]); }
function commonCohorts(runs, scope) {
  const groups = new Map();
  for (const run of runs) {
    if (!Number.isInteger(run.max_output_tokens)) continue;
    const key = cohortKey(run);
    if (!groups.has(key)) groups.set(key, {ollama_a: [], ollama_b: []});
    groups.get(key)[run.provider].push(run);
  }
  const balanced = []; let shared = 0;
  for (const group of groups.values()) {
    const n = Math.min(group.ollama_a.length, group.ollama_b.length);
    if (n) shared++;
    for (const provider of ["ollama_a","ollama_b"]) balanced.push(...group[provider].sort((a,b)=>Date.parse(b.captured_at_utc)-Date.parse(a.captured_at_utc)).slice(0,n));
  }
  const kept = scope === "all" ? runs : balanced.sort((a,b)=>Date.parse(b.captured_at_utc)-Date.parse(a.captured_at_utc));
  return {runs: kept, excluded: runs.length - kept.length, shared};
}
function wilson95(successes, count) {
  if (!count) return null;
  const z = 1.959963984540054, z2 = z * z, p = successes / count, denominator = 1 + z2 / count;
  const center = (p + z2 / (2 * count)) / denominator;
  const radius = z * Math.sqrt(p * (1 - p) / count + z2 / (4 * count * count)) / denominator;
  return [Math.max(0, center - radius), Math.min(1, center + radius)];
}
function exactDiscordantP(modelAOnly, modelBOnly) {
  const n = modelAOnly + modelBOnly;
  if (!n) return 1;
  let term = 2 ** -n, total = term;
  for (let k = 1; k <= Math.min(modelAOnly, modelBOnly); k++) { term *= (n - k + 1) / k; total += term; }
  return Math.min(1, 2 * total);
}
function pairedOutcomes(a, b) {
  const other = new Map(b.cases.map(item => [item.id, item]));
  const counts = {bothCorrect: 0, modelAOnly: 0, modelBOnly: 0, bothFailed: 0};
  for (const item of a.cases) {
    const match = other.get(item.id);
    if (!match || item.expected !== match.expected || item.prompt !== match.prompt) throw new Error("Source cases or labels differ");
    const x = item.candidate.passed, y = match.candidate.passed;
    counts[x && y ? "bothCorrect" : x ? "modelAOnly" : y ? "modelBOnly" : "bothFailed"]++;
  }
  if (a.cases.length !== b.cases.length) throw new Error("Case coverage differs");
  return {...counts, n: a.cases.length, p: exactDiscordantP(counts.modelAOnly, counts.modelBOnly)};
}
// END PURE PROVIDER STATISTICS

function updateModelOptions(runs) {
  for (const provider of ["ollama_a", "ollama_b"]) {
    const select = $(`filter-${provider}-model`), selected = select.value;
    const models = [...new Set(runs.filter(run => run.provider === provider).map(run => run.model))].sort();
    const signature = JSON.stringify(models);
    if (select.dataset.modelsSignature === signature) continue;
    select.dataset.modelsSignature = signature;
    select.replaceChildren();
    const all = el("option", "", `All ${provider === "ollama_a" ? "Model A" : "Model B"} models`); all.value = ""; select.append(all);
    for (const model of models) { const option = el("option", "", model); option.value = model; select.append(option); }
    select.value = models.includes(selected) ? selected : "";
  }
}

function sparkline(values, limits = null) {
  const svg = svgEl("svg", {viewBox: "0 0 112 34", role: "img", "aria-label": "Trend for this date range"});
  const points = values.map((value, index) => value === null ? null : [3 + index * 106 / Math.max(1, values.length - 1), value]);
  const valid = points.filter(Boolean);
  if (!valid.length) { svg.setAttribute("aria-label", "No trend data"); return svg; }
  const low = limits ? limits[0] : Math.min(...valid.map(point => point[1]));
  const high = limits ? limits[1] : Math.max(...valid.map(point => point[1]));
  const y = value => 30 - (high === low ? 0.5 : (value - low) / (high - low)) * 24;
  let path = "";
  points.forEach(point => { if (point) path += `${path && points[points.indexOf(point) - 1] ? " L" : " M"}${point[0].toFixed(1)} ${y(point[1]).toFixed(1)}`; });
  svg.append(svgEl("path", {d: path, fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round"}));
  const last = valid.at(-1); svg.append(svgEl("circle",{cx:last[0],cy:y(last[1]),r:2.5,fill:"currentColor"}));
  return svg;
}

function renderKpis(current, previous, filters) {
  const target = $("kpi-grid"); target.replaceChildren();
  const definitions = [
    {label: "Verified runs", metric: list => list.length, rate: false, denominator: x => x.runs,
      help: "Actual completed runs per provider. Repetition counts can differ; none are invented."},
    {label: "Evaluation pass rate", metric: list => pct(aggregate(list).gates, list.length), rate: true, denominator: x => x.runs,
      help: "Passing gates / completed runs for each provider, with its own explicit denominator."},
    {label: "Candidate rule pass rate", metric: list => pct(aggregate(list).correct, aggregate(list).cases), rate: true, denominator: x => x.cases,
      help: "Candidate numeric-and-format rule passes / captured cases for each provider. Repeated captures are descriptive; see selected-pair uncertainty below."},
    {label: "New failures", metric: list => aggregate(list).failures, rate: false, denominator: x => x.cases,
      help: "Baseline-pass/candidate-fail cases, per provider. Lower is better; repeated-run counts are shown."},
  ];
  const dates = Array.from({length: Math.min(daysInclusive(filters.start, filters.end), 60)}, (_, index) => shiftDate(filters.end, index - Math.min(daysInclusive(filters.start, filters.end), 60) + 1));
  for (const definition of definitions) {
    const card = el("article", "kpi-card comparative-kpi"); card.title = definition.help;
    card.append(el("span", "kpi-label", definition.label));
    const daily = providers.map(provider => dates.map(date => {
      const list = current.filter(run => run.provider === provider && runDay(run) === date);
      return list.length ? definition.metric(list) : null;
    }));
    const max = Math.max(1, ...daily.flat().filter(value => value !== null));
    providers.forEach((provider, index) => {
      const nowRuns = current.filter(run => run.provider === provider), priorRuns = previous.filter(run => run.provider === provider);
      const now = aggregate(nowRuns), value = nowRuns.length ? definition.metric(nowRuns) : null;
      const before = priorRuns.length ? definition.metric(priorRuns) : null;
      const delta = value === null || before === null ? "No comparable period" : definition.rate ? fmtPp(value - before) : `${value - before >= 0 ? "+" : ""}${value - before} vs previous`;
      const row = el("div", `provider-kpi-row ${provider}`);
      const text = el("div");
      text.append(el("span", "provider-name", provider === "ollama_a" ? "Model A" : "Model B"),
        el("strong", "kpi-value", value === null ? "Unavailable" : definition.rate ? fmtPct(value) : String(value)),
        el("span", "kpi-delta", delta),
        el("small", "", nowRuns.length ? `${now.runs} run${now.runs===1?'':'s'} · ${now.cases} case${now.cases===1?'':'s'} · ${[...new Set(nowRuns.map(run=>run.model))].join(", ")}` : "No matching verified runs"));
      row.append(text, sparkline(daily[index], [0, definition.rate ? 100 : max])); card.append(row);
    });
    target.append(card);
  }
}

function selectEvidence(run) {
  bridge.selectRun(run.provider, run.id);
  const peer = filterRuns(bridge.getState().runs, readFilters()).find(item => item.provider !== run.provider && cohortKey(item) === cohortKey(run));
  if (peer) bridge.selectRun(peer.provider, peer.id);
  analytics.current = run.id;
  analytics.previous = null;
  renderHistoryOptions();
  const investigator = document.querySelector(".history-investigator"); investigator.open = true;
  investigator.scrollIntoView({behavior: "smooth", block: "start"});
}

function renderTrend(runs) {
  const target = $("trend-chart");
  const focusedRun = target.contains(document.activeElement) ? document.activeElement.dataset.runId : null;
  target.replaceChildren(); target.className = "chart-body trend-scroll";
  if (!runs.length) { target.append(el("p", "empty-state", "Model A: unavailable · Model B: unavailable. No common verified data matches this selection.")); return; }
  const svg = svgEl("svg", {viewBox: "0 0 640 236", role: "img", "aria-label": "Candidate pass rate by captured run; click a point to inspect its evidence"});
  for (const value of [0, 50, 100]) {
    const y = 196 - value * 1.6;
    svg.append(svgEl("line", {x1: 42, y1: y, x2: 620, y2: y, stroke: "#dce4e8", "stroke-width": 1}));
    const label = svgEl("text", {x: 34, y: y + 4, "text-anchor": "end", fill: "#657681", "font-size": 11}); label.textContent = `${value}%`; svg.append(label);
  }
  const sorted = [...runs].sort((a, b) => Date.parse(a.captured_at_utc) - Date.parse(b.captured_at_utc));
  // Run order is categorical: dense real timestamps must not hide peer points.
  const rank = new Map(sorted.map((run,index)=>[run.id,index]));
  const x = run => sorted.length===1 ? 330 : 46 + 568 * rank.get(run.id) / (sorted.length-1);
  svg.style.minWidth = `${Math.max(300,sorted.length*32+90)}px`;
  svg.style.width = '100%';
  for (const provider of ["ollama_a", "ollama_b"]) {
    const series = sorted.filter(run => run.provider === provider);
    if (!series.length) continue;
    const color = provider === "ollama_a" ? "#087e7a" : "#6552a4";
    const d = series.map((run, index) => `${index ? "L" : "M"}${x(run).toFixed(1)} ${(196 - pct(run.candidate_passed, run.case_count) * 1.6).toFixed(1)}`).join(" ");
    svg.append(svgEl("path", {d, fill: "none", stroke: color, "stroke-width": 2.5, "stroke-linecap": "round", "stroke-linejoin": "round"}));
    for (const run of series) {
      const point = svgEl("circle", {cx: x(run), cy: 196 - pct(run.candidate_passed, run.case_count) * 1.6, r: 6, fill: color, stroke: color, "stroke-opacity": 0, "stroke-width": 12, tabindex: 0, role: "button", "data-run-id": run.id, "aria-label": `${runLabel(run)}, candidate ${run.candidate_passed}/${run.case_count}`});
      const title = svgEl("title"); title.textContent = `${runLabel(run)} · candidate ${run.candidate_passed}/${run.case_count} (${fmtPct(pct(run.candidate_passed, run.case_count))})`; point.append(title);
      point.addEventListener("click", () => selectEvidence(run));
      point.addEventListener("keydown", event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); selectEvidence(run); } });
      svg.append(point);
    }
  }
  target.append(svg,el("p","chart-caveat","Chronological run order · equal spacing, not elapsed time. Hover or focus a point for its captured timestamp."));
  if (focusedRun) [...svg.querySelectorAll("circle[data-run-id]")].find(point => point.dataset.runId === focusedRun)?.focus({preventScroll: true});
  const legend = el("div", "chart-legend"); legend.append(el("span", "legend-ollama_a", "● Model A"), el("span", "legend-router", "● Model B")); target.append(legend);
  for (const provider of providers) if (!runs.some(run => run.provider === provider)) target.append(el("p","chart-caveat",`${provider === "ollama_a" ? "Model A" : "Model B"}: no matching trend data.`));
}

function renderProviderBreakdown(runs) {
  const target = $("provider-chart"); target.replaceChildren(); target.className = "chart-body";
  for (const provider of ["ollama_a", "ollama_b"]) {
    const group = runs.filter(run => run.provider === provider);
    const totals = aggregate(group);
    const button = el("button", `breakdown-row ${provider}`); button.type = "button"; button.disabled = !group.length;
    button.title = "Select the latest included run for this provider; both providers remain visible.";
    const heading = el("span", "breakdown-label", provider === "ollama_a" ? "Model A" : "Model B");
    button.append(heading);
    for (const [label, correct] of [["Baseline", group.reduce((sum, run) => sum + run.baseline_passed, 0)], ["Candidate", totals.correct]]) {
      const rate = pct(correct, totals.cases), bar = el("span", "provider-bar");
      bar.append(el("span", "", `${label}: ${totals.cases ? `${correct}/${totals.cases} · ${fmtPct(rate)}` : "Unavailable"}`));
      const track = el("span", "breakdown-track"), fill = el("span", `breakdown-fill ${label.toLowerCase()}`); fill.style.width = `${rate ?? 0}%`; track.append(fill);
      bar.append(track); button.append(bar);
    }
    button.append(el("small", "", group.length ? `${totals.runs} real runs · select latest evidence` : "No matching captured data for this provider"));
    button.addEventListener("click", () => selectEvidence([...group].sort((a,b) => Date.parse(b.captured_at_utc)-Date.parse(a.captured_at_utc))[0]));
    target.append(button);
  }
  target.append(el("p", "chart-caveat", "Repeated-run accuracy is descriptive. Model colors stay consistent across the dashboard; uncertainty below uses one selected run per provider."));
}

function intervalLabel(k, n) {
  const range = wilson95(k, n);
  return range ? `${(100 * range[0]).toFixed(1)}–${(100 * range[1]).toFixed(1)}%` : "Unavailable";
}

function medianLatency(item, version) {
  if (!item) return null;
  const values = item.cases.map(row => row[version].latency_ms).sort((a,b) => a-b);
  return values.length % 2 ? values[Math.floor(values.length / 2)] : (values[values.length / 2 - 1] + values[values.length / 2]) / 2;
}

function comparisonTable(rows) {
  const wrap = el("div", "table-scroll"), table = el("table", "provider-matrix"), head = el("thead"), tr = el("tr");
  for (const label of ["Metric", "Model A", "Model B"]) tr.append(el("th", "", label));
  head.append(tr); table.append(head); const body = el("tbody");
  for (const row of rows) { const r = el("tr"); row.forEach(value => r.append(el("td", "", value ?? "Unavailable"))); body.append(r); }
  table.append(body); wrap.append(table); return wrap;
}

function renderPairEvidence() {
  const target = $("pair-evidence"); if(!target)return; target.replaceChildren(); target.className = "pair-evidence";
  const pair = bridge.getDetails(), items = providers.map(provider => pair[provider]), summaries = items.map(item => item?.summary);
  const row = (label, get) => [label, ...items.map(item => item ? get(item) : "No verified run selected")];
  const accuracy = (item, version) => `${item.summary[`${version}_passed`]}/${item.summary.case_count} · ${fmtPct(pct(item.summary[`${version}_passed`], item.summary.case_count))}`;
  target.append(comparisonTable([
    row("Selected model", item => item.summary.model), row("Run ID", item => item.summary.id),
    row("Downloaded model digest", item => item.summary.local_runtime?.candidate?.model_digest || "Unavailable"),
    row("Ollama version", item => item.summary.local_runtime?.candidate?.runtime_version || "Unavailable"),
    row("Context / temperature", item => item.summary.local_runtime ? `${item.summary.local_runtime.candidate.options.num_ctx} / ${item.summary.local_runtime.candidate.options.temperature}` : "Unavailable"),
    row("Captured", item => new Date(item.summary.captured_at_utc).toLocaleString()),
    row("Source cases", item => `${item.summary.case_count} · seed ${item.summary.seed}`),
    row("Output token cap per call", item => item.summary.max_output_tokens ?? "Unknown · restart server"),
    row("Baseline passed", item => accuracy(item, "baseline")),
    row("Baseline 95% Wilson interval", item => intervalLabel(item.summary.baseline_passed, item.summary.case_count)),
    row("Candidate passed", item => accuracy(item, "candidate")),
    row("Candidate 95% Wilson interval", item => intervalLabel(item.summary.candidate_passed, item.summary.case_count)),
    row("Candidate − baseline", item => `${(100*(item.summary.candidate_passed-item.summary.baseline_passed)/item.summary.case_count).toFixed(1)} pp`),
    row("Evaluation gate", item => item.summary.gate_passed ? "EVALUATION PASS" : `EVALUATION FAIL · ${item.summary.gate_reasons.join("; ")}`),
    row("New failures", item => item.summary.new_failures.length),
    row("Baseline median latency", item => `${medianLatency(item,"baseline").toFixed(0)} ms`),
    row("Candidate median latency", item => `${medianLatency(item,"candidate").toFixed(0)} ms`),
    row("Reported input / output tokens", item => `${item.summary.input_tokens} / ${item.summary.output_tokens}`),
  ]));
  target.append(el("p", "chart-caveat", "95% Wilson intervals assume independent source questions within each single run. This small public sample does not estimate production reliability; repeated history is not counted as extra independent questions."));
  if (!items.every(Boolean)) { target.append(el("p", "warning-state", "Select a verified run for each provider to calculate paired outcomes.")); return; }
  const settingsMatch = JSON.stringify(summaries[0].alignment) === JSON.stringify(summaries[1].alignment)
    && (summaries[0].generation_contract_sha256 || null)===(summaries[1].generation_contract_sha256 || null);
  const capsKnown = summaries.every(s => Number.isInteger(s.max_output_tokens));
  const capsMatch = capsKnown && summaries[0].max_output_tokens === summaries[1].max_output_tokens;
  if (!settingsMatch || !capsMatch) {
    target.append(el("p", "warning-state", !settingsMatch ? "Selected runs differ in source questions, instructions or gate settings. Paired provider statistics are unavailable; choose matching Saved runs." : !capsKnown ? "Request caps are unavailable from this server process. Restart it to verify full matching before calculating paired statistics." : "Output token caps differ. Select runs with the same request cap for the paired provider test.")); return;
  }
  try {
    const outcomes = pairedOutcomes(items[0], items[1]), table = el("table", "paired-outcomes"), body = el("tbody");
    for (const [label, count] of [["Both candidates passed",outcomes.bothCorrect],["Only Model A passed",outcomes.modelAOnly],["Only Model B passed",outcomes.modelBOnly],["Both candidates failed",outcomes.bothFailed]]) {
      const tr = el("tr"); tr.append(el("td","",label),el("td","",`${count}/${outcomes.n} · ${fmtPct(pct(count,outcomes.n))}`)); body.append(tr);
    }
    table.append(body); target.append(table);
    const delta = 100 * (outcomes.modelAOnly - outcomes.modelBOnly) / outcomes.n;
    target.append(el("p", "history-summary", `Matched candidate rule pass rate difference (Model A − Model B): ${delta > 0 ? "+" : ""}${delta.toFixed(1)} pp. Exact paired two-sided p = ${outcomes.p.toFixed(4)} (${outcomes.modelAOnly + outcomes.modelBOnly} discordant questions).`));
    target.append(el("p", "chart-caveat", "The p-value tests equal marginal success under the paired binomial null; it is not the probability that a provider is better. One response per question captures one stochastic realization. Repeat fresh matched runs to investigate variability; this test does not change the regression gate."));
  } catch (error) { target.append(el("p", "error-state", `Paired evidence unavailable: ${error.message}`)); }
}

function renderProviderHistories(runs) {
  const target = $("provider-history-grid"); target.replaceChildren();
  const all = bridge.getState().runs;
  for (const provider of providers) {
    const current = [...runs].filter(run => run.provider === provider).sort((a,b) => Date.parse(b.captured_at_utc)-Date.parse(a.captured_at_utc))[0];
    const previous = current && all.find(run => run.provider === provider && run.model === current.model &&
      run.id !== current.id && run.alignment[0] === current.alignment[0] && Date.parse(run.captured_at_utc) <= Date.parse(current.captured_at_utc));
    const card = el("article", `provider-history-card ${provider}`); card.append(el("h3","",provider === "ollama_a" ? "Model A" : "Model B"));
    const table = el("table"), head = el("thead"), header = el("tr"); ["Metric","Current","Previous"].forEach(x=>header.append(el("th","",x))); head.append(header);table.append(head);
    const body=el("tbody"), specs=[
      ["Model",r=>r.model],["Captured",r=>new Date(r.captured_at_utc).toLocaleString()],
      ["Baseline",r=>`${r.baseline_passed}/${r.case_count}`],["Candidate",r=>`${r.candidate_passed}/${r.case_count}`],
      ["Evaluation gate",r=>r.gate_passed?"EVALUATION PASS":"EVALUATION FAIL"],["New failures",r=>r.new_failures.length],
      ["Reported tokens",r=>r.total_tokens ?? (r.input_tokens+r.output_tokens)],
      ["Candidate median latency",r=>Number.isFinite(r.candidate_latency_median_ms)?`${r.candidate_latency_median_ms.toFixed(0)} ms`:"Unknown · restart server"],
      ["Output token cap",r=>r.max_output_tokens??"Unknown · restart server"]];
    for(const [label,get] of specs){const tr=el("tr");tr.append(el("td","",label),el("td","",current?get(current):"Unavailable"),el("td","",previous?get(previous):"Unavailable"));body.append(tr);}table.append(body); const wrap=el("div","table-scroll");wrap.append(table);card.append(wrap);
    if(current&&previous){
      card.append(el("p","history-summary",`Candidate change: ${(100*(current.candidate_passed/current.case_count-previous.candidate_passed/previous.case_count)).toFixed(1)} pp · same source questions.`));
      if(cohortKey(current)!==cohortKey(previous))card.append(el("p","warning-state","Instructions, gate or request cap changed between these runs. Inspect details before attributing the difference."));
      const button=el("button","text-button","Inspect this provider's history");button.type="button";button.addEventListener("click",()=>{analytics.current=current.id;analytics.previous=previous.id;analytics.lastHistoryKey="";renderHistoryOptions();document.querySelector('.history-investigator').open=true;});card.append(button);
    }else card.append(el("p","chart-caveat",current?"No earlier verified run on these source questions and this model.":"No matching current run for this model slot."));
    target.append(card);
  }
}

function sortRuns(runs) {
  const sorted = [...runs], mode = $("sort-runs").value;
  sorted.sort((a, b) => mode === "oldest" ? Date.parse(a.captured_at_utc) - Date.parse(b.captured_at_utc) :
    mode === "accuracy" ? pct(b.candidate_passed, b.case_count) - pct(a.candidate_passed, a.case_count) :
    mode === "regressions" ? b.new_failures.length - a.new_failures.length :
    Date.parse(b.captured_at_utc) - Date.parse(a.captured_at_utc));
  return sorted;
}

function renderTable(runs) {
  const target = $("runs-table"); target.replaceChildren();
  for (const provider of providers) {
    const heading = el("tr", `ledger-provider ${provider}`), name = el("th", "", provider === "ollama_a" ? "Model A" : "Model B"); name.colSpan = 10; heading.append(name); target.append(heading);
    const group = runs.filter(run => run.provider === provider);
    if (!group.length) { const row = el("tr"), cell = el("td", "empty-state", "No matching verified runs for this model slot. Try a wider range or All verified history."); cell.colSpan = 10; row.append(cell); target.append(row); }
  for (const run of sortRuns(group)) {
    const row = el("tr");
    const values = [new Date(run.captured_at_utc).toLocaleString(), `${run.provider} · ${run.model}`, String(run.case_count),
      `${run.baseline_passed}/${run.case_count}`, `${run.candidate_passed}/${run.case_count}`,
      `${(100 * (run.candidate_passed - run.baseline_passed) / run.case_count).toFixed(1)} pp`,
      String(run.new_failures.length), run.gate_passed ? "EVALUATION PASS" : "EVALUATION FAIL", String(run.total_tokens ?? (run.input_tokens + run.output_tokens))];
    values.forEach((value, index) => row.append(el("td", index === 7 ? (run.gate_passed ? "status-pass" : "status-fail") : "", value)));
    const actions = el("td", "row-actions");
    const view = el("button", "text-button", "View"); view.type = "button"; view.addEventListener("click", () => selectEvidence(run));
    const exportButton = el("button", "text-button", "Export cases"); exportButton.type = "button"; exportButton.addEventListener("click", () => exportCsv([run]));
    actions.append(view, exportButton); row.append(actions); target.append(row);
  }
  }
}

function optionList(select, runs, selected, empty) {
  const signature = JSON.stringify(runs.map(run=>[run.id,runLabel(run)]));
  if (select.dataset.optionsSignature === signature) { select.value = runs.some(run=>run.id === selected) ? selected : runs[0]?.id || ""; return select.value; }
  select.dataset.optionsSignature = signature;
  select.replaceChildren();
  if (!runs.length) { const option = el("option", "", empty); option.value = ""; select.append(option); select.disabled = true; return ""; }
  select.disabled = false;
  for (const run of runs) { const option = el("option", "", runLabel(run)); option.value = run.id; select.append(option); }
  select.value = runs.some(run => run.id === selected) ? selected : runs[0].id;
  return select.value;
}

function renderHistoryOptions(filtered = null) {
  const state = bridge.getState(); if (!state) return;
  const filters = readFilters();
  const currentRuns = filtered || commonCohorts(filterRuns(state.runs, filters), filters.scope).runs;
  analytics.current = optionList($("history-current"), currentRuns, analytics.current, "No current runs in filter");
  const current = state.runs.find(run => run.id === analytics.current);
  const earlier = current ? state.runs.filter(run => run.id !== current.id && Date.parse(run.captured_at_utc) <= Date.parse(current.captured_at_utc)) : [];
  const preferred = earlier.find(run => run.provider === current.provider && run.model === current.model &&
    run.alignment[0] === current.alignment[0]);
  if (!earlier.some(run => run.id === analytics.previous)) analytics.previous = preferred?.id || earlier[0]?.id || "";
  analytics.previous = optionList($("history-previous"), earlier, analytics.previous, "No earlier verified runs");
  renderHistoryResults();
  if (analytics.noteRun !== analytics.current) {
    analytics.noteRun = analytics.current;
    try { $("run-note").value = analytics.current ? localStorage.getItem(`llmregression:note:${analytics.current}`) || "" : ""; }
    catch { $("run-note").value = ""; }
    $("run-note").disabled = !analytics.current;
    $("save-note").disabled = !analytics.current;
    $("note-status").textContent = "";
  }
}

function detail(id) {
  if (analytics.details.has(id)) return Promise.resolve(analytics.details.get(id));
  if (!analytics.pending.has(id)) analytics.pending.set(id, bridge.getRun(id).then(value => {
    analytics.details.set(id, value); analytics.pending.delete(id); return value;
  }).catch(error => { analytics.pending.delete(id); throw error; }));
  return analytics.pending.get(id);
}

function historyCard(title, item) {
  const s = item.summary, card = el("div", "history-card");
  card.append(el("span", "history-period-label", title), el("strong", "", `${s.provider} · ${s.model}`),
    el("span", "", new Date(s.captured_at_utc).toLocaleString()),
    el("span", "", `Baseline ${s.baseline_passed}/${s.case_count} · Candidate ${s.candidate_passed}/${s.case_count}`),
    el("span", s.gate_passed ? "status-pass" : "status-fail", `Evaluation ${s.gate_passed ? "PASS" : "FAIL"}`));
  return card;
}

function renderHistoryResults() {
  const target = $("history-results"), currentId = analytics.current, previousId = analytics.previous;
  target.replaceChildren(); target.className = "history-results";
  if (!currentId) { target.append(el("p", "empty-state", "No current run matches the filters. Widen the date range or reset filters.")); return; }
  if (!previousId) { target.append(el("p", "empty-state", "This is the first verified run in history. Run another comparison to see a previous result here.")); return; }
  const key = `${currentId}|${previousId}`;
  if (!analytics.details.has(currentId) || !analytics.details.has(previousId)) {
    target.append(el("p", "loading-state", "Loading and validating both run artifacts…"));
    if (analytics.lastHistoryKey !== key) {
      analytics.lastHistoryKey = key;
      Promise.all([detail(currentId), detail(previousId)]).then(() => { if (`${analytics.current}|${analytics.previous}` === key) renderHistoryResults(); })
        .catch(error => { if (`${analytics.current}|${analytics.previous}` === key) target.replaceChildren(el("p", "error-state", `Could not load verified comparison: ${error.message}`)); });
    }
    return;
  }
  const current = analytics.details.get(currentId), previous = analytics.details.get(previousId);
  const cards = el("div", "history-cards"); cards.append(historyCard("CURRENT", current), historyCard("PREVIOUS", previous)); target.append(cards);
  const sameSuite = current.summary.alignment[0] === previous.summary.alignment[0];
  if (!sameSuite) { target.append(el("p", "warning-state", "These runs used different source questions. Their gate outcomes are shown, but a question-level comparison is unavailable.")); return; }
  const previousCases = new Map(previous.cases.map(item => [item.id, item]));
  const changes = current.cases.map(item => ({id: item.id, previous: previousCases.get(item.id), current: item}));
  const gained = changes.filter(item => !item.previous.candidate.passed && item.current.candidate.passed).length;
  const lost = changes.filter(item => item.previous.candidate.passed && !item.current.candidate.passed).length;
  target.append(el("p", "history-summary", `Matched source questions · ${gained} candidate answers recovered · ${lost} candidate answers newly failed · ${changes.length} shared case${changes.length===1?'':'s'}.`));
  const differences = [];
  if (current.summary.alignment[1] !== previous.summary.alignment[1]) differences.push("baseline instructions changed");
  if (current.summary.alignment[2] !== previous.summary.alignment[2]) differences.push("candidate instructions changed");
  if (current.summary.alignment[3] !== previous.summary.alignment[3]) differences.push("gate thresholds changed, so gate verdicts are not directly comparable");
  if (current.summary.provider !== previous.summary.provider || current.summary.model !== previous.summary.model) differences.push("model slot or model changed");
  if (differences.length) target.append(el("p", "warning-state", `Between-run differences: ${differences.join("; ")}. Candidate answer outcomes are compared on the same source labels; do not attribute a change to one factor when several changed.`));
  const table = el("table", "history-table"), head = el("thead"), hrow = el("tr");
  ["Case", "Previous candidate", "Current candidate", "Change"].forEach(value => hrow.append(el("th", "", value))); head.append(hrow); table.append(head);
  const body = el("tbody");
  for (const item of changes) {
    const row = el("tr");
    const change = item.previous.candidate.passed === item.current.candidate.passed ? "Unchanged" : item.current.candidate.passed ? "Recovered" : "New failure";
    const caseCell = el("td"), caseButton = el("button", "text-button", item.id);
    caseButton.type = "button";
    caseButton.addEventListener("click", () => { analytics.selectedHistoryCase = item.id; renderHistoryResults(); $("history-case-detail").scrollIntoView({behavior: "smooth", block: "nearest"}); });
    caseCell.append(caseButton); row.append(caseCell);
    [item.previous.candidate.passed ? "PASS" : "FAIL", item.current.candidate.passed ? "PASS" : "FAIL", change].forEach(value => row.append(el("td", "", value)));
    body.append(row);
  }
  table.append(body); const wrap = el("div", "table-scroll"); wrap.append(table); target.append(wrap);
  const selected = changes.find(item => item.id === analytics.selectedHistoryCase) ||
    changes.find(item => item.previous.candidate.passed !== item.current.candidate.passed) || changes[0];
  if (selected) {
    analytics.selectedHistoryCase = selected.id;
    const evidence = el("div", "history-evidence"); evidence.id = "history-case-detail";
    evidence.append(el("strong", "", `${selected.id} · source answer ${selected.current.expected}`),
      el("p", "", selected.current.prompt));
    const answerPair = el("div", "history-cards");
    for (const [label, version] of [["PREVIOUS CANDIDATE", selected.previous.candidate], ["CURRENT CANDIDATE", selected.current.candidate]]) {
      const card = el("div", "history-card");
      card.append(el("span", "history-period-label", label), el("strong", version.passed ? "status-pass" : "status-fail", version.passed ? "PASS" : "FAIL"),
        el("pre", "history-answer", version.output || "(empty response)"),
        el("span", "", version.reason || "Matches source answer"),
        el("small", "", `Capture ID: ${version.response_id} · ${version.usage.total_tokens} tokens`));
      answerPair.append(card);
    }
    evidence.append(answerPair); target.append(evidence);
  }
}

function renderAnalytics() {
  const state = bridge.getState(); if (!state) return;
  $("server-version-warning").hidden = state.dashboard_schema === 8;
  if(state.dashboard_schema!==8) {
    for(const id of ['kpi-grid','trend-chart','provider-chart','provider-history-grid','history-results','pair-evidence']) {
      if($(id)) $(id).replaceChildren(el('p','warning-state','Restart the dashboard server to load verified local model evidence.'));
    }
    return;
  }
  const finished = Object.values(state.jobs || {}).filter(job => ["passed","gate_failed"].includes(job.status)).sort((a,b)=>Date.parse(b.finished_at_utc)-Date.parse(a.finished_at_utc))[0];
  if (finished && finished.id !== analytics.lastSeenJob && state.runs.some(run => run.id === finished.id)) {
    analytics.lastSeenJob = finished.id;
    if (!(analytics.shareSelection?.current && !analytics.shareRestored)) {
      analytics.current = finished.id;
      analytics.previous = null;
      analytics.selectedHistoryCase = null;
    }
  }
  if (!analytics.shareRestored) {
    analytics.shareRestored = true;
    const loads = [];
    for (const provider of ["ollama_a", "ollama_b"]) {
      const id = analytics.shareSelection?.[provider];
      if (state.runs.some(run => run.id === id && run.provider === provider)) loads.push(bridge.selectRun(provider, id));
    }
    const caseId = analytics.shareSelection?.caseId;
    if (caseId && /^gsm8k_\d{4}$/.test(caseId)) Promise.all(loads).then(() => bridge.selectCase(caseId));
  }
  analytics.error = null;
  // Selection IDs exist before the independent detail requests finish. Include
  // loaded identities so the second provider's arrival refreshes the paired table.
  const loadedDetails = providers.map(provider => bridge.getDetails()[provider]?.summary || null);
  const signature = JSON.stringify([state.runs, state.jobs, state.dashboard_schema, readFilters(), $("sort-runs").value, bridge.getSelected(), loadedDetails, bridge.getCaseId()]);
  if (analytics.renderSignature === signature) return;
  analytics.renderSignature = signature;
  updateModelOptions(state.runs);
  const filters = readFilters();
  if (!filters.start || !filters.end || filters.start > filters.end) {
    $("data-caption").textContent = "Choose a valid date range: From must be on or before To.";
    $("kpi-grid").replaceChildren(el("p", "error-state", "Invalid date range."));
    $("trend-chart").replaceChildren(el("p", "error-state", "Invalid date range."));
    $("provider-chart").replaceChildren(el("p", "error-state", "Invalid date range."));
    $("provider-history-grid").replaceChildren(el("p","error-state","Invalid date range for both models."));
    renderTable([]); renderPairEvidence(); return;
  }
  const scoped = commonCohorts(filterRuns(state.runs, filters), filters.scope), runs = scoped.runs;
  const priorEnd = shiftDate(filters.start, -1), priorStart = shiftDate(priorEnd, 1 - daysInclusive(filters.start, filters.end));
  const previous = commonCohorts(filterRuns(state.runs, filters, priorStart, priorEnd), filters.scope).runs;
  const counts = providers.map(provider => {const n=runs.filter(run=>run.provider===provider).length;return `${provider === "ollama_a" ? "Model A" : "Model B"}: ${n} run${n===1?"":"s"}`;}).join(" · ");
  $("data-caption").textContent = `${counts} · ${scoped.shared} shared setting cohort${scoped.shared===1?'':'s'} · ${scoped.excluded} unmatched or excess runs excluded · ${filters.start} to ${filters.end}. Prior: ${priorStart} to ${priorEnd}. ${filters.scope === "all" ? "All history may have unequal test coverage." : "Equal run/case coverage within common source/instruction/gate/cap cohorts; latest available repetitions retained."}${state.dashboard_schema !== 8 ? " Restart server to load separate failure/error outcomes." : ""}${filters.gate ? " Gate filtering selects outcomes; this is a conditional view." : ""}`;
  renderKpis(runs, previous, filters);
  renderTrend(runs);
  renderProviderBreakdown(runs);
  renderTable(runs);
  renderHistoryOptions(runs);
  renderProviderHistories(runs);
  renderPairEvidence();
}

function csvCell(value) {
  let text = value === null || value === undefined ? "" : String(value);
  if (/^[\s]*[=+@-]/.test(text)) text = `'${text}`;
  return `"${text.replaceAll('"', '""')}"`;
}

async function exportCsv(runs) {
  if (!runs.length) { bridge.message("No verified runs match the filters for CSV export."); return; }
  try {
    const details = await Promise.all(runs.map(run => detail(run.id)));
    const headers = ["run_id", "captured_at_utc", "provider", "model", "seed", "case_id", "question", "expected", "baseline_output", "baseline_pass", "baseline_reason", "baseline_response_id", "candidate_output", "candidate_pass", "candidate_reason", "candidate_response_id", "gate_pass", "baseline_tokens", "candidate_tokens", "max_output_tokens", "baseline_latency_ms", "candidate_latency_ms"];
    const rows = [headers];
    for (const item of details) for (const c of item.cases) {
      const s = item.summary;
      rows.push([s.id, s.captured_at_utc, s.provider, s.model, s.seed, c.id, c.prompt, c.expected,
        c.baseline.output, c.baseline.passed, c.baseline.reason, c.baseline.response_id,
        c.candidate.output, c.candidate.passed, c.candidate.reason, c.candidate.response_id,
        s.gate_passed, c.baseline.usage.total_tokens, c.candidate.usage.total_tokens,
        s.max_output_tokens, c.baseline.latency_ms, c.candidate.latency_ms]);
    }
    const blob = new Blob(["\uFEFF", rows.map(row => row.map(csvCell).join(",")).join("\r\n")], {type: "text/csv;charset=utf-8"});
    const url = URL.createObjectURL(blob), link = el("a");
    link.href = url; link.download = `llmregression_verified_${localISO(new Date())}.csv`;
    document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 30000);
    bridge.message(`Exported ${details.length} verified runs and ${rows.length - 1} case rows to spreadsheet-safe CSV.`);
  } catch (error) { bridge.message(`CSV export failed: ${error.message}`); }
}

function copyViewLink() {
  const url = new URL(location.href), filters = readFilters(); url.search = "";
  for (const [key, value] of Object.entries(filters)) if (value) url.searchParams.set(key, value);
  if (analytics.current) url.searchParams.set("current", analytics.current);
  if (analytics.previous) url.searchParams.set("previous", analytics.previous);
  const selected = bridge.getSelected();
  if (selected.ollama_a) url.searchParams.set("ollama_a", selected.ollama_a);
  if (selected.ollama_b) url.searchParams.set("ollama_b", selected.ollama_b);
  if (bridge.getCaseId()) url.searchParams.set("case", bridge.getCaseId());
  $("share-link").value = url.toString(); $("share-link-container").hidden = false;
  navigator.clipboard.writeText(url.toString()).then(() => bridge.message("View link copied. It opens these saved results on this dashboard; browser notes are not shared."))
    .catch(() => bridge.message(`Could not access clipboard. Copy this view link: ${url}`));
}

function initAnalytics() {
  const today = localISO(new Date()), query = new URL(location.href).searchParams;
  $("range-start").value = /^\d{4}-\d{2}-\d{2}$/.test(query.get("start") || "") ? query.get("start") : shiftDate(today, -6);
  $("range-end").value = /^\d{4}-\d{2}-\d{2}$/.test(query.get("end") || "") ? query.get("end") : today;
  for (const key of ["scope", "gate"]) if (query.has(key)) $(`filter-${key}`).value = query.get(key);
  analytics.current = query.get("current"); analytics.previous = query.get("previous");
  analytics.shareSelection = {current: query.get("current"), ollama_a: query.get("ollama_a"),
    ollama_b: query.get("ollama_b"), caseId: query.get("case")};
  const restoredModels = {ollama_a: query.get("modelA"), ollama_b: query.get("modelB")};
  for (const id of ["range-start", "range-end", "filter-ollama_a-model", "filter-ollama_b-model", "filter-scope", "filter-gate", "sort-runs"]) $(id).addEventListener("change", renderAnalytics);

  $("reset-filters").addEventListener("click", () => {
    $("range-start").value = shiftDate(localISO(new Date()), -6); $("range-end").value = localISO(new Date());
    for (const id of ["filter-ollama_a-model", "filter-ollama_b-model", "filter-gate"]) $(id).value = "";
    $("filter-scope").value = "matched";
    renderAnalytics();
  });
  $("download-pdf").addEventListener("click", () => window.print());
  $("export-csv").addEventListener("click", () => {
    const state = bridge.getState(), filters = readFilters();
    if (state && filters.start <= filters.end) exportCsv(commonCohorts(filterRuns(state.runs, filters), filters.scope).runs);
    else bridge.message("Choose a valid date range before exporting.");
  });
  $("copy-share").addEventListener("click", copyViewLink);
  $("history-current").addEventListener("change", event => { analytics.current = event.target.value; analytics.previous = null; analytics.lastHistoryKey = ""; renderHistoryOptions(); });
  $("history-previous").addEventListener("change", event => { analytics.previous = event.target.value; analytics.lastHistoryKey = ""; renderHistoryResults(); });
  $("save-note").addEventListener("click", () => {
    if (!analytics.current) return;
    try { localStorage.setItem(`llmregression:note:${analytics.current}`, $("run-note").value); $("note-status").textContent = "Saved in this browser."; }
    catch { $("note-status").textContent = "Browser storage is unavailable; note was not saved."; }
  });
  if (bridge.getState()) {
    updateModelOptions(bridge.getState().runs);
  }
  for (const provider of providers) if (restoredModels[provider]) {
    const select=$(`filter-${provider}-model`), value=restoredModels[provider];
    if (![...select.options].some(option=>option.value===value)) {const option=el("option","",value);option.value=value;select.append(option);} select.value=value;
  }
  analytics.initialized = true;
  renderAnalytics();
}

window.dashboardAnalytics = {
  render: () => { if (analytics.initialized) renderAnalytics(); },
  connectionError: message => { analytics.renderSignature = null; if($("data-caption")) $("data-caption").textContent = `Dashboard connection error: ${message}. Check that the local server is running, then select Refresh data.`; }
};
if(page==='history') initAnalytics();

// Cloud evidence is a separate read-only archive, never a source of local scores.
document.getElementById('legacy-archive')?.addEventListener('toggle',async event=>{
  if(!event.target.open)return;
  const target=document.getElementById('legacy-archive-results');
  target.replaceChildren(node('p','loading-state','Loading immutable cloud history…'));
  try {
    const archive=await api('/api/archive');
    target.replaceChildren();
    if(!archive.runs.length){target.append(node('p','empty-state','No archived cloud comparisons.'));return;}
    const table=node('table'),head=node('tr');
    for(const label of ['Captured','Cloud provider / model','Cases','Baseline','Candidate','Gate'])head.append(node('th','',label));
    table.append(head);
    for(const run of archive.runs){const row=node('tr');for(const value of [new Date(run.captured_at_utc).toLocaleString(),`${run.provider} / ${run.model}`,run.case_count,`${run.baseline_passed}/${run.case_count}`,`${run.candidate_passed}/${run.case_count}`,run.gate_passed?'PASS':'FAIL'])row.append(node('td','',value));table.append(row);}
    target.append(table);
  } catch(error){target.replaceChildren(node('p','error-state','Archive unavailable: '+error.message));}
});
