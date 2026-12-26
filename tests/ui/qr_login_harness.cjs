#!/usr/bin/env node
'use strict';

/**
 * QAM 原生扫码登录面板（Quark / Xunlei QrLoginPanel）离线 UI harness。
 *
 * 与 link_health_harness.cjs 同款：不依赖浏览器 / Decky 运行时，用仓库的
 * TypeScript 把 src/index.tsx 转成 CommonJS，mock react hooks / jsx-runtime /
 * i18n / DFL / Decky api，真正挂载 QrLoginPanel 并驱动 start/poll/cancel 返回值。
 *
 * 覆盖：
 *  1. waiting → scanned → success 继续轮询；成功后 onSuccess 只调一次、停止轮询、
 *     成功文案带 account；成功后不显示取消按钮。
 *  2. 单次轮询失败不杀二维码：显示重试提示、保留二维码、继续轮询并最终成功。
 *  3. 连续轮询失败达到阈值后进入 failed、停止轮询、清空二维码。
 *  4. 轮询超时值覆盖后端最坏耗时（>= 30s）且超时后按重试处理（不是直接失败）。
 *  5. 取消期间禁用「扫码登录」，取消结果不被新 start 覆盖 / 不误覆盖新二维码。
 *  6. 快速双击「扫码登录」只发一次 startCall。
 *  7. 旧 poll 的迟到 success 不覆盖新 start、不触发 onSuccess。
 *  8. 扫码会话丢失（poll 返回 idle）时：此前未登录且 logged_in=true → 视为成功恢复；
 *     否则提示会话失效而不是静默回到 idle。
 *  9. 卸载后迟到的成功结果不触发 onSuccess。
 *
 * 运行：node tests/ui/qr_login_harness.cjs
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SOURCE_PATH = path.join(REPO_ROOT, 'src', 'index.tsx');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

const EXPORT_NAMES = [
    'QrLoginPanel',
    'QR_LOGIN_POLL_TIMEOUT_MS',
    'QR_LOGIN_POLL_FAILURE_LIMIT',
    'QR_LOGIN_POLL_INTERVAL_MS',
];
const INSTRUMENTED_SOURCE = `${SOURCE}\n\nexport { ${EXPORT_NAMES.join(', ')} };\n`;

function resolveTypeScript() {
    const candidates = [];
    if (process.env.FDC_TYPESCRIPT_PATH) candidates.push(process.env.FDC_TYPESCRIPT_PATH);
    candidates.push(path.join(REPO_ROOT, 'node_modules', 'typescript'));
    try {
        const pnpmDir = path.join(REPO_ROOT, 'node_modules', '.pnpm');
        for (const entry of fs.readdirSync(pnpmDir)) {
            if (entry.startsWith('typescript@')) candidates.push(path.join(pnpmDir, entry, 'node_modules', 'typescript'));
        }
    } catch { /* ignore */ }
    candidates.push('/tmp/fdc-build/node_modules/typescript');
    candidates.push('/private/tmp/fdc-build/node_modules/typescript');
    for (const candidate of candidates) {
        try {
            const ts = require(candidate);
            if (ts && typeof ts.transpileModule === 'function') return ts;
        } catch { /* try next */ }
    }
    throw new Error('Unable to resolve the "typescript" package for the QR login harness');
}

function buildModuleCode() {
    const ts = resolveTypeScript();
    const compiled = ts.transpileModule(INSTRUMENTED_SOURCE, {
        fileName: SOURCE_PATH,
        reportDiagnostics: true,
        compilerOptions: {
            target: ts.ScriptTarget.ES2020,
            module: ts.ModuleKind.CommonJS,
            jsx: ts.JsxEmit.ReactJSX,
            esModuleInterop: true,
            allowJs: true,
        },
    });
    const errors = (compiled.diagnostics || []).filter((diag) => diag.category === ts.DiagnosticCategory.Error);
    if (errors.length) {
        const text = errors.map((diag) => ts.flattenDiagnosticMessageText(diag.messageText, '\n')).join('\n');
        throw new Error(`src/index.tsx transpile failed:\n${text}`);
    }
    return compiled.outputText;
}

const MODULE_CODE = buildModuleCode();

// QrLoginPanel 的轮询定时器用的是裸 setTimeout（不是 window.setTimeout）；
// 必须同时接管 global 定时器，才能让 harness 立即驱动轮询。
const REAL_SET_TIMEOUT = global.setTimeout;
const REAL_CLEAR_TIMEOUT = global.clearTimeout;

let checks = 0;
function assert(condition, message) {
    if (!condition) throw new Error(`ASSERT FAILED: ${message}`);
    checks += 1;
}
function assertEqual(actual, expected, message) {
    if (actual !== expected) throw new Error(`ASSERT FAILED: ${message} (expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)})`);
    checks += 1;
}

// ---------------------------------------------------------------------------
// mocks / hooks runtime（与 link_health_harness.cjs 同款）
// ---------------------------------------------------------------------------

function ok(data) {
    return { status: 'success', message: (data && data.message) || '', data: data || {} };
}
function fail(message) {
    return { status: 'error', message: message || 'failed', data: {} };
}
function deferred() {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
}

function makeI18nStub() {
    return {
        getLanguage: () => 'zh',
        hasLanguage: () => true,
        setLanguage: () => {},
        translateString: (value) => String(value === undefined || value === null ? '' : value),
        useI18nRoot: (ref) => ref || { current: null },
        useLanguage: () => 'zh',
    };
}

function makeJsxRuntime() {
    const Fragment = Symbol('FDC_FRAGMENT');
    const make = (type, props, key) => ({
        __fdcElement: true,
        type,
        key: key === undefined ? null : key,
        props: props || {},
    });
    return { jsx: make, jsxs: make, Fragment };
}

function makeReact(hookBridge) {
    class Component {
        constructor(props) { this.props = props || {}; this.state = {}; }
        setState(update) {
            const patch = typeof update === 'function' ? update(this.state, this.props) : update;
            this.state = Object.assign({}, this.state, patch || {});
        }
        forceUpdate() {}
    }
    return {
        __esModule: true,
        Component,
        Fragment: Symbol('FDC_REACT_FRAGMENT'),
        createContext: (value) => ({ _value: value, Provider: Symbol('Provider'), Consumer: Symbol('Consumer') }),
        createElement: () => null,
        useState: (initial) => hookBridge.current.useState(initial),
        useRef: (initial) => hookBridge.current.useRef(initial),
        useCallback: (fn, deps) => hookBridge.current.useCallback(fn, deps),
        useMemo: (fn, deps) => hookBridge.current.useMemo(fn, deps),
        useEffect: (fn, deps) => hookBridge.current.useEffect(fn, deps),
        useLayoutEffect: (fn, deps) => hookBridge.current.useEffect(fn, deps),
    };
}

function depsChanged(previous, next) {
    if (!previous || !next) return true;
    if (previous.length !== next.length) return true;
    for (let index = 0; index < previous.length; index += 1) {
        if (!Object.is(previous[index], next[index])) return true;
    }
    return false;
}

function createRuntime(component, initialProps, hookBridge) {
    const hooks = [];
    let cursor = 0;
    let pendingEffects = [];
    let scheduled = false;
    let unmounted = false;
    let tree = null;
    let renders = 0;
    let currentProps = initialProps || {};

    function scheduleRender() {
        if (unmounted || scheduled) return;
        scheduled = true;
        queueMicrotask(() => {
            scheduled = false;
            if (!unmounted) render();
        });
    }

    const hookApi = {
        useState(initial) {
            const index = cursor;
            cursor += 1;
            if (!hooks[index]) {
                hooks[index] = { kind: 'state', value: typeof initial === 'function' ? initial() : initial };
            }
            const hook = hooks[index];
            if (hook.kind !== 'state') throw new Error('hook order mismatch (useState)');
            const setState = (next) => {
                if (unmounted) return;
                const value = typeof next === 'function' ? next(hook.value) : next;
                if (Object.is(value, hook.value)) return;
                hook.value = value;
                scheduleRender();
            };
            return [hook.value, setState];
        },
        useRef(initial) {
            const index = cursor;
            cursor += 1;
            if (!hooks[index]) hooks[index] = { kind: 'ref', current: initial };
            if (hooks[index].kind !== 'ref') throw new Error('hook order mismatch (useRef)');
            return hooks[index];
        },
        useCallback(fn, deps) {
            const index = cursor;
            cursor += 1;
            const hook = hooks[index];
            if (!hook || hook.kind !== 'callback' || depsChanged(hook.deps, deps)) {
                hooks[index] = { kind: 'callback', fn, deps };
            }
            return hooks[index].fn;
        },
        useMemo(factory, deps) {
            const index = cursor;
            cursor += 1;
            const hook = hooks[index];
            if (!hook || hook.kind !== 'memo' || depsChanged(hook.deps, deps)) {
                hooks[index] = { kind: 'memo', value: factory(), deps };
            }
            return hooks[index].value;
        },
        useEffect(effect, deps) {
            const index = cursor;
            cursor += 1;
            const hook = hooks[index];
            if (!hook) {
                const created = { kind: 'effect', deps, cleanup: null };
                hooks[index] = created;
                pendingEffects.push({ hook: created, effect });
                return;
            }
            if (hook.kind !== 'effect') throw new Error('hook order mismatch (useEffect)');
            if (depsChanged(hook.deps, deps)) {
                hook.deps = deps;
                pendingEffects.push({ hook, effect });
            }
        },
    };

    function render() {
        if (unmounted) return;
        cursor = 0;
        pendingEffects = [];
        const previousBridge = hookBridge.current;
        hookBridge.current = hookApi;
        try {
            tree = component(currentProps);
            renders += 1;
        }
        finally {
            hookBridge.current = previousBridge;
        }
        const toRun = pendingEffects;
        pendingEffects = [];
        for (const entry of toRun) {
            if (entry.hook.cleanup) {
                try { entry.hook.cleanup(); } catch { /* ignore cleanup failures */ }
                entry.hook.cleanup = null;
            }
            const cleanup = entry.effect();
            entry.hook.cleanup = typeof cleanup === 'function' ? cleanup : null;
        }
    }

    const runtime = {
        get tree() { return tree; },
        get renders() { return renders; },
        get unmounted() { return unmounted; },
        setProps(nextProps) {
            currentProps = nextProps || {};
            if (!unmounted) scheduleRender();
        },
        forceRender() {
            if (!unmounted) render();
        },
        unmount() {
            if (unmounted) return;
            unmounted = true;
            scheduled = false;
            for (const hook of hooks) {
                if (hook && hook.kind === 'effect' && hook.cleanup) {
                    try { hook.cleanup(); } catch { /* ignore */ }
                    hook.cleanup = null;
                }
            }
        },
        render,
    };
    return runtime;
}

async function settle(runtimes, maxTicks = 80) {
    let quiet = 0;
    let lastTotal = -1;
    for (let tick = 0; tick < maxTicks; tick += 1) {
        await new Promise((resolve) => REAL_SET_TIMEOUT(resolve, 0));
        const total = runtimes.reduce((sum, runtime) => sum + (runtime ? runtime.renders : 0), 0);
        if (total === lastTotal) {
            quiet += 1;
            if (quiet >= 4) return;
        }
        else {
            quiet = 0;
            lastTotal = total;
        }
    }
}

// ---------------------------------------------------------------------------
// tree helpers
// ---------------------------------------------------------------------------

function isElement(node) {
    return Boolean(node && typeof node === 'object' && node.__fdcElement === true);
}
function textOf(node) {
    if (node === null || node === undefined || node === false || node === true) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(textOf).join('');
    if (isElement(node)) return textOf(node.props ? node.props.children : null);
    return '';
}
function hasText(tree, needle) {
    return textOf(tree).includes(needle);
}
function findAllElements(node, predicate, out) {
    const result = out || [];
    if (Array.isArray(node)) {
        for (const child of node) findAllElements(child, predicate, result);
        return result;
    }
    if (!isElement(node)) return result;
    if (predicate(node)) result.push(node);
    findAllElements(node.props ? node.props.children : null, predicate, result);
    return result;
}
function buttonLabel(node) {
    return textOf(node).trim();
}
function buttons(runtime) {
    return findAllElements(runtime.tree, (node) => node.type && node.type.__dfl === 'DialogButton');
}
function buttonByText(runtime, needle) {
    return buttons(runtime).find((node) => buttonLabel(node).includes(needle)) || null;
}
function startButton(runtime) {
    return buttons(runtime).find((node) => buttonLabel(node) === '扫码登录' || buttonLabel(node) === '获取中...') || null;
}
function cancelButton(runtime) {
    return buttons(runtime).find((node) => buttonLabel(node).includes('取消')) || null;
}
function images(runtime) {
    return findAllElements(runtime.tree, (node) => node.type === 'img');
}
function click(app, node) {
    assert(isElement(node), 'click target is not an element');
    assert(node.props.disabled !== true, `clicked disabled button: ${buttonLabel(node) || node.type}`);
    assert(typeof node.props.onClick === 'function', `element has no onClick: ${buttonLabel(node)}`);
    const result = node.props.onClick({});
    if (result && typeof result.then === 'function') result.catch(() => {});
    return result;
}
function callsNamed(app, name) {
    return app.calls.filter((entry) => entry.name === name);
}
function callCount(app, name) {
    return callsNamed(app, name).length;
}

// ---------------------------------------------------------------------------
// app factory
// ---------------------------------------------------------------------------

function createApp(handlers) {
    const app = {
        calls: [],
        toasts: [],
        handlers: Object.assign({}, handlers || {}),
        hookBridge: { current: null },
        windowTimeouts: [],
        // 轮询定时器（1.8s）在 harness 里立即触发，避免每个场景真等 1.8s。
        instantTimeoutDelays: new Set([1800]),
    };
    const dflBase = {
        showModal() { return { Close() {} }; },
        ButtonItem: { __dfl: 'ButtonItem' },
        ConfirmModal: { __dfl: 'ConfirmModal' },
        DialogButton: { __dfl: 'DialogButton' },
        DialogCheckbox: { __dfl: 'DialogCheckbox' },
        Dropdown: { __dfl: 'Dropdown' },
        Focusable: { __dfl: 'Focusable' },
        Navigation: { NavigateBack() {}, NavigateToExternalWeb() {}, NavigateToLibraryTab() {} },
        PanelSection: { __dfl: 'PanelSection' },
        PanelSectionRow: { __dfl: 'PanelSectionRow' },
        Router: { CloseSideMenus() {}, NavigateToLibraryTab() {} },
        SliderField: { __dfl: 'SliderField' },
        Tabs: { __dfl: 'Tabs' },
        TextField: { __dfl: 'TextField' },
        ToggleField: { __dfl: 'ToggleField' },
        gamepadTabbedPageClasses: {},
        staticClasses: {},
    };
    app.dfl = new Proxy(dflBase, {
        get(target, prop) {
            if (!(prop in target)) target[prop] = { __dfl: String(prop) };
            return target[prop];
        },
    });

    const api = {
        _version: 2,
        callable(name) {
            return async (...args) => {
                app.calls.push({ name, args });
                const handler = app.handlers[name];
                if (typeof handler === 'function') return await handler(...args);
                return ok({});
            };
        },
        routerHook: { addRoute() {}, removeRoute() {} },
        openFilePicker: async () => null,
        toaster: { toast: (options) => app.toasts.push(options || {}) },
    };
    app.api = api;

    const windowMock = {
        setTimeout: (fn, ms, ...args) => {
            app.windowTimeouts.push(Number(ms));
            const delay = app.instantTimeoutDelays.has(Number(ms)) ? 0 : ms;
            return REAL_SET_TIMEOUT(fn, delay, ...args);
        },
        clearTimeout: (id) => REAL_CLEAR_TIMEOUT(id),
        setInterval: (fn, ms, ...args) => setInterval(fn, app.instantTimeoutDelays.has(Number(ms)) ? 0 : ms, ...args),
        clearInterval: (id) => clearInterval(id),
        requestAnimationFrame: (fn) => REAL_SET_TIMEOUT(() => fn(Date.now()), 0),
        cancelAnimationFrame: (id) => REAL_CLEAR_TIMEOUT(id),
        addEventListener() {},
        removeEventListener() {},
        location: { href: '' },
        open() {},
        SteamClient: {},
        __DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit: { connect: () => api },
    };
    const documentMock = {
        hidden: false,
        visibilityState: 'visible',
        hasFocus: () => true,
        addEventListener() {},
        removeEventListener() {},
        getElementById: () => null,
        createElement: () => ({ style: {}, setAttribute() {}, appendChild() {}, remove() {} }),
        head: { appendChild() {} },
        body: { appendChild() {} },
        querySelectorAll: () => [],
    };

    global.DFL = app.dfl;
    global.window = windowMock;
    global.document = documentMock;
    global.setTimeout = windowMock.setTimeout;
    global.clearTimeout = windowMock.clearTimeout;

    const react = makeReact(app.hookBridge);
    const jsxRuntime = makeJsxRuntime();
    const i18nStub = makeI18nStub();
    const moduleObject = { exports: {} };
    function mockRequire(specifier) {
        if (specifier === 'react') return react;
        if (specifier === 'react/jsx-runtime') return jsxRuntime;
        if (specifier === './i18n') return i18nStub;
        throw new Error(`Unexpected module require in harness: ${specifier}`);
    }
    const moduleFunction = new Function('exports', 'require', 'module', '__filename', '__dirname', MODULE_CODE);
    moduleFunction(moduleObject.exports, mockRequire, moduleObject, SOURCE_PATH, path.dirname(SOURCE_PATH));
    app.mod = moduleObject.exports;
    assert(app.mod && typeof app.mod.QrLoginPanel === 'function', 'module exports QrLoginPanel');
    return app;
}

function mount(app, props) {
    // 与 QuarkLoginSection 一致：把 callable 代理作为 startCall/pollCall/cancelCall 传进来。
    const callableProps = {
        appLabel: '夸克 App',
        startCall: app.api.callable('start_quark_qr_login'),
        pollCall: app.api.callable('poll_quark_qr_login'),
        cancelCall: app.api.callable('cancel_quark_qr_login'),
    };
    const runtime = createRuntime(app.mod.QrLoginPanel, Object.assign(callableProps, props || {}), app.hookBridge);
    runtime.render();
    return runtime;
}

function waiting(extra) {
    return Object.assign({
        provider: 'quark',
        stage: 'waiting',
        message: '请使用手机夸克 App 扫码登录',
        qr_svg: 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=',
        account: '',
        expires_at: 1797000000,
        poll_interval: 1.8,
        logged_in: false,
        user_account: '',
    }, extra || {});
}
function success(extra) {
    return Object.assign({
        stage: 'success',
        message: '夸克网盘登录成功',
        qr_svg: '',
        account: 'Alice',
        expires_at: 0,
        logged_in: true,
        user_account: 'Alice',
    }, extra || {});
}

// ---------------------------------------------------------------------------
// scenarios
// ---------------------------------------------------------------------------

async function scenarioScannedKeepsPollingAndAccountShown() {
    let pollIndex = 0;
    const scannedPause = deferred();
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting()),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return ok(waiting({ stage: 'scanned', message: '已扫码，请在手机上确认登录', account: '' }));
            if (pollIndex === 2) return scannedPause.promise;
            return ok(success());
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);

    assertEqual(callCount(app, 'start_quark_qr_login'), 1, 'start called once');
    assertEqual(pollIndex, 2, `scanned must keep polling (poll count ${pollIndex})`);
    assert(hasText(runtime.tree, '已扫码'), 'scanned message rendered while waiting for confirmation');
    assertEqual(images(runtime).length, 1, 'QR stays visible on scanned');
    assert(cancelButton(runtime), 'cancel button visible on scanned');
    assertEqual(app.successCalls || 0, 0, 'onSuccess not called before confirmation');

    scannedPause.resolve(ok(waiting({ stage: 'waiting', message: '等待确认' })));
    await settle([runtime]);
    assert(pollIndex >= 3, `polling continues after scanned (poll count ${pollIndex})`);
    assertEqual(app.successCalls || 0, 1, 'onSuccess called exactly once on success');
    assert(hasText(runtime.tree, '夸克网盘登录成功'), 'success message rendered');
    assert(hasText(runtime.tree, 'Alice'), 'success account rendered for Quark success payload');
    assertEqual(cancelButton(runtime), null, 'no cancel button after success');
    const pollsAfterSuccess = pollIndex;
    await settle([runtime]);
    assertEqual(pollIndex, pollsAfterSuccess, 'polling stops after success');
    assert(hasText(runtime.tree, '扫码登录'), 'start button available again after success');
}

async function scenarioTransientPollFailureRetries() {
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting()),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) throw new Error('network down');
            if (pollIndex === 2) return ok(waiting({ message: '等待扫码' }));
            return ok(success());
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);

    assert(pollIndex >= 3, `transient failure must be retried (poll count ${pollIndex})`);
    assertEqual(app.successCalls || 0, 1, 'login eventually succeeds after one transient failure');
    assert(hasText(runtime.tree, 'Alice'), 'account shown after recovered success');
}

async function scenarioTransientFailureKeepsQrVisible() {
    const firstPoll = deferred();
    const secondPoll = deferred();
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting()),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return firstPoll.promise;
            if (pollIndex === 2) return secondPoll.promise;
            return ok(success());
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);
    firstPoll.reject(new Error('temporary timeout'));
    await settle([runtime]);

    assertEqual(pollIndex, 2, 'failure retry is in flight');
    assertEqual(images(runtime).length, 1, 'QR image stays visible while retrying');
    assert(hasText(runtime.tree, '扫码状态查询失败，正在重试...'), 'retry hint shown after transient failure');
    assert(startButton(runtime), 'start button remains visible (not terminal failed state)');
    assert(cancelButton(runtime), 'cancel button remains visible while retrying');
    secondPoll.resolve(ok(success()));
    await settle([runtime]);
    assertEqual(app.successCalls || 0, 1, 'success after retry');
    assert(hasText(runtime.tree, 'Alice'), 'account shown after retry success');
}

async function scenarioConsecutiveFailuresReachLimit() {
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting()),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            throw new Error('network down');
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => {} });
    click(app, startButton(runtime));
    await settle([runtime]);

    const limit = app.mod.QR_LOGIN_POLL_FAILURE_LIMIT;
    assert(Number.isInteger(limit) && limit >= 2 && limit <= 5, `failure limit sane (${limit})`);
    assertEqual(pollIndex, limit, `polling stops after ${limit} consecutive failures`);
    assert(hasText(runtime.tree, '扫码状态轮询失败，请重试'), 'terminal failure message shown after limit');
    assertEqual(images(runtime).length, 0, 'QR image cleared after terminal failure');
    assert(startButton(runtime) && startButton(runtime).props.disabled === false, 'start button re-enabled after terminal failure');
}

async function scenarioTimeoutCoversBackendExchange() {
    const pending = deferred();
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting()),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return pending.promise;
            return ok(success());
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    app.instantTimeoutDelays.add(30000);
    app.instantTimeoutDelays.add(45000);
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);

    const pollTimeout = app.windowTimeouts.find((ms) => ms >= 30000 && ms !== 25000);
    assert(Boolean(pollTimeout), `poll timeout must cover backend success exchange (got ${app.windowTimeouts.join(',')})`);
    assert(pollIndex >= 2, `timeout is treated as transient failure and retried (poll count ${pollIndex})`);
    assertEqual(app.successCalls || 0, 1, 'login succeeds after a transient poll timeout');
}

async function scenarioDoubleStartOnlyOnce() {
    const pending = deferred();
    const pollHold = deferred();
    let startIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => {
            startIndex += 1;
            return pending.promise;
        },
        poll_quark_qr_login: async () => pollHold.promise,
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => {} });
    const button = startButton(runtime);
    click(app, button);
    click(app, button);
    assertEqual(startIndex, 1, 'double-click start must only issue one startCall');
    await settle([runtime]);
    assert(!hasText(runtime.tree, '二维码生成失败，请重试'), 'starting state must not render the QR failure text');
    assert(hasText(runtime.tree, '正在获取二维码...'), 'starting state shows the loading message');
    pending.resolve(ok(waiting()));
    await settle([runtime]);
    assert(hasText(runtime.tree, '请使用手机夸克 App 扫码登录'), 'QR shown after start resolves');
    assertEqual(images(runtime).length, 1, 'QR image shown after start resolves');
    runtime.unmount();
    pollHold.resolve(ok(waiting()));
}

async function scenarioCancelGuardsNewStart() {
    const cancelPending = deferred();
    const pollHold = deferred();
    let startIndex = 0;
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => {
            startIndex += 1;
            return ok(waiting({ message: startIndex === 1 ? 'old qr' : 'new qr' }));
        },
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return ok(waiting({ stage: 'scanned', message: '已扫码' }));
            return pollHold.promise;
        },
        cancel_quark_qr_login: async () => cancelPending.promise,
    });
    const runtime = mount(app, { onSuccess: () => {} });
    click(app, startButton(runtime));
    await settle([runtime]);
    assertEqual(startIndex, 1, 'first start done');

    click(app, cancelButton(runtime));
    await settle([runtime]);
    const startAfterCancelClick = startButton(runtime);
    assert(startAfterCancelClick, 'start button present while cancelling');
    assertEqual(startAfterCancelClick.props.disabled, true, 'start is disabled while cancel RPC is in flight');
    // 即便绕过 disabled 直接触发 onClick，ref 守卫也必须挡住 start。
    const blockedStart = startAfterCancelClick.props.onClick({});
    if (blockedStart && typeof blockedStart.then === 'function') blockedStart.catch(() => {});
    assertEqual(startIndex, 1, 'start ignored while cancelling');
    assert(hasText(runtime.tree, '取消中'), 'cancel progress label shown while cancelling');
    cancelPending.resolve(ok({ stage: 'idle' }));
    await settle([runtime]);
    assertEqual(cancelButton(runtime), null, 'cancel button gone after cancel completes');
    assertEqual(startButton(runtime).props.disabled, false, 'start enabled after cancel completes');
}

async function scenarioCancelThenRestartStaysNewSession() {
    const cancelPending = deferred();
    const pollHold = deferred();
    let startIndex = 0;
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => {
            startIndex += 1;
            return ok(waiting({ message: startIndex === 1 ? 'old qr' : 'new qr' }));
        },
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return ok(waiting({ stage: 'scanned', message: 'old scanned' }));
            return pollHold.promise;
        },
        cancel_quark_qr_login: async () => cancelPending.promise,
    });
    const runtime = mount(app, { onSuccess: () => {} });
    click(app, startButton(runtime));
    await settle([runtime]);
    click(app, cancelButton(runtime));
    cancelPending.resolve(ok({ stage: 'idle' }));
    await settle([runtime]);
    click(app, startButton(runtime));
    await settle([runtime]);
    assertEqual(startIndex, 2, 'new start issued after cancel completes');
    assert(hasText(runtime.tree, 'new qr'), 'new QR is shown');
    runtime.unmount();
}

async function scenarioStalePollCannotOverrideNewStart() {
    const oldPoll = deferred();
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting({ message: 'qr session' })),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return oldPoll.promise;
            return ok(success({ account: 'NewUser', message: '夸克网盘登录成功' }));
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);
    assertEqual(pollIndex, 1, 'first poll pending');

    // 重新点「扫码登录」：旧 poll 仍悬挂；新 start 返回新二维码，新会话必须继续轮询，
    // 不能因为旧会话的 pollBusy 还在就永远不再发 poll。
    click(app, startButton(runtime));
    await settle([runtime]);
    assertEqual(callCount(app, 'start_quark_qr_login'), 2, 'second start issued while old poll pending');
    assert(pollIndex >= 2, `new session continues polling despite old in-flight poll (poll count ${pollIndex})`);
    assertEqual(app.successCalls || 0, 1, 'new session success triggers onSuccess once');
    assert(hasText(runtime.tree, 'NewUser'), 'new session account rendered');
    oldPoll.resolve(ok(success({ account: 'OldUser' })));
    await settle([runtime]);
    assertEqual(app.successCalls || 0, 1, 'stale success from previous poll must not trigger onSuccess again');
    assert(!hasText(runtime.tree, 'OldUser'), 'stale success account not rendered');
    assert(hasText(runtime.tree, 'NewUser'), 'new session success preserved after stale poll resolves');
    runtime.unmount();
}

async function scenarioIdleWithNewLoginRecoversAsSuccess() {
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting({ logged_in: false })),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return ok({ provider: 'quark', stage: 'idle', message: '已登录', logged_in: true, user_account: 'Alice', account: '' });
            return ok(success());
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);

    assertEqual(app.successCalls || 0, 1, 'idle + logged_in after a logged-out start recovers as success');
    assert(hasText(runtime.tree, 'Alice'), 'recovered account shown');
    assertEqual(cancelButton(runtime), null, 'no cancel after recovered success');
}

async function scenarioIdleRecoveryWithoutAccount() {
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting({ logged_in: false })),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            return ok({ provider: 'quark', stage: 'idle', message: '已登录', logged_in: true, user_account: '', account: '' });
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);
    assertEqual(app.successCalls || 0, 1, 'idle + logged_in recovers as success even without account nickname');
    assert(hasText(runtime.tree, '已登录'), 'recovered idle state shows logged-in message');
    runtime.unmount();
}

async function scenarioIdleWithoutLoginShowsExpiredSession() {
    let pollIndex = 0;
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting({ logged_in: false })),
        poll_quark_qr_login: async () => {
            pollIndex += 1;
            return ok({ provider: 'quark', stage: 'idle', message: '未开始夸克扫码登录', logged_in: false, user_account: '', account: '' });
        },
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);

    assertEqual(app.successCalls || 0, 0, 'idle without login is not success');
    assert(hasText(runtime.tree, '扫码会话已失效，请重新获取二维码'), 'lost session shows actionable message');
    assertEqual(images(runtime).length, 0, 'QR hidden after session lost');
}

async function scenarioUnmountIgnoresLateSuccess() {
    const pending = deferred();
    const app = createApp({
        start_quark_qr_login: async () => ok(waiting()),
        poll_quark_qr_login: async () => pending.promise,
        cancel_quark_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mount(app, { onSuccess: () => { app.successCalls = (app.successCalls || 0) + 1; } });
    click(app, startButton(runtime));
    await settle([runtime]);
    runtime.unmount();
    pending.resolve(ok(success()));
    await settle([runtime]);
    assertEqual(app.successCalls || 0, 0, 'late success after unmount must not call onSuccess');
}

async function main() {
    await scenarioScannedKeepsPollingAndAccountShown();
    console.log('PASS waiting → scanned → success keeps polling + account + single onSuccess');
    await scenarioTransientPollFailureRetries();
    await scenarioTransientFailureKeepsQrVisible();
    console.log('PASS transient poll failure retries without dropping the QR');
    await scenarioConsecutiveFailuresReachLimit();
    console.log('PASS consecutive poll failures stop at the limit');
    await scenarioTimeoutCoversBackendExchange();
    console.log('PASS poll timeout covers backend exchange + retry');
    await scenarioDoubleStartOnlyOnce();
    console.log('PASS rapid double start issues only one startCall');
    await scenarioCancelGuardsNewStart();
    await scenarioCancelThenRestartStaysNewSession();
    console.log('PASS cancel disables start; cancel then restart works');
    await scenarioStalePollCannotOverrideNewStart();
    console.log('PASS stale poll cannot override new start');
    await scenarioIdleWithNewLoginRecoversAsSuccess();
    await scenarioIdleRecoveryWithoutAccount();
    await scenarioIdleWithoutLoginShowsExpiredSession();
    console.log('PASS idle poll: success recovery / session-lost message');
    await scenarioUnmountIgnoresLateSuccess();
    console.log('PASS unmount ignores late success');
    console.log(`QR_LOGIN_UI_HARNESS_OK checks=${checks}`);
}

main().catch((error) => {
    console.error(error && error.stack ? error.stack : error);
    process.exitCode = 1;
});
