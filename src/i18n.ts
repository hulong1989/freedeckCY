// @ts-nocheck
import * as React from "react";
import { EN } from "./i18n.en";

export type Language = "zh" | "en";

const LANGUAGE_KEY = "freedeckcy.language";
const ATTRIBUTES = ["placeholder", "title", "aria-label", "aria-description"];
const CJK = /[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]/;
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

export function translateString(value: string): string {
    if (!value || !CJK.test(value))
        return value;
    const exact = EN[value];
    if (exact !== undefined)
        return exact;
    const punctuation: Record<string, string> = { "（": "(", "）": ")", "：": ":", "，": ", ", "。": ". ", "／": "/", "【": "[", "】": "]" };
    if (value.length === 1 && punctuation[value] !== undefined)
        return punctuation[value];
    let output = translatePatterns(value);
    if (output !== value && !CJK.test(output))
        return output;
    // 对拼接文案做短语级兜底：长词优先，避免“安装失败”被“安装”拆开。
    const keys = Object.keys(EN).filter((key) => key.length > 1 && CJK.test(key)).sort((a, b) => b.length - a.length);
    for (const key of keys) {
        if (output.includes(key))
            output = output.split(key).join(EN[key]);
    }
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
                console.error("freedeckCY i18n observer failed", error);
            }
        };
        run();
    }, []);
    return fallbackRef;
}
