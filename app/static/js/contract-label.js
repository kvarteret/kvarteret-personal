(() => {
  const LABELS_BY_LOCALE = {
    nb: { active: "Interngoder", inactive: "Godkjent kontrakt" },
    en: { active: "Internal benefits", inactive: "Approved contract" },
  };
  const SEMESTER_FIELD_SELECTOR =
    'input[name="year"], input[name="assignment_year"], select[name="term"], select[name="assignment_term"]';

  function fallbackLabels() {
    const lang = (document.documentElement.lang || "nb").split("-", 1)[0].toLowerCase();
    return lang === "en" ? LABELS_BY_LOCALE.en : LABELS_BY_LOCALE.nb;
  }

  function syncForm(form) {
    if (!form) return;
    const label = form.querySelector("[data-contract-label]");
    if (!label) return;
    const activeSemester = Number(label.dataset.activeSemester);
    const yearInput = form.querySelector('input[name="year"], input[name="assignment_year"]');
    const termSelect = form.querySelector('select[name="term"], select[name="assignment_term"]');
    if (!activeSemester || !yearInput || !termSelect) return;
    const year = Number(yearInput.value);
    const term = Number(termSelect.value);
    if (!Number.isInteger(year) || !Number.isInteger(term) || !term) return;
    const defaults = fallbackLabels();
    const activeLabel = label.dataset.activeLabel || defaults.active;
    const inactiveLabel = label.dataset.inactiveLabel || defaults.inactive;
    const selectedSemester = year * 10 + term;
    label.textContent = selectedSemester === activeSemester ? activeLabel : inactiveLabel;
  }

  function syncAll(root) {
    if (!root) return;
    if (root.matches?.("form")) {
      syncForm(root);
      return;
    }
    const labels = root.querySelectorAll?.("[data-contract-label]");
    if (labels && labels.length > 0) {
      for (const label of labels) {
        syncForm(label.closest("form"));
      }
    }
    const enclosingForm = root.closest?.("form");
    if (enclosingForm) {
      syncForm(enclosingForm);
    }
  }

  function handleFieldChange(event) {
    const target = event.target;
    if (!(target instanceof HTMLElement)) return;
    if (!target.matches(SEMESTER_FIELD_SELECTOR)) return;
    syncForm(target.closest("form"));
  }

  document.addEventListener("DOMContentLoaded", () => syncAll(document.body));
  document.addEventListener("input", handleFieldChange);
  document.addEventListener("change", handleFieldChange);
  document.addEventListener("htmx:after:settle", (event) => syncAll(event.target));
  document.addEventListener("htmx:after:process", (event) => syncAll(event.target));
})();
