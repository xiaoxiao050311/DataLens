/* Download saved evidence without running the model or database again. */
(function (root) {
  'use strict';
  function save(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }
  async function fetchFile(path, options = {}) {
    const response = await fetch(path, {cache:'no-store', ...options});
    if (!response.ok) {
      let detail;
      try { detail = (await response.json()).detail; } catch (_) {}
      throw new Error(typeof detail === 'string' ? detail : '请求失败（'+response.status+'）');
    }
    return response;
  }
  async function png(svg) {
    const url = URL.createObjectURL(new Blob([svg], {type:'image/svg+xml;charset=utf-8'}));
    try {
      const image = new Image();
      await new Promise((resolve, reject) => {
        image.onload = resolve;
        image.onerror = () => reject(new Error('无法生成 PNG，请尝试 SVG。'));
        image.src = url;
      });
      const canvas = document.createElement('canvas');
      canvas.width = image.naturalWidth * 2;
      canvas.height = image.naturalHeight * 2;
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0,0,canvas.width,canvas.height);
      ctx.drawImage(image,0,0,canvas.width,canvas.height);
      return await new Promise((resolve,reject) => canvas.toBlob(blob => blob
        ? resolve(blob) : reject(new Error('PNG 生成失败，请尝试 SVG。')), 'image/png'));
    } finally { URL.revokeObjectURL(url); }
  }
  const baseName = turn => 'sql-analyst-agent-analysis-'+turn.id;
  const turnPath = (session,turn) => '/api/conversations/'+encodeURIComponent(session)+'/turns/'+encodeURIComponent(turn.id);
  async function chartExport(turn, spec, format, chartIndex, generic, fieldUnits = {}) {
    const svg = root.SalesCharts.exportSVG(spec,generic,fieldUnits);
    const blob = format==='png' ? await png(svg) : new Blob([svg], {type:'image/svg+xml;charset=utf-8'});
    save(blob,baseName(turn)+'-query-'+(spec.queryIndex+1)+'-chart-'+(chartIndex+1)+'.'+format);
  }
  async function csvExport(session, turn, index, query) {
    const res = await fetchFile(turnPath(session,turn)+'/queries/'+(index+1)+'/csv');
    save(await res.blob(),baseName(turn)+'-query-'+(index+1)+(query.truncated?'-partial':'')+'.csv');
  }
  async function aiTableExport(session, turn, index, rows) {
    const response = await fetchFile(turnPath(session,turn)+'/ai-tables/'+(index+1)+'/xlsx', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({rows})
    });
    save(await response.blob(),baseName(turn)+'-ai-table-'+(index+1)+'.xlsx');
  }
  async function reportExport(session, turn, format, generic, fieldUnits = {}) {
    const res = await fetchFile(turnPath(session,turn)+'/export/'+format);
    if (format !== 'html') {
      save(await res.blob(),baseName(turn)+'.'+format);
      return;
    }
    const parser = new DOMParser();
    const doc = parser.parseFromString(await res.text(),'text/html');
    if (doc.head) {
      const style = doc.createElement('style');
      style.setAttribute('data-notion-report', 'true');
      style.textContent = [
        'body{background:#f6f5f4;color:#31302e;font-family:Inter,"PingFang SC","Microsoft YaHei","Noto Sans CJK SC",system-ui,sans-serif;line-height:1.7;}',
        'main,.report,.container,article{background:#ffffff;border:1px solid #e6e6e6;border-radius:12px;color:#31302e;}',
        'h1,h2,h3,h4{color:#1f1e1c;}',
        'h2{border-bottom-color:#e6e6e6;}',
        '.meta{color:#615d59;}',
        '.note{background:#fff6ed;border:1px solid #f5d9bf;color:#9a4700;}',
        'a{color:#0075de;}',
        'table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;}',
        'th,td{border:1px solid #e6e6e6;padding:8px 10px;}',
        'th{background:#f6f5f4;color:#615d59;}',
        'pre,code{background:#f6f5f4;color:#1f1e1c;border-color:#e6e6e6;font-family:"JetBrains Mono","Cascadia Mono",ui-monospace,Consolas,monospace;}',
        '#report-charts svg{display:block;max-width:100%;height:auto;margin:12px 0;border:1px solid #e6e6e6;border-radius:12px;background:#ffffff;}',
        '@media print{body{background:#ffffff;}main,.report,.container,article{border:0;}}'
      ].join('\n');
      doc.head.append(style);
    }
    const section = doc.getElementById('report-charts');
    const charts = root.SalesCharts.buildChartSpecs(turn.query_results,generic,turn.question).charts;
    if (section && charts.length) {
      const heading=doc.createElement('h2');
      heading.textContent='数据可视化（基于已保存的查询结果）';
      section.append(heading);
      for(const spec of charts) {
        const svg=parser.parseFromString(root.SalesCharts.exportSVG(spec,generic,fieldUnits),'image/svg+xml');
        if(svg.documentElement.localName !== 'svg') throw new Error('图表 SVG 生成失败。');
        section.append(doc.importNode(svg.documentElement,true));
      }
    }
    save(new Blob(['<!doctype html>\n',doc.documentElement.outerHTML],{type:'text/html;charset=utf-8'}),baseName(turn)+'.html');
  }
  root.SalesExports={chartExport,csvExport,aiTableExport,reportExport};
})(typeof globalThis !== 'undefined' ? globalThis : this);
