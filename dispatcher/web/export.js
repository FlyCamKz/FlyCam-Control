// Export a snapshot of the displayed interval; never re-query a moving live window.
(() => {
    'use strict';
    const finite = Number.isFinite;
    const time = row => Date.parse(row.receivedAt);
    const rad = degrees => degrees * Math.PI / 180;
    const valid = p => finite(p.latitude) && Math.abs(p.latitude) <= 90 &&
        finite(p.longitude) && Math.abs(p.longitude) <= 180;

    function runs(samples, accept) {
        const result = [];
        let previous;
        for (const p of samples) {
            if (p.linkLost || !accept(p)) {
                previous = null;
                continue;
            }
            const delta = previous && time(p) - time(previous);
            if (!previous || !(delta >= 0 && delta <= 10000)) result.push([]);
            result.at(-1).push(p);
            previous = p;
        }
        return result;
    }

    function summary(samples) {
        const sections = runs(samples, valid);
        let metres = 0, count = 0;
        for (const points of sections) {
            count += points.length;
            for (let i = 1; i < points.length; i++) {
                const a = points[i - 1], b = points[i];
                const h = Math.sin(rad(b.latitude - a.latitude) / 2) ** 2 +
                    Math.cos(rad(a.latitude)) * Math.cos(rad(b.latitude)) *
                    Math.sin(rad(b.longitude - a.longitude) / 2) ** 2;
                metres += 12742017.6 * Math.asin(Math.min(1, Math.sqrt(h)));
            }
        }
        return {metres, segments: sections.length, valid: count};
    }

    function download(bundle, extension, type, content) {
        const blob = new Blob([content], {type});
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = `FlyCam-${bundle.vehicleId}-${bundle.to.replace(/[:.]/g, '-') }.${extension}`;
        document.body.append(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(a.href), 60000);
    }

    const scalar = value => ['boolean', 'string'].includes(typeof value) || finite(value);
    function cell(value) {
        if (!scalar(value)) return '';
        if (typeof value !== 'string') return String(value);
        // Do not let text be interpreted as a spreadsheet formula, even after trimming.
        const safe = /^[\s\u0000-\u001f]*[=+@\-＝＋－＠]|^[\t\r\n]/u.test(value) ? "'" + value : value;
        return '"' + safe.replaceAll('"', '""') + '"';
    }

    function csv(bundle) {
        const keys = ['receivedAt', 'timestampUtc', 'linkLost', 'latitude', 'longitude', 'altitude',
            'relativeAltitude', 'groundSpeed', 'batteryPercent', 'mavlinkLossPercent', 'flightMode', 'armed', 'flying'];
        const lines = [['vehicleId', ...keys, 'fromUtc', 'toUtc', 'limitedDatasets'].join(',')];
        for (const p of bundle.samples) {
            const row = [bundle.vehicleId, ...keys.map(key => p[key]), bundle.from, bundle.to, bundle.truncated.join('; ')];
            lines.push(row.map(cell).join(','));
        }
        download(bundle, 'csv', 'text/csv;charset=utf-8', '\ufeff' + lines.join('\r\n') + '\r\n');
    }

    function geo(bundle) {
        const {vehicleId, from, to, truncated} = bundle;
        const features = [];
        function add(points) {
            const coordinates = points.map(p => [p.longitude, p.latitude]);
            const geometry = points.length === 1 ? {type: 'Point', coordinates: coordinates[0]}
                : {type: 'LineString', coordinates};
            features.push({type: 'Feature', geometry, properties: {vehicleId,
                receivedAt: points.map(p => p.receivedAt), limited: truncated.length > 0}});
        }
        for (const points of runs(bundle.samples, valid)) {
            // Cut the line at ±180° instead of inventing interpolated fixes on the boundary.
            let start = 0;
            for (let i = 1; i < points.length; i++) {
                if (Math.abs(points[i].longitude - points[i - 1].longitude) <= 180) continue;
                add(points.slice(start, i));
                start = i;
            }
            add(points.slice(start));
        }
        download(bundle, 'geojson', 'application/geo+json', JSON.stringify({
            type: 'FeatureCollection', vehicleId, from, to, truncated, features
        }));
    }

    const esc = value => scalar(value) ? String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;') : '—';
    const fmt = n => finite(n) ? n.toLocaleString('ru-RU', {maximumFractionDigits: 1}) : '—';
    const stamp = s => String(s).replace('T', ' ').replace(/Z$/, '');

    function graph(samples) {
        const fields = [['altitude', 'Высота AMSL, м'], ['relativeAltitude', 'Относительная высота, м'],
            ['groundSpeed', 'Путевая скорость, м/с'], ['mavlinkLossPercent', 'Потери MAVLink, %']];
        const metric = fields.find(([field]) => samples.some(p => !p.linkLost && finite(p[field])));
        if (!metric) return '';
        const [key, name] = metric;
        const sections = runs(samples, p => finite(p[key]) && finite(time(p)));
        if (!sections.length) return '';
        const points = sections.flat(), values = points.map(p => p[key]);
        const min = Math.min(...values), max = Math.max(...values);
        const start = time(points[0]), end = time(points.at(-1));
        const path = sections.map(section => section.map((p, i) => {
            const x = end === start ? 360 : 14 + 692 * (time(p) - start) / (end - start);
            const y = max === min ? 60 : 108 - 96 * (p[key] - min) / (max - min);
            return `${i ? 'L' : 'M'}${x.toFixed(2)} ${y.toFixed(2)}${i ? '' : 'h0'}`;
        }).join('')).join('');
        return `<figure><h2>${name} · мин. ${fmt(min)} / макс. ${fmt(max)}</h2>
            <svg viewBox="0 0 720 120" role="img" aria-label="${name}">
            <path d="M0 12H720M0 60H720M0 108H720" stroke="#cbd9df"/>
            <path d="${path}" fill="none" stroke="#04796e" stroke-width="2.6"
                stroke-linejoin="round" stroke-linecap="round"/></svg>
            <figcaption><span>${stamp(new Date(start).toISOString())}</span><span>${stamp(new Date(end).toISOString())}</span></figcaption></figure>`;
    }

    function table(labels, rows) {
        if (!rows.length) return '<p>Нет записей в выборке.</p>';
        return '<table><thead><tr>' + labels.map(l => '<th>' + esc(l) + '</th>').join('') +
            '</tr></thead><tbody>' + rows.map(row => '<tr>' +
            row.map(value => '<td>' + esc(value) + '</td>').join('') + '</tr>').join('') + '</tbody></table>';
    }

    function report(bundle) {
        const {vehicleId, from, to, samples, events, detections, truncated} = bundle;
        const stats = summary(samples);
        const distance = stats.valid > stats.segments ? fmt(stats.metres) + ' м' : '—';
        const actual = samples.length ?
            esc(stamp(samples[0].receivedAt)) + ' — ' + esc(stamp(samples.at(-1).receivedAt)) : 'нет пакетов';
        const pauses = samples.slice(1).filter((p, i) => time(p) - time(samples[i]) > 10000).length;
        const warnings = truncated.length ? '<aside>Выборка ограничена: ' + esc(truncated.join(', ')) +
            '. Статистика относится только к загруженным записям.</aside>' : '';
        const cards = [['Пакеты', samples.length], ['С координатами', stats.valid],
            ['Участки трека', stats.segments], ['По точкам', distance]];
        const html = `<!doctype html><html lang="ru"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
        <title>FlyCam · Борт № ${esc(vehicleId)}</title><style>
        @page{size:A4;margin:15mm}
        body{max-width:870px;margin:2em auto;padding:0 4%;font:14px/1.45 system-ui,sans-serif;color:#0c2335}
        header,figcaption{display:flex;justify-content:space-between;flex-wrap:wrap;gap:.3em;font-size:.9em}
        header{border-bottom:2px solid #098678;padding-bottom:.6em;color:#046a60}
        h1{font-size:1.8em;margin-bottom:.4em}h2{font-size:1.2em;margin:1.2em 0 .5em;break-after:avoid}
        p{margin:.35em 0;color:#425c70}aside{margin:.8em 0;color:#884211;border-left:4px solid #d18c16;padding:.4em}
        section{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin:1em 0}
        article{border:1px solid #c9dade;padding:.65em;border-radius:7px;font-size:.92em}
        strong{display:block;font-size:1.5em;color:#006859}svg,table{width:100%}
        figure{margin:0 0 1em;break-inside:avoid}table{border-collapse:collapse;font-size:.9em}
        th,td{padding:.5em;text-align:left;border-bottom:1px solid #c9dade;overflow-wrap:anywhere;vertical-align:top}
        th{color:#006859}tr{break-inside:avoid}footer{margin-top:2em;border-top:1px solid #c9dade;padding-top:1em}
        @media screen and (max-width:520px){section{grid-template-columns:1fr 1fr}table{font-size:.78em}}
        @media print{body{margin:0;padding:0;font-size:10pt}}
        </style></head><body><header><b>FlyCam · Диспетчер</b><span>Сформировано ${stamp(new Date().toISOString())} UTC</span></header>
        <h1>Отчёт по борту № ${esc(vehicleId)}</h1>
        <p>Период запроса: ${esc(stamp(from))} — ${esc(stamp(to))} UTC</p>
        <p>Приём телеметрии: ${actual}. Все отметки времени — UTC.</p>${warnings}
        <section>${cards.map(([title, value]) => `<article>${title}<strong>${value}</strong></article>`).join('')}</section>
        <p>Паузы между пакетами более 10 с: ${pauses}. Пакеты с признаком потери связи: ${samples.filter(p => p.linkLost).length}.</p>
        <p>Длина — оценка по координатам без высоты. Паузы свыше 10 с, потеря связи и пропуски координат разделяют участки.
        Отдельные точки учитываются как участки. Дрейф GNSS и пропуски влияют на оценку.</p>
        ${graph(samples)}<h2>События · ${events.length}</h2>
        ${table(['Получено', 'Событие', 'Результат', 'Режим'], events.map(e =>
            [stamp(e.receivedAt), e.event || e.eventType, e.result, e.flightMode]))}
        <h2>Видеоаналитика · ${detections.length}</h2>
        <p>Записи модели могут повторяться. Их количество не равно числу уникальных объектов.</p>
        ${table(['Получено', 'Класс', 'Уверенность', 'Модель'], detections.map(d =>
            [stamp(d.receivedAt), d.objectClass, finite(d.confidence) ? fmt(d.confidence * 100) + ' %' : '—', d.modelName]))}
        <footer>Оператор _____________________　 Примечания __________________________________</footer>
        </body></html>`;
        download(bundle, 'html', 'text/html;charset=utf-8', html);
    }

    window.FlyExport = {summary, csv, geo, report};
})();
