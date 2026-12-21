// @ts-nocheck
import * as React from "react";
import { EN } from "./i18n.en";

export type Language = "zh" | "en";

const LANGUAGE_KEY = "freedeckcy.language";
const ATTRIBUTES = ["placeholder", "title", "aria-label", "aria-description"];
const CJK = /[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]/;
const CJK_ALL = new RegExp(CJK.source, "g");
const FULLWIDTH = /[\u3000-\u303f\uff00-\uffef]/;
const listeners = new Set<() => void>();
const originalText = new WeakMap<Text, string>();
const originalAttributes = new WeakMap<Element, Record<string, string>>();
const trackedText = new Set<Text>();

export function getLanguage(): Language {
    try {
        return localStorage.getItem(LANGUAGE_KEY) === "en" ? "en" : "zh";
    }
    catch {
        return "zh";
    }
}

export function hasLanguage(): boolean {
    try {
        return localStorage.getItem(LANGUAGE_KEY) === "zh" || localStorage.getItem(LANGUAGE_KEY) === "en";
    }
    catch {
        return false;
    }
}

export function setLanguage(language: Language): void {
    try {
        localStorage.setItem(LANGUAGE_KEY, language);
    }
    catch {
        // localStorage 不可用时本次会话仍切换。
    }
    applyLanguage();
    listeners.forEach((listener) => listener());
}

export function useLanguage(): Language {
    const [language, setCurrent] = React.useState<Language>(getLanguage);
    React.useEffect(() => {
        const listener = () => setCurrent(getLanguage());
        listeners.add(listener);
        return () => listeners.delete(listener);
    }, []);
    return language;
}

function translatePatterns(value: string): string {
    let output = value;
    const rules: Array<[RegExp, string]> = [
        // 备份恢复确认框里的后端原因/警告（build_restore_plan / 导出 manifest 的 warning）。
        // 这些文本不是前端字面量，而是由后端拼进确认说明后再整体过 translateString()；
        // 必须在通用数字/标点规则之前整句匹配，否则会被拆成「目标File已存在」这类中英混排。
        [/目标文件已存在且未开启覆盖/g, "Target file already exists and overwrite is off"],
        [/目标文件已存在/g, "Target file already exists"],
        [/目标目录已有\s*(\d+)\s*个同名文件[，,]\s*默认不覆盖[（(]可设置 overwrite=True[）)]/g, "The target directory already has $1 same-name files; existing files are skipped by default (set overwrite=True to overwrite)"],
        [/目标目录有\s*(\d+)\s*个路径无法安全覆盖[（(]符号链接\/非目录占用[）)][，,]\s*恢复会被拒绝/g, "$1 target paths cannot be safely overwritten (symlink / non-directory); the restore will be rejected"],
        [/(\d+)\s*个绝对路径未映射到新设备路径[（(]可用 path_map 指定[）)]/g, "$1 absolute paths were not mapped to the new device (use path_map to map them)"],
        [/已跳过\s*(\d+)\s*个符号链接\/不安全路径/g, "Skipped $1 symlink/unsafe path(s)"],
        [/state\.json 已脱敏\s*(\d+)\s*处[（(]登录凭据\/令牌不会导出[）)]/g, "Redacted $1 state.json field(s) (sign-in credentials/tokens are not exported)"],
        [/文件条目达到上限\s*(\d+)[，,]\s*其余文件未导出/g, "Reached the $1-file entry limit; remaining files were not exported"],
        [/没有发现可导出的状态文件[（(]状态目录为空或都不可导出[）)]/g, "No exportable state files found (the state directory is empty or all files are non-exportable)"],
        [/manifest\.json 缺少 format 字段[，,]\s*按 FreedeckCY 备份包读取/g, "manifest.json has no format field; reading it as a FreedeckCY backup"],
        [/manifest\.json 缺少生成时间[，,]\s*已按 0 处理/g, "manifest.json has no creation time; using 0"],
        [/manifest\.json 缺少 entries[，,]\s*已按 zip 实际内容补全/g, "manifest.json has no entries; filled from the zip contents"],
        // 全角标点动态模板：在标点归一化前先匹配整句，避免被通用规则/量词规则拆成半翻译（v0.58.22）。
        [/使用手机\s*(.*?)\s*扫描二维码登录[；;]\s*扫码失败时仍可手动填写下方登录凭据[。.]?/g, "Scan the QR code with the $1 to sign in; if scanning fails, you can still enter the credentials below manually."],
        [/检测到\s*(.*?)\s*有新版本[。.]?/g, "Detected a new version of $1."],
        [/更新会重新下载最新版本并覆盖安装[（(]等同于重新安装[）)][：:]\s*安装目录里的旧游戏文件会被替换[。.]?/g, "The update will re-download the latest version and overwrite the existing installation (equivalent to reinstalling): old game files in the install folder will be replaced."],
        [/将依次重新下载并覆盖安装\s*(\d+)\s*个有更新的游戏[（(]等同于重新安装[）)][：:]\s*安装目录里的旧游戏文件会被替换[。.]?/g, "Re-download and overwrite-install $1 games with updates in sequence (equivalent to reinstalling): old game files in the install folder will be replaced."],
        [/本地存档与云存档不会被删除[；;]\s*更新期间请先退出游戏[。.]?/g, "Local and cloud saves will not be deleted; please exit the game before updating."],
        [/是否开始更新[？?]/g, "Start the update?"],
        [/发现\s*(\d+)\s*个游戏可更新[，,]\s*可在「已安装」页更新/g, "Found $1 games can be updated; open the Installed tab."],
        [/发现\s*(\d+)\s*个可更新的游戏/g, "Found $1 games with updates"],
        [/已从香蕉网安装 Mod[：:]\s*/g, "Mod installed from GameBanana: "],
        [/已从 N 网安装 Mod[：:]\s*/g, "Mod installed from Nexus Mods: "],
        [/备份已导出[：:]\s*/g, "Backup exported: "],
        [/已恢复\s*(\d+)\s*个存档文件/g, "Restored $1 save files"],
        [/已开始更新[：:]\s*/g, "Started update: "],
        [/已开始更新\s*(\d+)\s*个游戏[，,]\s*失败\s*(\d+)\s*个/g, "Started updating $1 games, $2 failed"],
        [/已开始更新\s*(\d+)\s*个游戏/g, "Started updating $1 games"],
        [/工坊条目\s*(\d+)/g, "Workshop item $1"],
        [/检查结果[：:]\s*/g, "Check result: "],
        [/有效期至\s*/g, "Valid until "],
        [/登录有效[：:]\s*/g, "Signed in: "],
        [/登录有效/g, "Signed in"],
        [/登录无效[：:]\s*/g, "Sign-in invalid: "],
        [/\s*·\s*容量\s*/g, " · Capacity "],
        [/目录已切换到[：:]/g, " folder switched to: "],
        [/[（(]\s*TLS 证书校验失败[，,]\s*已降级[）)]/g, " (TLS certificate verification failed; downgraded)"],
        [/第\s*(\d+)\s*页/g, "Page $1"],
        // 云存档恢复冲突：弹窗说明、冲突列表标题与恢复结果汇总（动态数字模板）。
        [/检测到\s*(\d+)\s*个本地文件与云端版本冲突[，,]\s*请选择处理方式[：:]?/g, "$1 local files conflict with the cloud version. Choose how to handle them:"],
        [/冲突文件[（(]\s*显示前\s*(\d+)\s*个[，,]\s*共\s*(\d+)\s*个[）)]/g, "Conflicting files (showing first $1 of $2)"],
        [/…另有\s*(\d+)\s*个冲突未显示/g, "…and $1 more conflicts not shown"],
        [/恢复\s*(\d+)\s*个[，,]\s*跳过\s*(\d+)\s*个[，,]\s*保留两份\s*(\d+)\s*个/g, "Restored $1, skipped $2, kept both $3"],
        [/云存档恢复完成（恢复文件\s*(\d+)[，,]\s*跳过\s*(\d+)[，,]\s*保留两份\s*(\d+)）/g, "Cloud save restore complete (restored $1, skipped $2, kept both $3)"],
        [/云存档恢复完成（恢复文件\s*(\d+)）/g, "Cloud save restore complete (restored $1)"],
        [/[，,]\s*覆盖前已备份\s*(\d+)\s*个同名路径/g, ", backed up $1 existing path(s) before overwrite"],
        // Mod 更新：检查 / 全部更新进度、汇总与结果提示（动态数字模板）。
        [/有\s*(\d+)\s*个 Mod 可更新[，,]\s*(\d+)\s*个检查失败/g, "$1 mods can be updated, $2 checks failed"],
        [/有\s*(\d+)\s*个 Mod 可更新/g, "$1 mods can be updated"],
        [/共\s*(\d+)\s*个 Mod 检查失败[，,]\s*可稍后重试/g, "$1 mod checks failed, please retry later"],
        [/共\s*(\d+)\s*个 Mod 检查失败/g, "$1 mod checks failed"],
        [/正在更新第\s*(\d+)\s*\/\s*(\d+)\s*个[:：]\s*/g, "Updating $1 / $2: "],
        [/第\s*(\d+)\s*\/\s*(\d+)\s*个[:：]\s*/g, "Item $1 / $2: "],
        [/全部更新完成[:：]\s*成功\s*(\d+)\s*个[，,]\s*失败\s*(\d+)\s*个/g, "Update all finished: $1 succeeded, $2 failed"],
        [/更新\s*Mod\s*失败[:：]\s*/g, "Mod update failed: "],
        [/已更新\s*Mod[:：]\s*/g, "Updated mod: "],
        [/共\s*(\d+)\s*个游戏，正常\s*(\d+)\s*个，异常\s*(\d+)\s*个。/g, "Total $1 games, $2 OK, $3 issues."],
        [/…另有\s*(\d+)\s*个/g, "…and $1 more"],
        [/任务诊断：/g, "Task Diagnostics: "],
        [/阶段：/g, "Stage: "],
        [/原因：/g, "Reason: "],
        [/环境检查：/g, "Environment Check: "],
        [/(\d+)\s*个游戏/g, "$1 games"],
        [/(\d[\d,]*)\s*款游戏/g, "$1 games"],
        [/(\d[\d,]*)\s*款已安装/g, "$1 installed"],
        [/(\d[\d,]*)\s*款/g, "$1 items"],
        [/已显示\s*(\d+)\s*\/\s*(\d+)/g, "Showing $1 / $2"],
        [/第\s*(\d+)\s*\/\s*(\d+)\s*页/g, "Page $1 / $2"],
        [/剩余\s*([^）)]+)/g, "Free $1"],
        [/（剩余\s*/g, " (Free "],
        [/剩余\s*/g, "Free "],
        [/已登录[:：]\s*/g, "Signed In: "],
        [/未登录/g, "Not Signed In"],
        [/（账号）/g, " (Account)"],
        [/（进行中）/g, " (In Progress)"],
        [/(\d+)\s*分钟/g, "$1 min"],
        [/(\d+(?:\.\d+)?)\s*小时/g, "$1 h"],
        [/(\d+)\s*秒/g, "$1 s"],
        [/(\d+)\s*个文件/g, "$1 files"],
        [/(\d+)\s*个任务/g, "$1 tasks"],
        [/(\d+)\s*个进行中/g, "$1 in progress"],
        [/安装：/g, "Install: "],
        [/错误：/g, "Error: "],
        [/(\d+)\s*个/g, "$1"],
        [/\s*（/g, " ("],
        [/）/g, ")"],
        [/「/g, "\""],
        [/」/g, "\""],
        [/；/g, "; "],
        [/！/g, "!"],
        [/？/g, "?"],
        [/、/g, ", "],
        [/／/g, "/"],
        [/：/g, ": "],
        [/，/g, ", "],
        [/。/g, ". "],
    ];
    for (const [pattern, replacement] of rules) {
        output = output.replace(pattern, replacement);
    }
    return output;
}

function countCjk(value: string): number {
    return (value.match(CJK_ALL) || []).length;
}

function buildPhraseKeys(predicate: (key: string) => boolean): string[] {
    return Object.keys(EN)
        .filter((key) => key.length > 1 && predicate(key))
        .sort((a, b) => (b.length - a.length) || (countCjk(b) - countCjk(a)));
}

// 含全角标点的短语必须先在原文上匹配（标点归一化后 key 就失效了）。
const RAW_PHRASE_KEYS = buildPhraseKeys((key) => FULLWIDTH.test(key));
// 归一化后的短语兜底：长词优先，等长时 CJK 字符多者优先，避免短词截胡长短语。
const PHRASE_KEYS = buildPhraseKeys((key) => CJK.test(key));

function replacePhrases(value: string, keys: string[]): string {
    let output = value;
    for (const key of keys) {
        if (output.includes(key))
            output = output.split(key).join(EN[key]);
    }
    return output;
}

export function translateString(value: string): string {
    // 词典方向是「中文 → 英文」。中文模式下必须原样返回：弹窗/toast/面板标题等许多
    // 调用点直接调用 translateString(中文)，若不看语言就会把中文界面翻成英文（或中英混排）。
    // 英文模式仍按下方词典/动态模板翻译。
    if (getLanguage() !== "en")
        return value;
    if (!value || !CJK.test(value))
        return value;
    const exact = EN[value];
    if (exact !== undefined)
        return exact;
    const punctuation: Record<string, string> = { "（": "(", "）": ")", "：": ":", "，": ", ", "。": ". ", "／": "/", "【": "[", "】": "]" };
    if (value.length === 1 && punctuation[value] !== undefined)
        return punctuation[value];
    // 1) 原文阶段：先匹配带全角标点的短语 key（保留全角形态），
    //    否则「确定卸载「」「」吗？」「 个游戏可更新，可在「已安装」页更新」等在归一化后永远不命中。
    let output = replacePhrases(value, RAW_PHRASE_KEYS);
    // 2) 动态正则规则（全角/半角标点均兼容，内含标点归一化与数字/时间模板）。
    output = translatePatterns(output);
    if (output !== value && !CJK.test(output))
        return output;
    // 3) 标点归一化后的完整词条再查一次精确表。
    const normalizedExact = EN[output];
    if (normalizedExact !== undefined)
        return normalizedExact;
    // 4) 对拼接文案做短语级兜底：长词优先，避免“安装失败”被“安装”拆开。
    output = replacePhrases(output, PHRASE_KEYS);
    return output;
}

function inScope(element: Element | null): boolean {
    try {
        return Boolean(element && element.closest("[data-fdc-i18n]") && !element.closest("[data-fdc-i18n-skip]"));
    }
    catch {
        return false;
    }
}

function translateTextNode(node: Text): void {
    if (!inScope(node.parentElement))
        return;
    if (getLanguage() === "en") {
        const current = node.nodeValue || "";
        if (!CJK.test(current))
            return;
        const original = originalText.get(node);
        if (original !== undefined && current === translateString(original))
            return;
        originalText.set(node, current);
        trackedText.add(node);
        const translated = translateString(current);
        if (translated !== current)
            node.nodeValue = translated;
        return;
    }
    const original = originalText.get(node);
    if (original !== undefined && node.nodeValue !== original) {
        node.nodeValue = original;
        trackedText.delete(node);
    }
}

function translateElementAttributes(element: Element): void {
    if (!inScope(element))
        return;
    let originals = originalAttributes.get(element);
    if (!originals) {
        originals = {};
        originalAttributes.set(element, originals);
    }
    for (const name of ATTRIBUTES) {
        const current = element.getAttribute(name);
        if (getLanguage() === "en") {
            if (!current || !CJK.test(current))
                continue;
            if (originals[name] === undefined || current !== translateString(originals[name]))
                originals[name] = current;
            const translated = translateString(originals[name]);
            if (translated !== current)
                element.setAttribute(name, translated);
        }
        else if (originals[name] !== undefined && current !== originals[name]) {
            element.setAttribute(name, originals[name]);
        }
    }
}

function scan(root: ParentNode): void {
    if (!root)
        return;
    const doc = root.nodeType === 9 ? (root as Document) : (root as Element).ownerDocument;
    const view = doc?.defaultView;
    if (!doc)
        return;
    const walker = doc.createTreeWalker(root, (view?.NodeFilter || NodeFilter).SHOW_TEXT);
    let node = walker.nextNode();
    while (node) {
        translateTextNode(node as Text);
        node = walker.nextNode();
    }
    if (root.nodeType === 1)
        translateElementAttributes(root as Element);
    const elements = root.querySelectorAll ? root.querySelectorAll("*") : [];
    for (const element of Array.from(elements))
        translateElementAttributes(element);
}

export function applyLanguage(): void {
    if (typeof document === "undefined" && activeDocuments.size === 0)
        return;
    if (getLanguage() !== "en") {
        for (const node of Array.from(trackedText)) {
            const original = originalText.get(node);
            if (original !== undefined && node.nodeValue !== original)
                node.nodeValue = original;
        }
    }
    const documents = activeDocuments.size > 0 ? Array.from(activeDocuments) : [document];
    for (const doc of documents)
        scan(doc.body);
}

const observedDocuments = new WeakSet<Document>();
const activeDocuments = new Set<Document>();

export function startI18nObserver(targetDocument?: Document): void {
    const doc = targetDocument || (typeof document !== "undefined" ? document : null);
    if (!doc || !doc.body)
        return;
    activeDocuments.add(doc);
    if (observedDocuments.has(doc)) {
        applyLanguage();
        return;
    }
    observedDocuments.add(doc);
    const view = doc.defaultView || window;
    const Observer = view.MutationObserver;
    const observer = new Observer(() => {
        view.clearTimeout((view as any).__fdcI18nTimer);
        (view as any).__fdcI18nTimer = view.setTimeout(() => scan(doc.body), 0);
    });
    observer.observe(doc.body, {
        subtree: true,
        childList: true,
        characterData: true,
        attributes: true,
        attributeFilter: ATTRIBUTES,
    });
    applyLanguage();
}

export function useI18nRoot(elementRef?: React.RefObject<Element>): React.RefObject<HTMLDivElement> {
    const fallbackRef = React.useRef(null);
    React.useEffect(() => {
        let attempts = 0;
        const run = () => {
            const node = elementRef?.current || fallbackRef.current;
            const doc = node?.ownerDocument;
            // 不能回退到全局 document：Decky 组件可能在共享 context 执行，
            // 全局 document 不是 QAM/BigPicture 文档，会静默监听错对象。
            if (!node || !doc || !doc.body) {
                if (attempts++ < 80)
                    window.setTimeout(run, 50);
                return;
            }
            try {
                startI18nObserver(doc);
            }
            catch (error) {
                console.error("FreedeckCY i18n observer failed", error);
            }
        };
        run();
    }, []);
    return fallbackRef;
}
