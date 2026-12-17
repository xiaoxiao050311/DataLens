const CITATION_TOKEN = /<[^<>\r\n]*>|`[^`]+`|\\\[\[(?:query|history-query):[1-9]\d*\]\]|\[\[(query|history-query):([1-9]\d*)\]\]/g;

export function formatEvidenceReferences(answer, { current, historical }) {
  let fenced = false;
  return String(answer ?? '').split(/(\r?\n)/).map(line => {
    const content = line.trimStart();
    if (content.startsWith('```')) {
      fenced = !fenced;
      return line;
    }
    if (fenced || content.startsWith('|')) return line;
    return line.replace(CITATION_TOKEN, (literal, kind, digits) => {
      const index = Number(digits);
      if (!Number.isSafeInteger(index)) return literal;
      const past = kind === 'history-query';
      if (!(past ? historical : current).has(index)) return literal;
      return '（' + (past ? '原查询 ' : '查询 ') + index + '）';
    });
  }).join('');
}

function appendInlineCitations(element, text, queryCitation) {
  if (!queryCitation) {
    element.append(document.createTextNode(text));
    return;
  }
  let position = 0;
  for (const match of text.matchAll(CITATION_TOKEN)) {
    const number = Number(match[2]);
    if (!Number.isSafeInteger(number)) continue;
    const button = queryCitation(number, match[1]);
    if (!button) continue;
    element.append(document.createTextNode(text.slice(position, match.index)), button);
    position = match.index + match[0].length;
  }
  element.append(document.createTextNode(text.slice(position)));
}

function addInlineText(element, text, queryCitation = null) {
  let position = 0;
  // Pure DOM construction; model output is never inserted as HTML.
  for (const match of String(text || '').matchAll(/`([^`]+)`|\*\*(.+?)\*\*/g)) {
    appendInlineCitations(element, text.slice(position, match.index), queryCitation);
    const formatted = document.createElement(match[1] !== undefined ? 'code' : 'strong');
    if (match[1] !== undefined) formatted.textContent = match[1];
    else appendInlineCitations(formatted, match[2], queryCitation);
    element.append(formatted);
    position = match.index + match[0].length;
  }
  appendInlineCitations(element, text.slice(position), queryCitation);
}

export function stripModelGeneratedSvg(answer) {
  return String(answer ?? '')
    .replace(/^\s*(?:图表|柱状图|条形图|折线图|环形图|饼图)\s*[:：]\s*$/gim, '')
    .replace(/<svg\b[\s\S]*?(?:<\/svg\s*>|$)/gi, '')
    .replace(/<\/?svg\b[^>]*>/gi, '');
}

/**
 * Single-pass Markdown parser:
 * - Never injects raw HTML.
 * - Extracts 1-based AI tables once (`aiTables`).
 * - Optionally replaces inline tables with lightweight anchor buttons (`onTableClick`).
 */
export function renderMarkdownAnswer(target, answer, options = {}) {
  const {
    collapseTablesAsAnchors = true,
    onTableClick = null,
    onTableDownload = null,
    queryCitation = null,
  } = options;

  target.replaceChildren();
  const lines = stripModelGeneratedSvg(answer).replace(/\r\n/g, '\n').split('\n');
  const aiTables = [];
  const listItem = /^\s*(?:(\d+)[.)]|([-+*]))\s+(.+)$/;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const heading = line.match(/^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$/);
    if (heading) {
      const title = document.createElement('h' + Math.max(2, Math.min(4, heading[1].length)));
      addInlineText(title, heading[2], queryCitation);
      target.append(title);
      continue;
    }

    if (/^ {0,3}```/.test(line)) {
      const pre = document.createElement('pre');
      const code = document.createElement('code');
      const content = [];
      i++;
      while (i < lines.length && !/^ {0,3}```\s*$/.test(lines[i])) content.push(lines[i++]);
      code.textContent = content.join('\n');
      pre.append(code);
      target.append(pre);
      continue;
    }

    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      target.append(document.createElement('hr'));
      continue;
    }

    if (/^\s*>\s?/.test(line)) {
      const quote = document.createElement('blockquote');
      const quoteLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        quoteLines.push(lines[i].replace(/^\s*>\s?/, ''));
        i++;
      }
      i--;
      const p = document.createElement('p');
      addInlineText(p, quoteLines.join(' '), queryCitation);
      quote.append(p);
      target.append(quote);
      continue;
    }

    const item = line.match(listItem);
    if (item) {
      const ordered = Boolean(item[1]);
      const list = document.createElement(ordered ? 'ol' : 'ul');
      if (ordered) list.setAttribute('start', item[1]);
      while (i < lines.length) {
        const next = lines[i].match(listItem);
        if (!next || Boolean(next[1]) !== ordered) break;
        const li = document.createElement('li');
        addInlineText(li, next[3], queryCitation);
        list.append(li);
        i++;
        if (i + 1 < lines.length && !lines[i].trim()) {
          const following = lines[i + 1].match(listItem);
          if (following && Boolean(following[1]) === ordered) i++;
        }
      }
      target.append(list);
      i--;
      continue;
    }

    if (line.trim().startsWith('|') && i + 1 < lines.length && /^\s*\|[\s:|\-]+\|\s*$/.test(lines[i + 1])) {
      const rows = [];
      const parseCells = (rawLine) => rawLine.trim().slice(1, -1).split('|').map((cellText) => {
        const probe = document.createElement('span');
        addInlineText(probe, cellText.trim());
        return probe.textContent;
      });
      rows.push(parseCells(lines[i]));
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(parseCells(lines[i++]));
      }
      i--;

      const tableIndex = aiTables.length + 1;
      aiTables.push({
        tableIndex,
        headers: rows[0] || [],
        rows,
        dataRowCount: Math.max(0, rows.length - 1),
      });

      if (collapseTablesAsAnchors) {
        const anchor = document.createElement('button');
        anchor.type = 'button';
        anchor.className = 'ai-table-anchor';
        anchor.setAttribute('aria-label', `在右侧工作区查看 AI 整理表格 ${tableIndex}`);

        const left = document.createElement('span');
        left.className = 'ai-table-anchor-left';
        left.textContent = `AI 整理表格 ${tableIndex}（${Math.max(0, rows.length - 1)} 行 · 非原始库表）`;

        const right = document.createElement('span');
        right.textContent = '在数据结果中查看 →';
        anchor.append(left, right);
        if (onTableClick) {
          anchor.addEventListener('click', () => onTableClick(tableIndex));
        }
        target.append(anchor);
      } else {
        const wrapper = document.createElement('div');
        wrapper.className = 'data-table-wrap';
        const table = document.createElement('table');
        table.className = 'data-table';
        const thead = document.createElement('thead');
        const headTr = document.createElement('tr');
        for (const h of rows[0] || []) {
          const th = document.createElement('th');
          th.scope = 'col';
          th.textContent = h;
          headTr.append(th);
        }
        thead.append(headTr);
        const tbody = document.createElement('tbody');
        for (const r of rows.slice(1)) {
          const tr = document.createElement('tr');
          for (const v of r) {
            const td = document.createElement('td');
            td.textContent = v;
            tr.append(td);
          }
          tbody.append(tr);
        }
        table.append(thead, tbody);
        wrapper.append(table);
        if (onTableDownload) {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'pill-btn';
          btn.textContent = '导出 XLSX';
          btn.addEventListener('click', () => onTableDownload(tableIndex, rows));
          target.append(btn, wrapper);
        } else {
          target.append(wrapper);
        }
      }
      continue;
    }

    if (!line.trim()) continue;
    const p = document.createElement('p');
    addInlineText(p, line, queryCitation);
    target.append(p);
  }

  return { aiTables };
}
