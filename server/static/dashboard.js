// Four pages drawn from the REST API. The ESP32 makes every health decision.
const $ = id => document.getElementById(id);
const show = (value, digits = 0) => Number.isFinite(value) ? value.toFixed(digits) : '-';
const clock = ms => new Date(ms).toLocaleTimeString('en-GB');
const get = path => fetch(path).then(response => {
  if (!response.ok) throw Error(response.status);
  return response.json();
});
const CONDITION = {HEALTHY: ['Healthy', 'good'], UNHEALTHY: ['Abnormal', 'bad']};
const GAP_MS = 180000;  // No report for 3 minutes counts as offline.
let selected = 'M04';

function ago(seconds) {
  if (seconds == null) return 'Never';
  return seconds < 60 ? `${show(seconds)} s ago` : `${show(seconds / 60)} min ago`;
}

const online = motor => motor.silent || motor.age_seconds == null ? ['Offline', ''] : ['Online', 'good'];
const condition = motor => online(motor)[1] && CONDITION[motor.verdict] || ['Unknown', ''];
const coloured = ([text, colour]) => `<span class="${colour}">${text}</span>`;

function table(headings, rows, rowClass = () => '') {
  const body = rows.map((row, i) =>
    `<tr class="${rowClass(i)}">${row.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('');
  return `<table><tr>${headings.map(text => `<th>${text}</th>`).join('')}</tr>${body}</table>`;
}

const panel = (title, content) => `<section class="panel"><h2>${title}</h2>${content}</section>`;

// lines: [{className, points: [[x, y], ...]}]. A missing y leaves a gap.
// bottom is the lowest value on the y axis.
function chart(lines, xLabel, width, ticks, digits = 0, bottom = 0) {
  const points = lines.flatMap(line => line.points).filter(point => point[1] != null);
  if (!points.length) return '<p class="empty">No readings yet</p>';
  const xs = points.map(point => point[0]);
  const left = Math.min(...xs), right = Math.max(...xs);
  const highest = Math.max(...points.map(point => point[1]));
  const range = highest - bottom;
  const top = bottom + 4 * ([0.5, 1, 2, 3, 5, 10, 20, 50, 100, 200, 500].find(step => 4 * step >= range) || range / 4);
  const x = value => 45 + (value - left) / (right - left || 1) * (width - 85);
  const y = value => 200 - (value - bottom) / (top - bottom) * 185;
  let svg = '';
  for (let i = 0; i <= 4; i++) {
    const value = bottom + (top - bottom) * i / 4;
    svg += `<line class="grid" x1="45" x2="${width - 40}" y1="${y(value)}" y2="${y(value)}"/>
      <text x="38" y="${y(value) + 3}" text-anchor="end">${show(value, digits)}</text>`;
  }
  for (let i = 0; i <= ticks; i++) {
    const value = left + (right - left) * i / ticks;
    svg += `<text x="${x(value)}" y="218" text-anchor="middle">${xLabel(value)}</text>`;
  }
  for (const line of lines) {
    let path = '', pen = 'M';
    for (const [px, py] of line.points) {
      if (py == null) { pen = 'M'; continue; }
      path += `${pen}${x(px)} ${y(py)}`;
      pen = 'L';
    }
    svg += `<path class="${line.className}" d="${path}"/>`;
  }
  return `<svg viewBox="0 0 ${width} 230">${svg}</svg>`;
}

function distanceChart(readings, width) {
  const line = (className, field) => ({className, points: readings.map(r => [r.received_ms, r[field]])});
  return '<p class="unit">Anomaly distance. Dashed line: alarm limit</p>' +
    chart([line('limit', 'threshold'), line('line', 'distance')], ms => clock(ms).slice(0, 5), width, 4, 1);
}

async function overview(motor, motors, width) {
  const readings = await get(`/motors/${selected}/recent?limit=1000`);
  const lastHour = readings.filter(r => r.received_ms > readings.at(-1).received_ms - 3600000);
  const alarm = motor.alerts.includes('THREE_UNHEALTHY') && !motor.silent;
  const alert = alarm
    ? `<div class="alert"><strong class="bad">${selected} / Abnormal</strong>
       <p>Above the limit for ${motor.unhealthy_streak} checks in a row</p>
       <p class="muted">Score ${show(motor.distance, 2)} / limit ${show(motor.threshold, 2)}</p>
       <p>Inspect the motor, its mount and its wiring.<br>
       <span class="muted">Diagnosis requires physical confirmation.</span></p>
       <a href="#diagnostics">Review diagnostics</a></div>`
    : `<div class="alert clear muted">${motor.silent ? `${selected} is offline` : 'None'}</div>`;
  return panel('Monitored assets', table(
    ['Asset', 'Condition', 'Speed (RPM)', 'Anomaly score', 'Connection', 'Last update'],
    motors.map(m => [`<button data-motor="${m.motor}">${m.motor}</button>`, coloured(condition(m)),
      m.silent ? '-' : show(m.rpm), m.silent ? '-' : show(m.distance, 2), coloured(online(m)), ago(m.age_seconds)]),
    i => motors[i].motor === selected ? 'active' : '')) +
    `<div class="split">${panel(`Condition history, ${selected}`, distanceChart(lastHour, width * 0.66))}
     ${panel('Active alert', alert)}</div>`;
}

async function diagnostics(motor, motors, width) {
  const features = await get(`/motors/${selected}/diagnostics`);
  if (!features.length) return panel('Diagnostics', '<p class="empty">No baseline for this motor</p>');
  const harmonics = features.filter(f => f.order);
  const line = (className, field) => ({className, points: harmonics.map(f => [f.order, f[field]])});
  const waiting = features.every(f => f.measured == null) ? '. Waiting for feature values from the device' : '';
  return panel('Vibration, measured vs healthy baseline',
    `<p class="unit">Amplitude (mg RMS) at each multiple of motor speed. Blue: measured. Grey: baseline${waiting}</p>` +
    chart([line('healthy', 'baseline'), line('line', 'measured')], order => `${order}×`, width, 5, 1)) +
    panel('Feature deviations', table(['Feature', 'Measured', 'Baseline', 'Deviation'],
      features.map(f => [f.name, f.measured == null ? '-' : `${show(f.measured, 2)} ${f.unit}`,
        `${show(f.baseline, 2)} ${f.unit}`,
        f.deviation == null ? '-' : `${f.deviation > 0 ? '+' : ''}${show(f.deviation, 1)} σ`])));
}

async function speed(motor, motors, width) {
  const readings = await get(`/motors/${selected}/recent?limit=1000`);
  const valid = readings.filter(r => r.rpm != null);
  const baseline = motor.baseline_rpm;
  const lowest = Math.min(baseline || Infinity, ...valid.map(r => r.rpm));
  const lines = [{className: 'line', points: readings.map(r => [r.received_ms, r.rpm])}];
  if (baseline) lines.unshift({className: 'limit', points: valid.map(r => [r.received_ms, baseline])});
  return panel('Motor speed over time',
    '<p class="unit">RPM, calculated from the current ripple (6 per turn). Dashed line: baseline speed</p>' +
    (valid.length ? chart(lines, ms => clock(ms).slice(0, 5), width, 4, 0, 100 * Math.floor(lowest / 100))
      : '<p class="empty">No readings yet</p>')) +
    panel('Recent readings', table(['Time', 'Speed (RPM)', 'Current ripple', 'From baseline', 'Valid windows'],
      valid.slice(-15).reverse().map(r => [clock(r.received_ms), show(r.rpm), `${show(r.rpm / 10, 1)} Hz`,
        baseline ? `${show(100 * (r.rpm - baseline) / baseline, 1)}%` : '-', `${r.valid_windows} of 5`])));
}

// An event is any change between one reading and the next.
function events(readings) {
  const list = [];
  readings.forEach((now, i) => {
    const before = readings[i - 1];
    const add = (text, state, ms = now.received_ms) => list.unshift([clock(ms), selected, text, coloured(state)]);
    if (before && now.received_ms - before.received_ms > GAP_MS) {
      add('Reports stopped', ['Offline', ''], before.received_ms);
      add('Connection restored', ['Online', 'good']);
    }
    if (before && now.boot !== before.boot) add('Device restarted', ['Online', 'good']);
    if (!before) add('Monitoring started', CONDITION[now.verdict] || ['Unknown', '']);
    else if (now.verdict !== before.verdict) {
      const text = {UNHEALTHY: 'Limit exceeded', HEALTHY: 'Back within limit'}[now.verdict] || 'No valid reading';
      add(text, CONDITION[now.verdict] || ['Unknown', '']);
    }
  });
  return list.slice(0, 15);
}

async function history(motor, motors, width) {
  const readings = await get(`/motors/${selected}/recent?limit=1000`);
  return panel('Anomaly score over time', distanceChart(readings, width)) +
    panel('Event log', table(['Time', 'Asset', 'Event', 'State'], events(readings)));
}

async function network(motor) {
  const [stats, readings] = await Promise.all(
    [get(`/motors/${selected}/stats`), get(`/motors/${selected}/recent?limit=20`)]);
  const gaps = readings.slice(1).map((r, i) => r.received_ms - readings[i].received_ms).sort((a, b) => a - b);
  const received = stats.valid_unique_messages;
  const measured = (value, text) => value == null || !received ? 'Not measured' : text;
  return panel('Node telemetry', table(['Metric', 'Value', 'Notes'], [
    ['Connection', coloured(online(motor)), 'Wi-Fi / MQTT'],
    ['Sampling frequency', '1000 Hz', 'Design value'],
    ['Inference location', 'ESP32', 'Local decision'],
    ['Reporting interval', gaps.length ? `${show(gaps[gaps.length >> 1] / 1000)} s` : 'Not measured', 'Median of recent reports'],
    ['Last log', ago(motor.age_seconds), 'Data freshness'],
    ['Delivery rate', measured(received, `${show(100 * received / (received + stats.lost_messages), 1)}%`),
      `${received} received, ${stats.lost_messages} missing`],
    ['Message delay', measured(stats.latency_median_ms, `${show(stats.latency_median_ms)} ms`),
      `Median, device to server. 95% within ${show(stats.latency_p95_ms)} ms`],
    ['Inference time', 'Not measured', 'Requires timing test'],
  ])) + '<a href="/export.csv">Download all readings (CSV)</a>';
}

const PAGES = {overview, diagnostics, speed, history, network};

async function draw() {
  const name = PAGES[location.hash.slice(1)] ? location.hash.slice(1) : 'overview';
  try {
    const motors = await get('/motors');
    const motor = motors.find(m => m.motor === selected) || motors[0];
    selected = motor.motor;
    const content = await PAGES[name](motor, motors, $('page').clientWidth);
    $('page').innerHTML = content;
    $('title').textContent = name[0].toUpperCase() + name.slice(1);
    $('motors').innerHTML = name === 'overview' ? `<span class="muted">Test rig / ${selected}</span>` : motors.map(m =>
      `<button data-motor="${m.motor}" class="${m.motor === selected ? 'active' : ''}">${m.motor}</button>`).join('');
    $('status').textContent = `ESP32, Wi-Fi\nLast update ${ago(motor.age_seconds)}`;
    document.querySelectorAll('nav a').forEach(a => a.classList.toggle('active', a.hash === `#${name}`));
  } catch (error) {
    console.error(error);
    $('status').textContent = 'Server not responding';
  }
}

document.addEventListener('click', event => {
  if (event.target.dataset.motor) { selected = event.target.dataset.motor; draw(); }
});
addEventListener('hashchange', draw);
addEventListener('resize', draw);
draw();
setInterval(draw, 5000);
