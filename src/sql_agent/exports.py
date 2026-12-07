"""Offline exports of saved analysis evidence; never execute SQL or call a model."""
from __future__ import annotations

import csv
import html
import io
import re

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE


class ExportError(ValueError):
    pass


ERROR_LABELS = {
    "POLICY_DENIED": "安全策略拦截", "QUERY_INVALID": "SQL 语句错误", "RESOURCE_LIMIT": "资源限制",
    "TIMEOUT": "执行超时", "DB_UNAVAILABLE": "数据库不可用", "DB_BUSY": "数据库繁忙",
    "TOOL_UNAVAILABLE": "查询工具不可用", "INVALID_TOOL_RESPONSE": "工具响应无效",
}
NOTE = "AI 分析是模型生成的解释，不等同于数据库原始结果。导出的是历史保存的查询快照，不重新查询数据库。"


def query_status(query):
    if query.get("status") == "success":
        count = len(query.get("rows", []))
        reason = {"row_limit": "行数限制", "byte_limit": "体积限制"}.get(query.get("truncation_reason"), "原因未记录")
        return f"查询成功，返回 {count} 行" + (f"（已截断：{reason}；仅部分数据）" if query.get("truncated") else "")
    if query.get("status") == "error":
        return ERROR_LABELS.get(query.get("error_code"), "查询失败")
    return "历史 SQL，未记录执行状态"


def queries_for(turn):
    return turn.get("query_results") or [{"sql": sql} for sql in turn.get("sql", [])]


def display(value):
    return "NULL" if value is None else str(value)


def csv_cell(value):
    if value is None:
        return "NULL"
    if isinstance(value, str):
        # Prevent spreadsheet formula injection (only text, not negative numbers).
        if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
    return value


def export_csv(turn, index):
    queries = turn.get("query_results", [])
    if index < 1 or index > len(queries) or queries[index-1].get("status") != "success":
        raise ExportError("该查询没有可导出的数据库结果。")
    query = queries[index-1]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow([csv_cell(c) for c in query["columns"]])
    writer.writerows([csv_cell(v) for v in row] for row in query["rows"])
    return buffer.getvalue().encode("utf-8-sig")


def _excel_cell(value):
    if isinstance(value, str):
        if len(value) > 32767 or ILLEGAL_CHARACTERS_RE.search(value):
            raise ExportError("数据包含 Excel 无法无损保存的长文本或控制字符，请改用 CSV 或 HTML 导出。")
    # Excel stores only about 15 significant digits in numeric cells.
    if type(value) is int and abs(value) >= 10**15:
        return str(value)
    if type(value) is float and (abs(value) >= 10**15 or len(re.sub(r"[^0-9]", "", repr(value))) > 15):
        return repr(value)
    return value


def export_xlsx(turn):
    book = Workbook()
    info = book.active
    info.title = "查询说明"

    def write(sheet, values):
        row = sheet.max_row + 1 if sheet.cell(1,1).value is not None else 1
        for index, value in enumerate(values, 1):
            value = _excel_cell(value)
            cell = sheet.cell(row, index, value)
            if isinstance(value, str):
                cell.data_type = "s"  # Never permit formula cells from data.
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        return row

    def style_header(sheet, row):
        for cell in sheet[row]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="176346")

    write(info, ["Sales Studio", "已保存的分析数据"])
    style_header(info,1)
    for label,value in [("会话",turn["title"]),("数据源",turn["source_name"]),("记录时间 (UTC)",turn["created_at"]),
                        ("问题",turn["question"]),("说明",NOTE),
                        ("空值", "Excel 空单元格表示 NULL 或空文本；CSV/HTML 可查看 NULL 标记。超过 15 位的数值保留为文本。")]:
        write(info,[label,value])
    head = write(info, ["查询", "状态", "执行 SQL", "查询错误", "耗时 (ms)"])
    style_header(info,head)
    for index, query in enumerate(queries_for(turn), 1):
        write(info,[f"查询 {index}",query_status(query),query.get("sql",""),query.get("error"),query.get("duration_ms")])
        if query.get("status") != "success":
            continue
        sheet = book.create_sheet(f"查询{index}")
        write(sheet, query["columns"])
        style_header(sheet,1)
        for row in query["rows"]:
            # Explicit row number preserves even all-NULL rows.
            n = sheet.max_row + 1
            for j, value in enumerate(row, 1):
                cell = sheet.cell(n,j,_excel_cell(value))
                if isinstance(cell.value,str):
                    cell.data_type = "s"
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for c, label in enumerate(query["columns"],1):
            sheet.column_dimensions[get_column_letter(c)].width = min(36,max(14,len(label)+3))
    for index,width in enumerate([19,42,75,45,16],1):
        info.column_dimensions[get_column_letter(index)].width = width
    info.freeze_panes = "A2"
    output = io.BytesIO()
    try:
        book.save(output)
    finally:
        book.close()
    return output.getvalue()


def _md(value):
    return html.escape(display(value), quote=False).replace("|", r"\|").replace("\n", "<br>").replace("\r", "")


def _fence(text, language=""):
    fence = "`" * max(3, max((len(m) for m in re.findall(r"`+", text)), default=0) + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _stats(turn):
    stats = turn.get("run_stats") or {}
    if not stats:
        return "执行统计未记录。"
    duration = stats.get("duration_ms")
    text = f"分析用时 {duration / 1000:.2f} 秒" if isinstance(duration,(int,float)) else "分析用时未记录"
    text += f" · 模型调用 {stats.get('model_calls','未记录')} 次 · 工具调用 {stats.get('tool_calls','未记录')} 次"
    usage = stats.get("usage")
    text += f" · Token 合计 {usage['total_tokens']}" if usage and "total_tokens" in usage else " · Token 用量未完整记录"
    return text


def export_markdown(turn):
    lines = ["# Sales Studio · 分析报告", "", f"- 会话：{_md(turn['title'])}", f"- 数据源：{_md(turn['source_name'])}",
             f"- 记录时间（UTC）：{_md(turn['created_at'])}", "", f"> {NOTE}", "", "## 分析问题", "",
             _md(turn["question"]), "", "## AI 分析（模型生成）", "",
             html.escape(turn["answer"],quote=False), "", "## 执行统计", "", _stats(turn), "",
             "## 数据库查询证据", ""]
    queries = queries_for(turn)
    if not queries:
        lines += ["未记录 SQL 查询。", ""]
    for index, query in enumerate(queries,1):
        lines += [f"### 查询 {index} · {query_status(query)}", "", _fence(query.get("sql",""),"sql"), ""]
        if query.get("status") == "success":
            lines += ["| " + " | ".join(_md(c) for c in query["columns"]) + " |",
                      "| " + " | ".join("---" for _ in query["columns"]) + " |"]
            lines += ["| " + " | ".join(_md(v) for v in row) + " |" for row in query["rows"]]
            if not query["rows"]:
                lines += ["", "查询成功，未返回数据。"]
        elif query.get("error"):
            lines += [_md(query["error"])]
        lines += [""]
    return "\n".join(lines).encode("utf-8")


def _inline(text):
    safe = html.escape(text)
    return re.sub(r"`([^`]+)`|\*\*(.+?)\*\*", lambda m: f"<code>{m[1]}</code>" if m[1] else f"<strong>{m[2]}</strong>", safe)


def _table(columns, rows, *, inline=False):
    fmt = _inline if inline else lambda v: html.escape(display(v))
    head = "".join(f"<th>{fmt(c)}</th>" for c in columns)
    body = "".join("<tr>"+"".join(f"<td>{fmt(v)}</td>" for v in row)+"</tr>" for row in rows)
    return f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _answer_html(text):
    # Small, safe Markdown subset matching the chat renderer. Never emit raw model HTML.
    lines = text.replace("\r\n","\n").split("\n")
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip():
            continue
        if line.strip().startswith("```"):
            block = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                block.append(lines[i]); i += 1
            i += 1
            out.append("<pre>"+html.escape("\n".join(block))+"</pre>")
        elif (heading := re.match(r"^\s*(#{1,6})\s+(.+)$",line)):
            level = min(6,max(3,len(heading[1])+1))
            out.append(f"<h{level}>{_inline(heading[2])}</h{level}>")
        elif line.strip().startswith("|") and i < len(lines) and re.fullmatch(r"\s*\|[\s:|\-]+\|\s*",lines[i]):
            header = line.strip().strip("|").split("|")
            i += 1
            rows=[]
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip().strip("|").split("|")); i+=1
            out.append(_table([c.strip() for c in header],[[v.strip() for v in r] for r in rows],inline=True))
        else:
            out.append("<p>"+_inline(line)+"</p>")
    return "".join(out)


def export_html(turn):
    esc = html.escape
    evidence = []
    for index, query in enumerate(queries_for(turn),1):
        section = [f"<section><h3>查询 {index} · {esc(query_status(query))}</h3>",
                   "<pre>"+esc(query.get("sql",""))+"</pre>"]
        if query.get("status") == "success":
            section.append(_table(query["columns"],query["rows"]))
            if not query["rows"]:
                section.append("<p>查询成功，未返回数据。</p>")
        elif query.get("error"):
            section.append("<p>"+esc(query["error"])+"</p>")
        section.append("</section>")
        evidence.append("".join(section))
    if not evidence:
        evidence.append("<p>未记录 SQL 查询。</p>")
    css = """body{font-family:system-ui,'Microsoft YaHei',sans-serif;color:#233c31;background:#f4f7f5;margin:0;line-height:1.6}main{max-width:1050px;margin:24px auto;padding:32px;background:#fff}h1,h2,h3,h4{color:#19543b;line-height:1.35}h2{border-bottom:1px solid #dbe8df;padding-bottom:7px;margin-top:28px}.meta{font-size:13px;color:#587264}.note{padding:12px;background:#eef5ef;border-left:3px solid #23714c}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f0f5f1;padding:12px;border-radius:6px;font-size:12px}p{overflow-wrap:anywhere}.table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;padding:8px;border-bottom:1px solid #dbe8df;white-space:pre-wrap;overflow-wrap:anywhere}th{background:#eaf2ed}#report-charts:empty{display:none}#report-charts svg{display:block;width:100%;height:auto;margin:12px 0;break-inside:avoid}section{margin-bottom:18px}@media print{body{background:#fff}main{margin:0;padding:0;max-width:none}thead{display:table-header-group}tr{break-inside:avoid}pre{border:1px solid #ddd}#report-charts svg{max-height:90vh;break-inside:avoid}}"""
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<meta http-equiv="Content-Security-Policy" content="default-src &apos;none&apos;; style-src &apos;unsafe-inline&apos;; img-src data:; base-uri &apos;none&apos;; form-action &apos;none&apos;"><title>Sales Studio 分析报告</title><style>{css}</style></head><body><main>'
            f'<h1>Sales Studio · 分析报告</h1><p class="meta">会话：{esc(turn["title"])} · 数据源：{esc(turn["source_name"])}<br>'
            f'记录时间（UTC）：{esc(turn["created_at"])}</p><p class="note">{NOTE}</p>'
            f'<h2>分析问题</h2><p>{esc(turn["question"])}</p><h2>AI 分析（模型生成）</h2>{_answer_html(turn["answer"])}'
            f'<div id="report-charts"></div><h2>执行统计</h2><p>{esc(_stats(turn))}</p>'
            f'<h2>数据库查询证据</h2>{"".join(evidence)}</main></body></html>').encode("utf-8")
