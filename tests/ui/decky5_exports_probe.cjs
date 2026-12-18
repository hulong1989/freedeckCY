#!/usr/bin/env node
'use strict';

/**
 * 读取 @decky/ui 5.x 的 TypeScript 声明，输出本插件用到的导出是否真实存在。
 *
 * 不做运行时 import（@decky/ui 5 的 classData 在模块加载时依赖 window.CLSTAMP / Steam
 * 模块系统），而是用仓库内 TypeScript 的类型检查器解析 dist/index.d.ts：
 *  - valueExports: 运行时值导出（DFL.X 必须是值导出，不能只是类型）；
 *  - navigationMembers / routerMembers / staticClassKeys / gamepadTabClassKeys:
 *    源码实际访问的嵌套成员。
 *
 * 用法：node tests/ui/decky5_exports_probe.cjs [uiDir]
 * 默认 uiDir = <repo>/node_modules/@decky/ui；stdout 输出单个 JSON。
 */

const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');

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
            if (ts && typeof ts.createProgram === 'function') return ts;
        } catch {
            /* 尝试下一个候选 */
        }
    }
    throw new Error('Unable to resolve the "typescript" package for the @decky/ui export probe');
}

const uiDir = path.resolve(process.argv[2] || process.env.FDC_UI_DIR || path.join(REPO_ROOT, 'node_modules', '@decky', 'ui'));
const declaration = path.join(uiDir, 'dist', 'index.d.ts');
const packageJson = path.join(uiDir, 'package.json');
if (!fs.existsSync(declaration) || !fs.existsSync(packageJson)) {
    console.error(`@decky/ui != installed at ${uiDir}`);
    process.exit(2);
}

const ts = resolveTypeScript();
const program = ts.createProgram([declaration], {
    skipLibCheck: true,
    noEmit: true,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    module: ts.ModuleKind.ESNext,
    target: ts.ScriptTarget.ESNext,
});
const checker = program.getTypeChecker();
const sourceFile = program.getSourceFile(declaration);
const moduleSymbol = sourceFile ? checker.getSymbolAtLocation(sourceFile) : undefined;
if (!moduleSymbol) {
    console.error('Unable to read the @decky/ui module symbol (typescript declaration parse failed)');
    process.exit(3);
}

const exported = checker.getExportsOfModule(moduleSymbol);
const allExports = exported.map((symbol) => symbol.getName()).sort();
const valueExports = [];
for (const symbol of exported) {
    let resolved = symbol;
    if (symbol.flags & ts.SymbolFlags.Alias) {
        try {
            resolved = checker.getAliasedSymbol(symbol);
        } catch {
            /* alias 解析失败时按原 symbol 判断 */
        }
    }
    if (resolved.flags & ts.SymbolFlags.Value) valueExports.push(symbol.getName());
}
valueExports.sort();

function memberKeys(name) {
    const symbol = exported.find((item) => item.getName() === name);
    if (!symbol) return [];
    const type = checker.getTypeOfSymbolAtLocation(symbol, sourceFile);
    try {
        return type.getProperties().map((prop) => prop.name).sort();
    } catch {
        return [];
    }
}

const pkg = JSON.parse(fs.readFileSync(packageJson, 'utf8'));
console.log(JSON.stringify({
    uiVersion: pkg.version,
    declaration,
    exportCount: allExports.length,
    valueExports,
    navigationMembers: memberKeys('Navigation'),
    routerMembers: memberKeys('Router'),
    staticClassKeys: memberKeys('staticClasses'),
    gamepadTabClassKeys: memberKeys('gamepadTabbedPageClasses'),
}, null, 2));
