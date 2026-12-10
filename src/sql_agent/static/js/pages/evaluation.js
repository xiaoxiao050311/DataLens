import { showConfirmDialog } from '@components/confirm-dialog';
import { mountPageShell } from '@components/page-shell';
import { createEvaluationController } from '@core/evaluation-controller';

const pageShell = mountPageShell({
  activePage: 'evaluation',
});

createEvaluationController({
  document,
  window,
  workbench: true,
  fetch: (...args) => fetch(...args),
  showConfirmDialog,
  setInterval: (...args) => setInterval(...args),
  clearInterval: (...args) => clearInterval(...args),
  onBusyChange: (busy) => pageShell.setBusy(busy),
});
