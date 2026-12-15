let fleetSnapshot = {hosts: [], groups: {}};
let fleetHost = null;
let fleetChart = null;
let fleetPending = false;
let fleetHistoryVersion = 0;

const fleetText = (id, text) => { document.getElementById(id).textContent = text; };
const displayPercent = value => value == null ? '—' : value.toFixed(1) + '%';
const displayFleetStatus = {online: '在线', offline: '失联', pending: '待上报'};

function fleetCell(row, content) {
    const cell = row.insertCell();
    if (content instanceof Node) cell.append(content);
    else cell.textContent = content;
    return cell;
}

function updateFleetGroups() {
    const menu = document.getElementById('fleetGroup');
    const names = Object.keys(fleetSnapshot.groups).sort();
    if (JSON.stringify([...menu.options].slice(1).map(option => option.value)) === JSON.stringify(names)) return;
    const selected = menu.value;
    menu.replaceChildren(new Option('全部业务组', ''));
    for (const name of names) {
        menu.add(new Option(name, name));
    }
    menu.value = Object.hasOwn(fleetSnapshot.groups, selected) ? selected : '';
}

function fleetSelection() {
    const term = document.getElementById('fleetSearch').value.trim().toLowerCase();
    const group = document.getElementById('fleetGroup').value;
    const status = document.getElementById('fleetStatus').value;
    return fleetSnapshot.hosts.filter(host =>
        (!group || host.group === group)
        && (!status || host.status === status)
        && (!term || [host.id, host.name, host.group].some(value => value.toLowerCase().includes(term)))
    );
}

function renderFleet() {
    const hosts = fleetSelection();
    if (!hosts.some(host => host.id === fleetHost)) fleetHost = hosts[0]?.id ?? null;
    const body = document.getElementById('fleetRows');
    const focusedDevice = body.contains(document.activeElement) ? document.activeElement.dataset.deviceId : null;
    body.replaceChildren();
    let focusTarget;
    for (const host of hosts) {
        const row = body.insertRow();
        row.classList.toggle('selected', host.id === fleetHost);
        const details = document.createElement('button');
        details.className = 'fleet-link';
        details.type = 'button';
        details.textContent = host.name;
        details.dataset.deviceId = host.id;
        if (host.id === focusedDevice) focusTarget = details;
        details.setAttribute('aria-pressed', String(host.id === fleetHost));
        details.onclick = () => { fleetHost = host.id; renderFleet(); refreshFleetHistory(); };
        const hostCell = fleetCell(row, details);
        const deviceID = document.createElement('span');
        deviceID.className = 'fleet-id';
        deviceID.textContent = host.id;
        hostCell.append(deviceID);
        fleetCell(row, host.group);
        const badge = document.createElement('span');
        badge.className = 'fleet-status ' + host.status;
        badge.textContent = displayFleetStatus[host.status];
        fleetCell(row, badge);
        fleetCell(row, displayPercent(host.sample.cpu_util)).className = 'metric-num';
        fleetCell(row, displayPercent(host.sample.mem_util)).className = 'metric-num';
        fleetCell(row, host.age_sec == null ? '—' : `${Math.floor(host.age_sec)} 秒前`);
    }
    focusTarget?.focus({preventScroll: true});
    if (!hosts.length) {
        const empty = fleetCell(body.insertRow(), fleetSnapshot.hosts.length
            ? '没有匹配的设备' : '尚未配置设备。完成 Categraf 心跳配置后，设备会显示在这里。');
        empty.colSpan = 6;
        empty.className = 'fleet-empty';
    }
    const selected = hosts.find(host => host.id === fleetHost);
    document.getElementById('fleetDetail').hidden = !selected;
    if (!selected) return;
    const policy = fleetSnapshot.groups[selected.group];
    fleetText('fleetDetailTitle', selected.name);
    fleetText('fleetDetailMeta', [selected.id, selected.sample.os, selected.sample.arch,
        selected.sample.cpu_num ? `${selected.sample.cpu_num} 核` : '',
        selected.sample.agent_version ? `Categraf ${selected.sample.agent_version}` : '',
    ].filter(Boolean).join(' / '));
    fleetText('fleetPolicy', [
        policy.cpu_threshold == null ? null : `CPU ≥ ${policy.cpu_threshold}%`,
        policy.memory_threshold == null ? null : `内存 ≥ ${policy.memory_threshold}%`,
        `连续 ${policy.consecutive} 次`, `失联间隔 ${policy.offline_seconds} 秒`,
    ].filter(Boolean).join(' · '));
}

function filterFleet() {
    renderFleet();
    refreshFleetHistory();
}

async function refreshFleet() {
    if (fleetPending) return;
    fleetPending = true;
    try {
        const response = await fetch(`${API_BASE}/api/fleet`);
        if (!response.ok) throw new Error('设备请求失败');
        fleetSnapshot = await response.json();
        if (currentPage !== 'fleet') return;
        fleetText('fleetTotal', fleetSnapshot.hosts.length);
        for (const status of Object.keys(displayFleetStatus)) {
            fleetText('fleet-' + status, fleetSnapshot.hosts.filter(host => host.status === status).length);
        }
        fleetText('fleetLastRefresh', '更新于 ' + new Date().toLocaleTimeString());
        updateFleetGroups();
        filterFleet();
    } catch {
        fleetText('fleetLastRefresh', '设备列表暂不可用');
    } finally {
        fleetPending = false;
    }
}

async function refreshFleetHistory() {
    const version = ++fleetHistoryVersion;
    const host = fleetHost;
    if (!host) return;
    const status = document.getElementById('fleetHistoryStatus');
    const chart = document.getElementById('fleetChartRegion');
    const minutes = document.getElementById('fleetRange').value;
    if (chart.dataset.host !== host) {
        status.textContent = '正在读取指标';
        chart.hidden = true;
    }
    try {
        const response = await fetch(`${API_BASE}/api/fleet/hosts/${encodeURIComponent(host)}/history?minutes=${minutes}`);
        if (!response.ok) throw new Error('历史请求失败');
        const {samples} = await response.json();
        if (version !== fleetHistoryVersion || currentPage !== 'fleet') return;
        chart.dataset.host = host;
        chart.hidden = !samples.length || typeof Chart === 'undefined';
        status.textContent = samples.length ? `${samples.length} 条采样` : '此时间范围还没有采样';
        if (chart.hidden) return;
        if (!fleetChart) {
            fleetChart = new Chart(document.getElementById('fleetChart'), {
                type: 'line',
                data: {labels: [], datasets: [
                    {label: 'CPU', data: [], borderColor: chartColors.cpu, pointRadius: 0, borderWidth: 2, tension: .2},
                    {label: '内存', data: [], borderColor: chartColors.mem, backgroundColor: chartColors.mem + '24',
                        fill: true, pointRadius: 0, borderWidth: 2, tension: .2},
                ]},
                options: {responsive: true, maintainAspectRatio: false, animation: false,
                    interaction: {mode: 'index', intersect: false},
                    plugins: {legend: {labels: {color: chartColors.text, usePointStyle: true}}},
                    scales: {
                        x: {ticks: {color: chartColors.text, maxRotation: 0, maxTicksLimit: 5}, grid: {display: false}},
                        y: {min: 0, suggestedMax: 10, ticks: {color: chartColors.text, maxTicksLimit: 5,
                            callback: value => value + '%'}, grid: {color: chartColors.grid}},
                    }},
            });
        }
        fleetChart.data.labels = samples.map(row => new Date(row.received_at * 1000).toLocaleTimeString());
        fleetChart.data.datasets[0].data = samples.map(row => row.cpu_util);
        fleetChart.data.datasets[1].data = samples.map(row => row.mem_util);
        fleetChart.update('none');
    } catch {
        if (version === fleetHistoryVersion) status.textContent = '历史指标暂不可用';
    }
}

function openFleetEvents() {
    if (!fleetHost) return;
    document.getElementById('filterText').value = '';
    setEventHostScope(fleetHost);
    document.getElementById('filterType').value = 'all';
    document.getElementById('filterLevel').value = 'all';
    onFilterChange();
    setAlertView('history');
    showPage('events');
}
