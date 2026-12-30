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
 *  8. 天翼云账号：未登录时渲染 QAM 原生 QrLoginPanel（不再用 get_tianyi_login_url
 *     做主入口），其 props 接线到 start/poll/stop/image RPC；原桥接页只保留为
 *     「打开登录桥接页（备用）」。已登录时隐藏扫码面板和备用入口。
 *  9. 天翼 QrLoginPanel.onSuccess 触发 refreshLoginState + 自动 check_tianyi_login_health
 *     + toast；已登录时手动「检查登录状态」也调用 check_tianyi_login_health。
 *     （面板完整生命周期在 qr_login_harness.cjs 覆盖，包括 running 归一、base64 图片、
 *     过期自动提示、取消/重试。）
 * 10. 扫码成功不再自动请求 health（避免刚换票触发 405/限流）：百度/夸克/迅雷只保留
 *     toast + 刷新登录态；手动「检查登录状态/检查登录/检查凭据」仍会调用 health。
 * 11. 复审竞态：天翼 health epoch（注销/重扫后旧 health 不得回写 health 行或 login UI；
 *     手动检查 ref 防连点）；夸克/迅雷 onQrSuccess 的 generation 守卫（旧 load/health/
 *     setError 在重扫或清除登录后丢弃）。
 * 12. 健康结果区分限流/暂不可用与登录失效：Baidu unavailable/HTTP405/限流/超时用黄色
 *     「登录态已保存；接口暂时限流，请稍后重试」；Quark 非 login_invalid 用「校验暂不可用」，
 *     login_invalid 仍显示「登录无效」；登录状态/账号保持已登录。
 * 13. 百度二维码：qr_data_url 空但 qr_svg 有值时渲染 SVG 兜底；两者都有时优先 PNG。
 * 14. 百度轮询调度：waiting 1000ms / scanned 500ms（不再 5s），stage 变化会重建定时器；
 *     同步 in-flight busy seq 守卫让 8–20s 长轮询期间的 tick 直接跳过，不并发堆积。
 *
 * 运行：node tests/ui/baidu_qr_harness.cjs
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SOURCE_PATH = path.join(REPO_ROOT, 'src', 'index.tsx');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

const EXPORT_NAMES = [
    'SettingsPage',
    'QrLoginPanel',
    'QuarkLoginSection',
    'XunleiLoginSection',
    'BAIDU_QR_POLL_TIMEOUT_MS',
    'BAIDU_QR_POLL_FAILURE_LIMIT',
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
function findTianyiQrPanel(app, runtime) {
    // QrLoginPanel 只在 SettingsPage 的天翼账号区出现（Quark/Xunlei section 未展开）。
    for (const node of viewNodes(runtime)) {
        const found = findAllElements(node, (item) => item.type === app.mod.QrLoginPanel);
        if (found.length) return found[0];
    }
    return null;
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
        // 天翼 QrLoginPanel 的 1.8s 超时与百度 1s waiting / 500ms scanned interval 在 harness 内立即触发。
        instantTimeoutDelays: new Set([1800]),
        instantIntervalDelays: new Set([1000, 500]),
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
        start_tianyi_qr_login: async () => ok({
            stage: 'waiting',
            reason: 'waiting_scan',
            backend_stage: 'running',
            message: '请使用天翼云盘 App 扫码登录',
            session_id: 'ty-default-session',
            image_url: '/api/tianyi/login/qr/image?session_id=ty-default-session',
            qr_data_url: 'data:image/png;base64,iVBORw0KGgo=',
            expires_at: Math.floor(Date.now() / 1000) + 300,
        }),
        poll_tianyi_qr_login: async () => ok({
            stage: 'waiting',
            reason: 'waiting_scan',
            message: '等待扫码登录',
            session_id: 'ty-default-session',
            expires_at: Math.floor(Date.now() / 1000) + 300,
        }),
        stop_tianyi_qr_login: async () => ok({ stage: 'idle', backend_stage: 'stopped', message: '已停止二维码登录' }),
        get_tianyi_qr_login_image: async () => ok({ data_url: 'data:image/png;base64,iVBORw0KGgo=', content_type: 'image/png', size: 8 }),
        check_tianyi_login_health: async () => ok({ ok: true, logged_in: true, user_account: 'TianyiUser', message: '登录态有效' }),
        get_quark_login_status: async () => ok({ logged_in: false, user_account: '', message: '未登录' }),
        get_xunlei_login_status: async () => ok({ logged_in: false, user_account: '', message: '未配置（公开分享可不登录解析）' }),
        check_baidu_web_health: async () => ok({ ok: true, message: '百度登录状态有效', user: 'BaiduUser', checks: [] }),
        check_quark_login_health: async () => ok({ ok: true, message: '登录有效', user: 'QuarkUser', user_account: 'QuarkUser', logged_in: true }),
        check_xunlei_login_health: async () => ok({ ok: true, message: '凭据可用', logged_in: true }),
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
    assert(app.windowIntervals.includes(1000), `Baidu waiting poll must use ~1s interval (got ${app.windowIntervals.join(',')})`);
    assert(app.windowIntervals.includes(500), `Baidu scanned poll must reset to ~500ms (got ${app.windowIntervals.join(',')})`);
    assert(!app.windowIntervals.some((ms) => ms > 1000), `Baidu poll must never fall back to 5s (got ${app.windowIntervals.join(',')})`);
    assert(hasViewText(runtime, '已登录：Alice'), 'baiduWebLogin updated with account after success');
    assert(app.toasts.some((t) => String(t.body || '').includes('百度网盘扫码登录成功')), 'success toast emitted');
    assert(callCount(app, 'get_tianyi_panel_state') >= 2, 'refreshSettings called after success');
    assertEqual(callCount(app, 'check_baidu_web_health'), 0, 'Baidu QR success must NOT auto-call health (avoids 405/rate-limit)');
    assert(!hasViewText(runtime, '百度登录状态有效'), 'no Baidu health row before the user clicks 检查登录状态');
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
        start_tianyi_qr_login: async () => ok({ stage: 'waiting', session_id: 'ty-element-1' }),
        poll_tianyi_qr_login: async () => ok({ stage: 'waiting' }),
        stop_tianyi_qr_login: async () => ok({ stage: 'idle' }),
        get_tianyi_qr_login_image: async () => ok({ data_url: 'data:image/png;base64,iVBORw0KGgo=' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);

    // QrLoginPanel 是子组件：SettingsPage harness 不展开它，改为校验元素 props 接线；
    // 面板完整生命周期（start/poll/image/expiry/cancel）在 qr_login_harness.cjs 覆盖。
    const panel = findTianyiQrPanel(app, runtime);
    assert(panel, 'Tianyi account tab renders a native QrLoginPanel when logged out');
    assertEqual(panel.props.appLabel, '天翼云盘 App', 'Tianyi panel appLabel');
    assertEqual(panel.props.startLabel, '扫码登录天翼云盘', 'Tianyi panel primary start label');
    assertEqual(panel.props.retryLabel, '重新扫码', 'Tianyi panel retry label');
    assert(typeof panel.props.startCall === 'function' && typeof panel.props.pollCall === 'function'
        && typeof panel.props.cancelCall === 'function' && typeof panel.props.imageCall === 'function',
        'Tianyi panel wires native QR RPC callables');
    assert(typeof panel.props.onSuccess === 'function' && typeof panel.props.onStart === 'function', 'Tianyi panel wires success/start callbacks');
    assert(String(panel.props.hint || '').includes('天翼云盘 App'), 'Tianyi hint customized with app name');
    assert(!String(panel.props.hint || '').includes('手动填写'), 'Tianyi hint does not claim manual credentials exist');

    // 通过 panel 的 callable props 验证已接线到 main.py 的新 RPC。
    await panel.props.startCall({});
    await panel.props.pollCall({ session_id: 'ty-element-1' });
    await panel.props.imageCall({ session_id: 'ty-element-1' });
    await panel.props.cancelCall({ session_id: 'ty-element-1' });
    assertEqual(callCount(app, 'start_tianyi_qr_login'), 1, 'Tianyi startCall → start_tianyi_qr_login');
    assertEqual(callCount(app, 'poll_tianyi_qr_login'), 1, 'Tianyi pollCall → poll_tianyi_qr_login');
    assertEqual(callCount(app, 'get_tianyi_qr_login_image'), 1, 'Tianyi imageCall → get_tianyi_qr_login_image');
    assertEqual(callCount(app, 'stop_tianyi_qr_login'), 1, 'Tianyi cancelCall → stop_tianyi_qr_login');
    assertEqual(callCount(app, 'get_tianyi_login_url'), 0, 'native Tianyi path does not request the external bridge');
    assertEqual(app.navCalls.length, 0, 'native Tianyi path does not navigate externally');

    // 原桥接页仍作为备用小按钮：点击才请求 get_tianyi_login_url 并打开外链。
    const bridgeBtn = buttonByText(runtime, '打开登录桥接页（备用）');
    assert(bridgeBtn, 'bridge fallback button kept as a secondary entry');
    click(app, bridgeBtn);
    await settle([runtime]);
    assertEqual(callCount(app, 'get_tianyi_login_url'), 1, 'bridge fallback requests the local login bridge URL');
    assertEqual(app.navCalls[0], 'http://127.0.0.1:19090/tianyi/library/login-bridge?target=cloud', 'bridge fallback still opens externally');

    await panel.props.onSuccess();
    await settle([runtime]);
    assertEqual(callCount(app, 'check_tianyi_login_health'), 1, 'Tianyi onSuccess auto-runs online health check');
    assert(app.toasts.some((t) => String(t.body || '').includes('天翼云盘扫码登录成功')), 'Tianyi onSuccess emits success toast');
    assert(hasViewText(runtime, '登录态有效：TianyiUser'), 'Tianyi health result rendered after onSuccess');
    assert(hasViewText(runtime, '当前已登录：TianyiUser'), 'Tianyi onSuccess fallback updates login from online health result');
    assertEqual(findTianyiQrPanel(app, runtime), null, 'Tianyi QR panel collapses after onSuccess + login refresh');
    runtime.unmount();

    const app2 = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({ login: { logged_in: true, user_account: 'TianyiUser', message: '登录态有效' } })),
    });
    const runtime2 = mountSettings(app2);
    await settle([runtime2]);
    assert(hasViewText(runtime2, '当前已登录：TianyiUser'), 'logged-in Tianyi state shown');
    assertEqual(findTianyiQrPanel(app2, runtime2), null, 'Tianyi QR panel hidden when already logged in');
    assertEqual(buttonByText(runtime2, '打开登录桥接页（备用）'), null, 'bridge fallback hidden when already logged in');
    assert(buttonByText(runtime2, '注销天翼云账号'), 'logout button available when logged in');
    const tianyiCheckBtn = allButtons(runtime2).filter((node) => buttonLabel(node) === '检查登录状态' && node.props.disabled !== true).pop();
    assert(tianyiCheckBtn, 'Tianyi signed-in state offers an enabled health check button');
    click(app2, tianyiCheckBtn);
    await settle([runtime2]);
    assertEqual(callCount(app2, 'check_tianyi_login_health'), 1, 'Tianyi manual health check calls check_tianyi_login_health');
    assert(hasViewText(runtime2, '登录态有效：TianyiUser'), 'Tianyi health result shown (ok=true)');
    runtime2.unmount();
}

async function scenarioQuarkXunleiManualHealth() {
    let quarkHealthCalls = 0;
    let xunleiHealthCalls = 0;
    const app = createApp({
        get_quark_login_status: async () => ok({ logged_in: true, user_account: 'QuarkUser', message: '已登录' }),
        check_quark_login_health: async () => {
            quarkHealthCalls += 1;
            return ok({ ok: true, message: '登录有效', user: 'QuarkUser', user_account: 'QuarkUser', logged_in: true });
        },
        get_xunlei_login_status: async () => ok({ logged_in: true, user_account: 'XunleiUser', message: '已配置登录凭据' }),
        check_xunlei_login_health: async () => {
            xunleiHealthCalls += 1;
            return ok({ ok: true, message: '凭据可用', logged_in: true });
        },
    });

    const quarkRuntime = createRuntime(app.mod.QuarkLoginSection, {}, app.hookBridge);
    quarkRuntime.render();
    await settle([quarkRuntime]);
    const quarkPanel = findAllElements(quarkRuntime.tree, (node) => node.type === app.mod.QrLoginPanel)[0];
    assert(quarkPanel && typeof quarkPanel.props.onSuccess === 'function', 'Quark section wires QrLoginPanel onSuccess');
    quarkPanel.props.onStart();
    await quarkPanel.props.onSuccess();
    await settle([quarkRuntime]);
    assertEqual(quarkHealthCalls, 0, 'Quark QR success must NOT auto-call health (avoids 405/rate-limit)');
    assert(!hasText(quarkRuntime.tree, '登录有效：'), 'no Quark health row before the user clicks 检查登录');
    assert(hasText(quarkRuntime.tree, '已登录：QuarkUser'), 'Quark login state/account still shown after QR success');
    assert(app.toasts.some((t) => String(t.body || '').includes('扫码登录成功')), 'Quark QR success toast emitted');
    const quarkCheckBtn = buttonByText(quarkRuntime, '检查登录');
    assert(quarkCheckBtn && quarkCheckBtn.props.disabled !== true, 'Quark manual 检查登录 button enabled');
    click(app, quarkCheckBtn);
    await settle([quarkRuntime]);
    assertEqual(quarkHealthCalls, 1, 'Quark manual 检查登录 calls health exactly once');
    assert(hasText(quarkRuntime.tree, '登录有效：QuarkUser'), 'Quark manual health result shown');
    quarkRuntime.unmount();

    const xunleiRuntime = createRuntime(app.mod.XunleiLoginSection, {}, app.hookBridge);
    xunleiRuntime.render();
    await settle([xunleiRuntime]);
    const xunleiPanel = findAllElements(xunleiRuntime.tree, (node) => node.type === app.mod.QrLoginPanel)[0];
    assert(xunleiPanel && typeof xunleiPanel.props.onSuccess === 'function', 'Xunlei section wires QrLoginPanel onSuccess');
    xunleiPanel.props.onStart();
    await xunleiPanel.props.onSuccess();
    await settle([xunleiRuntime]);
    assertEqual(xunleiHealthCalls, 0, 'Xunlei QR success must NOT auto-call health');
    assert(!hasText(xunleiRuntime.tree, '凭据可用/公开分享可解析'), 'no Xunlei health row before manual check');
    assert(hasText(xunleiRuntime.tree, '已配置：XunleiUser'), 'Xunlei login state/account still shown after QR success');
    assert(app.toasts.some((t) => String(t.body || '').includes('扫码登录成功')), 'Xunlei QR success toast emitted');
    const xunleiCheckBtn = buttonByText(xunleiRuntime, '检查凭据');
    assert(xunleiCheckBtn && xunleiCheckBtn.props.disabled !== true, 'Xunlei manual 检查凭据 button enabled');
    click(app, xunleiCheckBtn);
    await settle([xunleiRuntime]);
    assertEqual(xunleiHealthCalls, 1, 'Xunlei manual 检查凭据 calls health exactly once');
    assert(hasText(xunleiRuntime.tree, '凭据可用/公开分享可解析'), 'Xunlei manual health result shown');

    // Xunlei 瞬态：同款黄色中性提示，不显示成检查失败/登录失效。
    app.handlers.check_xunlei_login_health = async () => ok({ ok: false, stage: 'http', message: 'HTTP 405 unavailable', error: 'HTTP 405' });
    const xunleiCheckBtn2 = buttonByText(xunleiRuntime, '检查凭据');
    assert(xunleiCheckBtn2 && xunleiCheckBtn2.props.disabled !== true, 'Xunlei manual check button re-enabled');
    click(app, xunleiCheckBtn2);
    await settle([xunleiRuntime]);
    assert(hasText(xunleiRuntime.tree, '登录态已保存；校验暂不可用，请稍后重试'), 'Xunlei transient health uses neutral warning');
    assert(!hasText(xunleiRuntime.tree, '检查结果：'), 'Xunlei transient health must not show red 检查结果');
    assert(hasText(xunleiRuntime.tree, '已配置：XunleiUser'), 'Xunlei remains configured after transient health');
    xunleiRuntime.unmount();
}

async function scenarioLoginStateRefreshesOnReturnFromBridge() {
    const app = createApp({
        get_tianyi_panel_state: async () => ok(app.panelState),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    assert(findTianyiQrPanel(app, runtime), 'initially logged out shows Tianyi native QR panel');
    assert(buttonByText(runtime, '打开登录桥接页（备用）'), 'initially logged out shows bridge fallback entry');
    assert(hasViewText(runtime, '当前未登录'), 'initially logged out text');

    // 浏览器 overlay 完成天翼扫码后插件 state 已更新；用户返回设置页（focus / visible）自动刷新。
    app.panelState.login = { logged_in: true, user_account: 'TianyiAfterBridge', message: '登录态有效' };
    app.emitVisibility(true);
    await settle([runtime]);
    assert(hasViewText(runtime, '当前未登录'), 'hidden does not trigger a refresh');

    app.emitVisibility(false);
    await settle([runtime]);
    assert(hasViewText(runtime, '当前已登录：TianyiAfterBridge'), 'visible refreshes login state after returning from bridge');
    assertEqual(findTianyiQrPanel(app, runtime), null, 'Tianyi QR panel hidden after login state refresh');
    assertEqual(buttonByText(runtime, '打开登录桥接页（备用）'), null, 'bridge fallback hidden after login state refresh');

    // 再切回未登录（例如在 overlay 里注销），window focus 也能刷新。
    app.panelState.login = { logged_in: false, user_account: '', message: '未登录' };
    app.emitWindow('focus');
    await settle([runtime]);
    assert(hasViewText(runtime, '当前未登录'), 'focus refreshes login state');
    assert(findTianyiQrPanel(app, runtime), 'Tianyi native QR panel returns after logout refresh');
    runtime.unmount();
}

async function scenarioTianyiLateHealthAfterLogoutDoesNotOverride() {
    const lateHealth = deferred();
    const app = createApp({
        get_tianyi_panel_state: async () => ok(app.panelState),
        clear_tianyi_login: async () => {
            app.panelState.login = { logged_in: false, user_account: '', message: '未登录' };
            return ok({ logged_in: false, user_account: '', message: '已注销天翼云账号' });
        },
        check_tianyi_login_health: async () => lateHealth.promise,
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    const panel = findTianyiQrPanel(app, runtime);
    assert(panel, 'logged-out Tianyi QR panel present before success');

    // 扫码已完成，onSuccess 的 refreshLoginState 先把账号区切到已登录；health 尚在途。
    app.panelState.login = { logged_in: true, user_account: 'TianyiLate', message: '登录态有效' };
    const successPromise = panel.props.onSuccess();
    await settle([runtime]);
    assert(hasViewText(runtime, '当前已登录：TianyiLate'), 'success refresh switches Tianyi UI to logged in');
    assertEqual(callCount(app, 'check_tianyi_login_health'), 1, 'success auto health check in flight');
    const logoutBtn = buttonByText(runtime, '注销天翼云账号');
    assert(logoutBtn, 'logout button visible while health check in flight');
    click(app, logoutBtn);
    await settle([runtime]);
    assert(hasViewText(runtime, '当前未登录'), 'logout clears Tianyi login UI');
    assert(!hasViewText(runtime, '登录态有效：TianyiLate'), 'old health row cleared on logout');

    // 迟到的 health 成功结果（含 success fallback 回写 login）不能把刚注销的 UI 翻回已登录。
    lateHealth.resolve(ok({ ok: true, logged_in: true, user_account: 'TianyiLate', message: '登录态有效' }));
    await successPromise;
    await settle([runtime]);
    assert(hasViewText(runtime, '当前未登录'), 'late health + success fallback must not restore logged-in UI after logout');
    assert(!hasViewText(runtime, '登录态有效：TianyiLate'), 'late health result must not be rendered after logout');
    assert(!hasViewText(runtime, '当前已登录：TianyiLate'), 'late success fallback must not override logout state');
    runtime.unmount();
}

async function scenarioTianyiStaleHealthAfterRescanDoesNotApply() {
    const lateHealth = deferred();
    const app = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({ login: { logged_in: false, user_account: '', message: '未登录' } })),
        check_tianyi_login_health: async () => lateHealth.promise,
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    const panel = findTianyiQrPanel(app, runtime);
    assert(panel, 'logged-out Tianyi QR panel present');
    const successPromise = panel.props.onSuccess();
    await settle([runtime]);
    assertEqual(callCount(app, 'check_tianyi_login_health'), 1, 'auto health check in flight');
    assert(findTianyiQrPanel(app, runtime), 'QR panel still present while health in flight');

    // 用户重新扫码 / 开始新一轮：onStart 递增 epoch，旧 health 必须失效。
    panel.props.onStart();
    await settle([runtime]);
    lateHealth.resolve(ok({ ok: true, logged_in: true, user_account: 'TianyiStale', message: '登录态有效' }));
    await successPromise;
    await settle([runtime]);
    assert(hasViewText(runtime, '当前未登录'), 'stale success health must not fallback-create logged-in UI');
    assert(!hasViewText(runtime, '登录态有效：TianyiStale'), 'stale success health must not render');
    assert(findTianyiQrPanel(app, runtime), 'new scan stays waiting in logged-out state');
    runtime.unmount();
}

async function scenarioTianyiManualHealthDoubleClickGuarded() {
    let healthCalls = 0;
    const firstHealth = deferred();
    const app = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({ login: { logged_in: true, user_account: 'TianyiManual', message: '登录态有效' } })),
        check_tianyi_login_health: async () => {
            healthCalls += 1;
            if (healthCalls === 1) return firstHealth.promise;
            return ok({ ok: true, logged_in: true, user_account: 'TianyiManual', message: '登录态有效' });
        },
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    const findCheckBtn = () => allButtons(runtime).filter((node) => buttonLabel(node) === '检查登录状态' && node.props.disabled !== true).pop();
    const btn = findCheckBtn();
    assert(btn, 'enabled Tianyi health check button present');
    click(app, btn);
    click(app, btn);
    assertEqual(healthCalls, 1, 'rapid double click manual Tianyi health check calls RPC once (ref guard)');
    await settle([runtime]);
    assert(hasViewText(runtime, '检查中...'), 'manual health check shows checking state');
    firstHealth.resolve(ok({ ok: true, logged_in: true, user_account: 'TianyiManual', message: '登录态有效' }));
    await settle([runtime]);
    assert(hasViewText(runtime, '登录态有效：TianyiManual'), 'manual health result shown');
    const btn2 = findCheckBtn();
    assert(btn2, 'health check button re-enabled after completion');
    click(app, btn2);
    await settle([runtime]);
    assertEqual(healthCalls, 2, 'busy ref reset allows the next manual health check');
    runtime.unmount();
}

async function scenarioQuarkLateHealthAfterClear() {
    const lateHealth = deferred();
    let cleared = false;
    let healthCalls = 0;
    const app = createApp({
        get_quark_login_status: async () => ok(cleared
            ? { logged_in: false, user_account: '', message: '未登录' }
            : { logged_in: true, user_account: 'QuarkOld', message: '已登录' }),
        check_quark_login_health: async () => {
            healthCalls += 1;
            return lateHealth.promise;
        },
        clear_quark_login: async () => {
            cleared = true;
            return ok({ ok: true, logged_in: false, user_account: '', message: '未登录' });
        },
    });
    const runtime = createRuntime(app.mod.QuarkLoginSection, {}, app.hookBridge);
    runtime.render();
    await settle([runtime]);
    // 手动点「检查登录」后同 tick 点「清除登录」：两个闭包里的 busy 都还是空，generation 让旧 health 失效。
    const checkBtn = buttonByText(runtime, '检查登录');
    const clearBtn = buttonByText(runtime, '清除登录');
    assert(checkBtn && clearBtn, 'Quark manual check/clear buttons present');
    click(app, checkBtn);
    click(app, clearBtn);
    await settle([runtime]);
    assertEqual(healthCalls, 1, 'Quark manual health in flight');
    assert(hasText(runtime.tree, '未登录'), 'Quark logged-out state shown after clear');

    lateHealth.resolve(ok({ ok: true, message: '登录有效', user: 'QuarkOld', logged_in: true, user_account: 'QuarkOld' }));
    await settle([runtime]);
    assert(!hasText(runtime.tree, '登录有效：QuarkOld'), 'stale Quark health after clear must not render');
    assert(hasText(runtime.tree, '未登录'), 'Quark remains logged out after stale health resolves');
    assertEqual(callCount(app, 'clear_quark_login'), 1, 'Quark clear called once');
    runtime.unmount();
}

async function scenarioQuarkXunleiLateHealthAfterRescan() {
    let quarkHealthCalls = 0;
    const quarkLate = deferred();
    let xunleiHealthCalls = 0;
    const xunleiLate = deferred();
    const app = createApp({
        get_quark_login_status: async () => ok({ logged_in: true, user_account: 'QuarkBase', message: '已登录' }),
        check_quark_login_health: async () => {
            quarkHealthCalls += 1;
            if (quarkHealthCalls === 1) return quarkLate.promise;
            return ok({ ok: true, message: '登录有效', user: 'QuarkNew', logged_in: true, user_account: 'QuarkNew' });
        },
        get_xunlei_login_status: async () => ok({ logged_in: true, user_account: 'XunleiOld', message: '已配置登录凭据' }),
        check_xunlei_login_health: async () => {
            xunleiHealthCalls += 1;
            if (xunleiHealthCalls === 1) return xunleiLate.promise;
            return ok({ ok: true, message: '凭据可用', logged_in: true });
        },
    });

    const quarkRuntime = createRuntime(app.mod.QuarkLoginSection, {}, app.hookBridge);
    quarkRuntime.render();
    await settle([quarkRuntime]);
    const quarkPanel = findAllElements(quarkRuntime.tree, (node) => node.type === app.mod.QrLoginPanel)[0];
    assert(quarkPanel, 'Quark panel present');
    const quarkCheckBtn = buttonByText(quarkRuntime, '检查登录');
    assert(quarkCheckBtn && quarkCheckBtn.props.disabled !== true, 'Quark manual check button enabled');
    click(app, quarkCheckBtn);
    await settle([quarkRuntime]);
    assertEqual(quarkHealthCalls, 1, 'Quark manual health in flight');
    quarkPanel.props.onStart();
    await settle([quarkRuntime]);
    quarkLate.resolve(ok({ ok: true, message: '登录有效', user: 'QuarkOld', logged_in: true, user_account: 'QuarkOld' }));
    await settle([quarkRuntime]);
    assert(!hasText(quarkRuntime.tree, 'QuarkOld'), 'stale Quark health success after rescan must not render');
    assert(!hasText(quarkRuntime.tree, '登录有效：'), 'stale Quark health row must not render');

    const quarkCheckBtn2 = buttonByText(quarkRuntime, '检查登录');
    assert(quarkCheckBtn2 && quarkCheckBtn2.props.disabled !== true, 'Quark manual check re-enabled after stale health discarded');
    click(app, quarkCheckBtn2);
    await settle([quarkRuntime]);
    assert(hasText(quarkRuntime.tree, '登录有效：QuarkNew'), 'new Quark health generation applies after rescan');
    quarkRuntime.unmount();

    const xunleiRuntime = createRuntime(app.mod.XunleiLoginSection, {}, app.hookBridge);
    xunleiRuntime.render();
    await settle([xunleiRuntime]);
    const xunleiPanel = findAllElements(xunleiRuntime.tree, (node) => node.type === app.mod.QrLoginPanel)[0];
    assert(xunleiPanel, 'Xunlei panel present');
    const xunleiCheckBtn = buttonByText(xunleiRuntime, '检查凭据');
    assert(xunleiCheckBtn && xunleiCheckBtn.props.disabled !== true, 'Xunlei manual check button enabled');
    click(app, xunleiCheckBtn);
    await settle([xunleiRuntime]);
    assertEqual(xunleiHealthCalls, 1, 'Xunlei manual health in flight');
    xunleiPanel.props.onStart();
    await settle([xunleiRuntime]);
    xunleiLate.reject(new Error('old xunlei health timeout'));
    await settle([xunleiRuntime]);
    assert(!hasText(xunleiRuntime.tree, '检查结果：'), 'stale Xunlei health failure after rescan must not render');
    assert(!hasText(xunleiRuntime.tree, '登录态已保存；校验暂不可用'), 'stale Xunlei transient warning must not render');

    const xunleiCheckBtn2 = buttonByText(xunleiRuntime, '检查凭据');
    assert(xunleiCheckBtn2 && xunleiCheckBtn2.props.disabled !== true, 'Xunlei manual check re-enabled after stale health discarded');
    click(app, xunleiCheckBtn2);
    await settle([xunleiRuntime]);
    assert(hasText(xunleiRuntime.tree, '凭据可用/公开分享可解析'), 'new Xunlei health generation applies after rescan');
    xunleiRuntime.unmount();
}

async function scenarioBaiduHealthTransientWarning() {
    let healthMode = 0;
    const app = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({
            baidu_login: { logged_in: true, user_account: 'BaiduUser', message: '已登录' },
        })),
        check_baidu_web_health: async () => {
            healthMode += 1;
            if (healthMode === 1) {
                return ok({
                    ok: false,
                    stage: 'unavailable',
                    message: '百度登录状态检查暂不可用（HTTP405），请稍后重试',
                    user: '',
                    vip_type: 0,
                    checks: [{ id: 'user', label: '账号信息', status: 'fail', detail: 'HTTP405' }],
                });
            }
            if (healthMode === 2) {
                return ok({ ok: false, message: '接口触发限流，请稍后重试', user: '', vip_type: 0, checks: [] });
            }
            throw new Error('百度登录检查超时');
        },
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    assert(hasViewText(runtime, '已登录：BaiduUser'), 'Baidu account stays logged in before manual health check');
    const checkBtn = buttonByText(runtime, '检查登录状态');
    assert(checkBtn && checkBtn.props.disabled !== true, 'Baidu 检查登录状态 button enabled');

    click(app, checkBtn);
    await settle([runtime]);
    assert(hasViewText(runtime, '登录态已保存；接口暂时限流，请稍后重试'), 'Baidu unavailable stage shows neutral warning');
    assert(!hasViewText(runtime, '登录无效'), 'Baidu transient health must not render 登录无效');
    assert(!hasViewText(runtime, '账号信息：HTTP405'), 'Baidu transient health must not render red check details');
    assert(hasViewText(runtime, '已登录：BaiduUser'), 'Baidu account still shown logged in after transient health');
    assert(app.toasts.some((t) => String(t.body || '').includes('登录态已保存；接口暂时限流，请稍后重试')), 'Baidu transient toast is neutral');
    assertEqual(callCount(app, 'check_baidu_web_health'), 1, 'manual Baidu health called once');

    const checkBtn2 = buttonByText(runtime, '检查登录状态');
    assert(checkBtn2 && checkBtn2.props.disabled !== true, 'Baidu check button re-enabled');
    click(app, checkBtn2);
    await settle([runtime]);
    assert(hasViewText(runtime, '登录态已保存；接口暂时限流，请稍后重试'), 'Baidu rate-limit message without stage also shows neutral warning');
    assert(!hasViewText(runtime, '登录无效'), 'Baidu rate-limit message must not render 登录无效');
    assert(hasViewText(runtime, '已登录：BaiduUser'), 'Baidu account still logged in after rate-limit response');

    const checkBtn3 = buttonByText(runtime, '检查登录状态');
    assert(checkBtn3 && checkBtn3.props.disabled !== true, 'Baidu check button re-enabled after rate-limit result');
    click(app, checkBtn3);
    await settle([runtime]);
    assert(hasViewText(runtime, '登录态已保存；接口暂时限流，请稍后重试'), 'Baidu health RPC failure shows neutral warning');
    assert(!hasViewText(runtime, '登录无效'), 'Baidu health RPC failure must not render 登录无效');
    assert(hasViewText(runtime, '已登录：BaiduUser'), 'Baidu account still logged in after health RPC failure');
    assertEqual(callCount(app, 'check_baidu_web_health'), 3, 'manual Baidu health called three times');
    runtime.unmount();
}

async function scenarioQuarkHealthTransientAndLoginInvalid() {
    let healthMode = 0;
    const app = createApp({
        get_quark_login_status: async () => ok({ logged_in: true, user_account: 'QuarkUser', message: '已登录' }),
        check_quark_login_health: async () => {
            healthMode += 1;
            if (healthMode === 1) {
                return ok({
                    ok: false,
                    stage: 'http',
                    message: '夸克网盘登录校验失败：HTTP 405',
                    error: 'HTTP 405',
                    user: '',
                    member_type: '',
                    total_capacity: 0,
                    use_capacity: 0,
                    logged_in: true,
                });
            }
            if (healthMode === 2) {
                return ok({
                    ok: false,
                    stage: 'login_invalid',
                    message: '夸克网盘登录已失效，请重新获取 Cookie',
                    error: 'jwt expired',
                    user: '',
                    member_type: '',
                    total_capacity: 0,
                    use_capacity: 0,
                    logged_in: true,
                });
            }
            throw new Error('检查夸克登录状态超时');
        },
    });
    const runtime = createRuntime(app.mod.QuarkLoginSection, {}, app.hookBridge);
    runtime.render();
    await settle([runtime]);
    assert(hasText(runtime.tree, '已登录：QuarkUser'), 'Quark account shown logged in');

    click(app, buttonByText(runtime, '检查登录'));
    await settle([runtime]);
    assert(hasText(runtime.tree, '登录态已保存；校验暂不可用，请稍后重试'), 'Quark http/unavailable stage shows 校验暂不可用');
    assert(!hasText(runtime.tree, '登录无效：'), 'Quark transient stage must not render 登录无效');
    assert(!hasText(runtime.tree, '夸克网盘登录校验失败'), 'Quark transient raw failure text not shown');
    assert(hasText(runtime.tree, '已登录：QuarkUser'), 'Quark login state/account stays logged in after transient health');

    click(app, buttonByText(runtime, '检查登录'));
    await settle([runtime]);
    assert(hasText(runtime.tree, '登录无效：夸克网盘登录已失效'), 'Quark login_invalid still shows 登录无效');
    assert(!hasText(runtime.tree, '登录态已保存；校验暂不可用，请稍后重试'), 'Quark login_invalid replaces transient warning');
    assert(hasText(runtime.tree, '已登录：QuarkUser'), 'Quark account line remains from login status');

    click(app, buttonByText(runtime, '检查登录'));
    await settle([runtime]);
    assert(hasText(runtime.tree, '登录态已保存；校验暂不可用，请稍后重试'), 'Quark health RPC failure is treated as 校验暂不可用');
    assert(!hasText(runtime.tree, '登录无效：'), 'Quark health RPC failure must not render 登录无效');
    assertEqual(callCount(app, 'check_quark_login_health'), 3, 'Quark manual health called three times');
    runtime.unmount();
}

async function scenarioBaiduQrSvgFallbackAndPngPriority() {
    let startMode = 'svg';
    const app = createApp({
        start_baidu_qr_login: async () => ok(startMode === 'svg'
            ? {
                stage: 'waiting',
                message: '请用百度 App / 百度网盘 App 扫码登录',
                qr_data_url: '',
                qr_svg: 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=',
                qrcode_url: 'https://passport.baidu.com/qr?sign=svg-fallback',
                expires_at: Math.floor(Date.now() / 1000) + 180,
            }
            : {
                stage: 'waiting',
                message: '请用百度 App / 百度网盘 App 扫码登录',
                qr_data_url: 'data:image/png;base64,UE5HX0ZBTExCQUNL',
                qr_svg: 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=',
                qrcode_url: 'https://passport.baidu.com/qr?sign=png-priority',
                expires_at: Math.floor(Date.now() / 1000) + 180,
            }),
        poll_baidu_qr_login: async () => ok({ stage: 'waiting', message: '等待手机扫码…' }),
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    click(app, buttonByText(runtime, '扫码登录百度网盘'));
    await settle([runtime]);

    const getImgs = () => {
        const imgs = [];
        for (const node of viewNodes(runtime)) findAllElements(node, (n) => n.type === 'img', imgs);
        return imgs;
    };
    assert(getImgs().some((img) => img.props.src === 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4='), 'Baidu qr_svg-only start renders the SVG QR fallback');
    assert(!hasViewText(runtime, '二维码图片加载失败，请打开：'), 'no image-load failure text when qr_svg is present');
    assertEqual(buttonByText(runtime, '打开二维码链接'), null, 'qrcode_url external fallback hidden when qr_svg renders');

    click(app, buttonByText(runtime, '取消扫码'));
    await settle([runtime]);
    startMode = 'png';
    click(app, buttonByText(runtime, '扫码登录百度网盘'));
    await settle([runtime]);
    assert(getImgs().some((img) => img.props.src === 'data:image/png;base64,UE5HX0ZBTExCQUNL'), 'Baidu prefers qr_data_url PNG when both PNG and SVG are present');
    assert(!getImgs().some((img) => img.props.src === 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4='), 'SVG is not rendered when PNG is available');
    runtime.unmount();
}

async function scenarioBaiduPollInFlightGuardAndFastScanned() {
    let pollIndex = 0;
    let loggedIn = false;
    const firstPoll = deferred();
    const secondPoll = deferred();
    const app = createApp({
        get_tianyi_panel_state: async () => ok(makePanelState({
            baidu_login: loggedIn
                ? { logged_in: true, user_account: 'Alice', message: '已登录' }
                : { logged_in: false, user_account: '', message: '未登录' },
        })),
        start_baidu_qr_login: async () => ok(qrWaiting()),
        poll_baidu_qr_login: async () => {
            pollIndex += 1;
            if (pollIndex === 1) return firstPoll.promise;
            if (pollIndex === 2) return secondPoll.promise;
            loggedIn = true;
            return ok(qrSuccess());
        },
        cancel_baidu_qr_login: async () => ok({ stage: 'idle' }),
    });
    const runtime = mountSettings(app);
    await settle([runtime]);
    click(app, buttonByText(runtime, '扫码登录百度网盘'));
    await settle([runtime]);

    // interval 已经 tick 多次，但第一次 poll 仍挂起：busy seq 守卫必须保证只有 1 个在飞请求。
    assertEqual(pollIndex, 1, 'in-flight guard skips interval ticks while a long poll is pending');
    assert(app.windowIntervals.includes(1000), `waiting uses 1000ms interval (got ${app.windowIntervals.join(',')})`);
    assert(!app.windowIntervals.includes(5000), 'old 5s Baidu interval must be gone');

    // 收到 scanned：stage 变化重建 effect → 立刻切到 500ms 快速轮询。
    firstPoll.resolve(ok({ stage: 'scanned', message: '已扫码，请在手机上确认登录' }));
    await settle([runtime]);
    assert(pollIndex >= 2, `scanned triggers next poll promptly (poll count ${pollIndex})`);
    assert(app.windowIntervals.includes(500), `scanned stage resets poll interval to 500ms (got ${app.windowIntervals.join(',')})`);
    assert(!app.windowIntervals.some((ms) => ms > 1000), `no Baidu poll interval above 1s (got ${app.windowIntervals.join(',')})`);

    const callsWhileSecondPending = pollIndex;
    await settle([runtime]);
    assertEqual(pollIndex, callsWhileSecondPending, 'no extra poll calls while scanned long poll is in flight');

    // 保持 scanned 再返回一次：轮询应继续；下一次返回 success 完成登录。
    secondPoll.resolve(ok({ stage: 'scanned', message: '已扫码，请在手机上确认登录' }));
    await settle([runtime]);
    assert(pollIndex >= 3, `polling continues after another scanned response (poll count ${pollIndex})`);
    await settle([runtime]);
    assert(hasViewText(runtime, '已登录：Alice'), 'login succeeds after fast scanned polling');
    assertEqual(callCount(app, 'check_baidu_web_health'), 0, 'fast scanned polling must not add automatic health checks');
    runtime.unmount();
}

async function main() {
    await scenarioSuccessScannedAndRefresh();
    console.log('PASS Baidu scanned→success: refresh login, toast, collapse QR, no auto health');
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
    console.log('PASS Tianyi account-tab native QR panel wiring + onSuccess refresh/health + bridge fallback');
    await scenarioQuarkXunleiManualHealth();
    console.log('PASS Quark/Xunlei QR success does not auto health; manual check buttons still work (+ Xunlei transient)');
    await scenarioTianyiLateHealthAfterLogoutDoesNotOverride();
    console.log('PASS Tianyi late health after logout cannot restore logged-in UI or health row');
    await scenarioTianyiStaleHealthAfterRescanDoesNotApply();
    console.log('PASS Tianyi stale health after rescan is discarded (epoch guard)');
    await scenarioTianyiManualHealthDoubleClickGuarded();
    console.log('PASS Tianyi manual health double-click guarded by busy ref');
    await scenarioQuarkLateHealthAfterClear();
    console.log('PASS Quark late health after clear does not revive health result');
    await scenarioQuarkXunleiLateHealthAfterRescan();
    console.log('PASS Quark/Xunlei late health after rescan discarded (success + failure generation)');
    await scenarioBaiduHealthTransientWarning();
    console.log('PASS Baidu unavailable/405/rate-limit/error health shows neutral warning, stays logged in');
    await scenarioQuarkHealthTransientAndLoginInvalid();
    console.log('PASS Quark non-login_invalid health is 校验暂不可用; login_invalid stays 登录无效');
    await scenarioBaiduQrSvgFallbackAndPngPriority();
    console.log('PASS Baidu qr_svg fallback renders; qr_data_url PNG takes priority when both exist');
    await scenarioBaiduPollInFlightGuardAndFastScanned();
    console.log('PASS Baidu 1s→500ms poll reset + in-flight seq guard skips ticks during long poll');
    await scenarioLoginStateRefreshesOnReturnFromBridge();
    console.log('PASS settings login state refreshes on visibility/focus return (bridge fallback)');
    console.log(`BAIDU_QR_UI_HARNESS_OK checks=${checks}`);
}

main().catch((error) => {
    console.error(error && error.stack ? error.stack : error);
    process.exitCode = 1;
});
