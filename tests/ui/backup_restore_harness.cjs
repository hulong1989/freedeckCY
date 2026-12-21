#!/usr/bin/env node
'use strict';

/**
 * 备份恢复 2.0 行为 harness。
 *
 * 不依赖浏览器 / Decky 运行时：
 *  - 用仓库内可用的 TypeScript 把 src/index.tsx 转成 CommonJS；
 *  - mock react hooks、react/jsx-runtime、i18n、DFL、Decky api；
 *  - 真正挂载 TianyiToolsTab，点击备份按钮、驱动两次确认弹窗、驱动 callable 返回值，
 *    断言渲染树与调用参数。
 *
 * 覆盖：
 *  1. 无 plan 时执行按钮禁用并说明；挂载/生成计划不会自动调用 restore；
 *  2. 安全计划启用执行按钮；supported=false / reject 动作 / 危险警告时禁用并说明；
 *  2b.「覆盖现有文件」开关默认关闭；切换清空旧 plan/info 并提示重生成；
 *      build 计划透传 overwrite；off+跳过>0 时计划/确认明确警告；执行以 plan.overwrite 为准；
 *  2c. 生成计划后编辑「备份包路径」：旧 plan/info/错误清空、执行禁用、需按新路径重新生成；
 *      同值回调不误清；恢复忙碌时改路径被忽略；无 plan 时不显示误导性重生成提示；
 *  3. 第一次确认（路径 / 目标目录 / 写入覆盖跳过 / 冲突 / 警告 / 不可撤销 / 回滚 / 先导出）
 *     与第二次确认（现有配置可能被覆盖）；两次取消都不调用 restore；确认后 payload 精确为
 *     { zip_path, target_state_dir, plan, dry_run:false }；
 *  4. 恢复中 busy：按钮文案「恢复中...」、导出/检查/计划/再次恢复/路径输入全部禁用；
 *  5. 成功：展示 restored/created/overwritten/skipped/total_bytes/rebuild_required/warnings/message，
 *     toast「备份已恢复」，重启/重载提示，清空过期计划；
 *  6. 失败：原样内联后端错误（plan_mismatch / unsafe_target / 回滚），保留 plan 与重试按钮，
 *     重试仍走两次确认，之后成功恢复；
 *  7. 超时：120000ms 到期 → 内联「恢复备份超时」，保留 plan，迟到响应不覆盖；
 *  8. 动态字段：written/created/overwritten/skipped 别名、actions 回退、state_reloaded=false 提示；
 *  9. 后端返回 dry_run=true/executed=false 时不假装成功。
 *
 * 运行：node tests/ui/backup_restore_harness.cjs
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SOURCE_PATH = path.join(REPO_ROOT, 'src', 'index.tsx');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

// 给源码临时追加测试导出（不改仓库文件）。
const EXPORT_NAMES = [
    'TianyiToolsTab',
    'FdcConfirmModal',
    'backupRestorePlanBlockedReason',
    'backupRestoreSummary',
    'backupRestoreConfirmDescription',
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
    throw new Error('Unable to resolve the "typescript" package for the backup restore harness');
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
// fixtures
// ---------------------------------------------------------------------------

const BACKUP_PATH = '/tmp/freedeck-backup.zip';
const TARGET_DIR = '/tmp/freedeck-state';

function makePlan(overrides) {
    return Object.assign({
        ok: true,
        supported: true,
        bundle_path: BACKUP_PATH,
        display_bundle_path: BACKUP_PATH,
        target_state_dir: TARGET_DIR,
        display_target_dir: TARGET_DIR,
        overwrite: false,
        file_count: 4,
        new_files: 2,
        overwrite_files: 0,
        skipped_files: 2,
        rejected_files: 0,
        total_bytes: 2048,
        conflicts: [
            {
                rel_path: 'library_prefs.json',
                path: `${TARGET_DIR}/library_prefs.json`,
                reason: '目标文件已存在',
                resolution: 'skip',
            },
            {
                rel_path: 'saves/index.json',
                path: `${TARGET_DIR}/saves/index.json`,
                reason: '目标文件已存在',
                resolution: 'skip',
            },
        ],
        warnings: ['目标目录已有 2 个同名文件，默认不覆盖（可设置 overwrite=True）'],
        actions: [
            { rel_path: 'a.json', action: 'write', status: 'new' },
            { rel_path: 'b.json', action: 'write', status: 'new' },
            { rel_path: 'library_prefs.json', action: 'skip', reason: '目标文件已存在且未开启覆盖' },
            { rel_path: 'saves/index.json', action: 'skip', reason: '目标文件已存在且未开启覆盖' },
        ],
        rebuild_required: [{ rel_path: 'covers/index.json', reason: '封面缓存需要重建' }],
    }, overrides || {});
}

function makeOverwritePlan(overrides) {
    return makePlan(Object.assign({
        overwrite: true,
        new_files: 2,
        overwrite_files: 2,
        skipped_files: 0,
        conflicts: [
            {
                rel_path: 'library_prefs.json',
                path: `${TARGET_DIR}/library_prefs.json`,
                reason: '目标文件已存在',
                resolution: 'overwrite',
            },
            {
                rel_path: 'saves/index.json',
                path: `${TARGET_DIR}/saves/index.json`,
                reason: '目标文件已存在',
                resolution: 'overwrite',
            },
        ],
        warnings: [],
        actions: [
            { rel_path: 'a.json', action: 'write', status: 'new' },
            { rel_path: 'b.json', action: 'write', status: 'new' },
            { rel_path: 'library_prefs.json', action: 'write', status: 'overwrite' },
            { rel_path: 'saves/index.json', action: 'write', status: 'overwrite' },
        ],
    }, overrides || {}));
}

function makeUnsafePlan() {
    return makePlan({
        supported: false,
        rejected_files: 1,
        new_files: 1,
        overwrite_files: 0,
        skipped_files: 2,
        conflicts: [
            {
                rel_path: 'link.json',
                path: `${TARGET_DIR}/link.json`,
                reason: '目标文件是符号链接，拒绝覆盖',
                resolution: 'reject',
            },
        ],
        warnings: ['目标目录有 1 个路径无法安全覆盖（符号链接/非目录占用），恢复会被拒绝'],
        actions: [
            { rel_path: 'a.json', action: 'write', status: 'new' },
            { rel_path: 'b.json', action: 'skip' },
            { rel_path: 'c.json', action: 'skip' },
            { rel_path: 'link.json', action: 'reject', reason: '目标文件是符号链接，拒绝覆盖' },
        ],
    });
}

function makeDangerWarningPlan() {
    return makePlan({
        supported: true,
        rejected_files: 0,
        conflicts: [],
        warnings: ['目标目录有 1 个路径无法安全覆盖（符号链接/非目录占用），恢复会被拒绝'],
    });
}

function makeSuccessResult(overrides) {
    return Object.assign({
        ok: true,
        dry_run: false,
        executed: true,
        restored_files: 3,
        created_files: 2,
        overwritten_files: 1,
        skipped_files: 2,
        total_bytes: 2048,
        target_state_dir: TARGET_DIR,
        display_target_dir: TARGET_DIR,
        bundle_path: BACKUP_PATH,
        rebuild_required: [{ rel_path: 'covers/index.json', reason: '封面缓存需要重建' }],
        warnings: ['备份包不含云存档索引，恢复后需要重新上传/同步'],
        requires_restart: true,
        state_reloaded: true,
        message: '备份已恢复到当前状态目录（登录凭据不会恢复，需要重新登录；建议重启插件）',
    }, overrides || {});
}

// ---------------------------------------------------------------------------
// app factory
// ---------------------------------------------------------------------------

function baseHandlers() {
    return {
        get_tianyi_playtime_stats: () => ok({
            totals: { playtime_seconds: 0, playtime_text: '', games: 0, played_games: 0 },
            per_game: [],
            recent: [],
            period_seconds: 0,
            game_count: 0,
            label: '',
            message: '',
        }),
        get_tianyi_download_queue: () => ok({ available: true, items: [], stats: {}, message: '' }),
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
        windowTimeouts: [],
        instantTimeoutDelays: new Set(),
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
    assert(app.mod && typeof app.mod.TianyiToolsTab === 'function', 'module exports TianyiToolsTab');
    assert(app.mod && typeof app.mod.FdcConfirmModal === 'function', 'module exports FdcConfirmModal');
    return app;
}

function mountComponent(app, component, props) {
    const runtime = createRuntime(component, props, app.hookBridge);
    runtime.render();
    return runtime;
}
function mountTools(app) {
    return mountComponent(app, app.mod.TianyiToolsTab, {});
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

async function setBackupPath(app, runtime, value) {
    const field = findByClass(runtime.tree, 'fdc-backup-path')[0];
    assert(field, 'backup path TextField rendered with fdc-backup-path class');
    field.props.onChange({ target: { value } });
    await settle([runtime]);
}

async function planWith(app, runtime, plan) {
    app.handlers.build_tianyi_backup_restore_plan = () => ok(plan);
    const button = findByClass(runtime.tree, 'fdc-backup-plan')[0];
    assert(button, 'generate restore plan button rendered');
    clickElement(app, button);
    await settle([runtime]);
}

function executeButton(runtime) {
    return findByClass(runtime.tree, 'fdc-backup-execute')[0];
}

function openFirstConfirm(app, runtime, kind) {
    const before = app.modalCalls.length;
    const className = kind === 'retry' ? 'fdc-backup-restore-retry' : 'fdc-backup-execute';
    const button = findByClass(runtime.tree, className)[0];
    assert(button, `${kind || 'execute'} button rendered`);
    clickElement(app, button);
    assertEqual(app.modalCalls.length, before + 1, `${kind || 'execute'} opens the first confirmation modal`);
    return app.modalCalls[before];
}

function acceptFirstConfirm(app, first) {
    const before = app.modalCalls.length;
    first.content.props.onOK();
    assertEqual(app.modalCalls.length, before + 1, 'first confirmation opens the second confirmation modal');
    return app.modalCalls[before];
}

function assertDisabled(app, runtime, className, message) {
    const node = findByClass(runtime.tree, className)[0];
    assert(node, `${className} exists`);
    assertEqual(node.props.disabled, true, message || `${className} is disabled`);
    return node;
}

// ---------------------------------------------------------------------------
// 1. 无 plan：执行按钮禁用并说明；不会自动恢复
// ---------------------------------------------------------------------------

async function scenarioNoPlanAndNoAutoRestore() {
    const app = createApp({});
    const runtime = mountTools(app);
    await settle([runtime]);

    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'mount never calls restore_tianyi_backup');
    assertEqual(callCount(app, 'build_tianyi_backup_restore_plan'), 0, 'mount never generates a plan');
    assertEqual(callCount(app, 'get_tianyi_download_queue'), 1, 'download queue loads once on mount');
    await settle([runtime], 20);
    assertEqual(callCount(app, 'get_tianyi_download_queue'), 1, 'resolved download queue does not loop (stable effect deps guard)');
    const overwriteToggle = findByClass(runtime.tree, 'fdc-backup-overwrite')[0];
    assert(overwriteToggle, 'overwrite ToggleField exists');
    assertEqual(overwriteToggle.props.checked, false, 'overwrite toggle defaults off');
    assertEqual(overwriteToggle.props.label, '覆盖现有文件', 'overwrite toggle label');
    const execute = executeButton(runtime);
    assert(execute, 'execute restore button exists even before a plan');
    assertEqual(execute.props.disabled, true, 'execute restore is disabled without a plan');
    assert(hasText(runtime.tree, '执行恢复…'), 'execute button label is 执行恢复…');
    assert(hasText(runtime.tree, '请先生成恢复计划；确认计划后才能执行恢复。'), 'explains why execute is disabled without a plan');

    execute.props.onClick({});
    await settle([runtime]);
    assertEqual(app.modalCalls.length, 0, 'clicking disabled execute without a plan opens no confirmation');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'guarded click without a plan never calls restore');
    assertEqual(callCount(app, 'export_tianyi_backup'), 0, 'nothing else is called on mount');
    assertEqual(app.toasts.length, 0, 'mount produces no toasts');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 2. 计划成功后启用执行；不安全/危险警告时禁用并说明
// ---------------------------------------------------------------------------

async function scenarioPlanGatingAndUnsafePlans() {
    const safePlan = makePlan();
    const app = createApp({});
    const runtime = mountTools(app);
    await settle([runtime]);
    await setBackupPath(app, runtime, BACKUP_PATH);
    await planWith(app, runtime, safePlan);

    assertDeepEqual(lastCall(app, 'build_tianyi_backup_restore_plan').args[0], { path: BACKUP_PATH, zip_path: BACKUP_PATH, overwrite: false }, 'plan request uses the typed path and overwrite:false by default');
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'plan panel shown after plan success');
    assert(hasText(runtime.tree, '覆盖 0'), 'skip-only plan shows overwrite 0');
    assert(hasText(runtime.tree, '跳过 2'), 'skip-only plan shows skipped 2');
    assert(hasText(runtime.tree, '不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划'), 'skip-only plan warns existing files are not overwritten');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'generating a plan never calls restore_tianyi_backup');
    assertEqual(app.modalCalls.length, 0, 'generating a plan opens no confirmation');
    const execute = executeButton(runtime);
    assert(execute && execute.props.disabled === false, 'safe plan enables execute restore');
    assert(!hasText(runtime.tree, '请先生成恢复计划；确认计划后才能执行恢复。'), 'no no-plan hint once a safe plan exists');
    assertEqToast(app, '恢复计划已生成；确认后可执行恢复');

    // 计划不安全（supported=false / reject）→ 禁用并说明。
    await planWith(app, runtime, makeUnsafePlan());
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'unsafe plan still displayed');
    assertDisabled(app, runtime, 'fdc-backup-execute', 'unsafe plan disables execute');
    assert(hasText(runtime.tree, '恢复计划包含不安全项或拒绝项，无法执行；请检查备份包后重新生成计划。'), 'unsafe plan shows block reason');
    const unsafeModals = app.modalCalls.length;
    executeButton(runtime).props.onClick({});
    await settle([runtime]);
    assertEqual(app.modalCalls.length, unsafeModals, 'guarded unsafe-plan click opens no confirmation');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'unsafe plan never calls restore');

    // supported=true 但带危险警告 → 同样禁用。
    await planWith(app, runtime, makeDangerWarningPlan());
    assertDisabled(app, runtime, 'fdc-backup-execute', 'dangerous warning disables execute');
    assert(hasText(runtime.tree, '恢复计划包含不安全项或拒绝项，无法执行；请检查备份包后重新生成计划。'), 'dangerous warning shows block reason');
    executeButton(runtime).props.onClick({});
    await settle([runtime]);
    assertEqual(app.modalCalls.length, unsafeModals, 'guarded dangerous-warning click opens no confirmation');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'dangerous warning never calls restore');

    // supported=true 但 actions 里有 reject → 同样禁用。
    const rejectActionPlan = makePlan({
        supported: true,
        rejected_files: 0,
        actions: makePlan().actions.concat([{ rel_path: 'bad.json', action: 'reject', reason: '目标文件是符号链接' }]),
    });
    await planWith(app, runtime, rejectActionPlan);
    assertDisabled(app, runtime, 'fdc-backup-execute', 'reject action disables execute');
    assert(hasText(runtime.tree, '恢复计划包含不安全项或拒绝项，无法执行；请检查备份包后重新生成计划。'), 'reject action shows block reason');

    // helper 单测：无 plan / 安全 / 不安全 / 危险警告 / reject 冲突。
    assertEqual(app.mod.backupRestorePlanBlockedReason(null), 'no_plan', 'helper: null plan is no_plan');
    assertEqual(app.mod.backupRestorePlanBlockedReason(safePlan), '', 'helper: safe plan is executable');
    assertEqual(app.mod.backupRestorePlanBlockedReason(makeUnsafePlan()), 'unsafe', 'helper: supported=false is unsafe');
    assertEqual(app.mod.backupRestorePlanBlockedReason(makeDangerWarningPlan()), 'unsafe', 'helper: dangerous warning is unsafe');
    const rejectConflictPlan = makePlan({
        conflicts: [{ rel_path: 'x.json', path: `${TARGET_DIR}/x.json`, reason: '符号链接', resolution: 'reject' }],
    });
    assertEqual(app.mod.backupRestorePlanBlockedReason(rejectConflictPlan), 'unsafe', 'helper: reject conflict is unsafe');
    runtime.unmount();
}

function assertEqToast(app, expectedBody) {
    const last = app.toasts[app.toasts.length - 1];
    assertEqual(last && last.body, expectedBody, 'toast body matches');
}

// ---------------------------------------------------------------------------
// 2b. 「覆盖现有文件」开关：默认关闭 / 切换清空旧计划并提示重生成 / overwrite 透传
// ---------------------------------------------------------------------------

async function scenarioOverwriteToggleAndPlanRegeneration() {
    let restorePayload = null;
    const app = createApp({
        inspect_tianyi_backup: () => ok({
            ok: true,
            file_count: 4,
            total_bytes: 2048,
            created_at_text: '2026-12-18 12:00',
            warnings: [],
            redaction_count: 0,
            include_cloud_index: true,
        }),
        restore_tianyi_backup: (payload) => {
            restorePayload = payload;
            return ok(makeSuccessResult({ restored_files: 2, created_files: 2, overwritten_files: 2, skipped_files: 0 }));
        },
    });
    const runtime = mountTools(app);
    await settle([runtime]);
    await setBackupPath(app, runtime, BACKUP_PATH);

    // 先检查备份包，得到 backupInfo；切换覆盖开关应清空它。
    clickElement(app, findByClass(runtime.tree, 'fdc-backup-inspect')[0]);
    await settle([runtime]);
    assert(hasText(runtime.tree, '备份包检查通过'), 'inspect renders backupInfo before toggle');
    assertEqual(findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.checked, false, 'overwrite defaults off');

    findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.onChange(true);
    await settle([runtime]);
    assertEqual(findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.checked, true, 'toggle on updates checked');
    assert(!hasText(runtime.tree, '备份包检查通过'), 'toggle clears stale backupInfo');
    assert(hasText(runtime.tree, '已切换「覆盖现有文件」选项，请重新生成恢复计划。'), 'toggle on shows regenerate notice');
    assertDisabled(app, runtime, 'fdc-backup-execute', 'execute disabled after toggling without a plan');
    assertEqual(callCount(app, 'build_tianyi_backup_restore_plan'), 0, 'toggling does not auto-regenerate the plan');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'toggling never restores');

    // 切回关闭，再生成计划：build 传 overwrite:false，计划提示不会覆盖。
    findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.onChange(false);
    await settle([runtime]);
    assertEqual(findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.checked, false, 'toggle off updates checked');
    await planWith(app, runtime, makePlan());
    assertDeepEqual(lastCall(app, 'build_tianyi_backup_restore_plan').args[0], { path: BACKUP_PATH, zip_path: BACKUP_PATH, overwrite: false }, 'plan request passes overwrite:false when toggle is off');
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'skip plan is displayed');
    assert(hasText(runtime.tree, '覆盖 0'), 'skip plan shows overwrite 0');
    assert(hasText(runtime.tree, '跳过 2'), 'skip plan shows skipped 2');
    assert(hasText(runtime.tree, '覆盖 0 / 跳过 2'), 'plan shows combined 覆盖 N / 跳过 N');
    assert(hasText(runtime.tree, '不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划'), 'skip plan warns about skipped existing files');
    assert(!hasText(runtime.tree, '已切换「覆盖现有文件」选项，请重新生成恢复计划。'), 'generating a plan consumes the toggle notice');

    // 第一次确认也展示 覆盖 0 / 跳过 2 与明确提示。
    const skipFirst = openFirstConfirm(app, runtime);
    const skipDesc = String(skipFirst.content.props.strDescription || '');
    assert(skipDesc.includes('将覆盖文件数：0'), 'skip confirm lists overwrite 0');
    assert(skipDesc.includes('将跳过文件数：2'), 'skip confirm lists skipped 2');
    assert(skipDesc.includes('不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划'), 'skip confirm warns skipped existing files');
    skipFirst.content.props.onCancel();
    await settle([runtime]);

    // 已有旧计划时开启覆盖：旧计划被清空、不可再执行，必须重新生成。
    findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.onChange(true);
    await settle([runtime]);
    assert(hasText(runtime.tree, '已切换「覆盖现有文件」选项，请重新生成恢复计划。'), 'toggle on with a plan shows regenerate notice');
    assert(!hasText(runtime.tree, '恢复计划（尚未执行）'), 'toggle on clears the old plan');
    assertDisabled(app, runtime, 'fdc-backup-execute', 'old plan cannot be executed after toggling on');
    const modalsBeforeOldPlan = app.modalCalls.length;
    const planCallsBefore = callCount(app, 'build_tianyi_backup_restore_plan');
    executeButton(runtime).props.onClick({});
    await settle([runtime]);
    assertEqual(app.modalCalls.length, modalsBeforeOldPlan, 'old plan click opens no confirmation after toggle');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'old plan never restores after toggle');
    assertEqual(callCount(app, 'build_tianyi_backup_restore_plan'), planCallsBefore, 'old-plan click does not silently regenerate');

    // 重新生成（overwrite:true）：展示 覆盖 2 / 跳过 0，无“不会覆盖”提示。
    await planWith(app, runtime, makeOverwritePlan());
    assertDeepEqual(lastCall(app, 'build_tianyi_backup_restore_plan').args[0], { path: BACKUP_PATH, zip_path: BACKUP_PATH, overwrite: true }, 'plan request passes overwrite:true when toggle is on');
    assert(hasText(runtime.tree, '覆盖 2'), 'overwrite plan shows overwrite 2');
    assert(hasText(runtime.tree, '跳过 0'), 'overwrite plan shows skipped 0');
    assert(hasText(runtime.tree, '覆盖 2 / 跳过 0'), 'overwrite plan shows combined 覆盖 N / 跳过 N');
    assert(!hasText(runtime.tree, '不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划'), 'overwrite plan has no skip-only warning');

    const overwriteFirst = openFirstConfirm(app, runtime);
    const overwriteDesc = String(overwriteFirst.content.props.strDescription || '');
    assert(overwriteDesc.includes('将覆盖文件数：2'), 'overwrite confirm lists overwrite 2');
    assert(overwriteDesc.includes('将跳过文件数：0'), 'overwrite confirm lists skipped 0');
    assert(!overwriteDesc.includes('不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划'), 'overwrite confirm has no skip-only warning');
    const overwriteSecond = acceptFirstConfirm(app, overwriteFirst);
    overwriteSecond.content.props.onOK();
    assertEqual(callCount(app, 'restore_tianyi_backup'), 1, 'overwrite confirm executes the restore once');
    restorePayload = lastCall(app, 'restore_tianyi_backup').args[0];
    assertEqual(restorePayload.plan.overwrite, true, 'restore uses plan.overwrite (true)');
    assertEqual(restorePayload.overwrite, undefined, 'restore payload has no top-level overwrite');
    assertEqual(Object.keys(restorePayload).length, 4, 'restore payload still has only four keys');
    await settle([runtime]);
    assert(hasText(runtime.tree, '备份已恢复'), 'overwrite restore shows success');

    // 成功后再生成覆盖计划 → 关闭覆盖 → 旧计划再次被清空。
    await planWith(app, runtime, makeOverwritePlan());
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'overwrite plan regenerated before toggling off');
    findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.onChange(false);
    await settle([runtime]);
    assertEqual(findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.checked, false, 'toggle off after success updates checked');
    assert(hasText(runtime.tree, '已切换「覆盖现有文件」选项，请重新生成恢复计划。'), 'toggle off shows regenerate notice');
    assert(!hasText(runtime.tree, '恢复计划（尚未执行）'), 'toggle off clears the overwrite plan');
    assertDisabled(app, runtime, 'fdc-backup-execute', 'overwrite plan cannot be executed after toggling off');
    const modalsBeforeOff = app.modalCalls.length;
    executeButton(runtime).props.onClick({});
    await settle([runtime]);
    assertEqual(app.modalCalls.length, modalsBeforeOff, 'old overwrite plan click opens no confirmation after toggle off');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 1, 'old overwrite plan does not restore again after toggle off');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 2c. R1：生成恢复计划后编辑「备份包路径」必须让旧计划失效
// ---------------------------------------------------------------------------

async function scenarioPathEditInvalidatesPlan() {
    const PATH_A = BACKUP_PATH;
    const PATH_B = '/tmp/freedeck-backup-b.zip';
    const PATH_C = '/tmp/freedeck-backup-c.zip';
    const app = createApp({
        inspect_tianyi_backup: (payload) => {
            if (payload.path === PATH_C)
                return err('检查失败-测试');
            return ok({
                ok: true,
                file_count: 4,
                total_bytes: 2048,
                created_at_text: '2026-12-18 12:00',
                warnings: [],
                redaction_count: 0,
                include_cloud_index: true,
            });
        },
    });
    const runtime = mountTools(app);
    await settle([runtime]);
    await setBackupPath(app, runtime, PATH_A);

    // 先检查备份包，再生成计划。
    clickElement(app, findByClass(runtime.tree, 'fdc-backup-inspect')[0]);
    await settle([runtime]);
    assert(hasText(runtime.tree, '备份包检查通过'), 'inspect info visible before plan');
    const planA = makePlan({ bundle_path: PATH_A, display_bundle_path: PATH_A });
    await planWith(app, runtime, planA);
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'path A plan shown');
    assertEqual(executeButton(runtime).props.disabled, false, 'path A plan enables execute');

    // 受控 TextField 可能重复回调相同值：不算路径变化，旧计划保留。
    await setBackupPath(app, runtime, PATH_A);
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'same path value keeps the existing plan');
    assertEqual(executeButton(runtime).props.disabled, false, 'same path value keeps execute enabled');

    // 改路径 → 旧计划 / 检查结果清空，执行禁用，必须重新生成。
    await setBackupPath(app, runtime, PATH_B);
    assert(!hasText(runtime.tree, '恢复计划（尚未执行）'), 'editing path clears the old plan');
    assert(!hasText(runtime.tree, '备份包检查通过'), 'editing path clears stale inspect info');
    assert(hasText(runtime.tree, '已修改备份包路径，请重新生成恢复计划。'), 'editing path with a plan shows regenerate notice');
    assertDisabled(app, runtime, 'fdc-backup-execute', 'editing path disables execute until replanning');
    assert(hasText(runtime.tree, '请先生成恢复计划；确认计划后才能执行恢复。'), 'blocked reason asks to regenerate the plan');
    const modalsBefore = app.modalCalls.length;
    const planCallsBefore = callCount(app, 'build_tianyi_backup_restore_plan');
    executeButton(runtime).props.onClick({});
    await settle([runtime]);
    assertEqual(app.modalCalls.length, modalsBefore, 'clicking execute after path edit opens no confirmation');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'no restore is attempted after path edit');
    assertEqual(callCount(app, 'build_tianyi_backup_restore_plan'), planCallsBefore, 'path edit does not silently regenerate the plan');

    // 用新路径重新生成 → 提示消失、执行启用、确认框显示新路径。
    const planB = makePlan({ bundle_path: PATH_B, display_bundle_path: PATH_B });
    await planWith(app, runtime, planB);
    assertDeepEqual(lastCall(app, 'build_tianyi_backup_restore_plan').args[0], { path: PATH_B, zip_path: PATH_B, overwrite: false }, 'replanned request uses the edited path');
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'new plan shown after path edit');
    assert(!hasText(runtime.tree, '已修改备份包路径，请重新生成恢复计划。'), 'replanning clears the path-edit notice');
    assertEqual(executeButton(runtime).props.disabled, false, 'new plan re-enables execute');
    const first = openFirstConfirm(app, runtime);
    const desc = String(first.content.props.strDescription || '');
    assert(desc.includes(PATH_B), 'confirm description shows the edited path');
    assert(!desc.includes(PATH_A), 'confirm description does not show the old path');
    first.content.props.onCancel();
    await settle([runtime]);

    // 检查失败 → 旧计划清空、backupError 出现；随后改路径应清掉过期的错误/校验状态。
    app.handlers.inspect_tianyi_backup = () => err('检查失败-测试');
    clickElement(app, findByClass(runtime.tree, 'fdc-backup-inspect')[0]);
    await settle([runtime]);
    assert(hasText(runtime.tree, '备份操作失败：'), 'failed inspect shows error before path edit');
    assert(hasText(runtime.tree, '检查失败-测试'), 'failed inspect error detail shown');
    assert(!hasText(runtime.tree, '恢复计划（尚未执行）'), 'inspect clears the old plan');
    await setBackupPath(app, runtime, PATH_C);
    assert(!hasText(runtime.tree, '备份操作失败：'), 'editing path clears stale backup error');
    assert(!hasText(runtime.tree, '检查失败-测试'), 'editing path clears stale backup error detail');
    assert(!hasText(runtime.tree, '已修改备份包路径，请重新生成恢复计划。'), 'editing path without a plan does not show a misleading regenerate notice');
    assertDisabled(app, runtime, 'fdc-backup-execute', 'editing path without a plan keeps execute disabled');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 3. 两次确认 / 取消 / 参数 / busy / 成功结果
// ---------------------------------------------------------------------------

async function scenarioTwoStepConfirmBusyAndSuccess() {
    const plan = makePlan();
    const restoreDeferred = deferred();
    let restorePayload = null;
    const app = createApp({
        restore_tianyi_backup: (payload) => {
            restorePayload = payload;
            return restoreDeferred.promise;
        },
    });
    const runtime = mountTools(app);
    await settle([runtime]);
    await setBackupPath(app, runtime, BACKUP_PATH);
    await planWith(app, runtime, plan);
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'plan success does not auto-restore');
    const planCalls = callCount(app, 'build_tianyi_backup_restore_plan');

    // 第一次确认。
    const first = openFirstConfirm(app, runtime);
    assertEqual(first.content.props.strTitle, '确认执行备份恢复？', 'first confirm title');
    assertEqual(first.content.props.strOKButtonText, '继续', 'first confirm OK button is 继续');
    assertEqual(first.content.props.strCancelButtonText, '取消', 'first confirm cancel button is 取消');
    const firstText = String(first.content.props.strDescription || '');
    assert(firstText.includes(BACKUP_PATH), 'first confirm lists backup path');
    assert(firstText.includes(TARGET_DIR), 'first confirm lists target state dir');
    assert(firstText.includes('将写入文件数：2'), 'first confirm lists files to write');
    assert(firstText.includes('将覆盖文件数：0'), 'first confirm lists files to overwrite (0 when overwrite is off)');
    assert(firstText.includes('将跳过文件数：2'), 'first confirm lists files to skip');
    assert(firstText.includes('总大小：2.0 KB'), 'first confirm lists total size');
    assert(firstText.includes('冲突数：2'), 'first confirm lists conflict count');
    assert(firstText.includes('警告数：1'), 'first confirm lists warning count');
    assert(firstText.includes('library_prefs.json'), 'first confirm lists conflict detail');
    assert(firstText.includes('目标目录已有 2 个同名文件'), 'first confirm lists warning detail');
    assert(firstText.includes('不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划'), 'first confirm warns that existing files will be skipped');
    assert(firstText.includes('不可撤销'), 'first confirm warns the restore cannot be undone');
    assert(firstText.includes('自动回滚'), 'first confirm mentions automatic rollback on failure');
    assert(firstText.includes('建议先导出当前状态备份'), 'first confirm suggests exporting current state first');
    assert(firstText.includes('不会被自动删除'), 'first confirm notes the backup bundle is not deleted');
    assertEqual(app.modalCalls.length, 1, 'first confirm is the only modal');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'first confirm alone does not call restore');

    // 取消第一次确认。
    first.content.props.onCancel();
    await settle([runtime]);
    assertEqual(app.modalCalls.length, 1, 'canceling first confirm opens no second modal');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'canceling first confirm does not call restore');

    // 第二次确认 + 取消。
    const first2 = openFirstConfirm(app, runtime);
    assertEqual(app.modalCalls.length, 2, 'execute click opens a fresh first confirm');
    const second2 = acceptFirstConfirm(app, first2);
    assertEqual(second2.content.props.strTitle, '确认恢复到当前插件状态？', 'second confirm title');
    assertEqual(second2.content.props.strOKButtonText, '执行恢复', 'second confirm OK button is 执行恢复');
    assertEqual(second2.content.props.strCancelButtonText, '取消', 'second confirm cancel button is 取消');
    assert(String(second2.content.props.strDescription || '').includes('现有配置可能被覆盖'), 'second confirm warns current config may be overwritten');
    assert(String(second2.content.props.strDescription || '').includes(TARGET_DIR), 'second confirm repeats target state dir');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'second confirm alone does not call restore');
    second2.content.props.onCancel();
    await settle([runtime]);
    assertEqual(app.modalCalls.length, 3, 'canceling second confirm opens no further modal');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 0, 'canceling second confirm does not call restore');
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'plan retained after cancel');
    assertEqual(executeButton(runtime).props.disabled, false, 'execute remains enabled after cancel');

    // 两次确认后真正调用。
    const first3 = openFirstConfirm(app, runtime);
    const second3 = acceptFirstConfirm(app, first3);
    second3.content.props.onOK();
    assertEqual(callCount(app, 'restore_tianyi_backup'), 1, 'second confirm OK calls restore_tianyi_backup exactly once');
    assertDeepEqual(restorePayload, {
        zip_path: BACKUP_PATH,
        target_state_dir: TARGET_DIR,
        plan: plan,
        dry_run: false,
    }, 'restore payload carries zip_path / target_state_dir / plan / dry_run:false');
    assertEqual(Object.keys(restorePayload).length, 4, 'restore payload has exactly the four expected keys');

    // busy 状态：显示恢复中，并禁用所有备份操作（含再次恢复）。
    await settle([runtime]);
    assert(hasText(runtime.tree, '恢复中...'), 'busy label 恢复中... shown while restore is pending');
    assert(hasText(runtime.tree, '正在恢复备份，请勿关闭插件或退出页面…'), 'busy hint shown while restoring');
    assertDisabled(app, runtime, 'fdc-backup-export', 'export disabled while restoring');
    assertDisabled(app, runtime, 'fdc-backup-inspect', 'inspect disabled while restoring');
    assertDisabled(app, runtime, 'fdc-backup-plan', 'plan disabled while restoring');
    assertDisabled(app, runtime, 'fdc-backup-execute', 'execute disabled while restoring');
    const busyToggle = assertDisabled(app, runtime, 'fdc-backup-overwrite', 'overwrite toggle disabled while restoring');
    busyToggle.props.onChange(true);
    await settle([runtime]);
    assertEqual(findByClass(runtime.tree, 'fdc-backup-overwrite')[0].props.checked, false, 'overwrite toggle change ignored while restoring');
    const pathField = findByClass(runtime.tree, 'fdc-backup-path')[0];
    assertEqual(pathField.props.disabled, true, 'backup path field disabled while restoring');
    pathField.props.onChange({ target: { value: '/tmp/freedeck-should-not-apply.zip' } });
    await settle([runtime]);
    assertEqual(findByClass(runtime.tree, 'fdc-backup-path')[0].props.value, BACKUP_PATH, 'backup path change ignored while restoring');
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'plan kept while restore is busy and path edit is ignored');
    const callsBefore = {
        export: callCount(app, 'export_tianyi_backup'),
        inspect: callCount(app, 'inspect_tianyi_backup'),
        plan: callCount(app, 'build_tianyi_backup_restore_plan'),
        restore: callCount(app, 'restore_tianyi_backup'),
    };
    const modalsBefore = app.modalCalls.length;
    for (const className of ['fdc-backup-export', 'fdc-backup-inspect', 'fdc-backup-plan', 'fdc-backup-execute']) {
        findByClass(runtime.tree, className)[0].props.onClick({});
    }
    await settle([runtime]);
    assertEqual(callCount(app, 'export_tianyi_backup'), callsBefore.export, 'guarded export click during restore is a no-op');
    assertEqual(callCount(app, 'inspect_tianyi_backup'), callsBefore.inspect, 'guarded inspect click during restore is a no-op');
    assertEqual(callCount(app, 'build_tianyi_backup_restore_plan'), callsBefore.plan, 'guarded plan click during restore is a no-op');
    assertEqual(callCount(app, 'restore_tianyi_backup'), callsBefore.restore, 'guarded execute click during restore does not restore twice');
    assertEqual(app.modalCalls.length, modalsBefore, 'guarded clicks during restore open no modal');

    // 成功后展示结果、toast、重启提示，清空过期计划。
    restoreDeferred.resolve(ok(makeSuccessResult()));
    await settle([runtime]);
    assertEqual(callCount(app, 'restore_tianyi_backup'), 1, 'restore called once total after success');
    assertEqToast(app, '备份已恢复');
    assert(hasText(runtime.tree, '备份已恢复'), 'success panel title rendered');
    assert(hasText(runtime.tree, '已写入文件：3'), 'restored_files shown');
    assert(hasText(runtime.tree, '其中新增：2'), 'created_files shown');
    assert(hasText(runtime.tree, '其中覆盖：1'), 'overwritten_files shown');
    assert(hasText(runtime.tree, '跳过文件：2'), 'skipped_files shown');
    assert(hasText(runtime.tree, '总大小：2.0 KB'), 'total_bytes shown');
    assert(hasText(runtime.tree, `目标状态目录：${TARGET_DIR}`), 'restore result shows target state dir');
    assert(hasText(runtime.tree, '需要重建的文件：'), 'rebuild_required heading shown');
    assert(hasText(runtime.tree, 'covers/index.json（封面缓存需要重建）'), 'rebuild_required entry listed');
    assert(hasText(runtime.tree, '警告：'), 'warnings heading shown');
    assert(hasText(runtime.tree, '备份包不含云存档索引，恢复后需要重新上传/同步'), 'warning listed');
    assert(hasText(runtime.tree, '备份已恢复到当前状态目录（登录凭据不会恢复，需要重新登录；建议重启插件）'), 'backend message shown');
    assert(hasText(runtime.tree, '请重启插件/Decky 或重新加载页面，使恢复的状态生效。'), 'restart / reload hint shown');
    assert(!hasText(runtime.tree, '恢复失败：'), 'success does not show a failure prefix');
    assert(!hasText(runtime.tree, '恢复中...'), 'busy label cleared after success');
    assert(!hasText(runtime.tree, '恢复计划（尚未执行）'), 'stale plan cleared after successful restore');
    assertEqual(executeButton(runtime).props.disabled, true, 'execute disabled again after plan is cleared');
    assert(hasText(runtime.tree, '请先生成恢复计划；确认计划后才能执行恢复。'), 'after success the no-plan hint returns');
    assertEqual(callCount(app, 'export_tianyi_backup'), callsBefore.export, 'success does not auto-export a backup');
    assertEqual(callCount(app, 'inspect_tianyi_backup'), callsBefore.inspect, 'success does not auto-inspect');
    assertEqual(callCount(app, 'build_tianyi_backup_restore_plan'), planCalls, 'success does not regenerate a plan');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 1, 'success does not auto-restore again');
    assertEqual(app.toasts.length, 2, 'plan toast + restore success toast only');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 4. 失败原样内联 + 保留 plan + 重试仍两次确认，最后成功
// ---------------------------------------------------------------------------

async function scenarioFailureInlineRetryAndRecovery() {
    const errors = [
        '恢复备份失败：恢复计划的目标目录与参数不一致，请重新生成计划',
        '恢复备份失败：目标目录存在无法安全覆盖的路径: 目标文件是符号链接，拒绝覆盖: /tmp/link.json',
        '恢复备份失败：恢复失败: 磁盘空间不足；已回滚 2 个文件',
    ];
    let attempt = 0;
    const app = createApp({
        restore_tianyi_backup: () => {
            const index = attempt;
            attempt += 1;
            if (index < errors.length) return err(errors[index]);
            return ok(makeSuccessResult());
        },
    });
    const runtime = mountTools(app);
    await settle([runtime]);
    await setBackupPath(app, runtime, BACKUP_PATH);
    await planWith(app, runtime, makePlan());

    for (let index = 0; index < errors.length; index += 1) {
        const kind = index === 0 ? 'execute' : 'retry';
        const first = openFirstConfirm(app, runtime, kind);
        assertEqual(first.content.props.strTitle, '确认执行备份恢复？', `attempt ${index + 1} first confirm title`);
        assertEqual(attempt, index, `attempt ${index + 1} waits for both confirmations`);
        const second = acceptFirstConfirm(app, first);
        assertEqual(attempt, index, `attempt ${index + 1} still waits for second confirmation`);
        second.content.props.onOK();
        await settle([runtime]);

        assertEqual(attempt, index + 1, `attempt ${index + 1} calls restore once after both confirmations`);
        assertEqToast(app, errors[index]);
        assert(hasText(runtime.tree, '恢复失败：'), `attempt ${index + 1} shows inline failure prefix`);
        assert(hasText(runtime.tree, errors[index]), `attempt ${index + 1} shows the raw backend error`);
        assert(!hasText(runtime.tree, '备份已恢复'), `attempt ${index + 1} does not claim success`);
        assert(hasText(runtime.tree, '恢复计划（尚未执行）'), `attempt ${index + 1} keeps the restore plan`);
        assert(hasText(runtime.tree, '恢复计划已保留，可重试；不会自动重试。'), `attempt ${index + 1} explains plan is kept for retry`);
        assertEqual(executeButton(runtime).props.disabled, false, `attempt ${index + 1} execute remains enabled`);
        const retry = findByClass(runtime.tree, 'fdc-backup-restore-retry')[0];
        assert(retry && retry.props.disabled === false, `attempt ${index + 1} exposes enabled retry`);
        assertEqual(callCount(app, 'restore_tianyi_backup'), index + 1, `attempt ${index + 1} does not auto-retry`);
        await settle([runtime]);
        assertEqual(attempt, index + 1, `attempt ${index + 1} still does not auto-retry after settle`);
    }

    // 重试成功：仍要两次确认；成功后清掉错误与 plan。
    const retryFirst = openFirstConfirm(app, runtime, 'retry');
    assertEqual(attempt, errors.length, 'retry waits for confirmation before the final call');
    const retrySecond = acceptFirstConfirm(app, retryFirst);
    retrySecond.content.props.onOK();
    await settle([runtime]);
    assertEqual(attempt, errors.length + 1, 'final retry reaches restore after both confirmations');
    assertEqToast(app, '备份已恢复');
    assert(hasText(runtime.tree, '备份已恢复'), 'final retry shows success panel');
    assert(!hasText(runtime.tree, '恢复失败：'), 'final success clears the inline error');
    assert(!hasText(runtime.tree, '恢复计划（尚未执行）'), 'final success clears the plan');
    assertEqual(findByClass(runtime.tree, 'fdc-backup-restore-retry').length, 0, 'retry button gone after success');
    assertEqual(callCount(app, 'restore_tianyi_backup'), errors.length + 1, 'one call per confirmed attempt');
    assertEqual(callCount(app, 'build_tianyi_backup_restore_plan'), 1, 'errors never regenerate the plan silently');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 5. 超时：120000ms 定时器触发，保留 plan，迟到响应不覆盖
// ---------------------------------------------------------------------------

async function scenarioRestoreTimeout() {
    const pending = deferred();
    const app = createApp({ restore_tianyi_backup: () => pending.promise });
    const runtime = mountTools(app);
    await settle([runtime]);
    await setBackupPath(app, runtime, BACKUP_PATH);
    await planWith(app, runtime, makePlan());
    assert(app.windowTimeouts.includes(60000), 'plan generation uses the 60s timeout');
    app.instantTimeoutDelays.add(120000);

    const first = openFirstConfirm(app, runtime);
    const second = acceptFirstConfirm(app, first);
    second.content.props.onOK();
    await settle([runtime], 80);

    assert(app.windowTimeouts.includes(120000), 'restore uses a 120000ms timeout');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 1, 'timeout scenario calls restore once');
    assertEqToast(app, '恢复备份超时');
    assert(hasText(runtime.tree, '恢复失败：'), 'timeout shows inline failure prefix');
    assert(hasText(runtime.tree, '恢复备份超时'), 'timeout message shown inline');
    assert(!hasText(runtime.tree, '备份已恢复'), 'timeout does not claim success');
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'timeout keeps the plan for retry');
    assertEqual(executeButton(runtime).props.disabled, false, 'timeout re-enables execute');
    const retry = findByClass(runtime.tree, 'fdc-backup-restore-retry')[0];
    assert(retry && retry.props.disabled === false, 'timeout exposes enabled retry');
    assertEqual(callCount(app, 'build_tianyi_backup_restore_plan'), 1, 'timeout does not regenerate the plan');

    // 迟到的成功响应不得覆盖超时错误 / 生成成功面板。
    pending.resolve(ok(makeSuccessResult()));
    await settle([runtime], 40);
    assert(hasText(runtime.tree, '恢复失败：'), 'late response keeps the timeout error');
    assert(!hasText(runtime.tree, '备份已恢复'), 'late response after timeout does not show success');
    assertEqToast(app, '恢复备份超时');
    assertEqual(app.toasts.length, 2, 'late response does not toast success');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 1, 'late response does not trigger another restore');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 6. 动态字段：别名 / actions 回退 / state_reloaded=false
// ---------------------------------------------------------------------------

async function scenarioDynamicResultFields() {
    const app = createApp({
        restore_tianyi_backup: () => ok({
            ok: true,
            dry_run: false,
            executed: true,
            written: 5,
            created: 4,
            overwritten: 1,
            skipped: 7,
            total_bytes: 1536,
            rebuild_required: ['covers/index.json', { rel_path: 'cache/x.json', reason: '重建缓存' }],
            warnings: ['warning-one', 'warning-two'],
            state_reloaded: false,
            requires_restart: true,
            target_state_dir: TARGET_DIR,
            message: 'done-message',
        }),
    });
    const runtime = mountTools(app);
    await settle([runtime]);
    await setBackupPath(app, runtime, BACKUP_PATH);
    await planWith(app, runtime, makePlan());
    const first = openFirstConfirm(app, runtime);
    const second = acceptFirstConfirm(app, first);
    second.content.props.onOK();
    await settle([runtime]);

    assert(hasText(runtime.tree, '已写入文件：5'), 'written alias is used for restored count');
    assert(hasText(runtime.tree, '其中新增：4'), 'created alias is used');
    assert(hasText(runtime.tree, '其中覆盖：1'), 'overwritten alias is used');
    assert(hasText(runtime.tree, '跳过文件：7'), 'skipped alias is used');
    assert(hasText(runtime.tree, '总大小：1.5 KB'), 'total_bytes shown with byte formatting');
    assert(hasText(runtime.tree, 'covers/index.json'), 'string rebuild_required item listed');
    assert(hasText(runtime.tree, 'cache/x.json（重建缓存）'), 'object rebuild_required item listed with reason');
    assert(hasText(runtime.tree, 'warning-one'), 'warning one listed');
    assert(hasText(runtime.tree, 'warning-two'), 'warning two listed');
    assert(hasText(runtime.tree, '恢复后重新加载状态失败，请手动重启插件/Decky。'), 'state_reloaded=false warning shown');
    assert(hasText(runtime.tree, '请重启插件/Decky 或重新加载页面，使恢复的状态生效。'), 'restart hint still shown');
    assert(hasText(runtime.tree, 'done-message'), 'backend message displayed as-is');

    // helper 回退：缺少计数字段时从 actions 推导；0 不被当成缺失。
    const fromActions = app.mod.backupRestoreSummary({
        actions: [
            { action: 'write', status: 'new' },
            { action: 'write', status: 'overwrite' },
            { action: 'skip' },
        ],
        total_bytes: 321,
    });
    assertEqual(fromActions.restored, 2, 'summary falls back to write actions for restored');
    assertEqual(fromActions.created, 1, 'summary falls back to new write actions for created');
    assertEqual(fromActions.overwritten, 1, 'summary falls back to overwrite actions for overwritten');
    assertEqual(fromActions.skipped, 1, 'summary falls back to skip actions for skipped');
    assertEqual(fromActions.totalBytes, 321, 'summary keeps total_bytes fallback');
    const zeros = app.mod.backupRestoreSummary({ restored_files: 0, created_files: 0, overwritten_files: 0, skipped_files: 0, total_bytes: 0 });
    assertEqual(zeros.restored, 0, 'zero restored count is preserved (not replaced by fallback)');
    assertEqual(zeros.skipped, 0, 'zero skipped count is preserved');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// 7. 后端 dry-run / 未执行响应：不假装成功
// ---------------------------------------------------------------------------

async function scenarioDryRunResponseIsNotSuccess() {
    const app = createApp({
        restore_tianyi_backup: () => ok({
            dry_run: true,
            executed: false,
            restored_files: 0,
            skipped_files: 4,
            total_bytes: 0,
            target_state_dir: TARGET_DIR,
        }),
    });
    const runtime = mountTools(app);
    await settle([runtime]);
    await setBackupPath(app, runtime, BACKUP_PATH);
    await planWith(app, runtime, makePlan());
    const first = openFirstConfirm(app, runtime);
    const second = acceptFirstConfirm(app, first);
    second.content.props.onOK();
    await settle([runtime]);

    assertEqToast(app, '后端未执行恢复（可能仍为 dry-run），未写入任何文件');
    assert(hasText(runtime.tree, '恢复失败：'), 'dry-run response is reported as a failure');
    assert(hasText(runtime.tree, '后端未执行恢复（可能仍为 dry-run），未写入任何文件'), 'dry-run anomaly message shown inline');
    assert(!hasText(runtime.tree, '备份已恢复'), 'dry-run response must not show success');
    assert(hasText(runtime.tree, '恢复计划（尚未执行）'), 'dry-run response keeps the plan');
    assertEqual(executeButton(runtime).props.disabled, false, 'execute re-enabled after dry-run anomaly');
    assert(findByClass(runtime.tree, 'fdc-backup-restore-retry').length === 1, 'retry available after dry-run anomaly');
    assertEqual(callCount(app, 'restore_tianyi_backup'), 1, 'dry-run anomaly called restore exactly once');
    runtime.unmount();
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------

const SCENARIOS = [
    ['no plan disabled + no auto restore', scenarioNoPlanAndNoAutoRestore],
    ['plan gating + unsafe/danger-warning plans disabled', scenarioPlanGatingAndUnsafePlans],
    ['overwrite toggle + plan regeneration + overwrite payload', scenarioOverwriteToggleAndPlanRegeneration],
    ['backup path edit invalidates plan + errors + busy guard', scenarioPathEditInvalidatesPlan],
    ['two-step confirm + cancel + payload + busy + success', scenarioTwoStepConfirmBusyAndSuccess],
    ['failure inline + plan kept + retry + recovery', scenarioFailureInlineRetryAndRecovery],
    ['restore timeout 120s + late response ignored', scenarioRestoreTimeout],
    ['dynamic result fields + actions fallback + state_reloaded=false', scenarioDynamicResultFields],
    ['dry-run / not executed response is not success', scenarioDryRunResponseIsNotSuccess],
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
    console.log(`BACKUP_RESTORE_UI_HARNESS_OK checks=${checks}`);
    process.exit(0);
})().catch((error) => {
    console.error(error && error.stack ? error.stack : error);
    process.exit(1);
});
