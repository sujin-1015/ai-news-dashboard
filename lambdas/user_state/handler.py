"""계정별 읽음·북마크·메모 저장 Lambda (API Gateway HTTP API + Cognito JWT 인증 → 여기 → DynamoDB).

- 토큰 검증(서명·만료·발급 클라이언트)은 API Gateway JWT Authorizer가 끝낸다.
  여기서는 검증된 토큰의 sub(사용자 ID)만 키로 쓰므로, 다른 사람의 데이터는 읽을 수도 쓸 수도 없다.
- GET  /state  → {"read": [기사 id…], "bookmarks": {id: {memo, savedAt, article}}}
- POST /state  {"ops": [{"op": "read"|"unread"|"bm"|"unbm", "id": …, (bm이면) memo, savedAt, article}]}

테이블: PK userId, SK "read#<id>" | "bm#<id>". 읽음은 TTL(expiresAt)로 자동 삭제.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time

import boto3
from boto3.dynamodb.conditions import Key

log = logging.getLogger()
log.setLevel(logging.INFO)

ALLOWED_ORIGINS = {o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()}
TABLE = os.environ["USER_STATE_TABLE"]
READ_TTL_DAYS = int(os.environ.get("READ_TTL_DAYS", "180"))
MAX_BODY = 512_000
MAX_OPS = 200
MAX_MEMO = 2000
MAX_ARTICLE_JSON = 8000
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

table = boto3.resource("dynamodb").Table(TABLE)

# 북마크에 함께 저장하는 기사 사본: 7일 스냅샷에서 빠진 뒤에도 북마크 보기에서 카드를 그리기 위한 최소 필드
ARTICLE_STR = {"id": 64, "title": 300, "link": 1000, "source": 100, "summary": 600,
               "publishedAt": 40, "day": 10, "cluster": 64}
ARTICLE_LIST = ("industries", "topics", "companies", "keywords")


def resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps(body, ensure_ascii=False)}


def clean_list(v, n: int = 20, size: int = 100) -> list[str]:
    return [str(x)[:size] for x in v[:n]] if isinstance(v, list) else []


def clean_article(a) -> dict | None:
    if not isinstance(a, dict) or not a.get("title"):
        return None
    out = {k: str(a[k])[:n] for k, n in ARTICLE_STR.items() if a.get(k)}
    for k in ARTICLE_LIST:
        out[k] = clean_list(a.get(k))
    why = a.get("why")
    if isinstance(why, dict):
        out["why"] = {str(k)[:50]: clean_list(v, 10) for k, v in list(why.items())[:10]}
    for k in ("clusterRep", "dateGuessed"):
        if a.get(k) is True:
            out[k] = True
    return out


def to_item(user: str, op: dict, now: int) -> tuple[str, dict | None]:
    """요청 op 하나 → (sk, 넣을 항목 | 지우면 None). 잘못된 op는 ValueError."""
    kind, aid = op.get("op"), op.get("id")
    if not isinstance(aid, str) or not ID_RE.match(aid):
        raise ValueError("bad_id")
    if kind == "read":
        return f"read#{aid}", {"userId": user, "sk": f"read#{aid}", "at": now,
                               "expiresAt": now + READ_TTL_DAYS * 86400}
    if kind == "unread":
        return f"read#{aid}", None
    if kind == "unbm":
        return f"bm#{aid}", None
    if kind == "bm":
        article = clean_article(op.get("article"))
        if article is None:
            raise ValueError("bad_article")
        article_json = json.dumps(article, ensure_ascii=False)
        if len(article_json) > MAX_ARTICLE_JSON:
            raise ValueError("bad_article")
        return f"bm#{aid}", {"userId": user, "sk": f"bm#{aid}",
                             "memo": str(op.get("memo") or "")[:MAX_MEMO],
                             "savedAt": str(op.get("savedAt") or "")[:40],
                             "article": article_json}
    raise ValueError("bad_op")


def get_state(user: str) -> dict:
    read: list[tuple[int, str]] = []
    bookmarks: dict[str, dict] = {}
    kw = {"KeyConditionExpression": Key("userId").eq(user)}
    while True:
        r = table.query(**kw)
        for it in r.get("Items", []):
            kind, _, aid = it["sk"].partition("#")
            if kind == "read":
                read.append((int(it.get("at", 0)), aid))
            elif kind == "bm":
                try:
                    article = json.loads(it.get("article") or "{}")
                except json.JSONDecodeError:
                    article = {}
                bookmarks[aid] = {"memo": it.get("memo", ""), "savedAt": it.get("savedAt", ""), "article": article}
        if "LastEvaluatedKey" not in r:
            break
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    read.sort()  # 오래된 것 → 최근 순 (프론트는 최근 5000개만 기억)
    return {"read": [aid for _, aid in read], "bookmarks": bookmarks}


def apply_ops(user: str, ops: list) -> int:
    now = int(time.time())
    latest: dict[str, dict | None] = {}  # 같은 기사에 여러 op가 오면 마지막 것만
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("bad_op")
        sk, item = to_item(user, op, now)
        latest[sk] = item
    with table.batch_writer() as batch:  # 25개씩 나눠 쓰고, 처리 못 한 항목은 자동 재시도
        for sk, item in latest.items():
            if item is None:
                batch.delete_item(Key={"userId": user, "sk": sk})
            else:
                batch.put_item(Item=item)
    return len(latest)


def handler(event, context):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if ALLOWED_ORIGINS and headers.get("origin", "") not in ALLOWED_ORIGINS:
        return resp(403, {"error": "forbidden"})
    rc = event.get("requestContext") or {}
    user = (((rc.get("authorizer") or {}).get("jwt") or {}).get("claims") or {}).get("sub")
    if not user:  # Authorizer를 거치지 않은 호출 (설정 실수 대비)
        return resp(401, {"error": "unauthorized"})

    if (rc.get("http") or {}).get("method") == "GET":
        state = get_state(user)
        return resp(200, state)

    raw = event.get("body") or "{}"
    if len(raw) > MAX_BODY * 2:
        return resp(413, {"error": "too_large"})
    try:
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw).decode("utf-8")
        if len(raw) > MAX_BODY:
            return resp(413, {"error": "too_large"})
        ops = json.loads(raw).get("ops")
        if not isinstance(ops, list) or len(ops) > MAX_OPS:
            raise ValueError("bad_ops")
        n = apply_ops(user, ops)
    except (ValueError, AttributeError) as e:  # JSONDecodeError는 ValueError
        return resp(400, {"error": str(e) if str(e).startswith("bad_") else "bad_request"})
    # 기사 id·메모 내용은 로그에 남기지 않는다 (개수만)
    log.info(json.dumps({"event": "state_saved", "ops": n}))
    return resp(200, {"saved": n})
