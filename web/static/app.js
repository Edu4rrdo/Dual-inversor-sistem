(() => {
  const MAX_PLANT_W = 6600;
  let currentUser = null;
  let currentConfig = { tarifa_mxn_kwh: 3.5, meta_diaria_kwh: 25.0 };
  let activePreset = 'today';
  let activeRange = { start: '', end: '' };
  let kwhMode = 'daily';
  let lastDashboardData = null;
  let autoRefreshTimer = null;

  let powerChart = null;
  let kwhChart = null;
  let shareChart = null;

  const $ = (id) => document.getElementById(id);

  function fmtNum(val, dec = 2) {
    return Number(val || 0).toLocaleString('es-MX', {
      minimumFractionDigits: dec,
      maximumFractionDigits: dec,
    });
  }

  function fmtMoney(val) {
    return '$' + fmtNum(val, 2);
  }

  function escapeHtml(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function showFeedback(el, msg, ok = true) {
    el.textContent = msg;
    el.className = `feedback ${ok ? 'ok' : 'error'}`;
    el.classList.remove('hidden');
  }

  async function apiFetch(url, options = {}) {
    const res = await fetch(url, {
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    if (res.status === 401 && !url.endsWith('/api/login')) {
      showLogin();
      throw new Error('Sesión expirada');
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `Error HTTP ${res.status}`);
    }
    return data;
  }

  function localDateISO(offsetDays = 0) {
    const utcNow = new Date();
    const localMs = utcNow.getTime() - 6 * 3600 * 1000 + offsetDays * 86400 * 1000;
    return new Date(localMs).toISOString().slice(0, 10);
  }

  function applyPreset(preset) {
    activePreset = preset;
    document.querySelectorAll('.chip-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.preset === preset);
    });

    const today = lastDashboardData?.range?.today_local || localDateISO(0);
    let start = today;
    let end = today;

    if (preset === 'yesterday') {
      const y = localDateISO(-1);
      start = y;
      end = y;
    } else if (preset === '7d') {
      start = localDateISO(-6);
    } else if (preset === '30d') {
      start = localDateISO(-29);
    } else if (preset === 'month') {
      start = today.slice(0, 8) + '01';
    } else if (preset === 'all') {
      start = lastDashboardData?.range?.min_date || '2026-09-01';
    }

    activeRange = { start, end };
    $('date-start').value = start;
    $('date-end').value = end;
  }

  function showLogin() {
    stopAutoRefresh();
    currentUser = null;
    $('app-view').classList.add('hidden');
    $('login-view').classList.remove('hidden');
  }

  function showApp(meData) {
    currentUser = meData.user;
    currentConfig = meData.config;
    $('login-view').classList.add('hidden');
    $('app-view').classList.remove('hidden');

    const roleLabel = currentUser.role === 'admin' ? 'Admin' : 'Familiar';
    $('user-badge').textContent = `${currentUser.nombre} (${roleLabel})`;

    const isAdmin = currentUser.role === 'admin';
    $('admin-settings-card').classList.toggle('hidden', !isAdmin);
    $('admin-users-card').classList.toggle('hidden', !isAdmin);

    if (isAdmin) {
      $('cfg-tarifa').value = currentConfig.tarifa_mxn_kwh;
      $('cfg-meta-verano').value = currentConfig.meta_verano_kwh;
      $('cfg-meta-invierno').value = currentConfig.meta_invierno_kwh;
      $('cfg-meta-auto').checked = Boolean(currentConfig.meta_auto_clima);
      loadUsers();
    }

    applyPreset('today');
    loadDashboard();
    startAutoRefresh();
  }

  async function initSession() {
    try {
      const me = await apiFetch('/api/me');
      showApp(me);
    } catch {
      showLogin();
    }
  }

  async function loadDashboard() {
    try {
      const qs = new URLSearchParams({
        start: activeRange.start,
        end: activeRange.end,
      });
      const data = await apiFetch(`/api/solar/dashboard?${qs.toString()}`);
      lastDashboardData = data;
      renderDashboard(data);
    } catch (err) {
      console.error('Error cargando dashboard:', err);
    }
  }

  function renderDashboard(data) {
    const { live, summary, range, config, weather, power_series, daily, monthly } = data;
    currentConfig = config;

    // Clima en vivo Boca del Río
    const wPill = $('weather-pill');
    if (weather) {
      $('weather-pill-text').textContent = `${weather.emoji} Boca del Río: ${weather.temp_actual}°C (Máx ${weather.temp_max}°C)`;
      wPill.title = `${weather.descripcion} · Sensación actual: ${weather.sensacion_actual}°C (Máx ${weather.sensacion_max}°C) · Humedad: ${weather.humedad}%`;
      wPill.classList.remove('hidden');
    } else {
      wPill.classList.add('hidden');
    }

    // Estado en vivo
    const pill = $('live-pill');
    const pillText = $('live-pill-text');
    if (live) {
      pill.className = `status-pill status-${live.estado}`;
      const labels = {
        generando: 'Generando Energía',
        nocturno: 'Modo Nocturno',
        espera: 'En Espera / Nublado',
        sin_datos: 'Sin Lectura Reciente',
      };
      pillText.textContent = labels[live.estado] || 'Activo';
      $('last-update-text').textContent = `Última lectura: ${live.timestamp_local} (UTC-6)`;

      $('kpi-live-w').textContent = `${fmtNum(live.total_w, 0)} W`;
      $('kpi-live-g').textContent = `${fmtNum(live.growatt_w, 0)} W`;
      $('kpi-live-s').textContent = `${fmtNum(live.solis_w, 0)} W`;
      const capPct = Math.min(100, Math.round((live.total_w / MAX_PLANT_W) * 100));
      $('capacity-bar').style.width = `${capPct}%`;

      $('kpi-today-kwh').textContent = `${fmtNum(live.hoy_total_kwh, 2)} kWh`;
      $('kpi-goal-text').textContent = `${fmtNum(config.meta_diaria_kwh, 1)} kWh`;
      $('kpi-today-mxn').textContent = fmtMoney(live.hoy_ahorro_mxn);
      $('kpi-goal-reason').textContent = config.meta_motivo || '';
      const goalPct = Math.min(100, Math.round((live.hoy_total_kwh / config.meta_diaria_kwh) * 100));
      $('goal-bar').style.width = `${goalPct}%`;

      const vsEl = $('kpi-today-vs');
      if (live.ayer_total_kwh > 0) {
        const diffPct = ((live.hoy_total_kwh - live.ayer_total_kwh) / live.ayer_total_kwh) * 100;
        const sign = diffPct >= 0 ? '+' : '';
        vsEl.textContent = `${sign}${diffPct.toFixed(0)}% vs ayer`;
        vsEl.className = `kpi-tag ${diffPct >= 0 ? 'green' : 'neutral'}`;
      } else {
        vsEl.textContent = 'Hoy';
        vsEl.className = 'kpi-tag neutral';
      }

      $('rec-window-today').textContent =
        live.hoy_inicio_sol && live.hoy_fin_sol
          ? `${live.hoy_inicio_sol} – ${live.hoy_fin_sol} hrs`
          : 'Sin generación hoy';
    }

    // Periodo y ahorro
    $('kpi-range-days').textContent = range.days === 1 ? '1 día' : `${range.days} días`;
    $('kpi-period-kwh').textContent = `${fmtNum(summary.total_kwh, 2)} kWh`;
    $('kpi-avg-kwh').textContent = `${fmtNum(summary.promedio_diario_kwh, 2)} kWh/día`;
    $('kpi-period-g').textContent = `${fmtNum(summary.growatt_kwh, 2)} kWh`;
    $('kpi-period-s').textContent = `${fmtNum(summary.solis_kwh, 2)} kWh`;

    $('kpi-tarifa-tag').textContent = `$${fmtNum(config.tarifa_mxn_kwh, 2)}/kWh`;
    $('kpi-ahorro-mxn').textContent = fmtMoney(summary.ahorro_mxn);
    $('kpi-co2-kg').textContent = `${fmtNum(summary.co2_evitado_kg, 1)} kg`;
    $('kpi-alltime-mxn').textContent = fmtMoney(summary.all_time_ahorro_mxn);

    // Participación y récords
    $('share-g-text').textContent = `${fmtNum(summary.growatt_kwh, 2)} kWh (${summary.growatt_pct}%)`;
    $('share-s-text').textContent = `${fmtNum(summary.solis_kwh, 2)} kWh (${summary.solis_pct}%)`;
    $('rec-best-day').textContent = summary.mejor_dia
      ? `${summary.mejor_dia.dia} (${fmtNum(summary.mejor_dia.total_kwh, 2)} kWh)`
      : '—';
    $('rec-peak-w').textContent = summary.pico_rango
      ? `${fmtNum(summary.pico_rango.total_w, 0)} W (${summary.pico_rango.momento})`
      : '—';
    $('rec-alltime-kwh').textContent = `${fmtNum(summary.all_time_kwh, 2)} kWh (${fmtMoney(summary.all_time_ahorro_mxn)})`;
    $('rec-db-rows').textContent = `${Number(range.total_db_rows || 0).toLocaleString('es-MX')} registros`;

    // Enlaces CSV sincronizados con rango activo
    const csvQs = new URLSearchParams({ start: range.start, end: range.end });
    $('btn-export-daily').href = `/api/solar/export?mode=daily&${csvQs.toString()}`;
    $('btn-export-raw').href = `/api/solar/export?mode=raw&${csvQs.toString()}`;

    renderPowerChart(power_series);
    renderKwhChart(kwhMode === 'daily' ? daily : monthly);
    renderShareChart(summary.growatt_kwh, summary.solis_kwh);
    renderHistoryTable(daily);
  }

  function renderPowerChart(series) {
    const granMap = {
      '5min': 'Lecturas reales cada 5 minutos (hora local UTC-6)',
      hourly_avg: 'Promedio horario (W) en el rango seleccionado',
      daily_peak: 'Potencia pico diaria (W) en rangos mayores a 14 días',
    };
    $('power-granularity-note').textContent = granMap[series.granularity] || '';

    const ctx = $('power-chart').getContext('2d');
    if (powerChart) powerChart.destroy();
    powerChart = new Chart(ctx, {
      type: 'line',
      data: {
        labels: series.labels,
        datasets: [
          {
            label: 'Total Combinado (W)',
            data: series.total_w,
            borderColor: '#f59e0b',
            backgroundColor: 'rgba(245, 158, 11, 0.14)',
            borderWidth: 2.2,
            fill: true,
            tension: 0.25,
            pointRadius: series.labels.length > 90 ? 0 : 2,
          },
          {
            label: 'Growatt (W)',
            data: series.growatt_w,
            borderColor: '#10b981',
            borderWidth: 1.8,
            fill: false,
            tension: 0.25,
            pointRadius: 0,
          },
          {
            label: 'Solis (W)',
            data: series.solis_w,
            borderColor: '#38bdf8',
            borderWidth: 1.8,
            fill: false,
            tension: 0.25,
            pointRadius: 0,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { labels: { color: '#cbd5e1', usePointStyle: true } },
        },
        scales: {
          x: { ticks: { color: '#94a3b8', maxTicksLimit: 10 }, grid: { color: 'rgba(148,163,184,0.08)' } },
          y: {
            beginAtZero: true,
            ticks: { color: '#94a3b8', callback: (v) => `${v} W` },
            grid: { color: 'rgba(148,163,184,0.08)' },
          },
        },
      },
    });
  }

  function renderKwhChart(items) {
    const labels = items.map((i) => (kwhMode === 'daily' ? i.dia : i.mes));
    const gData = items.map((i) => i.growatt_kwh);
    const sData = items.map((i) => i.solis_kwh);

    const ctx = $('kwh-chart').getContext('2d');
    if (kwhChart) kwhChart.destroy();
    kwhChart = new Chart(ctx, {
      type: 'bar',
      data: {
        labels,
        datasets: [
          {
            label: 'Growatt (kWh)',
            data: gData,
            backgroundColor: '#10b981',
            borderRadius: 4,
          },
          {
            label: 'Solis (kWh)',
            data: sData,
            backgroundColor: '#38bdf8',
            borderRadius: 4,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { labels: { color: '#cbd5e1' } },
          tooltip: {
            callbacks: {
              footer: (tooltipItems) => {
                const sum = tooltipItems.reduce((acc, it) => acc + Number(it.parsed.y || 0), 0);
                return `Total: ${sum.toFixed(2)} kWh (${fmtMoney(sum * currentConfig.tarifa_mxn_kwh)})`;
              },
            },
          },
        },
        scales: {
          x: { stacked: true, ticks: { color: '#94a3b8' }, grid: { display: false } },
          y: {
            stacked: true,
            beginAtZero: true,
            ticks: { color: '#94a3b8', callback: (v) => `${v} kWh` },
            grid: { color: 'rgba(148,163,184,0.08)' },
          },
        },
      },
    });
  }

  function renderShareChart(gKwh, sKwh) {
    const ctx = $('share-chart').getContext('2d');
    if (shareChart) shareChart.destroy();
    const hasData = gKwh > 0 || sKwh > 0;
    shareChart = new Chart(ctx, {
      type: 'doughnut',
      data: {
        labels: hasData ? ['Growatt TL-X', 'SolisCloud'] : ['Sin datos'],
        datasets: [
          {
            data: hasData ? [gKwh, sKwh] : [1],
            backgroundColor: hasData ? ['#10b981', '#38bdf8'] : ['#334155'],
            borderWidth: 0,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        cutout: '66%',
        plugins: {
          legend: { display: false },
        },
      },
    });
  }

  function renderHistoryTable(daily) {
    const tbody = $('history-tbody');
    if (!daily || daily.length === 0) {
      tbody.innerHTML = '<tr><td colspan="8" class="empty-cell">Sin datos en el periodo seleccionado.</td></tr>';
      return;
    }
    const rowsDesc = [...daily].reverse();
    tbody.innerHTML = rowsDesc
      .map(
        (r) => `
      <tr>
        <td><strong>${escapeHtml(r.dia)}</strong></td>
        <td><strong>${fmtNum(r.total_kwh, 2)}</strong></td>
        <td>${fmtNum(r.growatt_kwh, 2)}</td>
        <td>${fmtNum(r.solis_kwh, 2)}</td>
        <td>${fmtNum(r.pico_w, 0)} W</td>
        <td>${escapeHtml(r.inicio_sol)} – ${escapeHtml(r.fin_sol)}</td>
        <td class="green-text">${fmtMoney(r.ahorro_mxn)}</td>
        <td>${r.muestras}</td>
      </tr>`
      )
      .join('');
  }

  async function loadUsers() {
    try {
      const { users } = await apiFetch('/api/users');
      const tbody = $('users-tbody');
      tbody.innerHTML = users
        .map((u) => {
          const isSelf = currentUser && u.id === currentUser.id;
          return `
            <tr>
              <td><code>${escapeHtml(u.username)}</code></td>
              <td>${escapeHtml(u.nombre)}</td>
              <td><span class="role-badge role-${escapeHtml(u.role)}">${u.role === 'admin' ? 'Admin' : 'Familiar'}</span></td>
              <td>${escapeHtml(u.ultimo_acceso || 'Nunca')}</td>
              <td>
                <div class="table-actions">
                  <button type="button" class="btn btn-ghost btn-sm btn-reset-user" data-id="${u.id}" data-name="${escapeHtml(u.nombre)}">🔑 Clave</button>
                  ${
                    isSelf
                      ? ''
                      : `<button type="button" class="btn btn-danger-outline btn-sm btn-del-user" data-id="${u.id}" data-name="${escapeHtml(u.nombre)}">🗑️ Borrar</button>`
                  }
                </div>
              </td>
            </tr>`;
        })
        .join('');
    } catch (err) {
      console.error('Error cargando usuarios:', err);
    }
  }

  function startAutoRefresh() {
    stopAutoRefresh();
    if ($('auto-refresh-chk').checked) {
      autoRefreshTimer = setInterval(loadDashboard, 60000);
    }
  }

  function stopAutoRefresh() {
    if (autoRefreshTimer) {
      clearInterval(autoRefreshTimer);
      autoRefreshTimer = null;
    }
  }

  // EVENTOS UI
  $('toggle-login-pass').addEventListener('click', () => {
    const inp = $('login-password');
    inp.type = inp.type === 'password' ? 'text' : 'password';
  });

  $('login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = $('login-error');
    errEl.classList.add('hidden');
    $('login-submit').disabled = true;
    try {
      await apiFetch('/api/login', {
        method: 'POST',
        body: JSON.stringify({
          username: $('login-username').value,
          password: $('login-password').value,
        }),
      });
      $('login-password').value = '';
      const me = await apiFetch('/api/me');
      showApp(me);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    } finally {
      $('login-submit').disabled = false;
    }
  });

  $('btn-logout').addEventListener('click', async () => {
    await apiFetch('/api/logout', { method: 'POST' }).catch(() => {});
    showLogin();
  });

  $('btn-refresh').addEventListener('click', loadDashboard);
  $('auto-refresh-chk').addEventListener('change', () => {
    if ($('auto-refresh-chk').checked) startAutoRefresh();
    else stopAutoRefresh();
  });

  document.querySelectorAll('.tab-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const tab = btn.dataset.tab;
      document.querySelectorAll('.tab-btn').forEach((b) => b.classList.toggle('active', b === btn));
      document.querySelectorAll('.tab-pane').forEach((p) => p.classList.add('hidden'));
      $(`tab-${tab}`).classList.remove('hidden');
      $('date-bar').classList.toggle('hidden', tab === 'familia');
    });
  });

  document.querySelectorAll('.chip-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      applyPreset(btn.dataset.preset);
      loadDashboard();
    });
  });

  $('custom-range-form').addEventListener('submit', (e) => {
    e.preventDefault();
    document.querySelectorAll('.chip-btn').forEach((b) => b.classList.remove('active'));
    activeRange = {
      start: $('date-start').value,
      end: $('date-end').value,
    };
    loadDashboard();
  });

  document.querySelectorAll('.seg-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      kwhMode = btn.dataset.kwhMode;
      document.querySelectorAll('.seg-btn').forEach((b) => b.classList.toggle('active', b === btn));
      if (lastDashboardData) {
        renderKwhChart(kwhMode === 'daily' ? lastDashboardData.daily : lastDashboardData.monthly);
      }
    });
  });

  $('own-password-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const msg = $('own-pass-msg');
    try {
      await apiFetch('/api/me/password', {
        method: 'POST',
        body: JSON.stringify({
          current_password: $('own-curr-pass').value,
          new_password: $('own-new-pass').value,
        }),
      });
      $('own-curr-pass').value = '';
      $('own-new-pass').value = '';
      showFeedback(msg, 'Contraseña actualizada correctamente.', true);
    } catch (err) {
      showFeedback(msg, err.message, false);
    }
  });

  $('settings-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const msg = $('settings-msg');
    try {
      const resp = await apiFetch('/api/settings', {
        method: 'PUT',
        body: JSON.stringify({
          tarifa_mxn_kwh: parseFloat($('cfg-tarifa').value),
          meta_verano_kwh: parseFloat($('cfg-meta-verano').value),
          meta_invierno_kwh: parseFloat($('cfg-meta-invierno').value),
          meta_auto_clima: $('cfg-meta-auto').checked,
        }),
      });
      showFeedback(
        msg,
        `Ajustes guardados. Meta activa hoy: ${fmtNum(resp.meta_diaria_kwh, 1)} kWh (${resp.meta_motivo}).`,
        true
      );
      loadDashboard();
    } catch (err) {
      showFeedback(msg, err.message, false);
    }
  });

  $('create-user-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const msg = $('users-msg');
    try {
      await apiFetch('/api/users', {
        method: 'POST',
        body: JSON.stringify({
          username: $('new-username').value.trim().toLowerCase(),
          nombre: $('new-nombre').value.trim(),
          password: $('new-password').value,
          role: $('new-role').value,
        }),
      });
      $('new-username').value = '';
      $('new-nombre').value = '';
      $('new-password').value = '';
      showFeedback(msg, 'Cuenta familiar creada exitosamente.', true);
      loadUsers();
    } catch (err) {
      showFeedback(msg, err.message, false);
    }
  });

  $('users-tbody').addEventListener('click', async (e) => {
    const resetBtn = e.target.closest('.btn-reset-user');
    if (resetBtn) {
      $('reset-target-id').value = resetBtn.dataset.id;
      $('reset-target-name').textContent = resetBtn.dataset.name;
      $('reset-new-pass').value = '';
      $('reset-msg').classList.add('hidden');
      $('reset-modal').classList.remove('hidden');
      return;
    }

    const delBtn = e.target.closest('.btn-del-user');
    if (delBtn) {
      const name = delBtn.dataset.name;
      if (!confirm(`¿Seguro que deseas eliminar la cuenta de "${name}"?`)) return;
      const msg = $('users-msg');
      try {
        await apiFetch(`/api/users/${delBtn.dataset.id}`, { method: 'DELETE' });
        showFeedback(msg, `Cuenta de "${name}" eliminada.`, true);
        loadUsers();
      } catch (err) {
        showFeedback(msg, err.message, false);
      }
    }
  });

  $('reset-cancel').addEventListener('click', () => $('reset-modal').classList.add('hidden'));

  $('reset-pass-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const msg = $('reset-msg');
    const uid = $('reset-target-id').value;
    try {
      await apiFetch(`/api/users/${uid}/password`, {
        method: 'PUT',
        body: JSON.stringify({ new_password: $('reset-new-pass').value }),
      });
      $('reset-modal').classList.add('hidden');
      showFeedback($('users-msg'), 'Contraseña actualizada correctamente.', true);
    } catch (err) {
      showFeedback(msg, err.message, false);
    }
  });

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }

  initSession();
})();
