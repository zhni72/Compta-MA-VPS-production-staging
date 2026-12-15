"use strict";
(() => {
  const toggle = document.querySelector(".ws-context-toggle");
  const context = document.getElementById("ws-context");
  if (toggle && context) {
    const mobile = window.matchMedia("(max-width: 768px)");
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
})();
