"use strict";
(() => {
  const toggle = document.querySelector(".ws-context-toggle");
  const context = document.getElementById("ws-context");
  if (toggle && context) {
    const mobile = window.matchMedia("(max-width: 1024px)");
    const setContext = open => {
      context.hidden = !open;
      toggle.setAttribute("aria-expanded", String(open));
    };
    const adapt = () => { toggle.hidden = !mobile.matches; setContext(!mobile.matches); };
    adapt();
    mobile.addEventListener("change", adapt);
    toggle.addEventListener("click", () => setContext(context.hidden));
  }
  const normalize = text => text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  document.querySelectorAll("[data-filter]").forEach(input => {
    const cards = [...document.getElementsByClassName(input.dataset.filter)];
    input.addEventListener("input", () => {
      const query = normalize(input.value.trim());
      cards.forEach(card => card.hidden = !normalize(card.dataset.filterText || "").includes(query));
      const result = document.querySelector(`[data-filter-result="${input.dataset.filter}"]`);
      if (result) {
        const count = cards.filter(card => !card.hidden).length;
        result.textContent = query ? `${count} résultat(s) sur ${cards.length}` : "";
      }
    });
  });
  document.querySelectorAll("[data-select-filter]").forEach(input => {
    const select = document.getElementById(input.dataset.selectFilter);
    if (!select) return;
    const options = [...select.options];
    input.addEventListener("input", () => {
      const query = normalize(input.value.trim());
      options.forEach(option => { option.hidden = !!option.value && !normalize(option.textContent).includes(query); });
      if (select.selectedOptions[0]?.hidden) select.value = "";
    });
  });
  document.querySelectorAll("[data-membership-action]").forEach(select => {
    const form = select.form, button = form.querySelector("[data-membership-submit]"), admin = form.elements.org_admin;
    select.addEventListener("change", () => {
      const suspension = select.value === "false";
      button.textContent = suspension ? "Suspendre le collaborateur" : "Rattacher / réactiver";
      if (suspension) admin.checked = false;
      admin.disabled = suspension;
    });
  });
  // Tableaux : donner une étape de tabulation aux seuls conteneurs qui défilent.
  // L'ensemble des colonnes et des actions reste présent dans le DOM.
  const scrollRegions = [...document.querySelectorAll('.table-wrap, .card > .body, .invoice-print')]
    .filter(el => el.querySelector('table') && !el.querySelector('.table-wrap'));
  const syncRegions = () => scrollRegions.forEach(el => {
    if (el.scrollWidth > el.clientWidth + 1 && el.clientWidth > 0) {
      if (!el.hasAttribute('tabindex')) {
        el.setAttribute('tabindex', '0'); el.dataset.uxScrollFocus = 'true';
      }
      if (!el.hasAttribute('role')) {
        el.setAttribute('role', 'region'); el.dataset.uxScrollRole = 'true';
      }
      if (!el.hasAttribute('aria-label') && !el.hasAttribute('aria-labelledby')) {
        const heading = el.querySelector('caption, h2, h3') || el.closest('.card')?.querySelector('header, h2') || document.querySelector('main h1');
        el.setAttribute('aria-label', 'Tableau défilant' + (heading ? ' — ' + heading.textContent.trim() : ''));
        el.dataset.uxScrollLabel = 'true';
      }
    } else if (document.activeElement !== el) {
      if (el.dataset.uxScrollFocus) { el.removeAttribute('tabindex'); delete el.dataset.uxScrollFocus; }
      if (el.dataset.uxScrollRole) { el.removeAttribute('role'); delete el.dataset.uxScrollRole; }
      if (el.dataset.uxScrollLabel) { el.removeAttribute('aria-label'); delete el.dataset.uxScrollLabel; }
    }
  });
  syncRegions();
  if ('ResizeObserver' in window) {
    const observer = new ResizeObserver(syncRegions);
    scrollRegions.forEach(el => { observer.observe(el); el.querySelectorAll('table').forEach(table => observer.observe(table)); });
  }
  window.addEventListener('resize', syncRegions);
})();
