#!/usr/bin/env node
'use strict';

/**
 * Decky Loader 4.0 / @decky/ui 5.x compatibility behaviour harness.
 *
 * 不依赖浏览器 / 真实 Decky 运行时：
 *  - 用仓库内 TypeScript 把 src/index.tsx 转成 CommonJS；
 *  - mock react hooks 依赖、react/jsx-runtime、i18n、DFL 与 loader connect；
 *  - 真正执行模块初始化与 definePlugin() 回调，检查 API 版本、路由注册与标题 class 降级。
 *
 * 覆盖：
 *  1. Decky Loader 4.0.0 的 connect(1..3) 场景：插件只请求 v2，只读取 v2 已有字段，
 *     不访问 v3 新增的 tabsHook；DFL.staticClasses 完全缺失时 titleView 使用 fallback class；
 *  2. Decky Loader 3.3.1（最高支持 v2）：插件同样请求 v2，不触发降级警告；
 *     staticClasses.Title 有值时仍原样使用（不破坏现有标题样式）；
 *  3. staticClasses / gamepadTabbedPageClasses 为空值 / 空 map 时安全降级不抛错；
 *  4. 嵌套 staticClasses 与含非法值的 gamepadTabbedPageClasses 的安全取值；
 *  5. 旧 loader 仅支持 v1 时保留 connect(1) 兜底；
 *  6. 默认导出仍注册 settings / library 两条路由，onDismount 反注册。
 *
 * 运行：node tests/ui/decky4_compat_harness.cjs
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SOURCE_PATH = path.join(REPO_ROOT, 'src', 'index.tsx');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

// 给源码临时追加测试导出（不改仓库文件）。
const EXPORT_NAMES = [
    'resolveStaticClassByKey',
    'getGamepadTabClassMap',
    'getGamepadTabClass',
    'SETTINGS_ROUTE',
    'LIBRARY_ROUTE',
    'toaster',
];
const INSTRUMENTED_SOURCE = `${SOURCE}\n\nexport { ${EXPORT_NAMES.join(', ')} };\n`;

function resolveTypeScript() {
    const candidates = [];
    if (process.env.FDC_TYPESCRIPT_PATH) candidates.push(process.env.FDC_TYPESCRIPT_PATH);
    candidates.push(path.join(REPO_ROOT, 'node_modules', 'typescript'));
    try {
        const pnpmDir = path.join(REPO_ROOT, 'node_modules', '.pnpm');
        for (const entry of fs.readdirSync(pnpmDir)) {
            if (entry.startsWith('typescript@')) {
                candidates.push(path.join(pnpmDir, entry, 'node_modules', 'typescript'));
            }
        }
    } catch {
        /* node_modules/.pnpm 可能不存在 */
    }
    candidates.push('/tmp/fdc-build/node_modules/typescript');
    candidates.push('/private/tmp/fdc-build/node_modules/typescript');
    candidates.push('/tmp/fdc-wasm/node_modules/typescript');
    for (const candidate of candidates) {
        try {
            const ts = require(candidate);
            if (ts && typeof ts.transpileModule === 'function') return ts;
        } catch {
            /* 尝试下一个候选 */
        }
    }
    throw new Error('Unable to resolve the "typescript" package for the Decky 4 compat harness');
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
    if (actual !== expected) {
        throw new Error(`ASSERT FAILED: ${message} (expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)})`);
    }
    checks += 1;
}
function assertDeepEqual(actual, expected, message) {
    const actualText = JSON.stringify(actual);
    const expectedText = JSON.stringify(expected);
    if (actualText !== expectedText) {
        throw new Error(`ASSERT FAILED: ${message} (expected ${expectedText}, got ${actualText})`);
    }
    checks += 1;
}

// ---------------------------------------------------------------------------
// mocks
// ---------------------------------------------------------------------------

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

function makeReact() {
    class Component {
        constructor(props) {
            this.props = props || {};
            this.state = {};
        }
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
        useState: (initial) => [typeof initial === 'function' ? initial() : initial, () => {}],
        useRef: (initial) => ({ current: initial }),
        useCallback: (fn) => fn,
        useMemo: (fn) => fn(),
        useEffect: () => {},
        useLayoutEffect: () => {},
    };
}

function makeDocumentMock() {
    return {
        hidden: false,
        visibilityState: 'visible',
        hasFocus: () => true,
        addEventListener() {},
        removeEventListener() {},
        getElementById: () => null,
        createElement: () => ({ style: {}, setAttribute() {}, appendChild() {}, remove() {} }),
        head: { appendChild() {} },
        body: { appendChild() {} },
        querySelector: () => null,
        querySelectorAll: () => [],
    };
}

function makeBackendApi(app, effectiveVersion) {
    const backend = {
        _version: effectiveVersion,
        call: () => Promise.resolve({ status: 'success', data: {} }),
        callable(name) {
            app.callableNames.push(name);
            return async () => ({ status: 'success', data: {} });
        },
        addEventListener: (event, listener) => listener,
        removeEventListener: () => {},
        routerHook: app.routerHook,
        toaster: { toast: (options) => { app.toasts.push(options || {}); return { dismiss() {} }; } },
        openFilePicker: async () => ({ path: '', realpath: '' }),
        executeInTab: async () => ({ success: true, result: null }),
        fetchNoCors: async () => ({}),
        getExternalResourceURL: (url) => url,
        injectCssIntoTab: () => '',
        removeCssFromTab: () => {},
        useQuickAccessVisible: () => false,
    };
    // 与 Decky Loader 4.0.0 的 connect 一致：v3 才新增 tabsHook。v2 连接下该字段必须不存在，
    // 从而任何对它的访问都会在 harness 中暴露出来。
    if (effectiveVersion >= 3) {
        backend.tabsHook = { add() {}, removeById() {}, addPatch() {}, removePatch() {} };
    }
    return new Proxy(backend, {
        get(target, prop, receiver) {
            app.apiAccess.push(String(prop));
            return Reflect.get(target, prop, receiver);
        },
    });
}

function createApp(options = {}) {
    const app = {
        loader: options.loader || 'v4',
        dfl: options.dfl || { staticClasses: {}, gamepadTabbedPageClasses: {} },
        connectCalls: [],
        apiAccess: [],
        warnings: [],
        routes: [],
        removedRoutes: [],
        callableNames: [],
        toasts: [],
    };
    app.routerHook = {
        addRoute(routePath, component) {
            app.routes.push({ path: routePath, component });
        },
        removeRoute(routePath) {
            app.removedRoutes.push(routePath);
        },
    };

    app.window = {
        __DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit: {
            connect(version, pluginName) {
                app.connectCalls.push({ version, pluginName });
                const supported = app.loader === 'v4' ? 3 : app.loader === 'v331' ? 2 : 1;
                // 旧到只支持 v1 的 loader：@decky/api 的 try/catch 会退到 connect(1)。
                if (app.loader === 'v1' && version > 1) {
                    throw new Error(`Unsupported API version ${version}`);
                }
                const effective = Math.max(1, Math.min(version, supported));
                return makeBackendApi(app, effective);
            },
        },
        setTimeout: () => 0,
        clearTimeout: () => {},
        setInterval: () => 0,
        clearInterval: () => {},
        requestAnimationFrame: () => 0,
        cancelAnimationFrame: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        location: { href: '' },
        open: () => {},
        SteamClient: {},
    };
    app.document = makeDocumentMock();

    const react = makeReact();
    const jsxRuntime = makeJsxRuntime();
    const i18n = makeI18nStub();
    function mockRequire(specifier) {
        if (specifier === 'react') return react;
        if (specifier === 'react/jsx-runtime') return jsxRuntime;
        if (specifier === './i18n') return i18n;
        throw new Error(`Unexpected module require in harness: ${specifier}`);
    }

    global.DFL = app.dfl;
    global.window = app.window;
    global.document = app.document;

    const moduleObject = { exports: {} };
    const originalWarn = console.warn;
    console.warn = (...args) => app.warnings.push(args.map(String).join(' '));
    try {
        const moduleFunction = new Function('exports', 'require', 'module', '__filename', '__dirname', MODULE_CODE);
        moduleFunction(moduleObject.exports, mockRequire, moduleObject, SOURCE_PATH, path.dirname(SOURCE_PATH));
    } finally {
        console.warn = originalWarn;
    }
    app.mod = moduleObject.exports;
    assert(app.mod && typeof app.mod.default === 'function', 'module exports the plugin default');
    return app;
}

const EXPECTED_ROUTES = ['/freedeckcy/settings', '/freedeckcy/library'];
const titleClassOf = (plugin) => plugin && plugin.titleView && plugin.titleView.props && plugin.titleView.props.className;

// ---------------------------------------------------------------------------
// scenarios
// ---------------------------------------------------------------------------

function scenarioLoader4ConnectV2AndMissingStaticClasses() {
    const app = createApp({ loader: 'v4', dfl: {} });
    assertEqual(app.connectCalls.length, 1, 'loader 4 connect is called exactly once');
    assertEqual(app.connectCalls[0].version, 2, 'loader 4.0 (v1..v3) is asked for API v2');
    assertEqual(app.connectCalls[0].pluginName, 'FreedeckCY', 'plugin display name is passed to connect');
    for (const field of ['callable', 'routerHook', 'openFilePicker']) {
        assert(app.apiAccess.includes(field), `v2 init reads api.${field}`);
    }
    assert(!app.apiAccess.includes('tabsHook'), 'API v2 init does not touch the v3-only tabsHook field');
    assert(!app.apiAccess.includes('useQuickAccessVisible'), 'unused optional v2 fields are not required');
    assert(!app.warnings.some((line) => /API version|only supports version/.test(line)), 'no API version warning on loader 4');

    app.mod.toaster.toast({ title: 'FreedeckCY', body: 'compat' });
    assert(app.apiAccess.includes('toaster'), 'v2 api.toaster is used lazily by the translated toast wrapper');
    assertEqual(app.toasts.length, 1, 'translated toast reaches api.toaster.toast');
    assertEqual(app.toasts[0].title, 'FreedeckCY', 'toast title is passed through');

    assertEqual(app.mod.resolveStaticClassByKey('Title'), '', 'missing DFL.staticClasses resolves safely to empty string');
    assertEqual(app.mod.getGamepadTabClassMap(), null, 'missing DFL.gamepadTabbedPageClasses returns null');

    const plugin = app.mod.default();
    assertEqual(plugin.name, 'FreedeckCY', 'plugin name matches the manifest/plugin.json identity');
    assertEqual(plugin.titleView && plugin.titleView.type, 'div', 'titleView is a div');
    assertEqual(plugin.titleView.props.children, 'FreedeckCY', 'titleView text uses the display brand');
    assertEqual(titleClassOf(plugin), 'freedeckcy-title-view', 'missing staticClasses.Title uses the fallback class');
    assert(plugin.content && typeof plugin.content === 'object', 'plugin content is created');
    assert(plugin.icon && typeof plugin.icon === 'object', 'plugin icon is created');
    assertDeepEqual(app.routes.map((route) => route.path), EXPECTED_ROUTES, 'settings and library routes are registered');
    assert(app.routes.every((route) => typeof route.component === 'function'), 'both registered routes have components');

    plugin.onDismount();
    assertDeepEqual(app.removedRoutes, EXPECTED_ROUTES, 'onDismount removes both routes');
}

function scenarioLoader331ConnectV2KeepsTitleClass() {
    const app = createApp({
        loader: 'v331',
        dfl: { staticClasses: { Title: 'TITLE_HASH_FROM_UI5' }, gamepadTabbedPageClasses: {} },
    });
    assertEqual(app.connectCalls.length, 1, 'loader 3.3.1 connect is called exactly once');
    assertEqual(app.connectCalls[0].version, 2, 'loader 3.3.1 (max v2) is also asked for API v2');
    assert(!app.apiAccess.includes('tabsHook'), 'loader 3.3.1 path does not access tabsHook');
    assert(!app.warnings.some((line) => /API version|only supports version/.test(line)), 'loader 3.3.1 runs without API warning');

    const plugin = app.mod.default();
    assertEqual(titleClassOf(plugin), 'TITLE_HASH_FROM_UI5', 'existing staticClasses.Title is preserved when present');
}

function scenarioEmptyClassMapsDegradeSafely() {
    const app = createApp({
        loader: 'v4',
        dfl: { staticClasses: { Title: '' }, gamepadTabbedPageClasses: { Tab: '' } },
    });
    assertEqual(app.mod.resolveStaticClassByKey('Title'), '', 'empty static class string resolves to empty string');
    assertEqual(app.mod.resolveStaticClassByKey('TopCapsule'), '', 'absent static class key resolves to empty string');
    assertEqual(app.mod.resolveStaticClassByKey(''), '', 'empty key resolves to empty string');
    assertEqual(app.mod.resolveStaticClassByKey(undefined), '', 'undefined key resolves to empty string');
    assertEqual(app.mod.getGamepadTabClassMap(), null, 'all-empty gamepad class map returns null');
    assertEqual(app.mod.getGamepadTabClass(null, 'Tab'), '', 'null class map returns empty string');
    assertEqual(app.mod.getGamepadTabClass({}, 'Tab'), '', 'empty class map returns empty string');
    assertEqual(app.mod.getGamepadTabClass({ Tab: '   ' }, 'Tab'), '', 'whitespace class name is rejected');

    const savedDfl = global.DFL;
    global.DFL = { staticClasses: null, gamepadTabbedPageClasses: null };
    assertEqual(app.mod.resolveStaticClassByKey('Title'), '', 'null staticClasses resolves to empty string');
    assertEqual(app.mod.getGamepadTabClassMap(), null, 'null gamepadTabbedPageClasses returns null');
    global.DFL = savedDfl;

    const plugin = app.mod.default();
    assertEqual(titleClassOf(plugin), 'freedeckcy-title-view', 'empty staticClasses.Title uses the fallback class');
}

function scenarioNestedAndMalformedClassMaps() {
    const app = createApp({
        loader: 'v4',
        dfl: {
            staticClasses: { Title: 'TITLE_HASH', nested: { TopCapsule: 'CAPSULE_HASH' } },
            gamepadTabbedPageClasses: { Tab: ' TabHash ', Active: 'ActiveHash', Selected: 123 },
        },
    });
    assertEqual(app.mod.resolveStaticClassByKey('Title'), 'TITLE_HASH', 'top-level static class lookup');
    assertEqual(app.mod.resolveStaticClassByKey('TopCapsule'), 'CAPSULE_HASH', 'nested static class lookup still works');
    assertEqual(app.mod.resolveStaticClassByKey('Missing'), '', 'absent nested key resolves to empty string');
    const map = app.mod.getGamepadTabClassMap();
    assert(map !== null && typeof map === 'object', 'usable gamepad class map is returned');
    assertEqual(app.mod.getGamepadTabClass(map, 'Tab'), 'TabHash', 'gamepad class name is trimmed');
    assertEqual(app.mod.getGamepadTabClass(map, 'Active'), 'ActiveHash', 'gamepad active class is returned');
    assertEqual(app.mod.getGamepadTabClass(map, 'Selected'), '', 'non-string class value is ignored');
    assertEqual(app.mod.getGamepadTabClass(map, 'Missing'), '', 'missing gamepad class is empty string');
    const plugin = app.mod.default();
    assertEqual(titleClassOf(plugin), 'TITLE_HASH', 'valid title class is not replaced by fallback');

    app.dfl.gamepadTabbedPageClasses = { Selected: 123 };
    assertEqual(app.mod.getGamepadTabClassMap(), null, 'map with only non-string values is treated as absent');
}

function scenarioLegacyLoaderV1Fallback() {
    const app = createApp({ loader: 'v1', dfl: { staticClasses: {} } });
    assertDeepEqual(
        app.connectCalls.map((entry) => entry.version),
        [2, 1],
        'legacy v1-only loader falls back from connect(2) to connect(1)',
    );
    assert(
        app.warnings.some((line) => line.includes('Requested API version 2') && line.includes('only supports version 1')),
        'legacy loader fallback emits the existing API version warning',
    );
    const plugin = app.mod.default();
    assertEqual(titleClassOf(plugin), 'freedeckcy-title-view', 'fallback title class also works on legacy loader');
    assertDeepEqual(app.routes.map((route) => route.path), EXPECTED_ROUTES, 'legacy loader still registers both routes');
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------

const SCENARIOS = [
    ['loader 4 connect v2 + missing staticClasses', scenarioLoader4ConnectV2AndMissingStaticClasses],
    ['loader 3.3.1 connect v2 + existing Title class', scenarioLoader331ConnectV2KeepsTitleClass],
    ['empty class maps degrade safely', scenarioEmptyClassMapsDegradeSafely],
    ['nested / malformed class maps', scenarioNestedAndMalformedClassMaps],
    ['legacy v1-only loader fallback', scenarioLegacyLoaderV1Fallback],
];

for (const [name, scenario] of SCENARIOS) {
    const before = checks;
    try {
        scenario();
    } catch (error) {
        console.error(`FAIL [${name}]: ${error && error.stack ? error.stack : error}`);
        process.exit(1);
    }
    console.log(`PASS ${name} (+${checks - before} checks)`);
}
console.log(`DECKY4_COMPAT_HARNESS_OK checks=${checks}`);
process.exit(0);
