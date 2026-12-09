/*
 * can-panel.js — Panneau « Communication CAN » de la SPA vECU (JS natif, sans dépendance).
 *
 * Parcours : ① déposer le DBC ou la KMatrix  →  ② KMatrix (télécharger / visualiser)  →  ③ générer le dashboard
 *
 *   <link rel="stylesheet" href="can-panel.css">
 *   <div id="can-panel"></div>
 *   <script src="can-panel.js"></script>
 *   <script>
 *     VecuCan.mount(document.getElementById('can-panel'), {
 *       apiBase: 'https://e9rne0vrik.execute-api.eu-west-3.amazonaws.com/prod',
 *       projectId: currentProject.project_id,
 *       getToken: () => idToken            // jeton Cognito déjà utilisé par la SPA
 *     });
 *   </script>
 */
(function () {
  'use strict';
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmt = v => v == null ? '—' : (Number.isInteger(v) ? String(v) : String(+(+v).toFixed(6)));
  const norm = s => String(s).toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, '');
  const unit = u => (u || '').replace(/^Unit_/, '');
  const MAX_ROWS = 400;

  function mount(root, opt) {
    const st = { preview: null, selected: null, rows: [] };

    async function api(method, path, body) {
      const r = await fetch(`${opt.apiBase}/projects/${encodeURIComponent(opt.projectId)}/can${path}`, {
        method, headers: { 'Content-Type': 'application/json', Authorization: await opt.getToken() },
        body: body === undefined ? undefined : JSON.stringify(body)
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) { const e = new Error(data.error || `Erreur ${r.status}`); e.status = r.status; throw e; }
      return data;
    }

    root.classList.add('vcan');
    root.innerHTML = `
      <section class="vcan-step"><h3><span>1</span> Communication file (DBC or KMatrix)</h3>
        <div class="vcan-row"><input type="file" id="vcan-file" accept=".dbc,.txt,.xlsx">
          <button type="button" id="vcan-upload" class="vcan-btn primary">Upload &amp; generate KMatrix</button></div>
        <div class="vcan-msg" id="vcan-m1"></div></section>

      <section class="vcan-step" id="vcan-s2" hidden><h3><span>2</span> KMatrix</h3>
        <div id="vcan-summary"></div>
        <div class="vcan-row">
          <a class="vcan-btn" id="vcan-dl" target="_blank" rel="noopener">Download KMatrix (Excel)</a>
          <button type="button" class="vcan-btn" id="vcan-view">View KMatrix</button></div>
        <div id="vcan-viewer" hidden>
          <div class="vcan-row">
            <input type="text" id="vcan-q" class="vcan-input" placeholder="Search a signal or message…" autocomplete="off">
            <select id="vcan-tx" class="vcan-input"><option value="">All transmitters</option></select>
            <span class="vcan-hint" id="vcan-count"></span></div>
          <div class="vcan-scroll"><table class="vcan-table"><thead><tr>
            <th>Message</th><th>ID</th><th>Transmitter</th><th>Receivers</th><th>Cycle</th><th>Signal</th><th>Bits</th><th>Length</th>
            <th>Factor</th><th>Offset</th><th>Min</th><th>Max</th><th>Unit</th><th>Send type</th><th>Value table</th></tr></thead>
            <tbody id="vcan-rows"></tbody></table></div>
          <div class="vcan-hint" id="vcan-more"></div>
        </div></section>

      <section class="vcan-step" id="vcan-s3" hidden><h3><span>3</span> Communication dashboard</h3>
        <div class="vcan-row">
          <label><input type="radio" name="vcan-sel" value="all" checked> All messages</label>
          <label><input type="radio" name="vcan-sel" value="some"> Selection</label>
          <label>Simulated duration <input type="number" id="vcan-dur" class="vcan-input small" min="1" max="60" step="1" value="5"> s</label>
          <button type="button" class="vcan-btn primary" id="vcan-gen">Generate dashboard</button></div>
        <div id="vcan-pick" hidden>
          <div class="vcan-row"><input type="text" id="vcan-pq" class="vcan-input" placeholder="Filter messages…" autocomplete="off">
            <button type="button" class="vcan-btn" id="vcan-pall">Select all</button><button type="button" class="vcan-btn" id="vcan-pnone">Clear all</button>
            <span class="vcan-hint" id="vcan-pcount"></span></div>
          <div class="vcan-list" id="vcan-plist"></div></div>
        <div class="vcan-msg" id="vcan-m3"></div>
        <div class="vcan-row" id="vcan-links"></div>
        <iframe id="vcan-frame" title="CAN communication dashboard" hidden></iframe></section>`;
    const $ = id => root.querySelector('#' + id);
    const msg = (id, html, kind) => { const e = $(id); e.className = 'vcan-msg ' + (kind || ''); e.innerHTML = html || ''; };

    /* ---------- ① dépôt du DBC + génération de la KMatrix ---------- */
    $('vcan-upload').onclick = async () => {
      const f = $('vcan-file').files[0];
      if (!f) return msg('vcan-m1', 'Choose a .dbc / .txt (DBC) or .xlsx (KMatrix) file.', 'err');
      const kind = /\.xlsx$/i.test(f.name) ? 'kmatrix' : 'dbc';
      const btn = $('vcan-upload'); btn.disabled = true;
      try {
        msg('vcan-m1', 'Uploading file…');
        const { upload } = await api('POST', '/upload-url', { kind });
        const fd = new FormData(); Object.entries(upload.fields).forEach(([k, v]) => fd.append(k, v)); fd.append('file', f);
        const up = await fetch(upload.url, { method: 'POST', body: fd });
        if (!up.ok) throw new Error(`Upload rejected by S3 (${up.status}) — check the bucket CORS rule`);
        msg('vcan-m1', kind === 'kmatrix' ? 'Reading and checking the KMatrix…' : 'Reading the DBC and generating the KMatrix…');
        const r = await api('POST', '/parse', { source: kind });
        msg('vcan-m1', (kind === 'kmatrix' ? 'KMatrix imported' : 'KMatrix generated') + ` for network <b>${esc(r.summary.network)}</b>.` +
          ((r.warnings || []).length ? `<br><small>${r.warnings.slice(0, 5).map(esc).join('<br>')}</small>` : ''), 'ok');
        await showKMatrix(r.kmatrix_url, r.kmatrix_preview_url, r.checks);
      } catch (e) { msg('vcan-m1', esc(e.message), 'err'); }
      finally { btn.disabled = false; }
    };

    async function showKMatrix(kmUrl, previewUrl, checks) {
      st.preview = await (await fetch(previewUrl)).json();
      const p = st.preview, nE = (checks || p.checks || []).filter(c => c.Severity === 'Error').length;
      const byTx = {};
      p.messages.forEach(m => m.tx.forEach(t => { byTx[t] = (byTx[t] || 0) + 1; }));
      $('vcan-summary').innerHTML = `<div class="vcan-kpis">
        <div><b>${esc(p.network)}</b><span>network</span></div>
        <div><b>${p.nodes.length}</b><span>nodes: ${esc(p.nodes.join(', '))}</span></div>
        <div><b>${p.messages.length}</b><span>messages · ${Object.entries(byTx).map(([k, v]) => `${esc(k)} ${v}`).join(' · ')}</span></div>
        <div><b>${p.signals_total.toLocaleString('en-US')}</b><span>signals</span></div>
        <div class="${nE ? 'warn' : ''}"><b>${nE}</b><span>issue${nE > 1 ? 's' : ''} in the file</span></div></div>`;
      $('vcan-dl').href = kmUrl;
      $('vcan-tx').innerHTML = '<option value="">All transmitters</option>' + p.nodes.map(n => `<option>${esc(n)}</option>`).join('');
      st.rows = [];
      p.messages.forEach(m => m.signals.forEach(s => st.rows.push({ m, s, key: norm(m.name + ' ' + s.n) })));
      st.selected = new Set(p.messages.map(m => m.name));
      $('vcan-s2').hidden = false; $('vcan-s3').hidden = false;
      renderRows(); renderPick();
    }

    /* ---------- ② visualiser la KMatrix ---------- */
    $('vcan-view').onclick = () => { const v = $('vcan-viewer'); v.hidden = !v.hidden; $('vcan-view').textContent = v.hidden ? 'View KMatrix' : 'Hide KMatrix'; };
    $('vcan-q').oninput = renderRows; $('vcan-tx').onchange = renderRows;
    function renderRows() {
      const q = norm($('vcan-q').value.trim()), tx = $('vcan-tx').value;
      const hits = st.rows.filter(r => (!q || r.key.includes(q)) && (!tx || r.m.tx.includes(tx)));
      const shown = hits.slice(0, MAX_ROWS);
      let prev = null;
      $('vcan-rows').innerHTML = shown.map(({ m, s }) => {
        const first = m !== prev; prev = m;
        const vt = Object.entries(s.values || {});
        return `<tr class="${first ? 'first' : ''}">
          <td class="b">${first ? esc(m.name) : ''}</td><td class="mono">${first ? esc(m.id_hex) : ''}</td>
          <td>${first ? esc(m.tx.join(', ')) : ''}</td><td>${first ? esc(m.rx.join(', ') || '—') : ''}</td>
          <td class="mono">${first ? (m.cycle_ms ? m.cycle_ms + ' ms' : 'event') : ''}</td>
          <td class="b">${esc(s.n)}${s.role ? ` <span class="vcan-role">${esc(s.role)}</span>` : ''}</td>
          <td class="mono">${s.order === 'Intel' ? `${s.start}–${s.start + s.len - 1}` : `${s.start} (MSB)`}</td><td class="mono">${s.len}</td>
          <td class="mono">${fmt(s.factor)}</td><td class="mono">${fmt(s.offset)}</td><td class="mono">${fmt(s.min)}</td><td class="mono">${fmt(s.max)}</td>
          <td>${esc(unit(s.unit)) || '—'}</td><td>${esc(s.send_type) || '—'}</td>
          <td class="vt">${vt.length ? vt.slice(0, 4).map(([k, v]) => `<span title="${esc(k)} = ${esc(v)}">${esc(k)} = ${esc(v)}</span>`).join('') + (vt.length > 4 ? `<span title="${esc(vt.slice(4).map(([k, v]) => k + ' = ' + v).join('\n'))}">+${vt.length - 4}</span>` : '') : '—'}</td></tr>`;
      }).join('') || `<tr><td colspan="15" class="vcan-empty">Aucun signal ne correspond.</td></tr>`;
      $('vcan-count').textContent = `${hits.length.toLocaleString('en-US')} signal${hits.length > 1 ? 'aux' : ''}`.replace('signalaux', 'signaux');
      $('vcan-more').textContent = hits.length > MAX_ROWS ? `Showing the first ${MAX_ROWS}: refine the search or download the KMatrix.` : '';
    }

    /* ---------- ③ dashboard ---------- */
    root.querySelectorAll('input[name="vcan-sel"]').forEach(r => r.onchange = () => { $('vcan-pick').hidden = r.value !== 'some' || !r.checked; });
    $('vcan-pq').oninput = renderPick;
    $('vcan-pall').onclick = () => { visibleMsgs().forEach(m => st.selected.add(m.name)); renderPick(); };
    $('vcan-pnone').onclick = () => { visibleMsgs().forEach(m => st.selected.delete(m.name)); renderPick(); };
    function visibleMsgs() { const q = norm($('vcan-pq').value.trim()); return st.preview.messages.filter(m => !q || norm(m.name).includes(q) || m.signals.some(s => norm(s.n).includes(q))); }
    function renderPick() {
      $('vcan-plist').innerHTML = visibleMsgs().map(m => `<label class="vcan-item"><input type="checkbox" data-n="${esc(m.name)}" ${st.selected.has(m.name) ? 'checked' : ''}>
        <b>${esc(m.name)}</b><span class="mono">${esc(m.id_hex)}</span><span>${esc(m.tx.join(', '))} → ${esc(m.rx.join(', ') || '—')}</span>
        <span>${m.signals.length} signaux</span></label>`).join('');
      $('vcan-plist').querySelectorAll('input').forEach(i => i.onchange = () => { i.checked ? st.selected.add(i.dataset.n) : st.selected.delete(i.dataset.n); count(); });
      count();
    }
    const count = () => $('vcan-pcount').textContent = `${st.selected.size} message(s) selected`;

    $('vcan-gen').onclick = async () => {
      const some = root.querySelector('input[name="vcan-sel"]:checked').value === 'some';
      if (some && !st.selected.size) return msg('vcan-m3', 'Select at least one message.', 'err');
      const btn = $('vcan-gen'); btn.disabled = true;
      try {
        msg('vcan-m3', 'Simulating communication and generating the dashboard…');
        const r = await api('POST', '/dashboard', { messages: some ? [...st.selected] : null, duration_s: +$('vcan-dur').value || 5 });
        showDashboard(r);
      } catch (e) { msg('vcan-m3', esc(e.message), 'err'); }
      finally { btn.disabled = false; }
    };
    function showDashboard(r) {
      msg('vcan-m3', `Dashboard generated: ${r.messages} messages, ${Number(r.frames).toLocaleString('en-US')} frames simulated in ${r.duration_s} s.`, 'ok');
      $('vcan-links').innerHTML = `<a class="vcan-link" href="${esc(r.dashboard_url)}" target="_blank" rel="noopener">Open dashboard in a new tab</a>`;
      const fr = $('vcan-frame'); fr.hidden = false; fr.src = r.dashboard_url;
    }

    /* ---------- reprise d'un projet déjà analysé ---------- */
    api('GET', '/kmatrix').then(r => r.kmatrix_preview_url && showKMatrix(r.kmatrix_url, r.kmatrix_preview_url))
      .then(() => api('GET', '/dashboard')).then(r => r && showDashboard(r)).catch(() => {});
  }

  window.VecuCan = { mount };
})();
