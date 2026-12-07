import csv
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from sql_agent.ecommerce import build_demo_database
from sql_agent.exports import ExportError, export_csv, export_html, export_markdown, export_xlsx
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
            "source_name":"模拟数据","source_id":"demo","created_at":"2025-01-01 12:00:00",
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
        book=load_workbook(io.BytesIO(export_xlsx(sample())))
        self.assertEqual(book.sheetnames,["查询说明","查询2","查询3"])
        sheet=book["查询2"]
        self.assertEqual(sheet["B2"].value,-12)
        self.assertEqual(sheet["C2"].value,"=1+1")
        self.assertEqual(sheet["C2"].data_type,"s")
        self.assertEqual(sheet["D2"].value,"123456789012345678")
        self.assertIsNone(sheet["A4"].value)
        self.assertEqual(sheet["A5"].value,"上海")
        self.assertEqual(book["查询3"].max_row,1)
        self.assertIn("仅部分数据",str(list(book["查询说明"].values)))
        book.close()
        saved=sample()
        saved["query_results"][1]["rows"][0][2]="a"*32768
        with self.assertRaises(ExportError):
            export_xlsx(saved)

    def test_reports_and_legacy(self):
        saved=sample()
        md=export_markdown(saved).decode()
        report=export_html(saved).decode()
        for value in ("数据库查询证据","AI 分析（模型生成）","模拟数据","仅部分数据","广州","NULL","SELECT city"):
            self.assertIn(value,md)
            self.assertIn(value,report)
        self.assertIn("&lt;script&gt;",report)
        self.assertNotIn("<script>",report)
        self.assertIn('id="report-charts"',report)
        self.assertIn("Content-Security-Policy",report)
        saved["query_results"]=[]
        self.assertIn("未记录执行状态",export_markdown(saved).decode())
        self.assertEqual(load_workbook(io.BytesIO(export_xlsx(saved))).sheetnames,["查询说明"])

    def test_read_saved_turn_only(self):
        with TemporaryDirectory() as folder:
            data=Path(folder)/'sales.db'
            history=Path(folder)/'history.db'
            build_demo_database(data)
            store=HistoryStore(history)
            store.initialize()
            results=evidence()
            turn=store.append(None,0,"城市数据","已完成", [q["sql"] for q in results], results)
            other=store.append(None,0,"其他会话","其他",[],[])
            async def forbidden(*args, **kwargs):
                raise AssertionError("export must not call a model")
            with TestClient(create_app(data,history,agent_runner=forbidden),base_url='http://localhost') as client:
                path=f"/api/conversations/{turn['session_id']}/turns/{turn['id']}"
                for fmt in ("xlsx","md","html"):
                    response=client.get(f"{path}/export/{fmt}")
                    self.assertEqual(response.status_code,200,response.text[:100])
                    self.assertIn("attachment;",response.headers["content-disposition"])
                    self.assertEqual(response.headers["cache-control"],"no-store")
                response=client.get(f"{path}/queries/2/csv")
                self.assertEqual(response.status_code,200)
                self.assertIn("-partial.csv",response.headers["content-disposition"])
                self.assertEqual(client.get(f"{path}/queries/1/csv").status_code,409)
                self.assertEqual(client.get(f"/api/conversations/{other['session_id']}/turns/{turn['id']}/export/md").status_code,404)
                self.assertEqual(client.get(f"{path}/export/md",headers={"Origin":"https://other.example"}).status_code,403)
                self.assertEqual(client.delete(f"/api/history/{turn['id']}").status_code,200)
                self.assertEqual(client.get(f"{path}/export/md").status_code,404)


if __name__ == "__main__":
    unittest.main()
