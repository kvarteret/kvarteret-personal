if (!customElements.get("member-directory")) {
  customElements.define("member-directory", class extends HTMLElement {
    connectedCallback() {
      this.oninput = () => this.filterRows();
      this.onchange = this.oninput;
      this.filterRows();
    }

    filterRows() {
      const query = this.querySelector("#member-query");
      if (!query) return;
      const term = query.value.trim().toLocaleLowerCase("nb");
      const contract = this.querySelector("#member-contract").value;
      const group = this.querySelector("#member-group")?.value;
      const visible = new Set();
      for (const section of this.querySelectorAll("[data-directory-section]")) {
        let count = 0;
        for (const row of section.querySelectorAll("[data-directory-person]")) {
          const personMatch = row.dataset.search.toLocaleLowerCase("nb").includes(term);
          let matches = false;
          for (const item of row.querySelectorAll("[data-contract]")) {
            const inGroup = !group || group === this.dataset.root || item.dataset.source === group;
            const inSearch = personMatch || item.dataset.search.toLocaleLowerCase("nb").includes(term);
            item.hidden = !(inGroup && inSearch && (!contract || item.dataset.contract === contract));
            if (!item.hidden) matches = true;
          }
          row.hidden = !matches;
          if (matches) {
            count++;
            visible.add(row.dataset.directoryPerson);
          }
        }
        section.querySelector("[data-section-count]").textContent = count;
        section.hidden = Boolean(term || contract || group) && count === 0;
        for (const vacancy of section.querySelectorAll("[data-vacancy], [data-board-summary]")) {
          vacancy.hidden = Boolean(term || contract || group);
        }
      }
      this.querySelector("[data-total]").textContent = visible.size;
    }
  });
}
