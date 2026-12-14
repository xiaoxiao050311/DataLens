import csv
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from sql_agent.exports import ExportError, export_csv, export_html, export_markdown, export_ai_table
from sql_agent.history import HistoryStore
from sql_agent.web import create_app


def evidence():
    return [
        {"sql":"SELECT 1", "status":"error", "error":"SQL 被拦截", "error_code":"POLICY_DENIED", "duration_ms":1},
        {"sql":"SELECT city, amount, note, big FROM sales", "status":"success",
         "columns":["城市","amount","note","big"],
         "rows":[["广州",-12,"=1+1",123456789012345678],["深圳",0,"<script>alert(1)</script>",None],
                 [None,None,None,None],["上海",4,"@SUM(A1)",5]],
         "truncated":True,"truncation_reason":"row_limit","duration_ms":2.5},
        {"sql":"SELECT city FROM sales WHERE 1=0", "status":"success", "columns":["city"],
         "rows":[],"truncated":False,"duration_ms":1}
    ]


def sample():
    results=evidence()
    return {"id":1,"title":"分析<标题>","question":"各城市销售额？","answer":"## 结论\n**广州**\n<script>alert(1)</script>",
            "source_name":"测试数据源","source_id":"a"*32,"created_at":"2025-01-01 12:00:00",
            "query_results":results,"sql":[q["sql"] for q in results],"run_stats":{}}


class ExportTests(unittest.TestCase):
    def test_csv(self):
        saved=sample()
        raw=export_csv(saved,2)
        self.assertTrue(raw.startswith(b'\xef\xbb\xbf'))
        rows=list(csv.reader(io.StringIO(raw.decode('utf-8-sig'))))
        self.assertEqual(rows[1],["广州","-12","'=1+1","123456789012345678"])
        self.assertEqual(rows[3],["NULL"]*4)
        self.assertEqual(rows[4][2],"'@SUM(A1)")
        self.assertEqual(export_csv(saved,3).decode('utf-8-sig').strip(),"city")
        for index in (0,1,4):
            with self.assertRaises(ExportError):
                export_csv(saved,index)

    def test_excel(self):
        rows = [["月份","销售额 (CNY)","客单价 (CNY)","环比变化"],
                ["2025-01","¥68,400.00","¥478.32","—"],
                ["2025-02","¥82,601.00","¥500.61","+20.8%"],
                ["=1+1","123456789012345678","<script>","@SUM(A1)"]]
        book=load_workbook(io.BytesIO(export_ai_table(rows)))
        self.assertEqual(book.sheetnames,["AI整理表格"])
        self.assertEqual(book.properties.title,"DataLens · AI 整理的表格")
        sheet=book.active
        self.assertEqual([list(row) for row in sheet.values],rows)
        self.assertTrue(all(cell.data_type=="s" for row in sheet for cell in row))
        book.close()
        for invalid in ([],[[]],[["a"*32768]],[["x"]*101],[["\x01"]]):
            with self.assertRaises(ExportError):
                export_ai_table(invalid)

    def test_reports_and_legacy(self):
        saved=sample()
        md=export_markdown(saved).decode()
        report=export_html(saved).decode()
        self.assertTrue(md.startswith("# DataLens · 分析报告"))
        self.assertIn("<title>DataLens 分析报告</title>",report)
        self.assertIn("<h1>DataLens · 分析报告</h1>",report)
        for value in ("数据库查询证据","AI 分析（模型生成）","测试数据源","仅部分数据","广州","NULL","SELECT city"):
            self.assertIn(value,md)
            self.assertIn(value,report)
        self.assertIn("&lt;script&gt;",report)
        self.assertNotIn("<script>",report)
        self.assertIn('id="report-charts"',report)
        self.assertIn("Content-Security-Policy",report)
        saved["query_results"]=[]
        self.assertIn("未记录执行状态",export_markdown(saved).decode())

    def test_reports_format_only_valid_evidence_references(self):
        saved=sample()
        tick=chr(96)
        saved["answer"]="Supported [[query:2]]. Failed [[query:1]]. Missing [[query:99]]. Literal "+tick+"[[query:2]]"+tick+".\n"+tick*3+"text\n[[query:2]]\n"+tick*3
        for rendered in (export_markdown(saved).decode(), export_html(saved).decode()):
            self.assertIn("Supported \uFF08\u67E5\u8BE2 2\uFF09.", rendered)
            self.assertIn("Failed [[query:1]].", rendered)
            self.assertIn("Missing [[query:99]].", rendered)
            self.assertEqual(rendered.count("[[query:2]]"), 2)

    def test_history_citations_are_readable_without_claiming_the_report_contains_original_rows(self):
        saved = sample()
        saved["query_results"] = []
        saved["sql"] = []
        saved["run_stats"] = {"historical_evidence": {"turn_id": 42, "queries": [2]}}
        saved["answer"] = ("收入 900 [[history-query:2]]。[[history-query:99]] [[query:2]]\n"
                           "\x60[[history-query:2]]\x60\n\x60\x60\x60text\n[[history-query:2]]\n\x60\x60\x60")
        for rendered in (export_markdown(saved).decode(), export_html(saved).decode()):
            self.assertIn("收入 900 （原查询 2）", rendered)
            self.assertIn("原查询结果未随本报告导出，请回原会话核对。", rendered)
            self.assertIn("[[history-query:99]]", rendered)
            self.assertIn("[[query:2]]", rendered)
            self.assertEqual(rendered.count("[[history-query:2]]"), 2)

    def test_read_saved_turn_only(self):
        with TemporaryDirectory() as folder:
            history=Path(folder)/'history.db'
            store=HistoryStore(history)
            store.initialize()
            results=evidence()
            turn=store.append(None,0,"城市数据","已完成", [q["sql"] for q in results], results,
                               source_id='a'*32, source_name='测试数据源')
            other=store.append(None,0,"其他会话","其他",[],[],
                                source_id='a'*32, source_name='测试数据源')
            async def forbidden(*args, **kwargs):
                raise AssertionError("export must not call a model")
            with TestClient(create_app(history,agent_runner=forbidden),base_url='http://localhost') as client:
                self.assertEqual(client.app.title,"DataLens")
                path=f"/api/conversations/{turn['session_id']}/turns/{turn['id']}"
                for fmt in ("md","html"):
                    response=client.get(f"{path}/export/{fmt}")
                    self.assertEqual(response.status_code,200,response.text[:100])
                    self.assertIn("attachment;",response.headers["content-disposition"])
                    self.assertIn("datalens-analysis-",response.headers["content-disposition"])
                    self.assertEqual(response.headers["cache-control"],"no-store")
                rows=[["月份","客单价","环比变化"],["2025-02","¥500.61","+20.8%"]]
                table_path=f"{path}/ai-tables/1/xlsx"
                response=client.post(table_path,json={"rows":rows})
                self.assertEqual(response.status_code,200)
                self.assertIn("datalens-analysis-",response.headers["content-disposition"])
                self.assertIn("-ai-table-1.xlsx",response.headers["content-disposition"])
                self.assertEqual([list(row) for row in load_workbook(io.BytesIO(response.content)).active.values],rows)
                self.assertEqual(client.get(f"{path}/export/xlsx").status_code,422)
                self.assertEqual(client.post(table_path,json={"rows":rows},headers={"Origin":"https://other.example"}).status_code,403)
                self.assertEqual(client.post(f"/api/conversations/{other['session_id']}/turns/{turn['id']}/ai-tables/1/xlsx",json={"rows":rows}).status_code,404)
                response=client.get(f"{path}/queries/2/csv")
                self.assertEqual(response.status_code,200)
                self.assertIn("datalens-analysis-",response.headers["content-disposition"])
                self.assertIn("-partial.csv",response.headers["content-disposition"])
                self.assertEqual(client.get(f"{path}/queries/1/csv").status_code,409)
                self.assertEqual(client.get(f"/api/conversations/{other['session_id']}/turns/{turn['id']}/export/md").status_code,404)
                self.assertEqual(client.get(f"{path}/export/md",headers={"Origin":"https://other.example"}).status_code,403)
                self.assertEqual(client.delete(f"/api/history/{turn['id']}").status_code,200)
                self.assertEqual(client.get(f"{path}/export/md").status_code,404)


if __name__ == "__main__":
    unittest.main()
