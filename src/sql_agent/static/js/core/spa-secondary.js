import { createPageScope } from './spa-page-scope.js?v=2.0.2';
import { mountSourcesPage } from '../pages/sources-page.js?v=2.0.16-profile.1';
import { mountSettingsPage } from '../pages/settings-page.js?v=2.0.23';
import { mountEvaluationPage } from '../pages/evaluation-page.js?v=2.0.6';

const factories = {sources: mountSourcesPage, settings: mountSettingsPage, evaluation: mountEvaluationPage};

// Preparation is inert. Instantiate exactly once after the outlet has committed the DOM.
export function prepareSecondaryController(route, view, { sharedShell, doc = document } = {}) {
  if (!Object.hasOwn(factories, route.page) || !sharedShell) throw new Error('Invalid secondary page mount');
  let controller = null, disposed = false;
  return {
    get ready() { return controller?.ready; },
    activate() {
      if (disposed) throw new Error('Controller disposed');
      if (controller) { controller.activate(); return; }
      const scope = createPageScope({doc, view});
      try { controller = factories[route.page]({scope, sharedShell}); }
      catch (error) { scope.destroy(); throw error; }
    },
    needsProtection() { return controller?.needsProtection?.() ?? false; },
    canLeave() { return controller?.canLeave() ?? true; },
    canDeactivate() { return controller?.canDeactivate() ?? true; },
    deactivate() { controller?.deactivate(); },
    destroy() { if (disposed) return; disposed = true; controller?.destroy(); },
  };
}
