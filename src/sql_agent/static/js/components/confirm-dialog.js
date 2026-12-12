import { showFeedback } from './feedback.js?v=2.0.2';

function runDialog({ title, message = '', bodyBuilder = null, confirmText = '确认', cancelText = '取消', danger = false, trigger = null, onConfirm = null }) {
  return new Promise((resolve) => {
    const returnFocusTo = trigger || document.activeElement;
    const dialog = document.createElement('dialog');
    dialog.className = 'datalens-dialog';

    const form = document.createElement('form');
    form.className = 'datalens-dialog-form';
    form.method = 'dialog';

    const heading = document.createElement('h2');
    heading.className = 'datalens-dialog-title';
    heading.textContent = title;
    form.append(heading);

    if (message) {
      const msg = document.createElement('p');
      msg.className = 'datalens-dialog-message';
      msg.textContent = message;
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
      showFeedback(errorEl, '');
      if (dialog.open) dialog.close();
      dialog.remove();
      if (returnFocusTo && typeof returnFocusTo.focus === 'function') {
        try { returnFocusTo.focus(); } catch (_) { /* ignore */ }
      }
      resolve(value);
    };

    cancelBtn.addEventListener('click', () => finish(null));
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
      confirmBtn.focus();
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
