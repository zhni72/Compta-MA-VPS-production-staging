/* Presentation only. Existing server-side _manager/_sensitive remain authoritative. */
(() => {
  "use strict";
  const dialog = document.getElementById("academy-confirmation");
  if (!dialog || typeof dialog.showModal !== "function") return;
  const proof = document.getElementById("academy-confirm-form");
  const cancel = document.getElementById("academy-cancel");
  const error = document.getElementById("academy-confirm-error");
  const actionText = document.getElementById("academy-confirm-action");
  let pending = null, busy = false, resuming = null, submitted = false;
  const showError = (message) => { error.textContent = message; error.hidden = false; };
  const value = (form, name) => form.elements.namedItem(name)?.value || "";
  const label = (form, name) => {
    const field = form.elements.namedItem(name);
    return field?.value ? (field?.selectedOptions?.[0]?.textContent?.trim() || field.value) : "";
  };
  function sensitive(form) {
    const path = new URL(form.action, location.href).pathname;
    if (path === "/formation/espaces") return !!value(form, "trainer_id");
    if (path === "/formation/invitations" || /^\/formation\/\d+\/membres$/.test(path)) return value(form, "kind") === "trainer";
    return path === "/formation/habilitations" || /^\/formation\/habilitations\/\d+\/revoquer$/.test(path) || /^\/formation\/\d+\/archiver$/.test(path);
  }
  function describe(form, button) {
    const selected = label(form,"trainer_id") || label(form,"target_id") || label(form,"user_id") || label(form,"email") || form.dataset.target || "";
    const subject = document.querySelector(".academy-heading h1")?.textContent || "";
    return (button?.textContent?.trim() || "Opération sensible") + " — " + (selected || subject) + (selected && subject ? " · " + subject : "");
  }
  function clear() {
    proof.reset(); error.hidden = true; error.textContent = "";
    busy = false; pending = null; proof.querySelector('[type="submit"]').disabled = false; cancel.disabled = false;
  }
  function resume() {
    const item = pending;
    if (!item) return;
    // A modal cannot change the original fields. Re-check in case the DOM changed.
    if (item.snapshot !== JSON.stringify([...new FormData(item.form)])) {
      showError("Le formulaire a changé. Annulez puis relancez l’action."); return;
    }
    dialog.close(); clear();
    resuming = item.form;
    item.form.requestSubmit(item.button || undefined);
    resuming = null;
  }
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form === proof || !sensitive(form)) return;
    if (resuming === form) { if (submitted) event.preventDefault(); else submitted = true; return; }
    event.preventDefault();
    if (pending || submitted) return;
    pending = {form, button:event.submitter, snapshot:JSON.stringify([...new FormData(form)])};
    actionText.textContent = describe(form,event.submitter);
    // Always confirm the grant against the server, not an old page timestamp.
    try {
      const response = await fetch("/formation/confirmation-etat", {credentials:"same-origin",cache:"no-store",redirect:"error",headers:{"Accept":"application/json"}});
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (data.confirmed === true) {
        const item = pending;
        if (item.snapshot !== JSON.stringify([...new FormData(item.form)])) { dialog.showModal(); showError("Le formulaire a changé. Annulez puis relancez l’action."); return; }
        clear(); resuming=item.form;
        item.form.requestSubmit(item.button || undefined); resuming=null; return;
      }
      if (data.confirmed !== false) throw new Error();
      dialog.showModal();
      proof.elements.namedItem("reauth_password").focus();
    } catch (_) {
      dialog.showModal(); showError("Impossible de vérifier la session. Annulez et vérifiez votre connexion.");
      proof.querySelector('[type="submit"]').disabled = true;
    }
  });
  cancel.addEventListener("click", () => { if (!busy) dialog.close(); });
  dialog.addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
  dialog.addEventListener("close", () => { if (!busy && pending) { const button=pending.button; clear(); button?.focus(); } });
  proof.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!pending || busy) return;
    busy=true; error.hidden=true; cancel.disabled=true;
    const submit=proof.querySelector('[type="submit"]'); submit.disabled=true;
    try {
      const body=new URLSearchParams(new FormData(proof));
      const response=await fetch(proof.action,{method:"POST",body,credentials:"same-origin",cache:"no-store",redirect:"error",headers:{"Accept":"application/json"}});
      if (!response.ok || (await response.json()).confirmed !== true) {
        showError("Confirmation refusée. Vérifiez votre mot de passe et utilisez un nouveau code TOTP."); return;
      }
      proof.reset(); resume();
    } catch (_) {
      showError("Résultat de confirmation non vérifié. Aucune opération n’a été renvoyée. Annulez puis vérifiez votre session.");
    } finally {
      busy=false; cancel.disabled=false; submit.disabled=false;
      proof.elements.namedItem("reauth_password").value="";
      proof.elements.namedItem("reauth_code").value="";
    }
  });
  window.addEventListener("pageshow", (event) => { if (event.persisted) { submitted=false; if(dialog.open)dialog.close();clear(); } });
})();
