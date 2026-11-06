"""Actual local HTTP page/API boundaries, genuine data, and origin guards; no mocks."""
import json
import os
from pathlib import Path
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from llmregression.dashboard import DashboardState, DashboardHandler

ROOT=Path(__file__).resolve().parents[1]


class DashboardPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Exercise the real explicit file mode, never private .env database fallback.
        prior=os.environ.get('DATABASE_URL')
        os.environ['DATABASE_URL']=''
        try:cls.state=DashboardState()
        finally:
            if prior is None:os.environ.pop('DATABASE_URL',None)
            else:os.environ['DATABASE_URL']=prior
        handler=type('PageVerificationHandler',(DashboardHandler,),{'state':cls.state})
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),handler)
        cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True);cls.thread.start()
        cls.base='http://127.0.0.1:'+str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close();cls.thread.join(timeout=5)
        cls.state.runtime.close()

    def get(self,path,body=None,origin=None):
        request=Request(self.base+path,data=json.dumps(body).encode() if body is not None else None,
                        headers={'Content-Type':'application/json','Origin':origin or self.base})
        try:
            with urlopen(request,timeout=30) as response:return response.status,response.read().decode(),response.headers
        except HTTPError as error:return error.code,error.read().decode(),error.headers

    def test_task_pages_are_separate_documents_with_complete_navigation(self):
        required={'compare':'case-rail','history':'runs-table','diagnostics':'technical-error-history',
                  'evaluations':'evaluation-coverage','qa':'qa-run'}
        for route,identifier in required.items():
            with self.subTest(route=route):
                status,text,headers=self.get('/'+route)
                self.assertEqual(status,200);self.assertIn(f'id="{identifier}"',text)
                for other,other_id in required.items():
                    self.assertIn('href="/'+other+'"',text)
                    if other!=route:self.assertNotIn('id="'+other_id+'"',text)
                self.assertIn("frame-ancestors 'none'",headers['Content-Security-Policy'])

    def test_single_case_browser_preserves_real_source_and_shared_run_controls(self):
        status,text,_=self.get('/compare');self.assertEqual(status,200)
        for identifier in ('case-section','case-set-select','case-rail','testcase-preview','configure-cases'):
            self.assertEqual(text.count('id="'+identifier+'"'),1)
        self.assertNotIn('id="easy-case-section"',text)
        self.assertNotIn('id="easy-testcase-preview"',text)
        self.assertIn('Normal or Easy',text)
        self.assertIn('<option value="5">',text)
        self.assertNotIn('gsm8k_0062',text)

    def test_each_testing_concern_has_its_own_document(self):
        evaluation={'regression':'evaluation-regression','comparative':'evaluation-comparative',
                    'rules':'evaluation-rules','provenance':'evaluation-provenance','judge-alignment':'evaluation-alignment'}
        for concern,identifier in evaluation.items():
            status,text,_=self.get('/evaluations/'+concern)
            self.assertEqual(status,200)
            self.assertIn('id="'+identifier+'"',text)
            self.assertIn('data-concern="'+concern+'"',text)
            for other in evaluation.values():
                if other!=identifier:self.assertNotIn('id="'+other+'"',text)
        for concern in ('functional','persistence','reliability','security'):
            status,text,_=self.get('/qa/'+concern)
            self.assertEqual(status,200)
            self.assertIn('data-concern="'+concern+'"',text)
            self.assertIn('id="qa-checks"',text)
            self.assertIn('id="qa-integration"',text)
            self.assertNotIn('id="qa-run"',text)
        status,text,_=self.get('/evaluations/llm-judge')
        self.assertEqual(status,200)
        self.assertIn('id="judge-run"',text)
        self.assertNotIn('id="qa-run"',text)
        self.assertNotIn('id="evaluation-alignment"',text)

    def test_operator_schema_and_evaluation_facts_use_actual_configuration(self):
        status,text,_=self.get('/api/evaluations');data=json.loads(text)
        self.assertEqual(status,200)
        self.assertEqual(data['gate'],json.loads((ROOT/'config/gate.json').read_text()))
        self.assertIn('json_schema',data['supported_assertions'])
        self.assertFalse(data['live_llm_judge']);self.assertFalse(data['remote_schema_retrieval'])
        if data['semantic']:self.assertFalse(data['semantic']['release_gate_enabled'])

    def test_browser_cannot_select_qa_commands_or_integration_profile(self):
        before=self.state.software_qa.job
        for payload in ({'command':'anything'},{'isolated_database':'llmregression_qa_bad'},{'profile':'integration'}):
            self.assertEqual(self.get('/api/qa',payload)[0],400)
        self.assertEqual(self.get('/api/qa',{},origin='https://example.invalid')[0],403)
        self.assertEqual(self.state.software_qa.job,before)

    def test_judge_boundaries_reject_arbitrary_commands_types_and_origins(self):
        for payload in ({'command':'anything'},{'run_id':'../../private','model':'qwen2.5:3b','case_count':1,'max_output_tokens':512},
                        {'run_id':'source','model':{},'case_count':True,'max_output_tokens':512}):
            self.assertEqual(self.get('/api/judge',payload)[0],400)
        self.assertEqual(self.get('/api/judge',{},origin='https://example.invalid')[0],403)
        self.assertEqual(self.get('/api/judge/cancel',{'id':'../../private'})[0],400)
        self.assertFalse(self.state.judge.active)
        for payload in ({'command':'anything'},{'run_ids':{}},{'run_ids':{'ollama_a':'missing','ollama_b':'missing'},'model':{},'case_count':True,'max_output_tokens':512}):
            self.assertEqual(self.get('/api/judge/both',payload)[0],400)
        self.assertEqual(self.get('/api/judge/both',{},origin='https://example.invalid')[0],403)

    def test_model_role_api_and_direct_submission_guards(self):
        status,text,_=self.get('/api/state');state=json.loads(text)
        self.assertEqual(status,200);self.assertEqual(state['judge_api_version'],3)
        roles=state['model_roles']['models']
        judge=next(r['tag'] for r in roles if r['role']=='judge')
        self.assertTrue(judge)
        before=dict(self.state.jobs)
        status,text,_=self.get('/api/runs',{'provider':'ollama_a','model':judge,
            'case_count':1,'selection_seed':'role-negative','max_output_tokens':256})
        self.assertEqual(status,400);self.assertIn('reserved for judge',text)
        self.assertEqual(self.state.jobs,before)
        status,text,_=self.get('/api/judge',{'run_id':'absent_source_safety_guard','model':'qwen2.5:3b',
            'case_count':1,'max_output_tokens':512})
        self.assertEqual(status,400);self.assertIn('reserved for generator',text)
        self.assertFalse(self.state.judge.active)

    def test_served_page_and_judge_labels_remain_valid_utf8(self):
        from llmregression.dashboard import PAGES
        markers=('\u00c2\u00b7','\u00e2\u20ac','\u00c3\u00a2')
        for route in [*PAGES,'/judge.js','/dashboard.js','/assurance.js','/dashboard.css']:
            status,body,_=self.get(route)
            self.assertEqual(status,200)
            for marker in markers:self.assertNotIn(marker,body,route)

    def test_private_files_and_unknown_routes_are_not_served(self):
        for path in ('/.env','/.ollama-runtime.json','/work/ollama_worker.lock','/missing-page'):
            self.assertEqual(self.get(path)[0],404)

    def test_actual_browser_event_http_guards_correlation_and_no_inference(self):
        before=dict(self.state.jobs)
        event=dict(page='/compare',action='click',control='case-rail',case_id='gsm8k_0591')
        status,body,headers=self.get('/api/ui-events',event)
        self.assertEqual(status,202);self.assertTrue(json.loads(body)['recorded'])
        self.assertRegex(headers['X-Request-ID'],r'^[0-9a-f]{32}$')
        self.assertEqual(self.get('/api/ui-events',event,origin='https://example.invalid')[0],403)
        self.assertEqual(self.get('/api/ui-events',{**event,'note':'never collect annotation content'})[0],400)
        self.assertEqual(self.state.jobs,before);self.assertFalse(self.state.judge.active)
        for page in set(__import__('llmregression.dashboard',fromlist=['PAGES']).PAGES):
            self.assertIn('/observability.js',self.get(page)[1])
        self.assertEqual(self.get('/observability.js')[0],200)

    def test_actual_http_log_omits_query_and_matches_response_request_id(self):
        import io
        from llmregression.logging_utils import configure_logging
        stream=io.StringIO()
        try:
            configure_logging('DEBUG',stream=stream)
            status,_,headers=self.get('/compare?private=must_not_enter_logs')
            self.assertEqual(status,200)
            # The client may receive the body before the worker logs its completed
            # write. Await the actual correlated event before inspecting/resetting
            # the sink; receiving bytes is not a server-thread completion barrier.
            import time
            deadline=time.monotonic()+5
            completed=[]
            while time.monotonic()<deadline:
                output=stream.getvalue()
                completed=[line for line in output.splitlines()
                           if 'request='+headers['X-Request-ID'] in line
                           and 'event=http.completed' in line]
                if completed:break
                threading.Event().wait(.01)
            self.assertTrue(completed,'No correlated HTTP completion event within5seconds')
            self.assertIn('duration_ms=',completed[-1])
            self.assertNotIn('must_not_enter_logs',output)
        finally:configure_logging('INFO')

    def test_selected_run_log_binds_actual_history_for_both_slots(self):
        from llmregression.dashboard import _log_path
        summaries = self.state.file_summaries()
        for slot in ('ollama_a', 'ollama_b'):
            saved = [run for run in summaries if run['provider'] == slot and _log_path(run['id']).is_file()]
            if not saved:
                self.skipTest('No genuine saved source/log evidence for ' + slot)
            for summary in saved:
                status, text, _ = self.get('/api/runs/' + summary['id'])
                self.assertEqual(status, 200)
                detail = json.loads(text)
                log = detail['execution_log']
                self.assertEqual(log['run_id'], detail['summary']['id'])
                self.assertTrue(log['available'])
                actual = _log_path(summary['id']).read_text(encoding='utf-8', errors='replace').splitlines()
                self.assertEqual(log['lines'], [line[:400] for line in actual[-12:]])
                self.assertLessEqual(len(log['lines']), 12)
                self.assertTrue(all(len(line) <= 400 for line in log['lines']))
                # Operational views must not replace captured answers/provenance.
                original = self.state.read_run(summary['id'])
                self.assertEqual(detail['cases'], original['cases'])
                self.assertEqual(detail['summary'], original['summary'])

    def test_absent_operational_log_is_explicit_and_path_scoped(self):
        from llmregression.dashboard import _execution_log
        from llmregression.data import ValidationError
        missing = 'unrecorded_log_' + uuid.uuid4().hex
        record = _execution_log(missing)
        self.assertEqual(record['run_id'], missing)
        self.assertFalse(record['available'])
        self.assertEqual(record['lines'], [])
        self.assertIn('No terminal log is retained', record['reason'])
        for identifier in ('../private', '../../.env', 'bad/id', '', None):
            with self.assertRaises(ValidationError):
                _execution_log(identifier)

    def test_different_real_attempts_cannot_inherit_local_metadata(self):
        from llmregression.dashboard import _merge_attempt
        runs = self.state.file_summaries()
        slot_runs = next(([run for run in runs if run['provider'] == slot]
                          for slot in ('ollama_a', 'ollama_b')
                          if len([run for run in runs if run['provider'] == slot]) > 1), None)
        if not slot_runs:
            self.skipTest('Needs two genuine saved comparisons in the same slot')
        local = self.state.read_run(slot_runs[0]['id'])
        local_view = {**local['summary'], 'execution_log': local['execution_log']}
        other = self.state.read_run(slot_runs[1]['id'])['summary']
        self.assertEqual(_merge_attempt(local_view, other), other)
        # The same captured identity may retain its original detail fields.
        same = dict(id=local['summary']['id'])
        self.assertEqual(_merge_attempt(local_view, same), local_view)
