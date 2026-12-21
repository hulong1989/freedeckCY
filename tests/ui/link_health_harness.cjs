#!/usr/bin/env node
'use strict';

/**
 * 下载源链接健康 / 优先选源 UI harness。
 *
 * 不依赖浏览器 / Decky 运行时：
 *  - 用仓库可用的 TypeScript 把 src/index.tsx 转成 CommonJS；
 *  - mock react hooks、react/jsx-runtime、i18n、DFL、Decky api；
 *  - 真正挂载 GameDetailModal，驱动 `get_tianyi_catalog_link_health` 返回值，
 *    断言渲染树 / 标签 / 自动选源 / 手动点选 / 切游戏 / 安装参数。
 *
 * 覆盖：
 *  1. 打开详情并发查询每个 provider 的 game_id（去重/上限 12）；加载中显示「检测中...」
 *     且不阻塞安装；返回后按 server→provider 映射展示链接正常/提取码未验证/可能失效；
 *     默认 dead → 自动选第一个健康源、提示「已优先选择更健康的下载源」、显示检测时间、
 *     不泄漏 error/url；安装始终使用当前 activeProvider.game_id；手动点源后提示切换。
 *  2. 用户在健康数据到达前手选源不被自动覆盖；手选 dead 源后显示切换建议且不再自动选源。
 *  3. 无记录显示「未检测」且不自动切换（默认未检测 + 其他 ok 也不切）；请求失败静默：
 *     无 toast/异常，显示未检测，仍可安装；未检测的默认源 + 健康替代不自动切。
 *  4. 切换游戏：旧请求迟到不串台、不改选中源；卸载后迟到响应不再渲染。
 *  5. 纯函数：server/provider/provider_label 映射、9 种状态文案/严重度、缺失记录、
 *     多 provider 的 game_id 去重上限、时间格式化、响应解包。
 *  6. 单 provider 回退（props.item.game_id）查询与安装参数。
 *
 * 运行：node tests/ui/link_health_harness.cjs
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SOURCE_PATH = path.join(REPO_ROOT, 'src', 'index.tsx');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

const EXPORT_NAMES = [
    'GameDetailModal',
    'sourceHealthProviderKind',
    'sourceHealthProviderKindForOption',
    'sourceHealthStatusMeta',
    'sourceHealthForOption',
    'sourceHealthAutoPick',
    'sourceHealthRequestGameIds',
    'formatSourceHealthCheckedAt',
    'sourceHealthEntriesFromResponse',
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
    throw new Error('Unable to resolve the "typescript" package for the link health harness');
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

let checks = 0;
function assert(condition, message) {
    if (!condition) throw new Error(`ASSERT FAILED: ${message}`);
    checks += 1;
}
function assertEqual(actual, expected, message) {
    if (actual !== expected) throw new Error(`ASSERT FAILED: ${message} (expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)})`);
    checks += 1;
}
function assertDeepEqual(actual, expected, message) {
    const actualText = JSON.stringify(actual);
    const expectedText = JSON.stringify(expected);
    if (actualText !== expectedText) throw new Error(`ASSERT FAILED: ${message} (expected ${expectedText}, got ${actualText})`);
    checks += 1;
}

// ---------------------------------------------------------------------------
// mocks / hooks runtime（与 backup_restore_harness.cjs 同款）
// ---------------------------------------------------------------------------

function ok(data) {
    return { status: 'success', data: data || {} };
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

async function settle(runtimes, maxTicks = 40) {
    let quiet = 0;
    let lastTotal = -1;
    for (let tick = 0; tick < maxTicks; tick += 1) {
        await new Promise((resolve) => setTimeout(resolve, 0));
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
function hasClass(node, name) {
    if (!isElement(node) || typeof node.props.className !== 'string') return false;
    return node.props.className.split(/\s+/).includes(name);
}
function findByClass(tree, name) {
    return findAllElements(tree, (node) => hasClass(node, name));
}
function clickElement(app, node) {
    assert(isElement(node), 'click target is not an element');
    assert(node.props.disabled !== true, `clicked disabled button: ${textOf(node).trim() || node.type}`);
    assert(typeof node.props.onClick === 'function', `clicked element has no onClick: ${textOf(node).trim()}`);
    const result = node.props.onClick({});
    if (result && typeof result.then === 'function') result.catch(() => {});
    return result;
}

// ---------------------------------------------------------------------------
// app factory
// ---------------------------------------------------------------------------

function createApp(overrides) {
    const app = {
        calls: [],
        toasts: [],
        installCalls: [],
        closeCalls: 0,
        handlers: Object.assign({}, overrides || {}),
        hookBridge: { current: null },
        windowTimeouts: [],
        instantTimeoutDelays: new Set(),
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

    function makeWindowMock() {
        return {
            setTimeout: (fn, ms, ...args) => {
                app.windowTimeouts.push(Number(ms));
                const delay = app.instantTimeoutDelays.has(Number(ms)) ? 0 : ms;
                return setTimeout(fn, delay, ...args);
            },
            clearTimeout: (id) => clearTimeout(id),
            setInterval: (fn, ms, ...args) => setInterval(fn, ms, ...args),
            clearInterval: (id) => clearInterval(id),
            requestAnimationFrame: (fn) => setTimeout(() => fn(Date.now()), 0),
            cancelAnimationFrame: (id) => clearTimeout(id),
            addEventListener() {},
            removeEventListener() {},
            location: { href: '' },
            open() {},
            SteamClient: {},
            __DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit: { connect: () => api },
        };
    }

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
    global.window = makeWindowMock();
    global.document = documentMock;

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
    assert(app.mod && typeof app.mod.GameDetailModal === 'function', 'module exports GameDetailModal');
    assert(app.mod && typeof app.mod.sourceHealthStatusMeta === 'function', 'module exports sourceHealthStatusMeta');
    return app;
}

function mountDetail(app, props) {
    const runtime = createRuntime(app.mod.GameDetailModal, props, app.hookBridge);
    runtime.render();
    return runtime;
}

function callsNamed(app, name) {
    return app.calls.filter((entry) => entry.name === name);
}
function callCount(app, name) {
    return callsNamed(app, name).length;
}

// ---------------------------------------------------------------------------
// fixtures
// ---------------------------------------------------------------------------

const CHECKED_AT = '2026-12-17T10:00:00Z';

function providerOpt(gameId, server, provider, label, sizeText) {
    return {
        game_id: gameId,
        server: server,
        provider: provider,
        provider_label: label,
        title: '测试游戏',
        size_text: sizeText || '2.0 GB',
    };
}

function makeItem(overrides) {
    const item = {
        game_id: '123',
        title: '测试游戏',
        platform: 'pc',
        size_text: '2.0 GB',
        categories: '动作',
        provider: 'tianyi',
        provider_label: '天翼云盘',
        providers: [
            providerOpt('t-123', 't', 'tianyi', '天翼云盘'),
            providerOpt('b-123', 'b', 'baidu', '百度网盘'),
        ],
    };
    return Object.assign(item, overrides || {});
}

function makeProps(app, item, extra) {
    const props = {
        item: item,
        installed: false,
        favorite: false,
        hidden: false,
        busy: false,
        onInstall: (selected) => { app.installCalls.push(selected); },
        onToggleFavorite: async () => true,
        onToggleHidden: async () => true,
        onClose: () => { app.closeCalls += 1; },
    };
    return Object.assign(props, extra || {});
}

function healthItem(server, status, checkedAt) {
    return {
        server: server,
        status: status,
        checked_at: checkedAt === undefined ? CHECKED_AT : checkedAt,
        imported_at: 1797000000,
    };
}

function healthOk(gameId, items) {
    return {
        status: 'success',
        message: '',
        data: {
            game_id: gameId,
            items: items || [],
            available: true,
            fetched_at: 1797000123,
            cached: false,
        },
    };
}

function healthFailure(gameId, message) {
    return {
        status: 'success',
        message: message || '链接健康查询超时',
        data: {
            game_id: gameId,
            items: [],
            available: false,
            fetched_at: 1797000123,
            message: message || '链接健康查询超时',
        },
    };
}

function expectedShortTime(iso) {
    const date = new Date(iso);
    const pad = (part) => String(part).padStart(2, '0');
    return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function sourceButtons(runtime) {
    return findByClass(runtime.tree, 'fdc-source');
}
function sourceButtonByLabel(runtime, label) {
    return sourceButtons(runtime).find((node) => textOf(node).includes(label)) || null;
}
function activeSource(runtime) {
    return findByClass(runtime.tree, 'fdc-source-active')[0] || null;
}
function sourceHealthLabel(node) {
    const health = findByClass(node, 'fdc-source-health')[0];
    return health ? textOf(health).trim() : '';
}
function installButton(runtime) {
    return findByClass(runtime.tree, 'fdc-install-button')[0] || null;
}
function healthHint(runtime) {
    return findByClass(runtime.tree, 'fdc-source-health-hint')[0] || null;
}
function installLabel(runtime) {
    return textOf(installButton(runtime)).trim();
}

// ---------------------------------------------------------------------------
// 1. 健康标签 + server→provider 映射 + 自动选源 + 时间 + 安装参数
// ---------------------------------------------------------------------------

async function scenarioHealthLabelsAndAutoPick() {
    const ids = ['t-123', 'b-123', 'q-123', 'x-123'];
    const pending = {};
    for (const id of ids) pending[id] = deferred();
    const app = createApp({
        get_tianyi_catalog_link_health: (payload) => pending[payload.game_id].promise,
    });
    const item = makeItem({
        providers: [
            providerOpt('t-123', 't', 'tianyi', '天翼云盘'),
            providerOpt('b-123', 'b', 'baidu', '百度网盘'),
            providerOpt('q-123', 'q', 'quark', '夸克网盘'),
            providerOpt('x-123', 'x', 'xunlei', '迅雷云盘'),
        ],
    });
    const runtime = mountDetail(app, makeProps(app, item));

    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 4, 'one health request per distinct provider game_id');
    await settle([runtime]);
    assertDeepEqual(
        callsNamed(app, 'get_tianyi_catalog_link_health').map((entry) => entry.args[0].game_id).sort(),
        ['b-123', 'q-123', 't-123', 'x-123'],
        'health requests use providerOptions game_id (concurrent on open)',
    );
    assertEqual(sourceButtons(runtime).length, 4, '4 source buttons rendered');
    for (const button of sourceButtons(runtime)) {
        assertEqual(sourceHealthLabel(button), '检测中...', 'loading label shown per source');
        assertEqual(button.props['data-source-health'], 'checking', 'loading status attribute');
    }
    assertEqual(activeSource(runtime).props['data-source-health'], 'checking', 'default first source remains active while loading');
    // 加载中不阻塞页面：标题/描述/安装按钮可用。
    assert(hasText(runtime.tree, '测试游戏'), 'detail content renders while health loads');
    assert(hasText(runtime.tree, '下载完成后会自动解压并写入 Steam 快捷方式'), 'description rendered while loading');
    assertEqual(installButton(runtime).props.disabled, false, 'install button is not blocked while health loads');
    assertEqual(installLabel(runtime), '安装（天翼云盘）', 'install defaults to first provider while loading');
    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls.length, 1, 'install can be clicked while health is loading');
    assertEqual(app.installCalls[0].game_id, 't-123', 'loading-time install uses default provider game_id');
    app.installCalls.length = 0;

    pending['t-123'].resolve(healthOk('t-123', [Object.assign(healthItem('t', 'dead'), { error: 'SECRET_ERROR_TEXT', url: 'https://leak.example/x' })]));
    pending['b-123'].resolve(healthOk('b-123', [healthItem('b', 'ok')]));
    pending['q-123'].resolve(healthOk('q-123', [healthItem('q', 'alive_pwd_unverified')]));
    pending['x-123'].resolve(healthOk('x-123', [healthItem('x', 'error')]));
    await settle([runtime]);

    const tButton = sourceButtonByLabel(runtime, '天翼云盘');
    const bButton = sourceButtonByLabel(runtime, '百度网盘');
    const qButton = sourceButtonByLabel(runtime, '夸克网盘');
    const xButton = sourceButtonByLabel(runtime, '迅雷云盘');
    assert(tButton && bButton && qButton && xButton, 'all source buttons found');
    assertEqual(tButton.props['data-source-health'], 'dead', 't dead mapped');
    assertEqual(sourceHealthLabel(tButton), '可能失效', 'dead shows 可能失效');
    assertEqual(bButton.props['data-source-health'], 'ok', 'b ok mapped');
    assertEqual(sourceHealthLabel(bButton), '链接正常', 'ok shows 链接正常');
    assertEqual(qButton.props['data-source-health'], 'alive_pwd_unverified', 'q alive_pwd_unverified mapped');
    assertEqual(sourceHealthLabel(qButton), '提取码未验证', 'alive shows 提取码未验证');
    assertEqual(xButton.props['data-source-health'], 'error', 'x error mapped');
    assertEqual(sourceHealthLabel(xButton), '可能失效', 'error shows 可能失效');
    assert(findByClass(tButton, 'fdc-source-health-bad').length === 1, 'dead uses bad tone class');
    assert(findByClass(bButton, 'fdc-source-health-ok').length === 1, 'ok uses ok tone class');
    assert(findByClass(qButton, 'fdc-source-health-warn').length >= 1, 'alive uses warn tone class');
    assert(!textOf(runtime.tree).includes('SECRET_ERROR_TEXT'), 'server error field is not leaked to the UI');
    assert(!textOf(runtime.tree).includes('leak.example'), 'server url field is not leaked to the UI');

    // 默认源 dead → 自动改选第一个健康源（百度 ok）。
    const activeAfterHealth = activeSource(runtime);
    assert(activeAfterHealth && textOf(activeAfterHealth).includes('百度网盘'), 'auto-picked the first healthy source');
    assertEqual(activeAfterHealth.props['data-source-health'], 'ok', 'auto-picked source is healthy');
    assert(hasText(runtime.tree, '已优先选择更健康的下载源'), 'auto-pick hint shown');
    assertEqual(healthHint(runtime).props['data-source-health-hint'], 'auto', 'hint kind is auto');
    assert(hasText(healthHint(runtime), '百度网盘'), 'auto hint names the picked provider');
    assertEqual(installLabel(runtime), '安装（百度网盘）', 'install label follows auto-picked provider');
    assert(textOf(activeAfterHealth).includes('已选择'), 'auto-picked source marked 已选择');
    assert(textOf(tButton).includes('选择此源'), 'non-selected source shows 选择此源');
    // 最近检测时间（本地化短格式）。
    const timeNode = findByClass(activeAfterHealth, 'fdc-source-health-time')[0];
    assert(Boolean(timeNode), 'checked time rendered under the health label');
    const timeText = textOf(timeNode);
    assert(timeText.includes('最近检测'), 'checked time label rendered');
    assert(timeText.includes(expectedShortTime(CHECKED_AT)), 'checked time uses short local format');
    assertEqual(timeNode.props.title, undefined, 'time text is visible, not tooltip-only');
    assertEqual(sourceHealthLabel(tButton), '可能失效', 't button still shows dead label after auto-pick');

    // 不因 re-render 重复请求。
    runtime.forceRender();
    await settle([runtime]);
    runtime.forceRender();
    await settle([runtime]);
    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 4, 're-renders do not refetch health');
    assert(activeSource(runtime) && textOf(activeSource(runtime)).includes('百度网盘'), 'auto-pick persists across re-renders');

    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls.length, 1, 'install click after auto-pick');
    assertEqual(app.installCalls[0].game_id, 'b-123', 'install uses auto-selected provider game_id');
    assertEqual(app.installCalls[0].provider, 'baidu', 'install uses auto-selected provider object');

    // 手动点选「提取码未验证」的夸克源：可选中，不再自动切换，auto hint 消失。
    clickElement(app, qButton);
    await settle([runtime]);
    assert(textOf(activeSource(runtime)).includes('夸克网盘'), 'manual click selects alive_pwd_unverified source');
    assertEqual(activeSource(runtime).props['data-source-health'], 'alive_pwd_unverified', 'manual selection keeps its health status');
    assertEqual(healthHint(runtime), null, 'healthy manual selection shows no switch hint');
    assertEqual(installLabel(runtime), '安装（夸克网盘）', 'install label follows manual selection');
    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls[1].game_id, 'q-123', 'install uses manually selected provider game_id');

    // 手动点选可能失效的天翼源：提示切换到健康替代源；安装仍允许（不阻止）。
    clickElement(app, tButton);
    await settle([runtime]);
    const switchHint = healthHint(runtime);
    assert(Boolean(switchHint), 'switch hint shown when active source may be invalid');
    assertEqual(switchHint.props['data-source-health-hint'], 'switch', 'hint kind is switch');
    assert(textOf(switchHint).includes('当前来源可能失效，建议切换到：'), 'switch hint warns current source may be invalid');
    assert(textOf(switchHint).includes('百度网盘'), 'switch hint names first healthy alternative');
    assertEqual(installButton(runtime).props.disabled, false, 'install is not blocked for an invalid source');
    assertEqual(installLabel(runtime), '安装（天翼云盘）', 'install label follows manually chosen dead source');
    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls[2].game_id, 't-123', 'install still uses manually chosen invalid provider game_id');

    // 手动点选后不会再次自动改选。
    runtime.forceRender();
    await settle([runtime]);
    assert(textOf(activeSource(runtime)).includes('天翼云盘'), 'manual choice is not overwritten by auto-pick after re-render');
    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 4, 'manual interaction triggers no refetch');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 2. 用户在健康数据到达前手选源：不被自动覆盖
// ---------------------------------------------------------------------------

async function scenarioManualSelectionBeforeHealthWins() {
    const pending = {};
    for (const id of ['t-123', 'b-123', 'q-123']) pending[id] = deferred();
    const app = createApp({
        get_tianyi_catalog_link_health: (payload) => pending[payload.game_id].promise,
    });
    const item = makeItem({
        providers: [
            providerOpt('t-123', 't', 'tianyi', '天翼云盘'),
            providerOpt('b-123', 'b', 'baidu', '百度网盘'),
            providerOpt('q-123', 'q', 'quark', '夸克网盘'),
        ],
    });
    const runtime = mountDetail(app, makeProps(app, item));
    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 3, '3 concurrent health requests issued');
    clickElement(app, sourceButtonByLabel(runtime, '夸克网盘'));
    await settle([runtime]);
    assert(textOf(activeSource(runtime)).includes('夸克网盘'), 'manual selection applied while health is loading');
    assertEqual(healthHint(runtime), null, 'no hint while health is loading');

    pending['t-123'].resolve(healthOk('t-123', [healthItem('t', 'dead')]));
    pending['b-123'].resolve(healthOk('b-123', [healthItem('b', 'ok')]));
    pending['q-123'].resolve(healthOk('q-123', [healthItem('q', 'alive_pwd_unverified')]));
    await settle([runtime]);

    assert(textOf(activeSource(runtime)).includes('夸克网盘'), 'manual pre-load selection is not overwritten by auto-pick');
    assertEqual(healthHint(runtime), null, 'no auto hint after respecting manual choice');
    assert(!hasText(runtime.tree, '已优先选择更健康的下载源'), 'auto-pick hint must not appear when user already chose');
    assertEqual(sourceHealthLabel(sourceButtonByLabel(runtime, '百度网盘')), '链接正常', 'health labels still render for all sources');
    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls[0].game_id, 'q-123', 'install uses the user-selected provider game_id');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 3. 无记录/失败：未检测、不自动切换、失败静默
// ---------------------------------------------------------------------------

async function scenarioUncheckedAndFailuresSilent() {
    // (a) 200 + items=[] → 全部未检测，不自动切换。
    const app = createApp({
        get_tianyi_catalog_link_health: (payload) => healthOk(payload.game_id, []),
    });
    const runtime = mountDetail(app, makeProps(app, makeItem()));
    await settle([runtime]);
    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 2, 'untracked game queries both provider ids');
    for (const button of sourceButtons(runtime)) {
        assertEqual(sourceHealthLabel(button), '未检测', 'no record shows 未检测');
        assertEqual(button.props['data-source-health'], 'unchecked', 'no record status attr is unchecked');
    }
    assert(textOf(activeSource(runtime)).includes('天翼云盘'), 'no health data does not switch the default source');
    assertEqual(healthHint(runtime), null, 'no hint for unchecked sources');
    assert(!hasText(runtime.tree, '已优先选择更健康的下载源'), 'no auto-pick hint without health data');
    assertEqual(app.toasts.length, 0, 'untracked checks produce no toast');
    assertEqual(installButton(runtime).props.disabled, false, 'install remains available');
    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls[0].game_id, 't-123', 'install keeps default provider game_id without health data');
    runtime.unmount();

    // (b) 请求失败（reject / error 外壳）→ 静默显示未检测、不抛错、不 toast。
    const app2 = createApp({
        get_tianyi_catalog_link_health: (payload) => {
            if (payload.game_id === 't-123') return Promise.reject(new Error('network down'));
            return { status: 'error', message: 'boom', data: { game_id: payload.game_id, items: [], available: false, fetched_at: 1, message: 'boom' } };
        },
    });
    const runtime2 = mountDetail(app2, makeProps(app2, makeItem()));
    await settle([runtime2]);
    for (const button of sourceButtons(runtime2)) {
        assertEqual(sourceHealthLabel(button), '未检测', 'failed health requests degrade to 未检测');
        assert(!hasText(button, '检测中...'), 'loading label is cleared after failure');
    }
    assert(textOf(activeSource(runtime2)).includes('天翼云盘'), 'failed health does not auto-switch');
    assertEqual(healthHint(runtime2), null, 'failed health shows no hint');
    assertEqual(app2.toasts.length, 0, 'failed health is silent (no toast)');
    assert(hasText(runtime2.tree, '测试游戏'), 'detail still renders after health failure');
    assertEqual(installButton(runtime2).props.disabled, false, 'install still works after health failure');
    clickElement(app2, installButton(runtime2));
    assertEqual(app2.installCalls[0].game_id, 't-123', 'install after failure uses default provider');
    runtime2.unmount();

    // (c) 默认源未检测 + 其他源 ok：仍不自动切换（未检测不算可能失效）。
    const app3 = createApp({
        get_tianyi_catalog_link_health: (payload) => payload.game_id === 't-123'
            ? healthOk(payload.game_id, [])
            : healthOk(payload.game_id, [healthItem('b', 'ok')]),
    });
    const runtime3 = mountDetail(app3, makeProps(app3, makeItem()));
    await settle([runtime3]);
    assertEqual(sourceHealthLabel(sourceButtonByLabel(runtime3, '天翼云盘')), '未检测', 'default source is untracked');
    assertEqual(sourceHealthLabel(sourceButtonByLabel(runtime3, '百度网盘')), '链接正常', 'alternative is healthy');
    assert(textOf(activeSource(runtime3)).includes('天翼云盘'), 'untracked default source is NOT auto-switched');
    assertEqual(healthHint(runtime3), null, 'no switch hint when active is untracked');
    runtime3.unmount();
}

// ---------------------------------------------------------------------------
// 4. 切游戏：旧请求迟到不串台；卸载后不再渲染
// ---------------------------------------------------------------------------

async function scenarioGameSwitchAndUnmountRace() {
    const pending = {};
    for (const id of ['a-t', 'a-b', 'b-t', 'b-b']) pending[id] = deferred();
    const app = createApp({
        get_tianyi_catalog_link_health: (payload) => pending[payload.game_id].promise,
    });
    const itemA = makeItem({
        game_id: 'game-a',
        title: '游戏 A',
        providers: [
            providerOpt('a-t', 't', 'tianyi', '天翼云盘', 'A 2.0 GB'),
            providerOpt('a-b', 'b', 'baidu', '百度网盘', 'A 2.0 GB'),
        ],
    });
    const itemB = makeItem({
        game_id: 'game-b',
        title: '游戏 B',
        providers: [
            providerOpt('b-t', 't', 'tianyi', '天翼云盘', 'B 3.0 GB'),
            providerOpt('b-b', 'b', 'baidu', '百度网盘', 'B 3.0 GB'),
        ],
    });
    const runtime = mountDetail(app, makeProps(app, itemA));
    await settle([runtime]);
    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 2, 'game A queries its two provider ids');
    assert(hasText(runtime.tree, '游戏 A'), 'game A detail rendered');

    runtime.setProps(makeProps(app, itemB));
    await settle([runtime]);
    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 4, 'game B queries its own provider ids');
    assert(hasText(runtime.tree, '游戏 B'), 'game B detail rendered');
    for (const button of sourceButtons(runtime)) {
        assertEqual(sourceHealthLabel(button), '检测中...', 'game B shows loading label (old state cleared)');
    }

    // 先返回 B：默认 t dead、b ok → 自动选 B 的百度源。
    pending['b-t'].resolve(healthOk('b-t', [healthItem('t', 'dead')]));
    pending['b-b'].resolve(healthOk('b-b', [healthItem('b', 'ok')]));
    await settle([runtime]);
    assert(textOf(activeSource(runtime)).includes('百度网盘'), 'game B auto-picks its healthy baidu source');
    assert(hasText(activeSource(runtime), 'B 3.0 GB'), 'active source is from game B');
    assertEqual(healthHint(runtime).props['data-source-health-hint'], 'auto', 'game B auto hint rendered');
    assert(hasText(runtime.tree, '已优先选择更健康的下载源'), 'game B auto hint text rendered');

    // A 的旧请求迟到：必须忽略，不能改 B 的标签/选中源。
    pending['a-t'].resolve(healthOk('a-t', [healthItem('t', 'ok')]));
    pending['a-b'].resolve(healthOk('a-b', [healthItem('b', 'dead')]));
    await settle([runtime]);
    assert(textOf(activeSource(runtime)).includes('百度网盘'), 'late game A response does not change game B selection');
    assert(hasText(activeSource(runtime), 'B 3.0 GB'), 'active source still game B');
    assertEqual(activeSource(runtime).props['data-source-health'], 'ok', 'game B active status stays ok');
    assertEqual(sourceHealthLabel(sourceButtonByLabel(runtime, '天翼云盘')), '可能失效', 'game B t label stays from B response');
    assertEqual(sourceHealthLabel(sourceButtonByLabel(runtime, '百度网盘')), '链接正常', 'game B b label stays from B response');
    assert(hasText(runtime.tree, '已优先选择更健康的下载源'), 'game B auto hint not cleared by late A response');
    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 4, 'no extra requests after switching games');
    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls[0].game_id, 'b-b', 'install after game switch uses game B auto-picked provider');

    // 卸载后迟到响应不再触发渲染。
    runtime.unmount();
    const rendersBefore = runtime.renders;
    await settle([runtime]);
    assertEqual(runtime.renders, rendersBefore, 'unmounted modal does not render again');

    const pending2 = { 'c-t': deferred(), 'c-b': deferred() };
    const app2 = createApp({
        get_tianyi_catalog_link_health: (payload) => pending2[payload.game_id].promise,
    });
    const itemC = makeItem({
        game_id: 'game-c',
        title: '游戏 C',
        providers: [
            providerOpt('c-t', 't', 'tianyi', '天翼云盘'),
            providerOpt('c-b', 'b', 'baidu', '百度网盘'),
        ],
    });
    const runtime2 = mountDetail(app2, makeProps(app2, itemC));
    await settle([runtime2]);
    const rendersBefore2 = runtime2.renders;
    runtime2.unmount();
    pending2['c-t'].resolve(healthOk('c-t', [healthItem('t', 'dead')]));
    pending2['c-b'].resolve(healthOk('c-b', [healthItem('b', 'ok')]));
    await settle([runtime2]);
    assertEqual(runtime2.renders, rendersBefore2, 'late responses after unmount are ignored');
    assertEqual(app2.toasts.length, 0, 'late responses after unmount produce no toast');
}

// ---------------------------------------------------------------------------
// 5. 纯函数契约：映射 / 状态 / 去重上限 / 时间 / 响应解包
// ---------------------------------------------------------------------------

function scenarioPureHelpers() {
    const app = createApp({});
    const mod = app.mod;

    // server / provider / provider_label → provider kind
    assertEqual(mod.sourceHealthProviderKind('t'), 't', 'server code t');
    assertEqual(mod.sourceHealthProviderKind('B'), 'b', 'server code uppercase B');
    assertEqual(mod.sourceHealthProviderKind('q'), 'q', 'server code q');
    assertEqual(mod.sourceHealthProviderKind('x'), 'x', 'server code x');
    assertEqual(mod.sourceHealthProviderKind('tianyi'), 't', 'provider tianyi');
    assertEqual(mod.sourceHealthProviderKind('天翼云盘'), 't', 'label 天翼云盘');
    assertEqual(mod.sourceHealthProviderKind('cloud189'), 't', 'alias 189');
    assertEqual(mod.sourceHealthProviderKind('baidu'), 'b', 'provider baidu');
    assertEqual(mod.sourceHealthProviderKind('百度网盘'), 'b', 'label 百度网盘');
    assertEqual(mod.sourceHealthProviderKind('Quark'), 'q', 'provider Quark');
    assertEqual(mod.sourceHealthProviderKind('夸克网盘'), 'q', 'label 夸克网盘');
    assertEqual(mod.sourceHealthProviderKind('xunlei'), 'x', 'provider xunlei');
    assertEqual(mod.sourceHealthProviderKind('迅雷云盘'), 'x', 'label 迅雷云盘');
    assertEqual(mod.sourceHealthProviderKind('other'), '', 'unknown provider kind');
    assertEqual(mod.sourceHealthProviderKind(''), '', 'empty provider kind');
    assertEqual(mod.sourceHealthProviderKindForOption({ server: 'b', provider: 'tianyi', provider_label: '天翼云盘' }), 'b', 'explicit server wins');
    assertEqual(mod.sourceHealthProviderKindForOption({ provider: 'quark', provider_label: '夸克网盘' }), 'q', 'provider fallback');
    assertEqual(mod.sourceHealthProviderKindForOption({ provider_label: '百度网盘' }), 'b', 'label fallback');
    assertEqual(mod.sourceHealthProviderKindForOption({}), '', 'unknown option');

    // 状态 → 文案 / 严重度
    const ok = mod.sourceHealthStatusMeta('ok');
    assertEqual(ok.label, '链接正常', 'ok label');
    assertEqual(ok.tone, 'ok', 'ok tone');
    assertEqual(ok.healthy, true, 'ok is healthy');
    assertEqual(ok.risk, false, 'ok is not risky');
    const alive = mod.sourceHealthStatusMeta('alive_pwd_unverified');
    assertEqual(alive.label, '提取码未验证', 'alive label');
    assertEqual(alive.tone, 'warn', 'alive tone');
    assertEqual(alive.healthy, true, 'alive counts as healthy alternative');
    const missingPwd = mod.sourceHealthStatusMeta('missing_pwd');
    assertEqual(missingPwd.status, 'missing_pwd', 'missing_pwd keeps its own status key');
    assertEqual(missingPwd.label, '缺少提取码', 'missing_pwd label');
    assertEqual(missingPwd.tone, 'bad', 'missing_pwd tone is bad (not unchecked/warn)');
    assertEqual(missingPwd.healthy, false, 'missing_pwd is not healthy');
    assertEqual(missingPwd.risk, true, 'missing_pwd counts as risk');
    for (const status of ['dead', 'error', 'empty', 'pwd_invalid', 'blocked']) {
        const meta = mod.sourceHealthStatusMeta(status);
        assertEqual(meta.label, '可能失效', `${status} label is 可能失效`);
        assertEqual(meta.tone, 'bad', `${status} tone is bad`);
        assertEqual(meta.healthy, false, `${status} is not healthy`);
        assertEqual(meta.risk, true, `${status} counts as risk`);
    }
    for (const status of ['unknown', 'unsupported']) {
        const meta = mod.sourceHealthStatusMeta(status);
        assertEqual(meta.label, '可能失效', `${status} label is 可能失效`);
        assertEqual(meta.tone, 'warn', `${status} tone is warn (less severe)`);
        assertEqual(meta.risk, true, `${status} counts as risk`);
    }
    const unchecked = mod.sourceHealthStatusMeta('');
    assertEqual(unchecked.label, '未检测', 'missing status label');
    assertEqual(unchecked.tone, 'unchecked', 'missing status tone');
    assertEqual(unchecked.risk, false, 'unchecked is not risk');
    assertEqual(mod.sourceHealthStatusMeta('bogus').label, '未检测', 'unknown status degrades to 未检测');
    assertEqual(mod.sourceHealthStatusMeta(null).label, '未检测', 'null status degrades to 未检测');

    // 多来源记录匹配
    const mixed = [{ gameId: 'g1', items: [healthItem('t', 'dead'), healthItem('b', 'ok')] }];
    assertEqual(mod.sourceHealthForOption({ game_id: 'g1', server: 'b' }, mixed).status, 'ok', 'server matching within same game id');
    assertEqual(mod.sourceHealthForOption({ game_id: 'g2', provider_label: '百度网盘' }, mixed).status, 'ok', 'provider_label fallback across entries');
    assertEqual(mod.sourceHealthForOption({ game_id: 'g2', provider: 'xunlei' }, mixed), null, 'no matching server → null');
    const perGame = [
        { gameId: 'g1', items: [healthItem('t', 'dead')] },
        { gameId: 'g2', items: [healthItem('t', 'ok')] },
    ];
    assertEqual(mod.sourceHealthForOption({ game_id: 'g2', server: 't' }, perGame).status, 'ok', 'exact game id entry takes precedence');
    assertEqual(mod.sourceHealthForOption({ game_id: 'g1', server: 't' }, perGame).status, 'dead', 'exact game id entry for g1');
    const labelOnly = [{ gameId: 'g1', items: [healthItem('q', 'alive_pwd_unverified')] }];
    assertEqual(mod.sourceHealthForOption({ game_id: 'gx', provider_label: '夸克网盘' }, labelOnly).status, 'alive_pwd_unverified', 'label maps even without matching game id');
    const otherOnly = [{ gameId: 'gx', items: [healthItem('t', 'ok')] }];
    assertEqual(mod.sourceHealthForOption({ game_id: 'gx', provider: 'other' }, otherOnly).status, 'ok', 'unknown provider falls back to exact game id record');

    // 自动选源：默认 risk + 健康替代（ok / alive）。
    const opt1 = { game_id: 'g1', server: 't' };
    const opt2 = { game_id: 'g2', server: 'b' };
    const opt3 = { game_id: 'g3', server: 'q' };
    const health = [
        { gameId: 'g1', items: [healthItem('t', 'dead')] },
        { gameId: 'g2', items: [healthItem('b', 'alive_pwd_unverified')] },
        { gameId: 'g3', items: [healthItem('q', 'ok')] },
    ];
    assert(mod.sourceHealthAutoPick([opt1, opt2, opt3], health) === opt2, 'auto-pick chooses first healthy alternative in order');
    const healthOkFirst = [
        { gameId: 'g1', items: [healthItem('t', 'blocked')] },
        { gameId: 'g2', items: [healthItem('b', 'ok')] },
        { gameId: 'g3', items: [healthItem('q', 'alive_pwd_unverified')] },
    ];
    assert(mod.sourceHealthAutoPick([opt1, opt2, opt3], healthOkFirst) === opt2, 'auto-pick prefers first healthy (ok before alive) by option order');
    assert(mod.sourceHealthAutoPick([opt1, opt2], [{ gameId: 'g1', items: [healthItem('t', 'missing_pwd')] }, { gameId: 'g2', items: [healthItem('b', 'ok')] }]) === opt2, 'missing_pwd default is risky and auto-switches to a healthy source');
    assertEqual(mod.sourceHealthAutoPick([opt1, opt2], [{ gameId: 'g1', items: [healthItem('t', 'dead')] }, { gameId: 'g2', items: [healthItem('b', 'missing_pwd')] }]), null, 'missing_pwd alternative is not a healthy source');
    assertEqual(mod.sourceHealthAutoPick([opt1, opt2], [{ gameId: 'g1', items: [healthItem('t', 'ok')] }, { gameId: 'g2', items: [healthItem('b', 'dead')] }]), null, 'healthy default → no auto-pick');
    assertEqual(mod.sourceHealthAutoPick([opt1, opt2], [{ gameId: 'g1', items: [] }, { gameId: 'g2', items: [healthItem('b', 'ok')] }]), null, 'untracked default → no auto-pick');
    assertEqual(mod.sourceHealthAutoPick([opt1, opt2], [{ gameId: 'g1', items: [healthItem('t', 'dead')] }, { gameId: 'g2', items: [healthItem('b', 'dead')] }]), null, 'no healthy alternative → no auto-pick');
    assertEqual(mod.sourceHealthAutoPick([opt1, opt2], [{ gameId: 'g1', items: [healthItem('t', 'unknown')] }, { gameId: 'g2', items: [healthItem('b', 'unsupported')] }]), null, 'unknown/unsupported alternative is not healthy');
    assertEqual(mod.sourceHealthAutoPick([opt1, opt2], [{ gameId: 'g1', items: [healthItem('t', 'unknown')] }, { gameId: 'g2', items: [healthItem('b', 'ok')] }]) === opt2, true, 'unknown default counts as risky and can auto-switch');
    assertEqual(mod.sourceHealthAutoPick([opt1], [{ gameId: 'g1', items: [healthItem('t', 'dead')] }]), null, 'single source is never auto-switched');

    // 请求 game_id 去重 / 上限 12 / 回退。
    assertEqual(mod.sourceHealthRequestGameIds(undefined, 'detail-id').join(','), 'detail-id', 'fallback to detail game_id without provider ids');
    const many = [];
    for (let index = 0; index < 20; index += 1) many.push({ game_id: 'g' + index });
    assertEqual(mod.sourceHealthRequestGameIds(many, 'ignored').length, 12, 'request ids capped at 12');
    assertEqual(mod.sourceHealthRequestGameIds([{ game_id: 'a' }, { game_id: 'a' }, { game_id: 'b' }, { game_id: '' }], 'detail').join(','), 'a,b', 'request ids dedupe and drop empties');
    assertEqual(mod.sourceHealthRequestGameIds([{ game_id: 'a' }], 'detail').join(','), 'a', 'detail id not added when provider ids exist');

    // 时间
    assertEqual(mod.formatSourceHealthCheckedAt(CHECKED_AT), expectedShortTime(CHECKED_AT), 'checked_at formatted in local short time');
    assertEqual(mod.formatSourceHealthCheckedAt(null), '', 'null checked_at → empty');
    assertEqual(mod.formatSourceHealthCheckedAt('bad-date'), '', 'invalid checked_at → empty');
    assertEqual(mod.formatSourceHealthCheckedAt(''), '', 'empty checked_at → empty');

    // 响应解包：callable 外壳 / 直接 data / 失败 / 非数组 items。
    const wrapped = mod.sourceHealthEntriesFromResponse(healthOk('g1', [healthItem('b', 'ok')]), 'g1');
    assertEqual(wrapped.gameId, 'g1', 'entries keep requested game id');
    assertEqual(wrapped.items.length, 1, 'envelope data items unwrapped');
    const direct = mod.sourceHealthEntriesFromResponse({ available: true, items: [healthItem('t', 'ok')] }, 'g2');
    assertEqual(direct.items.length, 1, 'direct data object accepted');
    assertEqual(mod.sourceHealthEntriesFromResponse(healthFailure('g1'), 'g1').items.length, 0, 'available:false → empty items');
    assertEqual(mod.sourceHealthEntriesFromResponse({ status: 'error', message: 'x', data: {} }, 'g1').items.length, 0, 'error envelope → empty items');
    assertEqual(mod.sourceHealthEntriesFromResponse(null, 'g1').items.length, 0, 'null response → empty items');
    assertEqual(mod.sourceHealthEntriesFromResponse(healthOk('g1', [{ server: '', status: 'ok' }, { server: 't', status: '' }, healthItem('t', 'ok')]), 'g1').items.length, 1, 'malformed items filtered');
}

// ---------------------------------------------------------------------------
// 6. 单 provider 回退（无 providers 数组时用 props.item.game_id）
// ---------------------------------------------------------------------------

async function scenarioSingleProviderFallback() {
    const app = createApp({
        get_tianyi_catalog_link_health: (payload) => healthOk(payload.game_id, [healthItem('t', 'ok')]),
    });
    const item = {
        game_id: 'single-1',
        title: '单源游戏',
        platform: 'pc',
        size_text: '1.0 GB',
        categories: '动作',
        provider: 'tianyi',
        provider_label: '天翼云盘',
    };
    const runtime = mountDetail(app, makeProps(app, item));
    await settle([runtime]);
    assertEqual(callCount(app, 'get_tianyi_catalog_link_health'), 1, 'single-provider detail makes one request');
    assertDeepEqual(callsNamed(app, 'get_tianyi_catalog_link_health')[0].args[0], { game_id: 'single-1' }, 'single-provider request uses props.item.game_id');
    assertEqual(sourceButtons(runtime).length, 1, 'fallback provider button rendered');
    assertEqual(sourceHealthLabel(sourceButtons(runtime)[0]), '链接正常', 'single-provider health label');
    assertEqual(healthHint(runtime), null, 'no hint for single provider');
    assertEqual(installLabel(runtime), '安装', 'single-provider install button keeps old label');
    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls.length, 1, 'single-provider install clicked');
    assertEqual(app.installCalls[0].game_id, 'single-1', 'single-provider install uses fallback game_id');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 7. 超时：12s 无响应 → 静默降级为未检测，不阻塞页面
// ---------------------------------------------------------------------------

async function scenarioHealthTimeoutIsSilent() {
    const app = createApp({
        get_tianyi_catalog_link_health: () => new Promise(() => {}),
    });
    app.instantTimeoutDelays.add(12000);
    const runtime = mountDetail(app, makeProps(app, makeItem()));
    await settle([runtime]);
    assert(app.windowTimeouts.includes(12000), 'health request is wrapped with the 12s timeout');
    for (const button of sourceButtons(runtime)) {
        assertEqual(sourceHealthLabel(button), '未检测', 'timeout degrades to 未检测');
    }
    assertEqual(healthHint(runtime), null, 'timeout shows no hint');
    assertEqual(app.toasts.length, 0, 'timeout is silent');
    assert(textOf(activeSource(runtime)).includes('天翼云盘'), 'timeout does not switch source');
    assertEqual(installButton(runtime).props.disabled, false, 'install remains available after timeout');
    clickElement(app, installButton(runtime));
    assertEqual(app.installCalls[0].game_id, 't-123', 'install after timeout uses default provider');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 8. Web 1.85.2 新增 missing_pwd：保留标签「缺少提取码」并作为风险源参与自动选源
// ---------------------------------------------------------------------------

async function scenarioMissingPwdStatus() {
    const app = createApp({
        get_tianyi_catalog_link_health: (payload) => {
            if (payload.game_id === 't-123') return healthOk('t-123', [healthItem('t', 'missing_pwd')]);
            if (payload.game_id === 'b-123') return healthOk('b-123', [healthItem('b', 'missing_pwd')]);
            return healthOk('q-123', [healthItem('q', 'ok')]);
        },
    });
    const item = makeItem({
        providers: [
            providerOpt('t-123', 't', 'tianyi', '天翼云盘'),
            providerOpt('b-123', 'b', 'baidu', '百度网盘'),
            providerOpt('q-123', 'q', 'quark', '夸克网盘'),
        ],
    });
    const runtime = mountDetail(app, makeProps(app, item));
    await settle([runtime]);
    const tButton = sourceButtonByLabel(runtime, '天翼云盘');
    const bButton = sourceButtonByLabel(runtime, '百度网盘');
    const qButton = sourceButtonByLabel(runtime, '夸克网盘');
    assert(tButton && bButton && qButton, 'three provider buttons rendered');
    assertEqual(tButton.props['data-source-health'], 'missing_pwd', 't missing_pwd attribute mapped (not dropped)');
    assertEqual(bButton.props['data-source-health'], 'missing_pwd', 'b missing_pwd attribute mapped');
    assertEqual(sourceHealthLabel(tButton), '缺少提取码', 'missing_pwd shows 缺少提取码');
    assertEqual(sourceHealthLabel(bButton), '缺少提取码', 'second missing_pwd shows 缺少提取码');
    assertEqual(sourceHealthLabel(qButton), '链接正常', 'q ok shows 链接正常');
    assert(findByClass(tButton, 'fdc-source-health-bad').length === 1, 'missing_pwd uses bad tone class');
    assert(findByClass(tButton, 'fdc-source-health-unchecked').length === 0, 'missing_pwd is not treated as unchecked');
    // 默认源 missing_pwd（风险）+ 百度 missing_pwd（非健康）→ 自动切到第三个健康源夸克。
    const activeAfterHealth = activeSource(runtime);
    assert(activeAfterHealth && textOf(activeAfterHealth).includes('夸克网盘'), 'auto-pick skips missing_pwd alternatives and picks the healthy source');
    assertEqual(activeAfterHealth.props['data-source-health'], 'ok', 'auto-picked source is healthy');
    assert(hasText(runtime.tree, '已优先选择更健康的下载源'), 'auto-pick hint shown for a missing_pwd default source');
    assertEqual(healthHint(runtime).props['data-source-health-hint'], 'auto', 'hint kind is auto');
    assertEqual(installLabel(runtime), '安装（夸克网盘）', 'install label follows auto-picked healthy provider');
    assert(textOf(tButton).includes('选择此源'), 'missing_pwd source is not marked selected');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------

const SCENARIOS = [
    ['health labels + auto-pick + time + install', scenarioHealthLabelsAndAutoPick],
    ['manual selection before health arrives wins', scenarioManualSelectionBeforeHealthWins],
    ['unchecked / failures silent / no auto-switch', scenarioUncheckedAndFailuresSilent],
    ['game switch race + unmount ignored', scenarioGameSwitchAndUnmountRace],
    ['pure helpers: mapping / status / auto-pick / ids / time / envelope', scenarioPureHelpers],
    ['single-provider fallback request + install', scenarioSingleProviderFallback],
    ['health timeout degrades silently', scenarioHealthTimeoutIsSilent],
    ['missing_pwd: 缺少提取码 label + risk + auto-pick skips it', scenarioMissingPwdStatus],
];

(async () => {
    for (const [name, scenario] of SCENARIOS) {
        const before = checks;
        try {
            await scenario();
        }
        catch (error) {
            console.error(`FAIL [${name}]: ${error && error.stack ? error.stack : error}`);
            process.exit(1);
        }
        console.log(`PASS ${name} (+${checks - before} checks)`);
    }
    console.log(`LINK_HEALTH_UI_HARNESS_OK checks=${checks}`);
    process.exit(0);
})().catch((error) => {
    console.error(error && error.stack ? error.stack : error);
    process.exit(1);
});
