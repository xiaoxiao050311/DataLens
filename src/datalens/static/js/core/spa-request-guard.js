export function createLatestRequestGuard() {
  let revision = 0;
  return Object.freeze({
    begin() { return ++revision; },
    isCurrent(token) { return token === revision; },
    invalidate() { revision += 1; },
  });
}
