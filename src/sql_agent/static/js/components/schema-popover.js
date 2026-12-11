import { request } from '@core/api';
import { createIcon } from '@components/icons';

export async function openSchemaModal(sourceId, sourceName, trigger = null) {
  if (!sourceId) return;
  const returnFocusTo = trigger || document.activeElement;
  const dialog = document.createElement('dialog');
  dialog.className = 'datalens-dialog';
  dialog.style.width = 'min(640px, calc(100vw - 32px))';

  const body = document.createElement('div');
  body.className = 'datalens-dialog-form';

  const header = document.createElement('div');
  header.style.display = 'flex';
  header.style.alignItems = 'center';
  header.style.justifyContent = 'space-between';
  header.style.gap = '12px';

  const title = document.createElement('h2');
  title.className = 'datalens-dialog-title';
  title.textContent = `表结构 · ${sourceName || '数据源'}`;

  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'icon-btn';
  closeBtn.setAttribute('aria-label', '关闭表结构');
  closeBtn.append(createIcon('close'));

  header.append(title, closeBtn);

  const content = document.createElement('div');
  content.style.maxHeight = '62vh';
  content.style.overflowY = 'auto';
  content.style.display = 'flex';
  content.style.flexDirection = 'column';
  content.style.gap = '12px';
  content.textContent = '正在读取表结构…';

  body.append(header, content);
  dialog.append(body);
  document.body.append(dialog);

  const cleanup = () => {
    if (dialog.open) dialog.close();
    dialog.remove();
    if (returnFocusTo && typeof returnFocusTo.focus === 'function') {
      try { returnFocusTo.focus(); } catch (_) { /* ignore */ }
    }
  };

  closeBtn.addEventListener('click', cleanup);
  dialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    cleanup();
  });
  dialog.addEventListener('click', (event) => {
    if (event.target === dialog) cleanup();
  });

  dialog.showModal();
  closeBtn.focus();

  try {
    const detail = await request('/api/sources/' + encodeURIComponent(sourceId));
    content.replaceChildren();
    const tables = Array.isArray(detail?.tables) ? detail.tables : [];
    if (!tables.length) {
      const empty = document.createElement('p');
      empty.className = 'datalens-dialog-message';
      empty.textContent = '未找到可用数据表。';
      content.append(empty);
      return;
    }

    for (const table of tables) {
      const section = document.createElement('section');
      section.className = 'sql-card';

      const head = document.createElement('div');
      head.className = 'sql-card-head';
      const nameEl = document.createElement('strong');
      nameEl.style.color = 'var(--ink-primary)';
      nameEl.textContent = table.name;
      const metaEl = document.createElement('span');
      metaEl.className = 'tabular-nums';
      metaEl.textContent = `${(table.columns || []).length} 列 · ${table.row_count ?? 0} 行`;
      head.append(nameEl, metaEl);

      const wrap = document.createElement('div');
      wrap.className = 'data-table-wrap';
      wrap.style.maxHeight = '220px';
      const tbl = document.createElement('table');
      tbl.className = 'data-table';

      const thead = document.createElement('thead');
      const htr = document.createElement('tr');
      for (const h of ['字段名', '类型']) {
        const th = document.createElement('th');
        th.scope = 'col';
        th.textContent = h;
        htr.append(th);
      }
      thead.append(htr);

      const tbody = document.createElement('tbody');
      for (const col of table.columns || []) {
        const tr = document.createElement('tr');
        const tdName = document.createElement('td');
        tdName.className = 'mono';
        tdName.textContent = col.name;
        const tdType = document.createElement('td');
        tdType.textContent = col.type || 'TEXT';
        tr.append(tdName, tdType);
        tbody.append(tr);
      }
      tbl.append(thead, tbody);
      wrap.append(tbl);
      section.append(head, wrap);
      content.append(section);
    }
  } catch (error) {
    content.replaceChildren();
    const err = document.createElement('p');
    err.className = 'datalens-dialog-error';
    err.hidden = false;
    err.textContent = '读取表结构失败：' + error.message;
    content.append(err);
  }
}
