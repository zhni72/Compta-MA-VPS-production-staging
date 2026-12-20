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
  // LAC-DEMO-FINAL-04 : filtre texte + filtre d'état combinés (annuaire IAM).
  // Aucun masquage serveur : les lignes restent dans le DOM, seule la vue filtre.
  document.querySelectorAll("[data-filter]").forEach(input => {
    const name = input.dataset.filter;
    const cards = [...document.getElementsByClassName(name)];
    const stateSelect = document.querySelector(`select[data-filter-state="${name}"]`);
    const matchesState = card => !stateSelect || !stateSelect.value || (card.dataset.filterState || "") === stateSelect.value;
    // Un résultat filtré ne doit jamais rester caché dans un <details> fermé.
    const reveal = card => {
      for (let node = card.closest("details"); node; node = node.parentElement ? node.parentElement.closest("details") : null) node.open = true;
    };
    const apply = () => {
      const query = normalize(input.value.trim());
      const active = query || (stateSelect && stateSelect.value);
      cards.forEach(card => card.hidden = !normalize(card.dataset.filterText || "").includes(query) || !matchesState(card));
      if (active) cards.forEach(card => { if (!card.hidden) reveal(card); });
      const result = document.querySelector(`[data-filter-result="${name}"]`);
      if (result) {
        const count = cards.filter(card => !card.hidden).length;
        result.textContent = active ? `${count} résultat(s) sur ${cards.length}` : "";
      }
    };
    input.addEventListener("input", apply);
    if (stateSelect) stateSelect.addEventListener("change", apply);
  });
  document.querySelectorAll("select[data-filter-state]").forEach(select => {
    if (document.querySelector(`[data-filter="${select.dataset.filterState}"]`)) return;
    const cards = [...document.getElementsByClassName(select.dataset.filterState)];
    select.addEventListener("change", () => cards.forEach(card => {
      card.hidden = !!select.value && (card.dataset.filterState || "") !== select.value;
    }));
  });
  // LAC-DEMO-FINAL-04 : un lien d'ancrage vers un <details> replié l'ouvre (retour formation).
  const openHashTarget = hash => {
    const id = (hash || "").replace(/^#/, "");
    if (!id) return;
    let decoded;
    try { decoded = decodeURIComponent(id); } catch (_) { return; }
    const target = document.getElementById(decoded);
    if (!target) return;
    for (let node = target.closest("details"); node; node = node.parentElement?.closest("details")) node.open = true;
  };
  document.querySelectorAll('a[href^="#"]').forEach(link => {
    link.addEventListener("click", () => openHashTarget(link.getAttribute("href")));
  });
  openHashTarget(window.location.hash);
  window.addEventListener("hashchange", () => openHashTarget(window.location.hash));
  // A privileged role needs fresh proof, independently of the account ticket.
  document.querySelectorAll("[data-privilege-proof]").forEach(panel => {
    const form = panel.closest("form");
    if (!form) return;
    const roles = [...form.querySelectorAll('input[name="roles"]')];
    const sync = () => {
      const required = roles.some(r => r.checked && ["ADMIN", "EXPERT_COMPTABLE"].includes(r.value));
      panel.hidden = !required;
      panel.querySelectorAll("input").forEach(input => {
        input.required = required;
        if (!required) input.value = "";
      });
    };
    roles.forEach(role => role.addEventListener("change", sync));
    sync();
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
