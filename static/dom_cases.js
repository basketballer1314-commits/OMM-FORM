(() => {
  const root = document.getElementById("dom-app");
  const dataNode = document.getElementById("dom-dashboard-data");
  const dashboard = dataNode ? JSON.parse(dataNode.textContent || "{}") : {};
  const urls = root?.dataset || {};
  const fmt = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 0 });
  const fmtDecimal = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 1 });
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);
  const byId = (id) => document.getElementById(id);
  let selectedFile = null;
  let previewData = null;
  let openPage = 1;
  let closedPage = 1;
  let sortKey = "created_at";
  let sortDirection = "desc";
  let trendDays = 30;
  let searchTimer = null;

  function displayDate(value, withTime = true) {
    if (!value) return "—";
    const normalized = String(value).trim().replace(" ", "T");
    const date = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(normalized) ? normalized : `${normalized}Z`);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("fr-FR", {
      timeZone: "Africa/Dakar",
      day: "2-digit", month: "2-digit", year: "numeric",
      ...(withTime ? { hour: "2-digit", minute: "2-digit" } : {})
    }).format(date);
  }

  function showToast(message, error = false) {
    const toast = byId("toast");
    if (!toast) return;
    toast.textContent = message;
    toast.style.background = error ? "#a83228" : "";
    toast.classList.add("show");
    clearTimeout(showToast.timeout);
    showToast.timeout = setTimeout(() => toast.classList.remove("show"), 3200);
  }

  function formatMetric(key, value) {
    if (value === null || value === undefined) return "—";
    if (key === "cycle_rate") return `${Number(value).toFixed(2).replace(".", ",")} %`;
    if (key === "average_age_days" || key === "median_age_days" ||
        key === "oldest_days" || key === "average_treatment_hours") {
      return fmtDecimal.format(value);
    }
    return fmt.format(value);
  }

  function renderKpis() {
    const target = byId("official-kpis");
    if (!target || !dashboard.metrics) return;
    const metrics = dashboard.metrics;
    const definitions = [
      ["En instance", "open_count"],
      ["En cours (Case du jour)", "today_count"],
      ["Instances hors marchand", "nonmerchant_count"],
      ["Temps de cycle", "cycle_rate"],
      ["backlog + 24H", "backlog_count"],
      ["backlog + 24H (Hors marchand)", "nonmerchant_backlog"]
    ];
    target.innerHTML = definitions.map(([label, key]) => {
      const delta = metrics[`${key}_delta`];
      const improved = metrics[`${key}_improved`];
      let deltaText = "Comparaison après le prochain import";
      let deltaClass = "";
      if (delta !== null && delta !== undefined) {
        const prefix = delta > 0 ? "+" : "";
        const value = key === "cycle_rate"
          ? `${prefix}${Number(delta).toFixed(2).replace(".", ",")} pt`
          : `${prefix}${fmt.format(delta)}`;
        deltaText = `${value} depuis l’import précédent`;
        deltaClass = improved === true ? "good" : improved === false ? "bad" : "";
      }
      return `<article class="dom-kpi ${key === "cycle_rate" ? "cycle" : ""}">
        <div class="dom-kpi-label">${esc(label)}</div>
        <div class="dom-kpi-value">${formatMetric(key, metrics[key])}</div>
        <div class="dom-kpi-delta ${deltaClass}"><span aria-hidden="true">${delta === null || delta === undefined ? "—" : Number(delta) > 0 ? "↑" : Number(delta) < 0 ? "↓" : "→"}</span>${esc(deltaText)}</div>
      </article>`;
    }).join("");
    const last = byId("last-export");
    if (last) last.textContent = `Dernier export : ${displayDate(dashboard.latest_export)}`;
    if (byId("target-summary")) byId("target-summary").textContent =
      `${fmtDecimal.format(dashboard.settings?.cycle_target_hours || 24)} h`;
    if (byId("avg-treatment")) {
      byId("avg-treatment").textContent = metrics.average_treatment_hours == null
        ? "—"
        : `${fmtDecimal.format(metrics.average_treatment_hours)} h`;
    }
    const activity = byId("activity-summary");
    if (activity) {
      const lastImport = dashboard.imports?.[0] || {};
      const movement = [
        ["Entrants depuis le dernier import", lastImport.new_count || 0],
        ["Clôturés depuis le dernier import", lastImport.closed_count || 0],
        ["Solde net du stock", (lastImport.new_count || 0) + (lastImport.reopened_count || 0) - (lastImport.closed_count || 0)],
        ["Réouvertures", lastImport.reopened_count || 0]
      ];
      activity.innerHTML = movement.map(([label, value]) =>
        `<div><span>${esc(label)}</span><strong>${fmt.format(value)}</strong></div>`
      ).join("");
    }
    const extras = byId("extra-kpis");
    if (extras) {
      const items = [
        ["Taux de clôture", lastImport.previous_active_count
          ? `${(lastImport.closed_count / lastImport.previous_active_count * 100).toFixed(1).replace(".", ",")} %` : "—"],
        ["Âge moyen du stock", `${fmtDecimal.format(metrics.average_age_days)} j`],
        ["Âge médian du stock", `${fmtDecimal.format(metrics.median_age_days)} j`],
        ["Plus ancien cas", `${fmtDecimal.format(metrics.oldest_days)} j`],
        ["Backlog > 7 jours", fmt.format(metrics.backlog_7_days)],
        ["Backlog > 30 jours", fmt.format(metrics.backlog_30_days)],
        ["Durée moyenne de traitement", metrics.average_treatment_hours == null
          ? "—" : `${fmtDecimal.format(metrics.average_treatment_hours)} h`],
        ["Délai cible", `${fmtDecimal.format(dashboard.settings?.cycle_target_hours || 24)} h`]
      ];
      extras.innerHTML = items.map(([label, value]) =>
        `<div class="dom-mini-stat"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`
      ).join("");
    }
  }

  function chartText(text, x, y, anchor = "middle") {
    return `<text x="${x}" y="${y}" text-anchor="${anchor}">${esc(text)}</text>`;
  }

  function renderLineChart(id, points, series) {
    const holder = byId(id);
    if (!holder) return;
    if (!points.length) {
      holder.innerHTML = '<div class="dom-loading">Les tendances apparaîtront après plusieurs imports.</div>';
      return;
    }
    const width = 620, height = 210, left = 44, right = 16, top = 12, bottom = 32;
    const plotW = width - left - right, plotH = height - top - bottom;
    const max = Math.max(1, ...points.flatMap((point) => series.map((item) => Number(point[item.key] || 0))));
    let svg = `<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Graphique d'évolution">`;
    for (let i = 0; i <= 4; i++) {
      const y = top + plotH * i / 4;
      svg += `<line class="gridline" x1="${left}" y1="${y}" x2="${width - right}" y2="${y}"></line>`;
      svg += chartText(fmt.format(Math.round(max * (4 - i) / 4)), left - 7, y + 3, "end");
    }
    const xAt = (index) => points.length === 1 ? left + plotW / 2 : left + index * plotW / (points.length - 1);
    for (const item of series) {
      const coordinates = points.map((point, index) => [
        xAt(index),
        top + plotH - Number(point[item.key] || 0) / max * plotH
      ]);
      svg += `<polyline fill="none" stroke="${item.color}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" points="${coordinates.map((p) => p.join(",")).join(" ")}"></polyline>`;
      coordinates.forEach(([x, y], index) => {
        svg += `<circle cx="${x}" cy="${y}" r="4" fill="${item.color}"><title>${esc(points[index].label)} · ${esc(item.label)} : ${fmt.format(points[index][item.key] || 0)}</title></circle>`;
      });
    }
    const labelStep = Math.max(1, Math.ceil(points.length / 7));
    points.forEach((point, index) => {
      if (index % labelStep === 0 || index === points.length - 1) {
        svg += chartText(point.label, xAt(index), height - 9);
      }
    });
    svg += "</svg>";
    holder.innerHTML = svg;
  }

  function renderFlowChart(points) {
    const holder = byId("flow-chart");
    if (!holder) return;
    if (!points.length) { holder.innerHTML = '<div class="dom-loading">Aucun mouvement à afficher.</div>'; return; }
    const width = 620, height = 190, left = 25, right = 12, top = 12, bottom = 30;
    const plotH = height - top - bottom, plotW = width - left - right;
    const max = Math.max(1, ...points.flatMap((p) => [p.new_count || 0, p.closed_count || 0, p.reopened_count || 0]));
    const slot = plotW / points.length, barW = Math.min(15, slot / 4);
    const colors = ["#ff7900", "#18a875", "#7b61d1"];
    let svg = `<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Entrants, clôturés et réouverts">`;
    points.forEach((point, index) => {
      const x = left + index * slot + slot / 2;
      [point.new_count || 0, point.closed_count || 0, point.reopened_count || 0].forEach((value, seriesIndex) => {
        const h = value / max * plotH;
        const bx = x + (seriesIndex - 1) * (barW + 2) - barW / 2;
        svg += `<rect x="${bx}" y="${top + plotH - h}" width="${barW}" height="${h}" rx="3" fill="${colors[seriesIndex]}"><title>${esc(point.label)} · ${["Entrants", "Clôturés", "Réouvertures"][seriesIndex]} : ${fmt.format(value)}</title></rect>`;
      });
      if (index % Math.max(1, Math.ceil(points.length / 7)) === 0 || index === points.length - 1) {
        svg += chartText(point.label, x, height - 8);
      }
    });
    svg += "</svg>";
    holder.innerHTML = svg;
  }

  function renderHorizontal(id, values, color = "#ff7900", backlogKey = null) {
    const holder = byId(id);
    if (!holder) return;
    const items = (values || []).filter((item) => Number(item[1] ?? item.value) > 0).slice(0, 10);
    if (!items.length) { holder.innerHTML = '<div class="dom-loading">Aucune donnée à afficher.</div>'; return; }
    const max = Math.max(1, ...items.map((item) => Number(item[1] ?? item.value)));
    holder.innerHTML = `<div style="display:grid;gap:9px;padding:4px 0">${items.map((item) => {
      const label = item.label ?? item[0];
      const value = Number(item.value ?? item[1] ?? 0);
      const secondary = backlogKey ? Number(item[backlogKey] || 0) : 0;
      const pct = Math.max(2, value / max * 100);
      const secondPct = backlogKey ? secondary / max * 100 : 0;
      return `<div style="display:grid;grid-template-columns:minmax(80px,1.2fr) 3fr 38px;gap:8px;align-items:center;font-size:9px">
        <span title="${esc(label)}" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--dom-muted)">${esc(label)}</span>
        <span style="height:10px;background:var(--dom-page);border-radius:9px;overflow:hidden"><span title="${fmt.format(value)} cas${backlogKey ? `, dont ${fmt.format(secondary)} de plus de 24 h` : ""}" style="display:block;width:${pct}%;height:100%;background:linear-gradient(90deg,${color},${color}99);border-radius:9px;position:relative"><span style="position:absolute;right:0;top:0;height:100%;width:${Math.min(100, secondPct / Math.max(pct, 1) * 100)}%;background:#3478d4;border-radius:0 9px 9px 0"></span></span></span>
        <strong style="text-align:right">${fmt.format(value)}</strong>
      </div>`;
    }).join("")}</div>`;
  }

  function renderDonut(id, values) {
    const holder = byId(id);
    if (!holder) return;
    const entries = (values || []).map((item) => [String(item[0]), Number(item[1])]).filter((item) => item[1] > 0);
    if (!entries.length) { holder.innerHTML = '<div class="dom-loading">Aucune donnée à afficher.</div>'; return; }
    const top = entries.slice(0, 9);
    if (entries.length > 9) top.push(["Autres", entries.slice(9).reduce((sum, item) => sum + item[1], 0)]);
    const palette = ["#ff7900", "#3978ce", "#16a36b", "#885fd0", "#efb01b", "#d74d46", "#43a9a0", "#e67fa3", "#53606e", "#a9adb4"];
    const total = top.reduce((sum, item) => sum + item[1], 0);
    let start = 0;
    const stops = top.map((item, index) => {
      const end = start + item[1] / total * 100;
      const result = `${palette[index % palette.length]} ${start}% ${end}%`;
      start = end;
      return result;
    });
    holder.innerHTML = `<div style="display:flex;justify-content:center;align-items:center;gap:17px;min-height:170px">
      <div title="${fmt.format(total)} cas" style="width:138px;height:138px;flex:none;border-radius:50%;background:conic-gradient(${stops.join(",")});display:grid;place-items:center;position:relative">
        <div style="width:78px;height:78px;background:var(--dom-surface);border-radius:50%;display:grid;place-items:center;text-align:center;font-weight:900;font-size:16px">${fmt.format(total)}<small style="display:block;color:var(--dom-muted);font-size:8px;font-weight:600">cas ouverts</small></div>
      </div>
      <div style="display:grid;gap:6px;max-height:170px;overflow:auto">${top.map((item, index) =>
        `<div title="${esc(item[0])}: ${fmt.format(item[1])}" style="display:flex;align-items:center;gap:6px;font-size:9px"><i style="width:8px;height:8px;flex:none;border-radius:50%;background:${palette[index % palette.length]}"></i><span style="max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(item[0])}</span><b>${fmt.format(item[1])}</b></div>`
      ).join("")}</div>
    </div>`;
  }

  function renderAgeStack() {
    const holder = byId("age-chart");
    if (!holder) return;
    const rows = dashboard.age_stack || [];
    if (!rows.length) return;
    const max = Math.max(1, ...rows.map((row) => row.merchant + row.nonmerchant));
    const colors = { merchant: "#ff7900", nonmerchant: "#9ca3af" };
    holder.innerHTML = `<div style="display:grid;gap:10px;padding:6px 0">${rows.map((row) => {
      const total = row.merchant + row.nonmerchant;
      const merchWidth = total ? row.merchant / max * 100 : 0;
      const nonWidth = total ? row.nonmerchant / max * 100 : 0;
      return `<div style="display:grid;grid-template-columns:55px 1fr 44px;gap:8px;align-items:center;font-size:9px">
        <span style="color:var(--dom-muted)">${esc(row.label)}</span>
        <span style="display:flex;height:14px;background:var(--dom-page);border-radius:8px;overflow:hidden" title="${fmt.format(row.merchant)} marchands, ${fmt.format(row.nonmerchant)} hors marchands">
          <i style="width:${merchWidth}%;background:${colors.merchant}"></i><i style="width:${nonWidth}%;background:${colors.nonmerchant}"></i>
        </span><b style="text-align:right">${fmt.format(total)}</b>
      </div>`;
    }).join("")}</div>`;
  }

  function renderHeat() {
    const holder = byId("heat-chart");
    if (!holder) return;
    const heat = dashboard.heat || [];
    const max = Math.max(1, ...heat.flat());
    const days = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"];
    let html = '<div style="display:grid;grid-template-columns:28px 1fr;gap:6px">';
    html += `<div style="display:grid;grid-template-rows:repeat(7,1fr);gap:3px;color:var(--dom-muted);font-size:8px">${days.map((day) => `<span>${day}</span>`).join("")}</div>`;
    html += '<div style="display:grid;grid-template-rows:repeat(7,1fr);gap:3px">';
    heat.forEach((row, day) => {
      html += '<div class="dom-heat">';
      row.forEach((value, hour) => {
        const intensity = value / max;
        const opacity = 0.09 + intensity * 0.88;
        html += `<i class="dom-heat-cell" title="${days[day]} · ${String(hour).padStart(2, "0")} h : ${fmt.format(value)} cas" style="--heat:rgba(255,121,0,${opacity.toFixed(2)})"></i>`;
      });
      html += "</div>";
    });
    html += '</div></div><div class="dom-heat-labels" style="margin-left:34px">';
    for (let hour = 0; hour < 24; hour++) {
      html += `<span>${hour % 3 === 0 ? String(hour).padStart(2, "0") : ""}</span>`;
    }
    html += "</div>";
    holder.innerHTML = html;
  }

  function renderCharts() {
    const trends = dashboard.trends || [];
    const filtered = trendDays ? trends.slice(-trendDays) : trends;
    renderLineChart("trend-chart", filtered, [
      { key: "open_count", color: "#ff7900", label: "En instance" },
      { key: "backlog_count", color: "#3478d4", label: "Backlog + 24H" }
    ]);
    const cyclePoints = trends.filter((point) => point.cycle_rate !== null && point.cycle_rate !== undefined);
    renderLineChart("cycle-chart", cyclePoints, [
      { key: "cycle_rate", color: "#18a875", label: "Temps de cycle (%)" }
    ]);
    renderFlowChart(filtered);
    renderAgeStack();
    renderHorizontal("motif-chart", dashboard.motifs, "#ff7900", "backlog");
    renderDonut("offer-chart", dashboard.offers);
    renderHorizontal("category-chart", dashboard.categories, "#3978ce");
    renderHorizontal("complexity-chart", dashboard.complexities, "#18a875");
    renderHorizontal("partner-chart", dashboard.partners, "#885fd0");
    renderHeat();
    renderHorizontal("agent-chart", dashboard.closure_agents, "#18a875");
  }

  function renderImports() {
    const body = byId("imports-body");
    if (!body) return;
    const imports = dashboard.imports || [];
    if (!imports.length) {
      body.innerHTML = '<tr><td colspan="8" class="dom-loading">Aucun import pour le moment.</td></tr>';
      return;
    }
    body.innerHTML = imports.map((item) => `<tr>
      <td>${displayDate(item.exported_at)}</td><td title="${esc(item.filename)}">${esc(item.filename)}</td>
      <td>${fmt.format(item.row_count || 0)}</td><td>${fmt.format(item.new_count || 0)}</td>
      <td>${fmt.format(item.closed_count || 0)}</td><td>${fmt.format(item.reopened_count || 0)}</td>
      <td>${fmt.format(item.active_count || 0)}</td><td>${esc(item.imported_by || "—")}</td>
    </tr>`).join("");
  }

  function setTab(name) {
    document.querySelectorAll(".dom-tab").forEach((button) => button.classList.toggle("active", button.dataset.tab === name));
    document.querySelectorAll(".dom-panel").forEach((panel) => panel.classList.toggle("active", panel.id === `panel-${name}`));
    if (name === "open") { openPage = 1; loadCases("open"); }
    if (name === "closed") { closedPage = 1; loadCases("closed"); }
  }

  function selectValue(id) { return byId(id)?.value || ""; }
  function currentFilters(kind) {
    if (kind === "closed") {
      return {
        kind, q: selectValue("closed-q"), motif: selectValue("closed-motif"),
        offer_type: selectValue("closed-offer"), merchant: selectValue("closed-merchant"),
        age: selectValue("closed-age"), complexity: selectValue("closed-complexity"), category: selectValue("closed-category"),
        page: closedPage, sort: sortKey, direction: sortDirection
      };
    }
    return {
      kind, q: selectValue("filter-q"), motif: selectValue("filter-motif"),
      offer_type: selectValue("filter-offer"), merchant: selectValue("filter-merchant"),
      age: selectValue("filter-age"), complexity: selectValue("filter-complexity"),
      category: selectValue("filter-category"), page: openPage,
      sort: sortKey, direction: sortDirection
    };
  }

  function fillOptions(select, options, label) {
    if (!select) return;
    const previous = select.value;
    select.innerHTML = `<option value="">${esc(label)}</option>` +
      options.map((value) => `<option value="${esc(value)}">${esc(value)}</option>`).join("");
    if ([...select.options].some((item) => item.value === previous)) select.value = previous;
  }

  function ageLabel(hours) {
    if (hours === null || hours === undefined || Number.isNaN(Number(hours))) return "—";
    const value = Math.max(0, Number(hours));
    if (value < 1) return `${Math.round(value * 60)} min`;
    if (value < 48) return `${fmtDecimal.format(value)} h`;
    return `${fmtDecimal.format(value / 24)} j`;
  }

  function ageClass(hours) {
    const value = Number(hours);
    return value < 24 ? "young" : value <= 72 ? "mid" : "old";
  }

  function rowHtml(item, kind) {
    const id = encodeURIComponent(item.case_id || "");
    const merchantLabel = item.is_merchant ? "Marchand" : "Hors marchand";
    const merchantClass = item.is_merchant ? "merchant" : "";
    if (kind === "closed") {
      return `<tr data-case="${id}">
        <td class="dom-case-link">${esc(item.case_id)}</td><td>${displayDate(item.created_at)}</td>
        <td>${displayDate(item.closed_at)}</td><td>${item.close_duration_hours == null ? "—" : `${fmtDecimal.format(item.close_duration_hours)} h`}</td>
        <td>${esc(item.category || "—")}</td><td>${esc(item.motif || "—")}</td><td>${esc(item.offer_type || "—")}</td>
        <td><span class="dom-badge ${merchantClass}">${merchantLabel}</span></td><td>${esc(item.complexity || "—")}</td>
        <td>${esc(item.caller_number || "—")}</td><td>${esc(item.tax_regime || "—")}</td><td>${esc(item.modified_by || "—")}</td>
      </tr>`;
    }
    return `<tr data-case="${id}">
      <td class="dom-case-link">${esc(item.case_id)}</td><td>${displayDate(item.created_at)}</td>
      <td><span class="dom-age ${ageClass(item.age_hours)}">${ageLabel(item.age_hours)}</span></td>
      <td>${esc(item.category || "—")}</td><td>${esc(item.motif || "—")}</td><td>${esc(item.offer_type || "—")}</td>
      <td><span class="dom-badge ${merchantClass}">${merchantLabel}</span></td><td>${esc(item.complexity || "—")}</td>
      <td>${esc(item.caller_number || "—")}</td><td>${esc(item.tax_regime || "—")}</td>
      <td>${esc(item.modified_by || "—")}</td><td>${displayDate(item.modified_at)}</td>
    </tr>`;
  }

  async function loadCases(kind) {
    const closed = kind === "closed";
    const body = byId(closed ? "closed-body" : "cases-body");
    if (!body) return;
    body.innerHTML = `<tr><td colspan="12" class="dom-loading">Chargement des cas…</td></tr>`;
    const filters = currentFilters(kind);
    const query = new URLSearchParams();
    Object.entries(filters).forEach(([key, value]) => { if (value !== "") query.set(key, value); });
    try {
      const response = await fetch(`${urls.casesUrl}?${query.toString()}`);
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Impossible de charger les cas.");
      body.innerHTML = result.cases.length
        ? result.cases.map((item) => rowHtml(item, kind)).join("")
        : '<tr><td colspan="12" class="dom-loading">Aucun cas ne correspond à ces filtres.</td></tr>';
      const count = byId(closed ? "closed-count" : "cases-count");
      if (count) count.textContent = `${fmt.format(result.total)} cas · page ${result.page} sur ${result.pages}`;
      const pageLabel = byId(closed ? "closed-page-label" : "page-label");
      if (pageLabel) pageLabel.textContent = `${result.page} / ${result.pages}`;
      const previous = byId(closed ? "closed-prev" : "page-prev");
      const next = byId(closed ? "closed-next" : "page-next");
      if (previous) previous.disabled = result.page <= 1;
      if (next) next.disabled = result.page >= result.pages;
      fillOptions(byId(closed ? "closed-motif" : "filter-motif"), result.options.motifs, "Tous les motifs");
      fillOptions(byId(closed ? "closed-offer" : "filter-offer"), result.options.offer_types, "Tous les types d’offre");
      fillOptions(byId(closed ? "closed-complexity" : "filter-complexity"), result.options.complexities, "Toutes les complexités");
      fillOptions(byId(closed ? "closed-category" : "filter-category"), result.options.categories, "Toutes les catégories");
      const exportLink = byId(closed ? "export-closed" : "export-open");
      if (exportLink) {
        const exportParams = new URLSearchParams(filters);
        exportParams.delete("page");
        exportLink.href = `${urls.exportUrl}?${exportParams.toString()}`;
      }
    } catch (error) {
      body.innerHTML = `<tr><td colspan="12" class="dom-modal-error">${esc(error.message)} <button type="button" data-retry-kind="${kind}">Réessayer</button></td></tr>`;
    }
  }

  async function openCase(encodedId) {
    const caseId = decodeURIComponent(encodedId);
    const modal = byId("case-modal");
    const body = byId("case-detail-body");
    modal.classList.add("open");
    body.innerHTML = '<div class="dom-loading">Chargement de la fiche…</div>';
    try {
      const url = urls.detailUrl.replace("__CASE_ID__", encodeURIComponent(caseId));
      const response = await fetch(url);
      const item = await response.json();
      if (!response.ok) throw new Error(item.error || "Impossible de charger la fiche.");
      byId("case-title").textContent = item.case_id || "Fiche du cas";
      const facts = [
        ["Statut", item.status], ["Créé le", displayDate(item.created_at)],
        ["Clôture estimée", displayDate(item.closed_at)], ["Motif", item.motif],
        ["Catégorie", item.category], ["Type Offre", item.offer_type],
        ["Complexité", item.complexity], ["Numéro appelant", item.caller_number],
        ["Régime fiscal", item.tax_regime], ["Modifié par", item.modified_by],
        ["Première apparition", displayDate(item.first_seen_at)],
        ["Dernière apparition", displayDate(item.last_seen_at)],
        ["Réouvertures", fmt.format(item.reopen_count || 0)]
      ];
      body.innerHTML = `<div class="dom-detail-grid">${facts.map(([label, value]) =>
        `<div class="dom-detail-item"><span>${esc(label)}</span><strong>${esc(value || "—")}</strong></div>`
      ).join("")}</div>
      <strong style="display:block;font-size:11px;margin-bottom:7px">Description complète</strong>
      <div class="dom-description">${esc(item.description || "Aucune description.")}</div>
      <strong style="display:block;font-size:11px;margin:15px 0 4px">Chronologie du cas</strong>
      <ul class="dom-timeline">${(item.events || []).map((event) => {
        const label = event.event_type === "FIRST_SEEN" ? "Première apparition"
          : event.event_type === "REOPENED" ? "Cas réouvert"
          : event.event_type === "LAST_SEEN" ? "Dernière apparition" : "Clôture estimée";
        const duration = event.duration_hours == null ? "" : ` · durée ${fmtDecimal.format(event.duration_hours)} h`;
        return `<li><b>${esc(label)}</b> · ${displayDate(event.event_at)}${esc(duration)}</li>`;
      }).join("") || "<li>Aucun événement enregistré.</li>"}</ul>`;
    } catch (error) {
      body.innerHTML = `<div class="dom-modal-error">${esc(error.message)}</div>`;
    }
  }

  function toggleModal(id, open) { byId(id)?.classList.toggle("open", open); }
  function setExportInput(value) {
    if (!byId("exported-at")) return;
    byId("exported-at").value = String(value || "").slice(0, 19);
  }

  function previewForm(exportedAt = "") {
    if (!selectedFile) return;
    const form = new FormData();
    form.append("dom_file", selectedFile);
    if (exportedAt) form.append("exported_at", exportedAt);
    previewData = null;
    byId("confirm-import").disabled = true;
    byId("preview-error").hidden = true;
    byId("preview-content").style.opacity = ".55";
    fetch(urls.previewUrl, { method: "POST", body: form })
      .then(async (response) => {
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Erreur de prévisualisation.");
        previewData = result;
        const dateInput = byId("exported-at");
        if (!exportedAt) setExportInput(result.exported_at);
        else if (dateInput) dateInput.value = exportedAt;
        byId("preview-file-label").textContent = `${selectedFile.name} · ${fmt.format(result.unique_count)} cas uniques lus`;
        const stats = [
          ["Lignes du fichier", result.row_count], ["Cas uniques", result.unique_count],
          ["Doublons ignorés", result.duplicate_count], ["Nouveaux cas", result.new_count],
          ["À clôturer", result.closed_count], ["Réouvertures estimées", result.reopened_count]
        ];
        byId("preview-stats").innerHTML = stats.map(([label, value]) =>
          `<div><span>${esc(label)}</span><strong>${fmt.format(value || 0)}</strong></div>`
        ).join("");
        const warning = byId("preview-warning");
        warning.hidden = !(result.older_than_latest || result.duplicate_export);
        warning.className = result.duplicate_export ? "dom-modal-error" : "dom-callout";
        warning.textContent = result.duplicate_export
          ? "Un import a déjà été effectué à cette date/heure. Choisissez une date différente ou annulez."
          : "Attention : cet export est plus ancien que le dernier import. Il sera replacé dans l’historique chronologique.";
        byId("confirm-import").disabled = result.duplicate_export;
        byId("preview-content").style.opacity = "1";
      })
      .catch((error) => {
        byId("preview-content").style.opacity = "1";
        byId("preview-error").hidden = false;
        byId("preview-error").className = "dom-modal-error";
        byId("preview-error").textContent = error.message;
        byId("preview-stats").innerHTML = "";
        byId("confirm-import").disabled = true;
      });
  }

  function chooseFile(file) {
    if (!file) return;
    selectedFile = file;
    const label = byId("selected-file");
    if (label) label.textContent = file.name;
    toggleModal("preview-modal", true);
    previewForm();
  }

  function initTabs() {
    document.querySelectorAll(".dom-tab").forEach((button) =>
      button.addEventListener("click", () => setTab(button.dataset.tab))
    );
  }

  function initUpload() {
    const input = byId("dom-file");
    ["choose-file", "empty-choose-file"].forEach((id) =>
      byId(id)?.addEventListener("click", () => input?.click())
    );
    input?.addEventListener("change", () => chooseFile(input.files?.[0]));
    const drop = byId("drop-zone");
    if (drop) {
      ["dragenter", "dragover"].forEach((type) => drop.addEventListener(type, (event) => {
        event.preventDefault(); drop.classList.add("dragging");
      }));
      ["dragleave", "drop"].forEach((type) => drop.addEventListener(type, (event) => {
        event.preventDefault(); drop.classList.remove("dragging");
      }));
      drop.addEventListener("drop", (event) => chooseFile(event.dataTransfer?.files?.[0]));
      drop.addEventListener("click", (event) => {
        if (!event.target.closest("button")) input?.click();
      });
    }
    byId("exported-at")?.addEventListener("change", () => {
      if (selectedFile && byId("exported-at").value) previewForm(byId("exported-at").value);
    });
    byId("confirm-import")?.addEventListener("click", async () => {
      if (!selectedFile || !previewData || previewData.duplicate_export) return;
      const button = byId("confirm-import");
      button.disabled = true;
      button.textContent = "Import en cours…";
      const form = new FormData();
      form.append("dom_file", selectedFile);
      form.append("exported_at", byId("exported-at").value);
      try {
        const response = await fetch(urls.importUrl, { method: "POST", body: form });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Échec de l’import.");
        showToast(`Import terminé · ${fmt.format(result.active_count)} cas ouverts`);
        setTimeout(() => window.location.reload(), 800);
      } catch (error) {
        byId("preview-error").hidden = false;
        byId("preview-error").className = "dom-modal-error";
        byId("preview-error").textContent = error.message;
        button.disabled = false;
        button.textContent = "Confirmer l’import";
      }
    });
    document.querySelectorAll("[data-close]").forEach((button) =>
      button.addEventListener("click", () => toggleModal(button.dataset.close, false))
    );
    document.querySelectorAll(".dom-modal-backdrop").forEach((backdrop) =>
      backdrop.addEventListener("click", (event) => {
        if (event.target === backdrop) backdrop.classList.remove("open");
      })
    );
  }

  function initCases() {
    const openIds = ["filter-q", "filter-motif", "filter-offer", "filter-merchant", "filter-age", "filter-complexity", "filter-category"];
    const closedIds = ["closed-q", "closed-motif", "closed-offer", "closed-merchant", "closed-age", "closed-complexity", "closed-category"];
    openIds.forEach((id) => byId(id)?.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => { openPage = 1; loadCases("open"); }, 180);
    }));
    closedIds.forEach((id) => byId(id)?.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => { closedPage = 1; loadCases("closed"); }, 180);
    }));
    byId("page-prev")?.addEventListener("click", () => { openPage = Math.max(1, openPage - 1); loadCases("open"); });
    byId("page-next")?.addEventListener("click", () => { openPage += 1; loadCases("open"); });
    byId("closed-prev")?.addEventListener("click", () => { closedPage = Math.max(1, closedPage - 1); loadCases("closed"); });
    byId("closed-next")?.addEventListener("click", () => { closedPage += 1; loadCases("closed"); });
    document.querySelectorAll("th[data-sort]").forEach((header) => header.addEventListener("click", () => {
      const key = header.dataset.sort;
      if (sortKey === key) sortDirection = sortDirection === "asc" ? "desc" : "asc";
      else { sortKey = key; sortDirection = "asc"; }
      const kind = byId("panel-closed")?.classList.contains("active") ? "closed" : "open";
      loadCases(kind);
    }));
    document.addEventListener("click", (event) => {
      const retry = event.target.closest("[data-retry-kind]");
      if (retry) { loadCases(retry.dataset.retryKind); return; }
      const row = event.target.closest("tr[data-case]");
      if (row) openCase(row.dataset.case);
    });
  }

  function initHistoryActions() {
    renderImports();
    ["undo-import", "undo-import-history"].forEach((id) => byId(id)?.addEventListener("click", async () => {
      const latest = dashboard.last_import || dashboard.imports?.[0];
      if (!latest) return;
      const message = `Annuler le dernier import « ${latest.filename} » ?\n\nL’historique et l’état des cas seront recalculés à partir de l’import précédent.`;
      if (!window.confirm(message)) return;
      const form = new FormData();
      form.append("confirm", "1");
      const response = await fetch(urls.undoUrl, { method: "POST", body: form });
      const result = await response.json();
      if (!response.ok) return showToast(result.error || "Impossible d’annuler l’import.", true);
      showToast(`Import annulé : ${result.filename}`);
      setTimeout(() => window.location.reload(), 700);
    }));
    byId("copy-kpi")?.addEventListener("click", async () => {
      const m = dashboard.metrics || {};
      const rows = [
        ["Items", "Case DOM BO"],
        ["En instance", formatMetric("open_count", m.open_count)],
        ["En cours (Case du jour)", formatMetric("today_count", m.today_count)],
        ["Instances hors marchand", formatMetric("nonmerchant_count", m.nonmerchant_count)],
        ["Temps de cycle", formatMetric("cycle_rate", m.cycle_rate)],
        ["backlog + 24H", formatMetric("backlog_count", m.backlog_count)],
        ["backlog + 24H (Hors marchand)", formatMetric("nonmerchant_backlog", m.nonmerchant_backlog)]
      ];
      const text = rows.map((row) => row.join("\t")).join("\n");
      try {
        await navigator.clipboard.writeText(text);
        showToast("Tableau KPI copié.");
      } catch {
        const area = document.createElement("textarea");
        area.value = text; document.body.appendChild(area); area.select();
        document.execCommand("copy"); area.remove(); showToast("Tableau KPI copié.");
      }
    });
  }

  function initSettings() {
    const container = byId("merchant-offers");
    if (!container) return;
    const offers = dashboard.settings?.available_offer_types || [];
    const selected = new Set(dashboard.settings?.merchant_offer_types || []);
    container.innerHTML = offers.map((offer, index) =>
      `<label class="dom-offer-option"><input type="checkbox" value="${esc(offer)}" ${selected.has(offer) ? "checked" : ""}><span>${esc(offer)}</span></label>`
    ).join("") || '<div class="dom-loading">Les types d’offre seront proposés après le premier import.</div>';
    byId("save-settings")?.addEventListener("click", async () => {
      const button = byId("save-settings");
      const payload = {
        cycle_target_hours: Number(byId("cycle-hours").value),
        merchant_offer_types: [...container.querySelectorAll("input:checked")].map((input) => input.value)
      };
      button.disabled = true;
      try {
        const response = await fetch(urls.settingsUrl, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Échec de l’enregistrement.");
        showToast("Réglages enregistrés. Les indicateurs sont recalculés.");
        setTimeout(() => window.location.reload(), 700);
      } catch (error) {
        showToast(error.message, true);
        button.disabled = false;
      }
    });
  }

  function initTheme() {
    const key = "dom-cases-theme";
    const theme = localStorage.getItem(key) || "light";
    document.documentElement.dataset.theme = theme;
    byId("theme-toggle")?.addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = next;
      localStorage.setItem(key, next);
    });
  }

  function initTrendRange() {
    document.querySelectorAll("#trend-range button").forEach((button) => button.addEventListener("click", () => {
      trendDays = Number(button.dataset.days);
      document.querySelectorAll("#trend-range button").forEach((item) => item.classList.toggle("active", item === button));
      renderCharts();
    }));
  }

  renderKpis();
  renderCharts();
  initTabs();
  initUpload();
  initCases();
  initHistoryActions();
  initSettings();
  initTheme();
  initTrendRange();
})();
