// 읽음·북마크·메모 저장소
// - 로그인 안 함: 이 브라우저의 localStorage에만 ("read", "bookmarks")
// - 로그인 함: 계정(서버 DynamoDB)이 원본. localStorage는 계정별 캐시("u:<sub>:…")로만 쓰고,
//   바뀐 내용은 대기열(pending)에 쌓았다가 서버로 보낸다 → 오프라인이거나 실패해도 다음에 다시 보낸다.
// 화면 코드는 readSet / bookmarks를 읽기만 하고, 바꿀 때는 아래 함수를 쓴다.
import * as auth from "./auth.js";

const MAX_READ = 5000; // 오래된 읽음 표시가 끝없이 쌓이지 않게 최근 것만
const BATCH = 200; // 서버 한 번에 보내는 변경 수 (Lambda 상한과 같게)

export const readSet = new Set();
export const bookmarks = {}; // id → { memo, savedAt, article }

const ls = {
  get(k, d) { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } },
  set(k, v) { localStorage.setItem(k, JSON.stringify(v)); },
  del(k) { localStorage.removeItem(k); },
};

let prefix = ""; // "" = 로그인 안 함, "u:<sub>:" = 계정 캐시
let apiUrl = "";
let pending = []; // [{ op, id, … }]
let timer = null;
let flushing = false;
let lastPull = 0;
let onChange = () => {};
let onStatus = () => {};

function loadLocal() {
  readSet.clear();
  for (const id of ls.get(prefix + "read", [])) readSet.add(id);
  for (const k of Object.keys(bookmarks)) delete bookmarks[k];
  Object.assign(bookmarks, ls.get(prefix + "bookmarks", {}));
  pending = prefix ? ls.get(prefix + "pending", []) : [];
}

function persist() {
  ls.set(prefix + "read", [...readSet].slice(-MAX_READ));
  ls.set(prefix + "bookmarks", bookmarks);
  if (prefix) ls.set(prefix + "pending", pending);
}

// 같은 기사에 대한 이전 변경은 지우고 마지막 것만 남긴다 (읽음↔안 읽음을 여러 번 눌러도 1건)
const opKey = (o) => (o.op === "read" || o.op === "unread" ? "r#" : "b#") + o.id;
function enqueue(ops) {
  if (!prefix) return;
  const keys = new Set(ops.map(opKey));
  pending = [...pending.filter((o) => !keys.has(opKey(o))), ...ops];
  ls.set(prefix + "pending", pending);
  clearTimeout(timer);
  timer = setTimeout(flush, 800);
}

function applyOp(o) {
  if (o.op === "read") readSet.add(o.id);
  else if (o.op === "unread") readSet.delete(o.id);
  else if (o.op === "bm") bookmarks[o.id] = { memo: o.memo, savedAt: o.savedAt, article: o.article };
  else if (o.op === "unbm") delete bookmarks[o.id];
}

// ── 화면에서 쓰는 변경 함수 ─────────────────────────────
export function setRead(ids, on = true) {
  const changed = [].concat(ids).filter((id) => readSet.has(id) !== on);
  if (!changed.length) return;
  const ops = changed.map((id) => ({ op: on ? "read" : "unread", id }));
  ops.forEach(applyOp);
  persist();
  enqueue(ops);
}

export function putBookmark(id, b) {
  const op = { op: "bm", id, memo: b.memo || "", savedAt: b.savedAt, article: b.article };
  applyOp(op);
  persist();
  enqueue([op]);
}

export function removeBookmark(id) {
  if (!bookmarks[id]) return;
  applyOp({ op: "unbm", id });
  persist();
  enqueue([{ op: "unbm", id }]);
}

export const signedIn = () => !!prefix;

// ── 서버 동기화 ─────────────────────────────────────────
async function call(method, body, keepalive = false) {
  const token = await auth.accessToken();
  if (!token) throw Object.assign(new Error("signed_out"), { signedOut: true });
  const res = await fetch(apiUrl, {
    method, keepalive, cache: "no-store",
    headers: { Authorization: `Bearer ${token}`, ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401) throw Object.assign(new Error("signed_out"), { signedOut: true });
  if (!res.ok) throw new Error(`state ${res.status}`);
  return res.json();
}

async function flush() {
  if (!prefix || flushing || !pending.length) return;
  flushing = true;
  onStatus("saving");
  try {
    while (pending.length && prefix) {
      const batch = pending.slice(0, BATCH);
      await call("POST", { ops: batch });
      // 보내는 사이 같은 기사에 새 변경이 생겼으면 그건 남겨 둔다
      pending = pending.filter((o) => !batch.includes(o));
      ls.set(prefix + "pending", pending);
    }
    onStatus("saved");
  } catch (e) {
    onStatus(e.signedOut ? "signed_out" : "error");
    if (!e.signedOut) { clearTimeout(timer); timer = setTimeout(flush, 30_000); } // 잠시 뒤 다시
  } finally {
    flushing = false;
  }
}

// 서버 상태를 받아 화면 상태로. 아직 못 보낸 변경은 그 위에 다시 얹는다.
async function pull() {
  lastPull = Date.now();
  onStatus("loading");
  try {
    const s = await call("GET");
    readSet.clear();
    for (const id of (s.read || []).slice(-MAX_READ)) readSet.add(id);
    for (const k of Object.keys(bookmarks)) delete bookmarks[k];
    Object.assign(bookmarks, s.bookmarks || {});
    pending.forEach(applyOp);
    persist();
    onChange();
    onStatus(pending.length ? "saving" : "saved");
    flush();
  } catch (e) {
    onStatus(e.signedOut ? "signed_out" : "error"); // 실패하면 계정 캐시로 계속 쓴다
  }
}

// 로그인 전 이 브라우저에 쌓인 읽음·북마크를 계정으로 옮길지 묻는다 (계정마다 한 번)
function offerImport() {
  const read = ls.get("read", []);
  const bms = ls.get("bookmarks", {});
  const nb = Object.keys(bms).length;
  if (!read.length && !nb) return;
  const ok = confirm(
    `이 브라우저에 로그인 전 저장한 기록이 있어요 (읽음 ${read.length.toLocaleString()}건, 북마크 ${nb.toLocaleString()}건).\n` +
    "지금 로그인한 계정으로 옮길까요?\n\n· 확인: 계정으로 옮기고 이 브라우저의 로그인 전 기록은 지웁니다\n· 취소: 옮기지 않고 그대로 둡니다",
  );
  if (!ok) return;
  setRead(read, true);
  for (const [id, b] of Object.entries(bms)) if (b?.article) putBookmark(id, b);
  ls.del("read"); ls.del("bookmarks");
}

export async function initUserData({ stateApiUrl, user, onChange: oc = () => {}, onStatus: os = () => {} }) {
  onChange = oc; onStatus = os;
  apiUrl = stateApiUrl || "";
  prefix = user && apiUrl ? `u:${user.sub}:` : "";
  loadLocal();
  if (!prefix) return;
  if (!ls.get(prefix + "imported", false)) {
    offerImport();
    ls.set(prefix + "imported", true);
  }
  // 창을 닫거나 다른 탭으로 갈 때 남은 변경을 보낸다 (keepalive: 페이지가 닫혀도 요청 유지)
  addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && pending.length && !flushing) {
      call("POST", { ops: pending.slice(0, BATCH) }, true).catch(() => {});
    } else if (document.visibilityState === "visible" && Date.now() - lastPull > 60_000) pull(); // 다른 기기에서 바꾼 내용 반영
  });
  await pull();
}

// 로그아웃: 공용 PC에 남지 않게 이 기기의 계정 캐시를 지운다
export function clearAccountCache() {
  if (!prefix) return;
  for (const k of ["read", "bookmarks", "pending", "imported"]) ls.del(prefix + k);
  prefix = "";
}
