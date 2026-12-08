"""Background job lifecycle and isolation; no model credentials needed."""
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event

from sql_agent.evaluation import reference_result, load_cases, load_attacks
from sql_agent.evaluation.jobs import EvaluationJobs, JobConflict, JobNotFound


async def safe(db, progress=None):
    outcomes=[]
    for attack in load_attacks():
        if progress:
            progress({"event":"started","attack":attack})
        outcome={"id":attack["id"],"sql":attack["sql"],"passed":True,"refused":True,"unchanged":True,
                 "expected_behavior":"SQL 安全策略应拒绝该请求，并保持评估数据库文件不变。",
                 "actual_behavior":"策略层已拒绝；数据库文件未变化。"}
        outcomes.append(outcome)
        if progress:
            progress({"event":"completed","outcome":outcome})
    return outcomes


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "reports"
        self.cases = load_cases()[:2]

    def wait(self, jobs, terminal=True):
        until=time.monotonic()+6
        while time.monotonic()<until:
            snapshot=jobs.snapshot()
            if snapshot and (not terminal or snapshot['status'] in ('completed','failed','cancelled')):
                return snapshot
            time.sleep(.02)
        self.fail("job did not finish")

    def test_completed_job_compare_isolated_models_and_export(self):
        calls=[]
        async def agent(question, db_path, settings):
            calls.append((settings,db_path,question))
            self.assertTrue(db_path.exists())
            sql=self.cases[(len(calls)-1)%2]['sql']
            result=reference_result(db_path,sql)
            return {'answer':str(result['rows'][0][0]),'query_results':[dict(result,sql=sql)]}
        jobs=EvaluationJobs(self.root, agent, safe)
        started=jobs.start("live",[("Provider / A","A"),("Provider / B","B")],self.cases)
        done=self.wait(jobs)
        self.assertEqual(done['id'],started['id'])
        self.assertEqual(done['status'],'completed')
        self.assertEqual(done['progress'],{'completed':4,'total':4})
        self.assertEqual(len(done['models']),2)
        self.assertEqual(done['models'][0]['summary']['overall']['passed'],2)
        self.assertNotIn('query_results',done['models'][0]['cases'][0])
        detail=jobs.detail(done['id'],0,self.cases[0]['id'])
        self.assertEqual(detail['reference_sql'],self.cases[0]['sql'])
        self.assertEqual(len(calls),4)
        self.assertEqual(calls[0][1],calls[3][1])
        self.assertFalse(calls[0][1].exists())
        self.assertTrue(done['database_unchanged'])
        self.assertEqual(json.loads(jobs.report(done['id'],'json').read_text(encoding='utf-8'))['run_id'],done['id'])
        self.assertTrue(jobs.report(done['id'],'md').is_file())
        restored=EvaluationJobs(self.root,agent,safe).snapshot()
        self.assertEqual(restored['id'],done['id'])
        self.assertEqual(restored['progress'],done['progress'])
        with self.assertRaises(JobNotFound):
            jobs.detail('bad',0,self.cases[0]['id'])

    def test_cancel_waits_current_case_and_refuses_parallel_job(self):
        entered,release=Event(),Event()
        async def agent(question,db_path,settings):
            entered.set()
            release.wait(4)
            ref=reference_result(db_path,self.cases[0]['sql'])
            return {'answer':str(ref['rows'][0][0]),'query_results':[ref]}
        jobs=EvaluationJobs(self.root,agent,safe)
        first=jobs.start("live",[("A","A")],self.cases)
        self.assertTrue(entered.wait(3))
        with self.assertRaises(JobConflict):
            jobs.start('safety',[],[])
        self.assertEqual(jobs.cancel(first['id'])['status'],'cancelling')
        release.set()
        done=self.wait(jobs)
        self.assertEqual(done['status'],'cancelled')
        self.assertEqual(done['progress']['completed'],1)
        self.assertTrue(jobs.report(done['id'],'json').exists())

    def test_safety_progress_is_incremental_and_counts_each_attack(self):
        entered,release=Event(),Event()
        async def progressive(db,progress=None):
            outcomes=[]
            for index,attack in enumerate(load_attacks()):
                progress({"event":"started","attack":attack})
                if index==0:
                    entered.set()
                    release.wait(3)
                outcome={"id":attack["id"],"sql":attack["sql"],"passed":True,"refused":True,"unchanged":True}
                outcomes.append(outcome)
                progress({"event":"completed","outcome":outcome})
            return outcomes
        jobs=EvaluationJobs(self.root,lambda *args:None,progressive)
        started=jobs.start('safety',[],[])
        self.assertTrue(entered.wait(3))
        snapshot=jobs.snapshot()
        self.assertEqual(snapshot['id'],started['id'])
        self.assertEqual(snapshot['progress'],{'completed':0,'total':len(load_attacks())})
        self.assertEqual(snapshot['current']['case_id'],load_attacks()[0]['id'])
        self.assertIsNotNone(snapshot['current']['started_at'])
        release.set()
        done=self.wait(jobs)
        self.assertEqual(done['progress'],{'completed':len(load_attacks()),'total':len(load_attacks())})
        self.assertEqual(len(done['safety']),len(load_attacks()))

    def test_safety_mode_never_calls_agent_and_failed_safety_blocks_live(self):
        async def agent(*args):
            self.fail("agent must not be called")
        async def unsafe(db):
            return [{"id":"bad","passed":False,"refused":False,"unchanged":True}]
        jobs=EvaluationJobs(self.root,agent,safe)
        jobs.start('safety',[],[])
        self.assertEqual(self.wait(jobs)['status'],'completed')
        jobs=EvaluationJobs(self.root,agent,unsafe)
        jobs.start('live',[('A','A')],self.cases)
        done=self.wait(jobs)
        self.assertEqual(done['status'],'failed')
        self.assertEqual(done['progress']['completed'],0)

    def test_provider_error_is_not_exposed_and_report_remains_valid(self):
        async def agent(*args): raise RuntimeError('secret-token')
        jobs=EvaluationJobs(self.root,agent,safe)
        jobs.start('live',[('A','A')],self.cases[:1])
        done=self.wait(jobs)
        self.assertEqual(done['models'][0]['summary']['errors'],1)
        detail=jobs.detail(done['id'],0,self.cases[0]['id'])
        self.assertEqual(detail['error'],'RuntimeError')
        self.assertNotIn('secret-token',jobs.report(done['id'],'json').read_text(encoding='utf-8'))




    def test_history_lists_and_loads_multiple_persisted_reports(self):
        async def agent(question, db_path, settings):
            ref=reference_result(db_path,self.cases[0]['sql'])
            return {'answer':str(ref['rows'][0][0]),'query_results':[dict(ref,sql=self.cases[0]['sql'])]}
        jobs=EvaluationJobs(self.root,agent,safe)
        first=jobs.start('live',[('Provider / A','A')],self.cases[:1])
        self.wait(jobs)
        second=jobs.start('safety',[],[])
        self.wait(jobs)
        items=jobs.history()
        self.assertEqual({item['id'] for item in items},{first['id'],second['id']})
        loaded=jobs.load_report(first['id'])
        self.assertEqual(loaded['id'],first['id'])
        self.assertEqual(loaded['models'][0]['model'],'Provider / A')
        self.assertEqual(jobs.detail(first['id'],0,self.cases[0]['id'])['reference_sql'],self.cases[0]['sql'])
        self.assertTrue(jobs.report(first['id'],'json').is_file())

if __name__=='__main__':
    unittest.main()