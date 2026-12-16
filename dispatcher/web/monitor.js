// FlyCam dispatcher · read-only observation and replay. All timestamps are server UTC.
(() => {
    'use strict';
    const $ = id => document.getElementById(id);
    const set = (id, value) => { $(id).textContent = value; };
    const track = new window.FlyTrack($('track'));
    const charts = ['A', 'B'];
    const fields = {
        altitude: ['Высота AMSL', 'м', 'alt'],
        relativeAltitude: ['Отн. высота', 'м', 'rel'],
        groundSpeed: ['Скорость', 'м/с', 'speed'],
        batteryPercent: ['Заряд АКБ', '%', 'battery'],
        mavlinkLossPercent: ['Потери MAVLink', '%', 'loss']
    };
    const FRESH_MS = 5000;
    const GAP_MS = 10000;
    const finite = Number.isFinite;
    const time = row => Date.parse(row.receivedAt);
    const iso = ms => new Date(ms).toISOString();
    const clock = date => date.slice(11, 19);
    const dateTime = date => date.slice(0, 19).replace('T',' ');
    const stamp = date => date.slice(5, 10) + ' ' + clock(date);
    const valid = (row, field) => row && !row.linkLost && finite(row[field]);
    const reading = (row, field) => valid(row, field)
        ? row[field].toFixed(1).replace('.', ',') + ' ' + fields[field][1] : '—';
    const plain = value => typeof value === 'string' ? value.slice(0, 160) : '';
    const vehicleName = id => 'Борт ' + String(id).padStart(2, '0');
    let fleet = [], bundle = null, cursor = -1, origin = null;
    const requested = Number(new URLSearchParams(location.search).get('vehicleId'));
    let vehicle = Number.isInteger(requested) && requested >= 1 && requested <= 255 ? requested : null;
    let period = null, frozen = false, serverOK = false, lastError = '', epoch = 0;
    let active, timer, denied = false, lastMarkerState;
    const now = () => origin ? origin.utc + performance.now() - origin.tick : Date.now();
    const age = row => now() - time(row);
    const fresh = row => row && age(row) >= 0 && age(row) < FRESH_MS && !row.linkLost;
    const current = () => fleet.find(v => v.vehicleId === vehicle);
    const rows = () => bundle?.samples || [];
    const stale = () => !!period || frozen || !serverOK || !fresh(rows().at(-1)) || !fresh(current());
    const auth = show => {
        $('login').hidden = !show;
        $('access').setAttribute('aria-expanded', String(show));
    };
    let key = sessionStorage.getItem('flycamApiKey') || '';
    $('apiKey').value = key;
    function state(id, label, color) {
        set(id, label);
        $(id).className = 'state ' + color;
    }

    function updateStatus() {
        const row = current();
        const seconds = row ? Math.floor(age(row) / 1000) : null;
        const relative = seconds == null ? '—' : seconds < 0 ? 'Проверьте часы' :
            seconds < 60 ? seconds + ' с назад' : seconds < 3600 ? Math.floor(seconds/60) + ' мин назад' :
            seconds < 86400 ? Math.floor(seconds/3600) + ' ч назад' : Math.floor(seconds/86400) + ' дн. назад';
        set('age', relative);
        $('age').title = row ? 'Пакет станции: ' + row.receivedAt : '';
        if (denied) state('signal', 'Нет доступа', 'warning');
        else if (!serverOK) state('signal', 'Связь неизвестна', 'warning');
        else if (!row) state('signal', 'Нет данных', '');
        else if (row.linkLost) state('signal', 'Связь потеряна', 'error');
        else if (!fresh(row)) state('signal', 'Данные устарели', 'warning');
        else state('signal', 'Пакеты поступают', 'good');
        set('fleet', fleet.length ? 'Бортов: ' + fleet.length +
            (serverOK ? '  ·  Со свежими данными: ' + fleet.filter(fresh).length : '  ·  Сохранённый снимок') +
            '  ·  Связь показана на текущий момент' : 'Ожидание данных наземной станции');
        const marker = stale();
        if (marker !== lastMarkerState) {
            track.select(cursor, marker);
            lastMarkerState = marker;
        }
        const issues = [];
        if (lastError) issues.push(lastError);
        if (bundle?.truncated.length) issues.push('Показаны только последние записи: ' +
            bundle.truncated.join(', ') + '. Для полной выгрузки сузьте период.');
        if (bundle && !period && !frozen && marker && rows().length)
            issues.push('На экране последний сохранённый пакет, не текущее положение.');
        $('notice').hidden = !issues.length;
        set('notice', issues.join(' '));
    }

    function svgItem(svg, tag, attrs, text) {
        const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
        for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
        if (text != null) el.textContent = text;
        svg.append(el);
        return el;
    }
    function plot(id) {
        const svg = $('chart'+id), data = rows(), field = $('field'+id).value;
        const w = Math.max(160, svg.clientWidth);
        const left = 54, right = w-9, top = 13, base = 96;
        svg.setAttribute('viewBox', '0 0 ' + w + ' 122');
        svg.replaceChildren();
        svg.markSample = svg.onclick = null;
        const label = (x,y,t,anchor) => svgItem(svg,'text',{x,y,'text-anchor':anchor,fill:'#a5bfd2','font-size':11},t);
        const values = data.filter(r => valid(r, field)).map(r => r[field]);
        if (!values.length) {
            label(w/2,60,'Нет измерений за период','middle');
            return;
        }
        const start = time(data[0]), span = time(data.at(-1)) - start;
        const x = row => span ? left + (time(row) - start) * (right - left) / span : (left + right) / 2;
        const min = Math.min(...values), max = Math.max(...values);
        const y = v => max === min ? (top + base) / 2 : top + (max - v) * (base - top) / (max - min);
        for (const n of max === min ? [min] : [min, (min+max)/2, max]) {
            svgItem(svg, 'path', {d:'M'+left+' '+y(n)+'H'+right,stroke:'#294759'});
            label(left-7,y(n)+4,n.toFixed(1).replace('.',','),'end');
        }
        const fmt = span > 86400000 ? stamp : clock;
        label(left,115,fmt(data[0].receivedAt),'start');
        if (span) label(right,115,fmt(data.at(-1).receivedAt),'end');
        const path = [];
        data.forEach((row,i) => {
            if (!valid(row,field)) return;
            const join = valid(data[i-1],field) && time(row)-time(data[i-1]) <= GAP_MS;
            path.push((join ? 'L' : 'M') + x(row).toFixed(2)+' '+y(row[field]).toFixed(2) + (join ? '' : 'h0'));
        });
        svgItem(svg,'path',{d:path.join(''),fill:'none',stroke:id==='A'?'#58e1c5':'#c9acff',
            'stroke-width':2.2,'stroke-linecap':'round','stroke-linejoin':'round'});
        const marker = svgItem(svg,'g',{});
        svg.markSample = row => {
            marker.replaceChildren();
            if (!row) return;
            svgItem(marker,'path',{d:'M'+x(row)+' '+top+'V'+base,stroke:'#d4e1eb','stroke-dasharray':'3 3'});
            if (valid(row,field)) svgItem(marker,'circle',{cx:x(row),cy:y(row[field]),r:4,fill:'#fff'});
        };
        svg.markSample(data[cursor]);
        svg.onclick = e => {
            const target = start + (e.clientX-svg.getBoundingClientRect().left-left)*span/(right-left);
            let best = 0;
            data.forEach((row,i) => {
                if (Math.abs(time(row)-target) < Math.abs(time(data[best])-target)) best=i;
            });
            selectPoint(best);
        };
    }

    function showPoint() {
        const data = rows(), row = data[cursor];
        set('mode', row?.linkLost ? 'Нет связи' : plain(row?.flightMode) || '—');
        for (const field of Object.keys(fields)) set(fields[field][2], reading(row, field));
        const hasFix = valid(row,'latitude') && valid(row,'longitude');
        set('coords', hasFix ? row.latitude.toFixed(6) + '°, ' + row.longitude.toFixed(6) + '°' : 'Нет координат');
        $('focus').disabled = !hasFix;
        set('received', row ? row.receivedAt.replace('T',' ').replace('Z',' UTC') : '—');
        set('position', row ? (period || frozen ? 'Архив · ' : 'Пакет ') + (cursor+1) + ' / ' + data.length : 'Нет пакетов');
        $('cursor').value = String(Math.max(cursor,0));
        $('back').disabled = cursor <= 0;
        $('next').disabled = cursor >= data.length-1;
        $('live').className = !period && !frozen ? 'selected' : '';
        set('live', period || frozen ? 'В эфир' : 'В эфире');
        $('period').className = period ? 'selected' : '';
        for (const id of charts) {
            set('value'+id,reading(row,$('field'+id).value));
            $('chart'+id).markSample?.(row);
        }
        track.select(cursor, stale());
    }

    function selectPoint(index) {
        if (!rows()[index]) return;
        cursor = index;
        frozen = true;
        showPoint();
        updateStatus();
    }

    const classes = {car:'Автомобиль',person:'Человек',bus:'Автобус',truck:'Грузовик',
        motorcycle:'Мотоцикл',bicycle:'Велосипед'};
    function journal(id, items) {
        const list = $(id);
        list.replaceChildren();
        const detections = id === 'detections';
        set(detections ? 'nDetections' : 'nEvents', items.length + ' за период');
        if (!items.length) {
            const li = document.createElement('li');
            li.className = 'empty';
            li.textContent = 'Нет записей за период';
            list.append(li);
        }
        for (const item of items) {
            const li = document.createElement('li'), date = document.createElement('time');
            const label = document.createElement('span'), detail = document.createElement('small');
            date.textContent = stamp(item.receivedAt);
            date.title = item.receivedAt;
            if (detections) {
                const object = Object.hasOwn(classes,item.objectClass) ? classes[item.objectClass] : plain(item.objectClass);
                label.textContent = object + ' · ' + (100*item.confidence).toFixed(1) + '%';
                detail.textContent = [plain(item.source), plain(item.modelName)].filter(Boolean).join(' · ');
            } else {
                label.textContent = plain(item.event) || plain(item.eventType) || 'Событие';
                detail.textContent = [plain(item.result),plain(item.flightMode)].filter(Boolean).join(' · ');
            }
            li.append(date,label,detail);
            list.append(li);
        }
    }

    function render(value) {
        bundle = value;
        const data = rows();
        cursor = data.length - 1;
        const summary = window.FlyExport.summary(data);
        const gaps = data.filter((r,i) => i && time(r)-time(data[i-1]) > GAP_MS).length;
        const distance = summary.metres < 1000 ? Math.round(summary.metres)+' м' : (summary.metres/1000).toFixed(2)+' км';
        set('distance',summary.valid > summary.segments ? 'По треку ≈ '+distance : 'Длина —');
        set('samples',data.length+' пак.');
        set('quality','Координаты: '+summary.valid+' из '+data.length+'  ·  Участков: '+summary.segments+
            '  ·  Пауз более 10 с: '+gaps+'  ·  Время приёма в UTC. Пропуски не соединяются.');
        set('rangeLabel',value ? stamp(value.from)+' — '+stamp(value.to)+' UTC' : '');
        $('cursor').max = String(Math.max(cursor,0));
        $('cursor').disabled = data.length < 2;
        $('exportCsv').disabled = !data.length;
        $('exportGeo').disabled = !summary.valid;
        $('saveReport').disabled = !data.length;
        for (const id of ['fit','minus','plus']) $(id).disabled = !summary.valid;
        track.render(data, cursor, stale());
        journal('events',value?.events || []);
        journal('detections',value?.detections || []);
        const used = new Set(charts.map(id => $('field'+id)).filter(s => s.userSet).map(s => s.value));
        for (const id of charts) {
            const select = $('field'+id);
            if (data.length && !select.userSet) {
                const candidates = [id === 'A' ? 'altitude' : 'groundSpeed', ...Object.keys(fields)];
                select.value = candidates.find(f => !used.has(f) && data.some(r => valid(r,f))) ||
                    candidates.find(f => !used.has(f));
            }
            used.add(select.value);
            plot(id);
        }
        showPoint();
    }

    function populate() {
        const select = $('vehicle');
        const ids = fleet.map(r => r.vehicleId);
        if (vehicle == null) vehicle = fleet.find(fresh)?.vehicleId ?? ids[0] ?? null;
        const missing = vehicle != null && !ids.includes(vehicle);
        const signature = ids.join(',') + (missing ? ':' + vehicle : '');
        if (select.ids !== signature) {
            select.ids = signature;
            select.replaceChildren(...ids.map(n => new Option(vehicleName(n), String(n))));
            if (missing) select.append(new Option(vehicleName(vehicle) + ' · нет данных', String(vehicle)));
            else if (!ids.length) select.append(new Option('Нет бортов',''));
        }
        select.value = vehicle == null ? '' : String(vehicle);
        select.disabled = !ids.length;
    }

    async function request(path, signal) {
        const response = await fetch(path,{signal,cache:'no-store',redirect:'error',
            headers:key && path !== '/health' ? {'X-API-Key':key} : {}});
        if (!response.ok) throw Object.assign(new Error('HTTP '+response.status),{status:response.status});
        return response.json();
    }

    async function refresh() {
        const token = ++epoch;
        active?.abort();
        const controller = active = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 6000);
        const get = path => request(path, controller.signal);
        clearTimeout(timer);
        let reached = false;
        try {
            const health = await get('/health');
            if (token !== epoch) return;
            reached = health.status === 'ok';
            if (!reached) throw new Error('health');
            const result = await get('/api/v1/vehicles');
            if (token !== epoch) return;
            const serverTime = Date.parse(result.serverTime || health.timeUtc);
            origin = {utc:serverTime,tick:performance.now()};
            const previous = vehicle;
            fleet = result.vehicles;
            populate();
            if (vehicle !== previous) {
                frozen = false;
                track.reset();
                render(null);
            }
            serverOK = true;
            denied = false;
            state('server','Сервер доступен','good');
            $('server').title = (health.tls || location.protocol === 'https:' ? 'HTTPS' : 'HTTP') +
                (health.dataAtRestEncryption ? ' · Шифрование базы включено' : ' · Шифрование базы отключено');
            lastError = '';
            if (!vehicle || frozen || (period && bundle)) return;
            const {from,to} = period || {from:iso(serverTime-Number($('window').value)*60000),to:iso(serverTime)};
            const query = new URLSearchParams({vehicleId:String(vehicle),from,to});
            const [history, events, detections] = await Promise.all([
                get('/api/v1/telemetry?'+query+'&limit=5000'),
                get('/api/v1/events?'+query+'&limit=100'),
                get('/api/v1/detections?'+query+'&limit=200')
            ]);
            if (token !== epoch || frozen) return;
            const truncated = [];
            if (history.truncated) truncated.push('телеметрия ('+history.limit+')');
            if (events.truncated) truncated.push('события ('+events.limit+')');
            if (detections.truncated) truncated.push('обнаружения ('+detections.limit+')');
            render({vehicleId:vehicle,from,to,samples:history.telemetry.reverse(),
                events:events.events,detections:detections.detections,truncated});
        } catch (error) {
            if (token !== epoch) return;
            controller.abort();
            serverOK = false;
            denied = [401,403].includes(error.status);
            if (denied) {
                frozen = false;
                lastError = '';
                fleet = [];
                populate();
                render(null);
                auth(true);
                set('authHint',error.status===401 ? 'Введите действующий ключ просмотра.' : 'У этого ключа нет права просмотра.');
            } else {
                lastError = reached ? 'Не удалось обновить данные. Повторное подключение автоматически.' :
                    'Сервер не отвечает. Ожидаем восстановления соединения.';
            }
            state('server',reached ? 'Сервер доступен' : 'Сервер недоступен',reached ? 'warning' : 'error');
        } finally {
            clearTimeout(timeout);
            if (token === epoch) {
                updateStatus();
                if (!denied) timer = setTimeout(refresh,2000);
            }
        }
    }

    function reset() {
        frozen = false;
        track.reset();
        render(null);
        refresh();
    }
    $('access').onclick = () => auth($('login').hidden);
    $('login').onsubmit = e => {
        e.preventDefault();
        key = $('apiKey').value.trim();
        sessionStorage.setItem('flycamApiKey',key);
        set('authHint','');
        denied = false;
        auth(false);
        fleet = [];
        reset();
    };
    $('logout').onclick = () => {
        ++epoch;
        active?.abort();
        clearTimeout(timer);
        key = $('apiKey').value = '';
        sessionStorage.removeItem('flycamApiKey');
        fleet = [];
        denied = true;
        lastError = '';
        set('authHint','Ключ удалён из этой вкладки.');
        state('server','Отключено','');
        populate();
        render(null);
        updateStatus();
    };
    $('vehicle').onchange = e => { vehicle=Number(e.target.value); reset(); };
    $('period').onclick = () => {
        const dates = $('dates');
        dates.hidden = !dates.hidden;
        $('period').setAttribute('aria-expanded',String(!dates.hidden));
        if (dates.hidden) return;
        const end = now();
        $('from').value = (bundle?.from || iso(end-Number($('window').value)*60000)).slice(0,19);
        $('to').value = (bundle?.to || iso(end)).slice(0,19);
        set('dateError','');
    };
    $('dates').onsubmit = event => {
        event.preventDefault();
        const start = Date.parse($('from').value+'Z');
        const end = Date.parse($('to').value+'Z') + 999;
        if (!finite(start) || !finite(end) || start > end) {
            set('dateError','Проверьте даты: начало должно быть не позже конца.');
            return;
        }
        period = {from:iso(start),to:iso(end)};
        $('dates').hidden = true;
        $('period').setAttribute('aria-expanded','false');
        reset();
    };
    $('window').onchange = $('live').onclick = () => {
        period = null;
        $('dates').hidden = true;
        $('period').setAttribute('aria-expanded','false');
        reset();
    };
    $('back').onclick = () => selectPoint(cursor-1);
    $('next').onclick = () => selectPoint(cursor+1);
    $('cursor').oninput = e => selectPoint(Number(e.target.value));
    $('track').addEventListener('pick',e => selectPoint(e.detail));
    $('plus').onclick = () => track.zoom(1.5);
    $('minus').onclick = () => track.zoom(1/1.5);
    $('fit').onclick = () => track.fit();
    $('focus').onclick = () => track.focus();
    $('exportCsv').onclick = () => window.FlyExport.csv(bundle);
    $('exportGeo').onclick = () => window.FlyExport.geo(bundle);
    $('saveReport').onclick = () => window.FlyExport.report(bundle);
    for (const id of charts) {
        const select = $('field'+id);
        for (const [field,[label,unit]] of Object.entries(fields)) select.append(new Option(label+', '+unit,field));
        select.value = id==='A' ? 'altitude' : 'groundSpeed';
        select.onchange = () => {
            select.userSet = true;
            plot(id);
            showPoint();
        };
        new ResizeObserver(() => plot(id)).observe($('chart'+id));
    }
    render(null);
    setInterval(updateStatus,1000);
    refresh();
})();
