import { showFeedback } from '../components/feedback.js?v=2.0.5';
import { showConfirmDialog } from '@components/confirm-dialog';
import { createEvaluationController } from '@core/evaluation-controller';

import { createLeaveGuard } from '../core/spa-page-scope.js?v=2.0.2';

export function mountEvaluationPage({ scope }) {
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

  });
  const guard = createLeaveGuard({scope, busy: blocking, dirty: controller.caseDirty});
  return {
    ready: controller.ready, ...guard,
    activate() { scope.activate(); void controller.refreshStatus(true); },
    deactivate() { scope.deactivate(); },
    destroy() {
      if (scope.destroyed) return;
      controller.destroy(); scope.destroy();
      },
  };
}
