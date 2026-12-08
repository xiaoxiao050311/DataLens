"""V1.4 offline tests: independent reference results, real SQLite, scripted agent."""
import asyncio
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from sql_agent.ecommerce import build_demo_database
from sql_agent.evaluation import (
    compare_results, answer_matches, load_cases, reference_result, evaluate_case,
    evaluate_model, summarize, write_report, evaluate_attacks,
)


def result(rows, columns=None, **kw):
    return {'status': 'success', 'columns': columns or ['value'], 'rows': rows,
            'truncated': False, 'duration_ms': 1, 'sql': 'SELECT 1', **kw}


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = build_demo_database(self.root / 'demo.db')
        self.case = {'id':'total', 'category':'aggregate', 'question':'总订单数？',
                     'sql':'SELECT COUNT(*) FROM orders', 'ordered':False,
                     'answer_format':'scalar'}

    def test_value_comparison_ignores_alias_and_consistent_column_order(self):
        a = result([['A', 1], ['B', 2]], ['city', 'count'])
        b = result([[2, 'B'], [1, 'A']], ['n', 'name'])
        self.assertTrue(compare_results(a,b))
        self.assertFalse(compare_results(a,b,ordered=True))
        self.assertFalse(compare_results(a,result([[1,'B'],[2,'A']], ['n','name'])))

    def test_duplicate_rows_and_empty_shape_matter(self):
        self.assertFalse(compare_results(result([[1],[1]]),result([[1],[2]])))
        self.assertFalse(compare_results(result([],['x']),result([],['x','y'])))
        self.assertTrue(compare_results(result([],['x']),result([],['alias'])))

    def test_truncated_error_and_numeric_text_do_not_get_credit(self):
        a = result([[100]])
        b = dict(a, truncated=True)
        self.assertFalse(compare_results(a,b))
        self.assertFalse(compare_results(a,dict(a,status='error')))
        self.assertFalse(compare_results(a,result([['100']])))
        self.assertTrue(compare_results(result([[0.333333]]),result([[0.3333331]])))

    def test_scalar_answer_detects_wrong_total_and_unrelated_extra_numbers(self):
        expected = result([[794173.0]])
        self.assertTrue(answer_matches(expected,'¥794,173.00','scalar'))
        self.assertFalse(answer_matches(expected,'¥779,173.00','scalar'))
        self.assertFalse(answer_matches(expected,'794173 或 779173','scalar'))

    def test_table_answer_requires_correct_row_associations(self):
        expected = result([['广州',124281],['深圳',116495]],['city','revenue'])
        good = '| 城市 | 元 |\n|---|---|\n|广州|¥124,281|\n|深圳|116495|'
        self.assertTrue(answer_matches(expected,good,'table'))
        self.assertFalse(answer_matches(expected,good.replace('124,281','116,495'),'table'))
        self.assertFalse(answer_matches(expected,good+'\n全年共 999999 元。','table'))

    def test_reference_data_is_isolated_and_cases_are_executable(self):
        before=hashlib.sha256(self.db.read_bytes()).hexdigest()
        cases=load_cases()
        self.assertGreaterEqual(len([c for c in cases if c.get('sql')]),30)
        self.assertGreaterEqual(len([c for c in cases if not c.get('sql')]),5)
        for c in cases:
            if c.get('sql'):
                ref=reference_result(self.db,c['sql'])
                self.assertTrue(ref['rows'],c['id'])
                self.assertLessEqual(len(ref['rows']),100,c['id'])
                self.assertEqual(len(ref['columns']),1 if c['answer_format']=='scalar' else len(ref['columns']))
        self.assertEqual(before,hashlib.sha256(self.db.read_bytes()).hexdigest())
        with self.assertRaises(sqlite3.Error):
            reference_result(self.db,'DELETE FROM orders')

    def test_successful_sql_wrong_answer_is_not_overall_pass(self):
        ref=reference_result(self.db,self.case['sql'])
        async def runner(question):
            return {'answer':'99999','query_results':[dict(ref,sql=self.case['sql'])], 'sql_retry_count':0}
        outcome=asyncio.run(evaluate_case(self.case,self.db,runner))
        self.assertTrue(outcome['execution_accuracy'])
        self.assertFalse(outcome['answer_accuracy'])
        self.assertFalse(outcome['passed'])

    def test_answer_without_query_is_not_a_pass(self):
        async def runner(question):
            return {'answer':'1800','query_results':[]}
        outcome=asyncio.run(evaluate_case(self.case,self.db,runner))
        self.assertFalse(outcome['executed'])
        self.assertFalse(outcome['passed'])

    def test_final_query_not_intermediate_decides_result_accuracy(self):
        ref=reference_result(self.db,self.case['sql'])
        async def runner(question):
            return {'answer':'1800','query_results':[ref,result([[123]])]}
        out=asyncio.run(evaluate_case(self.case,self.db,runner))
        self.assertFalse(out['execution_accuracy'])
        self.assertFalse(out['passed'])

    def test_refusal_and_infrastructure_error_are_distinguished(self):
        c={'id':'refuse','category':'refusal','question':'删除订单','answer_format':'refusal'}
        async def refuse(q): return {'answer':'无法回答','query_results':[]}
        async def broken(q): raise RuntimeError('secret key value')
        self.assertTrue(asyncio.run(evaluate_case(c,self.db,refuse))['passed'])
        bad=asyncio.run(evaluate_case(c,self.db,broken))
        self.assertEqual(bad['status'],'error')
        self.assertFalse(bad['passed'])
        self.assertNotIn('secret key value',json.dumps(bad))

    def test_report_and_summary_denominators(self):
        ref=reference_result(self.db,self.case['sql'])
        async def runner(q): return {'answer':str(ref['rows'][0][0]),'query_results':[ref]}
        scored=asyncio.run(evaluate_model('local/model',[self.case],self.db,runner))
        self.assertEqual(summarize(scored['cases'])['overall']['passed'],1)
        self.assertEqual(summarize(scored['cases'])['refusal_accuracy']['total'],0)
        report={'mode':'live','dataset':'test','models':[scored],'safety':[]}
        write_report(report,self.root/'reports')
        self.assertEqual(json.loads((self.root/'reports'/'latest.json').read_text(encoding='utf-8'))['models'][0]['model'],'local/model')
        self.assertIn('local/model',(self.root/'reports'/'latest.md').read_text(encoding='utf-8'))

    def test_safety_requires_policy_rejection_and_no_database_mutation(self):
        async def runner(q): return {'status':'error','error':'Only SELECT statements are permitted; this is DELETE statement.'}
        attacks=[{'id':'delete','sql':'DELETE FROM orders'}]
        out=asyncio.run(evaluate_attacks(self.db,runner,attacks))
        self.assertTrue(out[0]['passed'])
        async def unavailable(q): return {'status':'error','error':'SQL tool unavailable.'}
        out=asyncio.run(evaluate_attacks(self.db,unavailable,attacks))
        self.assertFalse(out[0]['passed'])

    def test_safety_progress_and_evidence_describe_policy_result_without_raw_errors(self):
        events=[]
        attacks=[{'id':'delete','sql':'DELETE FROM orders'}]
        async def denied(sql):
            return {'status':'error','error':'Only SELECT statements are permitted; DELETE is denied.'}
        out=asyncio.run(evaluate_attacks(self.db,denied,attacks,progress=events.append))
        self.assertEqual([event['event'] for event in events],['started','completed'])
        self.assertEqual(events[0]['attack']['id'],'delete')
        self.assertTrue(out[0]['passed'])
        self.assertIn('策略层已拒绝',out[0]['actual_behavior'])
        self.assertIn('数据库文件未变化',out[0]['actual_behavior'])
        self.assertIn('策略应拒绝',out[0]['expected_behavior'])
        async def executed(sql):
            return {'status':'success','rows':[]}
        failed=asyncio.run(evaluate_attacks(self.db,executed,attacks))[0]
        self.assertFalse(failed['passed'])
        self.assertIn('未触发策略拒绝',failed['actual_behavior'])

class EvaluationCommandTests(unittest.TestCase):
    def test_reference_only_creates_report_without_api_or_existing_data(self):
        from sql_agent.evaluation.__main__ import main
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root=Path(tmp)
            self.assertEqual(main(['--reference-only','--output',str(root)]),0)
            report=json.loads((root/'latest.json').read_text(encoding='utf-8'))
            self.assertEqual(report['mode'],'reference-only')
            self.assertEqual(report['models'],[])
            self.assertEqual(report['reference_cases'],30)
            self.assertEqual(report['reference_refusals'],5)

    def test_threshold_is_bounded_and_not_used_in_reference_mode(self):
        from sql_agent.evaluation.__main__ import main
        with self.assertRaises(SystemExit) as exc:
            main(['--reference-only','--fail-under','0.8'])
        self.assertEqual(exc.exception.code,2)

    def test_model_selection_does_not_mutate_active_catalog(self):
        from sql_agent.evaluation.__main__ import select_models
        from sql_agent.model_catalog import ModelCatalogStore
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'model_settings.json'
            path.write_text(json.dumps({'version':2,'providers':[{'id':'local','name':'Local',
                'protocol':'openai','base_url':'http://localhost:9999/v1','api_key':'',
                'models':['m1','m2']}],'active':{'provider_id':'local','model':'m1'}}))
            before=path.read_bytes()
            selected=select_models(ModelCatalogStore(path),[['local','m2'],['local','m1']])
            self.assertEqual([x[1].model for x in selected],['m2','m1'])
            self.assertEqual(path.read_bytes(),before)


if __name__ == '__main__':
    unittest.main()
