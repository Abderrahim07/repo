/*
 * can-panel-avance.js — Panneau « Communication CAN » pour la SPA vECU (JS natif, sans dépendance).
 *
 *   <link rel="stylesheet" href="can-panel-avance.css">
 *   <div id="can-panel"></div>
 *   <script src="can-panel-avance.js"></script>
 *   <script>
 *     VecuCan.mount(document.getElementById('can-panel'), {
 *       apiBase: 'https://e9rne0vrik.execute-api.eu-west-3.amazonaws.com/prod',
 *       projectId: currentProject.project_id,
 *       getToken: () => sessionStorage.getItem('idToken')      // jeton Cognito déjà utilisé par la SPA
 *     });
 *   </script>
 *
 * Étapes affichées : 1 Fichier DBC · 2 Nœud testé + messages · 3 Scénario · 4 Exécution · 5 Visualisation
 */
(function () {
  'use strict';
  const ACTIONS = ['set', 'ramp', 'fault', 'activate', 'deactivate', 'send'];
  const FAULTS = ['stop', 'resume', 'bad_crc', 'freeze_counter'];
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function mount(root, opt) {
    const st = { model: null, catalog: null, dut: null, selected: new Set(), steps: [], duration: 5, run: null, poll: null };

    async function api(method, path, body) {
      const r = await fetch(`${opt.apiBase}/projects/${encodeURIComponent(opt.projectId)}/can${path}`, {
        method, headers: { 'Content-Type': 'application/json', Authorization: await opt.getToken() },
        body: body === undefined ? undefined : JSON.stringify(body)
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) { const e = new Error(data.error || `Erreur ${r.status}`); e.details = data.details; e.status = r.status; throw e; }
      return data;
    }

    root.classList.add('vcan');
    root.innerHTML = `
      <section class="vcan-step" id="vcan-s1"><h3><span>1</span> Fichier de communication (DBC)</h3>
        <div class="vcan-row"><input type="file" id="vcan-file" accept=".dbc,.txt">
          <button type="button" id="vcan-upload" class="vcan-btn primary">Déposer et analyser</button></div>
        <div class="vcan-msg" id="vcan-s1msg"></div><div id="vcan-summary"></div></section>

      <section class="vcan-step" id="vcan-s2" hidden><h3><span>2</span> Nœud testé et messages à visualiser</h3>
        <div class="vcan-row"><label>Nœud testé (DUT) <select id="vcan-dut"></select></label>
          <input type="search" id="vcan-filter" placeholder="Filtrer les messages…">
          <button type="button" class="vcan-btn" id="vcan-all">Tout</button><button type="button" class="vcan-btn" id="vcan-none">Aucun</button>
          <span class="vcan-hint" id="vcan-count"></span></div>
        <div class="vcan-list" id="vcan-msgs"></div></section>

      <section class="vcan-step" id="vcan-s3" hidden><h3><span>3</span> Scénario</h3>
        <div class="vcan-row"><label>Durée (s) <input type="number" id="vcan-dur" min="0.1" max="600" step="0.1" value="5"></label>
          <button type="button" class="vcan-btn" id="vcan-add">Ajouter une étape</button>
          <label class="vcan-btn">Importer un CSV<input type="file" id="vcan-csv" accept=".csv" hidden></label>
          <button type="button" class="vcan-btn primary" id="vcan-save">Enregistrer le scénario</button></div>
        <datalist id="vcan-targets"></datalist>
        <div class="vcan-scroll"><table class="vcan-table"><thead><tr><th>t (s)</th><th>Action</th><th>Signal / message</th><th>Valeur</th><th>Durée (rampe)</th><th></th></tr></thead>
          <tbody id="vcan-steps"></tbody></table></div>
        <div class="vcan-msg" id="vcan-s3msg"></div></section>

      <section class="vcan-step" id="vcan-s4" hidden><h3><span>4</span> Exécution</h3>
        <div class="vcan-row"><label><input type="radio" name="vcan-mode" value="emulated" checked> Émulation (tous les nœuds depuis le DBC)</label>
          <label><input type="radio" name="vcan-mode" value="firmware"> Firmware réel (nœud testé = firmware compilé)</label>
          <button type="button" class="vcan-btn primary" id="vcan-run">Lancer la simulation</button></div>
        <div class="vcan-msg" id="vcan-s4msg"></div><div id="vcan-runs"></div></section>

      <section class="vcan-step" id="vcan-s5" hidden><h3><span>5</span> Visualisation de la communication</h3>
        <div class="vcan-row" id="vcan-result"></div>
        <iframe id="vcan-frame" title="Visualisation de la communication CAN" loading="lazy"></iframe></section>`;
    const $ = id => root.querySelector('#' + id);
    const msg = (id, text, kind) => { const e = $(id); e.className = 'vcan-msg ' + (kind || ''); e.innerHTML = text || ''; };

    /* ---------- 1. dépôt + analyse ---------- */
    $('vcan-upload').onclick = async () => {
      const f = $('vcan-file').files[0];
      if (!f) return msg('vcan-s1msg', 'Choisir un fichier .dbc (ou .txt au format DBC).', 'err');
      try {
        msg('vcan-s1msg', 'Envoi du fichier…');
        const { upload } = await api('POST', '/upload-url');
        const fd = new FormData(); Object.entries(upload.fields).forEach(([k, v]) => fd.append(k, v)); fd.append('file', f);
        const up = await fetch(upload.url, { method: 'POST', body: fd });
        if (!up.ok) throw new Error(`Dépôt S3 refusé (${up.status}) — vérifier la configuration CORS du bucket`);
        msg('vcan-s1msg', 'Analyse du fichier…');
        await parse();
      } catch (e) { msg('vcan-s1msg', esc(e.message), 'err'); }
    };

    async function parse(dut) {
      const r = await api('POST', '/parse', dut ? { dut } : {});
      st.model = r;
      const s = r.summary;
      msg('vcan-s1msg', `Fichier analysé : réseau <b>${esc(s.network)}</b>.`, 'ok');
      $('vcan-summary').innerHTML = `<div class="vcan-kpis">
        <div><b>${esc(s.bus_type)}</b><span>${s.baudrate / 1000} k / ${s.baudrate_data / 1000} k bit/s</span></div>
        <div><b>${s.nodes.length}</b><span>nœuds : ${esc(s.nodes.join(', '))}</span></div>
        <div><b>${s.messages_total}</b><span>messages</span></div><div><b>${s.signals_total}</b><span>signaux</span></div>
        <div><b>${s.e2e_protected}</b><span>messages avec CRC/compteur</span></div></div>
        ${r.kmatrix_url ? `<a class="vcan-link" href="${esc(r.kmatrix_url)}" target="_blank" rel="noopener">Télécharger la KMatrix (Excel)</a>` : ''}
        ${r.warnings && r.warnings.length ? `<details><summary>${r.warnings.length} avertissement(s) de lecture</summary><pre>${esc(r.warnings.join('\n'))}</pre></details>` : ''}`;
      $('vcan-dut').innerHTML = r.nodes.map(n => `<option ${n === (dut || st.dut) ? 'selected' : ''}>${esc(n)}</option>`).join('');
      st.dut = $('vcan-dut').value;
      if (!st.selected.size) r.messages.slice(0, 8).forEach(m => st.selected.add(m.name));
      renderMsgs();
      const m = await api('GET', '/model');
      st.catalog = await (await fetch(m.catalog_url)).json();
      $('vcan-targets').innerHTML = [...new Set(st.catalog.signals.map(c => c.m))].map(x => `<option value="${esc(x)}">`).join('') +
        st.catalog.signals.map(c => `<option value="${esc(c.m + '.' + c.s)}">${esc(c.u || '')} [${c.min}…${c.max}]${c.vt.length ? ' — ' + esc(c.vt.slice(0, 4).join(', ')) : ''}</option>`).join('');
      try { const sc = await api('GET', '/scenario'); st.steps = toRows(sc); st.duration = sc.duration_s || 5; } catch (e) { if (!st.steps.length) st.steps = defaultRows(); }
      $('vcan-dur').value = st.duration; renderSteps();
      ['vcan-s2', 'vcan-s3', 'vcan-s4'].forEach(id => $(id).hidden = false);
      loadRuns();
    }

    /* ---------- 2. DUT + messages ---------- */
    $('vcan-dut').onchange = e => { st.dut = e.target.value; renderMsgs(); };
    $('vcan-filter').oninput = renderMsgs;
    $('vcan-all').onclick = () => { visibleMsgs().forEach(m => st.selected.add(m.name)); renderMsgs(); };
    $('vcan-none').onclick = () => { st.selected.clear(); renderMsgs(); };
    function visibleMsgs() {
      const q = $('vcan-filter').value.trim().toLowerCase();
      return st.model.messages.filter(m => !q || m.name.toLowerCase().includes(q) || m.id_hex.toLowerCase().includes(q));
    }
    function renderMsgs() {
      const list = visibleMsgs();
      $('vcan-msgs').innerHTML = list.map(m => {
        const out = m.tx.includes(st.dut);
        return `<label class="vcan-item"><input type="checkbox" data-n="${esc(m.name)}" ${st.selected.has(m.name) ? 'checked' : ''}>
          <span class="vcan-dir ${out ? 'ecu' : 'gw'}">${out ? '←' : '→'}</span><b>${esc(m.name)}</b>
          <span class="mono">${esc(m.id_hex)}</span><span>${m.cycle_ms ? m.cycle_ms + ' ms' : 'événement'}</span>
          <span>${m.signals} signaux${m.e2e ? ' · E2E' : ''}</span><span class="vcan-hint">${esc(m.tx.join(', '))} → ${esc(m.rx.join(', ') || '—')}</span></label>`;
      }).join('') || '<p class="vcan-hint">Aucun message ne correspond au filtre.</p>';
      $('vcan-msgs').querySelectorAll('input').forEach(i => i.onchange = () => { i.checked ? st.selected.add(i.dataset.n) : st.selected.delete(i.dataset.n); count(); });
      count();
    }
    const count = () => $('vcan-count').textContent = `${st.selected.size} message(s) sélectionné(s)`;

    /* ---------- 3. scénario ---------- */
    function defaultRows() { return [{ t: 0, action: 'set', target: '', value: '', duration: '' }]; }
    function toRows(sc) {
      const rows = [];
      (sc.steps || []).forEach(s => {
        ['set', 'ramp', 'fault'].forEach(a => Object.entries(s[a] || {}).forEach(([k, v]) =>
          rows.push({ t: s.t, action: a, target: k, value: Array.isArray(v) ? v.join(';') : v, duration: a === 'ramp' ? s.duration : '' })));
        ['activate', 'deactivate'].forEach(a => [].concat(s[a] || []).forEach(k => rows.push({ t: s.t, action: a, target: k, value: '', duration: '' })));
        if (s.send) rows.push({ t: s.t, action: 'send', target: s.send, value: s.data || '', duration: '' });
      });
      return rows.length ? rows : defaultRows();
    }
    function toScenario() {
      const steps = st.steps.filter(r => r.target).map(r => {
        const t = +r.t, v = r.value === '' || isNaN(+r.value) ? r.value : +r.value;
        if (r.action === 'set') return { t, set: { [r.target]: v } };
        if (r.action === 'ramp') { const [a, b] = String(r.value).split(';').map(Number); return { t, ramp: { [r.target]: [a, b] }, duration: +r.duration || 1 }; }
        if (r.action === 'fault') return { t, fault: { [r.target]: r.value || 'stop' } };
        if (r.action === 'send') return Object.assign({ t, send: r.target, repeat: 0 }, r.value ? { data: String(r.value) } : {});
        return { t, [r.action]: r.target };
      });
      return { duration_s: +$('vcan-dur').value || 5, steps };
    }
    function renderSteps() {
      $('vcan-steps').innerHTML = st.steps.map((r, i) => `<tr>
        <td><input type="number" step="0.01" min="0" data-i="${i}" data-k="t" value="${esc(r.t)}"></td>
        <td><select data-i="${i}" data-k="action">${ACTIONS.map(a => `<option ${a === r.action ? 'selected' : ''}>${a}</option>`).join('')}</select></td>
        <td><input list="vcan-targets" data-i="${i}" data-k="target" value="${esc(r.target)}" placeholder="Message.Signal"></td>
        <td>${r.action === 'fault' ? `<select data-i="${i}" data-k="value">${FAULTS.map(f => `<option ${f === r.value ? 'selected' : ''}>${f}</option>`).join('')}</select>`
          : `<input data-i="${i}" data-k="value" value="${esc(r.value)}" placeholder="${r.action === 'ramp' ? 'début;fin' : r.action === 'send' ? 'octets hex (option)' : 'valeur ou libellé'}">`}</td>
        <td><input type="number" step="0.1" min="0" data-i="${i}" data-k="duration" value="${esc(r.duration)}" ${r.action === 'ramp' ? '' : 'disabled'}></td>
        <td><button type="button" class="vcan-x" data-del="${i}" aria-label="Supprimer l'étape">×</button></td></tr>`).join('');
      $('vcan-steps').querySelectorAll('[data-k]').forEach(el => el.onchange = () => {
        st.steps[el.dataset.i][el.dataset.k] = el.value;
        if (el.dataset.k === 'action') renderSteps();
      });
      $('vcan-steps').querySelectorAll('[data-del]').forEach(b => b.onclick = () => { st.steps.splice(+b.dataset.del, 1); renderSteps(); });
    }
    $('vcan-add').onclick = () => { const last = st.steps[st.steps.length - 1]; st.steps.push({ t: last ? +last.t + 0.5 : 0, action: 'set', target: '', value: '', duration: '' }); renderSteps(); };
    $('vcan-csv').onchange = async e => {
      const text = await e.target.files[0].text();
      const [head, ...lines] = text.trim().split(/\r?\n/);
      const cols = head.split(',').map(s => s.trim());
      st.steps = lines.filter(Boolean).map(l => { const v = l.split(','); const o = {}; cols.forEach((c, i) => o[c] = (v[i] || '').trim());
        return { t: o.t, action: o.action, target: o.target, value: o.value, duration: o.duration || '' }; });
      renderSteps(); msg('vcan-s3msg', `${st.steps.length} étape(s) importée(s). Penser à enregistrer.`, 'ok');
    };
    $('vcan-save').onclick = async () => {
      try { const r = await api('PUT', '/scenario', toScenario()); msg('vcan-s3msg', `Scénario enregistré : ${r.steps} étape(s), ${r.duration_s} s.`, 'ok'); }
      catch (e) { msg('vcan-s3msg', esc(e.message) + (e.details ? '<ul>' + e.details.map(d => `<li>${esc(d)}</li>`).join('') + '</ul>' : ''), 'err'); }
    };

    /* ---------- 4. exécution ---------- */
    $('vcan-run').onclick = async () => {
      const mode = root.querySelector('input[name="vcan-mode"]:checked').value;
      if (!st.selected.size) return msg('vcan-s4msg', 'Sélectionner au moins un message à l\'étape 2.', 'err');
      try {
        $('vcan-run').disabled = true; msg('vcan-s4msg', mode === 'firmware' ? 'Démarrage du conteneur firmware…' : 'Simulation en cours…');
        const r = await api('POST', '/simulate', { mode, dut: st.dut, messages: [...st.selected], scenario: toScenario(), duration_s: +$('vcan-dur').value });
        showRun(r);
        if (r.state === 'RUNNING') poll(r.run_id);
      } catch (e) { msg('vcan-s4msg', esc(e.message), 'err'); }
      finally { $('vcan-run').disabled = false; }
    };
    function poll(id) {
      clearInterval(st.poll);
      st.poll = setInterval(async () => {
        try { const r = await api('GET', '/runs/' + encodeURIComponent(id)); if (r.state !== 'RUNNING') { clearInterval(st.poll); showRun(r); loadRuns(); } }
        catch (e) { clearInterval(st.poll); msg('vcan-s4msg', esc(e.message), 'err'); }
      }, 3000);
    }
    function showRun(r) {
      if (r.state === 'RUNNING') return msg('vcan-s4msg', `Exécution ${esc(r.run_id)} en cours…`);
      if (r.state === 'FAILED') return msg('vcan-s4msg', `Échec de l'exécution ${esc(r.run_id)} : ${esc(r.error || '')}`, 'err');
      const ok = r.verdict === 'PASS';
      msg('vcan-s4msg', `Exécution ${esc(r.run_id)} terminée : ${r.frames} trames — communication <b class="${ok ? 'pass' : 'fail'}">${esc(r.verdict)}</b>`, ok ? 'ok' : 'err');
      $('vcan-s5').hidden = false;
      $('vcan-result').innerHTML = [['viewer_url', 'Ouvrir en plein écran'], ['trace_url', 'Trace .asc (CANoe)'], ['signals_url', 'Signaux .csv'], ['summary_url', 'Résumé .json'], ['firmware_log_url', 'Journal du firmware']]
        .filter(([k]) => r[k]).map(([k, l]) => `<a class="vcan-link" href="${esc(r[k])}" target="_blank" rel="noopener">${l}</a>`).join('');
      $('vcan-frame').src = r.viewer_url;
      $('vcan-s5').scrollIntoView({ behavior: 'smooth', block: 'start' });
      loadRuns();
    }
    async function loadRuns() {
      try {
        const { runs } = await api('GET', '/runs');
        $('vcan-runs').innerHTML = runs.length ? `<details><summary>Exécutions précédentes (${runs.length})</summary><ul class="vcan-runs">${runs.map(x =>
          `<li><button type="button" class="vcan-linkbtn" data-run="${esc(x.run_id)}">${esc(x.run_id)}</button> ${esc(x.mode || '')} · ${esc(x.state || '')} ${x.verdict ? `· <b class="${x.verdict === 'PASS' ? 'pass' : 'fail'}">${esc(x.verdict)}</b>` : ''}</li>`).join('')}</ul></details>` : '';
        $('vcan-runs').querySelectorAll('[data-run]').forEach(b => b.onclick = async () => showRun(await api('GET', '/runs/' + encodeURIComponent(b.dataset.run))));
      } catch (e) { /* liste facultative */ }
    }

    /* ---------- reprise : projet déjà analysé ---------- */
    api('GET', '/model').then(() => parse()).catch(() => {});
  }

  window.VecuCanAvance = { mount };
})();
