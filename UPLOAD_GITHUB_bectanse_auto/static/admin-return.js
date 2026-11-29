// Preserve legacy dossier fragments through the administrator login form.
(() => {
  const id = location.hash.slice(1);
  const next = document.querySelector('input[name="next"]');
  if (!next || !/^[a-f0-9-]{36}$/i.test(id)) return;
  const target = new URL(next.value, location.origin);
  if (target.origin !== location.origin || target.pathname !== '/admin/essais-broker') return;
  target.searchParams.set('dossier', id);
  next.value = target.pathname + target.search;
})();
