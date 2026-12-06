// 로그인 (Cognito 관리형 로그인 + OAuth 2.0 Authorization Code + PKCE)
// - 비밀번호는 이 페이지에 입력하지 않는다. Cognito 로그인 화면으로 갔다가 code를 받아 돌아온다.
// - 클라이언트 시크릿 없이 PKCE로 토큰을 받는다 (브라우저 공개 클라이언트).
// - 토큰은 localStorage에 둔다. 화면은 모든 외부 텍스트를 textContent로만 그려 XSS 위험을 줄인다.
const TOKENS = "auth.tokens";
const PKCE = "auth.pkce";

let cfg = null; // { domain, clientId }
let tokens = null; // { access, id, refresh, exp }
let refreshing = null;

const redirectUri = () => `${location.origin}/`;
const b64url = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const randomString = () => b64url(crypto.getRandomValues(new Uint8Array(32)));

function decodeJwt(t) {
  try {
    const p = t.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    return JSON.parse(decodeURIComponent(escape(atob(p))));
  } catch { return {}; }
}

function save(t) {
  tokens = t;
  if (t) localStorage.setItem(TOKENS, JSON.stringify(t));
  else localStorage.removeItem(TOKENS);
}

async function tokenRequest(params) {
  const res = await fetch(`${cfg.domain}/oauth2/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ client_id: cfg.clientId, ...params }),
  });
  if (!res.ok) throw new Error(`token ${res.status}`);
  const d = await res.json();
  return {
    access: d.access_token,
    id: d.id_token,
    refresh: d.refresh_token || tokens?.refresh, // 갱신 응답에는 refresh_token이 없다
    exp: Date.now() + (d.expires_in || 3600) * 1000,
  };
}

export const enabled = () => !!cfg;

// 현재 사용자 { sub, email } 또는 null
export function user() {
  if (!tokens?.id) return null;
  const c = decodeJwt(tokens.id);
  return c.sub ? { sub: c.sub, email: c.email || "" } : null;
}

// 시작할 때 한 번: 로그인 화면에서 돌아온 경우(?code=…) 토큰으로 바꾼다
export async function initAuth(authConfig) {
  if (!authConfig?.domain || !authConfig?.clientId) return null;
  cfg = authConfig;
  try { tokens = JSON.parse(localStorage.getItem(TOKENS)); } catch { tokens = null; }

  const q = new URLSearchParams(location.search);
  if (q.has("code") || q.has("error")) {
    const pkce = JSON.parse(sessionStorage.getItem(PKCE) || "null");
    sessionStorage.removeItem(PKCE);
    history.replaceState(null, "", location.pathname + location.hash); // 주소창에서 code 제거
    if (q.get("code") && pkce && q.get("state") === pkce.state) {
      try {
        save(await tokenRequest({ grant_type: "authorization_code", code: q.get("code"), redirect_uri: redirectUri(), code_verifier: pkce.verifier }));
      } catch (e) {
        console.warn("로그인 실패", e);
      }
    }
  }
  return user();
}

export async function login() {
  const verifier = randomString();
  const state = randomString();
  const challenge = b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  sessionStorage.setItem(PKCE, JSON.stringify({ verifier, state }));
  const q = new URLSearchParams({
    response_type: "code", client_id: cfg.clientId, redirect_uri: redirectUri(),
    scope: "openid email", state, code_challenge: challenge, code_challenge_method: "S256", lang: "ko",
  });
  location.assign(`${cfg.domain}/oauth2/authorize?${q}`);
}

export function logout() {
  const refresh = tokens?.refresh;
  save(null);
  if (refresh) { // 이 기기의 refresh 토큰을 서버에서도 폐기 (실패해도 로그아웃은 진행)
    fetch(`${cfg.domain}/oauth2/revoke`, {
      method: "POST", keepalive: true,
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ token: refresh, client_id: cfg.clientId }),
    }).catch(() => {});
  }
  const q = new URLSearchParams({ client_id: cfg.clientId, logout_uri: redirectUri() });
  location.assign(`${cfg.domain}/logout?${q}`); // Cognito 로그인 세션 쿠키도 지운다
}

// API 호출용 access 토큰. 만료 1분 전부터 refresh 토큰으로 갱신. 갱신 실패 → 로그아웃 상태(null)
export async function accessToken() {
  if (!tokens) return null;
  if (Date.now() < tokens.exp - 60_000) return tokens.access;
  if (!tokens.refresh) { save(null); return null; }
  refreshing ??= tokenRequest({ grant_type: "refresh_token", refresh_token: tokens.refresh })
    .then((t) => { save(t); return t.access; })
    .catch((e) => {
      // 네트워크 오류는 토큰을 지우지 않는다 (다음에 다시 시도). 거절(400)이면 로그아웃.
      if (String(e.message).startsWith("token 4")) save(null);
      return null;
    })
    .finally(() => { refreshing = null; });
  return refreshing;
}
