#!/usr/bin/env node
'use strict';

/**
 * 设置页「百度网盘（扫码登录）」+「天翼云账号扫码入口」离线 UI harness。
 *
 * 与 qr_login_harness.cjs 同款：不依赖浏览器 / Decky 运行时，用 TypeScript 转译
 * src/index.tsx，mock react hooks / jsx-runtime / i18n / DFL / Decky api，真正挂载
 * SettingsPage 并驱动 Baidu QR RPC 返回值。
 *
 * 覆盖：
 *  1. Baidu waiting → scanned → success：scanned 继续轮询；成功刷新 baiduWebLogin/
 *     toast/refreshSettings，收起二维码；不显示连续失败。
 *  2. Baidu 单次/两次轮询失败不终止（阈值 3），第三次成功后恢复。
 *  3. Baidu 连续 3 次轮询失败 → failed 文案且停止轮询。
 *  4. Baidu 轮询超时覆盖后端换 Cookie 的最坏耗时（>= 45s），且超时后继续轮询；
 *     若后端已成功而 success 响应丢失，下一次 poll 的 idle+logged_in 能恢复成功态。
 *  5. Baidu qr_data_url 为空时 qrcode_url 可点：出现「打开二维码链接」并走
 *     openExternalUrl → Navigation.NavigateToExternalWeb。
 *  6. Baidu 开始扫码后点「退出百度网盘」会先取消在飞扫码会话。
 *  7. 快速双击「扫码登录百度网盘」只发一次 start。
 *  8. 天翼云账号：未登录时显示「扫码登录天翼云盘」，点击调用 get_tianyi_login_url
 *     并打开外链；已登录时不显示该按钮。
 *
 * 运行：node tests/ui/baidu_qr_harness.cjs
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SOURCE_PATH = path.join(REPO_ROOT, 'src', 'index.tsx');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

const EXPORT_NAMES = ['SettingsPage', 'BAIDU_QR_POLL_TIMEOUT_MS', 'BAIDU_QR_POLL_FAILURE_LIMIT'];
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
    throw new Error('Unable to resolve the "typescript" package for the Baidu QR harness');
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
const REAL_SET_TIMEOUT = global.setTimeout;
const REAL_CLEAR_TIMEOUT = global.clearTimeout;
const REAL_SET_INTERVAL = global.setInterval;
const REAL_CLEAR_INTERVAL = global.clearInterval;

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
// mocks / hooks runtime（与 qr_login_harness.cjs 同款）
// ---------------------------------------------------------------------------

function ok(data) {
    return { status: 'success', message: (data && data.message) || '', data: data || {} };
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

async function settle(runtimes, maxTicks = 120) {
    let quiet = 0;
    let lastTotal = -1;
    for (let tick = 0; tick < maxTicks; tick += 1) {
        await new Promise((resolve) => REAL_SET_TIMEOUT(resolve, 0));
        const total = runtimes.reduce((sum, runtime) => sum + (runtime ? runtime.renders : 0), 0);
        if (total === lastTotal) {
            quiet += 1;
            if (quiet >= 5) return;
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
    if (isElement(node)) {
        let text = textOf(node.props ? node.props.children : null);
        // DFL.PanelSection/TextField 等把标题放在 title/label prop 上，不在 children 里。
        for (const key of ['title', 'label']) {
            if (node.props && typeof node.props[key] === 'string') text += ' ' + node.props[key];
        }
        return text;
    }
    return '';
}
function hasText(tree, needle) {
    return textOf(tree).includes(needle);
}
// SettingsPage 把各 tab 的 content 通过 props.tabs 传给 DFL.Tabs（不是 children）；
// harness 的 DFL.Tabs 不会真正展开，需要显式遍历 tabs[].content 才能看到账号页控件。
function viewNodes(runtime) {
    const nodes = [runtime.tree];
    const tabsElements = findAllElements(runtime.tree, (node) => node.type && node.type.__dfl === 'Tabs');
    for (const tabsEl of tabsElements) {
        const tabs = Array.isArray(tabsEl.props.tabs) ? tabsEl.props.tabs : [];
        for (const tab of tabs) {
            if (tab && tab.content)
                nodes.push(tab.content);
        }
    }
    return nodes;
}
function viewText(runtime) {
    return viewNodes(runtime).map((node) => textOf(node)).join('\n');
}
function hasViewText(runtime, needle) {
    return viewText(runtime).includes(needle);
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
function allButtons(runtime) {
    const found = [];
    for (const node of viewNodes(runtime)) {
        findAllElements(node, (item) => item.type && (item.type.__dfl === 'ButtonItem' || item.type.__dfl === 'DialogButton'), found);
    }
    return found;
}
function buttonByText(runtime, needle, exact) {
    return allButtons(runtime).find((node) => (exact ? buttonLabel(node) === needle : buttonLabel(node).includes(needle))) || null;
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

function makePanelState(overrides) {
    const base = {
        settings: {
            download_dir: '/tmp/dl',
            install_dir: '/tmp/in',
            split_count: 16,
            page_size: 30,
            auto_delete_package: false,
            auto_install: true,
            auto_restart_steam: false,
            auto_check_updates: true,
            cloud_save_auto_upload: true,
            cloud_save_include_emulators: true,
            catalog_url: '',
            community_nickname: '',
            download_speed_limit: 0,
        },
        login: { logged_in: false, user_account: '', message: '未登录' },
        baidu_login: { logged_in: false, user_account: '', message: '未登录' },
        baidu_openapi_login: { configured: false, logged_in: false, user_account: '', expires_at: 0, message: '未配置' },
        installed: { total: 0, preview: [] },
        tasks: [],
        library_url: '',
        steam_restart: { pending: false },
        catalog_update_notice: {},
        installed_updates: { count: 0, checked: 0, updated_at: 0, message: '' },
    };
    return Object.assign(base, overrides || {});
}

function createApp(handlers) {
    const app = {
        calls: [],
        toasts: [],
        navCalls: [],
        handlers: {},
        hookBridge: { current: null },
        windowTimeouts: [],
        windowIntervals: [],
        instantTimeoutDelays: new Set(),
        instantIntervalDelays: new Set([5000]),
        panelState: makePanelState(),
    };
    const dflBase = {
        showModal() { return { Close() {} }; },
        ButtonItem: { __dfl: 'ButtonItem' },
        ConfirmModal: { __dfl: 'ConfirmModal' },
        DialogButton: { __dfl: 'DialogButton' },
        DialogCheckbox: { __dfl: 'DialogCheckbox' },
        Dropdown: { __dfl: 'Dropdown' },
        Focusable: { __dfl: 'Focusable' },
        Navigation: {
            NavigateBack() {},
            NavigateToExternalWeb: (url) => app.navCalls.push(String(url || '')),
            NavigateToLibraryTab() {},
        },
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

    const defaultHandlers = {
        get_tianyi_panel_state: async () => ok(app.panelState),
        get_tianyi_cloud_save_upload_status: async () => ok({ state: { stage: 'idle', running: false } }),
        get_tianyi_cloud_save_restore_status: async () => ok({ state: { stage: 'idle', running: false } }),
        get_tianyi_storage_options: async () => ok({ options: [] }),
        get_tianyi_login_url: async () => ({ status: 'success', url: 'http://127.0.0.1:19090/tianyi/library/login-bridge?target=cloud' }),
    };
    app.handlers = Object.assign(defaultHandlers, handlers || {});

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

    const windowListeners = {};
    const documentListeners = {};
    const windowMock = {
        setTimeout: (fn, ms, ...args) => {
            app.windowTimeouts.push(Number(ms));
            const delay = app.instantTimeoutDelays.has(Number(ms)) ? 0 : ms;
            return REAL_SET_TIMEOUT(fn, delay, ...args);
        },
        clearTimeout: (id) => REAL_CLEAR_TIMEOUT(id),
        setInterval: (fn, ms, ...args) => {
            app.windowIntervals.push(Number(ms));
            const delay = app.instantIntervalDelays.has(Number(ms)) ? 1 : ms;
            return REAL_SET_INTERVAL(fn, delay, ...args);
        },
        clearInterval: (id) => REAL_CLEAR_INTERVAL(id),
        requestAnimationFrame: (fn) => REAL_SET_TIMEOUT(() => fn(Date.now()), 0),
        cancelAnimationFrame: (id) => REAL_CLEAR_TIMEOUT(id),
        addEventListener(type, fn) {
            if (!windowListeners[type]) windowListeners[type] = [];
            windowListeners[type].push(fn);
        },
        removeEventListener(type, fn) {
            if (windowListeners[type]) windowListeners[type] = windowListeners[type].filter((item) => item !== fn);
        },
        location: { href: '' },
        open() {},
        SteamClient: {},
        __DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit: { connect: () => api },
    };
    const documentMock = {
        hidden: false,
        visibilityState: 'visible',
        hasFocus: () => true,
        addEventListener(type, fn) {
            if (!documentListeners[type]) documentListeners[type] = [];
            documentListeners[type].push(fn);
        },
        removeEventListener(type, fn) {
            if (documentListeners[type]) documentListeners[type] = documentListeners[type].filter((item) => item !== fn);
        },
        getElementById: () => null,
        createElement: () => ({ style: {}, setAttribute() {}, appendChild() {}, remove() {} }),
        head: { appendChild() {} },
        body: { appendChild() {} },
        querySelectorAll: () => [],
    };

    app.emitWindow = (type) => {
        for (const fn of (windowListeners[type] || []).slice()) fn({ type });
    };
    app.emitVisibility = (hidden) => {
        documentMock.hidden = Boolean(hidden);
        documentMock.visibilityState = hidden ? 'hidden' : 'visible';
        for (const fn of (documentListeners.visibilitychange || []).slice()) fn({ type: 'visibilitychange' });
    };
    global.DFL = app.dfl;
    global.window = windowMock;
    global.document = documentMock;
    global.setTimeout = windowMock.setTimeout;
    global.clearTimeout = windowMock.clearTimeout;
    global.setInterval = windowMock.setInterval;
    global.clearInterval = windowMock.clearInterval;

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
    assert(app.mod && typeof app.mod.SettingsPage === 'function', 'module exports SettingsPage');
    return app;
}

function mountSettings(app) {
    const runtime = createRuntime(app.mod.SettingsPage, {}, app.hookBridge);
    runtime.render();
    return runtime;
}

function qrWaiting(extra) {
    return Object.assign({
        stage: 'waiting',
        message: '请用百度 App / 百度网盘 App 扫码登录',
        qr_data_url: 'data:image/png;base64,iVBORw0KGgo=',
        qrcode_url: 'https://passport.baidu.com/qr?sign=demo',
        expires_at: 1797000000,
    }, extra || {});
}
function qrSuccess(extra) {
    return Object.assign({
        stage: 'success',
        message: '百度网盘登录成功',
        logged_in: true,
        user_account: 'Alice',
    }, extra || {});
}

// ---------------------------------------------------------------------------
// scenarios
// ---------------------------------------------------------------------------

async function scenarioSuccessScannedAndRefresh() {
    let pollIndex = 0;
    let loggedIn = false;
    const app = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({
            baidu_login: loggedIn
                ? { logged_in: true, user_account: 'Alice', message: '已登录' }
                : { logged_in: false, user_account: '', message: '未登录' },
        })),
        start_baidu_qr_login: async () => ok(qrWaiting()),
        poll_baidu_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return ok({ stage: 'scanned', message: '已扫码，请在手机上确认登录' });
            loggedIn = true;
            return ok(qrSuccess());
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    assert(hasViewText(runtime, '百度网盘（扫码登录）'), 'Baidu QR section rendered');

    const startBtn = buttonByText(runtime, '扫码登录百度网盘');
    assert(startBtn, 'Baidu QR start button rendered');
    click(app, startBtn);
    await settle([runtime]);

    assertEqual(callCount(app, 'start_baidu_qr_login'), 1, 'Baidu start called once');
    assert(pollIndex >= 2, `Baidu scanned continues polling until success (poll count ${pollIndex})`);
    assert(hasViewText(runtime, '已登录：Alice'), 'baiduWebLogin updated with account after success');
    assert(app.toasts.some((t) => String(t.body || '').includes('百度网盘扫码登录成功')), 'success toast emitted');
    assert(callCount(app, 'get_tianyi_panel_state') >= 2, 'refreshSettings called after success');
    assert(!hasViewText(runtime, '扫码状态连续失败'), 'no failure text on success');
    assert(!hasViewText(runtime, '已扫码，请在手机上确认登录'), 'QR prompt收起 after success');
    runtime.unmount();
}

async function scenarioFailureThresholdAndRecovery() {
    let pollIndex = 0;
    const app = createApp({
        start_baidu_qr_login: async () => ok(qrWaiting()),
        poll_baidu_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex <= 2) throw new Error('network down');
            app.panelState.baidu_login = { logged_in: true, user_account: 'Alice', message: '已登录' };
            return ok(qrSuccess());
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    click(app, buttonByText(runtime, '扫码登录百度网盘'));
    await settle([runtime]);
    assert(pollIndex >= 3, `two transient failures retried then success (poll count ${pollIndex})`);
    assert(hasViewText(runtime, '已登录：Alice'), 'success after transient failures updates login');
    assert(!hasViewText(runtime, '扫码状态连续失败'), 'transient failures do not become terminal');
    runtime.unmount();

    let failPollIndex = 0;
    const app2 = createApp({
        start_baidu_qr_login: async () => ok(qrWaiting()),
        poll_baidu_qr_login: async () => {
            failPollIndex += 1;
            throw new Error('still down');
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime2 = mountSettings(app2);
    await settle([runtime2]);
    click(app2, buttonByText(runtime2, '扫码登录百度网盘'));
    await settle([runtime2]);
    const limit = app2.mod.BAIDU_QR_POLL_FAILURE_LIMIT;
    assertEqual(failPollIndex, limit, `Baidu polling stops after ${limit} consecutive failures`);
    assert(hasViewText(runtime2, '扫码状态连续失败：still down'), 'terminal Baidu failure message shown');
    runtime2.unmount();
}

async function scenarioTimeoutAndIdleRecovery() {
    const slowPoll = deferred();
    let pollIndex = 0;
    let panelLoggedIn = false;
    const app = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({
            baidu_login: panelLoggedIn
                ? { logged_in: true, user_account: 'Alice', message: '已登录' }
                : { logged_in: false, user_account: '', message: '未登录' },
        })),
        start_baidu_qr_login: async () => ok(qrWaiting()),
        poll_baidu_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return slowPoll.promise; // 模拟后端换 Cookie 很慢，前端先超时
            // 后端已成功并清空会话：下一次 poll 收到 idle + logged_in。
            panelLoggedIn = true;
            return ok({ stage: 'idle', message: '已登录', logged_in: true, user_account: 'Alice', account: '' });
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const baiduPollTimeout = app.mod.BAIDU_QR_POLL_TIMEOUT_MS;
    assert(baiduPollTimeout >= 60000, `Baidu poll timeout constant covers ~47s backend worst case (got ${baiduPollTimeout})`);
    // 让旧 15s 与当前超时常量都立即触发（超时本身由 withTimeout 发起）。
    app.instantTimeoutDelays.add(15000);
    app.instantTimeoutDelays.add(baiduPollTimeout);
    const runtime = mountSettings(app);
    await settle([runtime]);
    click(app, buttonByText(runtime, '扫码登录百度网盘'));
    await settle([runtime]);

    const pollTimeout = app.windowTimeouts.find((ms) => ms >= baiduPollTimeout);
    assert(Boolean(pollTimeout), `Baidu poll timeout covers backend exchange (timeouts: ${app.windowTimeouts.join(',')})`);
    assert(pollIndex >= 2, `Baidu retries after timeout (poll count ${pollIndex})`);
    assert(hasViewText(runtime, '已登录：Alice'), 'idle+logged_in after lost success response recovers login state');
    assert(app.toasts.some((t) => String(t.body || '').includes('百度网盘扫码登录成功')), 'recovery emits success toast');
    assert(!hasViewText(runtime, '扫码状态连续失败'), 'timeout alone does not become terminal');
    runtime.unmount();
}

async function scenarioWaitingPollKeepsQrImage() {
    let pollIndex = 0;
    const app = createApp({
        start_baidu_qr_login: async () => ok(qrWaiting()),
        poll_baidu_qr_login: async () => {
            pollIndex += 1;
            // 与真实后端一致：waiting/scanned 的 poll 响应不带 qr_data_url/qrcode_url。
            return ok({ stage: 'waiting', message: '等待手机扫码…', logged_in: false, user_account: '' });
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    click(app, buttonByText(runtime, '扫码登录百度网盘'));
    await settle([runtime]);

    assert(pollIndex >= 1, 'polling happened at least once');
    const imgs = [];
    for (const node of viewNodes(runtime)) findAllElements(node, (n) => n.type === 'img', imgs);
    assert(imgs.length >= 1, 'QR image survives waiting poll responses without qr_data_url');
    assertEqual(imgs[0].props.src, qrWaiting().qr_data_url, 'QR image src preserved after poll');
    assert(!hasViewText(runtime, '二维码图片加载失败，请打开：'), 'fallback hint not shown while QR image still valid');
    click(app, buttonByText(runtime, '取消扫码'));
    await settle([runtime]);
    runtime.unmount();
}

async function scenarioQrcodeUrlFallbackClickable() {
    let pollIndex = 0;
    const app = createApp({
        start_baidu_qr_login: async () => ok(qrWaiting({ qr_data_url: '', qrcode_url: 'https://passport.baidu.com/qr?sign=abc123' })),
        poll_baidu_qr_login: async () => {
            pollIndex += 1;
            return ok({ stage: 'waiting', message: '等待手机扫码…' });
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    click(app, buttonByText(runtime, '扫码登录百度网盘'));
    await settle([runtime]);

    assert(hasViewText(runtime, '二维码图片加载失败，请打开：'), 'fallback hint rendered when qr_data_url missing');
    assert(hasViewText(runtime, 'https://passport.baidu.com/qr?sign=abc123'), 'qrcode_url text rendered');
    const openBtn = buttonByText(runtime, '打开二维码链接');
    assert(openBtn, 'clickable "打开二维码链接" button rendered');
    click(app, openBtn);
    await settle([runtime]);
    assertEqual(app.navCalls[0], 'https://passport.baidu.com/qr?sign=abc123', 'fallback opens the QR image URL externally');
    click(app, buttonByText(runtime, '取消扫码'));
    await settle([runtime]);
    runtime.unmount();
}

async function scenarioClearLoginCancelsPendingQr() {
    let pollIndex = 0;
    const app = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({
            baidu_login: { logged_in: true, user_account: 'OldUser', message: '已登录' },
        })),
        start_baidu_qr_login: async () => ok(qrWaiting()),
        poll_baidu_qr_login: async () => {
            pollIndex += 1;
            return ok({ stage: 'waiting', message: '等待手机扫码…' });
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
        clear_baidu_login: async () => ok({ ok: true, logged_in: false, user_account: '', message: '未登录' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    assert(hasViewText(runtime, '已登录：OldUser'), 'initial logged-in Baidu state shown');
    click(app, buttonByText(runtime, '扫码登录百度网盘'));
    await settle([runtime]);
    assert(hasViewText(runtime, '等待手机扫码…'), 'new QR pending');
    const clearBtn = buttonByText(runtime, '退出百度网盘');
    assert(clearBtn, 'logout button present while QR pending');
    click(app, clearBtn);
    await settle([runtime]);
    assertEqual(callCount(app, 'cancel_baidu_qr_login'), 1, 'logout first cancels the pending Baidu QR session');
    assert(hasViewText(runtime, '未登录（扫码后使用 BDUSS/Cookie，无需开放平台 App Key）'), 'Baibu login cleared');
    runtime.unmount();
}

async function scenarioDoubleStartOnlyOnce() {
    const pending = deferred();
    let startIndex = 0;
    let pollIndex = 0;
    const app = createApp({
        start_baidu_qr_login: async () => {
            startIndex += 1;
            return pending.promise;
        },
        poll_baidu_qr_login: async () => {
            pollIndex += 1;
            return ok({ stage: 'waiting', message: '等待手机扫码…' });
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    const button = buttonByText(runtime, '扫码登录百度网盘');
    click(app, button);
    click(app, button);
    assertEqual(startIndex, 1, 'rapid double-click Baidu start only issues one startCall');
    pending.resolve(ok(qrWaiting()));
    await settle([runtime]);
    assertEqual(startIndex, 1, 'start still once after resolve');
    click(app, buttonByText(runtime, '取消扫码'));
    await settle([runtime]);
    assert(pollIndex >= 0, 'baidu scenarios completed');
    runtime.unmount();
}

async function scenarioTianyiAccountLoginEntry() {
    const app = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({ login: { logged_in: false, user_account: '', message: '未登录' } })),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    const loginBtn = buttonByText(runtime, '扫码登录天翼云盘');
    assert(loginBtn, 'Tianyi QR login entry exists in the account tab when logged out');
    click(app, loginBtn);
    await settle([runtime]);
    assertEqual(callCount(app, 'get_tianyi_login_url'), 1, 'Tianyi login entry requests the bridge URL');
    assertEqual(app.navCalls[0], 'http://127.0.0.1:19090/tianyi/library/login-bridge?target=cloud', 'Tianyi bridge URL opened externally');
    runtime.unmount();

    const app2 = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({ login: { logged_in: true, user_account: 'TianyiUser', message: '登录态有效' } })),
    });
    const runtime2 = mountSettings(app2);
    await settle([runtime2]);
    assert(hasViewText(runtime2, '当前已登录：TianyiUser'), 'logged-in Tianyi state shown');
    assertEqual(buttonByText(runtime2, '扫码登录天翼云盘'), null, 'Tianyi login entry hidden when already logged in');
    assert(buttonByText(runtime2, '注销天翼云账号'), 'logout button still available');
    runtime2.unmount();
}

async function scenarioLoginStateRefreshesOnReturnFromBridge() {
    const app = createApp({
        get_tianyi_panel_state: async () => ok(app.panelState),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    assert(buttonByText(runtime, '扫码登录天翼云盘'), 'initially logged out shows Tianyi QR entry');
    assert(hasViewText(runtime, '当前未登录'), 'initially logged out text');

    // 浏览器 overlay 完成天翼扫码后插件 state 已更新；用户返回设置页（focus / visible）自动刷新。
    app.panelState.login = { logged_in: true, user_account: 'TianyiAfterBridge', message: '登录态有效' };
    app.emitVisibility(true);
    await settle([runtime]);
    assert(hasViewText(runtime, '当前未登录'), 'hidden does not trigger a refresh');

    app.emitVisibility(false);
    await settle([runtime]);
    assert(hasViewText(runtime, '当前已登录：TianyiAfterBridge'), 'visible refreshes login state after returning from bridge');
    assertEqual(buttonByText(runtime, '扫码登录天翼云盘'), null, 'Tianyi QR entry hidden after login state refresh');

    // 再切回未登录（例如在 overlay 里注销），window focus 也能刷新。
    app.panelState.login = { logged_in: false, user_account: '', message: '未登录' };
    app.emitWindow('focus');
    await settle([runtime]);
    assert(hasViewText(runtime, '当前未登录'), 'focus refreshes login state');
    assert(buttonByText(runtime, '扫码登录天翼云盘'), 'Tianyi QR entry returns after logout refresh');
    runtime.unmount();
}

async function main() {
    await scenarioSuccessScannedAndRefresh();
    console.log('PASS Baidu scanned→success: refresh login, toast, collapse QR');
    await scenarioFailureThresholdAndRecovery();
    console.log('PASS Baidu failure threshold (3) + transient recovery');
    await scenarioTimeoutAndIdleRecovery();
    console.log('PASS Baidu long poll timeout + idle/logged_in recovery');
    await scenarioWaitingPollKeepsQrImage();
    console.log('PASS Baidu waiting poll keeps QR image/url from start response');
    await scenarioQrcodeUrlFallbackClickable();
    console.log('PASS Baidu qrcode_url fallback is clickable');
    await scenarioClearLoginCancelsPendingQr();
    console.log('PASS Baidu logout cancels pending QR');
    await scenarioDoubleStartOnlyOnce();
    console.log('PASS Baidu double-click start only issues one call');
    await scenarioTianyiAccountLoginEntry();
    console.log('PASS Tianyi account-tab QR login entry (logged-out only)');
    await scenarioLoginStateRefreshesOnReturnFromBridge();
    console.log('PASS settings login state refreshes on visibility/focus return from bridge');
    console.log(`BAIDU_QR_UI_HARNESS_OK checks=${checks}`);
}

main().catch((error) => {
    console.error(error && error.stack ? error.stack : error);
    process.exitCode = 1;
});
