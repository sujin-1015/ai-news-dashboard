import base64
import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://d123.cloudfront.net"


class FakeTable:
    """userId+sk 키의 dict로 흉내 낸 DynamoDB 테이블 (query는 1건씩 페이지를 나눠 페이징도 확인)."""

    def __init__(self):
        self.items: dict[tuple[str, str], dict] = {}

    def query(self, KeyConditionExpression, ExclusiveStartKey=None):
        user = KeyConditionExpression.get_expression()["values"][1]
        keys = sorted(k for k in self.items if k[0] == user)
        start = 0 if ExclusiveStartKey is None else keys.index((ExclusiveStartKey["userId"], ExclusiveStartKey["sk"])) + 1
        page = keys[start:start + 1]
        r = {"Items": [dict(self.items[k]) for k in page]}
        if start + 1 < len(keys):
            r["LastEvaluatedKey"] = {"userId": page[-1][0], "sk": page[-1][1]}
        return r

    def batch_writer(self):
        table = self

        class W:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def put_item(self, Item):
                table.items[(Item["userId"], Item["sk"])] = Item

            def delete_item(self, Key):
                table.items.pop((Key["userId"], Key["sk"]), None)

        return W()


@pytest.fixture()
def h(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-2")
    monkeypatch.setenv("ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("USER_STATE_TABLE", "state")
    monkeypatch.syspath_prepend(str(ROOT / "lambdas" / "user_state"))
    sys.modules.pop("handler", None)
    mod = importlib.import_module("handler")
    monkeypatch.setattr(mod, "table", FakeTable())
    yield mod
    sys.modules.pop("handler", None)  # chat 테스트의 같은 이름 모듈과 섞이지 않게


def ev(method, user="user-a", body=None, origin=ORIGIN, b64=False):
    e = {"headers": {"Origin": origin},
         "requestContext": {"http": {"method": method}}}
    if user:
        e["requestContext"]["authorizer"] = {"jwt": {"claims": {"sub": user}}}
    if body is not None:
        raw = json.dumps(body, ensure_ascii=False)
        e["body"] = base64.b64encode(raw.encode()).decode() if b64 else raw
        e["isBase64Encoded"] = b64
    return e


ART = {"id": "abc123", "title": "삼성 HBM4", "link": "https://x/1", "source": "전자신문",
       "industries": ["IT"], "topics": ["반도체"], "companies": ["삼성전자"], "publishedAt": "2026-12-01T00:00:00Z",
       "why": {"IT": ["반도체"]}, "body": "x" * 50_000}


def body(r):
    return json.loads(r["body"])


def test_save_and_load_roundtrip(h):
    ops = [{"op": "read", "id": "a1"}, {"op": "read", "id": "a2"},
           {"op": "bm", "id": "abc123", "memo": "면접 준비", "savedAt": "2026-12-01T01:00:00Z", "article": ART}]
    r = h.handler(ev("POST", body={"ops": ops}), None)
    assert r["statusCode"] == 200 and body(r)["saved"] == 3
    s = body(h.handler(ev("GET"), None))
    assert sorted(s["read"]) == ["a1", "a2"]
    bm = s["bookmarks"]["abc123"]
    assert bm["memo"] == "면접 준비" and bm["article"]["title"] == "삼성 HBM4"
    assert "body" not in bm["article"]  # 허용한 필드만 저장


def test_users_are_isolated(h):
    h.handler(ev("POST", user="user-a", body={"ops": [{"op": "read", "id": "a1"}]}), None)
    assert body(h.handler(ev("GET", user="user-b"), None)) == {"read": [], "bookmarks": {}}


def test_unread_and_unbookmark_delete(h):
    h.handler(ev("POST", body={"ops": [{"op": "read", "id": "a1"}, {"op": "bm", "id": "abc123", "article": ART}]}), None)
    h.handler(ev("POST", body={"ops": [{"op": "unread", "id": "a1"}, {"op": "unbm", "id": "abc123"}]}), None)
    assert body(h.handler(ev("GET"), None)) == {"read": [], "bookmarks": {}}


def test_last_op_wins_for_same_article(h):
    r = h.handler(ev("POST", body={"ops": [{"op": "read", "id": "a1"}, {"op": "unread", "id": "a1"}]}), None)
    assert body(r)["saved"] == 1
    assert body(h.handler(ev("GET"), None))["read"] == []


def test_read_items_get_ttl(h):
    h.handler(ev("POST", body={"ops": [{"op": "read", "id": "a1"}]}), None)
    item = h.table.items[("user-a", "read#a1")]
    assert item["expiresAt"] - item["at"] == 180 * 86400


def test_base64_body(h):
    r = h.handler(ev("POST", body={"ops": [{"op": "read", "id": "a1"}]}, b64=True), None)
    assert r["statusCode"] == 200


@pytest.mark.parametrize("ops,err", [
    ([{"op": "read", "id": "../x"}], "bad_id"),
    ([{"op": "read", "id": "x" * 65}], "bad_id"),
    ([{"op": "bm", "id": "a1", "article": {"link": "no title"}}], "bad_article"),
    ([{"op": "drop", "id": "a1"}], "bad_op"),
    ([{"op": "read", "id": f"a{i}"} for i in range(201)], "bad_ops"),
    ("not a list", "bad_ops"),
])
def test_rejects_bad_ops(h, ops, err):
    r = h.handler(ev("POST", body={"ops": ops}), None)
    assert r["statusCode"] == 400 and body(r)["error"] == err
    assert h.table.items == {}  # 하나라도 잘못되면 아무것도 쓰지 않는다


def test_rejects_bad_json(h):
    e = ev("POST", body={})
    e["body"] = "{not json"
    assert h.handler(e, None)["statusCode"] == 400


def test_requires_user(h):
    assert h.handler(ev("GET", user=None), None)["statusCode"] == 401


def test_rejects_other_origin(h):
    assert h.handler(ev("GET", origin="https://evil.example"), None)["statusCode"] == 403
