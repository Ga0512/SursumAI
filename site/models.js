/* sursumai.com/models: filter the list, remember the machine you picked
   (on every page of the catalog), mark what is new and copy commands. The
   pages themselves are static, written by catalog/pages.py. */
(() => {
  const NEW_DAYS = 30;
  const KEY = "sursumai_machine";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const days = (iso) => (Date.now() - new Date(iso).getTime()) / 864e5;

  // "New" is decided when you look, so a page built last week is not stale
  for (const el of $$("[data-created]")) {
    if (el.dataset.created && days(el.dataset.created) <= NEW_DAYS) {
      const badge = $(".mp-new", el);
      if (badge) badge.hidden = false;
      el.dataset.tags = ((el.dataset.tags || "") + " new").trim();
    }
  }
  for (const el of $$(".mp-ago")) {
    const d = Math.floor(days(el.dataset.date));
    if (d >= 0) el.textContent = d === 0 ? "updated today" : d === 1 ? "updated yesterday"
      : d < 60 ? `updated ${d} days ago` : el.textContent;
  }

  const select = $("#machine");
  let machine = "";
  try { machine = localStorage.getItem(KEY) || ""; } catch {}
  if (select && [...select.options].some((o) => o.value === machine)) select.value = machine;

  /* the list: hundreds of families, so the first PAGE until you search,
     filter or ask for all of them */
  const PAGE = 60;
  const list = $("#list");
  const fitText = JSON.parse(($("#fitText") || {}).textContent || "{}");
  const pressed = new Set();
  let all = false;
  const SORTS = {
    downloads: (a, b) => b.dataset.downloads - a.dataset.downloads,
    created: (a, b) => (b.dataset.created || "").localeCompare(a.dataset.created || ""),
    trending: (a, b) => (b.dataset.trending - a.dataset.trending) || (b.dataset.downloads - a.dataset.downloads),
  };
  function filter() {
    const q = ($("#q")?.value || "").trim().toLowerCase();
    const m = select?.value || "";
    const rows = $$(".mp-row", list).sort(SORTS[$("#sort")?.value] || SORTS.downloads);
    list.append(...rows);
    let matches = 0;
    for (const row of rows) {
      const tags = (row.dataset.tags || "").split(" ");
      const ok = (!q || q.split(/\s+/).every((w) => row.dataset.search.includes(w)))
        && [...pressed].every((t) => tags.includes(t))
        && (!m || row.dataset.fits.split(" ").includes(m));
      if (ok) matches++;
      row.hidden = !ok || (!all && !q && matches > PAGE);
      const where = $(".mp-where", row);
      const text = m && (fitText[row.dataset.slug] || {})[m];
      where.textContent = text ? `On your machine: ${text}` : where.dataset.default;
      where.classList.toggle("mp-fit", Boolean(text));
    }
    $("#empty").hidden = matches > 0;
    const more = $("#more");
    more.hidden = all || q || matches <= PAGE;
    more.textContent = `Show all ${matches}`;
  }
  if (list) {
    $("#q").addEventListener("input", filter);
    $("#sort").addEventListener("change", filter);
    $("#more").addEventListener("click", () => { all = true; filter(); });
    for (const chip of $$(".mp-chip")) {
      chip.setAttribute("aria-pressed", "false");
      chip.addEventListener("click", () => {
        const t = chip.dataset.tag;
        pressed.has(t) ? pressed.delete(t) : pressed.add(t);
        chip.setAttribute("aria-pressed", String(pressed.has(t)));
        filter();
      });
    }
    filter();
  }

  /* a family: mark your machine's row in every table, and show only it */
  function mark() {
    const m = select?.value || "";
    for (const table of $$(".mp-fit")) {
      let mine = 0;
      for (const tr of $$("tbody tr", table)) {
        const is = Boolean(m) && tr.dataset.machine === m;
        tr.classList.toggle("mp-mine", is);
        if (is) mine++;
      }
      table.classList.toggle("mp-filtered", mine > 0);
    }
  }
  if (!list) mark();

  select?.addEventListener("change", () => {
    try { localStorage.setItem(KEY, select.value); } catch {}
    if (list) filter(); else mark();
  });

  /* copy */
  document.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".mp-copy");
    if (!btn) return;
    const text = btn.dataset.copy;
    const done = () => {
      const was = btn.textContent;
      btn.classList.add("copied");
      btn.textContent = "Copied";
      setTimeout(() => { btn.classList.remove("copied"); btn.textContent = was; }, 1600);
    };
    if (navigator.clipboard?.writeText) navigator.clipboard.writeText(text).then(done, () => {});
    else {
      const ta = Object.assign(document.createElement("textarea"), { value: text });
      document.body.append(ta); ta.select();
      try { document.execCommand("copy"); done(); } finally { ta.remove(); }
    }
  });
})();
