// North-up, local equirectangular plot. All positions are observations, never predictions.
(() => {
    'use strict';
    const metresPerDegree = Math.PI * 6371008.8 / 180;
    const sea = '#0c2335', mint = '#50e4cb', violet = '#c9acff', amber = '#ffc775';
    const wrap = degrees => degrees - 360 * Math.floor((degrees + 180) / 360);
    const valid = sample => !sample.linkLost && Number.isFinite(sample.latitude) &&
        Number.isFinite(sample.longitude) && Math.abs(sample.latitude) <= 90 && Math.abs(sample.longitude) <= 180;

    function add(parent, name, attrs, text) {
        const node = document.createElementNS('http://www.w3.org/2000/svg', name);
        for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
        if (text !== undefined) node.textContent = text;
        parent.append(node);
        return node;
    }

    function label(parent, x, y, text, anchor = 'start', fill = '#99b3c8') {
        add(parent, 'text', {x, y, fill, 'font-size': 11, 'font-family': 'monospace',
            'text-anchor': anchor, stroke: sea, 'stroke-width': 3, 'paint-order': 'stroke'}, text);
    }

    function stepFor(minimum) {
        const unit = 10 ** Math.floor(Math.log10(minimum));
        return [1, 2, 5, 10].find(n => n * unit >= minimum) * unit;
    }

    class FlyTrack {
        constructor(svg) {
            this.svg = svg;
            Object.assign(svg.style, {background: sea, touchAction: 'none', userSelect: 'none'});
            this.reset();
            this.resize = new ResizeObserver(() => this.draw());
            this.resize.observe(svg);
            svg.addEventListener('wheel', event => {
                if (!this.points.length) return;
                event.preventDefault();
                const {left, top} = svg.getBoundingClientRect();
                this.zoom(event.deltaY < 0 ? 1.25 : 0.8, event.clientX - left, event.clientY - top);
            }, {passive: false});
            svg.addEventListener('pointerdown', event => {
                if (!event.isPrimary || event.button !== 0 || !this.points.length) return;
                svg.setPointerCapture(event.pointerId);
                this.drag = {id: event.pointerId, x: event.clientX, y: event.clientY,
                    lon: this.lon, lat: this.lat, moved: false};
            });
            svg.addEventListener('pointermove', event => {
                const drag = this.drag;
                if (event.pointerId !== drag?.id) return;
                const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
                if (!drag.moved && Math.hypot(dx, dy) < 4) return;
                drag.moved = true;
                this.auto = false;
                this.lon = drag.lon - dx * this.mpp / this.east;
                this.lat = drag.lat + dy * this.mpp / metresPerDegree;
                this.draw();
            });
            svg.addEventListener('lostpointercapture', () => { this.drag = null; });
            svg.addEventListener('pointerup', event => {
                if (event.pointerId !== this.drag?.id || this.drag.moved) return;
                const {left, top} = svg.getBoundingClientRect();
                let best = 18, picked;
                for (const p of this.points) {
                    const distance = Math.hypot(event.clientX - left - p.x, event.clientY - top - p.y);
                    if (distance <= best) { best = distance; picked = p; }
                }
                if (picked) svg.dispatchEvent(new CustomEvent('pick', {detail: picked.index}));
            });
        }

        reset() {
            this.drag = null;
            this.lon = 0;
            this.auto = true;
            this.render([], -1);
        }

        render(samples, selectedIndex, stale = false) {
            this.index = selectedIndex;
            this.stale = stale;
            this.count = samples.length;
            this.points = [];
            let previous, lon = this.lon;
            samples.forEach((sample, index) => {
                if (!valid(sample)) return;
                // Unwrap at the antimeridian, even when a rolling window loses its first point.
                lon += wrap(sample.longitude - lon);
                const time = Date.parse(sample.receivedAt);
                const dt = time - previous?.time;
                const join = index === previous?.index + 1 && dt >= 0 && dt <= 10000;
                previous = {index, time, lon, lat: sample.latitude, join};
                this.points.push(previous);
            });
            this.draw();
        }

        fit() {
            this.auto = true;
            this.draw();
        }

        focus() {
            const point = this.points.find(p => p.index === this.index) || this.points.at(-1);
            if (!point) return;
            this.auto = false;
            this.lon = point.lon;
            this.lat = point.lat;
            this.mpp = Math.min(this.mpp, 0.75);
            this.draw();
        }

        zoom(factor, x = this.w / 2, y = this.h / 2) {
            if (!this.points.length || !Number.isFinite(factor) || factor <= 0) return;
            this.auto = false;
            const mpp = Math.max(0.02, Math.min(Math.max(50000, this.mpp), this.mpp / factor));
            this.lon += (x - this.w / 2) * (this.mpp - mpp) / this.east;
            this.lat -= (y - this.h / 2) * (this.mpp - mpp) / metresPerDegree;
            this.mpp = mpp;
            this.draw();
        }

        grid() {
            // Place lines at rounded geographic coordinates, independent of pan and zoom.
            const {w, h, svg, mpp} = this;
            for (const horizontal of [false, true]) {
                const unit = (horizontal ? -metresPerDegree : this.east) / mpp;
                const centre = horizontal ? this.lat : this.lon;
                const size = horizontal ? h : w;
                const step = stepFor((horizontal ? 48 : 104) / Math.abs(unit));
                const digits = Math.max(0, -Math.floor(Math.log10(step)));
                const range = size / (2 * Math.abs(unit));
                const end = Math.floor((centre + range) / step * 4);
                for (let i = Math.ceil((centre - range) / step * 4); i <= end; i++) {
                    const value = i * step / 4;
                    if (horizontal && Math.abs(value) > 90) continue;
                    const pos = size / 2 + (value - centre) * unit;
                    add(svg, 'path', {d: horizontal ? `M0 ${pos}H${w}` : `M${pos} 0V${h}`,
                        stroke: i % 4 ? '#112e43' : '#1d4056'});
                    if (i % 4) continue;
                    if (horizontal && pos > 29 && pos < h - 42)
                        label(svg, 10, pos + 4, value.toFixed(digits) + '°');
                    if (!horizontal && pos > 48 && pos < w - 69)
                        label(svg, pos, 18, wrap(value).toFixed(digits) + '°', 'middle');
                }
            }
            const scale = stepFor(Math.min(w * 0.15, 48) * mpp);
            const length = scale / mpp;
            const note = scale >= 1000 ? (scale / 1000) + ' км' : scale + ' м';
            add(svg, 'path', {d: `M14 ${h - 19}v5h${length}v-5`, fill: 'none', stroke: '#acc6d8', 'stroke-width': 2});
            label(svg, 14 + length / 2, h - 24, note, 'middle', '#d7ebfa');
            label(svg, w - 22, 20, 'N', 'middle', '#d7ebfa');
            add(svg, 'path', {d: `M${w - 22} 25l7 18-7-5-7 5Z`, fill: '#d7ebfa'});
        }

        draw() {
            const {svg, points} = this;
            const w = this.w = Math.max(1, svg.clientWidth), h = this.h = Math.max(1, svg.clientHeight);
            svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
            svg.replaceChildren();
            svg.style.cursor = points.length ? 'grab' : 'default';
            if (!points.length) {
                label(svg, w / 2, h / 2, this.count ? 'В выборке нет координат' : 'Нет данных за период', 'middle');
                return;
            }
            if (this.auto) {
                const lats = points.map(p => p.lat), lons = points.map(p => p.lon);
                const south = Math.min(...lats), north = Math.max(...lats);
                const west = Math.min(...lons), east = Math.max(...lons);
                this.lon = (west + east) / 2;
                this.lat = (south + north) / 2;
                this.east = metresPerDegree * Math.max(0.000001, Math.cos(this.lat * Math.PI / 180));
                this.mpp = Math.max(0.25, (east - west) * this.east / Math.max(w - 158, w / 2),
                    (north - south) * metresPerDegree / Math.max(h - 100, h / 2));
            }
            this.grid();
            const path = [];
            for (const p of points) {
                p.x = w / 2 + (p.lon - this.lon) * this.east / this.mpp;
                p.y = h / 2 - (p.lat - this.lat) * metresPerDegree / this.mpp;
                // A zero-length segment with round caps keeps isolated fixes visible.
                path.push(`${p.join ? 'L' : 'M'}${p.x.toFixed(2)} ${p.y.toFixed(2)}${p.join ? '' : 'h0'}`);
            }
            const route = add(svg, 'g', {fill: 'none', 'stroke-linejoin': 'round', 'stroke-linecap': 'round'});
            const d = path.join('');
            add(route, 'path', {d, stroke: '#061823', 'stroke-width': 6});
            add(route, 'path', {d, stroke: mint, 'stroke-width': 2.5});
            const start = add(svg, 'circle', {cx: points[0].x, cy: points[0].y, r: 5,
                fill: sea, stroke: 'white', 'stroke-width': 2});
            add(start, 'title', {}, 'Первая координата выборки');
            this.markers = add(svg, 'g', {});
            this.select(this.index, this.stale);
        }

        select(index, stale = this.stale) {
            this.index = index;
            this.stale = stale;
            if (!this.points.length) return;
            const group = this.markers;
            group.replaceChildren();
            const last = this.points.at(-1);
            const unknown = last.index !== this.count - 1;
            const color = stale || unknown ? amber : mint;
            const center = {cx: last.x, cy: last.y};
            add(group, 'circle', {...center, r: 15, fill: color, 'fill-opacity': 0.12, stroke: color, 'stroke-opacity': 0.5});
            const marker = add(group, 'circle', {...center, r: 6, stroke: sea, 'stroke-width': 2, fill: color});
            const clock = Number.isFinite(last.time) ? new Date(last.time).toISOString().slice(11, 19) + ' UTC' : '';
            add(marker, 'title', {}, 'Последняя координата выборки · ' + clock);
            const selected = this.points.find(p => p.index === index);
            if (selected && index !== this.count - 1) {
                const {x, y} = selected;
                const cursor = add(group, 'g', {stroke: violet, 'stroke-width': 2});
                add(cursor, 'circle', {cx: x, cy: y, r: 8, fill: sea});
                add(cursor, 'circle', {cx: x, cy: y, r: 2, fill: violet});
                add(cursor, 'path', {d: `M${x - 13} ${y}h5m16 0h5M${x} ${y - 13}v5m0 16v5`});
                add(cursor, 'title', {}, 'Выбранный замер');
            }
            if (!selected && index >= 0 && index < this.count)
                label(group, this.w - 12, this.h - 16, 'У замера нет координат', 'end', amber);
        }
    }
    window.FlyTrack = FlyTrack;
})();
