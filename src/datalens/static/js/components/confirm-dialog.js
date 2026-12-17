import { showFeedback } from './feedback.js?v=2.0.5';

let nextDialogId = 0;

function runDialog({ title, message = '', bodyBuilder = null, confirmText = '确认', cancelText = '取消', danger = false, focusCancel = false, trigger = null, onConfirm = null, signal = null }) {
  if (signal?.aborted) return Promise.resolve(null);
  return new Promise((resolve) => {
    const returnFocusTo = trigger || document.activeElement;
    const dialog = document.createElement('dialog');
    dialog.className = 'datalens-dialog';
    const id = `dl-confirm-${++nextDialogId}`;

    const form = document.createElement('form');
    form.className = 'datalens-dialog-form';
    form.method = 'dialog';

    const heading = document.createElement('h2');
    heading.className = 'datalens-dialog-title';
    heading.textContent = title;
    heading.id = id + '-title';
    dialog.setAttribute('aria-labelledby', heading.id);
    form.append(heading);

    if (message) {
      const msg = document.createElement('p');
      msg.className = 'datalens-dialog-message';
      msg.textContent = message;
      msg.id = id + '-message';
      dialog.setAttribute('aria-describedby', msg.id);
      form.append(msg);
    }

    const extra = bodyBuilder ? bodyBuilder(form) : null;

    const errorEl = document.createElement('p');
    errorEl.className = 'datalens-dialog-error';
    errorEl.hidden = true;
    form.append(errorEl);

    const actions = document.createElement('div');
    actions.className = 'datalens-dialog-actions';

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'btn-secondary';
    cancelBtn.textContent = cancelText;

    const confirmBtn = document.createElement('button');
    confirmBtn.type = 'submit';
    confirmBtn.className = danger ? 'btn-danger' : 'btn-primary';
    confirmBtn.textContent = confirmText;

    actions.append(cancelBtn, confirmBtn);
    form.append(actions);
    dialog.append(form);
    document.body.append(dialog);

    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      signal?.removeEventListener('abort', cancelDialog);
      showFeedback(errorEl, '');
      if (dialog.open) dialog.close();
      dialog.remove();
      if (returnFocusTo && typeof returnFocusTo.focus === 'function') {
        try { returnFocusTo.focus(); } catch (_) { /* ignore */ }
      }
      resolve(value);
    };

    const cancelDialog = () => finish(null);
    signal?.addEventListener('abort', cancelDialog, {once: true});
    cancelBtn.addEventListener('click', cancelDialog);
    dialog.addEventListener('close', cancelDialog);
    dialog.addEventListener('cancel', (event) => {
      event.preventDefault();
      finish(null);
    });
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) finish(null);
    });

    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (onConfirm) {
        const res = onConfirm(extra, (errText) => {
          showFeedback(errorEl, errText, 'error', {transient:true});
        });
        if (!res.ok) return;
        finish(res.value);
      } else {
        finish(true);
      }
    });

    dialog.showModal();
    if (extra?.focusTarget) {
      extra.focusTarget.focus();
    } else {
      (focusCancel || danger ? cancelBtn : confirmBtn).focus();
    }
  });
}

export async function showConfirmDialog(options) {
  const result = await runDialog({
    ...options,
    onConfirm: () => ({ ok: true, value: true }),
  });
  return Boolean(result);
}

export function showPromptDialog({
  title,
  message = '',
  label,
  placeholder = '',
  initialValue = '',
  confirmText = '保存',
  cancelText = '取消',
  validate = null,
  trigger = null,
}) {
  return runDialog({
    title,
    message,
    confirmText,
    cancelText,
    trigger,
    bodyBuilder: (form) => {
      const field = document.createElement('label');
      field.className = 'datalens-dialog-field';
      const span = document.createElement('span');
      span.className = 'datalens-dialog-label';
      span.textContent = label;
      const input = document.createElement('input');
      input.type = 'text';
      input.className = 'datalens-dialog-input';
      input.placeholder = placeholder;
      input.value = initialValue;
      input.maxLength = 80;
      field.append(span, input);
      form.append(field);
      return { input, focusTarget: input };
    },
    onConfirm: (extra, setError) => {
      const value = extra.input.value.trim();
      if (!value) {
        setError('名称不能为空。');
        extra.input.focus();
        return { ok: false };
      }
      if (validate) {
        const msg = validate(value);
        if (msg) {
          setError(msg);
          extra.input.focus();
          return { ok: false };
        }
      }
      return { ok: true, value };
    },
  });
}

export function showSelectDialog({
  title,
  message = '',
  label,
  options = [],
  initialValue = '',
  confirmText = '确定',
  cancelText = '取消',
  trigger = null,
}) {
  return runDialog({
    title,
    message,
    confirmText,
    cancelText,
    trigger,
    bodyBuilder: (form) => {
      const field = document.createElement('label');
      field.className = 'datalens-dialog-field';
      const span = document.createElement('span');
      span.className = 'datalens-dialog-label';
      span.textContent = label;
      const select = document.createElement('select');
      select.className = 'datalens-dialog-select';
      for (const opt of options) {
        const option = document.createElement('option');
        option.value = opt.value;
        option.textContent = opt.label;
        select.append(option);
      }
      select.value = initialValue;
      field.append(span, select);
      form.append(field);
      return { select, focusTarget: select };
    },
    onConfirm: (extra) => ({ ok: true, value: extra.select.value }),
  });
}

export function showAnalysisScopeDialog({ current, sourceText = '', trigger = null }) {
  return runDialog({
    title: current ? '修改分析口径' : '设置分析口径',
    message: '仅对本会话中明确相关的分析生效。单次条件可以在提问时覆盖。',
    confirmText: '本次分析沿用',
    trigger,
    bodyBuilder: (form) => {
      const field = (title, input) => {
        const label = document.createElement('label');
        label.className = 'datalens-dialog-field';
        const span = document.createElement('span');
        span.textContent = title;
        input.className = 'datalens-dialog-input';
        label.append(span, input);
        form.append(label);
      };
      const topic = document.createElement('input');
      topic.maxLength = 40;
      topic.value = current?.topic || '';
      topic.placeholder = '例如：销售额';
      field('分析主题', topic);

      const rules = document.createElement('textarea');
      rules.rows = 4;
      rules.maxLength = 970;
      rules.placeholder = '每行一条，例如：只算实收，排除退款';
      rules.value = sourceText || (current?.rules || []).join('\n');
      field('确认沿用的口径', rules);
      rules.classList.add('analysis-scope-editor');
      return { topic, rules, focusTarget: topic };
    },
    onConfirm: ({ topic, rules }, showError) => {
      const title = topic.value.trim();
      const lines = [...new Set(rules.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean))];
      if (!title || !lines.length || lines.length > 6 || lines.some((line) => line.length > 160)) {
        showError('请填写主题及 1 至 6 条口径，每条最多 160 字。');
        return { ok: false };
      }
      return { ok: true, value: { topic: title, rules: lines } };
    },
  });
}
