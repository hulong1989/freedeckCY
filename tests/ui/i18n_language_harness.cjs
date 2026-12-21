#!/usr/bin/env node
'use strict';

/**
 * i18n 语言门控行为 harness（0.58.28）。
 *
 * 背景：src/index.tsx 的 ConfirmModal / showModal 调用点普遍直接写
 * `strTitle: translateString("确认执行备份恢复？")`。旧实现的 translateString()
 * 不看当前语言、无条件查「中文→英文」词典，导致中文界面弹窗（标题/说明/按钮）
 * 被翻成英文或中英混排；英文模式反而正确。0.58.28 在 translateString() 入口
 * 加语言门控：非 en 直接原样返回，英文模式行为不变。
 *
 * 这里用 TypeScript 转译 src/i18n.ts + 词典，在 Node 中真实执行
 * getLanguage/setLanguage/translateString，验证：
 *  - 中文模式下弹窗/提示原文保持中文（含 backup restore 确认框用到的词条）；
 *  - 切到英文后同样词条能翻译为英文（原有英文模式不回归）；
 *  - 再切回中文可恢复中文；语言键读写/ hasLanguage 行为不变。
 *
 * 运行：node tests/ui/i18n_language_harness.cjs
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SRC_DIR = path.join(REPO_ROOT, 'src');
const I18N_TS = path.join(SRC_DIR, 'i18n.ts');
const I18N_EN = path.join(SRC_DIR, 'i18n.en.ts');
const I18N_MISSING = path.join(SRC_DIR, 'i18n.missing.ts');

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
    throw new Error('Unable to resolve the "typescript" package for the i18n harness');
}

const ts = resolveTypeScript();

function transpile(file) {
    const source = fs.readFileSync(file, 'utf8');
    return ts.transpileModule(source, {
        fileName: file,
        reportDiagnostics: true,
        compilerOptions: {
            target: ts.ScriptTarget.ES2020,
            module: ts.ModuleKind.CommonJS,
            esModuleInterop: true,
            allowJs: true,
        },
    }).outputText;
}

function evaluate(file, requireFn) {
    const code = transpile(file);
    const moduleObject = { exports: {} };
    const moduleFunction = new Function('exports', 'require', 'module', '__filename', '__dirname', code);
    moduleFunction(moduleObject.exports, requireFn, moduleObject, file, path.dirname(file));
    return moduleObject.exports;
}

let checks = 0;
function assert(condition, message) {
    if (!condition) throw new Error(message);
    checks += 1;
}
function assertEqual(actual, expected, message) {
    if (actual !== expected) {
        throw new Error(`${message}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
    }
    checks += 1;
}

function main() {
    const storage = { 'freedeckcy.language': 'zh' };
    global.localStorage = {
        getItem(key) { return Object.prototype.hasOwnProperty.call(storage, key) ? storage[key] : null; },
        setItem(key, value) { storage[key] = String(value); },
        removeItem(key) { delete storage[key]; },
    };
    // i18n.setLanguage() -> applyLanguage() 在没有 document 时直接返回，不触碰 DOM。
    if (typeof global.document === 'undefined') global.document = undefined;

    const reactStub = {
        useState(initial) { return [typeof initial === 'function' ? initial() : initial, function () {}]; },
        useRef(initial) { return { current: initial }; },
        useEffect() {},
        useLayoutEffect() {},
        useCallback(fn) { return fn; },
        useMemo(fn) { return fn(); },
    };

    const missing = evaluate(I18N_MISSING, function (specifier) {
        throw new Error(`unexpected require in i18n.missing: ${specifier}`);
    });
    const en = evaluate(I18N_EN, function (specifier) {
        if (specifier === './i18n.missing') return missing;
        throw new Error(`unexpected require in i18n.en: ${specifier}`);
    });
    const i18n = evaluate(I18N_TS, function (specifier) {
        if (specifier === './i18n.en') return en;
        if (specifier === 'react') return reactStub;
        throw new Error(`unexpected require in i18n: ${specifier}`);
    });

    assertEqual(typeof i18n.translateString, 'function', 'translateString is exported');
    assertEqual(typeof i18n.getLanguage, 'function', 'getLanguage is exported');

    // --- 中文模式：弹窗/提示词条必须原样保留中文（0.58.28 修复的回归点）---
    assertEqual(i18n.getLanguage(), 'zh', 'starts in zh mode');
    assertEqual(i18n.hasLanguage(), true, 'zh language key is present');
    const zhSamples = [
        '确认执行备份恢复？',
        '即将执行备份恢复，请确认以下信息：',
        '备份包路径：',
        '将写入文件数：',
        '将跳过文件数：',
        '不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划',
        '确认恢复到当前插件状态？',
        '取消',
        '执行恢复',
    ];
    for (const sample of zhSamples) {
        assertEqual(i18n.translateString(sample), sample, `zh mode keeps restore modal text: ${sample}`);
    }
    assertEqual(i18n.translateString('已优先选择更健康的下载源'), '已优先选择更健康的下载源', 'zh mode keeps link health hint');
    assertEqual(i18n.translateString('已更新 Mod：测试'), '已更新 Mod：测试', 'zh mode keeps toaster body');

    // --- 英文模式：既有翻译行为不变 ---
    i18n.setLanguage('en');
    assertEqual(i18n.getLanguage(), 'en', 'setLanguage("en") switches language');
    assertEqual(storage['freedeckcy.language'], 'en', 'setLanguage persists language key');
    assertEqual(i18n.translateString('确认执行备份恢复？'), 'Execute Backup Restore?', 'en mode translates restore modal title');
    assertEqual(i18n.translateString('即将执行备份恢复，请确认以下信息：'), 'About to restore this backup. Confirm the following:', 'en mode translates restore modal intro');
    assertEqual(i18n.translateString('备份包路径：'), 'Backup bundle: ', 'en mode translates restore modal path label');
    assertEqual(i18n.translateString('将写入文件数：'), 'Files to write: ', 'en mode translates restore modal write count label');
    assertEqual(i18n.translateString('将跳过文件数：'), 'Files to skip: ', 'en mode translates restore modal skip count label');
    assertEqual(i18n.translateString('不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划'), 'Existing files will not be overwritten; to restore the old configuration, enable overwrite and regenerate the restore plan', 'en mode translates restore modal skip warning');
    assertEqual(i18n.translateString('确认恢复到当前插件状态？'), 'Restore to the Current Plugin State?', 'en mode translates second confirm title');
    assertEqual(i18n.translateString('取消'), 'Cancel', 'en mode translates cancel');
    assertEqual(i18n.translateString('执行恢复'), 'Restore Now', 'en mode translates restore action');
    assertEqual(i18n.translateString('已优先选择更健康的下载源'), 'A healthier download source was selected', 'en mode translates link health hint');

    // --- 备份恢复确认框：后端 build_restore_plan / manifest 的中文原因与警告 ---
    // 这些文本不是前端字面量：它们在后端生成后拼进 backupRestoreConfirmDescription，
    // 再被 FdcConfirmModal 的 strDescription 整体 translateString()。必须整句翻译，
    // 否则会被通用标点/量词规则拆成「目标File已存在」「Target Folder已有 …」。
    const restoreDetailSamples = [
        ['目标文件已存在', 'Target file already exists'],
        ['目标目录已有 2 个同名文件，默认不覆盖（可设置 overwrite=True）', 'The target directory already has 2 same-name files; existing files are skipped by default (set overwrite=True to overwrite)'],
        ['2 个绝对路径未映射到新设备路径（可用 path_map 指定）', '2 absolute paths were not mapped to the new device (use path_map to map them)'],
        ['path_map 存在前缀重叠，已按最长前缀优先匹配', 'path_map has overlapping prefixes; the longest prefix is matched first'],
        ['备份包不含云存档索引，恢复后需要重新上传/同步', 'The bundle has no cloud-save index; re-upload or sync after restoring'],
        ['备份包不含封面缓存元数据，恢复后按需重建', 'The bundle has no cover-cache metadata; it will be rebuilt on demand after restoring'],
        ['封面缓存元数据未包含在备份中（include_covers=False）', 'Cover-cache metadata was not included in this backup (include_covers=False)'],
    ];
    for (const [sourceText, expectedText] of restoreDetailSamples) {
        assertEqual(i18n.translateString(sourceText), expectedText, `en mode translates backup restore detail: ${sourceText}`);
    }
    const restoreDetail = i18n.translateString('冲突详情：\n- library_prefs.json（目标文件已存在）\n警告详情：\n- 目标目录已有 2 个同名文件，默认不覆盖（可设置 overwrite=True）\n- 封面缓存元数据未包含在备份中（include_covers=False）');
    assert(/\(Target file already exists\)/.test(restoreDetail), 'en restore detail translates conflict reason');
    assert(/The target directory already has 2 same-name files/.test(restoreDetail), 'en restore detail translates skip warning');
    assert(!/[\u3400-\u9fff]/.test(restoreDetail), 'en restore detail leaves no Chinese mixed in');

    // --- Steam 工坊：本地兜底 / 超时 / 状态文案（R3, v0.58.31）---
    // 这些是前端自己产生的固定文案（白名单 steamWorkshopUiText 才翻）；后端动态错误在
    // index.tsx 中不经过 translateString，避免把后端中文硬翻成半英半中。
    const workshopLocalSamples = [
        ['Steam AppID 必须是数字', 'Steam AppID must be a number'],
        ['读取 Steam 工坊配置超时', 'Reading Steam Workshop configuration timed out'],
        ['读取 Steam 工坊配置失败', 'Failed to read Steam Workshop configuration'],
        ['读取 Steam 工坊列表超时', 'Loading Steam Workshop list timed out'],
        ['读取 Steam 工坊列表失败', 'Failed to load Steam Workshop list'],
        ['读取 Steam 工坊详情超时', 'Loading Steam Workshop details timed out'],
        ['读取 Steam 工坊详情失败', 'Failed to load Steam Workshop details'],
        ['保存 Steam Web API Key 超时', 'Saving Steam Web API Key timed out'],
        ['保存 Steam Web API Key 失败', 'Failed to save Steam Web API Key'],
        ['清除 Steam Web API Key 超时', 'Clearing Steam Web API Key timed out'],
        ['清除 Steam Web API Key 失败', 'Failed to clear Steam Web API Key'],
        ['Steam Web API Key 已保存', 'Steam Web API Key saved'],
        ['已清除 Steam Web API Key', 'Steam Web API Key cleared'],
        ['尚未配置 Steam Web API Key，可先打开工坊网页浏览', 'Steam Web API Key is not configured; you can open the Workshop web page first'],
        ['未获取到 Steam AppID，可用工坊网页搜索，或手动输入 AppID', 'Steam AppID not detected; search the Workshop web page or enter the AppID manually'],
    ];
    for (const [sourceText, expectedText] of workshopLocalSamples) {
        assertEqual(i18n.translateString(sourceText), expectedText, `en mode translates workshop local text: ${sourceText}`);
    }

    // --- 切回中文：立即恢复原文（语言切换不残留英文）---
    i18n.setLanguage('zh');
    assertEqual(i18n.getLanguage(), 'zh', 'setLanguage("zh") switches back');
    assertEqual(i18n.translateString('确认执行备份恢复？'), '确认执行备份恢复？', 'zh mode restores original title after switching back');
    assertEqual(i18n.translateString('取消'), '取消', 'zh mode restores original cancel after switching back');
    assertEqual(i18n.translateString('目标文件已存在'), '目标文件已存在', 'zh mode keeps backend restore reason');
    assertEqual(i18n.translateString('Cancel'), 'Cancel', 'zh mode passes through non-CJK text unchanged');
    assertEqual(i18n.translateString('Steam AppID 必须是数字'), 'Steam AppID 必须是数字', 'zh mode keeps workshop local validation error');
    assertEqual(i18n.translateString('读取 Steam 工坊列表超时'), '读取 Steam 工坊列表超时', 'zh mode keeps workshop local timeout error');
    assertEqual(i18n.translateString('已清除 Steam Web API Key'), '已清除 Steam Web API Key', 'zh mode keeps workshop local status message');

    console.log(`I18N_LANGUAGE_HARNESS_OK checks=${checks}`);
}

try {
    main();
} catch (error) {
    console.error(`FAIL [i18n language harness]: ${error && error.stack ? error.stack : error}`);
    process.exit(1);
}
