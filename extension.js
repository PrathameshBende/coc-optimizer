import St from 'gi://St';
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import Clutter from 'gi://Clutter';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import { Extension } from 'resource:///org/gnome/shell/extensions/extension.js';

// ── config ───────────────────────────────────────────────────────────────────

const DEFAULT_CONFIG = {
    schedule_file: 'schedule.json',
    village_file: 'village_export.json',
    state_file: 'state.json',
    python_path: '/usr/bin/python3',
    pipeline_script: 'run_pipeline.py',
    pipeline_cwd: '.',
    resource_order: [
        'BUILDER 1', 'BUILDER 2', 'BUILDER 3', 'BUILDER 4', 'BUILDER 5', 'BUILDER 6',
        'LAB 1', 'PET 1',
    ],
};

const WIDGET_W = 300;
const BAR_W = 266;
const TICK_SECONDS = 1;
const START_RECALC_DELAY = 8;   // coalesce several quick "Start" clicks into one optimizer run

// ── helpers ──────────────────────────────────────────────────────────────────

function readJSON(path) {
    try {
        const [ok, contents] = GLib.file_get_contents(path);
        if (!ok) return null;
        return JSON.parse(new TextDecoder().decode(contents));
    } catch {
        return null;
    }
}

function writeJSON(path, obj) {
    try {
        GLib.file_set_contents(path, JSON.stringify(obj, null, 2));
    } catch (e) {
        console.error(`[coc-tracker] could not write ${path}: ${e}`);
    }
}

function nowSec() { return Math.floor(Date.now() / 1000); }

function fmtDuration(seconds) {
    seconds = Math.max(0, Math.floor(seconds));
    const d = Math.floor(seconds / 86400);
    const h = Math.floor((seconds % 86400) / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = seconds % 60;
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${s}s`;
    return `${s}s`;
}

function fmtClock(ts) {
    const dt = GLib.DateTime.new_from_unix_local(ts);
    const days = (ts - nowSec()) / 86400;
    if (days < 0.75 && dt.get_day_of_year() === GLib.DateTime.new_now_local().get_day_of_year())
        return dt.format('%H:%M');
    if (days < 6) return dt.format('%a %H:%M');
    return dt.format('%b %-d');
}

function fmtAgo(ts) {
    const s = nowSec() - ts;
    if (s < 60) return 'just now';
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    return `${Math.floor(s / 86400)}d ago`;
}

function prettyResource(res) {
    const [kind, n] = res.split(' ');
    const name = { BUILDER: 'Builder', LAB: 'Laboratory', PET: 'Pet House' }[kind] || kind;
    return kind === 'BUILDER' ? `${name} ${n}` : name;
}

function poolOf(res) { return res.split(' ')[0]; }

// ── village_export level patching ────────────────────────────────────────────

const VILLAGE_ARRAYS = [
    'buildings', 'heroes', 'units', 'siege_machines', 'spells', 'pets', 'traps',
];

function dataIdToArrayName(dataId) {
    switch (Math.floor(dataId / 1000000)) {
    case 1:  return 'buildings';
    case 4:  return 'units';
    case 12: return 'traps';
    case 26: return 'spells';
    case 28: return 'heroes';
    case 73: return 'pets';
    case 107: return 'buildings';
    default: return null;
    }
}

function patchVillageLevel(villagePath, dataId, targetLevel) {
    const village = readJSON(villagePath);
    if (!village) return false;
    let patched = false;
    let foundAnyMatch = false;

    for (const arr of VILLAGE_ARRAYS) {
        if (!village[arr]) continue;
        const matches = village[arr].filter(e => e.data === dataId);
        if (!matches.length) continue;
        foundAnyMatch = true;

        // Prefer the instance sitting at targetLevel-1 (the timer-carrying one first),
        // else the highest instance below targetLevel.
        const below = matches.filter(e => (e.lvl ?? 0) < targetLevel);
        if (!below.length) continue;
        const exact = below.filter(e => (e.lvl ?? 0) === targetLevel - 1);
        const fromEntry = exact.find(e => e.timer) || exact[0] ||
            below.reduce((a, b) => ((a.lvl ?? 0) >= (b.lvl ?? 0) ? a : b));

        const fromCnt = fromEntry.cnt ?? 1;
        if (fromCnt > 1) {
            fromEntry.cnt = fromCnt - 1;
            delete fromEntry.timer;
        } else {
            village[arr].splice(village[arr].indexOf(fromEntry), 1);
        }
        const toEntry = village[arr].find(e => e.data === dataId && e.lvl === targetLevel && !e.timer);
        if (toEntry) toEntry.cnt = (toEntry.cnt ?? 1) + 1;
        else village[arr].push({ data: dataId, lvl: targetLevel, cnt: 1 });
        patched = true;
        break;
    }

    if (!patched && !foundAnyMatch) {
        // First time owning this (new building / pet / hero).
        const arrName = dataIdToArrayName(dataId);
        if (arrName) {
            if (!village[arrName]) village[arrName] = [];
            village[arrName].push({ data: dataId, lvl: targetLevel, cnt: 1 });
            patched = true;
        }
    }
    if (patched) writeJSON(villagePath, village);
    return patched;
}

// ── extension ────────────────────────────────────────────────────────────────

export default class CoCTracker extends Extension {
    enable() {
        this._extDir = this.path;
        const cfg = Object.assign({}, DEFAULT_CONFIG, readJSON(GLib.build_filenamev([this._extDir, 'config.json'])) || {});
        const resolve = p => (p.startsWith('/') ? p : GLib.build_filenamev([this._extDir, p]));
        this._paths = {
            schedule: resolve(cfg.schedule_file),
            village: resolve(cfg.village_file),
            state: resolve(cfg.state_file),
            legacyState: resolve('state.legacy.json'),
            pos: resolve('pos.json'),
        };
        this._pipelineCmd = [cfg.python_path, resolve(cfg.pipeline_script), this._paths.village];
        this._pipelineCwd = resolve(cfg.pipeline_cwd);
        this._resourceOrder = cfg.resource_order;

        this._state = this._loadState();
        this._schedule = null;
        this._completed = {};            // task_id -> finished-at, until a newer schedule arrives
        this._pipelineBusy = false;
        this._pipelineRerun = false;
        this._pipelineTimer = null;
        this._pipelineError = null;
        this._dropdown = null;
        this._cards = {};
        const pos = readJSON(this._paths.pos) || {};
        this._pos = { x: typeof pos.x === 'number' ? pos.x : 20, y: typeof pos.y === 'number' ? pos.y : 60 };
        this._collapsed = !!pos.collapsed;

        this._buildWidget();
        this._loadSchedule();
        this._tick();
        this._timerSrc = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, TICK_SECONDS, () => {
            this._tick();
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this._timerSrc) GLib.source_remove(this._timerSrc);
        if (this._pipelineTimer) GLib.source_remove(this._pipelineTimer);
        this._timerSrc = this._pipelineTimer = null;
        this._endDrag();
        this._closeDropdown();
        this._widget?.destroy();
        this._widget = null;
        this._cards = {};
    }

    // ── persistence ──────────────────────────────────────────────────────────

    // state.json v2: { version: 2, running: { "BUILDER 1": {task_id, name, level, duration_s, started_at} } }
    // One entry per builder, with a snapshot of the task, so it no longer depends on
    // the task still being in (or on the same builder in) the current schedule.
    _loadState() {
        const raw = readJSON(this._paths.state);
        if (raw && raw.version === 2 && raw.running) return raw;
        if (raw && Object.keys(raw).length) {
            // Old format (resource:::task_id -> start) had duplicate/stale entries and no
            // durations. Don't guess: keep a copy and start clean.
            writeJSON(this._paths.legacyState, raw);
            console.log('[coc-tracker] migrated old state.json -> state.legacy.json');
        }
        const fresh = { version: 2, running: {} };
        writeJSON(this._paths.state, fresh);
        return fresh;
    }

    _saveState() { writeJSON(this._paths.state, this._state); }

    _savePos() {
        writeJSON(this._paths.pos, { x: this._pos.x, y: this._pos.y, collapsed: this._collapsed });
    }

    // ── schedule views ───────────────────────────────────────────────────────

    _loadSchedule() {
        const sch = readJSON(this._paths.schedule);
        if (sch && !sch.generated_at) {
            // pre-v2 schedule: offsets are meaningless; treat as generated now and ask for a fresh run.
            sch.generated_at = nowSec();
            sch._legacy = true;
        }
        this._schedule = sch;
        if (sch) {
            for (const [id, ts] of Object.entries(this._completed)) {
                if (!sch._legacy && ts <= sch.generated_at) delete this._completed[id];
            }
            this._adoptGameTimers();
        }
        this._rebuildCards();
        if (sch?._legacy) this._requestPipeline(0);
    }

    // Upgrades already running in-game (from the export's timers) become tracked timers.
    // Also refreshes running entries from newer data (e.g. a building that was "Unknown"
    // before the game data knew it), keeping the same finish time.
    _adoptGameTimers() {
        const running = this._state.running;
        const runningIds = this._runningIds();
        let changed = false;
        for (const [res, run] of Object.entries(running)) {
            const t = ((this._schedule.resources || {})[res] || []).find(x => x.task_id === run.task_id && x.locked);
            if (!t) continue;
            const endsAt = run.started_at + run.duration_s;
            if (t.name !== run.name) { run.name = t.name; changed = true; }
            if (t.duration_s && t.duration_s > run.duration_s && t.source === 'game') {
                run.duration_s = t.duration_s;
                run.started_at = endsAt - t.duration_s;
                changed = true;
            }
        }
        for (const [res, tasks] of Object.entries(this._schedule.resources || {})) {
            if (running[res]) continue;
            const t = tasks.find(x => x.locked && x.source === 'game');
            if (!t || runningIds.has(t.task_id) || this._completed[t.task_id]) continue;
            running[res] = {
                task_id: t.task_id, name: t.name, level: t.level, duration_s: t.duration_s,
                started_at: this._schedule.generated_at + t.end_s - t.duration_s,
            };
            runningIds.add(t.task_id);
            changed = true;
        }
        if (changed) this._saveState();
    }

    _runningIds() {
        return new Set(Object.values(this._state.running).map(r => r.task_id));
    }

    _scheduleIndex() {
        const idx = new Map();
        for (const [res, tasks] of Object.entries(this._schedule?.resources || {}))
            for (const t of tasks) idx.set(t.task_id, { ...t, resource: res });
        return idx;
    }

    // Tasks not finished yet: scheduled (minus ones completed since) plus running ones.
    _pendingIds() {
        const ids = new Set();
        for (const tasks of Object.values(this._schedule?.resources || {}))
            for (const t of tasks) if (!this._completed[t.task_id]) ids.add(t.task_id);
        for (const id of this._runningIds()) ids.add(id);
        return ids;
    }

    _queueFor(res, runningIds) {
        return ((this._schedule?.resources || {})[res] || [])
            .filter(t => !runningIds.has(t.task_id) && !this._completed[t.task_id]);
    }

    // What `task` is still waiting on: [{name, level, endsAt|null}]
    _blockersOf(task, pending, index) {
        const out = [];
        for (const dep of task.deps || []) {
            if (!pending.has(dep)) continue;
            const run = Object.values(this._state.running).find(r => r.task_id === dep);
            const s = index.get(dep);
            out.push({
                name: run?.name ?? s?.name ?? dep,
                level: run?.level ?? s?.level ?? '?',
                endsAt: run ? run.started_at + run.duration_s : null,
            });
        }
        return out;
    }

    // ── widget skeleton ──────────────────────────────────────────────────────

    _buildWidget() {
        this._widget = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL, style_class: 'coc-widget', reactive: true,
            x: this._pos.x, y: this._pos.y,
        });
        this._widget.set_width(WIDGET_W);
        Main.layoutManager._backgroundGroup.add_child(this._widget);

        const header = new St.BoxLayout({ style_class: 'coc-header' });
        const title = new St.Label({ text: '⚔  CoC Tracker', style_class: 'coc-title', reactive: true, y_align: Clutter.ActorAlign.CENTER });
        header.add_child(title);
        header.add_child(new St.Widget({ x_expand: true }));

        this._recalcBtn = new St.Button({ label: '⟳', style_class: 'coc-icon-btn' });
        this._recalcBtn.connect('clicked', () => this._requestPipeline(0));
        header.add_child(this._recalcBtn);

        this._collapseBtn = new St.Button({ label: this._collapsed ? '▸' : '▾', style_class: 'coc-icon-btn' });
        this._collapseBtn.connect('clicked', () => {
            this._collapsed = !this._collapsed;
            this._collapseBtn.set_label(this._collapsed ? '▸' : '▾');
            this._savePos();
            this._closeDropdown();
            this._rebuildCards();
        });
        header.add_child(this._collapseBtn);
        this._widget.add_child(header);

        // Drag by the title. Motion is tracked on the stage, so fast drags don't drop.
        title.connect('button-press-event', (_a, event) => {
            if (event.get_button() !== 1) return Clutter.EVENT_PROPAGATE;
            const [ex, ey] = event.get_coords();
            this._dragOffset = [ex - this._widget.x, ey - this._widget.y];
            this._dragId = global.stage.connect('captured-event', (_s, ev) => {
                const type = ev.type();
                if (type === Clutter.EventType.MOTION) {
                    const [mx, my] = ev.get_coords();
                    this._widget.set_position(Math.round(mx - this._dragOffset[0]), Math.round(my - this._dragOffset[1]));
                    return Clutter.EVENT_STOP;
                }
                if (type === Clutter.EventType.BUTTON_RELEASE) {
                    this._endDrag();
                    this._pos = { x: this._widget.x, y: this._widget.y };
                    this._savePos();
                    return Clutter.EVENT_STOP;
                }
                return Clutter.EVENT_PROPAGATE;
            });
            return Clutter.EVENT_STOP;
        });

        this._summaryLbl = new St.Label({ text: '', style_class: 'coc-summary' });
        this._widget.add_child(this._summaryLbl);
        this._statusLbl = new St.Label({ text: '', style_class: 'coc-status' });
        this._widget.add_child(this._statusLbl);

        this._cardsBox = new St.BoxLayout({ orientation: Clutter.Orientation.VERTICAL });
        this._widget.add_child(this._cardsBox);
    }

    _endDrag() {
        if (this._dragId) {
            global.stage.disconnect(this._dragId);
            this._dragId = null;
        }
    }

    _updateHeader() {
        const sch = this._schedule;
        if (sch && sch.pool_finish_days) {
            const pf = sch.pool_finish_days;
            const parts = [];
            if (pf.BUILDER != null) parts.push(`Builders ${Math.ceil(pf.BUILDER)}d`);
            if (pf.LAB != null) parts.push(`Lab ${Math.ceil(pf.LAB)}d`);
            if (pf.PET != null) parts.push(`Pets ${Math.ceil(pf.PET)}d`);
            this._summaryLbl.set_text(`Maxed in  ${parts.join(' · ')}`);
            this._summaryLbl.visible = true;
        } else {
            this._summaryLbl.visible = false;
        }

        let status, cls = 'coc-status';
        if (this._pipelineBusy) {
            status = '⏳ Optimizing…';
        } else if (this._pipelineError) {
            status = `⚠ ${this._pipelineError}`;
            cls = 'coc-status coc-status-error';
        } else if (this._pipelineTimer) {
            status = 'Re-optimizing shortly…';
        } else if (sch && !sch._legacy) {
            status = `Optimized ${fmtAgo(sch.generated_at)}`;
            const exp = sch.export_timestamp;
            if (exp && nowSec() - exp > 14 * 86400)
                status += ` · export ${Math.floor((nowSec() - exp) / 86400)}d old`;
        } else {
            status = '';
        }
        this._statusLbl.set_text(status);
        this._statusLbl.style_class = cls;
        this._statusLbl.visible = !!status;
        this._recalcBtn.reactive = !this._pipelineBusy;
        this._recalcBtn.opacity = this._pipelineBusy ? 100 : 255;
    }

    // ── cards ────────────────────────────────────────────────────────────────

    _rebuildCards() {
        if (!this._widget) return;
        this._cardsBox.destroy_all_children();
        this._cards = {};
        if (!this._schedule) {
            this._cardsBox.add_child(new St.Label({
                text: 'No schedule yet — press ⟳ to optimize.', style_class: 'coc-status coc-status-error',
            }));
            this._updateHeader();
            return;
        }
        const resources = this._schedule.resources || {};
        // Config order first, then anything else the schedule has (e.g. a 6th builder).
        const rank = r => {
            const [k, n] = r.split(' ');
            return ({ BUILDER: 0, LAB: 1, PET: 2 }[k] ?? 3) * 1000 + (parseInt(n, 10) || 0);
        };
        const extra = [...Object.keys(resources), ...Object.keys(this._state.running)]
            .filter(r => !this._resourceOrder.includes(r));
        const order = [...new Set([...this._resourceOrder, ...extra])].sort((a, b) => rank(a) - rank(b));
        for (const res of order) {
            if (!resources[res] && !this._state.running[res]) continue;
            const root = new St.BoxLayout({ orientation: Clutter.Orientation.VERTICAL, style_class: 'coc-card' });
            const top = new St.BoxLayout();
            top.add_child(new St.Label({ text: prettyResource(res).toUpperCase(), style_class: 'coc-resource-label', x_expand: true, y_align: Clutter.ActorAlign.CENTER }));
            const pill = new St.Label({ text: '', style_class: 'coc-pill' });
            top.add_child(pill);
            root.add_child(top);
            const content = new St.BoxLayout({ orientation: Clutter.Orientation.VERTICAL });
            root.add_child(content);
            const card = { res, root, pill, content, sig: null };
            this._cards[res] = card;
            this._cardsBox.add_child(root);
        }
        this._tick(true);
    }

    _cardModel(res, ctx) {
        const run = this._state.running[res];
        if (run) {
            const endsAt = run.started_at + run.duration_s;
            return { mode: 'active', run, endsAt, sig: `active|${run.task_id}|${run.started_at}|${run.duration_s}` };
        }
        const queue = this._queueFor(res, ctx.runningIds);
        if (!queue.length) return { mode: 'empty', sig: 'empty' };
        const next = queue[0];
        const blockers = this._blockersOf(next, ctx.pending, ctx.index);
        const state = blockers.length ? 'waiting' : 'ready';
        return { mode: 'idle', next, queue, blockers, state, sig: `idle|${next.task_id}|${state}|${queue.slice(1, 3).map(t => t.task_id).join(',')}` };
    }

    _tick(force = false) {
        if (!this._widget) return;
        this._checkCompletions();
        const ctx = { runningIds: this._runningIds(), pending: this._pendingIds(), index: this._scheduleIndex() };
        for (const card of Object.values(this._cards)) {
            const model = this._cardModel(card.res, ctx);
            const sig = `${model.sig}|${this._collapsed}`;
            if (force || sig !== card.sig) {
                card.sig = sig;
                this._renderCard(card, model);
            }
            this._updateCard(card, model);
        }
        this._updateHeader();
    }

    _renderCard(card, model) {
        const { content, res } = card;
        content.destroy_all_children();
        card.timeLbl = card.barFill = card.infoLbl = null;
        const compact = this._collapsed;
        const setPill = (text, cls = 'coc-pill') => {
            card.pill.set_text(text);
            card.pill.style_class = cls;
            card.pill.visible = !!text;
        };

        if (model.mode === 'empty') {
            card.root.style_class = 'coc-card coc-card-idle';
            setPill('');
            content.add_child(new St.Label({ text: 'Nothing left to upgrade ✓', style_class: 'coc-muted' }));
            return;
        }

        if (model.mode === 'active') {
            const { run } = model;
            card.root.style_class = 'coc-card coc-card-active';
            setPill('BUSY', 'coc-pill coc-pill-active');
            content.add_child(new St.Label({ text: `${run.name}  ·  Lv ${run.level}`, style_class: 'coc-task-name' }));

            const barBg = new St.Widget({ style_class: 'coc-progress-bar-bg', width: BAR_W, height: 4 });
            const barFill = new St.Widget({ style_class: 'coc-progress-bar-fill', width: 0, height: 4 });
            barBg.add_child(barFill);
            content.add_child(barBg);
            card.barFill = barFill;

            card.timeLbl = new St.Label({ text: '', style_class: 'coc-time-label' });
            content.add_child(card.timeLbl);
            if (compact) return;

            const row = new St.BoxLayout({ style_class: 'coc-btn-row' });
            row.add_child(this._button('✓ Done', 'coc-btn-primary', () => this._onCompleteNow(res)));
            row.add_child(this._button('✏ Edit', 'coc-btn', () => this._toggleEdit(card)));
            row.add_child(this._button('✕ Cancel', 'coc-btn', () => this._onCancel(res)));
            content.add_child(row);
            content.add_child(this._buildEditPanel(card, res));
            return;
        }

        // idle
        const { next, queue, state } = model;
        card.root.style_class = state === 'ready' ? 'coc-card coc-card-ready' : 'coc-card coc-card-idle';
        setPill(state === 'ready' ? 'IDLE' : 'WAITING', state === 'ready' ? 'coc-pill coc-pill-ready' : 'coc-pill');
        content.add_child(new St.Label({
            text: `Next: ${next.name}  ·  Lv ${next.level}`, style_class: 'coc-task-name',
        }));
        card.infoLbl = new St.Label({ text: '', style_class: 'coc-muted' });
        content.add_child(card.infoLbl);
        if (compact) return;

        const row = new St.BoxLayout({ style_class: 'coc-btn-row' });
        row.add_child(this._button('▶ Start', 'coc-btn-primary', () => this._onStart(res, next)));
        const other = this._button('… Other', 'coc-btn', () => this._toggleDropdown(res, other));
        row.add_child(other);
        content.add_child(row);

        const later = queue.slice(1, 3).map(t => `${t.name} ${t.level}`);
        if (later.length)
            content.add_child(new St.Label({ text: `Then: ${later.join('  ·  ')}`, style_class: 'coc-then' }));
    }

    _updateCard(card, model) {
        const now = nowSec();
        if (model.mode === 'active' && card.timeLbl) {
            const { run, endsAt } = model;
            const remaining = endsAt - now;
            card.timeLbl.set_text(`${fmtDuration(remaining)} left  ·  done ${fmtClock(endsAt)}`);
            const pct = run.duration_s > 0 ? Math.min(1, Math.max(0, (now - run.started_at) / run.duration_s)) : 1;
            card.barFill.set_width(Math.round(pct * BAR_W));
        } else if (model.mode === 'idle' && card.infoLbl) {
            const { next, blockers } = model;
            if (!blockers.length) {
                card.infoLbl.set_text(`Ready now  ·  takes ${fmtDuration(next.duration_s)}`);
            } else {
                const b = blockers[0];
                const when = b.endsAt ? ` (${fmtDuration(b.endsAt - now)})` : ' (not started)';
                card.infoLbl.set_text(`Waiting on ${b.name} Lv ${b.level}${when}`);
            }
        }
    }

    _button(label, cls, onClick) {
        const b = new St.Button({ label, style_class: cls, can_focus: true });
        b.connect('clicked', onClick);
        return b;
    }

    _buildEditPanel(card, res) {
        const panel = new St.BoxLayout({ style_class: 'coc-edit-panel', visible: false });
        const mk = (hint) => {
            const e = new St.Entry({ style_class: 'coc-entry', hint_text: hint, can_focus: true });
            e.set_width(48);
            panel.add_child(e);
            return e;
        };
        panel.add_child(new St.Label({ text: 'Left:', style_class: 'coc-muted', y_align: Clutter.ActorAlign.CENTER }));
        const d = mk('d'), h = mk('h'), m = mk('m');
        const apply = () => {
            const v = e => Math.max(0, parseInt(e.get_text(), 10) || 0);
            const secs = v(d) * 86400 + v(h) * 3600 + v(m) * 60;
            if (secs > 0) this._onEditTime(res, secs);
        };
        for (const e of [d, h, m]) e.clutter_text.connect('activate', apply);
        panel.add_child(this._button('Set', 'coc-btn-primary', apply));
        card.editPanel = panel;
        card.editFirst = d;
        return panel;
    }

    _toggleEdit(card) {
        if (!card.editPanel) return;
        card.editPanel.visible = !card.editPanel.visible;
        if (card.editPanel.visible) card.editFirst.grab_key_focus();
    }

    // ── timing / completion ─────────────────────────────────────────────────

    _checkCompletions() {
        const now = nowSec();
        let finished = 0;
        for (const [res, run] of Object.entries(this._state.running)) {
            if (now >= run.started_at + run.duration_s) {
                this._finish(res, run, true);
                finished++;
            }
        }
        if (finished) this._requestPipeline(0);
    }

    // Single place that completes an upgrade: patch the village, drop the timer.
    // Never depends on the optimizer being idle, so finishes can't get lost.
    _finish(res, run, notify) {
        delete this._state.running[res];
        this._saveState();
        const dataId = parseInt(run.task_id.split('_')[0], 10);
        if (!patchVillageLevel(this._paths.village, dataId, run.level))
            console.warn(`[coc-tracker] could not patch village for ${run.task_id}`);
        this._completed[run.task_id] = nowSec();
        if (notify) Main.notify('CoC Tracker', `${prettyResource(res)} finished ${run.name} Lv ${run.level}`);
    }

    // ── actions ──────────────────────────────────────────────────────────────

    _onStart(res, task) {
        if (this._state.running[res]) return;
        this._state.running[res] = {
            task_id: task.task_id, name: task.name, level: task.level,
            duration_s: task.duration_s ?? Math.round(task.duration_hours * 3600),
            started_at: nowSec(),
        };
        this._saveState();
        this._closeDropdown();
        this._tick();
        this._requestPipeline(START_RECALC_DELAY);
    }

    _onCancel(res) {
        delete this._state.running[res];
        this._saveState();
        this._tick();
        this._requestPipeline(START_RECALC_DELAY);
    }

    _onCompleteNow(res) {
        const run = this._state.running[res];
        if (!run) return;
        this._finish(res, run, false);
        this._tick();
        this._requestPipeline(0);
    }

    _onEditTime(res, remainingSec) {
        const run = this._state.running[res];
        if (!run) return;
        if (remainingSec > run.duration_s) run.duration_s = remainingSec;
        run.started_at = nowSec() - (run.duration_s - remainingSec);
        this._saveState();
        this._tick(true);
        this._requestPipeline(START_RECALC_DELAY);
    }

    // ── "Other" picker ───────────────────────────────────────────────────────

    _toggleDropdown(res, anchor) {
        if (this._dropdown) { this._closeDropdown(); return; }
        if (!this._schedule || this._state.running[res]) return;

        const runningIds = this._runningIds();
        const pending = this._pendingIds();
        const options = [];
        for (const [r, tasks] of Object.entries(this._schedule.resources || {})) {
            if (poolOf(r) !== poolOf(res)) continue;           // lab research can't go on a builder
            for (const t of tasks) {
                if (runningIds.has(t.task_id) || this._completed[t.task_id]) continue;
                if ((t.deps || []).some(d => pending.has(d))) continue;  // prerequisites not done
                options.push(t);
            }
        }
        // Best-first: what the optimizer wants to start soonest.
        options.sort((a, b) => a.start_s - b.start_s || a.name.localeCompare(b.name));
        // Several instances of the same building/level are interchangeable — show one.
        const seen = new Set();
        const unique = options.filter(t => {
            const k = `${t.name}|${t.level}`;
            if (seen.has(k)) return false;
            seen.add(k);
            return true;
        });

        const dropdown = new St.BoxLayout({ orientation: Clutter.Orientation.VERTICAL, style_class: 'coc-dropdown-bg', reactive: true });
        dropdown.set_width(WIDGET_W - 10);
        const search = new St.Entry({ style_class: 'coc-entry', hint_text: `Search ${unique.length} available…`, can_focus: true });
        dropdown.add_child(search);
        const scroll = new St.ScrollView({ style: 'max-height: 320px;', hscrollbar_policy: St.PolicyType.NEVER });
        const inner = new St.BoxLayout({ orientation: Clutter.Orientation.VERTICAL });
        scroll.set_child(inner);
        dropdown.add_child(scroll);

        const render = (q) => {
            inner.destroy_all_children();
            const ft = q.trim().toLowerCase();
            const list = ft ? unique.filter(t => t.name.toLowerCase().includes(ft)) : unique;
            if (!list.length) {
                inner.add_child(new St.Label({ text: 'Nothing available', style_class: 'coc-muted' }));
                return;
            }
            for (const t of list.slice(0, 80)) {
                const item = new St.Button({ style_class: 'coc-dropdown-item', x_expand: true, x_align: Clutter.ActorAlign.FILL });
                const row = new St.BoxLayout({ x_expand: true });
                row.add_child(new St.Label({ text: `${t.name}  Lv ${t.level}`, x_expand: true }));
                row.add_child(new St.Label({ text: fmtDuration(t.duration_s), style_class: 'coc-muted' }));
                item.set_child(row);
                item.connect('clicked', () => this._onStart(res, t));
                inner.add_child(item);
            }
        };
        search.clutter_text.connect('text-changed', () => render(search.get_text()));
        search.clutter_text.connect('key-press-event', (_a, ev) => {
            if (ev.get_key_symbol() === Clutter.KEY_Escape) {
                this._closeDropdown();
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });
        render('');

        const [ax, ay] = anchor.get_transformed_position();
        const [wx] = this._widget.get_transformed_position();
        dropdown.set_position(Math.round(wx + 5), Math.round(ay + anchor.height + 4));
        Main.layoutManager._backgroundGroup.add_child(dropdown);
        this._dropdown = dropdown;
        search.grab_key_focus();
    }

    _closeDropdown() {
        this._dropdown?.destroy();
        this._dropdown = null;
    }

    // ── optimizer runs ───────────────────────────────────────────────────────

    // Debounced + coalesced: a request while a run is in flight triggers exactly one
    // more run afterwards, so the final schedule always reflects the latest state.
    _requestPipeline(delaySec) {
        if (this._pipelineTimer) {
            GLib.source_remove(this._pipelineTimer);
            this._pipelineTimer = null;
        }
        if (delaySec <= 0) {
            this._runPipelineNow();
            return;
        }
        this._pipelineTimer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, delaySec, () => {
            this._pipelineTimer = null;
            this._runPipelineNow();
            return GLib.SOURCE_REMOVE;
        });
        this._updateHeader();
    }

    _runPipelineNow() {
        if (this._pipelineBusy) {
            this._pipelineRerun = true;
            return;
        }
        this._pipelineBusy = true;
        this._pipelineError = null;
        this._updateHeader();

        const done = (ok, output) => {
            if (!this._widget) return;   // disabled meanwhile
            this._pipelineBusy = false;
            if (!ok) {
                const lines = output.trim().split('\n').filter(l => l.trim());
                const last = lines.reverse().find(l => /fail|error/i.test(l)) || lines[0] || 'unknown error';
                this._pipelineError = `Optimizer failed: ${last.replace(/^.*Pipeline failed:\s*/, '').slice(0, 80)}`;
                console.error(`[coc-tracker] pipeline failed:\n${output}`);
            }
            this._loadSchedule();
            if (this._pipelineRerun) {
                this._pipelineRerun = false;
                this._runPipelineNow();
            }
        };

        try {
            const launcher = new Gio.SubprocessLauncher({
                flags: Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE,
            });
            launcher.set_cwd(this._pipelineCwd);
            launcher.setenv('COC_STATE_FILE', this._paths.state, true);
            launcher.setenv('COC_SCHEDULE_FILE', this._paths.schedule, true);
            launcher.setenv('PYTHONUNBUFFERED', '1', true);
            const proc = launcher.spawnv(this._pipelineCmd);
            proc.communicate_utf8_async(null, null, (p, res) => {
                let out = '';
                try {
                    [, out] = p.communicate_utf8_finish(res);
                } catch (e) {
                    out = String(e);
                }
                done(p.get_successful(), out || '');
            });
        } catch (e) {
            done(false, String(e));
        }
    }
}
