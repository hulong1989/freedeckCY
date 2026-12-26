#!/usr/bin/env node
'use strict';

/**
 * 天翼登录桥接页（defaults/tianyi_library_ui/login_bridge.js）离线 harness。
 *
 * 不依赖浏览器：用 vm 加载真实 login_bridge.js，mock DOM / fetch / 定时器，驱动
 *   - bootstrap 快检 + /qr/start；
 *   - /qr/status 轮询；
 *   - visibilitychange / pagehide / beforeunload。
 *
 * 覆盖：
 *  1. bootstrap：未登录 → 启动 QR → 显示二维码；轮询串行（status 在飞时不再发第二个）。
 *  2. 扫码待确认 / 完成：await_confirm 标题、完成后只跳一次 /tianyi/library 并停止轮询。
 *  3. 页面 hidden：只暂停轮询，不 POST /qr/stop；重新可见后继续用同一 session_id 轮询。
 *  4. pagehide / beforeunload：不 POST /qr/stop（避免 Steam overlay/切窗口误杀二维码）。
 *  5. status 连续失败：达到阈值提示“正在重试”但继续轮询，之后恢复成功。
 *  6. /qr/start 失败：显示失败并可点刷新重试；刷新在飞时连点只发一次 start。
 *  7. 二维码图片 error：显示可操作提示，不再只剩破图。
 *
 * 运行：node tests/ui/login_bridge_harness.cjs
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { setImmediate: realSetImmediate } = require('timers');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const BRIDGE_PATH = path.join(REPO_ROOT, 'defaults', 'tianyi_library_ui', 'login_bridge.js');
const BRIDGE_SOURCE = fs.readFileSync(BRIDGE_PATH, 'utf8');

let checks = 0;
function assert(condition, message) {
    if (!condition) throw new Error(`ASSERT FAILED: ${message}`);
    checks += 1;
}
function assertEqual(actual, expected, message) {
    if (actual !== expected) throw new Error(`ASSERT FAILED: ${message} (expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)})`);
    checks += 1;
}

function deferred() {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
}
async function flush() {
    for (let i = 0; i < 4; i += 1) await new Promise((resolve) => realSetImmediate(resolve));
}

// ---------------------------------------------------------------------------
// fake clock（setTimeout / setInterval 都由测试推进；定时器回调后自动 flush 微任务）
// ---------------------------------------------------------------------------

function createClock() {
    let now = 0;
    let nextId = 1;
    const timers = new Map();
    const clock = {
        now: () => now,
        setTimeout(fn, ms, ...args) {
            const id = nextId;
            nextId += 1;
            timers.set(id, { fn, at: now + Math.max(0, Number(ms) || 0), args, interval: null });
            return id;
        },
        setInterval(fn, ms, ...args) {
            const id = nextId;
            nextId += 1;
            const period = Math.max(1, Number(ms) || 1);
            timers.set(id, { fn, at: now + period, args, interval: period });
            return id;
        },
        clearTimer(id) {
            timers.delete(id);
        },
        pendingCount() {
            return timers.size;
        },
        async advance(ms) {
            const target = now + Math.max(0, Number(ms) || 0);
            for (let guard = 0; guard < 10000; guard += 1) {
                let chosenId = null;
                let chosen = null;
                for (const [id, timer] of timers) {
                    if (timer.at <= target && (chosen === null || timer.at < chosen.at)) {
                        chosen = timer;
                        chosenId = id;
                    }
                }
                if (chosen === null) break;
                now = chosen.at;
                if (chosen.interval !== null) {
                    timers.set(chosenId, { ...chosen, at: now + chosen.interval });
                }
                else {
                    timers.delete(chosenId);
                }
                chosen.fn(...chosen.args);
                await flush();
            }
            now = target;
            await flush();
        },
    };
    return clock;
}

// ---------------------------------------------------------------------------
// fake DOM
// ---------------------------------------------------------------------------

function makeElement(id, app) {
    const classes = new Set();
    const listeners = {};
    const attrs = {};
    const element = {
        id,
        textContent: '',
        hidden: false,
        disabled: false,
        src: '',
        classList: {
            add(...names) { for (const name of names) classes.add(name); },
            remove(...names) { for (const name of names) classes.delete(name); },
            contains(name) { return classes.has(name); },
            list() { return Array.from(classes); },
        },
        addEventListener(type, fn) {
            if (!listeners[type]) listeners[type] = [];
            listeners[type].push(fn);
        },
        dispatch(type, event) {
            const fns = listeners[type] || [];
            for (const fn of fns) fn(event || { type, preventDefault() {} });
        },
        getAttribute(name) {
            if (name === 'src') return element.src || attrs.src || null;
            return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
        },
        setAttribute(name, value) {
            attrs[name] = String(value);
            if (name === 'src') element.src = String(value);
        },
        removeAttribute(name) {
            delete attrs[name];
            if (name === 'src') element.src = '';
        },
        hasListener(type) { return Boolean(listeners[type] && listeners[type].length); },
    };
    app.elements[id] = element;
    return element;
}

// ---------------------------------------------------------------------------
// bridge loader + fetch router
// ---------------------------------------------------------------------------

function createBridge(handlers) {
    const app = {
        fetchCalls: [],
        elements: {},
        locationAssigns: [],
        handlers: Object.assign({}, handlers || {}),
    };
    const clock = createClock();
    app.clock = clock;

    const ids = [
        'status', 'meta', 'stageBadge', 'resultTitle', 'resultHint', 'diagnostics',
        'qrImage', 'qrPlaceholder', 'refreshQrBtn',
    ];
    for (const id of ids) makeElement(id, app);
    app.elements.qrImage.hidden = true;
    app.elements.qrPlaceholder.hidden = false;

    const docListeners = {};
    const documentMock = {
        hidden: false,
        visibilityState: 'visible',
        getElementById(id) { return app.elements[id] || null; },
        addEventListener(type, fn) {
            if (!docListeners[type]) docListeners[type] = [];
            docListeners[type].push(fn);
        },
        removeEventListener() {},
    };
    const winListeners = {};
    let locationHref = '';
    const windowMock = {
        setTimeout: clock.setTimeout,
        clearTimeout: clock.clearTimer,
        setInterval: clock.setInterval,
        clearInterval: clock.clearTimer,
        addEventListener(type, fn) {
            if (!winListeners[type]) winListeners[type] = [];
            winListeners[type].push(fn);
        },
        removeEventListener() {},
        location: {
            get href() { return locationHref; },
            set href(value) {
                locationHref = String(value);
                app.locationAssigns.push(locationHref);
            },
        },
    };
    app.window = windowMock;
    app.document = documentMock;

    async function fakeFetch(url, init) {
        const options = init || {};
        const method = String(options.method || 'GET').toUpperCase();
        const body = options.body ? JSON.parse(String(options.body)) : {};
        const record = { url: String(url), method, body, options };
        app.fetchCalls.push(record);

        let kind = '';
        if (record.url.includes('/api/tianyi/login/check')) kind = 'check';
        else if (record.url.includes('/api/tianyi/login/qr/start')) kind = 'start';
        else if (record.url.includes('/api/tianyi/login/qr/status')) kind = 'status';
        else if (record.url.includes('/api/tianyi/login/qr/stop')) kind = 'stop';
        const handler = app.handlers[kind];
        let value;
        if (typeof handler === 'function') value = await handler(record);
        else value = handler === undefined ? { status: 'success', data: {} } : handler;
        return {
            ok: true,
            status: 200,
            async json() { return value; },
        };
    }

    app.context = vm.createContext({
        window: windowMock,
        document: documentMock,
        fetch: fakeFetch,
        console,
        setTimeout: clock.setTimeout,
        clearTimeout: clock.clearTimer,
        setInterval: clock.setInterval,
        clearInterval: clock.clearTimer,
    });
    vm.runInContext(BRIDGE_SOURCE, app.context, { filename: BRIDGE_PATH });

    app.flush = flush;
    app.advance = (ms) => clock.advance(ms);
    app.el = (id) => app.elements[id];
    app.emitVisibility = (hidden) => {
        documentMock.hidden = hidden;
        documentMock.visibilityState = hidden ? 'hidden' : 'visible';
        for (const fn of docListeners.visibilitychange || []) fn({ type: 'visibilitychange' });
    };
    app.emitWindow = (type) => {
        for (const fn of winListeners[type] || []) fn({ type });
    };
    app.fetchCallsNamed = (kind) => app.fetchCalls.filter((call) => {
        if (kind === 'check') return call.url.includes('/login/check');
        if (kind === 'start') return call.url.includes('/qr/start');
        if (kind === 'status') return call.url.includes('/qr/status');
        if (kind === 'stop') return call.url.includes('/qr/stop');
        return false;
    });
    return app;
}

function sessionState(overrides) {
    return Object.assign({
        session_id: 'S1',
        stage: 'running',
        message: '请使用天翼云盘 App 扫码登录',
        reason: 'waiting_scan',
        next_action: 'scan_qr',
        user_account: '',
        image_url: '/api/tianyi/login/qr/image?session_id=S1&_ts=1',
        expires_at: 1797000000,
        updated_at: 1797000000,
        diagnostics: {},
    }, overrides || {});
}

function checkOk(loggedIn) {
    return {
        status: 'success',
        data: {
            logged_in: Boolean(loggedIn),
            user_account: loggedIn ? 'Alice' : '',
            message: loggedIn ? '登录态有效' : '未登录',
        },
    };
}

function startOk() {
    return { status: 'success', data: sessionState() };
}

function completeState(account) {
    return {
        status: 'success',
        data: sessionState({
            stage: 'completed',
            message: `登录成功：${account || 'Alice'}`,
            reason: '',
            next_action: '',
            user_account: account || 'Alice',
        }),
    };
}

// ---------------------------------------------------------------------------
// scenarios
// ---------------------------------------------------------------------------

async function scenarioBootstrapWaitingSerialPollingAndComplete() {
    const pendingStatus = deferred();
    let statusIndex = 0;
    const app = createBridge({
        check: async () => checkOk(false),
        start: async () => startOk(),
        status: async () => {
            statusIndex += 1;
            if (statusIndex === 1) return pendingStatus.promise;
            if (statusIndex === 2) {
                return {
                    status: 'success',
                    data: sessionState({ reason: 'await_confirm', next_action: 'confirm_on_phone', message: '已扫码，请在手机上确认登录' }),
                };
            }
            return completeState('Alice');
        },
    });
    await flush();

    assertEqual(app.fetchCallsNamed('check').length, 1, 'bootstrap checks login state');
    assertEqual(app.fetchCallsNamed('start').length, 1, 'bootstrap starts QR session when logged out');
    assertEqual(app.fetchCallsNamed('status').length, 1, 'initial poll issued after start');

    const img = app.el('qrImage');
    assertEqual(img.hidden, false, 'QR image shown');
    assert(img.src.includes('/api/tianyi/login/qr/image') && img.src.includes('session_id=S1'), `QR image src contains session id (${img.src})`);
    assertEqual(app.el('refreshQrBtn').disabled, false, 'refresh button enabled after start');
    assert(app.el('resultTitle').textContent.includes('请扫码登录'), 'running title shown');

    // 第一次 status 仍在飞：即使推进多个轮询周期，也不应再发新的 status（串行）。
    await app.advance(1600 * 5);
    assertEqual(app.fetchCallsNamed('status').length, 1, 'no overlapping status poll while first is in flight');

    pendingStatus.resolve({
        status: 'success',
        data: sessionState({ reason: 'await_confirm', next_action: 'confirm_on_phone', message: '已扫码，请在手机上确认登录' }),
    });
    await app.flush();
    assert(app.el('resultTitle').textContent.includes('已扫码，请在手机上确认'), 'await_confirm title shown after scanned poll');
    assert(app.el('status').textContent.includes('已扫码，请在手机上确认登录'), 'await_confirm hint shown');

    await app.advance(1600);
    assertEqual(app.fetchCallsNamed('status').length, 2, 'polling continues after scanned (2nd status await_confirm)');
    assertEqual(app.el('stageBadge').textContent, '进行中', 'still running while await_confirm');
    await app.advance(1600);
    assertEqual(app.fetchCallsNamed('status').length, 3, 'polling continues after scanned until completed');
    assertEqual(app.el('stageBadge').textContent, '已完成', 'completed badge shown');
    assertEqual(app.el('resultTitle').textContent, '登录成功：Alice', 'completed title with account');
    assertEqual(app.locationAssigns.length, 0, 'redirect waits 1s');

    await app.advance(1000);
    assertEqual(app.locationAssigns.length, 1, 'redirects to library once after completion');
    assertEqual(app.locationAssigns[0], '/tianyi/library', 'redirect target');
    const statusAfterComplete = app.fetchCallsNamed('status').length;
    await app.advance(1600 * 4);
    assertEqual(app.fetchCallsNamed('status').length, statusAfterComplete, 'polling stops after completion');
    assertEqual(app.locationAssigns.length, 1, 'redirect only once');
    assertEqual(app.fetchCallsNamed('stop').length, 0, 'bridge never calls /qr/stop');
}

async function scenarioHiddenPausesPollingWithoutStoppingSession() {
    let statusIndex = 0;
    const app = createBridge({
        check: async () => checkOk(false),
        start: async () => startOk(),
        status: async () => {
            statusIndex += 1;
            return { status: 'success', data: sessionState({ message: `poll-${statusIndex}` }) };
        },
    });
    await flush();
    const baseline = app.fetchCallsNamed('status').length;
    assert(baseline >= 1, 'initial poll happened');

    app.emitVisibility(true);
    await app.advance(1600 * 5);
    assertEqual(app.fetchCallsNamed('status').length, baseline, 'polling paused while page hidden');
    assertEqual(app.fetchCallsNamed('stop').length, 0, 'hidden page does NOT stop backend QR session');
    assertEqual(app.el('stageBadge').textContent, '进行中', 'still running after hide');

    app.emitVisibility(false);
    await app.flush();
    const afterVisible = app.fetchCallsNamed('status').length;
    assert(afterVisible > baseline, 'polling resumes immediately when page visible again');
    await app.advance(1600);
    assert(app.fetchCallsNamed('status').length > afterVisible, 'polling continues after resume');
    assertEqual(app.fetchCallsNamed('start').length, 1, 'no restart of QR session on visibility resume');
    assertEqual(app.el('stageBadge').textContent, '进行中', 'session still running after resume');
    assertEqual(app.fetchCallsNamed('stop').length, 0, 'still no /qr/stop');
}

async function scenarioPagehideDoesNotStopSession() {
    const app = createBridge({
        check: async () => checkOk(false),
        start: async () => startOk(),
        status: async () => ({ status: 'success', data: sessionState() }),
    });
    await flush();
    app.emitWindow('pagehide');
    app.emitWindow('beforeunload');
    await app.flush();
    await app.advance(1600 * 2);
    assertEqual(app.fetchCallsNamed('stop').length, 0, 'pagehide/beforeunload do not stop backend QR session');
}

async function scenarioPollFailuresNoticeAndRecovery() {
    let statusIndex = 0;
    const app = createBridge({
        check: async () => checkOk(false),
        start: async () => startOk(),
        status: async () => {
            statusIndex += 1;
            if (statusIndex <= 3) throw new Error('network down');
            return completeState('Alice');
        },
    });
    await flush();
    // 初始 status 立即失败（1），之后由定时器驱动。
    await app.advance(1600);
    await app.advance(1600);
    assertEqual(app.fetchCallsNamed('status').length, 3, 'three failed polls issued');
    assert(app.el('status').textContent.includes('状态查询失败，正在重试'), 'retry notice shown at threshold');
    assertEqual(app.el('stageBadge').textContent, '进行中', 'transient failures do not mark session failed');
    assertEqual(app.fetchCallsNamed('stop').length, 0, 'no stop on transient failures');

    await app.advance(1600);
    assertEqual(app.el('stageBadge').textContent, '已完成', 'recovers when next poll succeeds');
    await app.advance(1000);
    assertEqual(app.locationAssigns[0], '/tianyi/library', 'redirects after recovered completion');
}

async function scenarioStartFailureAndRefreshGuard() {
    let startIndex = 0;
    const pendingStart = deferred();
    const app = createBridge({
        check: async () => checkOk(false),
        start: async () => {
            startIndex += 1;
            if (startIndex === 1) return { status: 'error', message: '二维码会话启动失败（模拟）' };
            if (startIndex === 2) return pendingStart.promise;
            return startOk();
        },
        status: async () => ({ status: 'success', data: sessionState() }),
    });
    await flush();
    assertEqual(app.fetchCallsNamed('start').length, 1, 'initial start attempted');
    assertEqual(app.el('stageBadge').textContent, '失败', 'start failure marks failed');
    assertEqual(app.el('resultTitle').textContent, '启动失败', 'start failure title');
    assertEqual(app.el('refreshQrBtn').disabled, false, 'refresh button re-enabled after start failure');
    assertEqual(app.fetchCallsNamed('status').length, 0, 'no polling after start failure');

    // 点「刷新二维码」两次（start 在飞）：只能发一次新的 start。
    app.el('refreshQrBtn').dispatch('click');
    app.el('refreshQrBtn').dispatch('click');
    assertEqual(startIndex, 2, 'rapid double refresh issues one start');
    await flush();
    pendingStart.resolve(startOk());
    await app.flush();
    assertEqual(app.el('stageBadge').textContent, '进行中', 'second start succeeds and resumes polling');
    assert(app.el('qrImage').src.includes('session_id=S1'), 'QR image updated after retried start');
}

async function scenarioQrImageErrorShowsHint() {
    let statusIndex = 0;
    const app = createBridge({
        check: async () => checkOk(false),
        start: async () => startOk(),
        status: async () => {
            statusIndex += 1;
            return { status: 'success', data: sessionState({ message: `poll-${statusIndex}` }) };
        },
    });
    await flush();
    const img = app.el('qrImage');
    img.hidden = true; // 模拟浏览器解码失败时隐藏破图
    img.dispatch('error');
    assertEqual(img.hidden, true, 'broken image hidden');
    assertEqual(app.el('qrPlaceholder').hidden, false, 'placeholder shown');
    assert(app.el('qrPlaceholder').textContent.includes('二维码加载失败'), 'actionable placeholder text shown');
    assert(app.el('status').textContent.includes('二维码图片加载失败'), 'status explains image failure');
    await app.advance(1600);
    // 下一次成功 poll 仍带 image_url：updateQrImage 重新显示图片（允许重试加载）。
    assertEqual(img.hidden, false, 'later state with image_url retries showing image');
}

async function main() {
    await scenarioBootstrapWaitingSerialPollingAndComplete();
    console.log('PASS bridge bootstrap + serial polling + await_confirm + complete/redirect');
    await scenarioHiddenPausesPollingWithoutStoppingSession();
    console.log('PASS visibility hidden pauses polling without stopping session; visible resumes');
    await scenarioPagehideDoesNotStopSession();
    console.log('PASS pagehide/beforeunload do not stop session');
    await scenarioPollFailuresNoticeAndRecovery();
    console.log('PASS bridge poll failure notice + recovery');
    await scenarioStartFailureAndRefreshGuard();
    console.log('PASS bridge start failure/retry + refresh double-click guard');
    await scenarioQrImageErrorShowsHint();
    console.log('PASS bridge QR image error hint');
    console.log(`LOGIN_BRIDGE_UI_HARNESS_OK checks=${checks}`);
}

main().catch((error) => {
    console.error(error && error.stack ? error.stack : error);
    process.exitCode = 1;
});
