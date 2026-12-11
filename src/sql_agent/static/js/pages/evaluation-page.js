import { showFeedback } from '../components/feedback.js?v=2.0.0';
import { showConfirmDialog } from '@components/confirm-dialog';
import { mountPageShell } from '@components/page-shell';
import { createEvaluationController } from '@core/evaluation-controller';

import { createPageScope, createLeaveGuard } from '../core/spa-page-scope.js?v=2.0.1';

export function mountEvaluationPage({ scope = createPageScope(), sharedShell = null } = {}) {
  const pageShell = sharedShell || mountPageShell({activePage: 'evaluation'});
  let controller = null;
  const blocking = () => {
    const state = controller?.state;
    return Boolean(state && (state.busy || state.datasetMutation || state.historyDeleting || state.datasetDeleting || state.caseDeleting || state.suggestPending));
  };
  controller = createEvaluationController({
    document: scope.document,
    window: scope.document.defaultView,
    workbench: true,
    showFeedback,
    fetch: (...args) => scope.document.defaultView.fetch(...args),
    runRequest: scope.run,
    showConfirmDialog,
    setInterval: scope.setInterval,
    clearInterval: scope.clearInterval,
    onBusyChange: (busy) => { if (scope.active) pageShell.setBusy(sharedShell ? blocking() : busy); },
  });
  const guard = createLeaveGuard({scope, busy: blocking});
  return {
    ready: controller.ready, ...guard,
    activate() { scope.activate(); pageShell.setBusy(blocking()); void controller.refreshStatus(true); },
    deactivate() { scope.deactivate(); },
    destroy() {
      if (scope.destroyed) return;
      controller.destroy(); scope.destroy();
      if (!sharedShell) pageShell.destroy();
    },
  };
}
