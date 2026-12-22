(() => {
  "use strict";
  const toggle = document.getElementById("toggle-password");
  const password = document.getElementById("password");
  if (toggle && password) {
    toggle.hidden = false;
    toggle.addEventListener("click", () => {
      const visible = password.type === "password";
      password.type = visible ? "text" : "password";
      toggle.setAttribute("aria-pressed", String(visible));
      toggle.title = visible ? "Masquer le mot de passe" : "Afficher le mot de passe";
    });
  }
  const form = document.querySelector(".auth-form");
  const button = form?.querySelector('button[type="submit"]');
  if (!button) return;
  const original = button.textContent;
  form.addEventListener("submit", () => {
    button.disabled = true; button.setAttribute("aria-busy", "true");
    button.textContent = "Vérification en cours…";
  });
  window.addEventListener("pageshow", () => {
    button.disabled = false; button.removeAttribute("aria-busy"); button.textContent = original;
    if (password && toggle) { password.type="password"; toggle.setAttribute("aria-pressed","false"); toggle.title="Afficher le mot de passe"; }
  });
})();
