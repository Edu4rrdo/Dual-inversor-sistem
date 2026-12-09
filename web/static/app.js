/* Monitor Solar Familiar — Frontend Logic (Light Mode) */

(() => {
  'use strict';

  const MAX_PLANT_W = 6600;
  const POWER_ARC_LEN = 267.04;
  const GOAL_RING_LEN = 289.03;

  const AC_STORAGE_KEY = 'solar_ac_selection';

  function loadAcSelection() {
    try {
      const saved = JSON.parse(localStorage.getItem(AC_STORAGE_KEY) || 'null');
      if (saved && typeof saved === 'object') {
        return {
          '1t': Math.max(0, Math.min(6, parseInt(saved['1t'] ?? 0, 10) || 0)),
          '1_5t': Math.max(0, Math.min(6, parseInt(saved['1_5t'] ?? 1, 10) || 0)),
          '2t': Math.max(0, Math.min(6, parseInt(saved['2t'] ?? 1, 10) || 0)),
        };
      }
    } catch {}
    return { '1t': 0, '1_5t': 1, '2t': 1 };
  }

  function saveAcSelection() {
    try {
      localStorage.setItem(AC_STORAGE_KEY, JSON.stringify(state.acSelection));
    } catch {}
  }

  const state = {
    user: null,
    config: null,
    weather: null,
    todayLocal: null,
    dashboard: null,
    acSelection: loadAcSelection(),
    rangePreset: '7d',
    startDate: null,
    endDate: null,
    energyMode: 'daily',
    todayCurveMode: 'compare',
    activeTab: 'panel',
    autoRefreshTimer: null,
    charts: {
      todayPower: null,
      power: null,
      energy: null,
      share: null,
    },
  };

  // ==================== HELPERS ====================
  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function fmtNum(val, decimals = 2) {
    const n = Number(val || 0);
    return n.toLocaleString('es-MX', {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    });
  }

  function fmtInt(val) {
    return Math.round(Number(val || 0)).toLocaleString('es-MX');
  }

  function fmtMoney(val) {
    const n = Number(val || 0);
    return '$' + n.toLocaleString('es-MX', {
      minimumFractionDigits: 0,
      maximumFractionDigits: 0,
    }) + ' MXN';
  }

  function fmtWatts(val) {
    const n = Number(val || 0);
    if (n >= 1000) {
      return `${fmtNum(n / 1000, 2)} kW`;
    }
    return `${fmtInt(n)} W`;
  }

  function fmtHours(hoursVal) {
    const totalMins = Math.max(0, Math.round(Number(hoursVal || 0) * 60));
    const h = Math.floor(totalMins / 60);
    const m = totalMins % 60;
    return `${h}h ${String(m).padStart(2, '0')}m`;
  }

  function fmtRelativeSeconds(sec) {
    if (sec === null || sec === undefined) return 'Sin datos';
    if (sec < 90) return 'Hace un momento';
    if (sec < 3600) return `Hace ${Math.round(sec / 60)} min`;
    const hrs = Math.floor(sec / 3600);
    return `Hace ${hrs} h`;
  }

  function showAlert(el, msg, isError = false) {
    if (!el) return;
    if (!msg) {
      el.className = 'alert hidden';
      el.textContent = '';
      return;
    }
    el.className = `alert ${isError ? 'alert-error' : 'alert-success'}`;
    el.textContent = msg;
  }

  async function api(url, options = {}) {
    const opts = {
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        ...(options.headers || {}),
      },
      ...options,
    };
    const res = await fetch(url, opts);
    if (res.status === 401) {
      if (!url.includes('/api/login')) {
        handleSessionExpired();
      }
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || 'Sesión expirada o credenciales inválidas');
    }
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || `Error ${res.status}`);
    }
    return res.json();
  }

  // ==================== AUTH & NAVIGATION ====================
  function showLoginView() {
    stopAutoRefresh();
    $('login-view').classList.remove('hidden');
    $('app-view').classList.add('hidden');
  }

  function showAppView() {
    $('login-view').classList.add('hidden');
    $('app-view').classList.remove('hidden');
  }

  function handleSessionExpired() {
    state.user = null;
    showLoginView();
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll('.nav-tab').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.tab === tabName);
    });

    $('tab-panel').classList.toggle('hidden', tabName !== 'panel');
    $('tab-historial').classList.toggle('hidden', tabName !== 'historial');
    $('tab-admin').classList.toggle('hidden', tabName !== 'admin');

    if (tabName === 'admin' && state.user?.role === 'admin') {
      loadAdminUsers();
    }
  }

  function applyUserToUI() {
    const user = state.user;
    if (!user) return;
    const displayName = user.nombre || user.username;
    $('user-name').textContent = displayName;
    $('user-avatar').textContent = displayName.charAt(0).toUpperCase();
    $('user-role-badge').textContent = user.role === 'admin' ? '· Admin' : '';
    $('my-account-info').textContent = `${displayName} (@${user.username}) · Rol: ${user.role === 'admin' ? 'Administrador' : 'Familiar'}`;

    const isAdmin = user.role === 'admin';
    $('admin-settings-card').classList.toggle('hidden', !isAdmin);
    $('admin-users-card').classList.toggle('hidden', !isAdmin);

    if (isAdmin && state.config) {
      populateSettingsForm(state.config);
    }
  }

  function populateSettingsForm(cfg) {
    if (!cfg) return;
    $('set-tarifa').value = cfg.tarifa_mxn_kwh ?? 4.69;
    $('set-meta-verano').value = cfg.meta_verano_kwh ?? 32;
    $('set-meta-invierno').value = cfg.meta_invierno_kwh ?? 18;
    $('set-meta-auto').checked = Boolean(cfg.meta_auto_clima);
    const previewEl = $('set-meta-preview');
    if (previewEl) {
      previewEl.textContent = `Meta activa hoy: ${fmtNum(cfg.meta_diaria_kwh, 1)} kWh (${cfg.temporada || 'verano'}) — ${cfg.meta_motivo || ''}`;
    }
    const cfeEl = $('admin-cfe-status');
    const cfeAct = cfg.cfe_tarifa_actual;
    if (cfeEl && cfeAct?.cuotas) {
      const c = cfeAct.cuotas;
      const ci = cfeAct.cuotas_con_iva || {};
      const actTag = cfeAct.actualizado_en ? ` · Act. ${cfeAct.actualizado_en}` : '';
      cfeEl.textContent = `${cfeAct.temporada_label || '1CNO'} (${cfeAct.tarifa_anio || ''}-${String(cfeAct.tarifa_mes || '').padStart(2, '0')}): Básico $${fmtNum(c.basico, 3)} ($${fmtNum(ci.basico, 2)} c/IVA) · Int $${fmtNum(c.intermedio_1, 3)} ($${fmtNum(ci.intermedio_1, 2)} c/IVA) · Exc $${fmtNum(c.excedente, 3)} ($${fmtNum(ci.excedente, 2)} c/IVA)${actTag}`;
    }
  }

  // ==================== DATE RANGES ====================
  function localTodayIso() {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, '0');
    const d = String(now.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
  }

  function computePresetDates(preset) {
    const todayStr = state.dashboard?.range?.today_local || state.todayLocal || localTodayIso();
    const [y, m, d] = todayStr.split('-').map(Number);
    const today = new Date(Date.UTC(y, m - 1, d));

    const fmtIso = (dt) => dt.toISOString().slice(0, 10);
    const shift = (days) => {
      const copy = new Date(today.getTime());
      copy.setUTCDate(copy.getUTCDate() + days);
      return fmtIso(copy);
    };

    if (preset === 'today') return { start: todayStr, end: todayStr };
    if (preset === 'yesterday') {
      const yest = shift(-1);
      return { start: yest, end: yest };
    }
    if (preset === '7d') return { start: shift(-6), end: todayStr };
    if (preset === '30d') return { start: shift(-29), end: todayStr };
    if (preset === 'month') {
      const firstOfMonth = `${y}-${String(m).padStart(2, '0')}-01`;
      return { start: firstOfMonth, end: todayStr };
    }
    if (preset === 'all') {
      const minDate = state.dashboard?.range?.min_date || '2024-01-01';
      return { start: minDate, end: todayStr };
    }
    return { start: todayStr, end: todayStr };
  }

  function setActivePreset(preset) {
    state.rangePreset = preset;
    document.querySelectorAll('.preset-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.range === preset);
    });
    const { start, end } = computePresetDates(preset);
    state.startDate = start;
    state.endDate = end;
    $('date-start').value = start;
    $('date-end').value = end;
  }

  // ==================== DASHBOARD RENDER ====================
  async function loadDashboard() {
    const params = new URLSearchParams();
    if (state.rangePreset !== 'today') {
      if (state.startDate) params.set('start', state.startDate);
      if (state.endDate) params.set('end', state.endDate);
    }

    try {
      const query = params.toString();
      const data = await api(query ? `/api/solar/dashboard?${query}` : '/api/solar/dashboard');
      state.dashboard = data;
      state.config = data.config;
      state.weather = data.weather;

      if (state.rangePreset === 'today') {
        state.startDate = data.range.today_local;
        state.endDate = data.range.today_local;
      } else if (!state.startDate || !state.endDate) {
        state.startDate = data.range.start;
        state.endDate = data.range.end;
      }
      $('date-start').value = data.range.start;
      $('date-end').value = data.range.end;

      renderWeather(data.weather);
      renderLiveAndGoal(data);
      renderTodayPowerChart(data);
      renderAcEstimator(data.ac_estimator, data.weather);
      renderSolarForecast(data.solar_forecast, data.config);
      renderInverterHealth(data.inverter_health);
      renderSummaryKpis(data);
      renderPowerChart(data.power_series);
      renderEnergyChart(data);
      renderShareAndRecords(data);
      renderHistoryTable(data.daily);
      updateExportLinks(data.range.start, data.range.end);

      if (state.user?.role === 'admin' && data.config) {
        populateSettingsForm(data.config);
      }

      const now = new Date();
      $('last-update-label').textContent = `Act. ${now.toLocaleTimeString('es-MX', { hour: '2-digit', minute: '2-digit' })}`;
    } catch (err) {
      console.error('Error cargando dashboard:', err);
    }
  }

  function renderWeather(weather) {
    const pill = $('weather-pill');
    const uvPill = $('uv-pill');
    if (!weather) {
      pill.classList.add('hidden');
      if (uvPill) uvPill.classList.add('hidden');
      return;
    }
    pill.classList.remove('hidden');
    $('weather-emoji').textContent = weather.emoji || '🌤️';
    $('weather-temp').textContent = `${Math.round(weather.temp_actual)}°C`;
    $('weather-desc').textContent = `${weather.ciudad || 'Boca del Río'} · ${weather.descripcion || ''}`;

    if (uvPill) {
      const uvMax = Number(weather.uv_max ?? 0);
      const uvNow = Number(weather.uv_actual ?? 0);
      const uvLabel = weather.uv_nivel_max || 'Bajo';
      const uvClass = weather.uv_clase_max || 'low';
      uvPill.className = `uv-pill ${uvClass}`;
      $('uv-pill-text').textContent = `UV ${fmtNum(uvNow, 1)} · Máx ${fmtNum(uvMax, 1)} (${uvLabel})`;
    }
  }

  function renderAcEstimator(ac, weather) {
    const sel = state.acSelection || { '1t': 0, '1_5t': 1, '2t': 1 };
    const q1 = Number(sel['1t'] || 0);
    const q15 = Number(sel['1_5t'] || 0);
    const q2 = Number(sel['2t'] || 0);

    $('ac-qty-1t').textContent = q1;
    $('ac-qty-1_5t').textContent = q15;
    $('ac-qty-2t').textContent = q2;
    $('ac-card-1t').classList.toggle('active', q1 > 0);
    $('ac-card-1_5t').classList.toggle('active', q15 > 0);
    $('ac-card-2t').classList.toggle('active', q2 > 0);

    if (!ac) return;

    const rates = ac.rates_kw || {};
    const r1 = Number(rates.ac_1t || 0.65);
    const r15 = Number(rates.ac_1_5t || 0.95);
    const r2 = Number(rates.ac_2t || 1.25);

    const totalUnits = q1 + q15 + q2;
    const totalKw = q1 * r1 + q15 * r15 + q2 * r2;
    const hoyKwh = Number(ac.hoy_kwh ?? state.dashboard?.live?.hoy_total_kwh ?? 0);
    const estKwh = Number(ac.estimado_hoy_kwh || hoyKwh);
    const avgHistKwh = Number(ac.avg_hist_kwh || 0);
    const liveW = Number(ac.live_w ?? state.dashboard?.live?.total_w ?? 0);
    const hoyLoadFactor = Number(ac.hoy_load_factor || 1.0);
    const pred = ac.prediccion || null;

    if (pred) {
      $('ac-pred-title').textContent = `🌤️ ${pred.titulo || 'Predicción de uso (UV + Temp)'}`;
      $('ac-pred-weather').textContent = `${fmtNum(pred.temp_max, 1)}°C · UV ${fmtNum(pred.uv_max, 1)}`;
    } else {
      $('ac-pred-title').textContent = '🌤️ Predicción de uso (UV + Temp)';
      $('ac-pred-weather').textContent = '--°C · UV --';
    }

    const badge = $('ac-live-status');
    badge.className = 'status-pill';

    if (totalUnits === 0 || totalKw <= 0) {
      badge.classList.add('night');
      badge.textContent = 'Selecciona al menos 1 clima';
      $('ac-sel-load-detail').textContent = '0 climas · 0.00 kW';
      $('ac-sel-now').textContent = '0h 00m';
      $('ac-sel-now-sub').textContent = 'agrega climas arriba para calcular';
      $('ac-sel-now-bar').style.width = '0%';
      $('ac-sel-now-note').textContent = `Producción acumulada hoy: ${fmtNum(hoyKwh, 2)} kWh`;
      $('ac-sel-est').textContent = '0h 00m';
      $('ac-sel-est-sub').textContent = 'sin climas seleccionados';
      $('ac-sel-est-bar').style.width = '0%';
      $('ac-sel-hist-hours').textContent = pred
        ? `Uso esperado por clima/UV: ${fmtHours(pred.uso_esperado_h)} (${pred.nivel_calor})`
        : 'Selecciona 1 o más climas arriba';
    } else {
      const hoyKwAdj = totalKw * hoyLoadFactor;
      const nowHours = hoyKwh / hoyKwAdj;

      if (liveW >= hoyKwAdj * 1000) {
        badge.classList.add('live');
        badge.textContent = `Cubre tu selección en vivo (${fmtInt(liveW)} W)`;
      } else if (liveW > 0) {
        const coverPct = Math.round((liveW / (hoyKwAdj * 1000)) * 100);
        badge.classList.add('warn');
        badge.textContent = `Apoyo solar en vivo: ${coverPct}% (${fmtInt(liveW)} W)`;
      } else {
        badge.classList.add('night');
        badge.textContent = 'Sin sol activo (usa lo acumulado hoy)';
      }

      const unitWord = totalUnits === 1 ? 'clima' : 'climas';
      const factorPct = Math.round((hoyLoadFactor - 1) * 100);
      const factorTag = factorPct !== 0 ? ` (${factorPct > 0 ? '+' : ''}${factorPct}% por calor/UV)` : '';
      $('ac-sel-load-detail').textContent = `${totalUnits} ${unitWord} · ${fmtNum(hoyKwAdj, 2)} kW${factorTag}`;
      $('ac-sel-now').textContent = fmtHours(nowHours);
      $('ac-sel-now-sub').textContent = 'cubiertos con lo generado hoy';
      $('ac-sel-now-bar').style.width = `${Math.min(100, (nowHours / 19) * 100).toFixed(1)}%`;
      $('ac-sel-now-note').textContent = `Energía acumulada hoy: ${fmtNum(hoyKwh, 2)} kWh`;

      const predHours = pred ? Number(pred.uso_esperado_h || 0) : 12;
      const predLoadFactor = pred ? Number(pred.load_factor || 1.0) : hoyLoadFactor;
      const predKw = totalKw * predLoadFactor;
      const kwhUsoPred = predHours * predKw;
      const solarEstKwh = pred ? Number(pred.solar_estimado_kwh || estKwh) : estKwh;
      const coveredHours = solarEstKwh / predKw;
      const coverPct = kwhUsoPred > 0 ? Math.round((solarEstKwh / kwhUsoPred) * 100) : 0;

      $('ac-sel-est').textContent = fmtHours(coveredHours);
      $('ac-sel-est-sub').textContent = `cubiertos con ${fmtNum(solarEstKwh, 1)} kWh (${fmtNum(predKw, 2)} kW por calor/UV)`;
      $('ac-sel-est-bar').style.width = `${Math.min(100, coverPct)}%`;

      if (coverPct >= 100) {
        const excedente = solarEstKwh - kwhUsoPred;
        $('ac-sel-hist-hours').textContent = `Uso esperado (${pred?.nivel_calor || 'clima/UV'}): ${fmtHours(predHours)} · Cubres 100% (+${fmtNum(excedente, 1)} kWh extra)`;
      } else {
        const horasRed = Math.max(0, predHours - coveredHours);
        $('ac-sel-hist-hours').textContent = `Uso esperado (${pred?.nivel_calor || 'clima/UV'}): ${fmtHours(predHours)} (~${fmtNum(kwhUsoPred, 1)} kWh) · Cubres ${coverPct}% (~${fmtHours(horasRed)} CFE)`;
      }
    }

    $('ac-proj-kwh').textContent = `Cierre estimado hoy: ${fmtNum(estKwh, 1)} kWh`;
    $('ac-proj-method').textContent = ` · ${ac.metodo || ''}`;
    const uvText = weather ? ` · UV máx ${fmtNum(weather.uv_max, 1)} (${weather.uv_nivel_max || ''})` : '';
    $('ac-hist-ref').textContent = `Base ${ac.dias_hist || 0} días: ${fmtNum(avgHistKwh, 1)} kWh/día${uvText}`;
  }

  function renderLiveAndGoal(data) {
    const live = data.live || {};
    const cfg = data.config || {};

    // Topbar live pill
    const badge = $('live-badge');
    const badgeText = $('live-badge-text');
    badge.className = 'status-pill';
    if (live.estado === 'generando') {
      badge.classList.add('live');
      badgeText.textContent = `Generando · ${fmtWatts(live.total_w)}`;
    } else if (live.estado === 'nocturno') {
      badge.classList.add('night');
      badgeText.textContent = 'Modo nocturno';
    } else if (live.estado === 'espera') {
      badge.classList.add('warn');
      badgeText.textContent = 'Sin lectura reciente';
    } else {
      badgeText.textContent = 'Sin datos';
    }

    // Semicircular SVG Gauge
    const totalW = Number(live.total_w || 0);
    const gW = Number(live.growatt_w || 0);
    const sW = Number(live.solis_w || 0);
    const capRatio = Math.max(0, Math.min(1, totalW / MAX_PLANT_W));
    const arcOffset = POWER_ARC_LEN * (1 - capRatio);

    $('power-arc-fill').style.strokeDashoffset = arcOffset.toFixed(2);
    $('live-total-w').textContent = `${fmtInt(totalW)} W`;
    $('live-capacity-pct').textContent = `${Math.round(capRatio * 100)}% de 6.6 kW instalados`;
    $('live-time-ago').textContent = fmtRelativeSeconds(live.segundos_atras);

    // Split bar Growatt vs Solis
    const invSum = gW + sW;
    const gPct = invSum > 0 ? (gW / invSum) * 100 : 50;
    const sPct = invSum > 0 ? 100 - gPct : 50;
    $('live-split-g').style.width = `${gPct.toFixed(1)}%`;
    $('live-split-s').style.width = `${sPct.toFixed(1)}%`;
    $('live-growatt-w').textContent = `${fmtInt(gW)} W`;
    $('live-solis-w').textContent = `${fmtInt(sW)} W`;

    // Goal Circular Ring
    const hoyKwh = Number(live.hoy_total_kwh || 0);
    const metaKwh = Math.max(1, Number(cfg.meta_diaria_kwh || 32));
    const rawPct = (hoyKwh / metaKwh) * 100;
    const ringRatio = Math.max(0, Math.min(1, hoyKwh / metaKwh));
    const ringOffset = GOAL_RING_LEN * (1 - ringRatio);

    const ringEl = $('goal-ring-fill');
    ringEl.style.strokeDashoffset = ringOffset.toFixed(2);
    ringEl.style.stroke = rawPct >= 80 ? '#10b981' : '#f59e0b';

    $('goal-ring-pct').textContent = `${Math.round(rawPct)}%`;
    $('hoy-total-kwh').textContent = `${fmtNum(hoyKwh, 2)} kWh`;
    const isAutoGoal = Boolean(cfg.meta_auto_clima);
    if ($('goal-card-title')) $('goal-card-title').textContent = isAutoGoal ? 'Estimado Solar de Hoy' : 'Meta Solar de Hoy';
    if ($('goal-ring-sublabel')) $('goal-ring-sublabel').textContent = isAutoGoal ? 'estimado' : 'de meta';
    $('meta-target-kwh').textContent = isAutoGoal
      ? `de ${fmtNum(metaKwh, 1)} kWh estimados`
      : `de ${fmtNum(metaKwh, 1)} kWh`;
    const cfeHoy = cfg.cfe_tarifa_actual || {};
    const rateHoy = Number(cfeHoy.tarifa_efectiva_kwh || cfeHoy.precio_excedente_con_iva || cfg.tarifa_mxn_kwh || 0);
    $('hoy-ahorro-mxn').textContent = `${fmtMoney(live.hoy_ahorro_mxn)} hoy · 1CNO ($${fmtNum(rateHoy, 2)}/kWh)`;
    $('ayer-total-kwh').textContent = `${fmtNum(live.ayer_total_kwh, 2)} kWh`;

    const winStart = live.hoy_inicio_sol || '--:--';
    const winEnd = live.hoy_fin_sol || '--:--';
    $('hoy-solar-window').textContent = `Sol: ${winStart} – ${winEnd}`;
    $('hoy-peak-inline').textContent = `Pico hoy: ${fmtInt(live.hoy_pico_w || 0)} W`;

    const seasonBadge = $('meta-season-badge');
    const isSummer = (cfg.temporada || 'verano') === 'verano';
    seasonBadge.className = `hero-badge ${isSummer ? 'amber' : 'sky'}`;
    seasonBadge.textContent = `${isSummer ? '☀️ Verano' : '❄️ Invierno'}${cfg.meta_auto_clima ? ' · Auto clima' : ''}`;

    $('meta-reason-line').textContent = cfg.meta_motivo || 'Meta configurada manualmente.';
  }

  function renderSummaryKpis(data) {
    const sum = data.summary || {};
    const cfg = data.config || {};
    const range = data.range || {};

    const rangeLabel = range.start === range.end
      ? range.start
      : `${range.start} al ${range.end} (${range.days} días)`;
    if ($('range-active-badge')) $('range-active-badge').textContent = rangeLabel;
    if ($('hist-range-label')) $('hist-range-label').textContent = rangeLabel;

    const totalWh = sum.total_wh ?? Math.round(Number(sum.total_kwh || 0) * 1000);
    $('sum-total-kwh').textContent = `${fmtNum(sum.total_kwh, 2)} kWh`;
    $('sum-daily-avg').textContent = `${fmtInt(totalWh)} Wh · Prom: ${fmtNum(sum.promedio_diario_kwh, 2)} kWh/día`;

    const picoTotalW = sum.pico_rango ? sum.pico_rango.total_w : 0;
    $('sum-peak-w').textContent = `${fmtInt(picoTotalW)} W máx`;
    $('sum-avg-w').textContent = `Prom. en sol: ${fmtInt(sum.avg_solar_w)} W (G: ${fmtInt(sum.avg_growatt_w)} / S: ${fmtInt(sum.avg_solis_w)})`;

    $('sum-ahorro-mxn').textContent = fmtMoney(sum.ahorro_mxn);
    const tempLabel = sum.cfe_temporada === 'MIXTA'
      ? 'Mixta: Verano + Fuera'
      : (sum.cfe_temporada_label || (sum.cfe_temporada === 'VERANO' ? 'Verano' : 'Fuera Verano'));
    const effRate = Number(sum.tarifa_efectiva_kwh ?? cfg.tarifa_mxn_kwh ?? 0);
    $('sum-tarifa-note').textContent = `Tarifa 1CNO (${tempLabel}) · Prom. $${fmtNum(effRate, 2)}/kWh`;
    renderCfeTariffCard(data);

    $('sum-co2-kg').textContent = `${fmtNum(sum.co2_evitado_kg, 1)} kg`;
    $('sum-solar-hours').textContent = `${fmtNum(sum.horas_sol_rango || 0, 1)} h solares · ${fmtInt(sum.lecturas_rango || 0)} lecturas`;
  }

  function renderCfeTariffCard(data) {
    const cfe = data?.summary?.cfe_tarifa || data?.config?.cfe_tarifa_actual;
    const badgeEl = $('cfe-tariff-badge');
    const stripEl = $('cfe-tiers-strip');
    const boxEl = $('cfe-calc-breakdown');
    if (!cfe || !stripEl || !boxEl) return;

    const esMixto = Boolean(cfe.es_mixto && cfe.por_temporada?.verano && cfe.por_temporada?.fuera_verano);
    const subEl = $('cfe-tariff-subtitle');

    if (esMixto) {
      const ver = cfe.por_temporada.verano;
      const inv = cfe.por_temporada.fuera_verano;

      if (badgeEl) {
        badgeEl.className = 'badge-soft amber num';
        badgeEl.textContent = '☀️❄️ Mixta: Verano + Fuera Verano (Oficial CFE)';
      }
      if (subEl) {
        subEl.textContent = `Lapso dividido por temporada: ${ver.dias} días en Verano (Abr–Sep) y ${inv.dias} días Fuera de Verano (Oct–Mar) con cuotas oficiales mensuales de CFE + IVA 16%.`;
      }

      const renderTramo = (tramo, esVerTramo) => {
        const ci = tramo.cuotas_con_iva || {};
        const ratesHtml = esVerTramo
          ? `<span>Básico: <strong>$${fmtNum(ci.basico, 3)}</strong></span>
             <span>Int. Bajo: <strong>$${fmtNum(ci.intermedio_1, 3)}</strong></span>
             <span>Int. Alto: <strong>$${fmtNum(ci.intermedio_2, 3)}</strong></span>
             <span>Excedente: <strong>$${fmtNum(ci.excedente, 3)}</strong></span>`
          : `<span>Básico: <strong>$${fmtNum(ci.basico, 3)}</strong></span>
             <span>Intermedio: <strong>$${fmtNum(ci.intermedio_1, 3)}</strong></span>
             <span>Excedente: <strong>$${fmtNum(ci.excedente, 3)}</strong></span>`;
        const chips = (tramo.desglose_ahorro || []).map((b) => `
          <span class="cfe-tier-chip num">
            <strong>${escapeHtml(b.nombre)}:</strong> ${fmtNum(b.kwh, 1)} kWh × $${fmtNum(b.precio_con_iva, 3)} = <strong>${fmtMoney(b.ahorro_mxn)}</strong>
          </span>
        `).join('');

        return `
          <div class="cfe-season-panel ${esVerTramo ? 'summer' : 'winter'}">
            <div class="cfe-season-head">
              <div class="cfe-season-title">${esVerTramo ? '☀️ Tramo Verano (Abr–Sep)' : '❄️ Tramo Fuera de Verano (Oct–Mar)'}</div>
              <span class="badge-soft ${esVerTramo ? 'amber' : 'sky'} num">${tramo.dias} días · ${fmtNum(tramo.kwh_solar, 1)} kWh</span>
            </div>
            <div class="cfe-season-rates num">${ratesHtml}</div>
            <div class="cfe-season-totals num">
              Sin paneles (${fmtNum((tramo.kwh_red_base || 0) + (tramo.kwh_solar || 0), 1)} kWh): <strong>${fmtMoney(tramo.costo_sin_paneles_mxn)}</strong> − Con paneles: <strong>${fmtMoney(tramo.costo_con_paneles_mxn)}</strong> =
              <span class="cfe-calc-result">${fmtMoney(tramo.ahorro_mxn)} ($${fmtNum(tramo.tarifa_efectiva_kwh, 2)}/kWh)</span>
            </div>
            ${chips ? `<div class="cfe-tier-chips">${chips}</div>` : ''}
          </div>
        `;
      };

      stripEl.className = 'cfe-split-grid';
      stripEl.innerHTML = renderTramo(ver, true) + renderTramo(inv, false);

      boxEl.innerHTML = `
        <div class="cfe-calc-equation num">
          <span>☀️ Ahorro Verano (<strong>${fmtMoney(ver.ahorro_mxn)}</strong>)</span>
          <span>+</span>
          <span>❄️ Ahorro Fuera Verano (<strong>${fmtMoney(inv.ahorro_mxn)}</strong>)</span>
          <span>=</span>
          <span class="cfe-calc-result">Ahorro Total Real: ${fmtMoney(cfe.ahorro_mxn)} ($${fmtNum(cfe.tarifa_efectiva_kwh, 2)}/kWh prom.)</span>
        </div>
      `;
      return;
    }

    stripEl.className = 'odometer-strip';
    const mesesCortos = ['Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun', 'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic'];
    const mesNom = cfe.tarifa_mes ? (mesesCortos[Number(cfe.tarifa_mes) - 1] || cfe.tarifa_mes) : '';
    const periodoStr = mesNom && cfe.tarifa_anio ? `${mesNom} ${cfe.tarifa_anio}` : '';
    const esVer = Boolean(cfe.es_verano ?? (cfe.temporada === 'VERANO'));
    const tempLabel = cfe.temporada_label || (esVer ? 'Verano' : 'Fuera Verano');
    const fuenteTag = cfe.tarifa_fuente === 'CFE_SCRAPER' ? 'Oficial CFE' : 'Respaldo BD';

    if (badgeEl) {
      badgeEl.className = `badge-soft num ${esVer ? 'amber' : 'sky'}`;
      badgeEl.textContent = `${esVer ? '☀️' : '❄️'} ${tempLabel}${periodoStr ? ` · ${periodoStr}` : ''} (${fuenteTag})`;
    }

    if (subEl) {
      const limText = esVer
        ? 'Escalones verano (bimestre 60d): 300 / 300 / 300 kWh + excedente'
        : 'Escalones fuera de verano (bimestre 60d): 150 / 125 / 275 kWh + excedente';
      const syncText = cfe.actualizado_en ? ` · Sincronizada: ${cfe.actualizado_en}` : '';
      subEl.textContent = `${limText} · IVA 16%${syncText}`;
    }

    const c = cfe.cuotas || {};
    const ci = cfe.cuotas_con_iva || {};
    const tiles = esVer
      ? [
          { lbl: 'Básico (0–300 kWh/bim)', val: `$${fmtNum(ci.basico, 3)} /kWh`, sub: `Sin IVA: $${fmtNum(c.basico, 3)}` },
          { lbl: 'Intermedio Bajo', val: `$${fmtNum(ci.intermedio_1, 3)} /kWh`, sub: `Sin IVA: $${fmtNum(c.intermedio_1, 3)}` },
          { lbl: 'Intermedio Alto', val: `$${fmtNum(ci.intermedio_2, 3)} /kWh`, sub: `Sin IVA: $${fmtNum(c.intermedio_2, 3)}` },
          { lbl: 'Excedente (>900 kWh)', val: `$${fmtNum(ci.excedente, 3)} /kWh`, sub: `Sin IVA: $${fmtNum(c.excedente, 3)}`, emerald: true },
        ]
      : [
          { lbl: 'Básico (0–150 kWh/bim)', val: `$${fmtNum(ci.basico, 3)} /kWh`, sub: `Sin IVA: $${fmtNum(c.basico, 3)}` },
          { lbl: 'Intermedio (151–550 kWh)', val: `$${fmtNum(ci.intermedio_1, 3)} /kWh`, sub: `Sin IVA: $${fmtNum(c.intermedio_1, 3)}` },
          { lbl: 'Excedente (>550 kWh)', val: `$${fmtNum(ci.excedente, 3)} /kWh`, sub: `Sin IVA: $${fmtNum(c.excedente, 3)}` },
          { lbl: 'Tarifa Efectiva del Lapso', val: `$${fmtNum(cfe.tarifa_efectiva_kwh, 2)} /kWh`, sub: `Ahorro marginal c/IVA`, emerald: true },
        ];

    stripEl.innerHTML = tiles.map((t) => `
      <div class="odometer-item">
        <div class="odometer-lbl">${escapeHtml(t.lbl)}</div>
        <div class="odometer-val num"${t.emerald ? ' style="color:var(--emerald-deep)"' : ''}>${escapeHtml(t.val)}</div>
        <div class="odometer-sub num">${escapeHtml(t.sub)}</div>
      </div>
    `).join('');

    const sinMxn = fmtMoney(cfe.costo_sin_paneles_mxn || 0);
    const conMxn = fmtMoney(cfe.costo_con_paneles_mxn || 0);
    const ahoMxn = fmtMoney(cfe.ahorro_mxn || 0);
    const totalRedSin = fmtNum((cfe.kwh_red_base || 0) + (cfe.kwh_solar || 0), 1);
    const redBase = fmtNum(cfe.kwh_red_base || 0, 1);
    const desglose = cfe.desglose_ahorro || [];

    const chipsHtml = desglose.length
      ? `<div class="cfe-tier-chips">${desglose.map((b) => `
          <span class="cfe-tier-chip num">
            <strong>${escapeHtml(b.nombre)}:</strong>
            ${fmtNum(b.kwh, 2)} kWh × $${fmtNum(b.precio_con_iva, 3)} = <strong>${fmtMoney(b.ahorro_mxn)}</strong>
          </span>
        `).join('')}</div>`
      : '';

    boxEl.innerHTML = `
      <div class="cfe-calc-equation num">
        <span>Recibo sin paneles (${totalRedSin} kWh en ${cfe.dias_lapso || 1}d): <strong>${sinMxn}</strong></span>
        <span>−</span>
        <span>Con paneles (base red ${redBase} kWh): <strong>${conMxn}</strong></span>
        <span>=</span>
        <span class="cfe-calc-result">Ahorro real: ${ahoMxn} ($${fmtNum(cfe.tarifa_efectiva_kwh || 0, 2)}/kWh prom.)</span>
      </div>
      ${chipsHtml}
    `;
  }

  // ==================== CHARTS (LIGHT MODE) ====================
  const lightTooltip = {
    backgroundColor: '#ffffff',
    titleColor: '#0f172a',
    bodyColor: '#475569',
    borderColor: '#e2e8f0',
    borderWidth: 1,
    padding: 10,
    cornerRadius: 10,
    displayColors: true,
    boxPadding: 4,
  };

  function renderTodayPowerChart(data) {
    if (!window.Chart || !$('chart-today-power')) return;
    const ctx = $('chart-today-power').getContext('2d');
    const live = data?.live || {};
    const isCompare = state.todayCurveMode === 'compare';

    if ($('today-mode-compare')) $('today-mode-compare').classList.toggle('active', isCompare);
    if ($('today-mode-5min')) $('today-mode-5min').classList.toggle('active', !isCompare);

    if ($('today-curve-legend')) {
      $('today-curve-legend').innerHTML = isCompare
        ? `<span class="legend-chip"><span class="dot-amber" style="background:#0f172a"></span> Real (W)</span>
           <span class="legend-chip"><span class="dot-sky" style="background:#8b5cf6"></span> Teórico POA (W)</span>`
        : `<span class="legend-chip"><span class="dot-amber"></span> Growatt</span>
           <span class="legend-chip"><span class="dot-sky"></span> Solis</span>
           <span class="legend-chip"><span class="dot-amber" style="background:#0f172a"></span> Total</span>`;
    }

    if (state.charts.todayPower) {
      state.charts.todayPower.destroy();
    }

    const grad = ctx.createLinearGradient(0, 0, 0, 235);
    grad.addColorStop(0, 'rgba(16, 185, 129, 0.22)');
    grad.addColorStop(1, 'rgba(16, 185, 129, 0.0)');

    if (isCompare) {
      const hourly = data?.solar_forecast?.hourly_today || [];
      if ($('today-curve-meta')) {
        const peakTheo = hourly.reduce((mx, p) => Math.max(mx, Number(p.estimated_w || 0)), 0);
        $('today-curve-meta').textContent = `Pico hoy ${fmtInt(live.hoy_pico_w || 0)} W · Teórico máx ${fmtInt(peakTheo)} W`;
      }

      const labels = hourly.map((p) => p.hora);
      const actualW = hourly.map((p) => (p.actual_w === null || p.actual_w === undefined ? null : Number(p.actual_w)));
      const theoW = hourly.map((p) => Number(p.estimated_w || 0));

      state.charts.todayPower = new Chart(ctx, {
        type: 'line',
        data: {
          labels,
          datasets: [
            {
              label: 'Real (W)',
              data: actualW,
              borderColor: '#0f172a',
              backgroundColor: grad,
              fill: true,
              borderWidth: 2.5,
              tension: 0.32,
              pointRadius: 3,
              pointHoverRadius: 5,
              spanGaps: false,
            },
            {
              label: 'Teórico POA (W)',
              data: theoW,
              borderColor: '#8b5cf6',
              borderDash: [6, 4],
              borderWidth: 2,
              tension: 0.32,
              pointRadius: 0,
              pointHoverRadius: 4,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: { display: false },
            tooltip: {
              ...lightTooltip,
              callbacks: {
                label: (item) => {
                  const val = item.parsed.y;
                  if (val === null || val === undefined) return null;
                  return ` ${item.dataset.label}: ${fmtInt(val)} W`;
                },
                afterBody: (items) => {
                  const idx = items?.[0]?.dataIndex;
                  const pt = hourly[idx];
                  if (!pt) return [];
                  return [` POA: ${pt.irradiance} W/m² · Nubes: ${pt.cloud_cover}% · Celda: ${pt.cell_temp}°C`];
                },
              },
            },
          },
          scales: {
            x: {
              grid: { display: false },
              border: { display: false },
              ticks: { color: '#64748b', font: { size: 11 } },
            },
            y: {
              beginAtZero: true,
              border: { display: false },
              grid: { color: '#f1f5f9' },
              ticks: {
                color: '#64748b',
                font: { size: 11 },
                callback: (v) => (v >= 1000 ? `${(v / 1000).toFixed(1)} kW` : `${v} W`),
              },
            },
          },
        },
      });
      return;
    }

    const series = data?.today_power_series || {};
    if ($('today-curve-meta')) {
      const m = Number(live.hoy_muestras || 0);
      const p = Number(live.hoy_pico_w || 0);
      $('today-curve-meta').textContent = `Pico ${fmtInt(p)} W · ${fmtInt(m)} lecturas`;
    }

    const labels = series.labels || [];
    const totalW = series.total_w || [];
    const growattW = series.growatt_w || [];
    const solisW = series.solis_w || [];

    state.charts.todayPower = new Chart(ctx, {
      type: 'line',
      data: {
        labels,
        datasets: [
          {
            label: 'Total (W)',
            data: totalW,
            borderColor: '#0f172a',
            backgroundColor: grad,
            fill: true,
            borderWidth: 2.2,
            tension: 0.32,
            pointRadius: 0,
            pointHoverRadius: 5,
          },
          {
            label: 'Growatt (W)',
            data: growattW,
            borderColor: '#f59e0b',
            borderWidth: 1.7,
            tension: 0.32,
            pointRadius: 0,
            pointHoverRadius: 4,
          },
          {
            label: 'Solis (W)',
            data: solisW,
            borderColor: '#0ea5e9',
            borderWidth: 1.7,
            tension: 0.32,
            pointRadius: 0,
            pointHoverRadius: 4,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            ...lightTooltip,
            callbacks: {
              label: (item) => ` ${item.dataset.label}: ${fmtInt(item.parsed.y)} W`,
            },
          },
        },
        scales: {
          x: {
            grid: { display: false },
            border: { display: false },
            ticks: { color: '#64748b', maxTicksLimit: 10, font: { size: 11 } },
          },
          y: {
            beginAtZero: true,
            border: { display: false },
            grid: { color: '#f1f5f9' },
            ticks: {
              color: '#64748b',
              font: { size: 11 },
              callback: (v) => (v >= 1000 ? `${(v / 1000).toFixed(1)} kW` : `${v} W`),
            },
          },
        },
      },
    });
  }

  function fmtForecastDayLabel(dateIso, isToday) {
    if (isToday) return 'Hoy';
    const [y, m, d] = dateIso.split('-').map(Number);
    const dt = new Date(Date.UTC(y, m - 1, d, 12));
    const wd = dt.toLocaleDateString('es-MX', { weekday: 'short', timeZone: 'UTC' }).replace('.', '');
    return `${wd} ${d}`;
  }

  function renderSolarForecast(forecast, cfg) {
    const grid = $('forecast-7d-grid');
    const pill = $('soiling-status-pill');
    const banner = $('soiling-alert-banner');
    const subEl = $('forecast-7d-subtitle');
    if (subEl) {
      const cfeAct = cfg?.cfe_tarifa_actual || {};
      const tLbl = cfeAct.temporada_label || '1CNO';
      const rate7d = Number(cfeAct.tarifa_efectiva_kwh || cfeAct.precio_excedente_con_iva || cfg?.tarifa_mxn_kwh || 0);
      subEl.textContent = `Horas Sol Pico (HSP), generación esperada y ahorro real con Tarifa CFE 1CNO (${tLbl} · ~$${fmtNum(rate7d, 2)}/kWh c/IVA).`;
    }
    if (!forecast) {
      if (grid) grid.innerHTML = '';
      return;
    }

    const soiling = forecast.soiling || {};
    if (banner) {
      if (soiling.alerta) {
        banner.classList.remove('hidden');
        banner.innerHTML = `<span>⚠️ <strong>${escapeHtml(soiling.mensaje)}</strong> — últimos ${soiling.valid_days} días: ${fmtNum(soiling.real_7d_kwh, 1)} kWh reales vs ${fmtNum(soiling.est_7d_kwh, 1)} kWh esperados (-${fmtNum(soiling.drop_pct, 1)}%).</span>`;
      } else {
        banner.classList.add('hidden');
        banner.innerHTML = '';
      }
    }

    if (pill) {
      pill.className = `badge-soft num ${soiling.alerta ? 'amber' : 'emerald'}`;
      pill.textContent = soiling.valid_days >= 3
        ? `7d: ${fmtNum(soiling.ratio_pct, 1)}% vs modelo (${fmtNum(soiling.real_7d_kwh, 1)} / ${fmtNum(soiling.est_7d_kwh, 1)} kWh)`
        : (soiling.mensaje || 'Calibración activa');
    }

    if (grid) {
      const days = forecast.daily_7d || [];
      grid.innerHTML = days.map((d) => `
        <div class="forecast-day-card ${d.es_hoy ? 'today' : ''}">
          <div class="forecast-day-name">${escapeHtml(fmtForecastDayLabel(d.fecha, d.es_hoy))}</div>
          <div class="forecast-day-icon" title="${escapeHtml(d.descripcion)}">${escapeHtml(d.emoji || '☀️')}</div>
          <div class="forecast-day-kwh num">${fmtNum(d.estimated_kwh, 1)} kWh</div>
          <div class="forecast-day-meta num">${fmtNum(d.hsp, 1)} HSP · ${Math.round(d.temp_max)}°C</div>
          <div class="forecast-day-meta num">UV ${fmtNum(d.uv_max, 1)} (${escapeHtml(d.uv_nivel_max)})</div>
          <div class="forecast-day-money num">${fmtMoney(d.ahorro_est_mxn)}</div>
        </div>
      `).join('');
    }
  }

  function renderInverterHealth(health) {
    if (!health) return;
    const grid = health.red_cfe || {};
    const g = health.growatt || null;
    const s = health.solis || null;
    const odo = health.odometro_total || {};
    const pill = $('health-simple-pill');
    const warn = $('grid-voltage-warning');

    const gOnline = g ? Boolean(g.online) : false;
    const sOnline = s ? Boolean(s.online) : false;
    const gTemp = g?.temp_c ? Number(g.temp_c) : null;
    const sTemp = s?.temp_c ? Number(s.temp_c) : null;
    const hasAlarm = Boolean(g?.alarma_texto || s?.alarma_texto);
    const highTemp = (gTemp && gTemp >= 68) || (sTemp && sTemp >= 68);
    const gridIssue = grid.estado === 'critico' || grid.estado === 'alto' || grid.estado === 'bajo';

    if (pill) {
      if (!g && !s) {
        pill.className = 'badge-soft slate';
        pill.textContent = 'Esperando lecturas...';
      } else if (hasAlarm || highTemp || grid.estado === 'critico') {
        pill.className = 'badge-soft amber';
        pill.textContent = grid.estado === 'critico' ? '⚠️ Voltaje CFE muy alto' : '⚠️ Revisar aviso';
      } else if (gridIssue) {
        pill.className = 'badge-soft amber';
        pill.textContent = `⚡ Red CFE alta (${fmtNum(grid.voltaje_v, 1)} V)`;
      } else if (!gOnline || !sOnline) {
        pill.className = 'badge-soft amber';
        pill.textContent = '⚠️ 1 inversor desconectado';
      } else {
        pill.className = 'badge-soft emerald';
        pill.textContent = '✓ Todo operando bien';
      }
    }

    if (warn) {
      if (gridIssue) {
        warn.classList.remove('hidden');
        warn.innerHTML = `<span>⚡ <strong>${escapeHtml(grid.aviso)}</strong> — ${grid.estado === 'critico' ? 'Muy cerca del límite donde se protegen y apagan los inversores (~264 V).' : 'El voltaje de la calle está un poco arriba de lo normal (ideal 220–245 V).'}</span>`;
      } else {
        warn.classList.add('hidden');
        warn.innerHTML = '';
      }
    }

    const simpleEl = $('health-simple-strip');
    if (simpleEl) {
      const invVal = (g && s)
        ? (gOnline && sOnline ? '✓ Ambos bien' : (!gOnline && !sOnline ? 'Offline' : '1 desconectado'))
        : 'Sin datos';
      const invSub = (gTemp || sTemp)
        ? `Temp: Growatt ${gTemp ? fmtNum(gTemp, 0) : '--'}°C · Solis ${sTemp ? fmtNum(sTemp, 0) : '--'}°C`
        : 'Sin lecturas de temperatura';

      const gridVal = grid.voltaje_v ? `${fmtNum(grid.voltaje_v, 1)} V` : '-- V';
      const gridSub = grid.estado === 'normal'
        ? `Estable · ${fmtNum(grid.frecuencia_hz || 60, 1)} Hz`
        : (grid.estado === 'alto' ? 'Algo elevado · vigilar' : (grid.estado === 'critico' ? 'Muy alto · riesgo corte' : (grid.aviso || '--')));

      simpleEl.innerHTML = `
        <div class="odometer-item">
          <div class="odometer-lbl">Estado de Equipos</div>
          <div class="odometer-val num">${escapeHtml(invVal)}</div>
          <div class="odometer-sub num">${escapeHtml(invSub)}</div>
        </div>
        <div class="odometer-item">
          <div class="odometer-lbl">Voltaje de Calle (CFE)</div>
          <div class="odometer-val num">${escapeHtml(gridVal)}</div>
          <div class="odometer-sub num">${escapeHtml(gridSub)}</div>
        </div>
        <div class="odometer-item">
          <div class="odometer-lbl">Ahorro de por Vida</div>
          <div class="odometer-val num" style="color:var(--emerald-deep)">${fmtMoney(odo.ahorro_vida_mxn || 0)}</div>
          <div class="odometer-sub num">${fmtNum(odo.total_mwh || 0, 2)} MWh · Tarifa 1CNO (~$${fmtNum(odo.tarifa_efectiva_vida_kwh || 0, 2)}/kWh)</div>
        </div>
        <div class="odometer-item">
          <div class="odometer-lbl">CO₂ Evitado Total</div>
          <div class="odometer-val num">${fmtNum(odo.co2_vida_ton || 0, 2)} ton</div>
          <div class="odometer-sub num">Solis ${fmtInt(odo.solis_kwh || 0)} + Growatt ${fmtInt(odo.growatt_kwh || 0)} kWh</div>
        </div>
      `;
    }

    const renderInvBox = (key, diag, modelId, badgeId, bodyId, alarmId) => {
      const bodyEl = $(bodyId);
      const badgeEl = $(badgeId);
      const modelEl = $(modelId);
      const alarmEl = $(alarmId);
      if (!bodyEl) return;

      if (!diag) {
        if (modelEl) modelEl.textContent = 'Esperando próximo ciclo (5 min)';
        if (badgeEl) { badgeEl.className = 'badge-soft slate'; badgeEl.textContent = 'Sin datos'; }
        bodyEl.innerHTML = '';
        if (alarmEl) alarmEl.classList.add('hidden');
        return;
      }

      if (modelEl) {
        const fw = diag.firmware ? ` · FW ${diag.firmware}` : '';
        modelEl.textContent = `${diag.modelo || key.toUpperCase()}${fw} · Act. ${diag.actualizado_local || ''}`;
      }
      if (badgeEl) {
        badgeEl.className = `badge-soft ${diag.online ? 'emerald' : 'amber'}`;
        badgeEl.textContent = diag.estado_texto || (diag.online ? 'En línea' : 'Offline');
      }

      const metrics = [
        { lbl: 'Red CFE (AC)', val: diag.vac ? `${fmtNum(diag.vac, 1)} V` : '--', sub: diag.iac !== null && diag.iac !== undefined ? `${fmtNum(diag.iac, 1)} A · ${fmtNum(diag.fac || 60, 2)} Hz` : '--' },
        { lbl: 'Paneles (String DC)', val: diag.vpv ? `${fmtNum(diag.vpv, 1)} V` : '--', sub: diag.ipv !== null && diag.ipv !== undefined ? `${fmtNum(diag.ipv, 1)} A · ${fmtInt(diag.ppv_w || 0)} W` : '--' },
        { lbl: 'Eficiencia DC→AC', val: diag.eficiencia_pct ? `${fmtNum(diag.eficiencia_pct, 1)}%` : '--', sub: diag.carga_pct !== null && diag.carga_pct !== undefined ? `Uso inversor: ${fmtNum(diag.carga_pct, 0)}%` : `PF ${fmtNum(diag.pf || 1, 2)}` },
        { lbl: 'Temperatura', val: diag.temp_c ? `${fmtNum(diag.temp_c, 1)} °C` : '--', sub: diag.temp_c >= 68 ? 'Alta (revisar)' : 'Normal' },
        key === 'growatt'
          ? { lbl: 'Aislamiento DC', val: diag.iso_kohm ? `${fmtInt(diag.iso_kohm)} kΩ` : '--', sub: diag.iso_kohm >= 500 ? 'Sin humedad · Bien' : 'Bajo (<500 kΩ)' }
          : { lbl: 'Mes / Año Solis', val: diag.kwh_mes !== null && diag.kwh_mes !== undefined ? `${fmtNum(diag.kwh_mes, 1)} kWh` : '--', sub: diag.kwh_anio ? `Año: ${fmtNum(diag.kwh_anio / 1000, 2)} MWh` : 'Acumulado' },
        { lbl: 'Odómetro Equipo', val: diag.kwh_total ? (diag.kwh_total >= 1000 ? `${fmtNum(diag.kwh_total / 1000, 2)} MWh` : `${fmtNum(diag.kwh_total, 1)} kWh`) : '--', sub: key === 'growatt' && diag.bus_v ? `Bus interno: ${fmtNum(diag.bus_v, 0)} V` : 'Total histórico' },
      ];

      bodyEl.innerHTML = metrics.map((m) => `
        <div class="health-metric">
          <div class="health-m-label">${escapeHtml(m.lbl)}</div>
          <div class="health-m-val num">${escapeHtml(m.val)}</div>
          <div class="health-m-sub num">${escapeHtml(m.sub)}</div>
        </div>
      `).join('');

      if (alarmEl) {
        const rec = diag.alarmas_recientes || [];
        if (diag.alarma_texto) {
          alarmEl.classList.remove('hidden');
          alarmEl.innerHTML = `⚠️ <strong>Aviso activo:</strong> ${escapeHtml(diag.alarma_texto)}`;
        } else if (rec.length > 0) {
          const last = rec[0];
          alarmEl.classList.remove('hidden');
          alarmEl.innerHTML = `📋 <strong>Último aviso pasado:</strong> ${escapeHtml(last.msg)} (${escapeHtml(last.begin_local || '')})`;
        } else {
          alarmEl.classList.add('hidden');
        }
      }
    };

    renderInvBox('growatt', g, 'health-g-model', 'health-g-badge', 'health-growatt-body', 'health-g-alarm');
    renderInvBox('solis', s, 'health-s-model', 'health-s-badge', 'health-solis-body', 'health-s-alarm');
  }

  function renderPowerChart(series) {
    if (!window.Chart) return;
    const ctx = $('chart-power').getContext('2d');

    const granMap = {
      '5min': 'Cada 5 min',
      hourly_avg: 'Promedio por hora',
      daily_peak: 'Pico diario',
    };
    $('power-granularity-badge').textContent = granMap[series?.granularity] || 'Serie';

    const labels = series?.labels || [];
    const totalW = series?.total_w || [];
    const growattW = series?.growatt_w || [];
    const solisW = series?.solis_w || [];

    const grad = ctx.createLinearGradient(0, 0, 0, 290);
    grad.addColorStop(0, 'rgba(245, 158, 11, 0.22)');
    grad.addColorStop(1, 'rgba(245, 158, 11, 0.0)');

    if (state.charts.power) {
      state.charts.power.destroy();
    }

    state.charts.power = new Chart(ctx, {
      type: 'line',
      data: {
        labels,
        datasets: [
          {
            label: 'Total (W)',
            data: totalW,
            borderColor: '#0f172a',
            backgroundColor: grad,
            fill: true,
            borderWidth: 2.2,
            tension: 0.32,
            pointRadius: 0,
            pointHoverRadius: 5,
          },
          {
            label: 'Growatt (W)',
            data: growattW,
            borderColor: '#f59e0b',
            borderWidth: 1.8,
            tension: 0.32,
            pointRadius: 0,
            pointHoverRadius: 4,
          },
          {
            label: 'Solis (W)',
            data: solisW,
            borderColor: '#0ea5e9',
            borderWidth: 1.8,
            tension: 0.32,
            pointRadius: 0,
            pointHoverRadius: 4,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            ...lightTooltip,
            callbacks: {
              label: (item) => ` ${item.dataset.label}: ${fmtInt(item.parsed.y)} W`,
            },
          },
        },
        scales: {
          x: {
            grid: { display: false },
            border: { display: false },
            ticks: {
              color: '#64748b',
              maxTicksLimit: 10,
              font: { size: 11 },
            },
          },
          y: {
            beginAtZero: true,
            border: { display: false },
            grid: { color: '#f1f5f9' },
            ticks: {
              color: '#64748b',
              font: { size: 11 },
              callback: (v) => (v >= 1000 ? `${(v / 1000).toFixed(1)} kW` : `${v} W`),
            },
          },
        },
      },
    });
  }

  function renderEnergyChart(data) {
    if (!window.Chart) return;
    const ctx = $('chart-energy').getContext('2d');
    const isMonthly = state.energyMode === 'monthly';

    $('energy-mode-daily').classList.toggle('active', !isMonthly);
    $('energy-mode-monthly').classList.toggle('active', isMonthly);
    const showingLast7 = !isMonthly && (data.range?.days === 1) && ((data.chart_daily || []).length > 1);
    $('energy-subtitle').textContent = isMonthly
      ? 'Acumulado mensual completo por inversor (kWh)'
      : (showingLast7 ? 'Últimos 7 días por inversor (kWh)' : 'Producción diaria en el rango seleccionado (kWh)');

    const rows = isMonthly
      ? [...(data.monthly || [])]
      : [...(data.chart_daily || data.daily || [])];

    const labels = rows.map((r) => (isMonthly ? r.mes : r.dia.slice(5)));
    const gData = rows.map((r) => Number(r.growatt_kwh || 0));
    const sData = rows.map((r) => Number(r.solis_kwh || 0));

    if (state.charts.energy) {
      state.charts.energy.destroy();
    }

    state.charts.energy = new Chart(ctx, {
      type: 'bar',
      data: {
        labels,
        datasets: [
          {
            label: 'Growatt (kWh)',
            data: gData,
            backgroundColor: '#f59e0b',
            borderRadius: 5,
            stack: 'solar',
          },
          {
            label: 'Solis (kWh)',
            data: sData,
            backgroundColor: '#0ea5e9',
            borderRadius: 5,
            stack: 'solar',
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: {
            position: 'top',
            align: 'end',
            labels: {
              usePointStyle: true,
              pointStyle: 'circle',
              color: '#475569',
              font: { size: 12, weight: '600' },
            },
          },
          tooltip: {
            ...lightTooltip,
            footerColor: '#0f172a',
            footerMarginTop: 8,
            footerFont: { size: 12.5, weight: '700' },
            callbacks: {
              label: (item) => ` ${item.dataset.label}: ${fmtNum(item.parsed.y, 2)} kWh`,
              footer: (items) => {
                if (!items || !items.length) return '';
                const idx = items[0].dataIndex;
                const row = rows[idx] || {};
                const total = items.reduce((acc, it) => acc + Number(it.parsed?.y || 0), 0);
                const lines = [`Total: ${fmtNum(total, 2)} kWh`];
                const tarifa = Number(state.config?.tarifa_mxn || 0);
                const ahorro = row.ahorro_mxn != null
                  ? Number(row.ahorro_mxn)
                  : (tarifa > 0 ? total * tarifa : null);
                if (ahorro != null) {
                  const extra = isMonthly && row.dias ? ` (${row.dias} días)` : '';
                  lines.push(`Ahorro: ${fmtMoney(ahorro)}${extra}`);
                }
                return lines;
              },
            },
          },
        },
        scales: {
          x: {
            stacked: true,
            grid: { display: false },
            border: { display: false },
            ticks: { color: '#64748b', font: { size: 11 } },
          },
          y: {
            stacked: true,
            beginAtZero: true,
            border: { display: false },
            grid: { color: '#f1f5f9' },
            ticks: {
              color: '#64748b',
              font: { size: 11 },
              callback: (v) => `${v} kWh`,
            },
          },
        },
      },
    });
  }

  function renderShareAndRecords(data) {
    const sum = data.summary || {};
    const live = data.live || {};
    const range = data.range || {};

    // Donut share
    const gKwh = Number(sum.growatt_kwh || 0);
    const sKwh = Number(sum.solis_kwh || 0);
    const gPct = Number(sum.growatt_pct || 0);
    const sPct = Number(sum.solis_pct || 0);

    $('share-center-kwh').textContent = `${fmtNum(sum.total_kwh, 1)} kWh`;
    $('share-g-pct').textContent = `(${fmtNum(gPct, 1)}%)`;
    $('share-s-pct').textContent = `(${fmtNum(sPct, 1)}%)`;
    $('share-g-kwh').textContent = `${fmtNum(gKwh, 2)} kWh`;
    $('share-s-kwh').textContent = `${fmtNum(sKwh, 2)} kWh`;
    $('share-bar-g').style.width = `${Math.min(100, gPct)}%`;
    $('share-bar-s').style.width = `${Math.min(100, sPct)}%`;

    if (window.Chart) {
      const ctx = $('chart-share').getContext('2d');
      if (state.charts.share) {
        state.charts.share.destroy();
      }
      state.charts.share = new Chart(ctx, {
        type: 'doughnut',
        data: {
          labels: ['Growatt', 'Solis'],
          datasets: [
            {
              data: gKwh + sKwh > 0 ? [gKwh, sKwh] : [1, 1],
              backgroundColor: gKwh + sKwh > 0 ? ['#f59e0b', '#0ea5e9'] : ['#e2e8f0', '#cbd5e1'],
              borderWidth: 0,
              hoverOffset: 4,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          cutout: '73%',
          plugins: {
            legend: { display: false },
            tooltip: {
              ...lightTooltip,
              callbacks: {
                label: (item) => ` ${item.label}: ${fmtNum(item.parsed, 2)} kWh`,
              },
            },
          },
        },
      });
    }

    // 2x2 Visual Records (strictly range-scoped + total DB)
    if (sum.mejor_dia) {
      $('rec-best-day-kwh').textContent = `${fmtNum(sum.mejor_dia.total_kwh, 2)} kWh`;
      $('rec-best-day-date').textContent = sum.mejor_dia.dia;
    } else {
      $('rec-best-day-kwh').textContent = '-- kWh';
      $('rec-best-day-date').textContent = 'Sin datos';
    }

    if (sum.peor_dia) {
      $('rec-worst-day-kwh').textContent = `${fmtNum(sum.peor_dia.total_kwh, 2)} kWh`;
      $('rec-worst-day-date').textContent = sum.peor_dia.dia;
    } else {
      $('rec-worst-day-kwh').textContent = '-- kWh';
      $('rec-worst-day-date').textContent = 'Sin datos';
    }

    if (sum.pico_rango) {
      $('rec-peak-w').textContent = `${fmtInt(sum.pico_rango.total_w)} W`;
      $('rec-peak-detail').textContent = `${sum.pico_rango.momento} (G: ${fmtInt(sum.pico_rango.growatt_w)} / S: ${fmtInt(sum.pico_rango.solis_w)})`;
    } else {
      $('rec-peak-w').textContent = '-- W';
      $('rec-peak-detail').textContent = '--';
    }

    $('rec-db-rows').textContent = fmtInt(range.total_db_rows || 0);
    $('rec-db-range').textContent = range.min_date && range.max_date
      ? `${range.min_date} a ${range.max_date} · ${fmtNum(sum.all_time_kwh, 0)} kWh total`
      : 'Sin rango';
  }

  // ==================== HISTORY & CSV ====================
  function renderHistoryTable(dailyRows) {
    const tbody = $('daily-tbody');
    const empty = $('daily-empty');
    if (!dailyRows || dailyRows.length === 0) {
      tbody.innerHTML = '';
      empty.classList.remove('hidden');
      return;
    }
    empty.classList.add('hidden');
    tbody.innerHTML = [...dailyRows].reverse()
      .map(
        (r) => `
      <tr>
        <td><strong>${escapeHtml(r.dia)}</strong></td>
        <td class="right num"><strong>${fmtNum(r.total_kwh, 2)}</strong></td>
        <td class="right num">${fmtNum(r.growatt_kwh, 2)}</td>
        <td class="right num">${fmtNum(r.solis_kwh, 2)}</td>
        <td class="right num">${fmtInt(r.pico_w)} W</td>
        <td class="num">${escapeHtml(r.inicio_sol || '--:--')} – ${escapeHtml(r.fin_sol || '--:--')}</td>
        <td class="right num"><span class="badge-soft emerald">${fmtMoney(r.ahorro_mxn)}</span></td>
        <td class="right num">${fmtInt(r.muestras)}</td>
      </tr>
    `
      )
      .join('');
  }

  function updateExportLinks(start, end) {
    const q = new URLSearchParams({ start, end });
    $('btn-export-daily').href = `/api/solar/export?mode=daily&${q.toString()}`;
    $('btn-export-raw').href = `/api/solar/export?mode=raw&${q.toString()}`;
  }

  // ==================== ADMIN USERS ====================
  async function loadAdminUsers() {
    try {
      const data = await api('/api/users');
      const users = data.users || [];
      const tbody = $('users-tbody');
      tbody.innerHTML = users
        .map((u) => {
          const isSelf = u.id === state.user?.id;
          const roleBadge = u.role === 'admin'
            ? '<span class="badge-soft amber">Admin</span>'
            : '<span class="badge-soft slate">Familiar</span>';
          const lastLogin = u.ultimo_acceso ? escapeHtml(u.ultimo_acceso.slice(0, 16).replace('T', ' ')) : 'Nunca';
          return `
            <tr>
              <td><strong>@${escapeHtml(u.username)}</strong></td>
              <td>${escapeHtml(u.nombre)}</td>
              <td>${roleBadge}</td>
              <td class="num">${lastLogin}</td>
              <td class="right">
                <button class="btn btn-outline btn-sm btn-reset-user" data-id="${u.id}" data-name="${escapeHtml(u.nombre || u.username)}" type="button">Clave</button>
                ${isSelf ? '' : `<button class="btn btn-danger-soft btn-sm btn-del-user" data-id="${u.id}" data-name="${escapeHtml(u.username)}" type="button">Eliminar</button>`}
              </td>
            </tr>
          `;
        })
        .join('');
    } catch (err) {
      console.error('Error cargando usuarios:', err);
    }
  }

  // ==================== AUTO REFRESH ====================
  function startAutoRefresh() {
    stopAutoRefresh();
    if (!$('auto-refresh-toggle').checked) return;
    state.autoRefreshTimer = setInterval(() => {
      if (state.user && !document.hidden) {
        loadDashboard();
      }
    }, 60000);
  }

  function stopAutoRefresh() {
    if (state.autoRefreshTimer) {
      clearInterval(state.autoRefreshTimer);
      state.autoRefreshTimer = null;
    }
  }

  // ==================== EVENTS & INIT ====================
  function bindEvents() {
    // Password eye toggle
    $('toggle-password').addEventListener('click', () => {
      const input = $('login-password');
      input.type = input.type === 'password' ? 'text' : 'password';
    });

    // Login form
    $('login-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      showAlert($('login-error'), '');
      const btn = $('login-submit');
      btn.disabled = true;
      btn.textContent = 'Entrando...';

      try {
        await api('/api/login', {
          method: 'POST',
          body: JSON.stringify({
            username: $('login-username').value.trim(),
            password: $('login-password').value,
          }),
        });
        await bootstrapAuthenticatedApp();
      } catch (err) {
        showAlert($('login-error'), err.message, true);
      } finally {
        btn.disabled = false;
        btn.textContent = 'Entrar al Monitor';
      }
    });

    // Logout
    $('btn-logout').addEventListener('click', async () => {
      await api('/api/logout', { method: 'POST' }).catch(() => {});
      state.user = null;
      showLoginView();
    });

    // Tabs
    document.querySelectorAll('.nav-tab').forEach((btn) => {
      btn.addEventListener('click', () => switchTab(btn.dataset.tab));
    });

    // Presets
    document.querySelectorAll('.preset-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        setActivePreset(btn.dataset.range);
        loadDashboard();
      });
    });

    // Custom range
    $('btn-apply-range').addEventListener('click', () => {
      const start = $('date-start').value;
      const end = $('date-end').value;
      if (!start || !end) return;
      state.rangePreset = 'custom';
      document.querySelectorAll('.preset-btn').forEach((b) => b.classList.remove('active'));
      state.startDate = start;
      state.endDate = end;
      loadDashboard();
    });

    // Manual & auto refresh
    $('btn-refresh').addEventListener('click', () => loadDashboard());
    $('auto-refresh-toggle').addEventListener('change', () => {
      if ($('auto-refresh-toggle').checked) {
        startAutoRefresh();
      } else {
        stopAutoRefresh();
      }
    });

    // Daily/Monthly energy toggle
    $('energy-mode-daily').addEventListener('click', () => {
      state.energyMode = 'daily';
      if (state.dashboard) renderEnergyChart(state.dashboard);
    });
    $('energy-mode-monthly').addEventListener('click', () => {
      state.energyMode = 'monthly';
      if (state.dashboard) renderEnergyChart(state.dashboard);
    });

    // Today curve toggle (Real vs Teorico / Detalle 5 min)
    if ($('today-mode-compare')) {
      $('today-mode-compare').addEventListener('click', () => {
        state.todayCurveMode = 'compare';
        if (state.dashboard) renderTodayPowerChart(state.dashboard);
      });
    }
    if ($('today-mode-5min')) {
      $('today-mode-5min').addEventListener('click', () => {
        state.todayCurveMode = '5min';
        if (state.dashboard) renderTodayPowerChart(state.dashboard);
      });
    }

    // Collapsible technical health details toggle
    if ($('btn-toggle-tech-health')) {
      $('btn-toggle-tech-health').addEventListener('click', () => {
        const panel = $('health-tech-details');
        const btn = $('btn-toggle-tech-health');
        if (!panel || !btn) return;
        const isHidden = panel.classList.toggle('hidden');
        btn.setAttribute('aria-expanded', isHidden ? 'false' : 'true');
        btn.textContent = isHidden ? 'Ver detalles técnicos ▾' : 'Ocultar detalles técnicos ▴';
      });
    }

    // Change own password
    $('form-my-password').addEventListener('submit', async (e) => {
      e.preventDefault();
      const msgEl = $('my-pass-msg');
      showAlert(msgEl, '');
      try {
        await api('/api/me/password', {
          method: 'POST',
          body: JSON.stringify({
            current_password: $('my-curr-pass').value,
            new_password: $('my-new-pass').value,
          }),
        });
        $('form-my-password').reset();
        showAlert(msgEl, 'Contraseña actualizada correctamente.');
      } catch (err) {
        showAlert(msgEl, err.message, true);
      }
    });

    // Admin settings
    $('form-settings').addEventListener('submit', async (e) => {
      e.preventDefault();
      const msgEl = $('settings-msg');
      showAlert(msgEl, '');
      try {
        const res = await api('/api/settings', {
          method: 'PUT',
          body: JSON.stringify({
            tarifa_mxn_kwh: parseFloat($('set-tarifa').value),
            meta_verano_kwh: parseFloat($('set-meta-verano').value),
            meta_invierno_kwh: parseFloat($('set-meta-invierno').value),
            meta_auto_clima: $('set-meta-auto').checked,
          }),
        });
        state.config = { ...(state.config || {}), ...res };
        populateSettingsForm(state.config);
        showAlert(msgEl, 'Configuración guardada y aplicada.');
        loadDashboard();
      } catch (err) {
        showAlert(msgEl, err.message, true);
      }
    });

    // Admin manual CFE 1CNO sync
    if ($('btn-sync-cfe-now')) {
      $('btn-sync-cfe-now').addEventListener('click', async () => {
        const btn = $('btn-sync-cfe-now');
        const msgEl = $('settings-msg');
        btn.disabled = true;
        btn.textContent = 'Sincronizando...';
        try {
          const res = await api('/api/cfe/sync', { method: 'POST' });
          if (res.ok) {
            showAlert(msgEl, 'Tarifa CFE 1CNO sincronizada desde el portal oficial.');
          } else {
            showAlert(msgEl, 'Portal CFE sin respuesta; se mantiene el último registro guardado.', true);
          }
          await loadDashboard();
        } catch (err) {
          showAlert(msgEl, err.message, true);
        } finally {
          btn.disabled = false;
          btn.textContent = '↻ Sincronizar tarifa CFE';
        }
      });
    }

    // Admin create user
    $('form-create-user').addEventListener('submit', async (e) => {
      e.preventDefault();
      const msgEl = $('create-user-msg');
      showAlert(msgEl, '');
      try {
        await api('/api/users', {
          method: 'POST',
          body: JSON.stringify({
            username: $('new-user-username').value.trim(),
            nombre: $('new-user-nombre').value.trim(),
            password: $('new-user-pass').value,
            role: $('new-user-role').value,
          }),
        });
        $('form-create-user').reset();
        showAlert(msgEl, 'Usuario familiar creado correctamente.');
        loadAdminUsers();
      } catch (err) {
        showAlert(msgEl, err.message, true);
      }
    });

    // Admin table delegated actions
    $('users-tbody').addEventListener('click', async (e) => {
      const resetBtn = e.target.closest('.btn-reset-user');
      if (resetBtn) {
        $('reset-user-id').value = resetBtn.dataset.id;
        $('modal-reset-title').textContent = `Nueva contraseña para ${resetBtn.dataset.name}`;
        $('reset-new-pass').value = '';
        showAlert($('reset-pass-msg'), '');
        $('modal-reset-pass').classList.remove('hidden');
        return;
      }

      const delBtn = e.target.closest('.btn-del-user');
      if (delBtn) {
        if (!window.confirm(`¿Eliminar el acceso de @${delBtn.dataset.name}?`)) return;
        try {
          await api(`/api/users/${delBtn.dataset.id}`, { method: 'DELETE' });
          loadAdminUsers();
        } catch (err) {
          alert(err.message);
        }
      }
    });

    // AC quantity steppers (1T, 1.5T, 2T)
    document.querySelectorAll('.ac-step-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const size = btn.dataset.acSize;
        const delta = parseInt(btn.dataset.acDelta || '0', 10);
        if (!size || !delta) return;
        const curVal = Number(state.acSelection[size] || 0);
        state.acSelection[size] = Math.max(0, Math.min(6, curVal + delta));
        saveAcSelection();
        renderAcEstimator(state.dashboard?.ac_estimator, state.weather);
      });
    });

    // Reset password modal
    $('modal-reset-cancel').addEventListener('click', () => {
      $('modal-reset-pass').classList.add('hidden');
    });

    $('form-reset-pass').addEventListener('submit', async (e) => {
      e.preventDefault();
      const msgEl = $('reset-pass-msg');
      showAlert(msgEl, '');
      const uid = $('reset-user-id').value;
      try {
        await api(`/api/users/${uid}/password`, {
          method: 'PUT',
          body: JSON.stringify({ new_password: $('reset-new-pass').value }),
        });
        $('modal-reset-pass').classList.add('hidden');
        showAlert($('create-user-msg'), 'Contraseña de usuario actualizada.');
      } catch (err) {
        showAlert(msgEl, err.message, true);
      }
    });
  }

  async function bootstrapAuthenticatedApp() {
    const me = await api('/api/me');
    state.user = me.user;
    state.config = me.config;
    state.weather = me.weather;
    state.todayLocal = me.today_local || null;

    showAppView();
    applyUserToUI();
    renderWeather(me.weather);
    setActivePreset('7d');
    await loadDashboard();
    startAutoRefresh();
  }

  async function init() {
    bindEvents();
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }
    try {
      await bootstrapAuthenticatedApp();
    } catch {
      showLoginView();
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
