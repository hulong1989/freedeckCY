#!/usr/bin/env node
'use strict';

/**
 * Mod 配置编辑器 + Mod 自动更新检查的行为 harness。
 *
 * 不依赖浏览器 / Decky 运行时：
 *  - 用仓库内可用的 TypeScript 把 src/index.tsx 转成 CommonJS；
 *  - mock react hooks（一个很小的 hooks runtime）、react/jsx-runtime、i18n、DFL、Decky api；
 *  - 真正执行 GameModSection / ModConfigEditorModal，点击按钮、改 textarea、确认弹窗、
 *    驱动 callable 返回值，断言渲染树与调用参数。
 *
 * 覆盖：
 *  1. 自动更新检查：检查中/已检查、只自动检查一次、刷新不重复、5 分钟 TTL、切换游戏重查、
 *     退出登录式卸载 / 旧请求串台不覆盖新游戏结果、可更新数量/角标；
 *  2. 自动检查失败静默（不 toast、不写错误行），手动「检查更新」仍可重试并显示错误；
 *  3. Mod 配置文件列表：首次展开才调用 list、warning/空态、刷新、错误/重试；
 *  4. 编辑器：加载 / 读取失败重试、多行 textarea 值保留换行、Focusable、只读/可编辑按钮、
 *     保存前确认、JSON 校验错误内联、保存成功刷新列表与备份数、恢复最新备份确认与恢复；
 *  5. URL 安装：Nexus 下载直链识别/提示，Nexus 页面链接被前端校验拒绝，http/直链校验不变。
 *
 * 运行：node tests/ui/mod_config_harness.cjs
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SOURCE_PATH = path.join(REPO_ROOT, 'src', 'index.tsx');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

// 给源码临时追加测试导出（不改仓库文件）。
const EXPORT_NAMES = [
    'GameModSection',
    'ModConfigEditorModal',
    'FdcConfirmModal',
    'SteamWorkshopModal',
    'gameModUrlKindText',
    'gameModIsNexusUrl',
    'gameModUrlIsArchivePath',
    'validateGameModSourceUrl',
    'normalizeGameModConfigList',
    'normalizeGameModConfigRead',
    'normalizeGameModConfigBackups',
    'normalizeGameModConfigItem',
    'gameModConfigFormatLabel',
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
    throw new Error('Unable to resolve the "typescript" package for the UI harness');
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
// mocks / hooks runtime
// ---------------------------------------------------------------------------

function ok(data) {
    return { status: 'success', data: data || {} };
}
function err(message) {
    return { status: 'error', message: String(message), data: {} };
}
function deferred() {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
}

function makeI18nStub(app) {
    return {
        getLanguage: () => app.language || 'zh',
        hasLanguage: () => true,
        setLanguage: () => {},
        translateString: (value) => {
            const text = String(value === undefined || value === null ? '' : value);
            if ((app.language || 'zh') !== 'en') return text;
            return typeof app.translateString === 'function' ? app.translateString(text) : text;
        },
        useI18nRoot: (ref) => ref || { current: null },
        useLanguage: () => app.language || 'zh',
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
    let stateUpdates = 0;
    let stateUpdatesAfterUnmount = 0;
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
                if (unmounted) {
                    stateUpdatesAfterUnmount += 1;
                    return;
                }
                stateUpdates += 1;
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
        get stateUpdates() { return stateUpdates; },
        get stateUpdatesAfterUnmount() { return stateUpdatesAfterUnmount; },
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

async function settle(runtimes, maxTicks = 30) {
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

function defaultModItem() {
    return {
        id: 'm1',
        name: 'TestMod',
        version: '1.0.0',
        enabled: true,
        priority: 100,
        file_count: 3,
        size_bytes: 1024,
        loader: 'bepinex',
        kind: 'code-mod',
        author: 'Tester',
        description: 'A mod used by the UI harness',
        warnings: [],
        dependencies: [],
    };
}

function makeModUpdates(gameId, updatable) {
    const count = Math.max(0, Number(updatable) || 0);
    return {
        game_id: gameId,
        items: count > 0 ? [{
            key: 'm1',
            mod_id: 'm1',
            name: 'TestMod',
            source: 'thunderstore',
            source_key: 'thunderstore:test/testmod',
            current_version: '1.0.0',
            latest_version: '2.0.0',
            update_available: true,
            unknown: false,
            error: '',
            page_url: 'https://thunderstore.io/c/test/p/test/testmod/',
        }] : [],
        summary: { total: 1, checked: 1, updatable: count, unknown: 0, failed: 0, cached: false, checked_at: 1700000000 },
        cached: false,
        checked_at: 1700000000,
        message: '',
    };
}

function baseHandlers() {
    return {
        list_tianyi_game_mods: (payload) => ok({
            game_id: payload.game_id,
            game_root: `/games/${payload.game_id}`,
            items: [defaultModItem()],
            conflicts: [],
            profiles: [],
            active_profile: '',
            message: '',
        }),
        get_tianyi_game_mod_loader: (payload) => ok({
            game_id: payload.game_id,
            game_root: `/games/${payload.game_id}`,
            unity: true,
            mono: true,
            installed: [],
            candidates: [],
            recommended: '',
        }),
        get_tianyi_game_mod_dependencies: () => ok({ ok: true, missing: [], mismatched: [], cycles: [], warnings: [], order: [], mods: [] }),
        check_tianyi_game_mod_game_updates: () => ok({
            updated: false,
            previous: { buildid: '100', version_key: 'v1' },
            current: { buildid: '100', version_key: 'v1' },
            changed_fields: [],
            message: '',
        }),
        list_tianyi_game_mod_loader_backups: () => ok({ items: [], total: 0 }),
        check_mod_updates: (payload) => ok(makeModUpdates(payload.game_id, 1)),
        list_tianyi_game_mod_configs: (payload) => ok({
            game_id: payload.game_id,
            game_root: `/games/${payload.game_id}`,
            items: [],
            warnings: [],
            message: '',
        }),
    };
}

function createApp(overrides) {
    const app = {
        calls: [],
        toasts: [],
        modalCalls: [],
        modalHandles: [],
        handlers: Object.assign(baseHandlers(), overrides || {}),
        hookBridge: { current: null },
        language: 'zh',
        translateString: null,
    };
    const dflBase = {
        showModal(content, close, options) {
            app.modalCalls.push({ content, close, options: options || {} });
            const handle = {
                closed: 0,
                Close() {
                    handle.closed += 1;
                    try {
                        if (options && typeof options.fnOnClose === 'function') options.fnOnClose();
                    }
                    catch { /* ignore */ }
                },
            };
            app.modalHandles.push(handle);
            return handle;
        },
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
    app.windowListeners = new Map();

    function makeWindowMock() {
        return {
            setTimeout: (fn, ms, ...args) => setTimeout(fn, ms, ...args),
            clearTimeout: (id) => clearTimeout(id),
            setInterval: (fn, ms, ...args) => setInterval(fn, ms, ...args),
            clearInterval: (id) => clearInterval(id),
            requestAnimationFrame: (fn) => setTimeout(() => fn(Date.now()), 0),
            cancelAnimationFrame: (id) => clearTimeout(id),
            addEventListener(type, listener) {
                if (!app.windowListeners.has(type)) app.windowListeners.set(type, new Set());
                app.windowListeners.get(type).add(listener);
            },
            removeEventListener(type, listener) {
                if (app.windowListeners.has(type)) app.windowListeners.get(type).delete(listener);
            },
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
    const i18nStub = makeI18nStub(app);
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
    assert(app.mod && typeof app.mod.GameModSection === 'function', 'module exports GameModSection');
    assert(app.mod && typeof app.mod.ModConfigEditorModal === 'function', 'module exports ModConfigEditorModal');
    return app;
}

function mountComponent(app, component, props) {
    const runtime = createRuntime(component, props, app.hookBridge);
    runtime.render();
    return runtime;
}
function gameProps(gameId) {
    return { item: { game_id: gameId, title: `Harness Game ${gameId}` }, installed: true };
}
function callsNamed(app, name) {
    return app.calls.filter((entry) => entry.name === name);
}
function callCount(app, name) {
    return callsNamed(app, name).length;
}
function lastCall(app, name) {
    const matches = callsNamed(app, name);
    return matches.length ? matches[matches.length - 1] : null;
}
function lastModal(app) {
    return app.modalCalls[app.modalCalls.length - 1];
}

// ---------------------------------------------------------------------------
// 1. 自动检查：检查中 / 已检查 / 只一次 / 刷新不重复 / 5 分钟 TTL / 切换游戏
// ---------------------------------------------------------------------------

async function scenarioAutoCheckOnceAndTtl() {
    const firstCheck = deferred();
    let checkCalls = 0;
    const app = createApp({
        check_mod_updates: (payload) => {
            checkCalls += 1;
            if (checkCalls === 1) return firstCheck.promise;
            return ok(makeModUpdates(payload.game_id, 1));
        },
    });
    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);

    assertEqual(checkCalls, 1, 'auto check invoked exactly once after first Mod list load');
    assertEqual(callCount(app, 'check_mod_updates'), 1, 'check_mod_updates callable called once');
    const checkCall = lastCall(app, 'check_mod_updates');
    assertDeepEqual(checkCall.args[0], { game_id: 'g1' }, 'auto check passes game_id');
    assert(hasText(runtime.tree, '检查中...'), 'auto check shows lightweight "检查中..." status while in flight');
    const busyButton = findByClass(runtime.tree, 'fdc-mod-check-updates')[0];
    assert(busyButton && busyButton.props.disabled === true, 'manual check button disabled while auto check is running');
    assertEqual(callsNamed(app, 'update_mod').length, 0, 'auto check never calls update_mod');

    firstCheck.resolve(ok(makeModUpdates('g1', 1)));
    await settle([runtime]);
    assertEqual(checkCalls, 1, 'auto check did not loop after responding');
    assert(hasText(runtime.tree, '已检查'), 'auto check shows "已检查" after success');
    assert(hasText(runtime.tree, '有 1 个 Mod 可更新'), 'auto check surfaces updatable count via existing summary row');
    assert(hasText(runtime.tree, '可更新'), 'auto check surfaces update badge for the installed mod');
    assertEqual(callsNamed(app, 'update_mod').length, 0, 'auto check does not auto update');

    // 刷新 Mod 列表会重跑 effect，但 ref 阻止重复自动检查。
    clickElement(app, findByClass(runtime.tree, 'fdc-mod-refresh')[0]);
    await settle([runtime]);
    assertEqual(checkCalls, 1, 'list refresh does not trigger a second automatic check');
    runtime.forceRender();
    await settle([runtime]);
    assertEqual(checkCalls, 1, 're-render does not trigger a second automatic check');

    // 卸载后在 5 分钟 TTL 内重挂载：不自动检查，但显示已检查。
    runtime.unmount();
    const secondRuntime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([secondRuntime]);
    assertEqual(checkCalls, 1, 'remount within 5 minutes skips automatic check');
    assert(hasText(secondRuntime.tree, '已检查'), 'remount within TTL shows lightweight checked state');

    // 超过 5 分钟后重挂载：重新自动检查。
    const realNow = Date.now;
    const baseNow = realNow();
    try {
        Date.now = () => baseNow + 6 * 60 * 1000;
        secondRuntime.unmount();
        const thirdRuntime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
        await settle([thirdRuntime]);
        assertEqual(checkCalls, 2, 'automatic check reruns after the 5 minute TTL');
        assert(hasText(thirdRuntime.tree, '已检查'), 'checked state shown after TTL recheck');

        // 切换游戏：重置 ref / 序号，按新 gameId 重新检查。
        thirdRuntime.setProps(gameProps('g2'));
        await settle([thirdRuntime]);
        assertEqual(checkCalls, 3, 'switching games triggers a new automatic check');
        assertDeepEqual(lastCall(app, 'check_mod_updates').args[0], { game_id: 'g2' }, 'game switch auto check uses new game_id');
        assertDeepEqual(lastCall(app, 'list_tianyi_game_mods').args[0], { game_id: 'g2' }, 'game switch reloads Mod list for new game');
        await settle([thirdRuntime]);
        assertEqual(checkCalls, 3, 'game switch does not cause repeated automatic checks');
        thirdRuntime.unmount();
    }
    finally {
        Date.now = realNow;
    }
    assertEqual(secondRuntime.unmounted, true, 'old runtime stayed unmounted');
}

// ---------------------------------------------------------------------------
// 2. 自动检查失败静默；手动检查 / 重试仍报错
// ---------------------------------------------------------------------------

async function scenarioAutoFailureSilentAndManual() {
    let round = 0;
    const app = createApp({
        check_mod_updates: (payload) => {
            round += 1;
            if (round === 1) return err('自动检查失败-测试');
            return ok(makeModUpdates(payload.game_id, 1));
        },
    });
    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);

    assertEqual(round, 1, 'auto check ran once on mount');
    assertEqual(app.toasts.length, 0, 'failed auto check does not toast');
    assert(!hasText(runtime.tree, '检查 Mod 更新失败'), 'failed auto check does not render an error row');
    assert(!hasText(runtime.tree, '自动检查失败-测试'), 'failed auto check does not leak the error text');
    assert(!hasText(runtime.tree, '已检查'), 'failed auto check does not claim "已检查"');
    const checkButton = findByClass(runtime.tree, 'fdc-mod-check-updates')[0];
    assert(checkButton && checkButton.props.disabled === false, 'manual check remains available after auto failure');

    // 手动检查成功：不受 5 分钟自动检查状态限制（手动强制）。
    clickElement(app, checkButton);
    await settle([runtime]);
    assertEqual(round, 2, 'manual "检查更新" forces another check after auto failure');
    assert(hasText(runtime.tree, '有 1 个 Mod 可更新'), 'manual check success shows updatable count');
    assertEqual(app.toasts.length, 0, 'manual check success does not toast an error');

    // 手动检查失败：允许 toast + 错误行，并提供重试。
    app.handlers.check_mod_updates = () => err('手动检查失败-测试');
    clickElement(app, findByClass(runtime.tree, 'fdc-mod-check-updates')[0]);
    await settle([runtime]);
    assertEqual(app.toasts.length, 1, 'manual check failure toasts once');
    assert(String(app.toasts[0].body || '').includes('手动检查失败-测试'), 'manual check failure toast keeps error text');
    assert(hasText(runtime.tree, '检查 Mod 更新失败：'), 'manual check failure shows error row');
    assert(hasText(runtime.tree, '手动检查失败-测试'), 'manual check failure error text visible');

    // 错误行重试成功后恢复。
    app.handlers.check_mod_updates = (payload) => ok(makeModUpdates(payload.game_id, 1));
    const retryButton = findAllElements(runtime.tree, (node) => isElement(node) && textOf(node).trim() === '重试')[0];
    assert(retryButton && retryButton.props.disabled !== true, 'manual error row exposes enabled retry');
    clickElement(app, retryButton);
    await settle([runtime]);
    assert(hasText(runtime.tree, '有 1 个 Mod 可更新'), 'retry recovers to update summary');
    assert(!hasText(runtime.tree, '检查 Mod 更新失败：'), 'retry clears the error row');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 3. 旧请求 / 卸载 / 切换游戏串台保护
// ---------------------------------------------------------------------------

async function scenarioStaleRequests() {
    const g1Check = deferred();
    const app = createApp({
        check_mod_updates: (payload) => {
            if (payload.game_id === 'g1') return g1Check.promise;
            return ok(makeModUpdates(payload.game_id, 0));
        },
    });
    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);
    assertEqual(callCount(app, 'check_mod_updates'), 1, 'g1 auto check pending');

    runtime.setProps(gameProps('g2'));
    await settle([runtime]);
    assertEqual(callCount(app, 'check_mod_updates'), 2, 'game switch starts g2 check while g1 request is still pending');
    assert(hasText(runtime.tree, '已安装 Mod 均为最新版本'), 'g2 result rendered before stale g1 response arrives');

    g1Check.resolve(ok(makeModUpdates('g1', 9)));
    await settle([runtime]);
    assert(!hasText(runtime.tree, '9 个 Mod 可更新'), 'stale g1 response must not overwrite g2 update summary');
    assert(hasText(runtime.tree, '已安装 Mod 均为最新版本'), 'g2 result survives the stale g1 response');
    runtime.unmount();

    // 卸载后迟到的响应不得再触发 state 更新（renders 不再增长）。
    const lateCheck = deferred();
    let unmountCheckCalls = 0;
    const app2 = createApp({
        check_mod_updates: () => {
            unmountCheckCalls += 1;
            if (unmountCheckCalls === 1) return lateCheck.promise;
            return ok(makeModUpdates('g1', 1));
        },
    });
    const firstRuntime = mountComponent(app2, app2.mod.GameModSection, gameProps('g1'));
    await settle([firstRuntime]);
    const rendersBeforeUnmount = firstRuntime.renders;
    firstRuntime.unmount();
    lateCheck.resolve(ok(makeModUpdates('g1', 1)));
    await settle([firstRuntime]);
    assertEqual(firstRuntime.renders, rendersBeforeUnmount, 'late auto check response after unmount does not re-render');
    assertEqual(app2.toasts.length, 0, 'late response after unmount does not toast');

    const remount = mountComponent(app2, app2.mod.GameModSection, gameProps('g1'));
    await settle([remount]);
    assertEqual(unmountCheckCalls, 2, 'unmounted auto check did not record session success; remount retries');
    assert(hasText(remount.tree, '已检查'), 'remounted auto check completes');
    remount.unmount();
}

// ---------------------------------------------------------------------------
// 3b. R4：GameModSection 其它 loader 的旧响应 / 切游戏 / 卸载 / 重装 / 刷新竞态
// ---------------------------------------------------------------------------

async function scenarioStaleLoaderResponsesOnGameSwitchAndRefresh() {
    const g1List = deferred();
    const g1Deps = deferred();
    const g1Update = deferred();
    const g1Backups = deferred();
    const g1Native = deferred();
    const g1Configs = deferred();
    const app = createApp({
        list_tianyi_game_mods: (payload) => {
            if (payload.game_id === 'g1') return g1List.promise;
            return ok({
                game_id: 'g2',
                game_root: '/games/g2',
                items: [Object.assign(defaultModItem(), { id: 'g2m', name: 'G2_MOD' })],
                conflicts: [],
                profiles: [],
                active_profile: '',
                message: '',
            });
        },
        get_tianyi_game_mod_loader: (payload) => {
            if (payload.game_id === 'g1') {
                return ok({
                    game_id: 'g1',
                    installed: [{ kind: 'bepinex', version: '1.0.0', mod_dir: '/g1/native' }],
                    candidates: [{ kind: 'bepinex', name: 'G1_LOADER', installed: true, recommended: true, version: '1.0.0', mod_dir: '/g1/native' }],
                    recommended: 'bepinex',
                    mod_dir: '/g1/native',
                });
            }
            return ok({
                game_id: 'g2',
                installed: [{ kind: 'bepinex', version: '9.9.9', mod_dir: '/g2/native' }],
                candidates: [{ kind: 'bepinex', name: 'G2_LOADER', installed: true, recommended: true, version: '9.9.9', mod_dir: '/g2/native' }],
                recommended: 'bepinex',
                mod_dir: '/g2/native',
            });
        },
        get_tianyi_game_mod_dependencies: (payload) => {
            if (payload.game_id === 'g1') return g1Deps.promise;
            return ok({ ok: true, missing: [], mismatched: [], cycles: [], warnings: [], order: [], mods: [] });
        },
        check_tianyi_game_mod_game_updates: (payload) => {
            if (payload.game_id === 'g1') return g1Update.promise;
            return ok({
                updated: false,
                previous: { buildid: '1', version_key: 'v1' },
                current: { buildid: '1', version_key: 'v1' },
                changed_fields: [],
                message: '',
            });
        },
        list_tianyi_game_mod_loader_backups: (payload) => {
            if (payload.game_id === 'g1') return g1Backups.promise;
            return ok({ items: [{ id: 'g2-bak', path: '/g2/backups/g2-bak', created_at: 1700000000, files: 2 }], total: 1 });
        },
        scan_tianyi_game_native_mods: (payload) => {
            if (payload.game_id === 'g1') return g1Native.promise;
            return ok({
                loader_kind: 'bepinex',
                mod_dir: '/g2/native',
                supported: true,
                items: [{ name: 'G2_NATIVE', path: '/g2/native/G2_NATIVE', kind: 'dir', enabled: false }],
            });
        },
        list_tianyi_game_mod_configs: (payload) => {
            if (payload.game_id === 'g1') return g1Configs.promise;
            return ok({
                game_id: 'g2',
                game_root: '/games/g2',
                items: [{ id: 'cfg-g2', name: 'G2_CFG', path: 'BepInEx/config/g2.cfg', format: 'cfg', size_bytes: 12, editable: true, backup_count: 0 }],
                warnings: [],
                message: '',
            });
        },
    });
    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);

    assertEqual(callCount(app, 'list_tianyi_game_mods'), 1, 'g1 mod list request in flight');
    assertEqual(callCount(app, 'get_tianyi_game_mod_loader'), 1, 'g1 loader request resolved');
    assertEqual(callCount(app, 'get_tianyi_game_mod_dependencies'), 1, 'g1 dependency request in flight');
    assertEqual(callCount(app, 'check_tianyi_game_mod_game_updates'), 1, 'g1 game update request in flight');
    assertEqual(callCount(app, 'list_tianyi_game_mod_loader_backups'), 1, 'g1 backups request in flight');
    assertEqual(callCount(app, 'scan_tianyi_game_native_mods'), 1, 'g1 native scan request in flight');
    assert(hasText(runtime.tree, 'G1_LOADER'), 'g1 loader state rendered before switch');

    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-toggle')[0]);
    await settle([runtime]);
    assertEqual(callCount(app, 'list_tianyi_game_mod_configs'), 1, 'g1 config list request in flight');

    // 切到 g2：g2 的所有请求立即成功。
    runtime.setProps(gameProps('g2'));
    await settle([runtime]);
    assert(hasText(runtime.tree, 'G2_MOD'), 'g2 mod list rendered');
    assert(hasText(runtime.tree, 'G2_LOADER'), 'g2 loader state rendered');
    assert(hasText(runtime.tree, '未发现依赖问题'), 'g2 dependency result rendered');
    assert(hasText(runtime.tree, '未检测到游戏更新。'), 'g2 game update result rendered');
    assert(hasText(runtime.tree, 'G2_NATIVE'), 'g2 native mods rendered');

    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-toggle')[0]);
    await settle([runtime]);
    assertEqual(callCount(app, 'list_tianyi_game_mod_configs'), 2, 'g2 config list request issued');
    assert(hasText(runtime.tree, 'G2_CFG'), 'g2 config list rendered');

    const backupsButton = findAllElements(
        runtime.tree,
        (node) => isElement(node) && textOf(node).includes('加载器备份') && typeof node.props.onClick === 'function',
    )[0];
    assert(backupsButton, 'loader backups button rendered');
    clickElement(app, backupsButton);
    await settle([runtime]);
    assert(hasText(runtime.tree, '/g2/backups/g2-bak'), 'g2 backup path visible after opening backups');

    // 旧 g1 响应（数据与错误）全部迟到：不得覆盖 g2 状态，也不得触发旧错误行。
    g1List.resolve(ok({
        game_id: 'g1',
        game_root: '/games/g1',
        items: [Object.assign(defaultModItem(), { id: 'g1m', name: 'STALE_G1_MOD' })],
        conflicts: [],
        profiles: [],
        active_profile: '',
        message: '',
    }));
    g1Deps.resolve(ok({ ok: false, missing: [{ mod: 'STALE_G1_DEP', id: 'dep1' }], mismatched: [], cycles: [], warnings: [], order: [], mods: [] }));
    g1Update.resolve(err('STALE_G1_UPDATE_ERR'));
    g1Backups.resolve(ok({ items: [{ id: 'g1-bak', path: '/stale-g1-backup', created_at: 1700000000, files: 1 }], total: 1 }));
    g1Native.resolve(ok({
        loader_kind: 'bepinex',
        mod_dir: '/stale-g1-native',
        supported: true,
        items: [{ name: 'STALE_G1_NATIVE', path: '/stale-g1-native/STALE_G1_NATIVE', kind: 'dir', enabled: true }],
    }));
    g1Configs.resolve(ok({
        game_id: 'g1',
        game_root: '/games/g1',
        items: [{ id: 'cfg-g1', name: 'STALE_G1_CFG', path: 'BepInEx/config/g1.cfg', format: 'cfg', size_bytes: 12, editable: true }],
        warnings: [],
        message: '',
    }));
    await settle([runtime]);

    assert(hasText(runtime.tree, 'G2_MOD'), 'g2 mod list survives stale g1 list');
    assert(!hasText(runtime.tree, 'STALE_G1_MOD'), 'stale g1 mod list discarded');
    assert(hasText(runtime.tree, 'G2_LOADER'), 'g2 loader state survives stale g1 loader');
    assert(!hasText(runtime.tree, 'STALE_G1_LOADER'), 'stale g1 loader discarded');
    assert(hasText(runtime.tree, '未发现依赖问题'), 'g2 deps result survives stale g1 deps');
    assert(!hasText(runtime.tree, 'STALE_G1_DEP'), 'stale g1 dependency issue discarded');
    assert(!hasText(runtime.tree, '缺少依赖 (1)'), 'stale g1 deps do not open the dependency panel');
    assert(hasText(runtime.tree, '未检测到游戏更新。'), 'g2 game update result survives stale g1 update');
    assert(!hasText(runtime.tree, '游戏已更新，Mod 可能失效'), 'stale g1 game update discarded');
    assert(!hasText(runtime.tree, 'STALE_G1_UPDATE_ERR'), 'stale g1 update error discarded');
    assert(hasText(runtime.tree, '/g2/backups/g2-bak'), 'g2 backup list survives stale g1 backups');
    assert(!hasText(runtime.tree, '/stale-g1-backup'), 'stale g1 backups discarded');
    assert(hasText(runtime.tree, 'G2_NATIVE'), 'g2 native mods survive stale g1 native scan');
    assert(!hasText(runtime.tree, 'STALE_G1_NATIVE'), 'stale g1 native scan discarded');
    assert(hasText(runtime.tree, 'G2_CFG'), 'g2 config list survives stale g1 configs');
    assert(!hasText(runtime.tree, 'STALE_G1_CFG'), 'stale g1 config list discarded');
    assert(!hasText(runtime.tree, '读取 Mod 配置文件列表失败'), 'stale g1 config error does not render');

    // 同一游戏内旧 loader 响应：手动「刷新状态」在飞时再点「刷新」发起新请求。
    const staleLoader = deferred();
    app.handlers.get_tianyi_game_mod_loader = () => staleLoader.promise;
    const refreshStatus = findAllElements(
        runtime.tree,
        (node) => isElement(node) && textOf(node) === '刷新状态' && typeof node.props.onClick === 'function',
    )[0];
    assert(refreshStatus, 'loader refresh-status button exists');
    clickElement(app, refreshStatus);
    await settle([runtime]);
    assertEqual(callCount(app, 'get_tianyi_game_mod_loader'), 3, 'manual loader refresh request in flight');

    app.handlers.get_tianyi_game_mod_loader = (payload) => ok({
        game_id: payload.game_id,
        installed: [{ kind: 'bepinex', version: '10.0.0', mod_dir: '/g2/native' }],
        candidates: [{ kind: 'bepinex', name: 'G2_LOADER_FRESH', installed: true, recommended: true, version: '10.0.0', mod_dir: '/g2/native' }],
        recommended: 'bepinex',
        mod_dir: '/g2/native',
    });
    clickElement(app, findByClass(runtime.tree, 'fdc-mod-refresh')[0]);
    await settle([runtime]);
    assert(hasText(runtime.tree, 'G2_LOADER_FRESH'), 'newer loader refresh result rendered');
    staleLoader.resolve(ok({
        game_id: 'g2',
        installed: [{ kind: 'bepinex', version: '0.1.0', mod_dir: '/stale/kind' }],
        candidates: [{ kind: 'bepinex', name: 'STALE_LOADER', installed: true, recommended: true, version: '0.1.0', mod_dir: '/stale/kind' }],
        recommended: 'bepinex',
        mod_dir: '/stale/kind',
    }));
    await settle([runtime]);
    assert(hasText(runtime.tree, 'G2_LOADER_FRESH'), 'newer loader state survives stale earlier refresh');
    assert(!hasText(runtime.tree, 'STALE_LOADER'), 'stale earlier loader refresh discarded');
    runtime.unmount();
}

async function scenarioStaleLoaderResponsesOnUninstallAndReinstall() {
    const firstList = deferred();
    const firstLoader = deferred();
    const firstDeps = deferred();
    const firstUpdate = deferred();
    const firstBackups = deferred();
    const firstConfigs = deferred();
    let listCalls = 0;
    let loaderCalls = 0;
    let depsCalls = 0;
    let updateCalls = 0;
    let backupCalls = 0;
    let configCalls = 0;
    const app = createApp({
        list_tianyi_game_mods: () => {
            listCalls += 1;
            if (listCalls === 1) return firstList.promise;
            return ok({
                game_id: 'g1',
                game_root: '/games/g1',
                items: [Object.assign(defaultModItem(), { id: 'fresh-mod', name: 'FRESH_MOD' })],
                conflicts: [],
                profiles: [],
                active_profile: '',
                message: '',
            });
        },
        get_tianyi_game_mod_loader: () => {
            loaderCalls += 1;
            if (loaderCalls === 1) return firstLoader.promise;
            return ok({
                game_id: 'g1',
                installed: [{ kind: 'bepinex', version: '2.0.0', mod_dir: '/fresh/native' }],
                candidates: [{ kind: 'bepinex', name: 'FRESH_LOADER', installed: true, recommended: true, version: '2.0.0', mod_dir: '/fresh/native' }],
                recommended: 'bepinex',
                mod_dir: '/fresh/native',
            });
        },
        get_tianyi_game_mod_dependencies: () => {
            depsCalls += 1;
            if (depsCalls === 1) return firstDeps.promise;
            return ok({ ok: true, missing: [], mismatched: [], cycles: [], warnings: [], order: [], mods: [] });
        },
        check_tianyi_game_mod_game_updates: () => {
            updateCalls += 1;
            if (updateCalls === 1) return firstUpdate.promise;
            return ok({
                updated: false,
                previous: { buildid: '1', version_key: 'v1' },
                current: { buildid: '1', version_key: 'v1' },
                changed_fields: [],
                message: '',
            });
        },
        list_tianyi_game_mod_loader_backups: () => {
            backupCalls += 1;
            if (backupCalls === 1) return firstBackups.promise;
            return ok({ items: [{ id: 'fresh-bak', path: '/fresh/backups/fresh-bak', created_at: 1700000000, files: 1 }], total: 1 });
        },
        list_tianyi_game_mod_configs: () => {
            configCalls += 1;
            if (configCalls === 1) return firstConfigs.promise;
            return ok({
                game_id: 'g1',
                game_root: '/games/g1',
                items: [{ id: 'cfg-fresh', name: 'FRESH_CFG', path: 'BepInEx/config/fresh.cfg', format: 'cfg', size_bytes: 12, editable: true }],
                warnings: [],
                message: '',
            });
        },
    });
    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);
    assertEqual(listCalls, 1, 'round 1 list in flight');
    assertEqual(loaderCalls, 1, 'round 1 loader in flight');
    assertEqual(depsCalls, 1, 'round 1 deps in flight');
    assertEqual(updateCalls, 1, 'round 1 game update in flight');
    assertEqual(backupCalls, 1, 'round 1 backups in flight');
    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-toggle')[0]);
    await settle([runtime]);
    assertEqual(configCalls, 1, 'round 1 config list in flight');

    // 卸载：立即显示友好提示，并让第一轮在飞请求作废。
    runtime.setProps({ item: { game_id: 'g1', title: 'Harness Game g1' }, installed: false });
    await settle([runtime]);
    assert(hasText(runtime.tree, '游戏未安装，安装后才能添加 Mod。'), 'uninstalled friendly hint visible');
    assert(hasText(runtime.tree, '游戏未安装，安装后才能查看或编辑 Mod 配置文件。'), 'uninstalled config friendly hint visible');
    assert(hasText(runtime.tree, '游戏未安装，无法分析 Mod 依赖。'), 'uninstalled deps friendly hint visible');

    // 重装：第二轮请求全部立即成功。
    runtime.setProps(gameProps('g1'));
    await settle([runtime]);
    assertEqual(listCalls, 2, 'reinstall triggers fresh list request');
    assertEqual(loaderCalls, 2, 'reinstall triggers fresh loader request');
    assertEqual(depsCalls, 2, 'reinstall triggers fresh deps request');
    assertEqual(updateCalls, 2, 'reinstall triggers fresh game update request');
    assertEqual(backupCalls, 2, 'reinstall triggers fresh backups request');
    assert(hasText(runtime.tree, 'FRESH_MOD'), 'fresh mod list rendered after reinstall');
    assert(hasText(runtime.tree, 'FRESH_LOADER'), 'fresh loader rendered after reinstall');
    assert(hasText(runtime.tree, '未发现依赖问题'), 'fresh deps rendered after reinstall');
    assert(hasText(runtime.tree, '未检测到游戏更新。'), 'fresh game update rendered after reinstall');

    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-toggle')[0]);
    await settle([runtime]);
    assertEqual(configCalls, 2, 'reinstall toggle requests fresh config list');
    assert(hasText(runtime.tree, 'FRESH_CFG'), 'fresh config list rendered after reinstall');

    const freshBackupsButton = findAllElements(
        runtime.tree,
        (node) => isElement(node) && textOf(node).includes('加载器备份') && typeof node.props.onClick === 'function',
    )[0];
    assert(freshBackupsButton, 'fresh backups button rendered');
    clickElement(app, freshBackupsButton);
    await settle([runtime]);
    assert(hasText(runtime.tree, '/fresh/backups/fresh-bak'), 'fresh backup path visible after reinstall');

    // 第一轮（卸载前）的旧响应此刻才到：不得覆盖重装后的新状态，也不得显示旧错误。
    firstList.resolve(ok({
        game_id: 'g1',
        game_root: '/games/g1',
        items: [Object.assign(defaultModItem(), { id: 'stale-mod', name: 'STALE_MOD' })],
        conflicts: [],
        profiles: [],
        active_profile: '',
        message: '',
    }));
    firstLoader.resolve(err('STALE_LOADER_ERR'));
    firstDeps.resolve(ok({ ok: false, missing: [{ mod: 'STALE_DEP', id: 'dep1' }], mismatched: [], cycles: [], warnings: [], order: [], mods: [] }));
    firstUpdate.resolve(err('STALE_UPDATE_ERR'));
    firstBackups.resolve(ok({ items: [{ id: 'stale-bak', path: '/stale/backups/stale-bak', created_at: 1700000000, files: 1 }], total: 1 }));
    firstConfigs.resolve(ok({
        game_id: 'g1',
        game_root: '/games/g1',
        items: [{ id: 'cfg-stale', name: 'STALE_CFG', path: 'BepInEx/config/stale.cfg', format: 'cfg', size_bytes: 12, editable: true }],
        warnings: [],
        message: '',
    }));
    await settle([runtime]);

    assert(hasText(runtime.tree, 'FRESH_MOD'), 'fresh mod list survives stale round-1 list');
    assert(!hasText(runtime.tree, 'STALE_MOD'), 'stale round-1 mod list discarded after reinstall');
    assert(hasText(runtime.tree, 'FRESH_LOADER'), 'fresh loader survives stale round-1 loader error');
    assert(!hasText(runtime.tree, 'STALE_LOADER_ERR'), 'stale round-1 loader error discarded');
    assert(hasText(runtime.tree, '未发现依赖问题'), 'fresh deps survive stale round-1 deps');
    assert(!hasText(runtime.tree, 'STALE_DEP'), 'stale round-1 dependency issue discarded');
    assert(hasText(runtime.tree, '未检测到游戏更新。'), 'fresh game update survives stale round-1 update error');
    assert(!hasText(runtime.tree, 'STALE_UPDATE_ERR'), 'stale round-1 update error discarded');
    assert(hasText(runtime.tree, '/fresh/backups/fresh-bak'), 'fresh backup list survives stale round-1 backups');
    assert(!hasText(runtime.tree, '/stale/backups/stale-bak'), 'stale round-1 backups discarded');
    assert(hasText(runtime.tree, 'FRESH_CFG'), 'fresh config list survives stale round-1 configs');
    assert(!hasText(runtime.tree, 'STALE_CFG'), 'stale round-1 config list discarded');
    assertEqual(app.toasts.length, 0, 'stale round-1 errors produce no toast after reinstall');
    runtime.unmount();
}

async function scenarioStaleLoaderResponsesAfterUnmount() {
    const pendingList = deferred();
    const pendingLoader = deferred();
    const pendingDeps = deferred();
    const pendingUpdate = deferred();
    const pendingBackups = deferred();
    let listCalls = 0;
    const app = createApp({
        list_tianyi_game_mods: () => {
            listCalls += 1;
            return pendingList.promise;
        },
        get_tianyi_game_mod_loader: () => pendingLoader.promise,
        get_tianyi_game_mod_dependencies: () => pendingDeps.promise,
        check_tianyi_game_mod_game_updates: () => pendingUpdate.promise,
        list_tianyi_game_mod_loader_backups: () => pendingBackups.promise,
    });
    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);
    assertEqual(listCalls, 1, 'unmount scenario list request in flight');
    const rendersBefore = runtime.renders;
    const callsBefore = app.calls.length;
    runtime.unmount();

    pendingList.resolve(ok({
        game_id: 'g1',
        game_root: '/games/g1',
        items: [Object.assign(defaultModItem(), { id: 'late-mod', name: 'LATE_MOD' })],
        conflicts: [],
        profiles: [],
        active_profile: '',
        message: '',
    }));
    pendingLoader.resolve(ok({ game_id: 'g1', installed: [{ kind: 'bepinex', name: 'LATE_LOADER', version: '1.0.0' }], recommended: 'bepinex' }));
    pendingDeps.resolve(ok({ ok: true, missing: [], mismatched: [], cycles: [], warnings: [], order: [], mods: [] }));
    pendingUpdate.resolve(err('LATE_UPDATE_ERR'));
    pendingBackups.resolve(ok({ items: [{ id: 'late-bak', path: '/late/backups/late-bak', created_at: 1700000000, files: 1 }], total: 1 }));
    await settle([runtime]);

    assertEqual(runtime.renders, rendersBefore, 'late loader responses after unmount never re-render');
    assertEqual(runtime.stateUpdatesAfterUnmount, 0, 'late loader responses after unmount never call setState');
    assertEqual(app.toasts.length, 0, 'late loader errors after unmount never toast');
    assertEqual(app.calls.length, callsBefore, 'late loader responses after unmount trigger no further requests');
}

// ---------------------------------------------------------------------------
// 4. URL 安装：Nexus 下载直链提示；Nexus 页面链接仍被拒绝；旧校验不变
// ---------------------------------------------------------------------------

async function scenarioNexusUrl() {
    const app = createApp();
    const kind = app.mod.gameModUrlKindText;
    const validate = app.mod.validateGameModSourceUrl;
    const validateHttpNexus = () => validate('http://cf-files.nexusmods.com/cdn/123/TestMod.zip').ok;

    assertEqual(kind('https://thunderstore.io/c/test/p/ns/testmod/'), 'Thunderstore 页面', 'Thunderstore page kind');
    assertEqual(kind('https://gamebanana.com/dl/12345'), 'GameBanana 下载链接', 'GameBanana download kind');
    assertEqual(kind('https://example.com/files/TestMod.zip'), '直链 zip', 'plain direct zip kind');
    assertEqual(kind('https://cf-files.nexusmods.com/cdn/123/abc/TestMod-1.0.zip?md5=abc'), 'Nexus 下载直链（压缩包）', 'Nexus CDN zip direct kind');
    assertEqual(kind('https://supporter-files.nexus-cdn.com/123/TestMod.7z?expires=1&sig=2'), 'Nexus 下载直链（压缩包）', 'Nexus CDN 7z direct kind');
    assertEqual(kind('https://www.nexusmods.com/somegame/mods/123'), '', 'Nexus mod page is NOT recognized as installable');
    assertEqual(kind('https://www.nexusmods.com/somegame/mods/123?tab=files&file_id=456'), '', 'Nexus files page is NOT recognized as installable');
    assertEqual(validateHttpNexus(), false, 'http Nexus direct link still fails validation');

    assertEqual(app.mod.gameModIsNexusUrl('https://www.nexusmods.com/somegame/mods/123'), true, 'Nexus host detector covers nexusmods.com');
    assertEqual(app.mod.gameModIsNexusUrl('https://supporter-files.nexus-cdn.com/123/TestMod.7z'), true, 'Nexus host detector covers nexus-cdn.com');
    assertEqual(app.mod.gameModUrlIsArchivePath('/cdn/123/TestMod.zip'), true, 'archive path detector accepts .zip');
    assertEqual(app.mod.gameModUrlIsArchivePath('/somegame/mods/123'), false, 'page path is not an archive path');

    assertEqual(validate('https://www.nexusmods.com/somegame/mods/123').ok, false, 'Nexus page link fails front-end validation');
    assert(String(validate('https://www.nexusmods.com/somegame/mods/123').error).includes('Nexus 页面链接不支持'), 'Nexus page rejection explains direct-link requirement');
    assertEqual(validate('https://cf-files.nexusmods.com/cdn/123/abc/TestMod-1.0.zip?md5=abc').ok, true, 'Nexus archive direct link passes validation');
    assertEqual(validate('https://example.com/Mod.zip').ok, true, 'existing https direct zip still passes');
    assertEqual(validate('https://thunderstore.io/c/test/p/ns/mod/').ok, true, 'existing Thunderstore page still passes');
    assertEqual(validate('http://example.com/Mod.zip').ok, false, 'http link still rejected');
    assertEqual(validate('').ok, false, 'empty link still rejected');
    assertEqual(validate('not a url').ok, false, 'non-URL text still rejected');

    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);
    const openUrlButton = findAllElements(runtime.tree, (node) => isElement(node) && node.type === app.dfl.DialogButton && textOf(node).trim() === '从链接安装')[0];
    assert(openUrlButton && openUrlButton.props.disabled !== true, 'URL install toggle is available');
    clickElement(app, openUrlButton);
    await settle([runtime]);

    const urlText = textOf(runtime.tree);
    assert(urlText.includes('Nexus 下载直链（压缩包）'), 'URL install panel lists Nexus direct download links');
    const urlField = findAllElements(runtime.tree, (node) => isElement(node) && node.type === app.dfl.TextField && node.props.label === 'Mod 链接')[0];
    assert(urlField, 'URL install TextField exists');
    assert(String(urlField.props.description || '').includes('Nexus 下载直链（压缩包）'), 'URL TextField description mentions Nexus download links');

    const setUrl = (value) => {
        const field = findAllElements(runtime.tree, (node) => isElement(node) && node.type === app.dfl.TextField && node.props.label === 'Mod 链接')[0];
        field.props.onChange({ target: { value: value } });
    };
    const clickInstall = () => {
        const buttons = findAllElements(runtime.tree, (node) => isElement(node) && node.type === app.dfl.DialogButton && textOf(node).trim() === '安装' && !node.props.disabled);
        assert(buttons.length >= 1, 'enabled URL install button exists');
        clickElement(app, buttons[buttons.length - 1]);
    };

    setUrl('https://cf-files.nexusmods.com/cdn/123/abc/TestMod-1.0.zip?md5=abc');
    await settle([runtime]);
    const modalCountBefore = app.modalCalls.length;
    clickInstall();
    await settle([runtime]);
    assertEqual(app.modalCalls.length, modalCountBefore + 1, 'Nexus direct link opens install confirmation');
    const nexusConfirm = lastModal(app);
    assertEqual(nexusConfirm.content.props.strTitle, '确认从链接安装 Mod？', 'URL install confirm title');
    assert(String(nexusConfirm.content.props.strDescription || '').includes('Nexus 下载直链（压缩包）'), 'URL confirm recognizes Nexus direct link');
    assert(String(nexusConfirm.content.props.strDescription || '').includes('Nexus 下载直链（压缩包）或直链 zip；请只安装可信来源'), 'URL confirm lists Nexus direct links among supported kinds');
    assertEqual(callsNamed(app, 'install_tianyi_game_mod_from_url').length, 0, 'URL install not called before confirmation');

    // Nexus 页面链接：前端校验直接拒绝，不弹确认框。
    const modalCountPage = app.modalCalls.length;
    setUrl('https://www.nexusmods.com/somegame/mods/123');
    await settle([runtime]);
    clickInstall();
    await settle([runtime]);
    assertEqual(app.modalCalls.length, modalCountPage, 'Nexus page link does not open confirmation');
    assert(hasText(runtime.tree, 'Nexus 页面链接不支持，请使用 Nexus 下载直链（压缩包）'), 'Nexus page link shows direct-link guidance');
    assertEqual(callsNamed(app, 'install_tianyi_game_mod_from_url').length, 0, 'Nexus page link never reaches the install callable');

    // 旧的 http 校验保持不变。
    setUrl('http://example.com/Mod.zip');
    await settle([runtime]);
    clickInstall();
    await settle([runtime]);
    assert(hasText(runtime.tree, '仅支持 https 链接（例如 https://thunderstore.io/package/...）'), 'existing https-only validation is unchanged');
    assertEqual(app.modalCalls.length, modalCountPage, 'http URL does not open confirmation');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 5. 配置列表：首次展开、warning/空态、刷新、错误/重试
// ---------------------------------------------------------------------------

async function scenarioConfigListEmptyAndError() {
    const EMPTY_TEXT = '未发现可编辑配置（BepInEx/config、SMAPI Mods/*/config.json、MelonLoader Preferences 等）。';
    const WARNING = '测试警告：配置目录不可读';
    let listMode = 'empty';
    let listCalls = 0;
    const app = createApp({
        list_tianyi_game_mod_configs: (payload) => {
            listCalls += 1;
            if (listMode === 'error') return err('列表读取失败-测试');
            if (listMode === 'warning') {
                return ok({ game_id: payload.game_id, game_root: `/games/${payload.game_id}`, items: [], warnings: [WARNING], message: '未发现可编辑的 Mod 配置' });
            }
            return ok({ game_id: payload.game_id, game_root: `/games/${payload.game_id}`, items: [], warnings: [], message: '' });
        },
    });
    listMode = 'warning';
    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);
    assertEqual(listCalls, 0, 'config list is not fetched before first expansion');
    assert(hasText(runtime.tree, 'Mod 配置文件'), 'Mod config files panel title rendered');
    assert(hasText(runtime.tree, '展开 Mod 配置文件'), 'collapsed by default with expand button');
    assert(!hasText(runtime.tree, EMPTY_TEXT), 'empty state hidden while collapsed');

    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-toggle')[0]);
    await settle([runtime]);
    assertEqual(listCalls, 1, 'first expansion calls list_tianyi_game_mod_configs');
    assertDeepEqual(lastCall(app, 'list_tianyi_game_mod_configs').args[0], { game_id: 'g1' }, 'list configs payload contains game_id');
    assert(hasText(runtime.tree, EMPTY_TEXT), 'empty state text visible after first expansion');
    assert(hasText(runtime.tree, WARNING), 'backend warning visible after first expansion');
    const warningNodes = findAllElements(runtime.tree, (node) => isElement(node) && textOf(node).trim() === WARNING);
    assert(warningNodes.some((node) => node.props['data-fdc-i18n-skip'] === '1'), 'backend warning is wrapped in data-fdc-i18n-skip');
    assert(hasText(runtime.tree, '收起 Mod 配置文件'), 'toggle label flips after expansion');
    assert(!hasText(runtime.tree, '正在读取 Mod 配置文件列表...'), 'loading text cleared after list response');

    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-toggle')[0]);
    await settle([runtime]);
    assert(!hasText(runtime.tree, EMPTY_TEXT), 'collapse hides config list content');
    assertEqual(listCalls, 1, 'collapse does not refetch');

    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-refresh')[0]);
    await settle([runtime]);
    assertEqual(listCalls, 2, 'config refresh button re-calls list');
    assert(hasText(runtime.tree, EMPTY_TEXT), 'config refresh opens the panel and shows the list');

    listMode = 'error';
    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-refresh')[0]);
    await settle([runtime]);
    assertEqual(listCalls, 3, 'config refresh in error mode still calls list');
    assert(hasText(runtime.tree, '读取 Mod 配置文件列表失败：'), 'config list error row rendered');
    assert(hasText(runtime.tree, '列表读取失败-测试'), 'config list error detail rendered');
    assertEqual(app.toasts.length, 0, 'config list load error is inline (no automatic toast)');
    const retry = findAllElements(runtime.tree, (node) => isElement(node) && node.type === app.dfl.DialogButton && textOf(node).trim() === '重试')[0];
    assert(retry && retry.props.disabled !== true, 'config list error exposes retry button');
    listMode = 'warning';
    clickElement(app, retry);
    await settle([runtime]);
    assertEqual(listCalls, 4, 'config list retry calls list again');
    assert(hasText(runtime.tree, WARNING), 'config list retry recovers warning/empty state');
    assert(!hasText(runtime.tree, '读取 Mod 配置文件列表失败：'), 'config list retry clears error row');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 6. 编辑器：列表 / 只读 / 保存确认 / JSON 错误内联 / 保存成功 / 恢复最新备份
// ---------------------------------------------------------------------------

async function scenarioConfigEditorSaveAndRestore() {
    const itemEditable = {
        id: 'cfg-mymod',
        name: 'MyMod/config.json',
        path: 'Mods/MyMod/config.json',
        format: 'json',
        size_bytes: 2048,
        mtime: 1700000000,
        scope: 'mod',
        mod_id: 'MyMod',
        mod_name: 'MyMod',
        backup_count: 2,
        editable: true,
    };
    const itemReadonly = {
        id: 'cfg-bepinex',
        name: 'BepInEx.cfg',
        path: 'BepInEx/config/BepInEx.cfg',
        format: 'cfg',
        size_bytes: 512,
        mtime: 1700000100,
        scope: 'game',
        mod_id: '',
        mod_name: '',
        backup_count: 0,
        editable: false,
    };
    const INITIAL_TEXT = '{\n  "enabled": true,\n  "name": "MyMod"\n}\n';
    const BAD_TEXT = '{"enabled": false,}';
    const BAD_ERROR = '第 1 行，第 12 列：JSON 解析失败：Unexpected token }';
    let listBackupCount = 2;
    let readText = INITIAL_TEXT;
    let readBackups = [
        { id: 'b-old', created_at: 1700000000, size_bytes: 20 },
        { id: 'b-new', created_at: 1700001000, size_bytes: 30 },
    ];
    let saveMode = 'error';
    let saveCalls = 0;
    let restoreCalls = 0;
    let listCalls = 0;
    let readCalls = 0;

    const app = createApp({
        list_tianyi_game_mod_configs: (payload) => {
            listCalls += 1;
            return ok({
                game_id: payload.game_id,
                game_root: `/games/${payload.game_id}`,
                items: [Object.assign({}, itemEditable, { backup_count: listBackupCount }), itemReadonly],
                warnings: [],
                message: '',
            });
        },
        read_tianyi_game_mod_config: (payload) => {
            readCalls += 1;
            return ok({
                config: Object.assign({}, itemEditable, { backup_count: listBackupCount, text: readText }),
                backups: readBackups,
                message: '已读取配置',
            });
        },
        save_tianyi_game_mod_config: (payload) => {
            saveCalls += 1;
            if (saveMode === 'error') return err(BAD_ERROR);
            listBackupCount = 3;
            readText = payload.text;
            readBackups = [
                { id: 'b-save', created_at: 1700002000, size_bytes: Buffer.byteLength(payload.text, 'utf8') },
                { id: 'b-old', created_at: 1700000000, size_bytes: 20 },
                { id: 'b-new', created_at: 1700001000, size_bytes: 30 },
            ];
            return ok({
                config: Object.assign({}, itemEditable, { backup_count: 3, size_bytes: Buffer.byteLength(payload.text, 'utf8') }),
                backup_id: 'b-save',
                backup_created: true,
                message: '',
            });
        },
        restore_tianyi_game_mod_config_backup: (payload) => {
            restoreCalls += 1;
            listBackupCount = 4;
            readText = INITIAL_TEXT;
            readBackups = [
                { id: 'b-restore', created_at: 1700003000, size_bytes: 40 },
                { id: 'b-save', created_at: 1700002000, size_bytes: 30 },
                { id: 'b-new', created_at: 1700001000, size_bytes: 30 },
                { id: 'b-old', created_at: 1700000000, size_bytes: 20 },
            ];
            return ok({
                config: Object.assign({}, itemEditable, { backup_count: 4 }),
                restored_from: 'b-save',
                backup_created: true,
                message: '',
            });
        },
    });

    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);
    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-toggle')[0]);
    await settle([runtime]);

    assertEqual(listCalls, 1, 'config list loaded after expansion');
    assert(hasText(runtime.tree, 'MyMod/config.json'), 'config list shows editable item name');
    assert(hasText(runtime.tree, 'Mods/MyMod/config.json'), 'config list shows relative path');
    assert(hasText(runtime.tree, 'BepInEx.cfg'), 'config list shows read-only item name');
    assert(hasText(runtime.tree, 'BepInEx/config/BepInEx.cfg'), 'config list shows read-only item path');
    const listPathNodes = findAllElements(runtime.tree, (node) => isElement(node) && textOf(node).trim() === 'Mods/MyMod/config.json');
    assert(listPathNodes.some((node) => node.props['data-fdc-i18n-skip'] === '1'), 'config list path is marked data-fdc-i18n-skip');
    assert(hasText(runtime.tree, 'JSON'), 'config list shows format');
    assert(hasText(runtime.tree, '2.0 KB'), 'config list shows size');
    assert(hasText(runtime.tree, '备份数：2'), 'config list shows backup count');
    assert(hasText(runtime.tree, '作用域：'), 'config list labels scope');
    assert(hasText(runtime.tree, '全局'), 'global scope shown for game-scope config');
    assert(hasText(runtime.tree, '只读'), 'non-editable config shows read-only badge');
    const editButtons = findByClass(runtime.tree, 'fdc-mod-config-edit');
    assertEqual(editButtons.length, 1, 'edit button only for editable config');

    clickElement(app, editButtons[0]);
    await settle([runtime]);
    assertEqual(app.modalCalls.length, 1, 'edit opens editor modal');
    const editorCall = app.modalCalls[0];
    assert(editorCall.content.type === app.mod.ModConfigEditorModal, 'editor modal uses ModConfigEditorModal content');
    assertEqual(editorCall.options.strTitle, 'Mod 配置编辑器', 'editor modal title translated via showFdcModal');
    assertEqual(editorCall.options.bNeverPopOut, true, 'editor modal never pops out');

    const modal = mountComponent(app, app.mod.ModConfigEditorModal, editorCall.content.props);
    await settle([runtime, modal]);
    assertEqual(readCalls, 1, 'editor reads config text once on open');
    assertDeepEqual(lastCall(app, 'read_tianyi_game_mod_config').args[0], { game_id: 'g1', config_id: 'cfg-mymod' }, 'read config payload');

    assertEqual(modal.tree.props['data-fdc-i18n'], '1', 'editor root carries data-fdc-i18n');
    const editorPathNodes = findAllElements(modal.tree, (node) => isElement(node) && textOf(node).trim() === 'Mods/MyMod/config.json');
    assert(editorPathNodes.some((node) => node.props['data-fdc-i18n-skip'] === '1'), 'editor config path is marked data-fdc-i18n-skip');
    const editorText = textOf(modal.tree);
    assert(editorText.includes('MyMod/config.json'), 'editor shows config name');
    assert(editorText.includes('Mods/MyMod/config.json'), 'editor shows config path');
    assert(editorText.includes('JSON'), 'editor shows config format');
    assert(editorText.includes('2.0 KB'), 'editor shows config size');
    assert(editorText.includes('作用域：'), 'editor labels scope');
    assert(editorText.includes('MyMod'), 'editor shows Mod scope name');
    assert(editorText.includes('备份数：2'), 'editor shows backup count');
    assert(editorText.includes('保存会写入游戏目录并先自动备份；不会自动应用或重启游戏。'), 'editor persistently explains save behavior');
    assert(editorText.includes('恢复最新备份'), 'editor shows restore latest backup when backups exist');
    assert(editorText.includes('保存'), 'editor shows save button');
    assert(editorText.includes('关闭'), 'editor shows close button');

    const textareas = findAllElements(modal.tree, (node) => isElement(node) && node.type === 'textarea');
    assertEqual(textareas.length, 1, 'editor renders exactly one native textarea');
    const textarea = textareas[0];
    assertEqual(textarea.props.value, INITIAL_TEXT, 'textarea value preserves config text and newlines');
    assertEqual(textarea.props.disabled, false, 'textarea enabled after load');
    assertEqual(textarea.props['data-fdc-i18n-skip'], '1', 'textarea marked data-fdc-i18n-skip');
    assertEqual(textarea.props.wrap, 'off', 'textarea uses wrap=off for long JSON lines');
    assert(textarea.props.style && textarea.props.style.overflowY === 'auto' && textarea.props.style.maxHeight === '42vh', 'textarea scrolls internally');
    assert(textarea.props.style && textarea.props.style.whiteSpace === 'pre' && textarea.props.style.minHeight === '220px', 'textarea preserves whitespace and has a usable height');
    const focusableWrappers = findAllElements(modal.tree, (node) => isElement(node) && node.type === app.dfl.Focusable && findAllElements(node, (child) => isElement(child) && child.type === 'textarea').length > 0);
    assert(focusableWrappers.length >= 1, 'textarea is wrapped in a DFL.Focusable for gamepad accessibility');
    assert(focusableWrappers.some((wrapper) => typeof wrapper.props.onActivate === 'function' && typeof wrapper.props.onClick === 'function'), 'textarea Focusable exposes onActivate + onClick focusing');

    // 修改文本 → 脏标记出现。
    textarea.props.onChange({ target: { value: BAD_TEXT } });
    await settle([modal]);
    assert(hasText(modal.tree, '未保存的修改'), 'editing marks unsaved changes');
    assertEqual(findAllElements(modal.tree, (node) => isElement(node) && node.type === 'textarea')[0].props.value, BAD_TEXT, 'textarea controlled value updates');

    // 保存 → 确认弹窗（带写入/备份/不自动应用提示）。
    clickElement(app, findByClass(modal.tree, 'fdc-mod-config-save')[0]);
    await settle([modal]);
    assertEqual(app.modalCalls.length, 2, 'save opens a confirm modal');
    const saveConfirm = lastModal(app);
    assertEqual(saveConfirm.content.props.strTitle, '确认保存 Mod 配置？', 'save confirm title');
    assert(String(saveConfirm.content.props.strDescription || '').includes('保存会写入游戏目录并先自动备份；不会自动应用或重启游戏。'), 'save confirm warns about writing/backup/no auto apply');
    assert(String(saveConfirm.content.props.strDescription || '').includes('MyMod/config.json'), 'save confirm includes config name');
    assert(String(saveConfirm.content.props.strDescription || '').includes('Mods/MyMod/config.json'), 'save confirm includes config path');
    assertEqual(saveConfirm.content.props.strOKButtonText, '保存', 'save confirm OK label');
    assertEqual(saveConfirm.content.props.strCancelButtonText, '取消', 'save confirm cancel label');
    assertEqual(saveCalls, 0, 'save callable not invoked before confirmation');

    // 确认保存 → 后端 JSON 校验错误内联显示，不 toast、不刷新列表、不清空正文。
    saveConfirm.content.props.onOK();
    await settle([runtime, modal]);
    assertEqual(saveCalls, 1, 'confirming calls save exactly once');
    assertDeepEqual(lastCall(app, 'save_tianyi_game_mod_config').args[0], { game_id: 'g1', config_id: 'cfg-mymod', text: BAD_TEXT }, 'save payload includes game/config/text');
    assert(hasText(modal.tree, '保存失败：'), 'save failure renders inline prefix');
    assert(hasText(modal.tree, BAD_ERROR), 'JSON validation error from backend is shown inline');
    assertEqual(app.toasts.length, 0, 'inline save validation error does not toast');
    assertEqual(listCalls, 1, 'failed save does not trigger list refresh');
    assertEqual(readCalls, 1, 'failed save does not reload config');
    assertEqual(findAllElements(modal.tree, (node) => isElement(node) && node.type === 'textarea')[0].props.value, BAD_TEXT, 'failed save keeps edited text');
    assert(!hasText(modal.tree, '已保存配置'), 'failed save does not show success notice');

    // 修好后端 → 再次保存成功：更新列表备份数、备份清单和成功提示。
    saveMode = 'ok';
    clickElement(app, findByClass(modal.tree, 'fdc-mod-config-save')[0]);
    await settle([modal]);
    lastModal(app).content.props.onOK();
    await settle([runtime, modal]);
    assertEqual(saveCalls, 2, 'second save after fixing backend');
    assertEqual(readCalls, 2, 'successful save reloads config/backups');
    assertEqual(listCalls, 2, 'successful save refreshes config list backup count');
    assert(hasText(modal.tree, '已保存配置'), 'successful save shows saved notice');
    assert(!hasText(modal.tree, '保存失败：'), 'successful save clears inline error');
    assert(hasText(modal.tree, '备份数：3'), 'editor backup count updated after save');
    assert(hasText(runtime.tree, '备份数：3'), 'list backup count updated after save');
    assertEqual(findAllElements(modal.tree, (node) => isElement(node) && node.type === 'textarea')[0].props.value, BAD_TEXT, 'saved text remains in textarea');

    // 恢复最新备份 → 确认 → 恢复 → 重读正文/备份/列表。
    clickElement(app, findByClass(modal.tree, 'fdc-mod-config-restore')[0]);
    await settle([modal]);
    const restoreConfirm = lastModal(app);
    assertEqual(restoreConfirm.content.props.strTitle, '确认恢复最新备份？', 'restore confirm title');
    assert(String(restoreConfirm.content.props.strDescription || '').includes('将用最新备份覆盖当前配置文件，并在恢复前自动备份当前内容；不会自动应用或重启游戏。'), 'restore confirm explains overwrite + backup + no auto apply');
    assert(String(restoreConfirm.content.props.strDescription || '').includes('最新备份：'), 'restore confirm shows latest backup time label');
    assertEqual(restoreConfirm.content.props.strOKButtonText, '恢复', 'restore confirm OK label');
    restoreConfirm.content.props.onOK();
    await settle([runtime, modal]);
    assertEqual(restoreCalls, 1, 'restoring calls restore callable once');
    assertDeepEqual(lastCall(app, 'restore_tianyi_game_mod_config_backup').args[0], { game_id: 'g1', config_id: 'cfg-mymod', backup_id: 'b-save' }, 'restore picks the newest backup id');
    assertEqual(readCalls, 3, 'restore reloads config text/backups');
    assertEqual(listCalls, 3, 'restore refreshes config list backup count');
    assert(hasText(modal.tree, '已恢复最新备份'), 'restore shows success notice');
    assertEqual(findAllElements(modal.tree, (node) => isElement(node) && node.type === 'textarea')[0].props.value, INITIAL_TEXT, 'restored text loaded back into textarea');
    assert(hasText(modal.tree, '备份数：4'), 'editor backup count updated after restore');
    assert(hasText(runtime.tree, '备份数：4'), 'list backup count updated after restore');

    // 关闭编辑器 → showModal 句柄 Close 被调用。
    clickElement(app, findByClass(modal.tree, 'fdc-mod-config-close')[0]);
    assertEqual(app.modalHandles[0].closed, 1, 'close button closes the editor modal handle');
    modal.unmount();
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 7. 编辑器读取失败 → 内联错误 + 重试
// ---------------------------------------------------------------------------

async function scenarioConfigEditorLoadRetry() {
    const item = {
        id: 'cfg-one',
        name: 'BepInEx.cfg',
        path: 'BepInEx/config/BepInEx.cfg',
        format: 'cfg',
        size_bytes: 100,
        mtime: 1700000000,
        scope: 'game',
        mod_id: '',
        mod_name: '',
        backup_count: 0,
        editable: true,
    };
    let readCalls = 0;
    let readMode = 'error';
    const app = createApp({
        list_tianyi_game_mod_configs: (payload) => ok({
            game_id: payload.game_id,
            game_root: `/games/${payload.game_id}`,
            items: [item],
            warnings: [],
            message: '',
        }),
        read_tianyi_game_mod_config: (payload) => {
            readCalls += 1;
            if (readMode === 'error') return err('读取失败-测试');
            return ok({
                config: Object.assign({}, item, { text: '[Section]\nKey=Value\n' }),
                backups: [],
                message: '',
            });
        },
    });
    const runtime = mountComponent(app, app.mod.GameModSection, gameProps('g1'));
    await settle([runtime]);
    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-toggle')[0]);
    await settle([runtime]);
    clickElement(app, findByClass(runtime.tree, 'fdc-mod-config-edit')[0]);
    await settle([runtime]);
    assertEqual(app.modalCalls.length, 1, 'editor modal opened for read retry scenario');
    const modalCall = app.modalCalls[0];
    const modal = mountComponent(app, app.mod.ModConfigEditorModal, modalCall.content.props);
    await settle([runtime, modal]);
    assertEqual(readCalls, 1, 'read failure path was hit');
    assert(detectLoadError(modal.tree), 'load error block rendered');
    assert(hasText(modal.tree, '读取配置内容失败：'), 'load error label visible');
    assert(hasText(modal.tree, '读取失败-测试'), 'load error detail visible');
    assertEqual(findAllElements(modal.tree, (node) => isElement(node) && node.type === 'textarea').length, 0, 'textarea not rendered before load succeeds');
    const retry = findByClass(modal.tree, 'fdc-mod-config-retry')[0];
    assert(retry && retry.props.disabled !== true, 'load error exposes enabled retry');
    assert(findByClass(modal.tree, 'fdc-mod-config-close').length >= 1, 'load error still offers close');

    readMode = 'ok';
    clickElement(app, retry);
    await settle([runtime, modal]);
    assertEqual(readCalls, 2, 'retry re-reads config');
    assert(!hasText(modal.tree, '读取配置内容失败：'), 'retry clears the load error');
    const textarea = findAllElements(modal.tree, (node) => isElement(node) && node.type === 'textarea')[0];
    assert(textarea, 'textarea appears after retry success');
    assertEqual(textarea.props.value, '[Section]\nKey=Value\n', 'retry loads the config text with newlines intact');
    assertEqual(textarea.props.disabled, false, 'textarea interactive after retry success');
    clickElement(app, findByClass(modal.tree, 'fdc-mod-config-close')[0]);
    assertEqual(app.modalHandles[0].closed, 1, 'close works after retry success');
    modal.unmount();
    runtime.unmount();
}
function detectLoadError(tree) {
    return findAllElements(tree, (node) => hasClass(node, 'fdc-mod-config-editor-load-error')).length > 0;
}

// ---------------------------------------------------------------------------
// 8. 未安装游戏：不请求 Mod 列表 / Mod 配置；只显示友好提示；安装后才请求
// ---------------------------------------------------------------------------

async function scenarioNotInstalledShowsFriendlyHintOnly() {
    const app = createApp();
    const runtime = mountComponent(app, app.mod.GameModSection, {
        item: { game_id: 'g1', title: 'Harness Game g1' },
        installed: false,
    });
    await settle([runtime]);

    assertEqual(callCount(app, 'list_tianyi_game_mods'), 0, 'uninstalled: Mod 列表不发起请求');
    assertEqual(callCount(app, 'list_tianyi_game_mod_configs'), 0, 'uninstalled: Mod 配置列表不发起请求');
    assertEqual(callCount(app, 'get_tianyi_game_mod_loader'), 0, 'uninstalled: 不请求加载器状态');
    assertEqual(callCount(app, 'get_tianyi_game_mod_dependencies'), 0, 'uninstalled: 不请求依赖分析');
    assertEqual(callCount(app, 'check_tianyi_game_mod_game_updates'), 0, 'uninstalled: 不检查游戏更新');
    assertEqual(callCount(app, 'check_mod_updates'), 0, 'uninstalled: 不自动检查 Mod 更新');

    assert(hasText(runtime.tree, '游戏未安装，安装后才能添加 Mod。'), 'uninstalled: 保留友好 Mod 提示');
    assert(hasText(runtime.tree, '游戏未安装，安装后才能查看或编辑 Mod 配置文件。'), 'uninstalled: 显示友好 Mod 配置提示');
    assert(!hasText(runtime.tree, '读取 Mod 列表失败'), 'uninstalled: 不显示红色 Mod 列表错误');
    assert(!hasText(runtime.tree, '读取 Mod 配置文件列表失败'), 'uninstalled: 不显示红色 Mod 配置错误');
    assert(!hasText(runtime.tree, '读取 Mod 加载器失败'), 'uninstalled: 不显示加载器错误');
    const bareEmptyMods = findAllElements(runtime.tree, (node) => isElement(node) && node.props && node.props.children === '还没有 Mod');
    assertEqual(bareEmptyMods.length, 0, 'uninstalled: 不显示“还没有 Mod”空态');
    assertEqual(findByClass(runtime.tree, 'fdc-mod-config-toggle').length, 0, 'uninstalled: 隐藏展开 Mod 配置文件按钮');
    assertEqual(app.toasts.length, 0, 'uninstalled: 不弹错误 toast');

    // 安装完成后（installed 由 false -> true）：自动重新请求 Mod 列表；配置仍等用户展开才请求。
    runtime.setProps({ item: { game_id: 'g1', title: 'Harness Game g1' }, installed: true });
    await settle([runtime]);
    assert(callCount(app, 'list_tianyi_game_mods') >= 1, 'installed: 依赖变化后重新请求 Mod 列表');
    assertEqual(callCount(app, 'list_tianyi_game_mod_configs'), 0, 'installed: 未展开前仍不请求 Mod 配置');
    assert(hasText(runtime.tree, '展开 Mod 配置文件'), 'installed: 出现展开 Mod 配置文件按钮');
    assert(!hasText(runtime.tree, '游戏未安装，安装后才能添加 Mod。'), 'installed: 友好未安装提示消失');

    const toggle = findByClass(runtime.tree, 'fdc-mod-config-toggle')[0];
    assert(toggle, 'installed: 有展开按钮');
    clickElement(app, toggle);
    await settle([runtime]);
    assertEqual(callCount(app, 'list_tianyi_game_mod_configs'), 1, 'installed: 展开后请求 Mod 配置列表');
    runtime.unmount();
}


// ---------------------------------------------------------------------------
// 9. Steam 工坊弹窗关闭可达性（v0.58.29）：onCancel / 顶部关闭 / Escape 兜底
// ---------------------------------------------------------------------------

async function scenarioWorkshopModalDismiss() {
    let closed = 0;
    const app = createApp({
        get_steam_workshop_status: () => ok({ configured: false, valid: false }),
        list_steam_workshop: () => ok({ results: [], total: 0, page: 1 }),
    });
    const runtime = mountComponent(app, app.mod.SteamWorkshopModal, {
        gameId: 'g1',
        gameTitle: 'Harness Game g1',
        appid: '',
        onClose: () => { closed += 1; },
    });
    await settle([runtime]);

    const root = findByClass(runtime.tree, 'fdc-steam-workshop')[0];
    assert(root, 'workshop modal root rendered');
    assertEqual(typeof root.props.onCancel, 'function', 'workshop root Focusable exposes onCancel');
    assertEqual(root.props.onCancelActionDescription, '关闭', 'workshop root cancel description is 关闭');
    root.props.onCancel();
    assertEqual(closed, 1, 'root onCancel closes the workshop modal');

    const topClose = findByClass(runtime.tree, 'fdc-steam-workshop-close')[0];
    assert(topClose, 'top close button exists without scrolling');
    clickElement(app, topClose);
    assertEqual(closed, 2, 'top close button closes the workshop modal');

    const listeners = app.windowListeners.get('keydown');
    assert(listeners && listeners.size >= 1, 'window keydown Escape listener registered');
    const fireKey = (event) => { for (const fn of Array.from(listeners)) fn(event); };
    let prevented = 0;
    fireKey({ key: 'Escape', target: { tagName: 'DIV' }, preventDefault() { prevented += 1; }, stopPropagation() {} });
    assertEqual(closed, 3, 'Escape on window closes the workshop modal');
    assertEqual(prevented, 1, 'Escape handler calls preventDefault');
    fireKey({ key: 'Enter', target: { tagName: 'DIV' }, preventDefault() { prevented += 1; }, stopPropagation() {} });
    assertEqual(closed, 3, 'non-Escape key does not close the workshop modal');
    fireKey({ key: 'Escape', target: { tagName: 'INPUT' }, preventDefault() { prevented += 1; }, stopPropagation() {} });
    assertEqual(closed, 3, 'Escape inside TextField input is not intercepted');
    assertEqual(prevented, 1, 'input Escape is left for the text field/IME');

    // 旧路径：底部「关闭」按钮仍可用。
    const closeButtons = findAllElements(runtime.tree, (node) => isElement(node) && textOf(node) === '关闭');
    assert(closeButtons.length >= 2, 'top and bottom close buttons both rendered');
    const bottomClose = closeButtons.filter((node) => !hasClass(node, 'fdc-steam-workshop-close')).pop();
    assert(bottomClose, 'bottom close button kept');
    clickElement(app, bottomClose);
    assertEqual(closed, 4, 'bottom close button still closes');

    runtime.unmount();
    const after = app.windowListeners.get('keydown');
    assert(!after || after.size === 0, 'window keydown listener cleaned up on unmount');
}

// ---------------------------------------------------------------------------
// 9b. R5：Mod 配置编辑器首屏关闭 / Escape 兜底 / busyRef 忙碌保护 / cleanup
// ---------------------------------------------------------------------------

async function scenarioModConfigEditorDismiss() {
    let closed = 0;
    let saveCalls = 0;
    let onSavedCalls = 0;
    const saveDeferred = deferred();
    const item = {
        id: 'cfg-dismiss',
        name: 'Dismiss/config.json',
        path: 'Mods/Dismiss/config.json',
        format: 'json',
        size_bytes: 64,
        mtime: 1700000000,
        scope: 'mod',
        mod_id: 'Dismiss',
        mod_name: 'Dismiss',
        backup_count: 1,
        editable: true,
    };
    const app = createApp({
        read_tianyi_game_mod_config: () => ok({
            config: Object.assign({}, item, { text: '{"enabled":true}\n' }),
            backups: [{ id: 'b1', created_at: 1700000000, size_bytes: 20 }],
            message: '',
        }),
        save_tianyi_game_mod_config: () => {
            saveCalls += 1;
            return saveDeferred.promise;
        },
    });
    const modal = mountComponent(app, app.mod.ModConfigEditorModal, {
        gameId: 'g1',
        config: item,
        onClose: () => { closed += 1; },
        onSaved: () => { onSavedCalls += 1; },
    });
    await settle([modal]);

    const root = findByClass(modal.tree, 'fdc-mod-config-editor')[0];
    assert(root, 'mod config editor root rendered');
    assertEqual(root.props.style.padding, '44px 2px 10px', 'editor root reserves top safe area for the top close button');
    assertEqual(typeof root.props.onCancel, 'function', 'editor root onCancel wired to closeModal');
    assertEqual(root.props.onCancelActionDescription, '关闭', 'editor root cancel description is 关闭');

    const topClose = findByClass(modal.tree, 'fdc-mod-config-editor-close')[0];
    assert(topClose, 'top close button rendered on first screen');
    assertEqual(textOf(topClose), '关闭', 'top close button label 关闭');
    assertEqual(topClose.props.disabled, false, 'top close enabled before save');
    const ordered = findAllElements(modal.tree, () => true);
    const topCloseIndex = ordered.indexOf(topClose);
    const textarea = findAllElements(modal.tree, (node) => isElement(node) && node.type === 'textarea')[0];
    assert(textarea, 'editor textarea rendered');
    const textareaIndex = ordered.indexOf(textarea);
    assert(topCloseIndex >= 0 && textareaIndex > topCloseIndex, 'top close button is rendered before the textarea (first screen)');
    assert(topCloseIndex < ordered.indexOf(findByClass(modal.tree, 'fdc-mod-config-editor-actions')[0]), 'top close button is before the bottom actions');

    root.props.onCancel();
    assertEqual(closed, 1, 'root onCancel closes editor (B/Back)');
    clickElement(app, topClose);
    assertEqual(closed, 2, 'top close button closes editor');

    // Escape 兜底：harness 无真实 ref/DOM，helper 退回 window 监听。
    const listeners = app.windowListeners.get('keydown');
    assert(listeners && listeners.size >= 1, 'editor registers window keydown Escape listener');
    const fireKey = (event) => { for (const fn of Array.from(listeners)) fn(event); };
    let prevented = 0;
    fireKey({ key: 'Escape', target: { tagName: 'DIV' }, preventDefault() { prevented += 1; }, stopPropagation() {} });
    assertEqual(closed, 3, 'Escape closes mod config editor');
    assertEqual(prevented, 1, 'Escape handler calls preventDefault');
    fireKey({ key: 'Enter', target: { tagName: 'DIV' }, preventDefault() { prevented += 1; }, stopPropagation() {} });
    assertEqual(closed, 3, 'non-Escape key does not close editor');
    fireKey({ key: 'Escape', target: { tagName: 'TEXTAREA' }, preventDefault() { prevented += 1; }, stopPropagation() {} });
    assertEqual(closed, 3, 'Escape inside textarea is not intercepted');
    fireKey({ key: 'Escape', target: { tagName: 'INPUT' }, preventDefault() { prevented += 1; }, stopPropagation() {} });
    assertEqual(closed, 3, 'Escape inside input is not intercepted');
    fireKey({ key: 'Escape', target: { tagName: 'DIV', isContentEditable: true }, preventDefault() { prevented += 1; }, stopPropagation() {} });
    assertEqual(closed, 3, 'Escape inside contentEditable is not intercepted');
    assertEqual(prevented, 1, 'input/textarea/contentEditable Escape is left for editing');

    // 忙碌保护：保存中顶部关闭 / onCancel / Escape 都不能关闭（busyRef 守卫）。
    clickElement(app, findByClass(modal.tree, 'fdc-mod-config-save')[0]);
    assertEqual(app.modalCalls.length, 1, 'save opens the confirmation modal');
    app.modalCalls[0].content.props.onOK();
    await settle([modal]);
    assertEqual(saveCalls, 1, 'save request started');
    assertEqual(findByClass(modal.tree, 'fdc-mod-config-editor-close')[0].props.disabled, true, 'top close disabled while saving');
    findByClass(modal.tree, 'fdc-mod-config-editor-close')[0].props.onClick({});
    root.props.onCancel();
    fireKey({ key: 'Escape', target: { tagName: 'DIV' }, preventDefault() {}, stopPropagation() {} });
    await settle([modal]);
    assertEqual(closed, 3, 'busy save blocks top close / onCancel / Escape');

    saveDeferred.resolve(ok({
        config: Object.assign({}, item, { text: '{"enabled":false}\n' }),
        message: '已保存',
    }));
    await settle([modal]);
    assertEqual(onSavedCalls, 1, 'save completion calls onSaved');
    assertEqual(findByClass(modal.tree, 'fdc-mod-config-editor-close')[0].props.disabled, false, 'top close enabled after save finishes');
    clickElement(app, findByClass(modal.tree, 'fdc-mod-config-editor-close')[0]);
    assertEqual(closed, 4, 'top close works after save finishes');

    modal.unmount();
    const after = app.windowListeners.get('keydown');
    assert(!after || after.size === 0, 'window keydown listener cleaned up on unmount');
}

// ---------------------------------------------------------------------------
// 9c. R5：叠加弹窗 Escape 归属（只关最上层）+ 宿主确认框阻挡底层关闭
// ---------------------------------------------------------------------------

async function scenarioModalEscapeStacking() {
    let closedTop = 0;
    let closedBottom = 0;
    const item = {
        id: 'cfg-stack',
        name: 'Stack/config.json',
        path: 'Mods/Stack/config.json',
        format: 'json',
        size_bytes: 32,
        mtime: 1700000000,
        scope: 'mod',
        mod_id: 'Stack',
        mod_name: 'Stack',
        backup_count: 0,
        editable: true,
    };
    const app = createApp({
        read_tianyi_game_mod_config: () => ok({
            config: Object.assign({}, item, { text: '{"stack":true}\n' }),
            backups: [],
            message: '',
        }),
    });
    const bottom = mountComponent(app, app.mod.ModConfigEditorModal, {
        gameId: 'g1',
        config: item,
        onClose: () => { closedBottom += 1; },
        onSaved: () => {},
    });
    const top = mountComponent(app, app.mod.ModConfigEditorModal, {
        gameId: 'g1',
        config: item,
        onClose: () => { closedTop += 1; },
        onSaved: () => {},
    });
    await settle([bottom, top]);
    const listeners = app.windowListeners.get('keydown');
    assert(listeners && listeners.size === 2, 'two stacked modals register two Escape listeners');
    const fireEscape = () => {
        for (const fn of Array.from(listeners)) {
            fn({ key: 'Escape', target: { tagName: 'DIV' }, preventDefault() {}, stopPropagation() {} });
        }
    };
    fireEscape();
    assertEqual(closedTop, 1, 'Escape closes only the topmost stacked modal');
    assertEqual(closedBottom, 0, 'underlying modal stays open on stacked Escape');
    top.unmount();
    fireEscape();
    assertEqual(closedBottom, 1, 'Escape closes the underlying modal after the top one unmounts');
    assertEqual(closedTop, 1, 'top modal was not closed twice');

    // 宿主 FdcConfirmModal（保存确认）挂载在最上层时：Escape 不得连关底层编辑器（避免丢失编辑）。
    clickElement(app, findByClass(bottom.tree, 'fdc-mod-config-save')[0]);
    await settle([bottom]);
    assertEqual(app.modalCalls.length, 1, 'save opens the host confirm modal');
    const confirm = mountComponent(app, app.mod.FdcConfirmModal, app.modalCalls[0].content.props);
    await settle([bottom, confirm]);
    fireEscape();
    assertEqual(closedBottom, 1, 'host confirm modal blocks Escape from closing the editor underneath');
    confirm.unmount();
    fireEscape();
    assertEqual(closedBottom, 2, 'Escape closes the editor again after the confirm modal unmounts');
    bottom.unmount();
    const after = app.windowListeners.get('keydown');
    assert(!after || after.size === 0, 'all keydown listeners cleaned up after unmounting stacked modals');
}

// ---------------------------------------------------------------------------
// 10. Steam 工坊请求竞态：搜索后旧详情迟到 / 清除 Key 后旧列表迟到
// ---------------------------------------------------------------------------

async function scenarioWorkshopStaleResponses() {
    const listCalls = [];
    const detailCalls = [];
    const app = createApp({
        get_steam_workshop_status: () => ok({ configured: true, valid: true, key_tail: 'abcd' }),
        list_steam_workshop: (payload) => {
            const d = deferred();
            listCalls.push({ payload, d });
            return d.promise;
        },
        get_steam_workshop_item: (payload) => {
            const d = deferred();
            detailCalls.push({ payload, d });
            return d.promise;
        },
        clear_steam_workshop_key: () => ok({ configured: false, valid: false }),
    });
    const runtime = mountComponent(app, app.mod.SteamWorkshopModal, {
        gameId: 'g1',
        gameTitle: 'Harness Game g1',
        appid: '',
        onClose: () => {},
    });
    await settle([runtime]);
    assertEqual(listCalls.length, 1, 'initial list request issued');
    listCalls[0].d.resolve(ok({ results: [{ publishedfileid: '100', title: 'Old Item' }], total: 1, page: 1 }));
    await settle([runtime]);

    const oldItem = findAllElements(runtime.tree, (node) => isElement(node) && node.key === 'steam_workshop_item_100')[0];
    assert(oldItem, 'first result row rendered');
    clickElement(app, oldItem);
    await settle([runtime]);
    assertEqual(detailCalls.length, 1, 'clicking a result requests detail');
    assert(hasText(runtime.tree, '正在加载详情...'), 'detail loading shown');

    // 详情请求未返回时发起新搜索：旧详情迟到不得重新挂到新列表上。
    let toolbar = findByClass(runtime.tree, 'fdc-steam-workshop-toolbar')[0];
    let searchButton = findAllElements(toolbar, (node) => isElement(node) && textOf(node) === '搜索' && typeof node.props.onClick === 'function')[0];
    assert(searchButton, 'search button found');
    clickElement(app, searchButton);
    await settle([runtime]);
    assertEqual(listCalls.length, 2, 'search issues a new list request');
    listCalls[1].d.resolve(ok({ results: [{ publishedfileid: '200', title: 'New Item' }], total: 1, page: 1 }));
    await settle([runtime]);
    assert(hasText(runtime.tree, 'New Item'), 'new list rendered');
    assert(!hasText(runtime.tree, '正在加载详情...'), 'new list clears the stale detail loading state');
    detailCalls[0].d.resolve(ok({ publishedfileid: '100', title: 'Old Item', description: 'stale detail body' }));
    await settle([runtime]);
    assertEqual(findByClass(runtime.tree, 'fdc-steam-workshop-detail').length, 0, 'stale detail from the old list is discarded');
    assert(!hasText(runtime.tree, 'stale detail body'), 'stale detail body is not rendered');

    // 清除 Key 时仍有旧列表请求在飞：清除后的空列表不能被旧响应覆盖。
    toolbar = findByClass(runtime.tree, 'fdc-steam-workshop-toolbar')[0];
    searchButton = findAllElements(toolbar, (node) => isElement(node) && textOf(node) === '搜索' && typeof node.props.onClick === 'function')[0];
    clickElement(app, searchButton);
    await settle([runtime]);
    assertEqual(listCalls.length, 3, 'refresh before clear issues a list request');
    const clearButton = findAllElements(
        runtime.tree,
        (node) => isElement(node) && textOf(node) === '清除 Key' && typeof node.props.onClick === 'function',
    )[0];
    assert(clearButton, 'clear key button rendered while configured');
    clickElement(app, clearButton);
    await settle([runtime]);
    assert(!hasText(runtime.tree, 'New Item'), 'clearing the key empties the listing');
    listCalls[2].d.resolve(ok({ results: [{ publishedfileid: '300', title: 'Late Item' }], total: 1, page: 1 }));
    await settle([runtime]);
    assert(!hasText(runtime.tree, 'Late Item'), 'late list response after clearing the key is discarded');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 11. R3：Steam 工坊本地中文兜底 / 状态文案在英文模式补翻译，后端动态中文保持原样
// ---------------------------------------------------------------------------

async function scenarioWorkshopEnglishErrorText() {
    const EN_TEXT = {
        'Steam AppID 必须是数字': 'Steam AppID must be a number',
        '读取 Steam 工坊列表失败': 'Failed to load Steam Workshop list',
        '读取 Steam 工坊列表超时': 'Loading Steam Workshop list timed out',
        '读取 Steam 工坊配置失败': 'Failed to read Steam Workshop configuration',
        '读取 Steam 工坊配置超时': 'Reading Steam Workshop configuration timed out',
        '读取 Steam 工坊详情失败': 'Failed to load Steam Workshop details',
        '读取 Steam 工坊详情超时': 'Loading Steam Workshop details timed out',
        '保存 Steam Web API Key 失败': 'Failed to save Steam Web API Key',
        '清除 Steam Web API Key 失败': 'Failed to clear Steam Web API Key',
        'Steam Web API Key 已保存': 'Steam Web API Key saved',
        '已清除 Steam Web API Key': 'Steam Web API Key cleared',
        '尚未配置 Steam Web API Key，可先打开工坊网页浏览': 'Steam Web API Key is not configured; you can open the Workshop web page first',
        '未获取到 Steam AppID，可用工坊网页搜索，或手动输入 AppID': 'Steam AppID not detected; search the Workshop web page or enter the AppID manually',
        '搜索': 'Search',
        '应用 AppID': 'Apply AppID',
        '清除 Key': 'Clear Key',
    };
    let listMode = 'empty';
    const app = createApp({
        get_steam_workshop_status: () => ok({ configured: true, valid: true, key_tail: 'abcd' }),
        list_steam_workshop: () => {
            if (listMode === 'local-error') return err('读取 Steam 工坊列表失败');
            if (listMode === 'backend-error') return err('后端自定义错误：Key 被拒绝');
            if (listMode === 'needs-key') return ok({ needs_key: true, message: '', results: [], total: 0, page: 1 });
            if (listMode === 'needs-appid') return ok({ needs_appid: true, message: '', results: [], total: 0, page: 1 });
            return ok({ results: [], total: 0, page: 1 });
        },
        clear_steam_workshop_key: () => ok({ configured: false, valid: false }),
    });
    app.language = 'en';
    app.translateString = (text) => Object.prototype.hasOwnProperty.call(EN_TEXT, text) ? EN_TEXT[text] : `EN:${text}`;
    const runtime = mountComponent(app, app.mod.SteamWorkshopModal, {
        gameId: 'g1',
        gameTitle: 'Harness Game g1',
        appid: '12345',
        onClose: () => {},
    });
    await settle([runtime]);

    const clickButton = (label) => {
        const button = findAllElements(runtime.tree, (node) => isElement(node) && textOf(node) === label && typeof node.props.onClick === 'function')[0];
        assert(button, `button ${label} found`);
        clickElement(app, button);
    };
    assert(hasText(runtime.tree, '搜索'), 'workshop search button rendered');

    // 本地兜底错误（超时 / fallback 与词典 key 相同）：英文模式翻译。
    listMode = 'local-error';
    clickButton('搜索');
    await settle([runtime]);
    assert(hasText(runtime.tree, 'Failed to load Steam Workshop list'), 'en: local workshop list error translated');
    assert(!hasText(runtime.tree, '读取 Steam 工坊列表失败'), 'en: local workshop list error raw Chinese not rendered');

    // 后端动态错误：原样显示，不能整句硬翻，也不能套用 EN: 前缀。
    listMode = 'backend-error';
    clickButton('搜索');
    await settle([runtime]);
    assert(hasText(runtime.tree, '后端自定义错误：Key 被拒绝'), 'en: backend dynamic Chinese error kept verbatim');
    assert(!hasText(runtime.tree, 'EN:后端自定义错误'), 'en: backend dynamic error is not passed through translateString');
    assert(!hasText(runtime.tree, 'Failed to load Steam Workshop list'), 'en: previous local error cleared after backend error');

    // 没有 message 的本地兜底（needs_key / needs_appid）：英文模式翻译。
    listMode = 'needs-key';
    clickButton('搜索');
    await settle([runtime]);
    assert(hasText(runtime.tree, 'Steam Web API Key is not configured; you can open the Workshop web page first'), 'en: needs_key local fallback translated');
    assert(!hasText(runtime.tree, '尚未配置 Steam Web API Key，可先打开工坊网页浏览'), 'en: needs_key fallback raw Chinese not rendered');

    listMode = 'needs-appid';
    clickButton('搜索');
    await settle([runtime]);
    assert(hasText(runtime.tree, 'Steam AppID not detected; search the Workshop web page or enter the AppID manually'), 'en: needs_appid local fallback translated');
    assert(!hasText(runtime.tree, '未获取到 Steam AppID，可用工坊网页搜索，或手动输入 AppID'), 'en: needs_appid fallback raw Chinese not rendered');

    // AppID 本地校验错误：英文模式翻译；中文模式保持原文。
    const appidField = findAllElements(runtime.tree, (node) => isElement(node) && node.type === app.dfl.TextField && node.props.label === 'AppID')[0];
    assert(appidField, 'AppID TextField found');
    appidField.props.onChange({ target: { value: 'abc' } });
    await settle([runtime]);
    clickButton('应用 AppID');
    await settle([runtime]);
    assert(hasText(runtime.tree, 'Steam AppID must be a number'), 'en: local AppID validation error translated');
    assert(!hasText(runtime.tree, 'Steam AppID 必须是数字'), 'en: local AppID validation raw Chinese not rendered');

    // 本地成功状态消息：英文模式翻译。
    clickButton('清除 Key');
    await settle([runtime]);
    assert(hasText(runtime.tree, 'Steam Web API Key cleared'), 'en: local clear-key status message translated');
    assert(!hasText(runtime.tree, '已清除 Steam Web API Key'), 'en: clear-key status raw Chinese not rendered');
    runtime.unmount();

    // 中文模式：同样的本地 AppID 校验错误保持中文原文（fdcUiText 语言门控）。
    const zhApp = createApp({
        get_steam_workshop_status: () => ok({ configured: true, valid: true, key_tail: 'abcd' }),
        list_steam_workshop: () => ok({ results: [], total: 0, page: 1 }),
    });
    const zhRuntime = mountComponent(zhApp, zhApp.mod.SteamWorkshopModal, {
        gameId: 'g1',
        gameTitle: 'Harness Game g1',
        appid: '12345',
        onClose: () => {},
    });
    await settle([zhRuntime]);
    const zhAppidField = findAllElements(zhRuntime.tree, (node) => isElement(node) && node.type === zhApp.dfl.TextField && node.props.label === 'AppID')[0];
    zhAppidField.props.onChange({ target: { value: 'abc' } });
    await settle([zhRuntime]);
    const zhApply = findAllElements(zhRuntime.tree, (node) => isElement(node) && textOf(node) === '应用 AppID' && typeof node.props.onClick === 'function')[0];
    assert(zhApply, 'zh: Apply AppID button found');
    clickElement(zhApp, zhApply);
    await settle([zhRuntime]);
    assert(hasText(zhRuntime.tree, 'Steam AppID 必须是数字'), 'zh: local AppID validation error keeps Chinese');
    assert(!hasText(zhRuntime.tree, 'Steam AppID must be a number'), 'zh: local AppID validation error not translated in zh mode');
    zhRuntime.unmount();
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------

const SCENARIOS = [
    ['auto check once + 5min TTL + game switch', scenarioAutoCheckOnceAndTtl],
    ['auto check failure silent + manual refresh', scenarioAutoFailureSilentAndManual],
    ['stale requests / unmount / game switch', scenarioStaleRequests],
    ['stale loader responses: game switch + refresh / uninstall + reinstall / unmount', scenarioStaleLoaderResponsesOnGameSwitchAndRefresh],
    ['stale loader responses: uninstall + reinstall', scenarioStaleLoaderResponsesOnUninstallAndReinstall],
    ['stale loader responses: unmount no setState', scenarioStaleLoaderResponsesAfterUnmount],
    ['Nexus URL hints and validation', scenarioNexusUrl],
    ['config list: expand / warning / empty / refresh / error / retry', scenarioConfigListEmptyAndError],
    ['config editor: save / JSON error / restore backup', scenarioConfigEditorSaveAndRestore],
    ['config editor: load error + retry', scenarioConfigEditorLoadRetry],
    ['not installed: friendly hint only, no requests, reload after install', scenarioNotInstalledShowsFriendlyHintOnly],
    ['workshop modal dismiss: onCancel / top close / Escape / cleanup', scenarioWorkshopModalDismiss],
    ['mod config editor dismiss: top close / onCancel / Escape / busy guard / cleanup', scenarioModConfigEditorDismiss],
    ['modal Escape stacking: only topmost closes + confirm blocks underlying', scenarioModalEscapeStacking],
    ['workshop stale responses: late detail after search / late list after clear key', scenarioWorkshopStaleResponses],
    ['workshop English error/status text: translate local, keep backend Chinese', scenarioWorkshopEnglishErrorText],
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
    console.log(`MOD_CONFIG_UI_HARNESS_OK checks=${checks}`);
    process.exit(0);
})().catch((error) => {
    console.error(error && error.stack ? error.stack : error);
    process.exit(1);
});
