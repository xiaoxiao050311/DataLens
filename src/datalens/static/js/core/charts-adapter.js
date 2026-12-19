export function renderChartsInto(target, queries, options = {}) {
  const {
    generic = true,
    onDownload = null,
    fieldUnits = {},
    question = '',
    containerWidth = 0,
  } = options;

  if (!target) return 0;
  const chartsLib = globalThis.SalesCharts;
  if (!chartsLib) {
    target.replaceChildren();
    target.hidden = true;
    return 0;
  }
  try {
    return chartsLib.renderCharts(target, queries, generic, onDownload, fieldUnits, question, containerWidth);
  } catch (_) {
    target.replaceChildren();
    target.hidden = false;
    target.textContent = '图表暂时无法显示，请查看原始查询结果。';
    return 0;
  }
}

export async function exportChartFile(turn, spec, format, chartIndex, fieldUnits = {}) {
  const exporter = globalThis.SalesExports;
  if (!exporter) throw new Error('导出模块尚未就绪。');
  return exporter.chartExport(turn, spec, format, chartIndex, true, fieldUnits);
}

export async function exportQueryCsvFile(sessionId, turn, rawIndex, query) {
  const exporter = globalThis.SalesExports;
  if (!exporter) throw new Error('导出模块尚未就绪。');
  // rawIndex is 0-based index into original turn.query_results; SalesExports adds +1 for 1-based backend API.
  return exporter.csvExport(sessionId, turn, rawIndex, query);
}

export async function exportAiTableXlsxFile(sessionId, turn, tableIndex1Based, rows) {
  const exporter = globalThis.SalesExports;
  if (!exporter) throw new Error('导出模块尚未就绪。');
  // SalesExports expects 0-based index internally and adds +1 for the backend 1-based table_index endpoint.
  return exporter.aiTableExport(sessionId, turn, tableIndex1Based - 1, rows);
}

export async function exportTurnReportFile(sessionId, turn, format, fieldUnits = {}) {
  const exporter = globalThis.SalesExports;
  if (!exporter) throw new Error('导出模块尚未就绪。');
  return exporter.reportExport(sessionId, turn, format, true, fieldUnits);
}
