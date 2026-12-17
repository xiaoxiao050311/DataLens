import { jsonRequest, request } from '@core/api';

export class ModelCatalogStore {
  constructor() {
    this.catalog = { providers: [], active: null };
    this.loading = true;
    this.loadError = '';
    this.seq = 0;
    this.pending = 0;
    this.choosing = false;
    this.listeners = new Set();
  }

  subscribe(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  notify() {
    for (const fn of this.listeners) fn(this.snapshot());
  }

  isBusy() {
    return this.choosing || this.pending > 0;
  }

  getSelectedModelPayload() {
    return this.catalog.active
      ? { model_provider_id: this.catalog.active.provider_id, model_id: this.catalog.active.model }
      : {};
  }

  snapshot() {
    const provider = this.catalog.providers.find((p) => p.id === this.catalog.active?.provider_id) || null;
    const configured = Boolean(provider && this.catalog.active);
    return {
      catalog: this.catalog,
      loading: this.loading,
      loadError: this.loadError,
      configured,
      activeProvider: provider,
      activeModel: this.catalog.active,
      switching: this.isBusy(),
    };
  }

  async load() {
    const seq = ++this.seq;
    this.loading = true;
    this.pending += 1;
    this.notify();
    try {
      const data = await request('/api/model-catalog');
      if (seq !== this.seq) return true;
      this.catalog = data || { providers: [], active: null };
      this.loadError = '';
      this.loading = false;
      this.notify();
      return true;
    } catch (error) {
      if (seq !== this.seq) return false;
      this.loading = false;
      this.loadError = error.message;
      // A failed refresh does not invalidate the last successful catalog or selection.
      this.notify();
      return false;
    } finally {
      this.pending = Math.max(0, this.pending - 1);
      this.notify();
    }
  }

  async activate(providerId, model) {
    if (this.isBusy()) return;
    if (this.catalog.active?.provider_id === providerId && this.catalog.active?.model === model) return;
    this.choosing = true;
    this.notify();
    try {
      const data = await jsonRequest('/api/model-catalog/active', 'PUT', {
        provider_id: providerId,
        model,
      });
      this.seq += 1;
      this.catalog = data;
      this.loadError = '';
      this.loading = false;
      this.notify();
    } catch (error) {
      this.loadError = error.message;
      this.notify();
      throw error;
    } finally {
      this.choosing = false;
      this.notify();
    }
  }
}
