"use strict";

import { URL } from "node:url";

const USER_AGENT =
  "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36";

function shortText(text, limit = 320) {
  const raw = String(text || "").replace(/\r/g, "\\r").replace(/\n/g, "\\n");
  if (raw.length <= limit) return raw;
  return `${raw.slice(0, limit)}...`;
}

function detectBodyType(text) {
  const raw = String(text || "").trim();
  if (!raw) return "empty";
  const head = raw.slice(0, 120).toLowerCase();
  if (raw.startsWith("{") || raw.startsWith("[")) return "json";
  if (/^\s*[\w.$]+\(([\s\S]+)\)\s*;?\s*$/.test(raw)) return "jsonp";
  if (raw.startsWith("<")) {
    if (head.includes("<!doctype html") || head.includes("<html")) return "html";
    return "xml";
  }
  return "text";
}

function parseJsonLike(text) {
  const raw = String(text || "").trim();
  if (!raw) return null;

  try {
    return JSON.parse(raw);
  } catch (_err) {
    // ignore
  }

  const jsonp = raw.match(/^\s*[\w.$]+\(([\s\S]+)\)\s*;?\s*$/);
  if (jsonp) {
    try {
      return JSON.parse(String(jsonp[1] || "").trim());
    } catch (_err) {
      return null;
    }
  }
  return null;
}

function getDeepString(payload, keys) {
  if (!payload || typeof payload !== "object") return "";
  const wanted = new Set(keys.map((k) => String(k || "").toLowerCase()));
  const stack = [payload];
  const visited = new Set();

  while (stack.length > 0) {
    const current = stack.pop();
    if (!current || typeof current !== "object") continue;
    if (visited.has(current)) continue;
    visited.add(current);

    if (Array.isArray(current)) {
      for (const item of current) {
        if (item && typeof item === "object") stack.push(item);
      }
      continue;
    }

    for (const [rawKey, rawValue] of Object.entries(current)) {
      const key = String(rawKey || "").toLowerCase();
      if (wanted.has(key)) {
        const text = String(rawValue || "").trim();
        if (text) return text;
      }
      if (rawValue && typeof rawValue === "object") stack.push(rawValue);
    }
  }

  return "";
}

function getDeepArray(payload, keys) {
  if (!payload || typeof payload !== "object") return [];
  const wanted = new Set(keys.map((k) => String(k || "").toLowerCase()));
  const stack = [payload];
  const visited = new Set();

  while (stack.length > 0) {
    const current = stack.pop();
    if (!current || typeof current !== "object") continue;
    if (visited.has(current)) continue;
    visited.add(current);

    if (Array.isArray(current)) {
      for (const item of current) {
        if (item && typeof item === "object") stack.push(item);
      }
      continue;
    }

    for (const [rawKey, rawValue] of Object.entries(current)) {
      const key = String(rawKey || "").toLowerCase();
      if (wanted.has(key) && Array.isArray(rawValue)) return rawValue;
      if (rawValue && typeof rawValue === "object") stack.push(rawValue);
    }
  }

  return [];
}

function asInt(value, fallback = 0) {
  const parsed = Number.parseInt(String(value ?? ""), 10);
  if (Number.isFinite(parsed)) return parsed;
  return fallback;
}

function toFolderFlag(value) {
  const text = String(value ?? "").toLowerCase().trim();
  return text === "1" || text === "true";
}

function extractShareIdFromText(text) {
  const raw = String(text || "");
  if (!raw) return "";
  const patterns = [
    /"share[Ii][Dd]"\s*:\s*"([A-Za-z0-9_-]{4,})"/,
    /\bshare[Ii][Dd]\s*[:=]\s*['"]?([A-Za-z0-9_-]{4,})['"]?/,
    /[?&]shareId=([A-Za-z0-9_-]{4,})/i,
  ];
  for (const pattern of patterns) {
    const matched = raw.match(pattern);
    if (matched && matched[1]) return String(matched[1]).trim();
  }
  return "";
}

function buildHeaders(cookie, extras = {}) {
  return Object.assign(
    {
      "User-Agent": USER_AGENT,
      Accept: "application/json;charset=UTF-8",
      Cookie: String(cookie || ""),
    },
    extras,
  );
}

async function requestText(url, cookie, extraHeaders = {}) {
  if (typeof fetch !== "function") {
    throw new Error("node_fetch_unavailable");
  }

  const response = await fetch(url, {
    method: "GET",
    headers: buildHeaders(cookie, extraHeaders),
    redirect: "follow",
  });
  const text = await response.text();
  return {
    status: Number(response.status || 0),
    url: String(response.url || url),
    text,
    bodyType: detectBodyType(text),
    payload: parseJsonLike(text),
  };
}

function mapFilesFromPayload(payload, folderPath = "") {
  const list = getDeepArray(payload, ["fileList", "files", "rows", "list"]);
  const files = [];
  const base = String(folderPath || "")
    .replace(/\\/g, "/")
    .replace(/^\/+|\/+$/g, "");
  const attach = (entry) => {
    if (base) {
      entry.path = `${base}/${entry.name}`;
      entry.folder_path = base;
    }
    return entry;
  };
  if (Array.isArray(list)) {
    for (const item of list) {
      if (!item || typeof item !== "object") continue;
      const fileId = String(item.id || item.fileId || "").trim();
      if (!fileId) continue;
      files.push(attach({
        file_id: fileId,
        name: String(item.name || item.fileName || `file-${fileId}`),
        size: Math.max(0, asInt(item.size ?? item.fileSize, 0)),
        is_folder: toFolderFlag(item.isFolder),
      }));
    }
  }
  // 现网 listShareDir 把子目录单独放在 fileListAO.folderList（行内没有 isFolder）；
  // 必须与 fileList 一并收进结果，否则文件夹分享会整层丢失子目录。
  const folderList = getDeepArray(payload, ["folderList"]);
  if (Array.isArray(folderList)) {
    for (const item of folderList) {
      if (!item || typeof item !== "object") continue;
      const folderId = String(item.id || item.fileId || item.folderId || "").trim();
      if (!folderId) continue;
      files.push(attach({
        file_id: folderId,
        name: String(item.name || item.fileName || `folder-${folderId}`),
        size: 0,
        is_folder: true,
      }));
    }
  }
  return files;
}

function appendAttempt(attempts, payload) {
  attempts.push(
    Object.assign(
      {
        ok: false,
        status: 0,
        endpoint: "",
        step: "",
      },
      payload || {},
    ),
  );
}

async function run(input) {
  const shareUrl = String(input.share_url || "").trim();
  const cookie = String(input.cookie || "").trim();
  if (!shareUrl) throw new Error("share_url_empty");
  if (!cookie) throw new Error("cookie_empty");

  let parsedUrl;
  try {
    parsedUrl = new URL(shareUrl);
  } catch (_err) {
    throw new Error("share_url_invalid");
  }

  const host = String(parsedUrl.hostname || "").toLowerCase();
  if (host !== "cloud.189.cn" && host !== "www.cloud.189.cn") {
    throw new Error("share_host_invalid");
  }

  const pathParts = String(parsedUrl.pathname || "")
    .split("/")
    .filter((item) => Boolean(String(item || "").trim()));
  if (pathParts.length < 2 || pathParts[0] !== "t") {
    throw new Error("share_path_invalid");
  }

  const shareCode = String(pathParts[1] || "").trim();
  const pwd = String(parsedUrl.searchParams.get("pwd") || "").trim();
  const noCache = String(Date.now());
  const attempts = [];

  let shareId = "";
  let rootFileId = "";
  let isFolder = false;
  let infoPayload = {};
  let checkPayload = {};

  if (pwd) {
    const checkUrl =
      "https://cloud.189.cn/api/open/share/checkAccessCode.action"
      + `?noCache=${encodeURIComponent(noCache)}`
      + `&shareCode=${encodeURIComponent(shareCode)}`
      + `&accessCode=${encodeURIComponent(pwd)}`;
    const checkResp = await requestText(checkUrl, cookie);
    const checkObj = checkResp.payload && typeof checkResp.payload === "object" ? checkResp.payload : {};
    checkPayload = checkObj;
    shareId = getDeepString(checkObj, ["shareId", "shareID", "shareid"]) || shareId;
    appendAttempt(attempts, {
      step: "check_access_code_primary_js",
      endpoint: "/api/open/share/checkAccessCode.action",
      ok: Boolean(shareId),
      status: checkResp.status,
      body_type: checkResp.bodyType,
      body_preview: shortText(checkResp.text),
      share_id: shareId || "",
    });
  } else {
    appendAttempt(attempts, {
      step: "check_access_code_primary_js",
      endpoint: "/api/open/share/checkAccessCode.action",
      ok: false,
      status: 0,
      message: "pwd_missing_skip",
    });
  }

  const infoUrl =
    "https://cloud.189.cn/api/open/share/getShareInfoByCodeV2.action"
    + `?noCache=${encodeURIComponent(noCache)}`
    + `&shareCode=${encodeURIComponent(shareCode)}`;
  const infoResp = await requestText(infoUrl, cookie);
  const infoObj = infoResp.payload && typeof infoResp.payload === "object" ? infoResp.payload : {};
  infoPayload = infoObj;
  shareId = getDeepString(infoObj, ["shareId", "shareID", "shareid"]) || shareId;
  rootFileId = getDeepString(infoObj, ["fileId", "fileID", "fileid"]) || rootFileId;
  isFolder = toFolderFlag(getDeepString(infoObj, ["isFolder"]));
  appendAttempt(attempts, {
    step: "get_share_info_js",
    endpoint: "/api/open/share/getShareInfoByCodeV2.action",
    ok: Boolean(shareId),
    status: infoResp.status,
    body_type: infoResp.bodyType,
    body_preview: shortText(infoResp.text),
    share_id: shareId || "",
  });

  if (!shareId) {
    shareId = extractShareIdFromText(infoResp.text);
    if (!shareId) {
      shareId = extractShareIdFromText(String(infoResp.url || ""));
    }
  }
  if (!rootFileId) rootFileId = shareId;

  if (!shareId) {
    return {
      ok: false,
      error: "js_share_parse_failed_no_shareid",
      diagnostics: {
        share_code: shareCode,
        share_url: shareUrl,
        attempts,
        check_payload_keys: Object.keys(checkPayload || {}),
        info_payload_keys: Object.keys(infoPayload || {}),
      },
    };
  }

  const targetName = String(input.target_name || "").trim();
  const wanted = targetName
    ? targetName.replace(/\\/g, "/").split("/").filter(Boolean).pop().trim().toLowerCase()
    : "";
  let listedFolders = 0;
  let files = [];

  const fetchFolderPage = async (folderId, pageNum) => {
    const listUrl =
      "https://cloud.189.cn/api/open/share/listShareDir.action"
      + `?noCache=${encodeURIComponent(noCache)}`
      + `&pageNum=${encodeURIComponent(String(pageNum))}`
      + "&pageSize=60"
      + `&fileId=${encodeURIComponent(String(folderId))}`
      + `&shareDirFileId=${encodeURIComponent(String(folderId))}`
      + "&isFolder=true"
      + `&shareId=${encodeURIComponent(shareId)}`
      + "&shareMode=1&iconOption=5"
      + "&orderBy=lastOpTime&descending=true"
      + `&accessCode=${encodeURIComponent(pwd)}`;
    const resp = await requestText(listUrl, cookie, { "Sign-Type": "1" });
    const obj = resp.payload && typeof resp.payload === "object" ? resp.payload : {};
    appendAttempt(attempts, {
      step: "list_share_dir_js",
      endpoint: "/api/open/share/listShareDir.action",
      ok: resp.status >= 200 && resp.status < 400,
      status: resp.status,
      body_type: resp.bodyType,
      body_preview: shortText(resp.text),
      share_id: shareId,
    });
    return obj;
  };

  if (isFolder) {
    // 文件夹列表必须用目录自身 id（根目录用 rootFileId）；误用 shareId 现网会 400
    // FileNotFound（checkShareFileReadRight() ... file not found）。
    const rootFolderId = rootFileId || shareId;
    const knownIds = new Set();
    let firstPage = true;
    let pageNum = 1;
    while (pageNum <= 10) {
      let pageObj = {};
      try {
        pageObj = await fetchFolderPage(rootFolderId, pageNum);
      } catch (err) {
        appendAttempt(attempts, {
          step: "list_folder_js",
          endpoint: "/api/open/share/listShareDir.action",
          ok: false,
          status: 0,
          message: String((err && err.message) || err || "list_failed"),
          share_id: shareId,
        });
        break;
      }
      const items = mapFilesFromPayload(pageObj);
      if (firstPage) {
        firstPage = false;
        for (const item of items) {
          if (!knownIds.has(item.file_id)) {
            knownIds.add(item.file_id);
            files.push(item);
          }
        }
        if (items.length < 60) break;
        pageNum += 1;
        continue;
      }
      const fresh = items.filter((item) => !knownIds.has(item.file_id));
      if (!fresh.length) break;
      for (const item of fresh) {
        knownIds.add(item.file_id);
        files.push(item);
      }
      if (items.length < 60) break;
      pageNum += 1;
    }

    let folderQueue = files.filter((item) => item.is_folder);
    let targetFolder = wanted
      ? folderQueue.find((item) => String(item.name || "").trim().toLowerCase() === wanted) || null
      : null;
    if (targetFolder) folderQueue = [targetFolder];
    let leafHit = wanted
      ? files.some((item) => !item.is_folder && String(item.name || "").trim().toLowerCase() === wanted)
      : false;

    while (
      folderQueue.length > 0
      && listedFolders < 24
      && (targetFolder !== null || !leafHit)
    ) {
      const folder = folderQueue.shift();
      const folderId = String((folder && folder.file_id) || "").trim();
      if (!folderId) continue;
      listedFolders += 1;
      const folderRel = String((folder && (folder.path || folder.name)) || "")
        .replace(/^\/+|\/+$/g, "");
      let childPage = 1;
      while (childPage <= 10) {
        let childObj = {};
        try {
          childObj = await fetchFolderPage(folderId, childPage);
        } catch (err) {
          appendAttempt(attempts, {
            step: "list_folder_js",
            endpoint: "/api/open/share/listShareDir.action",
            ok: false,
            status: 0,
            message: String((err && err.message) || err || "list_failed"),
            share_id: shareId,
          });
          break;
        }
        const children = mapFilesFromPayload(childObj, folderRel);
        if (!children.length) break;
        let added = 0;
        for (const child of children) {
          const childId = String((child && child.file_id) || "").trim();
          if (!childId || knownIds.has(childId)) continue;
          knownIds.add(childId);
          files.push(child);
          added += 1;
          if (child.is_folder) {
            if (wanted && String(child.name || "").trim().toLowerCase() === wanted) {
              targetFolder = child;
              folderQueue = [child];
            } else {
              folderQueue.push(child);
            }
          } else if (wanted && String(child.name || "").trim().toLowerCase() === wanted) {
            leafHit = true;
          }
        }
        if (leafHit && targetFolder === null) break;
        if (!added || children.length < 60) break;
        childPage += 1;
      }
    }
  } else {
    const listUrl =
      "https://cloud.189.cn/api/open/share/listShareDir.action"
      + `?noCache=${encodeURIComponent(noCache)}`
      + `&fileId=${encodeURIComponent(rootFileId || shareId)}`
      + "&shareMode=1&isFolder=false"
      + `&shareId=${encodeURIComponent(shareId)}`
      + "&iconOption=5&pageNum=1&pageSize=10"
      + `&accessCode=${encodeURIComponent(pwd)}`;
    const listResp = await requestText(listUrl, cookie, { "Sign-Type": "1" });
    const listObj = listResp.payload && typeof listResp.payload === "object" ? listResp.payload : {};
    appendAttempt(attempts, {
      step: "list_share_dir_js",
      endpoint: "/api/open/share/listShareDir.action",
      ok: listResp.status >= 200 && listResp.status < 400,
      status: listResp.status,
      body_type: listResp.bodyType,
      body_preview: shortText(listResp.text),
      share_id: shareId,
    });
    files = mapFilesFromPayload(listObj);
    if (files.length === 0 && rootFileId) {
      files.push({
        file_id: String(rootFileId),
        name: String(getDeepString(infoObj, ["name", "fileName"]) || "single-file"),
        size: Math.max(0, asInt(getDeepString(infoObj, ["size", "fileSize"]), 0)),
        is_folder: false,
      });
    }
  }

  return {
    ok: true,
    data: {
      share_code: shareCode,
      share_id: shareId,
      pwd,
      files,
    },
    diagnostics: {
      attempts,
      folders_listed: listedFolders,
    },
  };
}

async function readAllStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(Buffer.from(chunk));
  }
  return Buffer.concat(chunks).toString("utf-8");
}

async function main() {
  const raw = await readAllStdin();
  let input = {};
  try {
    input = raw ? JSON.parse(raw) : {};
  } catch (_err) {
    process.stdout.write(JSON.stringify({ ok: false, error: "stdin_json_invalid" }));
    return;
  }

  try {
    const result = await run(input);
    process.stdout.write(JSON.stringify(result));
  } catch (err) {
    process.stdout.write(
      JSON.stringify({
        ok: false,
        error: String((err && err.message) || err || "js_resolver_exception"),
      }),
    );
  }
}

void main();
